"""R5 release/exit CLI bridge (CHG-0045 / DESIGN-R5-ENTRY).

This module is the single thin CLI entry for the R5 release and exit services.
It only parses arguments, binds the current project identity, calls real R5
services and renders structured results.  It never performs an external action,
never creates an authorization path and never trusts a caller-supplied
precheck verdict, receipt list or grant JSON: task submit facts are always
re-read from the bound project's TaskFlow production state store, and candidate
checks are recomputed from the actual distribution files on disk.

Public integration contract (for ``cli.py`` / T026):
- ``register(subparsers)``: pass the existing top-level argparse subparsers
  action after all legacy commands have been registered.  Legacy commands keep
  their original dispatch functions; R5 paths are exposed as new subcommands
  (``release-r5 preflight|check|recover|exit``) and as explicit ``--r5``
  variants of the existing ``release preflight``, ``release check``,
  ``phase exit`` and ``roadmap close`` commands.
- ``project_state_dir(project_id, *, store_root=None)`` /
  ``task_db_path(...)`` / ``journal_path(...)``: shared private state layout
  agreed with T026: ``<home>/.meta-flow/projects/<project_id>/state`` with
  ``task_flow.sqlite`` and ``release_journal.json``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from .artifact_store import default_store_root, project_home
from .release_r5 import (
    BRANCH_REF_PREFIX,
    CandidateBinding,
    CandidateCheckReport,
    CheckCandidate,
    Journal,
    PackageEntry,
    PrecheckRelease,
    PrerequisiteRequirement,
    ReleaseCandidate,
    RuleManifest,
    build_rule_manifest,
    digest,
    embedded_copies_digest,
    manifest_digest,
    package_digest,
    parse_time,
    read_package_entries,
    release_record_from_reconcile,
)
from .release_r5.common import is_exact_object, is_exact_ref
from .release_r5.host_manifest import HostManifestError
from .roadmap_exit import (
    PHASES,
    ExitLedger,
    ExitWorldSnapshot,
    InMemorySnapshotPort,
    LocalDispositionPort,
    PersistedLedgerError,
    RoadmapExit,
    TaskFlowFactsSource,
    evaluate_release,
    jsonable,
    read_persisted_dispositions,
)
from .runtime_r5 import (
    R5_TASK_FLOW_DB,
    R5RuntimeError,
    current_state_dir,
    resolve_paths,
)
from .state_store import StateStore, StateStoreError
from .task_flow import (
    StateStoreTaskFlowStore,
    TaskFlow,
    TaskFlowError,
    read_task_submit_records,
    task_flow_store_authorizer,
)

JOURNAL_FILENAME = "release_journal.json"
TASK_DB_FILENAME = R5_TASK_FLOW_DB
EXIT_LEDGER_FILENAME = "exit_ledger.sqlite"
JOURNAL_SCHEMA = "release-r5-journal-v1"
LEGACY_COMPAT_MARKER = "1.3.8 release record / release-r5-journal-v1"
_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
_REQUIREMENT_KEYS = frozenset(
    {
        "requirement_id",
        "task_id",
        "stage",
        "round",
        "project_id",
        "version",
        "candidate_id",
        "artifact_digest",
    }
)
_DEPENDENCY_MANIFESTS = (
    "pyproject.toml",
    "uv.lock",
    "requirements.txt",
    "constraints.txt",
    "poetry.lock",
)
_LEGACY_COMPAT = {
    "marker": LEGACY_COMPAT_MARKER,
    "journal_schema": JOURNAL_SCHEMA,
    "scope": (
        "R5 命令只读取项目私有 state/release_journal.json 的 R5 Journal；"
        "legacy 1.3.8 release/*.yaml 继续走原接口，不解析、不迁移、不双写。"
    ),
}


class ReleaseCliError(Exception):
    """Actionable fail-closed CLI error."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        obj: str = "",
        rule: str = "",
        alternative: str = "",
        evidence: str = "",
        details: Mapping[str, Any] | None = None,
        exit_code: int = 1,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.obj = obj
        self.rule = rule
        self.alternative = alternative
        self.evidence = evidence
        self.details = dict(details or {})
        self.exit_code = int(exit_code)

    def to_reason(self) -> dict[str, Any]:
        return _reason(
            self.code,
            self.message,
            obj=self.obj,
            rule=self.rule,
            alternative=self.alternative,
            evidence=self.evidence,
            details=self.details,
        )


def _reason(
    code: str,
    message: str,
    *,
    obj: str = "",
    rule: str = "",
    alternative: str = "",
    evidence: str = "",
    details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "code": code,
        "message": message,
        "object": obj,
        "rule": rule,
        "alternative": alternative,
        "evidence": evidence,
        "details": dict(details or {}),
    }


# ---------------------------------------------------------------------------
# State layout and project binding
# ---------------------------------------------------------------------------


def _store_root(store_root: str | Path | None) -> Path:
    if store_root is not None:
        return Path(store_root).expanduser().resolve()
    return default_store_root().expanduser().resolve()


def project_state_dir(project_id: str, *, store_root: str | Path | None = None) -> Path:
    """Private per-project state directory agreed with T026.

    Default layout: ``<home>/.meta-flow/projects/<project_id>/state`` (reusing
    the public ArtifactStore/T026 runtime convention).  ``store_root`` isolates
    verification runs outside the project tree.
    """

    return current_state_dir(project_home(_store_root(store_root), project_id), project_id)


def task_db_path(project_id: str, *, store_root: str | Path | None = None) -> Path:
    return project_state_dir(project_id, store_root=store_root) / TASK_DB_FILENAME


def journal_path(project_id: str, *, store_root: str | Path | None = None) -> Path:
    return project_state_dir(project_id, store_root=store_root) / JOURNAL_FILENAME


def exit_ledger_path(project_id: str, *, store_root: str | Path | None = None) -> Path:
    """Persistent RoadmapExit disposition ledger used for verified acceptances."""

    return project_state_dir(project_id, store_root=store_root) / EXIT_LEDGER_FILENAME


def resolve_project(
    project_dir: str | Path,
    *,
    store_root: str | Path | None = None,
) -> dict[str, Any]:
    """Resolve project identity and private state layout via T026 runtime."""

    try:
        paths = resolve_paths(project_dir, store_root=store_root)
    except R5RuntimeError as exc:
        raise ReleaseCliError(
            exc.code,
            exc.message,
            obj=exc.target,
            rule=exc.rule,
            alternative=exc.alternative,
            evidence=str(project_dir),
            details=exc.details,
        ) from exc
    return {
        "project_id": paths.project_id,
        "project_kind": paths.project_kind,
        "source": paths.identity_source,
        "project_dir": str(paths.project_dir),
        "store_root": str(paths.store_root),
        "project_home": str(paths.project_home),
        "state_dir": str(paths.state_dir),
        "task_db": str(paths.db_path),
        "journal": str(paths.state_dir / JOURNAL_FILENAME),
        "exit_ledger": str(paths.state_dir / EXIT_LEDGER_FILENAME),
    }


def _state_info(project: Mapping[str, Any]) -> dict[str, Any]:
    project_id = str(project.get("project_id") or "")
    if not project_id:
        return {}
    state_dir = project.get("state_dir")
    task_db = project.get("task_db")
    journal = project.get("journal")
    exit_ledger = project.get("exit_ledger")
    if not state_dir:
        root = project.get("store_root")
        state_dir = str(project_state_dir(project_id, store_root=root))
        task_db = str(task_db_path(project_id, store_root=root))
        journal = str(journal_path(project_id, store_root=root))
        exit_ledger = str(exit_ledger_path(project_id, store_root=root))
    return {
        "state_dir": str(state_dir),
        "task_db": str(task_db or Path(str(state_dir)) / TASK_DB_FILENAME),
        "journal": str(journal or Path(str(state_dir)) / JOURNAL_FILENAME),
        "exit_ledger": str(exit_ledger or Path(str(state_dir)) / EXIT_LEDGER_FILENAME),
    }


def _base_result(
    command: str,
    project: Mapping[str, Any] | None,
    *,
    ok: bool,
    exit_code: int,
) -> dict[str, Any]:
    return {
        "command": command,
        "r5": True,
        "ok": bool(ok),
        "exit_code": int(exit_code),
        "project": dict(project) if project else None,
        "state": _state_info(project) if project else {},
        "legacy_compat": dict(_LEGACY_COMPAT),
        "external_actions": False,
        "authorization": {
            "status": "not_performed",
            "grant_required": True,
            "receipt_cannot_authorize": True,
            "backend_calls": 0,
        },
        "reasons": [],
    }


def _error_result(command: str, error: ReleaseCliError) -> dict[str, Any]:
    result = _base_result(command, None, ok=False, exit_code=error.exit_code)
    result["reasons"] = [error.to_reason()]
    return result


# ---------------------------------------------------------------------------
# Candidate / actual distribution check
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DistributionCandidate:
    """Candidate rebuilt from real distribution files and HostAdapter render."""

    project: dict[str, Any]
    manifest: RuleManifest
    candidate: ReleaseCandidate
    report: CandidateCheckReport
    package: tuple[PackageEntry, ...]
    package_dir: Path
    embedded_dir: Path | None


def _binding_token(value: Any, field: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or any(char.isspace() or not char.isprintable() for char in value)
    ):
        raise ReleaseCliError(
            "INPUT_GAP",
            f"候选绑定字段 {field} 必须为非空无空白值",
            obj=field,
            rule="候选绑定字段必须完整、非空且格式合法",
            alternative=f"提供合法的 --{field.replace('_', '-')}",
            evidence=f"{field}={value!r}",
        )
    return value


def _validate_version(value: Any) -> str:
    text = _binding_token(value, "version")
    if not _VERSION_RE.match(text):
        raise ReleaseCliError(
            "INPUT_GAP",
            f"版本号不合法：{text!r}（必须为 x.y.z 三段数字）",
            obj="--version",
            rule="候选版本与规则版本必须为严格三段数字，不接受 v 前缀",
            alternative="提供类似 1.5.0 的版本号",
            evidence=f"version={text!r}",
        )
    return text


def _read_git_head(project_dir: Path) -> tuple[str | None, str | None]:
    """Best-effort local read of .git HEAD (no subprocess, no writes)."""

    git_path = project_dir / ".git"
    if git_path.is_file():
        try:
            line = git_path.read_text(encoding="utf-8").strip()
        except OSError:
            return None, None
        if not line.startswith("gitdir:"):
            return None, None
        raw = line.split(":", 1)[1].strip()
        git_dir = (project_dir / raw).resolve()
    elif git_path.is_dir():
        git_dir = git_path
    else:
        return None, None
    head_file = git_dir / "HEAD"
    if not head_file.is_file():
        return None, None
    try:
        head = head_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None, None
    if not head.startswith("ref:"):
        commit = head.strip()
        return None, commit if is_exact_object(commit) else None
    ref = head.split(":", 1)[1].strip()
    branch = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else None
    commit: str | None = None
    ref_file = git_dir / ref
    if ref_file.is_file():
        try:
            first = ref_file.read_text(encoding="utf-8").splitlines()
        except OSError:
            first = []
        if first:
            candidate = first[0].strip()
            if is_exact_object(candidate):
                commit = candidate
    if commit is None:
        packed = git_dir / "packed-refs"
        if packed.is_file():
            try:
                lines = packed.read_text(encoding="utf-8").splitlines()
            except OSError:
                lines = []
            for line in lines:
                if not line or line.startswith("#"):
                    continue
                parts = line.split()
                if len(parts) >= 2 and parts[1] == ref and is_exact_object(parts[0]):
                    commit = parts[0]
                    break
    return branch, commit


def _resolve_branch_commit(
    project_dir: Path,
    branch: str | None,
    commit: str | None,
) -> tuple[str, str]:
    detected_branch, detected_commit = _read_git_head(project_dir)
    explicit_branch = (branch or "").strip()
    explicit_commit = (commit or "").strip()
    if detected_commit and explicit_commit and explicit_commit != detected_commit:
        raise ReleaseCliError(
            "CANDIDATE_MISMATCH",
            "候选提交与项目当前 HEAD 不一致（换提交后旧候选/旧批准失效）",
            obj="--commit",
            rule="候选人身份必须绑定当前分支与精确提交",
            alternative="以当前检出提交重建候选，或切换到候选对应提交后重新核对",
            evidence=f"claimed={explicit_commit} head={detected_commit}",
        )
    if detected_branch and explicit_branch and explicit_branch != detected_branch:
        raise ReleaseCliError(
            "CANDIDATE_MISMATCH",
            "候选分支与项目当前分支不一致",
            obj="--branch",
            rule="只允许当前分支",
            alternative="切换到当前分支或按真实当前分支重新核对候选",
            evidence=f"claimed={explicit_branch} head={detected_branch}",
        )
    resolved_branch = explicit_branch or detected_branch
    resolved_commit = explicit_commit or detected_commit
    if not resolved_branch or not resolved_commit:
        raise ReleaseCliError(
            "CANDIDATE_INPUT_MISSING",
            "无法确定候选分支/提交（项目 .git HEAD 不可读或处于 detached HEAD）",
            obj="--branch/--commit",
            rule="候选人身份必须绑定当前分支与精确提交",
            alternative="显式提供 --branch <branch> --commit <40位对象ID>",
            evidence=f"branch={resolved_branch!r} commit={resolved_commit!r}",
        )
    if not is_exact_ref(f"{BRANCH_REF_PREFIX}{resolved_branch}"):
        raise ReleaseCliError(
            "INPUT_GAP",
            f"分支名不合法：{resolved_branch!r}",
            obj="--branch",
            rule="分支必须能组成合法精确引用 refs/heads/<branch>",
            alternative="提供合法分支名",
            evidence=f"branch={resolved_branch!r}",
        )
    if not is_exact_object(resolved_commit):
        raise ReleaseCliError(
            "INPUT_GAP",
            f"提交不是 40 位精确对象 ID：{resolved_commit!r}",
            obj="--commit",
            rule="候选人提交必须为精确对象 ID",
            alternative="提供 40 位小写十六进制提交 ID",
            evidence=f"commit={resolved_commit!r}",
        )
    return resolved_branch, resolved_commit


def _validate_package_paths(root: Path, manifest: RuleManifest) -> None:
    base = root.resolve()
    for expected in manifest.entries:
        target = (base / expected.file).resolve(strict=False)
        if target != base and base not in target.parents:
            raise ReleaseCliError(
                "OUT_OF_SCOPE",
                f"分发条目路径越出发行根：{expected.file}",
                obj=expected.file,
                rule="分发内容必须位于给定发行根内，禁止符号链接/路径穿越",
                alternative="核对发行根与规则清单路径",
                evidence=str(target),
            )


def _same_path(left: Path, right: Path) -> bool:
    try:
        if left.exists() and right.exists() and os.path.samefile(left, right):
            return True
    except OSError:
        pass
    try:
        return left.resolve(strict=False) == right.resolve(strict=False)
    except OSError:
        return False


def _ensure_independent_copy_root(
    package_root: Path,
    embedded_root: Path | None,
    manifest: RuleManifest,
) -> None:
    """Reject self-comparison via the same root or the same file/alias."""

    if embedded_root is None:
        return
    if _same_path(package_root, embedded_root):
        raise ReleaseCliError(
            "EMBEDDED_SELF_ALIAS",
            "内嵌副本目录与分发入口目录是同一路径（自身路径别名），不得拿受检入口自比",
            obj="--embedded-dir",
            rule="实际分发件必须从独立内嵌副本源读取；缺失、自身路径别名均阻断",
            alternative="提供与实际分发根不同的独立内嵌副本目录",
            evidence=f"package_dir={package_root} embedded_dir={embedded_root}",
        )
    for expected in manifest.entries:
        package_file = package_root / expected.file
        copy_file = embedded_root / expected.file
        if package_file.is_file() and copy_file.is_file() and _same_path(package_file, copy_file):
            raise ReleaseCliError(
                "EMBEDDED_SELF_ALIAS",
                f"内嵌副本与分发入口指向同一文件（自身路径别名）：{expected.file}",
                obj=expected.file,
                rule="内嵌副本必须独立读取；同一文件/硬链接/符号链接别名不得自比",
                alternative="从独立副本文件读取或重新生成同源内嵌副本",
                evidence=f"package={package_file} embedded={copy_file}",
            )


def _observed_build_inputs_digest(entries: Sequence[PackageEntry]) -> str:
    payload = [
        {
            "host": entry.host,
            "role": entry.role,
            "file": entry.file,
            "text": digest(entry.rendered_text, prefix=""),
            "copy": digest(entry.package_copy, prefix="") if entry.package_copy is not None else None,
        }
        for entry in sorted(entries, key=lambda item: (item.host, item.role, item.file))
    ]
    return digest(payload, prefix="build-inputs:")


def _observed_dependencies_digest(project_dir: Path) -> str:
    files: dict[str, str | None] = {}
    for name in _DEPENDENCY_MANIFESTS:
        manifest_path = project_dir / name
        if manifest_path.is_file():
            files[name] = "sha256:" + hashlib.sha256(manifest_path.read_bytes()).hexdigest()
        else:
            files[name] = None
    return digest(files, prefix="deps:")


def build_distribution_candidate(
    project_dir: str | Path,
    version: str,
    package_dir: str | Path,
    *,
    embedded_dir: str | Path | None = None,
    branch: str | None = None,
    commit: str | None = None,
    build_inputs_digest: str | None = None,
    dependencies_digest: str | None = None,
    verification_env: str | None = None,
    store_root: str | Path | None = None,
) -> DistributionCandidate:
    """Rebuild candidate identity and run real CheckCandidate on actual files."""

    project = resolve_project(project_dir, store_root=store_root)
    resolved_version = _validate_version(version)
    base_dir = Path(project["project_dir"])
    try:
        manifest = build_rule_manifest(
            project=project["project_id"],
            rule_version=resolved_version,
            project_kind=project["project_kind"],
        )
    except HostManifestError as exc:
        raise ReleaseCliError(
            "CANDIDATE_MANIFEST_DENIED",
            f"HostAdapter 无法生成权威规则清单：{exc}",
            obj="HostAdapter.Render",
            rule="权威清单必须来自唯一规则源且四角色两宿主齐全",
            alternative="修复渲染输入/规则源后重新核对",
            evidence=str(exc),
            details={"deny": exc.deny},
        ) from exc

    package_root = Path(package_dir).expanduser().resolve()
    if not package_root.is_dir():
        raise ReleaseCliError(
            "INPUT_GAP",
            f"分发目录不存在：{package_root}",
            obj="--package-dir",
            rule="候选核对必须读取实际分发内容",
            alternative="提供包含四角色两宿主入口文件的实际分发根目录",
            evidence=str(package_root),
        )
    embedded_root: Path | None = None
    if embedded_dir is not None:
        embedded_root = Path(embedded_dir).expanduser().resolve()
        if not embedded_root.is_dir():
            raise ReleaseCliError(
                "INPUT_GAP",
                f"内嵌副本目录不存在：{embedded_root}",
                obj="--embedded-dir",
                rule="内嵌副本必须来自实际分发内容",
                alternative="提供独立内嵌副本目录；缺失副本将按 copy_missing 阻断",
                evidence=str(embedded_root),
            )
    _validate_package_paths(package_root, manifest)
    if embedded_root is not None:
        _ensure_independent_copy_root(package_root, embedded_root, manifest)
        _validate_package_paths(embedded_root, manifest)

    try:
        actual_package = read_package_entries(
            manifest,
            package_root,
            embedded_copies_root=embedded_root,
        )
    except HostManifestError as exc:
        deny = dict(exc.deny) if isinstance(exc.deny, Mapping) else {}
        code = str(deny.get("code") or "PACKAGE_INVALID")
        raise ReleaseCliError(
            code,
            f"实际分发文件无法解析：{exc}",
            obj=str(deny.get("file") or package_root),
            rule="分发入口必须含版本头、受管规则正文与独立内嵌副本",
            alternative="核对分发内容与规则源后重新核对",
            evidence=str(exc),
            details={"deny": deny},
        ) from exc
    except OSError as exc:
        raise ReleaseCliError(
            "PACKAGE_UNREADABLE",
            f"实际分发文件不可读：{exc}",
            obj=str(package_root),
            rule="候选核对必须读取真实文件",
            alternative="核对分发目录与读取权限",
            evidence=str(package_root),
        ) from exc

    resolved_branch, resolved_commit = _resolve_branch_commit(base_dir, branch, commit)
    resolved_build_inputs = (
        _binding_token(build_inputs_digest, "build_inputs_digest")
        if build_inputs_digest
        else _observed_build_inputs_digest(actual_package)
    )
    resolved_dependencies = (
        _binding_token(dependencies_digest, "dependencies_digest")
        if dependencies_digest
        else _observed_dependencies_digest(base_dir)
    )
    resolved_env = _binding_token(verification_env or "local-cli", "verification_env")

    binding = CandidateBinding(
        project=project["project_id"],
        version=resolved_version,
        branch=resolved_branch,
        commit=resolved_commit,
        build_inputs_digest=resolved_build_inputs,
        dependencies_digest=resolved_dependencies,
        template_manifest_digest=manifest_digest(manifest),
        package_digest=package_digest(actual_package),
        embedded_copies_digest=embedded_copies_digest(actual_package),
        rule_version=manifest.rule_version,
        verification_env=resolved_env,
    )
    candidate = ReleaseCandidate(
        binding=binding,
        declared_candidate_id=binding.candidate_id(),
        package=actual_package,
    )
    report = CheckCandidate(
        candidate,
        manifest,
        mode="package",
        package=actual_package,
        evidence_valid=True,
    )
    return DistributionCandidate(
        project=project,
        manifest=manifest,
        candidate=candidate,
        report=report,
        package=tuple(actual_package),
        package_dir=package_root,
        embedded_dir=embedded_root,
    )


def _candidate_summary(built: DistributionCandidate) -> dict[str, Any]:
    return {
        "candidate_id": built.report.candidate_id,
        "declared_candidate_id": built.candidate.declared_candidate_id,
        "binding": built.candidate.binding.to_dict(),
        "manifest_digest": built.report.manifest_digest,
        "package_digest": built.report.package_digest,
        "package_dir": str(built.package_dir),
        "embedded_dir": str(built.embedded_dir) if built.embedded_dir is not None else None,
        "entries": len(built.package),
        "status": built.report.status,
        "evidence_valid": built.report.evidence_valid,
    }


def _finding_reasons(report: CandidateCheckReport) -> list[dict[str, Any]]:
    reasons: list[dict[str, Any]] = []
    for finding in report.findings:
        obj = finding.file or finding.rule_id or finding.field or ""
        reasons.append(
            _reason(
                "CANDIDATE_FINDING",
                f"{finding.kind}: {finding.detail}",
                obj=obj,
                rule="真实候选与实际分发内容必须与权威规则清单一致",
                alternative="按发现项修正/重建候选后重新核对",
                evidence=json.dumps(finding.to_dict(), ensure_ascii=False, sort_keys=True),
                details={"finding": finding.to_dict()},
            )
        )
    for unknown in report.unknown_versions:
        reasons.append(
            _reason(
                "CANDIDATE_UNKNOWN_VERSION",
                f"{unknown.reason}: {unknown.file}",
                obj=unknown.file,
                rule="缺版本头或版本无法解析单列 unknown，不得放行",
                alternative="按权威规则源重新渲染并写入版本头",
                evidence=json.dumps(unknown.to_dict(), ensure_ascii=False, sort_keys=True),
            )
        )
    return reasons


# ---------------------------------------------------------------------------
# Requirements and bound TaskFlow receipts
# ---------------------------------------------------------------------------


def _load_requirements(path: str | Path) -> tuple[PrerequisiteRequirement, ...]:
    requirement_path = Path(path).expanduser().resolve()
    if not requirement_path.is_file():
        raise ReleaseCliError(
            "INPUT_GAP",
            f"发布要求文件不存在：{requirement_path}",
            obj="--requirements",
            rule="预检必须显式声明任务提交要求集",
            alternative="提供 requirements JSON/YAML 文件",
            evidence=str(requirement_path),
        )
    try:
        text = requirement_path.read_text(encoding="utf-8")
        raw = (
            json.loads(text)
            if requirement_path.suffix.lower() == ".json"
            else yaml.safe_load(text)
        )
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise ReleaseCliError(
            "INPUT_INVALID",
            f"发布要求文件无法解析：{exc}",
            obj=str(requirement_path),
            rule="要求文件必须为合法 JSON/YAML",
            alternative="修正要求文件格式后重试",
            evidence=str(requirement_path),
        ) from exc
    if isinstance(raw, Mapping):
        extra_keys = set(raw) - {"requirements"}
        if extra_keys:
            raise ReleaseCliError(
                "INPUT_INVALID",
                f"要求文件包含未授权字段：{sorted(extra_keys)}",
                obj="--requirements",
                rule="用户只能提供要求集；不得提供预检判定、回执、记录或授权",
                alternative="仅提交 requirements 列表（task_id/stage/artifact_digest 等）",
                evidence=f"keys={sorted(raw)}",
            )
        items = raw.get("requirements")
    else:
        items = raw
    if not isinstance(items, list) or not items:
        raise ReleaseCliError(
            "INPUT_INVALID",
            "要求文件必须包含非空 requirements 列表",
            obj="--requirements",
            rule="预检必须声明至少一个任务提交要求",
            alternative="提供 requirements 列表",
            evidence=str(requirement_path),
        )
    requirements: list[PrerequisiteRequirement] = []
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise ReleaseCliError(
                "INPUT_INVALID",
                f"requirements[{index}] 必须为对象",
                obj=f"requirements[{index}]",
                rule="要求项必须为结构化对象",
                alternative="修正要求项类型",
                evidence=str(requirement_path),
            )
        unknown = set(item) - _REQUIREMENT_KEYS
        if unknown:
            raise ReleaseCliError(
                "INPUT_INVALID",
                f"requirements[{index}] 包含未授权字段：{sorted(unknown)}",
                obj=f"requirements[{index}]",
                rule="不得在要求文件中注入 verdict/ok/grant/receipt/records 等字段",
                alternative="仅保留任务/阶段/轮次/产物摘要等要求字段",
                evidence=f"unknown={sorted(unknown)}",
            )
        req_id = str(item.get("requirement_id") or f"req-{index + 1}").strip()
        task_id = item.get("task_id")
        stage = item.get("stage")
        artifact_digest = item.get("artifact_digest")
        if not isinstance(task_id, str) or not task_id.strip():
            raise ReleaseCliError(
                "INPUT_INVALID",
                f"requirements[{index}] 缺少 task_id",
                obj=f"requirements[{index}]",
                rule="要求项必须绑定任务",
                alternative="补充 task_id",
                evidence=str(requirement_path),
            )
        if not isinstance(stage, str) or not stage.strip():
            raise ReleaseCliError(
                "INPUT_INVALID",
                f"requirements[{index}] 缺少 stage",
                obj=f"requirements[{index}]",
                rule="要求项必须绑定阶段",
                alternative="补充 stage（如 S1）",
                evidence=str(requirement_path),
            )
        if not isinstance(artifact_digest, str) or not artifact_digest.strip():
            raise ReleaseCliError(
                "INPUT_INVALID",
                f"requirements[{index}] 缺少 artifact_digest",
                obj=f"requirements[{index}]",
                rule="要求项必须绑定发布要求产物摘要，不得用回执自身摘要回填",
                alternative="提供已批准产物摘要 artifact_digest",
                evidence=str(requirement_path),
            )
        round_value = item.get("round")
        if round_value is not None and (
            not isinstance(round_value, int) or isinstance(round_value, bool)
        ):
            raise ReleaseCliError(
                "INPUT_INVALID",
                f"requirements[{index}].round 必须为整数",
                obj=f"requirements[{index}]",
                rule="轮次必须为整数或省略",
                alternative="提供整数轮次",
                evidence=f"round={round_value!r}",
            )
        optional: dict[str, str | None] = {}
        for key in ("project_id", "version", "candidate_id"):
            value = item.get(key)
            if value is None:
                optional[key] = None
            elif isinstance(value, str) and value.strip():
                optional[key] = value.strip()
            else:
                raise ReleaseCliError(
                    "INPUT_INVALID",
                    f"requirements[{index}].{key} 必须为非空字符串",
                    obj=f"requirements[{index}]",
                    rule="可选绑定字段必须为合法字符串",
                    alternative=f"修正或省略 {key}",
                    evidence=f"{key}={value!r}",
                )
        requirements.append(
            PrerequisiteRequirement(
                requirement_id=req_id,
                task_id=task_id.strip(),
                stage=stage.strip(),
                round=round_value,
                project_id=optional["project_id"],
                version=optional["version"],
                candidate_id=optional["candidate_id"],
                artifact_digest=artifact_digest.strip(),
            )
        )
    return tuple(requirements)


def _record_summary(record: Any) -> dict[str, Any]:
    return {
        "task_id": record.task_id,
        "stage": record.stage,
        "round": record.round,
        "receipt_id": record.receipt_id,
        "receipt_state": record.receipt_state,
        "receipt_state_detail": record.receipt_state_detail,
        "artifact_digest": record.artifact_digest,
        "current_stage": record.current_stage,
        "current_round": record.current_round,
        "task_revision": record.task_revision,
        "revision": record.revision,
        "task_open": record.task_open,
        "task_result": record.task_result,
        "source_digest_valid": record.source_digest_valid(),
    }


def _project_state_dir(project: Mapping[str, Any]) -> Path:
    value = project.get("state_dir")
    if value:
        return Path(str(value))
    return project_state_dir(
        str(project["project_id"]), store_root=project.get("store_root")
    )


def _project_db_path(project: Mapping[str, Any]) -> Path:
    value = project.get("task_db")
    if value:
        return Path(str(value))
    return _project_state_dir(project) / TASK_DB_FILENAME


def _project_journal_path(project: Mapping[str, Any]) -> Path:
    value = project.get("journal")
    if value:
        return Path(str(value))
    return _project_state_dir(project) / JOURNAL_FILENAME


def _load_task_records(
    project: Mapping[str, Any],
    requirements: Sequence[PrerequisiteRequirement],
    version: str,
) -> tuple[tuple[Any, ...], Path]:
    project_id = str(project["project_id"])
    db_path = _project_db_path(project)
    if not db_path.is_file():
        raise ReleaseCliError(
            "TASK_DB_MISSING",
            "绑定项目的 TaskFlow 生产任务库不存在，无法重读提交事实",
            obj=str(db_path),
            rule="发布前置必须从绑定项目任务库重查提交事实，不得信任 JSON 自报回执",
            alternative="先用真实 TaskFlow 在生产 state_dir 完成当前任务提交，再运行预检",
            evidence=f"task_db={db_path}",
        )
    store: StateStore | None = None
    try:
        store = StateStore(
            project_id,
            db_path,
            authorizer=task_flow_store_authorizer,
            create=False,
        )
        records: list[Any] = []
        from .task_links import index_tasks
        rows = store.list_entities(project_id, kinds=["task_flow_task"])
        links = index_tasks(project_id, ((row["id"],row["data"]) for row in rows))
        for requirement in requirements:
            link = links.get(requirement.task_id)
            if not link:
                continue  # PrecheckRelease reports the missing receipt.
            bound_version = link["release_version"] or link.get("target_version")
            if bound_version and bound_version != version:
                raise ReleaseCliError(
                    "INPUT_GAP", "发布任务与候选版本不一致", obj=requirement.task_id,
                    rule="release_version", alternative="核对当前版本的正式任务",
                    evidence=bound_version,
                )
            ref = requirement.requirement_id
            if (link["waived"] or (ref.startswith("REQ-")
                                   and ref not in link["inputs"]["requirements"])):
                raise ReleaseCliError(
                    "INPUT_GAP", "任务未正式关联该需求或含人工免审，不能作为独立复核依据",
                    obj=requirement.task_id, rule="structured_requirement_and_review",
                    alternative="核实任务需求关联和本轮独立复核证据", evidence=ref,
                )
        for task_id in sorted({item.task_id for item in requirements}):
            records.extend(read_task_submit_records(store, project_id, task_id=task_id))
        return tuple(records), db_path
    except (StateStoreError, TaskFlowError, ValueError, KeyError, TypeError) as exc:
        raise ReleaseCliError(
            "TASK_DB_UNREADABLE",
            f"读取绑定项目 TaskFlow 任务库失败：{exc}",
            obj=str(db_path),
            rule="任务库必须属于当前项目且可读一致",
            alternative="修复任务库或由 manager 核实后重试",
            evidence=f"{type(exc).__name__}: {exc}",
        ) from exc
    finally:
        if store is not None:
            store.close()


def _open_task_flow_readonly(
    project: Mapping[str, Any],
) -> tuple[StateStore, TaskFlow, Path]:
    project_id = str(project["project_id"])
    db_path = _project_db_path(project)
    if not db_path.is_file():
        raise ReleaseCliError(
            "TASK_DB_MISSING",
            "绑定项目的 TaskFlow 生产任务库不存在，无法读取退出事实",
            obj=str(db_path),
            rule="R5 退出入口必须读取真实 TaskFlow 事实；不得把缺失库当作零任务",
            alternative="先用真实 TaskFlow 写入任务事实，或走 legacy 原退出接口",
            evidence=f"task_db={db_path}",
        )
    store: StateStore | None = None
    try:
        store = StateStore(
            project_id,
            db_path,
            authorizer=task_flow_store_authorizer,
            create=False,
        )
        task_store = StateStoreTaskFlowStore(store, project_id)
        flow = TaskFlow(store=task_store)
        return store, flow, db_path
    except (StateStoreError, TaskFlowError) as exc:
        if store is not None:
            store.close()
        raise ReleaseCliError(
            "TASK_DB_UNREADABLE",
            f"读取绑定项目 TaskFlow 事实失败：{exc}",
            obj=str(db_path),
            rule="任务库必须属于当前项目且可读一致",
            alternative="修复任务库或由 manager 核实后重试",
            evidence=f"{type(exc).__name__}: {exc}",
        ) from exc


# ---------------------------------------------------------------------------
# Preflight / candidate check
# ---------------------------------------------------------------------------


def run_candidate_check(
    *,
    project_dir: str | Path,
    version: str,
    package_dir: str | Path,
    embedded_dir: str | Path | None = None,
    branch: str | None = None,
    commit: str | None = None,
    build_inputs_digest: str | None = None,
    dependencies_digest: str | None = None,
    verification_env: str | None = None,
    store_root: str | Path | None = None,
) -> dict[str, Any]:
    built = build_distribution_candidate(
        project_dir,
        version,
        package_dir,
        embedded_dir=embedded_dir,
        branch=branch,
        commit=commit,
        build_inputs_digest=build_inputs_digest,
        dependencies_digest=dependencies_digest,
        verification_env=verification_env,
        store_root=store_root,
    )
    ok = bool(built.report.status == "pass" and built.report.evidence_valid)
    reasons = [] if ok else _finding_reasons(built.report)
    result = _base_result(
        "release-r5 check",
        built.project,
        ok=ok,
        exit_code=0 if ok else 1,
    )
    result.update(
        {
            "version": built.manifest.rule_version,
            "candidate": _candidate_summary(built),
            "candidate_report": built.report.to_dict(),
            "reasons": reasons,
            "next_owner": "manager" if ok else "worker/manager",
            "user_final_decision_required": True,
        }
    )
    return result


def run_preflight(
    *,
    project_dir: str | Path,
    version: str,
    package_dir: str | Path,
    embedded_dir: str | Path | None = None,
    requirements_path: str | Path | None = None,
    branch: str | None = None,
    commit: str | None = None,
    build_inputs_digest: str | None = None,
    dependencies_digest: str | None = None,
    verification_env: str | None = None,
    store_root: str | Path | None = None,
) -> dict[str, Any]:
    built = build_distribution_candidate(
        project_dir,
        version,
        package_dir,
        embedded_dir=embedded_dir,
        branch=branch,
        commit=commit,
        build_inputs_digest=build_inputs_digest,
        dependencies_digest=dependencies_digest,
        verification_env=verification_env,
        store_root=store_root,
    )
    project_id = built.project["project_id"]
    requirements = _load_requirements(requirements_path) if requirements_path else ()
    db_path = _project_db_path(built.project)
    records: tuple[Any, ...] = ()
    if requirements:
        records, db_path = _load_task_records(
            built.project,
            requirements,
            built.manifest.rule_version,
        )
    precheck = PrecheckRelease(
        candidate=built.candidate,
        candidate_report=built.report,
        requirements=requirements,
        records=records,
        project=project_id,
        version=built.manifest.rule_version,
    )
    reasons = [reason.to_dict() for reason in precheck.reasons]
    if built.report.status != "pass" and not reasons:
        reasons = _finding_reasons(built.report)
    ok = bool(
        precheck.ok
        and built.report.status == "pass"
        and built.report.evidence_valid is True
        and not reasons
    )
    receipt_states: dict[str, int] = {}
    for record in records:
        receipt_states[record.receipt_state] = receipt_states.get(record.receipt_state, 0) + 1
    result = _base_result(
        "release-r5 preflight",
        built.project,
        ok=ok,
        exit_code=0 if ok else 1,
    )
    result.update(
        {
            "version": built.manifest.rule_version,
            "candidate": _candidate_summary(built),
            "candidate_report": built.report.to_dict(),
            "requirements": [requirement.to_dict() for requirement in requirements],
            "task_records": {
                "source": "bound-project-state-store",
                "task_db": str(db_path),
                "task_db_found": db_path.is_file(),
                "count": len(records),
                "receipt_states": receipt_states,
                "records": [_record_summary(record) for record in records],
            },
            "precheck": precheck.to_dict(),
            "reasons": reasons,
            "next_owner": "manager/user",
            "user_final_decision_required": True,
            "release_execution_performed": False,
        }
    )
    return result


# ---------------------------------------------------------------------------
# Journal readback / recovery preflight
# ---------------------------------------------------------------------------


def _load_journal(project: Mapping[str, Any]) -> tuple[Journal, Path, bool, list[str]]:
    path = _project_journal_path(project)
    found = path.is_file()
    try:
        journal = Journal(path)
    except (ValueError, OSError) as exc:
        raise ReleaseCliError(
            "JOURNAL_INVALID",
            f"发布 Journal 无法读取或 schema 不受支持：{exc}",
            obj=str(path),
            rule="只读取 release-r5-journal-v1；legacy/未知/损坏记录不静默降级",
            alternative="核实并恢复合法 R5 Journal，或继续使用 legacy 原接口",
            evidence=f"{type(exc).__name__}: {exc}",
        ) from exc
    return journal, path, found, list(journal.operation_ids())


def _journal_auth_status(record: Mapping[str, Any] | None) -> dict[str, Any]:
    now = datetime.now(UTC)
    if not isinstance(record, Mapping):
        return {
            "status": "missing",
            "valid_now": False,
            "expired": False,
            "revoked": False,
            "allowed": False,
            "permit_retry": False,
            "expires_at": None,
            "grant_id": None,
            "user": None,
        }
    auth = record.get("authorization")
    if not isinstance(auth, Mapping):
        return {
            "status": "missing",
            "valid_now": False,
            "expired": False,
            "revoked": False,
            "allowed": False,
            "permit_retry": False,
            "expires_at": None,
            "grant_id": None,
            "user": None,
        }
    allowed = auth.get("allowed") is True and auth.get("status") == "allowed"
    revoked = auth.get("revoked") is True
    expires_raw = auth.get("expires_at")
    expires_at: str | None = str(expires_raw) if expires_raw is not None else None
    expired = False
    time_valid = True
    if expires_raw is None:
        time_valid = False
    else:
        try:
            expires = parse_time(expires_raw)
        except (ValueError, TypeError):
            time_valid = False
        else:
            expired = now > expires
    if not allowed:
        status = "not_allowed"
    elif not time_valid:
        status = "invalid_time"
    elif revoked:
        status = "revoked"
    elif expired:
        status = "expired"
    else:
        status = "valid"
    return {
        "status": status,
        "valid_now": status == "valid",
        "expired": expired,
        "revoked": revoked,
        "allowed": allowed,
        "permit_retry": auth.get("permit_retry") is True,
        "expires_at": expires_at,
        "grant_id": auth.get("grant_id"),
        "user": auth.get("user"),
    }


def _auth_reason(auth: Mapping[str, Any], operation_id: str) -> dict[str, Any] | None:
    status = str(auth.get("status") or "missing")
    from .release_r5.authorize import grant_dialog_hint

    if status == "valid":
        return None
    mapping = {
        "missing": (
            "AUTH_MISSING",
            "Journal 缺少用户授权记录，不能恢复或执行",
            "任务回执不得充当授权",
        ),
        "expired": (
            "AUTH_EXPIRED",
            "Journal 中授权已过期，不得续作或恢复执行",
            "由用户按当前候选与精确目标重新授权",
        ),
        "revoked": (
            "AUTH_REVOKED",
            "Journal 中授权已撤销，不得续作",
            "由用户重新授权",
        ),
        "not_allowed": (
            "AUTH_NOT_ALLOWED",
            "Journal 中授权决定未被允许",
            "回到 Authorize 核对授权范围后由用户重新授权",
        ),
        "invalid_time": (
            "AUTH_TIME_INVALID",
            "Journal 中授权有效期无法解析",
            "由用户签发带合法 ISO-8601 有效期的授权",
        ),
    }
    code, message, alternative = mapping[status]
    return _reason(
        code,
        message,
        obj=operation_id,
        rule="过期/撤销/缺失授权不得执行或恢复外部动作",
        alternative=grant_dialog_hint(alternative),
        evidence=f"auth_status={status} expires_at={auth.get('expires_at')}",
    )


def _exit_ledger_for(project: Mapping[str, Any]) -> Path:
    value = project.get("exit_ledger")
    if value:
        return Path(str(value))
    return _project_state_dir(project) / EXIT_LEDGER_FILENAME


def _read_exit_ledger_rows(
    project: Mapping[str, Any],
    *,
    roadmap: str | None,
) -> tuple[tuple[Mapping[str, Any], ...], Path, bool, str | None]:
    path = _exit_ledger_for(project)
    found = path.is_file()
    if not found:
        return (), path, False, None
    try:
        rows = read_persisted_dispositions(
            path,
            project=str(project["project_id"]),
            roadmap=roadmap,
        )
    except PersistedLedgerError as exc:
        return (), path, True, str(exc)
    return tuple(rows), path, True, None


def _acceptance_refs(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        values: Sequence[Any] = (value,)
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        values = value
    else:
        return ()
    out: list[str] = []
    for item in values:
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
    return tuple(out)


_RELEASE_DISPOSITION_MODES = {
    "release_partial": "partial",
    "release_published": "published",
    "release_unpublished": "unpublished",
}


def _persisted_disposition_fields(
    row: Mapping[str, Any],
    *,
    release_id: str,
    base_revision: int,
    project_id: str,
) -> tuple[dict[str, Any] | None, str | None]:
    if str(row.get("item_id") or "") != release_id:
        return None, "处置记录 item_id 与发布记录不一致"
    if str(row.get("project") or project_id) != project_id:
        return None, "处置记录项目与当前绑定项目不一致"
    if str(row.get("action") or "") != "verify":
        return None, "处置记录不是核验动作（verify）"
    try:
        stored_base = int(row.get("base_revision"))
        stored_revision = int(row.get("revision"))
    except (TypeError, ValueError):
        return None, "处置记录修订号非法"
    if stored_base != int(base_revision):
        return None, f"处置记录基于旧修订 {stored_base}，当前发布修订为 {base_revision}"
    disposition = row.get("disposition")
    if not isinstance(disposition, Mapping):
        return None, "处置记录缺少结构化 disposition"
    override = disposition.get("override")
    receipt = disposition.get("receipt")
    port_result = disposition.get("port_result")
    if not isinstance(override, Mapping):
        return None, "处置记录缺少核验 override"
    if not isinstance(receipt, Mapping):
        return None, "处置记录缺少核验回执（未知凭据）"
    if not isinstance(port_result, Mapping) or port_result.get("verified") is not True:
        return None, "处置端口未确认核验（未知凭据）"
    if str(disposition.get("action") or "") != "verify":
        return None, "处置记录动作不是 verify"
    classification = str(disposition.get("classification") or "")
    mode = _RELEASE_DISPOSITION_MODES.get(classification)
    if mode is None:
        return None, f"处置记录分类不是受支持的发布核验结果：{classification or '缺失'}"
    override_status = str(override.get("status") or "")
    if override_status != mode:
        return None, (
            f"核验 override 状态 {override_status or '缺失'} 与处置分类 "
            f"{classification} 不一致"
        )
    if override.get("verified") is not True:
        return None, "核验 override 未标记 verified=true"
    receipt_status = str(receipt.get("status") or "").strip().lower()
    if receipt_status and receipt_status != mode:
        return None, (
            f"核验回执状态 {receipt_status} 与核验 override 状态 {mode} 不一致"
        )
    verified_by = str(override.get("verified_by") or "").strip()
    receipt_verified_by = str(receipt.get("verified_by") or "").strip()
    if not verified_by or not receipt_verified_by:
        return None, "核验回执缺少 verified_by（未知凭据）"
    if verified_by != receipt_verified_by:
        return None, "核验人 override 与回执不一致"
    verified_at_raw = override.get("verified_at")
    if verified_at_raw in (None, ""):
        return None, "核验 override 缺少 verified_at"
    try:
        parse_time(verified_at_raw)
    except (TypeError, ValueError):
        return None, "核验时间无法解析"
    override_release_id = str(override.get("release_id") or "").strip()
    if override_release_id != release_id:
        return None, (
            f"核验 override 绑定发布记录 {override_release_id or '缺失'}，"
            f"与当前发布记录 {release_id} 不一致"
        )
    evidence_refs = _acceptance_refs(override.get("evidence_refs"))
    if not evidence_refs:
        evidence_refs = _acceptance_refs(receipt.get("evidence_refs"))
    fields = receipt.get("fields")
    if not evidence_refs and isinstance(fields, Mapping):
        evidence_refs = _acceptance_refs(fields.get("evidence_refs"))
    deadline = override.get("remediation_deadline")
    raw_receipts = override.get("receipts")
    receipts = (
        [str(item).strip() for item in raw_receipts if str(item).strip()]
        if isinstance(raw_receipts, Sequence)
        and not isinstance(raw_receipts, (str, bytes))
        else []
    )
    raw_steps = override.get("steps")
    steps = (
        list(raw_steps)
        if isinstance(raw_steps, Sequence)
        and not isinstance(raw_steps, (str, bytes))
        else []
    )
    version = str(override.get("version") or "").strip()
    candidate_id = str(override.get("candidate_id") or "").strip() or None
    manifest_digest = str(override.get("manifest_digest") or "").strip() or None
    return (
        {
            "base_revision": stored_base,
            "revision": stored_revision,
            "classification": classification,
            "mode": mode,
            "verified_by": verified_by,
            "verified_at": str(verified_at_raw),
            "evidence_refs": list(evidence_refs),
            "receipt_id": str(receipt.get("receipt_id") or "").strip() or None,
            "owner": str(override.get("remediation_owner") or "").strip(),
            "deadline": str(deadline).strip() if deadline not in (None, "") else None,
            "version": version,
            "candidate_id": candidate_id,
            "manifest_digest": manifest_digest,
            "receipts": receipts,
            "steps": steps,
        },
        None,
    )


def _disposition_binding_mismatch(
    envelope: Mapping[str, Any],
    record: Any,
) -> str | None:
    record_version = str(getattr(record, "version", "") or "").strip()
    if envelope["version"] and record_version and envelope["version"] != record_version:
        return f"持久处置版本 {envelope['version']} 与当前发布版本 {record_version} 不一致"
    record_candidate = str(getattr(record, "candidate_id", "") or "").strip()
    if (
        envelope["candidate_id"]
        and record_candidate
        and envelope["candidate_id"] != record_candidate
    ):
        return (
            f"持久处置候选 {envelope['candidate_id']} 与当前发布候选 "
            f"{record_candidate} 不一致"
        )
    record_digest = str(getattr(record, "manifest_digest", "") or "").strip()
    if (
        envelope["manifest_digest"]
        and record_digest
        and envelope["manifest_digest"] != record_digest
    ):
        return (
            f"持久处置清单摘要 {envelope['manifest_digest']} 与当前发布清单 "
            f"{record_digest} 不一致"
        )
    return None


def _validate_persisted_acceptance(
    row: Mapping[str, Any],
    *,
    release_id: str,
    base_revision: int,
    project_id: str,
    record: Any,
) -> tuple[dict[str, Any] | None, str | None]:
    envelope, error = _persisted_disposition_fields(
        row,
        release_id=release_id,
        base_revision=base_revision,
        project_id=project_id,
    )
    if envelope is None:
        return None, error
    if envelope["mode"] != "partial":
        return None, "处置记录分类不是部分成功发布核验"
    owner = envelope["owner"]
    if not owner:
        return None, "核验 override 缺少 remediation_owner 承接人"
    evidence_refs = envelope["evidence_refs"]
    if not evidence_refs:
        return None, "核验缺少可核实证据引用"
    mismatch = _disposition_binding_mismatch(envelope, record)
    if mismatch is not None:
        return None, mismatch
    return (
        {
            "item_id": release_id,
            "base_revision": envelope["base_revision"],
            "revision": envelope["revision"],
            "owner": owner,
            "deadline": envelope["deadline"],
            "verified_by": envelope["verified_by"],
            "verified_at": envelope["verified_at"],
            "evidence_refs": list(evidence_refs),
            "receipt_id": envelope["receipt_id"],
            "classification": "release_partial",
            "source": "persisted-exit-ledger-disposition",
        },
        None,
    )


def _validate_record_verify_disposition(
    envelope: Mapping[str, Any],
) -> str | None:
    mode = str(envelope["mode"])
    if mode == "published":
        if not str(envelope["manifest_digest"] or "").strip():
            return "published 核验处置缺少 manifest_digest"
        if not str(envelope["version"] or "").strip():
            return "published 核验处置缺少 version"
        step_receipt = any(
            isinstance(step, Mapping)
            and str(step.get("status") or "").strip().lower() == "done"
            and step.get("verified") is True
            and str(step.get("receipt") or "").strip()
            for step in envelope["steps"]
        )
        if not envelope["receipts"] and not step_receipt:
            return "published 核验处置缺少核实回执"
        return None
    if mode == "unpublished":
        if envelope["receipts"] and not envelope["steps"]:
            return "unpublished 核验处置存在未解释的发布回执"
        return None
    return f"不支持的发布核验处置分类：{envelope['classification']}"


def _resolve_persisted_disposition(
    row: Mapping[str, Any],
    *,
    record: Any,
    project_id: str,
    ledger_path: Path,
    key_name: str,
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any] | None]:
    release_id = str(record.release_id)
    base_info: dict[str, Any] = {
        key_name: release_id,
        "ledger_path": str(ledger_path),
    }
    envelope, error = _persisted_disposition_fields(
        row,
        release_id=release_id,
        base_revision=record.revision,
        project_id=project_id,
    )
    if envelope is None:
        info = {**base_info, "status": "invalid", "reason": error}
        issue = _ledger_reason(
            "REMEDIATION_ACCEPTANCE_INVALID",
            f"持久退出账本处置不满足可核实条件：{error}",
            ledger_path,
            details={key_name: release_id, "reason": error},
        )
        return info, None, issue
    record_status = str(record.status)
    mode = str(envelope["mode"])
    if mode != record_status:
        reason = (
            f"持久处置分类 {envelope['classification']}（{mode}）与当前发布记录状态 "
            f"{record_status or 'unknown'} 不一致；历史处置不作为当前承接或核验依据，"
            "不改变当前发布状态"
        )
        return (
            {
                **base_info,
                "status": "ignored-not-applicable",
                "reason": reason,
                "rule": "持久承接/核验必须与当前发布记录状态与生命周期一致",
                "alternative": (
                    "按当前发布记录状态重新核实并写入新的 verify 处置；"
                    "历史处置保留但不应用"
                ),
                "classification": envelope["classification"],
                "record_status": record_status,
                "revision": envelope["revision"],
                "verified_by": envelope["verified_by"],
                "verified_at": envelope["verified_at"],
                "evidence_refs": list(envelope["evidence_refs"]),
                "source": "persisted-exit-ledger-disposition",
                "applied": False,
            },
            None,
            None,
        )
    mismatch = _disposition_binding_mismatch(envelope, record)
    if mismatch is not None:
        reason = f"{mismatch}；历史处置不作为当前承接或核验依据，不改变当前发布状态"
        return (
            {
                **base_info,
                "status": "ignored-not-applicable",
                "reason": reason,
                "rule": "持久承接/核验必须与当前发布记录状态与生命周期一致",
                "alternative": (
                    "按当前候选/版本重新核实并写入新的 verify 处置；"
                    "历史处置保留但不应用"
                ),
                "classification": envelope["classification"],
                "record_status": record_status,
                "revision": envelope["revision"],
                "verified_by": envelope["verified_by"],
                "verified_at": envelope["verified_at"],
                "evidence_refs": list(envelope["evidence_refs"]),
                "source": "persisted-exit-ledger-disposition",
                "applied": False,
            },
            None,
            None,
        )
    if mode == "partial":
        validated, error = _validate_persisted_acceptance(
            row,
            release_id=release_id,
            base_revision=record.revision,
            project_id=project_id,
            record=record,
        )
        if validated is None:
            info = {**base_info, "status": "invalid", "reason": error}
            issue = _ledger_reason(
                "REMEDIATION_ACCEPTANCE_INVALID",
                f"持久接收证据不满足可核实条件：{error}",
                ledger_path,
                details={key_name: release_id, "reason": error},
            )
            return info, None, issue
        return (
            {
                **base_info,
                "status": "verified-persistent",
                "owner": validated["owner"],
                "verified_by": validated["verified_by"],
                "verified_at": validated["verified_at"],
                "evidence_refs": validated["evidence_refs"],
                "source": validated["source"],
                "revision": validated["revision"],
                "classification": "release_partial",
                "applied": True,
            },
            validated,
            None,
        )
    error = _validate_record_verify_disposition(envelope)
    if error is not None:
        info = {**base_info, "status": "invalid", "reason": error}
        issue = _ledger_reason(
            "REMEDIATION_ACCEPTANCE_INVALID",
            f"持久退出账本处置不满足可核实条件：{error}",
            ledger_path,
            details={key_name: release_id, "reason": error},
        )
        return info, None, issue
    return (
        {
            **base_info,
            "status": "verified-persistent-readonly",
            "classification": envelope["classification"],
            "record_status": record_status,
            "verified_by": envelope["verified_by"],
            "verified_at": envelope["verified_at"],
            "evidence_refs": list(envelope["evidence_refs"]),
            "source": "persisted-exit-ledger-disposition",
            "revision": envelope["revision"],
            "applied": False,
        },
        None,
        None,
    )


def _apply_acceptance(record: Any, acceptance: Mapping[str, Any]) -> Any:
    details = dict(getattr(record, "details", {}) or {})
    details["remediation_acceptance"] = {
        "owner": acceptance["owner"],
        "verified_by": acceptance["verified_by"],
        "verified_at": acceptance["verified_at"],
        "evidence_refs": list(acceptance.get("evidence_refs") or ()),
        "source": acceptance["source"],
        "revision": acceptance.get("revision"),
    }
    return replace(
        record,
        remediation_owner=acceptance["owner"],
        remediation_deadline=acceptance.get("deadline"),
        remediation_evidence=tuple(acceptance.get("evidence_refs") or ()),
        details=details,
    )


def _acceptance_override(acceptance: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "remediation_owner": acceptance["owner"],
        "remediation_deadline": acceptance.get("deadline"),
        "verified_by": acceptance["verified_by"],
        "verified_at": acceptance["verified_at"],
        "evidence_refs": list(acceptance.get("evidence_refs") or ()),
        "acceptance_source": acceptance["source"],
    }


def _remediation_proposal(
    owner: str | None,
    deadline: str | None,
    evidence: Sequence[str] | None,
) -> dict[str, Any] | None:
    if owner is None and deadline is None and not evidence:
        return None
    return {
        "owner": owner,
        "deadline": deadline,
        "evidence": list(evidence or ()),
        "accepted": False,
        "reason": (
            "自报 owner/期限/证据仅为调用方提议，必须由持久退出账本中的可核实核验处置"
            "（verify + verified_by/verified_at + 证据 + port 确认）确认承接"
        ),
    }


def _ledger_reason(
    code: str,
    message: str,
    path: Path,
    *,
    details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return _reason(
        code,
        message,
        obj=str(path),
        rule="只有持久、可核实的接收证据才能认定承接；自报或未知凭据保持阻断",
        alternative="核实并修复持久退出账本/核验处置，或保留阻塞交 manager 查证",
        evidence=str(path),
        details=details,
    )


def _proposal_reason(
    proposal: Mapping[str, Any] | None,
    obj: str,
) -> dict[str, Any] | None:
    if not proposal:
        return None
    return _reason(
        "REMEDIATION_PROPOSAL_NOT_ACCEPTED",
        "命令参数中的 remediation owner/期限/证据只是自报提议，"
        "不能使 partial 被认定已承接或可关闭",
        obj=obj,
        rule="自报承接不能替代持久可核实的接收证据",
        alternative="在绑定项目持久退出账本中登记经核实的 verify 处置后再预检",
        evidence=json.dumps(proposal, ensure_ascii=False, sort_keys=True),
    )


def run_recover(
    *,
    project_dir: str | Path,
    operation_id: str,
    version: str,
    package_dir: str | Path | None = None,
    embedded_dir: str | Path | None = None,
    branch: str | None = None,
    commit: str | None = None,
    build_inputs_digest: str | None = None,
    dependencies_digest: str | None = None,
    verification_env: str | None = None,
    remediation_owner: str | None = None,
    remediation_deadline: str | None = None,
    remediation_evidence: Sequence[str] = (),
    store_root: str | Path | None = None,
) -> dict[str, Any]:
    project = resolve_project(project_dir, store_root=store_root)
    project_id = project["project_id"]
    resolved_version = _validate_version(version)
    journal, path, found, operation_ids = _load_journal(project)
    if not isinstance(operation_id, str) or not operation_id.strip():
        raise ReleaseCliError(
            "INPUT_GAP",
            "operation_id 不能为空",
            obj="--operation-id",
            rule="恢复读回必须指定操作号",
            alternative="提供 Journal 中的 operationId",
            evidence=str(operation_id),
        )
    op_id = operation_id.strip()
    report: CandidateCheckReport | None = None
    if package_dir is not None:
        built = build_distribution_candidate(
            project_dir,
            version,
            package_dir,
            embedded_dir=embedded_dir,
            branch=branch,
            commit=commit,
            build_inputs_digest=build_inputs_digest,
            dependencies_digest=dependencies_digest,
            verification_env=verification_env,
            store_root=store_root,
        )
        report = built.report
    record = journal.get(op_id)
    release_record = release_record_from_reconcile(
        journal,
        op_id,
        version=resolved_version,
        candidate_report=report,
        expected_project=project_id,
        expected_candidate_id=report.candidate_id if report is not None else None,
    )
    proposal = _remediation_proposal(
        remediation_owner,
        remediation_deadline,
        remediation_evidence,
    )
    ledger_rows, ledger_path, ledger_found, ledger_error = _read_exit_ledger_rows(
        project,
        roadmap=None,
    )
    acceptance: dict[str, Any] | None = None
    acceptance_info: dict[str, Any] = {
        "status": "missing",
        "item_id": release_record.release_id,
        "ledger_path": str(ledger_path),
        "ledger_found": ledger_found,
    }
    ledger_issues: list[dict[str, Any]] = []
    if ledger_error is not None:
        ledger_issues.append(
            _ledger_reason(
                "EXIT_LEDGER_INVALID",
                f"持久退出账本无法只读读取：{ledger_error}",
                ledger_path,
            )
        )
    else:
        matches = [
            row
            for row in ledger_rows
            if str(row.get("item_id") or "") == release_record.release_id
        ]
        if len(matches) > 1:
            reason_text = "持久退出账本中存在多条同发布记录处置"
            acceptance_info.update({"status": "invalid", "reason": reason_text})
            ledger_issues.append(
                _ledger_reason(
                    "REMEDIATION_ACCEPTANCE_INVALID",
                    f"{reason_text}：{release_record.release_id}",
                    ledger_path,
                    details={
                        "item_id": release_record.release_id,
                        "count": len(matches),
                    },
                )
            )
        elif len(matches) == 1:
            entry, validated, issue = _resolve_persisted_disposition(
                matches[0],
                record=release_record,
                project_id=project_id,
                ledger_path=ledger_path,
                key_name="item_id",
            )
            acceptance_info.update(entry)
            if issue is not None:
                ledger_issues.append(issue)
            if validated is not None:
                acceptance = validated
                release_record = _apply_acceptance(release_record, validated)
    evaluation = evaluate_release(
        release_record,
        override=_acceptance_override(acceptance) if acceptance is not None else None,
    )
    raw_blockers = evaluation.get("blocking_reasons") or ()
    blockers: list[dict[str, Any]] = []
    for item in raw_blockers:
        if hasattr(item, "to_dict"):
            blockers.append(item.to_dict())
        elif isinstance(item, Mapping):
            blockers.append(dict(item))
        else:
            blockers.append({"code": "BLOCKING", "message": str(item)})
    validation_errors = [
        str(item)
        for item in (release_record.details.get("validation_errors") or ())
    ]
    auth = _journal_auth_status(record)
    record_status = str(record.get("status")) if isinstance(record, Mapping) else None
    reasons: list[dict[str, Any]] = list(blockers)
    reasons.extend(ledger_issues)
    proposal_reason = _proposal_reason(proposal, op_id)
    if proposal_reason is not None:
        reasons.append(proposal_reason)
    if record is None:
        reasons.append(
            _reason(
                "JOURNAL_OPERATION_MISSING",
                f"Journal 中不存在操作 {op_id}，不能推定发布或恢复完成",
                obj=op_id,
                rule="缺账本/回执不得补空或伪造成功",
                alternative="核对 operationId 与绑定项目 Journal；未知先查证",
                evidence=f"journal={path} operation_ids={operation_ids}",
            )
        )
    if validation_errors:
        reasons.append(
            _reason(
                "RELEASE_FACT_INVALID",
                "发布事实账本校验未通过，发布状态按 unknown 阻断",
                obj=op_id,
                rule="证据不完整不得发布成功或错误关闭",
                alternative="按 validation_errors 补齐权威账本事实或独立核查",
                evidence=",".join(validation_errors),
                details={"validation_errors": validation_errors},
            )
        )
    facts_ok = bool(
        record is not None
        and not blockers
        and not validation_errors
        and not ledger_issues
        and release_record.verified is True
        and release_record.status in {"published", "partial", "unpublished"}
    )
    completed_historical = bool(record_status == "complete" and facts_ok)
    if not completed_historical:
        auth_reason = _auth_reason(auth, op_id)
        if auth_reason is not None:
            reasons.append(auth_reason)
    resumable = bool(
        record is not None
        and record_status in {"intent", "partial", "not_applied", "incomplete"}
        and auth["valid_now"]
        and not validation_errors
        and not ledger_issues
    )
    if record_status == "not_applied" and not auth["permit_retry"]:
        resumable = False
        reasons.append(
            _reason(
                "RETRY_NOT_AUTHORIZED",
                "观察确认尚未实施，但原授权未包含重试许可",
                obj=op_id,
                rule="未获重试许可不得继续",
                alternative="由用户在原授权中明确 permit_retry 或重新授权",
                evidence=f"permit_retry={auth['permit_retry']}",
            )
        )
    idempotent_replay = bool(record_status == "complete" and facts_ok)
    ok = bool(facts_ok and (completed_historical or auth["valid_now"]))
    if not ok and not reasons:
        reasons.append(
            _reason(
                "RELEASE_FACT_INVALID",
                "发布恢复读回未通过，不能执行或推定完成",
                obj=op_id,
                rule="证据不完整不得发布成功或错误关闭",
                alternative="按 blockers/validation_errors 补齐事实或重新授权",
                evidence=f"record_status={record_status} release_status={release_record.status}",
            )
        )
    result = _base_result(
        "release-r5 recover",
        project,
        ok=ok,
        exit_code=0 if ok else 1,
    )
    result.update(
        {
            "operation_id": op_id,
            "version": resolved_version,
            "journal": {
                "path": str(path),
                "found": found,
                "schema": JOURNAL_SCHEMA,
                "operation_ids": operation_ids,
                "record_status": record_status,
                "event_count": len(record.get("events", [])) if isinstance(record, Mapping) else 0,
            },
            "exit_ledger": {
                "path": str(ledger_path),
                "found": ledger_found,
                "read_only": True,
                "error": ledger_error,
            },
            "remediation_acceptance": acceptance_info,
            "remediation_proposals": proposal,
            "release_record": jsonable(release_record),
            "release_evaluation": jsonable(evaluation),
            "command_status": {
                "ok": ok,
                "exit_code": 0 if ok else 1,
                "scope": "recovery readback command status (read-only, no execution)",
            },
            "authorization": {
                "status": auth["status"],
                "valid_now": auth["valid_now"],
                "expired": auth["expired"],
                "revoked": auth["revoked"],
                "allowed": auth["allowed"],
                "permit_retry": auth["permit_retry"],
                "expires_at": auth["expires_at"],
                "grant_id": auth["grant_id"],
                "user": auth["user"],
                "readback_only": True,
                "grant_required": True,
                "receipt_cannot_authorize": True,
                "backend_calls": 0,
            },
            "resumable": resumable,
            "idempotent_replay": idempotent_replay,
            "execution_performed": False,
            "writes": [],
            "reasons": reasons,
            "next_owner": "user" if auth["status"] in {"expired", "revoked", "missing"} else "manager/user",
        }
    )
    return result


# ---------------------------------------------------------------------------
# Exit preflight / readback
# ---------------------------------------------------------------------------


def _release_records_from_journal(
    project: Mapping[str, Any],
    *,
    version: str | None,
    operation_ids: Sequence[str],
    report: CandidateCheckReport | None,
) -> tuple[list[Any], Journal, Path, bool, list[str]]:
    project_id = str(project["project_id"])
    journal, path, found, journal_ids = _load_journal(project)
    op_ids = list(dict.fromkeys(operation_ids)) if operation_ids else list(journal_ids)
    records = [
        release_record_from_reconcile(
            journal,
            op_id,
            version=(version or ""),
            candidate_report=report,
            expected_project=project_id,
            expected_candidate_id=report.candidate_id if report is not None else None,
        )
        for op_id in op_ids
    ]
    return records, journal, path, found, journal_ids


def run_exit(
    *,
    project_dir: str | Path,
    roadmap: str,
    rev: int,
    phase: str,
    operation_ids: Sequence[str] = (),
    version: str | None = None,
    package_dir: str | Path | None = None,
    embedded_dir: str | Path | None = None,
    branch: str | None = None,
    commit: str | None = None,
    build_inputs_digest: str | None = None,
    dependencies_digest: str | None = None,
    verification_env: str | None = None,
    remediation_owner: str | None = None,
    remediation_deadline: str | None = None,
    remediation_evidence: Sequence[str] = (),
    store_root: str | Path | None = None,
) -> dict[str, Any]:
    project = resolve_project(project_dir, store_root=store_root)
    project_id = project["project_id"]
    if phase not in PHASES:
        raise ReleaseCliError(
            "INPUT_GAP",
            f"未知阶段：{phase!r}",
            obj="--phase",
            rule="退出阶段必须为 P1–P6 之一",
            alternative="提供真实阶段 P1–P6",
            evidence=f"phase={phase!r}",
        )
    if not isinstance(roadmap, str) or not roadmap.strip():
        raise ReleaseCliError(
            "INPUT_GAP",
            "缺少路标 ID",
            obj="--roadmap",
            rule="退出必须绑定路标",
            alternative="提供 --roadmap（如 R5）",
            evidence=f"roadmap={roadmap!r}",
        )
    roadmap_id = roadmap.strip()
    if isinstance(rev, bool) or not isinstance(rev, int):
        raise ReleaseCliError(
            "INPUT_GAP",
            f"路标修订必须为整数：{rev!r}",
            obj="--rev",
            rule="退出必须以最新读取修订核对",
            alternative="提供整数 --rev",
            evidence=f"rev={rev!r}",
        )
    resolved_version = _validate_version(version) if version else None
    if package_dir is not None and not resolved_version:
        raise ReleaseCliError(
            "INPUT_GAP",
            "提供 --package-dir 时必须同时提供 --version",
            obj="--package-dir",
            rule="候选报告必须绑定候选版本与真实分发内容",
            alternative="补充 --version 或省略 --package-dir（此时 published 判定为 unknown）",
            evidence="version=None",
        )
    report: CandidateCheckReport | None = None
    if package_dir is not None and resolved_version is not None:
        built = build_distribution_candidate(
            project_dir,
            resolved_version,
            package_dir,
            embedded_dir=embedded_dir,
            branch=branch,
            commit=commit,
            build_inputs_digest=build_inputs_digest,
            dependencies_digest=dependencies_digest,
            verification_env=verification_env,
            store_root=store_root,
        )
        report = built.report

    release_records, _journal, journal_file, journal_found, journal_ids = (
        _release_records_from_journal(
            project,
            version=resolved_version,
            operation_ids=operation_ids,
            report=report,
        )
    )
    proposal = _remediation_proposal(
        remediation_owner,
        remediation_deadline,
        remediation_evidence,
    )
    ledger_rows, ledger_path, ledger_found, ledger_error = _read_exit_ledger_rows(
        project,
        roadmap=roadmap_id,
    )
    acceptance_rows: dict[str, tuple[Mapping[str, Any], dict[str, Any]]] = {}
    acceptance_info: list[dict[str, Any]] = []
    ledger_reasons: list[dict[str, Any]] = []
    if ledger_error is not None:
        ledger_reasons.append(
            _ledger_reason(
                "EXIT_LEDGER_INVALID",
                f"持久退出账本无法只读读取：{ledger_error}",
                ledger_path,
            )
        )
    else:
        for index, record in enumerate(release_records):
            matches = [
                row
                for row in ledger_rows
                if str(row.get("item_id") or "") == record.release_id
            ]
            if not matches:
                acceptance_info.append(
                    {
                        "release_id": record.release_id,
                        "status": "missing",
                        "ledger_path": str(ledger_path),
                        "ledger_found": ledger_found,
                    }
                )
                continue
            if len(matches) > 1:
                message = "持久退出账本中存在多条同发布记录处置"
                acceptance_info.append(
                    {
                        "release_id": record.release_id,
                        "status": "invalid",
                        "reason": message,
                        "ledger_path": str(ledger_path),
                    }
                )
                ledger_reasons.append(
                    _ledger_reason(
                        "REMEDIATION_ACCEPTANCE_INVALID",
                        f"{message}：{record.release_id}",
                        ledger_path,
                        details={
                            "release_id": record.release_id,
                            "count": len(matches),
                        },
                    )
                )
                continue
            row = matches[0]
            entry, validated, issue = _resolve_persisted_disposition(
                row,
                record=record,
                project_id=project_id,
                ledger_path=ledger_path,
                key_name="release_id",
            )
            acceptance_info.append(entry)
            if issue is not None:
                ledger_reasons.append(issue)
                continue
            if validated is None:
                continue
            updated = _apply_acceptance(record, validated)
            release_records[index] = updated
            acceptance_rows[record.release_id] = (row, validated)
    preflight_ledger = ExitLedger(":memory:")
    if acceptance_rows:
        with preflight_ledger.transaction() as conn:
            for release_id, (row, validated) in acceptance_rows.items():
                preflight_ledger.record_disposition(
                    conn,
                    exit_id="cli-readonly-exit-preflight",
                    project=project_id,
                    roadmap=roadmap_id,
                    item_id=release_id,
                    base_revision=int(validated["base_revision"]),
                    revision=int(validated["revision"]),
                    action="verify",
                    disposition=dict(row["disposition"]),
                    at=str(row.get("updated_at") or datetime.now(UTC).isoformat()),
                )
    store, flow, db_path = _open_task_flow_readonly(project)
    try:
        extra = ExitWorldSnapshot(
            project=project_id,
            roadmap=roadmap_id,
            rev=rev,
            phase=phase,
            current_phase=phase,
            releases=tuple(release_records),
            release_manifest_missing=False,
        )
        facts_source = TaskFlowFactsSource(
            flow,
            project_id,
            roadmap_id,
            rev=rev,
            phase=phase,
            extra=extra,
            include_closed=True,
        )
        engine = RoadmapExit(
            project_id,
            facts_source=facts_source,
            ledger=preflight_ledger,
            snapshot_port=InMemorySnapshotPort(),
            disposition_port=LocalDispositionPort(),
            authorized_user=None,
        )
        prepared = engine.PrepareExit(roadmap_id, rev, phase)
        task_count = len(flow.tasks())
    finally:
        store.close()

    release_items = [
        item for item in prepared.items if item.kind in {"release", "release_manifest"}
    ]
    release_blocked = any(item.blocking for item in release_items)
    release_unknown = any(record.status == "unknown" for record in release_records)
    release_facts_ok = not release_blocked and not release_unknown
    ledger_ok = not ledger_reasons
    blockers = [blocker.to_dict() for blocker in prepared.blockers]
    reasons = list(blockers)
    reasons.extend(ledger_reasons)
    if proposal is not None and any(
        record.status == "partial" for record in release_records
    ) and not acceptance_rows:
        proposal_reason = _proposal_reason(
            proposal,
            ",".join(record.release_id for record in release_records) or "release",
        )
        if proposal_reason is not None:
            reasons.append(proposal_reason)
    validation_details: dict[str, list[str]] = {}
    for record in release_records:
        errors = [str(item) for item in (record.details.get("validation_errors") or ())]
        if errors:
            validation_details[record.release_id] = errors
    if validation_details:
        for release_id, errors in validation_details.items():
            reasons.append(
                _reason(
                    "RELEASE_FACT_INVALID",
                    "发布账本事实校验未通过，发布状态按 unknown 阻断",
                    obj=release_id,
                    rule="证据不完整不得发布成功或错误关闭",
                    alternative="补齐权威账本事实或独立核查后再关闭",
                    evidence=",".join(errors),
                    details={"validation_errors": errors},
                )
            )
    ok = bool(release_facts_ok and ledger_ok)
    closable = bool(not prepared.blockers and ledger_ok)
    blocking_codes = {blocker.code for blocker in prepared.blockers}
    blocking_codes.update(
        str(reason.get("code"))
        for reason in ledger_reasons
        if str(reason.get("code") or "").strip()
    )
    if validation_details:
        blocking_codes.add("RELEASE_FACT_INVALID")
    release_state = prepared.manifest_summary.get("release_state")
    result = _base_result(
        "release-r5 exit",
        project,
        ok=ok,
        exit_code=0 if ok else 1,
    )
    result.update(
        {
            "roadmap": roadmap_id,
            "rev": rev,
            "phase": phase,
            "version": resolved_version,
            "journal": {
                "path": str(journal_file),
                "found": journal_found,
                "schema": JOURNAL_SCHEMA,
                "operation_ids": journal_ids,
            },
            "exit_ledger": {
                "path": str(ledger_path),
                "found": ledger_found,
                "read_only": True,
                "error": ledger_error,
            },
            "remediation_acceptances": sorted(
                acceptance_info, key=lambda item: str(item.get("release_id") or "")
            ),
            "remediation_proposals": proposal,
            "task_facts": {
                "source": "bound-project-taskflow-state-store",
                "task_db": str(db_path),
                "task_count": task_count,
            },
            "release_records": [jsonable(record) for record in release_records],
            "release_state": release_state,
            "release_items": [item.to_dict() for item in release_items],
            "release_facts_ok": release_facts_ok,
            "prepared": {
                "exit_id": prepared.exit_id,
                "status": prepared.status,
                "frozen": prepared.frozen,
                "manifest_digest": prepared.manifest_digest,
                "snapshot_watermark": prepared.snapshot_watermark,
                "manifest_summary": prepared.manifest_summary,
                "skipped": list(prepared.skipped),
                "delivered": list(prepared.delivered),
                "source_recommendations": list(prepared.source_recommendations),
                "ignored_old_authorizations": list(prepared.ignored_old_authorizations),
                "blockers": blockers,
                "remaining_owners": [
                    dict(owner) for owner in prepared.remaining_owners
                ] if hasattr(prepared, "remaining_owners") else [],
            },
            "command_status": {
                "ok": ok,
                "exit_code": 0 if ok else 1,
                "scope": (
                    "release fact readback/preflight command status; "
                    "command status is distinct from the exit judgment"
                ),
            },
            "exit_decision": {
                "closable": closable,
                "closed": False,
                "release_state": release_state,
                "blocking_codes": sorted(blocking_codes),
                "user_final_decision_required": True,
                "scope": (
                    "roadmap exit judgment (read-only preflight); "
                    "no write, close or external action performed"
                ),
            },
            "closable": closable,
            "closed": False,
            "writes": [],
            "validation_details": validation_details,
            "reasons": reasons,
            "next_owner": "manager/user",
            "user_final_decision_required": True,
        }
    )
    return result


# ---------------------------------------------------------------------------
# argparse registration and handlers
# ---------------------------------------------------------------------------


def _option_strings(parser: argparse.ArgumentParser) -> set[str]:
    strings: set[str] = set()
    for action in getattr(parser, "_actions", ()):
        strings.update(getattr(action, "option_strings", ()) or ())
    return strings


def _add_option_if_missing(
    parser: argparse.ArgumentParser,
    *flags: str,
    **kwargs: Any,
) -> None:
    existing = _option_strings(parser)
    if any(flag in existing for flag in flags):
        return
    parser.add_argument(*flags, **kwargs)


def _subparser_choices(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    for action in getattr(parser, "_actions", ()):
        if hasattr(action, "choices") and hasattr(action, "add_parser"):
            return dict(action.choices or {})
    return {}


def _add_subcommand(
    parser: argparse.ArgumentParser,
    name: str,
    **kwargs: Any,
) -> argparse.ArgumentParser | None:
    for action in getattr(parser, "_actions", ()):
        if hasattr(action, "add_parser") and hasattr(action, "choices"):
            return action.add_parser(name, **kwargs)
    return None


def _add_candidate_args(
    parser: argparse.ArgumentParser,
    *,
    version_required: bool = False,
    include_version: bool = True,
    include_requirements: bool = False,
    include_recover: bool = False,
) -> None:
    _add_option_if_missing(parser, "--project-dir", default=".")
    _add_option_if_missing(parser, "--store-root", default=None)
    if include_version:
        _add_option_if_missing(
            parser,
            "--version",
            required=version_required,
            default=None if not version_required else None,
        )
    _add_option_if_missing(parser, "--package-dir")
    _add_option_if_missing(
        parser,
        "--embedded-dir",
        help="独立内嵌规则副本目录（缺失/同一路径或文件别名将阻断）",
    )
    _add_option_if_missing(parser, "--branch")
    _add_option_if_missing(parser, "--commit")
    _add_option_if_missing(parser, "--build-inputs-digest")
    _add_option_if_missing(parser, "--dependencies-digest")
    _add_option_if_missing(parser, "--verification-env")
    if include_requirements:
        _add_option_if_missing(parser, "--requirements")
    if include_recover:
        _add_option_if_missing(parser, "--operation-id", required=True)
        _add_option_if_missing(
            parser,
            "--remediation-owner",
            help="自报承接提议（不足以认定承接，需持久账本中可核实核验处置）",
        )
        _add_option_if_missing(parser, "--remediation-deadline")
        _add_option_if_missing(
            parser, "--remediation-evidence", action="append", default=None
        )
    _add_option_if_missing(parser, "--json", action="store_true")


def _add_exit_args(
    parser: argparse.ArgumentParser,
    *,
    required: bool,
) -> None:
    _add_option_if_missing(parser, "--project-dir", default=".")
    _add_option_if_missing(parser, "--store-root", default=None)
    _add_option_if_missing(parser, "--roadmap", required=required)
    _add_option_if_missing(parser, "--rev", type=int, required=required)
    _add_option_if_missing(parser, "--phase", choices=list(PHASES), required=required)
    _add_option_if_missing(parser, "--operation-id", action="append", default=None)
    _add_option_if_missing(parser, "--version")
    _add_option_if_missing(parser, "--package-dir")
    _add_option_if_missing(
        parser,
        "--embedded-dir",
        help="独立内嵌规则副本目录（缺失/同一路径或文件别名将阻断）",
    )
    _add_option_if_missing(parser, "--branch")
    _add_option_if_missing(parser, "--commit")
    _add_option_if_missing(parser, "--build-inputs-digest")
    _add_option_if_missing(parser, "--dependencies-digest")
    _add_option_if_missing(parser, "--verification-env")
    _add_option_if_missing(
        parser,
        "--remediation-owner",
        help="自报承接提议（不足以认定承接，需持久账本中可核实核验处置）",
    )
    _add_option_if_missing(parser, "--remediation-deadline")
    _add_option_if_missing(parser, "--remediation-evidence", action="append", default=None)
    _add_option_if_missing(parser, "--json", action="store_true")


def _emit(result: Mapping[str, Any], as_json: bool) -> int:
    if as_json:
        print(json.dumps(jsonable(result), ensure_ascii=False, indent=2, sort_keys=True, default=str))
    else:
        status = "OK" if result.get("ok") else "DENIED"
        print(f"mf {result.get('command')}: {status} (exit={result.get('exit_code')})")
        project = result.get("project") or {}
        if project:
            print(
                f"  project={project.get('project_id')} kind={project.get('project_kind')} "
                f"dir={project.get('project_dir')}"
            )
        candidate = result.get("candidate") or {}
        if candidate:
            print(f"  candidate={candidate.get('candidate_id')} status={candidate.get('status')}")
        if result.get("release_state"):
            print(f"  release_state={result.get('release_state')} closable={result.get('closable')}")
        for reason in result.get("reasons") or ():
            print(
                f"  - {reason.get('code')}: {reason.get('message')} "
                f"| rule={reason.get('rule')} | next={reason.get('alternative')}"
            )
    return int(result.get("exit_code", 1 if not result.get("ok") else 0))


def _run_handler(command: str, func: Any, args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    try:
        result = func(args)
    except ReleaseCliError as exc:
        return _emit(_error_result(command, exc), as_json)
    return _emit(result, as_json)


def _cmd_preflight(args: argparse.Namespace) -> int:
    def _call(_args: argparse.Namespace) -> dict[str, Any]:
        version = getattr(_args, "version", None)
        package_dir = getattr(_args, "package_dir", None)
        if not version:
            raise ReleaseCliError(
                "INPUT_GAP",
                "缺少 --version",
                obj="--version",
                rule="R5 预检必须绑定目标候选版本",
                alternative="提供 --version <x.y.z>",
                evidence="version=None",
            )
        if not package_dir:
            raise ReleaseCliError(
                "INPUT_GAP",
                "缺少 --package-dir",
                obj="--package-dir",
                rule="候选预检必须读取实际分发内容",
                alternative="提供实际分发根目录 --package-dir",
                evidence="package_dir=None",
            )
        return run_preflight(
            project_dir=getattr(_args, "project_dir", "."),
            version=version,
            package_dir=package_dir,
            embedded_dir=getattr(_args, "embedded_dir", None),
            requirements_path=getattr(_args, "requirements", None),
            branch=getattr(_args, "branch", None),
            commit=getattr(_args, "commit", None),
            build_inputs_digest=getattr(_args, "build_inputs_digest", None),
            dependencies_digest=getattr(_args, "dependencies_digest", None),
            verification_env=getattr(_args, "verification_env", None),
            store_root=getattr(_args, "store_root", None),
        )

    return _run_handler("release-r5 preflight", _call, args)


def _cmd_check(args: argparse.Namespace) -> int:
    def _call(_args: argparse.Namespace) -> dict[str, Any]:
        version = getattr(_args, "version", None)
        package_dir = getattr(_args, "package_dir", None)
        if not version:
            raise ReleaseCliError(
                "INPUT_GAP",
                "缺少 --version",
                obj="--version",
                rule="候选核对必须绑定目标候选版本",
                alternative="提供 --version <x.y.z>",
                evidence="version=None",
            )
        if not package_dir:
            raise ReleaseCliError(
                "INPUT_GAP",
                "缺少 --package-dir",
                obj="--package-dir",
                rule="候选核对必须读取实际分发内容",
                alternative="提供实际分发根目录 --package-dir",
                evidence="package_dir=None",
            )
        return run_candidate_check(
            project_dir=getattr(_args, "project_dir", "."),
            version=version,
            package_dir=package_dir,
            embedded_dir=getattr(_args, "embedded_dir", None),
            branch=getattr(_args, "branch", None),
            commit=getattr(_args, "commit", None),
            build_inputs_digest=getattr(_args, "build_inputs_digest", None),
            dependencies_digest=getattr(_args, "dependencies_digest", None),
            verification_env=getattr(_args, "verification_env", None),
            store_root=getattr(_args, "store_root", None),
        )

    return _run_handler("release-r5 check", _call, args)


def _cmd_recover(args: argparse.Namespace) -> int:
    def _call(_args: argparse.Namespace) -> dict[str, Any]:
        operation_id = getattr(_args, "operation_id", None)
        version = getattr(_args, "version", None)
        if not operation_id:
            raise ReleaseCliError(
                "INPUT_GAP",
                "缺少 --operation-id",
                obj="--operation-id",
                rule="恢复读回必须指定 Journal 操作号",
                alternative="提供 --operation-id",
                evidence="operation_id=None",
            )
        if not version:
            raise ReleaseCliError(
                "INPUT_GAP",
                "缺少 --version",
                obj="--version",
                rule="发布事实映射必须绑定版本",
                alternative="提供 --version <x.y.z>",
                evidence="version=None",
            )
        return run_recover(
            project_dir=getattr(_args, "project_dir", "."),
            operation_id=operation_id,
            version=version,
            package_dir=getattr(_args, "package_dir", None),
            embedded_dir=getattr(_args, "embedded_dir", None),
            branch=getattr(_args, "branch", None),
            commit=getattr(_args, "commit", None),
            build_inputs_digest=getattr(_args, "build_inputs_digest", None),
            dependencies_digest=getattr(_args, "dependencies_digest", None),
            verification_env=getattr(_args, "verification_env", None),
            remediation_owner=getattr(_args, "remediation_owner", None),
            remediation_deadline=getattr(_args, "remediation_deadline", None),
            remediation_evidence=getattr(_args, "remediation_evidence", None) or (),
            store_root=getattr(_args, "store_root", None),
        )

    return _run_handler("release-r5 recover", _call, args)


def _cmd_exit(args: argparse.Namespace) -> int:
    def _call(_args: argparse.Namespace) -> dict[str, Any]:
        if getattr(_args, "r5", False):
            if getattr(_args, "force", False):
                raise ReleaseCliError(
                    "INPUT_INVALID",
                    "R5 退出路径不接受 --force；用户逐项决定不可绕过",
                    obj="--force",
                    rule="退出必须走真实用户决定，不得强制跳过",
                    alternative="省略 --force，按 R5 退出预检与用户决定执行",
                    evidence="force=true",
                )
            if getattr(_args, "empty", False):
                raise ReleaseCliError(
                    "INPUT_INVALID",
                    "R5 退出路径不接受 legacy --empty；阶段必须是真实阶段",
                    obj="--empty",
                    rule="不能补空阶段或伪造退出阶段",
                    alternative="使用 --phase 指定真实阶段并走 R5 RoadmapExit",
                    evidence="empty=true",
                )
        roadmap_flag = getattr(_args, "roadmap", None)
        roadmap = roadmap_flag or getattr(_args, "roadmap_id", None)
        positional = getattr(_args, "roadmap_id", None)
        if roadmap_flag and positional and str(roadmap_flag) != str(positional):
            raise ReleaseCliError(
                "INPUT_INVALID",
                "位置路标与 --roadmap 不一致",
                obj="--roadmap",
                rule="退出必须绑定唯一真实路标",
                alternative="保持 roadmap_id 与 --roadmap 一致",
                evidence=f"positional={positional} flag={roadmap_flag}",
            )
        rev = getattr(_args, "rev", None)
        phase = getattr(_args, "phase", None)
        if rev is None:
            raise ReleaseCliError(
                "INPUT_GAP",
                "缺少 --rev",
                obj="--rev",
                rule="退出必须以最新读取修订核对",
                alternative="提供 --rev <整数>",
                evidence="rev=None",
            )
        if not phase:
            raise ReleaseCliError(
                "INPUT_GAP",
                "缺少 --phase",
                obj="--phase",
                rule="退出必须绑定真实阶段 P1–P6",
                alternative="提供 --phase P1..P6",
                evidence="phase=None",
            )
        return run_exit(
            project_dir=getattr(_args, "project_dir", "."),
            roadmap=str(roadmap or ""),
            rev=rev,
            phase=str(phase),
            operation_ids=getattr(_args, "operation_id", None) or (),
            version=getattr(_args, "version", None),
            package_dir=getattr(_args, "package_dir", None),
            embedded_dir=getattr(_args, "embedded_dir", None),
            branch=getattr(_args, "branch", None),
            commit=getattr(_args, "commit", None),
            build_inputs_digest=getattr(_args, "build_inputs_digest", None),
            dependencies_digest=getattr(_args, "dependencies_digest", None),
            verification_env=getattr(_args, "verification_env", None),
            remediation_owner=getattr(_args, "remediation_owner", None),
            remediation_deadline=getattr(_args, "remediation_deadline", None),
            remediation_evidence=getattr(_args, "remediation_evidence", None) or (),
            store_root=getattr(_args, "store_root", None),
        )

    return _run_handler("release-r5 exit", _call, args)


def _wrap_legacy_r5(
    parser: argparse.ArgumentParser,
    r5_handler: Any,
) -> None:
    original = parser.get_default("func")
    if original is None:
        return
    if getattr(original, "_mf_r5_wrapper", False):
        return

    def _dispatch(args: argparse.Namespace, _original: Any = original) -> int:
        if getattr(args, "r5", False):
            return r5_handler(args)
        return int(_original(args))

    _dispatch._mf_r5_wrapper = True  # type: ignore[attr-defined]
    _dispatch._mf_legacy_func = original  # type: ignore[attr-defined]
    parser.set_defaults(func=_dispatch)


def _attach_release_r5_variants(subparsers: Any) -> None:
    choices = getattr(subparsers, "choices", None)
    if not isinstance(choices, Mapping):
        return
    release_parser = choices.get("release")
    if release_parser is None:
        return
    release_sub = _subparser_choices(release_parser)
    preflight = release_sub.get("preflight")
    if preflight is not None:
        _add_option_if_missing(preflight, "--r5", action="store_true", help="使用 R5 真实服务路径（只读预检）")
        _add_candidate_args(
            preflight,
            include_requirements=True,
            include_recover=False,
        )
        _wrap_legacy_r5(preflight, _cmd_preflight)
    check = release_sub.get("check")
    if check is not None:
        _add_option_if_missing(check, "--r5", action="store_true", help="使用 R5 真实候选核对路径")
        _add_candidate_args(check)
        _wrap_legacy_r5(check, _cmd_check)
    if "recover" not in release_sub:
        recover_p = _add_subcommand(
            release_parser,
            "recover",
            help="R5 发布账本安全读回/恢复预检（只读，不执行外部动作）",
        )
        if recover_p is not None:
            _add_candidate_args(recover_p, include_version=True, include_recover=True)
            recover_p.set_defaults(func=_cmd_recover)


def _attach_exit_r5_variants(subparsers: Any) -> None:
    choices = getattr(subparsers, "choices", None)
    if not isinstance(choices, Mapping):
        return
    phase_parser = choices.get("phase")
    if phase_parser is not None:
        phase_exit = _subparser_choices(phase_parser).get("exit")
        if phase_exit is not None:
            _add_option_if_missing(
                phase_exit, "--r5", action="store_true", help="使用 R5 RoadmapExit 只读预检"
            )
            _add_exit_args(phase_exit, required=False)
            _wrap_legacy_r5(phase_exit, _cmd_exit)
    roadmap_parser = choices.get("roadmap")
    if roadmap_parser is not None:
        roadmap_close = _subparser_choices(roadmap_parser).get("close")
        if roadmap_close is not None:
            _add_option_if_missing(
                roadmap_close, "--r5", action="store_true", help="使用 R5 RoadmapExit 只读预检"
            )
            _add_exit_args(roadmap_close, required=False)
            _wrap_legacy_r5(roadmap_close, _cmd_exit)


def register(subparsers: Any) -> argparse.ArgumentParser | None:
    """Register R5 release/exit commands on the existing top-level subparsers.

    Call after all legacy commands are registered; legacy dispatch functions are
    preserved unchanged and only invoked when ``--r5`` is absent.
    """

    choices = getattr(subparsers, "choices", None)
    existing = choices.get("release-r5") if isinstance(choices, Mapping) else None
    r5_parser = existing
    if r5_parser is None:
        r5_parser = subparsers.add_parser(
            "release-r5",
            help="R5 发布预检、候选核对、恢复读回与退出预检（只读，无外部动作）",
        )
        r5_sub = r5_parser.add_subparsers(dest="action", required=True)

        preflight_p = r5_sub.add_parser(
            "preflight", help="重读绑定项目任务提交事实并核对真实候选/分发内容"
        )
        _add_candidate_args(preflight_p, include_requirements=True)
        preflight_p.set_defaults(func=_cmd_preflight)

        check_p = r5_sub.add_parser("check", help="按权威规则清单核对实际分发内容")
        _add_candidate_args(check_p)
        check_p.set_defaults(func=_cmd_check)

        recover_p = r5_sub.add_parser(
            "recover", help="读取持久 Journal 与 RoadmapExit 发布事实（只读恢复预检）"
        )
        _add_candidate_args(recover_p, include_version=True, include_recover=True)
        recover_p.set_defaults(func=_cmd_recover)

        exit_p = r5_sub.add_parser(
            "exit", help="用真实 TaskFlow 事实与 RoadmapExit 执行只读退出预检"
        )
        _add_exit_args(exit_p, required=True)
        exit_p.set_defaults(func=_cmd_exit)

    _attach_release_r5_variants(subparsers)
    _attach_exit_r5_variants(subparsers)
    return r5_parser


__all__ = [
    "EXIT_LEDGER_FILENAME",
    "JOURNAL_FILENAME",
    "JOURNAL_SCHEMA",
    "LEGACY_COMPAT_MARKER",
    "TASK_DB_FILENAME",
    "DistributionCandidate",
    "ReleaseCliError",
    "build_distribution_candidate",
    "exit_ledger_path",
    "journal_path",
    "project_state_dir",
    "register",
    "resolve_project",
    "run_candidate_check",
    "run_exit",
    "run_preflight",
    "run_recover",
    "task_db_path",
]

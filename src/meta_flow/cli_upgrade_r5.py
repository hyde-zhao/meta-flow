"""R5 upgrade/inventory/host CLI registration (T025, CHG-0045, DESIGN-R5-ENTRY).

``cli.py`` registers every legacy command first, then ``cli_r5.register`` calls
``cli_upgrade_r5.register(subparsers)`` once (top-level argparse subparsers).
This module adds:

* ``mf inventory inspect|compare|demo|candidate`` – real SP-07 read-only scans;
* ``mf host status|bind|probe`` – real HostAdapter disk read-back/Bind/Probe;
* ``mf upgrade-r5 plan|apply|resume|revert|reload`` – real SP-08 UpgradeService
  (Plan/Apply/Resume/Revert and disk reload evidence).

Legacy ``mf install``/``mf upgrade`` stay in ``install.py`` and ``cli.py``; they
are not reimplemented here.  Every handler emits structured JSON and fails
closed with a non-zero exit code on refusals.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import install_r5
from .host_adapter import (
    bind_installed,
    disk_probe_fixture,
    load_session_from_anchor,
    probe_installed,
    read_install_snapshot,
)
from .host_adapter.disk import current_install_session
from .inventory import compare as inventory_compare
from .inventory import inspect as inventory_inspect
from .inventory import resolve_session_id
from .inventory.fixtures import support_matrix
from .inventory.report import (
    export_sanitized,
    write_compare_evidence,
    write_inventory_evidence,
)
from .state_store import StateStore
from .upgrade_r5 import (
    Actor,
    PlanResult,
    Scope,
    UpgradeError,
    UpgradeService,
    derive_directory_id,
)

_ACTOR_DEFAULTS = {
    "role": "maintainer",
    "session_id": "session-cli-upgrade-r5",
}


def _emit(payload: Any, rc: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    return rc


_REINSTALL = "请先保留用户与 reviewer 定制，再对本项目全部重新安装最新版。"


def _fail(exc: Exception, *, upgrade: bool = False) -> int:
    from . import cli_r5

    if isinstance(exc, (UpgradeError,)) or hasattr(exc, "to_dict"):
        failure = cli_r5.error_payload(exc)
        code = failure["error"].get("code", "ERROR")
        rc = cli_r5._exit_code(code)
    else:
        failure = {
            "ok": False,
            "error": {
                "code": "ERROR",
                "message": str(exc) or exc.__class__.__name__,
                "rule": exc.__class__.__name__,
                "alternative": "修正输入或环境后重试；不静默降级",
                "next_owner": "manager",
            },
        }
        rc = 3
    if upgrade:
        failure["recovery"] = _REINSTALL
    print(json.dumps(failure, ensure_ascii=False, indent=2), file=sys.stderr)
    return rc


def _handler(func):
    def wrapper(args: argparse.Namespace) -> int:
        upgrade = getattr(args, "upgrade_action", None) in {"plan", "apply", "reload"}
        try:
            if upgrade:
                _bind_upgrade_session(args)
            result = func(args)
        except Exception as exc:  # noqa: BLE001 - CLI boundary fail-closed
            return _fail(exc, upgrade=upgrade)
        if isinstance(result, tuple) and len(result) == 2:
            payload, rc = result
            if upgrade and (rc or payload.get("status") == "partial"):
                payload["recovery"] = _REINSTALL
            return _emit(payload, rc)
        return _emit(result, 0)

    wrapper.__name__ = getattr(func, "__name__", "handler")
    return wrapper


def _choices(subparsers: Any) -> dict[str, Any]:
    choices = getattr(subparsers, "choices", None)
    if isinstance(choices, dict):
        return choices
    mapping = getattr(subparsers, "_name_parser_map", None)
    return mapping if isinstance(mapping, dict) else {}


def _get_or_add(subparsers: Any, name: str, **kwargs: Any) -> argparse.ArgumentParser:
    existing = _choices(subparsers).get(name)
    if existing is not None:
        return existing
    return subparsers.add_parser(name, **kwargs)


def _load_json(path: str | Path) -> Any:
    target = Path(path).expanduser()
    if not target.is_file():
        raise UpgradeError(
            "INPUT_GAP",
            f"文件不存在: {target}",
            {"path": str(target)},
        )
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise UpgradeError(
            "INPUT_INVALID",
            f"无法解析 JSON {target}: {exc}",
            {"path": str(target)},
        ) from exc


# ---------------------------------------------------------------------------
# mf inventory
# ---------------------------------------------------------------------------


def _cmd_inventory_inspect(args: argparse.Namespace) -> dict[str, Any]:
    session_id = getattr(args, "session_id", None) or resolve_session_id(
        env=os.environ
    )
    report = inventory_inspect(
        args.machine_alias,
        args.project_binding,
        args.scope,
        args.host,
        snapshot_root=args.snapshot_root,
        workspace_rel=args.workspace_rel,
        global_templates_rel=args.global_templates_rel,
        authorized_roots=args.authorized_root,
        now=args.now,
        session_id=session_id,
    )
    payload = export_sanitized(report)
    if args.evidence_root:
        paths = write_inventory_evidence(report, args.evidence_root, args.run)
        payload["evidence"] = paths
    return {"ok": True, "report": payload}


def _cmd_inventory_compare(args: argparse.Namespace) -> dict[str, Any]:
    observations: list[Any] = []
    for path_text in args.observations:
        data = _load_json(path_text)
        if isinstance(data, list):
            observations.extend(data)
        else:
            observations.append(data)
    candidate = _load_json(args.candidate)
    matrix = _load_json(args.matrix) if args.matrix else None
    result = inventory_compare(observations, candidate, matrix)
    payload = export_sanitized(result)
    if args.evidence_root:
        payload["evidence"] = write_compare_evidence(
            result, args.evidence_root, args.run
        )
    return {"ok": True, "compare": payload}


def _cmd_inventory_demo(args: argparse.Namespace) -> dict[str, Any]:
    from .inventory.fixtures import build_snapshot, candidate_manifest
    from .inventory.models import utc_now

    now = utc_now(args.now)
    with tempfile.TemporaryDirectory(prefix="mf-inventory-demo-") as tmp:
        root = Path(tmp) / "machine-a"
        build_snapshot(
            root,
            machine_alias="machine-a",
            package_version="1.3.8",
            running_version="1.3.8",
            now=now,
        )
        report = inventory_inspect(
            "machine-a", "meta-flow", "project", "auto", snapshot_root=root, now=now
        )
        candidate = candidate_manifest("1.5.0")
        matrix = support_matrix()
        comparison = inventory_compare([report], candidate, matrix, now=now)
        payload = {
            "ok": True,
            "report": export_sanitized(report),
            "compare": export_sanitized(comparison),
        }
        if args.evidence_root:
            payload["evidence"] = {
                "inventory": write_inventory_evidence(
                    report, args.evidence_root, args.run
                ),
                "compare": write_compare_evidence(
                    comparison, args.evidence_root, args.run
                ),
            }
        return payload


def _cmd_inventory_candidate(args: argparse.Namespace) -> dict[str, Any]:
    roles = tuple(args.role) if args.role else install_r5.ROLE_IDS
    hosts = tuple(args.host_name) if args.host_name else install_r5.HOST_IDS
    manifest = install_r5.build_candidate_manifest(
        args.version,
        project_id=args.project_id,
        roles=roles,
        hosts=hosts,
        project_kind=args.project_kind,
    )
    return {"ok": True, "candidate": manifest}


def _register_inventory(subparsers: Any) -> None:
    parser = _get_or_add(
        subparsers,
        "inventory",
        help="R5 只读盘点与候选比较（SPEC-R5-SCAN）",
    )
    sub = parser.add_subparsers(dest="inventory_action", required=True)

    p_inspect = sub.add_parser("inspect", help="只读盘点一台机器/快照")
    p_inspect.add_argument("--snapshot-root", required=True)
    p_inspect.add_argument("--machine-alias", required=True)
    p_inspect.add_argument("--project-binding", default=None)
    p_inspect.add_argument("--scope", default="project")
    p_inspect.add_argument("--host", default="auto")
    p_inspect.add_argument("--workspace-rel", default="workspace")
    p_inspect.add_argument(
        "--global-templates-rel", default="home/.meta-flow/templates"
    )
    p_inspect.add_argument("--authorized-root", action="append", default=None)
    p_inspect.add_argument("--now", default=None)
    p_inspect.add_argument("--session-id", default=None)
    p_inspect.add_argument("--evidence-root", default=None)
    p_inspect.add_argument("--run", default="run")
    p_inspect.add_argument("--print-json", dest="print_json", action="store_true")
    p_inspect.add_argument("--json", action="store_true")
    p_inspect.set_defaults(func=_handler(_cmd_inventory_inspect))

    p_compare = sub.add_parser("compare", help="比较盘点报告与候选清单")
    p_compare.add_argument("--observations", nargs="+", required=True)
    p_compare.add_argument("--candidate", required=True)
    p_compare.add_argument("--matrix", default=None)
    p_compare.add_argument("--evidence-root", default=None)
    p_compare.add_argument("--run", default="run")
    p_compare.add_argument("--print-json", dest="print_json", action="store_true")
    p_compare.add_argument("--json", action="store_true")
    p_compare.set_defaults(func=_handler(_cmd_inventory_compare))

    p_demo = sub.add_parser("demo", help="固定隔离样本演示")
    p_demo.add_argument("--evidence-root", default=None)
    p_demo.add_argument("--run", default="run")
    p_demo.add_argument("--now", default=None)
    p_demo.add_argument("--print-json", dest="print_json", action="store_true")
    p_demo.add_argument("--json", action="store_true")
    p_demo.set_defaults(func=_handler(_cmd_inventory_demo))

    p_candidate = sub.add_parser(
        "candidate", help="从 HostAdapter 同源规则生成真实候选清单"
    )
    p_candidate.add_argument("--version", default=install_r5.CURRENT_RULE_VERSION)
    p_candidate.add_argument("--project-id", default="meta-flow")
    p_candidate.add_argument(
        "--project-kind", choices=["meta-flow", "production"], default="meta-flow"
    )
    p_candidate.add_argument("--role", action="append", default=None)
    p_candidate.add_argument("--host-name", action="append", dest="host_name", default=None)
    p_candidate.add_argument("--json", action="store_true")
    p_candidate.set_defaults(func=_handler(_cmd_inventory_candidate))


# ---------------------------------------------------------------------------
# mf host
# ---------------------------------------------------------------------------


def _resolved_host_context(
    args: argparse.Namespace,
) -> tuple[Path, str, str, str, str, dict[str, Any]]:
    from .install import load_install_manifest

    root = Path(args.project_dir).expanduser().resolve()
    try:
        manifest = load_install_manifest(root)
    except Exception as exc:  # noqa: BLE001
        raise UpgradeError(
            "INPUT_GAP",
            f"无法读取安装记录: {exc}",
            {"project_dir": str(root)},
        ) from exc
    role = str(getattr(args, "role", None) or manifest.get("role") or "").strip()
    host = str(getattr(args, "host", None) or manifest.get("host") or "").strip()
    recorded_host = str(manifest.get("host") or "").strip()
    if not host or host == "both":
        if host == "both" and getattr(args, "host", None) in {"claude-code", "codex"}:
            host = str(args.host)
        elif recorded_host in {"claude-code", "codex"}:
            host = recorded_host
        else:
            raise UpgradeError(
                "INPUT_GAP",
                "宿主未指定或为 both；请用 --host claude-code|codex 显式指定单个宿主",
                {"host": host or recorded_host},
            )
    project_id, project_kind = install_r5.manifest_identity(manifest)
    if getattr(args, "project_id", None):
        project_id = str(args.project_id)
    if getattr(args, "project_kind", None):
        project_kind = str(args.project_kind)
    if not project_id or project_id == "pending":
        raise UpgradeError(
            "INPUT_GAP",
            "安装记录缺少有效 project_id；请先回填项目身份",
            {"project_dir": str(root)},
        )
    if project_kind not in install_r5.PROJECT_KINDS:
        raise UpgradeError(
            "INPUT_GAP",
            f"项目类型未知: {project_kind!r}",
            {"project_dir": str(root)},
        )
    return root, role, host, project_id, project_kind, manifest


def _cmd_host_status(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    root, role, host, project_id, project_kind, _manifest = _resolved_host_context(args)
    snapshot = read_install_snapshot(
        root,
        role=role,
        host=host,
        project_id=project_id,
        project_kind=project_kind,
    )
    payload = {
        "ok": snapshot.ok,
        "snapshot": snapshot.to_dict(),
    }
    return payload, 0 if snapshot.ok else 3


def _host_session(args: argparse.Namespace, root: Path, role: str, host: str, project_id: str):
    from . import roles

    session_id = getattr(args, "session", None) or getattr(args, "session_id", None)
    if not session_id:
        session_id = roles.current_session_id()
    if not session_id:
        raise UpgradeError(
            "INPUT_GAP",
            "缺少会话 ID：请提供 --session <id> 或设置宿主会话环境变量",
            {"project_dir": str(root)},
        )
    # 角色根用于落盘读取/Bind；SessionStart 锚点写入受信工作区根
    # （<workspace>/.meta-flow/session-roles），两者保持区分。
    workspace_root = roles.workspace_root_for(root)
    session = load_session_from_anchor(
        root,
        session_id,
        role=role,
        host=host,
        project_id=project_id,
        workspace_root=workspace_root,
    )
    if session is None:
        raise UpgradeError(
            "ANCHOR_INVALID",
            f"缺少或无法读取 session-start 锚点: session={session_id!r}",
            {"project_dir": str(root), "session": session_id, "host": host},
        )
    return session


def _cmd_host_bind(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    root, role, host, project_id, project_kind, _manifest = _resolved_host_context(args)
    session = _host_session(args, root, role, host, project_id)
    binding = bind_installed(
        root,
        role=role,
        host=host,
        session=session,
        expected_rule_version=getattr(args, "expected_rule_version", None),
        local_restrictions=None,
    )
    payload = {
        "ok": binding.ok,
        "binding": binding.to_dict(),
    }
    return payload, 0 if binding.ok else 3


def _cmd_host_probe(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    root, role, host, project_id, project_kind, _manifest = _resolved_host_context(args)
    session = _host_session(args, root, role, host, project_id)
    binding = bind_installed(
        root,
        role=role,
        host=host,
        session=session,
        expected_rule_version=getattr(args, "expected_rule_version", None),
    )
    fixture_data: dict[str, Any] = {}
    if getattr(args, "fixture", None):
        loaded = _load_json(args.fixture)
        if isinstance(loaded, Mapping):
            if isinstance(loaded.get("probe"), Mapping):
                fixture_data = dict(loaded["probe"])
            else:
                fixture_data = dict(loaded)
    kwargs = {
        key: fixture_data.get(key)
        for key in (
            "behavior",
            "capabilities",
            "host_semantics",
            "host_evidence",
            "required_capabilities",
            "required_behaviors",
        )
        if fixture_data.get(key) is not None
    }
    if getattr(args, "evidence_level", None):
        kwargs["evidence_level"] = args.evidence_level
    probe_result = probe_installed(
        root,
        role=role,
        host=host,
        binding=binding,
        project_kind=project_kind,
        project_id=project_id,
        expected_rule_version=getattr(args, "expected_rule_version", None),
        **kwargs,
    )
    payload = {
        "ok": probe_result.ok,
        "probe": probe_result.to_dict(),
    }
    return payload, 0 if probe_result.ok else 3


def _register_host(subparsers: Any) -> None:
    parser = _get_or_add(
        subparsers,
        "host",
        help="R5 宿主安装落盘读取、Bind 与 Probe 诊断（SPEC-R5-HOST）",
    )
    sub = parser.add_subparsers(dest="host_action", required=True)
    for name, handler, help_text in (
        ("status", _cmd_host_status, "读取实际落盘安装与选择链"),
        ("inspect", _cmd_host_status, "status 的别名"),
        ("bind", _cmd_host_bind, "实际文件 + session-start 锚点 Bind"),
        ("probe", _cmd_host_probe, "Bind 后按显式 fixture 执行 Probe（缺证拒绝）"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--project-dir", default=".")
        p.add_argument("--role", choices=list(install_r5.ROLE_IDS), default=None)
        p.add_argument("--host", choices=["claude-code", "codex"], default=None)
        p.add_argument("--project-id", default=None)
        p.add_argument("--project-kind", choices=list(install_r5.PROJECT_KINDS), default=None)
        if name in {"bind", "probe"}:
            p.add_argument("--session", default=None)
            p.add_argument("--session-id", default=None)
            p.add_argument("--expected-rule-version", default=None)
        if name == "probe":
            p.add_argument("--fixture", default=None)
            p.add_argument("--evidence-level", default=None)
        p.add_argument("--json", action="store_true")
        p.set_defaults(func=_handler(handler))


# ---------------------------------------------------------------------------
# mf upgrade-r5
# ---------------------------------------------------------------------------


def _bind_upgrade_session(args: argparse.Namespace) -> None:
    from . import roles

    if not roles.current_session_id():
        return  # offline inventory and explicit host selections
    session = current_install_session(Path(args.project_dir).expanduser().resolve())
    if not session or session.get("agent_type") == "reviewer":
        raise UpgradeError("ANCHOR_INVALID", "请从绑定目录启动独立会话并核对 session-start 锚点")
    host = session["host"]
    if getattr(args, "host_filter", None) not in {None, "auto", host}:
        raise UpgradeError("HOST_MISMATCH", "只能升级当前会话的宿主")
    for key, value in (
        ("actor_host", host), ("host", host), ("actor_role", session["role"]),
        ("session_id", session["session_id"]), ("new_session_id", session["session_id"]),
        ("project_id", session["project_id"]), ("actor_project_id", session["project_id"]),
        ("project_kind", session["project_kind"]), ("actor_project_kind", session["project_kind"]),
    ):
        if value and getattr(args, key, None) not in {None, value}:
            raise UpgradeError("ANCHOR_INVALID", f"{key} 与当前会话锚点不一致")
        if value:
            setattr(args, key, value)
    args.host_filter = host
    args.bound_session = session


def _check_upgrade_scope(args: argparse.Namespace, directory: Any) -> None:
    session = getattr(args, "bound_session", None)
    if not session:
        return
    if directory.host != session["host"]:
        raise UpgradeError("HOST_MISMATCH", "盘点或计划不属于当前宿主，请在本端重新预演")
    if (directory.project_id != session["project_id"]
            or (session["project_kind"] and directory.project_kind != session["project_kind"])
            or directory.role != session["role"]
            or Path(directory.root).resolve() != session["root"]):
        raise UpgradeError("BINDING_MISMATCH", "目录、角色或项目与当前会话不一致")


def _actor_from_args(args: argparse.Namespace, *, project_id: str, project_kind: str) -> Actor:
    return Actor(
        role=str(getattr(args, "actor_role", None) or _ACTOR_DEFAULTS["role"]),
        project_id=str(getattr(args, "actor_project_id", None) or project_id),
        project_kind=str(
            getattr(args, "actor_project_kind", None) or project_kind
        ),
        session_id=str(
            getattr(args, "session_id", None)
            or getattr(args, "new_session_id", None)
            or _ACTOR_DEFAULTS["session_id"]
        ),
        host=str(getattr(args, "actor_host", None) or "claude-code"),
        can_write_global=bool(getattr(args, "can_write_global", False)),
    )


def _auto_binding(
    args: argparse.Namespace, report: Any
) -> dict[str, Any]:
    workspace_rel = getattr(args, "workspace_rel", None)
    if getattr(args, "project_root", None):
        project_root = Path(args.project_root).expanduser().resolve()
    elif getattr(args, "snapshot_root", None):
        snap = Path(args.snapshot_root).expanduser().resolve()
        rel_ws = str(workspace_rel or "workspace")
        candidate_ws = snap / rel_ws if rel_ws not in {"", "."} else snap
        project_root = candidate_ws if candidate_ws.is_dir() else snap
    else:
        project_root = Path(args.project_dir or ".").expanduser().resolve()
    report_plain = report.to_dict() if hasattr(report, "to_dict") else dict(report)
    entries: list[dict[str, Any]] = []
    for raw in report_plain.get("directories") or []:
        role = str(raw.get("role") or "")
        rel = str(raw.get("relative_path") or "")
        pid = str(raw.get("project_id") or report_plain.get("project_id") or "")
        dir_id = derive_directory_id(pid, rel)
        candidates: list[Path] = []
        if rel in {"", "."}:
            candidates.append(project_root)
        else:
            candidates.append(project_root / rel)
            if rel.startswith("workspace/"):
                candidates.append(project_root / rel.removeprefix("workspace/"))
            if workspace_rel and rel.startswith(str(workspace_rel).rstrip("/") + "/"):
                candidates.append(project_root / rel.removeprefix(str(workspace_rel).rstrip("/") + "/"))
            if workspace_rel:
                candidates.append(project_root / workspace_rel / rel)
        root = next((path for path in candidates if path.is_dir()), None)
        if root is None:
            raise UpgradeError(
                "INPUT_GAP",
                f"无法将盘点目录 {rel!r} 绑定到本地根目录（project_root={project_root}）",
                {"relative_path": rel, "role": role},
            )
        entries.append(
            {
                "directory_id": dir_id,
                "root": str(root),
                "role": role,
                "project_id": pid,
            }
        )
    return {"directories": entries}


def _auto_probe(snapshot_root: Path, workspace_rel: str, args: argparse.Namespace) -> dict[str, Any] | None:
    if getattr(args, "probe_json", None):
        loaded = _load_json(args.probe_json)
        return dict(loaded) if isinstance(loaded, Mapping) else None
    running_version = getattr(args, "running_version", None)
    workspace = snapshot_root / workspace_rel if workspace_rel not in {"", "."} else snapshot_root
    # The installed rules can be ahead of the snapshot's CLI after the
    # first host updates the workspace root. Prefer the command's own header.
    executable = snapshot_root / "bin" / "mf"
    if (running_version is None and not executable.parent.is_symlink()
            and not executable.is_symlink() and executable.is_file()):
        with executable.open("rb") as stream:
            header = stream.read(4096)
        match = re.search(rb"(?m)^# meta-flow cli ([0-9][\w.+-]*)[ \t]*$", header)
        if match:
            running_version = match.group(1).decode("ascii")
    if running_version is None:
        for candidate in (
            workspace / ".meta-flow" / "install.yaml",
            snapshot_root / "workspace" / ".meta-flow" / "install.yaml",
            workspace / "meta-flow" / ".meta-flow" / "install.yaml",
            workspace / "meta-contract" / ".meta-flow" / "install.yaml",
            workspace / ".meta-flow" / "maintainer" / ".meta-flow" / "install.yaml",
            workspace / ".claude" / "agents" / "manager.md",
            workspace / "CLAUDE.md",
        ):
            if not candidate.is_file():
                continue
            text = candidate.read_text(encoding="utf-8", errors="replace")
            fields = install_r5.parse_flat_yaml(text)
            value = (
                fields.get("version")
                or fields.get("rule_version")
                or fields.get("tool_version")
            )
            if value:
                running_version = value
                break
            match = re.search(r"rule-version:\s*([0-9][\w.+-]*)", text)
            if match:
                running_version = match.group(1)
                break
    if not running_version:
        return None
    has_hook = any(
        path.is_file()
        for path in (
            workspace / ".claude" / "settings.json",
            workspace / ".codex" / "hooks.json",
            snapshot_root / "workspace" / ".claude" / "settings.json",
        )
    )
    has_skills = any(
        path.is_dir()
        for path in (
            workspace / ".claude" / "skills",
            workspace / ".agents" / "skills",
            snapshot_root / "workspace" / ".claude" / "skills",
        )
    )
    return {
        "inventory_command": False,
        "executable": "bin/mf",
        "loaded_from": "bin/mf",
        "running_version": running_version,
        "version_output": f"meta-flow {running_version}",
        "capabilities": {
            "session_start_hook": has_hook,
            "skills": has_skills,
            "inventory_command": False,
        },
    }


def _compare_native_skills(report: dict[str, Any]) -> None:
    """Choose effective skills in a detached comparison view of the inventory."""
    from .host_adapter.artifacts import INSTALL_SKILLS, skill_document
    from .host_adapter.role_skills import role_triggers
    from .upgrade_r5.digest import digest_bytes

    host = report.get("requested_host")
    if host not in {"codex", "claude-code"}:
        return
    name, description, *_ = next(item for item in INSTALL_SKILLS if item[0] == "reviewer")
    known = {
        version: digest_bytes(skill_document(name, description, version)).removeprefix("sha256:")
        for version in ("1.5.1", "1.5.2")
    }
    for directory in report["directories"]:
        # Legacy scans can prefer a Claude project copy over the native
        # Codex one. Preserve both observations, their digests and findings.
        static = (directory.get("anchor") or {}).get("static_anchor") or {}
        if static.get("host") == "both":
            peer_tree = ".claude" if host == "codex" else ".agents"
            peer_paths = set()
            for skill in directory["skills"]:
                if skill["path"].endswith(f"{peer_tree}/skills/{skill['name']}/SKILL.md"):
                    peer_paths.add(skill["path"])
                    skill["broken_references"] = []
            for item in (directory, report):
                item["findings"] = [
                    f for f in item["findings"]
                    if not (f["code"] == "broken_reference" and f.get("path") in peer_paths)
                ]
        if host == "codex" and static.get("host") == "both":
            managed = {*role_triggers(directory["role"]).values(), name}
            for peer in directory["skills"]:
                if (peer["scope"] != "project" or not peer["effective"]
                        or peer["name"] not in managed
                        or not peer["path"].endswith(f".claude/skills/{peer['name']}/SKILL.md")):
                    continue
                native_path = peer["path"].replace(".claude/skills/", ".agents/skills/")
                native = next((s for s in directory["skills"] if s["path"] == native_path
                               and s["overridden_by"] == peer["path"]), None)
                if native:
                    native.update(effective=True, overridden_by=None)
                peer["effective"] = False
        copies = [s for s in directory["skills"] if s["name"] == name and s["host"] == host]
        native_suffix = (".agents" if host == "codex" else ".claude") + "/skills/reviewer/SKILL.md"
        parents = [s for s in copies if s["scope"] == "parent"]
        if len(parents) != 1 or not parents[0]["path"].endswith(native_suffix):
            continue
        parent = parents[0]
        # Codex also scans the legacy Claude project copy in dual installs.
        # Validate every shadowed path before discounting version skew.
        allowed = {native_suffix}
        if host == "codex" and static.get("host") == "both":
            allowed.add(".claude/skills/reviewer/SKILL.md")
        children = [s for s in copies if s is not parent]
        if (not parent["parent_shadowing"]
                or sorted(parent["shadowed"]) != sorted(s["path"] for s in children)
                or any(s["scope"] != "project" or s["overridden_by"] != parent["path"]
                       or not s["path"].endswith(tuple(allowed)) for s in children)
                or {s["version"] for s in copies} != set(known)
                or any(s["digest"] != known[s["version"]] for s in copies)):
            continue
        # Compare a detached view only. These are different published versions of
        # an unreferenced note, not a role skill or a user override.
        parent["parent_shadowing"] = False
        for item in (directory, report):
            item["findings"] = [
                f for f in item["findings"]
                if not (f["code"] == "parent_skill_shadowing" and f.get("host") == host
                        and f.get("role") == directory["role"] and f.get("path") == parent["path"])
            ]


def _resolve_reports(args: argparse.Namespace) -> tuple[Any, Any]:
    inventory_path = getattr(args, "inventory_report", None) or getattr(args, "inventory", None)
    compare_path = getattr(args, "compare_report", None) or getattr(args, "compare", None)
    if inventory_path:
        report = _load_json(inventory_path)
    else:
        snapshot_root = getattr(args, "snapshot_root", None) or args.project_dir
        if not snapshot_root:
            raise UpgradeError(
                "INPUT_GAP",
                "需要 --inventory <report.json> 或 --snapshot-root <dir>",
            )
        workspace_rel = getattr(args, "workspace_rel", None) or "workspace"
        probe = _auto_probe(Path(snapshot_root).expanduser().resolve(), workspace_rel, args)
        session_id = getattr(args, "session_id", None) or resolve_session_id(
            env=os.environ
        )
        report = inventory_inspect(
            getattr(args, "machine_alias", None) or "machine-local",
            getattr(args, "project_binding", None)
            or getattr(args, "project_id", None),
            getattr(args, "scope", None) or "project",
            getattr(args, "host_filter", None) or "auto",
            snapshot_root=snapshot_root,
            workspace_rel=workspace_rel,
            global_templates_rel=getattr(args, "global_templates_rel", None)
            or "home/.meta-flow/templates",
            authorized_roots=getattr(args, "authorized_root", None),
            probe=probe,
            now=getattr(args, "now", None),
            session_id=session_id,
        )
    report_plain = report.to_dict() if hasattr(report, "to_dict") else report
    if compare_path:
        compare_report = _load_json(compare_path)
    else:
        candidate_path = getattr(args, "candidate", None)
        if candidate_path:
            candidate = _load_json(candidate_path)
        else:
            version = (
                getattr(args, "candidate_version", None)
                or getattr(args, "target_version", None)
                or install_r5.CURRENT_RULE_VERSION
            )
            candidate = install_r5.build_candidate_manifest(
                version,
                project_id=str(
                    getattr(args, "project_id", None)
                    or report_plain.get("project_id")
                    or "meta-flow"
                ),
                project_kind=str(
                    getattr(args, "project_kind", None)
                    or report_plain.get("project_type")
                    or "meta-flow"
                ),
            )
        matrix_path = getattr(args, "matrix", None)
        matrix = _load_json(matrix_path) if matrix_path else support_matrix()
        if not inventory_path:
            _compare_native_skills(report_plain)
        compare_report = inventory_compare(
            [report_plain], candidate, matrix, now=getattr(args, "now", None)
        )
    return report, compare_report


def _cmd_upgrade_plan(args: argparse.Namespace) -> dict[str, Any]:
    report, compare_report = _resolve_reports(args)
    report_plain = report.to_dict() if hasattr(report, "to_dict") else report
    binding_path = getattr(args, "binding", None)
    if binding_path:
        binding = _load_json(binding_path)
    else:
        binding = _auto_binding(args, report)
    state_dir = Path(
        getattr(args, "state_dir", None)
        or (Path(args.project_dir).expanduser().resolve() / ".meta-flow" / "upgrade-r5")
    )
    service = UpgradeService(state_dir=state_dir)
    workspace_rel_arg = getattr(args, "workspace_rel", None)
    if workspace_rel_arg is None and getattr(args, "snapshot_root", None):
        workspace_rel_arg = "workspace"
    inventory_id = service.register_inventory(
        report,
        compare=compare_report,
        binding=binding,
        inventory_id=getattr(args, "inventory_id", None),
        workspace_rel=workspace_rel_arg,
        now=getattr(args, "now", None),
        max_age_seconds=getattr(args, "max_age_seconds", None),
    )
    project_id = str(
        getattr(args, "actor_project_id", None)
        or getattr(args, "project_id", None)
        or report_plain.get("project_id")
        or "meta-flow"
    )
    project_kind = str(
        getattr(args, "actor_project_kind", None)
        or getattr(args, "project_kind", None)
        or report_plain.get("project_type")
        or "meta-flow"
    )
    actor = _actor_from_args(args, project_id=project_id, project_kind=project_kind)
    target_version = getattr(args, "target_version", None) or install_r5.CURRENT_RULE_VERSION
    target_digest = getattr(args, "target_digest", None) or service.registry.target_digest(
        target_version
    )
    dirs = getattr(args, "directory", None) or None
    if getattr(args, "bound_session", None):
        inventory = service._resolve_inventory(inventory_id)
        if dirs is None:
            dirs = [key for key, obs in inventory.directories.items() if obs.role == actor.role]
        if not dirs:
            raise UpgradeError("BINDING_MISMATCH", "未盘点到当前会话的绑定目录")
        for key in dirs:
            if key not in inventory.directories:
                raise UpgradeError("UNKNOWN_DIRECTORY", f"当前盘点中没有目录 {key}")
            _check_upgrade_scope(args, inventory.directories[key])
    plan = service.plan(inventory_id, target_digest, dirs=dirs, actor=actor)
    payload = plan.to_dict()
    # Keep cross-version reviewer shadowing visible even when both copies
    # were recognized as the unmodified protected note during comparison.
    if getattr(args, "host_filter", None) in {"codex", "claude-code"}:
        findings = [f for f in report_plain.get("findings", [])
                    if f.get("code") == "parent_skill_shadowing"
                    and any(dp.role == f.get("role") for dp in plan.directories.values())]
        if findings:
            payload["inventory_findings"] = findings
    if any(dp.is_blocked for dp in plan.directories.values()):
        payload["recovery"] = _REINSTALL
    payload["ok"] = True
    return payload


def _service_state_dir(args: argparse.Namespace) -> Path:
    return Path(
        getattr(args, "state_dir", None)
        or (Path(args.project_dir or ".").expanduser().resolve() / ".meta-flow" / "upgrade-r5")
    )


def _open_store(args: argparse.Namespace, project_id: str) -> StateStore | None:
    db_path = getattr(args, "store_sqlite", None)
    if not db_path and getattr(args, "store_root", None):
        root = Path(args.store_root).expanduser().resolve()
        if root.suffix == ".sqlite" or root.suffix == ".db":
            db_path = str(root)
        else:
            from .runtime_r5 import R5_TASK_FLOW_DB, current_state_dir

            db_path = current_state_dir(root / "projects" / project_id, project_id) / R5_TASK_FLOW_DB
    if not db_path:
        return None
    return StateStore(project_id, Path(db_path).expanduser().resolve())


def _cmd_upgrade_apply(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    plan_data = _load_json(args.plan)
    if not isinstance(plan_data, Mapping):
        raise UpgradeError("INPUT_INVALID", "--plan 文件必须是 PlanResult JSON 对象")
    plan = PlanResult.from_dict(dict(plan_data))
    project_id = str(
        getattr(args, "actor_project_id", None)
        or getattr(args, "project_id", None)
        or next(
            (dp.project_id for dp in plan.directories.values() if dp.project_id),
            "meta-flow",
        )
    )
    project_kind = str(
        getattr(args, "actor_project_kind", None)
        or getattr(args, "project_kind", None)
        or next(
            (dp.project_kind for dp in plan.directories.values() if dp.project_kind),
            "meta-flow",
        )
    )
    actor = _actor_from_args(args, project_id=project_id, project_kind=project_kind)
    service = UpgradeService(state_dir=_service_state_dir(args))
    scope = None
    if getattr(args, "scope_directory", None) or getattr(args, "scope_path", None):
        scope = Scope(
            directories=tuple(args.scope_directory) if args.scope_directory else None,
            paths=tuple(args.scope_path) if args.scope_path else None,
        )
    if getattr(args, "bound_session", None):
        from .upgrade_r5.models import compute_plan_id

        if compute_plan_id(plan.to_dict(include_plan_id=False)) != plan.plan_id:
            raise UpgradeError("PLAN_STALE", "计划内容已变化，请在当前端重新预演")
        for dp in plan.directories.values():
            _check_upgrade_scope(args, dp)
            native = service.registry.target_manifest(
                dp.target_version, dp.role, dp.host, dp.project_kind, dp.project_id,
            )
            if any((op.path not in native and op.path != ".gitignore")
                   or op.directory_id != dp.directory_id
                   or Path(op.abs_path) != Path(dp.root) / op.path for op in dp.operations):
                raise UpgradeError("HOST_MISMATCH", "操作路径不属于当前端的安装清单")
    result = service.apply(
        plan.plan_id,
        plan.expected_manifest_digest,
        scope=scope,
        actor=actor,
        plan=plan,
    )
    payload = result.to_dict()
    payload["ok"] = result.status not in {"blocked", "stale", "partial"}
    rc = 0 if payload["ok"] else 4
    return payload, rc


def _cmd_upgrade_resume(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    actor = _actor_from_args(
        args,
        project_id=str(getattr(args, "project_id", None) or "meta-flow"),
        project_kind=str(getattr(args, "project_kind", None) or "meta-flow"),
    )
    service = UpgradeService(state_dir=_service_state_dir(args))
    result = service.resume(args.run_id, actor=actor)
    payload = result.to_dict()
    payload["ok"] = payload.get("status") not in {"blocked", "stale", "denied"}
    return payload, 0 if payload["ok"] else 4


def _cmd_upgrade_revert(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    actor = _actor_from_args(
        args,
        project_id=str(getattr(args, "project_id", None) or "meta-flow"),
        project_kind=str(getattr(args, "project_kind", None) or "meta-flow"),
    )
    service = UpgradeService(state_dir=_service_state_dir(args))
    result = service.revert(args.run_id, actor=actor)
    payload = result.to_dict()
    payload["ok"] = payload.get("status") not in {"blocked", "stale", "denied"}
    return payload, 0 if payload["ok"] else 4


def _cmd_upgrade_reload(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    project_id = str(getattr(args, "project_id", None) or "meta-flow")
    project_kind = str(getattr(args, "project_kind", None) or "meta-flow")
    actor = _actor_from_args(args, project_id=project_id, project_kind=project_kind)
    store = _open_store(args, actor.project_id or project_id)
    fixture_raw: dict[str, Any] = {}
    if getattr(args, "probe_fixture", None):
        loaded = _load_json(args.probe_fixture)
        if isinstance(loaded, Mapping):
            data = loaded.get("probe") if isinstance(loaded.get("probe"), Mapping) else loaded
            if isinstance(data, Mapping):
                fixture_raw = dict(data)
    fixture_keys = (
        "behavior",
        "capabilities",
        "host_semantics",
        "host_evidence",
        "required_capabilities",
        "required_behaviors",
    )

    def _fixture_kwargs_for(host: str) -> dict[str, Any]:
        merged = {
            key: fixture_raw[key] for key in fixture_keys if fixture_raw.get(key) is not None
        }
        hosts_map = fixture_raw.get("hosts")
        if isinstance(hosts_map, Mapping) and isinstance(hosts_map.get(host), Mapping):
            for key in fixture_keys:
                if hosts_map[host].get(key) is not None:
                    merged[key] = hosts_map[host][key]
        return merged

    provider = None
    if fixture_raw:
        def provider(dir_id: str, host: str, binding: Any, snapshot: Any):
            del dir_id, binding
            return disk_probe_fixture(
                snapshot.root,
                role=snapshot.role,
                host=host,
                project_kind=snapshot.project_kind or project_kind,
                project_id=snapshot.project_id or project_id,
                evidence_level="isolated",
                **_fixture_kwargs_for(host),
            )
    service = UpgradeService(state_dir=_service_state_dir(args), store_adapter=store)
    try:
        session_id = str(
            getattr(args, "session_id", None)
            or getattr(args, "new_session_id", None)
            or "session-reload"
        )
        result = service.verify_reload_from_disk(
            args.run_id,
            session_id,
            actor=actor,
            probe_fixture_for=provider,
            expected_rule_version=getattr(args, "expected_rule_version", None),
            host=getattr(args, "host", None),
        )
    finally:
        if store is not None:
            store.close()
    payload = result.to_dict()
    payload["ok"] = result.status in {"verified", "pending_host_evidence"}
    rc = 0 if payload["ok"] else 3
    return payload, rc


def _common_actor_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--actor-role", default=None)
    parser.add_argument("--actor-project-id", default=None)
    parser.add_argument("--actor-project-kind", default=None)
    parser.add_argument("--actor-host", default=None)
    parser.add_argument("--session-id", default=None)
    parser.add_argument("--can-write-global", action="store_true")
    parser.add_argument("--json", action="store_true")


def _register_upgrade(subparsers: Any) -> None:
    parser = _get_or_add(
        subparsers,
        "upgrade-r5",
        help="R5 真实升级 Plan/Apply/Resume/Revert/Reload（SPEC-R5-UPGRADE）",
    )
    sub = parser.add_subparsers(dest="upgrade_action", required=True)

    p_plan = sub.add_parser("plan", help="真实 Inventory+Compare 预演（只读，不写项目）")
    p_plan.add_argument("--project-dir", default=".")
    p_plan.add_argument("--state-dir", default=None)
    p_plan.add_argument("--inventory", "--inventory-report", dest="inventory_report", default=None)
    p_plan.add_argument("--compare", "--compare-report", dest="compare_report", default=None)
    p_plan.add_argument("--snapshot-root", default=None)
    p_plan.add_argument("--workspace-rel", default=None)
    p_plan.add_argument("--global-templates-rel", default=None)
    p_plan.add_argument("--authorized-root", action="append", default=None)
    p_plan.add_argument("--machine-alias", default=None)
    p_plan.add_argument("--project-binding", default=None)
    p_plan.add_argument("--scope", default=None)
    p_plan.add_argument("--host-filter", default=None)
    p_plan.add_argument("--now", default=None)
    p_plan.add_argument("--probe-json", default=None)
    p_plan.add_argument("--running-version", default=None)
    p_plan.add_argument("--candidate", default=None)
    p_plan.add_argument("--matrix", default=None)
    p_plan.add_argument("--candidate-version", default=None)
    p_plan.add_argument("--target-version", default=install_r5.CURRENT_RULE_VERSION)
    p_plan.add_argument("--target-digest", default=None)
    p_plan.add_argument("--inventory-id", default=None)
    p_plan.add_argument("--project-id", default=None)
    p_plan.add_argument("--project-kind", default=None)
    p_plan.add_argument("--binding", default=None)
    p_plan.add_argument("--project-root", default=None)
    p_plan.add_argument("--directory", action="append", default=None)
    p_plan.add_argument("--max-age-seconds", type=float, default=None)
    _common_actor_args(p_plan)
    p_plan.set_defaults(func=_handler(_cmd_upgrade_plan))

    p_apply = sub.add_parser("apply", help="按 PlanResult JSON 执行受管写入")
    p_apply.add_argument("--plan", required=True)
    p_apply.add_argument("--project-dir", default=".")
    p_apply.add_argument("--state-dir", default=None)
    p_apply.add_argument("--scope-directory", action="append", default=None)
    p_apply.add_argument("--scope-path", action="append", default=None)
    p_apply.add_argument("--project-id", default=None)
    p_apply.add_argument("--project-kind", default=None)
    _common_actor_args(p_apply)
    p_apply.set_defaults(func=_handler(_cmd_upgrade_apply))

    for name, handler, help_text in (
        ("resume", _cmd_upgrade_resume, "按操作账恢复中断的升级运行"),
        ("revert", _cmd_upgrade_revert, "仅回退仍等于写后摘要的受管项"),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--run-id", required=True)
        p.add_argument("--project-dir", default=".")
        p.add_argument("--state-dir", default=None)
        p.add_argument("--project-id", default=None)
        p.add_argument("--project-kind", default=None)
        _common_actor_args(p)
        p.set_defaults(func=_handler(handler))

    p_reload = sub.add_parser(
        "reload", help="新会话从实际落盘文件读回并执行 Bind/Probe/Store 校验"
    )
    p_reload.add_argument("--run-id", required=True)
    p_reload.add_argument("--new-session-id", dest="new_session_id", default=None)
    p_reload.add_argument("--project-dir", default=".")
    p_reload.add_argument("--state-dir", default=None)
    p_reload.add_argument("--store-root", default=None)
    p_reload.add_argument("--store-sqlite", default=None)
    p_reload.add_argument("--host", choices=["claude-code", "codex"], default=None)
    p_reload.add_argument("--probe-fixture", default=None)
    p_reload.add_argument("--expected-rule-version", default=None)
    p_reload.add_argument("--project-id", default=None)
    p_reload.add_argument("--project-kind", default=None)
    _common_actor_args(p_reload)
    p_reload.set_defaults(func=_handler(_cmd_upgrade_reload))


def register(subparsers: Any) -> None:
    """Register R5 inventory/host/upgrade commands on top-level subparsers."""
    names = _choices(subparsers)
    if {"inventory", "host", "upgrade-r5"}.issubset(names):
        return
    _register_inventory(subparsers)
    _register_host(subparsers)
    _register_upgrade(subparsers)


__all__ = ["register"]

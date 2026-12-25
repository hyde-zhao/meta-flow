"""CheckCandidate (SP-10, SPEC-R5-RELEASE).

Candidate identity binding, four-role/two-host distribution comparison, version
and governance bookkeeping, and bounded reuse of prior checks.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from .common import BRANCH_REF_PREFIX, digest, is_exact_object, is_exact_ref

ROLES = ("manager", "designer", "worker", "maintainer")
HOSTS = ("claude-code", "codex")
MODES = ("change", "package")
_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_BINDING_RULE = "候选绑定字段必须完整、非空且格式合法；candidateId 绑定全部字段并重算身份"
_BINDING_ALTERNATIVE = (
    "补齐或修正候选绑定字段后重新计算 candidateId 并重新复验；不得以空值或不合法值冻结/批准"
)


def _parse_version(text: str | None) -> tuple[int, ...] | None:
    """Parse a version as strict three numeric segments ``x.y.z``.

    A ``v`` prefix or any non three-segment spelling is rejected so an
    equivalent-looking value (``v1.14.0`` vs ``1.14.0``) cannot bypass the
    version planning rule.
    """
    if not isinstance(text, str):
        return None
    match = _VERSION_RE.match(text)
    if not match:
        return None
    return tuple(int(part) for part in match.groups())


def version_skipped(version: str | None) -> bool:
    """Version planning rule: skip when any x.y.z segment ends with 4.

    Only strict three-segment numeric versions are valid; ``v1.14.0`` is an
    invalid spelling (denied as invalid elsewhere), ``1.14.0`` is skipped,
    and ``1.40.0`` / ``1.5.41`` are not excluded by this rule.
    """
    parsed = _parse_version(version)
    if parsed is None:
        return False
    return any(segment % 10 == 4 for segment in parsed)


def _is_binding_token(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value == value.strip()
        and not any(char.isspace() or not char.isprintable() for char in value)
    )


def _clip(text: str, limit: int = 120) -> str:
    text = text.replace("\n", "\\n")
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _first_diff(expected: str, actual: str) -> str:
    exp_lines = expected.splitlines()
    act_lines = actual.splitlines()
    for index in range(max(len(exp_lines), len(act_lines))):
        exp = exp_lines[index] if index < len(exp_lines) else "<missing>"
        act = act_lines[index] if index < len(act_lines) else "<missing>"
        if exp != act:
            return f"；首处差异行 {index + 1}：期望 {_clip(exp, 60)} / 实际 {_clip(act, 60)}"
    return ""


@dataclass(frozen=True)
class RuleCopy:
    rule_id: str
    trigger: str = ""
    refusal: str = ""
    managed_boundary: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "rule_id": self.rule_id,
            "trigger": self.trigger,
            "refusal": self.refusal,
            "managed_boundary": self.managed_boundary,
        }


@dataclass(frozen=True)
class ExpectedEntry:
    host: str
    role: str
    file: str
    rule_ids: tuple[str, ...]
    version_header: str
    rendered_text: str
    rules: tuple[RuleCopy, ...] = ()
    permissions: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "role": self.role,
            "file": self.file,
            "rule_ids": list(self.rule_ids),
            "version_header": self.version_header,
            "rendered_text": self.rendered_text,
            "rules": [rule.to_dict() for rule in self.rules],
            "permissions": list(self.permissions),
        }


@dataclass(frozen=True)
class PackageEntry:
    host: str
    role: str
    file: str
    rule_ids: tuple[str, ...]
    version_header: str | None
    rendered_text: str
    package_copy: str | None = None
    rules: tuple[RuleCopy, ...] = ()
    permissions: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "role": self.role,
            "file": self.file,
            "rule_ids": list(self.rule_ids),
            "version_header": self.version_header,
            "rendered_text": self.rendered_text,
            "package_copy": self.package_copy,
            "rules": [rule.to_dict() for rule in self.rules],
            "permissions": list(self.permissions),
        }


@dataclass(frozen=True)
class GovernanceAlert:
    project: str
    rule: str
    relative_path: str
    content_digest: str
    occurrences: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "project": self.project,
            "rule": self.rule,
            "relative_path": self.relative_path,
            "content_digest": self.content_digest,
            "occurrences": self.occurrences,
        }


@dataclass(frozen=True)
class RuleManifest:
    rule_version: str
    entries: tuple[ExpectedEntry, ...]
    project: str
    governance_alerts: tuple[GovernanceAlert, ...] = ()


@dataclass(frozen=True)
class CandidateBinding:
    project: str
    version: str
    branch: str
    commit: str
    build_inputs_digest: str
    dependencies_digest: str
    template_manifest_digest: str
    package_digest: str
    embedded_copies_digest: str
    rule_version: str
    verification_env: str

    def to_dict(self) -> dict[str, str]:
        return {
            "project": self.project,
            "version": self.version,
            "branch": self.branch,
            "commit": self.commit,
            "build_inputs_digest": self.build_inputs_digest,
            "dependencies_digest": self.dependencies_digest,
            "template_manifest_digest": self.template_manifest_digest,
            "package_digest": self.package_digest,
            "embedded_copies_digest": self.embedded_copies_digest,
            "rule_version": self.rule_version,
            "verification_env": self.verification_env,
        }

    def candidate_id(self) -> str:
        return digest(self.to_dict(), prefix="cand:")


@dataclass(frozen=True)
class ReleaseCandidate:
    binding: CandidateBinding
    declared_candidate_id: str | None = None
    package: tuple[PackageEntry, ...] = ()


@dataclass(frozen=True)
class CandidateFinding:
    kind: str
    detail: str
    role: str | None = None
    host: str | None = None
    file: str | None = None
    rule_id: str | None = None
    field: str | None = None
    expected: str | None = None
    actual: str | None = None
    change: str | None = None
    rule: str | None = None
    alternative: str | None = None
    evidence: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "detail": self.detail,
            "role": self.role,
            "host": self.host,
            "file": self.file,
            "rule_id": self.rule_id,
            "field": self.field,
            "expected": self.expected,
            "actual": self.actual,
            "change": self.change,
            "rule": self.rule,
            "alternative": self.alternative,
            "evidence": self.evidence,
        }


@dataclass(frozen=True)
class UnknownVersion:
    role: str
    host: str
    file: str
    rule_version: str | None
    reason: str
    content_digest: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "host": self.host,
            "file": self.file,
            "rule_version": self.rule_version,
            "reason": self.reason,
            "content_digest": self.content_digest,
        }


@dataclass(frozen=True)
class ReusedCheck:
    entry: str
    source: str
    dependency_graph: tuple[str, ...]
    policy_id: str
    environment: str
    input_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry": self.entry,
            "source": self.source,
            "dependency_graph": list(self.dependency_graph),
            "policy_id": self.policy_id,
            "environment": self.environment,
            "input_digest": self.input_digest,
        }


@dataclass(frozen=True)
class CandidateApproval:
    candidate_id: str
    report_fingerprint: str
    evidence_valid: bool = True


@dataclass(frozen=True)
class CandidateCheckReport:
    candidate_id: str
    declared_candidate_id: str | None
    mode: str
    policy_id: str
    environment: str
    rule_version: str
    project: str
    status: str
    findings: tuple[CandidateFinding, ...]
    unknown_versions: tuple[UnknownVersion, ...]
    expired: tuple[Mapping[str, str], ...]
    governance_alerts: tuple[GovernanceAlert, ...]
    reused: tuple[ReusedCheck, ...]
    invalidated: tuple[str, ...]
    entry_status: Mapping[str, str]
    entry_digests: Mapping[str, str]
    manifest_digest: str
    package_digest: str
    evidence_valid: bool
    fingerprint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "declared_candidate_id": self.declared_candidate_id,
            "mode": self.mode,
            "policy_id": self.policy_id,
            "environment": self.environment,
            "rule_version": self.rule_version,
            "project": self.project,
            "status": self.status,
            "findings": [item.to_dict() for item in self.findings],
            "unknown_versions": [item.to_dict() for item in self.unknown_versions],
            "expired": [dict(item) for item in self.expired],
            "governance_alerts": [item.to_dict() for item in self.governance_alerts],
            "reused": [item.to_dict() for item in self.reused],
            "invalidated": list(self.invalidated),
            "entry_status": dict(self.entry_status),
            "entry_digests": dict(self.entry_digests),
            "manifest_digest": self.manifest_digest,
            "package_digest": self.package_digest,
            "evidence_valid": self.evidence_valid,
            "fingerprint": self.fingerprint,
        }


def manifest_digest(manifest: RuleManifest) -> str:
    entries = sorted(manifest.entries, key=lambda item: (item.host, item.role, item.file))
    return digest(
        {"rule_version": manifest.rule_version, "entries": [entry.to_dict() for entry in entries]},
        prefix="manifest:",
    )


def package_digest(entries: Sequence[PackageEntry]) -> str:
    ordered = sorted(entries, key=lambda item: (item.host, item.role, item.file))
    return digest([entry.to_dict() for entry in ordered], prefix="package:")


def embedded_copies_digest(entries: Sequence[PackageEntry]) -> str:
    ordered = sorted(entries, key=lambda item: (item.host, item.role, item.file))
    return digest(
        {f"{item.host}/{item.role}/{item.file}": item.package_copy for item in ordered},
        prefix="copies:",
    )


def dedupe_governance_alerts(alerts: Sequence[GovernanceAlert]) -> tuple[GovernanceAlert, ...]:
    """Deduplicate by (project, rule, relative_path, content)."""
    bucket: dict[tuple[str, str, str, str], GovernanceAlert] = {}
    for alert in alerts:
        key = (alert.project, alert.rule, alert.relative_path, alert.content_digest)
        if key in bucket:
            previous = bucket[key]
            bucket[key] = replace(previous, occurrences=previous.occurrences + max(1, alert.occurrences))
        else:
            bucket[key] = alert
    return tuple(bucket[key] for key in sorted(bucket))


def approval_valid(approval: CandidateApproval, candidate: ReleaseCandidate, report: CandidateCheckReport) -> bool:
    """True only for a passing package-mode report bound to the current candidate identity."""
    if (
        not approval.evidence_valid
        or not report.evidence_valid
        or report.status != "pass"
        or report.mode != "package"
    ):
        return False
    current = candidate.binding.candidate_id()
    return (
        approval.candidate_id == current
        and report.candidate_id == current
        and approval.report_fingerprint == report.fingerprint
    )


def _entry_key(host: str, role: str) -> str:
    return f"{host}/{role}"


def _entry_digest(expected: ExpectedEntry | None, actual: PackageEntry | None, rule_version: str) -> str:
    return digest(
        {
            "expected": expected.to_dict() if expected is not None else None,
            "actual": actual.to_dict() if actual is not None else None,
            "rule_version": rule_version,
        },
        prefix="entry:",
    )


def _binding_finding(
    kind: str,
    field: str,
    detail: str,
    *,
    expected: str | None = None,
    actual: str | None = None,
    change: str | None = None,
    evidence: str = "",
) -> CandidateFinding:
    return CandidateFinding(
        kind=kind,
        detail=detail,
        field=field,
        expected=expected,
        actual=actual,
        change=change,
        rule=_BINDING_RULE,
        alternative=_BINDING_ALTERNATIVE,
        evidence=evidence or f"field={field}",
    )


def _binding_findings(binding: CandidateBinding, manifest: RuleManifest) -> list[CandidateFinding]:
    """Require every candidate binding field to be present and well-formed."""
    findings: list[CandidateFinding] = []

    def missing(field: str, value: object) -> None:
        findings.append(
            _binding_finding(
                "binding_missing",
                field,
                f"候选绑定字段 {field} 缺失或为空",
                expected="非空绑定值",
                actual="" if value is None else str(value),
                evidence=f"binding.{field}={value!r}",
            )
        )

    def invalid(field: str, value: object, expected: str, detail: str) -> None:
        findings.append(
            _binding_finding(
                "binding_invalid",
                field,
                detail,
                expected=expected,
                actual=str(value),
                evidence=f"binding.{field}={value!r}",
            )
        )

    if not _is_binding_token(binding.project):
        missing("project", binding.project)
    if not _is_binding_token(manifest.project):
        invalid(
            "project",
            manifest.project,
            "non-empty manifest project",
            "权威清单缺少项目标识，无法核对候选项目归属",
        )

    if _parse_version(binding.version) is None:
        findings.append(
            _binding_finding(
                "version_invalid",
                "version",
                "候选版本号无法解析（应为 x.y.z 三段数字，不接受 v 前缀）",
                expected="x.y.z 三段数字（不接受 v 前缀或非三段格式）",
                actual=str(binding.version),
                evidence=f"binding.version={binding.version!r}",
            )
        )
    elif version_skipped(binding.version):
        findings.append(
            _binding_finding(
                "version_skipped",
                "version",
                "版本三段任一尾号为 4，规则要求跳过该版本",
                expected="non-skipped x.y.z version",
                actual=binding.version,
                evidence=f"binding.version={binding.version!r}",
            )
        )

    if not _is_binding_token(binding.branch):
        missing("branch", binding.branch)
    elif not is_exact_ref(f"{BRANCH_REF_PREFIX}{binding.branch}"):
        invalid(
            "branch",
            binding.branch,
            "合法分支名（可组成 refs/heads/<branch>）",
            "候选绑定分支名格式非法",
        )

    if not _is_binding_token(binding.commit):
        missing("commit", binding.commit)
    elif not is_exact_object(binding.commit):
        invalid(
            "commit",
            binding.commit,
            "40 位小写十六进制精确对象 ID",
            "候选绑定提交不是精确对象 ID",
        )

    for field in (
        "build_inputs_digest",
        "dependencies_digest",
        "template_manifest_digest",
        "package_digest",
        "embedded_copies_digest",
    ):
        value = getattr(binding, field)
        if not _is_binding_token(value):
            missing(field, value)

    if not _is_binding_token(binding.rule_version):
        missing("rule_version", binding.rule_version)
    elif _parse_version(binding.rule_version) is None:
        invalid(
            "rule_version",
            binding.rule_version,
            "x.y.z 三段数字",
            "候选绑定规则版本格式非法（应为 x.y.z 三段数字）",
        )

    if not _is_binding_token(binding.verification_env):
        missing("verification_env", binding.verification_env)

    return findings


def _identity_findings(
    candidate: ReleaseCandidate,
    manifest: RuleManifest,
    actual_package: tuple[PackageEntry, ...],
    computed_id: str,
    manifest_dig: str,
    mode: str,
) -> tuple[list[CandidateFinding], str, str]:
    binding = candidate.binding
    findings: list[CandidateFinding] = _binding_findings(binding, manifest)
    if candidate.declared_candidate_id is not None and candidate.declared_candidate_id != computed_id:
        findings.append(
            CandidateFinding(
                kind="identity_drift",
                detail="candidateId 与候选绑定字段重算不一致（换提交/输入/凭据后旧批准失效）",
                expected=computed_id,
                actual=candidate.declared_candidate_id,
                change="changed",
            )
        )
    if binding.rule_version != manifest.rule_version:
        findings.append(
            CandidateFinding(
                kind="rule_version_mismatch",
                field="rule_version",
                detail="候选绑定规则版本与权威清单不一致",
                expected=manifest.rule_version,
                actual=binding.rule_version,
                change="changed",
                rule="候选绑定规则版本必须与权威清单一致",
                alternative="按权威清单规则版本重新绑定候选并复验",
                evidence=(
                    f"binding.rule_version={binding.rule_version!r} "
                    f"manifest.rule_version={manifest.rule_version!r}"
                ),
            )
        )
    if (
        _is_binding_token(binding.project)
        and _is_binding_token(manifest.project)
        and binding.project != manifest.project
    ):
        findings.append(
            CandidateFinding(
                kind="project_mismatch",
                field="project",
                detail="候选绑定项目与权威清单不一致",
                expected=manifest.project,
                actual=binding.project,
                rule="候选绑定项目必须与权威清单一致",
                alternative="使用正确项目的候选绑定并重新计算 candidateId",
                evidence=f"binding.project={binding.project!r} manifest.project={manifest.project!r}",
            )
        )
    if binding.template_manifest_digest != manifest_dig:
        findings.append(
            _binding_finding(
                "binding_mismatch",
                "template_manifest_digest",
                "候选绑定模板清单摘要与权威清单重算不一致",
                expected=manifest_dig,
                actual=binding.template_manifest_digest,
                change="changed",
                evidence=f"manifest_digest={manifest_dig}",
            )
        )
    pkg_dig = package_digest(actual_package)
    emb_dig = embedded_copies_digest(actual_package)
    if mode == "package" or actual_package:
        if binding.package_digest != pkg_dig:
            findings.append(
                _binding_finding(
                    "binding_mismatch",
                    "package_digest",
                    "候选绑定包摘要与实际分发件重算不一致",
                    expected=pkg_dig,
                    actual=binding.package_digest,
                    change="changed",
                    evidence=f"actual_entries={len(actual_package)}",
                )
            )
        if binding.embedded_copies_digest != emb_dig:
            findings.append(
                _binding_finding(
                    "binding_mismatch",
                    "embedded_copies_digest",
                    "候选绑定内嵌副本摘要与实际包内副本重算不一致",
                    expected=emb_dig,
                    actual=binding.embedded_copies_digest,
                    change="changed",
                    evidence=f"actual_entries={len(actual_package)}",
                )
            )
    return findings, pkg_dig, emb_dig


def CheckCandidate(
    candidate: ReleaseCandidate,
    manifest: RuleManifest,
    *,
    mode: str = "package",
    policy_id: str = "release-policy-v1",
    environment: str | None = None,
    previous: CandidateCheckReport | None = None,
    package: Sequence[PackageEntry] | None = None,
    evidence_valid: bool = True,
    affected: Sequence[str] | None = None,
    governance_alerts: Sequence[GovernanceAlert] = (),
) -> CandidateCheckReport:
    """Recompute candidate identity and compare four roles x two hosts.

    ``mode="change"`` performs the local check while the candidate evolves and
    may reuse unchanged passing entries; ``mode="package"`` performs the full
    comparison against the actual packaged distribution copies.
    """
    binding = candidate.binding
    computed_id = binding.candidate_id()
    env = environment if environment is not None else binding.verification_env
    actual_package = tuple(package) if package is not None else tuple(candidate.package)
    manifest_dig = manifest_digest(manifest)

    findings, pkg_dig, _emb_dig = _identity_findings(
        candidate, manifest, actual_package, computed_id, manifest_dig, mode
    )
    if mode not in MODES:
        findings.append(
            CandidateFinding(
                kind="invalid_mode",
                detail="不支持的检查模式",
                expected="change|package",
                actual=str(mode),
            )
        )
    if mode == "package" and not actual_package:
        findings.append(
            CandidateFinding(
                kind="package_missing",
                detail="打包后必须提供实际分发件副本进行完整比对",
                expected="package entries",
                actual="empty",
            )
        )

    expected_map: dict[tuple[str, str], ExpectedEntry] = {}
    for entry in manifest.entries:
        key_tuple = (entry.host, entry.role)
        if entry.host not in HOSTS or entry.role not in ROLES:
            findings.append(
                CandidateFinding(
                    kind="unexpected_manifest_target",
                    role=entry.role,
                    host=entry.host,
                    file=entry.file,
                    detail="权威清单包含未知宿主或角色",
                )
            )
            continue
        if key_tuple in expected_map:
            findings.append(
                CandidateFinding(
                    kind="manifest_duplicate",
                    role=entry.role,
                    host=entry.host,
                    file=entry.file,
                    detail="权威清单重复条目",
                )
            )
        expected_map[key_tuple] = entry

    for host in HOSTS:
        for role in ROLES:
            if (host, role) not in expected_map:
                findings.append(
                    CandidateFinding(
                        kind="manifest_incomplete",
                        role=role,
                        host=host,
                        detail="权威清单缺少四角色两宿主条目",
                        expected="present",
                        actual="absent",
                    )
                )

    actual_map: dict[tuple[str, str], PackageEntry] = {}
    for entry in actual_package:
        key_tuple = (entry.host, entry.role)
        if entry.host not in HOSTS or entry.role not in ROLES:
            findings.append(
                CandidateFinding(
                    kind="unexpected_target",
                    role=entry.role,
                    host=entry.host,
                    file=entry.file,
                    detail="实际分发件含未知宿主或角色",
                )
            )
            continue
        if key_tuple in actual_map:
            findings.append(
                CandidateFinding(
                    kind="duplicate_entry",
                    role=entry.role,
                    host=entry.host,
                    file=entry.file,
                    detail="实际分发件重复条目",
                )
            )
            continue
        actual_map[key_tuple] = entry

    entry_digests: dict[str, str] = {}
    entry_status: dict[str, str] = {}
    for host in HOSTS:
        for role in ROLES:
            key = _entry_key(host, role)
            entry_digests[key] = _entry_digest(expected_map.get((host, role)), actual_map.get((host, role)), manifest.rule_version)

    # Bounded reuse: same input digest, policy, environment and valid evidence.
    invalidated: list[str] = []
    reused: list[ReusedCheck] = []
    reuse_allowed = (
        mode == "change"
        and previous is not None
        and previous.evidence_valid
        and evidence_valid
        and previous.policy_id == policy_id
        and previous.environment == env
    )
    candidate_changed = previous is not None and previous.candidate_id != computed_id
    if previous is not None:
        if candidate_changed:
            invalidated.append(f"approval:{previous.candidate_id}")
            invalidated.append("manifest")
            invalidated.extend(["unit_tests", "host_behavior", "install", "independent_review"])
            if affected is not None:
                invalidated.extend(f"entry:{key}" for key in sorted(affected))
        if previous.policy_id != policy_id:
            invalidated.append("policy")
            reuse_allowed = False
        if previous.environment != env:
            invalidated.append("environment")
            reuse_allowed = False
        if not (previous.evidence_valid and evidence_valid):
            invalidated.append("evidence")
            reuse_allowed = False
        if previous.rule_version != manifest.rule_version:
            invalidated.append("rule_version")
            reuse_allowed = False
        if previous.manifest_digest != manifest_dig:
            invalidated.append("manifest")
            if not candidate_changed and affected is None:
                reuse_allowed = False
    reuse_scope: set[str] = set()
    if reuse_allowed and previous is not None:
        if affected is None and (previous.candidate_id != computed_id or previous.manifest_digest != manifest_dig):
            # Impact unknown after candidate/manifest change: rerun everything.
            reuse_allowed = False
        else:
            reuse_scope = {_entry_key(h, r) for h in HOSTS for r in ROLES} - set(affected or ())

    unknown_versions: list[UnknownVersion] = []
    expired: list[dict[str, str]] = []
    raw_alerts: list[GovernanceAlert] = list(manifest.governance_alerts) + list(governance_alerts)

    for host in HOSTS:
        for role in ROLES:
            key = _entry_key(host, role)
            exp = expected_map.get((host, role))
            act = actual_map.get((host, role))
            if exp is None:
                entry_status[key] = "deny"
                continue
            if reuse_allowed and previous is not None and key in reuse_scope:
                if (
                    previous.entry_status.get(key) == "pass"
                    and previous.entry_digests.get(key) == entry_digests[key]
                ):
                    reused.append(
                        ReusedCheck(
                            entry=key,
                            source=f"{previous.candidate_id}:{previous.fingerprint}",
                            dependency_graph=(
                                key,
                                f"rule_version:{manifest.rule_version}",
                                f"manifest:{manifest_dig}",
                            ),
                            policy_id=policy_id,
                            environment=env,
                            input_digest=entry_digests[key],
                        )
                    )
                    entry_status[key] = "reused"
                    continue
            if act is None:
                findings.append(
                    CandidateFinding(
                        kind="missing_entry",
                        role=role,
                        host=host,
                        file=exp.file,
                        detail="实际分发缺少角色/宿主入口",
                        expected="present",
                        actual="absent",
                        change="removed",
                    )
                )
                entry_status[key] = "deny"
                continue

            entry_findings: list[CandidateFinding] = []
            if act.file != exp.file:
                entry_findings.append(
                    CandidateFinding(
                        kind="file_mismatch",
                        role=role,
                        host=host,
                        file=act.file,
                        detail="分发文件路径与权威清单不一致",
                        expected=exp.file,
                        actual=act.file,
                        change="changed",
                    )
                )
            if exp.version_header != manifest.rule_version:
                entry_findings.append(
                    CandidateFinding(
                        kind="manifest_version_header_mismatch",
                        role=role,
                        host=host,
                        file=exp.file,
                        detail="权威清单条目版本头与规则版本不一致",
                        expected=manifest.rule_version,
                        actual=exp.version_header,
                    )
                )

            exp_ids = set(exp.rule_ids)
            act_ids = set(act.rule_ids)
            for rid in sorted(exp_ids - act_ids):
                entry_findings.append(
                    CandidateFinding(
                        kind="missing_rule",
                        role=role,
                        host=host,
                        file=act.file or exp.file,
                        rule_id=rid,
                        detail="分发缺少规则（单端漏项）",
                        expected="present",
                        actual="absent",
                        change="removed",
                    )
                )
            for rid in sorted(act_ids - exp_ids):
                entry_findings.append(
                    CandidateFinding(
                        kind="extra_rule",
                        role=role,
                        host=host,
                        file=act.file or exp.file,
                        rule_id=rid,
                        detail="分发包含权威清单以外的规则",
                        expected="absent",
                        actual="present",
                        change="added",
                    )
                )

            exp_rules = {rule.rule_id: rule for rule in exp.rules}
            act_rules = {rule.rule_id: rule for rule in act.rules}
            missing_reported = exp_ids - act_ids
            extra_reported = act_ids - exp_ids
            for rid in sorted(set(exp_rules) | set(act_rules)):
                exp_rule = exp_rules.get(rid)
                act_rule = act_rules.get(rid)
                if exp_rule is not None and act_rule is None:
                    if rid not in missing_reported:
                        entry_findings.append(
                            CandidateFinding(
                                kind="missing_rule",
                                role=role,
                                host=host,
                                file=act.file or exp.file,
                                rule_id=rid,
                                detail="分发缺少规则正文（单端漏项）",
                                expected="present",
                                actual="absent",
                                change="removed",
                            )
                        )
                    continue
                if exp_rule is None and act_rule is not None:
                    if rid not in extra_reported:
                        entry_findings.append(
                            CandidateFinding(
                                kind="extra_rule",
                                role=role,
                                host=host,
                                file=act.file or exp.file,
                                rule_id=rid,
                                detail="分发包含清单以外的规则正文",
                                expected="absent",
                                actual="present",
                                change="added",
                            )
                        )
                    continue
                if exp_rule is None or act_rule is None:
                    continue
                for attr in ("trigger", "refusal", "managed_boundary"):
                    exp_value = getattr(exp_rule, attr)
                    act_value = getattr(act_rule, attr)
                    if exp_value != act_value:
                        entry_findings.append(
                            CandidateFinding(
                                kind="rule_attribute_diff",
                                role=role,
                                host=host,
                                file=act.file or exp.file,
                                rule_id=rid,
                                field=attr,
                                detail=f"规则 {rid} 的 {attr} 与权威清单不一致",
                                expected=_clip(exp_value),
                                actual=_clip(act_value),
                                change="changed",
                            )
                        )

            exp_perms = set(exp.permissions)
            act_perms = set(act.permissions)
            for perm in sorted(act_perms - exp_perms):
                entry_findings.append(
                    CandidateFinding(
                        kind="extra_permission",
                        role=role,
                        host=host,
                        file=act.file or exp.file,
                        field="permission",
                        detail="分发授予权威清单以外的权限",
                        expected="absent",
                        actual=perm,
                        change="added",
                    )
                )
            for perm in sorted(exp_perms - act_perms):
                entry_findings.append(
                    CandidateFinding(
                        kind="missing_permission",
                        role=role,
                        host=host,
                        file=act.file or exp.file,
                        field="permission",
                        detail="分发缺少权威清单声明的权限",
                        expected=perm,
                        actual="absent",
                        change="removed",
                    )
                )

            header = act.version_header
            content_digest = digest(act.rendered_text, prefix="")
            if not header or not str(header).strip():
                unknown = UnknownVersion(
                    role=role,
                    host=host,
                    file=act.file or exp.file,
                    rule_version=None,
                    reason="missing_version_header",
                    content_digest=content_digest,
                )
                unknown_versions.append(unknown)
                entry_findings.append(
                    CandidateFinding(
                        kind="unknown_version",
                        role=role,
                        host=host,
                        file=act.file or exp.file,
                        detail="缺版本头，单列 unknown（不计入过期）",
                    )
                )
            else:
                parsed_header = _parse_version(header)
                parsed_rule = _parse_version(manifest.rule_version)
                if header == manifest.rule_version or (
                    parsed_header is not None and parsed_rule is not None and parsed_header == parsed_rule
                ):
                    pass
                elif parsed_header is None or parsed_rule is None:
                    unknown = UnknownVersion(
                        role=role,
                        host=host,
                        file=act.file or exp.file,
                        rule_version=str(header),
                        reason="unparseable_version_header",
                        content_digest=content_digest,
                    )
                    unknown_versions.append(unknown)
                    entry_findings.append(
                        CandidateFinding(
                            kind="unknown_version",
                            role=role,
                            host=host,
                            file=act.file or exp.file,
                            detail="版本头无法解析，单列 unknown（不计入过期）",
                            actual=str(header),
                        )
                    )
                elif parsed_header < parsed_rule:
                    expired.append(
                        {
                            "role": role,
                            "host": host,
                            "file": act.file or exp.file,
                            "version_header": str(header),
                            "expected": manifest.rule_version,
                        }
                    )
                    entry_findings.append(
                        CandidateFinding(
                            kind="stale_version",
                            role=role,
                            host=host,
                            file=act.file or exp.file,
                            detail="版本头早于权威规则版本（过期）",
                            expected=manifest.rule_version,
                            actual=str(header),
                            change="changed",
                        )
                    )
                else:
                    entry_findings.append(
                        CandidateFinding(
                            kind="version_mismatch",
                            role=role,
                            host=host,
                            file=act.file or exp.file,
                            detail="版本头与权威规则版本不一致",
                            expected=manifest.rule_version,
                            actual=str(header),
                            change="changed",
                        )
                    )

            if act.rendered_text != exp.rendered_text:
                entry_findings.append(
                    CandidateFinding(
                        kind="render_mismatch",
                        role=role,
                        host=host,
                        file=act.file or exp.file,
                        detail="渲染结果与权威清单不一致" + _first_diff(exp.rendered_text, act.rendered_text),
                        expected=f"len={len(exp.rendered_text)}",
                        actual=f"len={len(act.rendered_text)}",
                        change="changed",
                    )
                )

            if act.package_copy is None:
                if mode == "package":
                    entry_findings.append(
                        CandidateFinding(
                            kind="copy_missing",
                            role=role,
                            host=host,
                            file=act.file or exp.file,
                            detail="实际包内缺少内嵌规则副本",
                        )
                    )
            elif act.package_copy != act.rendered_text:
                entry_findings.append(
                    CandidateFinding(
                        kind="copy_mismatch",
                        role=role,
                        host=host,
                        file=act.file or exp.file,
                        detail="包内副本与渲染结果不一致（旧版/过期副本）"
                        + _first_diff(act.rendered_text, act.package_copy),
                        expected=digest(act.rendered_text, prefix="")[:16],
                        actual=digest(act.package_copy, prefix="")[:16],
                        change="changed",
                    )
                )

            findings.extend(entry_findings)
            entry_status[key] = "deny" if entry_findings else "pass"
            for finding in entry_findings:
                if finding.kind in {
                    "unknown_version",
                    "stale_version",
                    "rule_attribute_diff",
                    "extra_permission",
                    "manifest_version_header_mismatch",
                }:
                    raw_alerts.append(
                        GovernanceAlert(
                            project=binding.project,
                            rule=finding.rule_id or finding.kind,
                            relative_path=finding.file or "",
                            content_digest=digest(
                                {
                                    "kind": finding.kind,
                                    "field": finding.field,
                                    "detail": finding.detail,
                                    "expected": finding.expected,
                                    "actual": finding.actual,
                                },
                                prefix="alert:",
                            ),
                        )
                    )

    alerts = dedupe_governance_alerts(raw_alerts)
    status = "pass" if not findings and not unknown_versions else "deny"
    fingerprint = digest(
        {
            "candidate_id": computed_id,
            "declared_candidate_id": candidate.declared_candidate_id,
            "mode": mode,
            "policy_id": policy_id,
            "environment": env,
            "rule_version": manifest.rule_version,
            "project": binding.project,
            "manifest_digest": manifest_dig,
            "package_digest": pkg_dig,
            "evidence_valid": evidence_valid,
        },
        prefix="cand-report:",
    )
    return CandidateCheckReport(
        candidate_id=computed_id,
        declared_candidate_id=candidate.declared_candidate_id,
        mode=mode,
        policy_id=policy_id,
        environment=env,
        rule_version=manifest.rule_version,
        project=binding.project,
        status=status,
        findings=tuple(findings),
        unknown_versions=tuple(unknown_versions),
        expired=tuple(expired),
        governance_alerts=alerts,
        reused=tuple(reused),
        invalidated=tuple(dict.fromkeys(invalidated)),
        entry_status=entry_status,
        entry_digests=entry_digests,
        manifest_digest=manifest_dig,
        package_digest=pkg_dig,
        evidence_valid=evidence_valid,
        fingerprint=fingerprint,
    )

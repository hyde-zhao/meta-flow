"""Compare: per-directory compatibility conclusions (SPEC-R5-SCAN).

Conflict and unknown take precedence over version comparison.  Conclusions are
one of conflict / unknown / direct_upgrade / migration_required / satisfied,
each with basis, affected parties, gaps and next action.
"""

from __future__ import annotations

from typing import Any

from ..widp_templates import SKILL_TEMPLATES
from .fsutil import compare_versions, sha256_text, version_lt
from .models import (
    ACTION_DO_NOT_MODIFY_SHARED,
    ACTION_GENERATE_PREVIEW,
    ACTION_KEEP,
    ACTION_LIST_GAPS_MIGRATE,
    ACTION_OBTAIN_MATRIX,
    ACTION_PAUSE,
    ACTION_REBIND_RETEST,
    ACTION_RESOLVE_PROVENANCE,
    ACTION_WAIT_EVIDENCE,
    ACTION_WAIT_LOAD_EVIDENCE,
    CONCLUSION_LABELS,
    CONFLICT,
    DIRECT_UPGRADE,
    MIGRATION_REQUIRED,
    ROLE_DIRS,
    ROLES,
    SATISFIED,
    UNKNOWN,
    Basis,
    CompareReport,
    DirectoryConclusion,
    MatchedDirectory,
    NextAction,
    as_plain,
    iso,
    utc_now,
)

REQUIRED_HOST_ENTRY_KINDS = {
    "claude-code": ("instructions", "agent", "settings"),
    "codex": ("instructions", "hooks"),
}

NEXT_ACTION_TEXT = {
    ACTION_REBIND_RETEST: "定位路径与来源，重新绑定并复测",
    ACTION_WAIT_EVIDENCE: "等待该机操作者补证或恢复可达",
    ACTION_OBTAIN_MATRIX: "等待维护者提交实测支持矩阵与最低可证版本",
    ACTION_PAUSE: "暂停升级并保留现状，待兼容证据明确",
    ACTION_WAIT_LOAD_EVIDENCE: "补充实际加载路径与运行版本证据，不得用仓库版本代替",
    ACTION_DO_NOT_MODIFY_SHARED: "未知影响禁止改共享项，先盘点未盘点消费者",
    ACTION_RESOLVE_PROVENANCE: "查清安装来源后重新评估",
    ACTION_GENERATE_PREVIEW: "生成升级预演",
    ACTION_LIST_GAPS_MIGRATE: "列出缺口并执行迁移",
    ACTION_KEEP: "保留现状",
}


def _as_dict(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if hasattr(value, "to_dict"):
        return value.to_dict()
    return as_plain(value)


def _basis(code: str, detail: str = "", evidence: str = "") -> Basis:
    return Basis(code=code, detail=detail, evidence=evidence)


# ---------------------------------------------------------------------------
# Support matrix helpers
# ---------------------------------------------------------------------------


def matrix_present(matrix: Any) -> bool:
    if not isinstance(matrix, dict) or not matrix:
        return False
    keys = (
        "direct_upgrades",
        "pairs",
        "compatible_retain",
        "migrations",
        "min_provable_version",
        "support_matrix",
        "measured_at",
    )
    return any(key in matrix for key in keys)


def _pair_allows(pair: dict[str, Any], host: str, project_type: str) -> bool:
    hosts = pair.get("hosts")
    if hosts and host and host not in hosts:
        return False
    project_types = pair.get("project_types") or pair.get("project_type")
    if project_types:
        if isinstance(project_types, str):
            project_types = [project_types]
        if project_type and project_type not in project_types:
            return False
    return True


def _iter_pairs(matrix: dict[str, Any]):
    for key in ("direct_upgrades", "pairs"):
        for pair in matrix.get(key, []) or []:
            if isinstance(pair, dict):
                yield pair


def direct_proof(
    matrix: Any,
    from_version: str | None,
    to_version: str | None,
    hosts: list[str],
    project_type: str,
) -> tuple[bool, dict[str, Any] | None]:
    if not matrix_present(matrix) or not from_version or not to_version:
        return False, None
    for pair in _iter_pairs(matrix):
        pfrom = pair.get("from") or pair.get("source")
        pto = pair.get("to") or pair.get("target")
        if pfrom != from_version or pto != to_version:
            continue
        proven = pair.get("proven", pair.get("direct_upgrade", pair.get("direct", True)))
        if not proven or pair.get("migration"):
            continue
        if hosts:
            if not all(_pair_allows(pair, host, project_type) for host in hosts):
                continue
        elif not _pair_allows(pair, "", project_type):
            continue
        return True, pair
    return False, None


def migration_reasons(
    matrix: Any,
    from_version: str | None,
    to_version: str | None,
    hosts: list[str],
    project_type: str,
) -> list[str]:
    if not matrix_present(matrix):
        return []
    reasons: list[str] = []
    for pair in _iter_pairs(matrix):
        pfrom = pair.get("from") or pair.get("source")
        pto = pair.get("to") or pair.get("target")
        if pfrom != from_version or pto != to_version:
            continue
        if pair.get("migration"):
            if hosts and not all(_pair_allows(pair, host, project_type) for host in hosts):
                continue
            detail = pair.get("reason") or pair.get("gaps")
            if isinstance(detail, list):
                reasons.extend(str(item) for item in detail)
            elif detail:
                reasons.append(str(detail))
            else:
                reasons.append("matrix marks migration required")
    for item in matrix.get("migrations", []) or []:
        if not isinstance(item, dict):
            continue
        pfrom = item.get("from") or item.get("source")
        pto = item.get("to") or item.get("target")
        if pfrom == from_version and pto == to_version:
            detail = item.get("reason") or item.get("gaps")
            if isinstance(detail, list):
                reasons.extend(str(part) for part in detail)
            elif detail:
                reasons.append(str(detail))
            else:
                reasons.append("matrix marks migration required")
    return reasons


def retain_proof(
    matrix: Any,
    observed_version: str | None,
    candidate_version: str | None,
    hosts: list[str],
    project_type: str,
) -> tuple[bool, dict[str, Any] | None]:
    if not matrix_present(matrix) or not observed_version or not candidate_version:
        return False, None
    for entry in matrix.get("compatible_retain", []) or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("version") != observed_version:
            continue
        with_vals = entry.get("compatible_with") or entry.get("with") or []
        if isinstance(with_vals, str):
            with_vals = [with_vals]
        if candidate_version not in with_vals and "all" not in with_vals:
            continue
        if hosts:
            if not all(_pair_allows(entry, host, project_type) for host in hosts):
                continue
        return True, entry
    return False, None


# ---------------------------------------------------------------------------
# Candidate manifest helpers
# ---------------------------------------------------------------------------


def _candidate_version(candidate: dict[str, Any]) -> str | None:
    version = candidate.get("candidate_version") or candidate.get("version")
    if not version and isinstance(candidate.get("package"), dict):
        version = candidate["package"].get("version")
    return str(version) if version else None


def _candidate_project_id(candidate: dict[str, Any]) -> str | None:
    pid = candidate.get("project_id")
    return str(pid) if pid else None


def _skill_expected(spec: Any, host: str) -> dict[str, Any]:
    if isinstance(spec, str):
        return {"version": spec}
    if not isinstance(spec, dict):
        return {}
    merged = {k: v for k, v in spec.items() if k != "hosts"}
    hosts = spec.get("hosts")
    if isinstance(hosts, dict) and isinstance(hosts.get(host), dict):
        merged.update(hosts[host])
    return merged


def _candidate_entry_tails(role: str | None, raw_key: Any) -> list[str]:
    key = str(raw_key).replace("\\", "/").lstrip("./")
    tails = [key]
    if role and role in ROLE_DIRS:
        prefix = str(ROLE_DIRS[role]).strip("/")
        if prefix and prefix != "." and key.startswith(prefix + "/"):
            tails.append(key[len(prefix) + 1 :])
    return tails


def _entry_matches_observed(observed: str, tails: list[str]) -> bool:
    return any(observed == tail or observed.endswith("/" + tail) for tail in tails)


def _expected_entry_digests(
    host_spec: dict[str, Any], entry_path: str, role: str | None = None
) -> tuple[str | None, str | None]:
    """Return ``(full_sha256, managed_sha256)`` expected for an entry path.

    Candidate manifests use the default role-directory prefix, while real
    workspaces can use ``<project>-contract`` or arbitrary subproject paths;
    match the entry tail relative to the role directory so digest checks work
    on real layouts without weakening path/content checks.
    """

    observed = str(entry_path).replace("\\", "/").lstrip("./")
    entries = host_spec.get("entries")
    if isinstance(entries, dict):
        for raw_key, item in entries.items():
            tails = _candidate_entry_tails(role, raw_key)
            if not _entry_matches_observed(observed, tails):
                continue
            if isinstance(item, dict):
                return item.get("sha256"), item.get("managed_sha256")
            if isinstance(item, str):
                return item, None
    raw_path = host_spec.get("path")
    if raw_path and host_spec.get("sha256"):
        tails = _candidate_entry_tails(role, raw_path)
        if _entry_matches_observed(observed, tails):
            return host_spec["sha256"], host_spec.get("managed_sha256")
    return None, None


def _merge_basis(target: list[Basis], code: str, detail: str = "", evidence: str = "") -> None:
    for item in target:
        if item.code == code and item.detail == detail:
            return
    target.append(_basis(code, detail, evidence))


def _next_action(code: str) -> NextAction:
    return NextAction(code=code, text=NEXT_ACTION_TEXT.get(code, code))


# ---------------------------------------------------------------------------
# Cross-machine matching
# ---------------------------------------------------------------------------


def match_reports(
    observations: list[Any] | Any,
) -> tuple[list[MatchedDirectory], list[dict[str, Any]]]:
    """Match directories by stable project ID and relative path across machines."""
    if not isinstance(observations, (list, tuple)):
        observations = [observations]
    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    machines_seen: set[str] = set()
    for raw in observations:
        report = _as_dict(raw)
        machine = str(report.get("machine_alias") or "unknown")
        machines_seen.add(machine)
        if report.get("reachable") is False:
            continue
        project_id = str(report.get("project_id") or "")
        for directory in report.get("directories", []) or []:
            role = str(directory.get("role") or "")
            rel = str(directory.get("relative_path") or "")
            key = (project_id, rel, role)
            bucket = grouped.setdefault(
                key,
                {"machines": [], "digests": {}},
            )
            if machine not in bucket["machines"]:
                bucket["machines"].append(machine)
            bucket["digests"][machine] = directory.get("directory_digest_before")
    matched: list[MatchedDirectory] = []
    unmatched: list[dict[str, Any]] = []
    for (project_id, rel, role), bucket in sorted(grouped.items()):
        machines = sorted(bucket["machines"])
        if len(machines) > 1:
            digests = [bucket["digests"].get(m) for m in machines]
            digest_match = len(set(digests)) == 1 if all(d is not None for d in digests) else None
            matched.append(
                MatchedDirectory(
                    project_id=project_id,
                    relative_path=rel,
                    role=role,
                    machines=machines,
                    digest_match=digest_match,
                )
            )
        else:
            unmatched.append(
                {
                    "machine_alias": machines[0] if machines else "",
                    "project_id": project_id,
                    "relative_path": rel,
                    "role": role,
                }
            )
    return matched, unmatched


# ---------------------------------------------------------------------------
# Compare
# ---------------------------------------------------------------------------


def Compare(
    observations: list[Any] | Any,
    candidateManifest: dict[str, Any] | Any,
    supportMatrix: dict[str, Any] | None,
    **kwargs: Any,
) -> CompareReport:
    """Public SPEC-R5-SCAN ``Compare`` entry point."""
    return compare(observations, candidateManifest, supportMatrix, **kwargs)


def compare(
    observations: list[Any] | Any,
    candidate_manifest: dict[str, Any] | Any,
    support_matrix: dict[str, Any] | None,
    *,
    now: Any | None = None,
) -> CompareReport:
    """Compare inventory observations with a candidate manifest and matrix."""
    generated_at = iso(utc_now(now))
    if not isinstance(observations, (list, tuple)):
        observations = [observations]
    observation_dicts = [_as_dict(item) for item in observations]
    candidate = _as_dict(candidate_manifest)
    matrix = _as_dict(support_matrix) if support_matrix is not None else None
    candidate_version = _candidate_version(candidate)
    candidate_pid = _candidate_project_id(candidate)
    role_rules = candidate.get("role_rules") or candidate.get("roles") or {}
    candidate_skills = candidate.get("skills") or {}
    candidate_templates = candidate.get("templates") or candidate.get("template") or {}
    state_format = candidate.get("state_format") or {}
    state_format_required = state_format.get("version")
    required_capabilities = list(candidate.get("required_capabilities") or [])
    allowed_scopes = candidate.get("allowed_install_scopes")
    supported_types = candidate.get("supported_project_types")
    shared_modified = list(candidate.get("shared_items_modified") or [])

    conclusions: list[DirectoryConclusion] = []
    all_guards: list[dict[str, Any]] = []

    for report in observation_dicts:
        machine = str(report.get("machine_alias") or "unknown")
        reachable = report.get("reachable", True) is not False and not report.get(
            "unreachable", False
        )
        if not reachable:
            expected_dirs = candidate.get("directories") or [ROLE_DIRS[role] for role in ROLES]
            for rel_dir in expected_dirs:
                conclusions.append(
                    DirectoryConclusion(
                        machine_alias=machine,
                        project_id=candidate_pid or str(report.get("project_id") or ""),
                        directory=str(rel_dir),
                        role="unknown",
                        hosts=[],
                        conclusion=UNKNOWN,
                        label=CONCLUSION_LABELS[UNKNOWN],
                        basis=[
                            _basis(
                                "machine_unreachable",
                                "machine did not produce a reachable inventory report",
                            )
                        ],
                        affected=[f"machine:{machine}"],
                        next_action=_next_action(ACTION_WAIT_EVIDENCE),
                        notes=["machine unreachable; operator evidence required"],
                    )
                )
            continue

        report_findings = report.get("findings") or []
        report_finding_codes = {
            str(item.get("code")) for item in report_findings if isinstance(item, dict)
        }
        command = report.get("command") or {}
        package = report.get("package") or {}
        template = report.get("template") or {}
        capabilities = report.get("capabilities") or {}
        report_pid = str(report.get("project_id") or "")
        report_type = str(report.get("project_type") or "unknown")
        observed_version = command.get("running_version") or None
        package_version = package.get("version") or None
        source_kind = package.get("source_kind") or "unknown"
        shared_items = report.get("shared_items") or []
        shared_by_id = {
            str(item.get("item_id")): item for item in shared_items if isinstance(item, dict)
        }
        report_guards: list[dict[str, Any]] = []
        for item in shared_items:
            if not isinstance(item, dict):
                continue
            if not item.get("modify_allowed", True):
                guard = {
                    "item_id": item.get("item_id"),
                    "path": item.get("path"),
                    "modify_allowed": False,
                    "reason": item.get("reason")
                    or "unknown impact: shared item must not be modified",
                    "uninspected_consumers": item.get("uninspected_consumers", []),
                }
                report_guards.append(guard)
        all_guards.extend(report_guards)

        allowed_roles = role_rules if isinstance(role_rules, dict) else {}
        directories = report.get("directories") or []
        for directory in directories:
            if not isinstance(directory, dict):
                continue
            role = str(directory.get("role") or "unknown")
            rel_dir = str(directory.get("relative_path") or "")
            hosts = list(directory.get("hosts_installed") or [])
            dir_type = str(directory.get("project_type") or report_type)
            dir_scope = str(directory.get("install_scope") or report.get("install_scope") or "")
            dir_pid = str(directory.get("project_id") or report_pid)
            entries = directory.get("entries") or []
            skills = directory.get("skills") or []
            anchor = directory.get("anchor") or {}
            boundary = directory.get("boundary") or {}
            role_findings = [
                finding
                for finding in report_findings
                if not finding.get("role") or finding.get("role") == role
            ]
            dir_findings = role_findings + list(directory.get("findings") or [])
            dir_finding_codes = {
                str(finding.get("code"))
                for finding in dir_findings
                if isinstance(finding, dict)
            }

            conflicts: list[Basis] = []
            unknowns: list[Basis] = []
            gaps: list[dict[str, Any]] = []
            notes: list[str] = []
            affected: set[str] = {f"machine:{machine}", f"project:{dir_pid or report_pid}"}
            evidence_refs: set[str] = set()

            # -- Binding / identity -------------------------------------
            if candidate_pid and report_pid and report_pid != candidate_pid:
                _merge_basis(
                    conflicts,
                    "binding_mismatch",
                    f"observation project_id {report_pid!r} != candidate {candidate_pid!r}",
                )
            if candidate_pid and dir_pid and dir_pid != candidate_pid:
                _merge_basis(
                    conflicts,
                    "binding_mismatch",
                    f"directory project_id {dir_pid!r} != candidate {candidate_pid!r}",
                )
            if dir_pid and report_pid and dir_pid != report_pid:
                _merge_basis(
                    conflicts,
                    "binding_mismatch",
                    f"directory project_id {dir_pid!r} != report {report_pid!r}",
                )
            if allowed_scopes and dir_scope not in allowed_scopes:
                _merge_basis(
                    conflicts,
                    "binding_mismatch",
                    f"install scope {dir_scope!r} not in candidate allowed scopes",
                )
            if supported_types and dir_type not in supported_types:
                if dir_type == "unknown" and "identity_unproven" in dir_finding_codes:
                    _merge_basis(
                        unknowns,
                        "identity_unproven",
                        "project type unknown; identity evidence missing",
                    )
                else:
                    _merge_basis(
                        conflicts,
                        "binding_mismatch",
                        f"project type {dir_type!r} not supported by candidate",
                    )
            for finding in role_findings:
                if not isinstance(finding, dict):
                    continue
                if finding.get("code") == "binding_mismatch":
                    _merge_basis(
                        conflicts,
                        "binding_mismatch",
                        str(finding.get("detail") or ""),
                        str(finding.get("path") or ""),
                    )

            # -- Command / package mismatch -----------------------------
            if (
                command.get("matches_package") is False
                or "command_package_mismatch" in report_finding_codes
            ):
                _merge_basis(
                    conflicts,
                    "command_package_mismatch",
                    f"running {command.get('running_version')} vs package {package_version}",
                    str(command.get("loaded_from") or ""),
                )
            elif (
                observed_version
                and package_version
                and compare_versions(observed_version, package_version) not in (None, 0)
            ):
                _merge_basis(
                    conflicts,
                    "command_package_mismatch",
                    f"running {observed_version} vs package {package_version}",
                )
            if "read_only_violation" in report_finding_codes:
                _merge_basis(
                    conflicts,
                    "read_only_violation",
                    "inventory collection changed the snapshot digest",
                )

            # -- Anchor --------------------------------------------------
            anchor_status = str(anchor.get("status") or "missing")
            anchor_reasons = list(anchor.get("reasons") or [])
            if anchor_status == "stale":
                _merge_basis(
                    conflicts,
                    "anchor_stale",
                    "old session anchor: " + ", ".join(anchor_reasons),
                    str(anchor.get("path") or ""),
                )
            elif anchor_status in ("mismatch", "old_path"):
                _merge_basis(
                    conflicts,
                    "anchor_mismatch",
                    "anchor mismatch: " + ", ".join(anchor_reasons),
                    str(anchor.get("path") or ""),
                )
                if anchor_status == "old_path":
                    _merge_basis(
                        conflicts,
                        "anchor_old_path",
                        "anchor points to an old path: " + ", ".join(anchor_reasons),
                    )
            elif anchor_status == "unselected":
                _merge_basis(
                    unknowns,
                    "anchor_not_selected",
                    "session anchor belongs to another role; this role is not selected",
                )
            elif anchor_status == "missing":
                _merge_basis(unknowns, "anchor_missing", "session anchor missing")
            elif anchor_status == "unproven":
                _merge_basis(unknowns, "anchor_unproven", "session anchor freshness unproven")

            # -- Entry checks (conflicts) --------------------------------
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                host = str(entry.get("host") or "")
                path = str(entry.get("path") or "")
                entry_role = str(entry.get("role") or role)
                entry_findings = [str(code) for code in (entry.get("findings") or [])]
                if not entry.get("present"):
                    _merge_basis(
                        conflicts,
                        "entry_missing",
                        f"{host} {entry.get('kind')} entry missing",
                        path,
                    )
                    affected.add(f"role:{entry_role}@{host}")
                    continue
                for code in entry_findings:
                    if code in (
                        "entry_wrong_role",
                        "entry_unreadable",
                        "entry_role_unproven",
                        "entry_rule_version_missing",
                        "entry_manifest_mismatch",
                        "entry_old_copy",
                        "parent_entry_shadowing",
                        "entry_managed_markers_malformed",
                    ):
                        conflict_code = code
                        if code == "entry_manifest_mismatch":
                            conflict_code = "entry_old_copy"
                        if code == "entry_unreadable":
                            conflict_code = "entry_truncated_or_unreadable"
                        _merge_basis(
                            conflicts,
                            conflict_code,
                            f"{host} {entry.get('kind')} {path}",
                            str(entry.get("loaded_from") or path),
                        )
                        affected.add(f"role:{entry_role}@{host}")
                for ref in entry.get("references") or []:
                    if not isinstance(ref, dict):
                        continue
                    if ref.get("kind", "file") == "file" and ref.get("broken"):
                        _merge_basis(
                            conflicts,
                            "broken_reference",
                            f"{host} {entry.get('kind')} references missing {ref.get('ref')}",
                            path,
                        )
                        affected.add(f"role:{entry_role}@{host}")
                    if ref.get("kind") == "skill" and ref.get("broken"):
                        _merge_basis(
                            conflicts,
                            "broken_reference",
                            f"{host} entry references missing skill {ref.get('ref')}",
                            path,
                        )
                        affected.add(f"role:{entry_role}@{host}")
                        affected.add(f"skill:{ref.get('ref')}")
                if entry_findings.count("entry_rule_version_missing"):
                    affected.add(f"role:{entry_role}@{host}")
                if entry.get("old_copy"):
                    _merge_basis(
                        conflicts,
                        "entry_old_copy",
                        f"{host} {entry.get('kind')} loads old copy {entry.get('loaded_from')}",
                        path,
                    )

            # Missing entries are only meaningful for installed hosts; the
            # collector emits absent required entries, so check per host too.
            entry_presence = {
                (str(e.get("host")), str(e.get("kind")))
                for e in entries
                if isinstance(e, dict) and e.get("present")
            }
            for host in hosts:
                for kind in REQUIRED_HOST_ENTRY_KINDS.get(host, ()):
                    if (host, kind) not in entry_presence:
                        _merge_basis(
                            conflicts,
                            "entry_missing",
                            f"{host} {kind} entry missing",
                        )
                        affected.add(f"role:{role}@{host}")

            # -- Skill checks --------------------------------------------
            for skill in skills:
                if not isinstance(skill, dict):
                    continue
                if not skill.get("effective"):
                    continue
                if skill.get("parent_shadowing"):
                    _merge_basis(
                        conflicts,
                        "parent_skill_shadowing",
                        (
                            f"parent skill {skill.get('path')} shadows "
                            f"{', '.join(skill.get('shadowed') or [])}"
                        ),
                        str(skill.get("path") or ""),
                    )
                    affected.add(f"skill:{skill.get('name')}")
                    affected.add(f"role:{role}@{skill.get('host')}")
                for ref in skill.get("broken_references") or []:
                    if isinstance(ref, dict) and ref.get("broken"):
                        _merge_basis(
                            conflicts,
                            "broken_reference",
                            f"skill {skill.get('name')} references missing {ref.get('ref')}",
                            str(skill.get("path") or ""),
                        )
                        affected.add(f"skill:{skill.get('name')}")
            for finding in dir_findings:
                if not isinstance(finding, dict):
                    continue
                code = finding.get("code")
                if code in (
                    "identity_conflict",
                    "identity_incomplete",
                    "identity_invalid",
                    "install_schema_unknown",
                    "template_version_conflict",
                    "template_digest_missing",
                ):
                    _merge_basis(
                        conflicts,
                        str(code),
                        str(finding.get("detail") or ""),
                        str(finding.get("path") or ""),
                    )
                elif code == "identity_unproven":
                    _merge_basis(
                        unknowns,
                        "identity_unproven",
                        str(finding.get("detail") or ""),
                    )
                elif code == "parent_skill_shadowing":
                    _merge_basis(
                        conflicts,
                        "parent_skill_shadowing",
                        str(finding.get("detail") or ""),
                        str(finding.get("path") or ""),
                    )
                elif code == "broken_reference":
                    # Include skill broken references not represented above.
                    path = str(finding.get("path") or "")
                    already = any(
                        item.code == "broken_reference" and item.evidence == path
                        for item in conflicts
                    )
                    if not already:
                        _merge_basis(
                            conflicts,
                            "broken_reference",
                            str(finding.get("detail") or ""),
                            path,
                        )
                elif code == "broken_skill_reference":
                    already = any(item.code == "broken_reference" for item in conflicts)
                    if not already:
                        _merge_basis(
                            conflicts,
                            "broken_reference",
                            str(finding.get("detail") or ""),
                            str(finding.get("path") or ""),
                        )

            # -- Shared items --------------------------------------------
            guards = list(report_guards)
            for item_id in shared_modified:
                item = shared_by_id.get(str(item_id))
                if item is None:
                    _merge_basis(
                        unknowns,
                        "shared_item_unknown_impact",
                        f"shared item {item_id!r} has unknown consumers/impact",
                    )
                    guards.append(
                        {
                            "item_id": item_id,
                            "path": "",
                            "modify_allowed": False,
                            "reason": "shared item not inventoried; unknown impact",
                            "uninspected_consumers": [],
                        }
                    )
                    affected.add(f"shared:{item_id}")
                    continue
                if not item.get("modify_allowed", True):
                    _merge_basis(
                        unknowns,
                        "shared_item_unknown_impact",
                        f"shared item {item_id!r}: " + str(item.get("reason") or "unknown impact"),
                    )
                    for consumer in item.get("uninspected_consumers") or []:
                        affected.add(f"consumer:{consumer}")
                    affected.add(f"shared:{item_id}")

            # -- Boundary (CHG-0042) --------------------------------------
            local_area = boundary.get("local_process_area") or {}
            archive = boundary.get("archive") or {}
            snapshot = boundary.get("effective_snapshot") or {}
            evidence_ids = [str(item) for item in boundary.get("affected_evidence_ids") or []]
            local_accessible = local_area.get("accessible")
            if local_accessible is False:
                _merge_basis(
                    unknowns,
                    "local_process_area_unavailable",
                    "local process area is not accessible",
                )
                for evidence_id in evidence_ids:
                    affected.add(f"evidence:{evidence_id}")
                    evidence_refs.add(evidence_id)
            if archive.get("configured"):
                if archive.get("mode") == "local":
                    notes.append("archive_local_mode")
                if archive.get("reachable") is False:
                    notes.append("archive_unreachable")
                    if local_accessible is not False:
                        notes.append("local_upgrade_judgement_available")
                    for evidence_id in evidence_ids:
                        affected.add(f"evidence:{evidence_id}")
                        evidence_refs.add(evidence_id)
                    if local_accessible is False:
                        _merge_basis(
                            unknowns,
                            "archive_and_local_unavailable",
                            "archive unreachable and local process area unavailable",
                        )
            else:
                notes.append("archive_local_mode")

            if boundary.get("missing_old_logs"):
                notes.append("old_logs_missing_no_conflict")

            continuation = boundary.get("missing_continuation_inputs") or []
            for item in continuation:
                if not isinstance(item, dict):
                    continue
                input_id = item.get("input_id")
                task_id = item.get("task_id")
                if input_id:
                    affected.add(f"input:{input_id}")
                if task_id:
                    affected.add(f"task:{task_id}")
                gaps.append(
                    {
                        "code": "missing_continuation_input",
                        "separate": True,
                        "input_id": input_id,
                        "task_id": task_id,
                        "reason": item.get("reason") or "",
                    }
                )
            if continuation:
                notes.append("missing_continuation_inputs_listed_separately")

            state_gaps: list[dict[str, Any]] = []
            if not snapshot.get("present"):
                state_gaps.append(
                    {
                        "code": "state_missing",
                        "detail": (
                            "no effective snapshot; STORE constructs an initial "
                            "manifest from approved effective business material"
                        ),
                    }
                )
            elif snapshot.get("confidence") in ("unproven", "missing"):
                _merge_basis(unknowns, "state_unproven", "effective snapshot is unreadable")
            else:
                snap_format = snapshot.get("format_version")
                if snap_format is None:
                    snap_format = boundary.get("state_format_version")
                if state_format_required is not None:
                    if snap_format is None:
                        _merge_basis(
                            unknowns,
                            "state_format_unproven",
                            "snapshot format version is not declared",
                        )
                    else:
                        cmp = compare_versions(str(snap_format), str(state_format_required))
                        if cmp is not None and cmp < 0:
                            state_gaps.append(
                                {
                                    "code": "format_conversion",
                                    "detail": (
                                        f"state format {snap_format} requires conversion "
                                        f"to {state_format_required}"
                                    ),
                                }
                            )
            gaps.extend(state_gaps)

            # -- Load evidence / capabilities ----------------------------
            if not observed_version:
                _merge_basis(
                    unknowns,
                    "load_evidence_missing",
                    "actual running version / load evidence missing; repository version not used",
                )
            requested_host = str(report.get("requested_host") or "auto")
            if requested_host not in ("auto", "any", "") and hosts:
                if requested_host not in hosts:
                    _merge_basis(
                        unknowns,
                        "requested_host_not_installed",
                        f"requested host {requested_host} not installed in {rel_dir}",
                    )
            cap_states: dict[str, bool | None] = {}
            for capability in required_capabilities:
                value = capabilities.get(capability)
                cap_states[capability] = value if isinstance(value, bool) else None
                if capability not in capabilities:
                    _merge_basis(
                        unknowns,
                        "capability_unproven",
                        f"required capability {capability!r} has no observation",
                    )

            # -- Rules comparison ---------------------------------------
            rules_behind: list[str] = []
            rules_ahead: list[str] = []
            rule_unproven: list[str] = []
            role_spec = allowed_roles.get(role) if isinstance(allowed_roles, dict) else None
            if not isinstance(role_spec, dict):
                role_spec = {}
            if allowed_roles and isinstance(allowed_roles, dict) and role not in allowed_roles:
                _merge_basis(
                    unknowns,
                    "candidate_role_missing",
                    f"candidate manifest has no rule entry for role {role!r}",
                )
            role_rule_version = role_spec.get("rule_version")
            host_specs = role_spec.get("hosts") if isinstance(role_spec.get("hosts"), dict) else {}
            for host in hosts:
                host_spec = host_specs.get(host) if isinstance(host_specs, dict) else None
                host_spec = host_spec if isinstance(host_spec, dict) else {}
                expected_rule = host_spec.get("rule_version") or role_rule_version
                if expected_rule is None:
                    continue
                for entry in entries:
                    if not isinstance(entry, dict) or not entry.get("present"):
                        continue
                    if entry.get("host") != host:
                        continue
                    if entry.get("kind") not in ("agent", "instructions"):
                        continue
                    actual_rule = entry.get("role_rule_version")
                    entry_path = str(entry.get("path") or "")
                    if entry.get("legacy_pending_upgrade"):
                        rules_behind.append(f"{host}:{entry_path}:legacy_pending_upgrade")
                    if not actual_rule:
                        continue
                    cmp = compare_versions(str(actual_rule), str(expected_rule))
                    if cmp == -1:
                        rules_behind.append(f"{host}:{entry_path}:{actual_rule}<{expected_rule}")
                    elif cmp == 1:
                        rules_ahead.append(f"{host}:{entry_path}:{actual_rule}>{expected_rule}")
                    elif cmp == 0:
                        expected_sha, expected_managed = _expected_entry_digests(
                            host_spec, entry_path, role=role
                        )
                        if expected_managed:
                            if entry.get("managed_problem"):
                                _merge_basis(
                                    conflicts,
                                    "entry_managed_markers_malformed",
                                    f"{host} {entry_path}: {entry.get('managed_problem')}",
                                    entry_path,
                                )
                                affected.add(f"role:{role}@{host}")
                            elif not entry.get("managed_digest"):
                                _merge_basis(
                                    conflicts,
                                    "entry_digest_mismatch",
                                    (
                                        f"{host} {entry_path} has no managed/user-section "
                                        "digest evidence"
                                    ),
                                    entry_path,
                                )
                                affected.add(f"role:{role}@{host}")
                            elif entry["managed_digest"] != expected_managed:
                                _merge_basis(
                                    conflicts,
                                    "entry_digest_mismatch",
                                    (
                                        f"{host} {entry_path} differs from candidate manifest "
                                        "outside the user section"
                                    ),
                                    entry_path,
                                )
                                affected.add(f"role:{role}@{host}")
                        elif (
                            expected_sha
                            and entry.get("digest")
                            and entry["digest"] != expected_sha
                        ):
                            _merge_basis(
                                conflicts,
                                "entry_digest_mismatch",
                                f"{host} {entry_path} digest differs from candidate manifest",
                                entry_path,
                            )
                            affected.add(f"role:{role}@{host}")

                # Skills expected by the candidate manifest for this host.
                effective_skills = {
                    str(skill.get("name")): skill
                    for skill in skills
                    if isinstance(skill, dict)
                    and skill.get("effective")
                    and skill.get("present")
                    and skill.get("host") == host
                }
                if isinstance(candidate_skills, dict):
                    for skill_name, spec in candidate_skills.items():
                        if isinstance(spec, dict):
                            expected_roles = spec.get("roles")
                            if expected_roles and role not in expected_roles:
                                continue
                        expected = _skill_expected(spec, host)
                        if not expected:
                            continue
                        actual = effective_skills.get(str(skill_name))
                        expected_version = expected.get("version")
                        expected_sha = expected.get("sha256")
                        if actual is None:
                            rules_behind.append(f"skill:{skill_name}:missing")
                            continue
                        actual_version = actual.get("version")
                        # Legacy global templates have no version header. Only an
                        # unchanged distributed copy can inherit the tool version.
                        if not actual_version and actual.get("scope") == "global":
                            original = SKILL_TEMPLATES.get(f"{skill_name}.md")
                            if original and actual.get("digest") == sha256_text(original):
                                actual_version = observed_version
                        if expected_version and actual_version:
                            cmp = compare_versions(str(actual_version), str(expected_version))
                            if cmp == -1:
                                rules_behind.append(
                                    f"skill:{skill_name}:{actual_version}<{expected_version}"
                                )
                            elif cmp == 1:
                                rules_ahead.append(
                                    f"skill:{skill_name}:{actual_version}>{expected_version}"
                                )
                            elif expected_sha and actual.get("digest") != expected_sha:
                                _merge_basis(
                                    conflicts,
                                    "skill_digest_mismatch",
                                    f"skill {skill_name} digest differs from candidate manifest",
                                    str(actual.get("path") or ""),
                                )
                                affected.add(f"skill:{skill_name}")
                        elif expected_sha and actual.get("digest") != expected_sha:
                            if (
                                actual_version
                                and candidate_version
                                and version_lt(str(actual_version), str(candidate_version))
                            ):
                                rules_behind.append(f"skill:{skill_name}:behind")
                            else:
                                _merge_basis(
                                    conflicts,
                                    "skill_digest_mismatch",
                                    f"skill {skill_name} digest differs from candidate manifest",
                                    str(actual.get("path") or ""),
                                )
                                affected.add(f"skill:{skill_name}")

            expected_tpl_version = candidate_templates.get("version")
            expected_tpl_digest = candidate_templates.get("digest")
            if isinstance(expected_tpl_digest, str):
                expected_tpl_digest = expected_tpl_digest.strip() or None
            actual_tpl_version = template.get("version")
            actual_tpl_digest = template.get("digest")
            if isinstance(actual_tpl_digest, str):
                actual_tpl_digest = actual_tpl_digest.strip() or None
            if template.get("version_conflict"):
                _merge_basis(
                    conflicts,
                    "template_version_conflict",
                    str(template.get("version_conflict_detail") or "template version metadata conflict"),
                    str(template.get("path") or ""),
                )
            if template.get("content_missing") or template.get("digest_missing"):
                _merge_basis(
                    conflicts,
                    "template_digest_missing",
                    "observed template content digest missing (empty template)",
                    str(template.get("path") or ""),
                )
            elif actual_tpl_version and not actual_tpl_digest:
                _merge_basis(
                    conflicts,
                    "template_digest_missing",
                    "observed template content digest missing",
                    str(template.get("path") or ""),
                )
            if expected_tpl_version and not expected_tpl_digest:
                _merge_basis(
                    conflicts,
                    "template_digest_missing",
                    "candidate manifest template content digest missing",
                    str(template.get("path") or ""),
                )
            if expected_tpl_version:
                if not actual_tpl_version:
                    rules_behind.append("template:missing")
                else:
                    cmp = compare_versions(str(actual_tpl_version), str(expected_tpl_version))
                    if cmp == -1:
                        rules_behind.append(f"template:{actual_tpl_version}<{expected_tpl_version}")
                    elif cmp == 1:
                        rules_ahead.append(f"template:{actual_tpl_version}>{expected_tpl_version}")
                    elif (
                        expected_tpl_digest
                        and actual_tpl_digest
                        and actual_tpl_digest != expected_tpl_digest
                    ):
                        _merge_basis(
                            conflicts,
                            "template_digest_mismatch",
                            "global template digest differs from candidate manifest",
                            str(template.get("path") or ""),
                        )
            for item in list(rules_behind):
                notes.append(f"managed_mirror_behind:{item}")
            for item in list(rules_ahead):
                notes.append(f"rules_ahead:{item}")

            # -- Provenance check ----------------------------------------
            version_relation = (
                compare_versions(observed_version, candidate_version)
                if observed_version and candidate_version
                else None
            )
            provenance_known = source_kind in ("source", "distribution")
            if not provenance_known and (state_gaps or (version_relation not in (None, 0))):
                _merge_basis(
                    unknowns,
                    "provenance_unknown",
                    "installation source/provenance is unknown",
                )

            # -- Classification ------------------------------------------
            conclusion = None
            primary_unknown_code = None
            satisfied_requirements: list[str] = []

            if conflicts:
                conclusion = CONFLICT
            elif unknowns:
                conclusion = UNKNOWN
                primary_unknown_code = unknowns[0].code
            elif not candidate_version:
                conclusion = UNKNOWN
                primary_unknown_code = "candidate_version_missing"
                _merge_basis(
                    unknowns,
                    "candidate_version_missing",
                    "candidate manifest has no candidate_version",
                )
            else:
                capability_false = [cap for cap, state in cap_states.items() if state is False]
                rules_satisfied = not rules_behind and not rules_ahead and not rule_unproven
                capabilities_satisfied = not capability_false
                if version_relation == 0:
                    if state_gaps:
                        conclusion = MIGRATION_REQUIRED
                    elif rules_behind:
                        if not matrix_present(matrix):
                            conclusion = UNKNOWN
                            primary_unknown_code = "no_support_matrix"
                            _merge_basis(
                                unknowns,
                                "no_support_matrix",
                                "no measured support matrix available",
                            )
                        else:
                            proven, _pair = direct_proof(
                                matrix, observed_version, candidate_version, hosts, dir_type
                            )
                            if proven:
                                conclusion = DIRECT_UPGRADE
                                satisfied_requirements.append("direct_upgrade_proven")
                            else:
                                conclusion = UNKNOWN
                                primary_unknown_code = "repair_proof_missing"
                                _merge_basis(
                                    unknowns,
                                    "repair_proof_missing",
                                    "managed mirror behind without proven repair path",
                                )
                    elif rules_ahead:
                        if not matrix_present(matrix):
                            conclusion = UNKNOWN
                            primary_unknown_code = "no_support_matrix"
                            _merge_basis(
                                unknowns,
                                "no_support_matrix",
                                "no measured support matrix available",
                            )
                        else:
                            retained, _entry = retain_proof(
                                matrix, observed_version, candidate_version, hosts, dir_type
                            )
                            if retained:
                                conclusion = SATISFIED
                                satisfied_requirements.extend(
                                    ["version_satisfied", "rules_satisfied"]
                                )
                            else:
                                conclusion = UNKNOWN
                                primary_unknown_code = "higher_version_compat_unknown"
                                _merge_basis(
                                    unknowns,
                                    "higher_version_compat_unknown",
                                    "higher version compatibility unknown; pause",
                                )
                    elif not capabilities_satisfied:
                        conclusion = UNKNOWN
                        primary_unknown_code = "capability_not_satisfied"
                        _merge_basis(
                            unknowns,
                            "capability_not_satisfied",
                            "required capability missing/false: " + ", ".join(capability_false),
                        )
                    elif not rules_satisfied:
                        conclusion = UNKNOWN
                        primary_unknown_code = "rules_unproven"
                        _merge_basis(
                            unknowns,
                            "rules_unproven",
                            "role rules could not be proven satisfied",
                        )
                    else:
                        conclusion = SATISFIED
                        satisfied_requirements.extend(
                            [
                                "version_satisfied",
                                "rules_satisfied",
                                "binding_satisfied",
                                "capabilities_satisfied",
                            ]
                        )
                elif version_relation == -1:
                    if state_gaps:
                        conclusion = MIGRATION_REQUIRED
                    elif not matrix_present(matrix):
                        conclusion = UNKNOWN
                        primary_unknown_code = "no_support_matrix"
                        _merge_basis(
                            unknowns,
                            "no_support_matrix",
                            "no measured support matrix available",
                        )
                    else:
                        proven, _pair = direct_proof(
                            matrix, observed_version, candidate_version, hosts, dir_type
                        )
                        if proven:
                            conclusion = DIRECT_UPGRADE
                            satisfied_requirements.append("direct_upgrade_proven")
                        else:
                            conclusion = MIGRATION_REQUIRED
                            reasons = migration_reasons(
                                matrix,
                                observed_version,
                                candidate_version,
                                hosts,
                                dir_type,
                            )
                            if reasons:
                                for reason in reasons:
                                    gaps.append({"code": "migration_reason", "detail": reason})
                            else:
                                gaps.append(
                                    {
                                        "code": "no_direct_upgrade_proof",
                                        "detail": (
                                            f"{observed_version} -> {candidate_version} "
                                            "has no proven direct upgrade"
                                        ),
                                    }
                                )
                            min_provable = matrix.get("min_provable_version")
                            if min_provable and version_lt(
                                str(observed_version), str(min_provable)
                            ):
                                gaps.append(
                                    {
                                        "code": "below_min_provable",
                                        "detail": (
                                            f"observed {observed_version} below "
                                            f"min provable {min_provable}"
                                        ),
                                    }
                                )
                elif version_relation == 1:
                    if not matrix_present(matrix):
                        conclusion = UNKNOWN
                        primary_unknown_code = "higher_version_compat_unknown"
                        _merge_basis(
                            unknowns,
                            "higher_version_compat_unknown",
                            "higher version compatibility unknown; pause",
                        )
                        _merge_basis(
                            unknowns,
                            "no_support_matrix",
                            "no measured support matrix available",
                        )
                    else:
                        retained, _entry = retain_proof(
                            matrix, observed_version, candidate_version, hosts, dir_type
                        )
                        if state_gaps:
                            if retained:
                                conclusion = MIGRATION_REQUIRED
                            else:
                                conclusion = UNKNOWN
                                primary_unknown_code = "higher_version_compat_unknown"
                                _merge_basis(
                                    unknowns,
                                    "higher_version_compat_unknown",
                                    "higher version compatibility unknown; pause",
                                )
                        elif retained and not rules_behind and capabilities_satisfied:
                            conclusion = SATISFIED
                            satisfied_requirements.extend(
                                [
                                    "higher_version_retained",
                                    "rules_satisfied",
                                    "binding_satisfied",
                                    "capabilities_satisfied",
                                ]
                            )
                        elif not capabilities_satisfied:
                            conclusion = UNKNOWN
                            primary_unknown_code = "capability_not_satisfied"
                            _merge_basis(
                                unknowns,
                                "capability_not_satisfied",
                                "required capability missing/false: " + ", ".join(capability_false),
                            )
                        else:
                            conclusion = UNKNOWN
                            primary_unknown_code = "higher_version_compat_unknown"
                            _merge_basis(
                                unknowns,
                                "higher_version_compat_unknown",
                                "higher version compatibility unknown; pause",
                            )
                else:
                    conclusion = UNKNOWN
                    primary_unknown_code = "version_unproven"
                    _merge_basis(
                        unknowns,
                        "version_unproven",
                        "version comparison could not be established",
                    )

            # -- Action / basis finalisation ------------------------------
            if conclusion == CONFLICT:
                next_action = _next_action(ACTION_REBIND_RETEST)
            elif conclusion == UNKNOWN:
                code = primary_unknown_code or (unknowns[0].code if unknowns else "unknown")
                if code == "no_support_matrix":
                    next_action = _next_action(ACTION_OBTAIN_MATRIX)
                elif code == "shared_item_unknown_impact":
                    next_action = _next_action(ACTION_DO_NOT_MODIFY_SHARED)
                elif code == "load_evidence_missing":
                    next_action = _next_action(ACTION_WAIT_LOAD_EVIDENCE)
                elif code == "provenance_unknown":
                    next_action = _next_action(ACTION_RESOLVE_PROVENANCE)
                elif code in (
                    "higher_version_compat_unknown",
                    "capability_not_satisfied",
                    "repair_proof_missing",
                    "rules_unproven",
                    "version_unproven",
                    "candidate_version_missing",
                ):
                    next_action = _next_action(ACTION_PAUSE)
                else:
                    next_action = _next_action(ACTION_WAIT_EVIDENCE)
            elif conclusion == DIRECT_UPGRADE:
                next_action = _next_action(ACTION_GENERATE_PREVIEW)
            elif conclusion == MIGRATION_REQUIRED:
                next_action = _next_action(ACTION_LIST_GAPS_MIGRATE)
            else:
                next_action = _next_action(ACTION_KEEP)

            basis: list[Basis] = []
            if conclusion == CONFLICT:
                basis = list(conflicts)
            elif conclusion == UNKNOWN:
                basis = list(unknowns)
            elif conclusion == DIRECT_UPGRADE:
                basis = [
                    _basis(
                        "direct_upgrade_proven", "compatible direct upgrade or mirror repair proven"
                    )
                ]
                if rules_behind:
                    basis.append(
                        _basis(
                            "managed_mirror_behind",
                            "; ".join(rules_behind),
                        )
                    )
                elif version_relation == -1:
                    basis.append(
                        _basis(
                            "version_upgrade_proven",
                            f"{observed_version} -> {candidate_version}",
                        )
                    )
                basis.append(
                    _basis("version_compared", f"{observed_version} -> {candidate_version}")
                )
            elif conclusion == MIGRATION_REQUIRED:
                if state_gaps:
                    for gap in state_gaps:
                        basis.append(_basis(gap["code"], gap.get("detail", "")))
                if version_relation == -1 and (
                    not matrix_present(matrix)
                    or not direct_proof(
                        matrix, observed_version, candidate_version, hosts, dir_type
                    )[0]
                ):
                    basis.append(
                        _basis(
                            "no_direct_upgrade_proof",
                            f"{observed_version} -> {candidate_version} requires migration",
                        )
                    )
                if not basis:
                    basis.append(_basis("migration_required", "state or format migration required"))
            else:
                for item in satisfied_requirements:
                    basis.append(_basis(item, "satisfied"))
                if not basis:
                    basis.append(_basis("satisfied", "all observed requirements satisfied"))

            if continuation:
                for item in continuation:
                    input_id = item.get("input_id")
                    task_id = item.get("task_id")
                    notes.append(
                        "missing_continuation_input:"
                        + ":".join(
                            part for part in (str(input_id or ""), str(task_id or "")) if part
                        )
                    )

            conclusion_obj = DirectoryConclusion(
                machine_alias=machine,
                project_id=dir_pid or report_pid,
                directory=rel_dir,
                role=role,
                hosts=hosts,
                conclusion=conclusion,
                label=CONCLUSION_LABELS.get(conclusion, conclusion),
                basis=basis,
                affected=sorted(affected),
                gaps=gaps,
                next_action=next_action,
                evidence_refs=sorted(evidence_refs),
                shared_item_guards=guards,
                notes=notes,
            )
            conclusions.append(conclusion_obj)

    summary = {
        code: 0 for code in (CONFLICT, UNKNOWN, DIRECT_UPGRADE, MIGRATION_REQUIRED, SATISFIED)
    }
    for conclusion in conclusions:
        summary[conclusion.conclusion] = summary.get(conclusion.conclusion, 0) + 1

    matched, unmatched = match_reports(observation_dicts)
    compare_report = CompareReport(
        generated_at=generated_at,
        candidate_version=candidate_version or "",
        project_id=candidate_pid or "",
        conclusions=conclusions,
        summary=summary,
        shared_item_guards=_dedupe_guards(all_guards),
        matched=matched,
        unmatched=unmatched,
        redaction={"sanitized": True},
    )
    if candidate.get("min_provable_version") is not None:
        compare_report.notes.append("candidate manifest declares min_provable_version")
    return compare_report


def _dedupe_guards(guards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, str]] = set()
    result: list[dict[str, Any]] = []
    for guard in guards:
        key = (str(guard.get("item_id")), str(guard.get("reason")))
        if key in seen:
            continue
        seen.add(key)
        result.append(guard)
    return result

"""HostAdapter -> release_r5 authoritative manifest bridge (SP-10, CHG-0044).

Turns authoritative ``meta_flow.host_adapter.render`` results into release
``RuleManifest``/``ExpectedEntry``/``RuleCopy`` objects, and parses actual
distribution entry files back into ``PackageEntry`` copies for independent
``CheckCandidate`` comparison.

Field sources (DESIGN-R5-INTEGRATION §2.2):
- role/host/file/rendered text/rule ids/version header: HostAdapter RenderResult
  (managed region markers carry role, host and rule version).
- RuleCopy trigger/refusal: derived deterministically from HostAdapter public
  rule source (skill triggers and rule clauses). RuleCopy.managed_boundary holds
  the copied authoritative rule text so any text drift is located per rule.
- permissions: HostAdapter canonical entries carry no permission grants (see
  host_adapter.bind widening guard), so the authoritative expected set is empty;
  an actual distribution carrying extra permissions is rejected as drift.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from meta_flow.host_adapter import (
    HOST_IDS,
    PROJECT_KINDS,
    ROLE_IDS,
    ROLE_RULE_IDS,
    ROLE_RULES,
    ROLE_SKILL_TRIGGERS,
    RenderResult,
    render,
)

from .candidate import (
    HOSTS,
    ROLES,
    ExpectedEntry,
    GovernanceAlert,
    PackageEntry,
    RuleCopy,
    RuleManifest,
)
from .common import normalize_rel_path

_START_MARKER_RE = re.compile(
    r"<!--\s*mf:managed:start\s+role=(?P<role>\S+)\s+host=(?P<host>\S+)\s+"
    r"rule_version=(?P<version>\S+)\s*-->"
)
_END_MARKER = "<!-- mf:managed:end -->"
_LOCAL_RESTRICTION_PREFIX = "本地收紧（只加限制，不放宽授权）："
_CLAUSE_SPLIT = re.compile(r"[。；;]")
_REFUSAL_MARKERS = ("禁止", "不得", "拒绝", "暂停", "停止", "转交", "缺", "不能", "不允许")


class HostManifestError(ValueError):
    """Fail-closed error while building or parsing a host-derived manifest."""

    def __init__(self, message: str, *, deny: Mapping[str, Any] | None = None):
        super().__init__(message)
        self.deny = dict(deny) if deny is not None else None


def _deny_dict(result: RenderResult) -> dict[str, Any] | None:
    if result.deny is None:
        return None
    if hasattr(result.deny, "to_dict"):
        return result.deny.to_dict()
    return dict(result.deny) if isinstance(result.deny, Mapping) else {"message": str(result.deny)}


def _clauses(text: str) -> list[str]:
    return [part.strip() for part in _CLAUSE_SPLIT.split(text) if part.strip()]


def _rule_copy_from_text(role: str, rule_id: str, text: str) -> RuleCopy:
    clauses = _clauses(text)
    triggers = [
        f"{item.get('trigger')}->{item.get('skill')}"
        for item in ROLE_SKILL_TRIGGERS.get(role, ())
        if item.get("source_rule") == rule_id
    ]
    trigger = "; ".join(triggers) if triggers else (clauses[0] if clauses else "")
    refusal = "；".join(
        clause for clause in clauses if any(marker in clause for marker in _REFUSAL_MARKERS)
    )
    # managed_boundary carries the authoritative rule text copied into the entry
    # so a per-rule text change is located and reported as rule_attribute_diff.
    return RuleCopy(
        rule_id=rule_id,
        trigger=trigger,
        refusal=refusal,
        managed_boundary=text,
    )


def _rule_paragraphs(text: str) -> list[str]:
    normalized = text.replace("\r\n", "\n")
    paragraphs = [part.strip() for part in normalized.split("\n\n") if part.strip()]
    if not paragraphs:
        return []
    body = paragraphs[1:]
    return [part for part in body if not part.startswith(_LOCAL_RESTRICTION_PREFIX)]


def _match_rules(
    role: str,
    paragraphs: Sequence[str],
    *,
    strict: bool,
) -> tuple[tuple[str, ...], tuple[RuleCopy, ...]]:
    expected_ids = list(ROLE_RULE_IDS[role])
    authoritative = {ROLE_RULES[role][rid]: rid for rid in expected_ids}
    matched: dict[str, str] = {}
    unmatched: list[tuple[int, str]] = []
    for index, paragraph in enumerate(paragraphs):
        rule_id = authoritative.get(paragraph)
        if rule_id is not None and rule_id not in matched:
            matched[rule_id] = paragraph
        else:
            unmatched.append((index, paragraph))
    if strict and (unmatched or any(rid not in matched for rid in expected_ids)):
        raise HostManifestError(
            "HostAdapter 渲染结果的规则段落与权威规则源不一致",
            deny={"rule": "ROLE_RULES", "role": role},
        )
    synthetic: list[tuple[str, str]] = []
    if unmatched:
        assigned_ids = set(matched)
        missing_ids = [rid for rid in expected_ids if rid not in matched]
        for index, paragraph in unmatched:
            assigned: str | None = None
            if index < len(expected_ids):
                by_position = expected_ids[index]
                if by_position not in assigned_ids:
                    assigned = by_position
            if assigned is None:
                next_missing = next((rid for rid in missing_ids if rid not in assigned_ids), None)
                assigned = next_missing
            if assigned is None:
                assigned = f"unknown-rule-{len(synthetic) + 1}"
                synthetic.append((assigned, paragraph))
            matched[assigned] = paragraph
            assigned_ids.add(assigned)
    ordered_ids = tuple(rid for rid in expected_ids if rid in matched)
    rules = tuple(_rule_copy_from_text(role, rid, matched[rid]) for rid in ordered_ids)
    for rule_id, paragraph in synthetic:
        ordered_ids = (*ordered_ids, rule_id)
        rules = (*rules, _rule_copy_from_text(role, rule_id, paragraph))
    return ordered_ids, rules


def _parse_managed_content(content: str) -> tuple[str, Mapping[str, str] | None]:
    text = content.replace("\r\n", "\n")
    match = _START_MARKER_RE.search(text)
    if match is not None:
        end_index = text.find(_END_MARKER, match.end())
        if end_index != -1:
            inner = text[match.end():end_index].strip("\n")
            return inner, match.groupdict()
    return text.strip("\n"), None


def _normalize_permissions(permissions: Sequence[str] | None) -> tuple[str, ...]:
    if permissions is None:
        return ()
    if isinstance(permissions, (str, bytes)) or not isinstance(permissions, Sequence):
        raise HostManifestError("permissions 必须是字符串列表", deny={"field": "permissions"})
    cleaned: list[str] = []
    for item in permissions:
        if not isinstance(item, str) or not item.strip() or item != item.strip():
            raise HostManifestError(
                f"非法权限项：{item!r}", deny={"field": "permissions", "value": repr(item)}
            )
        cleaned.append(item)
    return tuple(sorted(set(cleaned)))


def _entry_file_from_render(result: RenderResult, base_dir: str | None = None) -> str:
    selection = result.config_selection.get("selection") if isinstance(result.config_selection, Mapping) else {}
    key = "agent_file" if result.host == "claude-code" else "agents_file"
    relative = selection.get(key) if isinstance(selection, Mapping) else None
    if not isinstance(relative, str) or not relative.strip():
        raise HostManifestError(
            f"RenderResult 缺少入口文件选择（{key}）",
            deny={"host": result.host, "role": result.role, "field": "config_selection"},
        )
    relative = relative.strip().replace("\\", "/")
    if base_dir is None:
        base_dir = result.role
    if not isinstance(base_dir, str):
        raise HostManifestError("base_dir 必须是字符串", deny={"host": result.host, "role": result.role})
    base = base_dir.strip().replace("\\", "/")
    if base.startswith("/") or base.endswith("/"):
        raise HostManifestError(
            f"base_dir 必须为相对目录：{base_dir!r}",
            deny={"host": result.host, "role": result.role, "field": "base_dir"},
        )
    base = base.rstrip("/")
    path = relative if base in ("", ".") else f"{base}/{relative}"
    return normalize_rel_path(path)


def _version_header_from_render(result: RenderResult) -> str:
    managed = result.managed_region if isinstance(result.managed_region, Mapping) else {}
    marker = managed.get("start_marker")
    match = _START_MARKER_RE.search(marker) if isinstance(marker, str) else None
    if match is None:
        raise HostManifestError(
            "RenderResult 缺少受管区版本头，无法生成权威清单",
            deny={"host": result.host, "role": result.role, "field": "managed_region.start_marker"},
        )
    header = match.group("version")
    if not result.rule_version or header != result.rule_version:
        raise HostManifestError(
            f"RenderResult 版本头 {header!r} 与 rule_version {result.rule_version!r} 不一致",
            deny={"host": result.host, "role": result.role, "field": "rule_version"},
        )
    return header


def expected_entry_from_render(
    result: RenderResult,
    *,
    file: str | None = None,
    base_dir: str | None = None,
    permissions: Sequence[str] | None = (),
) -> ExpectedEntry:
    """Build an ExpectedEntry only from a successful HostAdapter render result."""

    if not isinstance(result, RenderResult):
        raise HostManifestError("expected_entry_from_render 需要 HostAdapter RenderResult")
    if not result.ok:
        raise HostManifestError(
            f"HostAdapter Render 拒绝：{result.status}",
            deny=_deny_dict(result) or {"status": result.status},
        )
    if result.host not in HOSTS or result.role not in ROLES:
        raise HostManifestError(
            f"RenderResult 的宿主/角色未知：host={result.host!r} role={result.role!r}",
            deny={"host": result.host, "role": result.role},
        )
    if result.rule_ids != ROLE_RULE_IDS[result.role]:
        raise HostManifestError(
            "RenderResult 的规则 ID 集合与权威规则源不一致",
            deny={"host": result.host, "role": result.role, "field": "rule_ids"},
        )
    version_header = _version_header_from_render(result)
    entry_file = normalize_rel_path(file) if file is not None else _entry_file_from_render(result, base_dir)
    rule_ids, rules = _match_rules(result.role, _rule_paragraphs(result.entry), strict=True)
    if not result.file_content:
        raise HostManifestError(
            "RenderResult 缺少文件正文",
            deny={"host": result.host, "role": result.role, "field": "file_content"},
        )
    return ExpectedEntry(
        host=result.host,
        role=result.role,
        file=entry_file,
        rule_ids=rule_ids,
        version_header=version_header,
        rendered_text=result.file_content,
        rules=rules,
        permissions=_normalize_permissions(permissions),
    )


def _lookup(mapping: Mapping[Any, Any] | None, host: str, role: str) -> Any:
    if mapping is None:
        return None
    if (host, role) in mapping:
        return mapping[(host, role)]
    return mapping.get(role)


def _normalize_renders(
    renders: Sequence[RenderResult] | Mapping[tuple[str, str], RenderResult],
) -> dict[tuple[str, str], RenderResult]:
    result: dict[tuple[str, str], RenderResult] = {}
    if isinstance(renders, Mapping):
        for key, value in renders.items():
            if not (isinstance(key, tuple) and len(key) == 2):
                raise HostManifestError(f"renders 键必须为 (host, role)：{key!r}")
            host, role = key
            if (host, role) in result:
                raise HostManifestError(f"renders 重复条目：{host}/{role}")
            result[(str(host), str(role))] = value
    else:
        for value in renders:
            if not isinstance(value, RenderResult):
                raise HostManifestError("renders 元素必须为 HostAdapter RenderResult")
            key = (value.host, value.role)
            if key in result:
                raise HostManifestError(f"renders 重复条目：{value.host}/{value.role}")
            result[key] = value
    expected_keys = {(host, role) for host in HOSTS for role in ROLES}
    missing = sorted(expected_keys - set(result))
    extra = sorted(set(result) - expected_keys)
    if missing or extra:
        raise HostManifestError(
            f"renders 必须覆盖四角色两宿主：缺少 {missing}，多余 {extra}",
            deny={"missing": missing, "extra": extra},
        )
    return result


def build_rule_manifest(
    *,
    project: str,
    rule_version: str,
    project_kind: str = "production",
    renders: Sequence[RenderResult] | Mapping[tuple[str, str], RenderResult] | None = None,
    base_dirs: Mapping[Any, str] | None = None,
    local_restrictions: Mapping[Any, Any] | None = None,
    project_label: str | None = None,
    permissions: Mapping[Any, Sequence[str]] | None = None,
    governance_alerts: Sequence[GovernanceAlert] = (),
) -> RuleManifest:
    """Build the authoritative RuleManifest for four roles x two hosts.

    When ``renders`` is omitted each entry is produced by calling the public
    ``meta_flow.host_adapter.render`` entry point; any render denial or missing
    cell fails closed with :class:`HostManifestError`.
    """

    if not isinstance(project, str) or not project.strip() or project != project.strip():
        raise HostManifestError("project 必须为非空、无首尾空白的项目标识", deny={"field": "project"})
    if not isinstance(rule_version, str) or not rule_version.strip():
        raise HostManifestError("rule_version 必须为非空规则版本", deny={"field": "rule_version"})
    version = rule_version.strip()
    if project_kind not in PROJECT_KINDS:
        raise HostManifestError(
            f"project_kind 未知：{project_kind!r}", deny={"field": "project_kind"}
        )
    if local_restrictions is not None and not isinstance(local_restrictions, Mapping):
        raise HostManifestError("local_restrictions 必须以 (host, role) 或 role 为键", deny={"field": "local_restrictions"})

    if renders is None:
        resolved_renders: dict[tuple[str, str], RenderResult] = {}
        for host in HOST_IDS:
            for role in ROLE_IDS:
                restriction = _lookup(local_restrictions, host, role)
                result = render(
                    version,
                    role,
                    host,
                    project_kind,
                    restriction,
                    project_label=project_label,
                )
                if not result.ok:
                    raise HostManifestError(
                        f"HostAdapter Render 拒绝 {host}/{role}: {result.status}",
                        deny=_deny_dict(result) or {"host": host, "role": role, "status": result.status},
                    )
                resolved_renders[(host, role)] = result
    else:
        resolved_renders = _normalize_renders(renders)

    entries: list[ExpectedEntry] = []
    for host in HOSTS:
        for role in ROLES:
            result = resolved_renders.get((host, role))
            if result is None:
                raise HostManifestError(f"renders 缺少 {host}/{role}")
            if result.host != host or result.role != role:
                raise HostManifestError(
                    f"RenderResult 归属不符：期望 {host}/{role}，实际 {result.host}/{result.role}"
                )
            if result.project_kind != project_kind:
                raise HostManifestError(
                    f"RenderResult project_kind 不一致：期望 {project_kind}，实际 {result.project_kind}"
                )
            if result.rule_version != version:
                raise HostManifestError(
                    f"RenderResult rule_version 不一致：期望 {version}，实际 {result.rule_version}"
                )
            base_dir = _lookup(base_dirs, host, role)
            if base_dir is not None and not isinstance(base_dir, str):
                raise HostManifestError("base_dirs 值必须是字符串", deny={"host": host, "role": role})
            entry_permissions = _lookup(permissions, host, role)
            entries.append(
                expected_entry_from_render(
                    result,
                    base_dir=base_dir,
                    permissions=entry_permissions,
                )
            )
    return RuleManifest(
        rule_version=version,
        entries=tuple(entries),
        project=project,
        governance_alerts=tuple(governance_alerts),
    )


def _same_file(left: Path, right: Path) -> bool:
    """Detect same path aliases, including symlinks and hard links."""

    try:
        if left.exists() and right.exists() and os.path.samefile(left, right):
            return True
    except OSError:
        pass
    try:
        return left.resolve(strict=False) == right.resolve(strict=False)
    except OSError:
        return False


def package_entry_from_content(
    content: str,
    *,
    host: str,
    role: str,
    file: str,
    embedded_copy: str | None = None,
    permissions: Sequence[str] | None = (),
) -> PackageEntry:
    """Parse an actual distribution entry file content into a PackageEntry.

    The parser reads the managed-region markers independently from any expected
    manifest and matches paragraphs against the public HostAdapter rule source.
    Missing markers yield ``version_header=None`` (unknown version, fail-closed).
    ``embedded_copy`` must be supplied from an independent copy source; omitting
    it is recorded as missing (``package_copy=None``) instead of comparing the
    entry with itself.
    """

    if not isinstance(content, str):
        raise HostManifestError("分发件内容必须是文本", deny={"field": "content"})
    if host not in HOSTS or role not in ROLES:
        raise HostManifestError(
            f"未知宿主/角色：host={host!r} role={role!r}", deny={"host": host, "role": role}
        )
    entry_file = normalize_rel_path(file)
    inner, marker = _parse_managed_content(content)
    version_header: str | None = None
    if marker is not None:
        marker_version = marker.get("version", "").strip()
        if (
            marker_version
            and marker.get("role") == role
            and marker.get("host") == host
        ):
            version_header = marker_version
    rule_ids, rules = _match_rules(role, _rule_paragraphs(inner), strict=False)
    if embedded_copy is not None and not isinstance(embedded_copy, str):
        raise HostManifestError("内嵌副本必须是文本", deny={"field": "embedded_copy"})
    return PackageEntry(
        host=host,
        role=role,
        file=entry_file,
        rule_ids=rule_ids,
        version_header=version_header,
        rendered_text=content,
        package_copy=embedded_copy,
        rules=rules,
        permissions=_normalize_permissions(permissions),
    )


def package_entry_from_file(
    path: str | Path,
    *,
    host: str,
    role: str,
    file: str,
    embedded_copy_path: str | Path | None = None,
    embedded_copy: str | None = None,
    permissions: Sequence[str] | None = (),
) -> PackageEntry:
    """Read an actual distribution entry file from disk and parse it."""

    if embedded_copy_path is not None and embedded_copy is not None:
        raise HostManifestError("embedded_copy_path 与 embedded_copy 互斥")
    source = Path(path)
    copy_text = embedded_copy
    if embedded_copy_path is not None:
        copy_path = Path(embedded_copy_path)
        if _same_file(source, copy_path):
            raise HostManifestError(
                f"内嵌副本与分发入口是同一文件（自身路径别名）：{copy_path}",
                deny={"code": "EMBEDDED_SELF_ALIAS", "file": str(copy_path)},
            )
        copy_text = copy_path.read_text(encoding="utf-8")
    return package_entry_from_content(
        source.read_text(encoding="utf-8"),
        host=host,
        role=role,
        file=file,
        embedded_copy=copy_text,
        permissions=permissions,
    )


def read_package_entries(
    manifest: RuleManifest,
    root: str | Path,
    *,
    embedded_copies_root: str | Path | None = None,
    permissions: Mapping[Any, Sequence[str]] | None = None,
) -> tuple[PackageEntry, ...]:
    """Read actual distribution entry files under ``root``.

    Entries and embedded copies are read independently from disk.  Files absent
    on disk are skipped for entries (so CheckCandidate reports ``missing_entry``)
    or recorded with ``package_copy=None`` for missing copies (so package mode
    reports ``copy_missing``).  A missing independent copy source is never
    replaced with the entry text itself; the same path/file alias is rejected.
    """

    base = Path(root)
    if not base.is_dir():
        raise HostManifestError(f"分发根目录不存在：{base}")
    embedded_base = Path(embedded_copies_root) if embedded_copies_root is not None else None
    embedded_resolved: Path | None = None
    if embedded_base is not None:
        if not embedded_base.is_dir():
            raise HostManifestError(
                f"内嵌副本目录不存在：{embedded_base}",
                deny={"code": "EMBEDDED_SOURCE_MISSING", "path": str(embedded_base)},
            )
        if _same_file(base, embedded_base):
            raise HostManifestError(
                "内嵌副本目录与分发根是同一路径（自身路径别名）",
                deny={"code": "EMBEDDED_SELF_ALIAS", "package": str(base), "embedded": str(embedded_base)},
            )
        embedded_resolved = embedded_base.resolve()
    entries: list[PackageEntry] = []
    for expected in manifest.entries:
        path = base / expected.file
        if not path.is_file():
            continue
        copy_text: str | None = None
        if embedded_base is not None:
            copy_path = embedded_base / expected.file
            if copy_path.is_file():
                if _same_file(path, copy_path):
                    raise HostManifestError(
                        f"内嵌副本与分发入口是同一文件（自身路径别名）：{copy_path}",
                        deny={"code": "EMBEDDED_SELF_ALIAS", "file": expected.file},
                    )
                resolved_copy = copy_path.resolve()
                if (
                    embedded_resolved is not None
                    and resolved_copy != embedded_resolved
                    and embedded_resolved not in resolved_copy.parents
                ):
                    raise HostManifestError(
                        f"内嵌副本路径越出内嵌根：{copy_path}",
                        deny={"code": "OUT_OF_SCOPE", "file": expected.file},
                    )
                copy_text = copy_path.read_text(encoding="utf-8")
        entries.append(
            package_entry_from_content(
                path.read_text(encoding="utf-8"),
                host=expected.host,
                role=expected.role,
                file=expected.file,
                embedded_copy=copy_text,
                permissions=_lookup(permissions, expected.host, expected.role),
            )
        )
    return tuple(entries)


__all__ = [
    "HostManifestError",
    "build_rule_manifest",
    "expected_entry_from_render",
    "package_entry_from_content",
    "package_entry_from_file",
    "read_package_entries",
]

"""Read installed host artifacts from disk and drive the real Bind/Probe.

DESIGN-R5-ENTRY §3.2 requires reload evidence to be derived from the actual
written files, the host selection chain and installed skills rather than from
expected render values or caller-declared versions.  This module reads those
files back, builds the real ``bind`` input and the real ``probe`` fixture from
the bytes on disk, and marks the resulting evidence as isolated disk read-back
(never as real host observation).
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .artifacts import (
    default_agent_from_settings,
    extract_render_marker,
    extract_role_header,
    extract_skill_references,
    extract_skill_version,
    extract_version_header,
    invalid_codex_hooks_fields,
    lstat_no_symlinks,
    managed_entry_text,
    parse_flat_yaml,
    parse_json_document,
    parse_rule_paragraphs,
    safe_relative_parts,
    settings_session_hook,
    valid_agent_header,
)
from .bind import bind
from .common import normalize_host, normalize_role
from .models import BindResult, Denial, ProbeResult
from .probe import probe
from .role_skills import SKILL_ROOTS, parse_triggers, role_document, role_triggers, skill_path
from .rules import (
    CURRENT_RULE_VERSION,
    ROLE_RULE_IDS,
    ROLE_RULES,
    body_digest_for_rules,
)

_DOCS = "specs/SPEC-R5-HOST.md §Bind/Probe; DESIGN-R5-ENTRY §3.2; standards/SECURITY.md §5"

_CLAUDE_REQUIRED = (
    "CLAUDE.md",
    ".claude/agents/{role}.md",
    ".claude/settings.json",
)
_CODEX_REQUIRED = (
    "AGENTS.md",
    ".codex/hooks.json",
)

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,191}$")


@dataclass(frozen=True)
class DiskInstallSnapshot:
    root: str
    role: str
    host: str
    project_id: str = ""
    project_kind: str = ""
    metadata: Mapping[str, str] = field(default_factory=dict)
    entries: tuple[dict[str, Any], ...] = ()
    skills: tuple[dict[str, Any], ...] = ()
    files: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    selection_chain: Mapping[str, Any] = field(default_factory=dict)
    rule_version: str | None = None
    findings: tuple[dict[str, Any], ...] = ()

    @property
    def ok(self) -> bool:
        return not self.findings

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": self.root,
            "role": self.role,
            "host": self.host,
            "project_id": self.project_id,
            "project_kind": self.project_kind,
            "metadata": dict(self.metadata),
            "entries": [dict(item) for item in self.entries],
            "skills": [dict(item) for item in self.skills],
            "files": {key: dict(value) for key, value in self.files.items()},
            "selection_chain": dict(self.selection_chain),
            "rule_version": self.rule_version,
            "findings": [dict(item) for item in self.findings],
        }


def _sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _localized_finding(code: str, path: str, message: str, **extra: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"code": code, "path": path, "message": message}
    item.update(extra)
    return item


def _read_file(
    root: Path,
    rel: str,
) -> tuple[bytes | None, int | None, bool, dict[str, Any] | None]:
    """Return (bytes, mode, existed, finding) without following symlinks.

    Paths are lexically normalized (no absolute paths, empty components,
    ``.`` or ``..``) and every component below ``root`` is checked with
    ``lstat`` so a symlinked parent directory cannot read outside the root.
    """

    if root.is_symlink():
        return None, None, True, _localized_finding(
            "ROOT_SYMLINK",
            str(root),
            f"安装根 {root} 是符号链接；禁止从符号链接根读取受管入口。",
        )
    parts, path_error = safe_relative_parts(rel)
    if parts is None:
        return None, None, True, _localized_finding(
            "ENTRY_PATH_UNSAFE",
            str(rel),
            f"安装路径不安全：{path_error}",
        )
    path, st, link_component, error = lstat_no_symlinks(root, parts)
    if error == "ENTRY_SYMLINK":
        return None, None, True, _localized_finding(
            "ENTRY_SYMLINK",
            rel,
            f"安装文件 {rel} 的路径组件 {link_component} 是符号链接；"
            "旧副本或外部目标不得作为受管入口。",
            component=link_component,
        )
    if error is not None:
        return None, None, True, _localized_finding(
            error,
            rel,
            f"安装路径 {rel} 不可读或父组件不是目录：{error}",
        )
    if st is None:
        return None, None, False, None
    if stat.S_ISDIR(st.st_mode):
        return None, None, True, _localized_finding(
            "ENTRY_IS_DIR",
            rel,
            f"安装文件 {rel} 是目录而非受管文件。",
        )
    if not stat.S_ISREG(st.st_mode):
        return None, None, True, _localized_finding(
            "ENTRY_UNREADABLE",
            rel,
            f"安装文件 {rel} 不是普通文件，禁止作为受管入口。",
        )
    try:
        data = path.read_bytes()
        mode = stat.S_IMODE(st.st_mode)
        return data, mode, True, None
    except OSError as exc:
        return None, None, True, _localized_finding(
            "ENTRY_UNREADABLE",
            rel,
            f"安装文件 {rel} 读取失败：{exc}",
        )


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _instruction_entry(
    rel: str,
    *,
    host: str,
    kind: str,
    role: str,
    text: str,
) -> dict[str, Any]:
    inner, marker, _terminated = managed_entry_text(text)
    marker_role = marker.get("role") if marker is not None else None
    body = inner if inner is not None else text
    pairs, errors = parse_triggers(text)
    return {
        "path": rel,
        "host": host,
        "kind": kind,
        "load": "actual",
        "role": extract_role_header(text, marker_role),
        "rule_version": extract_version_header(text),
        "rules": parse_rule_paragraphs(text, role),
        "body": body,
        "skill_references": list(extract_skill_references(text)),
        "skill_triggers": pairs,
        "trigger_errors": errors,
    }


def _settings_entry(rel: str, *, host: str, text: str) -> dict[str, Any]:
    payload = parse_json_document(text)
    entry: dict[str, Any] = {
        "path": rel,
        "host": host,
        "kind": "settings",
        "load": "actual",
    }
    if isinstance(payload, Mapping):
        selected = default_agent_from_settings(payload)
        if selected is not None:
            entry["default_agent"] = selected
        hook = settings_session_hook(payload)
        if hook is not None:
            entry["session_start_hook"] = hook
        if isinstance(payload.get("permissions"), Mapping):
            entry["permissions"] = dict(payload["permissions"])
        elif payload.get("permissions"):
            entry["permissions"] = payload["permissions"]
        if payload.get("grants"):
            entry["grants"] = payload["grants"]
        version = payload.get("rule_version") or payload.get("version")
        entry["rule_version"] = str(version) if version else extract_version_header(text)
    else:
        entry["rule_version"] = extract_version_header(text)
    return entry


def _hooks_entry(rel: str, *, host: str, text: str) -> dict[str, Any]:
    payload = parse_json_document(text)
    entry: dict[str, Any] = {
        "path": rel,
        "host": host,
        "kind": "hooks",
        "load": "actual",
    }
    if isinstance(payload, Mapping):
        hook = settings_session_hook(payload)
        if hook is not None:
            entry["session_start"] = hook
        version = payload.get("rule_version") or payload.get("version")
        entry["rule_version"] = str(version) if version else extract_version_header(text)
        if payload.get("permissions"):
            entry["permissions"] = payload["permissions"]
        if payload.get("grants"):
            entry["grants"] = payload["grants"]
    else:
        entry["rule_version"] = extract_version_header(text)
    return entry


def _read_skills(
    root: Path,
    *,
    host: str,
    role: str,
    project_id: str,
    files: dict[str, dict[str, Any]],
    findings: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    roots = [SKILL_ROOTS[host]]
    if host == "codex":
        roots.append(".codex/skills")
    for base_rel in roots:
        base_parts, base_path_error = safe_relative_parts(base_rel)
        if base_parts is None:
            findings.append(
                _localized_finding(
                    "ENTRY_PATH_UNSAFE",
                    base_rel,
                    f"技能目录路径不安全：{base_path_error}",
                )
            )
            continue
        base, base_st, link_component, base_error = lstat_no_symlinks(root, base_parts)
        if base_error == "ENTRY_SYMLINK":
            findings.append(
                _localized_finding(
                    "SKILL_SYMLINK",
                    base_rel,
                    f"技能目录 {base_rel} 的路径组件 {link_component} 是符号链接，禁止采用。",
                    component=link_component,
                )
            )
            continue
        if base_error is not None:
            findings.append(
                _localized_finding(
                    base_error,
                    base_rel,
                    f"技能目录 {base_rel} 不可读或父组件不是目录：{base_error}",
                )
            )
            continue
        if base_st is None or not stat.S_ISDIR(base_st.st_mode):
            continue
        try:
            children = sorted(base.iterdir(), key=lambda item: item.name)
        except OSError as exc:
            findings.append(
                _localized_finding(
                    "ENTRY_UNREADABLE",
                    base_rel,
                    f"技能目录 {base_rel} 读取失败：{exc}",
                )
            )
            continue
        for child in children:
            if child.is_symlink():
                findings.append(
                    _localized_finding(
                        "SKILL_SYMLINK",
                        f"{base_rel}/{child.name}",
                        f"技能目录 {base_rel}/{child.name} 是符号链接，禁止采用。",
                    )
                )
                continue
            if not child.is_dir():
                continue
            rel = f"{base_rel}/{child.name}/SKILL.md"
            data, mode, existed, error = _read_file(root, rel)
            if error is not None:
                findings.append(error)
                continue
            if not existed or data is None:
                continue
            text = _decode(data)
            files[rel] = {
                "digest": _sha256_bytes(data),
                "size": len(data),
                "mode": mode if mode is not None else 0o644,
            }
            records.append(
                {
                    "name": child.name,
                    "path": rel,
                    "version": extract_skill_version(text) or "",
                    "source": "managed",
                    "project_id": project_id or None,
                    "role": role,
                    "host": host,
                    "digest": _sha256_bytes(data),
                    "loaded": False,
                }
            )
    return records


def _check_role_skills(
    entries: list[dict[str, Any]],
    skills: list[dict[str, Any]],
    role: str,
    host: str,
    findings: list[dict[str, Any]],
) -> None:
    expected = role_triggers(role)
    if not expected:
        return
    version = CURRENT_RULE_VERSION
    by_path = {s["path"]: s for s in skills}

    def report(code: str, path: str, name: str, detail: str, actual: str = "") -> None:
        findings.append(_localized_finding(
            code, path, f"{host}/{role} {name} 期望 {version}，{detail}：{path}。"
            "请保留定制，按对应版本恢复受管文件，再运行 mf skill validate 并重新绑定。",
            role=role, host=host, name=name, expected_version=version, actual_version=actual,
        ))

    for skill in skills:
        name = skill["name"]
        if name in expected.values() and skill["path"] != skill_path(host, name):
            report("SKILL_CONFLICT", skill["path"], name, "存在同名异源技能", skill["version"])
    for entry in entries:
        if "skill_references" not in entry:
            continue
        if entry["rule_version"] != version:
            code = "OLD_RULE_VERSION" if entry["rule_version"] else "UNKNOWN_RULE_VERSION"
            for name in expected.values():
                report(code, entry["path"], name,
                       f"入口规则版本 {entry['rule_version']!r} 不匹配", entry["rule_version"] or "")
        pairs = entry["skill_triggers"]
        for trigger, name in expected.items():
            if pairs.count((trigger, name)) != 1 or entry["trigger_errors"]:
                report("SKILL_TRIGGER_INVALID", entry["path"], name,
                       f"触发项 {trigger}->{name} 缺失、重复或不可解析 {entry['trigger_errors']}")
        for trigger, name in pairs:
            if expected.get(trigger) != name:
                report("SKILL_TRIGGER_INVALID", entry["path"], name, f"未知映射 {trigger}->{name}")
        for ref in entry["skill_references"]:
            if ref not in expected.values() and not any(s["name"] == ref for s in skills):
                report("BROKEN_SKILL_REFERENCE", entry["path"], ref, "引用无法解析")

    for trigger, name in expected.items():
        path = skill_path(host, name)
        record = by_path.get(path)
        if record is None:
            report("SKILL_MISSING", path, name, "文件缺失或不可读取")
        elif record["version"] and record["version"] != version:
            actual = record["version"]
            report("SKILL_VERSION_MISMATCH", path, name, f"实际版本 {actual}", actual)
        elif record["digest"] != _sha256_bytes(role_document(role, trigger, name)):
            report("SKILL_INVALID", path, name, "无法解析或与正式技能不一致", record["version"])


def current_install_session(root: Path) -> dict[str, Any] | None:
    """Resolve a live host from its session-start record, never from installed files."""
    from .. import roles

    sid = roles.current_session_id()
    if not sid:
        return None
    host = roles.current_host()
    anchor = roles.read_anchor(root)
    if (not anchor or anchor["source"] != "session-start"
            or anchor["session_id"] != sid or anchor["root"] != root.resolve()
            or not anchor.get("project_id")
            or (os.environ.get(roles.SESSION_ENV, "").strip()
                and any(os.environ.get(key, "").strip() for key in roles.CODEX_ENV))):
        return None
    session = load_session_from_anchor(
        root, sid, role=anchor["role"], host=host, project_id=anchor["project_id"],
        workspace_root=anchor["workspace_root"],
    )
    if (not session or not session["active"] or session["host"] != host
            or session.get("status", "active") != "active"
            or session["anchor"].get("session_id") != sid
            or session["anchor"].get("source") != "session-start"):
        return None
    return dict(anchor, host=host)


def read_install_snapshot(
    root: str | os.PathLike[str],
    *,
    role: str,
    host: str,
    project_id: str | None = None,
    project_kind: str | None = None,
    check_peer: bool | None = None,
) -> DiskInstallSnapshot:
    """Read installed bytes, selection chain and skills from disk."""

    normalized_role = normalize_role(role) or ""
    normalized_host = normalize_host(host)
    root_path = Path(root)
    root_abs = str(root_path.resolve(strict=False))
    findings: list[dict[str, Any]] = []
    files: dict[str, dict[str, Any]] = {}

    if normalized_role not in ROLE_RULES:
        findings.append(
            _localized_finding(
                "UNKNOWN_ROLE",
                "",
                f"角色未知（role={role!r}）。",
            )
        )
    if normalized_host is None:
        findings.append(
            _localized_finding(
                "UNKNOWN_HOST",
                "",
                f"宿主未知或非单一宿主（host={host!r}）；请按 claude-code/codex 分别读取。",
            )
        )
    root_is_symlink = root_path.is_symlink()
    if root_is_symlink:
        findings.append(
            _localized_finding(
                "ROOT_SYMLINK",
                str(root_path),
                f"安装根 {root_path} 是符号链接；禁止读取根外内容作为安装落盘。",
            )
        )
    if not root_path.is_dir():
        findings.append(
            _localized_finding("ROOT_MISSING", str(root_path), f"安装根不存在：{root_path}")
        )
    if (
        normalized_role not in ROLE_RULES
        or normalized_host is None
        or root_is_symlink
        or not root_path.is_dir()
    ):
        return DiskInstallSnapshot(
            root=root_abs,
            role=normalized_role,
            host=normalized_host or "",
            project_id=str(project_id or ""),
            project_kind=str(project_kind or ""),
            findings=tuple(findings),
        )

    metadata: dict[str, str] = {}
    data, mode, existed, error = _read_file(root_path, ".meta-flow/install.yaml")
    if error is not None:
        findings.append(error)
    elif not existed or data is None:
        findings.append(
            _localized_finding(
                "INSTALL_METADATA_MISSING",
                ".meta-flow/install.yaml",
                "缺少 .meta-flow/install.yaml；无法证明安装身份与版本。",
            )
        )
    else:
        files[".meta-flow/install.yaml"] = {
            "digest": _sha256_bytes(data),
            "size": len(data),
            "mode": mode if mode is not None else 0o644,
        }
        metadata = parse_flat_yaml(_decode(data))

    meta_project_id = metadata.get("project_id", "")
    meta_project_kind = metadata.get("project_kind") or metadata.get("project_type") or ""
    effective_project_id = str(project_id) if project_id is not None else meta_project_id
    effective_project_kind = (
        str(project_kind) if project_kind is not None else meta_project_kind
    )
    if meta_project_id and project_id is not None and str(project_id) != meta_project_id:
        findings.append(
            _localized_finding(
                "INSTALL_IDENTITY_MISMATCH",
                ".meta-flow/install.yaml",
                f"项目 {project_id!r} 与安装记录 project_id={meta_project_id!r} 不一致。",
                expected=str(project_id),
                actual=meta_project_id,
            )
        )
    if (
        meta_project_kind
        and project_kind is not None
        and str(project_kind) != meta_project_kind
    ):
        findings.append(
            _localized_finding(
                "INSTALL_IDENTITY_MISMATCH",
                ".meta-flow/install.yaml",
                f"项目类型 {project_kind!r} 与安装记录 {meta_project_kind!r} 不一致。",
                expected=str(project_kind),
                actual=meta_project_kind,
            )
        )
    if metadata:
        if metadata.get("role") and metadata.get("role") != normalized_role:
            findings.append(
                _localized_finding(
                    "INSTALL_ROLE_MISMATCH",
                    ".meta-flow/install.yaml",
                    f"安装记录角色 {metadata.get('role')!r} 与请求角色 {normalized_role!r} 不一致。",
                )
            )
        recorded_host = metadata.get("host", "")
        if recorded_host and recorded_host not in {normalized_host, "both"}:
            findings.append(
                _localized_finding(
                    "INSTALL_HOST_MISMATCH",
                    ".meta-flow/install.yaml",
                    f"安装记录宿主 {recorded_host!r} 与请求宿主 {normalized_host!r} 不一致。",
                )
            )
        if not metadata.get("rule_version") and not metadata.get("version"):
            findings.append(
                _localized_finding(
                    "INSTALL_VERSION_MISSING",
                    ".meta-flow/install.yaml",
                    "安装记录缺少版本字段。",
                )
            )

    entries: list[dict[str, Any]] = []
    selection_chain: dict[str, Any] = {"host": normalized_host}

    if normalized_host == "claude-code":
        settings_rel = ".claude/settings.json"
        settings_entry: dict[str, Any] | None = None
        data, mode, existed, error = _read_file(root_path, settings_rel)
        if error is not None:
            findings.append(error)
        elif not existed or data is None:
            findings.append(
                _localized_finding(
                    "REQUIRED_ENTRY_MISSING",
                    settings_rel,
                    "缺少 Claude Code 设置选择链 .claude/settings.json。",
                )
            )
        else:
            files[settings_rel] = {
                "digest": _sha256_bytes(data),
                "size": len(data),
                "mode": mode if mode is not None else 0o644,
            }
            text = _decode(data)
            payload = parse_json_document(text)
            if payload is None:
                findings.append(
                    _localized_finding(
                        "SETTINGS_UNREADABLE",
                        settings_rel,
                        "settings.json 不是合法 JSON。",
                    )
                )
            settings_entry = _settings_entry(settings_rel, host="claude-code", text=text)
            selected_agent = settings_entry.get("default_agent")
            selection_chain.update(
                {
                    "settings": settings_rel,
                    "settings_present": True,
                    "default_agent": selected_agent,
                    "role_file": f".claude/agents/{normalized_role}.md",
                    "session_start_hook": settings_entry.get("session_start_hook"),
                }
            )
            if selected_agent is None:
                findings.append(
                    _localized_finding(
                        "SETTINGS_SELECTION_MISSING",
                        settings_rel,
                        "settings.json 未声明可识别的默认 agent。",
                    )
                )
        if settings_entry is not None:
            entries.append(settings_entry)

        for rel, kind in (
            (f".claude/agents/{normalized_role}.md", "role-file"),
            ("CLAUDE.md", "claude-md"),
        ):
            data, mode, existed, error = _read_file(root_path, rel)
            if error is not None:
                findings.append(error)
                continue
            if not existed or data is None:
                findings.append(
                    _localized_finding(
                        "REQUIRED_ENTRY_MISSING",
                        rel,
                        f"缺少 Claude Code 入口 {rel}。",
                    )
                )
                continue
            files[rel] = {
                "digest": _sha256_bytes(data),
                "size": len(data),
                "mode": mode if mode is not None else 0o644,
            }
            text = _decode(data)
            # Preserve the existing missing/legacy rule diagnostics for old installs.
            if (
                kind == "role-file" and extract_version_header(text) == CURRENT_RULE_VERSION
                and not valid_agent_header(text, normalized_role)
            ):
                findings.append(_localized_finding(
                    "AGENT_HEADER_INVALID", rel, "Claude Agent 文件头缺失、角色不匹配或描述为空。",
                ))
            marker = extract_render_marker(text)
            if marker is not None and marker.get("host") != "claude-code":
                findings.append(
                    _localized_finding(
                        "ENTRY_HOST_MISMATCH",
                        rel,
                        f"入口 {rel} 标记宿主 {marker.get('host')!r} 与请求 claude-code 不一致。",
                    )
                )
            entries.append(
                _instruction_entry(rel, host="claude-code", kind=kind, role=normalized_role, text=text)
            )
        selection_chain.setdefault("role_file", f".claude/agents/{normalized_role}.md")
    else:
        for rel, kind in (("AGENTS.md", "agents-md"), ("AGENTS.override.md", "agents-override")):
            data, mode, existed, error = _read_file(root_path, rel)
            if error is not None:
                findings.append(error)
                continue
            if not existed or data is None:
                if rel == "AGENTS.md":
                    findings.append(
                        _localized_finding(
                            "REQUIRED_ENTRY_MISSING",
                            rel,
                            "缺少 Codex 入口 AGENTS.md。",
                        )
                    )
                continue
            files[rel] = {
                "digest": _sha256_bytes(data),
                "size": len(data),
                "mode": mode if mode is not None else 0o644,
            }
            text = _decode(data)
            marker = extract_render_marker(text)
            if marker is not None and marker.get("host") != "codex":
                findings.append(
                    _localized_finding(
                        "ENTRY_HOST_MISMATCH",
                        rel,
                        f"入口 {rel} 标记宿主 {marker.get('host')!r} 与请求 codex 不一致。",
                    )
                )
            entries.append(
                _instruction_entry(rel, host="codex", kind=kind, role=normalized_role, text=text)
            )
        hooks_rel = ".codex/hooks.json"
        data, mode, existed, error = _read_file(root_path, hooks_rel)
        if error is not None:
            findings.append(error)
        elif not existed or data is None:
            findings.append(
                _localized_finding(
                    "REQUIRED_ENTRY_MISSING",
                    hooks_rel,
                    "缺少 Codex 钩子配置 .codex/hooks.json。",
                )
            )
        else:
            files[hooks_rel] = {
                "digest": _sha256_bytes(data),
                "size": len(data),
                "mode": mode if mode is not None else 0o644,
            }
            text = _decode(data)
            payload = parse_json_document(text)
            if payload is None:
                findings.append(
                    _localized_finding(
                        "HOOKS_UNREADABLE",
                        hooks_rel,
                        "hooks.json 不是合法 JSON。",
                    )
                )
            elif isinstance(payload, Mapping) and (
                payload.get("permissions") or payload.get("grants")
            ):
                findings.append(
                    _localized_finding(
                        "BINDING_WIDENS_SCOPE", hooks_rel, "Codex hooks 含权限授予字段。",
                    )
                )
            elif error := invalid_codex_hooks_fields(payload):
                findings.append(_localized_finding("HOOKS_UNREADABLE", hooks_rel, error))
            hooks_entry = _hooks_entry(hooks_rel, host="codex", text=text)
            entries.append(hooks_entry)
            selection_chain.update(
                {
                    "agents_file": "AGENTS.md",
                    "agents_present": any(e.get("path") == "AGENTS.md" for e in entries),
                    "override_present": any(
                        e.get("path") == "AGENTS.override.md" for e in entries
                    ),
                    "hooks_file": hooks_rel,
                    "session_start_hook": hooks_entry.get("session_start"),
                }
            )
        config_rel = ".codex/config.toml"
        data, mode, existed, error = _read_file(root_path, config_rel)
        if error is not None:
            findings.append(error)
        elif existed and data is not None:
            files[config_rel] = {
                "digest": _sha256_bytes(data),
                "size": len(data),
                "mode": mode if mode is not None else 0o644,
            }
            text = _decode(data)
            entries.append(
                {
                    "path": config_rel,
                    "host": "codex",
                    "kind": "config",
                    "load": "actual",
                    "rule_version": extract_version_header(text),
                }
            )

    skills = _read_skills(
        root_path,
        host=normalized_host,
        role=normalized_role,
        project_id=effective_project_id,
        files=files,
        findings=findings,
    )
    _check_role_skills(entries, skills, normalized_role, normalized_host, findings)
    if check_peer is None:
        session = current_install_session(root_path)
        check_peer = not (session and session["host"] == normalized_host
                          and session["role"] == normalized_role
                          and session["project_id"] == effective_project_id)
    if check_peer and metadata.get("host") == "both":
        # Check only the peer's required documents. Its skills and entry chain
        # must never become binding inputs for the selected host.
        for peer in SKILL_ROOTS:
            if peer == normalized_host:
                continue
            peer_skills = []
            for name in role_triggers(normalized_role).values():
                path = skill_path(peer, name)
                data, _, _, error = _read_file(root_path, path)
                if error is not None:
                    findings.append(dict(error, host=peer, name=name))
                if data is not None:
                    peer_skills.append({
                        "name": name,
                        "path": path,
                        "version": extract_skill_version(_decode(data)) or "",
                        "digest": _sha256_bytes(data),
                    })
            _check_role_skills([], peer_skills, normalized_role, peer, findings)
    if not any(entry.get("kind") == "hooks" or entry.get("kind") == "settings" for entry in entries):
        selection_chain.setdefault("session_start_hook", None)
    rule_version = metadata.get("rule_version") or metadata.get("version") or None
    if rule_version is None:
        for entry in entries:
            if entry.get("rule_version"):
                rule_version = str(entry["rule_version"])
                break

    snapshot = DiskInstallSnapshot(
        root=root_abs,
        role=normalized_role,
        host=normalized_host,
        project_id=effective_project_id,
        project_kind=effective_project_kind,
        metadata=metadata,
        entries=tuple(entries),
        skills=tuple(skills),
        files=files,
        selection_chain=selection_chain,
        rule_version=rule_version,
        findings=tuple(findings),
    )
    if metadata.get("host") == "both":
        entry = _selected_disk_entry(snapshot, normalized_role, normalized_host)
        return replace(snapshot, rule_version=entry.get("rule_version") if entry else None)
    return snapshot


def _resolve_workspace_root(root_path: Path) -> Path | None:
    """Resolve the trusted workspace/contract root with the shared rules."""

    from .. import roles

    return roles.workspace_root_for(root_path)


def load_session_from_anchor(
    root: str | os.PathLike[str],
    session_id: str,
    *,
    role: str,
    host: str,
    project_id: str | None = None,
    workspace_root: str | os.PathLike[str] | None = None,
) -> dict[str, Any] | None:
    """Build a Bind session object from the real session-start anchor file.

    ``root`` is the role install root used by Bind.  When the role belongs to
    a trusted workspace (resolved by the shared workspace rules, or supplied
    via ``workspace_root``), the session-start anchor is read only from that
    workspace's ``.meta-flow/session-roles`` store.  A missing, empty or
    damaged workspace anchor store never falls back to a role-subdirectory
    record: the workspace session is authoritative (BUG-0062 / T035 F1).
    Only an independent install without a workspace/contract root (its own root
    is its trust boundary) reads anchors from ``root``.  All anchor locations
    stay inside their supplied root and keep lexical/symlink checks.
    """

    if not isinstance(session_id, str) or not session_id.strip():
        return None
    if session_id != session_id.strip() or ".." in session_id:
        return None
    if not _SESSION_ID_RE.fullmatch(session_id):
        return None
    root_path = Path(root)
    root_key = str(root_path.expanduser().resolve(strict=False))
    detected_workspace = _resolve_workspace_root(root_path)
    if workspace_root is not None:
        trusted_workspace = Path(workspace_root)
        if detected_workspace is not None and (
            str(trusted_workspace.expanduser().resolve(strict=False))
            != str(detected_workspace.expanduser().resolve(strict=False))
        ):
            # An explicit trusted workspace that disagrees with the shared
            # workspace binding cannot authorise a session read.
            return None
    else:
        trusted_workspace = detected_workspace
    if trusted_workspace is not None:
        trusted_key = str(trusted_workspace.expanduser().resolve(strict=False))
        if trusted_key != root_key and not Path(root_key).is_relative_to(
            Path(trusted_key)
        ):
            return None
        search_roots: list[Path] = [trusted_workspace]
    else:
        search_roots = [root_path]
    # Real ``roles.write_anchor`` maps a session id to a hashed basename
    # (``sha256(session_id)[:32].yaml``); legacy fixtures use the validated
    # basename directly.  Both stay inside .meta-flow/session-roles and the
    # read path itself rejects traversal/symlink components.
    hashed_name = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32] + ".yaml"
    candidates = (
        f".meta-flow/session-roles/{hashed_name}",
        f".meta-flow/session-roles/{session_id}.yaml",
    )
    data: bytes | None = None
    anchor_base: Path | None = None
    for search_root in search_roots:
        for rel in candidates:
            found, _mode, existed, error = _read_file(search_root, rel)
            if error is not None:
                return None
            if existed and found is not None:
                data = found
                anchor_base = search_root
                break
            found = None
        if data is not None:
            break
    if data is None or anchor_base is None:
        return None
    raw_anchor = _decode(data)
    fields = parse_flat_yaml(raw_anchor)
    if not fields:
        return None
    expected_workspace = (
        trusted_workspace if trusted_workspace is not None else root_path
    ).expanduser().resolve(strict=False)
    raw_workspace = fields.get("workspace_root")
    if raw_workspace:
        bound = Path(str(raw_workspace)).expanduser()
        if not bound.is_absolute():
            bound = anchor_base / bound
        if bound.resolve(strict=False) != expected_workspace:
            return None
    raw_root = fields.get("root")
    if raw_root:
        bound_root = Path(str(raw_root)).expanduser()
        if not bound_root.is_absolute():
            bound_root = anchor_base / bound_root
        resolved_root = bound_root.resolve(strict=False)
        if resolved_root != expected_workspace and not resolved_root.is_relative_to(
            expected_workspace
        ):
            return None
    anchor: dict[str, Any] = dict(fields)
    # The flat parser strips quotes. Preserve a quoted delivery named "null".
    if re.search(r"(?m)^delivery:[ \t]*(?:null|Null|NULL|~)[ \t]*$", raw_anchor):
        anchor["delivery"] = None
    for key in ("active",):
        if key in fields:
            value = fields[key].strip().lower()
            anchor[key] = value in {"true", "1", "yes"}
    # Real session-start anchors written by roles.write_anchor do not record
    # the host; the session object carries it and Bind validates it against the
    # binding host. Keep the anchor host when present, otherwise use the bound
    # host so legacy anchors stay usable without weakening session checks.
    if "host" not in anchor:
        anchor["host"] = host
    active = anchor.get("active", True)
    session: dict[str, Any] = {
        "id": session_id,
        "host": anchor.get("host") or host,
        "role": normalize_role(anchor.get("role")) or role,
        "project_id": anchor.get("project_id") or project_id,
        "active": active,
        "anchor": anchor,
    }
    if fields.get("status"):
        session["status"] = fields["status"]
    return session


def _disk_deny(
    reason: str,
    message: str,
    *,
    role: str,
    host: str,
    project_id: str = "",
    project_kind: str = "",
    context: Mapping[str, Any] | None = None,
) -> BindResult:
    ctx: dict[str, Any] = {
        "role": role,
        "host": host,
        "project": project_id,
        "project_kind": project_kind,
        "target": "Bind",
    }
    ctx.update(context or {})
    return BindResult(
        ok=False,
        status="deny",
        host=host,
        role=role,
        project_id=project_id,
        project_kind=project_kind,
        deny=Denial(
            reason=reason,
            message=message,
            suggested_channel="mf task show <id> --packet；核对安装落盘文件、选择链与项目绑定后重新生成/重试",
            docs=_DOCS,
            context=ctx,
            retryable=False,
            recovery="恢复缺失或漂移的受管文件、修正选择链/项目绑定后，在新会话重新 Bind/Probe。",
            next_owner="manager",
        ),
        next_owner="manager",
    )


def bind_installed(
    root: str | os.PathLike[str],
    *,
    role: str,
    host: str,
    session: Any = None,
    project: Mapping[str, Any] | None = None,
    task_scope: Mapping[str, Any] | None = None,
    local_restrictions: Any = None,
    expected_rule_version: str | None = None,
    cwd: str | os.PathLike[str] | None = None,
    check_peer: bool | None = None,
) -> BindResult:
    """Read installed files from disk and bind them through the real Bind."""

    normalized_role = normalize_role(role)
    normalized_host = normalize_host(host)
    if normalized_role is None:
        return _disk_deny(
            "MISSING_ROLE" if role in (None, "") else "UNKNOWN_ROLE",
            f"角色缺失或未知（role={role!r}）。",
            role=str(role or ""),
            host=str(host or ""),
        )
    if normalized_host is None:
        return _disk_deny(
            "MISSING_HOST" if host in (None, "") else "UNKNOWN_HOST",
            f"宿主缺失、未知或不唯一（host={host!r}）；请按单一宿主分别绑定。",
            role=normalized_role,
            host=str(host or ""),
        )

    snapshot = read_install_snapshot(
        root,
        role=normalized_role,
        host=normalized_host,
        check_peer=check_peer,
        project_id=str(project.get("id")) if isinstance(project, Mapping) and project.get("id") else None,
        project_kind=str(project.get("kind"))
        if isinstance(project, Mapping) and project.get("kind")
        else None,
    )
    if snapshot.findings:
        first = snapshot.findings[0]
        return _disk_deny(
            str(first.get("code", "INSTALL_INCOMPLETE")),
            str(first.get("message", "安装落盘读取失败。")),
            role=normalized_role,
            host=normalized_host,
            project_id=snapshot.project_id,
            project_kind=snapshot.project_kind,
            context={
                "path": first.get("path"),
                "findings": [dict(item) for item in snapshot.findings],
                "selection_chain": dict(snapshot.selection_chain),
            },
        )

    scope = dict(task_scope or {"allowed_paths": ["**"], "operations": ["read", "edit", "test"]})
    if project is None:
        project_obj: dict[str, Any] = {
            "id": snapshot.project_id,
            "kind": snapshot.project_kind or "meta-flow",
            "bindings": {normalized_role: "."},
            "allowed_paths": ["**"],
            "operations": ["read", "edit", "test"],
            "task_scope": scope,
        }
        if snapshot.rule_version:
            project_obj["rule_version"] = snapshot.rule_version
    else:
        project_obj = dict(project)
    cwd_value = str(cwd) if cwd is not None else snapshot.root
    result = bind(
        snapshot.root,
        cwd_value,
        normalized_role,
        session,
        project_obj,
        host=normalized_host,
        entries=list(snapshot.entries),
        skills=list(snapshot.skills),
        task_scope=scope,
        local_restrictions=local_restrictions,
        expected_rule_version=expected_rule_version,
    )
    if result.ok:
        actual_load = dict(result.actual_load)
        actual_load.update(
            {
                "basis": "installed_disk_read",
                "evidence_level": "isolated_disk",
                "disk_file_count": len(snapshot.files),
                "disk_files": {
                    path: info.get("digest") for path, info in sorted(snapshot.files.items())
                },
            }
        )
        entry_resolution = dict(result.entry_resolution)
        entry_resolution["selection_chain"] = dict(snapshot.selection_chain)
        result = replace(result, actual_load=actual_load, entry_resolution=entry_resolution)
    return result


def _selected_disk_entry(
    snapshot: DiskInstallSnapshot, role: str, host: str
) -> dict[str, Any] | None:
    preferred: str
    if host == "claude-code":
        preferred = f".claude/agents/{role}.md"
    else:
        preferred = "AGENTS.override.md"
    for entry in snapshot.entries:
        if entry.get("path") == preferred:
            return entry
    if host == "codex":
        for entry in snapshot.entries:
            if entry.get("path") == "AGENTS.md":
                return entry
    for entry in snapshot.entries:
        if entry.get("kind") in {"role-file", "claude-md", "agents-md", "agents-override"}:
            return entry
    return None


def disk_probe_fixture(
    root: str | os.PathLike[str],
    *,
    role: str,
    host: str,
    project_kind: str | None = None,
    project_id: str | None = None,
    expected_rule_version: str | None = None,
    behavior: Mapping[str, Any] | None = None,
    capabilities: Mapping[str, Any] | None = None,
    host_semantics: Mapping[str, Any] | None = None,
    host_evidence: Mapping[str, Any] | None = None,
    required_capabilities: Sequence[str] | None = None,
    required_behaviors: Sequence[str] | None = None,
    evidence_level: str = "isolated",
) -> dict[str, Any]:
    """Build a Probe fixture from the bytes actually written on disk.

    Capabilities, host semantics and observable behavior are never invented:
    callers must provide them explicitly (for isolated tests they are fixture
    declarations, never real host observations).
    """

    normalized_role = normalize_role(role) or ""
    normalized_host = normalize_host(host) or ""
    snapshot = read_install_snapshot(
        root,
        role=normalized_role or role,
        host=normalized_host or host,
        project_id=project_id,
        project_kind=project_kind,
    )
    selected = _selected_disk_entry(snapshot, normalized_role, normalized_host)
    rules = dict(selected.get("rules") or {}) if selected is not None else {}
    entry_text = str(selected.get("body") or "") if selected is not None else ""
    if normalized_role in ROLE_RULES and normalized_host in {"claude-code", "codex"}:
        digest = body_digest_for_rules(normalized_role, rules)
    else:
        digest = ""
    fixture: dict[str, Any] = {
        "host": normalized_host,
        "role": normalized_role,
        "project_kind": project_kind or snapshot.project_kind or "meta-flow",
        "expected_rule_version": expected_rule_version or CURRENT_RULE_VERSION,
        "rules": rules,
        "entry": entry_text,
        "source": {
            "path": selected.get("path") if selected is not None else "",
            "origin": "install",
            "version": (
                selected.get("rule_version") if selected is not None else None
            )
            or snapshot.rule_version
            or "",
            "digest": digest,
        },
        "evidence_level": evidence_level,
    }
    if behavior is not None:
        fixture["behavior"] = dict(behavior)
    if capabilities is not None:
        fixture["capabilities"] = dict(capabilities)
    if host_semantics is not None:
        fixture["host_semantics"] = dict(host_semantics)
    if host_evidence is not None:
        fixture["host_evidence"] = dict(host_evidence)
    if required_capabilities is not None:
        fixture["required_capabilities"] = list(required_capabilities)
    if required_behaviors is not None:
        fixture["required_behaviors"] = list(required_behaviors)
    return fixture


def probe_installed(
    root: str | os.PathLike[str],
    *,
    role: str,
    host: str,
    binding: Any,
    project_kind: str | None = None,
    project_id: str | None = None,
    expected_rule_version: str | None = None,
    behavior: Mapping[str, Any] | None = None,
    capabilities: Mapping[str, Any] | None = None,
    host_semantics: Mapping[str, Any] | None = None,
    host_evidence: Mapping[str, Any] | None = None,
    required_capabilities: Sequence[str] | None = None,
    required_behaviors: Sequence[str] | None = None,
    evidence_level: str = "isolated",
) -> ProbeResult:
    fixture = disk_probe_fixture(
        root,
        role=role,
        host=host,
        project_kind=project_kind,
        project_id=project_id,
        expected_rule_version=expected_rule_version,
        behavior=behavior,
        capabilities=capabilities,
        host_semantics=host_semantics,
        host_evidence=host_evidence,
        required_capabilities=required_capabilities,
        required_behaviors=required_behaviors,
        evidence_level=evidence_level,
    )
    return probe(binding, fixture)


def disk_rule_ids(role: str) -> tuple[str, ...]:
    return ROLE_RULE_IDS.get(role, ())


__all__ = [
    "DiskInstallSnapshot",
    "bind_installed",
    "disk_probe_fixture",
    "disk_rule_ids",
    "load_session_from_anchor",
    "probe_installed",
    "read_install_snapshot",
]

"""Authoritative install artifacts generated from the HostAdapter rule source.

SPEC-R5-HOST defines the single role rule body (G + four role statements).
This module turns a successful ``render`` result into the exact managed files
that an install or upgrade must write (DESIGN-R5-ENTRY §3.2):

* entry documents carry the version header, managed boundary, permission
  statement, per-rule manifest summary, skill triggers and the rendered
  G + role-four body inside both the upgrade section markers (``id=body`` /
  ``id=custom``) and the HostAdapter render markers;
* host configuration files carry the real selection chain (``agent`` /
  hooks) without granting permissions;
* metadata files record rule version, role, project binding and artifact
  digest so disk read-back can prove which artifact was installed.

Nothing here reads the filesystem; :mod:`meta_flow.host_adapter.disk` reads
the written bytes back and drives the real Bind/Probe entry points.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ..authorization import PRETOOL_MATCHER
from .common import (
    canonical_digest,
    normalize_host,
    normalize_project_kind,
    normalize_role,
    text_digest,
)
from .models import Denial, RenderResult
from .render import render
from .role_skills import parse_triggers, role_document, role_triggers, skill_path
from .rules import (
    HOST_IDS,
    ROLE_LOCATIONS,
    ROLE_RULE_IDS,
    ROLE_RULES,
    ROLE_SKILL_TRIGGERS,
    ROLE_TITLES,
    canonical_body_digest,
    text_has_widening,
)

_DOCS = "specs/SPEC-R5-HOST.md §Render; architecture/DESIGN-R5-ENTRY.md §3.2; standards/SECURITY.md §5"

INSTALL_ARTIFACT_SCHEMA = 1
INSTALL_YAML_SCHEMA = 3
DEFAULT_FILE_MODE = 0o644

INSTALL_SKILLS: tuple[tuple[str, str, str, str], ...] = (
    ("skill-a", "团队定制技能 A", "customizable", "skill"),
    ("skill-b", "团队定制技能 B", "customizable", "skill"),
    ("skill-c", "团队定制技能 C", "customizable", "skill"),
    ("reviewer", "独立评审技能", "protected", "reviewer"),
)

MANAGED_BOUNDARY_TEXT = (
    "受管区由 mf 生成和升级；区外用户与 reviewer 定制保留；"
    "绑定只能收紧，不得放宽授权。"
)
PERMISSIONS_TEXT = "无额外授权；权限只来自角色边界与任务授权，绑定只能收紧。"
MANAGED_BODY_START = "<!-- mf:managed:start id=body -->"
MANAGED_BODY_END = "<!-- mf:managed:end id=body -->"
USER_SECTION = (
    "<!-- mf:user:start id=custom -->\n"
    "## 用户自定义区域\n"
    "\n"
    "（升级保留此区域内容）\n"
    "<!-- mf:user:end id=custom -->\n"
)

RENDER_START_RE = re.compile(
    r"<!--\s*mf:managed:start\s+role=(?P<role>\S+)\s+host=(?P<host>\S+)\s+"
    r"rule_version=(?P<version>\S+)\s*-->"
)
RENDER_END = "<!-- mf:managed:end -->"
_RULE_VERSION_PATTERNS = (
    re.compile(r"rule_version=([0-9][\w.+-]*)"),
    re.compile(r"<!--\s*rule[_-]?version\s*:\s*([0-9][\w.+-]*)\s*-->"),
    re.compile(r"(?im)^\s*>?\s*rule[_-]?version\s*:\s*([0-9][\w.+-]*)"),
)
_ROLE_HEAD_RE = re.compile(r"以\s*(Manager|Designer|Worker|Maintainer)\s*服务")
_ROLE_DECL_RE = re.compile(r"(?i)当前角色\s*[:：]\s*(manager|designer|worker|maintainer)")
_SKILL_REF_RE = re.compile(r"skill:([A-Za-z0-9_][A-Za-z0-9_.-]*)")
_SKILL_VERSION_RE = re.compile(r"(?im)^\s*>\s*version\s*:\s*([0-9][\w.+-]*)")
_SKILL_VERSION_ALT_RE = re.compile(r"(?i)version\s*[:=]\s*([0-9][\w.+-]*)")
_SESSION_HOOK_COMMAND = "mf hook session-start"


def _deny(
    reason: str,
    message: str,
    *,
    role: str = "",
    host: str = "",
    project_kind: str = "",
    context: Mapping[str, Any] | None = None,
    recovery: str = "",
    next_owner: str = "manager",
) -> Denial:
    ctx = dict(context or {})
    ctx.update({"role": role, "host": host, "project_kind": project_kind, "target": "InstallArtifact"})
    return Denial(
        reason=reason,
        message=message,
        suggested_channel="mf task show <id> --packet；核对角色、宿主与项目绑定后重新生成安装产物",
        docs=_DOCS,
        context=ctx,
        retryable=False,
        recovery=recovery or "核对角色、宿主、项目类型与本地收紧项；仅允许收紧，不得放宽权限。",
        next_owner=next_owner,
    )


def _sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class RuleManifestEntry:
    rule_id: str
    text: str
    version: str
    source: str
    digest: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class InstallFile:
    path: str
    kind: str
    policy: str
    content: bytes
    mode: int = DEFAULT_FILE_MODE
    host: str = ""
    rule_version: str = ""

    @property
    def digest(self) -> str:
        return _sha256_bytes(self.content)

    @property
    def text(self) -> str:
        return self.content.decode("utf-8")

    def identity(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "kind": self.kind,
            "policy": self.policy,
            "digest": self.digest,
            "mode": self.mode,
            "host": self.host,
            "rule_version": self.rule_version,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.identity(),
            "size": len(self.content),
        }


@dataclass(frozen=True)
class InstallArtifact:
    ok: bool
    status: str
    rule_version: str = ""
    role: str = ""
    host: str = ""
    project_kind: str = ""
    project_id: str = ""
    entry_files: Mapping[str, str] = field(default_factory=dict)
    version_header: str = ""
    rule_ids: tuple[str, ...] = ()
    rule_manifest: tuple[RuleManifestEntry, ...] = ()
    permissions: tuple[str, ...] = ()
    managed_boundary: Mapping[str, Any] = field(default_factory=dict)
    skill_triggers: tuple[dict[str, Any], ...] = ()
    source_digest: str = ""
    candidate_digest: str = ""
    artifact_digest: str = ""
    files: tuple[InstallFile, ...] = ()
    deny: Denial | None = None
    next_owner: str | None = None

    def file_map(self) -> dict[str, InstallFile]:
        return {item.path: item for item in self.files}

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "rule_version": self.rule_version,
            "role": self.role,
            "host": self.host,
            "project_kind": self.project_kind,
            "project_id": self.project_id,
            "entry_files": dict(self.entry_files),
            "version_header": self.version_header,
            "rule_ids": list(self.rule_ids),
            "rule_manifest": [item.to_dict() for item in self.rule_manifest],
            "permissions": list(self.permissions),
            "managed_boundary": dict(self.managed_boundary),
            "skill_triggers": [dict(item) for item in self.skill_triggers],
            "source_digest": self.source_digest,
            "candidate_digest": self.candidate_digest,
            "artifact_digest": self.artifact_digest,
            "files": [item.to_dict() for item in self.files],
            "deny": self.deny.to_dict() if self.deny is not None else None,
            "next_owner": self.next_owner,
        }


@dataclass(frozen=True)
class InstallValidation:
    ok: bool
    status: str
    artifact_digest: str = ""
    rule_ids: tuple[str, ...] = ()
    rules_complete: bool = False
    version_header: str = ""
    permissions: tuple[str, ...] = ()
    managed_boundary: Mapping[str, Any] = field(default_factory=dict)
    skill_triggers: tuple[dict[str, Any], ...] = ()
    checked_files: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    drifted: tuple[str, ...] = ()
    findings: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "artifact_digest": self.artifact_digest,
            "rule_ids": list(self.rule_ids),
            "rules_complete": self.rules_complete,
            "version_header": self.version_header,
            "permissions": list(self.permissions),
            "managed_boundary": dict(self.managed_boundary),
            "skill_triggers": [dict(item) for item in self.skill_triggers],
            "checked_files": list(self.checked_files),
            "missing": list(self.missing),
            "drifted": list(self.drifted),
            "findings": [dict(item) for item in self.findings],
        }


# ---------------------------------------------------------------------------
# Shared parsing helpers (also used by the disk reader/validator)
# ---------------------------------------------------------------------------


def managed_entry_text(text: str) -> tuple[str | None, Mapping[str, str] | None, bool]:
    """Return (inner entry text, render marker groups, terminated)."""

    match = RENDER_START_RE.search(text)
    if match is None:
        return None, None, False
    end = text.find(RENDER_END, match.end())
    if end == -1:
        return text[match.end() :].strip("\n"), match.groupdict(), False
    return text[match.end() : end].strip("\n"), match.groupdict(), True


def extract_managed_entry(text: str) -> str | None:
    inner, _, _ = managed_entry_text(text)
    return inner


def extract_render_marker(text: str) -> Mapping[str, str] | None:
    match = RENDER_START_RE.search(text)
    return match.groupdict() if match is not None else None


def extract_version_header(text: str) -> str | None:
    for pattern in _RULE_VERSION_PATTERNS:
        match = pattern.search(text)
        if match is not None:
            return match.group(1).rstrip(".")
    return None


def extract_role_header(text: str, marker_role: Any = None) -> str | None:
    match = _ROLE_HEAD_RE.search(text)
    if match is not None:
        return normalize_role(match.group(1))
    match = _ROLE_DECL_RE.search(text)
    if match is not None:
        return normalize_role(match.group(1))
    if marker_role is not None:
        return normalize_role(marker_role)
    return None


def parse_rule_paragraphs(text: str, role: str) -> dict[str, str]:
    """Match paragraphs against the canonical G + role-four rule source.

    Only exact canonical paragraphs count; altered, missing or other-role text
    is never substituted from expected values.
    """

    inner = extract_managed_entry(text)
    source = inner if inner is not None else text
    paragraphs = [
        part.strip()
        for part in source.replace("\r\n", "\n").split("\n\n")
        if part.strip()
    ]
    wanted = {
        ROLE_RULES[role][rule_id].strip(): rule_id
        for rule_id in ROLE_RULE_IDS[role]
    }
    found: dict[str, str] = {}
    for paragraph in paragraphs:
        rule_id = wanted.get(paragraph)
        if rule_id is not None and rule_id not in found:
            found[rule_id] = ROLE_RULES[role][rule_id]
    return found


def extract_skill_references(text: str) -> tuple[str, ...]:
    pairs, _ = parse_triggers(text)
    return tuple(sorted(set(_SKILL_REF_RE.findall(text)) | {name for _, name in pairs}))


def default_agent_from_settings(payload: Any) -> str | None:
    if not isinstance(payload, Mapping):
        return None
    for key in ("defaultAgent", "default_agent", "agent"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return normalize_role(value)
    for nested_key in ("agents", "claude", "settings"):
        nested = payload.get(nested_key)
        if isinstance(nested, Mapping):
            found = default_agent_from_settings(nested)
            if found is not None:
                return found
    return None


def settings_session_hook(payload: Any) -> str | None:
    if not isinstance(payload, Mapping):
        return None
    if _SESSION_HOOK_COMMAND in json.dumps(payload, ensure_ascii=False):
        return _SESSION_HOOK_COMMAND
    return None


def parse_json_document(text: str) -> Any | None:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def parse_flat_yaml(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        if stripped.startswith("-"):
            continue
        key, value = stripped.split(":", 1)
        key = key.strip()
        if key and " " not in key:
            fields[key] = value.strip().strip("'\"")
    return fields


def extract_skill_version(text: str) -> str | None:
    for pattern in (_SKILL_VERSION_RE, _SKILL_VERSION_ALT_RE):
        match = pattern.search(text)
        if match is not None:
            return match.group(1).rstrip(".")
    return None


def _format_triggers(role: str) -> str:
    return "; ".join(
        f"{item.get('trigger')}->{item.get('skill')}"
        for item in ROLE_SKILL_TRIGGERS[role]
    )


def skill_document(name: str, description: str, version: str) -> bytes:
    return (
        f"# {name}\n\n"
        f"> version: {version}\n\n"
        f"version: {version}\n\n"
        f"{description}\n"
    ).encode()


def settings_document(role: str, version: str) -> bytes:
    payload: dict[str, Any] = {
        "agent": role,
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": PRETOOL_MATCHER,
                    "hooks": [{"type": "command", "command": "mf hook pretool"}],
                }
            ],
            "SessionStart": [
                {
                    "matcher": "startup|resume|clear|compact",
                    "hooks": [{"type": "command", "command": _SESSION_HOOK_COMMAND}],
                }
            ],
        },
        "version": version,
    }
    if role == "worker":
        payload["worktree"] = {"bgIsolation": "none"}
    return (json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode(
        "utf-8"
    )


def valid_agent_header(text: str, role: str) -> bool:
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        return False
    try:
        header = yaml.safe_load("\n".join(lines[1:lines.index("---", 1)]))
    except (ValueError, yaml.YAMLError):
        return False
    return (
        isinstance(header, dict) and header.get("name") == role
        and isinstance(header.get("description"), str) and bool(header["description"].strip())
    )


def invalid_codex_hooks_fields(payload: Any) -> str | None:
    if not isinstance(payload, dict) or not isinstance(payload.get("hooks"), dict):
        return "Codex hooks.json 缺少 hooks 对象。"
    unknown = sorted(set(payload) - {"hooks", "description"})
    if unknown:
        return "Codex hooks.json 不支持顶层字段 " + ", ".join(unknown)
    return None


def codex_hooks_document(version: str) -> bytes:
    payload: dict[str, Any] = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "^(Bash|apply_patch)$",
                    "hooks": [{"type": "command", "command": "mf hook codex-pretool"}],
                }
            ],
            "SessionStart": [
                {"hooks": [{"type": "command", "command": _SESSION_HOOK_COMMAND}]}
            ],
        },
    }
    return (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _role_install_scope(role: str) -> str:
    from ..identity import ROLE_SCOPES

    return ROLE_SCOPES.get(role, "subproject")


def install_yaml_document(
    *,
    version: str,
    role: str,
    host: str,
    project_kind: str,
    project_id: str,
    rule_version: str,
    rule_source_digest: str,
    artifact_digest: str = "",
    install_scope: str | None = None,
) -> bytes:
    scope = install_scope or _role_install_scope(role)
    lines = [
        f"version: {version}",
        f"project_id: {project_id}",
        f"project_kind: {project_kind}",
        f"project_type: {project_kind}",
        f"role: {role}",
        f"host: {host}",
        f"install_scope: {scope}",
        f"schema: {INSTALL_YAML_SCHEMA}",
        f"rule_version: {rule_version}",
        f"rule_source_digest: {rule_source_digest}",
    ]
    if artifact_digest:
        lines.append(f"artifact_digest: {artifact_digest}")
    lines.append("")
    return "\n".join(lines).encode("utf-8")


def anchor_document(
    *,
    version: str,
    role: str,
    host: str,
    project_id: str,
    rule_version: str,
    rule_source_digest: str,
    artifact_digest: str = "",
) -> bytes:
    payload: dict[str, Any] = {
        "role": role,
        "host": host,
        "project_id": project_id,
        "version": version,
        "rule_version": rule_version,
        "rule_source_digest": rule_source_digest,
    }
    if artifact_digest:
        payload["artifact_digest"] = artifact_digest
    return (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _managed_body(render_result: RenderResult) -> str:
    summary = render_result.source_summary
    body_digest = str(summary.get("body_digest", ""))
    rule_ids = ",".join(ROLE_RULE_IDS[render_result.role])
    lines = [
        f"<!-- rule-version: {render_result.rule_version} -->",
        f"<!-- managed-boundary: {MANAGED_BOUNDARY_TEXT} -->",
        f"<!-- permissions: {PERMISSIONS_TEXT} -->",
        (
            f"<!-- rule-manifest: source=SPEC-R5-HOST; version={render_result.rule_version}; "
            f"ids={rule_ids}; body_digest={body_digest} -->"
        ),
        f"<!-- skill-triggers: {_format_triggers(render_result.role)} -->",
        f"> Meta Flow · {render_result.role}",
        render_result.file_content.rstrip("\n"),
    ]
    return "\n".join(lines)


def _sectioned_entry_document(title: str, render_result: RenderResult) -> bytes:
    text = (
        f"# {title}\n\n"
        f"{MANAGED_BODY_START}\n"
        f"{_managed_body(render_result)}\n"
        f"{MANAGED_BODY_END}\n"
        f"{USER_SECTION}"
    )
    return text.encode("utf-8")


def _artifact_deny(
    denial: Denial,
    *,
    role: str,
    host: str,
    project_kind: str,
    rule_version: str = "",
    project_id: str = "",
) -> InstallArtifact:
    return InstallArtifact(
        ok=False,
        status="deny",
        rule_version=rule_version,
        role=role,
        host=host,
        project_kind=project_kind,
        project_id=project_id,
        deny=denial,
        next_owner=denial.next_owner,
    )


def _normalize_artifact_host(host: Any) -> str | None:
    text = str(host).strip().lower().replace("_", "-")
    if text == "both":
        return "both"
    return normalize_host(text)


def install_candidate_digest(
    version: str, role: str, host: str, kind: str, project_id: str,
    source_digest: str, files: list[InstallFile],
) -> str:
    """Hash managed files before adding the two anchors that store this digest."""
    return "sha256:" + canonical_digest(
        {
            "schema": INSTALL_ARTIFACT_SCHEMA,
            "version": version,
            "role": role,
            "host": host,
            "project_kind": kind,
            "project_id": project_id,
            "source_digest": source_digest,
            "files": [
                item.identity()
                for item in sorted(files, key=lambda entry: entry.path)
            ],
        }
    )


def render_install_artifact(
    rule_version: str,
    role: str,
    host: str,
    project_kind: str,
    project_id: str,
    *,
    local_restrictions: Any = None,
    project_label: str | None = None,
    candidate_digest: str | None = None,
) -> InstallArtifact:
    """Build the authoritative managed install files for one role/host.

    ``host`` may be ``claude-code``, ``codex`` or ``both``.  Every instruction
    file embeds the same canonical rule body produced by ``render``; hosts
    differ only in the first entry paragraph, configuration selection and
    hooks.
    """

    normalized_role = normalize_role(role)
    if not normalized_role or role in (None, ""):
        denial = _deny(
            "MISSING_ROLE" if role in (None, "") else "UNKNOWN_ROLE",
            f"角色缺失或未知（role={role!r}）；不得省略角色或宿主。",
            role=str(role or ""),
            host=str(host or ""),
            context={"rule": "role"},
            recovery="传入 manager/designer/worker/maintainer 之一后重新生成安装产物。",
        )
        return _artifact_deny(denial, role=str(role or ""), host=str(host or ""), project_kind="")

    normalized_host = _normalize_artifact_host(host)
    if normalized_host is None:
        denial = _deny(
            "MISSING_HOST" if host in (None, "") else "UNKNOWN_HOST",
            f"宿主缺失或未知（host={host!r}）；不得省略角色或宿主。",
            role=normalized_role,
            host=str(host or ""),
            context={"rule": "host"},
            recovery="传入 claude-code/codex/both 之一后重新生成安装产物。",
        )
        return _artifact_deny(
            denial,
            role=normalized_role,
            host=str(host or ""),
            project_kind=str(project_kind or ""),
        )

    normalized_kind = normalize_project_kind(project_kind)
    if normalized_kind is None:
        denial = _deny(
            "UNKNOWN_PROJECT_KIND",
            f"项目类型未知（projectKind={project_kind!r}）；仅接受 meta-flow 或 production。",
            role=normalized_role,
            host=normalized_host,
            project_kind=str(project_kind or ""),
            context={"rule": "projectKind"},
            recovery="传入项目类型 meta-flow|production；未知类型不得推断规则。",
        )
        return _artifact_deny(
            denial,
            role=normalized_role,
            host=normalized_host,
            project_kind=str(project_kind or ""),
        )

    normalized_project_id = str(project_id or "").strip()
    if not normalized_project_id or any(ch in normalized_project_id for ch in "\r\n"):
        denial = _deny(
            "PROJECT_ID_MISSING",
            "缺少项目 ID 或格式未知；安装产物必须绑定明确项目。",
            role=normalized_role,
            host=normalized_host,
            project_kind=normalized_kind,
            context={"project_id": project_id},
            recovery="传入 non-empty 的项目 ID 后重新生成。",
        )
        return _artifact_deny(
            denial,
            role=normalized_role,
            host=normalized_host,
            project_kind=normalized_kind,
        )

    version = str(rule_version or "").strip()
    target_hosts: tuple[str, ...] = HOST_IDS if normalized_host == "both" else (normalized_host,)
    files: list[InstallFile] = []
    entry_files: dict[str, str] = {}
    renders: list[RenderResult] = []

    for current_host in target_hosts:
        result = render(
            version,
            normalized_role,
            current_host,
            normalized_kind,
            local_restrictions,
            project_label=project_label,
        )
        if not result.ok:
            denial = result.deny or _deny(
                "RENDER_DENIED",
                f"HostAdapter Render 拒绝（{current_host}/{normalized_role}）。",
                role=normalized_role,
                host=current_host,
                project_kind=normalized_kind,
            )
            return _artifact_deny(
                denial,
                role=normalized_role,
                host=normalized_host,
                project_kind=normalized_kind,
                rule_version=version,
                project_id=normalized_project_id,
            )
        renders.append(result)
        for trigger, name in role_triggers(normalized_role).items():
            files.append(
                InstallFile(
                    skill_path(current_host, name),
                    "skill",
                    "managed",
                    role_document(normalized_role, trigger, name, version),
                    host=current_host,
                    rule_version=version,
                )
            )
        if current_host == "claude-code":
            entry_path = f".claude/agents/{normalized_role}.md"
            entry_files["claude-code"] = entry_path
            files.append(
                InstallFile(
                    "CLAUDE.md",
                    "entry_doc",
                    "managed",
                    _sectioned_entry_document(
                        f"Meta Flow 项目入口（{normalized_role}）", result
                    ),
                    host="claude-code",
                    rule_version=version,
                )
            )
            files.append(
                InstallFile(
                    entry_path,
                    "role_rule",
                    "managed",
                    (
                        f"---\nname: {normalized_role}\n"
                        f"description: Meta Flow {normalized_role} 角色入口\n---\n\n"
                    ).encode() + _sectioned_entry_document(
                        f"Meta Flow 角色入口（{normalized_role}）", result
                    ),
                    host="claude-code",
                    rule_version=version,
                )
            )
            files.append(
                InstallFile(
                    ".claude/settings.json",
                    "settings",
                    "managed",
                    settings_document(normalized_role, version),
                    host="claude-code",
                    rule_version=version,
                )
            )
        else:
            entry_files["codex"] = "AGENTS.md"
            files.append(
                InstallFile(
                    "AGENTS.md",
                    "entry_doc",
                    "managed",
                    _sectioned_entry_document(
                        f"Meta Flow Codex 入口（{normalized_role}）", result
                    ),
                    host="codex",
                    rule_version=version,
                )
            )
            files.append(
                InstallFile(
                    ".codex/hooks.json",
                    "hooks",
                    "managed",
                    codex_hooks_document(version),
                    host="codex",
                    rule_version=version,
                )
            )

    # The old receipts include the shared Claude paths and the original host
    # tag (even "codex" or "both"). Keep those identities for reconstruction.
    legacy_layout = version in {"1.3.7", "1.3.8", "1.5.0", "1.5.1"}
    skill_hosts = (normalized_host,) if legacy_layout else target_hosts
    for name, description, policy, kind in INSTALL_SKILLS:
        if not legacy_layout and kind != "reviewer":
            continue
        content = skill_document(name, description, version)
        for tool in skill_hosts:
            path = f".claude/skills/{name}/SKILL.md" if legacy_layout else skill_path(tool, name)
            files.append(
                InstallFile(
                    path,
                    kind,
                    policy,
                    content,
                    host=tool,
                    rule_version=version,
                )
            )

    source_digest = canonical_body_digest(normalized_role)
    if candidate_digest is None:
        candidate_digest = install_candidate_digest(
            version, normalized_role, normalized_host, normalized_kind,
            normalized_project_id, source_digest, files,
        )

    files.append(
        InstallFile(
            ".meta-flow/install.yaml",
            "anchor",
            "managed",
            install_yaml_document(
                version=version,
                role=normalized_role,
                host=normalized_host,
                project_kind=normalized_kind,
                project_id=normalized_project_id,
                rule_version=version,
                rule_source_digest=source_digest,
                artifact_digest=candidate_digest,
            ),
            host=normalized_host,
            rule_version=version,
        )
    )
    files.append(
        InstallFile(
            f".meta-flow/anchors/{normalized_role}.json",
            "anchor",
            "managed",
            anchor_document(
                version=version,
                role=normalized_role,
                host=normalized_host,
                project_id=normalized_project_id,
                rule_version=version,
                rule_source_digest=source_digest,
                artifact_digest=candidate_digest,
            ),
            host=normalized_host,
            rule_version=version,
        )
    )

    primary = renders[0]
    rule_manifest = tuple(
        RuleManifestEntry(
            rule_id=rule_id,
            text=ROLE_RULES[normalized_role][rule_id],
            version=version,
            source="SPEC-R5-HOST",
            digest=text_digest(ROLE_RULES[normalized_role][rule_id]),
        )
        for rule_id in ROLE_RULE_IDS[normalized_role]
    )
    sorted_files = tuple(sorted(files, key=lambda item: item.path))
    artifact_digest = "sha256:" + canonical_digest(
        {
            "schema": INSTALL_ARTIFACT_SCHEMA,
            "version": version,
            "role": normalized_role,
            "host": normalized_host,
            "project_kind": normalized_kind,
            "project_id": normalized_project_id,
            "source_digest": source_digest,
            "candidate_digest": candidate_digest,
            "files": [item.identity() for item in sorted_files],
        }
    )
    return InstallArtifact(
        ok=True,
        status="ok",
        rule_version=version,
        role=normalized_role,
        host=normalized_host,
        project_kind=normalized_kind,
        project_id=normalized_project_id,
        entry_files=entry_files,
        version_header=f"<!-- rule-version: {version} -->",
        rule_ids=ROLE_RULE_IDS[normalized_role],
        rule_manifest=rule_manifest,
        permissions=(),
        managed_boundary=dict(primary.managed_region),
        skill_triggers=tuple(dict(item) for item in primary.skill_triggers),
        source_digest=source_digest,
        candidate_digest=candidate_digest,
        artifact_digest=artifact_digest,
        files=sorted_files,
    )


# ---------------------------------------------------------------------------
# Validation interface reusable by the actual install entry
# ---------------------------------------------------------------------------


def safe_relative_parts(rel: Any) -> tuple[tuple[str, ...] | None, str | None]:
    """Lexically normalize a root-relative POSIX path, rejecting escapes.

    Only plain relative components are accepted: no absolute paths, NUL or
    backslashes, empty components, ``.`` or ``..``.  Callers must still walk
    each component with ``lstat`` to reject symlinks.
    """

    if not isinstance(rel, str) or not rel:
        return None, "路径为空"
    if "\x00" in rel or "\\" in rel or rel.startswith("/"):
        return None, f"路径 {rel!r} 为绝对路径或含非法字符"
    parts = tuple(rel.split("/"))
    if any(part in ("", ".", "..") for part in parts):
        return None, f"路径 {rel!r} 含空组件、'.' 或 '..'"
    return parts, None


def lstat_no_symlinks(
    root: Path,
    parts: tuple[str, ...],
) -> tuple[Path, os.stat_result | None, str | None, str | None]:
    """Walk ``root/parts`` with lstat, never following a symlink component.

    Returns ``(path, stat, symlink_component, error_code)``.  FileNotFound is
    reported as existing=False (stat is None, no error).  A symlink component
    returns ``ENTRY_SYMLINK`` and the offending relative component; non-normal
    parents return ``ENTRY_PARENT_NOT_DIR``.
    """

    current = root
    st: os.stat_result | None = None
    for index, part in enumerate(parts):
        current = current / part
        try:
            st = current.lstat()
        except FileNotFoundError:
            return current, None, None, None
        except OSError:
            return current, None, None, "ENTRY_UNREADABLE"
        if stat.S_ISLNK(st.st_mode):
            return current, st, "/".join(parts[: index + 1]), "ENTRY_SYMLINK"
        if index < len(parts) - 1 and not stat.S_ISDIR(st.st_mode):
            return current, st, None, "ENTRY_PARENT_NOT_DIR"
    return current, st, None, None


def _read_artifact_file(
    root: Path, rel: str
) -> tuple[bytes | None, int | None, dict[str, Any] | None]:
    if root.is_symlink():
        return None, None, {
            "code": "ROOT_SYMLINK",
            "path": str(root),
            "message": f"安装根 {root} 是符号链接，拒绝作为受管产物根目录。",
        }
    parts, path_error = safe_relative_parts(rel)
    if parts is None:
        return None, None, {
            "code": "ENTRY_PATH_UNSAFE",
            "path": str(rel),
            "message": f"安装产物路径不安全：{path_error}",
        }
    path, st, link_component, error = lstat_no_symlinks(root, parts)
    if error == "ENTRY_SYMLINK":
        return None, None, {
            "code": "ENTRY_SYMLINK",
            "path": rel,
            "message": (
                f"安装文件 {rel} 的路径组件 {link_component} 是符号链接，"
                "禁止作为受管产物。"
            ),
            "component": link_component,
        }
    if error is not None:
        return None, None, {
            "code": error,
            "path": rel,
            "message": f"安装文件 {rel} 路径不可读或父组件不是目录（{error}）。",
        }
    if st is None or not stat.S_ISREG(st.st_mode):
        return None, None, None
    try:
        data = path.read_bytes()
        mode = stat.S_IMODE(st.st_mode)
        return data, mode, None
    except OSError as exc:
        return None, None, {
            "code": "ENTRY_UNREADABLE",
            "path": rel,
            "message": f"安装文件 {rel} 读取失败：{exc}",
        }


def validate_install_artifacts(
    artifact: InstallArtifact,
    files: Mapping[str, bytes | str] | str | Path,
    *,
    modes: Mapping[str, int] | None = None,
) -> InstallValidation:
    """Validate that written bytes equal the generated artifact and stay bound.

    Missing files, digest drift, missing/mismatched rules, truncation, wrong
    role/host selection, version mismatch and permission widening all fail
    closed with located findings.
    """

    findings: list[dict[str, Any]] = []
    missing: list[str] = []
    drifted: list[str] = []
    checked: list[str] = []
    if not artifact.ok:
        denial = artifact.deny
        findings.append(
            {
                "code": denial.reason if denial is not None else "ARTIFACT_DENIED",
                "path": "",
                "message": denial.message if denial is not None else "安装产物生成被拒绝",
            }
        )
        return InstallValidation(
            ok=False,
            status="invalid",
            findings=tuple(findings),
        )

    root: Path | None = None
    content_map: dict[str, bytes] = {}
    mode_map: dict[str, int] = dict(modes or {})
    if isinstance(files, Mapping):
        for path, value in files.items():
            data = value.encode("utf-8") if isinstance(value, str) else bytes(value)
            content_map[str(path)] = data
    else:
        root = Path(files)
        if not root.is_dir():
            findings.append(
                {"code": "ROOT_MISSING", "path": str(root), "message": f"安装根不存在：{root}"}
            )

    rules_complete = True
    for item in artifact.files:
        checked.append(item.path)
        if root is not None:
            data, mode, error = _read_artifact_file(root, item.path)
            if error is not None:
                findings.append(error)
            if data is None:
                missing.append(item.path)
                continue
            content_map[item.path] = data
            if mode is not None and item.path not in mode_map:
                mode_map[item.path] = mode
        else:
            if item.path not in content_map:
                missing.append(item.path)
                continue
            data = content_map[item.path]
        if _sha256_bytes(data) != item.digest:
            drifted.append(item.path)
            findings.append(
                {
                    "code": "DIGEST_DRIFT",
                    "path": item.path,
                    "message": f"落盘内容摘要与安装产物不一致：{item.path}",
                }
            )
        expected_mode = mode_map.get(item.path)
        if expected_mode is not None and expected_mode != item.mode:
            findings.append(
                {
                    "code": "PERMISSION_DRIFT",
                    "path": item.path,
                    "message": (
                        f"文件权限与产物不一致：{item.path} expected={oct(item.mode)} "
                        f"actual={oct(expected_mode)}"
                    ),
                }
            )
        if data is None:
            continue
        text = data.decode("utf-8", errors="replace")
        if item.kind in {"entry_doc", "role_rule"}:
            if item.kind == "role_rule" and not valid_agent_header(text, artifact.role):
                findings.append({
                    "code": "AGENT_HEADER_INVALID", "path": item.path,
                    "message": "Claude Agent 文件头缺失、角色不匹配或描述为空。",
                })
            inner, marker, terminated = managed_entry_text(text)
            if marker is None:
                findings.append(
                    {
                        "code": "ENTRY_MARKER_MISSING",
                        "path": item.path,
                        "message": f"入口 {item.path} 缺少受管规则标记。",
                    }
                )
                rules_complete = False
            else:
                if marker.get("role") != artifact.role:
                    findings.append(
                        {
                            "code": "ENTRY_ROLE_MISMATCH",
                            "path": item.path,
                            "message": (
                                f"入口 {item.path} 标记角色 {marker.get('role')!r} 与产物角色 "
                                f"{artifact.role!r} 不一致。"
                            ),
                        }
                    )
                if item.host in HOST_IDS and marker.get("host") != item.host:
                    findings.append(
                        {
                            "code": "ENTRY_HOST_MISMATCH",
                            "path": item.path,
                            "message": (
                                f"入口 {item.path} 标记宿主 {marker.get('host')!r} 与产物宿主 "
                                f"{item.host!r} 不一致。"
                            ),
                        }
                    )
                if marker.get("version") != artifact.rule_version:
                    findings.append(
                        {
                            "code": "ENTRY_VERSION_MISMATCH",
                            "path": item.path,
                            "message": (
                                f"入口 {item.path} 版本头 {marker.get('version')!r} 与 "
                                f"{artifact.rule_version!r} 不一致。"
                            ),
                        }
                    )
                if not terminated:
                    findings.append(
                        {
                            "code": "ENTRY_TRUNCATED",
                            "path": item.path,
                            "message": f"入口 {item.path} 缺少规则结束标记（截断）。",
                        }
                    )
                    rules_complete = False
            for field_name in ("managed-boundary:", "permissions:", "rule-manifest:", "skill-triggers:"):
                if field_name not in text:
                    findings.append(
                        {
                            "code": "ENTRY_METADATA_MISSING",
                            "path": item.path,
                            "message": f"入口 {item.path} 缺少 {field_name} 元数据。",
                        }
                    )
            if extract_version_header(text) != artifact.rule_version:
                findings.append(
                    {
                        "code": "VERSION_HEADER_MISSING",
                        "path": item.path,
                        "message": f"入口 {item.path} 版本头缺失或不一致。",
                    }
                )
            parsed_rules = parse_rule_paragraphs(text, artifact.role)
            missing_rule_ids = [
                rule_id for rule_id in artifact.rule_ids if rule_id not in parsed_rules
            ]
            if missing_rule_ids:
                rules_complete = False
                findings.append(
                    {
                        "code": "RULE_MISSING",
                        "path": item.path,
                        "message": f"入口 {item.path} 缺少规范规则：{missing_rule_ids}",
                        "missing_rule_ids": missing_rule_ids,
                    }
                )
            expected_head = (
                f"在{ROLE_LOCATIONS[artifact.role]}以 {ROLE_TITLES[artifact.role]} 服务"
            )
            if expected_head not in text:
                findings.append(
                    {
                        "code": "ENTRY_HEAD_MISMATCH",
                        "path": item.path,
                        "message": f"入口 {item.path} 首段缺少角色/目录语义：{expected_head}",
                    }
                )
            if inner is None or not inner.strip():
                findings.append(
                    {
                        "code": "ENTRY_EMPTY",
                        "path": item.path,
                        "message": f"入口 {item.path} 受管正文为空。",
                    }
                )
            other_host_tokens = (
                (".codex", "AGENTS.md") if item.host == "claude-code" else (".claude", "CLAUDE.md")
            )
            if item.host in HOST_IDS and any(token in text for token in other_host_tokens):
                findings.append(
                    {
                        "code": "CROSS_HOST_REFERENCE",
                        "path": item.path,
                        "message": f"入口 {item.path} 引用了另一宿主文件。",
                    }
                )
            if text_has_widening(text):
                findings.append(
                    {
                        "code": "ENTRY_WIDENS_SCOPE",
                        "path": item.path,
                        "message": f"入口 {item.path} 含放宽权限或范围的指令。",
                    }
                )
        elif item.kind == "settings":
            payload = parse_json_document(text)
            if payload is None:
                findings.append(
                    {"code": "SETTINGS_UNREADABLE", "path": item.path, "message": "settings 非合法 JSON。"}
                )
            else:
                selected = default_agent_from_settings(payload)
                if selected != artifact.role:
                    findings.append(
                        {
                            "code": "SETTINGS_ROLE_MISMATCH",
                            "path": item.path,
                            "message": (
                                f"settings 选择 {selected!r} 与角色 {artifact.role!r} 不一致。"
                            ),
                        }
                    )
                if settings_session_hook(payload) is None:
                    findings.append(
                        {
                            "code": "SESSION_HOOK_MISSING",
                            "path": item.path,
                            "message": "settings 缺少 SessionStart -> mf hook session-start。",
                        }
                    )
                if isinstance(payload, Mapping) and (
                    payload.get("permissions") or payload.get("grants")
                ):
                    findings.append(
                        {
                            "code": "PERMISSION_WIDENING",
                            "path": item.path,
                            "message": "settings 含权限授予/放宽字段。",
                        }
                    )
                version_value = payload.get("version") if isinstance(payload, Mapping) else None
                if version_value not in (None, "") and str(version_value) != artifact.rule_version:
                    findings.append(
                        {
                            "code": "VERSION_MISMATCH",
                            "path": item.path,
                            "message": (
                                f"settings version={version_value!r} 与 {artifact.rule_version!r} 不一致。"
                            ),
                        }
                    )
        elif item.kind == "hooks":
            payload = parse_json_document(text)
            if payload is None:
                findings.append(
                    {"code": "HOOKS_UNREADABLE", "path": item.path, "message": "hooks 非合法 JSON。"}
                )
            else:
                if settings_session_hook(payload) is None:
                    findings.append(
                        {
                            "code": "SESSION_HOOK_MISSING",
                            "path": item.path,
                            "message": "hooks 缺少 SessionStart -> mf hook session-start。",
                        }
                    )
                if isinstance(payload, Mapping) and (
                    payload.get("permissions") or payload.get("grants")
                ):
                    findings.append(
                        {
                            "code": "PERMISSION_WIDENING",
                            "path": item.path,
                            "message": "hooks 含权限授予/放宽字段。",
                        }
                    )
                if error := invalid_codex_hooks_fields(payload):
                    findings.append(
                        {"code": "HOOKS_UNREADABLE", "path": item.path, "message": error}
                    )
        elif item.kind == "anchor" and item.path.endswith("install.yaml"):
            fields = parse_flat_yaml(text)
            expected_fields = {
                "version": artifact.rule_version,
                "rule_version": artifact.rule_version,
                "role": artifact.role,
                "host": artifact.host,
                "project_id": artifact.project_id,
                "project_kind": artifact.project_kind,
                "install_scope": _role_install_scope(artifact.role),
                "schema": str(INSTALL_YAML_SCHEMA),
            }
            for key, expected in expected_fields.items():
                if fields.get(key) != expected:
                    findings.append(
                        {
                            "code": "METADATA_MISMATCH",
                            "path": item.path,
                            "message": (
                                f"install.yaml {key}={fields.get(key)!r} 与期望 {expected!r} 不一致。"
                            ),
                        }
                    )
        elif item.kind == "anchor" and item.path.endswith(".json"):
            payload = parse_json_document(text)
            if not isinstance(payload, Mapping):
                findings.append(
                    {"code": "ANCHOR_UNREADABLE", "path": item.path, "message": "anchor JSON 无法解析。"}
                )
            else:
                expected_anchor = {
                    "role": artifact.role,
                    "host": artifact.host,
                    "project_id": artifact.project_id,
                    "version": artifact.rule_version,
                    "rule_version": artifact.rule_version,
                }
                for key, expected in expected_anchor.items():
                    if payload.get(key) != expected:
                        findings.append(
                            {
                                "code": "ANCHOR_MISMATCH",
                                "path": item.path,
                                "message": (
                                    f"anchor {key}={payload.get(key)!r} 与期望 {expected!r} 不一致。"
                                ),
                            }
                        )
        elif item.kind in {"skill", "reviewer"}:
            version_value = extract_skill_version(text)
            if version_value != artifact.rule_version:
                findings.append(
                    {
                        "code": "SKILL_VERSION_MISMATCH",
                        "path": item.path,
                        "message": (
                            f"技能版本 {version_value!r} 与产物版本 {artifact.rule_version!r} 不一致。"
                        ),
                    }
                )

    ok = not findings and not missing and not drifted
    return InstallValidation(
        ok=ok,
        status="ok" if ok else "invalid",
        artifact_digest=artifact.artifact_digest,
        rule_ids=artifact.rule_ids,
        rules_complete=rules_complete and not missing and not drifted,
        version_header=artifact.version_header,
        permissions=artifact.permissions,
        managed_boundary=dict(artifact.managed_boundary),
        skill_triggers=tuple(dict(item) for item in artifact.skill_triggers),
        checked_files=tuple(checked),
        missing=tuple(missing),
        drifted=tuple(drifted),
        findings=tuple(findings),
    )


# Public alias used by install generators that only need a manifest view.
def build_install_artifacts(
    rule_version: str,
    role: str,
    host: str,
    project_kind: str,
    project_id: str,
    **kwargs: Any,
) -> InstallArtifact:
    return render_install_artifact(rule_version, role, host, project_kind, project_id, **kwargs)


__all__ = [
    "DEFAULT_FILE_MODE",
    "INSTALL_ARTIFACT_SCHEMA",
    "INSTALL_SKILLS",
    "INSTALL_YAML_SCHEMA",
    "InstallArtifact",
    "InstallFile",
    "InstallValidation",
    "MANAGED_BOUNDARY_TEXT",
    "PERMISSIONS_TEXT",
    "RuleManifestEntry",
    "anchor_document",
    "build_install_artifacts",
    "codex_hooks_document",
    "default_agent_from_settings",
    "extract_managed_entry",
    "extract_render_marker",
    "extract_role_header",
    "extract_skill_references",
    "extract_skill_version",
    "extract_version_header",
    "install_yaml_document",
    "managed_entry_text",
    "parse_flat_yaml",
    "parse_json_document",
    "parse_rule_paragraphs",
    "render_install_artifact",
    "settings_document",
    "settings_session_hook",
    "skill_document",
    "validate_install_artifacts",
]

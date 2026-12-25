"""Bind: resolve the host's effective ancestor entries and real loaded proof."""

from __future__ import annotations

import fnmatch
import posixpath
from collections.abc import Mapping, Sequence
from typing import Any

from .common import (
    current_rule_version,
    normalize_host,
    normalize_project_kind,
    normalize_role,
    version_state,
)
from .models import BindResult, Denial
from .render import _text_has_widening, validate_local_restrictions
from .rules import (
    CURRENT_RULE_VERSION,
    PRODUCTION_MAINTAINER_FORBIDDEN_SKILLS,
    ROLE_RULE_IDS,
    ROLE_RULES,
    canonical_body_digest,
    canonical_rule_digests,
)

_DOCS = "specs/SPEC-R5-HOST.md §接口与数据契约 Bind; standards/SECURITY.md §5"

_INSTRUCTION_KINDS = frozenset(
    {"role-file", "claude-md", "agents-md", "agents-override", "agents-override-md"}
)
_ALLOWED_KINDS = _INSTRUCTION_KINDS | frozenset(
    {"settings", "hooks", "config", "claude-settings", "codex-hooks"}
)
_KIND_ALIASES = {
    "claude-settings": "settings",
    "codex-hooks": "hooks",
    "agents-override-md": "agents-override",
}
_SKILL_SOURCES = {"managed": "managed", "release": "managed", "builtin": "managed", "project": "project", "user": "user"}
_SKILL_ORDER = ("managed", "project", "user")


def _bind_deny(
    reason: str,
    message: str,
    *,
    role: str = "",
    host: str = "",
    project_id: str = "",
    project_kind: str = "",
    path: str = "",
    rule: str = "",
    recovery: str = "",
    next_owner: str = "manager",
    context: Mapping[str, Any] | None = None,
    suggested_channel: str = "mf task show <id> --packet；核对绑定目录与宿主入口后在新会话重跑 Bind",
) -> BindResult:
    ctx = {
        "role": role,
        "host": host,
        "project": project_id,
        "project_kind": project_kind,
        "path": path,
        "rule": rule,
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
            suggested_channel=suggested_channel,
            docs=_DOCS,
            context=ctx,
            retryable=False,
            recovery=recovery or "恢复绑定目录、入口和 session-start 锚点；移除冲突或放宽条目后重新绑定。",
            next_owner=next_owner,
        ),
        next_owner=next_owner,
    )


def _clean_path(value: Any) -> str:
    text = str(value).replace("\\", "/").strip()
    if not text:
        return "."
    if posixpath.isabs(text):
        return posixpath.normpath(text)
    return posixpath.normpath(text)


def _abs_path(root_abs: str, value: Any) -> str:
    text = str(value).replace("\\", "/").strip()
    if not text:
        return root_abs
    if posixpath.isabs(text):
        return posixpath.normpath(text)
    return posixpath.normpath(posixpath.join(root_abs, text))


def _rel_to_root(root_abs: str, path_abs: str) -> str | None:
    rel = posixpath.relpath(path_abs, root_abs)
    if rel == ".":
        return "."
    if rel == ".." or rel.startswith("../"):
        return None
    return rel


def _is_within(path_abs: str, base_abs: str) -> bool:
    if path_abs == base_abs:
        return True
    if base_abs in {"", "."}:
        return not (path_abs == ".." or path_abs.startswith("../"))
    base = base_abs.rstrip("/")
    if base == "":
        return True
    return path_abs.startswith(base + "/")


def _dir_depth(path_abs: str, root_abs: str) -> int:
    rel = _rel_to_root(root_abs, path_abs)
    if rel in (None, "."):
        return 0
    return len([part for part in rel.split("/") if part])


def _chain_dirs(root_abs: str, cwd_abs: str) -> list[str]:
    chain: list[str] = []
    current = cwd_abs
    while True:
        chain.append(current)
        if current == root_abs:
            break
        parent = posixpath.dirname(current)
        if parent == current:
            break
        current = parent
    chain.reverse()
    return chain


def _host_config_under_ancestor(path_abs: str, root_abs: str, cwd_abs: str) -> bool:
    for ancestor in _chain_dirs(root_abs, cwd_abs):
        prefix = ancestor.rstrip("/")
        if path_abs.startswith(f"{prefix}/.claude/") or path_abs.startswith(f"{prefix}/.codex/"):
            return True
    return False


def _clean_pattern(value: Any) -> str:
    text = str(value).strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text or "."


def _pattern_within(pattern: str, container: str) -> bool:
    pattern = _clean_pattern(pattern)
    container = _clean_pattern(container)
    if container in {"*", "**"}:
        return True
    if pattern == container:
        return True
    if container.endswith("/**"):
        base = container[:-3]
        if base in {"", "."}:
            return True
        return pattern == base or pattern.startswith(base + "/")
    if "*" in container or "?" in container or "[" in container:
        if fnmatch.fnmatch(pattern, container):
            return True
        pattern_parts = pattern.split("/")
        container_parts = container.split("/")
        if len(container_parts) <= len(pattern_parts):
            prefix = "/".join(pattern_parts[: len(container_parts)])
            if fnmatch.fnmatch(prefix, container):
                return True
    if "*" in pattern and container.endswith("/**"):
        return _pattern_within(pattern.split("*")[0].rstrip("/") + "/x", container)
    return False


def _normalize_entry(
    raw: Any,
    *,
    root_abs: str,
    index: int,
) -> tuple[dict[str, Any] | None, tuple[str, str, str] | None]:
    """Return (entry, (reason, message, recovery)) for malformed input."""

    if not isinstance(raw, Mapping):
        return None, (
            "UNKNOWN_FORM",
            f"加载条目 #{index} 形态未知；必须是显式映射（含 path/host/kind/load）。",
            "按 Bind 输入契约提供实际加载条目，未知形态 fail-closed。",
        )
    entry = dict(raw)
    raw_host = entry.get("host")
    host = normalize_host(raw_host)
    if host is None:
        return None, (
            "UNKNOWN_FORM",
            f"加载条目 #{index} 缺少或未知 host={raw_host!r}。",
            "为每条实际加载证据标注 claude-code 或 codex。",
        )
    raw_path = entry.get("path")
    if not raw_path:
        return None, (
            "UNKNOWN_FORM",
            f"加载条目 #{index} 缺少 path。",
            "标注实际加载入口路径。",
        )
    path_abs = _abs_path(root_abs, raw_path)
    rel = _rel_to_root(root_abs, path_abs)
    if rel is None:
        return None, (
            "OUT_OF_ROOT_ENTRY",
            f"加载条目 #{index} 路径 {raw_path!r} 不在绑定根 {root_abs!r} 内。",
            "只绑定项目根内入口；跨根/全局副本须另行核实，不在本项目绑定中直接采用。",
        )
    kind = str(entry.get("kind", "")).strip().lower()
    kind = _KIND_ALIASES.get(kind, kind)
    if kind not in _ALLOWED_KINDS:
        return None, (
            "UNKNOWN_FORM",
            f"加载条目 #{index}（{rel}）kind={entry.get('kind')!r} 未知。",
            "使用受支持入口类型：settings/claude-md/role-file/agents-md/agents-override/hooks。",
        )
    load = str(entry.get("load", "")).strip().lower()
    if load not in {"actual", "declared"}:
        return None, (
            "UNKNOWN_FORM",
            f"加载条目 #{index}（{rel}）load={entry.get('load')!r} 未声明 actual/declared。",
            "明确区分实际读入（actual）与静态声明（declared）；未知形态拒绝。",
        )
    normalized = dict(entry)
    normalized["host"] = host
    normalized["path"] = rel
    normalized["path_abs"] = path_abs
    normalized["dir_abs"] = posixpath.dirname(path_abs)
    normalized["kind"] = kind
    normalized["load"] = load
    normalized_rule_version = entry.get("rule_version")
    if isinstance(normalized_rule_version, str):
        normalized["rule_version"] = normalized_rule_version.strip()
    return normalized, None


def _find_session_hook(entries: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    for entry in entries:
        for key in ("session_start", "session_start_hook", "hook", "hooks"):
            if key not in entry:
                continue
            value = entry[key]
            if "mf hook session-start" in str(value):
                return entry
            if isinstance(value, Mapping):
                if "mf hook session-start" in str(value):
                    return entry
            if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
                if any("mf hook session-start" in str(item) for item in value):
                    return entry
    return None


def _permission_widening(entry: Mapping[str, Any]) -> list[str]:
    widened: list[str] = []
    permissions = entry.get("permissions")
    if permissions:
        if isinstance(permissions, Mapping):
            for key, value in permissions.items():
                if value:
                    widened.append(str(key))
        elif isinstance(permissions, Sequence) and not isinstance(permissions, (str, bytes)):
            widened.extend(str(item) for item in permissions)
        else:
            # Unknown/non-mapping permission shapes (list/bool/string/...)
            # fail closed as a widening attempt instead of being ignored.
            widened.append(f"permissions={permissions}")
    grants = entry.get("grants")
    if grants:
        if isinstance(grants, Mapping):
            widened.extend(str(key) for key, value in grants.items() if value)
        elif isinstance(grants, Sequence) and not isinstance(grants, (str, bytes)):
            widened.extend(str(item) for item in grants)
        else:
            widened.append(str(grants))
    return widened


def _entry_widens(
    entry: Mapping[str, Any],
    *,
    role: str,
    project_kind: str,
    project_allowed: Sequence[str],
) -> tuple[str, str, str] | None:
    # Fail closed: any truthy permission/grant field in an entry is a widening
    # attempt; canonical entries never carry permission grants.
    widened_keys = _permission_widening(entry)
    if widened_keys:
        return (
            f"permission={widened_keys[0]}",
            f"入口 {entry.get('path')} 授予权限或放宽范围：{', '.join(widened_keys)}",
            "移除父级/入口放宽项；绑定只能收紧。",
        )
    extra_paths = entry.get("allowed_paths")
    if extra_paths is not None:
        if not isinstance(extra_paths, Sequence) or isinstance(extra_paths, (str, bytes)):
            return (
                "allowed_paths",
                f"入口 {entry.get('path')} 的 allowed_paths 形态未知。",
                "使用明确的路径模式列表且不得超出项目约束。",
            )
        for pattern in extra_paths:
            if not any(_pattern_within(_clean_pattern(pattern), container) for container in project_allowed):
                return (
                    f"allowed_paths={pattern}",
                    f"入口 {entry.get('path')} 扩大路径范围到 {pattern!r}，超出项目约束。",
                    "删除越界路径；入口绑定只能收紧项目范围。",
                )
    body = entry.get("body") or entry.get("text")
    if isinstance(body, str) and _text_has_widening(body):
        return (
            "body-widening",
            f"入口 {entry.get('path')} 正文含放宽权限或范围的指令。",
            "恢复匹配的角色正文并重新安装入口；不得以声明“子目录优先”掩盖实际遮蔽。",
        )
    return None


def _validate_session(
    session: Any,
    *,
    role: str,
    host: str,
    project_id: str,
    root_abs: str,
    cwd_abs: str,
) -> tuple[dict[str, Any] | None, BindResult | None]:
    if not isinstance(session, Mapping):
        return None, _bind_deny(
            "SESSION_ANCHOR_MISSING",
            "缺少当前会话对象，无法核验 session-start 锚点；暂停相关动作。",
            role=role,
            host=host,
            project_id=project_id,
            rule="session-start",
            recovery="从绑定目录启动独立会话，运行 mf hook session-start 建立锚点后重试。",
        )
    session_id = session.get("id") or session.get("session_id")
    if not session_id:
        return None, _bind_deny(
            "SESSION_ANCHOR_MISSING",
            "会话缺少 session_id，无法核验 session-start 锚点。",
            role=role,
            host=host,
            project_id=project_id,
            rule="session-start",
            recovery="在宿主中创建新会话并获取 session-start 锚点。",
        )
    status = str(session.get("status", "")).strip().lower()
    if session.get("active") is False or status in {"closed", "expired", "retired", "stale"}:
        return None, _bind_deny(
            "OLD_SESSION",
            f"旧会话或已结束会话 {session_id} 不得继续绑定/执行；请启动新会话。",
            role=role,
            host=host,
            project_id=project_id,
            rule="session-start",
            context={"session_id": session_id, "session_status": status or "inactive"},
            recovery="结束旧会话，从绑定目录启动新会话并重新核绑定与执行权。",
        )
    session_host = normalize_host(session.get("host")) if session.get("host") is not None else None
    if session.get("host") is not None and session_host != host:
        return None, _bind_deny(
            "HOST_MISMATCH",
            f"会话宿主 {session.get('host')!r} 与绑定宿主 {host!r} 不一致。",
            role=role,
            host=host,
            project_id=project_id,
            rule="session-start",
            recovery="在目标宿主的新会话中重新绑定。",
        )
    session_role = normalize_role(session.get("role")) if session.get("role") is not None else None
    if session.get("role") is not None and session_role != role:
        return None, _bind_deny(
            "ROLE_MISMATCH",
            f"会话角色 {session.get('role')!r} 与请求角色 {role!r} 不一致；不得在同一会话切换角色。",
            role=role,
            host=host,
            project_id=project_id,
            rule="session-start",
            recovery="结束当前会话，以独立角色会话重新启动并绑定。",
        )
    if session.get("project_id") not in (None, project_id):
        return None, _bind_deny(
            "PROJECT_MISMATCH",
            f"会话项目 {session.get('project_id')!r} 与绑定项目 {project_id!r} 不一致。",
            role=role,
            host=host,
            project_id=project_id,
            rule="session-start",
            recovery="在正确项目目录中以新会话重新绑定；禁止借用其他项目会话。",
        )
    anchor = session.get("anchor")
    if not isinstance(anchor, Mapping):
        return None, _bind_deny(
            "SESSION_ANCHOR_MISSING",
            "缺少 session-start 锚点；缺证不得推断身份有效，暂停相关动作。",
            role=role,
            host=host,
            project_id=project_id,
            rule="session-start",
            context={"session_id": session_id},
            recovery="运行 mf hook session-start 建立锚点后在新会话重试。",
        )
    anchor_source = str(anchor.get("source", "")).strip().lower()
    if anchor_source != "session-start":
        return None, _bind_deny(
            "SESSION_ANCHOR_MISMATCH",
            f"会话锚点来源 {anchor.get('source')!r} 不是 session-start。",
            role=role,
            host=host,
            project_id=project_id,
            rule="session-start",
            context={"session_id": session_id, "anchor_source": anchor_source},
            recovery="重新运行 session-start 钩子建立可信锚点。",
        )
    if anchor.get("active") is False or str(anchor.get("status", "")).lower() in {"expired", "closed"}:
        return None, _bind_deny(
            "OLD_SESSION",
            f"session-start 锚点 {session_id} 已失效，旧会话不得继续执行。",
            role=role,
            host=host,
            project_id=project_id,
            rule="session-start",
            context={"session_id": session_id},
            recovery="以新会话重新生成 session-start 锚点。",
        )
    mismatches: dict[str, Any] = {}
    if anchor.get("session_id") is None:
        mismatches["session_id"] = {"expected": session_id, "actual": None}
    elif anchor.get("session_id") != session_id:
        mismatches["session_id"] = {"expected": session_id, "actual": anchor.get("session_id")}
    if anchor.get("role") is None:
        mismatches["role"] = {"expected": role, "actual": None}
    elif normalize_role(anchor.get("role")) != role:
        mismatches["role"] = {"expected": role, "actual": anchor.get("role")}
    if anchor.get("host") is None:
        mismatches["host"] = {"expected": host, "actual": None}
    elif normalize_host(anchor.get("host")) != host:
        mismatches["host"] = {"expected": host, "actual": anchor.get("host")}
    if anchor.get("project_id") is None:
        mismatches["project_id"] = {"expected": project_id, "actual": None}
    elif anchor.get("project_id") != project_id:
        mismatches["project_id"] = {"expected": project_id, "actual": anchor.get("project_id")}
    if anchor.get("root") is not None:
        anchor_root = _clean_path(anchor.get("root"))
        if not (_is_within(root_abs, anchor_root) or _is_within(anchor_root, root_abs)):
            mismatches["root"] = {"expected": root_abs, "actual": anchor.get("root")}
    if anchor.get("cwd") is not None:
        anchor_cwd = _abs_path(root_abs, anchor.get("cwd"))
        if anchor_cwd != cwd_abs:
            mismatches["cwd"] = {"expected": cwd_abs, "actual": anchor.get("cwd")}
    if mismatches:
        return None, _bind_deny(
            "SESSION_ANCHOR_MISMATCH",
            f"session-start 锚点与当前会话/项目/角色/目录不一致：{sorted(mismatches)}。",
            role=role,
            host=host,
            project_id=project_id,
            rule="session-start",
            context={"session_id": session_id, "mismatches": mismatches},
            recovery="在对应角色的绑定目录以新会话运行 session-start，再重试 Bind。",
        )
    return {
        "verified": True,
        "source": "session-start",
        "session_id": session_id,
        "role": role,
        "host": host,
        "project_id": project_id,
        "anchor": dict(anchor),
    }, None


def _resolve_skills(
    skills: Any,
    *,
    role: str,
    host: str,
    project_id: str,
    project_kind: str,
) -> tuple[dict[str, Any], BindResult | None]:
    if skills is None:
        return {
            "skill_versions": {},
            "skill_override_order": _SKILL_ORDER,
            "effective_skills": (),
            "custom_protected": (),
        }, None
    if not isinstance(skills, Sequence) or isinstance(skills, (str, bytes)):
        return {}, _bind_deny(
            "UNKNOWN_FORM",
            "skills 必须是技能记录列表；未知形态拒绝。",
            role=role,
            host=host,
            project_id=project_id,
            project_kind=project_kind,
            rule="skills",
        )
    candidates: dict[str, list[dict[str, Any]]] = {}
    for index, raw in enumerate(skills, start=1):
        if not isinstance(raw, Mapping):
            return {}, _bind_deny(
                "UNKNOWN_FORM",
                f"技能记录 #{index} 形态未知。",
                role=role,
                host=host,
                project_id=project_id,
                project_kind=project_kind,
                rule="skills",
            )
        name = str(raw.get("name", "")).strip()
        version = str(raw.get("version", "")).strip()
        if not name or not version:
            return {}, _bind_deny(
                "SKILL_EVIDENCE_INCOMPLETE",
                f"技能记录 #{index} 缺 name 或 version，无法核实实际来源。",
                role=role,
                host=host,
                project_id=project_id,
                project_kind=project_kind,
                rule="skills",
                recovery="补全技能来源、版本与项目归属后重新绑定。",
            )
        skill_project = raw.get("project_id")
        if skill_project not in (None, project_id):
            return {}, _bind_deny(
                "CROSS_PROJECT_SKILL",
                f"技能 {name} 归属项目 {skill_project!r}，与绑定项目 {project_id!r} 不一致。",
                role=role,
                host=host,
                project_id=project_id,
                project_kind=project_kind,
                rule="skills",
                context={"skill": name, "skill_project": skill_project},
                recovery="移除跨项目技能；每个项目只加载本项目匹配版本的技能。",
            )
        if project_kind == "production" and role == "maintainer" and name in PRODUCTION_MAINTAINER_FORBIDDEN_SKILLS:
            return {}, _bind_deny(
                "PRODUCTION_TOOL_SKILL_FORBIDDEN",
                f"生产维护者禁止加载工具维护技能 {name}。",
                role=role,
                host=host,
                project_id=project_id,
                project_kind=project_kind,
                rule="skills",
                context={"skill": name},
                recovery="移除工具维护技能；生产维护者只加载本项目诊断/升级/分发核对技能。",
            )
        if raw.get("grants_permission"):
            return {}, _bind_deny(
                "SKILL_WIDENS_SCOPE",
                f"技能 {name} 声明授予权限；技能、角色名和旧会话不能授予权限。",
                role=role,
                host=host,
                project_id=project_id,
                project_kind=project_kind,
                rule="skills",
                context={"skill": name},
                recovery="移除技能的授权声明；权限只来自角色边界与任务授权。",
            )
        if raw.get("loaded") is True and raw.get("role") not in (None, role):
            return {}, _bind_deny(
                "ROLE_MISMATCH",
                f"技能 {name} 实际加载到不匹配的角色。",
                role=role,
                host=host,
                project_id=project_id,
                project_kind=project_kind,
                rule="skills",
                context={"skill": name},
            )
        if raw.get("loaded") is True and raw.get("host") not in (None, host):
            return {}, _bind_deny(
                "HOST_MISMATCH",
                f"技能 {name} 实际加载到不匹配的宿主。",
                role=role,
                host=host,
                project_id=project_id,
                project_kind=project_kind,
                rule="skills",
                context={"skill": name},
            )
        if raw.get("host") not in (None, host):
            continue
        if raw.get("role") not in (None, role):
            continue
        source_raw = str(raw.get("source", "managed")).strip().lower()
        source = _SKILL_SOURCES.get(source_raw)
        if source is None:
            return {}, _bind_deny(
                "UNKNOWN_FORM",
                f"技能 {name} 来源 {raw.get('source')!r} 未知。",
                role=role,
                host=host,
                project_id=project_id,
                project_kind=project_kind,
                rule="skills",
                context={"skill": name},
            )
        record = {
            "name": name,
            "version": version,
            "source": source,
            "role": raw.get("role"),
            "host": raw.get("host"),
            "digest": raw.get("digest"),
            "project_id": skill_project or project_id,
            "managed": source != "user",
            "user_defined": source == "user",
        }
        candidates.setdefault(name, []).append(record)

    effective: list[dict[str, Any]] = []
    custom_protected: list[str] = []
    versions: dict[str, str] = {}
    for name in sorted(candidates):
        records = candidates[name]
        by_source: dict[str, dict[str, Any]] = {}
        for record in records:
            existing = by_source.get(record["source"])
            if existing is None:
                by_source[record["source"]] = record
                continue
            if existing["version"] != record["version"] or existing.get("digest") != record.get("digest"):
                return {}, _bind_deny(
                    "SKILL_CONFLICT",
                    f"技能 {name} 在同来源 {record['source']} 存在冲突版本/摘要。",
                    role=role,
                    host=host,
                    project_id=project_id,
                    project_kind=project_kind,
                    rule="skills",
                    context={"skill": name, "source": record["source"]},
                    recovery="核实并保留唯一匹配项目与版本的技能副本。",
                )
        winner_source = None
        winner: dict[str, Any] | None = None
        for source in _SKILL_ORDER:
            if source in by_source:
                winner_source = source
                winner = by_source[source]
        if winner is not None:
            effective.append(winner)
            versions[name] = winner["version"]
            if winner_source == "user":
                custom_protected.append(name)
    return {
        "skill_versions": versions,
        "skill_override_order": _SKILL_ORDER,
        "effective_skills": tuple(effective),
        "custom_protected": tuple(custom_protected),
    }, None


def bind(
    root: Any,
    cwd: Any,
    role: Any,
    session: Any,
    project: Any,
    *,
    host: Any = None,
    entries: Any = None,
    skills: Any = None,
    task_scope: Any = None,
    local_restrictions: Any = None,
    expected_rule_version: str | None = None,
) -> BindResult:
    """Bind a host session to a role directory and verify actual ancestor loading."""

    normalized_role = normalize_role(role)
    if not role or normalized_role is None:
        return _bind_deny(
            "MISSING_ROLE" if role in (None, "") else "UNKNOWN_ROLE",
            f"角色缺失或未知（role={role!r}）。",
            role=str(role or ""),
            rule="role",
            recovery="传入 manager/designer/worker/maintainer 之一。",
        )
    if not isinstance(project, Mapping):
        return _bind_deny(
            "PROJECT_MISSING",
            "缺少项目对象，无法核实项目 ID 与绑定目录。",
            role=normalized_role,
            rule="project",
        )
    project_id = str(project.get("id", "")).strip()
    if not project_id:
        return _bind_deny(
            "PROJECT_ID_MISSING",
            "项目缺少 id；未知项目不得绑定。",
            role=normalized_role,
            rule="project",
        )
    project_kind = normalize_project_kind(project.get("kind"))
    if project_kind is None:
        return _bind_deny(
            "UNKNOWN_PROJECT_KIND",
            f"项目类型未知（kind={project.get('kind')!r}）。",
            role=normalized_role,
            project_id=project_id,
            rule="projectkind",
            recovery="标注 meta-flow 或 production 后重新绑定。",
        )

    host_from_session = normalize_host(session.get("host")) if isinstance(session, Mapping) else None
    if host is None:
        normalized_host = host_from_session
    else:
        normalized_host = normalize_host(host)
        if normalized_host is not None and host_from_session is not None and normalized_host != host_from_session:
            return _bind_deny(
                "HOST_MISMATCH",
                f"显式宿主 {normalized_host!r} 与会话宿主 {host_from_session!r} 不一致。",
                role=normalized_role,
                host=normalized_host,
                project_id=project_id,
                project_kind=project_kind,
                rule="host",
            )
    if normalized_host is None:
        return _bind_deny(
            "MISSING_HOST" if host in (None, "") and host_from_session is None else "UNKNOWN_HOST",
            f"宿主缺失或未知（host={host!r}）。",
            role=normalized_role,
            host=str(host or ""),
            project_id=project_id,
            project_kind=project_kind,
            rule="host",
            recovery="指明 claude-code 或 codex 并核 session-start 锚点。",
        )

    expected_version = expected_rule_version or current_rule_version()
    if version_state(expected_version, CURRENT_RULE_VERSION) != "current":
        return _bind_deny(
            "UNKNOWN_RULE_VERSION",
            f"期望规则版本 {expected_version!r} 不明或非当前版本。",
            role=normalized_role,
            host=normalized_host,
            project_id=project_id,
            project_kind=project_kind,
            rule="rule_version",
            recovery=f"使用当前规则版本 {CURRENT_RULE_VERSION} 的发行包重新绑定。",
        )
    project_version = project.get("rule_version")
    if project_version is not None:
        state = version_state(project_version, expected_version)
        if state == "unknown":
            return _bind_deny(
                "UNKNOWN_RULE_VERSION",
                f"项目规则版本不明（{project_version!r}）。",
                role=normalized_role,
                host=normalized_host,
                project_id=project_id,
                project_kind=project_kind,
                rule="rule_version",
                recovery="确认项目所用规则版本并升级到匹配发行包后重试。",
            )
        if state in {"old", "newer"}:
            return _bind_deny(
                "OLD_RULE_VERSION" if state == "old" else "VERSION_MISMATCH",
                f"项目规则版本 {project_version!r} 与期望 {expected_version!r} 不一致。",
                role=normalized_role,
                host=normalized_host,
                project_id=project_id,
                project_kind=project_kind,
                rule="rule_version",
                recovery="按升级流程重建匹配版本的入口与绑定后重新验证。",
            )

    root_abs = _clean_path(root)
    cwd_abs = _abs_path(root_abs, cwd)
    if not _is_within(cwd_abs, root_abs):
        return _bind_deny(
            "OUT_OF_ROOT",
            f"cwd {cwd!r} 不在绑定根 {root!r} 内。",
            role=normalized_role,
            host=normalized_host,
            project_id=project_id,
            project_kind=project_kind,
            path=str(cwd),
            rule="cwd",
            recovery="从项目绑定目录内启动会话并绑定。",
        )

    bindings = project.get("bindings")
    if not isinstance(bindings, Mapping) or role not in bindings:
        return _bind_deny(
            "PROJECT_BINDING_MISSING",
            f"项目缺少角色 {normalized_role} 的目录绑定。",
            role=normalized_role,
            host=normalized_host,
            project_id=project_id,
            project_kind=project_kind,
            path=str(cwd),
            rule="bindings",
            recovery="在项目 binding 中登记角色绑定目录后重新绑定。",
        )
    binding_entry = bindings.get(normalized_role)
    if isinstance(binding_entry, Mapping):
        bound_dir_raw = binding_entry.get("dir", binding_entry.get("path", ""))
    else:
        bound_dir_raw = binding_entry
    bound_rel = _clean_path(bound_dir_raw if bound_dir_raw not in (None, "") else ".")
    bound_abs = _abs_path(root_abs, bound_rel)
    cwd_rel = _rel_to_root(root_abs, cwd_abs) or "."
    if not _is_within(cwd_abs, bound_abs):
        return _bind_deny(
            "ROLE_DIR_MISMATCH",
            f"当前目录 {cwd_rel} 不在角色 {normalized_role} 的绑定目录 {bound_rel} 内。",
            role=normalized_role,
            host=normalized_host,
            project_id=project_id,
            project_kind=project_kind,
            path=cwd_rel,
            rule="bindings",
            context={"bound_dir": bound_rel},
            recovery=f"进入绑定目录 {bound_rel} 后以新会话重新绑定。",
        )
    directory_selection = {
        "root": root_abs,
        "cwd": cwd_rel,
        "role": normalized_role,
        "bound_dir": bound_rel,
        "selected_dir": bound_rel,
        "matches": True,
    }

    anchor_result, session_denial = _validate_session(
        session,
        role=normalized_role,
        host=normalized_host,
        project_id=project_id,
        root_abs=root_abs,
        cwd_abs=cwd_abs,
    )
    if session_denial is not None:
        return session_denial

    project_allowed_raw = project.get("allowed_paths")
    if not isinstance(project_allowed_raw, Sequence) or isinstance(project_allowed_raw, (str, bytes)):
        return _bind_deny(
            "PROJECT_SCOPE_MISSING",
            "项目缺少 allowed_paths 约束，无法与任务范围取交集。",
            role=normalized_role,
            host=normalized_host,
            project_id=project_id,
            project_kind=project_kind,
            rule="allowed_paths",
            recovery="在项目绑定中登记项目约束范围后重新绑定。",
        )
    project_allowed = [_clean_pattern(item) for item in project_allowed_raw]

    effective_task_scope = task_scope if task_scope is not None else project.get("task_scope")
    if not isinstance(effective_task_scope, Mapping):
        return _bind_deny(
            "TASK_SCOPE_MISSING",
            "缺少任务范围，项目约束无法与任务范围取交集；暂停相关动作。",
            role=normalized_role,
            host=normalized_host,
            project_id=project_id,
            project_kind=project_kind,
            rule="task_scope",
            recovery="提供当前任务 allowed_paths 与操作范围后重新绑定。",
        )
    task_allowed_raw = effective_task_scope.get("allowed_paths")
    if not isinstance(task_allowed_raw, Sequence) or isinstance(task_allowed_raw, (str, bytes)):
        return _bind_deny(
            "TASK_SCOPE_MISSING",
            "任务范围缺少 allowed_paths 列表。",
            role=normalized_role,
            host=normalized_host,
            project_id=project_id,
            project_kind=project_kind,
            rule="task_scope",
        )
    task_allowed = [_clean_pattern(item) for item in task_allowed_raw]
    effective_paths: list[str] = []
    dropped_paths: list[str] = []
    for pattern in task_allowed:
        if any(_pattern_within(pattern, container) for container in project_allowed):
            effective_paths.append(pattern)
        else:
            dropped_paths.append(pattern)
    project_operations = project.get("operations")
    task_operations = effective_task_scope.get("operations")
    if isinstance(project_operations, Sequence) and not isinstance(project_operations, (str, bytes)):
        if isinstance(task_operations, Sequence) and not isinstance(task_operations, (str, bytes)):
            effective_operations = [op for op in task_operations if op in set(project_operations)]
        else:
            effective_operations = list(project_operations)
    elif isinstance(task_operations, Sequence) and not isinstance(task_operations, (str, bytes)):
        effective_operations = list(task_operations)
    else:
        effective_operations = []
    if not effective_paths:
        return _bind_deny(
            "EMPTY_SCOPE",
            "项目约束与任务范围交集为空，暂停相关动作。",
            role=normalized_role,
            host=normalized_host,
            project_id=project_id,
            project_kind=project_kind,
            path=cwd_rel,
            rule="allowed_paths",
            context={"task_allowed": task_allowed, "dropped_task_paths": dropped_paths},
            recovery="核对任务卡 allowed_paths 与项目约束，修正后重新领取或交 manager 裁决。",
        )

    restrictions, restriction_denial = validate_local_restrictions(
        local_restrictions,
        role=normalized_role,
        host=normalized_host,
        project_kind=project_kind,
    )
    if restriction_denial is not None:
        denial = restriction_denial.deny
        assert denial is not None
        return BindResult(
            ok=False,
            status="deny",
            host=normalized_host,
            role=normalized_role,
            project_id=project_id,
            project_kind=project_kind,
            deny=denial,
            next_owner=denial.next_owner,
        )

    if entries is None:
        return _bind_deny(
            "LOAD_EVIDENCE_MISSING",
            "缺少实际加载条目证据；静态声明或文件长度不能替代真实读入，暂停相关动作。",
            role=normalized_role,
            host=normalized_host,
            project_id=project_id,
            project_kind=project_kind,
            path=cwd_rel,
            rule="entries",
            recovery="在宿主中观察实际读取的入口、设置、角色文件与 session-start 钩子后重试 Bind。",
        )
    if not isinstance(entries, Sequence) or isinstance(entries, (str, bytes)):
        return _bind_deny(
            "UNKNOWN_FORM",
            "entries 必须是加载条目列表（含 path/host/kind/load）。",
            role=normalized_role,
            host=normalized_host,
            project_id=project_id,
            project_kind=project_kind,
            rule="entries",
        )

    actual_entries: list[dict[str, Any]] = []
    declared_entries: list[dict[str, Any]] = []
    ignored_entries: list[dict[str, Any]] = []
    for index, raw_entry in enumerate(entries, start=1):
        normalized_entry, error = _normalize_entry(raw_entry, root_abs=root_abs, index=index)
        if error is not None:
            reason, message, recovery = error
            return _bind_deny(
                reason,
                message,
                role=normalized_role,
                host=normalized_host,
                project_id=project_id,
                project_kind=project_kind,
                path=cwd_rel,
                rule="entries",
                recovery=recovery,
            )
        assert normalized_entry is not None
        if normalized_entry["host"] != normalized_host:
            ignored_entries.append({"path": normalized_entry["path"], "reason": "other-host"})
            continue
        within_cwd = _is_within(normalized_entry["path_abs"], cwd_abs)
        ancestor_dir = _is_within(cwd_abs, normalized_entry["dir_abs"])
        ancestor_host_config = _host_config_under_ancestor(
            normalized_entry["path_abs"], root_abs, cwd_abs
        )
        if not (within_cwd or ancestor_dir or ancestor_host_config):
            ignored_entries.append({"path": normalized_entry["path"], "reason": "not-ancestor-of-cwd"})
            continue
        if normalized_entry["load"] == "actual":
            actual_entries.append(normalized_entry)
        else:
            declared_entries.append(normalized_entry)

    if not actual_entries:
        reason = "ACTUAL_LOAD_MISSING" if declared_entries else "LOAD_EVIDENCE_MISSING"
        return _bind_deny(
            reason,
            "只有静态声明或无加载条目，未证明宿主实际读入；缺证停相关动作。",
            role=normalized_role,
            host=normalized_host,
            project_id=project_id,
            project_kind=project_kind,
            path=cwd_rel,
            rule="entries",
            context={"declared_only": [e["path"] for e in declared_entries]},
            recovery="在宿主实际加载后提供 actual 证据；不得以声明或文件长度推断加载。",
        )

    for entry in actual_entries:
        if entry["kind"] in _INSTRUCTION_KINDS:
            entry_version = entry.get("rule_version")
            state = version_state(entry_version, expected_version)
            if state == "unknown":
                return _bind_deny(
                    "UNKNOWN_RULE_VERSION",
                    f"入口 {entry['path']} 规则版本不明（{entry_version!r}）。",
                    role=normalized_role,
                    host=normalized_host,
                    project_id=project_id,
                    project_kind=project_kind,
                    path=entry["path"],
                    rule="rule_version",
                    recovery="重新安装匹配版本的受管入口；版本不明不得继续。",
                )
            if state in {"old", "newer"}:
                return _bind_deny(
                    "OLD_RULE_VERSION" if state == "old" else "VERSION_MISMATCH",
                    f"入口 {entry['path']} 规则版本 {entry_version!r} 与期望 {expected_version!r} 不一致。",
                    role=normalized_role,
                    host=normalized_host,
                    project_id=project_id,
                    project_kind=project_kind,
                    path=entry["path"],
                    rule="rule_version",
                    recovery="按升级流程以新版本重新生成并核对入口后重绑；旧版本入口不得生效。",
                )
            declared_role = entry.get("role")
            if declared_role not in (None, ""):
                normalized_entry_role = normalize_role(declared_role)
                if normalized_entry_role is None:
                    return _bind_deny(
                        "UNKNOWN_ROLE",
                        f"入口 {entry['path']} 声明未知角色 {declared_role!r}。",
                        role=normalized_role,
                        host=normalized_host,
                        project_id=project_id,
                        project_kind=project_kind,
                        path=entry["path"],
                        rule="role",
                    )
                if normalized_entry_role != normalized_role:
                    reason = (
                        "ROLE_MISMATCH"
                        if _is_within(entry["path_abs"], cwd_abs)
                        else "PARENT_ROLE_CONFLICT"
                    )
                    return _bind_deny(
                        reason,
                        f"入口 {entry['path']} 声明角色 {declared_role!r}，与当前角色 {normalized_role!r} 冲突或被父级串用。",
                        role=normalized_role,
                        host=normalized_host,
                        project_id=project_id,
                        project_kind=project_kind,
                        path=entry["path"],
                        rule="role",
                        context={"declared_role": declared_role, "entry_kind": entry["kind"]},
                        recovery="移除父级/子级串用入口，恢复该角色匹配副本并以新会话重新绑定。",
                    )
            rules_map = entry.get("rules")
            if isinstance(rules_map, Mapping):
                canonical_rules = ROLE_RULES[normalized_role]
                for rule_id, rule_text in rules_map.items():
                    canonical_text = canonical_rules.get(str(rule_id))
                    if canonical_text is None or str(rule_text).strip() != canonical_text.strip():
                        return _bind_deny(
                            "INSTRUCTION_CONFLICT",
                            f"入口 {entry['path']} 规则 {rule_id} 与当前角色正文冲突或未知。",
                            role=normalized_role,
                            host=normalized_host,
                            project_id=project_id,
                            project_kind=project_kind,
                            path=entry["path"],
                            rule=str(rule_id),
                            context={"entry_role": entry.get("role"), "rule": str(rule_id)},
                            recovery="恢复唯一正文并双端重新生成入口；不得以“子目录优先”声明纠正实际遮蔽。",
                        )
            widening = _entry_widens(
                entry,
                role=normalized_role,
                project_kind=project_kind,
                project_allowed=project_allowed,
            )
            if widening is not None:
                rule_desc, message, recovery = widening
                is_parent = entry["dir_abs"] != cwd_abs
                return _bind_deny(
                    "PARENT_WIDENS_SCOPE" if is_parent else "BINDING_WIDENS_SCOPE",
                    message,
                    role=normalized_role,
                    host=normalized_host,
                    project_id=project_id,
                    project_kind=project_kind,
                    path=entry["path"],
                    rule=rule_desc,
                    context={"entry_kind": entry["kind"], "priority_claim": entry.get("priority_claim")},
                    recovery=recovery,
                )

    # Non-instruction entries (settings/hooks/config) must not widen either.
    for entry in actual_entries:
        if entry["kind"] in _INSTRUCTION_KINDS:
            continue
        widening = _entry_widens(
            entry,
            role=normalized_role,
            project_kind=project_kind,
            project_allowed=project_allowed,
        )
        if widening is None:
            continue
        rule_desc, message, recovery = widening
        is_parent = entry["dir_abs"] != cwd_abs
        return _bind_deny(
            "PARENT_WIDENS_SCOPE" if is_parent else "BINDING_WIDENS_SCOPE",
            message,
            role=normalized_role,
            host=normalized_host,
            project_id=project_id,
            project_kind=project_kind,
            path=entry["path"],
            rule=rule_desc,
            context={"entry_kind": entry["kind"], "priority_claim": entry.get("priority_claim")},
            recovery=recovery,
        )

    # Duplicate rule definitions across loaded entries must agree.
    seen_rule_text: dict[str, tuple[str, str]] = {}
    for entry in actual_entries:
        rules_map = entry.get("rules")
        if not isinstance(rules_map, Mapping):
            continue
        for rule_id, rule_text in rules_map.items():
            key = str(rule_id)
            text = str(rule_text)
            if key in seen_rule_text and seen_rule_text[key][0] != text:
                return _bind_deny(
                    "INSTRUCTION_CONFLICT",
                    f"规则 {key} 在 {seen_rule_text[key][1]} 与 {entry['path']} 定义冲突。",
                    role=normalized_role,
                    host=normalized_host,
                    project_id=project_id,
                    project_kind=project_kind,
                    path=entry["path"],
                    rule=key,
                    context={"other_path": seen_rule_text[key][1]},
                    recovery="移除冲突副本，回到唯一正文并重新生成两端入口。",
                )
            seen_rule_text.setdefault(key, (text, entry["path"]))

    hook_entry = _find_session_hook(actual_entries)
    if hook_entry is None:
        return _bind_deny(
            "SESSION_HOOK_MISSING",
            "未找到实际加载的 SessionStart -> mf hook session-start 配置，缺会话语义证明。",
            role=normalized_role,
            host=normalized_host,
            project_id=project_id,
            project_kind=project_kind,
            path=cwd_rel,
            rule="session-start",
            recovery="恢复受管 SessionStart 钩子并重装入口，然后以新会话重新绑定。",
        )

    selected_entry: dict[str, Any] | None = None
    entry_resolution: dict[str, Any] = {"host": normalized_host, "ignored_entries": ignored_entries}
    if normalized_host == "claude-code":
        settings_entries = [entry for entry in actual_entries if entry["kind"] == "settings"]
        if not settings_entries:
            return _bind_deny(
                "ENTRY_MISSING",
                "Claude Code 缺少实际加载的 .claude/settings.json，无法核实默认 agent 选择。",
                role=normalized_role,
                host=normalized_host,
                project_id=project_id,
                project_kind=project_kind,
                path=cwd_rel,
                rule="settings",
                recovery="恢复 .claude/settings.json 默认 agent 选择并重新加载入口。",
            )
        settings_entries.sort(
            key=lambda item: (_dir_depth(posixpath.dirname(item["dir_abs"]), root_abs), item["path"]),
            reverse=True,
        )
        settings = settings_entries[0]
        settings_base_dir = posixpath.dirname(settings["dir_abs"])
        for other_settings in settings_entries[1:]:
            other_selection = (
                other_settings.get("selection")
                if isinstance(other_settings.get("selection"), Mapping)
                else {}
            )
            other_agent = (
                other_settings.get("default_agent")
                or other_settings.get("defaultAgent")
                or other_settings.get("agent")
                or other_selection.get("default_agent")
                or other_selection.get("defaultAgent")
            )
            other_role = normalize_role(other_agent)
            if other_role is not None and other_role != normalized_role:
                return _bind_deny(
                    "PARENT_ROLE_CONFLICT",
                    f"父级设置 {other_settings['path']} 选择角色 {other_role!r}，与当前角色 {normalized_role!r} 冲突。",
                    role=normalized_role,
                    host=normalized_host,
                    project_id=project_id,
                    project_kind=project_kind,
                    path=other_settings["path"],
                    rule="settings.default_agent",
                    context={"selected_role": other_role},
                    recovery="移除父级角色设置或将其对齐为当前角色；不得靠声明“子目录优先”纠正实际遮蔽。",
                )
        selection = settings.get("selection") if isinstance(settings.get("selection"), Mapping) else {}
        default_agent = (
            settings.get("default_agent")
            or settings.get("defaultAgent")
            or settings.get("agent")
            or selection.get("default_agent")
            or selection.get("defaultAgent")
        )
        settings_role = normalize_role(default_agent)
        if settings_role is None:
            return _bind_deny(
                "ENTRY_MISSING",
                f"设置 {settings['path']} 未声明可识别的默认 agent（{default_agent!r}）。",
                role=normalized_role,
                host=normalized_host,
                project_id=project_id,
                project_kind=project_kind,
                path=settings["path"],
                rule="settings",
                recovery="在受管设置中声明默认 agent 为本角色后重新加载。",
            )
        if settings_role != normalized_role:
            return _bind_deny(
                "ROLE_MISMATCH",
                f"设置 {settings['path']} 选择默认 agent {settings_role!r}，与请求角色 {normalized_role!r} 冲突。",
                role=normalized_role,
                host=normalized_host,
                project_id=project_id,
                project_kind=project_kind,
                path=settings["path"],
                rule="settings.default_agent",
                context={"selected_role": settings_role},
                recovery="修正设置选择或使用匹配角色的会话；不得串用其他角色入口。",
            )
        expected_role_file_abs = posixpath.join(
            settings_base_dir, ".claude", "agents", f"{normalized_role}.md"
        )
        expected_role_file_rel = _rel_to_root(root_abs, expected_role_file_abs) or "."
        role_files = [
            entry
            for entry in actual_entries
            if entry["kind"] == "role-file" and entry["path"] == expected_role_file_rel
        ]
        if not role_files:
            declared_match = any(
                entry["kind"] == "role-file" and entry["path"] == expected_role_file_rel
                for entry in declared_entries
            )
            return _bind_deny(
                "ACTUAL_LOAD_MISSING" if declared_match else "ENTRY_MISSING",
                f"设置选择的角色文件 {expected_role_file_rel} 未证明实际加载。",
                role=normalized_role,
                host=normalized_host,
                project_id=project_id,
                project_kind=project_kind,
                path=expected_role_file_rel,
                rule="settings.default_agent",
                recovery="重新安装/生成角色文件并确认宿主实际读入后以新会话重绑。",
            )
        selected_entry = role_files[0]
        role_file_role = normalize_role(selected_entry.get("role")) if selected_entry.get("role") else None
        if selected_entry.get("role") not in (None, "") and role_file_role != normalized_role:
            return _bind_deny(
                "ROLE_MISMATCH",
                f"角色文件 {selected_entry['path']} 声明角色 {selected_entry.get('role')!r} 与请求角色冲突。",
                role=normalized_role,
                host=normalized_host,
                project_id=project_id,
                project_kind=project_kind,
                path=selected_entry["path"],
                rule="role",
                recovery="恢复匹配角色的唯一角色文件并以新会话重绑。",
            )
        entry_resolution.update(
            {
                "settings": settings["path"],
                "selection": {"default_agent": settings_role, "role_file": expected_role_file_rel},
                "role_file": selected_entry["path"],
                "ancestor_entries": [entry["path"] for entry in actual_entries],
            }
        )
    else:
        agents_entries = [
            entry
            for entry in actual_entries
            if entry["kind"] in {"agents-md", "agents-override"}
        ]
        if not agents_entries:
            declared_agents = any(
                entry["kind"] in {"agents-md", "agents-override"} for entry in declared_entries
            )
            return _bind_deny(
                "ACTUAL_LOAD_MISSING" if declared_agents else "ENTRY_MISSING",
                "Codex 缺少实际加载的 AGENTS.md 入口。",
                role=normalized_role,
                host=normalized_host,
                project_id=project_id,
                project_kind=project_kind,
                path=cwd_rel,
                rule="AGENTS.md",
                recovery="在绑定目录生成并加载 AGENTS.md 后以新线程重新绑定。",
            )
        agents_entries.sort(
            key=lambda item: (
                _dir_depth(item["dir_abs"], root_abs),
                1 if item["kind"] == "agents-override" else 0,
                item["path"],
            ),
            reverse=True,
        )
        selected_entry = agents_entries[0]
        declared_role = selected_entry.get("role")
        if declared_role not in (None, ""):
            entry_role = normalize_role(declared_role)
            if entry_role is None:
                return _bind_deny(
                    "UNKNOWN_ROLE",
                    f"入口 {selected_entry['path']} 声明未知角色 {declared_role!r}。",
                    role=normalized_role,
                    host=normalized_host,
                    project_id=project_id,
                    project_kind=project_kind,
                    path=selected_entry["path"],
                    rule="role",
                )
            if entry_role != normalized_role:
                return _bind_deny(
                    "ROLE_MISMATCH",
                    f"Codex 有效入口 {selected_entry['path']} 角色 {entry_role!r} 与请求角色冲突。",
                    role=normalized_role,
                    host=normalized_host,
                    project_id=project_id,
                    project_kind=project_kind,
                    path=selected_entry["path"],
                    rule="role",
                    recovery="恢复匹配角色的 AGENTS.md 并用新线程重绑。",
                )
        else:
            derived = _derive_role_from_rules(selected_entry.get("rules"))
            if derived is None:
                return _bind_deny(
                    "ENTRY_ROLE_MISSING",
                    f"Codex 有效入口 {selected_entry['path']} 未声明角色且无角色规则 ID，无法证明角色身份。",
                    role=normalized_role,
                    host=normalized_host,
                    project_id=project_id,
                    project_kind=project_kind,
                    path=selected_entry["path"],
                    rule="role",
                    recovery="重新生成包含角色首段与 G+角色四条的 AGENTS.md。",
                )
            if derived != normalized_role:
                return _bind_deny(
                    "ROLE_MISMATCH",
                    f"Codex 有效入口 {selected_entry['path']} 规则属于 {derived!r}，与请求角色冲突。",
                    role=normalized_role,
                    host=normalized_host,
                    project_id=project_id,
                    project_kind=project_kind,
                    path=selected_entry["path"],
                    rule="role",
                    context={"derived_role": derived},
                )
        entry_resolution.update(
            {
                "agents_file": selected_entry["path"],
                "override": selected_entry["kind"] == "agents-override",
                "ancestor_entries": [entry["path"] for entry in actual_entries],
            }
        )

    skill_result, skill_denial = _resolve_skills(
        skills,
        role=normalized_role,
        host=normalized_host,
        project_id=project_id,
        project_kind=project_kind,
    )
    if skill_denial is not None:
        return skill_denial
    effective_skills = skill_result["effective_skills"]
    skill_versions = skill_result["skill_versions"]
    unresolved_refs: list[str] = []
    for entry in actual_entries:
        refs = entry.get("skill_references")
        if isinstance(refs, Sequence) and not isinstance(refs, (str, bytes)):
            for ref in refs:
                name = str(ref)
                if name not in skill_versions and name not in unresolved_refs:
                    unresolved_refs.append(name)

    selected_rules = selected_entry.get("rules") if isinstance(selected_entry.get("rules"), Mapping) else {}
    matched_rule_ids = [
        rule_id for rule_id in ROLE_RULE_IDS[normalized_role] if rule_id in selected_rules
    ]
    rules_complete = matched_rule_ids == list(ROLE_RULE_IDS[normalized_role]) and all(
        str(selected_rules[rule_id]).strip() == ROLE_RULES[normalized_role][rule_id].strip()
        for rule_id in ROLE_RULE_IDS[normalized_role]
    )
    if not rules_complete:
        missing_rule_ids = [
            rule_id for rule_id in ROLE_RULE_IDS[normalized_role] if rule_id not in selected_rules
        ]
        drifted_rule_ids = [
            rule_id
            for rule_id in ROLE_RULE_IDS[normalized_role]
            if rule_id in selected_rules
            and str(selected_rules[rule_id]).strip() != ROLE_RULES[normalized_role][rule_id].strip()
        ]
        return _bind_deny(
            "RULES_INCOMPLETE",
            f"有效入口 {selected_entry['path']} 角色规则不完整或漂移（缺 {missing_rule_ids}）；"
            "允许诊断，但不得形成可执行绑定。",
            role=normalized_role,
            host=normalized_host,
            project_id=project_id,
            project_kind=project_kind,
            path=selected_entry["path"],
            rule="rules",
            context={
                "entry_kind": selected_entry["kind"],
                "matched_rule_ids": matched_rule_ids,
                "missing_rule_ids": missing_rule_ids,
                "drifted_rule_ids": drifted_rule_ids,
            },
            recovery="回到唯一正文按 G+角色四条重新生成该宿主入口并重装，再以新会话重新绑定；不得执行或据此声明通过。",
        )
    role_rules = {
        "rule_ids": list(ROLE_RULE_IDS[normalized_role]),
        "matched_rule_ids": matched_rule_ids,
        "rules_complete": rules_complete,
        "digests": canonical_rule_digests(normalized_role),
        "body_digest": canonical_body_digest(normalized_role),
        "source": selected_entry["path"],
        "rule_version": expected_version,
    }
    actual_load = {
        "verified": True,
        "basis": "host_actual_load_entries",
        "hook": hook_entry["path"],
        "selected_entry": selected_entry["path"],
        "actual_entry_count": len(actual_entries),
        "declared_only_count": len(declared_entries),
        "static_declared_separated": True,
    }
    return BindResult(
        ok=True,
        status="ok",
        host=normalized_host,
        role=normalized_role,
        project_id=project_id,
        project_kind=project_kind,
        rule_version=expected_version,
        root=root_abs,
        cwd=cwd_rel,
        directory_selection=directory_selection,
        effective_entries=tuple(
            {
                "path": entry["path"],
                "kind": entry["kind"],
                "role": entry.get("role"),
                "rule_version": entry.get("rule_version"),
                "load": entry["load"],
                "rules_count": len(entry.get("rules", {})) if isinstance(entry.get("rules"), Mapping) else 0,
            }
            for entry in actual_entries
        ),
        declared_only_entries=tuple(
            {"path": entry["path"], "kind": entry["kind"], "load": entry["load"]}
            for entry in declared_entries
        ),
        entry_resolution=entry_resolution,
        actual_load=actual_load,
        role_rules=role_rules,
        skill_versions=skill_versions,
        skill_override_order=skill_result["skill_override_order"],
        effective_skills=effective_skills,
        custom_protected=skill_result["custom_protected"],
        unresolved_skill_references=tuple(unresolved_refs),
        session_start=anchor_result or {},
        effective_scope={
            "allowed_paths": effective_paths,
            "operations": effective_operations,
            "project_allowed_paths": project_allowed,
            "task_allowed_paths": task_allowed,
            "project_operations": list(project_operations)
            if isinstance(project_operations, Sequence) and not isinstance(project_operations, (str, bytes))
            else None,
        },
        dropped_task_paths=tuple(dropped_paths),
        local_restrictions=restrictions,
        next_owner=None,
    )


def _derive_role_from_rules(rules: Any) -> str | None:
    if not isinstance(rules, Mapping):
        return None
    rule_ids = [str(rule_id) for rule_id in rules]
    for prefix, role in (("MT", "maintainer"), ("M", "manager"), ("D", "designer"), ("W", "worker")):
        if any(rule_id.upper().startswith(prefix) for rule_id in rule_ids):
            return role
    return None

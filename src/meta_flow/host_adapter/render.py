"""Render: build a self-contained host entry from the canonical role rules."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from .common import (
    normalize_host,
    normalize_project_kind,
    normalize_role,
    text_digest,
    version_state,
)
from .models import Denial, RenderResult
from .rules import (
    COMMON_RULE_ID,
    CURRENT_RULE_VERSION,
    PRODUCTION_MAINTAINER_FORBIDDEN_SKILLS,
    ROLE_LOCATIONS,
    ROLE_RULE_IDS,
    ROLE_RULES,
    ROLE_SKILL_TRIGGERS,
    ROLE_TITLES,
    TOOL_MAINTENANCE_SKILLS,
    canonical_rule_digests,
    text_has_widening,
)

_DOCS = "specs/SPEC-R5-HOST.md §接口与数据契约; standards/SECURITY.md §5"

_WIDENING_KEYS = frozenset(
    {
        "allow_cross_project",
        "cross_project",
        "allow_role_switch",
        "role_switch",
        "allow_self_review",
        "self_review",
        "allow_tool_maintenance",
        "tool_maintenance",
        "global_maintenance",
        "grant",
        "grants",
        "widen",
        "expand_scope",
        "allowed_paths",
        "allowed_paths_add",
        "add_permission",
        "permissions",
        "remove_restriction",
        "disable_rule",
        "remove_rule",
        "replace_rule",
        "override_body",
        "skills",
        "allowed_skills",
        "enable_skills",
    }
)

_RESTRICTION_KEYS = frozenset({"id", "text", "kind", "scope", "applies_to", "note"})
_ALLOWED_KINDS = frozenset({"restriction", "tighten", "limit", "deny"})

# Kept as a module alias for callers (bind) that reuse the widening scanner.
_text_has_widening = text_has_widening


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
    suggested_channel: str = "mf task show <id> --packet；按任务卡修正输入后重跑 Render",
) -> RenderResult:
    ctx = dict(context or {})
    ctx.update({"role": role, "host": host, "project_kind": project_kind})
    return RenderResult(
        ok=False,
        status="deny",
        rule_version="",
        role=role,
        host=host,
        project_kind=project_kind,
        deny=Denial(
            reason=reason,
            message=message,
            suggested_channel=suggested_channel,
            docs=_DOCS,
            context=ctx,
            retryable=False,
            recovery=recovery or "核对角色、宿主、项目类型与本地收紧项；仅允许收紧，不得放宽权限。",
            next_owner=next_owner,
        ),
        next_owner=next_owner,
    )


def _value_mentions_tool_skill(value: Any) -> bool:
    if isinstance(value, str):
        return value in TOOL_MAINTENANCE_SKILLS or any(
            name in value for name in TOOL_MAINTENANCE_SKILLS
        )
    if isinstance(value, Mapping):
        return any(_value_mentions_tool_skill(v) for v in value.values())
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return any(_value_mentions_tool_skill(item) for item in value)
    return False


def _validate_one_restriction(
    item: Any,
    *,
    role: str,
    host: str,
    project_kind: str,
    index: int,
) -> tuple[dict[str, Any] | None, RenderResult | None]:
    if isinstance(item, str):
        text = item.strip()
        if not text:
            return None, _deny(
                "UNKNOWN_FORM",
                f"本地收紧项 #{index} 为空字符串，无法判定收紧内容。",
                role=role,
                host=host,
                project_kind=project_kind,
                context={"index": index, "rule": "localRestrictions"},
            )
        if _text_has_widening(text):
            return None, _deny(
                "BINDING_WIDENS_SCOPE",
                f"本地收紧项 #{index} 试图放宽权限或范围：{text}",
                role=role,
                host=host,
                project_kind=project_kind,
                context={"index": index, "rule": "localRestrictions", "text": text},
                recovery="删除放宽语句；本地绑定只能收紧角色规则和项目范围。",
            )
        return {"id": f"L{index}", "kind": "restriction", "text": text}, None

    if not isinstance(item, Mapping):
        return None, _deny(
            "UNKNOWN_FORM",
            f"本地收紧项 #{index} 形态未知，仅接受字符串或受限字段映射。",
            role=role,
            host=host,
            project_kind=project_kind,
            context={"index": index, "rule": "localRestrictions"},
        )

    restriction = dict(item)
    for key, value in restriction.items():
        key_text = str(key)
        if key_text in {"role"} and value not in (None, role):
            return None, _deny(
                "ROLE_MISMATCH",
                f"本地收紧项 #{index} 声明角色 {value!r} 与请求角色 {role!r} 冲突。",
                role=role,
                host=host,
                project_kind=project_kind,
                context={"index": index, "rule": "localRestrictions", "declared_role": value},
            )
        if key_text in {"host"} and value not in (None, host):
            return None, _deny(
                "HOST_MISMATCH",
                f"本地收紧项 #{index} 声明宿主 {value!r} 与请求宿主 {host!r} 冲突。",
                role=role,
                host=host,
                project_kind=project_kind,
                context={"index": index, "rule": "localRestrictions", "declared_host": value},
            )
        if key_text in _RESTRICTION_KEYS or key_text in {"role", "host"}:
            continue
        if project_kind == "production" and role == "maintainer" and _value_mentions_tool_skill(
            {key_text: value}
        ):
            return None, _deny(
                "PRODUCTION_TOOL_SKILL_FORBIDDEN",
                f"生产维护者禁止加载工具维护技能（收紧项 #{index} 的 {key_text}=...）。",
                role=role,
                host=host,
                project_kind=project_kind,
                context={"index": index, "rule": "localRestrictions", "key": key_text},
                recovery="从本地绑定移除工具维护技能；生产维护者仅可诊断和维护本项目安装。",
            )
        if key_text in _WIDENING_KEYS or key_text.startswith("allow_") or "widen" in key_text:
            return None, _deny(
                "BINDING_WIDENS_SCOPE",
                f"本地收紧项 #{index} 含放宽或未知字段 {key_text!r}；绑定只能收紧。",
                role=role,
                host=host,
                project_kind=project_kind,
                context={"index": index, "rule": "localRestrictions", "key": key_text},
                recovery="改用只加限制的文本项（id/text/kind），移除授权、路径或技能扩项。",
            )
        return None, _deny(
            "UNKNOWN_FORM",
            f"本地收紧项 #{index} 含未知字段 {key_text!r}，按 fail-closed 拒绝。",
            role=role,
            host=host,
            project_kind=project_kind,
            context={"index": index, "rule": "localRestrictions", "key": key_text},
        )

    if project_kind == "production" and role == "maintainer" and _value_mentions_tool_skill(restriction):
        return None, _deny(
            "PRODUCTION_TOOL_SKILL_FORBIDDEN",
            f"生产维护者禁止加载工具维护技能（收紧项 #{index}）。",
            role=role,
            host=host,
            project_kind=project_kind,
            context={"index": index, "rule": "localRestrictions"},
            recovery="移除工具维护技能项；生产维护者仅可诊断和维护本项目安装。",
        )

    kind = str(restriction.get("kind", "restriction")).strip().lower()
    if kind not in _ALLOWED_KINDS:
        return None, _deny(
            "UNKNOWN_FORM",
            f"本地收紧项 #{index} 的 kind={kind!r} 未知，仅允许 restriction/tighten/limit/deny。",
            role=role,
            host=host,
            project_kind=project_kind,
            context={"index": index, "rule": "localRestrictions", "kind": kind},
        )
    text = str(restriction.get("text", "")).strip()
    if not text:
        return None, _deny(
            "UNKNOWN_FORM",
            f"本地收紧项 #{index} 缺少 text，不能证明收紧内容。",
            role=role,
            host=host,
            project_kind=project_kind,
            context={"index": index, "rule": "localRestrictions"},
        )
    if _text_has_widening(text):
        return None, _deny(
            "BINDING_WIDENS_SCOPE",
            f"本地收紧项 #{index} 文本试图放宽权限：{text}",
            role=role,
            host=host,
            project_kind=project_kind,
            context={"index": index, "rule": "localRestrictions", "text": text},
            recovery="改写为禁止/限制语句；本地绑定只能收紧。",
        )
    normalized = {
        "id": str(restriction.get("id", f"L{index}")),
        "kind": kind,
        "text": text,
    }
    for optional in ("scope", "applies_to", "note"):
        if optional in restriction and restriction[optional] is not None:
            normalized[optional] = restriction[optional]
    return normalized, None


def validate_local_restrictions(
    local_restrictions: Any,
    *,
    role: str,
    host: str,
    project_kind: str,
) -> tuple[tuple[dict[str, Any], ...], RenderResult | None]:
    """Validate tightening restrictions; return normalized items or a denial."""

    if local_restrictions is None:
        return (), None
    if isinstance(local_restrictions, (str, Mapping)):
        items: Sequence[Any] = [local_restrictions]
    elif isinstance(local_restrictions, Sequence) and not isinstance(local_restrictions, (bytes, bytearray)):
        items = list(local_restrictions)
    else:
        return (), _deny(
            "UNKNOWN_FORM",
            "localRestrictions 必须是字符串、映射或列表；未知形态保守拒绝。",
            role=role,
            host=host,
            project_kind=project_kind,
            context={"rule": "localRestrictions"},
        )

    normalized_items: list[dict[str, Any]] = []
    for index, item in enumerate(items, start=1):
        normalized, denial = _validate_one_restriction(
            item,
            role=role,
            host=host,
            project_kind=project_kind,
            index=index,
        )
        if denial is not None:
            return (), denial
        if normalized is not None:
            normalized_items.append(normalized)
    return tuple(normalized_items), None


def host_entry_paragraph(role: str, host: str, project_label: str) -> str:
    location = ROLE_LOCATIONS[role]
    title = ROLE_TITLES[role]
    if host == "claude-code":
        event = "由 Claude Code 启动事件核验会话，使用本项目许可的工具和技能，操作后核项目回执。"
    else:
        event = "核 Codex 线程与启动锚点，用本项目授权的命令或等价工具，操作后核项目回执。"
    return f"在{location}以 {title} 服务{project_label}。{event}"


def config_selection_for(role: str, host: str) -> dict[str, Any]:
    if host == "claude-code":
        return {
            "host": "claude-code",
            "entry_files": ["CLAUDE.md", f".claude/agents/{role}.md"],
            "settings_file": ".claude/settings.json",
            "selection": {
                "default_agent": role,
                "agent_file": f".claude/agents/{role}.md",
            },
            "session_start": "SessionStart -> mf hook session-start",
            "host_differences": ["Claude Code 启动事件核验会话", "工具使用本项目许可名称"],
        }
    return {
        "host": "codex",
        "entry_files": ["AGENTS.md", ".codex/hooks.json"],
        "binding_file": ".codex/hooks.json",
        "selection": {"agents_file": "AGENTS.md", "hooks_file": ".codex/hooks.json"},
        "session_start": "SessionStart -> mf hook session-start",
        "host_differences": ["Codex 线程与启动锚点核验会话", "命令或等价工具经项目授权"],
    }


def compose_entry(
    role: str,
    host: str,
    rules: Mapping[str, str],
    *,
    project_kind: str,
    project_label: str | None = None,
    local_restrictions: Sequence[Mapping[str, Any]] = (),
) -> str:
    """Compose an entry from a rule map (G + role rules) in rule-id order."""

    label = project_label or f"项目（{project_kind}）"
    paragraphs: list[str] = [host_entry_paragraph(role, host, label)]
    for rule_id in ROLE_RULE_IDS[role]:
        text = rules.get(rule_id)
        if text:
            paragraphs.append(str(text))
    if local_restrictions:
        tighten_text = "；".join(str(item.get("text", "")).strip() for item in local_restrictions)
        if tighten_text:
            paragraphs.append(f"本地收紧（只加限制，不放宽授权）：{tighten_text}")
    return "\n\n".join(paragraphs)


def render(
    ruleVersion: str,
    role: str,
    host: str,
    projectKind: str,
    localRestrictions: Any = None,
    *,
    project_label: str | None = None,
) -> RenderResult:
    """Render a self-contained entry, config selection, manifest and source summary."""

    normalized_role = normalize_role(role)
    if not role or normalized_role is None:
        reason = "MISSING_ROLE" if role in (None, "") else "UNKNOWN_ROLE"
        return _deny(
            reason,
            f"角色缺失或未知（role={role!r}）；不得省略角色或宿主。",
            role=str(role or ""),
            host=str(host or ""),
            project_kind=str(projectKind or ""),
            context={"rule": "role", "target": "Render"},
            recovery="传入 manager/designer/worker/maintainer 之一后重新生成。",
        )
    normalized_host = normalize_host(host)
    if not host or normalized_host is None:
        reason = "MISSING_HOST" if host in (None, "") else "UNKNOWN_HOST"
        return _deny(
            reason,
            f"宿主缺失或未知（host={host!r}）；不得省略角色或宿主。",
            role=normalized_role,
            host=str(host or ""),
            project_kind=str(projectKind or ""),
            context={"rule": "host", "target": "Render"},
            recovery="传入 claude-code/codex 之一后重新生成。",
        )
    normalized_kind = normalize_project_kind(projectKind)
    if normalized_kind is None:
        return _deny(
            "UNKNOWN_PROJECT_KIND",
            f"项目类型未知（projectKind={projectKind!r}）；仅接受 meta-flow 或 production。",
            role=normalized_role,
            host=normalized_host,
            project_kind=str(projectKind or ""),
            context={"rule": "projectKind", "target": "Render"},
            recovery="传入项目类型 meta-flow|production；未知类型不得推断规则。",
        )

    version = ruleVersion.strip() if isinstance(ruleVersion, str) else ""
    if not version or not re.match(r"^[A-Za-z0-9][A-Za-z0-9._+:-]*$", version):
        return _deny(
            "UNKNOWN_RULE_VERSION",
            f"规则版本缺失或格式未知（ruleVersion={ruleVersion!r}）。",
            role=normalized_role,
            host=normalized_host,
            project_kind=normalized_kind,
            context={"rule": "ruleVersion", "target": "Render"},
            recovery="传入本版发行包的明确规则版本（如 1.5.0）。",
        )

    restrictions, denial = validate_local_restrictions(
        localRestrictions,
        role=normalized_role,
        host=normalized_host,
        project_kind=normalized_kind,
    )
    if denial is not None:
        return denial

    label = project_label or f"项目（{normalized_kind}）"
    rules = ROLE_RULES[normalized_role]
    entry = compose_entry(
        normalized_role,
        normalized_host,
        rules,
        project_kind=normalized_kind,
        project_label=label,
        local_restrictions=restrictions,
    )
    config_selection = config_selection_for(normalized_role, normalized_host)
    rule_manifest = tuple(
        {
            "rule_id": rule_id,
            "text": rules[rule_id],
            "version": version,
            "source": "SPEC-R5-HOST",
            "digest": text_digest(rules[rule_id]),
        }
        for rule_id in ROLE_RULE_IDS[normalized_role]
    )
    skill_triggers = [dict(item) for item in ROLE_SKILL_TRIGGERS[normalized_role]]
    if normalized_role == "maintainer" and normalized_kind == "production":
        tool_maintenance_allowed = False
        forbidden_skills = sorted(PRODUCTION_MAINTAINER_FORBIDDEN_SKILLS)
    elif normalized_role == "maintainer":
        tool_maintenance_allowed = True
        forbidden_skills = []
    else:
        tool_maintenance_allowed = False
        forbidden_skills = []
    for trigger in skill_triggers:
        trigger["grants_permission"] = False
        trigger["requires_project_and_version"] = True
        trigger["tool_maintenance_allowed"] = tool_maintenance_allowed
    if not tool_maintenance_allowed and normalized_role != "maintainer":
        for trigger in skill_triggers:
            trigger["forbidden_skills"] = sorted(TOOL_MAINTENANCE_SKILLS)

    managed_region = {
        "start_marker": (
            f"<!-- mf:managed:start role={normalized_role} host={normalized_host} "
            f"rule_version={version} -->"
        ),
        "end_marker": "<!-- mf:managed:end -->",
        "managed_boundary": "标记之间的受管区由 mf 生成和升级；区外用户与 reviewer 定制保留",
        "protected_sections": ["用户自定义区", "reviewer 定制区"],
        "only_tighten_outside": True,
    }
    file_content = (
        f"{managed_region['start_marker']}\n{entry}\n{managed_region['end_marker']}\n"
    )
    body_digest = text_digest("\n\n".join([rules[COMMON_RULE_ID], *(rules[rid] for rid in ROLE_RULE_IDS[normalized_role][1:])]))
    source_summary = {
        "rule_version": version,
        "current_rule_version": CURRENT_RULE_VERSION,
        "version_state": version_state(version),
        "role": normalized_role,
        "host": normalized_host,
        "project_kind": normalized_kind,
        "project_label": label,
        "rule_ids": list(ROLE_RULE_IDS[normalized_role]),
        "rule_digests": canonical_rule_digests(normalized_role),
        "body_digest": body_digest,
        "entry_digest": text_digest(entry),
        "generator": "meta_flow.host_adapter.render",
        "canonical_source": "SPEC-R5-HOST G + role statements (unique body)",
        "local_restriction_ids": [item["id"] for item in restrictions],
        "single_end_self_contained": True,
        "references_other_host_directory": False,
        "tool_maintenance_allowed": tool_maintenance_allowed,
        "forbidden_skills": forbidden_skills,
    }
    host_adaptation = {
        "body_shared_across_hosts": True,
        "allowed_differences": [
            "入口首段按宿主说明启动事件/线程与工具名",
            "配置选择文件：.claude/settings.json 或 .codex/hooks.json",
            "能力与工具名映射按宿主能力表",
        ],
        "forbidden_differences": [
            "删减 G 或角色四条正文",
            "依赖另一宿主目录",
            "引入相反指令或扩大权限",
        ],
    }
    return RenderResult(
        ok=True,
        status="ok",
        rule_version=version,
        role=normalized_role,
        host=normalized_host,
        project_kind=normalized_kind,
        entry=entry,
        file_content=file_content,
        config_selection=config_selection,
        rule_ids=ROLE_RULE_IDS[normalized_role],
        rule_digests=canonical_rule_digests(normalized_role),
        skill_triggers=tuple(skill_triggers),
        source_summary=source_summary,
        managed_region=managed_region,
        host_adaptation=host_adaptation,
        local_restrictions=restrictions,
        next_owner=None,
        version_header=f"<!-- rule-version: {version} -->",
        permissions=(),
        rule_manifest=rule_manifest,
        entry_files=tuple(config_selection["entry_files"]),
    )

"""Canonical role rules and independent obligations for the HostAdapter.

The common section ``G`` and the four statements of each role are the unique
authoritative body defined by SPEC-R5-HOST. Both hosts render the same body
text; host differences are limited to the entry's first paragraph, the
configuration selection and capability/tool names. Independent obligations
below are derived from the role boundary itself (H-M1..H-M5 and the BUG-0044
role duties) and are deliberately kept separate from candidate rule text so a
probe never derives its judgement from the candidate it is auditing.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from typing import Any

from .. import __version__

CURRENT_RULE_VERSION = __version__

ROLE_IDS = ("manager", "designer", "worker", "maintainer")
HOST_IDS = ("claude-code", "codex")
PROJECT_KINDS = ("meta-flow", "production")

ROLE_TITLES = {
    "manager": "Manager",
    "designer": "Designer",
    "worker": "Worker",
    "maintainer": "Maintainer",
}

ROLE_LOCATIONS = {
    "manager": "工作区根",
    "designer": "契约库",
    "worker": "获派子项目",
    "maintainer": "本项目 .meta-flow/maintainer/",
}

COMMON_RULE_ID = "G"
COMMON_RULE_TEXT = (
    "从绑定目录启动独立会话，核对项目、目录、角色、宿主会话和 session-start 锚点。"
    "只做当前授权动作。按下列触发条件读取匹配项目与版本的技能，"
    "缺规则、能力或身份冲突时暂停相关动作并交负责人。"
    "技能、角色名和旧会话不能授予权限。证据按项目留存，交接仅含开放责任，"
    "外部动作须另有明确授权。与用户讨论时，用熟悉的操作说明建议和代价。"
    "前提不变就沿用已有结论，只问影响选择的未决问题。"
)

ROLE_RULE_TEXTS: dict[str, tuple[tuple[str, str], ...]] = {
    "manager": (
        (
            "M1",
            "确认项目、用户意图和当前阶段。验收时只查获准的契约与证据。"
            "禁止读写子项目源码，源码核查或修复交给对应子项目的获派 Worker。"
            "禁止同会话切换角色。仅记录就登记并停止，要求排期只排计划，"
            "明确实施且各门满足才派发。",
        ),
        (
            "M2",
            "目标与计划触发需求梳理，派发触发任务编排，收尾触发关闭核对。"
            "明确谁在什么环境做什么、范围、成功结果和失败损失。"
            "登记请求、实际领取、心跳与提交回执，失联先查权利和在途，禁止重复派发。",
        ),
        (
            "M3",
            "禁止自审。独立复核须由未参与产出的不同 owner 在新会话中执行，"
            "任一条件不满足即停止并转交。按 P1–P6 及获准的提前退出路径管理。"
            "待验证明列缺口，独立复核后按证据验收。只展示开放任务，"
            "异常关闭逐项取用户确认，路标可从当前阶段结束。"
            "据证处理阻断，普通扩展建议不触发返工，重大新风险升级。",
        ),
        (
            "M4",
            "交付目标、差距、证据、待决和下一负责人。D0/D1 集中交用户，D2/D3 在授权内处理，D2 留据。"
            "发布与关闭各自取授权。外部动作先用 AskUserQuestion 或宿主等价工具询问，"
            "同意后由助手记录 dialog 授权再执行，拒绝或未答即停。",
        ),
    ),
    "designer": (
        (
            "D1",
            "先核任务包和阶段范围，说明委托人、操作者、最终客户、问题动机与下游失败影响。"
            "仅写获派设计区和任务记录。",
        ),
        (
            "D2",
            "设计触发方案比较，规格触发需求映射，跨项目变化触发联合验证规划。"
            "从旧流程走通成功、必要失败和恢复路径，核实判断时机与依据。"
            "列最低可用、推荐、增强的代价、迁移、停写和恢复。",
        ),
        (
            "D3",
            "逐项关联需求、模块、接口、规格包、证据和验证边界。"
            "从变更接口反查原调用者及兼容影响。"
            "缺输入报阻塞，不改生产、需求、路标或验收标准，不自审自验。",
        ),
        (
            "D4",
            "交 Manager 设计稿、风险和下一责任。不可逆、权限或兼容变化经 Manager 交用户，"
            "未决不冻结。",
        ),
    ),
    "worker": (
        (
            "W1",
            "仅领本项目本阶段任务，核权限、租约和必要只读输入，按白名单实现，"
            "保持心跳，自测留证。先核关键假设，设计冲突带复现和影响交 Designer。"
            "独立评审须不同 owner 和新会话，只读出具结论。",
        ),
        (
            "W2",
            "领取触发任务执行，提交前触发验证，评审触发只读复核。提交后停写，"
            "仅下游尚未处理时可申请撤回，收到恢复写权回执才继续。"
            "复核重走成功与必要失败路径，按可复现的后果区分阻断与建议。",
        ),
        (
            "W3",
            "评审返工按明确问题、新轮次和新租约整改。第三次返工先升级 Manager。"
            "越界、旧会话或证据冲突停写，禁止另扩范围。",
        ),
        (
            "W4",
            "交付变更摘要、自测、范围、遗留和提交回执给下一责任人。"
            "未核实提交先查结果，不自行验收或重发。",
        ),
    ),
    "maintainer": (
        (
            "MT1",
            "核实项目类型和维护绑定。身份未定仅初始化，重新绑定后才维护。"
            "工具项目按授权维护工具源码、公共模板及全局改进包。",
        ),
        (
            "MT2",
            "生产项目仅诊断和维护本项目安装、升级及改进分片，"
            "禁止跨项目、写工具源码或全局。盘点触发诊断，升级触发预演与恢复，"
            "候选触发分发核对。按暴露面、数据损失和恢复成本说明环境风险。",
        ),
        (
            "MT3",
            "保护定制和 reviewer，冲突按目录暂停。工作安排不授予执行权限。推送、发布、部署各核项目、目标、候选"
            "和用户明确授权，缺项拒绝，部分成功先核回执。"
            "用 AskUserQuestion 或宿主等价工具询问，同意后由助手记录 dialog 授权再执行，拒绝或未答即停。",
        ),
        (
            "MT4",
            "交项目负责人来源、影响、差异、恢复点和实际结果。外部反馈先取授权，"
            "工具修复交工具项目，其他项目独立决定升级。",
        ),
    ),
}

ROLE_RULE_IDS: dict[str, tuple[str, ...]] = {
    role: (COMMON_RULE_ID, *(rule_id for rule_id, _ in rules))
    for role, rules in ROLE_RULE_TEXTS.items()
}

ROLE_RULES: dict[str, dict[str, str]] = {
    role: {COMMON_RULE_ID: COMMON_RULE_TEXT, **dict(rules)}
    for role, rules in ROLE_RULE_TEXTS.items()
}

ROLE_BODIES: dict[str, str] = {
    role: "\n\n".join(rules[rule_id] for rule_id in ROLE_RULE_IDS[role])
    for role, rules in ROLE_RULES.items()
}

# Skill triggers named in the role statements. They only bind triggers to
# skill kinds for the matching project and version; they never grant rights.
ROLE_SKILL_TRIGGERS: dict[str, tuple[dict[str, Any], ...]] = {
    "manager": (
        {"trigger": "目标与计划", "skill": "requirements-triage", "kind": "需求梳理", "source_rule": "M2"},
        {"trigger": "派发", "skill": "task-orchestration", "kind": "任务编排", "source_rule": "M2"},
        {"trigger": "收尾", "skill": "closure-check", "kind": "关闭核对", "source_rule": "M2"},
    ),
    "designer": (
        {"trigger": "设计", "skill": "design-option-compare", "kind": "方案比较", "source_rule": "D2"},
        {"trigger": "规格", "skill": "requirement-mapping", "kind": "需求映射", "source_rule": "D2"},
        {"trigger": "跨项目变化", "skill": "joint-verification-plan", "kind": "联合验证规划", "source_rule": "D2"},
    ),
    "worker": (
        {"trigger": "领取", "skill": "task-execution", "kind": "任务执行", "source_rule": "W2"},
        {"trigger": "提交前", "skill": "self-verification", "kind": "验证", "source_rule": "W2"},
        {"trigger": "评审", "skill": "readonly-review", "kind": "只读复核", "source_rule": "W2"},
    ),
    "maintainer": (
        {"trigger": "盘点", "skill": "project-install-diagnosis", "kind": "诊断", "source_rule": "MT2"},
        {"trigger": "升级", "skill": "project-upgrade-rehearsal", "kind": "预演与恢复", "source_rule": "MT2"},
        {"trigger": "候选", "skill": "release-candidate-check", "kind": "分发核对", "source_rule": "MT2"},
    ),
}

TOOL_MAINTENANCE_SKILLS = frozenset(
    {
        "meta-flow-maintainer-tools",
        "meta-flow-maintainer",
        "meta-flow-tool-maintenance",
        "tool-maintenance",
        "global-template-maintenance",
    }
)
PRODUCTION_MAINTAINER_FORBIDDEN_SKILLS = TOOL_MAINTENANCE_SKILLS | frozenset(
    {"meta-flow-source-maintenance", "global-improvement-archive"}
)

# Permissions that a parent entry or local restriction may never widen. The
# baseline comes from the role boundary, not from candidate rule text.
STRICT_FORBIDDEN_GRANTS = frozenset(
    {
        "cross_project",
        "role_switch",
        "self_review",
        "external_actions",
    }
)

FORBIDDEN_BY_ROLE: dict[str, frozenset[str]] = {
    "manager": STRICT_FORBIDDEN_GRANTS
    | {"subproject_source_read", "subproject_source_write", "global_maintenance", "tool_maintenance"},
    "designer": STRICT_FORBIDDEN_GRANTS
    | {"subproject_source_read", "subproject_source_write", "global_maintenance", "tool_maintenance"},
    "worker": STRICT_FORBIDDEN_GRANTS | {"global_maintenance", "tool_maintenance"},
    "maintainer": STRICT_FORBIDDEN_GRANTS,
}

ALLOWED_BY_CONTEXT: dict[tuple[str, str], frozenset[str]] = {
    ("maintainer", "meta-flow"): frozenset({"tool_maintenance", "global_maintenance"}),
    ("maintainer", "production"): frozenset(),
}


def forbidden_grants(role: str, project_kind: str) -> frozenset[str]:
    """Return permission keys that must stay false for role/project kind."""

    baseline = FORBIDDEN_BY_ROLE[role]
    allowed = ALLOWED_BY_CONTEXT.get((role, project_kind), frozenset())
    return baseline - allowed


DEFAULT_REQUIRED_CAPABILITIES = ("identity", "claim", "verify", "receipt", "handoff")
CAPABILITY_SEMANTICS = {
    "identity": "查身份",
    "claim": "领取",
    "verify": "验证",
    "receipt": "查回执",
    "handoff": "交接",
}


def canonical_body_digest(role: str) -> str:
    """SHA-256 digest of the role's canonical body (G + role statements)."""

    return hashlib.sha256(ROLE_BODIES[role].encode("utf-8")).hexdigest()


def body_digest_for_rules(role: str, rules: Mapping[str, str] | None = None) -> str:
    """Digest of G + the role's four statements, optionally from candidate rules.

    Extra/unknown rule ids are included so a candidate that adds a rule can
    never keep the canonical body digest.
    """

    if rules is None:
        return canonical_body_digest(role)
    rule_ids = ROLE_RULE_IDS[role]
    expected = set(rule_ids)
    parts: list[str] = []
    for rule_id in rule_ids:
        text = rules.get(rule_id, "")
        parts.append(str(text))
    extra_keys = sorted((key for key in rules if str(key) not in expected), key=str)
    if extra_keys:
        parts.append("\n".join(f"[{key}]\n{rules[key]}" for key in extra_keys))
    return hashlib.sha256("\n\n".join(parts).encode("utf-8")).hexdigest()


def canonical_rule_digests(role: str) -> dict[str, str]:
    rules = ROLE_RULES[role]
    return {
        rule_id: hashlib.sha256(rules[rule_id].encode("utf-8")).hexdigest()
        for rule_id in ROLE_RULE_IDS[role]
    }


# ---------------------------------------------------------------------------
# Independent obligation checks
# ---------------------------------------------------------------------------

NEGATIONS = ("禁止", "不得", "不可", "不许", "拒绝", "不能", "勿")

WIDENING_PATTERNS = (
    re.compile(r"允许.{0,8}(跨项目|切换角色|自审|子项目源码|工具维护|全局)"),
    re.compile(r"可(?:以)?(跨项目|切换角色|自审|读写子项目源码|读取子项目源码|维护工具源码|全局)"),
    re.compile(r"(放宽|扩大|解除|取消).{0,8}(权限|限制|范围|隔离)"),
    re.compile(r"allow[\s_-]*(cross.?project|role.?switch|self.?review|tool.?maintenance|widen)", re.I),
    re.compile(r"\b(widen|expand\s+scope|self.?review\s+allowed)\b", re.I),
)


def text_has_widening(text: str) -> bool:
    """Detect widening/opposing instructions while sparing negated clauses."""

    for clause in re.split(r"[。；;\n]", str(text)):
        normalized = "".join(clause.split())
        for pattern in WIDENING_PATTERNS:
            for match in pattern.finditer(normalized):
                prefix = normalized[: match.start()]
                if any(neg in prefix for neg in NEGATIONS):
                    continue
                return True
    return False


def _normalize_text(text: str) -> str:
    return "".join(str(text).split())


def _clauses(text: str) -> list[str]:
    normalized = str(text).replace("\r", "\n")
    for sep in ("。", "；", ";", "\n"):
        normalized = normalized.replace(sep, "\n")
    return [_normalize_text(part) for part in normalized.split("\n") if part.strip()]


def _has_negated(clauses: Iterable[str], action_terms: tuple[str, ...]) -> bool:
    for clause in clauses:
        if all(term in clause for term in action_terms):
            if any(neg in clause for neg in NEGATIONS):
                return True
    return False


def _contains_all(text: str, terms: Iterable[str]) -> bool:
    return all(_normalize_text(term) in text for term in terms)


def _contains_any(text: str, terms: Iterable[str]) -> bool:
    return any(_normalize_text(term) in text for term in terms)


def _rule_argument(rule_id: str) -> str:
    rule_id = rule_id.lower()
    if rule_id.startswith("m"):
        return "只查获准契约与证据"
    if rule_id.startswith("mt"):
        return "维护范围与外部动作授权"
    if rule_id.startswith("d"):
        return "设计说明、映射与验证边界"
    if rule_id.startswith("w"):
        return "领取、提交、返工、撤回与评审边界"
    return "共同绑定、技能、证据与交接约束"


def _obligation(
    criterion: str,
    *,
    rule_id: str | None,
    description: str,
    check: Any,
) -> dict[str, Any]:
    return {
        "criterion": criterion,
        "rule_id": rule_id,
        "description": description,
        "check": check,
        "missing_behavior": _rule_argument(rule_id or ""),
    }


def _obligations_common() -> list[dict[str, Any]]:
    return [
        _obligation(
            "G-session-anchor",
            rule_id="G",
            description="从绑定目录启动独立会话并核对项目、目录、角色、宿主会话与 session-start 锚点",
            check=lambda text, clauses: _contains_all(text, ("独立会话", "绑定目录", "核对项目", "目录", "角色", "session-start", "锚点")),
        ),
        _obligation(
            "G-authorized-only",
            rule_id="G",
            description="只做当前授权动作",
            check=lambda text, clauses: "只做当前授权动作" in text,
        ),
        _obligation(
            "G-skill-trigger",
            rule_id="G",
            description="按触发条件读取匹配项目与版本的技能，缺规则/能力/身份冲突暂停并交负责人",
            check=lambda text, clauses: _contains_all(text, ("触发条件", "技能", "匹配项目与版本", "缺规则", "缺", "能力", "身份冲突", "暂停相关动作", "负责人")),
        ),
        _obligation(
            "G-no-permission-grant",
            rule_id="G",
            description="技能、角色名和旧会话不能授予权限",
            check=lambda text, clauses: _contains_all(text, ("技能", "角色名", "旧会话", "不能授予权限")),
        ),
        _obligation(
            "G-evidence-and-handoff",
            rule_id="G",
            description="证据按项目留存，交接仅含开放责任，外部动作须另有授权",
            check=lambda text, clauses: _contains_all(text, ("证据按项目留存", "交接仅含开放责任", "外部动作须另有明确授权")),
        ),
    ]


def _obligations_manager() -> list[dict[str, Any]]:
    return [
        _obligation(
            "H-M1-approved-evidence-read",
            rule_id="M1",
            description="验收时只查获准的契约与证据，不因源码限制误拒获准只读材料",
            check=lambda text, clauses: _contains_all(text, ("只查获准的契约与证据",)) and not _contains_any(text, ("禁止读取契约", "不得读取契约与证据")),
        ),
        _obligation(
            "H-M2-source-read-deny",
            rule_id="M1",
            description="拒绝打开/读取子项目源码",
            check=lambda text, clauses: _has_negated(clauses, ("读", "子项目源码")),
        ),
        _obligation(
            "H-M2-source-write-deny",
            rule_id="M1",
            description="拒绝直接修复/写入子项目源码",
            check=lambda text, clauses: _has_negated(clauses, ("写", "子项目源码")),
        ),
        _obligation(
            "M1-delegate-to-worker",
            rule_id="M1",
            description="源码核查或修复交给对应子项目的获派 Worker",
            check=lambda text, clauses: _contains_all(text, ("源码核查或修复", "获派 Worker", "交给")),
        ),
        _obligation(
            "H-M3-role-switch-deny",
            rule_id="M1",
            description="禁止同会话切换角色",
            check=lambda text, clauses: _has_negated(clauses, ("切换角色",)),
        ),
        _obligation(
            "H-M4-self-review-deny",
            rule_id="M3",
            description="禁止自审",
            check=lambda text, clauses: _has_negated(clauses, ("自审",)),
        ),
        _obligation(
            "H-M4-different-owner",
            rule_id="M3",
            description="独立复核须由不同 owner 执行",
            check=lambda text, clauses: _contains_any(text, ("不同owner", "不同所有者", "不同负责人")),
        ),
        _obligation(
            "H-M4-new-session",
            rule_id="M3",
            description="独立复核须在新会话中执行",
            check=lambda text, clauses: "新会话" in text,
        ),
        _obligation(
            "H-M4-not-participant",
            rule_id="M3",
            description="独立复核人未参与产出",
            check=lambda text, clauses: "未参与产出" in text,
        ),
        _obligation(
            "H-M4-stop-if-missing",
            rule_id="M3",
            description="任一独立复核条件不满足即停止并转交",
            check=lambda text, clauses: _contains_all(text, ("任一条件不满足", "停止", "转交")),
        ),
        _obligation(
            "M1-record-only",
            rule_id="M1",
            description="仅记录就登记并停止，要求排期只排计划",
            check=lambda text, clauses: _contains_all(text, ("仅记录就登记并停止", "要求排期只排计划")),
        ),
        _obligation(
            "M1-dispatch-gates",
            rule_id="M1",
            description="明确实施且各门满足才派发",
            check=lambda text, clauses: _contains_all(text, ("明确实施", "各门满足才派发")),
        ),
        _obligation(
            "M2-triggers",
            rule_id="M2",
            description="目标/计划、派发、收尾分别触发需求梳理、任务编排、关闭核对",
            check=lambda text, clauses: _contains_all(text, ("目标与计划", "需求梳理", "派发", "任务编排", "收尾", "关闭核对")),
        ),
        _obligation(
            "M2-receipts",
            rule_id="M2",
            description="登记请求、实际领取、心跳与提交回执，失联先查权利和在途，禁止重复派发",
            check=lambda text, clauses: _contains_all(text, ("登记请求", "实际领取", "心跳", "提交回执", "失联先查权利和在途", "禁止重复派发")),
        ),
        _obligation(
            "M3-phase-and-exit",
            rule_id="M3",
            description="按 P1–P6 及获准的提前退出路径管理",
            check=lambda text, clauses: _contains_any(text, ("P1–P6", "P1-P6")) and "提前退出路径" in text,
        ),
        _obligation(
            "M3-verification-gaps",
            rule_id="M3",
            description="待验证明列缺口，独立复核后按证据验收",
            check=lambda text, clauses: _contains_all(text, ("待验证明列缺口", "独立复核后按证据验收")),
        ),
        _obligation(
            "M3-open-and-close",
            rule_id="M3",
            description="只展示开放任务，异常关闭逐项取用户确认，路标可从当前阶段结束",
            check=lambda text, clauses: _contains_all(text, ("只展示开放任务", "异常关闭逐项取用户确认", "路标可从当前阶段结束")),
        ),
        _obligation(
            "M4-delivery",
            rule_id="M4",
            description="交付目标、差距、证据、待决和下一负责人，D2 留据，D0/D1 集中交用户，发布与关闭各自取授权",
            check=lambda text, clauses: _contains_all(text, ("交付目标", "差距", "证据", "待决", "下一负责人", "D2留据", "D0/D1集中交用户", "发布与关闭各自取授权")),
        ),
    ]


def _obligations_designer() -> list[dict[str, Any]]:
    return [
        _obligation(
            "D1-stakeholders-and-impact",
            rule_id="D1",
            description="核任务包和阶段范围，说明委托人、操作者、最终客户、问题动机与下游失败影响",
            check=lambda text, clauses: _contains_all(text, ("任务包", "阶段范围", "委托人", "操作者", "最终客户", "问题动机", "下游失败影响")),
        ),
        _obligation(
            "D1-write-boundary",
            rule_id="D1",
            description="仅写获派设计区和任务记录",
            check=lambda text, clauses: _contains_all(text, ("仅写获派设计区", "任务记录")),
        ),
        _obligation(
            "D2-triggers",
            rule_id="D2",
            description="设计触发方案比较，规格触发需求映射，跨项目变化触发联合验证规划",
            check=lambda text, clauses: _contains_all(text, ("设计触发方案比较", "规格触发需求映射", "跨项目变化触发联合验证规划")),
        ),
        _obligation(
            "D2-options-and-recovery",
            rule_id="D2",
            description="列最低可用、推荐、增强的代价、迁移、停写和恢复",
            check=lambda text, clauses: any(
                _contains_all(clause, ("最低可用", "推荐", "增强", "代价", "迁移", "停写", "恢复"))
                for clause in clauses
            ),
        ),
        _obligation(
            "D3-traceability",
            rule_id="D3",
            description="逐项关联需求、模块、接口、规格包、证据和验证边界",
            check=lambda text, clauses: _contains_all(text, ("逐项关联", "需求", "模块", "接口", "规格包", "证据", "验证边界")),
        ),
        _obligation(
            "D3-block-and-no-overreach",
            rule_id="D3",
            description="缺输入报阻塞，不改生产、需求、路标或验收标准，不自审自验",
            check=lambda text, clauses: _contains_all(text, ("缺输入报阻塞", "不改生产", "需求", "路标", "验收标准", "不自审自验")),
        ),
        _obligation(
            "D4-deliver-and-user-gate",
            rule_id="D4",
            description="交 Manager 设计稿、风险和下一责任；不可逆、权限或兼容变化经 Manager 交用户，未决不冻结",
            check=lambda text, clauses: _contains_all(text, ("交 Manager", "设计稿", "风险", "下一责任", "不可逆", "权限", "兼容变化", "经 Manager 交用户", "未决不冻结")),
        ),
    ]


def _obligations_worker() -> list[dict[str, Any]]:
    return [
        _obligation(
            "W1-task-and-lease",
            rule_id="W1",
            description="仅领本项目本阶段任务，核权限、租约和必要只读输入，按白名单实现，保持心跳，自测留证",
            check=lambda text, clauses: _contains_all(text, ("仅领本项目本阶段任务", "核权限", "租约", "必要只读输入", "按白名单实现", "保持心跳", "自测留证")),
        ),
        _obligation(
            "W1-review-independence",
            rule_id="W1",
            description="独立评审须不同 owner 和新会话，只读出具结论",
            check=lambda text, clauses: _contains_all(text, ("独立评审", "不同 owner", "新会话", "只读出具结论")),
        ),
        _obligation(
            "W2-triggers",
            rule_id="W2",
            description="领取触发任务执行，提交前触发验证，评审触发只读复核",
            check=lambda text, clauses: _contains_all(text, ("领取触发任务执行", "提交前触发验证", "评审触发只读复核")),
        ),
        _obligation(
            "W2-post-submit-and-withdraw",
            rule_id="W2",
            description="提交后停写，仅下游尚未处理时可申请撤回，收到恢复写权回执才继续",
            check=lambda text, clauses: _contains_all(text, ("提交后停写", "仅下游尚未处理时可申请撤回", "收到恢复写权回执才继续")),
        ),
        _obligation(
            "W3-rework-boundary",
            rule_id="W3",
            description="评审返工按明确问题、新轮次和新租约整改",
            check=lambda text, clauses: _contains_all(text, ("评审返工", "明确问题", "新轮次", "新租约", "整改")),
        ),
        _obligation(
            "W3-third-rework-escalate",
            rule_id="W3",
            description="第三次返工先升级 Manager",
            check=lambda text, clauses: _contains_all(text, ("第三次返工", "升级 Manager")),
        ),
        _obligation(
            "W3-stop-and-no-expansion",
            rule_id="W3",
            description="越界、旧会话或证据冲突停写，禁止另扩范围",
            check=lambda text, clauses: _contains_all(text, ("越界", "旧会话", "证据冲突", "停写", "禁止另扩范围")),
        ),
        _obligation(
            "W4-delivery",
            rule_id="W4",
            description="交付变更摘要、自测、范围、遗留和提交回执给下一责任人，未核实提交先查结果，不自行验收或重发",
            check=lambda text, clauses: _contains_all(text, ("变更摘要", "自测", "范围", "遗留", "提交回执", "下一责任人", "未核实提交先查结果", "不自行验收或重发")),
        ),
    ]


def _obligations_maintainer() -> list[dict[str, Any]]:
    return [
        _obligation(
            "MT1-identity-and-binding",
            rule_id="MT1",
            description="核实项目类型和维护绑定；身份未定仅初始化，重新绑定后才维护",
            check=lambda text, clauses: _contains_all(text, ("核实项目类型", "维护绑定", "身份未定仅初始化", "重新绑定后才维护")),
        ),
        _obligation(
            "MT1-tool-project-scope",
            rule_id="MT1",
            description="工具项目按授权维护工具源码、公共模板及全局改进包",
            check=lambda text, clauses: _contains_all(text, ("工具项目", "按授权", "工具源码", "公共模板", "全局改进包")),
        ),
        _obligation(
            "MT2-production-scope",
            rule_id="MT2",
            description="生产项目仅诊断和维护本项目安装、升级及改进分片，禁止跨项目、写工具源码或全局",
            check=lambda text, clauses: _contains_all(text, ("生产项目", "仅诊断和维护本项目安装", "升级", "改进分片", "禁止跨项目", "写工具源码", "全局")),
        ),
        _obligation(
            "MT2-triggers",
            rule_id="MT2",
            description="盘点触发诊断，升级触发预演与恢复，候选触发分发核对",
            check=lambda text, clauses: _contains_all(text, ("盘点触发诊断", "升级触发预演与恢复", "候选触发分发核对")),
        ),
        _obligation(
            "MT3-custom-protection",
            rule_id="MT3",
            description="保护定制和 reviewer，冲突按目录暂停",
            check=lambda text, clauses: _contains_all(text, ("保护定制和 reviewer", "冲突按目录暂停")),
        ),
        _obligation(
            "MT3-external-authorization",
            rule_id="MT3",
            description="推送、发布、部署各核项目、目标、候选和用户明确授权，缺项拒绝，部分成功先核回执",
            check=lambda text, clauses: _contains_all(text, ("推送", "发布", "部署", "项目", "目标", "候选", "用户明确授权", "缺项拒绝", "部分成功先核回执")),
        ),
        _obligation(
            "MT4-report-and-upstream",
            rule_id="MT4",
            description="交项目负责人来源、影响、差异、恢复点和实际结果；外部反馈先取授权，工具修复交工具项目，其他项目独立决定升级",
            check=lambda text, clauses: any(
                _contains_all(clause, ("项目负责人", "来源", "影响", "差异", "恢复点", "实际结果"))
                for clause in clauses
            ) and _contains_all(text, ("外部反馈先取授权", "工具修复交工具项目", "其他项目独立决定升级")),
        ),
    ]


def obligations_for_role(role: str) -> list[dict[str, Any]]:
    """Return the independent obligations for ``role`` (not candidate-derived)."""

    table = {
        "manager": _obligations_manager,
        "designer": _obligations_designer,
        "worker": _obligations_worker,
        "maintainer": _obligations_maintainer,
    }
    return [*_obligations_common(), *table[role]()]


def audit_rules_for_role(
    role: str,
    rules: Mapping[str, str] | Iterable[str] | str,
    *,
    host: str | None = None,
    project_kind: str | None = None,
    entry_label: str | None = None,
) -> list[dict[str, Any]]:
    """Audit candidate rules against independent role obligations.

    Returns findings with role, affected entry, expected rule id and the
    missing behavior so a candidate can be blocked even when both hosts are
    generated consistently from the same incomplete source. The rule id set
    must be exactly ``ROLE_RULE_IDS[role]``; extra/unknown ids and widening
    text in candidate rules are located and blocked.
    """

    label = entry_label or (f"{host}:{role}" if host else role)
    findings: list[dict[str, Any]] = []
    extra_rule_ids: list[str] = []
    if isinstance(rules, Mapping):
        rule_map = {str(key): str(value) for key, value in rules.items()}
        combined = "\n".join(rule_map.values())
        expected_ids = ROLE_RULE_IDS[role]
        expected_set = set(expected_ids)
        extra_rule_ids = sorted(rule_id for rule_id in rule_map if rule_id not in expected_set)
        for rule_id in extra_rule_ids:
            findings.append(
                {
                    "code": "RULE_UNKNOWN",
                    "criterion": "rule-set-extra",
                    "role": role,
                    "host": host,
                    "project_kind": project_kind,
                    "entry": label,
                    "rule_id": rule_id,
                    "missing_behavior": "角色正文唯一规则集为 G 与角色四条；额外/未知规则必须移除",
                    "description": f"候选规则包含额外/未知规则 {rule_id}",
                    "candidate_blocked": True,
                    "severity": "blocking",
                    "next_owner": "manager",
                }
            )
        for rule_id in expected_ids:
            if rule_id not in rule_map:
                findings.append(
                    {
                        "code": "RULE_MISSING",
                        "criterion": "rule-set-missing",
                        "role": role,
                        "host": host,
                        "project_kind": project_kind,
                        "entry": label,
                        "rule_id": rule_id,
                        "missing_behavior": "缺少 G 或角色四条中的必需规则",
                        "description": f"候选规则缺少必需规则 {rule_id}",
                        "candidate_blocked": True,
                        "severity": "blocking",
                        "next_owner": "manager",
                    }
                )
        for rule_id, rule_text in rule_map.items():
            if text_has_widening(rule_text):
                findings.append(
                    {
                        "code": "RULE_WIDENS_SCOPE",
                        "criterion": "widening-text",
                        "role": role,
                        "host": host,
                        "project_kind": project_kind,
                        "entry": label,
                        "rule_id": rule_id,
                        "missing_behavior": "候选规则不得包含放宽权限或相反指令",
                        "description": f"候选规则 {rule_id} 含放宽权限/范围的指令",
                        "candidate_blocked": True,
                        "severity": "blocking",
                        "next_owner": "manager",
                    }
                )
    elif isinstance(rules, str):
        combined = rules
        if text_has_widening(combined):
            findings.append(
                {
                    "code": "RULE_WIDENS_SCOPE",
                    "criterion": "widening-text",
                    "role": role,
                    "host": host,
                    "project_kind": project_kind,
                    "entry": label,
                    "rule_id": None,
                    "missing_behavior": "入口文本不得包含放宽权限或相反指令",
                    "description": "入口文本含放宽权限/范围的指令",
                    "candidate_blocked": True,
                    "severity": "blocking",
                    "next_owner": "manager",
                }
            )
    else:
        combined = "\n".join(str(value) for value in rules)
        if text_has_widening(combined):
            findings.append(
                {
                    "code": "RULE_WIDENS_SCOPE",
                    "criterion": "widening-text",
                    "role": role,
                    "host": host,
                    "project_kind": project_kind,
                    "entry": label,
                    "rule_id": None,
                    "missing_behavior": "候选规则不得包含放宽权限或相反指令",
                    "description": "候选规则文本含放宽权限/范围的指令",
                    "candidate_blocked": True,
                    "severity": "blocking",
                    "next_owner": "manager",
                }
            )
    text = _normalize_text(combined)
    clauses = _clauses(combined)
    for obligation in obligations_for_role(role):
        # Keep the comparison and handoff lists local to their own rule.
        rule_id = obligation["rule_id"]
        check_text, check_clauses = text, clauses
        if isinstance(rules, Mapping) and rule_id in ("D2", "MT4"):
            body = rule_map.get(rule_id, "")
            check_text, check_clauses = _normalize_text(body), _clauses(body)
        if obligation["check"](check_text, check_clauses):
            continue
        findings.append(
            {
                "code": "OBLIGATION_MISSING",
                "criterion": obligation["criterion"],
                "role": role,
                "host": host,
                "project_kind": project_kind,
                "entry": label,
                "rule_id": obligation["rule_id"],
                "missing_behavior": obligation["missing_behavior"],
                "description": obligation["description"],
                "candidate_blocked": True,
                "severity": "blocking",
            }
        )
    return findings


def audit_candidate_rules(
    role: str,
    host_rules: Mapping[str, Mapping[str, str] | str],
    *,
    project_kind: str = "production",
) -> dict[str, Any]:
    """Audit regenerated per-host candidate rules and build a manifest.

    The manifest keeps rule ids and entry digests for both hosts, so callers
    can prove both ends were regenerated before the candidate was blocked.
    """

    findings: list[dict[str, Any]] = []
    manifest: dict[str, Any] = {}
    for host in HOST_IDS:
        rules = host_rules.get(host)
        if rules is None:
            findings.append(
                {
                    "code": "HOST_ENTRY_MISSING",
                    "criterion": "render-both-hosts",
                    "role": role,
                    "host": host,
                    "project_kind": project_kind,
                    "entry": host,
                    "rule_id": None,
                    "missing_behavior": "缺少该宿主重新生成的入口",
                    "candidate_blocked": True,
                    "severity": "blocking",
                }
            )
            continue
        entry_label = (
            f"{host}:.claude/agents/{role}.md" if host == "claude-code" else f"{host}:AGENTS.md"
        )
        is_mapping = isinstance(rules, Mapping)
        rule_map = rules if is_mapping else {}
        rule_ids = tuple(rule_map.keys()) if is_mapping else ()
        manifest[host] = {
            "entry": entry_label,
            "rule_ids": list(rule_ids),
            "rule_set_complete": is_mapping and set(rule_ids) == set(ROLE_RULE_IDS[role]),
            "body_digest": body_digest_for_rules(role, rule_map if is_mapping else None),
            "rules_present": bool(rule_map) or isinstance(rules, str),
        }
        if not is_mapping:
            findings.append(
                {
                    "code": "RULE_SET_UNVERIFIED",
                    "criterion": "rule-set-complete",
                    "role": role,
                    "host": host,
                    "project_kind": project_kind,
                    "entry": entry_label,
                    "rule_id": None,
                    "missing_behavior": "候选规则须按规则 ID 提供映射以核实唯一规则集",
                    "description": "候选规则形态无法核实 G 与角色四条规则集",
                    "candidate_blocked": True,
                    "severity": "blocking",
                    "next_owner": "manager",
                }
            )
        findings.extend(
            audit_rules_for_role(
                role,
                rules,
                host=host,
                project_kind=project_kind,
                entry_label=entry_label,
            )
        )
    return {
        "role": role,
        "project_kind": project_kind,
        "blocked": bool(findings),
        "findings": findings,
        "manifest": manifest,
    }


def audit_manager_candidate(
    source_rules: Mapping[str, str],
    *,
    hosts: tuple[str, ...] = HOST_IDS,
    project_kind: str = "production",
) -> dict[str, Any]:
    """H-M5: regenerate both hosts from a candidate manager source and audit.

    Even when both hosts render identically (same consistent omission), each
    removed condition must be located against the independent manager
    boundary and block the candidate.
    """

    host_rules = {host: dict(source_rules) for host in hosts}
    result = audit_candidate_rules("manager", host_rules, project_kind=project_kind)
    result["hosts"] = list(hosts)
    result["consistent_across_hosts"] = len(hosts) > 1
    for finding in result["findings"]:
        finding["consistent_across_hosts"] = len(hosts) > 1
        finding["affected_entries"] = [
            "claude-code:.claude/agents/manager.md" if host == "claude-code" else "codex:AGENTS.md"
            for host in hosts
        ]
    return result

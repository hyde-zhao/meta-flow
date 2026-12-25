"""Audience-aware rendering of goal views, gaps, open items and decisions.

Ordering rule: open-set intersection and audience filter run BEFORE any
query, count, pagination or delivery. Closed tasks and closed identifiers are
never rendered for user-facing audiences (CHG-0040, SPEC-R5-VIEW).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from .models import (
    CAP_AUDIT,
    CAP_TECHNICAL,
    DecisionRecord,
    Goal,
    Viewer,
    ViewSource,
)
from .util import digest_of

ROLE_LABELS = {
    "maintainer": "维护者",
    "author": "作者",
    "manager": "Manager",
    "designer": "设计者",
    "worker": "执行者",
    "reviewer": "评审者",
    "user": "用户",
    "customer": "客户",
    "auditor": "审计者",
}

GAP_KIND_LABELS = {
    "conflict": "conflict_review",
    "missing_evidence": "evidence_gap",
    "rework": "rework",
    "overdue": "overdue_handling",
    "dependency": "dependency_gap",
}

# Customer-facing safe defaults: never fall back to internal titles/messages.
CUSTOMER_FALLBACK_SUMMARY = "相关进展待确认"
CUSTOMER_FALLBACK_MESSAGE = "相关事项待确认"
CUSTOMER_FALLBACK_IMPACT = "影响待评估"
CUSTOMER_FALLBACK_OUTCOME = "成果待确认"


def role_label(role: str) -> str:
    return ROLE_LABELS.get(role, role or "未指定")


def evidence_alias_for(source: ViewSource, evidence_id: str) -> str:
    return next(iter(source.evidence_aliases((evidence_id,))), "")


def _is_customer(audience: str) -> bool:
    return audience == "customer"


def _is_audit(viewer: Viewer, audience: str) -> bool:
    return audience == "internal_audit" and viewer.internal_audit and CAP_AUDIT in viewer.capabilities


def goal_visible(goal: Goal, audience: str) -> bool:
    """Customer goals are visible only when a redacted summary is present."""

    if not goal.audience_visible:
        return False
    if _is_customer(audience) and not str(goal.customer_summary or "").strip():
        return False
    return True


def task_customer_visible(task: Any) -> bool:
    """Customer-visible tasks must carry a redacted customer summary."""

    return bool(task.customer_visible and str(task.customer_summary or "").strip())


def _goal_visible(goal: Goal, audience: str) -> bool:
    return goal_visible(goal, audience)


def render_goal_entry(
    goal_result: Mapping[str, Any],
    goal: Goal,
    *,
    source: ViewSource,
    progress: Mapping[str, Any],
    audience: str,
    viewer: Viewer,
) -> dict[str, Any]:
    customer = _is_customer(audience)
    technical = CAP_TECHNICAL in viewer.capabilities
    gaps_by_id = {gap["gap_id"]: gap for gap in progress["gaps"]}
    goal_gaps = [gaps_by_id[gid] for gid in goal_result["gap_ids"] if gid in gaps_by_id]
    if customer:
        outcomes = [
            {
                "outcomeAlias": item["outcome_alias"],
                "evidenceAliases": list(item["evidence_aliases"]),
                "applicableVersion": item["applicable_version"],
            }
            for item in goal_result["outcomes"]
        ]
        risks = [
            {
                "impact": record.get("customer_summary") or "交付影响待评估",
                "decisionOwnerRole": role_label(record.get("owner_role", record.get("decision_owner", ""))),
                "nextAction": record.get("next_action", ""),
            }
            for record in goal_result["risks"]
        ]
        return {
            "goalId": goal.goal_id,
            "title": goal.customer_summary,
            "summary": goal.customer_summary,
            "status": goal_result["status"],
            "statusLabel": goal_result["status_label"],
            "achieved": goal_result["achieved"],
            "responsibleRole": role_label(goal.owner_role),
            "outcomes": outcomes,
            "gaps": [
                {
                    "type": gap["type"],
                    "label": gap["label"],
                    "message": gap["customer_message"] or CUSTOMER_FALLBACK_MESSAGE,
                    "responsibleRole": role_label(gap["owner_role"]),
                    "nextAction": gap["next_action"],
                }
                for gap in goal_gaps
            ],
            "risks": risks,
            "evidenceAliases": list(goal_result["evidence_aliases"]),
        }
    capabilities = []
    for cap in goal_result["capabilities"]:
        entry = {
            "capabilityId": cap["capability_id"],
            "title": cap["title"],
            "required": cap["required"],
            "status": cap["status"],
            "statusLabel": cap["status_label"],
            "achieved": cap["achieved"],
            "evidenceAliases": cap["evidence_aliases"],
            "evidenceIds": cap["evidence_ids"] if technical else [],
            "gapIds": cap["gap_ids"],
        }
        if technical:
            entry["openTaskIds"] = list(cap.get("task_ids", []))
        capabilities.append(entry)
    entry = {
        "goalId": goal.goal_id,
        "title": goal.title,
        "description": goal.description,
        "owner": goal.owner,
        "ownerRole": goal.owner_role,
        "status": goal_result["status"],
        "statusLabel": goal_result["status_label"],
        "achieved": goal_result["achieved"],
        "capabilities": capabilities,
        "gapIds": list(goal_result["gap_ids"]),
        "risks": [
            {
                "overdueId": record["overdue_id"],
                "decisionOwner": record["decision_owner"],
                "ownerRole": record["owner_role"],
                "impact": record["impact"],
                "nextAction": record["next_action"],
                "affectedDecisionIds": record.get("affected_decision_ids", []),
            }
            for record in goal_result["risks"]
        ],
        "outcomes": [
            _goal_outcome_entry(item, audit=_is_audit(viewer, audience), technical=technical)
            for item in goal_result["outcomes"]
        ],
        "evidenceAliases": list(goal_result["evidence_aliases"]),
        "evidenceIds": list(goal_result["evidence_ids"]) if technical else [],
    }
    return entry


def _goal_outcome_entry(
    item: Mapping[str, Any], *, audit: bool, technical: bool
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "outcomeAlias": item["outcome_alias"],
        "applicableVersion": item["applicable_version"],
        "verifiedAt": item["verified_at"],
        "evidenceAliases": list(item["evidence_aliases"]),
        "evidenceIds": list(item["evidence_ids"]) if technical else [],
    }
    if audit:
        entry["acceptanceId"] = item["acceptance_id"]
    return entry


def render_gap(gap: Mapping[str, Any], *, audience: str) -> dict[str, Any]:
    if _is_customer(audience):
        return {
            "type": gap["type"],
            "label": gap["label"],
            "message": gap["customer_message"] or CUSTOMER_FALLBACK_MESSAGE,
            "responsibleRole": role_label(gap["owner_role"]),
            "nextAction": gap["next_action"],
            "decisionOwnerRole": role_label(gap["decision_owner"]) if gap["decision_owner"] else "",
            "impact": gap["risk"],
        }
    return {
        "gapId": gap["gap_id"],
        "type": gap["type"],
        "label": gap["label"],
        "reason": gap["reason"],
        "targetId": gap["target_id"],
        "goalId": gap["goal_id"],
        "capabilityId": gap["capability_id"],
        "message": gap["message"],
        "owner": gap["owner"],
        "ownerRole": gap["owner_role"],
        "nextAction": gap["next_action"],
        "decisionOwner": gap["decision_owner"],
        "risk": gap["risk"],
        "affectedDecisionIds": list(gap["affected_decision_ids"]),
        "evidenceIds": list(gap["evidence_ids"]),
        "conflictVersions": list(gap["conflict_versions"]),
        "reverifyImpact": gap["reverify_impact"],
        "taskIds": list(gap["task_ids"]),
        "overdueId": gap["overdue_id"],
    }


def render_open_items(
    source: ViewSource,
    progress: Mapping[str, Any],
    *,
    audience: str,
    viewer: Viewer,
    online: bool = True,
) -> list[dict[str, Any]]:
    """Open items after open-set + audience filter (tasks + gap actions)."""

    if not online:
        # Offline cannot prove which tasks remain open: show none.
        return []
    customer = _is_customer(audience)
    audit = _is_audit(viewer, audience)
    technical = CAP_TECHNICAL in viewer.capabilities
    items: list[dict[str, Any]] = []
    open_tasks = [task for task in source.tasks if task.is_open()]
    for task in sorted(open_tasks, key=lambda item: item.task_id):
        if customer and not task_customer_visible(task):
            continue
        if audit:
            pass
        elif not task.customer_visible and _is_customer(audience):
            continue
        evidence_refs = source.evidence_aliases(task.evidence_refs)
        unmet = task.unmet_inputs()
        blockers = list(task.blockers)
        for item in unmet:
            blockers.append(f"缺少必要输入 {item.input_id}（{role_label(item.supplement_owner)}补齐后复验）")
        if customer:
            items.append(
                {
                    "itemId": task.task_id,
                    "kind": "task",
                    "title": task.customer_summary,
                    "summary": task.customer_summary,
                    "status": task.result,
                    "responsibleRole": role_label(task.owner_role),
                    "evidenceAliases": evidence_refs,
                    "blockers": len(blockers),
                    "impact": task.customer_summary,
                }
            )
        else:
            entry: dict[str, Any] = {
                "itemId": task.task_id,
                "kind": "task",
                "project": task.project,
                "title": task.title,
                "owner": task.owner,
                "ownerRole": task.owner_role,
                "ownerLabel": f"{role_label(task.owner_role)} {task.owner}".strip(),
                "nextAction": task.next_action,
                "result": task.result,
                "stage": task.stage,
                "round": task.round,
                "rev": task.rev,
                "requirementIds": list(task.requirement_ids),
                "capabilityId": task.capability_id,
                "goalId": task.goal_id,
                "requiredInputs": [
                    {
                        "inputId": item.input_id,
                        "available": item.available,
                        "required": item.required,
                        "supplementOwner": item.supplement_owner,
                        "reverifyMethod": item.reverify_method,
                    }
                    for item in task.required_inputs
                ],
                "blockers": blockers,
                "evidenceAliases": evidence_refs,
                "evidenceIds": list(task.evidence_refs) if technical else [],
                "taskSource": task.task_source,
            }
            if technical:
                entry["scopePaths"] = list(task.scope_paths)
                entry["allowedPaths"] = list(task.allowed_paths)
            items.append(entry)
    # Derived gap actions are open responsibilities (supplement, reconcile, overdue handling)
    open_task_capabilities = {
        str(item.get("capabilityId", "")) for item in items if item.get("kind") == "task"
    }
    open_task_goals = {str(item.get("goalId", "")) for item in items if item.get("kind") == "task"}
    for gap in progress["gaps"]:
        if gap["type"] in {"rework", "dependency"} and (
            (gap["capability_id"] and gap["capability_id"] in open_task_capabilities)
            or (gap["goal_id"] and gap["goal_id"] in open_task_goals)
        ):
            # Open task items already carry that responsibility; avoid duplicates.
            continue
        kind = GAP_KIND_LABELS.get(gap["type"], gap["type"])
        if customer:
            items.append(
                {
                    "itemId": f"action:{gap['type']}:{digest_of(gap['gap_id'])[:10]}",
                    "kind": kind,
                    "title": gap["customer_message"] or CUSTOMER_FALLBACK_MESSAGE,
                    "summary": gap["customer_message"] or CUSTOMER_FALLBACK_MESSAGE,
                    "status": gap["status"],
                    "responsibleRole": role_label(gap["owner_role"]),
                    "nextAction": gap["next_action"],
                    "impact": gap["risk"],
                }
            )
        else:
            items.append(
                {
                    "itemId": f"gap:{gap['gap_id']}",
                    "kind": kind,
                    "title": gap["message"],
                    "owner": gap["owner"],
                    "ownerRole": gap["owner_role"],
                    "ownerLabel": f"{role_label(gap['owner_role'])} {gap['next_action']}".strip(),
                    "nextAction": gap["next_action"],
                    "result": gap["type"],
                    "goalId": gap["goal_id"],
                    "capabilityId": gap["capability_id"],
                    "gapId": gap["gap_id"],
                    "decisionOwner": gap["decision_owner"],
                    "risk": gap["risk"],
                    "affectedDecisionIds": list(gap["affected_decision_ids"]),
                    "evidenceAliases": source.evidence_aliases(gap["evidence_ids"]),
                    "evidenceIds": list(gap["evidence_ids"]) if technical else [],
                    "taskIds": list(gap["task_ids"]),
                }
            )
    return items


def _related_gaps_for_decision(
    decision: DecisionRecord, gaps: Iterable[Mapping[str, Any]]
) -> list[Mapping[str, Any]]:
    result = []
    for gap in gaps:
        if gap["gap_id"] in decision.related_gap_ids:
            result.append(gap)
            continue
        if decision.decision_id in gap["affected_decision_ids"]:
            result.append(gap)
            continue
        if gap["capability_id"] and gap["capability_id"] in decision.related_capability_ids:
            result.append(gap)
            continue
        if gap["goal_id"] and gap["goal_id"] in decision.related_goal_ids:
            result.append(gap)
            continue
    return sorted(result, key=lambda g: (g["priority"], g["gap_id"]))


def render_decisions(
    source: ViewSource,
    progress: Mapping[str, Any],
    *,
    audience: str,
    viewer: Viewer,
    online: bool = True,
) -> list[dict[str, Any]]:
    customer = _is_customer(audience)
    audit = _is_audit(viewer, audience)
    decisions: list[dict[str, Any]] = []
    for decision in sorted(source.decisions, key=lambda item: item.decision_id):
        if not decision.audience_visible:
            continue
        if decision.closed and not audit:
            continue
        if customer and not decision.customer_visible:
            continue
        related = _related_gaps_for_decision(decision, progress["gaps"])
        primary = related[0] if related else None
        status_label = decision.status
        effective_status = decision.status
        if decision.status == "decided":
            status_label = "已决定"
        elif decision.status == "informational":
            status_label = "说明与可选方案"
        elif decision.status == "open":
            status_label = "待决定"
        elif decision.status == "deferred":
            status_label = "暂缓"
        extra: dict[str, Any] = {}
        if primary is not None:
            if primary["type"] == "conflict":
                effective_status = "conflict"
                status_label = "待核对：列可选版本和重验影响"
                extra["conflictVersions"] = list(primary["conflict_versions"])
                extra["reverifyImpact"] = primary["reverify_impact"]
            elif primary["type"] == "missing_evidence":
                effective_status = "deferred"
                status_label = "暂缓依赖决定"
            elif primary["type"] == "overdue":
                effective_status = "overdue_pending"
                status_label = "待处理到期影响"
                extra["risk"] = primary["risk"]
                extra["decisionOwner"] = primary["decision_owner"]
            else:
                status_label = "待差距处理"
        if customer:
            options = [
                {
                    "title": option.title,
                    "impact": option.customer_impact or CUSTOMER_FALLBACK_IMPACT,
                }
                for option in decision.options
                if option.audience_visible
            ]
            selected_title = next(
                (
                    option.title
                    for option in decision.options
                    if option.option_id == decision.selected_option_id and option.audience_visible
                ),
                "",
            )
            decisions.append(
                {
                    "title": decision.title,
                    "question": decision.question,
                    "status": effective_status,
                    "statusLabel": status_label,
                    "currentChoice": selected_title if decision.status in {"decided", "informational"} else "",
                    "options": options,
                    "responsibleRole": role_label(decision.owner_role),
                    "effective": online,
                    "message": primary["customer_message"] if primary else "",
                    "impact": extra.get("risk", ""),
                }
            )
            continue
        options_out = []
        for option in decision.options:
            if not option.audience_visible:
                continue
            options_out.append(
                {
                    "optionId": option.option_id,
                    "title": option.title,
                    "summary": option.summary,
                    "cost": option.cost,
                    "impact": option.impact,
                    "deadline": option.deadline,
                    "alternatives": list(option.alternatives),
                    "risk": option.risk,
                }
            )
        entry: dict[str, Any] = {
            "decisionId": decision.decision_id,
            "title": decision.title,
            "question": decision.question,
            "status": effective_status,
            "statusLabel": status_label,
            "scopeId": decision.scope_id,
            "scopeRev": decision.scope_rev,
            "options": options_out,
            "selectedOptionId": decision.selected_option_id,
            "binding": decision.binding.to_dict() if decision.binding else None,
            "nextOwner": decision.owner,
            "nextOwnerRole": decision.owner_role,
            "relatedGoalIds": list(decision.related_goal_ids),
            "relatedCapabilityIds": list(decision.related_capability_ids),
            "deadline": decision.deadline,
            "note": decision.note,
            "blockedBy": [
                {"gapId": gap["gap_id"], "type": gap["type"], "message": gap["message"]}
                for gap in related
            ],
        }
        entry.update(extra)
        if audit:
            entry["closedReason"] = decision.closed_reason
        decisions.append(entry)
    return decisions


def next_owner(
    open_items: Iterable[Mapping[str, Any]],
    gaps: Iterable[Mapping[str, Any]],
    decisions: Iterable[Mapping[str, Any]],
    *,
    audience: str,
) -> dict[str, Any] | None:
    customer = _is_customer(audience)
    for item in open_items:
        if customer:
            return {
                "role": item.get("responsibleRole", ""),
                "action": item.get("nextAction", ""),
                "target": item.get("title", ""),
            }
        return {
            "owner": item.get("owner", ""),
            "role": item.get("ownerRole", ""),
            "action": item.get("nextAction", ""),
            "target": item.get("title", ""),
        }
    for gap in gaps:
        if customer:
            return {
                "role": gap.get("responsibleRole") or role_label(gap.get("owner_role", "")),
                "action": gap.get("nextAction", gap.get("next_action", "")),
                "target": gap.get("message", ""),
            }
        return {
            "owner": gap.get("owner", ""),
            "role": gap.get("owner_role", ""),
            "action": gap.get("next_action", ""),
            "target": gap.get("message", ""),
        }
    for decision in decisions:
        if decision.get("status") in {"open", "deferred", "conflict", "overdue_pending", "decided"}:
            if customer:
                return {
                    "role": decision.get("responsibleRole", ""),
                    "action": "决定",
                    "target": decision.get("title", ""),
                }
            return {
                "owner": decision.get("nextOwner", ""),
                "role": decision.get("nextOwnerRole", ""),
                "action": "决定",
                "target": decision.get("title", ""),
            }
    return None


def notification_payload(item: Any, audience: str, source: ViewSource) -> dict[str, Any]:
    """Delivery payload for a queued notification revalidated as still open."""

    if audience == "customer":
        message = item.customer_message or CUSTOMER_FALLBACK_MESSAGE
        return {
            "eventId": item.event_id,
            "kind": item.kind,
            "title": message,
            "message": message,
            "impact": item.impact,
            "responsibleRole": role_label(item.owner_role),
            "outcomeAlias": source.display_alias(item.outcome_alias),
        }
    return {
        "eventId": item.event_id,
        "kind": item.kind,
        "title": item.title,
        "message": item.message,
        "taskId": item.task_id,
        "decisionId": item.decision_id,
        "capabilityId": item.capability_id,
        "goalId": item.goal_id,
        "outcomeAlias": source.display_alias(item.outcome_alias),
        "ownerRole": item.owner_role,
        "impact": item.impact,
    }


def render_readable(envelope: Mapping[str, Any]) -> str:
    """Human-readable trial sample: five recall items in one page (N5/V)."""

    lines = ["# 进展与决策（同一快照）", ""]
    lines.append(f"- 水位：generation={envelope.get('generation')} seq={envelope.get('seq')} asOf={envelope.get('asOf')}")
    freshness = envelope.get("freshness") or {}
    lines.append(f"- 新鲜度：{freshness.get('state', '')}")
    lines.append("")
    lines.append("## 目标")
    for goal in envelope.get("goals", []):
        lines.append(f"- {goal.get('title', goal.get('goalId', ''))}：{goal.get('statusLabel', '')}")
    lines.append("")
    lines.append("## 成果")
    outcomes_seen = False
    for goal in envelope.get("goals", []):
        for outcome in goal.get("outcomes", []):
            outcomes_seen = True
            aliases = "、".join(outcome.get("evidenceAliases", [])) or "无"
            lines.append(f"- {goal.get('title', '')}：{outcome.get('outcomeAlias', '')}（凭据 {aliases}）")
    if not outcomes_seen:
        lines.append("- 暂无已核实成果")
    lines.append("")
    lines.append("## 差距")
    gaps = envelope.get("gaps", [])
    if gaps:
        for gap in gaps:
            lines.append(f"- {gap.get('label', gap.get('type', ''))}：{gap.get('message', '')}")
    else:
        lines.append("- 无")
    lines.append("")
    lines.append("## 下一步及责任人")
    owner = envelope.get("nextOwner")
    if owner:
        role_part = owner.get("role") or owner.get("responsibleRole") or ""
        label = f"{role_label(role_part)}：{owner.get('action', '')}（{owner.get('target', '')}）"
        lines.append(f"- {label}")
    elif envelope.get("openItems"):
        first = envelope["openItems"][0]
        lines.append(f"- {first.get('ownerLabel', first.get('responsibleRole', ''))}：{first.get('nextAction', '')}")
    else:
        lines.append("- 无")
    lines.append("")
    lines.append("## 待决定项")
    decisions = envelope.get("decisions", [])
    pending = [item for item in decisions if item.get("status") in {"open", "conflict", "deferred", "overdue_pending", "informational", "decided"}]
    if pending:
        for item in pending:
            options = "、".join(str(o.get("title", "")) for o in item.get("options", []))
            lines.append(f"- {item.get('title', '')}（{item.get('statusLabel', '')}）：{options}")
    else:
        lines.append("- 无")
    return "\n".join(lines) + "\n"

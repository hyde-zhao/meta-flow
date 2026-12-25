"""Goal progress evaluation: capability acceptance, conflicts, gaps and risks.

Rules (SPEC-R5-VIEW):
- Goal -> capability -> increment -> requirement -> acceptance evidence by stable ID.
- A required capability is achieved only when an effective accepted acceptance,
  dependencies and matching (available + verified + digest-matching) evidence agree.
- Priority: conflict (待核对) > missing evidence (待验证) > rework (差距) >
  overdue (交付暂停, risk + decision owner) > dependency gap > pending > achieved.
- Task splitting never adds weight: tasks are linked by stable IDs only.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from .models import (
    Acceptance,
    Capability,
    EvidenceItem,
    Goal,
    OverdueRecord,
    TaskItem,
    ViewSource,
)

STATUS_PRIORITY = {
    "conflict": 1,
    "missing_evidence": 2,
    "rework": 3,
    "overdue": 4,
    "dependency": 5,
    "pending": 6,
    "achieved": 7,
}

STATUS_LABELS = {
    "conflict": "待核对",
    "missing_evidence": "待验证",
    "rework": "差距",
    "overdue": "交付暂停",
    "dependency": "差距",
    "pending": "进行中",
    "achieved": "已达成",
}

CUSTOMER_FALLBACK_GAP_MESSAGE = "相关事项待确认"


def _priority(status: str) -> int:
    return STATUS_PRIORITY.get(status, 99)


def _gap(
    *,
    gap_type: str,
    reason: str,
    target_id: str,
    goal_id: str = "",
    capability_id: str = "",
    message: str = "",
    customer_message: str = "",
    owner: str = "",
    owner_role: str = "",
    next_action: str = "",
    decision_owner: str = "",
    risk: str = "",
    affected_decision_ids: Iterable[str] = (),
    evidence_ids: Iterable[str] = (),
    conflict_versions: Iterable[str] = (),
    reverify_impact: str = "",
    task_ids: Iterable[str] = (),
    overdue_id: str = "",
) -> dict[str, Any]:
    gap_id = f"gap:{gap_type}:{target_id}"
    return {
        "gap_id": gap_id,
        "type": gap_type,
        "status": gap_type,
        "label": STATUS_LABELS.get(gap_type, gap_type),
        "priority": _priority(gap_type),
        "reason": reason,
        "target_id": target_id,
        "goal_id": goal_id,
        "capability_id": capability_id,
        "message": message,
        "customer_message": customer_message or CUSTOMER_FALLBACK_GAP_MESSAGE,
        "owner": owner,
        "owner_role": owner_role or owner,
        "next_action": next_action,
        "decision_owner": decision_owner,
        "risk": risk,
        "affected_decision_ids": sorted({str(d) for d in affected_decision_ids if str(d)}),
        "evidence_ids": sorted({str(e) for e in evidence_ids if str(e)}),
        "conflict_versions": [str(v) for v in conflict_versions],
        "reverify_impact": reverify_impact,
        "task_ids": sorted({str(t) for t in task_ids if str(t)}),
        "overdue_id": overdue_id,
    }


def _linked_acceptances(source: ViewSource, cap: Capability) -> list[Acceptance]:
    result = []
    for acc in source.acceptances:
        if acc.acceptance_id in cap.acceptance_ids or acc.capability_id == cap.capability_id:
            if acc.acceptance_id not in cap.acceptance_ids and cap.capability_id != acc.capability_id:
                continue
            result.append(acc)
    return sorted(result, key=lambda item: item.acceptance_id)


def _effective_acceptances(acceptances: Iterable[Acceptance]) -> list[Acceptance]:
    return sorted(
        (
            acc
            for acc in acceptances
            if acc.effective and acc.decision == "accepted" and acc.applicable_version
        ),
        key=lambda item: item.acceptance_id,
    )


def evidence_matches(
    source: ViewSource, acceptance: Acceptance
) -> tuple[list[str], list[str], list[tuple[str, str, str]]]:
    """Return (matched_ids, missing_ids, mismatches) for an acceptance."""

    evidence_map = source.evidence_map()
    matched: list[str] = []
    missing: list[str] = []
    mismatches: list[tuple[str, str, str]] = []
    refs = list(acceptance.evidence_refs)
    if not refs:
        missing.append("<no-evidence>")
        return matched, missing, mismatches
    for evidence_id in refs:
        item: EvidenceItem | None = evidence_map.get(evidence_id)
        if item is None:
            missing.append(evidence_id)
            continue
        if not item.available or not item.verified:
            missing.append(evidence_id)
            continue
        expected = acceptance.expected_digest(evidence_id)
        if expected:
            if not (item.digest or "").strip():
                # Expected digest exists but the actual digest is missing/empty:
                # cannot prove a match, so keep it as missing evidence (待验证).
                missing.append(evidence_id)
                continue
            if expected != item.digest:
                mismatches.append((evidence_id, expected, item.digest))
                continue
        matched.append(evidence_id)
    return matched, missing, mismatches


def _conflicts_for(
    source: ViewSource,
    cap: Capability,
    acceptances: Iterable[Acceptance],
    mutations: list[tuple[str, str, str]],
) -> list[dict[str, Any]]:
    relevant_targets = {cap.capability_id}
    relevant_targets.update(cap.acceptance_ids)
    relevant_targets.update(cap.requirement_ids)
    relevant_targets.update(acc.acceptance_id for acc in acceptances)
    relevant_targets.update(acc.requirement_id for acc in acceptances if acc.requirement_id)
    results: list[dict[str, Any]] = []
    for conflict in source.conflicts:
        if (
            conflict.capability_id == cap.capability_id
            or conflict.target_id in relevant_targets
            or (conflict.goal_id and conflict.goal_id == cap.goal_id and not conflict.capability_id)
        ):
            results.append(
                {
                    "conflict_id": conflict.conflict_id,
                    "summary": conflict.summary,
                    "customer_summary": conflict.customer_summary,
                    "author": conflict.author,
                    "versions": list(conflict.versions),
                    "affected_decision_ids": list(conflict.affected_decision_ids),
                    "reverify_impact": conflict.reverify_impact,
                    "next_action": conflict.next_action,
                    "evidence_ids": list(conflict.evidence_ids),
                }
            )
    for acc in acceptances:
        if acc.conflict:
            results.append(
                {
                    "conflict_id": f"conflict:{acc.acceptance_id}",
                    "summary": acc.conflict_detail or "验收正文摘要不一致",
                    "customer_summary": "验收记录存在不一致，待核对",
                    "author": acc.author,
                    "versions": [],
                    "affected_decision_ids": [],
                    "reverify_impact": "冲突未核实前需重新验证受影响结论",
                    "next_action": "核两稿",
                    "evidence_ids": list(acc.evidence_refs),
                }
            )
    for evidence_id, expected, actual in mutations:
        results.append(
            {
                "conflict_id": f"conflict:digest:{evidence_id}",
                "summary": "证据摘要与登记不一致，待核对",
                "customer_summary": "证据摘要与登记不一致，待核对",
                "author": "author",
                "versions": [expected, actual],
                "affected_decision_ids": [],
                "reverify_impact": "需按原登记版本重验受影响结论",
                "next_action": "核两稿",
                "evidence_ids": [evidence_id],
            }
        )
    # deterministic de-duplication by conflict_id
    deduped: dict[str, dict[str, Any]] = {}
    for item in results:
        deduped.setdefault(item["conflict_id"], item)
    return [deduped[key] for key in sorted(deduped)]


def _capability_tasks(source: ViewSource, cap_id: str) -> list[TaskItem]:
    return sorted(
        (task for task in source.tasks if task.capability_id == cap_id),
        key=lambda item: item.task_id,
    )


def _overdues_for(source: ViewSource, cap: Capability, tasks: Iterable[TaskItem]) -> list[OverdueRecord]:
    task_ids = {task.task_id for task in tasks}
    result = []
    for item in source.overdues:
        if item.capability_id == cap.capability_id or (item.task_id and item.task_id in task_ids):
            result.append(item)
    return sorted(result, key=lambda o: o.overdue_id)


def _superseded_state(tasks: Iterable[TaskItem]) -> tuple[bool, list[TaskItem]]:
    closed_superseded = [
        task
        for task in tasks
        if (not task.is_open())
        and (task.closed_category.upper() == "SUPERSEDED" or task.superseded_by or task.successor)
    ]
    open_successors = [task for task in tasks if task.is_open()]
    # A superseded original with an open successor only forms a gap when the
    # successor belongs to the same capability; otherwise there is no open work.
    return bool(closed_superseded), open_successors


def _evaluate_capability(
    source: ViewSource,
    cap: Capability,
    cache: dict[str, dict[str, Any]],
    visiting: set[str],
) -> dict[str, Any]:
    if cap.capability_id in cache:
        return cache[cap.capability_id]
    if cap.capability_id in visiting:
        gap = _gap(
            gap_type="conflict",
            reason="dependency_cycle",
            target_id=cap.capability_id,
            goal_id=cap.goal_id,
            capability_id=cap.capability_id,
            message="能力依赖存在环，不得据此判定达成",
            customer_message="依赖关系存在冲突，待核对",
            owner=cap.supplement_owner,
            owner_role="designer",
            next_action="核对依赖环",
            affected_decision_ids=cap.affected_decision_ids,
        )
        result = {
            "capability_id": cap.capability_id,
            "goal_id": cap.goal_id,
            "title": cap.title,
            "required": cap.required,
            "status": "conflict",
            "status_label": STATUS_LABELS["conflict"],
            "achieved": False,
            "gap_ids": [gap["gap_id"]],
            "gaps": [gap],
            "evidence_ids": [],
            "evidence_aliases": [],
            "accepted_acceptance_ids": [],
            "overdue_records": [],
            "task_ids": [],
        }
        cache[cap.capability_id] = result
        return result
    visiting.add(cap.capability_id)
    try:
        tasks = _capability_tasks(source, cap.capability_id)
        open_tasks = [task for task in tasks if task.is_open()]
        acceptances = _linked_acceptances(source, cap)
        effective = _effective_acceptances(acceptances)
        rejected = [acc for acc in acceptances if acc.decision == "rejected"]

        matched_ids: list[str] = []
        missing_evidence_ids: list[str] = []
        digest_mismatches: list[tuple[str, str, str]] = []
        for acc in effective:
            matched, missing, mismatches = evidence_matches(source, acc)
            matched_ids.extend(matched)
            missing_evidence_ids.extend(missing)
            digest_mismatches.extend(mismatches)

        conflicts = _conflicts_for(source, cap, acceptances, digest_mismatches)
        overdue_records = _overdues_for(source, cap, tasks)
        superseded_closed, open_successors = _superseded_state(tasks)

        gaps: list[dict[str, Any]] = []
        status_choice = "achieved"
        status_flag = False

        # 1) conflict (highest priority)
        if conflicts:
            status_choice = "conflict"
            conflict = conflicts[0]
            affected = set(cap.affected_decision_ids)
            for item in conflicts:
                affected.update(item["affected_decision_ids"])
            gaps.append(
                _gap(
                    gap_type="conflict",
                    reason="summary_conflict",
                    target_id=cap.capability_id,
                    goal_id=cap.goal_id,
                    capability_id=cap.capability_id,
                    message=conflict["summary"] or "正文摘要不符，待核对",
                    customer_message=conflict["customer_summary"] or "内容存在不一致，待核对",
                    owner=conflict["author"],
                    owner_role="author",
                    next_action=conflict["next_action"],
                    affected_decision_ids=affected,
                    evidence_ids=conflict["evidence_ids"],
                    conflict_versions=conflict["versions"],
                    reverify_impact=conflict["reverify_impact"],
                    task_ids=[task.task_id for task in open_tasks],
                )
            )
            status_flag = True

        # 2) missing evidence (待验证)
        missing_reason = ""
        if not status_flag:
            if effective and (missing_evidence_ids or not matched_ids):
                status_choice = "missing_evidence"
                missing_reason = "证据未取回或未核验"
                status_flag = True
            elif not effective and not rejected and any(
                acc.conflict for acc in acceptances
            ):
                status_choice = "conflict"
                status_flag = True

        if status_choice == "missing_evidence":
            missing_ids = sorted(set(missing_evidence_ids))
            suppliers = []
            for eid in missing_ids:
                ev = source.evidence_map().get(eid)
                suppliers.append(ev.supplier if ev else cap.supplement_owner)
            supplier = sorted(set(suppliers))[0] if suppliers else cap.supplement_owner
            # Identifiers belong in capability-filtered fields, never in shared text.
            gaps.append(
                _gap(
                    gap_type="missing_evidence",
                    reason=missing_reason or "evidence_unavailable",
                    target_id=cap.capability_id,
                    goal_id=cap.goal_id,
                    capability_id=cap.capability_id,
                    message="对象未取回或未核验，待验证",
                    customer_message="相关证据待补充验证",
                    owner=supplier,
                    owner_role=supplier if supplier in {"maintainer", "designer", "manager", "author"} else "maintainer",
                    next_action="补证",
                    affected_decision_ids=cap.affected_decision_ids,
                    evidence_ids=missing_ids,
                    task_ids=[task.task_id for task in open_tasks],
                )
            )

        # 3) rework / outcome gap (差距)
        rework_tasks = [
            task
            for task in open_tasks
            if task.result in {"rework", "rework_pending"} or task.next_action == "rework"
        ]
        if not status_flag:
            if cap.rework or rework_tasks or rejected or superseded_closed:
                status_choice = "rework"
                status_flag = True
                if superseded_closed and not rework_tasks and not rejected:
                    reason = "superseded_original_closed"
                    message = "原责任已替代并结束，展示成果差距"
                    customer_message = "原方案已替代，成果仍存在差距"
                    owner = open_successors[0].owner if open_successors else "manager"
                    owner_role = open_successors[0].owner_role if open_successors else "manager"
                    next_action = "继续开放后继责任"
                    task_ids = [task.task_id for task in open_successors]
                elif rework_tasks:
                    reason = "task_rework"
                    message = "返工待改，标差距"
                    customer_message = "交付需返工，存在差距"
                    owner = rework_tasks[0].owner
                    owner_role = rework_tasks[0].owner_role
                    next_action = "rework"
                    task_ids = [task.task_id for task in rework_tasks]
                elif rejected:
                    reason = "acceptance_rejected"
                    message = "验收被拒绝，待返工"
                    customer_message = "验收未通过，需整改"
                    owner = cap.supplement_owner
                    owner_role = "worker"
                    next_action = "rework"
                    task_ids = [task.task_id for task in open_tasks]
                else:
                    reason = "rework_required"
                    message = "能力需返工"
                    customer_message = "能力仍需完善"
                    owner = cap.supplement_owner
                    owner_role = "worker"
                    next_action = "rework"
                    task_ids = [task.task_id for task in open_tasks]
                gaps.append(
                    _gap(
                        gap_type="rework",
                        reason=reason,
                        target_id=cap.capability_id,
                        goal_id=cap.goal_id,
                        capability_id=cap.capability_id,
                        message=message,
                        customer_message=customer_message,
                        owner=owner,
                        owner_role=owner_role,
                        next_action=next_action,
                        affected_decision_ids=cap.affected_decision_ids,
                        task_ids=task_ids,
                    )
                )

        # 4) overdue (交付暂停 + risk + decision owner)
        for record in overdue_records:
            overdue_gap = _gap(
                gap_type="overdue",
                reason=record.reason,
                target_id=record.overdue_id,
                goal_id=cap.goal_id,
                capability_id=cap.capability_id,
                message=f"{record.title or '交付'}已真正到期：{record.impact or '交付暂停'}",
                customer_message=record.customer_summary or "交付已暂停，等待处理决定",
                owner=record.decision_owner,
                owner_role=record.owner_role,
                next_action=record.next_action,
                decision_owner=record.decision_owner,
                risk=record.impact,
                affected_decision_ids=list(record.affected_decision_ids) + list(cap.affected_decision_ids),
                task_ids=[record.task_id] if record.task_id and record.task_id in {t.task_id for t in open_tasks} else [],
                overdue_id=record.overdue_id,
            )
            gaps.append(overdue_gap)
            if not status_flag and record.paused:
                status_choice = "overdue"
                status_flag = True

        # 5) dependency gaps (差距)
        dependency_gap: dict[str, Any] | None = None
        if cap.depends_on:
            unmet: list[str] = []
            for dep_id in cap.depends_on:
                dep_cap = source.capability_map().get(dep_id)
                if dep_cap is None:
                    unmet.append(dep_id)
                    continue
                dep_result = _evaluate_capability(source, dep_cap, cache, visiting)
                if not dep_result["achieved"]:
                    unmet.append(dep_id)
            if unmet:
                supplier = sorted(
                    {
                        source.capability_map()[dep_id].supplement_owner
                        for dep_id in unmet
                        if dep_id in source.capability_map()
                    }
                )
                owner = supplier[0] if supplier else "manager"
                dependency_gap = _gap(
                    gap_type="dependency",
                    reason="dependency_unmet",
                    target_id=cap.capability_id,
                    goal_id=cap.goal_id,
                    capability_id=cap.capability_id,
                    message=f"依赖能力未达成：{'、'.join(sorted(unmet))}",
                    customer_message="前置能力尚未达成",
                    owner=owner,
                    owner_role="manager",
                    next_action="补齐前置能力",
                    affected_decision_ids=cap.affected_decision_ids,
                )
                gaps.append(dependency_gap)
                if not status_flag:
                    status_choice = "dependency"
                    status_flag = True

        # 6) effective acceptance present? else pending or outcome gap
        if not status_flag:
            if not effective:
                if open_tasks:
                    status_choice = "pending"
                else:
                    status_choice = "rework"
                    gaps.append(
                        _gap(
                            gap_type="rework",
                            reason="no_effective_acceptance",
                            target_id=cap.capability_id,
                            goal_id=cap.goal_id,
                            capability_id=cap.capability_id,
                            message="必需能力缺少有效验收，展示成果差距",
                            customer_message="成果尚未形成可核实的验收结论",
                            owner=cap.supplement_owner,
                            owner_role="manager",
                            next_action="补验收",
                            affected_decision_ids=cap.affected_decision_ids,
                        )
                    )
            else:
                status_choice = "achieved"

        achieved = status_choice == "achieved"
        overdue_records_out = [
            {
                "overdue_id": record.overdue_id,
                "reason": record.reason,
                "deadline": record.deadline,
                "decision_owner": record.decision_owner,
                "owner_role": record.owner_role,
                "impact": record.impact,
                "customer_summary": record.customer_summary,
                "next_action": record.next_action,
                "affected_decision_ids": list(record.affected_decision_ids),
            }
            for record in overdue_records
        ]
        evidence_aliases = source.evidence_aliases(matched_ids)
        result = {
            "capability_id": cap.capability_id,
            "goal_id": cap.goal_id,
            "title": cap.title,
            "required": cap.required,
            "status": status_choice,
            "status_label": STATUS_LABELS.get(status_choice, status_choice),
            "achieved": achieved,
            "gap_ids": sorted({gap["gap_id"] for gap in gaps}),
            "gaps": gaps,
            "evidence_ids": sorted(set(matched_ids)),
            "evidence_aliases": sorted(set(evidence_aliases)),
            "accepted_acceptance_ids": [acc.acceptance_id for acc in effective],
            "overdue_records": overdue_records_out,
            "task_ids": [task.task_id for task in open_tasks],
        }
        cache[cap.capability_id] = result
        return result
    finally:
        visiting.discard(cap.capability_id)


def _goal_outcomes(
    source: ViewSource, goal: Goal, required_caps: Iterable[Capability]
) -> list[dict[str, Any]]:
    outcomes: list[dict[str, Any]] = []
    seen: set[str] = set()
    for cap in required_caps:
        for acc in _effective_acceptances(_linked_acceptances(source, cap)):
            if acc.acceptance_id in seen:
                continue
            if acc.conflict:
                continue
            matched, missing, mismatches = evidence_matches(source, acc)
            if not matched or missing or mismatches:
                continue
            seen.add(acc.acceptance_id)
            aliases = source.evidence_aliases(acc.evidence_refs)
            outcomes.append(
                {
                    "outcome_alias": source.outcome_label(acc),
                    "acceptance_id": acc.acceptance_id,
                    "applicable_version": acc.applicable_version,
                    "verified_at": acc.verified_at,
                    "evidence_aliases": sorted(set(aliases)),
                    "evidence_ids": list(acc.evidence_refs),
                    "capability_id": cap.capability_id,
                }
            )
    return sorted(outcomes, key=lambda item: item["outcome_alias"])


def _goal_evidence_ids(caps: Iterable[Capability], cache: dict[str, dict[str, Any]]) -> list[str]:
    ids: set[str] = set()
    for cap in caps:
        result = cache.get(cap.capability_id)
        if result:
            ids.update(result["evidence_ids"])
    return sorted(ids)


def evaluate_source(source: ViewSource) -> dict[str, Any]:
    """Evaluate all goals and capabilities for a fixed snapshot."""

    capability_cache: dict[str, dict[str, Any]] = {}
    for cap in sorted(source.capabilities, key=lambda item: item.capability_id):
        _evaluate_capability(source, cap, capability_cache, set())

    goal_results: dict[str, dict[str, Any]] = {}
    all_gaps: dict[str, dict[str, Any]] = {}
    for goal in sorted(source.goals, key=lambda item: item.goal_id):
        caps = [source.capability_map()[cid] for cid in goal.capability_ids if cid in source.capability_map()]
        required_caps = [cap for cap in caps if cap.required]
        gaps: list[dict[str, Any]] = []
        missing_cap_gaps: list[dict[str, Any]] = []
        for cid in goal.capability_ids:
            if cid not in source.capability_map():
                missing_cap_gaps.append(
                    _gap(
                        gap_type="missing_evidence",
                        reason="missing_capability",
                        target_id=cid,
                        goal_id=goal.goal_id,
                        capability_id=cid,
                        message=f"目标引用的能力定义缺失：{cid}",
                        customer_message="能力定义待补充",
                        owner="designer",
                        owner_role="designer",
                        next_action="补能力定义",
                    )
                )
        for cap in required_caps:
            outcome = capability_cache[cap.capability_id]
            gaps.extend(outcome["gaps"])
        # include explicit goal-level conflicts/overdues not attached to a capability
        for conflict in source.conflicts:
            if conflict.goal_id == goal.goal_id and not conflict.capability_id:
                gap = _gap(
                    gap_type="conflict",
                    reason="summary_conflict",
                    target_id=conflict.conflict_id,
                    goal_id=goal.goal_id,
                    message=conflict.summary or "正文摘要不符，待核对",
                    customer_message=conflict.customer_summary or "内容存在不一致，待核对",
                    owner=conflict.author,
                    owner_role="author",
                    next_action=conflict.next_action,
                    affected_decision_ids=conflict.affected_decision_ids,
                    evidence_ids=conflict.evidence_ids,
                    conflict_versions=conflict.versions,
                    reverify_impact=conflict.reverify_impact,
                )
                gaps.append(gap)
        for record in source.overdues:
            if record.goal_id == goal.goal_id and record.capability_id not in {
                cap.capability_id for cap in required_caps
            }:
                gaps.append(
                    _gap(
                        gap_type="overdue",
                        reason=record.reason,
                        target_id=record.overdue_id,
                        goal_id=goal.goal_id,
                        capability_id=record.capability_id,
                        message=f"{record.title or '交付'}已真正到期：{record.impact or '交付暂停'}",
                        customer_message=record.customer_summary or "交付已暂停，等待处理决定",
                        owner=record.decision_owner,
                        owner_role=record.owner_role,
                        next_action=record.next_action,
                        decision_owner=record.decision_owner,
                        risk=record.impact,
                        affected_decision_ids=record.affected_decision_ids,
                        overdue_id=record.overdue_id,
                    )
                )
        gaps.extend(missing_cap_gaps)
        # de-duplicate gaps and sort deterministically
        dedup: dict[str, dict[str, Any]] = {}
        for gap in gaps:
            dedup.setdefault(gap["gap_id"], gap)
        ordered_gaps = sorted(dedup.values(), key=lambda g: (g["priority"], g["gap_id"]))
        for gap in ordered_gaps:
            all_gaps.setdefault(gap["gap_id"], gap)

        if ordered_gaps:
            primary = ordered_gaps[0]["status"]
            if primary == "dependency":
                primary = "rework"
        else:
            primary = "achieved" if all(
                capability_cache[cap.capability_id]["achieved"] for cap in required_caps
            ) else "pending"
        achieved = primary == "achieved" and all(
            capability_cache[cap.capability_id]["achieved"] for cap in required_caps
        ) and not ordered_gaps
        goals_outcomes = _goal_outcomes(source, goal, required_caps)
        evidence_ids = _goal_evidence_ids(required_caps, capability_cache)
        goal_results[goal.goal_id] = {
            "goal_id": goal.goal_id,
            "title": goal.title,
            "description": goal.description,
            "owner": goal.owner,
            "owner_role": goal.owner_role,
            "customer_summary": goal.customer_summary,
            "status": primary,
            "status_label": STATUS_LABELS.get(primary, primary),
            "achieved": achieved,
            "capability_ids": [cap.capability_id for cap in required_caps],
            "capabilities": [
                {
                    "capability_id": cap.capability_id,
                    "title": cap.title,
                    "required": cap.required,
                    "status": capability_cache[cap.capability_id]["status"],
                    "status_label": capability_cache[cap.capability_id]["status_label"],
                    "achieved": capability_cache[cap.capability_id]["achieved"],
                    "gap_ids": capability_cache[cap.capability_id]["gap_ids"],
                    "evidence_ids": capability_cache[cap.capability_id]["evidence_ids"],
                    "evidence_aliases": capability_cache[cap.capability_id]["evidence_aliases"],
                    "task_ids": capability_cache[cap.capability_id]["task_ids"],
                    "overdue_records": capability_cache[cap.capability_id]["overdue_records"],
                }
                for cap in required_caps
            ],
            "gap_ids": [gap["gap_id"] for gap in ordered_gaps],
            "risks": [
                {
                    "overdue_id": record["overdue_id"],
                    "decision_owner": record["decision_owner"],
                    "owner_role": record["owner_role"],
                    "impact": record["impact"],
                    "customer_summary": record["customer_summary"],
                    "next_action": record["next_action"],
                    "affected_decision_ids": record.get("affected_decision_ids", []),
                }
                for cap in required_caps
                for record in capability_cache[cap.capability_id]["overdue_records"]
            ],
            "outcomes": goals_outcomes,
            "evidence_ids": evidence_ids,
            "evidence_aliases": sorted(set(source.evidence_aliases(evidence_ids))),
        }
    sorted_gaps = sorted(all_gaps.values(), key=lambda g: (g["priority"], g["gap_id"]))
    return {"goals": goal_results, "gaps": sorted_gaps, "capabilities": capability_cache}

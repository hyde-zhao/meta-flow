"""Five derived projections (SPEC-R5-VIEW / CHG-0042).

Projections are read-only views generated from contract facts and a valid
snapshot: task packet, status report, trace matrix, handoff report and
verification summary. Generation never mutates the source.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import replace
from typing import Any

from .errors import GENERATION_FAILED, INVALID_ARGUMENT, ViewError
from .models import (
    CAP_DECISIONS,
    CAP_EVIDENCE,
    CAP_GAPS,
    CAP_GOALS,
    CAP_OPEN_ITEMS,
    CAP_TECHNICAL,
    Viewer,
    ViewSnapshot,
    ViewSource,
)
from .progress import evaluate_source, evidence_matches
from .render import (
    CUSTOMER_FALLBACK_SUMMARY,
    goal_visible,
    next_owner,
    render_decisions,
    render_gap,
    render_goal_entry,
    render_open_items,
    role_label,
    task_customer_visible,
)
from .util import deep_copy_json, digest_of

TASK_PACKET = "task_packet"
STATUS_REPORT = "status_report"
TRACE_MATRIX = "trace_matrix"
HANDOFF_REPORT = "handoff_report"
VERIFICATION_SUMMARY = "verification_summary"

PROJECTION_KINDS = (
    TASK_PACKET,
    STATUS_REPORT,
    TRACE_MATRIX,
    HANDOFF_REPORT,
    VERIFICATION_SUMMARY,
)

KIND_ALIASES = {
    TASK_PACKET: TASK_PACKET,
    "任务包": TASK_PACKET,
    "task-packet": TASK_PACKET,
    STATUS_REPORT: STATUS_REPORT,
    "状态报告": STATUS_REPORT,
    "status-report": STATUS_REPORT,
    TRACE_MATRIX: TRACE_MATRIX,
    "追踪矩阵": TRACE_MATRIX,
    "trace-matrix": TRACE_MATRIX,
    HANDOFF_REPORT: HANDOFF_REPORT,
    "交接报告": HANDOFF_REPORT,
    "handoff-report": HANDOFF_REPORT,
    VERIFICATION_SUMMARY: VERIFICATION_SUMMARY,
    "验证汇总": VERIFICATION_SUMMARY,
    "verification-summary": VERIFICATION_SUMMARY,
}

REQUIRED_SOURCES: dict[str, tuple[str, ...]] = {
    TASK_PACKET: ("requirements", "specs"),
    STATUS_REPORT: ("goals", "acceptances", "evidence"),
    TRACE_MATRIX: ("requirements", "verification"),
    HANDOFF_REPORT: ("responsibilities", "dependencies", "rights"),
    VERIFICATION_SUMMARY: ("acceptances", "evidence"),
}

# Status sections are independently filterable. The other builders combine
# these facts into a single result, so require its underlying read grants.
PROJECTION_READS = {
    STATUS_REPORT: (),
    TASK_PACKET: (CAP_OPEN_ITEMS, CAP_GOALS, CAP_GAPS),
    TRACE_MATRIX: (CAP_GOALS, CAP_GAPS),
    HANDOFF_REPORT: (CAP_OPEN_ITEMS, CAP_GOALS, CAP_GAPS),
    VERIFICATION_SUMMARY: (CAP_GOALS,),
}

SOURCE_SUPPLIERS = {
    "requirements": "designer",
    "specs": "designer",
    "specifications": "designer",
    "goals": "manager",
    "acceptances": "manager",
    "evidence": "maintainer",
    "responsibilities": "manager",
    "dependencies": "manager",
    "rights": "manager",
    "verification": "reviewer",
    "traceability": "designer",
}

_SECRET_KEY_WORDS = ("token", "secret", "password", "credential", "signature", "authorization")
_TECHNICAL_KEYS = frozenset(
    {
        "scope",
        "scopePaths",
        "allowedPaths",
        "allowed_paths",
        "sourcePath",
        "source_path",
        "evidenceIds",
        "evidence_ids",
        "owner",
        "holder",
        "ownerLabel",
        "binding",
        "scopeId",
        "optionId",
        "cost",
        "alternatives",
        "nextOwner",
        "nextOwnerRole",
        "userIdentity",
        "quoteOrSelection",
        "credentialRef",
        "decidedAt",
        "acceptanceId",
        "verificationRefs",
        "conflictVersions",
        "suggestedOwner",
        "supplementOwner",
    }
)
_CLOSED_KEYS = frozenset(
    {
        "closed_category",
        "closedCategory",
        "closeReason",
        "close_reason",
        "closedReason",
        "closed_reason",
        "successor",
        "successorProject",
        "supersededBy",
        "superseded_by",
    }
)
# Internal task binding tag: present only while content is cached/pre-delivery;
# _scrub_delivery drops entries whose bound task is closed and the tag is always
# stripped before content leaves ProjectViews.
_TASK_REF_KEY = "_taskRef"
_EVIDENCE_KEYS = frozenset(
    {
        "evidenceAliases",
        "evidenceIds",
        "evidence_ids",
        "evidenceRefs",
        "evidence_refs",
        "necessaryEvidenceRefs",
        "missingEvidence",
        "conflictEvidence",
        "evidenceAvailable",
        "verificationRefs",
        "acceptanceId",
        "acceptanceIds",
        "conflictVersions",
    }
)


def normalize_kind(kind: Any) -> str:
    key = str(kind or "").strip()
    if key in KIND_ALIASES:
        return KIND_ALIASES[key]
    lowered = key.lower().replace(" ", "_")
    if lowered in KIND_ALIASES:
        return KIND_ALIASES[lowered]
    raise ViewError(
        INVALID_ARGUMENT,
        f"未知投影类型：{kind!r}",
        obj=str(kind),
        rule="projection_kind_unknown",
        alternative=f"使用以下类型之一：{', '.join(PROJECTION_KINDS)}",
    )


def validation_errors_for_sources(kind: str, source_revs: Any) -> tuple[list[str], dict[str, str]]:
    """Return missing required source keys and responsible suppliers."""

    required = REQUIRED_SOURCES[kind]
    if not isinstance(source_revs, Mapping):
        missing = list(required)
        return missing, {key: SOURCE_SUPPLIERS.get(key, "manager") for key in missing}
    missing = [key for key in required if not str(source_revs.get(key, "")).strip()]
    suppliers = {key: SOURCE_SUPPLIERS.get(key, "manager") for key in missing}
    return missing, suppliers


def _brief(text: str, limit: int = 180) -> str:
    text = " ".join(str(text).split())
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _generation_error(message: str, missing: Iterable[str], suppliers: Mapping[str, str], *, obj: str) -> ViewError:
    missing_list = sorted({str(item) for item in missing})
    return ViewError(
        GENERATION_FAILED,
        message,
        obj=obj,
        rule="projection_source_missing",
        alternative="补齐缺失 ID 后重新生成；禁止静默退回较旧版本",
        missing=missing_list,
        suppliers={key: suppliers.get(key, SOURCE_SUPPLIERS.get(key, "manager")) for key in missing_list},
    )


def visible_task_ids(source: ViewSource, audience: str) -> set[str]:
    return {
        task.task_id
        for task in source.tasks
        if task.is_open() and (audience != "customer" or task_customer_visible(task))
    }


def projection_source(
    source: ViewSource, current: ViewSource, visible: set[str], audience: str
) -> ViewSource:
    """Derive responsibilities only from tasks still visible at delivery.

    Keep historical closed facts for superseded outcomes. A formerly open
    task must not contribute even indirectly to gaps, owners or input errors.
    """
    current_goals = {g.goal_id: g for g in current.goals if goal_visible(g, audience)}
    current_caps = {c.capability_id for c in current.capabilities if c.audience_visible}
    # Do not derive historical outcomes from capabilities no longer in the
    # authorized goal. Keep genuinely missing definitions for gap reporting.
    revoked = {
        c.capability_id for c in source.capabilities
        if not c.audience_visible or c.capability_id not in current_caps
    }
    goals = tuple(
        g for g in source.goals
        if g.goal_id in current_goals and goal_visible(g, audience)
        and not revoked.intersection(g.capability_ids)
        and set(g.capability_ids).issubset(current_goals[g.goal_id].capability_ids)
    )
    allowed = {g.goal_id for g in goals}
    hidden = {g.goal_id for g in source.goals} - allowed
    hidden_caps = revoked | {cid for g in source.goals if g.goal_id in hidden for cid in g.capability_ids}
    hidden_caps.update(
        c.capability_id for c in source.capabilities if c.goal_id and c.goal_id not in allowed
    )
    hidden_reqs = {
        r.requirement_id for r in source.requirements
        if set(r.goal_ids) - allowed or hidden_caps.intersection(r.capability_ids)
    }
    tasks = tuple(
        t for t in source.tasks
        if (not t.is_open() or t.task_id in visible)
        and (not t.goal_id or t.goal_id in allowed)
        and t.capability_id not in hidden_caps
        and not hidden_reqs.intersection(t.requirement_ids)
    )
    retained = {t.task_id for t in tasks if t.is_open()}
    return replace(
        source,
        goals=goals,
        capabilities=tuple(c for c in source.capabilities if c.capability_id not in hidden_caps),
        requirements=tuple(r for r in source.requirements if r.requirement_id not in hidden_reqs),
        acceptances=tuple(
            a for a in source.acceptances
            if a.capability_id not in hidden_caps and a.requirement_id not in hidden_reqs
        ),
        traces=tuple(
            t for t in source.traces
            if allowed.issuperset(t.goal_ids) and not hidden_caps.intersection(t.capability_ids)
            and not hidden_reqs.intersection(t.requirement_ids)
        ),
        decisions=tuple(
            d for d in source.decisions
            if allowed.issuperset(d.related_goal_ids) and not hidden_caps.intersection(d.related_capability_ids)
        ),
        tasks=tasks,
        rights=tuple(r for r in source.rights if not r.task_id or r.task_id in retained),
        overdues=tuple(
            o for o in source.overdues
            if (not o.task_id or o.task_id in retained)
            and o.goal_id not in hidden and o.capability_id not in hidden_caps
        ),
    )


# ---------------------------------------------------------------------------
# Content builders
# ---------------------------------------------------------------------------


def _build_task_packet(
    source: ViewSource,
    snapshot: ViewSnapshot,
    source_revs: Mapping[str, str],
    viewer: Viewer,
    audience: str,
) -> dict[str, Any]:
    customer = audience == "customer"
    technical = CAP_TECHNICAL in viewer.capabilities and not customer
    progress = evaluate_source(source)
    gaps = progress["gaps"]
    requirement_map = source.requirement_map()
    spec_map = source.spec_map()
    missing_ids: list[str] = []
    suppliers: dict[str, str] = {}
    tasks_out: list[dict[str, Any]] = []
    for task in sorted((t for t in source.tasks if t.is_open()), key=lambda item: item.task_id):
        if customer and not task_customer_visible(task):
            continue
        if customer:
            task_title = task.customer_summary
        else:
            task_title = task.title
        req_ids = set(task.requirement_ids)
        if not req_ids and task.capability_id and task.capability_id in source.capability_map():
            req_ids.update(source.capability_map()[task.capability_id].requirement_ids)
        if not req_ids and task.capability_id:
            cap = source.capability_map().get(task.capability_id)
            if cap is None:
                missing_ids.append(task.capability_id)
                suppliers.setdefault(task.capability_id, "designer")
        req_refs = []
        spec_ids: set[str] = set()
        for req_id in sorted(req_ids):
            req = requirement_map.get(req_id)
            if req is None:
                missing_ids.append(req_id)
                suppliers.setdefault(req_id, "designer")
                continue
            spec_ids.update(req.spec_ids)
            if customer:
                req_refs.append(
                    {
                        "title": req.customer_summary or CUSTOMER_FALLBACK_SUMMARY,
                        "summary": req.customer_summary or CUSTOMER_FALLBACK_SUMMARY,
                    }
                )
                continue
            ref = {
                "requirementId": req.requirement_id,
                "title": req.title,
                "descriptionBrief": _brief(req.description, 160),
                "descriptionRev": req.description_rev,
                "substantiveRev": req.substantive_rev,
                "specIds": list(req.spec_ids),
                "clauses": [_brief(clause, 140) for clause in req.clauses],
            }
            req_refs.append(ref)
        if task.capability_id:
            cap = source.capability_map().get(task.capability_id)
            if cap is not None:
                spec_ids.update(
                    sid
                    for rid in cap.requirement_ids
                    for sid in (requirement_map[rid].spec_ids if rid in requirement_map else ())
                )
        spec_refs = []
        for spec_id in sorted(spec_ids):
            spec = spec_map.get(spec_id)
            if spec is None:
                missing_ids.append(spec_id)
                suppliers.setdefault(spec_id, "designer")
                continue
            spec_refs.append(
                {
                    "specId": spec.spec_id,
                    "title": spec.title,
                    "version": spec.version,
                }
            )
        if customer:
            spec_refs = []
        required_inputs = []
        for item in task.required_inputs:
            if customer:
                required_inputs.append(
                    {
                        "available": item.available,
                        "required": item.required,
                        "supplementRole": role_label(item.supplement_owner),
                    }
                )
                continue
            required_inputs.append(
                {
                    "inputId": item.input_id,
                    "available": item.available,
                    "required": item.required,
                    "supplementOwner": item.supplement_owner,
                    "supplementRole": role_label(item.supplement_owner),
                    "reverifyMethod": item.reverify_method,
                }
            )
        blockers = [] if customer else list(task.blockers)
        for item in task.required_inputs:
            if item.required and not item.available:
                if customer:
                    blockers.append(f"所需输入待{role_label(item.supplement_owner)}补充后复验")
                else:
                    blockers.append(f"缺少必要输入 {item.input_id}（{role_label(item.supplement_owner)}）")
        for gap in gaps:
            if gap["capability_id"] == task.capability_id or (
                gap["goal_id"] and gap["goal_id"] == task.goal_id and not gap["capability_id"]
            ):
                blockers.append(gap["customer_message"] if customer else gap["message"])
        responsibility = {
            "ownerRole": task.owner_role,
            "roleLabel": role_label(task.owner_role),
            "nextAction": task.next_action,
        }
        if not customer:
            responsibility["owner"] = task.owner
        entry: dict[str, Any] = {
            "taskId": task.task_id,
            "title": task_title,
            "goalId": task.goal_id,
            "capabilityId": task.capability_id,
            "requirementRefs": req_refs,
            "specRefs": spec_refs,
            "requiredInputs": required_inputs,
            "blockers": blockers,
            "currentResponsibility": responsibility,
            "minimalContext": True,
        }
        if technical:
            entry["scope"] = list(task.scope_paths)
            entry["allowedPaths"] = list(task.allowed_paths)
            entry["blockersDetailed"] = list(task.blockers)
        tasks_out.append(entry)
    if missing_ids:
        raise _generation_error("任务包缺少被引用的定义，生成失败", missing_ids, suppliers, obj="task_packet")
    source_refs = {
        "requirements": {
            ref["requirementId"]: ref["descriptionRev"]
            for item in tasks_out
            for ref in item["requirementRefs"]
            if "requirementId" in ref and "descriptionRev" in ref
        },
        "specs": {
            ref["specId"]: ref["version"]
            for item in tasks_out
            for ref in item["specRefs"]
            if "specId" in ref
        },
    }
    return {
        "kind": TASK_PACKET,
        "snapshotId": snapshot.snapshot_id,
        "tasks": tasks_out,
        "sourceRefs": source_refs,
        "minimalContext": True,
        "fullContractCopy": False,
        "sourceRevs": dict(sorted((str(k), str(v)) for k, v in source_revs.items())),
    }


def _build_status_report(
    source: ViewSource,
    snapshot: ViewSnapshot,
    source_revs: Mapping[str, str],
    viewer: Viewer,
    audience: str,
) -> dict[str, Any]:
    progress = evaluate_source(source)
    customer = audience == "customer"
    goal_entries = []
    for goal in sorted(source.goals, key=lambda item: item.goal_id):
        if CAP_GOALS not in viewer.capabilities or not goal_visible(goal, audience):
            continue
        result = progress["goals"].get(goal.goal_id)
        if result is None:
            continue
        goal_entries.append(
            render_goal_entry(result, goal, source=source, progress=progress, audience=audience, viewer=viewer)
        )
    caps = viewer.capabilities
    if CAP_GAPS not in caps:
        for entry in goal_entries:
            entry.pop("gaps", None)
    # The goal status still depends on task facts. Filter derived task
    # responsibilities after evaluation, before selecting a next owner.
    gaps = [
        render_gap(gap, audience=audience) for gap in progress["gaps"]
        if CAP_GAPS in caps and (CAP_OPEN_ITEMS in caps or not gap["task_ids"])
    ]
    open_items = (
        render_open_items(source, progress, audience=audience, viewer=viewer, online=True)
        if CAP_OPEN_ITEMS in caps else []
    )
    decisions_view = (
        render_decisions(source, progress, audience=audience, viewer=viewer, online=True)
        if CAP_DECISIONS in caps else []
    )
    next_steps = []
    for item in open_items:
        task_ref = item.get("itemId") if item.get("kind") == "task" else None
        if customer:
            step = {
                "responsibleRole": item.get("responsibleRole", ""),
                "nextAction": item.get("nextAction", item.get("status", "")),
                "target": item.get("title", ""),
            }
        else:
            step = {
                "owner": item.get("owner", ""),
                "ownerRole": item.get("ownerRole", ""),
                "nextAction": item.get("nextAction", ""),
                "target": item.get("title", ""),
            }
        if task_ref:
            step[_TASK_REF_KEY] = str(task_ref)
        next_steps.append(step)
    outcomes = []
    for entry in goal_entries:
        for outcome in entry.get("outcomes", []):
            outcomes.append(outcome)
    owner = next_owner(open_items, gaps, decisions_view, audience=audience)
    if owner and next_steps:
        owner["action"] = next_steps[0]["nextAction"]
        if _TASK_REF_KEY in next_steps[0]:
            owner[_TASK_REF_KEY] = next_steps[0][_TASK_REF_KEY]
    return {
        "kind": STATUS_REPORT,
        "snapshotId": snapshot.snapshot_id,
        "goals": goal_entries,
        "gaps": gaps,
        "outcomes": outcomes,
        "nextSteps": next_steps,
        "nextOwner": owner,
        "sourceRefs": {
            "goals": [goal.goal_id for goal in source.goals],
            "requirements": {req.requirement_id: req.description_rev for req in source.requirements},
            "acceptances": [acc.acceptance_id for acc in source.acceptances],
        } if CAP_GOALS in caps else {},
        "sourceRevs": dict(sorted((str(k), str(v)) for k, v in source_revs.items())),
    }


def _build_trace_matrix(
    source: ViewSource,
    snapshot: ViewSnapshot,
    source_revs: Mapping[str, str],
    viewer: Viewer,
    audience: str,
) -> dict[str, Any]:
    progress = evaluate_source(source)
    customer = audience == "customer"
    technical = CAP_TECHNICAL in viewer.capabilities and not customer
    requirement_map = source.requirement_map()
    spec_map = source.spec_map()
    rows: list[dict[str, Any]] = []
    covered_reqs: set[str] = set()
    for trace in sorted(source.traces, key=lambda item: item.entry_id):
        if not trace.audience_visible:
            continue
        if customer and not trace.audience_visible:
            continue
        req_ids = list(trace.requirement_ids)
        covered_reqs.update(req_ids)
        cap_ids = list(trace.capability_ids)
        goal_ids = list(trace.goal_ids)
        related_gaps = [
            gap
            for gap in progress["gaps"]
            if (gap["capability_id"] and gap["capability_id"] in cap_ids)
            or (gap["goal_id"] and gap["goal_id"] in goal_ids)
            or (gap["target_id"] in req_ids)
        ]
        verification_refs = list(trace.verification_refs)
        for acc in source.acceptances:
            if acc.requirement_id in req_ids or acc.capability_id in cap_ids:
                verification_refs.append(acc.acceptance_id)
        specs = {
            sid: (spec_map[sid].version if sid in spec_map else "missing")
            for sid in trace.spec_ids
        }
        relation_gaps = list(trace.gaps)
        for req_id in req_ids:
            if req_id not in requirement_map:
                relation_gaps.append(f"missing requirement {req_id}")
        for spec_id, version in specs.items():
            if version == "missing":
                relation_gaps.append(f"missing spec {spec_id}")
        entry: dict[str, Any] = {
            "entryId": trace.entry_id,
            "workItem": trace.work_item,
            "kind": trace.kind,
            "title": trace.title,
            "goalIds": goal_ids,
            "capabilityIds": cap_ids,
            "requirementIds": req_ids,
            "dpPackages": list(trace.dp_packages),
            "interfaces": list(trace.interfaces),
            "specVersions": specs,
            "verificationRefs": sorted(set(verification_refs)),
            "relations": [
                {"from": trace.work_item, "to": cap_id, "kind": "capability"} for cap_id in cap_ids
            ]
            + [{"from": trace.work_item, "to": req_id, "kind": "requirement"} for req_id in req_ids],
            "gapIds": [gap["gap_id"] for gap in related_gaps],
            "gaps": relation_gaps
            + [gap["customer_message"] if customer else gap["message"] for gap in related_gaps],
            "status": trace.status or "tracked",
        }
        if not technical and not customer:
            entry.pop("interfaces", None)
        if customer:
            entry = {
                "workItem": trace.work_item,
                "title": trace.title,
                "kind": trace.kind,
                "status": trace.status or "tracked",
                "gaps": entry["gaps"],
            }
        rows.append(entry)
    # Requirements not covered by an explicit trace entry still get a row.
    for req in sorted(source.requirements, key=lambda item: item.requirement_id):
        if req.requirement_id in covered_reqs or not req.audience_visible:
            continue
        related_caps = [
            cap
            for cap in source.capabilities
            if cap.capability_id in req.capability_ids or req.requirement_id in cap.requirement_ids
        ]
        cap_ids = [cap.capability_id for cap in related_caps]
        goal_ids = list(req.goal_ids) or sorted({cap.goal_id for cap in related_caps if cap.goal_id})
        related_gaps = [
            gap
            for gap in progress["gaps"]
            if (gap["capability_id"] and gap["capability_id"] in cap_ids)
            or (gap["goal_id"] and gap["goal_id"] in goal_ids)
            or gap["target_id"] == req.requirement_id
        ]
        verification_refs = []
        for acc in source.acceptances:
            if acc.requirement_id == req.requirement_id or acc.capability_id in cap_ids:
                verification_refs.append(acc.acceptance_id)
        specs = {
            sid: (spec_map[sid].version if sid in spec_map else "missing")
            for sid in req.spec_ids
        }
        relation_gaps = []
        for spec_id, version in specs.items():
            if version == "missing":
                relation_gaps.append(f"missing spec {spec_id}")
        for cap in related_caps:
            for rid in cap.requirement_ids:
                if rid not in requirement_map:
                    relation_gaps.append(f"missing requirement {rid}")
        caps_status = [
            progress["capabilities"].get(cid, {}).get("status", "pending") for cid in cap_ids
        ]
        entry = {
            "entryId": f"trace:{req.requirement_id}",
            "workItem": req.requirement_id,
            "kind": "REQ",
            "title": req.title,
            "goalIds": goal_ids,
            "capabilityIds": cap_ids,
            "requirementIds": [req.requirement_id],
            "dpPackages": [],
            "interfaces": [],
            "specVersions": specs,
            "verificationRefs": sorted(set(verification_refs)),
            "relations": [{"from": req.requirement_id, "to": cid, "kind": "capability"} for cid in cap_ids],
            "gapIds": [gap["gap_id"] for gap in related_gaps],
            "gaps": relation_gaps
            + [gap["customer_message"] if customer else gap["message"] for gap in related_gaps],
            "status": caps_status[0] if caps_status else "tracked",
        }
        if customer:
            entry = {
                "workItem": req.requirement_id,
                "title": req.customer_summary or CUSTOMER_FALLBACK_SUMMARY,
                "kind": "REQ",
                "status": entry["status"],
                "gaps": entry["gaps"],
            }
        rows.append(entry)
    rows.sort(key=lambda item: (str(item.get("workItem", "")), str(item.get("entryId", item.get("title", "")))))
    return {
        "kind": TRACE_MATRIX,
        "snapshotId": snapshot.snapshot_id,
        "rows": rows,
        "hiddenClosed": True,
        "sourceRefs": {
            "requirements": {req.requirement_id: req.description_rev for req in source.requirements},
            "specs": {spec.spec_id: spec.version for spec in source.specs},
            "traces": [trace.entry_id for trace in source.traces],
        },
        "sourceRevs": dict(sorted((str(k), str(v)) for k, v in source_revs.items())),
        "evidenceAliases": sorted(set(source.evidence_aliases(
            ref for acc in source.acceptances for ref in acc.evidence_refs
        ))),
    }


def _build_handoff_report(
    source: ViewSource,
    snapshot: ViewSnapshot,
    source_revs: Mapping[str, str],
    viewer: Viewer,
    audience: str,
) -> dict[str, Any]:
    progress = evaluate_source(source)
    customer = audience == "customer"
    audit = audience == "internal_audit" and viewer.internal_audit
    evidence_map = source.evidence_map()
    open_items = render_open_items(source, progress, audience=audience, viewer=viewer, online=True)
    open_task_ids = {task.task_id for task in source.tasks if task.is_open()}
    responsibilities = []
    for item in open_items:
        task_ref = item.get("itemId") if item.get("kind") == "task" else None
        if customer:
            responsibility = {
                "title": item.get("title", ""),
                "responsibleRole": item.get("responsibleRole", ""),
                "nextAction": item.get("nextAction", item.get("status", "")),
                "impact": item.get("impact", ""),
            }
        else:
            responsibility = {
                "itemId": item.get("itemId", ""),
                "kind": item.get("kind", ""),
                "title": item.get("title", ""),
                "owner": item.get("owner", ""),
                "ownerRole": item.get("ownerRole", ""),
                "nextAction": item.get("nextAction", ""),
                "goalId": item.get("goalId", ""),
                "capabilityId": item.get("capabilityId", ""),
                "requiredInputs": item.get("requiredInputs", []),
                "blockers": item.get("blockers", []),
                "evidenceAliases": item.get("evidenceAliases", []),
            }
        if task_ref:
            responsibility[_TASK_REF_KEY] = str(task_ref)
        responsibilities.append(responsibility)
    dependency_results = []
    for dep in sorted(source.dependencies, key=lambda item: item.dep_id):
        refs = source.evidence_aliases(dep.evidence_refs)
        if customer:
            entry = {
                "result": dep.conclusion or dep.result or ("已结" if dep.closed else "待核实"),
                "applicableVersion": dep.applicable_version,
                "effective": bool(dep.closed),
                "evidenceAliases": refs,
            }
        else:
            evidence_available = all(
                (ref in evidence_map and evidence_map[ref].available and evidence_map[ref].verified)
                for ref in dep.evidence_refs
            ) if dep.evidence_refs else True
            entry = {
                "depId": dep.dep_id,
                "ref": dep.ref,
                "kind": dep.kind,
                "closed": dep.closed,
                "result": dep.result,
                "applicableVersion": dep.applicable_version,
                "conclusion": dep.conclusion,
                "evidenceAliases": refs,
                "evidenceAvailable": evidence_available,
                "nextOwner": dep.next_owner,
                "note": dep.note,
            }
        dependency_results.append(entry)
    rights_out = []
    for right in sorted(source.rights, key=lambda item: item.right_id):
        public = right.public_dict()
        if customer:
            if right.task_id and right.task_id not in open_task_ids:
                continue
            entry = {
                "state": right.state,
                "responsibleRole": role_label(right.owner_role),
                "nextAction": right.next_action,
            }
        else:
            if not audit and right.task_id and right.task_id not in open_task_ids:
                # User-facing handoff never lists closed task rights.
                continue
            entry = {
                "rightId": public["rightId"],
                "taskId": public["taskId"],
                "state": public["state"],
                "ownerRole": public["ownerRole"],
                "holder": public["holder"],
                "nextAction": public["nextAction"],
                "note": public["note"],
            }
        if right.task_id:
            entry[_TASK_REF_KEY] = str(right.task_id)
        rights_out.append(entry)
    pending_verification = []
    for gap in progress["gaps"]:
        if gap["type"] not in {"missing_evidence", "conflict"}:
            continue
        if customer:
            pending_verification.append(
                {
                    "label": gap["label"],
                    "message": gap["customer_message"],
                    "responsibleRole": role_label(gap["owner_role"]),
                    "nextAction": gap["next_action"],
                }
            )
        else:
            pending_verification.append(
                {
                    "id": gap["target_id"],
                    "label": gap["label"],
                    "message": gap["message"],
                    "supplementOwner": gap["owner"],
                    "supplementRole": role_label(gap["owner_role"]),
                    "reverifyMethod": "补齐或核对两稿后按当前门重新验证",
                    "evidenceAliases": source.evidence_aliases(gap["evidence_ids"]),
                    "reverifyImpact": gap["reverify_impact"],
                }
            )
    for acc in sorted(source.acceptances, key=lambda item: item.acceptance_id):
        if not acc.reverify_required:
            continue
        aliases = source.evidence_aliases(acc.evidence_refs)
        _, missing, mismatches = evidence_matches(source, acc)
        if not missing and not mismatches:
            continue
        if customer:
            pending_verification.append(
                {
                    "label": "待验证",
                    "message": "原件不可用，待补件后重新验证",
                    "responsibleRole": role_label(acc.supplement_owner or "maintainer"),
                    "nextAction": "补证",
                }
            )
        else:
            pending_verification.append(
                {
                    "id": acc.acceptance_id,
                    "label": "待验证",
                    "message": "原件不可用，待补件后重新验证",
                    "supplementOwner": acc.supplement_owner or "maintainer",
                    "supplementRole": role_label(acc.supplement_owner or "maintainer"),
                    "reverifyMethod": "补齐原件后重新验证",
                    "evidenceAliases": aliases,
                    "reverifyImpact": "当前要求重验，原件不可用，不能复用通过结果",
                }
            )
    takeover_suggestions = []
    for item in open_items:
        task_ref = item.get("itemId") if item.get("kind") == "task" else None
        if customer:
            suggestion = {
                "target": item.get("title", ""),
                "suggestedRole": item.get("responsibleRole", ""),
                "nextAction": item.get("nextAction", item.get("status", "")),
            }
        else:
            suggestion = {
                "target": item.get("title", ""),
                "suggestedOwner": item.get("owner", ""),
                "suggestedOwnerRole": item.get("ownerRole", ""),
                "nextAction": item.get("nextAction", ""),
                "evidenceAliases": item.get("evidenceAliases", []),
            }
        if task_ref:
            suggestion[_TASK_REF_KEY] = str(task_ref)
        takeover_suggestions.append(suggestion)
    necessary_refs = sorted(
        {
            ref
            for item in responsibilities
            for ref in item.get("evidenceAliases", [])
        }
        | {
            ref
            for dep in dependency_results
            for ref in dep.get("evidenceAliases", [])
        }
        | {
            ref
            for item in pending_verification
            for ref in item.get("evidenceAliases", [])
        }
    )
    risks = [
        {
            "impact": gap["customer_message"] if customer else gap["message"],
            "decisionOwnerRole": role_label(gap["decision_owner"]) if customer else gap["decision_owner"],
            "nextAction": gap["next_action"],
        }
        for gap in progress["gaps"]
        if gap["type"] == "overdue"
    ]
    return {
        "kind": HANDOFF_REPORT,
        "snapshotId": snapshot.snapshot_id,
        "openResponsibilities": responsibilities,
        "dependencyResults": dependency_results,
        "rights": rights_out,
        "pendingVerification": pending_verification,
        "takeoverSuggestions": takeover_suggestions,
        "necessaryEvidenceRefs": necessary_refs,
        "risks": risks,
        "tokensIncluded": False,
        "redactedSensitive": True,
        "sourceRefs": {
            "responsibilities": sorted(open_task_ids),
            "dependencies": [dep.dep_id for dep in source.dependencies],
            "rights": [right.right_id for right in source.rights],
        },
        "sourceRevs": dict(sorted((str(k), str(v)) for k, v in source_revs.items())),
    }


def _build_verification_summary(
    source: ViewSource,
    snapshot: ViewSnapshot,
    source_revs: Mapping[str, str],
    viewer: Viewer,
    audience: str,
    *,
    substantive_changed: set[str],
) -> dict[str, Any]:
    customer = audience == "customer"
    evidence_map = source.evidence_map()
    spec_map = source.spec_map()
    items: list[dict[str, Any]] = []
    acceptance_conclusions: list[dict[str, Any]] = []
    reverify_items: list[dict[str, Any]] = []
    applicable_versions: dict[str, Any] = {}
    for req in sorted(source.requirements, key=lambda item: item.requirement_id):
        applicable_versions[req.requirement_id] = {
            "descriptionRev": req.description_rev,
            "substantiveRev": req.substantive_rev,
            "specVersions": {
                sid: (spec_map[sid].version if sid in spec_map else "missing") for sid in req.spec_ids
            },
        }
    for cap in sorted(source.capabilities, key=lambda item: item.capability_id):
        if not cap.audience_visible:
            continue
        linked_acceptances = sorted(
            [
                acc
                for acc in source.acceptances
                if acc.acceptance_id in cap.acceptance_ids or acc.capability_id == cap.capability_id
            ],
            key=lambda item: item.acceptance_id,
        )
        related_reqs = sorted(
            {acc.requirement_id for acc in linked_acceptances if acc.requirement_id}
            | set(cap.requirement_ids)
            | {req.requirement_id for req in source.requirements if cap.capability_id in req.capability_ids}
        )
        gate_paused = bool(set(related_reqs) & substantive_changed)
        conclusions = []
        missing_ids: list[str] = []
        conflict_ids: list[str] = []
        any_reverify_required = False
        accepted_effective = 0
        accepted_evidence_ok = 0
        for acc in linked_acceptances:
            is_accepted = acc.decision == "accepted" and acc.effective
            conclusion = {
                "acceptanceId": acc.acceptance_id,
                "decision": acc.decision,
                "applicableVersion": acc.applicable_version,
                "verifiedAt": acc.verified_at,
                "outcomeAlias": source.outcome_label(acc),
                "evidenceAliases": source.evidence_aliases(acc.evidence_refs),
                "effective": acc.effective,
            }
            conclusions.append(conclusion)
            acceptance_conclusions.append(conclusion)
            if not is_accepted:
                continue
            accepted_effective += 1
            _, missing, mismatches = evidence_matches(source, acc)
            missing_ids.extend(missing)
            conflict_ids.extend(ref for ref, _, _ in mismatches)
            evidence_ok = not missing and not mismatches
            if acc.conflict:
                conflict_ids.append(acc.acceptance_id)
                evidence_ok = False
            if acc.reverify_required:
                any_reverify_required = True
            if evidence_ok and not acc.conflict:
                accepted_evidence_ok += 1
        can_reuse_pass = False
        if not linked_acceptances:
            worst_status = "no_acceptance"
            reverifiable = False
        elif conflict_ids:
            worst_status = "conflict"
            reverifiable = False
        elif any_reverify_required:
            worst_status = "reverify_required" if not missing_ids else "original_unavailable"
            reverifiable = not missing_ids
        elif missing_ids:
            worst_status = "original_unavailable"
            reverifiable = False
        elif accepted_effective and accepted_evidence_ok == accepted_effective and not any(
            acc.conflict for acc in linked_acceptances
        ):
            worst_status = "verified_available"
            reverifiable = True
            can_reuse_pass = True
        else:
            worst_status = "not_accepted"
            reverifiable = False
        if gate_paused:
            worst_status = "gate_paused"
            can_reuse_pass = False
        if worst_status == "verified_available":
            status_label = "已验收且原件可用"
            note = "验收结论可查，原件已核"
        elif worst_status == "reverify_required":
            status_label = "当前要求重验"
            note = "适用版本要求重新验证，不得仅凭旧结论放行"
        elif worst_status == "original_unavailable":
            status_label = "缺原件待核"
            note = "旧验收结论可查；当前缺原件，不能复用通过结果"
        elif worst_status == "conflict":
            status_label = "冲突待核对"
            note = "摘要或正文冲突，需核对后重验"
        elif worst_status == "gate_paused":
            status_label = "受影响门已暂停"
            note = "实质条款已变更，受影响门暂停，需重新评估与验证"
        elif worst_status == "no_acceptance":
            status_label = "尚无验收结论"
            note = "缺少有效验收"
        else:
            status_label = "未通过"
            note = "验收未通过"
        title = (cap.customer_summary or CUSTOMER_FALLBACK_SUMMARY) if customer else cap.title
        item = {
            "capabilityId": cap.capability_id,
            "title": title,
            "requirementIds": related_reqs,
            "applicableVersion": conclusions[0]["applicableVersion"] if conclusions else "",
            "acceptanceConclusions": conclusions,
            "reverifiable": reverifiable,
            "reverifyStatus": worst_status,
            "reverifyStatusLabel": status_label,
            "canReusePass": bool(can_reuse_pass and not gate_paused),
            "missingEvidence": sorted(set(source.evidence_aliases(missing_ids))),
            "conflictEvidence": sorted(set(source.evidence_aliases(conflict_ids))),
            "gatePaused": gate_paused,
            "note": note,
        }
        if customer:
            customer_item = {
                "title": title,
                "reverifyStatusLabel": status_label,
                "canReusePass": bool(can_reuse_pass and not gate_paused),
                "outcomes": [
                    {
                        "outcomeAlias": conclusion["outcomeAlias"],
                        "applicableVersion": conclusion["applicableVersion"],
                        "evidenceAliases": conclusion["evidenceAliases"],
                    }
                    for conclusion in conclusions
                    if conclusion["decision"] == "accepted"
                ],
                "note": note,
            }
            items.append(customer_item)
        else:
            items.append(item)
        if worst_status not in {"verified_available"}:
            revert_item = {
                "title": title,
                "statusLabel": status_label,
                "note": note,
                "missingEvidence": sorted(set(source.evidence_aliases(missing_ids + conflict_ids))),
                "gatePaused": gate_paused,
            }
            if not customer:
                revert_item.update(
                    {
                        "capabilityId": cap.capability_id,
                        "requirementIds": related_reqs,
                        "reverifyStatus": worst_status,
                        "reverifiable": reverifiable,
                    }
                )
            reverify_items.append(revert_item)
    return {
        "kind": VERIFICATION_SUMMARY,
        "snapshotId": snapshot.snapshot_id,
        "applicableVersions": applicable_versions if not customer else {},
        "items": items,
        "acceptanceConclusions": [
            {
                "outcomeAlias": conclusion["outcomeAlias"],
                "decision": conclusion["decision"],
                "applicableVersion": conclusion["applicableVersion"],
                "evidenceAliases": conclusion["evidenceAliases"],
            }
            if customer
            else conclusion
            for conclusion in acceptance_conclusions
        ],
        "reverifyItems": reverify_items,
        "sourceRefs": {
            "requirements": {req.requirement_id: req.description_rev for req in source.requirements},
            "acceptances": [acc.acceptance_id for acc in source.acceptances],
            "evidence": sorted(evidence_map),
        },
        "sourceRevs": dict(sorted((str(k), str(v)) for k, v in source_revs.items())),
    }


def build_projection_content(
    kind: str,
    source: ViewSource,
    snapshot: ViewSnapshot,
    source_revs: Mapping[str, str],
    viewer: Viewer,
    audience: str,
    *,
    substantive_changed: set[str] | None = None,
) -> dict[str, Any]:
    kind = normalize_kind(kind)
    substantive = set(substantive_changed or set())
    if kind == TASK_PACKET:
        content = _build_task_packet(source, snapshot, source_revs, viewer, audience)
    elif kind == STATUS_REPORT:
        content = _build_status_report(source, snapshot, source_revs, viewer, audience)
    elif kind == TRACE_MATRIX:
        content = _build_trace_matrix(source, snapshot, source_revs, viewer, audience)
    elif kind == HANDOFF_REPORT:
        content = _build_handoff_report(source, snapshot, source_revs, viewer, audience)
    elif kind == VERIFICATION_SUMMARY:
        content = _build_verification_summary(
            source, snapshot, source_revs, viewer, audience, substantive_changed=substantive
        )
    else:
        raise ViewError(INVALID_ARGUMENT, f"未知投影类型：{kind!r}", rule="projection_kind_unknown")
    return sanitize_projection_capabilities(content, viewer=viewer, audience=audience, source=source)


# ---------------------------------------------------------------------------
# Capability-based projection stripping (view.evidence / view.technical_details)
# ---------------------------------------------------------------------------

_DROP = object()


def _projection_reference_sets(
    source: ViewSource,
) -> tuple[set[str], set[str], set[str]]:
    evidence_ids = {item.evidence_id for item in source.evidence}
    evidence_aliases = {item.short_alias() for item in source.evidence if item.short_alias()}
    acceptance_ids = {item.acceptance_id for item in source.acceptances}
    evidence_ids.update(str(ref) for acc in source.acceptances for ref in acc.evidence_refs)
    evidence_ids.update(str(ref) for task in source.tasks for ref in task.evidence_refs)
    evidence_ids.update(str(ref) for dep in source.dependencies for ref in dep.evidence_refs)
    evidence_ids.update(str(ref) for conflict in source.conflicts for ref in conflict.evidence_ids)
    return evidence_ids, evidence_aliases, acceptance_ids


def _sanitize_projection_node(
    value: Any,
    *,
    drop_keys: set[str],
    drop_strings: set[str],
    source_drop: set[str],
) -> Any:
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            if key_str == _TASK_REF_KEY:
                result[key] = item
                continue
            if key_str in drop_keys and not (key_str == "nextOwner" and isinstance(item, dict)):
                continue
            if key_str in {"evidenceAliases", "necessaryEvidenceRefs", "missingEvidence", "conflictEvidence"}:
                # Already resolved from explicit, safe labels. A public label
                # can equal a short logical ID such as E1.
                result[key] = item
                continue
            if key_str == "sourceRefs" and isinstance(item, Mapping):
                refs: dict[str, Any] = {}
                for sub_key, sub_item in item.items():
                    if str(sub_key) in source_drop:
                        continue
                    cleaned = _sanitize_projection_node(
                        sub_item,
                        drop_keys=drop_keys,
                        drop_strings=drop_strings,
                        source_drop=source_drop,
                    )
                    if cleaned is not _DROP:
                        refs[sub_key] = cleaned
                result[key] = refs
                continue
            cleaned = _sanitize_projection_node(
                item,
                drop_keys=drop_keys,
                drop_strings=drop_strings,
                source_drop=source_drop,
            )
            if cleaned is not _DROP:
                result[key] = cleaned
        return result
    if isinstance(value, list):
        cleaned_list = []
        for item in value:
            cleaned = _sanitize_projection_node(
                item,
                drop_keys=drop_keys,
                drop_strings=drop_strings,
                source_drop=source_drop,
            )
            if cleaned is not _DROP:
                cleaned_list.append(cleaned)
        return cleaned_list
    if isinstance(value, str) and value in drop_strings:
        return _DROP
    return value


def sanitize_projection_capabilities(
    value: Any,
    *,
    viewer: Viewer,
    audience: str,
    source: ViewSource,
) -> Any:
    """Strip evidence/technical identifiers a viewer is not capable of seeing."""

    customer = audience == "customer"
    has_evidence = CAP_EVIDENCE in viewer.capabilities
    has_technical = CAP_TECHNICAL in viewer.capabilities and not customer
    evidence_ids, evidence_aliases, acceptance_ids = _projection_reference_sets(source)
    drop_keys: set[str] = set()
    drop_strings: set[str] = set()
    source_drop: set[str] = set()
    if CAP_OPEN_ITEMS not in viewer.capabilities:
        drop_keys.update({"taskIds", "openTaskIds", "taskId"})
    if CAP_GAPS not in viewer.capabilities:
        drop_keys.update({"gapIds", "risks"})
    if not has_evidence:
        drop_keys.update(_EVIDENCE_KEYS)
        drop_strings.update(evidence_ids)
        drop_strings.update(evidence_aliases)
        drop_strings.update(acceptance_ids)
        source_drop.update({"acceptances", "evidence", "traces"})
    if not has_technical:
        drop_keys.update(_TECHNICAL_KEYS)
        drop_keys.add("interfaces")
        drop_strings.update(evidence_ids)
        drop_strings.update(acceptance_ids)
        source_drop.update({"acceptances", "evidence", "traces"})
    if customer:
        drop_keys.update(_TECHNICAL_KEYS)
    if not drop_keys and not drop_strings and not source_drop:
        return value
    cleaned = _sanitize_projection_node(
        value,
        drop_keys=drop_keys,
        drop_strings=drop_strings,
        source_drop=source_drop,
    )
    return {} if cleaned is _DROP else cleaned


def strip_internal_tags(value: Any) -> Any:
    """Remove internal pre-delivery task binding tags before content is returned."""

    if isinstance(value, dict):
        return {
            key: strip_internal_tags(item)
            for key, item in value.items()
            if str(key) != _TASK_REF_KEY
        }
    if isinstance(value, list):
        return [strip_internal_tags(item) for item in value]
    return value


# ---------------------------------------------------------------------------
# Delivery-time filtering (re-check audience + current open set + secrets)
# ---------------------------------------------------------------------------


def _secret_values(source: ViewSource) -> set[str]:
    return {right.token for right in source.rights if right.token}


def _strip_secrets(value: Any, secrets: set[str]) -> Any:
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if any(word in lowered for word in _SECRET_KEY_WORDS):
                continue
            result[key] = _strip_secrets(item, secrets)
        return result
    if isinstance(value, list):
        return [_strip_secrets(item, secrets) for item in value]
    if isinstance(value, str) and secrets:
        text = value
        for secret in secrets:
            if secret and secret in text:
                text = text.replace(secret, "[已脱敏]")
        return text
    return value


def _scrub_delivery(
    value: Any,
    *,
    closed_ids: set[str],
    closed_reasons: set[str],
    customer: bool,
    technical: bool,
    secrets: set[str],
) -> Any:
    if isinstance(value, dict):
        if value.get("closed") is True:
            return None
        task_ref = value.get(_TASK_REF_KEY)
        if task_ref is not None and str(task_ref) in closed_ids:
            return None
        for key in ("taskId", "task_id"):
            if value.get(key) in closed_ids:
                return None
        result: dict[str, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            if key_str == _TASK_REF_KEY:
                continue
            if key_str in _CLOSED_KEYS:
                continue
            if any(word in key_str.lower() for word in _SECRET_KEY_WORDS):
                continue
            if (
                (customer or not technical)
                and key_str in _TECHNICAL_KEYS
                and not (key_str == "nextOwner" and isinstance(item, dict))
            ):
                continue
            if key_str in {"taskIds", "task_ids"} and isinstance(item, list):
                filtered = [
                    entry
                    for entry in item
                    if str(entry) not in closed_ids
                    and (not isinstance(entry, dict) or entry.get("taskId") not in closed_ids)
                ]
                if filtered or not item:
                    result[key] = _scrub_delivery(
                        filtered,
                        closed_ids=closed_ids,
                        closed_reasons=closed_reasons,
                        customer=customer,
                        technical=technical,
                        secrets=secrets,
                    )
                continue
            scrubbed = _scrub_delivery(
                item,
                closed_ids=closed_ids,
                closed_reasons=closed_reasons,
                customer=customer,
                technical=technical,
                secrets=secrets,
            )
            if scrubbed is not None:
                result[key] = scrubbed
        return result
    if isinstance(value, list):
        result_list = []
        for item in value:
            if isinstance(item, str) and (item in closed_ids or item in closed_reasons):
                continue
            scrubbed = _scrub_delivery(
                item,
                closed_ids=closed_ids,
                closed_reasons=closed_reasons,
                customer=customer,
                technical=technical,
                secrets=secrets,
            )
            if scrubbed is not None:
                result_list.append(scrubbed)
        return result_list
    if isinstance(value, str):
        text = value
        for closed_id in closed_ids:
            if closed_id and len(closed_id) >= 3 and closed_id in text:
                # Drop the field/entry instead of leaving a placeholder that
                # would reveal a closed item ever existed.
                return None
        for reason in closed_reasons:
            if reason and len(reason) >= 4 and reason in text:
                return None
        for secret in secrets:
            if secret and secret in text:
                text = text.replace(secret, "[已脱敏]")
        return text
    return value


def deliver_projection(
    content: Mapping[str, Any],
    *,
    source: ViewSource,
    current_open_ids: Iterable[str],
    audience: str,
    viewer: Viewer,
    extra_closed_ids: Iterable[str] = (),
    extra_closed_reasons: Iterable[str] = (),
    current_source: ViewSource | None = None,
) -> dict[str, Any]:
    """Apply delivery-time audience filter, current open-set intersection and secret strip."""

    customer = audience == "customer"
    technical = CAP_TECHNICAL in viewer.capabilities and not customer
    audit = audience == "internal_audit" and viewer.internal_audit
    current = current_source or source
    open_ids = {str(item) for item in current_open_ids}
    all_ids = (
        set(source.all_task_ids())
        | set(current.all_task_ids())
        | {str(item) for item in extra_closed_ids}
    )
    closed_ids = set() if audit else (all_ids - open_ids)
    closed_reasons = set() if audit else {
        task.close_reason for task in source.tasks if (not task.is_open()) and task.close_reason
    } | {
        task.close_reason for task in current.tasks if (not task.is_open()) and task.close_reason
    } | {str(item) for item in extra_closed_reasons if str(item)}
    secrets = _secret_values(source) | _secret_values(current)
    payload = deep_copy_json(content)
    payload = _strip_secrets(payload, secrets)
    if not audit:
        payload = _scrub_delivery(
            payload,
            closed_ids=closed_ids,
            closed_reasons=closed_reasons,
            customer=customer,
            technical=technical,
            secrets=secrets,
        )
    payload = strip_internal_tags(payload)
    payload = sanitize_projection_capabilities(payload, viewer=viewer, audience=audience, source=source)
    if customer:
        # Customer never receives binding proof or internal technical ids.
        payload = _customer_delivery(payload)
    if payload.get("kind") == HANDOFF_REPORT:
        _recompute_handoff_evidence(payload)
    return strip_internal_tags(payload)


def _recompute_handoff_evidence(content: dict[str, Any]) -> None:
    refs: set[str] = set()
    for section in ("openResponsibilities", "dependencyResults", "pendingVerification"):
        for item in content.get(section) or []:
            if not isinstance(item, Mapping):
                continue
            for ref in item.get("evidenceAliases", []) or []:
                if str(ref):
                    refs.add(str(ref))
    if "necessaryEvidenceRefs" in content:
        content["necessaryEvidenceRefs"] = sorted(refs)
    source_refs = content.get("sourceRefs")
    if isinstance(source_refs, dict) and "rights" in source_refs:
        source_refs["rights"] = [
            str(item["rightId"])
            for item in content.get("rights") or []
            if isinstance(item, Mapping) and item.get("rightId")
        ]


def _customer_delivery(value: Any) -> Any:
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key in {"decisionId", "gapId", "capabilityId", "scopeId", "acceptanceId", "sourceRefs", "sourceRevs"}:
                continue
            if key == "requirementId" and not _is_public_id_field(key, item):
                continue
            result[key] = _customer_delivery(item)
        return result
    if isinstance(value, list):
        return [_customer_delivery(item) for item in value]
    return value


def _is_public_id_field(key: str, value: Any) -> bool:
    # Work item identifiers on the trace matrix are public contract identifiers.
    return key in {"requirementId", "workItem", "outcomeAlias"} and isinstance(value, str) and bool(value)


def projection_key(
    *,
    project: str,
    kind: str,
    snapshot: ViewSnapshot,
    source_revs: Mapping[str, str],
    audience: str,
    capabilities: Iterable[str],
    template_rev: str,
    generator_version: str,
    current_open_set_version: int | None = None,
    delivery_snapshot_id: str | None = None,
) -> str:
    material = {
        "project": project,
        "kind": kind,
        "snapshot": snapshot.to_dict(),
        "deliverySnapshotId": delivery_snapshot_id or snapshot.snapshot_id,
        "sourceRevs": dict(sorted((str(k), str(v)) for k, v in source_revs.items())),
        "audience": audience,
        "capabilities": sorted(str(c) for c in capabilities),
        "templateRev": str(template_rev),
        "generatorVersion": str(generator_version),
        "openSetVersion": (
            int(current_open_set_version)
            if current_open_set_version is not None
            else snapshot.open_set_version
        ),
    }
    return digest_of(material)


def projection_digest(content: Mapping[str, Any]) -> str:
    return digest_of(deep_copy_json(content))


def requirement_change_summary(previous: ViewSource | None, current: ViewSource) -> dict[str, Any]:
    """Classify requirement edits (S08): description-only vs substantive."""

    if previous is None:
        return {"descriptionOnly": [], "substantive": [], "changed": []}
    prev_map = previous.requirement_map()
    description_only: list[str] = []
    substantive: list[str] = []
    changed: list[str] = []
    for req in sorted(current.requirements, key=lambda item: item.requirement_id):
        old = prev_map.get(req.requirement_id)
        if old is None:
            substantive.append(req.requirement_id)
            changed.append(req.requirement_id)
            continue
        if (
            req.description_rev == old.description_rev
            and req.substantive_rev == old.substantive_rev
            and req.description == old.description
            and req.clauses == old.clauses
            and req.title == old.title
        ):
            continue
        changed.append(req.requirement_id)
        semantic_changed = (
            req.substantive_rev != old.substantive_rev
            or req.clauses != old.clauses
            or req.title != old.title
        )
        if semantic_changed:
            substantive.append(req.requirement_id)
        else:
            description_only.append(req.requirement_id)
    return {"descriptionOnly": description_only, "substantive": substantive, "changed": changed}


def impact_notice(kind: str, change: Mapping[str, Any]) -> dict[str, Any] | None:
    substantive = list(change.get("substantive", []))
    if not substantive:
        return None
    return {
        "kind": kind,
        "type": "substantive_clause_change",
        "message": f"实质条款变更影响：{', '.join(substantive)}；受影响门已暂停，需重新评估与验证",
        "affected": substantive,
        "gatesPaused": substantive,
    }

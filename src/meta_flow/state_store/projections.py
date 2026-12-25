"""Derived projections from the single authoritative store.

Task packages, status reports, trace matrices, handoff reports and
verification summaries are generated from one snapshot + effective business
facts; there is no hand-edited copy.  Unaffected conclusions, responsibilities
and evidence IDs keep identical values when a single body changes.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from .checkpoint import compute_business, latest_checkpoint_row
from .errors import StateStoreError
from .store import StateStore
from .util import CHECKPOINT_SCHEMA, canonical_json, digest_of, utc_now


def _source_info(store: StateStore, project: str) -> Dict[str, Any]:
    snapshot = store.snapshot(project)
    row = latest_checkpoint_row(store, project)
    checkpoint_info: Optional[Dict[str, Any]] = None
    if row is not None:
        import json

        payload = json.loads(row["payload"])
        checkpoint_info = {
            "revision": int(payload["revision"]),
            "snapshotId": payload["snapshotId"],
            "digest": payload["digest"],
            "exported": bool(row["exported"]),
        }
    return {
        "runtimeRevision": snapshot["seq"],
        "generation": snapshot["generation"],
        "snapshot": checkpoint_info,
    }


def build_projections(store: StateStore, project: str) -> Dict[str, Any]:
    """Rebuild the five derived projections from authoritative facts."""
    store._check_project(project)
    try:
        business, body_refs = compute_business(store, project)
    except StateStoreError:
        raise
    source = _source_info(store, project)
    todos = business.get("todos", [])
    dependencies = business.get("dependencies", [])
    goals = business.get("goals", [])
    requirements = business.get("requirements", [])
    decisions = business.get("decisions", [])
    conclusions = business.get("effectiveConclusions", [])
    responsibilities = business.get("responsibilities", [])
    gaps = business.get("inputGaps", [])
    blocked = business.get("dispatchBlocked", [])

    task_packages = []
    for todo in sorted(todos, key=lambda t: t["id"]):
        task_packages.append(
            {
                "taskId": todo["id"],
                "stage": todo.get("stage"),
                "continuation": todo.get("continuation"),
                "scope": todo.get("scope"),
                "ownerRole": todo.get("ownerRole"),
                "assignee": todo.get("assignee"),
                "nextStep": todo.get("nextStep"),
                "requiredInputs": todo.get("requiredInputs", []),
                "blocker": todo.get("blocker"),
                "inputGaps": [g for g in gaps if g.get("workId") == todo["id"]],
                "dispatchBlocked": [b for b in blocked if b.get("workId") == todo["id"]],
                "bodyRefs": [b for b in body_refs if b.get("owner", {}).get("id") == todo["id"]],
            }
        )

    status_report = {
        "project": business.get("project", {}),
        "counts": {
            "goals": len(goals),
            "requirements": len(requirements),
            "decisions": len(decisions),
            "openTodos": len(todos),
            "responsibilities": len(responsibilities),
            "dependencies": len(dependencies),
            "effectiveConclusions": len(conclusions),
            "inputGaps": len(gaps),
            "dispatchBlocked": len(blocked),
        },
        "openTodos": [
            {
                "id": todo["id"],
                "stage": todo.get("stage"),
                "assignee": todo.get("assignee"),
                "nextStep": todo.get("nextStep"),
                "blocker": todo.get("blocker"),
            }
            for todo in sorted(todos, key=lambda t: t["id"])
        ],
        "inputGaps": gaps,
        "dispatchBlocked": blocked,
    }

    trace_rows: List[Dict[str, Any]] = []
    for requirement in sorted(requirements, key=lambda r: r["id"]):
        rid = requirement["id"]
        linked_goals = sorted(
            goal["id"]
            for goal in goals
            if any(
                (ref.get("id") if isinstance(ref, dict) else ref) == rid
                for ref in goal.get("requirementRefs", []) or []
            )
        )
        linked_decisions = sorted(
            {
                ref.get("id") if isinstance(ref, dict) else ref
                for goal in goals
                if goal["id"] in linked_goals
                for ref in goal.get("decisionRefs", []) or []
            }
            - {None}
        )
        linked_conclusions = sorted(
            conclusion["id"]
            for conclusion in conclusions
            if rid in {
                (ref.get("id") if isinstance(ref, dict) else ref)
                for ref in conclusion.get("requirementRefs", []) or []
            }
            or not conclusion.get("requirementRefs")
        )
        evidence_ids = sorted(
            {
                str(ev.get("logicalId"))
                for conclusion in conclusions
                if conclusion["id"] in linked_conclusions
                for ev in conclusion.get("evidence", []) or []
            }
        )
        trace_rows.append(
            {
                "requirementId": rid,
                "title": requirement.get("title") or requirement.get("statement"),
                "goalIds": linked_goals,
                "decisionIds": linked_decisions,
                "conclusionIds": linked_conclusions,
                "evidenceIds": evidence_ids,
            }
        )

    handoff_report = {
        "openResponsibilities": [
            {
                "workId": todo["id"],
                "scope": todo.get("scope"),
                "ownerRole": todo.get("ownerRole"),
                "assignee": todo.get("assignee"),
                "nextStep": todo.get("nextStep"),
                "requiredInputs": todo.get("requiredInputs", []),
                "blocker": todo.get("blocker"),
            }
            for todo in sorted(todos, key=lambda t: t["id"])
        ],
        "explicitResponsibilities": sorted(responsibilities, key=lambda r: r["id"]),
        "dependencies": sorted(dependencies, key=lambda d: d["id"]),
        "inputGaps": gaps,
        "dispatchBlocked": blocked,
        "bodyRefs": body_refs,
    }

    verification_summary = {
        "conclusions": [
            {
                "id": conclusion["id"],
                "capability": conclusion.get("capability"),
                "acceptanceDecision": conclusion.get("acceptanceDecision"),
                "applicableVersion": conclusion.get("applicableVersion"),
                "evidence": [
                    {
                        "logicalId": ev.get("logicalId") or ev.get("id"),
                        "digest": ev.get("digest"),
                    }
                    for ev in conclusion.get("evidence", []) or []
                ],
                "pendingExternalActions": conclusion.get("pendingExternalActions", []),
            }
            for conclusion in sorted(conclusions, key=lambda c: c["id"])
        ],
        "openInputGaps": gaps,
    }

    projections = {
        "task_packages": task_packages,
        "status_report": status_report,
        "trace_matrix": trace_rows,
        "handoff_report": handoff_report,
        "verification_summary": verification_summary,
    }
    return {
        "derived": True,
        "source": source,
        "generatedAt": utc_now(),
        "projections": projections,
        "projectionDigests": {
            name: digest_of(value) for name, value in sorted(projections.items())
        },
    }

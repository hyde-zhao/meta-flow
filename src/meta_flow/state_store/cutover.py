"""Cutover protocol: seal old writer, register new generation, rollback safely.

Steps follow SPEC-R5-STORE: prepare (quiesce + baseline), seal (verify source
not drifted, update recovery point), activate (verify uniqueness, bump
generation once, record recovery source), rollback (three-way comparison,
preserve new facts or stay read-only).  External uniqueness/隔离 checks are
injected through ``facts`` doubles so unit tests stay deterministic.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Tuple

from .checkpoint import (
    compute_business,
    latest_checkpoint_row,
    snapshot_barrier,
    snapshot_status,
)
from .errors import (
    INVALID_REQUEST,
    QUARANTINE,
    StateStoreError,
)
from .store import StateStore
from .util import canonical_json, digest_of, utc_now

CUTOVER_STEPS = ("prepare", "seal", "activate", "rollback", "abort_prepare")


def _cutover_state(store: StateStore) -> Dict[str, Any]:
    raw = store._meta_get("cutover_state")
    return json.loads(raw) if raw else {}


def _save_state(store: StateStore, state: Dict[str, Any]) -> None:
    store._meta_set("cutover_state", canonical_json(state))


def _log(
    store: StateStore,
    step: str,
    status: str,
    generation: int,
    request_id: Optional[str],
    detail: Dict[str, Any],
) -> None:
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO cutover_log(project, step, status, generation, request_id, recorded_at, detail) "
            "VALUES(?,?,?,?,?,?,?)",
            (store.project, step, status, generation, request_id, utc_now(), canonical_json(detail)),
        )


def _recoverable_point(store: StateStore, project: str) -> Optional[Dict[str, Any]]:
    row = latest_checkpoint_row(store, project)
    if row is None:
        return None
    payload = json.loads(row["payload"])
    return {
        "revision": int(payload["revision"]),
        "snapshotId": payload["snapshotId"],
        "digest": payload["digest"],
        "exported": bool(row["exported"]),
    }


def _result(
    store: StateStore,
    project: str,
    step: str,
    status: str,
    *,
    differences: Optional[List[Dict[str, Any]]] = None,
    baseline: Optional[Dict[str, Any]] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "project": project,
        "step": step,
        "stage": step,
        "status": status,
        "generation": store.generation,
        "phase": store.phase,
        "differences": differences or [],
        "recoverablePoint": _recoverable_point(store, project),
    }
    if baseline is not None:
        out["baseline"] = baseline
    if extra:
        for key, value in extra.items():
            out[key] = value
    return out


def cutover(
    store: StateStore,
    project: str,
    manifest_digest: str,
    source_revision: str,
    step: str,
    expected_generation: Optional[int],
    *,
    request_id: Optional[str] = None,
    facts: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    store._check_project(project)
    if step not in CUTOVER_STEPS:
        raise StateStoreError(
            INVALID_REQUEST,
            f"unknown cutover step {step!r}",
            obj="cutover",
            rule="step must be one of prepare|seal|activate|rollback|abort_prepare",
        )
    facts = dict(facts or {})
    state = _cutover_state(store)
    current_generation = store.generation
    phase = store.phase

    if expected_generation is not None and int(expected_generation) != current_generation:
        # A reconnect with the same activation request must not bump again.
        if (
            step == "activate"
            and request_id is not None
            and state.get("activationRequestId") == request_id
            and state.get("activated") is True
        ):
            return _result(
                store,
                project,
                step,
                "ACTIVATED",
                extra={
                    "idempotent": True,
                    "generation": current_generation,
                    "recoverySource": state.get("recoverySource"),
                    "differences": state.get("differences", []),
                },
            )
        # A reconnect with the same rollback request must not bump again either.
        rollback_state = state.get("rollback")
        if (
            step == "rollback"
            and request_id is not None
            and isinstance(rollback_state, dict)
            and rollback_state.get("requestId") == request_id
        ):
            return _result(
                store,
                project,
                step,
                "ROLLED_BACK",
                differences=rollback_state.get("differences", []),
                extra={
                    "idempotent": True,
                    "generation": rollback_state.get("newGeneration", current_generation),
                    "recoverySource": rollback_state.get("recoverySource"),
                    "reason": "rollback already completed for this request; no second generation bump",
                },
            )
        return _result(
            store,
            project,
            step,
            "STALE_GENERATION",
            differences=[
                {
                    "field": "generation",
                    "expected": expected_generation,
                    "current": current_generation,
                }
            ],
        )

    if step == "prepare":
        return _prepare(store, project, manifest_digest, source_revision, request_id, facts)
    if step == "seal":
        return _seal(store, project, manifest_digest, source_revision, request_id, facts, state)
    if step == "activate":
        return _activate(
            store, project, manifest_digest, source_revision, request_id, facts, state
        )
    if step == "rollback":
        return _rollback(store, project, manifest_digest, source_revision, request_id, facts, state)
    return _abort_prepare(store, project, request_id, state)


def _prepare(
    store: StateStore,
    project: str,
    manifest_digest: str,
    source_revision: str,
    request_id: Optional[str],
    facts: Dict[str, Any],
) -> Dict[str, Any]:
    if store.phase not in ("active", "prepared"):
        # sealed / read_only protect the write point; only an active write point
        # (or an idempotent re-entry while already prepared) may prepare.
        _log(store, "prepare", "INVALID_STAGE", store.generation, request_id, {"phase": store.phase})
        return _result(
            store,
            project,
            "prepare",
            "INVALID_STAGE",
            differences=[{"field": "phase", "expected": "active", "current": store.phase}],
            extra={
                "reason": f"cannot prepare cutover from phase {store.phase!r}; "
                "only the active write point may prepare"
            },
        )
    if not manifest_digest or not source_revision:
        raise StateStoreError(
            INVALID_REQUEST,
            "prepare requires manifestDigest and sourceRevision",
            obj="cutover",
            rule="baseline must be identified",
        )
    in_flight = list(facts.get("in_flight") or [])
    if facts.get("rebuild_ok") is False:
        _log(store, "prepare", "BUSY", store.generation, request_id, {"rebuildOk": False})
        return _result(
            store,
            project,
            "prepare",
            "BUSY",
            differences=[{"field": "side_by_side_rebuild", "detail": "rebuild did not succeed"}],
            extra={"reason": "side-by-side rebuild must succeed before old writes are sealed"},
        )
    if in_flight:
        _log(store, "prepare", "BUSY", store.generation, request_id, {"inFlight": in_flight})
        return _result(
            store,
            project,
            "prepare",
            "BUSY",
            differences=[{"field": "in_flight", "items": in_flight}],
            extra={"reason": "cannot isolate old clients/jobs; old write point kept verified active"},
        )
    if facts.get("source_drift"):
        _log(store, "prepare", "STALE", store.generation, request_id, {"drift": True})
        return _result(
            store,
            project,
            "prepare",
            "STALE",
            differences=[{"field": "source", "detail": "source drifted from the approved baseline"}],
            extra={"reason": "source drifted; preparation cancelled, old write point restored"},
        )
    current_seq = store._current_seq()
    if current_seq == 0:
        baseline = dict(
            facts.get("baseline")
            or {
                "kind": "approved_input_set",
                "version": source_revision,
                "digest": manifest_digest,
            }
        )
        baseline.setdefault("kind", "approved_input_set")
        baseline.setdefault("version", source_revision)
        baseline.setdefault("digest", manifest_digest)
    else:
        baseline = {
            "kind": "old_running_watermark",
            "version": source_revision,
            "digest": manifest_digest,
            "watermark": current_seq,
        }
    state = {
        "manifestDigest": manifest_digest,
        "sourceRevision": source_revision,
        "baseline": baseline,
        "requestId": request_id,
        "preparedAt": utc_now(),
        "activated": False,
        "rollback": None,
        "differences": list(facts.get("deltas") or []),
    }
    try:
        state["baseline_business"] = compute_business(store, project)[0]
    except StateStoreError:
        state["baseline_business"] = None
    with store.transaction():
        _save_state(store, state)
        store._meta_set("phase", "prepared")
    _log(store, "prepare", "PREPARED", store.generation, request_id, {"baseline": baseline})
    return _result(
        store,
        project,
        "prepare",
        "PREPARED",
        baseline=baseline,
        differences=state["differences"],
    )


def _cancel_preparation(
    store: StateStore,
    project: str,
    step: str,
    status: str,
    request_id: Optional[str],
    differences: List[Dict[str, Any]],
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    with store.transaction():
        _save_state(store, {})
        store._meta_set("phase", "active")
    _log(store, step, status, store.generation, request_id, {"differences": differences})
    payload = extra or {}
    payload.setdefault("reason", "preparation cancelled before cutover; only verified old write point restored")
    return _result(store, project, step, status, differences=differences, extra=payload)


def _seal(
    store: StateStore,
    project: str,
    manifest_digest: str,
    source_revision: str,
    request_id: Optional[str],
    facts: Dict[str, Any],
    state: Dict[str, Any],
) -> Dict[str, Any]:
    if store.phase != "prepared" or not state:
        return _result(
            store,
            project,
            "seal",
            "INVALID_STAGE",
            differences=[{"field": "phase", "expected": "prepared", "current": store.phase}],
        )
    if state.get("manifestDigest") != manifest_digest or state.get("sourceRevision") != source_revision:
        return _cancel_preparation(
            store,
            project,
            "seal",
            "STALE",
            request_id,
            [{"field": "baseline", "detail": "manifest or source revision differs from prepare"}],
        )
    in_flight = list(facts.get("in_flight") or [])
    if in_flight:
        return _cancel_preparation(
            store,
            project,
            "seal",
            "BUSY",
            request_id,
            [{"field": "in_flight", "items": in_flight}],
        )
    if facts.get("source_drift"):
        return _cancel_preparation(
            store,
            project,
            "seal",
            "STALE",
            request_id,
            [{"field": "source", "detail": "source drifted during seal"}],
        )
    barrier = snapshot_barrier(store, project, "handover")
    if not barrier.get("allowed"):
        msg = "恢复点待更新：recovery point must be updated before sealing"
        return _cancel_preparation(
            store,
            project,
            "seal",
            "RECOVERY_POINT_PENDING",
            request_id,
            [{"field": "recoveryPoint", "detail": msg}],
            extra={"message": msg, "barrier": barrier},
        )
    differences = list(facts.get("deltas") or state.get("differences") or [])
    state = dict(state)
    state["sealedAt"] = utc_now()
    state["sealedSourceRevision"] = source_revision
    state["differences"] = differences
    with store.transaction():
        _save_state(store, state)
        store._meta_set("phase", "sealed")
    _log(store, "seal", "SEALED", store.generation, request_id, {"differences": differences})
    return _result(
        store,
        project,
        "seal",
        "SEALED",
        baseline=state.get("baseline"),
        differences=differences,
        extra={"oldGenerationSealed": store.generation},
    )


def _recovery_baseline(store: StateStore) -> Tuple[str, str, str, str]:
    entities = store.list_entities(store.project)
    relations = store.list_relations(store.project)
    baseline_entities = [
        {"kind": e["kind"], "id": e["id"], "rev": e["rev"], "data": e["data"]} for e in entities
    ]
    for body in store.query_bodies(store.project, include_unassociated=False):
        baseline_entities.append(
            {
                "kind": "body",
                "id": body["id"],
                "version": body["version"],
                "owner": body.get("owner"),
                "field": body.get("field", "body"),
            }
        )
    baseline_relations = [
        {
            "rel": r["rel"],
            "src": r["src"],
            "dst": r["dst"],
            "validFrom": r["validFrom"],
            "rev": r["rev"],
            "data": r["data"],
        }
        for r in relations
    ]
    digest = digest_of({"entities": baseline_entities, "relations": baseline_relations})
    return digest, canonical_json(baseline_entities), canonical_json(baseline_relations), ""


def _activate(
    store: StateStore,
    project: str,
    manifest_digest: str,
    source_revision: str,
    request_id: Optional[str],
    facts: Dict[str, Any],
    state: Dict[str, Any],
) -> Dict[str, Any]:
    if state.get("activationRequestId") == request_id and request_id is not None and state.get("activated"):
        return _result(
            store,
            project,
            "activate",
            "ACTIVATED",
            extra={
                "idempotent": True,
                "recoverySource": state.get("recoverySource"),
                "differences": state.get("differences", []),
            },
        )
    if store.phase != "sealed" or not state:
        return _result(
            store,
            project,
            "activate",
            "INVALID_STAGE",
            differences=[{"field": "phase", "expected": "sealed", "current": store.phase}],
        )
    if state.get("manifestDigest") != manifest_digest or state.get("sourceRevision") != source_revision:
        return _result(
            store,
            project,
            "activate",
            "STALE",
            differences=[{"field": "baseline", "detail": "manifest or source revision differs from seal"}],
        )
    if facts.get("unique_lease") is not True:
        # Missing proof is not proof: only an explicit unique_lease=True from
        # the authority lets activation proceed; otherwise stay sealed.
        _log(
            store,
            "activate",
            "BUSY",
            store.generation,
            request_id,
            {"uniqueLease": facts.get("unique_lease")},
        )
        return _result(
            store,
            project,
            "activate",
            "BUSY",
            differences=[{"field": "uniqueLease", "detail": "cannot prove a unique write point"}],
            extra={
                "reason": "unique write point proof missing (unique_lease=True required); "
                "stay sealed and do not bump generation"
            },
        )
    if facts.get("isolation_proof") is not True:
        # Only an explicit isolation_proof=True counts as proof; stay read-only
        # and do not register a recovery source or bump the generation.
        with store.transaction():
            store._meta_set("phase", "read_only")
        _log(
            store,
            "activate",
            "READ_ONLY",
            store.generation,
            request_id,
            {"isolationProof": facts.get("isolation_proof")},
        )
        return _result(
            store,
            project,
            "activate",
            "READ_ONLY",
            differences=[
                {"field": "isolation_proof", "detail": "old write point isolation proof missing"}
            ],
            extra={
                "reason": "old write point isolation proof missing; stay read-only and do not replay old approvals"
            },
        )
    old_generation = store.generation
    new_generation = old_generation + 1
    baseline_digest, baseline_entities, baseline_relations, _unused = _recovery_baseline(store)
    start_seq = store._current_seq()
    checkpoint_info = _recoverable_point(store, project)
    recovery_source = {
        "generation": new_generation,
        "sourceGeneration": old_generation,
        "sourceRevision": source_revision,
        "sourceSnapshotId": (checkpoint_info or {}).get("snapshotId"),
        "sourceDigest": (checkpoint_info or {}).get("digest"),
        "baselineDigest": baseline_digest,
        "recoveryStartSeq": start_seq,
        "createdAt": utc_now(),
    }
    now = utc_now()
    state = dict(state)
    state["activationRequestId"] = request_id
    state["activated"] = True
    state["activatedAt"] = now
    state["oldGeneration"] = old_generation
    state["newGeneration"] = new_generation
    state["recoverySource"] = recovery_source
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO recovery_source(project, generation, source_generation, source_revision, "
            "source_snapshot_id, source_digest, baseline_digest, baseline_entities, baseline_relations, "
            "recovery_start_seq, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                project,
                new_generation,
                old_generation,
                source_revision,
                recovery_source["sourceSnapshotId"],
                recovery_source["sourceDigest"],
                baseline_digest,
                baseline_entities,
                baseline_relations,
                start_seq,
                now,
            ),
        )
        _save_state(store, state)
        store._meta_set("generation", str(new_generation))
        store._meta_set("phase", "active")
    _log(
        store,
        "activate",
        "ACTIVATED",
        new_generation,
        request_id,
        {"oldGeneration": old_generation, "recoverySource": recovery_source},
    )
    return _result(
        store,
        project,
        "activate",
        "ACTIVATED",
        baseline=state.get("baseline"),
        differences=state.get("differences", []),
        extra={
            "oldGeneration": old_generation,
            "generation": new_generation,
            "recoverySource": recovery_source,
        },
    )


def _abort_prepare(
    store: StateStore, project: str, request_id: Optional[str], state: Dict[str, Any]
) -> Dict[str, Any]:
    if store.phase != "prepared":
        return _result(
            store,
            project,
            "abort_prepare",
            "INVALID_STAGE",
            differences=[{"field": "phase", "expected": "prepared", "current": store.phase}],
        )
    with store.transaction():
        _save_state(store, {})
        store._meta_set("phase", "active")
    _log(store, "abort_prepare", "ABORTED_PREPARE", store.generation, request_id, {})
    return _result(
        store,
        project,
        "abort_prepare",
        "ABORTED_PREPARE",
        extra={"reason": "preparation cancelled; verified original write point restored"},
    )


_BUSINESS_CATEGORIES = (
    "project",
    "goals",
    "requirements",
    "decisions",
    "todos",
    "dependencies",
    "responsibilities",
    "effectiveConclusions",
    "relations",
    "inputGaps",
)


def _relation_diff_identity(item: Dict[str, Any]) -> str:
    src = item.get("src") or {}
    dst = item.get("dst") or {}
    return (
        f"{item.get('rel')}:{src.get('kind')}:{src.get('id')}"
        f"->{dst.get('kind')}:{dst.get('id')}@{item.get('validFrom') or ''}"
    )


def _category_map(business: Optional[Dict[str, Any]], category: str) -> Dict[str, str]:
    if not business:
        return {}
    out: Dict[str, str] = {}
    if category == "project":
        project = business.get("project")
        if project:
            out["project"] = digest_of(project)
        return out
    if category == "relations":
        for item in business.get("relations", []) or []:
            out[_relation_diff_identity(item)] = digest_of(item)
        return out
    if category == "inputGaps":
        for item in business.get("inputGaps", []) or []:
            ident = ":".join(
                str(part or "")
                for part in (
                    item.get("workId") or item.get("dependencyId") or "",
                    item.get("inputId") or "",
                    item.get("reason") or "",
                )
            )
            out[ident] = digest_of(item)
        return out
    for item in business.get(category, []) or []:
        ident = str(item.get("id"))
        out[ident] = digest_of(item)
    return out


def _three_way_diff(
    baseline: Optional[Dict[str, Any]],
    current: Optional[Dict[str, Any]],
    target: Optional[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    differences: List[Dict[str, Any]] = []
    lost: List[Dict[str, Any]] = []
    for category in _BUSINESS_CATEGORIES:
        bmap = _category_map(baseline, category)
        cmap = _category_map(current, category)
        tmap = _category_map(target, category)
        for ident in sorted(set(bmap) | set(cmap) | set(tmap)):
            entry = {
                "category": category,
                "id": ident,
                "baseline": bmap.get(ident),
                "current": cmap.get(ident),
                "target": tmap.get(ident),
            }
            if not (bmap.get(ident) == cmap.get(ident) == tmap.get(ident)):
                differences.append(entry)
            if ident in cmap and cmap.get(ident) != tmap.get(ident):
                lost.append(
                    {
                        "category": category,
                        "id": ident,
                        "reason": "latest_effective_fact_not_representable_in_target",
                    }
                )
    return differences, lost


def _rollback(
    store: StateStore,
    project: str,
    manifest_digest: str,
    source_revision: str,
    request_id: Optional[str],
    facts: Dict[str, Any],
    state: Dict[str, Any],
) -> Dict[str, Any]:
    if not state:
        return _result(
            store,
            project,
            "rollback",
            "INVALID_STAGE",
            differences=[{"field": "cutover", "detail": "no cutover state to roll back"}],
        )
    completed = state.get("rollback")
    if isinstance(completed, dict):
        if request_id is not None and completed.get("requestId") == request_id:
            return _result(
                store,
                project,
                "rollback",
                "ROLLED_BACK",
                differences=completed.get("differences", []),
                extra={
                    "idempotent": True,
                    "generation": completed.get("newGeneration", store.generation),
                    "recoverySource": completed.get("recoverySource"),
                    "reason": "rollback already completed for this request; no second generation bump",
                },
            )
        return _result(
            store,
            project,
            "rollback",
            "INVALID_STAGE",
            differences=[
                {"field": "cutover", "detail": "rollback already completed for this cutover state"}
            ],
            extra={"reason": "a completed rollback cannot be repeated or bump another generation"},
        )
    if state.get("activated") is not True or not state.get("sealedAt"):
        return _result(
            store,
            project,
            "rollback",
            "INVALID_STAGE",
            differences=[
                {
                    "field": "cutover",
                    "detail": "rollback requires a sealed and activated cutover generation",
                }
            ],
            extra={
                "reason": "rollback is only valid after seal + activate; "
                "prepared or aborted states must not bump the generation"
            },
        )
    if store.phase not in ("active", "read_only"):
        return _result(
            store,
            project,
            "rollback",
            "INVALID_STAGE",
            differences=[{"field": "phase", "expected": "active|read_only", "current": store.phase}],
            extra={"reason": f"rollback is not allowed from phase {store.phase!r}"},
        )
    preserved: Dict[str, Any] = {
        "latestBusinessSnapshot": _recoverable_point(store, project),
        "unexportedDeltas": list(facts.get("unexported_deltas") or []),
        "longTermBodies": [
            {"id": b["id"], "version": b["version"], "path": b["path"], "digest": b["digest"]}
            for b in store.query_bodies(project, include_unassociated=False)
        ],
        "unregisteredDrafts": list(facts.get("drafts") or []),
        "customizations": list(facts.get("customizations") or []),
        "unknownSideEffects": list(facts.get("unknown_side_effects") or []),
    }
    try:
        current_business, _body_refs = compute_business(store, project)
    except StateStoreError as exc:
        if exc.code != QUARANTINE:
            raise
        current_business = None
    baseline_business = facts.get("baseline_business") or state.get("baseline_business")
    target_business = facts.get("rollback_target") or state.get("baseline_business") or baseline_business
    differences, lost = _three_way_diff(baseline_business, current_business, target_business)
    for item in facts.get("deltas") or []:
        differences.append({"source": "delta", "detail": item})

    concurrent = list(facts.get("concurrent_changes") or [])
    if concurrent:
        conflicts = [
            {
                "draftA": item.get("draftA") or item.get("baseline"),
                "draftB": item.get("draftB") or item.get("incoming"),
                "conflict": item,
            }
            for item in concurrent
        ]
        with store.transaction():
            store._meta_set("phase", "read_only")
        _log(
            store,
            "rollback",
            "CONFLICT_OWNER_DECISION",
            store.generation,
            request_id,
            {"conflicts": len(conflicts)},
        )
        return _result(
            store,
            project,
            "rollback",
            "CONFLICT_OWNER_DECISION",
            differences=differences,
            extra={
                "conflicts": conflicts,
                "twoDrafts": [{"draftA": c["draftA"], "draftB": c["draftB"]} for c in conflicts],
                "preserved": preserved,
                "recoverySource": state.get("recoverySource"),
                "reason": "concurrent changes preserved as two drafts; owner decides and re-drills",
            },
        )

    blockers: List[Dict[str, Any]] = []
    if lost:
        blockers.extend(lost)
    if facts.get("lingering_leases"):
        blockers.append({"reason": "lingering_leases", "items": list(facts["lingering_leases"])})
    if facts.get("unknown_side_effects"):
        blockers.append({"reason": "unknown_side_effects", "items": list(facts["unknown_side_effects"])})
    if facts.get("user_refused"):
        blockers.append({"reason": "user_refused"})
    if not facts.get("handover_complete", False):
        blockers.append({"reason": "exclusive_handover_not_complete"})
    if facts.get("lossless") is False:
        blockers.append({"reason": "before_after_comparison_has_loss"})
    if current_business is None:
        blockers.append({"reason": "current_business_unrepresentable"})
    if blockers:
        with store.transaction():
            store._meta_set("phase", "read_only")
        _log(
            store,
            "rollback",
            "READ_ONLY_FORWARD_FIX",
            store.generation,
            request_id,
            {"blockers": blockers},
        )
        return _result(
            store,
            project,
            "rollback",
            "READ_ONLY_FORWARD_FIX",
            differences=differences,
            extra={
                "blockers": blockers,
                "preserved": preserved,
                "recoverySource": state.get("recoverySource"),
                "reason": "keep new head read-only and fix forward; never overwrite old data",
            },
        )

    # compatible copy enabled only when no loss and exclusive handover complete
    new_generation = store.generation + 1
    baseline_digest, baseline_entities, baseline_relations, _unused = _recovery_baseline(store)
    start_seq = store._current_seq()
    checkpoint_info = _recoverable_point(store, project)
    recovery_source = {
        "generation": new_generation,
        "sourceGeneration": state.get("oldGeneration", store.generation),
        "sourceRevision": source_revision,
        "sourceSnapshotId": (checkpoint_info or {}).get("snapshotId"),
        "sourceDigest": (checkpoint_info or {}).get("digest"),
        "baselineDigest": baseline_digest,
        "recoveryStartSeq": start_seq,
        "createdAt": utc_now(),
    }
    now = utc_now()
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO recovery_source(project, generation, source_generation, source_revision, "
            "source_snapshot_id, source_digest, baseline_digest, baseline_entities, baseline_relations, "
            "recovery_start_seq, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                project,
                new_generation,
                recovery_source["sourceGeneration"],
                source_revision,
                recovery_source["sourceSnapshotId"],
                recovery_source["sourceDigest"],
                baseline_digest,
                baseline_entities,
                baseline_relations,
                start_seq,
                now,
            ),
        )
        state = dict(state)
        state["rollback"] = {
            "requestId": request_id,
            "completedAt": now,
            "newGeneration": new_generation,
            "differenceCount": len(differences),
            "differences": differences,
            "recoverySource": recovery_source,
        }
        # The cutover state is now spent: a completed rollback marks the
        # generation as consumed so a new generation requires a fresh prepare.
        state["activated"] = False
        state["rolledBackAt"] = now
        _save_state(store, state)
        store._meta_set("generation", str(new_generation))
        store._meta_set("phase", "active")
    _log(
        store,
        "rollback",
        "ROLLED_BACK",
        new_generation,
        request_id,
        {"differences": len(differences), "preserved": list(preserved)},
    )
    return _result(
        store,
        project,
        "rollback",
        "ROLLED_BACK",
        differences=differences,
        extra={
            "preserved": preserved,
            "recoverySource": recovery_source,
            "reason": "compatible copy enabled with exclusive handover; new generation avoids old tokens",
        },
    )

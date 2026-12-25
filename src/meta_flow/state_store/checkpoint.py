"""Effective business snapshot (Checkpoint), export pointer and snapshot barriers.

Only current business facts are kept; runtime state, events, leases, sessions,
logs, old task packages, closed task details, temporary handoffs, historical
verification originals and defect fixtures are excluded.  A new effective
snapshot revision is produced only when business facts change.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .errors import (
    CONFLICT,
    DENIED,
    INVALID_REQUEST,
    QUARANTINE,
    RECOVERY_POINT_PENDING,
    STALE_EXPORT,
    STALE_SEQ,
    StateStoreError,
)
from .store import StateStore
from .util import (
    CHECKPOINT_SCHEMA,
    canonical_json,
    digest_of,
    find_duplicate_ids,
    sha256_hex,
    utc_now,
)

EXCLUDED_KINDS = {
    "task_package",
    "closed_task",
    "task",
    "handoff",
    "handoff_temp",
    "runtime",
    "log",
    "event",
    "heartbeat",
    "session",
    "lease",
    "temp_auth",
    "verification_original",
    "defect_fixture",
    "old_task",
    "fixture",
}
CLOSED_STATUSES = {"retired", "superseded", "revoked", "closed", "archived", "inactive", "rejected"}
EXCLUDED_RELS = {"session_owns", "lease_holds", "heartbeat_emitted", "log_written"}


def _effective(item: Dict[str, Any]) -> bool:
    status = str(item.get("status", "active")).lower()
    return status not in CLOSED_STATUSES


def _ref_id(value: Any) -> Optional[str]:
    if isinstance(value, dict):
        return str(value.get("id")) if value.get("id") is not None else None
    if value is None:
        return None
    return str(value)


def _normalize_ids(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(items, key=lambda item: str(item.get("id")))


def compute_business(
    store: StateStore, project: str
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Build the current business facts and associated body references."""
    entities = store.list_entities(project)
    reasons: List[Dict[str, Any]] = []
    by_kind: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for entity in entities:
        by_kind.setdefault(entity["kind"], {})[entity["id"]] = entity

    project_entities = by_kind.get("project", {})
    if project not in project_entities:
        reasons.append(
            {
                "reason": "project_declaration_missing",
                "detail": f"project entity {project!r} is missing or core relations cannot be located",
            }
        )
        raise StateStoreError(
            QUARANTINE,
            "checkpoint quarantined: project declaration missing",
            obj=f"project:{project}",
            rule="project and subproject identity must be locatable",
            alternative="restore the project declaration entity and re-run",
            details={"reasons": reasons},
        )
    proj_data = dict(project_entities[project]["data"])
    proj_data["id"] = project
    proj_data["projectId"] = project
    project_version = proj_data.get("version")

    # wrong project / conflicting versions on core kinds
    core_kinds = ("goal", "requirement", "decision", "work", "dependency", "conclusion", "responsibility")
    for kind in core_kinds:
        for ident, entity in by_kind.get(kind, {}).items():
            data = entity["data"]
            if data.get("projectId") not in (None, project):
                reasons.append(
                    {
                        "reason": "wrong_project",
                        "kind": kind,
                        "id": ident,
                        "projectId": data.get("projectId"),
                    }
                )
            if kind in ("goal", "requirement", "decision") and _effective(data):
                version = data.get("version")
                if project_version is not None and version is not None and str(version) != str(project_version):
                    reasons.append(
                        {
                            "reason": "conflicting_version",
                            "kind": kind,
                            "id": ident,
                            "expected": project_version,
                            "actual": version,
                        }
                    )

    requirements = _normalize_ids(
        [
            {**data, "id": ident}
            for ident, data in ((e["id"], e["data"]) for e in by_kind.get("requirement", {}).values())
            if _effective(data)
        ]
    )
    goals = _normalize_ids(
        [
            {**data, "id": ident}
            for ident, data in ((e["id"], e["data"]) for e in by_kind.get("goal", {}).values())
            if _effective(data)
        ]
    )
    decisions = _normalize_ids(
        [
            {**data, "id": ident}
            for ident, data in ((e["id"], e["data"]) for e in by_kind.get("decision", {}).values())
            if _effective(data)
        ]
    )
    works_all = by_kind.get("work", {})
    todos = _normalize_ids(
        [
            {**data, "id": ident}
            for ident, entity in works_all.items()
            for data in (entity["data"],)
            if str(data.get("status", "open")).lower() == "open"
        ]
    )
    open_work_ids = {item["id"] for item in todos}
    responsibilities = _normalize_ids(
        [
            {**data, "id": ident}
            for ident, data in ((e["id"], e["data"]) for e in by_kind.get("responsibility", {}).values())
            if _effective(data)
        ]
    )
    dependencies = _normalize_ids(
        [
            {**data, "id": ident}
            for ident, data in ((e["id"], e["data"]) for e in by_kind.get("dependency", {}).values())
            if _effective(data)
        ]
    )
    conclusions = _normalize_ids(
        [
            {**data, "id": ident}
            for ident, data in ((e["id"], e["data"]) for e in by_kind.get("conclusion", {}).values())
            if _effective(data)
        ]
    )

    # core relations must resolve
    req_ids = {item["id"] for item in requirements}
    dec_ids = {item["id"] for item in decisions}
    goal_ids = {item["id"] for item in goals}
    for ref in proj_data.get("requirementRefs", []) or []:
        rid = _ref_id(ref)
        if rid not in req_ids:
            reasons.append({"reason": "core_relation_unlocatable", "from": f"project:{project}", "target": f"requirement:{rid}"})
    for ref in proj_data.get("decisionRefs", []) or []:
        did = _ref_id(ref)
        if did not in dec_ids:
            reasons.append({"reason": "core_relation_unlocatable", "from": f"project:{project}", "target": f"decision:{did}"})
    for goal in goals:
        for ref in goal.get("requirementRefs", []) or []:
            rid = _ref_id(ref)
            if rid not in req_ids:
                reasons.append({"reason": "core_relation_unlocatable", "from": f"goal:{goal['id']}", "target": f"requirement:{rid}"})
        for ref in goal.get("decisionRefs", []) or []:
            did = _ref_id(ref)
            if did not in dec_ids:
                reasons.append({"reason": "core_relation_unlocatable", "from": f"goal:{goal['id']}", "target": f"decision:{did}"})

    # body references (associated only), excluding work owned by closed/excluded kinds
    associated = store.query_bodies(project, include_unassociated=False)
    included_entity_keys = {
        (kind, ident)
        for kind, mapping in by_kind.items()
        if kind not in EXCLUDED_KINDS and kind != "work"
        for ident in mapping
        if _effective(mapping[ident]["data"])
    }
    included_entity_keys.add(("project", project))
    # work counts as an effective fact only while open (same rule as todos);
    # done/other non-open work items do not keep relations or bodies effective.
    included_entity_keys.update(("work", wid) for wid in open_work_ids)
    body_by_id: Dict[str, Dict[str, Any]] = {}
    for body in associated:
        owner = body.get("owner") or {}
        okind = owner.get("kind", "")
        oid = owner.get("id", "")
        if okind in EXCLUDED_KINDS:
            continue
        if (okind, oid) in {
            (kind, ident) for kind, mapping in by_kind.items() for ident in mapping
        }:
            entity = by_kind[okind][oid]
            if not _effective(entity["data"]):
                continue
            if okind == "work" and oid not in open_work_ids:
                continue
        body_by_id[body["id"]] = {
            "id": body["id"],
            "version": body["version"],
            "path": body["path"],
            "digest": body["digest"],
            "length": body["length"],
            "owner": {"kind": okind or "document", "id": oid or body["id"]},
            "field": body.get("field", "body"),
        }
    body_refs = sorted(body_by_id.values(), key=lambda item: item["id"])
    all_associated_versions = store.associated_body_versions(project)

    # relations among included facts
    relations: List[Dict[str, Any]] = []
    for rel in store.list_relations(project):
        if rel["rel"] in EXCLUDED_RELS:
            continue
        src_key = (rel["src"]["kind"], rel["src"]["id"])
        dst_key = (rel["dst"]["kind"], rel["dst"]["id"])
        if src_key in included_entity_keys and dst_key in included_entity_keys:
            relations.append(
                {
                    "rel": rel["rel"],
                    "src": rel["src"],
                    "dst": rel["dst"],
                    "validFrom": rel["validFrom"],
                    "validTo": rel["validTo"],
                    "data": rel["data"],
                }
            )
    relations.sort(
        key=lambda r: (
            r["rel"],
            r["src"]["kind"],
            r["src"]["id"],
            r["dst"]["kind"],
            r["dst"]["id"],
            str(r["validFrom"] or ""),
        )
    )

    input_gaps: List[Dict[str, Any]] = []
    for todo in todos:
        ident = todo["id"]
        if not todo.get("ownerRole") or not todo.get("assignee"):
            input_gaps.append(
                {
                    "workId": ident,
                    "reason": "MISSING_OWNER",
                    "to": "Manager",
                    "nextStep": todo.get("nextStep"),
                }
            )
        for inp in todo.get("requiredInputs", []) or []:
            if not isinstance(inp, dict):
                continue
            input_id = str(inp.get("id", ""))
            version = inp.get("version")
            doc_ref = inp.get("docRef") or inp.get("bodyRef")
            missing = (
                inp.get("satisfied") is False
                or inp.get("present") is False
                or str(inp.get("status", "")).lower() in {"missing", "input_gap", "absent"}
            )
            if missing:
                input_gaps.append(
                    {
                        "workId": ident,
                        "inputId": input_id,
                        "version": version,
                        "reason": "INPUT_GAP",
                        "supplementBy": inp.get("supplementBy") or todo.get("inputOwner") or "Manager",
                        "source": inp.get("source") or "contract/user",
                        "revalidate": inp.get("revalidate")
                        or f"verify {input_id}@{version} then re-claim {ident}",
                        "blockedStep": todo.get("stage"),
                    }
                )
            elif isinstance(doc_ref, dict):
                dref = str(doc_ref.get("id") or doc_ref.get("bodyId") or input_id)
                raw_version = doc_ref.get("version", version)
                try:
                    dver = int(raw_version)
                except (TypeError, ValueError):
                    dver = raw_version
                # Required input is satisfied only when the referenced body
                # version is pinned AND associated; unknown, unpinned or
                # unassociated documents all report INPUT_GAP.
                if (dref, dver) not in all_associated_versions:
                    input_gaps.append(
                        {
                            "workId": ident,
                            "inputId": input_id,
                            "version": version,
                            "reason": "INPUT_GAP",
                            "supplementBy": inp.get("supplementBy") or "Manager",
                            "source": inp.get("source") or "contract",
                            "revalidate": inp.get("revalidate")
                            or f"pin and associate {dref}@{dver} then re-claim",
                            "blockedStep": todo.get("stage"),
                        }
                    )
    for dep in dependencies:
        if (
            dep.get("applicabilityVerified") is False
            or dep.get("applicableVersion") in (None, "", "unknown")
        ):
            input_gaps.append(
                {
                    "dependencyId": dep["id"],
                    "reason": "PENDING_REVERIFICATION",
                    "detail": "delivered result applicability cannot be proven; re-verify before dispatch",
                    "revalidate": f"re-verify applicability of {dep.get('artifactId') or dep.get('predecessorId') or dep['id']}",
                }
            )
    input_gaps.sort(key=lambda g: (str(g.get("workId") or g.get("dependencyId") or ""), str(g.get("inputId") or ""), str(g.get("reason"))))

    # dependency graph cycles / conflicting edges among open work items
    edges: Dict[str, List[str]] = {wid: [] for wid in open_work_ids}
    edge_details: Dict[Tuple[str, str], List[str]] = {}
    for rel in relations:
        if rel["rel"] in ("depends_on", "work_depends_on"):
            if rel["src"]["kind"] == "work" and rel["dst"]["kind"] == "work":
                if rel["src"]["id"] in open_work_ids and rel["dst"]["id"] in open_work_ids:
                    edges[rel["src"]["id"]].append(rel["dst"]["id"])
                    edge_details.setdefault((rel["src"]["id"], rel["dst"]["id"]), []).append(
                        f"relation:{rel['rel']}"
                    )
    for dep in dependencies:
        wid = dep.get("workId")
        pred = dep.get("predecessorWorkId") or dep.get("openPredecessorId")
        if wid in open_work_ids and pred in open_work_ids:
            edges[wid].append(str(pred))
            edge_details.setdefault((str(wid), str(pred)), []).append(
                f"dependency:{dep['id']}:{dep.get('applicableVersion')}"
            )
    conflicts: List[Dict[str, Any]] = []
    for (wid, pred), marks in sorted(edge_details.items()):
        versions = {m.split(":", 2)[-1] for m in marks if m.startswith("dependency:")}
        if len(marks) > 1 and len(versions) > 1:
            conflicts.append(
                {"workId": wid, "predecessorId": pred, "reason": "conflicting_edges", "edges": marks}
            )
    cycles = _find_cycles(edges)
    dispatch_blocked: List[Dict[str, Any]] = []
    for cycle in cycles:
        for wid in cycle:
            dispatch_blocked.append({"workId": wid, "reason": "dependency_cycle", "cycle": cycle})
    for conflict in conflicts:
        dispatch_blocked.append(
            {"workId": conflict["workId"], "reason": "conflicting_edges", "predecessorId": conflict["predecessorId"]}
        )
    dispatch_blocked.sort(key=lambda item: (str(item.get("workId")), str(item.get("reason"))))

    for name, collection in (
        ("goals", goals),
        ("decisions", decisions),
        ("todos", todos),
        ("responsibilities", responsibilities),
        ("dependencies", dependencies),
        ("effectiveConclusions", conclusions),
        ("requirements", requirements),
    ):
        for dup in find_duplicate_ids(collection):
            reasons.append({"reason": "duplicate_id_conflict", "collection": name, **dup})

    if reasons:
        raise StateStoreError(
            QUARANTINE,
            "checkpoint quarantined: core facts inconsistent",
            obj=f"project:{project}",
            rule="wrong project, conflicting versions or unlocatable core relations are isolated",
            alternative="resolve the listed facts and re-run the checkpoint",
            details={"reasons": reasons},
        )

    business = {
        "project": proj_data,
        "goals": goals,
        "requirements": requirements,
        "decisions": decisions,
        "todos": todos,
        "responsibilities": responsibilities,
        "dependencies": dependencies,
        "effectiveConclusions": conclusions,
        "relations": relations,
        "inputGaps": input_gaps,
        "dispatchBlocked": dispatch_blocked,
        "cycles": cycles,
    }
    return business, body_refs


def _find_cycles(edges: Dict[str, List[str]]) -> List[List[str]]:
    cycles: List[List[str]] = []
    seen_cycle_keys = set()
    color: Dict[str, int] = {}
    stack: List[str] = []

    def dfs(node: str) -> None:
        color[node] = 1
        stack.append(node)
        for nxt in sorted(set(edges.get(node, []))):
            if color.get(nxt, 0) == 0:
                dfs(nxt)
            elif color.get(nxt) == 1:
                idx = stack.index(nxt)
                cycle = stack[idx:]
                # rotate so the smallest id starts the cycle for determinism
                m = min(cycle)
                pos = cycle.index(m)
                cycle = cycle[pos:] + cycle[:pos]
                key = tuple(cycle)
                if key not in seen_cycle_keys:
                    seen_cycle_keys.add(key)
                    cycles.append(cycle)
        stack.pop()
        color[node] = 2

    for node in sorted(edges):
        if color.get(node, 0) == 0:
            dfs(node)
    cycles.sort()
    return cycles


def checkpoint_digest(payload: Dict[str, Any]) -> str:
    return digest_of(
        {
            "schema": payload.get("schema"),
            "projectId": payload.get("projectId"),
            "bodyRefs": payload.get("bodyRefs", []),
            "business": payload.get("business", {}),
        }
    )


def _export_pointer(store: StateStore) -> Path:
    return Path(store.export_dir) / "current.json"


def _ancestor_digests(payload: Dict[str, Any], directory: Path) -> List[str]:
    chain: List[str] = []
    parent = payload.get("parentDigest")
    by_digest: Dict[str, Dict[str, Any]] = {}
    for path in sorted(directory.glob("checkpoint-r*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # pragma: no cover - corrupt export file ignored
            continue
        if isinstance(data, dict) and data.get("digest"):
            by_digest[str(data["digest"])] = data
    guard = 0
    while parent and parent != "genesis" and guard < 10000:
        chain.append(str(parent))
        found = by_digest.get(str(parent))
        if not found:
            break
        parent = found.get("parentDigest")
        guard += 1
    return chain


def export_checkpoint(
    store: StateStore,
    project: str,
    revision: Optional[int] = None,
    *,
    request_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Export a checkpoint revision to the local snapshot pointer.

    Serialization goes to a temporary file on the same volume, is verified
    against body/manifest digests, and replaces the current pointer only after
    comparing against the parent version.  The previous readable version is
    retained.  A failed export leaves the recorded revision pending.
    """
    store._check_project(project)
    sql = "SELECT * FROM checkpoints WHERE project=?"
    params: List[Any] = [project]
    if revision is not None:
        sql += " AND revision=?"
        params.append(int(revision))
    sql += " ORDER BY revision DESC LIMIT 1"
    row = store._conn.execute(sql, params).fetchone()
    if row is None:
        raise StateStoreError(
            INVALID_REQUEST, "no checkpoint revision available to export", obj=f"project:{project}"
        )
    payload = json.loads(row["payload"])
    rev = int(payload["revision"])
    directory = Path(store.export_dir)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / f"checkpoint-r{rev}.json"
    tmp = directory / f".checkpoint-r{rev}.json.tmp"
    data_bytes = canonical_json(payload).encode("utf-8")
    try:
        with open(tmp, "wb") as handle:
            handle.write(data_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        written = tmp.read_bytes()
        if sha256_hex(written) != sha256_hex(data_bytes) or checkpoint_digest(json.loads(written.decode("utf-8"))) != payload["digest"]:
            raise StateStoreError(
                CONFLICT,
                "exported checkpoint verification failed",
                obj=f"checkpoint:r{rev}",
                rule="verify body and manifest digest before replacing pointer",
            )
        if store._export_hook is not None:
            store._export_hook(payload, directory)
        pointer_path = _export_pointer(store)
        pointer = None
        if pointer_path.exists():
            try:
                pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
            except Exception as exc:  # pragma: no cover
                raise StateStoreError(CONFLICT, f"export pointer corrupt: {exc}") from exc
        if pointer is not None:
            prev_rev = int(pointer.get("revision", 0))
            if prev_rev > rev:
                raise StateStoreError(
                    STALE_EXPORT,
                    "stale export cannot overwrite a newer head",
                    obj=f"checkpoint:r{rev}",
                    rule="parent comparison before pointer replacement",
                    alternative="export the latest checkpoint revision instead",
                    details={"pointerRevision": prev_rev, "exportRevision": rev},
                )
            if prev_rev == rev and pointer.get("digest") != payload["digest"]:
                raise StateStoreError(
                    CONFLICT,
                    "same revision exported with different digest",
                    obj=f"checkpoint:r{rev}",
                    rule="single digest per revision",
                )
            if prev_rev < rev and not (
                (prev_rev == rev - 1 and pointer.get("digest") == payload.get("parentDigest"))
                or pointer.get("digest") in _ancestor_digests(payload, directory)
            ):
                raise StateStoreError(
                    STALE_EXPORT,
                    "export head diverged from the checkpoint parent chain",
                    obj=f"checkpoint:r{rev}",
                    rule="parent comparison before pointer replacement",
                    alternative="reconcile the newer head before exporting",
                    details={"pointerRevision": prev_rev, "exportRevision": rev},
                )
        os.replace(tmp, target)
        pointer_payload = {
            "revision": rev,
            "snapshotId": payload["snapshotId"],
            "digest": payload["digest"],
            "parentDigest": payload["parentDigest"],
            "file": target.name,
            "exportedAt": utc_now(),
        }
        tmp_pointer = directory / ".current.json.tmp"
        with open(tmp_pointer, "wb") as handle:
            handle.write(canonical_json(pointer_payload).encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_pointer, pointer_path)
    except StateStoreError as exc:
        if exc.code in (STALE_EXPORT, CONFLICT):
            raise
        raise
    except Exception as exc:  # export interruption: keep recorded revision pending
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        result = dict(payload)
        result["status"] = "RECORDED_PENDING_UPDATE"
        result["pendingExport"] = True
        result["message"] = "已记录，恢复点待更新"
        result["exportError"] = f"{type(exc).__name__}: {exc}"
        return result
    with store.transaction() as conn:
        conn.execute(
            "UPDATE checkpoints SET exported=1 WHERE project=? AND revision=?",
            (project, rev),
        )
    result = dict(payload)
    result["status"] = "READY"
    result["pendingExport"] = False
    result["exportedAt"] = utc_now()
    return result


def checkpoint(
    store: StateStore,
    project: str,
    expected_seq: int,
    *,
    request_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Create (or reuse) the effective business snapshot at ``expected_seq``."""
    store._check_project(project)
    current = store._current_seq()
    if int(expected_seq) != current:
        raise StateStoreError(
            STALE_SEQ,
            "expectedSeq does not match the current store watermark",
            obj=f"project:{project}",
            rule="checkpoint expectedSeq must match the store seq",
            alternative="re-read the store watermark and retry",
            details={"expectedSeq": expected_seq, "currentSeq": current},
        )
    business, body_refs = compute_business(store, project)
    content = {
        "schema": CHECKPOINT_SCHEMA,
        "projectId": project,
        "bodyRefs": body_refs,
        "business": business,
    }
    digest = digest_of(content)
    latest = store._conn.execute(
        "SELECT * FROM checkpoints WHERE project=? ORDER BY revision DESC LIMIT 1",
        (project,),
    ).fetchone()
    if latest is not None:
        existing = json.loads(latest["payload"])
        if existing.get("digest") == digest:
            if int(latest["exported"]) == 1:
                result = dict(existing)
                result["status"] = "UNCHANGED"
                result["pendingExport"] = False
                return result
            exported = export_checkpoint(store, project, int(existing["revision"]), request_id=request_id)
            exported["status"] = (
                "RECORDED_PENDING_UPDATE" if exported.get("pendingExport") else "UNCHANGED"
            )
            return exported
    revision = (int(latest["revision"]) + 1) if latest is not None else 1
    parent_digest = existing_parent_digest(latest) if latest is not None else "genesis"
    snapshot_id = f"snap-{digest[:24]}"
    payload = {
        "schema": CHECKPOINT_SCHEMA,
        "projectId": project,
        "snapshotId": snapshot_id,
        "revision": revision,
        "parentDigest": parent_digest,
        "bodyRefs": body_refs,
        "business": business,
        "digest": digest,
    }
    now = utc_now()
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO checkpoints(project, revision, snapshot_id, parent_digest, digest, payload, "
            "request_id, exported, created_at) VALUES(?,?,?,?,?,?,?,0,?)",
            (
                project,
                revision,
                snapshot_id,
                parent_digest,
                digest,
                canonical_json(payload),
                request_id,
                now,
            ),
        )
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('latest_checkpoint_revision', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(revision),),
        )
    exported = export_checkpoint(store, project, revision, request_id=request_id)
    if exported.get("pendingExport"):
        return exported
    return exported


def existing_parent_digest(row: Any) -> str:
    payload = json.loads(row["payload"])
    return str(payload.get("digest"))


def latest_checkpoint_row(store: StateStore, project: str) -> Optional[Any]:
    return store._conn.execute(
        "SELECT * FROM checkpoints WHERE project=? ORDER BY revision DESC LIMIT 1",
        (project,),
    ).fetchone()


def resume_pending_export(
    store: StateStore, project: str, *, request_id: Optional[str] = None
) -> Dict[str, Any]:
    """Retry the export of the recorded revision under the original request.

    No new business write or checkpoint revision is created, and the result
    never claims the snapshot is synced unless the export actually completed.
    """
    store._check_project(project)
    row = latest_checkpoint_row(store, project)
    if row is None:
        raise StateStoreError(INVALID_REQUEST, "no checkpoint to export")
    payload = json.loads(row["payload"])
    if int(row["exported"]) == 1 and not payload.get("pendingExport"):
        result = dict(payload)
        result["status"] = "READY"
        result["pendingExport"] = False
        return result
    result = export_checkpoint(store, project, int(payload["revision"]), request_id=request_id)
    return result


def snapshot_status(store: StateStore, project: str) -> Dict[str, Any]:
    """Separately show runtime revision, local effective snapshot and synced."""
    store._check_project(project)
    runtime_revision = store._current_seq()
    row = latest_checkpoint_row(store, project)
    local: Optional[Dict[str, Any]] = None
    pending = False
    if row is not None:
        payload = json.loads(row["payload"])
        local = {
            "revision": int(payload["revision"]),
            "snapshotId": payload["snapshotId"],
            "digest": payload["digest"],
            "exported": bool(row["exported"]),
        }
        pending = not bool(row["exported"])
    synced_raw = store._meta_get("last_synced")
    synced = json.loads(synced_raw) if synced_raw else None
    businesses_match = None
    if row is not None:
        try:
            business, body_refs = compute_business(store, project)
            current_digest = digest_of(
                {
                    "schema": CHECKPOINT_SCHEMA,
                    "projectId": project,
                    "bodyRefs": body_refs,
                    "business": business,
                }
            )
            businesses_match = current_digest == json.loads(row["payload"])["digest"]
        except StateStoreError:
            businesses_match = False
    return {
        "project": project,
        "runtimeRevision": runtime_revision,
        "localSnapshot": local,
        "lastSynced": synced,
        "pendingExport": pending,
        "businessMatchesSnapshot": businesses_match,
    }


def mark_synced(
    store: StateStore,
    project: str,
    *,
    snapshot_id: str,
    digest: str,
    authorized_by: str,
) -> Dict[str, Any]:
    """Record an explicitly authorized external sync; never pushes anything."""
    store._check_project(project)
    if not authorized_by:
        raise StateStoreError(
            DENIED,
            "recording a synced snapshot requires explicit authorization",
            rule="no push without authorization",
        )
    row = latest_checkpoint_row(store, project)
    if row is None or not row["exported"]:
        raise StateStoreError(RECOVERY_POINT_PENDING, "no exported local snapshot to mark synced")
    payload = json.loads(row["payload"])
    if payload["snapshotId"] != snapshot_id or payload["digest"] != digest:
        raise StateStoreError(
            STALE_EXPORT,
            "only the latest exported snapshot can be marked synced",
            details={"local": payload["snapshotId"], "requested": snapshot_id},
        )
    record = {
        "revision": int(payload["revision"]),
        "snapshotId": snapshot_id,
        "digest": digest,
        "authorizedBy": authorized_by,
        "syncedAt": utc_now(),
    }
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('last_synced', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (canonical_json(record),),
        )
    return record


def snapshot_barrier(store: StateStore, project: str, purpose: str) -> Dict[str, Any]:
    """Business snapshot barrier required before close, handover or exit."""
    store._check_project(project)
    if purpose not in {"close", "handover", "exit"}:
        raise StateStoreError(INVALID_REQUEST, f"unknown barrier purpose: {purpose}")
    row = latest_checkpoint_row(store, project)
    if row is None or not row["exported"]:
        return {
            "allowed": False,
            "code": RECOVERY_POINT_PENDING,
            "purpose": purpose,
            "reason": "恢复点待更新：latest effective snapshot is not exported",
            "alternative": "resume the pending export before completing the barrier",
        }
    payload = json.loads(row["payload"])
    status = snapshot_status(store, project)
    if status["businessMatchesSnapshot"] is False:
        return {
            "allowed": False,
            "code": RECOVERY_POINT_PENDING,
            "purpose": purpose,
            "reason": "business facts changed after the last snapshot; record a new recovery point first",
            "alternative": "run checkpoint at the current watermark",
            "latestSnapshot": payload["snapshotId"],
        }
    return {
        "allowed": True,
        "purpose": purpose,
        "snapshotId": payload["snapshotId"],
        "revision": payload["revision"],
        "digest": payload["digest"],
    }


def assess_copy(
    store: StateStore,
    project: str,
    copy_checkpoint: Dict[str, Any],
    *,
    latest_known_revision: Optional[int] = None,
) -> Dict[str, Any]:
    """State the recoverable boundary when only an older copy is held."""
    store._check_project(project)
    row = latest_checkpoint_row(store, project)
    latest_rev = latest_known_revision
    if latest_rev is None and row is not None:
        latest_rev = int(json.loads(row["payload"])["revision"])
    latest_rev = int(latest_rev or 0)
    copy_rev = int(copy_checkpoint.get("revision", 0))
    writable = copy_rev >= latest_rev
    return {
        "copyRevision": copy_rev,
        "latestKnownRevision": latest_rev,
        "recoverableRevision": copy_rev,
        "writable": writable,
        "unverifiedDelta": copy_rev < latest_rev,
        "boundary": (
            "older copy only: unknown increments must be verified before writing"
            if copy_rev < latest_rev
            else "up to date"
        ),
    }

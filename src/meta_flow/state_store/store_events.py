"""Event, delivery, replay, projection and lease/permission methods for StateStore."""

from __future__ import annotations

import json
import sqlite3
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Tuple

from .errors import (
    CONFLICT,
    CONSUMER_GAP,
    DENIED,
    NO_SUCH_ENTITY,
    StateStoreError,
)
from .util import canonical_json, utc_now

if TYPE_CHECKING:  # pragma: no cover
    from .store import StateStore


class EventMixin:
    """Immutable event log, consumer delivery, replay checks and projections."""

    def list_events(
        self: "StateStore", project: str, since_seq: int = 0
    ) -> List[Dict[str, Any]]:
        self._check_project(project)
        rows = self._conn.execute(
            "SELECT * FROM events WHERE project=? AND seq>? ORDER BY seq",
            (project, since_seq),
        ).fetchall()
        return [self._event_dict(row) for row in rows]

    @staticmethod
    def _event_dict(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "seq": int(row["seq"]),
            "eventId": row["event_id"],
            "project": row["project"],
            "kind": row["kind"],
            "entityKind": row["entity_kind"],
            "entityId": row["entity_id"],
            "beforeRev": int(row["before_rev"]),
            "afterRev": int(row["after_rev"]),
            "requestId": row["request_id"],
            "subject": row["subject"],
            "ruleVersion": row["rule_version"],
            "evidence": json.loads(row["evidence"]),
            "createdAt": row["created_at"],
            "payload": json.loads(row["payload"]),
        }

    def pending_delivery(self: "StateStore", consumer: str) -> List[Dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT e.* FROM events e WHERE e.project=? AND NOT EXISTS ("
            "SELECT 1 FROM deliveries d WHERE d.consumer=? AND d.event_id=e.event_id) ORDER BY e.seq",
            (self.project, consumer),
        ).fetchall()
        return [self._event_dict(row) for row in rows]

    def deliver(
        self: "StateStore", consumer: str, event_ids: Optional[List[str]] = None
    ) -> Dict[str, Any]:
        """Deliver events to a consumer with event-ID dedupe and gap detection."""
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT last_seq FROM consumers WHERE consumer=?", (consumer,)
            ).fetchone()
            last_seq = int(row["last_seq"]) if row is not None else 0
            duplicates: List[str] = []
            if event_ids is None:
                pending = conn.execute(
                    "SELECT seq, event_id FROM events e WHERE e.project=? AND NOT EXISTS ("
                    "SELECT 1 FROM deliveries d WHERE d.consumer=? AND d.event_id=e.event_id) "
                    "ORDER BY e.seq",
                    (self.project, consumer),
                ).fetchall()
                requested = [(int(r["seq"]), r["event_id"]) for r in pending]
            else:
                requested = []
                for eid in event_ids:
                    ev = conn.execute(
                        "SELECT seq, event_id FROM events WHERE project=? AND event_id=?",
                        (self.project, eid),
                    ).fetchone()
                    if ev is None:
                        raise StateStoreError(
                            NO_SUCH_ENTITY,
                            f"event {eid} does not exist",
                            obj=f"event:{eid}",
                        )
                    already = conn.execute(
                        "SELECT 1 FROM deliveries WHERE consumer=? AND event_id=?",
                        (consumer, eid),
                    ).fetchone()
                    if already is not None:
                        duplicates.append(eid)
                        continue
                    requested.append((int(ev["seq"]), ev["event_id"]))
            if requested:
                requested.sort()
                expected = last_seq + 1
                seqs = [seq for seq, _ in requested]
                if seqs != list(range(expected, expected + len(seqs))):
                    raise StateStoreError(
                        CONSUMER_GAP,
                        "consumer missed events; rebuild from a snapshot before continuing",
                        obj=f"consumer:{consumer}",
                        rule="events must be delivered contiguously from the consumer watermark",
                        alternative="call rebuild_consumer at a snapshot watermark",
                        details={
                            "lastSeq": last_seq,
                            "expectedNext": expected,
                            "received": seqs,
                        },
                    )
                now = self._clock()
                for seq, eid in requested:
                    conn.execute(
                        "INSERT INTO deliveries(consumer, event_id, seq, delivered_at) VALUES(?,?,?,?)",
                        (consumer, eid, seq, now),
                    )
                last_seq = seqs[-1]
            conn.execute(
                "INSERT INTO consumers(consumer, last_seq, rebuilt_at) VALUES(?,?,NULL) "
                "ON CONFLICT(consumer) DO UPDATE SET last_seq=excluded.last_seq",
                (consumer, last_seq),
            )
            return {
                "consumer": consumer,
                "delivered": [eid for _seq, eid in requested],
                "duplicates": duplicates,
                "lastSeq": last_seq,
            }

    def rebuild_consumer(
        self: "StateStore", consumer: str, snapshot_seq: Optional[int] = None
    ) -> Dict[str, Any]:
        """Rebuild a consumer from a snapshot after a delivery gap."""
        watermark = self._current_seq() if snapshot_seq is None else snapshot_seq
        snapshot = self.snapshot(self.project, at=watermark, fields=["kind", "id", "rev", "seq"])
        with self.transaction() as conn:
            now = self._clock()
            events = conn.execute(
                "SELECT seq, event_id FROM events WHERE project=? AND seq<=? ORDER BY seq",
                (self.project, watermark),
            ).fetchall()
            for row in events:
                conn.execute(
                    "INSERT OR IGNORE INTO deliveries(consumer, event_id, seq, delivered_at) "
                    "VALUES(?,?,?,?)",
                    (consumer, row["event_id"], int(row["seq"]), now),
                )
            conn.execute(
                "INSERT INTO consumers(consumer, last_seq, rebuilt_at) VALUES(?,?,?) "
                "ON CONFLICT(consumer) DO UPDATE SET last_seq=excluded.last_seq, rebuilt_at=excluded.rebuilt_at",
                (consumer, watermark, now),
            )
            return {
                "consumer": consumer,
                "lastSeq": watermark,
                "snapshotSeq": watermark,
                "rebuiltRows": len(snapshot["rows"]),
                "skippedEvents": len(events),
                "rebuiltAt": now,
            }

    # ------------------------------------------------------------- replay/conflicts
    def list_entities(
        self: "StateStore", project: str, *, kinds: Optional[Iterable[str]] = None
    ) -> List[Dict[str, Any]]:
        self._check_project(project)
        rows = self._conn.execute(
            "SELECT * FROM entities WHERE project=? ORDER BY kind, id", (project,)
        ).fetchall()
        allowed = set(kinds) if kinds is not None else None
        out = []
        for row in rows:
            if allowed is not None and row["kind"] not in allowed:
                continue
            out.append(
                {
                    "project": row["project"],
                    "kind": row["kind"],
                    "id": row["id"],
                    "rev": int(row["rev"]),
                    "data": json.loads(row["data"]),
                    "seq": int(row["seq"]),
                    "updatedAt": row["updated_at"],
                }
            )
        return out

    def list_relations(self: "StateStore", project: str) -> List[Dict[str, Any]]:
        self._check_project(project)
        rows = self._conn.execute(
            "SELECT * FROM relations WHERE project=? ORDER BY rel, src_kind, src_id, dst_kind, dst_id, valid_from",
            (project,),
        ).fetchall()
        return [
            {
                "project": row["project"],
                "rel": row["rel"],
                "src": {"kind": row["src_kind"], "id": row["src_id"]},
                "dst": {"kind": row["dst_kind"], "id": row["dst_id"]},
                "validFrom": row["valid_from"] or None,
                "validTo": row["valid_to"] or None,
                "rev": int(row["rev"]),
                "data": json.loads(row["data"]),
                "seq": int(row["seq"]),
            }
            for row in rows
        ]

    def check_event_replay(self: "StateStore", project: str) -> Dict[str, Any]:
        """Replay this generation's events and compare with the main rows.

        On contradiction returns CONFLICT and seals writes to the affected
        entities until the conflict is resolved.
        """
        self._check_project(project)
        recovery = self._conn.execute(
            "SELECT * FROM recovery_source WHERE project=? AND generation=?",
            (project, self.generation),
        ).fetchone()
        expected_entities: Dict[Tuple[str, str], Dict[str, Any]] = {}
        expected_relations: Dict[Tuple[str, str], Dict[str, Any]] = {}
        expected_bodies: Dict[str, Dict[str, Any]] = {}
        start_seq = 0
        if recovery is not None:
            start_seq = int(recovery["recovery_start_seq"])
            for row in json.loads(recovery["baseline_entities"]):
                if row.get("kind") == "body":
                    expected_bodies[str(row["id"])] = {
                        "version": int(row["version"]),
                        "owner": row.get("owner"),
                        "field": row.get("field", "body"),
                    }
                    continue
                expected_entities[(row["kind"], row["id"])] = {
                    "rev": row["rev"],
                    "data": row["data"],
                }
            for row in json.loads(recovery["baseline_relations"]):
                key = self._relation_identity(row["rel"], row["src"], row["dst"], row["validFrom"])
                expected_relations[key] = {"rev": row["rev"], "data": row["data"]}
        issues: List[Dict[str, Any]] = []
        events = self._conn.execute(
            "SELECT * FROM events WHERE project=? AND seq>? ORDER BY seq",
            (project, start_seq),
        ).fetchall()
        for row in events:
            payload = json.loads(row["payload"])
            if row["kind"] in ("entity.create", "entity.upsert"):
                key = (payload["kind"], payload["id"])
                if row["entity_kind"] != "relation":
                    expected_entities[key] = {"rev": int(row["after_rev"]), "data": payload["data"]}
            elif row["kind"] == "entity.delete":
                if row["entity_kind"] != "relation":
                    expected_entities.pop((payload["kind"], payload["id"]), None)
            elif row["kind"] in ("relation.create", "relation.upsert"):
                key = self._relation_identity(
                    payload["rel"], payload["src"], payload["dst"], payload.get("validFrom")
                )
                expected_relations[key] = {"rev": int(row["after_rev"]), "data": payload.get("data", {})}
            elif row["kind"] == "body.associate":
                expected_bodies[payload["id"]] = {
                    "version": payload["version"],
                    "owner": payload["owner"],
                    "field": payload["field"],
                }
        main_entities = {
            (row["kind"], row["id"]): {"rev": int(row["rev"]), "data": json.loads(row["data"])}
            for row in self._conn.execute(
                "SELECT kind, id, rev, data FROM entities WHERE project=?", (project,)
            ).fetchall()
        }
        main_relations = {}
        for row in self._conn.execute(
            "SELECT * FROM relations WHERE project=?", (project,)
        ).fetchall():
            key = self._relation_identity(
                row["rel"],
                {"kind": row["src_kind"], "id": row["src_id"]},
                {"kind": row["dst_kind"], "id": row["dst_id"]},
                row["valid_from"] or None,
            )
            main_relations[key] = {"rev": int(row["rev"]), "data": json.loads(row["data"])}

        conflicts: List[Dict[str, Any]] = []
        for key in sorted(set(expected_entities) | set(main_entities)):
            exp = expected_entities.get(key)
            actual = main_entities.get(key)
            if exp != actual:
                conflicts.append(
                    {
                        "entityKind": key[0],
                        "entityId": key[1],
                        "reason": "event_replay_conflict",
                        "expected": exp,
                        "actual": actual,
                    }
                )
        for key in sorted(set(expected_relations) | set(main_relations)):
            exp = expected_relations.get(key)
            actual = main_relations.get(key)
            if exp != actual:
                conflicts.append(
                    {
                        "entityKind": "relation",
                        "entityId": key,
                        "reason": "event_replay_conflict",
                        "expected": exp,
                        "actual": actual,
                    }
                )
        main_bodies: Dict[str, Dict[str, Any]] = {}
        for row in self._conn.execute(
            "SELECT a.body_id, a.version, a.owner_kind, a.owner_id, a.field FROM body_assoc a "
            "WHERE a.project=? ORDER BY a.seq",
            (project,),
        ).fetchall():
            main_bodies[row["body_id"]] = {
                "version": int(row["version"]),
                "owner": {"kind": row["owner_kind"], "id": row["owner_id"]},
                "field": row["field"],
            }
        for body_id in sorted(set(expected_bodies) | set(main_bodies)):
            if expected_bodies.get(body_id) != main_bodies.get(body_id):
                conflicts.append(
                    {
                        "entityKind": "body",
                        "entityId": body_id,
                        "reason": "event_replay_conflict",
                        "expected": expected_bodies.get(body_id),
                        "actual": main_bodies.get(body_id),
                    }
                )
        watermark = self._current_seq()
        if conflicts:
            with self.transaction() as conn:
                now = self._clock()
                for item in conflicts:
                    conn.execute(
                        "INSERT INTO conflicts(project, entity_kind, entity_id, reason, seq, created_at, resolved) "
                        "VALUES(?,?,?,?,?,?,0) ON CONFLICT(project, entity_kind, entity_id, reason) DO UPDATE SET "
                        "seq=excluded.seq, created_at=excluded.created_at, resolved=0",
                        (
                            project,
                            item["entityKind"],
                            item["entityId"],
                            item["reason"],
                            watermark,
                            now,
                        ),
                    )
            return {
                "status": "CONFLICT",
                "conflicts": conflicts,
                "sealed": [
                    {"kind": item["entityKind"], "id": item["entityId"]} for item in conflicts
                ],
                "watermark": watermark,
                "issues": issues,
            }
        return {"status": "OK", "conflicts": [], "sealed": [], "watermark": watermark, "issues": issues}

    @staticmethod
    def _relation_identity(rel: str, src: Dict[str, Any], dst: Dict[str, Any], valid_from: Any) -> str:
        # Same key format commit() uses for relation rows, so replay conflicts
        # seal the exact key later relation writes look up.
        return f"relation:{rel}:{src['kind']}:{src['id']}->{dst['kind']}:{dst['id']}:{valid_from or ''}"

    def list_conflicts(
        self: "StateStore", project: str, *, include_resolved: bool = False
    ) -> List[Dict[str, Any]]:
        self._check_project(project)
        sql = "SELECT * FROM conflicts WHERE project=?"
        if not include_resolved:
            sql += " AND resolved=0"
        sql += " ORDER BY entity_kind, entity_id, reason"
        return [
            {
                "kind": row["entity_kind"],
                "id": row["entity_id"],
                "reason": row["reason"],
                "seq": int(row["seq"]),
                "createdAt": row["created_at"],
                "resolved": bool(row["resolved"]),
            }
            for row in self._conn.execute(sql, (project,)).fetchall()
        ]

    def resolve_conflict(
        self: "StateStore",
        project: str,
        kind: str,
        ident: str,
        *,
        reason: Optional[str] = None,
        actor: str = "",
    ) -> Dict[str, Any]:
        self._check_project(project)
        if not actor:
            raise StateStoreError(DENIED, "resolve_conflict requires an actor", rule="authorization")
        with self.transaction() as conn:
            if reason is None:
                cur = conn.execute(
                    "UPDATE conflicts SET resolved=1 WHERE project=? AND entity_kind=? AND entity_id=? AND resolved=0",
                    (project, kind, ident),
                )
            else:
                cur = conn.execute(
                    "UPDATE conflicts SET resolved=1 WHERE project=? AND entity_kind=? AND entity_id=? "
                    "AND reason=? AND resolved=0",
                    (project, kind, ident, reason),
                )
            if cur.rowcount == 0:
                raise StateStoreError(
                    NO_SUCH_ENTITY,
                    f"no unresolved conflict for {kind}:{ident}",
                    obj=f"{kind}:{ident}",
                )
            return {"resolved": True, "kind": kind, "id": ident, "count": cur.rowcount}

    # ------------------------------------------------------------- projections
    def materialize_projection(self: "StateStore", project: str, name: str) -> Dict[str, Any]:
        self._check_project(project)
        snapshot = self.snapshot(project)
        now = self._clock()
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO projections(project, name, watermark_seq, content, updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(project, name) DO UPDATE SET watermark_seq=excluded.watermark_seq, "
                "content=excluded.content, updated_at=excluded.updated_at",
                (project, name, snapshot["seq"], canonical_json(snapshot["rows"]), now),
            )
        return {"projection": name, "watermarkSeq": snapshot["seq"], "rows": len(snapshot["rows"])}

    def read_projection(self: "StateStore", project: str, name: str) -> Dict[str, Any]:
        """Read a projection; a lagging watermark falls back to the source store."""
        self._check_project(project)
        current = self._current_seq()
        row = self._conn.execute(
            "SELECT watermark_seq, content FROM projections WHERE project=? AND name=?",
            (project, name),
        ).fetchone()
        if row is not None and int(row["watermark_seq"]) == current:
            return {
                "projection": name,
                "watermarkSeq": current,
                "source": "projection",
                "fallback": False,
                "rows": json.loads(row["content"]),
            }
        snapshot = self.snapshot(project)
        now = self._clock()
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO projections(project, name, watermark_seq, content, updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(project, name) DO UPDATE SET watermark_seq=excluded.watermark_seq, "
                "content=excluded.content, updated_at=excluded.updated_at",
                (project, name, snapshot["seq"], canonical_json(snapshot["rows"]), now),
            )
        return {
            "projection": name,
            "watermarkSeq": snapshot["seq"],
            "source": "store",
            "fallback": True,
            "previousWatermarkSeq": int(row["watermark_seq"]) if row is not None else None,
            "rows": snapshot["rows"],
        }

    # ------------------------------------------------------- leases/permissions
    def add_lease(
        self: "StateStore",
        project: str,
        lease_id: str,
        holder: str,
        *,
        generation: Optional[int] = None,
        status: str = "active",
        expires_at: str = "",
    ) -> Dict[str, Any]:
        self._check_project(project)
        gen = generation if generation is not None else self.generation
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO leases(project, lease_id, holder, generation, status, acquired_at, expires_at) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(project, lease_id) DO UPDATE SET holder=excluded.holder, "
                "generation=excluded.generation, status=excluded.status, expires_at=excluded.expires_at",
                (project, lease_id, holder, gen, status, self._clock(), expires_at),
            )
        return {"leaseId": lease_id, "holder": holder, "generation": gen, "status": status}

    def list_leases(self: "StateStore", project: str) -> List[Dict[str, Any]]:
        self._check_project(project)
        return [
            {
                "leaseId": row["lease_id"],
                "holder": row["holder"],
                "generation": int(row["generation"]),
                "status": row["status"],
                "acquiredAt": row["acquired_at"],
                "expiresAt": row["expires_at"],
            }
            for row in self._conn.execute(
                "SELECT * FROM leases WHERE project=? ORDER BY lease_id", (project,)
            ).fetchall()
        ]

    def add_permission(
        self: "StateStore",
        project: str,
        principal: str,
        session: str,
        operation: str,
        *,
        generation: Optional[int] = None,
    ) -> Dict[str, Any]:
        self._check_project(project)
        gen = generation if generation is not None else self.generation
        with self.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO permissions(project, principal, session, operation, generation, granted_at) "
                "VALUES(?,?,?,?,?,?)",
                (project, principal, session, operation, gen, self._clock()),
            )
        return {
            "principal": principal,
            "session": session,
            "operation": operation,
            "generation": gen,
        }

    def list_permissions(self: "StateStore", project: str) -> List[Dict[str, Any]]:
        self._check_project(project)
        return [
            {
                "principal": row["principal"],
                "session": row["session"],
                "operation": row["operation"],
                "generation": int(row["generation"]),
                "grantedAt": row["granted_at"],
            }
            for row in self._conn.execute(
                "SELECT * FROM permissions WHERE project=? ORDER BY principal, session, operation",
                (project,),
            ).fetchall()
        ]

    def has_permission(
        self: "StateStore", project: str, principal: str, session: str, operation: str
    ) -> bool:
        self._check_project(project)
        row = self._conn.execute(
            "SELECT 1 FROM permissions WHERE project=? AND principal=? AND session=? AND operation=? "
            "AND generation=?",
            (project, principal, session, operation, self.generation),
        ).fetchone()
        return row is not None

"""Local SQLite project main store (SPEC-R5-STORE, M route).

One project maps to one local SQLite database holding the authoritative
entities, relations, immutable events, idempotent receipts, body versions and
conflict seals.  No resident service is started; all transactions are local
and serialized through ``BEGIN IMMEDIATE``.

Body methods live in :mod:`meta_flow.state_store.store_bodies`; event,
delivery, replay, projection and lease/permission methods live in
:mod:`meta_flow.state_store.store_events`.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional

from .errors import (
    BUSY,
    CONFLICT,
    CURSOR_WATERMARK_MISMATCH,
    DENIED,
    EXPIRED,
    IDEMPOTENCY_CONFLICT,
    INPUT_GAP,
    INVALID_REQUEST,
    MISSING,
    PROJECT_MISMATCH,
    READ_ONLY,
    SEALED,
    STALE,
    STALE_BODY,
    StateStoreError,
)
from .store_bodies import BodyMixin
from .store_events import EventMixin
from .store_schema import SCHEMA_SQL, default_authorizer, project_row
from .util import (
    SCHEMA_VERSION,
    canonical_json,
    decode_cursor,
    digest_of,
    encode_cursor,
    utc_now,
)


class StateStore(EventMixin, BodyMixin):
    """Authoritative local store for a single project."""

    def __init__(
        self,
        project: str,
        db_path: str | os.PathLike[str],
        *,
        work_root: Optional[str | os.PathLike[str]] = None,
        export_dir: Optional[str | os.PathLike[str]] = None,
        authorizer: Optional[Callable[[Dict[str, Any]], Any]] = None,
        binding_check: Optional[Callable[[Dict[str, Any]], Any]] = None,
        export_hook: Optional[Callable[[Dict[str, Any], Path], None]] = None,
        create: bool = True,
        clock: Callable[[], str] = utc_now,
    ) -> None:
        if not project:
            raise StateStoreError(INVALID_REQUEST, "project is required")
        self.project = project
        self.db_path = Path(db_path)
        self.work_root = Path(work_root) if work_root is not None else None
        self.export_dir = (
            Path(export_dir) if export_dir is not None else self.db_path.parent / "checkpoints"
        )
        self._authorizer = authorizer or default_authorizer
        self._binding_check = binding_check
        self._export_hook = export_hook
        self._clock = clock
        if not self.db_path.exists():
            if not create:
                raise StateStoreError(MISSING, f"store database not found: {self.db_path}")
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), isolation_level=None, timeout=10.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA_SQL)
        if create and not self._has_meta("schema_version"):
            self._conn.execute("BEGIN IMMEDIATE")
            self._meta_set("schema_version", SCHEMA_VERSION)
            self._meta_set("project_id", project)
            self._meta_set("generation", "1")
            self._meta_set("phase", "active")
            self._meta_set("created_at", self._clock())
            self._meta_set("latest_checkpoint_revision", "0")
            self._conn.execute("COMMIT")
        else:
            stored = self._meta_get("project_id")
            if stored != project:
                self.close()
                raise StateStoreError(
                    PROJECT_MISMATCH,
                    f"store belongs to project {stored!r}, not {project!r}",
                    obj=str(self.db_path),
                    rule="single project per store",
                )

    # ------------------------------------------------------------------ meta
    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:  # pragma: no cover
            pass

    def __enter__(self) -> "StateStore":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _has_meta(self, key: str) -> bool:
        row = self._conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row is not None

    def _meta_get(self, key: str, default: Optional[str] = None) -> Optional[str]:
        row = self._conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row is not None else default

    def _meta_set(self, key: str, value: Any) -> None:
        self._conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )

    @property
    def generation(self) -> int:
        return int(self._meta_get("generation", "1"))

    @property
    def phase(self) -> str:
        return self._meta_get("phase", "active") or "active"

    def _current_seq(self) -> int:
        row = self._conn.execute("SELECT COALESCE(MAX(seq), 0) AS s FROM events").fetchone()
        return int(row["s"])

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")

    def _check_project(self, project: str) -> None:
        if project != self.project:
            raise StateStoreError(
                PROJECT_MISMATCH,
                f"operation targets project {project!r} but store is {self.project!r}",
                obj=str(project),
                rule="project isolation",
                alternative="open the store for the target project",
            )

    def _authorize(self, context: Dict[str, Any]) -> None:
        try:
            decision = self._authorizer(context)
        except StateStoreError:
            raise
        except Exception as exc:  # fail closed
            raise StateStoreError(
                DENIED, f"authorization check failed closed: {exc}", rule="fail-closed"
            ) from exc
        if isinstance(decision, dict):
            if not decision.get("allowed", True):
                raise StateStoreError(
                    DENIED,
                    decision.get("reason", "operation denied"),
                    obj=decision.get("object"),
                    rule=decision.get("rule", "authorization"),
                    alternative=decision.get("alternative"),
                    evidence=decision.get("evidence"),
                    details=decision,
                )
            return
        if not decision:
            raise StateStoreError(
                DENIED,
                "operation denied by authorization check",
                rule="authorization",
                alternative="obtain a valid permission for this project and operation",
            )

    def _check_binding(self, context: Dict[str, Any]) -> None:
        if self._binding_check is None:
            return
        try:
            decision = self._binding_check(context)
        except StateStoreError:
            raise
        except Exception as exc:  # fail closed
            raise StateStoreError(
                DENIED, f"binding check failed closed: {exc}", rule="exclusive write point"
            ) from exc
        allowed = decision.get("allowed", True) if isinstance(decision, dict) else bool(decision)
        if not allowed:
            reason = decision.get("reason") if isinstance(decision, dict) else None
            raise StateStoreError(
                DENIED,
                reason or "current session does not hold the exclusive write point",
                rule="exclusive write point binding",
                alternative="re-bind the write point through the handover protocol",
                details=decision if isinstance(decision, dict) else None,
            )

    # --------------------------------------------------------------- snapshot
    def snapshot(
        self,
        project: str,
        at: Optional[int] = None,
        fields: Optional[Iterable[str]] = None,
        cursor: Optional[str] = None,
        *,
        limit: Optional[int] = None,
        actor: Optional[str] = None,
        session: Optional[str] = None,
        audience: Optional[str] = None,
    ) -> Dict[str, Any]:
        self._check_project(project)
        self._authorize(
            {
                "action": "snapshot",
                "project": project,
                "actor": actor,
                "session": session,
                "audience": audience,
            }
        )
        current = self._current_seq()
        if at is None:
            target = current
        else:
            if not isinstance(at, int) or at < 0 or at > current:
                raise StateStoreError(
                    STALE,
                    f"requested watermark {at!r} is outside 0..{current}",
                    obj=f"watermark:{at}",
                    rule="consistent snapshot watermark",
                    alternative="re-read at the current watermark",
                    details={"requested": at, "current": current},
                )
            target = at
        fields_list = list(fields) if fields is not None else None
        fields_digest = digest_of(fields_list)
        generation = self.generation
        after_key: Optional[List[str]] = None
        if cursor is not None:
            try:
                payload = decode_cursor(cursor)
            except Exception as exc:
                raise StateStoreError(
                    CURSOR_WATERMARK_MISMATCH,
                    f"invalid cursor: {exc}",
                    rule="cursor integrity",
                    alternative="restart the snapshot without a cursor",
                ) from exc
            if (
                payload.get("schema") != SCHEMA_VERSION
                or payload.get("seq") != target
                or payload.get("generation") != generation
                or payload.get("fields") != fields_digest
            ):
                raise StateStoreError(
                    CURSOR_WATERMARK_MISMATCH,
                    "cursor belongs to a different watermark, generation or schema",
                    obj="snapshot cursor",
                    rule="cross-watermark cursor is rejected",
                    alternative="re-read at the cursor watermark or restart pagination",
                    details={
                        "cursor": {
                            "seq": payload.get("seq"),
                            "generation": payload.get("generation"),
                            "schema": payload.get("schema"),
                        },
                        "target": {"seq": target, "generation": generation},
                    },
                )
            after_key = payload.get("after")

        rows = self._rows_at(target)
        rows.sort(key=lambda r: r["_sort"])
        if after_key is not None:
            rows = [r for r in rows if r["_sort"] > after_key]
        next_token: Optional[str] = None
        if limit is not None:
            if limit <= 0:
                raise StateStoreError(INVALID_REQUEST, "limit must be positive")
            if len(rows) > limit:
                page = rows[:limit]
                last = page[-1]["_sort"]
                next_token = encode_cursor(
                    {
                        "schema": SCHEMA_VERSION,
                        "generation": generation,
                        "seq": target,
                        "fields": fields_digest,
                        "after": last,
                    }
                )
                rows = page
        out_rows: List[Dict[str, Any]] = []
        for row in rows:
            clean = {k: v for k, v in row.items() if k != "_sort"}
            out_rows.append(project_row(clean, fields_list))
        return {
            "generation": generation,
            "seq": target,
            "schema": SCHEMA_VERSION,
            "rows": out_rows,
            "next": next_token,
        }

    def _rows_at(self, watermark: int) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        entities: Dict[tuple, Dict[str, Any]] = {}
        hist = self._conn.execute(
            "SELECT kind, id, rev, data, seq, deleted FROM entity_history "
            "WHERE project=? AND seq<=? ORDER BY seq ASC, rev ASC",
            (self.project, watermark),
        ).fetchall()
        for row in hist:
            key = (row["kind"], row["id"])
            if int(row["deleted"]):
                entities.pop(key, None)
                continue
            entities[key] = {
                "project": self.project,
                "kind": row["kind"],
                "id": row["id"],
                "rev": int(row["rev"]),
                "data": json.loads(row["data"]),
                "seq": int(row["seq"]),
            }
        for (kind, ident), row in entities.items():
            row["updatedAt"] = None
            row["_sort"] = ["entity", kind, ident, "", "", ""]
            rows.append(row)

        relations: Dict[tuple, Dict[str, Any]] = {}
        rhist = self._conn.execute(
            "SELECT rel, src_kind, src_id, dst_kind, dst_id, valid_from, valid_to, rev, data, seq "
            "FROM relation_history WHERE project=? AND seq<=? AND deleted=0 "
            "ORDER BY seq ASC, rev ASC",
            (self.project, watermark),
        ).fetchall()
        for row in rhist:
            key = (
                row["rel"],
                row["src_kind"],
                row["src_id"],
                row["dst_kind"],
                row["dst_id"],
                row["valid_from"],
            )
            relations[key] = {
                "project": self.project,
                "kind": "relation",
                "rel": row["rel"],
                "id": f"{row['rel']}:{row['src_kind']}:{row['src_id']}->{row['dst_kind']}:{row['dst_id']}",
                "src": {"kind": row["src_kind"], "id": row["src_id"]},
                "dst": {"kind": row["dst_kind"], "id": row["dst_id"]},
                "validFrom": row["valid_from"] or None,
                "validTo": row["valid_to"] or None,
                "rev": int(row["rev"]),
                "data": json.loads(row["data"]),
                "seq": int(row["seq"]),
            }
        for key in sorted(relations):
            row = relations[key]
            row["_sort"] = [
                "relation",
                row["rel"],
                row["src"]["kind"],
                row["src"]["id"],
                row["dst"]["kind"],
                row["dst"]["id"],
            ]
            rows.append(row)

        body_rows = self._conn.execute(
            "SELECT a.body_id, a.version, a.owner_kind, a.owner_id, a.field, a.seq, "
            "b.repo, b.commit_ref, b.path, b.digest, b.length, b.parent_version, b.base_rev "
            "FROM body_assoc a JOIN bodies b ON b.project=a.project AND b.body_id=a.body_id "
            "AND b.version=a.version WHERE a.project=? AND a.seq<=? ORDER BY a.seq ASC",
            (self.project, watermark),
        ).fetchall()
        latest_bodies: Dict[str, Dict[str, Any]] = {}
        for row in body_rows:
            latest_bodies[row["body_id"]] = {
                "project": self.project,
                "kind": "body",
                "id": row["body_id"],
                "rev": int(row["version"]),
                "data": {
                    "id": row["body_id"],
                    "version": int(row["version"]),
                    "repo": row["repo"],
                    "commit": row["commit_ref"],
                    "path": row["path"],
                    "digest": row["digest"],
                    "length": int(row["length"]),
                    "parentVersion": row["parent_version"],
                    "baseRev": row["base_rev"],
                    "owner": {"kind": row["owner_kind"], "id": row["owner_id"]},
                    "field": row["field"],
                },
                "seq": int(row["seq"]),
            }
        for body_id in sorted(latest_bodies):
            row = latest_bodies[body_id]
            row["_sort"] = ["body", body_id, "", "", "", ""]
            rows.append(row)
        return rows

    # ----------------------------------------------------------------- commit
    def commit(
        self,
        envelope: Dict[str, Any],
        changes: Optional[List[Dict[str, Any]]] = None,
        body_refs: Optional[List[Dict[str, Any]]] = None,
        evidence_refs: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        if not isinstance(envelope, dict):
            raise StateStoreError(INVALID_REQUEST, "envelope must be an object")
        missing = [
            k
            for k in ("project", "operation", "requestId", "payloadDigest", "generation")
            if k not in envelope
        ]
        if missing:
            raise StateStoreError(
                INVALID_REQUEST,
                f"envelope missing required fields: {missing}",
                obj="envelope",
                rule="DP common envelope",
                alternative="supply project, operation, requestId, payloadDigest, generation",
            )
        project = envelope["project"]
        self._check_project(project)
        changes = list(changes or [])
        body_refs = list(body_refs or [])
        evidence_refs = list(
            evidence_refs if evidence_refs is not None else envelope.get("evidenceRefs", [])
        )
        request_id = str(envelope["requestId"])
        fingerprint = digest_of(
            {
                "operation": envelope["operation"],
                "payloadDigest": envelope["payloadDigest"],
                "changes": changes,
                "bodyRefs": body_refs,
                "evidenceRefs": evidence_refs,
            }
        )
        self._authorize(
            {
                "action": "commit",
                "project": project,
                "envelope": envelope,
                "changes": changes,
                "bodyRefs": body_refs,
                "evidenceRefs": evidence_refs,
            }
        )
        self._check_binding(
            {
                "project": project,
                "actor": envelope.get("actor"),
                "session": envelope.get("session"),
                "generation": envelope.get("generation"),
                "operation": envelope.get("operation"),
            }
        )
        if not changes and not body_refs:
            raise StateStoreError(INVALID_REQUEST, "commit carries no changes or bodyRefs")

        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT fingerprint, receipt FROM idempotency WHERE project=? AND request_id=?",
                (project, request_id),
            ).fetchone()
            if existing is not None:
                if existing["fingerprint"] == fingerprint:
                    return json.loads(existing["receipt"])
                raise StateStoreError(
                    IDEMPOTENCY_CONFLICT,
                    "same requestId reused with different parameters",
                    obj=f"requestId:{request_id}",
                    rule="idempotency: same key different parameters rejected",
                    alternative="use a new requestId for the changed request",
                    details={
                        "existingPayloadDigest": json.loads(existing["receipt"]).get("payloadDigest"),
                        "incomingPayloadDigest": envelope.get("payloadDigest"),
                    },
                )

            phase = self._meta_get("phase", "active")
            if phase == "sealed":
                raise StateStoreError(
                    SEALED,
                    "old write point is sealed; writes are refused",
                    obj=project,
                    rule="sealed generation",
                    alternative="complete activate to the new generation",
                )
            if phase == "prepared":
                raise StateStoreError(
                    BUSY,
                    "cutover preparation quiesced concurrent writes",
                    obj=project,
                    rule="quiesce during cutover preparation",
                    alternative="retry after cutover completes or abort preparation",
                )
            if phase == "read_only":
                raise StateStoreError(
                    READ_ONLY,
                    "store is read-only pending verification or forward fix",
                    obj=project,
                    rule="read-only recovery boundary",
                    alternative="complete verification/handover before writing",
                )
            if int(envelope["generation"]) != self.generation:
                raise StateStoreError(
                    EXPIRED,
                    "envelope generation does not match the active generation",
                    obj=f"generation:{envelope['generation']}",
                    rule="old generation writes are refused",
                    alternative="re-bind and use the current generation",
                    details={"envelope": envelope["generation"], "current": self.generation},
                )

            expected_map = envelope.get("expectedRev") or {}
            if isinstance(expected_map, list):
                expected_map = {item["key"]: item["rev"] for item in expected_map}

            applied: List[Dict[str, Any]] = []
            event_ids: List[str] = []
            new_revs: Dict[str, int] = {}
            now = self._clock()
            rule_version = str(envelope.get("ruleVersion", "1"))
            subject = str(envelope.get("actor") or "")
            event_index = 0

            for change in changes:
                if not isinstance(change, dict):
                    raise StateStoreError(INVALID_REQUEST, "change must be an object")
                op = change.get("op", "upsert")
                is_relation = op == "relation" or change.get("kind") == "relation"
                if is_relation:
                    if not (change.get("rel") or change.get("id")):
                        raise StateStoreError(
                            INVALID_REQUEST, "relation change requires rel and endpoints"
                        )
                    kind = "relation"
                    ident = str(change.get("id") or change.get("rel"))
                else:
                    if "kind" not in change or "id" not in change:
                        raise StateStoreError(INVALID_REQUEST, "change requires kind and id")
                    kind = str(change["kind"])
                    ident = str(change["id"])
                key = f"{kind}:{ident}"
                expected = change.get("expectedRev", expected_map.get(key))
                change_evidence = change.get("evidence", evidence_refs)
                if op == "delete":
                    row = conn.execute(
                        "SELECT rev FROM entities WHERE project=? AND kind=? AND id=?",
                        (project, kind, ident),
                    ).fetchone()
                    current_rev = int(row["rev"]) if row else 0
                    self._assert_expected(
                        project,
                        kind,
                        ident,
                        current_rev,
                        expected,
                        expected_given=expected is not None,
                    )
                    self._assert_not_sealed(kind, ident)
                    after_rev = current_rev + 1
                    seq = self._insert_event(
                        conn,
                        envelope=envelope,
                        kind="entity.delete",
                        entity_kind=kind,
                        entity_id=ident,
                        before_rev=current_rev,
                        after_rev=after_rev,
                        evidence=change_evidence,
                        payload={"kind": kind, "id": ident, "deleted": True},
                        created_at=now,
                        rule_version=rule_version,
                        subject=subject,
                        index=event_index,
                    )
                    event_index += 1
                    conn.execute(
                        "DELETE FROM entities WHERE project=? AND kind=? AND id=?",
                        (project, kind, ident),
                    )
                    conn.execute(
                        "INSERT INTO entity_history(project, kind, id, rev, data, seq, deleted) "
                        "VALUES(?,?,?,?,?,?,1)",
                        (project, kind, ident, after_rev, "null", seq),
                    )
                    event_ids.append(self._event_id(request_id, event_index - 1))
                    new_revs[key] = after_rev
                    applied.append({"kind": kind, "id": ident, "op": "delete", "rev": after_rev})
                    continue

                if is_relation:
                    result = self._apply_relation_change(
                        conn,
                        envelope=envelope,
                        change=change,
                        expected=expected,
                        expected_map=expected_map,
                        evidence=change_evidence,
                        created_at=now,
                        rule_version=rule_version,
                        subject=subject,
                        request_id=request_id,
                        index=event_index,
                    )
                    event_index += 1
                    event_ids.append(self._event_id(request_id, event_index - 1))
                    applied.append(result["applied"])
                    new_revs[result["applied"]["key"]] = result["applied"]["rev"]
                    continue

                row = conn.execute(
                    "SELECT rev FROM entities WHERE project=? AND kind=? AND id=?",
                    (project, kind, ident),
                ).fetchone()
                current_rev = int(row["rev"]) if row else 0
                self._assert_expected(
                    project,
                    kind,
                    ident,
                    current_rev,
                    expected,
                    expected_given=expected is not None,
                )
                self._assert_not_sealed(kind, ident)
                data = change.get("data")
                if data is None:
                    raise StateStoreError(INVALID_REQUEST, f"change {key} missing data")
                after_rev = current_rev + 1
                seq = self._insert_event(
                    conn,
                    envelope=envelope,
                    kind="entity.upsert" if current_rev else "entity.create",
                    entity_kind=kind,
                    entity_id=ident,
                    before_rev=current_rev,
                    after_rev=after_rev,
                    evidence=change_evidence,
                    payload={"kind": kind, "id": ident, "data": data},
                    created_at=now,
                    rule_version=rule_version,
                    subject=subject,
                    index=event_index,
                )
                event_index += 1
                conn.execute(
                    "INSERT INTO entities(project, kind, id, rev, data, seq, updated_at) "
                    "VALUES(?,?,?,?,?,?,?) ON CONFLICT(project, kind, id) DO UPDATE SET "
                    "rev=excluded.rev, data=excluded.data, seq=excluded.seq, updated_at=excluded.updated_at",
                    (project, kind, ident, after_rev, canonical_json(data), seq, now),
                )
                conn.execute(
                    "INSERT INTO entity_history(project, kind, id, rev, data, seq, deleted) "
                    "VALUES(?,?,?,?,?,?,0)",
                    (project, kind, ident, after_rev, canonical_json(data), seq),
                )
                event_ids.append(self._event_id(request_id, event_index - 1))
                new_revs[key] = after_rev
                applied.append({"kind": kind, "id": ident, "op": "upsert", "rev": after_rev})

            for ref in body_refs:
                result = self._apply_body_ref(
                    conn,
                    envelope=envelope,
                    ref=ref,
                    evidence=evidence_refs,
                    created_at=now,
                    rule_version=rule_version,
                    subject=subject,
                    request_id=request_id,
                    index=event_index,
                )
                event_index += 1
                event_ids.append(self._event_id(request_id, event_index - 1))
                applied.append(result["applied"])
                new_revs[result["applied"]["key"]] = result["applied"]["rev"]

            seq = self._current_seq()
            operation_id = f"op-{digest_of([project, request_id, fingerprint])[:16]}"
            receipt: Dict[str, Any] = {
                "operationId": operation_id,
                "project": project,
                "requestId": request_id,
                "sequence": seq,
                "seq": seq,
                "newRev": new_revs,
                "result": {"status": "COMMITTED", "applied": applied},
                "evidenceRefs": evidence_refs,
                "nextOwner": envelope.get("nextOwner"),
                "ruleVersion": rule_version,
                "payloadDigest": envelope.get("payloadDigest"),
                "committedAt": now,
                "events": event_ids,
            }
            conn.execute(
                "INSERT INTO idempotency(project, request_id, fingerprint, operation_id, receipt, created_at) "
                "VALUES(?,?,?,?,?,?)",
                (project, request_id, fingerprint, operation_id, canonical_json(receipt), now),
            )
            return receipt

    @staticmethod
    def _event_id(request_id: str, index: int) -> str:
        return f"{request_id}:{index}"

    def _insert_event(
        self,
        conn: sqlite3.Connection,
        *,
        envelope: Dict[str, Any],
        kind: str,
        entity_kind: str,
        entity_id: str,
        before_rev: int,
        after_rev: int,
        evidence: Any,
        payload: Dict[str, Any],
        created_at: str,
        rule_version: str,
        subject: str,
        index: int,
    ) -> int:
        request_id = str(envelope["requestId"])
        event_id = self._event_id(request_id, index)
        cur = conn.execute(
            "INSERT INTO events(event_id, project, kind, entity_kind, entity_id, before_rev, after_rev, "
            "request_id, subject, rule_version, evidence, created_at, payload) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                event_id,
                self.project,
                kind,
                entity_kind,
                entity_id,
                before_rev,
                after_rev,
                request_id,
                subject,
                rule_version,
                canonical_json(evidence or []),
                created_at,
                canonical_json(payload),
            ),
        )
        return int(cur.lastrowid)

    def _assert_expected(
        self,
        project: str,
        kind: str,
        ident: str,
        current_rev: int,
        expected: Optional[int],
        *,
        expected_given: bool,
    ) -> None:
        if expected_given:
            if int(expected) != current_rev:
                raise StateStoreError(
                    STALE,
                    f"revision mismatch for {kind}:{ident}",
                    obj=f"{kind}:{ident}",
                    rule="optimistic revision check",
                    alternative="re-read the entity and resubmit with the current revision",
                    details={"expected": int(expected), "current": current_rev},
                )
        elif current_rev != 0:
            raise StateStoreError(
                STALE,
                f"expectedRev required to modify existing {kind}:{ident}",
                obj=f"{kind}:{ident}",
                rule="optimistic revision check",
                alternative="re-read and supply expectedRev",
                details={"current": current_rev},
            )

    def _assert_not_sealed(self, kind: str, ident: str) -> None:
        row = self._conn.execute(
            "SELECT reason FROM conflicts WHERE project=? AND entity_kind=? AND entity_id=? AND resolved=0",
            (self.project, kind, ident),
        ).fetchone()
        if row is not None:
            raise StateStoreError(
                CONFLICT,
                f"writes to {kind}:{ident} are sealed by an unresolved conflict",
                obj=f"{kind}:{ident}",
                rule="conflict seal",
                alternative="resolve the event replay conflict before writing",
                details={"reason": row["reason"]},
            )

    def _apply_relation_change(
        self,
        conn: sqlite3.Connection,
        *,
        envelope: Dict[str, Any],
        change: Dict[str, Any],
        expected: Optional[int],
        expected_map: Dict[str, Any],
        evidence: Any,
        created_at: str,
        rule_version: str,
        subject: str,
        request_id: str,
        index: int,
    ) -> Dict[str, Any]:
        rel = str(change.get("rel") or change.get("id"))
        src = change.get("src") or {}
        dst = change.get("dst") or {}
        if (
            not rel
            or not src.get("kind")
            or not src.get("id")
            or not dst.get("kind")
            or not dst.get("id")
        ):
            raise StateStoreError(
                INVALID_REQUEST, "relation change requires rel, src{kind,id} and dst{kind,id}"
            )
        for endpoint in (src, dst):
            present = conn.execute(
                "SELECT 1 FROM entities WHERE project=? AND kind=? AND id=?",
                (self.project, endpoint["kind"], endpoint["id"]),
            ).fetchone()
            if present is None:
                raise StateStoreError(
                    INPUT_GAP,
                    f"relation endpoint {endpoint['kind']}:{endpoint['id']} does not exist",
                    obj=f"relation:{rel}",
                    rule="relation endpoints must resolve",
                    alternative="create the endpoint entity in the same or earlier commit",
                )
        valid_from = str(change.get("validFrom") or "")
        valid_to = str(change.get("validTo") or "")
        if valid_from and valid_to and valid_to <= valid_from:
            raise StateStoreError(
                INVALID_REQUEST,
                "relation effective interval validTo must be after validFrom",
                obj=f"relation:{rel}",
                rule="effective interval",
            )
        key = f"relation:{rel}:{src['kind']}:{src['id']}->{dst['kind']}:{dst['id']}:{valid_from}"
        expected_val = change.get("expectedRev", expected_map.get(key))
        row = conn.execute(
            "SELECT rev FROM relations WHERE project=? AND rel=? AND src_kind=? AND src_id=? "
            "AND dst_kind=? AND dst_id=? AND valid_from=?",
            (self.project, rel, src["kind"], src["id"], dst["kind"], dst["id"], valid_from),
        ).fetchone()
        current_rev = int(row["rev"]) if row else 0
        self._assert_expected(
            self.project,
            "relation",
            key,
            current_rev,
            expected_val,
            expected_given=expected_val is not None,
        )
        self._assert_not_sealed("relation", key)
        after_rev = current_rev + 1
        data = change.get("data", {})
        seq = self._insert_event(
            conn,
            envelope=envelope,
            kind="relation.upsert" if current_rev else "relation.create",
            entity_kind="relation",
            entity_id=key,
            before_rev=current_rev,
            after_rev=after_rev,
            evidence=evidence,
            payload={
                "rel": rel,
                "src": src,
                "dst": dst,
                "validFrom": valid_from or None,
                "validTo": valid_to or None,
                "data": data,
            },
            created_at=created_at,
            rule_version=rule_version,
            subject=subject,
            index=index,
        )
        conn.execute(
            "INSERT INTO relations(project, rel, src_kind, src_id, dst_kind, dst_id, valid_from, valid_to, "
            "rev, data, seq, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(project, rel, src_kind, src_id, dst_kind, dst_id, valid_from) DO UPDATE SET "
            "valid_to=excluded.valid_to, rev=excluded.rev, data=excluded.data, seq=excluded.seq, "
            "updated_at=excluded.updated_at",
            (
                self.project,
                rel,
                src["kind"],
                src["id"],
                dst["kind"],
                dst["id"],
                valid_from,
                valid_to,
                after_rev,
                canonical_json(data),
                seq,
                created_at,
            ),
        )
        conn.execute(
            "INSERT INTO relation_history(project, rel, src_kind, src_id, dst_kind, dst_id, valid_from, "
            "rev, valid_to, data, seq, deleted) VALUES(?,?,?,?,?,?,?,?,?,?,?,0)",
            (
                self.project,
                rel,
                src["kind"],
                src["id"],
                dst["kind"],
                dst["id"],
                valid_from,
                after_rev,
                valid_to,
                canonical_json(data),
                seq,
            ),
        )
        return {
            "applied": {"kind": "relation", "id": key, "key": key, "op": "upsert", "rev": after_rev}
        }

    def _apply_body_ref(
        self,
        conn: sqlite3.Connection,
        *,
        envelope: Dict[str, Any],
        ref: Dict[str, Any],
        evidence: Any,
        created_at: str,
        rule_version: str,
        subject: str,
        request_id: str,
        index: int,
    ) -> Dict[str, Any]:
        body_id = str(ref.get("id"))
        version = int(ref.get("version", 0))
        owner = ref.get("owner") or {}
        owner_kind = str(owner.get("kind") or ref.get("ownerKind") or "")
        owner_id = str(owner.get("id") or ref.get("ownerId") or "")
        field = str(ref.get("field") or "body")
        if not body_id or not version or not owner_kind or not owner_id:
            raise StateStoreError(
                INVALID_REQUEST,
                "bodyRef requires id, version and owner{kind,id}",
            )
        # A body replay conflict seals association writes for that body id
        # until an explicit resolve_conflict clears it.
        self._assert_not_sealed("body", body_id)
        body = conn.execute(
            "SELECT * FROM bodies WHERE project=? AND body_id=? AND version=?",
            (self.project, body_id, version),
        ).fetchone()
        if body is None:
            raise StateStoreError(
                MISSING,
                f"body version {body_id}@{version} is not pinned",
                obj=f"body:{body_id}@{version}",
                rule="body must be pinned before commit",
                alternative="pin the exact bytes first, then commit the digest",
            )
        # baseline check: current associated head for this body id
        head = conn.execute(
            "SELECT version FROM body_assoc WHERE project=? AND body_id=? ORDER BY version DESC LIMIT 1",
            (self.project, body_id),
        ).fetchone()
        head_version = int(head["version"]) if head is not None else None
        base_rev = ref.get("baseRev", body["base_rev"])
        if head_version is not None and head_version != version:
            if head_version != (int(base_rev) if base_rev is not None else None):
                approval_ref = ref.get("approvalRef") or body["approval_ref"]
                merged_from = ref.get("mergedFrom")
                if merged_from is None and body["merged_from"]:
                    merged_from = json.loads(body["merged_from"])
                merged_ok = bool(
                    approval_ref
                    and merged_from
                    and str(head_version) in {str(x) for x in merged_from}
                    and str(version) in {str(x) for x in merged_from}
                )
                if not merged_ok:
                    common = conn.execute(
                        "SELECT version, digest, path, length FROM bodies WHERE project=? AND body_id=? AND version=?",
                        (self.project, body_id, head_version),
                    ).fetchone()
                    incoming = {
                        "id": body_id,
                        "version": version,
                        "digest": body["digest"],
                        "path": body["path"],
                        "length": int(body["length"]),
                    }
                    baseline = (
                        {
                            "id": body_id,
                            "version": int(common["version"]),
                            "digest": common["digest"],
                            "path": common["path"],
                            "length": int(common["length"]),
                        }
                        if common is not None
                        else None
                    )
                    raise StateStoreError(
                        STALE_BODY,
                        "body baseline changed; human merge and re-bound approval required",
                        obj=f"body:{body_id}@{version}",
                        rule="baseRev baseline must match current head",
                        alternative="human merge both drafts, pin merged body, then re-bind approval",
                        details={
                            "commonBaseline": baseline,
                            "existingDraft": common
                            and {
                                "id": body_id,
                                "version": int(common["version"]),
                                "digest": common["digest"],
                                "path": common["path"],
                                "length": int(common["length"]),
                            },
                            "incomingDraft": incoming,
                        },
                    )
        existing_assoc = conn.execute(
            "SELECT owner_kind, owner_id, field FROM body_assoc WHERE project=? AND body_id=? AND version=?",
            (self.project, body_id, version),
        ).fetchone()
        if existing_assoc is not None:
            if (
                existing_assoc["owner_kind"] != owner_kind
                or existing_assoc["owner_id"] != owner_id
                or existing_assoc["field"] != field
            ):
                raise StateStoreError(
                    CONFLICT,
                    f"body version {body_id}@{version} already associated with another owner",
                    obj=f"body:{body_id}@{version}",
                    rule="one association per body version",
                    alternative="pin a new body version for the other owner",
                )
            return {
                "applied": {
                    "kind": "body",
                    "id": f"{body_id}@{version}",
                    "key": f"body:{body_id}@{version}",
                    "op": "associate",
                    "rev": version,
                }
            }
        key = f"body:{body_id}@{version}"
        seq = self._insert_event(
            conn,
            envelope=envelope,
            kind="body.associate",
            entity_kind="body",
            entity_id=body_id,
            before_rev=head_version or 0,
            after_rev=version,
            evidence=evidence,
            payload={
                "id": body_id,
                "version": version,
                "owner": {"kind": owner_kind, "id": owner_id},
                "field": field,
                "digest": body["digest"],
                "parentVersion": body["parent_version"],
                "baseRev": body["base_rev"],
            },
            created_at=created_at,
            rule_version=rule_version,
            subject=subject,
            index=index,
        )
        conn.execute(
            "INSERT INTO body_assoc(project, body_id, version, owner_kind, owner_id, field, seq, created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (self.project, body_id, version, owner_kind, owner_id, field, seq, created_at),
        )
        conn.execute(
            "UPDATE bodies SET state='associated' WHERE project=? AND body_id=? AND version=?",
            (self.project, body_id, version),
        )
        return {
            "applied": {
                "kind": "body",
                "id": f"{body_id}@{version}",
                "key": key,
                "op": "associate",
                "rev": version,
            }
        }

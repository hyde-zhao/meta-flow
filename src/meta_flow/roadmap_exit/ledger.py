"""SQLite ledger for roadmap exits (project-exclusive transactions, receipts)."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .util import jsonable

_SCHEMA = """
CREATE TABLE IF NOT EXISTS exits (
    exit_id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    roadmap TEXT NOT NULL,
    phase TEXT NOT NULL,
    rev INTEGER NOT NULL,
    status TEXT NOT NULL,
    frozen INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    manifest_json TEXT NOT NULL,
    manifest_digest TEXT NOT NULL,
    manifest_updated_at TEXT,
    watermark_json TEXT,
    closing_user_json TEXT,
    closing_at TEXT,
    final_result_json TEXT,
    cancelled_at TEXT,
    cancel_reason TEXT
);
CREATE INDEX IF NOT EXISTS ix_exits_project ON exits(project, roadmap, status);
CREATE UNIQUE INDEX IF NOT EXISTS ux_exit_active_roadmap
    ON exits(project, roadmap) WHERE status IN ('closing', 'closed');
CREATE TABLE IF NOT EXISTS close_intents (
    exit_id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    roadmap TEXT NOT NULL,
    manifest_digest TEXT NOT NULL,
    request_id TEXT NOT NULL,
    summary_json TEXT NOT NULL,
    result_json TEXT NOT NULL,
    audit_json TEXT NOT NULL,
    manifest_json TEXT NOT NULL,
    watermark_json TEXT,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS items (
    exit_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    base_revision INTEGER NOT NULL,
    revision INTEGER NOT NULL,
    action TEXT NOT NULL,
    disposition_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (exit_id, item_id)
);
CREATE TABLE IF NOT EXISTS project_dispositions (
    project TEXT NOT NULL,
    roadmap TEXT NOT NULL,
    item_id TEXT NOT NULL,
    base_revision INTEGER NOT NULL,
    revision INTEGER NOT NULL,
    action TEXT NOT NULL,
    disposition_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project, roadmap, item_id)
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    exit_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_events_exit ON events(exit_id, seq);
CREATE UNIQUE INDEX IF NOT EXISTS ux_exit_closed_event
    ON events(exit_id) WHERE kind = 'roadmap.exit.closed';
"""


def _dumps(value: Any) -> str:
    return json.dumps(jsonable(value), sort_keys=True, ensure_ascii=False)


def _loads(value: str | None) -> Any:
    if value is None:
        return None
    return json.loads(value)


class ExitLedger:
    """Persistent exit ledger.

    For file-backed databases every operation uses a fresh connection with
    ``BEGIN IMMEDIATE`` so two processes/threads serialize on the project
    exclusive transaction. ``:memory:`` keeps one connection guarded by a lock.
    """

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self._memory = str(db_path) == ":memory:"
        self._path = str(db_path)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self._path,
            timeout=15.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 15000")
        return conn

    def _init_schema(self) -> None:
        if self._memory:
            self._conn = self._connect()
            self._conn.execute("PRAGMA journal_mode = MEMORY")
            self._conn.executescript(_SCHEMA)
            return
        Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(_SCHEMA)
        finally:
            conn.close()

    @contextmanager
    def transaction(self, *, write: bool = True) -> Iterator[sqlite3.Connection]:
        if self._memory:
            with self._lock:
                assert self._conn is not None
                conn = self._conn
                conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                try:
                    yield conn
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
                else:
                    conn.execute("COMMIT")
            return
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")
        finally:
            conn.close()

    def close(self) -> None:
        if self._memory and self._conn is not None:
            with self._lock:
                self._conn.close()
                self._conn = None

    # --- exits -------------------------------------------------------------

    def insert_exit(
        self,
        conn: sqlite3.Connection,
        *,
        exit_id: str,
        project: str,
        roadmap: str,
        phase: str,
        rev: int,
        manifest: Mapping[str, Any],
        manifest_digest: str,
        watermark: Mapping[str, Any] | None,
        at: str,
    ) -> None:
        conn.execute(
            """
            INSERT INTO exits (
                exit_id, project, roadmap, phase, rev, status, frozen,
                created_at, updated_at, manifest_json, manifest_digest,
                manifest_updated_at, watermark_json
            ) VALUES (?, ?, ?, ?, ?, 'prepared', 0, ?, ?, ?, ?, ?, ?)
            """,
            (
                exit_id,
                project,
                roadmap,
                phase,
                rev,
                at,
                at,
                _dumps(manifest),
                manifest_digest,
                at,
                _dumps(watermark) if watermark is not None else None,
            ),
        )

    def get_exit(self, conn: sqlite3.Connection, exit_id: str) -> dict[str, Any] | None:
        row = conn.execute("SELECT * FROM exits WHERE exit_id = ?", (exit_id,)).fetchone()
        return dict(row) if row is not None else None

    def update_manifest(
        self,
        conn: sqlite3.Connection,
        exit_id: str,
        *,
        manifest: Mapping[str, Any],
        manifest_digest: str,
        watermark: Mapping[str, Any] | None,
        at: str,
    ) -> None:
        conn.execute(
            """
            UPDATE exits
               SET manifest_json = ?, manifest_digest = ?, manifest_updated_at = ?,
                   watermark_json = ?, updated_at = ?
             WHERE exit_id = ?
            """,
            (
                _dumps(manifest),
                manifest_digest,
                at,
                _dumps(watermark) if watermark is not None else None,
                at,
                exit_id,
            ),
        )

    def mark_closing(
        self, conn: sqlite3.Connection, exit_id: str, *, user: Mapping[str, Any], at: str
    ) -> None:
        conn.execute(
            """
            UPDATE exits
               SET status = 'closing', frozen = 1, closing_user_json = ?,
                   closing_at = ?, updated_at = ?
             WHERE exit_id = ?
            """,
            (_dumps(user), at, at, exit_id),
        )

    def mark_closed(
        self,
        conn: sqlite3.Connection,
        exit_id: str,
        *,
        result: Mapping[str, Any],
        at: str,
    ) -> None:
        conn.execute(
            """
            UPDATE exits
               SET status = 'closed', frozen = 0, final_result_json = ?,
                   updated_at = ?
             WHERE exit_id = ?
            """,
            (_dumps(result), at, exit_id),
        )

    def mark_cancelled(
        self,
        conn: sqlite3.Connection,
        exit_id: str,
        *,
        result: Mapping[str, Any],
        reason: str,
        at: str,
    ) -> None:
        conn.execute(
            """
            UPDATE exits
               SET status = 'cancelled', frozen = 0, final_result_json = ?,
                   cancelled_at = ?, cancel_reason = ?, updated_at = ?
             WHERE exit_id = ?
            """,
            (_dumps(result), at, reason, at, exit_id),
        )

    def active_closing(
        self, conn: sqlite3.Connection, project: str, roadmap: str | None = None
    ) -> list[dict[str, Any]]:
        if roadmap is None:
            rows = conn.execute(
                "SELECT * FROM exits WHERE project = ? AND status = 'closing' "
                "ORDER BY created_at",
                (project,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM exits WHERE project = ? AND roadmap = ? "
                "AND status = 'closing' ORDER BY created_at",
                (project, roadmap),
            ).fetchall()
        return [dict(r) for r in rows]

    def exits_for_roadmap(
        self,
        conn: sqlite3.Connection,
        project: str,
        roadmap: str,
        statuses: tuple[str, ...] = ("closing", "closed"),
    ) -> list[dict[str, Any]]:
        placeholders = ", ".join("?" for _ in statuses)
        rows = conn.execute(
            f"SELECT * FROM exits WHERE project = ? AND roadmap = ? "
            f"AND status IN ({placeholders}) ORDER BY created_at, exit_id",
            (project, roadmap, *statuses),
        ).fetchall()
        return [dict(r) for r in rows]

    def closed_event_count_for_roadmap(
        self, conn: sqlite3.Connection, project: str, roadmap: str
    ) -> int:
        row = conn.execute(
            """
            SELECT COUNT(*) AS n
              FROM events e
              JOIN exits x ON x.exit_id = e.exit_id
             WHERE x.project = ? AND x.roadmap = ?
               AND e.kind = 'roadmap.exit.closed'
            """,
            (project, roadmap),
        ).fetchone()
        return int(row["n"])

    # --- close intents (replayable snapshot commit) -----------------------

    def save_intent(
        self,
        conn: sqlite3.Connection,
        *,
        exit_id: str,
        project: str,
        roadmap: str,
        manifest_digest: str,
        request_id: str,
        summary: Mapping[str, Any],
        result: Mapping[str, Any],
        audit: Mapping[str, Any],
        manifest: Mapping[str, Any],
        watermark: Mapping[str, Any] | None,
        at: str,
    ) -> None:
        conn.execute(
            """
            INSERT INTO close_intents (
                exit_id, project, roadmap, manifest_digest, request_id,
                summary_json, result_json, audit_json, manifest_json,
                watermark_json, at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                exit_id,
                project,
                roadmap,
                manifest_digest,
                request_id,
                _dumps(summary),
                _dumps(result),
                _dumps(audit),
                _dumps(manifest),
                _dumps(watermark) if watermark is not None else None,
                at,
            ),
        )

    def get_intent(
        self, conn: sqlite3.Connection, exit_id: str
    ) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT * FROM close_intents WHERE exit_id = ?", (exit_id,)
        ).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["summary"] = _loads(data["summary_json"])
        data["result"] = _loads(data["result_json"])
        data["audit"] = _loads(data["audit_json"])
        data["manifest"] = _loads(data["manifest_json"])
        data["watermark"] = _loads(data["watermark_json"])
        return data

    def delete_intent(self, conn: sqlite3.Connection, exit_id: str) -> None:
        conn.execute("DELETE FROM close_intents WHERE exit_id = ?", (exit_id,))

    # --- item dispositions -------------------------------------------------

    def record_disposition(
        self,
        conn: sqlite3.Connection,
        *,
        exit_id: str,
        project: str,
        roadmap: str,
        item_id: str,
        base_revision: int,
        revision: int,
        action: str,
        disposition: Mapping[str, Any],
        at: str,
    ) -> None:
        payload = _dumps(disposition)
        conn.execute(
            """
            INSERT INTO items (
                exit_id, item_id, base_revision, revision, action,
                disposition_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(exit_id, item_id) DO UPDATE SET
                base_revision = excluded.base_revision,
                revision = excluded.revision,
                action = excluded.action,
                disposition_json = excluded.disposition_json,
                updated_at = excluded.updated_at
            """,
            (exit_id, item_id, base_revision, revision, action, payload, at),
        )
        conn.execute(
            """
            INSERT INTO project_dispositions (
                project, roadmap, item_id, base_revision, revision,
                action, disposition_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(project, roadmap, item_id) DO UPDATE SET
                base_revision = excluded.base_revision,
                revision = excluded.revision,
                action = excluded.action,
                disposition_json = excluded.disposition_json,
                updated_at = excluded.updated_at
            """,
            (project, roadmap, item_id, base_revision, revision, action, payload, at),
        )

    def dispositions_for_exit(
        self, conn: sqlite3.Connection, exit_id: str
    ) -> dict[str, dict[str, Any]]:
        rows = conn.execute(
            "SELECT * FROM items WHERE exit_id = ? ORDER BY item_id", (exit_id,)
        ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            data = dict(row)
            data["disposition"] = _loads(data.pop("disposition_json"))
            out[data["item_id"]] = data
        return out

    def project_dispositions(
        self, conn: sqlite3.Connection, project: str, roadmap: str
    ) -> dict[str, dict[str, Any]]:
        rows = conn.execute(
            "SELECT * FROM project_dispositions WHERE project = ? AND roadmap = ? "
            "ORDER BY item_id",
            (project, roadmap),
        ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            data = dict(row)
            data["disposition"] = _loads(data.pop("disposition_json"))
            out[data["item_id"]] = data
        return out

    # --- events ------------------------------------------------------------

    def append_event(
        self,
        conn: sqlite3.Connection,
        exit_id: str,
        kind: str,
        payload: Mapping[str, Any],
        at: str,
    ) -> int:
        cur = conn.execute(
            "INSERT INTO events (exit_id, kind, payload_json, at) VALUES (?, ?, ?, ?)",
            (exit_id, kind, _dumps(payload), at),
        )
        return int(cur.lastrowid)

    def events_for_exit(self, conn: sqlite3.Connection, exit_id: str) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT seq, kind, payload_json, at FROM events WHERE exit_id = ? ORDER BY seq",
            (exit_id,),
        ).fetchall()
        return [
            {
                "seq": row["seq"],
                "kind": row["kind"],
                "payload": _loads(row["payload_json"]),
                "at": row["at"],
            }
            for row in rows
        ]

    def closed_event_count(self, conn: sqlite3.Connection, exit_id: str) -> int:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM events WHERE exit_id = ? AND kind = 'roadmap.exit.closed'",
            (exit_id,),
        ).fetchone()
        return int(row["n"])


class PersistedLedgerError(ValueError):
    """Persistent exit ledger could not be read or is malformed."""


def read_persisted_dispositions(
    db_path: str | Path,
    *,
    project: str,
    roadmap: str | None = None,
) -> tuple[dict[str, Any], ...]:
    """Read persisted project dispositions without writing to the ledger.

    Opens the SQLite file in read-only mode so CLI readback cannot create or
    mutate state.  Malformed files/rows fail closed with
    :class:`PersistedLedgerError`.
    """

    path = Path(db_path)
    if not path.is_file():
        return ()
    uri = f"file:{path.resolve().as_posix()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            if roadmap is None:
                rows = conn.execute(
                    "SELECT project, roadmap, item_id, base_revision, revision, "
                    "action, disposition_json, updated_at FROM project_dispositions "
                    "WHERE project = ? ORDER BY roadmap, item_id",
                    (project,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT project, roadmap, item_id, base_revision, revision, "
                    "action, disposition_json, updated_at FROM project_dispositions "
                    "WHERE project = ? AND roadmap = ? ORDER BY item_id",
                    (project, roadmap),
                ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise PersistedLedgerError(f"无法只读读取持久退出账本：{path}: {exc}") from exc
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            payload = json.loads(row["disposition_json"])
        except (TypeError, ValueError) as exc:
            raise PersistedLedgerError(
                f"持久退出账本处置记录不是合法 JSON：{row['item_id']}"
            ) from exc
        if not isinstance(payload, Mapping):
            raise PersistedLedgerError(
                f"持久退出账本处置记录必须为对象：{row['item_id']}"
            )
        data = dict(row)
        data["disposition"] = payload
        data.pop("disposition_json", None)
        out.append(data)
    return tuple(out)

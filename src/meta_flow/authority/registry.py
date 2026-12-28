"""Protected local registry: SQLite transaction ledger + signed marker file.

The registry lives outside the project copy (``protected_dir`` validated at
construction time). It stores home generation, monotonic fence, leases,
moves, revocations, consumed challenges and immutable audit events. A signed
marker file mirrors the head so freshness can be proven before issuing
authority.
"""

from __future__ import annotations

import fcntl
import hmac
import json
import os
import re
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

from .clock import iso, utcnow
from .errors import AuthorityBusy, AuthorityDenied, AuthorityUncertain, Code
from .models import canonical_json, sha256_hex

SCHEMA_VERSION = "1"
_SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS homes (
    generation INTEGER PRIMARY KEY,
    project_id TEXT NOT NULL,
    machine_id TEXT NOT NULL,
    state TEXT NOT NULL,
    activated_at TEXT,
    retired_at TEXT,
    seal_id TEXT,
    retire_id TEXT,
    challenge_digest TEXT,
    watermark TEXT,
    source_machine_id TEXT,
    source_generation INTEGER
);
CREATE TABLE IF NOT EXISTS leases (
    lease_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    home_generation INTEGER NOT NULL,
    task_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    round INTEGER NOT NULL,
    owner TEXT NOT NULL,
    role TEXT NOT NULL,
    host TEXT NOT NULL,
    session_id TEXT NOT NULL,
    scope_digest TEXT NOT NULL,
    paths TEXT NOT NULL,
    fence INTEGER NOT NULL,
    revision INTEGER NOT NULL,
    issued_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    last_renew_at REAL,
    last_renew_request_id TEXT,
    last_renew_expires_at REAL,
    last_renew_digest TEXT,
    request_id TEXT,
    request_digest TEXT,
    credential_json TEXT NOT NULL,
    status TEXT NOT NULL,
    released_at REAL,
    handoff_id TEXT,
    reclaimed_at REAL,
    revoke_reason TEXT,
    last_heartbeat_at REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS leases_request_id_uq
    ON leases(request_id) WHERE request_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS leases_active_uq
    ON leases(task_id, stage, round) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS leases_task_idx ON leases(task_id, status);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    at TEXT NOT NULL,
    actor TEXT,
    session_id TEXT,
    payload TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'events are immutable'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'events are immutable'); END;
CREATE TABLE IF NOT EXISTS handoffs (
    handoff_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    lease_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    round INTEGER NOT NULL,
    owner TEXT NOT NULL,
    target TEXT,
    checkpoint_json TEXT NOT NULL,
    checkpoint_digest TEXT NOT NULL,
    request_id TEXT,
    lease_fence INTEGER NOT NULL,
    fence INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS handoffs_request_id_uq
    ON handoffs(request_id) WHERE request_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS handoffs_lease_idx ON handoffs(lease_id);
CREATE TABLE IF NOT EXISTS external_actions (
    action_id TEXT PRIMARY KEY,
    op_id TEXT NOT NULL UNIQUE,
    project_id TEXT NOT NULL,
    lease_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    round INTEGER NOT NULL,
    owner TEXT NOT NULL,
    session_id TEXT NOT NULL,
    target TEXT,
    state TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    confirmed_at TEXT,
    evidence TEXT
);
CREATE INDEX IF NOT EXISTS external_actions_lease_idx
    ON external_actions(lease_id, state);
CREATE TABLE IF NOT EXISTS moves (
    move_id TEXT PRIMARY KEY,
    challenge_digest TEXT NOT NULL UNIQUE,
    target_digest TEXT NOT NULL,
    target_machine_id TEXT NOT NULL,
    target_protected_dir TEXT NOT NULL,
    target_project_dir TEXT,
    source_generation INTEGER NOT NULL,
    source_machine_id TEXT NOT NULL,
    state TEXT NOT NULL,
    seal_id TEXT,
    retire_id TEXT,
    watermark_revision INTEGER NOT NULL,
    watermark_digest TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    retired_at TEXT,
    activated_at TEXT,
    retire_credential_json TEXT,
    activation_receipt_json TEXT
);
CREATE TABLE IF NOT EXISTS activations (
    project_id TEXT PRIMARY KEY,
    machine_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    source_machine_id TEXT,
    source_generation INTEGER,
    challenge_digest TEXT UNIQUE,
    retire_id TEXT,
    watermark_revision INTEGER,
    watermark_digest TEXT,
    activated_at TEXT NOT NULL,
    receipt_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS consumed_challenges (
    challenge_digest TEXT PRIMARY KEY,
    move_id TEXT,
    target_machine_id TEXT,
    source_generation INTEGER,
    state TEXT NOT NULL,
    consumed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS renew_log (
    request_id TEXT PRIMARY KEY,
    lease_id TEXT NOT NULL,
    digest TEXT NOT NULL,
    expires_at REAL NOT NULL,
    at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS revocations (
    rev_id INTEGER PRIMARY KEY AUTOINCREMENT,
    generation INTEGER NOT NULL,
    fence_before INTEGER NOT NULL,
    fence_after INTEGER NOT NULL,
    reason TEXT NOT NULL,
    evidence TEXT NOT NULL,
    at TEXT NOT NULL,
    actor TEXT,
    session_id TEXT
);
CREATE TABLE IF NOT EXISTS heartbeats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lease_id TEXT,
    task_id TEXT,
    stage TEXT,
    round INTEGER,
    session_id TEXT,
    host TEXT,
    observed_at TEXT,
    received_at TEXT NOT NULL,
    status TEXT NOT NULL,
    observation_only INTEGER NOT NULL DEFAULT 1
);
"""

_MARKER_CORE_KEYS = (
    "schema",
    "project_id",
    "machine_id",
    "state",
    "home_generation",
    "fence",
    "active_lease_ids",
    "last_event_seq",
    "revocation_count",
    "activation_challenge",
)


def safe_name(value: str) -> str:
    if _SAFE_NAME.match(value):
        return value
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value)[:40].strip("._") or "item"
    return f"{cleaned}-{sha256(value.encode('utf-8')).hexdigest()[:8]}"


def registry_db_path(project_id: str, protected_dir: str | Path) -> Path:
    root = Path(protected_dir).expanduser().resolve() / "authority"
    return root / f"{safe_name(project_id)}.registry.sqlite3"


def _is_within(child: Path, parent: Path) -> bool:
    return child == parent or parent in child.parents


def atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        os.write(fd, text.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


class ProtectedRegistry:
    """Per-project, per-machine protected registration outside the project copy."""

    def __init__(
        self,
        project_id: str,
        protected_dir: str | Path,
        machine_id: str,
        *,
        project_dir: str | Path | None = None,
        busy_timeout_ms: int = 5000,
        max_retries: int = 3,
        existing_only: bool = False,
    ) -> None:
        if not isinstance(project_id, str) or not project_id.strip():
            raise AuthorityDenied(
                "project_id is required",
                code=Code.INPUT_GAP,
                obj="project_id",
                rule="protected registration is keyed by project",
                alternative="supply the current project_id",
                evidence="project_id_empty",
            )
        if not isinstance(machine_id, str) or not machine_id.strip():
            raise AuthorityDenied(
                "machine_id is required",
                code=Code.INPUT_GAP,
                obj="machine_id",
                rule="protected registration is bound to this machine",
                alternative="resolve the local machine binding",
                evidence="machine_id_empty",
            )
        self.project_id = project_id
        self.machine_id = machine_id
        self.busy_timeout_ms = busy_timeout_ms
        self.max_retries = max_retries

        protected_root = Path(protected_dir).expanduser().resolve()
        self.protected_root = protected_root
        if project_dir is not None:
            project_root = Path(project_dir).expanduser().resolve()
            if _is_within(protected_root, project_root):
                raise AuthorityDenied(
                    "protected registration directory is inside the project copy",
                    code=Code.REGISTRATION_UNSAFE,
                    obj=str(protected_root),
                    rule=(
                        "protected registration must stay outside the project copy "
                        "so a copied/rolled back project cannot forge authority"
                    ),
                    alternative=(
                        "place the protected directory outside the project root, "
                        "e.g. under the user's protected local state"
                    ),
                    evidence=f"project_dir={project_root}",
                )

        self.base_dir = protected_root / "authority"
        if not existing_only:
            self.base_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                os.chmod(self.base_dir, 0o700)
            except OSError:
                pass
        stem = safe_name(project_id)
        self.db_path = self.base_dir / f"{stem}.registry.sqlite3"
        self.key_path = self.base_dir / f"{stem}.secret.key"
        self.marker_path = self.base_dir / f"{stem}.registration.json"
        self.lock_path = self.base_dir / f"{stem}.writer.lock"
        if existing_only:
            for file in (self.db_path, self.key_path, self.marker_path):
                if (file.resolve() != file or not file.is_file()
                        or file.stat().st_nlink != 1 or not file.stat().st_size):
                    raise OSError("missing or unsafe original registration")
            self._secret = bytes.fromhex(self.key_path.read_text().strip())
            if len(self._secret) != 32:
                raise ValueError("invalid registry key")
            return
        self._secret = self._load_or_create_secret()
        self._initialize()

    # ------------------------------------------------------------------
    # Paths and secret
    # ------------------------------------------------------------------

    def _load_or_create_secret(self) -> bytes:
        for _ in range(5):
            try:
                fd = os.open(self.key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                try:
                    text = self.key_path.read_text(encoding="utf-8").strip()
                except FileNotFoundError:
                    continue
                if not text:
                    time.sleep(0.01)
                    continue
                try:
                    return bytes.fromhex(text)
                except ValueError:
                    return text.encode("utf-8")
            try:
                token = os.urandom(32).hex()
                os.write(fd, token.encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)
            try:
                os.chmod(self.key_path, 0o600)
            except OSError:
                pass
            return bytes.fromhex(token)
        raise AuthorityDenied(
            "could not establish local registry secret",
            code=Code.INPUT_GAP,
            obj=str(self.key_path),
            rule="the protected registration needs a local secret",
            alternative="check protected directory permissions and retry",
            evidence="secret_not_established",
        )

    def sign(self, payload: bytes) -> str:
        return hmac.new(self._secret, payload, sha256).hexdigest()

    def verify_signature(self, payload: bytes, signature: str) -> bool:
        if not isinstance(signature, str) or not signature:
            return False
        expected = self.sign(payload)
        return hmac.compare_digest(expected, signature)

    # ------------------------------------------------------------------
    # Connections and transactions
    # ------------------------------------------------------------------

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=self.busy_timeout_ms / 1000.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {int(self.busy_timeout_ms)}")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA synchronous = FULL")
        return conn

    @contextmanager
    def transaction(
        self, *, immediate: bool = True, max_retries: int | None = None
    ) -> Iterator[sqlite3.Connection]:
        retries = self.max_retries if max_retries is None else max_retries
        attempt = 0
        while True:
            conn = self.connect()
            started = False
            try:
                conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
                started = True
                yield conn
                conn.execute("COMMIT")
                return
            except sqlite3.OperationalError as exc:
                if started:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                conn.close()
                text = str(exc).lower()
                contended = "locked" in text or "busy" in text
                if contended and attempt < retries:
                    attempt += 1
                    time.sleep(0.01 * attempt)
                    continue
                if contended:
                    raise AuthorityBusy(
                        "registry write contention exceeded bounded retries",
                        obj=str(self.db_path),
                        rule="single-machine write contention retries are bounded",
                        alternative="retry after the concurrent writer finishes",
                        evidence=f"attempts={attempt + 1}",
                    ) from exc
                raise
            except BaseException:
                if started:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                conn.close()
                raise
            else:  # pragma: no cover - return above
                conn.close()

    def _initialize(self) -> None:
        conn = self.connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(_SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT value FROM meta WHERE key = 'schema'").fetchone()
            if row is None:
                now = iso(utcnow())
                defaults = {
                    "schema": SCHEMA_VERSION,
                    "project_id": self.project_id,
                    "machine_id": self.machine_id,
                    "state": "uninitialized",
                    "home_generation": "0",
                    "fence": "0",
                    "last_clock_at": "",
                    "created_at": now,
                }
                for key, value in defaults.items():
                    conn.execute(
                        "INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)",
                        (key, value),
                    )
                self._write_marker(conn, utcnow())
            conn.execute("COMMIT")
            meta = self.meta(conn)
            if meta.get("project_id") != self.project_id:
                raise AuthorityDenied(
                    "protected registration belongs to another project",
                    code=Code.PROJECT_MISMATCH,
                    obj=f"project={self.project_id}",
                    rule="protected registration is keyed by project_id",
                    alternative="use the registry path of the current project",
                    evidence=f"registered={meta.get('project_id')}",
                )
            if meta.get("machine_id") != self.machine_id:
                raise AuthorityDenied(
                    "protected registration belongs to another machine",
                    code=Code.MACHINE_MISMATCH,
                    obj=f"machine={self.machine_id}",
                    rule="the home binding is not copied with the project",
                    alternative=(
                        "use the target machine binding and a registered MoveHome "
                        "handoff instead of copying the machine identity"
                    ),
                    evidence=f"registered={meta.get('machine_id')}",
                )
            if meta.get("schema") != SCHEMA_VERSION:
                raise AuthorityDenied(
                    "unsupported protected registration schema",
                    code=Code.CONFLICT,
                    obj=f"schema={meta.get('schema')}",
                    rule=f"supported schema is {SCHEMA_VERSION}",
                    alternative="upgrade the tool or use a fresh protected directory",
                    evidence=f"supported={SCHEMA_VERSION}",
                )
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Meta, events, marker
    # ------------------------------------------------------------------

    def meta(self, conn: sqlite3.Connection) -> dict[str, str]:
        rows = conn.execute("SELECT key, value FROM meta").fetchall()
        return {row["key"]: row["value"] for row in rows}

    def set_meta(self, conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )

    def meta_int(self, conn: sqlite3.Connection, key: str) -> int:
        return int(self.meta(conn).get(key, "0"))

    def append_event(
        self,
        conn: sqlite3.Connection,
        kind: str,
        at: datetime,
        *,
        actor: str = "",
        session_id: str = "",
        payload: dict[str, Any] | None = None,
    ) -> int:
        cursor = conn.execute(
            "INSERT INTO events(kind, at, actor, session_id, payload) VALUES (?, ?, ?, ?, ?)",
            (kind, iso(at), actor, session_id, canonical_json(payload or {})),
        )
        return int(cursor.lastrowid)

    def _marker_body(self, conn: sqlite3.Connection) -> dict[str, Any]:
        meta = self.meta(conn)
        active = [
            row["lease_id"]
            for row in conn.execute(
                "SELECT lease_id FROM leases WHERE status = 'active' ORDER BY lease_id"
            ).fetchall()
        ]
        seq_row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS s FROM events").fetchone()
        rev_row = conn.execute("SELECT COUNT(*) AS c FROM revocations").fetchone()
        act_row = conn.execute("SELECT challenge_digest FROM activations LIMIT 1").fetchone()
        return {
            "schema": 1,
            "project_id": meta.get("project_id", ""),
            "machine_id": meta.get("machine_id", ""),
            "state": meta.get("state", "uninitialized"),
            "home_generation": int(meta.get("home_generation", "0")),
            "fence": int(meta.get("fence", "0")),
            "active_lease_ids": active,
            "last_event_seq": int(seq_row["s"]),
            "revocation_count": int(rev_row["c"]),
            "activation_challenge": act_row["challenge_digest"] if act_row else None,
        }

    @staticmethod
    def marker_digest(body: dict[str, Any]) -> str:
        core = {key: body.get(key) for key in _MARKER_CORE_KEYS}
        return sha256_hex(canonical_json(core))

    def _write_marker(self, conn: sqlite3.Connection, at: datetime) -> None:
        body = self._marker_body(conn)
        stamped = dict(body)
        stamped["updated_at"] = iso(at)
        payload = canonical_json(stamped)
        doc = {"body": stamped, "mac": self.sign(payload.encode("utf-8"))}
        atomic_write_text(self.marker_path, json.dumps(doc, sort_keys=True, separators=(",", ":")))

    def refresh_marker(self, conn: sqlite3.Connection, at: datetime) -> None:
        self._write_marker(conn, at)

    def _read_marker(self) -> dict[str, Any]:
        try:
            raw = self.marker_path.read_text(encoding="utf-8")
            doc = json.loads(raw)
            body = doc["body"]
            mac = str(doc["mac"])
        except FileNotFoundError as exc:
            raise AuthorityUncertain(
                "registration_stale",
                "protected registration marker is missing",
                obj=str(self.marker_path),
                rule="authority cannot be issued without a fresh marker",
                alternative="restore the protected marker from a verified backup",
                evidence=f"marker={self.marker_path}",
            ) from exc
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise AuthorityUncertain(
                "registration_stale",
                "protected registration marker is unreadable",
                obj=str(self.marker_path),
                rule="authority cannot be issued without a verified marker",
                alternative="restore the protected marker or stop writing",
                evidence=f"error={exc}",
            ) from exc
        payload = canonical_json(body)
        if not self.verify_signature(payload.encode("utf-8"), mac):
            raise AuthorityUncertain(
                "registration_stale",
                "protected registration marker failed signature verification",
                obj=str(self.marker_path),
                rule="marker must be signed by the local protected key",
                alternative="stop writing and investigate registration tampering",
                evidence="marker_mac_mismatch",
            )
        return body

    def require_fresh(self, conn: sqlite3.Connection) -> dict[str, Any]:
        marker_body = self._read_marker()
        current = self._marker_body(conn)
        differing = [key for key in _MARKER_CORE_KEYS if marker_body.get(key) != current.get(key)]
        if differing:
            raise AuthorityUncertain(
                "registration_stale",
                "protected marker does not match the registry state",
                obj=str(self.marker_path),
                rule=(
                    "fresh protected registration outside the project copy is "
                    "required before issuing or renewing authority"
                ),
                alternative=(
                    "verify the latest protected registration, consumed "
                    "challenges and revocations; stop writing if freshness "
                    "cannot be proven"
                ),
                evidence=f"differing_keys={','.join(differing)}",
                details={"differing_keys": differing},
            )
        return marker_body

    def marker_file_digest(self) -> str:
        body = self._read_marker()
        return self.marker_digest(body)

    def marker_digest_for_conn(self, conn: sqlite3.Connection) -> str:
        return self.marker_digest(self._marker_body(conn))

    def verify_freshness(self, observed_digest: str | None = None) -> tuple[dict[str, Any], str]:
        with self.transaction(immediate=False) as conn:
            body = self.require_fresh(conn)
            digest = self.marker_digest(body)
        if observed_digest is not None and observed_digest != digest:
            raise AuthorityUncertain(
                "registration_stale",
                "observed registration head is older than the protected registration",
                obj=str(self.marker_path),
                rule=(
                    "re-issuing authority requires the latest local protected "
                    "registration, consumed challenges and revocations"
                ),
                alternative="re-read the protected registration before issuing",
                evidence="observed_digest_mismatch",
                details={"observed": observed_digest, "current": digest},
            )
        return body, digest

    # ------------------------------------------------------------------
    # Exclusive writer lock
    # ------------------------------------------------------------------

    @contextmanager
    def writer_lock(self) -> Iterator[int]:
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise AuthorityBusy(
                    "exclusive writer lock is already held",
                    obj=str(self.lock_path),
                    rule="single write point requires one exclusive writer process",
                    alternative=(
                        "stop the other writer process or wait for it to exit before restoring"
                    ),
                    evidence=f"lock={self.lock_path}",
                ) from exc
            yield fd
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)

    # ------------------------------------------------------------------
    # Status helpers
    # ------------------------------------------------------------------

    def current_revocation_count(self, conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT COUNT(*) AS c FROM revocations").fetchone()
        return int(row["c"])

    def active_leases(self, conn: sqlite3.Connection) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM leases WHERE status = 'active' ORDER BY lease_id"
        ).fetchall()

"""SQLite schema and small schema-level helpers for the StateStore."""

from __future__ import annotations

from typing import Any, Dict, Iterable, Optional

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS entities (
    project TEXT NOT NULL,
    kind TEXT NOT NULL,
    id TEXT NOT NULL,
    rev INTEGER NOT NULL,
    data TEXT NOT NULL,
    seq INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project, kind, id)
);
CREATE TABLE IF NOT EXISTS entity_history (
    project TEXT NOT NULL,
    kind TEXT NOT NULL,
    id TEXT NOT NULL,
    rev INTEGER NOT NULL,
    data TEXT NOT NULL,
    seq INTEGER NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (project, kind, id, rev)
);
CREATE TABLE IF NOT EXISTS relations (
    project TEXT NOT NULL,
    rel TEXT NOT NULL,
    src_kind TEXT NOT NULL,
    src_id TEXT NOT NULL,
    dst_kind TEXT NOT NULL,
    dst_id TEXT NOT NULL,
    valid_from TEXT NOT NULL DEFAULT '',
    valid_to TEXT NOT NULL DEFAULT '',
    rev INTEGER NOT NULL,
    data TEXT NOT NULL,
    seq INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project, rel, src_kind, src_id, dst_kind, dst_id, valid_from)
);
CREATE TABLE IF NOT EXISTS relation_history (
    project TEXT NOT NULL,
    rel TEXT NOT NULL,
    src_kind TEXT NOT NULL,
    src_id TEXT NOT NULL,
    dst_kind TEXT NOT NULL,
    dst_id TEXT NOT NULL,
    valid_from TEXT NOT NULL DEFAULT '',
    rev INTEGER NOT NULL,
    valid_to TEXT NOT NULL DEFAULT '',
    data TEXT NOT NULL,
    seq INTEGER NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (project, rel, src_kind, src_id, dst_kind, dst_id, valid_from, rev)
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    project TEXT NOT NULL,
    kind TEXT NOT NULL,
    entity_kind TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    before_rev INTEGER NOT NULL,
    after_rev INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    rule_version TEXT NOT NULL,
    evidence TEXT NOT NULL,
    created_at TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS idempotency (
    project TEXT NOT NULL,
    request_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    receipt TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project, request_id)
);
CREATE TABLE IF NOT EXISTS deliveries (
    consumer TEXT NOT NULL,
    event_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    delivered_at TEXT NOT NULL,
    PRIMARY KEY (consumer, event_id)
);
CREATE TABLE IF NOT EXISTS consumers (
    consumer TEXT PRIMARY KEY,
    last_seq INTEGER NOT NULL,
    rebuilt_at TEXT
);
CREATE TABLE IF NOT EXISTS bodies (
    project TEXT NOT NULL,
    body_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    repo TEXT NOT NULL,
    commit_ref TEXT NOT NULL,
    path TEXT NOT NULL,
    digest TEXT NOT NULL,
    length INTEGER NOT NULL,
    parent_version INTEGER,
    base_rev INTEGER,
    state TEXT NOT NULL DEFAULT 'pinned',
    refs TEXT NOT NULL DEFAULT '[]',
    managed_fields TEXT NOT NULL DEFAULT '[]',
    content BLOB NOT NULL,
    approval_ref TEXT,
    merged_from TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project, body_id, version)
);
CREATE TABLE IF NOT EXISTS body_assoc (
    project TEXT NOT NULL,
    body_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    owner_kind TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    field TEXT NOT NULL DEFAULT 'body',
    seq INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project, body_id, version)
);
CREATE TABLE IF NOT EXISTS conflicts (
    project TEXT NOT NULL,
    entity_kind TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    seq INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    resolved INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (project, entity_kind, entity_id, reason)
);
CREATE TABLE IF NOT EXISTS projections (
    project TEXT NOT NULL,
    name TEXT NOT NULL,
    watermark_seq INTEGER NOT NULL,
    content TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project, name)
);
CREATE TABLE IF NOT EXISTS checkpoints (
    project TEXT NOT NULL,
    revision INTEGER NOT NULL,
    snapshot_id TEXT NOT NULL,
    parent_digest TEXT NOT NULL,
    digest TEXT NOT NULL,
    payload TEXT NOT NULL,
    request_id TEXT,
    exported INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project, revision)
);
CREATE TABLE IF NOT EXISTS recovery_source (
    project TEXT NOT NULL,
    generation INTEGER NOT NULL,
    source_generation INTEGER,
    source_revision INTEGER,
    source_snapshot_id TEXT,
    source_digest TEXT,
    baseline_digest TEXT NOT NULL,
    baseline_entities TEXT NOT NULL,
    baseline_relations TEXT NOT NULL,
    recovery_start_seq INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (project, generation)
);
CREATE TABLE IF NOT EXISTS leases (
    project TEXT NOT NULL,
    lease_id TEXT NOT NULL,
    holder TEXT NOT NULL,
    generation INTEGER NOT NULL,
    status TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (project, lease_id)
);
CREATE TABLE IF NOT EXISTS permissions (
    project TEXT NOT NULL,
    principal TEXT NOT NULL,
    session TEXT NOT NULL,
    operation TEXT NOT NULL,
    generation INTEGER NOT NULL,
    granted_at TEXT NOT NULL,
    PRIMARY KEY (project, principal, session, operation, generation)
);
CREATE TABLE IF NOT EXISTS cutover_log (
    project TEXT NOT NULL,
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    step TEXT NOT NULL,
    status TEXT NOT NULL,
    generation INTEGER NOT NULL,
    request_id TEXT,
    recorded_at TEXT NOT NULL,
    detail TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'events are immutable'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'events are immutable'); END;
"""


def default_authorizer(context: Dict[str, Any]) -> bool:
    """Permissive default double; production callers inject a real check."""
    action = context.get("action")
    if action == "commit":
        envelope = context.get("envelope") or {}
        return bool(envelope.get("actor")) and bool(envelope.get("session"))
    return True


def project_row(row: Dict[str, Any], fields: Optional[Iterable[str]]) -> Dict[str, Any]:
    if fields is None:
        return dict(row)
    out: Dict[str, Any] = {}
    for field in fields:
        if field.startswith("data."):
            inner = row.get("data")
            value: Any = None
            if isinstance(inner, dict):
                value = inner.get(field.split(".", 1)[1])
            out[field] = value
        else:
            out[field] = row.get(field)
    return out

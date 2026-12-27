"""Recognize the original TaskFlow commits without rewriting business data."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from ..authority.models import digest_mapping
from ..state_store.util import SCHEMA_VERSION
from .errors import TaskFlowError
from .models import ResumeReceipt, TaskState
from .persistence import _payload_digest, decode_model
from .resume import _digest_resume


def _require(ok: bool, rule: str) -> None:
    if not ok:
        raise TaskFlowError(
            "CONFLICT",
            "首次迁入缺少一致的本机来源或存在执行历史",
            target="task_flow.sqlite",
            rule=rule,
            alternative="保留原库只读，核验原始续办、建卡回执和在途动作，已有写点走交接或隔离",
        )


def source_manifest(db: sqlite3.Connection, project: str, registered_at: str) -> dict[str, Any]:
    """Called under the original StateStore BEGIN IMMEDIATE."""
    meta = dict(db.execute("SELECT key, value FROM meta"))
    _require(
        meta["project_id"] == project
        and meta["generation"] == "1"
        and meta["phase"] == "active"
        and meta["schema_version"] == str(SCHEMA_VERSION),
        "original_business_generation",
    )
    for table in (
        "leases",
        "permissions",
        "cutover_log",
        "recovery_source",
        "conflicts",
        "relations",
        "relation_history",
        "bodies",
        "body_assoc",
    ):
        _require(db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is None, "no_prior_rights")
    events = [dict(row) for row in db.execute("SELECT * FROM events ORDER BY seq LIMIT 4")]
    direct = [e["entity_kind"] for e in events] == ["task_flow_meta", "task_flow_task"]
    _require(
        direct or (
            len(events) == 3
            and {e["entity_kind"] for e in events}
            == {"task_flow_meta", "task_flow_resume", "task_flow_task"}
        ),
        "original_event_set",
    )
    _require(
        datetime.fromisoformat(registered_at) <= datetime.fromisoformat(events[0]["created_at"]),
        "registry_predates_import",
    )
    _require(
        all(
            db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == len(events)
            for table in ("entities", "entity_history")
        ),
        "original_entity_set",
    )
    rows = {}
    changes: dict[str, list[dict[str, Any]]] = {}
    for seq, event in enumerate(events, 1):
        kind, ident, request = event["entity_kind"], event["entity_id"], event["request_id"]
        batch = changes.setdefault(request, [])
        _require(
            event["seq"] == seq
            and event["project"] == project
            and event["kind"] == "entity.create"
            and event["before_rev"] == 0
            and event["after_rev"] == 1
            and event["rule_version"] == "task-flow/1"
            and event["subject"]
            and (not direct or event["subject"] == "task-flow")
            and request.startswith("task-flow-persist-")
            and event["event_id"] == f"{request}:{len(batch)}",
            "original_create",
        )
        payload = json.loads(event["payload"])
        _require(payload["kind"] == kind and payload["id"] == ident, "source_identity")
        for table in ("entities", "entity_history"):
            row = db.execute(
                f"SELECT * FROM {table} WHERE project=? AND kind=? AND id=?", (project, kind, ident)
            ).fetchone()
            _require(
                row is not None
                and row["rev"] == 1
                and row["seq"] == seq
                and (table == "entities" or not row["deleted"])
                and json.loads(row["data"]) == payload["data"],
                "source_replay",
            )
        rows[kind] = (ident, payload["data"])
        batch.append(payload)
    receipts = [dict(row) for row in db.execute("SELECT * FROM idempotency ORDER BY request_id")]
    _require(len(receipts) == len(changes) == len(events) - 1, "original_request_count")
    for row in receipts:
        request = row["request_id"]
        receipt = json.loads(row["receipt"])
        batch_events = [e for e in events if e["request_id"] == request]
        _require(
            row["project"] == receipt["project"] == project
            and request in changes
            and receipt["requestId"] == request
            and receipt["ruleVersion"] == "task-flow/1"
            and receipt["payloadDigest"] == _payload_digest(changes[request])
            and receipt["events"] == [e["event_id"] for e in batch_events]
            and receipt["seq"] == batch_events[-1]["seq"]
            and receipt["result"]["status"] == "COMMITTED",
            "original_commit_receipt",
        )
    _require(
        rows["task_flow_meta"] == ("meta", {"failure_counter": 0, "op_counter": 0, "seq": 0}),
        "no_prior_operations",
    )
    resume_fields = {}
    if not direct:
        key, data = rows["task_flow_resume"]
        resume = decode_model(ResumeReceipt, data)
        _require(
            resume.source_project == project
            and resume.work_id
            and resume.revision
            and key == resume.dedupe_key == f"{project}:{resume.work_id}:{resume.revision}"
            and resume.output_digest == _digest_resume(resume)
            and resume.open
            and resume.action == "resumed_open"
            and not resume.in_flight
            and not resume.blocking_reasons
            and not resume.pending_exception
            and resume.lease is None
            and resume.execution_right is None,
            "verified_open_resume",
        )
        resume_fields = {"resumeKey": key, "resumeDigest": digest_mapping(resume.to_dict())}
    ident, data = rows["task_flow_task"]
    task = decode_model(TaskState, data)
    stage = task.stage_state()
    _require(
        task.project == project
        and ident == f"{project}:{task.task_id}"
        and task.open
        and not task.frozen
        and not task.close
        and not task.in_flight
        and task.current_lease is None
        and not task.submissions
        and not task.rounds
        and not task.pending_exception
        and not task.exception_requests
        and task.rev == 0
        and stage is not None
        and stage.status == "ready"
        and stage.kind in ("implement", "design")
        and stage.executor_role == stage.owner_role == task.owner_role in ("worker", "designer"),
        "pristine_open_task",
    )
    return {
        "project": project,
        "generation": 1,
        "seq": len(events),
        "taskId": task.task_id,
        "taskDigest": digest_mapping(task.to_dict()),
        **resume_fields,
        "importedAt": events[0]["created_at"],
        "sourceDigest": digest_mapping({"meta": meta, "events": events, "receipts": receipts}),
    }

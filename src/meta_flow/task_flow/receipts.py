"""Authoritative read-only export of TaskFlow submit receipts (W-T, CHG-0045).

TaskFlow ``Submit`` atomically persists a frozen ``SubmissionRecord`` in the
task row and an operation ``Receipt`` row (``task_flow_submission_receipt``).
Release precheck (``SPEC-R5-RELEASE`` / ``DESIGN-R5-ENTRY`` §3.3) needs a
read-only, serializable export that binds both facts and the *current* task
stage/round state without copying private in-memory state.

This module only adds a read-only projection on top of the existing public
StateStore/TaskFlow persistence API.  It performs no writes, does not change
submit/withdraw/rework semantics, and never fabricates a receipt: if the
persisted receipt row is missing or inconsistent the record is exported with a
non-``valid`` ``receipt_state`` so downstream precheck fails closed.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .errors import TaskFlowError
from .models import (
    CloseCategory,
    Receipt,
    SubmissionRecord,
    TaskState,
    canonical_json,
    ensure_aware,
)
from .persistence import decode_model

RECEIPT_STATE_VALID = "valid"
RECEIPT_STATE_WITHDRAWN = "withdrawn"
RECEIPT_STATE_REWORKED = "reworked"
RECEIPT_STATE_STALE_ROUND = "stale_round"
RECEIPT_STATE_STALE_STAGE = "stale_stage"
RECEIPT_STATE_STALE_REVISION = "stale_revision"
RECEIPT_STATE_CLOSED_UNACCEPTED = "closed_unaccepted"
RECEIPT_STATE_MISSING_RECEIPT = "missing_receipt"
RECEIPT_STATE_INCONSISTENT = "inconsistent"

RECEIPT_STATES: tuple[str, ...] = (
    RECEIPT_STATE_VALID,
    RECEIPT_STATE_WITHDRAWN,
    RECEIPT_STATE_REWORKED,
    RECEIPT_STATE_STALE_ROUND,
    RECEIPT_STATE_STALE_STAGE,
    RECEIPT_STATE_STALE_REVISION,
    RECEIPT_STATE_CLOSED_UNACCEPTED,
    RECEIPT_STATE_MISSING_RECEIPT,
    RECEIPT_STATE_INCONSISTENT,
)

_TASK_FLOW_RECEIPT_KINDS: tuple[str, ...] = (
    "task_flow_task",
    "task_flow_submission_receipt",
)


def _sha256_digest(value: Any) -> str:
    payload = canonical_json(value).encode("utf-8")
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _iso(value: datetime | None) -> str:
    aware = ensure_aware(value)
    return aware.isoformat() if aware is not None else ""


def submission_artifact_digest(submission: SubmissionRecord) -> str:
    """Digest of the frozen submission artifacts, inputs and evidence refs.

    The digest is derived only from the persisted ``SubmissionRecord`` facts
    (file content digests, evidence digests, declared inputs and scope); it
    never reads the working tree.
    """
    return _sha256_digest(
        {
            "project": submission.project,
            "task_id": submission.task_id,
            "stage": submission.stage,
            "round": submission.round,
            "scope_digest": submission.scope_digest,
            "inputs": list(submission.inputs),
            "evidence": [
                {
                    "evidence_id": item.evidence_id,
                    "digest": item.digest,
                    "size": item.size,
                    "media": item.media,
                    "verified": item.verified,
                }
                for item in submission.evidence
            ],
            "files": [
                {
                    "path": item.path,
                    "change": item.change,
                    "origin_round": item.origin_round,
                    "current_round": item.current_round,
                    "digest": item.digest,
                    "previous_digest": item.previous_digest,
                    "tracked": item.tracked,
                    "scope": list(item.scope),
                    "first_created_scope": list(item.first_created_scope),
                }
                for item in submission.files
            ],
            "unchanged": list(submission.unchanged),
        }
    )


@dataclass(frozen=True)
class TaskSubmitRecord:
    """Read-only authoritative submit receipt export (DESIGN-R5-ENTRY §3.3).

    ``source_digest`` binds every exported field.  ``receipt_state`` is
    recomputed from the persisted task/submission/receipt rows at export time;
    only ``valid`` records may be used as release prerequisite evidence.
    """

    receipt_id: str
    operation_id: str
    project_id: str
    task_id: str
    stage: str
    round: int
    owner: str
    owner_role: str
    session_id: str
    host: str
    lease_fence: int
    revision: int
    revision_before: int
    scope_digest: str
    artifact_digest: str
    evidence_refs: tuple[str, ...]
    evidence_digests: tuple[tuple[str, str], ...]
    file_digests: tuple[tuple[str, str], ...]
    submitted_at: str
    request_id: str | None
    request_digest: str
    task_revision: int
    current_stage: str
    current_round: int
    task_open: bool
    task_result: str
    receipt_state: str
    receipt_state_detail: str
    source_digest: str = ""

    def digest_payload(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "operation_id": self.operation_id,
            "project_id": self.project_id,
            "task_id": self.task_id,
            "stage": self.stage,
            "round": self.round,
            "owner": self.owner,
            "owner_role": self.owner_role,
            "session_id": self.session_id,
            "host": self.host,
            "lease_fence": self.lease_fence,
            "revision": self.revision,
            "revision_before": self.revision_before,
            "scope_digest": self.scope_digest,
            "artifact_digest": self.artifact_digest,
            "evidence_refs": list(self.evidence_refs),
            "evidence_digests": [list(item) for item in self.evidence_digests],
            "file_digests": [list(item) for item in self.file_digests],
            "submitted_at": self.submitted_at,
            "request_id": self.request_id,
            "request_digest": self.request_digest,
            "task_revision": self.task_revision,
            "current_stage": self.current_stage,
            "current_round": self.current_round,
            "task_open": self.task_open,
            "task_result": self.task_result,
            "receipt_state": self.receipt_state,
            "receipt_state_detail": self.receipt_state_detail,
        }

    def compute_source_digest(self) -> str:
        return _sha256_digest(self.digest_payload())

    def source_digest_valid(self) -> bool:
        return bool(self.source_digest) and self.source_digest == self.compute_source_digest()

    def to_dict(self) -> dict[str, Any]:
        data = self.digest_payload()
        data["source_digest"] = self.source_digest
        return data


def task_submit_record_digest(record: TaskSubmitRecord) -> str:
    """Recompute the source digest of an exported record."""
    return record.compute_source_digest()


def _receipt_row_matches(sub: SubmissionRecord, row: Receipt) -> str | None:
    """Return an inconsistency reason if the durable receipt row disagrees
    with the frozen submission it claims to receipt."""
    if row.operation != "Submit":
        return f"receipt operation is {row.operation!r}, expected 'Submit'"
    if row.status != "submitted":
        return f"receipt status is {row.status!r}, expected 'submitted'"
    if row.project != sub.project or row.task_id != sub.task_id:
        return "receipt project/task mismatch"
    receipt_sub = row.submission
    if not isinstance(receipt_sub, SubmissionRecord):
        return "receipt has no embedded submission"
    if receipt_sub.submission_id != sub.submission_id:
        return "receipt submission_id mismatch"
    for field_name in (
        "project",
        "task_id",
        "stage",
        "round",
        "owner",
        "owner_role",
        "session_id",
        "host",
        "lease_fence",
        "scope_digest",
        "revision_before",
        "revision",
        "request_id",
        "request_digest",
    ):
        if getattr(receipt_sub, field_name) != getattr(sub, field_name):
            return f"receipt submission field {field_name} mismatch"
    if row.new_rev != sub.revision:
        return "receipt new_rev mismatch"
    return None


def _evaluate_receipt_state(
    task: TaskState,
    sub: SubmissionRecord,
    receipt_row: Receipt | None,
) -> tuple[str, str]:
    if receipt_row is None:
        return RECEIPT_STATE_MISSING_RECEIPT, "submission receipt row missing"
    mismatch = _receipt_row_matches(sub, receipt_row)
    if mismatch is not None:
        return RECEIPT_STATE_INCONSISTENT, mismatch
    if sub.withdrawn:
        return RECEIPT_STATE_WITHDRAWN, "submission withdrawn"
    if sub.rejected_round:
        return RECEIPT_STATE_REWORKED, "submission rejected for rework"
    if task.current_round != sub.round or task.round != sub.round:
        return (
            RECEIPT_STATE_STALE_ROUND,
            f"task current round {task.current_round} != submission round {sub.round}",
        )
    if task.stages:
        stage = task.stage_state(sub.stage)
        if stage is None:
            return RECEIPT_STATE_STALE_STAGE, f"stage {sub.stage} not found on task"
        if stage.round != sub.round:
            return (
                RECEIPT_STATE_STALE_STAGE,
                f"stage {sub.stage} round {stage.round} != submission round {sub.round}",
            )
    if sub.revision > task.rev:
        return (
            RECEIPT_STATE_STALE_REVISION,
            f"submission revision {sub.revision} ahead of task revision {task.rev}",
        )
    if task.close is not None and task.close.category != CloseCategory.ACCEPTED.value:
        return (
            RECEIPT_STATE_CLOSED_UNACCEPTED,
            f"task closed with category {task.close.category!r}",
        )
    if not task.open and task.close is None:
        return RECEIPT_STATE_CLOSED_UNACCEPTED, "task is not open and has no close record"
    return RECEIPT_STATE_VALID, "current round submitted receipt"


def _build_record(
    task: TaskState,
    sub: SubmissionRecord,
    receipt_row: Receipt | None,
    *,
    state_override: tuple[str, str] | None = None,
) -> TaskSubmitRecord:
    state, detail = (
        state_override
        if state_override is not None
        else _evaluate_receipt_state(task, sub, receipt_row)
    )
    evidence_refs = tuple(item.evidence_id for item in sub.evidence)
    evidence_digests = tuple((item.evidence_id, item.digest) for item in sub.evidence)
    file_digests = tuple((item.path, item.digest) for item in sub.files)
    payload: dict[str, Any] = {
        "receipt_id": sub.submission_id,
        "operation_id": receipt_row.operation_id if receipt_row is not None else "",
        "project_id": sub.project,
        "task_id": sub.task_id,
        "stage": sub.stage,
        "round": sub.round,
        "owner": sub.owner,
        "owner_role": sub.owner_role,
        "session_id": sub.session_id,
        "host": sub.host,
        "lease_fence": sub.lease_fence,
        "revision": sub.revision,
        "revision_before": sub.revision_before,
        "scope_digest": sub.scope_digest,
        "artifact_digest": submission_artifact_digest(sub),
        "evidence_refs": evidence_refs,
        "evidence_digests": evidence_digests,
        "file_digests": file_digests,
        "submitted_at": _iso(sub.submitted_at),
        "request_id": sub.request_id,
        "request_digest": sub.request_digest,
        "task_revision": task.rev,
        "current_stage": task.stage,
        "current_round": task.current_round,
        "task_open": task.open,
        "task_result": task.result,
        "receipt_state": state,
        "receipt_state_detail": detail,
    }
    unsigned = TaskSubmitRecord(
        **payload,
        source_digest="",
    )
    return TaskSubmitRecord(**payload, source_digest=unsigned.compute_source_digest())


def _build_orphan_record(
    project: str,
    row: Receipt,
    task: TaskState | None,
) -> TaskSubmitRecord | None:
    sub = row.submission
    if not isinstance(sub, SubmissionRecord):
        return None
    base_task = task or TaskState(
        project=project,
        task_id=row.task_id,
        stage=sub.stage,
        round=sub.round,
        current_round=sub.round,
        rev=0,
        open=False,
        result="unknown",
    )
    # The task row is missing or lacks this submission: fail closed.
    return _build_record(
        base_task,
        sub,
        row,
        state_override=(
            RECEIPT_STATE_INCONSISTENT,
            "submission receipt row has no matching persisted submission",
        ),
    )


def _records_from_parts(
    project: str,
    tasks: Mapping[str, TaskState],
    receipts: Mapping[str, Receipt],
    *,
    task_id: str | None = None,
) -> tuple[TaskSubmitRecord, ...]:
    records: list[TaskSubmitRecord] = []
    consumed_receipts: set[str] = set()
    for key in sorted(tasks):
        task = tasks[key]
        if task_id is not None and task.task_id != task_id:
            continue
        for sub in task.submissions:
            receipt_row = receipts.get(sub.submission_id)
            if receipt_row is not None:
                consumed_receipts.add(sub.submission_id)
            records.append(_build_record(task, sub, receipt_row))
    for receipt_id in sorted(receipts):
        if receipt_id in consumed_receipts:
            continue
        row = receipts[receipt_id]
        if task_id is not None and row.task_id != task_id:
            continue
        task = tasks.get(row.task_id)
        orphan = _build_orphan_record(project, row, task)
        if orphan is not None:
            records.append(orphan)
    records.sort(
        key=lambda item: (
            item.task_id,
            item.submitted_at,
            item.receipt_id,
        )
    )
    return tuple(records)


def _resolve_state_store(store: Any) -> Any:
    if hasattr(store, "list_entities"):
        return store
    inner = getattr(store, "store", None)
    if inner is not None and hasattr(inner, "list_entities"):
        return inner
    raise TaskFlowError(
        "UNCERTAIN",
        "task submit receipt export requires a readable StateStore",
        target=type(store).__name__,
        rule="submission_receipts_readable",
        alternative="pass the project StateStore or ProductionTaskFlow state_store",
    )


def read_task_submit_records(
    store: Any,
    project: str,
    *,
    task_id: str | None = None,
) -> tuple[TaskSubmitRecord, ...]:
    """Read persisted TaskFlow submit receipts as read-only records.

    Reads only public StateStore rows (`task_flow_task` and
    `task_flow_submission_receipt`); a read/decode failure is fail-closed
    (``TaskFlowError`` UNCERTAIN/CONFLICT), never an empty success.
    """
    resolved = _resolve_state_store(store)
    try:
        rows = resolved.list_entities(project, kinds=_TASK_FLOW_RECEIPT_KINDS)
    except Exception as exc:
        raise TaskFlowError(
            "UNCERTAIN",
            "persistent task state is unreadable; submit receipt export failed",
            target=project,
            rule="submission_receipts_readable",
            alternative="verify the StateStore and retry before releasing",
            details={"store_error": str(exc)},
        ) from exc
    tasks: dict[str, TaskState] = {}
    receipts: dict[str, Receipt] = {}
    try:
        for row in rows:
            kind = str(row["kind"])
            ident = str(row["id"])
            if row.get("project") != project:
                raise ValueError(f"row project {row.get('project')!r} != {project!r}")
            if kind == "task_flow_task":
                task = decode_model(TaskState, row["data"])
                if task.project != project:
                    raise ValueError("persisted task belongs to another project")
                tasks[task.task_id] = task
            elif kind == "task_flow_submission_receipt":
                receipt = decode_model(Receipt, row["data"])
                if receipt.project != project:
                    raise ValueError(
                        f"persisted submission receipt {ident} belongs to another project"
                    )
                receipts[ident] = receipt
    except Exception as exc:
        raise TaskFlowError(
            "CONFLICT",
            "persistent task state is corrupt; submit receipt export stopped",
            target=project,
            rule="submission_receipts_valid",
            alternative="repair the task state store before releasing",
            details={"error": str(exc)},
        ) from exc
    return _records_from_parts(project, tasks, receipts, task_id=task_id)


def records_from_task_flow(
    flow: Any,
    project: str,
    *,
    task_id: str | None = None,
) -> tuple[TaskSubmitRecord, ...]:
    """Export receipts from a ``TaskFlow`` instance.

    When durable state is configured, the persisted StateStore rows are read
    back (never the private in-memory receipt cache alone).  Memory-only flows
    used by unit tests export their registered task/submission state directly.
    """
    store = getattr(flow, "store", None)
    if store is not None:
        state_store = getattr(store, "store", None)
        if state_store is not None:
            return read_task_submit_records(state_store, project, task_id=task_id)
    tasks = {
        key[1]: task
        for key, task in getattr(flow, "_tasks", {}).items()
        if key[0] == project
    }
    receipts = dict(getattr(flow, "_receipts_by_submission", {}))
    return _records_from_parts(project, tasks, receipts, task_id=task_id)


__all__ = [
    "RECEIPT_STATES",
    "RECEIPT_STATE_CLOSED_UNACCEPTED",
    "RECEIPT_STATE_INCONSISTENT",
    "RECEIPT_STATE_MISSING_RECEIPT",
    "RECEIPT_STATE_REWORKED",
    "RECEIPT_STATE_STALE_REVISION",
    "RECEIPT_STATE_STALE_ROUND",
    "RECEIPT_STATE_STALE_STAGE",
    "RECEIPT_STATE_VALID",
    "RECEIPT_STATE_WITHDRAWN",
    "TaskSubmitRecord",
    "read_task_submit_records",
    "records_from_task_flow",
    "submission_artifact_digest",
    "task_submit_record_digest",
]

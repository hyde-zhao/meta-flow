"""TaskFlow service: Preflight / Submit / Resolve / ConfirmClose / ResumeOpen.

Task processing result and task closure are stored separately.  Every state
change is validated before mutation, committed atomically with events and
idempotency receipts, and returns a receipt with next owner/next action.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime
from typing import Any

from .confirm_close import build_exception_request, evaluate_confirmation
from .errors import TaskFlowError
from .models import (
    TERMINAL_STAGE_STATUSES,
    Actor,
    CloseCategory,
    ExceptionRequest,
    ExceptionSpec,
    ExternalEffect,
    HeartbeatRecord,
    Lease,
    NotificationRecord,
    OutcomeRecord,
    Receipt,
    RemedyItem,
    ResponsibilityEdge,
    ResultKind,
    ResumeDependency,
    ResumeReceipt,
    StageState,
    StageStatus,
    SubmissionRecord,
    SupersedeSpec,
    TaskState,
    TransferSpec,
    ensure_aware,
    is_expired,
    jsonable,
    make_alias,
    stable_digest,
    utcnow,
)
from .persistence import StateStoreTaskFlowStore, decode_model
from .ports import DenyAllAuthority, LeaseAuthorityPort
from .preflight import PreflightPolicy, run_preflight
from .receipts import TaskSubmitRecord, records_from_task_flow
from .resolve import (
    abnormal_factors,
    active_lease,
    build_close_record,
    check_close_conflicts,
    check_stage_round,
    conflict,
    escalation_required,
    review_satisfied,
    validate_reviewer_independence,
    validate_supersede,
    validate_transfer,
)
from .resume import replay_resume, resume_open
from .submit import build_submission, ensure_withdrawable
from .terminal import validate_terminal_state as _validate_terminal_state
from .views import TaskViews, deidentify_receipt


class TaskFlow:
    def __init__(
        self,
        authority: LeaseAuthorityPort | None = None,
        *,
        policy: PreflightPolicy | None = None,
        store: StateStoreTaskFlowStore | None = None,
    ) -> None:
        # No implicit production or test authority: without an explicit
        # Authority adapter the fail-closed DenyAllAuthority is used.
        self.authority: LeaseAuthorityPort = (
            authority if authority is not None else DenyAllAuthority()
        )
        self.policy = policy or PreflightPolicy()
        self.store = store
        self._tasks: dict[tuple[str, str], TaskState] = {}
        self._events: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._idempotency: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._receipts_by_submission: dict[str, Receipt] = {}
        self._confirm_receipts: dict[str, Receipt] = {}
        self._resume_ledger: dict[str, ResumeReceipt] = {}
        self._outcomes: list[OutcomeRecord] = []
        self._seq = 0
        self._op_counter = 0
        self._failure_counter = 0
        if self.store is not None:
            self._load_persistent()

    # ------------------------------------------------------------------
    # durable state
    # ------------------------------------------------------------------
    def _authority_task_scope(self, task: TaskState):
        scope = getattr(self.authority, "task_scope", None)
        if callable(scope):
            return scope(task)
        return nullcontext()

    def _load_persistent(self) -> None:
        if self.store is None:
            return
        rows = self.store.load_rows()
        self._tasks = {}
        self._events = {}
        self._idempotency = {}
        self._receipts_by_submission = {}
        self._confirm_receipts = {}
        self._resume_ledger = {}
        self._outcomes = []
        self._seq = 0
        self._op_counter = 0
        self._failure_counter = 0
        for row in rows:
            kind = str(row["kind"])
            ident = str(row["id"])
            data = row["data"]
            try:
                if kind == "task_flow_meta":
                    self._seq = int(data.get("seq", 0))
                    self._op_counter = int(data.get("op_counter", 0))
                    self._failure_counter = int(data.get("failure_counter", 0))
                elif kind == "task_flow_task":
                    task = decode_model(TaskState, data)
                    if task.project != self.store.project:
                        raise ValueError("task project does not match store project")
                    self._tasks[task.key()] = task
                    self._events.setdefault(task.key(), [])
                elif kind == "task_flow_event":
                    event = dict(data)
                    key = (str(event["project"]), str(event["task_id"]))
                    self._events.setdefault(key, []).append(event)
                    self._seq = max(self._seq, int(event.get("seq", 0)))
                elif kind == "task_flow_idempotency":
                    receipt = decode_model(Receipt, data["receipt"])
                    key3 = (
                        str(data["project"]),
                        str(data["operation"]),
                        str(data["request_id"]),
                    )
                    self._idempotency[key3] = {
                        "request_digest": str(data["request_digest"]),
                        "receipt": receipt,
                    }
                elif kind == "task_flow_submission_receipt":
                    self._receipts_by_submission[ident] = decode_model(Receipt, data)
                elif kind == "task_flow_confirm_receipt":
                    self._confirm_receipts[ident] = decode_model(Receipt, data)
                elif kind == "task_flow_resume":
                    self._resume_ledger[ident] = decode_model(ResumeReceipt, data)
                elif kind == "task_flow_outcome":
                    self._outcomes.append(decode_model(OutcomeRecord, data))
            except Exception as exc:
                raise TaskFlowError(
                    "CONFLICT",
                    "persistent task state is corrupt; writes are stopped",
                    target=f"{kind}:{ident}",
                    rule="task_state_valid",
                    alternative="repair the task state store before executing commands",
                    details={"error": str(exc)},
                ) from exc
        for events in self._events.values():
            events.sort(key=lambda item: int(item.get("seq", 0)))

    def _export_rows(self) -> dict[tuple[str, str], dict[str, Any]]:
        rows: dict[tuple[str, str], dict[str, Any]] = {}
        rows[("task_flow_meta", "meta")] = jsonable(
            {
                "seq": self._seq,
                "op_counter": self._op_counter,
                "failure_counter": self._failure_counter,
            }
        )
        for (project, task_id), task in self._tasks.items():
            rows[("task_flow_task", f"{project}:{task_id}")] = jsonable(
                task.to_dict()
            )
        for events in self._events.values():
            for event in events:
                seq = int(event.get("seq", 0))
                rows[("task_flow_event", f"{seq:020d}")] = jsonable(event)
        for (project, operation, request_id), entry in self._idempotency.items():
            receipt = entry["receipt"]
            rows[
                ("task_flow_idempotency", f"{project}:{operation}:{request_id}")
            ] = jsonable(
                {
                    "project": project,
                    "operation": operation,
                    "request_id": request_id,
                    "request_digest": entry["request_digest"],
                    "receipt": receipt.to_dict()
                    if hasattr(receipt, "to_dict")
                    else receipt,
                }
            )
        for submission_id, receipt in self._receipts_by_submission.items():
            rows[("task_flow_submission_receipt", submission_id)] = jsonable(
                receipt.to_dict() if hasattr(receipt, "to_dict") else receipt
            )
        for request_id, receipt in self._confirm_receipts.items():
            rows[("task_flow_confirm_receipt", request_id)] = jsonable(
                receipt.to_dict() if hasattr(receipt, "to_dict") else receipt
            )
        for dedupe_key, receipt in self._resume_ledger.items():
            rows[("task_flow_resume", dedupe_key)] = jsonable(
                receipt.to_dict() if hasattr(receipt, "to_dict") else receipt
            )
        for outcome in self._outcomes:
            rows[("task_flow_outcome", outcome.outcome_id)] = jsonable(
                outcome.to_dict()
            )
        return rows

    def _persist(self, *, actor: str = "task-flow", session: str = "task-flow") -> None:
        if self.store is None:
            return
        try:
            self.store.save(
                self._export_rows(),
                actor=actor or "task-flow",
                session=session or "task-flow",
            )
        except Exception as exc:
            error_code = str(getattr(exc, "code", ""))
            try:
                self._load_persistent()
            except Exception:
                pass
            if error_code in {"STALE", "CONFLICT", "IDEMPOTENCY_CONFLICT"}:
                raise TaskFlowError(
                    "CONFLICT",
                    "persistent task state changed concurrently; reload and retry",
                    target=self.store.project,
                    rule="task_state_current",
                    alternative="re-read the task and retry the operation",
                    details={"store_error": str(exc)},
                ) from exc
            if isinstance(exc, TaskFlowError):
                raise
            raise TaskFlowError(
                "UNCERTAIN",
                "persistent task state write failed; durable state is uncertain",
                target=self.store.project,
                rule="task_state_persisted",
                alternative="verify the state store, re-read the task and retry after isolation",
                remediation="停止写入，核实持久目录与故障点后重试",
                details={"store_error": str(exc)},
            ) from exc

    def _compensate_issued_lease(
        self,
        lease: Lease,
        *,
        task: TaskState | None = None,
        now: datetime,
        cause: Exception,
        reason: str,
    ) -> None:
        """Recall a freshly issued lease after the durable task write failed.

        Only called for a lease issued in the current operation before any
        receipt was returned.  Revocation must be confirmed; otherwise writes
        stop with an actionable UNCERTAIN error instead of leaving a ghost
        active lease that could block closing or re-acquisition.
        """
        details: dict[str, Any] = {
            "lease_id": lease.lease_id,
            "persist_error": str(cause),
        }
        try:
            with (
                self._authority_task_scope(task)
                if task is not None
                else nullcontext()
            ):
                self.authority.revoke(lease, reason=reason, now=now)
        except Exception as exc:
            details["compensation_error"] = str(exc)
            raise TaskFlowError(
                "UNCERTAIN",
                "durable task update failed after issuing a lease and revocation "
                "could not be confirmed; writes are stopped",
                target=lease.lease_id,
                rule="lease_compensation_unconfirmed",
                alternative=(
                    "stop writing; verify the Authority registration and yield or "
                    "reclaim the lease before retrying"
                ),
                remediation="停止写入，核实执行权登记并收回遗留租约后重试",
                details=details,
            ) from exc
        check = None
        try:
            check = self.authority.validate_current(
                lease,
                task_key=(lease.project, lease.task_id),
                stage=lease.stage,
                round=lease.round,
                now=now,
            )
        except Exception as exc:
            details["compensation_error"] = str(exc)
        if check is None or check.valid or check.status != "revoked":
            if check is not None:
                details["check_status"] = check.status
            raise TaskFlowError(
                "UNCERTAIN",
                "durable task update failed after issuing a lease and revocation "
                "could not be verified; writes are stopped",
                target=lease.lease_id,
                rule="lease_compensation_unconfirmed",
                alternative=(
                    "stop writing; verify the Authority registration and yield or "
                    "reclaim the lease before retrying"
                ),
                remediation="停止写入，核实执行权登记并收回遗留租约后重试",
                details=details,
            ) from cause

    # ------------------------------------------------------------------
    # registration / read helpers
    # ------------------------------------------------------------------
    def register(self, task: TaskState, *, overwrite: bool = False) -> TaskState:
        stored = copy.deepcopy(task)
        stored.__post_init__()
        key = stored.key()
        if self.store is not None and stored.project != self.store.project:
            raise TaskFlowError(
                "DENIED",
                "task belongs to another project than the durable task store",
                target=f"{stored.project}->{self.store.project}",
                rule="project_isolation",
                alternative="register the task in its own project's task-flow runtime",
            )
        if key in self._tasks and not overwrite:
            raise TaskFlowError(
                "CONFLICT",
                f"task {key[0]}:{key[1]} already registered",
                target=f"{key[0]}:{key[1]}",
                rule="task_registration_unique",
                alternative="use a new task id or overwrite explicitly",
            )
        self._tasks[key] = stored
        self._events.setdefault(key, [])
        self._persist(actor="task-flow", session="task-flow")
        return copy.deepcopy(stored)

    def task(self, project: str, task_id: str) -> TaskState:
        return copy.deepcopy(self._get_task((project, task_id)))

    def tasks(self) -> list[TaskState]:
        return [copy.deepcopy(t) for t in self._tasks.values()]

    def task_submit_records(
        self,
        project: str,
        task_id: str | None = None,
    ) -> tuple[TaskSubmitRecord, ...]:
        """Authoritative read-only export of persisted submit receipts.

        Reads the durable StateStore rows when durable state is configured;
        never fabricates a receipt from private in-memory convenience caches.
        """
        return records_from_task_flow(self, project, task_id=task_id)

    def events(self, project: str, task_id: str) -> list[dict[str, Any]]:
        return copy.deepcopy(self._events.get((project, task_id), []))

    def all_events(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for evs in self._events.values():
            out.extend(copy.deepcopy(evs))
        out.sort(key=lambda e: e.get("seq", 0))
        return out

    def list_outcomes(self, project: str | None = None) -> list[OutcomeRecord]:
        if project is None:
            return copy.deepcopy(self._outcomes)
        return copy.deepcopy([o for o in self._outcomes if o.project == project])

    def views(
        self,
        *,
        outcomes: Sequence[OutcomeRecord] | None = None,
        notifications: Sequence[NotificationRecord] = (),
        open_set_version: int = 0,
    ) -> TaskViews:
        return TaskViews(
            self.tasks(),
            outcomes=list(outcomes) if outcomes is not None else self.list_outcomes(),
            notifications=list(notifications),
            open_set_version=open_set_version,
        )

    def _get_task(self, key: tuple[str, str]) -> TaskState:
        task = self._tasks.get(key)
        if task is None:
            raise TaskFlowError(
                "NOT_FOUND",
                f"task {key[0]}:{key[1]} not found",
                target=f"{key[0]}:{key[1]}",
                rule="task_exists",
                alternative="register the task before operating on it",
            )
        return task

    def _resolve_task_arg(
        self,
        task: TaskState | tuple[str, str] | str,
        task_id: str | None = None,
    ) -> TaskState:
        if isinstance(task, TaskState):
            stored = self._tasks.get(task.key())
            return copy.deepcopy(stored if stored is not None else task)
        key: tuple[str, str]
        if isinstance(task, (tuple, list)) and len(task) == 2:
            key = (str(task[0]), str(task[1]))
        elif isinstance(task, str):
            if task_id is not None:
                key = (task, task_id)
            elif ":" in task:
                parts = task.split(":", 1)
                key = (parts[0], parts[1])
            else:
                raise TaskFlowError(
                    "INPUT_GAP",
                    "task key must be (project, task_id) or 'project:task_id'",
                    target=task,
                    rule="task_key_shape",
                    alternative="pass (project, task_id)",
                )
        else:
            raise TaskFlowError(
                "INPUT_GAP",
                "unsupported task argument",
                target=str(task),
                rule="task_key_shape",
            )
        return copy.deepcopy(self._get_task(key))

    @staticmethod
    def _check_actor(actor: Actor | None, project: str, *, required: bool = False) -> None:
        if actor is None:
            if required:
                raise TaskFlowError(
                    "DENIED",
                    "an actor is required for this operation",
                    target=project,
                    rule="actor_required",
                    alternative="supply a project-bound authorized actor",
                )
            return
        if not actor.authorized:
            raise TaskFlowError(
                "DENIED",
                "actor is not authorized",
                target=actor.subject,
                rule="actor_authorized",
                alternative="use an authorized session bound to the project",
            )
        if actor.project != project:
            raise TaskFlowError(
                "DENIED",
                "cross-project operation denied",
                target=f"{actor.project}->{project}",
                rule="project_isolation",
                alternative=f"use an actor bound to project {project}",
            )

    def _op_id(self, operation: str, key: tuple[str, str]) -> str:
        self._op_counter += 1
        return f"{operation}:{key[0]}:{key[1]}:{self._op_counter}"

    def _commit(
        self,
        new_tasks: Mapping[tuple[str, str], TaskState],
        event_specs: Sequence[tuple[tuple[str, str], dict[str, Any]]],
    ) -> tuple[int, ...]:
        seqs: list[int] = []
        for key, spec in event_specs:
            self._seq += 1
            event = {
                "seq": self._seq,
                "project": key[0],
                "task_id": key[1],
                "kind": spec.get("kind", "event"),
                "at": spec.get("at"),
                "actor": spec.get("actor"),
                "request_id": spec.get("request_id"),
                "revision_before": spec.get("revision_before"),
                "revision_after": spec.get("revision_after"),
                "detail": spec.get("detail") or {},
                "evidence_refs": list(spec.get("evidence_refs") or ()),
            }
            self._events.setdefault(key, []).append(event)
            seqs.append(self._seq)
        for key, task in new_tasks.items():
            self._tasks[key] = task
        return tuple(seqs)

    def _store_idempotency(
        self,
        project: str,
        operation: str,
        request_id: str | None,
        request_digest: str,
        receipt: Receipt,
    ) -> None:
        if request_id is None:
            return
        self._idempotency[(project, operation, request_id)] = {
            "request_digest": request_digest,
            "receipt": copy.deepcopy(receipt),
        }

    def _idempotency_check(
        self,
        project: str,
        operation: str,
        request_id: str | None,
        request_digest: str,
    ) -> Receipt | None:
        if request_id is None:
            return None
        entry = self._idempotency.get((project, operation, request_id))
        if entry is None:
            return None
        if entry["request_digest"] != request_digest:
            raise TaskFlowError(
                "CONFLICT",
                "same idempotency key with different parameters",
                target=request_id,
                rule="idempotency_key_params",
                alternative="use a new request id for a different payload",
                details={"operation": operation},
            )
        receipt = copy.deepcopy(entry["receipt"])
        receipt.replayed = True
        return receipt

    def QueryResult(
        self,
        project: str,
        operation: str,
        request_id: str,
        *,
        actor: Actor,
        audience: str = "user",
    ) -> dict[str, Any]:
        """Query an idempotent result; users receive a de-identified result.

        Close reason, original task id, successor chain and confirmation proof
        are returned only for authorized internal audit.
        """
        self._check_actor(actor, project, required=True)
        entry = self._idempotency.get((project, operation, request_id))
        if entry is None:
            raise TaskFlowError(
                "NOT_FOUND",
                f"no result for {operation}/{request_id}",
                target=request_id,
                rule="idempotency_entry_exists",
                alternative="query with the original request id",
            )
        return deidentify_receipt(
            entry["receipt"], audience=audience, actor=actor
        )

    # ------------------------------------------------------------------
    # Preflight
    # ------------------------------------------------------------------
    def Preflight(
        self,
        task: TaskState | tuple[str, str] | str,
        stage: str,
        required_reads: Sequence[Any] = (),
        proposed_writes: Sequence[Any] = (),
        *,
        task_id: str | None = None,
        actor: Actor | None = None,
        now: datetime | None = None,
        round_registrations: Sequence[str] = (),
        policy: PreflightPolicy | None = None,
    ):
        snapshot = self._resolve_task_arg(task, task_id)
        return run_preflight(
            snapshot,
            stage,
            required_reads,
            proposed_writes,
            actor=actor,
            authority=self.authority,
            policy=policy or self.policy,
            now=now,
            round_registrations=round_registrations,
        )

    # ------------------------------------------------------------------
    # Submit
    # ------------------------------------------------------------------
    def _direct_submit_digest(
        self,
        lease: Lease,
        revision: int,
        inputs: Sequence[Any],
        evidence: Sequence[Any],
        files: Sequence[Any],
        round_registrations: Sequence[str],
    ) -> str:
        def _ser(obj: Any) -> Any:
            if hasattr(obj, "to_dict"):
                return obj.to_dict()
            if isinstance(obj, (list, tuple)):
                return [_ser(x) for x in obj]
            return str(obj)

        return stable_digest(
            {
                "lease_id": lease.lease_id,
                "fence": lease.fence,
                "owner": lease.owner,
                "project": lease.project,
                "task_id": lease.task_id,
                "stage": lease.stage,
                "round": lease.round,
                "revision": revision,
                "inputs": _ser(inputs),
                "evidence": _ser(evidence),
                "files": _ser(files),
                "round_registrations": sorted(str(x) for x in round_registrations),
            }
        )

    def Submit(
        self,
        lease: Lease,
        revision: int,
        inputs: Sequence[Any],
        evidence: Sequence[Any],
        *,
        files: Sequence[Any] = (),
        round_registrations: Sequence[str] = (),
        request_id: str | None = None,
        actor: Actor | None = None,
        now: datetime | None = None,
        heartbeat: HeartbeatRecord | None = None,
    ) -> Receipt:
        now = ensure_aware(now) or utcnow()
        if lease is None:
            raise TaskFlowError(
                "INPUT_GAP",
                "Submit requires a current lease",
                target="lease",
                rule="lease_required",
                alternative="acquire a lease from Authority in a new session",
            )
        key = lease.key()
        task = self._get_task(key)
        if actor is not None:
            self._check_actor(actor, task.project)
            if lease.owner_role and actor.role != lease.owner_role:
                raise TaskFlowError(
                    "DENIED",
                    f"role {actor.role!r} does not match lease owner role {lease.owner_role!r}",
                    target=lease.lease_id,
                    rule="lease_role_binding",
                    alternative="submit under the role that holds the lease",
                )
            if actor.subject != lease.owner:
                raise TaskFlowError(
                    "DENIED",
                    "only the lease owner may submit",
                    target=lease.lease_id,
                    rule="lease_owner_binding",
                    alternative="the current lease holder must submit",
                    details={"lease_owner": lease.owner, "actor": actor.subject},
                )
            if lease.session_id and (
                not actor.session_id or actor.session_id != lease.session_id
            ):
                raise TaskFlowError(
                    "DENIED",
                    "old or foreign session cannot submit under this lease",
                    target=lease.lease_id,
                    rule="session_binding",
                    alternative="submit from the bound session or acquire a new lease",
                    details={
                        "lease_session": lease.session_id,
                        "actor_session": actor.session_id,
                    },
                )
        request_digest = self._direct_submit_digest(
            lease, revision, inputs, evidence, files, round_registrations
        )
        replay = self._idempotency_check(task.project, "Submit", request_id, request_digest)
        if replay is not None:
            return replay

        # Duplicate submission on the same lease/round returns the original
        # receipt when the payload matches; a different payload is refused.
        for sub in task.submissions:
            if (
                sub.round == task.current_round
                and sub.stage == lease.stage
                and sub.lease_fence == lease.fence
                and sub.owner == lease.owner
                and not sub.withdrawn
            ):
                existing = self._receipts_by_submission.get(sub.submission_id)
                if sub.request_digest == request_digest and existing is not None:
                    duplicate = copy.deepcopy(existing)
                    duplicate.replayed = True
                    return duplicate
                raise TaskFlowError(
                    "CONFLICT",
                    "a different payload was already submitted under this lease",
                    target=sub.submission_id,
                    rule="submit_idempotency_params",
                    alternative="a lease yields one frozen submission; rework opens a new round",
                )

        if task.close is not None or not task.open:
            raise TaskFlowError(
                "TASK_CLOSED",
                "closed task rejects new business commands",
                target=task.task_id,
                rule="closed_rejects_commands",
                alternative="closed tasks are visible only in authorized internal audit or outcome evidence",
            )
        if task.frozen or task.result == "awaiting_user" or (
            task.pending_exception is not None and task.pending_exception.status == "pending"
        ):
            raise TaskFlowError(
                "DENIED",
                "new execution is frozen while an abnormal close awaits user confirmation",
                target=task.task_id,
                rule="exception_confirmation_freeze",
                alternative="wait for per-item user confirmation or issue a new disposition request",
            )
        if task.result == "escalated":
            raise TaskFlowError(
                "DENIED",
                "third rework escalated to Manager; automatic loop stopped",
                target=task.task_id,
                rule="third_rework_escalation",
                alternative="Manager decides the next disposition",
            )
        if revision != task.rev:
            raise TaskFlowError(
                "STALE",
                "task revision changed; re-read before submitting",
                target=task.task_id,
                rule="expected_revision",
                alternative=f"re-read task and retry with revision {task.rev}",
                details={"expected": revision, "current": task.rev},
            )
        if lease.revoked:
            raise TaskFlowError(
                "DENIED",
                "lease was revoked",
                target=lease.lease_id,
                rule="lease_not_current",
                alternative="acquire a new lease in a new session",
            )
        if lease.expires_at is not None and is_expired(lease.expires_at, now):
            raise TaskFlowError(
                "EXPIRED",
                "lease expired at write point clock; old write refused",
                target=lease.lease_id,
                rule="lease_not_expired",
                alternative="isolate the old execution, verify side effects, then acquire a new lease",
                details={"expires_at": lease.expires_at.isoformat(), "now": now.isoformat()},
            )
        if lease.stage != task.stage:
            raise TaskFlowError(
                "CONFLICT",
                f"lease stage {lease.stage} != current task stage {task.stage}",
                target=lease.lease_id,
                rule="stage_mismatch",
                alternative="acquire a lease for the current stage",
            )
        if lease.round != task.current_round:
            raise TaskFlowError(
                "CONFLICT",
                f"lease round {lease.round} != current round {task.current_round}",
                target=lease.lease_id,
                rule="round_mismatch",
                alternative="acquire a lease for the current round",
            )
        check = self.authority.validate_current(
            lease,
            task_key=key,
            stage=task.stage,
            round=task.current_round,
            now=now,
        )
        if not check.valid:
            if check.status == "expired":
                raise TaskFlowError(
                    "EXPIRED",
                    "lease expired at write point clock",
                    target=lease.lease_id,
                    rule="lease_not_expired",
                    alternative="acquire a new lease after isolating the old execution",
                )
            if check.status in ("wrong_stage", "wrong_round"):
                raise TaskFlowError(
                    "CONFLICT",
                    f"lease does not match stage/round ({check.status})",
                    target=lease.lease_id,
                    rule="lease_stage_round",
                    alternative="acquire a lease for the current stage/round",
                )
            if check.status == "no_binding":
                raise TaskFlowError(
                    "DENIED",
                    "no trusted session binding matches the lease identity; write refused",
                    target=lease.lease_id,
                    rule="trusted_binding_required",
                    alternative=(
                        "submit from the session bound by the lease or acquire a new "
                        "lease in a bound session"
                    ),
                )
            if check.status == "unavailable":
                raise TaskFlowError(
                    "UNCERTAIN",
                    "authority unavailable; write stopped",
                    target=lease.lease_id,
                    rule="authority_required",
                    alternative="stop writing and verify the unique execution right",
                )
            raise TaskFlowError(
                "DENIED",
                f"lease is not current ({check.status}): old lease/session cannot submit",
                target=lease.lease_id,
                rule="lease_not_current",
                alternative="acquire a new lease in a new session; old leases never regain execution right",
                details={"status": check.status},
            )
        if heartbeat is not None:
            if not self.authority.is_heartbeat_current(heartbeat, task_key=key, now=now):
                raise TaskFlowError(
                    "DENIED",
                    "old or foreign heartbeat does not authorize submission",
                    target=heartbeat.session_id or str(heartbeat.fence),
                    rule="heartbeat_not_current",
                    alternative="renew the current lease in the bound session; old heartbeats never renew or authorize",
                )
        if task.stages:
            stage_state = task.stage_state(task.stage)
            if stage_state is None:
                raise TaskFlowError(
                    "CONFLICT",
                    f"unknown current stage {task.stage}",
                    target=task.stage,
                    rule="stage_exists",
                )
            if stage_state.status in TERMINAL_STAGE_STATUSES:
                raise TaskFlowError(
                    "CONFLICT",
                    f"stage {task.stage} is already terminal ({stage_state.status})",
                    target=task.stage,
                    rule="stage_not_actionable",
                    alternative="do not reuse a terminal stage",
                )

        submission_id = (
            f"sub:{task.project}:{task.task_id}:{lease.stage}:r{task.current_round}:f{lease.fence}"
        )
        handoff = None
        for event in self._events.get(key, ()):
            if event.get("kind") != "task_configure" or not event["detail"].get("handoff"):
                continue
            from .maintenance import handoff_record

            h = event["detail"]["handoff"]
            if h["round"] != task.current_round:
                continue
            handoff = handoff_record(self, task, h["path"], h["source"], h["digest"])
            if handoff != h or sum(f.path == h["path"] for f in files) != 1:
                raise TaskFlowError("CONFLICT", "交接记录已变化或缺少交接文件", rule="handoff")
        build = build_submission(
            task,
            handoff=handoff,
            lease_owner=lease.owner,
            lease_owner_role=lease.owner_role,
            lease_session_id=lease.session_id,
            lease_host=lease.host,
            lease_fence=lease.fence,
            stage_id=lease.stage,
            round_no=task.current_round,
            revision_before=task.rev,
            inputs=inputs,
            evidence=evidence,
            proposed_writes=files,
            round_registrations=round_registrations,
            request_id=request_id,
            submission_id=submission_id,
            submitted_at=now,
            policy_max_brief_bytes=self.policy.max_brief_bytes,
        )
        new_submission = copy.deepcopy(build.submission)
        new_submission.request_digest = request_digest

        new_task = copy.deepcopy(task)
        new_task.submissions.append(new_submission)
        # Upgrade legacy Designer cards in the normal submit transaction.
        # Recovery itself must leave the original 1/3 snapshot intact.
        if new_submission.owner_role == "designer":
            new_task.review_required = True
            new_task.review_mode = "independent"
            if not any(s.kind == "review" for s in new_task.stages):
                number = 2
                while new_task.stage_state(f"S{number}") is not None:
                    number += 1
                new_task.stages.append(StageState(
                    stage_id=f"S{number}", kind="review", status=StageStatus.PLANNED.value,
                    round=task.current_round, review_scope=task.allowed_paths or task.scope_paths,
                ))
        new_task.result = ResultKind.SUBMITTED.value
        new_task.rev = task.rev + 1
        advanced_stage = None
        if new_task.stages:
            current_stage = new_task.stage_state(new_task.stage)
            assert current_stage is not None
            current_stage.status = StageStatus.SUBMITTED.value
            current_stage.round = task.current_round
            review_stages = [s for s in new_task.stages if s.kind == "review"]
            review_stage: StageState | None = None
            if review_stages:
                idx = next(
                    (
                        i
                        for i, s in enumerate(new_task.stages)
                        if s.stage_id == new_task.stage
                    ),
                    -1,
                )
                after = (
                    [s for s in new_task.stages[idx + 1 :] if s.kind == "review"]
                    if idx >= 0
                    else []
                )
                review_stage = after[0] if after else review_stages[0]
                review_stage.round = task.current_round
                if review_stage.status in (
                    StageStatus.PLANNED.value,
                    StageStatus.READY.value,
                ):
                    review_stage.status = StageStatus.READY.value
            if review_stage is not None:
                new_task.stage = review_stage.stage_id
                new_task.stage_id = review_stage.stage_id
                advanced_stage = review_stage.stage_id
                if new_task.review_mode == "manager":
                    owner = "manager"
                    owner_role = "manager"
                    next_action = "manager-review-and-accept"
                else:
                    owner = "reviewer"
                    owner_role = "reviewer"
                    next_action = "independent-review"
            else:
                owner = "manager"
                owner_role = "manager"
                next_action = "manager-accept"
        else:
            if new_task.review_required and new_task.review_mode != "manager":
                owner = "reviewer"
                owner_role = "reviewer"
                next_action = "independent-review"
            else:
                owner = "manager"
                owner_role = "manager"
                next_action = "manager-accept"
        new_task.owner = owner
        new_task.owner_role = owner_role
        new_task.next_action = next_action
        new_task.evidence_refs = tuple(
            dict.fromkeys(
                list(task.evidence_refs)
                + [e.evidence_id for e in new_submission.evidence]
            )
        )
        new_task.current_lease = None
        new_task.rounds.append(
            {
                "round": task.current_round,
                "stage": lease.stage,
                "submission_id": submission_id,
                "submitted_at": now,
            }
        )

        self.authority.revoke(lease, reason="submitted", now=now)
        ev_actor = actor.subject if actor is not None else lease.owner
        event_specs: list[tuple[tuple[str, str], dict[str, Any]]] = [
            (
                key,
                {
                    "kind": "submission_recorded",
                    "at": now,
                    "actor": ev_actor,
                    "request_id": request_id,
                    "revision_before": task.rev,
                    "revision_after": new_task.rev,
                    "detail": {
                        "submission_id": submission_id,
                        "stage": lease.stage,
                        "round": task.current_round,
                        "scope_digest": build.scope_digest,
                        "files": [f.path for f in new_submission.files],
                        "unchanged": list(new_submission.unchanged),
                        "next_owner": owner,
                        "next_action": next_action,
                    },
                    "evidence_refs": [e.evidence_id for e in new_submission.evidence],
                },
            ),
            (
                key,
                {
                    "kind": "lease_returned",
                    "at": now,
                    "actor": ev_actor,
                    "request_id": request_id,
                    "revision_before": task.rev,
                    "revision_after": new_task.rev,
                    "detail": {"lease_id": lease.lease_id, "fence": lease.fence},
                    "evidence_refs": [],
                },
            ),
        ]
        if advanced_stage is not None:
            event_specs.append(
                (
                    key,
                    {
                        "kind": "stage_advanced",
                        "at": now,
                        "actor": ev_actor,
                        "request_id": request_id,
                        "revision_before": task.rev,
                        "revision_after": new_task.rev,
                        "detail": {"from": lease.stage, "to": advanced_stage},
                        "evidence_refs": [],
                    },
                )
            )
        seqs = self._commit({key: new_task}, event_specs)
        receipt = Receipt(
            operation="Submit",
            operation_id=self._op_id("Submit", key),
            project=task.project,
            task_id=task.task_id,
            seq=seqs[-1] if seqs else self._seq,
            new_rev=new_task.rev,
            open=True,
            status="submitted",
            result=ResultKind.SUBMITTED.value,
            next_owner=owner,
            next_action=next_action,
            submission=new_submission,
            lease=None,
            evidence_refs=tuple(e.evidence_id for e in new_submission.evidence),
            events=tuple(spec["kind"] for _, spec in event_specs),
            actor=ev_actor,
            time=now,
            details={
                "stage": lease.stage,
                "new_stage": new_task.stage,
                "files": len(new_submission.files),
                "unchanged": list(new_submission.unchanged),
                "scope_digest": build.scope_digest,
            },
        )
        self._receipts_by_submission[submission_id] = copy.deepcopy(receipt)
        self._store_idempotency(task.project, "Submit", request_id, request_digest, receipt)
        self._persist(
            actor=actor.subject if actor is not None else lease.owner,
            session=actor.session_id if actor is not None else lease.session_id,
        )
        return receipt

    # ------------------------------------------------------------------
    # Withdraw
    # ------------------------------------------------------------------
    def Withdraw(
        self,
        submission_id: str,
        *,
        expected_rev: int,
        actor: Actor,
        request_id: str | None = None,
        reason: str = "",
        now: datetime | None = None,
    ) -> Receipt:
        now = ensure_aware(now) or utcnow()
        found_key: tuple[str, str] | None = None
        found_sub: SubmissionRecord | None = None
        for key, task in self._tasks.items():
            for sub in task.submissions:
                if sub.submission_id == submission_id:
                    found_key = key
                    found_sub = sub
                    break
            if found_key is not None:
                break
        if found_key is None or found_sub is None:
            raise TaskFlowError(
                "NOT_FOUND",
                f"submission {submission_id} not found",
                target=submission_id,
                rule="submission_exists",
            )
        task = self._get_task(found_key)
        self._check_actor(actor, task.project, required=True)
        request_digest = stable_digest(
            {
                "submission_id": submission_id,
                "expected_rev": expected_rev,
                "actor": actor.to_dict(),
                "reason": reason,
            }
        )
        replay = self._idempotency_check(task.project, "Withdraw", request_id, request_digest)
        if replay is not None:
            return replay
        ensure_withdrawable(
            task, found_sub, actor=actor, expected_rev=expected_rev, now=now
        )
        new_task = copy.deepcopy(task)
        target_sub = next(
            s for s in new_task.submissions if s.submission_id == submission_id
        )
        target_sub.withdrawn = True
        target_sub.withdrawn_at = now
        target_sub.withdrawal_reason = reason or None
        # restore the implement stage for editing under a fresh lease
        if new_task.stages:
            if new_task.stage_state(target_sub.stage) is None:
                raise TaskFlowError(
                    "CONFLICT",
                    f"submission stage {target_sub.stage} missing from task",
                    target=submission_id,
                    rule="stage_exists",
                )
            for stage in new_task.stages:
                if stage.kind == "review" and stage.status != StageStatus.PLANNED.value:
                    stage.status = StageStatus.PLANNED.value
                    stage.verdict = None
                    stage.round = new_task.current_round
            impl_stage = new_task.stage_state(target_sub.stage)
            assert impl_stage is not None
            impl_stage.status = StageStatus.READY.value
            impl_stage.round = new_task.current_round
            new_task.stage = target_sub.stage
            new_task.stage_id = target_sub.stage
        new_task.result = ResultKind.IN_PROGRESS.value
        new_task.result_basis = None
        new_task.next_action = "re-acquire-new-lease-and-modify"
        new_task.owner = target_sub.owner
        new_task.owner_role = target_sub.owner_role
        new_task.current_lease = None
        new_task.rev = task.rev + 1
        with self._authority_task_scope(new_task):
            new_lease = self.authority.acquire(
                found_key,
                stage=target_sub.stage,
                round=new_task.current_round,
                owner=target_sub.owner,
                owner_role=target_sub.owner_role,
                scope_digest=target_sub.scope_digest,
                host=target_sub.host,
                session_id=target_sub.session_id,
                expected_rev=new_task.rev,
                now=now,
            )
        try:
            new_task.current_lease = new_lease
            new_task.next_action = "modify-and-resubmit"
            events = [
                (
                    found_key,
                    {
                        "kind": "withdrawal_recorded",
                        "at": now,
                        "actor": actor.subject,
                        "request_id": request_id,
                        "revision_before": task.rev,
                        "revision_after": new_task.rev,
                        "detail": {
                            "submission_id": submission_id,
                            "reason": reason,
                            "next_action": "modify-and-resubmit",
                        },
                        "evidence_refs": [],
                    },
                ),
                (
                    found_key,
                    {
                        "kind": "new_lease_issued",
                        "at": now,
                        "actor": actor.subject,
                        "request_id": request_id,
                        "revision_before": task.rev,
                        "revision_after": new_task.rev,
                        "detail": {
                            "lease_id": new_lease.lease_id,
                            "fence": new_lease.fence,
                            "round": new_lease.round,
                        },
                        "evidence_refs": [],
                    },
                ),
            ]
            seqs = self._commit({found_key: new_task}, events)
            receipt = Receipt(
                operation="Withdraw",
                operation_id=self._op_id("Withdraw", found_key),
                project=task.project,
                task_id=task.task_id,
                seq=seqs[-1] if seqs else self._seq,
                new_rev=new_task.rev,
                open=True,
                status="withdrawn",
                result=ResultKind.IN_PROGRESS.value,
                next_owner=target_sub.owner,
                next_action="modify-and-resubmit",
                submission=target_sub,
                lease=new_lease,
                evidence_refs=(),
                events=tuple(spec["kind"] for _, spec in events),
                actor=actor.subject,
                time=now,
                details={"withdrawal_reason": reason},
            )
            self._store_idempotency(task.project, "Withdraw", request_id, request_digest, receipt)
            self._persist(actor=actor.subject, session=actor.session_id)
        except Exception as exc:
            self._compensate_issued_lease(
                new_lease,
                task=new_task,
                now=now,
                cause=exc,
                reason="withdraw_persist_failed",
            )
            raise
        return receipt

    # ------------------------------------------------------------------
    # internal helpers
    # ------------------------------------------------------------------
    def _finalize_receipt(
        self,
        receipt: Receipt,
        new_tasks: Mapping[tuple[str, str], TaskState],
        event_specs: Sequence[tuple[tuple[str, str], dict[str, Any]]],
        *,
        operation: str,
        request_id: str | None,
        request_digest: str,
        outcome: OutcomeRecord | None = None,
        confirm_receipt_key: str | None = None,
        issued_lease: Lease | None = None,
        issued_now: datetime | None = None,
        issued_reason: str = "lease_compensation",
        persist_actor: str | None = None,
        persist_session: str | None = None,
    ) -> Receipt:
        seqs = self._commit(new_tasks, event_specs)
        receipt.seq = seqs[-1] if seqs else self._seq
        receipt.events = tuple(spec["kind"] for _, spec in event_specs)
        if outcome is not None:
            self._store_outcome(outcome)
            receipt.outcome = outcome.to_dict()
        self._store_idempotency(
            receipt.project, operation, request_id, request_digest, receipt
        )
        if confirm_receipt_key is not None:
            self._confirm_receipts[confirm_receipt_key] = copy.deepcopy(receipt)
        try:
            self._persist(
                actor=persist_actor or receipt.actor or "task-flow",
                session=persist_session or "task-flow",
            )
        except Exception as exc:
            if issued_lease is not None:
                issued_task = new_tasks.get(
                    (issued_lease.project, issued_lease.task_id)
                )
                self._compensate_issued_lease(
                    issued_lease,
                    task=issued_task,
                    now=issued_now or receipt.time or utcnow(),
                    cause=exc,
                    reason=issued_reason,
                )
            raise
        return receipt

    def _build_outcome(self, task: TaskState, now: datetime) -> OutcomeRecord:
        existing = next(
            (
                o
                for o in self._outcomes
                if o.project == task.project and o.task_id == task.task_id
            ),
            None,
        )
        if existing is not None:
            out = copy.deepcopy(existing)
            out.result = task.result
            out.title = task.title
            out.evidence_refs = tuple(task.evidence_refs)
            out.verified_at = existing.verified_at or now
            out.next_step = None if not task.open else task.next_action
            return out
        return OutcomeRecord(
            outcome_id=f"outcome:{task.project}:{task.task_id}",
            alias=make_alias(task.project, task.task_id, task.result),
            project=task.project,
            task_id=task.task_id,
            title=task.title,
            result=task.result,
            evidence_refs=tuple(task.evidence_refs),
            evidence_available=True,
            verified_at=now,
            next_step=None if not task.open else task.next_action,
        )

    def _store_outcome(self, outcome: OutcomeRecord) -> None:
        for i, existing in enumerate(self._outcomes):
            if existing.project == outcome.project and existing.task_id == outcome.task_id:
                self._outcomes[i] = outcome
                return
        self._outcomes.append(outcome)

    def _finalize_stages_closed(self, task: TaskState, category: str, now: datetime) -> None:
        for stage in task.stages:
            if stage.status in TERMINAL_STAGE_STATUSES:
                continue
            if category == CloseCategory.ACCEPTED.value:
                if stage.status in (
                    StageStatus.SUBMITTED.value,
                    StageStatus.READY.value,
                    StageStatus.IN_PROGRESS.value,
                ):
                    stage.status = StageStatus.COMPLETED.value
                else:
                    stage.status = StageStatus.CANCELLED.value
            else:
                stage.status = StageStatus.CANCELLED.value
            stage.completed_at = stage.completed_at or now

    # ------------------------------------------------------------------
    # Resolve
    # ------------------------------------------------------------------
    def Resolve(
        self,
        task_rev: int,
        result: str,
        basis: str | None = None,
        remaining: Sequence[str] = (),
        successor_rev: int | None = None,
        *,
        task_key: tuple[str, str] | str | None = None,
        project: str | None = None,
        task_id: str | None = None,
        actor: Actor | None = None,
        request_id: str | None = None,
        stage: str | None = None,
        round_no: int | None = None,
        successor_key: tuple[str, str] | None = None,
        transfer: TransferSpec | None = None,
        supersede: SupersedeSpec | None = None,
        exception: ExceptionSpec | None = None,
        new_requirements: Sequence[str] = (),
        formal_disposition: bool = False,
        has_obligation: bool = False,
        risk_accepted_by: str | None = None,
        verdict: str | None = None,
        recipient: str | None = None,
        recipient_confirmed: bool = False,
        recipient_authorized: bool = False,
        recipient_confirmation: str = "",
        scope_complete: bool = False,
        confirmed_at: datetime | None = None,
        successor_scope: Sequence[str] = (),
        replacement_verified: bool = False,
        verification_basis: str = "",
        new_session_id: str | None = None,
        manager_override: bool = False,
        clear_obligations: bool = False,
        now: datetime | None = None,
    ) -> Receipt:
        now = ensure_aware(now) or utcnow()
        if task_key is None:
            if project and task_id:
                task_key = (project, task_id)
            else:
                raise TaskFlowError(
                    "INPUT_GAP",
                    "Resolve requires task_key=(project, task_id)",
                    target="task_key",
                    rule="task_key_shape",
                    alternative="pass task_key=(project, task_id)",
                )
        if isinstance(task_key, str):
            parts = task_key.split(":", 1)
            if len(parts) != 2:
                raise TaskFlowError(
                    "INPUT_GAP",
                    "task_key string must be 'project:task_id'",
                    target=task_key,
                    rule="task_key_shape",
                )
            key = (parts[0], parts[1])
        else:
            key = (str(task_key[0]), str(task_key[1]))
        self._check_actor(actor, key[0], required=True)
        assert actor is not None
        task = self._get_task(key)

        raw = (result or "").strip()
        verdict_final = verdict
        if raw.upper() in ("PASS", "PASS_WITH_RISK"):
            verdict_final = raw.upper()
            result_norm = "review_pass"
        elif raw.lower() in ("review_pass", "review-pass"):
            result_norm = "review_pass"
            if verdict_final is None:
                verdict_final = "PASS"
        elif raw.upper() == "NEEDS_REWORK" or raw.lower() in (
            "review_rework",
            "review-rework",
        ):
            result_norm = "review_rework"
            if verdict not in (None, "NEEDS_REWORK") or new_session_id or manager_override or (
                remaining or new_requirements or risk_accepted_by
            ):
                raise conflict("评审意见不能指定租约、变更范围或代办处置",
                               target=task.task_id, rule="review_opinion_only")
            verdict_final = "NEEDS_REWORK"
        elif raw.lower() in ("accept", "accepted"):
            result_norm = "accept"
        elif raw.lower() in ("rework", "reject_pending_rework"):
            result_norm = "rework"
        elif raw.lower() in ("final_reject", "final-reject", "final_rejected"):
            result_norm = "final_reject"
        elif raw.lower() in ("transfer", "transferred"):
            result_norm = "transfer"
        elif raw.lower() in ("supersede", "superseded"):
            result_norm = "supersede"
        elif raw.lower() in ("abnormal_request", "abnormal"):
            result_norm = "abnormal_request"
        elif raw.lower() in ("cancel", "cancelled", "canceled"):
            result_norm = "cancel"
        else:
            raise TaskFlowError(
                "INPUT_GAP",
                f"unsupported resolve result: {result!r}",
                target=task.task_id,
                rule="resolve_result_known",
                alternative=(
                    "use accept/rework/final_reject/transfer/supersede/"
                    "abnormal_request/cancel/review_pass/NEEDS_REWORK"
                ),
            )

        request_digest = stable_digest(
            {
                "task_key": list(key),
                "task_rev": task_rev,
                "result": result_norm,
                "verdict": verdict_final,
                "basis": basis,
                "remaining": list(remaining),
                "successor_rev": successor_rev,
                "successor_key": list(successor_key) if successor_key else None,
                "transfer": transfer.to_dict() if transfer else None,
                "supersede": supersede.to_dict() if supersede else None,
                "exception": exception.to_dict() if exception else None,
                "new_requirements": list(new_requirements),
                "formal_disposition": formal_disposition,
                "has_obligation": has_obligation,
                "risk_accepted_by": risk_accepted_by,
                "recipient": recipient,
                "recipient_confirmed": recipient_confirmed,
                "recipient_authorized": recipient_authorized,
                "recipient_confirmation": recipient_confirmation,
                "scope_complete": scope_complete,
                "confirmed_at": confirmed_at.isoformat() if confirmed_at else None,
                "successor_scope": list(successor_scope),
                "replacement_verified": replacement_verified,
                "verification_basis": verification_basis,
                "manager_override": manager_override,
                "clear_obligations": clear_obligations,
                "actor": actor.to_dict(),
            }
        )
        replay = self._idempotency_check(task.project, "Resolve", request_id, request_digest)
        if replay is not None:
            return replay

        if task.close is not None or not task.open:
            raise TaskFlowError(
                "TASK_CLOSED",
                "closed task rejects new business commands",
                target=task.task_id,
                rule="closed_rejects_commands",
                alternative="closed tasks are visible only in authorized internal audit or outcome evidence",
            )
        if task_rev != task.rev:
            raise TaskFlowError(
                "STALE",
                "task revision changed; re-read before resolving",
                target=task.task_id,
                rule="expected_revision",
                alternative=f"re-read task and retry with revision {task.rev}",
                details={"expected": task_rev, "current": task.rev},
            )
        pending_exc = task.pending_exception
        if (task.frozen or pending_exc is not None and pending_exc.status == "pending") and result_norm not in (
            "abnormal_request",
            "cancel",
        ):
            raise conflict(
                "new execution is frozen while an abnormal close awaits user confirmation",
                target=task.task_id,
                rule="exception_confirmation_freeze",
                alternative="wait for per-item user confirmation or issue a new disposition request",
            )
        if task.result == "escalated":
            if actor.role not in ("manager", "maintainer"):
                raise TaskFlowError(
                    "DENIED",
                    "third rework escalated; only Manager may decide",
                    target=task.task_id,
                    rule="escalation_manager_only",
                    alternative="escalate to Manager; automatic loop is stopped",
                )
            if result_norm == "rework" and not manager_override:
                raise conflict(
                    "third rework escalated; Manager must explicitly decide the next disposition",
                    target=task.task_id,
                    rule="escalation_manager_decision",
                    alternative="Manager chooses transfer/termination or explicitly authorizes another round",
                )

        # Both review outcomes consume the submission without granting write access.
        if result_norm in ("review_pass", "review_rework"):
            negative = result_norm == "review_rework"
            if not negative and verdict_final not in ("PASS", "PASS_WITH_RISK"):
                raise TaskFlowError(
                    "INPUT_GAP",
                    "review verdict must be PASS or PASS_WITH_RISK",
                    target=task.task_id,
                    rule="review_verdict",
                    alternative="use result='rework' / NEEDS_REWORK for a failed review",
                )
            sub = task.current_submission() or task.latest_submission()
            if sub is None or sub.withdrawn:
                raise conflict(
                    "no active submission to review",
                    target=task.task_id,
                    rule="submission_exists",
                    alternative="worker must submit before review",
                )
            validate_reviewer_independence(actor, task, sub)
            check_stage_round(task, stage, round_no)
            stage_obj = task.stage_state(task.stage)
            if negative and (
                not stage_obj or stage_obj.kind != "review" or stage_obj.round != task.current_round
                or stage_obj.status != StageStatus.READY.value or task.result != "submitted"
                or task.review_waiver or task.in_flight or sub.round != task.current_round
                or task.current_lease is not None
                or sub.review_claimed_by or sub.rejected_round
            ):
                raise conflict("需要本轮尚未处理的待复核提交", target=task.task_id,
                               rule="review_current_submission")
            review_stage = (
                stage_obj
                if stage_obj is not None and stage_obj.kind == "review"
                else next((s for s in task.stages if s.kind == "review"), None)
            )
            if review_stage is None:
                raise conflict(
                    "no review stage declared for this task",
                    target=task.task_id,
                    rule="review_stage_exists",
                    alternative="declare a review stage or use review_mode manager",
                )
            if review_stage.status == StageStatus.COMPLETED.value:
                raise conflict(
                    f"review stage {review_stage.stage_id} already completed for this round",
                    target=review_stage.stage_id,
                    rule="review_single_result",
                    alternative="re-read; use rework for another round if more work is needed",
                )
            if not (basis and str(basis).strip()):
                raise conflict(
                    "review conclusion requires a basis",
                    target=sub.submission_id,
                    rule="review_basis_required",
                    alternative="record review findings and evidence basis",
                )
            new_task = copy.deepcopy(task)
            new_sub = next(
                s for s in new_task.submissions if s.submission_id == sub.submission_id
            )
            new_sub.review_claimed_by = actor.subject
            new_sub.review_claimed_session = actor.session_id
            new_sub.review_claimed_at = now
            new_review_stage = new_task.stage_state(review_stage.stage_id)
            assert new_review_stage is not None
            new_review_stage.status = StageStatus.COMPLETED.value
            new_review_stage.verdict = verdict_final
            new_review_stage.completed_at = now
            new_review_stage.evidence = tuple(
                dict.fromkeys(list(new_review_stage.evidence) + [str(basis)])
            )
            new_task.result = ResultKind.SUBMITTED.value
            new_task.owner = "manager"
            new_task.owner_role = "manager"
            if negative:
                new_sub.rejected_round = True
                new_sub.rejected_reason = str(basis)
                new_task.rejection_reason = str(basis)
            new_task.next_action = "manager-rework" if negative else "manager-accept"
            new_task.rev = task.rev + 1
            events = [
                (
                    key,
                    {
                        "kind": "review_completed",
                        "at": now,
                        "actor": actor.subject,
                        "request_id": request_id,
                        "revision_before": task.rev,
                        "revision_after": new_task.rev,
                        "detail": {
                            "submission_id": sub.submission_id,
                            "verdict": verdict_final,
                            "basis": str(basis),
                            "risk_accepted_by": risk_accepted_by,
                            "stage": review_stage.stage_id,
                            "round": task.current_round,
                        },
                        "evidence_refs": [e.evidence_id for e in sub.evidence],
                    },
                )
            ]
            receipt = Receipt(
                operation="Resolve",
                operation_id=self._op_id("Resolve", key),
                project=task.project,
                task_id=task.task_id,
                new_rev=new_task.rev,
                open=True,
                status="review_needs_rework" if negative else "review_passed",
                result=ResultKind.SUBMITTED.value,
                next_owner="manager",
                next_action=new_task.next_action,
                evidence_refs=tuple(task.evidence_refs),
                actor=actor.subject,
                time=now,
                details={
                    "verdict": verdict_final,
                    "risk_accepted_by": risk_accepted_by,
                    "stage": review_stage.stage_id,
                    "round": task.current_round,
                },
            )
            return self._finalize_receipt(
                receipt,
                {key: new_task},
                events,
                operation="Resolve",
                request_id=request_id,
                request_digest=request_digest,
            )

        # ---------------- rework --------------------------------------
        if result_norm == "rework":
            if actor.role not in ("manager", "maintainer"):
                raise TaskFlowError(
                    "DENIED",
                    f"role {actor.role!r} cannot require rework",
                    target=task.task_id,
                    rule="rework_role",
                    alternative="Reviewer 用 NEEDS_REWORK 登记意见，Manager 另用 rework 启动新轮次",
                )
            sub = task.current_submission() or task.latest_submission()
            if sub is None or sub.withdrawn:
                raise conflict(
                    "no active submission to reject",
                    target=task.task_id,
                    rule="submission_exists",
                    alternative="worker must submit before review/acceptance",
                )
            check_stage_round(task, stage, round_no)
            if not (basis and str(basis).strip()):
                raise conflict(
                    "rework requires a rejection opinion pointing to this round",
                    target=task.task_id,
                    rule="rework_opinion_required",
                    alternative="state concrete findings for the current round",
                )
            if new_requirements:
                raise conflict(
                    "new requirements must not be stuffed into rework",
                    target=task.task_id,
                    rule="rework_scope_unchanged",
                    alternative="open a separate change or task for new requirements",
                    details={"new_requirements": list(new_requirements)},
                )
            if sub.round != task.current_round:
                raise conflict(
                    "rejection opinion must point to the current round",
                    target=sub.submission_id,
                    rule="rework_current_round",
                    alternative="re-read the current round submission",
                    details={"submission_round": sub.round, "current_round": task.current_round},
                )
            check_close_conflicts(
                task,
                result="rework",
                basis=basis,
                stage=stage,
                round_no=round_no,
                authority=self.authority,
                now=now,
            )
            remaining_after = (
                tuple(remaining) if remaining else tuple(task.obligations)
            )
            new_task = copy.deepcopy(task)
            new_sub = next(
                s for s in new_task.submissions if s.submission_id == sub.submission_id
            )
            new_sub.rejected_round = True
            new_sub.rejected_reason = new_sub.rejected_reason or str(basis)
            new_task.rejection_reason = new_sub.rejected_reason
            new_task.obligations = remaining_after
            override = task.result == "escalated" and manager_override and actor.role in ("manager", "maintainer")
            if escalation_required(task) and not override:
                new_task.result = ResultKind.ESCALATED.value
                new_task.owner = "manager"
                new_task.owner_role = "manager"
                new_task.next_action = "manager-decision"
                new_task.rev = task.rev + 1
                events = [
                    (
                        key,
                        {
                            "kind": "result_recorded",
                            "at": now,
                            "actor": actor.subject,
                            "request_id": request_id,
                            "revision_before": task.rev,
                            "revision_after": new_task.rev,
                            "detail": {
                                "result": "rework_escalated",
                                "rejection_reason": str(basis),
                                "rework_count": task.rework_count,
                                "remaining": list(remaining_after),
                            },
                            "evidence_refs": [e.evidence_id for e in sub.evidence],
                        },
                    ),
                    (
                        key,
                        {
                            "kind": "escalated_to_manager",
                            "at": now,
                            "actor": actor.subject,
                            "request_id": request_id,
                            "revision_before": task.rev,
                            "revision_after": new_task.rev,
                            "detail": {
                                "rework_count": task.rework_count,
                                "rule": "third_rework_stops_automatic_loop",
                            },
                            "evidence_refs": [],
                        },
                    ),
                ]
                receipt = Receipt(
                    operation="Resolve",
                    operation_id=self._op_id("Resolve", key),
                    project=task.project,
                    task_id=task.task_id,
                    new_rev=new_task.rev,
                    open=True,
                    status="escalated",
                    result=ResultKind.ESCALATED.value,
                    next_owner="manager",
                    next_action="manager-decision",
                    submission=new_sub,
                    escalated=True,
                    success_escalated=True,
                    evidence_refs=tuple(task.evidence_refs),
                    actor=actor.subject,
                    time=now,
                    details={
                        "rework_count": task.rework_count,
                        "rejection_reason": str(basis),
                        "remaining": list(remaining_after),
                    },
                )
                return self._finalize_receipt(
                    receipt,
                    {key: new_task},
                    events,
                    operation="Resolve",
                    request_id=request_id,
                    request_digest=request_digest,
                )
            old_round = task.current_round
            new_round = old_round + 1
            new_task.round_results[old_round] = ResultKind.REWORK.value
            new_task.rework_count = 0 if override else task.rework_count
            new_task.rework_count += 1
            new_task.current_round = new_round
            new_task.round = new_round
            impl_stage = new_task.stage_state(sub.stage)
            if impl_stage is None:
                impl_stage = next((s for s in new_task.stages if s.kind == "implement"), None)
            if impl_stage is not None:
                impl_stage.status = StageStatus.READY.value
                impl_stage.round = new_round
                impl_stage.verdict = None
                impl_stage.completed_at = None
                new_task.stage = impl_stage.stage_id
                new_task.stage_id = impl_stage.stage_id
                review_stage_any = next(
                    (s for s in new_task.stages if s.kind == "review"), None
                )
                if review_stage_any is not None:
                    review_stage_any.status = StageStatus.PLANNED.value
                    review_stage_any.verdict = None
                    review_stage_any.round = new_round
                    review_stage_any.completed_at = None
                    review_stage_any.evidence = review_stage_any.gate_evidence = ()
            else:
                new_task.stage = sub.stage
                new_task.stage_id = sub.stage
            new_task.result = ResultKind.REWORK.value
            new_task.result_basis = None
            new_task.next_action = "rework-and-resubmit"
            new_task.owner = sub.owner
            new_task.owner_role = sub.owner_role
            new_task.current_lease = None
            new_task.rev = task.rev + 1
            new_task.rounds.append(
                {
                    "round": new_round,
                    "stage": new_task.stage,
                    "reason": "rework",
                    "opened_at": now,
                    "rejection_reason": str(basis),
                }
            )
            with self._authority_task_scope(new_task):
                new_lease = self.authority.acquire(
                    key,
                    stage=new_task.stage,
                    round=new_round,
                    owner=sub.owner,
                    owner_role=sub.owner_role,
                    scope_digest=sub.scope_digest,
                    host="",
                    session_id=new_session_id or "",
                    expected_rev=new_task.rev,
                    now=now,
                )
            new_task.current_lease = new_lease
            events = [
                (
                    key,
                    {
                        "kind": "result_recorded",
                        "at": now,
                        "actor": actor.subject,
                        "request_id": request_id,
                        "revision_before": task.rev,
                        "revision_after": new_task.rev,
                        "detail": {
                            "result": "rework",
                            "rejection_reason": str(basis),
                            "remaining": list(remaining_after),
                            "round": old_round,
                        },
                        "evidence_refs": [e.evidence_id for e in sub.evidence],
                    },
                ),
                (
                    key,
                    {
                        "kind": "rework_round_opened",
                        "at": now,
                        "actor": actor.subject,
                        "request_id": request_id,
                        "revision_before": task.rev,
                        "revision_after": new_task.rev,
                        "detail": {
                            "new_round": new_round,
                            "rework_count": new_task.rework_count,
                            "owner": sub.owner,
                            "scope_digest": sub.scope_digest,
                        },
                        "evidence_refs": [],
                    },
                ),
                (
                    key,
                    {
                        "kind": "new_lease_issued",
                        "at": now,
                        "actor": actor.subject,
                        "request_id": request_id,
                        "revision_before": task.rev,
                        "revision_after": new_task.rev,
                        "detail": {
                            "lease_id": new_lease.lease_id,
                            "fence": new_lease.fence,
                            "round": new_round,
                        },
                        "evidence_refs": [],
                    },
                ),
            ]
            receipt = Receipt(
                operation="Resolve",
                operation_id=self._op_id("Resolve", key),
                project=task.project,
                task_id=task.task_id,
                new_rev=new_task.rev,
                open=True,
                status="rework",
                result=ResultKind.REWORK.value,
                next_owner=sub.owner,
                next_action="rework-and-resubmit",
                submission=new_sub,
                lease=new_lease,
                escalated=False,
                evidence_refs=tuple(task.evidence_refs),
                actor=actor.subject,
                time=now,
                details={
                    "new_round": new_round,
                    "rework_count": new_task.rework_count,
                    "rejection_reason": str(basis),
                    "remaining": list(remaining_after),
                    "scope_digest": sub.scope_digest,
                },
            )
            return self._finalize_receipt(
                receipt,
                {key: new_task},
                events,
                operation="Resolve",
                request_id=request_id,
                request_digest=request_digest,
                issued_lease=new_lease,
                issued_now=now,
                issued_reason="rework_persist_failed",
                persist_actor=actor.subject,
                persist_session=actor.session_id,
            )

        # ---------------- accept --------------------------------------
        if result_norm == "accept":
            if actor.role not in ("manager", "maintainer"):
                raise TaskFlowError(
                    "DENIED",
                    "only Manager may accept a task",
                    target=task.task_id,
                    rule="accept_manager_only",
                    alternative="route acceptance to Manager",
                )
            check_close_conflicts(
                task,
                result="accept",
                basis=basis,
                stage=stage,
                round_no=round_no,
                authority=self.authority,
                now=now,
                allow_prior_same_accept=True,
            )
            sub = task.current_submission()
            if sub is None or sub.withdrawn:
                raise conflict(
                    "acceptance requires a corresponding active submission",
                    target=task.task_id,
                    rule="submission_exists",
                    alternative="worker must submit before acceptance",
                )
            ok_review, review_reason = review_satisfied(task)
            if not ok_review:
                raise conflict(
                    f"required review is incomplete: {review_reason}",
                    target=task.task_id,
                    rule="review_required_complete",
                    alternative="complete independent review before acceptance",
                    details={"review_reason": review_reason},
                )
            if not sub.evidence or any(not e.is_valid() for e in sub.evidence):
                raise TaskFlowError(
                    "MISSING",
                    "acceptance requires verified submission evidence",
                    target=sub.submission_id,
                    rule="evidence_required",
                    alternative="repair or attach evidence before acceptance",
                )
            if not (basis and str(basis).strip()) and not task.result_basis:
                raise conflict(
                    "accepted result requires an acceptance basis",
                    target=task.task_id,
                    rule="accepted_without_basis",
                    alternative="record acceptance basis and evidence",
                )
            remaining_after = (
                tuple(remaining)
                if remaining
                else (() if clear_obligations else tuple(task.obligations))
            )
            new_task = copy.deepcopy(task)
            new_task.result = ResultKind.ACCEPTED.value
            new_task.result_basis = str(basis) if basis else task.result_basis
            new_task.rejection_reason = None
            new_task.obligations = remaining_after
            new_task.round_results[task.current_round] = ResultKind.ACCEPTED.value
            new_task.rev = task.rev + 1
            new_task.current_lease = None
            evidence_ids = sorted({e.evidence_id for e in sub.evidence})
            can_close = bool(sub.evidence) and not remaining_after
            outcome = None
            if can_close:
                category = CloseCategory.ACCEPTED.value
                self._finalize_stages_closed(new_task, category, now)
                close = build_close_record(
                    category=CloseCategory.ACCEPTED,
                    original_result=ResultKind.ACCEPTED.value,
                    last_responsible=actor.subject,
                    confirmation_basis=str(basis) if basis else task.result_basis,
                    confirmation_time=now,
                    confirmed_by=actor.subject,
                    evidence_refs=evidence_ids,
                    closed_at=now,
                    close_reason=str(basis) if basis else task.result_basis,
                    revision=new_task.rev,
                )
                new_task.open = False
                new_task.close = close
                new_task.next_action = "closed"
                new_task.owner = actor.subject
                new_task.owner_role = "manager"
                new_task.frozen = False
                new_task.pending_exception = None
                outcome = self._build_outcome(new_task, now)
                events = [
                    (
                        key,
                        {
                            "kind": "result_recorded",
                            "at": now,
                            "actor": actor.subject,
                            "request_id": request_id,
                            "revision_before": task.rev,
                            "revision_after": new_task.rev,
                            "detail": {
                                "result": ResultKind.ACCEPTED.value,
                                "basis": str(basis) if basis else task.result_basis,
                                "submission_id": sub.submission_id,
                            },
                            "evidence_refs": evidence_ids,
                        },
                    ),
                    (
                        key,
                        {
                            "kind": "task_closed",
                            "at": now,
                            "actor": actor.subject,
                            "request_id": request_id,
                            "revision_before": task.rev,
                            "revision_after": new_task.rev,
                            "detail": {
                                "close_category": CloseCategory.ACCEPTED.value,
                                "original_result": ResultKind.ACCEPTED.value,
                                "last_responsible": actor.subject,
                            },
                            "evidence_refs": evidence_ids,
                        },
                    ),
                ]
                receipt = Receipt(
                    operation="Resolve",
                    operation_id=self._op_id("Resolve", key),
                    project=task.project,
                    task_id=task.task_id,
                    new_rev=new_task.rev,
                    open=False,
                    status="closed",
                    result=ResultKind.ACCEPTED.value,
                    close_category=CloseCategory.ACCEPTED.value,
                    closed=True,
                    next_owner=None,
                    next_action="closed",
                    evidence_refs=tuple(evidence_ids),
                    close=close,
                    actor=actor.subject,
                    time=now,
                    details={
                        "basis": str(basis) if basis else task.result_basis,
                        "submission_id": sub.submission_id,
                    },
                )
                return self._finalize_receipt(
                    receipt,
                    {key: new_task},
                    events,
                    operation="Resolve",
                    request_id=request_id,
                    request_digest=request_digest,
                    outcome=outcome,
                )
            # accepted but still has remaining obligations / pending close check
            new_task.open = True
            new_task.next_action = (
                "complete-remaining-obligations-and-close-check"
                if remaining_after
                else "complete-close-check"
            )
            new_task.owner = "manager"
            new_task.owner_role = "manager"
            outcome = self._build_outcome(new_task, now)
            events = [
                (
                    key,
                    {
                        "kind": "result_recorded",
                        "at": now,
                        "actor": actor.subject,
                        "request_id": request_id,
                        "revision_before": task.rev,
                        "revision_after": new_task.rev,
                        "detail": {
                            "result": ResultKind.ACCEPTED.value,
                            "basis": str(basis) if basis else task.result_basis,
                            "open_pending_close_check": True,
                            "remaining": list(remaining_after),
                        },
                        "evidence_refs": evidence_ids,
                    },
                )
            ]
            receipt = Receipt(
                operation="Resolve",
                operation_id=self._op_id("Resolve", key),
                project=task.project,
                task_id=task.task_id,
                new_rev=new_task.rev,
                open=True,
                status="accepted_pending_close",
                result=ResultKind.ACCEPTED.value,
                next_owner="manager",
                next_action=new_task.next_action,
                evidence_refs=tuple(evidence_ids),
                actor=actor.subject,
                time=now,
                details={
                    "basis": str(basis) if basis else task.result_basis,
                    "remaining": list(remaining_after),
                    "submission_id": sub.submission_id,
                },
            )
            return self._finalize_receipt(
                receipt,
                {key: new_task},
                events,
                operation="Resolve",
                request_id=request_id,
                request_digest=request_digest,
                outcome=outcome,
            )

        # ---------------- final reject --------------------------------
        if result_norm == "final_reject":
            if actor.role not in ("manager", "maintainer"):
                raise TaskFlowError(
                    "DENIED",
                    "only Manager may issue a final rejection",
                    target=task.task_id,
                    rule="final_reject_manager_only",
                    alternative="route final disposition to Manager",
                )
            check_close_conflicts(
                task,
                result="final_reject",
                basis=basis,
                stage=stage,
                round_no=round_no,
                authority=self.authority,
                now=now,
            )
            if not formal_disposition or not (basis and str(basis).strip()):
                raise conflict(
                    "final rejection requires a formal disposition basis (e.g. verified duplicate)",
                    target=task.task_id,
                    rule="formal_disposition_required",
                    alternative="use rework/transfer/abnormal termination when delivery obligations remain",
                )
            remaining_after = (
                tuple(remaining)
                if remaining
                else (() if clear_obligations else tuple(task.obligations))
            )
            if remaining_after or has_obligation:
                raise conflict(
                    "final rejection refused: delivery obligations remain",
                    target=task.task_id,
                    rule="final_reject_no_obligation",
                    alternative="use rework, transfer or abnormal termination for remaining obligations",
                    details={"remaining": list(remaining_after)},
                )
            new_task = copy.deepcopy(task)
            new_task.result = ResultKind.REJECTED_FINAL.value
            new_task.result_basis = str(basis)
            new_task.rejection_reason = str(basis)
            new_task.obligations = ()
            new_task.round_results[task.current_round] = ResultKind.REJECTED_FINAL.value
            new_task.open = False
            new_task.frozen = False
            new_task.pending_exception = None
            new_task.rev = task.rev + 1
            new_task.current_lease = None
            self._finalize_stages_closed(
                new_task, CloseCategory.FINAL_REJECTED.value, now
            )
            close = build_close_record(
                category=CloseCategory.FINAL_REJECTED,
                original_result=ResultKind.REJECTED_FINAL.value,
                last_responsible=actor.subject,
                confirmation_basis=str(basis),
                confirmation_time=now,
                confirmed_by=actor.subject,
                evidence_refs=tuple(task.evidence_refs),
                closed_at=now,
                close_reason=str(basis),
                revision=new_task.rev,
            )
            new_task.close = close
            new_task.next_action = "closed"
            new_task.owner = actor.subject
            new_task.owner_role = "manager"
            events = [
                (
                    key,
                    {
                        "kind": "result_recorded",
                        "at": now,
                        "actor": actor.subject,
                        "request_id": request_id,
                        "revision_before": task.rev,
                        "revision_after": new_task.rev,
                        "detail": {
                            "result": ResultKind.REJECTED_FINAL.value,
                            "basis": str(basis),
                        },
                        "evidence_refs": list(task.evidence_refs),
                    },
                ),
                (
                    key,
                    {
                        "kind": "task_closed",
                        "at": now,
                        "actor": actor.subject,
                        "request_id": request_id,
                        "revision_before": task.rev,
                        "revision_after": new_task.rev,
                        "detail": {
                            "close_category": CloseCategory.FINAL_REJECTED.value,
                            "original_result": ResultKind.REJECTED_FINAL.value,
                            "last_responsible": actor.subject,
                        },
                        "evidence_refs": list(task.evidence_refs),
                    },
                ),
            ]
            receipt = Receipt(
                operation="Resolve",
                operation_id=self._op_id("Resolve", key),
                project=task.project,
                task_id=task.task_id,
                new_rev=new_task.rev,
                open=False,
                status="final_rejected",
                result=ResultKind.REJECTED_FINAL.value,
                close_category=CloseCategory.FINAL_REJECTED.value,
                closed=True,
                next_owner=None,
                next_action="closed",
                evidence_refs=tuple(task.evidence_refs),
                close=close,
                actor=actor.subject,
                time=now,
                details={"basis": str(basis)},
            )
            return self._finalize_receipt(
                receipt,
                {key: new_task},
                events,
                operation="Resolve",
                request_id=request_id,
                request_digest=request_digest,
            )

        if result_norm == "transfer":
            return self._resolve_transfer(
                task=task,
                key=key,
                actor=actor,
                basis=basis,
                remaining=remaining,
                successor_rev=successor_rev,
                successor_key=successor_key,
                transfer=transfer,
                recipient=recipient,
                recipient_confirmed=recipient_confirmed,
                recipient_authorized=recipient_authorized,
                recipient_confirmation=recipient_confirmation,
                scope_complete=scope_complete,
                confirmed_at=confirmed_at,
                successor_scope=successor_scope,
                stage=stage,
                round_no=round_no,
                request_id=request_id,
                request_digest=request_digest,
                now=now,
            )

        if result_norm == "supersede":
            return self._resolve_supersede(
                task=task,
                key=key,
                actor=actor,
                basis=basis,
                remaining=remaining,
                successor_rev=successor_rev,
                successor_key=successor_key,
                supersede=supersede,
                replacement_verified=replacement_verified,
                verification_basis=verification_basis,
                stage=stage,
                round_no=round_no,
                request_id=request_id,
                request_digest=request_digest,
                now=now,
            )

        if result_norm in ("abnormal_request", "cancel"):
            return self._resolve_abnormal(
                task=task,
                key=key,
                actor=actor,
                basis=basis,
                remaining=remaining,
                exception=exception,
                stage=stage,
                round_no=round_no,
                request_id=request_id,
                request_digest=request_digest,
                now=now,
            )

        raise TaskFlowError(
            "INPUT_GAP",
            f"unsupported resolve result: {result!r}",
            target=task.task_id,
            rule="resolve_result_known",
        )

    # ------------------------------------------------------------------
    # Resolve helpers: transfer / supersede / abnormal request
    # ------------------------------------------------------------------
    def _resolve_transfer(
        self,
        *,
        task: TaskState,
        key: tuple[str, str],
        actor: Actor,
        basis: str | None,
        remaining: Sequence[str],
        successor_rev: int | None,
        successor_key: tuple[str, str] | None,
        transfer: TransferSpec | None,
        recipient: str | None,
        recipient_confirmed: bool,
        recipient_authorized: bool,
        recipient_confirmation: str,
        scope_complete: bool,
        confirmed_at: datetime | None,
        successor_scope: Sequence[str],
        stage: str | None,
        round_no: int | None,
        request_id: str | None,
        request_digest: str,
        now: datetime,
    ) -> Receipt:
        if actor.role not in ("manager", "maintainer"):
            raise TaskFlowError(
                "DENIED",
                "only Manager may transfer a task",
                target=task.task_id,
                rule="transfer_manager_only",
                alternative="route transfer to Manager",
            )
        check_close_conflicts(
            task,
            result="transfer",
            basis=basis,
            stage=stage,
            round_no=round_no,
            authority=self.authority,
            now=now,
        )
        spec = transfer or TransferSpec()
        succ_project = spec.successor_project or task.project
        succ_task = spec.successor_task
        if successor_key is not None:
            succ_project = successor_key[0]
            succ_task = successor_key[1]
        eff_recipient = recipient if recipient is not None else spec.recipient
        eff_confirmed = recipient_confirmed or spec.recipient_confirmed
        eff_authorized = recipient_authorized or spec.recipient_authorized
        eff_confirmation = recipient_confirmation or spec.recipient_confirmation
        eff_scope_complete = scope_complete or spec.scope_complete
        eff_successor_rev = successor_rev if successor_rev is not None else spec.successor_rev
        eff_confirmed_at = confirmed_at or spec.confirmed_at
        eff_successor_scope = tuple(successor_scope) or tuple(spec.successor_scope)
        successor = self._tasks.get((succ_project, succ_task))
        validate_transfer(
            task,
            successor,
            successor_rev=eff_successor_rev,
            recipient=eff_recipient or "",
            recipient_confirmed=eff_confirmed,
            recipient_authorized=eff_authorized,
            recipient_confirmation=eff_confirmation,
            scope_complete=eff_scope_complete,
            successor_scope=eff_successor_scope,
            tasks=self._tasks,
        )
        assert successor is not None
        remaining_after = (
            tuple(remaining) if remaining else tuple(task.obligations)
        )
        successor_remaining = tuple(spec.successor_remaining) or remaining_after
        edge_id = f"edge:{task.project}:{task.task_id}->{successor.project}:{successor.task_id}:{task.rev + 1}"
        edge = ResponsibilityEdge(
            edge_id=edge_id,
            source_project=task.project,
            source_task=task.task_id,
            successor_project=successor.project,
            successor_task=successor.task_id,
            created_at=now,
            source_result=ResultKind.TRANSFERRED.value,
            remaining=remaining_after,
            last_responsible=actor.subject,
            active=True,
        )
        new_task = copy.deepcopy(task)
        new_task.result = ResultKind.TRANSFERRED.value
        new_task.result_basis = basis or eff_confirmation
        new_task.rejection_reason = None
        new_task.obligations = ()
        new_task.round_results[task.current_round] = ResultKind.TRANSFERRED.value
        new_task.open = False
        new_task.frozen = False
        new_task.pending_exception = None
        new_task.successor = successor.task_id
        new_task.successor_project = successor.project
        new_task.responsibility_edges.append(edge)
        new_task.next_action = "closed"
        new_task.owner = actor.subject
        new_task.owner_role = "manager"
        new_task.rev = task.rev + 1
        new_task.current_lease = None
        self._finalize_stages_closed(
            new_task, CloseCategory.TRANSFERRED.value, now
        )
        close = build_close_record(
            category=CloseCategory.TRANSFERRED,
            original_result=ResultKind.TRANSFERRED.value,
            last_responsible=actor.subject,
            successor=successor.task_id,
            successor_edge_id=edge_id,
            confirmation_basis=eff_confirmation,
            confirmation_time=eff_confirmed_at or now,
            confirmed_by=eff_recipient,
            evidence_refs=tuple(task.evidence_refs),
            closed_at=now,
            close_reason=basis or eff_confirmation,
            revision=new_task.rev,
        )
        new_task.close = close

        new_successor = copy.deepcopy(successor)
        new_successor.rev = successor.rev + 1
        new_successor.owner = eff_recipient
        if not new_successor.owner_role:
            new_successor.owner_role = "worker"
        new_successor.obligations = tuple(
            dict.fromkeys(list(new_successor.obligations) + list(successor_remaining))
        )
        new_successor.scope_paths = tuple(
            dict.fromkeys(
                list(new_successor.scope_paths)
                + list(task.scope_paths)
                + list(eff_successor_scope)
            )
        )
        new_successor.evidence_refs = tuple(
            dict.fromkeys(list(new_successor.evidence_refs) + list(task.evidence_refs))
        )
        new_successor.responsibility_edges.append(copy.deepcopy(edge))
        new_successor.next_action = (
            spec.successor_next_action or "accept-transferred-responsibility"
        )
        if new_successor.result in (
            ResultKind.REJECTED_FINAL.value,
            ResultKind.TRANSFERRED.value,
            ResultKind.SUPERSEDED.value,
            ResultKind.ABNORMAL_TERMINATED.value,
            ResultKind.CANCELLED.value,
        ):
            new_successor.result = ResultKind.IN_PROGRESS.value
        new_successor.rounds.append(
            {
                "round": new_successor.current_round,
                "stage": new_successor.stage,
                "reason": "transfer_received",
                "edge_id": edge_id,
                "from": f"{task.project}:{task.task_id}",
                "at": now,
            }
        )
        events = [
            (
                key,
                {
                    "kind": "result_recorded",
                    "at": now,
                    "actor": actor.subject,
                    "request_id": request_id,
                    "revision_before": task.rev,
                    "revision_after": new_task.rev,
                    "detail": {
                        "result": ResultKind.TRANSFERRED.value,
                        "successor": f"{successor.project}:{successor.task_id}",
                        "recipient": eff_recipient,
                        "edge_id": edge_id,
                        "remaining": list(remaining_after),
                    },
                    "evidence_refs": list(task.evidence_refs),
                },
            ),
            (
                key,
                {
                    "kind": "task_closed",
                    "at": now,
                    "actor": actor.subject,
                    "request_id": request_id,
                    "revision_before": task.rev,
                    "revision_after": new_task.rev,
                    "detail": {
                        "close_category": CloseCategory.TRANSFERRED.value,
                        "original_result": ResultKind.TRANSFERRED.value,
                        "last_responsible": actor.subject,
                        "successor": f"{successor.project}:{successor.task_id}",
                        "edge_id": edge_id,
                    },
                    "evidence_refs": list(task.evidence_refs),
                },
            ),
            (
                (successor.project, successor.task_id),
                {
                    "kind": "responsibility_transferred_in",
                    "at": now,
                    "actor": actor.subject,
                    "request_id": request_id,
                    "revision_before": successor.rev,
                    "revision_after": new_successor.rev,
                    "detail": {
                        "edge_id": edge_id,
                        "from": f"{task.project}:{task.task_id}",
                        "recipient": eff_recipient,
                        "remaining": list(successor_remaining),
                    },
                    "evidence_refs": list(task.evidence_refs),
                },
            ),
        ]
        receipt = Receipt(
            operation="Resolve",
            operation_id=self._op_id("Resolve", key),
            project=task.project,
            task_id=task.task_id,
            new_rev=new_task.rev,
            open=False,
            status="transferred",
            result=ResultKind.TRANSFERRED.value,
            close_category=CloseCategory.TRANSFERRED.value,
            closed=True,
            next_owner=eff_recipient,
            next_action=new_successor.next_action,
            successor=successor.task_id,
            successor_rev=new_successor.rev,
            evidence_refs=tuple(task.evidence_refs),
            close=close,
            actor=actor.subject,
            time=now,
            details={
                "edge_id": edge_id,
                "successor_key": [successor.project, successor.task_id],
                "recipient": eff_recipient,
                "remaining": list(successor_remaining),
                "successor_next_action": new_successor.next_action,
            },
        )
        return self._finalize_receipt(
            receipt,
            {key: new_task, (successor.project, successor.task_id): new_successor},
            events,
            operation="Resolve",
            request_id=request_id,
            request_digest=request_digest,
        )

    def _resolve_supersede(
        self,
        *,
        task: TaskState,
        key: tuple[str, str],
        actor: Actor,
        basis: str | None,
        remaining: Sequence[str],
        successor_rev: int | None,
        successor_key: tuple[str, str] | None,
        supersede: SupersedeSpec | None,
        replacement_verified: bool,
        verification_basis: str,
        stage: str | None,
        round_no: int | None,
        request_id: str | None,
        request_digest: str,
        now: datetime,
    ) -> Receipt:
        if actor.role not in ("manager", "maintainer"):
            raise TaskFlowError(
                "DENIED",
                "only Manager may record a verified replacement",
                target=task.task_id,
                rule="supersede_manager_only",
                alternative="route replacement disposition to Manager",
            )
        check_close_conflicts(
            task,
            result="supersede",
            basis=basis,
            stage=stage,
            round_no=round_no,
            authority=self.authority,
            now=now,
        )
        spec = supersede or SupersedeSpec()
        succ_project = spec.successor_project or task.project
        succ_task = spec.successor_task
        if successor_key is not None:
            succ_project = successor_key[0]
            succ_task = successor_key[1]
        eff_verified = replacement_verified or spec.replacement_verified
        eff_basis = (
            verification_basis
            or spec.verification_basis
            or (basis or "")
        )
        eff_successor_rev = successor_rev if successor_rev is not None else spec.successor_rev
        remaining_after = (
            tuple(remaining) if remaining else tuple(task.obligations)
        )
        successor = self._tasks.get((succ_project, succ_task))
        validate_supersede(
            task,
            successor,
            replacement_verified=eff_verified,
            verification_basis=eff_basis,
            remaining=remaining_after,
            successor_rev=eff_successor_rev,
            tasks=self._tasks,
        )
        assert successor is not None
        edge_id = f"edge:{task.project}:{task.task_id}->{successor.project}:{successor.task_id}:{task.rev + 1}"
        edge = ResponsibilityEdge(
            edge_id=edge_id,
            source_project=task.project,
            source_task=task.task_id,
            successor_project=successor.project,
            successor_task=successor.task_id,
            created_at=now,
            source_result=ResultKind.SUPERSEDED.value,
            remaining=remaining_after,
            last_responsible=actor.subject,
            active=True,
        )
        new_task = copy.deepcopy(task)
        new_task.result = ResultKind.SUPERSEDED.value
        new_task.result_basis = eff_basis
        new_task.rejection_reason = None
        new_task.obligations = ()
        new_task.round_results[task.current_round] = ResultKind.SUPERSEDED.value
        new_task.open = False
        new_task.frozen = False
        new_task.pending_exception = None
        new_task.successor = successor.task_id
        new_task.successor_project = successor.project
        new_task.superseded_by = f"{successor.project}:{successor.task_id}"
        new_task.responsibility_edges.append(edge)
        new_task.next_action = "closed"
        new_task.owner = actor.subject
        new_task.owner_role = "manager"
        new_task.rev = task.rev + 1
        new_task.current_lease = None
        self._finalize_stages_closed(
            new_task, CloseCategory.SUPERSEDED.value, now
        )
        close = build_close_record(
            category=CloseCategory.SUPERSEDED,
            original_result=ResultKind.SUPERSEDED.value,
            last_responsible=actor.subject,
            successor=successor.task_id,
            successor_edge_id=edge_id,
            confirmation_basis=eff_basis,
            confirmation_time=now,
            confirmed_by=actor.subject,
            evidence_refs=tuple(task.evidence_refs),
            closed_at=now,
            close_reason=eff_basis,
            revision=new_task.rev,
        )
        new_task.close = close
        events: list[tuple[tuple[str, str], dict[str, Any]]] = [
            (
                key,
                {
                    "kind": "result_recorded",
                    "at": now,
                    "actor": actor.subject,
                    "request_id": request_id,
                    "revision_before": task.rev,
                    "revision_after": new_task.rev,
                    "detail": {
                        "result": ResultKind.SUPERSEDED.value,
                        "replacement": f"{successor.project}:{successor.task_id}",
                        "verification_basis": eff_basis,
                        "edge_id": edge_id,
                    },
                    "evidence_refs": list(task.evidence_refs),
                },
            ),
            (
                key,
                {
                    "kind": "task_closed",
                    "at": now,
                    "actor": actor.subject,
                    "request_id": request_id,
                    "revision_before": task.rev,
                    "revision_after": new_task.rev,
                    "detail": {
                        "close_category": CloseCategory.SUPERSEDED.value,
                        "original_result": ResultKind.SUPERSEDED.value,
                        "last_responsible": actor.subject,
                        "successor": f"{successor.project}:{successor.task_id}",
                    },
                    "evidence_refs": list(task.evidence_refs),
                },
            ),
        ]
        new_tasks: dict[tuple[str, str], TaskState] = {key: new_task}
        successor_rev_after = successor.rev
        successor_next_owner = successor.owner
        successor_next_action = successor.next_action
        if successor.open and successor.close is None:
            new_successor = copy.deepcopy(successor)
            new_successor.rev = successor.rev + 1
            new_successor.obligations = tuple(
                dict.fromkeys(list(new_successor.obligations) + list(remaining_after))
            )
            new_successor.scope_paths = tuple(
                dict.fromkeys(
                    list(new_successor.scope_paths)
                    + list(task.scope_paths)
                    + list(spec.successor_scope)
                )
            )
            new_successor.responsibility_edges.append(copy.deepcopy(edge))
            new_tasks[(successor.project, successor.task_id)] = new_successor
            successor_rev_after = new_successor.rev
            successor_next_owner = new_successor.owner
            successor_next_action = new_successor.next_action
            events.append(
                (
                    (successor.project, successor.task_id),
                    {
                        "kind": "replacement_referenced",
                        "at": now,
                        "actor": actor.subject,
                        "request_id": request_id,
                        "revision_before": successor.rev,
                        "revision_after": new_successor.rev,
                        "detail": {
                            "edge_id": edge_id,
                            "from": f"{task.project}:{task.task_id}",
                            "remaining": list(remaining_after),
                        },
                        "evidence_refs": list(task.evidence_refs),
                    },
                )
            )
        else:
            out = next(
                (
                    o
                    for o in self._outcomes
                    if o.project == successor.project and o.task_id == successor.task_id
                ),
                None,
            )
            if out is not None:
                successor_next_action = "reference-outcome-only"
        receipt = Receipt(
            operation="Resolve",
            operation_id=self._op_id("Resolve", key),
            project=task.project,
            task_id=task.task_id,
            new_rev=new_task.rev,
            open=False,
            status="superseded",
            result=ResultKind.SUPERSEDED.value,
            close_category=CloseCategory.SUPERSEDED.value,
            closed=True,
            next_owner=None if successor_next_owner is None else successor_next_owner,
            next_action=successor_next_action or "reference-outcome-only",
            successor=successor.task_id,
            successor_rev=successor_rev_after,
            evidence_refs=tuple(task.evidence_refs),
            close=close,
            actor=actor.subject,
            time=now,
            details={
                "edge_id": edge_id,
                "successor_key": [successor.project, successor.task_id],
                "replacement_verified": True,
                "verification_basis": eff_basis,
                "remaining": list(remaining_after),
            },
        )
        return self._finalize_receipt(
            receipt,
            new_tasks,
            events,
            operation="Resolve",
            request_id=request_id,
            request_digest=request_digest,
        )

    def _resolve_abnormal(
        self,
        *,
        task: TaskState,
        key: tuple[str, str],
        actor: Actor,
        basis: str | None,
        remaining: Sequence[str],
        exception: ExceptionSpec | None,
        stage: str | None,
        round_no: int | None,
        request_id: str | None,
        request_digest: str,
        now: datetime,
    ) -> Receipt:
        if actor.role not in ("manager", "maintainer"):
            raise TaskFlowError(
                "DENIED",
                "only Manager may request cancellation or abnormal disposition",
                target=task.task_id,
                rule="abnormal_manager_only",
                alternative="route abnormal disposition to Manager; user confirms per item",
            )
        check_stage_round(task, stage, round_no)
        lease = active_lease(task, self.authority, now)
        factors = abnormal_factors(
            abandon_unfinished=exception.abandon_unfinished if exception else True,
            evidence_conflict=exception.evidence_conflict if exception else False,
            invalid_recipient=exception.invalid_recipient if exception else False,
            valid_execution_right=exception.valid_execution_right if exception else False,
            unknown_history=exception.unknown_history if exception else False,
            remaining=tuple(remaining) if remaining else tuple(task.obligations),
            has_active_lease=lease is not None,
        )
        if not factors:
            factors = ("cancel_requested",)
        if exception is None:
            from datetime import timedelta

            exception = ExceptionSpec(
                reason=basis or "取消任务",
                loss="；".join(str(x) for x in remaining) if remaining else "未完成工作",
                disposition_plan=f"由 {actor.subject} 留存并处置",
                responsible_person=actor.subject,
                evidence_version=task.evidence_version,
                expires_at=now + timedelta(hours=24),
                request_id=f"req:{task.project}:{task.task_id}:{task.rev + 1}",
                items=(),
                rights=(),
                abandon_unfinished=True,
            )
        if not exception.reason.strip() or not exception.loss.strip() or not exception.disposition_plan.strip() or not exception.responsible_person.strip():
            raise TaskFlowError(
                "INPUT_GAP",
                "exception request requires reason, loss, disposition plan and responsible person",
                target=task.task_id,
                rule="exception_request_fields",
                alternative="bind project/task/original result/reason/loss/disposition/responsible/evidence version/rights/revision/expiry/one-time request id",
            )
        if not exception.request_id.strip():
            raise TaskFlowError(
                "INPUT_GAP",
                "exception request requires a one-time request id",
                target=task.task_id,
                rule="exception_request_id_required",
                alternative="generate a fresh one-time request id",
            )
        for existing_task in self._tasks.values():
            for existing_req in existing_task.exception_requests:
                if existing_req.request_id == exception.request_id:
                    raise TaskFlowError(
                        "CONFLICT",
                        f"exception request id already used: {exception.request_id}",
                        target=exception.request_id,
                        rule="exception_request_id_one_time",
                        alternative="use a fresh one-time request id",
                    )
        rights = list(exception.rights)
        if lease is not None:
            rights.append(f"lease:{lease.lease_id}:fence{lease.fence}")
        rights = list(dict.fromkeys(rights))
        spec_eff = replace(exception, rights=tuple(rights))
        new_task = copy.deepcopy(task)
        old_pending = new_task.pending_exception
        if old_pending is not None and old_pending.status == "pending":
            old_pending.status = "superseded"
            old_pending.invalidated_reason = "new_exception_request"
            old_pending.superseded_by = spec_eff.request_id
        new_task.frozen = True
        new_task.result = ResultKind.AWAITING_USER.value
        new_task.next_action = "await-user-confirmation"
        new_task.owner = "manager"
        new_task.owner_role = "manager"
        new_task.current_lease = None
        new_task.rev = task.rev + 1
        new_request = build_exception_request(
            new_task,
            spec_eff,
            revision=new_task.rev,
            now=now,
            abnormal_factors=factors,
            stage=task.stage,
            round_no=task.current_round,
            original_result=task.result,
        )
        new_task.pending_exception = new_request
        new_task.exception_requests.append(new_request)
        if lease is not None:
            self.authority.revoke(lease, reason="abnormal_request_freeze", now=now)
        events = [
            (
                key,
                {
                    "kind": "exception_requested",
                    "at": now,
                    "actor": actor.subject,
                    "request_id": request_id,
                    "revision_before": task.rev,
                    "revision_after": new_task.rev,
                    "detail": {
                        "request_id": new_request.request_id,
                        "reason": new_request.reason,
                        "loss": new_request.loss,
                        "disposition_plan": new_request.disposition_plan,
                        "responsible_person": new_request.responsible_person,
                        "evidence_version": new_request.evidence_version,
                        "rights": list(new_request.rights),
                        "abnormal_factors": list(factors),
                        "items": [i.to_dict() for i in new_request.items],
                        "expires_at": new_request.expires_at.isoformat(),
                    },
                    "evidence_refs": list(task.evidence_refs),
                },
            ),
            (
                key,
                {
                    "kind": "execution_frozen",
                    "at": now,
                    "actor": actor.subject,
                    "request_id": request_id,
                    "revision_before": task.rev,
                    "revision_after": new_task.rev,
                    "detail": {
                        "frozen": True,
                        "revoked_lease": lease.lease_id if lease is not None else None,
                    },
                    "evidence_refs": [],
                },
            ),
        ]
        receipt = Receipt(
            operation="Resolve",
            operation_id=self._op_id("Resolve", key),
            project=task.project,
            task_id=task.task_id,
            new_rev=new_task.rev,
            open=True,
            status="awaiting_user",
            result=ResultKind.AWAITING_USER.value,
            next_owner="user",
            next_action="await-user-confirmation",
            request=new_request,
            evidence_refs=tuple(task.evidence_refs),
            actor=actor.subject,
            time=now,
            details={
                "prompt_text": new_request.prompt_text,
                "abnormal_factors": list(factors),
                "frozen": True,
                "rights": list(new_request.rights),
                "original_result": task.result,
                "request_id": new_request.request_id,
            },
        )
        return self._finalize_receipt(
            receipt,
            {key: new_task},
            events,
            operation="Resolve",
            request_id=request_id,
            request_digest=request_digest,
        )

    # ------------------------------------------------------------------
    # ConfirmClose
    # ------------------------------------------------------------------
    def ConfirmClose(
        self,
        request_id: str,
        decision: str,
        proof: Any,
        *,
        actor: Actor | None = None,
        now: datetime | None = None,
        project: str | None = None,
    ) -> Receipt:
        now = ensure_aware(now) or utcnow()
        found_key: tuple[str, str] | None = None
        for key, task in self._tasks.items():
            if project is not None and key[0] != project:
                continue
            if any(r.request_id == request_id for r in task.exception_requests):
                found_key = key
                break
            if task.pending_exception is not None and task.pending_exception.request_id == request_id:
                found_key = key
                break
        if found_key is None:
            raise TaskFlowError(
                "NOT_FOUND",
                f"exception request {request_id} not found",
                target=request_id,
                rule="exception_request_exists",
                alternative="use the one-time request id from the pending confirmation card",
            )
        task = self._get_task(found_key)
        if actor is not None:
            self._check_actor(actor, task.project)
        found_task_copy = copy.deepcopy(task)
        request = next(
            (r for r in found_task_copy.exception_requests if r.request_id == request_id),
            None,
        )
        if request is None and found_task_copy.pending_exception is not None:
            if found_task_copy.pending_exception.request_id == request_id:
                request = found_task_copy.pending_exception
        if request is None:
            raise TaskFlowError(
                "NOT_FOUND",
                f"exception request {request_id} not found",
                target=request_id,
                rule="exception_request_exists",
            )
        decision_norm = (decision or "").strip().lower()
        if decision_norm in ("no_reply", "no-response", "noreply"):
            decision_norm = "pending"
        request_digest = stable_digest(
            {
                "request_id": request_id,
                "decision": decision_norm,
                "proof": proof.to_dict() if hasattr(proof, "to_dict") else proof,
                "actor": actor.to_dict() if actor is not None else None,
            }
        )
        if request.status == "consumed":
            stored = self._confirm_receipts.get(request_id)
            if stored is not None and decision_norm == "confirm":
                replayed = copy.deepcopy(stored)
                replayed.replayed = True
                return replayed
            if decision_norm == "confirm":
                # Defensive replay: consumption and the confirm receipt are
                # committed atomically.  If the row is somehow missing, still
                # return the durable idempotency receipt instead of mistaking
                # the retry for a conflicting new request.
                fallback = self._idempotency_check(
                    task.project, "ConfirmClose", request_id, request_digest
                )
                if fallback is not None:
                    return fallback
            raise TaskFlowError(
                "CONFLICT",
                "confirmation request was already consumed",
                target=request_id,
                rule="confirmation_single_consumption",
                alternative="query the original request id for the original result",
            )
        if request.status == "rejected" and decision_norm == "reject":
            stored = self._confirm_receipts.get(request_id)
            if stored is not None:
                replayed = copy.deepcopy(stored)
                replayed.replayed = True
                return replayed
        replay = self._idempotency_check(
            task.project, "ConfirmClose", request_id, request_digest
        )
        if replay is not None:
            return replay
        new_task = found_task_copy
        new_request = next(
            (r for r in new_task.exception_requests if r.request_id == request_id),
            None,
        )
        if new_request is None and new_task.pending_exception is not None:
            if new_task.pending_exception.request_id == request_id:
                new_request = new_task.pending_exception
        assert new_request is not None
        evaluation = evaluate_confirmation(
            new_request, decision, proof, task=new_task, now=now
        )
        op_actor = actor.subject if actor is not None else "user"

        if evaluation.outcome == "pending":
            return Receipt(
                operation="ConfirmClose",
                operation_id=self._op_id("ConfirmClose", found_key),
                project=task.project,
                task_id=task.task_id,
                seq=self._seq,
                new_rev=task.rev,
                open=True,
                status="pending",
                result=ResultKind.AWAITING_USER.value,
                next_owner="user",
                next_action="await-user-confirmation",
                request=new_request,
                actor=op_actor,
                time=now,
                details={
                    "reason": evaluation.reason,
                    "consumed": False,
                    "prompt_text": new_request.prompt_text,
                },
            )

        if evaluation.outcome == "resubmit_required":
            if evaluation.expire_request or evaluation.invalidate_request:
                if evaluation.expire_request:
                    new_request.status = "expired"
                    new_request.invalidated_reason = "expired"
                else:
                    new_request.status = "invalidated"
                    new_request.invalidated_reason = evaluation.reason
                if (
                    new_task.pending_exception is not None
                    and new_task.pending_exception.request_id == request_id
                ):
                    new_task.pending_exception = new_request
                new_task.owner = "manager"
                new_task.owner_role = "manager"
                new_task.next_action = (
                    "reapply-exception-request"
                    if evaluation.invalidate_request
                    else "resubmit-exception-request"
                )
                new_task.rev = task.rev + 1
                event_kind = (
                    "exception_invalidated"
                    if evaluation.invalidate_request
                    else "exception_expired"
                )
                events = [
                    (
                        found_key,
                        {
                            "kind": event_kind,
                            "at": now,
                            "actor": op_actor,
                            "request_id": request_id,
                            "revision_before": task.rev,
                            "revision_after": new_task.rev,
                            "detail": {
                                "request_id": request_id,
                                "reason": evaluation.reason,
                                "status": new_request.status,
                            },
                            "evidence_refs": [],
                        },
                    )
                ]
                seqs = self._commit({found_key: new_task}, events)
                self._persist(
                    actor=op_actor,
                    session=actor.session_id if actor is not None else "user",
                )
                return Receipt(
                    operation="ConfirmClose",
                    operation_id=self._op_id("ConfirmClose", found_key),
                    project=task.project,
                    task_id=task.task_id,
                    seq=seqs[-1] if seqs else self._seq,
                    new_rev=new_task.rev,
                    open=True,
                    status="resubmit_required",
                    result=ResultKind.AWAITING_USER.value,
                    next_owner="manager",
                    next_action=new_task.next_action,
                    request=new_request,
                    events=(event_kind,),
                    actor=op_actor,
                    time=now,
                    details={
                        "reason": evaluation.reason,
                        "resubmit_required": True,
                        "consumed": False,
                    },
                )
            return Receipt(
                operation="ConfirmClose",
                operation_id=self._op_id("ConfirmClose", found_key),
                project=task.project,
                task_id=task.task_id,
                seq=self._seq,
                new_rev=task.rev,
                open=True,
                status="resubmit_required",
                result=ResultKind.AWAITING_USER.value,
                next_owner="manager",
                next_action="resubmit-exception-request",
                request=new_request,
                actor=op_actor,
                time=now,
                details={
                    "reason": evaluation.reason,
                    "resubmit_required": True,
                    "consumed": False,
                },
            )

        if evaluation.outcome == "retained":
            if decision_norm == "reject":
                new_request.status = "rejected"
                new_request.decision = "reject"
            else:
                new_request.status = "retained"
                new_request.decision = "mixed_retain"
            new_request.confirmation_records.extend(evaluation.records)
            for item in new_request.items:
                choice = evaluation.item_choices.get(item.item_id)
                if choice:
                    item.confirmed_choice = choice
                    item.confirmation = next(
                        (
                            r
                            for r in evaluation.records
                            if r.item_id == item.item_id
                        ),
                        None,
                    )
            new_request.closed_at = now
            if (
                new_task.pending_exception is not None
                and new_task.pending_exception.request_id == request_id
            ):
                new_task.pending_exception = new_request
            new_task.frozen = False
            restored = new_request.original_result
            if restored in ("awaiting_user", ""):
                restored = ResultKind.IN_PROGRESS.value
            new_task.result = restored
            new_task.next_action = "retained-after-user-decision"
            new_task.owner = new_request.responsible_person or task.owner
            new_task.owner_role = (
                "manager" if new_task.owner == "manager" else (task.owner_role or "worker")
            )
            new_task.rev = task.rev + 1
            events = [
                (
                    found_key,
                    {
                        "kind": "confirmation_recorded",
                        "at": now,
                        "actor": op_actor,
                        "request_id": request_id,
                        "revision_before": task.rev,
                        "revision_after": new_task.rev,
                        "detail": {
                            "request_id": request_id,
                            "decision": new_request.decision,
                            "item_choices": evaluation.item_choices,
                            "records": [r.to_dict() for r in evaluation.records],
                        },
                        "evidence_refs": [],
                    },
                ),
                (
                    found_key,
                    {
                        "kind": "exception_retained",
                        "at": now,
                        "actor": op_actor,
                        "request_id": request_id,
                        "revision_before": task.rev,
                        "revision_after": new_task.rev,
                        "detail": {
                            "request_id": request_id,
                            "reason": evaluation.reason,
                            "responsible_person": new_request.responsible_person,
                            "restored_result": restored,
                        },
                        "evidence_refs": [],
                    },
                ),
            ]
            receipt = Receipt(
                operation="ConfirmClose",
                operation_id=self._op_id("ConfirmClose", found_key),
                project=task.project,
                task_id=task.task_id,
                new_rev=new_task.rev,
                open=True,
                status="retained",
                result=restored,
                next_owner=new_task.owner,
                next_action="retained-after-user-decision",
                request=new_request,
                actor=op_actor,
                time=now,
                details={
                    "reason": evaluation.reason,
                    "decision": new_request.decision,
                    "item_choices": evaluation.item_choices,
                    "consumed": False,
                },
            )
            receipt = self._finalize_receipt(
                receipt,
                {found_key: new_task},
                events,
                operation="ConfirmClose",
                request_id=request_id,
                request_digest=request_digest,
                confirm_receipt_key=request_id,
                persist_actor=op_actor,
                persist_session=actor.session_id if actor is not None else "user",
            )
            return receipt

        # evaluation.outcome == "close" -- consume and close in one transaction
        if new_request.stage and new_request.stage != new_task.stage:
            raise conflict(
                f"stage mismatch: request stage {new_request.stage} != current {new_task.stage}",
                target=request_id,
                rule="stage_mismatch",
                alternative="re-apply the disposition on the current stage",
            )
        if new_request.round != new_task.current_round:
            raise conflict(
                f"round mismatch: request round {new_request.round} != current {new_task.current_round}",
                target=request_id,
                rule="round_mismatch",
                alternative="re-apply the disposition on the current round",
            )
        close_basis = (
            (proof.basis if proof is not None else "")
            or (proof.quote_or_selection if proof is not None else "")
            or new_request.reason
        )
        check_close_conflicts(
            new_task,
            result=ResultKind.ABNORMAL_TERMINATED.value,
            basis=close_basis,
            stage=None,
            round_no=None,
            authority=self.authority,
            now=now,
        )
        if new_request.original_result == ResultKind.ACCEPTED.value and not (
            new_task.result_basis or new_task.evidence_refs
        ):
            raise conflict(
                "accepted task has no basis; cannot close",
                target=task.task_id,
                rule="accepted_without_basis",
                alternative="Manager supplements acceptance basis and evidence",
            )
        unknown_effects = [e for e in new_task.in_flight if e.is_unknown()]
        if unknown_effects:
            raise conflict(
                "unknown external effects remain; even with user consent the close is not executed",
                target=unknown_effects[0].effect_id,
                rule="unknown_external_effect",
                alternative="verify or reconcile in-flight effects, then re-apply the disposition",
                details={"effect_ids": [e.effect_id for e in unknown_effects]},
            )
        if (
            not new_request.has_responsibility_destination
            or not new_request.responsible_person.strip()
            or not new_request.disposition_plan.strip()
        ):
            raise conflict(
                "responsibility has no destination; even with user consent the close is not executed",
                target=task.task_id,
                rule="no_responsibility_destination",
                alternative="name a responsible retention destination or choose retain/transfer",
                details={
                    "responsible_person": new_request.responsible_person,
                    "disposition_plan": new_request.disposition_plan,
                },
            )
        new_request.status = "consumed"
        new_request.consumed = True
        new_request.decision = "confirm"
        new_request.closed_at = now
        new_request.confirmation_records.extend(evaluation.records)
        for item in new_request.items:
            choice = evaluation.item_choices.get(item.item_id)
            if choice:
                item.confirmed_choice = choice
            item.confirmation = next(
                (r for r in evaluation.records if r.item_id == item.item_id), None
            )
        new_task.open = False
        new_task.frozen = False
        new_task.pending_exception = None
        new_task.result = ResultKind.ABNORMAL_TERMINATED.value
        new_task.result_basis = close_basis
        new_task.rejection_reason = None
        new_task.obligations = ()
        new_task.round_results[new_task.current_round] = (
            ResultKind.ABNORMAL_TERMINATED.value
        )
        new_task.rev = task.rev + 1
        new_task.current_lease = None
        self._finalize_stages_closed(
            new_task, CloseCategory.ABNORMAL_USER_CONFIRMED.value, now
        )
        latest_time = max(
            [r.at for r in evaluation.records if r.at is not None], default=now
        )
        confirmed_by = (
            (proof.user_identity if proof is not None else "")
            or (evaluation.records[0].user_identity if evaluation.records else "")
        )
        confirmation_basis = close_basis
        close_reason = (
            f"{new_request.reason}；缺口: {new_request.loss}；"
            f"处置: {new_request.disposition_plan}"
        )
        close = build_close_record(
            category=CloseCategory.ABNORMAL_USER_CONFIRMED,
            original_result=new_request.original_result,
            last_responsible=new_request.responsible_person,
            successor=new_request.successor_task,
            confirmation_basis=confirmation_basis,
            confirmation_time=latest_time,
            confirmed_by=confirmed_by,
            evidence_refs=tuple(new_task.evidence_refs),
            request_id=request_id,
            closed_at=now,
            close_reason=close_reason,
            revision=new_task.rev,
            confirmation_records=evaluation.records,
        )
        new_task.close = close
        new_task.successor = new_request.successor_task
        new_task.next_action = "closed"
        new_task.owner = new_request.responsible_person or task.owner
        new_task.owner_role = (
            "manager" if new_task.owner == "manager" else (task.owner_role or "worker")
        )
        events = [
            (
                found_key,
                {
                    "kind": "confirmation_recorded",
                    "at": now,
                    "actor": op_actor,
                    "request_id": request_id,
                    "revision_before": task.rev,
                    "revision_after": new_task.rev,
                    "detail": {
                        "request_id": request_id,
                        "decision": "confirm",
                        "item_choices": evaluation.item_choices,
                        "records": [r.to_dict() for r in evaluation.records],
                    },
                    "evidence_refs": list(new_task.evidence_refs),
                },
            ),
            (
                found_key,
                {
                    "kind": "result_recorded",
                    "at": now,
                    "actor": op_actor,
                    "request_id": request_id,
                    "revision_before": task.rev,
                    "revision_after": new_task.rev,
                    "detail": {
                        "result": ResultKind.ABNORMAL_TERMINATED.value,
                        "original_result": new_request.original_result,
                        "close_category": CloseCategory.ABNORMAL_USER_CONFIRMED.value,
                    },
                    "evidence_refs": list(new_task.evidence_refs),
                },
            ),
            (
                found_key,
                {
                    "kind": "task_closed",
                    "at": now,
                    "actor": op_actor,
                    "request_id": request_id,
                    "revision_before": task.rev,
                    "revision_after": new_task.rev,
                    "detail": {
                        "close_category": CloseCategory.ABNORMAL_USER_CONFIRMED.value,
                        "original_result": new_request.original_result,
                        "last_responsible": new_request.responsible_person,
                        "request_id": request_id,
                    },
                    "evidence_refs": list(new_task.evidence_refs),
                },
            ),
        ]
        receipt = Receipt(
            operation="ConfirmClose",
            operation_id=self._op_id("ConfirmClose", found_key),
            project=task.project,
            task_id=task.task_id,
            new_rev=new_task.rev,
            open=False,
            status="closed",
            result=ResultKind.ABNORMAL_TERMINATED.value,
            close_category=CloseCategory.ABNORMAL_USER_CONFIRMED.value,
            closed=True,
            next_owner=None,
            next_action="closed",
            evidence_refs=tuple(new_task.evidence_refs),
            close=close,
            request=new_request,
            actor=op_actor,
            time=now,
            details={
                "reason": evaluation.reason,
                "consumed": True,
                "item_choices": evaluation.item_choices,
                "confirmation_records": [r.to_dict() for r in evaluation.records],
                "prompt_text": new_request.prompt_text,
            },
        )
        receipt = self._finalize_receipt(
            receipt,
            {found_key: new_task},
            events,
            operation="ConfirmClose",
            request_id=request_id,
            request_digest=request_digest,
            confirm_receipt_key=request_id,
            persist_actor=op_actor,
            persist_session=actor.session_id if actor is not None else "user",
        )
        return receipt

    # ------------------------------------------------------------------
    # ResumeOpen
    # ------------------------------------------------------------------
    def ResumeOpen(
        self,
        work_id: str,
        revision: str | int,
        dependencies: Sequence[ResumeDependency],
        assignee: str | None,
        inputs: Sequence[Any],
        *,
        source_project: str | None = None,
        actor: Actor | None = None,
        state: str = "pending",
        assignee_authorized: bool = True,
        content: str = "",
        scope: Sequence[str] = (),
        responsibility: str | None = None,
        next_step: str | None = None,
        in_flight: Sequence[ExternalEffect] = (),
        old_lease: Lease | None = None,
        old_events: Sequence[Mapping[str, Any]] = (),
        old_heartbeats: Sequence[HeartbeatRecord] = (),
        temporary_authorizations: Sequence[str] = (),
        abnormal_request: ExceptionRequest | None = None,
        old_confirmation: Any = None,
        mode: str = "resume",
        handoff_completed: bool = False,
        source_task: str | None = None,
        successor_task: str | None = None,
        now: datetime | None = None,
    ) -> ResumeReceipt:
        now = ensure_aware(now) or utcnow()
        if not work_id or revision is None:
            raise TaskFlowError(
                "INPUT_GAP",
                "ResumeOpen requires a business work id and revision",
                target="work_id",
                rule="resume_key_required",
                alternative="provide work_id and revision",
            )
        if source_project is None:
            if actor is not None:
                source_project = actor.project
            else:
                raise TaskFlowError(
                    "INPUT_GAP",
                    "source_project is required for ResumeOpen",
                    target="source_project",
                    rule="source_project_required",
                    alternative="pass source_project or an actor bound to it",
                )
        if actor is not None:
            self._check_actor(actor, source_project)
        dedupe_key = f"{source_project}:{work_id}:{revision}"
        if dedupe_key in self._resume_ledger:
            return replay_resume(copy.deepcopy(self._resume_ledger[dedupe_key]))
        receipt = resume_open(
            work_id,
            revision,
            dependencies,
            assignee,
            inputs,
            source_project=source_project,
            state=state,
            assignee_authorized=assignee_authorized,
            content=content,
            scope=scope,
            responsibility=responsibility,
            next_step=next_step,
            in_flight=in_flight,
            old_lease=old_lease,
            old_events=old_events,
            old_heartbeats=old_heartbeats,
            temporary_authorizations=temporary_authorizations,
            abnormal_request=abnormal_request,
            old_confirmation=old_confirmation,
            mode=mode,
            handoff_completed=handoff_completed,
            source_task=source_task,
            successor_task=successor_task,
            now=now,
        )
        self._resume_ledger[dedupe_key] = copy.deepcopy(receipt)
        self._persist(
            actor=actor.subject if actor is not None else "task-flow",
            session=actor.session_id if actor is not None else "task-flow",
        )
        return receipt

    # ------------------------------------------------------------------
    # RecordSuccessorFailure
    # ------------------------------------------------------------------
    def RecordSuccessorFailure(
        self,
        source_key: tuple[str, str] | str,
        successor_key: tuple[str, str] | str | None = None,
        reason: str = "",
        *,
        actor: Actor | None = None,
        request_id: str | None = None,
        successor_open: bool = True,
        successor_withdrawn: bool = False,
        successor_lost: bool = False,
        now: datetime | None = None,
    ) -> Receipt:
        """Handle a core finding whose closed successor fails to take over.

        The original close is irreversible; prefer keeping the successor open
        and blocked, otherwise create one remedy item per responsibility edge
        for Manager.  The old session never reopens the closed source.
        """
        now = ensure_aware(now) or utcnow()
        if isinstance(source_key, str):
            sp = source_key.split(":", 1)
            source = (sp[0], sp[1])
        else:
            source = (str(source_key[0]), str(source_key[1]))
        task = self._get_task(source)
        self._check_actor(actor, task.project, required=True)
        assert actor is not None
        if task.close is None or task.open:
            raise conflict(
                "successor failure applies only to a task closed with a successor edge",
                target=task.task_id,
                rule="closed_source_required",
                alternative="use rework/transfer steps while the task is open",
            )
        if successor_key is None:
            if task.successor is None:
                raise conflict(
                    "closed task has no successor edge",
                    target=task.task_id,
                    rule="responsibility_edge_missing",
                    alternative="no successor responsibility to fail over",
                )
            succ = (task.successor_project or task.project, task.successor)
        elif isinstance(successor_key, str):
            sp = successor_key.split(":", 1)
            succ = (sp[0], sp[1])
        else:
            succ = (str(successor_key[0]), str(successor_key[1]))
        edge = next(
            (
                e
                for e in task.responsibility_edges
                if e.successor_project == succ[0] and e.successor_task == succ[1]
            ),
            None,
        )
        if edge is None:
            raise conflict(
                "no responsibility edge matches the failed successor",
                target=f"{succ[0]}:{succ[1]}",
                rule="responsibility_edge_missing",
                alternative="record failures only against an existing transfer/supersede edge",
            )
        request_digest = stable_digest(
            {
                "source": list(source),
                "successor": list(succ),
                "reason": reason,
                "successor_open": successor_open,
                "successor_withdrawn": successor_withdrawn,
                "successor_lost": successor_lost,
                "actor": actor.to_dict(),
            }
        )
        replay = self._idempotency_check(
            task.project, "RecordSuccessorFailure", request_id, request_digest
        )
        if replay is not None:
            return replay
        successor_task = self._tasks.get(succ)
        prefer_block = (
            successor_open
            and not successor_withdrawn
            and not successor_lost
            and successor_task is not None
            and successor_task.open
            and successor_task.close is None
        )
        new_task = copy.deepcopy(task)
        new_edge = next(
            (
                e
                for e in new_task.responsibility_edges
                if e.successor_project == succ[0] and e.successor_task == succ[1]
            ),
            None,
        )
        assert new_edge is not None
        new_edge.failure_reason = reason or "successor failure reported"
        new_task.successor_failures.append(
            {
                "reason": reason,
                "at": now,
                "successor": f"{succ[0]}:{succ[1]}",
                "edge_id": new_edge.edge_id,
                "handled": "successor_blocked" if prefer_block else "remedy_created",
            }
        )
        new_task.rev = task.rev + 1
        events: list[tuple[tuple[str, str], dict[str, Any]]] = []
        new_tasks: dict[tuple[str, str], TaskState] = {}
        if prefer_block:
            assert successor_task is not None
            new_successor = copy.deepcopy(successor_task)
            new_successor.rev = successor_task.rev + 1
            new_successor.next_action = "blocked-successor-failure"
            new_successor.successor_failures.append(
                {
                    "reason": reason,
                    "at": now,
                    "from": f"{task.project}:{task.task_id}",
                    "edge_id": new_edge.edge_id,
                }
            )
            new_tasks[succ] = new_successor
            events.append(
                (
                    source,
                    {
                        "kind": "successor_failure_recorded",
                        "at": now,
                        "actor": actor.subject,
                        "request_id": request_id,
                        "revision_before": task.rev,
                        "revision_after": new_task.rev,
                        "detail": {
                            "edge_id": new_edge.edge_id,
                            "reason": reason,
                            "handled": "successor_blocked",
                            "successor": f"{succ[0]}:{succ[1]}",
                            "source_reopened": False,
                        },
                        "evidence_refs": [],
                    },
                )
            )
            events.append(
                (
                    succ,
                    {
                        "kind": "successor_blocked_on_failure",
                        "at": now,
                        "actor": actor.subject,
                        "request_id": request_id,
                        "revision_before": successor_task.rev,
                        "revision_after": new_successor.rev,
                        "detail": {
                            "edge_id": new_edge.edge_id,
                            "reason": reason,
                            "from": f"{task.project}:{task.task_id}",
                        },
                        "evidence_refs": [],
                    },
                )
            )
            new_tasks[source] = new_task
            receipt = Receipt(
                operation="RecordSuccessorFailure",
                operation_id=self._op_id("RecordSuccessorFailure", source),
                project=task.project,
                task_id=task.task_id,
                new_rev=new_task.rev,
                open=False,
                status="successor_blocked",
                result=task.result,
                closed=True,
                next_owner=new_successor.owner,
                next_action="resolve-blocked-successor",
                successor=succ[1],
                successor_rev=new_successor.rev,
                close=new_task.close,
                actor=actor.subject,
                time=now,
                details={
                    "edge_id": new_edge.edge_id,
                    "reason": reason,
                    "handled": "successor_blocked",
                    "warning": f"责任边 {new_edge.edge_id} 承接受阻: {reason}",
                    "old_source_reopen_allowed": False,
                    "source_close_irreversible": True,
                },
            )
            return self._finalize_receipt(
                receipt,
                new_tasks,
                events,
                operation="RecordSuccessorFailure",
                request_id=request_id,
                request_digest=request_digest,
            )
        existing_remedy = next(
            (r for r in new_task.remedy_items if r.edge_id == new_edge.edge_id),
            None,
        )
        if existing_remedy is None:
            remedy = RemedyItem(
                remedy_id=f"remedy:{new_edge.edge_id}",
                project=task.project,
                edge_id=new_edge.edge_id,
                source_task=task.task_id,
                successor_task=new_edge.successor_task,
                reason=reason,
                owner="manager",
                created_at=now,
                warning=f"责任边 {new_edge.edge_id} 承接失败: {reason}",
                status="open",
            )
            new_task.remedy_items.append(remedy)
            remission_event = "remedy_created"
        else:
            remedy = existing_remedy
            remission_event = "remedy_reused"
        new_edge.remedy_id = remedy.remedy_id
        if successor_task is not None and successor_task.open and successor_task.close is None:
            new_successor = copy.deepcopy(successor_task)
            new_successor.rev = successor_task.rev + 1
            new_successor.next_action = "blocked-successor-failure"
            new_successor.successor_failures.append(
                {
                    "reason": reason,
                    "at": now,
                    "from": f"{task.project}:{task.task_id}",
                    "edge_id": new_edge.edge_id,
                    "withdrawn": successor_withdrawn,
                    "lost": successor_lost,
                }
            )
            new_tasks[succ] = new_successor
            events.append(
                (
                    succ,
                    {
                        "kind": "successor_blocked_on_failure",
                        "at": now,
                        "actor": actor.subject,
                        "request_id": request_id,
                        "revision_before": successor_task.rev,
                        "revision_after": new_successor.rev,
                        "detail": {
                            "edge_id": new_edge.edge_id,
                            "reason": reason,
                            "remedy_id": remedy.remedy_id,
                        },
                        "evidence_refs": [],
                    },
                )
            )
        new_tasks[source] = new_task
        events.append(
            (
                source,
                {
                    "kind": "successor_failure_recorded",
                    "at": now,
                    "actor": actor.subject,
                    "request_id": request_id,
                    "revision_before": task.rev,
                    "revision_after": new_task.rev,
                    "detail": {
                        "edge_id": new_edge.edge_id,
                        "reason": reason,
                        "handled": "remedy_created",
                        "remedy_id": remedy.remedy_id,
                        "successor": f"{succ[0]}:{succ[1]}",
                        "source_reopened": False,
                    },
                    "evidence_refs": [],
                },
            )
        )
        events.append(
            (
                source,
                {
                    "kind": remission_event,
                    "at": now,
                    "actor": actor.subject,
                    "request_id": request_id,
                    "revision_before": task.rev,
                    "revision_after": new_task.rev,
                    "detail": {
                        "remedy_id": remedy.remedy_id,
                        "edge_id": new_edge.edge_id,
                        "owner": remedy.owner,
                        "warning": remedy.warning,
                    },
                    "evidence_refs": [],
                },
            )
        )
        receipt = Receipt(
            operation="RecordSuccessorFailure",
            operation_id=self._op_id("RecordSuccessorFailure", source),
            project=task.project,
            task_id=task.task_id,
            new_rev=new_task.rev,
            open=False,
            status="remedy_created" if existing_remedy is None else "remedy_reused",
            result=task.result,
            closed=True,
            next_owner="manager",
            next_action="manager-remedy",
            successor=succ[1],
            successor_rev=new_tasks[succ].rev if succ in new_tasks else (successor_task.rev if successor_task else None),
            close=new_task.close,
            remedy=remedy.to_dict(),
            actor=actor.subject,
            time=now,
            details={
                "edge_id": new_edge.edge_id,
                "reason": reason,
                "handled": "remedy_created",
                "remedy_id": remedy.remedy_id,
                "warning": remedy.warning,
                "old_source_reopen_allowed": False,
                "source_close_irreversible": True,
            },
        )
        return self._finalize_receipt(
            receipt,
            new_tasks,
            events,
            operation="RecordSuccessorFailure",
            request_id=request_id,
            request_digest=request_digest,
        )

    # ------------------------------------------------------------------
    # Terminal validation / heartbeat helper
    # ------------------------------------------------------------------
    def validate_terminal_state(
        self,
        task: TaskState | tuple[str, str] | str,
        *,
        task_id: str | None = None,
        now: datetime | None = None,
        heartbeats: Sequence[HeartbeatRecord] = (),
    ):
        snapshot = self._resolve_task_arg(task, task_id)
        return _validate_terminal_state(
            snapshot,
            authority=self.authority,
            now=now,
            heartbeats=heartbeats,
            tasks=self._tasks,
        )

    def heartbeat(self, heartbeat: HeartbeatRecord) -> bool:
        recorder = getattr(self.authority, "record_heartbeat", None)
        if callable(recorder):
            recorder(heartbeat)
            return True
        return False

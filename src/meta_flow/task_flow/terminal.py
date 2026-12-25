"""Terminal-state validation.

A legal terminal state has: open=False, a complete close record, no current
valid lease (historical leases and old heartbeats are legal and do not trigger
timeout), legal stage statuses and consistent review verdicts.

The R5-P2-T001 clue: a review stage carrying ``status='passed'`` is illegal.
Review outcomes belong in the stage ``verdict`` (PASS / PASS_WITH_RISK) while
the stage status is ``completed``.  Both sides (legal terminal state and the
illegal S2 status=passed sample) are covered in
tests/test_task_flow_terminal.py.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .models import (
    LEGACY_ILLEGAL_STAGE_STATUSES,
    LEGAL_STAGE_STATUSES,
    PASS_VERDICTS,
    TERMINAL_STAGE_STATUSES,
    CloseCategory,
    HeartbeatRecord,
    ResultKind,
    TaskState,
    ensure_aware,
    is_expired,
    utcnow,
)
from .ports import LeaseAuthorityPort

CLOSE_CATEGORIES: frozenset[str] = frozenset(c.value for c in CloseCategory)


@dataclass(frozen=True)
class TerminalViolation:
    code: str
    message: str
    target: str
    rule: str
    severity: str = "error"
    stage_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "target": self.target,
            "object": self.target,
            "rule": self.rule,
            "severity": self.severity,
            "stage_id": self.stage_id,
        }


@dataclass
class TerminalValidation:
    project: str
    task_id: str
    ok: bool
    terminal: bool
    violations: tuple[TerminalViolation, ...] = ()
    warnings: tuple[str, ...] = ()
    checks: tuple[str, ...] = ()
    ignored_heartbeats: tuple[HeartbeatRecord, ...] = ()
    active_lease_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "project": self.project,
            "task_id": self.task_id,
            "ok": self.ok,
            "terminal": self.terminal,
            "violations": [v.to_dict() for v in self.violations],
            "warnings": list(self.warnings),
            "checks": list(self.checks),
            "ignored_heartbeats": [h.to_dict() for h in self.ignored_heartbeats],
            "active_lease_id": self.active_lease_id,
        }


def validate_terminal_state(
    task: TaskState,
    *,
    authority: LeaseAuthorityPort | None = None,
    now: datetime | None = None,
    heartbeats: Sequence[HeartbeatRecord] = (),
    tasks: Mapping[tuple[str, str], TaskState] | None = None,
    successor_task: TaskState | None = None,
) -> TerminalValidation:
    now = ensure_aware(now) or utcnow()
    violations: list[TerminalViolation] = []
    checks: list[str] = []
    ignored_hb: list[HeartbeatRecord] = []
    active_lease_id: str | None = None

    def violate(
        code: str,
        message: str,
        *,
        target: str,
        rule: str,
        stage_id: str | None = None,
        severity: str = "error",
    ) -> None:
        violations.append(
            TerminalViolation(
                code=code,
                message=message,
                target=target,
                rule=rule,
                severity=severity,
                stage_id=stage_id,
            )
        )

    terminal = (not task.open) and task.close is not None
    if task.open:
        violate(
            "NOT_TERMINAL",
            "task is still open; terminal validation requires a closed task",
            target=task.task_id,
            rule="terminal_required",
        )
    if task.open and task.close is not None:
        violate(
            "OPEN_WITH_CLOSE_RECORD",
            "task is open but already has a close record",
            target=task.task_id,
            rule="result_close_separation",
        )
    if not task.open and task.close is None:
        violate(
            "CLOSED_WITHOUT_CLOSE_RECORD",
            "task is closed without a close record",
            target=task.task_id,
            rule="close_record_required",
        )
    if task.open and task.close is None:
        checks.append("open_flag_consistent")

    # --- stage statuses / verdicts ------------------------------------
    closed_category = task.close.category if task.close is not None else None
    closed_result = task.close.original_result if task.close is not None else task.result
    for stage in task.stages:
        if stage.status not in LEGAL_STAGE_STATUSES:
            if stage.status in LEGACY_ILLEGAL_STAGE_STATUSES:
                message = (
                    f"illegal stage status {stage.status!r} on {stage.stage_id}: "
                    "review outcome belongs in stage.verdict (PASS|PASS_WITH_RISK) "
                    "and the stage status must be completed"
                )
            else:
                message = (
                    f"illegal stage status {stage.status!r} on {stage.stage_id}; "
                    "allowed: " + ", ".join(sorted(LEGAL_STAGE_STATUSES))
                )
            violate(
                "ILLEGAL_STAGE_STATUS",
                message,
                target=f"stage:{stage.stage_id}",
                rule="stage_status_allowed",
                stage_id=stage.stage_id,
            )
            continue
        if not task.open and stage.status not in TERMINAL_STAGE_STATUSES:
            violate(
                "STAGE_NOT_TERMINAL",
                f"closed task still has non-terminal stage {stage.stage_id} ({stage.status})",
                target=f"stage:{stage.stage_id}",
                rule="closed_task_stages_terminal",
                stage_id=stage.stage_id,
            )
        if stage.kind == "review":
            if stage.status == "completed":
                if stage.verdict is None:
                    violate(
                        "REVIEW_VERDICT_MISSING",
                        f"completed review stage {stage.stage_id} has no verdict",
                        target=f"stage:{stage.stage_id}",
                        rule="review_verdict_required",
                        stage_id=stage.stage_id,
                    )
                elif stage.verdict not in PASS_VERDICTS:
                    if closed_category in (
                        CloseCategory.ACCEPTED.value,
                        CloseCategory.TRANSFERRED.value,
                        CloseCategory.SUPERSEDED.value,
                    ) or closed_result == ResultKind.ACCEPTED.value:
                        violate(
                            "CONFLICTING_REVIEW_VERDICT",
                            f"closed accepted task has review verdict {stage.verdict!r} on {stage.stage_id}",
                            target=f"stage:{stage.stage_id}",
                            rule="accepted_requires_pass_review",
                            stage_id=stage.stage_id,
                        )
                elif stage.verdict in PASS_VERDICTS:
                    checks.append(f"review_pass:{stage.stage_id}")

    # --- result / close consistency -----------------------------------
    close = task.close
    if close is not None:
        if close.category not in CLOSE_CATEGORIES:
            violate(
                "INVALID_CLOSE_CATEGORY",
                f"unknown close category {close.category!r}",
                target=task.task_id,
                rule="close_category_known",
            )
        if not close.original_result or not close.last_responsible:
            violate(
                "CLOSE_FIELDS_MISSING",
                "close record requires original result and last responsible subject",
                target=task.task_id,
                rule="close_record_fields",
            )
        else:
            checks.append("close_record_complete")
        if close.category == CloseCategory.ACCEPTED.value:
            if task.result != ResultKind.ACCEPTED.value:
                violate(
                    "CLOSE_RESULT_CONFLICT",
                    f"accepted close record conflicts with task result {task.result!r}",
                    target=task.task_id,
                    rule="close_result_consistent",
                )
            if not (
                close.confirmation_basis
                or task.result_basis
                or close.evidence_refs
            ):
                violate(
                    "ACCEPTED_WITHOUT_BASIS",
                    "accepted task has no basis or evidence; cannot close",
                    target=task.task_id,
                    rule="accepted_without_basis",
                )
        if close.category == CloseCategory.FINAL_REJECTED.value:
            if task.result != ResultKind.REJECTED_FINAL.value:
                violate(
                    "CLOSE_RESULT_CONFLICT",
                    f"final rejection close conflicts with task result {task.result!r}",
                    target=task.task_id,
                    rule="close_result_consistent",
                )
            if task.obligations:
                violate(
                    "FINAL_REJECT_WITH_OBLIGATIONS",
                    "final rejection still carries remaining obligations",
                    target=task.task_id,
                    rule="final_reject_no_obligation",
                )
        if close.category in (
            CloseCategory.TRANSFERRED.value,
            CloseCategory.SUPERSEDED.value,
        ):
            if not close.successor:
                violate(
                    "SUCCESSOR_EDGE_MISSING",
                    "transfer/supersede close requires a successor edge",
                    target=task.task_id,
                    rule="successor_edge_recorded",
                )
            else:
                succ_key = (task.successor_project or task.project, close.successor)
                resolved_succ: TaskState | None = successor_task
                if resolved_succ is None and tasks is not None:
                    resolved_succ = tasks.get(succ_key)
                if resolved_succ is None and tasks is None and successor_task is None:
                    checks.append("successor_edge_recorded")
                if resolved_succ is not None:
                    if resolved_succ.key() == task.key():
                        violate(
                            "SUCCESSOR_SELF_REFERENCE",
                            "successor must differ from source task",
                            target=task.task_id,
                            rule="successor_differs",
                        )
                    elif close.category == CloseCategory.TRANSFERRED.value and (
                        resolved_succ.close is not None or not resolved_succ.open
                    ):
                        if not task.remedy_items:
                            violate(
                                "SUCCESSOR_INVALID",
                                "transferred successor is closed without remedy item",
                                target=f"{resolved_succ.project}:{resolved_succ.task_id}",
                                rule="successor_open_or_remedy",
                            )
                    else:
                        checks.append("successor_edge_recorded")
                elif not task.remedy_items:
                    violate(
                        "SUCCESSOR_MISSING",
                        "successor referenced by close record does not exist",
                        target=close.successor,
                        rule="successor_exists",
                    )
        if close.category == CloseCategory.ABNORMAL_USER_CONFIRMED.value:
            if (
                not close.confirmation_basis
                or close.confirmation_time is None
                or not close.confirmed_by
                or not close.confirmation_records
            ):
                violate(
                    "CONFIRMATION_MISSING",
                    "abnormal close requires per-item user confirmation records",
                    target=task.task_id,
                    rule="abnormal_confirmation_required",
                )
            else:
                checks.append("abnormal_confirmation_recorded")

    if not task.open and task.result == ResultKind.REWORK.value:
        violate(
            "REWORK_CLOSED",
            "rejection pending rework must stay open",
            target=task.task_id,
            rule="rework_stays_open",
        )
    if task.open and task.result in (
        ResultKind.REJECTED_FINAL.value,
        ResultKind.TRANSFERRED.value,
        ResultKind.SUPERSEDED.value,
        ResultKind.ABNORMAL_TERMINATED.value,
        ResultKind.CANCELLED.value,
    ):
        violate(
            "CLOSED_RESULT_BUT_OPEN",
            f"terminal result {task.result!r} while task is still open",
            target=task.task_id,
            rule="result_close_consistent",
        )
    if task.result == ResultKind.ACCEPTED.value and task.close is not None:
        if not (task.result_basis or close.confirmation_basis or close.evidence_refs):
            violate(
                "ACCEPTED_WITHOUT_BASIS",
                "accepted task has no basis or evidence; cannot close",
                target=task.task_id,
                rule="accepted_without_basis",
            )

    # same-round mutually exclusive results
    if task.round_results:
        current_round_result = task.round_results.get(task.current_round)
        if current_round_result is not None and task.close is not None:
            if current_round_result not in (
                task.result,
                close.original_result,
            ) and not (
                current_round_result == ResultKind.ACCEPTED.value
                and task.result == ResultKind.ACCEPTED.value
            ):
                violate(
                    "SAME_ROUND_CONFLICTING_RESULTS",
                    f"round {task.current_round} holds conflicting results: "
                    f"{current_round_result} vs {task.result}",
                    target=task.task_id,
                    rule="same_round_results_exclusive",
                )

    # --- current lease (historical leases / old heartbeats are legal) --
    lease_checked = False
    if authority is not None:
        current = authority.current_lease(task.key(), now=now)
        if current is not None:
            check = authority.validate_current(
                current,
                task_key=task.key(),
                stage=current.stage,
                round=current.round,
                now=now,
            )
            if check.valid:
                active_lease_id = current.lease_id
                violate(
                    "ACTIVE_LEASE",
                    "closed task still has a current valid lease",
                    target=current.lease_id,
                    rule="closed_no_active_lease",
                )
            elif check.status in ("expired", "revoked", "historical"):
                checks.append("no_active_lease")
            else:
                active_lease_id = current.lease_id
                violate(
                    "ACTIVE_LEASE",
                    f"current lease uncertain ({check.status})",
                    target=current.lease_id,
                    rule="closed_no_active_lease",
                )
        else:
            checks.append("no_active_lease")
        lease_checked = True
    elif task.current_lease is not None:
        lease = task.current_lease
        if not lease.revoked and not (
            lease.expires_at is not None and is_expired(lease.expires_at, now)
        ):
            active_lease_id = lease.lease_id
            violate(
                "ACTIVE_LEASE",
                "closed task still has a current valid lease",
                target=lease.lease_id,
                rule="closed_no_active_lease",
            )
        else:
            checks.append("no_active_lease")
        lease_checked = True
    if not lease_checked:
        checks.append("no_active_lease")

    for hb in heartbeats or ():
        if hb.project != task.project or hb.task_id != task.task_id:
            continue
        if authority is not None:
            current_hb = authority.is_heartbeat_current(hb, task_key=task.key(), now=now)
        else:
            current_hb = (
                active_lease_id is not None
                and task.current_lease is not None
                and task.current_lease.lease_id == active_lease_id
                and hb.fence == task.current_lease.fence
                and hb.session_id == task.current_lease.session_id
            )
        if current_hb:
            violate(
                "ACTIVE_HEARTBEAT",
                "closed task still has a current heartbeat",
                target=hb.session_id or str(hb.fence),
                rule="closed_no_current_heartbeat",
            )
        else:
            ignored_hb.append(hb)
            checks.append(f"old_heartbeat_ignored:{hb.session_id or hb.fence}")

    ok = len(violations) == 0 and terminal
    return TerminalValidation(
        project=task.project,
        task_id=task.task_id,
        ok=ok,
        terminal=terminal,
        violations=tuple(violations),
        warnings=tuple(v.message for v in violations),
        checks=tuple(checks),
        ignored_heartbeats=tuple(ignored_hb),
        active_lease_id=active_lease_id,
    )

"""Resolve helpers: result/close separation, close conflicts, transfer and
supersede validation, review independence and third-rework escalation.

Resolve results and task closure are separate events.  Normal close is
appended in the same transaction as a satisfying result; rejection pending
rework stays open with a new round/lease; final rejection requires formal
disposition basis and no remaining obligation; transfer locks both revisions;
abnormal/cancel paths become an open waiting-for-user request handled by
ConfirmClose.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from .errors import TaskFlowError
from .models import (
    Actor,
    CloseCategory,
    CloseRecord,
    Lease,
    ResultKind,
    StageStatus,
    SubmissionRecord,
    TaskState,
    ensure_aware,
    utcnow,
)
from .paths import path_matches
from .ports import LeaseAuthorityPort

RESOLUTION_RESULTS: frozenset[str] = frozenset(
    {
        "accept",
        "rework",
        "review_pass",
        "review_rework",
        "final_reject",
        "transfer",
        "supersede",
        "abnormal_request",
        "cancel",
    }
)

RESULT_TO_KIND: dict[str, str] = {
    "accept": ResultKind.ACCEPTED.value,
    "rework": ResultKind.REWORK.value,
    "review_rework": ResultKind.REWORK.value,
    "final_reject": ResultKind.REJECTED_FINAL.value,
    "transfer": ResultKind.TRANSFERRED.value,
    "supersede": ResultKind.SUPERSEDED.value,
    "abnormal_request": ResultKind.AWAITING_USER.value,
    "cancel": ResultKind.AWAITING_USER.value,
}


def active_lease(
    task: TaskState,
    authority: LeaseAuthorityPort | None,
    now: datetime,
) -> Lease | None:
    if authority is not None:
        current = authority.current_lease(task.key(), now=now)
        if current is not None:
            if current.revoked:
                return None
            if current.expires_at is not None:
                from .models import is_expired

                if is_expired(current.expires_at, now):
                    return None
            return current
        return None
    lease = task.current_lease
    if lease is None or lease.revoked:
        return None
    from .models import is_expired

    if lease.expires_at is not None and is_expired(lease.expires_at, now):
        return None
    return lease


def conflict(
    message: str,
    *,
    target: str,
    rule: str,
    alternative: str = "",
    details: Mapping[str, Any] | None = None,
    code: str = "CONFLICT",
) -> TaskFlowError:
    return TaskFlowError(
        code,
        message,
        target=target,
        rule=rule,
        alternative=alternative,
        remediation=alternative,
        details=dict(details or {}),
    )


def check_close_conflicts(
    task: TaskState,
    *,
    result: str,
    basis: str | None = None,
    stage: str | None = None,
    round_no: int | None = None,
    authority: LeaseAuthorityPort | None = None,
    now: datetime | None = None,
    allow_prior_same_accept: bool = False,
) -> None:
    """Shared conflict checks for closing/accepting (SPEC-R5-TASK).

    - closing with a current valid lease -> CONFLICT
    - accepted without basis -> CONFLICT
    - stage mismatch -> CONFLICT
    - same-round mutually exclusive results coexisting -> CONFLICT
    """
    now = ensure_aware(now) or utcnow()
    kind = RESULT_TO_KIND.get(result, result)
    if stage is not None:
        current_stage = task.stage
        if stage != current_stage:
            raise conflict(
                f"stage mismatch: {stage} != current {current_stage}",
                target=stage,
                rule="stage_mismatch",
                alternative=f"resolve on current stage {current_stage}",
                details={"stage": stage, "current_stage": current_stage},
            )
        if task.stages and task.stage_state(stage) is None:
            raise conflict(
                f"unknown stage {stage}",
                target=stage,
                rule="stage_exists",
                alternative="stages: " + ", ".join(s.stage_id for s in task.stages),
            )
    if round_no is not None and round_no != task.current_round:
        raise conflict(
            f"round mismatch: {round_no} != current {task.current_round}",
            target=task.task_id,
            rule="round_mismatch",
            alternative=f"resolve on current round {task.current_round}",
            details={"round": round_no, "current_round": task.current_round},
        )

    lease = active_lease(task, authority, now)
    if lease is not None:
        raise conflict(
            "cannot close a task that still has a current valid lease",
            target=lease.lease_id,
            rule="close_with_active_lease",
            alternative="yield/revoke the lease first, then re-check the final disposition",
            details={"lease_id": lease.lease_id, "fence": lease.fence, "owner": lease.owner},
        )

    existing_round_result = task.round_results.get(task.current_round)
    if kind == ResultKind.ACCEPTED.value:
        if not (basis or task.result_basis):
            raise conflict(
                "accepted result requires a basis (evidence/review basis)",
                target=task.task_id,
                rule="accepted_without_basis",
                alternative="record acceptance basis and evidence before closing",
            )
    if existing_round_result is not None:
        if existing_round_result == kind:
            if not (kind == ResultKind.ACCEPTED.value and allow_prior_same_accept):
                if kind == ResultKind.ABNORMAL_TERMINATED.value:
                    pass
                else:
                    raise conflict(
                        f"result {kind} already recorded for round {task.current_round}",
                        target=task.task_id,
                        rule="duplicate_result_same_round",
                        alternative="re-read the task; do not record mutually exclusive results in the same round",
                        details={"existing": existing_round_result, "result": kind},
                    )
        else:
            raise conflict(
                f"mutually exclusive results coexist in round {task.current_round}: "
                f"{existing_round_result} vs {kind}",
                target=task.task_id,
                rule="same_round_conflicting_results",
                alternative="re-read the round result; open a new round via rework if more work is needed",
                details={"existing": existing_round_result, "result": kind},
            )
    if task.result == ResultKind.ACCEPTED.value and kind == ResultKind.ACCEPTED.value:
        if not (basis or task.result_basis):
            raise conflict(
                "accepted task has no basis; cannot close",
                target=task.task_id,
                rule="accepted_without_basis",
                alternative="Manager supplements acceptance basis and evidence",
            )


def review_satisfied(task: TaskState) -> tuple[bool, str]:
    review_stages = [s for s in task.stages if s.kind == "review"]
    sub = task.current_submission()
    if sub and task.review_waiver == sub.submission_id and not sub.withdrawn:
        return True, "explicit user waiver (no independent verdict)"
    if sub and sub.owner_role == "designer":
        if (not review_stages or task.review_mode != "independent"
                or not sub.review_claimed_by or not sub.review_claimed_session
                or any(s.round != task.current_round for s in review_stages)
                or any(s.owner == sub.review_claimed_by or s.session_id == sub.review_claimed_session
                       for s in task.submissions)):
            return False, "Designer submission requires independent review for this round"
    if review_stages:
        for stage in review_stages:
            if stage.status != StageStatus.COMPLETED.value:
                return (
                    False,
                    f"review stage {stage.stage_id} not completed (status={stage.status})",
                )
            if stage.verdict not in ("PASS", "PASS_WITH_RISK"):
                return (
                    False,
                    f"review stage {stage.stage_id} verdict is {stage.verdict!r}, expected PASS|PASS_WITH_RISK",
                )
        return True, "review passed"
    if task.review_required:
        if task.review_mode == "manager":
            return True, "manager review"
        return False, "review required but no review stage declared"
    return True, "review not required"


def validate_reviewer_independence(
    actor: Actor,
    task: TaskState,
    submission: SubmissionRecord,
) -> None:
    if actor.project != task.project:
        raise TaskFlowError(
            "DENIED",
            "cross-project review denied",
            target=submission.submission_id,
            rule="project_isolation",
            alternative=f"use an actor bound to {task.project}",
        )
    if not actor.authorized:
        raise TaskFlowError(
            "DENIED",
            "reviewer is not authorized",
            target=submission.submission_id,
            rule="actor_authorized",
        )
    if task.review_mode == "manager" and submission.owner_role != "designer":
        if actor.role not in ("manager", "maintainer"):
            raise TaskFlowError(
                "DENIED",
                "manager review mode requires the manager as reviewer",
                target=submission.submission_id,
                rule="review_role",
                alternative="route the review to Manager",
            )
        return
    if actor.role not in ("reviewer", "worker", "maintainer"):
        raise TaskFlowError(
            "DENIED",
            f"role {actor.role!r} cannot perform independent review",
            target=submission.submission_id,
            rule="review_role",
            alternative="assign an independent reviewer/worker session",
        )
    if not actor.subject.strip() or actor.subject == submission.owner or any(
        actor.subject == previous.owner for previous in task.submissions
    ):
        raise TaskFlowError(
            "DENIED",
            "reviewer is the implementer (same owner)",
            target=submission.submission_id,
            rule="review_independent_owner",
            alternative="assign a reviewer with a different owner",
            details={"owner": submission.owner},
        )
    if not actor.session_id or not submission.session_id:
        raise TaskFlowError(
            "DENIED",
            "review requires a distinct session id",
            target=submission.submission_id,
            rule="review_independent_session",
            alternative="open a new session for the independent reviewer",
        )
    if actor.session_id == submission.session_id or any(
        actor.session_id == previous.session_id for previous in task.submissions
    ):
        raise TaskFlowError(
            "DENIED",
            "reviewer used the implementer's session (/clear is not a new session)",
            target=submission.submission_id,
            rule="review_independent_session",
            alternative="open a new session for the independent reviewer",
            details={"session_id": actor.session_id},
        )


def check_stage_round(task: TaskState, stage: str | None, round_no: int | None) -> None:
    if stage is not None:
        if task.stage_state(stage) is None and task.stages:
            raise conflict(
                f"unknown stage {stage}",
                target=stage,
                rule="stage_exists",
                alternative="stages: " + ", ".join(s.stage_id for s in task.stages),
            )
        if stage != task.stage:
            raise conflict(
                f"stage mismatch: {stage} != current {task.stage}",
                target=stage,
                rule="stage_mismatch",
                alternative=f"resolve on current stage {task.stage}",
            )
    if round_no is not None and round_no != task.current_round:
        raise conflict(
            f"round mismatch: {round_no} != current {task.current_round}",
            target=task.task_id,
            rule="round_mismatch",
            alternative=f"resolve on current round {task.current_round}",
        )


def _scope_covers(successor_scopes: Sequence[str], source_scope: str) -> bool:
    if not source_scope:
        return True
    for scope in successor_scopes:
        if scope in (".", "**") or scope == source_scope:
            return True
        if any(c in scope for c in "*?["):
            probe = source_scope.rstrip("/")
            probe = probe.replace("/**", "").replace("/*", "") or "."
            if probe != "." and path_matches(probe, scope):
                return True
            if probe == "." and scope in (".", "**"):
                return True
        else:
            base = source_scope.rstrip("/")
            if base.startswith(scope.rstrip("/") + "/") or scope.rstrip("/").startswith(base + "/"):
                return True
            if base == scope.rstrip("/"):
                return True
    return False


def validate_transfer(
    task: TaskState,
    successor: TaskState | None,
    *,
    successor_rev: int | None,
    recipient: str,
    recipient_confirmed: bool,
    recipient_authorized: bool,
    recipient_confirmation: str,
    scope_complete: bool,
    successor_scope: Sequence[str],
    tasks: Mapping[tuple[str, str], TaskState],
) -> None:
    if successor is None:
        raise conflict(
            "successor task does not exist",
            target="successor",
            rule="successor_exists",
            alternative="create/identify a valid successor task; source remains open",
        )
    if successor.key() == task.key():
        raise conflict(
            "successor must differ from source task",
            target="successor",
            rule="successor_differs",
            alternative="choose a different successor task",
        )
    if successor.close is not None or not successor.open:
        raise conflict(
            "successor task is not open",
            target=f"{successor.project}:{successor.task_id}",
            rule="successor_open",
            alternative="choose an open successor; source remains open",
        )
    if has_successor_cycle(task.key(), successor.key(), tasks):
        raise conflict(
            "transfer would create a successor cycle",
            target=f"{successor.project}:{successor.task_id}",
            rule="successor_acyclic",
            alternative="choose a successor outside the responsibility chain",
        )
    if not recipient.strip():
        raise conflict(
            "recipient is required for transfer",
            target="recipient",
            rule="recipient_required",
            alternative="name the receiving owner",
        )
    if not recipient_authorized:
        raise conflict(
            "recipient is not authorized",
            target=recipient,
            rule="recipient_authorized",
            alternative="authorize the recipient; source remains open",
        )
    if not recipient_confirmed:
        raise conflict(
            "recipient has not explicitly accepted responsibility",
            target=recipient,
            rule="recipient_confirmed",
            alternative="obtain explicit recipient confirmation; source remains open",
        )
    if not recipient_confirmation.strip():
        raise conflict(
            "recipient confirmation basis/quote is required",
            target=recipient,
            rule="recipient_confirmation_basis",
            alternative="record the recipient's explicit acceptance",
        )
    if not scope_complete:
        raise conflict(
            "transfer scope is incomplete",
            target=task.task_id,
            rule="transfer_scope_complete",
            alternative="include the full remaining scope before transfer",
        )
    eff_successor_scope = tuple(successor_scope) or tuple(successor.scope_paths)
    for src_scope in task.scope_paths:
        if not _scope_covers(eff_successor_scope, src_scope):
            raise conflict(
                f"successor scope does not cover source scope {src_scope}",
                target=f"{successor.project}:{successor.task_id}",
                rule="transfer_scope_complete",
                alternative="extend successor scope to cover all source scope",
                details={"source_scope": src_scope, "successor_scope": list(eff_successor_scope)},
            )
    if successor_rev is not None and successor_rev != successor.rev:
        raise TaskFlowError(
            "STALE",
            "successor revision changed; re-read before transfer",
            target=f"{successor.project}:{successor.task_id}",
            rule="expected_successor_revision",
            alternative=f"re-read successor and retry with revision {successor.rev}",
            details={"expected": successor_rev, "current": successor.rev},
        )
    if successor_rev is None:
        raise TaskFlowError(
            "CONFLICT",
            "transfer must lock both revisions (successor_rev required)",
            target=f"{successor.project}:{successor.task_id}",
            rule="transfer_locks_both_revisions",
            alternative="provide successor_rev from the read successor",
        )


def has_successor_cycle(
    source_key: tuple[str, str],
    successor_key: tuple[str, str],
    tasks: Mapping[tuple[str, str], TaskState],
) -> bool:
    if source_key == successor_key:
        return True
    seen: set[tuple[str, str]] = set()
    stack: list[tuple[str, str]] = [successor_key]
    while stack:
        key = stack.pop()
        if key == source_key:
            return True
        if key in seen:
            continue
        seen.add(key)
        task = tasks.get(key)
        if task is None:
            continue
        if task.successor:
            succ_key = (task.successor_project or task.project, task.successor)
            stack.append(succ_key)
        for edge in task.responsibility_edges:
            if edge.active:
                stack.append((edge.successor_project, edge.successor_task))
    return False


def validate_supersede(
    task: TaskState,
    successor: TaskState | None,
    *,
    replacement_verified: bool,
    verification_basis: str,
    remaining: Sequence[str],
    successor_rev: int | None,
    tasks: Mapping[tuple[str, str], TaskState],
) -> None:
    if not replacement_verified or not verification_basis.strip():
        raise conflict(
            "replacement is not verified; source stays open and blocks exit",
            target=task.task_id,
            rule="replacement_unverified",
            alternative="provide verification basis/evidence for the replacement",
        )
    if successor is None:
        raise conflict(
            "verified replacement target does not exist",
            target="successor",
            rule="successor_exists",
            alternative="identify the verified replacement target",
        )
    if successor.key() == task.key():
        raise conflict(
            "replacement must differ from source task",
            target="successor",
            rule="successor_differs",
            alternative="choose a different replacement task",
        )
    if has_successor_cycle(task.key(), successor.key(), tasks):
        raise conflict(
            "replacement would create a successor cycle",
            target=f"{successor.project}:{successor.task_id}",
            rule="successor_acyclic",
            alternative="choose a replacement outside the responsibility chain",
        )
    if successor_rev is not None and successor_rev != successor.rev:
        raise TaskFlowError(
            "STALE",
            "successor revision changed; re-read before supersede",
            target=f"{successor.project}:{successor.task_id}",
            rule="expected_successor_revision",
            alternative=f"re-read successor and retry with revision {successor.rev}",
        )
    if remaining and (successor.close is not None or not successor.open):
        raise conflict(
            "remaining obligations require an open successor",
            target=f"{successor.project}:{successor.task_id}",
            rule="remaining_needs_open_successor",
            alternative="keep successor open to inherit remaining obligations",
        )


def build_close_record(
    *,
    category: CloseCategory,
    original_result: str,
    last_responsible: str,
    successor: str | None = None,
    successor_edge_id: str | None = None,
    confirmation_basis: str | None = None,
    confirmation_time: datetime | None = None,
    confirmed_by: str | None = None,
    evidence_refs: Sequence[str] = (),
    request_id: str | None = None,
    closed_at: datetime | None = None,
    close_reason: str | None = None,
    revision: int = 0,
    confirmation_records: Sequence[Any] = (),
) -> CloseRecord:
    return CloseRecord(
        category=category.value,
        original_result=original_result,
        last_responsible=last_responsible,
        successor=successor,
        successor_edge_id=successor_edge_id,
        confirmation_basis=confirmation_basis,
        confirmation_time=confirmation_time,
        confirmed_by=confirmed_by,
        evidence_refs=tuple(evidence_refs),
        request_id=request_id,
        closed_at=closed_at,
        close_reason=close_reason,
        revision=revision,
        confirmation_records=tuple(confirmation_records),
    )


def abnormal_factors(
    *,
    abandon_unfinished: bool,
    evidence_conflict: bool,
    invalid_recipient: bool,
    valid_execution_right: bool,
    unknown_history: bool,
    remaining: Sequence[str],
    has_active_lease: bool,
) -> tuple[str, ...]:
    factors: list[str] = []
    if abandon_unfinished or remaining:
        factors.append("abandon_unfinished")
    if evidence_conflict:
        factors.append("evidence_conflict")
    if invalid_recipient:
        factors.append("invalid_recipient")
    if valid_execution_right or has_active_lease:
        factors.append("valid_execution_right")
    if unknown_history:
        factors.append("unknown_history")
    return tuple(factors)


def escalation_required(task: TaskState) -> bool:
    """Third NEEDS_REWORK stops the automatic loop and escalates.

    Rounds: initial round 0; first rework opens round 1 (rework_count=1),
    second opens round 2 (rework_count=2); the third rejection escalates.
    """
    return task.rework_count >= 2

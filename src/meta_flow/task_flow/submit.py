"""Submit / Withdraw helpers.

Submit freezes the scope, file list and this round's submission and atomically
returns execution rights.  Duplicate submissions return the original receipt;
a different payload on the same lease is refused (同键异参拒绝).

Withdraw is only allowed by the original submitter while downstream has never
processed the submission (no review claim / acceptance / rejection), using an
expected revision condition.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .errors import BlockingReason, TaskFlowError
from .models import (
    Actor,
    EvidenceRef,
    RequiredInput,
    SubmissionRecord,
    SubmittedFile,
    TaskState,
    ensure_aware,
    stable_digest,
    utcnow,
)
from .paths import classify_proposed_writes, effective_allowed_scopes


@dataclass
class SubmissionBuild:
    submission: SubmissionRecord
    evidence: tuple[EvidenceRef, ...]
    input_ids: tuple[str, ...]
    unchanged: tuple[str, ...]
    scope_digest: str
    read_only_paths: tuple[str, ...]
    request_digest: str


def _input_gap(item: RequiredInput, reason: str, code: str, stage_id: str) -> tuple[Any, BlockingReason]:
    from .models import InputGap

    gap = InputGap(
        input_id=item.input_id,
        kind=item.kind,
        code=code,
        reason=reason,
        supplement_owner=item.supplement_owner,
        reverify_method=item.reverify_method,
        read_path=item.read_path,
        affected_steps=(stage_id,),
    )
    reason_obj = BlockingReason(
        code="INPUT_GAP",
        message=f"required input {item.input_id} gap: {reason}",
        target=item.input_id,
        rule=code.lower(),
        alternative=item.reverify_method,
        remediation=f"由 {item.supplement_owner} 补齐输入 {item.input_id} 后重新提交",
        details={
            "input_id": item.input_id,
            "gap_code": code,
            "supplement_owner": item.supplement_owner,
            "reverify_method": item.reverify_method,
            "affected_steps": [stage_id],
        },
    )
    return gap, reason_obj


def normalize_submit_inputs(
    inputs: Sequence[str | RequiredInput],
    *,
    stage_id: str,
    max_brief_bytes: int = 4096,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return (input_ids, read_only_paths) or raise INPUT_GAP."""
    ids: list[str] = []
    read_only_paths: list[str] = []
    gaps: list[Any] = []
    reasons: list[BlockingReason] = []
    for item in inputs or ():
        if isinstance(item, RequiredInput):
            if item.is_brief():
                brief = item.brief
                if brief is None and item.summary:
                    if len(item.summary.encode("utf-8")) > min(item.brief_max_bytes, max_brief_bytes):
                        gap, reason = _input_gap(item, "brief exceeds budget", "BRIEF_OVER_BUDGET", stage_id)
                        gaps.append(gap)
                        reasons.append(reason)
                        continue
                elif brief is None:
                    gap, reason = _input_gap(item, "controlled brief missing", "INPUT_BRIEF_MISSING", stage_id)
                    gaps.append(gap)
                    reasons.append(reason)
                    continue
                else:
                    if brief.full_contract_copy:
                        gap, reason = _input_gap(item, "full contract copy refused", "BRIEF_FULL_COPY_DENIED", stage_id)
                        gaps.append(gap)
                        reasons.append(reason)
                        continue
                    if brief.byte_length() > min(brief.max_bytes, max_brief_bytes, item.brief_max_bytes):
                        gap, reason = _input_gap(item, "brief exceeds budget", "BRIEF_OVER_BUDGET", stage_id)
                        gaps.append(gap)
                        reasons.append(reason)
                        continue
                ids.append(item.input_id)
                continue
            if item.required and (not item.available or not item.read_path):
                code = "INPUT_UNAVAILABLE" if not item.available else "INPUT_READ_PATH_MISSING"
                gap, reason = _input_gap(
                    item,
                    "required input unavailable" if not item.available else "required input has no approved read-only path",
                    code,
                    stage_id,
                )
                gaps.append(gap)
                reasons.append(reason)
                continue
            if item.context_kind == "prerequisite_outcome" and item.required:
                if not item.prerequisite_result:
                    gap, reason = _input_gap(
                        item,
                        "prerequisite outcome conclusion missing; do not infer result from missing history",
                        "PREREQUISITE_OUTCOME_MISSING",
                        stage_id,
                    )
                    gaps.append(gap)
                    reasons.append(reason)
                    continue
                if item.applicability in ("unknown", "unproven", "unverified"):
                    gap, reason = _input_gap(
                        item,
                        "prerequisite outcome applicability unverified",
                        "PREREQUISITE_APPLICABILITY_UNVERIFIED",
                        stage_id,
                    )
                    gaps.append(gap)
                    reasons.append(reason)
                    continue
            ids.append(item.input_id)
            if item.read_path:
                read_only_paths.append(item.read_path)
        else:
            ids.append(str(item))
    if reasons:
        raise TaskFlowError(
            "INPUT_GAP",
            "submission inputs have gaps",
            target=stage_id,
            rule="required_inputs_complete",
            alternative="manager supplements missing inputs; only dependent step is blocked",
            remediation="补齐所列输入后重新 Preflight/Submit",
            blocking_reasons=reasons,
            details={"input_gaps": [g.to_dict() for g in gaps]},
        )
    # de-duplicate input IDs preserving order
    seen: set[str] = set()
    unique_ids: list[str] = []
    for i in ids:
        if i not in seen:
            seen.add(i)
            unique_ids.append(i)
    return tuple(unique_ids), tuple(read_only_paths)


def validate_submit_evidence(evidence: Sequence[EvidenceRef]) -> tuple[EvidenceRef, ...]:
    if not evidence:
        raise TaskFlowError(
            "MISSING",
            "submission requires at least one verified evidence reference",
            target="evidence",
            rule="evidence_required",
            alternative="attach local evidence via ArtifactStore and reference its logical ID + digest",
        )
    out: list[EvidenceRef] = []
    seen: dict[str, str] = {}
    for ev in evidence:
        if not isinstance(ev, EvidenceRef):
            raise TaskFlowError(
                "MISSING",
                "evidence must be EvidenceRef objects",
                target="evidence",
                rule="evidence_shape",
                alternative="use EvidenceRef(evidence_id, digest, size, verified=True)",
            )
        if not ev.is_valid():
            raise TaskFlowError(
                "MISSING",
                f"evidence {ev.evidence_id} is not verified or missing digest",
                target=ev.evidence_id,
                rule="evidence_verified_required",
                alternative="repair or re-fetch evidence, then reference the verified object",
                details={"evidence": ev.to_dict()},
            )
        if ev.evidence_id in seen and seen[ev.evidence_id] != ev.digest:
            raise TaskFlowError(
                "CONFLICT",
                f"same evidence id with different digest: {ev.evidence_id}",
                target=ev.evidence_id,
                rule="evidence_identity_consistent",
                alternative="assign a new evidence ID for different bytes",
            )
        seen[ev.evidence_id] = ev.digest
        out.append(ev)
    return tuple(out)


def build_submission(
    task: TaskState,
    *,
    lease_owner: str,
    lease_owner_role: str,
    lease_session_id: str,
    lease_host: str,
    lease_fence: int,
    stage_id: str,
    round_no: int,
    revision_before: int,
    inputs: Sequence[str | RequiredInput],
    evidence: Sequence[EvidenceRef],
    proposed_writes: Sequence[Any] = (),
    handoff: dict | None = None,
    round_registrations: Sequence[str] = (),
    request_id: str | None,
    submission_id: str,
    submitted_at: datetime | None = None,
    policy_max_brief_bytes: int = 4096,
) -> SubmissionBuild:
    now = ensure_aware(submitted_at) or utcnow()
    input_ids, read_only_paths = normalize_submit_inputs(
        inputs, stage_id=stage_id, max_brief_bytes=policy_max_brief_bytes
    )
    validated_evidence = validate_submit_evidence(evidence)
    allowed_scopes = effective_allowed_scopes(task, stage_id)
    stage = task.stage_state(stage_id)
    if stage:
        read_only_paths = (*read_only_paths, *stage.read_paths)
    stage_kind = stage.kind if stage is not None else "implement"
    classification = classify_proposed_writes(
        task,
        stage_id,
        round_no,
        proposed_writes,
        handoff=handoff,
        allowed_scopes=allowed_scopes,
        read_only_paths=read_only_paths,
        round_registrations=round_registrations,
        stage_kind=stage_kind,
    )
    if classification.denied_count:
        reasons = classification.blocking_reasons()
        raise TaskFlowError(
            "DENIED",
            "proposed writes violate scope or ownership rules",
            target=stage_id,
            rule="file_scope_and_ownership",
            alternative="adjust proposed writes to task scope and owned files, then resubmit",
            remediation="移除越界/他任务/未登记文件或补齐对应归属证据",
            blocking_reasons=reasons,
            details={
                "denied": [
                    d.to_dict() for d in classification.decisions if not d.allowed
                ],
            },
        )
    submitted_files = tuple(
        SubmittedFile(
            path=c.path,
            workspace_path=c.workspace_path,
            change=c.change,
            origin_round=c.origin_round,
            current_round=c.current_round,
            digest=c.digest,
            previous_digest=c.previous_digest,
            tracked=c.tracked,
            scope=c.scope,
            first_created_scope=c.first_created_scope,
        )
        for c in classification.changes
    )
    request_digest = stable_digest(
        {
            "project": task.project,
            "task": task.task_id,
            "stage": stage_id,
            "round": round_no,
            "inputs": list(input_ids),
            "evidence": [e.to_dict() for e in validated_evidence],
            "files": [f.to_dict() for f in submitted_files],
            "scope_digest": classification.scope_digest,
        }
    )
    submission = SubmissionRecord(
        submission_id=submission_id,
        project=task.project,
        task_id=task.task_id,
        stage=stage_id,
        round=round_no,
        owner=lease_owner,
        owner_role=lease_owner_role,
        session_id=lease_session_id,
        host=lease_host,
        lease_fence=lease_fence,
        scope_digest=classification.scope_digest,
        revision_before=revision_before,
        revision=revision_before + 1,
        submitted_at=now,
        inputs=input_ids,
        evidence=validated_evidence,
        files=submitted_files,
        unchanged=classification.unchanged,
        request_id=request_id,
        request_digest=request_digest,
    )
    return SubmissionBuild(
        submission=submission,
        evidence=validated_evidence,
        input_ids=input_ids,
        unchanged=classification.unchanged,
        scope_digest=classification.scope_digest,
        read_only_paths=read_only_paths,
        request_digest=request_digest,
    )


def ensure_withdrawable(
    task: TaskState,
    submission: SubmissionRecord,
    *,
    actor: Actor,
    expected_rev: int,
    now: datetime,
) -> None:
    if submission.withdrawn:
        raise TaskFlowError(
            "CONFLICT",
            "submission was already withdrawn",
            target=submission.submission_id,
            rule="withdraw_once",
            alternative="submit a new revision under a new lease",
        )
    if actor.project != task.project:
        raise TaskFlowError(
            "DENIED",
            "cross-project withdrawal denied",
            target=submission.submission_id,
            rule="project_isolation",
            alternative=f"use an actor bound to {task.project}",
        )
    if (actor.subject != submission.owner or actor.role != submission.owner_role
            or actor.session_id != submission.session_id or actor.host != submission.host):
        raise TaskFlowError(
            "DENIED",
            "only the original submitter/session may withdraw",
            target=submission.submission_id,
            rule="withdraw_original_submitter",
            alternative="the original submitter must withdraw; reviewers cannot modify implementation",
            details={"submission_owner": submission.owner, "actor": actor.subject},
        )
    if task.close is not None or not task.open:
        raise TaskFlowError(
            "TASK_CLOSED",
            "closed task cannot withdraw",
            target=task.task_id,
            rule="closed_rejects_commands",
        )
    if task.pending_exception is not None and task.pending_exception.status == "pending":
        raise TaskFlowError(
            "CONFLICT",
            "submission is frozen under an abnormal close request",
            target=task.task_id,
            rule="exception_confirmation_freeze",
        )
    if task.result not in ("submitted",):
        raise TaskFlowError(
            "CONFLICT",
            f"submission already processed; current result is {task.result}",
            target=submission.submission_id,
            rule="withdraw_before_downstream",
            alternative="rework or new revision via Manager",
        )
    if submission.review_claimed_by or submission.review_claimed_session or submission.review_claimed_at:
        raise TaskFlowError(
            "CONFLICT",
            "downstream review already claimed this submission; withdrawal refused",
            target=submission.submission_id,
            rule="withdraw_before_downstream",
            alternative="use rework resolution instead of withdrawal",
            details={"claimed_by": submission.review_claimed_by},
        )
    if task.current_round != submission.round:
        raise TaskFlowError(
            "CONFLICT",
            "withdraw only applies to the current pending round",
            target=submission.submission_id,
            rule="withdraw_current_round",
            alternative="the pending submission is from an older round",
        )
    if expected_rev != task.rev:
        raise TaskFlowError(
            "STALE",
            "task revision changed; re-read before withdrawing",
            target=task.task_id,
            rule="expected_revision",
            alternative=f"re-read task and retry with revision {task.rev}",
            details={"expected": expected_rev, "current": task.rev},
        )
    if submission.revision > task.rev:
        raise TaskFlowError(
            "CONFLICT",
            "submission revision is ahead of task revision",
            target=submission.submission_id,
            rule="withdraw_revision_consistent",
        )


def withdrawn_task_reopen_action(task: TaskState, submission: SubmissionRecord) -> dict[str, Any]:
    return {
        "round": task.current_round,
        "stage": task.stage,
        "owner": submission.owner,
        "owner_role": submission.owner_role,
        "next_action": "re-acquire-new-lease-and-modify",
        "result": "in_progress",
    }

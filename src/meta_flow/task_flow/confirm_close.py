"""Exception close request and per-item user confirmation (ConfirmClose).

Abnormal close must be confirmed explicitly per item by the authorized user.
No reply, refusal, timeout, invalid credential, wrong user, changed business
inputs, stale revision, active lease, unknown external effects or missing
responsibility destination all keep the task open.  Consumption and close are
written in the same transaction; duplicate identical requests return the
original result and never consume twice.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .errors import TaskFlowError
from .models import (
    ConfirmationProof,
    ConfirmationRecord,
    ExceptionItem,
    ExceptionRequest,
    ExceptionSpec,
    TaskState,
    ensure_aware,
    is_expired,
    utcnow,
)

TERMINATION_CHOICES: frozenset[str] = frozenset(
    {"confirm_abandon", "confirm_terminate", "confirm_close", "confirm"}
)

OPTION_LABELS: dict[str, str] = {
    "confirm_abandon": "确认放弃本项",
    "confirm_terminate": "确认终止本项",
    "confirm_close": "确认关闭",
    "confirm": "确认",
    "retain_rework": "保留返工",
    "retain": "保留",
    "transfer": "改为转交",
    "reject": "拒绝",
}


def _label(option: str) -> str:
    return OPTION_LABELS.get(option, option)


def build_prompt_text(spec: ExceptionSpec, items: Sequence[ExceptionItem]) -> str:
    if spec.prompt_text:
        return spec.prompt_text
    parts: list[str] = []
    for item in items:
        impact = f"{item.impact}" if item.impact else spec.loss
        options = " / ".join(_label(opt) for opt in item.options)
        parts.append(
            f"{item.description}，{impact}。由 {spec.responsible_person} 负责处置。"
            f"选择：{options}"
        )
    return " ".join(parts)


def build_exception_request(
    task: TaskState,
    spec: ExceptionSpec,
    *,
    revision: int,
    now: datetime,
    abnormal_factors: Sequence[str] = (),
    stage: str | None = None,
    round_no: int | None = None,
    original_result: str | None = None,
) -> ExceptionRequest:
    now = ensure_aware(now) or utcnow()
    items: list[ExceptionItem] = []
    if spec.items:
        for item_spec in spec.items:
            items.append(
                ExceptionItem(
                    item_id=item_spec.item_id,
                    description=item_spec.description,
                    impact=item_spec.impact,
                    options=tuple(item_spec.options),
                    default_action=item_spec.default_action,
                )
            )
    else:
        items.append(
            ExceptionItem(
                item_id="item-1",
                description=spec.reason,
                impact=spec.loss,
                options=("confirm_abandon", "retain_rework", "transfer"),
                default_action="retain_rework",
            )
        )
    expires = ensure_aware(spec.expires_at)
    assert expires is not None
    request = ExceptionRequest(
        request_id=spec.request_id,
        project=task.project,
        task_id=task.task_id,
        original_result=original_result if original_result is not None else task.result,
        reason=spec.reason,
        loss=spec.loss,
        disposition_plan=spec.disposition_plan,
        responsible_person=spec.responsible_person,
        evidence_version=spec.evidence_version or task.evidence_version,
        rights=tuple(spec.rights),
        revision=revision,
        expires_at=expires,
        created_at=now,
        items=items,
        stage=stage or task.stage,
        round=task.current_round if round_no is None else round_no,
        task_rev_at_create=revision,
        business_digest=task.business_digest(),
        authorized_user=spec.authorized_user,
        disposition_revision=spec.disposition_revision or f"rev-{revision}",
        has_responsibility_destination=spec.has_responsibility_destination,
        abnormal_factors=tuple(abnormal_factors),
        prompt_text="",
        status="pending",
        successor_task=spec.successor_task,
    )
    request.prompt_text = build_prompt_text(spec, request.items)
    return request


@dataclass
class ConfirmationEvaluation:
    outcome: str  # close|retained|pending|resubmit_required
    reason: str = ""
    records: list[ConfirmationRecord] = field(default_factory=list)
    item_choices: dict[str, str] = field(default_factory=dict)
    expire_request: bool = False
    invalidate_request: bool = False
    details: dict[str, Any] = field(default_factory=dict)


def _deny(message: str, *, target: str, rule: str, alternative: str, details: dict[str, Any] | None = None) -> TaskFlowError:
    return TaskFlowError(
        "DENIED",
        message,
        target=target,
        rule=rule,
        alternative=alternative,
        remediation=alternative,
        details=details or {},
    )


def _check_identity(
    request: ExceptionRequest,
    identity: str,
    *,
    target: str,
) -> None:
    if not identity:
        return
    if request.authorized_user and identity != request.authorized_user:
        raise _deny(
            "confirmation user is not the authorized user",
            target=target,
            rule="confirmation_user_authorized",
            alternative=f"only authorized user {request.authorized_user} may confirm or reject",
            details={"actual": identity, "authorized": request.authorized_user},
        )


def _termination_choice_for(item: ExceptionItem, requested: str) -> str | None:
    if requested in item.options:
        return requested
    if requested in TERMINATION_CHOICES:
        for candidate in ("confirm_abandon", "confirm_terminate", "confirm_close", "confirm"):
            if candidate in item.options:
                return candidate
    if requested == "confirm":
        for candidate in item.options:
            if candidate in TERMINATION_CHOICES:
                return candidate
    return None


def evaluate_confirmation(
    request: ExceptionRequest,
    decision: str,
    proof: ConfirmationProof | None,
    *,
    task: TaskState,
    now: datetime | None = None,
) -> ConfirmationEvaluation:
    now = ensure_aware(now) or utcnow()
    decision_norm = (decision or "").strip().lower()
    if decision_norm in ("no_reply", "no-response", "noreply"):
        decision_norm = "pending"
    if decision_norm not in ("confirm", "reject", "pending", "timeout"):
        raise TaskFlowError(
            "INPUT_GAP",
            f"unsupported confirmation decision: {decision!r}",
            target=request.request_id,
            rule="confirmation_decision",
            alternative="use confirm / reject / pending / timeout",
        )
    if request.status == "consumed":
        raise TaskFlowError(
            "CONFLICT",
            "confirmation request was already consumed",
            target=request.request_id,
            rule="confirmation_single_consumption",
            alternative="query the original request id for the original result",
        )
    if request.status != "pending":
        return ConfirmationEvaluation(
            outcome="resubmit_required",
            reason=f"request_status_{request.status}",
            details={"status": request.status},
        )
    if is_expired(request.expires_at, now):
        return ConfirmationEvaluation(
            outcome="resubmit_required",
            reason="expired",
            expire_request=True,
            details={"expires_at": request.expires_at.isoformat()},
        )
    if request.revision != task.rev:
        return ConfirmationEvaluation(
            outcome="resubmit_required",
            reason="business_inputs_changed",
            invalidate_request=True,
            details={"request_revision": request.revision, "task_revision": task.rev},
        )
    if request.business_digest != task.business_digest():
        return ConfirmationEvaluation(
            outcome="resubmit_required",
            reason="business_inputs_changed",
            invalidate_request=True,
        )
    if request.evidence_version != task.evidence_version:
        return ConfirmationEvaluation(
            outcome="resubmit_required",
            reason="business_inputs_changed",
            invalidate_request=True,
        )
    if decision_norm == "pending":
        return ConfirmationEvaluation(
            outcome="pending",
            reason="awaiting_user_confirmation",
        )
    if decision_norm == "timeout":
        return ConfirmationEvaluation(
            outcome="resubmit_required",
            reason="timeout",
            expire_request=True,
        )

    if proof is None:
        return ConfirmationEvaluation(
            outcome="resubmit_required",
            reason="proof_incomplete",
        )
    if not proof.credential_valid:
        return ConfirmationEvaluation(
            outcome="resubmit_required",
            reason="credential_invalid",
        )

    items = list(request.items)
    item_by_id = {item.item_id: item for item in items}
    decisions_by_item: dict[str, Any] = {}
    for item_decision in proof.items:
        if item_decision.item_id not in item_by_id:
            raise _deny(
                f"unknown confirmation item: {item_decision.item_id}",
                target=item_decision.item_id,
                rule="confirmation_item_exists",
                alternative="confirm only items listed in the request",
            )
        if item_decision.item_id in decisions_by_item:
            raise TaskFlowError(
                "INPUT_GAP",
                f"duplicate confirmation for item {item_decision.item_id}",
                target=item_decision.item_id,
                rule="item_confirmation_unique",
                alternative="provide exactly one decision per item",
            )
        decisions_by_item[item_decision.item_id] = item_decision

    if decision_norm == "reject":
        records: list[ConfirmationRecord] = []
        for item in items:
            item_decision = decisions_by_item.get(item.item_id)
            if item_decision is not None:
                identity = item_decision.user_identity or proof.user_identity
                quote = item_decision.quote_or_selection or proof.quote_or_selection
                at = item_decision.at or proof.at
                basis = item_decision.basis or proof.basis
                credential_ok = item_decision.credential_valid and proof.credential_valid
            else:
                identity = proof.user_identity
                quote = proof.quote_or_selection
                at = proof.at
                basis = proof.basis
                credential_ok = proof.credential_valid
            _check_identity(request, identity, target=item.item_id)
            if not credential_ok:
                return ConfirmationEvaluation(
                    outcome="resubmit_required", reason="credential_invalid"
                )
            if not identity or not quote.strip() or at is None or not basis.strip():
                return ConfirmationEvaluation(
                    outcome="resubmit_required", reason="proof_incomplete"
                )
            records.append(
                ConfirmationRecord(
                    item_id=item.item_id,
                    user_identity=identity,
                    decision="reject",
                    quote_or_selection=quote.strip(),
                    at=ensure_aware(at),
                    basis=basis.strip(),
                    credential_ref=proof.credential_ref,
                    request_id=request.request_id,
                    recorded_at=now,
                )
            )
        return ConfirmationEvaluation(
            outcome="retained",
            reason="user_rejected",
            records=records,
            item_choices={item.item_id: "reject" for item in items},
        )

    # decision_norm == "confirm"
    records = []
    choices: dict[str, str] = {}
    missing: list[str] = []
    for item in items:
        item_decision = decisions_by_item.get(item.item_id)
        if item_decision is None and len(items) == 1:
            top_choice = proof.decision.strip().lower() if proof.decision else "confirm"
            identity = proof.user_identity
            quote = proof.quote_or_selection
            at = proof.at
            basis = proof.basis
            credential_ok = proof.credential_valid
        elif item_decision is not None:
            top_choice = item_decision.decision.strip().lower()
            identity = item_decision.user_identity or proof.user_identity
            quote = item_decision.quote_or_selection or proof.quote_or_selection
            at = item_decision.at or proof.at
            basis = item_decision.basis or proof.basis
            credential_ok = item_decision.credential_valid and proof.credential_valid
        else:
            missing.append(item.item_id)
            continue
        _check_identity(request, identity, target=item.item_id)
        if not credential_ok:
            return ConfirmationEvaluation(
                outcome="resubmit_required", reason="credential_invalid"
            )
        if not identity or not quote.strip() or at is None or not basis.strip():
            return ConfirmationEvaluation(
                outcome="resubmit_required", reason="proof_incomplete"
            )
        choice = _termination_choice_for(item, top_choice)
        if choice is None:
            if top_choice in item.options:
                choice = top_choice
            else:
                return ConfirmationEvaluation(
                    outcome="resubmit_required",
                    reason="invalid_choice",
                    details={"item_id": item.item_id, "choice": top_choice},
                )
        if choice not in item.options:
            return ConfirmationEvaluation(
                outcome="resubmit_required",
                reason="invalid_choice",
                details={"item_id": item.item_id, "choice": choice},
            )
        choices[item.item_id] = choice
        records.append(
            ConfirmationRecord(
                item_id=item.item_id,
                user_identity=identity,
                decision=choice,
                quote_or_selection=quote.strip(),
                at=ensure_aware(at),
                basis=basis.strip(),
                credential_ref=proof.credential_ref,
                request_id=request.request_id,
                recorded_at=now,
            )
        )
    if missing:
        return ConfirmationEvaluation(
            outcome="pending",
            reason="items_not_individually_confirmed",
            details={"missing_items": missing},
        )
    if all(choice in TERMINATION_CHOICES for choice in choices.values()):
        return ConfirmationEvaluation(
            outcome="close",
            reason="all_items_confirmed_abandon",
            records=records,
            item_choices=choices,
        )
    return ConfirmationEvaluation(
        outcome="retained",
        reason="user_selected_retain_or_transfer",
        records=records,
        item_choices=choices,
    )

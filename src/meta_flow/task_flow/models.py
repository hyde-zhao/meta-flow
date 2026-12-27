"""Data model for TaskFlow (SPEC-R5-TASK / SP-04).

The model keeps the task *processing result* separate from the *open/closed
flag* and from the close record.  Unaccepted and accepted are transient
states; only the close record terminates a task.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import UTC, datetime
from enum import Enum, StrEnum
from pathlib import Path
from typing import Any


def utcnow() -> datetime:
    return datetime.now(UTC)


def ensure_aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def is_expired(expires_at: datetime | None, now: datetime) -> bool:
    if expires_at is None:
        return False
    exp = ensure_aware(expires_at)
    cur = ensure_aware(now)
    assert exp is not None and cur is not None
    return cur > exp


def jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, datetime):
        return ensure_aware(value).isoformat() if value.tzinfo else value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: jsonable(getattr(value, f.name)) for f in fields(value)
                if not (f.metadata.get("omit_default") and getattr(value, f.name) == f.default)}
    if isinstance(value, Mapping):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [jsonable(v) for v in value]
    if isinstance(value, Path):
        return str(value)
    return str(value)


def canonical_json(value: Any) -> str:
    return json.dumps(jsonable(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def stable_digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


class ResultKind(StrEnum):
    """Processing result of a task.  Does not by itself mean closed."""

    IN_PROGRESS = "in_progress"
    SUBMITTED = "submitted"
    REWORK = "rework"
    ACCEPTED = "accepted"
    REJECTED_FINAL = "rejected_final"
    TRANSFERRED = "transferred"
    SUPERSEDED = "superseded"
    ABNORMAL_TERMINATED = "abnormal_terminated"
    AWAITING_USER = "awaiting_user"
    ESCALATED = "escalated"
    CANCELLED = "cancelled"


class CloseCategory(StrEnum):
    ACCEPTED = "accepted"
    FINAL_REJECTED = "final_rejected"
    TRANSFERRED = "transferred"
    SUPERSEDED = "superseded"
    ABNORMAL_USER_CONFIRMED = "abnormal_user_confirmed"


class StageStatus(StrEnum):
    """Pipeline stage lifecycle.

    ``passed`` is deliberately absent: a review outcome is recorded in the
    stage ``verdict`` (PASS / PASS_WITH_RISK / NEEDS_REWORK) while the stage
    itself is ``completed``.  Terminal validation therefore flags a stage
    whose status is ``passed`` (the R5-P2-T001 S2 clue).
    """

    PLANNED = "planned"
    READY = "ready"
    IN_PROGRESS = "in_progress"
    SUBMITTED = "submitted"
    COMPLETED = "completed"
    REJECTED = "rejected"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"


LEGAL_STAGE_STATUSES: frozenset[str] = frozenset(s.value for s in StageStatus)
LEGACY_ILLEGAL_STAGE_STATUSES: frozenset[str] = frozenset({"passed", "done", "approved"})
TERMINAL_STAGE_STATUSES: frozenset[str] = frozenset(
    {StageStatus.COMPLETED.value, StageStatus.REJECTED.value, StageStatus.CANCELLED.value}
)
PASS_VERDICTS: frozenset[str] = frozenset({"PASS", "PASS_WITH_RISK"})
ALL_VERDICTS: frozenset[str] = frozenset({"PASS", "PASS_WITH_RISK", "NEEDS_REWORK", "BLOCKED"})


@dataclass(frozen=True)
class Actor:
    project: str
    subject: str
    role: str = "worker"
    session_id: str = ""
    host: str = ""
    internal_audit: bool = False
    authorized: bool = True

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class EvidenceRef:
    evidence_id: str
    digest: str = ""
    size: int | None = None
    media: str = ""
    verified: bool = True
    verified_at: datetime | None = None
    alias: str | None = None

    def is_valid(self) -> bool:
        return (
            bool(self.evidence_id)
            and bool(self.digest)
            and (self.size is None or self.size >= 0)
            and self.verified
        )

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class Lease:
    lease_id: str
    project: str
    task_id: str
    stage: str
    round: int
    owner: str
    owner_role: str = "worker"
    host: str = ""
    session_id: str = ""
    fence: int = 0
    scope_digest: str = ""
    issued_at: datetime | None = None
    expires_at: datetime | None = None
    revoked: bool = False
    revoked_reason: str | None = None

    def key(self) -> tuple[str, str]:
        return (self.project, self.task_id)

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class LeaseCheck:
    valid: bool
    current: bool = False
    status: str = "valid"
    reason: str = ""
    fence: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class HeartbeatRecord:
    project: str
    task_id: str
    stage: str
    round: int
    owner: str
    session_id: str
    fence: int
    at: datetime
    state: str = "working"

    def key(self) -> tuple[str, str]:
        return (self.project, self.task_id)

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class PacketBrief:
    """Controlled summary of a DP/SPEC/MFP brief for a worker packet.

    MFP-0150: workers must not read the contract baseline directly; the
    manager supplies a budget-limited summary in the task packet.  A full
    copy of the contract text is refused.
    """

    summary: str
    source_ref: str = ""
    digest: str = ""
    max_bytes: int = 4096
    full_contract_copy: bool = False

    def byte_length(self) -> int:
        return len(self.summary.encode("utf-8"))

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class RequiredInput:
    """A required input/read item for a stage.

    ``read_path`` is an approved read-only path.  Read-only never grants
    write.  Every item is listed individually so a single missing input only
    blocks the step that needs it and reports input ID, supplement owner and
    the re-verification method.
    """

    input_id: str
    kind: str = "input"  # fixture|assertion_baseline|dependency|spec|decision|prerequisite_outcome|context|brief|input
    read_path: str | None = None
    available: bool = True
    version: str | None = None
    summary: str | None = None
    summary_source_ref: str | None = None
    brief: PacketBrief | None = None
    brief_max_bytes: int = 4096
    supplement_owner: str = "manager"
    reverify_method: str = "补齐后由负责人按当前门重新验证"
    required: bool = True
    context_kind: str | None = None  # project|target|requirement|roadmap|decision|responsibility|action|prerequisite_outcome
    prerequisite_result: str | None = None
    applicability: str | None = None
    relevance: str | None = None
    evidence_refs: tuple[str, ...] = ()

    def is_brief(self) -> bool:
        return self.kind == "brief" or self.brief is not None

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class ReadGrant:
    input_id: str
    kind: str
    path: str | None
    read_only: bool = True
    approved: bool = True
    summary_included: bool = False
    summary_bytes: int = 0
    source_ref: str | None = None
    version: str | None = None
    context_kind: str | None = None
    prerequisite_result: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class InputGap:
    input_id: str
    kind: str
    code: str
    reason: str
    supplement_owner: str
    reverify_method: str
    read_path: str | None = None
    affected_steps: tuple[str, ...] = ()
    details: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class ProposedWrite:
    path: str
    change: str = "modified"  # added|modified|deleted
    tracked: bool = True
    digest: str | None = None
    previous_digest: str | None = None
    first_created_by_task: str | None = None
    first_created_round: int | None = None
    first_created_scope: tuple[str, ...] = ()
    registered_round: int | None = None
    registered_scope: tuple[str, ...] = ()
    owner_task: str | None = None
    ignored: bool = False
    content_changed: bool = True
    touched_by_other_task: bool = False
    ambiguous_owners: tuple[str, ...] = ()
    note: str = ""

    workspace_path: str | None = field(default=None, metadata={"omit_default":True})

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class FileChange:
    path: str
    change: str
    origin_round: int
    current_round: int
    digest: str
    previous_digest: str | None = None
    tracked: bool = False
    scope: tuple[str, ...] = ()
    first_created_scope: tuple[str, ...] = ()
    registered_round: int | None = None

    workspace_path: str | None = field(default=None, metadata={"omit_default":True})

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class WriteDecision:
    path: str
    allowed: bool
    code: str
    message: str
    rule: str
    alternative: str = ""
    change: str = "modified"
    tracked: bool = True
    included_in_change_list: bool = False
    origin_round: int | None = None
    digest: str | None = None
    previous_digest: str | None = None
    reason: str = ""

    def to_blocking_reason(self) -> Any:
        from .errors import BlockingReason

        return BlockingReason(
            code="DENIED",
            message=self.message,
            target=self.path,
            rule=self.rule,
            alternative=self.alternative,
            remediation=self.alternative,
            details={"write_code": self.code, "reason": self.reason},
        )

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class PreflightResult:
    project: str
    task_id: str
    stage: str
    round: int
    owner: str
    owner_role: str
    actionable: bool
    blocking_reasons: tuple[Any, ...] = ()
    read_grants: tuple[ReadGrant, ...] = ()
    write_decisions: tuple[WriteDecision, ...] = ()
    file_changes: tuple[FileChange, ...] = ()
    unchanged_files: tuple[str, ...] = ()
    input_gaps: tuple[InputGap, ...] = ()
    warnings: tuple[str, ...] = ()
    derived_verify_scope: tuple[str, ...] = ()
    packet_briefs: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class SubmittedFile:
    path: str
    change: str
    origin_round: int
    current_round: int
    digest: str
    previous_digest: str | None = None
    tracked: bool = False
    scope: tuple[str, ...] = ()
    first_created_scope: tuple[str, ...] = ()

    workspace_path: str | None = field(default=None, metadata={"omit_default":True})

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass
class SubmissionRecord:
    submission_id: str
    project: str
    task_id: str
    stage: str
    round: int
    owner: str
    owner_role: str = "worker"
    session_id: str = ""
    host: str = ""
    lease_fence: int = 0
    scope_digest: str = ""
    revision_before: int = 0
    revision: int = 0
    submitted_at: datetime | None = None
    inputs: tuple[str, ...] = ()
    evidence: tuple[EvidenceRef, ...] = ()
    files: tuple[SubmittedFile, ...] = ()
    unchanged: tuple[str, ...] = ()
    request_id: str | None = None
    request_digest: str = ""
    review_claimed_by: str | None = None
    review_claimed_session: str | None = None
    review_claimed_at: datetime | None = None
    rejected_round: bool = False
    rejected_reason: str | None = None
    withdrawn: bool = False
    withdrawn_at: datetime | None = None
    withdrawal_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass
class StageState:
    stage_id: str
    kind: str = "implement"
    owner_role: str = "worker"
    executor_role: str = "worker"
    status: str = StageStatus.READY.value
    round: int = 0
    verdict: str | None = None
    allowed_paths: tuple[str, ...] = ()
    review_scope: tuple[str, ...] = ()
    verify_scope: tuple[str, ...] = ()
    verify_commands: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()
    gate_evidence: tuple[str, ...] = ()
    started_at: datetime | None = None
    completed_at: datetime | None = None
    read_paths: tuple[str, ...] = field(default=(), metadata={"omit_default":True})

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass
class ResponsibilityEdge:
    edge_id: str
    source_project: str
    source_task: str
    successor_project: str
    successor_task: str
    created_at: datetime | None = None
    source_result: str = ""
    remaining: tuple[str, ...] = ()
    last_responsible: str = ""
    active: bool = True
    remedy_id: str | None = None
    failure_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass
class RemedyItem:
    remedy_id: str
    project: str
    edge_id: str
    source_task: str
    successor_task: str
    reason: str
    owner: str = "manager"
    created_at: datetime | None = None
    warning: str = ""
    status: str = "open"

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass
class ConfirmationRecord:
    item_id: str
    user_identity: str
    decision: str
    quote_or_selection: str
    at: datetime | None
    basis: str
    credential_ref: str | None = None
    request_id: str | None = None
    recorded_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class ItemDecision:
    item_id: str
    decision: str
    user_identity: str = ""
    quote_or_selection: str = ""
    at: datetime | None = None
    basis: str = ""
    credential_valid: bool = True

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class ConfirmationProof:
    user_identity: str = ""
    decision: str = ""
    quote_or_selection: str = ""
    at: datetime | None = None
    basis: str = ""
    credential_valid: bool = True
    credential_ref: str | None = None
    items: tuple[ItemDecision, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class ExceptionItemSpec:
    item_id: str
    description: str
    impact: str = ""
    options: tuple[str, ...] = ("confirm_abandon", "retain_rework", "transfer")
    default_action: str = "retain_rework"

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass
class ExceptionItem:
    item_id: str
    description: str
    impact: str
    options: tuple[str, ...]
    default_action: str = "retain_rework"
    confirmed_choice: str | None = None
    confirmation: ConfirmationRecord | None = None

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass
class ExceptionRequest:
    request_id: str
    project: str
    task_id: str
    original_result: str
    reason: str
    loss: str
    disposition_plan: str
    responsible_person: str
    evidence_version: str
    rights: tuple[str, ...]
    revision: int
    expires_at: datetime
    created_at: datetime
    items: list[ExceptionItem] = field(default_factory=list)
    stage: str = ""
    round: int = 0
    task_rev_at_create: int = 0
    business_digest: str = ""
    authorized_user: str | None = None
    disposition_revision: str = ""
    has_responsibility_destination: bool = True
    abnormal_factors: tuple[str, ...] = ()
    prompt_text: str = ""
    status: str = "pending"  # pending|consumed|rejected|expired|invalidated|superseded
    decision: str | None = None
    consumed: bool = False
    closed_at: datetime | None = None
    confirmation_records: list[ConfirmationRecord] = field(default_factory=list)
    invalidated_reason: str | None = None
    superseded_by: str | None = None
    successor_task: str | None = None

    def item(self, item_id: str) -> ExceptionItem | None:
        for item in self.items:
            if item.item_id == item_id:
                return item
        return None

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class ExceptionSpec:
    reason: str
    loss: str
    disposition_plan: str
    responsible_person: str
    evidence_version: str
    expires_at: datetime
    request_id: str
    items: tuple[ExceptionItemSpec, ...] = ()
    rights: tuple[str, ...] = ()
    abandon_unfinished: bool = True
    evidence_conflict: bool = False
    invalid_recipient: bool = False
    valid_execution_right: bool = False
    unknown_history: bool = False
    authorized_user: str | None = None
    has_responsibility_destination: bool = True
    prompt_text: str | None = None
    disposition_revision: str | None = None
    successor_task: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class ExternalEffect:
    effect_id: str
    description: str = ""
    status: str = "verified"  # planned|executing|verified|unknown|cancelled
    verified: bool = True

    def is_unknown(self) -> bool:
        return (not self.verified) or self.status in {"unknown", "unverified", "executing", "planned"}

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class TransferSpec:
    successor_project: str | None = None
    successor_task: str = ""
    successor_rev: int | None = None
    recipient: str = ""
    recipient_confirmed: bool = False
    recipient_authorized: bool = False
    recipient_confirmation: str = ""
    scope_complete: bool = False
    confirmed_at: datetime | None = None
    successor_scope: tuple[str, ...] = ()
    successor_remaining: tuple[str, ...] = ()
    successor_next_action: str = ""

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class SupersedeSpec:
    successor_project: str | None = None
    successor_task: str = ""
    replacement_verified: bool = False
    verification_basis: str = ""
    successor_rev: int | None = None
    successor_scope: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass
class CloseRecord:
    category: str
    original_result: str
    last_responsible: str
    successor: str | None = None
    successor_edge_id: str | None = None
    confirmation_basis: str | None = None
    confirmation_time: datetime | None = None
    confirmed_by: str | None = None
    evidence_refs: tuple[str, ...] = ()
    request_id: str | None = None
    closed_at: datetime | None = None
    close_reason: str | None = None
    failure_reason: str | None = None
    revision: int = 0
    confirmation_records: tuple[ConfirmationRecord, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass
class TaskState:
    project: str
    task_id: str
    title: str = ""
    open: bool = True
    frozen: bool = False
    rev: int = 0
    result: str = ResultKind.IN_PROGRESS.value
    result_basis: str | None = None
    rejection_reason: str | None = None
    next_action: str = "execute"
    owner: str = "worker"
    owner_role: str = "worker"
    stage: str = "S1"
    stage_id: str | None = None  # alias for external callers; defaults to stage
    round: int = 0
    current_round: int = 0
    rework_count: int = 0
    evidence_refs: tuple[str, ...] = ()
    stages: list[StageState] = field(default_factory=list)
    rounds: list[dict[str, Any]] = field(default_factory=list)
    submissions: list[SubmissionRecord] = field(default_factory=list)
    round_results: dict[int, str] = field(default_factory=dict)
    obligations: tuple[str, ...] = ()
    scope_paths: tuple[str, ...] = ()
    allowed_paths: tuple[str, ...] = ()
    verify_scope: tuple[str, ...] = ()
    verify_commands: tuple[str, ...] = ()
    verify_scope_derivation: str = "manual"  # manual|auto
    review_required: bool = False
    review_mode: str = "independent"
    current_lease: Lease | None = None
    successor: str | None = None
    successor_project: str | None = None
    responsibility_edges: list[ResponsibilityEdge] = field(default_factory=list)
    close: CloseRecord | None = None
    pending_exception: ExceptionRequest | None = None
    exception_requests: list[ExceptionRequest] = field(default_factory=list)
    in_flight: tuple[ExternalEffect, ...] = ()
    remedy_items: list[RemedyItem] = field(default_factory=list)
    successor_failures: list[dict[str, Any]] = field(default_factory=list)
    evidence_version: str = "v1"
    superseded_by: str | None = None

    review_waiver: str | None = field(default=None, metadata={"omit_default":True})
    target_version: str | None = field(default=None, metadata={"omit_default": True})
    release_version: str | None = field(default=None, metadata={"omit_default": True})
    path_base: str = field(default="auto", metadata={"omit_default":True})
    requirements: tuple[str, ...] = field(default=(), metadata={"omit_default":True})

    def __post_init__(self) -> None:
        if self.stage_id is None:
            self.stage_id = self.stage
        if self.current_round != self.round:
            self.current_round = self.round
        if self.stage_id and self.stage_id != self.stage:
            self.stage = self.stage_id

    def key(self) -> tuple[str, str]:
        return (self.project, self.task_id)

    def stage_state(self, stage_id: str | None = None) -> StageState | None:
        wanted = stage_id or self.stage
        for stage in self.stages:
            if stage.stage_id == wanted:
                return stage
        return None

    def current_submission(self) -> SubmissionRecord | None:
        for sub in reversed(self.submissions):
            if (
                sub.round == self.current_round
                and sub.stage == self.stage
                and not sub.withdrawn
            ):
                return sub
        # Manager acceptance / close check may follow a submission from the
        # same round even after the stage advanced.
        for sub in reversed(self.submissions):
            if sub.round == self.current_round and not sub.withdrawn:
                return sub
        return None

    def latest_submission(self) -> SubmissionRecord | None:
        active = [s for s in self.submissions if not s.withdrawn]
        return active[-1] if active else None

    def round_result(self, round_no: int | None = None) -> str | None:
        return self.round_results.get(self.current_round if round_no is None else round_no)

    def business_payload(self) -> dict[str, Any]:
        """Business inputs bound to a confirmation request.

        Any later mutation of these facts (or of task rev) invalidates an old
        confirmation.
        """
        return {
            "project": self.project,
            "task_id": self.task_id,
            "open": self.open,
            "frozen": self.frozen,
            "result": self.result,
            "result_basis": self.result_basis,
            "rejection_reason": self.rejection_reason,
            "stage": self.stage,
            "round": self.current_round,
            "obligations": list(self.obligations),
            "scope_paths": list(self.scope_paths),
            **({"review_waiver": self.review_waiver} if self.review_waiver else {}),
            **({"target_version": self.target_version} if self.target_version else {}),
            **({"release_version": self.release_version} if self.release_version else {}),
            **({"path_base": self.path_base} if self.path_base != "auto" else {}),
            **({"requirements": list(self.requirements)} if self.requirements else {}),
            **({"read_paths": [list(s.read_paths) for s in self.stages]}
               if any(s.read_paths for s in self.stages) else {}),
            "evidence_refs": list(self.evidence_refs),
            "evidence_version": self.evidence_version,
            "in_flight": [e.to_dict() for e in self.in_flight],
            "stage_statuses": [(s.stage_id, s.status, s.verdict) for s in self.stages],
        }

    def business_digest(self) -> str:
        return stable_digest(self.business_payload())

    def evidence_digest(self) -> str:
        return stable_digest(
            {
                "evidence_refs": list(self.evidence_refs),
                "evidence_version": self.evidence_version,
            }
        )

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass
class Receipt:
    operation: str
    operation_id: str
    project: str
    task_id: str
    seq: int = 0
    new_rev: int = 0
    open: bool = True
    status: str = ""
    result: str = ""
    close_category: str | None = None
    closed: bool = False
    replayed: bool = False
    next_owner: str | None = None
    next_action: str = ""
    submission: SubmissionRecord | None = None
    lease: Lease | None = None
    successor: str | None = None
    successor_rev: int | None = None
    evidence_refs: tuple[str, ...] = ()
    close: CloseRecord | None = None
    request: ExceptionRequest | None = None
    escalated: bool = False
    success_escalated: bool = False
    events: tuple[str, ...] = ()
    actor: str | None = None
    time: datetime | None = None
    details: dict[str, Any] = field(default_factory=dict)
    outcome: dict[str, Any] | None = None
    remedy: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class ResumeDependency:
    ref: str
    kind: str = "task"  # task|outcome|prerequisite
    closed: bool = False
    outcome_version: str | None = None
    applicability: str | None = None  # proven|unproven|unknown
    evidence_refs: tuple[str, ...] = ()
    conclusion: str | None = None
    outcome_ref: str | None = None
    result: str | None = None
    task_package_ref: str | None = None
    legacy_rights: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass
class ResumeReceipt:
    source_project: str
    work_id: str
    revision: str
    dedupe_key: str
    action: str  # resumed_open|not_resumed_closed_alternative|blocked
    open: bool
    result: str | None = None
    content: str = ""
    scope: tuple[str, ...] = ()
    responsibility: str | None = None
    next_step: str | None = None
    assignee: str | None = None
    next_action: str = ""
    next_owner: str | None = None
    lease: Lease | None = None  # always None: rebuild never grants rights
    execution_right: str | None = None  # always None
    blocking_reasons: tuple[Any, ...] = ()
    inherited_dependencies: tuple[dict[str, Any], ...] = ()
    dropped_legacy: tuple[str, ...] = ()
    pending_exception: dict[str, Any] | None = None
    in_flight: tuple[dict[str, Any], ...] = ()
    warnings: tuple[str, ...] = ()
    output_digest: str = ""
    replayed_from_dedupe: bool = False
    rollback_checks: tuple[str, ...] = ()
    outcome_ref: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass
class OutcomeRecord:
    outcome_id: str
    alias: str
    project: str
    task_id: str
    title: str
    result: str
    evidence_refs: tuple[str, ...] = ()
    evidence_available: bool = True
    verified_at: datetime | None = None
    next_step: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass
class NotificationRecord:
    notification_id: str
    project: str
    task_id: str
    message: str
    active: bool = True
    revoked: bool = False
    dequeued: bool = False

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class OpenSnapshot:
    version: int
    open_ids: frozenset[str]

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


def make_alias(project: str, task_id: str, result: str, salt: str = "") -> str:
    return "outcome-" + hashlib.sha256(
        f"{project}:{task_id}:{result}:{salt}".encode()
    ).hexdigest()[:12]

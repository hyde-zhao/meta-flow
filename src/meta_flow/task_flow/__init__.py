"""TaskFlow (SP-04, SPEC-R5-TASK): task results, rework and final closure.

Public interfaces:
- Preflight(task, stage, requiredReads, proposedWrites)
- Submit(lease, revision, inputs, evidence)
- Resolve(taskRev, result, basis, remaining, successorRev?)
- ConfirmClose(requestId, decision, proof)
- ResumeOpen(workId, revision, dependencies, assignee, inputs)

Use ``TaskFlow`` as the service entry point.  Task processing results and
task closure are stored separately (``ResultKind`` vs ``open``/``close``),
rejection pending rework stays open, abnormal close requires per-item user
confirmation, and every user-facing view filters the open set first.
"""

from __future__ import annotations

from .authority_adapter import AuthorityLeaseAdapter, to_authority_task
from .confirm_close import (
    ConfirmationEvaluation,
    build_exception_request,
    evaluate_confirmation,
)
from .engine import TaskFlow
from .errors import ERROR_CODES, BlockingReason, TaskFlowError
from .models import (
    Actor,
    CloseCategory,
    CloseRecord,
    ConfirmationProof,
    ConfirmationRecord,
    EvidenceRef,
    ExceptionItem,
    ExceptionItemSpec,
    ExceptionRequest,
    ExceptionSpec,
    ExternalEffect,
    FileChange,
    HeartbeatRecord,
    InputGap,
    ItemDecision,
    Lease,
    LeaseCheck,
    NotificationRecord,
    OpenSnapshot,
    OutcomeRecord,
    PacketBrief,
    PreflightResult,
    ProposedWrite,
    ReadGrant,
    Receipt,
    RemedyItem,
    RequiredInput,
    ResponsibilityEdge,
    ResultKind,
    ResumeDependency,
    ResumeReceipt,
    StageState,
    StageStatus,
    SubmissionRecord,
    SubmittedFile,
    SupersedeSpec,
    TaskState,
    TransferSpec,
    WriteDecision,
)
from .paths import (
    classify_proposed_writes,
    derive_verify_scope,
    normalize_path,
    path_allowed,
    path_matches,
)
from .persistence import StateStoreTaskFlowStore, task_flow_store_authorizer
from .ports import (
    DenyAllAuthority,
    LeaseAuthorityPort,
    ReferenceLeaseAuthority,
)
from .preflight import PreflightPolicy, run_preflight
from .production import (
    ProductionTaskFlow,
    TaskFlowTaskCatalog,
    open_production_task_flow,
)
from .receipts import (
    TaskSubmitRecord,
    read_task_submit_records,
    records_from_task_flow,
    submission_artifact_digest,
    task_submit_record_digest,
)
from .resolve import (
    check_close_conflicts,
    review_satisfied,
    validate_reviewer_independence,
)
from .terminal import TerminalValidation, TerminalViolation, validate_terminal_state
from .views import (
    TaskViews,
    ViewItem,
    ViewResult,
    deidentify_receipt,
    is_visible_open,
    make_open_snapshot,
    open_ids,
    open_tasks,
    outcome_from_task,
    redact_closed_references,
)

__all__ = [
    "Actor",
    "AuthorityLeaseAdapter",
    "BlockingReason",
    "CloseCategory",
    "CloseRecord",
    "ConfirmationEvaluation",
    "ConfirmationProof",
    "ConfirmationRecord",
    "DenyAllAuthority",
    "ERROR_CODES",
    "EvidenceRef",
    "ExceptionItem",
    "ExceptionItemSpec",
    "ExceptionRequest",
    "ExceptionSpec",
    "ExternalEffect",
    "FileChange",
    "HeartbeatRecord",
    "InputGap",
    "ItemDecision",
    "Lease",
    "LeaseAuthorityPort",
    "LeaseCheck",
    "NotificationRecord",
    "OpenSnapshot",
    "OutcomeRecord",
    "PacketBrief",
    "PreflightPolicy",
    "PreflightResult",
    "ProposedWrite",
    "ProductionTaskFlow",
    "ReadGrant",
    "Receipt",
    "ReferenceLeaseAuthority",
    "RemedyItem",
    "RequiredInput",
    "ResponsibilityEdge",
    "ResultKind",
    "ResumeDependency",
    "ResumeReceipt",
    "StageState",
    "StageStatus",
    "StateStoreTaskFlowStore",
    "SubmissionRecord",
    "SubmittedFile",
    "SupersedeSpec",
    "TaskFlow",
    "TaskFlowError",
    "TaskFlowTaskCatalog",
    "TaskState",
    "TaskSubmitRecord",
    "TaskViews",
    "TerminalValidation",
    "TerminalViolation",
    "TransferSpec",
    "ViewItem",
    "ViewResult",
    "WriteDecision",
    "build_exception_request",
    "check_close_conflicts",
    "classify_proposed_writes",
    "deidentify_receipt",
    "derive_verify_scope",
    "evaluate_confirmation",
    "is_visible_open",
    "make_open_snapshot",
    "normalize_path",
    "open_ids",
    "open_production_task_flow",
    "open_tasks",
    "outcome_from_task",
    "path_allowed",
    "path_matches",
    "read_task_submit_records",
    "records_from_task_flow",
    "redact_closed_references",
    "review_satisfied",
    "run_preflight",
    "submission_artifact_digest",
    "task_flow_store_authorizer",
    "task_submit_record_digest",
    "to_authority_task",
    "validate_reviewer_independence",
    "validate_terminal_state",
]

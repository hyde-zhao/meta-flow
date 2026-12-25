"""Domain models for RoadmapExit (SPEC-R5-EXIT)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .util import get_field, jsonable

PHASES: tuple[str, ...] = ("P1", "P2", "P3", "P4", "P5", "P6")
ACTIONS: tuple[str, ...] = ("keep", "transfer", "terminate", "revoke", "verify")
EXIT_KINDS: tuple[str, ...] = ("normal", "early", "prelaunch")
FROZEN_OPERATIONS: frozenset[str] = frozenset(
    {
        "dispatch",
        "new_task",
        "start_task",
        "assign",
        "release",
        "publish",
        "deploy",
        "push",
        "merge",
        "start_next_roadmap",
        "new_spec",
        "implement",
    }
)
EXIT_EVENT_KIND = "roadmap.exit.closed"
CANCEL_EVENT_KIND = "roadmap.exit.cancelled"
PREPARE_EVENT_KIND = "roadmap.exit.prepared"
ENTER_CLOSING_EVENT_KIND = "roadmap.exit.enter_closing"
SETTLE_EVENT_KIND = "roadmap.exit.settled"


@dataclass(frozen=True)
class BlockingReason:
    code: str
    message: str
    target: str = ""
    rule: str = ""
    alternative: str = ""
    remediation: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class SnapshotWatermark:
    rev: int
    digest: str
    seq: int | None = None
    generation: int | None = None
    schema: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class ItemRevision:
    """Revision token for a manifest item (assigned by PrepareExit/Settle)."""

    item_id: str
    revision: int

    def __str__(self) -> str:
        return f"{self.item_id}@{self.revision}"


@dataclass(frozen=True)
class UserDecision:
    """Explicit human decision bound to a manifest digest / moment."""

    user_identity: str
    decision: str  # close | reject | enter_closing | approve | deny
    quote_or_selection: str = ""
    basis: str = ""
    at: datetime | None = None
    credential_valid: bool = True
    manifest_digest: str | None = None
    credential_ref: str | None = None
    item_id: str | None = None
    item_revision: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class ConfirmationProof:
    """Item-level confirmation proof (terminate / abnormal disposal)."""

    user_identity: str
    decision: str  # approve | deny
    quote_or_selection: str = ""
    basis: str = ""
    at: datetime | None = None
    credential_valid: bool = True
    credential_ref: str | None = None
    item_id: str = ""
    item_revision: int | None = None
    accepted_loss: bool = False
    loss_description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class KeepReceipt:
    receiver: str = ""
    due_date: str = ""
    evidence_refs: tuple[str, ...] = ()
    queue: str = "ongoing"
    actor: str | None = None
    note: str = ""
    receipt_id: str | None = None


@dataclass(frozen=True)
class TransferReceipt:
    successor_id: str = ""
    successor_project: str | None = None
    successor_scope: tuple[str, ...] = ()
    successor_remaining: tuple[str, ...] = ()
    successor_next_action: str = ""
    recipient: str = ""
    recipient_confirmed: bool = False
    recipient_authorized: bool = True
    recipient_valid: bool = True
    confirmation: str = ""
    scope_complete: bool = False
    confirmed_at: datetime | str | None = None
    evidence_refs: tuple[str, ...] = ()
    actor: str | None = None
    receipt_id: str | None = None


@dataclass(frozen=True)
class TerminationReceipt:
    confirmation: ConfirmationProof | Mapping[str, Any] | None = None
    accepted_loss: bool = False
    loss_description: str = ""
    evidence_refs: tuple[str, ...] = ()
    actor: str | None = None
    receipt_id: str | None = None


@dataclass(frozen=True)
class RevokeReceipt:
    revoked_by: str = ""
    revoked_at: datetime | str | None = None
    in_flight_checked: bool = False
    right_inactive: bool = False
    in_flight_unknown: tuple[str, ...] = ()
    resolved_in_flight: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    actor: str | None = None
    right_id: str | None = None
    receipt_id: str | None = None


@dataclass(frozen=True)
class VerificationReceipt:
    kind: str = ""
    verified_by: str = ""
    verified_at: datetime | str | None = None
    verified: bool = True
    status: str | None = None
    fields: Mapping[str, Any] = field(default_factory=dict)
    evidence_refs: tuple[str, ...] = ()
    note: str = ""
    actor: str | None = None
    receipt_id: str | None = None


@dataclass(frozen=True)
class MainHandoffReceipt:
    recipient: str = ""
    commit: str = ""
    confirmed: bool = False
    confirmed_at: datetime | str | None = None
    steward: str = "manager"
    evidence_refs: tuple[str, ...] = ()
    actor: str | None = None
    receipt_id: str | None = None


# --- input snapshot records -------------------------------------------------


@dataclass(frozen=True)
class ResponsibilityItem:
    item_id: str
    title: str
    kind: str = "responsibility"  # responsibility|requirement|design|defect|increment
    owner: str = "worker"
    status: str = "open"
    next_action: str = "execute"
    impact: str = ""
    deadline: str | None = None
    evidence_refs: tuple[str, ...] = ()
    obligation: str = ""
    revision: int = 1
    successor: str | None = None
    successor_project: str | None = None
    replacement_verified: bool = False
    verification_basis: str = ""
    rejected: bool = False
    formal_disposition: bool = False
    rejection_resolved: bool = False
    rework_pending: bool = False
    has_obligation: bool = False
    active_right: bool = False
    unknown_effect: bool = False
    requires_destination: bool = True
    depends_on: tuple[str, ...] = ()
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LegacyCardRecord:
    card_id: str
    title: str
    owner: str = "manager"
    original_result: str = "rejected"
    successor: str | None = None
    successor_owner: str | None = None
    replacement_verified: bool = False
    verification_basis: str = ""
    reason: str = ""
    rejected: bool = False
    formal_disposition: bool = False
    rejection_resolved: bool = False
    rework_pending: bool = False
    has_obligation: bool = False
    impact: str = ""
    next_action: str = ""
    deadline: str | None = None
    evidence_refs: tuple[str, ...] = ()
    revision: int = 1
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PilotRecord:
    pilot_id: str
    title: str
    owner: str = "worker"
    status: str = "active"  # active|released|continued
    continuation_receiver: str | None = None
    continuation_confirmed: bool = False
    confirmed_at: datetime | str | None = None
    release_evidence: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    impact: str = ""
    next_action: str = "解除试点或取得续管回执"
    deadline: str | None = None
    revision: int = 1
    active_right: bool = False
    unknown_effect: bool = False
    depends_on: tuple[str, ...] = ()
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ExecutionRight:
    right_id: str
    title: str
    owner: str = "worker"
    kind: str = "lease"  # lease|in_flight_authorization|candidate_authorization
    task_ref: str | None = None
    active: bool = True
    revoked: bool = False
    revoked_reason: str | None = None
    expires_at: datetime | str | None = None
    in_flight: tuple[str, ...] = ()
    scope: str = ""
    evidence_refs: tuple[str, ...] = ()
    revision: int = 1
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class InFlightEffect:
    effect_id: str
    title: str
    owner: str = "worker"
    reference: str | None = None
    status: str = "unknown"  # unknown|confirmed|drained
    description: str = ""
    evidence_refs: tuple[str, ...] = ()
    revision: int = 1
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class MaintenanceBranch:
    branch_id: str
    from_ref: str = ""
    to_ref: str = ""
    merge_commit: str | None = None
    conflicts: tuple[str, ...] = ()
    resolved_by: str | None = None
    reviewed_by: str | None = None
    evidence_refs: tuple[str, ...] = ()
    revision: int = 1
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ReleaseStep:
    step_id: str
    action: str
    status: str  # done|pending|failed|unknown
    receipt: str | None = None
    expected: str | None = None
    observed: str | None = None
    verified: bool = False
    note: str = ""


@dataclass(frozen=True)
class ReleaseRecord:
    release_id: str
    version: str
    status: str = "unpublished"  # unpublished|published|partial|unknown
    manifest_digest: str | None = None
    candidate_id: str | None = None
    verified: bool = False
    first_release: bool = True
    steps: tuple[ReleaseStep, ...] = ()
    receipts: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    remediation_owner: str | None = None
    remediation_deadline: str | None = None
    remediation_evidence: tuple[str, ...] = ()
    revision: int = 1
    published_at: datetime | str | None = None
    details: Mapping[str, Any] = field(default_factory=dict)


_STEP_MODE_STATUSES: dict[str, frozenset[str]] = {
    "published": frozenset({"done"}),
    "partial": frozenset({"done", "failed"}),
    "unpublished": frozenset({"failed"}),
}


def release_receipts(values: Any) -> tuple[str, ...]:
    """Only concrete, nonblank references count as release proof."""
    if isinstance(values, str):
        values = (values,)
    if not isinstance(values, (list, tuple)):
        return ()
    return tuple(v.strip() for v in values if isinstance(v, str) and v.strip())


def release_step_problems(steps: Any, *, mode: str) -> list[dict[str, Any]]:
    """Return per-step facts that cannot support a verified release claim.

    Verified failures may accompany partial success or explain an unpublished
    result. They never establish success on their own.
    """
    if mode not in _STEP_MODE_STATUSES:
        raise ValueError(f"unknown release step mode: {mode}")
    allowed = _STEP_MODE_STATUSES[mode]
    if steps is None:
        return []
    try:
        raw_steps = list(steps)
    except TypeError:
        raw_steps = [steps]
    problems: list[dict[str, Any]] = []
    has_success = any(
        get_field(step, "verified") is True
        and str(get_field(step, "status", "")).strip().lower() == "done"
        for step in raw_steps
    )
    for raw in raw_steps:
        step_id = str(get_field(raw, "step_id", "") or "")
        action = str(get_field(raw, "action", "") or "")
        status = str(get_field(raw, "status", "") or "").strip().lower()
        verified = get_field(raw, "verified", False) is True
        if status in allowed and verified and (mode != "partial" or has_success):
            continue
        if status in {"", "unknown"} or not verified:
            code = "RELEASE_UNKNOWN"
            reason = "步骤未知或未核实，必须先查证"
        elif mode == "unpublished":
            code = "RELEASE_UNKNOWN"
            reason = "步骤事实与未发布结论冲突，必须查证"
        elif mode == "published":
            code = "RELEASE_UNVERIFIED"
            reason = "步骤未完成/失败，不能作为已发布凭证"
        else:
            code = "RELEASE_UNKNOWN"
            reason = "步骤状态未决，不能作为已核实逐步事实"
        problems.append(
            {
                "step_id": step_id or action or "unknown-step",
                "action": action,
                "status": status,
                "verified": verified,
                "code": code,
                "reason": reason,
            }
        )
    return problems


def verified_step_receipts(steps: Any, *, mode: str) -> tuple[str, ...]:
    """Receipts only from steps that are verified facts under ``mode``."""
    if mode not in _STEP_MODE_STATUSES:
        raise ValueError(f"unknown release step mode: {mode}")
    if steps is None:
        return ()
    try:
        raw_steps = list(steps)
    except TypeError:
        raw_steps = [steps]
    out: list[str] = []
    for raw in raw_steps:
        status = str(get_field(raw, "status", "") or "").strip().lower()
        verified = get_field(raw, "verified", False) is True
        value = get_field(raw, "receipt")
        receipt = value.strip() if isinstance(value, str) else ""
        if status == "done" and verified and receipt and receipt not in out:
            out.append(receipt)
    return tuple(out)


@dataclass(frozen=True)
class EvidenceRecord:
    evidence_id: str
    title: str = ""
    required: bool = True
    preserved: bool = True
    verified: bool = True
    digest: str | None = None
    media: str = ""
    alias: str | None = None
    location: str | None = None
    owner: str = "manager"
    evidence_refs: tuple[str, ...] = ()
    revision: int = 1
    details: Mapping[str, Any] = field(default_factory=dict)

    def has_reference(self, override: Mapping[str, Any] | None = None) -> bool:
        fields = override or {}
        return any(str(value or "").strip() for value in (
            fields.get("digest", self.digest), fields.get("location", self.location),
            *(fields.get("evidence_refs", self.evidence_refs) or ()),
        ))


@dataclass(frozen=True)
class ExternalFact:
    fact_id: str
    title: str
    owner: str = "manager"
    status: str = "unverified"  # verified|unverified|unknown
    description: str = ""
    impact: str = ""
    blocks_exit: bool = True
    evidence_refs: tuple[str, ...] = ()
    revision: int = 1
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class MainHandoff:
    recipient: str | None = None
    commit: str | None = None
    confirmed: bool = False
    confirmed_at: datetime | str | None = None
    steward: str = "manager"
    evidence_refs: tuple[str, ...] = ()
    revision: int = 1
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DeliveredOutcome:
    title: str
    ref: str | None = None
    status: str = "delivered"
    evidence_refs: tuple[str, ...] = ()
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ExitWorldSnapshot:
    project: str
    roadmap: str
    rev: int
    phase: str
    watermark: SnapshotWatermark | None = None
    current_phase: str | None = None
    responsibilities: tuple[ResponsibilityItem, ...] = ()
    legacy_cards: tuple[LegacyCardRecord, ...] = ()
    pilots: tuple[PilotRecord, ...] = ()
    execution_rights: tuple[ExecutionRight, ...] = ()
    in_flight_effects: tuple[InFlightEffect, ...] = ()
    branches: tuple[MaintenanceBranch, ...] = ()
    releases: tuple[ReleaseRecord, ...] = ()
    evidence: tuple[EvidenceRecord, ...] = ()
    external_facts: tuple[ExternalFact, ...] = ()
    main_handoff: MainHandoff | None = None
    delivered: tuple[DeliveredOutcome, ...] = ()
    recommendations: tuple[str, ...] = ()
    release_manifest_missing: bool = False
    authorized_user: str | None = None
    details: Mapping[str, Any] = field(default_factory=dict)


# --- derived manifest / results --------------------------------------------


@dataclass(frozen=True)
class ManifestItem:
    item_id: str
    kind: str
    title: str
    owner: str
    revision: int
    status: str
    resolved: bool
    blocking: bool
    blocking_reasons: tuple[BlockingReason, ...] = ()
    allowed_actions: tuple[str, ...] = ()
    recommendation: str = ""
    recommendable: bool = True
    impact: str = ""
    next_action: str = ""
    deadline: str | None = None
    evidence_refs: tuple[str, ...] = ()
    disposition: dict[str, Any] | None = None
    details: dict[str, Any] = field(default_factory=dict)
    user_visible: bool = True
    classification: str | None = None
    original_result: str | None = None

    def to_dict(self, *, audience: str = "internal") -> dict[str, Any]:
        data = jsonable(self)
        if audience != "internal" and not self.user_visible:
            return {}
        return data

    def item_revision(self) -> ItemRevision:
        return ItemRevision(self.item_id, self.revision)


@dataclass(frozen=True)
class DispositionRecommendation:
    item_id: str
    recommended_action: str | None
    reason: str
    alternatives: tuple[str, ...] = ()
    recommendable: bool = True
    blocking_codes: tuple[str, ...] = ()


@dataclass(frozen=True)
class PrepareExitResult:
    exit_id: str
    project: str
    roadmap: str
    rev: int
    phase: str
    manifest_digest: str
    snapshot_watermark: dict[str, Any] | None
    items: tuple[ManifestItem, ...]
    recommendations: tuple[DispositionRecommendation, ...]
    non_recommendable: tuple[str, ...]
    blockers: tuple[BlockingReason, ...]
    delivered: tuple[dict[str, Any], ...]
    skipped: tuple[str, ...]
    manifest_summary: dict[str, Any]
    status: str = "prepared"
    frozen: bool = False
    source_recommendations: tuple[str, ...] = ()
    ignored_old_authorizations: tuple[str, ...] = ()

    def to_dict(self, *, audience: str = "internal") -> dict[str, Any]:
        data = jsonable(self)
        if audience != "internal":
            data["items"] = [
                item.to_dict(audience=audience)
                for item in self.items
                if item.user_visible or audience == "internal"
            ]
        return data


@dataclass(frozen=True)
class SettleResult:
    exit_id: str
    item_id: str
    action: str
    item_revision: int
    manifest_digest: str
    remaining: tuple[ManifestItem, ...]
    status: str
    settled: bool = True
    replayed: bool = False
    blocking_codes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class InspectResult:
    exit_id: str
    project: str
    roadmap: str
    rev: int
    phase: str
    status: str
    frozen: bool
    manifest_digest: str
    watermark: dict[str, Any] | None
    items: tuple[ManifestItem, ...]
    recommendations: tuple[DispositionRecommendation, ...]
    non_recommendable: tuple[str, ...]
    blockers: tuple[BlockingReason, ...]
    remaining_owners: tuple[dict[str, Any], ...]
    main_receipt: dict[str, Any] | None
    release_state: str
    skipped: tuple[str, ...]
    closable: bool
    source_recommendations: tuple[str, ...] = ()
    ignored_old_authorizations: tuple[str, ...] = ()
    replayed: bool = False
    result: dict[str, Any] | None = None
    internal_audit: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class EndRoadmapResult:
    exit_id: str
    project: str
    roadmap: str
    status: str
    closed: bool
    actual_phase: str | None
    skipped: tuple[str, ...]
    exit_kind: str | None
    delivery_gaps: tuple[dict[str, Any], ...]
    releases: tuple[dict[str, Any], ...]
    remaining_owners: tuple[dict[str, Any], ...]
    main_receipt: dict[str, Any] | None
    evidence_index: tuple[dict[str, Any], ...]
    closed_at: str | None
    release_state: str
    unpublished: bool
    user_decision: dict[str, Any] | None = None
    replayed: bool = False
    new_lease_required: bool = False
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)

    def contract_dict(self) -> dict[str, Any]:
        """CamelCase projection matching SPEC-R5-EXIT return fields."""
        return {
            "actualPhase": self.actual_phase,
            "skipped": list(self.skipped),
            "exitKind": self.exit_kind,
            "deliveryGaps": list(self.delivery_gaps),
            "releases": list(self.releases),
            "remainingOwners": list(self.remaining_owners),
            "mainReceipt": self.main_receipt,
            "evidenceIndex": list(self.evidence_index),
            "closedAt": self.closed_at,
            "status": self.status,
            "closed": self.closed,
            "releaseState": self.release_state,
            "unpublished": self.unpublished,
            "replayed": self.replayed,
            "newLeaseRequired": self.new_lease_required,
            "reason": self.reason,
        }

    def __getitem__(self, key: str) -> Any:
        aliases = {
            "actualPhase": "actual_phase",
            "exitKind": "exit_kind",
            "deliveryGaps": "delivery_gaps",
            "remainingOwners": "remaining_owners",
            "mainReceipt": "main_receipt",
            "evidenceIndex": "evidence_index",
            "closedAt": "closed_at",
            "releaseState": "release_state",
        }
        attr = aliases.get(key, key)
        if hasattr(self, attr):
            return getattr(self, attr)
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default


@dataclass(frozen=True)
class AdmissionDecision:
    allowed: bool
    operation: str
    reason: str = ""
    exit_id: str | None = None
    frozen: bool = False

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


# --- rebuilt exit check (CHG-0042) -----------------------------------------


@dataclass(frozen=True)
class ImportedSuccessorOutcome:
    outcome_id: str
    title: str
    conclusion: str
    result: str
    validity: str = "valid"  # valid|stale|superseded
    evidence_refs: tuple[str, ...] = ()
    applicability: str | None = None
    outcome_ref: str | None = None


@dataclass(frozen=True)
class ImportedItem:
    item_id: str
    kind: str
    title: str
    owner: str
    status: str = "open"
    impact: str = ""
    next_action: str = ""
    deadline: str | None = None
    evidence_refs: tuple[str, ...] = ()
    continuation_basis: tuple[str, ...] = ()
    missing_basis: tuple[str, ...] = ()
    supplement_owner: str | None = None
    reverify_method: str | None = None
    active_right: bool = False
    old_authorization: str | None = None
    depends_on: tuple[str, ...] = ()
    revision: int = 1
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ImportedExternalResult:
    result_id: str
    title: str
    status: str = "unverified"  # verified|unverified|unknown
    owner: str = "manager"
    impact: str = ""
    affects: tuple[str, ...] = ()
    blocks_exit: bool = True
    evidence_refs: tuple[str, ...] = ()
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ImportedProjectState:
    project: str
    roadmap: str
    rev: int
    phase: str
    responsibilities: tuple[ImportedItem, ...] = ()
    successor_outcomes: tuple[ImportedSuccessorOutcome, ...] = ()
    unresolved_risks: tuple[ImportedItem, ...] = ()
    external_results: tuple[ImportedExternalResult, ...] = ()
    releases: tuple[ReleaseRecord, ...] = ()
    release_manifest_missing: bool = False
    legacy_authorizations: tuple[str, ...] = ()
    recommendations: tuple[str, ...] = ()
    evidence: tuple[EvidenceRecord, ...] = ()
    main_handoff: MainHandoff | None = None
    watermark: SnapshotWatermark | None = None
    authorized_user: str | None = None
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RebuildSupplementResponsibility:
    item_id: str
    kind: str
    title: str
    owner: str
    reason: str
    missing_basis: tuple[str, ...]
    reverify_method: str
    deadline: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


@dataclass(frozen=True)
class RebuildExitReport:
    project: str
    roadmap: str
    rev: int
    phase: str
    effective_responsibilities: tuple[dict[str, Any], ...]
    successor_outcomes: tuple[dict[str, Any], ...]
    unresolved_risks: tuple[dict[str, Any], ...]
    release_state: str
    releases: tuple[dict[str, Any], ...]
    old_authorizations_ignored: tuple[str, ...]
    supplement_responsibilities: tuple[RebuildSupplementResponsibility, ...]
    blockers: tuple[BlockingReason, ...]
    source_recommendations: tuple[str, ...]
    process_records_stay_local: bool = True
    snapshot_summary: dict[str, Any] = field(default_factory=dict)
    exit_summary: dict[str, Any] = field(default_factory=dict)
    closable: bool = False
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)

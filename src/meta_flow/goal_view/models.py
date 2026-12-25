"""Immutable GoalView domain models (targets, capabilities, acceptances, views).

All models are plain dataclasses with ``from_dict``/``to_dict`` helpers so a
fixed snapshot can be serialized, digested and rebuilt in another process.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .util import as_str_tuple, as_tuple

# ---------------------------------------------------------------------------
# Capability tokens (capability-based authorization, fail-closed)
# ---------------------------------------------------------------------------

CAP_READ = "view.read"
CAP_GOALS = "view.goals"
CAP_OPEN_ITEMS = "view.open_items"
CAP_DECISIONS = "view.decisions"
CAP_GAPS = "view.gaps"
CAP_EVIDENCE = "view.evidence"
CAP_TECHNICAL = "view.technical_details"
CAP_AUDIT = "view.internal_audit"
CAP_DECIDE = "decide"
CAP_NOTIFY = "notify.receive"
CAP_PROJECT = "project.views"

LOCAL_DEFAULT_CAPABILITIES = frozenset(
    {
        CAP_READ,
        CAP_GOALS,
        CAP_OPEN_ITEMS,
        CAP_DECISIONS,
        CAP_GAPS,
        CAP_EVIDENCE,
        CAP_TECHNICAL,
        CAP_DECIDE,
        CAP_NOTIFY,
        CAP_PROJECT,
    }
)

CUSTOMER_DEFAULT_CAPABILITIES = frozenset(
    {
        CAP_READ,
        CAP_GOALS,
        CAP_OPEN_ITEMS,
        CAP_DECISIONS,
        CAP_GAPS,
        CAP_EVIDENCE,
        CAP_NOTIFY,
    }
)

AUDIENCES = ("local", "customer", "internal_audit")

EXTERNAL_BASES = ("isolation_basis", "privacy_basis", "compliance_basis")


@dataclass(frozen=True)
class Viewer:
    """Authorized caller context: project binding, audience and capabilities."""

    project: str
    subject: str = "operator"
    role: str = "worker"
    audience: str = "local"
    capabilities: frozenset[str] = LOCAL_DEFAULT_CAPABILITIES
    session_id: str = ""
    internal_audit: bool = False
    authorized: bool = True
    project_allowed: bool = True
    isolation_basis: str = ""
    privacy_basis: str = ""
    compliance_basis: str = ""

    @classmethod
    def local(
        cls,
        project: str,
        subject: str = "operator",
        role: str = "worker",
        *,
        capabilities: Iterable[str] | None = None,
        internal_audit: bool = False,
        authorized: bool = True,
        project_allowed: bool = True,
        session_id: str = "",
    ) -> Viewer:
        caps = set(LOCAL_DEFAULT_CAPABILITIES if capabilities is None else capabilities)
        if internal_audit:
            caps.add(CAP_AUDIT)
        return cls(
            project=project,
            subject=subject,
            role=role,
            audience="local",
            capabilities=frozenset(caps),
            session_id=session_id,
            internal_audit=internal_audit,
            authorized=authorized,
            project_allowed=project_allowed,
        )

    @classmethod
    def customer(
        cls,
        project: str,
        subject: str = "customer",
        *,
        isolation_basis: str = "",
        privacy_basis: str = "",
        compliance_basis: str = "",
        capabilities: Iterable[str] | None = None,
        authorized: bool = True,
        project_allowed: bool = True,
        session_id: str = "",
    ) -> Viewer:
        caps = set(CUSTOMER_DEFAULT_CAPABILITIES if capabilities is None else capabilities)
        return cls(
            project=project,
            subject=subject,
            role="customer",
            audience="customer",
            capabilities=frozenset(caps),
            session_id=session_id,
            authorized=authorized,
            project_allowed=project_allowed,
            isolation_basis=isolation_basis,
            privacy_basis=privacy_basis,
            compliance_basis=compliance_basis,
        )

    @classmethod
    def auditor(
        cls,
        project: str,
        subject: str = "auditor",
        *,
        capabilities: Iterable[str] | None = None,
    ) -> Viewer:
        caps = set(LOCAL_DEFAULT_CAPABILITIES if capabilities is None else capabilities)
        caps.add(CAP_AUDIT)
        return cls(
            project=project,
            subject=subject,
            role="auditor",
            audience="internal_audit",
            capabilities=frozenset(caps),
            internal_audit=True,
        )

    @classmethod
    def from_actor(
        cls,
        actor: Any,
        *,
        audience: str = "local",
        capabilities: Iterable[str] | None = None,
        isolation_basis: str = "",
        privacy_basis: str = "",
        compliance_basis: str = "",
    ) -> Viewer:
        caps = set(
            (LOCAL_DEFAULT_CAPABILITIES if audience != "customer" else CUSTOMER_DEFAULT_CAPABILITIES)
            if capabilities is None
            else capabilities
        )
        internal = bool(getattr(actor, "internal_audit", False))
        if internal:
            caps.add(CAP_AUDIT)
        return cls(
            project=str(getattr(actor, "project", "")),
            subject=str(getattr(actor, "subject", "")),
            role=str(getattr(actor, "role", "worker")),
            audience=audience,
            capabilities=frozenset(caps),
            session_id=str(getattr(actor, "session_id", "")),
            internal_audit=internal,
            authorized=bool(getattr(actor, "authorized", True)),
            isolation_basis=isolation_basis,
            privacy_basis=privacy_basis,
            compliance_basis=compliance_basis,
        )

    def missing_external_bases(self) -> list[str]:
        return [name for name in EXTERNAL_BASES if not getattr(self, name)]

    def to_dict(self) -> dict[str, Any]:
        return {
            "project": self.project,
            "subject": self.subject,
            "role": self.role,
            "audience": self.audience,
            "capabilities": sorted(self.capabilities),
            "session_id": self.session_id,
            "internal_audit": self.internal_audit,
            "authorized": self.authorized,
            "project_allowed": self.project_allowed,
            "external_bases": {
                name: bool(getattr(self, name))
                for name in EXTERNAL_BASES
            },
        }


# ---------------------------------------------------------------------------
# Snapshot watermark
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ViewSnapshot:
    generation: int
    seq: int
    as_of: str
    open_set_version: int
    snapshot_id: str = ""
    digest: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "generation": self.generation,
            "seq": self.seq,
            "asOf": self.as_of,
            "openSetVersion": self.open_set_version,
            "snapshotId": self.snapshot_id,
            "digest": self.digest,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> ViewSnapshot:
        return cls(
            generation=int(value.get("generation", value.get("generation", 0))),
            seq=int(value.get("seq", 0)),
            as_of=str(value.get("asOf", value.get("as_of", ""))),
            open_set_version=int(value.get("openSetVersion", value.get("open_set_version", 0))),
            snapshot_id=str(value.get("snapshotId", value.get("snapshot_id", ""))),
            digest=str(value.get("digest", "")),
        )


# ---------------------------------------------------------------------------
# Source models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EvidenceItem:
    evidence_id: str
    alias: str = ""
    digest: str = ""
    available: bool = True
    verified: bool = True
    summary: str = ""
    redacted_summary: str = ""
    media: str = ""
    supplier: str = "maintainer"
    verification_reason: str | None = None
    source_path: str = ""
    source_rev: str = ""

    def short_alias(self) -> str:
        return (self.alias or "").strip()

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidenceId": self.evidence_id,
            "alias": self.alias,
            "digest": self.digest,
            "available": self.available,
            "verified": self.verified,
            "summary": self.summary,
            "redactedSummary": self.redacted_summary,
            "media": self.media,
            "supplier": self.supplier,
            "verificationReason": self.verification_reason,
            "sourcePath": self.source_path,
            "sourceRev": self.source_rev,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> EvidenceItem:
        return cls(
            evidence_id=str(value.get("evidenceId", value.get("evidence_id", ""))),
            alias=str(value.get("alias") or ""),
            digest=str(value.get("digest") or ""),
            available=bool(value.get("available", True)),
            verified=bool(value.get("verified", True)),
            summary=str(value.get("summary", "")),
            redacted_summary=str(value.get("redactedSummary", value.get("redacted_summary", ""))),
            media=str(value.get("media", "")),
            supplier=str(value.get("supplier", "maintainer")),
            verification_reason=value.get("verificationReason", value.get("verification_reason")),
            source_path=str(value.get("sourcePath", value.get("source_path", ""))),
            source_rev=str(value.get("sourceRev", value.get("source_rev", ""))),
        )


@dataclass(frozen=True)
class SpecRecord:
    spec_id: str
    title: str = ""
    version: str = "v1"
    requirement_ids: tuple[str, ...] = ()
    supplier: str = "designer"

    def to_dict(self) -> dict[str, Any]:
        return {
            "specId": self.spec_id,
            "title": self.title,
            "version": self.version,
            "requirementIds": list(self.requirement_ids),
            "supplier": self.supplier,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> SpecRecord:
        return cls(
            spec_id=str(value.get("specId", value.get("spec_id", ""))),
            title=str(value.get("title", "")),
            version=str(value.get("version", "v1")),
            requirement_ids=as_str_tuple(value.get("requirementIds", value.get("requirement_ids", ()))),
            supplier=str(value.get("supplier", "designer")),
        )


@dataclass(frozen=True)
class Requirement:
    requirement_id: str
    title: str = ""
    description: str = ""
    description_rev: str = "r1"
    substantive_rev: str = "r1"
    goal_ids: tuple[str, ...] = ()
    capability_ids: tuple[str, ...] = ()
    spec_ids: tuple[str, ...] = ()
    clauses: tuple[str, ...] = ()
    supplier: str = "designer"
    audience_visible: bool = True
    customer_summary: str = ""
    # None means the source provides no assessment update. Only an explicit
    # False on the same substantive revision can resolve an outstanding gate.
    pending_reassessment: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "requirementId": self.requirement_id,
            "title": self.title,
            "description": self.description,
            "descriptionRev": self.description_rev,
            "substantiveRev": self.substantive_rev,
            **(
                {"pendingReassessment": self.pending_reassessment}
                if self.pending_reassessment is not None else {}
            ),
            "goalIds": list(self.goal_ids),
            "capabilityIds": list(self.capability_ids),
            "specIds": list(self.spec_ids),
            "clauses": list(self.clauses),
            "supplier": self.supplier,
            "audienceVisible": self.audience_visible,
            "customerSummary": self.customer_summary,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> Requirement:
        return cls(
            requirement_id=str(value.get("requirementId", value.get("requirement_id", ""))),
            title=str(value.get("title", "")),
            description=str(value.get("description", "")),
            description_rev=str(value.get("descriptionRev", value.get("description_rev", "r1"))),
            substantive_rev=str(value.get("substantiveRev", value.get("substantive_rev", "r1"))),
            pending_reassessment=value.get("pendingReassessment", value.get("pending_reassessment")),
            goal_ids=as_str_tuple(value.get("goalIds", value.get("goal_ids", ()))),
            capability_ids=as_str_tuple(value.get("capabilityIds", value.get("capability_ids", ()))),
            spec_ids=as_str_tuple(value.get("specIds", value.get("spec_ids", ()))),
            clauses=as_str_tuple(value.get("clauses", ())),
            supplier=str(value.get("supplier", "designer")),
            audience_visible=bool(value.get("audienceVisible", value.get("audience_visible", True))),
            customer_summary=str(value.get("customerSummary", value.get("customer_summary", ""))),
        )


@dataclass(frozen=True)
class Increment:
    increment_id: str
    capability_id: str = ""
    goal_id: str = ""
    title: str = ""
    requirement_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "incrementId": self.increment_id,
            "capabilityId": self.capability_id,
            "goalId": self.goal_id,
            "title": self.title,
            "requirementIds": list(self.requirement_ids),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> Increment:
        return cls(
            increment_id=str(value.get("incrementId", value.get("increment_id", ""))),
            capability_id=str(value.get("capabilityId", value.get("capability_id", ""))),
            goal_id=str(value.get("goalId", value.get("goal_id", ""))),
            title=str(value.get("title", "")),
            requirement_ids=as_str_tuple(value.get("requirementIds", value.get("requirement_ids", ()))),
        )


@dataclass(frozen=True)
class Capability:
    capability_id: str
    goal_id: str = ""
    title: str = ""
    required: bool = True
    increment_ids: tuple[str, ...] = ()
    requirement_ids: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()
    acceptance_ids: tuple[str, ...] = ()
    rework: bool = False
    supplement_owner: str = "maintainer"
    affected_decision_ids: tuple[str, ...] = ()
    customer_summary: str = ""
    audience_visible: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "capabilityId": self.capability_id,
            "goalId": self.goal_id,
            "title": self.title,
            "required": self.required,
            "incrementIds": list(self.increment_ids),
            "requirementIds": list(self.requirement_ids),
            "dependsOn": list(self.depends_on),
            "acceptanceIds": list(self.acceptance_ids),
            "rework": self.rework,
            "supplementOwner": self.supplement_owner,
            "affectedDecisionIds": list(self.affected_decision_ids),
            "customerSummary": self.customer_summary,
            "audienceVisible": self.audience_visible,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> Capability:
        return cls(
            capability_id=str(value.get("capabilityId", value.get("capability_id", ""))),
            goal_id=str(value.get("goalId", value.get("goal_id", ""))),
            title=str(value.get("title", "")),
            required=bool(value.get("required", True)),
            increment_ids=as_str_tuple(value.get("incrementIds", value.get("increment_ids", ()))),
            requirement_ids=as_str_tuple(value.get("requirementIds", value.get("requirement_ids", ()))),
            depends_on=as_str_tuple(value.get("dependsOn", value.get("depends_on", ()))),
            acceptance_ids=as_str_tuple(value.get("acceptanceIds", value.get("acceptance_ids", ()))),
            rework=bool(value.get("rework", False)),
            supplement_owner=str(value.get("supplementOwner", value.get("supplement_owner", "maintainer"))),
            affected_decision_ids=as_str_tuple(
                value.get("affectedDecisionIds", value.get("affected_decision_ids", ()))
            ),
            customer_summary=str(value.get("customerSummary", value.get("customer_summary", ""))),
            audience_visible=bool(value.get("audienceVisible", value.get("audience_visible", True))),
        )


@dataclass(frozen=True)
class Acceptance:
    acceptance_id: str
    capability_id: str = ""
    requirement_id: str = ""
    decision: str = "accepted"
    applicable_version: str = "v1"
    effective: bool = True
    evidence_refs: tuple[str, ...] = ()
    evidence_digests: tuple[tuple[str, str], ...] = ()
    reverify_required: bool = False
    verified_at: str | None = None
    outcome_alias: str = ""
    conflict: bool = False
    conflict_detail: str = ""
    author: str = "author"
    supplement_owner: str = ""
    note: str = ""

    def expected_digest(self, evidence_id: str) -> str | None:
        for eid, digest in self.evidence_digests:
            if eid == evidence_id:
                return digest
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "acceptanceId": self.acceptance_id,
            "capabilityId": self.capability_id,
            "requirementId": self.requirement_id,
            "decision": self.decision,
            "applicableVersion": self.applicable_version,
            "effective": self.effective,
            "evidenceRefs": list(self.evidence_refs),
            "evidenceDigests": [list(item) for item in self.evidence_digests],
            "reverifyRequired": self.reverify_required,
            "verifiedAt": self.verified_at,
            "outcomeAlias": self.outcome_alias,
            "conflict": self.conflict,
            "conflictDetail": self.conflict_detail,
            "author": self.author,
            "supplementOwner": self.supplement_owner,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> Acceptance:
        digests = tuple(
            (str(pair[0]), str(pair[1]))
            for pair in as_tuple(value.get("evidenceDigests", value.get("evidence_digests", ())))
            if len(pair) == 2
        )
        return cls(
            acceptance_id=str(value.get("acceptanceId", value.get("acceptance_id", ""))),
            capability_id=str(value.get("capabilityId", value.get("capability_id", ""))),
            requirement_id=str(value.get("requirementId", value.get("requirement_id", ""))),
            decision=str(value.get("decision", "accepted")),
            applicable_version=str(value.get("applicableVersion", value.get("applicable_version", "v1"))),
            effective=bool(value.get("effective", True)),
            evidence_refs=as_str_tuple(value.get("evidenceRefs", value.get("evidence_refs", ()))),
            evidence_digests=digests,
            reverify_required=bool(value.get("reverifyRequired", value.get("reverify_required", False))),
            verified_at=value.get("verifiedAt", value.get("verified_at")),
            outcome_alias=str(value.get("outcomeAlias", value.get("outcome_alias")) or ""),
            conflict=bool(value.get("conflict", False)),
            conflict_detail=str(value.get("conflictDetail", value.get("conflict_detail", ""))),
            author=str(value.get("author", "author")),
            supplement_owner=str(value.get("supplementOwner", value.get("supplement_owner", ""))),
            note=str(value.get("note", "")),
        )


@dataclass(frozen=True)
class Goal:
    goal_id: str
    title: str = ""
    description: str = ""
    capability_ids: tuple[str, ...] = ()
    increment_ids: tuple[str, ...] = ()
    owner: str = ""
    owner_role: str = "manager"
    audience_visible: bool = True
    customer_summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "goalId": self.goal_id,
            "title": self.title,
            "description": self.description,
            "capabilityIds": list(self.capability_ids),
            "incrementIds": list(self.increment_ids),
            "owner": self.owner,
            "ownerRole": self.owner_role,
            "audienceVisible": self.audience_visible,
            "customerSummary": self.customer_summary,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> Goal:
        return cls(
            goal_id=str(value.get("goalId", value.get("goal_id", ""))),
            title=str(value.get("title", "")),
            description=str(value.get("description", "")),
            capability_ids=as_str_tuple(value.get("capabilityIds", value.get("capability_ids", ()))),
            increment_ids=as_str_tuple(value.get("incrementIds", value.get("increment_ids", ()))),
            owner=str(value.get("owner", "")),
            owner_role=str(value.get("ownerRole", value.get("owner_role", "manager"))),
            audience_visible=bool(value.get("audienceVisible", value.get("audience_visible", True))),
            customer_summary=str(value.get("customerSummary", value.get("customer_summary", ""))),
        )


@dataclass(frozen=True)
class RequiredInput:
    input_id: str
    available: bool = True
    required: bool = True
    supplement_owner: str = "manager"
    reverify_method: str = "补齐后由负责人按当前门重新验证"

    def to_dict(self) -> dict[str, Any]:
        return {
            "inputId": self.input_id,
            "available": self.available,
            "required": self.required,
            "supplementOwner": self.supplement_owner,
            "reverifyMethod": self.reverify_method,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> RequiredInput:
        return cls(
            input_id=str(value.get("inputId", value.get("input_id", ""))),
            available=bool(value.get("available", True)),
            required=bool(value.get("required", True)),
            supplement_owner=str(value.get("supplementOwner", value.get("supplement_owner", "manager"))),
            reverify_method=str(value.get("reverifyMethod", value.get("reverify_method", "补齐后由负责人按当前门重新验证"))),
        )


@dataclass(frozen=True)
class TaskItem:
    project: str
    task_id: str
    title: str = ""
    owner: str = ""
    owner_role: str = "worker"
    next_action: str = "execute"
    result: str = "in_progress"
    stage: str = "S1"
    round: int = 0
    rev: int = 0
    open: bool = True
    requirement_ids: tuple[str, ...] = ()
    capability_id: str = ""
    goal_id: str = ""
    scope_paths: tuple[str, ...] = ()
    allowed_paths: tuple[str, ...] = ()
    required_inputs: tuple[RequiredInput, ...] = ()
    blockers: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    customer_visible: bool = True
    customer_summary: str = ""
    closed_category: str = ""
    close_reason: str = ""
    successor: str = ""
    successor_project: str = ""
    superseded_by: str = ""
    task_source: str = "local"

    def is_open(self) -> bool:
        return bool(self.open)

    def unmet_inputs(self) -> tuple[RequiredInput, ...]:
        return tuple(item for item in self.required_inputs if item.required and not item.available)

    def to_dict(self) -> dict[str, Any]:
        return {
            "project": self.project,
            "taskId": self.task_id,
            "title": self.title,
            "owner": self.owner,
            "ownerRole": self.owner_role,
            "nextAction": self.next_action,
            "result": self.result,
            "stage": self.stage,
            "round": self.round,
            "rev": self.rev,
            "open": self.open,
            "requirementIds": list(self.requirement_ids),
            "capabilityId": self.capability_id,
            "goalId": self.goal_id,
            "scopePaths": list(self.scope_paths),
            "allowedPaths": list(self.allowed_paths),
            "requiredInputs": [item.to_dict() for item in self.required_inputs],
            "blockers": list(self.blockers),
            "evidenceRefs": list(self.evidence_refs),
            "customerVisible": self.customer_visible,
            "customerSummary": self.customer_summary,
            "closedCategory": self.closed_category,
            "closeReason": self.close_reason,
            "successor": self.successor,
            "successorProject": self.successor_project,
            "supersededBy": self.superseded_by,
            "taskSource": self.task_source,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> TaskItem:
        raw_inputs = as_tuple(value.get("requiredInputs", value.get("required_inputs", ())))
        inputs = tuple(
            item if isinstance(item, RequiredInput) else RequiredInput.from_dict(item)
            for item in raw_inputs
            if isinstance(item, (Mapping, RequiredInput))
        )
        return cls(
            project=str(value.get("project", "")),
            task_id=str(value.get("taskId", value.get("task_id", ""))),
            title=str(value.get("title", "")),
            owner=str(value.get("owner", "")),
            owner_role=str(value.get("ownerRole", value.get("owner_role", "worker"))),
            next_action=str(value.get("nextAction", value.get("next_action", "execute"))),
            result=str(value.get("result", "in_progress")),
            stage=str(value.get("stage", "S1")),
            round=int(value.get("round", 0)),
            rev=int(value.get("rev", 0)),
            open=bool(value.get("open", True)),
            requirement_ids=as_str_tuple(value.get("requirementIds", value.get("requirement_ids", ()))),
            capability_id=str(value.get("capabilityId", value.get("capability_id", ""))),
            goal_id=str(value.get("goalId", value.get("goal_id", ""))),
            scope_paths=as_str_tuple(value.get("scopePaths", value.get("scope_paths", ()))),
            allowed_paths=as_str_tuple(value.get("allowedPaths", value.get("allowed_paths", ()))),
            required_inputs=inputs,
            blockers=as_str_tuple(value.get("blockers", ())),
            evidence_refs=as_str_tuple(value.get("evidenceRefs", value.get("evidence_refs", ()))),
            customer_visible=bool(value.get("customerVisible", value.get("customer_visible", True))),
            customer_summary=str(value.get("customerSummary", value.get("customer_summary", ""))),
            closed_category=str(value.get("closedCategory", value.get("closed_category", ""))),
            close_reason=str(value.get("closeReason", value.get("close_reason", ""))),
            successor=str(value.get("successor", "")),
            successor_project=str(value.get("successorProject", value.get("successor_project", ""))),
            superseded_by=str(value.get("supersededBy", value.get("superseded_by", ""))),
            task_source=str(value.get("taskSource", value.get("task_source", "local"))),
        )

    @classmethod
    def from_task_flow(
        cls,
        task: Any,
        *,
        links: Mapping[str, Any] | None = None,
        required_inputs: Iterable[RequiredInput] = (),
        customer_visible: bool = True,
        customer_summary: str = "",
    ) -> TaskItem:
        link = dict((links or {}).get(getattr(task, "task_id", ""), {}))
        close = getattr(task, "close", None)
        closed_category = str(getattr(close, "category", "") or "") if close is not None else ""
        close_reason = str(getattr(close, "close_reason", "") or "") if close is not None else ""
        return cls(
            project=str(getattr(task, "project", "")),
            task_id=str(getattr(task, "task_id", "")),
            title=str(getattr(task, "title", "")),
            owner=str(getattr(task, "owner", "")),
            owner_role=str(getattr(task, "owner_role", "worker")),
            next_action=str(getattr(task, "next_action", "execute")),
            result=str(getattr(task, "result", "in_progress")),
            stage=str(getattr(task, "stage", "S1")),
            round=int(getattr(task, "round", 0)),
            rev=int(getattr(task, "rev", 0)),
            open=bool(getattr(task, "open", True)),
            requirement_ids=as_str_tuple(link.get("requirement_ids", link.get("requirementIds", ()))),
            capability_id=str(link.get("capability_id", link.get("capabilityId", ""))),
            goal_id=str(link.get("goal_id", link.get("goalId", ""))),
            scope_paths=as_str_tuple(getattr(task, "scope_paths", ())),
            allowed_paths=as_str_tuple(getattr(task, "allowed_paths", ())),
            required_inputs=tuple(required_inputs),
            blockers=as_str_tuple(link.get("blockers", ())),
            evidence_refs=as_str_tuple(getattr(task, "evidence_refs", ())),
            customer_visible=customer_visible,
            customer_summary=customer_summary,
            closed_category=closed_category,
            close_reason=close_reason,
            successor=str(getattr(task, "successor", "") or ""),
            successor_project=str(getattr(task, "successor_project", "") or ""),
            superseded_by=str(getattr(task, "superseded_by", "") or ""),
            task_source="task_flow",
        )


@dataclass(frozen=True)
class DecisionOption:
    option_id: str
    title: str = ""
    summary: str = ""
    cost: str = ""
    impact: str = ""
    deadline: str = ""
    alternatives: tuple[str, ...] = ()
    risk: str = ""
    customer_impact: str = ""
    audience_visible: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "optionId": self.option_id,
            "title": self.title,
            "summary": self.summary,
            "cost": self.cost,
            "impact": self.impact,
            "deadline": self.deadline,
            "alternatives": list(self.alternatives),
            "risk": self.risk,
            "customerImpact": self.customer_impact,
            "audienceVisible": self.audience_visible,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> DecisionOption:
        return cls(
            option_id=str(value.get("optionId", value.get("option_id", ""))),
            title=str(value.get("title", "")),
            summary=str(value.get("summary", "")),
            cost=str(value.get("cost", "")),
            impact=str(value.get("impact", "")),
            deadline=str(value.get("deadline", "")),
            alternatives=as_str_tuple(value.get("alternatives", ())),
            risk=str(value.get("risk", "")),
            customer_impact=str(value.get("customerImpact", value.get("customer_impact", ""))),
            audience_visible=bool(value.get("audienceVisible", value.get("audience_visible", True))),
        )


@dataclass(frozen=True)
class DecisionBinding:
    option_id: str
    cost: str
    impact: str
    deadline: str
    alternatives: tuple[str, ...]
    user_identity: str
    quote_or_selection: str
    basis: str
    decided_at: str
    scope_rev: int
    credential_ref: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "optionId": self.option_id,
            "cost": self.cost,
            "impact": self.impact,
            "deadline": self.deadline,
            "alternatives": list(self.alternatives),
            "userIdentity": self.user_identity,
            "quoteOrSelection": self.quote_or_selection,
            "basis": self.basis,
            "decidedAt": self.decided_at,
            "scopeRev": self.scope_rev,
            "credentialRef": self.credential_ref,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> DecisionBinding:
        return cls(
            option_id=str(value.get("optionId", value.get("option_id", ""))),
            cost=str(value.get("cost", "")),
            impact=str(value.get("impact", "")),
            deadline=str(value.get("deadline", "")),
            alternatives=as_str_tuple(value.get("alternatives", ())),
            user_identity=str(value.get("userIdentity", value.get("user_identity", ""))),
            quote_or_selection=str(value.get("quoteOrSelection", value.get("quote_or_selection", ""))),
            basis=str(value.get("basis", "")),
            decided_at=str(value.get("decidedAt", value.get("decided_at", ""))),
            scope_rev=int(value.get("scopeRev", value.get("scope_rev", 0))),
            credential_ref=str(value.get("credentialRef", value.get("credential_ref", ""))),
        )


@dataclass(frozen=True)
class DecisionRecord:
    decision_id: str
    title: str = ""
    question: str = ""
    status: str = "open"
    owner: str = "user"
    owner_role: str = "user"
    next_action: str = "decide"
    scope_id: str = ""
    scope_rev: int = 1
    options: tuple[DecisionOption, ...] = ()
    selected_option_id: str = ""
    binding: DecisionBinding | None = None
    related_goal_ids: tuple[str, ...] = ()
    related_capability_ids: tuple[str, ...] = ()
    related_gap_ids: tuple[str, ...] = ()
    audience_visible: bool = True
    customer_visible: bool = True
    closed: bool = False
    closed_reason: str = ""
    deadline: str = ""
    note: str = ""

    def option(self, option_id: str) -> DecisionOption | None:
        for item in self.options:
            if item.option_id == option_id:
                return item
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "decisionId": self.decision_id,
            "title": self.title,
            "question": self.question,
            "status": self.status,
            "owner": self.owner,
            "ownerRole": self.owner_role,
            "nextAction": self.next_action,
            "scopeId": self.scope_id,
            "scopeRev": self.scope_rev,
            "options": [item.to_dict() for item in self.options],
            "selectedOptionId": self.selected_option_id,
            "binding": self.binding.to_dict() if self.binding else None,
            "relatedGoalIds": list(self.related_goal_ids),
            "relatedCapabilityIds": list(self.related_capability_ids),
            "relatedGapIds": list(self.related_gap_ids),
            "audienceVisible": self.audience_visible,
            "customerVisible": self.customer_visible,
            "closed": self.closed,
            "closedReason": self.closed_reason,
            "deadline": self.deadline,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> DecisionRecord:
        raw_options = as_tuple(value.get("options", ()))
        options = tuple(
            item if isinstance(item, DecisionOption) else DecisionOption.from_dict(item)
            for item in raw_options
            if isinstance(item, (Mapping, DecisionOption))
        )
        binding_raw = value.get("binding")
        if isinstance(binding_raw, DecisionBinding):
            binding = binding_raw
        elif isinstance(binding_raw, Mapping):
            binding = DecisionBinding.from_dict(binding_raw)
        else:
            binding = None
        return cls(
            decision_id=str(value.get("decisionId", value.get("decision_id", ""))),
            title=str(value.get("title", "")),
            question=str(value.get("question", "")),
            status=str(value.get("status", "open")),
            owner=str(value.get("owner", "user")),
            owner_role=str(value.get("ownerRole", value.get("owner_role", "user"))),
            next_action=str(value.get("nextAction", value.get("next_action", "decide"))),
            scope_id=str(value.get("scopeId", value.get("scope_id", ""))),
            scope_rev=int(value.get("scopeRev", value.get("scope_rev", 1))),
            options=options,
            selected_option_id=str(value.get("selectedOptionId", value.get("selected_option_id", ""))),
            binding=binding,
            related_goal_ids=as_str_tuple(value.get("relatedGoalIds", value.get("related_goal_ids", ()))),
            related_capability_ids=as_str_tuple(
                value.get("relatedCapabilityIds", value.get("related_capability_ids", ()))
            ),
            related_gap_ids=as_str_tuple(value.get("relatedGapIds", value.get("related_gap_ids", ()))),
            audience_visible=bool(value.get("audienceVisible", value.get("audience_visible", True))),
            customer_visible=bool(value.get("customerVisible", value.get("customer_visible", True))),
            closed=bool(value.get("closed", False)),
            closed_reason=str(value.get("closedReason", value.get("closed_reason", ""))),
            deadline=str(value.get("deadline", "")),
            note=str(value.get("note", "")),
        )


@dataclass(frozen=True)
class ConflictRecord:
    conflict_id: str
    target_id: str
    capability_id: str = ""
    goal_id: str = ""
    author: str = "author"
    summary: str = ""
    versions: tuple[str, ...] = ()
    affected_decision_ids: tuple[str, ...] = ()
    reverify_impact: str = ""
    next_action: str = "核两稿"
    evidence_ids: tuple[str, ...] = ()
    customer_summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "conflictId": self.conflict_id,
            "targetId": self.target_id,
            "capabilityId": self.capability_id,
            "goalId": self.goal_id,
            "author": self.author,
            "summary": self.summary,
            "versions": list(self.versions),
            "affectedDecisionIds": list(self.affected_decision_ids),
            "reverifyImpact": self.reverify_impact,
            "nextAction": self.next_action,
            "evidenceIds": list(self.evidence_ids),
            "customerSummary": self.customer_summary,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> ConflictRecord:
        return cls(
            conflict_id=str(value.get("conflictId", value.get("conflict_id", ""))),
            target_id=str(value.get("targetId", value.get("target_id", ""))),
            capability_id=str(value.get("capabilityId", value.get("capability_id", ""))),
            goal_id=str(value.get("goalId", value.get("goal_id", ""))),
            author=str(value.get("author", "author")),
            summary=str(value.get("summary", "")),
            versions=as_str_tuple(value.get("versions", ())),
            affected_decision_ids=as_str_tuple(
                value.get("affectedDecisionIds", value.get("affected_decision_ids", ()))
            ),
            reverify_impact=str(value.get("reverifyImpact", value.get("reverify_impact", ""))),
            next_action=str(value.get("nextAction", value.get("next_action", "核两稿"))),
            evidence_ids=as_str_tuple(value.get("evidenceIds", value.get("evidence_ids", ()))),
            customer_summary=str(value.get("customerSummary", value.get("customer_summary", ""))),
        )


@dataclass(frozen=True)
class OverdueRecord:
    overdue_id: str
    task_id: str = ""
    capability_id: str = ""
    goal_id: str = ""
    title: str = ""
    reason: str = "deadline_expired"
    deadline: str = ""
    decision_owner: str = "manager"
    owner_role: str = "manager"
    next_action: str = "核在途、回收后重派"
    paused: bool = True
    impact: str = ""
    affected_decision_ids: tuple[str, ...] = ()
    customer_summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "overdueId": self.overdue_id,
            "taskId": self.task_id,
            "capabilityId": self.capability_id,
            "goalId": self.goal_id,
            "title": self.title,
            "reason": self.reason,
            "deadline": self.deadline,
            "decisionOwner": self.decision_owner,
            "ownerRole": self.owner_role,
            "nextAction": self.next_action,
            "paused": self.paused,
            "impact": self.impact,
            "affectedDecisionIds": list(self.affected_decision_ids),
            "customerSummary": self.customer_summary,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> OverdueRecord:
        return cls(
            overdue_id=str(value.get("overdueId", value.get("overdue_id", ""))),
            task_id=str(value.get("taskId", value.get("task_id", ""))),
            capability_id=str(value.get("capabilityId", value.get("capability_id", ""))),
            goal_id=str(value.get("goalId", value.get("goal_id", ""))),
            title=str(value.get("title", "")),
            reason=str(value.get("reason", "deadline_expired")),
            deadline=str(value.get("deadline", "")),
            decision_owner=str(value.get("decisionOwner", value.get("decision_owner", "manager"))),
            owner_role=str(value.get("ownerRole", value.get("owner_role", "manager"))),
            next_action=str(value.get("nextAction", value.get("next_action", "核在途、回收后重派"))),
            paused=bool(value.get("paused", True)),
            impact=str(value.get("impact", "")),
            affected_decision_ids=as_str_tuple(
                value.get("affectedDecisionIds", value.get("affected_decision_ids", ()))
            ),
            customer_summary=str(value.get("customerSummary", value.get("customer_summary", ""))),
        )


@dataclass(frozen=True)
class DependencyRecord:
    dep_id: str
    ref: str = ""
    kind: str = "task"
    closed: bool = False
    result: str = ""
    applicable_version: str = ""
    conclusion: str = ""
    evidence_refs: tuple[str, ...] = ()
    next_owner: str = ""
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "depId": self.dep_id,
            "ref": self.ref,
            "kind": self.kind,
            "closed": self.closed,
            "result": self.result,
            "applicableVersion": self.applicable_version,
            "conclusion": self.conclusion,
            "evidenceRefs": list(self.evidence_refs),
            "nextOwner": self.next_owner,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> DependencyRecord:
        return cls(
            dep_id=str(value.get("depId", value.get("dep_id", ""))),
            ref=str(value.get("ref", "")),
            kind=str(value.get("kind", "task")),
            closed=bool(value.get("closed", False)),
            result=str(value.get("result", "")),
            applicable_version=str(value.get("applicableVersion", value.get("applicable_version", ""))),
            conclusion=str(value.get("conclusion", "")),
            evidence_refs=as_str_tuple(value.get("evidenceRefs", value.get("evidence_refs", ()))),
            next_owner=str(value.get("nextOwner", value.get("next_owner", ""))),
            note=str(value.get("note", "")),
        )


@dataclass(frozen=True)
class RightRecord:
    right_id: str
    task_id: str = ""
    state: str = "released"
    owner_role: str = ""
    holder: str = ""
    next_action: str = ""
    note: str = ""
    token: str = field(default="", repr=False)

    def public_dict(self) -> dict[str, Any]:
        """Rights state for projections: never exposes tokens or secrets."""

        return {
            "rightId": self.right_id,
            "taskId": self.task_id,
            "state": self.state,
            "ownerRole": self.owner_role,
            "holder": self.holder,
            "nextAction": self.next_action,
            "note": self.note,
        }

    def to_dict(self, include_secret: bool = False) -> dict[str, Any]:
        data = self.public_dict()
        if include_secret:
            data["token"] = self.token
        return data

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> RightRecord:
        return cls(
            right_id=str(value.get("rightId", value.get("right_id", ""))),
            task_id=str(value.get("taskId", value.get("task_id", ""))),
            state=str(value.get("state", "released")),
            owner_role=str(value.get("ownerRole", value.get("owner_role", ""))),
            holder=str(value.get("holder", "")),
            next_action=str(value.get("nextAction", value.get("next_action", ""))),
            note=str(value.get("note", "")),
            token="",
        )


@dataclass(frozen=True)
class TraceEntry:
    entry_id: str
    work_item: str = ""
    kind: str = "REQ"
    title: str = ""
    goal_ids: tuple[str, ...] = ()
    capability_ids: tuple[str, ...] = ()
    requirement_ids: tuple[str, ...] = ()
    dp_packages: tuple[str, ...] = ()
    interfaces: tuple[str, ...] = ()
    spec_ids: tuple[str, ...] = ()
    verification_refs: tuple[str, ...] = ()
    status: str = ""
    gaps: tuple[str, ...] = ()
    audience_visible: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "entryId": self.entry_id,
            "workItem": self.work_item,
            "kind": self.kind,
            "title": self.title,
            "goalIds": list(self.goal_ids),
            "capabilityIds": list(self.capability_ids),
            "requirementIds": list(self.requirement_ids),
            "dpPackages": list(self.dp_packages),
            "interfaces": list(self.interfaces),
            "specIds": list(self.spec_ids),
            "verificationRefs": list(self.verification_refs),
            "status": self.status,
            "gaps": list(self.gaps),
            "audienceVisible": self.audience_visible,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> TraceEntry:
        return cls(
            entry_id=str(value.get("entryId", value.get("entry_id", ""))),
            work_item=str(value.get("workItem", value.get("work_item", ""))),
            kind=str(value.get("kind", "REQ")),
            title=str(value.get("title", "")),
            goal_ids=as_str_tuple(value.get("goalIds", value.get("goal_ids", ()))),
            capability_ids=as_str_tuple(value.get("capabilityIds", value.get("capability_ids", ()))),
            requirement_ids=as_str_tuple(value.get("requirementIds", value.get("requirement_ids", ()))),
            dp_packages=as_str_tuple(value.get("dpPackages", value.get("dp_packages", ()))),
            interfaces=as_str_tuple(value.get("interfaces", ())),
            spec_ids=as_str_tuple(value.get("specIds", value.get("spec_ids", ()))),
            verification_refs=as_str_tuple(value.get("verificationRefs", value.get("verification_refs", ()))),
            status=str(value.get("status", "")),
            gaps=as_str_tuple(value.get("gaps", ())),
            audience_visible=bool(value.get("audienceVisible", value.get("audience_visible", True))),
        )


@dataclass(frozen=True)
class NotificationItem:
    event_id: str
    project: str
    kind: str = "task_open"
    target_audience: tuple[str, ...] = ("local",)
    task_id: str = ""
    decision_id: str = ""
    capability_id: str = ""
    goal_id: str = ""
    outcome_alias: str = ""
    title: str = ""
    message: str = ""
    customer_message: str = ""
    owner_role: str = ""
    impact: str = ""
    active: bool = True
    revoked: bool = False
    dequeued: bool = False
    bound_seq: int = 0
    bound_open_set_version: int = 0
    created_at: str = ""

    def addressed_to(self, audience: str) -> bool:
        return "all" in self.target_audience or audience in self.target_audience

    def to_dict(self) -> dict[str, Any]:
        return {
            "eventId": self.event_id,
            "project": self.project,
            "kind": self.kind,
            "targetAudience": list(self.target_audience),
            "taskId": self.task_id,
            "decisionId": self.decision_id,
            "capabilityId": self.capability_id,
            "goalId": self.goal_id,
            "outcomeAlias": self.outcome_alias,
            "title": self.title,
            "message": self.message,
            "customerMessage": self.customer_message,
            "ownerRole": self.owner_role,
            "impact": self.impact,
            "active": self.active,
            "revoked": self.revoked,
            "dequeued": self.dequeued,
            "boundSeq": self.bound_seq,
            "boundOpenSetVersion": self.bound_open_set_version,
            "createdAt": self.created_at,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> NotificationItem:
        return cls(
            event_id=str(value.get("eventId", value.get("event_id", ""))),
            project=str(value.get("project", "")),
            kind=str(value.get("kind", "task_open")),
            target_audience=as_str_tuple(value.get("targetAudience", value.get("target_audience", ("local",)))),
            task_id=str(value.get("taskId", value.get("task_id", ""))),
            decision_id=str(value.get("decisionId", value.get("decision_id", ""))),
            capability_id=str(value.get("capabilityId", value.get("capability_id", ""))),
            goal_id=str(value.get("goalId", value.get("goal_id", ""))),
            outcome_alias=str(value.get("outcomeAlias", value.get("outcome_alias")) or ""),
            title=str(value.get("title", "")),
            message=str(value.get("message", "")),
            customer_message=str(value.get("customerMessage", value.get("customer_message", ""))),
            owner_role=str(value.get("ownerRole", value.get("owner_role", ""))),
            impact=str(value.get("impact", "")),
            active=bool(value.get("active", True)),
            revoked=bool(value.get("revoked", False)),
            dequeued=bool(value.get("dequeued", False)),
            bound_seq=int(value.get("boundSeq", value.get("bound_seq", 0))),
            bound_open_set_version=int(value.get("boundOpenSetVersion", value.get("bound_open_set_version", 0))),
            created_at=str(value.get("createdAt", value.get("created_at", ""))),
        )


def _model_tuple(raw: Any, model_cls: Any) -> tuple[Any, ...]:
    result = []
    for item in as_tuple(raw):
        if isinstance(item, model_cls):
            result.append(item)
        elif isinstance(item, Mapping):
            result.append(model_cls.from_dict(item))
    return tuple(result)


@dataclass(frozen=True)
class ViewSource:
    """Authoritative business snapshot consumed by GoalView (read-only)."""

    project: str
    generation: int = 1
    seq: int = 0
    as_of: str = ""
    open_set_version: int = 1
    goals: tuple[Goal, ...] = ()
    capabilities: tuple[Capability, ...] = ()
    increments: tuple[Increment, ...] = ()
    requirements: tuple[Requirement, ...] = ()
    acceptances: tuple[Acceptance, ...] = ()
    evidence: tuple[EvidenceItem, ...] = ()
    specs: tuple[SpecRecord, ...] = ()
    tasks: tuple[TaskItem, ...] = ()
    decisions: tuple[DecisionRecord, ...] = ()
    conflicts: tuple[ConflictRecord, ...] = ()
    overdues: tuple[OverdueRecord, ...] = ()
    dependencies: tuple[DependencyRecord, ...] = ()
    rights: tuple[RightRecord, ...] = ()
    traces: tuple[TraceEntry, ...] = ()
    notifications: tuple[NotificationItem, ...] = ()
    sources: Mapping[str, str] = field(default_factory=dict)

    def goal_map(self) -> dict[str, Goal]:
        return {item.goal_id: item for item in self.goals}

    def capability_map(self) -> dict[str, Capability]:
        return {item.capability_id: item for item in self.capabilities}

    def increment_map(self) -> dict[str, Increment]:
        return {item.increment_id: item for item in self.increments}

    def requirement_map(self) -> dict[str, Requirement]:
        return {item.requirement_id: item for item in self.requirements}

    def acceptance_map(self) -> dict[str, Acceptance]:
        return {item.acceptance_id: item for item in self.acceptances}

    def evidence_map(self) -> dict[str, EvidenceItem]:
        return {item.evidence_id: item for item in self.evidence}

    def display_alias(self, alias: str) -> str:
        """Only explicit display labels may enter searchable output."""
        label = (alias or "").strip()
        if not label or "/" in label or "\\" in label or not label.isprintable():
            return ""
        if label in self.acceptance_map():
            return ""
        if any(t.task_id and t.task_id in label for t in self.tasks if not t.is_open()):
            return ""
        return label

    def evidence_aliases(self, refs: Iterable[str]) -> list[str]:
        evidence = self.evidence_map()
        return [
            label
            for ref in refs
            if ref in evidence and (label := self.display_alias(evidence[ref].short_alias()))
        ]

    def outcome_label(self, acceptance: Acceptance) -> str:
        return self.display_alias(acceptance.outcome_alias) or "成果待确认"

    def spec_map(self) -> dict[str, SpecRecord]:
        return {item.spec_id: item for item in self.specs}

    def task_map(self) -> dict[str, TaskItem]:
        return {item.task_id: item for item in self.tasks}

    def decision_map(self) -> dict[str, DecisionRecord]:
        return {item.decision_id: item for item in self.decisions}

    def conflict_map(self) -> dict[str, ConflictRecord]:
        return {item.conflict_id: item for item in self.conflicts}

    def overdue_map(self) -> dict[str, OverdueRecord]:
        return {item.overdue_id: item for item in self.overdues}

    def dependency_map(self) -> dict[str, DependencyRecord]:
        return {item.dep_id: item for item in self.dependencies}

    def trace_map(self) -> dict[str, TraceEntry]:
        return {item.entry_id: item for item in self.traces}

    def notification_map(self) -> dict[str, NotificationItem]:
        return {item.event_id: item for item in self.notifications}

    def open_task_ids(self) -> frozenset[str]:
        return frozenset(item.task_id for item in self.tasks if item.is_open())

    def all_task_ids(self) -> frozenset[str]:
        return frozenset(item.task_id for item in self.tasks)

    def to_dict(self) -> dict[str, Any]:
        return {
            "project": self.project,
            "generation": self.generation,
            "seq": self.seq,
            "asOf": self.as_of,
            "openSetVersion": self.open_set_version,
            "goals": [item.to_dict() for item in self.goals],
            "capabilities": [item.to_dict() for item in self.capabilities],
            "increments": [item.to_dict() for item in self.increments],
            "requirements": [item.to_dict() for item in self.requirements],
            "acceptances": [item.to_dict() for item in self.acceptances],
            "evidence": [item.to_dict() for item in self.evidence],
            "specs": [item.to_dict() for item in self.specs],
            "tasks": [item.to_dict() for item in self.tasks],
            "decisions": [item.to_dict() for item in self.decisions],
            "conflicts": [item.to_dict() for item in self.conflicts],
            "overdues": [item.to_dict() for item in self.overdues],
            "dependencies": [item.to_dict() for item in self.dependencies],
            "rights": [item.to_dict(include_secret=False) for item in self.rights],
            "traces": [item.to_dict() for item in self.traces],
            "notifications": [item.to_dict() for item in self.notifications],
            "sources": dict(sorted(self.sources.items())),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> ViewSource:
        return cls(
            project=str(value.get("project", "")),
            generation=int(value.get("generation", 1)),
            seq=int(value.get("seq", 0)),
            as_of=str(value.get("asOf", value.get("as_of", ""))),
            open_set_version=int(value.get("openSetVersion", value.get("open_set_version", 1))),
            goals=_model_tuple(value.get("goals", ()), Goal),
            capabilities=_model_tuple(value.get("capabilities", ()), Capability),
            increments=_model_tuple(value.get("increments", ()), Increment),
            requirements=_model_tuple(value.get("requirements", ()), Requirement),
            acceptances=_model_tuple(value.get("acceptances", ()), Acceptance),
            evidence=_model_tuple(value.get("evidence", ()), EvidenceItem),
            specs=_model_tuple(value.get("specs", ()), SpecRecord),
            tasks=_model_tuple(value.get("tasks", ()), TaskItem),
            decisions=_model_tuple(value.get("decisions", ()), DecisionRecord),
            conflicts=_model_tuple(value.get("conflicts", ()), ConflictRecord),
            overdues=_model_tuple(value.get("overdues", ()), OverdueRecord),
            dependencies=_model_tuple(value.get("dependencies", ()), DependencyRecord),
            rights=_model_tuple(value.get("rights", ()), RightRecord),
            traces=_model_tuple(value.get("traces", ()), TraceEntry),
            notifications=_model_tuple(value.get("notifications", ()), NotificationItem),
            sources={str(k): str(v) for k, v in dict(value.get("sources", {})).items()},
        )

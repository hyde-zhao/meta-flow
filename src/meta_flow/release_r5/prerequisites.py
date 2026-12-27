"""Task submit receipt -> release prerequisite evidence (W-P, CHG-0045).

Implements the ``DESIGN-R5-ENTRY`` §3.3 contracts:

- ``FromTaskReceipt`` consumes the read-only authoritative
  ``TaskSubmitRecord`` exported by TaskFlow (never a hand-built receipt) and
  binds it to the current candidate/project/version/artifact digest.
- ``VerifyPrerequisites`` validates the evidence set against the requirement
  set and current candidate id; candidate/version/receipt changes invalidate
  old evidence (stale), missing evidence never passes.
- ``PrecheckRelease`` is the controlled pre-release precheck entry: omitting
  requirements, records or the candidate report fails closed and can never be
  used to bypass prerequisite validation.
- ``evaluate_prerequisite_gate`` is shared by ``Authorize`` and ``Reconcile``:
  prerequisite verdicts only gate release actions; they never supply or
  replace the independent user ``AuthorizationGrant`` (missing grant still
  returns ``AUTH_MISSING`` before any backend call).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from ..task_flow import TaskSubmitRecord, task_submit_record_digest
from .candidate import CandidateBinding, CandidateCheckReport, ReleaseCandidate
from .common import DenyReason


def _deny(
    code: str,
    message: str,
    *,
    obj: str = "",
    rule: str = "",
    alternative: str = "",
    evidence: str = "",
) -> DenyReason:
    return DenyReason(
        code=code,
        message=message,
        object=obj,
        rule=rule,
        alternative=alternative,
        evidence=evidence,
    )


def _dedupe(items: Sequence[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(item for item in items if item))


@dataclass(frozen=True)
class PrerequisiteRequirement:
    """One required TaskFlow submit receipt for a release candidate."""

    requirement_id: str
    task_id: str
    stage: str
    round: int | None = None
    project_id: str | None = None
    version: str | None = None
    candidate_id: str | None = None
    artifact_digest: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "requirement_id": self.requirement_id,
            "task_id": self.task_id,
            "stage": self.stage,
            "round": self.round,
            "project_id": self.project_id,
            "version": self.version,
            "candidate_id": self.candidate_id,
            "artifact_digest": self.artifact_digest,
        }


@dataclass(frozen=True)
class PrerequisiteEvidence:
    """Receipt-derived prerequisite fact (not an authorization record)."""

    evidence_id: str
    receipt_id: str
    source_digest: str
    project_id: str
    candidate_id: str
    task_id: str
    stage: str
    round_no: int | None
    receipt_state: str
    matched: bool
    missing: tuple[str, ...] = ()
    mismatch: tuple[str, ...] = ()
    stale: tuple[str, ...] = ()
    requirement_id: str = ""
    version: str = ""
    artifact_digest: str = ""
    submitted_at: str = ""
    task_revision: int | None = None
    current_stage: str = ""
    current_round: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence_id": self.evidence_id,
            "requirement_id": self.requirement_id,
            "receipt_id": self.receipt_id,
            "source_digest": self.source_digest,
            "project_id": self.project_id,
            "candidate_id": self.candidate_id,
            "version": self.version,
            "task_id": self.task_id,
            "stage": self.stage,
            "round": self.round_no,
            "receipt_state": self.receipt_state,
            "artifact_digest": self.artifact_digest,
            "submitted_at": self.submitted_at,
            "task_revision": self.task_revision,
            "current_stage": self.current_stage,
            "current_round": self.current_round,
            "matched": self.matched,
            "missing": list(self.missing),
            "mismatch": list(self.mismatch),
            "stale": list(self.stale),
        }


@dataclass(frozen=True)
class PrerequisiteVerdict:
    """Verdict over a set of prerequisite evidence items."""

    ok: bool
    candidate_id: str
    version: str = ""
    missing: tuple[str, ...] = ()
    mismatch: tuple[str, ...] = ()
    stale: tuple[str, ...] = ()
    evidence: tuple[PrerequisiteEvidence, ...] = ()
    requirements: tuple[str, ...] = ()
    reasons: tuple[DenyReason, ...] = ()
    required_receipts: tuple[PrerequisiteRequirement, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "candidate_id": self.candidate_id,
            "version": self.version,
            "missing": list(self.missing),
            "mismatch": list(self.mismatch),
            "stale": list(self.stale),
            "evidence": [item.to_dict() for item in self.evidence],
            "requirements": list(self.requirements),
            "required_receipts": [req.to_dict() for req in self.required_receipts],
            "reasons": [reason.to_dict() for reason in self.reasons],
        }


@dataclass(frozen=True)
class ReleasePrecheck:
    """Result of the controlled pre-release prerequisite precheck entry."""

    ok: bool
    candidate_id: str
    project: str
    version: str
    verdict: PrerequisiteVerdict
    evidence: tuple[PrerequisiteEvidence, ...]
    missing: tuple[str, ...] = ()
    mismatch: tuple[str, ...] = ()
    stale: tuple[str, ...] = ()
    reasons: tuple[DenyReason, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "candidate_id": self.candidate_id,
            "project": self.project,
            "version": self.version,
            "verdict": self.verdict.to_dict(),
            "evidence": [item.to_dict() for item in self.evidence],
            "missing": list(self.missing),
            "mismatch": list(self.mismatch),
            "stale": list(self.stale),
            "reasons": [reason.to_dict() for reason in self.reasons],
        }


def _normalize_candidate(
    candidate: ReleaseCandidate | CandidateBinding | None,
) -> tuple[CandidateBinding | None, str | None, str | None]:
    """Return (binding, declared_id, invalid_reason)."""
    if candidate is None:
        return None, None, None
    if isinstance(candidate, ReleaseCandidate):
        return candidate.binding, candidate.declared_candidate_id, None
    if isinstance(candidate, CandidateBinding):
        return candidate, None, None
    return None, None, "candidate_type_invalid"


def _append_unique(items: list[str], value: str) -> None:
    if value and value not in items:
        items.append(value)


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _has_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def FromTaskReceipt(
    record: TaskSubmitRecord | None,
    requirement: PrerequisiteRequirement,
    *,
    candidate: ReleaseCandidate | CandidateBinding | None = None,
    project: str | None = None,
    version: str | None = None,
    candidate_id: str | None = None,
) -> PrerequisiteEvidence:
    """Adapt one authoritative TaskSubmitRecord into prerequisite evidence.

    Fail-closed: missing receipts, wrong project/candidate/version/artifact
    digests, tampered source digests and any non-``valid`` receipt state
    (withdrawn, reworked, old round/stage/revision, unaccepted close,
    missing/inconsistent durable receipt) yield ``matched=False``.
    """
    missing: list[str] = []
    mismatch: list[str] = []
    stale: list[str] = []

    req_valid = isinstance(requirement, PrerequisiteRequirement)
    if not req_valid:
        _append_unique(missing, "requirement_invalid")
        req_id = ""
        req_task = ""
        req_stage = ""
        req_round: int | None = None
        req_project: str | None = None
        req_version: str | None = None
        req_candidate: str | None = None
        req_artifact: str | None = None
    else:
        req_id = requirement.requirement_id.strip() if isinstance(requirement.requirement_id, str) else ""
        req_task = requirement.task_id.strip() if isinstance(requirement.task_id, str) else ""
        req_stage = requirement.stage.strip() if isinstance(requirement.stage, str) else ""
        req_round = requirement.round
        req_project = requirement.project_id.strip() if isinstance(requirement.project_id, str) else None
        req_version = requirement.version.strip() if isinstance(requirement.version, str) else None
        req_candidate = (
            requirement.candidate_id.strip()
            if isinstance(requirement.candidate_id, str)
            else None
        )
        req_artifact = (
            requirement.artifact_digest.strip()
            if isinstance(requirement.artifact_digest, str)
            else None
        )
        if not req_id:
            _append_unique(missing, "requirement_id_missing")
        if not req_task:
            _append_unique(missing, "requirement_task_missing")
        if not req_stage:
            _append_unique(missing, "requirement_stage_missing")
        if not req_artifact:
            _append_unique(missing, "requirement_artifact_digest_missing")

    binding, declared_id, candidate_error = _normalize_candidate(candidate)
    if candidate_error is not None:
        _append_unique(mismatch, candidate_error)
    computed_candidate_id = binding.candidate_id() if binding is not None else ""
    if (
        binding is not None
        and declared_id is not None
        and declared_id != computed_candidate_id
    ):
        _append_unique(mismatch, "candidate_identity_drift")

    explicit_candidate_id = candidate_id.strip() if isinstance(candidate_id, str) else ""
    expected_candidate_id = explicit_candidate_id or computed_candidate_id
    if not expected_candidate_id:
        _append_unique(missing, "candidate_missing")
    if req_candidate and expected_candidate_id and req_candidate != expected_candidate_id:
        _append_unique(mismatch, "candidate_mismatch")
    evidence_candidate_id = expected_candidate_id or req_candidate or ""

    explicit_project = project.strip() if isinstance(project, str) else ""
    binding_project = binding.project if binding is not None else ""
    if explicit_project and binding_project and explicit_project != binding_project:
        _append_unique(mismatch, "project_mismatch")
    effective_project = explicit_project or binding_project or (req_project or "")
    if not effective_project:
        _append_unique(missing, "project_missing")
    if req_project and effective_project and req_project != effective_project:
        _append_unique(mismatch, "project_mismatch")

    explicit_version = version.strip() if isinstance(version, str) else ""
    binding_version = binding.version if binding is not None else ""
    if explicit_version and binding_version and explicit_version != binding_version:
        _append_unique(mismatch, "version_mismatch")
    effective_version = explicit_version or binding_version or (req_version or "")
    if not effective_version:
        _append_unique(missing, "version_missing")
    if req_version and effective_version and req_version != effective_version:
        _append_unique(mismatch, "version_mismatch")

    if record is None:
        _append_unique(missing, "receipt_missing")
        return PrerequisiteEvidence(
            evidence_id=f"task-receipt:{req_id or 'invalid'}:missing",
            receipt_id="",
            source_digest="",
            project_id=effective_project,
            candidate_id=evidence_candidate_id,
            task_id=req_task or "",
            stage=req_stage or "",
            round_no=req_round,
            receipt_state="missing",
            matched=False,
            missing=_dedupe(missing),
            mismatch=_dedupe(mismatch),
            stale=_dedupe(stale),
            requirement_id=req_id,
            version=effective_version,
            artifact_digest="",
        )

    if not isinstance(record, TaskSubmitRecord):
        _append_unique(mismatch, "receipt_type_invalid")
        return PrerequisiteEvidence(
            evidence_id=f"task-receipt:{req_id or 'invalid'}:invalid",
            receipt_id="",
            source_digest="",
            project_id=effective_project,
            candidate_id=evidence_candidate_id,
            task_id=req_task or "",
            stage=req_stage or "",
            round_no=req_round,
            receipt_state="invalid",
            matched=False,
            missing=_dedupe(missing),
            mismatch=_dedupe(mismatch),
            stale=_dedupe(stale),
            requirement_id=req_id,
            version=effective_version,
            artifact_digest="",
        )

    # Source digest protects against tampering after authoritative export.
    if not record.source_digest:
        _append_unique(missing, "source_digest_missing")
    elif record.source_digest != task_submit_record_digest(record):
        _append_unique(mismatch, "source_digest_mismatch")

    # Project binding (record vs candidate/requirement).
    if not record.project_id:
        _append_unique(missing, "record_project_missing")
    elif effective_project and record.project_id != effective_project:
        _append_unique(mismatch, "project_mismatch")

    # Task / stage / current round bindings.
    if req_task and record.task_id != req_task:
        _append_unique(mismatch, "task_mismatch")
    if req_stage and record.stage != req_stage:
        _append_unique(mismatch, "stage_mismatch")
    if req_round is not None and record.round != req_round:
        _append_unique(mismatch, "round_mismatch")
    if record.receipt_state != "valid":
        _append_unique(stale, f"receipt_state_{record.receipt_state or 'unknown'}")
    if record.current_round != record.round:
        _append_unique(stale, "round_not_current")
    if not record.current_stage:
        _append_unique(missing, "current_stage_missing")
    if record.task_revision is None or record.task_revision < record.revision:
        _append_unique(stale, "revision_not_current")

    # Receipt id / evidence / artifact facts.
    if not record.receipt_id:
        _append_unique(missing, "receipt_id_missing")
    if not record.submitted_at:
        _append_unique(missing, "submitted_at_missing")
    if not record.evidence_refs:
        _append_unique(missing, "evidence_refs_missing")
    if not record.artifact_digest:
        _append_unique(missing, "artifact_digest_missing")
    elif req_artifact and record.artifact_digest != req_artifact:
        _append_unique(mismatch, "artifact_digest_mismatch")

    missing_t = _dedupe(missing)
    mismatch_t = _dedupe(mismatch)
    stale_t = _dedupe(stale)
    matched = not (missing_t or mismatch_t or stale_t)
    return PrerequisiteEvidence(
        evidence_id=f"task-receipt:{req_id or 'invalid'}:{record.receipt_id or 'missing'}",
        receipt_id=record.receipt_id,
        source_digest=record.source_digest,
        project_id=record.project_id or effective_project,
        candidate_id=evidence_candidate_id,
        task_id=record.task_id or req_task,
        stage=record.stage or req_stage,
        round_no=record.round,
        receipt_state=record.receipt_state,
        matched=matched,
        missing=missing_t,
        mismatch=mismatch_t,
        stale=stale_t,
        requirement_id=req_id,
        version=effective_version,
        artifact_digest=record.artifact_digest,
        submitted_at=record.submitted_at,
        task_revision=record.task_revision,
        current_stage=record.current_stage,
        current_round=record.current_round,
    )


def _validate_candidate_report(
    candidate_report: CandidateCheckReport | None,
    *,
    candidate_id: str,
    project: str,
    binding: CandidateBinding | None,
    mismatch: list[str],
    stale: list[str],
) -> None:
    if candidate_report is None:
        return
    if not isinstance(candidate_report, CandidateCheckReport):
        _append_unique(mismatch, "candidate_report_type_invalid")
        return
    if candidate_report.candidate_id != candidate_id:
        _append_unique(stale, "candidate_report_candidate_mismatch")
    if project and candidate_report.project != project:
        _append_unique(mismatch, "candidate_report_project_mismatch")
    if candidate_report.status != "pass":
        _append_unique(mismatch, "candidate_report_not_pass")
    if candidate_report.mode != "package":
        _append_unique(mismatch, "candidate_report_mode_invalid")
    if candidate_report.evidence_valid is not True:
        _append_unique(mismatch, "candidate_report_evidence_invalid")
    if not candidate_report.manifest_digest:
        _append_unique(mismatch, "candidate_report_manifest_missing")
    if not candidate_report.package_digest:
        _append_unique(mismatch, "candidate_report_package_missing")
    if binding is not None and candidate_report.package_digest != binding.package_digest:
        _append_unique(mismatch, "candidate_report_package_mismatch")


def VerifyPrerequisites(
    evidence: Sequence[PrerequisiteEvidence] | None,
    *,
    candidate_id: str,
    requirements: Sequence[PrerequisiteRequirement] | None,
    candidate_report: CandidateCheckReport | None = None,
    candidate_binding: ReleaseCandidate | CandidateBinding | None = None,
    project: str | None = None,
    version: str | None = None,
) -> PrerequisiteVerdict:
    """Validate prerequisite evidence against requirements and current candidate.

    Fail-closed: empty ``candidate_id``, empty/omitted requirements or omitted
    evidence never pass; candidate change marks old evidence stale.
    """
    missing: list[str] = []
    mismatch: list[str] = []
    stale: list[str] = []

    cid = candidate_id.strip() if isinstance(candidate_id, str) else ""
    if not cid:
        _append_unique(missing, "candidate_id_missing")

    binding, declared_id, candidate_error = _normalize_candidate(candidate_binding)
    if candidate_error is not None:
        _append_unique(mismatch, candidate_error)
    computed_candidate_id = binding.candidate_id() if binding is not None else ""
    if binding is not None:
        if declared_id is not None and declared_id != computed_candidate_id:
            _append_unique(mismatch, "candidate_identity_drift")
        if cid and computed_candidate_id != cid:
            _append_unique(stale, "candidate_changed")
        if version and binding.version != version:
            _append_unique(mismatch, "candidate_binding_version_mismatch")
        if project and binding.project != project:
            _append_unique(mismatch, "candidate_binding_project_mismatch")
    effective_project = project or (binding.project if binding is not None else "")
    effective_version = version or (binding.version if binding is not None else "")
    if not _text(effective_project):
        _append_unique(missing, "project_missing")
    if not _text(effective_version):
        _append_unique(missing, "version_missing")

    _validate_candidate_report(
        candidate_report,
        candidate_id=cid,
        project=effective_project,
        binding=binding,
        mismatch=mismatch,
        stale=stale,
    )

    if requirements is None:
        reqs: tuple[PrerequisiteRequirement, ...] = ()
    elif isinstance(requirements, (list, tuple)):
        reqs = tuple(requirements)
    else:
        _append_unique(mismatch, "requirements_type_invalid")
        reqs = ()
    req_ids = tuple(
        _text(req.requirement_id) if isinstance(req, PrerequisiteRequirement) else ""
        for req in reqs
    )
    if not reqs:
        _append_unique(missing, "requirements_missing")

    if evidence is None:
        evidence_items: tuple[PrerequisiteEvidence, ...] = ()
    elif isinstance(evidence, (list, tuple)):
        evidence_items = tuple(evidence)
    else:
        evidence_items = ()
        _append_unique(mismatch, "evidence_type_invalid")
    if evidence is None:
        _append_unique(missing, "evidence_missing")
    by_requirement: dict[str, list[PrerequisiteEvidence]] = {}
    for item in evidence_items:
        if not isinstance(item, PrerequisiteEvidence):
            _append_unique(mismatch, "evidence_type_invalid")
            continue
        item_req_id = _text(item.requirement_id)
        if not item_req_id:
            _append_unique(missing, "evidence_requirement_id_missing")
            continue
        by_requirement.setdefault(item_req_id, []).append(item)

    # A business requirement may need several independent submissions. Match
    # within the candidate, then verify every field (including its digest).
    used: set[tuple[str, str]] = set()
    for req in reqs:
        if not isinstance(req, PrerequisiteRequirement):
            _append_unique(mismatch, "requirement_invalid")
            continue
        req_id = _text(req.requirement_id)
        if not req_id:
            _append_unique(missing, "requirement_id_missing")
        if not _text(req.task_id):
            _append_unique(
                missing, f"{req_id or 'requirement'}:requirement_task_missing"
            )
        if not _text(req.stage):
            _append_unique(
                missing, f"{req_id or 'requirement'}:requirement_stage_missing"
            )
        if not _text(req.artifact_digest):
            _append_unique(
                missing,
                f"{req_id or 'requirement'}:requirement_artifact_digest_missing",
            )
        group = by_requirement.get(req_id, [])
        matches = [
            item for item in group
            if item.task_id == req.task_id and item.stage == req.stage
            and (req.round is None or item.round_no == req.round)
        ]
        if not matches:
            # Preserve field-level diagnostics for a single misbound receipt.
            if len(group) == 1 and req_ids.count(req_id) == 1:
                matches = group
            else:
                _append_unique(missing, f"{req_id}:{req.task_id}:{req.stage}:receipt_missing"
                               if group else req_id or "requirement_id_missing")
                continue
        if len(matches) > 1:
            _append_unique(mismatch, f"{req_id}:duplicate_evidence")
            continue
        item = matches[0]
        key = (req_id, _text(item.receipt_id))
        if key in used:
            _append_unique(mismatch, f"{req_id}:duplicate_evidence")
        used.add(key)
        for code in item.missing:
            _append_unique(missing, f"{req_id}:{code}")
        for code in item.mismatch:
            _append_unique(mismatch, f"{req_id}:{code}")
        for code in item.stale:
            _append_unique(stale, f"{req_id}:{code}")
        if item.matched is not True:
            _append_unique(mismatch, f"{req_id}:evidence_not_matched")
        if not _text(item.receipt_id):
            _append_unique(missing, f"{req_id}:receipt_id_missing")
        if not _text(item.artifact_digest):
            _append_unique(missing, f"{req_id}:artifact_digest_missing")
        if not _text(item.submitted_at):
            _append_unique(missing, f"{req_id}:submitted_at_missing")
        if not _text(item.task_id):
            _append_unique(missing, f"{req_id}:task_id_missing")
        if not _text(item.stage):
            _append_unique(missing, f"{req_id}:stage_missing")
        if not _has_int(item.round_no):
            _append_unique(missing, f"{req_id}:round_missing")
        if not _text(item.project_id):
            _append_unique(missing, f"{req_id}:project_id_missing")
        if not _text(item.version):
            _append_unique(missing, f"{req_id}:version_missing")
        if item.task_id != req.task_id:
            _append_unique(mismatch, f"{req_id}:task_mismatch")
        if item.stage != req.stage:
            _append_unique(mismatch, f"{req_id}:stage_mismatch")
        if req.round is not None and item.round_no != req.round:
            _append_unique(mismatch, f"{req_id}:round_mismatch")
        if req.project_id and item.project_id != req.project_id:
            _append_unique(mismatch, f"{req_id}:project_mismatch")
        if effective_project and item.project_id != effective_project:
            _append_unique(mismatch, f"{req_id}:project_mismatch")
        if not _text(item.candidate_id):
            _append_unique(missing, f"{req_id}:candidate_missing")
        elif cid and item.candidate_id != cid:
            _append_unique(stale, f"{req_id}:candidate_changed")
        if req.candidate_id and item.candidate_id != req.candidate_id:
            _append_unique(mismatch, f"{req_id}:candidate_mismatch")
        if req.version and item.version != req.version:
            _append_unique(mismatch, f"{req_id}:version_mismatch")
        if effective_version and item.version and item.version != effective_version:
            _append_unique(mismatch, f"{req_id}:version_mismatch")
        if req.artifact_digest and item.artifact_digest != req.artifact_digest:
            _append_unique(mismatch, f"{req_id}:artifact_digest_mismatch")
        if not item.source_digest:
            _append_unique(stale, f"{req_id}:source_digest_missing")
        if item.receipt_state != "valid":
            _append_unique(stale, f"{req_id}:receipt_state_{item.receipt_state}")

    if len(used) != len(evidence_items):
        _append_unique(mismatch, "unmatched_or_duplicate_evidence")
    missing_t = _dedupe(missing)
    mismatch_t = _dedupe(mismatch)
    stale_t = _dedupe(stale)
    reasons: list[DenyReason] = []
    if missing_t:
        reasons.append(
            _deny(
                "EVIDENCE_MISSING",
                "缺少有效的任务提交前置证据，不得执行发布动作",
                obj=",".join(missing_t),
                rule="发布前置证据必须齐全有效，不得省略或手造",
                alternative="补齐真实 TaskFlow 提交回执并重新预检后独立授权",
                evidence=f"candidate_id={cid} missing={list(missing_t)}",
            )
        )
    if mismatch_t:
        reasons.append(
            _deny(
                "EVIDENCE_MISMATCH",
                "任务提交前提证据与当前项目、候选、版本或产物摘要不一致",
                obj=",".join(mismatch_t),
                rule="发布前置证据必须绑定当前项目、候选、版本及产物摘要",
                alternative="核对候选与回执来源后重新预检并独立授权",
                evidence=f"candidate_id={cid} mismatch={list(mismatch_t)}",
            )
        )
    if stale_t:
        candidate_stale = any("candidate" in item for item in stale_t)
        reasons.append(
            _deny(
                "CANDIDATE_CHANGED" if candidate_stale else "EVIDENCE_MISMATCH",
                (
                    "候选已变更或回执已失效，旧证据与旧批准失效"
                    if candidate_stale
                    else "任务提交回执已撤回、返工、过期或与当前状态不符，不得作为发布前置"
                ),
                obj=",".join(stale_t),
                rule="失效回执不能充当前置；换候选后旧证据失效",
                alternative="重新读取权威任务状态并完成当前候选授权",
                evidence=f"candidate_id={cid} stale={list(stale_t)}",
            )
        )
    ok = not (missing_t or mismatch_t or stale_t)
    if not ok and not reasons:
        reasons.append(
            _deny(
                "EVIDENCE_MISSING",
                "发布前置证据核验未通过",
                obj=cid or "candidate",
                rule="发布前置证据必须齐全有效",
                alternative="补齐前置证据后重新预检",
                evidence="verification_failed",
            )
        )
    return PrerequisiteVerdict(
        ok=ok,
        candidate_id=cid,
        version=effective_version,
        missing=missing_t,
        mismatch=mismatch_t,
        stale=stale_t,
        evidence=evidence_items,
        requirements=_dedupe(req_ids),
        required_receipts=tuple(r for r in reqs if isinstance(r, PrerequisiteRequirement)),
        reasons=tuple(reasons),
    )


def PrecheckRelease(
    *,
    candidate: ReleaseCandidate | CandidateBinding | None,
    candidate_report: CandidateCheckReport | None,
    requirements: Sequence[PrerequisiteRequirement] | None,
    records: Sequence[TaskSubmitRecord | None] | None,
    candidate_id: str | None = None,
    project: str | None = None,
    version: str | None = None,
) -> ReleasePrecheck:
    """Controlled pre-release prerequisite precheck entry.

    Omitting requirements, records or the candidate report fails closed; a
    candidate report must pass package mode and match the candidate binding.
    For each requirement only the unique current receipt whose exported
    ``receipt_state`` is ``valid`` is selected: a historical withdrawn record
    from the same task/stage/round does not block a valid resubmission, while
    no valid record or multiple valid records fail closed (``no_valid_receipt``
    or ``ambiguous_receipt``).  This function only produces evidence verdicts
    and never authorizes any release action (user grant is checked separately
    by ``Authorize``).
    """
    missing: list[str] = []
    mismatch: list[str] = []
    stale: list[str] = []

    binding, declared_id, candidate_error = _normalize_candidate(candidate)
    if candidate_error is not None:
        _append_unique(mismatch, candidate_error)
    if binding is None:
        _append_unique(missing, "candidate_missing")
    computed_candidate_id = binding.candidate_id() if binding is not None else ""
    if (
        binding is not None
        and declared_id is not None
        and declared_id != computed_candidate_id
    ):
        _append_unique(mismatch, "candidate_identity_drift")
    expected_candidate_id = (
        candidate_id.strip()
        if isinstance(candidate_id, str) and candidate_id.strip()
        else computed_candidate_id
    )
    if not expected_candidate_id:
        _append_unique(missing, "candidate_id_missing")

    explicit_project = project.strip() if isinstance(project, str) and project.strip() else ""
    explicit_version = version.strip() if isinstance(version, str) and version.strip() else ""
    binding_project = binding.project if binding is not None else ""
    binding_version = binding.version if binding is not None else ""
    if explicit_project and binding_project and explicit_project != binding_project:
        _append_unique(mismatch, "project_mismatch")
    if explicit_version and binding_version and explicit_version != binding_version:
        _append_unique(mismatch, "version_mismatch")
    effective_project = explicit_project or binding_project
    effective_version = explicit_version or binding_version

    if candidate_report is None:
        _append_unique(missing, "candidate_report_missing")
    elif not isinstance(candidate_report, CandidateCheckReport):
        _append_unique(mismatch, "candidate_report_type_invalid")

    reqs = tuple(requirements) if isinstance(requirements, (list, tuple)) else ()
    if requirements is not None and not isinstance(requirements, (list, tuple)):
        _append_unique(mismatch, "requirements_type_invalid")
    if not reqs:
        _append_unique(missing, "requirements_missing")
    if records is None:
        _append_unique(missing, "records_missing")
        record_items: tuple[TaskSubmitRecord | None, ...] = ()
    elif isinstance(records, (list, tuple)):
        record_items = tuple(records)
        if any(
            item is not None and not isinstance(item, TaskSubmitRecord)
            for item in record_items
        ):
            _append_unique(mismatch, "record_type_invalid")
    else:
        _append_unique(mismatch, "records_type_invalid")
        record_items = ()

    evidence_items: list[PrerequisiteEvidence] = []
    for req in reqs:
        if not isinstance(req, PrerequisiteRequirement):
            _append_unique(mismatch, "requirement_invalid")
            continue
        matches = [
            item
            for item in record_items
            if isinstance(item, TaskSubmitRecord)
            and item.task_id == req.task_id
            and item.stage == req.stage
            and (req.round is None or item.round == req.round)
        ]
        valid_matches = [item for item in matches if item.receipt_state == "valid"]
        ambiguous = False
        no_valid = False
        if len(valid_matches) == 1:
            chosen = valid_matches[0]
        elif len(valid_matches) > 1:
            chosen = valid_matches[0]
            ambiguous = True
        elif matches:
            chosen = matches[0]
            no_valid = len(matches) > 1
        else:
            chosen = None
        item = FromTaskReceipt(
            chosen,
            req,
            candidate=candidate,
            project=project,
            version=version,
            candidate_id=expected_candidate_id or None,
        )
        extra_mismatch: list[str] = []
        if ambiguous:
            extra_mismatch.append("ambiguous_receipt")
        if no_valid:
            extra_mismatch.append("no_valid_receipt")
        if extra_mismatch:
            item = replace(
                item,
                matched=False,
                mismatch=_dedupe((*item.mismatch, *extra_mismatch)),
            )
        evidence_items.append(item)

    verdict = VerifyPrerequisites(
        tuple(evidence_items),
        candidate_id=expected_candidate_id,
        requirements=reqs,
        candidate_report=candidate_report,
        candidate_binding=candidate,
        project=project,
        version=version,
    )
    all_missing = _dedupe((*missing, *verdict.missing))
    all_mismatch = _dedupe((*mismatch, *verdict.mismatch))
    all_stale = _dedupe((*stale, *verdict.stale))
    pre_reasons: list[DenyReason] = []
    if missing or mismatch or stale:
        pre_reasons.append(
            _deny(
                "EVIDENCE_MISSING" if missing else "EVIDENCE_MISMATCH",
                "受控发布前置预检不完整或输入非法，不得省略证据绕过",
                obj=",".join(_dedupe((*missing, *mismatch, *stale))),
                rule="发布前置证据必须在受控入口完整核验",
                alternative="提供完整候选绑定、候选报告、要求集与权威任务回执后重新预检",
                evidence=(
                    f"missing={list(missing)} mismatch={list(mismatch)} "
                    f"stale={list(stale)}"
                ),
            )
        )
    combined_reasons = tuple(
        {id(reason): reason for reason in (*pre_reasons, *verdict.reasons)}.values()
    )
    ok = bool(verdict.ok and not (all_missing or all_mismatch or all_stale))
    if not ok and not combined_reasons:
        combined_reasons = (
            _deny(
                "EVIDENCE_MISSING",
                "发布前置预检未通过",
                obj=expected_candidate_id or "candidate",
                rule="发布前置证据必须齐全有效",
                alternative="补齐前置证据后重新预检",
                evidence="precheck_failed",
            ),
        )
    return ReleasePrecheck(
        ok=ok,
        candidate_id=expected_candidate_id,
        project=effective_project,
        version=effective_version,
        verdict=verdict,
        evidence=tuple(evidence_items),
        missing=all_missing,
        mismatch=all_mismatch,
        stale=all_stale,
        reasons=combined_reasons,
    )


def _validate_ok_prerequisite_verdict(
    prerequisites: PrerequisiteVerdict,
    *,
    candidate_id: str,
    project: str,
) -> list[DenyReason]:
    """Fail-closed structural validation of an ``ok=True`` verdict (F1).

    A verdict is not trusted merely because ``ok`` is True: requirements and
    evidence must be non-empty, every evidence item must be a valid current
    receipt-derived ``PrerequisiteEvidence`` covering the requirement set
    exactly once, bound to the current candidate/project/version with no
    missing/mismatch/stale facts.  In-process callers can still construct
    Python objects; this validates every observable invariant and the
    provenance assumption is disclosed in the task handoff.
    """
    missing: list[str] = []
    mismatch: list[str] = []
    stale: list[str] = []
    candidate_changes: list[str] = []

    cid = _text(candidate_id)
    proj = _text(project)
    if not cid:
        _append_unique(missing, "candidate_id_missing")
    if not proj:
        _append_unique(missing, "project_missing")

    verdict_candidate = _text(prerequisites.candidate_id)
    if not verdict_candidate:
        _append_unique(missing, "verdict_candidate_id_missing")
    elif cid and verdict_candidate != cid:
        candidate_changes.append("verdict:candidate_changed")

    version = _text(prerequisites.version)
    if not version:
        _append_unique(missing, "version_missing")

    if prerequisites.missing:
        if isinstance(prerequisites.missing, (tuple, list)):
            for item in prerequisites.missing:
                _append_unique(missing, f"verdict:{item}")
        else:
            _append_unique(mismatch, "verdict_missing_invalid")
    if prerequisites.mismatch:
        if isinstance(prerequisites.mismatch, (tuple, list)):
            for item in prerequisites.mismatch:
                _append_unique(mismatch, f"verdict:{item}")
        else:
            _append_unique(mismatch, "verdict_mismatch_invalid")
    if prerequisites.stale:
        if isinstance(prerequisites.stale, (tuple, list)):
            for item in prerequisites.stale:
                _append_unique(stale, f"verdict:{item}")
        else:
            _append_unique(mismatch, "verdict_stale_invalid")

    raw_requirements = prerequisites.requirements
    requirement_ids: list[str] = []
    if not isinstance(raw_requirements, (tuple, list)) or not raw_requirements:
        _append_unique(missing, "requirements_missing")
    else:
        for raw in raw_requirements:
            rid = _text(raw)
            if not rid:
                _append_unique(missing, "requirement_id_missing")
                continue
            requirement_ids.append(rid)
        if len(set(requirement_ids)) != len(requirement_ids):
            _append_unique(mismatch, "requirements_duplicate")
    requirement_set = set(requirement_ids)

    raw_evidence = prerequisites.evidence
    if not isinstance(raw_evidence, (tuple, list)) or not raw_evidence:
        _append_unique(missing, "evidence_missing")
        items: list[Any] = []
    else:
        items = list(raw_evidence)

    # Recheck the original receipt requirements, not just the distinct REQ IDs.
    # Old cached verdicts need a fresh precheck to establish this binding.
    expected = prerequisites.required_receipts
    if not isinstance(expected, (list, tuple)):
        _append_unique(mismatch, "required_receipts_invalid")
    elif not expected:
        _append_unique(missing, "required_receipts_missing")
    else:
        checked = VerifyPrerequisites(
            items, candidate_id=cid, requirements=expected, project=proj, version=version
        )
        if set(checked.requirements) != requirement_set:
            _append_unique(mismatch, "required_receipts_mismatch")
        missing.extend(checked.missing)
        mismatch.extend(checked.mismatch)
        stale.extend(checked.stale)

    seen_requirements: set[str] = set()
    for index, item in enumerate(items):
        if not isinstance(item, PrerequisiteEvidence):
            _append_unique(mismatch, "evidence_type_invalid")
            continue
        rid = _text(item.requirement_id)
        label = rid or f"evidence[{index}]"
        if not rid:
            _append_unique(missing, "requirement_id_missing")
        else:
            seen_requirements.add(rid)
        if item.matched is not True:
            _append_unique(mismatch, f"{label}:evidence_not_matched")
        if item.missing:
            _append_unique(mismatch, f"{label}:evidence_missing_fields")
        if item.mismatch:
            _append_unique(mismatch, f"{label}:evidence_mismatch_fields")
        if item.stale:
            _append_unique(mismatch, f"{label}:evidence_stale_fields")
        if item.receipt_state != "valid":
            state = _text(item.receipt_state) or "unknown"
            _append_unique(stale, f"{label}:receipt_state_{state}")
        if not _text(item.receipt_id):
            _append_unique(missing, f"{label}:receipt_id_missing")
        if not _text(item.source_digest):
            _append_unique(missing, f"{label}:source_digest_missing")
        if not _text(item.artifact_digest):
            _append_unique(missing, f"{label}:artifact_digest_missing")
        if not _text(item.submitted_at):
            _append_unique(missing, f"{label}:submitted_at_missing")
        if not _text(item.task_id):
            _append_unique(missing, f"{label}:task_id_missing")
        if not _text(item.stage):
            _append_unique(missing, f"{label}:stage_missing")
        if not _has_int(item.round_no):
            _append_unique(missing, f"{label}:round_missing")
        item_project = _text(item.project_id)
        item_candidate = _text(item.candidate_id)
        item_version = _text(item.version)
        if not item_project:
            _append_unique(missing, f"{label}:project_id_missing")
        elif proj and item_project != proj:
            _append_unique(mismatch, f"{label}:project_mismatch")
        if not item_candidate:
            _append_unique(missing, f"{label}:candidate_id_missing")
        elif cid and item_candidate != cid:
            candidate_changes.append(f"{label}:candidate_changed")
        if not item_version:
            _append_unique(missing, f"{label}:version_missing")
        elif version and item_version != version:
            _append_unique(mismatch, f"{label}:version_mismatch")

    if requirement_set:
        for rid in sorted(requirement_set - seen_requirements):
            _append_unique(missing, f"{rid}:evidence_missing")
        for rid in sorted(seen_requirements - requirement_set):
            _append_unique(mismatch, f"{rid}:requirement_unexpected")

    reasons: list[DenyReason] = []
    if missing:
        reasons.append(
            _deny(
                "EVIDENCE_MISSING",
                "前置证据结论缺少必需证据或字段，不得执行",
                obj=",".join(missing),
                rule="ok=True 的前置证据必须非空、逐项有效且绑定当前项目/候选/版本",
                alternative="重新调用 PrecheckRelease/VerifyPrerequisites 校验真实回执后再授权",
                evidence=f"missing={list(missing)}",
            )
        )
    if mismatch:
        reasons.append(
            _deny(
                "EVIDENCE_MISMATCH",
                "前置证据结论与要求集、项目、版本或产物绑定不一致，不得执行",
                obj=",".join(mismatch),
                rule="前置证据必须覆盖全部要求且无重复、无伪造字段",
                alternative="核对候选与回执来源后重新预检并独立授权",
                evidence=f"mismatch={list(mismatch)}",
            )
        )
    if stale:
        reasons.append(
            _deny(
                "EVIDENCE_MISMATCH",
                "前置证据处于失效或非有效回执态，不得执行",
                obj=",".join(stale),
                rule="仅当前且 receipt_state=valid 的回执可作为前置证据",
                alternative="重新读取权威任务状态并对当前候选重新预检",
                evidence=f"stale={list(stale)}",
            )
        )
    if candidate_changes:
        reasons.append(
            _deny(
                "CANDIDATE_CHANGED",
                "前置证据绑定候选与当前请求候选不一致，旧证据与旧批准失效",
                obj=",".join(candidate_changes),
                rule="换候选使旧检查、旧证据与旧批准失效",
                alternative="对当前候选重新预检并重新取得用户授权",
                evidence=(
                    f"evidence_candidate={prerequisites.candidate_id} "
                    f"request={candidate_id} changes={candidate_changes}"
                ),
            )
        )
    return reasons


def evaluate_prerequisite_gate(
    prerequisites: Any,
    *,
    candidate_id: str,
    project: str,
    require: bool,
) -> list[DenyReason]:
    """Check the prerequisite verdict before an authorized release action.

    A missing verdict only fails when ``require`` is set (controlled callers);
    legacy callers that never passed prerequisites keep their old behavior.
    The gate never reads or constructs grant fields: authorization remains an
    independent user decision.
    """
    if prerequisites is None:
        if not require:
            return []
        return [
            _deny(
                "EVIDENCE_MISSING",
                "受控发布入口缺少前置证据核验结果，不可省略证据绕过",
                obj=candidate_id or project or "release",
                rule="缺前置证据或必需证据不得执行发布动作",
                alternative="先调用 PrecheckRelease/VerifyPrerequisites 取得通过结论",
                evidence="prerequisites=None",
            )
        ]
    if not isinstance(prerequisites, PrerequisiteVerdict):
        return [
            _deny(
                "EVIDENCE_MISMATCH",
                "前置证据核验结果结构非法（任务回执或证据不能充当授权）",
                obj=type(prerequisites).__name__,
                rule="发布前置证据与用户授权严格分离",
                alternative="改用 VerifyPrerequisites 的 PrerequisiteVerdict 结论并独立取得用户授权",
                evidence=f"type={type(prerequisites).__name__}",
            )
        ]
    if prerequisites.ok is not True:
        reasons: list[DenyReason] = []
        if prerequisites.missing:
            reasons.append(
                _deny(
                    "EVIDENCE_MISSING",
                    "发布前置证据缺失，不得执行",
                    obj=",".join(prerequisites.missing),
                    rule="缺必需证据不得执行",
                    alternative="补齐真实任务提交回执并重新预检",
                    evidence=f"missing={list(prerequisites.missing)}",
                )
            )
        if prerequisites.mismatch:
            reasons.append(
                _deny(
                    "EVIDENCE_MISMATCH",
                    "发布前置证据与当前项目/候选/版本/产物摘要不一致，不得执行",
                    obj=",".join(prerequisites.mismatch),
                    rule="前置证据必须匹配当前候选",
                    alternative="核对候选与回执来源后重新预检",
                    evidence=f"mismatch={list(prerequisites.mismatch)}",
                )
            )
        if prerequisites.stale:
            candidate_stale = any("candidate" in item for item in prerequisites.stale)
            reasons.append(
                _deny(
                    "CANDIDATE_CHANGED" if candidate_stale else "EVIDENCE_MISMATCH",
                    (
                        "候选已变更，旧前置证据与旧批准失效"
                        if candidate_stale
                        else "前置回执已失效（撤回/返工/旧轮/状态不符），不得执行"
                    ),
                    obj=",".join(prerequisites.stale),
                    rule="失效证据或换候选后旧批准失效",
                    alternative="重新读取权威状态并对当前候选重新授权",
                    evidence=f"stale={list(prerequisites.stale)}",
                )
            )
        if not reasons:
            if prerequisites.ok in (False, None):
                reasons.append(
                    _deny(
                        "EVIDENCE_MISSING",
                        "发布前置证据核验未通过，不得执行",
                        obj=prerequisites.candidate_id or candidate_id or project,
                        rule="发布前置证据必须齐全有效",
                        alternative="补齐前置证据后重新预检",
                        evidence="ok=false",
                    )
                )
            else:
                reasons.append(
                    _deny(
                        "EVIDENCE_MISMATCH",
                        "前置证据核验结果状态非法（ok 必须为布尔真值），不得执行",
                        obj=type(prerequisites.ok).__name__,
                        rule="前后置证据结论只能是失败或经校验的 ok=True",
                        alternative="改用 VerifyPrerequisites/PrecheckRelease 的结论",
                        evidence=f"ok={prerequisites.ok!r}",
                    )
                )
        return reasons
    return _validate_ok_prerequisite_verdict(
        prerequisites,
        candidate_id=candidate_id,
        project=project,
    )


__all__ = [
    "FromTaskReceipt",
    "PrecheckRelease",
    "PrerequisiteEvidence",
    "PrerequisiteRequirement",
    "PrerequisiteVerdict",
    "ReleasePrecheck",
    "VerifyPrerequisites",
    "evaluate_prerequisite_gate",
]

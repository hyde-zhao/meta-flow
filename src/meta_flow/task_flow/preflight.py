"""Preflight(task, stage, requiredReads, proposedWrites).

Checks inputs, read-only grants, verify scope and file ownership before
dispatch/execution and returns owner, actionable and blockingReasons.

Covers:
- MFP-0150: DP/SPEC/MFP brief summaries are budget-limited controlled reads;
  missing or over-budget briefs are INPUT_GAP (fail-closed), full contract
  copies are refused.
- MFP-0153: verify_scope must be declared or auto-derived; empty legacy scope
  fails closed with an actionable diagnostic.
- MFP-0155: untracked file ownership is judged by first creation scope and
  round registration, not by "untracked == reject".
- S01: missing required inputs report input ID, supplement owner and
  re-verification method; only the dependent step is blocked.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .errors import BlockingReason, TaskFlowError
from .models import (
    Actor,
    InputGap,
    PacketBrief,
    PreflightResult,
    ProposedWrite,
    ReadGrant,
    RequiredInput,
    StageState,
    TaskState,
    ensure_aware,
    utcnow,
)
from .paths import (
    check_verify_scope,
    classify_proposed_writes,
    derive_verify_scope,
    effective_allowed_scopes,
    normalize_path,
    path_allowed,
)
from .ports import LeaseAuthorityPort


@dataclass(frozen=True)
class PreflightPolicy:
    auto_derive_verify_scope: bool = False
    max_brief_bytes: int = 4096
    require_brief_source_ref: bool = True


def _verify_path_allowed(command_path: str, scopes: Sequence[str]) -> bool:
    if not scopes:
        return False
    if command_path == ".":
        return any(s in (".", "**") for s in scopes)
    if any(c in command_path for c in "*?["):
        return any(path_allowed(command_path, (s,)) for s in scopes)
    return any(path_allowed(command_path, (s,)) for s in scopes)


def _process_brief(
    item: RequiredInput,
    *,
    stage_id: str,
    policy: PreflightPolicy,
) -> tuple[ReadGrant | None, InputGap | None, BlockingReason | None, dict[str, Any] | None, list[str]]:
    """Validate a controlled packet brief (MFP-0150)."""
    brief: PacketBrief | None = item.brief
    warnings: list[str] = []
    if brief is None:
        if item.summary:
            limit = min(item.brief_max_bytes, policy.max_brief_bytes)
            brief = PacketBrief(
                summary=item.summary,
                source_ref=item.summary_source_ref or "",
                max_bytes=limit,
            )
        else:
            gap = InputGap(
                input_id=item.input_id,
                kind="brief",
                code="INPUT_BRIEF_MISSING",
                reason="任务包缺少 DP/SPEC/MFP 口径受控摘要（worker 不可直接读取契约基线）",
                supplement_owner=item.supplement_owner,
                reverify_method=item.reverify_method,
                affected_steps=(stage_id,),
            )
            reason = BlockingReason(
                code="INPUT_GAP",
                message=gap.reason,
                target=item.input_id,
                rule="input_brief_missing",
                alternative=item.reverify_method,
                remediation=(
                    f"由 {item.supplement_owner} 在任务包 must_read/inputs 补受控摘要；"
                    "不可只派 TASK.yaml 简写"
                ),
                details={
                    "input_id": item.input_id,
                    "gap_code": gap.code,
                    "supplement_owner": item.supplement_owner,
                    "reverify_method": item.reverify_method,
                    "affected_steps": [stage_id],
                },
            )
            return None, gap, reason, None, warnings

    assert brief is not None
    if brief.full_contract_copy:
        gap = InputGap(
            input_id=item.input_id,
            kind="brief",
            code="BRIEF_FULL_COPY_DENIED",
            reason="禁止以全文复制契约替代受控摘要",
            supplement_owner=item.supplement_owner,
            reverify_method=item.reverify_method,
            affected_steps=(stage_id,),
        )
        reason = BlockingReason(
            code="INPUT_GAP",
            message=gap.reason,
            target=item.input_id,
            rule="brief_controlled_summary_only",
            alternative="提供预算内的受控摘要（source_ref + digest）",
            remediation=f"由 {item.supplement_owner} 改送受控摘要",
            details={"input_id": item.input_id, "gap_code": gap.code},
        )
        return None, gap, reason, None, warnings

    if not brief.summary.strip():
        gap = InputGap(
            input_id=item.input_id,
            kind="brief",
            code="INPUT_BRIEF_EMPTY",
            reason="受控摘要为空",
            supplement_owner=item.supplement_owner,
            reverify_method=item.reverify_method,
            affected_steps=(stage_id,),
        )
        reason = BlockingReason(
            code="INPUT_GAP",
            message=gap.reason,
            target=item.input_id,
            rule="input_brief_missing",
            alternative=item.reverify_method,
            remediation=f"由 {item.supplement_owner} 补摘要",
            details={"input_id": item.input_id, "gap_code": gap.code},
        )
        return None, gap, reason, None, warnings

    if policy.require_brief_source_ref and not brief.source_ref:
        gap = InputGap(
            input_id=item.input_id,
            kind="brief",
            code="INPUT_BRIEF_SOURCE_MISSING",
            reason="受控摘要缺少来源引用（source_ref）",
            supplement_owner=item.supplement_owner,
            reverify_method=item.reverify_method,
            affected_steps=(stage_id,),
        )
        reason = BlockingReason(
            code="INPUT_GAP",
            message=gap.reason,
            target=item.input_id,
            rule="brief_source_required",
            alternative="在任务包中登记摘要的来源引用与摘要值",
            remediation=f"由 {item.supplement_owner} 补来源引用",
            details={"input_id": item.input_id, "gap_code": gap.code},
        )
        return None, gap, reason, None, warnings

    limits = [b for b in (item.brief_max_bytes, brief.max_bytes, policy.max_brief_bytes) if b and b > 0]
    limit = min(limits) if limits else policy.max_brief_bytes
    byte_len = brief.byte_length()
    if byte_len > limit:
        gap = InputGap(
            input_id=item.input_id,
            kind="brief",
            code="BRIEF_OVER_BUDGET",
            reason=f"受控摘要 {byte_len} 字节超过预算 {limit} 字节",
            supplement_owner=item.supplement_owner,
            reverify_method=item.reverify_method,
            affected_steps=(stage_id,),
            details={"bytes": byte_len, "limit": limit},
        )
        reason = BlockingReason(
            code="INPUT_GAP",
            message=gap.reason,
            target=item.input_id,
            rule="brief_budget",
            alternative="压缩为预算内的口径摘要，保留来源与摘要值",
            remediation=f"由 {item.supplement_owner} 压缩摘要后重提",
            details={"input_id": item.input_id, "gap_code": gap.code, "bytes": byte_len, "limit": limit},
        )
        return None, gap, reason, None, warnings

    grant = ReadGrant(
        input_id=item.input_id,
        kind=item.kind,
        path=f"brief://{brief.source_ref}" if brief.source_ref else None,
        read_only=True,
        approved=True,
        summary_included=True,
        summary_bytes=byte_len,
        source_ref=brief.source_ref or None,
        version=item.version,
        context_kind=item.context_kind,
        prerequisite_result=item.prerequisite_result,
    )
    brief_info = {
        "input_id": item.input_id,
        "source_ref": brief.source_ref,
        "digest": brief.digest,
        "bytes": byte_len,
        "limit": limit,
        "summary": brief.summary,
        "read_only": True,
    }
    if not brief.digest:
        warnings.append(f"brief_digest_missing:{item.input_id}")
    return grant, None, None, brief_info, warnings


def run_preflight(
    task: TaskState,
    stage_id: str,
    required_reads: Sequence[RequiredInput] = (),
    proposed_writes: Sequence[ProposedWrite] = (),
    *,
    actor: Actor | None = None,
    authority: LeaseAuthorityPort | None = None,
    policy: PreflightPolicy | None = None,
    now: datetime | None = None,
    round_registrations: Sequence[str] = (),
) -> PreflightResult:
    now = ensure_aware(now) or utcnow()
    policy = policy or PreflightPolicy()
    if actor is not None:
        if not actor.authorized:
            raise TaskFlowError(
                "DENIED",
                "actor is not authorized",
                target=task.project,
                rule="actor_authorized",
                alternative="use an authorized session bound to the project",
            )
        if actor.project != task.project:
            raise TaskFlowError(
                "DENIED",
                "cross-project preflight is not allowed",
                target=f"{actor.project}->{task.project}",
                rule="project_isolation",
                alternative=f"use an actor bound to project {task.project}",
            )

    blocking: list[BlockingReason] = []
    input_gaps: list[InputGap] = []
    warnings: list[str] = []
    grants: list[ReadGrant] = []
    packet_briefs: list[dict[str, Any]] = []
    derived_verify_scope: tuple[str, ...] = ()

    stage = task.stage_state(stage_id)
    if stage is None and not task.stages and stage_id == task.stage:
        # simple task without an explicit pipeline: treat current stage as an
        # implicit implement stage carrying the task-level scope.
        stage = StageState(
            stage_id=stage_id,
            kind="implement",
            owner_role=task.owner_role,
            executor_role=task.owner_role,
            status="ready",
            round=task.current_round,
            allowed_paths=tuple(task.allowed_paths),
        )
    owner = task.owner or (stage.owner_role if stage and stage.owner_role else "worker")
    owner_role = task.owner_role or (stage.owner_role if stage and stage.owner_role else "worker")
    round_no = task.current_round

    def block(
        code: str,
        message: str,
        *,
        target: str = "",
        rule: str = "",
        alternative: str = "",
        remediation: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        blocking.append(
            BlockingReason(
                code=code,
                message=message,
                target=target or f"{task.project}:{task.task_id}",
                rule=rule,
                alternative=alternative,
                remediation=remediation or alternative,
                details=details or {},
            )
        )

    if not task.open or task.close is not None:
        block(
            "TASK_CLOSED",
            "closed task rejects new business commands",
            target=task.task_id,
            rule="closed_rejects_commands",
            alternative="closed tasks are visible only in authorized internal audit or outcome evidence",
        )
    if task.frozen or task.result in ("awaiting_user",) or (
        task.pending_exception is not None and task.pending_exception.status == "pending"
    ):
        block(
            "DENIED",
            "new execution is frozen while an abnormal close awaits user confirmation",
            target=task.task_id,
            rule="exception_confirmation_freeze",
            alternative="wait for per-item user confirmation or issue a new disposition request",
        )
    if task.result == "escalated":
        block(
            "DENIED",
            "third rework escalated to Manager; automatic loop stopped",
            target=task.task_id,
            rule="third_rework_escalation",
            alternative="Manager decides rework scope, transfer or abnormal termination",
        )
    if task.superseded_by:
        block(
            "DENIED",
            "task has a verified replacement; original card is not dispatchable",
            target=task.task_id,
            rule="verified_replacement_disables_dispatch",
            alternative=f"downstream references replacement outcome {task.superseded_by}; do not re-dispatch the original card",
        )

    if stage is None:
        block(
            "CONFLICT",
            f"unknown stage {stage_id}",
            target=stage_id,
            rule="stage_exists",
            alternative="stages: " + ", ".join(s.stage_id for s in task.stages),
        )
    else:
        if stage_id != task.stage:
            block(
                "CONFLICT",
                f"stage mismatch: requested {stage_id}, current {task.stage}",
                target=stage_id,
                rule="stage_mismatch",
                alternative=f"operate on current stage {task.stage}",
            )
        if stage.status in ("completed", "rejected", "cancelled"):
            block(
                "CONFLICT",
                f"stage {stage_id} is already terminal ({stage.status})",
                target=stage_id,
                rule="stage_not_actionable",
                alternative="submit/resolve on the next responsibility; do not reuse a terminal stage",
            )

    # --- verify scope (MFP-0153) -------------------------------------
    verify_effective: tuple[str, ...] = ()
    stage_kind = stage.kind if stage is not None else "implement"
    verify_stage = stage_kind == "verify"
    if stage is not None:
        commands = tuple(stage.verify_commands) or tuple(task.verify_commands)
        declared_scope = tuple(stage.verify_scope) or tuple(task.verify_scope)
        if verify_stage:
            auto = policy.auto_derive_verify_scope or task.verify_scope_derivation == "auto"
            if not commands and not declared_scope and verify_stage:
                read_paths = tuple(
                    i.read_path for i in required_reads if not i.is_brief() and i.read_path
                )
                derived_guess = derive_verify_scope(read_paths)
                derived_verify_scope = derived_guess
                if auto and derived_guess:
                    verify_effective = derived_guess
                    warnings.append(
                        "verify_scope_derived_from_reads:" + ",".join(derived_guess)
                    )
                else:
                    suggestion = ", ".join(derived_guess) if derived_guess else "(no path found)"
                    message = (
                        "verify_scope 为空（legacy verify 任务）：验收命令与测试路径将 fail-closed；"
                        f"建议 verify_scope: {suggestion}；请在建卡/start 前补齐或启用自动推导"
                    )
                    gap = InputGap(
                        input_id="verify_scope",
                        kind="verify_scope",
                        code="READ_SCOPE_MISSING",
                        reason=message,
                        supplement_owner="manager",
                        reverify_method="补齐 verify_scope 后重新执行验收命令",
                        affected_steps=(stage_id,),
                    )
                    input_gaps.append(gap)
                    block(
                        "INPUT_GAP",
                        message,
                        target="verify_scope",
                        rule="verify_scope_required_or_derived",
                        alternative=f"verify_scope: [{', '.join(derived_guess)}]" if derived_guess else "补 verify_scope",
                        remediation="由 manager 补 verify_scope 或设置 verify_scope_derivation: auto",
                        details={"gap_code": "READ_SCOPE_MISSING", "derived": list(derived_guess)},
                    )
                    warnings.append("legacy_verify_scope_missing")
            else:
                eff, derived, msg, w = check_verify_scope(
                    task,
                    declared_scope,
                    auto_derive=auto,
                    commands=commands,
                )
                derived_verify_scope = derived
                warnings.extend(w)
                if msg is not None:
                    gap = InputGap(
                        input_id="verify_scope",
                        kind="verify_scope",
                        code="READ_SCOPE_MISSING",
                        reason=msg,
                        supplement_owner="manager",
                        reverify_method="补齐 verify_scope 后重新执行验收命令",
                        affected_steps=(stage_id,),
                    )
                    input_gaps.append(gap)
                    block(
                        "INPUT_GAP",
                        msg,
                        target="verify_scope",
                        rule="verify_scope_required_or_derived",
                        alternative=f"verify_scope: [{', '.join(derived)}]" if derived else "补 verify_scope",
                        remediation="由 manager 补 verify_scope 或设置 verify_scope_derivation: auto",
                        details={"gap_code": "READ_SCOPE_MISSING", "derived": list(derived)},
                    )
                else:
                    verify_effective = eff
                    if verify_stage and derived:
                        for command_path in derived:
                            if not _verify_path_allowed(command_path, eff):
                                gap = InputGap(
                                    input_id="verify_scope",
                                    kind="verify_scope",
                                    code="READ_OUT_OF_SCOPE",
                                    reason=(
                                        f"验收命令路径 {command_path} 不在 verify_scope 内: "
                                        + ", ".join(eff)
                                    ),
                                    supplement_owner="manager",
                                    reverify_method="调整 verify_scope 或验收命令后重新验证",
                                    affected_steps=(stage_id,),
                                )
                                input_gaps.append(gap)
                                block(
                                    "DENIED",
                                    gap.reason,
                                    target=command_path,
                                    rule="verify_scope_bounds",
                                    alternative="declare a scope covering the command path or remove the path",
                                    remediation="由 manager 核对 verify_scope 与验收命令",
                                    details={"gap_code": "READ_OUT_OF_SCOPE", "verify_scope": list(eff)},
                                )
    # ----------------------------------------------------------------

    read_only_paths: list[str] = []
    for item in required_reads:
        if item.is_brief():
            grant, gap, reason, brief_info, w = _process_brief(
                item, stage_id=stage_id, policy=policy
            )
            warnings.extend(w)
            if reason is not None:
                blocking.append(reason)
            if gap is not None:
                input_gaps.append(gap)
            if grant is not None:
                grants.append(grant)
            if brief_info is not None:
                packet_briefs.append(brief_info)
            continue

        gap_code: str | None = None
        gap_reason = ""
        if not item.available:
            gap_code = "INPUT_UNAVAILABLE"
            gap_reason = "required input is unavailable"
        elif not item.read_path:
            gap_code = "INPUT_READ_PATH_MISSING"
            gap_reason = "required input has no approved read-only path"
        elif verify_stage and verify_effective and not _verify_path_allowed(item.read_path, verify_effective):
            gap_code = "READ_OUT_OF_SCOPE"
            gap_reason = (
                f"required read {item.read_path} is outside verify_scope: "
                + ", ".join(verify_effective)
            )
        elif item.context_kind == "prerequisite_outcome" and not item.prerequisite_result:
            gap_code = "PREREQUISITE_OUTCOME_MISSING"
            gap_reason = "prerequisite outcome conclusion is missing; do not infer result from missing history"
        elif item.context_kind == "prerequisite_outcome" and item.applicability in ("unknown", "unproven", "unverified"):
            gap_code = "PREREQUISITE_APPLICABILITY_UNVERIFIED"
            gap_reason = "prerequisite outcome applicability is unverified; re-verify before relying on it"

        if gap_code is not None:
            affected = (stage_id,)
            gap = InputGap(
                input_id=item.input_id,
                kind=item.kind,
                code=gap_code,
                reason=gap_reason,
                supplement_owner=item.supplement_owner,
                reverify_method=item.reverify_method,
                read_path=item.read_path,
                affected_steps=affected,
                details={
                    "context_kind": item.context_kind,
                    "version": item.version,
                    "applicability": item.applicability,
                },
            )
            input_gaps.append(gap)
            blocking.append(
                BlockingReason(
                    code="INPUT_GAP",
                    message=f"required input {item.input_id} gap: {gap_reason}",
                    target=item.input_id,
                    rule=gap_code.lower(),
                    alternative=item.reverify_method,
                    remediation=(
                        f"由 {item.supplement_owner} 补齐输入 {item.input_id}；"
                        f"补齐后{('按 ' + item.reverify_method) if item.reverify_method else '重新验证'}"
                    ),
                    details={
                        "input_id": item.input_id,
                        "kind": item.kind,
                        "gap_code": gap_code,
                        "supplement_owner": item.supplement_owner,
                        "reverify_method": item.reverify_method,
                        "affected_steps": list(affected),
                        "context_kind": item.context_kind,
                    },
                )
            )
            continue

        assert item.read_path is not None
        read_only_paths.append(item.read_path)
        try:
            normalize_path(item.read_path)
        except ValueError:
            warnings.append(f"read_path_not_relative:{item.input_id}")
        grants.append(
            ReadGrant(
                input_id=item.input_id,
                kind=item.kind,
                path=item.read_path,
                read_only=True,
                approved=True,
                summary_included=bool(item.summary),
                source_ref=None,
                version=item.version,
                context_kind=item.context_kind,
                prerequisite_result=item.prerequisite_result,
            )
        )

    # --- proposed writes / file ownership ----------------------------
    allowed_scopes = effective_allowed_scopes(task, stage_id)
    classification = classify_proposed_writes(
        task,
        stage_id,
        round_no,
        proposed_writes,
        allowed_scopes=allowed_scopes,
        read_only_paths=read_only_paths,
        round_registrations=round_registrations,
        stage_kind=stage_kind,
    )
    for decision in classification.decisions:
        if not decision.allowed:
            blocking.append(decision.to_blocking_reason())
    # ----------------------------------------------------------------

    if authority is not None:
        current = authority.current_lease(task.key(), now=now)
        if current is not None:
            check = authority.validate_current(
                current,
                task_key=task.key(),
                stage=stage_id,
                round=round_no,
                now=now,
            )
            if check.valid:
                same_holder = (
                    actor is not None
                    and (actor.subject == current.owner or actor.role == "manager")
                )
                if not same_holder:
                    block(
                        "CONFLICT",
                        "active lease is held by another owner",
                        target=current.lease_id,
                        rule="single_writer",
                        alternative="wait for yield or contact the current holder",
                        details={
                            "lease_owner": current.owner,
                            "fence": current.fence,
                            "stage": current.stage,
                            "round": current.round,
                        },
                    )
            elif check.status in ("wrong_stage", "wrong_round"):
                block(
                    "CONFLICT",
                    f"current lease belongs to another stage/round ({check.status})",
                    target=current.lease_id,
                    rule="lease_stage_round",
                    alternative="yield the old lease before acquiring a new stage/round",
                    details={"lease_stage": current.stage, "lease_round": current.round},
                )

    actionable = len(blocking) == 0 and task.open and not task.frozen and task.close is None
    return PreflightResult(
        project=task.project,
        task_id=task.task_id,
        stage=stage_id,
        round=round_no,
        owner=owner,
        owner_role=owner_role,
        actionable=actionable,
        blocking_reasons=tuple(blocking),
        read_grants=tuple(grants),
        write_decisions=classification.decisions,
        file_changes=classification.changes,
        unchanged_files=classification.unchanged,
        input_gaps=tuple(input_gaps),
        warnings=tuple(warnings),
        derived_verify_scope=derived_verify_scope,
        packet_briefs=tuple(packet_briefs),
    )

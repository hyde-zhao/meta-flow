"""Item-level evaluation for the exit manifest (blocking, actions, advice)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .classify import classify_legacy_card
from .models import (
    BlockingReason,
    EvidenceRecord,
    ExecutionRight,
    ExternalFact,
    InFlightEffect,
    LegacyCardRecord,
    MainHandoff,
    MaintenanceBranch,
    PilotRecord,
    ReleaseRecord,
    ResponsibilityItem,
    release_receipts,
    release_step_problems,
    verified_step_receipts,
)
from .util import get_field


def _reason(
    code: str,
    message: str,
    target: str,
    *,
    rule: str,
    alternative: str = "",
    remediation: str = "",
    details: Mapping[str, Any] | None = None,
) -> BlockingReason:
    return BlockingReason(
        code=code,
        message=message,
        target=target,
        rule=rule,
        alternative=alternative,
        remediation=remediation,
        details=dict(details or {}),
    )


def _result(**kwargs: Any) -> dict[str, Any]:
    base = {
        "status": "open",
        "resolved": False,
        "blocking": False,
        "blocking_reasons": (),
        "allowed_actions": (),
        "recommendation": "",
        "recommendable": True,
        "recommended_action": None,
        "alternatives": (),
        "next_action": "",
        "owner": "",
        "impact": "",
        "deadline": None,
        "evidence_refs": (),
        "user_visible": True,
        "classification": None,
        "original_result": None,
        "details": {},
    }
    base.update(kwargs)
    return base


_TERMINAL_STATUSES = frozenset(
    {"done", "closed", "completed", "accepted", "resolved", "cancelled", "disposed"}
)


def evaluate_responsibility(
    item: ResponsibilityItem,
    *,
    disposition: Mapping[str, Any] | None = None,
    active_right_reason: BlockingReason | None = None,
    unknown_effect_code: bool = False,
    unverified_dependencies: tuple[str, ...] = (),
) -> dict[str, Any]:
    details = dict(item.details)
    if disposition is not None:
        return _result(
            status="resolved",
            resolved=True,
            blocking=False,
            allowed_actions=(),
            recommendation="已处置，等待最终用户关闭决定",
            next_action="等待路标关闭决定",
            owner=item.owner,
            impact=item.impact,
            deadline=item.deadline,
            evidence_refs=tuple(item.evidence_refs),
            user_visible=False,
            details=details,
            disposition=disposition,
        )
    if (item.status in _TERMINAL_STATUSES and not item.has_obligation
            and not item.rework_pending and not details.get("open") and not details.get("obligations")):
        return _result(
            status="resolved",
            resolved=True,
            blocking=False,
            allowed_actions=(),
            recommendation="已完成，保留结论与引用",
            next_action="",
            owner=item.owner,
            impact=item.impact,
            deadline=item.deadline,
            evidence_refs=tuple(item.evidence_refs),
            user_visible=False,
            details=details,
        )
    reasons: list[BlockingReason] = []
    if active_right_reason is not None:
        reasons.append(active_right_reason)
    if item.active_right and active_right_reason is None:
        reasons.append(
            _reason(
                "ACTIVE_EXECUTION_RIGHT",
                f"事项 {item.item_id} 仍有有效执行权",
                item.item_id,
                rule="SPEC-R5-EXIT 关闭前撤权并核对在途",
                alternative="撤销未消费许可并核对在途",
                remediation="撤销执行权后继续处置",
            )
        )
    if item.unknown_effect or unknown_effect_code:
        reasons.append(
            _reason(
                "UNKNOWN_EXTERNAL_EFFECT",
                f"事项 {item.item_id} 存在未明外部效果",
                item.item_id,
                rule="SPEC-R5-EXIT 未知先查证",
                alternative="先查证外部效果",
                remediation="查证在途效果后继续",
            )
        )
    missing_basis = details.get("missing_basis") or []
    if missing_basis:
        supplement_owner = details.get("supplement_owner") or item.owner or "manager"
        reverify = details.get("reverify_method") or "补齐依据后按当前门复验"
        reasons.append(
            _reason(
                "INPUT_GAP",
                f"事项 {item.item_id} 缺少续办依据：{', '.join(map(str, missing_basis))}",
                item.item_id,
                rule="CHG-0042 缺续办依据须显示补件或复验责任",
                alternative=reverify,
                remediation=f"由 {supplement_owner} 补件或复验：{reverify}",
                details={"missing_basis": list(missing_basis), "supplement_owner": supplement_owner},
            )
        )
    for fact_id in unverified_dependencies:
        reasons.append(
            _reason(
                "UNVERIFIED_EXTERNAL_FACT",
                f"事项 {item.item_id} 的处置依赖未核实外部结果 {fact_id}",
                item.item_id,
                rule="CHG-0042 只暂停相应处置及依赖该事实的退出",
                alternative="先查证对应外部结果",
                remediation=f"核实 {fact_id} 后再处置",
                details={"fact_id": fact_id},
            )
        )
    hard_blocking = bool(reasons)
    if not reasons:
        reasons.append(
            _reason(
                "UNRESOLVED_RESPONSIBILITY",
                f"开放责任 {item.item_id} 尚未处置（{item.title}）",
                item.item_id,
                rule="SPEC-R5-EXIT 开放责任须逐项处置；未决留在当前阶段",
                alternative="保留、转交或按异常单项确认终止",
                remediation="选择收尾处置并提交回执",
                details={"owner": item.owner, "next_action": item.next_action},
            )
        )
    actions: list[str] = ["keep", "transfer", "terminate"]
    recommendable = not hard_blocking
    recommended = "keep" if (item.owner and item.deadline) else "transfer"
    if not recommendable:
        recommendation = reasons[0].message + "；先解除阻塞再推荐处置"
        recommended = None
    else:
        recommendation = "迁入有接收人的开放持续队列或转交后继，不暗启下一 R"
    return _result(
        status="blocking",
        resolved=False,
        blocking=True,
        blocking_reasons=tuple(reasons),
        allowed_actions=tuple(actions),
        recommendation=recommendation,
        recommendable=recommendable,
        recommended_action=recommended,
        alternatives=tuple(a for a in actions if a != recommended),
        next_action=item.next_action or ("补齐续办依据" if missing_basis else "选择收尾处置"),
        owner=item.owner,
        impact=item.impact,
        deadline=item.deadline,
        evidence_refs=tuple(item.evidence_refs),
        details=details,
    )


def evaluate_legacy(
    card: LegacyCardRecord, *, disposition: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    classified = classify_legacy_card(card)
    details = dict(card.details)
    details.update(
        {
            "reason": classified["reason"],
            "next_owner": classified["next_owner"],
            "evidence_refs": list(card.evidence_refs),
            "replacement_verified": card.replacement_verified,
            "successor": card.successor,
            "rework_pending": card.rework_pending,
            "formal_disposition": card.formal_disposition,
        }
    )
    if disposition is not None:
        overrides = dict(disposition)
        override_classification = overrides.get("classification")
        return _result(
            status="resolved",
            resolved=True,
            blocking=False,
            allowed_actions=(),
            recommendation=overrides.get("recommendation")
            or "已处置，保留原结果与证据于内部审计，不进入用户交接",
            next_action="等待路标关闭决定",
            owner=overrides.get("owner") or classified["next_owner"],
            impact=card.impact,
            deadline=card.deadline,
            evidence_refs=tuple(card.evidence_refs),
            user_visible=False,
            classification=override_classification or classified["classification"],
            original_result=classified["original_result"],
            details=details,
        )
    return _result(
        status="resolved" if classified["resolved"] else "blocking",
        resolved=classified["resolved"],
        blocking=classified["blocking"],
        blocking_reasons=classified["blocking_reasons"],
        allowed_actions=classified["allowed_actions"],
        recommendation=classified["recommendation"],
        recommendable=classified["resolved"] or classified["classification"] == "rejected_unresolved",
        recommended_action=(
            "transfer"
            if classified["classification"] == "rejected_unresolved"
            else None
        ),
        alternatives=(
            ("keep", "terminate", "verify")
            if classified["classification"] == "rejected_unresolved"
            else ()
        ),
        next_action=card.next_action
        or (
            "补充替代核验或另行处置"
            if classified["classification"] == "superseded_unverified"
            else "处理未决拒绝"
            if classified["classification"] == "rejected_unresolved"
            else ""
        ),
        owner=classified["next_owner"],
        impact=card.impact,
        deadline=card.deadline,
        evidence_refs=tuple(card.evidence_refs),
        user_visible=classified["user_visible"],
        classification=classified["classification"],
        original_result=classified["original_result"],
        details=details,
    )


def evaluate_pilot(
    pilot: PilotRecord,
    *,
    disposition: Mapping[str, Any] | None = None,
    override: Mapping[str, Any] | None = None,
    active_right: bool = False,
) -> dict[str, Any]:
    details = dict(pilot.details)
    if disposition is not None:
        return _result(
            status="resolved",
            resolved=True,
            user_visible=False,
            owner=pilot.owner,
            impact=pilot.impact,
            deadline=pilot.deadline,
            evidence_refs=tuple(pilot.evidence_refs),
            recommendation="试点已处置",
            details=details,
        )
    status = str(get_field(override, "status", pilot.status) or pilot.status)
    receiver = get_field(override, "continuation_receiver", pilot.continuation_receiver)
    confirmed = get_field(override, "continuation_confirmed", pilot.continuation_confirmed) is True
    release_evidence = tuple(get_field(override, "release_evidence", pilot.release_evidence) or ())
    if status == "released" and release_evidence:
        resolved = True
        reasons: tuple[BlockingReason, ...] = ()
    elif status == "continued" and receiver and confirmed:
        resolved = True
        reasons = ()
    else:
        resolved = False
        reasons_list: list[BlockingReason] = [
            _reason(
                "PILOT_UNRESOLVED",
                f"试点 {pilot.pilot_id} 未解除且缺少续管回执",
                pilot.pilot_id,
                rule="SPEC-R5-EXIT 解除试点或取得续管回执",
                alternative="提供解除试点证据或续管接收确认，或转交/保留/确认终止",
                remediation="解除试点并留存回执，或取得有接收人的续管确认",
                details={"status": status, "continuation_receiver": receiver},
            )
        ]
        if active_right:
            reasons_list.append(
                _reason(
                    "ACTIVE_EXECUTION_RIGHT",
                    f"试点 {pilot.pilot_id} 仍有有效执行权",
                    pilot.pilot_id,
                    rule="SPEC-R5-EXIT 关闭前撤权并核对在途",
                    alternative="先撤销试点执行权并核对在途",
                    remediation="撤销执行权后继续处置",
                )
            )
        reasons = tuple(reasons_list)
    return _result(
        status="resolved" if resolved else "blocking",
        resolved=resolved,
        blocking=not resolved,
        blocking_reasons=reasons,
        allowed_actions=() if resolved else ("verify", "keep", "transfer", "terminate"),
        recommendation="解除试点或取得续管回执" if not resolved else "试点责任已了结",
        recommendable=resolved,
        recommended_action=None if not resolved else None,
        alternatives=() if resolved else ("keep", "transfer", "terminate", "verify"),
        next_action="" if resolved else pilot.next_action,
        owner=pilot.owner,
        impact=pilot.impact,
        deadline=pilot.deadline,
        evidence_refs=tuple(pilot.evidence_refs),
        user_visible=not resolved,
        details=details,
    )


def evaluate_execution_right(
    right: ExecutionRight, *, disposition: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    details = dict(right.details)
    if disposition is not None:
        return _result(
            status="resolved",
            resolved=True,
            user_visible=False,
            owner=right.owner,
            evidence_refs=tuple(right.evidence_refs),
            recommendation="权利已撤销并核对在途",
            details=details,
            classification="revoked",
        )
    if right.active is False or right.revoked is True:
        return _result(
            status="resolved",
            resolved=True,
            blocking=False,
            user_visible=False,
            owner=right.owner,
            evidence_refs=tuple(right.evidence_refs),
            recommendation="旧授权/已撤销权利不用于本次关闭，忽略",
            details=details,
            classification="ignored_old_authorization",
        )
    reason = _reason(
        "ACTIVE_EXECUTION_RIGHT",
        f"存在有效执行权/在途授权 {right.right_id}（{right.kind}）",
        right.right_id,
        rule="SPEC-R5-EXIT 进入收尾后撤权并核对在途",
        alternative="撤销该权利并核对在途效果",
        remediation="调用 revoke 并提交撤权与在途核对回执",
        details={"kind": right.kind, "task_ref": right.task_ref, "owner": right.owner},
    )
    return _result(
        status="blocking",
        resolved=False,
        blocking=True,
        blocking_reasons=(reason,),
        allowed_actions=("revoke",),
        recommendation="先撤销有效执行权并核对在途，不得带着有效权利关闭",
        recommendable=False,
        recommended_action=None,
        alternatives=("revoke",),
        next_action="撤销未消费许可并核对在途",
        owner=right.owner,
        impact=right.scope,
        evidence_refs=tuple(right.evidence_refs),
        user_visible=True,
        details=details,
    )


def evaluate_in_flight(
    effect: InFlightEffect, *, disposition: Mapping[str, Any] | None = None, override: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    details = dict(effect.details)
    if disposition is not None:
        return _result(
            status="resolved",
            resolved=True,
            user_visible=False,
            owner=effect.owner,
            evidence_refs=tuple(effect.evidence_refs),
            recommendation="在途效果已查证",
            details=details,
        )
    status = str(get_field(override, "status", effect.status) or effect.status)
    if status in {"confirmed", "drained", "resolved"}:
        return _result(
            status="resolved",
            resolved=True,
            blocking=False,
            user_visible=False,
            owner=effect.owner,
            evidence_refs=tuple(effect.evidence_refs),
            recommendation="在途效果已查证",
            details=details,
            classification=status,
        )
    reason = _reason(
        "UNKNOWN_EXTERNAL_EFFECT",
        f"在途效果 {effect.effect_id} 状态未明：{effect.description or effect.title}",
        effect.effect_id,
        rule="SPEC-R5-EXIT 未知先查证",
        alternative="先查证实际目标并登记核实结果",
        remediation="核实外部效果后以 verify 提交状态（confirmed/drained）",
        details={"status": status, "reference": effect.reference},
    )
    return _result(
        status="blocking",
        resolved=False,
        blocking=True,
        blocking_reasons=(reason,),
        allowed_actions=("verify",),
        recommendation="先查证在途效果，不得推定成功或失败",
        recommendable=False,
        recommended_action=None,
        alternatives=("verify",),
        next_action=effect.description or "查证在途效果",
        owner=effect.owner,
        impact=effect.description,
        evidence_refs=tuple(effect.evidence_refs),
        user_visible=True,
        details=details,
    )


def evaluate_branch(
    branch: MaintenanceBranch,
    *,
    disposition: Mapping[str, Any] | None = None,
    override: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    details = dict(branch.details)
    if disposition is not None:
        return _result(
            status="resolved",
            resolved=True,
            user_visible=False,
            owner="manager",
            evidence_refs=tuple(branch.evidence_refs),
            recommendation="维护分支合并事实已核实",
            details=details,
            classification="branch_verified",
        )
    from_ref = str(get_field(override, "from_ref", branch.from_ref) or "")
    to_ref = str(get_field(override, "to_ref", branch.to_ref) or "")
    merge_commit = get_field(override, "merge_commit", branch.merge_commit)
    conflicts = tuple(get_field(override, "conflicts", branch.conflicts) or ())
    resolved_by = get_field(override, "resolved_by", branch.resolved_by)
    reviewed_by = get_field(override, "reviewed_by", branch.reviewed_by)
    problems: list[str] = []
    if not from_ref:
        problems.append("from 缺失")
    if not to_ref:
        problems.append("to 缺失")
    if not str(merge_commit or "").strip():
        problems.append("merge_commit 缺失")
    if conflicts or branch.conflicts:
        if not str(resolved_by or "").strip():
            problems.append("conflicts 缺少 resolved_by")
        if not str(reviewed_by or "").strip():
            problems.append("conflicts 缺少 reviewed_by")
    if problems:
        reason = _reason(
            "BRANCH_UNVERIFIED",
            f"维护分支 {branch.branch_id} 未核实：{'；'.join(problems)}",
            branch.branch_id,
            rule="SPEC-R5-EXIT 维护分支未核停交接",
            alternative="补齐 from/to/merge_commit/conflicts/resolved_by/reviewed_by 并复核",
            remediation="核实合并事实后以 verify 提交完整记录",
            details={"problems": problems, "conflicts": list(conflicts)},
        )
        return _result(
            status="blocking",
            resolved=False,
            blocking=True,
            blocking_reasons=(reason,),
            allowed_actions=("verify",),
            recommendation="先核实维护分支合并与冲突处置，未核停交接",
            recommendable=False,
            recommended_action=None,
            alternatives=("verify",),
            next_action="核对 from/to/merge_commit 与冲突复核",
            owner="manager",
            impact=f"分支 {branch.branch_id} 合并证据未核实",
            evidence_refs=tuple(branch.evidence_refs),
            user_visible=True,
            details={"problems": problems, **details},
        )
    return _result(
        status="resolved",
        resolved=True,
        blocking=False,
        user_visible=False,
        owner="manager",
        evidence_refs=tuple(branch.evidence_refs),
        recommendation="维护分支已核实",
        details=details,
        classification="branch_verified",
    )


def _release_step_reasons(
    rel: ReleaseRecord, problems: tuple[dict[str, Any], ...] | list[dict[str, Any]]
) -> tuple[BlockingReason, ...]:
    reasons: list[BlockingReason] = []
    for problem in problems:
        reasons.append(
            _reason(
                str(problem.get("code") or "RELEASE_UNKNOWN"),
                f"发布 {rel.release_id} 步骤 {problem.get('step_id')} 不可作为已核实事实："
                f"{problem.get('reason')}（status={problem.get('status')}, verified={problem.get('verified')}）",
                rel.release_id,
                rule="SPEC-R5-EXIT 已发布只引用核实清单；未知先查证；部分成功保留已核实逐步事实",
                alternative="先查证未知/未核实步骤，或更正真实发布状态",
                remediation="补齐已核实步骤事实后重新 verify",
                details={"step": problem, "version": rel.version},
            )
        )
    return tuple(reasons)


def _remediation_acceptance(
    rel: ReleaseRecord, override: Mapping[str, Any] | None
) -> dict[str, Any] | None:
    """Only a verified acceptance (receipt/disposition) contains remediation."""

    override_map = override if isinstance(override, Mapping) else {}
    details = rel.details if isinstance(rel.details, Mapping) else {}
    raw_acceptance = details.get("remediation_acceptance")
    acceptance = raw_acceptance if isinstance(raw_acceptance, Mapping) else {}
    owner = str(
        get_field(override_map, "remediation_owner", rel.remediation_owner)
        or acceptance.get("owner")
        or ""
    ).strip()
    if not owner:
        return None
    accepted_owner = str(acceptance.get("owner") or "").strip()
    if accepted_owner and accepted_owner != owner:
        return None
    verified_by = str(
        override_map.get("verified_by") or acceptance.get("verified_by") or ""
    ).strip()
    verified_at = override_map.get("verified_at")
    if verified_at in (None, ""):
        verified_at = acceptance.get("verified_at")
    if not verified_by or verified_at in (None, ""):
        return None
    return {
        "owner": owner,
        "verified_by": verified_by,
        "verified_at": str(verified_at),
        "source": str(
            override_map.get("acceptance_source")
            or acceptance.get("source")
            or "verified-receipt"
        ),
    }


def evaluate_release(
    rel: ReleaseRecord,
    *,
    disposition: Mapping[str, Any] | None = None,
    override: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    details = dict(rel.details)
    status = str(get_field(override, "status", rel.status) or rel.status)
    verified = get_field(override, "verified", rel.verified) is True
    manifest_digest = get_field(override, "manifest_digest", rel.manifest_digest)
    receipts = release_receipts(get_field(override, "receipts", rel.receipts))
    steps = get_field(override, "steps", None)
    if steps is None:
        steps = rel.steps
    remediation_owner = get_field(override, "remediation_owner", rel.remediation_owner)
    remediation = _remediation_acceptance(rel, override)
    if remediation is not None:
        remediation_owner = remediation["owner"]
    reasons: list[BlockingReason] = []
    if status == "unpublished":
        problems = release_step_problems(steps, mode="unpublished")
        reasons.extend(_release_step_reasons(rel, problems))
        if not verified or (receipts and not steps):
            reasons.append(_reason(
                "RELEASE_UNKNOWN", "未发布结论未核实或存在未解释的发布回执",
                rel.release_id, rule="未知先查证，不能凭顶层状态清除已发生的步骤",
                alternative="核实真实发布情况与逐步结果",
            ))
        if reasons:
            return _result(
                status="blocking", blocking=True, blocking_reasons=tuple(reasons),
                allowed_actions=("verify",), recommendable=False,
                recommendation="核实未发布结论和逐步事实", next_action="查证真实发布回执",
                owner=remediation_owner or "manager", details=details,
            )
        return _result(
            status="resolved",
            resolved=True,
            blocking=False,
            allowed_actions=(),
            recommendation="首发前保持未发布，不伪造首发",
            owner=rel.remediation_owner or "manager",
            impact="未发布",
            user_visible=False,
            classification="release_unpublished",
            details=details,
        )
    if status == "unknown":
        reasons.append(
            _reason(
                "RELEASE_UNKNOWN",
                f"发布记录 {rel.release_id} 回执未知，先查证",
                rel.release_id,
                rule="SPEC-R5-EXIT 发布回执未知先查证",
                alternative="查证实际目标与回执后提交 verify",
                remediation=f"由 {remediation_owner or 'manager'} 查证发布事实",
                details={"version": rel.version},
            )
        )
        return _result(
            status="blocking",
            resolved=False,
            blocking=True,
            blocking_reasons=tuple(reasons),
            allowed_actions=("verify",),
            recommendation="先查证未知发布回执，不得推定成功或失败",
            recommendable=False,
            recommended_action=None,
            alternatives=("verify",),
            next_action="查证真实发布回执",
            owner=remediation_owner or "manager",
            impact=f"发布 {rel.version} 状态未知",
            evidence_refs=tuple(rel.evidence_refs),
            user_visible=True,
            details=details,
        )
    if status == "published":
        problems = release_step_problems(steps, mode="published")
        reasons.extend(_release_step_reasons(rel, problems))
        proof = (
            receipts
            or verified_step_receipts(steps, mode="published")
        )
        version = get_field(override, "version", rel.version)
        if not verified or not str(manifest_digest or "").strip() or not proof or not str(version or "").strip():
            code = "NO_FIRST_RELEASE_PROOF" if rel.first_release else "RELEASE_UNVERIFIED"
            reasons.append(
                _reason(
                    code,
                    f"发布 {rel.version} 声称已发布但缺少核实清单或回执",
                    rel.release_id,
                    rule="SPEC-R5-EXIT 已发布只引用核实清单，无首发凭证不得写已发布",
                    alternative="补充核实清单与真实回执；无法核实则按 unknown 查证",
                    remediation="补充 manifest_digest/核实回执，或更正真实状态",
                    details={"first_release": rel.first_release},
                )
            )
        if reasons:
            return _result(
                status="blocking",
                resolved=False,
                blocking=True,
                blocking_reasons=tuple(reasons),
                allowed_actions=("verify",),
                recommendation="不得把未核实发布写为已发布；先查证",
                recommendable=False,
                recommended_action=None,
                alternatives=("verify",),
                next_action="核实发布清单与回执",
                owner=remediation_owner or "manager",
                impact=f"发布 {rel.version} 未核实",
                evidence_refs=tuple(rel.evidence_refs),
                user_visible=True,
                details=details,
            )
        return _result(
            status="resolved",
            resolved=True,
            blocking=False,
            allowed_actions=(),
            recommendation="已核实发布，仅引用核实清单与逐步回执",
            owner=remediation_owner or "manager",
            impact="已发布",
            evidence_refs=tuple(rel.evidence_refs),
            user_visible=False,
            classification="release_published",
            details=details,
        )
    if status == "partial":
        problems = release_step_problems(steps, mode="partial")
        reasons.extend(_release_step_reasons(rel, problems))
        if not verified:
            reasons.append(
                _reason(
                    "RELEASE_UNVERIFIED",
                    f"部分成功发布 {rel.release_id} 的核验依据不足",
                    rel.release_id,
                    rule="SPEC-R5-EXIT 已发布只引用核实清单",
                    alternative="补充核实依据或更正真实状态",
                    remediation="核实部分成功事实后重新 verify",
                    details={"version": rel.version},
                )
            )
        if remediation is None:
            reasons.append(
                _reason(
                    "UNCONTAINED_REMEDIATION",
                    f"部分成功发布 {rel.release_id} 缺少已核实的遗留修复承接"
                    "（仅自报 owner/期限/证据不足以认定）",
                    rel.release_id,
                    rule="SPEC-R5-EXIT 遗留修复须有持久可核实的接收证据",
                    alternative="提供持久可核实的接收证据（核验人、时间与证据）后再关闭",
                    remediation="补充经核实的 remediation_acceptance / 持久 disposition",
                    details={
                        "version": rel.version,
                        "reported_owner": str(remediation_owner or "").strip() or None,
                    },
                )
            )
        if not receipts and not verified_step_receipts(steps, mode="partial"):
            reasons.append(
                _reason(
                    "RELEASE_UNKNOWN",
                    f"部分成功发布 {rel.release_id} 缺少逐步事实",
                    rel.release_id,
                    rule="SPEC-R5-EXIT 部分成功保留逐步事实",
                    alternative="补齐逐步骤回执或先查证",
                    remediation="补充步骤回执",
                )
            )
        if reasons:
            return _result(
                status="blocking",
                resolved=False,
                blocking=True,
                blocking_reasons=tuple(reasons),
                allowed_actions=("verify",),
                recommendation="先查证未知步骤并落实遗留修复承接",
                recommendable=False,
                recommended_action=None,
                alternatives=("verify",),
                next_action="补齐逐步事实与修复承接",
                owner=remediation_owner or "manager",
                impact=f"发布 {rel.version} 部分成功",
                evidence_refs=tuple(rel.evidence_refs),
                user_visible=True,
                details=details,
            )
        return _result(
            status="resolved",
            resolved=True,
            blocking=False,
            allowed_actions=(),
            recommendation="保留部分成功的逐步事实与修复承接",
            owner=remediation_owner or "manager",
            impact=f"发布 {rel.version} 部分成功，遗留修复由 {remediation_owner} 承接",
            evidence_refs=tuple(rel.evidence_refs),
            user_visible=False,
            classification="release_partial",
            details=details,
        )
    reasons.append(
        _reason(
            "RELEASE_UNKNOWN",
            f"发布记录 {rel.release_id} 状态不可识别：{status}",
            rel.release_id,
            rule="SPEC-R5-EXIT 未知先查证",
            alternative="核实真实状态后登记",
            remediation="核实发布回执",
        )
    )
    return _result(
        status="blocking",
        resolved=False,
        blocking=True,
        blocking_reasons=tuple(reasons),
        allowed_actions=("verify",),
        recommendation="核实发布真实状态",
        recommendable=False,
        next_action="查证发布状态",
        owner=rel.remediation_owner or "manager",
        evidence_refs=tuple(rel.evidence_refs),
        user_visible=True,
        details=details,
    )


def evaluate_evidence(
    ev: EvidenceRecord, *, disposition: Mapping[str, Any] | None = None, override: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    details = dict(ev.details)
    if ev.alias and "alias" not in details:
        details["alias"] = ev.alias
    if disposition is not None:
        preserved = get_field(override, "preserved", True) is True
        verified = get_field(override, "verified", True) is True
        return _result(
            status="resolved" if preserved and verified else "blocking",
            resolved=preserved and verified,
            blocking=not (preserved and verified),
            user_visible=False if preserved and verified else True,
            owner=ev.owner,
            evidence_refs=tuple(ev.evidence_refs),
            recommendation="证据已保全" if preserved and verified else "证据仍缺失",
            details=details,
        )
    preserved = get_field(override, "preserved", ev.preserved) is True
    verified = get_field(override, "verified", ev.verified) is True
    if preserved and verified and ev.has_reference(override):
        return _result(
            status="resolved",
            resolved=True,
            blocking=False,
            allowed_actions=(),
            recommendation="证据已保全",
            owner=ev.owner,
            evidence_refs=tuple(ev.evidence_refs),
            user_visible=True,
            details=details,
        )
    reasons = [
        _reason(
            "EVIDENCE_MISSING",
            f"必要证据 {ev.evidence_id} 未保全或未核实",
            ev.evidence_id,
            rule="SPEC-R5-EXIT 证据保全清单核对",
            alternative="补件、换已核副本或复验后以 verify 登记",
            remediation=f"由 {ev.owner} 补齐或复验证据，无法恢复须明确按损失处置",
            details={"preserved": preserved, "verified": verified, "required": ev.required},
        )
    ] if ev.required else []
    return _result(
        status="blocking" if reasons else "resolved",
        resolved=not reasons,
        blocking=bool(reasons),
        blocking_reasons=tuple(reasons),
        allowed_actions=("verify", "terminate") if reasons else (),
        recommendation="先保全必要证据；缺证不得放行或按损失明确处置"
        if reasons
        else "证据已保全",
        recommendable=not reasons,
        recommended_action=None,
        alternatives=("verify", "terminate") if reasons else (),
        next_action="补齐或复验证据" if reasons else "",
        owner=ev.owner,
        impact="证据保全缺口" if reasons else "",
        evidence_refs=tuple(ev.evidence_refs),
        user_visible=bool(reasons),
        details=details,
    )


def evaluate_external_fact(
    fact: ExternalFact, *, disposition: Mapping[str, Any] | None = None, override: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    details = dict(fact.details)
    if disposition is not None:
        return _result(
            status="resolved",
            resolved=True,
            user_visible=False,
            owner=fact.owner,
            evidence_refs=tuple(fact.evidence_refs),
            recommendation="外部事实已查证",
            details=details,
        )
    status = str(get_field(override, "status", fact.status) or fact.status)
    if status == "verified":
        return _result(
            status="resolved",
            resolved=True,
            blocking=False,
            user_visible=False,
            owner=fact.owner,
            evidence_refs=tuple(fact.evidence_refs),
            recommendation="外部事实已核实",
            details=details,
        )
    reasons = (
        _reason(
            "UNVERIFIED_EXTERNAL_FACT",
            f"外部结果 {fact.fact_id} 未核实：{fact.title}",
            fact.fact_id,
            rule="CHG-0042 未核实外部结果先查证",
            alternative="先查证并提交 verify",
            remediation=f"由 {fact.owner} 核实并登记依据",
            details={"status": status, "blocks_exit": fact.blocks_exit},
        ),
    )
    return _result(
        status="blocking" if fact.blocks_exit else "unresolved",
        resolved=False,
        blocking=bool(fact.blocks_exit),
        blocking_reasons=reasons,
        allowed_actions=("verify",),
        recommendation="先查证未核实外部结果，不推定结果",
        recommendable=False,
        recommended_action=None,
        alternatives=("verify",),
        next_action="查证外部结果",
        owner=fact.owner,
        impact=fact.impact,
        evidence_refs=tuple(fact.evidence_refs),
        user_visible=True,
        details=details,
    )


def evaluate_main_handoff(
    main: MainHandoff | None,
    *,
    disposition: Mapping[str, Any] | None = None,
    override: Mapping[str, Any] | None = None,
    default_steward: str = "manager",
) -> dict[str, Any]:
    base = main or MainHandoff(steward=default_steward)
    details = dict(base.details)
    effective = {
        "recipient": get_field(override, "recipient", base.recipient),
        "commit": get_field(override, "commit", base.commit),
        "confirmed": get_field(override, "confirmed", base.confirmed) is True,
        "confirmed_at": get_field(override, "confirmed_at", base.confirmed_at),
        "steward": get_field(override, "steward", base.steward or default_steward),
        "evidence_refs": tuple(get_field(override, "evidence_refs", base.evidence_refs) or ()),
    }
    if disposition is not None:
        complete = bool(
            str(effective["recipient"] or "").strip()
            and str(effective["commit"] or "").strip()
            and effective["confirmed"]
        )
        return _result(
            status="resolved" if complete else "blocking",
            resolved=complete,
            blocking=not complete,
            user_visible=False if complete else True,
            owner=str(effective["recipient"] or effective["steward"] or default_steward),
            recommendation="main 交接已确认" if complete else "main 交接仍不完整",
            details={"main_receipt": effective, **details},
        )
    recipient_ok = bool(str(effective["recipient"] or "").strip())
    commit_ok = bool(str(effective["commit"] or "").strip())
    confirmed_ok = effective["confirmed"] is True
    if recipient_ok and commit_ok and confirmed_ok:
        return _result(
            status="resolved",
            resolved=True,
            blocking=False,
            allowed_actions=(),
            recommendation="main 接收人、提交和确认已记录",
            owner=str(effective["recipient"]),
            user_visible=False,
            details={"main_receipt": effective, **details},
            classification="main_handoff_confirmed",
        )
    problems = []
    if not recipient_ok:
        problems.append("无 main 接收人")
    if not commit_ok:
        problems.append("缺 main 提交")
    if not confirmed_ok:
        problems.append("未取得接收确认")
    reason = _reason(
        "MAIN_HANDOFF_INCOMPLETE",
        f"main 交接未完成：{'；'.join(problems)}；暂留受管人 {effective['steward']}",
        "main-handoff",
        rule="SPEC-R5-EXIT 未完成交接不能关闭，无接手暂留受管人",
        alternative="补充 main 接收人、提交与确认后再关闭",
        remediation="以 verify 提交 MainHandoffReceipt 或补齐接收人/提交/确认",
        details={"problems": problems, "steward": effective["steward"]},
    )
    return _result(
        status="blocking",
        resolved=False,
        blocking=True,
        blocking_reasons=(reason,),
        allowed_actions=("verify",),
        recommendation="未完成 main 交接不能关闭；无接手暂留受管人",
        recommendable=False,
        recommended_action=None,
        alternatives=("verify",),
        next_action="记录 main 接收人、提交和确认",
        owner=str(effective["recipient"] or effective["steward"] or default_steward),
        impact=f"main 交接缺口；暂留受管人 {effective['steward']}",
        evidence_refs=effective["evidence_refs"],
        user_visible=True,
        details={"main_receipt": effective, **details},
    )

"""Legacy record classification and rebuilt exit checks (MFP-0156, CHG-0042)."""

from __future__ import annotations

from typing import Any

from .models import (
    BlockingReason,
    EvidenceRecord,
    ExitWorldSnapshot,
    ExternalFact,
    ImportedItem,
    ImportedProjectState,
    LegacyCardRecord,
    MainHandoff,
    RebuildExitReport,
    RebuildSupplementResponsibility,
    ReleaseRecord,
    ResponsibilityItem,
    SnapshotWatermark,
    release_receipts,
)

_TERMINAL_ITEM_STATUSES = frozenset(
    {"done", "closed", "completed", "accepted", "resolved", "cancelled", "disposed"}
)


def _is_open_item(status: Any) -> bool:
    return str(status or "open").strip().lower() not in _TERMINAL_ITEM_STATUSES


def classify_legacy_card(card: LegacyCardRecord) -> dict[str, Any]:
    """Classify a historical card without relying on fixed IDs.

    Distinguished outcomes:
    - superseded_verified: replacement verified with basis/evidence -> disposed
    - superseded_unverified: replacement claimed but not verified -> blocks
    - rejected_resolved: rejection formally disposed, no pending rework -> disposed
    - rejected_unresolved: rejection still pending rework/decision -> blocks
    - closed_result: closed accepted/completed result with no remaining obligation
    - open_legacy: anything else still open
    """
    evidence_refs = tuple(card.evidence_refs)
    original_result = card.original_result or ("rejected" if card.rejected else "open")
    evidence_or_basis = bool(card.verification_basis.strip() or evidence_refs)

    if card.successor is not None or (not card.rejected and card.original_result == "superseded"):
        successor = (card.successor or "").strip()
        if (
            successor
            and successor != card.card_id
            and card.replacement_verified is True
            and evidence_or_basis
            and not card.rework_pending
            and not card.has_obligation
            and not card.rejected
        ):
            return {
                "classification": "superseded_verified",
                "resolved": True,
                "blocking": False,
                "blocking_reasons": (),
                "allowed_actions": (),
                "next_owner": card.successor_owner or card.owner,
                "reason": card.reason or card.verification_basis or "替代关系已核实",
                "original_result": original_result,
                "user_visible": False,
                "recommendation": "已核实替代，原结果与证据留存于内部审计，不进入用户交接",
            }
        reasons: list[BlockingReason] = []
        if not successor:
            code_detail = "缺少替代后继"
        elif successor == card.card_id:
            code_detail = "替代后继与源卡相同"
        elif card.replacement_verified is not True:
            code_detail = "替代关系尚未核实"
        elif not evidence_or_basis:
            code_detail = "缺少替代核验依据或证据"
        elif card.rework_pending or card.has_obligation:
            code_detail = "替代后仍有未完成义务"
        else:
            code_detail = "替代记录不完整"
        reasons.append(
            BlockingReason(
                code="LEGACY_REPLACEMENT_UNVERIFIED",
                message=f"历史卡 {card.card_id} 的替代关系未核实：{code_detail}",
                target=card.card_id,
                rule="SPEC-R5-EXIT/MFP-0156 未核实替代继续阻止退出",
                alternative="补充替代核验并选择 verify，或转交/保留/按异常单项确认终止",
                remediation="补充替代核验依据，或选择转交/保留/终止处置",
                details={"card_id": card.card_id, "successor": successor},
            )
        )
        return {
            "classification": "superseded_unverified",
            "resolved": False,
            "blocking": True,
            "blocking_reasons": tuple(reasons),
            "allowed_actions": ("verify", "transfer", "keep", "terminate"),
            "next_owner": card.successor_owner or card.owner,
            "reason": code_detail,
            "original_result": original_result,
            "user_visible": True,
            "recommendation": "先核实替代关系；未核实前不得从交接中移除",
        }

    if card.rejected or card.original_result == "rejected":
        resolved = (
            card.rejection_resolved is True
            and card.formal_disposition is True
            and not card.rework_pending
            and not card.has_obligation
        )
        if resolved:
            return {
                "classification": "rejected_resolved",
                "resolved": True,
                "blocking": False,
                "blocking_reasons": (),
                "allowed_actions": (),
                "next_owner": card.owner,
                "reason": card.reason or "拒绝已有正式处置依据",
                "original_result": "rejected",
                "user_visible": False,
                "recommendation": "拒绝后已决，保持拒绝原结果，不改成已验收，不进入用户交接",
            }
        reasons = [
            BlockingReason(
                code="LEGACY_UNRESOLVED",
                message=(
                    f"历史卡 {card.card_id} 的拒绝仍待处理"
                    f"（rework_pending={card.rework_pending}, "
                    f"formal_disposition={card.formal_disposition}, "
                    f"rejection_resolved={card.rejection_resolved}, "
                    f"has_obligation={card.has_obligation}）"
                ),
                target=card.card_id,
                rule="SPEC-R5-EXIT/MFP-0156 未决拒绝必须先解决",
                alternative="完成正式拒绝处置或转交/保留未完成工作，异常终止需逐项用户确认",
                remediation="处理未决拒绝并提供依据，或将剩余责任转交/保留/确认终止",
                details={
                    "card_id": card.card_id,
                    "rework_pending": card.rework_pending,
                    "has_obligation": card.has_obligation,
                },
            )
        ]
        return {
            "classification": "rejected_unresolved",
            "resolved": False,
            "blocking": True,
            "blocking_reasons": tuple(reasons),
            "allowed_actions": ("verify", "transfer", "keep", "terminate"),
            "next_owner": card.owner,
            "reason": card.reason or "拒绝后仍有待办或缺少正式处置依据",
            "original_result": "rejected",
            "user_visible": True,
            "recommendation": "先解决未决拒绝（最终拒绝须正式依据；拒绝不得改成已验收）",
        }

    if (
        card.original_result in {"accepted", "closed", "completed"}
        and not card.rework_pending
        and not card.has_obligation
    ):
        return {
            "classification": "closed_result",
            "resolved": True,
            "blocking": False,
            "blocking_reasons": (),
            "allowed_actions": (),
            "next_owner": card.owner,
            "reason": card.reason or "已结成果",
            "original_result": original_result,
            "user_visible": False,
            "recommendation": "已结成果只保留有效结论与引用",
        }

    reasons = [
        BlockingReason(
            code="LEGACY_UNRESOLVED",
            message=f"历史卡 {card.card_id} 仍开放或状态不明",
            target=card.card_id,
            rule="SPEC-R5-EXIT 未决事项必须先解决",
            alternative="转交、保留或按异常单项确认终止",
            remediation=card.next_action or "明确责任去向或确认终止",
            details={"card_id": card.card_id, "original_result": original_result},
        )
    ]
    return {
        "classification": "open_legacy",
        "resolved": False,
        "blocking": True,
        "blocking_reasons": tuple(reasons),
        "allowed_actions": ("transfer", "keep", "terminate"),
        "next_owner": card.owner,
        "reason": card.reason or "历史记录仍开放",
        "original_result": original_result,
        "user_visible": True,
        "recommendation": "明确历史遗留责任去向",
    }


def _release_state(releases: tuple[ReleaseRecord, ...], missing: bool) -> str:
    if missing:
        return "unknown"
    states = {r.status for r in releases}
    if "unknown" in states:
        return "unknown"
    if "partial" in states:
        return "partial"
    if "published" in states:
        return "published"
    return "unpublished"


def _releases_summary(releases: tuple[ReleaseRecord, ...]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for rel in releases:
        if rel.status not in {"published", "partial"}:
            continue
        out.append(
            {
                "release_id": rel.release_id,
                "version": rel.version,
                "status": rel.status,
                "manifest_digest": rel.manifest_digest,
                "candidate_id": rel.candidate_id,
                "verified": rel.verified,
                "first_release": rel.first_release,
                "steps": [
                    {
                        "step_id": step.step_id,
                        "action": step.action,
                        "status": step.status,
                        "receipt": step.receipt,
                        "expected": step.expected,
                        "observed": step.observed,
                        "verified": step.verified,
                    }
                    for step in rel.steps
                ],
                "receipts": list(release_receipts(rel.receipts)),
                "evidence_refs": list(rel.evidence_refs),
                "remediation_owner": rel.remediation_owner,
            }
        )
    out.sort(key=lambda r: (r["version"], r["release_id"]))
    return out


def _valid_outcomes(imported: ImportedProjectState) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for outcome in imported.successor_outcomes:
        if outcome.validity != "valid":
            continue
        out.append(
            {
                "outcome_id": outcome.outcome_id,
                "title": outcome.title,
                "conclusion": outcome.conclusion,
                "result": outcome.result,
                "evidence_refs": list(outcome.evidence_refs),
                "applicability": outcome.applicability,
                "outcome_ref": outcome.outcome_ref,
            }
        )
    out.sort(key=lambda o: o["outcome_id"])
    return out


def rebuild_exit_check(imported: ImportedProjectState) -> RebuildExitReport:
    """CHG-0042 rebuilt exit check for imported projects.

    - Uses only valid successor conclusions/references (no old tasks/logs).
    - Ignores old authorizations for this close.
    - Missing continuation basis surfaces supplement/reverify responsibility.
    - Unverified external results pause affected items and dependent exit.
    - Missing release manifest is never treated as unpublished.
    """
    blockers: list[BlockingReason] = []
    old_authorizations: list[str] = list(imported.legacy_authorizations)
    supplements: list[RebuildSupplementResponsibility] = []
    effective: list[dict[str, Any]] = []
    unresolved_risks: list[dict[str, Any]] = []
    affected_by_external: dict[str, list[str]] = {}

    for result in imported.external_results:
        if result.status != "verified":
            for target in result.affects:
                affected_by_external.setdefault(target, []).append(result.result_id)
            if result.blocks_exit:
                blockers.append(
                    BlockingReason(
                        code="UNVERIFIED_EXTERNAL_FACT",
                        message=f"外部结果 {result.result_id} 未核实：{result.title}",
                        target=result.result_id,
                        rule="CHG-0042 未核实外部结果先查证，不推定结果",
                        alternative="先查证外部结果并补 verification 后再决定相关处置与退出",
                        remediation=f"由 {result.owner} 查证并登记核实依据",
                        details={
                            "result_id": result.result_id,
                            "affects": list(result.affects),
                            "status": result.status,
                        },
                    )
                )

    release_state = _release_state(imported.releases, imported.release_manifest_missing)
    if imported.release_manifest_missing:
        blockers.append(
            BlockingReason(
                code="RELEASE_UNKNOWN",
                message="导入项目缺少当前发布清单，不能推定未发布",
                target="release-manifest",
                rule="CHG-0042 缺旧清单不推定未发布，先查证真实发布情况",
                alternative="核实实际发布事实并登记清单；确认未发布后可继续",
                remediation="由 manager 核实真实发布状态并补充清单或查证结果",
                details={"release_manifest_missing": True},
            )
        )
    # Use the same checks as a live exit. checks also imports the legacy
    # classifier, so only resolve these evaluators when rebuilding.
    from .checks import evaluate_main_handoff, evaluate_release

    verified_releases = []
    for rel in imported.releases:
        check = evaluate_release(rel)
        blockers.extend(check["blocking_reasons"])
        if check["blocking"]:
            release_state = "unknown"
        else:
            verified_releases.append(rel)

    def _convert_item(item: ImportedItem, kind_override: str | None = None) -> dict[str, Any]:
        missing = list(item.missing_basis)
        if item.old_authorization:
            old_authorizations.append(item.old_authorization)
        paused_by = affected_by_external.get(item.item_id, [])
        if missing:
            supplement = RebuildSupplementResponsibility(
                item_id=item.item_id,
                kind=item.kind,
                title=item.title,
                owner=item.supplement_owner or item.owner or "manager",
                reason=f"缺少续办依据：{', '.join(missing)}",
                missing_basis=tuple(missing),
                reverify_method=item.reverify_method or "补齐依据后按当前门重新复验",
                deadline=item.deadline,
            )
            supplements.append(supplement)
            blockers.append(
                BlockingReason(
                    code="INPUT_GAP",
                    message=f"事项 {item.item_id} 缺少续办依据：{', '.join(missing)}",
                    target=item.item_id,
                    rule="CHG-0042 缺续办依据须显示补件或复验责任",
                    alternative=supplement.reverify_method,
                    remediation=f"由 {supplement.owner} 补件或复验",
                    details={"missing_basis": missing},
                )
            )
        if item.active_right:
            blockers.append(
                BlockingReason(
                    code="ACTIVE_EXECUTION_RIGHT",
                    message=f"事项 {item.item_id} 仍有有效执行权/授权",
                    target=item.item_id,
                    rule="SPEC-R5-EXIT 关闭前撤权",
                    alternative="撤权并核对在途后继续",
                    remediation="撤销有效权利并核对在途效果",
                )
            )
        if paused_by:
            for result in imported.external_results:
                if result.result_id in paused_by and result.status != "verified":
                    blockers.append(
                        BlockingReason(
                            code="UNVERIFIED_EXTERNAL_FACT",
                            message=(
                                f"事项 {item.item_id} 的处置依赖未核实外部结果 "
                                f"{result.result_id}"
                            ),
                            target=item.item_id,
                            rule="CHG-0042 仅暂停相应处置及依赖该事实的退出",
                            alternative="先查证对应外部结果",
                            remediation=f"由 {result.owner} 核实 {result.result_id}",
                            details={"result_id": result.result_id, "affects": [item.item_id]},
                        )
                    )
        return {
            "item_id": item.item_id,
            "kind": kind_override or item.kind,
            "title": item.title,
            "owner": item.owner,
            "status": item.status,
            "impact": item.impact,
            "next_action": item.next_action,
            "deadline": item.deadline,
            "evidence_refs": list(item.evidence_refs),
            "continuation_basis": list(item.continuation_basis),
            "missing_basis": missing,
            "supplement_owner": item.supplement_owner,
            "reverify_method": item.reverify_method,
            "paused_by": paused_by,
            "never_use_old_authorization": item.old_authorization,
        }

    for item in imported.responsibilities:
        converted = _convert_item(item)
        effective.append(converted)
        if (_is_open_item(item.status) or item.details.get("open")
                or item.details.get("obligations")) and not any(
            b.target == item.item_id
            and b.code
            in {"INPUT_GAP", "ACTIVE_EXECUTION_RIGHT", "UNVERIFIED_EXTERNAL_FACT"}
            for b in blockers
        ):
            blockers.append(
                BlockingReason(
                    code="UNRESOLVED_RESPONSIBILITY",
                    message=f"导入项目仍有开放有效责任：{item.title or item.item_id}",
                    target=item.item_id,
                    rule="SPEC-R5-EXIT 开放责任须逐项处置；未决留在当前阶段",
                    alternative="保留、转交或按异常单项确认终止",
                    remediation=(
                        f"由 {item.owner or 'manager'} "
                        f"{item.next_action or '继续办理或明确处置责任去向'}"
                    ),
                    details={
                        "owner": item.owner or "manager",
                        "next_action": item.next_action or "继续办理或明确处置责任去向",
                        "impact": item.impact,
                        "status": item.status,
                    },
                )
            )
    for item in imported.unresolved_risks:
        converted = _convert_item(item, kind_override=item.kind or "risk")
        unresolved_risks.append(converted)
        if not any(
            b.target == item.item_id
            and b.code
            in {
                "INPUT_GAP",
                "ACTIVE_EXECUTION_RIGHT",
                "UNVERIFIED_EXTERNAL_FACT",
                "UNRESOLVED_RESPONSIBILITY",
            }
            for b in blockers
        ):
            blockers.append(
                BlockingReason(
                    code="LEGACY_UNRESOLVED",
                    message=f"导入项目仍有未决风险：{item.title}",
                    target=item.item_id,
                    rule="CHG-0042 未决风险应显示责任与去向",
                    alternative="明确承接责任或按用户决定处置",
                    remediation=item.next_action or "转交/保留/确认终止",
                    details={"kind": item.kind},
                )
            )

    blockers.extend(evaluate_main_handoff(imported.main_handoff)["blocking_reasons"])

    effective.sort(key=lambda i: i["item_id"])
    unresolved_risks.sort(key=lambda i: i["item_id"])
    old_auth_sorted = tuple(sorted(set(old_authorizations)))
    releases_summary = _releases_summary(tuple(verified_releases))
    outcomes = _valid_outcomes(imported)

    exit_summary = {
        "project": imported.project,
        "roadmap": imported.roadmap,
        "phase": imported.phase,
        "rev": imported.rev,
        "releaseState": release_state,
        "effectiveResponsibilities": len(effective),
        "unresolvedRisks": len(unresolved_risks),
        "supplementResponsibilities": len(supplements),
        "blockers": [b.code for b in blockers],
    }
    unfinished_impact = [
        {"item_id": i["item_id"], "title": i["title"], "impact": i["impact"]}
        for i in effective
    ] + [
        {"item_id": i["item_id"], "title": i["title"], "impact": i["impact"]}
        for i in unresolved_risks
    ]
    snapshot_summary = {
        "exitSummary": exit_summary,
        "unfinishedImpact": unfinished_impact,
        "transitionDecision": {
            "status": "pending" if blockers else "ready",
            "blocking_codes": [b.code for b in blockers],
            "requirements": "用户单独确认路标关闭决定后才进入有效快照",
        },
        "releaseState": release_state,
        "releases": releases_summary,
        "oldAuthorizationsIgnored": list(old_auth_sorted),
    }

    closable = not blockers
    return RebuildExitReport(
        project=imported.project,
        roadmap=imported.roadmap,
        rev=imported.rev,
        phase=imported.phase,
        effective_responsibilities=tuple(effective),
        successor_outcomes=tuple(outcomes),
        unresolved_risks=tuple(unresolved_risks),
        release_state=release_state,
        releases=tuple(releases_summary),
        old_authorizations_ignored=old_auth_sorted,
        supplement_responsibilities=tuple(supplements),
        blockers=tuple(blockers),
        source_recommendations=tuple(imported.recommendations),
        process_records_stay_local=True,
        snapshot_summary=snapshot_summary,
        exit_summary=exit_summary,
        closable=closable,
        details={
            "release_manifest_missing": imported.release_manifest_missing,
            "ignored_outcomes": [
                o.outcome_id
                for o in imported.successor_outcomes
                if o.validity != "valid"
            ],
        },
    )


def imported_to_world(
    imported: ImportedProjectState,
    *,
    main_handoff: MainHandoff | None = None,
    watermark: SnapshotWatermark | None = None,
) -> ExitWorldSnapshot:
    """Project an imported project state into an exit world snapshot."""
    responsibilities: list[ResponsibilityItem] = []
    for item in imported.responsibilities:
        missing = list(item.missing_basis)
        responsibilities.append(
            ResponsibilityItem(
                item_id=item.item_id,
                title=item.title,
                kind=item.kind,
                owner=item.owner,
                status=item.status,
                next_action=item.next_action
                or ("补齐续办依据：" + ", ".join(missing) if missing else "继续办理"),
                impact=item.impact,
                deadline=item.deadline,
                evidence_refs=tuple(item.evidence_refs),
                obligation=",".join(missing),
                has_obligation=bool(missing or item.details.get("obligations")),
                revision=item.revision,
                active_right=item.active_right,
                depends_on=tuple(item.depends_on),
                details={
                    "open": item.details.get("open", False),
                    "obligations": item.details.get("obligations", ()),
                    "original_result": item.details.get("original_result", item.status),
                    "continuation_basis": list(item.continuation_basis),
                    "missing_basis": missing,
                    "supplement_owner": item.supplement_owner,
                    "reverify_method": item.reverify_method,
                    "old_authorization": item.old_authorization,
                },
            )
        )
    for risk in imported.unresolved_risks:
        responsibilities.append(
            ResponsibilityItem(
                item_id=risk.item_id,
                title=risk.title,
                kind=risk.kind or "risk",
                owner=risk.owner,
                status=risk.status,
                next_action=risk.next_action or "明确未决风险去向",
                impact=risk.impact,
                deadline=risk.deadline,
                evidence_refs=tuple(risk.evidence_refs),
                revision=risk.revision,
                active_right=risk.active_right,
                depends_on=tuple(risk.depends_on),
                details={
                    "missing_basis": list(risk.missing_basis),
                    "supplement_owner": risk.supplement_owner,
                    "reverify_method": risk.reverify_method,
                    "old_authorization": risk.old_authorization,
                },
            )
        )
    external_facts = tuple(
        ExternalFact(
            fact_id=result.result_id,
            title=result.title,
            owner=result.owner,
            status=result.status,
            description=result.title,
            impact=result.impact,
            blocks_exit=result.blocks_exit,
            evidence_refs=tuple(result.evidence_refs),
        )
        for result in imported.external_results
    )
    evidence: tuple[EvidenceRecord, ...] = tuple(imported.evidence)
    return ExitWorldSnapshot(
        project=imported.project,
        roadmap=imported.roadmap,
        rev=imported.rev,
        phase=imported.phase,
        watermark=watermark or imported.watermark,
        current_phase=imported.phase,
        responsibilities=tuple(responsibilities),
        releases=tuple(imported.releases),
        evidence=evidence,
        external_facts=external_facts,
        main_handoff=main_handoff or imported.main_handoff,
        recommendations=tuple(imported.recommendations),
        release_manifest_missing=imported.release_manifest_missing,
        authorized_user=imported.authorized_user,
        details={
            "imported": True,
            "legacy_authorizations": list(imported.legacy_authorizations),
        },
    )

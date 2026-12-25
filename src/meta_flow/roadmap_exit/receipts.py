"""Receipt validation and override derivation for Settle actions."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .checks import evaluate_branch, evaluate_release
from .errors import ExitError
from .models import (
    ACTIONS,
    EvidenceRecord,
    ExecutionRight,
    ExitWorldSnapshot,
    ExternalFact,
    InFlightEffect,
    ItemRevision,
    LegacyCardRecord,
    MaintenanceBranch,
    ManifestItem,
    PilotRecord,
    ReleaseRecord,
    release_receipts,
)
from .util import get_field, iso, jsonable, refs, text, utc_now


def parse_item_revision(item_rev: Any) -> ItemRevision:
    if isinstance(item_rev, ItemRevision):
        return item_rev
    if isinstance(item_rev, str) and "@" in item_rev:
        item_id, _, rev_text = item_rev.rpartition("@")
        try:
            return ItemRevision(item_id, int(rev_text))
        except ValueError as exc:
            raise ExitError(
                "INVALID_ARGUMENT",
                f"无法解析 itemRev：{item_rev!r}",
                obj="itemRev",
                rule="itemRev 格式为 <item_id>@<revision> 或 ItemRevision",
                alternative="传入 ItemRevision 或 Prepare/Settle 返回的修订号",
            ) from exc
    if isinstance(item_rev, (tuple, list)) and len(item_rev) == 2:
        try:
            return ItemRevision(str(item_rev[0]), int(item_rev[1]))
        except (TypeError, ValueError) as exc:
            raise ExitError(
                "INVALID_ARGUMENT",
                f"无法解析 itemRev：{item_rev!r}",
                obj="itemRev",
            ) from exc
    if isinstance(item_rev, Mapping):
        item_id = get_field(item_rev, "item_id")
        revision = get_field(item_rev, "revision")
        if item_id is not None and revision is not None:
            try:
                return ItemRevision(str(item_id), int(revision))
            except (TypeError, ValueError):
                pass
    raise ExitError(
        "INVALID_ARGUMENT",
        f"无法解析 itemRev：{item_rev!r}",
        obj="itemRev",
        rule="itemRev 需包含 item_id 与 revision",
        alternative="使用 ItemRevision 或 '<item_id>@<revision>'",
    )


def _check_blocking_preconditions(item: ManifestItem, action: str) -> None:
    codes = {r.code for r in item.blocking_reasons}
    if action in {"keep", "transfer", "terminate"} and "UNVERIFIED_EXTERNAL_FACT" in codes:
        raise ExitError(
            "UNVERIFIED_EXTERNAL_FACT",
            f"事项 {item.item_id} 依赖的外部结果未核实，暂停相应处置，先查证",
            obj=item.item_id,
            rule="CHG-0042 未核实外部结果只暂停相应处置及依赖该事实的退出",
            alternative="先查证外部结果并以 verify 登记",
            remediation="核实外部事实后再处置该事项",
            evidence=",".join(item.evidence_refs),
            details={"blocking_codes": sorted(codes)},
        )
    if action in {"keep", "transfer", "terminate"}:
        if "ACTIVE_EXECUTION_RIGHT" in codes:
            raise ExitError(
                "ACTIVE_EXECUTION_RIGHT",
                f"事项 {item.item_id} 仍有有效执行权，先撤权并核对在途",
                obj=item.item_id,
                rule="SPEC-R5-EXIT 仍有有效租约/执行权时即使同意也不执行",
                alternative="先撤销执行权并核对在途，再选择处置",
                remediation="调用 revoke 撤权并核对在途",
                details={"blocking_codes": sorted(codes)},
            )
        if "UNKNOWN_EXTERNAL_EFFECT" in codes:
            raise ExitError(
                "UNKNOWN_EXTERNAL_EFFECT",
                f"事项 {item.item_id} 存在未明外部效果，先查证",
                obj=item.item_id,
                rule="SPEC-R5-EXIT 未明外部效果先查证",
                alternative="先查证在途效果，再选择处置",
                remediation="查证在途效果并登记",
                details={"blocking_codes": sorted(codes)},
            )


def validate_action(
    *,
    item: ManifestItem,
    record: Any,
    action: str,
    receipt: Any,
    world: ExitWorldSnapshot,
    project: str,
    roadmap: str,
    exit_id: str,
    authorized_user: str | None,
    default_steward: str,
    now: str,
) -> dict[str, Any]:
    if action not in ACTIONS:
        raise ExitError(
            "ACTION_NOT_ALLOWED",
            f"未知收尾动作：{action}",
            obj=item.item_id,
            rule="SPEC-R5-EXIT 只开放指定收尾动作",
            alternative=f"可用动作：{list(item.allowed_actions)}",
        )
    _check_blocking_preconditions(item, action)
    if receipt is None:
        raise ExitError(
            "INVALID_RECEIPT",
            f"动作 {action} 需要回执",
            obj=item.item_id,
            rule="收尾动作需可核对回执",
            alternative="提供对应回执对象或映射",
        )
    if action == "keep":
        return _validate_keep(item, receipt)
    if action == "transfer":
        return _validate_transfer(item, record, receipt, world, project)
    if action == "terminate":
        return _validate_terminate(
            item, receipt, now=now, authorized_user=authorized_user
        )
    if action == "revoke":
        return _validate_revoke(item, record, receipt, now=now)
    if action == "verify":
        return _validate_verify(
            item,
            record,
            receipt,
            world=world,
            now=now,
            default_steward=default_steward,
        )
    raise ExitError("ACTION_NOT_ALLOWED", f"动作 {action} 不受支持", obj=item.item_id)


def _base_override_evidence(item: ManifestItem, receipt: Any) -> tuple[str, ...]:
    refs_out = list(item.evidence_refs)
    for value in refs(get_field(receipt, "evidence_refs")):
        if value not in refs_out:
            refs_out.append(value)
    return tuple(refs_out)


def _validate_keep(item: ManifestItem, receipt: Any) -> dict[str, Any]:
    receiver = text(get_field(receipt, "receiver"))
    due_date = text(get_field(receipt, "due_date"))
    if not receiver:
        raise ExitError(
            "NO_RESPONSIBILITY_DESTINATION",
            f"保留事项 {item.item_id} 必须指定接收人",
            obj=item.item_id,
            rule="SPEC-R5-EXIT 保留项迁入有接收人的开放后继或独立持续队列",
            alternative="指定 receiver 与期限，或改选转交/终止",
            remediation="在 KeepReceipt 中提供 receiver 与 due_date",
        )
    if not due_date:
        raise ExitError(
            "INVALID_RECEIPT",
            f"保留事项 {item.item_id} 必须指定期限",
            obj=item.item_id,
            rule="SPEC-R5-EXIT 保留项连同责任、期限和证据迁移",
            alternative="在 KeepReceipt 中提供 due_date",
            remediation="提供责任期限后重试",
        )
    evidence_refs = _base_override_evidence(item, receipt)
    override = {
        "receiver": receiver,
        "due_date": due_date,
        "queue": text(get_field(receipt, "queue"), "ongoing"),
        "evidence_refs": list(evidence_refs),
        "note": text(get_field(receipt, "note")),
        "confirmation_id": text(get_field(receipt, "receipt_id")) or f"keep:{item.item_id}",
    }
    return {
        "override": override,
        "classification": "kept",
        "owner": receiver,
        "recommendation": "保留项连同责任、期限和证据迁入有接收人的开放持续队列，不暗启下一 R",
    }


def _validate_transfer(
    item: ManifestItem,
    record: Any,
    receipt: Any,
    world: ExitWorldSnapshot,
    project: str,
) -> dict[str, Any]:
    successor_id = text(get_field(receipt, "successor_id"))
    successor_project = text(get_field(receipt, "successor_project"), project)
    recipient = text(get_field(receipt, "recipient"))
    recipient_valid = get_field(receipt, "recipient_valid", True) is True
    recipient_authorized = get_field(receipt, "recipient_authorized", True) is True
    recipient_confirmed = get_field(receipt, "recipient_confirmed", False) is True
    confirmation = text(get_field(receipt, "confirmation"))
    scope_complete = get_field(receipt, "scope_complete", False) is True
    source_id = item.item_id
    if not recipient_valid:
        raise ExitError(
            "RECIPIENT_INVALID",
            f"转交 {source_id} 的接收人已失效或无效",
            obj=source_id,
            rule="SPEC-R5-EXIT 接收失效时源仍开放",
            alternative="核实新的有效接收人并重新确认，或改选保留/确认终止",
            remediation="提供有效且已确认的接收人回执后重新 Settle",
            details={"recipient": recipient},
        )
    if not recipient:
        raise ExitError(
            "RECIPIENT_INVALID",
            f"转交 {source_id} 缺少接收人",
            obj=source_id,
            rule="SPEC-R5-EXIT 转交须有接收人并确认",
            alternative="提供接收人并取得确认，或改选保留/终止",
            remediation="在 TransferReceipt 中提供 recipient 与确认",
        )
    if not successor_id or successor_id == source_id:
        raise ExitError(
            "SUCCESSOR_INVALID",
            f"转交 {source_id} 的后继无效：{successor_id or '缺失'}",
            obj=source_id,
            rule="SPEC-R5-EXIT/SPEC-R5-TASK 后继存在且不同于源",
            alternative="提供不同于源的有效后继 ID",
            remediation="更正 successor_id 后重试",
        )
    chain_map: dict[str, str] = {}
    for card in world.legacy_cards:
        if card.successor:
            chain_map[card.card_id] = card.successor
    for resp in world.responsibilities:
        if resp.successor:
            chain_map[resp.item_id] = resp.successor
    cursor = successor_id
    seen: set[str] = set()
    while cursor and cursor in chain_map and cursor not in seen:
        if cursor == source_id:
            break
        seen.add(cursor)
        cursor = chain_map[cursor]
    if cursor == source_id or successor_id == source_id:
        raise ExitError(
            "CYCLE_DETECTED",
            f"转交 {source_id} 形成责任环：{successor_id}",
            obj=source_id,
            rule="SPEC-R5-EXIT/SPEC-R5-TASK 责任转交无环",
            alternative="更换无环后继",
            remediation="修正后继链后重试",
        )
    if not recipient_authorized:
        raise ExitError(
            "RECIPIENT_NOT_AUTHORIZED",
            f"接收人 {recipient} 无权接收 {source_id}",
            obj=source_id,
            rule="SPEC-R5-EXIT/SPEC-R5-TASK 接收方有权且明确接责",
            alternative="选择有权的接收人，或改选保留/终止",
            remediation="核实接收方权限后重试",
        )
    if not recipient_confirmed or not confirmation:
        raise ExitError(
            "RECIPIENT_NOT_CONFIRMED",
            f"接收人 {recipient} 尚未明确确认接收 {source_id}",
            obj=source_id,
            rule="SPEC-R5-EXIT 转交调用接收确认",
            alternative="取得接收确认回执，或改选保留/终止",
            remediation="补充 recipient_confirmed 与 confirmation",
        )
    if not scope_complete:
        raise ExitError(
            "TRANSFER_SCOPE_INCOMPLETE",
            f"转交 {source_id} 范围不完整",
            obj=source_id,
            rule="SPEC-R5-EXIT/SPEC-R5-TASK 转交范围完整",
            alternative="补充完整范围或改选其他处置",
            remediation="提供 scope_complete=True 与完整 successor_scope",
        )
    evidence_refs = _base_override_evidence(item, receipt)
    confirmed_at = get_field(receipt, "confirmed_at")
    override = {
        "successor_id": successor_id,
        "successor_project": successor_project,
        "successor_scope": list(refs(get_field(receipt, "successor_scope"))),
        "successor_remaining": list(refs(get_field(receipt, "successor_remaining"))),
        "successor_next_action": text(get_field(receipt, "successor_next_action")),
        "recipient": recipient,
        "recipient_confirmed": True,
        "recipient_authorized": True,
        "recipient_valid": True,
        "scope_complete": True,
        "confirmation": confirmation,
        "confirmed_at": iso(confirmed_at) or iso(now_iso()),
        "evidence_refs": list(evidence_refs),
        "confirmation_id": text(get_field(receipt, "receipt_id")) or f"transfer:{source_id}",
    }
    return {
        "override": override,
        "classification": "transferred",
        "owner": recipient,
        "recommendation": "转交已取得接收确认，旧权撤销，未完责任归开放后继",
    }


def now_iso() -> str:
    return iso(utc_now()) or ""


def _validate_terminate(
    item: ManifestItem,
    receipt: Any,
    *,
    now: str,
    authorized_user: str | None,
) -> dict[str, Any]:
    proof = get_field(receipt, "confirmation")
    if proof is None and (
        get_field(receipt, "decision") is not None
        or get_field(receipt, "user_identity") is not None
    ):
        proof = receipt
    if proof is None:
        raise ExitError(
            "USER_CONFIRMATION_REQUIRED",
            f"终止事项 {item.item_id} 需要用户逐项明确确认",
            obj=item.item_id,
            rule="SPEC-R5-EXIT 终止逐项确认，禁止默认同意",
            alternative="取得该事项的 ConfirmationProof，或改选保留/转交",
            remediation="提供含用户身份、原话/选择与时间的确认凭据",
        )
    user_identity = text(get_field(proof, "user_identity"))
    decision = text(get_field(proof, "decision")).lower()
    quote = text(get_field(proof, "quote_or_selection"))
    credential_valid = get_field(proof, "credential_valid") is True
    basis = text(get_field(proof, "basis"))
    at = get_field(proof, "at", None)
    proof_item_id = text(get_field(proof, "item_id"))
    proof_revision = get_field(proof, "item_revision", None)
    accepted_loss = get_field(proof, "accepted_loss") is True
    loss_description = text(
        get_field(proof, "loss_description")
        or get_field(receipt, "loss_description")
    )
    if not credential_valid:
        raise ExitError(
            "USER_CONFIRMATION_INVALID",
            f"终止事项 {item.item_id} 的确认凭据无效",
            obj=item.item_id,
            rule="SPEC-R5-EXIT 凭据无效需重提",
            alternative="重新取得有效确认",
            remediation="刷新凭据后重新确认",
        )
    if decision in {"deny", "reject", "rejected", "no", "cancel"}:
        raise ExitError(
            "USER_CONFIRMATION_DENIED",
            f"用户拒绝终止事项 {item.item_id}，保留并交负责人",
            obj=item.item_id,
            rule="SPEC-R5-EXIT 用户拒绝则保留",
            alternative="改选保留/转交，或按用户指示继续",
            remediation="保留该事项并回复负责人",
            details={"user_identity": user_identity},
        )
    if decision not in {"approve", "approved", "confirm", "confirmed", "terminate", "accepted", "yes"}:
        raise ExitError(
            "USER_CONFIRMATION_INVALID",
            f"终止事项 {item.item_id} 的确认决定不可识别：{decision}",
            obj=item.item_id,
            rule="SPEC-R5-EXIT 确认仅接受明确同意",
            alternative="提交明确的 approve 决定",
            remediation="重新取得明确确认",
        )
    if not user_identity or not quote:
        raise ExitError(
            "USER_CONFIRMATION_INVALID",
            f"终止事项 {item.item_id} 缺少用户身份或原话/选择",
            obj=item.item_id,
            rule="SPEC-R5-EXIT 分别记录用户身份、原话或选择、时间及依据",
            alternative="补齐确认记录",
            remediation="提供用户身份与 quote_or_selection",
        )
    if not authorized_user or user_identity != authorized_user:
        raise ExitError(
            "USER_CONFIRMATION_INVALID",
            f"确认人 {user_identity} 与授权用户 {authorized_user} 不一致（禁止代签）",
            obj=item.item_id,
            rule="SPEC-R5-EXIT 禁止代签",
            alternative="由授权用户本人确认",
            remediation="取得授权用户本人的确认",
            details={"expected": authorized_user, "actual": user_identity},
        )
    if not proof_item_id:
        raise ExitError(
            "INVALID_RECEIPT",
            f"终止事项 {item.item_id} 的确认凭据未绑定事项（缺少 item_id）",
            obj=item.item_id,
            rule="SPEC-R5-EXIT/SPEC-R5-TASK 终止逐项确认必须绑定事项与修订",
            alternative="按当前事项重新取得逐项确认",
            remediation="在 ConfirmationProof 中提供 item_id",
        )
    if proof_item_id != item.item_id:
        raise ExitError(
            "INVALID_RECEIPT",
            f"确认凭据指向其他事项：{proof_item_id}",
            obj=item.item_id,
            rule="单项确认绑定事项",
            alternative="使用绑定当前事项的确认",
            remediation="重新取得针对该事项的确认",
        )
    if proof_revision is None:
        raise ExitError(
            "INVALID_RECEIPT",
            f"终止事项 {item.item_id} 的确认凭据未绑定修订（缺少 item_revision）",
            obj=item.item_id,
            rule="SPEC-R5-EXIT/SPEC-R5-TASK 终止逐项确认必须绑定事项修订，业务输入变化使旧确认失效",
            alternative="按当前事项修订重新取得确认",
            remediation="在 ConfirmationProof 中提供当前 item_revision",
        )
    if type(proof_revision) is not int:
        raise ExitError(
            "INVALID_RECEIPT",
            f"终止事项 {item.item_id} 的确认凭据 item_revision 非整数：{proof_revision!r}",
            obj=item.item_id,
            rule="单项确认必须绑定整数事项修订",
            alternative="使用当前事项的整数修订号重新确认",
            remediation="提供当前 item_revision",
        )
    proof_revision_int = proof_revision
    if proof_revision_int != item.revision:
        raise ExitError(
            "STALE_ITEM_REV",
            f"确认凭据针对旧事项版本 {proof_revision_int}，当前 {item.revision}",
            obj=item.item_id,
            rule="受影响的决定需重取",
            alternative="按当前事项版本重新确认",
            remediation="重新取得针对当前版本的确认",
            details={"confirmed_revision": proof_revision_int, "current_revision": item.revision},
        )
    if not accepted_loss or not loss_description:
        raise ExitError(
            "NO_RESPONSIBILITY_DESTINATION",
            f"终止事项 {item.item_id} 未明确接受损失",
            obj=item.item_id,
            rule="SPEC-R5-EXIT 无接收方只能另选保留或明确放弃；证据无法恢复须明确按损失终止",
            alternative="改选保留/转交，或在确认中明确 accepted_loss 与损失说明",
            remediation="明确接受损失或选择保留/转交",
        )
    override = {
        "confirmed_by": user_identity,
        "confirmed_at": iso(at) or now,
        "basis": basis,
        "quote_or_selection": quote,
        "accepted_loss": True,
        "loss_description": loss_description,
        "individual_confirmation": True,
        "evidence_refs": list(_base_override_evidence(item, receipt)),
        "confirmation_id": text(get_field(receipt, "receipt_id")) or f"confirm:{item.item_id}",
    }
    if item.kind == "evidence":
        alias = text((item.details or {}).get("alias"))
        if alias:
            override["alias"] = alias
    return {
        "override": override,
        "classification": "terminated_user_confirmed",
        "owner": "user-confirmed",
        "recommendation": "已取得单项用户确认终止；单项确认不代表路标关闭",
    }


def _validate_revoke(
    item: ManifestItem, record: Any, receipt: Any, *, now: str
) -> dict[str, Any]:
    revoked_by = text(get_field(receipt, "revoked_by"))
    revoked_at = get_field(receipt, "revoked_at", None)
    in_flight_checked = get_field(receipt, "in_flight_checked", False) is True
    right_inactive = get_field(receipt, "right_inactive", False) is True
    in_flight_unknown = refs(get_field(receipt, "in_flight_unknown"))
    resolved_in_flight = set(refs(get_field(receipt, "resolved_in_flight")))
    if not revoked_by:
        raise ExitError(
            "INVALID_RECEIPT",
            f"撤权 {item.item_id} 缺少 revoked_by",
            obj=item.item_id,
            rule="撤权需记录操作者与时间",
            alternative="提供 revoked_by 与 revoked_at",
            remediation="补充撤权回执",
        )
    if not in_flight_checked:
        raise ExitError(
            "UNKNOWN_EXTERNAL_EFFECT",
            f"撤权 {item.item_id} 尚未核对在途",
            obj=item.item_id,
            rule="SPEC-R5-EXIT 撤权并核对在途",
            alternative="核对在途效果后提交 in_flight_checked=True",
            remediation="核对在途并重新提交撤权回执",
        )
    if not right_inactive:
        raise ExitError(
            "ACTIVE_EXECUTION_RIGHT",
            f"权利 {item.item_id} 仍未失效，不能视为已撤权",
            obj=item.item_id,
            rule="SPEC-R5-EXIT 关闭前无有效权利",
            alternative="确认权利已失效后重试",
            remediation="完成撤权并核实 right_inactive=True",
        )
    pending_in_flight: list[str] = list(in_flight_unknown)
    if isinstance(record, ExecutionRight):
        for ref in record.in_flight:
            if ref not in resolved_in_flight and ref not in pending_in_flight:
                pending_in_flight.append(ref)
    if pending_in_flight:
        raise ExitError(
            "UNKNOWN_EXTERNAL_EFFECT",
            f"权利 {item.item_id} 仍有未明在途效果：{', '.join(pending_in_flight)}",
            obj=item.item_id,
            rule="SPEC-R5-EXIT 未明外部效果先查证",
            alternative="先查证在途效果并登记",
            remediation="逐项核实在途效果后提交撤权回执",
            details={"in_flight_unknown": pending_in_flight},
        )
    override = {
        "revoked_by": revoked_by,
        "revoked_at": iso(revoked_at) or now,
        "in_flight_checked": True,
        "right_inactive": True,
        "in_flight_unknown": [],
        "evidence_refs": list(_base_override_evidence(item, receipt)),
        "confirmation_id": text(get_field(receipt, "receipt_id")) or f"revoke:{item.item_id}",
    }
    return {
        "override": override,
        "classification": "revoked",
        "owner": revoked_by,
        "recommendation": "已撤权并核对在途",
    }


def _verify_blocking_code(item: ManifestItem) -> str:
    if item.blocking_reasons:
        return item.blocking_reasons[0].code
    return "INVALID_RECEIPT"


def _verify_fields(receipt: Any) -> dict[str, Any]:
    fields = get_field(receipt, "fields", None)
    if fields is None:
        return {}
    if isinstance(fields, Mapping):
        return dict(fields)
    try:
        return dict(fields)
    except (TypeError, ValueError):
        return {}


def _verify_override(
    *,
    item: ManifestItem,
    record: Any,
    receipt: Any,
    world: ExitWorldSnapshot,
    now: str,
    default_steward: str,
    verified_by: str,
    fields: dict[str, Any],
    evidence_refs: tuple[str, ...],
    status: str | None,
) -> tuple[dict[str, Any], str, str, str]:
    kind = item.kind
    if kind == "legacy_card":
        card = record
        assert isinstance(card, LegacyCardRecord)
        is_rejected = (
            card.rejected
            or card.original_result == "rejected"
            or item.classification == "rejected_unresolved"
        )
        if is_rejected:
            resolution = text(fields.get("resolution") or status).lower()
            if resolution in {"accepted", "accept", "accepted_after_rework"}:
                raise ExitError(
                    "LEGACY_ACCEPTANCE_NOT_ALLOWED",
                    f"历史拒绝卡 {card.card_id} 不得在退出阶段改成已验收",
                    obj=card.card_id,
                    rule="MFP-0156/SPEC-R5-EXIT 不得按固定编号排除或将拒绝改成已验收",
                    alternative="须经任务流程重新提交并由独立复核与验收，或按最终拒绝/转交/终止处置",
                    remediation="提交最终拒绝正式依据，或转交/保留/确认终止",
                )
            if resolution not in {
                "final_rejected",
                "final_reject",
                "rejected_final",
                "formal_rejection",
            }:
                raise ExitError(
                    "LEGACY_UNRESOLVED",
                    f"历史拒绝卡 {card.card_id} 的核验未提供可用处置依据",
                    obj=card.card_id,
                    rule="MFP-0156 逐卡区分拒绝后已决与仍需处理的拒绝",
                    alternative="提供 final_rejected 正式依据，或转交/保留/终止",
                    remediation="补充正式拒绝依据或选择其他处置",
                )
            formal = fields.get("formal_disposition", True) is True
            resolved_flag = fields.get("rejection_resolved", True) is True
            rework_pending = bool(fields.get("rework_pending", False))
            has_obligation = bool(fields.get("has_obligation", False))
            basis = (
                text(fields.get("basis"))
                or text(get_field(receipt, "note"))
                or "，".join(evidence_refs)
                or "，".join(card.evidence_refs)
            )
            if not (formal and resolved_flag and not rework_pending and not has_obligation and basis):
                raise ExitError(
                    "LEGACY_UNRESOLVED",
                    f"历史拒绝卡 {card.card_id} 仍不满足已决条件",
                    obj=card.card_id,
                    rule="MFP-0156 未决拒绝必须先解决",
                    alternative="补齐正式处置依据与证据，或转交/保留/终止",
                    remediation="提供 formal_disposition、rejection_resolved 与依据",
                )
            override = {
                "classification": "rejected_resolved",
                "owner": card.owner,
                "original_result": "rejected",
                "reason": basis,
                "verified_by": verified_by,
                "verified_at": now,
            }
            return (
                override,
                "rejected_resolved",
                card.owner,
                "拒绝后已决，保留拒绝原结果与依据，不改成已验收，不进入用户交接",
            )
        successor = text(
            fields.get("successor") or fields.get("successor_id") or card.successor
        )
        if not successor or successor == card.card_id:
            raise ExitError(
                "LEGACY_REPLACEMENT_UNVERIFIED",
                f"历史卡 {card.card_id} 缺少有效替代后继",
                obj=card.card_id,
                rule="MFP-0156 未核实替代继续阻止退出",
                alternative="补充有效后继与核验依据，或转交/保留/终止",
                remediation="提供不同于源卡的有效 successor",
            )
        if fields.get("replacement_verified", True) is not True:
            raise ExitError(
                "LEGACY_REPLACEMENT_UNVERIFIED",
                f"历史卡 {card.card_id} 的替代关系仍未核实",
                obj=card.card_id,
                rule="MFP-0156 未核实替代继续阻止退出",
                alternative="核实替代关系并提供依据",
                remediation="提供 replacement_verified=True 与核验依据",
            )
        basis = (
            text(fields.get("verification_basis"))
            or text(get_field(receipt, "note"))
            or "，".join(evidence_refs)
            or "，".join(card.evidence_refs)
        )
        if not basis:
            raise ExitError(
                "LEGACY_REPLACEMENT_UNVERIFIED",
                f"历史卡 {card.card_id} 的替代核验缺少依据或证据",
                obj=card.card_id,
                rule="MFP-0156 未核实替代继续阻止退出",
                alternative="补充核验依据或证据",
                remediation="提供 verification_basis 或证据引用",
            )
        owner = text(fields.get("successor_owner")) or card.successor_owner or card.owner
        override = {
            "classification": "superseded_verified",
            "owner": owner,
            "successor": successor,
            "original_result": card.original_result or "superseded",
            "reason": basis,
            "verified_by": verified_by,
            "verified_at": now,
        }
        return (
            override,
            "superseded_verified",
            owner,
            "替代关系已核实（含原因、证据与后继责任人），不进入用户交接",
        )
    if kind in {"release", "release_manifest"}:
        rel = record if kind == "release" else ReleaseRecord(item.item_id, "", status="unknown")
        assert isinstance(rel, ReleaseRecord)
        mode = text(status or fields.get("status") or rel.status).lower()
        steps = fields.get("steps")
        if steps is None:
            steps = rel.steps
        if not isinstance(steps, (tuple, list)):
            raise ExitError(
                "RELEASE_UNKNOWN", "发布步骤格式无效", obj=item.item_id,
                rule="逐步事实须可核对", alternative="逐项提交核实的步骤",
            )
        by_id = {text(get_field(step, "step_id")): step for step in steps}
        if (len(by_id) != len(steps) or "" in by_id
                or any(step.step_id not in by_id for step in rel.steps)):
            raise ExitError(
                "RELEASE_UNKNOWN", "核验未唯一覆盖原有发布步骤", obj=item.item_id,
                rule="逐步事实不得被空列表或无关步骤覆盖",
                alternative="按原步骤逐项核实后重新提交",
            )
        for previous in rel.steps:
            current = by_id[previous.step_id]
            if text(previous.status).lower() == "done" and previous.verified is True and (
                get_field(current, "status") != "done"
                or get_field(current, "action") != previous.action
                or (text(previous.receipt) and get_field(current, "receipt") != previous.receipt)
            ):
                raise ExitError(
                    "RELEASE_UNKNOWN", "核验不能清除已成功的发布步骤", obj=item.item_id,
                    rule="必须保留已发生的逐步事实", alternative="保留成功回执并核实其余步骤",
                )
        proof = release_receipts(fields.get("receipts")) or release_receipts(rel.receipts)
        owner = text(fields.get("remediation_owner") or rel.remediation_owner)
        override = {
            "status": mode,
            "verified": True,
            "verified_by": verified_by,
            "verified_at": now,
            "version": text(fields.get("version") or rel.version),
            "manifest_digest": text(fields.get("manifest_digest") or rel.manifest_digest) or None,
            "candidate_id": fields.get("candidate_id") or rel.candidate_id,
            "first_release": rel.first_release if kind == "release" else fields.get("first_release", True) is True,
            "release_id": rel.release_id if kind == "release" else text(fields.get("release_id")) or item.item_id,
            "steps": jsonable(steps),
            "receipts": list(proof),
            "evidence_refs": list(evidence_refs or rel.evidence_refs),
            "remediation_owner": owner or None,
            "remediation_deadline": fields.get("remediation_deadline") or rel.remediation_deadline,
        }
        evaluation = evaluate_release(rel, override=override)
        if evaluation["blocking"]:
            reason = evaluation["blocking_reasons"][0]
            raise ExitError(
                reason.code, reason.message, obj=item.item_id, rule=reason.rule,
                alternative=reason.alternative, remediation=reason.remediation, details=reason.details,
            )
        return override, f"{kind}_{mode}", owner or "manager", evaluation["recommendation"]
    if kind == "branch":
        branch = record
        assert isinstance(branch, MaintenanceBranch)
        evaluation = evaluate_branch(branch, override=fields)
        if evaluation["blocking"]:
            reason = evaluation["blocking_reasons"][0]
            raise ExitError(
                reason.code,
                reason.message,
                obj=reason.target or branch.branch_id,
                rule=reason.rule,
                alternative=reason.alternative,
                remediation=reason.remediation,
                details=reason.details,
            )
        override = dict(fields)
        override.update({"verified_by": verified_by, "verified_at": now, "evidence_refs": list(evidence_refs)})
        return override, "branch_verified", "manager", "维护分支合并事实已核实"
    if kind == "main_handoff":
        raw: dict[str, Any] = dict(fields)
        for name in ("recipient", "commit", "confirmed", "confirmed_at", "steward", "evidence_refs"):
            val = get_field(receipt, name, None)
            if val is not None and name not in raw:
                raw[name] = val
        recipient = text(raw.get("recipient"))
        commit = text(raw.get("commit"))
        confirmed = raw.get("confirmed") is True
        steward = text(raw.get("steward"), default_steward)
        confirmed_at = raw.get("confirmed_at") or get_field(receipt, "verified_at") or now
        handoff_refs = list(refs(raw.get("evidence_refs")) or evidence_refs)
        problems = []
        if not recipient:
            problems.append("无 main 接收人")
        if not commit:
            problems.append("缺 main 提交")
        if not confirmed:
            problems.append("未取得接收确认")
        if problems:
            raise ExitError(
                "MAIN_HANDOFF_INCOMPLETE",
                f"main 交接未完成：{'；'.join(problems)}；暂留受管人 {steward}",
                obj="main-handoff",
                rule="SPEC-R5-EXIT 未完成交接不能关闭，无接手暂留受管人",
                alternative="补充接收人、提交与确认后再关闭",
                remediation="提供完整 MainHandoffReceipt 后 revisit",
                details={"problems": problems, "steward": steward},
            )
        override = {
            "recipient": recipient,
            "commit": commit,
            "confirmed": True,
            "confirmed_at": iso(confirmed_at),
            "steward": steward,
            "evidence_refs": handoff_refs,
        }
        return override, "main_handoff_confirmed", recipient, "main 接收人、提交和确认已记录"
    if kind == "external_fact":
        fact = record
        assert isinstance(fact, ExternalFact)
        effective_status = text(status or fields.get("status")).lower()
        if effective_status != "verified":
            raise ExitError(
                "UNVERIFIED_EXTERNAL_FACT",
                f"外部结果 {fact.fact_id} 仍未核实",
                obj=fact.fact_id,
                rule="CHG-0042 未核实外部结果先查证",
                alternative="完成查证并登记依据后再 verify",
                remediation="补充核实依据并设置 status=verified",
            )
        override = {
            "status": "verified",
            "verified_by": verified_by,
            "verified_at": now,
            "evidence_refs": list(evidence_refs),
        }
        return override, "external_verified", fact.owner, "外部结果已核实"
    if kind == "in_flight":
        effect = record
        assert isinstance(effect, InFlightEffect)
        effective_status = text(status or fields.get("status")).lower()
        if effective_status not in {"confirmed", "drained", "resolved"}:
            raise ExitError(
                "UNKNOWN_EXTERNAL_EFFECT",
                f"在途效果 {effect.effect_id} 仍未查清：{effective_status or '缺失'}",
                obj=effect.effect_id,
                rule="SPEC-R5-EXIT 未知先查证",
                alternative="查证实际目标后登记 confirmed/drained",
                remediation="核实外部效果后重新 verify",
            )
        override = {
            "status": effective_status,
            "verified_by": verified_by,
            "verified_at": now,
            "evidence_refs": list(evidence_refs),
        }
        return override, f"in_flight_{effective_status}", effect.owner, "在途效果已查清"
    if kind == "pilot":
        pilot = record
        assert isinstance(pilot, PilotRecord)
        effective_status = text(status or fields.get("status")).lower()
        if effective_status == "released":
            release_evidence = (
                refs(fields.get("release_evidence"))
                or evidence_refs
                or tuple(pilot.release_evidence)
            )
            if not release_evidence:
                raise ExitError(
                    "PILOT_UNRESOLVED",
                    f"试点 {pilot.pilot_id} 解除缺少证据",
                    obj=pilot.pilot_id,
                    rule="SPEC-R5-EXIT 解除试点或取得续管回执",
                    alternative="提供解除试点证据或改选续管/转交/保留/终止",
                    remediation="补充 release_evidence 后重新 verify",
                )
            override = {
                "status": "released",
                "release_evidence": list(release_evidence),
                "verified_by": verified_by,
                "verified_at": now,
                "evidence_refs": list(release_evidence),
            }
            return override, "pilot_released", pilot.owner, "试点已解除并留存证据"
        if effective_status == "continued":
            receiver = text(fields.get("continuation_receiver"))
            confirmed = fields.get("continuation_confirmed") is True
            if not receiver or not confirmed:
                raise ExitError(
                    "PILOT_UNRESOLVED",
                    f"试点 {pilot.pilot_id} 续管缺少接收人确认",
                    obj=pilot.pilot_id,
                    rule="SPEC-R5-EXIT 解除试点或取得续管回执",
                    alternative="取得续管接收确认，或改选解除/转交/保留/终止",
                    remediation="提供 continuation_receiver 与 continuation_confirmed=True",
                )
            override = {
                "status": "continued",
                "continuation_receiver": receiver,
                "continuation_confirmed": True,
                "confirmed_at": iso(fields.get("confirmed_at")) or now,
                "verified_by": verified_by,
                "verified_at": now,
                "evidence_refs": list(evidence_refs),
            }
            return override, "pilot_continued", receiver, "试点已取得续管回执"
        raise ExitError(
            "PILOT_UNRESOLVED",
            f"试点 {pilot.pilot_id} 核验结果不可识别：{effective_status or '缺失'}",
            obj=pilot.pilot_id,
            rule="SPEC-R5-EXIT 解除试点或取得续管回执",
            alternative="提供 released/continued 核验结果",
            remediation="核实试点状态后重新 verify",
        )
    if kind == "evidence":
        ev = record
        assert isinstance(ev, EvidenceRecord)
        preserved = fields.get("preserved", True) is True
        verified_flag = fields.get("verified", True) is True
        if not preserved or not verified_flag:
            raise ExitError(
                "EVIDENCE_MISSING",
                f"必要证据 {ev.evidence_id} 仍缺失或未核实",
                obj=ev.evidence_id,
                rule="SPEC-R5-EXIT 证据保全清单核对",
                alternative="补件、换已核副本或复验后登记，或明确按损失处置",
                remediation="提供已保留且核实的证据依据",
            )
        digest = fields.get("digest") or ev.digest
        location = fields.get("location") or ev.location
        ev_refs = tuple(evidence_refs) or tuple(ev.evidence_refs)
        if not (ev_refs or digest or location):
            raise ExitError(
                "EVIDENCE_MISSING",
                f"证据 {ev.evidence_id} 缺少引用/摘要/位置",
                obj=ev.evidence_id,
                rule="SPEC-R5-EXIT 证据保全核对",
                alternative="提供证据引用、摘要或已核位置",
                remediation="补充证据依据后重新 verify",
            )
        override = {
            "preserved": True,
            "verified": True,
            "digest": digest,
            "location": location,
            "alias": fields.get("alias") or ev.alias,
            "evidence_refs": list(ev_refs),
            "verified_by": verified_by,
            "verified_at": now,
        }
        return override, "evidence_preserved", ev.owner, "证据已保全核实"
    raise ExitError(
        "ACTION_NOT_ALLOWED",
        f"事项 {item.item_id}（{kind}）不支持 verify",
        obj=item.item_id,
        rule="只开放指定收尾动作",
        alternative=f"可用动作：{list(item.allowed_actions)}",
    )


def _validate_verify(
    item: ManifestItem,
    record: Any,
    receipt: Any,
    *,
    world: ExitWorldSnapshot,
    now: str,
    default_steward: str,
) -> dict[str, Any]:
    verified_by = text(get_field(receipt, "verified_by"))
    if not verified_by and item.kind == "main_handoff":
        verified_by = (
            text(get_field(receipt, "confirmed_by"))
            or text(get_field(receipt, "steward"))
            or "manager"
        )
    verified = get_field(receipt, "verified", True) is True
    if not verified_by:
        raise ExitError(
            "INVALID_RECEIPT",
            f"verify {item.item_id} 需提供 verified_by",
            obj=item.item_id,
            rule="核验需记录核验人、时间与证据",
            alternative="提供 verified_by 后重试",
            remediation="补充核验人信息",
        )
    if not verified:
        raise ExitError(
            _verify_blocking_code(item),
            f"核验未通过：{item.item_id}",
            obj=item.item_id,
            rule="缺证据不得声明通过",
            alternative="补充证据或改选其他处置",
            remediation="核实事实后再提交 verify",
        )
    fields = _verify_fields(receipt)
    status = get_field(receipt, "status", None)
    evidence_refs = refs(get_field(receipt, "evidence_refs")) or refs(fields.get("evidence_refs"))
    override, classification, owner, recommendation = _verify_override(
        item=item,
        record=record,
        receipt=receipt,
        world=world,
        now=now,
        default_steward=default_steward,
        verified_by=verified_by,
        fields=fields,
        evidence_refs=evidence_refs,
        status=status,
    )
    return {
        "override": override,
        "classification": classification,
        "owner": owner,
        "recommendation": recommendation,
    }

"""Shared isolated fixtures for RoadmapExit tests."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from meta_flow.roadmap_exit import (
    ConfirmationProof,
    EvidenceRecord,
    ExecutionRight,
    ExitLedger,
    ExitWorldSnapshot,
    InFlightEffect,
    ItemRevision,
    KeepReceipt,
    LegacyCardRecord,
    LocalDispositionPort,
    MainHandoff,
    MaintenanceBranch,
    PilotRecord,
    ReleaseRecord,
    ReleaseStep,
    ResponsibilityItem,
    RevokeReceipt,
    RoadmapExit,
    SnapshotWatermark,
    StaticFactsSource,
    TerminationReceipt,
    TransferReceipt,
    UserDecision,
)

FIXED_NOW = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)


def make_main_handoff(**overrides: Any) -> MainHandoff:
    values = {
        "recipient": "main-receiver",
        "commit": "abc1234",
        "confirmed": True,
        "confirmed_at": "2026-12-24T11:00:00+00:00",
        "steward": "steward-1",
        "evidence_refs": ("ev-main-handoff",),
    }
    values.update(overrides)
    return MainHandoff(**values)


def make_published_release(
    version: str = "1.5.0", release_id: str | None = None, **overrides: Any
) -> ReleaseRecord:
    values = {
        "release_id": release_id or f"rel-{version}",
        "version": version,
        "status": "published",
        "manifest_digest": "manifest-digest-1",
        "candidate_id": f"cand-{version}",
        "verified": True,
        "first_release": True,
        "steps": (
            ReleaseStep(
                step_id="build",
                action="build",
                status="done",
                receipt="rcpt-build",
                expected="dist-1",
                observed="dist-1",
                verified=True,
            ),
            ReleaseStep(
                step_id="publish",
                action="publish",
                status="done",
                receipt="rcpt-publish",
                expected="v1.5.0",
                observed="v1.5.0",
                verified=True,
            ),
        ),
        "receipts": ("rcpt-publish",),
        "evidence_refs": ("ev-release",),
    }
    values.update(overrides)
    return ReleaseRecord(**values)


def make_world(
    *,
    project: str = "demo-project",
    roadmap: str = "R5",
    rev: int = 7,
    phase: str = "P6",
    watermark: SnapshotWatermark | None = None,
    main_handoff: MainHandoff | None = None,
    releases: tuple[ReleaseRecord, ...] = (),
    responsibilities: tuple[ResponsibilityItem, ...] = (),
    legacy_cards: tuple[LegacyCardRecord, ...] = (),
    pilots: tuple[PilotRecord, ...] = (),
    execution_rights: tuple[ExecutionRight, ...] = (),
    in_flight_effects: tuple[InFlightEffect, ...] = (),
    branches: tuple[MaintenanceBranch, ...] = (),
    evidence: tuple[EvidenceRecord, ...] = (),
    external_facts: tuple[Any, ...] = (),
    delivered: tuple[Any, ...] = (),
    recommendations: tuple[str, ...] = (),
    release_manifest_missing: bool = False,
    authorized_user: str | None = "alice",
    details: dict[str, Any] | None = None,
    use_default_main: bool = True,
) -> ExitWorldSnapshot:
    return ExitWorldSnapshot(
        project=project,
        roadmap=roadmap,
        rev=rev,
        phase=phase,
        watermark=watermark or SnapshotWatermark(rev=rev, digest="wm-demo", seq=1, generation=1),
        current_phase=phase,
        responsibilities=responsibilities,
        legacy_cards=legacy_cards,
        pilots=pilots,
        execution_rights=execution_rights,
        in_flight_effects=in_flight_effects,
        branches=branches,
        releases=releases,
        evidence=evidence,
        external_facts=external_facts,
        main_handoff=main_handoff if main_handoff is not None else (make_main_handoff() if use_default_main else None),
        delivered=delivered,
        recommendations=recommendations,
        release_manifest_missing=release_manifest_missing,
        authorized_user=authorized_user,
        details=dict(details or {}),
    )


def make_engine(
    world: ExitWorldSnapshot,
    *,
    ledger_path: Any = None,
    disposition_port: LocalDispositionPort | None = None,
    snapshot_port: Any = None,
    fault_hook: Any = None,
    authorized_user: str | None = None,
    clock: Any = None,
) -> RoadmapExit:
    kwargs: dict[str, Any] = {
        "facts_source": StaticFactsSource(world),
        "ledger": ExitLedger(ledger_path if ledger_path is not None else ":memory:"),
        "disposition_port": disposition_port or LocalDispositionPort(),
        "authorized_user": authorized_user,
    }
    if snapshot_port is not None:
        kwargs["snapshot_port"] = snapshot_port
    if fault_hook is not None:
        kwargs["fault_hook"] = fault_hook
    if clock is not None:
        kwargs["clock"] = clock
    return RoadmapExit(world.project, **kwargs)


def enter_closing(
    engine: RoadmapExit,
    prepared: Any,
    *,
    user: str = "alice",
    manifest_digest: str | None = None,
    decision: str = "enter_closing",
    quote: str = "进入收尾",
) -> Any:
    return engine.EnterClosing(
        prepared.exit_id,
        UserDecision(
            user_identity=user,
            decision=decision,
            quote_or_selection=quote,
            basis="用户选择进入收尾",
            at=FIXED_NOW,
            manifest_digest=manifest_digest or prepared.manifest_digest,
        ),
        now=FIXED_NOW,
    )


def close_decision(
    digest: str,
    *,
    user: str = "alice",
    decision: str = "close",
    quote: str = "同意关闭路标",
) -> UserDecision:
    return UserDecision(
        user_identity=user,
        decision=decision,
        quote_or_selection=quote,
        basis="单独取得的路标关闭决定",
        at=FIXED_NOW,
        manifest_digest=digest,
    )


def item_by_id(items: Any, item_id: str) -> Any:
    for item in items:
        if item.item_id == item_id:
            return item
    raise AssertionError(f"item not found: {item_id}")


def item_rev(item: Any) -> ItemRevision:
    return ItemRevision(item.item_id, item.revision)


def keep_receipt(receiver: str = "receiver-1", due: str = "2027-01-31") -> KeepReceipt:
    return KeepReceipt(
        receiver=receiver,
        due_date=due,
        queue="ongoing",
        actor="manager",
    )


def transfer_receipt(
    *,
    successor_id: str = "successor-1",
    recipient: str = "receiver-2",
    **overrides: Any,
) -> TransferReceipt:
    values = {
        "successor_id": successor_id,
        "successor_project": "demo-project",
        "recipient": recipient,
        "recipient_confirmed": True,
        "recipient_authorized": True,
        "recipient_valid": True,
        "confirmation": "我接手该项工作",
        "scope_complete": True,
        "confirmed_at": FIXED_NOW,
        "successor_scope": ("src/**",),
        "successor_remaining": ("未完成步骤",),
        "successor_next_action": "继续执行剩余步骤",
    }
    values.update(overrides)
    return TransferReceipt(**values)


def terminate_receipt(
    *,
    user: str = "alice",
    item_id: str = "",
    item_revision: int | None = None,
    decision: str = "approve",
    quote: str = "同意终止并接受损失",
    accepted_loss: bool = True,
    **proof_overrides: Any,
) -> TerminationReceipt:
    proof_values = {
        "user_identity": user,
        "decision": decision,
        "quote_or_selection": quote,
        "basis": "逐项确认",
        "at": FIXED_NOW,
        "credential_valid": True,
        "item_id": item_id,
        "item_revision": item_revision,
        "accepted_loss": accepted_loss,
        "loss_description": "未完成工作按损失终止",
    }
    proof_values.update(proof_overrides)
    return TerminationReceipt(
        confirmation=ConfirmationProof(**proof_values),
        accepted_loss=accepted_loss,
        loss_description="未完成工作按损失终止",
    )


def revoke_receipt(
    *,
    revoked_by: str = "manager",
    in_flight_checked: bool = True,
    right_inactive: bool = True,
    in_flight_unknown: tuple[str, ...] = (),
    resolved_in_flight: tuple[str, ...] = (),
) -> RevokeReceipt:
    return RevokeReceipt(
        revoked_by=revoked_by,
        revoked_at=FIXED_NOW,
        in_flight_checked=in_flight_checked,
        right_inactive=right_inactive,
        in_flight_unknown=in_flight_unknown,
        resolved_in_flight=resolved_in_flight,
        evidence_refs=("ev-revoke",),
    )


def mfp0156_world(
    *,
    phase: str = "P4",
    sup_a: str = "T079",
    sup_b: str = "T085",
    successor: str = "T091",
    rej_resolved: str = "T095",
    rej_unresolved: str = "T096",
    verified_supersede: bool = True,
    rej_resolved_flag: bool = True,
    rework_pending: bool = True,
    with_published_release: bool = True,
) -> ExitWorldSnapshot:
    """Isolated MFP-0156 fixture: recommendation 0 with four historical cards."""
    cards = (
        LegacyCardRecord(
            card_id=sup_a,
            title="历史替代卡 A",
            owner="manager",
            original_result="superseded",
            successor=successor,
            successor_owner="worker-successor",
            replacement_verified=verified_supersede,
            verification_basis="替代任务核实：同一目标与范围" if verified_supersede else "",
            reason="已由后继任务替代",
            evidence_refs=("ev-sup-a",) if verified_supersede else (),
        ),
        LegacyCardRecord(
            card_id=sup_b,
            title="历史替代卡 B",
            owner="manager",
            original_result="superseded",
            successor=successor,
            successor_owner="worker-successor",
            replacement_verified=verified_supersede,
            verification_basis="替代任务核实：接口成果保留" if verified_supersede else "",
            reason="已由后继任务替代",
            evidence_refs=("ev-sup-b",) if verified_supersede else (),
        ),
        LegacyCardRecord(
            card_id=rej_resolved,
            title="历史拒绝卡已决",
            owner="manager",
            original_result="rejected",
            rejected=True,
            formal_disposition=True,
            rejection_resolved=rej_resolved_flag,
            rework_pending=not rej_resolved_flag,
            has_obligation=not rej_resolved_flag,
            reason="重复提案已核实并拒绝",
            evidence_refs=("ev-rej-resolved",),
        ),
        LegacyCardRecord(
            card_id=rej_unresolved,
            title="历史拒绝卡未决",
            owner="worker-rework",
            original_result="rejected",
            rejected=True,
            formal_disposition=False,
            rejection_resolved=False,
            rework_pending=rework_pending,
            has_obligation=True,
            reason="拒绝待改",
            impact="未决拒绝仍有返工义务",
            next_action="返工或取得正式最终拒绝依据",
            evidence_refs=("ev-rej-unresolved",),
        ),
    )
    releases = (make_published_release("1.5.0"),) if with_published_release else ()
    return make_world(
        phase=phase,
        legacy_cards=cards,
        releases=releases,
        recommendations=(),
    )


def pilot(**overrides: Any) -> PilotRecord:
    values = {
        "pilot_id": "pilot-1",
        "title": "试点责任",
        "owner": "pilot-owner",
        "status": "active",
        "impact": "试点尚未解除",
        "next_action": "解除试点或取得续管回执",
    }
    values.update(overrides)
    return PilotRecord(**values)


def branch(**overrides: Any) -> MaintenanceBranch:
    values = {
        "branch_id": "maintenance-1",
        "from_ref": "R5-maintenance",
        "to_ref": "main",
        "merge_commit": "merge123",
        "conflicts": (),
        "resolved_by": None,
        "reviewed_by": "reviewer-1",
    }
    values.update(overrides)
    return MaintenanceBranch(**values)


def release_step(step_id: str, action: str, status: str = "done", **overrides: Any) -> ReleaseStep:
    values = {
        "step_id": step_id,
        "action": action,
        "status": status,
        "receipt": f"rcpt-{step_id}",
        "expected": "expected",
        "observed": "observed",
        "verified": True,
    }
    values.update(overrides)
    return ReleaseStep(**values)


def file_ledger(tmp_path: Any) -> ExitLedger:
    return ExitLedger(tmp_path / "exit-ledger.db")

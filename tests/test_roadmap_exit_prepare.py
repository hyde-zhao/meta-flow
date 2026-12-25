"""PrepareExit, freeze choice, and admission checks."""

from __future__ import annotations

import pytest
from test_roadmap_exit_support import (
    FIXED_NOW,
    branch,
    enter_closing,
    make_engine,
    make_published_release,
    make_world,
    pilot,
)

from meta_flow.roadmap_exit import (
    ExecutionRight,
    ExitError,
    InFlightEffect,
    LegacyCardRecord,
    MaintenanceBranch,
    PilotRecord,
    ReleaseRecord,
    ResponsibilityItem,
)


def test_prepare_enumerates_all_item_kinds_and_includes_non_recommendable() -> None:
    world = make_world(
        phase="P4",
        releases=(make_published_release("1.5.0"),),
        responsibilities=(
            ResponsibilityItem(
                item_id="inc-1",
                kind="increment",
                title="未发布增量",
                owner="worker-1",
                impact="增量待承接",
                deadline="2027-02-01",
            ),
            ResponsibilityItem(
                item_id="req-1",
                kind="requirement",
                title="未确认需求",
                owner="manager-1",
                impact="需求未确认",
            ),
        ),
        legacy_cards=(
            LegacyCardRecord(
                card_id="legacy-old",
                title="未核实替代",
                original_result="superseded",
                successor="new-task",
                replacement_verified=False,
                owner="manager-1",
            ),
        ),
        pilots=(pilot(),),
        execution_rights=(
            ExecutionRight(
                right_id="lease-1",
                title="进行中租约",
                owner="worker-1",
                active=True,
                task_ref="task-1",
                in_flight=("effect-1",),
            ),
        ),
        in_flight_effects=(
            InFlightEffect(
                effect_id="effect-1",
                title="发布动作",
                reference="lease-1",
                status="unknown",
            ),
        ),
        branches=(
            MaintenanceBranch(
                branch_id="maint-unverified",
                from_ref="maint",
                to_ref="main",
                merge_commit=None,
                conflicts=("src/a.py",),
                resolved_by=None,
                reviewed_by=None,
            ),
        ),
        evidence=(),
    )
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P4", now=FIXED_NOW)
    kinds = {item.kind for item in prepared.items}
    assert {
        "increment",
        "requirement",
        "legacy_card",
        "pilot",
        "execution_right",
        "in_flight",
        "branch",
        "release",
        "main_handoff",
    } <= kinds
    # all items enumerated including non-recommendable ones
    assert "legacy-old" in prepared.non_recommendable
    assert "lease-1" in prepared.non_recommendable
    assert "effect-1" in prepared.non_recommendable
    assert "maint-unverified" in prepared.non_recommendable
    rec_ids = {rec.item_id for rec in prepared.recommendations}
    assert {"legacy-old", "lease-1", "effect-1", "maint-unverified"} <= rec_ids
    for rec in prepared.recommendations:
        if not rec.recommendable:
            assert rec.recommended_action is None
        if rec.blocking_codes:
            assert rec.reason
        assert rec.item_id in rec_ids
    assert prepared.manifest_summary["blocking_count"] >= 5
    assert prepared.snapshot_watermark is not None
    assert prepared.snapshot_watermark["rev"] == 7
    assert prepared.skipped == ("P5", "P6")
    assert prepared.frozen is False
    assert prepared.status == "prepared"
    assert prepared.source_recommendations == ()


def test_prepare_does_not_freeze_until_user_chooses_closing() -> None:
    engine = make_engine(make_world(phase="P4"))
    prepared = engine.PrepareExit("R5", 7, "P4")
    assert engine.IsFrozen("R5") is False
    assert engine.CheckAdmission("R5", "dispatch").allowed is True
    assert engine.CheckAdmission("R5", "release").allowed is True

    inspect = enter_closing(engine, prepared)
    assert inspect.frozen is True
    assert engine.IsFrozen("R5") is True
    for operation in ("dispatch", "new_task", "release", "publish", "merge", "start_next_roadmap"):
        decision = engine.CheckAdmission("R5", operation)
        assert decision.allowed is False
        assert decision.frozen is True
        assert decision.exit_id == prepared.exit_id
    for operation in ("settle", "inspect", "end_roadmap", "audit", "query"):
        assert engine.CheckAdmission("R5", operation).allowed is True


def test_prepare_rejects_fake_phase_and_stale_rev() -> None:
    world = make_world(phase="P3")
    engine = make_engine(world)
    with pytest.raises(ExitError) as excinfo:
        engine.PrepareExit("R5", 7, "P4")
    assert excinfo.value.code == "PHASE_MISMATCH"
    assert "真实阶段" in (excinfo.value.alternative or "")
    assert "实际退出阶段" in excinfo.value.to_dict()["rule"]

    with pytest.raises(ExitError) as excinfo:
        engine.PrepareExit("R5", 8, "P3")
    assert excinfo.value.code == "REV_CONFLICT"


def test_prepare_rejects_project_mismatch() -> None:
    world = make_world(project="other-project", phase="P4")
    # engine is bound to world.project; simulate a source returning another project
    other = make_engine(make_world(project="demo-project", phase="P4"))
    other.facts_source.inner.world = world  # type: ignore[attr-defined]
    with pytest.raises(ExitError) as excinfo:
        other.PrepareExit("R5", 7, "P4")
    assert excinfo.value.code == "PROJECT_MISMATCH"


def test_enter_closing_user_continue_does_not_freeze() -> None:
    engine = make_engine(make_world(phase="P4"))
    prepared = engine.PrepareExit("R5", 7, "P4")
    with pytest.raises(ExitError) as excinfo:
        enter_closing(engine, prepared, decision="continue", quote="继续当前阶段")
    assert excinfo.value.code == "USER_CONFIRMATION_DENIED"
    assert engine.IsFrozen("R5") is False
    assert engine.Inspect(prepared.exit_id).status == "prepared"


def test_enter_closing_rejects_old_plan_digest() -> None:
    engine = make_engine(make_world(phase="P4"))
    prepared = engine.PrepareExit("R5", 7, "P4")
    with pytest.raises(ExitError) as excinfo:
        enter_closing(engine, prepared, manifest_digest="old-digest")
    assert excinfo.value.code == "OLD_DECISION"
    assert engine.IsFrozen("R5") is False


def test_ignored_old_authorizations_are_listed_not_used() -> None:
    world = make_world(
        phase="P4",
        execution_rights=(
            ExecutionRight(
                right_id="old-auth-1",
                title="旧授权",
                active=False,
                revoked=True,
                revoked_reason="expired",
            ),
        ),
        details={"legacy_authorizations": ("old-auth-2",)},
    )
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P4")
    assert prepared.ignored_old_authorizations == ("old-auth-1", "old-auth-2")
    old_item = next(i for i in prepared.items if i.item_id == "old-auth-1")
    assert old_item.resolved is True
    assert old_item.blocking is False
    assert "old-auth" not in " ".join(r.item_id for r in prepared.recommendations if r.recommended_action)


def test_release_records_are_enumerated_with_facts() -> None:
    world = make_world(
        phase="P5",
        releases=(
            make_published_release("1.5.0"),
            ReleaseRecord(
                release_id="rel-partial",
                version="1.5.1",
                status="partial",
                verified=True,
                first_release=False,
                steps=(),
                receipts=("rcpt-p",),
                remediation_owner="worker-fix",
                details={
                    "remediation_acceptance": {
                        "owner": "worker-fix",
                        "verified_by": "manager",
                        "verified_at": "2026-12-25T00:00:00+00:00",
                        "evidence_refs": ("ev-fix",),
                    }
                },
            ),
        ),
        branches=(branch(),),
        pilots=(pilot(status="continued", continuation_receiver="pilot-owner", continuation_confirmed=True),),
    )
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P5")
    assert prepared.blockers == ()
    assert prepared.skipped == ("P6",)


def test_pilot_legacy_and_branch_block() -> None:
    world = make_world(
        phase="P4",
        pilots=(PilotRecord(pilot_id="p1", title="试点", status="active"),),
        legacy_cards=(LegacyCardRecord(card_id="l1", title="旧卡", original_result="rejected", rejected=True),),
        branches=(branch(merge_commit=None),),
    )
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P4")
    codes = {b.code for b in prepared.blockers}
    assert "PILOT_UNRESOLVED" in codes
    assert "LEGACY_UNRESOLVED" in codes
    assert "BRANCH_UNVERIFIED" in codes
    assert prepared.frozen is False

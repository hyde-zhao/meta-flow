"""MFP-0156 isolated regression: four historical cards, two ID sets, P4 exit."""

from __future__ import annotations

import json

import pytest
from test_roadmap_exit_support import (
    FIXED_NOW,
    close_decision,
    enter_closing,
    item_by_id,
    item_rev,
    keep_receipt,
    make_engine,
    make_main_handoff,
    make_published_release,
    make_world,
    mfp0156_world,
    transfer_receipt,
)

from meta_flow.roadmap_exit import (
    ExitError,
    InMemorySnapshotPort,
    LocalDispositionPort,
    RoadmapExit,
    TaskFlowFactsSource,
    VerificationReceipt,
)
from meta_flow.task_flow import CloseRecord, TaskFlow, TaskState


@pytest.mark.parametrize(
    ("ids", "successor"),
    [
        ({}, "T091"),
        (
            {
                "sup_a": "OLD-A",
                "sup_b": "OLD-B",
                "rej_resolved": "REJ-DONE",
                "rej_unresolved": "REJ-OPEN",
            },
            "NEW-SUCCESSOR",
        ),
    ],
)
def test_mfp0156_four_cards_classified_and_disposed_from_user_handoff(
    ids: dict[str, str], successor: str
) -> None:
    world = mfp0156_world(
        successor=successor,
        sup_a=ids.get("sup_a", "T079"),
        sup_b=ids.get("sup_b", "T085"),
        rej_resolved=ids.get("rej_resolved", "T095"),
        rej_unresolved=ids.get("rej_unresolved", "T096"),
    )
    sup_a = ids.get("sup_a", "T079")
    sup_b = ids.get("sup_b", "T085")
    rej_resolved = ids.get("rej_resolved", "T095")
    rej_unresolved = ids.get("rej_unresolved", "T096")
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P4", now=FIXED_NOW)
    assert prepared.source_recommendations == ()
    legacy_items = [i for i in prepared.items if i.kind == "legacy_card"]
    assert {i.item_id for i in legacy_items} == {
        sup_a,
        sup_b,
        rej_resolved,
        rej_unresolved,
    }

    a = item_by_id(prepared.items, sup_a)
    b = item_by_id(prepared.items, sup_b)
    done = item_by_id(prepared.items, rej_resolved)
    pending = item_by_id(prepared.items, rej_unresolved)
    assert a.classification == "superseded_verified"
    assert a.resolved is True and a.blocking is False
    assert a.original_result == "superseded"
    assert a.user_visible is False
    assert a.details["next_owner"] == "worker-successor"
    assert "ev-sup-a" in a.details["evidence_refs"]
    assert b.classification == "superseded_verified"
    assert done.classification == "rejected_resolved"
    assert done.resolved is True and done.blocking is False
    assert done.original_result == "rejected"
    assert done.user_visible is False
    assert "重复提案已核实并拒绝" in done.details["reason"]
    assert "ev-rej-resolved" in done.details["evidence_refs"]

    assert pending.classification == "rejected_unresolved"
    assert pending.resolved is False and pending.blocking is True
    assert pending.original_result == "rejected"
    assert pending.details["next_owner"] == "worker-rework"
    assert "ev-rej-unresolved" in pending.details["evidence_refs"]
    assert {r.code for r in pending.blocking_reasons} == {"LEGACY_UNRESOLVED"}
    assert {b.code for b in prepared.blockers} == {"LEGACY_UNRESOLVED"}
    # recommendation 0 must not imply closable
    assert prepared.status == "prepared"

    inspect = enter_closing(engine, prepared)
    assert inspect.closable is False
    with pytest.raises(ExitError) as excinfo:
        engine.EndRoadmap(
            prepared.exit_id,
            inspect.manifest_digest,
            close_decision(inspect.manifest_digest),
        )
    assert excinfo.value.code == "EXIT_BLOCKED"
    assert any(
        b["code"] == "LEGACY_UNRESOLVED"
        for b in excinfo.value.details["blocking_reasons"]
    )

    # resolve pending rejection via transfer with recipient confirmation
    engine.Settle(
        prepared.exit_id,
        item_rev(pending),
        "transfer",
        transfer_receipt(successor_id=successor + "-FOLLOWUP", recipient="successor-owner"),
        now=FIXED_NOW,
    )
    final = engine.Inspect(prepared.exit_id)
    assert final.closable is True
    closed = engine.EndRoadmap(
        prepared.exit_id,
        final.manifest_digest,
        close_decision(final.manifest_digest),
        now=FIXED_NOW,
    )
    assert closed.closed is True
    assert closed.skipped == ("P5", "P6")
    assert closed.exit_kind == "early"
    assert [r["version"] for r in closed.releases] == ["1.5.0"]
    assert closed.releases[0]["verified"] is True

    public_payload = json.dumps(closed.to_dict(), ensure_ascii=False)
    for card_id in (sup_a, sup_b, rej_resolved, rej_unresolved):
        assert card_id not in public_payload
    for title in ("历史替代卡 A", "历史替代卡 B", "历史拒绝卡已决", "历史拒绝卡未决"):
        assert title not in public_payload
    # transferred legacy responsibility still records an owner without closed ids
    owners = [o for o in closed.remaining_owners if o.get("kind") == "legacy_transferred"]
    assert owners and owners[0]["owner"] == "successor-owner"
    assert owners[0]["successor"] == successor + "-FOLLOWUP"

    # internal audit preserves original results, reasons, evidence and next owners
    internal = engine.Inspect(prepared.exit_id, audience="internal")
    audit = internal.internal_audit
    assert audit is not None
    audit_items = {i["item_id"]: i for i in audit["items"]}
    assert audit_items[sup_a]["classification"] == "superseded_verified"
    assert audit_items[rej_resolved]["classification"] == "rejected_resolved"
    assert audit_items[rej_resolved]["original_result"] == "rejected"
    assert audit_items[rej_unresolved]["classification"] == "transferred"
    assert audit_items[rej_unresolved]["original_result"] == "rejected"
    assert "ev-rej-unresolved" in audit_items[rej_unresolved]["details"]["evidence_refs"]
    assert audit_items[rej_unresolved]["details"]["next_owner"] == "worker-rework"


def test_mfp0156_unverified_replacement_blocks_and_verifies_without_fabrication() -> None:
    world = mfp0156_world(verified_supersede=False)
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P4")
    codes = {b.code for b in prepared.blockers}
    assert "LEGACY_REPLACEMENT_UNVERIFIED" in codes
    assert "T079" in prepared.non_recommendable
    assert "T085" in prepared.non_recommendable
    rec_a = next(r for r in prepared.recommendations if r.item_id == "T079")
    assert rec_a.recommendable is False
    assert rec_a.recommended_action is None

    inspect = enter_closing(engine, prepared)
    assert inspect.closable is False
    t079 = item_by_id(inspect.items, "T079")
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(t079),
            "verify",
            VerificationReceipt(
                verified_by="manager",
                fields={"successor": "T091", "replacement_verified": True},
            ),
        )
    assert excinfo.value.code == "LEGACY_REPLACEMENT_UNVERIFIED"
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(t079),
            "verify",
            VerificationReceipt(
                verified_by="manager",
                fields={"successor": "T079", "replacement_verified": True, "verification_basis": "x"},
            ),
        )
    assert excinfo.value.code == "LEGACY_REPLACEMENT_UNVERIFIED"

    engine.Settle(
        prepared.exit_id,
        item_rev(t079),
        "verify",
        VerificationReceipt(
            verified_by="manager",
            fields={
                "successor": "T091",
                "replacement_verified": True,
                "verification_basis": "核验替代任务成果与范围一致",
            },
            evidence_refs=("ev-reverify-a",),
        ),
    )
    t085 = item_by_id(engine.Inspect(prepared.exit_id).items, "T085")
    engine.Settle(
        prepared.exit_id,
        item_rev(t085),
        "verify",
        VerificationReceipt(
            verified_by="manager",
            fields={
                "successor": "T091",
                "replacement_verified": True,
                "verification_basis": "核验替代任务接口保留",
            },
            evidence_refs=("ev-reverify-b",),
        ),
    )
    still = engine.Inspect(prepared.exit_id)
    assert {b.code for b in still.blockers} == {"LEGACY_UNRESOLVED"}
    pending = item_by_id(still.items, "T096")
    engine.Settle(
        prepared.exit_id,
        item_rev(pending),
        "verify",
        VerificationReceipt(
            verified_by="manager",
            status="final_rejected",
            fields={
                "resolution": "final_rejected",
                "formal_disposition": True,
                "rejection_resolved": True,
                "rework_pending": False,
                "has_obligation": False,
                "basis": "重复提案重复且无交付义务",
            },
            evidence_refs=("ev-final-reject",),
        ),
    )
    done = engine.Inspect(prepared.exit_id)
    assert done.closable is True
    rejected = item_by_id(done.items, "T096")
    assert rejected.original_result == "rejected"
    closed = engine.EndRoadmap(
        prepared.exit_id,
        done.manifest_digest,
        close_decision(done.manifest_digest),
    )
    assert closed.closed is True
    assert closed.skipped == ("P5", "P6")
    public_payload = json.dumps(closed.to_dict(), ensure_ascii=False)
    for card_id in ("T079", "T085", "T095", "T096"):
        assert card_id not in public_payload
    internal = engine.Inspect(prepared.exit_id, audience="internal")
    audit_items = {i["item_id"]: i for i in internal.internal_audit["items"]}
    assert audit_items["T096"]["original_result"] == "rejected"
    assert audit_items["T096"]["classification"] == "rejected_resolved"
    assert audit_items["T079"]["classification"] == "superseded_verified"


def test_mfp0156_rejection_cannot_be_changed_to_accepted_at_exit() -> None:
    world = mfp0156_world()
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine, prepared)
    pending = item_by_id(inspect.items, "T096")
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(pending),
            "verify",
            VerificationReceipt(
                verified_by="manager",
                status="accepted",
                fields={"resolution": "accepted", "basis": "直接改成已验收"},
            ),
        )
    assert excinfo.value.code == "LEGACY_ACCEPTANCE_NOT_ALLOWED"
    assert "不得" in excinfo.value.message
    still = engine.Inspect(prepared.exit_id)
    item = item_by_id(still.items, "T096")
    assert item.original_result == "rejected"
    assert item.resolved is False
    assert item.blocking is True
    assert still.closable is False

    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(item),
            "verify",
            VerificationReceipt(
                verified_by="manager",
                status="final_rejected",
                fields={
                    "resolution": "final_rejected",
                    "formal_disposition": False,
                },
            ),
        )
    assert excinfo.value.code == "LEGACY_UNRESOLVED"


def test_mfp0156_p4_skips_p5_p6_without_empty_stage_records() -> None:
    world = mfp0156_world(phase="P4")
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine, prepared)
    pending = item_by_id(inspect.items, "T096")
    engine.Settle(
        prepared.exit_id,
        item_rev(pending),
        "transfer",
        transfer_receipt(successor_id="T091", recipient="worker-successor"),
    )
    final = engine.Inspect(prepared.exit_id)
    closed = engine.EndRoadmap(
        prepared.exit_id,
        final.manifest_digest,
        close_decision(final.manifest_digest),
    )
    assert closed.actual_phase == "P4"
    assert closed.skipped == ("P5", "P6")
    assert closed.exit_kind == "early"
    event_kinds = [ev["kind"] for ev in engine.Audit(prepared.exit_id)]
    assert all("P5" not in str(kind) and "P6" not in str(kind) for kind in event_kinds)
    assert closed.releases and all(r["verified"] for r in closed.releases)


def test_s10_history_fixture_isolated_from_migration_input() -> None:
    # S10 regression branch: historical fixture in its own isolated world
    fixture_world = mfp0156_world(phase="P4")
    fixture_engine = make_engine(fixture_world)
    fixture_prepared = fixture_engine.PrepareExit("R5", 7, "P4")
    fixture_ids = {
        item.item_id
        for item in fixture_prepared.items
        if item.kind == "legacy_card"
    }
    assert fixture_ids == {"T079", "T085", "T095", "T096"}
    assert {b.code for b in fixture_prepared.blockers} == {"LEGACY_UNRESOLVED"}

    # S10 migration branch: imported input has no fixture IDs or legacy cards
    from meta_flow.roadmap_exit import (
        ImportedItem,
        ImportedProjectState,
        imported_to_world,
        rebuild_exit_check,
    )

    imported = ImportedProjectState(
        project="demo-project",
        roadmap="R5",
        rev=7,
        phase="P4",
        responsibilities=(
            ImportedItem(
                item_id="mig-task",
                kind="responsibility",
                title="迁移任务",
                owner="worker-1",
                continuation_basis=("outcome:mig-1",),
                next_action="继续执行",
                deadline="2027-03-01",
            ),
        ),
        releases=(make_published_release("1.5.0"),),
        recommendations=(),
        main_handoff=make_main_handoff(),
    )
    report = rebuild_exit_check(imported)
    assert [i["item_id"] for i in report.effective_responsibilities] == [
        "mig-task"
    ]
    report_text = json.dumps(report.to_dict(), ensure_ascii=False)
    for fixture_id in ("T079", "T085", "T091", "T095", "T096"):
        assert fixture_id not in report_text

    migration_world = imported_to_world(imported)
    migration_engine = make_engine(migration_world, authorized_user="alice")
    migration_prepared = migration_engine.PrepareExit("R5", 7, "P4")
    assert not any(
        item.kind == "legacy_card" for item in migration_prepared.items
    )
    inspect = enter_closing(migration_engine, migration_prepared)
    item = item_by_id(inspect.items, "mig-task")
    migration_engine.Settle(
        migration_prepared.exit_id,
        item_rev(item),
        "keep",
        keep_receipt("mig-owner", "2027-04-01"),
    )
    final = migration_engine.Inspect(migration_prepared.exit_id)
    closed = migration_engine.EndRoadmap(
        migration_prepared.exit_id,
        final.manifest_digest,
        close_decision(final.manifest_digest),
    )
    assert closed.closed is True
    assert closed.skipped == ("P5", "P6")
    # fixture branch still unchanged and independently blocked
    still_fixture = fixture_engine.Inspect(fixture_prepared.exit_id)
    assert still_fixture.closable is False
    assert {
        item.item_id
        for item in still_fixture.items
        if item.kind == "legacy_card"
    } == fixture_ids


def test_mfp0156_real_taskflow_projection_still_blocks() -> None:
    project = "demo-project"
    tf = TaskFlow()
    tasks = [
        TaskState(
            project=project,
            task_id="T079",
            title="历史替代卡 A",
            open=False,
            result="superseded",
            superseded_by="T091",
            close=CloseRecord(
                category="SUPERSEDED",
                original_result="superseded",
                last_responsible="manager",
                successor="T091",
                evidence_refs=("ev-sup-a",),
                close_reason="替代任务核实：同一目标与范围",
            ),
        ),
        TaskState(
            project=project,
            task_id="T085",
            title="历史替代卡 B",
            open=False,
            result="superseded",
            superseded_by="T091",
            close=CloseRecord(
                category="SUPERSEDED",
                original_result="superseded",
                last_responsible="manager",
                successor="T091",
                evidence_refs=("ev-sup-b",),
                close_reason="替代任务核实：接口成果保留",
            ),
        ),
        TaskState(
            project=project,
            task_id="T095",
            title="历史拒绝卡已决",
            open=False,
            result="rejected",
            rejection_reason="重复提案已核实并拒绝",
            close=CloseRecord(
                category="FINAL_REJECTED",
                original_result="rejected",
                last_responsible="manager",
                close_reason="重复提案已核实并拒绝",
                evidence_refs=("ev-rej-resolved",),
            ),
        ),
        TaskState(
            project=project,
            task_id="T096",
            title="历史拒绝卡未决",
            open=False,
            result="rework",
            owner="worker-rework",
            rejection_reason="拒绝待改",
            next_action="返工或取得正式最终拒绝依据",
            rework_count=1,
            obligations=("补测",),
        ),
    ]
    for task in tasks:
        tf.register(task)
    views = tf.views()
    assert views.recommendations(project) == []
    assert views.handoff(project, audience="user")["open_tasks"] == []

    extra = make_world(
        project=project,
        phase="P4",
        releases=(make_published_release("1.5.0"),),
    )
    source = TaskFlowFactsSource(
        tf,
        project,
        "R5",
        rev=7,
        phase="P4",
        extra=extra,
    )
    engine = RoadmapExit(
        project,
        facts_source=source,
        ledger=":memory:",
        disposition_port=LocalDispositionPort(),
        snapshot_port=InMemorySnapshotPort(),
        authorized_user="alice",
    )
    prepared = engine.PrepareExit("R5", 7, "P4")
    assert prepared.source_recommendations == ()
    classes = {
        item.item_id: item.classification
        for item in prepared.items
        if item.kind == "legacy_card"
    }
    assert classes == {
        "T079": "superseded_verified",
        "T085": "superseded_verified",
        "T095": "rejected_resolved",
        "T096": "rejected_unresolved",
    }
    assert {b.code for b in prepared.blockers} == {"LEGACY_UNRESOLVED"}
    inspect = enter_closing(engine, prepared)
    pending = item_by_id(inspect.items, "T096")
    engine.Settle(
        prepared.exit_id,
        item_rev(pending),
        "transfer",
        transfer_receipt(successor_id="T091", recipient="worker-successor"),
    )
    final = engine.Inspect(prepared.exit_id)
    closed = engine.EndRoadmap(
        prepared.exit_id,
        final.manifest_digest,
        close_decision(final.manifest_digest),
    )
    assert closed.closed is True
    payload = json.dumps(closed.to_dict(), ensure_ascii=False)
    for card_id in ("T079", "T085", "T095", "T096"):
        assert card_id not in payload
    assert tf.views().recommendations(project) == []

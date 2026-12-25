"""EndRoadmap: phases, release facts, handoff, decisions, retries, concurrency."""

from __future__ import annotations

import concurrent.futures
import threading

import pytest
from test_roadmap_exit_support import (
    FIXED_NOW,
    branch,
    close_decision,
    enter_closing,
    item_by_id,
    item_rev,
    keep_receipt,
    make_engine,
    make_published_release,
    make_world,
    release_step,
    terminate_receipt,
)

from meta_flow.roadmap_exit import (
    EXIT_EVENT_KIND,
    EvidenceRecord,
    ExitError,
    ExitLedger,
    InMemorySnapshotPort,
    MainHandoff,
    MainHandoffReceipt,
    ReleaseRecord,
    ResponsibilityItem,
    RoadmapExit,
    SimulatedDisconnect,
    StaticFactsSource,
    UserDecision,
    VerificationReceipt,
)


def _prepare_enter_close(engine, world, *, phase=None, user="alice"):
    phase = phase or world.phase
    prepared = engine.PrepareExit("R5", world.rev, phase, now=FIXED_NOW)
    inspect = enter_closing(engine, prepared, user=user)
    return prepared, inspect


@pytest.mark.parametrize("phase", ["P1", "P2", "P3", "P4", "P5", "P6"])
def test_exit_from_each_of_six_phases(phase: str) -> None:
    published = phase in {"P4", "P5", "P6"}
    releases = (make_published_release("1.5.0"),) if published else ()
    world = make_world(phase=phase, releases=releases)
    engine = make_engine(world)
    prepared, inspect = _prepare_enter_close(engine, world, phase=phase)
    assert inspect.blockers == ()
    result = engine.EndRoadmap(
        prepared.exit_id,
        inspect.manifest_digest,
        close_decision(inspect.manifest_digest),
        now=FIXED_NOW,
    )
    assert result.closed is True
    assert result.actual_phase == phase
    idx = ["P1", "P2", "P3", "P4", "P5", "P6"].index(phase)
    expected_skipped = tuple(["P1", "P2", "P3", "P4", "P5", "P6"][idx + 1 :])
    assert result.skipped == expected_skipped
    if phase == "P6":
        assert result.skipped == ()
        assert result.exit_kind == "normal"
    elif published:
        assert result.exit_kind == "early"
    else:
        assert result.exit_kind == "prelaunch"
    if published:
        assert result.release_state == "published"
        assert result.unpublished is False
        assert len(result.releases) == 1
        assert result.releases[0]["manifest_digest"] == "manifest-digest-1"
    else:
        assert result.release_state == "unpublished"
        assert result.unpublished is True
        assert result.releases == ()
        # no fabricated release/stage artifacts
        event_kinds = {ev["kind"] for ev in engine.Audit(prepared.exit_id)}
        assert event_kinds <= {
            "roadmap.exit.prepared",
            "roadmap.exit.enter_closing",
            "roadmap.exit.settled",
            EXIT_EVENT_KIND,
        }


def test_p4_prelaunch_keeps_unpublished_and_skips_p5_p6() -> None:
    world = make_world(phase="P4", releases=())
    engine = make_engine(world)
    prepared, inspect = _prepare_enter_close(engine, world)
    result = engine.EndRoadmap(
        prepared.exit_id,
        inspect.manifest_digest,
        close_decision(inspect.manifest_digest),
    )
    assert result.closed is True
    assert result.release_state == "unpublished"
    assert result.unpublished is True
    assert result.releases == ()
    assert result.skipped == ("P5", "P6")
    assert result.exit_kind == "prelaunch"
    assert result.main_receipt["recipient"] == "main-receiver"


def test_p1_p2_unfinished_work_goes_to_user_decided_destinations() -> None:
    world = make_world(
        phase="P2",
        responsibilities=(
            ResponsibilityItem(
                item_id="req-1",
                kind="requirement",
                title="未确认需求",
                owner="manager-1",
                impact="需求尚未确认",
                deadline="2027-01-15",
            ),
            ResponsibilityItem(
                item_id="design-1",
                kind="design",
                title="未冻结设计",
                owner="designer-1",
                impact="设计尚未冻结",
            ),
        ),
    )
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P2")
    inspect = enter_closing(engine, prepared)
    assert inspect.closable is False
    req = item_by_id(inspect.items, "req-1")
    design = item_by_id(inspect.items, "design-1")
    engine.Settle(
        prepared.exit_id,
        item_rev(req),
        "keep",
        keep_receipt("ongoing-req-owner", "2027-01-31"),
    )
    engine.Settle(
        prepared.exit_id,
        item_rev(design),
        "terminate",
        terminate_receipt(item_id="design-1", item_revision=design.revision),
    )
    after = engine.Inspect(prepared.exit_id)
    assert after.closable is True
    result = engine.EndRoadmap(
        prepared.exit_id,
        after.manifest_digest,
        close_decision(after.manifest_digest),
    )
    assert result.closed is True
    assert result.release_state == "unpublished"
    assert result.unpublished is True
    assert result.releases == ()
    assert result.skipped == ("P3", "P4", "P5", "P6")
    assert result.exit_kind == "prelaunch"
    # no empty specs/tasks were fabricated: only the explicit open items and main handoff
    assert {i.item_id for i in after.items} == {"req-1", "design-1", "main-handoff"}
    gaps = {g["item_id"]: g for g in result.delivery_gaps}
    assert gaps["req-1"]["disposition"] == "kept"
    assert gaps["req-1"]["owner"] == "ongoing-req-owner"
    assert gaps["design-1"]["disposition"] == "terminated_with_confirmation"


def test_releases_keep_only_verified_facts_and_partial_steps() -> None:
    partial = ReleaseRecord(
        release_id="rel-partial",
        version="1.5.1",
        status="partial",
        manifest_digest="dg-partial",
        candidate_id="cand-1.5.1",
        verified=True,
        first_release=False,
        steps=(
            release_step("build", "build", "done"),
            release_step("publish", "publish", "done"),
            release_step("tag", "tag", "failed", receipt="rcpt-tag-failed", verified=False),
        ),
        receipts=("rcpt-publish",),
        remediation_owner="worker-fix",
        remediation_deadline="2027-02-15",
        evidence_refs=("ev-partial",),
    )
    world = make_world(
        phase="P4",
        releases=(make_published_release("1.5.0"), partial),
    )
    engine = make_engine(world)
    prepared, inspect = _prepare_enter_close(engine, world)
    # An unverified failure still needs reconciliation before exit.
    assert not inspect.closable
    assert "RELEASE_UNKNOWN" in {b.code for b in inspect.blockers}
    item = item_by_id(inspect.items, partial.release_id)
    with pytest.raises(ExitError, match="阻塞"):
        engine.EndRoadmap(prepared.exit_id, inspect.manifest_digest,
                          close_decision(inspect.manifest_digest))
    engine.Settle(
        prepared.exit_id, item_rev(item), "verify",
        VerificationReceipt(
            verified_by="release-manager", status="partial",
            fields={"steps": [*partial.steps[:2], release_step("tag", "tag", "done",
                                                              receipt="rcpt-tag-rechecked")]},
        ),
    )
    inspect = engine.Inspect(prepared.exit_id)
    result = engine.EndRoadmap(
        prepared.exit_id,
        inspect.manifest_digest,
        close_decision(inspect.manifest_digest),
    )
    assert result.closed is True
    assert result.release_state == "partial"
    assert [r["version"] for r in result.releases] == ["1.5.0", "1.5.1"]
    by_version = {r["version"]: r for r in result.releases}
    assert by_version["1.5.0"]["status"] == "published"
    assert by_version["1.5.0"]["verified"] is True
    assert by_version["1.5.1"]["status"] == "partial"
    assert by_version["1.5.1"]["remediation_owner"] == "worker-fix"
    steps = {s["step_id"]: s for s in by_version["1.5.1"]["steps"]}
    assert steps["tag"]["status"] == "done"
    assert steps["tag"]["receipt"] == "rcpt-tag-rechecked"
    audit = engine.Audit(prepared.exit_id)[-1]["payload"]["internal_audit"]
    original = audit["original_release_steps"]["rel-partial"][-1]
    assert original["status"] == "failed" and original["receipt"] == "rcpt-tag-failed"
    assert result.skipped == ("P5", "P6")
    assert result.exit_kind == "early"


def test_unverified_published_claim_blocked_and_never_fabricated() -> None:
    fake = ReleaseRecord(
        release_id="rel-fake",
        version="1.5.0",
        status="published",
        manifest_digest=None,
        verified=False,
        first_release=True,
        receipts=(),
        evidence_refs=(),
    )
    world = make_world(phase="P3", releases=(fake,))
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P3")
    inspect = enter_closing(engine, prepared)
    codes = {b.code for b in inspect.blockers}
    assert "NO_FIRST_RELEASE_PROOF" in codes
    item = item_by_id(inspect.items, "rel-fake")
    with pytest.raises(ExitError) as excinfo:
        engine.EndRoadmap(
            prepared.exit_id,
            inspect.manifest_digest,
            close_decision(inspect.manifest_digest),
        )
    assert excinfo.value.code == "EXIT_BLOCKED"
    # cannot verify as published without manifest digest and receipt
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(item),
            "verify",
            VerificationReceipt(verified_by="release-manager", status="published"),
        )
    assert excinfo.value.code == "NO_FIRST_RELEASE_PROOF"
    # verify as unpublished is allowed and preserved
    engine.Settle(
        prepared.exit_id,
        item_rev(item),
        "verify",
        VerificationReceipt(verified_by="release-manager", status="unpublished"),
    )
    final = engine.Inspect(prepared.exit_id)
    assert final.release_state == "unpublished"
    assert final.closable is True
    closed = engine.EndRoadmap(
        prepared.exit_id,
        final.manifest_digest,
        close_decision(final.manifest_digest),
    )
    assert closed.releases == ()
    assert closed.unpublished is True


def test_published_without_proof_is_blocked() -> None:
    proof = ReleaseRecord(
        release_id="rel-proofless",
        version="1.5.0",
        status="published",
        manifest_digest="dg-no-proof",
        verified=True,
        first_release=True,
        steps=(),
        receipts=(),
        evidence_refs=(),
    )
    world = make_world(phase="P4", releases=(proof,))
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine, prepared)
    codes = {b.code for b in inspect.blockers}
    assert "NO_FIRST_RELEASE_PROOF" in codes
    with pytest.raises(ExitError) as excinfo:
        engine.EndRoadmap(
            prepared.exit_id,
            inspect.manifest_digest,
            close_decision(inspect.manifest_digest),
        )
    assert excinfo.value.code == "EXIT_BLOCKED"


def test_unknown_release_receipt_blocks_until_verified() -> None:
    unknown = ReleaseRecord(
        release_id="rel-unknown",
        version="1.5.1",
        status="unknown",
        first_release=False,
        verified=False,
        remediation_owner="release-owner",
    )
    world = make_world(
        phase="P4",
        releases=(make_published_release("1.5.0"), unknown),
    )
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine, prepared)
    assert {b.code for b in inspect.blockers} == {"RELEASE_UNKNOWN"}
    item = item_by_id(inspect.items, "rel-unknown")
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(item),
            "verify",
            VerificationReceipt(verified_by="release-manager"),
        )
    assert excinfo.value.code == "RELEASE_UNKNOWN"
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(item),
            "verify",
            VerificationReceipt(
                verified_by="release-manager",
                status="published",
                fields={"version": "1.5.1", "manifest_digest": None, "receipts": ()},
            ),
        )
    assert excinfo.value.code == "RELEASE_UNVERIFIED"
    engine.Settle(
        prepared.exit_id,
        item_rev(item),
        "verify",
        VerificationReceipt(
            verified_by="release-manager",
            status="published",
            fields={
                "version": "1.5.1",
                "manifest_digest": "dg-real-1.5.1",
                "receipts": ("rcpt-real",),
            },
            evidence_refs=("ev-real",),
        ),
    )
    final = engine.Inspect(prepared.exit_id)
    assert final.closable is True
    closed = engine.EndRoadmap(
        prepared.exit_id,
        final.manifest_digest,
        close_decision(final.manifest_digest),
    )
    assert closed.release_state == "published"
    found = next(r for r in closed.releases if r["release_id"] == "rel-unknown")
    assert found["manifest_digest"] == "dg-real-1.5.1"
    assert found["receipts"] == ["rcpt-real"]


def test_missing_evidence_cannot_be_kept_or_transferred_away() -> None:
    missing = EvidenceRecord(
        evidence_id="ev-gone",
        title="缺失证据",
        required=True,
        preserved=False,
        verified=False,
        alias="缺失卡",
    )
    world = make_world(phase="P4", evidence=(missing,))
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine, prepared)
    item = item_by_id(inspect.items, "ev-gone")
    assert item.allowed_actions == ("verify", "terminate")
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(item),
            "keep",
            keep_receipt(),
        )
    assert excinfo.value.code == "ACTION_NOT_ALLOWED"
    assert excinfo.value.details["allowed_actions"] == ["verify", "terminate"]
    with pytest.raises(ExitError) as excinfo:
        engine.EndRoadmap(
            prepared.exit_id,
            inspect.manifest_digest,
            close_decision(inspect.manifest_digest),
        )
    assert excinfo.value.code == "EXIT_BLOCKED"


def test_main_handoff_absent_defaults_to_steward_and_recovers() -> None:
    world = make_world(phase="P4", use_default_main=False)
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine, prepared)
    assert {b.code for b in inspect.blockers} == {"MAIN_HANDOFF_INCOMPLETE"}
    main_item = item_by_id(inspect.items, "main-handoff")
    assert main_item.owner == "manager"
    engine.Settle(
        prepared.exit_id,
        item_rev(main_item),
        "verify",
        MainHandoffReceipt(
            recipient="main-owner",
            commit="cafe123",
            confirmed=True,
            steward="manager",
        ),
    )
    final = engine.Inspect(prepared.exit_id)
    assert final.closable is True
    closed = engine.EndRoadmap(
        prepared.exit_id,
        final.manifest_digest,
        close_decision(final.manifest_digest),
    )
    assert closed.main_receipt["recipient"] == "main-owner"
    assert closed.main_receipt["commit"] == "cafe123"


def test_partial_release_requires_remediation_and_verified_steps() -> None:
    partial = ReleaseRecord(
        release_id="rel-partial",
        version="1.5.1",
        status="partial",
        verified=True,
        first_release=False,
        steps=(release_step("tag", "tag", "unknown", verified=False),),
        remediation_owner=None,
        receipts=("rcpt-publish",),
    )
    world = make_world(phase="P5", releases=(partial,))
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P5")
    inspect = enter_closing(engine, prepared)
    codes = {b.code for b in inspect.blockers}
    assert "RELEASE_UNKNOWN" in codes
    assert "UNCONTAINED_REMEDIATION" in codes
    item = item_by_id(inspect.items, "rel-partial")
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(item),
            "verify",
            VerificationReceipt(
                verified_by="release-manager",
                status="partial",
                fields={"remediation_owner": "fix-owner"},
            ),
        )
    assert excinfo.value.code == "RELEASE_UNKNOWN"
    engine.Settle(
        prepared.exit_id,
        item_rev(item),
        "verify",
        VerificationReceipt(
            verified_by="release-manager",
            status="partial",
            fields={
                "remediation_owner": "fix-owner",
                "steps": [
                    {
                        "step_id": "tag",
                        "action": "tag",
                        "status": "done",
                        "receipt": "rcpt-tag",
                        "verified": True,
                    }
                ],
            },
            evidence_refs=("ev-tag-check",),
        ),
    )
    final = engine.Inspect(prepared.exit_id)
    assert final.closable is True
    closed = engine.EndRoadmap(
        prepared.exit_id,
        final.manifest_digest,
        close_decision(final.manifest_digest),
    )
    assert closed.release_state == "partial"
    rel = next(r for r in closed.releases if r["release_id"] == "rel-partial")
    assert rel["remediation_owner"] == "fix-owner"
    assert rel["steps"][0]["receipt"] == "rcpt-tag"


def test_branch_merge_facts_checked_before_handoff() -> None:
    world = make_world(
        phase="P4",
        releases=(make_published_release("1.5.0"),),
        branches=(
            branch(conflicts=("src/x.py",), resolved_by=None, reviewed_by=None),
        ),
    )
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine, prepared)
    assert {b.code for b in inspect.blockers} == {"BRANCH_UNVERIFIED"}
    item = item_by_id(inspect.items, "maintenance-1")
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(item),
            "verify",
            VerificationReceipt(verified_by="maintainer", fields={"resolved_by": "dev"}),
        )
    assert excinfo.value.code == "BRANCH_UNVERIFIED"
    engine.Settle(
        prepared.exit_id,
        item_rev(item),
        "verify",
        VerificationReceipt(
            verified_by="maintainer",
            fields={
                "from_ref": "R5-maintenance",
                "to_ref": "main",
                "merge_commit": "merge123",
                "conflicts": ("src/x.py",),
                "resolved_by": "dev",
                "reviewed_by": "reviewer-1",
            },
            evidence_refs=("ev-branch",),
        ),
    )
    final = engine.Inspect(prepared.exit_id)
    assert final.closable is True
    closed = engine.EndRoadmap(
        prepared.exit_id,
        final.manifest_digest,
        close_decision(final.manifest_digest),
    )
    assert closed.closed is True
    assert closed.main_receipt["recipient"] == "main-receiver"


def test_main_handoff_incomplete_blocks_with_steward_and_recovers() -> None:
    world = make_world(
        phase="P4",
        main_handoff=MainHandoff(
            recipient=None,
            commit=None,
            confirmed=False,
            steward="custodian-1",
        ),
    )
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine, prepared)
    assert {b.code for b in inspect.blockers} == {"MAIN_HANDOFF_INCOMPLETE"}
    main_item = item_by_id(inspect.items, "main-handoff")
    assert main_item.owner == "custodian-1"
    steward_entries = [o for o in inspect.remaining_owners if o.get("kind") == "main_handoff"]
    assert steward_entries and steward_entries[0]["owner"] == "custodian-1"
    with pytest.raises(ExitError) as excinfo:
        engine.EndRoadmap(
            prepared.exit_id,
            inspect.manifest_digest,
            close_decision(inspect.manifest_digest),
        )
    assert excinfo.value.code == "EXIT_BLOCKED"
    assert any(
        o.get("owner") == "custodian-1"
        for o in excinfo.value.details["remaining_owners"]
    )
    for receipt, code in [
        (MainHandoffReceipt(recipient="", commit="c1", confirmed=True), "MAIN_HANDOFF_INCOMPLETE"),
        (MainHandoffReceipt(recipient="r1", commit="", confirmed=True), "MAIN_HANDOFF_INCOMPLETE"),
        (MainHandoffReceipt(recipient="r1", commit="c1", confirmed=False), "MAIN_HANDOFF_INCOMPLETE"),
    ]:
        with pytest.raises(ExitError) as excinfo:
            engine.Settle(
                prepared.exit_id,
                item_rev(main_item),
                "verify",
                receipt,
            )
        assert excinfo.value.code == code
    engine.Settle(
        prepared.exit_id,
        item_rev(main_item),
        "verify",
        MainHandoffReceipt(
            recipient="main-receiver-2",
            commit="deadbeef",
            confirmed=True,
            steward="custodian-1",
            confirmed_at=FIXED_NOW,
        ),
    )
    final = engine.Inspect(prepared.exit_id)
    assert final.closable is True
    closed = engine.EndRoadmap(
        prepared.exit_id,
        final.manifest_digest,
        close_decision(final.manifest_digest),
    )
    assert closed.main_receipt["recipient"] == "main-receiver-2"
    assert closed.main_receipt["commit"] == "deadbeef"
    assert closed.main_receipt["confirmed"] is True


def test_user_rejection_cancels_closing_and_preserves_dispositions() -> None:
    world = make_world(
        phase="P4",
        releases=(make_published_release("1.5.0"),),
        responsibilities=(
            ResponsibilityItem(
                item_id="task-keep",
                title="待保留任务",
                owner="worker-1",
                deadline="2027-01-31",
            ),
        ),
    )
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine, prepared)
    item = item_by_id(inspect.items, "task-keep")
    engine.Settle(
        prepared.exit_id,
        item_rev(item),
        "keep",
        keep_receipt("queue-owner", "2027-02-01"),
    )
    after = engine.Inspect(prepared.exit_id)
    result = engine.EndRoadmap(
        prepared.exit_id,
        after.manifest_digest,
        close_decision(after.manifest_digest, decision="reject", quote="暂不关闭"),
        now=FIXED_NOW,
    )
    assert result.closed is False
    assert result.status == "cancelled"
    assert result.new_lease_required is True
    assert result.reason == "user_rejected"
    assert result.closed_at is None
    assert engine.IsFrozen("R5") is False
    assert engine.CheckAdmission("R5", "release").allowed is True
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(item),
            "keep",
            keep_receipt(),
        )
    assert excinfo.value.code == "EXIT_CANCELLED"
    # completed independent disposition is not rolled back in a new closing
    new_prepared = engine.PrepareExit("R5", 7, "P4")
    kept = item_by_id(new_prepared.items, "task-keep")
    assert kept.resolved is True
    assert kept.disposition is not None
    assert kept.disposition["classification"] == "kept"
    assert new_prepared.blockers == ()


def test_rejection_with_invalid_confirmation_does_not_cancel() -> None:
    engine = make_engine(make_world(phase="P4"))
    prepared = engine.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine, prepared)
    with pytest.raises(ExitError) as excinfo:
        engine.EndRoadmap(
            prepared.exit_id,
            inspect.manifest_digest,
            UserDecision(
                user_identity="alice",
                decision="reject",
                quote_or_selection="",
                at=FIXED_NOW,
            ),
        )
    assert excinfo.value.code == "USER_CONFIRMATION_INVALID"
    assert engine.IsFrozen("R5") is True


def test_old_decision_and_stale_manifest_and_drift_recovery() -> None:
    base_world = make_world(phase="P4")
    source = StaticFactsSource(base_world)
    engine = RoadmapExit(
        "demo-project",
        facts_source=source,
        ledger=":memory:",
        authorized_user="alice",
    )
    prepared = engine.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine, prepared)
    old_digest = inspect.manifest_digest

    # new responsibility appears after freeze; manifest recomputes with drift
    new_item = ResponsibilityItem(
        item_id="late-task",
        title="冻结后出现的未完成任务",
        owner="worker-1",
        deadline="2027-01-31",
    )
    source.set_world(make_world(phase="P4", responsibilities=(new_item,)))
    fresh = engine.Inspect(prepared.exit_id)
    assert fresh.manifest_digest != old_digest
    assert engine.IsFrozen("R5") is True
    assert engine.CheckAdmission("R5", "dispatch").allowed is False

    with pytest.raises(ExitError) as excinfo:
        engine.EndRoadmap(
            prepared.exit_id,
            fresh.manifest_digest,
            close_decision(old_digest),
        )
    assert excinfo.value.code == "OLD_DECISION"
    with pytest.raises(ExitError) as excinfo:
        engine.EndRoadmap(
            prepared.exit_id,
            old_digest,
            close_decision(fresh.manifest_digest),
        )
    assert excinfo.value.code == "STALE_MANIFEST"
    with pytest.raises(ExitError) as excinfo:
        engine.EndRoadmap(
            prepared.exit_id,
            fresh.manifest_digest,
            close_decision(fresh.manifest_digest),
        )
    assert excinfo.value.code == "EXIT_BLOCKED"
    assert any(
        b["code"] == "UNRESOLVED_RESPONSIBILITY"
        for b in excinfo.value.details["blocking_reasons"]
    )

    late = item_by_id(fresh.items, "late-task")
    engine.Settle(prepared.exit_id, item_rev(late), "keep", keep_receipt())
    latest = engine.Inspect(prepared.exit_id)
    assert latest.manifest_digest != fresh.manifest_digest
    closed = engine.EndRoadmap(
        prepared.exit_id,
        latest.manifest_digest,
        close_decision(latest.manifest_digest),
    )
    assert closed.closed is True
    assert any(g["item_id"] == "late-task" for g in closed.delivery_gaps)


def test_final_decision_validation() -> None:
    world = make_world(phase="P4")
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine, prepared)
    digest = inspect.manifest_digest
    cases = [
        (
            UserDecision(
                user_identity="alice",
                decision="close",
                quote_or_selection="同意",
                credential_valid=False,
                manifest_digest=digest,
            ),
            "USER_CONFIRMATION_INVALID",
        ),
        (
            UserDecision(
                user_identity="bob",
                decision="close",
                quote_or_selection="同意",
                manifest_digest=digest,
            ),
            "USER_CONFIRMATION_INVALID",
        ),
        (
            UserDecision(
                user_identity="alice",
                decision="close",
                quote_or_selection="同意",
                manifest_digest=None,
            ),
            "USER_CONFIRMATION_INVALID",
        ),
        (
            UserDecision(
                user_identity="alice",
                decision="maybe",
                quote_or_selection="也许",
                manifest_digest=digest,
            ),
            "USER_CONFIRMATION_INVALID",
        ),
    ]
    for decision, code in cases:
        with pytest.raises(ExitError) as excinfo:
            engine.EndRoadmap(prepared.exit_id, digest, decision)
        assert excinfo.value.code == code
    assert engine.Inspect(prepared.exit_id).status == "closing"


def test_disconnect_before_commit_leaves_closing_then_retry_closes() -> None:
    toggle = {"fail": True}

    def hook(stage: str) -> None:
        if stage == "before_commit" and toggle["fail"]:
            toggle["fail"] = False
            raise SimulatedDisconnect("connection lost before commit")

    engine = make_engine(make_world(phase="P4"), fault_hook=hook)
    prepared = engine.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine, prepared)
    with pytest.raises(SimulatedDisconnect):
        engine.EndRoadmap(
            prepared.exit_id,
            inspect.manifest_digest,
            close_decision(inspect.manifest_digest),
        )
    still = engine.Inspect(prepared.exit_id)
    assert still.status == "closing"
    assert all(ev["kind"] != EXIT_EVENT_KIND for ev in engine.Audit(prepared.exit_id))
    result = engine.EndRoadmap(
        prepared.exit_id,
        inspect.manifest_digest,
        close_decision(inspect.manifest_digest),
    )
    assert result.closed is True
    assert result.replayed is False


def test_disconnect_after_commit_retry_reads_unique_receipt() -> None:
    snapshot = InMemorySnapshotPort()
    toggle = {"fail": True}

    def hook(stage: str) -> None:
        if stage == "after_commit" and toggle["fail"]:
            toggle["fail"] = False
            raise SimulatedDisconnect("response lost after commit")

    engine = make_engine(
        make_world(phase="P4"), snapshot_port=snapshot, fault_hook=hook
    )
    prepared = engine.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine, prepared)
    with pytest.raises(SimulatedDisconnect):
        engine.EndRoadmap(
            prepared.exit_id,
            inspect.manifest_digest,
            close_decision(inspect.manifest_digest),
        )
    audit_after_first = engine.Audit(prepared.exit_id)
    assert sum(1 for ev in audit_after_first if ev["kind"] == EXIT_EVENT_KIND) == 1
    assert len(snapshot.summaries) == 1
    inspect_after = engine.Inspect(prepared.exit_id)
    assert inspect_after.status == "closed"
    assert inspect_after.replayed is True

    replay = engine.EndRoadmap(
        prepared.exit_id,
        "different-digest",
        close_decision("different-digest"),
    )
    assert replay.closed is True
    assert replay.replayed is True
    assert replay.exit_id == prepared.exit_id
    assert replay.closed_at == inspect_after.result["closed_at"]
    audit_after_retry = engine.Audit(prepared.exit_id)
    assert len(audit_after_retry) == len(audit_after_first)
    assert sum(1 for ev in audit_after_retry if ev["kind"] == EXIT_EVENT_KIND) == 1
    assert len(snapshot.summaries) == 1


def test_concurrent_close_appends_one_exit_event(tmp_path) -> None:
    ledger_path = tmp_path / "exit.db"
    snapshot = InMemorySnapshotPort()
    world = make_world(phase="P4")
    engine_a = RoadmapExit(
        world.project,
        facts_source=StaticFactsSource(world),
        ledger=ExitLedger(ledger_path),
        snapshot_port=snapshot,
        authorized_user="alice",
    )
    engine_b = RoadmapExit(
        world.project,
        facts_source=StaticFactsSource(world),
        ledger=ExitLedger(ledger_path),
        snapshot_port=snapshot,
        authorized_user="alice",
    )
    prepared = engine_a.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine_a, prepared)
    digest = inspect.manifest_digest
    barrier = threading.Barrier(2)

    def call(engine):
        barrier.wait(timeout=5)
        return engine.EndRoadmap(
            prepared.exit_id, digest, close_decision(digest)
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(call, eng) for eng in (engine_a, engine_b)]
        results = [f.result(timeout=15) for f in futures]
    assert all(r.closed for r in results)
    assert sum(1 for r in results if not r.replayed) == 1
    assert sum(1 for r in results if r.replayed) == 1
    audit = engine_a.Audit(prepared.exit_id)
    assert sum(1 for ev in audit if ev["kind"] == EXIT_EVENT_KIND) == 1
    assert len(snapshot.summaries) == 1


def test_evidence_preservation_index_and_missing_evidence_blocks() -> None:
    good = EvidenceRecord(
        evidence_id="ev-good",
        title="验收证据",
        required=True,
        preserved=True,
        verified=True,
        digest="sha256:aaa",
        media="application/json",
        alias="验收卡",
    )
    missing = EvidenceRecord(
        evidence_id="ev-missing",
        title="缺失证据",
        required=True,
        preserved=False,
        verified=False,
        digest=None,
        media="text/plain",
        alias="缺失卡",
    )
    world = make_world(phase="P4", evidence=(good, missing))
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine, prepared)
    assert {b.code for b in inspect.blockers} == {"EVIDENCE_MISSING"}
    item = item_by_id(inspect.items, "ev-missing")
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(item),
            "verify",
            VerificationReceipt(verified_by="reviewer", fields={"preserved": True, "verified": True}),
        )
    assert excinfo.value.code == "EVIDENCE_MISSING"
    engine.Settle(
        prepared.exit_id,
        item_rev(item),
        "verify",
        VerificationReceipt(
            verified_by="reviewer",
            fields={
                "preserved": True,
                "verified": True,
                "digest": "sha256:bbb",
                "alias": "已补验卡",
            },
            evidence_refs=("ev-missing-restored",),
        ),
    )
    final = engine.Inspect(prepared.exit_id)
    assert final.closable is True
    closed = engine.EndRoadmap(
        prepared.exit_id,
        final.manifest_digest,
        close_decision(final.manifest_digest),
    )
    index = {e["evidence_id"]: e for e in closed.evidence_index}
    assert set(index) == {"ev-good", "ev-missing"}
    assert index["ev-missing"]["digest"] == "sha256:bbb"
    assert index["ev-missing"]["logical_ref"] == "artifact://demo-project/ev-missing"
    assert index["ev-good"]["alias"] == "验收卡"


def test_snapshot_summary_contains_exit_summary_impact_and_decision() -> None:
    snapshot = InMemorySnapshotPort()
    world = make_world(
        phase="P4",
        releases=(make_published_release("1.5.0"),),
        responsibilities=(
            ResponsibilityItem(
                item_id="inc-1",
                kind="increment",
                title="未发布增量",
                owner="worker-1",
                impact="增量未发布",
                deadline="2027-01-31",
            ),
        ),
    )
    engine = make_engine(world, snapshot_port=snapshot)
    prepared = engine.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine, prepared)
    item = item_by_id(inspect.items, "inc-1")
    engine.Settle(prepared.exit_id, item_rev(item), "keep", keep_receipt())
    final = engine.Inspect(prepared.exit_id)
    closed = engine.EndRoadmap(
        prepared.exit_id,
        final.manifest_digest,
        close_decision(final.manifest_digest),
    )
    assert closed.closed is True
    summary = snapshot.summaries[prepared.exit_id]["summary"]
    assert summary["exitId"] == prepared.exit_id
    assert summary["actualPhase"] == "P4"
    assert summary["exitKind"] == "early"
    assert summary["skipped"] == ["P5", "P6"]
    assert summary["userDecision"]["decision"] == "close"
    assert summary["deliveryGaps"]
    assert summary["remainingOwners"]
    assert summary["mainReceipt"]["recipient"] == "main-receiver"
    assert "items" not in summary

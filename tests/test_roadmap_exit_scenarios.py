"""X / R6 scenario coverage and blocking/recovery injections."""

from __future__ import annotations

import json

import pytest
from test_roadmap_exit_support import (
    close_decision,
    enter_closing,
    item_by_id,
    item_rev,
    make_engine,
    make_published_release,
    make_world,
    pilot,
    revoke_receipt,
    terminate_receipt,
    transfer_receipt,
)

from meta_flow.roadmap_exit import (
    EXIT_EVENT_KIND,
    ExecutionRight,
    ExitError,
    InFlightEffect,
    ReleaseRecord,
    ResponsibilityItem,
    VerificationReceipt,
)


def test_first_release_gap_revokes_authorization_and_never_fabricates_published() -> None:
    world = make_world(
        phase="P3",
        releases=(
            ReleaseRecord(
                release_id="rel-first",
                version="1.5.0",
                status="unknown",
                first_release=True,
                verified=False,
                remediation_owner="release-owner",
            ),
        ),
        execution_rights=(
            ExecutionRight(
                right_id="candidate-auth-1",
                title="候选授权",
                owner="worker-1",
                kind="candidate_authorization",
                active=True,
                task_ref="task-1",
            ),
        ),
    )
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P3")
    codes = {b.code for b in prepared.blockers}
    assert {"ACTIVE_EXECUTION_RIGHT", "RELEASE_UNKNOWN"} <= codes
    inspect = enter_closing(engine, prepared)
    auth = item_by_id(inspect.items, "candidate-auth-1")
    engine.Settle(prepared.exit_id, item_rev(auth), "revoke", revoke_receipt())
    after_revoke = engine.Inspect(prepared.exit_id)
    assert {b.code for b in after_revoke.blockers} == {"RELEASE_UNKNOWN"}
    rel = item_by_id(after_revoke.items, "rel-first")
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(rel),
            "verify",
            VerificationReceipt(
                verified_by="release-owner",
                status="published",
                fields={"version": "1.5.0", "manifest_digest": "dg-first"},
            ),
        )
    assert excinfo.value.code == "NO_FIRST_RELEASE_PROOF"
    engine.Settle(
        prepared.exit_id,
        item_rev(rel),
        "verify",
        VerificationReceipt(
            verified_by="release-owner",
            status="published",
            fields={
                "version": "1.5.0",
                "manifest_digest": "dg-first",
                "receipts": ("rcpt-first",),
                "steps": [
                    {
                        "step_id": "push",
                        "action": "push",
                        "status": "done",
                        "receipt": "rcpt-push",
                        "verified": True,
                    }
                ],
            },
            evidence_refs=("ev-first-release",),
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
    assert closed.actual_phase == "P3"
    assert closed.skipped == ("P4", "P5", "P6")
    assert closed.exit_kind == "early"
    assert closed.release_state == "published"
    assert [r["manifest_digest"] for r in closed.releases] == ["dg-first"]
    assert "rcpt-push" in json.dumps(closed.releases)
    events = engine.Audit(prepared.exit_id)
    assert all("P4" not in str(ev["kind"]) and "P5" not in str(ev["kind"]) for ev in events)


def test_pilot_blocks_until_released_or_continuation_receipt() -> None:
    world = make_world(phase="P4", pilots=(pilot(),))
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine, prepared)
    assert {b.code for b in inspect.blockers} == {"PILOT_UNRESOLVED"}
    item = item_by_id(inspect.items, "pilot-1")
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(item),
            "verify",
            VerificationReceipt(verified_by="pilot-owner", status="continued"),
        )
    assert excinfo.value.code == "PILOT_UNRESOLVED"
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(item),
            "verify",
            VerificationReceipt(
                verified_by="pilot-owner",
                status="continued",
                fields={"continuation_receiver": "pilot-successor", "continuation_confirmed": False},
            ),
        )
    assert excinfo.value.code == "PILOT_UNRESOLVED"
    engine.Settle(
        prepared.exit_id,
        item_rev(item),
        "verify",
        VerificationReceipt(
            verified_by="pilot-owner",
            status="continued",
            fields={
                "continuation_receiver": "pilot-successor",
                "continuation_confirmed": True,
            },
            evidence_refs=("ev-pilot-continuation",),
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
    gap = next(g for g in closed.delivery_gaps if g.get("item_id") == "pilot-1")
    assert gap["disposition"] == "continued"
    assert gap["owner"] == "pilot-successor"
    owner = next(o for o in closed.remaining_owners if o.get("item_id") == "pilot-1")
    assert owner["status"] == "continued"
    assert owner["owner"] == "pilot-successor"


def test_pilot_released_and_pilot_with_active_right() -> None:
    # released pilot resolves with evidence
    world = make_world(phase="P4", pilots=(pilot(status="active"),))
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine, prepared)
    item = item_by_id(inspect.items, "pilot-1")
    engine.Settle(
        prepared.exit_id,
        item_rev(item),
        "verify",
        VerificationReceipt(
            verified_by="pilot-owner",
            status="released",
            fields={"release_evidence": ("ev-pilot-released",)},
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
    assert not any(g.get("item_id") == "pilot-1" for g in closed.delivery_gaps)

    # pilot with active execution right must be revoked first
    world2 = make_world(
        phase="P4",
        pilots=(pilot(active_right=True),),
    )
    engine2 = make_engine(world2)
    prepared2 = engine2.PrepareExit("R5", 7, "P4")
    inspect2 = enter_closing(engine2, prepared2)
    pilot_item = item_by_id(inspect2.items, "pilot-1")
    right_item = item_by_id(inspect2.items, "right:pilot-1")
    assert "ACTIVE_EXECUTION_RIGHT" in {r.code for r in pilot_item.blocking_reasons}
    with pytest.raises(ExitError) as excinfo:
        engine2.Settle(
            prepared2.exit_id,
            item_rev(pilot_item),
            "terminate",
            terminate_receipt(item_id="pilot-1", item_revision=pilot_item.revision),
        )
    assert excinfo.value.code == "ACTIVE_EXECUTION_RIGHT"
    engine2.Settle(prepared2.exit_id, item_rev(right_item), "revoke", revoke_receipt())
    after = engine2.Inspect(prepared2.exit_id)
    pilot_after = item_by_id(after.items, "pilot-1")
    engine2.Settle(
        prepared2.exit_id,
        item_rev(pilot_after),
        "terminate",
        terminate_receipt(item_id="pilot-1", item_revision=pilot_after.revision),
    )
    final2 = engine2.Inspect(prepared2.exit_id)
    assert final2.closable is True
    closed2 = engine2.EndRoadmap(
        prepared2.exit_id,
        final2.manifest_digest,
        close_decision(final2.manifest_digest),
    )
    gap = next(g for g in closed2.delivery_gaps if g.get("item_id") == "pilot-1")
    assert gap["disposition"] == "terminated_with_confirmation"
    assert gap["confirmed_by"] == "alice"


def test_still_executing_with_active_lease_blocks_until_revoked() -> None:
    world = make_world(
        phase="P3",
        execution_rights=(
            ExecutionRight(
                right_id="lease-active",
                title="进行中租约",
                owner="worker-1",
                kind="lease",
                task_ref="task-1",
                active=True,
                in_flight=("eff-a",),
            ),
        ),
    )
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P3")
    assert {b.code for b in prepared.blockers} == {"ACTIVE_EXECUTION_RIGHT"}
    inspect = enter_closing(engine, prepared)
    right = item_by_id(inspect.items, "lease-active")
    with pytest.raises(ExitError) as excinfo:
        engine.EndRoadmap(
            prepared.exit_id,
            inspect.manifest_digest,
            close_decision(inspect.manifest_digest),
        )
    assert excinfo.value.code == "EXIT_BLOCKED"
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(right),
            "revoke",
            revoke_receipt(right_inactive=False),
        )
    assert excinfo.value.code == "ACTIVE_EXECUTION_RIGHT"
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(right),
            "revoke",
            revoke_receipt(resolved_in_flight=()),
        )
    assert excinfo.value.code == "UNKNOWN_EXTERNAL_EFFECT"
    engine.Settle(
        prepared.exit_id,
        item_rev(right),
        "revoke",
        revoke_receipt(resolved_in_flight=("eff-a",)),
    )
    final = engine.Inspect(prepared.exit_id)
    assert final.closable is True
    closed = engine.EndRoadmap(
        prepared.exit_id,
        final.manifest_digest,
        close_decision(final.manifest_digest),
    )
    assert closed.closed is True
    assert closed.release_state == "unpublished"
    assert closed.exit_kind == "prelaunch"
    assert closed.skipped == ("P4", "P5", "P6")


def test_unknown_in_flight_action_blocks_exit_until_verified() -> None:
    world = make_world(
        phase="P4",
        releases=(make_published_release("1.5.0"),),
        in_flight_effects=(
            InFlightEffect(
                effect_id="eff-unknown",
                title="未明发布动作",
                owner="release-owner",
                status="unknown",
            ),
        ),
    )
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine, prepared)
    assert {b.code for b in inspect.blockers} == {"UNKNOWN_EXTERNAL_EFFECT"}
    effect = item_by_id(inspect.items, "eff-unknown")
    engine.Settle(
        prepared.exit_id,
        item_rev(effect),
        "verify",
        VerificationReceipt(verified_by="release-owner", status="drained", evidence_refs=("ev-drain",)),
    )
    final = engine.Inspect(prepared.exit_id)
    assert final.closable is True
    closed = engine.EndRoadmap(
        prepared.exit_id,
        final.manifest_digest,
        close_decision(final.manifest_digest),
    )
    assert closed.closed is True


def test_exit_kind_compatibility_and_rollback_preserve_events_and_revocations() -> None:
    world = make_world(
        phase="P4",
        releases=(make_published_release("1.5.0"),),
        execution_rights=(
            ExecutionRight(
                right_id="lease-1",
                title="租约",
                owner="worker-1",
                active=True,
            ),
        ),
    )
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine, prepared)
    right = item_by_id(inspect.items, "lease-1")
    engine.Settle(prepared.exit_id, item_rev(right), "revoke", revoke_receipt())
    final = engine.Inspect(prepared.exit_id)
    closed = engine.EndRoadmap(
        prepared.exit_id,
        final.manifest_digest,
        close_decision(final.manifest_digest),
    )
    assert closed.exit_kind == "early"
    compatible = engine.CheckCompatibility(
        "early", ("normal", "early", "prelaunch")
    )
    assert compatible.compatible is True
    assert compatible.mode == "read_write"
    unsupported = engine.CheckCompatibility("future_kind", ("normal", "early"))
    assert unsupported.compatible is False
    assert unsupported.mode == "read_only"
    assert "只读" in unsupported.reason
    assert "空阶段" in unsupported.reason

    preview = engine.RollbackPreview(prepared.exit_id)
    assert preview["mode"] == "read_only"
    assert preview["exit_event_preserved"] is True
    assert preview["replay_empty_stages"] is False
    assert preview["skipped"] == ["P5", "P6"]
    assert "lease-1" in preview["preserved_revocations"]
    assert preview["compatible_with_current"] is True


def test_transfer_invalidation_reopens_responsibility_before_close() -> None:
    from dataclasses import replace

    from meta_flow.roadmap_exit import RoadmapExit, StaticFactsSource

    world = make_world(
        phase="P4",
        releases=(make_published_release("1.5.0"),),
        responsibilities=(
            ResponsibilityItem(
                item_id="task-handoff",
                title="待转交任务",
                owner="worker-1",
                impact="责任待接收",
                deadline="2027-02-01",
                revision=1,
            ),
        ),
    )
    source = StaticFactsSource(world)
    engine = RoadmapExit(
        "demo-project",
        facts_source=source,
        ledger=":memory:",
        authorized_user="alice",
    )
    prepared = engine.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine, prepared)
    item = item_by_id(inspect.items, "task-handoff")
    engine.Settle(
        prepared.exit_id,
        item_rev(item),
        "transfer",
        transfer_receipt(successor_id="successor-1", recipient="receiver-1"),
    )
    ready = engine.Inspect(prepared.exit_id)
    assert ready.closable is True

    # recipient loses the responsibility; world revision moves -> recheck blocks close
    new_item = replace(
        world.responsibilities[0],
        revision=2,
        owner="worker-1",
        impact="接收失效，责任退回",
    )
    source.set_world(replace(world, responsibilities=(new_item,)))
    drifted = engine.Inspect(prepared.exit_id)
    assert drifted.closable is False
    task = item_by_id(drifted.items, "task-handoff")
    assert task.resolved is False
    with pytest.raises(ExitError) as excinfo:
        engine.EndRoadmap(
            prepared.exit_id,
            drifted.manifest_digest,
            close_decision(drifted.manifest_digest),
        )
    assert excinfo.value.code == "EXIT_BLOCKED"
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(task),
            "transfer",
            transfer_receipt(
                successor_id="successor-2",
                recipient="receiver-invalid",
                recipient_valid=False,
            ),
        )
    assert excinfo.value.code == "RECIPIENT_INVALID"
    latest = engine.Inspect(prepared.exit_id)
    task2 = item_by_id(latest.items, "task-handoff")
    engine.Settle(
        prepared.exit_id,
        item_rev(task2),
        "transfer",
        transfer_receipt(successor_id="successor-3", recipient="receiver-ok"),
    )
    final = engine.Inspect(prepared.exit_id)
    assert final.closable is True
    closed = engine.EndRoadmap(
        prepared.exit_id,
        final.manifest_digest,
        close_decision(final.manifest_digest),
    )
    assert closed.closed is True
    owner = next(
        o for o in closed.remaining_owners if o.get("item_id") == "task-handoff"
    )
    assert owner["owner"] == "receiver-ok"
    assert owner["successor"] == "successor-3"


def test_rejection_while_blocked_cancels_without_closing() -> None:
    world = make_world(
        phase="P4",
        pilots=(pilot(),),
        releases=(make_published_release("1.5.0"),),
    )
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine, prepared)
    assert inspect.closable is False
    rejected = engine.EndRoadmap(
        prepared.exit_id,
        inspect.manifest_digest,
        close_decision(inspect.manifest_digest, decision="reject", quote="保持开放，暂不结束"),
    )
    assert rejected.closed is False
    assert rejected.status == "cancelled"
    assert rejected.new_lease_required is True
    assert engine.IsFrozen("R5") is False
    assert all(ev["kind"] != EXIT_EVENT_KIND for ev in engine.Audit(prepared.exit_id))

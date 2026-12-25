"""S1 second rework. Independent decisions and verifiable exit facts."""

from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta

import pytest
from test_roadmap_exit_rework import close, start
from test_roadmap_exit_support import (
    close_decision,
    enter_closing,
    item_by_id,
    item_rev,
    keep_receipt,
    make_engine,
    make_published_release,
    make_world,
    release_step,
    revoke_receipt,
    terminate_receipt,
)

from meta_flow.roadmap_exit import (
    EXIT_EVENT_KIND,
    ExecutionRight,
    ExitError,
    ImportedItem,
    ImportedProjectState,
    InFlightEffect,
    InMemorySnapshotPort,
    LocalDispositionPort,
    ResponsibilityItem,
    RoadmapExit,
    TaskFlowFactsSource,
    VerificationReceipt,
    imported_to_world,
    rebuild_exit_check,
)
from meta_flow.task_flow import Lease, TaskFlow, TaskState


def events(engine, state):
    return [ev for ev in engine.Audit(state.exit_id) if ev["kind"] == EXIT_EVENT_KIND]


def settle(engine, state, key, action, receipt):
    return engine.Settle(state.exit_id, item_rev(item_by_id(state.items, key)), action, receipt)


def test_r1_unchanged_digest_still_needs_independent_final_choice():
    engine = make_engine(make_world())
    prepared = engine.PrepareExit("R5", 7, "P6")
    entry = replace(close_decision(prepared.manifest_digest, decision="approve", quote="仅同意进入收尾"),
                    basis="进入收尾", credential_ref="entry-only")
    state = engine.EnterClosing(prepared.exit_id, entry)
    assert state.manifest_digest == prepared.manifest_digest
    for duplicate in (entry, replace(entry, decision="close")):
        with pytest.raises(ExitError, match="USER_CONFIRMATION_INVALID"):
            engine.EndRoadmap(state.exit_id, state.manifest_digest, duplicate)
        assert engine.Inspect(state.exit_id).status == "closing" and not events(engine, state)
    assert close(engine, state).closed
    assert engine.EndRoadmap(state.exit_id, state.manifest_digest, entry).replayed
    assert len(events(engine, state)) == 1


def projected(accepted):
    world = make_world(phase="P4")
    flow = TaskFlow()
    now = datetime.now(UTC)
    lease = None if accepted else Lease(
        lease_id="active", project=world.project, task_id="work", stage="S1", round=0,
        owner="worker", owner_role="worker", fence=1, issued_at=now, expires_at=now + timedelta(hours=1),
    )
    flow.register(TaskState(
        project=world.project, task_id="work", title="续办", owner="worker", open=True,
        result="accepted" if accepted else "in_progress", current_lease=lease,
        obligations=("补充复验证据",), next_action="复验", rev=2,
    ))
    source = TaskFlowFactsSource(flow, world.project, "R5", rev=7, phase="P4", extra=world)
    engine = RoadmapExit(world.project, facts_source=source, ledger=":memory:", authorized_user="alice")
    return engine, enter_closing(engine, engine.PrepareExit("R5", 7, "P4"))


def test_r2_open_accepted_retains_result_and_obligation():
    engine, state = projected(True)
    task = item_by_id(state.items, "work")
    assert task.original_result == "accepted" and task.details["open"] is True
    assert task.blocking and task.owner == "worker" and task.next_action == "复验"
    assert task.impact == "补充复验证据" and state.remaining_owners
    with pytest.raises(ExitError, match="EXIT_BLOCKED"):
        close(engine, state)
    assert not events(engine, state)
    settle(engine, state, "work", "keep", keep_receipt("manager", "2027-02-01"))
    result = close(engine, engine.Inspect(state.exit_id))
    assert result.closed and result.remaining_owners
    assert result.delivery_gaps[0]["impact"] == task.impact


def test_r2_imported_accepted_open_keeps_the_same_blocker():
    world = make_world()
    item = ImportedItem(
        "work", "responsibility", "续办", "worker", status="accepted",
        next_action="复验", impact="补充复验证据", details={"open": True},
    )
    imported = ImportedProjectState(
        world.project, world.roadmap, world.rev, world.phase, main_handoff=world.main_handoff,
        responsibilities=(item,),
    )
    assert not rebuild_exit_check(imported).closable
    engine, state = start(imported_to_world(imported), authorized_user="alice")
    assert not state.closable and item_by_id(state.items, "work").original_result == "accepted"
    settle(engine, state, "work", "keep", keep_receipt("manager", "2027-02-01"))
    assert close(engine, engine.Inspect(state.exit_id)).closed


@pytest.mark.parametrize("reference", [None, "work", "lease:active"])
def test_r3_check_related_lease_and_effect_before_confirmation(reference):
    if reference is None:
        engine, state = projected(False)
    else:
        engine, state = start(make_world(
            responsibilities=(ResponsibilityItem("work", "工作"), ResponsibilityItem("other", "其他")),
            execution_rights=(ExecutionRight("lease:active", "租约", task_ref="work"),),
            in_flight_effects=(InFlightEffect("effect", "在途", reference=reference),),
        ))
        settle(engine, state, "other", "keep", keep_receipt("manager", "2027-02-01"))
    port = engine.disposition_port

    def terminate(current):
        task = item_by_id(current.items, "work")
        proof = terminate_receipt(item_id="work", item_revision=task.revision)
        return settle(engine, current, "work", "terminate", proof)

    calls = len(port.calls)
    with pytest.raises(ExitError, match="ACTIVE_EXECUTION_RIGHT"):
        terminate(state)
    assert len(port.calls) == calls
    assert item_by_id(engine.Inspect(state.exit_id).items, "work").disposition is None
    settle(engine, state, "lease:active", "revoke", revoke_receipt())
    if reference is not None:
        with pytest.raises(ExitError, match="UNKNOWN_EXTERNAL_EFFECT"):
            terminate(engine.Inspect(state.exit_id))
        assert len(port.calls) == calls + 1
        settle(engine, state, "effect", "verify", VerificationReceipt(verified_by="manager", status="drained"))
    assert terminate(engine.Inspect(state.exit_id)).settled
    assert close(engine, engine.Inspect(state.exit_id)).closed


def rebuild(world):
    return rebuild_exit_check(ImportedProjectState(
        world.project, world.roadmap, world.rev, world.phase, main_handoff=world.main_handoff,
        releases=world.releases, release_manifest_missing=world.release_manifest_missing,
    ))


@pytest.mark.parametrize("missing", [True, False])
@pytest.mark.parametrize("mode", ["published", "partial"])
def test_r4_blank_proof_never_counts(missing, mode):
    record = make_published_release(status=mode, steps=(), receipts=("   ",), remediation_owner="ops")
    world = make_world(releases=() if missing else (record,), release_manifest_missing=missing)
    engine, state = start(world)
    assert not state.closable and not rebuild(world).closable
    key = "release-manifest" if missing else record.release_id
    fields = {"manifest_digest": "dg", "version": "1.5.0", "remediation_owner": "ops", "receipts": [" "]}
    receipt = VerificationReceipt(verified_by="manager", status=mode, fields=fields)
    with pytest.raises(ExitError):
        settle(engine, state, key, "verify", receipt)
    assert not engine.disposition_port.calls
    settle(engine, state, key, "verify", replace(receipt, fields={**fields, "receipts": ["proof"]}))
    assert close(engine, engine.Inspect(state.exit_id)).release_state == mode


@pytest.mark.parametrize("source", ["unpublished", "partial", "missing"])
def test_r4_keep_success_and_reconcile_unknown_as_verified_failure(source):
    done = release_step("branch", "push", receipt="branch-ok")
    unknown = release_step("tag", "tag", "unknown", verified=False, receipt=None)
    failed = release_step("tag", "tag", "failed", receipt="tag-failed")
    record = make_published_release(status=source, steps=(done, unknown), receipts=("branch-ok",),
                                    verified=False, remediation_owner="ops")
    missing = source == "missing"
    world = make_world(phase="P4", releases=() if missing else (record,), release_manifest_missing=missing)
    engine, state = start(world)
    key = "release-manifest" if missing else record.release_id
    assert not state.closable and not rebuild(world).closable

    def verify(mode, steps):
        return settle(engine, state, key, "verify", VerificationReceipt(
            verified_by="manager", status=mode, fields={
                "steps": steps, "remediation_owner": "ops", "version": record.version,
            },
        ))

    for steps in [(done, unknown), (done, failed), *([(), (failed,)] if not missing else [])]:
        with pytest.raises(ExitError, match="RELEASE_UNKNOWN"):
            verify("unpublished", steps)
    assert not engine.disposition_port.calls and not events(engine, state)
    assert verify("partial", (done, failed)).settled
    result = close(engine, engine.Inspect(state.exit_id))
    assert result.release_state == "partial" and result.releases[0]["remediation_owner"] == "ops"
    assert [s["receipt"] for s in result.releases[0]["steps"]] == ["branch-ok", "tag-failed"]
    resolved = replace(
        record,
        status="partial",
        verified=True,
        steps=(done, failed),
        details={
            "remediation_acceptance": {
                "owner": "ops",
                "verified_by": "manager",
                "verified_at": "2026-12-25T00:00:00+00:00",
                "evidence_refs": ("ev-release",),
            }
        },
    )
    report = rebuild(make_world(phase="P4", releases=(resolved,)))
    assert report.closable and report.releases[0]["steps"][1]["status"] == "failed"


@pytest.mark.parametrize("status", ["FAILED", "UNKNOWN", "COMMITTED"])
def test_r5_sequence_without_snapshot_does_not_close(monkeypatch, status):
    port = InMemorySnapshotPort()
    engine, state = start(make_world(), snapshot_port=port)

    def no_write(project, exit_id, summary, request_id, *, expected_watermark):
        return {"status": status, "seq": expected_watermark["seq"] + 1, "requestId": request_id}

    with monkeypatch.context() as patch:
        patch.setattr(port, "commit_exit_summary", no_write)
        with pytest.raises(ExitError, match="CONFLICT"):
            close(engine, state)
    assert not events(engine, state) and not port.summaries
    assert engine.Inspect(state.exit_id).status == "closing"
    assert close(engine, state).closed and close(engine, state).replayed
    assert len(events(engine, state)) == len(port.summaries) == 1


def test_r5_contradictory_receipt_reconciles_existing_snapshot(monkeypatch):
    port = InMemorySnapshotPort()
    commit = port.commit_exit_summary
    engine, state = start(make_world(), snapshot_port=port)

    def contradictory(*args, **kwargs):
        return {**commit(*args, **kwargs), "status": "FAILED"}

    monkeypatch.setattr(port, "commit_exit_summary", contradictory)
    with pytest.raises(ExitError, match="CONFLICT"):
        close(engine, state)
    assert not events(engine, state)
    assert close(engine, state).replayed
    assert len(events(engine, state)) == len(port.summaries) == 1


@pytest.mark.parametrize("invalid", ["false", None, 1, False])
def test_r6_invalid_boolean_inputs_have_no_effect_and_can_recover(invalid):
    port = LocalDispositionPort()
    engine, state = start(make_world(
        execution_rights=(ExecutionRight("right", "租约"),), use_default_main=False,
    ), disposition_port=port)
    for field in ("right_inactive", "in_flight_checked"):
        with pytest.raises(ExitError):
            settle(engine, state, "right", "revoke", {**asdict(revoke_receipt()), field: invalid})
    fields = {"recipient": "manager", "commit": "123abc", "confirmed": invalid}
    main = VerificationReceipt(verified_by="manager", fields=fields)
    with pytest.raises(ExitError, match="MAIN_HANDOFF_INCOMPLETE"):
        settle(engine, state, "main-handoff", "verify", main)
    assert not port.calls and not engine.Inspect(state.exit_id).closable
    settle(engine, state, "right", "revoke", revoke_receipt())
    settle(engine, state, "main-handoff", "verify", replace(main, fields={**fields, "confirmed": True}))
    state = engine.Inspect(state.exit_id)
    decision = asdict(close_decision(state.manifest_digest))
    with pytest.raises(ExitError, match="USER_CONFIRMATION_INVALID"):
        engine.EndRoadmap(state.exit_id, state.manifest_digest, {**decision, "credential_valid": invalid})
    assert not events(engine, state) and engine.Inspect(state.exit_id).status == "closing"
    assert close(engine, state).closed

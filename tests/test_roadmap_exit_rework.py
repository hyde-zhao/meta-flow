"""S1 round 1 regressions for independent review F1–F8."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from types import SimpleNamespace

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
    release_step,
    revoke_receipt,
    terminate_receipt,
    transfer_receipt,
)
from test_roadmap_exit_upstream import _commit_row

from meta_flow.roadmap_exit import (
    EXIT_EVENT_KIND,
    EvidenceRecord,
    ExecutionRight,
    ExitError,
    ImportedItem,
    ImportedProjectState,
    InMemorySnapshotPort,
    LocalDispositionPort,
    ResponsibilityItem,
    RoadmapExit,
    StateStoreSnapshotPort,
    TaskFlowFactsSource,
    VerificationReceipt,
    rebuild_exit_check,
)
from meta_flow.state_store import DeterministicAuthorizer, StateStore
from meta_flow.task_flow import CloseRecord, TaskFlow, TaskState


def start(world, **kwargs):
    engine = make_engine(world, **kwargs)
    prepared = engine.PrepareExit(world.roadmap, world.rev, world.phase)
    return engine, enter_closing(engine, prepared)


def close(engine, state, **kwargs):
    return engine.EndRoadmap(
        state.exit_id, state.manifest_digest, close_decision(state.manifest_digest), **kwargs
    )


@pytest.mark.parametrize(
    "key,revision,code",
    [
        ("", 2, "INVALID_RECEIPT"),
        ("other", 2, "INVALID_RECEIPT"),
        ("work", None, "INVALID_RECEIPT"),
        ("work", 1, "STALE_ITEM_REV"),
        ("work", 2.1, "INVALID_RECEIPT"),
        ("work", True, "INVALID_RECEIPT"),
    ],
)
def test_f1_exact_item_binding(key, revision, code):
    world = make_world(responsibilities=(ResponsibilityItem("work", "工作", "worker", revision=2),))
    engine, state = start(world)
    rev = item_rev(item_by_id(state.items, "work"))
    with pytest.raises(ExitError) as error:
        engine.Settle(
            state.exit_id, rev, "terminate", terminate_receipt(item_id=key, item_revision=revision)
        )
    assert error.value.code == code
    assert not engine.Inspect(state.exit_id).closable
    engine.Settle(
        state.exit_id, rev, "terminate", terminate_receipt(item_id="work", item_revision=2)
    )
    assert engine.Inspect(state.exit_id).closable


def test_f2_rebuild_open_responsibility_and_handoff():
    item = ImportedItem("work", "responsibility", "续办", "owner", next_action="转交")
    base = ImportedProjectState("demo-project", "R5", 7, "P4", main_handoff=make_main_handoff())
    blocked = rebuild_exit_check(replace(base, responsibilities=(item,)))
    (reason,) = blocked.blockers
    assert reason.code == "UNRESOLVED_RESPONSIBILITY"
    assert (reason.details["owner"], reason.details["next_action"]) == ("owner", "转交")
    assert not blocked.closable
    assert blocked.snapshot_summary["transitionDecision"]["status"] == "pending"
    for handoff in (
        None,
        make_main_handoff(recipient=" "),
        make_main_handoff(commit=""),
        make_main_handoff(confirmed=False),
    ):
        report = rebuild_exit_check(replace(base, main_handoff=handoff))
        assert [b.code for b in report.blockers] == ["MAIN_HANDOFF_INCOMPLETE"]
        assert not report.closable
        assert report.snapshot_summary["transitionDecision"]["status"] == "pending"
    ready = rebuild_exit_check(base)
    assert ready.closable and ready.snapshot_summary["transitionDecision"]["status"] == "ready"


@pytest.mark.parametrize("mode", ["published", "partial"])
@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.parametrize("status,verified", [("unknown", True), ("done", False), ("failed", True)])
def test_f3_release_steps_cannot_be_bypassed(mode, missing, status, verified):
    bad = release_step("tag", "tag", status, receipt="bad", verified=verified)
    record = make_published_release(
        status=mode, steps=(bad,), receipts=(), evidence_refs=(), remediation_owner="maintainer"
    )
    world = make_world(releases=() if missing else (record,), release_manifest_missing=missing)
    report = rebuild_exit_check(
        ImportedProjectState(
            world.project,
            "R5",
            7,
            world.phase,
            main_handoff=make_main_handoff(),
            releases=world.releases,
            release_manifest_missing=missing,
        )
    )
    assert not report.closable and report.release_state == "unknown" and not report.releases
    engine, state = start(world)
    assert not state.closable and state.release_state == "unknown"
    target = "release-manifest" if missing else record.release_id
    rev = item_rev(item_by_id(state.items, target))

    def verify(steps):
        receipt = VerificationReceipt(
            verified_by="auditor",
            status=mode,
            fields={
                "steps": steps,
                "version": "1.5.0",
                "manifest_digest": "digest",
                "remediation_owner": "maintainer",
                "receipts": ["receipt"],
            },
        )
        return engine.Settle(state.exit_id, rev, "verify", receipt)

    for steps in ([bad], [{"status": "done", "step_id": "tag"}], *([[]] if not missing else [])):
        with pytest.raises(ExitError) as error:
            verify(steps)
        assert error.value.code in {"RELEASE_UNKNOWN", "RELEASE_UNVERIFIED"}
        assert not engine.Inspect(state.exit_id).closable
    verify([release_step("tag", "tag", "done", verified=True, receipt="good")])
    result = close(engine, engine.Inspect(state.exit_id))
    assert result.release_state == mode
    assert result.releases[0]["steps"][0]["receipt"] == "good"


def test_f3_manifest_and_evidence_reference_are_not_step_receipts():
    claim = make_published_release(steps=(), receipts=(), evidence_refs=("link-only",))
    engine, state = start(make_world(releases=(claim,)))
    assert not state.closable and state.release_state == "unknown"
    assert "NO_FIRST_RELEASE_PROOF" in {b.code for b in state.blockers}
    with pytest.raises(ExitError) as denied:
        close(engine, state)
    assert denied.value.code == "EXIT_BLOCKED"


@pytest.fixture
def store(tmp_path):
    db = StateStore(
        "demo-project", tmp_path / "state.db", authorizer=DeterministicAuthorizer(allow_all=True)
    )
    try:
        yield db
    finally:
        db.close()


def test_f4_project_write_between_watermark_check_and_transaction(store, monkeypatch):
    port = StateStoreSnapshotPort(store)
    world = make_world()
    engine, state = start(world, snapshot_port=port)
    original = port._guarded_commit

    def race(*args):
        _commit_row(store, world.project, "note", "other", {"text": "concurrent"}, "write")
        return original(*args)

    with monkeypatch.context() as patch:
        patch.setattr(port, "_guarded_commit", race)
        with pytest.raises(ExitError) as error:
            close(engine, state)
        assert error.value.code == "STALE_MANIFEST"
    assert port.read_exit_summary(world.project, state.exit_id) is None
    assert not any(ev["kind"] == EXIT_EVENT_KIND for ev in engine.Audit(state.exit_id))
    fresh = engine.Inspect(state.exit_id)
    assert fresh.status == "closing" and fresh.manifest_digest != state.manifest_digest
    assert close(engine, fresh).closed


@pytest.mark.parametrize("failure", ["mark_closed", "append_event", "lost_reply"])
def test_f4_snapshot_committed_before_local_failure(store, tmp_path, monkeypatch, failure):
    port = StateStoreSnapshotPort(store)
    world = make_world()
    path = tmp_path / "exits.db"
    engine, state = start(world, snapshot_port=port, ledger_path=path)
    original = port.commit_exit_summary

    def fail(*args, **kwargs):
        if failure == "lost_reply":
            original(*args, **kwargs)
        raise ConnectionError("disconnected")

    if failure == "lost_reply":
        monkeypatch.setattr(port, "commit_exit_summary", fail)
    else:
        monkeypatch.setattr(engine.ledger, failure, fail)
    with pytest.raises(ConnectionError):
        close(engine, state, now=FIXED_NOW)
    summary = port.read_exit_summary(world.project, state.exit_id)["data"]
    _commit_row(store, world.project, "note", "later", {"text": "later"}, "write")
    restarted = make_engine(world, snapshot_port=StateStoreSnapshotPort(store), ledger_path=path)
    monkeypatch.setattr(
        restarted.snapshot_port,
        "commit_exit_summary",
        lambda *a, **kw: pytest.fail("must only read the existing summary"),
    )
    recovered = close(restarted, state)
    assert recovered.closed and recovered.replayed
    assert recovered.closed_at == summary["closedAt"]
    assert recovered.user_decision == summary["userDecision"]
    assert close(restarted, state) == recovered
    assert sum(ev["kind"] == EXIT_EVENT_KIND for ev in restarted.Audit(state.exit_id)) == 1
    assert store.snapshot(world.project)["seq"] == 2
    new_ledger = make_engine(world, snapshot_port=StateStoreSnapshotPort(store))
    with pytest.raises(ExitError) as blocked:
        new_ledger.PrepareExit("R5", 7, "P6")
    assert blocked.value.code == "EXIT_ALREADY_CLOSED"


def test_f5_only_one_exit_across_two_ledger_connections(tmp_path):
    world = make_world()
    port = InMemorySnapshotPort()
    engines = [
        make_engine(world, snapshot_port=port, ledger_path=tmp_path / "ledger.db") for _ in range(2)
    ]
    prepared = [e.PrepareExit("R5", 7, "P6") for e in engines]
    barrier = Barrier(2)

    def enter(index):
        barrier.wait(timeout=5)
        try:
            return enter_closing(engines[index], prepared[index])
        except ExitError as error:
            assert error.code == "CONFLICT"
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(enter, range(2)))
    (winner,) = [i for i, value in enumerate(outcomes) if value]
    loser = 1 - winner
    with pytest.raises(ExitError) as conflict:
        engines[loser].PrepareExit("R5", 7, "P6")
    assert conflict.value.code == "CONFLICT"
    assert close(engines[winner], outcomes[winner]).closed
    for retry in (
        lambda: engines[loser].PrepareExit("R5", 7, "P6"),
        lambda: enter_closing(engines[loser], prepared[loser]),
    ):
        with pytest.raises(ExitError) as denied:
            retry()
        assert denied.value.code == "EXIT_ALREADY_CLOSED"
    assert len(port.summaries) == 1
    assert (
        sum(ev["kind"] == EXIT_EVENT_KIND for p in prepared for ev in engines[0].Audit(p.exit_id))
        == 1
    )


def test_f6_repeated_submission_and_old_heartbeat_are_not_current_rights():
    # Read-side fixture: the current task projection is authoritative.
    world = make_world()
    task = SimpleNamespace(
        project=world.project,
        task_id="submitted",
        title="提交",
        owner="worker",
        open=True,
        result="submitted",
        rework_count=1,
        rev=3,
        current_lease=None,
        submissions=("same-request", "same-request"),
        heartbeats=("old-stage",),
    )
    source = TaskFlowFactsSource(
        SimpleNamespace(tasks=lambda: [task]), world.project, "R5", rev=7, phase="P6", extra=world
    )
    engine = RoadmapExit(world.project, facts_source=source, ledger=":memory:")
    prepared = engine.PrepareExit("R5", 7, "P6")
    assert [b.code for b in prepared.blockers] == ["UNRESOLVED_RESPONSIBILITY"]
    task.open = False
    task.result = "completed"
    view = engine.Inspect(prepared.exit_id)
    assert not view.blockers
    assert item_by_id(view.items, task.task_id).classification == "closed_result"


def test_f6_taskflow_final_results_survive_rework_history():
    flow = TaskFlow()
    world = make_world()
    for result, category, obligations in [
        ("accepted", "FINAL_ACCEPTED", ()),
        ("completed", None, ()),
        ("rejected", "FINAL_REJECTED", ()),
        ("rework", None, ("redo",)),
    ]:
        record = (
            CloseRecord(
                category=category,
                original_result=result,
                last_responsible="manager",
                close_reason="处置依据",
            )
            if category
            else None
        )
        flow.register(
            TaskState(
                project=world.project,
                task_id=result,
                title=result,
                owner="worker",
                open=False,
                result=result,
                close=record,
                rework_count=2,
                obligations=obligations,
            )
        )
    source = TaskFlowFactsSource(flow, world.project, "R5", rev=7, phase="P6", extra=world)
    engine = RoadmapExit(
        world.project, facts_source=source, ledger=":memory:", authorized_user="alice"
    )
    prepared = engine.PrepareExit("R5", 7, "P6")
    for view in [prepared, engine.Inspect(prepared.exit_id)]:
        for key in ("accepted", "completed"):
            item = item_by_id(view.items, key)
            assert item.original_result == key and item.classification == "closed_result"
            assert not item.blocking
        assert item_by_id(view.items, "rejected").classification == "rejected_resolved"
        assert item_by_id(view.items, "rework").classification == "rejected_unresolved"


@pytest.mark.parametrize("value", [None, {}, {"error": "unknown"}, "false", 1])
@pytest.mark.parametrize(
    "action,method,key",
    [
        ("keep", "register_responsibility", "registered"),
        ("transfer", "confirm_recipient", "recipient_valid"),
        ("transfer", "confirm_recipient", "confirmed"),
        ("terminate", "confirm_individual_exception", "confirmed"),
        ("revoke", "revoke_right", "revoked"),
        ("revoke", "revoke_right", "in_flight_checked"),
        ("verify", "verify_fact", "verified"),
    ],
)
def test_f7_port_requires_explicit_success(action, method, key, value, monkeypatch):
    port = LocalDispositionPort()
    if action == "revoke":
        world = make_world(execution_rights=(ExecutionRight("item", "租约"),))
    elif action == "verify":
        world = make_world(evidence=(EvidenceRecord("item", preserved=False),))
    else:
        world = make_world(responsibilities=(ResponsibilityItem("item", "责任", "worker"),))
    engine, state = start(world, disposition_port=port)
    rev = item_rev(item_by_id(state.items, "item"))
    receipt = {
        "keep": keep_receipt(),
        "transfer": transfer_receipt(),
        "revoke": revoke_receipt(),
        "terminate": terminate_receipt(item_id="item", item_revision=1),
        "verify": VerificationReceipt(verified_by="manager", fields={"digest": "checked"}),
    }[action]
    response = value
    if isinstance(value, (str, int)):
        response = {
            "confirmed": True,
            "recipient_valid": True,
            "revoked": True,
            "in_flight_checked": True,
            key: value,
        }
    before = engine.Audit(state.exit_id)
    with monkeypatch.context() as patch:
        patch.setattr(port, method, lambda request: response)
        with pytest.raises(ExitError) as error:
            engine.Settle(state.exit_id, rev, action, receipt)
        assert error.value.alternative
    assert engine.Audit(state.exit_id) == before
    assert not engine.Inspect(state.exit_id).closable
    assert engine.Settle(state.exit_id, rev, action, receipt).settled


def test_f8_public_loss_uses_alias_without_internal_identifiers():
    port = InMemorySnapshotPort()
    evidence = EvidenceRecord("private-id", alias="验收截图")
    engine, state = start(make_world(evidence=(evidence,)), snapshot_port=port)
    assert not state.closable
    rev = item_rev(item_by_id(state.items, evidence.evidence_id))
    engine.Settle(
        state.exit_id,
        rev,
        "terminate",
        terminate_receipt(
            item_id=evidence.evidence_id, item_revision=1, loss_description="private-id 无法恢复"
        ),
    )
    result = close(engine, engine.Inspect(state.exit_id))
    (gap,) = result.delivery_gaps
    assert gap["alias"] == "验收截图" and gap["confirmed_by"] == "alice"
    assert gap["accepted_loss"] and gap["loss_description"] == "验收截图 无法恢复"
    assert not result.evidence_index
    assert "private-id" not in str(result.to_dict())
    assert "private-id" in str(engine.Audit(state.exit_id))
    assert port.summaries[state.exit_id]["summary"]["deliveryGaps"] == [gap]


def test_unbound_user_missing_digest_project_and_phase_mismatch():
    engine = make_engine(make_world(authorized_user=None))
    with pytest.raises(ExitError) as unbound:
        enter_closing(engine, engine.PrepareExit("R5", 7, "P6"))
    assert unbound.value.code == "USER_CONFIRMATION_INVALID"
    engine = make_engine(make_world())
    prepared = engine.PrepareExit("R5", 7, "P6")
    with pytest.raises(ExitError) as missing:
        engine.EnterClosing(prepared.exit_id, replace(close_decision(""), decision="enter_closing"))
    assert missing.value.code == "USER_CONFIRMATION_INVALID"
    with pytest.raises(ExitError) as project:
        engine.CheckAdmission("R5", "dispatch", project="elsewhere")
    assert project.value.code == "PROJECT_MISMATCH"
    drift = make_engine(replace(make_world(), current_phase="P5"))
    with pytest.raises(ExitError) as phase:
        drift.PrepareExit("R5", 7, "P5")
    assert phase.value.code == "PHASE_MISMATCH"

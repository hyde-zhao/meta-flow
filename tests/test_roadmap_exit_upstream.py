"""Integration with real upstream TaskFlow and StateStore (within allowed scope)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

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
    revoke_receipt,
)

from meta_flow.roadmap_exit import (
    ExitError,
    InMemorySnapshotPort,
    LocalDispositionPort,
    RoadmapExit,
    StateStoreSnapshotPort,
    TaskFlowFactsSource,
)
from meta_flow.state_store import DeterministicAuthorizer, StateStore
from meta_flow.state_store import digest_of as store_digest_of
from meta_flow.task_flow import Lease, TaskFlow, TaskState


def _commit_row(store, project: str, kind: str, row_id: str, data: dict, request_id: str):
    payload = {"kind": kind, "id": row_id, "data": data}
    envelope = {
        "project": project,
        "operation": "test_record",
        "requestId": request_id,
        "payloadDigest": store_digest_of(payload),
        "generation": store.generation,
        "payload": payload,
        "expectedRev": {},
    }
    changes = [{"kind": kind, "id": row_id, "data": data}]
    return store.commit(envelope, changes=changes)


def test_real_state_store_snapshot_watermark_and_exit_summary_commit(tmp_path) -> None:
    project = "demo-project"
    store = StateStore(
        project,
        tmp_path / "state.db",
        authorizer=DeterministicAuthorizer(allow_all=True),
    )
    try:
        port = StateStoreSnapshotPort(store)
        world = make_world(
            phase="P4",
            project=project,
            releases=(make_published_release("1.5.0"),),
        )
        engine = make_engine(world, snapshot_port=port, authorized_user="alice")
        prepared = engine.PrepareExit("R5", 7, "P4", now=FIXED_NOW)
        watermark = prepared.snapshot_watermark
        assert watermark is not None
        assert watermark["schema"] == "meta-flow-store/1"
        assert watermark["seq"] == 0
        assert watermark["generation"] == 1
        assert len(watermark["digest"]) == 64

        inspect = enter_closing(engine, prepared)
        old_digest = inspect.manifest_digest

        # unrelated real StateStore commit moves the project watermark
        _commit_row(
            store,
            project,
            "note",
            "n1",
            {"text": "unrelated change"},
            "req-other",
        )
        with pytest.raises(ExitError) as excinfo:
            engine.EndRoadmap(
                prepared.exit_id,
                old_digest,
                close_decision(old_digest),
            )
        assert excinfo.value.code == "OLD_DECISION"

        fresh = engine.Inspect(prepared.exit_id)
        assert fresh.manifest_digest != old_digest
        assert fresh.watermark["seq"] == 1
        closed = engine.EndRoadmap(
            prepared.exit_id,
            fresh.manifest_digest,
            close_decision(fresh.manifest_digest),
            now=FIXED_NOW,
        )
        assert closed.closed is True
        assert closed.skipped == ("P5", "P6")
        assert closed.exit_kind == "early"

        snapshot = store.snapshot(project)
        exit_rows = [
            row
            for row in snapshot["rows"]
            if row["kind"] == "exit_summary" and row["id"] == prepared.exit_id
        ]
        assert len(exit_rows) == 1
        summary = exit_rows[0]["data"]
        assert summary["exitId"] == prepared.exit_id
        assert summary["actualPhase"] == "P4"
        assert summary["skipped"] == ["P5", "P6"]
        assert summary["exitKind"] == "early"
        assert summary["releaseState"] == "published"
        assert summary["userDecision"]["decision"] == "close"
        assert summary["mainReceipt"]["recipient"] == "main-receiver"
        assert "deliveryGaps" in summary and "remainingOwners" in summary
        assert "items" not in summary

        # retry reads the unique receipt without another snapshot commit
        replay = engine.EndRoadmap(
            prepared.exit_id,
            fresh.manifest_digest,
            close_decision(fresh.manifest_digest),
        )
        assert replay.replayed is True
        rows_after = [
            row
            for row in store.snapshot(project)["rows"]
            if row["kind"] == "exit_summary" and row["id"] == prepared.exit_id
        ]
        assert len(rows_after) == 1
    finally:
        store.close()


def test_real_taskflow_open_task_and_lease_drive_exit() -> None:
    project = "demo-project"
    tf = TaskFlow()
    now = datetime.now(UTC)
    lease = Lease(
        lease_id="lease-1",
        project=project,
        task_id="open-task",
        stage="S1",
        round=0,
        owner="worker-1",
        owner_role="worker",
        fence=1,
        issued_at=now,
        expires_at=now + timedelta(hours=1),
    )
    tf.register(
        TaskState(
            project=project,
            task_id="open-task",
            title="进行中任务",
            owner="worker-1",
            open=True,
            result="in_progress",
            next_action="execute",
            current_lease=lease,
            obligations=("完成剩余步骤",),
            rev=2,
        )
    )
    extra = make_world(
        project=project,
        phase="P4",
        releases=(make_published_release("1.5.0"),),
        main_handoff=make_main_handoff(),
    )
    source = TaskFlowFactsSource(
        tf, project, "R5", rev=7, phase="P4", extra=extra
    )
    engine = RoadmapExit(
        project,
        facts_source=source,
        ledger=":memory:",
        snapshot_port=InMemorySnapshotPort(),
        disposition_port=LocalDispositionPort(),
        authorized_user="alice",
    )
    prepared = engine.PrepareExit("R5", 7, "P4", now=FIXED_NOW)
    assert prepared.source_recommendations == ("open-task",)
    kinds = {i.kind for i in prepared.items}
    assert {"responsibility", "execution_right"} <= kinds
    codes = {b.code for b in prepared.blockers}
    assert {"ACTIVE_EXECUTION_RIGHT", "UNRESOLVED_RESPONSIBILITY"} <= codes
    inspect = enter_closing(engine, prepared)
    right = item_by_id(inspect.items, "lease:lease-1")
    assert right.kind == "execution_right"
    engine.Settle(prepared.exit_id, item_rev(right), "revoke", revoke_receipt())
    after_revoke = engine.Inspect(prepared.exit_id)
    task_item = item_by_id(after_revoke.items, "open-task")
    engine.Settle(
        prepared.exit_id,
        item_rev(task_item),
        "keep",
        keep_receipt("owner-continue", "2027-05-01"),
    )
    final = engine.Inspect(prepared.exit_id)
    assert final.closable is True
    closed = engine.EndRoadmap(
        prepared.exit_id,
        final.manifest_digest,
        close_decision(final.manifest_digest),
    )
    assert closed.closed is True
    gap = next(g for g in closed.delivery_gaps if g.get("item_id") == "open-task")
    assert gap["disposition"] == "kept"
    assert gap["owner"] == "owner-continue"
    # adapter is read-only for TaskFlow: write-side settlement stays in exit ledger
    assert tf.task(project, "open-task").open is True


def test_real_taskflow_expired_lease_is_ignored_not_revived() -> None:
    project = "demo-project"
    tf = TaskFlow()
    now = datetime.now(UTC)
    expired = Lease(
        lease_id="old-lease",
        project=project,
        task_id="old-task",
        stage="S1",
        round=0,
        owner="worker-old",
        owner_role="worker",
        fence=1,
        issued_at=now - timedelta(hours=2),
        expires_at=now - timedelta(hours=1),
    )
    tf.register(
        TaskState(
            project=project,
            task_id="old-task",
            title="旧任务",
            owner="worker-old",
            open=True,
            result="in_progress",
            current_lease=expired,
            rev=1,
        )
    )
    extra = make_world(
        project=project,
        phase="P4",
        releases=(make_published_release("1.5.0"),),
        main_handoff=make_main_handoff(),
    )
    source = TaskFlowFactsSource(
        tf, project, "R5", rev=7, phase="P4", extra=extra
    )
    engine = RoadmapExit(
        project,
        facts_source=source,
        ledger=":memory:",
        snapshot_port=InMemorySnapshotPort(),
        disposition_port=LocalDispositionPort(),
        authorized_user="alice",
    )
    prepared = engine.PrepareExit("R5", 7, "P4", now=FIXED_NOW)
    assert "lease:old-lease" in prepared.ignored_old_authorizations
    assert "ACTIVE_EXECUTION_RIGHT" not in {b.code for b in prepared.blockers}
    assert {b.code for b in prepared.blockers} == {"UNRESOLVED_RESPONSIBILITY"}

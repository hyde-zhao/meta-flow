"""Settle: per-item dispositions, receipts, recompute, and failure paths."""

from __future__ import annotations

from dataclasses import replace

import pytest
from test_roadmap_exit_support import (
    FIXED_NOW,
    close_decision,
    enter_closing,
    item_by_id,
    item_rev,
    keep_receipt,
    make_engine,
    make_published_release,
    make_world,
    revoke_receipt,
    terminate_receipt,
    transfer_receipt,
)

from meta_flow.roadmap_exit import (
    ExecutionRight,
    ExitError,
    InFlightEffect,
    ItemRevision,
    LocalDispositionPort,
    ResponsibilityItem,
    RoadmapExit,
    StaticFactsSource,
    VerificationReceipt,
)


def _task_world(**overrides):
    responsibility_keys = {
        "item_id",
        "title",
        "owner",
        "impact",
        "deadline",
        "evidence_refs",
        "next_action",
        "status",
        "kind",
        "active_right",
        "unknown_effect",
        "depends_on",
        "details",
    }
    resp_values = {
        "item_id": "task-1",
        "title": "未完成任务",
        "owner": "worker-1",
        "impact": "工作尚未完成",
        "deadline": "2027-01-31",
        "evidence_refs": ("ev-task-1",),
        "next_action": "继续执行",
    }
    world_kwargs = {
        "phase": "P4",
        "releases": (make_published_release("1.5.0"),),
    }
    for key, value in overrides.items():
        if key in responsibility_keys:
            resp_values[key] = value
        else:
            world_kwargs[key] = value
    return make_world(
        responsibilities=(ResponsibilityItem(**resp_values),),
        **world_kwargs,
    )


def _started(world, *, port=None):
    spy = port or LocalDispositionPort()
    engine = make_engine(world, disposition_port=spy)
    prepared = engine.PrepareExit("R5", 7, world.phase, now=FIXED_NOW)
    inspect = enter_closing(engine, prepared)
    return engine, prepared, inspect, spy


def test_settle_requires_entering_closing_first() -> None:
    world = _task_world()
    engine = make_engine(world)
    prepared = engine.PrepareExit("R5", 7, "P4")
    item = item_by_id(prepared.items, "task-1")
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(prepared.exit_id, item_rev(item), "keep", keep_receipt())
    assert excinfo.value.code == "EXIT_NOT_CLOSING"
    assert "EnterClosing" in (excinfo.value.alternative or "")
    assert engine.IsFrozen("R5") is False


def test_keep_calls_responsibility_registration_and_emits_handoff() -> None:
    world = _task_world()
    engine, prepared, inspect, spy = _started(world)
    item = item_by_id(inspect.items, "task-1")
    result = engine.Settle(
        prepared.exit_id,
        item_rev(item),
        "keep",
        keep_receipt("queue-owner", "2027-02-15"),
        now=FIXED_NOW,
    )
    assert result.settled is True
    assert result.status == "closing"
    assert result.manifest_digest != inspect.manifest_digest
    assert all(i.item_id != "task-1" for i in result.remaining)
    assert [c["method"] for c in spy.calls] == ["register_responsibility"]
    request = spy.calls[0]["request"]
    assert request["receiver"] == "queue-owner"
    assert request["due_date"] == "2027-02-15"
    assert set(request["evidence_refs"]) >= {"ev-task-1"}

    # individual disposition does not close the roadmap
    after = engine.Inspect(prepared.exit_id)
    assert after.status == "closing"
    assert after.closable is True
    kept = item_by_id(after.items, "task-1")
    assert kept.resolved is True
    assert kept.disposition is not None
    assert kept.disposition["classification"] == "kept"

    closed = engine.EndRoadmap(
        prepared.exit_id,
        after.manifest_digest,
        close_decision(after.manifest_digest),
        now=FIXED_NOW,
    )
    assert closed.closed is True
    gaps = {g["item_id"]: g for g in closed.delivery_gaps}
    assert gaps["task-1"]["disposition"] == "kept"
    assert gaps["task-1"]["owner"] == "queue-owner"
    assert gaps["task-1"]["due_date"] == "2027-02-15"
    owners = {(o.get("item_id"), o.get("owner")) for o in closed.remaining_owners}
    assert ("task-1", "queue-owner") in owners


def test_keep_validations() -> None:
    world = _task_world()
    engine, prepared, inspect, _ = _started(world)
    item = item_by_id(inspect.items, "task-1")
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(item),
            "keep",
            keep_receipt(""),
        )
    assert excinfo.value.code == "NO_RESPONSIBILITY_DESTINATION"
    assert excinfo.value.obj == "task-1"

    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(item),
            "keep",
            keep_receipt("receiver", ""),
        )
    assert excinfo.value.code == "INVALID_RECEIPT"
    # item still open after failures
    current = item_by_id(engine.Inspect(prepared.exit_id).items, "task-1")
    assert current.resolved is False
    assert current.revision == item.revision


def test_transfer_calls_recipient_confirmation_and_succeeds() -> None:
    world = _task_world()
    engine, prepared, inspect, spy = _started(world)
    item = item_by_id(inspect.items, "task-1")
    result = engine.Settle(
        prepared.exit_id,
        item_rev(item),
        "transfer",
        transfer_receipt(successor_id="successor-task", recipient="receiver-2"),
        now=FIXED_NOW,
    )
    assert result.settled is True
    assert [c["method"] for c in spy.calls] == ["confirm_recipient"]
    after = engine.Inspect(prepared.exit_id)
    assert after.closable is True
    closed = engine.EndRoadmap(
        prepared.exit_id,
        after.manifest_digest,
        close_decision(after.manifest_digest),
        now=FIXED_NOW,
    )
    gaps = {g["item_id"]: g for g in closed.delivery_gaps}
    assert gaps["task-1"]["disposition"] == "transferred"
    assert gaps["task-1"]["owner"] == "receiver-2"
    assert gaps["task-1"]["successor"] == "successor-task"
    owners = {(o.get("item_id"), o.get("owner"), o.get("successor")) for o in closed.remaining_owners}
    assert ("task-1", "receiver-2", "successor-task") in owners


def test_transfer_failure_modes_and_recovery() -> None:
    world = _task_world()
    engine, prepared, inspect, _ = _started(world)
    item = item_by_id(inspect.items, "task-1")
    cases = [
        ({"recipient_valid": False}, "RECIPIENT_INVALID"),
        ({"recipient": ""}, "RECIPIENT_INVALID"),
        ({"successor_id": ""}, "SUCCESSOR_INVALID"),
        ({"successor_id": "task-1"}, "SUCCESSOR_INVALID"),
        ({"recipient_authorized": False}, "RECIPIENT_NOT_AUTHORIZED"),
        ({"recipient_confirmed": False}, "RECIPIENT_NOT_CONFIRMED"),
        ({"confirmation": ""}, "RECIPIENT_NOT_CONFIRMED"),
        ({"scope_complete": False}, "TRANSFER_SCOPE_INCOMPLETE"),
    ]
    for overrides, code in cases:
        with pytest.raises(ExitError) as excinfo:
            engine.Settle(
                prepared.exit_id,
                item_rev(item),
                "transfer",
                transfer_receipt(**overrides),
            )
        assert excinfo.value.code == code, overrides
        assert excinfo.value.to_dict()["rule"]
    # still open and blocking close
    after = engine.Inspect(prepared.exit_id)
    assert item_by_id(after.items, "task-1").resolved is False
    with pytest.raises(ExitError) as excinfo:
        engine.EndRoadmap(
            prepared.exit_id,
            after.manifest_digest,
            close_decision(after.manifest_digest),
        )
    assert excinfo.value.code == "EXIT_BLOCKED"
    # recovery with valid receipt
    result = engine.Settle(
        prepared.exit_id,
        item_rev(item),
        "transfer",
        transfer_receipt(successor_id="successor-ok", recipient="receiver-ok"),
    )
    assert result.settled is True
    assert engine.Inspect(prepared.exit_id).closable is True


def test_transfer_detects_cycle() -> None:
    world = make_world(
        phase="P4",
        responsibilities=(
            ResponsibilityItem(item_id="a", title="A", owner="w", successor="b"),
            ResponsibilityItem(item_id="b", title="B", owner="w", successor="a"),
        ),
    )
    engine, prepared, inspect, _ = _started(world)
    item_a = item_by_id(inspect.items, "a")
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(item_a),
            "transfer",
            transfer_receipt(successor_id="b", recipient="r"),
        )
    assert excinfo.value.code == "CYCLE_DETECTED"


def test_terminate_requires_item_confirmation_and_checks_all_factors() -> None:
    world = _task_world()
    engine, prepared, inspect, spy = _started(world)
    item = item_by_id(inspect.items, "task-1")

    with pytest.raises(ExitError) as excinfo:
        engine.Settle(prepared.exit_id, item_rev(item), "terminate", None)
    assert excinfo.value.code == "INVALID_RECEIPT"

    with pytest.raises(ExitError) as excinfo:
        engine.Settle(prepared.exit_id, item_rev(item), "terminate", terminate_receipt(item_id="other"))
    # confirmation exists but item_id mismatch
    assert excinfo.value.code == "INVALID_RECEIPT"
    assert excinfo.value.obj == "task-1"

    from meta_flow.roadmap_exit import TerminationReceipt

    with pytest.raises(ExitError) as excinfo:
        engine.Settle(prepared.exit_id, item_rev(item), "terminate", TerminationReceipt())
    assert excinfo.value.code == "USER_CONFIRMATION_REQUIRED"

    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(item),
            "terminate",
            terminate_receipt(decision="deny", quote="我拒绝"),
        )
    assert excinfo.value.code == "USER_CONFIRMATION_DENIED"

    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(item),
            "terminate",
            terminate_receipt(credential_valid=False),
        )
    assert excinfo.value.code == "USER_CONFIRMATION_INVALID"

    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(item),
            "terminate",
            terminate_receipt(user="bob"),
        )
    assert excinfo.value.code == "USER_CONFIRMATION_INVALID"
    assert "代签" in excinfo.value.message

    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(item),
            "terminate",
            terminate_receipt(item_id=item.item_id, item_revision=item.revision, accepted_loss=False),
        )
    assert excinfo.value.code == "NO_RESPONSIBILITY_DESTINATION"

    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(item),
            "terminate",
            terminate_receipt(item_id="task-1", item_revision=item.revision + 5),
        )
    assert excinfo.value.code == "STALE_ITEM_REV"

    # valid item-level confirmation resolves item but does not close roadmap
    result = engine.Settle(
        prepared.exit_id,
        item_rev(item),
        "terminate",
        terminate_receipt(item_id="task-1", item_revision=item.revision),
        now=FIXED_NOW,
    )
    assert result.settled is True
    assert [c["method"] for c in spy.calls] == ["confirm_individual_exception"]
    after = engine.Inspect(prepared.exit_id)
    assert after.status == "closing"
    assert after.closable is True
    # final close still needs a separate user decision
    with pytest.raises(ExitError) as excinfo:
        engine.EndRoadmap(prepared.exit_id, after.manifest_digest, None)
    assert excinfo.value.code == "USER_CONFIRMATION_REQUIRED"

    closed = engine.EndRoadmap(
        prepared.exit_id,
        after.manifest_digest,
        close_decision(after.manifest_digest),
        now=FIXED_NOW,
    )
    assert closed.closed is True
    gap = next(g for g in closed.delivery_gaps if g["item_id"] == "task-1")
    assert gap["disposition"] == "terminated_with_confirmation"
    assert gap["accepted_loss"] is True
    assert gap["confirmed_by"] == "alice"


def test_terminate_blocked_by_active_right_and_unknown_effect() -> None:
    world = _task_world(active_right=True)
    engine, prepared, inspect, _ = _started(world)
    item = item_by_id(inspect.items, "task-1")
    right = item_by_id(inspect.items, "right:task-1")
    assert {r.code for r in item.blocking_reasons} >= {"ACTIVE_EXECUTION_RIGHT"}

    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(item),
            "terminate",
            terminate_receipt(item_id="task-1", item_revision=item.revision),
        )
    assert excinfo.value.code == "ACTIVE_EXECUTION_RIGHT"

    engine.Settle(prepared.exit_id, item_rev(right), "revoke", revoke_receipt())
    after_revoke = engine.Inspect(prepared.exit_id)
    item2 = item_by_id(after_revoke.items, "task-1")
    assert "ACTIVE_EXECUTION_RIGHT" not in {r.code for r in item2.blocking_reasons}
    result = engine.Settle(
        prepared.exit_id,
        item_rev(item2),
        "terminate",
        terminate_receipt(item_id="task-1", item_revision=item2.revision),
    )
    assert result.settled is True

    world2 = _task_world(unknown_effect=True)
    engine2, prepared2, inspect2, _ = _started(world2)
    item_unknown = item_by_id(inspect2.items, "task-1")
    with pytest.raises(ExitError) as excinfo:
        engine2.Settle(
            prepared2.exit_id,
            item_rev(item_unknown),
            "terminate",
            terminate_receipt(item_id="task-1", item_revision=item_unknown.revision),
        )
    assert excinfo.value.code == "UNKNOWN_EXTERNAL_EFFECT"


def test_revoke_checks_in_flight_and_completes() -> None:
    world = make_world(
        phase="P4",
        releases=(make_published_release("1.5.0"),),
        execution_rights=(
            ExecutionRight(
                right_id="lease-1",
                title="执行租约",
                owner="worker-1",
                active=True,
                in_flight=("eff-1",),
            ),
        ),
    )
    engine, prepared, inspect, spy = _started(world)
    right = item_by_id(inspect.items, "lease-1")
    cases = [
        (revoke_receipt(revoked_by=""), "INVALID_RECEIPT"),
        (revoke_receipt(in_flight_checked=False), "UNKNOWN_EXTERNAL_EFFECT"),
        (revoke_receipt(right_inactive=False), "ACTIVE_EXECUTION_RIGHT"),
        (revoke_receipt(in_flight_unknown=("eff-1",)), "UNKNOWN_EXTERNAL_EFFECT"),
    ]
    for receipt, code in cases:
        with pytest.raises(ExitError) as excinfo:
            engine.Settle(prepared.exit_id, item_rev(right), "revoke", receipt)
        assert excinfo.value.code == code
    # unknown in-flight from record itself also blocks
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(right),
            "revoke",
            revoke_receipt(resolved_in_flight=()),
        )
    assert excinfo.value.code == "UNKNOWN_EXTERNAL_EFFECT"
    assert "eff-1" in excinfo.value.details["in_flight_unknown"]

    result = engine.Settle(
        prepared.exit_id,
        item_rev(right),
        "revoke",
        revoke_receipt(resolved_in_flight=("eff-1",)),
    )
    assert result.settled is True
    assert [c["method"] for c in spy.calls] == ["revoke_right"]
    after = engine.Inspect(prepared.exit_id)
    assert after.closable is True
    closed = engine.EndRoadmap(
        prepared.exit_id,
        after.manifest_digest,
        close_decision(after.manifest_digest),
    )
    assert closed.closed is True


def test_unknown_in_flight_effect_needs_verification() -> None:
    world = make_world(
        phase="P4",
        releases=(make_published_release("1.5.0"),),
        execution_rights=(ExecutionRight(right_id="lease-1", title="租约", active=True),),
        in_flight_effects=(
            InFlightEffect(
                effect_id="eff-2",
                title="未明发布效果",
                reference="lease-1",
                status="unknown",
                description="可能已推送标签",
            ),
        ),
    )
    engine, prepared, inspect, _ = _started(world)
    right = item_by_id(inspect.items, "lease-1")
    effect = item_by_id(inspect.items, "eff-2")
    engine.Settle(prepared.exit_id, item_rev(right), "revoke", revoke_receipt())

    after = engine.Inspect(prepared.exit_id)
    assert after.blockers and {b.code for b in after.blockers} >= {"UNKNOWN_EXTERNAL_EFFECT"}
    with pytest.raises(ExitError) as excinfo:
        engine.EndRoadmap(
            prepared.exit_id,
            after.manifest_digest,
            close_decision(after.manifest_digest),
        )
    assert excinfo.value.code == "EXIT_BLOCKED"

    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(effect),
            "verify",
            VerificationReceipt(verified_by="reviewer", status="unknown"),
        )
    assert excinfo.value.code == "UNKNOWN_EXTERNAL_EFFECT"

    result = engine.Settle(
        prepared.exit_id,
        item_rev(effect),
        "verify",
        VerificationReceipt(
            verified_by="reviewer",
            status="confirmed",
            evidence_refs=("ev-effect-check",),
        ),
    )
    assert result.settled is True
    final = engine.Inspect(prepared.exit_id)
    assert final.closable is True
    closed = engine.EndRoadmap(
        prepared.exit_id,
        final.manifest_digest,
        close_decision(final.manifest_digest),
    )
    assert closed.closed is True
    assert closed.release_state == "published"


def test_settle_rejects_stale_revision_and_disposed_item() -> None:
    world = _task_world()
    source = StaticFactsSource(world)
    engine = RoadmapExit(
        world.project,
        facts_source=source,
        ledger=":memory:",
        disposition_port=LocalDispositionPort(),
        authorized_user="alice",
    )
    prepared = engine.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine, prepared)
    item = item_by_id(inspect.items, "task-1")
    # world item revision changes after inspection -> stale itemRev
    new_item = replace(item_by_id(world.responsibilities, "task-1"), revision=2)
    source.set_world(replace(world, responsibilities=(new_item,)))
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            item_rev(item),
            "keep",
            keep_receipt(),
        )
    assert excinfo.value.code == "STALE_ITEM_REV"
    assert excinfo.value.details["current"] == 2

    # settle at current revision then reject further edits
    current_inspect = engine.Inspect(prepared.exit_id)
    current_item = item_by_id(current_inspect.items, "task-1")
    engine.Settle(
        prepared.exit_id,
        item_rev(current_item),
        "keep",
        keep_receipt(),
    )
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            ItemRevision("task-1", current_item.revision),
            "keep",
            keep_receipt(),
        )
    assert excinfo.value.code == "ITEM_ALREADY_DISPOSED"


def test_settle_action_validation_and_unknown_item() -> None:
    world = _task_world()
    engine, prepared, inspect, _ = _started(world)
    item = item_by_id(inspect.items, "task-1")
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(prepared.exit_id, item_rev(item), "bogus", keep_receipt())
    assert excinfo.value.code == "ACTION_NOT_ALLOWED"
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(prepared.exit_id, item_rev(item), "revoke", revoke_receipt())
    assert excinfo.value.code == "ACTION_NOT_ALLOWED"
    assert excinfo.value.details["allowed_actions"] == ["keep", "transfer", "terminate"]
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(prepared.exit_id, ItemRevision("missing", 1), "keep", keep_receipt())
    assert excinfo.value.code == "ITEM_NOT_FOUND"
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(prepared.exit_id, "bad-token", "keep", keep_receipt())
    assert excinfo.value.code == "INVALID_ARGUMENT"


def test_settle_recomputes_remaining_and_manifest_digest() -> None:
    world = make_world(
        phase="P4",
        responsibilities=(
            ResponsibilityItem(item_id="task-a", title="A", owner="w", deadline="2027-01-01"),
            ResponsibilityItem(item_id="task-b", title="B", owner="w", deadline="2027-01-02"),
        ),
    )
    engine, prepared, inspect, _ = _started(world)
    a = item_by_id(inspect.items, "task-a")
    result = engine.Settle(prepared.exit_id, item_rev(a), "keep", keep_receipt())
    assert [i.item_id for i in result.remaining] == ["task-b"]
    assert result.manifest_digest != inspect.manifest_digest

    # old decision bound to old digest is rejected
    with pytest.raises(ExitError) as excinfo:
        engine.EndRoadmap(
            prepared.exit_id,
            result.manifest_digest,
            close_decision(inspect.manifest_digest),
        )
    assert excinfo.value.code == "OLD_DECISION"


def test_disposition_port_refusal_keeps_item_open() -> None:
    class RefusingPort(LocalDispositionPort):
        def register_responsibility(self, request):
            super().register_responsibility(request)
            return {"registered": False}

    world = _task_world()
    port = RefusingPort()
    engine = make_engine(world, disposition_port=port)
    prepared = engine.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine, prepared)
    item = item_by_id(inspect.items, "task-1")
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(prepared.exit_id, item_rev(item), "keep", keep_receipt())
    assert excinfo.value.code == "DISPOSITION_FAILED"
    current = engine.Inspect(prepared.exit_id)
    assert item_by_id(current.items, "task-1").resolved is False
    assert current.manifest_digest == inspect.manifest_digest


def test_settle_after_close_is_refused() -> None:
    engine = make_engine(make_world(phase="P4"))
    prepared = engine.PrepareExit("R5", 7, "P4")
    inspect = enter_closing(engine, prepared)
    engine.EndRoadmap(
        prepared.exit_id,
        inspect.manifest_digest,
        close_decision(inspect.manifest_digest),
    )
    with pytest.raises(ExitError) as excinfo:
        engine.Settle(
            prepared.exit_id,
            ItemRevision("main-handoff", 1),
            "verify",
            VerificationReceipt(verified_by="x"),
        )
    assert excinfo.value.code == "EXIT_ALREADY_CLOSED"
    with pytest.raises(ExitError) as excinfo:
        enter_closing(engine, prepared)
    assert excinfo.value.code == "EXIT_ALREADY_CLOSED"

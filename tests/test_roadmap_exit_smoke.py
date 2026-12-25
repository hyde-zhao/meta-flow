"""Smoke path: clean roadmap exit through PrepareExit -> EnterClosing -> EndRoadmap."""

from __future__ import annotations

from test_roadmap_exit_support import (
    FIXED_NOW,
    close_decision,
    enter_closing,
    make_engine,
    make_world,
)

from meta_flow.roadmap_exit import (
    InMemorySnapshotPort,
    RoadmapExit,
    StaticFactsSource,
    UserDecision,
)


def test_clean_exit_smoke() -> None:
    snapshot = InMemorySnapshotPort()
    world = make_world(phase="P6")
    engine = make_engine(world, snapshot_port=snapshot)

    prepared = engine.PrepareExit("R5", 7, "P6", now=FIXED_NOW)
    assert prepared.status == "prepared"
    assert prepared.frozen is False
    assert prepared.blockers == ()

    inspect = enter_closing(engine, prepared)
    assert inspect.status == "closing"
    assert inspect.frozen is True
    assert inspect.closable is True

    result = engine.EndRoadmap(
        prepared.exit_id,
        inspect.manifest_digest,
        close_decision(inspect.manifest_digest),
        now=FIXED_NOW,
    )
    assert result.closed is True
    assert result.status == "closed"
    assert result.actual_phase == "P6"
    assert result.skipped == ()
    assert result.exit_kind == "normal"
    assert result.release_state == "unpublished"
    assert result.unpublished is True
    assert result.main_receipt is not None
    assert result.main_receipt["recipient"] == "main-receiver"
    assert result.main_receipt["confirmed"] is True
    assert result.closed_at is not None
    assert result.contract_dict()["actualPhase"] == "P6"
    assert result["skipped"] == ()
    assert prepared.exit_id in snapshot.summaries
    summary = snapshot.summaries[prepared.exit_id]["summary"]
    assert summary["actualPhase"] == "P6"
    assert summary["exitKind"] == "normal"


def test_enter_closing_requires_explicit_user_choice() -> None:
    engine = make_engine(make_world(phase="P6"))
    prepared = engine.PrepareExit("R5", 7, "P6", now=FIXED_NOW)
    assert engine.CheckAdmission("R5", "dispatch").allowed is True

    try:
        engine.EnterClosing(
            prepared.exit_id,
            UserDecision(
                user_identity="alice",
                decision="enter_closing",
                quote_or_selection="",
                at=FIXED_NOW,
            ),
        )
    except Exception as exc:  # noqa: BLE001 - test asserts actionable error
        assert getattr(exc, "code", None) == "USER_CONFIRMATION_INVALID"
    else:  # pragma: no cover
        raise AssertionError("empty choice must be rejected")

    inspect = engine.Inspect(prepared.exit_id)
    assert inspect.frozen is False
    assert inspect.status == "prepared"


def test_roadmap_exit_accepts_world_snapshot_directly() -> None:
    engine = RoadmapExit(
        "demo-project",
        facts_source=make_world(phase="P6"),
        ledger=":memory:",
    )
    prepared = engine.PrepareExit("R5", 7, "P6")
    assert prepared.manifest_digest
    assert prepared.snapshot_watermark is not None


def test_static_source_is_used() -> None:
    world = make_world(phase="P6")
    source = StaticFactsSource(world)
    engine = RoadmapExit("demo-project", facts_source=source)
    prepared = engine.PrepareExit("R5", 7, "P6")
    assert prepared.phase == "P6"

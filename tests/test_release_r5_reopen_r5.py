"""R5-P3-T019: reopen of an incomplete Reconcile operation preserves persisted
other_steps facts (BUG-0053) and never reports false complete/published.

Security nodes (roadmap/R5/phases/P3/security/T019-Release.yaml):
- N1 tests/test_release_r5_reopen_r5.py::test_reopen
- N2 tests/test_release_r5_reopen_r5.py::test_partial
- N3 tests/test_release_r5_reopen_r5.py::test_published
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from test_release_r5_support import (
    BRANCH_REF,
    TAG_REF,
    LocalRefPort,
    default_package,
    make_auth_request,
    make_candidate,
    make_grant,
    make_manifest,
    make_state,
)
from test_roadmap_exit_support import (
    FIXED_NOW,
    close_decision,
    enter_closing,
    make_engine,
    make_world,
)

from meta_flow.release_r5 import (
    Authorize,
    CheckCandidate,
    Journal,
    Reconcile,
    release_record_from_reconcile,
)
from meta_flow.roadmap_exit import evaluate_release

PROJECT = "meta-flow"
VERSION = "1.5.0"
BRANCH_KEY = f"branch:{BRANCH_REF}"
TAG_KEY = f"tag:{TAG_REF}"


def _auth(candidate_id: str = "cand-1", *, permit_retry: bool = False) -> Any:
    request = make_auth_request(candidate_id=candidate_id)
    grant = make_grant(candidate_id=candidate_id, permit_retry=permit_retry)
    state = make_state(candidate_id=candidate_id, frozen_candidate_id=candidate_id)
    decision = Authorize(request, grant, state)
    assert decision.allowed, decision.reasons
    return decision


def _report() -> Any:
    manifest = make_manifest()
    candidate = make_candidate(manifest, default_package())
    report = CheckCandidate(candidate, manifest, mode="package")
    assert report.status == "pass", report.findings
    return report


def _last_status_other(journal_path: Path, operation_id: str) -> dict[str, str]:
    record = Journal(journal_path).get(operation_id)
    assert record is not None
    status_events = [event for event in record["events"] if event["kind"] == "status"]
    assert status_events
    data = status_events[-1]["data"]
    assert "other_steps" in data
    return dict(data["other_steps"])


def _blocking_codes(decision: dict[str, Any]) -> set[str]:
    return {
        reason.code
        for reason in decision.get("blocking_reasons", ())
        if hasattr(reason, "code")
    }


def _reopen_port(seed_port: LocalRefPort, *, atomic: bool = True) -> LocalRefPort:
    return LocalRefPort(
        refs=seed_port.refs,
        atomic=atomic,
        tag_targets=seed_port.tag_targets,
    )


def _prepare_exit(record: Any) -> set[str]:
    world = make_world(project=PROJECT, phase="P4", releases=(record,))
    engine = make_engine(world, authorized_user="alice")
    prepared = engine.PrepareExit("R5", 7, "P4", now=FIXED_NOW)
    return {blocker.code for blocker in prepared.blockers}


def test_reopen(tmp_path):
    """N1: reopen with caller and observation both omitting other_steps."""
    auth = _auth()
    journal_path = tmp_path / "reopen.json"
    seeded_port = LocalRefPort(
        atomic=True,
        other_steps={"other:package": "failed", "other:manifest": "done"},
    )
    seeded = Reconcile(seeded_port, Journal(journal_path)).run("op-reopen", auth)
    assert seeded.status == "incomplete" and seeded.overall_complete is False
    assert seeded.other_steps == {"other:package": "failed", "other:manifest": "done"}

    # Fresh Journal/Reconcile, observation and caller omit other_steps.
    reopen_port = _reopen_port(seeded_port)
    reopened = Reconcile(reopen_port, Journal(journal_path)).run("op-reopen", auth)
    assert reopened.resumed is True
    assert reopened.status == "incomplete" and reopened.overall_complete is False
    assert reopened.other_steps == {"other:package": "failed", "other:manifest": "done"}
    assert _last_status_other(journal_path, "op-reopen") == {
        "other:package": "failed",
        "other:manifest": "done",
    }
    assert reopen_port.calls == []

    # Partial resupply keeps the persisted unfinished step.
    partial_port = _reopen_port(seeded_port)
    partial = Reconcile(partial_port, Journal(journal_path)).run(
        "op-reopen", auth, other_steps={"other:manifest": "complete"}
    )
    assert partial.status == "incomplete" and partial.overall_complete is False
    assert partial.other_steps == {
        "other:package": "failed",
        "other:manifest": "complete",
    }
    assert partial_port.calls == []

    # Legacy journals without other_steps remain complete-compatible.
    legacy_journal = tmp_path / "legacy.json"
    legacy = Reconcile(LocalRefPort(atomic=True), Journal(legacy_journal)).run(
        "op-legacy", auth
    )
    assert legacy.status == "complete" and legacy.overall_complete is True
    assert legacy.other_steps == {}
    replay = Reconcile(LocalRefPort(atomic=True), Journal(legacy_journal)).run(
        "op-legacy", auth
    )
    assert replay.replayed is True and replay.status == "complete"

    legacy_partial_journal = tmp_path / "legacy-partial.json"
    legacy_partial_port = LocalRefPort(atomic=False, script=["ok", "reject"])
    legacy_seed = Reconcile(
        legacy_partial_port, Journal(legacy_partial_journal)
    ).run("op-lp", auth)
    assert legacy_seed.status == "partial" and legacy_seed.other_steps == {}
    legacy_resumed = Reconcile(
        _reopen_port(legacy_partial_port, atomic=False),
        Journal(legacy_partial_journal),
    ).run("op-lp", auth)
    assert legacy_resumed.status == "complete" and legacy_resumed.resumed is True

    # Same-candidate retry after confirmed-not-applied stays available.
    retry_journal = tmp_path / "retry.json"
    retry_port = LocalRefPort(atomic=True, script=["reject"])
    first = Reconcile(retry_port, Journal(retry_journal)).run("op-retry", auth)
    assert first.status == "not_applied" and retry_port.calls
    still_blocked = Reconcile(retry_port, Journal(retry_journal)).run("op-retry", auth)
    assert still_blocked.status == "not_applied"
    retried = Reconcile(retry_port, Journal(retry_journal)).run(
        "op-retry", _auth(permit_retry=True)
    )
    assert retried.status == "complete" and retried.resumed is True


def test_partial(tmp_path):
    """N2: partial resupply, conflict or unknown steps never infer completion."""
    auth = _auth()
    journal_path = tmp_path / "partial.json"
    seeded_port = LocalRefPort(
        atomic=True,
        other_steps={"package": "missing", "manifest": "complete"},
    )
    seeded = Reconcile(seeded_port, Journal(journal_path)).run("op-facts", auth)
    assert seeded.status == "incomplete" and seeded.overall_complete is False

    # Partial resupply: only one persisted step is supplied; others stay.
    partial = Reconcile(
        _reopen_port(seeded_port), Journal(journal_path)
    ).run("op-facts", auth, other_steps={"manifest": "complete"})
    assert partial.status == "incomplete" and partial.overall_complete is False
    assert partial.other_steps == {"package": "missing", "manifest": "complete"}

    # Conflict between authoritative observation and caller claim cannot complete.
    conflict_port = _reopen_port(seeded_port)
    conflict_port.other_steps = {"package": "missing", "manifest": "complete"}
    conflict = Reconcile(conflict_port, Journal(journal_path)).run(
        "op-facts", auth, other_steps={"package": "complete"}
    )
    assert conflict.status == "incomplete" and conflict.overall_complete is False
    assert conflict.other_steps["package"] != "complete"
    assert conflict_port.calls == []

    # Unknown step value cannot infer completion or drop persisted facts.
    unknown = Reconcile(
        _reopen_port(seeded_port), Journal(journal_path)
    ).run("op-facts", auth, other_steps={"package": "unknown"})
    assert unknown.status == "incomplete" and unknown.overall_complete is False
    assert unknown.other_steps["package"] == "unknown"
    assert unknown.other_steps["manifest"] == "complete"

    # Explicit trusted resupply: observation is silent, caller supplies all
    # remaining steps consistently -> complete; replay stays idempotent.
    resupply_port = _reopen_port(seeded_port)
    resupplied = Reconcile(resupply_port, Journal(journal_path)).run(
        "op-facts",
        auth,
        other_steps={"package": "complete", "manifest": "complete"},
    )
    assert resupplied.status == "complete" and resupplied.overall_complete is True
    assert resupplied.other_steps == {"package": "complete", "manifest": "complete"}
    assert _last_status_other(journal_path, "op-facts") == {
        "package": "complete",
        "manifest": "complete",
    }
    assert resupply_port.calls == []
    replay = Reconcile(
        _reopen_port(seeded_port), Journal(journal_path)
    ).run("op-facts", auth)
    assert replay.replayed is True and replay.status == "complete"

    # Unauthorized action is rejected with zero port calls.
    denied_port = LocalRefPort(atomic=True)
    denied = Reconcile(denied_port, Journal(tmp_path / "denied.json")).run(
        "op-denied", Authorize(make_auth_request(), None, make_state())
    )
    assert denied.status == "denied" and denied_port.calls == []


def test_published(tmp_path):
    """N3: reopened incomplete facts never become published; explicit trusted
    resupply completes Reconcile facts through Release->Exit public outputs."""
    report = _report()
    auth = _auth(report.candidate_id)
    journal_path = tmp_path / "published.json"
    seeded_port = LocalRefPort(
        atomic=True,
        other_steps={"package": "missing", "manifest": "complete"},
    )
    seeded = Reconcile(seeded_port, Journal(journal_path)).run("op-pub", auth)
    assert seeded.status == "incomplete"

    # Reopen without resupply: facts stay incomplete, ReleaseRecord is partial.
    reopen_port = _reopen_port(seeded_port)
    reopened = Reconcile(reopen_port, Journal(journal_path)).run("op-pub", auth)
    assert reopened.status == "incomplete" and reopened.overall_complete is False
    blocked_record = release_record_from_reconcile(
        Journal(journal_path),
        "op-pub",
        version=VERSION,
        candidate_report=report,
        expected_project=PROJECT,
    )
    assert blocked_record.status == "partial" and blocked_record.status != "published"
    blocked_eval = evaluate_release(blocked_record)
    assert blocked_eval["classification"] != "release_published"
    assert "UNCONTAINED_REMEDIATION" in _blocking_codes(blocked_eval)
    assert "UNCONTAINED_REMEDIATION" in _prepare_exit(blocked_record)
    assert reopen_port.calls == []

    # Explicit trusted resupply completes facts; Release->Exit publishes/closes.
    resupply_port = _reopen_port(seeded_port)
    resupplied = Reconcile(resupply_port, Journal(journal_path)).run(
        "op-pub",
        auth,
        other_steps={"package": "complete", "manifest": "complete"},
    )
    assert resupplied.status == "complete" and resupplied.overall_complete is True
    published_record = release_record_from_reconcile(
        Journal(journal_path),
        "op-pub",
        version=VERSION,
        candidate_report=report,
        expected_project=PROJECT,
    )
    assert published_record.status == "published" and published_record.verified is True
    assert evaluate_release(published_record)["classification"] == "release_published"
    world = make_world(project=PROJECT, phase="P4", releases=(published_record,))
    engine = make_engine(world, authorized_user="alice")
    prepared = engine.PrepareExit("R5", 7, "P4", now=FIXED_NOW)
    blockers = {blocker.code for blocker in prepared.blockers}
    assert not blockers & {
        "RELEASE_UNKNOWN",
        "RELEASE_UNVERIFIED",
        "NO_FIRST_RELEASE_PROOF",
        "UNCONTAINED_REMEDIATION",
    }
    inspect = enter_closing(engine, prepared)
    closed = engine.EndRoadmap(
        prepared.exit_id,
        inspect.manifest_digest,
        close_decision(inspect.manifest_digest),
    )
    assert closed.closed is True
    assert resupply_port.calls == []

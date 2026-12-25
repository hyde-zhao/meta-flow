"""Terminal-state validation tests, including the R5-P2-T001 S2 status=passed
clue (both illegal and legal sides) and old heartbeat legal/illegal sides."""

from __future__ import annotations

import copy

from test_task_flow_support import (
    acquire,
    at,
    heartbeat_for,
    make_flow,
    make_task,
    review_and_accept,
    submit_ready,
    write,
)

from meta_flow.task_flow import (
    CloseRecord,
    HeartbeatRecord,
    validate_terminal_state,
)


def _closed_accepted_flow():
    flow = make_flow([make_task("t1")])
    submit_ready(
        flow,
        files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
        now=at(),
    )
    review_and_accept(flow, now=at(minutes=20))
    return flow


def test_legal_terminal_state_passes_without_warnings():
    flow = _closed_accepted_flow()
    validation = flow.validate_terminal_state(("A", "t1"), now=at(minutes=30))
    assert validation.ok is True
    assert validation.terminal is True
    assert validation.violations == ()
    assert validation.warnings == ()
    assert "review_pass:S1" in validation.checks or "review_pass:S2" in validation.checks
    assert "no_active_lease" in validation.checks
    assert "close_record_complete" in validation.checks
    task = flow.task("A", "t1")
    assert task.close.category == "accepted"
    assert task.stage_state("S1").status == "completed"
    assert task.stage_state("S2").status == "completed"
    assert task.stage_state("S2").verdict == "PASS"


def test_r5_p2_t001_clue_review_stage_status_passed_is_illegal_and_completed_is_legal():
    flow = _closed_accepted_flow()
    legal = flow.task("A", "t1")
    # legal side: review stage completed with verdict PASS
    ok_validation = validate_terminal_state(
        legal, authority=flow.authority, now=at(minutes=30)
    )
    assert ok_validation.ok is True
    assert ok_validation.violations == ()
    assert ok_validation.warnings == ()

    # illegal side: R5-P2-T001 S2 status=passed must be flagged
    illegal = copy.deepcopy(legal)
    illegal.stage_state("S2").status = "passed"
    bad = validate_terminal_state(
        illegal, authority=flow.authority, now=at(minutes=30)
    )
    assert bad.ok is False
    assert bad.terminal is True
    assert len(bad.violations) == 1
    violation = bad.violations[0]
    assert violation.code == "ILLEGAL_STAGE_STATUS"
    assert violation.rule == "stage_status_allowed"
    assert violation.target == "stage:S2"
    assert violation.stage_id == "S2"
    assert "passed" in violation.message
    assert "verdict" in violation.message
    assert bad.warnings == (violation.message,)
    # both sides via engine API as well
    flow.register(illegal, overwrite=True)
    engine_bad = flow.validate_terminal_state(("A", "t1"), now=at(minutes=30))
    assert engine_bad.ok is False
    assert any(v.code == "ILLEGAL_STAGE_STATUS" for v in engine_bad.violations)
    assert any("passed" in w for w in engine_bad.warnings)
    # legal with PASS_WITH_RISK is also accepted
    risk_legal = copy.deepcopy(legal)
    risk_legal.stage_state("S2").verdict = "PASS_WITH_RISK"
    risk_validation = validate_terminal_state(
        risk_legal, authority=flow.authority, now=at(minutes=30)
    )
    assert risk_validation.ok is True


def test_old_heartbeats_are_legal_but_current_heartbeat_and_active_lease_illegal():
    flow = _closed_accepted_flow()
    # legal side: old lease/heartbeat history does not trigger timeout
    old_hb = HeartbeatRecord(
        project="A",
        task_id="t1",
        stage="S1",
        round=0,
        owner="worker1",
        session_id="sess-old",
        fence=1,
        at=at(),
        state="working",
    )
    legal = flow.validate_terminal_state(
        ("A", "t1"), now=at(minutes=40), heartbeats=[old_hb]
    )
    assert legal.ok is True
    assert legal.violations == ()
    assert legal.warnings == ()
    assert len(legal.ignored_heartbeats) == 1
    assert legal.ignored_heartbeats[0].session_id == "sess-old"
    assert any(c.startswith("old_heartbeat_ignored:") for c in legal.checks)

    # illegal side: a current valid lease on a closed task is a conflict
    live_lease = acquire(
        flow,
        "A",
        "t1",
        stage="S1",
        round_no=0,
        owner="worker9",
        session_id="sess-9",
        now=at(minutes=41),
    )
    current_hb = heartbeat_for(live_lease, at_time=at(minutes=41))
    bad = flow.validate_terminal_state(
        ("A", "t1"), now=at(minutes=42), heartbeats=[current_hb]
    )
    assert bad.ok is False
    codes = {v.code for v in bad.violations}
    assert "ACTIVE_LEASE" in codes
    assert "ACTIVE_HEARTBEAT" in codes
    assert bad.active_lease_id == live_lease.lease_id
    assert bad.ignored_heartbeats == ()
    assert bad.warnings
    # old heartbeat alongside a current lease is still ignored, current lease still fails
    mixed = flow.validate_terminal_state(
        ("A", "t1"), now=at(minutes=42), heartbeats=[old_hb, current_hb]
    )
    assert mixed.ok is False
    assert len(mixed.ignored_heartbeats) == 1
    assert mixed.ignored_heartbeats[0].session_id == "sess-old"


def test_terminal_stage_verdict_and_non_terminal_stage_violations():
    flow = _closed_accepted_flow()
    legal = flow.task("A", "t1")
    # review stage not terminal in a closed task
    bad_stage = copy.deepcopy(legal)
    bad_stage.stage_state("S2").status = "ready"
    validation = validate_terminal_state(bad_stage, authority=flow.authority, now=at(minutes=30))
    codes = {v.code for v in validation.violations}
    assert "STAGE_NOT_TERMINAL" in codes
    # review completed but verdict NEEDS_REWORK on an accepted-closed task
    bad_verdict = copy.deepcopy(legal)
    bad_verdict.stage_state("S2").verdict = "NEEDS_REWORK"
    validation = validate_terminal_state(bad_verdict, authority=flow.authority, now=at(minutes=30))
    assert any(v.code == "CONFLICTING_REVIEW_VERDICT" for v in validation.violations)
    # review completed without verdict
    missing_verdict = copy.deepcopy(legal)
    missing_verdict.stage_state("S2").verdict = None
    validation = validate_terminal_state(missing_verdict, authority=flow.authority, now=at(minutes=30))
    assert any(v.code == "REVIEW_VERDICT_MISSING" for v in validation.violations)
    # open task is not terminal
    open_task = make_task("open1", with_review=False)
    validation = validate_terminal_state(open_task, now=at(minutes=30))
    assert validation.ok is False
    assert validation.terminal is False
    assert any(v.code == "NOT_TERMINAL" for v in validation.violations)


def test_close_record_and_result_consistency_violations():
    base = make_task("t1", with_review=False)
    base.stages[0].status = "completed"

    # closed without close record
    no_close = copy.deepcopy(base)
    no_close.open = False
    no_close.result = "accepted"
    validation = validate_terminal_state(no_close, now=at())
    assert validation.ok is False
    assert any(v.code == "CLOSED_WITHOUT_CLOSE_RECORD" for v in validation.violations)

    # open with close record
    open_with_close = copy.deepcopy(base)
    open_with_close.open = True
    open_with_close.close = CloseRecord(
        category="accepted",
        original_result="accepted",
        last_responsible="manager1",
    )
    validation = validate_terminal_state(open_with_close, now=at())
    assert any(v.code == "OPEN_WITH_CLOSE_RECORD" for v in validation.violations)

    # accepted without basis/evidence
    accepted_no_basis = copy.deepcopy(base)
    accepted_no_basis.open = False
    accepted_no_basis.result = "accepted"
    accepted_no_basis.result_basis = None
    accepted_no_basis.evidence_refs = ()
    accepted_no_basis.round_results = {0: "accepted"}
    accepted_no_basis.close = CloseRecord(
        category="accepted",
        original_result="accepted",
        last_responsible="manager1",
        closed_at=at(),
        revision=1,
    )
    validation = validate_terminal_state(accepted_no_basis, now=at())
    assert any(v.code == "ACCEPTED_WITHOUT_BASIS" for v in validation.violations)

    # final reject with remaining obligations
    final_reject = copy.deepcopy(base)
    final_reject.open = False
    final_reject.result = "rejected_final"
    final_reject.result_basis = "duplicate"
    final_reject.obligations = ("still owed",)
    final_reject.round_results = {0: "rejected_final"}
    final_reject.close = CloseRecord(
        category="final_rejected",
        original_result="rejected_final",
        last_responsible="manager1",
        confirmation_basis="duplicate",
        closed_at=at(),
        revision=1,
    )
    validation = validate_terminal_state(final_reject, now=at())
    assert any(v.code == "FINAL_REJECT_WITH_OBLIGATIONS" for v in validation.violations)

    # rework result while closed
    rework_closed = copy.deepcopy(base)
    rework_closed.open = False
    rework_closed.result = "rework"
    rework_closed.close = CloseRecord(
        category="final_rejected",
        original_result="rework",
        last_responsible="manager1",
    )
    validation = validate_terminal_state(rework_closed, now=at())
    assert any(v.code == "REWORK_CLOSED" for v in validation.violations)

    # transferred close missing successor edge
    transfer = copy.deepcopy(base)
    transfer.open = False
    transfer.result = "transferred"
    transfer.result_basis = "handover"
    transfer.round_results = {0: "transferred"}
    transfer.close = CloseRecord(
        category="transferred",
        original_result="transferred",
        last_responsible="manager1",
        closed_at=at(),
        revision=1,
    )
    validation = validate_terminal_state(transfer, now=at())
    assert any(v.code == "SUCCESSOR_EDGE_MISSING" for v in validation.violations)

    # transferred close referencing missing successor task
    transfer2 = copy.deepcopy(transfer)
    transfer2.close.successor = "missing"
    transfer2.successor = "missing"
    transfer2.successor_project = "A"
    validation = validate_terminal_state(transfer2, now=at(), tasks={("A", "t1"): transfer2})
    assert any(v.code == "SUCCESSOR_MISSING" for v in validation.violations)

    # abnormal close missing per-item confirmation
    abnormal = copy.deepcopy(base)
    abnormal.open = False
    abnormal.result = "abnormal_terminated"
    abnormal.result_basis = "terminated"
    abnormal.round_results = {0: "abnormal_terminated"}
    abnormal.close = CloseRecord(
        category="abnormal_user_confirmed",
        original_result="in_progress",
        last_responsible="manager1",
        confirmation_basis="user confirmed",
        confirmation_time=at(),
        confirmed_by="alice",
        closed_at=at(),
        revision=1,
        confirmation_records=(),
    )
    validation = validate_terminal_state(abnormal, now=at())
    assert any(v.code == "CONFIRMATION_MISSING" for v in validation.violations)

    # same-round conflicting results
    conflicting = copy.deepcopy(accepted_no_basis)
    conflicting.result_basis = "basis"
    conflicting.close.confirmation_basis = "basis"
    conflicting.round_results = {0: "rework"}
    validation = validate_terminal_state(conflicting, now=at())
    assert any(v.code == "SAME_ROUND_CONFLICTING_RESULTS" for v in validation.violations)

    # closed result while task is open
    open_terminal = copy.deepcopy(base)
    open_terminal.open = True
    open_terminal.result = "rejected_final"
    validation = validate_terminal_state(open_terminal, now=at())
    assert any(v.code == "CLOSED_RESULT_BUT_OPEN" for v in validation.violations)

"""Smoke tests for TaskFlow public API and happy path."""

from __future__ import annotations

from test_task_flow_support import (
    at,
    make_flow,
    make_task,
    manager,
    review_and_accept,
    reviewer,
    submit_ready,
    worker,
    write,
)

from meta_flow.task_flow import ResultKind


def test_public_api_happy_path_submit_review_accept_close():
    flow = make_flow([make_task("t1")])
    pre = flow.Preflight(("A", "t1"), "S1", actor=worker(), now=at())
    assert pre.actionable is True
    assert pre.owner == "worker"
    assert pre.blocking_reasons == ()

    receipt, lease = submit_ready(
        flow,
        files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
        now=at(),
    )
    assert receipt.operation == "Submit"
    assert receipt.open is True
    assert receipt.status == "submitted"
    assert receipt.result == ResultKind.SUBMITTED.value
    assert receipt.next_owner == "reviewer"
    assert receipt.next_action == "independent-review"
    assert receipt.submission is not None
    assert receipt.submission.files[0].path == "src/a/mod.py"
    assert flow.authority.current_lease(("A", "t1"), now=at()) is None

    review_receipt, accept_receipt = review_and_accept(flow)
    assert review_receipt.status == "review_passed"
    assert review_receipt.open is True
    assert review_receipt.next_owner == "manager"
    assert accept_receipt.status == "closed"
    assert accept_receipt.closed is True
    assert accept_receipt.open is False
    assert accept_receipt.result == ResultKind.ACCEPTED.value
    assert accept_receipt.close is not None
    assert accept_receipt.close.category == "accepted"

    task = flow.task("A", "t1")
    assert task.open is False
    assert task.close is not None
    assert task.result == ResultKind.ACCEPTED.value
    assert task.round_results[0] == "accepted"

    validation = flow.validate_terminal_state(("A", "t1"), now=at(minutes=45))
    assert validation.ok is True
    assert validation.violations == ()
    assert validation.warnings == ()
    assert "review_pass:S2" in validation.checks


def test_simple_task_without_review_stage_direct_manager_accept():
    task = make_task("t2", with_review=False, review_required=False)
    flow = make_flow([task])
    submit_ready(flow, task_id="t2", files=[write("src/a/lib.py", digest="d1", previous_digest="d0")])
    t = flow.task("A", "t2")
    receipt = flow.Resolve(
        t.rev,
        "accept",
        "accepted with verified evidence",
        task_key=("A", "t2"),
        actor=manager("A"),
        now=at(minutes=10),
    )
    assert receipt.closed is True
    assert receipt.close.category == "accepted"


def test_result_and_closure_are_separate_fields():
    flow = make_flow([make_task("t1")])
    submit_ready(flow, files=[write("src/a/x.py", digest="d1", previous_digest="d0")])
    task = flow.task("A", "t1")
    assert task.result == "submitted"
    assert task.open is True
    assert task.close is None
    # rejection pending rework: result=rework but still open
    receipt = flow.Resolve(
        task.rev,
        "rework",
        "needs another round",
        task_key=("A", "t1"),
        actor=reviewer(),
        now=at(minutes=10),
    )
    assert receipt.open is True
    assert receipt.result == "rework"
    assert receipt.closed is False
    task = flow.task("A", "t1")
    assert task.result == "rework"
    assert task.open is True
    assert task.close is None
    assert task.current_round == 1
    assert task.rework_count == 1
    assert receipt.lease is not None
    assert receipt.lease.round == 1

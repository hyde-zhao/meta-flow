"""Resolve tests: result/close separation, rework, escalation, rejection, transfer,
supersede (MFP-0156), conflicts and successor failure (core finding handover)."""

from __future__ import annotations

from test_task_flow_support import (
    acquire,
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
from test_task_flow_support import (
    evidence as ev_ref,
)

from meta_flow.task_flow import (
    CloseCategory,
    ResultKind,
    TaskFlowError,
)


def _expect_error(fn, code: str, rule: str | None = None):
    try:
        fn()
    except TaskFlowError as exc:
        assert exc.code == code, f"expected {code}, got {exc.code}: {exc}"
        if rule is not None:
            assert exc.rule == rule, f"expected rule {rule}, got {exc.rule}"
        return exc
    raise AssertionError(f"expected TaskFlowError {code}")


def test_accept_closes_with_result_and_close_events_in_same_transaction():
    flow = make_flow([make_task("t1")])
    submit_ready(
        flow,
        files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
        now=at(),
    )
    review, accept = review_and_accept(flow, now=at(minutes=20))
    assert review.status == "review_passed"
    assert accept.status == "closed"
    assert accept.closed is True
    assert accept.close is not None
    assert accept.close.category == CloseCategory.ACCEPTED.value
    assert accept.close.original_result == ResultKind.ACCEPTED.value
    assert accept.close.last_responsible == "manager1"
    assert accept.close.confirmation_basis
    assert accept.close.confirmation_time is not None
    assert accept.close.confirmed_by == "manager1"
    assert accept.close.evidence_refs == ("e1",)
    events = flow.events("A", "t1")
    kinds = [e["kind"] for e in events]
    assert kinds[-2:] == ["result_recorded", "task_closed"]
    assert list(accept.events)[-2:] == ["result_recorded", "task_closed"]
    task = flow.task("A", "t1")
    assert task.round_results[0] == "accepted"
    outcomes = flow.list_outcomes("A")
    assert len(outcomes) == 1
    assert outcomes[0].result == "accepted"
    assert outcomes[0].evidence_refs == ("e1",)
    assert accept.outcome is not None and accept.outcome["alias"] == outcomes[0].alias
    validation = flow.validate_terminal_state(("A", "t1"), now=at(minutes=40))
    assert validation.ok is True


def test_accept_requires_basis_submission_review_and_evidence():
    flow = make_flow([make_task("t1")])
    # no submission yet
    _expect_error(
        lambda: flow.Resolve(
            0,
            "accept",
            "basis",
            task_key=("A", "t1"),
            actor=manager("A"),
            now=at(),
        ),
        "CONFLICT",
        None,
    )
    submit_ready(flow, files=[write("src/a/x.py", digest="d1", previous_digest="d0")], now=at())
    task = flow.task("A", "t1")
    # review is required and not completed yet
    _expect_error(
        lambda: flow.Resolve(
            task.rev,
            "accept",
            "basis",
            task_key=("A", "t1"),
            actor=manager("A"),
            now=at(minutes=1),
        ),
        "CONFLICT",
        "review_required_complete",
    )
    # reviewer must be independent (no self review)
    _expect_error(
        lambda: flow.Resolve(
            task.rev,
            "review_pass",
            "self review",
            task_key=("A", "t1"),
            actor=worker("A", "worker1", "sess-w1"),
            now=at(minutes=1),
        ),
        "DENIED",
        "review_independent_owner",
    )
    review = flow.Resolve(
        task.rev,
        "PASS",
        "independent review passed",
        task_key=("A", "t1"),
        actor=reviewer(),
        now=at(minutes=2),
    )
    assert review.next_owner == "manager"
    task = flow.task("A", "t1")
    # acceptance without basis is CONFLICT (accepted without basis)
    exc = _expect_error(
        lambda: flow.Resolve(
            task.rev,
            "accept",
            None,
            task_key=("A", "t1"),
            actor=manager("A"),
            now=at(minutes=3),
        ),
        "CONFLICT",
        "accepted_without_basis",
    )
    assert exc.target == "t1"
    assert flow.task("A", "t1").open is True


def test_reviewer_independence_requires_different_owner_and_new_session():
    flow = make_flow([make_task("t1")])
    submit_ready(flow, files=[write("src/a/x.py", digest="d1", previous_digest="d0")], now=at())
    task = flow.task("A", "t1")
    # same owner as implementer
    _expect_error(
        lambda: flow.Resolve(
            task.rev,
            "review_pass",
            "self",
            task_key=("A", "t1"),
            actor=reviewer(subject="worker1", session_id="sess-r-new"),
            now=at(minutes=1),
        ),
        "DENIED",
        "review_independent_owner",
    )
    # same session as implementer (/clear is not a new session)
    _expect_error(
        lambda: flow.Resolve(
            task.rev,
            "review_pass",
            "same session",
            task_key=("A", "t1"),
            actor=reviewer(subject="rev2", session_id="sess-w1"),
            now=at(minutes=1),
        ),
        "DENIED",
        "review_independent_session",
    )
    # manager review mode requires manager role
    task_manager = make_task("t2")
    task_manager.review_mode = "manager"
    flow.register(task_manager)
    submit_ready(flow, task_id="t2", files=[write("src/a/y.py", digest="d1", previous_digest="d0")], now=at())
    t2 = flow.task("A", "t2")
    _expect_error(
        lambda: flow.Resolve(
            t2.rev,
            "review_pass",
            "worker not allowed in manager mode",
            task_key=("A", "t2"),
            actor=reviewer(),
            now=at(minutes=1),
        ),
        "DENIED",
        "review_role",
    )
    ok = flow.Resolve(
        t2.rev,
        "review_pass",
        "manager review passed",
        task_key=("A", "t2"),
        actor=manager("A"),
        now=at(minutes=2),
    )
    assert ok.status == "review_passed"


def test_accepted_with_remaining_obligations_stays_open_then_manager_close_check():
    flow = make_flow([make_task("t1")])
    submit_ready(flow, files=[write("src/a/x.py", digest="d1", previous_digest="d0")], now=at())
    task = flow.task("A", "t1")
    flow.Resolve(task.rev, "PASS", "review ok", task_key=("A", "t1"), actor=reviewer(), now=at(minutes=1))
    task = flow.task("A", "t1")
    accepted = flow.Resolve(
        task.rev,
        "accept",
        "accepted with a remaining operating task",
        remaining=["migrate old data"],
        task_key=("A", "t1"),
        actor=manager("A"),
        now=at(minutes=2),
    )
    assert accepted.open is True
    assert accepted.closed is False
    assert accepted.status == "accepted_pending_close"
    assert accepted.result == ResultKind.ACCEPTED.value
    stored = flow.task("A", "t1")
    assert stored.open is True
    assert stored.result == "accepted"
    assert stored.close is None
    assert stored.obligations == ("migrate old data",)
    assert stored.round_results[0] == "accepted"
    assert stored.next_action == "complete-remaining-obligations-and-close-check"
    validation = flow.validate_terminal_state(("A", "t1"), now=at(minutes=3))
    assert validation.ok is False
    assert any(v.code == "NOT_TERMINAL" for v in validation.violations)
    # without explicit completion, obligations keep it open
    still_open = flow.Resolve(
        stored.rev,
        "accept",
        "close check",
        task_key=("A", "t1"),
        actor=manager("A"),
        now=at(minutes=4),
    )
    assert still_open.open is True
    # Manager completes the remaining obligations and closes
    stored = flow.task("A", "t1")
    closed = flow.Resolve(
        stored.rev,
        "accept",
        "close check: remaining done",
        clear_obligations=True,
        task_key=("A", "t1"),
        actor=manager("A"),
        now=at(minutes=5),
    )
    assert closed.closed is True
    assert closed.close.category == "accepted"
    assert flow.validate_terminal_state(("A", "t1"), now=at(minutes=6)).ok is True


def test_mfp0152_reject_pending_rework_stays_open_and_rework_cycle_completes():
    flow = make_flow([make_task("t1")])
    first, _ = submit_ready(
        flow,
        files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
        now=at(),
    )
    task = flow.task("A", "t1")
    # Manager rejects pending rework (single task: not accepted terminal)
    rework = flow.Resolve(
        task.rev,
        "rework",
        "coverage of negative matrix missing",
        remaining=["add negative matrix tests"],
        task_key=("A", "t1"),
        actor=manager("A"),
        new_session_id="sess-w2",
        now=at(minutes=1),
    )
    assert rework.open is True
    assert rework.closed is False
    assert rework.status == "rework"
    assert rework.result == ResultKind.REWORK.value
    assert rework.lease is not None
    assert rework.lease.round == 1
    stored = flow.task("A", "t1")
    assert stored.open is True
    assert stored.result == "rework"
    assert stored.close is None
    assert stored.current_round == 1
    assert stored.rework_count == 1
    assert stored.rejection_reason == "coverage of negative matrix missing"
    assert stored.obligations == ("add negative matrix tests",)
    assert stored.submissions[0].rejected_round is True
    assert stored.submissions[0].rejected_reason == "coverage of negative matrix missing"
    assert stored.submissions[0].withdrawn is False
    # rework round submission and acceptance
    second = flow.Submit(
        rework.lease,
        stored.rev,
        [],
        [ev_ref("e2", "d2", 20)],
        files=[write("src/a/mod.py", digest="d2", previous_digest="d1")],
        request_id="resubmit-1",
        actor=worker("A", "worker1", "sess-w2"),
        now=at(minutes=2),
    )
    assert second.status == "submitted"
    task2 = flow.task("A", "t1")
    review = flow.Resolve(
        task2.rev,
        "PASS",
        "review round 1 passed",
        task_key=("A", "t1"),
        actor=reviewer(subject="rev2", session_id="sess-r2"),
        now=at(minutes=3),
    )
    assert review.status == "review_passed"
    task3 = flow.task("A", "t1")
    accept = flow.Resolve(
        task3.rev,
        "accept",
        "accepted after rework",
        clear_obligations=True,
        task_key=("A", "t1"),
        actor=manager("A"),
        now=at(minutes=4),
    )
    assert accept.closed is True
    assert accept.close.category == "accepted"
    assert len(flow.task("A", "t1").submissions) == 2
    assert flow.validate_terminal_state(("A", "t1"), now=at(minutes=5)).ok is True


def test_third_rework_escalates_and_stops_automatic_loop():
    flow = make_flow([make_task("t1")])
    first, _ = submit_ready(
        flow,
        files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
        now=at(),
    )

    def reject_round(round_owner_session: str, round_no: int):
        t = flow.task("A", "t1")
        return flow.Resolve(
            t.rev,
            "rework",
            f"round {round_no} needs work",
            remaining=[f"fix-{round_no}"],
            task_key=("A", "t1"),
            actor=manager("A"),
            new_session_id=round_owner_session,
            now=at(minutes=round_no + 1),
        )

    def resubmit(receipt, round_owner_session: str, digest: str):
        t = flow.task("A", "t1")
        return flow.Submit(
            receipt.lease,
            t.rev,
            [],
            [ev_ref(f"e{round_owner_session}", digest, 5)],
            files=[write("src/a/mod.py", digest=digest, previous_digest="d0")],
            actor=worker("A", "worker1", round_owner_session),
            now=at(minutes=0, hours=1),
        )

    r1 = reject_round("sess-w2", 0)
    assert r1.escalated is False
    assert r1.lease is not None and r1.lease.round == 1
    assert r1.details["rework_count"] == 1
    resubmit(r1, "sess-w2", "d2")
    r2 = reject_round("sess-w3", 1)
    assert r2.escalated is False
    assert r2.lease is not None and r2.lease.round == 2
    assert r2.details["rework_count"] == 2
    resubmit(r2, "sess-w3", "d3")
    r3 = reject_round("sess-w4", 2)
    assert r3.escalated is True
    assert r3.success_escalated is True
    assert r3.open is True
    assert r3.status == "escalated"
    assert r3.result == ResultKind.ESCALATED.value
    assert r3.next_owner == "manager"
    assert r3.next_action == "manager-decision"
    assert r3.lease is None
    stored = flow.task("A", "t1")
    assert stored.result == "escalated"
    assert stored.open is True
    assert stored.owner == "manager"
    assert stored.rework_count == 2
    assert stored.current_round == 2
    assert stored.current_lease is None
    kinds = [e["kind"] for e in flow.events("A", "t1")]
    assert kinds[-2:] == ["result_recorded", "escalated_to_manager"]
    # automatic loop stopped: reviewer cannot continue, worker preflight blocked
    _expect_error(
        lambda: flow.Resolve(
            stored.rev,
            "rework",
            "reviewer tries again",
            task_key=("A", "t1"),
            actor=reviewer(),
            now=at(minutes=9),
        ),
        "DENIED",
        "escalation_manager_only",
    )
    pre = flow.Preflight(("A", "t1"), "S1", [], [], now=at(minutes=9))
    assert any(r.rule == "third_rework_escalation" for r in pre.blocking_reasons)
    # Manager must explicitly decide before another round
    _expect_error(
        lambda: flow.Resolve(
            stored.rev,
            "rework",
            "manager retries without explicit override",
            task_key=("A", "t1"),
            actor=manager("A"),
            now=at(minutes=9),
        ),
        "CONFLICT",
        "escalation_manager_decision",
    )
    # final rejection with remaining obligations is refused
    _expect_error(
        lambda: flow.Resolve(
            stored.rev,
            "final_reject",
            "formal disposition: duplicate of verified issue",
            formal_disposition=True,
            task_key=("A", "t1"),
            actor=manager("A"),
            now=at(minutes=10),
        ),
        "CONFLICT",
        "final_reject_no_obligation",
    )
    # Manager can finally reject with a formal disposition after clearing obligations
    closed = flow.Resolve(
        stored.rev,
        "final_reject",
        "formal disposition: duplicate of verified issue",
        formal_disposition=True,
        clear_obligations=True,
        task_key=("A", "t1"),
        actor=manager("A"),
        now=at(minutes=10),
    )
    assert closed.closed is True
    assert closed.close.category == "final_rejected"


def test_new_requirements_are_not_stuffed_into_rework():
    flow = make_flow([make_task("t1")])
    submit_ready(flow, files=[write("src/a/mod.py", digest="d1", previous_digest="d0")], now=at())
    task = flow.task("A", "t1")
    exc = _expect_error(
        lambda: flow.Resolve(
            task.rev,
            "rework",
            "add extra new feature",
            new_requirements=["new dashboard feature"],
            task_key=("A", "t1"),
            actor=manager("A"),
            now=at(minutes=1),
        ),
        "CONFLICT",
        "rework_scope_unchanged",
    )
    assert exc.details["new_requirements"] == ["new dashboard feature"]
    assert flow.task("A", "t1").rev == task.rev
    assert flow.task("A", "t1").current_round == 0


def test_final_reject_requires_formal_disposition_and_no_obligations():
    flow = make_flow([make_task("t1", with_review=False)])
    submit_ready(flow, files=[write("src/a/x.py", digest="d1", previous_digest="d0")], now=at())
    task = flow.task("A", "t1")
    _expect_error(
        lambda: flow.Resolve(
            task.rev,
            "final_reject",
            "duplicate proposal verified",
            formal_disposition=False,
            task_key=("A", "t1"),
            actor=manager("A"),
            now=at(minutes=1),
        ),
        "CONFLICT",
        "formal_disposition_required",
    )
    _expect_error(
        lambda: flow.Resolve(
            task.rev,
            "final_reject",
            "some duplicate",
            formal_disposition=True,
            remaining=["still owe delivery"],
            task_key=("A", "t1"),
            actor=manager("A"),
            now=at(minutes=1),
        ),
        "CONFLICT",
        "final_reject_no_obligation",
    )
    _expect_error(
        lambda: flow.Resolve(
            task.rev,
            "final_reject",
            "some duplicate",
            formal_disposition=True,
            has_obligation=True,
            task_key=("A", "t1"),
            actor=manager("A"),
            now=at(minutes=1),
        ),
        "CONFLICT",
        "final_reject_no_obligation",
    )
    receipt = flow.Resolve(
        task.rev,
        "final_reject",
        "verified duplicate proposal; no commitment abandoned",
        formal_disposition=True,
        task_key=("A", "t1"),
        actor=manager("A"),
        now=at(minutes=2),
    )
    assert receipt.closed is True
    assert receipt.result == ResultKind.REJECTED_FINAL.value
    assert receipt.close.category == "final_rejected"
    stored = flow.task("A", "t1")
    assert stored.open is False
    assert stored.result == "rejected_final"
    assert stored.close.confirmation_basis == "verified duplicate proposal; no commitment abandoned"
    assert flow.list_outcomes("A") == []
    validation = flow.validate_terminal_state(("A", "t1"), now=at(minutes=3))
    assert validation.ok is True


def _transfer_setup():
    source = make_task(
        "t1",
        with_review=False,
        allowed_paths=("src/a/**", "tests/**"),
        scope_paths=("src/a/**", "tests/**"),
    )
    successor = make_task(
        "t2",
        with_review=False,
        title="Successor task",
        allowed_paths=("src/a/**", "tests/**"),
        scope_paths=("src/a/**", "tests/**"),
    )
    flow = make_flow([source, successor])
    return flow


def test_transfer_locks_both_revisions_records_edge_and_closes_source_normally():
    flow = _transfer_setup()
    source = flow.task("A", "t1")
    successor = flow.task("A", "t2")
    receipt = flow.Resolve(
        source.rev,
        "transfer",
        "hand over remaining delivery",
        remaining=["finish module A"],
        successor_key=("A", "t2"),
        successor_rev=successor.rev,
        recipient="worker2",
        recipient_confirmed=True,
        recipient_authorized=True,
        recipient_confirmation="worker2 确认接责",
        scope_complete=True,
        task_key=("A", "t1"),
        actor=manager("A"),
        now=at(minutes=5),
    )
    assert receipt.closed is True
    assert receipt.status == "transferred"
    assert receipt.result == ResultKind.TRANSFERRED.value
    assert receipt.close.category == "transferred"
    assert receipt.close.successor == "t2"
    assert receipt.close.last_responsible == "manager1"
    assert receipt.close.confirmed_by == "worker2"
    assert receipt.close.confirmation_basis == "worker2 确认接责"
    edge_id = receipt.details["edge_id"]
    assert receipt.close.successor_edge_id == edge_id
    assert receipt.next_owner == "worker2"
    assert receipt.successor == "t2"
    assert receipt.successor_rev == 1
    src = flow.task("A", "t1")
    dst = flow.task("A", "t2")
    assert src.open is False
    assert src.close is not None
    assert src.successor == "t2"
    assert src.obligations == ()
    assert len(src.responsibility_edges) == 1
    assert src.responsibility_edges[0].edge_id == edge_id
    assert dst.open is True
    assert dst.rev == 1
    assert dst.owner == "worker2"
    assert dst.obligations == ("finish module A",)
    assert dst.scope_paths == ("src/a/**", "tests/**")
    assert len(dst.responsibility_edges) == 1
    assert dst.responsibility_edges[0].source_task == "t1"
    # both locked in same transaction: events exist on both tasks
    kinds_src = [e["kind"] for e in flow.events("A", "t1")]
    kinds_dst = [e["kind"] for e in flow.events("A", "t2")]
    assert kinds_src[-2:] == ["result_recorded", "task_closed"]
    assert kinds_dst[-1] == "responsibility_transferred_in"
    validation = flow.validate_terminal_state(("A", "t1"), now=at(minutes=6))
    assert validation.ok is True


def test_transfer_invalid_successor_keeps_source_open_and_unchanged():
    def attempt(**overrides):
        flow = _transfer_setup()
        source = flow.task("A", "t1")
        successor = flow.task("A", "t2")
        kwargs = dict(
            task_rev=source.rev,
            result="transfer",
            basis="handover",
            remaining=[],
            successor_key=("A", "t2"),
            successor_rev=successor.rev,
            recipient="worker2",
            recipient_confirmed=True,
            recipient_authorized=True,
            recipient_confirmation="accepted",
            scope_complete=True,
            task_key=("A", "t1"),
            actor=manager("A"),
            now=at(minutes=5),
        )
        kwargs.update(overrides)
        return flow, kwargs

    flow, kwargs = attempt(successor_key=("A", "t1"))
    _expect_error(lambda: flow.Resolve(**kwargs), "CONFLICT", "successor_differs")
    assert flow.task("A", "t1").open is True
    assert flow.task("A", "t1").rev == 0

    flow, kwargs = attempt(successor_key=("A", "missing"))
    _expect_error(lambda: flow.Resolve(**kwargs), "CONFLICT", None)
    assert flow.task("A", "t1").open is True

    flow, kwargs = attempt()
    # close successor by final reject
    succ = flow.task("A", "t2")
    flow.Resolve(
        succ.rev,
        "final_reject",
        "duplicate",
        formal_disposition=True,
        task_key=("A", "t2"),
        actor=manager("A"),
        now=at(minutes=1),
    )
    kwargs["successor_rev"] = 1
    _expect_error(lambda: flow.Resolve(**kwargs), "CONFLICT", "successor_open")
    assert flow.task("A", "t1").open is True

    flow, kwargs = attempt(recipient_authorized=False)
    _expect_error(lambda: flow.Resolve(**kwargs), "CONFLICT", "recipient_authorized")
    assert flow.task("A", "t1").open is True

    flow, kwargs = attempt(recipient_confirmed=False)
    _expect_error(lambda: flow.Resolve(**kwargs), "CONFLICT", "recipient_confirmed")
    assert flow.task("A", "t1").open is True

    flow, kwargs = attempt(recipient_confirmation="")
    _expect_error(lambda: flow.Resolve(**kwargs), "CONFLICT", "recipient_confirmation_basis")
    assert flow.task("A", "t1").open is True

    flow, kwargs = attempt(scope_complete=False)
    _expect_error(lambda: flow.Resolve(**kwargs), "CONFLICT", "transfer_scope_complete")
    assert flow.task("A", "t1").open is True

    flow, kwargs = attempt(successor_rev=9)
    _expect_error(lambda: flow.Resolve(**kwargs), "STALE", "expected_successor_revision")
    assert flow.task("A", "t1").open is True

    flow, kwargs = attempt(successor_rev=None)
    _expect_error(lambda: flow.Resolve(**kwargs), "CONFLICT", "transfer_locks_both_revisions")
    assert flow.task("A", "t1").open is True

    # cycle: successor already points back to source
    flow = _transfer_setup()
    succ = flow.task("A", "t2")
    succ.successor = "t1"
    succ.successor_project = "A"
    flow.register(succ, overwrite=True)
    source = flow.task("A", "t1")
    _expect_error(
        lambda: flow.Resolve(
            source.rev,
            "transfer",
            "handover",
            successor_key=("A", "t2"),
            successor_rev=0,
            recipient="worker2",
            recipient_confirmed=True,
            recipient_authorized=True,
            recipient_confirmation="accepted",
            scope_complete=True,
            task_key=("A", "t1"),
            actor=manager("A"),
            now=at(minutes=5),
        ),
        "CONFLICT",
        "successor_acyclic",
    )
    assert flow.task("A", "t1").open is True

    # incomplete successor scope
    flow = make_flow(
        [
            make_task("t1", with_review=False, scope_paths=("src/a/**", "src/b/**")),
            make_task("t2", with_review=False, scope_paths=("src/a/**",)),
        ]
    )
    source = flow.task("A", "t1")
    _expect_error(
        lambda: flow.Resolve(
            source.rev,
            "transfer",
            "handover",
            successor_key=("A", "t2"),
            successor_rev=0,
            recipient="worker2",
            recipient_confirmed=True,
            recipient_authorized=True,
            recipient_confirmation="accepted",
            scope_complete=True,
            task_key=("A", "t1"),
            actor=manager("A"),
            now=at(minutes=5),
        ),
        "CONFLICT",
        "transfer_scope_complete",
    )
    assert flow.task("A", "t1").open is True

    # active lease blocks closing transfer
    flow = _transfer_setup()
    acquire(flow, "A", "t1", now=at())
    source = flow.task("A", "t1")
    _expect_error(
        lambda: flow.Resolve(
            source.rev,
            "transfer",
            "handover",
            successor_key=("A", "t2"),
            successor_rev=0,
            recipient="worker2",
            recipient_confirmed=True,
            recipient_authorized=True,
            recipient_confirmation="accepted",
            scope_complete=True,
            task_key=("A", "t1"),
            actor=manager("A"),
            now=at(minutes=5),
        ),
        "CONFLICT",
        "close_with_active_lease",
    )
    assert flow.task("A", "t1").open is True


def test_supersede_verified_replacement_closes_and_unverified_stays_open():
    flow = make_flow(
        [
            make_task("old1", with_review=False, title="Replaced card"),
            make_task("new1", with_review=False, title="Replacement"),
        ]
    )
    # unverified replacement is refused and keeps the source open (exit blocker)
    source = flow.task("A", "old1")
    _expect_error(
        lambda: flow.Resolve(
            source.rev,
            "supersede",
            "assumed replaced",
            replacement_verified=False,
            successor_key=("A", "new1"),
            successor_rev=0,
            task_key=("A", "old1"),
            actor=manager("A"),
            now=at(minutes=1),
        ),
        "CONFLICT",
        "replacement_unverified",
    )
    assert flow.task("A", "old1").open is True
    assert flow.task("A", "old1").result != "superseded"

    # verified replacement closes normally with successor edge and keeps chain
    source = flow.task("A", "old1")
    receipt = flow.Resolve(
        source.rev,
        "supersede",
        "T079 verified replacement by T091",
        replacement_verified=True,
        verification_basis="T091 covers T079 acceptance",
        successor_key=("A", "new1"),
        successor_rev=0,
        task_key=("A", "old1"),
        actor=manager("A"),
        now=at(minutes=2),
    )
    assert receipt.closed is True
    assert receipt.status == "superseded"
    assert receipt.close.category == "superseded"
    assert receipt.close.successor == "new1"
    assert receipt.close.confirmation_basis == "T091 covers T079 acceptance"
    assert receipt.successor == "new1"
    old = flow.task("A", "old1")
    new = flow.task("A", "new1")
    assert old.open is False
    assert old.result == "superseded"
    assert old.superseded_by == "A:new1"
    assert old.successor == "new1"
    assert len(old.responsibility_edges) == 1
    # successor stays open; reference edge recorded on it
    assert new.open is True
    assert new.responsibility_edges[0].source_task == "old1"
    validation = flow.validate_terminal_state(("A", "old1"), now=at(minutes=3))
    assert validation.ok is True


def test_close_conflicts_stage_round_same_round_and_accepted_without_basis():
    flow = make_flow([make_task("t1", with_review=False)])
    submit_ready(flow, files=[write("src/a/x.py", digest="d1", previous_digest="d0")], now=at())
    task = flow.task("A", "t1")
    # stage mismatch: task is still S1; pass unknown stage
    _expect_error(
        lambda: flow.Resolve(
            task.rev,
            "accept",
            "basis",
            task_key=("A", "t1"),
            actor=manager("A"),
            stage="S99",
            now=at(minutes=1),
        ),
        "CONFLICT",
        "stage_mismatch",
    )
    _expect_error(
        lambda: flow.Resolve(
            task.rev,
            "accept",
            "basis",
            task_key=("A", "t1"),
            actor=manager("A"),
            round_no=7,
            now=at(minutes=1),
        ),
        "CONFLICT",
        "round_mismatch",
    )
    # accepted but remaining -> open accepted pending close
    accepted = flow.Resolve(
        task.rev,
        "accept",
        "basis",
        remaining=["one more"],
        task_key=("A", "t1"),
        actor=manager("A"),
        now=at(minutes=2),
    )
    assert accepted.open is True
    stored = flow.task("A", "t1")
    # same-round mutually exclusive result: rework after accepted pending close
    _expect_error(
        lambda: flow.Resolve(
            stored.rev,
            "rework",
            "reject pending after accept",
            task_key=("A", "t1"),
            actor=manager("A"),
            now=at(minutes=3),
        ),
        "CONFLICT",
        "same_round_conflicting_results",
    )
    assert flow.task("A", "t1").result == "accepted"
    # accepted task state with no basis & no evidence cannot close
    broken = make_task("t3", with_review=False)
    broken.result = "accepted"
    broken.result_basis = None
    broken.stage = "S1"
    broken.round_results = {0: "accepted"}
    broken.review_required = False
    flow.register(broken)
    _expect_error(
        lambda: flow.Resolve(
            broken.rev,
            "accept",
            None,
            task_key=("A", "t3"),
            actor=manager("A"),
            now=at(minutes=4),
        ),
        "CONFLICT",
        "accepted_without_basis",
    )


def test_accepted_close_with_active_lease_is_conflict():
    flow = make_flow([make_task("t1")])
    submit_ready(flow, files=[write("src/a/x.py", digest="d1", previous_digest="d0")], now=at())
    task = flow.task("A", "t1")
    flow.Resolve(task.rev, "PASS", "review ok", task_key=("A", "t1"), actor=reviewer(), now=at(minutes=1))
    # simulate a lingering current lease on the task
    acquire(flow, "A", "t1", stage="S2", round_no=0, owner="worker9", session_id="sess-9", now=at(minutes=2))
    task = flow.task("A", "t1")
    _expect_error(
        lambda: flow.Resolve(
            task.rev,
            "accept",
            "basis",
            task_key=("A", "t1"),
            actor=manager("A"),
            now=at(minutes=3),
        ),
        "CONFLICT",
        "close_with_active_lease",
    )
    assert flow.task("A", "t1").open is True


def test_successor_failure_prefers_open_successor_blocked_and_remedy_is_unique():
    # path 1: successor still open -> mark blocked, original close irreversible
    flow = _transfer_setup()
    source = flow.task("A", "t1")
    transferred = flow.Resolve(
        source.rev,
        "transfer",
        "handover",
        remaining=["finish module A"],
        successor_key=("A", "t2"),
        successor_rev=0,
        recipient="worker2",
        recipient_confirmed=True,
        recipient_authorized=True,
        recipient_confirmation="accepted",
        scope_complete=True,
        task_key=("A", "t1"),
        actor=manager("A"),
        now=at(minutes=5),
    )
    assert transferred.closed is True
    blocked = flow.RecordSuccessorFailure(
        ("A", "t1"),
        ("A", "t2"),
        "successor lost its input",
        actor=manager("A"),
        request_id="fail-1",
        now=at(minutes=6),
    )
    assert blocked.status == "successor_blocked"
    assert blocked.open is False
    assert blocked.next_owner == "worker2"
    assert blocked.next_action == "resolve-blocked-successor"
    assert blocked.remedy is None
    src = flow.task("A", "t1")
    dst = flow.task("A", "t2")
    assert src.open is False
    assert src.close is not None and src.close.category == "transferred"
    assert src.successor_failures
    assert dst.open is True
    assert dst.next_action == "blocked-successor-failure"
    # old session cannot reopen / reaccept closed source
    _expect_error(
        lambda: flow.Resolve(
            src.rev,
            "accept",
            "reopen closed source",
            task_key=("A", "t1"),
            actor=manager("A"),
            now=at(minutes=7),
        ),
        "TASK_CLOSED",
        "closed_rejects_commands",
    )

    # path 2: successor lost / closed -> unique remedy item per edge to Manager
    flow2 = _transfer_setup()
    s2 = flow2.task("A", "t1")
    flow2.Resolve(
        s2.rev,
        "transfer",
        "handover",
        remaining=["finish module A"],
        successor_key=("A", "t2"),
        successor_rev=0,
        recipient="worker2",
        recipient_confirmed=True,
        recipient_authorized=True,
        recipient_confirmation="accepted",
        scope_complete=True,
        task_key=("A", "t1"),
        actor=manager("A"),
        now=at(minutes=5),
    )
    # successor effectively lost: close it first
    t2 = flow2.task("A", "t2")
    flow2.Resolve(
        t2.rev,
        "final_reject",
        "duplicate",
        formal_disposition=True,
        clear_obligations=True,
        task_key=("A", "t2"),
        actor=manager("A"),
        now=at(minutes=6),
    )
    remedy_receipt = flow2.RecordSuccessorFailure(
        ("A", "t1"),
        ("A", "t2"),
        "successor closed unexpectedly",
        actor=manager("A"),
        request_id="fail-2",
        now=at(minutes=7),
    )
    assert remedy_receipt.status == "remedy_created"
    assert remedy_receipt.remedy is not None
    remedy_id = remedy_receipt.remedy["remedy_id"]
    assert remedy_receipt.next_owner == "manager"
    assert remedy_receipt.next_action == "manager-remedy"
    assert remedy_receipt.open is False
    assert remedy_receipt.details["old_source_reopen_allowed"] is False
    src2 = flow2.task("A", "t1")
    assert src2.open is False
    assert src2.close is not None
    assert len(src2.remedy_items) == 1
    assert src2.remedy_items[0].remedy_id == remedy_id
    assert src2.remedy_items[0].owner == "manager"
    assert "承接失败" in src2.remedy_items[0].warning
    # repeat failure on the same edge reuses the unique remedy (no duplicate)
    again = flow2.RecordSuccessorFailure(
        ("A", "t1"),
        ("A", "t2"),
        "successor closed unexpectedly",
        actor=manager("A"),
        now=at(minutes=8),
    )
    assert again.status == "remedy_reused"
    assert again.remedy["remedy_id"] == remedy_id
    assert len(flow2.task("A", "t1").remedy_items) == 1
    # original chain and warning retained on source
    kinds = [e["kind"] for e in flow2.events("A", "t1")]
    assert "successor_failure_recorded" in kinds
    assert "remedy_created" in kinds
    # old source cannot be reopened through business commands
    _expect_error(
        lambda: flow2.Resolve(
            flow2.task("A", "t1").rev,
            "rework",
            "old session tries to reopen",
            task_key=("A", "t1"),
            actor=manager("A"),
            now=at(minutes=9),
        ),
        "TASK_CLOSED",
        "closed_rejects_commands",
    )


def test_review_opinion_does_not_issue_execution_lease():
    flow = make_flow([make_task("t1")])
    submit_ready(flow, files=[write("src/a/x.py", digest="d1", previous_digest="d0")])
    task = flow.task("A", "t1")
    opts = dict(task_key=task.key(), actor=reviewer(), now=at(minutes=1))
    _expect_error(lambda: flow.Resolve(task.rev, "rework", "fix", **opts), "DENIED", "rework_role")
    record = flow.Resolve(task.rev, "NEEDS_REWORK", "missing input", **opts)
    assert record.lease is None and record.next_owner == "manager" and record.open
    stored = flow.task("A", "t1")
    assert stored.current_round == 0 and stored.current_lease is None
    assert stored.current_submission().rejected_reason == "missing input"
    _expect_error(lambda: flow.Resolve(stored.rev, "PASS", "changed", **opts),
                  "CONFLICT", "review_single_result")
    new = flow.Resolve(stored.rev, "rework", "review confirmed", task_key=task.key(),
                       actor=manager("A"), new_session_id="next", now=at(minutes=2))
    assert new.lease.round == 1
    assert flow.task("A", "t1").submissions[0].rejected_reason == "missing input"

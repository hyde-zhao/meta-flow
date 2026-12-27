"""Submit / Withdraw tests: idempotency, lease/session/heartbeat, ownership, atomicity."""

from __future__ import annotations

from datetime import timedelta

from test_task_flow_support import (
    acquire,
    at,
    heartbeat_for,
    input_item,
    make_flow,
    make_task,
    manager,
    reviewer,
    submit_ready,
    worker,
    write,
)
from test_task_flow_support import (
    evidence as ev,
)

from meta_flow.task_flow import (
    HeartbeatRecord,
    ReferenceLeaseAuthority,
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


def test_submit_freezes_scope_files_evidence_and_returns_lease():
    flow = make_flow([make_task("t1")])
    lease = acquire(flow, now=at())
    task = flow.task("A", "t1")
    receipt = flow.Submit(
        lease,
        task.rev,
        inputs=[input_item("fixture-1", read_path="tests/fixtures/a.json")],
        evidence=[ev("e1", "d1", 10)],
        files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
        request_id="req-submit-1",
        actor=worker("A", "worker1", "sess-w1"),
        now=at(),
    )
    assert receipt.open is True
    assert receipt.result == "submitted"
    assert receipt.status == "submitted"
    assert receipt.next_owner == "reviewer"
    assert receipt.next_action == "independent-review"
    sub = receipt.submission
    assert sub is not None
    assert sub.owner == "worker1"
    assert sub.round == 0
    assert sub.stage == "S1"
    assert sub.revision_before == 0
    assert sub.revision == 1
    assert sub.scope_digest
    assert [f.path for f in sub.files] == ["src/a/mod.py"]
    assert sub.files[0].digest == "d1"
    assert [e.evidence_id for e in sub.evidence] == ["e1"]
    assert sub.inputs == ("fixture-1",)
    assert sub.request_id == "req-submit-1"
    assert flow.authority.history()[-1].revoked is True
    assert flow.authority.current_lease(("A", "t1"), now=at()) is None
    assert flow.task("A", "t1").rev == 1
    kinds = [e["kind"] for e in flow.events("A", "t1")]
    assert kinds == ["submission_recorded", "lease_returned", "stage_advanced"]


def test_submit_duplicate_returns_original_receipt_and_single_event_set():
    flow = make_flow([make_task("t1")])
    lease = acquire(flow, now=at())
    task = flow.task("A", "t1")
    kwargs = dict(
        inputs=[],
        evidence=[ev("e1", "d1", 10)],
        files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
        actor=worker("A", "worker1", "sess-w1"),
        now=at(),
    )
    first = flow.Submit(lease, task.rev, request_id="req-1", **kwargs)
    # replay with same request id
    replay = flow.Submit(lease, task.rev, request_id="req-1", **kwargs)
    assert replay.replayed is True
    assert replay.submission.submission_id == first.submission.submission_id
    assert replay.seq == first.seq
    # duplicate without request id, same payload -> original receipt
    duplicate = flow.Submit(lease, task.rev, **kwargs)
    assert duplicate.replayed is True
    assert duplicate.submission.submission_id == first.submission.submission_id
    # only one submission and one event set recorded
    stored = flow.task("A", "t1")
    assert len(stored.submissions) == 1
    kinds = [e["kind"] for e in flow.events("A", "t1")]
    assert kinds.count("submission_recorded") == 1
    # same lease with a different payload is refused (同键异参)
    _expect_error(
        lambda: flow.Submit(
            lease,
            task.rev,
            inputs=[],
            evidence=[ev("e1", "d1", 10)],
            files=[write("src/a/other.py", digest="d2", previous_digest="d1")],
            actor=worker("A", "worker1", "sess-w1"),
            now=at(),
        ),
        "CONFLICT",
        "submit_idempotency_params",
    )
    # same request id with a different payload is refused
    fresh_flow = make_flow([make_task("t2")])
    fresh_lease = acquire(fresh_flow, "A", "t2", now=at())
    fresh_task = fresh_flow.task("A", "t2")
    fresh_flow.Submit(
        fresh_lease,
        fresh_task.rev,
        [],
        [ev("e1", "d1", 10)],
        files=[write("src/a/a.py", digest="d1", previous_digest="d0")],
        request_id="req-x",
        actor=worker("A", "worker1", "sess-w1"),
        now=at(),
    )
    # task is now at rev1 and in review stage; same request id different params -> idempotency conflict
    # use fresh flow state rev? Submit checks idempotency before rev check
    _expect_error(
        lambda: fresh_flow.Submit(
            fresh_lease,
            fresh_task.rev,
            [],
            [ev("e1", "d1", 10)],
            files=[write("src/a/b.py", digest="d1", previous_digest="d0")],
            request_id="req-x",
            actor=worker("A", "worker1", "sess-w1"),
            now=at(),
        ),
        "CONFLICT",
        "idempotency_key_params",
    )


def test_submit_rejects_stale_revision_expired_revoked_and_old_session_lease():
    flow = make_flow([make_task("t1")])
    lease = acquire(flow, now=at())
    task = flow.task("A", "t1")
    _expect_error(
        lambda: flow.Submit(
            lease, task.rev + 5, [], [ev("e1")], actor=worker(), now=at()
        ),
        "STALE",
        "expected_revision",
    )
    # role/owner/session bindings
    _expect_error(
        lambda: flow.Submit(
            lease, task.rev, [], [ev("e1")], actor=worker("A", "worker2", "sess-w2"), now=at()
        ),
        "DENIED",
        "lease_owner_binding",
    )
    _expect_error(
        lambda: flow.Submit(
            lease, task.rev, [], [ev("e1")], actor=manager(), now=at()
        ),
        "DENIED",
        "lease_role_binding",
    )
    _expect_error(
        lambda: flow.Submit(
            lease,
            task.rev,
            [],
            [ev("e1")],
            actor=worker("A", "worker1", "sess-old"),
            now=at(),
        ),
        "DENIED",
        "session_binding",
    )
    # expired lease (write-point clock)
    expired_flow = make_flow(
        [make_task("t2")], authority=ReferenceLeaseAuthority(ttl=timedelta(minutes=5))
    )
    expired_lease = acquire(expired_flow, "A", "t2", now=at())
    t2 = expired_flow.task("A", "t2")
    _expect_error(
        lambda: expired_flow.Submit(
            expired_lease,
            t2.rev,
            [],
            [ev("e1")],
            actor=worker("A", "worker1", "sess-w1"),
            now=at(minutes=10),
        ),
        "EXPIRED",
        "lease_not_expired",
    )
    # old lease after rework cannot submit again
    flow.Submit(
        lease,
        task.rev,
        [],
        [ev("e1")],
        actor=worker(),
        now=at(),
    )
    t = flow.task("A", "t1")
    rework = flow.Resolve(
        t.rev,
        "rework",
        "need another round",
        task_key=("A", "t1"),
        actor=manager("A"),
        new_session_id="sess-w2",
        now=at(minutes=5),
    )
    assert rework.lease is not None and rework.lease.round == 1
    _expect_error(
        lambda: flow.Submit(
            lease,
            flow.task("A", "t1").rev,
            [],
            [ev("e1")],
            actor=worker(),
            now=at(minutes=6),
        ),
        "CONFLICT",
        None,
    )
    # old session cannot submit under the new round lease
    _expect_error(
        lambda: flow.Submit(
            rework.lease,
            flow.task("A", "t1").rev,
            [],
            [ev("e1")],
            actor=worker("A", "worker1", "sess-old"),
            now=at(minutes=6),
        ),
        "DENIED",
        "session_binding",
    )


def test_old_heartbeat_cannot_authorize_or_renew_but_current_heartbeat_is_legal():
    flow = make_flow([make_task("t1")])
    lease = acquire(flow, now=at())
    task = flow.task("A", "t1")
    old_hb = HeartbeatRecord(
        project="A",
        task_id="t1",
        stage="S1",
        round=0,
        owner="worker1",
        session_id="sess-old",
        fence=0,
        at=at(),
        state="working",
    )
    _expect_error(
        lambda: flow.Submit(
            lease,
            task.rev,
            [],
            [ev("e1")],
            actor=worker(),
            heartbeat=old_hb,
            now=at(),
        ),
        "DENIED",
        "heartbeat_not_current",
    )
    assert flow.task("A", "t1").rev == 0
    current_hb = heartbeat_for(lease, at_time=at())
    assert flow.authority.is_heartbeat_current(current_hb, task_key=("A", "t1"), now=at()) is True
    receipt = flow.Submit(
        lease,
        task.rev,
        [],
        [ev("e1")],
        actor=worker(),
        heartbeat=current_hb,
        now=at(),
    )
    assert receipt.status == "submitted"
    # after submission the current lease is revoked; the old heartbeat is no longer current
    assert flow.authority.is_heartbeat_current(current_hb, task_key=("A", "t1"), now=at()) is False


def test_withdraw_by_original_submitter_restores_new_lease_and_revision_condition():
    flow = make_flow([make_task("t1")])
    first, lease = submit_ready(
        flow,
        files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
        request_id="sub-1",
        now=at(),
    )
    sub_id = first.submission.submission_id
    task = flow.task("A", "t1")
    # wrong revision fails with STALE
    _expect_error(
        lambda: flow.Withdraw(
            sub_id,
            expected_rev=task.rev - 1,
            actor=worker(),
            request_id="wd-bad-rev",
            now=at(minutes=1),
        ),
        "STALE",
        "expected_revision",
    )
    # another owner/session cannot withdraw
    _expect_error(
        lambda: flow.Withdraw(
            sub_id,
            expected_rev=task.rev,
            actor=worker("A", "worker2", "sess-w2"),
            request_id="wd-wrong",
            now=at(minutes=1),
        ),
        "DENIED",
        "withdraw_original_submitter",
    )
    receipt = flow.Withdraw(
        sub_id,
        expected_rev=task.rev,
        actor=worker(),
        request_id="wd-1",
        reason="fix before review",
        now=at(minutes=2),
    )
    assert receipt.open is True
    assert receipt.status == "withdrawn"
    assert receipt.result == "in_progress"
    assert receipt.next_owner == "worker1"
    assert receipt.next_action == "modify-and-resubmit"
    assert receipt.lease is not None
    assert receipt.lease.fence > lease.fence
    assert receipt.lease.round == 0
    stored = flow.task("A", "t1")
    assert stored.open is True
    assert stored.stage == "S1"
    assert stored.result == "in_progress"
    assert stored.submissions[0].withdrawn is True
    assert stored.submissions[0].withdrawal_reason == "fix before review"
    assert stored.current_lease is not None
    assert stored.current_lease.lease_id == receipt.lease.lease_id
    # replay same withdraw request returns original receipt
    replay = flow.Withdraw(
        sub_id,
        expected_rev=task.rev,
        actor=worker(),
        request_id="wd-1",
        reason="fix before review",
        now=at(minutes=2),
    )
    assert replay.replayed is True
    assert replay.seq == receipt.seq
    # can submit again under the new lease
    again = flow.Submit(
        receipt.lease,
        stored.rev,
        [],
        [ev("e2", "d2", 20)],
        files=[write("src/a/mod.py", digest="d3", previous_digest="d1")],
        request_id="sub-2",
        actor=worker(),
        now=at(minutes=5),
    )
    assert again.status == "submitted"
    assert len(flow.task("A", "t1").submissions) == 2


def test_withdraw_refused_after_review_claimed_or_downstream_processed():
    flow = make_flow([make_task("t1")])
    first, _ = submit_ready(flow, files=[write("src/a/mod.py", digest="d1", previous_digest="d0")], now=at())
    sub_id = first.submission.submission_id
    task = flow.task("A", "t1")
    # downstream review pass claims it (and advances state to manager accept)
    flow.Resolve(
        task.rev,
        "review_pass",
        "review complete",
        task_key=("A", "t1"),
        actor=reviewer(),
        now=at(minutes=1),
    )
    claimed_task = flow.task("A", "t1")
    _expect_error(
        lambda: flow.Withdraw(
            sub_id,
            expected_rev=claimed_task.rev,
            actor=worker(),
            request_id="wd-after-claim",
            now=at(minutes=2),
        ),
        "CONFLICT",
        "withdraw_before_downstream",
    )
    # after acceptance & close, withdrawal is refused as closed
    accept = flow.Resolve(
        claimed_task.rev,
        "accept",
        "accepted",
        task_key=("A", "t1"),
        actor=manager("A"),
        now=at(minutes=3),
    )
    assert accept.closed is True
    _expect_error(
        lambda: flow.Withdraw(
            sub_id,
            expected_rev=accept.new_rev,
            actor=worker(),
            request_id="wd-closed",
            now=at(minutes=4),
        ),
        "TASK_CLOSED",
        "closed_rejects_commands",
    )


def test_submit_file_ownership_mfp0155_includes_rework_untracked_and_isolates_others():
    flow = make_flow([make_task("t1")])
    submit_ready(flow, files=[], now=at())
    task = flow.task("A", "t1")
    flow.Resolve(
        task.rev,
        "rework",
        "add missing change",
        task_key=("A", "t1"),
        actor=manager("A"),
        now=at(minutes=1),
    )
    task = flow.task("A", "t1")
    lease = task.current_lease
    assert lease is not None and lease.round == 1
    owned = write(
        "src/a/new.py",
        change="modified",
        tracked=False,
        digest="v2",
        previous_digest="v1",
        first_created_by_task="t1",
        first_created_round=0,
        first_created_scope=("src/a/**",),
        registered_round=0,
    )
    tracked = write("src/a/mod.py", digest="d2", previous_digest="d1")
    receipt = flow.Submit(
        lease,
        task.rev,
        [],
        [ev("e2", "d2", 20)],
        files=[owned, tracked],
        request_id="rework-submit",
        actor=worker("A", "worker1", "sess-w1"),
        now=at(minutes=3),
    )
    paths = [f.path for f in receipt.submission.files]
    assert paths == ["src/a/new.py", "src/a/mod.py"]
    new_file = receipt.submission.files[0]
    assert new_file.origin_round == 0
    assert new_file.current_round == 1
    assert new_file.digest == "v2"
    assert new_file.previous_digest == "v1"
    assert new_file.tracked is False

    # negative: ignored/other-task/ambiguous/read-only are refused with actionable reasons
    flow2 = make_flow([make_task("t2")])
    lease2 = acquire(flow2, "A", "t2", now=at())
    t2 = flow2.task("A", "t2")
    exc = _expect_error(
        lambda: flow2.Submit(
            lease2,
            t2.rev,
            [input_item("ro", read_path="src/a/prereq.py")],
            [ev("e1")],
            files=[
                write("src/a/prereq.py", digest="d9", previous_digest="d8"),
                write("build/out.o", tracked=False, ignored=True, digest="d1"),
                write("src/a/other.py", owner_task="t9"),
                write("src/a/shared.py", ambiguous_owners=("t2", "t9")),
            ],
            actor=worker("A", "worker1", "sess-w1"),
            now=at(),
        ),
        "DENIED",
        "file_scope_and_ownership",
    )
    write_codes = {r.details.get("write_code") for r in exc.blocking_reasons}
    assert write_codes == {
        "READ_ONLY_INPUT",
        "IGNORED_ARTIFACT",
        "OTHER_TASK_EXCLUSIVE",
        "OWNERSHIP_AMBIGUOUS",
    }
    assert all(r.target and r.remediation for r in exc.blocking_reasons)
    assert flow2.task("A", "t2").rev == 0


def test_submit_missing_or_invalid_evidence_and_input_gaps():
    flow = make_flow([make_task("t1")])
    lease = acquire(flow, now=at())
    task = flow.task("A", "t1")
    _expect_error(
        lambda: flow.Submit(lease, task.rev, [], [], actor=worker(), now=at()),
        "MISSING",
        "evidence_required",
    )
    _expect_error(
        lambda: flow.Submit(
            lease,
            task.rev,
            [],
            [ev("e1", "d1", 5, verified=False)],
            actor=worker(),
            now=at(),
        ),
        "MISSING",
        "evidence_verified_required",
    )
    _expect_error(
        lambda: flow.Submit(
            lease,
            task.rev,
            [input_item("missing", available=False)],
            [ev("e1")],
            actor=worker(),
            now=at(),
        ),
        "INPUT_GAP",
        "required_inputs_complete",
    )
    assert flow.task("A", "t1").rev == 0


def test_submit_revoke_failure_is_atomic_no_partial_submission():
    authority = ReferenceLeaseAuthority(fail_revoke=True)
    flow = make_flow([make_task("t1")], authority=authority)
    lease = acquire(flow, now=at())
    task = flow.task("A", "t1")
    _expect_error(
        lambda: flow.Submit(
            lease,
            task.rev,
            [],
            [ev("e1")],
            files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
            request_id="atomic-1",
            actor=worker(),
            now=at(),
        ),
        "UNCERTAIN",
        "revoke_must_be_confirmed",
    )
    stored = flow.task("A", "t1")
    assert stored.rev == 0
    assert stored.submissions == []
    assert flow.events("A", "t1") == []
    _expect_error(
        lambda: flow.QueryResult("A", "Submit", "atomic-1", actor=worker()),
        "NOT_FOUND",
    )

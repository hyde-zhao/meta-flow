"""R5 D1/D2 integration: real Authority + TaskFlow + durable task state.

Security-card evidence nodes:
- N1 unique execution right: ``test_unique``
- N2 old-right isolation: ``test_stale``
- N3 durable restart/recovery: ``test_restart``
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

from test_task_flow_support import (
    evidence,
    heartbeat_for,
    make_task,
    manager,
    worker,
    write,
)

from meta_flow.authority import ManualClock, TrustedBinding
from meta_flow.task_flow import (
    CloseCategory,
    ConfirmationProof,
    DenyAllAuthority,
    ExceptionItemSpec,
    ExceptionSpec,
    ItemDecision,
    StateStoreTaskFlowStore,
    TaskFlow,
    TaskFlowError,
    open_production_task_flow,
)

PROJECT = "proj-A"
MACHINE = "machine-a"
START = datetime(2026, 12, 24, 8, 0, tzinfo=UTC)


def binding(
    actor_id: str = "worker-1",
    session_id: str = "sess-1",
    *,
    role: str = "worker",
    host: str = "claude-code",
    project_id: str = PROJECT,
    machine_id: str = MACHINE,
) -> TrustedBinding:
    return TrustedBinding(
        project_id=project_id,
        actor_id=actor_id,
        role=role,
        session_id=session_id,
        host=host,
        machine_id=machine_id,
    )


def _paths(base: Path) -> tuple[Path, Path, Path]:
    project_dir = base / "project"
    protected_dir = base / "protected"
    state_dir = base / "state"
    project_dir.mkdir(parents=True, exist_ok=True)
    protected_dir.mkdir(parents=True, exist_ok=True)
    return project_dir, protected_dir, state_dir


def open_runtime(
    base: Path,
    bindings: list[TrustedBinding],
    *,
    clock: ManualClock | None = None,
    initialize_home: bool = True,
    store_fault_hook=None,
    default_ttl_seconds: float = 300.0,
):
    project_dir, protected_dir, state_dir = _paths(base)
    return open_production_task_flow(
        project_id=PROJECT,
        project_dir=project_dir,
        protected_dir=protected_dir,
        state_dir=state_dir,
        machine_id=MACHINE,
        bindings=bindings,
        clock=clock or ManualClock(START),
        initialize_home=initialize_home,
        store_fault_hook=store_fault_hook,
        default_ttl_seconds=default_ttl_seconds,
    )


def _task(task_id: str = "t1", *, scope: str = "src/a/**", with_review: bool = False):
    return make_task(
        task_id,
        project=PROJECT,
        with_review=with_review,
        allowed_paths=(scope,),
        scope_paths=(scope,),
    )


def _expect_error(fn, code: str, rule: str | None = None) -> TaskFlowError:
    try:
        fn()
    except TaskFlowError as exc:
        assert exc.code == code, f"expected {code}, got {exc.code}: {exc}"
        if rule is not None:
            assert exc.rule == rule, f"expected rule {rule}, got {exc.rule}"
        return exc
    raise AssertionError(f"expected TaskFlowError {code}")


def _fault_pair():
    state = {"armed": False}

    def hook() -> None:
        if state["armed"]:
            state["armed"] = False
            raise RuntimeError("injected state store write fault")

    return state, hook


def _check_missing_binding_denied(tmp_path: Path) -> None:
    """N2: an active lease cannot be validated/renewed/submitted without
    a unique explicit SessionStart binding matching its identity."""
    b1 = binding("worker-1", "sess-1")
    other = binding("worker-2", "sess-2")
    clock = ManualClock(START)
    base = tmp_path / "unbound"
    setup = open_runtime(base, [b1], clock=clock)
    setup.flow.register(_task("t-unbound"))
    lease = setup.lease_port.acquire(
        (PROJECT, "t-unbound"),
        stage="S1",
        round=0,
        owner="worker-1",
        owner_role="worker",
        host="claude-code",
        session_id="sess-1",
        expected_rev=0,
        now=START,
    )
    rev_before = setup.flow.task(PROJECT, "t-unbound").rev
    events_before = len(setup.flow.events(PROJECT, "t-unbound"))
    assert len(setup.authority.active_leases()) == 1

    # Runtime opened without the active lease's owner/session binding.
    unbound = open_runtime(base, [other], clock=clock, initialize_home=False)
    check = unbound.lease_port.validate_current(
        lease,
        task_key=(PROJECT, "t-unbound"),
        stage="S1",
        round=0,
        now=START,
    )
    assert check.valid is False and check.status == "no_binding"
    _expect_error(
        lambda: unbound.lease_port.renew(lease, request_id="renew-unbound", now=START),
        "DENIED",
        "trusted_binding_required",
    )
    # current_lease is read-only metadata; using it to submit is still denied.
    current = unbound.lease_port.current_lease((PROJECT, "t-unbound"), now=START)
    assert current is not None
    _expect_error(
        lambda: unbound.flow.Submit(
            current,
            unbound.flow.task(PROJECT, "t-unbound").rev,
            [],
            [evidence()],
            files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
            actor=worker(PROJECT, "worker-1", "sess-1"),
            now=START,
        ),
        "DENIED",
        "trusted_binding_required",
    )

    # An anchor-invalid binding is not an explicit valid match either.
    bad_anchor = TrustedBinding(
        project_id=PROJECT,
        actor_id="worker-1",
        role="worker",
        session_id="sess-1",
        host="claude-code",
        machine_id=MACHINE,
        anchor_valid=False,
    )
    invalid_anchor = open_runtime(base, [bad_anchor], clock=clock, initialize_home=False)
    check_anchor = invalid_anchor.lease_port.validate_current(
        lease,
        task_key=(PROJECT, "t-unbound"),
        stage="S1",
        round=0,
        now=START,
    )
    assert check_anchor.valid is False and check_anchor.status == "no_binding"
    _expect_error(
        lambda: invalid_anchor.lease_port.renew(
            lease, request_id="renew-bad-anchor", now=START
        ),
        "DENIED",
        "trusted_binding_required",
    )

    # Registry and durable task state are unchanged by all refusals.
    fresh = open_runtime(base, [b1], clock=clock, initialize_home=False)
    active = fresh.authority.active_leases()
    assert len(active) == 1 and active[0].session_id == "sess-1"
    assert fresh.flow.task(PROJECT, "t-unbound").rev == rev_before
    assert len(fresh.flow.events(PROJECT, "t-unbound")) == events_before
    setup.lease_port.revoke(lease, reason="cleanup", now=START)
    assert setup.authority.active_leases() == ()


def _check_confirm_close_atomic_fault(tmp_path: Path) -> None:
    """N3: consumption + close + confirm receipt are one atomic commit."""
    b1 = binding("worker-1", "sess-1")
    clock = ManualClock(START)
    state, hook = _fault_pair()
    base = tmp_path / "confirm-fault"
    runtime = open_runtime(base, [b1], clock=clock, store_fault_hook=hook)
    runtime.flow.register(_task("t-conf-fault", scope="src/conf/**"))
    created = runtime.flow.Resolve(
        runtime.flow.task(PROJECT, "t-conf-fault").rev,
        "cancel",
        "terminate pilot",
        exception=_two_item_spec("exc-close-fault"),
        task_key=(PROJECT, "t-conf-fault"),
        actor=manager(PROJECT, "manager1", "sess-mgr"),
        request_id="resolve-close-fault",
        now=START + timedelta(minutes=1),
    )
    assert created.request is not None
    rev_before = runtime.flow.task(PROJECT, "t-conf-fault").rev
    events_before = len(runtime.flow.events(PROJECT, "t-conf-fault"))

    state["armed"] = True
    _expect_error(
        lambda: runtime.flow.ConfirmClose(
            "exc-close-fault",
            "confirm",
            _confirm_proof(),
            actor=manager(PROJECT, "manager1", "sess-mgr"),
            now=START + timedelta(minutes=2),
        ),
        "UNCERTAIN",
        "task_state_persisted",
    )
    durable = runtime.flow.task(PROJECT, "t-conf-fault")
    assert durable.open is True and durable.frozen is True
    assert durable.close is None and durable.rev == rev_before
    pending = durable.pending_exception
    assert pending is not None and pending.request_id == "exc-close-fault"
    assert pending.status == "pending" and pending.consumed is False
    assert len(runtime.flow.events(PROJECT, "t-conf-fault")) == events_before
    assert runtime.state_store.list_entities(
        PROJECT, kinds=["task_flow_confirm_receipt"]
    ) == []

    # Restart after the failed write and retry the same confirmation once.
    retry = open_runtime(base, [b1], clock=clock, initialize_home=False)
    reloaded = retry.flow.task(PROJECT, "t-conf-fault")
    assert reloaded.open is True and reloaded.frozen is True
    assert reloaded.rev == rev_before
    closed = retry.flow.ConfirmClose(
        "exc-close-fault",
        "confirm",
        _confirm_proof(),
        actor=manager(PROJECT, "manager1", "sess-mgr"),
        now=START + timedelta(minutes=2),
    )
    assert closed.closed is True and closed.replayed is False
    rev_after = retry.flow.task(PROJECT, "t-conf-fault").rev
    events_after = len(retry.flow.events(PROJECT, "t-conf-fault"))
    assert rev_after == rev_before + 1
    assert events_after == events_before + 3
    assert len(
        retry.state_store.list_entities(PROJECT, kinds=["task_flow_confirm_receipt"])
    ) == 1
    replay = retry.flow.ConfirmClose(
        "exc-close-fault",
        "confirm",
        _confirm_proof(),
        actor=manager(PROJECT, "manager1", "sess-mgr"),
        now=START + timedelta(minutes=3),
    )
    assert replay.replayed is True and replay.closed is True
    assert retry.flow.task(PROJECT, "t-conf-fault").rev == rev_after
    assert len(retry.flow.events(PROJECT, "t-conf-fault")) == events_after

    restarted = open_runtime(base, [b1], clock=clock, initialize_home=False)
    restart_replay = restarted.flow.ConfirmClose(
        "exc-close-fault",
        "confirm",
        _confirm_proof(),
        actor=manager(PROJECT, "manager1", "sess-mgr"),
        now=START + timedelta(minutes=3),
    )
    assert restart_replay.replayed is True and restart_replay.closed is True
    assert restarted.flow.task(PROJECT, "t-conf-fault").rev == rev_after
    assert len(restarted.flow.events(PROJECT, "t-conf-fault")) == events_after


def _check_compensation_failure_fails_closed(tmp_path: Path) -> None:
    """N3: if compensating revocation cannot be confirmed, writes stop with an
    actionable UNCERTAIN error instead of reporting a false rollback."""
    b1 = binding("worker-1", "sess-1")
    clock = ManualClock(START)
    state, hook = _fault_pair()
    base = tmp_path / "compensation-fails"
    runtime = open_runtime(base, [b1], clock=clock, store_fault_hook=hook)
    runtime.flow.register(_task("t-comp-fail"))
    lease = runtime.lease_port.acquire(
        (PROJECT, "t-comp-fail"),
        stage="S1",
        round=0,
        owner="worker-1",
        owner_role="worker",
        host="claude-code",
        session_id="sess-1",
        expected_rev=0,
        now=START,
    )
    submitted = runtime.flow.Submit(
        lease,
        runtime.flow.task(PROJECT, "t-comp-fail").rev,
        [],
        [evidence()],
        files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
        request_id="comp-fail-submit",
        actor=worker(PROJECT, "worker-1", "sess-1"),
        now=START,
    )
    assert submitted.submission is not None
    sub_id = submitted.submission.submission_id
    rev_before = runtime.flow.task(PROJECT, "t-comp-fail").rev

    def fail_revoke(lease, *, reason, now=None):
        raise RuntimeError("injected revoke failure")

    runtime.lease_port.revoke = fail_revoke
    state["armed"] = True
    error = _expect_error(
        lambda: runtime.flow.Withdraw(
            sub_id,
            expected_rev=rev_before,
            actor=worker(PROJECT, "worker-1", "sess-1"),
            request_id="withdraw-comp-fail",
            reason="fault-window",
            now=START + timedelta(seconds=10),
        ),
        "UNCERTAIN",
        "lease_compensation_unconfirmed",
    )
    assert "stop writing" in error.alternative
    assert error.remediation
    assert error.details.get("lease_id")
    assert error.details.get("persist_error")
    assert "compensation_error" in error.details
    # The unconfirmed right remains registered; no false rollback is claimed.
    assert len(runtime.authority.active_leases()) == 1
    assert runtime.flow.task(PROJECT, "t-comp-fail").rev == rev_before


def _check_confirm_retained_atomic_fault(tmp_path: Path) -> None:
    """N3: retained decision + confirm receipt are one atomic commit."""
    b1 = binding("worker-1", "sess-1")
    clock = ManualClock(START)
    state, hook = _fault_pair()
    base = tmp_path / "retained-fault"
    runtime = open_runtime(base, [b1], clock=clock, store_fault_hook=hook)
    runtime.flow.register(_task("t-ret-fault", scope="src/ret/**"))
    runtime.flow.Resolve(
        runtime.flow.task(PROJECT, "t-ret-fault").rev,
        "cancel",
        "terminate pilot",
        exception=_two_item_spec("exc-ret-fault"),
        task_key=(PROJECT, "t-ret-fault"),
        actor=manager(PROJECT, "manager1", "sess-mgr"),
        request_id="resolve-ret-fault",
        now=START + timedelta(minutes=1),
    )
    rev_before = runtime.flow.task(PROJECT, "t-ret-fault").rev
    events_before = len(runtime.flow.events(PROJECT, "t-ret-fault"))
    reject_proof = ConfirmationProof(
        user_identity="alice",
        decision="reject",
        quote_or_selection="reject",
        at=START + timedelta(minutes=2),
        basis="user wording",
    )
    state["armed"] = True
    _expect_error(
        lambda: runtime.flow.ConfirmClose(
            "exc-ret-fault",
            "reject",
            reject_proof,
            actor=manager(PROJECT, "manager1", "sess-mgr"),
            now=START + timedelta(minutes=2),
        ),
        "UNCERTAIN",
        "task_state_persisted",
    )
    durable = runtime.flow.task(PROJECT, "t-ret-fault")
    assert durable.open is True and durable.frozen is True
    assert durable.rev == rev_before
    pending = durable.pending_exception
    assert pending is not None and pending.status == "pending"

    retry = open_runtime(base, [b1], clock=clock, initialize_home=False)
    retained = retry.flow.ConfirmClose(
        "exc-ret-fault",
        "reject",
        reject_proof,
        actor=manager(PROJECT, "manager1", "sess-mgr"),
        now=START + timedelta(minutes=2),
    )
    assert retained.open is True and retained.closed is False
    assert retained.status == "retained" and retained.replayed is False
    rev_after = retry.flow.task(PROJECT, "t-ret-fault").rev
    events_after = len(retry.flow.events(PROJECT, "t-ret-fault"))
    assert rev_after == rev_before + 1
    assert events_after == events_before + 2
    assert len(
        retry.state_store.list_entities(PROJECT, kinds=["task_flow_confirm_receipt"])
    ) == 1
    replay = retry.flow.ConfirmClose(
        "exc-ret-fault",
        "reject",
        reject_proof,
        actor=manager(PROJECT, "manager1", "sess-mgr"),
        now=START + timedelta(minutes=3),
    )
    assert replay.replayed is True and replay.status == "retained"
    assert retry.flow.task(PROJECT, "t-ret-fault").rev == rev_after
    assert len(retry.flow.events(PROJECT, "t-ret-fault")) == events_after

    restarted = open_runtime(base, [b1], clock=clock, initialize_home=False)
    restart_replay = restarted.flow.ConfirmClose(
        "exc-ret-fault",
        "reject",
        reject_proof,
        actor=manager(PROJECT, "manager1", "sess-mgr"),
        now=START + timedelta(minutes=3),
    )
    assert restart_replay.replayed is True and restart_replay.status == "retained"
    assert restarted.flow.task(PROJECT, "t-ret-fault").rev == rev_after
    assert len(restarted.flow.events(PROJECT, "t-ret-fault")) == events_after


def _check_withdraw_fault_compensation(tmp_path: Path) -> None:
    """N3: Withdraw persists failure recalls the freshly issued lease."""
    b1 = binding("worker-1", "sess-1")
    clock = ManualClock(START)
    state, hook = _fault_pair()
    base = tmp_path / "withdraw-fault"
    runtime = open_runtime(base, [b1], clock=clock, store_fault_hook=hook)
    runtime.flow.register(_task("t-wd-fault"))
    lease = runtime.lease_port.acquire(
        (PROJECT, "t-wd-fault"),
        stage="S1",
        round=0,
        owner="worker-1",
        owner_role="worker",
        host="claude-code",
        session_id="sess-1",
        expected_rev=0,
        now=START,
    )
    submitted = runtime.flow.Submit(
        lease,
        runtime.flow.task(PROJECT, "t-wd-fault").rev,
        [],
        [evidence()],
        files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
        request_id="withdraw-fault-submit",
        actor=worker(PROJECT, "worker-1", "sess-1"),
        now=START,
    )
    assert submitted.submission is not None
    sub_id = submitted.submission.submission_id
    rev_before = runtime.flow.task(PROJECT, "t-wd-fault").rev
    events_before = len(runtime.flow.events(PROJECT, "t-wd-fault"))

    state["armed"] = True
    _expect_error(
        lambda: runtime.flow.Withdraw(
            sub_id,
            expected_rev=rev_before,
            actor=worker(PROJECT, "worker-1", "sess-1"),
            request_id="withdraw-fault",
            reason="fault-window",
            now=START + timedelta(seconds=10),
        ),
        "UNCERTAIN",
        "task_state_persisted",
    )
    assert runtime.authority.active_leases() == ()
    assert runtime.lease_port.current_lease(
        (PROJECT, "t-wd-fault"), now=START + timedelta(seconds=10)
    ) is None
    durable = runtime.flow.task(PROJECT, "t-wd-fault")
    assert durable.rev == rev_before and durable.result == "submitted"
    assert durable.submissions[0].withdrawn is False
    assert len(runtime.flow.events(PROJECT, "t-wd-fault")) == events_before

    restarted = open_runtime(base, [b1], clock=clock, initialize_home=False)
    loaded = restarted.flow.task(PROJECT, "t-wd-fault")
    assert loaded.rev == rev_before and loaded.result == "submitted"
    assert restarted.authority.active_leases() == ()
    withdrawn = restarted.flow.Withdraw(
        sub_id,
        expected_rev=rev_before,
        actor=worker(PROJECT, "worker-1", "sess-1"),
        request_id="withdraw-fault",
        reason="fault-window",
        now=START + timedelta(seconds=20),
    )
    assert withdrawn.status == "withdrawn" and withdrawn.lease is not None
    task_after = restarted.flow.task(PROJECT, "t-wd-fault")
    assert task_after.rev == rev_before + 1 and task_after.result == "in_progress"
    assert task_after.submissions[0].withdrawn is True
    active = restarted.authority.active_leases()
    assert len(active) == 1 and active[0].lease_id == withdrawn.lease.lease_id
    assert restarted.lease_port.validate_current(
        withdrawn.lease,
        task_key=(PROJECT, "t-wd-fault"),
        stage="S1",
        round=0,
        now=START + timedelta(seconds=20),
    ).valid is True
    restarted.lease_port.revoke(
        withdrawn.lease, reason="cleanup", now=START + timedelta(seconds=25)
    )
    assert restarted.authority.active_leases() == ()


def _check_rework_fault_compensation(tmp_path: Path) -> None:
    """N3: Resolve rework persists failure recalls the freshly issued lease."""
    b1 = binding("worker-1", "sess-1")
    b3 = binding("worker-1", "sess-w2")
    clock = ManualClock(START)
    state, hook = _fault_pair()
    base = tmp_path / "rework-fault"
    runtime = open_runtime(base, [b1, b3], clock=clock, store_fault_hook=hook)
    runtime.flow.register(_task("t-rw-fault", with_review=True))
    lease = runtime.lease_port.acquire(
        (PROJECT, "t-rw-fault"),
        stage="S1",
        round=0,
        owner="worker-1",
        owner_role="worker",
        host="claude-code",
        session_id="sess-1",
        expected_rev=0,
        now=START,
    )
    submitted = runtime.flow.Submit(
        lease,
        runtime.flow.task(PROJECT, "t-rw-fault").rev,
        [],
        [evidence()],
        files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
        request_id="rework-fault-submit",
        actor=worker(PROJECT, "worker-1", "sess-1"),
        now=START,
    )
    assert submitted.status == "submitted"
    before = runtime.flow.task(PROJECT, "t-rw-fault")
    rev_before = before.rev
    events_before = len(runtime.flow.events(PROJECT, "t-rw-fault"))

    state["armed"] = True
    _expect_error(
        lambda: runtime.flow.Resolve(
            rev_before,
            "rework",
            "negative matrix missing",
            remaining=["add negative matrix"],
            task_key=(PROJECT, "t-rw-fault"),
            actor=manager(PROJECT, "manager1", "sess-mgr"),
            request_id="rework-fault",
            new_session_id="sess-w2",
            now=START + timedelta(seconds=10),
        ),
        "UNCERTAIN",
        "task_state_persisted",
    )
    assert runtime.authority.active_leases() == ()
    assert runtime.lease_port.current_lease(
        (PROJECT, "t-rw-fault"), now=START + timedelta(seconds=10)
    ) is None
    durable = runtime.flow.task(PROJECT, "t-rw-fault")
    assert durable.rev == rev_before and durable.current_round == 0
    assert durable.stage == before.stage and durable.result == "submitted"
    assert len(runtime.flow.events(PROJECT, "t-rw-fault")) == events_before

    restarted = open_runtime(base, [b1, b3], clock=clock, initialize_home=False)
    loaded = restarted.flow.task(PROJECT, "t-rw-fault")
    assert loaded.rev == rev_before and loaded.current_round == 0
    assert restarted.authority.active_leases() == ()
    rework = restarted.flow.Resolve(
        rev_before,
        "rework",
        "negative matrix missing",
        remaining=["add negative matrix"],
        task_key=(PROJECT, "t-rw-fault"),
        actor=manager(PROJECT, "manager1", "sess-mgr"),
        request_id="rework-fault",
        new_session_id="sess-w2",
        now=START + timedelta(seconds=20),
    )
    assert rework.status == "rework" and rework.lease is not None
    assert rework.lease.round == 1
    current = restarted.flow.task(PROJECT, "t-rw-fault")
    assert current.rev == rev_before + 1 and current.current_round == 1
    assert current.result == "rework"
    active = restarted.authority.active_leases()
    assert len(active) == 1 and active[0].lease_id == rework.lease.lease_id
    assert restarted.lease_port.validate_current(
        rework.lease,
        task_key=(PROJECT, "t-rw-fault"),
        stage=current.stage,
        round=1,
        now=START + timedelta(seconds=20),
    ).valid is True
    restarted.lease_port.revoke(
        rework.lease, reason="cleanup", now=START + timedelta(seconds=25)
    )
    assert restarted.authority.active_leases() == ()


def _check_old_instance_withdraw_no_ghost(tmp_path: Path) -> None:
    """N3: stale old instance conflicted after acquire leaves no ghost lease."""
    b1 = binding("worker-1", "sess-1")
    clock = ManualClock(START)
    base = tmp_path / "withdraw-stale"
    setup = open_runtime(base, [b1], clock=clock)
    setup.flow.register(_task("t-wd-stale"))
    lease = setup.lease_port.acquire(
        (PROJECT, "t-wd-stale"),
        stage="S1",
        round=0,
        owner="worker-1",
        owner_role="worker",
        host="claude-code",
        session_id="sess-1",
        expected_rev=0,
        now=START,
    )
    submitted = setup.flow.Submit(
        lease,
        setup.flow.task(PROJECT, "t-wd-stale").rev,
        [],
        [evidence()],
        files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
        request_id="withdraw-stale-submit",
        actor=worker(PROJECT, "worker-1", "sess-1"),
        now=START,
    )
    assert submitted.submission is not None
    sub_id = submitted.submission.submission_id
    runtime_a = open_runtime(base, [b1], clock=clock, initialize_home=False)
    runtime_b = open_runtime(base, [b1], clock=clock, initialize_home=False)
    assert runtime_a.flow.task(PROJECT, "t-wd-stale").rev == 1
    assert runtime_b.flow.task(PROJECT, "t-wd-stale").rev == 1
    withdrawn = runtime_a.flow.Withdraw(
        sub_id,
        expected_rev=1,
        actor=worker(PROJECT, "worker-1", "sess-1"),
        request_id="withdraw-a",
        reason="owner withdraws",
        now=START + timedelta(seconds=10),
    )
    assert withdrawn.status == "withdrawn" and withdrawn.lease is not None
    runtime_a.lease_port.revoke(
        withdrawn.lease, reason="retire-a", now=START + timedelta(seconds=15)
    )
    assert runtime_a.authority.active_leases() == ()

    _expect_error(
        lambda: runtime_b.flow.Withdraw(
            sub_id,
            expected_rev=1,
            actor=worker(PROJECT, "worker-1", "sess-1"),
            request_id="withdraw-b",
            reason="stale instance withdraw",
            now=START + timedelta(seconds=20),
        ),
        "CONFLICT",
        "task_state_current",
    )
    assert runtime_b.authority.active_leases() == ()
    assert runtime_b.lease_port.current_lease(
        (PROJECT, "t-wd-stale"), now=START + timedelta(seconds=20)
    ) is None
    reloaded = runtime_b.flow.task(PROJECT, "t-wd-stale")
    assert reloaded.rev == 2 and reloaded.submissions[0].withdrawn is True
    fresh = open_runtime(base, [b1], clock=clock, initialize_home=False)
    assert fresh.flow.task(PROJECT, "t-wd-stale").rev == 2
    assert fresh.authority.active_leases() == ()

    # No ghost right blocks the legal follow-up on the current revision.
    new_lease = fresh.lease_port.acquire(
        (PROJECT, "t-wd-stale"),
        stage="S1",
        round=0,
        owner="worker-1",
        owner_role="worker",
        host="claude-code",
        session_id="sess-1",
        expected_rev=2,
        now=START + timedelta(seconds=30),
    )
    receipt = fresh.flow.Submit(
        new_lease,
        2,
        [],
        [evidence("e2", "d2", 20)],
        files=[write("src/a/mod.py", digest="d2", previous_digest="d1")],
        request_id="after-stale-withdraw",
        actor=worker(PROJECT, "worker-1", "sess-1"),
        now=START + timedelta(seconds=31),
    )
    assert receipt.status == "submitted"
    assert fresh.flow.task(PROJECT, "t-wd-stale").rev == 3


def _check_old_instance_rework_no_ghost(tmp_path: Path) -> None:
    """N3: stale old instance conflicting rework leaves no ghost lease."""
    b1 = binding("worker-1", "sess-1")
    b3 = binding("worker-1", "sess-w2")
    clock = ManualClock(START)
    base = tmp_path / "rework-stale"
    setup = open_runtime(base, [b1, b3], clock=clock)
    setup.flow.register(_task("t-rw-stale", with_review=True))
    lease = setup.lease_port.acquire(
        (PROJECT, "t-rw-stale"),
        stage="S1",
        round=0,
        owner="worker-1",
        owner_role="worker",
        host="claude-code",
        session_id="sess-1",
        expected_rev=0,
        now=START,
    )
    submitted = setup.flow.Submit(
        lease,
        setup.flow.task(PROJECT, "t-rw-stale").rev,
        [],
        [evidence()],
        files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
        request_id="rework-stale-submit",
        actor=worker(PROJECT, "worker-1", "sess-1"),
        now=START,
    )
    assert submitted.status == "submitted"
    runtime_a = open_runtime(base, [b1, b3], clock=clock, initialize_home=False)
    runtime_b = open_runtime(base, [b1, b3], clock=clock, initialize_home=False)
    assert runtime_a.flow.task(PROJECT, "t-rw-stale").rev == 1
    assert runtime_b.flow.task(PROJECT, "t-rw-stale").rev == 1
    rework_a = runtime_a.flow.Resolve(
        1,
        "rework",
        "round 0 missing negative tests",
        remaining=["add negative tests"],
        task_key=(PROJECT, "t-rw-stale"),
        actor=manager(PROJECT, "manager1", "sess-mgr"),
        request_id="rework-a",
        new_session_id="sess-w2",
        now=START + timedelta(seconds=10),
    )
    assert rework_a.status == "rework" and rework_a.lease is not None
    runtime_a.lease_port.revoke(
        rework_a.lease, reason="retire-a", now=START + timedelta(seconds=15)
    )
    assert runtime_a.authority.active_leases() == ()

    _expect_error(
        lambda: runtime_b.flow.Resolve(
            1,
            "rework",
            "stale instance tries rework",
            remaining=["add negative tests"],
            task_key=(PROJECT, "t-rw-stale"),
            actor=manager(PROJECT, "manager1", "sess-mgr"),
            request_id="rework-b",
            new_session_id="sess-w2",
            now=START + timedelta(seconds=20),
        ),
        "CONFLICT",
        "task_state_current",
    )
    assert runtime_b.authority.active_leases() == ()
    assert runtime_b.lease_port.current_lease(
        (PROJECT, "t-rw-stale"), now=START + timedelta(seconds=20)
    ) is None
    reloaded = runtime_b.flow.task(PROJECT, "t-rw-stale")
    assert reloaded.rev == 2 and reloaded.current_round == 1
    assert reloaded.result == "rework"
    fresh = open_runtime(base, [b1, b3], clock=clock, initialize_home=False)
    assert fresh.authority.active_leases() == ()

    new_lease = fresh.lease_port.acquire(
        (PROJECT, "t-rw-stale"),
        stage="S1",
        round=1,
        owner="worker-1",
        owner_role="worker",
        host="claude-code",
        session_id="sess-w2",
        expected_rev=2,
        now=START + timedelta(seconds=30),
    )
    receipt = fresh.flow.Submit(
        new_lease,
        2,
        [],
        [evidence("e2", "d2", 20)],
        files=[write("src/a/mod.py", digest="d2", previous_digest="d1")],
        request_id="after-stale-rework",
        actor=worker(PROJECT, "worker-1", "sess-w2"),
        now=START + timedelta(seconds=31),
    )
    assert receipt.status == "submitted"
    after = fresh.flow.task(PROJECT, "t-rw-stale")
    assert after.rev == 3 and after.current_round == 1


# ---------------------------------------------------------------------------
# N1 · Unique execution right (INV-1)
# ---------------------------------------------------------------------------


def test_unique(tmp_path: Path) -> None:
    # Positive: real Authority adapter issues the only lease; renew works;
    # the holder submits and the write right is returned.
    b1 = binding("worker-1", "sess-1")
    b2 = binding("worker-2", "sess-2")
    clock = ManualClock(START)
    base = tmp_path / "unique"
    setup = open_runtime(base, [b1, b2], clock=clock)
    setup.flow.register(_task("t1"))
    setup.state_store.close()
    barrier = threading.Barrier(2)
    results: list[tuple[str, object]] = []

    def claim(item: TrustedBinding) -> None:
        barrier.wait(timeout=5)
        try:
            local = open_runtime(base, [item], clock=clock, initialize_home=False)
            lease = local.lease_port.acquire(
                (PROJECT, "t1"),
                stage="S1",
                round=0,
                owner=item.actor_id,
                owner_role="worker",
                scope_digest="",
                host=item.host,
                session_id=item.session_id,
                expected_rev=0,
                now=START,
            )
            results.append(("ok", item, lease))
        except TaskFlowError as exc:
            results.append(("denied", item, exc))
        except BaseException as exc:  # pragma: no cover - surface unexpected errors
            results.append(("unexpected", item, exc))

    threads = [
        threading.Thread(target=claim, args=(b1,)),
        threading.Thread(target=claim, args=(b2,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    winners = [row for row in results if row[0] == "ok"]
    denials = [row for row in results if row[0] == "denied"]
    assert len(winners) == 1, results
    assert len(denials) == 1, results
    denial = denials[0][2]
    assert isinstance(denial, TaskFlowError)
    assert denial.code == "CONFLICT"
    assert denial.details.get("authority_code") == "LEASE_HELD"
    winner_binding = winners[0][1]
    lease = winners[0][2]
    runtime = open_runtime(base, [b1, b2], clock=clock, initialize_home=False)
    assert isinstance(winner_binding, TrustedBinding)
    assert lease.project == PROJECT and lease.task_id == "t1"
    assert lease.fence >= 1 and lease.owner == winner_binding.actor_id
    assert len(runtime.authority.active_leases()) == 1

    renewed = runtime.lease_port.renew(lease, ttl_seconds=600, request_id="ren-1")
    assert renewed.expires_at > lease.expires_at
    assert renewed.lease_id == lease.lease_id

    receipt = runtime.flow.Submit(
        renewed,
        runtime.flow.task(PROJECT, "t1").rev,
        [],
        [evidence()],
        files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
        request_id="submit-unique",
        actor=worker(PROJECT, winner_binding.actor_id, winner_binding.session_id),
        now=clock.now(),
    )
    assert receipt.status == "submitted"
    assert runtime.flow.task(PROJECT, "t1").rev == 1
    assert runtime.authority.active_leases() == ()
    assert runtime.flow.authority.validate_current(
        renewed,
        task_key=(PROJECT, "t1"),
        stage="S1",
        round=0,
        now=clock.now(),
    ).valid is False
    accepted = runtime.flow.Resolve(
        runtime.flow.task(PROJECT, "t1").rev,
        "accept",
        "accepted with verified evidence",
        task_key=(PROJECT, "t1"),
        actor=manager(PROJECT, "manager1", "sess-mgr"),
        now=clock.now(),
    )
    assert accepted.closed is True and accepted.close_category == "accepted"
    assert runtime.flow.validate_terminal_state(
        (PROJECT, "t1"), now=clock.now()
    ).ok is True
    reopened = open_runtime(base, [b1, b2], clock=clock, initialize_home=False)
    loaded = reopened.flow.task(PROJECT, "t1")
    assert loaded.open is False and loaded.close is not None
    assert reopened.flow.list_outcomes(PROJECT)

    # Negative: default TaskFlow uses fail-closed DenyAllAuthority.
    default_flow = TaskFlow()
    assert isinstance(default_flow.authority, DenyAllAuthority)
    default_flow.register(_task("t-default"))
    exc = _expect_error(
        lambda: default_flow.authority.acquire(
            (PROJECT, "t-default"),
            stage="S1",
            round=0,
            owner="worker-1",
            owner_role="worker",
            host="claude-code",
            session_id="sess-1",
            expected_rev=0,
            now=START,
        ),
        "UNCERTAIN",
        "authority_required",
    )
    assert exc.code == "UNCERTAIN"

    # Negative: no valid write point (home not activated) cannot acquire.
    uninit = open_runtime(tmp_path / "uninit", [b1], initialize_home=False)
    uninit.flow.register(_task("t-uninit"))
    exc = _expect_error(
        lambda: uninit.lease_port.acquire(
            (PROJECT, "t-uninit"),
            stage="S1",
            round=0,
            owner=b1.actor_id,
            owner_role="worker",
            host=b1.host,
            session_id=b1.session_id,
            expected_rev=0,
            now=START,
        ),
        "DENIED",
    )
    assert exc.details.get("authority_code") == "HOME_NOT_ACTIVE"
    assert uninit.authority.active_leases() == ()


# ---------------------------------------------------------------------------
# N2 · Old-right isolation under Submit (INV-2)
# ---------------------------------------------------------------------------


def test_stale(tmp_path: Path) -> None:
    # Wrong session is rejected before any authority check.
    b1 = binding("worker-1", "sess-1")
    b2 = binding("worker-1", "sess-2")
    b3 = binding("worker-1", "sess-w2")
    clock = ManualClock(START)
    runtime = open_runtime(tmp_path / "stale", [b1, b2, b3], clock=clock)
    runtime.flow.register(_task("t1"))
    lease = runtime.lease_port.acquire(
        (PROJECT, "t1"),
        stage="S1",
        round=0,
        owner="worker-1",
        owner_role="worker",
        host="claude-code",
        session_id="sess-1",
        expected_rev=0,
        now=START,
    )
    _expect_error(
        lambda: runtime.flow.Submit(
            lease,
            runtime.flow.task(PROJECT, "t1").rev,
            [],
            [evidence()],
            files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
            actor=worker(PROJECT, "worker-1", "sess-2"),
            now=START,
        ),
        "DENIED",
        "session_binding",
    )

    # Revoked lease cannot submit even with the original session.
    runtime.lease_port.revoke(lease, reason="revoked_for_test", now=START)
    assert runtime.authority.active_leases() == ()
    _expect_error(
        lambda: runtime.flow.Submit(
            lease,
            runtime.flow.task(PROJECT, "t1").rev,
            [],
            [evidence()],
            files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
            actor=worker(PROJECT, "worker-1", "sess-1"),
            now=START,
        ),
        "DENIED",
        "lease_not_current",
    )

    # Expired lease: TaskFlow's own timestamp may still look valid, but the
    # Authority write-point clock refuses the write (EXPIRED).
    expired_clock = ManualClock(START)
    expired = open_runtime(
        tmp_path / "expired",
        [b1],
        clock=expired_clock,
        default_ttl_seconds=10.0,
    )
    expired.flow.register(_task("t-exp"))
    short_lease = expired.lease_port.acquire(
        (PROJECT, "t-exp"),
        stage="S1",
        round=0,
        owner="worker-1",
        owner_role="worker",
        host="claude-code",
        session_id="sess-1",
        expected_rev=0,
        now=START,
    )
    expired_clock.advance(20.0)
    _expect_error(
        lambda: expired.flow.Submit(
            short_lease,
            expired.flow.task(PROJECT, "t-exp").rev,
            [],
            [evidence()],
            files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
            actor=worker(PROJECT, "worker-1", "sess-1"),
            now=START,
        ),
        "EXPIRED",
        "lease_not_expired",
    )

    # Old round after rework: a lease from round 0 cannot submit in round 1.
    round_clock = ManualClock(START)
    rounds = open_runtime(
        tmp_path / "rounds",
        [b1, b3],
        clock=round_clock,
    )
    rounds.flow.register(_task("t-round", with_review=True))
    lease0 = rounds.lease_port.acquire(
        (PROJECT, "t-round"),
        stage="S1",
        round=0,
        owner="worker-1",
        owner_role="worker",
        host="claude-code",
        session_id="sess-1",
        expected_rev=0,
        now=START,
    )
    first = rounds.flow.Submit(
        lease0,
        rounds.flow.task(PROJECT, "t-round").rev,
        [],
        [evidence()],
        files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
        request_id="round-submit-0",
        actor=worker(PROJECT, "worker-1", "sess-1"),
        now=START,
    )
    assert first.status == "submitted"
    submitted_task = rounds.flow.task(PROJECT, "t-round")
    rework = rounds.flow.Resolve(
        submitted_task.rev,
        "rework",
        "negative matrix missing",
        remaining=["add negative matrix"],
        task_key=(PROJECT, "t-round"),
        actor=manager(PROJECT, "manager1", "sess-mgr"),
        new_session_id="sess-w2",
        now=START + timedelta(seconds=10),
    )
    assert rework.lease is not None and rework.lease.round == 1
    current = rounds.flow.task(PROJECT, "t-round")
    assert current.current_round == 1 and current.rev == 2
    assert rounds.lease_port.validate_current(
        rework.lease,
        task_key=(PROJECT, "t-round"),
        stage="S1",
        round=1,
        now=round_clock.now(),
    ).valid is True
    assert rounds.lease_port.validate_current(
        rework.lease,
        task_key=(PROJECT, "t-round"),
        stage="S1",
        round=0,
        now=round_clock.now(),
    ).status == "wrong_round"
    _expect_error(
        lambda: rounds.flow.Submit(
            lease0,
            current.rev,
            [],
            [evidence()],
            files=[write("src/a/mod.py", digest="d2", previous_digest="d1")],
            actor=worker(PROJECT, "worker-1", "sess-1"),
            now=START + timedelta(seconds=20),
        ),
        "CONFLICT",
        "round_mismatch",
    )
    _check_missing_binding_denied(tmp_path)


# ---------------------------------------------------------------------------
# N3 · Durable restart, old heartbeat, clock anomaly, duplicate confirm (INV-3)
# ---------------------------------------------------------------------------


def _two_item_spec(request_id: str = "exc-1") -> ExceptionSpec:
    return ExceptionSpec(
        reason="terminate pilot",
        loss="lose cross-machine verification",
        disposition_plan="manager retains risk and gap",
        responsible_person="manager1",
        evidence_version="v1",
        expires_at=START + timedelta(hours=2),
        request_id=request_id,
        items=(
            ExceptionItemSpec(
                item_id="i1",
                description="one item unverified",
                impact="lose verification",
            ),
        ),
        authorized_user="alice",
    )


def _confirm_proof() -> ConfirmationProof:
    return ConfirmationProof(
        user_identity="alice",
        decision="confirm",
        quote_or_selection="confirm",
        at=START + timedelta(minutes=2),
        basis="user wording",
        items=(
            ItemDecision(
                item_id="i1",
                decision="confirm_abandon",
                user_identity="alice",
                quote_or_selection="confirm:confirm_abandon",
                at=START + timedelta(minutes=2),
                basis="user wording",
            ),
        ),
    )


def test_restart(tmp_path: Path) -> None:
    b1 = binding("worker-1", "sess-1")
    b2 = binding("worker-2", "sess-2")
    clock = ManualClock(START)
    base = tmp_path / "restart"
    runtime = open_runtime(base, [b1, b2], clock=clock)
    runtime.flow.register(_task("t1"))
    runtime.flow.register(_task("t-conf", scope="src/conf/**"))
    runtime.flow.register(_task("t-hb", scope="src/hb/**"))

    lease1 = runtime.lease_port.acquire(
        (PROJECT, "t1"),
        stage="S1",
        round=0,
        owner="worker-1",
        owner_role="worker",
        host="claude-code",
        session_id="sess-1",
        expected_rev=0,
        now=START,
    )
    first = runtime.flow.Submit(
        lease1,
        runtime.flow.task(PROJECT, "t1").rev,
        [],
        [evidence()],
        files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
        request_id="restart-submit-1",
        actor=worker(PROJECT, "worker-1", "sess-1"),
        now=START,
    )
    assert first.status == "submitted"
    events_before = len(runtime.flow.events(PROJECT, "t1"))

    # ResumeOpen ledger entry survives restart and dedupes.
    resume_first = runtime.flow.ResumeOpen(
        "work-1",
        "r1",
        [],
        "worker-1",
        [],
        source_project=PROJECT,
        actor=worker(PROJECT, "worker-1", "sess-1"),
        next_step="continue",
        now=START,
    )
    assert resume_first.action == "resumed_open" or resume_first.open is True

    # ConfirmClose request persists and its consumption replays once.
    cancelled = runtime.flow.Resolve(
        runtime.flow.task(PROJECT, "t-conf").rev,
        "cancel",
        "terminate pilot",
        exception=_two_item_spec("exc-1"),
        task_key=(PROJECT, "t-conf"),
        actor=manager(PROJECT, "manager1", "sess-mgr"),
        request_id="resolve-exc-1",
        now=START + timedelta(minutes=1),
    )
    assert cancelled.request is not None
    closed = runtime.flow.ConfirmClose(
        "exc-1",
        "confirm",
        _confirm_proof(),
        actor=manager(PROJECT, "manager1", "sess-mgr"),
        now=START + timedelta(minutes=2),
    )
    assert closed.closed is True and closed.close_category == CloseCategory.ABNORMAL_USER_CONFIRMED.value

    # Restart with a fresh process/view: durable state is loaded read-back.
    restarted = open_runtime(base, [b1, b2], clock=ManualClock(START), initialize_home=False)
    task = restarted.flow.task(PROJECT, "t1")
    assert task.result == "submitted" and task.rev == 1
    assert len(task.submissions) == 1
    assert len(restarted.flow.events(PROJECT, "t1")) == events_before
    assert restarted.flow.task(PROJECT, "t-conf").open is False
    assert restarted.authority.active_leases() == ()
    replay = restarted.flow.Submit(
        lease1,
        0,
        [],
        [evidence()],
        files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
        request_id="restart-submit-1",
        actor=worker(PROJECT, "worker-1", "sess-1"),
        now=START,
    )
    assert replay.replayed is True
    assert replay.seq == first.seq
    assert len(restarted.flow.events(PROJECT, "t1")) == events_before
    assert restarted.lease_port.validate_current(
        lease1,
        task_key=(PROJECT, "t1"),
        stage="S1",
        round=0,
        now=START,
    ).status == "revoked"
    _expect_error(
        lambda: restarted.flow.Submit(
            lease1,
            task.rev,
            [],
            [evidence("e2", "d2", 20)],
            files=[write("src/a/mod.py", digest="d9", previous_digest="d1")],
            actor=worker(PROJECT, "worker-1", "sess-1"),
            now=START,
        ),
        "CONFLICT",
        "submit_idempotency_params",
    )

    # ResumeOpen replay comes from durable ledger.
    resume_replay = restarted.flow.ResumeOpen(
        "work-1",
        "r1",
        [],
        "worker-1",
        [],
        source_project=PROJECT,
        actor=worker(PROJECT, "worker-1", "sess-1"),
        next_step="continue",
        now=START,
    )
    assert resume_replay.replayed_from_dedupe is True

    # Duplicate confirmation after restart returns the original result once.
    events_conf_before = len(restarted.flow.events(PROJECT, "t-conf"))
    rev_conf_before = restarted.flow.task(PROJECT, "t-conf").rev
    confirm_replay = restarted.flow.ConfirmClose(
        "exc-1",
        "confirm",
        _confirm_proof(),
        actor=manager(PROJECT, "manager1", "sess-mgr"),
        now=START + timedelta(minutes=3),
    )
    assert confirm_replay.replayed is True
    assert confirm_replay.closed is True
    assert restarted.flow.task(PROJECT, "t-conf").rev == rev_conf_before
    assert len(restarted.flow.events(PROJECT, "t-conf")) == events_conf_before

    # Old heartbeat does not authorize a submit under a new lease.
    lease_hb = restarted.lease_port.acquire(
        (PROJECT, "t-hb"),
        stage="S1",
        round=0,
        owner="worker-1",
        owner_role="worker",
        host="claude-code",
        session_id="sess-1",
        expected_rev=0,
        now=START,
    )
    restarted.lease_port.revoke(lease_hb, reason="old-round", now=START)
    lease_new = restarted.lease_port.acquire(
        (PROJECT, "t-hb"),
        stage="S1",
        round=0,
        owner="worker-1",
        owner_role="worker",
        host="claude-code",
        session_id="sess-1",
        expected_rev=0,
        now=START,
    )
    old_heartbeat = heartbeat_for(lease_hb, at_time=START)
    assert restarted.lease_port.is_heartbeat_current(
        old_heartbeat, task_key=(PROJECT, "t-hb"), now=START
    ) is False
    _expect_error(
        lambda: restarted.flow.Submit(
            lease_new,
            restarted.flow.task(PROJECT, "t-hb").rev,
            [],
            [evidence()],
            files=[write("src/hb/mod.py", digest="d1", previous_digest="d0")],
            actor=worker(PROJECT, "worker-1", "sess-1"),
            heartbeat=old_heartbeat,
            now=START,
        ),
        "DENIED",
        "heartbeat_not_current",
    )
    restarted.lease_port.revoke(lease_new, reason="cleanup", now=START)
    assert restarted.authority.active_leases() == ()

    # Clock anomaly on the write point stops issuance after restart.
    skewed = open_runtime(
        base,
        [b1, b2],
        clock=ManualClock(START - timedelta(seconds=60)),
        initialize_home=False,
    )
    _expect_error(
        lambda: skewed.lease_port.acquire(
            (PROJECT, "t-hb"),
            stage="S1",
            round=0,
            owner="worker-1",
            owner_role="worker",
            host="claude-code",
            session_id="sess-1",
            expected_rev=0,
            now=START,
        ),
        "DENIED",
    )
    assert skewed.authority.active_leases() == ()

    _check_confirm_close_atomic_fault(tmp_path)
    _check_compensation_failure_fails_closed(tmp_path)
    _check_confirm_retained_atomic_fault(tmp_path)
    _check_withdraw_fault_compensation(tmp_path)
    _check_rework_fault_compensation(tmp_path)
    _check_old_instance_withdraw_no_ghost(tmp_path)
    _check_old_instance_rework_no_ghost(tmp_path)


# ---------------------------------------------------------------------------
# Fault recovery and withdraw round-trip
# ---------------------------------------------------------------------------


def test_store_fault_recovery(tmp_path: Path) -> None:
    b1 = binding("worker-1", "sess-1")
    clock = ManualClock(START)
    fault = {"armed": False}

    def fault_hook() -> None:
        if fault["armed"]:
            fault["armed"] = False
            raise RuntimeError("injected state store write fault")

    base = tmp_path / "fault"
    runtime = open_runtime(base, [b1], clock=clock, store_fault_hook=fault_hook)
    runtime.flow.register(_task("t1"))
    lease = runtime.lease_port.acquire(
        (PROJECT, "t1"),
        stage="S1",
        round=0,
        owner="worker-1",
        owner_role="worker",
        host="claude-code",
        session_id="sess-1",
        expected_rev=0,
        now=START,
    )
    fault["armed"] = True
    _expect_error(
        lambda: runtime.flow.Submit(
            lease,
            runtime.flow.task(PROJECT, "t1").rev,
            [],
            [evidence()],
            files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
            request_id="fault-submit",
            actor=worker(PROJECT, "worker-1", "sess-1"),
            now=START,
        ),
        "UNCERTAIN",
        "task_state_persisted",
    )
    task = runtime.flow.task(PROJECT, "t1")
    assert task.rev == 0 and task.submissions == []
    assert runtime.flow.events(PROJECT, "t1") == []
    assert runtime.authority.active_leases() == ()
    _expect_error(
        lambda: runtime.flow.Submit(
            lease,
            task.rev,
            [],
            [evidence()],
            files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
            request_id="fault-submit-old",
            actor=worker(PROJECT, "worker-1", "sess-1"),
            now=START,
        ),
        "DENIED",
        "lease_not_current",
    )
    new_lease = runtime.lease_port.acquire(
        (PROJECT, "t1"),
        stage="S1",
        round=0,
        owner="worker-1",
        owner_role="worker",
        host="claude-code",
        session_id="sess-1",
        expected_rev=0,
        now=START,
    )
    receipt = runtime.flow.Submit(
        new_lease,
        task.rev,
        [],
        [evidence()],
        files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
        request_id="fault-submit",
        actor=worker(PROJECT, "worker-1", "sess-1"),
        now=START,
    )
    assert receipt.status == "submitted"
    restarted = open_runtime(base, [b1], clock=ManualClock(START), initialize_home=False)
    loaded = restarted.flow.task(PROJECT, "t1")
    assert loaded.rev == 1 and loaded.result == "submitted"
    assert len(restarted.flow.events(PROJECT, "t1")) == 2


def test_withdraw_reissues_lease(tmp_path: Path) -> None:
    b1 = binding("worker-1", "sess-1")
    clock = ManualClock(START)
    runtime = open_runtime(tmp_path / "withdraw", [b1], clock=clock)
    runtime.flow.register(_task("t1"))
    lease = runtime.lease_port.acquire(
        (PROJECT, "t1"),
        stage="S1",
        round=0,
        owner="worker-1",
        owner_role="worker",
        host="claude-code",
        session_id="sess-1",
        expected_rev=0,
        now=START,
    )
    submitted = runtime.flow.Submit(
        lease,
        runtime.flow.task(PROJECT, "t1").rev,
        [],
        [evidence()],
        files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
        request_id="withdraw-submit",
        actor=worker(PROJECT, "worker-1", "sess-1"),
        now=START,
    )
    assert submitted.submission is not None
    withdrawn = runtime.flow.Withdraw(
        submitted.submission.submission_id,
        expected_rev=runtime.flow.task(PROJECT, "t1").rev,
        actor=worker(PROJECT, "worker-1", "sess-1"),
        reason="add missing evidence",
        now=START + timedelta(seconds=10),
    )
    assert withdrawn.status == "withdrawn"
    assert withdrawn.lease is not None and withdrawn.lease.round == 0
    task = runtime.flow.task(PROJECT, "t1")
    assert task.open is True and task.rev == 2
    assert runtime.authority.active_leases()
    assert isinstance(runtime.task_store, StateStoreTaskFlowStore)
    runtime.lease_port.revoke(
        withdrawn.lease, reason="retired-before-restart", now=START + timedelta(seconds=15)
    )
    assert runtime.authority.active_leases() == ()
    restarted = open_runtime(
        tmp_path / "withdraw", [b1], clock=ManualClock(START + timedelta(seconds=10)),
        initialize_home=False,
    )
    loaded = restarted.flow.task(PROJECT, "t1")
    assert loaded.rev == 2 and loaded.result == "in_progress"
    assert loaded.submissions[0].withdrawn is True
    # Persisted lease metadata never becomes an active right after restart.
    assert loaded.current_lease is not None
    assert restarted.lease_port.current_lease(
        (PROJECT, "t1"), now=START + timedelta(seconds=10)
    ) is None
    check = restarted.lease_port.validate_current(
        loaded.current_lease,
        task_key=(PROJECT, "t1"),
        stage="S1",
        round=0,
        now=START + timedelta(seconds=10),
    )
    assert check.valid is False and check.status == "revoked"

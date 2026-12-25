"""Positive and boundary tests closing the Authority security-card classes."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from test_authority_support import (
    START,
    assert_denied,
    binding,
    make_checkpoint,
    make_env,
    make_task,
    make_write_request,
)

from meta_flow.authority import (
    AuthorityError,
    AuthorityService,
    Dependency,
    ManualClock,
    RequiredRead,
    SideEffectCheck,
    compute_scope_digest,
)


def test_acquire_validation_parallel_tasks_and_fencing(tmp_path: Path) -> None:
    t1 = make_task("t1", paths=("docs/a.md",))
    t2 = make_task(
        "t2",
        paths=("docs/b.md",),
        dependencies=(Dependency("t1", satisfied=True),),
        required_reads=(RequiredRead("spec-a", satisfied=True),),
    )
    env = make_env(tmp_path / "parallel", tasks=[t1, t2])
    b1 = env.binding
    b2 = binding(session_id="sess-2", actor_id="worker-2")

    # identity and role validation (trusted anchor only)
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.acquire(binding(anchor_valid=False), "t1", "S1", 0, 1)
    assert_denied(excinfo.value, "ANCHOR_INVALID")
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.acquire(binding(source="manual"), "t1", "S1", 0, 1)
    assert_denied(excinfo.value, "ANCHOR_INVALID")
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.acquire(binding(project_id="proj-B"), "t1", "S1", 0, 1)
    assert_denied(excinfo.value, "PROJECT_MISMATCH")
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.acquire(binding(machine_id="machine-x"), "t1", "S1", 0, 1)
    assert_denied(excinfo.value, "MACHINE_MISMATCH")
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.acquire(binding(role="manager"), "t1", "S1", 0, 1)
    assert_denied(excinfo.value, "ROLE_MISMATCH")
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.acquire(
            b1,
            "t1",
            "S1",
            0,
            1,
            client_fields={"role": "manager", "session_id": "sess-x"},
        )
    assert_denied(excinfo.value, "SELF_REPORTED_IDENTITY")

    # task readiness validation
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.acquire(b1, "missing-task", "S1", 0, 1)
    assert_denied(excinfo.value, "TASK_NOT_FOUND")
    env.catalog.update("t1", open=False)
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.acquire(b1, "t1", "S1", 0, 1)
    assert_denied(excinfo.value, "TASK_NOT_OPEN")
    env.catalog.update("t1", open=True, dispatchable=False)
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.acquire(b1, "t1", "S1", 0, 1)
    assert_denied(excinfo.value, "TASK_NOT_DISPATCHABLE")
    env.catalog.update(
        "t1",
        dispatchable=True,
        dependencies=(Dependency("dep-1", satisfied=False),),
    )
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.acquire(b1, "t1", "S1", 0, 1)
    assert_denied(excinfo.value, "DEPENDENCY_UNMET")
    env.catalog.update(
        "t1",
        dependencies=(),
        required_reads=(RequiredRead("spec-missing", satisfied=False),),
    )
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.acquire(b1, "t1", "S1", 0, 1)
    assert_denied(excinfo.value, "READ_SCOPE_INCOMPLETE")
    env.catalog.update("t1", required_reads=())
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.acquire(b1, "t1", "S2", 0, 1)
    assert_denied(excinfo.value, "STAGE_MISMATCH")
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.acquire(b1, "t1", "S1", 1, 1)
    assert_denied(excinfo.value, "ROUND_MISMATCH")
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.acquire(b1, "t1", "S1", 0, 9)
    assert_denied(excinfo.value, "STALE_REV")
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.acquire(b1, "t1", "S1", 0, 1, scope_digest="0" * 64)
    assert_denied(excinfo.value, "SCOPE_DIGEST_MISMATCH")
    env.catalog.update("t1", owner="worker-9")
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.acquire(b1, "t1", "S1", 0, 1)
    assert_denied(excinfo.value, "OWNER_MISMATCH")
    env.catalog.update("t1", owner=None)

    # parallel acquisition for different non-conflicting tasks
    lease1 = env.authority.Acquire(  # type: ignore[attr-defined]
        b1, "t1", "S1", 0, 1, request_id="req-t1", ttl_seconds=600
    )
    replay = env.authority.Acquire(  # type: ignore[attr-defined]
        b1, "t1", "S1", 0, 1, request_id="req-t1", ttl_seconds=600
    )
    assert replay.to_dict() == lease1.to_dict()
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.acquire(b1, "t1", "S1", 0, 1, request_id="req-t1", ttl_seconds=120)
    assert_denied(excinfo.value, "CONFLICT")
    lease2 = env.authority.acquire(b2, "t2", "S1", 0, 1, request_id="req-t2", ttl_seconds=600)
    assert lease1.scope_digest == compute_scope_digest(("docs/a.md",))
    assert lease2.scope_digest == compute_scope_digest(("docs/b.md",))
    assert len(env.authority.active_leases()) == 2
    # each task writes only its own scope; both writes are allowed
    assert (
        env.authority.managed_write(
            b1,
            lease1,
            make_write_request(lease1, paths=("docs/a.md",)),
            lambda: "a",
        ).result
        == "a"
    )
    assert (
        env.authority.managed_write(
            b2,
            lease2,
            make_write_request(lease2, paths=("docs/b.md",)),
            lambda: "b",
        ).result
        == "b"
    )
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.verify_managed_write(
            b1,
            lease1,
            make_write_request(lease1, paths=("docs/b.md",)),
        )
    assert_denied(excinfo.value, "PATH_OUT_OF_SCOPE")

    # fencing: yield then re-acquire produces a strictly higher fence
    yield_receipt = env.authority.Yield(  # type: ignore[attr-defined]
        b1, lease1, make_checkpoint(), request_id="yield-t1"
    )
    assert yield_receipt.fence > lease1.fence
    renewed_check = env.authority.acquire(
        b1, "t1", "S1", 0, 1, request_id="req-t1-new", ttl_seconds=600
    )
    assert renewed_check.fence == yield_receipt.fence + 1
    env.clock.advance(5)
    renewed_alias = env.authority.Renew(  # type: ignore[attr-defined]
        b1, renewed_check, 1, request_id="ren-alias", ttl_seconds=600
    )
    assert renewed_alias.expires_at > renewed_check.expires_at

    # conflicting open task scope and overlapping paths denied
    conflict_env = make_env(
        tmp_path / "conflict",
        tasks=[
            make_task("c1", paths=("docs/a.md",)),
            make_task("c2", paths=("docs/a.md/sub.md",)),
        ],
    )
    with pytest.raises(AuthorityError) as excinfo:
        conflict_env.authority.acquire(conflict_env.binding, "c1", "S1", 0, 1)
    assert_denied(excinfo.value, "PATH_CONFLICT")
    empty_env = make_env(
        tmp_path / "empty-scope",
        tasks=[make_task("e1", paths=())],
    )
    with pytest.raises(AuthorityError) as excinfo:
        empty_env.authority.acquire(empty_env.binding, "e1", "S1", 0, 1)
    assert_denied(excinfo.value, "SCOPE_EMPTY")
    invalid_env = make_env(
        tmp_path / "invalid-scope",
        tasks=[make_task("i1", paths=("../escape",))],
    )
    with pytest.raises(AuthorityError) as excinfo:
        invalid_env.authority.acquire(invalid_env.binding, "i1", "S1", 0, 1)
    assert_denied(excinfo.value, "PATH_INVALID")


def test_heartbeat_is_observation_only_and_contact_pending(
    tmp_path: Path,
) -> None:
    env = make_env(
        tmp_path / "heartbeat",
        tasks=[make_task("t1")],
        contact_pending_after_seconds=60,
    )
    lease = env.authority.acquire(
        env.binding, "t1", "S1", 0, 1, request_id="acq-h", ttl_seconds=200
    )
    env.clock.advance(10)
    hb = env.authority.heartbeat(env.binding, lease_id=lease.lease_id)
    assert hb.observation_only is True
    assert hb.renewed is False
    assert hb.status == "ACTIVE"
    env.clock.advance(60)
    contact = env.authority.heartbeat(env.binding, lease_id=lease.lease_id)
    assert contact.status == "CONTACT_PENDING"
    assert contact.observation_only is True
    assert contact.renewed is False
    # contact pending is display-only: the lease clock is still authoritative
    still = env.authority.active_leases()[0]
    assert still.expires_at == lease.expires_at
    request = make_write_request(lease, request_id="write-contact")
    assert env.authority.verify_managed_write(env.binding, lease, request).task_id == "t1"
    # client supplied observation timestamp never extends the lease
    future = env.authority.heartbeat(
        env.binding,
        lease_id=lease.lease_id,
        observed_at="2099-01-01T00:00:00+00:00",
    )
    assert future.renewed is False
    assert env.authority.active_leases()[0].expires_at == lease.expires_at
    # unknown lease heartbeat is recorded as observation only
    unknown = env.authority.heartbeat(env.binding, lease_id="LS-unknown")
    assert unknown.status == "UNKNOWN_LEASE"
    assert unknown.observation_only is True
    assert unknown.renewed is False
    # old round heartbeat is observation only and does not renew
    env_round = make_env(tmp_path / "heartbeat-round", tasks=[make_task("t1")])
    lease_round = env_round.authority.acquire(
        env_round.binding, "t1", "S1", 0, 1, request_id="acq-hr", ttl_seconds=200
    )
    env_round.catalog.update("t1", round=1, revision=2)
    old_round = env_round.authority.heartbeat(env_round.binding, lease_id=lease_round.lease_id)
    assert old_round.status == "OLD_ROUND"
    assert old_round.observation_only is True
    assert old_round.renewed is False
    assert env_round.authority.active_leases()[0].expires_at == (lease_round.expires_at)


def test_expired_lease_reclaim_requires_isolation_and_verification(
    tmp_path: Path,
) -> None:
    env = make_env(tmp_path / "reclaim", tasks=[make_task("t1")])
    b1 = env.binding
    b2 = binding(session_id="sess-2", actor_id="worker-2")
    lease = env.authority.acquire(b1, "t1", "S1", 0, 1, request_id="acq-r", ttl_seconds=30)
    action = env.authority.record_external_action(b1, lease, "act-exp")
    assert action.state == "pending"
    env.clock.advance(31)
    called: list[str] = []
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.managed_write(
            b1, lease, make_write_request(lease), lambda: called.append("x")
        )
    assert_denied(excinfo.value, "EXPIRED")
    assert called == []
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.acquire(b2, "t1", "S1", 0, 1, request_id="acq-r2")
    assert_denied(excinfo.value, "UNCERTAIN", reason="expired_lease_needs_reclaim")
    hb = env.authority.heartbeat(b1, lease_id=lease.lease_id)
    assert hb.status == "EXPIRED"
    # reclaim requires verification evidence
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.reclaim_expired(
            b2,
            "t1",
            "S1",
            0,
            old_execution_isolated=True,
            verification_digest="",
        )
    assert_denied(excinfo.value, "VERIFICATION_MISSING")
    # reclaim requires old execution isolation
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.reclaim_expired(
            b2,
            "t1",
            "S1",
            0,
            old_execution_isolated=False,
            verification_digest="sha256:verify",
        )
    assert_denied(excinfo.value, "UNCERTAIN", reason="old_execution_not_isolated")
    # pending recorded action must be verified before reclaim
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.reclaim_expired(
            b2,
            "t1",
            "S1",
            0,
            old_execution_isolated=True,
            verification_digest="sha256:verify",
        )
    assert_denied(excinfo.value, "UNCERTAIN", reason="unconfirmed_side_effects")
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.reclaim_expired(
            b2,
            "t1",
            "S1",
            0,
            old_execution_isolated=True,
            side_effects=(SideEffectCheck("act-exp", "unknown"),),
            verification_digest="sha256:verify",
        )
    assert_denied(excinfo.value, "UNCERTAIN", reason="unconfirmed_side_effects")
    receipt = env.authority.reclaim_expired(
        b2,
        "t1",
        "S1",
        0,
        old_execution_isolated=True,
        side_effects=(SideEffectCheck("act-exp", "confirmed"),),
        verification_digest="sha256:verify",
    )
    assert receipt.fence_after > receipt.fence_before
    assert receipt.lease_id == lease.lease_id
    assert receipt.verification_digest == "sha256:verify"
    # old right stays rejected after reclaim
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.verify_managed_write(b1, lease, make_write_request(lease))
    assert_denied(excinfo.value, "LEASE_REVOKED")
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.renew(b1, lease, 1, request_id="ren-after-reclaim")
    assert_denied(excinfo.value, "LEASE_REVOKED")
    hb_old = env.authority.heartbeat(b1, lease_id=lease.lease_id)
    assert hb_old.status == "RECLAIMED"
    assert hb_old.observation_only is True
    # new right is issued only after reclaim
    new_lease = env.authority.acquire(b2, "t1", "S1", 0, 1, request_id="acq-r-new", ttl_seconds=600)
    assert new_lease.fence > receipt.fence_after
    assert len(env.authority.active_leases()) == 1
    assert (
        env.authority.managed_write(
            b2, new_lease, make_write_request(new_lease), lambda: "ok"
        ).result
        == "ok"
    )
    status = env.authority.registration_status()
    assert status.revocation_count == 1
    assert status.home_generation == 0
    kinds = [event["kind"] for event in env.authority.events()]
    assert "lease.reclaimed" in kinds
    # a still-valid lease cannot be reclaimed early
    env_valid = make_env(tmp_path / "still-valid", tasks=[make_task("t1")])
    env_valid.authority.acquire(
        env_valid.binding, "t1", "S1", 0, 1, request_id="acq-v", ttl_seconds=600
    )
    with pytest.raises(AuthorityError) as excinfo:
        env_valid.authority.reclaim_expired(
            env_valid.binding,
            "t1",
            "S1",
            0,
            old_execution_isolated=True,
            verification_digest="sha256:verify",
        )
    assert_denied(excinfo.value, "LEASE_STILL_VALID")


def test_clock_anomaly_stops_issuance_and_writes(tmp_path: Path) -> None:
    env = make_env(
        tmp_path / "clock",
        tasks=[make_task("t1")],
        max_clock_jump_seconds=600,
    )
    lease = env.authority.acquire(
        env.binding, "t1", "S1", 0, 1, request_id="acq-c", ttl_seconds=300
    )
    assert (
        env.authority.managed_write(
            env.binding, lease, make_write_request(lease), lambda: "ok"
        ).result
        == "ok"
    )
    # clock moves backwards: writes and renewals stop
    env.clock.rewind(10)
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.managed_write(env.binding, lease, make_write_request(lease), lambda: "x")
    assert_denied(excinfo.value, "CLOCK_ANOMALY")
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.renew(env.binding, lease, 1, request_id="ren-back")
    assert_denied(excinfo.value, "CLOCK_ANOMALY")
    hb = env.authority.heartbeat(env.binding, lease_id=lease.lease_id)
    assert hb.status == "CLOCK_ANOMALY"
    # clock jumps forward beyond the configured bound: issuance stops too
    env.clock.set(START)
    env.clock.advance(601)
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.managed_write(env.binding, lease, make_write_request(lease), lambda: "x")
    assert_denied(excinfo.value, "CLOCK_ANOMALY")
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.renew(env.binding, lease, 1, request_id="ren-forward")
    assert_denied(excinfo.value, "CLOCK_ANOMALY")
    # a restarted write point with an earlier clock also stops issuing
    restarted = AuthorityService(
        "proj-A",
        env.project_dir,
        env.protected_dir,
        "machine-a",
        catalog=env.catalog,
        clock=ManualClock(START - timedelta(seconds=60)),
    )
    with pytest.raises(AuthorityError) as excinfo:
        restarted.acquire(env.binding, "t1", "S1", 0, 1, request_id="acq-restart")
    assert_denied(excinfo.value, "CLOCK_ANOMALY")


def test_registration_protected_outside_project_copy(tmp_path: Path) -> None:
    project_dir = tmp_path / "project"
    project_dir.mkdir(parents=True)
    with pytest.raises(AuthorityError) as excinfo:
        AuthorityService(
            "proj-A",
            project_dir,
            project_dir / "protected",
            "machine-a",
        )
    assert_denied(excinfo.value, "REGISTRATION_UNSAFE")
    with pytest.raises(AuthorityError) as excinfo:
        AuthorityService("proj-A", project_dir, project_dir, "machine-a")
    assert_denied(excinfo.value, "REGISTRATION_UNSAFE")
    env = make_env(tmp_path / "protected", tasks=[make_task("t1")], session_id="sess-1")
    paths = env.authority.paths
    for key in ("db_path", "key_path", "marker_path", "lock_path"):
        assert str(env.protected_dir) in paths[key]
        assert str(env.project_dir) not in paths[key]
    assert list(env.project_dir.iterdir()) == []
    status = env.authority.registration_status()
    assert status.state == "active"
    assert status.home_generation == 0
    fresh = env.authority.verify_freshness()
    assert fresh.fresh is True
    assert fresh.marker_digest == status.marker_digest
    # corrupted marker fails closed before issuing authority
    marker = Path(paths["marker_path"])
    marker.write_text("{}", encoding="utf-8")
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.acquire(env.binding, "t1", "S1", 0, 1, request_id="acq-corrupt")
    assert_denied(excinfo.value, "UNCERTAIN", reason="registration_stale")
    lease = None
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.acquire(env.binding, "t1", "S1", 0, 1, request_id="acq-missing")
    assert_denied(excinfo.value, "UNCERTAIN", reason="registration_stale")
    marker.unlink()
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.acquire(env.binding, "t1", "S1", 0, 1, request_id="acq-deleted")
    assert_denied(excinfo.value, "UNCERTAIN", reason="registration_stale")
    assert lease is None
    assert env.authority.active_leases() == ()

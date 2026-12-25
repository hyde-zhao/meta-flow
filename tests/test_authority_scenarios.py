"""Acceptance scenarios: PLAN-R5-1.5.0 L, S05-S06, N3 and R3."""

from __future__ import annotations

import shutil
import threading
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
    HomeBinding,
    ManualClock,
    MemoryTaskCatalog,
    RequiredRead,
    TargetBinding,
    Watermark,
)


def test_scenario_l_n3_dual_sessions_single_writer_old_reconnect(
    tmp_path: Path,
) -> None:
    t1 = make_task("t1", paths=("src/feature.py",))
    t2 = make_task("t2", paths=("docs/note.md",))
    env = make_env(tmp_path / "l-n3", tasks=[t1, t2])
    b_a = binding(session_id="sess-A", actor_id="worker-A")
    b_b = binding(session_id="sess-B", actor_id="worker-B")
    barrier = threading.Barrier(2)
    outcomes: list[tuple[str, object]] = []

    def claim(bind: object, request_id: str) -> None:
        barrier.wait(timeout=5)
        try:
            lease = env.authority.acquire(
                bind, "t1", "S1", 0, 1, request_id=request_id, ttl_seconds=600
            )
            outcomes.append(("ok", lease))
        except AuthorityError as exc:
            outcomes.append(("denied", exc))

    threads = [
        threading.Thread(target=claim, args=(b_a, "claim-A")),
        threading.Thread(target=claim, args=(b_b, "claim-B")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    winners = [value for kind, value in outcomes if kind == "ok"]
    denials = [value for kind, value in outcomes if kind == "denied"]
    assert len(winners) == 1 and len(denials) == 1
    assert_denied(denials[0], "LEASE_HELD")  # type: ignore[arg-type]
    winner = winners[0]
    winner_binding = b_a if winner.session_id == "sess-A" else b_b  # type: ignore[attr-defined]
    loser_binding = b_b if winner_binding is b_a else b_a
    # winner renews, runs a local self-test write and writes evidence e1
    env.clock.advance(5)
    renewed = env.authority.renew(
        winner_binding, winner, 1, request_id="renew-winner", ttl_seconds=600
    )
    assert len(env.authority.active_leases()) == 1
    out_of_scope = make_write_request(renewed, paths=("docs/note.md",), request_id="write-bad")
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.managed_write(winner_binding, renewed, out_of_scope, lambda: "bad")
    assert_denied(excinfo.value, "PATH_OUT_OF_SCOPE")
    written = env.authority.managed_write(
        winner_binding,
        renewed,
        make_write_request(
            renewed,
            paths=("src/feature.py",),
            operation="self-test+e1",
            request_id="write-winner",
        ),
        lambda: "v1/e1",
    )
    assert written.result == "v1/e1"
    # loser heartbeat is an observation only and never renews or allocates
    loser_hb = env.authority.heartbeat(loser_binding, lease_id=renewed.lease_id)
    assert loser_hb.observation_only is True
    assert loser_hb.renewed is False
    assert loser_hb.status == "OLD_SESSION"
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.renew(loser_binding, renewed, 1, request_id="renew-loser", ttl_seconds=600)
    assert_denied(excinfo.value, "OLD_SESSION")
    # winner submits by yielding a drained checkpoint (v1/e1 preserved)
    checkpoint = make_checkpoint(
        diff_digest="sha256:v1",
        untracked_files=("evidence/e1.log",),
        results=("v1", "e1"),
    )
    handoff = env.authority.yield_lease(
        winner_binding,
        renewed,
        checkpoint,
        target="manager",
        request_id="submit-winner",
    )
    assert handoff.results == ("v1", "e1")
    assert handoff.untracked_files == ("evidence/e1.log",)
    # disconnected old session cannot renew or write after handoff
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.managed_write(
            winner_binding,
            renewed,
            make_write_request(renewed, request_id="write-stale"),
            lambda: "x",
        )
    assert_denied(excinfo.value, "LEASE_RELEASED")
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.renew(winner_binding, renewed, 1, request_id="renew-after-yield")
    assert_denied(excinfo.value, "LEASE_RELEASED")
    old_hb = env.authority.heartbeat(winner_binding, lease_id=renewed.lease_id)
    assert old_hb.observation_only is True
    assert old_hb.status == "YIELDED"
    # the successor acquires separately; only one right exists for t1
    next_lease = env.authority.acquire(
        loser_binding, "t1", "S1", 0, 1, request_id="claim-next", ttl_seconds=600
    )
    assert next_lease.fence > handoff.fence
    assert len([lease for lease in env.authority.active_leases() if lease.task_id == "t1"]) == 1
    # the old session's reconnect still cannot reuse the old credential
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.managed_write(
            winner_binding,
            renewed,
            make_write_request(renewed, request_id="write-reconnect"),
            lambda: "x",
        )
    assert_denied(excinfo.value, "LEASE_RELEASED")
    # non-conflicting second task can still run in parallel without a second write point
    other = env.authority.acquire(
        b_a,
        "t2",
        "S1",
        0,
        1,
        request_id="claim-t2",
        ttl_seconds=600,
    )
    assert other.task_id == "t2"
    assert env.authority.registration_status().home_generation == 0
    handoff_record = env.authority.lookup_handoff(handoff_id=handoff.handoff_id)
    assert handoff_record is not None
    assert handoff_record.checkpoint["results"] == ["v1", "e1"]
    events = [event["kind"] for event in env.authority.events()]
    assert events.count("lease.acquired") == 3
    assert events.count("lease.yielded") == 1


def test_scenario_r3_cross_machine_takeover_offline_draft_conflict(
    tmp_path: Path,
) -> None:
    t1 = make_task("t1", paths=("docs/a.md",))
    source = make_env(
        tmp_path / "source",
        tasks=[t1],
        machine_id="machine-a",
        session_id="sess-a",
    )
    source_binding = source.binding
    source_lease = source.authority.acquire(
        source_binding, "t1", "S1", 0, 1, request_id="acq-a", ttl_seconds=600
    )
    draft_a = source.authority.managed_write(
        source_binding,
        source_lease,
        make_write_request(
            source_lease,
            paths=("docs/a.md",),
            operation="draft-A",
            request_id="write-draft-a",
        ),
        lambda: "draft-A",
    )
    assert draft_a.result == "draft-A"
    yield_a = source.authority.yield_lease(
        source_binding,
        source_lease,
        make_checkpoint(
            diff_digest="sha256:draft-A",
            untracked_files=("drafts/offline-a.md",),
            results=("draft-A",),
        ),
        target="machine-b",
        request_id="yield-a",
    )
    assert yield_a.diff_digest == "sha256:draft-A"

    # Target B starts from contracts and valid snapshot only (zero history).
    target = make_env(
        tmp_path / "target",
        tasks=[t1],
        machine_id="machine-b",
        initialize=False,
        session_id="sess-b",
    )
    tb = target.binding
    snapshot = {
        "schema": "snapshot-v1",
        "projectId": "proj-A",
        "revision": 2,
        "business": {"openWork": ["t1"], "drafts": []},
    }
    rebuild = target.authority.rebuild_view(tb, snapshot)
    assert rebuild.authority_granted is False
    with pytest.raises(AuthorityError) as excinfo:
        target.authority.verify_managed_write(tb, source_lease, make_write_request(source_lease))
    assert_denied(excinfo.value, "CREDENTIAL_INVALID")
    watermark = Watermark(2, "sha256:snap2")
    target_binding = TargetBinding(
        project_id="proj-A",
        machine_id="machine-b",
        protected_dir=target.protected_dir,
        project_dir=target.project_dir,
        observed_watermark=watermark,
    )
    source_home = HomeBinding("proj-A", "machine-a", 0)
    challenge = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    moved = source.authority.move_home(source_home, target_binding, challenge, watermark)
    assert moved.activated_generation == 1
    # lost handoff receipt: B checks the registration first (先查后领)
    t_status = target.authority.registration_status()
    assert t_status.state == "active" and t_status.home_generation == 1
    replay = source.authority.move_home(source_home, target_binding, challenge, watermark)
    assert replay.idempotent_replay is True
    assert replay.move_id == moved.move_id
    assert source.authority.registration_status().state == "retired"
    assert source.authority.active_leases() == ()
    # B acquires in a new session and writes its own draft
    target_service = AuthorityService(
        "proj-A",
        target.project_dir,
        target.protected_dir,
        "machine-b",
        catalog=MemoryTaskCatalog([t1]),
        clock=ManualClock(START),
    )
    target_binding_trusted = binding(
        project_id="proj-A",
        machine_id="machine-b",
        session_id="sess-b",
    )
    lease_b = target_service.acquire(
        target_binding_trusted,
        "t1",
        "S1",
        0,
        1,
        request_id="acq-b",
        ttl_seconds=600,
    )
    assert lease_b.home_generation == 1
    assert len(target_service.active_leases()) == 1
    assert source.authority.active_leases() == ()
    draft_b = target_service.managed_write(
        target_binding_trusted,
        lease_b,
        make_write_request(
            lease_b,
            paths=("docs/a.md",),
            operation="draft-B",
            request_id="write-draft-b",
        ),
        lambda: "draft-B",
    )
    assert draft_b.result == "draft-B"
    # A reconnects offline: its old session has no authority on either machine
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.renew(source_binding, source_lease, 1, request_id="ren-offline-a")
    assert_denied(excinfo.value, "HOME_RETIRED")
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.acquire(source_binding, "t1", "S1", 0, 1, request_id="acq-offline-a")
    assert_denied(excinfo.value, "HOME_RETIRED")
    with pytest.raises(AuthorityError) as excinfo:
        target_service.managed_write(
            source_binding,
            source_lease,
            make_write_request(source_lease, request_id="write-offline"),
            lambda: "x",
        )
    assert_denied(excinfo.value, "MACHINE_MISMATCH")
    with pytest.raises(AuthorityError) as excinfo:
        target_service.verify_managed_write(
            target_binding_trusted,
            source_lease,
            make_write_request(source_lease, request_id="write-offline-2"),
        )
    assert_denied(excinfo.value, "CREDENTIAL_INVALID")
    # B yields and keeps both drafts (conflict list) with a fresh handoff number
    yield_b = target_service.yield_lease(
        target_binding_trusted,
        lease_b,
        make_checkpoint(
            diff_digest="sha256:draft-B",
            untracked_files=("drafts/offline-b.md",),
            results=("draft-B", "conflict:drafts/offline-a.md"),
        ),
        target="merge-review",
        request_id="yield-b",
    )
    assert yield_b.handoff_id != yield_a.handoff_id
    assert "conflict:drafts/offline-a.md" in yield_b.results
    source_handoff = source.authority.lookup_handoff(handoff_id=yield_a.handoff_id)
    target_handoff = target_service.lookup_handoff(handoff_id=yield_b.handoff_id)
    assert source_handoff is not None
    assert target_handoff is not None
    assert source_handoff.checkpoint["diff_digest"] == "sha256:draft-A"
    assert source_handoff.checkpoint["untracked_files"] == ["drafts/offline-a.md"]
    assert target_handoff.checkpoint["diff_digest"] == "sha256:draft-B"
    assert target_handoff.checkpoint["untracked_files"] == ["drafts/offline-b.md"]
    # copying the project copy without the protected registration is read-only
    copied_project = tmp_path / "copied-project"
    shutil.copytree(source.project_dir, copied_project)
    (copied_project / "README.md").write_text("copied draft\n", encoding="utf-8")
    copied_service = AuthorityService(
        "proj-A",
        copied_project,
        tmp_path / "copied-protected",
        "machine-a",
        catalog=MemoryTaskCatalog([t1]),
        clock=ManualClock(START),
    )
    with pytest.raises(AuthorityError) as excinfo:
        copied_service.acquire(source_binding, "t1", "S1", 0, 1, request_id="acq-copied")
    assert_denied(excinfo.value, "HOME_NOT_ACTIVE")


def test_scenario_timeout_alone_never_continues_execution(
    tmp_path: Path,
) -> None:
    env = make_env(tmp_path / "timeout", tasks=[make_task("t1")])
    b_a = binding(session_id="sess-A", actor_id="worker-A")
    b_b = binding(session_id="sess-B", actor_id="worker-B")
    lease = env.authority.acquire(b_a, "t1", "S1", 0, 1, request_id="acq-timeout", ttl_seconds=30)
    env.clock.advance(31)
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.renew(b_a, lease, 1, request_id="ren-timeout")
    assert_denied(excinfo.value, "EXPIRED")
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.acquire(b_b, "t1", "S1", 0, 1, request_id="acq-successor")
    assert_denied(excinfo.value, "UNCERTAIN", reason="expired_lease_needs_reclaim")
    old_hb = env.authority.heartbeat(b_a, lease_id=lease.lease_id)
    assert old_hb.status == "EXPIRED"
    assert old_hb.observation_only is True
    # no auto-recovery by timeout: a successor right requires reclaim evidence
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.acquire(b_b, "t1", "S1", 0, 1, request_id="acq-successor-2")
    assert_denied(excinfo.value, "UNCERTAIN", reason="expired_lease_needs_reclaim")


def test_scenario_s05_s06_zero_history_missing_input_blocks_only_task(
    tmp_path: Path,
) -> None:
    t_missing = make_task(
        "t1",
        paths=("docs/a.md",),
        required_reads=(RequiredRead("input-missing", satisfied=False),),
    )
    t_ready = make_task("t2", paths=("docs/b.md",))
    source = make_env(
        tmp_path / "s05-source",
        tasks=[t_missing, t_ready],
        machine_id="machine-a",
        session_id="sess-a",
    )
    # source has no active lease; hand off directly from quiescent active home
    snapshot = {
        "schema": "snapshot-v1",
        "projectId": "proj-A",
        "revision": 3,
        "business": {"openWork": ["t1", "t2"]},
    }
    watermark = Watermark(3, "sha256:snap3")
    target = make_env(
        tmp_path / "s05-target",
        tasks=[t_missing, t_ready],
        machine_id="machine-b",
        initialize=False,
        session_id="sess-b",
    )
    tb = target.binding
    rebuild = target.authority.rebuild_view(tb, snapshot)
    assert rebuild.read_only is True
    assert rebuild.authority_granted is False
    with pytest.raises(AuthorityError) as excinfo:
        target.authority.acquire(tb, "t1", "S1", 0, 1)
    assert_denied(excinfo.value, "HOME_NOT_ACTIVE")
    with pytest.raises(AuthorityError) as excinfo:
        target.authority.acquire(tb, "t2", "S1", 0, 1)
    assert_denied(excinfo.value, "HOME_NOT_ACTIVE")
    target_binding = TargetBinding(
        project_id="proj-A",
        machine_id="machine-b",
        protected_dir=target.protected_dir,
        project_dir=target.project_dir,
        observed_watermark=watermark,
    )
    source_home = HomeBinding("proj-A", "machine-a", 0)
    moved = source.authority.move_home(
        source_home,
        target_binding,
        "0f1e2d3c4b5a69788796a5b4c3d2e1f0",
        watermark,
    )
    assert moved.activated_generation == 1
    target_service = AuthorityService(
        "proj-A",
        target.project_dir,
        target.protected_dir,
        "machine-b",
        catalog=MemoryTaskCatalog([t_missing, t_ready]),
        clock=ManualClock(START),
    )
    # missing necessary input blocks only the dependent task (INPUT_GAP)
    with pytest.raises(AuthorityError) as excinfo:
        target_service.acquire(tb, "t1", "S1", 0, 1, request_id="acq-missing")
    assert_denied(excinfo.value, "READ_SCOPE_INCOMPLETE")
    lease_ready = target_service.acquire(
        tb, "t2", "S1", 0, 1, request_id="acq-ready", ttl_seconds=600
    )
    assert (
        target_service.managed_write(
            tb,
            lease_ready,
            make_write_request(lease_ready, paths=("docs/b.md",)),
            lambda: "unrelated-done",
        ).result
        == "unrelated-done"
    )
    target_service.yield_lease(tb, lease_ready, make_checkpoint(), request_id="yield-ready")
    # after the missing input is supplied, the dependent task can re-acquire
    target_service.catalog.update("t1", required_reads=())
    lease_t1 = target_service.acquire(tb, "t1", "S1", 0, 1, request_id="acq-t1", ttl_seconds=600)
    assert lease_t1.home_generation == 1
    assert (
        target_service.managed_write(
            tb,
            lease_t1,
            make_write_request(lease_t1, paths=("docs/a.md",)),
            lambda: "dep-done",
        ).result
        == "dep-done"
    )
    status = target_service.registration_status()
    assert status.state == "active"
    assert status.home_generation == 1
    assert len(target_service.active_leases()) == 1
    assert source.authority.registration_status().state == "retired"
    assert source.authority.active_leases() == ()

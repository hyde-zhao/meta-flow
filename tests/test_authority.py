"""SP-03 Authority negative matrix and security-card evidence tests."""

from __future__ import annotations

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
    InFlightAction,
    ManualClock,
    MemoryTaskCatalog,
    RecoveryEvidence,
    SideEffectCheck,
    TargetBinding,
    Watermark,
)


class InjectedCrash(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# N1 · Acquire: dual claim only one succeeds (INV-1)
# ---------------------------------------------------------------------------


def test_acquire_dual_claim_only_one(tmp_path: Path) -> None:
    env = make_env(tmp_path / "dual", tasks=[make_task("t1", paths=("src/a.py",))])
    b1 = binding(session_id="sess-1", actor_id="worker-1")
    b2 = binding(session_id="sess-2", actor_id="worker-2")
    barrier = threading.Barrier(2)
    results: list[tuple[str, object]] = []

    def claim(bind: object, request_id: str) -> None:
        barrier.wait(timeout=5)
        try:
            lease = env.authority.acquire(
                bind, "t1", "S1", 0, 1, request_id=request_id, ttl_seconds=600
            )
            results.append(("ok", lease))
        except AuthorityError as exc:
            results.append(("denied", exc))
        except BaseException as exc:  # pragma: no cover - surface unexpected errors
            results.append(("unexpected", exc))

    threads = [
        threading.Thread(target=claim, args=(b1, "req-1")),
        threading.Thread(target=claim, args=(b2, "req-2")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert len(results) == 2, results
    winners = [value for kind, value in results if kind == "ok"]
    denials = [value for kind, value in results if kind == "denied"]
    assert len(winners) == 1, results
    assert len(denials) == 1, results
    assert_denied(denials[0], "LEASE_HELD")  # type: ignore[arg-type]
    winner = winners[0]
    assert winner.task_id == "t1"  # type: ignore[attr-defined]
    assert winner.stage == "S1"  # type: ignore[attr-defined]
    assert winner.round == 0  # type: ignore[attr-defined]
    assert winner.fence >= 1  # type: ignore[attr-defined]
    assert winner.signature  # type: ignore[attr-defined]
    assert winner.expires_at > winner.issued_at  # type: ignore[attr-defined]
    assert len(env.authority.active_leases()) == 1
    status = env.authority.registration_status()
    assert status.active_lease_ids == (winner.lease_id,)  # type: ignore[attr-defined]
    # further claimant is refused while the winner holds the right
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.acquire(
            binding(session_id="sess-3", actor_id="worker-3"),
            "t1",
            "S1",
            0,
            1,
            request_id="req-3",
        )
    assert_denied(excinfo.value, "LEASE_HELD")
    kinds = [event["kind"] for event in env.authority.events()]
    assert kinds.count("lease.acquired") == 1


# ---------------------------------------------------------------------------
# N2 · Renew: expired / old round / old session rejected (INV-2)
# ---------------------------------------------------------------------------


def test_renew_expired_or_old_round_rejected(tmp_path: Path) -> None:
    # Positive renew, idempotent replay of the original expiry point, expiry.
    env = make_env(tmp_path / "expired", tasks=[make_task("t1")])
    lease = env.authority.acquire(env.binding, "t1", "S1", 0, 1, request_id="acq-1", ttl_seconds=60)
    env.clock.advance(10)
    renewed = env.authority.renew(env.binding, lease, 1, request_id="ren-1", ttl_seconds=60)
    assert renewed.fence == lease.fence
    assert renewed.expires_at > lease.expires_at
    assert renewed.signature != lease.signature
    env.clock.advance(5)
    replay = env.authority.renew(env.binding, lease, 1, request_id="ren-1", ttl_seconds=60)
    assert replay.expires_at == renewed.expires_at
    # a stale credential from before renewal cannot be reused for a new renew
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.renew(env.binding, lease, 1, request_id="ren-2", ttl_seconds=60)
    assert_denied(excinfo.value, "STALE_CREDENTIAL")
    # write-point clock expiry rejects renew
    env.clock.advance(200)
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.renew(env.binding, renewed, 1, request_id="ren-expired", ttl_seconds=60)
    assert_denied(excinfo.value, "EXPIRED")
    # late heartbeat is observation only and never extends the lease
    expiry_before = env.authority.active_leases()[0].expires_at
    hb = env.authority.heartbeat(env.binding, lease_id=renewed.lease_id)
    assert hb.observation_only is True
    assert hb.renewed is False
    assert hb.status == "EXPIRED"
    assert env.authority.active_leases()[0].expires_at == expiry_before

    # Old round rejected.
    env_round = make_env(tmp_path / "old-round", tasks=[make_task("t1")])
    lease_round = env_round.authority.acquire(
        env_round.binding, "t1", "S1", 0, 1, request_id="acq-r", ttl_seconds=600
    )
    env_round.catalog.update("t1", round=1, revision=2)
    with pytest.raises(AuthorityError) as excinfo:
        env_round.authority.renew(
            env_round.binding, lease_round, 1, request_id="ren-r", ttl_seconds=600
        )
    assert_denied(excinfo.value, "OLD_ROUND")

    # Old stage rejected.
    env_stage = make_env(tmp_path / "old-stage", tasks=[make_task("t1")])
    lease_stage = env_stage.authority.acquire(
        env_stage.binding, "t1", "S1", 0, 1, request_id="acq-s", ttl_seconds=600
    )
    env_stage.catalog.update("t1", stage="S2", revision=2)
    with pytest.raises(AuthorityError) as excinfo:
        env_stage.authority.renew(
            env_stage.binding, lease_stage, 1, request_id="ren-s", ttl_seconds=600
        )
    assert_denied(excinfo.value, "OLD_STAGE")

    # Reconnected / old session rejected; its heartbeat is observation only.
    env_session = make_env(tmp_path / "old-session", tasks=[make_task("t1")])
    lease_session = env_session.authority.acquire(
        env_session.binding, "t1", "S1", 0, 1, request_id="acq-x", ttl_seconds=600
    )
    old_session = binding(session_id="sess-old")
    with pytest.raises(AuthorityError) as excinfo:
        env_session.authority.renew(
            old_session, lease_session, 1, request_id="ren-x", ttl_seconds=600
        )
    assert_denied(excinfo.value, "OLD_SESSION")
    hb_old = env_session.authority.heartbeat(old_session, lease_id=lease_session.lease_id)
    assert hb_old.observation_only is True
    assert hb_old.renewed is False
    assert hb_old.status == "OLD_SESSION"
    still = env_session.authority.active_leases()[0]
    assert still.expires_at == lease_session.expires_at


# ---------------------------------------------------------------------------
# N3 · Yield: refuses until issued actions are drained (INV-5)
# ---------------------------------------------------------------------------


def test_yield_refuses_until_drained(tmp_path: Path) -> None:
    env = make_env(tmp_path / "yield", tasks=[make_task("t1")])
    b1 = env.binding
    b2 = binding(session_id="sess-2", actor_id="worker-2")
    lease = env.authority.acquire(b1, "t1", "S1", 0, 1, request_id="acq-y", ttl_seconds=600)
    action = env.authority.record_external_action(b1, lease, "act-1", target="artifact://A/e1")
    assert action.state == "pending"
    assert action.op_id.startswith("OP-")
    pending = make_checkpoint(in_flight_actions=(InFlightAction("act-1", state="pending"),))
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.yield_lease(b1, lease, pending, request_id="yield-1")
    assert_denied(excinfo.value, "NOT_DRAINED")
    assert len(env.authority.active_leases()) == 1
    # no new right is issued while the undrained lease is still active
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.acquire(b2, "t1", "S1", 0, 1, request_id="acq-other")
    assert_denied(excinfo.value, "LEASE_HELD")
    # another session cannot confirm the old operation id
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.confirm_external_action(b2, lease, "act-1", evidence="forged")
    assert_denied(excinfo.value, "OLD_SESSION")
    # checkpoint claiming confirmed cannot override the registry pending state
    claimed = make_checkpoint(in_flight_actions=(InFlightAction("act-1", state="confirmed"),))
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.yield_lease(b1, lease, claimed, request_id="yield-2")
    assert_denied(excinfo.value, "NOT_DRAINED")
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.yield_lease(
            b1, lease, make_checkpoint(drain_confirmed=False), request_id="yield-3"
        )
    assert_denied(excinfo.value, "NOT_DRAINED")
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.yield_lease(b1, lease, make_checkpoint(diff_digest=""), request_id="yield-4")
    assert_denied(excinfo.value, "CHECKPOINT_INCOMPLETE")
    # explicit confirmation by the same executor drains the action
    confirmed = env.authority.confirm_external_action(
        b1, lease, "act-1", evidence="receipt:sha256:ok"
    )
    assert confirmed.state == "confirmed"
    assert confirmed.evidence == "receipt:sha256:ok"
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.yield_lease(b1, lease, pending, request_id="yield-5")
    assert_denied(excinfo.value, "NOT_DRAINED")
    drained = make_checkpoint(in_flight_actions=(InFlightAction("act-1", state="confirmed"),))
    receipt = env.authority.yield_lease(
        b1,
        lease,
        drained,
        target="worker-2@machine-b",
        request_id="yield-6",
    )
    assert receipt.handoff_id.startswith("HO-")
    assert receipt.lease_fence == lease.fence
    assert receipt.fence > lease.fence
    assert receipt.confirmed_action_ids == ("act-1",)
    assert receipt.untracked_files == ("scratch/notes.md",)
    assert receipt.object_refs[0].logical_id == "artifact://A/e1"
    assert receipt.results == ("result:t1",)
    assert receipt.target == "worker-2@machine-b"
    assert len(env.authority.active_leases()) == 0
    # lost response: handoff lookup and idempotent replay
    looked = env.authority.lookup_handoff(handoff_id=receipt.handoff_id)
    assert looked is not None
    assert looked.handoff_id == receipt.handoff_id
    assert looked.checkpoint["diff_digest"] == "sha256:diff"
    assert env.authority.lookup_handoff(task_id="t1").handoff_id == receipt.handoff_id
    assert env.authority.lookup_handoff(lease_id=lease.lease_id).handoff_id == receipt.handoff_id
    replay = env.authority.yield_lease(
        b1,
        lease,
        drained,
        target="worker-2@machine-b",
        request_id="yield-6",
    )
    assert replay.idempotent_replay is True
    assert replay.handoff_id == receipt.handoff_id
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.yield_lease(
            b1,
            lease,
            make_checkpoint(diff_digest="sha256:other"),
            target="worker-2@machine-b",
            request_id="yield-6",
        )
    assert_denied(excinfo.value, "CONFLICT")
    # the old credential is released for writes and renew
    request = make_write_request(lease)
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.verify_managed_write(b1, lease, request)
    assert_denied(excinfo.value, "LEASE_RELEASED")
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.renew(b1, lease, 1, request_id="ren-old")
    assert_denied(excinfo.value, "LEASE_RELEASED")
    # drained yield allows the successor to acquire with a higher fence
    lease2 = env.authority.acquire(b2, "t1", "S1", 0, 1, request_id="acq-new", ttl_seconds=600)
    assert lease2.fence > receipt.fence
    # the successor must not redo the already confirmed operation id
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.record_external_action(b2, lease2, "act-1", target="artifact://A/e1")
    assert_denied(excinfo.value, "ACTION_ALREADY_RECORDED")


# ---------------------------------------------------------------------------
# N4 · MoveHome: retired, target, challenge and generation checks (INV-5)
# ---------------------------------------------------------------------------


def test_move_home_requires_retired_and_unique_challenge(tmp_path: Path) -> None:
    t1 = make_task("t1")
    watermark = Watermark(2, "sha256:snap2")
    source_home = HomeBinding("proj-A", "machine-a", 0)
    ch_main = "0123456789abcdef0123456789abcdef"
    ch_other = "fedcba9876543210fedcba9876543210"

    def target_for(
        base: Path,
        *,
        machine: str = "machine-b",
        project: str = "proj-A",
        observed: Watermark | None = watermark,
        protected: Path | None = None,
        project_dir: Path | None = None,
    ) -> TargetBinding:
        return TargetBinding(
            project_id=project,
            machine_id=machine,
            protected_dir=protected or (base / "target-protected"),
            project_dir=(project_dir if project_dir is not None else (base / "target-project")),
            observed_watermark=observed,
        )

    def new_source(base: Path):
        return make_env(
            base / "source",
            tasks=[t1],
            machine_id="machine-a",
            session_id="sess-a",
        )

    def quiesce(source):
        lease = source.authority.acquire(
            source.binding,
            "t1",
            "S1",
            0,
            1,
            request_id="acq-q",
            ttl_seconds=600,
        )
        receipt = source.authority.yield_lease(
            source.binding,
            lease,
            make_checkpoint(),
            request_id="yield-q",
        )
        return lease, receipt

    def target_service(base: Path, *, machine: str = "machine-b", tasks=None):
        return AuthorityService(
            "proj-A",
            base / "target-project",
            base / "target-protected",
            machine,
            catalog=MemoryTaskCatalog(tasks or [t1]),
            clock=ManualClock(START),
        )

    # ---- preconditions and deformations without state change ----
    base = tmp_path / "validation"
    source = new_source(base)
    target = target_for(base)
    active_lease = source.authority.acquire(
        source.binding, "t1", "S1", 0, 1, request_id="acq-v", ttl_seconds=600
    )
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.move_home(source_home, target, ch_main, watermark)
    assert_denied(excinfo.value, "SOURCE_NOT_QUIESCENT")
    source.authority.yield_lease(
        source.binding, active_lease, make_checkpoint(), request_id="yield-v"
    )
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.move_home(
            source_home,
            target,
            ch_main,
            watermark,
            in_flight_actions=(InFlightAction("op-1", state="pending"),),
        )
    assert_denied(excinfo.value, "NOT_DRAINED")
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.move_home(source_home, target, "short", watermark)
    assert_denied(excinfo.value, "CHALLENGE_INVALID")
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.move_home(
            source_home, target_for(base, project="proj-B"), ch_main, watermark
        )
    assert_denied(excinfo.value, "PROJECT_MISMATCH")
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.move_home(
            source_home,
            target_for(
                base,
                machine="machine-a",
                protected=base / "other-protected",
                project_dir=base / "other-project",
            ),
            ch_main,
            watermark,
        )
    assert_denied(excinfo.value, "TARGET_INVALID")
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.move_home(
            source_home,
            target_for(base, protected=source.project_dir / "protected"),
            ch_main,
            watermark,
        )
    assert_denied(excinfo.value, "REGISTRATION_UNSAFE")
    for observed, expected in (
        (Watermark(1, "sha256:snap1"), "STALE_SNAPSHOT"),
        (Watermark(2, "sha256:other"), "WATERMARK_MISMATCH"),
        (None, "STALE_SNAPSHOT"),
    ):
        with pytest.raises(AuthorityError) as excinfo:
            source.authority.move_home(
                source_home,
                target_for(base, observed=observed),
                ch_main,
                watermark,
            )
        assert_denied(excinfo.value, expected)
    existing_base = tmp_path / "validation-target-existing"
    existing_target = make_env(
        existing_base,
        tasks=[t1],
        machine_id="machine-b",
        session_id="sess-b",
    )
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.move_home(
            source_home,
            target_for(
                existing_base,
                protected=existing_target.protected_dir,
                project_dir=existing_target.project_dir,
            ),
            ch_main,
            watermark,
        )
    assert_denied(excinfo.value, "TARGET_ALREADY_ACTIVE")
    assert source.authority.registration_status().state == "active"
    assert source.authority.list_moves() == ()

    # ---- breakpoint: crash after seal (before transfer) ----
    base_seal = tmp_path / "after-seal"
    source = new_source(base_seal)
    target = target_for(base_seal)
    quiesce(source)
    crashed_seal: list[str] = []

    def hook_seal(phase: str) -> None:
        if phase == "after_seal" and not crashed_seal:
            crashed_seal.append(phase)
            raise InjectedCrash(phase)

    with pytest.raises(InjectedCrash):
        source.authority.move_home(source_home, target, ch_main, watermark, fault_hook=hook_seal)
    assert crashed_seal == ["after_seal"]
    assert source.authority.registration_status().state == "sealed"
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.acquire(binding(session_id="sess-after"), "t1", "S1", 0, 1)
    assert_denied(excinfo.value, "HOME_SEALED")
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.move_home(source_home, target, ch_other, watermark)
    assert_denied(excinfo.value, "HOME_SEALED")
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.reissue_retire_credential(source_home, target)
    assert_denied(excinfo.value, "NOT_RETIRED")
    pre_target = target_service(base_seal)
    assert pre_target.registration_status().state == "uninitialized"
    with pytest.raises(AuthorityError) as excinfo:
        pre_target.acquire(
            binding(machine_id="machine-b", session_id="sess-b"),
            "t1",
            "S1",
            0,
            1,
        )
    assert_denied(excinfo.value, "HOME_NOT_ACTIVE")
    receipt_seal = source.authority.move_home(source_home, target, ch_main, watermark)
    assert receipt_seal.state == "activated"
    assert receipt_seal.resumed is True
    assert receipt_seal.activated_generation == 1
    assert receipt_seal.source_generation == 0
    assert receipt_seal.watermark == watermark
    assert receipt_seal.seal_id and receipt_seal.retire_id

    # ---- breakpoint: crash after retirement before activation ----
    base_retire = tmp_path / "after-retire"
    source = new_source(base_retire)
    target = target_for(base_retire)
    old_lease, _ = quiesce(source)
    crashed_retire: list[str] = []

    def hook_retire(phase: str) -> None:
        if phase == "after_retire" and not crashed_retire:
            crashed_retire.append(phase)
            raise InjectedCrash(phase)

    with pytest.raises(InjectedCrash):
        source.authority.move_home(source_home, target, ch_main, watermark, fault_hook=hook_retire)
    assert source.authority.registration_status().state == "retired"
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.acquire(source.binding, "t1", "S1", 0, 1, request_id="acq-after-retire")
    assert_denied(excinfo.value, "HOME_RETIRED")
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.managed_write(
            source.binding, old_lease, make_write_request(old_lease), lambda: "x"
        )
    assert_denied(excinfo.value, "HOME_RETIRED")
    retire_cred = source.authority.reissue_retire_credential(source_home, target)
    assert retire_cred.retire_id
    assert source.authority.verify_retire_credential(retire_cred) is True
    other_target = target_for(
        tmp_path / "other-target",
        machine="machine-c",
        protected=tmp_path / "other-target" / "target-protected",
    )
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.reissue_retire_credential(source_home, other_target)
    assert_denied(excinfo.value, "TARGET_MISMATCH")
    t_pre = target_service(base_retire)
    assert t_pre.registration_status().state == "uninitialized"
    with pytest.raises(AuthorityError) as excinfo:
        t_pre.acquire(
            binding(machine_id="machine-b", session_id="sess-b"),
            "t1",
            "S1",
            0,
            1,
        )
    assert_denied(excinfo.value, "HOME_NOT_ACTIVE")
    changed_watermark = Watermark(3, "sha256:snap3")
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.move_home(
            source_home,
            target_for(base_retire, observed=changed_watermark),
            ch_main,
            changed_watermark,
        )
    assert_denied(excinfo.value, "CHALLENGE_REUSED")
    receipt_retire = source.authority.move_home(source_home, target, ch_main, watermark)
    assert receipt_retire.state == "activated"
    assert receipt_retire.resumed is True
    assert receipt_retire.retire_id == retire_cred.retire_id
    assert receipt_retire.retire_credential is not None
    assert receipt_retire.retire_credential.retire_id == retire_cred.retire_id
    assert source.authority.registration_status().state == "retired"

    # ---- breakpoint: crash after target activation (receipt lost) ----
    base_act = tmp_path / "after-activation"
    source = new_source(base_act)
    target = target_for(base_act)
    quiesce(source)
    crashed_act: list[str] = []

    def hook_act(phase: str) -> None:
        if phase == "after_target_activation" and not crashed_act:
            crashed_act.append(phase)
            raise InjectedCrash(phase)

    with pytest.raises(InjectedCrash):
        source.authority.move_home(source_home, target, ch_main, watermark, fault_hook=hook_act)
    assert crashed_act == ["after_target_activation"]
    assert source.authority.registration_status().state == "retired"
    moves = source.authority.list_moves()
    assert len(moves) == 1 and moves[0]["state"] == "retired"
    t_activated = target_service(base_act)
    t_status = t_activated.registration_status()
    assert t_status.state == "active"
    assert t_status.home_generation == 1
    receipt_act = source.authority.move_home(source_home, target, ch_main, watermark)
    assert receipt_act.state == "activated"
    assert receipt_act.resumed is True
    assert receipt_act.activated_generation == 1
    assert source.authority.list_moves()[0]["state"] == "activated"
    replay_act = source.authority.move_home(source_home, target, ch_main, watermark)
    assert replay_act.idempotent_replay is True
    assert replay_act.move_id == receipt_act.move_id
    assert replay_act.retire_id == receipt_act.retire_id

    # ---- positive takeover, unique challenge and old-generation replay ----
    base_pos = tmp_path / "positive"
    source = new_source(base_pos)
    target = target_for(base_pos)
    old_lease, _ = quiesce(source)
    receipt = source.authority.move_home(source_home, target, ch_main, watermark)
    assert receipt.state == "activated"
    assert receipt.activated_generation == 1
    assert receipt.idempotent_replay is False
    assert receipt.resumed is False
    assert source.authority.registration_status().state == "retired"
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.acquire(binding(session_id="sess-new"), "t1", "S1", 0, 1)
    assert_denied(excinfo.value, "HOME_RETIRED")
    replay = source.authority.move_home(source_home, target, ch_main, watermark)
    assert replay.idempotent_replay is True
    assert replay.move_id == receipt.move_id
    other_target = target_for(
        tmp_path / "positive-other",
        machine="machine-c",
        protected=tmp_path / "positive-other" / "target-protected",
        project_dir=tmp_path / "positive-other" / "target-project",
    )
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.move_home(source_home, other_target, ch_main, watermark)
    assert_denied(excinfo.value, "CHALLENGE_REUSED")
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.move_home(
            HomeBinding("proj-A", "machine-a", 1),
            target,
            ch_other,
            watermark,
        )
    assert_denied(excinfo.value, "OLD_GENERATION")
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.move_home(source_home, other_target, ch_other, watermark)
    assert_denied(excinfo.value, "HOME_RETIRED")
    target_svc = target_service(base_pos)
    binding_b = binding(machine_id="machine-b", session_id="sess-b")
    with pytest.raises(AuthorityError) as excinfo:
        target_svc.verify_managed_write(binding_b, old_lease, make_write_request(old_lease))
    assert_denied(excinfo.value, "CREDENTIAL_INVALID")
    with pytest.raises(AuthorityError) as excinfo:
        target_svc.acquire(
            binding(
                project_id="proj-A",
                machine_id="machine-a",
                session_id="sess-a",
            ),
            "t1",
            "S1",
            0,
            1,
        )
    assert_denied(excinfo.value, "MACHINE_MISMATCH")
    new_lease = target_svc.acquire(
        binding_b, "t1", "S1", 0, 1, request_id="acq-target", ttl_seconds=600
    )
    assert new_lease.home_generation == 1
    assert new_lease.fence > old_lease.fence
    assert len(target_svc.active_leases()) == 1
    written = target_svc.managed_write(
        binding_b,
        new_lease,
        make_write_request(new_lease, request_id="write-target"),
        lambda: "ok",
    )
    assert written.result == "ok"


# ---------------------------------------------------------------------------
# N5 · Managed write rejects any mismatched tuple or self-reported identity
# ---------------------------------------------------------------------------


def test_managed_write_rejects_mismatched_tuple(tmp_path: Path) -> None:
    t1 = make_task("t1", paths=("src/a.py", "src/shared.py"))
    t2 = make_task("t2", paths=("src/b.py",))
    env = make_env(tmp_path / "managed", tasks=[t1, t2])
    b1 = env.binding
    lease = env.authority.acquire(b1, "t1", "S1", 0, 1, request_id="acq-m", ttl_seconds=600)
    request = make_write_request(lease, paths=("src/a.py",))
    executed: list[str] = []
    receipt = env.authority.managed_write(
        b1, lease, request, lambda: executed.append("write") or "written"
    )
    assert receipt.executed is True
    assert receipt.result == "written"
    assert executed == ["write"]
    assert receipt.grant.lease_id == lease.lease_id
    assert receipt.grant.fence == lease.fence
    assert receipt.grant.paths == ("src/a.py",)
    grant = env.authority.verify_managed_write(b1, lease, request)
    assert grant.task_id == "t1" and grant.operation == "write"

    def denied(
        candidate: object,
        expected_code: str,
        *,
        lease_obj: object = lease,
        bind: object = b1,
        reason: str | None = None,
    ) -> None:
        called: list[str] = []
        with pytest.raises(AuthorityError) as excinfo:
            env.authority.managed_write(
                bind,  # type: ignore[arg-type]
                lease_obj,  # type: ignore[arg-type]
                candidate,  # type: ignore[arg-type]
                lambda: called.append("x"),
            )
        assert_denied(excinfo.value, expected_code, reason=reason)
        assert called == []

    # self-reported identity fields are never trusted
    denied(
        make_write_request(lease, claimed_role="manager"),
        "SELF_REPORTED_IDENTITY",
    )
    denied(
        make_write_request(lease, claimed_session="sess-old"),
        "SELF_REPORTED_IDENTITY",
    )
    denied(
        make_write_request(lease, claimed_owner="manager"),
        "SELF_REPORTED_IDENTITY",
    )
    denied(
        make_write_request(lease, claimed_project="proj-B"),
        "SELF_REPORTED_IDENTITY",
    )
    # trusted role not authorized for execution writes
    denied(
        make_write_request(lease),
        "ROLE_MISMATCH",
        bind=binding(role="manager"),
    )
    # each bound tuple field mismatched in turn
    denied(make_write_request(lease, task_id="t2"), "TUPLE_MISMATCH")
    denied(make_write_request(lease, stage="S2"), "STAGE_MISMATCH")
    denied(make_write_request(lease, round=1), "ROUND_MISMATCH")
    denied(make_write_request(lease, fence=lease.fence + 1), "FENCE_MISMATCH")
    denied(make_write_request(lease, fence=lease.fence - 1), "FENCE_MISMATCH")
    denied(
        make_write_request(lease, scope_digest="0" * 64),
        "SCOPE_DIGEST_MISMATCH",
    )
    denied(make_write_request(lease, revision=2), "STALE_REV")
    denied(make_write_request(lease, project_id="proj-B"), "PROJECT_MISMATCH")
    denied(
        make_write_request(lease, paths=("src/other.py",)),
        "PATH_OUT_OF_SCOPE",
    )
    denied(
        make_write_request(lease, paths=("../escape.py",)),
        "PATH_INVALID",
    )
    # old session cannot use this credential
    denied(
        make_write_request(lease),
        "OLD_SESSION",
        bind=binding(session_id="sess-2", actor_id="worker-2"),
    )
    # tampered credential body / signature
    tampered = dict(lease.to_dict())
    tampered["fence"] = lease.fence + 5
    denied(
        make_write_request(lease),
        "CREDENTIAL_INVALID",
        lease_obj=tampered,
    )
    tampered_sig = dict(lease.to_dict())
    tampered_sig["signature"] = "0" * 64
    denied(
        make_write_request(lease),
        "CREDENTIAL_INVALID",
        lease_obj=tampered_sig,
    )
    # path conflict with an open task is re-checked on every managed write
    env.catalog.update("t2", scope_paths=("src/shared.py",))
    denied(
        make_write_request(lease, paths=("src/shared.py",), request_id="w-conflict"),
        "PATH_CONFLICT",
    )
    env.catalog.update("t2", scope_paths=("src/b.py",))
    second = env.authority.managed_write(
        b1,
        lease,
        make_write_request(lease, paths=("src/shared.py",), request_id="w-shared"),
        lambda: "ok-2",
    )
    assert second.result == "ok-2"
    # old lease is released after drained yield
    env.authority.yield_lease(b1, lease, make_checkpoint(), request_id="yield-m")
    denied(make_write_request(lease, request_id="w-old"), "LEASE_RELEASED")
    # expired lease rejects writes according to the write-point clock
    b2 = binding(session_id="sess-2", actor_id="worker-2")
    fresh = env.authority.acquire(b2, "t1", "S1", 0, 1, request_id="acq-exp", ttl_seconds=30)
    env.clock.advance(31)
    called: list[str] = []
    with pytest.raises(AuthorityError) as excinfo:
        env.authority.managed_write(
            b2,
            fresh,
            make_write_request(fresh, request_id="w-expired"),
            lambda: called.append("x"),
        )
    assert_denied(excinfo.value, "EXPIRED")
    assert called == []


# ---------------------------------------------------------------------------
# N6 · Rebuild and old records never grant authority (INV-4 / INV-5)
# ---------------------------------------------------------------------------


def test_rebuild_and_old_records_grant_no_authority(tmp_path: Path) -> None:
    t1 = make_task("t1")
    snapshot = {
        "schema": "snapshot-v1",
        "projectId": "proj-A",
        "snapshotId": "snap-2",
        "revision": 2,
        "business": {"targets": ["g1"], "openWork": ["t1"]},
    }
    source = make_env(
        tmp_path / "source",
        tasks=[t1],
        machine_id="machine-a",
        session_id="sess-1",
    )
    old_lease = source.authority.acquire(
        source.binding, "t1", "S1", 0, 1, request_id="acq-old", ttl_seconds=600
    )
    action = source.authority.record_external_action(
        source.binding, old_lease, "act-recovery", target="artifact://A/e9"
    )
    assert action.state == "pending"
    old_events = source.authority.events()

    # ---- fresh machine: rebuild and old records grant nothing ----
    target = make_env(
        tmp_path / "target",
        tasks=[t1],
        machine_id="machine-b",
        initialize=False,
        session_id="sess-b",
    )
    tb = target.binding
    rebuild = target.authority.rebuild_view(tb, snapshot)
    assert rebuild.read_only is True
    assert rebuild.authority_granted is False
    assert rebuild.leases == ()
    assert rebuild.requires_handoff is True
    assert target.authority.registration_status().state == "uninitialized"
    with pytest.raises(AuthorityError) as excinfo:
        target.authority.acquire(tb, "t1", "S1", 0, 1)
    assert_denied(excinfo.value, "HOME_NOT_ACTIVE")
    with pytest.raises(AuthorityError) as excinfo:
        target.authority.rebuild_view(tb, snapshot, target_empty=False)
    assert_denied(excinfo.value, "TARGET_INVALID")
    with pytest.raises(AuthorityError) as excinfo:
        target.authority.rebuild_view(tb, {**snapshot, "projectId": "proj-B"})
    assert_denied(excinfo.value, "PROJECT_MISMATCH")
    embedded = {
        **snapshot,
        "leases": [old_lease.to_dict()],
        "heartbeat": {"lease_id": old_lease.lease_id},
        "execution_credential": old_lease.to_dict(),
        "events": old_events[:1],
    }
    with pytest.raises(AuthorityError) as excinfo:
        target.authority.rebuild_view(tb, embedded)
    assert_denied(excinfo.value, "CREDENTIAL_IN_SNAPSHOT")
    manifest = target.authority.verify_business_manifest(tb, "sha256:manifest")
    assert manifest.read_only is True
    assert manifest.authority_granted is False
    # old lease credential and heartbeat have no authority on the fresh machine
    with pytest.raises(AuthorityError) as excinfo:
        target.authority.verify_managed_write(tb, old_lease, make_write_request(old_lease))
    assert_denied(excinfo.value, "CREDENTIAL_INVALID")
    with pytest.raises(AuthorityError) as excinfo:
        target.authority.renew(tb, old_lease, 1, request_id="ren-old-target")
    assert_denied(excinfo.value, "CREDENTIAL_INVALID")
    hb = target.authority.heartbeat(tb, lease_id=old_lease.lease_id)
    assert hb.observation_only is True
    assert hb.renewed is False
    assert hb.status == "HOME_NOT_ACTIVE"
    assert target.authority.active_leases() == ()

    def recovery_denied(
        evidence: RecoveryEvidence,
        expected: str,
        *,
        reason: str | None = None,
    ) -> None:
        with pytest.raises(AuthorityError) as excinfo:
            target.authority.recover_authority(tb, evidence)
        assert_denied(excinfo.value, expected, reason=reason)
        assert target.authority.registration_status().state == "uninitialized"

    base_evidence = {
        "mode": "fresh_machine",
        "business_manifest_digest": "sha256:manifest",
    }
    recovery_denied(
        RecoveryEvidence(
            **base_evidence,
            git_commit="f533690cef5e6197ccafe9821da4b11ffa355924",
        ),
        "INVALID_AUTHORITY_SOURCE",
    )
    recovery_denied(
        RecoveryEvidence(
            **base_evidence,
            proof_kind="old_lease",
            old_leases=(old_lease.to_dict(),),
        ),
        "INVALID_AUTHORITY_SOURCE",
    )
    recovery_denied(
        RecoveryEvidence(
            **base_evidence,
            proof_kind="old_heartbeat",
            old_heartbeats=({"lease_id": old_lease.lease_id},),
        ),
        "INVALID_AUTHORITY_SOURCE",
    )
    recovery_denied(
        RecoveryEvidence(
            **base_evidence,
            proof_kind="old_event",
            old_events=old_events[:2],
        ),
        "INVALID_AUTHORITY_SOURCE",
    )
    recovery_denied(
        RecoveryEvidence(
            **base_evidence,
            proof_kind="business_snapshot",
            old_snapshot=snapshot,
        ),
        "INVALID_AUTHORITY_SOURCE",
    )
    recovery_denied(
        RecoveryEvidence(
            **base_evidence,
            proof_kind="handoff",
            handoff_id="HO-fake",
        ),
        "HANDOFF_NOT_REGISTERED",
    )
    recovery_denied(
        RecoveryEvidence(
            **base_evidence,
            old_snapshot=embedded,
        ),
        "CREDENTIAL_IN_SNAPSHOT",
    )
    ignored_recovery = target.authority.recover_authority(
        tb,
        RecoveryEvidence(
            **base_evidence,
            old_leases=(old_lease.to_dict(),),
            old_heartbeats=({"lease_id": old_lease.lease_id},),
            old_events=old_events,
            old_snapshot=snapshot,
        ),
    )
    assert ignored_recovery.read_only is True
    assert ignored_recovery.authority_granted is False
    assert ignored_recovery.generation_before == 0
    assert ignored_recovery.generation_after == 0
    assert any(item.startswith("old_leases:") for item in ignored_recovery.ignored_old_records)
    assert any(item.startswith("old_heartbeats:") for item in ignored_recovery.ignored_old_records)
    assert any(item.startswith("old_events:") for item in ignored_recovery.ignored_old_records)
    assert "old_snapshot" in ignored_recovery.ignored_old_records
    with pytest.raises(AuthorityError) as excinfo:
        target.authority.acquire(tb, "t1", "S1", 0, 1, request_id="acq-still")
    assert_denied(excinfo.value, "HOME_NOT_ACTIVE")

    # ---- fresh machine: old-end isolation proof activates a new generation ----
    env2 = make_env(
        tmp_path / "target2",
        tasks=[t1],
        machine_id="machine-b2",
        initialize=False,
        session_id="sess-b2",
    )
    b2 = env2.binding
    with pytest.raises(AuthorityError) as excinfo:
        env2.authority.recover_authority(
            b2,
            RecoveryEvidence(
                **base_evidence,
                proof_kind="old_end_isolation",
                proof="",
                source_generation=0,
            ),
        )
    assert_denied(excinfo.value, "PROOF_INCOMPLETE")
    with pytest.raises(AuthorityError) as excinfo:
        env2.authority.recover_authority(
            b2,
            RecoveryEvidence(
                **base_evidence,
                proof_kind="old_end_isolation",
                proof="sha256:isolation",
                source_generation=0,
                unknown_external_actions=("op-unknown",),
            ),
        )
    assert_denied(excinfo.value, "UNCERTAIN", reason="unknown_external_actions")
    assert env2.authority.registration_status().state == "uninitialized"
    isolation = env2.authority.recover_authority(
        b2,
        RecoveryEvidence(
            **base_evidence,
            proof_kind="old_end_isolation",
            proof="sha256:isolation",
            source_generation=0,
        ),
    )
    assert isolation.read_only is False
    assert isolation.authority_granted is True
    assert isolation.generation_after == 1
    lease_b2 = env2.authority.acquire(b2, "t1", "S1", 0, 1, request_id="acq-b2", ttl_seconds=600)
    assert lease_b2.home_generation == 1
    with pytest.raises(AuthorityError) as excinfo:
        env2.authority.verify_managed_write(b2, old_lease, make_write_request(old_lease))
    assert_denied(excinfo.value, "CREDENTIAL_INVALID")

    # ---- single-machine in-place restore: protected registration + writer ----
    before_fresh = source.authority.verify_freshness()
    digest_before = before_fresh.marker_digest
    marker_path = Path(source.authority.paths["marker_path"])
    assert str(marker_path).startswith(str(source.protected_dir))
    old_marker_text = marker_path.read_text(encoding="utf-8")
    base_evidence = {
        "mode": "single_machine",
        "business_manifest_digest": "sha256:manifest",
    }
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.recover_authority(
            source.binding,
            RecoveryEvidence(**base_evidence, exclusive_writer=False),
        )
    assert_denied(excinfo.value, "EXCLUSIVE_WRITER_REQUIRED")
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.recover_authority(
            source.binding,
            RecoveryEvidence(
                **base_evidence,
                exclusive_writer=True,
                unknown_external_actions=("op-unknown",),
            ),
        )
    assert_denied(excinfo.value, "UNCERTAIN", reason="unknown_external_actions")
    with source.authority.hold_writer_lock():
        with pytest.raises(AuthorityError) as excinfo:
            source.authority.recover_authority(
                source.binding,
                RecoveryEvidence(**base_evidence, exclusive_writer=True),
            )
        assert_denied(excinfo.value, "BUSY")
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.recover_authority(
            source.binding,
            RecoveryEvidence(
                **base_evidence,
                exclusive_writer=True,
                observed_marker_digest=digest_before,
            ),
        )
    assert_denied(excinfo.value, "UNCERTAIN", reason="unconfirmed_side_effects")
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.recover_authority(
            source.binding,
            RecoveryEvidence(
                **base_evidence,
                exclusive_writer=True,
                observed_marker_digest="deadbeef",
                side_effects=(SideEffectCheck("act-recovery", "confirmed"),),
            ),
        )
    assert_denied(excinfo.value, "UNCERTAIN", reason="registration_stale")
    recovery = source.authority.recover_authority(
        source.binding,
        RecoveryEvidence(
            **base_evidence,
            exclusive_writer=True,
            observed_marker_digest=digest_before,
            side_effects=(SideEffectCheck("act-recovery", "confirmed"),),
            old_leases=(old_lease.to_dict(),),
            old_heartbeats=({"lease_id": old_lease.lease_id},),
            old_events=old_events,
            old_snapshot=snapshot,
        ),
    )
    assert recovery.read_only is False
    assert recovery.authority_granted is True
    assert recovery.generation_before == 0
    assert recovery.generation_after == 1
    assert recovery.fence_after > recovery.fence_before
    assert recovery.revoked_lease_ids == (old_lease.lease_id,)
    assert recovery.marker_digest != digest_before
    assert any(item.startswith("old_leases:") for item in recovery.ignored_old_records)
    assert any(item.startswith("old_heartbeats:") for item in recovery.ignored_old_records)
    assert any(item.startswith("old_events:") for item in recovery.ignored_old_records)
    assert "old_snapshot" in recovery.ignored_old_records
    # all old execution credentials are void after the generation bump
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.renew(source.binding, old_lease, 1, request_id="ren-after")
    assert_denied(excinfo.value, "OLD_GENERATION")
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.managed_write(
            source.binding,
            old_lease,
            make_write_request(old_lease),
            lambda: "x",
        )
    assert_denied(excinfo.value, "OLD_GENERATION")
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.verify_managed_write(
            source.binding, old_lease, make_write_request(old_lease)
        )
    assert_denied(excinfo.value, "OLD_GENERATION")
    hb_old = source.authority.heartbeat(source.binding, lease_id=old_lease.lease_id)
    assert hb_old.observation_only is True
    assert hb_old.renewed is False
    assert hb_old.status == "REVOKED"
    # restored/stale protected marker stops issuance (freshness fail-closed)
    fresh_marker_text = marker_path.read_text(encoding="utf-8")
    marker_path.write_text(old_marker_text, encoding="utf-8")
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.acquire(
            binding(session_id="sess-new"),
            "t1",
            "S1",
            0,
            1,
            request_id="acq-stale",
        )
    assert_denied(excinfo.value, "UNCERTAIN", reason="registration_stale")
    with pytest.raises(AuthorityError) as excinfo:
        source.authority.verify_freshness()
    assert_denied(excinfo.value, "UNCERTAIN", reason="registration_stale")
    marker_path.write_text(fresh_marker_text, encoding="utf-8")
    # a fresh session on the recovered generation acquires and writes
    new_binding = binding(session_id="sess-new")
    new_lease = source.authority.acquire(
        new_binding, "t1", "S1", 0, 1, request_id="acq-new", ttl_seconds=600
    )
    assert new_lease.home_generation == 1
    assert new_lease.fence > old_lease.fence
    written = source.authority.managed_write(
        new_binding,
        new_lease,
        make_write_request(new_lease, request_id="write-new"),
        lambda: "ok",
    )
    assert written.executed is True
    assert written.result == "ok"

"""Hardening regression tests for S2 rework findings M1-M7 (R5-P3-T008)."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest
from test_upgrade_r5_support import (
    FaultRecorder,
    PowerLoss,
    host_session_evidence,
    make_actor,
    make_directory,
    make_inventory,
    make_service,
    snapshot,
    write_file,
)

from meta_flow.upgrade_r5 import (
    RevertCompatibility,
    UpgradeError,
    builtin_registry,
    normalize_observation,
)
from meta_flow.upgrade_r5 import errors as err
from meta_flow.upgrade_r5.digest import digest_bytes
from meta_flow.upgrade_r5.fsops import validate_identifier
from meta_flow.upgrade_r5.models import (
    TARGET_VERSION,
    Inventory,
    InventoryDirectory,
)
from meta_flow.upgrade_r5.state import LocalState


def _prepare(tmp_path: Path, registry, *, installed_version="1.3.8",
             directory_id="worker-1", with_docs=True, binding_target=None):
    directory = make_directory(
        tmp_path,
        directory_id=directory_id,
        installed_version=installed_version,
        with_business_docs=with_docs,
        binding_target=binding_target,
    )
    actor = make_actor()
    service = make_service(tmp_path, registry)
    service.register_inventory(make_inventory("inv-1", [directory]))
    plan = service.plan("inv-1", registry.target_digest(), actor=actor)
    return directory, actor, service, plan


# ---------------------------------------------------------------------------
# M1: identifier validation and state path containment
# ---------------------------------------------------------------------------


def test_unsafe_directory_id_rejected_by_adapter_and_state_paths(tmp_path: Path) -> None:
    registry = builtin_registry()
    directory = make_directory(tmp_path, directory_id="worker-safe", installed_version="1.3.8")
    observation = {
        "inventoryId": "inv-traversal",
        "directories": [
            {
                "directoryId": "../../../../escaped-state",
                "projectId": "meta-flow",
                "projectKind": "meta-flow",
                "installedVersion": "1.3.8",
                "root": directory.root,
            }
        ],
    }
    with pytest.raises(UpgradeError) as excinfo:
        normalize_observation(observation)
    assert excinfo.value.code == err.UNSAFE_IDENTIFIER

    bad = InventoryDirectory(
        directory_id="../../../../escaped-state",
        root=directory.root,
        role="worker",
        host="claude-code",
        project_id="meta-flow",
        project_kind="meta-flow",
        installed_version="1.3.8",
    )
    service = make_service(tmp_path, registry)
    with pytest.raises(UpgradeError) as excinfo2:
        service.register_inventory(Inventory(inventory_id="inv-bad", directories={bad.directory_id: bad}))
    assert excinfo2.value.code == err.UNSAFE_IDENTIFIER
    assert not (tmp_path / "state").exists()
    assert not (tmp_path / "escaped-state").exists()

    for unsafe in ("../x", "a/b", "a\\b", "..", ".", "", "/abs", "bad id"):
        with pytest.raises(UpgradeError):
            validate_identifier(unsafe)

    # Shared identifiers also enter state paths (`shared:<id>`).
    good = make_directory(tmp_path, directory_id="worker-shared", installed_version="1.3.8")
    good.shared_deps = ["../../evil-shared"]
    service2 = make_service(tmp_path, registry, state_name="state2")
    with pytest.raises(UpgradeError) as excinfo3:
        service2.register_inventory(make_inventory("inv-shared-bad", [good]))
    assert excinfo3.value.code == err.UNSAFE_IDENTIFIER

    state = LocalState(tmp_path / "state-safe")
    with pytest.raises(UpgradeError) as err_backup:
        state.backup_rel("runs/run-0001", "../../../../escaped-state", "CLAUDE.md")
    assert err_backup.value.code == err.UNSAFE_IDENTIFIER
    with pytest.raises(UpgradeError):
        state.staging_rel("runs/run-0001", "worker-1", "../../outside")
    with pytest.raises(UpgradeError):
        state.preserved_rel("runs/run-0001", "revert", "worker-1", "../../outside")
    with pytest.raises(UpgradeError) as err_abs:
        state.abs_path("../../escaped-state/x")
    assert err_abs.value.code == "UNSAFE_PATH"
    state.ensure_layout()
    assert sorted(p.name for p in (tmp_path / "state-safe").iterdir()) == ["locks", "runs"]


# ---------------------------------------------------------------------------
# M2: root validation / symlink root on Resume and Apply
# ---------------------------------------------------------------------------


def test_resume_and_revert_reject_symlink_swapped_root(tmp_path: Path) -> None:
    registry = builtin_registry()
    directory, actor, service, plan = _prepare(tmp_path, registry)
    root = Path(directory.root)
    service.fault_hook = FaultRecorder(crash_steps=("before_replace",))
    with pytest.raises(PowerLoss):
        service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    service.fault_hook = None
    moved = tmp_path / "root-moved"
    victim = tmp_path / "victim-root"
    shutil.move(str(root), str(moved))
    shutil.copytree(moved, victim)
    root.symlink_to(victim)
    victim_before = snapshot(victim)
    moved_before = snapshot(moved)

    resume_service = make_service(tmp_path, registry)
    resumed = resume_service.resume("run-0001", actor=make_actor(session_id="resume-sym"))
    assert resumed.status == "blocked"
    assert resumed.preserved and resumed.preserved[0]["reason"] == err.ROOT_DRIFT
    assert resumed.preserved[0]["detail"] == "root_symlink"
    assert Path(resumed.preserved[0]["evidence_path"]).is_file()
    evidence = json.loads(
        Path(resumed.preserved[0]["evidence_path"]).read_text(encoding="utf-8")
    )
    assert evidence["phase"] == "resume"
    assert resumed.authority_granted is False
    assert snapshot(victim) == victim_before
    assert snapshot(moved) == moved_before
    ledger = resume_service.state.read_ledger("run-0001")
    assert ledger["status"] == "blocked_root_drift"

    reverted = resume_service.revert("run-0001", actor=actor)
    assert reverted.status == "blocked"
    assert reverted.preserved and reverted.preserved[0]["reason"] == err.ROOT_DRIFT
    assert snapshot(victim) == victim_before
    assert snapshot(moved) == moved_before

    # Owner restores the original root: resume can continue and verify.
    root.unlink()
    shutil.move(str(moved), str(root))
    recovered = make_service(tmp_path, registry).resume(
        "run-0001", actor=make_actor(session_id="resume-sym-2")
    )
    assert recovered.status == "resumed_pending_reload"
    from meta_flow.upgrade_r5.digest import digest_bytes

    for op in plan.directories["worker-1"].operations:
        assert digest_bytes((root / op.path).read_bytes()) == op.target_digest


def test_resume_blocks_missing_root_for_original_ops_and_allows_fresh_absent_root(
    tmp_path: Path,
) -> None:
    registry = builtin_registry()
    directory, actor, service, plan = _prepare(tmp_path, registry)
    root = Path(directory.root)
    service.fault_hook = FaultRecorder(crash_steps=("before_replace",))
    with pytest.raises(PowerLoss):
        service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    service.fault_hook = None
    shutil.rmtree(root)
    resumed = make_service(tmp_path, registry).resume(
        "run-0001", actor=make_actor(session_id="resume-missing")
    )
    assert resumed.status == "blocked"
    assert resumed.preserved[0]["detail"] == "root_missing"
    assert not root.exists()

    # Fresh directory whose root did not exist at apply time may be created on resume.
    fresh_root = tmp_path / "fresh-missing" / "root"
    fresh = InventoryDirectory(
        directory_id="fresh-absent",
        root=str(fresh_root),
        role="worker",
        host="claude-code",
        project_id="meta-flow",
        project_kind="meta-flow",
        installed_version=None,
        entries={},
    )
    service2 = make_service(tmp_path, registry, state_name="state2")
    service2.register_inventory(
        Inventory(inventory_id="inv-fresh", directories={fresh.directory_id: fresh})
    )
    plan2 = service2.plan("inv-fresh", registry.target_digest(), actor=actor)
    service2.fault_hook = FaultRecorder(crash_steps=("before_replace",))
    with pytest.raises(PowerLoss):
        service2.apply(plan2.plan_id, plan2.expected_manifest_digest, actor=actor)
    service2.fault_hook = None
    assert not fresh_root.exists()
    resumed2 = make_service(tmp_path, registry, state_name="state2").resume(
        "run-0001", actor=make_actor(session_id="resume-fresh")
    )
    assert resumed2.status == "resumed_pending_reload"
    assert (fresh_root / ".meta-flow/install.yaml").is_file()


def test_resume_rejects_replaced_root_with_new_identity(tmp_path: Path) -> None:
    registry = builtin_registry()
    directory, actor, service, plan = _prepare(tmp_path, registry)
    root = Path(directory.root)
    service.fault_hook = FaultRecorder(crash_steps=("before_replace",))
    with pytest.raises(PowerLoss):
        service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    service.fault_hook = None
    moved = tmp_path / "root-moved-2"
    shutil.move(str(root), str(moved))
    shutil.copytree(moved, root)  # same path, different directory identity
    replacement_before = snapshot(root)
    resumed = make_service(tmp_path, registry).resume(
        "run-0001", actor=make_actor(session_id="resume-id")
    )
    assert resumed.status == "blocked"
    assert resumed.preserved[0]["detail"] == "root_identity_changed"
    assert snapshot(root) == replacement_before
    assert not (root / ".meta-flow/install.yaml").read_text(encoding="utf-8").startswith(
        f"version: {TARGET_VERSION}"
    )


def test_apply_precheck_rejects_symlink_root_without_writes(tmp_path: Path) -> None:
    registry = builtin_registry()
    directory, actor, service, plan = _prepare(tmp_path, registry)
    root = Path(directory.root)
    victim = tmp_path / "victim-apply"
    shutil.copytree(root, victim)
    shutil.rmtree(root)
    root.symlink_to(victim)
    victim_before = snapshot(victim)
    result = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    assert result.status == "blocked"
    assert result.rejected_directories[0]["code"] == err.REJECT_PATH_UNSAFE
    assert snapshot(victim) == victim_before
    assert not (tmp_path / "state").exists()


# ---------------------------------------------------------------------------
# M3: revert of interrupted/failed writes without receipts
# ---------------------------------------------------------------------------


def test_revert_after_normal_write_failure_restores_written_operation(
    tmp_path: Path,
) -> None:
    registry = builtin_registry()
    directory, actor, service, plan = _prepare(tmp_path, registry)
    root = Path(directory.root)
    original = snapshot(root)
    first_op = plan.directories["worker-1"].operations[0]

    def hook(step: str, info: dict) -> None:
        if step == "after_replace":
            raise RuntimeError("injected post-write IO failure")

    service.fault_hook = hook
    applied = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    assert applied.status == "blocked"
    ledger_after = service.state.read_ledger("run-0001")
    record = next(o for o in ledger_after["operations"] if o["op_id"] == first_op.op_id)
    assert record["status"] == "failed" and record["receipt"] is None
    assert digest_bytes((root / first_op.path).read_bytes()) == first_op.target_digest
    # Error runs keep the run lock until resume/revert.
    lock = service.state.read_lock("worker-1")
    assert lock and lock["run_id"] == "run-0001"

    reverted = service.revert("run-0001", actor=actor)
    assert reverted.status == "reverted"
    assert any(item["op_id"] == first_op.op_id and item["action"] == "restored"
               for item in reverted.reverted)
    assert digest_bytes((root / first_op.path).read_bytes()) == first_op.original_digest
    assert snapshot(root) == original
    ledger_revert = service.state.read_ledger("run-0001")
    assert ledger_revert["status"] == "reverted_pending_reload"
    assert service.state.read_lock("worker-1") is None
    reloaded = service.verify_reload(
        "run-0001",
        "reload-b",
        host_session_evidence(service, "run-0001", "reload-b", {"worker-1": "1.3.8"}),
        actor=make_actor(session_id="reload-b"),
    )
    assert reloaded.status == "verified"
    assert reloaded.block_cleared is True and reloaded.authority_granted is False


def test_revert_after_failure_before_write_reports_already_original(tmp_path: Path) -> None:
    registry = builtin_registry()
    directory, actor, service, plan = _prepare(tmp_path, registry)
    root = Path(directory.root)
    original = snapshot(root)
    first_op = plan.directories["worker-1"].operations[0]

    def hook(step: str, info: dict) -> None:
        if step == "after_backup" and info.get("op_id") == first_op.op_id:
            raise RuntimeError("injected failure before replace")

    service.fault_hook = hook
    applied = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    assert applied.status == "blocked"
    ledger = service.state.read_ledger("run-0001")
    record = next(o for o in ledger["operations"] if o["op_id"] == first_op.op_id)
    assert record["status"] == "failed"
    assert snapshot(root) == original
    reverted = service.revert("run-0001", actor=actor)
    assert reverted.status == "reverted"
    assert first_op.op_id in reverted.already_original
    assert reverted.reverted == []
    assert snapshot(root) == original
    assert service.state.read_ledger("run-0001")["status"] == "reverted_pending_reload"


def test_revert_after_powerloss_without_resume_restores_target_without_receipt(
    tmp_path: Path,
) -> None:
    registry = builtin_registry()
    directory, actor, service, plan = _prepare(tmp_path, registry)
    root = Path(directory.root)
    original = snapshot(root)
    first_op = plan.directories["worker-1"].operations[0]
    service.fault_hook = FaultRecorder(crash_after_replace_count=1)
    with pytest.raises(PowerLoss):
        service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    service.fault_hook = None
    ledger_before = service.state.read_ledger("run-0001")
    record = next(o for o in ledger_before["operations"] if o["op_id"] == first_op.op_id)
    assert record["status"] == "replacing" and record["receipt"] is None
    assert digest_bytes((root / first_op.path).read_bytes()) == first_op.target_digest

    reverted = service.revert("run-0001", actor=actor)
    assert reverted.status == "reverted"
    assert reverted.reverted and reverted.reverted[0]["op_id"] == first_op.op_id
    assert snapshot(root) == original
    assert service.state.read_ledger("run-0001")["status"] == "reverted_pending_reload"
    # Default self-read probe alone cannot clear the block.
    blocked = service.verify_reload("run-0001", "reload-b2-default")
    assert blocked.status != "verified" and blocked.block_cleared is False
    reloaded = service.verify_reload(
        "run-0001",
        "reload-b2",
        host_session_evidence(service, "run-0001", "reload-b2", {"worker-1": "1.3.8"}),
        actor=make_actor(session_id="reload-b2"),
    )
    assert reloaded.status == "verified"
    assert reloaded.block_cleared is True and reloaded.authority_granted is False


def test_revert_partial_keeps_block_when_written_op_backup_missing(tmp_path: Path) -> None:
    registry = builtin_registry()
    directory, actor, service, plan = _prepare(tmp_path, registry)
    root = Path(directory.root)
    first_op = plan.directories["worker-1"].operations[0]
    service.fault_hook = FaultRecorder(crash_after_replace_count=1)
    with pytest.raises(PowerLoss):
        service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    service.fault_hook = None
    ledger = service.state.read_ledger("run-0001")
    record = next(o for o in ledger["operations"] if o["op_id"] == first_op.op_id)
    backup = service.state.abs_path(record["backup_rel"])
    backup.unlink()

    reverted = service.revert("run-0001", actor=actor)
    assert reverted.status == "partial"
    assert any(p["reason"] == "backup_missing" for p in reverted.preserved)
    assert digest_bytes((root / first_op.path).read_bytes()) == first_op.target_digest
    assert service.state.read_ledger("run-0001")["status"] == "reverted_partial"
    reloaded = service.verify_reload(
        "run-0001",
        "reload-partial",
        host_session_evidence(
            service, "run-0001", "reload-partial", {"worker-1": "1.3.8"}
        ),
        actor=make_actor(session_id="reload-partial"),
    )
    assert reloaded.status == "partial_reverted"
    assert reloaded.block_cleared is False and reloaded.authority_granted is False


@pytest.mark.parametrize("resume_first", [False, True])
def test_revert_preserves_pending_op_not_written_by_run(tmp_path: Path, resume_first: bool) -> None:
    registry = builtin_registry()
    directory, actor, service, plan = _prepare(tmp_path, registry)
    root = Path(directory.root)
    ops = plan.directories["worker-1"].operations
    target_op = ops[-1]
    service.fault_hook = FaultRecorder(crash_steps=("before_backup",))
    with pytest.raises(PowerLoss):
        service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    service.fault_hook = None
    ledger = service.state.read_ledger("run-0001")
    target_record = next(o for o in ledger["operations"] if o["op_id"] == target_op.op_id)
    assert target_record["status"] == "pending"
    # The pending file coincidentally equals the target value from outside.
    write_file(root / target_op.path, target_op.target_content, target_op.target_mode)
    if resume_first:
        assert service.resume("run-0001", actor=actor).status == "blocked"
    reverted = service.revert("run-0001", actor=actor)
    assert reverted.status == "partial"
    assert any(
        p["op_id"] == target_op.op_id
        and p["reason"] == (
            "third_value_not_reverted" if resume_first else "unexpected_target_value_not_written_by_run"
        )
        for p in reverted.preserved
    )
    assert (root / target_op.path).read_bytes() == target_op.target_content
    assert service.state.read_ledger("run-0001")["status"] == "reverted_partial"


# ---------------------------------------------------------------------------
# M4: reload evidence sufficiency
# ---------------------------------------------------------------------------


def _apply_ok(tmp_path: Path, registry):
    directory, actor, service, plan = _prepare(tmp_path, registry)
    applied = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    assert applied.status == "applied_pending_reload"
    return directory, actor, service, plan


@pytest.mark.parametrize("rel", ["", "locks", "runs", "runs/run-0001"])
def test_state_layout_cannot_follow_symlinks(tmp_path: Path, rel: str) -> None:
    state = LocalState(tmp_path / "state")
    outside = tmp_path / "outside"
    outside.mkdir()
    link = state.root / rel
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(UpgradeError, match="UNSAFE_PATH"):
        if rel == "runs/run-0001":
            state.write_ledger("run-0001", {})
        else:
            state.acquire_lock("worker-1", "pending", "session")
    assert list(outside.iterdir()) == []


def test_late_user_creation_survives_failed_apply_and_revert(tmp_path: Path) -> None:
    directory, actor, service, plan = _prepare(tmp_path, builtin_registry(), installed_version=None)
    op = plan.directories["worker-1"].operations[0]
    target = Path(directory.root) / op.path

    def create_before_replace(step, info):
        if step == "before_replace":
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(op.target_content)
            target.chmod(op.target_mode)

    service.fault_hook = create_before_replace
    result = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    assert result.status == "blocked"
    reverted = service.revert("run-0001", actor=actor)
    assert reverted.status == "partial"
    assert target.read_bytes() == op.target_content
    assert reverted.preserved[0]["reason"] == "unexpected_target_value_not_written_by_run"


def test_reload_binds_session_role_and_rechecks_after_success(tmp_path: Path) -> None:
    directory, actor, service, _ = _apply_ok(tmp_path, builtin_registry())

    def evidence(session_id: str):
        return host_session_evidence(
            service, "run-0001", session_id, {"worker-1": TARGET_VERSION}
        )

    verify = service.verify_reload
    assert verify("run-0001", "claimed", evidence("claimed"), actor=actor).status == "denied"
    wrong_role = make_actor(session_id="wrong-role", role="worker")
    assert (
        verify("run-0001", "wrong-role", evidence("wrong-role"), actor=wrong_role).status
        == "denied"
    )
    attempt = make_actor(session_id="attempt")
    assert verify("run-0001", "attempt", {}, actor=attempt).status == "blocked"
    assert verify("run-0001", "attempt", evidence("attempt"), actor=attempt).status == "denied"
    ok = verify("run-0001", "valid", evidence("valid"), actor=make_actor(session_id="valid"))
    assert ok.authority_granted
    assert not service.resume("run-0001", actor=actor).authority_granted
    anchor = Path(directory.root) / ".meta-flow/install.yaml"
    anchor.write_bytes(anchor.read_bytes() + b"# drift\n")
    retry = verify(
        "run-0001", "retry", evidence("retry"), actor=make_actor(session_id="retry")
    )
    assert retry.status == "blocked" and not retry.block_cleared
    assert not service.state.read_ledger("run-0001")["authority_granted"]


def test_fresh_revert_needs_explicit_absence_from_new_session(tmp_path: Path) -> None:
    _, actor, service, plan = _prepare(tmp_path, builtin_registry(), installed_version=None)
    service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    owner = make_actor(session_id="revert")
    assert service.revert("run-0001", actor=owner).status == "reverted"

    def evidence(session_id: str):
        return host_session_evidence(
            service, "run-0001", session_id, {"worker-1": "absent"}
        )

    assert (
        service.verify_reload("run-0001", "revert", evidence("revert"), actor=owner).status
        == "denied"
    )
    unknown = service.verify_reload(
        "run-0001", "unknown", lambda _: None, actor=make_actor(session_id="unknown")
    )
    assert not unknown.block_cleared
    ok = service.verify_reload(
        "run-0001", "new", evidence("new"), actor=make_actor(session_id="new")
    )
    assert ok.block_cleared and not ok.authority_granted


def test_reload_rechecks_non_anchor_files_and_scope(tmp_path: Path) -> None:
    directory, _, service, plan = _apply_ok(tmp_path, builtin_registry())
    ops = plan.directories["worker-1"].operations
    file = next(op.path for op in ops if op.path != ".meta-flow/install.yaml")
    Path(directory.root, file).write_bytes(b"edited")
    result = service.verify_reload(
        "run-0001",
        "reload",
        host_session_evidence(service, "run-0001", "reload", {"worker-1": TARGET_VERSION}),
        actor=make_actor(session_id="reload"),
    )
    assert result.status == "blocked" and result.anchor_checks[0]["ok"]
    assert result.mismatches[0]["path"] == file

    _, actor, scoped, plan = _prepare(tmp_path / "scoped", builtin_registry())
    scoped.apply(plan.plan_id, plan.expected_manifest_digest,
                 {"paths": [".meta-flow/install.yaml"]}, actor=actor)
    check = scoped.verify_reload(
        "run-0001",
        "reload",
        host_session_evidence(scoped, "run-0001", "reload", {"worker-1": TARGET_VERSION}),
        actor=make_actor(session_id="reload"),
    )
    assert not check.authority_granted and not check.block_cleared
    assert any(m["code"] == err.PARTIAL for m in check.mismatches)


def test_binding_drift_after_interruption_or_before_reload(tmp_path: Path) -> None:
    directory, actor, service, plan = _prepare(tmp_path, builtin_registry(), binding_target="A")
    service.fault_hook = FaultRecorder(crash_after_replace_count=2)
    with pytest.raises(PowerLoss):
        service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    service.fault_hook = None
    before = snapshot(Path(directory.root))
    directory.binding_target = "B"
    assert service.resume("run-0001", actor=actor).status == "blocked"
    assert service.revert("run-0001", actor=actor).status == "blocked"
    assert snapshot(Path(directory.root)) == before
    directory.binding_target = "A"
    assert service.resume("run-0001", actor=actor).status == "resumed_pending_reload"
    directory.binding_target = "B"
    check = service.verify_reload(
        "run-0001",
        "reload",
        host_session_evidence(service, "run-0001", "reload", {"worker-1": TARGET_VERSION}),
        actor=make_actor(session_id="reload"),
    )
    assert check.status == "blocked" and check.mismatches[0]["code"] == err.REJECT_BINDING_REBOUND


def test_verify_reload_requires_external_evidence_and_actor(tmp_path: Path) -> None:
    registry = builtin_registry()
    directory, actor, service, plan = _apply_ok(tmp_path, registry)
    no_evidence = service.verify_reload(
        "run-0001",
        "reload-c1",
        actor=make_actor(session_id="reload-c1"),
    )
    assert no_evidence.status == "blocked"
    assert no_evidence.authority_granted is False and no_evidence.block_cleared is False
    assert no_evidence.evidence_source == "none"

    missing_map = service.verify_reload(
        "run-0001",
        "reload-c3",
        {"other-dir": TARGET_VERSION},
        actor=make_actor(session_id="reload-c3"),
    )
    assert missing_map.status == "blocked"
    assert missing_map.mismatches
    assert missing_map.mismatches[0]["code"] == err.RELOAD_EVIDENCE_MISSING
    assert missing_map.mismatches[0]["reason"] == "missing_evidence_for_directory"
    assert missing_map.authority_granted is False

    no_actor = service.verify_reload(
        "run-0001", "reload-no-actor", {"worker-1": TARGET_VERSION}
    )
    assert no_actor.status == "denied" and no_actor.block_cleared is False

    wrong_project = service.verify_reload(
        "run-0001",
        "reload-other-project",
        {"worker-1": TARGET_VERSION},
        actor=make_actor(
            role="maintainer",
            project_id="proj-b",
            project_kind="production",
            session_id="reload-other-project",
        ),
    )
    assert wrong_project.status == "denied"
    assert service.state.read_ledger("run-0001")["status"] == "installed_pending_reload"
    assert (Path(directory.root) / ".meta-flow/install.yaml").is_file()


def test_verify_reload_detects_anchor_identity_tamper(tmp_path: Path) -> None:
    registry = builtin_registry()
    directory, actor, service, plan = _apply_ok(tmp_path, registry)
    root = Path(directory.root)
    anchor = root / ".meta-flow/install.yaml"
    anchor.write_text(
        anchor.read_text(encoding="utf-8")
        .replace("project_id: meta-flow", "project_id: evil-project")
        .replace("role: worker", "role: manager"),
        encoding="utf-8",
    )
    tampered = service.verify_reload(
        "run-0001",
        "reload-c2",
        host_session_evidence(service, "run-0001", "reload-c2", {"worker-1": TARGET_VERSION}),
        actor=make_actor(session_id="reload-c2"),
    )
    assert tampered.status == "blocked"
    assert tampered.authority_granted is False and tampered.block_cleared is False
    assert any(m.get("code") == err.RELOAD_ANCHOR_MISMATCH for m in tampered.mismatches)
    assert tampered.anchor_checks and tampered.anchor_checks[0]["ok"] is False
    assert service.state.read_ledger("run-0001")["status"] == "installed_pending_reload"


def test_verify_reload_missing_directory_evidence_with_two_directories(
    tmp_path: Path,
) -> None:
    registry = builtin_registry()
    dir_a = make_directory(tmp_path, directory_id="a-dir", installed_version="1.3.8")
    dir_b = make_directory(tmp_path, directory_id="b-dir", installed_version="1.3.8")
    service = make_service(tmp_path, registry)
    service.register_inventory(make_inventory("inv-two", [dir_a, dir_b]))
    plan = service.plan("inv-two", registry.target_digest(), actor=make_actor())
    applied = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=make_actor())
    assert applied.status == "applied_pending_reload"
    partial = service.verify_reload(
        "run-0001",
        "reload-two",
        host_session_evidence(service, "run-0001", "reload-two", {"a-dir": TARGET_VERSION}),
        actor=make_actor(session_id="reload-two"),
    )
    assert partial.status == "blocked"
    assert partial.authority_granted is False
    missing = [m for m in partial.mismatches if m["code"] == err.RELOAD_EVIDENCE_MISSING]
    assert [m["directory_id"] for m in missing] == ["b-dir"]


def test_verify_reload_rejects_resume_and_reused_sessions(tmp_path: Path) -> None:
    registry = builtin_registry()
    directory, actor, service, plan = _prepare(tmp_path, registry)
    directory_root = Path(directory.root)
    service.fault_hook = FaultRecorder(crash_after_replace_count=1)
    with pytest.raises(PowerLoss):
        service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    service.fault_hook = None
    resume_session = "session-resume-c4"
    resumed = make_service(tmp_path, registry).resume(
        "run-0001", actor=make_actor(session_id=resume_session)
    )
    assert resumed.status == "resumed_pending_reload"
    service2 = make_service(tmp_path, registry)
    by_resume = service2.verify_reload(
        "run-0001",
        resume_session,
        host_session_evidence(service2, "run-0001", resume_session, {"worker-1": TARGET_VERSION}),
        actor=make_actor(session_id=resume_session),
    )
    assert by_resume.status == "denied" and by_resume.block_cleared is False
    by_apply = service2.verify_reload(
        "run-0001",
        actor.session_id,
        host_session_evidence(
            service2, "run-0001", actor.session_id, {"worker-1": TARGET_VERSION}
        ),
        actor=make_actor(session_id=actor.session_id),
    )
    assert by_apply.status == "denied"
    ok = service2.verify_reload(
        "run-0001",
        "reload-c4-ok",
        host_session_evidence(
            service2, "run-0001", "reload-c4-ok", {"worker-1": TARGET_VERSION}
        ),
        actor=make_actor(session_id="reload-c4-ok"),
    )
    assert ok.status == "verified"
    assert ok.authority_granted is True and ok.block_cleared is True
    assert ok.evidence_source == "host_session"
    assert ok.evidence_digest and ok.evidence_digest.startswith("sha256:")
    assert ok.anchor_checks and ok.anchor_checks[0]["ok"] is True
    ledger = service2.state.read_ledger("run-0001")
    assert ledger["reload"]["evidence_source"] == "host_session"
    assert ledger["reload"]["actor"]["project_id"] == "meta-flow"
    assert ledger["reload"]["anchor_checks"][0]["checked"] is True
    reused = service2.verify_reload(
        "run-0001",
        "reload-c4-ok",
        host_session_evidence(
            service2, "run-0001", "reload-c4-ok", {"worker-1": TARGET_VERSION}
        ),
        actor=make_actor(session_id="reload-c4-ok"),
    )
    assert reused.status == "denied"
    assert (directory_root / ".meta-flow/install.yaml").is_file()


def test_verify_reload_callable_evidence_failure_is_fail_closed(tmp_path: Path) -> None:
    registry = builtin_registry()
    directory, actor, service, plan = _apply_ok(tmp_path, registry)

    def broken(_dir_id: str) -> str | None:
        raise RuntimeError("host probe unavailable")

    failed = service.verify_reload(
        "run-0001",
        "reload-callable-error",
        broken,
        actor=make_actor(session_id="reload-callable-error"),
    )
    assert failed.status == "blocked" and failed.authority_granted is False
    assert failed.mismatches[0]["code"] == err.RELOAD_EVIDENCE_MISSING
    ok = service.verify_reload(
        "run-0001",
        "reload-callable-ok",
        lambda _dir_id: host_session_evidence(
            service, "run-0001", "reload-callable-ok", {"worker-1": TARGET_VERSION}
        )["worker-1"],
        actor=make_actor(session_id="reload-callable-ok"),
    )
    assert ok.status == "verified" and ok.authority_granted is True
    assert ok.evidence_source == "host_session"


# ---------------------------------------------------------------------------
# M5: Resume original-value comparison includes file mode
# ---------------------------------------------------------------------------


def test_resume_mode_drift_on_original_file_is_preserved_as_third_value(
    tmp_path: Path,
) -> None:
    registry = builtin_registry()
    directory, actor, service, plan = _prepare(tmp_path, registry)
    root = Path(directory.root)
    first_op = plan.directories["worker-1"].operations[0]
    service.fault_hook = FaultRecorder(crash_steps=("before_replace",))
    with pytest.raises(PowerLoss):
        service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    service.fault_hook = None
    target = root / first_op.path
    os.chmod(target, 0o600)
    resumed = make_service(tmp_path, registry).resume(
        "run-0001", actor=make_actor(session_id="resume-d1")
    )
    assert resumed.status == "blocked"
    assert resumed.preserved and resumed.preserved[0]["reason"] == err.RESUME_THIRD_VALUE
    assert resumed.preserved[0]["current_mode"] == 0o600
    assert resumed.preserved[0]["original_mode"] == first_op.original_mode
    assert (target.stat().st_mode & 0o777) == 0o600
    assert Path(resumed.preserved[0]["preserved_path"]).is_file()
    assert service.state.read_ledger("run-0001")["status"] == "blocked_third_value"

    # Owner restores the original mode: resume redoes to the target value.
    os.chmod(target, first_op.original_mode)
    recovered = make_service(tmp_path, registry).resume(
        "run-0001", actor=make_actor(session_id="resume-d1-2")
    )
    assert recovered.status == "resumed_pending_reload"
    assert digest_bytes(target.read_bytes()) == first_op.target_digest
    assert (target.stat().st_mode & 0o777) == first_op.target_mode


# ---------------------------------------------------------------------------
# M6: Apply rechecks binding target changes
# ---------------------------------------------------------------------------


def test_apply_rejects_binding_target_change(tmp_path: Path) -> None:
    registry = builtin_registry()
    directory = make_directory(
        tmp_path,
        directory_id="worker-bind",
        installed_version="1.3.8",
        binding_target="workspace:meta-flow",
    )
    live = make_inventory("inv-bind", [directory])
    service = make_service(tmp_path, registry, inventory_provider=lambda _i: live)
    actor = make_actor()
    plan = service.plan("inv-bind", registry.target_digest(), actor=actor)
    assert plan.directories["worker-bind"].binding_target == "workspace:meta-flow"
    before = snapshot(Path(directory.root))
    live.directories["worker-bind"].binding_target = "workspace:other-project"
    result = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    assert result.status == "blocked"
    assert result.rejected_directories[0]["code"] == err.REJECT_BINDING_REBOUND
    assert "binding target changed" in result.rejected_directories[0]["reason"]
    assert snapshot(Path(directory.root)) == before
    assert not (tmp_path / "state").exists()


# ---------------------------------------------------------------------------
# M7: Plan cross-project isolation
# ---------------------------------------------------------------------------


def _project_dir(tmp_path: Path, directory_id: str, project_id: str,
                 project_kind: str, name: str) -> InventoryDirectory:
    registry = builtin_registry()
    return make_directory(
        tmp_path,
        directory_id=directory_id,
        project_id=project_id,
        project_kind=project_kind,
        installed_version="1.3.8",
        root_name=name,
        registry=registry,
    )


def test_plan_filters_and_denies_other_project_directories(tmp_path: Path) -> None:
    registry = builtin_registry()
    dir_a = _project_dir(tmp_path, "a-worker", "meta-flow", "meta-flow", "proj-a")
    dir_b = _project_dir(tmp_path, "b-worker", "proj-b", "production", "proj-b")
    inventory = make_inventory("inv-ab", [dir_a, dir_b])
    service = make_service(tmp_path, registry)
    service.register_inventory(inventory)
    actor_a = make_actor(project_id="meta-flow")
    before_b = snapshot(Path(dir_b.root))
    plan_a = service.plan("inv-ab", registry.target_digest(), actor=actor_a)
    assert set(plan_a.directories) == {"a-worker"}
    assert [item["directory_id"] for item in plan_a.filtered_directories] == ["b-worker"]
    assert plan_a.filtered_directories[0]["code"] == err.REJECT_CROSS_PROJECT
    assert "root" not in plan_a.filtered_directories[0]
    assert all(str(Path(dir_b.root)) not in path for path in plan_a.write_set)
    assert not any(
        str(Path(dir_b.root)) in asset.location
        for asset in plan_a.directories["a-worker"].business_assets
    )
    with pytest.raises(UpgradeError) as excinfo:
        service.plan(
            "inv-ab", registry.target_digest(), dirs=["b-worker"], actor=actor_a
        )
    assert excinfo.value.code == err.REJECT_CROSS_PROJECT
    assert excinfo.value.details["directory_id"] == "b-worker"
    assert snapshot(Path(dir_b.root)) == before_b

    actor_b = make_actor(
        role="maintainer", project_id="proj-b", project_kind="production"
    )
    plan_b = service.plan("inv-ab", registry.target_digest(), actor=actor_b)
    assert set(plan_b.directories) == {"b-worker"}
    assert [item["directory_id"] for item in plan_b.filtered_directories] == ["a-worker"]
    assert snapshot(Path(dir_b.root)) == before_b


# ---------------------------------------------------------------------------
# O3: store adapter errors and unsafe labels fail closed with ledger record
# ---------------------------------------------------------------------------


def test_revert_store_adapter_error_and_unsafe_label_fail_closed(tmp_path: Path) -> None:
    registry = builtin_registry()
    directory, actor, service, plan = _apply_ok(tmp_path, registry)
    root = Path(directory.root)
    applied_snapshot = snapshot(root)

    unsafe = RevertCompatibility(
        can_represent=False,
        reason="old version cannot represent new head",
        before_bytes=b"before\n",
        before_label="../../escaped-label",
    )
    service.store_adapter = lambda *, run_id, ledger: unsafe
    blocked = service.revert("run-0001", actor=actor)
    assert blocked.status == "blocked"
    assert "label" in blocked.message
    assert snapshot(root) == applied_snapshot
    ledger = service.state.read_ledger("run-0001")
    assert ledger["status"] == "revert_blocked_label"
    assert not (tmp_path / "escaped-label").exists()
    assert not (tmp_path / "state" / "escaped-label").exists()

    # Adapter exception is recorded on the ledger and does not escape.
    service2 = make_service(tmp_path, registry, state_name="state2")
    dir2 = make_directory(tmp_path, directory_id="worker-2", installed_version="1.3.8",
                          root_name="dir-2")
    dir2_before = snapshot(Path(dir2.root))
    service2.register_inventory(make_inventory("inv-2", [dir2]))
    plan2 = service2.plan("inv-2", registry.target_digest(), actor=actor)
    assert service2.apply(plan2.plan_id, plan2.expected_manifest_digest, actor=actor).status == (
        "applied_pending_reload"
    )

    def explode(*, run_id, ledger):
        raise RuntimeError("store offline")

    service2.store_adapter = explode
    failed = service2.revert("run-0001", actor=actor)
    assert failed.status == "blocked"
    assert "store compatibility check failed" in failed.message
    ledger2 = service2.state.read_ledger("run-0001")
    assert ledger2["revert"]["status"] == "blocked"
    assert "store offline" in ledger2["revert"]["error"]
    assert ledger2["status"] == "installed_pending_reload"
    assert snapshot(Path(dir2.root)) != dir2_before

    # After the adapter is fixed the same revert can proceed.
    service2.store_adapter = None
    reverted = service2.revert("run-0001", actor=actor)
    assert reverted.status == "reverted"
    assert snapshot(Path(dir2.root)) == dir2_before

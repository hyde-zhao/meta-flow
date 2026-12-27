"""Resume, revert, operation ledger and reload confirmation scenarios."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_upgrade_r5_support import (
    FaultRecorder,
    PowerLoss,
    customise_user_section,
    host_session_evidence,
    make_actor,
    make_directory,
    make_inventory,
    make_service,
    snapshot,
    write_file,
)

from meta_flow.upgrade_r5 import RevertCompatibility, builtin_registry
from meta_flow.upgrade_r5.models import TARGET_VERSION


def _prepare(tmp_path: Path, registry, *, installed_version="1.3.8", directory_id="worker-1",
             with_docs=True, install_baseline=True):
    directory = make_directory(
        tmp_path,
        directory_id=directory_id,
        installed_version=installed_version,
        install_baseline=install_baseline,
        with_business_docs=with_docs,
    )
    actor = make_actor()
    service = make_service(tmp_path, registry)
    service.register_inventory(make_inventory("inv-1", [directory]))
    plan = service.plan("inv-1", registry.target_digest(), actor=actor)
    return directory, actor, service, plan


@pytest.mark.parametrize(
    "crash_step",
    ["before_backup", "after_backup", "before_stage", "after_stage",
     "before_replace", "after_replace", "after_receipt"],
)
def test_resume_after_power_loss_at_each_step(tmp_path: Path, crash_step: str) -> None:
    registry = builtin_registry()
    directory, actor, service, plan = _prepare(tmp_path, registry)
    root = Path(directory.root)
    original_snapshot = snapshot(root)
    recorder = FaultRecorder(crash_steps=(crash_step,))
    service.fault_hook = recorder
    with pytest.raises(PowerLoss):
        service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    assert (tmp_path / "state/runs/run-0001/ledger.json").is_file()
    # Simulate a new session/process resuming the interrupted run.
    resume_actor = make_actor(session_id="session-resume")
    resume_service = make_service(tmp_path, registry)
    resumed = resume_service.resume("run-0001", actor=resume_actor)
    assert resumed.status == "resumed_pending_reload", resumed
    assert resumed.authority_granted is False
    assert resumed.reload_required is True
    ops = plan.directories["worker-1"].operations
    assert len(resumed.receipts) == len(ops)
    # Every target is at the planned digest and no extra target files appeared.
    for op in ops:
        target = root / op.path
        assert target.is_file()
        from meta_flow.upgrade_r5.digest import digest_bytes

        assert digest_bytes(target.read_bytes()) == op.target_digest
    after = snapshot(root)
    expected_files = set(original_snapshot["files"]) | {op.path for op in ops}
    assert set(after["files"]) == expected_files
    reloaded = resume_service.verify_reload(
        "run-0001",
        "session-reload-3",
        host_session_evidence(
            resume_service, "run-0001", "session-reload-3", {"worker-1": TARGET_VERSION}
        ),
        actor=make_actor(session_id="session-reload-3"),
    )
    assert reloaded.status == "verified"
    assert reloaded.authority_granted is True


def test_resume_reconciles_missing_receipt_when_target_already_written(tmp_path: Path) -> None:
    registry = builtin_registry()
    directory, actor, service, plan = _prepare(tmp_path, registry)
    first_op = plan.directories["worker-1"].operations[0]
    recorder = FaultRecorder(crash_steps=("after_replace",), crash_op_id=first_op.op_id)
    service.fault_hook = recorder
    with pytest.raises(PowerLoss):
        service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    ledger = service.state.read_ledger("run-0001")
    op_record = next(op for op in ledger["operations"] if op["op_id"] == first_op.op_id)
    assert op_record["receipt"] is None
    assert Path(directory.root, first_op.path).is_file()
    resume_service = make_service(tmp_path, registry)
    resumed = resume_service.resume("run-0001", actor=make_actor(session_id="session-resume"))
    assert resumed.status == "resumed_pending_reload"
    assert first_op.op_id in resumed.reconciled
    reconciled_entry = next(
        entry for entry in resumed.receipts if entry["op_id"] == first_op.op_id
    )
    assert reconciled_entry["receipt"]["reconciled"] is True
    assert len(resumed.receipts) == len(plan.directories["worker-1"].operations)


def test_resume_third_value_preserved_and_recovers_after_owner_fix(tmp_path: Path) -> None:
    registry = builtin_registry()
    directory, actor, service, plan = _prepare(tmp_path, registry)
    root = Path(directory.root)
    split_op = plan.directories["worker-1"].operations[1]
    original_content = (root / split_op.path).read_bytes()
    recorder = FaultRecorder(crash_after_replace_count=2)
    service.fault_hook = recorder
    with pytest.raises(PowerLoss):
        service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    # User re-edits the already-replaced file after interruption.
    target = root / split_op.path
    target.write_text(target.read_text(encoding="utf-8") + "\n第三值用户编辑\n",
                      encoding="utf-8")
    third_digest = target.read_bytes()
    resume_service = make_service(tmp_path, registry)
    blocked = resume_service.resume("run-0001", actor=make_actor(session_id="session-resume"))
    assert blocked.status == "blocked"
    assert blocked.preserved and blocked.preserved[0]["reason"] == "THIRD_VALUE"
    assert blocked.preserved[0]["current_digest"] == (
        "sha256:" + __import__("hashlib").sha256(third_digest).hexdigest()
    )
    assert target.read_bytes() == third_digest
    assert Path(blocked.preserved[0]["preserved_path"]).read_bytes() == third_digest
    ledger = resume_service.state.read_ledger("run-0001")
    assert ledger["status"] == "blocked_third_value"
    # Resume again without fixing remains blocked and does not overwrite.
    again = make_service(tmp_path, registry)
    again_result = again.resume("run-0001", actor=make_actor(session_id="session-resume-2"))
    assert again_result.status == "blocked"
    assert target.read_bytes() == third_digest
    # Owner restores the original value -> redo completes.
    target.write_bytes(original_content)
    recovered = make_service(tmp_path, registry).resume(
        "run-0001", actor=make_actor(session_id="session-resume-3")
    )
    assert recovered.status == "resumed_pending_reload"
    from meta_flow.upgrade_r5.digest import digest_bytes

    assert digest_bytes(target.read_bytes()) == split_op.target_digest


def test_resume_blocked_by_other_run_lock(tmp_path: Path) -> None:
    registry = builtin_registry()
    directory, actor, service, plan = _prepare(tmp_path, registry)
    recorder = FaultRecorder(crash_steps=("after_backup",))
    service.fault_hook = recorder
    with pytest.raises(PowerLoss):
        service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    state = service.state
    state.release_lock("worker-1", "run-0001")
    state.acquire_lock("worker-1", "run-9999", "other-session")
    before = snapshot(Path(directory.root))
    resume_service = make_service(tmp_path, registry)
    result = resume_service.resume("run-0001", actor=make_actor(session_id="session-resume"))
    assert result.status == "blocked"
    assert "locked" in result.message
    assert snapshot(Path(directory.root)) == before
    state.release_lock("worker-1", "run-9999")


def test_revert_restores_original_and_created_files(tmp_path: Path) -> None:
    registry = builtin_registry()
    directory, actor, service, plan = _prepare(tmp_path, registry)
    root = Path(directory.root)
    # Custom user section changes survive apply and revert byte-for-byte.
    customise_user_section(root / "CLAUDE.md", "## 自定义\n\n回退也要保留。\n")
    before = snapshot(root)
    # Re-plan after customisation so original manifest matches current disk.
    service2 = make_service(tmp_path, registry, state_name="state2")
    service2.register_inventory(make_inventory("inv-1", [directory]))
    plan2 = service2.plan("inv-1", registry.target_digest(), actor=actor)
    applied = service2.apply(plan2.plan_id, plan2.expected_manifest_digest, actor=actor)
    assert applied.status == "applied_pending_reload"
    assert snapshot(root) != before
    reverted = service2.revert("run-0001", actor=actor)
    assert reverted.status == "reverted"
    assert reverted.reload_required is True
    assert snapshot(root) == before
    reload_result = service2.verify_reload(
        "run-0001",
        "reload-session",
        host_session_evidence(
            service2, "run-0001", "reload-session", {"worker-1": "1.3.8"}
        ),
        actor=make_actor(session_id="reload-session"),
    )
    assert reload_result.status == "verified"
    assert reload_result.block_cleared is True
    assert reload_result.authority_granted is False

    # Fresh install: revert removes created managed files and leaves user docs.
    fresh = make_directory(
        tmp_path,
        directory_id="fresh-1",
        installed_version=None,
        install_baseline=False,
        with_business_docs=False,
        root_name="fresh-root",
    )
    fresh_root = Path(fresh.root)
    write_file(fresh_root / "README.md", "# 用户自述\n")
    service3 = make_service(tmp_path, registry, state_name="state3")
    service3.register_inventory(make_inventory("inv-fresh", [fresh]))
    plan3 = service3.plan("inv-fresh", registry.target_digest(), actor=actor)
    applied3 = service3.apply(plan3.plan_id, plan3.expected_manifest_digest, actor=actor)
    assert applied3.status == "applied_pending_reload"
    assert (fresh_root / ".meta-flow/install.yaml").is_file()
    reverted3 = service3.revert("run-0001", actor=actor)
    assert reverted3.status == "reverted"
    assert not (fresh_root / ".meta-flow/install.yaml").exists()
    assert (fresh_root / "README.md").read_text(encoding="utf-8") == "# 用户自述\n"
    reloaded3 = service3.verify_reload(
        "run-0001",
        "reload-session",
        host_session_evidence(
            service3, "run-0001", "reload-session", {"fresh-1": "absent"}
        ),
        actor=make_actor(session_id="reload-session"),
    )
    assert reloaded3.status == "verified"
    assert reloaded3.block_cleared is True


def test_revert_preserves_new_business_v2_and_user_modified_managed_file(
    tmp_path: Path,
) -> None:
    registry = builtin_registry()
    directory, actor, service, plan = _prepare(tmp_path, registry)
    root = Path(directory.root)
    original_settings = (root / ".claude/settings.json").read_bytes()
    original_claude = (root / "CLAUDE.md").read_bytes()
    applied = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    assert applied.status == "applied_pending_reload"
    # R6/S09: new business record and long-term doc after cutover, plus edit same file.
    record = root / "docs/business/RECORD-002.md"
    record_content = "# 新业务记录 v2\n\n切换后新增。\n"
    write_file(record, record_content)
    long_doc = root / "docs/architecture/ARCH-002.md"
    long_doc_content = "# 新长期文档 v2\n\n切换后新增。\n"
    write_file(long_doc, long_doc_content)
    target = root / ".claude/agents/worker.md"
    target.write_text(target.read_text(encoding="utf-8") + "\n切换后用户编辑\n", encoding="utf-8")
    edited_digest = target.read_bytes()
    reverted = service.revert("run-0001", actor=actor)
    assert reverted.status == "partial"
    assert reverted.read_only is False
    assert record.read_text(encoding="utf-8") == record_content
    assert long_doc.read_text(encoding="utf-8") == long_doc_content
    assert target.read_bytes() == edited_digest
    proposal = next(
        item for item in reverted.merge_proposals if item["path"] == ".claude/agents/worker.md"
    )
    assert proposal["current"]["preserved_path"]
    assert Path(proposal["current"]["preserved_path"]).read_bytes() == edited_digest
    assert Path(proposal["run_version"]["content_path"]).is_file()
    assert proposal["original"]["backup_path"] and Path(
        proposal["original"]["backup_path"]
    ).is_file()
    # Other managed files were restored to their pre-upgrade digest.
    assert (root / ".claude/settings.json").read_bytes() == original_settings
    assert (root / "CLAUDE.md").read_bytes() == original_claude
    ledger = service.state.read_ledger("run-0001")
    assert ledger["status"] == "reverted_partial"
    reload_result = service.verify_reload(
        "run-0001",
        "reload-session",
        host_session_evidence(service, "run-0001", "reload-session", {"worker-1": "1.3.8"}),
        actor=make_actor(session_id="reload-session"),
    )
    assert reload_result.status == "partial_reverted"
    assert reload_result.block_cleared is False
    assert reload_result.authority_granted is False


def test_revert_blocked_by_store_preserves_both_copies_read_only(tmp_path: Path) -> None:
    registry = builtin_registry()
    directory, actor, service, plan = _prepare(tmp_path, registry)
    before_bytes = b'{"generation": 1, "business": "old"}\n'
    after_bytes = b'{"generation": 2, "business": "new"}\n'
    current_bytes = b'{"generation": 3, "business": "newer"}\n'

    class StoreDouble:
        def revert_compatibility(self, *, run_id, ledger):
            assert run_id == "run-0001"
            assert ledger["run_id"] == "run-0001"
            return RevertCompatibility(
                can_represent=False,
                reason="new business head cannot be represented by old version",
                before_bytes=before_bytes,
                after_bytes=after_bytes,
                current_bytes=current_bytes,
                before_label="head.before",
                after_label="head.after",
                current_label="head.current",
            )

    store = StoreDouble()
    service.store_adapter = store
    service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    applied_snapshot = snapshot(Path(directory.root))
    reverted = service.revert("run-0001", actor=actor)
    assert reverted.status == "blocked"
    assert reverted.read_only is True
    assert reverted.next_action == "forward_fix"
    assert snapshot(Path(directory.root)) == applied_snapshot
    labels = {item["label"]: Path(item["path"]) for item in reverted.preserved}
    assert set(labels) == {"head.before", "head.after", "head.current"}
    assert labels["head.before"].read_bytes() == before_bytes
    assert labels["head.after"].read_bytes() == after_bytes
    assert labels["head.current"].read_bytes() == current_bytes
    ledger = service.state.read_ledger("run-0001")
    assert ledger["status"] == "revert_blocked_forward_fix"
    assert ledger["revert"]["read_only"] is True
    # Resume/revert do not overwrite; forward fix is required.
    again = service.revert("run-0001", actor=actor)
    assert again.status == "blocked"
    assert snapshot(Path(directory.root)) == applied_snapshot


def test_verify_reload_requires_different_session_and_version(tmp_path: Path) -> None:
    registry = builtin_registry()
    directory, actor, service, plan = _prepare(tmp_path, registry)
    assert service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor).status == (
        "applied_pending_reload"
    )
    denied = service.verify_reload(
        "run-0001",
        actor.session_id,
        {"worker-1": TARGET_VERSION},
        actor=make_actor(session_id="new-session"),
    )
    assert denied.status == "denied"
    wrong = service.verify_reload(
        "run-0001",
        "wrong-version",
        host_session_evidence(service, "run-0001", "wrong-version", {"worker-1": "1.3.8"}),
        actor=make_actor(session_id="wrong-version"),
    )
    assert wrong.status == "blocked" and wrong.mismatches
    ok = service.verify_reload(
        "run-0001",
        "new-session",
        host_session_evidence(service, "run-0001", "new-session", {"worker-1": TARGET_VERSION}),
        actor=make_actor(session_id="new-session"),
    )
    assert ok.status == "verified" and ok.authority_granted is True
    again = service.verify_reload(
        "run-0001",
        "another-session",
        host_session_evidence(
            service, "run-0001", "another-session", {"worker-1": TARGET_VERSION}
        ),
        actor=make_actor(session_id="another-session"),
    )
    assert again.status == "verified" and again.authority_granted is True

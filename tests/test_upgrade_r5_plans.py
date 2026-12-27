"""Plan behavior: pure read, determinism, new install, cross-version, early state."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_upgrade_r5_support import (
    make_actor,
    make_directory,
    make_inventory,
    make_service,
    snapshot,
)

from meta_flow.upgrade_r5 import Actor, builtin_registry
from meta_flow.upgrade_r5 import errors as err
from meta_flow.upgrade_r5.models import TARGET_VERSION


def test_plan_is_pure_read_and_deterministic(tmp_path: Path) -> None:
    registry = builtin_registry()
    actor = make_actor()
    directory = make_directory(tmp_path, directory_id="worker-138", installed_version="1.3.8")
    before = snapshot(Path(directory.root))
    inventory = make_inventory("inv-1", [directory])
    service = make_service(tmp_path, registry)
    service.register_inventory(inventory)
    target = registry.target_digest()

    plan = service.plan("inv-1", target, actor=actor)
    plan_again = service.plan("inv-1", target, actor=actor)

    assert plan.plan_id == plan_again.plan_id
    assert plan.to_dict() == plan_again.to_dict()
    assert snapshot(Path(directory.root)) == before
    assert not (tmp_path / "state").exists()
    assert plan.target_version == TARGET_VERSION
    assert plan.directories["worker-138"].operations
    assert plan.has_operations
    # Long-term business docs are never in the managed write set.
    assert all("docs/" not in path for path in plan.write_set)
    for asset in plan.directories["worker-138"].business_assets:
        assert asset.exists and asset.digest is not None
        assert asset.links_ok, asset.links
    assert plan.expected_manifest_digest.startswith("sha256:")


def test_plan_empty_after_target_satisfied(tmp_path: Path) -> None:
    registry = builtin_registry()
    actor = make_actor()
    directory = make_directory(
        tmp_path, directory_id="worker-150", installed_version=TARGET_VERSION
    )
    before = snapshot(Path(directory.root))
    inventory = make_inventory("inv-150", [directory])
    service = make_service(tmp_path, registry)
    service.register_inventory(inventory)
    plan = service.plan("inv-150", registry.target_digest(), actor=actor)
    assert plan.is_empty
    assert plan.write_set == []
    assert snapshot(Path(directory.root)) == before
    apply_result = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    assert apply_result.status == "empty"
    assert apply_result.run_id is None
    assert not (tmp_path / "state").exists()
    assert snapshot(Path(directory.root)) == before


def test_plan_new_install_creates_only_managed_targets(tmp_path: Path) -> None:
    registry = builtin_registry()
    actor = make_actor()
    directory = make_directory(
        tmp_path,
        directory_id="fresh-manager",
        role="manager",
        host="claude-code",
        installed_version=None,
        install_baseline=False,
    )
    inventory = make_inventory("inv-fresh", [directory])
    service = make_service(tmp_path, registry)
    service.register_inventory(inventory)
    plan = service.plan("inv-fresh", registry.target_digest(), actor=actor)
    dp = plan.directories["fresh-manager"]
    assert not dp.blockers and not dp.conflicts
    manifest = registry.target_manifest(TARGET_VERSION, "manager", "claude-code", "meta-flow", "meta-flow")
    assert {op.path for op in dp.operations} == set(manifest)
    assert all(op.action == "create" for op in dp.operations)
    assert all(op.original_digest is None for op in dp.operations)
    assert len(plan.write_set) == len(manifest)
    visible_before_apply = snapshot(Path(directory.root))
    assert not (set(manifest) & set(visible_before_apply["files"]))
    assert "docs/architecture/ARCH-001.md" in visible_before_apply["files"]


def test_plan_early_and_unknown_state_return_pause_reasons(tmp_path: Path) -> None:
    registry = builtin_registry()
    actor = make_actor()
    early = make_directory(
        tmp_path,
        directory_id="early-129",
        installed_version="1.2.9",
        install_baseline=False,
        conclusion="needs_migration",
    )
    unknown = make_directory(
        tmp_path,
        directory_id="unknown-state",
        installed_version=None,
        install_baseline=False,
        conclusion="unknown",
    )
    unproven = make_directory(
        tmp_path,
        directory_id="unproven-load",
        installed_version="1.3.8",
        load_status="unproven",
    )
    inventory = make_inventory("inv-state", [early, unknown, unproven])
    service = make_service(tmp_path, registry)
    service.register_inventory(inventory)
    plan = service.plan("inv-state", registry.target_digest(), actor=actor)
    assert plan.write_set == []
    assert not plan.has_operations
    assert plan.directories["early-129"].blockers[0].code == err.BLOCKER_NEEDS_MIGRATION
    assert plan.directories["unknown-state"].blockers[0].code == err.BLOCKER_UNKNOWN_STATE
    assert plan.directories["unproven-load"].blockers[0].code == err.BLOCKER_UNPROVEN_LOAD
    apply_result = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    assert apply_result.status == "blocked"
    assert not (tmp_path / "state").exists()


def test_plan_137_cross_version_steps_have_no_140(tmp_path: Path) -> None:
    registry = builtin_registry()
    actor = make_actor()
    directory = make_directory(
        tmp_path,
        directory_id="codex-137",
        role="designer",
        host="codex",
        installed_version="1.3.7",
    )
    inventory = make_inventory("inv-137", [directory])
    service = make_service(tmp_path, registry)
    service.register_inventory(inventory)
    plan = service.plan("inv-137", registry.target_digest(), actor=actor)
    dp = plan.directories["codex-137"]
    assert dp.upgrade_path == ["1.3.7", "1.3.8", TARGET_VERSION]
    hooks = next(op for op in dp.operations if op.path == ".codex/hooks.json")
    assert hooks.action == "create"
    steps = list(hooks.upgrade_steps)
    assert steps[0]["from"] == "1.3.7" and steps[0]["to"] == "1.3.8"
    assert steps[0]["expected_digest"] == registry.step_digest(
        "1.3.8", "designer", "codex", "meta-flow", "meta-flow", ".codex/hooks.json"
    )
    assert steps[0]["expected_digest"] is not None
    assert steps[1]["from"] == "1.3.8" and steps[1]["to"] == TARGET_VERSION
    assert all("1.4.0" not in str(step) for step in steps)
    agents = next(op for op in dp.operations if op.path == "AGENTS.md")
    assert agents.upgrade_steps[0]["expected_digest"] == registry.step_digest(
        "1.3.8", "designer", "codex", "meta-flow", "meta-flow", "AGENTS.md"
    )
    assert agents.upgrade_steps[1]["expected_digest"] == registry.step_digest(
        TARGET_VERSION, "designer", "codex", "meta-flow", "meta-flow", "AGENTS.md"
    )


def test_plan_requires_known_target_and_inventory(tmp_path: Path) -> None:
    service = make_service(tmp_path)
    actor = make_actor()
    with pytest.raises(Exception) as excinfo:
        service.plan("missing-inv", builtin_registry().target_digest(), actor=actor)
    assert "UNKNOWN_INVENTORY" in str(excinfo.value)

    directory = make_directory(tmp_path, directory_id="worker-138", installed_version="1.3.8")
    service.register_inventory(make_inventory("inv-1", [directory]))
    with pytest.raises(Exception) as excinfo:
        service.plan("inv-1", "sha256:deadbeef", actor=actor)
    assert err.BLOCKER_UNKNOWN_TARGET in str(excinfo.value)


def test_plan_boundary_mismatch_and_global_write_policy(tmp_path: Path) -> None:
    registry = builtin_registry()
    actor = make_actor()
    bad_binding = make_directory(
        tmp_path,
        directory_id="bad-binding",
        installed_version="1.3.8",
        binding_ok=False,
        binding_target="other-project",
    )
    inventory = make_inventory("inv-b", [bad_binding])
    service = make_service(tmp_path, registry)
    service.register_inventory(inventory)
    plan = service.plan("inv-b", registry.target_digest(), actor=actor)
    assert plan.write_set == []
    assert plan.directories["bad-binding"].blockers[0].code == err.BLOCKER_BINDING_MISMATCH
    assert isinstance(actor, Actor)

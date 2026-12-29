"""Acceptance scenarios: 24-plan matrix, C/R1/R6, S02/S04/S09, A/B, adapter."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from test_upgrade_r5_support import (
    BASE_DOCS,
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

from meta_flow.upgrade_r5 import builtin_registry, normalize_observation
from meta_flow.upgrade_r5.baselines import HOSTS, ROLES
from meta_flow.upgrade_r5.digest import digest_bytes
from meta_flow.upgrade_r5.models import (
    TARGET_VERSION,
    AssetRoot,
    BusinessAssetRecord,
    InventoryEntryRecord,
    OpenItem,
    RequiredInput,
)


def reobserve(directory, registry, version: str = TARGET_VERSION):
    manifest = registry.target_manifest(
        version, directory.role, directory.host, directory.project_kind, directory.project_id
    )
    entries = {
        path: InventoryEntryRecord(
            path=path,
            kind=spec.kind,
            policy=spec.policy,
            baseline_version=version,
            load_status="observed",
        )
        for path, spec in manifest.items()
    }
    return replace(directory, installed_version=version, entries=entries)


def test_24_blank_plans_matrix_no_out_of_plan_write_and_clean_reruns(tmp_path: Path) -> None:
    registry = builtin_registry()
    actor = make_actor()
    service = make_service(tmp_path, registry)
    state_dir = tmp_path / "state"
    cases = [("fresh", None), ("1.3.8", "1.3.8"), ("1.3.7", "1.3.7")]
    plans = 0
    for case_name, installed_version in cases:
        for role in ROLES:
            for host in ("claude-code", "codex"):
                directory_id = f"{role}-{host}-{case_name}"
                directory = make_directory(
                    tmp_path,
                    directory_id=directory_id,
                    role=role,
                    host=host,
                    installed_version=installed_version,
                    install_baseline=installed_version is not None,
                    with_business_docs=True,
                    root_name=f"matrix-{directory_id}",
                )
                root = Path(directory.root)
                before = snapshot(root)
                docs_before = snapshot(root / "docs")
                state_before = snapshot(state_dir) if state_dir.exists() else None
                inventory_id = f"inv-{directory_id}"
                service.register_inventory(make_inventory(inventory_id, [directory]))
                plan = service.plan(
                    inventory_id, registry.target_digest(), actor=actor
                )
                plans += 1
                # Plan is pure read: target tree and local state are untouched.
                assert snapshot(root) == before, directory_id
                assert (snapshot(state_dir) if state_dir.exists() else None) == state_before
                manifest = registry.target_manifest(
                    TARGET_VERSION, role, host, "meta-flow", "meta-flow"
                )
                dp = plan.directories[directory_id]
                expected_paths = {str(root / path) for path in manifest}
                assert set(dp.expected_write_set) == expected_paths
                assert {op.path for op in dp.operations} == set(manifest)
                assert all("docs/" not in path for path in plan.write_set)
                assert not dp.blockers and not dp.conflicts
                if installed_version == "1.3.7" and host == "codex":
                    hooks_op = next(op for op in dp.operations if op.path == ".codex/hooks.json")
                    assert hooks_op.action == "create"
                    steps = list(hooks_op.upgrade_steps)
                    assert [s["from"] for s in steps] == ["1.3.7", "1.3.8"]
                    assert all("1.4.0" not in str(s) for s in steps)
                result = service.apply(
                    plan.plan_id, plan.expected_manifest_digest, actor=actor
                )
                assert result.status == "applied_pending_reload", directory_id
                assert result.write_set_outside == []
                assert set(result.write_set_actual) == expected_paths
                assert snapshot(root / "docs") == docs_before
                # Every manufactured file equals the candidate distribution.
                for path, spec in manifest.items():
                    assert (root / path).read_bytes() == spec.content, (directory_id, path)
                reload_result = service.verify_reload(
                    result.run_id,
                    f"reload-{directory_id}",
                    host_session_evidence(
                        service,
                        result.run_id,
                        f"reload-{directory_id}",
                        {directory_id: TARGET_VERSION},
                    ),
                    actor=make_actor(session_id=f"reload-{directory_id}"),
                )
                assert reload_result.status == "verified"
                assert reload_result.authority_granted is True
                # After cutover, two consecutive dry runs are clean and stable.
                updated = reobserve(directory, registry)
                inv2 = f"inv-{directory_id}-post"
                service.register_inventory(make_inventory(inv2, [updated]))
                settled = snapshot(root)
                plan_a = service.plan(inv2, registry.target_digest(), actor=actor)
                plan_b = service.plan(inv2, registry.target_digest(), actor=actor)
                assert plan_a.is_empty and plan_b.is_empty
                assert plan_a.write_set == [] and plan_b.write_set == []
                assert plan_a.plan_id == plan_b.plan_id
                assert snapshot(root) == settled
    assert plans == 24


def test_s02_long_term_docs_links_and_no_write_right(tmp_path: Path) -> None:
    registry = builtin_registry()
    actor = make_actor()
    directory = make_directory(tmp_path, directory_id="worker-s02", installed_version="1.3.8")
    root = Path(directory.root)
    docs_before = snapshot(root / "docs")
    service = make_service(tmp_path, registry)
    service.register_inventory(make_inventory("inv-s02", [directory]))
    plan = service.plan("inv-s02", registry.target_digest(), actor=actor)
    assets = {asset.path: asset for asset in plan.directories["worker-s02"].business_assets}
    expected_kinds = {
        "docs/architecture/ARCH-001.md": "architecture",
        "docs/design/DESIGN-001.md": "design",
        "docs/adr/ADR-001.md": "adr",
        "docs/specs/SPEC-001.md": "spec",
        "docs/interfaces/API-001.md": "interface",
        "docs/ops/RUNBOOK-001.md": "ops",
        "docs/custom/NOTES.md": "other",
    }
    for path, kind in expected_kinds.items():
        assert assets[path].kind == kind
        assert assets[path].exists and assets[path].digest
        assert assets[path].links_ok, assets[path].links
        assert assets[path].location == str(root / path)
        assert path not in {op.path for op in plan.directories["worker-s02"].operations}
    result = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    assert result.status == "applied_pending_reload"
    assert snapshot(root / "docs") == docs_before

    # Broken relative links stop switching for that directory.
    broken = make_directory(
        tmp_path,
        directory_id="worker-broken",
        installed_version="1.3.8",
        root_name="dir-broken",
    )
    write_file(
        Path(broken.root) / "docs/design/BROKEN.md",
        "# 设计\n\n引用 [丢失](../missing/NOPE.md)。\n",
    )
    service2 = make_service(tmp_path, registry, state_name="state2")
    service2.register_inventory(make_inventory("inv-broken", [broken]))
    plan2 = service2.plan("inv-broken", registry.target_digest(), actor=actor)
    dp2 = plan2.directories["worker-broken"]
    assert dp2.operations == [] and plan2.write_set == []
    codes = {b.code for b in dp2.blockers}
    assert "BUSINESS_ASSET_LINK_BROKEN" in codes
    broken_before = snapshot(Path(broken.root))
    result2 = service2.apply(plan2.plan_id, plan2.expected_manifest_digest, actor=actor)
    assert result2.status == "blocked"
    assert snapshot(Path(broken.root)) == broken_before

    # A candidate path overlapping a business asset is refused.
    collide = make_directory(
        tmp_path,
        directory_id="worker-collide",
        installed_version="1.3.8",
        root_name="dir-collide",
    )
    collide_root = Path(collide.root)
    claude_digest = digest_bytes((collide_root / "CLAUDE.md").read_bytes())
    collide.asset_roots = [AssetRoot("CLAUDE.md", "business")]
    collide.asset_records = {
        "CLAUDE.md": BusinessAssetRecord("CLAUDE.md", "business", claude_digest, True)
    }
    service3 = make_service(tmp_path, registry, state_name="state3")
    service3.register_inventory(make_inventory("inv-collide", [collide]))
    plan3 = service3.plan("inv-collide", registry.target_digest(), actor=actor)
    dp3 = plan3.directories["worker-collide"]
    assert any(b.code == "BUSINESS_ASSET_CONFLICT" for b in dp3.blockers)
    assert plan3.write_set == []
    collide_before = snapshot(collide_root)
    result3 = service3.apply(plan3.plan_id, plan3.expected_manifest_digest, actor=actor)
    assert result3.status == "blocked"
    assert snapshot(collide_root) == collide_before


def test_s04_missing_history_does_not_gate_and_input_gap_is_reported(tmp_path: Path) -> None:
    registry = builtin_registry()
    actor = make_actor()
    directory = make_directory(
        tmp_path,
        directory_id="worker-s04",
        installed_version="1.3.8",
        historical_artifacts=[
            "closed-tasks/",
            "run-state/",
            "events/",
            "heartbeats/",
            "old-leases/",
            "old-authorizations/",
            "verification-originals/",
            "logs/",
            "dev-records/",
            "task-packages/",
            "temp-handoffs/",
        ],
        open_items=[
            OpenItem(
                "t1",
                "续办任务",
                (
                    RequiredInput("input-missing", False, "owner-a", "补齐后重新验证"),
                    RequiredInput("input-present", True, "owner-b", "无需补充"),
                ),
            )
        ],
    )
    root = Path(directory.root)
    # Old process material exists but is irrelevant and must stay read-only.
    write_file(root / "logs/old.log", "historical log\n")
    write_file(root / "closed-tasks/old.yaml", "closed: true\n")
    before_root = snapshot(root)
    service = make_service(tmp_path, registry)
    service.register_inventory(make_inventory("inv-s04", [directory]))
    plan = service.plan("inv-s04", registry.target_digest(), actor=actor)
    dp = plan.directories["worker-s04"]
    assert not dp.blockers and not dp.conflicts
    assert plan.ignored_history and plan.ignored_history[0]["gate"] is False
    assert len(plan.input_gaps) == 1
    gap = plan.input_gaps[0]
    assert gap.input_id == "input-missing" and gap.item_id == "t1"
    assert gap.owner == "owner-a" and "重新验证" in gap.revalidate
    assert "logs/" not in {op.path for op in dp.operations}
    assert "closed-tasks/old.yaml" not in plan.write_set
    result = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    assert result.status == "applied_pending_reload"
    assert any(g["input_id"] == "input-missing" for g in result.input_gaps)
    after_root = snapshot(root)
    assert after_root["files"]["logs/old.log"] == before_root["files"]["logs/old.log"]
    assert after_root["files"]["closed-tasks/old.yaml"] == (
        before_root["files"]["closed-tasks/old.yaml"]
    )
    docs_before = {k: v for k, v in before_root["files"].items() if k.startswith("docs/")}
    docs_after = {k: v for k, v in after_root["files"].items() if k.startswith("docs/")}
    assert docs_after == docs_before


def test_s09_new_business_and_long_docs_edit_interrupt_retry_revert(tmp_path: Path) -> None:
    registry = builtin_registry()
    actor = make_actor()
    directory = make_directory(tmp_path, directory_id="worker-s09", installed_version="1.3.8")
    root = Path(directory.root)
    record = root / "docs/business/RECORD-001.md"
    write_file(record, "# 业务记录 001\n\n切换前新增原稿。\n")
    pre_doc = root / "docs/architecture/ARCH-PRE.md"
    write_file(pre_doc, "# 长期文档 PRE\n\n切换前新增。\n")
    pre_bytes = snapshot(root)
    service = make_service(tmp_path, registry)
    service.register_inventory(make_inventory("inv-s09", [directory]))
    plan = service.plan("inv-s09", registry.target_digest(), actor=actor)
    asset_paths = {a.path for a in plan.directories["worker-s09"].business_assets}
    assert "docs/business/RECORD-001.md" in asset_paths
    assert "docs/architecture/ARCH-PRE.md" in asset_paths
    assert all("docs/" not in path for path in plan.write_set)
    # Post-plan edit of the same long-term file and new business/long-term docs.
    write_file(record, "# 业务记录 001\n\n切换前原稿 + 预演后编辑。\n")
    post_record = root / "docs/business/RECORD-002.md"
    write_file(post_record, "# 业务记录 002\n\n切换前新增的第二个记录。\n")
    post_doc = root / "docs/architecture/ARCH-POST.md"
    write_file(post_doc, "# 长期文档 POST\n\n预演后新增。\n")
    # Inject interruption during application.
    recorder = FaultRecorder(crash_after_replace_count=1)
    service.fault_hook = recorder
    try:
        service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
        raise AssertionError("expected power loss")
    except PowerLoss:
        pass
    # Edit the same business file again after interruption.
    final_record = "# 业务记录 001\n\n切换前原稿 + 预演后编辑 + 中断后编辑。\n"
    write_file(record, final_record)
    resume_service = make_service(tmp_path, registry)
    resumed = resume_service.resume("run-0001", actor=make_actor(session_id="session-resume"))
    assert resumed.status == "resumed_pending_reload"
    assert record.read_text(encoding="utf-8") == final_record
    assert post_record.read_text(encoding="utf-8") == "# 业务记录 002\n\n切换前新增的第二个记录。\n"
    assert post_doc.read_text(encoding="utf-8") == "# 长期文档 POST\n\n预演后新增。\n"
    assert pre_doc.read_text(encoding="utf-8") == "# 长期文档 PRE\n\n切换前新增。\n"
    for rel in BASE_DOCS:
        assert digest_bytes((root / rel).read_bytes()) == pre_bytes["files"][rel]["digest"]
    reload_ok = resume_service.verify_reload(
        "run-0001",
        "reload-s09",
        host_session_evidence(resume_service, "run-0001", "reload-s09", {"worker-s09": TARGET_VERSION}),
        actor=make_actor(session_id="reload-s09"),
    )
    assert reload_ok.status == "verified"
    assert reload_ok.authority_granted is True
    # Retry then revert: new business/long-term docs and later edits survive.
    reverted = resume_service.revert("run-0001", actor=actor)
    assert reverted.status == "reverted"
    assert record.read_text(encoding="utf-8") == final_record
    assert post_record.is_file() and post_doc.is_file() and pre_doc.is_file()
    # Other managed files returned to original bytes.
    for rel in (".claude/settings.json", ".claude/agents/worker.md", "CLAUDE.md"):
        assert digest_bytes((root / rel).read_bytes()) == pre_bytes["files"][rel]["digest"]


def test_c_r1_custom_interrupt_recover_and_two_clean_plans(tmp_path: Path) -> None:
    registry = builtin_registry()
    actor = make_actor()
    directory = make_directory(tmp_path, directory_id="worker-r1", installed_version="1.3.8")
    root = Path(directory.root)
    customise_user_section(root / "CLAUDE.md", "## 自定义\n\nC/R1 定制保留。\n")
    write_file(root / "CLAUDE.md.new", "existing new\n")
    write_file(root / "CLAUDE.md.bak", "existing bak\n")
    docs_before = snapshot(root / "docs")
    service = make_service(tmp_path, registry)
    service.register_inventory(make_inventory("inv-r1", [directory]))
    plan = service.plan("inv-r1", registry.target_digest(), actor=actor)
    recorder = FaultRecorder(crash_after_replace_count=2)
    service.fault_hook = recorder
    with pytest.raises(PowerLoss):
        service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    resumed = make_service(tmp_path, registry).resume(
        "run-0001", actor=make_actor(session_id="session-resume")
    )
    assert resumed.status == "resumed_pending_reload"
    assert "C/R1 定制保留" in (root / "CLAUDE.md").read_text(encoding="utf-8")
    assert (root / "CLAUDE.md.new").read_text(encoding="utf-8") == "existing new\n"
    assert (root / "CLAUDE.md.bak").read_text(encoding="utf-8") == "existing bak\n"
    assert snapshot(root / "docs") == docs_before
    verified = make_service(tmp_path, registry).verify_reload(
        "run-0001",
        "reload-r1",
        host_session_evidence(
            service, "run-0001", "reload-r1", {directory.directory_id: TARGET_VERSION}
        ),
        actor=make_actor(session_id="reload-r1"),
    )
    assert verified.status == "verified" and verified.authority_granted is True
    # Re-inventory at 1.5.0 and run two dry runs: no unexpected changes.
    updated = reobserve(directory, registry)
    stable = snapshot(root)
    service2 = make_service(tmp_path, registry, state_name="state-post")
    service2.register_inventory(make_inventory("inv-r1-post", [updated]))
    plan1 = service2.plan("inv-r1-post", registry.target_digest(), actor=actor)
    plan2 = service2.plan("inv-r1-post", registry.target_digest(), actor=actor)
    assert plan1.is_empty and plan2.is_empty
    assert plan1.plan_id == plan2.plan_id
    assert snapshot(root) == stable
    assert not (tmp_path / "state-post").exists()


def test_a_b_isolation_plan_and_upgrade_only_project_a(tmp_path: Path) -> None:
    registry = builtin_registry()
    actor_a = make_actor(project_id="meta-flow", project_kind="meta-flow")
    dir_a = make_directory(
        tmp_path,
        directory_id="a-worker",
        project_id="meta-flow",
        project_kind="meta-flow",
        installed_version="1.3.8",
        root_name="project-a",
    )
    dir_b = make_directory(
        tmp_path,
        directory_id="b-worker",
        project_id="proj-b",
        project_kind="production",
        installed_version="1.3.8",
        root_name="project-b",
    )
    before_b = snapshot(Path(dir_b.root))
    inventory = make_inventory("inv-ab", [dir_a, dir_b])
    service = make_service(tmp_path, registry)
    service.register_inventory(inventory)
    plan = service.plan(
        "inv-ab", registry.target_digest(), dirs=["a-worker"], actor=actor_a
    )
    assert set(plan.directories) == {"a-worker"}
    result = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor_a)
    assert result.status == "applied_pending_reload"
    assert snapshot(Path(dir_b.root)) == before_b
    # Project B remains upgradable at its old version with its own actor.
    actor_b = make_actor(
        role="maintainer", project_id="proj-b", project_kind="production"
    )
    service_b = make_service(tmp_path, registry, state_name="state-b")
    service_b.register_inventory(make_inventory("inv-b", [dir_b]))
    plan_b = service_b.plan("inv-b", registry.target_digest(), actor=actor_b)
    assert "b-worker" in plan_b.directories
    assert not plan_b.directories["b-worker"].blockers
    assert snapshot(Path(dir_b.root)) == before_b


def test_upstream_adapter_conventions_and_root_resolver(tmp_path: Path) -> None:
    registry = builtin_registry()
    actor = make_actor()
    directory = make_directory(tmp_path, directory_id="worker-adapter", installed_version="1.3.8")
    manifest = registry.target_manifest(
        "1.3.8", directory.role, directory.host, directory.project_kind, directory.project_id
    )
    observation = {
        "inventoryId": "sp07-report-001",
        "machineAlias": "machine-b",
        # Sanitized report from B: no absolute directory from A, only stable
        # project ID and relative observed paths.
        "sharedRoot": None,
        "directories": [
            {
                "directoryId": "worker-adapter",
                "role": "worker",
                "host": "claude-code",
                "projectId": "meta-flow",
                "projectKind": "meta-flow",
                "installScope": "subproject",
                "installedVersion": "1.3.8",
                "conclusion": "direct",
                "binding": {"ok": True, "target": "workspace:meta-flow"},
                "capabilities": {"localTemplateBinding": False},
                "loadStatus": "observed",
                "entries": [
                    {
                        "path": path,
                        "kind": spec.kind,
                        "policy": spec.policy,
                        "baselineVersion": "1.3.8",
                        "loadStatus": "observed",
                        "observedPath": path,
                    }
                    for path, spec in manifest.items()
                ],
                "assetRoots": [{"path": "docs", "kind": "mixed"}],
                "assets": [
                    {
                        "path": asset.path,
                        "kind": asset.kind,
                        "digest": asset.digest,
                        "exists": True,
                    }
                    for asset in directory.asset_records.values()
                ],
                "openItems": [
                    {
                        "itemId": "t1",
                        "title": "续办",
                        "requiredInputs": [
                            {
                                "inputId": "in-1",
                                "present": False,
                                "owner": "owner-a",
                                "revalidate": "补齐后复验",
                            }
                        ],
                    }
                ],
            }
        ],
        "sharedConsumers": {},
        "sourceConfidence": {"entries": "observed", "assets": "observed"},
    }
    inventory = normalize_observation(
        observation, root_resolver=lambda info: directory.root
    )
    assert inventory.inventory_id == "sp07-report-001"
    normalized_dir = inventory.directories["worker-adapter"]
    assert normalized_dir.root == directory.root
    assert normalized_dir.entries["CLAUDE.md"].observed_path == "CLAUDE.md"
    assert normalized_dir.open_items[0].required_inputs[0].input_id == "in-1"
    assert normalized_dir.asset_records["docs/adr/ADR-001.md"].kind == "adr"
    assert inventory.source_confidence["entries"] == "observed"
    service = make_service(tmp_path, registry)
    service.register_inventory(observation, root_resolver=lambda info: directory.root)
    plan = service.plan("sp07-report-001", registry.target_digest(), actor=actor)
    assert plan.directories["worker-adapter"].operations
    assert plan.input_gaps[0].input_id == "in-1"


def test_four_roles_two_hosts_manifests_and_role_files_protected() -> None:
    registry = builtin_registry()
    for role in ROLES:
        for host in HOSTS:
            manifest = registry.target_manifest(
                TARGET_VERSION, role, host, "meta-flow", "meta-flow"
            )
            host_set = ("claude-code", "codex") if host == "both" else (host,)
            if "claude-code" in host_set:
                assert "CLAUDE.md" in manifest
                assert f".claude/agents/{role}.md" in manifest
                assert ".claude/settings.json" in manifest
            if "codex" in host_set:
                assert "AGENTS.md" in manifest
                assert ".codex/hooks.json" in manifest
            for tool, base in (("codex", ".agents"), ("claude-code", ".claude")):
                reviewer = f"{base}/skills/reviewer/SKILL.md"
                assert (reviewer in manifest) == (tool in host_set)
                if tool in host_set:
                    assert manifest[reviewer].policy == "protected"
                for skill in ("skill-a", "skill-b", "skill-c"):
                    assert f"{base}/skills/{skill}/SKILL.md" not in manifest
            assert ".meta-flow/install.yaml" in manifest
            assert f".meta-flow/anchors/{role}.json" in manifest

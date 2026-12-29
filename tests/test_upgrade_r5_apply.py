"""Apply behavior: three-way merge, customization protection, pre-checks, shared isolation."""

from __future__ import annotations

import json
from dataclasses import replace
from hashlib import sha256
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
    make_readonly_probe,
    make_service,
    make_shared_root,
    snapshot,
    write_file,
)

from meta_flow.upgrade_r5 import RevertCompatibility, UpgradeError, builtin_registry
from meta_flow.upgrade_r5 import errors as err
from meta_flow.upgrade_r5.models import TARGET_VERSION, SharedConsumer


def _plan_and_apply(tmp_path, service, inventory, actor, *, scope=None):
    service.register_inventory(inventory)
    plan = service.plan(inventory.inventory_id, service.registry.target_digest(), actor=actor)
    result = service.apply(
        plan.plan_id,
        plan.expected_manifest_digest,
        scope,
        actor=actor,
    )
    return plan, result


def test_apply_direct_replace_merge_and_reload(tmp_path: Path) -> None:
    registry = builtin_registry()
    actor = make_actor()
    directory = make_directory(tmp_path, directory_id="worker-138", installed_version="1.3.8")
    root = Path(directory.root)
    # User customisation in a user section must be preserved while managed changes.
    customise_user_section(root / "CLAUDE.md", "## 自定义\n\n保留我的入口说明。\n")
    # Existing .new/.bak files must never be overwritten.
    write_file(root / "CLAUDE.md.new", "old new file\n")
    write_file(root / "CLAUDE.md.bak", "old bak file\n")
    docs_before = snapshot(root / "docs")
    service = make_service(tmp_path, registry)
    plan, result = _plan_and_apply(
        tmp_path, service, make_inventory("inv-apply", [directory]), actor
    )
    dp = plan.directories["worker-138"]
    claude_op = next(op for op in dp.operations if op.path == "CLAUDE.md")
    assert claude_op.action == "merge" and claude_op.merged
    assert claude_op.user_section_digest
    assert result.status == "applied_pending_reload"
    assert result.applied_directories == ["worker-138"]
    assert result.authority_granted is False
    assert result.reload_required is True
    assert result.write_set_outside == []
    assert set(result.write_set_actual) == set(result.write_set_expected)
    assert len(result.receipts) == len(dp.operations)
    assert result.backup_location is not None and Path(result.backup_location).is_dir()
    assert Path(result.ledger_path).is_file()
    # Merged file keeps user section and adopts target managed body.
    merged_text = (root / "CLAUDE.md").read_text(encoding="utf-8")
    assert "保留我的入口说明" in merged_text
    assert TARGET_VERSION in merged_text
    assert (root / "CLAUDE.md.new").read_text(encoding="utf-8") == "old new file\n"
    assert (root / "CLAUDE.md.bak").read_text(encoding="utf-8") == "old bak file\n"
    assert snapshot(root / "docs") == docs_before
    # Plain managed files now equal targets.
    target = registry.target_manifest(TARGET_VERSION, "worker", "claude-code", "meta-flow", "meta-flow")
    for rel in (".claude/settings.json", ".claude/agents/worker.md", ".meta-flow/install.yaml"):
        assert digest_bytes_match(root / rel, target[rel].content), rel
    # Reload requires a new session, external evidence and correct effective version.
    same_session = service.verify_reload(
        "run-0001",
        actor.session_id,
        {"worker-138": TARGET_VERSION},
        actor=make_actor(session_id="session-reload-2"),
    )
    assert same_session.status == "denied"
    wrong = service.verify_reload(
        "run-0001",
        "session-wrong",
        host_session_evidence(
            service, "run-0001", "session-wrong", {"worker-138": "1.3.8"}
        ),
        actor=make_actor(session_id="session-wrong"),
    )
    assert wrong.status == "blocked" and wrong.authority_granted is False
    verified = service.verify_reload(
        "run-0001",
        "session-reload-2",
        host_session_evidence(
            service, "run-0001", "session-reload-2", {"worker-138": TARGET_VERSION}
        ),
        actor=make_actor(session_id="session-reload-2"),
    )
    assert verified.status == "verified"
    assert verified.authority_granted is True and verified.block_cleared is True
    # Re-plan against 1.5.0 inventory is empty and pure read.
    updated = make_directory(
        tmp_path,
        directory_id="worker-138",
        installed_version=TARGET_VERSION,
        with_business_docs=False,
        install_baseline=False,
    )
    # keep customized CLAUDE.md from applied directory
    before = snapshot(root)
    service2 = make_service(tmp_path, registry)
    service2.register_inventory(make_inventory("inv-150", [updated]))
    plan2 = service2.plan("inv-150", registry.target_digest(), actor=actor)
    plan3 = service2.plan("inv-150", registry.target_digest(), actor=actor)
    assert plan2.plan_id == plan3.plan_id
    assert snapshot(root) == before


def digest_bytes_match(path: Path, expected: bytes) -> bool:
    from meta_flow.upgrade_r5.digest import digest_bytes

    return digest_bytes(path.read_bytes()) == digest_bytes(expected)


@pytest.mark.parametrize("change", ["rule", "skill"])
def test_only_current_manifest_tracks_authoring_changes(monkeypatch, change):
    from meta_flow.host_adapter.role_skills import _GUIDES
    from meta_flow.host_adapter.rules import ROLE_BODIES, ROLE_RULES

    registry = builtin_registry()
    previous = {v: registry.target_digest(v) for v in ("1.5.0", "1.5.1", TARGET_VERSION)}
    if change == "rule":
        rules = ROLE_RULES["worker"]
        monkeypatch.setitem(rules, "W1", rules["W1"] + "先核关键假设。")
        monkeypatch.setitem(ROLE_BODIES, "worker", "\n\n".join(rules.values()))
    else:
        guide = _GUIDES["task-execution"]
        updated = (*guide[:2], guide[2] + "设计偏差交 Designer。", *guide[3:])
        monkeypatch.setitem(_GUIDES, "task-execution", updated)
    assert registry.target_digest() != previous[TARGET_VERSION]
    historical = ("1.5.0", "1.5.1")
    assert {v: registry.target_digest(v) for v in historical} == {v: previous[v] for v in historical}


def test_150_baselines_before_rule_changes():
    from meta_flow.upgrade_r5.baselines import historical_codex_baseline, policy_baselines

    # Measured on ba78e9b before changing G or any skill. The registry and the
    # tagged release, two local policy revisions and pre-fix hooks are distinct.
    assert builtin_registry().target_digest("1.5.0") == (
        "sha256:252b5d4952019d2d7700907bcc2697631b589635099bcb285fb1dbc6672281bc"
    )
    args = ("maintainer", "both", "production", "demo")
    versions = [*policy_baselines(*args), historical_codex_baseline(*args)]
    assert [sha256(v[".meta-flow/install.yaml"]).hexdigest() for v in versions] == [
        "b657fda1fe46cd56a5a7ca954c7895b158b7193aba0cc45bed3c7a2676a63e02",
        "e83f82a4689dbee76f049db7d68ca69cbba58be238fdf2f208aa0a7833497471",
        "d496a65fc08f0c5bd2122f121a9af99c4b943aca569088cfd186de83e086cde7",
        "2c638b9131413882a076535409bde498e37df6202b42918626484fe49e6ff275",
    ]


def test_upgrade_from_released_151(tmp_path: Path) -> None:
    from meta_flow.inventory.fixtures import support_matrix

    registry = builtin_registry()
    # Measured with the v1.5.1 release wheel (a46db2b) across all roles and hosts.
    assert registry.target_digest("1.5.1") == (
        "sha256:6d5472f0cb03b45271f8b3052a44f67e594ff21d693729df937cc707ef4460b0"
    )
    assert registry.upgrade_path("1.5.1") == ("1.5.1", TARGET_VERSION)
    assert any(
        pair["from"] == "1.5.1" and pair["to"] == TARGET_VERSION and pair["proven"]
        for pair in support_matrix()["direct_upgrades"]
    )
    directory = make_directory(
        tmp_path, directory_id="worker-151", host="both", installed_version="1.5.1"
    )
    root = Path(directory.root)
    old_bytes = {
        "AGENTS.md": "adc0c300d631036249f06fbc85a7a3e536f9108038279fcf8f56b183827396f9",
        "CLAUDE.md": "7f4386cd3a72bdd0aa80d550fbdbecd26352fab220853cea552914d03e5b64a7",
        ".agents/skills/task-execution/SKILL.md": "c0639d5a0f639696787fd1e3027389e1f278cc86164bb13ddb76fa1160f3fff0",
    }
    for path, digest in old_bytes.items():
        assert sha256((root / path).read_bytes()).hexdigest() == digest
    for name in ("AGENTS.md", "CLAUDE.md"):
        customise_user_section(root / name, f"keep {name}")
    _, result = _plan_and_apply(
        tmp_path,
        make_service(tmp_path, registry),
        make_inventory("inv-151", [directory]),
        make_actor(),
    )
    assert result.status == "applied_pending_reload"
    for name in ("AGENTS.md", "CLAUDE.md"):
        entry = (root / name).read_text(encoding="utf-8")
        assert f"keep {name}" in entry and TARGET_VERSION in entry
    target = registry.target_manifest(TARGET_VERSION, "worker", "both", "meta-flow", "meta-flow")
    for base in (".agents", ".claude"):
        for name in ("task-execution", "self-verification", "readonly-review"):
            rel = f"{base}/skills/{name}/SKILL.md"
            assert (root / rel).read_bytes() == target[rel].content
            assert TARGET_VERSION.encode() in target[rel].content


@pytest.mark.parametrize("version", ["1.3.8", "1.5.1"])
def test_apply_conflicts_customized_skills_and_reviewer_preserve_all(
    tmp_path: Path, version: str
) -> None:
    registry = builtin_registry()
    actor = make_actor()
    directory = make_directory(tmp_path, directory_id="worker-custom", installed_version=version)
    root = Path(directory.root)
    customized = [
        ".claude/skills/skill-a/SKILL.md",
        ".claude/skills/skill-b/SKILL.md",
        ".claude/skills/skill-c/SKILL.md",
    ]
    for rel in customized:
        with (root / rel).open("a", encoding="utf-8") as handle:
            handle.write("\n用户定制内容\n")
    reviewer = root / ".claude/skills/reviewer/SKILL.md"
    with reviewer.open("a", encoding="utf-8") as handle:
        handle.write("\n用户定制 reviewer\n")
    write_file(root / "CLAUDE.md.new", "old new\n")
    write_file(root / "CLAUDE.md.bak", "old bak\n")
    before = snapshot(root)
    service = make_service(tmp_path, registry)
    plan, result = _plan_and_apply(
        tmp_path, service, make_inventory("inv-custom", [directory]), actor
    )
    dp = plan.directories["worker-custom"]
    codes = {c.path: c.code for c in dp.conflicts}
    assert codes[".claude/skills/skill-a/SKILL.md"] in (
        err.CONFLICT_CUSTOMIZED, err.CONFLICT_PROTECTED_CUSTOMIZED
    )
    assert codes[".claude/skills/skill-b/SKILL.md"] in (
        err.CONFLICT_CUSTOMIZED, err.CONFLICT_PROTECTED_CUSTOMIZED
    )
    assert codes[".claude/skills/skill-c/SKILL.md"] in (
        err.CONFLICT_CUSTOMIZED, err.CONFLICT_PROTECTED_CUSTOMIZED
    )
    assert codes[".claude/skills/reviewer/SKILL.md"] == err.CONFLICT_PROTECTED_CUSTOMIZED
    assert result.status == "blocked"
    assert result.run_id is None
    assert snapshot(root) == before
    assert not (tmp_path / "state").exists()
    assert len(result.conflicts) == 4


def test_apply_drift_rejects_directory_and_dependency_group_partial(tmp_path: Path) -> None:
    registry = builtin_registry()
    actor = make_actor()
    shared_root = make_shared_root(tmp_path, "1.3.8", registry)
    dir_a = make_directory(
        tmp_path,
        directory_id="a-dir",
        installed_version="1.3.8",
        capability=True,
        shared_deps=["core-skill"],
    )
    dir_b = make_directory(
        tmp_path,
        directory_id="b-dir",
        installed_version="1.3.8",
        capability=True,
        shared_deps=["core-skill"],
    )
    dir_c = make_directory(tmp_path, directory_id="c-dir", installed_version="1.3.8")
    inventory = make_inventory(
        "inv-drift",
        [dir_a, dir_b, dir_c],
        shared_root=shared_root,
        shared_consumers={
            "core-skill": [
                SharedConsumer("demo-b", "1.3.8", "left_old", False),
            ]
        },
    )
    service = make_service(tmp_path, registry)
    service.register_inventory(inventory)
    plan = service.plan("inv-drift", registry.target_digest(), actor=actor)
    assert plan.directories["a-dir"].shared_mode == "local_copy"
    assert plan.directories["b-dir"].shared_mode == "local_copy"
    assert any("a-dir" in members and "b-dir" in members
               for members in plan.dependency_groups.values())
    before_b = snapshot(Path(dir_b.root))
    before_c = snapshot(Path(dir_c.root))
    # Drift one managed file in directory A after planning.
    drifted = Path(dir_a.root) / "CLAUDE.md"
    drifted.write_text(drifted.read_text(encoding="utf-8") + "drift\n", encoding="utf-8")
    result = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    assert result.status == "partial"
    rejected = {item["directory_id"]: item["code"] for item in result.rejected_directories}
    assert rejected["a-dir"] == err.REJECT_DRIFT
    assert rejected["b-dir"] == err.REJECT_DEPENDENCY
    assert result.applied_directories == ["c-dir"]
    assert snapshot(Path(dir_b.root)) == before_b
    assert snapshot(Path(dir_c.root)) != before_c
    assert result.authority_granted is False
    # Partial install cannot grant authority after reload.
    reload_result = service.verify_reload(
        "run-0001",
        "session-reload",
        host_session_evidence(service, "run-0001", "session-reload", {"c-dir": TARGET_VERSION}),
        actor=make_actor(session_id="session-reload"),
    )
    assert reload_result.status == "partial_not_authorized"
    assert reload_result.authority_granted is False


def test_apply_readonly_rejects_directory_and_group(tmp_path: Path) -> None:
    registry = builtin_registry()
    actor = make_actor()
    shared_root = make_shared_root(tmp_path, "1.3.8", registry)
    dir_a = make_directory(
        tmp_path,
        directory_id="a-dir",
        installed_version="1.3.8",
        capability=True,
        shared_deps=["common-rules"],
    )
    dir_b = make_directory(
        tmp_path,
        directory_id="b-dir",
        installed_version="1.3.8",
        capability=True,
        shared_deps=["common-rules"],
    )
    inventory = make_inventory(
        "inv-ro",
        [dir_a, dir_b],
        shared_root=shared_root,
        shared_consumers={
            "common-rules": [SharedConsumer("demo-b", "1.3.8", "left_old", False)]
        },
    )
    service = make_service(
        tmp_path,
        registry,
        write_probe=make_readonly_probe([Path(dir_a.root)]),
    )
    service.register_inventory(inventory)
    plan = service.plan("inv-ro", registry.target_digest(), actor=actor)
    before = snapshot(Path(dir_a.root))
    before_b = snapshot(Path(dir_b.root))
    result = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    assert result.status == "blocked"
    rejected = {item["directory_id"]: item["code"] for item in result.rejected_directories}
    assert rejected["a-dir"] == err.REJECT_READ_ONLY
    assert rejected["b-dir"] == err.REJECT_DEPENDENCY
    assert snapshot(Path(dir_a.root)) == before
    assert snapshot(Path(dir_b.root)) == before_b
    assert not (tmp_path / "state").exists()


def test_apply_stale_manifest_scope_and_cross_project_isolation(tmp_path: Path) -> None:
    registry = builtin_registry()
    actor = make_actor(project_id="meta-flow")
    dir_a = make_directory(
        tmp_path,
        directory_id="a-worker",
        project_id="meta-flow",
        project_kind="meta-flow",
        installed_version="1.3.8",
    )
    dir_b = make_directory(
        tmp_path,
        directory_id="b-worker",
        project_id="proj-b",
        project_kind="production",
        role="worker",
        installed_version="1.3.8",
    )
    inventory = make_inventory("inv-ab", [dir_a, dir_b])
    service = make_service(tmp_path, registry)
    service.register_inventory(inventory)
    plan = service.plan("inv-ab", registry.target_digest(), actor=actor)
    # Cross-project isolation is enforced at Plan: B is never read or planned
    # for an actor of project A and is recorded as filtered.
    assert "a-worker" in plan.directories
    assert "b-worker" not in plan.directories
    assert {
        item["directory_id"] for item in plan.filtered_directories
    } == {"b-worker"}
    assert plan.filtered_directories[0]["code"] == err.REJECT_CROSS_PROJECT
    assert "root" not in plan.filtered_directories[0]
    assert all(str(Path(dir_b.root)) not in path for path in plan.write_set)
    with pytest.raises(UpgradeError) as excinfo:
        service.plan(
            "inv-ab",
            registry.target_digest(),
            dirs=["b-worker"],
            actor=actor,
        )
    assert excinfo.value.code == err.REJECT_CROSS_PROJECT
    # Stale expected manifest -> no writes.
    before_a = snapshot(Path(dir_a.root))
    stale = service.apply(plan.plan_id, "sha256:stale", actor=actor)
    assert stale.status == "stale"
    assert snapshot(Path(dir_a.root)) == before_a
    before_b = snapshot(Path(dir_b.root))
    # Project B stays untouched while A applies normally.
    result = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    assert result.status == "applied_pending_reload"
    assert "a-worker" in result.applied_directories
    assert "b-worker" not in result.applied_directories
    assert snapshot(Path(dir_b.root)) == before_b


def test_apply_scope_limits_write_set(tmp_path: Path) -> None:
    registry = builtin_registry()
    actor = make_actor()
    dir_a = make_directory(tmp_path, directory_id="dir-a", installed_version="1.3.8")
    dir_b = make_directory(tmp_path, directory_id="dir-b", installed_version="1.3.8")
    inventory = make_inventory("inv-scope", [dir_a, dir_b])
    service = make_service(tmp_path, registry)
    service.register_inventory(inventory)
    plan = service.plan("inv-scope", registry.target_digest(), actor=actor)
    before_b = snapshot(Path(dir_b.root))
    result = service.apply(
        plan.plan_id,
        plan.expected_manifest_digest,
        {"directories": ["dir-a"]},
        actor=actor,
    )
    assert result.status == "applied_pending_reload"
    assert result.applied_directories == ["dir-a"]
    assert snapshot(Path(dir_b.root)) == before_b
    assert all(str(Path(dir_b.root)) not in path for path in result.write_set_actual)
    # Unknown scope directory is denied without any write.
    before_a = snapshot(Path(dir_a.root))
    denied = service.apply(
        plan.plan_id,
        plan.expected_manifest_digest,
        {"directories": ["not-in-plan"]},
        actor=actor,
    )
    assert denied.status == "blocked"
    assert denied.rejected_directories[0]["code"] == err.REJECT_SCOPE_DENIED
    assert snapshot(Path(dir_a.root)) == before_a


def test_apply_business_assets_edited_after_plan_preserved(tmp_path: Path) -> None:
    registry = builtin_registry()
    actor = make_actor()
    directory = make_directory(tmp_path, directory_id="worker-assets", installed_version="1.3.8")
    root = Path(directory.root)
    service = make_service(tmp_path, registry)
    inventory = make_inventory("inv-assets", [directory])
    service.register_inventory(inventory)
    plan = service.plan("inv-assets", registry.target_digest(), actor=actor)
    # Post-plan business edits and new long-term/business documents.
    design = root / "docs/design/DESIGN-001.md"
    design.write_text(design.read_text(encoding="utf-8") + "\n用户新编辑\n", encoding="utf-8")
    new_record = root / "docs/business/RECORD-001.md"
    write_file(new_record, "# 新业务记录\n\n切换前新增。\n")
    new_doc = root / "docs/architecture/ARCH-002.md"
    write_file(new_doc, "# 新长期文档\n\n切换后新增。\n")
    design_digest = design.read_bytes()
    record_digest = new_record.read_bytes()
    doc_digest = new_doc.read_bytes()
    result = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    assert result.status == "applied_pending_reload"
    assert design.read_bytes() == design_digest
    assert new_record.read_bytes() == record_digest
    assert new_doc.read_bytes() == doc_digest
    changes = {(c["path"], c["change"]) for c in result.business_asset_changes}
    assert ("docs/design/DESIGN-001.md", "modified") in changes
    assert ("docs/business/RECORD-001.md", "created") in changes
    assert ("docs/architecture/ARCH-002.md", "created") in changes
    assert all("docs/" not in path for path in result.write_set_actual)


def test_apply_binding_rebound_and_space_failure(tmp_path: Path) -> None:
    registry = builtin_registry()
    actor = make_actor()
    directory = make_directory(tmp_path, directory_id="worker-live", installed_version="1.3.8")
    live_inventory = {"value": make_inventory("inv-live", [directory])}

    def provider(inventory_id: str):
        assert inventory_id == "inv-live"
        return live_inventory["value"]

    service = make_service(tmp_path, registry, inventory_provider=provider)
    plan = service.plan("inv-live", registry.target_digest(), actor=actor)
    live_inventory["value"].directories["worker-live"].binding_ok = False
    before = snapshot(Path(directory.root))
    result = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    assert result.status == "blocked"
    assert result.rejected_directories[0]["code"] == err.REJECT_BINDING_REBOUND
    assert snapshot(Path(directory.root)) == before
    assert not (tmp_path / "state").exists()

    directory2 = make_directory(tmp_path, directory_id="worker-space", installed_version="1.3.8")
    service2 = make_service(
        tmp_path, registry, space_probe=lambda path, needed: False, state_name="state2"
    )
    plan2, result2 = _plan_and_apply(
        tmp_path, service2, make_inventory("inv-space", [directory2]), actor
    )
    assert result2.status == "blocked"
    assert result2.rejected_directories[0]["code"] == err.REJECT_INSUFFICIENT_SPACE
    assert not (tmp_path / "state2").exists()


@pytest.mark.parametrize("independent", [False, True])
def test_registered_rebinding_before_apply(tmp_path: Path, independent: bool) -> None:
    service = make_service(tmp_path)
    actor = make_actor()
    bound = make_directory(
        tmp_path, directory_id="bound", binding_target="A", dependency_group="pair"
    )
    peer = make_directory(tmp_path, directory_id="peer", dependency_group="pair")
    others = [make_directory(tmp_path, directory_id="other")] if independent else []
    service.register_inventory(make_inventory("binding", [bound, peer, *others]))
    plan = service.plan("binding", service.registry.target_digest(), actor=actor)
    before = [snapshot(Path(d.root)) for d in (bound, peer)]
    rebound = replace(bound, binding_target="B")
    assert rebound.binding_ok
    service.register_inventory(make_inventory("binding", [rebound, peer, *others]))

    result = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    rejected = {item["directory_id"]: item for item in result.rejected_directories}
    assert rejected["bound"]["code"] == err.REJECT_BINDING_REBOUND
    assert "binding target changed" in rejected["bound"]["reason"]
    assert rejected["peer"]["code"] == err.REJECT_DEPENDENCY
    assert [snapshot(Path(d.root)) for d in (bound, peer)] == before
    assert not result.authority_granted
    if independent:
        assert result.status == "partial"
        assert result.applied_directories == ["other"]
        assert sorted(result.write_set_actual) == sorted(plan.directories["other"].expected_write_set)
    else:
        assert result.status == "blocked"
        assert not result.write_set_actual and result.run_id is None
        assert not service.state_dir.exists()


@pytest.mark.parametrize(
    ("change", "initial", "current"),
    [
        ("add", ("A",), ("A", "B")),
        ("remove", ("A", "B"), ("A",)),
        ("replace", ("A", "B"), ("A", "C")),
        ("reorder", ("A", "B"), ("B", "A")),
        ("root", ("A",), ("A",)),
        ("dependency", ("A",), ("A",)),
        ("incompatible", ("A",), ("A",)),
        ("scoped", ("A",), ("A", "B")),
    ],
)
def test_shared_impact_before_apply(tmp_path: Path, change, initial, current) -> None:
    actor = make_actor()
    root = make_shared_root(tmp_path)
    directory = make_directory(tmp_path, directory_id="worker", shared_deps=["core-skill"])

    def consumers(ids):
        return {"core-skill": [SharedConsumer(i, "1.3.8", "observed", True) for i in ids]}

    live = make_inventory("impact", [directory], shared_root=root, shared_consumers=consumers(initial))
    service = make_service(tmp_path, inventory_provider=lambda _id: live)
    plan = service.plan("impact", service.registry.target_digest(), actor=actor)
    shared = "shared:core-skill"
    assert plan.directories[shared].operations and plan.directories["worker"].operations
    live.shared_consumers = consumers(current)
    if change == "root":
        live.shared_root = str(make_shared_root(tmp_path / "other"))
    elif change == "dependency":
        directory.shared_deps = []
    elif change == "incompatible":
        live.shared_consumers["core-skill"] = [SharedConsumer("A", "1.3.8", "left_old")]
    before = snapshot(tmp_path)
    scope = ["worker"] if change == "scoped" else None
    result = service.apply(plan.plan_id, plan.expected_manifest_digest, scope, actor=actor)
    if change == "reorder":
        assert result.status == "applied_pending_reload"
        assert not result.rejected_directories
        assert sorted(result.write_set_actual) == plan.write_set
        return
    assert result.status == "blocked"
    rejected = {item["directory_id"]: item for item in result.rejected_directories}
    source, peer = ("worker", shared) if change == "dependency" else (shared, "worker")
    if change != "scoped":
        assert rejected[source]["code"] == err.REJECT_IMPACT_CHANGED
        assert rejected[source]["next_action"] == "replan"
    assert rejected[peer]["code"] == err.REJECT_DEPENDENCY
    assert rejected[peer]["next_action"] == "replan"
    assert result.run_id is None and not result.write_set_actual
    assert snapshot(tmp_path) == before


def test_registered_shared_impact_after_interruption(tmp_path: Path) -> None:
    actor = make_actor()
    service = make_service(tmp_path)
    directory = make_directory(tmp_path, directory_id="worker", shared_deps=["core-skill"])
    consumers = [SharedConsumer("A", "1.3.8", "observed", True)]
    inventory = make_inventory(
        "impact", [directory], shared_root=make_shared_root(tmp_path),
        shared_consumers={"core-skill": consumers},
    )
    service.register_inventory(inventory)
    plan = service.plan("impact", service.registry.target_digest(), actor=actor)
    service.fault_hook = FaultRecorder(crash_after_replace_count=1)
    with pytest.raises(PowerLoss):
        service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    service.fault_hook = None
    before = snapshot(tmp_path)
    consumers.append(SharedConsumer("B", "1.3.8", "observed", True))
    for action in (service.resume, service.revert):
        blocked = action("run-0001", actor=actor)
        assert blocked.status == "blocked" and "consumer set changed" in blocked.message
        assert snapshot(tmp_path) == before
    consumers.pop()
    assert service.resume("run-0001", actor=actor).status == "resumed_pending_reload"
    consumers.append(SharedConsumer("B", "1.3.8", "observed", True))
    check = service.verify_reload(
        "run-0001",
        "reload",
        host_session_evidence(service, "run-0001", "reload", {"worker": TARGET_VERSION}),
        actor=make_actor(session_id="reload"),
    )
    assert check.status == "blocked" and not check.authority_granted
    assert "consumer set changed" in check.mismatches[0]["reason"]


def test_shared_template_global_update_and_production_forbidden(tmp_path: Path) -> None:
    registry = builtin_registry()
    shared_root = make_shared_root(tmp_path, "1.3.8", registry)
    directory = make_directory(
        tmp_path,
        directory_id="meta-worker",
        installed_version="1.3.8",
        shared_deps=["core-skill"],
    )
    consumers = {
        "core-skill": [SharedConsumer("meta-flow", "1.3.8", "observed", True)]
    }
    meta_actor = make_actor(role="maintainer", project_id="meta-flow",
                            project_kind="meta-flow")
    service = make_service(tmp_path, registry)
    inventory = make_inventory(
        "inv-global", [directory], shared_root=shared_root, shared_consumers=consumers
    )
    service.register_inventory(inventory)
    plan = service.plan("inv-global", registry.target_digest(), actor=meta_actor)
    decision = plan.shared_decisions[0]
    assert decision.mode == "global"
    pseudo = plan.directories["shared:core-skill"]
    assert pseudo.operations
    result = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=meta_actor)
    assert result.status == "applied_pending_reload"
    assert "shared:core-skill" in result.applied_directories
    target_shared = registry.shared_manifest(TARGET_VERSION)["core-skill"][0]
    assert (shared_root / target_shared.path).read_bytes() == target_shared.content
    reload_result = service.verify_reload(
        "run-0001",
        "new-session",
        host_session_evidence(
            service, "run-0001", "new-session", {"meta-worker": TARGET_VERSION}
        ),
        actor=make_actor(session_id="new-session"),
    )
    assert reload_result.status == "verified"
    assert reload_result.authority_granted is True

    # Production maintainer cannot update global templates even with capability flag.
    directory2 = make_directory(
        tmp_path,
        directory_id="prod-worker",
        project_id="proj-a",
        project_kind="production",
        installed_version="1.3.8",
        capability=False,
        shared_deps=["core-skill"],
        root_name="dir-prod",
    )
    prod_actor = make_actor(
        role="maintainer",
        project_id="proj-a",
        project_kind="production",
        can_write_global=True,
    )
    service2 = make_service(tmp_path, registry, state_name="state2")
    inventory2 = make_inventory(
        "inv-prod",
        [directory2],
        shared_root=shared_root,
        shared_consumers=consumers,
    )
    service2.register_inventory(inventory2)
    before_shared = snapshot(shared_root)
    plan2 = service2.plan("inv-prod", registry.target_digest(), actor=prod_actor)
    decision2 = plan2.shared_decisions[0]
    assert decision2.mode == "blocked"
    assert plan2.directories["prod-worker"].blockers[0].code == (
        err.BLOCKER_SHARED_UNSUPPORTED
    )
    assert plan2.write_set == []
    result2 = service2.apply(plan2.plan_id, plan2.expected_manifest_digest, actor=prod_actor)
    assert result2.status == "blocked"
    assert snapshot(shared_root) == before_shared


def test_shared_left_old_uses_project_local_copy_and_preserves_b(tmp_path: Path) -> None:
    registry = builtin_registry()
    shared_root = make_shared_root(tmp_path, "1.3.8", registry)
    before_shared = snapshot(shared_root)
    dir_a = make_directory(
        tmp_path,
        directory_id="a-worker",
        project_id="meta-flow",
        project_kind="meta-flow",
        installed_version="1.3.8",
        capability=True,
        shared_deps=["core-skill", "common-rules"],
    )
    dir_b = make_directory(
        tmp_path,
        directory_id="b-worker",
        project_id="proj-b",
        project_kind="production",
        installed_version="1.3.8",
        root_name="dir-b",
    )
    root_a = Path(dir_a.root)
    (root_a / ".meta-flow/template-bindings.json").write_text(
        json.dumps({"bindings": {"custom": {"mode": "custom"}}, "userKey": 1}, indent=2)
        + "\n",
        encoding="utf-8",
    )
    before_b = snapshot(Path(dir_b.root))
    consumers = {
        "core-skill": [SharedConsumer("proj-b", "1.3.8", "left_old", False)],
        "common-rules": [SharedConsumer("proj-b", "1.3.8", "left_old", False)],
    }
    inventory = make_inventory(
        "inv-local", [dir_a, dir_b], shared_root=shared_root, shared_consumers=consumers
    )
    actor = make_actor(role="maintainer", project_id="meta-flow", project_kind="meta-flow")
    service = make_service(tmp_path, registry)
    service.register_inventory(inventory)
    plan = service.plan(
        "inv-local", registry.target_digest(), dirs=["a-worker"], actor=actor
    )
    decisions = {d.shared_id: d for d in plan.shared_decisions}
    assert decisions["core-skill"].mode == "local_copy"
    assert decisions["common-rules"].mode == "local_copy"
    dp = plan.directories["a-worker"]
    local_paths = {
        op.path for op in dp.operations if op.action == "shared_copy"
    }
    assert f".meta-flow/versions/{TARGET_VERSION}/templates/skills/core/SKILL.md" in local_paths
    assert f".meta-flow/versions/{TARGET_VERSION}/templates/templates/common-rules.md" in local_paths
    result = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    assert result.status == "applied_pending_reload", (
        result.rejected_directories,
        [(c.code, c.path) for c in dp.conflicts],
        [(b.code, b.message) for b in dp.blockers],
    )
    assert snapshot(shared_root) == before_shared
    assert snapshot(Path(dir_b.root)) == before_b
    local_copy = root_a / f".meta-flow/versions/{TARGET_VERSION}/templates/skills/core/SKILL.md"
    assert local_copy.is_file()
    assert local_copy.read_bytes() == (
        registry.shared_manifest(TARGET_VERSION)["core-skill"][0].content
    )
    bindings = json.loads(
        (root_a / ".meta-flow/template-bindings.json").read_text(encoding="utf-8")
    )
    assert bindings["userKey"] == 1
    assert bindings["bindings"]["custom"] == {"mode": "custom"}
    assert bindings["bindings"]["core-skill"]["mode"] == "local"
    assert bindings["bindings"]["core-skill"]["version"] == TARGET_VERSION


def test_apply_does_not_touch_user_added_docs_when_planning_creates_install(tmp_path: Path) -> None:
    registry = builtin_registry()
    actor = make_actor()
    # Fresh directory without business docs: new install must create managed files only.
    directory = make_directory(
        tmp_path,
        directory_id="blank-new",
        installed_version=None,
        install_baseline=False,
        with_business_docs=False,
    )
    root = Path(directory.root)
    write_file(root / "README.md", "# 用户自述\n")
    service = make_service(tmp_path, registry)
    plan, result = _plan_and_apply(
        tmp_path, service, make_inventory("inv-blank", [directory]), actor
    )
    assert result.status == "applied_pending_reload"
    assert (root / "README.md").read_text(encoding="utf-8") == "# 用户自述\n"
    assert (root / ".meta-flow/install.yaml").is_file()
    assert "README.md" not in {op.path for op in plan.directories["blank-new"].operations}


def test_apply_reload_mismatch_and_store_adapter_unused(tmp_path: Path) -> None:
    registry = builtin_registry()
    actor = make_actor()
    directory = make_directory(tmp_path, directory_id="worker-reload", installed_version="1.3.8")
    store = StoreStub()
    service = make_service(tmp_path, registry, store_adapter=store)
    plan, result = _plan_and_apply(
        tmp_path, service, make_inventory("inv-reload", [directory]), actor
    )
    assert result.status == "applied_pending_reload"
    mismatch = service.verify_reload(
        "run-0001",
        "wrong-version",
        host_session_evidence(
            service, "run-0001", "wrong-version", {"worker-reload": "1.4.0"}
        ),
        actor=make_actor(session_id="wrong-version"),
    )
    assert mismatch.status == "blocked"
    assert mismatch.mismatches[0]["expected"] == TARGET_VERSION
    assert mismatch.authority_granted is False
    ok = service.verify_reload(
        "run-0001",
        "new-session",
        host_session_evidence(
            service, "run-0001", "new-session", {"worker-reload": TARGET_VERSION}
        ),
        actor=make_actor(session_id="new-session"),
    )
    assert ok.status == "verified" and ok.authority_granted is True


class StoreStub:
    def revert_compatibility(self, *, run_id: str, ledger: dict) -> RevertCompatibility:
        del run_id, ledger
        return RevertCompatibility()

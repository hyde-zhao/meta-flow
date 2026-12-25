"""工作区初始化、子项目、link/sync 与 doctor 测试。"""

from __future__ import annotations

import json

import pytest
import yaml

from meta_flow.global_store import bootstrap
from meta_flow.install import install_root, load_install_manifest
from meta_flow.workspace import (
    WorkspaceError,
    archive_move,
    detect_role,
    doctor,
    doctor_global,
    workspace_add_project,
    workspace_attach,
    workspace_init,
    workspace_link,
    workspace_status,
    workspace_sync,
    workspace_upgrade,
)


@pytest.fixture()
def ws(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    install_root(root)
    workspace_init(root, "Demo App")
    return {"home": home, "root": root, "contract": root / "demo-app-contract"}


def test_upgrade_backfills_workspace_project_kind(ws):
    """N5：workspace.yaml 缺 project_kind 时 upgrade 回填，doctor 不再 warning。"""
    from meta_flow.install import upgrade_project
    from meta_flow.workspace import doctor_warnings

    root = ws["root"]
    local = root / ".meta-flow" / "workspace.yaml"
    data = yaml.safe_load(local.read_text(encoding="utf-8"))
    expected_kind = data.pop("project_kind")
    assert expected_kind
    local.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    assert any("缺少 project_kind" in item for item in doctor_warnings(root))

    plan = upgrade_project(root, dry_run=True)["plan"]
    assert plan["workspace"]["action"] == "update"
    assert plan["workspace"]["fields"]["project_kind"] == expected_kind
    assert "project_kind" not in yaml.safe_load(
        local.read_text(encoding="utf-8")
    )  # dry-run 不写文件

    upgrade_project(root)
    restored = yaml.safe_load(local.read_text(encoding="utf-8"))
    assert restored["project_kind"] == expected_kind
    assert not any("缺少 project_kind" in item for item in doctor_warnings(root))
    assert doctor(root) == []


def test_upgrade_backfills_workspace_kind_without_contract_dir(ws):
    """S3：install.yaml 缺 contract_dir 时仍用 project 兜底完成身份回填。"""
    from meta_flow.install import upgrade_project
    from meta_flow.workspace import doctor_warnings

    root = ws["root"]
    local = root / ".meta-flow" / "workspace.yaml"
    data = yaml.safe_load(local.read_text(encoding="utf-8"))
    expected_kind = data["project_kind"]
    data.pop("project_kind")
    local.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    manifest_path = root / ".meta-flow" / "install.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest.pop("contract_dir", None)
    manifest_path.write_text(
        yaml.safe_dump(manifest, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )

    upgrade_project(root)

    restored = yaml.safe_load(local.read_text(encoding="utf-8"))
    assert restored["project_kind"] == expected_kind
    assert not any("缺少 project_kind" in item for item in doctor_warnings(root))



def test_workspace_layout(ws):
    root = ws["root"]
    contract = ws["contract"]
    assert contract.is_dir()
    assert (contract / "workspace" / "CLAUDE.md").is_file()
    assert (contract / "workspace" / "README.md").is_file()
    assert (contract / "workspace" / "mf.workspace.yaml").is_file()
    assert (contract / "project" / "PROJECT-PLAN.md").is_file()
    assert (contract / "standards" / "CONTEXT.md").is_file()
    assert (contract / "state" / "current.json").is_file()
    assert (contract / ".git").is_dir()
    assert (root / ".meta-flow" / "workspace.yaml").is_file()
    claude = (root / "CLAUDE.md").read_text(encoding="utf-8")
    assert "@demo-app-contract/workspace/CLAUDE.md" in claude
    assert (root / "README.md").is_symlink()
    assert (root / "README.md").resolve() == (contract / "workspace" / "README.md").resolve()


def test_add_project(ws):
    root = ws["root"]
    result = workspace_add_project(root, "frontend", "frontend")
    sub = root / "frontend"
    assert result["delivery"] == "frontend"
    assert (sub / ".claude" / "agents" / "worker.md").is_file()
    assert (sub / "delivery.yaml").is_file()
    settings = json.loads((sub / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert settings["agent"] == "worker"
    assert (sub / ".git").is_dir()

    status = workspace_status(root)
    assert status["subprojects"][0]["id"] == "frontend"
    manifest = (ws["contract"] / "workspace" / "mf.workspace.yaml").read_text(encoding="utf-8")
    assert "frontend" in manifest


def test_add_project_writes_gitignore(ws):
    root = ws["root"]
    assert not (root / ".gitignore").exists()

    workspace_add_project(root, "frontend", "frontend")
    gitignore = root / "frontend" / ".gitignore"
    first = gitignore.read_text(encoding="utf-8")
    for pattern in ("CLAUDE.md", ".claude/", ".meta-flow/"):
        assert pattern in first

    workspace_add_project(root, "frontend", "frontend")
    assert gitignore.read_text(encoding="utf-8") == first

    assert workspace_sync(root, check=True)["ok"]
    assert doctor(root) == []


def test_reinstall_preserves_workspace_claude_import(ws):
    """1.0.3：升级安装不得把工作区根 CLAUDE.md 覆盖为内联模板。"""
    root = ws["root"]
    install_root(root, force=True)
    text = (root / "CLAUDE.md").read_text(encoding="utf-8")
    assert "workspace/CLAUDE.md" in text
    assert "默认 agent" not in text


def test_workspace_link_recreates(ws):
    root = ws["root"]
    (root / "CLAUDE.md").unlink()
    workspace_link(root)
    claude = (root / "CLAUDE.md").read_text(encoding="utf-8")
    assert "@demo-app-contract/workspace/CLAUDE.md" in claude


def test_workspace_sync_check(ws):
    result = workspace_sync(ws["root"], check=True)
    assert result["ok"], result["errors"]


def test_doctor_ok(ws):
    assert doctor(ws["root"]) == []


def test_doctor_missing_worker_agent(ws):
    root = ws["root"]
    workspace_add_project(root, "frontend", "frontend")
    (root / "frontend" / ".claude" / "agents" / "worker.md").unlink()
    errors = doctor(root)
    assert any("worker agent" in error for error in errors)


def test_doctor_global(ws):
    assert doctor_global() == []


def test_detect_role(ws):
    root = ws["root"]
    assert detect_role(root)[0] == "manager"
    assert detect_role(ws["contract"])[0] == "manager"
    workspace_add_project(root, "frontend", "frontend")
    assert detect_role(root / "frontend")[0] == "worker"


def test_workspace_init_explicit_baseline(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "legacy"
    root.mkdir()
    install_root(root)

    result = workspace_init(root, "Legacy App", roadmap="R0", phase="P4", version="0.1.1")
    contract = root / "legacy-app-contract"
    assert result["roadmap"] == "R0"
    assert result["phase"] == "P4"
    assert result["version"] == "0.1.1"

    roadmap_data = yaml.safe_load(
        (contract / "roadmap" / "ROADMAP.yaml").read_text(encoding="utf-8")
    )
    item = roadmap_data["roadmaps"][0]
    assert item["id"] == "R0"
    assert item["status"] == "active"
    assert item["version_range"] == "0.x"
    assert item["version_target"] == "0.1.1"
    assert item["title"] == "R0 基线"

    current = json.loads((contract / "state" / "current.json").read_text(encoding="utf-8"))
    assert current["roadmap"] == "R0"
    assert current["phase"] == "P4"
    assert current["version"] == "0.1.1"
    assert current["next_action"]["text"] == "完成 P4 计划与 INIT-CHECKLIST"

    assert (contract / "roadmap" / "R0" / "PLAN.md").is_file()
    assert (contract / "roadmap" / "R0" / "phases" / "P4" / "PLAN.md").is_file()
    assert not (contract / "roadmap" / "R1").exists()
    plan_text = (contract / "project" / "PROJECT-PLAN.md").read_text(encoding="utf-8")
    assert "roadmap: R0" in plan_text
    assert "roadmap: R1" not in plan_text
    assert doctor(root) == []


def test_workspace_init_rejects_invalid_baseline(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "legacy"
    root.mkdir()
    install_root(root)

    for kwargs in ({"roadmap": "X1"}, {"phase": "P9"}, {"version": "0.1"}):
        with pytest.raises(WorkspaceError):
            workspace_init(root, "Legacy App", **kwargs)
    assert not (root / "legacy-app-contract").exists()


def test_workspace_upgrade_rebuilds_baseline_state(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "legacy"
    root.mkdir()
    install_root(root)
    workspace_init(root, "Legacy App", roadmap="R0", phase="P4", version="0.1.1")
    contract = root / "legacy-app-contract"
    (contract / "state" / "current.json").unlink()

    workspace_upgrade(root)
    current = json.loads((contract / "state" / "current.json").read_text(encoding="utf-8"))
    assert current["roadmap"] == "R0"
    assert current["phase"] == "P1"
    assert current["version"] == "0.1.1"


def test_workspace_attach_imports_existing_contract(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    install_root(root)
    workspace_init(root, "Demo", roadmap="R0", phase="P4", version="1.0.0")
    contract = root / "demo-contract"
    before = {
        "plan": (contract / "project" / "PROJECT-PLAN.md").read_text(encoding="utf-8"),
        "roadmap": (contract / "roadmap" / "ROADMAP.yaml").read_text(encoding="utf-8"),
        "tasks": sorted(path.name for path in (contract / "roadmap").rglob("TASK.yaml")),
    }

    # 模拟存量项目：只有已 clone 的 contract，没有根工作区注册
    (root / ".meta-flow" / "workspace.yaml").unlink()
    (root / "mf.workspace.yaml").unlink()

    result = workspace_attach(
        root, "Demo", contract_dir="demo-contract", contract_remote="git@example/demo-contract.git"
    )
    assert result["contract_dir"] == str(contract)
    assert (result["roadmap"], result["phase"], result["version"]) == ("R0", "P4", "1.0.0")
    assert (root / ".meta-flow" / "workspace.yaml").is_file()
    assert (root / "mf.workspace.yaml").is_file()
    assert "@demo-contract/workspace/CLAUDE.md" in (root / "CLAUDE.md").read_text(
        encoding="utf-8"
    )
    install_data = load_install_manifest(root)
    assert install_data["contract_dir"] == "demo-contract"
    # 不覆盖既有 contract 内容，不导入源码/实现
    assert (contract / "project" / "PROJECT-PLAN.md").read_text(encoding="utf-8") == before["plan"]
    assert (contract / "roadmap" / "ROADMAP.yaml").read_text(encoding="utf-8") == before["roadmap"]
    assert sorted(path.name for path in (contract / "roadmap").rglob("TASK.yaml")) == before["tasks"]
    assert doctor(root) == []

    with pytest.raises(WorkspaceError, match="工作区已存在"):
        workspace_attach(root, "Demo", contract_dir="demo-contract")


def test_workspace_attach_conflicts_and_invalid_contract(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    install_root(root)

    with pytest.raises(WorkspaceError, match="不存在"):
        workspace_attach(root, "Demo", contract_dir="missing-contract")

    invalid = root / "not-contract"
    invalid.mkdir()
    with pytest.raises(WorkspaceError, match="不是已有 contract"):
        workspace_attach(root, "Demo", contract_dir="not-contract")

    workspace_init(root, "Demo")
    (root / ".meta-flow" / "workspace.yaml").unlink()
    with pytest.raises(WorkspaceError, match="冲突"):
        workspace_attach(root, "Other", contract_dir="demo-contract")


def test_workspace_link_refreshes_install_digest(ws):
    root = ws["root"]
    # workspace_init 后的 canonical 安装记录把 legacy manifest 存在
    # install-state.yaml（load_install_manifest 优先读取它）；刷新目标以
    # 实际权威记录为准，避免测试写入不被读取的 schema3 install.yaml。
    state_path = root / ".meta-flow" / "install-state.yaml"
    manifest_path = (
        state_path if state_path.is_file() else root / ".meta-flow" / "install.yaml"
    )
    data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    claude = next(item for item in data["files"] if item["path"] == "CLAUDE.md")
    claude["digest"] = "sha256:stale"
    manifest_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")

    workspace_link(root)

    refreshed = load_install_manifest(root)
    entry = next(item for item in refreshed["files"] if item["path"] == "CLAUDE.md")
    actual = "sha256:" + __import__("hashlib").sha256(
        (root / "CLAUDE.md").read_bytes()
    ).hexdigest()
    assert entry["digest"] == actual


def test_workspace_init_declares_version_major(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "legacy"
    root.mkdir()
    install_root(root)
    workspace_init(root, "Legacy App", roadmap="R0", phase="P4", version="1.0.0")
    data = yaml.safe_load(
        (root / "legacy-app-contract" / "roadmap" / "ROADMAP.yaml").read_text(encoding="utf-8")
    )
    item = data["roadmaps"][0]
    assert item["version_major"] == 1
    assert item["version_minor"] == 0



def test_contract_dir_binding_is_nonempty_and_consistent(ws):
    """A2：workspace 与 install 的 contract_dir 非空且一致；不一致时 doctor 报错。"""
    root, contract = ws["root"], ws["contract"]
    local = yaml.safe_load(
        (root / ".meta-flow" / "workspace.yaml").read_text(encoding="utf-8")
    )
    assert local["contract_dir"] == contract.name
    install = load_install_manifest(root)
    assert install["contract_dir"] == contract.name
    assert doctor(root) == []

    install_path = root / ".meta-flow" / "install.yaml"
    data = yaml.safe_load(install_path.read_text(encoding="utf-8"))
    data["contract_dir"] = "other-contract"
    install_path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    errors = doctor(root)
    assert any("contract_dir" in error and "不一致" in error for error in errors), errors


def test_upgrade_dry_run_keeps_workspace_and_import(ws):
    """A2：upgrade dry-run 不写文件，CLAUDE.md 导入行保持。"""
    from meta_flow.install import upgrade_project

    root = ws["root"]
    claude_before = (root / "CLAUDE.md").read_text(encoding="utf-8")
    install_before = (root / ".meta-flow" / "install.yaml").read_text(
        encoding="utf-8"
    )
    local_before = (root / ".meta-flow" / "workspace.yaml").read_text(
        encoding="utf-8"
    )
    result = upgrade_project(root, dry_run=True)
    assert result["dry_run"] is True
    assert "workspace/CLAUDE.md" in claude_before
    assert (root / "CLAUDE.md").read_text(encoding="utf-8") == claude_before
    assert (
        root / ".meta-flow" / "install.yaml"
    ).read_text(encoding="utf-8") == install_before
    assert (
        root / ".meta-flow" / "workspace.yaml"
    ).read_text(encoding="utf-8") == local_before


def test_workspace_upgrade_reports_misplaced_contract_mfp(ws):
    """A2/0147：生产 contract 误创建 MFP → upgrade/doctor 只提示 cleanup，不自动删除。"""
    from meta_flow.workspace import doctor_warnings

    contract = ws["contract"]
    misplaced = contract / "improvements" / "MFP-0001.yaml"
    misplaced.write_text("id: MFP-0001\ntitle: legacy\n", encoding="utf-8")

    report = workspace_upgrade(ws["root"], dry_run=True)["improvements_report"]
    assert report["misplaced_mfp"] == ["MFP-0001.yaml"]
    assert "mf improve cleanup" in report["cleanup_command"]
    assert misplaced.is_file(), "dry-run 不删除/迁移"

    warnings = doctor_warnings(ws["root"])
    assert any("production contract improvements" in item for item in warnings)

    upgraded = workspace_upgrade(ws["root"])
    assert upgraded["improvements_report"]["misplaced_mfp"] == ["MFP-0001.yaml"]
    assert misplaced.is_file(), "upgrade 不自动删除/迁移"


def test_workspace_upgrade_metaflow_contract_mfp_not_misplaced(ws):
    """A2/0147：meta-flow 自身 contract improvements 是提案层，不报误创建。"""
    root = ws["root"]
    local = root / ".meta-flow" / "workspace.yaml"
    data = yaml.safe_load(local.read_text(encoding="utf-8"))
    data["project_kind"] = "meta-flow"
    local.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    (ws["contract"] / "improvements" / "MFP-0001.yaml").write_text(
        "id: MFP-0001\ntitle: proposal\n", encoding="utf-8"
    )
    report = workspace_upgrade(root, dry_run=True)["improvements_report"]
    assert report["proposal_files"] == 1
    assert report["misplaced_mfp"] == []
    assert report["cleanup_command"] is None


def test_upgrade_reports_local_queue_and_source_shards(ws):
    """F4：升级报告/doctor 区分生产本地队列与 meta-flow 源码 inbox shard。"""
    from meta_flow.workspace import doctor_warnings

    root = ws["root"]
    queue = root / ".meta-flow" / "improvements"
    queue.mkdir(parents=True, exist_ok=True)
    (queue / "MFP-demo-0001.yaml").write_text("id: MFP-demo-0001\n", encoding="utf-8")
    shard = root / "improvements" / "inbox" / "quant-lab" / "MFP-quant-lab-0001.yaml"
    shard.parent.mkdir(parents=True, exist_ok=True)
    shard.write_text("id: MFP-quant-lab-0001\n", encoding="utf-8")

    report = workspace_upgrade(root, dry_run=True)["improvements_report"]
    assert report["local_queue_count"] == 1
    assert report["local_queue"][0]["project"] == "workspace-root"
    assert report["shard_file_count"] == 1
    assert report["flatten_command"]
    assert "生产 maintainer" in report["boundaries"]["production_side"]
    assert "meta maintainer" in report["boundaries"]["meta_side"]
    assert (queue / "MFP-demo-0001.yaml").is_file(), "升级只读，不删除本地队列"
    assert shard.is_file(), "升级只读，不迁移 shard"

    warnings = doctor_warnings(root)
    assert any("本地 MFP 队列" in item for item in warnings)
    assert any("shard 未归类" in item for item in warnings)


def test_doctor_misplaced_mfp_derives_project_kind(ws):
    """F4：workspace.yaml 缺 project_kind 时 doctor 与 upgrade 同源派生。"""
    from meta_flow.workspace import doctor_warnings

    root, contract = ws["root"], ws["contract"]
    local = root / ".meta-flow" / "workspace.yaml"
    data = yaml.safe_load(local.read_text(encoding="utf-8"))
    data.pop("project_kind", None)
    local.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    (contract / "improvements" / "MFP-0001.yaml").write_text(
        "id: MFP-0001\ntitle: legacy\n", encoding="utf-8"
    )
    warnings = doctor_warnings(root)
    assert any("production contract improvements" in item for item in warnings)


def _archive_sample(contract, roadmap="R1"):
    """1.3.6 只迁移的 1 个示例归档（测试 fixture，不真实移动 contract archive）。"""
    archive = contract / "archive" / roadmap
    archive.mkdir(parents=True, exist_ok=True)
    sample = archive / "sample.md"
    sample.write_text("# 归档示例\n\n原文内容保持。\n", encoding="utf-8")
    return sample


def _archive_ledger(contract):
    return (contract / "state" / "ledger.ndjson").read_text(encoding="utf-8")


def test_archive_move_dry_run_then_apply(ws):
    """A1/N1/N4：默认 dry-run；未授权/角色词授权 deny；授权后迁移且原文不变。"""
    contract = ws["contract"]
    sample = _archive_sample(contract)
    before = sample.read_text(encoding="utf-8")
    target = contract / "archive" / "R1" / "legacy" / "sample.md"

    report = archive_move(
        ws["root"], "R1", source="sample.md", target="legacy/sample.md",
        actor_role="manager",
    )
    assert report["apply"] is False
    assert report["digest"]["sha256"].startswith("sha256:")
    assert sample.is_file() and not target.exists()
    assert "archive.move.dry_run" in _archive_ledger(contract)

    # N1：无用户授权/角色词授权人 apply 一律 deny，文件不移动，写审计。
    for who in (None, "AI", "agent", "claude", "system", "worker", "manager"):
        with pytest.raises(WorkspaceError, match="真实用户确认"):
            archive_move(
                ws["root"], "R1", source="sample.md", target="legacy/sample.md",
                apply=True, authorized_by=who, reason="0036", actor_role="manager",
            )
        assert sample.is_file() and not target.exists()
    assert "archive.move.denied" in _archive_ledger(contract)

    # N4：缺 --reason 拒绝并写审计。
    with pytest.raises(WorkspaceError, match="--reason"):
        archive_move(
            ws["root"], "R1", source="sample.md", target="legacy/sample.md",
            apply=True, authorized_by="user", reason="   ", actor_role="manager",
        )
    assert sample.is_file() and not target.exists()

    report = archive_move(
        ws["root"], "R1", source="sample.md", target="legacy/sample.md",
        apply=True, authorized_by="user", reason="0036 示例迁移",
        actor_role="manager",
    )
    assert report["apply"] is True
    assert report["digest"]["sha256"] == report["digest_after"]["sha256"]
    assert target.read_text(encoding="utf-8") == before, "move 只迁移，不改原文"
    assert not sample.exists()
    ledger = _archive_ledger(contract)
    assert "archive.move.applied" in ledger
    assert "0036 示例迁移" in ledger
    assert "authorized_by" in ledger


def test_archive_move_role_boundary(ws):
    """N2：worker/designer 越界调用 move 一律 deny，且不产生移动。"""
    contract = ws["contract"]
    sample = _archive_sample(contract)
    for role in ("worker", "designer", "unbound", "", "user"):
        with pytest.raises(WorkspaceError, match="只允许 manager/maintainer"):
            archive_move(
                ws["root"], "R1", source="sample.md", target="moved.md",
                apply=True, authorized_by="user", reason="x", actor_role=role,
            )
        assert sample.is_file()
        assert not (contract / "archive" / "R1" / "moved.md").exists()


def test_archive_move_rejects_overwrite_escape_and_symlink(ws):
    """N5：目标已存在/路径逃逸/symlink 来源拒绝；既有内容与原文不变。"""
    contract = ws["contract"]
    sample = _archive_sample(contract)
    existing = contract / "archive" / "R1" / "existing.md"
    existing.write_text("既有归档内容\n", encoding="utf-8")

    with pytest.raises(WorkspaceError, match="拒绝覆盖"):
        archive_move(
            ws["root"], "R1", source="sample.md", target="existing.md",
            apply=True, authorized_by="user", reason="x", actor_role="manager",
        )
    assert existing.read_text(encoding="utf-8") == "既有归档内容\n"
    assert sample.is_file()

    for bad_source, bad_target in (
        ("../sample.md", "x.md"),
        ("sample.md", "../x.md"),
        ("/etc/passwd", "x.md"),
        ("sample.md", "/tmp/escape.md"),
        ("sample.md", "a/../b.md"),
    ):
        with pytest.raises(WorkspaceError):
            archive_move(
                ws["root"], "R1", source=bad_source, target=bad_target,
                actor_role="manager",
            )
        assert sample.is_file()

    link = contract / "archive" / "R1" / "link.md"
    link.symlink_to(sample)
    with pytest.raises(WorkspaceError, match="symlink"):
        archive_move(
            ws["root"], "R1", source="link.md", target="moved.md",
            actor_role="manager",
        )
    link.unlink()

    folder = contract / "archive" / "R1" / "folder"
    folder.mkdir()
    (folder / "inner.md").write_text("inner\n", encoding="utf-8")
    (folder / "nested-link").symlink_to(sample)
    with pytest.raises(WorkspaceError, match="symlink"):
        archive_move(
            ws["root"], "R1", source="folder", target="folder-moved",
            actor_role="manager",
        )
    assert folder.is_dir() and sample.is_file()


def test_archive_move_directory_apply_keeps_digest(ws):
    """A2：目录整体迁移（1 个示例）内容 digest 前后一致，目标不存在覆盖。"""
    contract = ws["contract"]
    archive = contract / "archive" / "R1"
    folder = archive / "bundle"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "INDEX.md").write_text("index\n", encoding="utf-8")
    nested = folder / "evidence"
    nested.mkdir()
    (nested / "run.log").write_text("log\n", encoding="utf-8")

    report = archive_move(
        ws["root"], "R1", source="bundle", target="legacy/bundle",
        apply=True, authorized_by="user", reason="目录示例迁移",
        actor_role="manager",
    )
    moved = archive / "legacy" / "bundle"
    assert not folder.exists()
    assert (moved / "INDEX.md").read_text(encoding="utf-8") == "index\n"
    assert (moved / "evidence" / "run.log").read_text(encoding="utf-8") == "log\n"
    assert report["digest"]["sha256"] == report["digest_after"]["sha256"]
    assert report["digest"]["files"] == 2


def test_workspace_ref_paths_and_legacy_doctor_warning(ws):
    """A1/A2/A4：新卡存 workspace 引用；外来 legacy 绝对路径 doctor warning 不 FAIL。"""
    from meta_flow.task import (
        create_task,
        list_tasks,
        load_task,
        start_task,
        validate_task,
    )
    from meta_flow.workspace import doctor_warnings

    root, contract = ws["root"], ws["contract"]
    workspace_add_project(root, "frontend", "frontend")
    sub = root / "frontend"
    create_task(
        root,
        "跨 PC 路径",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=[{"id": "A1", "method": "artifact", "expect": "完成"}],
    )
    card = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T001" / "TASK.yaml"
    stored = yaml.safe_load(card.read_text(encoding="utf-8"))
    assert stored["project_dir"] == "workspace:frontend"
    assert stored["allowed_paths_base"] == "workspace:frontend"
    _, task = load_task(root, "R1-P1-T001")
    assert task["project_dir"] == str(sub)

    # 模拟另一台 PC 留下的 legacy 绝对路径（本机不存在）。
    data = yaml.safe_load(card.read_text(encoding="utf-8"))
    data["project_dir"] = "/other-pc/demo/frontend"
    data["allowed_paths_base"] = "/other-pc/demo/frontend"
    card.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")

    # N1：doctor 只 warning + remap 指引，不 FAIL。
    assert doctor(root) == []
    warnings = doctor_warnings(root)
    assert any("rebase-paths" in item and "R1-P1-T001" in item for item in warnings)

    # A2/N2：legacy 按 delivery 本机注册回退，ready 任务可 validate/start。
    result = validate_task(root, "R1-P1-T001")
    assert result["ok"] is True, result
    assert any("rebase-paths" in item for item in result["warnings"])
    assert [item["id"] for item in list_tasks(root)] == ["R1-P1-T001"]
    started = start_task(sub, "R1-P1-T001")
    assert started["status"] == "in_progress"
    _, after = load_task(root, "R1-P1-T001")
    assert after["project_dir"] == str(sub), "视图按本机注册解析"
    stored = yaml.safe_load(card.read_text(encoding="utf-8"))
    assert stored["project_dir"] == "/other-pc/demo/frontend", "start 不静默改写任务卡"
    ledger = (contract / "state" / "ledger.ndjson").read_text(encoding="utf-8")
    assert "task.paths.legacy_fallback" in ledger


def test_workspace_ref_traversal_fail_closed(ws):
    """N5：workspace 引用的 .. 逃逸/symlink 逃出根一律解析失败，start fail-closed。"""
    from meta_flow.task import TaskError, create_task, start_task, validate_task

    root, contract = ws["root"], ws["contract"]
    workspace_add_project(root, "frontend", "frontend")
    create_task(
        root,
        "逃逸",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=[{"id": "A1", "method": "artifact", "expect": "完成"}],
    )
    card = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T001" / "TASK.yaml"
    data = yaml.safe_load(card.read_text(encoding="utf-8"))
    data["project_dir"] = "workspace:../outside"
    data["allowed_paths_base"] = "workspace:../outside"
    card.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")

    result = validate_task(root, "R1-P1-T001")
    assert result["ok"] is False
    assert any("project_dir" in item for item in result["errors"])
    with pytest.raises(TaskError, match="无法在本机解析"):
        start_task(root / "frontend", "R1-P1-T001")

    # symlink 指向根外同样 fail-closed（workspace:link 解析后不在根内）。
    outside = root.parent / "outside-target"
    outside.mkdir()
    link = root / "linked"
    link.symlink_to(outside, target_is_directory=True)
    data = yaml.safe_load(card.read_text(encoding="utf-8"))
    data["project_dir"] = "workspace:linked"
    data["allowed_paths_base"] = "workspace:linked"
    card.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    result = validate_task(root, "R1-P1-T001")
    assert result["ok"] is False
    assert any("project_dir" in item for item in result["errors"])


def test_contract_standards_and_customization_converge(ws):
    from meta_flow.install import upgrade_project
    from meta_flow.templates import standards_files

    root = ws["root"]
    contract = ws["contract"] / "standards"
    standards = standards_files()
    assert {path.name: path.read_text() for path in contract.glob("*.md")} == standards
    custom = contract / "BUGS.md"
    custom.write_text("# custom\n", encoding="utf-8")
    upgrade_project(root)
    assert custom.with_suffix(".md.new").read_text() == standards["BUGS.md"]
    for _ in range(2):
        plan = upgrade_project(root, dry_run=True)["plan"]
        assert plan["mutations"] == 0
        assert custom.read_text() == "# custom\n"


@pytest.mark.parametrize("worker", [False, True])
def test_stale_install_binding_denied_before_upgrade(ws, worker):
    from meta_flow.install import upgrade_project
    from meta_flow.workspace import resolve_contract

    root, contract = ws["root"], ws["contract"]
    project = root
    if worker:
        workspace_add_project(root, "frontend", "frontend")
        project = root / "frontend"
    path = project / ".meta-flow/install.yaml"
    data = load_install_manifest(project)
    data["contract_dir"] = str(contract)
    path.write_text(yaml.safe_dump(data))
    assert resolve_contract(project) == contract
    old = root / "old-contract"
    data["contract_dir"] = str(old)
    path.write_text(yaml.safe_dump(data))
    before = (project / "CLAUDE.md").read_bytes()
    for action in (resolve_contract, upgrade_project):
        with pytest.raises(WorkspaceError, match="contract_dir.*不一致") as exc:
            action(project)
        assert exc.value.code == 3
    assert (project / "CLAUDE.md").read_bytes() == before
    assert not old.exists()


def test_stale_user_anchor_rejected_and_new_codex_session_works(ws, monkeypatch):
    from meta_flow import roles

    root = ws["root"]
    workspace_add_project(root, "frontend", "frontend")
    sub = root / "frontend"
    monkeypatch.setenv("CODEX_THREAD_ID", "fresh")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    legacy = roles.user_anchor_path(root)
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(yaml.safe_dump({
        "role": "manager", "source": "user-tty", "root": str(root),
        "workspace_root": str(root), "contract_dir": str(root / "old-contract"),
        "updated_at": "2020-01-01",
    }))
    with pytest.warns(UserWarning, match="user-tty.*contract_dir"):
        assert roles.describe(sub)["effective"] == "worker"
    roles.session_start(sub, session_id="fresh")
    anchor = roles.read_anchor(sub)
    assert anchor["session_id"] == "fresh"
    assert anchor["contract_dir"] == str(ws["contract"])
    path = roles.anchor_path(sub)
    data = yaml.safe_load(path.read_text())
    data["contract_dir"] = str(root / "old-contract")
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(roles.RoleError, match="contract_dir"):
        roles.read_anchor(sub)


def test_replaced_contract_id_denied_before_writes(ws):
    import shutil

    from meta_flow import roles
    from meta_flow.install import upgrade_project
    from meta_flow.workspace import resolve_contract

    root, contract = ws["root"], ws["contract"]
    workspace_add_project(root, "front", "front")
    front = root / "front"
    roles.session_start(front, session_id="before")
    other = root.parent / "other"
    other.mkdir()
    install_root(other)
    workspace_init(other, "Other")
    contract.rename(root / "saved-contract")
    shutil.copytree(other / "other-contract", contract, symlinks=True)
    bugs = contract / "standards/BUGS.md"
    bugs.rename(bugs.with_suffix(".old"))

    def snapshot():
        return {
            file: file.read_bytes()
            for base in (root, ws["home"])
            for file in base.rglob("*")
            if file.is_file()
        }

    before = snapshot()
    for directory in (root, front, contract):
        with pytest.raises(WorkspaceError, match=r"contract project\.id=other"):
            resolve_contract(directory)
    for action in (workspace_upgrade, upgrade_project):
        with pytest.raises(WorkspaceError, match=r"contract project\.id=other") as exc:
            action(root)
        assert exc.value.code == 3
    with pytest.raises(roles.RoleError, match=r"contract project\.id=other"):
        roles.session_start(root, session_id="wrong")
    with pytest.raises(roles.RoleError, match=r"contract project\.id=other"):
        roles.read_anchor(root, session_id="before")
    assert not bugs.exists()
    assert snapshot() == before


@pytest.mark.parametrize("local_id", ["demo-app", None, "pending"])
def test_explicit_install_identity_must_match_contract_even_for_legacy_workspace(ws, local_id):
    from meta_flow.install import upgrade_project
    from meta_flow.workspace import resolve_contract

    root = ws["root"]
    local = root / ".meta-flow/workspace.yaml"
    data = yaml.safe_load(local.read_text())
    data["project_id"] = local_id
    local.write_text(yaml.safe_dump(data))
    path = root / ".meta-flow/install.yaml"
    install = load_install_manifest(root)
    install["project_id"] = "other"
    path.write_text(yaml.safe_dump(install))
    for action in (resolve_contract, upgrade_project):
        with pytest.raises(WorkspaceError, match="install.yaml project_id=other"):
            action(root)


@pytest.mark.parametrize("field", ["contract_dir", "workspace_root", "project_id"])
def test_worker_anchor_checks_role_install_and_recovers(ws, field):
    from meta_flow import roles
    from meta_flow.install import upgrade_project
    from meta_flow.workspace import resolve_contract

    root, contract = ws["root"], ws["contract"]
    workspace_add_project(root, "front", "front", delivery="ui")
    front = root / "front"
    path = front / ".meta-flow/install.yaml"
    install = load_install_manifest(front)
    assert install["delivery"] == "ui"
    assert install["project_id"] == "demo-app"
    roles.session_start(front, session_id="before")
    roles.session_start(root, session_id="manager")
    install[field] = "stale"
    path.write_text(yaml.safe_dump(install))
    for action in (resolve_contract, upgrade_project):
        with pytest.raises(WorkspaceError, match=field):
            action(front)
    with pytest.raises(roles.RoleError, match=field):
        roles.session_start(front, session_id="wrong")
    assert not roles.anchor_path(front, "wrong").exists()
    with pytest.raises(roles.RoleError, match=field):
        roles.read_anchor(root, session_id="before")
    assert roles.read_anchor(front, session_id="manager")["role"] == "manager"

    # 人工锚点若有冲突只拒绝该候选，仍可读取合法会话。
    legacy = roles.user_anchor_path(root)
    legacy.write_text(yaml.safe_dump({
        "role": "worker", "source": "user-tty", "root": str(front),
        "workspace_root": str(root), "updated_at": "9999-01-01",
    }))
    with pytest.warns(UserWarning, match=f"user-tty.*{field}"):
        assert roles.read_anchor(root, session_id="manager")["role"] == "manager"

    legacy.write_text(legacy.read_text().replace("9999-01-01", "2020-01-01"))
    install.update(project_id="pending", contract_dir=contract.name)
    install.pop("workspace_root")
    path.write_text(yaml.safe_dump(install))
    assert resolve_contract(front) == contract
    fresh = roles.session_start(front, session_id="fresh")
    assert fresh["project_id"] == "demo-app"
    assert fresh["contract_dir"] == str(contract)
    actual = roles.read_anchor(root, session_id="fresh")
    assert actual["root"] == front
    assert actual["session_id"] == "fresh"
    upgrade_project(front)
    assert load_install_manifest(front)["project_id"] == "demo-app"


def test_unbound_directory_has_no_anchor(tmp_path, monkeypatch):
    from meta_flow import roles

    monkeypatch.setenv("META_FLOW_HOME", str(tmp_path / "global"))
    assert roles.session_start(tmp_path, session_id="unbound") is None
    assert roles.read_anchor(tmp_path, session_id="unbound") is None
    assert not (tmp_path / roles.ANCHOR_DIR).exists()

"""安装、更新、卸载测试。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from meta_flow import __version__
from meta_flow.global_store import bootstrap
from meta_flow.install import (
    GITIGNORE_BLOCK_START,
    InstallError,
    install_root,
    install_worker,
    uninstall_claude,
    upgrade_project,
)


def _git_init(path):
    subprocess.run(
        ["git", "init", "-b", "main", str(path)],
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.fixture()
def mf_env(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    project = tmp_path / "project"
    project.mkdir()
    return {"home": home, "project": project, "tmp": tmp_path}


def test_bootstrap_creates_store(mf_env):
    home = mf_env["home"]
    assert (home / "manifest.yaml").is_file()
    assert (home / "agents" / "manager.md").is_file()
    assert (home / "agents" / "maintainer.md").is_file()
    assert (home / "agents" / "worker.md").is_file()
    assert (home / "agents" / "reviewer.md").is_file()
    assert (home / "templates" / "standards" / "CONTEXT.md").is_file()
    # T107 A1/A3 + T114/MFP-0151：包内 standards 目录模板文件应被 bootstrap 分发；
    # 同名内嵌常量不得遮蔽源文件（BUGS.md/CONTEXT.md 分发新内容与版本头）。
    assert (home / "templates" / "standards" / "SECURITY.md").is_file()
    source = Path(__file__).resolve().parents[1]
    for name in ("BUGS.md", "CONTEXT.md", "IMPROVEMENTS.md"):
        original = source / "templates" / "standards" / name
        installed = home / "templates" / "standards" / name
        assert installed.read_bytes() == original.read_bytes()
        assert f"template_version: {__version__}" in installed.read_text(encoding="utf-8")
    manifest = yaml.safe_load((home / "manifest.yaml").read_text(encoding="utf-8"))
    assert manifest["repo_url"]
    assert manifest["template_version"]


def test_bootstrap_source_standard_files_override_embedded_constants(
    tmp_path, monkeypatch
):
    """T114/MFP-0151：同名内嵌常量不得静默遮蔽包内 templates/standards 文件。"""
    from meta_flow import templates

    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    # 模拟旧版内嵌常量：修复前 bootstrap 会分发这些旧内容并遮蔽源模板文件。
    monkeypatch.setitem(templates.STANDARDS, "BUGS.md", "# 内嵌旧版 BUGS\n")
    monkeypatch.setitem(templates.STANDARDS, "CONTEXT.md", "# 内嵌旧版 CONTEXT\n")

    bootstrap()

    source = Path(__file__).resolve().parents[1] / "templates" / "standards"
    expected = {
        "BUGS.md": (f"template_version: {__version__}", "triage", "内嵌旧版 BUGS"),
        "CONTEXT.md": (
            f"template_version: {__version__}",
            "会话角色锚点",
            "内嵌旧版 CONTEXT",
        ),
    }
    for name, (version_marker, content_marker, embedded_marker) in expected.items():
        content = (home / "templates" / "standards" / name).read_text(encoding="utf-8")
        assert content == (source / name).read_text(encoding="utf-8")
        assert version_marker in content
        assert content_marker in content
        assert embedded_marker not in content


def test_install_manager(mf_env):
    project = mf_env["project"]
    result = install_root(project)
    assert result["agents"] == ["manager", "reviewer"]
    assert (project / ".claude" / "agents" / "manager.md").is_file()
    assert (project / ".claude" / "agents" / "reviewer.md").is_file()
    assert (project / "CLAUDE.md").is_file()
    assert "meta-flow:manager:start" in (project / "CLAUDE.md").read_text(encoding="utf-8")
    settings = json.loads((project / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert settings["agent"] == "manager"
    assert (project / ".meta-flow" / "install.yaml").is_file()
    assert not (project / "contracts").exists()
    assert not (project / "deliveries").exists()


def test_install_maintainer_includes_manager(mf_env):
    project = mf_env["project"]
    result = install_root(project, agent="maintainer")
    assert result["agents"] == ["manager", "maintainer", "reviewer"]
    assert (project / ".claude" / "agents" / "manager.md").is_file()
    assert (project / ".claude" / "agents" / "maintainer.md").is_file()
    assert (project / ".claude" / "agents" / "reviewer.md").is_file()


def test_install_refuses_existing_agent(mf_env):
    project = mf_env["project"]
    path = project / ".claude" / "agents" / "manager.md"
    path.parent.mkdir(parents=True)
    path.write_text("custom", encoding="utf-8")
    with pytest.raises(InstallError):
        install_root(project)


def test_install_worker(mf_env):
    project = mf_env["project"]
    sub = project / "frontend"
    result = install_worker(sub, "frontend", workspace_root=project)
    assert result["delivery"] == "frontend"
    assert (sub / ".claude" / "agents" / "worker.md").is_file()
    assert (sub / ".claude" / "agents" / "reviewer.md").is_file()
    assert (sub / "delivery.yaml").is_file()
    assert (sub / "CLAUDE.md").is_file()
    settings = json.loads((sub / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert settings["agent"] == "worker"
    assert (sub / ".git").is_dir()


def test_uninstall_restores_settings(mf_env):
    project = mf_env["project"]
    settings_path = project / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(
        json.dumps({"agent": "other", "theme": "dark"}),
        encoding="utf-8",
    )
    install_root(project, force=True)
    assert json.loads(settings_path.read_text(encoding="utf-8"))["agent"] == "manager"

    result = uninstall_claude(project)
    restored = json.loads(settings_path.read_text(encoding="utf-8"))
    assert restored == {"agent": "other", "theme": "dark"}
    assert not (project / ".claude" / "agents" / "manager.md").exists()
    assert not (project / ".meta-flow" / "install.yaml").exists()
    assert result["removed"]


def test_install_manager_writes_gitignore_for_git_repo(mf_env):
    project = mf_env["project"]
    _git_init(project)

    result = install_root(project)

    text = (project / ".gitignore").read_text(encoding="utf-8")
    for pattern in ("CLAUDE.md", ".claude/", ".meta-flow/", "__pycache__/", "*.py[cod]"):
        assert pattern in text
    assert text.count(GITIGNORE_BLOCK_START) == 1
    assert result["gitignore"]["updated"] is True

    status = subprocess.run(
        ["git", "-C", str(project), "status", "--porcelain"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    for mirror in ("CLAUDE.md", ".claude/", ".meta-flow/"):
        assert mirror not in status
    assert "README.md" in status


def test_install_manager_skips_gitignore_without_git(mf_env):
    project = mf_env["project"]

    result = install_root(project)

    assert not (project / ".gitignore").exists()
    assert result["gitignore"]["skipped"] == "not-a-git-repo"


def test_install_manager_preserves_existing_gitignore_and_is_idempotent(mf_env):
    project = mf_env["project"]
    _git_init(project)
    gitignore = project / ".gitignore"
    gitignore.write_text("node_modules/\n", encoding="utf-8")

    install_root(project)
    first = gitignore.read_text(encoding="utf-8")
    assert first.startswith("node_modules/\n")
    assert GITIGNORE_BLOCK_START in first

    install_root(project)
    assert gitignore.read_text(encoding="utf-8") == first


def test_uninstall_keeps_custom_gitignore_rules(mf_env):
    project = mf_env["project"]
    _git_init(project)
    gitignore = project / ".gitignore"
    gitignore.write_text("node_modules/\n", encoding="utf-8")
    install_root(project)

    result = uninstall_claude(project)

    assert gitignore.read_text(encoding="utf-8") == "node_modules/\n"
    assert result["gitignore"]["removed"] is True


def test_uninstall_removes_install_created_gitignore(mf_env):
    project = mf_env["project"]
    _git_init(project)
    install_root(project)
    assert (project / ".gitignore").is_file()

    uninstall_claude(project)

    assert not (project / ".gitignore").exists()


def test_install_worker_writes_gitignore(mf_env):
    project = mf_env["project"]
    sub = project / "frontend"

    result = install_worker(sub, "frontend", workspace_root=project)

    text = (sub / ".gitignore").read_text(encoding="utf-8")
    assert "CLAUDE.md" in text
    assert ".meta-flow/" in text
    assert result["gitignore"]["updated"] is True

    install_worker(sub, "frontend", workspace_root=project)
    assert (sub / ".gitignore").read_text(encoding="utf-8") == text


def test_dev_status_missing_or_invalid_source_is_explicit(mf_env):
    from meta_flow.global_store import GlobalStoreError, dev_status

    with pytest.raises(GlobalStoreError, match="源码目录不存在"):
        dev_status()
    source = mf_env["home"] / "source"
    source.mkdir(parents=True)
    with pytest.raises(GlobalStoreError, match="不是 git 仓库"):
        dev_status()
    (source / ".git").mkdir()
    data = dev_status()
    assert data["source_exists"] is True

    with pytest.raises(GlobalStoreError, match="--source"):
        dev_status(source=mf_env["tmp"] / "missing-source")


def test_install_worker_delivery_uses_contract_baseline(mf_env):
    from meta_flow.workspace import workspace_init

    project = mf_env["project"]
    install_root(project)
    workspace_init(project, "Legacy", roadmap="R0", phase="P4", version="1.0.0")
    contract = project / "legacy-contract"
    sub = project / "frontend"
    result = install_worker(
        sub, "frontend", workspace_root=project, contract_dir=contract
    )
    assert result["delivery"] == "frontend"
    delivery = yaml.safe_load((sub / "delivery.yaml").read_text(encoding="utf-8"))
    assert delivery["roadmap"] == "R0"
    assert delivery["version"] == "1.0.0"


def test_agent_templates_use_existing_doctor_flags():
    from meta_flow import templates

    for text in (templates.AGENT_MAINTAINER, templates.MAINTAINER_CLAUDE):
        assert "mf doctor --project" not in text
        assert "mf doctor --path" in text


def _git_commit_all(path):
    subprocess.run(
        ["git", "-C", str(path), "add", "-A"],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(path),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "baseline",
        ],
        check=True,
        capture_output=True,
        text=True,
    )


def _git_status(path):
    return subprocess.run(
        ["git", "-C", str(path), "status", "--porcelain"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def test_upgrade_force_preserves_contract_and_refreshes_mirror(mf_env, monkeypatch):
    """BUG-0015：upgrade --force 只更新安装镜像，不覆盖 contract 自定义内容。"""
    from meta_flow.workspace import workspace_init

    isolated_home = mf_env["tmp"] / "home"
    isolated_home.mkdir()
    monkeypatch.setenv("HOME", str(isolated_home))
    home = mf_env["home"]
    project = mf_env["project"]
    install_root(project)
    workspace_init(project, "Demo")
    contract = project / "demo-contract"

    custom_standard = "# 项目自定义标准\n\n不要覆盖。\n"
    custom_policy = "# 项目自定义策略\nschema: 1\ntiers:\n  hot:\n    - state/current.json\n"
    custom_improvements = "# 项目自定义改进包说明\n"
    custom_phase_plan = "# R1-P2 项目自定义阶段计划\n"
    (contract / "standards" / "CONTEXT.md").write_text(custom_standard, encoding="utf-8")
    (contract / "policies" / "CONTEXT-POLICY.yaml").write_text(custom_policy, encoding="utf-8")
    (contract / "improvements" / "README.md").write_text(custom_improvements, encoding="utf-8")
    custom_plan_path = contract / "roadmap" / "R1" / "phases" / "P2" / "PLAN.md"
    custom_plan_path.write_text(custom_phase_plan, encoding="utf-8")

    # 基线：先完成一次常规同步，再提交 contract，便于校验升级后无意外改动
    upgrade_project(project)
    _git_commit_all(contract)

    mirror = project / ".claude" / "agents" / "manager.md"
    backup = mirror.with_suffix(mirror.suffix + ".bak")
    next_backup = mirror.with_suffix(mirror.suffix + ".bak.1")
    sidecar = mirror.with_suffix(mirror.suffix + ".new")

    # T037：新装与常规同步不产生多余的 .bak/.new；原失败用例误以为 .bak 已存在。
    assert not backup.exists()
    assert not next_backup.exists()
    assert not sidecar.exists()

    # 模拟旧版/定制 manager 镜像（全局 agent 模板不再是 R5 规则源）。
    global_agent = home / "agents" / "manager.md"
    global_agent.parent.mkdir(parents=True, exist_ok=True)
    global_agent.write_text("# 全局 agent 模板更新\n", encoding="utf-8")
    mirror.write_text("# 旧版 manager 镜像\n", encoding="utf-8")
    old_mirror = mirror.read_text(encoding="utf-8")

    # 明确预设冲突副本：既有 .bak 不得被覆盖。
    existing_backup = "# 既有备份，不得覆盖\n"
    backup.write_text(existing_backup, encoding="utf-8")

    # 升级拒绝（未授权 --force）：不改原镜像、既有备份与契约。
    with pytest.raises(InstallError):
        upgrade_project(project)
    assert mirror.read_text(encoding="utf-8") == old_mirror
    assert backup.read_text(encoding="utf-8") == existing_backup
    assert not next_backup.exists()
    assert not sidecar.exists()
    assert global_agent.read_text(encoding="utf-8") == "# 全局 agent 模板更新\n"
    assert (contract / "standards" / "CONTEXT.md").read_text(encoding="utf-8") == custom_standard
    assert (contract / "policies" / "CONTEXT-POLICY.yaml").read_text(encoding="utf-8") == custom_policy
    assert (contract / "improvements" / "README.md").read_text(encoding="utf-8") == custom_improvements
    assert custom_plan_path.read_text(encoding="utf-8") == custom_phase_plan
    assert _git_status(contract) == ""

    # 授权执行（--force）：既有 .bak 保留，新备份写到下一空闲后缀 .bak.1。
    result = upgrade_project(project, force=True)

    # 安装镜像更新为 HostAdapter 同源规则，并保留旧文件备份。
    from meta_flow.host_adapter import ROLE_RULES

    mirrored = mirror.read_text(encoding="utf-8")
    assert ROLE_RULES["manager"]["G"] in mirrored
    assert ROLE_RULES["manager"]["M4"] in mirrored
    assert backup.read_text(encoding="utf-8") == existing_backup
    assert next_backup.read_text(encoding="utf-8") == old_mirror
    assert not mirror.with_suffix(mirror.suffix + ".bak.2").exists()

    # contract 自定义内容保持不变，且 git status 无非预期改动
    assert (contract / "standards" / "CONTEXT.md").read_text(encoding="utf-8") == custom_standard
    assert (contract / "policies" / "CONTEXT-POLICY.yaml").read_text(encoding="utf-8") == custom_policy
    assert (contract / "improvements" / "README.md").read_text(encoding="utf-8") == custom_improvements
    assert custom_plan_path.read_text(encoding="utf-8") == custom_phase_plan
    assert _git_status(contract) == ""

    # 升级结果显式声明 contract 同步未使用 force
    assert result["contract"] is not None
    assert result["contract"]["force"] is False

    # 无预存备份时：首次强制升级把原镜像写入 .bak（不丢旧内容），不生成 .bak.1。
    project_without_backup = mf_env["tmp"] / "project-without-preexisting-backup"
    project_without_backup.mkdir()
    install_root(project_without_backup)
    workspace_init(project_without_backup, "NoBackup")
    mirror_without_backup = project_without_backup / ".claude" / "agents" / "manager.md"
    first_backup = mirror_without_backup.with_suffix(mirror_without_backup.suffix + ".bak")
    assert not first_backup.exists()
    first_custom = "# 首次定制 manager 镜像\n"
    mirror_without_backup.write_text(first_custom, encoding="utf-8")

    upgrade_project(project_without_backup, force=True)

    assert first_backup.read_text(encoding="utf-8") == first_custom
    assert not mirror_without_backup.with_suffix(
        mirror_without_backup.suffix + ".bak.1"
    ).exists()
    assert ROLE_RULES["manager"]["G"] in mirror_without_backup.read_text(encoding="utf-8")


def test_install_uses_current_agent_template_over_legacy_location(mf_env):
    """MFP-0125 A1：历史 templates/agents 与 agents 冲突时安装镜像取 agents/。"""
    from meta_flow import templates

    home = mf_env["home"]
    project = mf_env["project"]
    legacy = home / "templates" / "agents" / "manager.md"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text("旧版历史 manager\n", encoding="utf-8")
    current = "# 当前 agents manager\n"
    (home / "agents" / "manager.md").write_text(current, encoding="utf-8")

    install_root(project)

    assert (
        project / ".claude" / "agents" / "manager.md"
    ).read_text(encoding="utf-8") == current
    # 历史位置被迁移：旧内容保留在 .bak，原文件清理，不再遮蔽当前模板
    assert not legacy.exists()
    assert (
        home / "templates" / "agents" / "manager.md.bak"
    ).read_text(encoding="utf-8") == "旧版历史 manager\n"
    # 未定制的其他 agent 仍按当前受管模板安装
    assert (
        project / ".claude" / "agents" / "reviewer.md"
    ).read_text(encoding="utf-8") == templates.AGENT_REVIEWER


def test_upgrade_prefers_current_agent_template_over_legacy_location(mf_env):
    """MFP-0125 A2：旧库同时有历史与新 agents 文件时，升级渲染取新内容。"""
    home = mf_env["home"]
    project = mf_env["project"]
    install_root(project)

    legacy = home / "templates" / "agents" / "manager.md"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text("旧版历史 manager\n", encoding="utf-8")
    current = "# 当前 agents manager\n"
    (home / "agents" / "manager.md").write_text(current, encoding="utf-8")

    result = upgrade_project(project, force=True)

    mirror = project / ".claude" / "agents" / "manager.md"
    assert mirror.read_text(encoding="utf-8") == current
    backup = home / "templates" / "agents" / "manager.md.bak"
    assert not legacy.exists()
    assert backup.read_text(encoding="utf-8") == "旧版历史 manager\n"
    migrations = result["plan"]["global"]["legacy_agent_templates"]
    assert migrations == [
        {
            "agent": "manager",
            "path": str(legacy),
            "backup": str(backup),
            "action": "migrated",
        }
    ]
    assert str(backup) in result["plan"]["managed_templates"]["agents"]["backups"]


def test_upgrade_backfills_missing_contract_files_without_overwrite(mf_env):
    """upgrade 同步只补缺失骨架文件，不覆盖已有自定义内容（BUG-0015）。"""
    from meta_flow import templates
    from meta_flow.workspace import workspace_init

    project = mf_env["project"]
    install_root(project)
    workspace_init(project, "Demo")
    contract = project / "demo-contract"
    custom = "# 保留我\n"
    (contract / "standards" / "CONTEXT.md").write_text(custom, encoding="utf-8")
    (contract / "standards" / "VERSION.md").unlink()
    (contract / "roadmap" / "R1" / "phases" / "P3" / "PLAN.md").unlink()
    (contract / "improvements" / "README.md").unlink()

    result = upgrade_project(project, force=True)

    assert (contract / "standards" / "VERSION.md").read_text(
        encoding="utf-8"
    ) == templates.STANDARDS["VERSION.md"]
    assert (contract / "roadmap" / "R1" / "phases" / "P3" / "PLAN.md").is_file()
    assert (contract / "improvements" / "README.md").is_file()
    assert (contract / "standards" / "CONTEXT.md").read_text(encoding="utf-8") == custom
    assert result["contract"]["force"] is False


def test_upgrade_refreshes_auxiliary_agents(mf_env):
    """N4：install.yaml 声明的 reviewer 等辅助 agent 随 upgrade 升级（MFP-0111）。"""
    from meta_flow import templates
    from meta_flow.install import load_install_manifest

    project = mf_env["project"]
    sub = project / "frontend"
    install_worker(sub, "frontend", workspace_root=project)
    manifest_path = sub / ".meta-flow" / "install.yaml"
    data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    data["agents"] = ["worker"]  # 模拟 1.2.3 安装记录：只记录 worker
    manifest_path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    reviewer = sub / ".claude" / "agents" / "reviewer.md"
    reviewer.write_text("旧版 reviewer\n", encoding="utf-8")

    result = upgrade_project(sub, force=True)

    assert reviewer.read_text(encoding="utf-8") == templates.AGENT_REVIEWER
    assert (sub / ".claude" / "agents" / "reviewer.md.bak").read_text(
        encoding="utf-8"
    ) == "旧版 reviewer\n"
    refreshed = load_install_manifest(sub)
    assert "reviewer" in refreshed["agents"]
    assert ".claude/agents/reviewer.md" in result["updated"]


def test_upgrade_dry_run_is_idempotent(mf_env):
    """N6：升级完成后连续 dry-run 幂等（mutation=0）。"""
    project = mf_env["project"]
    sub = project / "frontend"
    install_worker(sub, "frontend", workspace_root=project)
    upgrade_project(sub, force=True)

    first = upgrade_project(sub, dry_run=True)
    second = upgrade_project(sub, dry_run=True)

    assert first["plan"]["mutations"] == 0
    assert first["plan"] == second["plan"]


def test_upgrade_dry_run_reports_managed_file_states(mf_env):
    """T107/0145 A2：dry-run 输出 identical/template_newer/customized + 差异摘要
    + .new 路径，且不写入任何文件。"""
    home = mf_env["home"]
    project = mf_env["project"]
    sub = project / "frontend"
    install_worker(sub, "frontend", workspace_root=project)
    upgrade_project(sub, force=True)  # 稳定基线：镜像与安装记录一致

    # template_newer：全局模板更新，项目镜像仍是未定制的旧模板。
    (home / "agents" / "worker.md").write_text("# 新版 worker\n", encoding="utf-8")
    # customized：项目镜像被本地修改。
    reviewer = sub / ".claude" / "agents" / "reviewer.md"
    reviewer.write_text("本地定制 reviewer\n", encoding="utf-8")

    result = upgrade_project(sub, dry_run=True)
    plan = result["plan"]
    states = plan["managed_files"]

    assert ".claude/agents/worker.md" in states["template_newer"]
    assert ".claude/agents/reviewer.md" in states["customized"]
    assert ".claude/agents/reviewer.md.new" in states["sidecars"]
    diff = states["diffs"][".claude/agents/reviewer.md"]
    assert diff["added"] >= 1 and diff["removed"] >= 1
    worker_info = next(
        item for item in plan["agents"] if item["path"].endswith("worker.md")
    )
    assert worker_info["template_status"] == "template_newer"
    assert worker_info["diff_summary"]["added"] >= 1

    # dry-run 只读：定制内容与全局模板均未被写入。
    assert reviewer.read_text(encoding="utf-8") == "本地定制 reviewer\n"
    assert not (sub / ".claude" / "agents" / "reviewer.md.new").exists()


def test_upgrade_force_writes_sidecar_for_customized_file(mf_env):
    """T107/0145 A2：--force 刷新定制受管文件时保留 .bak 与新模板 .new 副本。"""
    from meta_flow import templates

    project = mf_env["project"]
    sub = project / "frontend"
    install_worker(sub, "frontend", workspace_root=project)
    upgrade_project(sub, force=True)
    reviewer = sub / ".claude" / "agents" / "reviewer.md"
    custom = "本地定制 reviewer\n"
    reviewer.write_text(custom, encoding="utf-8")

    result = upgrade_project(sub, force=True)

    assert reviewer.read_text(encoding="utf-8") == templates.AGENT_REVIEWER
    assert reviewer.with_suffix(".md.bak").read_text(encoding="utf-8") == custom
    sidecar = reviewer.with_suffix(".md.new")
    assert sidecar.read_text(encoding="utf-8") == templates.AGENT_REVIEWER
    assert (
        ".claude/agents/reviewer.md.new"
        in result["plan"]["managed_files"]["sidecars"]
    )


def test_upgrade_without_force_refuses_customized_file(mf_env):
    """T107/0145 A2 负向：定制受管文件在非 --force 时 fail-closed，不静默覆盖。"""
    from meta_flow.install import InstallError

    project = mf_env["project"]
    sub = project / "frontend"
    install_worker(sub, "frontend", workspace_root=project)
    upgrade_project(sub, force=True)
    reviewer = sub / ".claude" / "agents" / "reviewer.md"
    reviewer.write_text("本地定制 reviewer\n", encoding="utf-8")

    with pytest.raises(InstallError):
        upgrade_project(sub)

    assert reviewer.read_text(encoding="utf-8") == "本地定制 reviewer\n"


def test_global_template_version_report_flags_stale_headers(mf_env):
    """T107/0145 A3：全局模板版本头清单化，缺头/版本落后输出 warning。"""
    from meta_flow.install import global_template_version_report

    home = mf_env["home"]
    standards = home / "templates" / "standards"
    (standards / "T107-OK.md").write_text(
        f"<!-- template_version: {__version__} -->\n", encoding="utf-8"
    )
    (standards / "T107-STALE.md").write_text(
        "<!-- template_version: 0.0.1 -->\n", encoding="utf-8"
    )
    (standards / "T107-LEGACY.md").write_text("# 无版本头\n", encoding="utf-8")

    report = global_template_version_report()

    assert report["tool_version"] == __version__
    by_path = {item["path"]: item["template_version"] for item in report["templates"]}
    assert by_path["templates/standards/T107-OK.md"] == __version__
    assert by_path["templates/standards/T107-STALE.md"] == "0.0.1"
    assert by_path["templates/standards/T107-LEGACY.md"] is None
    assert "templates/standards/T107-STALE.md" in report["stale"]
    assert "templates/standards/T107-LEGACY.md" in report["stale"]
    assert any("缺 template_version 头" in item for item in report["warnings"])
    assert any("0.0.1" in item for item in report["warnings"])


def test_upgrade_cli_reports_global_template_backups(mf_env, monkeypatch, capsys):
    """S1：用户可见路径报告全局模板 backup，dry-run 计划含 global.backups。"""
    from meta_flow import templates
    from meta_flow.cli import main

    home = mf_env["home"]
    project = mf_env["project"]
    install_root(project)

    # 模拟 1.3.1 全局库：旧版 manager agent 由旧工具写入且未修改。
    original = templates.AGENT_MANAGER
    monkeypatch.setattr(templates, "AGENT_MANAGER", "旧版 manager agent\n")
    bootstrap()
    monkeypatch.setattr(templates, "AGENT_MANAGER", original)

    assert main(["upgrade", "--project-dir", str(project), "--dry-run"]) == 0
    out = capsys.readouterr().out
    plan = json.loads(out.split("\n", 1)[1])
    # dry-run 只报告将刷新的受管模板；.bak 在真实执行时才写入。
    assert "manager.md" in plan["global"]["updated"]

    assert main(["upgrade", "--project-dir", str(project)]) == 0
    out = capsys.readouterr().out
    assert f"backup: {home / 'agents' / 'manager.md.bak'}" in out
    assert (home / "agents" / "manager.md").read_text(
        encoding="utf-8"
    ) == templates.AGENT_MANAGER
    assert (
        home / "agents" / "manager.md.bak"
    ).read_text(encoding="utf-8") == "旧版 manager agent\n"


# --- MFP-0122：worker 共享 checkout（worktree.bgIsolation=none） ---------------


def _settings_path(project):
    return project / ".claude" / "settings.json"


def _read_settings(project):
    return json.loads(_settings_path(project).read_text(encoding="utf-8"))


def test_install_worker_writes_shared_checkout_bg_isolation(mf_env):
    project = mf_env["project"]
    sub = project / "frontend"

    result = install_worker(sub, "frontend", workspace_root=project)

    settings = _read_settings(sub)
    assert settings["agent"] == "worker"
    assert settings["worktree"] == {"bgIsolation": "none"}
    assert "PreToolUse" in settings["hooks"]
    manifest = yaml.safe_load(
        (sub / ".meta-flow" / "install.yaml").read_text(encoding="utf-8")
    )
    assert manifest["settings"]["worktree_bg_isolation"] == {
        "value": "none",
        "before": None,
        "action": "written",
    }
    assert result["settings"]["worktree_bg_isolation"]["action"] == "written"


def test_install_worker_preserves_other_worktree_subkeys(mf_env):
    project = mf_env["project"]
    sub = project / "frontend"
    path = _settings_path(sub)
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {"agent": "worker", "worktree": {"disabled": True, "note": "keep"}}
        ),
        encoding="utf-8",
    )

    install_worker(sub, "frontend", workspace_root=project)

    settings = _read_settings(sub)
    assert settings["worktree"] == {
        "disabled": True,
        "note": "keep",
        "bgIsolation": "none",
    }


def test_install_worker_keeps_existing_bg_isolation(mf_env):
    project = mf_env["project"]
    sub = project / "frontend"
    path = _settings_path(sub)
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {"agent": "worker", "worktree": {"bgIsolation": "host-default", "x": 1}}
        ),
        encoding="utf-8",
    )

    result = install_worker(sub, "frontend", workspace_root=project)

    settings = _read_settings(sub)
    assert settings["worktree"] == {"bgIsolation": "host-default", "x": 1}
    assert result["settings"]["worktree_bg_isolation"] == {
        "value": "host-default",
        "before": "host-default",
        "action": "kept",
    }


@pytest.mark.parametrize(
    "content",
    [
        "{not valid json",
        "[]",
        '{"agent": "worker", "worktree": "none"}',
        '{"agent": "worker", "worktree": ["bgIsolation"]}',
        '{"agent": "worker", "worktree": null}',
    ],
)
def test_install_worker_fail_closed_on_invalid_settings(mf_env, content):
    project = mf_env["project"]
    sub = project / "frontend"
    path = _settings_path(sub)
    path.parent.mkdir(parents=True)
    path.write_text(content, encoding="utf-8")

    with pytest.raises(InstallError):
        install_worker(sub, "frontend", workspace_root=project)

    assert path.read_text(encoding="utf-8") == content


def test_workspace_add_project_writes_bg_isolation(mf_env):
    from meta_flow.workspace import workspace_add_project, workspace_init

    project = mf_env["project"]
    install_root(project)
    workspace_init(project, "Demo")

    workspace_add_project(project, "frontend", "frontend")

    assert _read_settings(project / "frontend")["worktree"] == {
        "bgIsolation": "none"
    }


def test_upgrade_dry_run_does_not_write_bg_isolation(mf_env):
    project = mf_env["project"]
    sub = project / "frontend"
    install_worker(sub, "frontend", workspace_root=project)
    path = _settings_path(sub)
    data = json.loads(path.read_text(encoding="utf-8"))
    data.pop("worktree")
    path.write_text(json.dumps(data), encoding="utf-8")
    before = path.read_text(encoding="utf-8")

    plan = upgrade_project(sub, dry_run=True)

    assert path.read_text(encoding="utf-8") == before
    assert plan["plan"]["settings"]["worktree_bg_isolation"]["action"] == "written"
    assert plan["plan"]["mutations"] >= 1

    upgrade_project(sub)
    assert _read_settings(sub)["worktree"] == {"bgIsolation": "none"}
    manifest = yaml.safe_load(
        (sub / ".meta-flow" / "install.yaml").read_text(encoding="utf-8")
    )
    assert manifest["settings"]["worktree_bg_isolation"]["action"] == "written"
    assert upgrade_project(sub, dry_run=True)["plan"]["mutations"] == 0


def test_uninstall_removes_bg_isolation_when_only_key(mf_env):
    project = mf_env["project"]
    sub = project / "frontend"
    install_worker(sub, "frontend", workspace_root=project)

    result = uninstall_claude(sub)

    assert result["settings"]["worktree_bg_isolation"] == {"action": "removed"}
    assert not _settings_path(sub).exists()


def test_uninstall_keeps_extended_worktree_and_reports(mf_env):
    project = mf_env["project"]
    sub = project / "frontend"
    install_worker(sub, "frontend", workspace_root=project)
    path = _settings_path(sub)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["worktree"]["theme"] = "dark"
    path.write_text(json.dumps(data), encoding="utf-8")

    result = uninstall_claude(sub)

    assert result["settings"]["worktree_bg_isolation"] == {
        "action": "skipped",
        "reason": "other-worktree-keys",
    }
    assert _read_settings(sub)["worktree"] == {
        "bgIsolation": "none",
        "theme": "dark",
    }


def test_uninstall_keeps_changed_bg_isolation_and_reports(mf_env):
    project = mf_env["project"]
    sub = project / "frontend"
    install_worker(sub, "frontend", workspace_root=project)
    path = _settings_path(sub)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["worktree"]["bgIsolation"] = "worktree"
    path.write_text(json.dumps(data), encoding="utf-8")

    result = uninstall_claude(sub)

    assert result["settings"]["worktree_bg_isolation"] == {
        "action": "skipped",
        "reason": "value-changed",
    }
    assert _read_settings(sub)["worktree"]["bgIsolation"] == "worktree"


def test_uninstall_skips_invalid_settings_and_reports(mf_env):
    project = mf_env["project"]
    sub = project / "frontend"
    install_worker(sub, "frontend", workspace_root=project)
    path = _settings_path(sub)
    path.write_text("{broken", encoding="utf-8")

    result = uninstall_claude(sub)

    assert result["settings"]["worktree_bg_isolation"] == {
        "action": "skipped",
        "reason": "invalid-json",
    }
    assert path.read_text(encoding="utf-8") == "{broken"


def test_uninstall_removes_bg_isolation_when_preexisting_settings_emptied(mf_env):
    """预存在 settings（created=False）时，卸载结果也必须落盘（M1 回归）。

    场景：settings 安装前已存在（内容 `{}`），安装后用户删除 agent 键；
    uninstall 移除 worktree 子键与 mf hook 后 data 为空，必须把 `{}` 写回，
    使返回的 removed 与文件实际一致，不得残留 bgIsolation 或 mf hook。
    """
    project = mf_env["project"]
    sub = project / "frontend"
    path = _settings_path(sub)
    path.parent.mkdir(parents=True)
    path.write_text("{}\n", encoding="utf-8")

    install_worker(sub, "frontend", workspace_root=project)
    manifest = yaml.safe_load(
        (sub / ".meta-flow" / "install.yaml").read_text(encoding="utf-8")
    )
    assert manifest["settings"]["created"] is False
    assert _read_settings(sub)["worktree"] == {"bgIsolation": "none"}

    # 模拟用户在安装后手工移除 agent 键
    data = _read_settings(sub)
    data.pop("agent")
    path.write_text(json.dumps(data), encoding="utf-8")

    result = uninstall_claude(sub)

    assert result["settings"]["worktree_bg_isolation"] == {"action": "removed"}
    assert path.is_file()
    persisted = _read_settings(sub)
    assert persisted == {}
    assert "hooks" not in persisted
    assert "worktree" not in persisted


def test_install_worker_io_failure_preserves_settings(mf_env, monkeypatch):
    from meta_flow import install as install_module

    project = mf_env["project"]
    sub = project / "frontend"
    path = _settings_path(sub)
    path.parent.mkdir(parents=True)
    original = '{\n  "agent": "worker",\n  "theme": "dark"\n}\n'
    path.write_text(original, encoding="utf-8")

    def _boom(src, dst):
        raise OSError("disk full")

    # 隔离全局模板同步，仅让 settings 原子替换失败
    monkeypatch.setattr(install_module.global_store, "bootstrap", lambda *a, **k: None)
    monkeypatch.setattr(install_module.os, "replace", _boom)

    with pytest.raises(InstallError):
        install_worker(sub, "frontend", workspace_root=project)

    assert path.read_text(encoding="utf-8") == original
    assert not list(path.parent.glob(".settings.json.*.tmp"))


def test_upgrade_doc_documents_legacy_agent_template_priority_and_migration():
    """MFP-0125 A3：升级文档说明历史位置优先级/迁移处置与报告字段。"""
    from pathlib import Path

    doc = (
        Path(__file__).resolve().parents[1] / "docs" / "UPGRADE-1.3.2.md"
    ).read_text(encoding="utf-8")
    assert "MFP-0125" in doc
    assert "agents/*.md" in doc and "templates/agents/*.md" in doc
    assert "优先" in doc
    assert "legacy_agent_templates" in doc and ".bak" in doc
    # 1.3.2 模板刷新语义（template-state 迁移检测）不得被本变更回退
    assert "template-state.yaml" in doc and "幂等" in doc


def test_dispatch_card_and_docs_cover_shared_checkout_constraints():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    card = (root / "templates" / "DISPATCH-CARD.md").read_text(encoding="utf-8")
    doc = (root / "docs" / "BACKGROUND-WORKER-1.3.2.md").read_text(
        encoding="utf-8"
    )
    assert "worktree_isolation: none" in card
    for text in (card, doc):
        assert "bgIsolation" in text
        assert "--resume" in text
        assert "--fork-session" in text
        assert "MFP-0011" in text
        assert "allowed_paths" in text
        assert "submitted" in text



def test_doctor_separates_unversioned_original_from_legacy(mf_env):
    from meta_flow.install import global_template_version_report

    report = global_template_version_report()
    assert not report["stale"]
    assert any("随包模板缺 template_version 头" in item for item in report["warnings"])
    path = mf_env["home"] / "templates/standards/BUGS.md"
    path.write_text("# old standard\n", encoding="utf-8")
    assert global_template_version_report()["stale"] == ["templates/standards/BUGS.md"]

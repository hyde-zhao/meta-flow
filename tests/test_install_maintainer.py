"""maintainer 独立安装目录（MFP-0072 A4）测试。"""

from __future__ import annotations

import json

import pytest

from meta_flow.global_store import bootstrap
from meta_flow.install import InstallError, install_root, load_install_manifest
from meta_flow.roles import read_anchor, session_start
from meta_flow.workspace import detect_role


@pytest.fixture()
def mf_env(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    workspace = tmp_path / "workspace"
    (workspace / ".meta-flow").mkdir(parents=True)
    contract = workspace / "demo-contract"
    contract.mkdir()
    (workspace / ".meta-flow" / "workspace.yaml").write_text(
        "schema: 1\ncontract_dir: demo-contract\n", encoding="utf-8"
    )
    install_dir = workspace / ".meta-flow" / "maintainer"
    return {
        "home": home,
        "workspace": workspace,
        "contract": contract,
        "install_dir": install_dir,
        "tmp": tmp_path,
    }


def test_install_maintainer_into_meta_flow_dir(mf_env):
    ws = mf_env["workspace"]
    install_dir = mf_env["install_dir"]
    contract = mf_env["contract"]
    result = install_root(
        install_dir,
        agent="maintainer",
        workspace_root=ws,
        contract_dir=contract,
    )

    assert result["role"] == "maintainer"
    assert result["agents"] == ["manager", "maintainer", "reviewer"]
    assert (install_dir / ".claude" / "agents" / "maintainer.md").is_file()
    assert (install_dir / ".claude" / "agents" / "manager.md").is_file()
    assert (install_dir / "CLAUDE.md").is_file()
    assert "meta-flow:maintainer:start" in (install_dir / "CLAUDE.md").read_text(
        encoding="utf-8"
    )

    settings = json.loads(
        (install_dir / ".claude" / "settings.json").read_text(encoding="utf-8")
    )
    assert settings["agent"] == "maintainer"

    manifest = load_install_manifest(install_dir)
    assert manifest["role"] == "maintainer"
    assert manifest["workspace_root"] == str(ws.resolve())
    assert manifest["contract_dir"] == str(contract.resolve())
    assert manifest["claude"]["managed_role"] == "maintainer"
    # maintainer 安装位于 .meta-flow 下，不应写 .gitignore / README
    assert not (install_dir / ".gitignore").exists()
    assert not (install_dir / "README.md").exists()


def test_detect_role_in_maintainer_install_dir(mf_env):
    ws = mf_env["workspace"]
    install_dir = mf_env["install_dir"]
    install_root(
        install_dir,
        agent="maintainer",
        workspace_root=ws,
        contract_dir=mf_env["contract"],
    )
    role, root = detect_role(install_dir)
    assert role == "maintainer"
    assert root == ws.resolve()
    # 工作区根仍推导为 manager，不回归
    assert detect_role(ws) == ("manager", ws.resolve())


def test_session_start_writes_maintainer_anchor(mf_env):
    ws = mf_env["workspace"]
    install_dir = mf_env["install_dir"]
    install_root(
        install_dir,
        agent="maintainer",
        workspace_root=ws,
        contract_dir=mf_env["contract"],
    )
    session_start(install_dir, session_id="mfp-0072-test-session")
    anchor = read_anchor(install_dir, "mfp-0072-test-session")
    assert anchor is not None
    assert anchor["role"] == "maintainer"
    assert anchor["source"] == "session-start"
    assert anchor["workspace_root"] == str(ws.resolve())
    assert anchor["contract_dir"] == str(mf_env["contract"].resolve())


def test_maintainer_install_rejects_init_contract(mf_env):
    with pytest.raises(InstallError):
        install_root(
            mf_env["install_dir"],
            agent="maintainer",
            init_contract=True,
            workspace_root=mf_env["workspace"],
        )


def test_manager_install_unaffected(mf_env):
    project = mf_env["tmp"] / "manager-root"
    project.mkdir()
    result = install_root(project)
    assert result["role"] == "manager"
    manifest = load_install_manifest(project)
    assert manifest["role"] == "manager"
    assert manifest["claude"]["managed_role"] == "manager"
    settings = json.loads(
        (project / ".claude" / "settings.json").read_text(encoding="utf-8")
    )
    assert settings["agent"] == "manager"



def test_upgrade_maintainer_uses_maintainer_claude(mf_env, monkeypatch, capsys):
    """N3：maintainer 独立安装目录 upgrade 使用 MAINTAINER_CLAUDE（MFP-0111）。"""
    import hashlib

    from meta_flow import templates
    from meta_flow.cli import main
    from meta_flow.install import _managed_block, upgrade_project

    install_dir = mf_env["install_dir"]
    install_root(
        install_dir,
        agent="maintainer",
        workspace_root=mf_env["workspace"],
        contract_dir=mf_env["contract"],
    )
    # 模拟旧版错误渲染：受管块被写成 worker 模板内容
    (install_dir / "CLAUDE.md").write_text(
        _managed_block("maintainer", templates.WORKER_CLAUDE), encoding="utf-8"
    )

    plan = upgrade_project(install_dir, dry_run=True)["plan"]
    expected = "sha256:" + hashlib.sha256(
        templates.MAINTAINER_CLAUDE.encode("utf-8")
    ).hexdigest()
    worker_digest = "sha256:" + hashlib.sha256(
        templates.WORKER_CLAUDE.encode("utf-8")
    ).hexdigest()
    assert plan["claude"]["managed_role"] == "maintainer"
    assert plan["claude"]["digest"] == expected
    assert plan["claude"]["digest"] != worker_digest
    monkeypatch.chdir(install_dir)
    assert (
        main(["upgrade", "--project-dir", str(install_dir), "--dry-run"]) == 0
    )
    output = capsys.readouterr().out
    assert '"managed_role": "maintainer"' in output
    assert (install_dir / "CLAUDE.md").read_text(
        encoding="utf-8"
    ) == _managed_block("maintainer", templates.WORKER_CLAUDE)

    upgrade_project(install_dir, force=True)

    text = (install_dir / "CLAUDE.md").read_text(encoding="utf-8")
    assert text == _managed_block("maintainer", templates.MAINTAINER_CLAUDE)
    assert templates.WORKER_CLAUDE.rstrip() not in text
    settings = json.loads(
        (install_dir / ".claude" / "settings.json").read_text(encoding="utf-8")
    )
    assert settings["agent"] == "maintainer"


def test_maintainer_bootstrap_does_not_override_manager(mf_env, monkeypatch):
    """A3：未接入项目 bootstrap maintainer 不覆盖已有 manager 根安装。"""
    from meta_flow.cli import main
    from meta_flow.workspace import doctor_warnings

    ws_root = mf_env["tmp"] / "boot-root"
    ws_root.mkdir()
    install_root(ws_root)
    monkeypatch.chdir(ws_root)
    manager_manifest_before = (
        ws_root / ".meta-flow" / "install.yaml"
    ).read_text(encoding="utf-8")
    manager_claude_before = (ws_root / "CLAUDE.md").read_text(encoding="utf-8")
    settings_before = (ws_root / ".claude" / "settings.json").read_text(
        encoding="utf-8"
    )
    assert (
        main(
            [
                "inst" "all",
                "claude",
                "--agent",
                "maintainer",
                "--project-dir",
                str(ws_root),
            ]
        )
        == 0
    )
    assert (
        ws_root / ".meta-flow" / "install.yaml"
    ).read_text(encoding="utf-8") == manager_manifest_before
    assert (ws_root / "CLAUDE.md").read_text(encoding="utf-8") == manager_claude_before
    assert (
        ws_root / ".claude" / "settings.json"
    ).read_text(encoding="utf-8") == settings_before
    manifest = load_install_manifest(ws_root / ".meta-flow" / "maintainer")
    assert manifest["role"] == "maintainer"
    assert manifest["project_id"] == "pending"
    warnings = doctor_warnings(ws_root)
    assert any("pending" in item for item in warnings), warnings

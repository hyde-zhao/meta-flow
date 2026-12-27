"""SP-01 ROLE-A2/A5（N6/N13）：~/.meta-flow 全局边界与生产 MFP 路径。"""

from __future__ import annotations

import pytest

from meta_flow import guard
from meta_flow.global_store import bootstrap
from meta_flow.install import install_designer, install_root
from meta_flow.workspace import workspace_add_project, workspace_init


def _payload(tool, cwd, path=None, command=None):
    data = {"tool_name": tool, "cwd": str(cwd), "tool_input": {}}
    if path is not None:
        data["tool_input"]["file_path"] = str(path)
    if command is not None:
        data["tool_input"]["command"] = command
    return data


@pytest.fixture()
def env(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    install_root(root)
    workspace_init(root, "Demo")
    contract = root / "demo-contract"
    sub = root / "frontend"
    workspace_add_project(root, "frontend", "frontend")
    install_designer(contract, workspace_root=root)
    return {"home": home, "root": root, "contract": contract, "sub": sub}


def test_non_maintainer_global_write_denied(env, monkeypatch):
    """N6：非 maintainer 写 ~/.meta-flow 管理文件拒绝；自己项目 MFP 允许。"""
    home, root, contract, sub = (
        env["home"],
        env["root"],
        env["contract"],
        env["sub"],
    )
    monkeypatch.setenv("MF_ROLE", "manager")
    for path in (
        home / "templates" / "standards" / "x.md",
        home / "agents" / "manager.md",
        home / "manifest.yaml",
        home / "source" / "x.py",
        home / "VERSION",
    ):
        decision = guard.pretool_decision(_payload("Write", root, path))
        assert decision is not None, path
        assert (
            "仅 meta-flow maintainer" in decision["hookSpecificOutput"]["permissionDecisionReason"]
        ), path
    # 自己项目 MFP 草稿/inbox 允许
    for path in (
        home / "improvements" / "inbox" / "demo" / "MFP-0001.yaml",
        home / "improvements" / "drafts" / "demo" / "MFP-0002.yaml",
    ):
        assert guard.pretool_decision(_payload("Write", root, path)) is None, path

    monkeypatch.setenv("MF_ROLE", "worker")
    assert (
        guard.pretool_decision(_payload("Write", sub, home / "templates" / "x.md"))
        is not None
    )
    monkeypatch.setenv("MF_ROLE", "designer")
    assert (
        guard.pretool_decision(
            _payload("Write", contract, home / "schemas" / "review-verdict.json")
        )
        is not None
    )
    # Bash 写入同样拒绝
    monkeypatch.setenv("MF_ROLE", "manager")
    decision = guard.pretool_decision(
        _payload("Bash", root, command=f"echo x > {home / 'manifest.yaml'}")
    )
    assert decision is not None


def test_direct_module_action_and_opaque_script(env, monkeypatch):
    """只识别显式模块操作，脚本正文交由宿主隔离。"""
    monkeypatch.chdir(env["sub"])
    monkeypatch.setenv("MF_ROLE", "worker")
    commands = [
        "python3 -c \"import subprocess; subprocess.run(['curl','x'])\"",
        "python3 -c \"import os; os.system('npm install left-pad')\"",
    ]
    for command in commands:
        decision = guard.pretool_decision(
            _payload("Bash", env["sub"], command=command)
        )
        assert decision is None, command
        assert guard.pretool_decision(
            _payload("Bash", env["sub"], command=command + "; python3 -m pip install demo-package")
        )
    assert guard.pretool_decision(
        _payload("Bash", env["sub"], command="python3 -m pip install demo-package")
    )


def test_production_mfp_paths(env):
    """ROLE-A11：生产项目角色不写生产 contract 的 MFP 正文；全局 inbox/drafts 放行。"""
    root, contract = env["root"], env["contract"]
    mfp_path = contract / "improvements" / "MFP-0001.yaml"
    decision = guard.pretool_decision(_payload("Write", root, mfp_path))
    assert decision is not None
    assert (
        "生产项目 MFP" in decision["hookSpecificOutput"]["permissionDecisionReason"]
    )
    # 全局 drafts/inbox（自己项目）允许
    for path in (
        env["home"] / "improvements" / "drafts" / "demo" / "MFP-0001.yaml",
        env["home"] / "improvements" / "inbox" / "demo" / "MFP-0002.yaml",
    ):
        assert guard.pretool_decision(_payload("Write", root, path)) is None, path
    # 生产 contract 无 MFP 正文泄露
    assert not list(contract.rglob("MFP-*.yaml"))

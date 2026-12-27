"""SP-01 ROLE-A3/A12（N5）：生产 maintainer 隔离与 ~/.meta-flow 全局边界。"""

from __future__ import annotations

import pytest
from host_session import legacy_anchor

from meta_flow import guard
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.workspace import workspace_init


def _payload(tool, cwd, path):
    return {"tool_name": tool, "cwd": str(cwd), "tool_input": {"file_path": str(path)}}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    # meta-flow 工具项目（project_id=meta-flow）
    meta_root = tmp_path / "meta-flow"
    meta_root.mkdir()
    install_root(meta_root)
    workspace_init(meta_root, "meta-flow")
    meta_contract = meta_root / "meta-flow-contract"
    (meta_root / "src").mkdir()
    (meta_root / "src" / "main.py").write_text("print('mf')\n", encoding="utf-8")
    # 生产项目（project_id=demo → production）
    prod_root = tmp_path / "demo"
    prod_root.mkdir()
    install_root(prod_root)
    workspace_init(prod_root, "Demo")
    prod_contract = prod_root / "demo-contract"
    maintainer_dir = prod_root / ".meta-flow" / "maintainer"
    install_root(
        maintainer_dir,
        agent="maintainer",
        workspace_root=prod_root,
        contract_dir=prod_contract,
    )
    return {
        "home": home,
        "meta_root": meta_root,
        "meta_contract": meta_contract,
        "prod_root": prod_root,
        "prod_contract": prod_contract,
        "maintainer": maintainer_dir,
        "tmp": tmp_path,
    }


def _maintainer_anchor(env, session_id="s-maint", root=None, path=None):
    root = root or env["prod_root"]
    return legacy_anchor(
        "maintainer",
        start=path or env["prod_root"],
        source="session-start",
        cwd=path or env["prod_root"],
        session_id=session_id,
        root=root,
    )


def test_maintainer_meta_flow_denied(env, monkeypatch):
    """N5：生产 maintainer 写 meta-flow-contract/源码 → deny；写自己项目/自己 MFP 允许。"""
    _maintainer_anchor(env, "s-prod-maint")
    prod_root = env["prod_root"]
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-prod-maint")

    meta_file = env["meta_contract"] / "requirements" / "REQ-0001.md"
    decision = guard.pretool_decision(_payload("Write", prod_root, meta_file))
    assert decision is not None
    assert "生产 maintainer" in decision["hookSpecificOutput"]["permissionDecisionReason"]

    meta_src = env["meta_root"] / "src" / "main.py"
    assert guard.pretool_decision(_payload("Read", prod_root, meta_src)) is not None
    assert guard.pretool_decision(_payload("Write", prod_root, meta_src)) is not None

    # 自己项目 contract 允许
    own_file = env["prod_contract"] / "requirements" / "REQ-0001.md"
    assert guard.pretool_decision(_payload("Write", prod_root, own_file)) is None

    # 全局管理文件拒绝；自己项目 MFP inbox 允许
    assert (
        guard.pretool_decision(
            _payload("Write", prod_root, env["home"] / "templates" / "standards" / "x.md")
        )
        is not None
    )
    assert (
        guard.pretool_decision(
            _payload("Write", prod_root, env["home"] / "agents" / "manager.md")
        )
        is not None
    )
    own_mfp = env["home"] / "improvements" / "inbox" / "demo" / "MFP-0001.yaml"
    assert guard.pretool_decision(_payload("Write", prod_root, own_mfp)) is None
    # 读全局模板/agent 允许
    assert (
        guard.pretool_decision(
            _payload("Read", prod_root, env["home"] / "templates" / "standards" / "x.md")
        )
        is None
    )


def test_meta_flow_maintainer_requires_grant_for_production_reads(env, monkeypatch):
    """ROLE-R05：meta-flow maintainer 对生产项目须授权只读审计，不写生产业务。"""
    _maintainer_anchor(env, "s-mf-maint", root=env["meta_root"], path=env["meta_root"])
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-mf-maint")
    prod_file = env["prod_contract"] / "requirements" / "REQ-0001.md"
    assert (
        "PROJECT-00" in str(guard.pretool_decision(_payload("Read", env["meta_root"], prod_file)))
    )
    decision = guard.pretool_decision(
        _payload("Write", env["meta_root"], prod_file)
    )
    assert decision is not None
    assert "生产项目" in decision["hookSpecificOutput"]["permissionDecisionReason"]

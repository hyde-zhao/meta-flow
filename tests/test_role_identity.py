"""SP-01 ROLE-A1/A2（N1/N15）：项目身份一致与跨项目 fail-closed。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from meta_flow import roles
from meta_flow.cli import main
from meta_flow.global_store import bootstrap
from meta_flow.install import install_designer, install_root
from meta_flow.task import create_task, packet_text
from meta_flow.workspace import workspace_add_project, workspace_init


def _new_workspace(tmp_path, monkeypatch, name: str):
    root = tmp_path / name.lower()
    root.mkdir()
    install_root(root)
    workspace_init(root, name)
    contract = root / f"{name.lower()}-contract"
    return root, contract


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
    maintainer_dir = root / ".meta-flow" / "maintainer"
    install_root(
        maintainer_dir,
        agent="maintainer",
        workspace_root=root,
        contract_dir=contract,
    )
    return {
        "root": root,
        "contract": contract,
        "sub": sub,
        "maintainer": maintainer_dir,
        "home": home,
        "tmp": tmp_path,
    }


def _role_json(monkeypatch, capsys, path):
    capsys.readouterr()
    code = main(["role", "--path", str(path), "--json"])
    captured = capsys.readouterr()
    data = json.loads(captured.out) if captured.out.strip() else {}
    return code, data, captured


def _write_anchor(workspace: Path, session_id: str, body: str) -> None:
    anchor_dir = workspace / ".meta-flow" / "session-roles"
    anchor_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
    (anchor_dir / f"{digest}.yaml").write_text(body, encoding="utf-8")


def test_project_identity_consistent_across_roles(env, monkeypatch, capsys):
    """ROLE-A1：四角色 project_id 相同、kind 正确、scope 分别为四类，worker 有 delivery。"""
    cases = (
        (env["root"], "project-root", "manager"),
        (env["contract"], "contract", "designer"),
        (env["sub"], "subproject", "worker"),
        (env["maintainer"], "maintainer-standalone", "maintainer"),
    )
    for path, scope, role in cases:
        code, data, captured = _role_json(monkeypatch, capsys, path)
        assert code == 0, (path, captured.err)
        assert data["role"] == role, (path, data)
        assert data["project_id"] == "demo", (path, data)
        assert data["project_kind"] == "production", (path, data)
        assert data["install_scope"] == scope, (path, data)
        # R3-P4-T067/BUG-0032 F2：mf role --json 直接透传 identity_status。
        assert data["identity_status"] == "complete", (path, data)
    code, data, _ = _role_json(monkeypatch, capsys, env["sub"])
    assert data["delivery"] == "frontend"


@pytest.mark.parametrize("foreign_root", [False, True], ids=["project-id", "role-root"])
def test_cross_project_fail_closed(env, monkeypatch, capsys, tmp_path, foreign_root):
    """N1：跨项目锚点由角色根或项目身份检查拒绝，返回 rc=3。"""
    root = env["root"]
    other, _other_contract = _new_workspace(tmp_path, monkeypatch, "Other")
    sid = "s-cross-project"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)
    _write_anchor(
        other,
        sid,
        "schema: 3\n"
        "role: manager\n"
        f"root: {root if foreign_root else other}\n"
        f"cwd: {other}\n"
        f"workspace_root: {other}\n"
        "source: session-start\n"
        f"session_id: {sid}\n"
        "project_id: demo\n"
        "project_kind: production\n"
        "install_scope: project-root\n",
    )
    code, _data, captured = _role_json(monkeypatch, capsys, other)
    assert code == 3, captured
    if foreign_root:
        assert f"角色根 {root} 与工作区 {other} 不一致" in captured.err, captured.err
    else:
        assert "project mismatch" in captured.err, captured.err


def test_nested_env_session_denied(env, monkeypatch, capsys, tmp_path):
    """N15：env/session_id 复用到另一项目时，锚点身份与 cwd 不一致被拒绝。"""
    sub = env["sub"]
    other, _other_contract = _new_workspace(tmp_path, monkeypatch, "Other")
    sid = "s-nested-env"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)
    _write_anchor(
        other,
        sid,
        "schema: 3\n"
        "role: worker\n"
        f"root: {sub}\n"
        f"workspace_root: {env['root']}\n"
        "source: session-start\n"
        f"session_id: {sid}\n"
        "project_id: demo\n"
        "project_kind: production\n"
        "install_scope: subproject\n"
        "delivery: frontend\n",
    )
    code, _data, captured = _role_json(monkeypatch, capsys, other)
    assert code == 3, captured
    assert f"workspace_root={env['root']} 与工作区 {other} 不一致" in captured.err, captured.err


def test_anchor_written_with_identity_fields(env):
    """ROLE-R03：SessionStart 锚点携带 project_id/project_kind/install_scope/delivery。"""
    anchor = roles.session_start(env["sub"], session_id="s-identity")
    assert anchor is not None
    assert anchor["project_id"] == "demo"
    assert anchor["project_kind"] == "production"
    assert anchor["install_scope"] == "subproject"
    assert anchor["delivery"] == "frontend"


def test_role_json_identity_status_pending(tmp_path, monkeypatch, capsys):
    """R3-P4-T054 A3：bootstrap maintainer pending 时 mf role --json 显示 pending。"""
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "loose"
    root.mkdir()
    install_dir = root / ".meta-flow" / "maintainer"
    install_root(install_dir, agent="maintainer")

    code, data, captured = _role_json(monkeypatch, capsys, install_dir)
    assert code == 0, captured.err
    assert data["role"] == "maintainer"
    assert data["project_id"] == "pending"
    assert data["project_kind"] == "pending"
    assert data["install_scope"] == "maintainer-standalone"
    # R3-P4-T067/BUG-0032 F2：pending 身份经 mf role --json 直接可见。
    assert data["identity_status"] == "pending"


def test_agent_tools_match_role_matrix(env):
    """ROLE-R17/A5（BUG-0022 F2）：designer/maintainer tools 含 AskUserQuestion。"""
    for name in ("designer", "maintainer", "manager"):
        installed = env["contract"] / ".claude" / "agents" / f"{name}.md"
        if name == "maintainer":
            installed = (
                env["maintainer"] / ".claude" / "agents" / "maintainer.md"
            )
        if name == "manager":
            installed = env["root"] / ".claude" / "agents" / "manager.md"
        assert installed.is_file(), installed
        front = installed.read_text(encoding="utf-8").split("---", 2)[1]
        if name in {"designer", "maintainer"}:
            assert "AskUserQuestion" in front, (name, front)


def test_status_and_packet_show_identity(env, monkeypatch, capsys):
    """ROLE-R03/R06（BUG-0022 F6）：status/packet 显示 project_id/kind/scope。"""
    root, sub = env["root"], env["sub"]
    deliverable = root / "frontend" / "src" / "x.py"
    deliverable.parent.mkdir(parents=True, exist_ok=True)
    deliverable.write_text("x = 1\n", encoding="utf-8")

    capsys.readouterr()
    code = main(["status", "--path", str(sub), "--json"])
    captured = capsys.readouterr()
    assert code == 0, captured.err
    status = json.loads(captured.out)
    identity_view = status.get("identity") or {}
    assert identity_view.get("project_id") == "demo"
    assert identity_view.get("project_kind") == "production"
    assert identity_view.get("install_scope"), status

    task = create_task(
        root,
        "身份展示任务",
        risk="low",
        delivery="frontend",
        acceptance=[{"id": "A1", "method": "artifact", "expect": "完成"}],
    )["task"]
    text = packet_text(root, task)
    assert "- project: project_id=demo kind=production scope=contract" in text
    assert "- project_id: demo" in text
    assert "- install_scope: contract" in text

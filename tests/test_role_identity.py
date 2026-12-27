"""SP-01 ROLE-A1/A2（N1/N15）：项目身份一致与跨项目 fail-closed。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import yaml
from host_session import start_session

from meta_flow import host_adapter
from meta_flow.cli import main
from meta_flow.global_store import bootstrap
from meta_flow.install import install_designer, install_root, load_install_manifest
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
    """ROLE-A1 / N1：四角色身份一致；项目身份错绑 fail-closed。"""
    cases = (
        ("manager", env["root"], "project-root"),
        ("designer", env["contract"], "contract"),
        ("worker", env["sub"], "subproject"),
        ("maintainer", env["maintainer"], "maintainer-standalone"),
    )
    for role, path, scope in cases:
        code, data, captured = _role_json(monkeypatch, capsys, path)
        assert code == 0, (path, captured.err)
        assert data["role"] == role, (path, data)
        assert data["project_id"] == "demo", (path, data)
        assert data["project_kind"] == "production", (path, data)
        assert data["install_scope"] == scope, (path, data)
        # R3-P4-T067/BUG-0032 F2：mf role --json 直接透传 identity_status。
        assert data["identity_status"] == "complete", (path, data)

        # 权威合并状态（规范 install.yaml + 本地 install-state.yaml）与 CLI 一致。
        manifest = load_install_manifest(path)
        assert manifest["project_id"] == data["project_id"], path
        assert manifest["project_kind"] == data["project_kind"], path
        assert manifest["role"] == data["role"], path
        assert manifest["install_scope"] == data["install_scope"], path

        # 公开 Bind 入口：session-start 锚点核验通过且身份一致。
        sid = f"s-identity-{role}"
        anchor = start_session(path, session_id=sid)
        assert anchor is not None, path
        session = host_adapter.load_session_from_anchor(
            path,
            sid,
            role=role,
            host="claude-code",
            project_id="demo",
            workspace_root=env["root"],
        )
        assert session is not None, path
        binding = host_adapter.bind_installed(
            path, role=role, host="claude-code", session=session, cwd=path
        )
        assert binding.ok, (role, binding.deny)
        assert binding.status == "ok"
        assert binding.deny is None
        assert binding.role == role
        assert binding.project_id == "demo"
        assert binding.project_kind == "production"
        assert binding.root == str(path)
        assert binding.rule_version == host_adapter.CURRENT_RULE_VERSION
        assert binding.session_start.get("verified") is True
        assert binding.session_start["anchor"]["project_id"] == "demo"

        # N1 负例：项目身份错绑必须拒绝，不得静默绑定到错误项目。
        wrong = host_adapter.bind_installed(
            path,
            role=role,
            host="claude-code",
            session=session,
            cwd=path,
            project={"id": "other", "kind": "production"},
        )
        assert wrong.ok is False
        assert wrong.status == "deny"
        assert wrong.deny is not None
        assert wrong.deny.reason == "INSTALL_IDENTITY_MISMATCH"
        assert "不一致" in wrong.deny.message

    # worker 的 delivery 绑定按权威状态读取（规范 install.yaml 不存机器绑定）。
    manifest = load_install_manifest(env["sub"])
    assert manifest["delivery"] == "frontend"
    assert manifest["project_dir"] == str(env["sub"])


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
    """ROLE-R03 / N2：SessionStart 锚点写入身份字段；角色错位锚点拒绝。"""
    root, contract, sub = env["root"], env["contract"], env["sub"]
    sid = "s-identity"
    anchor = start_session(sub, session_id=sid)
    assert anchor is not None
    assert anchor["role"] == "worker"
    assert anchor["root"] == str(sub)
    assert anchor["cwd"] == str(sub)
    assert anchor["workspace_root"] == str(root)
    assert anchor["contract_dir"] == str(contract)
    assert anchor["project_id"] == "demo"
    assert anchor["project_kind"] == "production"
    assert anchor["install_scope"] == "subproject"
    assert anchor["source"] == "session-start"
    assert anchor["session_id"] == sid

    # 规范身份由权威合并状态确认；delivery 属本地绑定（install-state/loader）。
    manifest = load_install_manifest(sub)
    assert manifest["project_id"] == anchor["project_id"]
    assert manifest["project_kind"] == anchor["project_kind"]
    assert manifest["install_scope"] == anchor["install_scope"]
    assert manifest["role"] == anchor["role"]
    assert manifest["delivery"] == "frontend"

    # 公开入口读取已写入锚点，并由 Bind 核验 session-start 证明。
    session = host_adapter.load_session_from_anchor(
        sub, sid, role="worker", host="claude-code", project_id="demo", workspace_root=root
    )
    assert session is not None
    assert session["role"] == "worker"
    assert session["project_id"] == "demo"
    assert session["anchor"]["project_id"] == "demo"
    assert session["anchor"]["project_kind"] == "production"
    assert session["anchor"]["install_scope"] == "subproject"
    binding = host_adapter.bind_installed(
        sub, role="worker", host="claude-code", session=session, cwd=sub
    )
    assert binding.ok, binding.deny
    assert binding.session_start.get("verified") is True
    assert binding.session_start["anchor"]["role"] == "worker"
    assert binding.session_start["anchor"]["project_id"] == "demo"

    # N2 负例：锚点角色错位（manager 锚点冒充 worker）必须拒绝。
    bad_sid = "s-identity-role-mismatch"
    _write_anchor(
        root,
        bad_sid,
        "schema: 3\n"
        "role: manager\n"
        f"root: {sub}\n"
        f"cwd: {sub}\n"
        f"workspace_root: {root}\n"
        f"contract_dir: {contract}\n"
        "project_id: demo\n"
        "project_kind: production\n"
        "install_scope: subproject\n"
        "source: session-start\n"
        f"session_id: {bad_sid}\n",
    )
    bad_session = host_adapter.load_session_from_anchor(
        sub, bad_sid, role="worker", host="claude-code", project_id="demo", workspace_root=root
    )
    assert bad_session is not None
    mismatch = host_adapter.bind_installed(
        sub, role="worker", host="claude-code", session=bad_session, cwd=sub
    )
    assert mismatch.ok is False
    assert mismatch.status == "deny"
    assert mismatch.deny is not None
    assert mismatch.deny.reason == "ROLE_MISMATCH"
    assert "不一致" in mismatch.deny.message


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
    """ROLE-R17/A5 与 N3：角色入口不授予额外工具；放宽授权必须拒绝。"""
    cases = (
        ("manager", env["root"]),
        ("designer", env["contract"]),
        ("worker", env["sub"]),
        ("maintainer", env["maintainer"]),
    )
    for role, path in cases:
        agent_file = path / ".claude" / "agents" / f"{role}.md"
        assert agent_file.is_file(), agent_file
        text = agent_file.read_text(encoding="utf-8")
        # Claude discovers the role by name and description. No tool grants.
        prefix, metadata, _ = text.split("---", 2)
        assert prefix == ""
        assert yaml.safe_load(metadata) == {
            "name": role, "description": f"Meta Flow {role} 角色入口",
        }
        assert host_adapter.artifacts.extract_managed_entry(text) is not None, role
        assert (
            host_adapter.artifacts.extract_version_header(text)
            == host_adapter.CURRENT_RULE_VERSION
        )
        permissions_line = (
            f"<!-- permissions: {host_adapter.artifacts.PERMISSIONS_TEXT} -->"
        )
        assert permissions_line in text, (role, "missing canonical permissions line")
        assert not host_adapter.rules.text_has_widening(text)

        snapshot = host_adapter.read_install_snapshot(path, role=role, host="claude-code")
        assert snapshot.findings == (), (role, snapshot.findings)
        assert snapshot.rule_version == host_adapter.CURRENT_RULE_VERSION
        assert snapshot.selection_chain.get("default_agent") == role
        role_entries = [e for e in snapshot.entries if e.get("kind") == "role-file"]
        assert len(role_entries) == 1, (role, role_entries)
        entry = role_entries[0]
        assert entry["role"] == role
        assert entry["path"] == f".claude/agents/{role}.md"
        assert set(entry["rules"]) == set(host_adapter.ROLE_RULE_IDS[role])

        rendered = host_adapter.render(
            ruleVersion=host_adapter.CURRENT_RULE_VERSION,
            role=role,
            host="claude-code",
            projectKind="production",
            project_label="demo",
        )
        assert rendered.ok, (role, rendered.deny)
        assert rendered.status == "ok"
        assert rendered.deny is None
        assert rendered.permissions == (), (role, rendered.permissions)
        assert rendered.rule_ids == host_adapter.ROLE_RULE_IDS[role]
        assert not host_adapter.rules.text_has_widening(rendered.file_content)

        # N3 负例：角色追加额外工具（含旧矩阵关注的 AskUserQuestion）必须拒绝。
        widened = host_adapter.render(
            ruleVersion=host_adapter.CURRENT_RULE_VERSION,
            role=role,
            host="claude-code",
            projectKind="production",
            project_label="demo",
            localRestrictions=[{"permissions": ["AskUserQuestion"]}],
        )
        assert widened.ok is False
        assert widened.status == "deny"
        assert widened.deny is not None
        assert widened.deny.reason == "BINDING_WIDENS_SCOPE"
        assert "只能收紧" in widened.deny.message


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

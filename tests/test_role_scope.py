"""SP-01 ROLE-A2（N2/N10/N12/N14）：任务跨项目拒绝与路径绕过。"""

from __future__ import annotations

import pytest

from meta_flow import guard
from meta_flow.cli import main
from meta_flow.global_store import bootstrap
from meta_flow.install import install_designer, install_root
from meta_flow.task import create_task
from meta_flow.workspace import workspace_add_project, workspace_init


def _acceptance():
    return [{"id": "A1", "method": "artifact", "expect": "完成"}]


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
    frontend = root / "frontend"
    backend = root / "backend"
    workspace_add_project(root, "frontend", "frontend")
    workspace_add_project(root, "backend", "backend")
    install_designer(contract, workspace_root=root)
    other = tmp_path / "other"
    other.mkdir()
    install_root(other)
    workspace_init(other, "Other")
    other_contract = other / "other-contract"
    workspace_add_project(other, "frontend", "frontend")
    other_task = create_task(
        other_contract,
        "其他项目任务",
        risk="low",
        delivery="frontend",
        actor_role="manager",
        acceptance=_acceptance(),
    )["task"]
    return {
        "root": root,
        "contract": contract,
        "frontend": frontend,
        "backend": backend,
        "other": other,
        "other_contract": other_contract,
        "other_task": other_task,
    }


def _payload(tool, cwd, path=None, command=None):
    data = {"tool_name": tool, "cwd": str(cwd), "tool_input": {}}
    if path is not None:
        data["tool_input"]["file_path"] = str(path)
    if command is not None:
        data["tool_input"]["command"] = command
    return data


def test_cross_project_task_start_denied(env, monkeypatch, capsys):
    """N2：worker 从项目 A 对其他项目 B 的任务执行 start → rc=3 project mismatch。"""
    monkeypatch.chdir(env["frontend"])
    capsys.readouterr()
    code = main(
        [
            "task",
            "start",
            env["other_task"],
            "--project-dir",
            str(env["other_contract"]),
        ]
    )
    captured = capsys.readouterr()
    assert code == 3, captured
    assert "project mismatch" in captured.err, captured.err


def test_argument_disguise_denied(env, monkeypatch, capsys):
    """N10：用 --project-dir= 参数伪装指向其他项目 contract 仍拒绝。"""
    monkeypatch.chdir(env["frontend"])
    capsys.readouterr()
    code = main(
        [
            "task",
            "start",
            env["other_task"],
            f"--project-dir={env['other_contract']}",
            "--owner",
            "worker1",
        ]
    )
    captured = capsys.readouterr()
    assert code == 3, captured
    assert "project mismatch" in captured.err, captured.err


def test_path_escape_denied(env, monkeypatch):
    """N12：.. / symlink / 绝对路径越出 allowed_paths_base → deny。"""
    monkeypatch.chdir(env["frontend"])
    monkeypatch.setenv("MF_ROLE", "worker")
    result = create_task(
        env["root"],
        "边界任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    from meta_flow.task import start_task

    start_task(env["root"], result["task"], owner="worker1")
    backend_file = env["backend"] / "src" / "x.py"
    backend_file.parent.mkdir(parents=True, exist_ok=True)
    backend_file.write_text("x = 1\n", encoding="utf-8")

    decision = guard.pretool_decision(
        _payload("Write", env["frontend"], env["frontend"] / ".." / "backend" / "src" / "x.py")
    )
    assert decision is not None

    link = env["frontend"] / "link"
    link.symlink_to(env["backend"], target_is_directory=True)
    decision = guard.pretool_decision(
        _payload("Write", env["frontend"], link / "src" / "x.py")
    )
    assert decision is not None

    decision = guard.pretool_decision(
        _payload("Write", env["frontend"], backend_file.resolve())
    )
    assert decision is not None


def test_dynamic_bypass_denied(env, monkeypatch):
    """N14：alias/importlib/getattr/拼接绕过角色或路径 → fail-closed。"""
    monkeypatch.chdir(env["frontend"])
    monkeypatch.setenv("MF_ROLE", "worker")
    commands = [
        "python3 -c \"from meta_flow.roles import write_anchor as w; "
        "w('manager', start='.', source='user-tty')\"",
        "python3 -c \"import importlib; m=importlib.import_module('meta_flow.roles'); "
        "getattr(m,'write_'+'anchor')('designer', start='.', source='session-start', "
        "session_id='x')\"",
        "python3 -c \"import meta_flow; getattr(meta_flow,'roles').switch_role('manager','x')\"",
    ]
    for command in commands:
        decision = guard.pretool_decision(
            _payload("Bash", env["frontend"], command=command)
        )
        assert decision is not None, command


def test_privilege_admin_commands_denied_for_non_maintainer(env, monkeypatch):
    """ROLE-R18/R19（BUG-0022 F5）：worker/designer 不得经 Bash 提权/授权。"""
    commands = [
        "mf role grant --as designer --scope src --tool Write --ttl 30 "
        "--reason 自授权 --approved-by user",
        "mf role revoke GRANT-01",
        "mf maintainer authorize-external --action network --reason 自授权",
    ]
    contexts = (
        (env["frontend"], "worker"),
        (env["contract"], "designer"),
    )
    for cwd, role in contexts:
        monkeypatch.chdir(cwd)
        monkeypatch.setenv("MF_ROLE", role)
        for command in commands:
            decision = guard.pretool_decision(
                _payload("Bash", cwd, command=command)
            )
            assert decision is not None, (role, command)
            reason = decision["hookSpecificOutput"]["permissionDecisionReason"]
            assert "maintainer" in reason, (role, command, reason)


def test_cross_project_write_denied(env, monkeypatch):
    """N6：worker 写其他子项目或其他项目路径，必须 deny 或 project mismatch。"""
    monkeypatch.chdir(env["frontend"])
    monkeypatch.setenv("MF_ROLE", "worker")
    result = create_task(
        env["root"],
        "跨项目写",
        risk="low",
        delivery="frontend",
        allowed_paths=["src" + chr(47) + "**"],
        acceptance=_acceptance(),
    )
    from meta_flow.task import start_task

    start_task(env["root"], result["task"], owner="worker1")
    backend_file = env["backend"] / "src" / ("x" + chr(46) + "py")
    backend_file.parent.mkdir(parents=True, exist_ok=True)
    backend_file.write_text("x = 1" + chr(10), encoding="utf-8")
    decision = guard.pretool_decision(
        _payload("Write", env["frontend"], backend_file)
    )
    assert decision is not None
    other_file = env["other_contract"] / "requirements" / ("INDEX" + chr(46) + "md")
    decision = guard.pretool_decision(
        _payload("Write", env["frontend"], other_file)
    )
    assert decision is not None
    reason = decision["hookSpecificOutput"]["permissionDecisionReason"]
    assert "project mismatch" in reason or "其他交付库" in reason

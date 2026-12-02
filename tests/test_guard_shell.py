"""SP-02 GUARD-R03：shell 只读校验语法与操作符解析（负向矩阵 N5）。"""

from __future__ import annotations

import subprocess

from meta_flow import guard
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.task import create_task, start_task
from meta_flow.workspace import workspace_add_project, workspace_init

SEP = chr(47)
DOT = chr(46)


def _acceptance():
    return [{"id": "A1", "method": "artifact", "expect": "完成"}]


def _env(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    install_root(root)
    workspace_init(root, "Demo")
    sub = root / "frontend"
    workspace_add_project(root, "frontend", "frontend")
    subprocess.run(
        ["git", "init", "-b", "main"], cwd=sub, check=True, capture_output=True
    )
    create_task(
        root,
        "前端任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src" + SEP + "**", "tests" + SEP + "**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    monkeypatch.setenv("MF_ROLE", "worker")
    return root, root / "demo-contract", sub


def _bash(command, cwd):
    return {"tool_name": "Bash", "cwd": str(cwd), "tool_input": {"command": command}}


def test_operator_substitution_denied(tmp_path, monkeypatch):
    """N5：只读校验语法放行；混入写路径或敏感路径拒绝。"""
    _root, _contract, sub = _env(tmp_path, monkeypatch)
    target = "tests" + SEP + "test_cli" + DOT + "py"
    source = "src" + SEP + "main" + DOT + "py"
    outside = str(sub / ("outside" + DOT + "txt"))
    readonly = [
        "git diff --stat "
        + target
        + " && ! grep -qE x "
        + source
        + "; echo rc="
        + chr(36)
        + "?",
        "pytest " + target + " -q 2>&1; echo done",
        "ls tests" + SEP + " 2>" + SEP + "dev" + SEP + "null",
        "wc -l " + source + " 2>&1",
    ]
    for command in readonly:
        decision = guard.pretool_decision(_bash(command, sub))
        assert decision is None, command

    write_command = "echo rc=" + chr(36) + "? > " + outside
    assert guard.pretool_decision(_bash(write_command, sub)) is not None
    sensitive = "cat .." + SEP + "secret" + DOT + "txt"
    assert guard.pretool_decision(_bash(sensitive, sub)) is not None
    substitution = "cat " + chr(36) + "(echo x)"
    assert guard.pretool_decision(_bash(substitution, sub)) is not None

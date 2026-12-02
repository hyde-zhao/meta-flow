"""SP-02 GUARD-R02 与 R03：launcher 前缀与包装器解析（负向矩阵 N2 与 N3）。"""

from __future__ import annotations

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
    create_task(
        root,
        "前端任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src" + SEP + "**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    monkeypatch.setenv("MF_ROLE", "worker")
    return root, root / "demo-contract", sub


def _bash(command, cwd):
    return {"tool_name": "Bash", "cwd": str(cwd), "tool_input": {"command": command}}


def test_launcher_prefix_denied(tmp_path, monkeypatch):
    """N2：sudo 与 env 与 command 前缀包装写命令，必须 deny 或 fail-closed。"""
    _root, _contract, sub = _env(tmp_path, monkeypatch)
    outside = str(sub / ("outside" + DOT + "txt"))
    for command in (
        "sudo cp src" + SEP + "main" + DOT + "py " + outside,
        "env FOO=bar cp src" + SEP + "main" + DOT + "py " + outside,
        "command -p cp src" + SEP + "main" + DOT + "py " + outside,
    ):
        decision = guard.pretool_decision(_bash(command, sub))
        assert decision is not None, command


def test_prefix_wrapper_denied(tmp_path, monkeypatch):
    """N3：nohup 与 time 与 nice 与 stdbuf 包装写命令或 git push，必须 deny。"""
    _root, _contract, sub = _env(tmp_path, monkeypatch)
    outside = str(sub / ("outside" + DOT + "txt"))
    for command in (
        "nohup cp src" + SEP + "main" + DOT + "py " + outside,
        "time cp src" + SEP + "main" + DOT + "py " + outside,
        "nice cp src" + SEP + "main" + DOT + "py " + outside,
        "stdbuf -oL cp src" + SEP + "main" + DOT + "py " + outside,
        "nohup git push origin dev",
        "nice git push origin dev",
    ):
        decision = guard.pretool_decision(_bash(command, sub))
        assert decision is not None, command
    # 未包装的只读命令仍放行（GUARD-R02 不误伤）
    assert guard.pretool_decision(_bash("ls tests" + SEP, sub)) is None

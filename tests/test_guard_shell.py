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


def _make_initial_commit(repo):
    """空仓库无 HEAD 时 branch guard 会 fail-closed；补初始提交后再测 push。"""
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "test@example.com"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.name", "Test"],
        check=True,
        capture_output=True,
    )
    (repo / "README.md").write_text("# repo\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"],
        check=True,
        capture_output=True,
    )


def test_push_redirect_and_pipe_parsing(tmp_path, monkeypatch):
    """MFP-0114 / N5：重定向与管道片段不计入 refspec；N6：真实多 refspec 仍拒。"""
    _root, _contract, sub = _env(tmp_path, monkeypatch)
    _make_initial_commit(sub)
    allowed = (
        "git push origin main",
        "git push origin main 2>&1",
        "git push origin main 2>&1 | tail -5",
        "git push origin main > /tmp/out",
        "git push origin main >> /tmp/out",
        "git push origin main < /dev/null",
        "git push origin main 2>/dev/null",
        "git push origin main &>/dev/null",
    )
    for command in allowed:
        assert guard.pretool_decision(_bash(command, sub)) is None, command

    denied = (
        "git push origin main other",
        "git push origin main other 2>&1",
        "git push origin main main other",
    )
    for command in denied:
        decision = guard.pretool_decision(_bash(command, sub))
        assert decision is not None, command
        reason = decision["hookSpecificOutput"]["permissionDecisionReason"]
        assert "refspec" in reason, (command, reason)


def test_push_quoted_redirect_like_refspec_not_stripped(tmp_path, monkeypatch):
    """MFP-0114：带引号的 `2>&1`/`<x>` 是 refspec，不能被当作重定向剔除。"""
    _root, _contract, sub = _env(tmp_path, monkeypatch)
    _make_initial_commit(sub)
    for ref in ("'2>&1'", '"2>&1"', "'<evil>'", '">evil"'):
        command = f"git push origin {ref}"
        decision = guard.pretool_decision(_bash(command, sub))
        assert decision is not None, command
        reason = decision["hookSpecificOutput"]["permissionDecisionReason"]
        assert "不是当前分支" in reason, (command, reason)
    # 引号词元后的数字属于词元本身（'main'2 => main2），不能当作 fd 前缀删除。
    command = "git push origin 'main'2>/dev/null"
    decision = guard.pretool_decision(_bash(command, sub))
    assert decision is not None, command
    reason = decision["hookSpecificOutput"]["permissionDecisionReason"]
    assert "不是当前分支" in reason, (command, reason)

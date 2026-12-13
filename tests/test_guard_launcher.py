"""SP-02 GUARD-R02 与 R03：launcher 前缀与包装器解析（负向矩阵 N2 与 N3）。"""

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


def test_launcher_chdir_updates_read_base(tmp_path, monkeypatch):
    """BUG-0035/N1/N2：env -C/--chdir、sudo -D/--chdir 改变读 base。

    chdir 目标目录按读授权校验；切换后的裸文件名按新 base 解析，不能
    沿用旧 base 静默放行；正常读与显式路径不回归。
    """
    root, contract, sub = _env(tmp_path, monkeypatch)
    (sub / "src").mkdir(parents=True, exist_ok=True)
    (sub / "src" / ("secret" + DOT + "txt")).write_text("in-scope\n", encoding="utf-8")
    (sub / ("secret" + DOT + "txt")).write_text("outside-src\n", encoding="utf-8")
    (contract / ("secret" + DOT + "txt")).write_text("contract\n", encoding="utf-8")
    (contract / ("workspace" + DOT + "yaml")).write_text("id: demo\n", encoding="utf-8")

    denied = [
        # N1/N2：chdir 目标在 scope 外 → deny-with-hint。
        "env -C " + str(contract) + " cat secret.txt",
        "env --chdir " + str(contract) + " cat secret.txt",
        "sudo -D " + str(contract) + " cat secret.txt",
        "sudo --chdir " + str(contract) + " cat secret.txt",
        # -- 之后的命令仍按 chdir 后的 base 解析。
        "env -C " + str(contract) + " -- cat secret.txt",
        "sudo -D " + str(contract) + " -- cat secret.txt",
        # 嵌套 shell / 链式 launcher 不丢 base。
        "env -C " + str(contract) + " bash -c 'cat secret.txt'",
        "sudo -D " + str(contract) + " sh -c 'cat secret.txt'",
        "env -C " + str(contract) + " sudo -D " + str(contract) + " cat secret.txt",
        # 显式路径同样越界（旧 base 下的 ./secret.txt 不在 scope 内）。
        "env -C " + str(contract) + " cat ./workspace.yaml",
        # 无法证明 chdir 目标 → fail-closed。
        'env -C "$UNKNOWN_DIR" cat secret.txt',
        "sudo -D $UNKNOWN_DIR cat secret.txt",
        "env -C",
        # 未知 launcher 选项 → 保守拒绝。
        "env --unknown-option cat src" + SEP + "secret" + DOT + "txt",
        "sudo --unknown-option cat src" + SEP + "secret" + DOT + "txt",
    ]
    for command in denied:
        decision = guard.pretool_decision(_bash(command, sub))
        assert decision is not None, command
        assert (
            decision["hookSpecificOutput"]["permissionDecision"] == "deny"
        ), command
        reason = decision["hookSpecificOutput"]["permissionDecisionReason"]
        assert "Meta Flow 边界" in reason, command

    # 正常读不回归：scope 内 chdir、显式路径、只读控制命令仍放行；
    # launcher chdir 只作用于本命令，下一条命令恢复原 base。
    allowed = [
        "env -C src cat secret.txt",
        "env --chdir src cat secret.txt",
        "sudo -D src cat secret.txt",
        "cat src" + SEP + "secret" + DOT + "txt",
        "cd src && cat secret.txt",
        "env -C src cat secret.txt && cat src" + SEP + "secret" + DOT + "txt",
    ]
    for command in allowed:
        decision = guard.pretool_decision(_bash(command, sub))
        reason = (
            decision["hookSpecificOutput"]["permissionDecisionReason"]
            if decision is not None
            else None
        )
        assert decision is None, (command, reason)


def _init_push_repo(path):
    subprocess.run(
        ["git", "init", "-b", "main", str(path)], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(path), "config", "user.email", "test@example.com"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(path), "config", "user.name", "Test"],
        check=True,
        capture_output=True,
    )
    (path / "README.md").write_text("# repo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(path), "commit", "-m", "init"],
        check=True,
        capture_output=True,
    )


def _deny_reason(command, cwd):
    decision = guard.pretool_decision(_bash(command, cwd))
    assert decision is not None, command
    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny", command
    return decision["hookSpecificOutput"]["permissionDecisionReason"]


def test_sudo_reset_timestamp_does_not_swallow_following_command(
    tmp_path, monkeypatch
):
    """F1（T102 返工）：sudo -k/--reset-timestamp 可与命令同用，不得吞后续命令。

    worker 读契约越界、env -C/--chdir 与 sudo -D/--chdir 越界读均 deny；
    `sudo -k` 单独调用与 scope 内正常读不回归。
    """
    _root, contract, sub = _env(tmp_path, monkeypatch)
    (sub / "src").mkdir(parents=True, exist_ok=True)
    (sub / "src" / ("ok" + DOT + "txt")).write_text("ok\n", encoding="utf-8")
    (contract / "workspace").mkdir(parents=True, exist_ok=True)
    secret = contract / "workspace" / "CLAUDE.md"
    secret.write_text("# contract\n", encoding="utf-8")
    (contract / "workspace" / "workspace.yaml").write_text(
        "id: demo\n", encoding="utf-8"
    )
    secret_text = str(secret)
    chdir = str(contract)

    denied = [
        # 读取契约越界（直接形式对照亦 deny，修复前即 deny）。
        "sudo -k cat " + secret_text,
        "sudo --reset-timestamp cat " + secret_text,
        "cat " + secret_text,
        # chdir 越界读：-k 之后仍应更新读 base 并校验裸文件名。
        "sudo -k env -C " + chdir + " cat workspace.yaml",
        "sudo --reset-timestamp env --chdir " + chdir + " cat workspace.yaml",
        "sudo -k -D " + chdir + " cat workspace.yaml",
        "sudo --reset-timestamp --chdir " + chdir + " cat workspace.yaml",
        "sudo -k -- env -C " + chdir + " cat workspace.yaml",
        "env -C " + chdir + " cat workspace.yaml",
    ]
    for command in denied:
        _deny_reason(command, sub)

    # `sudo -k` 单独调用不产生程序：保持放行（不新增拒绝）。
    for command in ("sudo -k", "sudo --reset-timestamp"):
        assert guard.pretool_decision(_bash(command, sub)) is None, command
    # scope 内正常读不回归。
    for command in (
        "sudo -k cat src" + SEP + "ok" + DOT + "txt",
        "sudo --reset-timestamp cat src" + SEP + "ok" + DOT + "txt",
    ):
        assert guard.pretool_decision(_bash(command, sub)) is None, command


def test_sudo_reset_timestamp_git_push_branch_guard(tmp_path, monkeypatch):
    """F1（T102 返工）：-k/--reset-timestamp 后仍由 branch guard 校验推送目标。"""
    _root, _contract, sub = _env(tmp_path, monkeypatch)
    _init_push_repo(sub)

    for command in (
        "sudo -k git push origin feature-x",
        "sudo --reset-timestamp git push origin feature-x",
        "sudo -k -- git push origin feature-x",
        # 直接形式对照：既有 branch guard 语义不回归。
        "git push origin feature-x",
    ):
        reason = _deny_reason(command, sub)
        assert "不是当前分支" in reason, (command, reason)

    # 当前分支：与直接形式一致放行（不放宽也不收紧既有 branch guard）。
    for command in (
        "sudo -k git push origin main",
        "sudo --reset-timestamp git push origin main",
        "sudo -k -- git push origin main",
        "git push origin main",
    ):
        assert guard.pretool_decision(_bash(command, sub)) is None, command


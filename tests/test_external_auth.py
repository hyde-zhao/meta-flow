"""SP-01 ROLE-A4/A9/A10（N3）：外部动作授权与 designer 临时提权。"""

from __future__ import annotations

import io

import pytest
import yaml

from meta_flow import guard, identity, roles
from meta_flow.cli import main
from meta_flow.global_store import bootstrap
from meta_flow.install import install_designer, install_root
from meta_flow.workspace import workspace_add_project, workspace_init


class FakeTTY(io.StringIO):
    def isatty(self) -> bool:  # noqa: D401 - 测试桩
        return True


def _write_payload(cwd, path):
    return {"tool_name": "Write", "cwd": str(cwd), "tool_input": {"file_path": str(path)}}


def _bash_payload(cwd, command):
    return {"tool_name": "Bash", "cwd": str(cwd), "tool_input": {"command": command}}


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


def test_designer_external_denied(env, monkeypatch, capsys):
    """N3：designer 执行 mf maintainer authorize-external → deny。"""
    monkeypatch.chdir(env["contract"])
    capsys.readouterr()
    code = main(
        [
            "maintainer",
            "authorize-external",
            "--action",
            "git push",
            "--reason",
            "designer 尝试外部授权",
            "--path",
            str(env["contract"]),
        ]
    )
    captured = capsys.readouterr()
    assert code == 3, captured
    assert "不具备外部动作授权" in captured.err, captured.err


def test_worker_external_denied(env, monkeypatch, capsys):
    monkeypatch.chdir(env["sub"])
    capsys.readouterr()
    code = main(
        [
            "maintainer",
            "authorize-external",
            "--action",
            "network",
            "--reason",
            "worker 尝试外部授权",
            "--path",
            str(env["sub"]),
        ]
    )
    captured = capsys.readouterr()
    assert code == 3, captured
    assert "不具备外部动作授权" in captured.err, captured.err


def test_external_authorization_requires_tty(env, monkeypatch, capsys):
    """ROLE-A9：manager/maintainer 授权仍必须由用户终端执行（非 TTY 拒绝）。"""
    monkeypatch.chdir(env["root"])
    monkeypatch.setenv("MF_ROLE", "maintainer")
    capsys.readouterr()
    code = main(
        [
            "maintainer",
            "authorize-external",
            "--action",
            "git push",
            "--reason",
            "测试",
            "--path",
            str(env["root"]),
        ]
    )
    captured = capsys.readouterr()
    assert code == 3, captured
    assert "非 TTY" in captured.err or "终端" in captured.err, captured.err


def test_manager_external_action_requires_authorization(env, monkeypatch):
    """ROLE-A9：manager 外部动作无用户授权 fail-closed；用户 TTY 授权后放行。"""
    monkeypatch.setenv("MF_ROLE", "manager")
    monkeypatch.chdir(env["root"])
    decision = guard.pretool_decision(
        _bash_payload(env["root"], "git push origin main")
    )
    assert decision is not None
    assert "授权" in decision["hookSpecificOutput"]["permissionDecisionReason"]

    entry = roles.authorize_external(
        "git push",
        "发布测试",
        cwd=env["root"],
        stream=FakeTTY(),
        out=FakeTTY(),
    )
    # ROLE-R18 / SPEC §4.5：授权记录含 source/user_response/session_id/project_id
    assert entry["source"] == "tty"
    assert entry["user_response"]
    record = yaml.safe_load(
        (env["root"] / ".meta-flow" / "external-authorizations.yaml").read_text(
            encoding="utf-8"
        )
    )["authorizations"][-1]
    assert record["source"] == "tty"
    assert record["user_response"]
    assert record["project_id"] == "demo"
    assert "session_id" in record
    assert (
        guard.pretool_decision(_bash_payload(env["root"], "git push origin main"))
        is None
    )


def test_external_authorization_dialog_source(env, monkeypatch):
    """ROLE-R18 主路径：会话内 AskUserQuestion 确认 → CLI 记录 dialog 来源。"""
    monkeypatch.chdir(env["root"])
    entry = roles.authorize_external(
        "network",
        "会话内用户确认",
        cwd=env["root"],
        source="dialog",
        user_response="确认执行",
        session_id="s-dialog",
    )
    assert entry["source"] == "dialog"
    assert entry["user_response"] == "确认执行"
    assert entry["session_id"] == "s-dialog"
    # 无用户响应不得记录（AI 不得静默自授权）
    with pytest.raises(roles.RoleError, match="user-response|确认"):
        roles.authorize_external(
            "network",
            "伪造确认",
            cwd=env["root"],
            source="dialog",
        )
    # CLI 主路径：--source dialog + --user-response 记录 §4.5 字段
    assert (
        main(
            [
                "maintainer",
                "authorize-external",
                "--action",
                "network",
                "--reason",
                "会话内确认（CLI）",
                "--source",
                "dialog",
                "--user-response",
                "确认执行",
                "--session-id",
                "s-cli-dialog",
                "--path",
                str(env["root"]),
                "--json",
            ]
        )
        == 0
    )


def test_designer_cannot_self_grant(env, monkeypatch, capsys):
    """ROLE-R19：designer 不能经 roles API 或 CLI 自授权 grant。"""
    monkeypatch.chdir(env["contract"])
    with pytest.raises(roles.RoleError, match="maintainer"):
        roles.grant_designer_tool(
            "designer",
            scope=str(env["sub"] / "src"),
            tools=["Write"],
            ttl_minutes=30,
            reason="designer 自授权",
            approved_by="user",
            cwd=env["root"],
            stream=FakeTTY(),
            out=FakeTTY(),
        )
    capsys.readouterr()
    code = main(
        [
            "role",
            "grant",
            "--as",
            "designer",
            "--scope",
            str(env["sub"] / "src"),
            "--tool",
            "Write",
            "--ttl",
            "30",
            "--reason",
            "designer 自授权",
            "--approved-by",
            "user",
            "--path",
            str(env["root"]),
        ]
    )
    captured = capsys.readouterr()
    assert code == 3, captured
    assert "maintainer" in captured.err, captured.err


def test_grant_tools_not_escalated_to_bash(env, monkeypatch):
    """ROLE-R19/A10（BUG-0021）：tools=[Write] 不得放行 Bash 写入。"""
    root, contract, sub = env["root"], env["contract"], env["sub"]
    target = sub / "src" / "generated.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    identity.add_grant(
        root,
        role="designer",
        scope=str(sub / "src"),
        tools=["Write"],
        ttl_minutes=30,
        reason="仅 Write 子集",
        approved_by="user",
    )
    monkeypatch.chdir(contract)
    # Write 工具在 scope 内放行
    assert guard.pretool_decision(_write_payload(contract, target)) is None
    # Bash 重定向写入不被 Write 放大放行
    decision = guard.pretool_decision(
        _bash_payload(contract, f"echo x > {target}")
    )
    assert decision is not None, "tools=[Write] 不得授权 Bash"
    # 声明 Bash 子集的 grant 才放行 Bash
    identity.add_grant(
        root,
        role="designer",
        scope=str(sub / "src"),
        tools=["Bash"],
        ttl_minutes=30,
        reason="Bash 子集",
        approved_by="user",
    )
    assert guard.pretool_decision(_bash_payload(contract, f"echo x > {target}")) is None


def test_designer_external_action_denied(env, monkeypatch):
    """ROLE-R18：designer 的外部动作（非 git push）直接拒绝。"""
    monkeypatch.chdir(env["contract"])
    decision = guard.pretool_decision(
        _bash_payload(env["contract"], "curl https://example.com/data")
    )
    assert decision is not None
    assert "外部动作" in decision["hookSpecificOutput"]["permissionDecisionReason"]


def test_designer_grant_scope_ttl_and_revoke(env, monkeypatch):
    """ROLE-A10：grant 在 TTL/scope/tools 内放行，撤销后恢复；自授权/伪造拒绝。"""
    root, contract, sub = env["root"], env["contract"], env["sub"]
    # 调用者角色门以进程 cwd 推导：grant/revoke 必须在 maintainer 安装目录执行
    monkeypatch.chdir(env["maintainer"])
    target = sub / "src" / "generated.py"
    target.parent.mkdir(parents=True, exist_ok=True)

    # 无 grant：designer 写子项目源码拒绝
    assert guard.pretool_decision(_write_payload(contract, target)) is not None

    # 非 TTY 拒绝
    with pytest.raises(roles.RoleError, match="用户终端"):
        roles.grant_designer_tool(
            "designer",
            scope=str(sub / "src"),
            tools=["Write"],
            ttl_minutes=30,
            reason="联调",
            approved_by="user",
            cwd=root,
            stream=io.StringIO(),
            out=io.StringIO(),
        )
    # designer 不得自授权（approved_by 不能是 AI/maintainer）
    with pytest.raises(roles.RoleError, match="用户确认"):
        roles.grant_designer_tool(
            "designer",
            scope=str(sub / "src"),
            tools=["Write"],
            ttl_minutes=30,
            reason="自授权",
            approved_by="ai",
            cwd=root,
            stream=FakeTTY(),
            out=FakeTTY(),
        )
    # 用户终端 grant → scope 内写放行
    grant = roles.grant_designer_tool(
        "designer",
        scope=str(sub / "src"),
        tools=["Write"],
        ttl_minutes=30,
        reason="联调",
        approved_by="user",
        cwd=root,
        stream=FakeTTY(),
        out=FakeTTY(),
    )
    assert grant["id"] == "GRANT-01"
    assert guard.pretool_decision(_write_payload(contract, target)) is None
    # scope 外仍拒绝
    other = sub / "docs" / "x.md"
    assert guard.pretool_decision(_write_payload(contract, other)) is not None

    # grant 文件只能由 CLI 写；工具层伪造拒绝
    grants_file = root / ".meta-flow" / "grants" / "grants.yaml"
    decision = guard.pretool_decision(_write_payload(contract, grants_file))
    assert decision is not None
    assert "grant" in decision["hookSpecificOutput"]["permissionDecisionReason"]

    # 撤销后恢复拒绝
    roles.revoke_designer_grant(
        grant["id"], cwd=root, stream=FakeTTY(), out=FakeTTY()
    )
    assert guard.pretool_decision(_write_payload(contract, target)) is not None


def test_expired_grant_not_active(env):
    """ROLE-R19：到期 grant 自动失效（active_grants 排除）。"""
    root = env["root"]
    identity.add_grant(
        root,
        role="designer",
        scope=str(env["sub"] / "src"),
        tools=["Write"],
        ttl_minutes=30,
        reason="到期测试",
        approved_by="user",
    )
    grants_file = root / ".meta-flow" / "grants" / "grants.yaml"
    data = yaml.safe_load(grants_file.read_text(encoding="utf-8"))
    data["grants"][0]["expires_at"] = "2000-01-01T00:00:00+00:00"
    grants_file.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    assert identity.active_grants(root) == []

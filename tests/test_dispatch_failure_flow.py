"""R3-P4-T042：派发失败 fail-closed、批次收口与下一会话开场门禁（MFP-0121）。

覆盖：
- A1/A2/A3：manager 技能、派发卡、交接技能静态断言；
- A4：``mf doctor process`` 发现缺「下一会话开场」/``/clear`` 提醒；
- A5：worktree/任务 guard 拒绝时无写入，以及批次收口后的新会话开场流程。
"""

from __future__ import annotations

from pathlib import Path

from host_session import start_session

from meta_flow import guard, roles, templates
from meta_flow.cli import main
from meta_flow.doctor import handoff_boundary_issues
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.task import create_task, prompt_text, start_task
from meta_flow.workspace import workspace_add_project, workspace_init

ROOT = Path(__file__).resolve().parents[1]


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def _acceptance() -> list[dict[str, str]]:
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
    return root, root / "demo-contract", sub


def _good_handoff() -> str:
    return (
        "# HANDOFF-R3-P4-W1\n\n## 结论与完成\n完成\n\n"
        "## 下一会话开场\n"
        "1. `mf role --json`（确认 role/project_id/delivery）\n"
        "2. 读本 handoff\n"
        "3. `mf task prompt R3-P4-T042`\n\n"
        "## 收口提醒\n`/clear` 或退出后重新运行 `claude`（新会话）。\n"
    )


# ---------------------------------------------------------------- A1/A2/A3


def test_manager_skill_has_dispatch_failure_fail_closed_tree():
    """A1：manager 技能含派发失败 fail-closed 处置树与禁令。"""
    text = _read("templates/skills/work-package-plan.md")
    for marker in (
        "派发失败 fail-closed 处置树",
        "环境/工具阻塞",
        "保留证据",
        "BLOCKED",
        "全新 worker 会话",
        "锚点不是 worker",
        "不得写入",
        "mf role --json",
        "mf task reject",
        "--resume",
        "--fork-session",
        "manager 会话执行实现",
        "误写回退",
        "git status --short",
    ):
        assert marker in text, marker
    assert text == templates.SKILL_TEMPLATES["work-package-plan.md"]


def test_manager_prompt_has_dispatch_failure_fail_closed_tree():
    """A1：manager 提示词含派发失败 fail-closed 处置树与收口提醒。"""
    text = _read("agents/manager.md")
    for marker in (
        "派发失败 fail-closed 处置树",
        "环境/工具阻塞",
        "blocked 证据",
        "全新 worker 会话",
        "mf task reject",
        "--resume",
        "--fork-session",
        "manager/恢复会话代执行实现",
        "误写回退",
        "锚点不是 worker",
        "不得写入",
        "mf role --json",
        "dispatch_mode",
        "role_anchor_before",
        "role_anchor_after",
        "下一会话开场",
        "收口回复必须显式给出 `/clear`",
    ):
        assert marker in text, marker
    assert text == templates.AGENT_MANAGER


def test_dispatch_card_has_mode_anchor_checks_and_rollback():
    """A2：派发卡含派发模式、spawn 前后锚点校验与误写回退步骤。"""
    text = _read("templates/DISPATCH-CARD.md")
    for marker in (
        "dispatch_mode",
        "role_anchor_before",
        "role_anchor_after",
        "anchor_check_command",
        "failure_handling: fail-closed",
        "rollback",
        "mf role --json",
        "锚点不是 worker",
        "不得写入",
        "误写回退",
        "MFP-0121",
        "--resume",
        "--fork-session",
        "worktree_isolation: none",
        "submitted",
    ):
        assert marker in text, marker
    assert text == templates.ARTIFACT_TEMPLATES["DISPATCH-CARD.md"]


def test_handoff_skill_has_next_session_opening_and_clear_reminder():
    """A3：批次/阶段交接模板含下一会话开场与 /clear 收口提醒。"""
    text = _read("templates/skills/handoff.md")
    for marker in (
        "批次/阶段交接模板",
        "下一会话开场",
        "mf role --json",
        "mf task prompt",
        "/clear",
        "新会话",
        "收口提醒",
    ):
        assert marker in text, marker
    assert text == templates.SKILL_TEMPLATES["handoff.md"]


# ---------------------------------------------------------------- A4 门禁


def test_handoff_boundary_gate_detects_missing_sections(tmp_path):
    contract = tmp_path / "contract"
    handoffs = contract / "handoffs"
    handoffs.mkdir(parents=True, exist_ok=True)

    good = handoffs / "HANDOFF-R3-P4-W1.md"
    good.write_text(_good_handoff(), encoding="utf-8")
    assert handoff_boundary_issues(contract, roadmap="R3") == []

    bad = handoffs / "HANDOFF-R3-P4-W2.md"
    bad.write_text("# HANDOFF\n\n## 完成\n无收口提醒\n", encoding="utf-8")
    issues = handoff_boundary_issues(contract, roadmap="R3")
    assert any("下一会话开场" in item for item in issues)
    assert any("/clear" in item for item in issues)

    # 历史路标或无路标标记的旧交接按 legacy 跳过，不影响当前路标门禁。
    old = handoffs / "HANDOFF-R2-P4-W3.md"
    old.write_text("# HANDOFF\n无标记\n", encoding="utf-8")
    legacy = handoffs / "HANDOFF-2026-12-01.md"
    legacy.write_text("# HANDOFF\n无标记\n", encoding="utf-8")
    assert len(handoff_boundary_issues(contract, roadmap="R3")) == 2

    # 无路标文件名可用 front matter roadmap 命中当前路标。
    delimited = handoffs / "HANDOFF-batch.md"
    delimited.write_text("---\nroadmap: R3\n---\n# HANDOFF\n", encoding="utf-8")
    assert any(
        "HANDOFF-batch.md" in item
        for item in handoff_boundary_issues(contract, roadmap="R3")
    )


def test_doctor_process_cli_reports_batch_handoff_gaps(tmp_path, monkeypatch, capsys):
    root, contract, _sub = _env(tmp_path, monkeypatch)
    handoffs = contract / "handoffs"
    handoffs.mkdir(parents=True, exist_ok=True)

    good = handoffs / "HANDOFF-R1-P4-W1.md"
    good.write_text(_good_handoff().replace("R3", "R1"), encoding="utf-8")
    assert main(["doctor", "process", "--path", str(root)]) == 0
    capsys.readouterr()

    bad = handoffs / "HANDOFF-R1-P4-W2.md"
    bad.write_text("# HANDOFF\n\n## 完成\n无收口提醒\n", encoding="utf-8")
    assert main(["doctor", "process", "--path", str(root)]) == 1
    out = capsys.readouterr().out
    assert "下一会话开场" in out
    assert "/clear" in out


# ---------------------------------------------------------------- A5 回归


def _payload(
    tool: str, cwd: Path, path: Path, *, session_id: str | None = None
) -> dict:
    payload = {"tool_name": tool, "cwd": str(cwd), "tool_input": {"file_path": str(path)}}
    if session_id:
        payload["session_id"] = session_id
    return payload


def test_worktree_guard_blocked_no_unleased_write(tmp_path, monkeypatch):
    """A5：guard 拒绝时不得产生写入；锚点不是 worker 时同样停止。"""
    root, _contract, sub = _env(tmp_path, monkeypatch)
    monkeypatch.setenv("MF_ROLE", "worker")
    target = sub / "src" / "main.py"
    target.parent.mkdir(parents=True, exist_ok=True)

    # 无任务/无租约：拒绝且目标文件不存在（guard 在工具执行前拦截）。
    decision = guard.pretool_decision(_payload("Write", sub, target))
    assert decision is not None
    reason = decision["hookSpecificOutput"]["permissionDecisionReason"]
    assert ("allowed_paths" in reason) or ("任务" in reason) or ("租约" in reason)
    assert not target.exists()

    # 对照：start + allowed_paths 内允许写入。
    result = create_task(
        root,
        "前端任务",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    start_task(root, result["task"])
    assert guard.pretool_decision(_payload("Write", sub, target)) is None

    # 锚点不是 worker（恢复会话继承 manager 锚点）：立即停止且不得写入。
    anchor = start_session(root, source="startup", session_id="s-manager")
    assert anchor["role"] == "manager"
    blocked = guard.pretool_decision(
        _payload("Write", sub, target, session_id="s-manager")
    )
    assert blocked is not None
    assert not target.exists()


def test_batch_closing_new_session_recovery_flow(tmp_path, monkeypatch):
    """A5：批次收口交接通过门禁，新会话按开场命令恢复。"""
    root, contract, sub = _env(tmp_path, monkeypatch)
    monkeypatch.setenv("MF_ROLE", "worker")
    result = create_task(
        root,
        "批次任务",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    start_task(root, result["task"])

    handoffs = contract / "handoffs"
    handoffs.mkdir(parents=True, exist_ok=True)
    (handoffs / "HANDOFF-R1-P4-W1.md").write_text(
        _good_handoff().replace("R3", "R1"), encoding="utf-8"
    )
    assert handoff_boundary_issues(contract, roadmap="R1") == []

    # 新会话开场：角色锚点与任务责任可重新确认。
    info = roles.describe(sub)
    assert info["effective"] == "worker"
    prompt = prompt_text(root, result["task"])
    assert "responsible_agent:" in prompt
    assert result["task"] in prompt

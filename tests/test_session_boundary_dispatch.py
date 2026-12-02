"""R3-P4-T010：会话边界/阶段点交接与后台派发卡提示词、模板、技能一致性。

依据 SPEC-R3-PROCESS PROC-R01–R04/R13、PROC-A1–A4/A12 与 CHG-0015/0016。
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "templates" / "skills"


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def test_manager_prompt_has_session_boundary_and_dispatch_card():
    text = _read("agents/manager.md")
    for marker in (
        "PROC-R01",
        "阶段点",
        "/clear",
        "新会话开场",
        "next_owner",
        "DISPATCH-CARD.md",
        "task/role/cwd/agent/owner/session_id/spawn_state/log/next_owner/fallback",
        "check_command",
        "heartbeat",
        "watch",
        "submitted",
        "done/stopped",
        "fallback",
        "notify-only",
        "--stop-on-stuck",
    ):
        assert marker in text, marker
    from meta_flow import templates

    assert text == templates.AGENT_MANAGER


def test_worker_prompt_has_session_boundary_and_heartbeat_timing():
    text = _read("agents/worker.md")
    for marker in (
        "PROC-R02",
        "mf task heartbeat",
        "start",
        "长命令前后",
        "异常",
        "提交前",
        "/clear",
        "新会话",
        "一个会话只执行一个任务",
        "提交后结束本会话",
    ):
        assert marker in text, marker
    from meta_flow import templates

    assert text == templates.AGENT_WORKER


def test_claude_templates_cover_session_boundary_and_watch():
    from meta_flow import templates

    for text in (templates.MANAGER_CLAUDE, templates.WORKER_CLAUDE):
        assert "/clear" in text
        assert "新会话" in text
    assert "DISPATCH-CARD.md" in templates.MANAGER_CLAUDE
    assert "submitted" in templates.MANAGER_CLAUDE
    assert "notify-only" in templates.MANAGER_CLAUDE
    assert "mf task heartbeat" in templates.WORKER_CLAUDE


def test_handoff_skill_has_phase_handoff_and_new_session_opening():
    text = _read("templates/skills/handoff.md")
    for marker in (
        "阶段点",
        "HANDOFF-TO-P",
        "HANDOFF-TO-R",
        "/clear",
        "下一会话开场",
        "next_owner",
    ):
        assert marker in text, marker
    from meta_flow import templates

    assert text == templates.SKILL_TEMPLATES["handoff.md"]


def test_execution_skill_has_heartbeat_timing_and_session_end():
    text = _read("templates/skills/work-package-execution.md")
    for marker in (
        "mf task heartbeat",
        "start 后",
        "长命令前后",
        "mf task submit",
        "提交后结束本会话",
    ):
        assert marker in text, marker
    from meta_flow import templates

    assert text == templates.SKILL_TEMPLATES["work-package-execution.md"]


def test_dispatch_card_template_has_all_fields_and_submitted_signal():
    text = _read("templates/DISPATCH-CARD.md")
    for marker in (
        "task",
        "role",
        "cwd",
        "agent",
        "owner",
        "session_id",
        "spawn_state",
        "log",
        "next_owner",
        "fallback",
        "check_command",
        "heartbeat",
        "watch",
        "submitted",
        "done",
        "stopped",
        "notify-only",
        "--stop-on-stuck",
    ):
        assert marker in text, marker
    from meta_flow import templates

    assert text == templates.ARTIFACT_TEMPLATES["DISPATCH-CARD.md"]


def test_docs_role_cheatsheet_covers_session_and_dispatch():
    text = _read("docs/HEARTBEAT-WATCH-1.3.1.md")
    for marker in ("角色速查", "会话边界", "后台派发卡", "submitted", "fallback", "notify-only"):
        assert marker in text, marker
    for marker in ("R3-P4-T007", "R3-P4-T010"):
        assert marker in text, marker


def test_index_references_session_boundary_and_dispatch():
    text = _read("templates/skills/INDEX.md")
    for marker in ("会话边界", "DISPATCH-CARD.md", "submitted", "notify-only"):
        assert marker in text, marker

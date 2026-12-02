"""R3-P4-T015：工具输出压缩与角色命令速查一致性（PROC-R09/A8）。

覆盖：
- A1：pytest `-q` + 摘要/尾部、全量日志写 evidence；git `--stat/--name-only`；
  grep 限定路径并 `-n`；Bash 只回传退出码/关键行/证据路径。
- A2：常用 mf 命令写入角色速查；agents/skills/templates/docs 同步。
- A4：Bash tool_result 字符基线与 1.3.0 对比方法记录（-30% 目标由 W4 验证）。
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "templates" / "skills"


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def _assert_embedded_prompt(relative: str, attr: str) -> None:
    from meta_flow import templates

    assert _read(relative) == getattr(templates, attr), attr


def test_worker_prompt_has_output_compression_and_cheatsheet():
    text = _read("agents/worker.md")
    for marker in (
        "PROC-R09/A8",
        "pytest 默认 `-q`",
        "tail -20",
        "--stat",
        "--name-only",
        "grep",
        "-n",
        "退出码",
        "关键行",
        "证据路径",
        "常用 mf 命令",
        "mf task show <id> --packet",
        "mf task heartbeat",
    ):
        assert marker in text, marker
    _assert_embedded_prompt("agents/worker.md", "AGENT_WORKER")


def test_manager_prompt_has_output_compression_and_cheatsheet():
    text = _read("agents/manager.md")
    for marker in (
        "PROC-R09/A8",
        "pytest 默认 `-q`",
        "--stat",
        "--name-only",
        "grep",
        "-n",
        "退出码",
        "关键行",
        "证据路径",
        "常用 mf 命令",
        "mf task",
        "mf work",
        "mf phase",
    ):
        assert marker in text, marker
    _assert_embedded_prompt("agents/manager.md", "AGENT_MANAGER")


def test_designer_prompt_has_output_compression_and_cheatsheet():
    text = _read("agents/designer.md")
    for marker in (
        "PROC-R09/A8",
        "-q",
        "--stat",
        "--name-only",
        "grep",
        "-n",
        "退出码",
        "证据路径",
        "常用 mf 命令",
        "mf task",
        "mf work",
        "mf skill list --role designer",
    ):
        assert marker in text, marker
    _assert_embedded_prompt("agents/designer.md", "AGENT_DESIGNER")


def test_maintainer_prompt_has_output_compression_and_cheatsheet():
    text = _read("agents/maintainer.md")
    for marker in (
        "PROC-R09/A8",
        "-q",
        "--stat",
        "--name-only",
        "grep",
        "-n",
        "退出码",
        "证据路径",
        "常用 mf 命令",
        "mf dev",
        "mf improve",
        "mf doctor --global",
    ):
        assert marker in text, marker
    _assert_embedded_prompt("agents/maintainer.md", "AGENT_MAINTAINER")


def test_reviewer_prompt_has_output_compression_and_cheatsheet():
    text = _read("agents/reviewer.md")
    for marker in (
        "PROC-R09/A8",
        "pytest -q",
        "--stat",
        "--name-only",
        "grep",
        "-n",
        "退出码",
        "证据路径",
        "常用命令",
        "--review-packet",
    ):
        assert marker in text, marker
    _assert_embedded_prompt("agents/reviewer.md", "AGENT_REVIEWER")


def test_claude_templates_mention_output_compression():
    from meta_flow import templates

    for text in (templates.MANAGER_CLAUDE, templates.WORKER_CLAUDE):
        assert "PROC-R09/A8" in text
        assert "-q" in text
        assert "--stat" in text
        assert "--name-only" in text
        assert "grep" in text
        assert "证据路径" in text


def test_execution_skill_has_output_compression_rules():
    text = _read("templates/skills/work-package-execution.md")
    for marker in (
        "pytest 默认 `-q`",
        "evidence",
        "退出码",
        "关键行",
        "证据路径",
        "全量 pytest/git/grep 输出留 evidence 文件",
    ):
        assert marker in text, marker
    from meta_flow import templates

    assert text == templates.SKILL_TEMPLATES["work-package-execution.md"]


def test_self_verification_skill_has_output_compression_rules():
    text = _read("templates/skills/self-verification.md")
    for marker in (
        "pytest 默认 `-q`",
        "evidence",
        "不在会话/交接复制全量输出",
        "只索引路径与结论",
    ):
        assert marker in text, marker
    from meta_flow import templates

    assert text == templates.SKILL_TEMPLATES["self-verification.md"]


def test_verification_skill_has_output_compression_rules():
    text = _read("templates/skills/verification.md")
    for marker in (
        "pytest 默认 `-q`",
        "evidence",
        "退出码",
        "关键行",
        "证据路径",
    ):
        assert marker in text, marker
    from meta_flow import templates

    assert text == templates.SKILL_TEMPLATES["verification.md"]


def test_handoff_skill_discourages_full_log_copy():
    text = _read("templates/skills/handoff.md")
    for marker in (
        "不复制全量 pytest/git/grep 输出",
        "退出码",
        "关键行",
        "证据路径",
    ):
        assert marker in text, marker
    from meta_flow import templates

    assert text == templates.SKILL_TEMPLATES["handoff.md"]


def test_index_references_output_compression_and_doc():
    text = _read("templates/skills/INDEX.md")
    for marker in (
        "工具输出压缩（1.3.1，PROC-R09/A8）",
        "-q",
        "--stat",
        "--name-only",
        "-n",
        "docs/TOOL-OUTPUT-1.3.1.md",
    ):
        assert marker in text, marker
    from meta_flow import templates

    assert text == templates.SKILL_TEMPLATES["INDEX.md"]


def test_tool_output_doc_records_compression_and_baseline_method():
    text = _read("docs/TOOL-OUTPUT-1.3.1.md")
    for marker in (
        "PROC-R09/A8",
        "pytest",
        "-q",
        "tail",
        "--stat",
        "--name-only",
        "-n",
        "退出码",
        "关键行",
        "证据路径",
        "baseline",
        "1.3.0",
        "tool_result",
        "字符",
        "≥30%",
        "W4",
        "JSONL",
        "p50/p95",
    ):
        assert marker in text, marker


def test_role_cheatsheets_cover_common_mf_commands():
    """A2：各角色提示词包含本角色常用 mf 命令，避免反复 --help。"""
    expected = {
        "agents/manager.md": ("mf req", "mf roadmap", "mf phase", "mf task", "mf work"),
        "agents/designer.md": ("mf task", "mf work", "mf skill list"),
        "agents/worker.md": ("mf task show", "mf task start", "mf task submit", "mf task heartbeat"),
        "agents/maintainer.md": ("mf dev", "mf improve", "mf install", "mf doctor"),
        "agents/reviewer.md": ("mf task show", "--review-packet", "pytest -q"),
    }
    for relative, markers in expected.items():
        text = _read(relative)
        for marker in markers:
            assert marker in text, f"{relative}: {marker}"

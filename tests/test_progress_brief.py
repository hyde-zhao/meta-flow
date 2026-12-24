"""Check reporting guidance and examples without relying on a host workspace."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TITLE = "一页进展与决策"
FIELDS = ("长期目标", "本轮成果", "差距", "下一步与责任人", "待用户决定")


def section(text, heading):
    assert text.count(heading + "\n") == 1
    return text.split(heading + "\n", 1)[1].split("\n##", 1)[0]


@pytest.fixture(scope="module")
def manual():
    with (ROOT / "USER-MANUAL.md").open(encoding="utf-8") as source:
        start = f"#### {TITLE}\n"
        for line in source:
            if line == start:
                break
        else:
            pytest.fail("missing manual example")
        lines = []
        for line in source:
            if line.startswith("### "):
                break
            lines.append(line)
        return "".join(lines)


def check_fields(text, prefix):
    rows = re.findall(rf"^{prefix} \*\*(.+?)\*\*[^\S\n]*(.+)$", text, re.M)
    assert [label for label, _ in rows] == list(FIELDS)
    return dict(rows)


def show_skill(tmp_path, name):
    # Prefer the CLI installed alongside pytest over a global installation.
    local_cli = Path(sys.executable).with_name("mf")
    cli = str(local_cli) if local_cli.is_file() else "mf"
    home = tmp_path / "home"
    home.mkdir()
    # Let the CLI discover its role locally, independent of the caller's session.
    env = {"HOME": str(home), "PATH": os.environ["PATH"]}
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    subprocess.run([cli, "install", "claude"], cwd=workspace, env=env, check=True)
    subprocess.run(
        [cli, "workspace", "init", "--name", "demo"],
        cwd=workspace, env=env, check=True,
    )
    project = workspace / "demo"
    project.mkdir()
    subprocess.run([cli, "install", "worker"], cwd=project, env=env, check=True)

    # Resolve the queried skill back to this checkout, even in a fresh clone.
    skills = project / "templates/skills"
    skills.mkdir(parents=True)
    filename = f"{name}.md"
    (skills / filename).symlink_to(ROOT / "templates/skills" / filename)
    result = subprocess.run(
        [cli, "skill", "show", name, "--project-dir", str(project), "--json"],
        cwd=project, env=env, text=True, stdout=subprocess.PIPE, check=True,
    )
    return json.loads(result.stdout)


@pytest.mark.parametrize("name", ["manager", "work-package-plan", "handoff"])
def test_reporting_instructions(name, tmp_path):
    if name == "manager":
        body = (ROOT / "agents/manager.md").read_text(encoding="utf-8")
    else:
        skill = show_skill(tmp_path, name)
        assert Path(skill["path"]).resolve() == ROOT / "templates/skills" / f"{name}.md"
        assert "manager" in skill["meta"]["roles"]
        body = skill["body"]

    brief = section(body, f"## {TITLE}")
    rows = check_fields(brief, "-")
    for term in ("版本", "工作包", "截至时点", "同一时点", "来源", "证据位置"):
        assert term in brief
    for term in ("计划", "实现", "验收", "发布", "复核", "Manager", "任务数只表示工作量"):
        assert term in rows["本轮成果"]
    assert "核实人" in rows["差距"]
    for term in ("原始就绪", "可执行", "规划", "排障"):
        assert term in rows["下一步与责任人"]
    for term in ("选项", "代价", "建议", "不决定的影响", "「无」", "待验证", "核实人"):
        assert term in rows["待用户决定"]
    for term in ("双方出处", "待核对", "Manager 核对", "暂停推荐", "不据此领取、取消或发布"):
        assert term in brief


def test_release_snapshot(manual):
    snapshot, sources = manual.split("> **依据**")
    assert "1.3.7 工作包 B｜2026-12-23 发布时快照" in snapshot
    rows = check_fields(snapshot.split("发布时快照**")[1], ">")
    sources = sources.split("\n\n", 1)[0]
    for row in rows.values():
        references = re.search(r"〔([\d、]+)〕$", row)
        assert references, row
        for number in references[1].split("、"):
            assert f"〔{number}〕" in sources
    for term in ("CHG-0038", "REPORT-1.3.7", "T118", "a9ee677", "v1.3.7"):
        assert term in sources
    for term in (
        "T079、T085 已由 T091 替代", "原始就绪 2，可执行 0",
        "独立复审", "Manager 验收", "随 v1.3.7 发布",
    ):
        assert term in rows["本轮成果"]
    assert "待验证" in rows["差距"]
    assert "Manager" in rows["下一步与责任人"] and "不用领" in rows["下一步与责任人"]
    assert rows["待用户决定"].startswith("无。")


@pytest.mark.parametrize(
    "case, inputs, expected",
    [
        ("缺发布证据", ("保留", "验收", "移去", "正式发布记录", "版本映射"),
         ("已验收，发布待验证", "Manager 核实", "版本")),
        ("替代冲突", ("同一时点", "甲", "T079", "T091", "乙", "另一后继"),
         ("待核对", "甲、乙", "Manager 核对", "暂停推荐", "不据此领取、取消或发布")),
    ],
)
def test_isolated_comparison(manual, case, inputs, expected):
    (line,) = (line for line in manual.splitlines() if line.startswith(f"| {case} |"))
    _, _, evidence, conclusion, _ = line.split("|")
    for term in inputs:
        assert term in evidence
    for term in expected:
        assert term in conclusion


def test_independent_reading_protocol(manual):
    protocol = manual.split("**如何独立试读**")[1]
    for term in (
        "未参与", "新会话", "事先不透露答案", "首次独立准确复述完五项",
        "60 秒", "实际秒数", "证据位置", "复试", "分母为零", "未测",
        "例行打断", "误拒数 / 合法尝试数", "实际返工",
    ):
        assert term in protocol

"""Check the shipped guidance without running the sample operations."""

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def template(name):
    folder = "agents" if name == "designer" else "templates/skills"
    source = (ROOT / folder / f"{name}.md").read_text(encoding="utf-8")
    _, header, body = source.split("---\n", 2)
    meta = yaml.safe_load(header)
    assert meta["name"] == name
    if name != "designer":
        assert "designer" in meta["roles"]
    if name in {"verification", "self-verification"}:
        assert "worker" in meta["roles"]
    return body


def test_designer_hands_off_a_proportionate_choice():
    prompt = template("designer")
    for skill in ("design-intake", "spec-authoring"):
        assert f"skill:{skill}" in prompt
    intake = template("design-intake")
    for body in (prompt, intake):
        for term in (
            "委托",
            "操作",
            "最终客户",
            "环境",
            "数据",
            "后果",
            "只写差异",
            "最低可用",
            "推荐",
            "增强",
            "成本",
            "升级条件",
            "Manager",
            "省略理由",
        ):
            assert term in body
    assert "扩大授权" in intake and "有权人裁决" in intake
    assert "独立复核和用户授权" in intake


@pytest.mark.parametrize(
    "scenario,tiers",
    [
        ("本地 mf", ("固定快照", "两个独立会话", "多宿主")),
        ("外部工单服务", ("合成数据", "分权账号", "灾难恢复")),
    ],
)
def test_each_scenario_has_distinct_investment_levels(scenario, tiers):
    lines = template("design-intake").splitlines()
    (row,) = [line for line in lines if line.startswith(f"| {scenario}")]
    cells = row.strip("|").split("|")[1:]
    for example, cell in zip(tiers, cells, strict=True):
        assert example in cell


def scenario_steps(name):
    body = template("spec-authoring").split(f"### {name}", 1)[1]
    section = body.split("\n### ", 1)[0].split("**共同结束条件**", 1)[0]
    steps = {}
    for item in section.split("\n- **")[1:]:
        label, text = item.split("**", 1)
        steps[label] = text
    assert list(steps) == ["前提", "正常", "误用与恢复", "证据与结束", "取舍"]
    return steps


def test_local_snapshot_and_authorized_recovery_are_separate():
    steps = scenario_steps("本地 mf")
    assert "Worker" in steps["前提"] and "项目负责人" in steps["前提"]
    normal = steps["正常"]
    for command in ("mf status", "mf task next", "mf task plan", "mf state show"):
        assert f"`{command}`" in normal
    assert "原始就绪 2、可执行 0" in normal and "另用普通测试卡" in normal
    recovery = steps["误用与恢复"]
    assert "最多一个有效租约" in recovery and "释放后再试" in recovery
    assert "警告不算误拒" in recovery and "禁止真实推送" in recovery
    assert "越权无变更" in steps["证据与结束"]
    assert "省去公网客户矩阵" in steps["取舍"]


def test_external_walkthrough_requires_isolation_even_in_a_small_demo():
    steps = scenario_steps("外部工单服务")
    assert "运行结果未验证" in steps["前提"] and "不连接真实服务" in steps["前提"]
    assert "企业甲" in steps["正常"] and "企业乙" in steps["正常"]
    recovery = steps["误用与恢复"]
    for term in ("先查原回执", "乙查看甲单", "无权客服", "停止试用", "独立复测"):
        assert term in recovery
    evidence = steps["证据与结束"]
    assert "脱敏回执" in evidence and "无丢单或重单" in evidence and "清理有据" in evidence
    assert "跨客户隔离" in steps["取舍"] and "省去附件检查" in steps["取舍"]


def test_verification_preserves_responsibility_and_trial_denominators():
    own = template("self-verification")
    independent = template("verification")
    for body in (own, independent):
        for term in (
            "实测",
            "推演",
            "未测",
            "未验证",
            "重大新风险",
            "独立复核",
            "Manager 确认结束",
        ):
            assert term in body
    assert "不同 owner" in independent and "新会话" in independent
    for term in (
        "理解耗时",
        "60 秒",
        "例行打断",
        "误拒数 / 合法尝试数",
        "范围外返工",
        "样本数",
        "首次试读达标数 / 首次试读数",
        "分母为零",
        "R4",
        "继续",
        "调整",
        "暂缓",
    ):
        assert term in independent

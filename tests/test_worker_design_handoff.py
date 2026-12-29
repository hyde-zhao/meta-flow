"""Check the decision boundaries in the distributed Worker task-execution skill."""

import re

import pytest

from meta_flow.host_adapter import CURRENT_RULE_VERSION, render_install_artifact


@pytest.mark.parametrize("kind", ["meta-flow", "production"])
@pytest.mark.parametrize("base", [".agents", ".claude"], ids=["codex", "claude-code"])
def test_worker_design_handoff(kind, base):
    artifact = render_install_artifact(CURRENT_RULE_VERSION, "worker", "both", kind, "demo")
    assert artifact.ok, artifact.deny
    document = artifact.file_map()[f"{base}/skills/task-execution/SKILL.md"].text
    steps = document.split("## 步骤\n", 1)[1].split("\n## ", 1)[0]
    (second,) = (line for line in steps.splitlines() if line.startswith("2. "))

    # Ignore examples only at the two illustrated terms, preserving clause boundaries.
    step = re.sub(r"(关键前提失效|内部调整)（如[^（）。]*）", r"\1", second)
    sentences = step.split("。")
    handoff = [
        "若关键前提失效或实现已偏离设计约定",
        "暂停相关接入",
        "将输入、预期、实得、影响和设计条款交 Designer 重评",
    ]
    assert any(sentence.split("，")[:3] == handoff for sentence in sentences)
    assert "独立测试可继续，符合上述约定且结果和错误行为不变的内部调整在授权内自主处理" in sentences

"""skill 文件结构与内容校验（ROLE-R21 / SP-05）。"""

from __future__ import annotations

from pathlib import Path

SKILLS_DIR = Path(__file__).parent.parent / "templates" / "skills"


def _read_skill(name: str) -> str:
    path = SKILLS_DIR / name
    assert path.is_file(), f"skill 文件不存在: {path}"
    return path.read_text(encoding="utf-8")


def test_mfp_new_skill_exists():
    """mfp-new.md skill 文件必须存在。"""
    assert (SKILLS_DIR / "mfp-new.md").is_file()


def test_mfp_new_skill_frontmatter():
    """mfp-new.md 应包含合法 frontmatter（skill/roles/trigger/outputs）。"""
    content = _read_skill("mfp-new.md")
    assert "name: mfp-new" in content
    assert "manager" in content
    assert "trigger:" in content
    assert "outputs:" in content


def test_mfp_new_skill_dedup_steps():
    """mfp-new.md 步骤应包含 dedup 检查与合并/拆分判断。"""
    content = _read_skill("mfp-new.md")
    # 去重检查
    assert "mf improve list --active" in content
    # 合并条件
    assert "合并条件" in content
    # 拆分条件
    assert "拆分条件" in content
    # 不可拆分
    assert "不可拆分" in content


def test_mfp_new_skill_role_r21():
    """mfp-new.md 应引用 ROLE-R21 规则。"""
    content = _read_skill("mfp-new.md")
    assert "ROLE-R21" in content


def test_mfp_new_skill_context_affected():
    """mfp-new.md 应提及 context.affected 覆盖多角色/多文件。"""
    content = _read_skill("mfp-new.md")
    assert "context.affected" in content


def test_mfp_new_skill_antipatterns():
    """mfp-new.md 应包含反模式说明。"""
    content = _read_skill("mfp-new.md")
    assert "反模式" in content


def test_mfp_triage_has_dedup_step():
    """mfp-triage.md 步骤 1 应包含去重检查（ROLE-R21）。"""
    content = _read_skill("mfp-triage.md")
    assert "ROLE-R21" in content
    assert "mf improve list --active" in content


def test_index_contains_mfp_new():
    """INDEX.md 应包含 mfp-new skill 条目。"""
    content = _read_skill("INDEX.md")
    assert "mfp-new" in content
    assert "ROLE-R21" in content or "去重" in content


def test_pipeline_template_skills_synced():
    """R3-P4-T056 A2：任务链模板/一版兼容写入规划与执行技能。"""
    plan = _read_skill("work-package-plan.md")
    assert "--pipeline implement-review" in plan
    assert "--legacy-separate-review" in plan
    assert "默认 `mf task create` 为 `single`" in plan
    execution = _read_skill("work-package-execution.md")
    assert "--stages" in execution and "--stage <Sx>" in execution
    assert "review/verify 阶段只读" in execution
    index = _read_skill("INDEX.md")
    assert "任务链模板（默认 single）" in index

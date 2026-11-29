"""R2-P3-T007：P6/空阶段/发布列车/WIDP 模板与技能文档一致性。

验证 shipped skills（``templates/skills/``）与 R2 规范一致：
- P1–P6、空阶段、P6 关闭；
- 发布列车与分层发布（P3 x.y.0 / P4/P5 x.y.z；发布≠关闭）；
- WIDP（SPM/SP→IT/1 SP=1 IT）、PG 计划确认与 DL 分层设计门；
- release task 发布步骤表与 next_owner。
"""

from __future__ import annotations

import re
from pathlib import Path

from meta_flow import skills

REPO = Path(__file__).resolve().parents[1]
SKILLS = REPO / "templates" / "skills"


def _read(name: str) -> str:
    return (SKILLS / name).read_text(encoding="utf-8")


def _assert_markers(text: str, markers: tuple[str, ...]) -> None:
    missing = [marker for marker in markers if marker not in text]
    assert not missing, f"缺少标记: {missing}"


def test_release_skill_documents_release_train_and_layered_publishing():
    text = _read("release.md")
    _assert_markers(
        text,
        (
            "P3",
            "P4",
            "P5",
            "P6",
            "x.y.0",
            "x.y.z",
            "V.R.patch",
            "release task",
            "next_owner",
            "发布≠关闭",
            "用户授权",
            "maintainer",
            "manager",
        ),
    )
    assert "P6 禁止发布" in text
    assert "安装/升级 smoke" in text


def test_index_documents_phases_widp_and_gates():
    text = _read("INDEX.md")
    _assert_markers(
        text,
        (
            "P1–P6",
            "空阶段",
            "P6 关闭",
            "WIDP",
            "SP → IT",
            "1 SP = 1 IT",
            "PG",
            "DL-0",
            "发布≠关闭",
        ),
    )
    shipped = {
        path.stem for path in SKILLS.glob("*.md") if not path.name.upper().startswith("INDEX")
    }
    listed = set(re.findall(r"^\| ([a-z0-9-]+) \|", text, re.MULTILINE))
    listed.discard("skill")
    assert listed == shipped, f"INDEX 与已交付技能不一致: {listed ^ shipped}"


def test_design_intake_and_spec_authoring_document_widp_and_design_gates():
    design = _read("design-intake.md")
    _assert_markers(
        design,
        (
            "DG-1",
            "DG-2",
            "DL-0",
            "DL-4",
            "design_gates",
            "spec_packages",
            "spec_acceptance",
            "一个 SP 只能属于一个子项目",
        ),
    )
    spec = _read("spec-authoring.md")
    _assert_markers(
        spec,
        (
            "spec_packages",
            "SPM",
            "SP",
            "一个 SP 只能属于一个子项目",
            "无孤儿",
            "accepted",
            "CHG",
            "R3+",
        ),
    )
    assert "P4/P5 设计可选" in spec


def test_work_package_skills_document_sp_it_and_plan_gate():
    plan = _read("work-package-plan.md")
    _assert_markers(
        plan,
        (
            "PG",
            "plan_approval",
            "1 SP = 1 IT",
            "spec_package",
            "P2 为空则 P3 必须为空",
            "release task",
            "P4/P5",
        ),
    )
    execution = _read("work-package-execution.md")
    _assert_markers(
        execution,
        (
            "spec_package",
            "spec-lite",
            "P4/P5",
            "targeted",
            "空阶段",
            "release task",
            "roadmap/version/branch",
        ),
    )


def test_phase_gate_and_handoff_skills_document_close_and_release_handoff():
    decision = _read("decision-point.md")
    _assert_markers(
        decision,
        ("PG", "DL-0", "DL-4", "plan_approval", "design_gates", "empty=true", "D-gate"),
    )
    handoff = _read("handoff.md")
    _assert_markers(
        handoff,
        (
            "step / executor / next_owner / evidence / gate",
            "next_owner",
            "main_handoff",
            "P6",
            "发布≠关闭",
        ),
    )


def test_phase_skills_document_p4_p5_and_next_roadmap_rules():
    req_intake = _read("req-intake.md")
    _assert_markers(req_intake, ("P4", "P5", "下一 R", "mf req add"))
    req_triage = _read("req-triage.md")
    _assert_markers(req_triage, ("P4", "P5", "下一 R", "deferred"))
    mfp = _read("mfp-triage.md")
    _assert_markers(mfp, ("P4", "P5", "下一 R", "deferred", "P5 拒绝"))
    bug = _read("bug-fix.md")
    _assert_markers(bug, ("P5 只接 bug", "r{n}-maint", "发布≠关闭"))
    cross = _read("cross-project-verification.md")
    _assert_markers(cross, ("多个 SP/IT", "一个 SP 只属一个子项目", "P6"))


def test_self_verification_and_verification_cover_history_and_close_gates():
    self_check = _read("self-verification.md")
    _assert_markers(
        self_check, ("targeted", "compatibility", "full", "R0/R1", "hash", "mf doctor docs")
    )
    verification = _read("verification.md")
    _assert_markers(
        verification, ("P6 关闭门", "merge 证据", "main_handoff", "hash", "release task")
    )


def test_shipped_skills_stay_valid_and_one_page():
    paths = sorted(SKILLS.glob("*.md"))
    assert len(paths) >= 8
    for path in paths:
        if path.name.upper().startswith("INDEX"):
            continue
        assert skills.validate_skill(path) == [], f"{path.name} 校验失败"
        body = path.read_text(encoding="utf-8")
        assert len(body) <= 12000, f"{path.name} 超过两页"

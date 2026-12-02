"""R2-P3-T006：WIDP 工具（SP-05）。

覆盖：
- DP front matter ``spec_packages``/SPM 解析与校验（唯一 id、单子项目、WI/模块/SPEC/验收）；
- TASK ``spec_package``：IT 必须引用 accepted SP；未 accepted/未知/跨子项目拒绝；
- SP→IT 派发、1 SP=1 IT 提示、P2 冻结 SPM 与冻结后变更拒绝；
- P2 退出 SP 验收（R2 人工过渡 / R3 工具强制）；
- P2 空 → P3 必须为空；
- 任务数矩阵与负向矩阵。
"""

from __future__ import annotations

import json

import pytest
import yaml

from meta_flow import design, docmodel, req, roadmap, state, task, widp
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.workspace import workspace_init


def _env(tmp_path, monkeypatch, roadmap_id="R3", version="1.3.0"):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    install_root(root)
    workspace_init(root, "Demo", roadmap=roadmap_id, phase="P1", version=version)
    return root, root / "demo-contract"


@pytest.fixture()
def r3_env(tmp_path, monkeypatch):
    return _env(tmp_path, monkeypatch)


@pytest.fixture()
def r2_env(tmp_path, monkeypatch):
    return _env(tmp_path, monkeypatch, roadmap_id="R2", version="1.2.0")


def _sp(
    sp_id="SP-01",
    *,
    subproject="meta-flow",
    modules=("M3",),
    work_items=("REQ-0001",),
    specs=("SPEC-R3-DEMO",),
    acceptance=("A1",),
    status="accepted",
):
    return {
        "id": sp_id,
        "subproject": subproject,
        "modules": list(modules),
        "work_items": list(work_items),
        "specs": list(specs),
        "acceptance": list(acceptance),
        "status": status,
    }


def _dp_meta(roadmap_id="R3", *, spec_packages=None, pipeline="WIDP"):
    meta = {
        "id": f"DP-{roadmap_id}-01",
        "title": "WIDP 设计",
        "type": "design-package",
        "status": "draft",
        "owner": "designer",
        "roadmap": roadmap_id,
        "phase": "P2",
        "requirements": ["REQ-0001"],
        "mfps": [],
        "specs": ["SPEC-R3-DEMO"],
        "subprojects": ["meta-flow"],
        "created_by": "designer",
        "created_at": "2026-11-29",
        "acceptance": None,
    }
    if pipeline is not None:
        meta["pipeline"] = pipeline
    if spec_packages is not None:
        meta["spec_packages"] = list(spec_packages)
    return meta


def _write_dp(contract, roadmap_id, meta):
    path = (
        contract
        / "roadmap"
        / roadmap_id
        / "phases"
        / "P2"
        / "design"
        / f"DP-{roadmap_id}-01.md"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\n"
        + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True)
        + "---\n# WIDP\n",
        encoding="utf-8",
    )
    return path


def _create_accepted_dp(root, contract, roadmap_id, spec_packages, *, manual=False):
    dp = design.create_design(
        root,
        "WIDP 设计",
        requirements=["REQ-0001"],
        specs=["SPEC-R3-DEMO"],
        subprojects=["meta-flow"],
        pipeline="WIDP",
        spec_packages=spec_packages,
        actor_role="designer",
    )
    if manual:
        path, meta = design.find_design(root, dp["id"])
        body = str(meta.pop("_body", ""))
        meta["spec_acceptance"] = {
            "mode": "manual",
            "accepted_by": "manager",
            "accepted_at": "2026-11-29",
        }
        design.update_design_meta(path, meta, body)
    design.accept_design(root, dp["id"], verdict="PASS", actor_role="manager")
    return dp


def _to_p3(root, contract, roadmap_id="R3", *, dp_factory=None):
    req.add_requirement(root, "需求", acceptance=["ok"], roadmap=roadmap_id)
    roadmap.phase_exit(root, approved_by="user")  # P1 -> P2
    roadmap.phase_enter(root, "P2")
    if dp_factory is not None:
        dp_factory(root, contract)
    roadmap.phase_exit(root, approved_by="manager")  # P2 -> P3（SPM 校验）
    roadmap.phase_enter(root, "P3")


def _create_it(root, sp="SP-01", **overrides):
    kwargs = {
        "kind": "implement",
        "delivery": "meta-flow",
        "allowed_paths": ["src/**"],
        "acceptance": [{"id": "A1", "expect": "ok"}],
        "module": "M3",
        "spec_package": sp,
        "effort": "M",
        "estimate": {"vu": 1, "effort_hours": 1, "confidence": "medium"},
        "verify": "pytest -q",
        "actor_role": "manager",
    }
    kwargs.update(overrides)
    return task.create_task(root, "IT", **kwargs)


# ---------------------------------------------------------------- SPM 结构校验


def test_valid_spm_parses_and_validates():
    packages = [
        _sp("SP-01"),
        _sp("SP-02", modules=["M4"], acceptance=["A2"]),
    ]
    meta = _dp_meta(spec_packages=packages)
    assert widp.validate_spec_packages(meta) == []
    assert [item["id"] for item in widp.spec_packages(meta)] == ["SP-01", "SP-02"]


@pytest.mark.parametrize(
    ("meta", "keyword"),
    [
        (_dp_meta(spec_packages=None), "必须提供 spec_packages"),
        (_dp_meta(pipeline="WIDP") | {"spec_packages": []}, "非空列表"),
        (
            _dp_meta(spec_packages=[_sp("SP-01"), _sp("SP-01")]),
            "重复 SP id",
        ),
        (
            _dp_meta(spec_packages=[_sp("SP-01", subproject=["a", "b"])]),
            "一个 SP 只能属于一个子项目",
        ),
        (
            _dp_meta(spec_packages=[_sp("SP-01", work_items=("REQ-9999",))]),
            "未在 DP 声明",
        ),
        (
            _dp_meta(spec_packages=[_sp("SP-01", modules=())]),
            "modules 不能为空",
        ),
        (
            _dp_meta(spec_packages=[_sp("SP-01", specs=())]),
            "specs 不能为空",
        ),
        (
            _dp_meta(spec_packages=[_sp("SP-01", acceptance=())]),
            "acceptance 不能为空",
        ),
        (
            _dp_meta(spec_packages=[_sp("SP-01", status="bogus")]),
            "status 非法",
        ),
        (
            _dp_meta(spec_packages=[_sp("SPX-01")]),
            "id 必须形如 SP-01",
        ),
        (
            _dp_meta(spec_packages=[_sp("SP-01")]) | {"spec_packages": "bad"},
            "非空列表",
        ),
    ],
)
def test_spm_negative_matrix(meta, keyword):
    """负向矩阵：SPM 结构/映射非法必须给出可判定错误。"""
    errors = widp.validate_spec_packages(meta)
    assert errors
    assert any(keyword in error for error in errors)


def test_dp_create_and_accept_validate_spm(tmp_path, monkeypatch):
    root, contract = _env(tmp_path, monkeypatch)
    state_data = state.read_current(contract)
    state_data.update({"phase": "P2", "phase_status": "active"})
    state.write_current(contract, state_data)

    dp = design.create_design(
        root,
        "WIDP 设计",
        requirements=["REQ-0001"],
        specs=["SPEC-R3-DEMO"],
        subprojects=["meta-flow"],
        pipeline="WIDP",
        spec_packages=[_sp("SP-01", status="accepted")],
        actor_role="designer",
    )
    assert dp["pipeline"] == "WIDP"
    accepted = design.accept_design(
        root, dp["id"], verdict="PASS", spec_status={"SP-01": "accepted"}
    )
    assert accepted["status"] == "accepted"
    path, meta = design.find_design(root, dp["id"])
    assert widp.spec_packages(meta)[0]["status"] == "accepted"

    with pytest.raises(design.DesignError):
        design.create_design(
            root,
            "坏 SPM",
            requirements=["REQ-0001"],
            specs=["SPEC-R3-DEMO"],
            subprojects=["meta-flow"],
            pipeline="WIDP",
            spec_packages=[_sp("SP-01", subproject=["a", "b"])],
            actor_role="designer",
        )


# ------------------------------------------------------------ SP→IT 派发校验


def test_it_requires_accepted_sp_and_freezes_spm(r3_env):
    root, contract = r3_env
    _to_p3(
        root,
        contract,
        dp_factory=lambda r, c: _create_accepted_dp(
            r,
            c,
            "R3",
            [
                _sp("SP-01"),
                _sp("SP-03", subproject="other"),
            ],
        ),
    )
    frozen = widp.load_frozen_spm(contract, "R3")
    assert frozen is not None
    assert {item["id"] for item in frozen["spec_packages"]} == {"SP-01", "SP-03"}

    created = _create_it(root, "SP-01")
    assert created["status"] == "ready"
    _, data = task.load_task(root, created["task"])
    assert data["spec_package"] == "SP-01"
    assert task.validate_task(root, created["task"])["ok"] is True

    # 未知 SP 拒绝
    with pytest.raises(task.TaskError, match="未找到 accepted SP"):
        _create_it(root, "SP-99")
    # 跨子项目 SP 拒绝
    with pytest.raises(task.TaskError, match="与任务 delivery=meta-flow 不一致"):
        _create_it(root, "SP-03")
    # R3+ 新 IT 缺 spec_package 拒绝
    with pytest.raises(task.TaskError, match="IT 必须引用 accepted SP"):
        _create_it(root, None)
    # release task 独立计数，不要求 spec_package
    release = _create_it(
        root,
        None,
        release_version="1.3.0",
        release_steps=[
            {
                "step": "freeze",
                "executor": "manager",
                "next_owner": "maintainer",
                "evidence": "RELEASE manifest",
                "gate": "用户发布授权",
            }
        ],
        evidence=["evidence/release.txt"],
    )
    assert release["task"].startswith("R3-P3-")


def test_it_requires_accepted_sp_r2_manual(r2_env):
    """R2 过渡：DP 人工 accepted 放行 P2，但未 accepted SP 仍不得派发 IT。"""
    root, contract = r2_env
    req.add_requirement(root, "需求", acceptance=["ok"], roadmap="R2")
    roadmap.phase_exit(root, approved_by="user")
    roadmap.phase_enter(root, "P2")
    _create_accepted_dp(
        root,
        contract,
        "R2",
        [_sp("SP-01"), _sp("SP-02", status="draft")],
        manual=True,
    )
    result = roadmap.phase_exit(root, approved_by="manager")
    assert result["spm_warnings"]
    roadmap.phase_enter(root, "P3")
    created = _create_it(root, "SP-01")
    assert created["status"] == "ready"
    with pytest.raises(task.TaskError, match="未 accepted SP 不得派发"):
        _create_it(root, "SP-02")


def test_same_sp_reuse_warns_but_allows(r3_env):
    root, contract = r3_env
    _to_p3(
        root,
        contract,
        dp_factory=lambda r, c: _create_accepted_dp(r, c, "R3", [_sp("SP-01")]),
    )
    first = _create_it(root, "SP-01")
    second = _create_it(root, "SP-01")
    _, data = task.load_task(root, second["task"])
    warnings = "\n".join(data.get("spec_package_warnings") or [])
    assert "1 SP = 1 IT" in warnings
    assert first["task"] in warnings


def test_spm_frozen_change_requires_chg(r3_env):
    root, contract = r3_env
    _to_p3(
        root,
        contract,
        dp_factory=lambda r, c: _create_accepted_dp(r, c, "R3", [_sp("SP-01")]),
    )
    # P2 冻结后新增 SP 未走 CHG → 拒绝
    path, meta = design.find_design(root, "DP-R3-01")
    body = str(meta.pop("_body", ""))
    meta["spec_packages"].append(_sp("SP-09"))
    design.update_design_meta(path, meta, body)
    with pytest.raises(task.TaskError, match="冻结后新增"):
        _create_it(root, "SP-09")

    # P2 冻结后变更 SP 范围 → 拒绝
    path, meta = design.find_design(root, "DP-R3-01")
    body = str(meta.pop("_body", ""))
    meta["spec_packages"][0]["modules"] = ["M9"]
    design.update_design_meta(path, meta, body)
    with pytest.raises(task.TaskError, match="冻结后变更范围"):
        _create_it(root, "SP-01")


def test_task_validate_flags_unaccepted_sp(r3_env):
    root, contract = r3_env
    _to_p3(
        root,
        contract,
        dp_factory=lambda r, c: _create_accepted_dp(r, c, "R3", [_sp("SP-01")]),
    )
    created = _create_it(root, "SP-01")
    bundle = contract / "roadmap" / "R3" / "phases" / "P3" / "tasks" / "T001"
    task_path = bundle / "TASK.yaml"
    data = yaml.safe_load(task_path.read_text(encoding="utf-8"))
    data["spec_package"] = "SP-99"
    task_path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    result = task.validate_task(root, created["task"])
    assert result["ok"] is False
    assert any("未找到 accepted SP" in error for error in result["errors"])


# --------------------------------------------------------------- P2 退出校验


def test_p2_exit_requires_all_sp_accepted_r3(r3_env):
    root, contract = r3_env
    req.add_requirement(root, "需求", acceptance=["ok"], roadmap="R3")
    roadmap.phase_exit(root, approved_by="user")
    roadmap.phase_enter(root, "P2")
    _create_accepted_dp(root, contract, "R3", [_sp("SP-01", status="draft")])
    with pytest.raises(roadmap.RoadmapError, match="全部 SP accepted"):
        roadmap.phase_exit(root, approved_by="manager")
    assert widp.load_frozen_spm(contract, "R3") is None


def test_p2_exit_r2_manual_transition(r2_env):
    root, contract = r2_env
    req.add_requirement(root, "需求", acceptance=["ok"], roadmap="R2")
    roadmap.phase_exit(root, approved_by="user")
    roadmap.phase_enter(root, "P2")
    _create_accepted_dp(
        root,
        contract,
        "R2",
        [_sp("SP-01", status="draft", specs=("SPEC-R3-DEMO",))],
        manual=True,
    )
    # R2 过渡：manager 人工 accepted 记录存在 → 放行并记录 warning
    result = roadmap.phase_exit(root, approved_by="manager")
    assert result["next"] == "P3"
    assert result["spm_warnings"]
    assert "R2 过渡" in result["spm_warnings"][0]
    assert result["spm_freeze"] is not None
    gate = state.read_current(contract)["last_phase_gate"]
    assert gate["spm_warnings"]
    assert gate["spm_freeze"].endswith("SPM.yaml")


def test_p2_exit_rejects_rejected_sp(r2_env):
    root, contract = r2_env
    req.add_requirement(root, "需求", acceptance=["ok"], roadmap="R2")
    roadmap.phase_exit(root, approved_by="user")
    roadmap.phase_enter(root, "P2")
    _create_accepted_dp(
        root,
        contract,
        "R2",
        [_sp("SP-01", status="rejected")],
        manual=True,
    )
    with pytest.raises(roadmap.RoadmapError, match="rejected SP"):
        roadmap.phase_exit(root, approved_by="manager")


def test_p2_exit_r2_without_manual_record_blocks(r2_env):
    root, contract = r2_env
    req.add_requirement(root, "需求", acceptance=["ok"], roadmap="R2")
    roadmap.phase_exit(root, approved_by="user")
    roadmap.phase_enter(root, "P2")
    _create_accepted_dp(root, contract, "R2", [_sp("SP-01", status="draft")])
    with pytest.raises(roadmap.RoadmapError, match="spec_acceptance"):
        roadmap.phase_exit(root, approved_by="manager")


# ------------------------------------------------------- P2 空 → P3 必须为空


def test_p2_empty_forces_p3_empty(r2_env):
    root, contract = r2_env
    req.add_requirement(root, "需求", acceptance=["ok"], roadmap="R2")
    roadmap.phase_exit(root, approved_by="user")
    roadmap.phase_enter(root, "P2", empty=True)
    roadmap.phase_exit(root, empty=True)
    with pytest.raises(roadmap.RoadmapError, match="P3 必须为空"):
        roadmap.phase_enter(root, "P3")
    entered = roadmap.phase_enter(root, "P3", empty=True)
    assert entered["empty"] is True
    with pytest.raises(task.TaskError, match="空阶段"):
        _create_it(root, "SP-01")
    exited = roadmap.phase_exit(root, empty=True)
    assert exited["next"] == "P4"


def test_p2_empty_p3_consistency_detected_by_doctor(r2_env):
    root, contract = r2_env
    req.add_requirement(root, "需求", acceptance=["ok"], roadmap="R2")
    roadmap.phase_exit(root, approved_by="user")
    roadmap.phase_enter(root, "P2", empty=True)
    roadmap.phase_exit(root, empty=True)
    roadmap.phase_enter(root, "P3", empty=True)
    # 绕过 CLI 直接写任务卡：docmodel/WIDP 检查必须发现不一致
    bundle = contract / "roadmap" / "R2" / "phases" / "P3" / "tasks" / "T001"
    bundle.mkdir(parents=True)
    (bundle / "TASK.yaml").write_text(
        yaml.safe_dump(
            {"id": "R2-P3-T001", "kind": "implement", "status": "draft"},
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    issues = docmodel.check(contract, roadmap="R2")
    assert any("P2 为空阶段，P3 不得建任务" in issue for issue in issues)


# ------------------------------------------------------------------ 矩阵测试


def test_task_count_matrix():
    assert widp.expected_task_count(1) == {
        "spec_packages": 1,
        "it_tasks": 1,
        "design_tasks": 0,
        "release_tasks": 1,
        "total": 2,
    }
    assert widp.expected_task_count(3, design_tasks=1)["total"] == 5
    for scenario in widp.TASK_COUNT_MATRIX:
        counts = widp.expected_task_count(
            scenario["spec_packages"],
            design_tasks=scenario["design_tasks"],
            release_tasks=scenario["release_tasks"],
        )
        assert counts["total"] == scenario["total"]
    # DP-R2-01 §16.5 的区间：P4 多模块 3–5；2 子项目 3+；R 级 N+2
    assert 3 <= widp.expected_task_count(2)["total"] <= 5
    assert widp.expected_task_count(4, design_tasks=1)["total"] == 6
    with pytest.raises(ValueError):
        widp.expected_task_count(-1)


# ------------------------------------------------------------------ CLI 覆盖


def test_cli_task_create_with_spec_package(r3_env, monkeypatch, capsys):
    root, contract = r3_env
    _to_p3(
        root,
        contract,
        dp_factory=lambda r, c: _create_accepted_dp(r, c, "R3", [_sp("SP-01")]),
    )
    from meta_flow.cli import main

    monkeypatch.setenv("MF_ROLE", "manager")
    capsys.readouterr()
    assert (
        main(
            [
                "task",
                "create",
                "--project-dir",
                str(root),
                "--title",
                "CLI IT",
                "--kind",
                "implement",
                "--delivery",
                "meta-flow",
                "--allowed-path",
                "src/**",
                "--acceptance",
                "ok",
                "--module",
                "M3",
                "--spec-package",
                "SP-01",
                "--verify",
                "pytest -q",
                "--estimate",
                "{vu: 1, effort_hours: 1, confidence: medium}",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "R3-P3-T001" in out

    # 未 accepted SP 经 CLI 必须非 0
    capsys.readouterr()
    assert (
        main(
            [
                "task",
                "create",
                "--project-dir",
                str(root),
                "--title",
                "坏 IT",
                "--kind",
                "implement",
                "--delivery",
                "meta-flow",
                "--allowed-path",
                "src/**",
                "--acceptance",
                "ok",
                "--spec-package",
                "SP-99",
            ]
        )
        != 0
    )

    capsys.readouterr()
    assert main(["task", "validate", "R3-P3-T001", "--project-dir", str(root), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True

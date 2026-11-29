"""R2-P3-T001：P1–P6 生命周期、空阶段、flow_profile 退场与模板 P6。"""

from __future__ import annotations

import json

import pytest
import yaml

from meta_flow import docmodel, req, roadmap, state, templates
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.workspace import workspace_init


def _env(tmp_path, monkeypatch, roadmap_id="R2", version="1.2.0"):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    install_root(root)
    workspace_init(root, "Demo", roadmap=roadmap_id, phase="P1", version=version)
    return root, root / "demo-contract"


@pytest.fixture()
def r2_env(tmp_path, monkeypatch):
    return _env(tmp_path, monkeypatch)


@pytest.fixture()
def r1_env(tmp_path, monkeypatch):
    return _env(tmp_path, monkeypatch, roadmap_id="R1", version="1.1.0")


def _set_phase(contract, phase, *, status="active", empty=False):
    current = state.read_current(contract)
    current.update(
        {"phase": phase, "phase_status": status, "phase_empty": empty}
    )
    state.write_current(contract, current)


def _write_design_doc(contract):
    path = contract / "specs" / "SPEC-DEMO.md"
    path.write_text("# SPEC DEMO\n", encoding="utf-8")
    return path


def _write_task(contract, roadmap_id, phase, task_id="T001"):
    bundle = contract / "roadmap" / roadmap_id / "phases" / phase / "tasks" / task_id
    bundle.mkdir(parents=True, exist_ok=True)
    (bundle / "TASK.yaml").write_text(
        yaml.safe_dump(
            {"id": f"{roadmap_id}-{phase}-{task_id}", "status": "draft"},
            sort_keys=False,
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    return bundle


def test_phase_set_and_roadmap_plan_for_r2(r1_env):
    root, contract = r1_env
    assert roadmap.PHASES == ("P1", "P2", "P3", "P4", "P5", "P6")
    assert roadmap.LEGACY_PHASES == ("P1", "P2", "P3", "P4", "P5")
    assert state.VALID_PHASES == roadmap.PHASES

    result = roadmap.plan(
        root,
        "R2",
        title="R2",
        version_target="1.2.0",
        goal="R2",
    )
    assert result["created"] is True
    data = yaml.safe_load(
        (contract / "roadmap" / "ROADMAP.yaml").read_text(encoding="utf-8")
    )
    assert data["schema"] == 2
    entry = next(item for item in data["roadmaps"] if item["id"] == "R2")
    assert entry["lifecycle"] == "p1-p6"
    for phase in ("P1", "P2", "P3", "P4", "P5", "P6"):
        assert (contract / "roadmap" / "R2" / "phases" / phase).is_dir()
    version = yaml.safe_load(
        (contract / "roadmap" / "R2" / "VERSION.yaml").read_text(encoding="utf-8")
    )
    assert version["schema"] == 2
    assert version["version_target"] == "1.2.0"


def test_fixed_order_empty_phases_and_p6(r2_env):
    root, contract = r2_env
    req.add_requirement(root, "R2 需求", acceptance=["ok"], roadmap="R2")

    with pytest.raises(roadmap.RoadmapError):
        roadmap.phase_enter(root, "P2")  # P1 未退出
    with pytest.raises(roadmap.RoadmapError):
        roadmap.phase_enter(root, "P6", empty=True)  # P6 不可为空
    with pytest.raises(roadmap.RoadmapError):
        roadmap.phase_exit(root, empty=True)  # P1 非空进入，不能用 --empty

    exited = roadmap.phase_exit(root, approved_by="user")
    assert exited["phase"] == "P1"
    assert exited["next"] == "P2"
    assert exited["empty"] is False

    roadmap.phase_enter(root, "P2")
    with pytest.raises(roadmap.RoadmapError):
        roadmap.phase_exit(root)  # P2 需要门禁
    _write_design_doc(contract)
    assert roadmap.phase_exit(root, approved_by="manager")["next"] == "P3"

    roadmap.phase_enter(root, "P3")
    with pytest.raises(roadmap.RoadmapError):
        roadmap.phase_exit(root)  # P3 首发发布门需要用户授权
    assert roadmap.phase_exit(root, approved_by="user")["next"] == "P4"
    gate = state.read_current(contract)["last_phase_gate"]
    assert gate["phase"] == "P3"
    assert gate["release_authorization"] == "1.2.0"
    assert gate["release_kind"] == "first"

    # P4 空阶段：enter 不写 PLAN；exit 免 REPORT/HANDOFF，P4 空退出按 manager D2
    plan = contract / "roadmap" / "R2" / "phases" / "P4" / "PLAN.md"
    plan.unlink(missing_ok=True)
    entered = roadmap.phase_enter(root, "P4", empty=True)
    assert entered["empty"] is True and entered["plan"] is None
    assert not plan.exists()
    exited = roadmap.phase_exit(root, empty=True)
    assert exited["empty"] is True
    assert exited["next"] == "P5"
    assert exited["report"] is None and exited["handoff"] is None
    assert not (contract / "roadmap" / "R2" / "phases" / "P4" / "REPORT.md").exists()
    assert not (
        contract / "roadmap" / "R2" / "phases" / "P4" / "HANDOFF-TO-P5.md"
    ).exists()

    roadmap.phase_enter(root, "P5", empty=True)
    assert roadmap.phase_exit(root, empty=True)["next"] == "P6"

    roadmap.phase_enter(root, "P6")
    assert state.read_current(contract)["phase_empty"] is False
    # R2-P3-T003：P6 退出执行关闭清单（REQ 必须收口）
    req.update_requirement(root, "REQ-0001", status="verified")
    with pytest.raises(roadmap.RoadmapError):
        roadmap.phase_exit(root, empty=True)  # P6 非空阶段不能用 --empty
    exited = roadmap.phase_exit(root, approved_by="user")
    assert exited["next"] is None
    current = state.read_current(contract)
    assert current["phase"] == "P6"
    assert current["phase_status"] == "exited"
    assert current["next_action"]["type"] == "close_roadmap"

    view = roadmap.phase_view(root)
    assert view["lifecycle"] == "p1-p6"
    assert view["version_target"] == "1.2.0"
    assert view["flow_profile"] is None
    rows = {item["phase"]: item for item in view["phases"]}
    assert list(rows) == ["P1", "P2", "P3", "P4", "P5", "P6"]
    assert rows["P4"]["empty"] is True and rows["P5"]["empty"] is True
    assert rows["P6"]["status"] == "exited"
    history = state.read_current(contract)["phase_history"]
    assert any(
        item["phase"] == "P4" and item["status"] == "exited" and item["empty"]
        for item in history
    )


def test_empty_phase_rejects_tasks_and_review_skipped(r2_env):
    root, contract = r2_env
    _set_phase(contract, "P4", empty=True)
    bundle = _write_task(contract, "R2", "P4")
    with pytest.raises(roadmap.RoadmapError):
        roadmap.phase_exit(root, empty=True)
    bundle.joinpath("TASK.yaml").unlink()
    review = roadmap.phase_review(root)
    assert review["skipped"] is True
    assert not (contract / "roadmap" / "R2" / "phases" / "P4" / "REPORT.md").exists()

    _set_phase(contract, "P4", empty=False)
    with pytest.raises(roadmap.RoadmapError):
        roadmap.phase_exit(root, empty=True)  # 非空阶段不得 --empty


def test_flow_profile_retired_for_r2(r2_env):
    root, contract = r2_env
    meta = roadmap.phase_plan(contract, "R2")
    assert meta["lifecycle"] == "p1-p6"
    assert meta["flow_profile"] is None
    assert set(meta["phase_plan"]) == set(roadmap.PHASES)
    assert all(entry["mode"] == "required" for entry in meta["phase_plan"].values())
    assert not meta["phase_plan"].get("merged_into")

    with pytest.raises(roadmap.RoadmapError, match="flow_profile 已取消"):
        roadmap.classify(
            root, "R2", flow="large", decided_by="user", reason="x", tty=True
        )
    sizing = roadmap.sizing(root, "R2")
    assert sizing["lifecycle"] == "p1-p6"
    assert sizing["flow_profile"] is None
    assert "classify" not in sizing["note"]

    version_path = contract / "roadmap" / "R2" / "VERSION.yaml"
    version_path.write_text(
        yaml.safe_dump(
            {
                "schema": 2,
                "roadmap": "R2",
                "version_target": "1.2.0",
                "flow_profile": "large",
                "phase_plan": {"P2": {"mode": "merged_into", "target": "P1"}},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    issues = docmodel.check(contract)
    assert any("flow_profile 已退场" in issue for issue in issues)
    assert any("phase_plan 已退场" in issue for issue in issues)

    version_path.write_text(
        yaml.safe_dump(
            {"schema": 2, "roadmap": "R2", "version_target": "1.2.0"},
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    issues = docmodel.check(contract)
    assert not any("flow_profile 已退场" in issue for issue in issues)
    assert not any("phase_plan 已退场" in issue for issue in issues)


def test_legacy_r1_profile_read_only(r1_env):
    root, contract = r1_env
    meta = roadmap.phase_plan(contract, "R1")
    assert meta["lifecycle"] == "legacy"
    assert set(meta["phase_plan"]) == set(roadmap.LEGACY_PHASES)
    assert "P6" not in meta["phase_plan"]
    view = roadmap.phase_view(root)
    assert view["lifecycle"] == "legacy"
    assert [item["phase"] for item in view["phases"]] == list(roadmap.LEGACY_PHASES)
    data = roadmap.classify(
        root, "R1", flow="program", decided_by="user", reason="legacy", tty=True
    )
    assert data["flow_profile"] == "program"
    assert data["phase_plan"]["P2"]["mode"] == "merged_into"


def test_templates_cover_p6():
    assert "P6 关闭" in templates.ARTIFACT_TEMPLATES["ROADMAP-PLAN.md"]
    plan = templates.ARTIFACT_TEMPLATES["PHASE-PLAN.md"]
    assert "P6 关闭固定工作清单" in plan
    assert "--empty" in plan
    report = templates.ARTIFACT_TEMPLATES["PHASE-REPORT.md"]
    assert "P6 关闭清单核对" in report
    assert "P6 关闭" in templates.PROJECT_PLAN


def test_cli_phase_show_and_classify_retired(r2_env, monkeypatch, capsys):
    from meta_flow.cli import main

    root, _ = r2_env
    monkeypatch.setenv("MF_ROLE", "manager")
    capsys.readouterr()
    assert main(["phase", "show", "--project-dir", str(root), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["lifecycle"] == "p1-p6"
    assert data["version_target"] == "1.2.0"
    assert [item["phase"] for item in data["phases"]] == list(roadmap.PHASES)

    assert main(["roadmap", "sizing", "R2", "--project-dir", str(root), "--json"]) == 0
    sizing = json.loads(capsys.readouterr().out)
    assert sizing["flow_profile"] is None

    code = main(
        [
            "roadmap",
            "classify",
            "R2",
            "--project-dir",
            str(root),
            "--flow",
            "large",
            "--reason",
            "legacy profile",
        ]
    )
    assert code != 0
    capsys.readouterr()
    assert main(["phase", "enter", "P2", "--project-dir", str(root)]) != 0

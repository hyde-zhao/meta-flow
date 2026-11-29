"""MFP-0067：active-empty 可转非空；新路标 P1 默认非空；负向矩阵与审计。"""

from __future__ import annotations

import json

import pytest
import yaml

from meta_flow import req, roadmap, state, task
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.workspace import doctor_warnings, workspace_init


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


def _set_phase(contract, phase, *, status="active", empty=False):
    current = state.read_current(contract)
    current.update({"phase": phase, "phase_status": status, "phase_empty": empty})
    state.write_current(contract, current)


def _advance_to_p4(root, contract):
    req.add_requirement(root, "R2 需求", acceptance=["ok"], roadmap="R2")
    roadmap.phase_exit(root, approved_by="user")
    roadmap.phase_enter(root, "P2")
    (contract / "specs" / "SPEC-MFP-0067.md").write_text("# SPEC\n", encoding="utf-8")
    roadmap.phase_exit(root, approved_by="manager")
    roadmap.phase_enter(root, "P3")
    roadmap.phase_exit(root, approved_by="user")


def _acceptance():
    return [{"id": "A1", "method": "artifact", "expect": "完成"}]


def _ledger_events(contract):
    lines = (contract / "state" / "ledger.ndjson").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def test_active_empty_converts_to_non_empty_and_unlocks_tasks(r2_env):
    root, contract = r2_env
    _advance_to_p4(root, contract)
    entered = roadmap.phase_enter(root, "P4", empty=True)
    assert entered["empty"] is True

    plan = contract / "roadmap" / "R2" / "phases" / "P4" / "PLAN.md"
    plan.write_text("# P4 增量计划（用户已批准）\n", encoding="utf-8")

    # A2：空阶段仍未转换时建任务/写 PLAN 仍按空阶段处理（任务拒绝）。
    with pytest.raises(task.TaskError, match="空阶段"):
        task.create_task(
            root, "增量任务", kind="document", risk="low", acceptance=_acceptance()
        )

    # A1：enter 不带 --empty 即空转非空，reason 入 ledger/history。
    converted = roadmap.phase_enter(
        root, "P4", reason="用户批准 WIDP 交付件模板补全增量"
    )
    assert converted["converted"] is True
    assert converted["previous_empty"] is True
    assert converted["empty"] is False
    assert converted["reason"] == "用户批准 WIDP 交付件模板补全增量"

    current = state.read_current(contract)
    assert current["phase"] == "P4"
    assert current["phase_status"] == "active"
    assert current["phase_empty"] is False
    history = current["phase_history"]
    assert any(
        item.get("phase") == "P4"
        and item.get("transition") == "empty->non_empty"
        and item.get("reason") == converted["reason"]
        for item in history
    )
    events = [item for item in _ledger_events(contract) if item.get("event") == "phase.enter"]
    assert events[-1]["phase"] == "P4"
    assert events[-1]["empty"] is False
    assert events[-1]["previous_empty"] is True
    assert events[-1]["transition"] == "empty->non_empty"
    assert events[-1]["reason"] == converted["reason"]
    assert plan.is_file()  # 不删除用户已批准的计划

    # A2：转换后 PLAN/任务合法。
    created = task.create_task(
        root, "增量任务", kind="document", risk="low", acceptance=_acceptance()
    )
    assert created["task"].endswith("-P4-T001")

    # A4：重复转换幂等（no-op，不追加事件）。
    before = len(_ledger_events(contract))
    again = roadmap.phase_enter(root, "P4", reason="重复执行")
    assert again["converted"] is False and again["empty"] is False
    assert len(_ledger_events(contract)) == before

    # A5：phase show 可见转换事件；非空后不再告警 PLAN。
    view = roadmap.phase_view(root)
    assert view["current_empty"] is False
    assert not view["warnings"]
    assert any(
        event.get("transition") == "empty->non_empty" for event in view["events"]
    )

    # A4：state rebuild 后 phase_empty 保持一致。
    state.rebuild(contract)
    assert state.read_current(contract)["phase_empty"] is False


def test_empty_phase_plan_and_task_doctor_warnings(r2_env):
    root, contract = r2_env
    _set_phase(contract, "P4", empty=True)
    plan = contract / "roadmap" / "R2" / "phases" / "P4" / "PLAN.md"
    plan.write_text("# 误写计划\n", encoding="utf-8")
    bundle = contract / "roadmap" / "R2" / "phases" / "P4" / "tasks" / "T001"
    bundle.mkdir(parents=True, exist_ok=True)
    (bundle / "TASK.yaml").write_text(
        yaml.safe_dump({"id": "R2-P4-T001", "status": "draft"}, sort_keys=False),
        encoding="utf-8",
    )

    view = roadmap.phase_view(root)
    assert any("为空阶段但存在 PLAN.md" in item for item in view["warnings"])
    assert any("为空阶段但存在 1 个任务" in item for item in view["warnings"])

    warnings = doctor_warnings(root)
    assert any("为空阶段但存在 PLAN.md" in item for item in warnings)
    assert any("为空阶段但存在 1 个任务" in item for item in warnings)


def test_new_roadmap_activation_p1_is_non_empty(r2_env):
    root, contract = r2_env
    # 旧路标停在 active-empty，新路标不得继承该标志。
    _set_phase(contract, "P4", empty=True)

    result = roadmap.plan(
        root,
        "R3",
        title="R3",
        version_target="1.3.0",
        goal="R3",
        activate=True,
    )
    assert result["activated"] is True
    current = state.read_current(contract)
    assert current["roadmap"] == "R3"
    assert current["phase"] == "P1"
    assert current["phase_status"] == "active"
    assert current["phase_empty"] is False
    assert "last_phase_gate" not in current
    assert [item["roadmap"] for item in current["phase_history"]] == ["R3"]

    # A7：新路标 P1 默认可建任务。
    created = task.create_task(
        root, "R3 需求任务", kind="document", risk="low", acceptance=_acceptance()
    )
    assert created["task"].startswith("R3-P1-")

    # 负向：非空 P1 不能显式改成空阶段。
    with pytest.raises(roadmap.RoadmapError, match="不能改为空阶段"):
        roadmap.phase_enter(root, "P1", empty=True)

    # 多 roadmap：R2 的历史/状态不影响 R3 的阶段视图。
    view = roadmap.phase_view(root)
    assert view["roadmap"] == "R3"
    assert view["current"] == "P1"
    rows = {item["phase"]: item for item in view["phases"]}
    assert rows["P2"]["status"] == "pending"


def test_negative_matrix_exited_force_and_other_roadmaps(r2_env):
    root, contract = r2_env
    _advance_to_p4(root, contract)
    roadmap.phase_enter(root, "P4", empty=True)

    # --force 退出仍按空阶段处理，不会顺手转非空。
    exited = roadmap.phase_exit(root, force=True)
    assert exited["empty"] is True
    assert exited["next"] == "P5"
    current = state.read_current(contract)
    assert current["phase"] == "P4"
    assert current["phase_status"] == "exited"
    assert current["phase_empty"] is True

    # 已 exited 阶段不可重入（显式 --non-empty 同样不绕过）。
    with pytest.raises(roadmap.RoadmapError, match="不能重复进入"):
        roadmap.phase_enter(root, "P4")
    with pytest.raises(roadmap.RoadmapError, match="不能重复进入"):
        roadmap.phase_enter(root, "P4", reason="试图重入")

    # P3 已 passed，不可重入。
    with pytest.raises(roadmap.RoadmapError, match="不能进入 P3"):
        roadmap.phase_enter(root, "P3")

    # 空阶段不能直接建任务（转换前）。
    roadmap.phase_enter(root, "P5", empty=True)
    with pytest.raises(task.TaskError, match="空阶段"):
        task.create_task(
            root, "P5 任务", kind="document", risk="low", acceptance=_acceptance()
        )
    exit_p5 = roadmap.phase_exit(root, empty=True)
    assert exit_p5["empty"] is True and exit_p5["next"] == "P6"

    # P6 不可为空。
    with pytest.raises(roadmap.RoadmapError, match="P6"):
        roadmap.phase_enter(root, "P6", empty=True)


def test_cli_phase_enter_conversion_and_show(r2_env, monkeypatch, capsys):
    from meta_flow.cli import main

    root, _ = r2_env
    _set_phase(root / "demo-contract", "P4", empty=True)
    monkeypatch.setenv("MF_ROLE", "manager")
    capsys.readouterr()

    assert (
        main(
            [
                "phase",
                "enter",
                "P4",
                "--project-dir",
                str(root),
                "--non-empty",
                "--reason",
                "用户批准增量",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "空阶段 -> 非空" in out
    assert "用户批准增量" in out

    assert main(["phase", "show", "--project-dir", str(root), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["current_empty"] is False
    assert any(
        event.get("transition") == "empty->non_empty" for event in data["events"]
    )

    # --empty 与 --non-empty 互斥。
    with pytest.raises(SystemExit):
        main(["phase", "enter", "P4", "--project-dir", str(root), "--empty", "--non-empty"])

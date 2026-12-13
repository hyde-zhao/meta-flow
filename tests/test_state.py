"""state 投影与 rejected rework 语义测试（R3-P4-T074 / DP-R3-P4-1.3.5 §3.2）。"""

from __future__ import annotations

import json

import pytest
import yaml

from meta_flow import state
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.workspace import workspace_init


@pytest.fixture()
def state_env(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    install_root(root)
    workspace_init(root, "Demo")
    return {"root": root, "contract": root / "demo-contract"}


def _write_task(
    contract,
    task_id,
    status,
    *,
    kind="implement",
    review_id=None,
    review_verdict=None,
    rework=None,
):
    """最小 TASK.yaml 夹具：state 只消费状态/评审关联等机器字段。"""
    bundle = (
        contract
        / "roadmap" / "R1" / "phases" / "P1" / "tasks" / f"T{task_id[-3:]}"
    )
    bundle.mkdir(parents=True, exist_ok=True)
    next_owner = (
        "manager" if status in {"accepted", "submitted", "draft"} else "worker"
    )
    data = {
        "id": task_id,
        "title": f"任务 {task_id}",
        "kind": kind,
        "status": status,
        "owner_role": "worker",
        "executor_role": "worker",
        "next_owner": next_owner,
        "roadmap": "R1",
        "phase": "P1",
        "delivery": None,
        "allowed_paths": ["src/**"],
        "allowed_paths_base": None,
        "acceptance": [{"id": "A1", "method": "artifact", "expect": "完成"}],
        "reviewed_by_task": review_id,
        "review_verdict": review_verdict,
    }
    if kind == "review":
        data["reviews"] = review_id
        data["review_verdict"] = review_verdict
    if rework is not None:
        data["rework"] = rework
    (bundle / "TASK.yaml").write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    return bundle


def _write_review(contract, review_id, target_id, verdict="NEEDS_REWORK"):
    """accepted review 卡 + 最新 verdict：state.review_needs_rework 的口径。"""
    bundle = _write_task(
        contract,
        review_id,
        "accepted",
        kind="review",
        review_id=target_id,
        review_verdict=verdict,
    )
    (bundle / "review.md").write_text(
        f"# review\nverdict: {verdict}\n", encoding="utf-8"
    )
    (bundle / "review-handoff.md").write_text(
        f"# review handoff\nverdict: {verdict}\n", encoding="utf-8"
    )
    return bundle


def _ledger_events(contract):
    path = contract / "state" / "ledger.ndjson"
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_s1_s3_rejected_accepted_cancelled_excluded_from_rework_projection(state_env):
    """S1/S3：rejected/accepted/cancelled 不进入 rework_tasks/next_action。"""
    contract = state_env["contract"]
    _write_review(contract, "R1-P1-T002", "R1-P1-T001")
    _write_task(
        contract, "R1-P1-T001", "rejected",
        review_id="R1-P1-T002", review_verdict="NEEDS_REWORK",
        rework={"review_task": "R1-P1-T002", "decision": "manager", "items": ["R1"]},
    )
    _write_review(contract, "R1-P1-T004", "R1-P1-T003")
    _write_task(
        contract, "R1-P1-T003", "accepted",
        review_id="R1-P1-T004", review_verdict="NEEDS_REWORK",
    )
    _write_review(contract, "R1-P1-T006", "R1-P1-T005")
    _write_task(
        contract, "R1-P1-T005", "cancelled",
        review_id="R1-P1-T006", review_verdict="NEEDS_REWORK",
    )

    summary = state.task_summary(contract)
    assert summary["rework_tasks"] == []
    assert "R1-P1-T001" not in summary["stale_rework_tasks"]

    current = state.refresh_current(contract)
    assert current["rework_tasks"] == []
    action = current["next_action"]
    assert action.get("type") != "execute_rework"
    assert action.get("task") != "R1-P1-T001"
    assert state.reconcile(contract) == []


def test_s2_real_rework_task_still_in_next_action(state_env):
    """S2：status=rework 且 review NEEDS_REWORK 的真实返工仍进入队列。"""
    contract = state_env["contract"]
    _write_review(contract, "R1-P1-T002", "R1-P1-T001")
    _write_task(
        contract, "R1-P1-T001", "rework",
        review_id="R1-P1-T002", review_verdict="NEEDS_REWORK",
        rework={"review_task": "R1-P1-T002", "decision": "auto", "items": ["R1"]},
    )
    # 同目录放一个 rejected 任务，验证不会抢占队列。
    _write_review(contract, "R1-P1-T004", "R1-P1-T003")
    _write_task(
        contract, "R1-P1-T003", "rejected",
        review_id="R1-P1-T004", review_verdict="NEEDS_REWORK",
    )

    summary = state.task_summary(contract)
    assert summary["rework_tasks"] == ["R1-P1-T001"]
    current = state.refresh_current(contract)
    assert current["next_action"]["type"] == "execute_rework"
    assert current["next_action"]["task"] == "R1-P1-T001"
    assert state.reconcile(contract) == []


def test_s6_state_show_reports_projection_mismatch(state_env, monkeypatch, capsys):
    """S6：state show 报告 rework_tasks/next_action 与 TASK/ledger 不一致。"""
    from meta_flow import cli as cli_module

    root = state_env["root"]
    contract = state_env["contract"]
    _write_review(contract, "R1-P1-T002", "R1-P1-T001")
    _write_task(
        contract, "R1-P1-T001", "rejected",
        review_id="R1-P1-T002", review_verdict="NEEDS_REWORK",
        rework={"review_task": "R1-P1-T002", "decision": "manager", "items": ["R1"]},
    )
    state.refresh_current(contract)

    # 模拟旧快照/手工漂移：rejected 被错误写进队列，next_action 指向它。
    current_path = contract / "state" / "current.json"
    raw = json.loads(current_path.read_text(encoding="utf-8"))
    raw["rework_tasks"] = ["R1-P1-T001"]
    raw["next_action"] = {
        "type": "execute_rework",
        "task": "R1-P1-T001",
        "text": "旧投影",
    }
    current_path.write_text(
        json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    issues = state.reconcile(contract)
    assert any(
        "投影不一致" in issue
        and "rework_tasks" in issue
        and "期望=[]" in issue
        and "R1-P1-T001" in issue
        and "mf state rebuild" in issue
        for issue in issues
    )
    assert any(
        "投影不一致" in issue
        and "next_action" in issue
        and "mf state rebuild" in issue
        for issue in issues
    )

    monkeypatch.setattr(cli_module, "_effective_role", lambda args: ("manager", root))
    code = cli_module.main(["state", "show", "--project-dir", str(root)])
    output = capsys.readouterr().out
    assert code == 1
    assert "投影不一致" in output
    assert "mf state rebuild" in output
    assert "状态对账: OK" not in output


def test_s7_rebuild_rebuilds_projection_idempotently(state_env):
    """S7：旧 current.json 可重建；rebuild 幂等且不把 rejected 写回队列。"""
    contract = state_env["contract"]
    _write_review(contract, "R1-P1-T002", "R1-P1-T001")
    _write_task(
        contract, "R1-P1-T001", "rejected",
        review_id="R1-P1-T002", review_verdict="NEEDS_REWORK",
    )
    _write_review(contract, "R1-P1-T004", "R1-P1-T003")
    _write_task(
        contract, "R1-P1-T003", "rework",
        review_id="R1-P1-T004", review_verdict="NEEDS_REWORK",
    )
    state.refresh_current(contract)

    # 旧快照：缺投影字段。
    current_path = contract / "state" / "current.json"
    raw = json.loads(current_path.read_text(encoding="utf-8"))
    for key in ("rework_tasks", "stale_rework_tasks", "next_action"):
        raw.pop(key, None)
    current_path.write_text(
        json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    first = state.rebuild(contract)
    assert first["rework_tasks"] == ["R1-P1-T003"]
    assert state.reconcile(contract) == []

    first_snapshot = (contract / "state" / "current.json").read_text(encoding="utf-8")
    second = state.rebuild(contract)
    second_snapshot = (contract / "state" / "current.json").read_text(encoding="utf-8")
    assert second["rework_tasks"] == ["R1-P1-T003"]
    # 幂等：无声明的增量时 current.json 不变（updated_at no-op 优化）。
    assert first_snapshot == second_snapshot
    assert state.reconcile(contract) == []
    assert any(
        event.get("event") == "state.rebuild"
        for event in _ledger_events(contract)
    )


def test_0044_draft_task_visible_and_next_action_activates(state_env):
    """A2/0044：仅剩 draft 任务时 status 投影可见，next_action 指 manager 激活。"""
    contract = state_env["contract"]
    _write_task(contract, "R1-P1-T001", "draft")

    summary = state.task_summary(contract)
    assert summary["draft_tasks"] == ["R1-P1-T001"]

    current = state.refresh_current(contract)
    assert current["draft_tasks"] == ["R1-P1-T001"]
    action = current["next_action"]
    assert action["type"] == "activate_task"
    assert action["task"] == "R1-P1-T001"
    assert "激活" in action["text"]
    assert action["type"] != "plan"
    assert state.reconcile(contract) == []


def test_0044_ready_task_keeps_execute_priority_over_draft(state_env):
    """A2/0044：存在 ready 任务时 next_action 仍执行 ready；draft 只展示不抢占。"""
    contract = state_env["contract"]
    _write_task(contract, "R1-P1-T001", "draft")
    _write_task(contract, "R1-P1-T002", "ready")

    current = state.refresh_current(contract)
    assert current["draft_tasks"] == ["R1-P1-T001"]
    assert current["next_action"]["type"] == "execute"
    assert current["next_action"]["task"] == "R1-P1-T002"
    assert state.reconcile(contract) == []


def test_0044_rebuild_backfills_draft_projection(state_env):
    """A2/0044：旧 current.json 缺 draft_tasks 时 rebuild 补齐且幂等。"""
    contract = state_env["contract"]
    _write_task(contract, "R1-P1-T001", "draft")
    state.refresh_current(contract)

    current_path = contract / "state" / "current.json"
    raw = json.loads(current_path.read_text(encoding="utf-8"))
    raw.pop("draft_tasks", None)
    current_path.write_text(
        json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    first = state.rebuild(contract)
    assert first["draft_tasks"] == ["R1-P1-T001"]
    assert first["next_action"]["type"] == "activate_task"
    assert state.reconcile(contract) == []

    first_snapshot = current_path.read_text(encoding="utf-8")
    second = state.rebuild(contract)
    assert second["draft_tasks"] == ["R1-P1-T001"]
    assert current_path.read_text(encoding="utf-8") == first_snapshot
    assert state.reconcile(contract) == []

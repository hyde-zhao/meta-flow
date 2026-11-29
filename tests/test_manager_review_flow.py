"""BUG-0009 扩展：manager 自持 review/verify/document/decision 任务闭环。

覆盖 A1–A6：
- manager 可 start/submit/accept 自己拥有的设计评审卡（T002→T001 全链路）；
- manager 不能 start 实现/设计任务，worker/designer 不能冒充 manager 评审；
- 独立评审卡 manager 只验收，不能执行；
- ready 自持卡可 reject/withdraw 取消并解除目标评审门；
- 自动生成 review 卡 ownership 与 reviewer_role 一致；
- state rebuild 对账通过。
"""

from __future__ import annotations

import json

import pytest

from meta_flow import state, task
from meta_flow.cli import main
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.task import (
    TaskError,
    accept_task,
    create_task,
    load_task,
    prompt_text,
    reject_task,
    start_task,
    submit_task,
    withdraw_task,
)
from meta_flow.workspace import workspace_add_project, workspace_init

ROADMAP = "R1"
PHASE = "P1"


@pytest.fixture()
def mgr_env(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    install_root(root)
    workspace_init(root, "Demo")
    workspace_add_project(root, "frontend", "frontend")
    return {"root": root, "contract": root / "demo-contract", "frontend": root / "frontend"}


def _acceptance():
    return [{"id": "A1", "method": "artifact", "expect": "完成"}]


def _bundle(contract, task_id):
    return contract / "roadmap" / ROADMAP / "phases" / PHASE / "tasks" / f"T{task_id[-3:]}"


def _write_task_files(contract, task_id):
    bundle = _bundle(contract, task_id)
    (bundle / "dev-record.md").write_text("# dev\n完成\n", encoding="utf-8")
    (bundle / "handoff.md").write_text("# handoff\n完成\n", encoding="utf-8")
    return bundle


def _write_review_files(contract, review_id, verdict="PASS"):
    bundle = _bundle(contract, review_id)
    (bundle / "review.md").write_text(f"# review\nverdict: {verdict}\n", encoding="utf-8")
    (bundle / "review-handoff.md").write_text(
        f"# review handoff\nverdict: {verdict}\n", encoding="utf-8"
    )
    return bundle


def _create_design(env, monkeypatch, *, review_mode="independent", title="设计任务"):
    monkeypatch.setenv("MF_ROLE", "designer")
    return create_task(
        env["root"],
        title,
        kind="design",
        risk="medium",
        review_mode=review_mode,
        allowed_paths=["architecture/**"],
        acceptance=_acceptance(),
    )


def _submit_design(env, result):
    start_task(env["root"], result["task"])
    _write_task_files(env["contract"], result["task"])
    submit_task(env["root"], result["task"])
    return result["review_task"]


def _create_implement(env, monkeypatch, *, title="实现任务", **kwargs):
    monkeypatch.setenv("MF_ROLE", "worker")
    return create_task(
        env["root"],
        title,
        delivery="frontend",
        risk=kwargs.pop("risk", "medium"),
        review_mode=kwargs.pop("review_mode", "independent"),
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
        **kwargs,
    )


def test_manager_design_review_full_chain_api(mgr_env, monkeypatch):
    root, contract = mgr_env["root"], mgr_env["contract"]
    result = _create_design(mgr_env, monkeypatch)
    task_id, review_id = result["task"], result["review_task"]
    assert review_id
    _, review = load_task(root, review_id)
    assert review["kind"] == "review"
    assert review["owner_role"] == "manager"
    assert review["executor_role"] == "manager"
    assert review["review"]["mode"] == "manager"
    assert review["review"]["reviewer_role"] == "manager"

    _submit_design(mgr_env, result)
    _, review = load_task(root, review_id)
    assert review["status"] == "ready"
    assert review["next_owner"] == "manager"

    monkeypatch.setenv("MF_ROLE", "manager")
    # T001 accept 前置：review 未 accepted 必须拒绝
    with pytest.raises(TaskError, match="必须先接受 review 任务"):
        accept_task(root, task_id, verdict="PASS")

    started = start_task(root, review_id)
    assert started["status"] == "in_progress"
    assert started["lease"]["owner"] == "manager"
    assert started["next_owner"] == "manager"
    _write_review_files(contract, review_id, "PASS")
    submitted = submit_task(root, review_id, owner="manager")
    assert submitted["status"] == "submitted"
    assert submitted["next_owner"] == "manager"
    accepted = accept_task(root, review_id, verdict="PASS")
    assert accepted["status"] == "accepted"
    assert accepted["review_verdict"] == "PASS"

    target = accept_task(root, task_id, verdict="PASS")
    assert target["status"] == "accepted"

    assert state.reconcile(contract) == []
    state.rebuild(contract)
    assert state.reconcile(contract) == []

    events = [
        json.loads(line)
        for line in (contract / "state" / "ledger.ndjson").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    review_events = [item for item in events if item.get("task") == review_id]
    assert any(item["event"] == "task.start" and item.get("owner") == "manager" for item in review_events)
    assert any(item["event"] == "task.submit" for item in review_events)
    assert any(item["event"] == "task.accept" for item in review_events)


def test_manager_design_review_full_chain_cli(mgr_env, monkeypatch):
    result = _create_design(mgr_env, monkeypatch)
    review_id = _submit_design(mgr_env, result)
    task_id = result["task"]

    monkeypatch.chdir(mgr_env["root"])
    monkeypatch.delenv("MF_ROLE", raising=False)
    assert main(["task", "start", review_id]) == 0
    _write_review_files(mgr_env["contract"], review_id, "PASS_WITH_RISK")
    assert main(["task", "submit", review_id]) == 0
    assert main(["task", "accept", review_id, "--verdict", "PASS_WITH_RISK"]) == 0
    assert main(["task", "accept", task_id, "--verdict", "PASS"]) == 0


def test_manager_cannot_start_implement_or_design(mgr_env, monkeypatch):
    implement = _create_implement(mgr_env, monkeypatch)
    design = _create_design(mgr_env, monkeypatch)

    monkeypatch.setenv("MF_ROLE", "manager")
    with pytest.raises(TaskError, match="manager 只能执行") as exc:
        start_task(mgr_env["root"], implement["task"])
    assert exc.value.code == 3
    with pytest.raises(TaskError, match="manager 只能执行") as exc:
        start_task(mgr_env["root"], design["task"])
    assert exc.value.code == 3

    # 显式 manager-owned implement 仍不得执行（实现类 worker-only）
    monkeypatch.setenv("MF_ROLE", "manager")
    forged = create_task(
        mgr_env["root"],
        "manager 执行实现",
        delivery="frontend",
        risk="low",
        review_mode="manager",
        owner_role="manager",
        owner_confirmed_by="manager:test",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    with pytest.raises(TaskError, match="不得执行实现/设计") as exc:
        start_task(mgr_env["root"], forged["task"])
    assert exc.value.code == 3

    # CLI 退出码 3（路径同 API）
    monkeypatch.chdir(mgr_env["root"])
    assert main(["task", "start", implement["task"]]) == 3


def test_worker_and_designer_cannot_execute_manager_review(mgr_env, monkeypatch):
    result = _create_design(mgr_env, monkeypatch)
    review_id = _submit_design(mgr_env, result)

    monkeypatch.setenv("MF_ROLE", "worker")
    with pytest.raises(TaskError, match="不得冒充 manager") as exc:
        start_task(mgr_env["root"], review_id)
    assert exc.value.code == 3

    monkeypatch.setenv("MF_ROLE", "designer")
    with pytest.raises(TaskError, match="不得冒充 manager") as exc:
        start_task(mgr_env["root"], review_id)
    assert exc.value.code == 3

    monkeypatch.setenv("MF_ROLE", "manager")
    monkeypatch.setenv("MF_WORKER_ID", "manager")
    started = start_task(mgr_env["root"], review_id)
    assert started["status"] == "in_progress"


def test_manager_only_accepts_independent_worker_review(mgr_env, monkeypatch):
    result = _create_implement(mgr_env, monkeypatch)
    _, review = load_task(mgr_env["root"], result["review_task"])
    assert review["executor_role"] == "worker"
    assert review["review"]["mode"] == "independent"
    assert review["review"]["reviewer_role"] == "worker"

    start_task(mgr_env["root"], result["task"], owner="worker-a")
    _write_task_files(mgr_env["contract"], result["task"])
    submit_task(mgr_env["root"], result["task"], owner="worker-a")

    monkeypatch.setenv("MF_ROLE", "manager")
    with pytest.raises(TaskError, match="manager 只能执行") as exc:
        start_task(mgr_env["root"], result["review_task"])
    assert exc.value.code == 3

    # 实现者自评审仍拒绝；独立 worker 可执行，manager 只验收
    with pytest.raises(TaskError, match="是实现者|评审角色错误"):
        monkeypatch.setenv("MF_ROLE", "worker")
        monkeypatch.setattr(task, "_actor_role", lambda: "worker")
        start_task(mgr_env["root"], result["review_task"], owner="worker-a")
    monkeypatch.setenv("MF_ROLE", "worker")
    started = start_task(mgr_env["root"], result["review_task"], owner="worker-b")
    assert started["status"] == "in_progress"


def test_manager_reject_or_withdraw_ready_review_unlinks_target(mgr_env, monkeypatch):
    root, contract = mgr_env["root"], mgr_env["contract"]
    first = _create_design(mgr_env, monkeypatch, title="设计一")
    first_review = _submit_design(mgr_env, first)
    second = _create_design(mgr_env, monkeypatch, title="设计二")
    second_review = _submit_design(mgr_env, second)

    monkeypatch.setenv("MF_ROLE", "manager")
    cancelled = reject_task(root, first_review, "评审合并到下一轮")
    assert cancelled["status"] == "cancelled"
    _, target = load_task(root, first["task"])
    assert target["reviewed_by_task"] is None
    assert target["next_owner"] == "manager"
    # 取消后 manager 可直接验收设计（设计评审=manager）
    assert accept_task(root, first["task"], verdict="PASS")["status"] == "accepted"

    withdrawn = withdraw_task(root, second_review, reason="评审改期")
    assert withdrawn["status"] == "cancelled"
    _, target2 = load_task(root, second["task"])
    assert target2["reviewed_by_task"] is None
    assert state.reconcile(contract) == []
    state.rebuild(contract)
    assert state.reconcile(contract) == []

    # manager 不能取消 worker 拥有的 ready 任务
    implement = _create_implement(mgr_env, monkeypatch)
    monkeypatch.setenv("MF_ROLE", "manager")
    with pytest.raises(TaskError, match="只能.*自己拥有") as exc:
        reject_task(root, implement["task"], "越权取消")
    assert exc.value.code == 3

    # CLI 退出码：worker 不能取消 manager 自持卡
    monkeypatch.chdir(root)
    worker_review = _submit_design(
        mgr_env, _create_design(mgr_env, monkeypatch, title="设计三")
    )
    monkeypatch.setenv("MF_ROLE", "worker")
    # worker 不能冒充 manager 撤回自持评审卡（role/executor 不符 → 退出码 3）
    assert main(["task", "withdraw", worker_review, "--reason", "越权"]) == 3


def test_manager_decision_task_flow(mgr_env, monkeypatch):
    root, contract = mgr_env["root"], mgr_env["contract"]
    monkeypatch.setenv("MF_ROLE", "manager")
    result = create_task(
        root,
        "D2 技术决策",
        kind="decision",
        risk="low",
        acceptance=_acceptance(),
    )
    task_id = result["task"]
    assert result["review_task"] is None
    _, decision = load_task(root, task_id)
    assert decision["owner_role"] == "manager"
    assert decision["executor_role"] == "manager"
    assert decision["review"]["mode"] == "manager"
    assert decision["delivery"] is None
    assert "manager 执行者" in prompt_text(root, task_id)

    started = start_task(root, task_id)
    assert started["status"] == "in_progress"
    _write_task_files(contract, task_id)
    submit_task(root, task_id)
    assert accept_task(root, task_id, verdict="PASS")["status"] == "accepted"

    second = create_task(root, "D2 技术决策二", kind="decision", risk="low", acceptance=_acceptance())
    monkeypatch.setenv("MF_ROLE", "worker")
    with pytest.raises(TaskError, match="不得冒充 manager") as exc:
        start_task(root, second["task"])
    assert exc.value.code == 3
    assert state.reconcile(contract) == []


def test_auto_review_ownership_matches_reviewer_role(mgr_env, monkeypatch):
    monkeypatch.setenv("MF_ROLE", "worker")
    implement = create_task(
        mgr_env["root"],
        "实现",
        delivery="frontend",
        risk="medium",
        review_mode="independent",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    _, implement_review = load_task(mgr_env["root"], implement["review_task"])
    assert implement_review["owner_role"] == "worker"
    assert implement_review["executor_role"] == "worker"
    assert implement_review["review"]["mode"] == "independent"
    assert implement_review["review"]["reviewer_role"] == "worker"

    design = _create_design(mgr_env, monkeypatch)
    _, design_review = load_task(mgr_env["root"], design["review_task"])
    assert design_review["owner_role"] == "manager"
    assert design_review["executor_role"] == "manager"
    assert design_review["review"]["mode"] == "manager"
    assert design_review["review"]["reviewer_role"] == "manager"

    # 手工创建 manager-owned 实现评审卡：拒绝生成“谁都执行不了”的卡
    monkeypatch.setenv("MF_ROLE", "manager")
    with pytest.raises(TaskError, match="评审任务执行者/责任主体必须是 worker"):
        create_task(
            mgr_env["root"],
            "错误评审卡",
            kind="review",
            reviews=implement["task"],
            risk="medium",
            owner_role="manager",
            executor_role="manager",
            owner_confirmed_by="manager:test",
            acceptance=_acceptance(),
        )


def test_ready_review_cli_start_submit_accept_state_ok(mgr_env, monkeypatch):
    """CLI 复核：ready 自持卡 start/submit/accept 后 state rebuild 通过。"""
    root, contract = mgr_env["root"], mgr_env["contract"]
    result = _create_design(mgr_env, monkeypatch, title="CLI 评审")
    review_id = _submit_design(mgr_env, result)

    monkeypatch.chdir(root)
    monkeypatch.delenv("MF_ROLE", raising=False)
    assert main(["task", "start", review_id]) == 0
    _write_review_files(contract, review_id, "PASS")
    assert main(["task", "submit", review_id, "--owner", "manager"]) == 0
    assert main(["task", "accept", review_id, "--verdict", "PASS"]) == 0
    assert main(["task", "accept", result["task"], "--verdict", "PASS"]) == 0
    assert state.reconcile(contract) == []
    state.rebuild(contract)
    assert state.reconcile(contract) == []

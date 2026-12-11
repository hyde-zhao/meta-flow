"""任务卡、评审任务与状态机测试。"""

from __future__ import annotations

import json

import pytest
import yaml

from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.task import (
    TaskError,
    accept_task,
    check_task,
    create_task,
    list_tasks,
    load_task,
    packet_text,
    prompt_text,
    reject_task,
    rework_task,
    start_task,
    submit_task,
)
from meta_flow.workspace import workspace_init


@pytest.fixture()
def task_env(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    install_root(root)
    workspace_init(root, "Demo")
    return {"root": root, "contract": root / "demo-contract"}


def _acceptance():
    return [{"id": "A1", "method": "artifact", "expect": "实现完成"}]


def _write_worker_files(contract, task_id):
    bundle = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / f"T{task_id[-3:]}"
    (bundle / "dev-record.md").write_text("# dev\n实现完成\n", encoding="utf-8")
    (bundle / "handoff.md").write_text("# handoff\n完成\n", encoding="utf-8")
    return bundle


def _write_review_files(
    contract,
    review_id,
    verdict,
    *,
    scope=None,
    requires=None,
    items=("R1",),
    summary=None,
    items_markdown=None,
):
    bundle = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / f"T{review_id[-3:]}"
    (bundle / "review.md").write_text(f"# review\nverdict: {verdict}\n", encoding="utf-8")
    lines = [f"# review handoff\n> verdict: {verdict}"]
    if scope is not None:
        lines.append(f"> rework_scope: {scope}")
    if requires is not None:
        lines.append(f"> rework_requires: {requires}")
    if verdict == "NEEDS_REWORK":
        values = summary if summary is not None else {
            "reason": "整改项未满足验收",
            "risk": "不整改则验收无法通过",
            "impact": "交付不满足验收标准",
            "expectation": "整改后满足验收并可复审",
        }
        lines.append("> rework_summary:")
        for key in ("reason", "risk", "impact", "expectation"):
            value = values.get(key)
            if value:
                lines.append(f">   {key}: {value}")
    lines.extend(["", "## 必须整改项", ""])
    if items_markdown is not None:
        lines.extend(items_markdown.splitlines())
    else:
        lines.extend(
            [
                "| ID | 文件/行 | 要求 | 验收方法 |",
                "|---|---|---|---|",
            ]
        )
        for item in items:
            lines.append(f"| {item} | src/app.py:1 | 整改 | pytest |")
    (bundle / "review-handoff.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return bundle


def test_create_low_task(task_env):
    root = task_env["root"]
    result = create_task(
        root, "文档修正", risk="low", allowed_paths=["src/**"], acceptance=_acceptance()
    )
    assert result["task"] == "R1-P1-T001"
    assert result["review_task"] is None
    _, task = load_task(root, "R1-P1-T001")
    assert task["status"] == "ready"
    assert task["next_owner"] == "worker"
    assert task["review"]["mode"] == "manager"
    assert "responsible_agent: worker" in prompt_text(root, "R1-P1-T001")


def test_create_high_task_auto_review(task_env):
    root = task_env["root"]
    result = create_task(
        root, "安装器改动", risk="high", legacy_separate_review=True,
        allowed_paths=["src/**"], acceptance=_acceptance()
    )
    assert result["task"] == "R1-P1-T001"
    assert result["review_task"] == "R1-P1-T002"
    _, task = load_task(root, "R1-P1-T001")
    _, review = load_task(root, "R1-P1-T002")
    assert task["reviewed_by_task"] == "R1-P1-T002"
    assert review["kind"] == "review"
    assert review["reviews"] == "R1-P1-T001"
    assert review["status"] == "draft"


def test_low_risk_flow(task_env):
    root = task_env["root"]
    contract = task_env["contract"]
    create_task(
        root, "文档修正", risk="low", allowed_paths=["src/**"], acceptance=_acceptance()
    )
    start_task(root, "R1-P1-T001")
    _write_worker_files(contract, "R1-P1-T001")
    data = submit_task(root, "R1-P1-T001")
    assert data["status"] == "submitted"
    assert data["next_owner"] == "manager"
    assert "responsible_agent: manager" in prompt_text(root, "R1-P1-T001")
    accepted = accept_task(root, "R1-P1-T001", verdict="PASS")
    assert accepted["status"] == "accepted"


def test_high_risk_review_flow(task_env):
    root = task_env["root"]
    contract = task_env["contract"]
    result = create_task(
        root, "安装器改动", risk="high", legacy_separate_review=True,
        allowed_paths=["src/**"], acceptance=_acceptance()
    )
    task_id = result["task"]
    review_id = result["review_task"]

    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    task = submit_task(root, task_id)
    assert task["next_owner"] == "worker"
    _, review = load_task(root, review_id)
    assert review["status"] == "ready"
    prompt = prompt_text(root, task_id)
    assert f"review_task: {review_id}" in prompt
    assert "--review-packet" in prompt

    with pytest.raises(TaskError):
        accept_task(root, task_id, verdict="PASS")

    start_task(root, review_id)
    bundle = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / f"T{review_id[-3:]}"
    (bundle / "handoff.md").write_text("# review handoff\n通过\n", encoding="utf-8")
    (bundle / "review.md").write_text("# review\nPASS\n", encoding="utf-8")
    (bundle / "review-handoff.md").write_text(
        "# review handoff\nverdict: PASS\n", encoding="utf-8"
    )
    submit_task(root, review_id)
    accept_task(root, review_id, verdict="PASS")

    accepted = accept_task(root, task_id, verdict="PASS")
    assert accepted["status"] == "accepted"


def test_reject_resets_review(task_env):
    root = task_env["root"]
    contract = task_env["contract"]
    result = create_task(
        root, "安装器改动", risk="high", legacy_separate_review=True,
        allowed_paths=["src/**"], acceptance=_acceptance()
    )
    task_id = result["task"]
    review_id = result["review_task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    rejected = reject_task(root, task_id, "验收不通过")
    assert rejected["status"] == "rejected"
    assert rejected["next_owner"] == "worker"
    _, review = load_task(root, review_id)
    assert review["status"] == "ready"
    assert review["review_verdict"] is None


def test_needs_rework_in_scope_auto_reopens_and_rework_starts(task_env):
    from meta_flow import state

    root = task_env["root"]
    contract = task_env["contract"]
    result = create_task(
        root,
        "中风险返工",
        risk="medium",
        legacy_separate_review=True,
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)

    start_task(root, review_id)
    _write_review_files(
        contract,
        review_id,
        "NEEDS_REWORK",
        scope="in-scope",
        requires="none",
        items=("R1", "R2"),
    )
    submit_task(root, review_id)
    accepted = accept_task(root, review_id, verdict="NEEDS_REWORK")
    assert accepted["review_verdict"] == "NEEDS_REWORK"
    decision = accepted["rework_decision"]
    assert decision["auto"] is True

    _, task = load_task(root, task_id)
    assert task["status"] == "rework"
    assert task["next_owner"] == "worker"
    rework = task["rework"]
    assert rework["review_task"] == review_id
    assert rework["items"] == ["R1", "R2"]
    assert rework["allowed_paths"] == ["src/**"]
    assert rework["decision"] == "auto"
    assert rework["notify"] == ["manager"]

    summary = state.task_summary(contract)
    assert summary["rework_tasks"] == [task_id]
    current = state.refresh_current(contract)
    assert current["next_action"]["type"] == "execute_rework"
    assert current["next_action"]["task"] == task_id

    prompt = prompt_text(root, task_id)
    assert "responsible_agent: worker" in prompt
    assert f"mf task rework {task_id}" in prompt
    with pytest.raises(TaskError, match="mf task rework"):
        start_task(root, task_id)

    started = rework_task(root, task_id)
    assert started["status"] == "in_progress"
    assert started["next_owner"] == "worker"
    assert started["lease"]["owner"] == "worker"
    assert started["rework"]["review_task"] == review_id
    assert started["rework"]["items"] == ["R1", "R2"]
    assert started["rework"]["allowed_paths"] == ["src/**"]
    assert started["rework"]["lease"] == started["lease"]["expires_at"]

    events = [
        json.loads(line)
        for line in (contract / "state" / "ledger.ndjson")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    assert any(
        event.get("event") == "task.rework.open"
        and event.get("task") == task_id
        and event.get("review_task") == review_id
        and event.get("decision") == "auto"
        and event.get("notify") == ["manager"]
        for event in events
    )
    assert any(
        event.get("event") == "task.rework.auto"
        and event.get("task") == task_id
        and event.get("review_task") == review_id
        and event.get("verdict") == "NEEDS_REWORK"
        and event.get("risk_level") == "medium"
        and event.get("items") == ["R1", "R2"]
        and event.get("next_owner") == "worker"
        for event in events
    )
    assert any(
        event.get("event") == "review.verdict"
        and event.get("review_task") == review_id
        and event.get("verdict") == "NEEDS_REWORK"
        and event.get("auto") is True
        for event in events
    )
    assert any(
        event.get("event") == "task.rework"
        and event.get("task") == task_id
        and event.get("review_task") == review_id
        and event.get("lease")
        and event.get("notify") == ["manager"]
        for event in events
    )


@pytest.mark.parametrize("risk", ["high", "critical"])
def test_needs_rework_high_risk_auto_reopens_for_worker(task_env, risk):
    root = task_env["root"]
    contract = task_env["contract"]
    result = create_task(
        root,
        "高风险返工",
        risk=risk,
        legacy_separate_review=True,
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    start_task(root, review_id)
    _write_review_files(contract, review_id, "NEEDS_REWORK", scope="in-scope", requires="none")
    submit_task(root, review_id)

    accepted = accept_task(root, review_id, verdict="NEEDS_REWORK")
    decision = accepted["rework_decision"]
    assert decision["auto"] is True
    assert decision["risk_level"] == risk

    _, task = load_task(root, task_id)
    assert task["status"] == "rework"
    assert task["next_owner"] == "worker"
    assert task["rework"]["decision"] == "auto"
    assert task["rework"]["auto"] is True
    assert "responsible_agent: worker" in prompt_text(root, task_id)
    started = rework_task(root, task_id)
    assert started["status"] == "in_progress"
    assert started["rework"]["decision"] == "auto"


def test_needs_rework_out_of_scope_blocked_until_manager_rejects(task_env, monkeypatch):
    root = task_env["root"]
    contract = task_env["contract"]
    result = create_task(
        root,
        "范围外返工",
        risk="medium",
        legacy_separate_review=True,
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    start_task(root, review_id)
    _write_review_files(
        contract, review_id, "NEEDS_REWORK", scope="out-of-scope", requires="chg"
    )
    submit_task(root, review_id)

    accepted = accept_task(root, review_id, verdict="NEEDS_REWORK")
    assert accepted["rework_decision"]["auto"] is False
    assert "in-scope" in (accepted["rework_decision"]["reason"] or "")
    with pytest.raises(TaskError, match="submitted"):
        rework_task(root, task_id)

    rejected = reject_task(root, task_id, "确认整改项后返工")
    assert rejected["status"] == "rejected"
    assert rejected["next_owner"] == "worker"
    assert rejected["rework"]["decision"] == "manager"
    _, review = load_task(root, review_id)
    assert review["status"] == "accepted"
    assert review["review_verdict"] == "NEEDS_REWORK"

    # R3-P4-T074（DP-R3-P4-1.3.5 §3.2 B）：worker 对 rejected fail-closed。
    with pytest.raises(TaskError, match="manager 显式裁决"):
        rework_task(root, task_id)
    # manager 显式通道也受 review 范围门约束：out-of-scope 不得恢复。
    monkeypatch.setenv("MF_ROLE", "manager")
    with pytest.raises(TaskError, match="in-scope|范围外"):
        rework_task(root, task_id, manager_decision=True, reason="确认整改项后返工")

    prompt = prompt_text(root, task_id)
    assert "responsible_agent: worker" in prompt
    assert "--manager-decision" in prompt


@pytest.mark.parametrize("scope", ["disputed", "out-of-scope"])
def test_needs_rework_non_in_scope_scope_blocks_auto(task_env, scope):
    root = task_env["root"]
    contract = task_env["contract"]
    result = create_task(
        root,
        "范围门",
        risk="medium",
        legacy_separate_review=True,
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    start_task(root, review_id)
    _write_review_files(contract, review_id, "NEEDS_REWORK", scope=scope, requires="none")
    submit_task(root, review_id)

    accepted = accept_task(root, review_id, verdict="NEEDS_REWORK")
    assert accepted["rework_decision"]["auto"] is False
    _, task = load_task(root, task_id)
    assert task["status"] == "submitted"
    assert task["next_owner"] == "manager"
    assert task["rework"]["decision"] == "manager"


@pytest.mark.parametrize("requires", ["acceptance", "bug,mfp", "chg"])
def test_needs_rework_out_of_scope_needs_do_not_block_auto(task_env, requires):
    root = task_env["root"]
    contract = task_env["contract"]
    result = create_task(
        root,
        "范围外标注",
        risk="medium",
        legacy_separate_review=True,
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    start_task(root, review_id)
    _write_review_files(
        contract, review_id, "NEEDS_REWORK", scope="in-scope", requires=requires
    )
    submit_task(root, review_id)

    accepted = accept_task(root, review_id, verdict="NEEDS_REWORK")
    assert accepted["rework_decision"]["auto"] is True
    assert accepted["rework_decision"]["requires"] == requires.split(",")
    _, task = load_task(root, task_id)
    assert task["status"] == "rework"
    assert task["next_owner"] == "worker"
    assert task["rework"]["notify"] == ["manager"]


def test_needs_rework_missing_scope_declaration_requires_manager(task_env):
    root = task_env["root"]
    contract = task_env["contract"]
    result = create_task(
        root,
        "缺范围声明",
        risk="medium",
        legacy_separate_review=True,
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    start_task(root, review_id)
    _write_review_files(contract, review_id, "NEEDS_REWORK")
    submit_task(root, review_id)

    accepted = accept_task(root, review_id, verdict="NEEDS_REWORK")
    assert accepted["rework_decision"]["auto"] is False
    assert "rework_scope" in (accepted["rework_decision"]["reason"] or "")
    _, task = load_task(root, task_id)
    assert task["status"] == "submitted"
    assert task["next_owner"] == "manager"


def test_needs_rework_section_items_parsed(task_env):
    root = task_env["root"]
    contract = task_env["contract"]
    result = create_task(
        root,
        "小节格式整改项",
        risk="medium",
        legacy_separate_review=True,
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    start_task(root, review_id)
    _write_review_files(
        contract,
        review_id,
        "NEEDS_REWORK",
        scope="in-scope",
        requires="none",
        items_markdown=(
            "### M1a 锚点提权\n\n说明\n\n"
            "### M1b 运行时来源绑定\n\n说明\n\n"
            "### BUG-0018 锚点安全\n\n说明\n\n"
            "### 一般说明\n"
        ),
    )
    submit_task(root, review_id)

    accepted = accept_task(root, review_id, verdict="NEEDS_REWORK")
    assert accepted["rework_decision"]["auto"] is True
    assert accepted["rework_decision"]["items"] == ["M1a", "M1b", "BUG-0018"]


def test_needs_rework_missing_summary_rejected_at_submit(task_env):
    root = task_env["root"]
    contract = task_env["contract"]
    result = create_task(
        root,
        "缺返工说明",
        risk="medium",
        legacy_separate_review=True,
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    start_task(root, review_id)
    _write_review_files(
        contract,
        review_id,
        "NEEDS_REWORK",
        scope="in-scope",
        requires="none",
        summary={"reason": "只写原因"},
    )
    with pytest.raises(TaskError, match="rework_summary"):
        submit_task(root, review_id)

    # 旧卡兼容：说明缺失时不自动回流，并给出补齐提示
    path, review = load_task(root, review_id)
    review["status"] = "submitted"
    path.write_text(
        yaml.safe_dump(review, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    accepted = accept_task(root, review_id, verdict="NEEDS_REWORK")
    assert accepted["rework_decision"]["auto"] is False
    assert "rework_summary" in (accepted["rework_decision"]["reason"] or "")
    _, task = load_task(root, task_id)
    assert task["status"] == "submitted"
    assert task["next_owner"] == "manager"


def test_needs_rework_legacy_switch_keeps_manager_gate(task_env, monkeypatch):
    monkeypatch.setenv("MF_LEGACY_REWORK", "1")
    root = task_env["root"]
    contract = task_env["contract"]
    result = create_task(
        root,
        "旧行为回滚",
        risk="high",
        legacy_separate_review=True,
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    start_task(root, review_id)
    _write_review_files(contract, review_id, "NEEDS_REWORK", scope="in-scope", requires="none")
    submit_task(root, review_id)

    accepted = accept_task(root, review_id, verdict="NEEDS_REWORK", legacy_rework=True)
    assert accepted["rework_decision"]["auto"] is False
    assert "legacy-rework" in (accepted["rework_decision"]["reason"] or "")
    _, task = load_task(root, task_id)
    assert task["status"] == "submitted"
    assert task["next_owner"] == "manager"


@pytest.mark.parametrize("verdict", ["PASS", "PASS_WITH_RISK", "BLOCKED"])
def test_needs_rework_negative_verdicts_do_not_reopen(task_env, verdict):
    root = task_env["root"]
    contract = task_env["contract"]
    result = create_task(
        root,
        "非返工结论",
        risk="medium",
        legacy_separate_review=True,
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    start_task(root, review_id)
    _write_review_files(contract, review_id, verdict, scope="in-scope", requires="none")
    submit_task(root, review_id)

    accept_task(root, review_id, verdict=verdict)
    _, task = load_task(root, task_id)
    assert task["status"] == "submitted"
    assert task["next_owner"] == "manager"
    assert task.get("rework") is None


def test_rework_command_requires_needs_rework_verdict(task_env):
    root = task_env["root"]
    contract = task_env["contract"]
    create_task(
        root, "普通返工", risk="low", allowed_paths=["src/**"], acceptance=_acceptance()
    )
    start_task(root, "R1-P1-T001")
    _write_worker_files(contract, "R1-P1-T001")
    submit_task(root, "R1-P1-T001")
    reject_task(root, "R1-P1-T001", "普通验收不通过")

    with pytest.raises(TaskError, match="review 任务|mf task start"):
        rework_task(root, "R1-P1-T001")
    # 旧路径兼容：无 review NEEDS_REWORK 的 rejected 任务仍用 mf task start
    started = start_task(root, "R1-P1-T001")
    assert started["status"] == "in_progress"

    create_task(
        root,
        "提交中任务",
        risk="low",
        wave="W2",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    start_task(root, "R1-P1-T002")
    _write_worker_files(contract, "R1-P1-T002")
    submit_task(root, "R1-P1-T002")
    with pytest.raises(TaskError, match="submitted"):
        rework_task(root, "R1-P1-T002")


def test_rework_resubmit_clears_stale_verdict_and_second_review_passes(task_env):
    from meta_flow import state

    root = task_env["root"]
    contract = task_env["contract"]
    result = create_task(
        root,
        "二次复审",
        risk="medium",
        legacy_separate_review=True,
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    start_task(root, review_id)
    _write_review_files(contract, review_id, "NEEDS_REWORK", scope="in-scope", requires="none")
    submit_task(root, review_id)
    accept_task(root, review_id, verdict="NEEDS_REWORK")

    rework_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)

    _, review = load_task(root, review_id)
    assert review["status"] == "ready"
    assert review["review_verdict"] is None
    _, task = load_task(root, task_id)
    assert task["status"] == "submitted"
    assert task["review_verdict"] is None

    start_task(root, review_id)
    _write_review_files(contract, review_id, "PASS")
    submit_task(root, review_id)

    # 即使 review 卡片被旧值污染，prompt/state 也必须以最新 handoff 为准
    review_yaml = (
        contract
        / "roadmap" / "R1" / "phases" / "P1" / "tasks" / f"T{review_id[-3:]}"
        / "TASK.yaml"
    )
    review_data = yaml.safe_load(review_yaml.read_text(encoding="utf-8"))
    review_data["review_verdict"] = "NEEDS_REWORK"
    review_yaml.write_text(
        yaml.safe_dump(review_data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    current = state.refresh_current(contract)
    detail = next(item for item in current["submitted_details"] if item["id"] == task_id)
    assert detail["review_status"] == "submitted"
    assert detail["review_verdict"] == "PASS"
    prompt = prompt_text(root, review_id)
    assert "不会自动重开" not in prompt

    accept_task(root, review_id, verdict="PASS")
    _, task = load_task(root, task_id)
    assert task["review_verdict"] == "PASS"
    accepted = accept_task(root, task_id, verdict="PASS")
    assert accepted["status"] == "accepted"


def test_rework_resubmit_then_manager_reject_does_not_deadlock(task_env):
    root = task_env["root"]
    contract = task_env["contract"]
    result = create_task(
        root,
        "复审前退回",
        risk="medium",
        legacy_separate_review=True,
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    start_task(root, review_id)
    _write_review_files(contract, review_id, "NEEDS_REWORK", scope="in-scope", requires="none")
    submit_task(root, review_id)
    accept_task(root, review_id, verdict="NEEDS_REWORK")
    rework_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)

    rejected = reject_task(root, task_id, "复审前调整范围")
    assert rejected["status"] == "rejected"
    assert rejected["review_verdict"] is None
    _, review = load_task(root, review_id)
    assert review["status"] == "ready"
    assert review["review_verdict"] is None

    prompt = prompt_text(root, task_id)
    assert "mf task start" in prompt
    assert "mf task rework" not in prompt
    started = start_task(root, task_id)
    assert started["status"] == "in_progress"


def test_rework_accepts_submitted_review_needs_rework(task_env, monkeypatch):
    root = task_env["root"]
    contract = task_env["contract"]
    result = create_task(
        root,
        "提交中评审返工",
        risk="medium",
        legacy_separate_review=True,
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    start_task(root, review_id)
    _write_review_files(contract, review_id, "NEEDS_REWORK", scope="in-scope", requires="none")
    submit_task(root, review_id)

    rejected = reject_task(root, task_id, "manager 先退回返工")
    assert rejected["status"] == "rejected"
    assert rejected["rework"]["review_status"] == "submitted"
    _, review = load_task(root, review_id)
    assert review["status"] == "submitted"
    assert review["review_verdict"] is None

    from meta_flow import state

    current = state.refresh_current(contract)
    # R3-P4-T074：rejected 需 manager 显式裁决，不进入投影/next_action。
    assert task_id not in current["rework_tasks"]
    assert task_id not in current["stale_rework_tasks"]
    assert current["next_action"].get("task") != task_id
    with pytest.raises(TaskError, match="manager 显式裁决"):
        rework_task(root, task_id)

    monkeypatch.setenv("MF_ROLE", "manager")
    started = rework_task(
        root,
        task_id,
        manager_decision=True,
        reason="review 已提交 NEEDS_REWORK，manager 裁决返工",
    )
    assert started["status"] == "in_progress"
    assert started["rework"]["review_status"] == "submitted"
    assert started["rework"]["override"]["by"] == "manager"


def test_accept_review_while_rework_in_progress_preserves_lease_and_metadata(
    task_env, monkeypatch
):
    root = task_env["root"]
    contract = task_env["contract"]
    result = create_task(
        root,
        "先返工后接受",
        risk="medium",
        legacy_separate_review=True,
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    start_task(root, review_id)
    _write_review_files(contract, review_id, "NEEDS_REWORK", scope="in-scope", requires="none")
    submit_task(root, review_id)
    reject_task(root, task_id, "manager 先退回返工")
    # R3-P4-T074：rejected 由 manager 显式裁决恢复（review NEEDS_REWORK + in-scope）。
    monkeypatch.setenv("MF_ROLE", "manager")
    rework_task(
        root,
        task_id,
        manager_decision=True,
        reason="确认整改项在原范围内，恢复返工",
    )
    monkeypatch.setenv("MF_ROLE", "worker")

    _, before = load_task(root, task_id)
    lease_before = dict(before["lease"])
    started_at_before = before["started_at"]
    rework_before = dict(before["rework"])
    accepted = accept_task(root, review_id, verdict="NEEDS_REWORK")
    decision = accepted["rework_decision"]
    assert decision["already_in_progress"] is True
    assert decision["lease_valid"] is True

    _, after = load_task(root, task_id)
    assert after["status"] == "in_progress"
    assert after["next_owner"] == "worker"
    assert after["lease"] == lease_before
    assert after["started_at"] == started_at_before
    assert after["rework"]["items"] == rework_before["items"]
    assert after["rework"]["allowed_paths"] == rework_before["allowed_paths"]
    assert after["rework"]["lease"] == rework_before["lease"]
    assert after["rework"]["started_at"] == rework_before["started_at"]
    assert after["rework"]["decision"] == rework_before["decision"]
    assert after["rework"]["review_status"] == "accepted"

    events = [
        json.loads(line)
        for line in (contract / "state" / "ledger.ndjson")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    assert not any(
        event.get("event") == "task.rework.decision_required"
        and event.get("task") == task_id
        for event in events
    )
    confirm = [
        event
        for event in events
        if event.get("event") == "task.rework.confirm"
        and event.get("task") == task_id
    ]
    assert confirm
    assert confirm[-1]["lease"] == lease_before["expires_at"]
    assert confirm[-1]["next_owner"] == "worker"

    _write_worker_files(contract, task_id)
    submitted = submit_task(root, task_id)
    assert submitted["status"] == "submitted"


def test_legacy_rejected_stale_verdict_recovers_with_start(task_env):
    root = task_env["root"]
    contract = task_env["contract"]
    result = create_task(
        root,
        "旧卡恢复",
        risk="medium",
        legacy_separate_review=True,
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)

    task_yaml = (
        contract
        / "roadmap" / "R1" / "phases" / "P1" / "tasks" / f"T{task_id[-3:]}"
        / "TASK.yaml"
    )
    task_data = yaml.safe_load(task_yaml.read_text(encoding="utf-8"))
    task_data.update(
        {
            "status": "rejected",
            "review_verdict": "NEEDS_REWORK",
            "lease": None,
            "rework": {
                "review_task": review_id,
                "review_verdict": "NEEDS_REWORK",
                "decision": "manager",
                "auto": False,
                "items": ["R1"],
                "allowed_paths": ["src/**"],
            },
        }
    )
    task_yaml.write_text(
        yaml.safe_dump(task_data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    review_yaml = (
        contract
        / "roadmap" / "R1" / "phases" / "P1" / "tasks" / f"T{review_id[-3:]}"
        / "TASK.yaml"
    )
    review_data = yaml.safe_load(review_yaml.read_text(encoding="utf-8"))
    review_data["status"] = "ready"
    review_data["review_verdict"] = None
    review_yaml.write_text(
        yaml.safe_dump(review_data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )

    with pytest.raises(TaskError, match="mf task start"):
        rework_task(root, task_id)
    from meta_flow import state

    current = state.refresh_current(contract)
    assert task_id not in current["rework_tasks"]
    assert task_id in current["stale_rework_tasks"]
    assert current["next_action"]["type"] == "recover_rework"
    assert "mf task start" in current["next_action"]["text"]
    started = start_task(root, task_id)
    assert started["status"] == "in_progress"
    _, task = load_task(root, task_id)
    assert task["review_verdict"] is None
    assert task["rework"]["stale"] is True
    events = [
        json.loads(line)
        for line in (contract / "state" / "ledger.ndjson")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    assert any(
        event.get("event") == "task.rework.stale" and event.get("task") == task_id
        for event in events
    )


def test_review_independence_missing_identity_fail_closed(task_env):
    """A4/N6：评审目标缺 implemented_by/implemented_session_id 时 fail-closed。"""
    root = task_env["root"]
    contract = task_env["contract"]
    result = create_task(
        root,
        "身份缺失",
        risk="high",
        legacy_separate_review=True,
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)

    target_yaml = (
        contract
        / "roadmap" / "R1" / "phases" / "P1" / "tasks" / f"T{task_id[-3:]}"
        / "TASK.yaml"
    )
    target = yaml.safe_load(target_yaml.read_text(encoding="utf-8"))
    target.pop("implemented_by", None)
    target.pop("implemented_session_id", None)
    target_yaml.write_text(
        yaml.safe_dump(target, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    with pytest.raises(TaskError, match="实现者身份"):
        start_task(root, review_id)


def test_review_independence_same_session_denied_different_allowed(
    task_env, monkeypatch
):
    """A4/N6：任务级评审同 session 拒绝；不同 session 允许。"""
    from meta_flow import roles

    root = task_env["root"]
    contract = task_env["contract"]
    monkeypatch.setattr(
        roles, "current_session_id", lambda *args, **kwargs: "impl-session"
    )
    result = create_task(
        root,
        "会话独立性",
        risk="medium",
        legacy_separate_review=True,
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)

    with pytest.raises(TaskError, match="同一会话"):
        start_task(root, review_id)

    monkeypatch.setattr(
        roles, "current_session_id", lambda *args, **kwargs: "review-session"
    )
    started = start_task(root, review_id)
    assert started["status"] == "in_progress"
    _, review = load_task(root, review_id)
    assert review["review"]["independence"]["session_id"] == "review-session"
    assert review["review"]["independence"]["implemented_session_id"] == "impl-session"


def test_verify_task_check_rejects_non_verify_and_scope_escape(task_env):
    """A2/N8：mf task check 只用于 verify 任务；越界/未知命令拒绝。"""
    from meta_flow.task import check_task

    root = task_env["root"]
    create_task(
        root,
        "实现任务",
        risk="low",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    start_task(root, "R1-P1-T001")
    with pytest.raises(TaskError, match="verify"):
        check_task(root, "R1-P1-T001", ["pytest", "-q", "src/test_x.py"])


def test_packet_and_list(task_env):
    root = task_env["root"]
    create_task(
        root, "文档修正", risk="low", allowed_paths=["src/**"], acceptance=_acceptance()
    )
    text = packet_text(root, "R1-P1-T001")
    assert "TASK PACKET R1-P1-T001" in text
    items = list_tasks(root)
    assert items[0]["id"] == "R1-P1-T001"


def test_submit_ignores_tool_caches_and_local_mfp(task_env):
    root = task_env["root"]
    contract = task_env["contract"]
    cache = root / ".pytest_cache" / "v" / "cache"
    cache.mkdir(parents=True)
    (cache / "nodeids").write_text("[]", encoding="utf-8")

    create_task(
        root, "文档修正", risk="low", allowed_paths=["src/**"], acceptance=_acceptance()
    )
    start_task(root, "R1-P1-T001")

    (cache / "nodeids").write_text('["changed"]', encoding="utf-8")
    (cache / "lastfailed").write_text("{}", encoding="utf-8")
    ruff_cache = root / ".ruff_cache" / "0.17.6"
    ruff_cache.mkdir(parents=True)
    (ruff_cache / "cache").write_text("x", encoding="utf-8")
    improvements = root / ".meta-flow" / "improvements"
    improvements.mkdir(parents=True)
    (improvements / "MFP-0001.yaml").write_text("id: MFP-0001\n", encoding="utf-8")

    _write_worker_files(contract, "R1-P1-T001")
    data = submit_task(root, "R1-P1-T001")
    assert data["status"] == "submitted"


def test_submit_ignores_legacy_snapshot_cache_entries(task_env):
    root = task_env["root"]
    contract = task_env["contract"]
    create_task(
        root, "文档修正", risk="low", allowed_paths=["src/**"], acceptance=_acceptance()
    )
    start_task(root, "R1-P1-T001")

    bundle = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T001"
    snapshot = bundle / "evidence" / "worktree-start.json"
    data = json.loads(snapshot.read_text(encoding="utf-8"))
    data[".pytest_cache/v/cache/legacy"] = [1, 1]
    data[".ruff_cache/0.17.6/legacy"] = [1, 1]
    snapshot.write_text(json.dumps(data), encoding="utf-8")
    (root / ".pytest_cache" / "v" / "cache").mkdir(parents=True)
    (root / ".pytest_cache" / "v" / "cache" / "legacy").write_text("changed", encoding="utf-8")
    (root / ".ruff_cache" / "0.17.6").mkdir(parents=True)
    (root / ".ruff_cache" / "0.17.6" / "legacy").write_text("changed", encoding="utf-8")

    _write_worker_files(contract, "R1-P1-T001")
    data = submit_task(root, "R1-P1-T001")
    assert data["status"] == "submitted"


def test_parallel_tasks_submit_without_cross_contamination(task_env):
    root = task_env["root"]
    contract = task_env["contract"]
    create_task(
        root, "源码任务", risk="low", allowed_paths=["src/**"], acceptance=_acceptance()
    )
    create_task(
        root, "文档任务", risk="low", allowed_paths=["docs/**"], acceptance=_acceptance()
    )
    start_task(root, "R1-P1-T001")
    start_task(root, "R1-P1-T002")

    (root / "src").mkdir()
    (root / "src" / "main.py").write_text("print('a')\n", encoding="utf-8")
    (root / "docs").mkdir()
    (root / "docs" / "guide.md").write_text("# guide\n", encoding="utf-8")

    _write_worker_files(contract, "R1-P1-T001")
    first = submit_task(root, "R1-P1-T001")
    assert first["status"] == "submitted"
    ownership = json.loads(
        (
            contract
            / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T001"
            / "evidence" / "ownership.json"
        ).read_text(encoding="utf-8")
    )
    assert ownership["isolated_from"] == {"docs/guide.md": "R1-P1-T002"}

    _write_worker_files(contract, "R1-P1-T002")
    second = submit_task(root, "R1-P1-T002")
    assert second["status"] == "submitted"
    ownership = json.loads(
        (
            contract
            / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T002"
            / "evidence" / "ownership.json"
        ).read_text(encoding="utf-8")
    )
    assert ownership["isolated_from"] == {"src/main.py": "R1-P1-T001"}


def test_single_task_out_of_bounds_still_rejected(task_env):
    root = task_env["root"]
    contract = task_env["contract"]
    create_task(
        root, "源码任务", risk="low", allowed_paths=["src/**"], acceptance=_acceptance()
    )
    start_task(root, "R1-P1-T001")
    (root / "outside.txt").write_text("越界\n", encoding="utf-8")
    _write_worker_files(contract, "R1-P1-T001")
    with pytest.raises(TaskError, match="allowed_paths"):
        submit_task(root, "R1-P1-T001")


def test_packet_process_paths_budget_and_entry_index(task_env):
    root = task_env["root"]
    (root / "src").mkdir()
    (root / "src" / "main.py").write_text("print('ok')\n", encoding="utf-8")
    create_task(
        root,
        "大任务",
        risk="low",
        effort="XL",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    text = packet_text(root, "R1-P1-T001")
    assert "## Process paths (explicit)" in text
    assert "handoff:" in text and "dev-record:" in text and "evidence:" in text
    assert "与 allowed_paths/forbidden 独立" in text
    assert "budget: files=60" in text
    assert "## Code entry index" in text
    assert "src/main.py" in text
    assert "mf context expand" in text
    assert "review_gate" in text


def test_packet_knowledge_does_not_match_foreign_same_name_task(task_env):
    import yaml

    from meta_flow import knowledge

    root = task_env["root"]
    contract = task_env["contract"]
    knowledge.add_knowledge(root, "term", "契约库=共享真相")
    knowledge.add_knowledge(
        root,
        "convention",
        "ptm-team 负责 ptm-tde；本 contract 只记录验证任务 T001",
    )
    knowledge.add_knowledge(
        root, "convention", "R1-P1-T001 必须走任务包和独立评审"
    )
    # 模拟从其他项目复制、未带 project 字段的历史知识
    knowledge_path = contract / "knowledge" / "KNOWLEDGE.yaml"
    data = yaml.safe_load(knowledge_path.read_text(encoding="utf-8"))
    for item in data["conventions"]:
        if "ptm-team" in str(item.get("text")):
            item.pop("project", None)
    knowledge_path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    create_task(
        root, "任务包验证", risk="low", delivery="demo", acceptance=_acceptance()
    )
    text = packet_text(root, "R1-P1-T001")
    assert "契约库=共享真相" in text
    assert "ptm-team 负责" not in text
    assert "R1-P1-T001 必须走任务包" in text


def test_submit_reads_local_dev_record_and_handoff_fallback(task_env):
    root = task_env["root"]
    create_task(
        root, "本地记录", risk="low", allowed_paths=["src/**"], acceptance=_acceptance()
    )
    start_task(root, "R1-P1-T001")
    (root / ".meta-flow" / "dev-records").mkdir(parents=True)
    (root / ".meta-flow" / "handoffs").mkdir(parents=True)
    (root / ".meta-flow" / "dev-records" / "R1-P1-T001.md").write_text(
        "# dev\n实现完成\n", encoding="utf-8"
    )
    (root / ".meta-flow" / "handoffs" / "R1-P1-T001.md").write_text(
        "# handoff\n完成\n", encoding="utf-8"
    )
    data = submit_task(root, "R1-P1-T001")
    assert data["status"] == "submitted"


def test_next_action_prioritizes_inflight_and_review_gate(task_env):
    from meta_flow import state

    root = task_env["root"]
    contract = task_env["contract"]
    result = create_task(
        root, "安装器改动", risk="high", legacy_separate_review=True,
        allowed_paths=["src/**"], acceptance=_acceptance()
    )
    task_id, review_id = result["task"], result["review_task"]

    start_task(root, task_id)
    current = state.refresh_current(contract)
    assert current["next_action"]["type"] == "follow_up_task"
    assert current["next_action"]["task"] == task_id

    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    current = state.refresh_current(contract)
    assert current["next_action"]["type"] == "review"
    assert current["next_action"]["task"] == review_id

    review_prompt = prompt_text(root, review_id)
    assert "PASS_WITH_RISK" in review_prompt
    assert "不得是实现者" in review_prompt


def test_allowed_path_dotfile_matches(task_env):
    root = task_env["root"]
    contract = task_env["contract"]
    create_task(
        root,
        "忽略规则",
        risk="low",
        allowed_paths=[".gitignore"],
        acceptance=_acceptance(),
    )
    start_task(root, "R1-P1-T001")
    (root / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
    _write_worker_files(contract, "R1-P1-T001")
    data = submit_task(root, "R1-P1-T001")
    assert data["status"] == "submitted"


def test_review_packet_embeds_reviewed_evidence(task_env):
    import subprocess

    root = task_env["root"]
    contract = task_env["contract"]
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    result = create_task(
        root,
        "安装器改动",
        risk="high",
        legacy_separate_review=True,
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("print('x')\n", encoding="utf-8")
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    start_task(root, review_id)

    text = packet_text(root, review_id, review=True)
    assert "REVIEW PACKET" in text
    assert "实现完成" in text
    assert "# handoff" in text
    assert "diff --git" in text
    assert "src/app.py" in text
    assert "(missing)" not in text

    target_bundle = (
        contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / f"T{task_id[-3:]}"
    )
    (target_bundle / "evidence" / "diff.patch").unlink()
    with pytest.raises(TaskError, match="diff"):
        packet_text(root, review_id, review=True)


def test_diff_includes_untracked_owned_files(task_env):
    import subprocess

    root = task_env["root"]
    contract = task_env["contract"]
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    create_task(
        root, "新增文件", risk="low", allowed_paths=["src/**"], acceptance=_acceptance()
    )
    start_task(root, "R1-P1-T001")
    (root / "src").mkdir()
    (root / "src" / "new.py").write_text("print('new')\n", encoding="utf-8")
    _write_worker_files(contract, "R1-P1-T001")
    submit_task(root, "R1-P1-T001")
    bundle = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T001"
    diff = (bundle / "evidence" / "diff.patch").read_text(encoding="utf-8")
    assert "src/new.py" in diff
    assert "new file mode" in diff or "--- /dev/null" in diff


def test_inactive_task_changes_rejected(task_env):
    root = task_env["root"]
    contract = task_env["contract"]
    create_task(
        root, "源码任务", risk="low", allowed_paths=["src/**"], acceptance=_acceptance()
    )
    start_task(root, "R1-P1-T001")
    (root / "src").mkdir()
    (root / "src" / "a.py").write_text("print('a')\n", encoding="utf-8")
    _write_worker_files(contract, "R1-P1-T001")
    submit_task(root, "R1-P1-T001")

    create_task(
        root, "文档任务", risk="low", allowed_paths=["docs/**"], acceptance=_acceptance()
    )
    start_task(root, "R1-P1-T002")
    # 非本任务、非活动（A 已提交且不与 B 重叠）的改动必须拒绝
    (root / "src" / "other.py").write_text("print('other')\n", encoding="utf-8")
    _write_worker_files(contract, "R1-P1-T002")
    with pytest.raises(TaskError, match="src/other.py"):
        submit_task(root, "R1-P1-T002")


def test_review_submit_requires_only_review_files(task_env):
    root = task_env["root"]
    contract = task_env["contract"]
    result = create_task(
        root, "安装器改动", risk="high", legacy_separate_review=True,
        allowed_paths=["src/**"], acceptance=_acceptance()
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)

    start_task(root, review_id)
    bundle = (
        contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / f"T{review_id[-3:]}"
    )
    (bundle / "review.md").write_text("# review\nverdict: PASS\n", encoding="utf-8")
    (bundle / "review-handoff.md").write_text(
        "# review handoff\nverdict: PASS\n", encoding="utf-8"
    )
    data = submit_task(root, review_id)
    assert data["status"] == "submitted"
    assert not (bundle / "handoff.md").exists()


def test_implement_submit_still_requires_handoff(task_env):
    root = task_env["root"]
    contract = task_env["contract"]
    create_task(
        root, "文档任务", risk="low", allowed_paths=["src/**"], acceptance=_acceptance()
    )
    start_task(root, "R1-P1-T001")
    bundle = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T001"
    (bundle / "dev-record.md").write_text("# dev\n完成\n", encoding="utf-8")
    with pytest.raises(TaskError, match="交接"):
        submit_task(root, "R1-P1-T001")


def test_rework_diff_keeps_original_task_changes(task_env):
    import subprocess

    root = task_env["root"]
    contract = task_env["contract"]
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    create_task(
        root, "返工证据", risk="low", allowed_paths=["src/**"], acceptance=_acceptance()
    )
    start_task(root, "R1-P1-T001")
    (root / "src").mkdir()
    (root / "src" / "first.py").write_text("print('first')\n", encoding="utf-8")
    _write_worker_files(contract, "R1-P1-T001")
    submit_task(root, "R1-P1-T001")

    reject_task(root, "R1-P1-T001", "证据需补")
    # 返工 start 会重置快照；证据 diff 仍必须覆盖返工前的 first.py
    start_task(root, "R1-P1-T001")
    (root / "src" / "second.py").write_text("print('second')\n", encoding="utf-8")
    _write_worker_files(contract, "R1-P1-T001")
    submit_task(root, "R1-P1-T001")

    bundle = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T001"
    diff = (bundle / "evidence" / "diff.patch").read_text(encoding="utf-8")
    assert "src/first.py" in diff
    assert "src/second.py" in diff


def _ledger_events(contract):
    return [
        json.loads(line)
        for line in (contract / "state" / "ledger.ndjson")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]


def _prepare_review(task_env, risk="medium"):
    root, contract = task_env["root"], task_env["contract"]
    result = create_task(
        root,
        "提交即回流",
        risk=risk,
        review_mode="independent",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    start_task(root, review_id)
    return root, contract, task_id, review_id


@pytest.mark.parametrize("risk", ["low", "medium", "high"])
def test_review_submit_needs_rework_auto_routes_without_manager(task_env, risk):
    """MFP-0038：review 提交 NEEDS_REWORK 即回流，高/中/低风险一致。"""
    root, contract, task_id, review_id = _prepare_review(task_env, risk)
    _write_review_files(
        contract,
        review_id,
        "NEEDS_REWORK",
        scope="in-scope",
        requires="none",
        items=("R1",),
    )
    submitted = submit_task(root, review_id)
    decision = submitted["rework_decision"]
    assert decision["auto"] is True
    _, task = load_task(root, task_id)
    assert task["status"] == "rework"
    assert task["next_owner"] == "worker"
    assert task["rework"]["review_task"] == review_id

    # manager accept 仅确认 verdict，不重复开单/重置状态
    accepted = accept_task(root, review_id, verdict="NEEDS_REWORK")
    assert accepted["rework_decision"]["already_routed"] is True
    _, task_after = load_task(root, task_id)
    assert task_after["status"] == "rework"
    events = _ledger_events(contract)
    assert (
        sum(
            1
            for event in events
            if event.get("event") == "task.rework.auto"
            and event.get("task") == task_id
        )
        == 1
    )
    assert any(
        event.get("event") == "review.verdict"
        and event.get("review_task") == review_id
        and event.get("auto") is True
        for event in events
    )


@pytest.mark.parametrize(
    "scope_line",
    [
        "> **rework_scope**: in-scope",
        "> __rework_scope__: in-scope",
        "> `rework_scope`: in-scope",
    ],
)
def test_rework_scope_wrapped_formats_route(task_env, scope_line):
    """MFP-0038：rework_scope 支持粗体/下划线/反引号。"""
    root, contract, task_id, review_id = _prepare_review(task_env)
    bundle = _write_review_files(
        contract,
        review_id,
        "NEEDS_REWORK",
        scope="in-scope",
        requires="none",
        items=("R1",),
    )
    handoff = bundle / "review-handoff.md"
    handoff.write_text(
        handoff.read_text(encoding="utf-8").replace(
            "> rework_scope: in-scope", scope_line
        ),
        encoding="utf-8",
    )
    submitted = submit_task(root, review_id)
    assert submitted["rework_decision"]["auto"] is True
    _, task = load_task(root, task_id)
    assert task["status"] == "rework"


@pytest.mark.parametrize(
    ("items_markdown", "expected"),
    [
        (["### R4（in-scope）整改", "### M1a(in-scope) 修复"], ["R4", "M1a"]),
        (
            [
                "| ID | 文件 | 要求 | 验收 |",
                "|---|---|---|---|",
                "| R4（in-scope） | src/app.py | 整改 | pytest |",
            ],
            ["R4"],
        ),
    ],
)
def test_rework_items_fullwidth_and_table(task_env, items_markdown, expected):
    """MFP-0038：必须整改项支持全角/无空格小节与表格。"""
    root, contract, task_id, review_id = _prepare_review(task_env)
    _write_review_files(
        contract,
        review_id,
        "NEEDS_REWORK",
        scope="in-scope",
        requires="none",
        items_markdown="\n".join(items_markdown),
    )
    submitted = submit_task(root, review_id)
    decision = submitted["rework_decision"]
    assert decision["auto"] is True
    assert decision["items"][: len(expected)] == expected
    _, task = load_task(root, task_id)
    assert task["status"] == "rework"


def test_review_submit_needs_rework_requires_summary(task_env):
    """MFP-0038：NEEDS_REWORK 缺 rework_summary 时不得提交。"""
    root, contract, task_id, review_id = _prepare_review(task_env)
    _write_review_files(
        contract,
        review_id,
        "NEEDS_REWORK",
        scope="in-scope",
        requires="none",
        summary={},
    )
    with pytest.raises(TaskError, match="rework_summary"):
        submit_task(root, review_id)
    _, task = load_task(root, task_id)
    assert task["status"] == "submitted"


def test_second_round_pass_clears_stale_rework_decision(task_env):
    root = task_env["root"]
    contract = task_env["contract"]
    result = create_task(
        root,
        "复审通过不误回流",
        risk="medium",
        legacy_separate_review=True,
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    start_task(root, review_id)
    _write_review_files(contract, review_id, "NEEDS_REWORK", scope="in-scope", requires="none")
    submit_task(root, review_id)
    accept_task(root, review_id, verdict="NEEDS_REWORK")

    rework_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)

    start_task(root, review_id)
    _write_review_files(contract, review_id, "PASS")
    submit_task(root, review_id)
    _path, review = load_task(root, review_id)
    assert review.get("rework_decision") is None

    accepted_review = accept_task(root, review_id, verdict="PASS")
    assert accepted_review.get("rework_decision") is None
    _path, target = load_task(root, task_id)
    assert target["status"] == "submitted"
    assert target["review_verdict"] == "PASS"
    assert target["rework"]["stale"] is True

    events = _ledger_events(contract)
    assert (
        sum(
            1
            for event in events
            if event.get("event") == "task.rework.auto" and event.get("task") == task_id
        )
        == 1
    )
    prompt = prompt_text(root, review_id)
    assert "自动回流" not in prompt


def test_document_task_review_packet_allows_empty_diff(task_env):
    root = task_env["root"]
    contract = task_env["contract"]
    result = create_task(
        root,
        "文档交付",
        kind="document",
        risk="high",
        legacy_separate_review=True,
        allowed_paths=["docs/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    start_task(root, review_id)
    text = packet_text(root, review_id, review=True)
    assert "## Diff" in text


def test_create_default_single_no_separate_review(task_env):
    """A1/T056：默认 single，中/高风险不再机械自动建 review 任务。"""
    root = task_env["root"]
    expected_modes = {"low": "manager", "medium": "independent", "high": "independent"}
    for risk in ("low", "medium", "high"):
        result = create_task(
            root,
            f"默认 {risk}",
            risk=risk,
            allowed_paths=["src/**"],
            acceptance=_acceptance(),
        )
        assert result["review_task"] is None
        _, task = load_task(root, result["task"])
        assert task.get("pipeline") is None
        assert task["review"]["mode"] == expected_modes[risk]
        assert task["review"]["separate"] is False
        assert task["review"]["legacy_separate_review"] is False


def test_explicit_review_mode_creates_separate_review(task_env):
    """A1：显式 --review-mode independent 仍创建独立评审卡（一版兼容）。"""
    root = task_env["root"]
    result = create_task(
        root,
        "显式独立评审",
        risk="medium",
        review_mode="independent",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    assert result["review_task"] == "R1-P1-T002"
    _, review = load_task(root, "R1-P1-T002")
    assert review["kind"] == "review"
    _, task = load_task(root, "R1-P1-T001")
    assert task["review"]["separate"] is True


def test_legacy_separate_review_switch_medium(task_env):
    """A1：--legacy-separate-review 恢复旧默认（中风险自动独立评审）。"""
    root = task_env["root"]
    result = create_task(
        root,
        "旧行为",
        risk="medium",
        legacy_separate_review=True,
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    assert result["review_task"] == "R1-P1-T002"
    _, task = load_task(root, "R1-P1-T001")
    assert task["review"]["legacy_separate_review"] is True


def test_pipeline_single_is_default(task_env):
    """A1：--pipeline single 等价默认（无 pipeline、无 review 卡）。"""
    root = task_env["root"]
    result = create_task(
        root,
        "single 显式",
        risk="medium",
        pipeline="single",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    assert result["review_task"] is None
    _, task = load_task(root, "R1-P1-T001")
    assert task.get("pipeline") is None


def test_pipeline_implement_review_template(task_env):
    """A2：implement-review 模板阶段/owner/gate/证据稳定。"""
    root = task_env["root"]
    result = create_task(
        root,
        "实现评审链",
        risk="medium",
        pipeline="implement-review",
        allowed_paths=["src/**", "docs/**"],
        acceptance=_acceptance(),
    )
    assert result["review_task"] is None
    _, task = load_task(root, "R1-P1-T001")
    pipeline = task["pipeline"]
    assert pipeline["template"] == "implement-review"
    assert pipeline["current_stage"] == "S1"
    s1, s2 = pipeline["stages"]
    assert (s1["id"], s1["kind"], s1["status"], s1["executor_role"]) == (
        "S1",
        "implement",
        "ready",
        "worker",
    )
    assert (s2["id"], s2["kind"], s2["status"], s2["executor_role"]) == (
        "S2",
        "review",
        "planned",
        "worker",
    )
    assert s1["allowed_paths"] == ["src/**", "docs/**"]
    assert s2["allowed_paths"] == []
    assert s2["review_scope"] == ["src/**", "docs/**"]
    assert s1["gate"]["criteria"] and s1["gate"]["evidence"]
    assert s2["gate"]["criteria"] and s2["gate"]["evidence"]


def test_pipeline_fix_verify_and_design_review_templates(task_env):
    """A2：fix-verify/design-review 模板 executor/gate 矩阵。"""
    root = task_env["root"]
    create_task(
        root,
        "修复验证链",
        risk="medium",
        pipeline="fix-verify",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    _, fix_task = load_task(root, "R1-P1-T001")
    stages = fix_task["pipeline"]["stages"]
    assert [(s["id"], s["kind"], s["executor_role"]) for s in stages] == [
        ("S1", "fix", "worker"),
        ("S2", "verify", "worker"),
    ]
    assert all(s["gate"]["criteria"] for s in stages)

    create_task(
        root,
        "设计评审链",
        kind="design",
        risk="medium",
        pipeline="design-review",
        allowed_paths=["specs/**"],
        acceptance=_acceptance(),
    )
    _, design_task = load_task(root, "R1-P1-T002")
    stages = design_task["pipeline"]["stages"]
    assert [(s["id"], s["kind"], s["executor_role"]) for s in stages] == [
        ("S1", "design", "designer"),
        ("S2", "review", "manager"),
    ]
    assert "禁止自审" in stages[1]["gate"]["criteria"][0]


def test_pipeline_release_template_and_legacy_release_steps(task_env):
    """A2：release 模板阶段矩阵；旧 release_steps 任务只读兼容。"""
    root = task_env["root"]
    steps = [
        {
            "step": "版本准备",
            "executor": "worker",
            "next_owner": "manager",
            "evidence": "pyproject.toml",
            "gate": "release check",
        },
        {
            "step": "发布评审",
            "executor": "manager",
            "next_owner": "maintainer",
            "evidence": "review-handoff.md",
            "gate": "用户发布授权",
        },
    ]
    create_task(
        root,
        "发布链",
        risk="medium",
        pipeline="release",
        release_version="1.3.3",
        release_steps=steps,
        evidence=["pyproject.toml"],
        allowed_paths=["pyproject.toml"],
        acceptance=_acceptance(),
    )
    _, pipeline_task = load_task(root, "R1-P1-T001")
    stages = pipeline_task["pipeline"]["stages"]
    assert [(s["id"], s["kind"], s["executor_role"]) for s in stages] == [
        ("S1", "prepare", "worker"),
        ("S2", "review", "manager"),
        ("S3", "publish", "maintainer"),
        ("S4", "smoke", "worker"),
        ("S5", "final-review", "manager"),
    ]
    assert pipeline_task["release_steps"] == steps

    create_task(
        root,
        "旧发布卡",
        risk="medium",
        release_version="1.3.3",
        release_steps=steps,
        evidence=["pyproject.toml"],
        allowed_paths=["pyproject.toml"],
        acceptance=_acceptance(),
    )
    _, legacy_task = load_task(root, "R1-P1-T002")
    assert legacy_task.get("pipeline") is None
    assert legacy_task["release_steps"] == steps
    assert legacy_task["release_version"] == "1.3.3"


def test_pipeline_review_submit_requires_round_update(task_env, monkeypatch):
    """T051 R2：pipeline review 阶段必须在本轮更新评审文件。"""
    from meta_flow import roles

    root, contract = task_env["root"], task_env["contract"]
    monkeypatch.setattr(
        roles, "current_session_id", lambda *args, **kwargs: "impl-session"
    )
    create_task(
        root,
        "评审轮次链",
        risk="medium",
        pipeline="implement-review",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id = "R1-P1-T001"
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    accept_task(root, task_id, verdict="PASS")

    # S2 start 前写旧 review 文件 → start 记录基线 → 不更新提交应拒绝
    _write_review_files(contract, task_id, "PASS")
    monkeypatch.setattr(
        roles, "current_session_id", lambda *args, **kwargs: "review-session"
    )
    start_task(root, task_id)
    with pytest.raises(TaskError, match="本轮未更新"):
        submit_task(root, task_id)

    _write_review_files(contract, task_id, "PASS", items=("R2",))
    submitted = submit_task(root, task_id)
    assert submitted["status"] == "submitted"
    accepted = accept_task(root, task_id, verdict="PASS")
    assert accepted["status"] == "accepted"


def test_review_submit_requires_round_update(task_env):
    """T051 R2：独立 review 任务多轮提交必须更新评审文件。"""
    root, contract = task_env["root"], task_env["contract"]
    result = create_task(
        root,
        "多轮评审",
        risk="high",
        legacy_separate_review=True,
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)

    _write_review_files(contract, review_id, "PASS")  # start 前写旧文件
    start_task(root, review_id)
    with pytest.raises(TaskError, match="本轮未更新"):
        submit_task(root, review_id)

    _write_review_files(contract, review_id, "PASS", items=("R2",))
    data = submit_task(root, review_id)
    assert data["status"] == "submitted"


def test_legacy_review_without_baseline_submits(task_env):
    """A1：旧 review 任务（无 review_baseline）只读兼容，不强制本轮更新。"""
    root, contract = task_env["root"], task_env["contract"]
    result = create_task(
        root,
        "旧评审卡",
        risk="high",
        legacy_separate_review=True,
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)

    review_yaml = (
        contract
        / "roadmap" / "R1" / "phases" / "P1" / "tasks" / f"T{review_id[-3:]}"
        / "TASK.yaml"
    )
    _write_review_files(contract, review_id, "PASS")
    start_task(root, review_id)
    # 模拟旧卡：start 后移除基线（旧工具不会写该字段）
    review_data = yaml.safe_load(review_yaml.read_text(encoding="utf-8"))
    review_data.pop("review_baseline", None)
    review_yaml.write_text(
        yaml.safe_dump(review_data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    data = submit_task(root, review_id)
    assert data["status"] == "submitted"


def test_design_review_pipeline_forbids_manager_self_review(task_env, monkeypatch):
    """T051 R4：design-review 的 manager 评审不得与设计阶段同一会话（自审）。"""
    from meta_flow import roles

    root, contract = task_env["root"], task_env["contract"]
    create_task(
        root,
        "设计评审自审",
        kind="design",
        risk="medium",
        pipeline="design-review",
        allowed_paths=["specs/**"],
        acceptance=_acceptance(),
    )
    task_id = "R1-P1-T001"
    monkeypatch.setattr(
        roles, "current_session_id", lambda *args, **kwargs: "designer-session"
    )
    monkeypatch.setenv("MF_ROLE", "designer")
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    accept_task(root, task_id, verdict="PASS")

    monkeypatch.setenv("MF_ROLE", "manager")
    with pytest.raises(TaskError, match="自审|同一会话"):
        start_task(root, task_id)

    monkeypatch.setattr(
        roles, "current_session_id", lambda *args, **kwargs: "manager-session"
    )
    started = start_task(root, task_id)
    assert started["status"] == "in_progress"
    _, task = load_task(root, task_id)
    assert task["pipeline"]["current_stage"] == "S2"
    assert task["pipeline"]["stages"][1]["status"] == "in_progress"


def test_chain_views_show_pipeline(task_env, monkeypatch, capsys):
    """A2：show/list/summary/graph 链视图输出稳定。"""
    from meta_flow import cli as cli_module
    from meta_flow import task as task_module

    root = task_env["root"]
    create_task(
        root,
        "链视图",
        risk="medium",
        pipeline="implement-review",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    graph_data = task_module.graph(root)
    node = next(item for item in graph_data["nodes"] if item["id"] == "R1-P1-T001")
    assert node["pipeline"]["template"] == "implement-review"
    assert [item["id"] for item in node["pipeline"]["stages"]] == ["S1", "S2"]
    summary_data = task_module.summary(root)
    chain = next(
        item for item in summary_data["pipelines"] if item["id"] == "R1-P1-T001"
    )
    assert chain["current_stage"] == "S1"
    assert [item["kind"] for item in chain["stages"]] == ["implement", "review"]

    monkeypatch.setattr(cli_module, "_effective_role", lambda args: ("manager", root))
    assert cli_module.main(["task", "graph", "--project-dir", str(root)]) == 0
    graph_out = capsys.readouterr().out
    assert "implement-review" in graph_out and "S1:implement/ready" in graph_out

    assert cli_module.main(["task", "summary", "--project-dir", str(root)]) == 0
    summary_out = capsys.readouterr().out
    assert "任务链:" in summary_out and "implement-review" in summary_out

    assert (
        cli_module.main(
            ["task", "show", "R1-P1-T001", "--stages", "--project-dir", str(root)]
        )
        == 0
    )
    stages_out = capsys.readouterr().out
    assert "pipeline: implement-review" in stages_out
    assert "* S1 implement status=ready" in stages_out
    assert "gate: 实现与自验 L1 完成" in stages_out


def test_rejected_rework_worker_denied_manager_override_records_ledger(
    task_env, monkeypatch
):
    """S4/S5：worker 对 rejected 拒绝；manager --manager-decision 恢复并写 ledger。"""
    from meta_flow import state

    root = task_env["root"]
    contract = task_env["contract"]
    result = create_task(
        root,
        "rejected 显式裁决",
        risk="medium",
        legacy_separate_review=True,
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    start_task(root, review_id)
    _write_review_files(
        contract, review_id, "NEEDS_REWORK", scope="in-scope", requires="none"
    )
    submit_task(root, review_id)
    accept_task(root, review_id, verdict="NEEDS_REWORK")
    reject_task(root, task_id, "manager 退回确认整改项")
    _, task = load_task(root, task_id)
    assert task["status"] == "rejected"

    review_bundle = (
        contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / f"T{review_id[-3:]}"
    )
    review_before = (review_bundle / "review-handoff.md").read_bytes()

    # S4：worker 明确拒绝，状态不变。
    with pytest.raises(TaskError, match="manager 显式裁决"):
        rework_task(root, task_id)
    _, task = load_task(root, task_id)
    assert task["status"] == "rejected"

    # --manager-decision 非 manager 角色拒绝。
    with pytest.raises(TaskError, match="只允许 manager"):
        rework_task(root, task_id, manager_decision=True, reason="越权恢复")

    # S5：manager 显式裁决 rejected → rework；lease/heartbeat 与 rework 摘要写入。
    monkeypatch.setenv("MF_ROLE", "manager")
    started = rework_task(
        root,
        task_id,
        manager_decision=True,
        reason="确认整改项在原范围内，恢复返工",
    )
    assert started["status"] == "in_progress"
    assert started["next_owner"] == "worker"
    assert started["lease"]["owner"] == "worker"
    assert started["rework"]["review_task"] == review_id
    assert started["rework"]["override"]["by"] == "manager"
    assert started["rework"]["override"]["reason"] == "确认整改项在原范围内，恢复返工"
    # 不改写历史 review（review.md/review-handoff.md bytes 不变）。
    assert (review_bundle / "review-handoff.md").read_bytes() == review_before

    events = [
        json.loads(line)
        for line in (contract / "state" / "ledger.ndjson")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    override = [item for item in events if item.get("event") == "task.rework.override"]
    assert override
    assert override[-1]["task"] == task_id
    assert override[-1]["review_task"] == review_id
    assert override[-1]["actor"] == "manager"
    assert override[-1]["reason"] == "确认整改项在原范围内，恢复返工"
    assert override[-1]["from"] == "rejected"
    assert override[-1]["to"] == "rework"
    assert any(
        item.get("event") == "task.rework"
        and item.get("task") == task_id
        and item.get("from") == "rejected"
        and item.get("to") == "in_progress"
        for item in events
    )
    summary = state.task_summary(contract)
    assert task_id not in summary["rework_tasks"]


def test_pipeline_review_stage_inherits_inputs_and_scope(task_env, monkeypatch):
    """A1：pipeline review 阶段继承任务 inputs 到 review_scope/review_inputs，
    只读（写路径为空）。"""
    from meta_flow import roles

    root, contract = task_env["root"], task_env["contract"]
    (contract / "specs").mkdir(parents=True, exist_ok=True)
    spec = contract / "specs" / "DP-PROBE-PIPE.md"
    spec.write_text("x\n", encoding="utf-8")
    monkeypatch.setattr(
        roles, "current_session_id", lambda *args, **kwargs: "impl-session"
    )
    create_task(
        root,
        "链式评审继承",
        risk="medium",
        pipeline="implement-review",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
        inputs={"specs": ["specs/DP-PROBE-PIPE.md"]},
    )
    task_id = "R1-P1-T001"
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    accept_task(root, task_id, verdict="PASS")

    monkeypatch.setattr(
        roles, "current_session_id", lambda *args, **kwargs: "review-session"
    )
    start_task(root, task_id)
    _, task = load_task(root, task_id)
    stage = task["pipeline"]["stages"][1]
    assert stage["id"] == "S2" and stage["kind"] == "review"
    assert "specs/DP-PROBE-PIPE.md" in stage["review_scope"]
    assert any(
        record.get("path") == "specs/DP-PROBE-PIPE.md"
        and record.get("mode") == "read-only"
        for record in stage["review_inputs"]
    )
    # 只读阶段不获得写路径。
    assert stage["allowed_paths"] == []


def test_task_check_rejects_shell_operators_and_redirects(task_env):
    """A2/N8：mf task check 不做 shell 透传（操作符/重定向/替换拒绝）。"""
    root = task_env["root"]
    command = "pytest -q tests/test_probe.py"
    result = create_task(
        root,
        "受控执行",
        kind="verify",
        risk="medium",
        allowed_paths=["evidence/**", "tests/**"],
        acceptance=[{"id": "A1", "method": "automated", "command": command}],
        verify=command,
    )
    verify_id = result["task"]
    start_task(root, verify_id)

    for bad in (
        ["pytest", "-q", "tests/test_probe.py", "&&", "rm", "-rf", "src"],
        "pytest -q tests/test_probe.py > out.log",
        "pytest -q tests/test_probe.py | cat",
        "pytest -q $(cat tests/test_probe.py)",
    ):
        with pytest.raises(TaskError, match="shell 操作符|透传"):
            check_task(root, verify_id, bad)


def test_verify_target_missing_identity_fail_closed(task_env):
    """A4/R8：verify 目标缺 implemented_by/session 时不得静默放行。"""
    root, contract = task_env["root"], task_env["contract"]
    command = "pytest -q tests/test_probe.py"
    result = create_task(
        root,
        "被测实现",
        risk="low",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    target_id = result["task"]
    start_task(root, target_id)
    _write_worker_files(contract, target_id)
    submit_task(root, target_id)
    accept_task(root, target_id, verdict="PASS")

    target_yaml = (
        contract
        / "roadmap" / "R1" / "phases" / "P1" / "tasks" / f"T{target_id[-3:]}"
        / "TASK.yaml"
    )
    target = yaml.safe_load(target_yaml.read_text(encoding="utf-8"))
    target.pop("implemented_by", None)
    target.pop("implemented_session_id", None)
    target_yaml.write_text(
        yaml.safe_dump(target, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )

    verify_result = create_task(
        root,
        "身份缺失验证",
        kind="verify",
        risk="medium",
        allowed_paths=["evidence/**", "tests/**"],
        acceptance=[{"id": "A1", "method": "automated", "command": command}],
        verify=command,
        depends_on=[target_id],
    )
    verify_id = verify_result["task"]
    verify_yaml = (
        contract
        / "roadmap" / "R1" / "phases" / "P1" / "tasks" / f"T{verify_id[-3:]}"
        / "TASK.yaml"
    )
    verify_data = yaml.safe_load(verify_yaml.read_text(encoding="utf-8"))
    verify_data["verifies"] = [target_id]
    verify_yaml.write_text(
        yaml.safe_dump(verify_data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    with pytest.raises(TaskError, match="实现者身份"):
        start_task(root, verify_id)

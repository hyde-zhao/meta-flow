"""任务链（pipeline）schema/状态机/guard/packet/state 回归（R3-P4-T050）。

覆盖：pipeline 可选 schema、阶段状态机、阶段感知 CLI 语义、阶段 lease/
heartbeat、ledger 事件、state rebuild、阶段 guard 边界与 review 独立性、
stage packet，以及 N1–N5/N7 负向场景（N6 旧任务兼容由 test_task.py 回归）。
"""

from __future__ import annotations

import json

import pytest
import yaml

from meta_flow import guard, roles, state
from meta_flow.cli import main
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.task import (
    TaskError,
    accept_task,
    create_task,
    heartbeat_task,
    load_task,
    packet_text,
    prompt_text,
    reject_task,
    release_task,
    rework_task,
    start_task,
    submit_task,
    validate_task,
    watch_task,
    withdraw_task,
)
from meta_flow.workspace import workspace_add_project, workspace_init


@pytest.fixture()
def env(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    install_root(root)
    workspace_init(root, "Demo")
    sub = root / "frontend"
    workspace_add_project(root, "frontend", "frontend")
    monkeypatch.setenv("MF_ROLE", "worker")
    return root, root / "demo-contract", sub


def _acceptance():
    return [{"id": "A1", "method": "artifact", "expect": "完成"}]


def _bundle(contract, task_id):
    return contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / f"T{task_id[-3:]}"


def _task_yaml(contract, task_id):
    return _bundle(contract, task_id) / "TASK.yaml"


def _edit_task(contract, task_id, mutator):
    path = _task_yaml(contract, task_id)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    mutator(data)
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    return data


def _write_worker_files(contract, task_id):
    bundle = _bundle(contract, task_id)
    (bundle / "dev-record.md").write_text("# dev\n实现完成\n", encoding="utf-8")
    (bundle / "handoff.md").write_text("# handoff\n完成\n", encoding="utf-8")
    return bundle


def _write_review_files(contract, task_id, verdict, *, items=("R1",)):
    bundle = _bundle(contract, task_id)
    (bundle / "review.md").write_text(f"# review\nverdict: {verdict}\n", encoding="utf-8")
    lines = [
        f"# review handoff\n> verdict: {verdict}",
        "> rework_scope: in-scope",
        "> rework_requires: none",
        "",
        "## 必须整改项",
        "",
        "| ID | 文件/行 | 要求 | 验收方法 |",
        "|---|---|---|---|",
    ]
    for item in items:
        lines.append(f"| {item} | src/app.py:1 | 整改 | pytest |")
    if verdict == "NEEDS_REWORK":
        lines.extend(
            [
                "> rework_summary:",
                ">   reason: 整改项未满足验收",
                ">   risk: 不整改则验收无法通过",
                ">   impact: 交付不满足验收标准",
                ">   expectation: 整改后满足验收并可复审",
            ]
        )
    (bundle / "review-handoff.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return bundle


def _ledger(contract):
    path = contract / "state" / "ledger.ndjson"
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _create_pipeline_task(
    root, contract, *, pipeline="implement-review", risk="low"
):
    return create_task(
        root,
        "链任务",
        risk=risk,
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
        pipeline=pipeline,
    )


def _impersonate(monkeypatch, session, owner):
    monkeypatch.setattr(roles, "current_session_id", lambda *a, **k: session)
    monkeypatch.setenv("MF_WORKER_ID", owner)


def _stage(task, stage_id):
    for item in (task.get("pipeline") or {}).get("stages") or []:
        if str(item.get("id")) == stage_id:
            return item
    return None


def test_create_pipeline_schema(env):
    """A1：pipeline 可选 schema；默认 single 不建 review 子任务。"""
    root, contract, _sub = env
    result = _create_pipeline_task(root, contract)
    task_id = result["task"]
    assert result["review_task"] is None
    _, task = load_task(root, task_id)
    pipeline = task["pipeline"]
    assert pipeline["template"] == "implement-review"
    assert [item["id"] for item in pipeline["stages"]] == ["S1", "S2"]
    assert pipeline["stages"][0]["status"] == "ready"
    assert pipeline["stages"][0]["allowed_paths"] == ["src/**"]
    assert pipeline["stages"][1]["status"] == "planned"
    assert pipeline["stages"][1]["allowed_paths"] == []
    assert pipeline["stages"][1]["review_scope"] == ["src/**"]
    events = _ledger(contract)
    assert any(
        event.get("event") == "pipeline.created" and event.get("task") == task_id
        for event in events
    )
    with pytest.raises(TaskError, match="未知 pipeline 模板"):
        create_task(
            root,
            "坏模板",
            risk="low",
            delivery="frontend",
            allowed_paths=["src/**"],
            acceptance=_acceptance(),
            pipeline="nope",
        )
    # 旧任务（无 pipeline）validate 不报错（N6 兼容）
    old = create_task(
        root,
        "旧任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    result = validate_task(root, old["task"])
    assert result["ok"] is True


def test_pipeline_full_flow_and_stage_ledger(env, monkeypatch):
    """A1/A3：实现→评审→链验收；阶段 lease/ledger/独立性与任务 acceptance 唯一。"""
    root, contract, _sub = env
    _impersonate(monkeypatch, "sess-impl", "worker-impl")
    result = _create_pipeline_task(root, contract)
    task_id = result["task"]

    started = start_task(root, task_id)
    assert started["status"] == "in_progress"
    assert started["next_owner"] == "worker"
    stage1 = _stage(started, "S1")
    assert stage1["status"] == "in_progress"
    assert stage1["lease"]["session_id"] == "sess-impl"

    heartbeat = heartbeat_task(root, task_id, state="working", step="impl")
    assert heartbeat["stage"] == "S1"
    assert heartbeat["stage_kind"] == "implement"
    assert heartbeat["stage_round"] == 0

    _write_worker_files(contract, task_id)
    submitted = submit_task(root, task_id)
    assert submitted["status"] == "submitted"
    assert submitted["next_owner"] == "manager"
    assert _stage(submitted, "S1")["status"] == "submitted"
    assert submitted["implemented_session_id"] == "sess-impl"

    accepted = accept_task(root, task_id, verdict="PASS")
    assert accepted["status"] == "in_progress"
    assert accepted["next_owner"] == "worker"
    assert accepted["pipeline"]["current_stage"] == "S2"
    assert _stage(accepted, "S1")["status"] == "passed"
    assert accepted.get("acceptance_verdict") is None  # 链级验收尚未发生

    # N3：同一 session/owner 不能开始 review 阶段
    with pytest.raises(TaskError, match="同一会话|独立"):
        start_task(root, task_id)
    _impersonate(monkeypatch, "sess-review", "worker-review")
    started2 = start_task(root, task_id)
    assert started2["pipeline"]["current_stage"] == "S2"
    stage2 = _stage(started2, "S2")
    assert stage2["status"] == "in_progress"
    assert stage2["independence"]["session_id"] == "sess-review"

    _write_review_files(contract, task_id, "PASS")
    submitted2 = submit_task(root, task_id)
    assert submitted2["next_owner"] == "manager"
    assert _stage(submitted2, "S2")["status"] == "submitted"

    final = accept_task(root, task_id, verdict="PASS")
    assert final["status"] == "accepted"
    assert final["acceptance_verdict"] == "PASS"
    assert _stage(final, "S2")["status"] == "passed"
    assert final["acceptance"] == _acceptance()  # 任务 acceptance 唯一、未被替换

    events = _ledger(contract)
    names = {event.get("event") for event in events}
    assert {"stage.started", "stage.submitted", "stage.verdict", "pipeline.accepted"} <= names
    assert any(
        event.get("event") == "stage.verdict"
        and event.get("stage") == "S2"
        and event.get("to") == "passed"
        for event in events
    )


def test_pipeline_rework_round_and_rounds(env, monkeypatch):
    """A1：review NEEDS_REWORK 回到实现阶段 round+1；rework 命令开始阶段返工。"""
    root, contract, _sub = env
    _impersonate(monkeypatch, "sess-impl", "worker-impl")
    result = _create_pipeline_task(root, contract)
    task_id = result["task"]

    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    accept_task(root, task_id, verdict="PASS")

    _impersonate(monkeypatch, "sess-review", "worker-review")
    start_task(root, task_id)
    _write_review_files(contract, task_id, "NEEDS_REWORK", items=("R1", "R2"))
    submit_task(root, task_id)

    rejected = accept_task(root, task_id, verdict="NEEDS_REWORK")
    assert rejected["status"] == "rework"
    assert rejected["next_owner"] == "worker"
    assert rejected["pipeline"]["current_stage"] == "S1"
    stage1 = _stage(rejected, "S1")
    assert stage1["status"] == "ready"
    assert stage1["round"] == 1
    assert _stage(rejected, "S2")["status"] == "failed"
    assert rejected["rework"]["items"] == ["R1", "R2"]
    rounds = rejected["pipeline"]["rounds"]
    assert rounds[-1]["stage"] == "S2" and rounds[-1]["verdict"] == "NEEDS_REWORK"

    # start 不得用于 NEEDS_REWORK 回流；必须 mf task rework
    with pytest.raises(TaskError, match="mf task rework"):
        start_task(root, task_id)
    _impersonate(monkeypatch, "sess-impl", "worker-impl")
    reworked = rework_task(root, task_id)
    assert reworked["status"] == "in_progress"
    assert reworked["pipeline"]["current_stage"] == "S1"
    assert _stage(reworked, "S1")["status"] == "in_progress"
    assert _stage(reworked, "S1")["round"] == 1

    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    accept_task(root, task_id, verdict="PASS")
    _impersonate(monkeypatch, "sess-review-2", "worker-review-2")
    start_task(root, task_id)
    _write_review_files(contract, task_id, "PASS")
    submit_task(root, task_id)
    final = accept_task(root, task_id, verdict="PASS")
    assert final["status"] == "accepted"
    assert _stage(final, "S1")["round"] == 1


def test_pipeline_blocked_withdraw_release(env, monkeypatch):
    """A1：阶段 BLOCKED 转 manager；withdraw/release 阶段感知。"""
    root, contract, _sub = env
    _impersonate(monkeypatch, "sess-impl", "worker-impl")
    result = _create_pipeline_task(root, contract)
    task_id = result["task"]
    start_task(root, task_id)
    bundle = _write_worker_files(contract, task_id)
    (bundle / "handoff.md").write_text("# handoff\n结论: BLOCKED\n", encoding="utf-8")
    blocked = submit_task(root, task_id)
    assert blocked["status"] == "blocked"
    assert blocked["next_owner"] == "manager"
    assert _stage(blocked, "S1")["status"] == "blocked"

    released = release_task(root, task_id, reason="manager 裁决继续")
    assert released["status"] == "ready"
    assert released["next_owner"] == "worker"
    assert _stage(released, "S1")["status"] == "ready"
    assert released["lease"] is None

    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    withdrawn = withdraw_task(root, task_id, reason="补充证据")
    assert withdrawn["status"] == "in_progress"
    assert _stage(withdrawn, "S1")["status"] == "in_progress"
    assert withdrawn["withdraw_count"] == 1
    assert _stage(withdrawn, "S1")["lease"]["session_id"] == "sess-impl"


def test_accept_requires_task_acceptance_n4(env, monkeypatch):
    """N4：阶段 gate 不能冒充任务验收；任务 acceptance 为空时拒绝链验收。"""
    root, contract, _sub = env
    _impersonate(monkeypatch, "sess-impl", "worker-impl")
    result = _create_pipeline_task(root, contract)
    task_id = result["task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    accept_task(root, task_id, verdict="PASS")

    # 手工删除任务 acceptance（模拟用阶段 gate 替代验收）
    _edit_task(contract, task_id, lambda data: data.update({"acceptance": []}))
    _impersonate(monkeypatch, "sess-review", "worker-review")
    start_task(root, task_id)
    _write_review_files(contract, task_id, "PASS")
    submit_task(root, task_id)
    with pytest.raises(TaskError, match="acceptance|验收"):
        accept_task(root, task_id, verdict="PASS")
    _, task = load_task(root, task_id)
    assert task["status"] == "submitted"


def test_illegal_stage_transitions_n5(env, monkeypatch):
    """N5：跳过阶段/非法状态迁移一律拒绝（fail-closed）。"""
    root, contract, _sub = env
    _impersonate(monkeypatch, "sess-impl", "worker-impl")
    result = _create_pipeline_task(root, contract)
    task_id = result["task"]

    with pytest.raises(TaskError, match="不能 submit|先 mf task start"):
        submit_task(root, task_id)
    start_task(root, task_id)
    with pytest.raises(TaskError, match="不能 accept"):
        accept_task(root, task_id, verdict="PASS")

    # 手工跳过 S1：S1 planned、S2 ready、current=S2
    def skip_first(data):
        pipeline = data["pipeline"]
        pipeline["current_stage"] = "S2"
        pipeline["stages"][0]["status"] = "planned"
        pipeline["stages"][1]["status"] = "ready"

    _edit_task(contract, task_id, skip_first)
    with pytest.raises(TaskError, match="不能跳过阶段|校验失败"):
        start_task(root, task_id)
    result = validate_task(root, task_id)
    assert result["ok"] is False

    # 对已 passed 阶段 rework：直接调用 rework 拒绝（任务不在 rework）
    _, task = load_task(root, task_id)
    assert task["pipeline"]["stages"][0]["status"] == "planned"
    with pytest.raises(TaskError, match="pipeline 校验失败|不能.*rework"):
        rework_task(root, task_id)


def test_validate_inv1_scope_errors(env):
    """A1/A6：INV-1 阶段不得扩大任务 allowed_paths；validate 阻断。"""
    root, contract, _sub = env
    result = _create_pipeline_task(root, contract)
    task_id = result["task"]
    ok = validate_task(root, task_id)
    assert ok["ok"] is True

    def expand_scope(data):
        data["pipeline"]["stages"][0]["allowed_paths"] = ["tests/**"]

    _edit_task(contract, task_id, expand_scope)
    result = validate_task(root, task_id)
    assert result["ok"] is False
    assert any("超出任务 allowed_paths" in error for error in result["errors"])
    with pytest.raises(TaskError, match="pipeline 校验失败"):
        start_task(root, task_id)


def test_state_rebuild_stage_drift_n7(env, monkeypatch):
    """N7：手工改阶段状态 → reconcile 报错；state rebuild 以 ledger 为准。"""
    root, contract, _sub = env
    _impersonate(monkeypatch, "sess-impl", "worker-impl")
    result = _create_pipeline_task(root, contract)
    task_id = result["task"]
    start_task(root, task_id)
    assert state.reconcile(contract) == []

    def tamper(data):
        data["pipeline"]["stages"][0]["status"] = "submitted"

    _edit_task(contract, task_id, tamper)
    issues = state.reconcile(contract)
    assert any("阶段" in issue and "ledger" in issue for issue in issues)
    rebuilt = state.rebuild(contract)
    assert "counts" in rebuilt
    events = _ledger(contract)
    assert any(
        event.get("event") == "stage.reconcile"
        and event.get("task") == task_id
        and event.get("to") == "submitted"
        for event in events
    )
    assert state.reconcile(contract) == []
    # 幂等：再次 rebuild 不再追加 stage.reconcile
    count = sum(1 for event in _ledger(contract) if event.get("event") == "stage.reconcile")
    state.rebuild(contract)
    again = sum(1 for event in _ledger(contract) if event.get("event") == "stage.reconcile")
    assert again == count


def test_guard_stage_paths_and_readonly(env, monkeypatch):
    """A3/N1/N2：当前阶段 allowed_paths 放行；阶段并集不放行；review 只读。"""
    root, contract, sub = env
    _impersonate(monkeypatch, "sess-impl", "worker-impl")
    custom = {
        "id": "R1-P1-T001",
        "pipeline": {
            "template": "custom",
            "current_stage": "S1",
            "stages": [
                {
                    "id": "S1",
                    "kind": "implement",
                    "owner_role": "worker",
                    "executor_role": "worker",
                    "status": "ready",
                    "allowed_paths": ["src/**"],
                    "review_scope": [],
                    "gate": {},
                    "lease": None,
                    "evidence": [],
                    "verdict": None,
                    "round": 0,
                },
                {
                    "id": "S2",
                    "kind": "prepare",
                    "owner_role": "worker",
                    "executor_role": "worker",
                    "status": "planned",
                    "allowed_paths": ["tests/**"],
                    "review_scope": [],
                    "gate": {},
                    "lease": None,
                    "evidence": [],
                    "verdict": None,
                    "round": 0,
                },
            ],
            "rounds": [],
        },
    }
    result = create_task(
        root,
        "阶段并集",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**", "tests/**"],
        acceptance=_acceptance(),
        from_data=custom,
    )
    task_id = result["task"]
    src_file = sub / "src" / "app.py"
    tests_file = sub / "tests" / "test_app.py"
    src_file.parent.mkdir(parents=True, exist_ok=True)
    tests_file.parent.mkdir(parents=True, exist_ok=True)
    src_file.write_text("x\n", encoding="utf-8")
    tests_file.write_text("y\n", encoding="utf-8")
    start_task(root, task_id)

    def payload(tool, path):
        return {
            "tool_name": tool,
            "cwd": str(sub),
            "tool_input": {"file_path": str(path)},
        }

    # S1 允许 src/**
    assert guard.pretool_decision(payload("Write", src_file)) is None
    denied = guard.pretool_decision(payload("Write", tests_file))
    assert denied is not None
    assert "allowed_paths" in denied["hookSpecificOutput"]["permissionDecisionReason"]

    # S1 implement 阶段可写 dev-record，不可写 review.md（阶段流程文件边界）
    bundle = _bundle(contract, task_id)
    assert guard.pretool_decision(payload("Write", bundle / "dev-record.md")) is None
    assert (
        guard.pretool_decision(payload("Write", bundle / "review.md")) is not None
    )

    # 推进到 S2（allowed tests/**），阶段并集不放行：S1 的 src 不再可写
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    accept_task(root, task_id, verdict="PASS")
    _impersonate(monkeypatch, "sess-impl", "worker-impl")
    start_task(root, task_id)
    assert guard.pretool_decision(payload("Write", tests_file)) is None
    denied = guard.pretool_decision(payload("Write", src_file))
    assert denied is not None
    assert "allowed_paths" in denied["hookSpecificOutput"]["permissionDecisionReason"]


def test_guard_review_stage_readonly_and_scope(env, monkeypatch):
    """A3/N1：review 阶段交付库写拒绝；review_scope 只读放行。"""
    root, contract, sub = env
    _impersonate(monkeypatch, "sess-impl", "worker-impl")
    result = _create_pipeline_task(root, contract)
    task_id = result["task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    accept_task(root, task_id, verdict="PASS")

    _impersonate(monkeypatch, "sess-review", "worker-review")
    start_task(root, task_id)
    src_file = sub / "src" / "app.py"
    src_file.parent.mkdir(parents=True, exist_ok=True)
    src_file.write_text("x\n", encoding="utf-8")

    def payload(tool, path):
        return {
            "tool_name": tool,
            "cwd": str(sub),
            "tool_input": {"file_path": str(path)},
        }

    # 读 review_scope（实现阶段 allowed）放行；写实现代码拒绝
    assert guard.pretool_decision(payload("Read", src_file)) is None
    denied = guard.pretool_decision(payload("Write", src_file))
    assert denied is not None
    # review 阶段可写 review.md / review-handoff.md，不可写 dev-record.md
    bundle = _bundle(contract, task_id)
    assert guard.pretool_decision(payload("Write", bundle / "review.md")) is None
    assert (
        guard.pretool_decision(payload("Write", bundle / "review-handoff.md")) is None
    )
    assert (
        guard.pretool_decision(payload("Write", bundle / "dev-record.md"))
        is not None
    )


def test_stage_packet_and_cli(env, monkeypatch, capsys):
    """A4：stage packet 只含链摘要 + 当前/指定阶段；CLI --stage/--stages。"""
    root, contract, _sub = env
    _impersonate(monkeypatch, "sess-impl", "worker-impl")
    monkeypatch.chdir(root)
    monkeypatch.delenv("MF_ROLE", raising=False)
    result = _create_pipeline_task(root, contract)
    task_id = result["task"]

    text = packet_text(root, task_id)
    assert "## Pipeline" in text
    assert "template: implement-review" in text
    assert "stage: S1 kind=implement" in text
    assert "- src/**" in text
    assert "## Stage gate" in text
    assert "## Acceptance" in text

    stage_text = packet_text(root, task_id, stage="S2")
    assert "stage: S2 kind=review" in stage_text
    assert "## Stage review_scope" in stage_text
    assert "review/verify 阶段只读" in stage_text

    with pytest.raises(TaskError, match="不存在阶段"):
        packet_text(root, task_id, stage="S9")

    capsys.readouterr()
    assert main(["task", "show", task_id, "--stages", "--project-dir", str(root)]) == 0
    out = capsys.readouterr().out
    assert "S1 implement" in out and "S2 review" in out
    assert main(["task", "show", task_id, "--packet", "--stage", "S2", "--project-dir", str(root)]) == 0
    assert "stage: S2 kind=review" in capsys.readouterr().out


def test_watch_stage_interface(env, monkeypatch):
    """A1/watch 接口：stage 字段与 --until-stage 阶段终态。

    T053 R1 语义：目标阶段 passed（链已终态）→ classification=terminal、exit 0。
    """
    root, contract, _sub = env
    _impersonate(monkeypatch, "sess-impl", "worker-impl")
    result = _create_pipeline_task(root, contract)
    task_id = result["task"]
    start_task(root, task_id)
    snapshot = watch_task(
        root,
        task_id,
        timeout=0,
        interval=0,
        agents_fetcher=lambda: {"available": False, "items": [], "error": None},
    )
    assert snapshot["stage"]["id"] == "S1"
    assert snapshot["stage"]["status"] == "in_progress"

    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    accept_task(root, task_id, verdict="PASS")
    done = watch_task(
        root,
        task_id,
        timeout=0,
        interval=0,
        until_stage="S1",
        agents_fetcher=lambda: {"available": False, "items": [], "error": None},
    )
    assert done["classification"] == "terminal"
    assert done["exit_code"] == 0
    with pytest.raises(TaskError, match="没有 pipeline|不存在阶段"):
        watch_task(root, task_id, until_stage="S9", timeout=0, interval=0)


def test_prompt_pipeline_and_rework(env, monkeypatch):
    """A1：pipeline prompt 阶段/责任与 rework 指引。"""
    root, contract, _sub = env
    _impersonate(monkeypatch, "sess-impl", "worker-impl")
    result = _create_pipeline_task(root, contract)
    task_id = result["task"]
    prompt = prompt_text(root, task_id)
    assert "responsible_agent: worker" in prompt
    assert "stage: S1 kind=implement" in prompt
    assert "mf task start" in prompt

    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    accept_task(root, task_id, verdict="PASS")
    _impersonate(monkeypatch, "sess-review", "worker-review")
    start_task(root, task_id)
    prompt = prompt_text(root, task_id)
    assert "review" in prompt
    assert "只读" in prompt


def test_pipeline_stage_identity_binding_m2(env, monkeypatch):
    """M2：阶段命令/流程文件写绑定阶段会话；实现者会话不能接管评审阶段。"""
    root, contract, sub = env
    _impersonate(monkeypatch, "sess-impl", "worker-impl")
    result = _create_pipeline_task(root, contract)
    task_id = result["task"]

    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    # 其他 worker 会话（非 start 会话）不能提交实现阶段
    _impersonate(monkeypatch, "sess-other", "worker-other")
    with pytest.raises(TaskError, match="由会话|不得 submit"):
        submit_task(root, task_id)
    _impersonate(monkeypatch, "sess-impl", "worker-impl")
    submit_task(root, task_id)
    accept_task(root, task_id, verdict="PASS")

    _impersonate(monkeypatch, "sess-review", "worker-review")
    start_task(root, task_id)
    bundle = _bundle(contract, task_id)

    def payload(tool, path):
        return {
            "tool_name": tool,
            "cwd": str(sub),
            "tool_input": {"file_path": str(path)},
        }

    # 评审阶段租约属于评审者，guard 在筛选活动任务时即排除实现者。
    review_write = payload("Write", bundle / "review.md")
    _impersonate(monkeypatch, "sess-impl", "worker-impl")
    decision = guard.pretool_decision(review_write)
    assert decision is not None
    output = decision["hookSpecificOutput"]
    assert output["permissionDecision"] == "deny"
    assert "worker 只能写自己 in_progress 或 blocked 上报任务的 bundle" in output["permissionDecisionReason"]
    # 实现者会话不能代提交评审阶段
    with pytest.raises(TaskError, match="由会话|不得 submit"):
        submit_task(root, task_id)

    _impersonate(monkeypatch, "sess-review", "worker-review")
    assert guard.pretool_decision(review_write) is None
    _write_review_files(contract, task_id, "PASS")
    submit_task(root, task_id)

    # 实现者会话不能代撤回；评审者会话可以撤回
    _impersonate(monkeypatch, "sess-impl", "worker-impl")
    with pytest.raises(TaskError, match="由会话|不得代撤回"):
        withdraw_task(root, task_id, reason="实现者会话试图代撤回")
    _impersonate(monkeypatch, "sess-review", "worker-review")
    withdrawn = withdraw_task(root, task_id, reason="评审者补充证据")
    assert withdrawn["status"] == "in_progress"
    assert _stage(withdrawn, "S2")["status"] == "in_progress"


def test_pipeline_review_start_requires_implemented_identity_m2(env, monkeypatch):
    """M2：review/verify start 要求实现者身份存在；缺失 fail-closed。"""
    root, contract, _sub = env
    _impersonate(monkeypatch, "sess-impl", "worker-impl")
    result = _create_pipeline_task(root, contract)
    task_id = result["task"]

    def advance(data):
        data["pipeline"]["stages"][0]["status"] = "passed"
        data["pipeline"]["stages"][1]["status"] = "ready"
        data["pipeline"]["current_stage"] = "S2"
        data["status"] = "in_progress"
        data["next_owner"] = "worker"

    _edit_task(contract, task_id, advance)
    _impersonate(monkeypatch, "sess-review", "worker-review")
    with pytest.raises(TaskError, match="实现者身份"):
        start_task(root, task_id)


def test_accept_advance_state_reconcile_m3(env, monkeypatch):
    """M3：accept PASS 推进阶段后 state.reconcile 为空；rebuild 幂等。"""
    root, contract, _sub = env
    _impersonate(monkeypatch, "sess-impl", "worker-impl")
    result = _create_pipeline_task(root, contract)
    task_id = result["task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    accepted = accept_task(root, task_id, verdict="PASS")
    assert accepted["status"] == "in_progress"
    assert accepted["lease"] is None
    assert _stage(accepted, "S2")["status"] == "ready"
    assert state.reconcile(contract) == []
    state.rebuild(contract)
    assert state.reconcile(contract) == []

    def drift_events():
        return [
            event
            for event in _ledger(contract)
            if event.get("event") in {"task.reconcile", "stage.reconcile"}
        ]

    first = drift_events()
    state.rebuild(contract)
    assert drift_events() == first


def test_pipeline_maintainer_stage_role_m4(env, monkeypatch):
    """M4：worker 不能执行 maintainer 的 publish 阶段；maintainer 允许。"""
    root, contract, _sub = env
    _impersonate(monkeypatch, "sess-prep", "worker-prep")
    result = create_task(
        root,
        "发布链",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
        pipeline="release",
    )
    task_id = result["task"]

    start_task(root, task_id)  # S1 prepare(worker)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    accept_task(root, task_id, verdict="PASS")  # -> S2 review(manager)

    # worker 不得执行 manager 评审阶段
    with pytest.raises(TaskError, match="manager"):
        start_task(root, task_id)

    monkeypatch.setenv("MF_ROLE", "manager")
    _impersonate(monkeypatch, "sess-mgr", "manager-1")
    start_task(root, task_id)
    _write_review_files(contract, task_id, "PASS")
    submit_task(root, task_id)
    accept_task(root, task_id, verdict="PASS")  # -> S3 publish(maintainer)

    monkeypatch.setenv("MF_ROLE", "worker")
    with pytest.raises(TaskError, match="maintainer"):
        start_task(root, task_id)
    with pytest.raises(TaskError, match="maintainer"):
        submit_task(root, task_id)

    monkeypatch.setenv("MF_ROLE", "maintainer")
    _impersonate(monkeypatch, "sess-maint", "maint-1")
    started = start_task(root, task_id)
    assert _stage(started, "S3")["status"] == "in_progress"


def test_validate_stage_kind_executor_m4(env):
    """M4：自定义 design 阶段 executor=worker 在创建/validate/start 拒绝。"""
    root, _contract, _sub = env
    custom = {
        "id": "R1-P1-T001",
        "pipeline": {
            "template": "custom",
            "current_stage": "S1",
            "stages": [
                {
                    "id": "S1",
                    "kind": "design",
                    "owner_role": "worker",
                    "executor_role": "worker",
                    "status": "ready",
                    "allowed_paths": ["src/**"],
                    "review_scope": [],
                    "gate": {},
                    "lease": None,
                    "evidence": [],
                    "verdict": None,
                    "round": 0,
                }
            ],
            "rounds": [],
        },
    }
    with pytest.raises(TaskError, match="executor_role"):
        create_task(
            root,
            "design 配错",
            risk="low",
            delivery="frontend",
            allowed_paths=["src/**"],
            acceptance=_acceptance(),
            from_data=custom,
        )


def test_pipeline_reject_fail_closed_m5(env, monkeypatch):
    """M5：pipeline submitted 任务 reject 明确拒绝且卡片不变；accept 可恢复。"""
    root, contract, _sub = env
    _impersonate(monkeypatch, "sess-impl", "worker-impl")
    result = _create_pipeline_task(root, contract)
    task_id = result["task"]
    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)
    with pytest.raises(TaskError, match="pipeline|accept|release"):
        reject_task(root, task_id, "测试拒绝")
    _, task = load_task(root, task_id)
    assert task["status"] == "submitted"
    assert _stage(task, "S1")["status"] == "submitted"
    # 明确可恢复路径：submitted 阶段走 accept，不留下不可恢复状态
    recovered = accept_task(root, task_id, verdict="PASS")
    assert recovered["status"] == "in_progress"
    assert recovered["pipeline"]["current_stage"] == "S2"

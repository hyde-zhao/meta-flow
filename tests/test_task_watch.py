"""R3-P4-T007 / R3-P4-T052：mf task heartbeat / mf task watch。

覆盖 DP-R3-P4-1.3.3 §A：终态集合、classification、退出码矩阵、
--until-terminal/--until-stage（T051 R1）与 rework 后 heartbeat/lease 一致性。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from meta_flow import task
from meta_flow.cli import main
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.task import (
    TaskError,
    accept_task,
    create_task,
    heartbeat_task,
    load_task,
    rework_task,
    start_task,
    submit_task,
    watch_task,
)
from meta_flow.workspace import workspace_add_project, workspace_init


def _acceptance():
    return [{"id": "A1", "method": "artifact", "expect": "完成"}]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    install_root(root)
    workspace_init(root, "Demo")
    contract = root / "demo-contract"
    sub = root / "frontend"
    workspace_add_project(root, "frontend", "frontend")
    claude = tmp_path / "claude-projects"
    monkeypatch.setenv("MF_CLAUDE_PROJECTS_DIR", str(claude))
    monkeypatch.chdir(sub)
    monkeypatch.setenv("MF_ROLE", "worker")
    monkeypatch.setenv("MF_WORKER_ID", "w-test")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-watch")
    return {
        "root": root,
        "contract": contract,
        "sub": sub,
        "claude": claude,
        "tmp": tmp_path,
    }


def _create(env, *, risk="low", wave="W1", pipeline=None):
    result = create_task(
        env["root"],
        "heartbeat/watch 测试",
        risk=risk,
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
        wave=wave,
        pipeline=pipeline,
    )
    return result["task"]


def _start(env, **kwargs):
    task_id = _create(env, **kwargs)
    start_task(env["root"], task_id)
    return task_id


def _bundle(contract: Path, task_id: str) -> Path:
    tail = task_id.rsplit("-", 1)[-1]
    return contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / tail


def _write_worker_files(contract: Path, task_id: str) -> Path:
    bundle = _bundle(contract, task_id)
    (bundle / "dev-record.md").write_text("# dev\n实现完成\n", encoding="utf-8")
    (bundle / "handoff.md").write_text("# handoff\n完成\n", encoding="utf-8")
    return bundle


def _write_review_files(
    contract: Path,
    review_id: str,
    verdict: str,
    *,
    scope: str | None = "in-scope",
    items: tuple[str, ...] = ("R1",),
) -> Path:
    bundle = _bundle(contract, review_id)
    (bundle / "review.md").write_text(
        f"# review\nverdict: {verdict}\n", encoding="utf-8"
    )
    lines = [f"# review handoff\n> verdict: {verdict}"]
    if scope is not None:
        lines.append(f"> rework_scope: {scope}")
    lines.append("> rework_requires: none")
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
    lines.extend(["", "## 必须整改项", "", "| ID | 文件/行 | 要求 | 验收方法 |", "|---|---|---|---|"])
    for item in items:
        lines.append(f"| {item} | src/app.py:1 | 整改 | pytest |")
    (bundle / "review-handoff.md").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )
    return bundle


def _write_heartbeat(
    contract: Path,
    task_id: str,
    *,
    state: str = "working",
    at: str | None = None,
    session_id: str = "s-watch",
) -> dict:
    payload = {
        "task": task_id,
        "session_id": session_id,
        "state": state,
        "step": "测试步骤",
        "last_tool": "Bash",
        "note": "测试心跳",
        "at": at or datetime.now(UTC).isoformat(),
    }
    (_bundle(contract, task_id) / "heartbeat.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    return payload


def _session_log(claude: Path, project_dir: Path, session_id: str = "s-watch") -> Path:
    slug = "-" + str(project_dir.resolve()).lstrip("/").replace("/", "-")
    directory = claude / slug
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{session_id}.jsonl"
    path.write_text(
        json.dumps(
            {
                "type": "assistant",
                "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "sessionId": session_id,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return path


def _agents(
    session_id: str = "s-watch",
    *,
    state: str = "working",
    kind: str = "background",
    pid: int = 4242,
    cwd: str | None = None,
) -> dict:
    return {
        "available": True,
        "items": [
            {
                "sessionId": session_id,
                "state": state,
                "kind": kind,
                "pid": pid,
                "cwd": cwd or "",
            }
        ],
        "error": None,
    }


def _no_agents() -> dict:
    return {"available": False, "items": [], "error": "不可用"}


def _task_project_dir(env, task_id):
    _, data = load_task(env["root"], task_id)
    return Path(str(data["project_dir"]))


def _set_status(env, task_id, status):
    path, data = load_task(env["root"], task_id)
    data["status"] = status
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )


def _set_stage_status(env, task_id, stage_id, status):
    path, data = load_task(env["root"], task_id)
    for stage in data["pipeline"]["stages"]:
        if str(stage.get("id")) == stage_id:
            stage["status"] = status
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )


def _events(contract: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in (contract / "state" / "ledger.ndjson")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]


def test_heartbeat_writes_fields_and_validates_state(env):
    task_id = _start(env)
    payload = heartbeat_task(
        env["root"],
        task_id,
        state="working",
        step="实现",
        last_tool="Bash",
        note="进行中",
    )
    assert payload["task"] == task_id
    assert payload["session_id"] == "s-watch"
    heartbeat = json.loads(
        (_bundle(env["contract"], task_id) / "heartbeat.json").read_text(
            encoding="utf-8"
        )
    )
    for field in ("task", "session_id", "state", "step", "last_tool", "note", "at"):
        assert heartbeat[field] is not None

    with pytest.raises(TaskError) as exc:
        heartbeat_task(env["root"], task_id, state="unknown")
    assert exc.value.code == 1


def test_heartbeat_requires_in_progress_and_valid_lease(env, monkeypatch):
    ready_id = _create(env)
    with pytest.raises(TaskError) as exc:
        heartbeat_task(env["root"], ready_id)
    assert exc.value.code == 3

    task_id = _start(env)
    path, data = load_task(env["root"], task_id)
    data["lease"]["expires_at"] = "2000-01-01T00:00:00+00:00"
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    with pytest.raises(TaskError) as exc:
        heartbeat_task(env["root"], task_id)
    assert exc.value.code == 3

    # manager 不能给 worker 实现任务写心跳
    task_id2 = _create(env, wave="W2")
    start_task(env["root"], task_id2)
    monkeypatch.setenv("MF_ROLE", "manager")
    with pytest.raises(TaskError) as exc:
        heartbeat_task(env["root"], task_id2)
    assert exc.value.code == 3


def test_heartbeat_requires_session(env, monkeypatch):
    task_id = _start(env)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    with pytest.raises(TaskError) as exc:
        heartbeat_task(env["root"], task_id)
    assert exc.value.code == 3


@pytest.mark.parametrize(
    ("status", "exit_code"),
    [
        ("submitted", 0),
        ("accepted", 0),
        ("blocked", 2),
        ("rejected", 2),
        ("cancelled", 2),
    ],
)
def test_watch_terminal_statuses(env, status, exit_code):
    task_id = _start(env)
    _set_status(env, task_id, status)
    result = watch_task(env["root"], task_id, timeout=0, agents_fetcher=_no_agents)
    assert result["classification"] == "terminal"
    assert result["terminal"] is True
    assert result["terminal_state"] == status
    assert result["exit_code"] == exit_code
    assert result["task_status"] == status
    assert Path(result["report_path"]).is_file()
    assert result.get("stuck_report_path") is None


def test_codex_watch_uses_worker_heartbeat_only(env, monkeypatch):
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    monkeypatch.setenv("CODEX_THREAD_ID", "codex-worker")
    task_id = _start(env)
    heartbeat = heartbeat_task(env["root"], task_id)
    assert heartbeat["session_id"] == "codex-worker"
    monkeypatch.delenv("CODEX_THREAD_ID")
    monkeypatch.setattr("meta_flow.task._session_snapshot", lambda *_: pytest.fail("Claude logs"))
    result = watch_task(
        env["root"], task_id, timeout=0, agents_fetcher=lambda: pytest.fail("Claude agents")
    )
    assert result["classification"] == "timeout"
    assert result["session"]["host"] == "codex"
    assert result["agent"] is None


def test_watch_in_progress_timeout_not_done(env):
    """A1/A2：60s watch 的非终态不再 exit 0。"""
    task_id = _start(env)
    _write_heartbeat(env["contract"], task_id, state="working")
    result = watch_task(env["root"], task_id, timeout=0, stale=60, agents_fetcher=_no_agents)
    assert result["classification"] == "timeout"
    assert result["terminal"] is False
    assert result["exit_code"] == 3
    bundle = _bundle(env["contract"], task_id)
    assert (bundle / "watch-report.json").is_file()
    assert not (bundle / "stuck-report.md").is_file()


def test_watch_until_terminal_waits_for_terminal(env):
    task_id = _start(env)
    _write_heartbeat(env["contract"], task_id, state="working")
    result = watch_task(
        env["root"],
        task_id,
        timeout=0,
        until_terminal=True,
        agents_fetcher=_no_agents,
    )
    assert result["classification"] == "timeout"
    assert result["terminal"] is False
    assert result["exit_code"] == 3
    assert result["until_terminal"] is True


def test_watch_until_terminal_returns_terminal_after_submit(env):
    task_id = _start(env)
    _write_heartbeat(env["contract"], task_id, state="working")
    calls = {"n": 0}

    def fetcher():
        calls["n"] += 1
        if calls["n"] == 1:
            _set_status(env, task_id, "submitted")
        return _no_agents()

    result = watch_task(
        env["root"],
        task_id,
        timeout=5,
        interval=1,
        until_terminal=True,
        agents_fetcher=fetcher,
    )
    assert result["classification"] == "terminal"
    assert result["terminal_state"] == "submitted"
    assert result["exit_code"] == 0


def test_watch_until_stage_submitted_waits_for_accept(env):
    """T051 R1：--until-stage 在目标阶段 submitted 后继续等待 accept/终态。"""
    task_id = _start(env, pipeline="implement-review")
    _write_heartbeat(env["contract"], task_id, state="working")
    # 阶段 in_progress：非终态 timeout 3。
    running = watch_task(
        env["root"],
        task_id,
        timeout=0,
        until_stage="S1",
        agents_fetcher=_no_agents,
    )
    assert running["classification"] == "timeout"
    assert running["exit_code"] == 3
    assert running["stage"]["id"] == "S1"
    assert running["stage"]["status"] == "in_progress"

    _write_worker_files(env["contract"], task_id)
    submitted = submit_task(env["root"], task_id)
    assert submitted["status"] == "submitted"

    # 阶段 submitted + 任务 submitted：不得提前 done，继续等待 accept/链终态。
    waiting = watch_task(
        env["root"],
        task_id,
        timeout=0,
        until_stage="S1",
        agents_fetcher=_no_agents,
    )
    assert waiting["classification"] == "status_changed"
    assert waiting["detail"] == "stage-submitted"
    assert waiting["terminal"] is False
    assert waiting["exit_code"] == 3
    assert waiting["stage"]["status"] == "submitted"

    accept_task(env["root"], task_id, verdict="PASS")
    accepted = watch_task(
        env["root"],
        task_id,
        timeout=0,
        until_stage="S1",
        agents_fetcher=_no_agents,
    )
    assert accepted["classification"] == "terminal"
    assert accepted["exit_code"] == 0
    assert accepted["stage_terminal"] is True
    assert accepted["until_stage_status"] == "passed"
    assert accepted["stage"]["id"] == "S2"
    assert accepted["stage"]["status"] == "ready"


def test_watch_until_stage_passed_returns_terminal_when_task_submitted(env, monkeypatch):
    """R1（T053）：S1 passed、S2 submitted（任务 submitted）时不得空等 accept。

    pipeline=implement-review：S1 accept(PASS) 后 start/submit S2，任务 submitted，
    目标阶段 S1 已 passed；watch --until-stage S1 必须立即返回阶段终态（exit 0）。
    """
    root = env["root"]
    task_id = _start(env, pipeline="implement-review")
    _write_heartbeat(env["contract"], task_id, state="working")
    _write_worker_files(env["contract"], task_id)
    submit_task(root, task_id)
    accept_task(root, task_id, verdict="PASS")
    assert load_task(root, task_id)[1]["status"] == "in_progress"
    # review 阶段要求独立评审者（不同 owner/session）。
    monkeypatch.setenv("MF_WORKER_ID", "w-reviewer")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-review")
    start_task(root, task_id)
    _write_review_files(env["contract"], task_id, "PASS")
    submit_task(root, task_id)

    _, data = load_task(root, task_id)
    assert data["status"] == "submitted"
    stages = {str(stage["id"]): stage["status"] for stage in data["pipeline"]["stages"]}
    assert stages == {"S1": "passed", "S2": "submitted"}

    result = watch_task(
        root,
        task_id,
        timeout=0,
        until_stage="S1",
        agents_fetcher=_no_agents,
    )
    assert result["classification"] == "terminal"
    assert result["terminal"] is False
    assert result["stage_terminal"] is True
    assert result["exit_code"] == 0
    assert result["until_stage_status"] == "passed"
    assert "已 passed" in result["reason"]


@pytest.mark.parametrize(
    ("stage_status", "detail", "exit_code"),
    [("failed", "stage-failed", 2), ("blocked", "stage-blocked", 2)],
)
def test_watch_until_stage_failed_blocked_returns_attention_when_task_submitted(
    env, monkeypatch, stage_status, detail, exit_code
):
    """R1（T053）：任务 submitted 但目标阶段 failed/blocked 时立即返回 exit 2。"""
    root = env["root"]
    task_id = _start(env, pipeline="implement-review")
    _write_heartbeat(env["contract"], task_id, state="working")
    _write_worker_files(env["contract"], task_id)
    submit_task(root, task_id)
    accept_task(root, task_id, verdict="PASS")
    # review 阶段要求独立评审者（不同 owner/session）。
    monkeypatch.setenv("MF_WORKER_ID", "w-reviewer")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-review")
    start_task(root, task_id)
    _write_review_files(env["contract"], task_id, "PASS")
    submit_task(root, task_id)
    # 直接构造“任务 submitted + 目标阶段已失败/阻塞”的状态组合（异常但需稳健）。
    _set_stage_status(env, task_id, "S1", stage_status)
    assert load_task(root, task_id)[1]["status"] == "submitted"

    result = watch_task(
        root,
        task_id,
        timeout=0,
        until_stage="S1",
        agents_fetcher=_no_agents,
    )
    assert result["classification"] == "terminal"
    assert result["stage_terminal"] is True
    assert result["detail"] == detail
    assert result["exit_code"] == exit_code
    assert result["until_stage_status"] == stage_status


def test_watch_until_stage_requires_pipeline(env):
    task_id = _start(env)
    with pytest.raises(TaskError):
        watch_task(
            env["root"],
            task_id,
            timeout=0,
            until_stage="S1",
            agents_fetcher=_no_agents,
        )


def test_watch_rework_resets_heartbeat_and_watch_is_stale(env, monkeypatch):
    """A2/MFP-0018：rework 重置 heartbeat/lease；stale-heartbeat 不写 stuck-report。"""
    root = env["root"]
    contract = env["contract"]
    result = create_task(
        root,
        "返工心跳一致性",
        risk="medium",
        review_mode="independent",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    assert review_id is not None

    start_task(root, task_id)
    _write_worker_files(contract, task_id)
    submit_task(root, task_id)

    # 评审用不同 owner/session，避免同一会话自评审。
    monkeypatch.setenv("MF_WORKER_ID", "w-reviewer")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-review")
    start_task(root, review_id)
    _write_review_files(contract, review_id, "NEEDS_REWORK")
    submit_task(root, review_id)
    accepted = accept_task(root, review_id, verdict="NEEDS_REWORK")
    assert accepted["rework_decision"]["auto"] is True

    # 旧实现会话的 heartbeat（rework 前残留）。
    _write_heartbeat(contract, task_id, session_id="s-old")

    # 新会话开始返工。
    monkeypatch.setenv("MF_WORKER_ID", "w-test")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-watch")
    started = rework_task(root, task_id)
    assert started["status"] == "in_progress"
    assert started["lease"]["session_id"] == "s-watch"

    heartbeat = json.loads(
        (_bundle(contract, task_id) / "heartbeat.json").read_text(encoding="utf-8")
    )
    assert heartbeat["reset_by"] == "rework"
    assert heartbeat["session_id"] == "s-old"
    assert heartbeat["new_session_id"] == "s-watch"
    events = _events(contract)
    assert any(
        event.get("event") == "heartbeat.reset"
        and event.get("task") == task_id
        and event.get("reason") == "rework"
        and event.get("session_id") == "s-old"
        and event.get("new_session_id") == "s-watch"
        for event in events
    )

    for _ in range(3):
        result = watch_task(
            root,
            task_id,
            timeout=0,
            stale=60,
            agents_fetcher=lambda: _agents(state="done"),
        )
        assert result["classification"] == "stale-heartbeat"
        assert result["exit_code"] == 3
        assert result["terminal"] is False
        assert not (_bundle(contract, task_id) / "stuck-report.md").is_file()

    # 新会话写 heartbeat 后不再 stale。
    _write_heartbeat(contract, task_id, session_id="s-watch")
    updated = watch_task(
        root,
        task_id,
        timeout=0,
        stale=60,
        agents_fetcher=_no_agents,
    )
    assert updated["classification"] != "stale-heartbeat"
    assert updated["exit_code"] == 3


def test_watch_until_terminal_records_heartbeat_update_status_changed(env):
    task_id = _start(env)
    _write_heartbeat(env["contract"], task_id, session_id="s-old")
    calls = {"n": 0}

    def fetcher():
        calls["n"] += 1
        if calls["n"] == 2:
            _write_heartbeat(env["contract"], task_id, session_id="s-watch")
        if calls["n"] == 3:
            _set_status(env, task_id, "submitted")
        return _no_agents()

    result = watch_task(
        env["root"],
        task_id,
        timeout=10,
        interval=1,
        until_terminal=True,
        agents_fetcher=fetcher,
    )
    assert result["classification"] == "terminal"
    assert result["terminal_state"] == "submitted"
    assert result["exit_code"] == 0
    classifications = [item["classification"] for item in result["history"]]
    assert "stale-heartbeat" in classifications
    assert "status_changed" in classifications


def test_watch_done_without_submit(env):
    task_id = _start(env)
    _write_heartbeat(env["contract"], task_id)
    _session_log(env["claude"], _task_project_dir(env, task_id))
    result = watch_task(
        env["root"],
        task_id,
        timeout=0,
        agents_fetcher=lambda: _agents(state="done"),
    )
    assert result["exit_code"] == 5
    assert result["classification"] == "done-without-submit"
    assert result["terminal"] is False
    assert (_bundle(env["contract"], task_id) / "stuck-report.md").is_file()


def test_watch_heartbeat_done_without_agent_is_done_without_submit(env):
    task_id = _start(env)
    _write_heartbeat(env["contract"], task_id, state="done")
    result = watch_task(env["root"], task_id, timeout=0, agents_fetcher=_no_agents)
    assert result["classification"] == "done-without-submit"
    assert result["exit_code"] == 5


def test_watch_legacy_without_heartbeat(env):
    task_id = _start(env)
    result = watch_task(env["root"], task_id, timeout=0, agents_fetcher=_no_agents)
    assert result["exit_code"] == 6
    assert result["classification"] == "timeout"
    assert result["detail"] == "no_heartbeat"
    assert not (_bundle(env["contract"], task_id) / "stuck-report.md").is_file()


def test_watch_rework_legacy_exit_codes(env):
    task_id = _start(env)
    _set_status(env, task_id, "rework")
    modern = watch_task(env["root"], task_id, timeout=0, agents_fetcher=_no_agents)
    assert modern["classification"] == "status_changed"
    assert modern["detail"] == "rework"
    assert modern["exit_code"] == 3

    legacy = watch_task(
        env["root"],
        task_id,
        timeout=0,
        legacy_exit_codes=True,
        agents_fetcher=_no_agents,
    )
    assert legacy["classification"] == "status_changed"
    assert legacy["exit_code"] == 2


def test_watch_terminal_states_override(env):
    task_id = _start(env)
    _set_status(env, task_id, "rework")
    overridden = watch_task(
        env["root"],
        task_id,
        timeout=0,
        terminal_states="rework",
        agents_fetcher=_no_agents,
    )
    assert overridden["classification"] == "terminal"
    assert overridden["terminal"] is True
    assert overridden["terminal_state"] == "rework"
    assert overridden["terminal_states"] == ["rework"]
    with pytest.raises(TaskError):
        watch_task(
            env["root"],
            task_id,
            timeout=0,
            terminal_states="unknown",
            agents_fetcher=_no_agents,
        )


def test_watch_waiting_heartbeat_status_changed(env):
    task_id = _start(env)
    _write_heartbeat(env["contract"], task_id, state="waiting")
    result = watch_task(env["root"], task_id, timeout=0, agents_fetcher=_no_agents)
    assert result["classification"] == "status_changed"
    assert result["detail"] == "heartbeat-waiting"
    assert result["exit_code"] == 3
    assert not (_bundle(env["contract"], task_id) / "stuck-report.md").is_file()


def test_watch_stuck_writes_report(env):
    task_id = _start(env)
    _write_heartbeat(
        env["contract"],
        task_id,
        state="working",
        at=(datetime.now(UTC) - timedelta(hours=2)).isoformat(),
    )
    result = watch_task(env["root"], task_id, timeout=0, stale=60, agents_fetcher=_no_agents)
    assert result["exit_code"] == 4
    assert result["classification"] == "stuck"
    report = (_bundle(env["contract"], task_id) / "stuck-report.md").read_text(
        encoding="utf-8"
    )
    for heading in ("最后心跳", "任务状态与 lease", "Session / JSONL", "Agent 状态", "日志尾部"):
        assert heading in report
    assert "legacy" not in report.split("## 最后心跳")[1].split("##")[0]


def test_watch_stop_on_stuck_only_stops_matching_background_agent(env, monkeypatch):
    task_id = _start(env)
    _write_heartbeat(
        env["contract"],
        task_id,
        state="working",
        at=(datetime.now(UTC) - timedelta(hours=2)).isoformat(),
    )
    stopped: list[int] = []
    monkeypatch.setattr(task, "_terminate_agent_pid", stopped.append)
    agents = _agents(state="working", pid=4242)
    result = watch_task(
        env["root"],
        task_id,
        timeout=0,
        stale=60,
        stop_on_stuck=True,
        agents_fetcher=lambda: agents,
    )
    assert result["exit_code"] == 4
    assert stopped == [4242]
    assert result["stop"]["stopped"] is True

    # interactive 会话不停止
    stopped.clear()
    result = watch_task(
        env["root"],
        task_id,
        timeout=0,
        stale=60,
        stop_on_stuck=True,
        agents_fetcher=lambda: _agents(kind="interactive", pid=5252),
    )
    assert result["stop"]["stopped"] is False
    assert stopped == []


def test_watch_default_notify_only_never_stops(env, monkeypatch):
    task_id = _start(env)
    _write_heartbeat(
        env["contract"],
        task_id,
        state="working",
        at=(datetime.now(UTC) - timedelta(hours=2)).isoformat(),
    )
    stopped: list[int] = []
    monkeypatch.setattr(task, "_terminate_agent_pid", stopped.append)
    result = watch_task(
        env["root"],
        task_id,
        timeout=0,
        stale=60,
        agents_fetcher=lambda: _agents(state="working", pid=4242),
    )
    assert result["exit_code"] == 4
    assert stopped == []


def test_cli_heartbeat_and_watch(env, monkeypatch, capsys):
    task_id = _start(env)
    monkeypatch.setattr(task, "_fetch_claude_agents", _no_agents)
    assert (
        main(
            [
                "task",
                "heartbeat",
                task_id,
                "--project-dir",
                str(env["root"]),
                "--state",
                "waiting",
                "--step",
                "等待确认",
            ]
        )
        == 0
    )
    assert "heartbeat state=waiting" in capsys.readouterr().out

    assert (
        main(
            [
                "task",
                "watch",
                task_id,
                "--project-dir",
                str(env["root"]),
                "--timeout",
                "0",
                "--stale",
                "60",
                "--json",
            ]
        )
        == 3
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["classification"] == "status_changed"
    assert payload["detail"] == "heartbeat-waiting"
    assert payload["exit_code"] == 3
    assert payload["terminal"] is False
    assert payload["terminal_state"] is None
    for field in ("task", "status", "classification", "terminal", "stage", "lease",
                  "heartbeat", "agent", "elapsed_seconds", "stuck_report"):
        assert field in payload

    ready_id = _create(env, wave="W2")
    assert main(["task", "heartbeat", ready_id, "--project-dir", str(env["root"])]) == 3
    assert "in_progress" in capsys.readouterr().err


def test_cli_watch_until_terminal_and_legacy_exit_codes(env, monkeypatch, capsys):
    task_id = _start(env)
    monkeypatch.setattr(task, "_fetch_claude_agents", _no_agents)
    _write_heartbeat(env["contract"], task_id, state="working")
    assert (
        main(
            [
                "task",
                "watch",
                task_id,
                "--project-dir",
                str(env["root"]),
                "--timeout",
                "0",
                "--until-terminal",
            ]
        )
        == 3
    )
    out = capsys.readouterr().out
    assert "classification=timeout" in out
    assert "terminal=false" in out

    _set_status(env, task_id, "rework")
    assert (
        main(
            [
                "task",
                "watch",
                task_id,
                "--project-dir",
                str(env["root"]),
                "--timeout",
                "0",
                "--legacy-exit-codes",
            ]
        )
        == 2
    )
    assert "classification=status_changed" in capsys.readouterr().out

    _set_status(env, task_id, "blocked")
    assert (
        main(
            [
                "task",
                "watch",
                task_id,
                "--project-dir",
                str(env["root"]),
                "--timeout",
                "0",
                "--terminal-states",
                "blocked",
                "--json",
            ]
        )
        == 2
    )
    assert json.loads(capsys.readouterr().out)["terminal_state"] == "blocked"


def _other_project_anchor(env):
    return {
        "role": "worker",
        "root": env["root"],
        "project_id": "other-project",
        "project_kind": "production",
        "install_scope": "subproject",
        "delivery": "other",
    }


def test_heartbeat_rejects_cross_project_identity(env, monkeypatch):
    task_id = _start(env)
    monkeypatch.setattr(
        task.roles, "read_anchor", lambda *args, **kwargs: _other_project_anchor(env)
    )
    with pytest.raises(TaskError) as exc:
        heartbeat_task(env["root"], task_id)
    assert exc.value.code == 3
    assert not (_bundle(env["contract"], task_id) / "heartbeat.json").is_file()


def test_watch_rejects_cross_project_identity(env, monkeypatch):
    task_id = _start(env)
    monkeypatch.setattr(
        task.roles, "read_anchor", lambda *args, **kwargs: _other_project_anchor(env)
    )
    with pytest.raises(TaskError) as exc:
        watch_task(env["root"], task_id, timeout=0, agents_fetcher=_no_agents)
    assert exc.value.code == 3
    bundle = _bundle(env["contract"], task_id)
    assert not (bundle / "watch-report.json").is_file()
    assert not (bundle / "stuck-report.md").is_file()


def test_watch_stop_on_stuck_writes_report_before_stop(env, monkeypatch):
    task_id = _start(env)
    _write_heartbeat(
        env["contract"],
        task_id,
        state="working",
        at=(datetime.now(UTC) - timedelta(hours=2)).isoformat(),
    )
    bundle = _bundle(env["contract"], task_id)
    observed: dict[str, object] = {}

    def fake_terminate(pid: int) -> None:
        observed["pid"] = pid
        observed["report_exists"] = (bundle / "stuck-report.md").is_file()
        observed["report_text"] = (bundle / "stuck-report.md").read_text(
            encoding="utf-8"
        )

    monkeypatch.setattr(task, "_terminate_agent_pid", fake_terminate)
    result = watch_task(
        env["root"],
        task_id,
        timeout=0,
        stale=60,
        stop_on_stuck=True,
        agents_fetcher=lambda: _agents(state="working", pid=4242),
    )
    assert result["exit_code"] == 4
    assert observed["pid"] == 4242
    assert observed["report_exists"] is True
    assert "## 最后心跳" in str(observed["report_text"])
    assert result["stop"]["stopped"] is True
    report = (bundle / "stuck-report.md").read_text(encoding="utf-8")
    assert "stop-on-stuck" in report


def test_watch_stop_rejects_session_override_mismatch(env, monkeypatch):
    task_id = _start(env)
    _write_heartbeat(
        env["contract"],
        task_id,
        session_id="s-watch",
        at=(datetime.now(UTC) - timedelta(hours=2)).isoformat(),
    )
    stopped: list[int] = []
    monkeypatch.setattr(task, "_terminate_agent_pid", stopped.append)
    result = watch_task(
        env["root"],
        task_id,
        timeout=0,
        stale=60,
        stop_on_stuck=True,
        session_id="s-other",
        agents_fetcher=lambda: _agents(
            session_id="s-other", state="working", pid=6666
        ),
    )
    assert result["exit_code"] == 4
    assert result["stop"]["stopped"] is False
    assert "heartbeat.session_id" in result["stop"]["reason"]
    assert stopped == []

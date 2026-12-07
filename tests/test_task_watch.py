"""R3-P4-T007：mf task heartbeat / mf task watch（PROC-R13/A12，CHG-0016）。"""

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
    create_task,
    heartbeat_task,
    load_task,
    start_task,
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


def _create(env, *, risk="low", wave="W1"):
    result = create_task(
        env["root"],
        "heartbeat/watch 测试",
        risk=risk,
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
        wave=wave,
    )
    return result["task"]


def _start(env):
    task_id = _create(env)
    start_task(env["root"], task_id)
    return task_id


def _bundle(contract: Path, task_id: str) -> Path:
    tail = task_id.rsplit("-", 1)[-1]
    return contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / tail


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
    ( _bundle(contract, task_id) / "heartbeat.json" ).write_text(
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
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")


def test_heartbeat_writes_fields_and_validates_state(env):
    task_id = _start(env)
    payload = heartbeat_task(
        env["root"], task_id, state="working", step="实现", last_tool="Bash", note="进行中"
    )
    assert payload["task"] == task_id
    assert payload["session_id"] == "s-watch"
    heartbeat = json.loads(
        (_bundle(env["contract"], task_id) / "heartbeat.json").read_text(encoding="utf-8")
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
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    with pytest.raises(TaskError) as exc:
        heartbeat_task(env["root"], task_id)
    assert exc.value.code == 3

    # manager 不能给 worker 实现任务写心跳
    # 不同 wave：本测试关注心跳角色校验，避免与已 in_progress 任务同 wave 写冲突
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


def test_watch_done_submitted(env):
    task_id = _start(env)
    _set_status(env, task_id, "submitted")
    result = watch_task(env["root"], task_id, timeout=0, agents_fetcher=_no_agents)
    assert result["exit_code"] == 0
    assert result["classification"] == "done"
    assert Path(result["report_path"]).is_file()


def test_watch_timeout_still_working(env):
    task_id = _start(env)
    _write_heartbeat(env["contract"], task_id, state="working")
    result = watch_task(env["root"], task_id, timeout=0, stale=60, agents_fetcher=_no_agents)
    assert result["exit_code"] == 3
    assert result["classification"] == "working"
    bundle = _bundle(env["contract"], task_id)
    assert (bundle / "watch-report.json").is_file()
    assert not (bundle / "stuck-report.md").is_file()


def test_watch_timeout_long_tool(env):
    task_id = _start(env)
    _write_heartbeat(env["contract"], task_id, state="long_tool")
    result = watch_task(env["root"], task_id, timeout=0, stale=60, agents_fetcher=_no_agents)
    assert result["exit_code"] == 3
    assert result["classification"] == "long_tool"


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
    assert (_bundle(env["contract"], task_id) / "stuck-report.md").is_file()


def test_watch_waiting(env):
    task_id = _start(env)
    _write_heartbeat(env["contract"], task_id, state="waiting")
    result = watch_task(env["root"], task_id, timeout=0, agents_fetcher=_no_agents)
    assert result["exit_code"] == 2
    assert result["classification"] == "waiting"
    assert (_bundle(env["contract"], task_id) / "stuck-report.md").is_file()


def test_watch_blocked(env):
    task_id = _start(env)
    _set_status(env, task_id, "blocked")
    result = watch_task(env["root"], task_id, timeout=0, agents_fetcher=_no_agents)
    assert result["exit_code"] == 2
    assert result["classification"] == "blocked"
    assert (_bundle(env["contract"], task_id) / "stuck-report.md").is_file()


def test_watch_legacy_without_heartbeat(env):
    task_id = _start(env)
    result = watch_task(env["root"], task_id, timeout=0, agents_fetcher=_no_agents)
    assert result["exit_code"] == 6
    assert result["classification"] == "legacy"
    report = (_bundle(env["contract"], task_id) / "stuck-report.md").read_text(
        encoding="utf-8"
    )
    assert "无 heartbeat.json（legacy/未写心跳）" in report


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
        == 2
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["classification"] == "waiting"
    assert payload["exit_code"] == 2

    ready_id = _create(env)
    assert main(["task", "heartbeat", ready_id, "--project-dir", str(env["root"])]) == 3
    assert "in_progress" in capsys.readouterr().err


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
        observed["report_text"] = (bundle / "stuck-report.md").read_text(encoding="utf-8")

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
        state="working",
        session_id="s-heartbeat",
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

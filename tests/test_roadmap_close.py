"""R2-P3-T003：P6 关闭门、归档/main 交接与不自动激活下一 R。"""

from __future__ import annotations

import json
import subprocess

import pytest
import yaml

from meta_flow import req, roadmap, state
from meta_flow.cli import main
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.workspace import workspace_init

ROADMAP = "R2"
VERSION = "1.2.0"


@pytest.fixture()
def r2_env(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    install_root(root)
    workspace_init(root, "Demo", roadmap=ROADMAP, phase="P1", version=VERSION)
    return root, root / "demo-contract"


def _set_phase(contract, phase, *, status="active", empty=False):
    current = state.read_current(contract)
    current.update({"phase": phase, "phase_status": status, "phase_empty": empty})
    state.write_current(contract, current)


def _drive_to_p6_active(root, contract, *, req_status="verified", maintenance_branch=None):
    item = req.add_requirement(root, "R2 需求", acceptance=["ok"], roadmap=ROADMAP)
    roadmap.phase_exit(root, approved_by="user")
    (contract / "specs" / "SPEC-DEMO.md").write_text("# SPEC DEMO\n", encoding="utf-8")
    roadmap.phase_enter(root, "P2")
    roadmap.phase_exit(root, approved_by="manager")
    roadmap.phase_enter(root, "P3")
    roadmap.phase_exit(root, approved_by="user")
    roadmap.phase_enter(root, "P4", empty=True)
    roadmap.phase_exit(root, empty=True)
    roadmap.phase_enter(root, "P5", empty=True)
    if maintenance_branch:
        roadmap.set_maintenance_branch(
            root, name=maintenance_branch, approved_by="alice"
        )
    roadmap.phase_exit(root, empty=True)
    if req_status:
        req.update_requirement(root, item["id"], status=req_status)
    roadmap.phase_enter(root, "P6")
    return item


def _write_task(
    contract,
    *,
    task_id="R2-P3-T900",
    phase="P3",
    status="accepted",
    release_version=None,
):
    bundle = contract / "roadmap" / ROADMAP / "phases" / phase / "tasks" / task_id.rsplit("-", 1)[-1]
    bundle.mkdir(parents=True, exist_ok=True)
    data = {"id": task_id, "title": task_id, "status": status}
    if release_version:
        data["release_version"] = release_version
    (bundle / "TASK.yaml").write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    return bundle


def _write_release(
    contract,
    version=VERSION,
    *,
    kind="first",
    release_task="R2-P3-T900",
    branch="main",
    commit="abc1234",
    status="frozen",
):
    data = {
        "schema": 2,
        "project_version": version,
        "roadmap": ROADMAP,
        "roadmap_version_target": VERSION,
        "stage": {"phase": "P3", "phase_status": "exited"},
        "kind": kind,
        "branch": branch,
        "commit": commit,
        "maintenance_branch": None,
        "release_task": release_task,
        "approved_by": "alice",
        "frozen_at": "2026-11-29T00:00:00+00:00",
        "status": status,
        "published": False,
    }
    path = contract / "release" / f"RELEASE-{version}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _write_bug(contract, bug_id="BUG-0001", *, status="open", severity="major", **extra):
    data = {
        "id": bug_id,
        "title": "关闭门缺陷",
        "status": status,
        "severity": severity,
        "roadmap": ROADMAP,
        **extra,
    }
    path = contract / "bugs" / f"{bug_id}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return path


def _write_close_merge(contract, merge):
    path = contract / "roadmap" / ROADMAP / "CLOSE.yaml"
    path.write_text(
        yaml.safe_dump({"merge": merge}, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    return path


def _git_init_main(path):
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True
    )
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(path), "commit", "-m", "baseline"],
        check=True,
        capture_output=True,
    )


def test_p6_close_passes_archives_and_does_not_activate_next_r(r2_env):
    root, contract = r2_env
    roadmap.plan(root, "R3", title="R3", version_target="1.3.0", goal="next")
    _drive_to_p6_active(root, contract)
    _write_task(contract, release_version=VERSION)
    _write_release(contract)
    _git_init_main(contract)

    exited = roadmap.phase_exit(root, approved_by="alice", note="P6 close gate")
    assert exited["next"] is None
    checklist = exited["close_checklist"]
    assert checklist["ok"] is True
    assert checklist["release"]["formal"] == 1
    assert checklist["merge"]["required"] is False
    current = state.read_current(contract)
    assert current["phase_status"] == "exited"
    assert current["last_phase_gate"]["close_checklist"]["ok"] is True

    closed = roadmap.close(root, ROADMAP, approved_by="alice", note="close R2")
    assert closed["closed"] is True
    assert closed["next"] == "R3"
    assert closed["next_activated"] is False
    assert closed["unfinished_tasks"] == 0

    current = state.read_current(contract)
    assert current["roadmap"] == ROADMAP
    assert current["phase_status"] == "closed"
    handoff = current["main_handoff"]
    assert handoff["to"] == "R3"
    assert handoff["branch"] == "main"
    assert handoff["head"]
    assert handoff["auto_activated"] is False

    data = yaml.safe_load(
        (contract / "roadmap" / "ROADMAP.yaml").read_text(encoding="utf-8")
    )
    items = {item["id"]: item for item in data["roadmaps"]}
    assert items["R2"]["status"] == "closed"
    assert items["R3"]["status"] == "planned"  # 未自动激活

    archive = contract / "archive" / ROADMAP
    assert (archive / "CLOSE.md").is_file()
    assert (archive / "INDEX.md").is_file()
    assert (archive / "HANDOFF-TO-R3.md").is_file()
    assert (archive / "release" / f"RELEASE-{VERSION}.yaml").is_file()
    record = yaml.safe_load((archive / "CLOSE.yaml").read_text(encoding="utf-8"))
    assert record["approved_by"] == "alice"
    assert record["checklist"]["ok"] is True
    assert record["merge"]["required"] is False
    assert record["main_handoff"]["to"] == "R3"
    assert record["overrides"] == []
    assert current["next_action"]["type"] == "plan"


def test_p6_exit_user_gate_cannot_be_bypassed_by_force(r2_env):
    root, contract = r2_env
    _drive_to_p6_active(root, contract)
    with pytest.raises(roadmap.RoadmapError, match="--approved-by"):
        roadmap.phase_exit(root, force=True)
    with pytest.raises(roadmap.RoadmapError, match="不能是角色/系统身份"):
        roadmap.phase_exit(root, approved_by="manager", force=True)
    result = roadmap.phase_exit(root, approved_by="alice")
    assert result["close_checklist"]["ok"] is True


def test_p6_checklist_blocks_open_tasks_requirements_and_bugs(r2_env):
    root, contract = r2_env
    _drive_to_p6_active(root, contract, req_status=None)
    with pytest.raises(roadmap.RoadmapError, match="需求未"):
        roadmap.phase_exit(root, approved_by="alice")

    item = req.list_requirements(root, roadmap=ROADMAP)[0]
    req.update_requirement(root, item["id"], status="verified")
    _write_task(contract, task_id="R2-P3-T901", status="ready")
    with pytest.raises(roadmap.RoadmapError, match="任务未验收"):
        roadmap.phase_exit(root, approved_by="alice")
    _write_task(contract, task_id="R2-P3-T901", status="accepted")

    _write_bug(contract, status="open", severity="minor")
    with pytest.raises(roadmap.RoadmapError, match="BUG 未关闭"):
        roadmap.phase_exit(root, approved_by="alice")


def test_p6_checklist_deferred_requires_reason_and_target(r2_env):
    root, contract = r2_env
    item = _drive_to_p6_active(root, contract, req_status=None)
    req.update_requirement(root, item["id"], status="deferred")
    with pytest.raises(roadmap.RoadmapError, match="延期需求"):
        roadmap.phase_exit(root, approved_by="alice")

    data = yaml.safe_load(
        (contract / "requirements" / "REQUIREMENTS.yaml").read_text(encoding="utf-8")
    )
    data["requirements"][0]["assessment"] = {"reason": "延后", "target": "R3"}
    (contract / "requirements" / "REQUIREMENTS.yaml").write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    assert roadmap.phase_exit(root, approved_by="alice")["close_checklist"]["ok"] is True


def test_p6_release_evidence_requires_first_xy0(r2_env):
    root, contract = r2_env
    _drive_to_p6_active(root, contract)
    _write_task(contract)
    _write_release(contract, "1.2.1", kind="maintenance")
    with pytest.raises(roadmap.RoadmapError, match="首个正式发布必须是 1.2.0"):
        roadmap.phase_exit(root, approved_by="alice")


def test_p6_release_evidence_requires_release_task(r2_env):
    root, contract = r2_env
    _drive_to_p6_active(root, contract)
    _write_release(contract, release_task=None)
    with pytest.raises(roadmap.RoadmapError, match="release task"):
        roadmap.phase_exit(root, approved_by="alice")

    _write_release(contract, release_task="R2-P3-T900")
    _write_task(contract, release_version="1.2.1")
    with pytest.raises(roadmap.RoadmapError, match="release_version"):
        roadmap.phase_exit(root, approved_by="alice")

    _write_task(contract, release_version=VERSION)
    assert roadmap.phase_exit(root, approved_by="alice")["close_checklist"]["ok"] is True


def test_p6_merge_evidence_required_and_recorded(r2_env):
    root, contract = r2_env
    _drive_to_p6_active(root, contract, maintenance_branch="r2-maint")
    _write_task(contract, release_version=VERSION)
    _write_release(contract)
    state_data = state.read_current(contract)
    state_data["maintenance_branch"] = "r2-maint"
    state.write_current(contract, state_data)

    with pytest.raises(roadmap.RoadmapError, match="merge 证据"):
        roadmap.phase_exit(root, approved_by="alice")

    _write_close_merge(
        contract,
        {"required": True, "from": "r2-maint", "to": "main"},
    )
    with pytest.raises(roadmap.RoadmapError, match="merge_commit"):
        roadmap.phase_exit(root, approved_by="alice")

    _write_close_merge(
        contract,
        {
            "required": True,
            "from": "r2-maint",
            "to": "main",
            "merge_commit": "def5678",
            "conflicts": [
                {"files": ["src/meta_flow/roadmap.py"], "resolution": "接收方解决"}
            ],
            "resolved_by": "maintainer",
            "reviewed_by": "manager",
            "at": "2026-11-29T01:00:00+00:00",
        },
    )
    assert roadmap.phase_exit(root, approved_by="alice")["close_checklist"]["ok"] is True

    closed = roadmap.close(root, ROADMAP, approved_by="alice")
    assert closed["closed"] is True
    record = yaml.safe_load(
        (contract / "archive" / ROADMAP / "CLOSE.yaml").read_text(encoding="utf-8")
    )
    assert record["merge"]["required"] is True
    assert record["merge"]["from"] == "r2-maint"
    assert record["main_handoff"]["maintenance_branch"] == "r2-maint"
    assert "maintenance_branch" not in state.read_current(contract)


def test_p6_merge_force_records_exception_but_needs_user(r2_env):
    root, contract = r2_env
    _drive_to_p6_active(root, contract, maintenance_branch="r2-maint")
    state_data = state.read_current(contract)
    state_data["maintenance_branch"] = "r2-maint"
    state.write_current(contract, state_data)
    with pytest.raises(roadmap.RoadmapError, match="--approved-by"):
        roadmap.phase_exit(root, force=True)
    exited = roadmap.phase_exit(root, approved_by="alice", force=True, note="合并稍后人工处理")
    overrides = exited["close_checklist"]["overrides"]
    assert overrides and overrides[0]["check"] == "merge"
    assert exited["close_checklist"]["ok"] is True


def test_close_requires_p6_exit_and_user_gate(r2_env):
    root, contract = r2_env
    _drive_to_p6_active(root, contract)
    with pytest.raises(roadmap.RoadmapError, match="未完成 P6 退出"):
        roadmap.close(root, ROADMAP, force=True, approved_by="alice")

    roadmap.phase_exit(root, approved_by="alice")
    with pytest.raises(roadmap.RoadmapError, match="--approved-by"):
        roadmap.close(root, ROADMAP, force=True)
    with pytest.raises(roadmap.RoadmapError, match="不能是角色/系统身份"):
        roadmap.close(root, ROADMAP, force=True, approved_by="manager")


def test_cli_roadmap_close_requires_user_and_reports_no_auto_activation(
    r2_env, monkeypatch, capsys
):
    root, contract = r2_env
    _drive_to_p6_active(root, contract)
    roadmap.phase_exit(root, approved_by="alice")
    monkeypatch.setenv("MF_ROLE", "manager")
    capsys.readouterr()
    code = main(["roadmap", "close", ROADMAP, "--project-dir", str(root), "--force"])
    assert code != 0
    capsys.readouterr()

    code = main(
        [
            "roadmap",
            "close",
            ROADMAP,
            "--project-dir",
            str(root),
            "--approved-by",
            "alice",
        ]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "未自动激活" in out
    assert state.read_current(contract)["phase_status"] == "closed"
    assert json.dumps(state.read_current(contract)["main_handoff"])  # 可序列化


def _strip_phase_history(contract, phases):
    current = state.read_current(contract)
    current["phase_history"] = [
        entry
        for entry in current.get("phase_history") or []
        if entry.get("phase") not in set(phases)
    ]
    state.write_current(contract, current)


def _set_phase_history(contract, phase, status):
    current = state.read_current(contract)
    current["phase_history"] = [
        entry
        for entry in current.get("phase_history") or []
        if entry.get("phase") != phase
    ]
    current["phase_history"].append(
        {
            "roadmap": ROADMAP,
            "phase": phase,
            "status": status,
            "at": "2026-12-01T00:00:00+00:00",
        }
    )
    state.write_current(contract, current)


def _write_close_evidence(contract):
    _write_task(contract, release_version=VERSION)
    _write_release(contract)
    _git_init_main(contract)


def test_p6_checklist_accepts_derived_passed_p1_p3_transition(r2_env):
    """MFP-0083：R2 过渡版本 P1–P3 缺失历史按 passed 处理，close 可通过。"""
    root, contract = r2_env
    _drive_to_p6_active(root, contract)
    _write_close_evidence(contract)
    _strip_phase_history(contract, {"P1", "P2", "P3"})

    rows = {row["phase"]: row for row in roadmap.phase_view(root)["phases"]}
    for phase in ("P1", "P2", "P3"):
        assert rows[phase]["status"] == "passed"
    assert rows["P4"]["status"] == "exited"
    assert rows["P5"]["status"] == "exited"

    exited = roadmap.phase_exit(root, approved_by="user")
    assert exited["close_checklist"]["ok"] is True
    closed = roadmap.close(root, ROADMAP, approved_by="user")
    assert closed["closed"] is True


def test_p6_checklist_accepts_explicit_passed_history_p1_p3(r2_env):
    root, contract = r2_env
    _drive_to_p6_active(root, contract)
    _write_close_evidence(contract)
    for phase in ("P1", "P2", "P3"):
        _set_phase_history(contract, phase, "passed")

    assert roadmap.phase_exit(root, approved_by="user")["close_checklist"]["ok"] is True
    assert roadmap.close(root, ROADMAP, approved_by="user")["closed"] is True


@pytest.mark.parametrize("phase", ["P1", "P2", "P3", "P4", "P5"])
def test_p6_checklist_rejects_active_prior_phase(r2_env, phase):
    root, contract = r2_env
    _drive_to_p6_active(root, contract)
    _set_phase_history(contract, phase, "active")
    with pytest.raises(roadmap.RoadmapError, match=f"{phase} 仍为 active，未退出"):
        roadmap.phase_exit(root, approved_by="user")


def test_p6_checklist_rejects_missing_or_passed_p4_p5(r2_env):
    """MFP-0083：只有 P1–P3 接受 passed；P4–P5 缺失/passed 仍拒绝。"""
    root, contract = r2_env
    _drive_to_p6_active(root, contract)

    _strip_phase_history(contract, {"P4"})
    with pytest.raises(roadmap.RoadmapError, match="P4 未记录 exited/empty 退出"):
        roadmap.phase_exit(root, approved_by="user")

    _set_phase_history(contract, "P4", "passed")
    with pytest.raises(roadmap.RoadmapError, match="P4 仅为 passed"):
        roadmap.phase_exit(root, approved_by="user")

    _set_phase_history(contract, "P4", "exited")
    _strip_phase_history(contract, {"P5"})
    with pytest.raises(roadmap.RoadmapError, match="P5 未记录 exited/empty 退出"):
        roadmap.phase_exit(root, approved_by="user")

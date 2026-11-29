"""R2-P3-T007：E2E-R2-P1P6。

P1 需求 → P2 规格 → P3 实施/退出记录 1.2.0 发布授权 → 正式 freeze 1.2.0
→ P4/P5 空阶段 → P6 关闭门（无合并、归档、main 交接）→ 不自动激活下一 R。
"""

from __future__ import annotations

import subprocess

import yaml

from meta_flow import req, roadmap, state, verify
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.workspace import workspace_init


def _env(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    install_root(root)
    workspace_init(root, "Demo", roadmap="R2", phase="P1", version="1.2.0")
    return root, root / "demo-contract"


def _release_task(contract, *, task_id="R2-P3-T900", version="1.2.0", status="accepted"):
    bundle = contract / "roadmap" / "R2" / "phases" / "P3" / "tasks" / "T900"
    bundle.mkdir(parents=True, exist_ok=True)
    (bundle / "TASK.yaml").write_text(
        yaml.safe_dump(
            {
                "id": task_id,
                "title": f"发布 {version}",
                "kind": "document",
                "status": status,
                "roadmap": "R2",
                "phase": "P3",
                "delivery": "meta-flow",
                "release_version": version,
                "acceptance": [{"id": "A1", "method": "artifact", "expect": "发布完成"}],
            },
            sort_keys=False,
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    return task_id


def _git_init_main(path):
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(path), "commit", "-m", "baseline"],
        check=True,
        capture_output=True,
    )


def test_e2e_r2_p1_to_p6_with_first_release_and_close_gate(tmp_path, monkeypatch):
    root, contract = _env(tmp_path, monkeypatch)
    item = req.add_requirement(root, "R2 发布列车", acceptance=["P1–P6 可流转"], roadmap="R2")

    # P1 需求/计划 → 用户门
    assert roadmap.phase_exit(root, approved_by="user")["next"] == "P2"

    # P2 设计 → manager 门
    roadmap.phase_enter(root, "P2")
    (contract / "specs" / "SPEC-R2-DEMO.md").write_text("# SPEC-R2-DEMO\nP1–P6\n", encoding="utf-8")
    assert roadmap.phase_exit(root, approved_by="manager")["next"] == "P3"

    # P3 实施；退出记录 1.2.0 发布授权（正式 freeze 在 P3 后、P4 前）
    roadmap.phase_enter(root, "P3")
    release_task = _release_task(contract)
    exited = roadmap.phase_exit(root, approved_by="user")
    assert exited["next"] == "P4"
    gate = state.read_current(contract)["last_phase_gate"]
    assert gate["release_authorization"] == "1.2.0"
    assert gate["release_kind"] == "first"

    _git_init_main(contract)
    req.update_requirement(root, item["id"], status="verified")
    frozen = verify.release_freeze(root, version="1.2.0", task=release_task)
    assert frozen["kind"] == "first"
    assert frozen["published"] is False
    manifest = yaml.safe_load(
        (contract / "release" / "RELEASE-1.2.0.yaml").read_text(encoding="utf-8")
    )
    assert manifest["schema"] == 2
    assert manifest["roadmap"] == "R2"
    assert manifest["release_task"] == release_task

    # P4/P5 空阶段：不建 PLAN/REPORT/任务（workspace 初始化脚手架先清空）
    for phase in ("P4", "P5"):
        (contract / "roadmap" / "R2" / "phases" / phase / "PLAN.md").unlink(missing_ok=True)
    roadmap.phase_enter(root, "P4", empty=True)
    assert not (contract / "roadmap" / "R2" / "phases" / "P4" / "PLAN.md").exists()
    assert roadmap.phase_exit(root, empty=True)["next"] == "P5"
    roadmap.phase_enter(root, "P5", empty=True)
    assert roadmap.phase_exit(root, empty=True)["next"] == "P6"

    # P6 关闭门：无 open REQ/BUG、无合并证据要求、归档、main 交接
    roadmap.phase_enter(root, "P6")
    exited = roadmap.phase_exit(root, approved_by="user")
    assert exited["next"] is None
    assert exited["close_checklist"]["ok"] is True
    assert exited["close_checklist"]["merge"]["required"] is False

    closed = roadmap.close(root, "R2", approved_by="user")
    assert closed["closed"] is True
    assert closed["next_activated"] is False
    current = state.read_current(contract)
    assert current["phase_status"] == "closed"
    assert current["main_handoff"]["branch"] == "main"
    assert current["main_handoff"]["auto_activated"] is False

    archive = contract / "archive" / "R2"
    assert (archive / "CLOSE.yaml").is_file()
    assert list(archive.glob("HANDOFF-TO-*.md"))
    archived_release = yaml.safe_load(
        (archive / "release" / "RELEASE-1.2.0.yaml").read_text(encoding="utf-8")
    )
    assert archived_release["project_version"] == "1.2.0"

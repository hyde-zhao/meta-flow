"""提交快照排除 gitignored/既有未跟踪文件并可清理构建产物（MFP-0030）。"""

from __future__ import annotations

import json
import os
import subprocess

import pytest

from meta_flow import guard
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.task import TaskError, create_task, start_task, submit_task
from meta_flow.workspace import workspace_add_project, workspace_init


def _acceptance():
    return [{"id": "A1", "method": "artifact", "expect": "完成"}]


def _env(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    install_root(root)
    workspace_init(root, "Demo")
    sub = root / "frontend"
    workspace_add_project(root, "frontend", "frontend")
    subprocess.run(["git", "init", "-b", "main"], cwd=sub, check=True, capture_output=True)
    with (sub / ".gitignore").open("a", encoding="utf-8") as handle:
        handle.write("*.egg-info/\n")
    return root, root / "demo-contract", sub


def _workspace_task(root, *, projects, operations, allowed_paths):
    """workspace scope 契约文档任务（T097/BUG-0037 形态）。"""
    return create_task(
        root,
        "workspace 契约文档",
        kind="document",
        risk="low",
        scope_mode="workspace",
        scope_projects=list(projects),
        scope_operations=list(operations),
        scope_justification="workspace 契约文档任务；子项目只读引用",
        actor_role="manager",
        allowed_paths=list(allowed_paths),
        acceptance=_acceptance(),
    )


def _worker_files(contract, task_id):
    tail = task_id.rsplit("-", 1)[-1]
    bundle = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / tail
    (bundle / "dev-record.md").write_text("# dev\n完成\n", encoding="utf-8")
    (bundle / "handoff.md").write_text("# handoff\n完成\n", encoding="utf-8")


def test_submit_allows_gitignored_build_artifacts(tmp_path, monkeypatch):
    root, contract, sub = _env(tmp_path, monkeypatch)
    create_task(
        root,
        "前端任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    # task start 前已存在的未跟踪文件与构建产物
    (sub / "notes.txt").write_text("pre-existing\n", encoding="utf-8")
    egg = sub / "src" / "meta_flow.egg-info"
    egg.mkdir(parents=True)
    (egg / "PKG-INFO").write_text("before\n", encoding="utf-8")
    start_task(sub, "R1-P1-T001")

    # start 后构建产物重新生成（mtime/size 变化）、既有未跟踪文件被修改
    (egg / "PKG-INFO").write_text("rebuilt metadata\n", encoding="utf-8")
    (sub / "notes.txt").write_text("changed\n", encoding="utf-8")
    (sub / "src").mkdir(exist_ok=True)
    (sub / "src" / "main.py").write_text("print('ok')\n", encoding="utf-8")

    _worker_files(contract, "R1-P1-T001")
    data = submit_task(sub, "R1-P1-T001")
    assert data["status"] == "submitted"

    bundle = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T001"
    snapshot = json.loads((bundle / "evidence" / "worktree-start.json").read_text(encoding="utf-8"))
    assert not any("egg-info" in path for path in snapshot)
    meta = json.loads(
        (bundle / "evidence" / "worktree-start-meta.json").read_text(encoding="utf-8")
    )
    assert "notes.txt" in meta["untracked"]


def test_legacy_snapshot_ignored_entries_do_not_block(tmp_path, monkeypatch):
    root, contract, sub = _env(tmp_path, monkeypatch)
    create_task(
        root,
        "前端任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    bundle = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T001"
    snapshot_path = bundle / "evidence" / "worktree-start.json"
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    # 旧版本快照会包含安装镜像（gitignored）条目
    snapshot[".claude/agents/worker.md"] = [1, 1]
    snapshot["CLAUDE.md"] = [1, 1]
    snapshot_path.write_text(json.dumps(snapshot), encoding="utf-8")
    (sub / ".claude" / "agents").mkdir(parents=True, exist_ok=True)
    (sub / ".claude" / "agents" / "worker.md").write_text("changed\n", encoding="utf-8")
    (sub / "CLAUDE.md").write_text("@contract\n", encoding="utf-8")

    _worker_files(contract, "R1-P1-T001")
    assert submit_task(sub, "R1-P1-T001")["status"] == "submitted"


def test_submit_still_rejects_out_of_scope_source(tmp_path, monkeypatch):
    root, contract, sub = _env(tmp_path, monkeypatch)
    create_task(
        root,
        "前端任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    (sub / "outside.txt").write_text("越界\n", encoding="utf-8")
    _worker_files(contract, "R1-P1-T001")
    with pytest.raises(TaskError, match="allowed_paths"):
        submit_task(sub, "R1-P1-T001")


def test_unchanged_snapshot_entries_allowed(tmp_path, monkeypatch):
    """A1/N1：start 与 submit 目录不同（workspace 根 vs contract）时，只比较实际变更。"""
    root, contract, sub = _env(tmp_path, monkeypatch)
    guide = sub / "docs" / "guide.md"
    guide.parent.mkdir(parents=True)
    guide.write_text("original\n", encoding="utf-8")
    _workspace_task(
        root,
        projects=["frontend"],
        operations=["read"],
        allowed_paths=["CLAUDE.md", ".claude/**"],
    )
    start_task(root, "R1-P1-T001")
    # 只读子项目文件 touch（mtime 变化、内容不变）不算变更。
    stat = guide.stat()
    os.utime(guide, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    bundle = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T001"
    snapshot = json.loads(
        (bundle / "evidence" / "worktree-start.json").read_text(encoding="utf-8")
    )
    assert "frontend/docs/guide.md" in snapshot
    _worker_files(contract, "R1-P1-T001")
    data = submit_task(contract, "R1-P1-T001")
    assert data["status"] == "submitted"
    assert not data.get("snapshot_warnings")


def test_workspace_contract_task_submit(tmp_path, monkeypatch):
    """N5：workspace scope 契约文档任务的实际允许变更可提交。"""
    root, contract, _sub = _env(tmp_path, monkeypatch)
    _workspace_task(
        root,
        projects=["frontend"],
        operations=["read"],
        allowed_paths=["CLAUDE.md", ".claude/**"],
    )
    start_task(root, "R1-P1-T001")
    (root / "CLAUDE.md").write_text("# workspace 契约文档更新\n", encoding="utf-8")
    _worker_files(contract, "R1-P1-T001")
    bundle = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T001"
    snapshot_before = (bundle / "evidence" / "worktree-start.json").read_bytes()
    data = submit_task(contract, "R1-P1-T001")
    assert data["status"] == "submitted"
    # 合法变更在 start 根内被识别（未被误判为越界），证据快照不被重写。
    assert (bundle / "evidence" / "worktree-start.json").read_bytes() == snapshot_before


def test_legacy_snapshot_compat(tmp_path, monkeypatch):
    """A4/N4：旧快照无 root 元数据且路径完全错位时只读兼容（warning，不重写证据）。"""
    root, contract, _sub = _env(tmp_path, monkeypatch)
    _workspace_task(
        root,
        projects=["frontend"],
        operations=["read"],
        allowed_paths=["CLAUDE.md", ".claude/**"],
    )
    start_task(root, "R1-P1-T001")
    bundle = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T001"
    meta_path = bundle / "evidence" / "worktree-start-meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta.pop("root", None)
    meta.pop("exclude", None)
    meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    snapshot_path = bundle / "evidence" / "worktree-start.json"
    snapshot_before = snapshot_path.read_bytes()
    _worker_files(contract, "R1-P1-T001")
    data = submit_task(contract, "R1-P1-T001")
    assert data["status"] == "submitted"
    warnings = data.get("snapshot_warnings") or []
    assert any("旧快照" in item for item in warnings)
    assert snapshot_path.read_bytes() == snapshot_before


def test_guard_allows_worker_cleaning_build_artifacts(tmp_path, monkeypatch):
    _root, _contract, sub = _env(tmp_path, monkeypatch)
    create_task(
        _root,
        "前端任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    monkeypatch.setenv("MF_ROLE", "worker")

    def bash(command):
        return {"tool_name": "Bash", "cwd": str(sub), "tool_input": {"command": command}}

    assert guard.pretool_decision(bash("rm -rf src/meta_flow.egg-info")) is None
    assert guard.pretool_decision(bash("rm -rf tests/fixtures")) is not None


def _git_commit_all(path):
    subprocess.run(
        ["git", "-c", "user" + chr(46) + "email=test", "-c", "user" + chr(46) + "name=test", "add", "-A"],
        cwd=path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-c", "user" + chr(46) + "email=test", "-c", "user" + chr(46) + "name=test", "commit", "-m", "init"],
        cwd=path,
        check=True,
        capture_output=True,
    )


def _tracked_outside_env(tmp_path, monkeypatch):
    root, contract, sub = _env(tmp_path, monkeypatch)
    docs = sub / "docs"
    docs.mkdir()
    (docs / "guide.md").write_text("original", encoding="utf-8")
    _git_commit_all(sub)
    create_task(
        root,
        "内容判定",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    return root, contract, sub, docs / "guide.md"


def test_snapshot_entry_records_content_hash(tmp_path, monkeypatch):
    root, contract, sub, guide = _tracked_outside_env(tmp_path, monkeypatch)
    bundle = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T001"
    snapshot = json.loads(
        (bundle / "evidence" / "worktree-start.json").read_text(encoding="utf-8")
    )
    entry = snapshot["docs/guide.md"]
    assert entry["content_hash"].startswith("sha256:")
    assert entry["git_tracked"] is True
    assert entry["ignored"] is False


def test_touch_without_content_change_does_not_block(tmp_path, monkeypatch):
    import os

    root, contract, sub, guide = _tracked_outside_env(tmp_path, monkeypatch)
    stat = guide.stat()
    os.utime(guide, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1000000))
    _worker_files(contract, "R1-P1-T001")
    assert submit_task(sub, "R1-P1-T001")["status"] == "submitted"


def test_same_size_content_change_with_restored_mtime_is_rejected(tmp_path, monkeypatch):
    import os

    root, contract, sub, guide = _tracked_outside_env(tmp_path, monkeypatch)
    stat = guide.stat()
    guide.write_text("modified", encoding="utf-8")
    os.utime(guide, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    _worker_files(contract, "R1-P1-T001")
    with pytest.raises(TaskError, match="allowed_paths"):
        submit_task(sub, "R1-P1-T001")


def test_restored_content_does_not_block(tmp_path, monkeypatch):
    import os

    root, contract, sub, guide = _tracked_outside_env(tmp_path, monkeypatch)
    stat = guide.stat()
    guide.write_text("temporary", encoding="utf-8")
    os.utime(guide, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1000000))
    guide.write_text("original", encoding="utf-8")
    _worker_files(contract, "R1-P1-T001")
    assert submit_task(sub, "R1-P1-T001")["status"] == "submitted"


def test_local_mfp_write_is_audited(tmp_path, monkeypatch):
    root, contract, _sub = _env(tmp_path, monkeypatch)
    from meta_flow import improve

    improve.new_improvement(root, "本地改进", local=True)
    log = (contract / "state" / "READ-LOG.ndjson").read_text(encoding="utf-8")
    assert "local-mfp" in log


_LARGE_BYTES = 17 * 1024 * 1024


def _large_tracked_outside_env(tmp_path, monkeypatch):
    import os

    root, contract, sub = _env(tmp_path, monkeypatch)
    docs = sub.joinpath("docs")
    docs.mkdir()
    big = docs.joinpath("big.bin")
    big.write_bytes(b"a" * _LARGE_BYTES)
    _git_commit_all(sub)
    create_task(
        root,
        "大文件内容判定",
        risk="low",
        delivery="frontend",
        allowed_paths=["src" + os.sep + "**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    return root, contract, sub, big


def test_large_tracked_same_size_change_with_restored_mtime_is_rejected(
    tmp_path, monkeypatch
):
    import os

    root, contract, sub, big = _large_tracked_outside_env(tmp_path, monkeypatch)
    bundle = contract.joinpath("roadmap", "R1", "phases", "P1", "tasks", "T001")
    snapshot = json.loads(
        bundle.joinpath("evidence", "worktree-start.json").read_text(encoding="utf-8")
    )
    entry = next(value for key, value in snapshot.items() if key.endswith("big.bin"))
    assert entry["content_hash"] is not None
    assert entry["git_tracked"] is True
    stat = big.stat()
    payload = bytearray(big.read_bytes())
    payload[0] = ord("b")
    big.write_bytes(bytes(payload))
    os.utime(big, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    _worker_files(contract, "R1-P1-T001")
    with pytest.raises(TaskError, match="allowed_paths"):
        submit_task(sub, "R1-P1-T001")


def test_large_tracked_touch_does_not_block(tmp_path, monkeypatch):
    import os

    root, contract, sub, big = _large_tracked_outside_env(tmp_path, monkeypatch)
    stat = big.stat()
    os.utime(big, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1000000))
    _worker_files(contract, "R1-P1-T001")
    assert submit_task(sub, "R1-P1-T001")["status"] == "submitted"

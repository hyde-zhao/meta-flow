"""SP-01 ROLE-A3/A7（N4）：评审独立性与 verify 只读审计范围。"""

from __future__ import annotations

import pytest

from meta_flow import context, guard
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.task import (
    TaskError,
    create_task,
    load_task,
    start_task,
    submit_task,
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
    monkeypatch.chdir(sub)
    monkeypatch.setenv("MF_ROLE", "worker")
    return {"root": root, "contract": contract, "sub": sub}


def _payload(tool, cwd, path):
    return {"tool_name": tool, "cwd": str(cwd), "tool_input": {"file_path": str(path)}}


def _write_bundle_files(contract, task_id):
    _path, data = load_task(contract, task_id)
    bundle = _path.parent
    (bundle / "dev-record.md").write_text("# dev\n实现完成\n", encoding="utf-8")
    (bundle / "handoff.md").write_text("# handoff\n完成\n", encoding="utf-8")
    return bundle


def test_self_review_denied(env, monkeypatch):
    """N4：review 任务 start 与实现者同 owner/session → deny；不同身份可开始。"""
    root, contract, _sub = env["root"], env["contract"], env["sub"]
    result = create_task(
        root,
        "实现任务",
        risk="medium",
        review_mode="independent",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id = result["task"]
    review_id = result["review_task"]
    assert review_id

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-impl")
    start_task(root, task_id, owner="w1")
    _write_bundle_files(contract, task_id)
    submit_task(root, task_id)
    _, submitted = load_task(contract, task_id)
    assert submitted["status"] == "submitted"
    assert submitted["implemented_by"] == "w1"
    assert submitted["implemented_session_id"] == "s-impl"

    # 同 owner/session 自评审拒绝
    with pytest.raises(TaskError, match="实现者|同一会话"):
        start_task(root, review_id, owner="w1")

    # 不同 owner/session 是独立评审
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-review")
    started = start_task(root, review_id, owner="w2")
    assert started["status"] == "in_progress"
    independence = started["review"]["independence"]
    assert independence["owner"] == "w2"
    assert independence["session_id"] == "s-review"


def test_verify_task_review_scope_read(env, monkeypatch):
    """ROLE-A7/A14：活动 verify worker 可只读 review.scope（含 contract specs），
    写与 scope 外仍拒绝。"""
    root, contract, sub = env["root"], env["contract"], env["sub"]
    specs = contract / "specs"
    specs.mkdir(parents=True, exist_ok=True)
    (specs / "SPEC-R3-ROLE.md").write_text("# SPEC\n只读审计\n", encoding="utf-8")
    architecture = contract / "architecture"
    architecture.mkdir(parents=True, exist_ok=True)
    (architecture / "ARCH.md").write_text("# ARCH\n", encoding="utf-8")

    result = create_task(
        root,
        "验证任务",
        kind="verify",
        risk="low",
        delivery="frontend",
        review_scope=["specs/**"],
        acceptance=_acceptance(),
    )
    task_id = result["task"]
    start_task(root, task_id, owner="v1")

    # guard：review.scope 内 contract 文件只读放行
    assert (
        guard.pretool_decision(
            _payload("Read", sub, specs / "SPEC-R3-ROLE.md")
        )
        is None
    )
    # scope 外 contract 基线仍拒绝
    assert (
        guard.pretool_decision(_payload("Read", sub, architecture / "ARCH.md"))
        is not None
    )
    # 写仍拒绝（只读审计范围）
    assert (
        guard.pretool_decision(_payload("Write", sub, specs / "SPEC-R3-ROLE.md"))
        is not None
    )

    # mf context expand：review.scope 内可读
    text = context.expand(
        sub,
        "specs/SPEC-R3-ROLE.md",
        reason="packet_missing",
        actor="worker",
    )["text"]
    assert "只读审计" in text
    with pytest.raises(context.ContextError):
        context.expand(
            sub, "architecture/ARCH.md", reason="packet_missing", actor="worker"
        )

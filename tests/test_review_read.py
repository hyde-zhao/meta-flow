"""review 任务读取 review_scope 大文件与只读 expand（MFP-0027）。"""

from __future__ import annotations

import pytest

from meta_flow import context, guard
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.task import create_task, start_task, submit_task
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
    return root, root / "demo-contract", sub


def _payload(tool, cwd, path):
    return {"tool_name": tool, "cwd": str(cwd), "tool_input": {"file_path": str(path)}}


def _bash(command, cwd):
    return {"tool_name": "Bash", "cwd": str(cwd), "tool_input": {"command": command}}


def _review_env(tmp_path, monkeypatch):
    root, contract, sub = _env(tmp_path, monkeypatch)
    result = create_task(
        root,
        "高风险改动",
        risk="high",
        delivery="frontend",
        review_scope=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(sub, task_id)
    bundle = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / ("T" + task_id[-3:])
    (bundle / "dev-record.md").write_text("# dev\n完成\n", encoding="utf-8")
    (bundle / "handoff.md").write_text("# handoff\n完成\n", encoding="utf-8")
    submit_task(sub, task_id)
    start_task(sub, review_id)
    (sub / "src").mkdir(parents=True, exist_ok=True)
    big = sub / "src" / "big.py"
    big.write_text("x" * (70 * 1024), encoding="utf-8")
    outside = sub / "docs" / "big.md"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text("x" * (70 * 1024), encoding="utf-8")
    monkeypatch.setenv("MF_ROLE", "worker")
    return root, contract, sub, big, outside, review_id


def test_review_read_budget_exempts_review_scope(tmp_path, monkeypatch):
    _root, _contract, sub, big, outside, _review = _review_env(tmp_path, monkeypatch)
    assert guard.pretool_decision(_payload("Read", sub, big)) is None
    decision = guard.pretool_decision(_payload("Read", sub, outside))
    assert decision is not None
    assert "读预算" in decision["hookSpecificOutput"]["permissionDecisionReason"]

    assert guard.pretool_decision(_bash(f"cat {big}", sub)) is None
    decision = guard.pretool_decision(_bash(f"cat {outside}", sub))
    assert decision is not None


def test_review_expand_review_scope_and_audit(tmp_path, monkeypatch):
    _root, contract, sub, big, outside, _review = _review_env(tmp_path, monkeypatch)
    expanded = context.expand(sub, str(big), reason="packet_missing", actor="worker")
    assert expanded["bytes"] == 70 * 1024
    with pytest.raises(context.ContextError, match="allowed_paths"):
        context.expand(sub, str(outside), reason="packet_missing", actor="worker")
    log = (contract / "state" / "READ-LOG.ndjson").read_text(encoding="utf-8")
    assert "context.expand" in log


def test_review_scope_negative_still_denied_for_other_files(tmp_path, monkeypatch):
    _root, contract, sub, _big, _outside, _review = _review_env(tmp_path, monkeypatch)
    other_task = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T999" / "dev-record.md"
    other_task.parent.mkdir(parents=True, exist_ok=True)
    other_task.write_text("# other\n", encoding="utf-8")
    decision = guard.pretool_decision(_payload("Read", sub, other_task))
    assert decision is not None


def test_review_scope_negative_still_denied(tmp_path, monkeypatch):
    """N10：review 读取 review_scope 之外的源码或任务仍拒绝。"""
    _root, contract, sub, _big, outside, _review = _review_env(tmp_path, monkeypatch)
    decision = guard.pretool_decision(_payload("Read", sub, outside))
    assert decision is not None
    other_task = (
        contract
        / "roadmap"
        / "R1"
        / "phases"
        / "P1"
        / "tasks"
        / "T999"
        / ("dev-record" + chr(46) + "md")
    )
    other_task.parent.mkdir(parents=True, exist_ok=True)
    other_task.write_text("# other" + chr(10), encoding="utf-8")
    decision = guard.pretool_decision(_payload("Read", sub, other_task))
    assert decision is not None


def test_review_scope_inherits_target_allowed_paths(tmp_path, monkeypatch):
    """R08：review.scope 为空时继承被评审任务 allowed_paths。"""
    root, contract, sub = _env(tmp_path, monkeypatch)
    import yaml as yaml_mod

    result = create_task(
        root,
        "继承范围",
        risk="high",
        delivery="frontend",
        allowed_paths=["src" + chr(47) + "**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(sub, task_id)
    bundle = (
        contract
        / "roadmap"
        / "R1"
        / "phases"
        / "P1"
        / "tasks"
        / ("T" + task_id[-3:])
    )
    (bundle / ("dev-record" + chr(46) + "md")).write_text(
        "# dev" + chr(10), encoding="utf-8"
    )
    (bundle / ("handoff" + chr(46) + "md")).write_text(
        "# handoff" + chr(10), encoding="utf-8"
    )
    submit_task(sub, task_id)
    start_task(sub, review_id)
    review_path = (
        contract
        / "roadmap"
        / "R1"
        / "phases"
        / "P1"
        / "tasks"
        / ("T" + review_id[-3:])
        / ("TASK" + chr(46) + "yaml")
    )
    review_data = yaml_mod.safe_load(review_path.read_text(encoding="utf-8"))
    scope = review_data["review"]["scope"]
    assert any("src" in str(item) for item in scope)
    (sub / "src").mkdir(parents=True, exist_ok=True)
    big = sub / "src" / ("big" + chr(46) + "py")
    big.write_text("x" * (70 * 1024), encoding="utf-8")
    outside = sub / "docs" / ("big" + chr(46) + "md")
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text("x" * (70 * 1024), encoding="utf-8")
    monkeypatch.setenv("MF_ROLE", "worker")
    assert guard.pretool_decision(_payload("Read", sub, big)) is None
    decision = guard.pretool_decision(_payload("Read", sub, outside))
    assert decision is not None


def test_verify_scope_and_verifier_bundle(tmp_path, monkeypatch):
    """R14：verify 任务默认只读 specs 基线；返工任务只读 verifies 报告。"""
    root, contract, sub = _env(tmp_path, monkeypatch)
    from pathlib import Path

    import yaml as yaml_mod

    result = create_task(
        root,
        "验证任务",
        kind="verify",
        risk="low",
        delivery="frontend",
        acceptance=_acceptance(),
    )
    verify_id = result["task"]
    start_task(sub, verify_id)
    monkeypatch.setenv("MF_ROLE", "worker")
    specs = Path(contract, "specs")
    specs.mkdir(exist_ok=True)
    spec_file = specs.joinpath("SPEC-DEMO" + chr(46) + "md")
    spec_file.write_text("# spec" + chr(10), encoding="utf-8")
    assert guard.pretool_decision(_payload("Read", sub, spec_file)) is None
    requirement = Path(contract, "requirements", "INDEX" + chr(46) + "md")
    decision = guard.pretool_decision(_payload("Read", sub, requirement))
    assert decision is not None

    verify_bundle = Path(
        contract,
        "roadmap",
        "R1",
        "phases",
        "P1",
        "tasks",
        ("T" + verify_id[-3:]),
    )
    report = verify_bundle.joinpath("handoff" + chr(46) + "md")
    report.write_text("# verify" + chr(10), encoding="utf-8")
    verify_bundle.joinpath("dev-record" + chr(46) + "md").write_text(
        "# verify dev" + chr(10), encoding="utf-8"
    )
    submit_task(sub, verify_id)

    impl = create_task(
        root,
        "实现任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src" + chr(47) + "**"],
        acceptance=_acceptance(),
    )
    impl_id = impl["task"]
    start_task(sub, impl_id)
    impl_path = Path(
        contract,
        "roadmap",
        "R1",
        "phases",
        "P1",
        "tasks",
        ("T" + impl_id[-3:]),
        ("TASK" + chr(46) + "yaml"),
    )
    impl_data = yaml_mod.safe_load(impl_path.read_text(encoding="utf-8"))
    impl_data["verifies"] = [verify_id]
    impl_path.write_text(
        yaml_mod.safe_dump(impl_data, sort_keys=False), encoding="utf-8"
    )
    assert guard.pretool_decision(_payload("Read", sub, report)) is None
    decision = guard.pretool_decision(_payload("Write", sub, report))
    assert decision is not None

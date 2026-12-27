"""BUG 生命周期与 viewer 独立性测试（F4/0045/本地 quant 0007）。

覆盖 N6：bug verify/close 先比 fix_session，再比唯一 identity；
同 session 拒绝；同名不同 session 允许并写 ledger；同名无 session fail-closed。
"""

from __future__ import annotations

import json

import pytest

from meta_flow import bug
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.workspace import workspace_init


@pytest.fixture()
def bug_env(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    install_root(root)
    workspace_init(root, "Demo")
    return root, root / "demo-contract"


def _verification_bug(root):
    return bug.add_bug(
        root,
        "同子项目验证 BUG",
        flow="verification",
        subproject="frontend",
        delivery="frontend",
    )


def _fixed_bug(root, *, fix_session="fix-session"):
    item = _verification_bug(root)
    return bug.update_bug(
        root,
        item["id"],
        status="fixed",
        fix_owner="worker",
        fix_session=fix_session,
    )


def _events(contract):
    path = contract / "state" / "ledger.ndjson"
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_same_session_viewer_denied_verify_and_close(bug_env):
    """N6：fix_session 与 viewer_session 相同 → verify/close 均拒绝。"""
    root, _contract = bug_env
    item = _fixed_bug(root)
    with pytest.raises(bug.BugError, match="同一会话"):
        bug.verify_bug(root, item["id"], by="worker", viewer_session="fix-session")

    verified = bug.verify_bug(
        root, item["id"], by="worker", viewer_session="viewer-session"
    )
    assert verified["status"] == "verified"
    with pytest.raises(bug.BugError, match="同一会话"):
        bug.close_bug(
            root,
            item["id"],
            verification="pytest -q tests/test_x.py",
            by="worker",
            viewer_session="fix-session",
        )


def test_same_name_different_session_allowed_and_ledger(bug_env):
    """N6：同名但 session 不同 → 允许并写 bug.verify.cross_session。"""
    root, contract = bug_env
    item = _fixed_bug(root)
    verified = bug.verify_bug(
        root, item["id"], by="worker", viewer_session="viewer-session"
    )
    assert verified["status"] == "verified"
    assert verified["verified_by"] == "worker"
    events = _events(contract)
    verify_events = [
        event
        for event in events
        if event.get("event") == "bug.verify.cross_session"
        and event.get("action") == "verify"
    ]
    assert verify_events
    assert verify_events[-1]["fix_owner"] == "worker"
    assert verify_events[-1]["fix_session"] == "fix-session"
    assert verify_events[-1]["viewer_session"] == "viewer-session"

    closed = bug.close_bug(
        root,
        item["id"],
        verification="pytest -q tests/test_x.py",
        resolution="复验通过",
        by="worker",
        viewer_session="viewer-session",
    )
    assert closed["status"] == "closed"
    assert closed["closure_type"] == "viewer"
    events = _events(contract)
    assert any(
        event.get("event") == "bug.verify.cross_session"
        and event.get("action") == "close"
        and event.get("viewer_session") == "viewer-session"
        for event in events
    )
    closed_event = [
        event for event in events if event.get("event") == "bug.closed"
    ][-1]
    assert closed_event["fix_session"] == "fix-session"
    assert closed_event["viewer_session"] == "viewer-session"


def test_missing_fix_session_same_name_fail_closed(bug_env):
    """N6：fix_session 缺失且同名无 session 证明 → fail-closed。"""
    root, _contract = bug_env
    item = _fixed_bug(root, fix_session=None)
    with pytest.raises(bug.BugError, match="无法证明"):
        bug.verify_bug(root, item["id"], by="worker")

    # 不同名 viewer（无 session）允许，但不写 cross_session ledger。
    verified = bug.verify_bug(root, item["id"], by="reviewer")
    assert verified["status"] == "verified"
    assert verified["verified_by"] == "reviewer"


def test_different_name_viewer_with_session_allowed(bug_env):
    """N6：不同名 viewer 不信同名规则；fix_session 不同也不误拒。"""
    root, contract = bug_env
    item = _fixed_bug(root)
    verified = bug.verify_bug(
        root, item["id"], by="reviewer", viewer_session="reviewer-session"
    )
    assert verified["status"] == "verified"
    events = _events(contract)
    assert not any(
        event.get("event") == "bug.verify.cross_session"
        and event.get("action") == "verify"
        for event in events
    )
    closed = bug.close_bug(
        root,
        item["id"],
        verification="pytest -q tests/test_x.py",
        by="reviewer",
        viewer_session="reviewer-session",
    )
    assert closed["status"] == "closed"


def test_fix_session_present_viewer_session_missing_fail_closed(bug_env):
    """R7：fix_session 存在而 viewer_session 缺失 → 改名也不能绕过，fail-closed。"""
    root, contract = bug_env
    item = _fixed_bug(root)
    with pytest.raises(bug.BugError, match="缺少 session_id"):
        bug.verify_bug(root, item["id"], by="reviewer")

    verified = bug.verify_bug(
        root,
        item["id"],
        by="reviewer",
        viewer_session="viewer-session",
        viewer_session_source="explicit",
    )
    assert verified["status"] == "verified"
    events = _events(contract)
    verified_event = [
        event for event in events if event.get("event") == "bug.verified"
    ][-1]
    assert verified_event["viewer_session"] == "viewer-session"
    assert verified_event["viewer_session_source"] == "explicit"


def _record_task_session(contract, session: str) -> None:
    """0148：在 contract 记录真实任务会话（heartbeat/ledger 合法来源）。"""
    task_dir = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T001"
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "TASK.yaml").write_text(
        "id: R1-P1-T001\nstatus: in_progress\ndelivery: frontend\n",
        encoding="utf-8",
    )
    (task_dir / "heartbeat.json").write_text(
        json.dumps({"task": "R1-P1-T001", "session_id": session}),
        encoding="utf-8",
    )


def test_cli_bug_viewer_session_channels(bug_env, monkeypatch):
    """R7/0148：--viewer-session 与锚点兜底是合法通道；env 缺失时由 bug.py 拒绝。"""
    import argparse

    from meta_flow import cli as cli_module

    root, contract = bug_env
    item = _fixed_bug(root)
    _record_task_session(contract, "viewer-session")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(
        cli_module,
        "_worker_task_scope",
        lambda args: ("worker", root, "frontend"),
    )
    args = argparse.Namespace(
        project_dir=str(root),
        bug_id=item["id"],
        by="reviewer",
        viewer_session="viewer-session",
        evidence=None,
        subproject=None,
    )
    assert cli_module._cmd_bug_verify(args) == 0

    close_args = argparse.Namespace(
        project_dir=str(root),
        bug_id=item["id"],
        verification="pytest -q tests/test_x.py",
        resolution="复验通过",
        confirmed_by=None,
        note=None,
        by="reviewer",
        viewer_session="viewer-session",
        evidence=None,
        subproject=None,
    )
    assert cli_module._cmd_bug_close(close_args) == 0

    # 锚点兜底：host env 缺失时从锚点取 session（仍由 bug.py 记录/校验）。
    anchor_args = argparse.Namespace(viewer_session=None)
    monkeypatch.setattr(
        cli_module.roles,
        "read_anchor",
        lambda *args, **kwargs: {"session_id": "anchor-session"},
    )
    assert cli_module._bug_session(anchor_args) == ("anchor-session", "anchor")


def test_cli_bug_viewer_session_must_be_recorded(bug_env, monkeypatch):
    """0148：伪造/未记录的 --viewer-session fail-closed；显式通道不受角色静默忽略。"""
    import argparse

    from meta_flow import cli as cli_module

    root, _contract = bug_env
    item = _fixed_bug(root)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(
        cli_module,
        "_worker_task_scope",
        lambda args: ("worker", root, "frontend"),
    )
    forged = argparse.Namespace(
        project_dir=str(root),
        bug_id=item["id"],
        by="reviewer",
        viewer_session="forged-session",
        evidence=None,
        subproject=None,
    )
    with pytest.raises(bug.BugError, match="heartbeat/ledger"):
        cli_module._cmd_bug_verify(forged)


def test_cli_bug_host_session_must_be_recorded(bug_env, monkeypatch):
    """返工 R2：host env 会话未记录 → verify/close fail-closed；记录后通过。"""
    import argparse

    from meta_flow import cli as cli_module

    root, contract = bug_env
    item = _fixed_bug(root)
    # 有会话记录的契约才启用 host/anchor 真实性校验（无记录时 legacy 兼容）。
    _record_task_session(contract, "baseline-task-session")
    monkeypatch.setattr(
        cli_module,
        "_worker_task_scope",
        lambda args: ("worker", root, "frontend"),
    )
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "forged-host-session")
    verify_args = argparse.Namespace(
        project_dir=str(root),
        bug_id=item["id"],
        by="reviewer",
        viewer_session=None,
        evidence=None,
        subproject=None,
    )
    with pytest.raises(bug.BugError, match="heartbeat/ledger"):
        cli_module._cmd_bug_verify(verify_args)

    close_args = argparse.Namespace(
        project_dir=str(root),
        bug_id=item["id"],
        verification="pytest -q tests/test_x.py",
        resolution="复验通过",
        confirmed_by=None,
        note=None,
        by="reviewer",
        viewer_session=None,
        evidence=None,
        subproject=None,
    )
    with pytest.raises(bug.BugError, match="heartbeat/ledger"):
        cli_module._cmd_bug_close(close_args)

    # 记录 host 会话后可复验/关闭（viewer_session_source=host）。
    _record_task_session(contract, "forged-host-session")
    assert cli_module._cmd_bug_verify(verify_args) == 0
    assert cli_module._cmd_bug_close(close_args) == 0


def test_cli_bug_anchor_session_must_be_recorded(bug_env, monkeypatch):
    """返工 R2：锚点会话未记录 → verify/close fail-closed；记录后通过。"""
    import argparse

    from meta_flow import cli as cli_module

    root, contract = bug_env
    item = _fixed_bug(root)
    # 有会话记录的契约才启用 host/anchor 真实性校验（无记录时 legacy 兼容）。
    _record_task_session(contract, "baseline-task-session")
    monkeypatch.setattr(
        cli_module,
        "_worker_task_scope",
        lambda args: ("worker", root, "frontend"),
    )
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(
        cli_module.roles,
        "read_anchor",
        lambda *args, **kwargs: {"session_id": "forged-anchor-session"},
    )
    verify_args = argparse.Namespace(
        project_dir=str(root),
        bug_id=item["id"],
        by="reviewer",
        viewer_session=None,
        evidence=None,
        subproject=None,
    )
    with pytest.raises(bug.BugError, match="heartbeat/ledger"):
        cli_module._cmd_bug_verify(verify_args)

    close_args = argparse.Namespace(
        project_dir=str(root),
        bug_id=item["id"],
        verification="pytest -q tests/test_x.py",
        resolution="复验通过",
        confirmed_by=None,
        note=None,
        by="reviewer",
        viewer_session=None,
        evidence=None,
        subproject=None,
    )
    with pytest.raises(bug.BugError, match="heartbeat/ledger"):
        cli_module._cmd_bug_close(close_args)

    _record_task_session(contract, "forged-anchor-session")
    assert cli_module._cmd_bug_verify(verify_args) == 0
    assert cli_module._cmd_bug_close(close_args) == 0


def test_verification_bug_fix_owner_session_allows_viewer_close(bug_env):
    """A4/0138+0148：0031/0032/0033 形态（fix_session 非空）可被非修复者复验关闭。"""
    root, contract = bug_env
    item = _fixed_bug(root, fix_session="fixer-session")
    _record_task_session(contract, "viewer-session")
    verified = bug.verify_bug(
        root, item["id"], by="worker", viewer_session="viewer-session"
    )
    assert verified["status"] == "verified"
    assert verified["verify_session"] == "viewer-session"
    closed = bug.close_bug(
        root,
        item["id"],
        verification="pytest -q tests/test_x.py",
        by="worker",
        viewer_session="viewer-session",
    )
    assert closed["status"] == "closed"
    assert closed["closure_type"] == "viewer"
    assert closed["fix_owner"] == "worker"
    assert closed["fix_session"] == "fixer-session"
    assert closed["close_session"] == "viewer-session"


def test_mark_fixed_writes_fix_owner_and_session(bug_env):
    """A4/0138：mark_fixed 写 fix_owner/fix_session 并记 ledger（fix 任务验收路径）。"""
    root, contract = bug_env
    item = _verification_bug(root)
    fixed = bug.mark_fixed(
        contract,
        item["id"],
        "R1-P1-T001",
        fix_owner="worker",
        fix_session="fix-session",
    )
    assert fixed is not None
    assert fixed["status"] == "fixed"
    assert fixed["fix_task"] == "R1-P1-T001"
    assert fixed["fix_owner"] == "worker"
    assert fixed["fix_session"] == "fix-session"
    events = _events(contract)
    fixed_event = [event for event in events if event.get("event") == "bug.fixed"][-1]
    assert fixed_event["fix_owner"] == "worker"
    assert fixed_event["fix_session"] == "fix-session"


def test_external_flow_still_requires_user_confirmation(bug_env):
    """回归：external BUG 仍走 pending_user_close → 用户确认关闭。"""
    root, _contract = bug_env
    item = bug.add_bug(root, "外部可见 BUG", flow="external", severity="major")
    bug.update_bug(root, item["id"], status="fixed")
    verified = bug.verify_bug(root, item["id"], by="manager")
    assert verified["status"] == "pending_user_close"
    with pytest.raises(bug.BugError, match="确认人"):
        bug.close_bug(
            root,
            item["id"],
            verification="试运行通过",
            confirmed_by="manager",
            note="确认",
        )
    closed = bug.close_bug(
        root,
        item["id"],
        verification="试运行通过",
        confirmed_by="user-hyde",
        note="用户确认关闭",
    )
    assert closed["status"] == "closed"
    assert closed["confirmation"]["confirmed_by"] == "user-hyde"


def test_sparse_numbers_and_staged_deletion(tmp_path):
    import subprocess

    contract = tmp_path / "contract"
    contract.mkdir()

    def git(*args):
        return subprocess.run(["git", *args], cwd=contract, check=True, capture_output=True)

    git("init", "-q")
    for rel in ("bugs/BUG-0024.yaml", "roadmap/R3/bugs/BUG-0035.yaml",
                "archive/R2/bugs/BUG-0043.yaml"):
        path = contract / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("history")
    git("add", ".")
    assert bug._next_id(contract) == "BUG-0044"
    git("-c", "user.name=Tests", "-c", "user.email=test@localhost", "commit", "-qm", "base")
    git("sparse-checkout", "set", "--no-cone", "/bugs/BUG-0024.yaml")
    assert not (contract / "archive/R2/bugs/BUG-0043.yaml").exists()
    assert bug._next_id(contract) == "BUG-0044"
    git("rm", "--sparse", "--cached", "archive/R2/bugs/BUG-0043.yaml")
    assert bug._next_id(contract) == "BUG-0044"
    (contract / "bugs/BUG-0044.yaml").write_text("working")
    assert bug._next_id(contract) == "BUG-0045"
    assert (contract / "bugs/BUG-0024.yaml").read_text() == "history"


def test_concurrent_bug_creators_preserve_both(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    import yaml

    def create(n):
        return bug._create_bug(tmp_path, {"title": str(n)})

    with ThreadPoolExecutor(4) as pool:
        ids = list(pool.map(create, range(8)))
    assert len(set(ids)) == 8
    for n, ident in enumerate(ids):
        data = yaml.safe_load((tmp_path / "bugs" / f"{ident}.yaml").read_text())
        assert data["id"] == ident and data["title"] == str(n)


def test_unreadable_git_cannot_allocate(tmp_path):
    (tmp_path / ".git").write_text("gitdir: missing")
    with pytest.raises(bug.BugError, match="Git"):
        bug._next_id(tmp_path)

"""读取策略回归：>64KB 分段读取、expand 区间与 READ-LOG（R3-P4-T012）。"""

from __future__ import annotations

import pytest

from meta_flow import context, guard
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.task import create_task, start_task
from meta_flow.workspace import workspace_add_project, workspace_init

SEP = chr(47)
DOT = chr(46)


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
    sub = root / "frontend"
    workspace_add_project(root, "frontend", "frontend")
    monkeypatch.setenv("MF_ROLE", "worker")
    return root, root / "demo-contract", sub


def _payload(tool, cwd, path, **extra):
    payload = {
        "tool_name": tool,
        "cwd": str(cwd),
        "tool_input": {"file_path": str(path)},
    }
    payload.update(extra)
    return payload


def test_large_read_requires_segmented_expand(env):
    """MFP-0047/N2：>64KB 整文件 Read/cat 拒绝；分段 Read/expand 放行并审计。"""
    root, contract, sub = env
    create_task(
        root,
        "大文件读取",
        risk="low",
        delivery="frontend",
        allowed_paths=["src" + SEP + "**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    big = sub.joinpath("src", "big" + DOT + "py")
    big.parent.mkdir(parents=True, exist_ok=True)
    big.write_text(("x" * 70 * 1024) + chr(10), encoding="utf-8")

    # 整文件 Read / cat 拒绝
    assert guard.pretool_decision(_payload("Read", sub, big)) is not None
    command = "cat " + str(big)
    assert (
        guard.pretool_decision(
            {"tool_name": "Bash", "cwd": str(sub), "tool_input": {"command": command}}
        )
        is not None
    )
    # Read offset/limit 分段放行
    segmented = _payload("Read", sub, big)
    segmented["tool_input"]["offset"] = 0
    segmented["tool_input"]["limit"] = 1024
    assert guard.pretool_decision(segmented) is None

    # expand 区间/max-bytes + READ-LOG
    expanded = context.expand(
        sub,
        "src" + SEP + "big" + DOT + "py",
        reason="packet_missing",
        actor="worker",
        start=0,
        end=1024,
    )
    assert expanded["start"] == 0
    assert expanded["end"] == 1024
    assert expanded["segmented"] is True

    segment = context.expand(
        sub,
        "src" + SEP + "big" + DOT + "py",
        reason="packet_missing",
        actor="worker",
        start=1024,
        max_bytes=512,
    )
    assert segment["start"] == 1024
    assert segment["end"] == 1536
    with pytest.raises(context.ContextError, match="max-bytes"):
        context.expand(
            sub,
            "src" + SEP + "big" + DOT + "py",
            reason="packet_missing",
            actor="worker",
            start=0,
            end=100,
            max_bytes=10,
        )
    with pytest.raises(context.ContextError, match="--end"):
        context.expand(
            sub,
            "src" + SEP + "big" + DOT + "py",
            reason="packet_missing",
            actor="worker",
            start=10,
            end=5,
        )

    log = (contract / "state" / "READ-LOG.ndjson").read_text(encoding="utf-8")
    assert "context.expand" in log
    assert '"segmented": true' in log
    assert '"start": 1024' in log
    assert '"end": 1536' in log


def test_expand_large_file_without_segment_rejected(env):
    """MFP-0047：超过 expand 上限（256KB）必须分段，不得整文件输出。"""
    root, _contract, sub = env
    create_task(
        root,
        "超大文件",
        risk="low",
        delivery="frontend",
        allowed_paths=["src" + SEP + "**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    huge = sub.joinpath("src", "huge" + DOT + "py")
    huge.parent.mkdir(parents=True, exist_ok=True)
    huge.write_text("x" * (300 * 1024), encoding="utf-8")
    with pytest.raises(context.ContextError, match="expand 上限"):
        context.expand(
            sub,
            "src" + SEP + "huge" + DOT + "py",
            reason="packet_missing",
            actor="worker",
        )
    expanded = context.expand(
        sub,
        "src" + SEP + "huge" + DOT + "py",
        reason="packet_missing",
        actor="worker",
        start=0,
        max_bytes=1024,
    )
    assert expanded["end"] == 1024


def test_expand_full_range_oversize_rejected(env):
    """R1：--start 0 读取整文件也不得绕过 256KB 单段上限。"""
    root, _contract, sub = env
    create_task(
        root,
        "整段读取",
        risk="low",
        delivery="frontend",
        allowed_paths=["src" + SEP + "**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    huge = sub.joinpath("src", "huge" + DOT + "py")
    huge.parent.mkdir(parents=True, exist_ok=True)
    huge.write_text("x" * (300 * 1024), encoding="utf-8")
    with pytest.raises(context.ContextError, match="expand 上限"):
        context.expand(
            sub,
            "src" + SEP + "huge" + DOT + "py",
            reason="packet_missing",
            actor="worker",
            start=0,
            end=300 * 1024,
        )
    with pytest.raises(context.ContextError, match="expand 上限"):
        context.expand(
            sub,
            "src" + SEP + "huge" + DOT + "py",
            reason="packet_missing",
            actor="worker",
            start=0,
        )

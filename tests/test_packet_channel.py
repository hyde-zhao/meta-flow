"""packet 本地副本写入与 must_read 契约基线只读通道（MFP-0025）。"""

from __future__ import annotations

import re

import pytest

from meta_flow import context, guard, req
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


def _write_source(path, text="# source\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _payload(tool, cwd, path):
    return {"tool_name": tool, "cwd": str(cwd), "tool_input": {"file_path": str(path)}}


def test_worker_can_write_current_task_local_copies(tmp_path, monkeypatch):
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

    for relative in (
        ".meta-flow/handoffs/R1-P1-T001.md",
        ".meta-flow/dev-records/R1-P1-T001.md",
    ):
        assert guard.pretool_decision(_payload("Write", sub, sub / relative)) is None
    # 其他任务/其他 .meta-flow 文件仍拒绝
    assert guard.pretool_decision(
        _payload("Write", sub, sub / ".meta-flow/handoffs/R1-P1-T999.md")
    ) is not None
    assert guard.pretool_decision(
        _payload("Write", sub, sub / ".meta-flow/session-role.json")
    ) is not None


def test_expand_must_read_contract_baseline_only(tmp_path, monkeypatch):
    root, contract, sub = _env(tmp_path, monkeypatch)
    req.add_requirement(root, "登录", acceptance=["成功"])
    _write_source(contract / "improvements" / "MFP-0001.yaml", "id: MFP-0001\n")
    create_task(
        root,
        "前端任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
        inputs={
            "requirements": ["REQ-0001"],
            "improvements": ["MFP-0001"],
            "standards": ["VERSION"],
        },
    )
    start_task(sub, "R1-P1-T001")

    for path in (
        "requirements/REQ-0001.md",
        "improvements/MFP-0001.yaml",
        "standards/VERSION.md",
    ):
        expanded = context.expand(sub, path, reason="packet_missing", actor="worker")
        assert expanded["bytes"] > 0
    log = (contract / "state" / "READ-LOG.ndjson").read_text(encoding="utf-8")
    assert log.count("context.expand") >= 3

    with pytest.raises(context.ContextError, match="must_read|契约基线"):
        context.expand(sub, "requirements/INDEX.md", reason="packet_missing", actor="worker")
    with pytest.raises(context.ContextError):
        context.expand(sub, "roadmap/ROADMAP.yaml", reason="packet_missing", actor="worker")


def test_readonly_expand_requires_first_executable_token(tmp_path, monkeypatch):
    """R1：只读 expand 豁免必须从首个可执行 token 起，前置命令不放宽。"""
    root, contract, sub = _env(tmp_path, monkeypatch)
    req.add_requirement(root, "登录", acceptance=["成功"])
    _write_source(contract / "improvements" / "MFP-0001.yaml", "id: MFP-0001\n")
    create_task(
        root,
        "前端任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
        inputs={"requirements": ["REQ-0001"], "improvements": ["MFP-0001"]},
    )
    start_task(sub, "R1-P1-T001")
    monkeypatch.setenv("MF_ROLE", "worker")

    # 正例：首个可执行 token 是 mf / 带受控前缀或绝对路径
    assert guard._readonly_expand(
        "mf context expand improvements/MFP-0001.yaml --reason packet_missing"
    )
    assert guard._readonly_expand("/usr/local/bin/mf context expand x --reason packet_missing")
    assert guard._readonly_expand("env mf context expand x --reason packet_missing")

    # 负例：前置命令/链式/写命令后附加 expand 均不豁免
    assert not guard._readonly_expand(
        "git reset --hard src/meta_flow/task.py mf context expand"
    )
    assert not guard._readonly_expand(
        f"cat {contract / 'requirements' / 'INDEX.md'} mf context expand"
    )
    assert not guard._readonly_expand(
        f"git checkout -- {contract / 'requirements' / 'REQ-0001.md'} mf context expand"
    )
    assert not guard._readonly_expand(
        "mf context expand improvements/MFP-0001.yaml --reason packet_missing && rm -rf src"
    )

    def bash(command):
        return {"tool_name": "Bash", "cwd": str(sub), "tool_input": {"command": command}}

    # 前置 cat/git checkout 不得因附带 expand 而跳过契约读取检查
    assert (
        guard.pretool_decision(
            bash(f"cat {contract / 'requirements' / 'INDEX.md'} mf context expand")
        )
        is not None
    )
    assert (
        guard.pretool_decision(
            bash(
                f"git checkout -- {contract / 'requirements' / 'REQ-0001.md'} "
                "mf context expand"
            )
        )
        is not None
    )
    # 正常 must_read expand 仍放行，并写 READ-LOG
    assert (
        guard.pretool_decision(
            bash("mf context expand improvements/MFP-0001.yaml --reason packet_missing")
        )
        is None
    )
    context.expand(sub, "improvements/MFP-0001.yaml", reason="packet_missing", actor="worker")
    log = (contract / "state" / "READ-LOG.ndjson").read_text(encoding="utf-8")
    assert "context.expand" in log


def test_guard_treats_mf_context_expand_as_readonly(tmp_path, monkeypatch):
    root, contract, sub = _env(tmp_path, monkeypatch)
    req.add_requirement(root, "登录", acceptance=["成功"])
    _write_source(contract / "improvements" / "MFP-0001.yaml", "id: MFP-0001\n")
    create_task(
        root,
        "前端任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
        inputs={"requirements": ["REQ-0001"], "improvements": ["MFP-0001"]},
    )
    start_task(sub, "R1-P1-T001")
    monkeypatch.setenv("MF_ROLE", "worker")

    def bash(command, cwd=sub):
        return {"tool_name": "Bash", "cwd": str(cwd), "tool_input": {"command": command}}

    assert (
        guard.pretool_decision(
            bash("mf context expand improvements/MFP-0001.yaml --reason packet_missing")
        )
        is None
    )
    assert (
        guard.pretool_decision(
            bash(
                f"mf context expand {contract / 'requirements' / 'REQ-0001.md'} "
                "--reason packet_missing"
            )
        )
        is None
    )
    # 链式写命令不享受只读豁免
    assert (
        guard.pretool_decision(
            bash(
                f"mf context expand improvements/MFP-0001.yaml --reason packet_missing "
                f"&& rm -rf {sub / 'src'}"
            )
        )
        is not None
    )


def test_document_review_packet_no_diff_guidance(tmp_path, monkeypatch):
    """R09：document 任务无 evidence diff 时评审包给结构化提示，不硬失败。"""
    root, contract, sub = _env(tmp_path, monkeypatch)

    from meta_flow.task import packet_text, start_task, submit_task

    result = create_task(
        root,
        "文档任务",
        kind="document",
        risk="medium",
        review_mode="independent",
        delivery="frontend",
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
    diff = bundle / "evidence" / ("diff" + chr(46) + "patch")
    if diff.is_file():
        diff.unlink()
    text = packet_text(root, review_id, review=True)
    assert "Diff" in text
    assert "没有 diff" in text


def test_review_packet_budget_follows_target_effort(tmp_path, monkeypatch):
    """R10：review 包预算按目标 effort 提升，inputs 超预算不硬失败。"""
    root, contract, sub = _env(tmp_path, monkeypatch)
    import yaml as yaml_mod

    from meta_flow.task import load_task, packet_text

    result = create_task(
        root,
        "大任务",
        kind="document",
        risk="medium",
        review_mode="independent",
        delivery="frontend",
        effort="L",
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    from pathlib import Path

    target_bundle = Path(
        contract,
        "roadmap",
        "R1",
        "phases",
        "P1",
        "tasks",
        ("T" + task_id[-3:]),
    )
    target_bundle.joinpath("dev-record" + chr(46) + "md").write_text(
        "# dev" + chr(10), encoding="utf-8"
    )
    target_bundle.joinpath("handoff" + chr(46) + "md").write_text(
        "# handoff" + chr(10), encoding="utf-8"
    )
    review_path, review_data = load_task(root, review_id)
    review_data["inputs"] = {
        "standards": ["S" + str(index) for index in range(60)]
    }
    review_path.write_text(
        yaml_mod.safe_dump(review_data, sort_keys=False), encoding="utf-8"
    )
    text = packet_text(root, review_id, review=True)
    assert "budget: files=50" in text


def test_find_input_directory_refs_and_glob(tmp_path, monkeypatch):
    """R07：must_read 子目录 ref 与通配符按 contract 路径解析，缺失不注入同名文件。"""
    root, contract, sub = _env(tmp_path, monkeypatch)
    from meta_flow.task import _find_input

    adr = contract.joinpath("architecture", "adr")
    adr.mkdir(parents=True, exist_ok=True)
    target = adr.joinpath("ADR-007-" + "guard" + chr(46) + "md")
    target.write_text("# ADR-007 guard" + chr(10), encoding="utf-8")
    other = adr.joinpath("ADR-008-" + "guard" + chr(46) + "md")
    other.write_text("# ADR-008 guard" + chr(10), encoding="utf-8")
    ref = "architecture" + chr(47) + "adr" + chr(47) + "ADR-007-*" + chr(46) + "md"
    found = _find_input(contract, ref)
    assert found is not None
    assert found[0].name == "ADR-007-guard" + chr(46) + "md"
    missing = "architecture" + chr(47) + "adr" + chr(47) + "ADR-999-*" + chr(46) + "md"
    assert _find_input(contract, missing) is None
    absent = "specs" + chr(47) + "MISSING" + chr(46) + "md"
    assert _find_input(contract, absent) is None


def test_impl_wt_paths_not_readable(tmp_path, monkeypatch):
    """T012/N3：旧 .impl-wt 路径不得读取/写入，也不得进入 packet 入口索引。"""
    root, _contract, sub = _env(tmp_path, monkeypatch)
    create_task(
        root,
        "impl-wt 回归",
        risk="low",
        delivery="frontend",
        allowed_paths=["src" + chr(47) + "**", ".impl-wt" + chr(47) + "**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    stale = sub.joinpath(".impl-wt", "T999", "src", "x.py")
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text("secret" + chr(10), encoding="utf-8")
    source = sub.joinpath("src", "main.py")
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("print('ok')" + chr(10), encoding="utf-8")

    monkeypatch.setenv("MF_ROLE", "worker")
    decision = guard.pretool_decision(_payload("Read", sub, stale))
    assert decision is not None
    assert ".impl-wt" in decision["hookSpecificOutput"]["permissionDecisionReason"]
    assert guard.pretool_decision(_payload("Write", sub, stale)) is not None
    with pytest.raises(context.ContextError, match=r"\.impl-wt"):
        context.expand(
            sub,
            ".impl-wt" + chr(47) + "T999" + chr(47) + "src" + chr(47) + "x.py",
            reason="packet_missing",
            actor="worker",
        )

    from meta_flow.task import packet_text

    text = packet_text(root, "R1-P1-T001")
    assert "src/main.py" in text
    assert ".impl-wt/T999" not in text


def test_large_file_entry_symbol_map(tmp_path, monkeypatch):
    """T012/A1：Top 大文件给函数地图，先索引后按字节分段 expand。"""
    root, _contract, sub = _env(tmp_path, monkeypatch)
    create_task(
        root,
        "大文件索引",
        risk="low",
        delivery="frontend",
        allowed_paths=["src" + chr(47) + "**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    big = sub.joinpath("src", "big.py")
    big.parent.mkdir(parents=True, exist_ok=True)
    body = (
        "def alpha():" + chr(10)
        + "    return 1" + chr(10)
        + chr(10)
        + "class Beta:" + chr(10)
        + "    pass" + chr(10)
        + chr(10)
        + "FILLER = '" + "x" * 70000 + "'" + chr(10)
    )
    big.write_text(body, encoding="utf-8")

    from meta_flow.task import packet_text

    text = packet_text(root, "R1-P1-T001")
    assert "Top 大文件入口索引/函数地图" in text
    assert "def alpha (L1, offset=" in text
    assert "class Beta (L4, offset=" in text
    match = re.search(r"def alpha \(L1, offset=(\d+)\)", text)
    assert match is not None
    start_offset = int(match.group(1))
    expanded = context.expand(
        sub,
        "src" + chr(47) + "big.py",
        reason="packet_missing",
        actor="worker",
        start=start_offset,
        end=start_offset + 12,
    )
    assert "def alpha" in expanded["text"]
    assert expanded["segmented"] is True
    log = (_contract / "state" / "READ-LOG.ndjson").read_text(encoding="utf-8")
    assert "src/big.py" in log.replace("\\", "/")
    assert '"start": ' + str(start_offset) in log


def test_review_packet_inputs_over_budget_does_not_fail(tmp_path, monkeypatch):
    """T012/MFP-0077：review 任务 --packet 超 inputs 预算不硬失败，给提示。"""
    root, _contract, _sub = _env(tmp_path, monkeypatch)
    result = create_task(
        root,
        "大评审",
        risk="high",
        review_mode="independent",
        delivery="frontend",
        acceptance=_acceptance(),
    )
    review_id = result["review_task"]
    assert review_id
    from meta_flow.task import load_task, packet_text

    path, data = load_task(root, review_id)
    data["inputs"] = {
        "standards": ["S" + str(index) for index in range(17)]
    }
    path.write_text(
        __import__("yaml").safe_dump(data, sort_keys=False), encoding="utf-8"
    )
    text = packet_text(root, review_id)
    assert "--review-packet" in text
    assert "其余" in text


def test_review_packet_truncation_notice(tmp_path, monkeypatch):
    """T012/A2：review-packet 摘要/hunk/证据索引截断时给可读提示。"""
    root, contract, _sub = _env(tmp_path, monkeypatch)
    result = create_task(
        root,
        "截断评审",
        risk="high",
        review_mode="independent",
        delivery="frontend",
        allowed_paths=["tests" + chr(47) + "**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(root, task_id)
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
        "# dev" + chr(10) + "x" * 5000, encoding="utf-8"
    )
    (bundle / ("handoff" + chr(46) + "md")).write_text(
        "# handoff" + chr(10) + "y" * 5000, encoding="utf-8"
    )
    submit_task(root, task_id)
    evidence = bundle / "evidence"
    evidence.mkdir(parents=True, exist_ok=True)
    rel = "tests" + chr(47) + "example" + chr(46) + "py"
    slash = chr(47)
    diff = (
        "diff --git a" + slash + rel + " b" + slash + rel + chr(10)
        + "index 1111111" + chr(46) * 2 + "2222222 100644" + chr(10)
        + "--- a" + slash + rel + chr(10)
        + "+++ b" + slash + rel + chr(10)
        + "@@ -1,1 +1,21 @@" + chr(10)
        + chr(10).join("+line" + str(index) for index in range(20))
        + chr(10)
    )
    evidence.joinpath("diff" + chr(46) + "patch").write_text(
        diff, encoding="utf-8"
    )
    for index in range(35):
        evidence.joinpath("e" + str(index) + chr(46) + "log").write_text(
            "x", encoding="utf-8"
        )
    start_task(root, review_id)
    from meta_flow.task import packet_text

    text = packet_text(root, review_id, review=True)
    assert "## Truncation notice" in text
    assert "摘要截断" in text
    assert "完整 diff" in text
    assert "证据索引仅列前" in text

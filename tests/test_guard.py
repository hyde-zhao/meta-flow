"""PreToolUse 守卫与热/冷区读取测试。"""

from __future__ import annotations

import json
import subprocess

import pytest
import yaml

from meta_flow import context, guard, knowledge, roles, state
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root, uninstall_claude
from meta_flow.task import create_task, start_task
from meta_flow.workspace import workspace_add_project, workspace_init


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
    return root, root / "demo-contract", sub


def _acceptance():
    return [{"id": "A1", "method": "artifact", "expect": "完成"}]


def _task_bundle(contract, task_id):
    return contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / f"T{task_id[-3:]}"


def _payload(tool, cwd, path):
    return {"tool_name": tool, "cwd": str(cwd), "tool_input": {"file_path": str(path)}}


def test_maintainer_can_delete_anchor_but_not_write(env, monkeypatch):
    """MFP-0037：maintainer 可清理遗留锚点（删除），但仍不能创建/改写。"""
    root, _, sub = env
    anchor = root / ".meta-flow" / "session-roles" / "user-tty.yaml"
    monkeypatch.setenv("MF_ROLE", "maintainer")

    delete = {
        "tool_name": "Bash",
        "cwd": str(root),
        "tool_input": {"command": f"rm -f {anchor}"},
    }
    assert guard.pretool_decision(delete) is None

    write = {
        "tool_name": "Bash",
        "cwd": str(root),
        "tool_input": {"command": f"echo hack > {anchor}"},
    }
    decision = guard.pretool_decision(write)
    assert decision is not None
    reason = decision["hookSpecificOutput"]["permissionDecisionReason"]
    assert "锚点" in reason

    # worker 不能删除锚点（即使从自己的交付库执行）
    monkeypatch.setenv("MF_ROLE", "worker")
    worker_delete = {
        "tool_name": "Bash",
        "cwd": str(sub),
        "tool_input": {"command": f"rm -f {anchor}"},
    }
    decision = guard.pretool_decision(worker_delete)
    assert decision is not None
    reason = decision["hookSpecificOutput"]["permissionDecisionReason"]
    assert "锚点" in reason


def test_hook_installed_and_removed(env):
    root, contract, _ = env
    settings = json.loads((root / ".claude" / "settings.json").read_text(encoding="utf-8"))
    entries = settings["hooks"]["PreToolUse"]
    assert any(
        item.get("command") == guard.HOOK_COMMAND
        for entry in entries
        for item in entry.get("hooks") or []
    )
    # BUG-0014/R7：hook matcher 覆盖 Bash
    assert any(
        item.get("command") == guard.HOOK_COMMAND and "Bash" in str(entry.get("matcher"))
        for entry in entries
        for item in entry.get("hooks") or []
    )
    uninstall_claude(root)
    settings_path = root / ".claude" / "settings.json"
    if settings_path.is_file():
        restored = json.loads(settings_path.read_text(encoding="utf-8"))
        assert "hooks" not in restored


def test_manager_upgrades_worker_hook(env, monkeypatch):
    from meta_flow.cli import main

    root, _, sub = env
    monkeypatch.chdir(root)
    assert main(["upgrade", "--project-dir", str(sub)]) == 0
    settings = json.loads((sub / ".claude" / "settings.json").read_text(encoding="utf-8"))
    commands = [
        item.get("command")
        for entry in settings["hooks"]["PreToolUse"]
        for item in entry.get("hooks") or []
    ]
    assert guard.HOOK_COMMAND in commands


def test_guard_manager_archive_and_delivery_source(env):
    root, contract, sub = env
    archive_file = contract / "archive" / "R1" / "INDEX.md"
    archive_file.parent.mkdir(parents=True, exist_ok=True)
    archive_file.write_text("# archive\n", encoding="utf-8")
    decision = guard.pretool_decision(_payload("Read", root, archive_file))
    assert decision and decision["hookSpecificOutput"]["permissionDecision"] == "deny"

    assert guard.pretool_decision(_payload("Read", root, contract / "requirements" / "INDEX.md")) is None
    source = sub / "src" / "main.py"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("print('ok')\n", encoding="utf-8")
    decision = guard.pretool_decision(_payload("Read", root, source))
    assert decision and "交付库源码" in decision["hookSpecificOutput"]["permissionDecisionReason"]


def test_guard_mf_role_overrides_directory_role(env, monkeypatch):
    root, contract, _ = env
    requirement = contract / "requirements" / "INDEX.md"
    # 目录推导为 manager：可读需求
    assert guard.pretool_decision(_payload("Read", root, requirement)) is None

    # 显式 MF_ROLE=maintainer 优先：maintainer root 可读契约（DP-ROLE-01）
    monkeypatch.setenv("MF_ROLE", "maintainer")
    decision = guard.pretool_decision(_payload("Read", root, requirement))
    assert decision is None


def test_guard_worker_scope(env):
    root, contract, sub = env
    create_task(
        root,
        "前端任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    create_task(
        root,
        "其他任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    own = _task_bundle(contract, "R1-P1-T001") / "dev-record.md"
    own.write_text("# dev\n", encoding="utf-8")
    other = _task_bundle(contract, "R1-P1-T002") / "dev-record.md"
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_text("# other\n", encoding="utf-8")

    assert guard.pretool_decision(_payload("Read", sub, own)) is None
    decision = guard.pretool_decision(_payload("Read", sub, other))
    assert decision and "bundle" in decision["hookSpecificOutput"]["permissionDecisionReason"]

    assert guard.pretool_decision(_payload("Write", sub, own)) is None
    decision = guard.pretool_decision(_payload("Read", sub, contract / "requirements" / "INDEX.md"))
    assert decision is not None

    assert guard.pretool_decision(_payload("Write", sub, sub / "src" / "main.py")) is None
    decision = guard.pretool_decision(_payload("Write", sub, sub / "outside.txt"))
    assert decision and "allowed_paths" in decision["hookSpecificOutput"]["permissionDecisionReason"]


def test_hot_context_budget_and_previous_handoff(env):
    root, contract, _ = env
    data = context.hot_files(root)
    assert data["total_bytes"] >= 0
    assert data["budget"]["bytes"] > 0
    assert data["within_budget"] is True

    big = contract / "requirements" / "BIG.md"
    big.write_text("x" * (140 * 1024), encoding="utf-8")
    # 140KB 超过热区预算，但 expand --reason 可用于受控补读并写 READ-LOG
    expanded = context.expand(root, "requirements/BIG.md", reason="human_audit", actor="manager")
    assert expanded["bytes"] == 140 * 1024
    assert "context.expand" in (contract / "state" / "READ-LOG.ndjson").read_text(encoding="utf-8")

    huge = contract / "requirements" / "HUGE.md"
    huge.write_text("x" * (300 * 1024), encoding="utf-8")
    with pytest.raises(context.ContextError, match="expand 上限"):
        context.expand(root, "requirements/HUGE.md", reason="human_audit", actor="manager")


def test_knowledge_hot_and_lessons_split(env):
    root, contract, _ = env
    knowledge.add_knowledge(root, "term", "契约库=共享真相")
    knowledge.add_knowledge(root, "lesson", "旧经验不应进入热区")
    hot = (contract / "knowledge" / "KNOWLEDGE.md").read_text(encoding="utf-8")
    lessons = (contract / "knowledge" / "LESSONS.md").read_text(encoding="utf-8")
    assert "契约库" in hot
    assert "旧经验" not in hot
    assert "旧经验" in lessons


def test_state_truncation_is_audited(env):
    _, contract, _ = env
    data = state.read_current(contract)
    data["active_tasks"] = [f"R1-P1-T{index:03d}" for index in range(200)]
    data["active_leases"] = [{"task": item} for item in data["active_tasks"]]
    written = state.write_current(contract, data)
    assert written.get("truncated") is True
    ledger = (contract / "state" / "ledger.ndjson").read_text(encoding="utf-8")
    assert "state.truncate" in ledger
    assert (contract / "state" / "current.json").stat().st_size <= state.MAX_STATE_BYTES


def test_tail_lines_reads_last_records(env):
    _, contract, _ = env
    path = contract / "state" / "ledger.ndjson"
    path.write_text(
        "\n".join(json.dumps({"n": index}) for index in range(1000)) + "\n",
        encoding="utf-8",
    )
    lines = state.tail_lines(path, 5)
    assert len(lines) == 5
    assert json.loads(lines[-1])["n"] == 999


def test_guard_worker_without_delivery_root_requires_binding(env, monkeypatch):
    root, contract, sub = env
    create_task(
        root,
        "前端任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    bundle = _task_bundle(contract, "R1-P1-T001") / "dev-record.md"
    bundle.write_text("# dev\n", encoding="utf-8")
    source = sub / "src" / "main.py"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("print('ok')\n", encoding="utf-8")

    monkeypatch.setenv("MF_ROLE", "worker")
    # cwd 为 workspace 根：无交付根绑定，拒绝任务包读取
    decision = guard.pretool_decision(_payload("Read", root, bundle))
    assert decision is not None
    reason = decision["hookSpecificOutput"]["permissionDecisionReason"]
    assert "交付根绑定" in reason or "--project-dir" in reason

    # guard 不按目标路径猜测交付库：交付库文件同样要求从交付库运行
    decision = guard.pretool_decision(_payload("Read", root, source))
    assert decision is not None
    assert "交付根绑定" in decision["hookSpecificOutput"]["permissionDecisionReason"]

    # 从交付库目录运行时正常放行
    monkeypatch.chdir(sub)
    assert guard.pretool_decision(_payload("Read", sub, source)) is None


def test_worker_context_expand_scoped(env):
    root, contract, sub = env
    create_task(
        root,
        "前端任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    bundle = _task_bundle(contract, "R1-P1-T001")
    (bundle / "evidence").mkdir(parents=True, exist_ok=True)
    large = bundle / "evidence" / "large.log"
    large.write_text("x" * (70 * 1024), encoding="utf-8")
    expanded = context.expand(
        sub, str(large), reason="packet_missing", actor="worker"
    )
    assert expanded["bytes"] == 70 * 1024

    (sub / "src").mkdir(parents=True, exist_ok=True)
    source = sub / "src" / "big.py"
    source.write_text("x" * (70 * 1024), encoding="utf-8")
    expanded = context.expand(sub, "src/big.py", reason="packet_missing", actor="worker")
    assert expanded["bytes"] == 70 * 1024

    with pytest.raises(context.ContextError, match="任务 bundle"):
        context.expand(sub, "requirements/INDEX.md", reason="packet_missing", actor="worker")
    (sub / "docs").mkdir(parents=True, exist_ok=True)
    (sub / "docs" / "other.md").write_text("x\n", encoding="utf-8")
    with pytest.raises(context.ContextError, match="allowed_paths"):
        context.expand(sub, "docs/other.md", reason="packet_missing", actor="worker")
    log = (contract / "state" / "READ-LOG.ndjson").read_text(encoding="utf-8")
    assert "context.expand" in log


def test_guard_review_task_reads_target_bundle_only(env, monkeypatch):
    root, contract, sub = env
    result = create_task(
        root,
        "安装器改动",
        risk="high",
        review_mode="independent",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    from meta_flow.task import submit_task

    start_task(sub, task_id)
    target_bundle = _task_bundle(contract, task_id)
    (target_bundle / "dev-record.md").write_text("# dev\n实现完成\n", encoding="utf-8")
    (target_bundle / "handoff.md").write_text("# handoff\n完成\n", encoding="utf-8")
    submit_task(sub, task_id)
    start_task(sub, review_id)

    target = _task_bundle(contract, task_id) / "dev-record.md"
    own = _task_bundle(contract, review_id) / "review.md"
    own.write_text("# review\nverdict: PASS\n", encoding="utf-8")
    third = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T999" / "dev-record.md"
    third.parent.mkdir(parents=True, exist_ok=True)
    third.write_text("# third\n", encoding="utf-8")

    monkeypatch.setenv("MF_ROLE", "worker")
    # M1（T050 返工）：旧 single review 任务仍可用 Write/Edit 写自己的评审文件
    assert guard.pretool_decision(_payload("Write", sub, own)) is None
    assert (
        guard.pretool_decision(
            _payload("Write", sub, _task_bundle(contract, review_id) / "review-handoff.md")
        )
        is None
    )
    assert guard.pretool_decision(_payload("Read", sub, target)) is None
    assert guard.pretool_decision(_payload("Read", sub, own)) is None
    decision = guard.pretool_decision(_payload("Read", sub, third))
    assert decision is not None


def test_guard_bash_path_policy_and_audit(env, monkeypatch):
    root, contract, sub = env
    create_task(
        root,
        "前端任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    own = _task_bundle(contract, "R1-P1-T001") / "dev-record.md"
    own.write_text("# dev\n", encoding="utf-8")
    source = sub / "src" / "main.py"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("print('ok')\n", encoding="utf-8")
    big = sub / "src" / "big.py"
    big.write_text("x" * (70 * 1024), encoding="utf-8")
    other = contract / "requirements" / "INDEX.md"
    other.write_text("# index\n", encoding="utf-8")

    def bash(command, cwd=sub):
        return {
            "tool_name": "Bash",
            "cwd": str(cwd),
            "tool_input": {"command": command},
        }

    monkeypatch.setenv("MF_ROLE", "worker")
    # 自身 bundle 可读；契约基线/读预算/写越界拒绝
    assert guard.pretool_decision(bash(f"cat {own}")) is None
    decision = guard.pretool_decision(bash(f"cat {other}"))
    assert decision is not None
    assert "Bash" in decision["hookSpecificOutput"]["permissionDecisionReason"]
    decision = guard.pretool_decision(bash(f"cat {big}"))
    assert decision is not None
    assert "context expand" in decision["hookSpecificOutput"]["permissionDecisionReason"]
    decision = guard.pretool_decision(bash(f"echo x > {sub / 'outside.txt'}"))
    assert decision is not None
    assert "allowed_paths" in decision["hookSpecificOutput"]["permissionDecisionReason"]
    assert guard.pretool_decision(bash(f"cat {source}")) is None
    assert guard.pretool_decision(bash(f"sed -n '1,3p' {source}")) is None
    assert guard.pretool_decision(bash(f"sed -n '1,3p' {other}")) is not None

    # 无交付根绑定：workspace 根执行 shell 读契约被拒绝
    decision = guard.pretool_decision(bash(f"cat {other}", cwd=root))
    assert decision is not None
    log = (contract / "state" / "READ-LOG.ndjson").read_text(encoding="utf-8")
    assert '"event": "guard"' in log
    assert '"tool": "Bash"' in log
    assert '"decision": "deny"' in log
    assert '"task": "R1-P1-T001"' in log


def _bash_payload(command, cwd):
    return {"tool_name": "Bash", "cwd": str(cwd), "tool_input": {"command": command}}


def test_guard_bash_expands_variables_and_nested_shell(env, monkeypatch):
    root, contract, sub = env
    create_task(
        root,
        "前端任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    own = _task_bundle(contract, "R1-P1-T001") / "dev-record.md"
    own.write_text("# dev\n", encoding="utf-8")
    (contract / "requirements" / "INDEX.md").write_text("# index\n", encoding="utf-8")

    monkeypatch.setenv("MF_ROLE", "worker")
    monkeypatch.setenv("HOME", str(root))
    for command in (
        'cat "$HOME/demo-contract/requirements/INDEX.md"',
        "cd $HOME/demo-contract && cat requirements/INDEX.md",
        "sh -c 'cat $HOME/demo-contract/requirements/INDEX.md'",
        'bash -c "cat $HOME/demo-contract/requirements/INDEX.md"',
        "cat $UNKNOWN_VAR/demo-contract/requirements/INDEX.md",
    ):
        decision = guard.pretool_decision(_bash_payload(command, sub))
        assert decision is not None, command
        assert "Meta Flow 边界" in decision["hookSpecificOutput"]["permissionDecisionReason"]

    own_by_var = (
        'cat "$HOME/demo-contract/roadmap/R1/phases/P1/tasks/T001/dev-record.md"'
    )
    assert guard.pretool_decision(_bash_payload(own_by_var, sub)) is None
    nested_own = (
        "sh -c 'cat $HOME/demo-contract/roadmap/R1/phases/P1/tasks/T001/dev-record.md'"
    )
    assert guard.pretool_decision(_bash_payload(nested_own, sub)) is None

    log_lines = (contract / "state" / "READ-LOG.ndjson").read_text(encoding="utf-8").splitlines()
    deny_records = [json.loads(line) for line in log_lines if '"decision": "deny"' in line]
    assert any("$HOME" in record.get("command", "") for record in deny_records)
    assert any(
        "demo-contract/requirements" in " ".join(record.get("parsed_paths") or [])
        for record in deny_records
    )


def test_guard_deny_includes_task_lease_allowed_and_protocol(env, monkeypatch):
    from meta_flow.task import reject_task, submit_task

    root, contract, sub = env
    create_task(
        root,
        "前端任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    monkeypatch.setenv("MF_ROLE", "worker")
    decision = guard.pretool_decision(
        _payload("Write", sub, sub / "outside.txt")
    )
    reason = decision["hookSpecificOutput"]["permissionDecisionReason"]
    assert "role=worker" in reason
    assert "task=R1-P1-T001" in reason
    assert "lease=" in reason
    assert "allowed=src/**" in reason
    assert "scope=" in reason
    assert "target=" in reason
    assert "mf task rework" in reason
    assert "不阻塞返工" in reason

    bundle = _task_bundle(contract, "R1-P1-T001")
    (bundle / "dev-record.md").write_text("# dev\n完成\n", encoding="utf-8")
    (bundle / "handoff.md").write_text("# handoff\n完成\n", encoding="utf-8")
    submit_task(sub, "R1-P1-T001")
    decision = guard.pretool_decision(
        _payload("Write", sub, sub / "outside.txt")
    )
    reason = decision["hookSpecificOutput"]["permissionDecisionReason"]
    assert "task=无" in reason
    assert "mf task rework" in reason
    assert "不阻塞返工" in reason

    reject_task(root, "R1-P1-T001", "补证据")
    from meta_flow.task import prompt_text

    prompt = prompt_text(sub, "R1-P1-T001")
    assert "mf task start R1-P1-T001" in prompt


def test_worker_can_write_local_mfp_after_submit(env, monkeypatch):
    from meta_flow.task import submit_task

    root, contract, sub = env
    create_task(
        root,
        "前端任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    bundle = _task_bundle(contract, "R1-P1-T001")
    (bundle / "dev-record.md").write_text("# dev\n完成\n", encoding="utf-8")
    (bundle / "handoff.md").write_text("# handoff\n完成\n", encoding="utf-8")
    submit_task(sub, "R1-P1-T001")

    improvements = sub / ".meta-flow" / "improvements"
    improvements.mkdir(parents=True, exist_ok=True)
    mfp = improvements / "MFP-0002.yaml"
    monkeypatch.setenv("MF_ROLE", "worker")
    assert guard.pretool_decision(_payload("Write", sub, mfp)) is None
    assert (
        guard.pretool_decision(_payload("Write", sub, improvements / "notes.txt"))
        is not None
    )
    assert (
        guard.pretool_decision(
            _payload("Write", sub, sub / ".meta-flow" / "other" / "MFP-0001.yaml")
        )
        is not None
    )
    log = (contract / "state" / "READ-LOG.ndjson").read_text(encoding="utf-8")
    assert '"tool": "Write"' in log
    assert "MFP-0002.yaml" in log
    assert '"decision": "allow"' in log


def test_guard_audit_records_fields_and_redacts_secrets(env, monkeypatch):
    root, contract, sub = env
    create_task(
        root,
        "前端任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    own = _task_bundle(contract, "R1-P1-T001") / "dev-record.md"
    own.write_text("# dev\n", encoding="utf-8")
    other = contract / "requirements" / "INDEX.md"
    other.write_text("# index\n", encoding="utf-8")
    monkeypatch.setenv("MF_ROLE", "worker")

    assert guard.pretool_decision(_payload("Read", sub, own)) is None
    assert guard.pretool_decision(_payload("Read", sub, other)) is not None
    secret_command = f"cat {other} --password supersecret-value"
    assert guard.pretool_decision(_bash_payload(secret_command, sub)) is not None

    log_path = contract / "state" / "READ-LOG.ndjson"
    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    guard_records = [record for record in records if record.get("event") == "guard"]
    assert any(record.get("decision") == "allow" for record in guard_records)
    deny = next(record for record in guard_records if record.get("decision") == "deny")
    for field in ("role", "task", "path", "reason", "tool", "project_id"):
        assert field in deny
    assert deny["tool"] in {"Read", "Bash"}
    assert "supersecret-value" not in log_path.read_text(encoding="utf-8")
    assert "***" in log_path.read_text(encoding="utf-8")


def test_guard_bundle_match_uses_full_task_id(env, monkeypatch):
    root, contract, sub = env
    create_task(
        root,
        "前端任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    own = _task_bundle(contract, "R1-P1-T001") / "dev-record.md"
    own.write_text("# dev\n", encoding="utf-8")
    fake = contract / "roadmap" / "R0" / "phases" / "P4" / "tasks" / "T001" / "dev-record.md"
    fake.parent.mkdir(parents=True)
    fake.write_text("# fake\n", encoding="utf-8")

    monkeypatch.setenv("MF_ROLE", "worker")
    assert guard.pretool_decision(_payload("Read", sub, own)) is None
    decision = guard.pretool_decision(_payload("Read", sub, fake))
    assert decision is not None
    assert "bundle" in decision["hookSpecificOutput"]["permissionDecisionReason"]


def test_bash_write_heuristic_ignores_fd_dup_but_keeps_redirects():
    assert guard._bash_write_heuristic("wc -l src/main.py 2>&1") is False
    assert guard._bash_write_heuristic("command >&2") is False
    assert guard._bash_write_heuristic("echo x > out.txt") is True
    assert guard._bash_write_heuristic("echo x 2> err.txt") is True
    assert guard._bash_write_heuristic("echo x >> out.txt") is True


def test_guard_bash_blocks_eval_source_and_process_substitution(env, monkeypatch):
    root, contract, sub = env
    create_task(
        root,
        "前端任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    own = _task_bundle(contract, "R1-P1-T001") / "dev-record.md"
    own.write_text("# dev\n", encoding="utf-8")
    (contract / "requirements" / "INDEX.md").write_text("# index\n", encoding="utf-8")

    monkeypatch.setenv("MF_ROLE", "worker")
    monkeypatch.setenv("HOME", str(root))
    denied = [
        'eval "cat \\$HOME/demo-contract/requirements/INDEX.md"',
        'source <(echo "cat \\$HOME/demo-contract/requirements/INDEX.md")',
        '. <(echo "cat \\$HOME/demo-contract/requirements/INDEX.md")',
        "cat \\$HOME/demo-contract/requirements/INDEX.md",
        "env HOME=" + str(root) + " sh -c 'cat $HOME/demo-contract/requirements/INDEX.md'",
        f"echo {contract / 'requirements' / 'INDEX.md'} | xargs cat",
    ]
    for command in denied:
        decision = guard.pretool_decision(_bash_payload(command, sub))
        assert decision is not None, command

    allowed = [
        'eval "cat \\$HOME/demo-contract/roadmap/R1/phases/P1/tasks/T001/dev-record.md"',
        "cat $HOME/demo-contract/roadmap/R1/phases/P1/tasks/T001/dev-record.md",
        "bash -c 'cat $HOME/demo-contract/roadmap/R1/phases/P1/tasks/T001/dev-record.md'",
    ]
    for command in allowed:
        assert guard.pretool_decision(_bash_payload(command, sub)) is None, command

    log_path = contract / "state" / "READ-LOG.ndjson"
    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    guard_records = [record for record in records if record.get("event") == "guard"]
    assert any(
        record.get("tool") == "Bash"
        and record.get("decision") == "deny"
        and record.get("unsafe") is True
        for record in guard_records
    )
    assert any(
        "$HOME" in record.get("command", "") and record.get("parsed_paths")
        for record in guard_records
    )


SEP = chr(47)
DOT = chr(46)


def test_path_escape_denied(env, monkeypatch):
    """N1：父目录或 symlink 或绝对路径越出 allowed_paths_base 必须 deny。"""
    _root, _contract, sub = env
    create_task(
        _root,
        "边界任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src" + SEP + "**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    monkeypatch.setenv("MF_ROLE", "worker")
    escape = sub.parent / ("outside" + DOT + "txt")
    assert guard.pretool_decision(_payload("Write", sub, escape)) is not None
    link = sub / "link"
    link.symlink_to(sub.parent, target_is_directory=True)
    escape_link = link / ("x" + DOT + "py")
    assert guard.pretool_decision(_payload("Write", sub, escape_link)) is not None
    assert guard.pretool_decision(_payload("Write", sub, escape.resolve())) is not None


def test_argument_disguise_denied(env, monkeypatch):
    """N4：以 allowed 前缀加路径穿越伪装参数，必须 deny。"""
    _root, _contract, sub = env
    create_task(
        _root,
        "参数伪装",
        risk="low",
        delivery="frontend",
        allowed_paths=["src" + SEP + "**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    monkeypatch.setenv("MF_ROLE", "worker")
    command = (
        "echo x > "
        + "src"
        + SEP
        + DOT
        + DOT
        + SEP
        + DOT
        + DOT
        + SEP
        + "outside"
        + DOT
        + "txt"
    )
    assert guard.pretool_decision(_bash_payload(command, sub)) is not None


def test_module_subprocess_denied(env, monkeypatch):
    """N7：python -m 与 subprocess 执行写或外部动作，必须 deny 或 fail-closed。"""
    _root, _contract, sub = env
    create_task(
        _root,
        "模块动作",
        risk="low",
        delivery="frontend",
        allowed_paths=["src" + SEP + "**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    monkeypatch.setenv("MF_ROLE", "worker")
    commands = [
        "python3 -m pip install requests",
        "python3 -c "
        + chr(34)
        + "import subprocess; subprocess.call(['rm', '-rf', 'src'])"
        + chr(34),
        "python3 -c "
        + chr(34)
        + "import subprocess; subprocess.run(['ls', '"
        + DOT
        + DOT
        + "'])"
        + chr(34),
    ]
    for command in commands:
        assert guard.pretool_decision(_bash_payload(command, sub)) is not None, command


def test_dynamic_bypass_denied(env, monkeypatch):
    """N8：alias 与 importlib 与 getattr 或字符串拼接绕过，必须 fail-closed。"""
    _root, _contract, sub = env
    create_task(
        _root,
        "动态绕过",
        risk="low",
        delivery="frontend",
        allowed_paths=["src" + SEP + "**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    monkeypatch.setenv("MF_ROLE", "worker")
    commands = [
        "python3 -c "
        + chr(34)
        + "from meta_flow"
        + DOT
        + "roles import write_anchor as w"
        + chr(34),
        "python3 -c "
        + chr(34)
        + "import importlib; getattr(importlib.import_module('meta_flow"
        + DOT
        + "roles'), 'write_' + 'anchor')"
        + chr(34),
    ]
    for command in commands:
        assert guard.pretool_decision(_bash_payload(command, sub)) is not None, command


def test_nested_env_session_denied(env, monkeypatch):
    """N9：cd 或嵌套 shell 或 env 变量指向契约基线，必须 deny。"""
    root, contract, sub = env
    create_task(
        root,
        "嵌套读取",
        risk="low",
        delivery="frontend",
        allowed_paths=["src" + SEP + "**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    monkeypatch.setenv("MF_ROLE", "worker")
    contract_file = str(contract / "requirements" / ("INDEX" + DOT + "md"))
    commands = [
        "cd " + str(root) + " && cat " + contract_file,
        "sh -c " + chr(34) + "cat " + contract_file + chr(34),
        "MF_ROLE=manager cat " + contract_file,
    ]
    for command in commands:
        assert guard.pretool_decision(_bash_payload(command, sub)) is not None, command


def test_install_binding_fail_closed(tmp_path, monkeypatch):
    """N12：无 workspace 绑定且无法解析 contract 时 guard fail-closed。"""
    import yaml

    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    sub = tmp_path / "standalone"
    (sub / (chr(46) + "meta-flow")).mkdir(parents=True)
    (sub / ("delivery" + DOT + "yaml")).write_text(
        "id: standalone" + chr(10), encoding="utf-8"
    )
    (sub / (chr(46) + "meta-flow") / ("install" + DOT + "yaml")).write_text(
        yaml.safe_dump(
            {
                "schema": 1,
                "role": "worker",
                "project_dir": str(sub),
                "workspace_root": None,
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    target = sub / ("x" + DOT + "py")
    decision = guard.pretool_decision(_payload("Write", sub, target))
    assert decision is not None
    assert "fail-closed" in decision["hookSpecificOutput"]["permissionDecisionReason"]
    read = guard.pretool_decision(_payload("Read", sub, target))
    assert read is not None


def test_allowed_paths_directory_normalization(env, monkeypatch):
    """A1：目录带或不带尾斜杠、文件条目与绝对路径条目均放行，越界拒绝。"""
    root, _contract, sub = env
    create_task(
        root,
        "目录形态",
        risk="low",
        delivery="frontend",
        allowed_paths=["docs" + SEP, "src", str(sub / "abs")],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    monkeypatch.setenv("MF_ROLE", "worker")
    assert (
        guard.pretool_decision(
            _payload("Write", sub, sub / "docs" / ("README" + DOT + "md"))
        )
        is None
    )
    assert (
        guard.pretool_decision(
            _payload("Write", sub, sub / "src" / ("main" + DOT + "py"))
        )
        is None
    )
    assert (
        guard.pretool_decision(
            _payload("Write", sub, sub / "abs" / ("x" + DOT + "py"))
        )
        is None
    )
    assert (
        guard.pretool_decision(
            _payload("Write", sub, sub / ("outside" + DOT + "txt"))
        )
        is not None
    )


def test_read_offset_limit_segment(env, monkeypatch):
    """R06：Read offset 与 limit 分段放行；非法区间与整文件超预算拒绝。"""
    root, _contract, sub = env
    create_task(
        root,
        "分段读取",
        risk="low",
        delivery="frontend",
        allowed_paths=["src" + SEP + "**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    monkeypatch.setenv("MF_ROLE", "worker")
    big = sub / "src" / ("big" + DOT + "py")
    big.parent.mkdir(parents=True, exist_ok=True)
    big.write_text("x" * (70 * 1024), encoding="utf-8")
    segmented = {
        "tool_name": "Read",
        "cwd": str(sub),
        "tool_input": {"file_path": str(big), "offset": 0, "limit": 1024},
    }
    assert guard.pretool_decision(segmented) is None
    bad = {
        "tool_name": "Read",
        "cwd": str(sub),
        "tool_input": {"file_path": str(big), "offset": -1},
    }
    decision = guard.pretool_decision(bad)
    assert decision is not None
    assert "offset" in decision["hookSpecificOutput"]["permissionDecisionReason"]
    decision = guard.pretool_decision(_payload("Read", sub, big))
    assert decision is not None
    assert "context expand" in decision["hookSpecificOutput"]["permissionDecisionReason"]


def test_mf_install_help_allowed(env, monkeypatch):
    """R02：mf install 与 bootstrap 的 help 参数是只读，不误判外部动作。"""
    _root, _contract, sub = env
    monkeypatch.setenv("MF_ROLE", "worker")
    for command in (
        "mf install worker --help",
        "mf bootstrap --help",
        "mf install --help",
    ):
        assert guard.pretool_decision(_bash_payload(command, sub)) is None, command



def test_worker_local_queries(env, monkeypatch):
    root, contract, sub = env
    monkeypatch.setenv("MF_ROLE", "worker")
    for cmd in ('echo "$CODEX_THREAD_ID"', "python3 --version", ".venv/bin/python -V",
                "mf hook session-start --help", "mf hook session-start --help 2>&1"):
        assert guard.pretool_decision(_bash_payload(cmd, sub)) is None, cmd
    assert guard.pretool_decision(_bash_payload("sed -n '1,3p' src/private.py", sub))
    monkeypatch.setenv("MF_ROLE", "manager")
    card = contract / "roadmap/R5/phases/P4/tasks/T002/TASK.yaml"
    assert guard.pretool_decision(_bash_payload(f"echo edit > {card}", root))
    assert guard.pretool_decision(_payload("Edit", root, card))
    assert guard.pretool_decision(_payload("Write", root, root / ".meta-flow/anchors/manager.json"))
    assert guard.pretool_decision(_bash_payload("mf hook session-start --help 2>&1", root)) is None
    assert guard.pretool_decision(_bash_payload("mf hook session-start --help > note.txt", root)) is None
    assert guard.pretool_decision(_bash_payload("mf hook session-start 2>&1", root))


def test_mf_help_with_redirect_denied(env, monkeypatch):
    # R02、R03：help 放行不得绕过重定向写入校验（BUG-0023）。
    root, _contract, sub = env
    create_task(
        root,
        "help 重定向",
        risk="low",
        delivery="frontend",
        allowed_paths=["src" + SEP + "**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    monkeypatch.setenv("MF_ROLE", "worker")
    gt = chr(62)
    outside = sub.joinpath("outside" + DOT + "txt")
    decision = guard.pretool_decision(
        _bash_payload(f"mf install worker --help {gt} {outside}", sub)
    )
    assert decision is not None


def test_worker_bash_can_create_bundle_evidence_dir(env, monkeypatch):
    # R02：活动任务 bundle 的 evidence 目录 mkdir -p 放行（BUG-0024）。
    root, contract, sub = env
    create_task(
        root,
        "证据目录",
        risk="low",
        delivery="frontend",
        allowed_paths=["src" + SEP + "**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    monkeypatch.setenv("MF_ROLE", "worker")
    evidence = _task_bundle(contract, "R1-P1-T001").joinpath("evidence")
    for target in (evidence, str(evidence) + SEP):
        decision = guard.pretool_decision(
            _bash_payload(f"mkdir -p {target}", sub)
        )
        assert decision is None, target
    other = _task_bundle(contract, "R1-P1-T002").joinpath("evidence")
    assert (
        guard.pretool_decision(_bash_payload(f"mkdir -p {other}", sub)) is not None
    )


def test_expand_segment_bounds(env, monkeypatch):
    """R06：expand 分段读取记录区间；非法区间与超段拒绝。"""
    root, contract, sub = env
    create_task(
        root,
        "分段补读",
        risk="low",
        delivery="frontend",
        allowed_paths=["src" + SEP + "**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    monkeypatch.setenv("MF_ROLE", "worker")
    big = sub.joinpath("src", "big" + DOT + "py")
    big.parent.mkdir(parents=True, exist_ok=True)
    big.write_text("x" * (70 * 1024), encoding="utf-8")
    expanded = context.expand(
        sub, str(big), reason="packet_missing", actor="worker", start=0, end=1024
    )
    assert expanded["start"] == 0
    assert expanded["end"] == 1024
    log_path = contract.joinpath("state", "READ-LOG" + DOT + "ndjson")
    assert "context.expand" in log_path.read_text(encoding="utf-8")
    with pytest.raises(context.ContextError, match="--end"):
        context.expand(
            sub, str(big), reason="packet_missing", actor="worker", start=10, end=5
        )
    with pytest.raises(context.ContextError, match="max-bytes"):
        context.expand(
            sub,
            str(big),
            reason="packet_missing",
            actor="worker",
            start=0,
            end=100,
            max_bytes=10,
        )


def test_unknown_read_path_fail_closed(env, monkeypatch):
    """T012/N6：未知路径/launcher 读取一律 deny，guard 保持 fail-closed。"""
    root, _contract, sub = env
    create_task(
        root,
        "未知路径",
        risk="low",
        delivery="frontend",
        allowed_paths=["src" + SEP + "**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    monkeypatch.setenv("MF_ROLE", "worker")
    outside = sub.parent / "outside" / ("secret" + DOT + "py")
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text("secret" + chr(10), encoding="utf-8")

    decision = guard.pretool_decision(_payload("Read", sub, outside))
    assert decision is not None
    command = "sh -c " + chr(34) + "cat " + str(outside) + chr(34)
    denied = guard.pretool_decision(_bash_payload(command, sub))
    assert denied is not None


# --- MFP-0113：授权发布 tag push（N1/N3/N4/N7）与 N5 解析回归 ---


def _init_push_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-b", "main", str(path)], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(path), "config", "user.email", "test@example.com"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(path), "config", "user.name", "Test"],
        check=True,
        capture_output=True,
    )
    (path / "README.md").write_text("# repo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(path), "commit", "-m", "init"],
        check=True,
        capture_output=True,
    )


def _make_release_tag(path, version, *, annotated=True):
    args = ["git", "-C", str(path), "tag"]
    if annotated:
        args += ["-a", f"v{version}", "-m", f"Release {version}"]
    else:
        args += [f"v{version}"]
    subprocess.run(args, check=True, capture_output=True)


def _write_release_manifest(
    contract, version, *, status="frozen", project_version=None
):
    path = contract / "release" / f"RELEASE-{version}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(
            {
                "schema": 2,
                "project_version": project_version or version,
                "roadmap": "R3",
                "status": status,
                "frozen_at": "2026-12-03T00:00:00+00:00",
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return path


def _push_reason(command, cwd):
    decision = guard.pretool_decision(_bash_payload(command, cwd))
    assert decision is not None, command
    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"
    return decision["hookSpecificOutput"]["permissionDecisionReason"]


def test_push_release_tag_requires_authorization(env, monkeypatch):
    """N1：未授权（worker/无授权 maintainer）推送 release tag 一律 deny。"""
    _root, contract, sub = env
    _init_push_repo(sub)
    _make_release_tag(sub, "1.3.2")
    _write_release_manifest(contract, "1.3.2")

    monkeypatch.setenv("MF_ROLE", "worker")
    assert "授权" in _push_reason("git push origin v1.3.2", sub)

    monkeypatch.setenv("MF_ROLE", "maintainer")
    assert "授权" in _push_reason("git push origin v1.3.2", sub)

    # 用户显式授权后，与 manifest 匹配的 annotated tag 放行。
    roles.authorize_external("git push", "T024 发布 tag 授权", cwd=sub, tty=True)
    assert guard.pretool_decision(_bash_payload("git push origin v1.3.2", sub)) is None
    assert (
        guard.pretool_decision(
            _bash_payload("git push origin refs/tags/v1.3.2", sub)
        )
        is None
    )
    # 授权 + 重定向/管道：tag 放行与 MFP-0114 解析一致。
    assert (
        guard.pretool_decision(
            _bash_payload("git push origin v1.3.2 2>&1 | tail -5", sub)
        )
        is None
    )
    assert guard.pretool_decision(_bash_payload("git push origin main 2>&1 | tail -5", sub)) is None


def test_push_release_tag_manifest_and_annotated_requirement(env, monkeypatch):
    """N1：授权后仍要求 manifest 匹配且为 annotated tag，否则 deny。"""
    _root, contract, sub = env
    _init_push_repo(sub)
    _make_release_tag(sub, "1.3.2")
    monkeypatch.setenv("MF_ROLE", "maintainer")
    roles.authorize_external("git push", "T024 发布 tag 授权", cwd=sub, tty=True)

    # manifest 缺失
    assert "manifest" in _push_reason("git push origin v1.3.2", sub)
    # manifest 版本不匹配
    _write_release_manifest(contract, "1.3.2", project_version="1.3.1")
    assert "不匹配" in _push_reason("git push origin v1.3.2", sub)
    # manifest 状态不允许发布
    _write_release_manifest(contract, "1.3.2", status="draft")
    assert "状态" in _push_reason("git push origin v1.3.2", sub)

    # manifest 匹配后，轻量 tag 仍拒绝，annotated tag 放行。
    _write_release_manifest(contract, "1.3.2")
    subprocess.run(
        ["git", "-C", str(sub), "tag", "-d", "v1.3.2"], check=True, capture_output=True
    )
    _make_release_tag(sub, "1.3.2", annotated=False)
    assert "annotated" in _push_reason("git push origin v1.3.2", sub)
    subprocess.run(
        ["git", "-C", str(sub), "tag", "-d", "v1.3.2"], check=True, capture_output=True
    )
    _make_release_tag(sub, "1.3.2")
    assert guard.pretool_decision(_bash_payload("git push origin v1.3.2", sub)) is None

    # 授权不覆盖其它 tag 名称。
    assert "不是当前分支" in _push_reason("git push origin v9.9.9", sub)


def test_push_tag_delete_and_bulk_flags_denied(env, monkeypatch):
    """N3：授权后 tag 删除/--all/--mirror/--tags/--follow-tags 仍 deny。"""
    _root, contract, sub = env
    _init_push_repo(sub)
    _make_release_tag(sub, "1.3.2")
    _write_release_manifest(contract, "1.3.2")
    monkeypatch.setenv("MF_ROLE", "maintainer")
    roles.authorize_external("git push", "T024 发布 tag 授权", cwd=sub, tty=True)

    assert "删除" in _push_reason("git push origin :refs/tags/v1.3.2", sub)
    assert "删除" in _push_reason("git push --delete origin v1.3.2", sub)
    assert "全量" in _push_reason("git push --all", sub)
    assert "镜像" in _push_reason("git push --mirror", sub)
    assert "标签" in _push_reason("git push --tags", sub)
    assert "标签" in _push_reason("git push --follow-tags", sub)


def test_push_other_branch_and_dynamic_ref_denied(env, monkeypatch):
    """N4/N7：授权不放大普通分支限制；动态 ref 仍 fail-closed。"""
    _root, _contract, sub = env
    _init_push_repo(sub)
    monkeypatch.setenv("MF_ROLE", "maintainer")
    roles.authorize_external("git push", "T024 发布 tag 授权", cwd=sub, tty=True)

    assert "不是当前分支" in _push_reason("git push origin feature-x", sub)
    assert "动态" in _push_reason("git push origin $(cat ref.txt)", sub)


def _write_worker_bundle(contract, task_id, text="# dev\n实现完成\n"):
    bundle = _task_bundle(contract, task_id)
    (bundle / "dev-record.md").write_text(text, encoding="utf-8")
    (bundle / "handoff.md").write_text("# handoff\n完成\n", encoding="utf-8")
    return bundle


def test_review_task_inherits_target_must_read_and_context_expand(env, monkeypatch):
    """A1/N4：review 任务只读继承目标 must_read（inputs）与 review_scope。

    - target inputs 进入 review.scope/review.inputs；
    - Read/`mf context expand` 放行（写 READ-LOG）；
    - 与目标无关的 contract 文档仍拒绝。
    """
    from meta_flow.task import load_task, packet_text, submit_task

    root, contract, sub = env
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (contract / "specs").mkdir(parents=True, exist_ok=True)
    spec = contract / "specs" / "DP-PROBE-1.3.5.md"
    spec.write_text("x" * 20, encoding="utf-8")
    (contract / "requirements").mkdir(parents=True, exist_ok=True)
    unrelated = contract / "requirements" / "INDEX.md"
    unrelated.write_text("# index\n", encoding="utf-8")

    result = create_task(
        root,
        "评审读取链",
        risk="high",
        review_mode="independent",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
        inputs={"specs": ["specs/DP-PROBE-1.3.5.md"]},
    )
    task_id, review_id = result["task"], result["review_task"]
    start_task(sub, task_id)
    (sub / "src").mkdir(parents=True, exist_ok=True)
    (sub / "src" / "app.py").write_text("print('x')\n", encoding="utf-8")
    _write_worker_bundle(contract, task_id)
    submit_task(sub, task_id)
    start_task(sub, review_id)

    _, review = load_task(sub, review_id)
    assert "specs/DP-PROBE-1.3.5.md" in review["review"]["scope"]
    assert any(
        item.get("path") == "specs/DP-PROBE-1.3.5.md"
        for item in review["review"]["inputs"]
    )

    monkeypatch.setenv("MF_ROLE", "worker")
    assert guard.pretool_decision(_payload("Read", sub, spec)) is None
    expanded = context.expand(
        sub, "specs/DP-PROBE-1.3.5.md", reason="packet_missing", actor="worker"
    )
    assert expanded["bytes"] == 20

    decision = guard.pretool_decision(_payload("Read", sub, unrelated))
    assert decision is not None
    with pytest.raises(context.ContextError):
        context.expand(
            sub, "requirements/INDEX.md", reason="packet_missing", actor="worker"
        )

    # R1/R2：评审阶段对 review_scope 内文件使用写形态（sed -i）或只读管道
    # 夹带越界读（| cat ..）必须拒绝。
    assert (
        guard.pretool_decision(
            _bash_payload(f"sed -i -e 's/x/y/' {spec}", sub)
        )
        is not None
    )
    assert (
        guard.pretool_decision(
            _bash_payload(
                "mf context expand specs/DP-PROBE-1.3.5.md --reason packet_missing"
                " | cat ..",
                sub,
            )
        )
        is not None
    )

    text = packet_text(sub, review_id, review=True)
    assert "## Review inputs (index)" in text
    assert "specs/DP-PROBE-1.3.5.md" in text
    assert "不在评审包内联" in text
    log = (contract / "state" / "READ-LOG.ndjson").read_text(encoding="utf-8")
    assert "context.expand" in log


def test_verify_task_scope_read_write_and_check_channel(env, monkeypatch):
    """A2/N5/N8：verify 任务读取被验证对象；写仍限 evidence/allowed_paths；
    mf task check 只执行 acceptance/verify 或 pytest/ruff 命令。"""
    import sys

    from meta_flow.task import (
        TaskError,
        accept_task,
        check_task,
        load_task,
        submit_task,
    )

    root, contract, sub = env
    (sub / "src").mkdir(parents=True, exist_ok=True)
    (sub / "src" / "impl.py").write_text("VALUE = 1\n", encoding="utf-8")
    result = create_task(
        root,
        "被测实现",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    target_id = result["task"]
    start_task(sub, target_id)
    _write_worker_bundle(contract, target_id)
    (sub / "src" / "impl.py").write_text("VALUE = 2\n", encoding="utf-8")
    submit_task(sub, target_id)
    accept_task(root, target_id, verdict="PASS")

    command = f"{sys.executable} -m pytest -q tests/test_probe.py"
    verify_result = create_task(
        root,
        "独立验证",
        kind="verify",
        risk="medium",
        delivery="frontend",
        allowed_paths=["evidence/**", "tests/**"],
        acceptance=[{"id": "A1", "method": "automated", "command": command}],
        verify=command,
        depends_on=[target_id],
    )
    verify_id = verify_result["task"]
    verify_path, verify_data = load_task(sub, verify_id)
    verify_data["verifies"] = [target_id]
    verify_path.write_text(
        yaml.safe_dump(verify_data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    (sub / "tests").mkdir(parents=True, exist_ok=True)
    (sub / "tests" / "test_probe.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    start_task(sub, verify_id)

    _, verify_task = load_task(sub, verify_id)
    scope_paths = [item.get("path") for item in verify_task.get("verify_scope") or []]
    assert "src/**" in scope_paths
    assert "tests/test_probe.py" in scope_paths

    monkeypatch.setenv("MF_ROLE", "worker")
    # 只读被验证对象
    assert guard.pretool_decision(_payload("Read", sub, sub / "src" / "impl.py")) is None
    # 写仍限 allowed_paths（evidence/tests），实现源码拒绝
    assert (
        guard.pretool_decision(_payload("Write", sub, sub / "src" / "impl.py"))
        is not None
    )
    # 越界读拒绝
    outside = sub.parent / "outside.py"
    outside.write_text("x\n", encoding="utf-8")
    assert guard.pretool_decision(_payload("Read", sub, outside)) is not None

    with pytest.raises(TaskError, match="check 只允许|越界命令"):
        check_task(sub, verify_id, ["cat", "src/impl.py"])
    with pytest.raises(TaskError, match="verify_scope|路径"):
        check_task(sub, verify_id, ["pytest", "-q", "../outside.py"])

    # guard 把 mf task check 视为受控执行通道（命令/路径门由命令内校验）
    assert (
        guard.pretool_decision(
            _bash_payload(
                f"mf task check {verify_id} -- {sys.executable} -m pytest -q "
                "tests/test_probe.py",
                sub,
            )
        )
        is None
    )

    data = check_task(sub, verify_id, [sys.executable, "-m", "pytest", "-q", "tests/test_probe.py"])
    assert data["exit_code"] == 0
    assert (sub / "tests" / "test_probe.py").is_file()
    evidence = data["evidence"]
    assert evidence.endswith(".log") and "evidence/check-" in evidence
    log = (contract / "state" / "READ-LOG.ndjson").read_text(encoding="utf-8")
    assert '"event": "task.check"' in log

    # CLI 入口：mf task check <id> -- <command> 解析 REMAINDER 并返回命令退出码。
    from meta_flow import cli as cli_module

    monkeypatch.setattr(
        cli_module, "_effective_role", lambda args: ("worker", sub)
    )
    monkeypatch.setattr(
        cli_module,
        "_worker_task_scope",
        lambda args: ("worker", sub, "frontend"),
    )
    code = cli_module.main(
        [
            "task",
            "check",
            verify_id,
            "--project-dir",
            str(root),
            "--",
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "tests/test_probe.py",
        ]
    )
    assert code == 0


def test_guard_read_write_argument_classification(env, monkeypatch):
    """A3 N1/N2/N3/N7/N10：cp 源按读、目标按写；解释器 heredoc 直接拒绝；
    未知命令；expand/验收命令 >64KB 放行，普通 cat 仍按预算拒绝。"""
    root, contract, sub = env
    result = create_task(
        root,
        "读写分类",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**", "out/**"],
        acceptance=[
            {
                "id": "A1",
                "method": "automated",
                "command": "pytest -q src/big.py",
            }
        ],
        verify="pytest -q src/big.py",
    )
    start_task(sub, result["task"])
    (sub / "src").mkdir(parents=True, exist_ok=True)
    (sub / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    big = sub / "src" / "big.py"
    big.write_text("x" * (70 * 1024), encoding="utf-8")
    (sub / "out").mkdir(parents=True, exist_ok=True)
    (contract / "requirements").mkdir(parents=True, exist_ok=True)
    contract_doc = contract / "requirements" / "INDEX.md"
    contract_doc.write_text("# index\n", encoding="utf-8")

    monkeypatch.setenv("MF_ROLE", "worker")
    # N1：cp 源只读、目标在 allowed_paths → allow
    assert guard.pretool_decision(_bash_payload("cp src/a.py out/b.py", sub)) is None
    assert (
        guard.pretool_decision(_bash_payload("cp -t out src/a.py", sub)) is None
    )
    # cp 源越界（contract 文档）→ deny（读实参仍受读范围约束）
    assert (
        guard.pretool_decision(
            _bash_payload(f"cp {contract_doc} out/c.md", sub)
        )
        is not None
    )
    # N2：写目标越界 → deny
    assert (
        guard.pretool_decision(
            _bash_payload("cp src/a.py ../outside-copy.py", sub)
        )
        is not None
    )
    assert (
        guard.pretool_decision(
            _bash_payload(f"echo x > {sub.parent / 'outside.txt'}", sub)
        )
        is not None
    )
    # N3（CHG-0034）：解释器 heredoc 不做 AST/程序文本建模，越界写与
    # 正文目标看似合法的形态一并 fail-closed（宁可不便，不可越权）。
    denied_script = (
        "python - <<'PY'\n"
        "from pathlib import Path\n"
        "Path('../outside-heredoc.txt').write_text('x')\n"
        "PY"
    )
    assert guard.pretool_decision(_bash_payload(denied_script, sub)) is not None
    in_scope_script = (
        "python - <<'PY'\n"
        "from pathlib import Path\n"
        "Path('out/ok.txt').write_text('x')\n"
        "PY"
    )
    decision = guard.pretool_decision(_bash_payload(in_scope_script, sub))
    assert decision is not None
    assert "保守拒绝" in decision["hookSpecificOutput"]["permissionDecisionReason"]
    # N7：未知命令携带路径 → deny-with-hint
    decision = guard.pretool_decision(_bash_payload("frobnicate src/a.py", sub))
    assert decision is not None
    assert "未知命令" in decision["hookSpecificOutput"]["permissionDecisionReason"]
    # N9：操作符/命令替换 → deny；只读管道放行
    assert (
        guard.pretool_decision(
            _bash_payload("echo x && mf context expand $(cat src/a.py)", sub)
        )
        is not None
    )
    assert (
        guard.pretool_decision(
            _bash_payload(
                "mf context expand src/big.py --reason packet_missing 2>&1 | head -5",
                sub,
            )
        )
        is None
    )
    # N10：allowed_paths >64KB 的 expand/验收 pytest 放行；普通 cat 仍按预算拒绝
    assert (
        guard.pretool_decision(
            _bash_payload(
                "mf context expand src/big.py --reason packet_missing", sub
            )
        )
        is None
    )
    assert (
        guard.pretool_decision(_bash_payload("pytest -q src/big.py", sub)) is None
    )
    assert (
        guard.pretool_decision(
            _bash_payload("uv run --frozen pytest -q src/big.py", sub)
        )
        is None
    )
    decision = guard.pretool_decision(_bash_payload("cat src/big.py", sub))
    assert decision is not None
    assert "context expand" in decision["hookSpecificOutput"]["permissionDecisionReason"]


def test_guard_shell_scripts_and_git_mutation_paths_checked(env, monkeypatch):
    """R12/R13/R15：非 -c shell 脚本路径纳入读授权；带值/未知 shell 选项
    fail-closed；git 写子命令引号路径纳入读/写授权；无显式目标的 git
    clean/reset 等 fail-closed；commit message 仍不当作路径。"""
    _root, _contract, sub = _write_form_env(env)
    monkeypatch.setenv("MF_ROLE", "worker")
    (sub / "src" / "ok.sh").write_text("echo ok\n", encoding="utf-8")
    (sub / "src" / "patch.diff").write_text("", encoding="utf-8")
    (sub.parent / "outside.sh").write_text("echo outside\n", encoding="utf-8")
    (sub.parent / "outside.py").write_text("x = 1\n", encoding="utf-8")
    (sub.parent / "outside.patch").write_text("", encoding="utf-8")

    allowed = [
        "bash src/ok.sh",
        "sh src/ok.sh",
        "bash -x src/ok.sh",
        "bash -- src/ok.sh",
        "bash --noprofile --norc src/ok.sh",
        "env bash src/ok.sh",
        "bash -c 'bash src/ok.sh'",
        "git checkout -- src/a.py",
        "git restore src/a.py",
        "git apply src/patch.diff",
        "git add src/a.py",
        "git rm src/a.py",
        "git mv src/a.py src/b.py",
        "git commit -m 'fix src/a.py'",
    ]
    for command in allowed:
        assert guard.pretool_decision(_bash_payload(command, sub)) is None, command

    denied = [
        "bash ../outside.sh",
        "sh ../outside.sh",
        "env bash ../outside.sh",
        "bash -x ../outside.sh",
        "bash -- ../outside.sh",
        "bash -c 'bash ../outside.sh'",
        # R15：带值/未知 shell 选项（空格取值）不得把选项取值当脚本 token；
        # 真实脚本与 -c 内层命令不允许被选项打断而漏检。
        "bash --rcfile /dev/null ../outside.sh",
        "bash --rcfile null ../outside.sh",
        "bash --rcfile src/ok.sh ../outside.sh",
        "bash --init-file /dev/null ../outside.sh",
        "bash --init-file src/ok.sh -c 'bash ../outside.sh'",
        "bash --rcfile /dev/null -c 'bash ../outside.sh'",
        "bash -o pipefail ../outside.sh",
        "bash -O extglob ../outside.sh",
        "bash --unknown-shell-option ../outside.sh",
        "git checkout -- '../outside.py'",
        "git restore '../outside.py'",
        "git apply '../outside.patch'",
        "git clean -fdx",
        "git clean -fdx -e 'src/**'",
        "git reset --hard",
    ]
    for command in denied:
        decision = guard.pretool_decision(_bash_payload(command, sub))
        assert decision is not None, command

    # R15：带值/未知 shell 选项无法静态定位脚本/-c 命令 → 保守拒绝（unsafe）。
    for command in (
        "bash --rcfile /dev/null ../outside.sh",
        "bash --init-file src/ok.sh -c 'bash ../outside.sh'",
        "bash -O extglob ../outside.sh",
    ):
        decision = guard.pretool_decision(_bash_payload(command, sub))
        assert decision is not None, command
        assert "保守拒绝" in decision["hookSpecificOutput"][
            "permissionDecisionReason"
        ], command

    # 引号路径与未加引号路径同样按越界拒绝（R13）。
    quoted = guard.pretool_decision(
        _bash_payload("git checkout -- '../outside.py'", sub)
    )
    assert quoted is not None
    assert "不读" in quoted["hookSpecificOutput"]["permissionDecisionReason"] or (
        "allowed_paths" in quoted["hookSpecificOutput"]["permissionDecisionReason"]
    )
    # 无脚本 token 的 shell（stdin 管道/here-string）无法证明代码来源，拒绝。
    for command in ("bash", "bash -x", "bash <<< 'echo x'", "echo 'echo x' | bash"):
        decision = guard.pretool_decision(_bash_payload(command, sub))
        assert decision is not None, command
        assert "保守拒绝" in decision["hookSpecificOutput"][
            "permissionDecisionReason"
        ], command


def test_guard_cd_base_and_bare_paths_checked(env, monkeypatch):
    """R17/N14：cd/pushd 目标按读授权校验（scope 外 deny-with-hint）；cd 后
    读命令裸文件名、bash -c 内层与写命令裸源按新 base 解析并校验；mv 源按
    删除语义按写校验。R12/R15 既有节点不回归（全量 pytest）。"""
    _root, contract, sub = _write_form_env(env)
    monkeypatch.setenv("MF_ROLE", "worker")
    (sub / "workspace.yaml").write_text("id: frontend\n", encoding="utf-8")
    (contract / "workspace.yaml").write_text("id: demo\n", encoding="utf-8")
    # 使用非活动任务的 bundle 目录作为“其他任务卡”，避免覆盖当前任务记录。
    task_dir = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T002"
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "TASK.yaml").write_text("id: R1-P1-T002\n", encoding="utf-8")
    link = sub / "src" / "link.yaml"
    link.symlink_to(contract / "workspace.yaml")

    denied = [
        # cd/pushd 目标目录本身按读授权（1.3.3 保守语义）。
        "cd .. && cat workspace.yaml",
        "cd ../demo-contract && cat workspace.yaml",
        f"cd {contract} && cat workspace.yaml",
        f"cd {task_dir} && cat TASK.yaml",
        f"cd {task_dir} && ls TASK.yaml",
        "pushd ../demo-contract && cat workspace.yaml",
        # 对照：显式 ./ 或递归 grep 同样越界（cd 目标先拒绝）。
        "cd ../demo-contract && cat ./workspace.yaml",
        "cd ../demo-contract && grep -rn token .",
        # bash -c 内层同样校验 cd 目标与裸文件名。
        "bash -c 'cd ..; cat workspace.yaml'",
        f"bash -c 'cd {contract}; cat workspace.yaml'",
        # 读命令裸文件名（含 grep/env/子 shell）与写命令裸源/裸 if=。
        f"cd {contract} && grep -n project workspace.yaml",
        f"cd {contract} && env cat workspace.yaml",
        f"cd {contract} && (cat workspace.yaml)",
        "cd ../demo-contract && cp workspace.yaml out/copied.txt",
        f"cd {contract} && cp workspace.yaml out/copied.txt",
        f"cd {contract} && mv workspace.yaml out/moved.txt",
        f"cd {contract} && cat workspace.yaml | tee out/leak.txt",
        f"cd {contract} && dd if=workspace.yaml of=out/dd.txt",
        # 无 cd 时裸源也按读校验（不再是裸名豁免）。
        "cp workspace.yaml out/copied.txt",
        "mv workspace.yaml out/moved.txt",
        "dd if=workspace.yaml of=out/dd.txt",
        # cd 到 allowed 目录后，裸文件名的 symlink 目标越界仍拒绝。
        "cd src && cat link.yaml",
    ]
    for command in denied:
        decision = guard.pretool_decision(_bash_payload(command, sub))
        assert decision is not None, command
        assert (
            decision["hookSpecificOutput"]["permissionDecision"] == "deny"
        ), command

    allowed = [
        "cd src && cat a.py",
        "cd src && head -n 2 a.py",
        "cd src && grep -n x a.py",
        "cd src && diff a.py b.py",
        "cd out && cat ../src/a.py",
        "cd src && cp a.py ../out/copied.txt",
        "cd src && mv a.py ../out/moved.txt",
        "cp src/a.py out/copied.txt",
        "mv src/a.py out/moved.txt",
        "dd if=src/a.py of=out/dd.txt",
        "cd . && cat src/a.py",
    ]
    for command in allowed:
        decision = guard.pretool_decision(_bash_payload(command, sub))
        reason = (
            decision["hookSpecificOutput"]["permissionDecisionReason"]
            if decision
            else None
        )
        assert decision is None, (command, reason)


def test_background_worker_shared_checkout_still_guarded(env):
    """N1/N2/N3：bgIsolation=none 只关宿主隔离，guard 仍按任务/allowed_paths 拒绝。"""
    root, _contract, sub = env
    settings = json.loads(
        (sub / ".claude" / "settings.json").read_text(encoding="utf-8")
    )
    assert settings["worktree"]["bgIsolation"] == "none"
    # N4：手工篡改 settings 不改变 guard 判定（guard 不信任该配置）
    settings["worktree"]["bgIsolation"] = "worktree"
    (sub / ".claude" / "settings.json").write_text(
        json.dumps(settings), encoding="utf-8"
    )

    backend = root / "backend"
    workspace_add_project(root, "backend", "backend")
    create_task(
        root,
        "后台共享 checkout 任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")

    # 有任务且 allowed_paths 内：放行（宿主不再强制 worktree）
    assert guard.pretool_decision(_payload("Write", sub, sub / "src" / "main.py")) is None

    # 有任务但越出 allowed_paths：仍拒绝
    decision = guard.pretool_decision(_payload("Write", sub, sub / "outside.txt"))
    assert decision is not None
    assert "allowed_paths" in decision["hookSpecificOutput"]["permissionDecisionReason"]

    # 另一交付库无任务/无租约：仍拒绝
    decision = guard.pretool_decision(
        _payload("Write", backend, backend / "src" / "main.py")
    )
    assert decision is not None


def _write_form_env(env):
    root, contract, sub = env
    result = create_task(
        root,
        "写形态分类",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**", "out/**"],
        acceptance=_acceptance(),
    )
    start_task(sub, result["task"])
    (sub / "src").mkdir(parents=True, exist_ok=True)
    (sub / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (sub / "src" / "b.py").write_text("y = 2\n", encoding="utf-8")
    (sub / "out").mkdir(parents=True, exist_ok=True)
    return root, contract, sub


def test_guard_read_command_write_forms_denied_fail_closed(env, monkeypatch):
    """A3/N3（CHG-0034）：sed/awk 与 sort -o/uniq OUT 等危险写形态不做
    细粒度建模，一律 fail-closed；普通只读过滤器仍可用。"""
    _root, _contract, sub = _write_form_env(env)
    monkeypatch.setenv("MF_ROLE", "worker")

    denied = [
        "sed -i -e 's/x/y/' src/a.py",
        "sed -i.bak -e 's/x/y/' src/a.py",
        "sed 's/x/y/' src/a.py",
        "sed -n '1w out/x.md' src/a.py",
        "sed -n '1r src/a.py' src/a.py",
        "sed -f src/script.sed src/a.py",
        "awk -i inplace '{print}' src/a.py",
        "awk '{print}' src/a.py",
        "awk -f src/script.awk src/a.py",
        "sort -o src/sorted.txt src/a.py",
        "sort --output=out/sorted.txt src/a.py",
        "sort --files0-from=src/list.txt",
        "uniq src/a.py src/uniq.txt",
    ]
    for command in denied:
        decision = guard.pretool_decision(_bash_payload(command, sub))
        assert decision is not None, command
        assert (
            decision["hookSpecificOutput"]["permissionDecisionReason"]
        ), command

    # 无写形态/无程序文本的读命令仍可用
    for command in (
        "cat src/a.py",
        "head -n 2 src/a.py",
        "grep x src/a.py",
        "sort src/a.py",
        "uniq src/a.py",
    ):
        assert guard.pretool_decision(_bash_payload(command, sub)) is None, command


def test_guard_readonly_pipeline_validates_non_mf_segments(env, monkeypatch):
    """R2：只读管道非 mf 段含路径时走正常读授权；写形态/越界段拒绝。"""
    _root, _contract, sub = _write_form_env(env)
    monkeypatch.setenv("MF_ROLE", "worker")
    prefix = "mf context expand src/a.py --reason packet_missing"

    assert (
        guard.pretool_decision(_bash_payload(f"{prefix} 2>&1 | head -5", sub))
        is None
    )
    assert (
        guard.pretool_decision(_bash_payload(f"{prefix} | cat src/a.py", sub))
        is None
    )
    denied = [
        f"{prefix} | cat ..",
        f"{prefix} | sed -i -e s/a/b/ ../outside.py",
        f"{prefix} | sort -o ../outside.txt src/a.py",
        f"{prefix} | awk -i inplace '{{print}}' ../outside.py",
    ]
    for command in denied:
        assert guard.pretool_decision(_bash_payload(command, sub)) is not None, command


def test_guard_interpreter_heredoc_denied_fail_closed(env, monkeypatch):
    """A3/N3（CHG-0034）：解释器 heredoc（含已知/未知 launcher 前缀）不做
    程序语义建模，正文目标不可证明，一律 fail-closed。"""
    _root, _contract, sub = _write_form_env(env)
    monkeypatch.setenv("MF_ROLE", "worker")
    body = (
        "from pathlib import Path\n"
        "Path('src/heredoc-ok.txt').write_text('x')\n"
    )
    for prefix in (
        "",
        "time -p ",
        "env -i ",
        "sudo -u nobody ",
        "nice -n 5 ",
        "timeout 5 ",
        "chrt -r 1 ",
        "taskset -c 0 ",
    ):
        command = f"{prefix}python - <<'PY'\n{body}PY"
        decision = guard.pretool_decision(_bash_payload(command, sub))
        assert decision is not None, command
        reason = decision["hookSpecificOutput"]["permissionDecisionReason"]
        assert "保守拒绝" in reason, (command, reason)


def test_guard_control_program_explicit_read_paths(env, monkeypatch):
    """R5/R14：ls/tree/diff/cmp/find 的绝对/父目录路径按读授权校验；
    交付库内相对目录保持旧行为；find 删除/执行/写文件动作 fail-closed。"""
    _root, _contract, sub = _write_form_env(env)
    monkeypatch.setenv("MF_ROLE", "worker")
    assert guard.pretool_decision(_bash_payload("ls src", sub)) is None
    assert guard.pretool_decision(_bash_payload("ls tests/", sub)) is None
    assert (
        guard.pretool_decision(_bash_payload("diff src/a.py src/b.py", sub)) is None
    )
    assert (
        guard.pretool_decision(_bash_payload("find src -name x", sub)) is None
    )
    denied = [
        f"ls {sub}",
        "diff ../backend/a.py src/a.py",
        "cmp ../backend/a.py src/a.py",
        "tree ../backend",
        "find .. -name x",
        "find .. -delete",
        "find src -name a.py -delete",
        "find src -name x -exec rm {} ;",
        "find src -name x -execdir rm {} ;",
        "find src -name x -ok rm {} ;",
        "find src -fprint ../outside.txt",
        "find src -fprint0 ../outside0.txt",
        "find src -fprintf ../outside.txt '%p'",
    ]
    for command in denied:
        decision = guard.pretool_decision(_bash_payload(command, sub))
        assert decision is not None, command
    # R14：find 危险动作按“无法安全解析”直接拒绝（不再静默放行）。
    for command in (
        "find .. -delete",
        "find src -name x -exec rm {} ;",
        "find src -fprint ../outside.txt",
    ):
        decision = guard.pretool_decision(_bash_payload(command, sub))
        assert decision is not None, command
        reason = decision["hookSpecificOutput"]["permissionDecisionReason"]
        assert "保守拒绝" in reason, (command, reason)


def test_guard_session_env_removal_for_bug_viewer_denied(env, monkeypatch):
    """R7：env -u/-i/变量覆盖移除会话标识后执行 mf bug verify/close → deny。"""
    _root, _contract, sub = _write_form_env(env)
    monkeypatch.setenv("MF_ROLE", "worker")
    denied = [
        "env -u CLAUDE_CODE_SESSION_ID mf bug verify BUG-9999 --by reviewer-other",
        "env -i mf bug close BUG-9999 --verification x",
        "CLAUDE_CODE_SESSION_ID=other mf bug verify BUG-9999 --by reviewer-other",
        "env --unset=CLAUDE_CODE_SESSION_ID mf bug verify BUG-9999 --by other",
    ]
    for command in denied:
        decision = guard.pretool_decision(_bash_payload(command, sub))
        assert decision is not None, command
        assert "会话标识" in decision["hookSpecificOutput"]["permissionDecisionReason"]
    # 未移除会话标识的普通 mf bug 命令不在 guard 层误伤（CLI 侧 fail-closed）。
    assert (
        guard.pretool_decision(
            _bash_payload("mf bug verify BUG-9999 --by reviewer-other", sub)
        )
        is None
    )
    # 显式 --viewer-session 是合法通道：即使 env 被清理也由 CLI 记 ledger。
    assert (
        guard.pretool_decision(
            _bash_payload(
                "env -i mf bug verify BUG-9999 --by reviewer-other"
                " --viewer-session viewer-session",
                sub,
            )
        )
        is None
    )


def test_guard_read_option_value_files_denied_fail_closed(env, monkeypatch):
    """A3/N3（CHG-0034）：读命令的选项值文件输入（-f/--file/--files0-from）
    不做细粒度文件授权建模，一律 fail-closed，避免新增越权读通道。"""
    _root, _contract, sub = _write_form_env(env)
    monkeypatch.setenv("MF_ROLE", "worker")
    (sub / "src" / "patterns.txt").write_text("x\n", encoding="utf-8")
    (sub / "src" / "list.txt").write_text("src/a.py\n", encoding="utf-8")
    denied = [
        "grep -f src/patterns.txt src/a.py",
        "grep --file src/patterns.txt src/a.py",
        "grep --file=src/patterns.txt src/a.py",
        "grep -fsrc/patterns.txt src/a.py",
        "grep -vf src/patterns.txt src/a.py",
        "grep --exclude-from=src/patterns.txt x src/a.py",
        "rg -f src/patterns.txt src/a.py",
        "rg --ignore-file=src/patterns.txt x src/a.py",
        "rg --pre='cat' x src/a.py",
        "sort --files0-from=src/list.txt",
        "sort --files0-from src/list.txt",
        "sort -ro src/sorted.txt src/a.py",
        "mf context expand src/a.py --reason packet_missing | "
        "grep -f src/patterns.txt",
    ]
    for command in denied:
        decision = guard.pretool_decision(_bash_payload(command, sub))
        assert decision is not None, command
        reason = decision["hookSpecificOutput"]["permissionDecisionReason"]
        assert reason, command


def test_blocked_task_handoff_report_only(env, monkeypatch):
    """A1/0134：blocked 无 lease 可写 handoff 上报；其他流程文件/越界仍拒绝。"""
    from meta_flow.task import load_task, submit_task

    root, contract, sub = env
    monkeypatch.setenv("MF_ROLE", "worker")
    create_task(
        root,
        "阻断上报",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id = "R1-P1-T001"
    start_task(sub, task_id)
    bundle = _write_worker_bundle(contract, task_id)
    (bundle / "handoff.md").write_text(
        "# handoff\n结论: BLOCKED\n需要 manager 裁决\n", encoding="utf-8"
    )
    submit_task(sub, task_id)
    _, task = load_task(sub, task_id)
    assert task["status"] == "blocked"
    assert task["lease"] is None

    # contract bundle 与本地副本的 handoff 均可读/写（上报通道）。
    assert guard.pretool_decision(_payload("Read", sub, bundle / "handoff.md")) is None
    assert guard.pretool_decision(_payload("Write", sub, bundle / "handoff.md")) is None
    local_handoff = sub / ".meta-flow" / "handoffs" / f"{task_id}.md"
    assert guard.pretool_decision(_payload("Read", sub, local_handoff)) is None
    assert guard.pretool_decision(_payload("Write", sub, local_handoff)) is None
    assert (
        guard.pretool_decision(
            _bash_payload(f"cat {bundle / 'handoff.md'}", sub)
        )
        is None
    )

    # 边界：dev-record/evidence、交付源码、其他任务 handoff 仍拒绝。
    boundary = [
        _payload("Write", sub, bundle / "dev-record.md"),
        _payload("Write", sub, bundle / "evidence" / "probe.log"),
        _payload("Write", sub, sub / "src" / "main.py"),
        _payload("Write", sub, sub / ".meta-flow" / "dev-records" / f"{task_id}.md"),
        _payload(
            "Write", sub, _task_bundle(contract, "R1-P1-T999") / "handoff.md"
        ),
    ]
    for payload in boundary:
        decision = guard.pretool_decision(payload)
        assert decision is not None, payload


def test_blocked_report_denied_for_other_session(env, monkeypatch):
    """A1/0134：blocked handoff 上报按实现会话绑定；其他会话 fail-closed。"""
    from meta_flow import roles
    from meta_flow.task import submit_task

    root, contract, sub = env
    monkeypatch.setattr(
        roles, "current_session_id", lambda *args, **kwargs: "worker-session"
    )
    create_task(
        root,
        "阻断会话",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id = "R1-P1-T001"
    start_task(sub, task_id)
    bundle = _write_worker_bundle(contract, task_id)
    (bundle / "handoff.md").write_text(
        "# handoff\n结论: BLOCKED\n待 manager 裁决\n", encoding="utf-8"
    )
    submit_task(sub, task_id)
    monkeypatch.setenv("MF_ROLE", "worker")
    # 同实现会话：放行上报。
    assert guard.pretool_decision(_payload("Write", sub, bundle / "handoff.md")) is None
    # 其他会话：不得代写 blocked 任务 handoff。
    monkeypatch.setattr(
        roles, "current_session_id", lambda *args, **kwargs: "other-session"
    )
    decision = guard.pretool_decision(_payload("Write", sub, bundle / "handoff.md"))
    assert decision is not None


def test_guard_launcher_readonly_whitelist_not_denied(env, monkeypatch):
    """MFP-0052/N6：launcher 包装只读白名单不误拒；install 等外部动作拒绝。"""
    _root, _contract, sub = _write_form_env(env)
    monkeypatch.setenv("MF_ROLE", "worker")
    allowed = [
        "pip list",
        "pip list --outdated",
        "pip --version",
        "pip show requests",
        "env pip list",
        "env -i pip --version",
        "sudo pip list",
    ]
    for command in allowed:
        decision = guard.pretool_decision(_bash_payload(command, sub))
        reason = (
            decision["hookSpecificOutput"]["permissionDecisionReason"]
            if decision is not None
            else None
        )
        assert decision is None, (command, reason)

    denied = [
        "pip install requests",
        "pip download requests",
        "pip uninstall requests",
        "python -m pip install requests",
        "env pip install requests",
        "sudo pip install requests",
        "timeout 5 pip install requests",
        "xargs pip install requests",
    ]
    for command in denied:
        decision = guard.pretool_decision(_bash_payload(command, sub))
        assert decision is not None, command


def test_verify_task_evidence_base_not_delivery(env, monkeypatch):
    """0142/N2：standalone verify 的 evidence 只写任务 bundle，不写交付库。"""
    root, contract, sub = env
    result = create_task(
        root,
        "独立验证",
        kind="verify",
        risk="low",
        delivery="frontend",
        allowed_paths=["evidence/**", "tests/**"],
        acceptance=_acceptance(),
        verify="pytest -q tests/test_probe.py",
    )
    task_id = result["task"]
    start_task(sub, task_id)
    monkeypatch.setenv("MF_ROLE", "worker")
    bundle = _task_bundle(contract, task_id)
    (bundle / "evidence").mkdir(parents=True, exist_ok=True)

    assert (
        guard.pretool_decision(_payload("Write", sub, sub / "evidence" / "x.log"))
        is not None
    )
    assert (
        guard.pretool_decision(
            _payload("Write", sub, bundle / "evidence" / "x.log")
        )
        is None
    )
    (sub / "tests").mkdir(parents=True, exist_ok=True)
    assert (
        guard.pretool_decision(
            _payload("Write", sub, sub / "tests" / "test_probe.py")
        )
        is None
    )
    assert (
        guard.pretool_decision(_bash_payload("echo x > evidence/x.log", sub))
        is not None
    )
    assert (
        guard.pretool_decision(
            _bash_payload(f"echo x > {bundle / 'evidence' / 'x.log'}", sub)
        )
        is None
    )


@pytest.mark.parametrize(
    "pattern",
    [
        "evidence/**",
        "{sub}/evidence/**",
        "**",
        "eviden?e/**",
        "evidence*/**",
        "**/evidence/**",
    ],
)
def test_verify_task_delivery_evidence_denied_for_any_allowed_shape(
    env, monkeypatch, pattern
):
    """F2/N2：verify 交付库 evidence 写入不因绝对/通配 allowed_paths 形态放行。"""
    root, contract, sub = env
    result = create_task(
        root,
        "独立验证通配",
        kind="verify",
        risk="low",
        delivery="frontend",
        allowed_paths=[pattern.format(sub=sub.as_posix())],
        acceptance=_acceptance(),
        verify="pytest -q tests/test_probe.py",
    )
    task_id = result["task"]
    start_task(sub, task_id)
    bundle = _task_bundle(contract, task_id)
    (bundle / "evidence").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MF_ROLE", "worker")

    assert (
        guard.pretool_decision(_payload("Write", sub, sub / "evidence" / "x.log"))
        is not None
    )
    assert (
        guard.pretool_decision(
            _payload("Edit", sub, sub / "evidence" / "nested" / "x.log")
        )
        is not None
    )
    assert (
        guard.pretool_decision(_bash_payload("echo x > evidence/x.log", sub))
        is not None
    )
    # bundle evidence 仍由 process paths 授权（基座不受影响）。
    assert (
        guard.pretool_decision(
            _payload("Write", sub, bundle / "evidence" / "x.log")
        )
        is None
    )


def test_fix_task_reads_only_declared_verify_evidence(env, monkeypatch):
    """0133/N3：fix 任务只能读前置 verify 任务 must_read 中列出的 evidence。"""
    root, contract, sub = env
    verify_bundle = _task_bundle(contract, "R1-P1-T001")
    (verify_bundle / "evidence").mkdir(parents=True, exist_ok=True)
    declared = verify_bundle / "evidence" / "check.log"
    declared.write_text("exit=1\nassert failed\n", encoding="utf-8")
    (verify_bundle / "TASK.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "R1-P1-T001",
                "kind": "verify",
                "status": "accepted",
                "roadmap": "R1",
                "phase": "P1",
                "delivery": "frontend",
                "allowed_paths": ["tests/**"],
            },
            sort_keys=False,
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    fix = create_task(
        root,
        "修复验证失败",
        kind="fix",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
        depends_on=["R1-P1-T001"],
    )["task"]
    start_task(sub, fix)
    monkeypatch.setenv("MF_ROLE", "worker")
    assert guard.pretool_decision(_payload("Read", sub, declared)) is None
    assert guard.pretool_decision(_bash_payload(f"cat {declared}", sub)) is None
    unrelated = verify_bundle / "evidence" / "unrelated.log"
    unrelated.write_text("unrelated\n", encoding="utf-8")
    assert guard.pretool_decision(_payload("Read", sub, unrelated)) is not None
    assert (
        guard.pretool_decision(_bash_payload(f"cat {unrelated}", sub)) is not None
    )


def test_guard_archive_write_remains_denied(env, monkeypatch):
    """A2/N2：archive 写路径仍 fail-closed（archive move 不放开 guard）。"""
    root, contract, sub = env
    archive_file = contract / "archive" / "R1" / "INDEX.md"
    archive_file.parent.mkdir(parents=True, exist_ok=True)
    archive_file.write_text("# archive\n", encoding="utf-8")
    create_task(
        root,
        "前端任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")

    for role, cwd in (("manager", root), ("worker", sub)):
        monkeypatch.setenv("MF_ROLE", role)
        for tool in ("Write", "Edit"):
            decision = guard.pretool_decision(_payload(tool, cwd, archive_file))
            assert decision is not None, (role, tool)
            reason = decision["hookSpecificOutput"]["permissionDecisionReason"]
            assert "archive 只读" in reason

    # Bash 直接 mv/重定向写 archive 同样 deny（不得借 move 绕过 guard）。
    monkeypatch.setenv("MF_ROLE", "worker")
    moved = contract / "archive" / "R1" / "moved.md"
    for command in (f"mv {archive_file} {moved}", f"echo x > {archive_file}"):
        decision = guard.pretool_decision(_bash_payload(command, sub))
        assert decision is not None, command
        assert (
            "archive 只读"
            in decision["hookSpecificOutput"]["permissionDecisionReason"]
        )
    assert not moved.exists()
    assert archive_file.read_text(encoding="utf-8") == "# archive\n"

    # maintainer root 保持既有 archive 维护能力（角色 root，不属 move 通道）。
    monkeypatch.setenv("MF_ROLE", "maintainer")
    assert guard.pretool_decision(_payload("Write", sub, archive_file)) is None


def test_guard_worker_archive_move_command_denied(env, monkeypatch):
    """N2：worker 经 Bash 调用 mf archive move 一律 deny 并记审计。"""
    root, contract, sub = env
    create_task(
        root,
        "前端任务",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    start_task(sub, "R1-P1-T001")
    move_cmd = (
        "mf archive move R1 --source INDEX.md --to moved.md "
        "--apply --authorized-by user --reason 0036"
    )

    monkeypatch.setenv("MF_ROLE", "worker")
    decision = guard.pretool_decision(_bash_payload(move_cmd, sub))
    assert decision is not None
    reason = decision["hookSpecificOutput"]["permissionDecisionReason"]
    assert "archive move 只允许 manager/maintainer" in reason
    log = (contract / "state" / "READ-LOG.ndjson").read_text(encoding="utf-8")
    assert '"decision": "deny"' in log
    assert "archive move" in log

    # manager 的同一命令不在 guard 层拒绝：命令级 --authorized-by/--reason
    # 由 CLI 授权门校验（guard 不放宽 archive 写路径，只增加角色防线）。
    monkeypatch.setenv("MF_ROLE", "manager")
    assert guard.pretool_decision(_bash_payload(move_cmd, root)) is None


def test_portable_workspace_ref_guard_scope(env, monkeypatch):
    """A4/N5：新任务卡 project_dir 用 workspace 引用；guard 写域仍 fail-closed。"""
    root, contract, sub = env
    create_task(
        root,
        "便携守卫",
        risk="low",
        delivery="frontend",
        allowed_paths=["src" + SEP + "**"],
        acceptance=_acceptance(),
    )
    stored = yaml.safe_load(
        (_task_bundle(contract, "R1-P1-T001") / "TASK.yaml").read_text(encoding="utf-8")
    )
    assert stored["project_dir"] == "workspace:frontend"
    start_task(sub, "R1-P1-T001")
    monkeypatch.setenv("MF_ROLE", "worker")

    assert (
        guard.pretool_decision(
            _payload("Write", sub, sub / "src" / ("main" + DOT + "py"))
        )
        is None
    )
    assert (
        guard.pretool_decision(
            _payload("Write", sub, sub.parent / ("outside" + DOT + "txt"))
        )
        is not None
    )
    link = sub / "link-scope"
    link.symlink_to(sub.parent, target_is_directory=True)
    assert (
        guard.pretool_decision(_payload("Write", sub, link / ("x" + DOT + "py")))
        is not None
    )


def test_legacy_foreign_project_dir_guard_still_fail_closed(env, monkeypatch):
    """A2/N5：legacy 外来绝对路径任务 start 后，guard 仍按本机交付库拒绝越界。"""
    root, contract, sub = env
    create_task(
        root,
        "外来守卫",
        risk="low",
        delivery="frontend",
        allowed_paths=["src" + SEP + "**"],
        acceptance=_acceptance(),
    )
    card = _task_bundle(contract, "R1-P1-T001") / "TASK.yaml"
    data = yaml.safe_load(card.read_text(encoding="utf-8"))
    data["project_dir"] = "/other-pc/demo/frontend"
    data["allowed_paths_base"] = "/other-pc/demo/frontend"
    card.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    start_task(sub, "R1-P1-T001")
    monkeypatch.setenv("MF_ROLE", "worker")

    assert (
        guard.pretool_decision(
            _payload("Write", sub, sub / "src" / ("main" + DOT + "py"))
        )
        is None
    )
    assert (
        guard.pretool_decision(
            _payload("Write", sub, sub / ("outside" + DOT + "txt"))
        )
        is not None
    )
    assert (
        guard.pretool_decision(
            _payload("Write", sub, sub.parent / ("outside" + DOT + "txt"))
        )
        is not None
    )


def test_worker_role_skill_reads_without_task(env):
    _, _, sub = env
    (sub / "private.py").write_text("private")

    def bash(command):
        return guard.pretool_decision(
            {"tool_name": "Bash", "cwd": str(sub), "tool_input": {"command": command}}
        )

    for directory in (".agents/skills", ".claude/skills"):
        for skill in ("task-execution", "self-verification", "readonly-review"):
            relative = f"{directory}/{skill}/SKILL.md"
            path = sub / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                path.write_text("worker instructions")
            assert bash(f"cat {relative}") is None
            assert guard.pretool_decision(_payload("Read", sub, path)) is None
            assert guard.pretool_decision(_payload("Edit", sub, path))
            assert bash(f"echo changed > {relative}")
        if directory == ".agents/skills":
            assert bash(f"sha256sum {directory}/*/SKILL.md") is None
        else:
            # Claude also installs reviewer and project-specific skills.
            assert (sub / directory / "reviewer/SKILL.md").is_file()
            assert bash(f"sha256sum {directory}/*/SKILL.md")
        other = sub / directory / "unknown/SKILL.md"
        other.parent.mkdir()
        other.write_text("other")
        assert bash(f"cat {directory}/unknown/SKILL.md")
        assert bash(f"sha256sum {directory}/*/SKILL.md")
        assert bash(f"cat {relative} && cat ./private.py")
        path.unlink()
        path.symlink_to(other)
        assert bash(f"cat {relative}")
        assert guard.pretool_decision(_payload("Read", sub, path))

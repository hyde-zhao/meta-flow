"""SP-04 RELEASE 独立验证补充（R3-P3-T014）。

仅验证、不改实现。补足 T012 负向矩阵中未被单测直接覆盖的
N1（外部动作 fail-closed）、N2（伪造授权）、N8（发布门禁真实证据）、
N9（READ-LOG 不 dirty/不阻塞切换）、N10（release task 提交门禁）。
"""

from __future__ import annotations

import subprocess

import pytest
import yaml

from meta_flow import guard, state, task, verify
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.workspace import workspace_init


def _payload(tool, cwd, *, path=None, command=None):
    data = {"tool_name": tool, "cwd": str(cwd), "tool_input": {}}
    if path is not None:
        data["tool_input"]["file_path"] = str(path)
    if command is not None:
        data["tool_input"]["command"] = command
    return data


@pytest.fixture()
def env(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    install_root(root)
    workspace_init(root, "Demo")
    return root, root / "demo-contract"


def _set_stage(contract, phase, phase_status):
    current = state.read_current(contract)
    current.update({"phase": phase, "phase_status": phase_status})
    state.write_current(contract, current)


def test_maintainer_external_actions_fail_closed_without_user_auth(env, monkeypatch):
    """N1：maintainer 无用户授权执行外部/不可逆动作必须 deny/fail-closed。"""
    root, _contract = env
    monkeypatch.setenv("MF_ROLE", "maintainer")
    commands = [
        "git push origin main",
        "mf upgrade --project-dir .",
        "mf install claude --agent manager",
        "uv sync",
        "curl https://example.com/data",
    ]
    for command in commands:
        decision = guard.pretool_decision(_payload("Bash", root, command=command))
        assert decision is not None, command
        reason = decision["hookSpecificOutput"]["permissionDecisionReason"]
        assert "外部动作" in reason or "授权" in reason, (command, reason)


def test_authorization_files_cannot_be_modified_by_tools(env, monkeypatch):
    """N2：授权/grant 文件不得由 AI 工具层直接改写。"""
    root, _contract = env
    monkeypatch.setenv("MF_ROLE", "manager")
    auth_path = root / ".meta-flow" / "external-authorizations.yaml"
    assert guard.pretool_decision(_payload("Write", root, path=auth_path)) is not None
    assert (
        guard.pretool_decision(
            _payload("Bash", root, command=f"echo forged > {auth_path}")
        )
        is not None
    )
    grants_path = root / ".meta-flow" / "grants" / "grants.yaml"
    assert guard.pretool_decision(_payload("Write", root, path=grants_path)) is not None


def test_forged_or_expired_external_authorization_entries_ignored(env, monkeypatch):
    """N2：approved_by 非 user、过期/非法 expires_at、动作不匹配的记录不生效。"""
    root, _contract = env
    monkeypatch.setenv("MF_ROLE", "manager")
    auth_path = root / ".meta-flow" / "external-authorizations.yaml"
    payload = _payload("Bash", root, command="git push origin main")
    future = "2999-01-01T00:00:00+00:00"

    def write_items(items):
        auth_path.parent.mkdir(parents=True, exist_ok=True)
        auth_path.write_text(
            yaml.safe_dump(
                {"schema": 1, "authorizations": items},
                sort_keys=False,
                allow_unicode=True,
            ),
            encoding="utf-8",
        )

    write_items(
        [
            {"action": "git push", "approved_by": "ai", "expires_at": future},
            {
                "action": "git push",
                "approved_by": "user",
                "expires_at": "2000-01-01T00:00:00+00:00",
            },
            {"action": "git push", "approved_by": "user", "expires_at": "not-a-date"},
            {"action": "network", "approved_by": "user", "expires_at": future},
        ]
    )
    assert guard.pretool_decision(payload) is not None

    # 正例对照：合法 user 授权（未来过期）才放行，确认拒绝来自条目本身而非整体失效。
    write_items([{"action": "git push", "approved_by": "user", "expires_at": future}])
    assert guard.pretool_decision(payload) is None


def test_release_gate_fails_closed_without_workspace_evidence(env):
    """N8/A4：仅孤立 contract、无 workspace 证据时拒绝；用户显式接受才记录 override。"""
    root, contract = env
    _set_stage(contract, "P3", "exited")
    # 构造“无真实 workspace 绑定”的发布场景：删除工作区注册与 contract 清单。
    (root / ".meta-flow" / "workspace.yaml").unlink()
    (contract / "workspace" / "mf.workspace.yaml").unlink()

    with pytest.raises(verify.VerifyError, match="缺少真实 workspace"):
        verify.release_freeze(contract, version="1.0.0")
    with pytest.raises(verify.VerifyError, match="--reason"):
        verify.release_freeze(contract, version="1.0.0", force=True)

    result = verify.release_freeze(
        contract,
        version="1.0.0",
        force=True,
        reason="独立验证：无 workspace 演练",
        approved_by="user",
    )
    assert result["contract"]["is_workspace"] is False
    manifest = yaml.safe_load(
        (contract / "release" / "RELEASE-1.0.0.yaml").read_text(encoding="utf-8")
    )
    assert manifest["contract"]["is_workspace"] is False
    assert manifest["contract_override"]["approved_by"] == "user"
    assert "无 workspace" in manifest["contract_override"]["reason"]


def test_read_log_does_not_dirty_or_block_git_switch(env):
    """N9/A7：READ-LOG 写入不 dirty 工作树，也不阻塞 git switch。"""
    _root, contract = env
    log_path = contract / "state" / "READ-LOG.ndjson"
    log_path.write_text("sp04-verify\n", encoding="utf-8")
    status = subprocess.run(
        [
            "git",
            "-C",
            str(contract),
            "status",
            "--porcelain",
            "--",
            "state/READ-LOG.ndjson",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert status.returncode == 0, status.stderr
    assert status.stdout.strip() == ""
    switched = subprocess.run(
        ["git", "-C", str(contract), "switch", "-c", "sp04-verify-branch"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert switched.returncode == 0, switched.stderr


def test_release_task_submit_rejects_missing_steps_and_evidence(env):
    """N10：release task 交接前缺步骤表/证据时拒绝 submit。"""
    root, _contract = env
    acceptance = [{"id": "A1", "method": "artifact", "expect": "发布完成"}]
    steps = [
        {
            "step": "freeze",
            "executor": "manager",
            "next_owner": "maintainer",
            "evidence": "RELEASE manifest",
            "gate": "用户发布授权",
        }
    ]
    result = task.create_task(
        root,
        "发布 1.0.0",
        kind="document",
        risk="low",
        acceptance=acceptance,
        release_version="1.0.0",
        release_steps=steps,
        evidence=["evidence/release.txt"],
    )
    task_id = result["task"]
    task.start_task(root, task_id)
    path, data = task.load_task(root, task_id)
    data["release_steps"] = []
    data["evidence"] = []
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    bundle = path.parent
    (bundle / "dev-record.md").write_text("# dev\n完成\n", encoding="utf-8")
    (bundle / "handoff.md").write_text("# handoff\n完成\n", encoding="utf-8")

    with pytest.raises(task.TaskError, match="release_steps"):
        task.submit_task(root, task_id)

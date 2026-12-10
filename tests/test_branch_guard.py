"""SP-04 branch-aware 安全：task branch 记录/显示、release freeze 分支校验、git push guard。

负向矩阵见 TASK.yaml security.negative_matrix N1–N29；不可防范围（GUI/IDE、
guard 外 shell、用户终端显式命令、PATH 劫持）见安全卡 uncovered，不在本测试范围。
"""

from __future__ import annotations

import json
import os
import subprocess

import pytest
import yaml

from meta_flow import guard, roadmap, roles, state, task, verify
from meta_flow.cli import main
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.workspace import workspace_add_project, workspace_init


def _git(path, *args, check=True):
    return subprocess.run(
        ["git", "-C", str(path), *args],
        capture_output=True,
        text=True,
        check=check,
    )


def _init_git_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-b", "main", str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    (path / "README.md").write_text("# repo\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-m", "init")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    # 隔离宿主全局/系统 git 配置：R5 会读取有效 push 配置，测试必须可复现。
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    install_root(root)
    workspace_init(root, "Demo")
    sub = root / "frontend"
    workspace_add_project(root, "frontend", "frontend")
    other = root / "other-project"
    workspace_add_project(root, "other-project", "other-project")
    _init_git_repo(sub)
    _init_git_repo(other)
    monkeypatch.chdir(sub)
    monkeypatch.setenv("MF_ROLE", "worker")
    return root, root / "demo-contract", sub, other


def _acceptance():
    return [{"id": "A1", "method": "artifact", "expect": "完成"}]


def _bash(command, cwd):
    return {"tool_name": "Bash", "cwd": str(cwd), "tool_input": {"command": command}}


def _deny(command, cwd):
    decision = guard.pretool_decision(_bash(command, cwd))
    assert decision is not None, command
    assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"
    return decision["hookSpecificOutput"]["permissionDecisionReason"]


def _allow(command, cwd):
    assert guard.pretool_decision(_bash(command, cwd)) is None, command


def _task_bundle(contract, task_id):
    return contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / f"T{task_id[-3:]}"


def _ledger(contract):
    path = contract / "state" / "ledger.ndjson"
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# --- N1–N5, N8–N29：git push guard 负向矩阵 ---


def test_push_other_branch_denied(env):
    root, contract, sub, other = env
    assert "不是当前分支" in _deny("git push origin other-branch", sub)


def test_push_delete_ref_denied(env):
    root, contract, sub, other = env
    assert "删除" in _deny("git push origin :main", sub)
    assert "删除" in _deny("git push --delete origin main", sub)


def test_push_all_denied(env):
    root, contract, sub, other = env
    assert "全量" in _deny("git push --all", sub)
    assert "镜像" in _deny("git push --mirror", sub)


def test_push_dynamic_ref_denied(env):
    root, contract, sub, other = env
    assert "动态" in _deny("git push origin $(echo main)", sub)


def test_push_prefix_other_branch_denied(env):
    root, contract, sub, other = env
    assert "不是当前分支" in _deny("git -C . push origin other-branch", sub)


def test_nested_shell_push_denied(env):
    root, contract, sub, other = env
    assert "不是当前分支" in _deny("bash -lc 'git push origin other-branch'", sub)


def test_env_prefix_push_denied(env):
    root, contract, sub, other = env
    reason = _deny("GIT_DIR=.git git push origin other-branch", sub)
    assert "GIT_" in reason or "不是当前分支" in reason


def test_unparsable_push_denied(env):
    root, contract, sub, other = env
    assert "动态" in _deny("git push $(cat refspec)", sub)


def test_env_first_word_denied(env):
    root, contract, sub, other = env
    assert "不是当前分支" in _deny("env git push origin other-branch", sub)


def test_argument_disguise_denied(env):
    root, contract, sub, other = env
    assert "fail-closed" in _deny("git push --forc origin other-branch", sub)


def test_cross_project_push_denied(env):
    root, contract, sub, other = env
    reason = _deny("git -C ../meta-flow push origin other-branch", sub)
    assert "交付库" in reason or "无法观察" in reason


def test_out_of_scope_push_denied(env):
    root, contract, sub, other = env
    reason = _deny("cd .. && git push origin other-branch", sub)
    assert "无法观察" in reason or "交付库" in reason or "拒绝" in reason


def test_module_os_system_denied(env):
    root, contract, sub, other = env
    command = "python -c \"import os; os.system('git push origin other-branch')\""
    assert "解释器" in _deny(command, sub)


def test_subprocess_push_denied(env):
    root, contract, sub, other = env
    command = (
        "python -c \"import subprocess; "
        "subprocess.run(['git','push','origin','other-branch'])\""
    )
    assert "解释器" in _deny(command, sub)


def test_list_args_denied(env):
    root, contract, sub, other = env
    command = (
        "python -c \"import subprocess; "
        "subprocess.run(['git','push','origin','other-branch'], shell=False)\""
    )
    assert "解释器" in _deny(command, sub)


def test_alias_push_denied(env):
    root, contract, sub, other = env
    assert "alias" in _deny("alias gp='git push origin other-branch'; gp", sub)


def test_importlib_push_denied(env):
    root, contract, sub, other = env
    command = (
        "python -c \"import importlib; "
        "importlib.import_module('os').system('git push origin other-branch')\""
    )
    assert "解释器" in _deny(command, sub)


def test_getattr_push_denied(env):
    root, contract, sub, other = env
    command = (
        "python -c \"getattr(__import__('os'),'system')"
        "('git push origin other-branch')\""
    )
    assert "解释器" in _deny(command, sub)


def test_concat_push_denied(env):
    root, contract, sub, other = env
    command = "python -c \"import os; os.system('git '+'push origin other-branch')\""
    assert "解释器" in _deny(command, sub)


def test_command_prefix_denied(env):
    root, contract, sub, other = env
    assert "不是当前分支" in _deny("command git push origin other-branch", sub)


def test_operator_push_denied(env):
    root, contract, sub, other = env
    assert "不是当前分支" in _deny("git push origin other-branch || true", sub)


def test_cd_push_denied(env):
    root, contract, sub, other = env
    reason = _deny("cd /tmp && git push origin other-branch", sub)
    assert "无法观察" in reason or "交付库" in reason or "拒绝" in reason


def test_substitution_push_denied(env):
    root, contract, sub, other = env
    assert "动态" in _deny("git push origin $(printf other-branch)", sub)


def test_absolute_git_push_denied(env):
    root, contract, sub, other = env
    assert "不是当前分支" in _deny("/usr/bin/git push origin other-branch", sub)


def test_cross_project_path_push_denied(env):
    root, contract, sub, other = env
    assert "交付库" in _deny("git -C ../other-project push origin other-branch", sub)


def test_cd_other_project_push_denied(env):
    root, contract, sub, other = env
    assert "交付库" in _deny("cd ../other-project && git push origin other-branch", sub)


def test_local_git_push_denied(env):
    root, contract, sub, other = env
    assert "不是当前分支" in _deny("./git push origin other-branch", sub)


# --- T005 返工 R1：launcher 选项（command -p / env -i / nohup -- / sudo -u） ---


def test_launcher_option_push_denied(env):
    root, contract, sub, other = env
    commands = (
        "command -p git push origin other-branch",
        "env -i /usr/bin/git push origin other-branch",
        "nohup -- git push origin other-branch",
        "sudo -u nobody git push origin other-branch",
    )
    for command in commands:
        assert "不是当前分支" in _deny(command, sub), command
    _allow("env FOO=bar git push origin main", sub)
    _allow("command -p git push origin main", sub)
    # command -v 只查询不执行，不应误伤
    _allow("command -v git", sub)


# --- T005 返工 R2：git -c / --config-env 注入与 GIT_CONFIG_* 环境 ---


def test_git_config_injection_denied(env):
    root, contract, sub, other = env
    commands = (
        "git -c 'alias.p=push origin other-branch' p",
        "git -c 'remote.origin.push=refs/heads/other-branch:refs/heads/other-branch'"
        " push origin",
        "git --config-env=alias.p=CFG p",
    )
    for command in commands:
        assert "不可证明配置" in _deny(command, sub), command
    for command in (
        "GIT_CONFIG_PARAMETERS=\"'alias.p=push origin other-branch'\" git push origin",
        "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.p git push origin",
        "GIT_CONFIG_VALUE_0='push origin other-branch' git push origin",
        # 跨段 export/赋值同样污染后续 push
        "export GIT_CONFIG_PARAMETERS='alias.p=push origin other-branch'; git push origin",
        "GIT_DIR=.git; git push origin main",
    ):
        reason = _deny(command, sub)
        assert "GIT_" in reason or "保守拒绝" in reason, command
    # 无关键不受影响
    _allow("git -c core.pager=cat push origin main", sub)


# --- T005 返工 R3：pushd/popd/builtin cd 目录跟踪 ---


def test_directory_stack_push_denied(env):
    root, contract, sub, other = env
    assert "只能在交付库" in _deny("pushd ../other-project && git push origin main", sub)
    assert "只能在交付库" in _deny(
        "builtin cd ../other-project && git push origin main", sub
    )
    assert "只能在交付库" in _deny("cd ../other-project && git push origin main", sub)
    reason = _deny("pushd /tmp && popd && git push origin main", sub)
    assert "无法证明" in reason
    # 可证明的 pushd 不应误伤
    _allow("pushd . && git push origin main", sub)


# --- T005 补充：子 shell/分组/函数/shell 关键字的 push ---


def test_shell_structure_push_denied(env):
    root, contract, sub, other = env
    commands = (
        "(git push origin other-branch)",
        "{ git push origin other-branch; }",
        "f(){ git push origin other-branch; }; f",
        "if true; then git push origin other-branch; fi",
    )
    for command in commands:
        assert "不是当前分支" in _deny(command, sub), command
    _allow("(git push origin main)", sub)


# --- T005 返工 R4：maintainer 授权后，可观察仓库仍只允许当前分支 ---


def test_authorized_maintainer_observable_repo_branch_denied(env, monkeypatch):
    root, contract, sub, other = env
    roles.authorize_external("git push", "返工 R4 测试授权", cwd=sub, tty=True)
    monkeypatch.setenv("MF_ROLE", "maintainer")
    assert "不是当前分支" in _deny("git push origin other-branch", sub)
    _allow("git push origin main", sub)


# --- T005 返工 R5：持久化 git config / alias / push-capable 子命令 ---


def test_persistent_git_config_dangerous_writes_denied(env):
    root, contract, sub, other = env
    commands = (
        "git config alias.p push",
        "git config alias.p 'push origin other-branch'",
        "git config --global alias.p 'push origin other-branch'",
        "git config --add alias.p 'push origin other-branch'",
        "git config --unset alias.p",
        "git config --remove-section alias",
        "git config remote.origin.push"
        " refs/heads/other-branch:refs/heads/other-branch",
        "git config include.path extra.cfg",
        "git config includeIf.gitdir:/tmp/.path extra.cfg",
        "git config url.ssh://example.invalid/.insteadOf https://example.invalid/",
        "git config branch.main.merge refs/heads/other-branch",
        "git config branch.main.remote other",
        "git config push.default matching",
        "git config push.followTags true",
        "git config --edit",
    )
    for command in commands:
        assert "git config" in _deny(command, sub), command


def test_git_config_read_only_and_safe_writes_allowed(env):
    root, contract, sub, other = env
    _allow("git config --get user.email", sub)
    _allow("git config --get alias.p", sub)
    _allow("git config --get-regexp alias", sub)
    _allow("git config --list", sub)
    _allow("git config -l", sub)
    _allow("git config remote.origin.push", sub)
    _allow("git config user.email dev@example.com", sub)
    _allow("git config --local user.name Dev", sub)


def test_persistent_alias_and_unknown_subcommand_denied(env):
    root, contract, sub, other = env
    _git(sub, "config", "alias.p", "push origin other-branch")
    assert "alias" in _deny("git p", sub)
    _git(sub, "config", "alias.status", "!git push origin other-branch")
    assert "alias" in _deny("git status", sub)
    _git(sub, "config", "alias.push", "push origin other-branch")
    assert "alias" in _deny("git push origin main", sub)
    assert "未知 git 子命令" in _deny("git frobnicate", sub)
    # GIT_CONFIG_* 也可给非 push 子命令注入 alias
    reason = _deny(
        "GIT_CONFIG_PARAMETERS='alias.status=!git push origin other-branch'"
        " git status",
        sub,
    )
    assert "GIT_" in reason or "保守拒绝" in reason


def test_persistent_push_config_denied(env):
    root, contract, sub, other = env
    _git(
        sub,
        "config",
        "remote.origin.push",
        "refs/heads/other-branch:refs/heads/other-branch",
    )
    assert "remote.origin.push" in _deny("git push origin", sub)
    assert "remote.origin.push" in _deny("git push", sub)
    # 显式 refspec 覆盖 remote.<name>.push，不应误伤。
    _allow("git push origin main", sub)
    _git(sub, "config", "--unset", "remote.origin.push")
    _git(sub, "config", "remote.origin.mirror", "true")
    assert "mirror" in _deny("git push origin", sub)
    _git(sub, "config", "--unset", "remote.origin.mirror")
    _git(sub, "config", "push.default", "matching")
    assert "push.default" in _deny("git push origin", sub)
    _git(sub, "config", "--unset", "push.default")
    _git(sub, "config", "push.followTags", "true")
    assert "followtags" in _deny("git push origin main", sub).lower()
    _git(sub, "config", "--unset", "push.followTags")
    _git(sub, "config", "remote.origin.receivepack", "git receive-pack")
    assert "receivepack" in _deny("git push origin main", sub)


def test_push_capable_and_unknown_subcommands_denied(env):
    root, contract, sub, other = env
    for command in (
        "git send-pack origin other-branch",
        "git receive-pack .",
        "git for-each-repo --config=alias.x push origin other-branch",
        "git submodule--helper foreach 'git push origin other-branch'",
        "git hook run pre-push",
    ):
        reason = _deny(command, sub)
        assert "推送" in reason or "未知 git 子命令" in reason, (command, reason)
    assert "未知 git 子命令" in _deny("git frobnicate", sub)
    # 非 `git config` 路径的持久化 push 改写
    assert "mirror" in _deny(
        "git remote add --mirror=push evil https://example.invalid/x.git", sub
    )
    assert "推送目标" in _deny(
        "git remote set-url --push origin https://example.invalid/x.git", sub
    )


def test_safe_git_subcommands_allowed(env):
    root, contract, sub, other = env
    for command in (
        "git status",
        "git log --oneline -1",
        "git diff --stat",
        "git rev-parse HEAD",
        "git branch --show-current",
        "git -C . status",
    ):
        _allow(command, sub)


# --- T005 返工 R6：declare/typeset -x GIT_* 跨段环境 ---


def test_declare_export_git_env_denied(env):
    root, contract, sub, other = env
    commands = (
        "declare -x GIT_DIR=.git; git push origin main",
        "declare -xg GIT_DIR=.git; git push origin main",
        "typeset -x GIT_DIR=.git; git push origin main",
        "readonly GIT_DIR=.git; git push origin main",
        "declare -- GIT_DIR=.git; git push origin main",
        "declare -x GIT_CONFIG_PARAMETERS; git push origin main",
        "builtin declare -x GIT_DIR=.git; git push origin main",
        "local -x GIT_DIR=.git; git push origin main",
        "declare -x $'GIT_DIR'=.git; git push origin main",
        "export $'GIT_DIR'=.git; git push origin main",
    )
    for command in commands:
        reason = _deny(command, sub)
        assert "GIT_" in reason or "保守拒绝" in reason, (command, reason)
    _allow("declare -x FOO=bar; git push origin main", sub)
    _allow("typeset -x FOO=bar", sub)
    _allow("readonly FOO=bar", sub)


# --- 正向允许：默认 / 当前分支 / HEAD（SPEC-R2-VERSION §S4.3.3） ---


def test_push_current_branch_allowed(env):
    root, contract, sub, other = env
    _allow("git push", sub)
    _allow("git push origin main", sub)
    _allow("git push origin HEAD", sub)
    _allow("git push -u origin main", sub)
    _allow("git push origin main:main", sub)
    _allow("git push origin HEAD:main", sub)
    _allow("git push --force-with-lease origin main", sub)
    _allow("git push --no-verify origin main", sub)


def test_push_unsafe_flags_denied(env):
    root, contract, sub, other = env
    assert "标签" in _deny("git push --follow-tags", sub)
    assert "标签" in _deny("git push --tags", sub)
    reason = _deny("git push --force-with-lease=other:abc origin main", sub)
    assert "force-with-lease" in reason


def test_push_mismatch_audited_in_read_log(env):
    root, contract, sub, other = env
    _deny("git push origin other-branch", sub)
    records = [
        json.loads(line)
        for line in (contract / "state" / "READ-LOG.ndjson")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    assert any(
        record.get("event") == "guard"
        and record.get("decision") == "deny"
        and "push" in str(record.get("reason"))
        for record in records
    )


# --- N6：release freeze 分支观察与 maintenance_branch 校验 ---


def _make_delivery(path, version):
    src = path / "src" / "meta_flow"
    src.mkdir(parents=True, exist_ok=True)
    (src / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    (path / "pyproject.toml").write_text(
        f'[project]\nname = "meta-flow"\nversion = "{version}"\n', encoding="utf-8"
    )
    (path / "delivery.yaml").write_text(
        yaml.safe_dump({"id": "meta-flow", "version": version}, sort_keys=False),
        encoding="utf-8",
    )
    (path / "RELEASE-NOTES.md").write_text(
        f"# 发布说明\n\n## {version}（测试发布）\n", encoding="utf-8"
    )
    _init_git_repo(path)
    return path


def _write_release_task(contract, *, status="accepted", release_version="1.2.0"):
    bundle = contract / "roadmap" / "R2" / "phases" / "P3" / "tasks" / "T900"
    bundle.mkdir(parents=True, exist_ok=True)
    data = {
        "id": "R2-P3-T900",
        "title": f"发布 {release_version}",
        "kind": "document",
        "status": status,
        "roadmap": "R2",
        "phase": "P3",
        "delivery": "meta-flow",
        "release_version": release_version,
        "acceptance": [{"id": "A1", "method": "artifact", "expect": "发布完成"}],
    }
    (bundle / "TASK.yaml").write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    return "R2-P3-T900"


def test_release_branch_mismatch_denied(env, tmp_path):
    root, contract, sub, other = env
    roadmap.plan(
        root,
        "R2",
        title="v1.2 发布列车",
        version_target="1.2.0",
        goal="R2 流程改造",
        activate=True,
    )
    current = state.read_current(contract)
    current.update(
        {"phase": "P5", "phase_status": "active", "maintenance_branch": "r2-maint"}
    )
    state.write_current(contract, current)
    _write_release_task(contract)
    delivery = _make_delivery(tmp_path / "delivery", "1.2.0")
    with pytest.raises(verify.VerifyError, match="不一致"):
        verify.release_freeze(
            root, version="1.2.0", task="R2-P3-T900", source_dir=delivery
        )
    assert any(
        event.get("event") == "release.branch.deny" for event in _ledger(contract)
    )
    _git(delivery, "checkout", "-b", "r2-maint")
    result = verify.release_freeze(
        root, version="1.2.0", task="R2-P3-T900", source_dir=delivery
    )
    assert result["branch"] == "r2-maint"


# --- N7：task create 拒绝外部 branch 字段 ---


def test_task_create_rejects_branch_input(env):
    root, contract, sub, other = env
    with pytest.raises(task.TaskError, match="branch"):
        task.create_task(
            root,
            "伪造分支",
            risk="low",
            acceptance=_acceptance(),
            from_data={"branch": "other"},
        )
    with pytest.raises(SystemExit):
        main(["task", "create", "--branch", "other", "--project-dir", str(root)])


# --- task start/rework 记录 branch/base_commit/branch_history ---


def test_task_start_records_branch_and_history(env):
    root, contract, sub, other = env
    result = task.create_task(
        root,
        "分支记录",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id = result["task"]
    started = task.start_task(sub, task_id)
    assert started["branch"] == "main"
    assert started["base_commit"] == _git(sub, "rev-parse", "HEAD").stdout.strip()
    assert started["branch_history"][-1]["branch"] == "main"

    task.reject_task(root, task_id, "补充证据")
    _git(sub, "checkout", "-b", "feature-x")
    restarted = task.start_task(sub, task_id)
    assert restarted["branch"] == "feature-x"
    assert len(restarted["branch_history"]) == 2
    assert restarted["branch_history"][-1]["branch"] == "feature-x"


def test_task_start_detached_head_records_null_branch(env):
    root, contract, sub, other = env
    result = task.create_task(
        root,
        "detached",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    _git(sub, "checkout", "--detach")
    started = task.start_task(sub, result["task"])
    assert started["branch"] is None
    assert started["base_commit"]
    assert any("detached" in item for item in started.get("branch_warnings") or [])


def _write_review_files(bundle, verdict="NEEDS_REWORK"):
    (bundle / "review.md").write_text(f"# review\nverdict: {verdict}\n", encoding="utf-8")
    (bundle / "review-handoff.md").write_text(
        "\n".join(
            [
                "# review handoff",
                "> verdict: NEEDS_REWORK",
                "> rework_scope: in-scope",
                "> rework_requires: none",
                "> rework_summary:",
                ">   reason: 未满足验收",
                ">   risk: 无法验收",
                ">   impact: 交付不完整",
                ">   expectation: 补充后复审",
                "",
                "## 必须整改项",
                "",
                "| ID | 文件/行 | 要求 | 验收方法 |",
                "|---|---|---|---|",
                "| R1 | src/app.py:1 | 整改 | pytest |",
            ]
        )
        + "\n",
        encoding="utf-8",
    )


def test_rework_records_branch_history(env):
    root, contract, sub, other = env
    result = task.create_task(
        root,
        "返工分支",
        risk="medium",
        review_mode="independent",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    task.start_task(sub, task_id)
    bundle = _task_bundle(contract, task_id)
    (bundle / "dev-record.md").write_text("# dev\n完成\n", encoding="utf-8")
    (bundle / "handoff.md").write_text("# handoff\n完成\n", encoding="utf-8")
    task.submit_task(sub, task_id)
    task.start_task(sub, review_id)
    _write_review_files(_task_bundle(contract, review_id))
    task.submit_task(sub, review_id)

    _git(sub, "checkout", "-b", "r2-maint")
    reworked = task.rework_task(sub, task_id)
    assert reworked["branch"] == "r2-maint"
    assert len(reworked["branch_history"]) == 2
    assert reworked["branch_history"][-1]["branch"] == "r2-maint"


# --- status/prompt/show/packet 显示 roadmap/version/branch 与不一致 warning ---


def test_prompt_show_packet_display_roadmap_version_branch(env):
    root, contract, sub, other = env
    result = task.create_task(
        root,
        "显示分支",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id = result["task"]
    task.start_task(sub, task_id)
    prompt = task.prompt_text(sub, task_id)
    assert "roadmap: R1" in prompt
    assert "version:" in prompt
    assert "branch: main" in prompt

    _, data = task.load_task(sub, task_id)
    summary = task.summary_text(data, contract)
    assert "roadmap/version/branch: R1" in summary
    assert "main" in summary
    packet = task.packet_text(sub, task_id)
    assert "- roadmap: R1 version:" in packet
    assert "branch: main" in packet


def test_branch_mismatch_warning_and_ledger(env):
    root, contract, sub, other = env
    result = task.create_task(
        root,
        "分支不一致",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id = result["task"]
    task.start_task(sub, task_id)
    path, data = task.load_task(sub, task_id)
    data["branch"] = "other-branch"
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    prompt = task.prompt_text(sub, task_id)
    assert "branch warning:" in prompt
    assert "不一致" in prompt
    assert any(
        event.get("event") == "task.branch.mismatch" for event in _ledger(contract)
    )


def test_status_reports_version_branch_and_push_rule(env, capsys):
    root, contract, sub, other = env
    capsys.readouterr()
    assert main(["status", "--path", str(root)]) == 0
    out = capsys.readouterr().out
    assert "roadmap/version:" in out
    assert "maintenance_branch=" in out
    assert "推送规则" in out

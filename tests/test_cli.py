"""CLI 冒烟测试。"""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest
import yaml

from meta_flow import roles, state, verify
from meta_flow.cli import main
from meta_flow.install import install_root
from meta_flow.task import (
    create_task,
    load_task,
    reject_task,
    rework_task,
    start_task,
    submit_task,
)
from meta_flow.workspace import workspace_add_project, workspace_init


def _prepare(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    project = tmp_path / "project"
    project.mkdir()
    return home, project


def test_cli_bootstrap_install_workspace(tmp_path, monkeypatch, capsys):
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    assert main(["install", "claude", "--project-dir", str(project), "--init-contract"]) == 0
    assert (project / "project-contract").is_dir()
    assert (
        main(
            [
                "workspace",
                "add-project",
                "--project-dir",
                str(project),
                "--name",
                "frontend",
                "--path",
                "frontend",
            ]
        )
        == 0
    )
    assert main(["doctor", "--path", str(project)]) == 0

    capsys.readouterr()
    assert main(["workspace", "status", "--project-dir", str(project), "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["project"]["id"] == "project"
    assert status["subprojects"][0]["id"] == "frontend"

    assert main(["role", "--path", str(project)]) == 0
    assert main(["role", "--path", str(project / "frontend")]) == 0


def test_cli_improve_smoke(tmp_path, monkeypatch, capsys):
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    assert main(["install", "claude", "--project-dir", str(project), "--init-contract"]) == 0
    assert main(["improve", "new", "--project-dir", str(project), "--title", "Add X"]) == 0

    capsys.readouterr()
    assert main(["improve", "list", "--project-dir", str(project), "--json"]) == 0
    items = json.loads(capsys.readouterr().out)
    assert items[0]["id"] == "MFP-0001"

    assert main(["improve", "validate", "--project-dir", str(project), "MFP-0001"]) == 1


def test_cli_task_smoke(tmp_path, monkeypatch, capsys):
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    assert main(["install", "claude", "--project-dir", str(project), "--init-contract"]) == 0
    assert (
        main(
            [
                "task",
                "create",
                "--project-dir",
                str(project),
                "--title",
                "文档修正",
                "--risk",
                "low",
                "--acceptance",
                "文档更新完成",
            ]
        )
        == 0
    )

    capsys.readouterr()
    assert main(["task", "list", "--project-dir", str(project), "--json"]) == 0
    items = json.loads(capsys.readouterr().out)
    assert items[0]["id"] == "R1-P1-T001"

    assert main(["task", "show", "--project-dir", str(project), "R1-P1-T001", "--packet"]) == 0
    assert "TASK PACKET" in capsys.readouterr().out
    assert main(["task", "prompt", "--project-dir", str(project), "R1-P1-T001"]) == 0
    assert "responsible_agent: worker" in capsys.readouterr().out


def test_cli_planning_quality_smoke(tmp_path, monkeypatch, capsys):
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    assert main(["install", "claude", "--project-dir", str(project), "--init-contract"]) == 0
    root = str(project)
    assert (
        main(
            [
                "req",
                "add",
                "--project-dir",
                root,
                "--title",
                "登录",
                "--acceptance",
                "成功登录",
            ]
        )
        == 0
    )
    assert main(["req", "trace", "--project-dir", root, "REQ-0001"]) == 0
    capsys.readouterr()
    assert main(["roadmap", "show", "--project-dir", root, "--json"]) == 0
    roadmap_data = json.loads(capsys.readouterr().out)
    assert roadmap_data["current"]["roadmap"] == "R1"

    assert (
        main(
            [
                "task",
                "create",
                "--project-dir",
                root,
                "--title",
                "实现登录",
                "--risk",
                "low",
                "--acceptance",
                "完成",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert main(["task", "plan", "--project-dir", root, "--json"]) == 0
    plan_data = json.loads(capsys.readouterr().out)
    assert plan_data["ready"][0]["id"] == "R1-P1-T001"
    assert main(["task", "graph", "--project-dir", root, "--json"]) == 0
    capsys.readouterr()

    assert main(["knowledge", "add", "--project-dir", root, "--kind", "term", "--text", "契约库"]) == 0
    capsys.readouterr()
    assert main(["knowledge", "list", "--project-dir", root, "--json"]) == 0
    items = json.loads(capsys.readouterr().out)
    assert items[0]["id"] == "TERM-001"

    assert (
        main(
            [
                "verify",
                "record",
                "--project-dir",
                root,
                "--layer",
                "implementation",
                "--scope",
                "登录",
                "--result",
                "PASS",
                "--requirement",
                "REQ-0001",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert main(["verify", "list", "--project-dir", root, "--json"]) == 0
    records = json.loads(capsys.readouterr().out)
    assert records[0]["id"] == "VR-0001"

    assert main(["bug", "add", "--project-dir", root, "--title", "登录报错", "--severity", "major"]) == 0
    capsys.readouterr()
    assert main(["bug", "list", "--project-dir", root, "--json"]) == 0
    bugs = json.loads(capsys.readouterr().out)
    assert bugs[0]["id"] == "BUG-0001"

    assert main(["archive", "list", "--project-dir", root, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert main(["log", "--project-dir", root, "--limit", "5", "--json"]) == 0
    logs = json.loads(capsys.readouterr().out)
    assert logs
    assert main(["doctor", "--path", root]) == 0


def test_cli_req_list_scopes_current_roadmap(tmp_path, monkeypatch, capsys):
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    assert main(["install", "claude", "--project-dir", str(project), "--init-contract"]) == 0
    root = str(project)
    assert main(["req", "add", "--project-dir", root, "--title", "当前", "--acceptance", "ok"]) == 0
    assert (
        main(
            [
                "req",
                "add",
                "--project-dir",
                root,
                "--title",
                "下一版",
                "--roadmap",
                "R2",
                "--acceptance",
                "ok",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert main(["req", "list", "--project-dir", root, "--json"]) == 0
    current = json.loads(capsys.readouterr().out)
    assert [item["id"] for item in current] == ["REQ-0001"]
    assert main(["req", "list", "--project-dir", root, "--all", "--json"]) == 0
    all_items = json.loads(capsys.readouterr().out)
    assert [item["id"] for item in all_items] == ["REQ-0001", "REQ-0002"]


def test_cli_install_status_uninstall(tmp_path, monkeypatch, capsys):
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["install", "claude", "--project-dir", str(project)]) == 0

    capsys.readouterr()
    assert main(["status", "--path", str(project), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["role"] == "manager"

    assert main(["uninstall", "claude", "--project-dir", str(project)]) == 0
    assert not (project / ".claude" / "agents" / "manager.md").exists()
    assert not (project / ".meta-flow" / "install.yaml").exists()


def test_cli_doctor_global(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    assert main(["doctor", "--global"]) == 0


def test_cli_doctor_global_reports_template_versions(tmp_path, monkeypatch, capsys):
    """T107/0145 A3：doctor --global 输出模板版本清单与滞后 warning（非 error）。"""
    home, _ = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    stale = home / "templates" / "standards" / "T107-STALE.md"
    stale.write_text("<!-- template_version: 0.0.1 -->\n", encoding="utf-8")
    capsys.readouterr()

    assert main(["doctor", "--global", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is True
    assert any("0.0.1" in warning for warning in data["warnings"])
    assert any(
        item["path"] == "templates/standards/T107-STALE.md"
        for item in data["template_versions"]
    )
    assert "templates/standards/T107-STALE.md" in data["template_version_stale"]


def test_cli_upgrade_dry_run_reports_managed_states(tmp_path, monkeypatch, capsys):
    """T107/0145 A2：upgrade --dry-run 首行给出三态计数，JSON 计划含 .new 路径。"""
    from meta_flow.install import upgrade_project

    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    install_root(project)
    upgrade_project(project, force=True)  # 稳定基线
    custom = project / ".claude" / "agents" / "reviewer.md"
    custom.write_text("本地定制 reviewer\n", encoding="utf-8")

    capsys.readouterr()
    assert main(["upgrade", "--project-dir", str(project), "--dry-run"]) == 0
    out = capsys.readouterr().out
    first, payload = out.split("\n", 1)
    assert "customized=1" in first
    plan = json.loads(payload)
    assert ".claude/agents/reviewer.md" in plan["managed_files"]["customized"]
    assert ".claude/agents/reviewer.md.new" in plan["managed_files"]["sidecars"]


def test_cli_doctor_process_flags_evidence_thresholds(
    tmp_path, monkeypatch, capsys
):
    """0143：doctor process 对活动任务原始日志超阈值返回非零并给出证据路径。"""
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    assert (
        main(["install", "claude", "--project-dir", str(project), "--init-contract"])
        == 0
    )
    contract = project / "project-contract"
    current = json.loads(
        (contract / "state" / "current.json").read_text(encoding="utf-8")
    )
    bundle = (
        contract
        / "roadmap"
        / current["roadmap"]
        / "phases"
        / current["phase"]
        / "tasks"
        / "T001"
    )
    (bundle / "evidence").mkdir(parents=True)
    (bundle / "TASK.yaml").write_text(
        "id: R1-P1-T001\nstatus: in_progress\nkind: implement\n",
        encoding="utf-8",
    )
    (bundle / "evidence" / "run.log").write_bytes(b"x" * (300 * 1024))
    capsys.readouterr()
    assert main(["doctor", "--path", str(project), "process"]) == 1
    out = capsys.readouterr().out
    assert "原始日志/运行产物超阈值" in out
    assert "run.log" in out


def test_ruff_config_does_not_exclude_evidence() -> None:
    """A4：ruff exclude 不兜底运行产物/证据目录（0143）。"""
    import tomllib

    project_root = __file__.rsplit("/tests/", 1)[0]
    with open(f"{project_root}/pyproject.toml", "rb") as handle:
        data = tomllib.load(handle)
    exclude = data["tool"]["ruff"].get("extend-exclude") or []
    assert all("evidence" not in str(item) for item in exclude), exclude


def test_cli_role_unbound(tmp_path, monkeypatch):
    _prepare(tmp_path, monkeypatch)
    assert main(["role", "--path", str(tmp_path / "empty")]) == 2


@pytest.mark.parametrize("agent", ["manager", "maintainer"])
def test_cli_workspace_init_bootstrap_without_mf_role(
    tmp_path, monkeypatch, capsys, agent
):
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    install_root(project, agent=agent)
    # 首次初始化时没有 workspace.yaml，且不依赖手工 MF_ROLE
    monkeypatch.delenv("MF_ROLE", raising=False)
    monkeypatch.chdir(project)
    capsys.readouterr()
    assert (
        main(
            [
                "workspace",
                "init",
                "--project-dir",
                ".",
                "--name",
                "Bootstrap App",
                "--roadmap",
                "R0",
                "--phase",
                "P4",
                "--version",
                "0.1.1",
            ]
        )
        == 0
    )
    contract = project / "bootstrap-app-contract"
    current = json.loads((contract / "state" / "current.json").read_text(encoding="utf-8"))
    assert (current["roadmap"], current["phase"], current["version"]) == ("R0", "P4", "0.1.1")
    assert main(["doctor", "--path", str(project)]) == 0

    capsys.readouterr()
    assert main(["status", "--path", str(project), "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["project"]["id"] == "bootstrap-app"
    assert status["contract"]["dir"] == str(contract)


def test_cli_explicit_role_overrides_directory_for_workspace(tmp_path, monkeypatch, capsys):
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    install_root(project)
    workspace_init(project, "Demo App")
    monkeypatch.chdir(project)
    monkeypatch.delenv("MF_ROLE", raising=False)
    capsys.readouterr()
    assert main(["workspace", "status", "--project-dir", ".", "--json"]) == 0

    # 显式 MF_ROLE=maintainer：maintainer root 可执行 workspace 命令（DP-ROLE-01）
    monkeypatch.setenv("MF_ROLE", "maintainer")
    assert main(["workspace", "status", "--project-dir", ".", "--json"]) == 0


def _acceptance():
    return [{"id": "A1", "method": "artifact", "expect": "完成"}]


def test_cli_worker_task_scope_requires_project_dir(tmp_path, monkeypatch, capsys):
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    install_root(project)
    workspace_init(project, "Demo")
    workspace_add_project(project, "alpha", "alpha")
    workspace_add_project(project, "beta", "beta")
    create_task(
        project, "alpha 任务", risk="low", delivery="alpha", acceptance=_acceptance()
    )
    create_task(
        project, "beta 任务", risk="low", delivery="beta", acceptance=_acceptance()
    )

    monkeypatch.chdir(project)
    monkeypatch.setenv("MF_ROLE", "worker")
    # 无交付根绑定且未提供 --project-dir：rc=3（MFP-0012 E1）
    assert main(["task", "list", "--json"]) == 3
    assert main(["task", "show", "R1-P1-T001", "--packet"]) == 3

    # 显式 --project-dir 绑定 alpha：只看到/操作 alpha 的任务（E2）
    capsys.readouterr()
    assert main(["task", "list", "--project-dir", "alpha", "--json"]) == 0
    items = json.loads(capsys.readouterr().out)
    assert [item["id"] for item in items] == ["R1-P1-T001"]
    assert main(["task", "show", "--project-dir", "alpha", "R1-P1-T001"]) == 0
    assert main(["task", "show", "--project-dir", "alpha", "R1-P1-T002"]) == 3


def test_cli_status_reports_context_boundary(tmp_path, monkeypatch, capsys):
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    install_root(project)
    workspace_init(project, "Demo")
    capsys.readouterr()
    assert main(["status", "--path", str(project)]) == 0
    out = capsys.readouterr().out
    assert "上下文: manager 预算 12 文件/131072B" in out
    assert "可读区:" in out
    assert "评审门:" in out
    assert "contract/tasks" not in out


def test_cli_status_lists_draft_manager_pending(tmp_path, monkeypatch, capsys):
    """A2/0044：mf status 显式列出 draft/待 manager 激活任务与激活提示。"""
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    install_root(project)
    workspace_init(project, "Demo")
    contract = project / "demo-contract"
    bundle = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T001"
    bundle.mkdir(parents=True)
    (bundle / "TASK.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "R1-P1-T001",
                "title": "待激活草稿",
                "kind": "implement",
                "status": "draft",
                "owner_role": "worker",
                "executor_role": "worker",
                "next_owner": "manager",
                "roadmap": "R1",
                "phase": "P1",
                "delivery": None,
                "allowed_paths": ["src/**"],
                "acceptance": [{"id": "A1", "method": "artifact", "expect": "完成"}],
            },
            sort_keys=False,
            allow_unicode=True,
        ),
        encoding="utf-8",
    )

    capsys.readouterr()
    assert main(["status", "--path", str(project)]) == 0
    out = capsys.readouterr().out
    assert "待 manager 激活" in out
    assert "R1-P1-T001" in out
    assert "mf task release" in out
    # next_action 不得误导为“规划下一任务”。
    assert "规划下一任务" not in out


def test_cli_workspace_attach_smoke(tmp_path, monkeypatch, capsys):
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    install_root(project)
    workspace_init(project, "Demo", roadmap="R0", phase="P4", version="1.0.0")
    (project / ".meta-flow" / "workspace.yaml").unlink()
    (project / "mf.workspace.yaml").unlink()

    capsys.readouterr()
    assert (
        main(
            [
                "workspace",
                "attach",
                "--project-dir",
                str(project),
                "--name",
                "Demo",
                "--contract-dir",
                "demo-contract",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "已接入契约库" in out
    assert "R0/P4 @ 1.0.0" in out
    assert main(["doctor", "--path", str(project)]) == 0


def test_cli_worker_context_show_expand_scoped(tmp_path, monkeypatch, capsys):
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    install_root(project)
    workspace_init(project, "Demo")
    workspace_add_project(project, "alpha", "alpha")
    create_task(
        project,
        "alpha 任务",
        risk="low",
        delivery="alpha",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    start_task(project / "alpha", "R1-P1-T001")
    contract = project / "demo-contract"
    bundle = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T001"
    (bundle / "evidence").mkdir(parents=True, exist_ok=True)
    large = bundle / "evidence" / "large.log"
    large.write_text("x" * (70 * 1024), encoding="utf-8")

    monkeypatch.chdir(project / "alpha")
    monkeypatch.setenv("MF_ROLE", "worker")
    capsys.readouterr()
    assert main(["context", "show"]) == 0
    assert "任务 bundle 文件" in capsys.readouterr().out
    assert (
        main(["context", "expand", str(large), "--reason", "packet_missing"]) == 0
    )
    assert "x" * 100 in capsys.readouterr().out

    # deny 区不放宽
    assert (
        main(
            ["context", "expand", "requirements/INDEX.md", "--reason", "packet_missing"]
        )
        != 0
    )


def test_cli_task_rework_and_manager_audit(tmp_path, monkeypatch, capsys):
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    install_root(project)
    workspace_init(project, "Demo")
    workspace_add_project(project, "alpha", "alpha")
    result = create_task(
        project,
        "alpha 返工",
        risk="medium",
        review_mode="independent",
        delivery="alpha",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    contract = project / "demo-contract"
    start_task(project, task_id)
    bundle = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T001"
    (bundle / "dev-record.md").write_text("# dev\n完成\n", encoding="utf-8")
    (bundle / "handoff.md").write_text("# handoff\n完成\n", encoding="utf-8")
    submit_task(project, task_id)
    start_task(project, review_id)
    review_bundle = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T002"
    (review_bundle / "review.md").write_text(
        "# review\nverdict: NEEDS_REWORK\n", encoding="utf-8"
    )
    (review_bundle / "review-handoff.md").write_text(
        "\n".join(
            [
                "# review handoff",
                "> verdict: NEEDS_REWORK",
                "> rework_scope: in-scope",
                "> rework_requires: none",
                "> rework_summary: {reason: 验收未满足, risk: 返工风险, "
                "impact: 交付不达标, expectation: 整改后达标}",
                "",
                "## 必须整改项",
                "",
                "| ID | 文件/行 | 要求 | 验收方法 |",
                "|---|---|---|---|",
                "| R1 | src/app.py:1 | 整改 | pytest |",
                "",
            ]
        ),
        encoding="utf-8",
    )
    submit_task(project, review_id)

    monkeypatch.chdir(project)
    monkeypatch.setenv("MF_ROLE", "manager")
    capsys.readouterr()
    assert main(["task", "accept", review_id, "--verdict", "NEEDS_REWORK"]) == 0
    out = capsys.readouterr().out
    assert "自动回流" in out
    assert f"mf task rework {task_id}" in out

    # rework 只允许 worker；manager 不得开始
    assert main(["task", "rework", task_id]) == 3

    monkeypatch.setenv("MF_ROLE", "worker")
    capsys.readouterr()
    assert main(["task", "rework", task_id, "--project-dir", "alpha"]) == 0
    out = capsys.readouterr().out
    assert "in_progress" in out
    assert "ledger task.rework 已记录" in out
    _, task = load_task(project, task_id)
    assert task["status"] == "in_progress"
    assert task["rework"]["review_task"] == review_id
    assert task["rework"]["lease"] == task["lease"]["expires_at"]


def test_cli_task_accept_while_rework_in_progress(tmp_path, monkeypatch, capsys):
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    install_root(project)
    workspace_init(project, "Demo")
    workspace_add_project(project, "alpha", "alpha")
    result = create_task(
        project,
        "alpha 先返工后接受",
        risk="medium",
        review_mode="independent",
        delivery="alpha",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    contract = project / "demo-contract"
    start_task(project, task_id)
    bundle = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T001"
    (bundle / "dev-record.md").write_text("# dev\n完成\n", encoding="utf-8")
    (bundle / "handoff.md").write_text("# handoff\n完成\n", encoding="utf-8")
    submit_task(project, task_id)
    start_task(project, review_id)
    review_bundle = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T002"
    (review_bundle / "review.md").write_text(
        "# review\nverdict: NEEDS_REWORK\n", encoding="utf-8"
    )
    (review_bundle / "review-handoff.md").write_text(
        "\n".join(
            [
                "# review handoff",
                "> verdict: NEEDS_REWORK",
                "> rework_scope: in-scope",
                "> rework_requires: none",
                "> rework_summary: {reason: 验收未满足, risk: 返工风险, "
                "impact: 交付不达标, expectation: 整改后达标}",
                "",
                "## 必须整改项",
                "",
                "| ID | 文件/行 | 要求 | 验收方法 |",
                "|---|---|---|---|",
                "| R1 | src/app.py:1 | 整改 | pytest |",
                "",
            ]
        ),
        encoding="utf-8",
    )
    submit_task(project, review_id)
    reject_task(project, task_id, "manager 先退回返工")

    monkeypatch.chdir(project)
    monkeypatch.setenv("MF_ROLE", "worker")
    capsys.readouterr()
    # U8：worker 对 rejected 执行 mf task rework 必须非零拒绝（fail-closed）
    assert main(["task", "rework", task_id, "--project-dir", "alpha"]) != 0
    _, rejected_task = load_task(project, task_id)
    assert rejected_task["status"] == "rejected"

    # U8：manager 显式裁决（manager_decision=True + reason）恢复返工
    monkeypatch.setenv("MF_ROLE", "manager")
    rework_task(project, task_id, manager_decision=True, reason="manager 裁决恢复返工")
    capsys.readouterr()
    assert main(["task", "accept", review_id, "--verdict", "NEEDS_REWORK"]) == 0
    out = capsys.readouterr().out
    assert "已在返工中" in out
    assert "未自动回流" not in out
    _, task = load_task(project, task_id)
    assert task["status"] == "in_progress"
    assert task["next_owner"] == "worker"
    assert task["lease"] is not None


def test_cli_task_start_recovers_legacy_stale_rework(tmp_path, monkeypatch, capsys):
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    install_root(project)
    workspace_init(project, "Demo")
    workspace_add_project(project, "alpha", "alpha")
    result = create_task(
        project,
        "alpha 旧卡",
        risk="medium",
        delivery="alpha",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id = result["task"]
    contract = project / "demo-contract"
    start_task(project, task_id)
    bundle = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T001"
    (bundle / "dev-record.md").write_text("# dev\n完成\n", encoding="utf-8")
    (bundle / "handoff.md").write_text("# handoff\n完成\n", encoding="utf-8")
    submit_task(project, task_id)

    task_yaml = bundle / "TASK.yaml"
    task_data = yaml.safe_load(task_yaml.read_text(encoding="utf-8"))
    task_data.update(
        {
            "status": "rejected",
            "review_verdict": "NEEDS_REWORK",
            "lease": None,
        }
    )
    task_yaml.write_text(
        yaml.safe_dump(task_data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )

    monkeypatch.chdir(project)
    monkeypatch.setenv("MF_ROLE", "worker")
    capsys.readouterr()
    assert main(["task", "start", task_id, "--project-dir", "alpha"]) == 0
    out = capsys.readouterr().out
    assert "in_progress" in out
    _, task = load_task(project, task_id)
    assert task["status"] == "in_progress"
    assert task["review_verdict"] is None


def test_cli_bootstrap_force_upgrade_force_preserve_contract(tmp_path, monkeypatch):
    """BUG-0015 CLI 端到端：bootstrap --force 与 upgrade --force 不覆盖 contract。"""
    home, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    assert (
        main(["install", "claude", "--project-dir", str(project), "--init-contract"])
        == 0
    )
    contract = project / "project-contract"
    custom_standard = "# 项目自定义标准\n\n保持不动。\n"
    custom_policy = "# 项目自定义策略\nschema: 1\ntiers:\n  hot:\n    - state/current.json\n"
    custom_improvements = "# 项目自定义改进包说明\n"
    (contract / "standards" / "CONTEXT.md").write_text(custom_standard, encoding="utf-8")
    (contract / "policies" / "CONTEXT-POLICY.yaml").write_text(custom_policy, encoding="utf-8")
    (contract / "improvements" / "README.md").write_text(custom_improvements, encoding="utf-8")
    phase_plan = contract / "roadmap" / "R1" / "phases" / "P1" / "PLAN.md"

    # 先做一次常规升级稳定 contract 状态，再提交基线，便于校验后无意外改动
    assert main(["upgrade", "--project-dir", str(project)]) == 0
    subprocess.run(["git", "-C", str(contract), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(contract),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "baseline",
        ],
        check=True,
        capture_output=True,
    )

    # bootstrap --force 只刷新全局模板库，不触碰 contract
    assert main(["bootstrap", "--force"]) == 0
    assert (contract / "standards" / "CONTEXT.md").read_text(encoding="utf-8") == custom_standard
    assert (contract / "policies" / "CONTEXT-POLICY.yaml").read_text(encoding="utf-8") == custom_policy
    assert (contract / "improvements" / "README.md").read_text(encoding="utf-8") == custom_improvements

    # 模拟全局安装镜像模板更新后执行 upgrade --force；当前受管位置是 agents/。
    # 单一规则源下，canonical 角色入口由 HostAdapter 生成，本地全局模板不再是
    # 权威入口；但用户自定义区、既有备份与既有 .new 必须保留。
    global_agent = home / "agents" / "manager.md"
    global_agent.parent.mkdir(parents=True, exist_ok=True)
    global_agent.write_text("# 全局 agent 模板更新\n", encoding="utf-8")
    from meta_flow.host_adapter import CURRENT_RULE_VERSION, ROLE_RULES

    mirror = project / ".claude" / "agents" / "manager.md"
    old_mirror = mirror.read_text(encoding="utf-8")
    assert "（升级保留此区域内容）" in old_mirror
    assert f"rule-version: {CURRENT_RULE_VERSION}" in old_mirror
    custom_user_text = "用户自定义内容：保留我。"
    old_mirror = old_mirror.replace("（升级保留此区域内容）", custom_user_text)
    old_mirror = old_mirror.replace(
        f"rule-version: {CURRENT_RULE_VERSION}", "rule-version: 1.3.8"
    )
    mirror.write_text(old_mirror, encoding="utf-8")
    existing_backup = mirror.with_suffix(mirror.suffix + ".bak")
    existing_backup.write_text("# 既有备份保留\n", encoding="utf-8")
    existing_sidecar = mirror.with_suffix(mirror.suffix + ".new")
    existing_sidecar.write_text("# 既有新模板副本保留\n", encoding="utf-8")

    assert main(["upgrade", "--project-dir", str(project), "--force"]) == 0

    # contract 自定义内容保持不变，git status 无非预期改动
    assert (contract / "standards" / "CONTEXT.md").read_text(encoding="utf-8") == custom_standard
    assert (contract / "policies" / "CONTEXT-POLICY.yaml").read_text(encoding="utf-8") == custom_policy
    assert (contract / "improvements" / "README.md").read_text(encoding="utf-8") == custom_improvements
    assert phase_plan.is_file()
    status = subprocess.run(
        ["git", "-C", str(contract), "status", "--porcelain"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert status == ""

    # 安装镜像更新为 HostAdapter 同源规则，不采用本地全局旧模板；
    # 用户区保留，既有 .bak/.new 保留，新备份使用下一空闲后缀。
    mirrored = mirror.read_text(encoding="utf-8")
    assert mirrored != "# 全局 agent 模板更新\n"
    assert ROLE_RULES["manager"]["G"] in mirrored
    for rule_id in ("M1", "M2", "M3", "M4"):
        assert ROLE_RULES["manager"][rule_id] in mirrored
    assert f"rule-version: {CURRENT_RULE_VERSION}" in mirrored
    assert mirrored.count(custom_user_text) == 1
    assert global_agent.read_text(encoding="utf-8") == "# 全局 agent 模板更新\n"
    assert existing_backup.read_text(encoding="utf-8") == "# 既有备份保留\n"
    new_backup = mirror.with_suffix(mirror.suffix + ".bak.1")
    assert new_backup.read_text(encoding="utf-8") == old_mirror
    assert existing_sidecar.read_text(encoding="utf-8") == "# 既有新模板副本保留\n"


def test_cli_local_mfp_channel_and_guard_log_query(tmp_path, monkeypatch, capsys):
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    install_root(project)
    workspace_init(project, "Demo")
    workspace_add_project(project, "alpha", "alpha")

    monkeypatch.chdir(project / "alpha")
    monkeypatch.setenv("MF_ROLE", "worker")
    capsys.readouterr()
    assert main(["improve", "new", "--local", "--title", "本地改进"]) == 0
    mfp = project / "alpha" / ".meta-flow" / "improvements" / "MFP-demo-0001.yaml"
    assert mfp.is_file()
    log = project / "demo-contract" / "state" / "READ-LOG.ndjson"
    assert "mf improve new --local" in log.read_text(encoding="utf-8")

    # manager 可查询 guard 审计（tool/decision/task）
    monkeypatch.chdir(project)
    monkeypatch.setenv("MF_ROLE", "manager")
    capsys.readouterr()
    assert main(["context", "log", "--project-dir", str(project), "--json"]) == 0
    records = json.loads(capsys.readouterr().out)
    assert any(item.get("tool") == "mf improve new --local" for item in records)


def test_cli_task_review_rework_prompt_and_state(tmp_path, monkeypatch, capsys):
    """T019 关键链路：review prompt 下一环节、NEEDS_REWORK 自动回流与 rework state。"""
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    install_root(project)
    workspace_init(project, "Demo")
    workspace_add_project(project, "alpha", "alpha")
    result = create_task(
        project,
        "alpha 任务",
        risk="medium",
        review_mode="independent",
        delivery="alpha",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
    )
    task_id, review_id = result["task"], result["review_task"]
    contract = project / "demo-contract"
    start_task(project, task_id)
    bundle = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T001"
    (bundle / "dev-record.md").write_text("# dev\n完成\n", encoding="utf-8")
    (bundle / "handoff.md").write_text("# handoff\n完成\n", encoding="utf-8")
    submit_task(project, task_id)
    start_task(project, review_id)

    # review in_progress：prompt 明确 reviewer 职责与 rework_scope 声明
    capsys.readouterr()
    assert main(["task", "prompt", "--project-dir", str(project), review_id]) == 0
    out = capsys.readouterr().out
    assert "kind: review" in out
    assert "status: in_progress" in out
    assert "responsible_agent: worker" in out
    assert "review-handoff.md" in out
    assert "rework_scope: in-scope|out-of-scope|disputed" in out

    # review 在评审中：实现任务的 prompt 指向关联 review 任务（下一环节明确）
    capsys.readouterr()
    assert main(["task", "prompt", "--project-dir", str(project), task_id]) == 0
    out = capsys.readouterr().out
    assert f"review_task: {review_id}" in out
    assert "kind: review" in out

    review_bundle = contract / "roadmap" / "R1" / "phases" / "P1" / "tasks" / "T002"
    (review_bundle / "review.md").write_text(
        "# review\nverdict: NEEDS_REWORK\n", encoding="utf-8"
    )
    (review_bundle / "review-handoff.md").write_text(
        "\n".join(
            [
                "# review handoff",
                "> verdict: NEEDS_REWORK",
                "> rework_scope: in-scope",
                "> rework_requires: none",
                "> rework_summary: {reason: 验收未满足, risk: 返工风险, "
                "impact: 交付不达标, expectation: 整改后达标}",
                "",
                "## 必须整改项",
                "",
                "| ID | 文件/行 | 要求 | 验收方法 |",
                "|---|---|---|---|",
                "| R1 | src/app.py:1 | 整改 | pytest |",
                "",
            ]
        ),
        encoding="utf-8",
    )
    submit_task(project, review_id)

    # review submitted：prompt 指向 manager 验收，不留在空泛“等待处理”
    capsys.readouterr()
    assert main(["task", "prompt", "--project-dir", str(project), review_id]) == 0
    out = capsys.readouterr().out
    assert "responsible_agent: manager" in out
    assert "status: submitted" in out
    assert f"mf task accept {review_id}" in out

    # 评审已提交后：NEEDS_REWORK 在 submit 时自动回流，实现任务 prompt 直接指向返工
    capsys.readouterr()
    assert main(["task", "prompt", "--project-dir", str(project), task_id]) == 0
    out = capsys.readouterr().out
    assert "status: rework" in out
    assert "next_owner: worker" in out
    assert f"mf task rework {task_id}" in out

    monkeypatch.setenv("MF_ROLE", "manager")
    capsys.readouterr()
    assert (
        main(
            [
                "task",
                "accept",
                "--project-dir",
                str(project),
                review_id,
                "--verdict",
                "NEEDS_REWORK",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "已自动回流" in out
    assert f"mf task rework {task_id}" in out

    # 重开后的 task prompt：next_owner=worker，明确只能用 mf task rework 开始
    capsys.readouterr()
    assert main(["task", "prompt", "--project-dir", str(project), task_id]) == 0
    out = capsys.readouterr().out
    assert "status: rework" in out
    assert "next_owner: worker" in out
    assert f"mf task rework {task_id}" in out
    assert "task.rework" in out

    _, task = load_task(project, task_id)
    assert task["status"] == "rework"
    assert task["next_owner"] == "worker"
    assert task["lease"] is None
    assert task["rework"]["review_task"] == review_id
    assert "lease" in task["rework"]

    # worker 通过 mf task rework 开始后进入 in_progress
    monkeypatch.setenv("MF_ROLE", "worker")
    capsys.readouterr()
    assert main(["task", "rework", task_id, "--project-dir", str(project / "alpha")]) == 0
    out = capsys.readouterr().out
    assert "in_progress" in out
    assert "ledger task.rework 已记录" in out
    _, task = load_task(project, task_id)
    assert task["status"] == "in_progress"
    assert task["lease"] is not None
    assert task["rework"]["lease"] == task["lease"]["expires_at"]


def test_cli_release_freeze_stage_policy(tmp_path, monkeypatch, capsys):
    """A2 CLI 证据：P1 禁止冻结；P4 active 修复可冻结（BUG-0016）。"""
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    assert (
        main(["install", "claude", "--project-dir", str(project), "--init-contract"])
        == 0
    )
    contract = project / "project-contract"

    # P1 active：拒绝并提示阶段门；--force 也不能绕过
    capsys.readouterr()
    assert (
        main(
            [
                "release",
                "freeze",
                "--project-dir",
                str(project),
                "--version",
                "1.0.0",
                "--force",
                "--reason",
                "尝试绕过",
                "--approved-by",
                "user",
            ]
        )
        == 1
    )
    err = capsys.readouterr().err
    assert "P1" in err
    assert "不允许冻结发布" in err

    # P4 active：修复/补丁随时可冻结
    current = state.read_current(contract)
    current.update({"phase": "P4", "phase_status": "active"})
    state.write_current(contract, current)
    capsys.readouterr()
    assert (
        main(
            [
                "release",
                "freeze",
                "--project-dir",
                str(project),
                "--version",
                "1.0.1",
                "--note",
                "P4 patch",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "已冻结: 1.0.1" in out
    assert "阶段: P4/active" in out
    assert (contract / "release" / "RELEASE-1.0.1.yaml").is_file()


def test_cli_version_flag_matches_source_constant(capsys):
    """MFP-0028：mf --version 输出来自源码版本常量，不得停留旧版本。"""
    import meta_flow

    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"mf {meta_flow.__version__}"


def test_cli_release_check_detects_drift(tmp_path, monkeypatch, capsys):
    """A2 CLI 证据：release check 一致时 0，源码版本漂移时非零并指出字段。"""
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    assert main(["install", "claude", "--project-dir", str(project), "--init-contract"]) == 0
    contract = project / "project-contract"
    current = state.read_current(contract)
    current.update({"phase": "P4", "phase_status": "active"})
    state.write_current(contract, current)

    delivery = tmp_path / "delivery"
    (delivery / "src" / "meta_flow").mkdir(parents=True)
    source = delivery / "src" / "meta_flow" / "__init__.py"
    source.write_text('__version__ = "1.0.1"\n', encoding="utf-8")
    (delivery / "pyproject.toml").write_text(
        '[project]\nname = "meta-flow"\nversion = "1.0.1"\n', encoding="utf-8"
    )
    (delivery / "delivery.yaml").write_text("id: meta-flow\nversion: '1.0.1'\n", encoding="utf-8")
    (delivery / "RELEASE-NOTES.md").write_text(
        "# 发布说明\n\n## 1.0.1（测试）\n", encoding="utf-8"
    )
    for command in (
        ["git", "init", "-b", "main", str(delivery)],
        ["git", "-C", str(delivery), "config", "user.email", "test@example.com"],
        ["git", "-C", str(delivery), "config", "user.name", "Test"],
        ["git", "-C", str(delivery), "add", "-A"],
        ["git", "-C", str(delivery), "commit", "-m", "release"],
        ["git", "-C", str(delivery), "tag", "-a", "v1.0.1", "-m", "Release 1.0.1"],
    ):
        subprocess.run(command, check=True, capture_output=True)

    capsys.readouterr()
    assert (
        main(
            [
                "release",
                "freeze",
                "--project-dir",
                str(project),
                "--version",
                "1.0.1",
                "--source-dir",
                str(delivery),
            ]
        )
        == 0
    )
    for action in ("release", "git push", "git tag"):
        roles.authorize_external(action, "CLI release check 测试", cwd=project, tty=True)
    # MFP-0126 R2 API 对照：默认/显式 False 无 preflight 记录可通过；
    # require_preflight=True 失败（CLI 默认 True；API 默认 False 属内部语义）。
    assert (
        verify.release_check(project, version="1.0.1", source_dir=delivery)["ok"]
        is True
    )
    assert (
        verify.release_check(
            project, version="1.0.1", source_dir=delivery, require_preflight=True
        )["ok"]
        is False
    )
    monkeypatch.setenv("MF_ROLE", "maintainer")
    capsys.readouterr()
    assert (
        main(
            [
                "release",
                "preflight",
                "--project-dir",
                str(project),
                "--version",
                "1.0.1",
                "--source-dir",
                str(delivery),
                "--json",
            ]
        )
        == 0
    )
    preflight = json.loads(capsys.readouterr().out)
    assert preflight["ok"] is True, preflight["errors"]

    # R4：非 JSON 成功输出只列检查项，不对通过项打印“修复/修复顺序”。
    capsys.readouterr()
    assert (
        main(
            [
                "release",
                "preflight",
                "--project-dir",
                str(project),
                "--version",
                "1.0.1",
                "--source-dir",
                str(delivery),
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "修复:" not in out
    assert "修复顺序:" not in out
    monkeypatch.delenv("MF_ROLE", raising=False)

    capsys.readouterr()
    assert (
        main(
            [
                "release",
                "check",
                "--project-dir",
                str(project),
                "--version",
                "1.0.1",
                "--source-dir",
                str(delivery),
                "--json",
            ]
        )
        == 0
    )
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is True, data["errors"]

    # MFP-0028 复发场景：源码版本常量仍是 0.1.1
    source.write_text('__version__ = "0.1.1"\n', encoding="utf-8")
    capsys.readouterr()
    assert (
        main(
            [
                "release",
                "check",
                "--project-dir",
                str(project),
                "--version",
                "1.0.1",
                "--source-dir",
                str(delivery),
            ]
        )
        == 1
    )
    err = capsys.readouterr().err
    assert "source_version" in err


def test_cli_release_preflight_reset(tmp_path, monkeypatch, capsys):
    """MFP-0126 R3：CLI --reset 删除失败记录并写 ledger；通过记录拒绝。"""
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    assert main(["install", "claude", "--project-dir", str(project), "--init-contract"]) == 0
    contract = project / "project-contract"
    record = project / ".meta-flow" / "release-preflight" / "1.0.1.yaml"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(
        yaml.safe_dump(
            {"schema": 1, "version": "1.0.1", "ok": False, "errors": ["测试失败"]},
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    capsys.readouterr()
    assert (
        main(
            [
                "release",
                "preflight",
                "--project-dir",
                str(project),
                "--version",
                "1.0.1",
                "--reset",
                "--reason",
                "CLI 恢复测试",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "已重置" in out
    assert "清单与 tag 未改变" in out
    assert not record.exists()
    ledger = (contract / "state" / "ledger.ndjson").read_text(encoding="utf-8")
    assert "release.preflight.reset" in ledger
    assert "CLI 恢复测试" in ledger

    # 通过状态记录不允许 reset。
    record.write_text(
        yaml.safe_dump(
            {"schema": 1, "version": "1.0.1", "ok": True}, sort_keys=False
        ),
        encoding="utf-8",
    )
    capsys.readouterr()
    assert (
        main(
            [
                "release",
                "preflight",
                "--project-dir",
                str(project),
                "--version",
                "1.0.1",
                "--reset",
                "--reason",
                "不应删除",
            ]
        )
        == 1
    )
    assert "通过状态" in capsys.readouterr().err
    assert record.is_file()


def _manager_verify_task(project, monkeypatch):
    """manager 可执行的 verify 任务（CLI check 只读/受控执行通道）。"""
    monkeypatch.chdir(project)
    monkeypatch.setenv("MF_ROLE", "manager")
    chain = "pytest -q tests/test_cli_chain.py && pytest -q tests/test_cli_other.py"
    result = create_task(
        project,
        "CLI 受控执行",
        kind="verify",
        risk="low",
        owner_role="manager",
        executor_role="manager",
        owner_confirmed_by="test",
        allowed_paths=["tests/**", "evidence/**"],
        acceptance=[{"id": "A1", "method": "automated", "command": chain}],
        verify=chain,
    )
    task_id = result["task"]
    start_task(project, task_id)
    return task_id


def test_cli_task_check_robust_no_traceback(tmp_path, monkeypatch, capsys):
    """A4/0137：CLI check 对 -k 表达式/acceptance 链/非白名单命令不 traceback。"""
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    assert main(["install", "claude", "--project-dir", str(project), "--init-contract"]) == 0
    task_id = _manager_verify_task(project, monkeypatch)

    # acceptance 链第一段：允许执行（临时项目无测试返回非 0），不 traceback。
    capsys.readouterr()
    code = main(
        [
            "task",
            "check",
            task_id,
            "--project-dir",
            str(project),
            "--",
            "pytest",
            "-q",
            "tests/test_cli_chain.py",
        ]
    )
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert "check: exit=" in captured.out
    assert code != 0

    # 非法 -k 表达式：pytest 自身报错并落证据，CLI 不 traceback。
    capsys.readouterr()
    main(
        [
            "task",
            "check",
            task_id,
            "--project-dir",
            str(project),
            "--",
            "pytest",
            "-q",
            "-k",
            "a and (b",
        ]
    )
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert "check: exit=" in captured.out

    # 非白名单命令：明确错误、退出码 3、无 traceback。
    capsys.readouterr()
    code = main(
        [
            "task",
            "check",
            task_id,
            "--project-dir",
            str(project),
            "--",
            "rm",
            "-rf",
            "src",
        ]
    )
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert "错误:" in captured.err
    assert code == 3


def test_cli_task_check_docs_readonly_segment(tmp_path, monkeypatch, capsys):
    """A4/0137：docs 只读段可经 task check 执行；非只读 mf 子命令拒绝。"""
    if shutil.which("mf") is None:
        pytest.skip("mf 未安装，跳过只读段子进程检查")
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    assert main(["install", "claude", "--project-dir", str(project), "--init-contract"]) == 0
    contract = project / "project-contract"
    task_id = _manager_verify_task(project, monkeypatch)

    capsys.readouterr()
    code = main(
        [
            "task",
            "check",
            task_id,
            "--project-dir",
            str(project),
            "--",
            "mf",
            "docs",
            "check",
            "--project-dir",
            str(contract),
        ]
    )
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert code in {0, 1}

    capsys.readouterr()
    code = main(
        [
            "task",
            "check",
            task_id,
            "--project-dir",
            str(project),
            "--",
            "mf",
            "task",
            "submit",
            "R1-P1-T999",
        ]
    )
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    assert "错误:" in captured.err
    assert code == 3


def test_cli_docs_doctor_readonly_segment_no_traceback(tmp_path, monkeypatch, capsys):
    """A4/0137：docs/doctor 只读段异常也转明确错误，不向用户抛 traceback。"""
    _, project = _prepare(tmp_path, monkeypatch)
    monkeypatch.chdir(project)
    assert main(["bootstrap"]) == 0
    assert main(["install", "claude", "--project-dir", str(project), "--init-contract"]) == 0
    missing = project / "missing-contract"
    for argv in (
        ["docs", "check", "--project-dir", str(missing)],
        ["doctor", "docs", "--path", str(missing)],
    ):
        capsys.readouterr()
        code = main(argv)
        captured = capsys.readouterr()
        assert "Traceback" not in captured.err + captured.out
        assert code != 0


def test_cli_dev_improve_migrate_inbox(tmp_path, monkeypatch, capsys):
    """A2/0147：mf dev improve migrate-inbox dry-run/apply（maintainer 授权门）。"""
    home, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    inbox = home / "improvements" / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    (inbox / "MFP-demo-0001.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "MFP-demo-0001",
                "title": "历史平铺",
                "source": {
                    "project": "demo",
                    "role": "worker",
                    "mf_version": "1.3.6",
                },
                "problem": "p",
                "context": {},
                "acceptance": [{"id": "A1", "method": "artifact", "expect": "ok"}],
                "testing_plan": "pytest",
                "privacy": {"sanitized": True, "removed": []},
            },
            sort_keys=False,
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(project)
    monkeypatch.setenv("MF_ROLE", "maintainer")

    capsys.readouterr()
    assert main(["dev", "improve", "migrate-inbox", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["apply"] is False
    assert (inbox / "MFP-demo-0001.yaml").is_file()

    assert (
        main(
            [
                "dev",
                "improve",
                "migrate-inbox",
                "--apply",
                "--authorized-by",
                "user",
                "--reason",
                "cli 迁移",
                "--json",
            ]
        )
        == 0
    )
    applied = json.loads(capsys.readouterr().out)
    assert applied["apply"] is True
    assert (inbox / "demo" / "MFP-demo-0001.yaml").is_file()
    assert not (inbox / "MFP-demo-0001.yaml").exists()


def test_cli_dev_improve_migrate_inbox_requires_authorization(
    tmp_path, monkeypatch, capsys
):
    """A2/N4：migrate-inbox --apply 缺授权 → 非零退出，不移动文件。"""
    home, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    inbox = home / "improvements" / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    legacy = inbox / "MFP-demo-0001.yaml"
    legacy.write_text(
        "id: MFP-demo-0001\nsource:\n  project: demo\n", encoding="utf-8"
    )
    monkeypatch.chdir(project)
    monkeypatch.setenv("MF_ROLE", "maintainer")

    capsys.readouterr()
    assert main(["dev", "improve", "migrate-inbox", "--apply"]) != 0
    assert legacy.is_file()
    assert not (inbox / "demo" / "MFP-demo-0001.yaml").exists()


def test_cli_dev_improve_migrate_shards(tmp_path, monkeypatch, capsys):
    """A2/0147：mf dev improve migrate-shards dry-run/apply（maintainer 授权门）。"""
    home, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    source = tmp_path / "source"
    source.mkdir()
    (source / "pyproject.toml").write_text("[project]\nname='meta-flow'\n", encoding="utf-8")
    shard = source / "improvements" / "inbox" / "demo" / "MFP-demo-0001.yaml"
    shard.parent.mkdir(parents=True)
    shard.write_text(
        yaml.safe_dump(
            {
                "id": "MFP-demo-0001",
                "title": "shard",
                "source": {"project": "demo", "role": "worker", "mf_version": "1.3.6"},
                "problem": "p",
                "context": {},
                "acceptance": [{"id": "A1", "method": "artifact", "expect": "ok"}],
                "testing_plan": "pytest",
                "privacy": {"sanitized": True, "removed": []},
            },
            sort_keys=False,
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(project)
    monkeypatch.setenv("MF_ROLE", "maintainer")

    capsys.readouterr()
    assert main(["dev", "improve", "migrate-shards", "--source", str(source), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["apply"] is False
    assert shard.is_file()

    assert (
        main(
            [
                "dev",
                "improve",
                "migrate-shards",
                "--source",
                str(source),
                "--apply",
                "--authorized-by",
                "user",
                "--reason",
                "cli 扁平化",
                "--json",
            ]
        )
        == 0
    )
    applied = json.loads(capsys.readouterr().out)
    assert applied["apply"] is True
    assert (source / "improvements" / "inbox" / "MFP-demo-0001.yaml").is_file()
    assert not shard.exists()


def test_cli_dev_improve_archive_reports_shard_warnings(tmp_path, monkeypatch, capsys):
    """N1：archive CLI 输出 inbox shard 未归类警告（--json 同样可见）。"""
    home, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    pid = "demo"
    data = {
        "id": "MFP-demo-0001",
        "title": "cli archive 警告",
        "priority": "should",
        "category": "feature",
        "source": {"project": pid, "role": "worker", "mf_version": "1.3.6"},
        "problem": "p",
        "context": {
            "reproduction": ["r"],
            "expected": "e",
            "actual": "a",
            "evidence": ["ev"],
            "affected": ["x"],
        },
        "acceptance": [{"id": "A1", "method": "artifact", "expect": "ok"}],
        "testing_plan": "pytest",
        "privacy": {"sanitized": True, "removed": []},
    }
    inbox = home / "improvements" / "inbox" / pid
    inbox.mkdir(parents=True)
    (inbox / "MFP-demo-0001.yaml").write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    # 未归类 shard 副本：archive 只警告/报告，不迁移、不改写。
    source = tmp_path / "source"
    source.mkdir()
    (source / "pyproject.toml").write_text("[project]\nname='meta-flow'\n", encoding="utf-8")
    shard = source / "improvements" / "inbox" / pid / "MFP-demo-0001.yaml"
    shard.parent.mkdir(parents=True)
    shard.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )

    monkeypatch.chdir(project)
    monkeypatch.setenv("MF_ROLE", "maintainer")
    capsys.readouterr()
    assert (
        main(
            [
                "dev",
                "improve",
                "archive",
                f"{pid}/MFP-demo-0001",
                "--source",
                str(source),
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "警告" in out
    assert str(shard) in out
    assert (source / "improvements" / "archive" / "MFP-demo-0001.yaml").is_file()
    assert shard.is_file(), "archive 只报告 shard，不迁移/删除"

    capsys.readouterr()
    assert (
        main(
            [
                "dev",
                "improve",
                "archive",
                f"{pid}/MFP-demo-0001",
                "--source",
                str(source),
                "--json",
            ]
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report["inbox_shard_warnings"] == [str(shard)]


def test_cli_archive_move_dry_run_apply_and_authorization(
    tmp_path, monkeypatch, capsys
):
    """A1/A3：archive move 默认 dry-run；AI 自授权拒绝；用户授权后迁移+ledger。"""
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    assert (
        main(["install", "claude", "--project-dir", str(project), "--init-contract"])
        == 0
    )
    contract = project / "project-contract"
    sample = contract / "archive" / "R1" / "sample.md"
    sample.parent.mkdir(parents=True, exist_ok=True)
    sample.write_text("# sample\n", encoding="utf-8")
    target = contract / "archive" / "R1" / "legacy" / "sample.md"

    monkeypatch.chdir(project)
    monkeypatch.setenv("MF_ROLE", "manager")
    capsys.readouterr()
    assert (
        main(
            [
                "archive",
                "move",
                "R1",
                "--source",
                "sample.md",
                "--to",
                "legacy/sample.md",
                "--json",
            ]
        )
        == 0
    )
    data = json.loads(capsys.readouterr().out)
    assert data["apply"] is False
    assert sample.is_file() and not target.exists()
    ledger = (contract / "state" / "ledger.ndjson").read_text(encoding="utf-8")
    assert "archive.move.dry_run" in ledger

    # AI 不得自授权：角色词授权人拒绝（fail-closed），文件未移动。
    capsys.readouterr()
    assert (
        main(
            [
                "archive",
                "move",
                "R1",
                "--source",
                "sample.md",
                "--to",
                "legacy/sample.md",
                "--apply",
                "--authorized-by",
                "AI",
                "--reason",
                "自动迁移",
            ]
        )
        == 3
    )
    assert "真实用户确认" in capsys.readouterr().err
    assert sample.is_file() and not target.exists()
    assert "archive.move.denied" in (
        contract / "state" / "ledger.ndjson"
    ).read_text(encoding="utf-8")

    # 真实用户确认后 apply：只迁移 1 个示例，原文不变，写 ledger。
    capsys.readouterr()
    assert (
        main(
            [
                "archive",
                "move",
                "R1",
                "--source",
                "sample.md",
                "--to",
                "legacy/sample.md",
                "--apply",
                "--authorized-by",
                "user",
                "--reason",
                "0036 示例迁移",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "已迁移" in out
    assert "archive.move.applied" in out
    assert target.read_text(encoding="utf-8") == "# sample\n"
    assert not sample.exists()
    ledger = (contract / "state" / "ledger.ndjson").read_text(encoding="utf-8")
    assert "archive.move.applied" in ledger
    assert "0036 示例迁移" in ledger


def test_cli_archive_move_denies_worker_and_designer(
    tmp_path, monkeypatch, capsys
):
    """A3/N2：worker/designer CLI 越界调用 archive move 一律拒绝。"""
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    assert (
        main(["install", "claude", "--project-dir", str(project), "--init-contract"])
        == 0
    )
    contract = project / "project-contract"
    sample = contract / "archive" / "R1" / "sample.md"
    sample.parent.mkdir(parents=True, exist_ok=True)
    sample.write_text("# sample\n", encoding="utf-8")

    # worker：从子项目目录运行，archive move 角色门拒绝。
    assert (
        main(
            [
                "workspace",
                "add-project",
                "--project-dir",
                str(project),
                "--name",
                "frontend",
                "--path",
                "frontend",
            ]
        )
        == 0
    )
    monkeypatch.chdir(project / "frontend")
    monkeypatch.setenv("MF_ROLE", "worker")
    capsys.readouterr()
    assert (
        main(
            [
                "archive",
                "move",
                "R1",
                "--source",
                "sample.md",
                "--to",
                "moved.md",
                "--apply",
                "--authorized-by",
                "user",
                "--reason",
                "x",
            ]
        )
        == 3
    )
    assert "只允许 manager" in capsys.readouterr().err
    assert sample.is_file()

    # designer：安装到 contract 后从 contract 运行，同样拒绝。
    monkeypatch.delenv("MF_ROLE", raising=False)
    monkeypatch.chdir(project)
    assert (
        main(
            [
                "install",
                "designer",
                "--project-dir",
                str(contract),
                "--workspace-root",
                str(project),
            ]
        )
        == 0
    )
    monkeypatch.chdir(contract)
    monkeypatch.delenv("MF_ROLE", raising=False)
    capsys.readouterr()
    assert (
        main(
            [
                "archive",
                "move",
                "R1",
                "--source",
                "sample.md",
                "--to",
                "moved.md",
            ]
        )
        == 3
    )
    assert "只允许 manager" in capsys.readouterr().err
    assert sample.is_file()


def test_cli_task_rebase_paths_smoke(tmp_path, monkeypatch, capsys):
    """A3/A4：CLI 默认 dry-run；apply 需用户授权；worker 拒绝；doctor 不 FAIL。"""
    _, project = _prepare(tmp_path, monkeypatch)
    assert main(["bootstrap"]) == 0
    assert (
        main(["install", "claude", "--project-dir", str(project), "--init-contract"])
        == 0
    )
    monkeypatch.chdir(project)
    assert (
        main(
            [
                "workspace",
                "add-project",
                "--project-dir",
                str(project),
                "--name",
                "frontend",
                "--path",
                "frontend",
            ]
        )
        == 0
    )
    contract = project / "project-contract"
    create_task(
        project,
        "CLI rebase",
        risk="low",
        delivery="frontend",
        allowed_paths=["src/**"],
        acceptance=[{"id": "A1", "method": "artifact", "expect": "ok"}],
    )
    card = (
        contract
        / "roadmap"
        / "R1"
        / "phases"
        / "P1"
        / "tasks"
        / "T001"
        / "TASK.yaml"
    )
    data = yaml.safe_load(card.read_text(encoding="utf-8"))
    data["project_dir"] = "/old-pc/project/frontend"
    data["allowed_paths_base"] = "/old-pc/project/frontend"
    card.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    capsys.readouterr()

    common = [
        "task",
        "rebase-paths",
        "--project-dir",
        str(project),
        "--from",
        "/old-pc/project/frontend",
        "--to",
        "workspace:frontend",
    ]
    assert main([*common, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert len(payload["changes"]) == 2
    assert yaml.safe_load(card.read_text(encoding="utf-8"))["project_dir"] == (
        "/old-pc/project/frontend"
    )

    # A2/A4：双根 doctor 只 warning（含 remap 指引），退出码 0。
    capsys.readouterr()
    assert main(["doctor", "--path", str(project)]) == 0
    assert "rebase-paths" in capsys.readouterr().out

    # 未授权 apply 非零；worker 角色拒绝。
    assert main([*common, "--apply", "--authorized-by", "AI", "--reason", "x"]) != 0
    monkeypatch.setenv("MF_ROLE", "worker")
    assert main(common) == 3
    monkeypatch.delenv("MF_ROLE", raising=False)

    assert (
        main([*common, "--apply", "--authorized-by", "user", "--reason", "迁移"])
        == 0
    )
    assert yaml.safe_load(card.read_text(encoding="utf-8"))["project_dir"] == (
        "workspace:frontend"
    )

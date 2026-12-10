"""模板/规范治理校验（MFP-0016/0017/0019）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from meta_flow import template_sync, templates
from meta_flow.cli import main
from meta_flow.global_store import bootstrap, template_drift_warnings

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture()
def mf_env(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    return {"home": home, "tmp": tmp_path}


def test_upgrade_refreshes_untouched_global_agents_and_claude(mf_env, monkeypatch):
    """N1：未定制的旧版 agents/CLAUDE 在版本升级后更新，并保留 .bak。"""
    home = mf_env["home"]
    new_agent = templates.AGENT_WORKER
    new_claude = templates.WORKER_CLAUDE
    monkeypatch.setattr(templates, "AGENT_WORKER", "旧版 worker agent\n")
    monkeypatch.setattr(templates, "WORKER_CLAUDE", "旧版 worker CLAUDE\n")
    bootstrap()
    assert (home / "agents" / "worker.md").read_text(encoding="utf-8") == "旧版 worker agent\n"
    assert (
        home / "templates" / "CLAUDE.worker.md"
    ).read_text(encoding="utf-8") == "旧版 worker CLAUDE\n"

    monkeypatch.setattr(templates, "AGENT_WORKER", new_agent)
    monkeypatch.setattr(templates, "WORKER_CLAUDE", new_claude)
    bootstrap()

    assert (home / "agents" / "worker.md").read_text(encoding="utf-8") == new_agent
    assert (
        home / "agents" / "worker.md.bak"
    ).read_text(encoding="utf-8") == "旧版 worker agent\n"
    assert (home / "templates" / "CLAUDE.worker.md").read_text(
        encoding="utf-8"
    ) == new_claude
    assert (
        home / "templates" / "CLAUDE.worker.md.bak"
    ).read_text(encoding="utf-8") == "旧版 worker CLAUDE\n"


def test_legacy_version_upgrade_refreshes_templates_with_backup(mf_env):
    """N1：旧版本（无模板状态）升级时自动刷新受管模板并写 .bak。"""
    home = mf_env["home"]
    (home / "agents" / "worker.md").write_text("1.2.3 worker\n", encoding="utf-8")
    (home / "templates" / "CLAUDE.worker.md").write_text(
        "1.2.3 worker claude\n", encoding="utf-8"
    )
    manifest_path = home / "manifest.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["tool_version"] = "1.2.3"
    manifest_path.write_text(
        yaml.safe_dump(manifest, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    (home / template_sync.STATE_FILE).unlink()

    plan: dict = {}
    bootstrap(plan_out=plan)

    assert (home / "agents" / "worker.md").read_text(
        encoding="utf-8"
    ) == templates.AGENT_WORKER
    assert (
        home / "agents" / "worker.md.bak"
    ).read_text(encoding="utf-8") == "1.2.3 worker\n"
    assert (home / "templates" / "CLAUDE.worker.md").read_text(
        encoding="utf-8"
    ) == templates.WORKER_CLAUDE
    assert (
        home / "templates" / "CLAUDE.worker.md.bak"
    ).read_text(encoding="utf-8") == "1.2.3 worker claude\n"
    assert "worker.md" in plan["managed_templates"]["agents"]["updated"]


def test_bootstrap_migrates_legacy_templates_agents_with_backup(mf_env):
    """MFP-0125 A1：历史 templates/agents 备份后清理，不再遮蔽当前 agents。"""
    home = mf_env["home"]
    legacy = home / "templates" / "agents" / "worker.md"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text("旧版历史 worker\n", encoding="utf-8")
    (home / "agents" / "worker.md").write_text(templates.AGENT_WORKER, encoding="utf-8")

    plan: dict = {}
    bootstrap(plan_out=plan)

    assert (home / "agents" / "worker.md").read_text(
        encoding="utf-8"
    ) == templates.AGENT_WORKER
    assert not legacy.exists()
    backup = home / "templates" / "agents" / "worker.md.bak"
    assert backup.read_text(encoding="utf-8") == "旧版历史 worker\n"
    assert plan["templates"]["legacy_agent_templates"] == [
        {
            "agent": "worker",
            "path": str(legacy),
            "backup": str(backup),
            "action": "migrated",
        }
    ]
    assert str(backup) in plan["managed_templates"]["agents"]["backups"]
    assert plan["templates"]["mutations"] >= 1


def test_bootstrap_dry_run_reports_legacy_migration_without_writing(mf_env):
    """MFP-0125：dry-run 只报告历史模板迁移，实际执行才备份/清理。"""
    home = mf_env["home"]
    legacy = home / "templates" / "agents" / "designer.md"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text("旧版历史 designer\n", encoding="utf-8")

    plan: dict = {}
    bootstrap(dry_run=True, plan_out=plan)

    assert legacy.exists()
    assert not (home / "templates" / "agents" / "designer.md.bak").exists()
    assert plan["templates"]["legacy_agent_templates"] == [
        {
            "agent": "designer",
            "path": str(legacy),
            "backup": str(home / "templates" / "agents" / "designer.md.bak"),
            "action": "migrate",
        }
    ]
    assert plan["templates"]["mutations"] >= 1

    bootstrap()

    assert not legacy.exists()
    assert (
        home / "templates" / "agents" / "designer.md.bak"
    ).read_text(encoding="utf-8") == "旧版历史 designer\n"

    # 迁移完成后再次 dry-run 幂等，不重复报告迁移
    third: dict = {}
    bootstrap(dry_run=True, plan_out=third)
    assert "legacy_agent_templates" not in third["templates"]
    assert third["templates"]["mutations"] == 0


def test_bootstrap_without_legacy_agent_templates_unchanged(mf_env):
    """MFP-0125 A2 负向：无历史文件时行为不变（无迁移、无额外 mutation）。"""
    home = mf_env["home"]
    plan: dict = {}
    bootstrap(dry_run=True, plan_out=plan)

    assert "legacy_agent_templates" not in plan["templates"]
    assert plan["templates"]["mutations"] == 0
    assert (home / "agents" / "worker.md").read_text(
        encoding="utf-8"
    ) == templates.AGENT_WORKER


def test_bootstrap_legacy_migration_keeps_existing_backup(mf_env):
    """MFP-0125：既有 .bak 内容不同时使用递增备份名，不覆盖旧备份。"""
    home = mf_env["home"]
    legacy = home / "templates" / "agents" / "reviewer.md"
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text("旧版历史 reviewer\n", encoding="utf-8")
    existing = home / "templates" / "agents" / "reviewer.md.bak"
    existing.write_text("更早的备份\n", encoding="utf-8")

    bootstrap()

    assert not legacy.exists()
    assert existing.read_text(encoding="utf-8") == "更早的备份\n"
    assert (
        home / "templates" / "agents" / "reviewer.md.bak.1"
    ).read_text(encoding="utf-8") == "旧版历史 reviewer\n"


def test_custom_global_template_not_overwritten_writes_sidecar(mf_env):
    """N2：自定义全局模板不覆盖，写 .new 并报告。"""
    home = mf_env["home"]
    path = home / "agents" / "worker.md"
    custom = "# 我的自定义 worker\n"
    path.write_text(custom, encoding="utf-8")

    plan: dict = {}
    bootstrap(dry_run=True, plan_out=plan)
    assert "worker.md" in plan["managed_templates"]["agents"]["custom_skipped"]

    bootstrap()
    assert path.read_text(encoding="utf-8") == custom
    sidecar = home / "agents" / "worker.md.new"
    assert sidecar.read_text(encoding="utf-8") == templates.AGENT_WORKER
    assert not (home / "agents" / "worker.md.bak").exists()


def test_custom_template_sidecar_dry_run_idempotent(mf_env):
    """N6：自定义模板处理后，连续 dry-run 不再报告 mutation。"""
    home = mf_env["home"]
    (home / "agents" / "worker.md").write_text("custom\n", encoding="utf-8")
    bootstrap()
    first: dict = {}
    second: dict = {}
    bootstrap(dry_run=True, plan_out=first)
    bootstrap(dry_run=True, plan_out=second)
    assert first["templates"]["mutations"] == 0
    assert second["templates"]["mutations"] == 0


def test_doctor_global_reports_template_drift(mf_env, capsys):
    """N7：全局模板停留在旧版本时 doctor 必须 warning，不得静默 OK。"""
    home = mf_env["home"]
    (home / "agents" / "worker.md").write_text("旧模板\n", encoding="utf-8")

    warnings = template_drift_warnings()
    assert any("worker.md" in item and "不一致" in item for item in warnings)

    code = main(["doctor", "--global", "--json"])
    assert code == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is True
    assert any("worker.md" in item for item in data["warnings"])


def test_doctor_global_reports_manifest_version_drift(mf_env):
    home = mf_env["home"]
    manifest_path = home / "manifest.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["tool_version"] = "1.3.0"
    manifest_path.write_text(
        yaml.safe_dump(manifest, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    warnings = template_drift_warnings()
    assert any("1.3.0" in item and "不一致" in item for item in warnings)


def test_dev_install_refreshes_global_templates(mf_env, monkeypatch):
    """A1：mf dev install 入口也刷新全局 agents/CLAUDE（MFP-0115）。"""
    from meta_flow import global_store

    home = mf_env["home"]
    source = mf_env["tmp"] / "source"
    (source / "src" / "meta_flow").mkdir(parents=True)
    (source / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (source / "src" / "meta_flow" / "__init__.py").write_text(
        f'__version__ = "{global_store.__version__}"\n', encoding="utf-8"
    )

    class _Result:
        returncode = 0
        stdout = f"mf {global_store.__version__}"
        stderr = ""

    monkeypatch.setattr(global_store, "_run", lambda *args, **kwargs: _Result())
    original = templates.AGENT_WORKER
    monkeypatch.setattr(templates, "AGENT_WORKER", "旧版 worker\n")
    bootstrap()
    monkeypatch.setattr(templates, "AGENT_WORKER", original)

    global_store.dev_install(source=source, yes=True)

    assert (home / "agents" / "worker.md").read_text(encoding="utf-8") == original
    assert (
        home / "agents" / "worker.md.bak"
    ).read_text(encoding="utf-8") == "旧版 worker\n"


def test_manifest_current_but_missing_managed_tree_state_refreshes(mf_env):
    """M1/N8：manifest 版本已一致但缺受管三树状态时，仍按一次性迁移刷新并写 .bak。

    真实 1.3.1→1.3.2 路径：旧 mf 进程执行 dev install 时已把 manifest
    ``tool_version`` 改写为新版本，但全局不存在 agents/claude/workspace 状态树；
    迁移检测必须覆盖该路径。
    """
    home = mf_env["home"]
    old_agent = "1.3.1 worker agent\n"
    old_claude = "1.3.1 worker claude\n"
    old_workspace = "1.3.1 workspace claude\n"
    (home / "agents" / "worker.md").write_text(old_agent, encoding="utf-8")
    (home / "templates" / "CLAUDE.worker.md").write_text(
        old_claude, encoding="utf-8"
    )
    (home / "templates" / "workspace" / "CLAUDE.md").write_text(
        old_workspace, encoding="utf-8"
    )

    # 模拟 1.3.1 模板状态：只有 standards/artifacts/skills，没有三树记录；
    # manifest.tool_version 保持当前版本（旧 mf dev install 已提前改写）。
    state_path = home / template_sync.STATE_FILE
    state = yaml.safe_load(state_path.read_text(encoding="utf-8"))
    for kind in ("agents", "claude", "workspace"):
        state["trees"].pop(kind, None)
    state_path.write_text(
        yaml.safe_dump(state, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    manifest = yaml.safe_load((home / "manifest.yaml").read_text(encoding="utf-8"))
    from meta_flow import __version__ as current_version

    assert manifest["tool_version"] == current_version

    plan: dict = {}
    bootstrap(plan_out=plan)

    assert (home / "agents" / "worker.md").read_text(
        encoding="utf-8"
    ) == templates.AGENT_WORKER
    assert (
        home / "agents" / "worker.md.bak"
    ).read_text(encoding="utf-8") == old_agent
    assert (home / "templates" / "CLAUDE.worker.md").read_text(
        encoding="utf-8"
    ) == templates.WORKER_CLAUDE
    assert (
        home / "templates" / "CLAUDE.worker.md.bak"
    ).read_text(encoding="utf-8") == old_claude
    assert (home / "templates" / "workspace" / "CLAUDE.md").read_text(
        encoding="utf-8"
    ) == templates.MANAGER_CLAUDE
    assert (
        home / "templates" / "workspace" / "CLAUDE.md.bak"
    ).read_text(encoding="utf-8") == old_workspace
    assert "worker.md" in plan["managed_templates"]["agents"]["updated"]
    assert "CLAUDE.worker.md" in plan["managed_templates"]["claude"]["updated"]
    assert "CLAUDE.md" in plan["managed_templates"]["workspace"]["updated"]


def test_dev_install_migrates_legacy_store_with_current_manifest(mf_env, monkeypatch):
    """M1：manifest 已被旧 dev install 改写为新版本时，新 mf 仍完成模板迁移。"""
    from meta_flow import global_store

    home = mf_env["home"]
    source = mf_env["tmp"] / "source"
    (source / "src" / "meta_flow").mkdir(parents=True)
    (source / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (source / "src" / "meta_flow" / "__init__.py").write_text(
        f'__version__ = "{global_store.__version__}"\n', encoding="utf-8"
    )

    class _Result:
        returncode = 0
        stdout = f"mf {global_store.__version__}"
        stderr = ""

    monkeypatch.setattr(global_store, "_run", lambda *args, **kwargs: _Result())

    # 旧全局库：旧模板内容 + 无三树状态 + manifest 已是当前版本。
    old_agent = "1.3.1 worker agent\n"
    (home / "agents" / "worker.md").write_text(old_agent, encoding="utf-8")
    state_path = home / template_sync.STATE_FILE
    state = yaml.safe_load(state_path.read_text(encoding="utf-8"))
    for kind in ("agents", "claude", "workspace"):
        state["trees"].pop(kind, None)
    state_path.write_text(
        yaml.safe_dump(state, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )

    global_store.dev_install(source=source, yes=True)

    assert (home / "agents" / "worker.md").read_text(
        encoding="utf-8"
    ) == templates.AGENT_WORKER
    assert (
        home / "agents" / "worker.md.bak"
    ).read_text(encoding="utf-8") == old_agent


def _standard(name: str) -> str:
    assert name in templates.STANDARDS, f"缺少规范: {name}"
    return templates.STANDARDS[name]


def _artifact(name: str) -> str:
    assert name in templates.ARTIFACT_TEMPLATES, f"缺少模板: {name}"
    return templates.ARTIFACT_TEMPLATES[name]


def test_phase_plan_covers_all_five_phases_with_inputs_rules_validation():
    phase = _standard("PHASE.md")
    assert "任务拆解规则" in phase and "验证规则" in phase
    assert "输入" in phase and "输出/过程交付件" in phase and "退出条件" in phase
    for marker in ("P1", "P2", "P3", "P4", "P5"):
        assert f"## {marker}" in phase or f"| {marker}" in phase
    # P1 需求基线/E2E；P2 规格-模块矩阵；P3 按模块 + 跨模块验证；P4 聚类；P5 发布清单
    assert "需求基线" in phase and "E2E" in phase
    assert "规格-模块矩阵" in phase
    assert "跨模块" in phase and "独立验证任务" in phase
    assert "聚类验收" in phase and "单条 REQ 状态" in phase
    assert "发布固定工作清单" in phase


def test_spec_module_matrix_template_has_fields_and_three_examples():
    matrix = _artifact("SPEC-MODULE-MATRIX.md")
    for field in (
        "sp_id",
        "subproject",
        "modules（主责/参与）",
        "work_items",
        "specs",
        "acceptance",
        "验证任务",
        "status",
    ):
        assert field in matrix
    # 一个 SP 一子项目、无孤儿、无重复、跨模块独立验证
    assert "一个 SP 只能属于一个子项目" in matrix
    assert "无孤儿" in matrix and "无重复" in matrix
    assert "跨模块" in matrix and "独立 `kind: verify` 任务" in matrix
    assert "SP-01" in matrix and "SP-02" in matrix and "SP-03" in matrix
    assert "SPEC-BILL-001" in matrix and "web" in matrix


def test_task_card_dor_and_minimal_fields():
    card = _standard("TASK-CARD.md")
    assert "可独立验证的增量" in card
    assert "每个 BUG/MFP 至少一个自动化用例" in card
    assert "验证方式" in card and "证据" in card
    assert "blocked" in card and "manager 裁决" in card
    task = _artifact("TASK.yaml")
    for field in (
        "module:",
        "spec_package:",
        "spec_ids:",
        "spec_lite:",
        "verification:",
        "acceptance:",
    ):
        assert field in task
    assert "command" in task and "expect" in task


def test_decision_levels_template_and_log_fields():
    decisions = _standard("DECISIONS.md")
    for marker in ("D0", "D1", "D2", "D3", "用户必决", "技术决策", "自动决策"):
        assert marker in decisions
    assert "升级规则" in decisions and "决策日志" in decisions
    log = _artifact("DECISION-LOG.md")
    for field in ("问题", "选项", "默认值", "影响", "确认人", "日期", "结论"):
        assert field in log
    assert "D0" in log and "D2" in log


def test_phase_plan_contains_decisions_cluster_and_release_checklist():
    plan = _artifact("PHASE-PLAN.md")
    assert "决策清单/未决项" in plan
    assert "跨模块规格验证" in plan
    assert "P4 需求聚类验收" in plan and "单条 REQ 状态表" in plan
    assert "P5 发布固定工作清单" in plan
    for item in ("release freeze", "发布说明", "用户手册", "安装/升级 smoke", "归档"):
        assert item in plan
    report = _artifact("PHASE-REPORT.md")
    assert "需求聚类验收与单条 REQ 状态" in report
    assert "决策日志摘要" in report


def test_acceptance_has_cluster_and_release_gate():
    acceptance = _standard("ACCEPTANCE.md")
    assert "P4 需求聚类验收" in acceptance
    assert "聚类覆盖矩阵" in acceptance and "单条 REQ 状态表" in acceptance
    assert "P5 发布固定工作清单" in acceptance
    assert "BLOCKED 不算完成" in acceptance


def test_documentation_necessity_matrix_and_limits():
    documentation = _standard("DOCUMENTATION.md")
    assert "文档必要性矩阵" in documentation
    for marker in ("必须保留", "合并", "归档", "唯一真相", "owner", "读者", "更新时机"):
        assert marker in documentation
    assert "页数/字数上限" in documentation
    assert "任务卡 ≤1 页" in documentation
    assert "引用" in documentation and "禁止复制" in documentation


def test_context_has_hot_warm_cold_and_role_matrix():
    context = _standard("CONTEXT.md")
    for marker in ("热区", "暖区", "冷区", "角色读写矩阵"):
        assert marker in context
    assert "review_scope 内任意大小文件" in context
    assert "must_read" in context and "packet_missing" in context
    assert "TASK.yaml + ledger 是任务真相" in context


def test_agent_templates_include_decisions_and_phase_rules():
    for name in ("AGENT_MANAGER", "AGENT_WORKER"):
        text = getattr(templates, name)
        assert "决策" in text and "D0" in text
    manager = templates.AGENT_MANAGER
    assert "规格-模块矩阵" in manager and "可独立验证的增量" in manager
    worker = templates.AGENT_WORKER
    assert "独立 verify 任务" in worker
    assert "BLOCKED" in worker


def test_agent_manager_contains_mfp_granularity_rules():
    """AGENT_MANAGER 应包含 MFP 粒度/合并/去重规则（ROLE-R21）。"""
    manager = templates.AGENT_MANAGER
    # 粒度规则标签
    assert "ROLE-R21" in manager
    # 合并条件
    assert "同一主题" in manager and "扩展现有 MFP" in manager
    # 拆分条件
    assert "不同根因" in manager
    # 不可拆分
    assert "角色差异" in manager and "不构成拆分理由" in manager
    # context.affected 覆盖多角色/多文件
    assert "context.affected" in manager


def test_record_mode_manager_prompt_and_skills_define_three_states():
    """R3-P4-T039 A1：manager 提示词/技能含记录/排期/实施三态与回退路径。"""
    manager = (REPO / "agents" / "manager.md").read_text(encoding="utf-8")
    assert "记录/排期/实施三态" in manager
    assert "记录 ≠ 排期 ≠ 实施" in manager
    assert "仅记录" in manager and "不创建 implement/review 任务" in manager
    assert "mf bug triage" in manager and "triage_bug" in manager
    assert "mf task withdraw" in manager and "mf task release --force" in manager
    assert manager == templates.AGENT_MANAGER

    intake = (REPO / "templates" / "skills" / "bug-intake.md").read_text(
        encoding="utf-8"
    )
    assert "记录 ≠ 排期 ≠ 实施" in intake
    assert "仅记录不建任务" in intake
    assert templates.SKILL_TEMPLATES["bug-intake.md"] == intake

    plan = (REPO / "templates" / "skills" / "work-package-plan.md").read_text(
        encoding="utf-8"
    )
    assert "记录态 BUG 不进入实施规划" in plan
    assert "mf bug triage" in plan


def test_record_mode_index_bug_intake_and_worker_fix_skills():
    """R3-P4-T039 A2：INDEX manager BUG 入口 bug-intake；fix/verification 仍 worker。"""
    index = (REPO / "templates" / "skills" / "INDEX.md").read_text(encoding="utf-8")
    assert "| bug-intake | manager |" in index
    assert "| bug-fix | worker |" in index
    assert "| verification-bug | worker |" in index
    assert templates.SKILL_TEMPLATES["INDEX.md"] == index

    intake = (REPO / "templates" / "skills" / "bug-intake.md").read_text(
        encoding="utf-8"
    )
    front = intake.split("---\n", 2)[1]
    assert "roles: [manager]" in front
    assert "仅记录不建任务" in intake


def test_watch_contract_fields_in_dispatch_card_and_manager_prompt():
    """R3-P4-T052 A3：DISPATCH-CARD/manager 提示词含终态契约字段且双份一致。"""
    watch_fields = (
        "terminal_states",
        "watch_until",
        "watch_incomplete_action",
        "watch_command",
        "watch_log",
        "watch_pid",
        "--until-terminal",
        "--legacy-exit-codes",
        "stale-heartbeat",
    )
    card = (REPO / "templates" / "DISPATCH-CARD.md").read_text(encoding="utf-8")
    for field in watch_fields:
        assert field in card, f"DISPATCH-CARD 缺少 {field}"
    assert "submitted, blocked, accepted, rejected, cancelled" in card
    assert "不得以短时 working 结束回合" in card
    assert "watch_incomplete_action" in card
    # R2（T053）：内嵌常量必须与模板文件完全一致，防双份漂移。
    assert templates.ARTIFACT_TEMPLATES["DISPATCH-CARD.md"] == card

    manager = (REPO / "agents" / "manager.md").read_text(encoding="utf-8")
    for field in watch_fields:
        assert field in manager, f"manager 提示词缺少 {field}"
    assert "不得以短时 `working`/`timeout` 结束回合" in manager
    assert manager == templates.AGENT_MANAGER


def test_maintainer_templates_by_project_kind_are_embedded_and_synced():
    """R3-P4-T054 A2：maintainer 变体内嵌副本与 agents/*.md 逐字一致。"""
    production = (REPO / "agents" / "maintainer-production.md").read_text(
        encoding="utf-8"
    )
    pending = (REPO / "agents" / "maintainer-pending.md").read_text(
        encoding="utf-8"
    )
    assert production == templates.AGENT_MAINTAINER_PRODUCTION
    assert pending == templates.AGENT_MAINTAINER_PENDING
    assert templates.MAINTAINER_TEMPLATE_BY_KIND == {
        "meta-flow": "maintainer",
        "production": "maintainer-production",
        "pending": "maintainer-pending",
    }
    # production 必需职责/禁止越权；pending 占位
    assert templates.maintainer_template_issues("production", production) == []
    assert templates.maintainer_template_issues("pending", pending) == []
    bad = "# bad\n\n你负责维护 meta-flow 源码与全局模板。\n"
    assert templates.maintainer_template_issues("production", bad)
    assert templates.maintainer_template_issues("bogus", production)
    # meta-flow 现有模板保持通过
    assert (
        templates.maintainer_template_issues(
            "meta-flow",
            (REPO / "agents" / "maintainer.md").read_text(encoding="utf-8"),
        )
        == []
    )


def test_bootstrap_syncs_maintainer_variant_templates(mf_env):
    """R3-P4-T054 A2：bootstrap 同步 maintainer 变体（agent 与 CLAUDE）。"""
    home = mf_env["home"]
    assert (home / "agents" / "maintainer.md").read_text(
        encoding="utf-8"
    ) == templates.AGENT_MAINTAINER
    assert (home / "agents" / "maintainer-production.md").read_text(
        encoding="utf-8"
    ) == templates.AGENT_MAINTAINER_PRODUCTION
    assert (home / "agents" / "maintainer-pending.md").read_text(
        encoding="utf-8"
    ) == templates.AGENT_MAINTAINER_PENDING
    assert (home / "templates" / "CLAUDE.maintainer.md").read_text(
        encoding="utf-8"
    ) == templates.MAINTAINER_CLAUDE
    assert (home / "templates" / "CLAUDE.maintainer-production.md").read_text(
        encoding="utf-8"
    ) == templates.MAINTAINER_PRODUCTION_CLAUDE
    assert (home / "templates" / "CLAUDE.maintainer-pending.md").read_text(
        encoding="utf-8"
    ) == templates.MAINTAINER_PENDING_CLAUDE


def test_pipeline_templates_docs_and_embedded_copies_synced():
    """R3-P4-T056 A2：任务链模板/技能/文档/标准同步，内嵌副本双份一致。"""
    doc = (REPO / "docs" / "PIPELINE-1.3.3.md").read_text(encoding="utf-8")
    for marker in (
        "默认 `single`",
        "implement-review",
        "fix-verify",
        "design-review",
        "release",
        "--legacy-separate-review",
        "回滚",
        "禁止自审",
        "本轮更新",
    ):
        assert marker in doc, f"docs/PIPELINE-1.3.3.md 缺少 {marker}"

    card = _standard("TASK-CARD.md")
    assert "任务链（pipeline，1.3.3）" in card
    assert "阶段 gate 是执行门" in card
    assert "--legacy-separate-review" in card
    assert "本轮 start 后更新 review 文件" in card

    task_template = (REPO / "templates" / "TASK.yaml").read_text(encoding="utf-8")
    assert "pipeline:" in task_template
    assert templates.ARTIFACT_TEMPLATES["TASK.yaml"] == task_template

    for name, markers in (
        ("worker.md", ("## 任务链与阶段（1.3.3", "--stages", "沿用旧轮会被拒绝")),
        (
            "manager.md",
            ("## 任务链模板（1.3.3", "--legacy-separate-review", "禁止自审"),
        ),
        ("reviewer.md", ("多轮评审", "T051 R2", "禁止自审")),
    ):
        text = (REPO / "agents" / name).read_text(encoding="utf-8")
        for marker in markers:
            assert marker in text, f"agents/{name} 缺少 {marker}"

    plan_skill = (REPO / "templates" / "skills" / "work-package-plan.md").read_text(
        encoding="utf-8"
    )
    assert "--pipeline implement-review" in plan_skill
    assert "--legacy-separate-review" in plan_skill
    assert templates.SKILL_TEMPLATES["work-package-plan.md"] == plan_skill

    execution_skill = (
        REPO / "templates" / "skills" / "work-package-execution.md"
    ).read_text(encoding="utf-8")
    assert "--stages" in execution_skill and "--stage <Sx>" in execution_skill
    assert "review/verify 阶段只读" in execution_skill
    assert templates.SKILL_TEMPLATES["work-package-execution.md"] == execution_skill

    index = (REPO / "templates" / "skills" / "INDEX.md").read_text(encoding="utf-8")
    assert "任务链模板（默认 single）" in index
    assert templates.SKILL_TEMPLATES["INDEX.md"] == index


def test_task_create_default_and_legacy_switch_documented():
    """R3-P4-T056 A1：manager 提示词说明默认 single 与一版兼容开关。"""
    manager = templates.AGENT_MANAGER
    assert "默认 `single`" in manager
    assert "--legacy-separate-review" in manager
    worker = templates.AGENT_WORKER
    assert "## 任务链与阶段（1.3.3" in worker
    assert "阶段 gate 只是执行门" in worker
    reviewer = templates.AGENT_REVIEWER
    assert "T051 R2" in reviewer and "禁止自审" in reviewer

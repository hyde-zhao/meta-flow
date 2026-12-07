"""R3-P4-T039 / MFP-0127：BUG 记录/排期/实施三态与门禁。

覆盖 DP-R3-P4-1.3.2 §3.3 的 A3/A4 自动化与模板一致性
（A1/A2 提示词/技能静态策略测试在 tests/test_templates_governance.py）：
- A3：bug add → next_action=triage_bug、status/bug list/show 可见、legacy 推导不写回；
- A4：--fixes 对 pending/deferred/rejected fail-closed，scheduled/implementing 允许，
  legacy 补写 derived，external fix --task 门禁，verification 不受约束。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from meta_flow import bug, state, templates
from meta_flow.cli import main
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.task import create_task
from meta_flow.workspace import workspace_add_project, workspace_init

REPO = Path(__file__).resolve().parents[1]


def _acceptance() -> list[dict[str, str]]:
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


def _bug_path(contract: Path, bug_id: str) -> Path:
    return contract / "bugs" / f"{bug_id}.yaml"


def _strip_triage(contract: Path, bug_id: str) -> Path:
    """构造 legacy BUG（无 triage 字段）。"""
    path = _bug_path(contract, bug_id)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data.pop("triage", None)
    data.pop("triage_target", None)
    data.pop("triage_decided_by", None)
    data.pop("triage_decided_at", None)
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    return path


# ---------------------------------------------------------------- A1 / A2


def test_bug_yaml_template_matches_embedded():
    source = (REPO / "templates" / "BUG.yaml").read_text(encoding="utf-8")
    assert templates.BUG_TEMPLATE == source
    assert templates.ARTIFACT_TEMPLATES["BUG.yaml"] == source
    assert "triage: pending" in source
    assert "pending|scheduled|deferred|rejected|implementing" in source
    assert "rejected" in source and "wontfix" in source


# ---------------------------------------------------------------- A3


def test_bug_add_next_action_and_visibility(tmp_path, monkeypatch, capsys):
    root, contract, _sub = _env(tmp_path, monkeypatch)
    item = bug.add_bug(
        root, "记录模式缺陷", severity="major", steps="复现", expected="期望", actual="实际"
    )

    current = state.read_current(contract)
    assert current["next_action"]["type"] == "triage_bug"
    assert current["next_action"]["bug"] == item["id"]
    assert "不要据此创建实施任务" in current["next_action"]["text"]
    assert current["bugs_pending_triage"] == 1
    assert "fix_bug" not in {current["next_action"]["type"]}

    assert main(["bug", "list", "--project-dir", str(root), "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed[0]["triage"] == "pending"

    assert (
        main(
            ["bug", "list", "--project-dir", str(root), "--triage", "pending", "--json"]
        )
        == 0
    )
    assert len(json.loads(capsys.readouterr().out)) == 1
    assert (
        main(
            [
                "bug",
                "list",
                "--project-dir",
                str(root),
                "--triage",
                "scheduled",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == []

    assert main(["bug", "show", item["id"], "--project-dir", str(root)]) == 0
    assert "待排期" in capsys.readouterr().out

    assert main(["status", "--path", str(root), "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["hot_state"]["next_action"]["type"] == "triage_bug"
    assert status["hot_state"]["bugs_pending_triage"] == 1
    assert any("[pending-triage]" in label for label in status["active_view"]["bugs"])


def test_legacy_bug_derived_pending_not_written_back(tmp_path, monkeypatch):
    root, contract, _sub = _env(tmp_path, monkeypatch)
    item = bug.add_bug(root, "历史缺陷")
    path = _strip_triage(contract, item["id"])
    before = path.read_text(encoding="utf-8")

    current = state.refresh_current(contract)
    assert current["next_action"]["type"] == "triage_bug"
    # 推导只读，不写回历史 BUG 文件。
    assert path.read_text(encoding="utf-8") == before
    shown = bug.show_bug(root, item["id"])
    assert "triage" not in shown
    assert bug.effective_triage(shown) == "pending"


# ---------------------------------------------------------------- A4


def test_pending_fixes_fail_closed_then_allowed_after_triage(tmp_path, monkeypatch):
    root, _contract, _sub = _env(tmp_path, monkeypatch)
    item = bug.add_bug(root, "待修缺陷")
    with pytest.raises(bug.BugError):
        create_task(
            root,
            "修复待修缺陷",
            kind="fix",
            delivery="frontend",
            risk="low",
            allowed_paths=["src/**"],
            fixes=[item["id"]],
            acceptance=_acceptance(),
            with_review=False,
        )

    triaged = bug.triage_bug(
        root, item["id"], decision="fix", target="1.3.2", reason="纳入 1.3.2"
    )
    assert triaged["triage"] == "scheduled"
    assert triaged["status"] == "triaged"
    task = create_task(
        root,
        "修复待修缺陷",
        kind="fix",
        delivery="frontend",
        risk="low",
        allowed_paths=["src/**"],
        fixes=[item["id"]],
        acceptance=_acceptance(),
        with_review=False,
    )
    assert task["task"]


def test_deferred_and_rejected_fixes_fail_closed(tmp_path, monkeypatch):
    root, _contract, _sub = _env(tmp_path, monkeypatch)
    deferred = bug.add_bug(root, "延期缺陷")
    bug.triage_bug(
        root, deferred["id"], decision="defer", target="1.3.3", reason="低优先"
    )
    with pytest.raises(bug.BugError):
        create_task(
            root,
            "修复延期缺陷",
            kind="fix",
            delivery="frontend",
            risk="low",
            allowed_paths=["src/**"],
            fixes=[deferred["id"]],
            acceptance=_acceptance(),
            with_review=False,
        )

    rejected = bug.add_bug(root, "拒绝缺陷")
    bug.triage_bug(root, rejected["id"], decision="reject", reason="不修复")
    with pytest.raises(bug.BugError):
        create_task(
            root,
            "修复拒绝缺陷",
            kind="fix",
            delivery="frontend",
            risk="low",
            allowed_paths=["src/**"],
            fixes=[rejected["id"]],
            acceptance=_acceptance(),
            with_review=False,
        )


def test_implementing_triage_allows_fixes(tmp_path, monkeypatch):
    root, _contract, _sub = _env(tmp_path, monkeypatch)
    item = bug.add_bug(root, "实施中缺陷")
    bug.triage_bug(root, item["id"], decision="fix", target="1.3.2", reason="排期")
    implementing = bug.update_bug(
        root, item["id"], status="in_fix", fix_task="R1-P1-T001", fix_owner="worker"
    )
    assert implementing["triage"] == "implementing"
    task = create_task(
        root,
        "实施中缺陷修复",
        kind="fix",
        delivery="frontend",
        risk="low",
        allowed_paths=["src/**"],
        fixes=[item["id"]],
        acceptance=_acceptance(),
        with_review=False,
    )
    assert task["task"]


def test_legacy_bug_fixes_backfill_derived(tmp_path, monkeypatch):
    root, contract, _sub = _env(tmp_path, monkeypatch)
    item = bug.add_bug(root, "历史缺陷")
    path = _strip_triage(contract, item["id"])
    task = create_task(
        root,
        "修复历史缺陷",
        kind="fix",
        delivery="frontend",
        risk="low",
        allowed_paths=["src/**"],
        fixes=[item["id"]],
        acceptance=_acceptance(),
        with_review=False,
    )
    assert any("legacy" in warning for warning in task["warnings"])
    stored = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert stored["triage"] == "scheduled"
    assert stored["triage_decided_by"] == "legacy-derived"
    ledger = (contract / "state" / "ledger.ndjson").read_text(encoding="utf-8")
    assert '"event": "bug.triaged"' in ledger
    assert '"decision": "derived"' in ledger


def test_external_fix_task_gate_and_verification_unaffected(tmp_path, monkeypatch):
    root, _contract, _sub = _env(tmp_path, monkeypatch)
    external = bug.add_bug(root, "外部缺陷")
    with pytest.raises(bug.BugError):
        bug.update_bug(root, external["id"], status="in_fix", fix_task="R1-P1-T001")
    bug.triage_bug(root, external["id"], decision="fix", target="1.3.2", reason="排期")
    updated = bug.update_bug(
        root,
        external["id"],
        status="in_fix",
        fix_task="R1-P1-T001",
        fix_owner="manager",
    )
    assert updated["triage"] == "implementing"

    verification = bug.add_bug(
        root, "内部缺陷", flow="verification", subproject="frontend"
    )
    fixed = bug.update_bug(
        root,
        verification["id"],
        status="fixed",
        fix_task="R1-P1-T002",
        fix_owner="worker-a",
    )
    assert fixed["status"] == "fixed"
    assert "triage" not in fixed


def test_cli_task_create_fixes_nonzero_on_pending(tmp_path, monkeypatch, capsys):
    root, _contract, _sub = _env(tmp_path, monkeypatch)
    item = bug.add_bug(root, "待修缺陷")
    monkeypatch.chdir(root)
    code = main(
        [
            "task",
            "create",
            "--title",
            "修复待修缺陷",
            "--kind",
            "fix",
            "--delivery",
            "frontend",
            "--risk",
            "low",
            "--allowed-path",
            "src/**",
            "--acceptance",
            "完成",
            "--fixes",
            item["id"],
            "--no-review",
        ]
    )
    assert code != 0
    assert "triage" in capsys.readouterr().err

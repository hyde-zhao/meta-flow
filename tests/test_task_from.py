"""MFP-0123：mf task create --from 字段持久化与任务卡就绪门禁。

覆盖 A1（--from 完整字段）、A2（空 allowed_paths/覆盖不足拒绝）、
A3（inputs 不可读 warning/拒绝）、A4（部分字段/手工 TASK.yaml/既有卡回归）。
"""

from __future__ import annotations

import pytest
import yaml

from meta_flow.cli import main
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.task import (
    TaskError,
    create_task,
    load_task,
    start_task,
    validate_task,
)
from meta_flow.workspace import workspace_init

ROADMAP = "R1"
PHASE = "P1"
TASK_ID = "R1-P1-T001"


@pytest.fixture()
def task_env(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    install_root(root)
    workspace_init(root, "Demo")
    contract = root / "demo-contract"
    # inputs 可读性 fixture：契约库中已存在的输入文件
    (contract / "standards").mkdir(parents=True, exist_ok=True)
    (contract / "standards" / "DEMO.md").write_text("# demo\n", encoding="utf-8")
    return {"root": root, "contract": contract}


def _acceptance(command: str | None = None) -> list[dict]:
    item = {"id": "A1", "method": "artifact", "expect": "完成"}
    if command:
        item = {"id": "A1", "method": "automated", "command": command, "expect": "通过"}
    return [item]


def _full_payload() -> dict:
    return {
        "title": "修复示例（完整字段）",
        "kind": "fix",
        "delivery": None,
        "risk": "low",
        "effort": "S",
        "wave": "W0",
        "module": "M4",
        "allowed_paths": ["src/**", "tests/**"],
        "deliverables": [
            {"path": "src/app.py", "note": "实现"},
            {"path": "tests/test_app.py", "note": "回归"},
        ],
        "inputs": {"standards": ["standards/DEMO.md"]},
        "verify": "pytest tests/test_app.py -q",
        "acceptance": [
            {
                "id": "A1",
                "method": "automated",
                "command": "pytest tests/test_app.py -q",
                "expect": "通过",
            }
        ],
    }


def _write_from_file(tmp_path, payload: dict):
    source = tmp_path / "task.yaml"
    source.write_text(
        yaml.safe_dump(payload, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    return source


def _create_from(task_env, tmp_path, payload: dict) -> int:
    source = _write_from_file(tmp_path, payload)
    return main(
        ["task", "create", "--project-dir", str(task_env["root"]), "--from", str(source)]
    )


def _manual_task(allowed_paths: list[str]) -> dict:
    """手工 TASK.yaml：不经过 mf task create 的完整任务卡。"""
    return {
        "id": TASK_ID,
        "title": "手工创建任务卡",
        "kind": "fix",
        "status": "ready",
        "owner_role": "worker",
        "executor_role": "worker",
        "next_owner": "worker",
        "roadmap": ROADMAP,
        "phase": PHASE,
        "delivery": None,
        "scope": {
            "mode": "single_subproject",
            "projects": [],
            "operations": [],
            "justification": None,
        },
        "project_dir": None,
        "allowed_paths_base": None,
        "security": {},
        "wave": "W0",
        "depends_on": [],
        "fixes": [],
        "effort": "S",
        "estimate": {"vu": 1, "effort_hours": 1, "confidence": "medium"},
        "verify": "pytest -q",
        "risk": {"level": "low", "score": None, "factors": {}, "rationale": ""},
        "review": {"mode": "manager", "scope": [], "checklist": []},
        "reviews": None,
        "inputs": {"standards": ["standards/DEMO.md"]},
        "allowed_paths": allowed_paths,
        "process_paths": ["handoff.md", "dev-record.md", "evidence/"],
        "forbidden": ["contracts/**", "deliveries/**"],
        "deliverables": [{"path": "src/app.py", "note": "实现"}],
        "acceptance": _acceptance(),
        "handoff": "required",
        "dev_record": "required",
    }


def _write_manual(contract, data: dict) -> None:
    bundle = contract / "roadmap" / ROADMAP / "phases" / PHASE / "tasks" / "T001"
    bundle.mkdir(parents=True, exist_ok=True)
    (bundle / "TASK.yaml").write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )


# ---------------------------------------------------------------------------
# A1：--from 完整字段
# ---------------------------------------------------------------------------


def test_from_persists_allowed_paths_deliverables_inputs(task_env, tmp_path):
    payload = _full_payload()
    assert _create_from(task_env, tmp_path, payload) == 0

    _, data = load_task(task_env["root"], TASK_ID)
    assert data["kind"] == "fix"
    assert data["status"] == "ready"
    assert data["allowed_paths"] == payload["allowed_paths"]
    assert data["deliverables"] == payload["deliverables"]
    assert data["inputs"] == payload["inputs"]


def test_from_partial_fields_keep_allowed_paths_and_defaults(task_env, tmp_path):
    payload = {
        "title": "部分字段",
        "kind": "implement",
        "allowed_paths": ["src/**"],
        "acceptance": _acceptance(),
    }
    assert _create_from(task_env, tmp_path, payload) == 0

    _, data = load_task(task_env["root"], TASK_ID)
    assert data["allowed_paths"] == ["src/**"]
    assert data["deliverables"] == []
    assert data["inputs"] == {}


# ---------------------------------------------------------------------------
# A2：空 allowed_paths / 未覆盖 verify、acceptance 所需文件
# ---------------------------------------------------------------------------


def test_from_empty_allowed_paths_rejected(task_env, tmp_path, capsys):
    payload = _full_payload()
    payload["allowed_paths"] = []

    assert _create_from(task_env, tmp_path, payload) == 1
    err = capsys.readouterr().err
    assert "allowed_paths" in err
    bundle = (
        task_env["contract"]
        / "roadmap"
        / ROADMAP
        / "phases"
        / PHASE
        / "tasks"
        / "T001"
    )
    assert not (bundle / "TASK.yaml").exists()


def test_create_task_from_data_empty_allowed_paths_raises(task_env):
    with pytest.raises(TaskError) as excinfo:
        create_task(
            task_env["root"],
            "",
            from_data={
                "title": "空路径",
                "kind": "fix",
                "allowed_paths": [],
                "acceptance": _acceptance(),
            },
        )
    assert "allowed_paths" in str(excinfo.value)
    assert "无法实施" in str(excinfo.value)


def test_from_uncovered_verify_file_rejected(task_env, tmp_path, capsys):
    payload = _full_payload()
    payload["allowed_paths"] = ["src/**"]  # 未覆盖 tests/test_app.py

    assert _create_from(task_env, tmp_path, payload) == 1
    err = capsys.readouterr().err
    assert "tests/test_app.py" in err
    assert "allowed_paths" in err


def test_validate_and_start_reject_uncovered_acceptance_file(task_env):
    result = create_task(
        task_env["root"],
        "覆盖不足",
        risk="low",
        allowed_paths=["src/**"],
        acceptance=_acceptance(command="pytest tests/test_missing.py -q"),
        verify="pytest tests/test_missing.py -q",
    )
    validation = validate_task(task_env["root"], result["task"])
    assert validation["ok"] is False
    assert any("tests/test_missing.py" in item for item in validation["errors"])

    with pytest.raises(TaskError, match="tests/test_missing.py"):
        start_task(task_env["root"], result["task"])


def test_direct_create_empty_allowed_warns_then_validate_start_reject(task_env):
    result = create_task(
        task_env["root"], "无路径实现", risk="low", acceptance=_acceptance()
    )
    assert result["status"] == "ready"
    assert any("allowed_paths" in item for item in result["warnings"])
    assert any("无法实施" in item for item in result["warnings"])

    validation = validate_task(task_env["root"], result["task"])
    assert validation["ok"] is False
    assert any("allowed_paths" in item for item in validation["errors"])

    with pytest.raises(TaskError, match="allowed_paths"):
        start_task(task_env["root"], result["task"])


def test_acceptance_human_target_not_required_path(task_env):
    """acceptance.target 为人工说明文本时不应误判为未覆盖文件。"""
    result = create_task(
        task_env["root"],
        "人工 target",
        risk="low",
        allowed_paths=["src/**"],
        acceptance=[
            {"id": "A1", "method": "demonstration", "target": "通过", "expect": "通过"}
        ],
    )
    validation = validate_task(task_env["root"], result["task"])
    assert validation["ok"] is True, validation["errors"]
    started = start_task(task_env["root"], result["task"])
    assert started["status"] == "in_progress"


# ---------------------------------------------------------------------------
# A3：inputs 声明但不可读
# ---------------------------------------------------------------------------


def test_inputs_missing_warns_and_start_rejects(task_env):
    result = create_task(
        task_env["root"],
        "输入缺失",
        risk="low",
        allowed_paths=["src/**"],
        acceptance=_acceptance(),
        inputs={"standards": ["standards/MISSING.md"]},
    )
    assert any("inputs 声明但不可读" in item for item in result["warnings"])

    validation = validate_task(task_env["root"], result["task"])
    assert validation["ok"] is True  # warning 不阻断 validate
    assert any("inputs 声明但不可读" in item for item in validation["warnings"])

    with pytest.raises(TaskError, match="inputs 声明但不可读"):
        start_task(task_env["root"], result["task"])


def test_from_missing_inputs_rejected_with_repair_path(task_env, tmp_path, capsys):
    payload = _full_payload()
    payload["inputs"] = {"standards": ["standards/MISSING.md"]}

    assert _create_from(task_env, tmp_path, payload) == 1
    err = capsys.readouterr().err
    assert "standards/MISSING.md" in err
    assert "期望路径" in err


# ---------------------------------------------------------------------------
# A4：部分字段、手工 TASK.yaml、既有完整卡回归
# ---------------------------------------------------------------------------


def test_manual_task_yaml_complete_validate_and_start_ok(task_env):
    _write_manual(task_env["contract"], _manual_task(["src/**"]))

    validation = validate_task(task_env["root"], TASK_ID)
    assert validation["ok"] is True, validation["errors"]

    started = start_task(task_env["root"], TASK_ID)
    assert started["status"] == "in_progress"


def test_manual_task_yaml_empty_allowed_validate_and_start_reject(task_env):
    _write_manual(task_env["contract"], _manual_task([]))

    validation = validate_task(task_env["root"], TASK_ID)
    assert validation["ok"] is False
    assert any("allowed_paths" in item for item in validation["errors"])

    with pytest.raises(TaskError, match="allowed_paths"):
        start_task(task_env["root"], TASK_ID)


def test_complete_card_regression_like_t024(task_env):
    """T024 类已补全卡：allowed_paths/deliverables/inputs 完整时行为不变。"""
    result = create_task(
        task_env["root"],
        "完整卡回归",
        kind="fix",
        risk="low",
        allowed_paths=["src/**", "tests/**"],
        deliverables=[
            {"path": "src/app.py", "note": "实现"},
            {"path": "tests/test_app.py", "note": "测试"},
        ],
        inputs={"standards": ["standards/DEMO.md"]},
        acceptance=_acceptance(command="pytest tests/test_app.py -q"),
        verify="pytest tests/test_app.py -q",
    )
    assert result["status"] == "ready"
    assert result["warnings"] == []

    _, data = load_task(task_env["root"], result["task"])
    assert data["deliverables"][0]["path"] == "src/app.py"
    assert data["inputs"] == {"standards": ["standards/DEMO.md"]}

    validation = validate_task(task_env["root"], result["task"])
    assert validation["ok"] is True, validation["errors"]

    started = start_task(task_env["root"], result["task"])
    assert started["status"] == "in_progress"

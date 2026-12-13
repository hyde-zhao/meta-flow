"""R3-P4-T076：doctor phase 同源与归档 VR legacy layer 分层（V1/V2/V4/V6）。

DP-R3-P4-1.3.5 §3.3B/§3.3C：
- current.json phase 合法集合与 state.VALID_PHASES 同源（P1–P6）；
- P6 active/closed 不报非法；P7/p6/随机值仍 FAIL；
- 归档 VR legacy layer 仅 warning（不进入 doctor errors）；活动 VR 仍严格。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from meta_flow import state, workspace


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    return path


def _set_state(contract: Path, phase: str, phase_status: str = "active") -> None:
    (contract / "state" / "current.json").write_text(
        json.dumps(
            {"roadmap": "R3", "phase": phase, "phase_status": phase_status},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _doctor_errors(contract: Path) -> list[str]:
    errors: list[str] = []
    workspace._doctor_planning_data(contract, errors)
    return errors


@pytest.fixture()
def contract(tmp_path: Path) -> Path:
    root = tmp_path / "demo-contract"
    (root / "state").mkdir(parents=True)
    (root / "verification").mkdir()
    (root / "archive" / "R2" / "verification").mkdir(parents=True)
    _write_yaml(
        root / "roadmap" / "ROADMAP.yaml",
        {"roadmaps": [{"id": "R3", "status": "active"}]},
    )
    _write_yaml(
        root / "requirements" / "REQUIREMENTS.yaml",
        {"schema": 1, "requirements": []},
    )
    _write_yaml(
        root / "knowledge" / "KNOWLEDGE.yaml",
        {
            "terms": [],
            "behaviors": [],
            "conventions": [],
            "preferences": [],
            "lessons": [],
        },
    )
    _write_yaml(
        root / "policies" / "CONTEXT-POLICY.yaml",
        {
            "state": {"max_bytes": 8192},
            "roles": {
                "worker": {
                    "deny": ["archive/**"],
                    "budget": {"files": 30, "bytes": 65536},
                }
            },
            "tiers": {
                "hot": ["roadmap/**"],
                "warm": ["specs/**"],
                "cold": ["archive/**"],
            },
        },
    )
    _set_state(root, "P4")
    return root


def test_doctor_phase_set_is_same_source_as_state() -> None:
    assert workspace.VALID_PHASES is state.VALID_PHASES
    assert tuple(state.VALID_PHASES) == ("P1", "P2", "P3", "P4", "P5", "P6")


def test_doctor_uses_state_valid_phases(monkeypatch: pytest.MonkeyPatch, contract: Path) -> None:
    monkeypatch.setattr(workspace, "VALID_PHASES", ("P1", "P2"))
    _set_state(contract, "P3")
    errors = _doctor_errors(contract)
    assert any("phase 非法" in error for error in errors), errors


@pytest.mark.parametrize(
    ("phase", "phase_status"),
    [
        ("P1", "active"),
        ("P2", "pending"),
        ("P3", "exited"),
        ("P4", "active"),
        ("P5", "done"),
        ("P6", "active"),
        ("P6", "closed"),
    ],
)
def test_doctor_accepts_valid_phase(
    contract: Path, phase: str, phase_status: str
) -> None:
    _set_state(contract, phase, phase_status)
    errors = _doctor_errors(contract)
    assert not any(
        "phase 非法" in error or "phase_status 非法" in error for error in errors
    ), errors


@pytest.mark.parametrize("phase", ["P7", "p6", "random", ""])
def test_doctor_rejects_invalid_phase(contract: Path, phase: str) -> None:
    _set_state(contract, phase)
    errors = _doctor_errors(contract)
    assert any("phase 非法" in error for error in errors), errors


def test_doctor_rejects_invalid_phase_status(contract: Path) -> None:
    _set_state(contract, "P6", "random")
    errors = _doctor_errors(contract)
    assert any("phase_status 非法" in error for error in errors), errors


def test_doctor_archive_legacy_layer_warns_not_fails(contract: Path) -> None:
    _write_yaml(
        contract / "archive" / "R2" / "verification" / "VR-0007.yaml",
        {
            "id": "VR-0007",
            "layer": "integration",
            "scope": "legacy archive verification",
            "result": "PASS",
        },
    )
    errors = _doctor_errors(contract)
    assert not any("layer 非法" in error for error in errors), errors
    warnings = workspace.archive_vr_legacy_warnings(contract)
    assert any(
        "归档 VR legacy layer" in warning
        and "VR-0007" in warning
        and "migrate-archive" in warning
        for warning in warnings
    ), warnings


def test_doctor_active_legacy_layer_still_fails(contract: Path) -> None:
    _write_yaml(
        contract / "verification" / "VR-0001.yaml",
        {
            "id": "VR-0001",
            "layer": "integration",
            "scope": "active verification",
            "result": "PASS",
        },
    )
    errors = _doctor_errors(contract)
    assert any("VR-0001 layer 非法" in error for error in errors), errors


def test_doctor_warnings_include_archive_legacy_layer(
    tmp_path: Path,
    contract: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import meta_flow.docmodel as docmodel

    monkeypatch.setattr(docmodel, "check", lambda *args, **kwargs: [])
    _write_yaml(
        contract / "archive" / "R2" / "verification" / "VR-0007.yaml",
        {
            "id": "VR-0007",
            "layer": "integration",
            "scope": "legacy archive verification",
            "result": "PASS",
        },
    )
    (tmp_path / ".meta-flow").mkdir()
    _write_yaml(
        tmp_path / ".meta-flow" / "workspace.yaml",
        {"schema": 1, "project_id": "demo", "contract_dir": "demo-contract"},
    )
    warnings = workspace.doctor_warnings(tmp_path)
    assert any("归档 VR legacy layer" in warning for warning in warnings), warnings


def _task_bundle(
    contract: Path, *, task_id: str = "R3-P4-T001", status: str = "in_progress"
) -> Path:
    bundle = (
        contract
        / "roadmap"
        / "R3"
        / "phases"
        / "P4"
        / "tasks"
        / f"T{task_id[-3:]}"
    )
    bundle.mkdir(parents=True, exist_ok=True)
    _write_yaml(
        bundle / "TASK.yaml",
        {"id": task_id, "status": status, "kind": "implement", "roadmap": "R3"},
    )
    (bundle / "evidence").mkdir(exist_ok=True)
    return bundle


def test_evidence_threshold_flags_active_raw_artifact(contract: Path) -> None:
    """0143/N1：活动任务的原始日志超过单文件阈值时 doctor process 报错。"""
    from meta_flow import doctor as process_doctor

    bundle = _task_bundle(contract)
    (bundle / "evidence" / "run.log").write_bytes(
        b"x" * (process_doctor.EVIDENCE_MAX_FILE_BYTES + 1)
    )
    issues = process_doctor.evidence_threshold_issues(contract)
    assert any(
        "原始日志/运行产物超阈值" in issue and "run.log" in issue for issue in issues
    ), issues


def test_evidence_threshold_flags_count_and_total(contract: Path) -> None:
    """0143：证据文件数与总 payload 超阈值时报错，摘要仍在索引中。"""
    from meta_flow import doctor as process_doctor

    bundle = _task_bundle(contract)
    evidence = bundle / "evidence"
    for index in range(process_doctor.EVIDENCE_MAX_FILES + 1):
        (evidence / f"case-{index}.md").write_text("# summary\n", encoding="utf-8")
    issues = process_doctor.evidence_threshold_issues(contract)
    assert any("证据文件数超阈值" in issue for issue in issues), issues

    for path in evidence.iterdir():
        path.unlink()
    big = evidence / "payload.md"
    big.write_bytes(b"x" * (process_doctor.EVIDENCE_MAX_TOTAL_BYTES + 1))
    issues = process_doctor.evidence_threshold_issues(contract)
    assert any("证据 payload 超阈值" in issue for issue in issues), issues


def test_evidence_threshold_grandfathers_accepted_and_ignores_internal(
    contract: Path,
) -> None:
    """0143/A4：已 accepted 的存量证据不清理；内部快照不计入阈值。"""
    from meta_flow import doctor as process_doctor

    accepted = _task_bundle(contract, task_id="R3-P4-T002", status="accepted")
    (accepted / "evidence" / "old.log").write_bytes(
        b"x" * (process_doctor.EVIDENCE_MAX_FILE_BYTES + 1)
    )
    active = _task_bundle(contract, task_id="R3-P4-T001")
    (active / "evidence" / "worktree-start.json").write_bytes(
        b"x" * (process_doctor.EVIDENCE_MAX_TOTAL_BYTES + 1)
    )
    issues = process_doctor.evidence_threshold_issues(contract)
    assert not issues, issues


def test_evidence_threshold_flags_runtime_artifact_dirs(contract: Path) -> None:
    """0143：evidence/ 下出现 __pycache__ 等运行产物目录时报错。"""
    from meta_flow import doctor as process_doctor

    bundle = _task_bundle(contract)
    cache = bundle / "evidence" / "__pycache__"
    cache.mkdir()
    (cache / "probe.pyc").write_bytes(b"x")
    issues = process_doctor.evidence_threshold_issues(contract)
    assert any("运行产物目录" in issue and "__pycache__" in issue for issue in issues), issues

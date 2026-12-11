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

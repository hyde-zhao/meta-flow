"""R3-P4-T005：SP 与 spec_lite 派发矩阵（API 级）。"""

from __future__ import annotations

import pytest
import yaml

from meta_flow import state, widp
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.workspace import workspace_init


def _env(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    install_root(root)
    workspace_init(root, "Demo", roadmap="R3", phase="P1")
    return root, root / "demo-contract"


def _set_phase(contract, phase="P4"):
    data = state.read_current(contract)
    data.update({"phase": phase, "phase_status": "active", "phase_empty": False})
    state.write_current(contract, data)


def _dp(contract, *, sp_id="SP-07", sp_status="accepted", dp_status="accepted", phase="P4"):
    meta = {
        "id": f"DP-R3-{phase}-01",
        "title": "DP-lite",
        "type": "design-package",
        "status": dp_status,
        "owner": "designer",
        "roadmap": "R3",
        "phase": phase,
        "pipeline": "WIDP",
        "requirements": ["REQ-0001"],
        "mfps": [],
        "specs": ["SPEC-R3-PROCESS"],
        "subprojects": ["meta-flow"],
        "spec_packages": [
            {
                "id": sp_id,
                "subproject": "meta-flow",
                "modules": ["M4"],
                "work_items": ["REQ-0001"],
                "specs": ["SPEC-R3-PROCESS"],
                "acceptance": ["A1"],
                "status": sp_status,
            }
        ],
    }
    directory = contract / "roadmap" / "R3" / "phases" / phase / "design"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{meta['id']}.md"
    path.write_text(
        "---\n" + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True) + "---\n",
        encoding="utf-8",
    )
    return path


def _lite():
    return {
        "scope": "轻量任务",
        "interfaces": [],
        "acceptance": ["ok"],
        "dependencies": [],
    }


def _task(phase="P4", *, spec_package=None, spec_lite=None, scope_mode="single_subproject"):
    return {
        "kind": "implement",
        "roadmap": "R3",
        "phase": phase,
        "delivery": "meta-flow",
        "scope": {"mode": scope_mode},
        "spec_package": spec_package,
        "spec_lite": spec_lite,
    }


def test_dispatch_p4_spec_lite_warning(tmp_path, monkeypatch):
    root, contract = _env(tmp_path, monkeypatch)
    _set_phase(contract)
    result = widp.dispatch_issues(contract, _task(spec_lite=_lite()))
    assert result["errors"] == []
    assert any("spec_lite" in warning for warning in result["warnings"])


@pytest.mark.parametrize("phase", ["P2", "P3"])
def test_dispatch_p2_p3_spec_lite_denied(tmp_path, monkeypatch, phase):
    root, contract = _env(tmp_path, monkeypatch)
    _set_phase(contract, phase)
    result = widp.dispatch_issues(contract, _task(phase=phase, spec_lite=_lite()))
    assert any("spec_lite" in error for error in result["errors"])


def test_dispatch_unknown_sp_denied(tmp_path, monkeypatch):
    root, contract = _env(tmp_path, monkeypatch)
    _set_phase(contract)
    _dp(contract, sp_id="SP-07")
    result = widp.dispatch_issues(contract, _task(spec_package="SP-99"))
    assert any("未找到 accepted SP" in error for error in result["errors"])


def test_dispatch_cross_subproject_spec_lite_denied(tmp_path, monkeypatch):
    root, contract = _env(tmp_path, monkeypatch)
    _set_phase(contract)
    result = widp.dispatch_issues(
        contract, _task(spec_lite=_lite(), scope_mode="cross_subproject")
    )
    assert any("spec_lite 仅限单子项目" in error for error in result["errors"])


def test_dispatch_spec_lite_shape_errors(tmp_path, monkeypatch):
    root, contract = _env(tmp_path, monkeypatch)
    _set_phase(contract)
    result = widp.dispatch_issues(contract, _task(spec_lite={"scope": "x"}))
    assert result["errors"]
    assert widp.spec_lite_issues({"spec_lite": []})


def test_dispatch_spec_package_and_spec_lite_exclusive(tmp_path, monkeypatch):
    root, contract = _env(tmp_path, monkeypatch)
    _set_phase(contract)
    _dp(contract, sp_id="SP-07")
    result = widp.dispatch_issues(
        contract, _task(spec_package="SP-07", spec_lite=_lite())
    )
    assert any("只能二选一" in error for error in result["errors"])


def test_dispatch_release_task_bypasses_spec_rules(tmp_path, monkeypatch):
    root, contract = _env(tmp_path, monkeypatch)
    _set_phase(contract)
    task = _task()
    task["release_version"] = "1" + chr(46) + "3" + chr(46) + "1"
    result = widp.dispatch_issues(contract, task)
    assert result == {"errors": [], "warnings": []}


def test_p2_design_sources_unchanged(tmp_path, monkeypatch):
    root, contract = _env(tmp_path, monkeypatch)
    _set_phase(contract)
    _dp(contract, sp_id="SP-01", phase="P2")
    packages, errors = widp.collect_spec_packages(contract, "R3")
    assert errors == []
    assert set(packages) == {"SP-01"}
    assert packages["SP-01"]["_source"] == "p2"
    assert widp.dp_lite_meta_list(contract, "R3") == []

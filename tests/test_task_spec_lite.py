"""R3-P4-T005：P4 与 P5 DP-lite 识别与 spec_lite 派发（MFP-0068）。"""

from __future__ import annotations

import json

import pytest
import yaml

from meta_flow import design, state, task, widp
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


def _spec_package(sp_id="SP-07", *, status="accepted", subproject="meta-flow"):
    return {
        "id": sp_id,
        "subproject": subproject,
        "modules": ["M4"],
        "work_items": ["REQ-0001"],
        "specs": ["SPEC-R3-PROCESS"],
        "acceptance": ["A1"],
        "status": status,
    }


def _write_dp(
    contract,
    *,
    dp_id="DP-R3-P4-01",
    phase="P4",
    spec_packages=None,
    location="phase",
    status="accepted",
):
    meta = {
        "id": dp_id,
        "title": "P4 DP-lite",
        "type": "design-package",
        "status": status,
        "owner": "designer",
        "roadmap": "R3",
        "phase": phase,
        "pipeline": "WIDP",
        "requirements": ["REQ-0001"],
        "mfps": [],
        "specs": ["SPEC-R3-PROCESS"],
        "subprojects": ["meta-flow"],
        "spec_packages": list(spec_packages or [_spec_package()]),
    }
    if location == "specs":
        directory = contract / "specs"
    else:
        directory = contract / "roadmap" / "R3" / "phases" / phase / "design"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{dp_id}.md"
    path.write_text(
        "---\n"
        + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True)
        + "---\n# DP\n",
        encoding="utf-8",
    )
    return path


def _lite(scope="单子项目轻量任务", acceptance=None):
    return {
        "scope": scope,
        "interfaces": [],
        "acceptance": list(acceptance or ["验收通过"]),
        "dependencies": [],
    }


def _create_it(root, *, spec_package=None, spec_lite=None, **overrides):
    kwargs = {
        "kind": "implement",
        "delivery": "meta-flow",
        "risk": "low",
        "allowed_paths": ["src/**"],
        "acceptance": [{"id": "A1", "expect": "ok"}],
        "module": "M4",
        "spec_package": spec_package,
        "spec_lite": spec_lite,
        "effort": "M",
        "estimate": {"vu": 1, "effort_hours": 1, "confidence": "medium"},
        "verify": "pytest -q",
        "actor_role": "manager",
        "with_review": False,
    }
    kwargs.update(overrides)
    return task.create_task(root, "IT", **kwargs)


@pytest.mark.parametrize("phase", ["P2", "P3"])
def test_p2_p3_spec_lite_denied(tmp_path, monkeypatch, phase):
    root, contract = _env(tmp_path, monkeypatch)
    _set_phase(contract, phase)
    with pytest.raises(task.TaskError, match="spec_lite"):
        _create_it(root, spec_lite=_lite())
    issues = widp.dispatch_issues(
        contract,
        {
            "kind": "implement",
            "roadmap": "R3",
            "phase": phase,
            "delivery": "meta-flow",
            "scope": {"mode": "single_subproject"},
            "spec_package": None,
            "spec_lite": _lite(),
        },
    )
    assert any("spec_lite" in error for error in issues["errors"])


def test_unknown_sp_denied(tmp_path, monkeypatch):
    root, contract = _env(tmp_path, monkeypatch)
    _set_phase(contract, "P4")
    _write_dp(contract, spec_packages=[_spec_package("SP-07")])
    with pytest.raises(task.TaskError, match="未找到 accepted SP"):
        _create_it(root, spec_package="SP-99")


def test_cross_subproject_spec_lite_denied(tmp_path, monkeypatch):
    root, contract = _env(tmp_path, monkeypatch)
    _set_phase(contract, "P4")
    issues = widp.dispatch_issues(
        contract,
        {
            "kind": "implement",
            "roadmap": "R3",
            "phase": "P4",
            "delivery": "meta-flow",
            "scope": {"mode": "cross_subproject"},
            "spec_package": None,
            "spec_lite": _lite(),
        },
    )
    assert any("spec_lite 仅限单子项目" in error for error in issues["errors"])
    with pytest.raises(task.TaskError, match="spec_lite 仅限单子项目"):
        _create_it(
            root,
            spec_lite=_lite(),
            scope_mode="cross_subproject",
            scope_projects=["meta-flow"],
            scope_operations=["read"],
            scope_justification="跨项目验证",
        )


@pytest.mark.parametrize("phase", ["P2", "P3"])
def test_from_spec_lite_denied_in_p2_p3(tmp_path, monkeypatch, phase):
    root, contract = _env(tmp_path, monkeypatch)
    _set_phase(contract, phase)
    with pytest.raises(task.TaskError, match="spec_lite"):
        task.create_task(
            root,
            "",
            from_data={
                "title": "from spec_lite",
                "kind": "implement",
                "delivery": "meta-flow",
                "allowed_paths": ["src/**"],
                "acceptance": [{"id": "A1", "expect": "ok"}],
                "module": "M4",
                "spec_package": None,
                "spec_lite": _lite(),
                "estimate": {"vu": 1, "effort_hours": 1, "confidence": "medium"},
                "verify": "pytest -q",
            },
            actor_role="manager",
        )


def test_p2_spec_lite_validate_start_denied(tmp_path, monkeypatch):
    root, contract = _env(tmp_path, monkeypatch)
    _set_phase(contract, "P4")
    created = _create_it(root, spec_lite=_lite())
    path, data = task.load_task(root, created["task"])
    data["phase"] = "P2"
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    validation = task.validate_task(root, created["task"])
    assert validation["ok"] is False
    assert any("spec_lite" in error for error in validation["errors"])
    with pytest.raises(task.TaskError, match="spec_lite"):
        task.start_task(root, created["task"])


@pytest.mark.parametrize("phase", ["P4", "P5"])
def test_p4_p5_single_subproject_spec_lite_allowed(tmp_path, monkeypatch, phase):
    root, contract = _env(tmp_path, monkeypatch)
    _set_phase(contract, phase)
    created = _create_it(root, spec_lite=_lite())
    assert created["status"] == "ready"
    _, data = task.load_task(root, created["task"])
    assert data["spec_package"] is None
    assert data["spec_lite"]["scope"] == "单子项目轻量任务"
    assert any("spec_lite" in warning for warning in data["spec_package_warnings"])
    validated = task.validate_task(root, created["task"])
    assert validated["ok"] is True
    assert any("spec_lite" in warning for warning in validated["warnings"])
    started = task.start_task(root, created["task"])
    assert started["status"] == "in_progress"
    assert any(
        "spec_lite" in warning for warning in started["spec_package_warnings"]
    )


def test_p4_spec_lite_cli_create_validate(tmp_path, monkeypatch, capsys):
    root, contract = _env(tmp_path, monkeypatch)
    _set_phase(contract, "P4")
    monkeypatch.setenv("MF_ROLE", "manager")
    from meta_flow.cli import main

    capsys.readouterr()
    assert (
        main(
            [
                "task",
                "create",
                "--project-dir",
                str(root),
                "--title",
                "CLI lite",
                "--kind",
                "implement",
                "--delivery",
                "meta-flow",
                "--allowed-path",
                "src/**",
                "--acceptance",
                "ok",
                "--module",
                "M4",
                "--spec-lite",
                "{scope: x, interfaces: [], acceptance: [ok], dependencies: []}",
                "--verify",
                "pytest -q",
                "--estimate",
                "{vu: 1, effort_hours: 1, confidence: medium}",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "R3-P4-T001" in out
    assert main(["task", "validate", "R3-P4-T001", "--project-dir", str(root), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True


def test_p4_dp_lite_discovery(tmp_path, monkeypatch, capsys):
    root, contract = _env(tmp_path, monkeypatch)
    _set_phase(contract, "P4")
    phase_dp = _write_dp(contract, spec_packages=[_spec_package("SP-07")])
    specs_dp = _write_dp(
        contract,
        dp_id="DP-R3-P4-02",
        spec_packages=[_spec_package("SP-08")],
        location="specs",
    )
    _write_dp(
        contract,
        dp_id="DP-R3-01",
        phase="P2",
        spec_packages=[_spec_package("SP-01")],
    )
    assert phase_dp.is_file() and specs_dp.is_file()
    packages, errors = widp.collect_spec_packages(contract, "R3")
    assert errors == []
    assert {"SP-01", "SP-07", "SP-08"} <= set(packages)
    assert packages["SP-07"]["_source"] == "dp_lite"
    p2_only, _ = widp.collect_spec_packages(contract, "R3", include_dp_lite=False)
    assert set(p2_only) == {"SP-01"}
    assert widp.find_dp_lite(contract, "R3", "DP-R3-P4-01") is not None
    for sp_id in ("SP-07", "SP-08"):
        created = _create_it(root, spec_package=sp_id)
        assert created["status"] == "ready"

    monkeypatch.setenv("MF_ROLE", "manager")
    from meta_flow.cli import main

    capsys.readouterr()
    assert main(["design", "list", "--project-dir", str(root), "--json"]) == 0
    listed = {item["id"] for item in json.loads(capsys.readouterr().out)}
    assert {"DP-R3-P4-01", "DP-R3-P4-02", "DP-R3-01"} <= listed

    assert (
        main(["design", "show", "DP-R3-P4-01", "--project-dir", str(root), "--json"])
        == 0
    )
    shown = json.loads(capsys.readouterr().out)
    assert shown["id"] == "DP-R3-P4-01"
    assert shown["status"] == "accepted"

    draft = _write_dp(
        contract,
        dp_id="DP-R3-P4-03",
        status="draft",
        spec_packages=[_spec_package("SP-09", status="draft")],
    )
    assert (
        main(
            [
                "design",
                "accept",
                "DP-R3-P4-03",
                "--project-dir",
                str(root),
                "--verdict",
                "PASS",
                "--sp-status",
                "SP-09=accepted",
            ]
        )
        == 0
    )
    meta = design.read_design(draft)
    assert meta["status"] == "accepted"
    assert meta["spec_packages"][0]["status"] == "accepted"
    packages2, _ = widp.collect_spec_packages(contract, "R3")
    assert packages2["SP-09"]["_source"] == "dp_lite"


def test_p4_dp_lite_unaccepted_sp_denied(tmp_path, monkeypatch):
    root, contract = _env(tmp_path, monkeypatch)
    _set_phase(contract, "P4")
    _write_dp(contract, spec_packages=[_spec_package("SP-07", status="draft")])
    with pytest.raises(task.TaskError, match="未 accepted SP 不得派发"):
        _create_it(root, spec_package="SP-07")
    _write_dp(
        contract,
        dp_id="DP-R3-P4-02",
        status="draft",
        spec_packages=[_spec_package("SP-08")],
    )
    with pytest.raises(task.TaskError, match="未找到 accepted SP"):
        _create_it(root, spec_package="SP-08")


def test_spec_lite_shape_and_exclusivity(tmp_path, monkeypatch):
    root, contract = _env(tmp_path, monkeypatch)
    _set_phase(contract, "P4")
    with pytest.raises(task.TaskError, match="spec_lite"):
        _create_it(root, spec_lite={"scope": "缺字段"})
    _write_dp(contract, spec_packages=[_spec_package("SP-07")])
    with pytest.raises(task.TaskError, match="只能二选一"):
        _create_it(root, spec_package="SP-07", spec_lite=_lite())
    with pytest.raises(task.TaskError, match="必须引用 accepted SP 或提供 spec_lite"):
        _create_it(root)
    assert widp.spec_lite_issues(
        {
            "spec_lite": {
                "scope": "x",
                "interfaces": [],
                "acceptance": [],
                "dependencies": [],
            }
        }
    )


def test_state_rebuild_with_spec_lite_task(tmp_path, monkeypatch):
    root, contract = _env(tmp_path, monkeypatch)
    _set_phase(contract, "P4")
    created = _create_it(root, spec_lite=_lite())
    data = state.rebuild(contract)
    assert data["counts"]["ready"] == 1
    assert state.reconcile(contract) == []
    _, loaded = task.load_task(root, created["task"])
    assert loaded["spec_lite"]["scope"] == "单子项目轻量任务"


def test_p2_frozen_spm_not_changed_by_dp_lite(tmp_path, monkeypatch):
    root, contract = _env(tmp_path, monkeypatch)
    _set_phase(contract, "P4")
    _write_dp(
        contract,
        dp_id="DP-R3-01",
        phase="P2",
        spec_packages=[_spec_package("SP-01")],
    )
    frozen_path = widp.freeze_spm(contract, "R3")
    assert frozen_path is not None
    _write_dp(contract, spec_packages=[_spec_package("SP-07")])
    frozen = widp.load_frozen_spm(contract, "R3")
    assert {item["id"] for item in frozen["spec_packages"]} == {"SP-01"}
    created = _create_it(root, spec_package="SP-07")
    assert created["status"] == "ready"
    assert set(widp.validate_p2_exit(contract, "R3")["spec_packages"]) == {"SP-01"}

def test_p4_from_spec_lite_allowed(tmp_path, monkeypatch):
    root, contract = _env(tmp_path, monkeypatch)
    _set_phase(contract, "P4")
    created = task.create_task(
        root,
        "",
        from_data={
            "title": "from spec_lite P4",
            "kind": "implement",
            "delivery": "meta-flow",
            "risk": "low",
            "allowed_paths": ["src/**"],
            "acceptance": [{"id": "A1", "expect": "ok"}],
            "module": "M4",
            "spec_package": None,
            "spec_lite": _lite(),
            "effort": "M",
            "estimate": {"vu": 1, "effort_hours": 1, "confidence": "medium"},
            "verify": "pytest -q",
        },
        actor_role="manager",
        with_review=False,
    )
    assert created["status"] == "ready"

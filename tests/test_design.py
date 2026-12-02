"""R3-P4-T005：mf design 对 P4 与 P5 DP-lite 的识别。"""

from __future__ import annotations

import json

import yaml

from meta_flow import design, state
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.workspace import workspace_add_project, workspace_init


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


def _dp(
    contract,
    *,
    dp_id="DP-R3-P4-01",
    phase="P4",
    status="accepted",
    sp_id="SP-07",
    sp_status="accepted",
    location="phase",
    subprojects=None,
):
    meta = {
        "id": dp_id,
        "title": "DP-lite",
        "type": "design-package",
        "status": status,
        "owner": "designer",
        "roadmap": "R3",
        "phase": phase,
        "pipeline": "WIDP",
        "requirements": ["REQ-0001"],
        "mfps": [],
        "specs": ["SPEC-R3-PROCESS"],
        "subprojects": list(subprojects or ["meta-flow"]),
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
    if location == "specs":
        directory = contract / "specs"
    else:
        directory = contract / "roadmap" / "R3" / "phases" / phase / "design"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{dp_id}.md"
    path.write_text(
        "---\n" + yaml.safe_dump(meta, sort_keys=False, allow_unicode=True) + "---\n",
        encoding="utf-8",
    )
    return path


def test_design_cli_lists_and_shows_p4_dp_lite(tmp_path, monkeypatch, capsys):
    root, contract = _env(tmp_path, monkeypatch)
    _set_phase(contract)
    p4_phase = _dp(contract, dp_id="DP-R3-P4-01")
    p4_specs = _dp(
        contract,
        dp_id="DP-R3-P4-02",
        sp_id="SP-08",
        location="specs",
    )
    p2 = _dp(contract, dp_id="DP-R3-01", phase="P2", sp_id="SP-01")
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
    assert shown["phase"] == "P4"
    assert p4_phase.is_file() and p4_specs.is_file()
    assert p2.is_file()


def test_design_cli_accepts_draft_p4_dp_lite(tmp_path, monkeypatch, capsys):
    root, contract = _env(tmp_path, monkeypatch)
    _set_phase(contract)
    draft = _dp(
        contract,
        dp_id="DP-R3-P4-03",
        status="draft",
        sp_id="SP-09",
        sp_status="draft",
    )
    monkeypatch.setenv("MF_ROLE", "manager")
    from meta_flow.cli import main

    capsys.readouterr()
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
    assert meta["manager_verdict"] == "PASS"
    assert meta["spec_acceptance"]["accepted_by"] == "manager"


def test_design_cli_p2_only_unchanged(tmp_path, monkeypatch, capsys):
    root, contract = _env(tmp_path, monkeypatch)
    _set_phase(contract)
    _dp(contract, dp_id="DP-R3-01", phase="P2", sp_id="SP-01")
    monkeypatch.setenv("MF_ROLE", "manager")
    from meta_flow.cli import main

    capsys.readouterr()
    assert main(["design", "list", "--project-dir", str(root), "--json"]) == 0
    listed = {item["id"] for item in json.loads(capsys.readouterr().out)}
    assert listed == {"DP-R3-01"}


def test_worker_design_list_filters_other_subproject_dp_lite(
    tmp_path, monkeypatch, capsys
):
    root, contract = _env(tmp_path, monkeypatch)
    _set_phase(contract)
    own = _dp(contract, dp_id="DP-R3-P4-01")
    other = _dp(
        contract,
        dp_id="DP-R3-P4-02",
        sp_id="SP-08",
        subprojects=["other-subproject"],
    )
    workspace_add_project(root, "meta-flow", "meta-flow")
    monkeypatch.chdir(root / "meta-flow")
    from meta_flow.cli import main

    capsys.readouterr()
    assert main(["design", "list", "--project-dir", str(root), "--json"]) == 0
    listed = {item["id"] for item in json.loads(capsys.readouterr().out)}
    assert own.stem in listed
    assert other.stem not in listed

    assert (
        main(["design", "show", own.stem, "--project-dir", str(root), "--json"]) == 0
    )
    shown = json.loads(capsys.readouterr().out)
    assert shown["id"] == own.stem

    capsys.readouterr()
    assert main(["design", "show", other.stem, "--project-dir", str(root)]) == 3
    assert "只能查看包含本子项目" in capsys.readouterr().err

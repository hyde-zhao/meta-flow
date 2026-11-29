"""R2-P3-T007：R0/R1 历史只读回归。

新生命周期/版本/发布/关闭代码不得迁移或改写 legacy 数据：
- ROADMAP schema 1（无 lifecycle）、VERSION.yaml 含 flow_profile/phase_plan 只读兼容；
- legacy release manifest 可 list/show，文件内容与 hash 不变；
- phase show/roadmap show/status/docmodel 读取后历史文件零增量。
"""

from __future__ import annotations

import hashlib
import json

import pytest
import yaml

from meta_flow import docmodel, roadmap, verify
from meta_flow.cli import main
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.workspace import workspace_init


@pytest.fixture()
def legacy_env(tmp_path, monkeypatch):
    home = tmp_path / "global"
    monkeypatch.setenv("META_FLOW_HOME", str(home))
    bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    install_root(root)
    workspace_init(root, "Demo")
    contract = root / "demo-contract"

    version_path = contract / "roadmap" / "R1" / "VERSION.yaml"
    version_path.parent.mkdir(parents=True, exist_ok=True)
    version_path.write_text(
        yaml.safe_dump(
            {
                "schema": 1,
                "roadmap": "R1",
                "version_target": "1.1.0",
                "flow_profile": "program",
                "phase_plan": {"P2": {"mode": "merged_into", "target": "P1"}},
            },
            sort_keys=False,
            allow_unicode=True,
        ),
        encoding="utf-8",
    )

    release_path = contract / "release" / "RELEASE-1.0.0.yaml"
    release_path.parent.mkdir(parents=True, exist_ok=True)
    release_path.write_text(
        yaml.safe_dump(
            {
                "schema": 1,
                "project_version": "1.0.0",
                "roadmap": "R1",
                "stage": {"phase": "P5", "phase_status": "exited"},
                "frozen_at": "2026-01-01T00:00:00+00:00",
                "status": "frozen",
                "published": True,
            },
            sort_keys=False,
            allow_unicode=True,
        ),
        encoding="utf-8",
    )

    archive_dir = contract / "archive" / "R1"
    archive_dir.mkdir(parents=True, exist_ok=True)
    (archive_dir / "CLOSE.md").write_text("# R1 CLOSE\n", encoding="utf-8")
    (archive_dir / "INDEX.md").write_text("# R1 INDEX\n", encoding="utf-8")
    return root, contract


def _legacy_files(contract):
    return [
        contract / "roadmap" / "ROADMAP.yaml",
        contract / "roadmap" / "R1" / "VERSION.yaml",
        contract / "release" / "RELEASE-1.0.0.yaml",
        contract / "archive" / "R1" / "CLOSE.md",
        contract / "archive" / "R1" / "INDEX.md",
    ]


def _hashes(paths):
    return {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}


def test_legacy_phase_profile_and_release_read_only(legacy_env):
    root, contract = legacy_env
    before = _hashes(_legacy_files(contract))

    meta = roadmap.phase_plan(contract, "R1")
    assert meta["lifecycle"] == "legacy"
    assert meta["flow_profile"] == "program"
    assert set(meta["phase_plan"]) == set(roadmap.LEGACY_PHASES)

    view = roadmap.phase_view(root)
    assert view["lifecycle"] == "legacy"
    assert [item["phase"] for item in view["phases"]] == list(roadmap.LEGACY_PHASES)
    assert view["version_target"] in {"1.0.0", "1.1.0"}

    listed = verify.release_list(root)
    assert [item["version"] for item in listed["releases"]] == ["1.0.0"]
    shown = verify.show_release(root, "1.0.0")
    assert shown["schema"] == 1
    assert shown["published"] is True

    # legacy flow_profile/phase_plan 只读兼容：不产生退场错误，也不改写历史
    issues = docmodel.check(contract)
    assert not any("flow_profile 已退场" in issue for issue in issues)
    assert not any("phase_plan 已退场" in issue for issue in issues)

    assert _hashes(_legacy_files(contract)) == before


def test_legacy_cli_reads_do_not_mutate_history(legacy_env, monkeypatch, capsys):
    root, contract = legacy_env
    monkeypatch.setenv("MF_ROLE", "manager")
    before = _hashes(_legacy_files(contract))

    capsys.readouterr()
    assert main(["phase", "show", "--project-dir", str(root), "--json"]) == 0
    view = json.loads(capsys.readouterr().out)
    assert view["lifecycle"] == "legacy"
    assert [item["phase"] for item in view["phases"]] == list(roadmap.LEGACY_PHASES)

    assert main(["roadmap", "show", "--project-dir", str(root), "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["current"]["roadmap"] == "R1"

    assert main(["release", "list", "--project-dir", str(root), "--json"]) == 0
    releases = json.loads(capsys.readouterr().out)
    assert [item["version"] for item in releases["releases"]] == ["1.0.0"]

    assert main(["status", "--path", str(root)]) == 0
    out = capsys.readouterr().out
    assert "roadmap/version:" in out

    assert _hashes(_legacy_files(contract)) == before

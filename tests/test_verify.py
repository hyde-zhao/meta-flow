"""R3-P4-T076：VR ID 归档扫描、原子写入与 migrate-archive（V3/V5）。

DP-R3-P4-1.3.5 §3.3A/§3.3C：
- `mf verify record` 分配 VR ID 扫描活动 `verification/` + `archive/*/verification/`，
  归档后不复用；可选 `state/VR-SEQ` 单调序列；
- 临时文件 + rename，失败不产生半文件、原文件 bytes 不变；
- `mf verify migrate-archive --dry-run/--apply` 需显式 mapping/备份/ledger，默认不改写。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from meta_flow import cli, verify


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    return path


def _vr(vr_id: str, layer: str = "implementation") -> dict[str, Any]:
    return {
        "id": vr_id,
        "layer": layer,
        "scope": "test verification",
        "result": "PASS",
    }


@pytest.fixture()
def contract(tmp_path: Path) -> Path:
    root = tmp_path / "demo-contract"
    (root / "workspace").mkdir(parents=True)
    (root / ".meta-flow").mkdir()
    (root / ".meta-flow" / "role.yaml").write_text(
        "role: manager\nworkspace_root: ..\n", encoding="utf-8"
    )
    (root / "state").mkdir()
    (root / "state" / "current.json").write_text(
        json.dumps(
            {"roadmap": "R3", "phase": "P4", "phase_status": "active"},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (root / "verification").mkdir()
    (root / "archive" / "R2" / "verification").mkdir(parents=True)
    return root


def _archive_vr(contract: Path, vr_id: str, layer: str = "integration") -> Path:
    return _write_yaml(
        contract / "archive" / "R2" / "verification" / f"{vr_id}.yaml",
        _vr(vr_id, layer),
    )


def test_record_scans_active_and_archive_ids(contract: Path) -> None:
    _write_yaml(contract / "verification" / "VR-0002.yaml", _vr("VR-0002"))
    _archive_vr(contract, "VR-0007")
    item = verify.record_verification(
        contract,
        layer="implementation",
        scope="F3",
        result="PASS",
        evidence=["evidence/x.log"],
    )
    assert item["id"] == "VR-0008"
    assert (contract / "verification" / "VR-0008.yaml").is_file()
    assert not list((contract / "verification").glob("*.tmp*"))


def test_record_honors_vr_seq(contract: Path) -> None:
    (contract / "state" / "VR-SEQ").write_text("42\n", encoding="utf-8")
    item = verify.record_verification(
        contract,
        layer="implementation",
        scope="F3",
        result="PASS",
        evidence=["evidence/x.log"],
    )
    assert item["id"] == "VR-0043"


def test_record_failure_leaves_no_partial_file(
    contract: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    existing = _write_yaml(contract / "verification" / "VR-0001.yaml", _vr("VR-0001"))
    before = existing.read_bytes()

    def fail_replace(src: object, dst: object) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(verify.os, "replace", fail_replace)
    with pytest.raises(OSError):
        verify.record_verification(
            contract,
            layer="implementation",
            scope="F3",
            result="PASS",
            evidence=["evidence/x.log"],
        )
    assert existing.read_bytes() == before
    assert sorted(path.name for path in (contract / "verification").iterdir()) == [
        "VR-0001.yaml"
    ]


def test_show_finds_archived_vr_but_list_defaults_to_active(contract: Path) -> None:
    _archive_vr(contract, "VR-0007")
    data = verify.show_verification(contract, "VR-0007")
    assert data["id"] == "VR-0007"
    assert verify.list_verifications(contract) == []
    archived = verify.list_verifications(contract, include_archive=True)
    assert [item["id"] for item in archived] == ["VR-0007"]


def test_migrate_archive_dry_run_default_no_rewrite(contract: Path) -> None:
    path = _archive_vr(contract, "VR-0009")
    before = path.read_bytes()
    result = verify.migrate_archive(
        contract, "VR-0009", mapping={"integration": "design"}
    )
    assert result["apply"] is False
    assert result["changed"] is False
    assert result["plan"][0]["from"] == "integration"
    assert result["plan"][0]["to"] == "design"
    assert path.read_bytes() == before
    assert not path.with_name("VR-0009.yaml.bak").exists()


def test_migrate_archive_requires_mapping_for_legacy_layer(contract: Path) -> None:
    _archive_vr(contract, "VR-0009")
    with pytest.raises(verify.VerifyError):
        verify.migrate_archive(contract, "VR-0009", apply=True, reason="legacy")


def test_migrate_archive_apply_requires_reason(contract: Path) -> None:
    _archive_vr(contract, "VR-0009")
    with pytest.raises(verify.VerifyError):
        verify.migrate_archive(
            contract,
            "VR-0009",
            mapping={"integration": "design"},
            apply=True,
        )


def test_migrate_archive_apply_writes_backup_ledger_and_audit(contract: Path) -> None:
    path = _archive_vr(contract, "VR-0009")
    before = path.read_bytes()
    result = verify.migrate_archive(
        contract,
        "VR-0009",
        mapping={"integration": "design"},
        apply=True,
        reason="legacy layer migration",
        actor="manager",
    )
    assert result["changed"] is True
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["layer"] == "design"
    assert data["archived_legacy"]["layer"] == "integration"
    assert data["archived_legacy"]["reason"] == "legacy layer migration"
    backup = path.with_name("VR-0009.yaml.bak")
    assert backup.read_bytes() == before
    ledger = (contract / "state" / "ledger.ndjson").read_text(encoding="utf-8")
    assert "verify.archive.migrated" in ledger
    assert "VR-0009" in ledger


def test_migrate_archive_rejects_active_vr(contract: Path) -> None:
    _write_yaml(contract / "verification" / "VR-0001.yaml", _vr("VR-0001"))
    with pytest.raises(verify.VerifyError):
        verify.migrate_archive(contract, "VR-0001", mapping={"x": "design"})


def test_migrate_archive_current_layer_is_noop(contract: Path) -> None:
    path = _archive_vr(contract, "VR-0010", layer="design")
    before = path.read_bytes()
    result = verify.migrate_archive(contract, "VR-0010")
    assert result["current"] is True
    assert result["changed"] is False
    assert path.read_bytes() == before
    assert not path.with_name("VR-0010.yaml.bak").exists()


def test_cli_parser_wires_migrate_archive(contract: Path) -> None:
    parser = cli.build_parser()
    namespace = parser.parse_args(
        [
            "verify",
            "migrate-archive",
            "VR-0009",
            "--project-dir",
            str(contract),
            "--mapping",
            "integration=design",
            "--apply",
            "--reason",
            "legacy",
        ]
    )
    assert namespace.func is cli._cmd_verify_migrate_archive
    assert namespace.mapping == ["integration=design"]
    assert namespace.apply is True


def test_cli_migrate_handler_dry_run(
    contract: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _archive_vr(contract, "VR-0009")
    namespace = argparse.Namespace(
        project_dir=str(contract),
        vr_id="VR-0009",
        mapping=["integration=design"],
        apply=False,
        dry_run=False,
        reason=None,
        json=False,
    )
    assert cli._cmd_verify_migrate_archive(namespace) == 0
    output = capsys.readouterr().out
    assert "dry-run" in output
    assert "未改写" in output

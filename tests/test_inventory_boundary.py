"""CHG-0042 inventory boundary tests: local state, archive, continuation inputs."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from meta_flow.inventory import Inspect, compare
from meta_flow.inventory.fixtures import (
    build_snapshot,
    candidate_manifest,
    support_matrix,
)
from meta_flow.inventory.report import export_sanitized

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)


def _inspect(snapshot):
    return Inspect(
        "machine-a",
        "meta-flow",
        "project",
        "auto",
        snapshot_root=snapshot.root,
        now=NOW,
    )


def test_boundary_local_mode_and_missing_old_logs_no_conflict(tmp_path: Path) -> None:
    snapshot = build_snapshot(tmp_path / "snap", old_logs_present=False, now=NOW)
    report = _inspect(snapshot)
    assert len(report.directories) == 4
    for directory in report.directories:
        boundary = directory.boundary
        assert boundary.archive["configured"] is False
        assert boundary.archive["mode"] == "local"
        assert boundary.archive["backend"] is None
        assert boundary.archive["confidence"] == "observed"
        assert boundary.text_baseline["readable"] is True
        assert boundary.text_baseline["files"] >= 1
        assert boundary.text_baseline["digest"]
        assert boundary.effective_snapshot["present"] is True
        assert boundary.effective_snapshot["version"] == "1.3.8"
        assert boundary.effective_snapshot["format_version"] == 2
        assert boundary.local_process_area["present"] is True
        assert boundary.local_process_area["accessible"] is True
        assert boundary.local_process_area["writable"] is True
        assert boundary.local_process_area["capacity_bytes"] == 1_000_000_000
        assert boundary.missing_old_logs is True
        assert boundary.missing_continuation_inputs == []
        assert boundary.affected_evidence_ids == []
    assert not {f.code for f in report.findings} & {
        "anchor_stale",
        "binding_mismatch",
        "command_package_mismatch",
    }

    result = compare([report], candidate_manifest("1.5.0"), support_matrix(), now=NOW)
    assert result.summary["conflict"] == 0
    assert result.summary["direct_upgrade"] == 4
    for conclusion in result.conclusions:
        assert conclusion.conclusion == "direct_upgrade"
        assert "old_logs_missing_no_conflict" in conclusion.notes
        assert "archive_local_mode" in conclusion.notes


def test_boundary_archive_unreachable_keeps_local_upgrade_and_lists_evidence(
    tmp_path: Path,
) -> None:
    snapshot = build_snapshot(
        tmp_path / "snap",
        boundary={
            "archive": {
                "configured": True,
                "backend": "s3",
                "reachable": False,
                "endpoint": "s3://admin:supersecret@example.invalid/archive",
                "bucket": "archive-bucket",
            },
            "evidence_index": {"e1": "local", "e7": "s3", "e9": "s3"},
        },
        now=NOW,
    )
    report = _inspect(snapshot)
    worker = next(d for d in report.directories if d.role == "worker")
    assert worker.boundary.archive["configured"] is True
    assert worker.boundary.archive["backend"] == "s3"
    assert worker.boundary.archive["reachable"] is False
    assert worker.boundary.archive["mode"] == "archive"
    assert worker.boundary.affected_evidence_ids == ["e7", "e9"]
    assert worker.boundary.local_process_area["accessible"] is True
    payload = export_sanitized(report)
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "supersecret" not in serialized
    assert "<redacted>" in worker.boundary.archive["endpoint_alias"]

    result = compare([report], candidate_manifest("1.5.0"), support_matrix(), now=NOW)
    # Local files are still usable -> local upgrade judgement is preserved.
    assert result.summary["direct_upgrade"] == 4
    for conclusion in result.conclusions:
        assert conclusion.conclusion == "direct_upgrade"
        assert "archive_unreachable" in conclusion.notes
        assert "local_upgrade_judgement_available" in conclusion.notes
        assert "evidence:e7" in conclusion.affected
        assert "evidence:e9" in conclusion.affected
        assert conclusion.evidence_refs == ["e7", "e9"]


def test_boundary_local_process_area_unavailable_is_unknown(tmp_path: Path) -> None:
    snapshot = build_snapshot(
        tmp_path / "snap",
        boundary={
            "local_process_area": {"accessible": False},
            "archive": {
                "configured": True,
                "backend": "s3",
                "reachable": False,
            },
            "evidence_index": {"e7": "s3"},
        },
        now=NOW,
    )
    report = _inspect(snapshot)
    worker = next(d for d in report.directories if d.role == "worker")
    assert worker.boundary.local_process_area["accessible"] is False
    result = compare([report], candidate_manifest("1.5.0"), support_matrix(), now=NOW)
    assert result.summary["unknown"] == 4
    for conclusion in result.conclusions:
        assert conclusion.conclusion == "unknown"
        assert "local_process_area_unavailable" in conclusion.basis_codes
        assert conclusion.next_action.code == "wait_for_operator_evidence"
        assert "evidence:e7" in conclusion.affected


def test_boundary_missing_snapshot_is_migration_not_host_conflict(tmp_path: Path) -> None:
    snapshot = build_snapshot(
        tmp_path / "snap",
        snapshot_state=False,
        boundary={
            "missing_continuation_inputs": [
                {"input_id": "p1", "task_id": "t1", "reason": "missing"},
                {"input_id": "e7", "task_id": "t2", "reason": "not provided"},
            ]
        },
        now=NOW,
    )
    report = _inspect(snapshot)
    worker = next(d for d in report.directories if d.role == "worker")
    assert worker.boundary.effective_snapshot["present"] is False
    assert worker.boundary.effective_snapshot["confidence"] == "missing"
    assert worker.boundary.text_baseline["readable"] is True
    assert len(worker.boundary.missing_continuation_inputs) == 2

    result = compare([report], candidate_manifest("1.5.0"), support_matrix(), now=NOW)
    assert result.summary["migration_required"] == 4
    for conclusion in result.conclusions:
        assert conclusion.conclusion == "migration_required"
        assert conclusion.conclusion != "conflict"
        assert "state_missing" in conclusion.basis_codes
        assert not set(conclusion.basis_codes) & {
            "binding_mismatch",
            "anchor_mismatch",
            "anchor_old_path",
        }
        state_gap = next(gap for gap in conclusion.gaps if gap["code"] == "state_missing")
        assert "STORE" in state_gap["detail"]
        assert "initial manifest" in state_gap["detail"]
        continuation = [
            gap for gap in conclusion.gaps if gap["code"] == "missing_continuation_input"
        ]
        assert len(continuation) == 2
        assert all(gap.get("separate") is True for gap in continuation)
        assert "input:p1" in conclusion.affected
        assert "task:t1" in conclusion.affected
        assert "input:e7" in conclusion.affected
        assert "task:t2" in conclusion.affected
        assert "missing_continuation_inputs_listed_separately" in conclusion.notes
        assert conclusion.next_action.code == "list_gaps_and_migrate"


def test_boundary_continuation_inputs_with_snapshot_still_direct_upgrade(
    tmp_path: Path,
) -> None:
    snapshot = build_snapshot(
        tmp_path / "snap",
        boundary={
            "missing_continuation_inputs": [
                {"input_id": "p1", "task_id": "t1", "reason": "missing"}
            ]
        },
        now=NOW,
    )
    report = _inspect(snapshot)
    result = compare([report], candidate_manifest("1.5.0"), support_matrix(), now=NOW)
    assert result.summary["conflict"] == 0
    assert result.summary["direct_upgrade"] == 4
    for conclusion in result.conclusions:
        assert conclusion.conclusion == "direct_upgrade"
        assert "input:p1" in conclusion.affected
        assert "task:t1" in conclusion.affected
        assert any(
            gap["code"] == "missing_continuation_input" and gap.get("separate") is True
            for gap in conclusion.gaps
        )


def test_boundary_state_format_conversion_requires_migration(tmp_path: Path) -> None:
    snapshot = build_snapshot(tmp_path / "snap", state_format_version=1, now=NOW)
    report = _inspect(snapshot)
    worker = next(d for d in report.directories if d.role == "worker")
    assert worker.boundary.effective_snapshot["format_version"] == 1
    result = compare([report], candidate_manifest("1.5.0"), support_matrix(), now=NOW)
    assert result.summary["migration_required"] == 4
    for conclusion in result.conclusions:
        assert conclusion.conclusion == "migration_required"
        assert "format_conversion" in conclusion.basis_codes
        assert any(gap["code"] == "format_conversion" for gap in conclusion.gaps)


def test_boundary_unknown_provenance_is_unknown_not_migration(tmp_path: Path) -> None:
    snapshot = build_snapshot(
        tmp_path / "snap",
        source_kind="unknown",
        distribution_manifest=False,
        snapshot_state=False,
        running_version="1.3.8",
        package_version="1.3.8",
        now=NOW,
    )
    report = _inspect(snapshot)
    assert report.package["source_kind"] == "unknown"
    assert report.package["provenance_known"] is False
    assert report.package["version"] is None
    result = compare([report], candidate_manifest("1.5.0"), support_matrix(), now=NOW)
    assert result.summary["unknown"] == 4
    for conclusion in result.conclusions:
        assert conclusion.conclusion == "unknown"
        assert "provenance_unknown" in conclusion.basis_codes
        assert conclusion.next_action.code == "resolve_provenance"

"""Compare, precedence, cross-machine matching, evidence and CLI tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from meta_flow.inventory import (
    Compare,
    Inspect,
    compare,
    match_reports,
    write_compare_evidence,
    write_inventory_evidence,
)
from meta_flow.inventory.fixtures import (
    build_snapshot,
    candidate_manifest,
    support_matrix,
)
from meta_flow.inventory.report import export_sanitized

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
CONFLICT_CODES = {
    "binding_mismatch",
    "command_package_mismatch",
    "anchor_stale",
    "anchor_mismatch",
    "anchor_old_path",
    "entry_missing",
    "entry_wrong_role",
    "entry_old_copy",
    "parent_entry_shadowing",
    "parent_skill_shadowing",
    "broken_reference",
    "entry_rule_version_missing",
    "entry_digest_mismatch",
    "skill_digest_mismatch",
    "template_digest_mismatch",
}


def _inspect(snapshot, **kwargs):
    return Inspect(
        "machine-a",
        "meta-flow",
        "project",
        "auto",
        snapshot_root=snapshot.root,
        now=NOW,
        **kwargs,
    )


def test_five_conclusions_and_precedence(tmp_path: Path) -> None:
    candidate = candidate_manifest("1.5.0")
    matrix = support_matrix()

    # 已满足: same version, capabilities/binding/rules all satisfied.
    satisfied_snap = build_snapshot(
        tmp_path / "satisfied",
        package_version="1.5.0",
        running_version="1.5.0",
        rule_version="1.5.0",
        template_version="1.5.0",
        now=NOW,
    )
    report = _inspect(satisfied_snap)
    result = Compare([report], candidate, matrix, now=NOW)
    assert result.summary["satisfied"] == 4
    for conclusion in result.conclusions:
        assert conclusion.conclusion == "satisfied"
        assert conclusion.label == "已满足"
        assert "version_satisfied" in conclusion.basis_codes
        assert conclusion.next_action.code == "keep"

    # 直升: proven compatible direct upgrade from 1.3.8 to 1.5.0.
    direct_snap = build_snapshot(tmp_path / "direct", now=NOW)
    result = compare([_inspect(direct_snap)], candidate, matrix, now=NOW)
    assert result.summary["direct_upgrade"] == 4
    for conclusion in result.conclusions:
        assert conclusion.conclusion == "direct_upgrade"
        assert conclusion.label == "直升"
        assert "direct_upgrade_proven" in conclusion.basis_codes
        assert conclusion.next_action.code == "generate_preview"

    # 需迁移: cross-version without direct proof (matrix marks migration).
    migration_snap = build_snapshot(
        tmp_path / "migration",
        package_version="1.3.7",
        running_version="1.3.7",
        now=NOW,
    )
    result = compare([_inspect(migration_snap)], candidate, matrix, now=NOW)
    assert result.summary["migration_required"] == 4
    for conclusion in result.conclusions:
        assert conclusion.conclusion == "migration_required"
        assert conclusion.label == "需迁移"
        assert conclusion.next_action.code == "list_gaps_and_migrate"
        assert any(
            gap["code"] == "migration_reason" and "state format conversion" in gap.get("detail", "")
            for gap in conclusion.gaps
        )

    # 需迁移: state missing even with a proven direct upgrade path.
    state_missing = build_snapshot(tmp_path / "state-missing", snapshot_state=False, now=NOW)
    result = compare([_inspect(state_missing)], candidate, matrix, now=NOW)
    assert result.summary["migration_required"] == 4
    for conclusion in result.conclusions:
        assert conclusion.conclusion == "migration_required"
        assert "state_missing" in conclusion.basis_codes
        state_gap = next(gap for gap in conclusion.gaps if gap["code"] == "state_missing")
        assert "STORE" in state_gap["detail"]
        assert "initial" in state_gap["detail"]

    # 需迁移: state format conversion.
    old_format = build_snapshot(tmp_path / "old-format", state_format_version=1, now=NOW)
    result = compare([_inspect(old_format)], candidate, matrix, now=NOW)
    assert result.summary["migration_required"] == 4
    for conclusion in result.conclusions:
        assert "format_conversion" in conclusion.basis_codes
        assert any(gap["code"] == "format_conversion" for gap in conclusion.gaps)

    # 未知: no compatibility matrix.
    result = compare([_inspect(direct_snap)], candidate, None, now=NOW)
    assert result.summary["unknown"] == 4
    for conclusion in result.conclusions:
        assert conclusion.conclusion == "unknown"
        assert conclusion.label == "未知"
        assert "no_support_matrix" in conclusion.basis_codes
        assert conclusion.next_action.code == "obtain_support_matrix"

    # 未知: unreachable machine.
    unreachable = {
        "machine_alias": "machine-b",
        "project_id": "meta-flow",
        "reachable": False,
    }
    result = compare([unreachable], candidate, matrix, now=NOW)
    assert len(result.conclusions) == 4
    for conclusion in result.conclusions:
        assert conclusion.conclusion == "unknown"
        assert "machine_unreachable" in conclusion.basis_codes
        assert conclusion.next_action.code == "wait_for_operator_evidence"
        assert "machine:machine-b" in conclusion.affected

    # 未知: higher version with unknown compatibility -> pause, no downgrade.
    higher = build_snapshot(
        tmp_path / "higher",
        package_version="1.6.0",
        running_version="1.6.0",
        rule_version="1.6.0",
        template_version="1.6.0",
        now=NOW,
    )
    result = compare([_inspect(higher)], candidate, matrix, now=NOW)
    assert result.summary["unknown"] == 4
    for conclusion in result.conclusions:
        assert "higher_version_compat_unknown" in conclusion.basis_codes
        assert conclusion.next_action.code == "pause"

    # Higher version with explicit retain proof is satisfied and kept.
    retain_matrix = support_matrix(
        compatible_retain=[{"version": "1.6.0", "compatible_with": ["1.5.0"]}]
    )
    result = compare([_inspect(higher)], candidate, retain_matrix, now=NOW)
    assert result.summary["satisfied"] == 4
    for conclusion in result.conclusions:
        assert "higher_version_retained" in conclusion.basis_codes
        assert conclusion.next_action.code == "keep"


def test_managed_mirror_behind_same_version_is_direct_upgrade(tmp_path: Path) -> None:
    snapshot = build_snapshot(
        tmp_path / "mirror-lag",
        package_version="1.5.0",
        running_version="1.5.0",
        rule_version="1.3.8",
        template_version="1.3.8",
        now=NOW,
    )
    report = _inspect(snapshot)
    result = compare([report], candidate_manifest("1.5.0"), support_matrix(), now=NOW)
    assert result.summary["direct_upgrade"] == 4
    for conclusion in result.conclusions:
        assert conclusion.conclusion == "direct_upgrade"
        assert "managed_mirror_behind" in conclusion.basis_codes
        assert "direct_upgrade_proven" in conclusion.basis_codes


def test_conflict_takes_precedence_over_version(tmp_path: Path) -> None:
    candidate = candidate_manifest("1.5.0")
    matrix = support_matrix()

    # Command/package mismatch.
    mismatch_snap = build_snapshot(tmp_path / "cmd-mismatch", running_version="1.3.9", now=NOW)
    report = _inspect(mismatch_snap)
    assert "command_package_mismatch" in {f.code for f in report.findings}
    result = compare([report], candidate, matrix, now=NOW)
    assert result.summary["conflict"] == 4
    for conclusion in result.conclusions:
        assert conclusion.conclusion == "conflict"
        assert "command_package_mismatch" in conclusion.basis_codes
        assert conclusion.next_action.code == "rebind_retest"

    # Stale anchor.
    stale_snap = build_snapshot(tmp_path / "stale-anchor", anchor_age_seconds=3 * 3600, now=NOW)
    report = _inspect(stale_snap)
    assert "anchor_stale" in {f.code for f in report.findings}
    result = compare([report], candidate, matrix, now=NOW)
    assert result.summary["conflict"] == 4
    for conclusion in result.conclusions:
        assert "anchor_stale" in conclusion.basis_codes

    # Wrong project binding from candidate.
    good_snap = build_snapshot(tmp_path / "good", now=NOW)
    report = _inspect(good_snap)
    result = compare(
        [report], candidate_manifest("1.5.0", project_id="other-project"), matrix, now=NOW
    )
    assert result.summary["conflict"] == 4
    for conclusion in result.conclusions:
        assert "binding_mismatch" in conclusion.basis_codes

    # Binding mismatch detected during Inspect when binding names another project.
    report_wrong = Inspect(
        "machine-a",
        "other-project",
        "project",
        "auto",
        snapshot_root=good_snap.root,
        now=NOW,
    )
    assert "binding_mismatch" in {f.code for f in report_wrong.findings}
    assert report_wrong.project_id == "meta-flow"

    # Missing anchor is unknown, not a conflict, and does not block other roles.
    partial_anchor = build_snapshot(
        tmp_path / "partial-anchor",
        anchor_overrides={"worker": {"missing": True}},
        now=NOW,
    )
    report = _inspect(partial_anchor)
    result = compare([report], candidate, matrix, now=NOW)
    by_role = {c.role: c for c in result.conclusions}
    assert by_role["worker"].conclusion == "unknown"
    assert "anchor_missing" in by_role["worker"].basis_codes
    assert by_role["manager"].conclusion == "direct_upgrade"


def test_stable_matching_across_machines_and_sanitized_export(tmp_path: Path) -> None:
    snap_a = build_snapshot(tmp_path / "machine-alpha", machine_alias="machine-alpha", now=NOW)
    snap_b = build_snapshot(
        tmp_path / "different-root" / "machine-beta",
        machine_alias="machine-beta",
        now=NOW,
    )
    report_a = Inspect(
        "machine-alpha", "meta-flow", "project", "auto", snapshot_root=snap_a.root, now=NOW
    )
    report_b = Inspect(
        "machine-beta", "meta-flow", "project", "auto", snapshot_root=snap_b.root, now=NOW
    )
    matched, unmatched = match_reports([report_a, report_b])
    assert unmatched == []
    assert len(matched) == 4
    assert all(item.project_id == "meta-flow" for item in matched)
    assert all(item.relative_path != "" for item in matched)
    assert all(item.machines == ["machine-alpha", "machine-beta"] for item in matched)
    assert all(item.digest_match is True for item in matched)

    payload_a = export_sanitized(report_a)
    serialized = json.dumps(payload_a, ensure_ascii=False)
    for leaked in (str(tmp_path), "/root/", "machine-alpha/"):
        assert leaked not in serialized
    assert payload_a["machine_alias"] == "machine-alpha"
    assert {d["relative_path"] for d in payload_a["directories"]} == {
        ".",
        "meta-contract",
        "meta-flow",
        ".meta-flow/maintainer",
    }
    # Independently imported sanitized report still compares by stable ID.
    result = compare([payload_a], candidate_manifest("1.5.0"), support_matrix(), now=NOW)
    assert result.summary["direct_upgrade"] == 4

    # Partial machine: maintainer directory only exists on machine-alpha.
    snap_partial = build_snapshot(
        tmp_path / "other" / "machine-partial",
        machine_alias="machine-partial",
        skip_roles=("maintainer",),
        now=NOW,
    )
    report_partial = Inspect(
        "machine-partial",
        "meta-flow",
        "project",
        "auto",
        snapshot_root=snap_partial.root,
        now=NOW,
    )
    result = compare(
        [report_a, report_partial], candidate_manifest("1.5.0"), support_matrix(), now=NOW
    )
    matched_after, unmatched_after = match_reports([report_a, report_partial])
    assert len(matched_after) == 3
    assert len(unmatched_after) == 1
    assert unmatched_after[0]["relative_path"] == ".meta-flow/maintainer"
    assert unmatched_after[0]["machine_alias"] == "machine-alpha"
    assert len(result.conclusions) == 7
    serialized_cmp = json.dumps(export_sanitized(result), ensure_ascii=False)
    assert str(tmp_path) not in serialized_cmp
    assert "/root/" not in serialized_cmp


def test_shared_item_unknown_impact_blocks_modification(tmp_path: Path) -> None:
    shared = [
        {
            "item_id": "global_templates",
            "kind": "global_templates",
            "path": "home/.meta-flow/templates",
            "consumers": [{"project_id": "meta-flow", "access": "read_write"}],
            "uninspected_consumers": ["project-b"],
        },
        {
            "item_id": "distribution",
            "kind": "distribution",
            "path": "dist",
            "consumers": [{"project_id": "meta-flow", "access": "read_write"}],
            "uninspected_consumers": [],
        },
    ]
    snapshot = build_snapshot(tmp_path / "snap", shared_items=shared, now=NOW)
    report = _inspect(snapshot)
    global_item = next(item for item in report.shared_items if item.item_id == "global_templates")
    assert global_item.impact_known is False
    assert global_item.modify_allowed is False
    assert "project-b" in global_item.reason
    assert global_item.read_write == "read_write"
    distribution_item = next(item for item in report.shared_items if item.item_id == "distribution")
    assert distribution_item.modify_allowed is True

    # Without planned modification the upgrade judgement still proceeds,
    # while the guard remains visible.
    result = compare([report], candidate_manifest("1.5.0"), support_matrix(), now=NOW)
    assert result.summary["direct_upgrade"] == 4
    for conclusion in result.conclusions:
        assert conclusion.shared_item_guards
        assert any(
            guard["item_id"] == "global_templates" and guard["modify_allowed"] is False
            for guard in conclusion.shared_item_guards
        )
    assert any(guard["item_id"] == "global_templates" for guard in result.shared_item_guards)

    # Modification of the shared item is blocked as unknown impact.
    result = compare(
        [report],
        candidate_manifest("1.5.0", shared_items_modified=["global_templates"]),
        support_matrix(),
        now=NOW,
    )
    assert result.summary["unknown"] == 4
    for conclusion in result.conclusions:
        assert conclusion.conclusion == "unknown"
        assert "shared_item_unknown_impact" in conclusion.basis_codes
        assert conclusion.next_action.code == "do_not_modify_shared_item"
        assert "consumer:project-b" in conclusion.affected
        assert "shared:global_templates" in conclusion.affected

    # Uninventoried shared item is also unknown impact.
    result = compare(
        [report],
        candidate_manifest("1.5.0", shared_items_modified=["unknown-item"]),
        support_matrix(),
        now=NOW,
    )
    assert result.summary["unknown"] == 4
    assert "shared_item_unknown_impact" in result.conclusions[0].basis_codes


def test_evidence_writer_layout_and_sanitization(tmp_path: Path) -> None:
    snapshot = build_snapshot(tmp_path / "snap", now=NOW)
    report = _inspect(snapshot)
    result = compare([report], candidate_manifest("1.5.0"), support_matrix(), now=NOW)
    evidence_root = tmp_path / "evidence"

    inv_paths = write_inventory_evidence(report, evidence_root, "run-1")
    cmp_paths = write_compare_evidence(result, evidence_root, "run-1")
    assert inv_paths["dir"].endswith("run-1/inventory")
    assert Path(inv_paths["json"]).is_file()
    assert Path(inv_paths["markdown"]).is_file()
    assert Path(cmp_paths["json"]).is_file()
    assert Path(cmp_paths["markdown"]).is_file()
    inv_json = Path(inv_paths["json"]).read_text(encoding="utf-8")
    assert str(tmp_path) not in inv_json
    assert "/root/" not in inv_json
    inv_md = Path(inv_paths["markdown"]).read_text(encoding="utf-8")
    assert "# Inventory report — SPEC-R5-SCAN" in inv_md
    assert "Entries (four roles × two hosts)" in inv_md
    assert "CHG-0042 boundary" in inv_md
    cmp_md = Path(cmp_paths["markdown"]).read_text(encoding="utf-8")
    assert "# Inventory compare — SPEC-R5-SCAN" in cmp_md
    assert "Per-directory conclusions" in cmp_md
    assert "直升" in cmp_md


def test_cli_inspect_compare_and_demo(tmp_path: Path) -> None:
    snapshot = build_snapshot(tmp_path / "snap", now=NOW)
    project_root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(project_root / "src") + os.pathsep + env.get("PYTHONPATH", "")
    evidence_root = tmp_path / "evidence"

    inspect_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "meta_flow.inventory",
            "inspect",
            "--snapshot-root",
            str(snapshot.root),
            "--machine-alias",
            "machine-a",
            "--project-binding",
            "meta-flow",
            "--evidence-root",
            str(evidence_root),
            "--run",
            "cli-run",
            "--now",
            "2026-12-24T12:00:00+00:00",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert inspect_proc.returncode == 0, inspect_proc.stderr
    assert "inspect: machine=machine-a project=meta-flow directories=4" in inspect_proc.stdout
    assert "read_only=True" in inspect_proc.stdout
    report_json = evidence_root / "cli-run" / "inventory" / "inventory-report.json"
    assert report_json.is_file()
    assert str(tmp_path) not in report_json.read_text(encoding="utf-8")
    assert (evidence_root / "cli-run" / "inventory" / "inventory-report.md").is_file()

    # Compare via CLI using the exported report and candidate/matrix JSON.
    obs_file = tmp_path / "obs.json"
    obs_file.write_text(report_json.read_text(encoding="utf-8"), encoding="utf-8")
    cand_file = tmp_path / "candidate.json"
    cand_file.write_text(json.dumps(candidate_manifest("1.5.0")), encoding="utf-8")
    matrix_file = tmp_path / "matrix.json"
    matrix_file.write_text(json.dumps(support_matrix()), encoding="utf-8")
    compare_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "meta_flow.inventory",
            "compare",
            "--observations",
            str(obs_file),
            "--candidate",
            str(cand_file),
            "--matrix",
            str(matrix_file),
            "--evidence-root",
            str(evidence_root),
            "--run",
            "cli-run",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert compare_proc.returncode == 0, compare_proc.stderr
    assert "compare: project=meta-flow candidate=1.5.0 conclusions=4" in compare_proc.stdout
    assert "direct_upgrade: 4" in compare_proc.stdout
    assert (evidence_root / "cli-run" / "inventory" / "compare-report.json").is_file()

    demo_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "meta_flow.inventory",
            "demo",
            "--evidence-root",
            str(evidence_root),
            "--run",
            "cli-demo",
            "--now",
            "2026-12-24T12:00:00+00:00",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert demo_proc.returncode == 0, demo_proc.stderr
    assert "direct_upgrade" in demo_proc.stdout
    assert "read_only=True" in demo_proc.stdout
    assert (evidence_root / "cli-demo" / "inventory" / "inventory-report.json").is_file()
    assert (evidence_root / "cli-demo" / "inventory" / "compare-report.json").is_file()


def test_legacy_global_skill_requires_original_digest(tmp_path):
    from meta_flow.inventory.fsutil import sha256_text
    from meta_flow.inventory.models import as_plain
    from meta_flow.widp_templates import SKILL_TEMPLATES

    report = as_plain(_inspect(build_snapshot(tmp_path / "old", now=NOW)))
    worker = next(d for d in report["directories"] if d["role"] == "worker")
    candidate = candidate_manifest("1.5.0")
    name = "self-verification"
    candidate["skills"][name] = {"roles": ["worker"], "version": "1.5.0", "sha256": "a" * 64}
    skill = {"name": name, "scope": "global", "effective": True, "present": True,
             "host": "codex", "digest": sha256_text(SKILL_TEMPLATES[name + ".md"])}
    worker["skills"].append(skill)
    assert compare(report, candidate, support_matrix(), now=NOW).summary["direct_upgrade"] == 4
    skill["scope"] = "project"
    assert compare(report, candidate, support_matrix(), now=NOW).summary["conflict"] == 1
    skill.update(scope="global", digest="b" * 64)
    assert compare(report, candidate, support_matrix(), now=NOW).summary["conflict"] == 1

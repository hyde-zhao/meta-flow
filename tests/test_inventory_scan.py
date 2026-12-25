"""Inspect tests: read-only collection, probes, sanitisation, no-source install."""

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
from meta_flow.inventory.fsutil import directory_digest, sha256_file
from meta_flow.inventory.report import export_sanitized
from meta_flow.inventory.sanitize import sanitize_text

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)


def _sync_manifest(fixture, rel_path: str) -> None:
    """Update one distribution-manifest digest after a deliberate edit."""
    manifest_path = fixture.root / "dist" / "manifest.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["files"][rel_path] = {"sha256": sha256_file(fixture.root / rel_path)}
    manifest_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def test_inspect_reports_read_only_and_source_evidence(tmp_path: Path) -> None:
    snapshot = build_snapshot(tmp_path / "snap", now=NOW)
    digest_before = directory_digest(snapshot.root)

    report = Inspect(
        "machine-a",
        "meta-flow",
        "project",
        "auto",
        snapshot_root=snapshot.root,
        now=NOW,
    )

    assert report.read_only_verified is True
    assert report.directory_digest_before == report.directory_digest_after == digest_before
    assert directory_digest(snapshot.root) == digest_before
    assert report.project_id == "meta-flow"
    assert report.project_type == "meta-flow"
    assert report.install_scope == "subproject"
    assert report.command["running_version"] == "1.3.8"
    assert report.command["loaded_from"] == "bin/mf"
    assert report.command["resolution_chain"] == ["bin/mf"]
    assert report.package["version"] == "1.3.8"
    assert report.package["source_kind"] == "source"
    assert report.package["manifest_present"] is True
    assert report.template["version"] == "1.3.8"
    assert report.template["header"] == "<!-- meta-flow templates v1.3.8 -->"
    assert report.template["digest"]
    assert report.capabilities["inventory_command"] is False
    assert report.capabilities["capability_source"] == "snapshot:cli_probe.json"
    assert report.redaction["absolute_paths_replaced"] == 0
    assert len(report.directories) == 4
    for directory in report.directories:
        assert directory.anchor.status == "fresh"
        assert directory.anchor.fresh is True
        assert directory.directory_digest_before == directory.directory_digest_after
        assert directory.confidence["entries"] == "observed"
    field_names = {field.field for field in report.fields}
    for expected in (
        "command",
        "package",
        "global_template",
        "entries.worker",
        "skills.worker",
        "anchor.worker",
        "boundary.snapshot.worker",
        "boundary.archive.worker",
        "shared_items",
        "read_only",
    ):
        assert expected in field_names
    assert "workspace/meta-flow/CLAUDE.md" in report.sources
    assert "home/.meta-flow/templates/skills/core/SKILL.md" in report.sources
    assert str(tmp_path) not in json.dumps(export_sanitized(report))


def test_legacy_cli_without_inventory_command_and_available_probe(tmp_path: Path) -> None:
    # Legacy CLI: capability question answered false; read-only fallback used.
    legacy = build_snapshot(tmp_path / "legacy", probe=False, now=NOW)
    report = Inspect(
        "machine-a",
        "meta-flow",
        "project",
        "auto",
        snapshot_root=legacy.root,
        now=NOW,
        probe=lambda: {
            "inventory_command": False,
            "running_version": "1.3.8",
            "version_output": "meta-flow 1.3.8",
            "executable": "bin/mf",
            "loaded_from": "bin/mf",
            "capabilities": {"session_start_hook": True, "skills": True},
        },
    )
    assert report.capabilities["inventory_command"] is False
    assert report.capabilities["capability_source"] == "callable"
    assert report.command["running_version"] == "1.3.8"
    assert report.read_only_verified is True
    assert report.command["executable"] == "bin/mf"

    # New CLI: inventory command available and its observation is used.
    modern = build_snapshot(tmp_path / "modern", probe=False, now=NOW)
    report2 = Inspect(
        "machine-a",
        "meta-flow",
        "project",
        "auto",
        snapshot_root=modern.root,
        now=NOW,
        probe={
            "inventory_command": True,
            "observation": {
                "running_version": "1.5.0",
                "program": {"executable": "bin/mf", "loaded_from": "bin/mf"},
                "package": {"name": "meta-flow", "version": "1.5.0"},
            },
        },
    )
    assert report2.capabilities["inventory_command"] is True
    assert report2.capabilities["observation_used"] is True
    assert report2.command["running_version"] == "1.5.0"
    assert report2.command["running_version_source"] == "cli:inventory"
    assert report2.package["version"] == "1.5.0"
    assert "cli:inventory" in report2.sources


def test_missing_load_evidence_is_unknown_and_repo_version_not_used(tmp_path: Path) -> None:
    snapshot = build_snapshot(
        tmp_path / "snap",
        probe=False,
        running_version=None,
        package_version="1.3.8",
        source_version="1.5.0",
        now=NOW,
    )
    report = Inspect(
        "machine-a", "meta-flow", "project", "auto", snapshot_root=snapshot.root, now=NOW
    )
    assert report.command["running_version"] is None
    assert report.command["confidence"] == "unproven"
    # The source tree version is recorded only as a static fact.
    assert report.package["source_tree_version"] == "1.5.0"
    assert report.package["version"] == "1.3.8"

    result = compare([report], candidate_manifest("1.5.0"), support_matrix(), now=NOW)
    assert result.conclusions
    for conclusion in result.conclusions:
        assert conclusion.conclusion == "unknown"
        assert "load_evidence_missing" in conclusion.basis_codes
        assert conclusion.next_action.code == "wait_for_load_evidence"


def test_no_source_install_uses_distribution_manifest(tmp_path: Path) -> None:
    snapshot = build_snapshot(
        tmp_path / "snap",
        source_kind="distribution",
        package_version="1.5.0",
        running_version="1.5.0",
        rule_version="1.5.0",
        template_version="1.5.0",
        now=NOW,
    )
    assert not (snapshot.workspace / "meta-flow" / "src").exists()
    report = Inspect(
        "machine-a", "meta-flow", "project", "auto", snapshot_root=snapshot.root, now=NOW
    )
    assert report.package["source_kind"] == "distribution"
    assert report.package["manifest_present"] is True
    assert report.package["manifest_digest"]
    assert report.package["source_tree_version"] is None
    for directory in report.directories:
        assert directory.confidence["entries"] == "observed"

    result = compare(
        [report],
        candidate_manifest("1.5.0"),
        support_matrix(),
        now=NOW,
    )
    assert result.summary["satisfied"] == 4
    assert result.summary["unknown"] == 0
    for conclusion in result.conclusions:
        assert conclusion.conclusion == "satisfied"
        assert conclusion.next_action.code == "keep"


def test_sanitization_hides_credentials_personal_paths_and_unauthorized(
    tmp_path: Path,
) -> None:
    snapshot = build_snapshot(
        tmp_path / "snap",
        now=NOW,
        boundary={
            "archive": {
                "configured": True,
                "backend": "s3",
                "reachable": True,
                "endpoint": "s3://admin:supersecret@example.invalid/archive",
                "bucket": "project-a",
            }
        },
    )
    # Credentials and personal paths outside the authorised roots.
    cred = snapshot.root / "home" / ".meta-flow" / "credentials.json"
    cred.parent.mkdir(parents=True, exist_ok=True)
    cred.write_text('{"token": "supersecret-token-123"}', encoding="utf-8")
    private = snapshot.root / "home" / "alice" / "private.txt"
    private.parent.mkdir(parents=True, exist_ok=True)
    private.write_text("token=alice-secret-value\n", encoding="utf-8")
    unauthorized = snapshot.root / "private-user" / "notes.md"
    unauthorized.parent.mkdir(parents=True, exist_ok=True)
    unauthorized.write_text("token=private-secret-value\n", encoding="utf-8")

    report = Inspect(
        "machine-a",
        "meta-flow",
        "project",
        "auto",
        snapshot_root=snapshot.root,
        now=NOW,
        authorized_roots=[
            "workspace",
            "home/.meta-flow/templates",
            "dist",
            "bin",
        ],
    )
    assert report.read_only_verified is True
    payload = export_sanitized(report)
    serialized = json.dumps(payload, ensure_ascii=False)
    for leaked in (
        "supersecret",
        "alice-secret",
        "private-secret",
        "alice",
        "private-user",
        str(tmp_path),
        "/root/",
    ):
        assert leaked not in serialized
    assert all(not source.startswith(("home/alice", "private-user")) for source in report.sources)
    worker = next(d for d in report.directories if d.role == "worker")
    assert "<redacted>" in worker.boundary.archive["endpoint_alias"]
    assert worker.boundary.archive["bucket_alias"] == "project-a"
    assert isinstance(payload["redaction"]["authorized_roots"], list)


def test_sanitize_text_redacts_tokens_and_personal_paths() -> None:
    raw = (
        "Authorization: Bearer abc123 /root/workspace/secret token=hunter2 "
        "https://user:pass@example.com/x AKIAABCDEFGHIJKLMNOP"
    )
    cleaned = sanitize_text(raw)
    for leaked in ("hunter2", "user:pass", "AKIAABCDEFGHIJKLMNOP", "/root/workspace"):
        assert leaked not in cleaned
    assert "<redacted>" in cleaned
    assert "<home>" in cleaned


def test_four_roles_two_hosts_entries_and_load_order(tmp_path: Path) -> None:
    snapshot = build_snapshot(tmp_path / "snap", now=NOW)
    report = Inspect(
        "machine-a", "meta-flow", "project", "auto", snapshot_root=snapshot.root, now=NOW
    )
    assert report.hosts_detected == ["claude-code", "codex"]
    assert report.findings == []
    seen_pairs = set()
    for directory in report.directories:
        assert directory.hosts_installed == ["claude-code", "codex"]
        present = {(entry.host, entry.kind) for entry in directory.entries if entry.present}
        assert ("claude-code", "instructions") in present
        assert ("claude-code", "agent") in present
        assert ("claude-code", "settings") in present
        assert ("codex", "instructions") in present
        assert ("codex", "hooks") in present
        for entry in directory.entries:
            if not entry.present:
                continue
            seen_pairs.add((directory.role, entry.host))
            assert entry.digest and entry.bytes is not None
            if entry.kind in ("instructions", "agent"):
                assert entry.role_rule_version == "1.3.8"
                assert entry.role_inferred == directory.role
                assert entry.references
            if entry.kind == "settings":
                assert entry.default_agent == directory.role
        if directory.role == "manager":
            assert directory.relative_path == "."
            assert directory.parent_entries == []
        else:
            # Parent/child load order: workspace root entries come before local ones.
            assert directory.parent_entries
            parent_paths = [item["path"] for item in directory.parent_entries]
            assert "workspace/CLAUDE.md" in parent_paths
            assert directory.load_order[: len(parent_paths)] == parent_paths
    assert len(seen_pairs) == 8  # four roles × two hosts


def test_directories_include_manifest_file_cross_check(tmp_path: Path) -> None:
    snapshot = build_snapshot(tmp_path / "snap", now=NOW)
    # Deliberate unmanifested edit -> entry manifest mismatch (old copy).
    target = snapshot.workspace / "meta-flow" / "CLAUDE.md"
    target.write_text(target.read_text(encoding="utf-8") + "\n本地未登记改动\n", encoding="utf-8")
    report = Inspect(
        "machine-a", "meta-flow", "project", "auto", snapshot_root=snapshot.root, now=NOW
    )
    worker = next(d for d in report.directories if d.role == "worker")
    entries = [e for e in worker.entries if e.kind == "instructions" and e.host == "claude-code"]
    assert entries
    assert entries[0].old_copy is True
    assert entries[0].confidence == "stale_copy"
    assert "entry_manifest_mismatch" in entries[0].findings

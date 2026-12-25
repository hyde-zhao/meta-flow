"""Entry and skill inventory tests (CHG-0041 / BUG-0044 regression input)."""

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
from meta_flow.inventory.fsutil import sha256_file

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)


def _sync_manifest(fixture, *rel_paths: str) -> None:
    manifest_path = fixture.root / "dist" / "manifest.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    for rel_path in rel_paths:
        data["files"][rel_path] = {"sha256": sha256_file(fixture.root / rel_path)}
    manifest_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _by_role(report, role: str):
    return next(d for d in report.directories if d.role == role)


def test_codex_short_entries_detect_missing_role_rules_bug0044_regression(
    tmp_path: Path,
) -> None:
    """CHG-0041 four-role/two-host fixture with BUG-0044 short Codex entries.

    The fixture is a regression *input* for BUG-0044; this task does not close
    the external BUG.
    """
    snapshot = build_snapshot(tmp_path / "snap", codex_short=True, now=NOW)
    report = Inspect(
        "machine-a", "meta-flow", "project", "auto", snapshot_root=snapshot.root, now=NOW
    )
    assert len(report.directories) == 4
    for directory in report.directories:
        assert directory.hosts_installed == ["claude-code", "codex"]
        codex_instructions = [
            entry
            for entry in directory.entries
            if entry.host == "codex" and entry.kind == "instructions" and entry.present
        ]
        assert codex_instructions
        codex_entry = codex_instructions[0]
        assert codex_entry.role_rule_version is None
        assert codex_entry.confidence == "unproven"
        assert "entry_rule_version_missing" in codex_entry.findings
        assert codex_entry.path.endswith("AGENTS.md")
        claude_agent = [
            entry
            for entry in directory.entries
            if entry.host == "claude-code" and entry.kind == "agent" and entry.present
        ][0]
        assert claude_agent.role_rule_version == "1.3.8"
    codes = {finding.code for finding in report.findings}
    assert "entry_rule_version_missing" in codes

    result = compare([report], candidate_manifest("1.5.0"), support_matrix(), now=NOW)
    assert result.summary["conflict"] == 4
    for conclusion in result.conclusions:
        assert conclusion.conclusion == "conflict"
        assert "entry_rule_version_missing" in conclusion.basis_codes
        assert conclusion.next_action.code == "rebind_retest"
        assert f"role:{conclusion.role}@codex" in conclusion.affected


def test_parent_skill_shadowing_detected_and_conflict(tmp_path: Path) -> None:
    snapshot = build_snapshot(
        tmp_path / "snap",
        parent_skills=["verification"],
        now=NOW,
    )
    report = Inspect(
        "machine-a", "meta-flow", "project", "auto", snapshot_root=snapshot.root, now=NOW
    )
    worker = _by_role(report, "worker")
    effective = [
        skill
        for skill in worker.skills
        if skill.name == "verification" and skill.effective and skill.present
    ]
    assert len(effective) == 2  # claude-code + codex
    for skill in effective:
        assert skill.scope == "parent"
        assert skill.parent_shadowing is True
        assert skill.shadowed
        assert any(
            "meta-flow/.claude/skills" in path or "meta-flow/.agents/skills" in path
            for path in skill.shadowed
        )
    assert "parent_skill_shadowing" in {finding.code for finding in report.findings}
    # Other roles do not define a same-name project skill, so they are not shadowed.
    manager = _by_role(report, "manager")
    assert not any(skill.parent_shadowing for skill in manager.skills if skill.effective)

    result = compare([report], candidate_manifest("1.5.0"), support_matrix(), now=NOW)
    worker_conclusion = next(c for c in result.conclusions if c.role == "worker")
    assert worker_conclusion.conclusion == "conflict"
    assert "parent_skill_shadowing" in worker_conclusion.basis_codes
    assert worker_conclusion.next_action.code == "rebind_retest"
    assert "skill:verification" in worker_conclusion.affected
    manager_conclusion = next(c for c in result.conclusions if c.role == "manager")
    assert manager_conclusion.conclusion == "direct_upgrade", manager_conclusion.basis


def test_broken_references_detectable(tmp_path: Path) -> None:
    snapshot = build_snapshot(tmp_path / "snap", now=NOW)
    worker_claude = snapshot.workspace / "meta-flow" / "CLAUDE.md"
    worker_claude.write_text(
        worker_claude.read_text(encoding="utf-8") + "\n另见 skill:missing-skill\n",
        encoding="utf-8",
    )
    designer_claude = snapshot.workspace / "meta-contract" / "CLAUDE.md"
    designer_claude.write_text(
        designer_claude.read_text(encoding="utf-8") + "\n[失效引用](./does-not-exist.md)\n",
        encoding="utf-8",
    )
    worker_skill = (
        snapshot.workspace / "meta-flow" / ".claude" / "skills" / "verification" / "SKILL.md"
    )
    worker_skill.write_text(
        worker_skill.read_text(encoding="utf-8") + "\n[技能引用](./missing-guide.md)\n",
        encoding="utf-8",
    )
    _sync_manifest(
        snapshot,
        "workspace/meta-flow/CLAUDE.md",
        "workspace/meta-contract/CLAUDE.md",
        "workspace/meta-flow/.claude/skills/verification/SKILL.md",
    )

    report = Inspect(
        "machine-a", "meta-flow", "project", "auto", snapshot_root=snapshot.root, now=NOW
    )
    worker = _by_role(report, "worker")
    worker_claude_entry = [
        e for e in worker.entries if e.host == "claude-code" and e.kind == "instructions"
    ][0]
    skill_refs = [ref for ref in worker_claude_entry.references if ref.kind == "skill"]
    missing = [ref for ref in skill_refs if ref.ref == "missing-skill"]
    assert missing and missing[0].broken is True
    assert "broken_skill_reference" in worker_claude_entry.findings
    designer = _by_role(report, "designer")
    designer_entry = [
        e for e in designer.entries if e.host == "claude-code" and e.kind == "instructions"
    ][0]
    broken_files = [ref for ref in designer_entry.references if ref.broken]
    assert broken_files and broken_files[0].ref == "./does-not-exist.md"
    finding_codes = {finding.code for finding in report.findings}
    assert "broken_skill_reference" in finding_codes
    assert "broken_reference" in finding_codes

    result = compare([report], candidate_manifest("1.5.0"), support_matrix(), now=NOW)
    worker_conclusion = next(c for c in result.conclusions if c.role == "worker")
    designer_conclusion = next(c for c in result.conclusions if c.role == "designer")
    assert worker_conclusion.conclusion == "conflict"
    assert "broken_reference" in worker_conclusion.basis_codes
    assert designer_conclusion.conclusion == "conflict"
    assert "broken_reference" in designer_conclusion.basis_codes


def test_pure_single_host_snapshot_is_valid(tmp_path: Path) -> None:
    snapshot = build_snapshot(
        tmp_path / "snap",
        hosts=("claude-code",),
        package_version="1.5.0",
        running_version="1.5.0",
        rule_version="1.5.0",
        template_version="1.5.0",
        now=NOW,
    )
    report = Inspect(
        "machine-a", "meta-flow", "project", "auto", snapshot_root=snapshot.root, now=NOW
    )
    assert report.hosts_detected == ["claude-code"]
    assert report.findings == []
    for directory in report.directories:
        assert directory.hosts_installed == ["claude-code"]
        assert all(entry.host == "claude-code" for entry in directory.entries)
    result = compare([report], candidate_manifest("1.5.0"), support_matrix(), now=NOW)
    assert result.summary["satisfied"] == 4
    for conclusion in result.conclusions:
        assert conclusion.conclusion == "satisfied"
        assert "entry_missing" not in conclusion.basis_codes


def test_entry_wrong_role_missing_entry_and_old_copy(tmp_path: Path) -> None:
    snapshot = build_snapshot(tmp_path / "snap", now=NOW)
    # Worker settings bind the wrong default agent.
    settings = snapshot.workspace / "meta-flow" / ".claude" / "settings.json"
    settings.write_text(
        json.dumps({"defaultAgent": "manager"}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    _sync_manifest(snapshot, "workspace/meta-flow/.claude/settings.json")
    # Maintainer Codex hooks entry is missing.
    (snapshot.workspace / ".meta-flow" / "maintainer" / ".codex" / "hooks.json").unlink()
    # Designer role agent is a symlink to an old copy outside the role dir.
    old_copy = snapshot.root / "old" / "designer-agent.md"
    old_copy.parent.mkdir(parents=True, exist_ok=True)
    old_copy.write_text(
        (snapshot.workspace / "meta-contract" / ".claude" / "agents" / "designer.md").read_text(
            encoding="utf-8"
        ),
        encoding="utf-8",
    )
    agent_path = snapshot.workspace / "meta-contract" / ".claude" / "agents" / "designer.md"
    agent_path.unlink()
    agent_path.symlink_to(old_copy)

    report = Inspect(
        "machine-a", "meta-flow", "project", "auto", snapshot_root=snapshot.root, now=NOW
    )
    worker = _by_role(report, "worker")
    worker_settings = [entry for entry in worker.entries if entry.kind == "settings"][0]
    assert worker_settings.default_agent == "manager"
    assert "entry_wrong_role" in worker_settings.findings
    assert worker_settings.confidence == "mismatched"

    maintainer = _by_role(report, "maintainer")
    hooks = [
        entry for entry in maintainer.entries if entry.host == "codex" and entry.kind == "hooks"
    ][0]
    assert hooks.present is False
    assert "entry_missing" in hooks.findings

    designer = _by_role(report, "designer")
    agent = [
        entry for entry in designer.entries if entry.host == "claude-code" and entry.kind == "agent"
    ][0]
    assert agent.old_copy is True
    assert "entry_old_copy" in agent.findings
    assert agent.loaded_from and "old/designer-agent.md" in agent.loaded_from

    result = compare([report], candidate_manifest("1.5.0"), support_matrix(), now=NOW)
    by_role = {c.role: c for c in result.conclusions}
    assert by_role["worker"].conclusion == "conflict"
    assert "entry_wrong_role" in by_role["worker"].basis_codes
    assert by_role["maintainer"].conclusion == "conflict"
    assert "entry_missing" in by_role["maintainer"].basis_codes
    assert by_role["designer"].conclusion == "conflict"
    assert "entry_old_copy" in by_role["designer"].basis_codes
    for role in ("worker", "maintainer", "designer"):
        assert by_role[role].next_action.code == "rebind_retest"


def test_entry_digest_mismatch_same_rule_version(tmp_path: Path) -> None:
    snapshot = build_snapshot(
        tmp_path / "snap",
        package_version="1.5.0",
        running_version="1.5.0",
        rule_version="1.5.0",
        template_version="1.5.0",
        now=NOW,
    )
    target = snapshot.workspace / "meta-contract" / "CLAUDE.md"
    target.write_text(target.read_text(encoding="utf-8") + "\n被截断替换\n", encoding="utf-8")
    _sync_manifest(snapshot, "workspace/meta-contract/CLAUDE.md")
    report = Inspect(
        "machine-a", "meta-flow", "project", "auto", snapshot_root=snapshot.root, now=NOW
    )
    result = compare([report], candidate_manifest("1.5.0"), support_matrix(), now=NOW)
    designer = next(c for c in result.conclusions if c.role == "designer")
    assert designer.conclusion == "conflict"
    assert "entry_digest_mismatch" in designer.basis_codes
    worker = next(c for c in result.conclusions if c.role == "worker")
    assert worker.conclusion == "satisfied"

"""HostAdapter install artifacts, disk read-back and Bind/Probe (R5-P3-T022)."""

from __future__ import annotations

import json
from pathlib import Path

from test_host_adapter_support import do_bind, make_bind_args

from meta_flow.host_adapter import (
    CURRENT_RULE_VERSION,
    HOST_IDS,
    PROJECT_KINDS,
    ROLE_IDS,
    ROLE_RULE_IDS,
    ROLE_RULES,
    ROLE_SKILL_TRIGGERS,
    bind_installed,
    render,
    render_install_artifact,
    validate_install_artifacts,
)
from meta_flow.host_adapter.artifacts import (
    extract_managed_entry,
    parse_rule_paragraphs,
)
from meta_flow.host_adapter.disk import read_install_snapshot


def _write(root: Path, artifact) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for item in artifact.files:
        target = root / item.path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(item.content)
        target.chmod(item.mode)


def test_render_manifest_fields_cover_w_h() -> None:
    for role in ROLE_IDS:
        for host in HOST_IDS:
            for kind in PROJECT_KINDS:
                result = render(CURRENT_RULE_VERSION, role, host, kind)
                assert result.ok, result.deny
                if role in {"manager", "maintainer"}:
                    assert any("AskUserQuestion" in entry["text"] for entry in result.rule_manifest)
                assert result.version_header == f"<!-- rule-version: {CURRENT_RULE_VERSION} -->"
                assert result.permissions == ()
                assert result.entry_files == tuple(result.config_selection["entry_files"])
                assert [item["rule_id"] for item in result.rule_manifest] == list(
                    ROLE_RULE_IDS[role]
                )
                for item in result.rule_manifest:
                    assert item["version"] == CURRENT_RULE_VERSION
                    assert item["source"] == "SPEC-R5-HOST"
                    assert item["text"] == ROLE_RULES[role][item["rule_id"]]
                    assert item["digest"]
                assert result.source_summary["body_digest"]


def test_artifact_matches_real_install_selection_chain(tmp_path: Path) -> None:
    claude = render_install_artifact(
        CURRENT_RULE_VERSION, "worker", "claude-code", "meta-flow", "meta-flow"
    )
    assert claude.ok
    root = tmp_path / "claude"
    _write(root, claude)
    settings = json.loads((root / ".claude/settings.json").read_text(encoding="utf-8"))
    assert settings["agent"] == "worker"
    agent = (root / ".claude/agents/worker.md").read_text()
    assert agent.startswith("---\nname: worker\ndescription: ")
    assert "\n---\n\n# Meta Flow" in agent
    assert "defaultAgent" not in settings
    assert "permissions" not in settings
    commands = {
        event: entry[0]["hooks"][0]["command"]
        for event, entry in settings["hooks"].items()
    }
    assert commands == {
        "PreToolUse": "mf hook pretool",
        "SessionStart": "mf hook session-start",
    }
    snapshot = read_install_snapshot(
        root, role="worker", host="claude-code", project_id="meta-flow", project_kind="meta-flow"
    )
    assert snapshot.ok, snapshot.findings
    assert snapshot.selection_chain["settings"] == ".claude/settings.json"
    assert snapshot.selection_chain["default_agent"] == "worker"
    assert snapshot.selection_chain["role_file"] == ".claude/agents/worker.md"
    assert snapshot.selection_chain["session_start_hook"] == "mf hook session-start"
    assert snapshot.files[".claude/settings.json"]["mode"] == 0o644
    (root / ".claude/agents/worker.md").write_text(agent.split("\n---\n", 1)[1])
    broken = read_install_snapshot(root, role="worker", host="claude-code")
    assert any(item["code"] == "AGENT_HEADER_INVALID" for item in broken.findings)

    codex = render_install_artifact(
        CURRENT_RULE_VERSION, "worker", "codex", "meta-flow", "meta-flow"
    )
    assert codex.ok
    codex_root = tmp_path / "codex"
    _write(codex_root, codex)
    hooks = json.loads((codex_root / ".codex/hooks.json").read_text(encoding="utf-8"))
    assert hooks["hooks"]["SessionStart"][0]["hooks"][0]["command"] == (
        "mf hook session-start"
    )
    assert hooks["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == "mf hook codex-pretool"
    assert hooks["hooks"]["PreToolUse"][0]["matcher"] == "^(Bash|apply_patch)$"
    codex_snap = read_install_snapshot(
        codex_root, role="worker", host="codex", project_id="meta-flow", project_kind="meta-flow"
    )
    assert codex_snap.ok
    assert codex_snap.selection_chain["agents_file"] == "AGENTS.md"
    assert codex_snap.selection_chain["hooks_file"] == ".codex/hooks.json"
    assert codex_snap.selection_chain["session_start_hook"] == "mf hook session-start"

    # Artifact entry bytes contain the canonical body and never a second template.
    for artifact, host in ((claude, "claude-code"), (codex, "codex")):
        path = ".claude/agents/worker.md" if host == "claude-code" else "AGENTS.md"
        text = artifact.file_map()[path].text
        assert extract_managed_entry(text)
        assert parse_rule_paragraphs(text, "worker") == ROLE_RULES["worker"]
        assert artifact.source_digest == render(
            CURRENT_RULE_VERSION, "worker", host, "meta-flow"
        ).source_summary["body_digest"]
        assert artifact.skill_triggers and all(
            trigger["grants_permission"] is False for trigger in artifact.skill_triggers
        )
        assert len(ROLE_SKILL_TRIGGERS["worker"]) == len(artifact.skill_triggers)


def test_bind_reads_real_agent_selection_and_rejects_widening() -> None:
    args = make_bind_args("worker", "claude-code")
    settings = next(item for item in args["entries"] if item["kind"] == "settings")
    settings.pop("default_agent", None)
    settings["agent"] = "worker"
    result = do_bind("worker", "claude-code", entries=args["entries"])
    assert result.ok, result.deny

    widened_args = make_bind_args("worker", "claude-code")
    widened_settings = next(
        item for item in widened_args["entries"] if item["kind"] == "settings"
    )
    widened_settings["permissions"] = {"allow": ["Bash"]}
    denied = do_bind("worker", "claude-code", entries=widened_args["entries"])
    assert denied.ok is False and denied.deny is not None
    assert denied.deny.reason in {"BINDING_WIDENS_SCOPE", "PARENT_WIDENS_SCOPE"}


def test_disk_reader_rejects_symlink_missing_and_mode_drift(tmp_path: Path) -> None:
    artifact = render_install_artifact(
        CURRENT_RULE_VERSION, "worker", "claude-code", "meta-flow", "meta-flow"
    )
    root = tmp_path / "symlink"
    _write(root, artifact)
    outside = tmp_path / "outside.md"
    outside.write_text(artifact.file_map()[".claude/agents/worker.md"].text, encoding="utf-8")
    role_file = root / ".claude/agents/worker.md"
    role_file.unlink()
    role_file.symlink_to(outside)
    snapshot = read_install_snapshot(
        root, role="worker", host="claude-code", project_id="meta-flow", project_kind="meta-flow"
    )
    assert snapshot.ok is False
    assert any(finding["code"] == "ENTRY_SYMLINK" for finding in snapshot.findings)
    denied = bind_installed(root, role="worker", host="claude-code", session=None)
    assert denied.ok is False

    missing_root = tmp_path / "missing-metadata"
    _write(missing_root, artifact)
    (missing_root / ".meta-flow/install.yaml").unlink()
    missing = read_install_snapshot(
        missing_root,
        role="worker",
        host="claude-code",
        project_id="meta-flow",
        project_kind="meta-flow",
    )
    assert missing.ok is False
    assert any(
        finding["code"] == "INSTALL_METADATA_MISSING" for finding in missing.findings
    )

    clean_root = tmp_path / "clean"
    _write(clean_root, artifact)
    validation = validate_install_artifacts(artifact, clean_root)
    assert validation.ok, validation.findings
    drifted = validate_install_artifacts(
        artifact,
        clean_root,
        modes={".claude/agents/worker.md": 0o600},
    )
    assert drifted.ok is False
    assert any(item["code"] == "PERMISSION_DRIFT" for item in drifted.findings)
    wrong_version = clean_root / ".claude/agents/worker.md"
    wrong_version.write_text(
        wrong_version.read_text(encoding="utf-8").replace(
            f"rule_version={CURRENT_RULE_VERSION}", "rule_version=1.3.8"
        ),
        encoding="utf-8",
    )
    version_validation = validate_install_artifacts(artifact, clean_root)
    assert version_validation.ok is False
    codes = {item["code"] for item in version_validation.findings}
    assert "ENTRY_VERSION_MISMATCH" in codes or "VERSION_HEADER_MISSING" in codes

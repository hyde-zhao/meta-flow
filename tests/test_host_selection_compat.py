"""BUG-0050, T022 event 155. Check the peer before changing installation records."""

import json

import pytest
import yaml
from test_host_selection_0050 import (
    CLAUDE_WORKER,
    CODEX,
    MANIFEST,
    STATE,
    _check_skills,
    _configure,
    _install,
    _remove_entries,
    _scan,
    _tree,
)
from test_host_selection_0050 import private_home as private_home
from test_install_r5_entry import _install_legacy_manual
from test_upgrade_r5_support import write_file

from meta_flow import codex
from meta_flow.host_adapter import CURRENT_RULE_VERSION, render_install_artifact
from meta_flow.install import InstallError, load_install_manifest
from meta_flow.inventory.entries import detect_hosts


def _add_entries(root, host, paths):
    artifact = render_install_artifact(CURRENT_RULE_VERSION, "worker", host, "production", "demo")
    assert artifact.ok, artifact.deny
    for name in paths:
        write_file(root / name, artifact.file_map()[name].content)


def _peer(root, case):
    _install(root, "production", "worker", "codex")
    _add_entries(root, "claude-code", CLAUDE_WORKER)
    assert _scan(root) == (CODEX | CLAUDE_WORKER, set())
    if case == "triggers":
        entry = root / "CLAUDE.md"
        lines = entry.read_bytes().splitlines(keepends=True)
        (mapping,) = [line for line in lines if b"<!-- skill-triggers:" in line]
        lines.remove(mapping)
        entry.write_bytes(b"".join(lines))
        return

    path = root / ".claude/settings.json"
    settings = json.loads(path.read_bytes())
    hooks = settings["hooks"]
    if case == "matcher":
        hooks["SessionStart"][0]["matcher"] = "resume|clear|compact"
    elif case == "pretool":
        del hooks["PreToolUse"]
    else:
        assert case == "custom"
        for event in ("SessionStart", "PreToolUse"):
            hooks[event].insert(
                0,
                {
                    "matcher": hooks[event][0]["matcher"],
                    "hooks": [{"type": "command", "command": "echo local"}],
                },
            )
    path.write_text(json.dumps(settings, indent=2, sort_keys=True, ensure_ascii=False) + "\n")


def _expect_refusal(root, dry_run):
    before = _tree(root)
    try:
        with pytest.raises(InstallError):
            codex.configure(root, dry_run=dry_run)
    finally:
        assert _tree(root) == before


@pytest.mark.parametrize("case", ["matcher", "pretool", "triggers"])
@pytest.mark.parametrize("dry_run", [True, False], ids=["preview", "apply"])
def test_damaged_peer_cannot_promote_codex(tmp_path, case, dry_run):
    root = tmp_path / "project"
    _peer(root, case)
    _check_skills(root, "worker", "codex")
    _expect_refusal(root, dry_run)


def test_valid_extra_hooks_survive_promotion(tmp_path):
    root = tmp_path / "project"
    _peer(root, "custom")
    before = _tree(root)
    preview, reported, changed = _configure(root)
    assert preview == reported == changed
    after = _tree(root)
    for path in CLAUDE_WORKER | CODEX:
        assert after[path] == before[path]
    assert load_install_manifest(root)["host"] == "both"
    _check_skills(root, "worker", "both")


@pytest.fixture
def lost_legacy_peer(tmp_path):
    root = tmp_path / "legacy"
    _install_legacy_manual(root, role="worker", project_kind="production", project_id="demo")
    record = yaml.safe_load((root / MANIFEST).read_bytes())
    assert record["schema"] == 1 and record["tool_version"] == "1.3.8" and "host" not in record
    assert record["claude"]["managed_role"] == record["settings"]["agent"] == "worker"
    assert {item["path"] for item in record["files"]} | {
        record["settings"]["path"]
    } == CLAUDE_WORKER
    assert not (root / STATE).exists() and not (root / ".meta-flow/anchors/worker.json").exists()
    _remove_entries(root, CLAUDE_WORKER)
    # Leave no Claude directory as a hint. Only the schema 1 record survives.
    (root / ".claude/agents").rmdir()
    (root / ".claude").rmdir()
    _add_entries(root, "codex", CODEX)
    return root


def test_legacy_registration_keeps_missing_peer(lost_legacy_peer):
    root = lost_legacy_peer
    before = _tree(root)
    hosts = detect_hosts(root, "worker", [root])
    observed = _scan(root)
    assert _tree(root) == before
    assert observed == (CODEX, CLAUDE_WORKER)
    assert set(hosts) == {"claude-code", "codex"}


@pytest.mark.parametrize("dry_run", [True, False], ids=["preview", "apply"])
def test_lost_legacy_peer_blocks_reconfiguration(lost_legacy_peer, dry_run):
    _expect_refusal(lost_legacy_peer, dry_run)

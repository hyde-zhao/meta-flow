"""BUG-0050: a broken Claude selection must leave a readable Codex install intact."""

import json

import pytest
from test_host_selection_0050 import (
    CLAUDE_WORKER,
    USER_SAMPLES,
    _check_skills,
    _configure,
    _install,
    _skill_paths,
    _tree,
)
from test_host_selection_0050 import private_home as private_home
from test_upgrade_r5_support import write_file

from meta_flow import codex
from meta_flow.host_adapter import CURRENT_RULE_VERSION, render_install_artifact
from meta_flow.install import InstallError, load_install_manifest


@pytest.fixture
def codex_with_claude_entries(tmp_path):
    root = tmp_path / "project"
    _install(root, "production", "worker", "codex")
    both = render_install_artifact(CURRENT_RULE_VERSION, "worker", "both", "production", "demo")
    assert both.ok
    for path in CLAUDE_WORKER:
        write_file(root / path, both.file_map()[path].content)
    assert load_install_manifest(root)["host"] == "codex"
    return root


@pytest.mark.parametrize("damage", ["empty", "wrong-role", "no-hook", "agent", "instructions"])
def test_broken_claude_cannot_break_codex(codex_with_claude_entries, damage):
    root = codex_with_claude_entries
    if damage in {"agent", "instructions"}:
        path = ".claude/agents/worker.md" if damage == "agent" else "CLAUDE.md"
        (root / path).write_text("unusable\n")
    else:
        settings = root / ".claude/settings.json"
        data = json.loads(settings.read_bytes())
        if damage == "empty":
            data = {}
        elif damage == "wrong-role":
            data["agent"] = "designer"
        else:
            del data["hooks"]["SessionStart"]
        settings.write_text(json.dumps(data) + "\n")

    _check_skills(root, "worker", "codex")
    before = _tree(root)
    for dry_run in (True, False):
        with pytest.raises(InstallError):
            codex.configure(root, dry_run=dry_run)
        assert _tree(root) == before
        _check_skills(root, "worker", "codex")


def test_valid_claude_entries_preserve_customizations(codex_with_claude_entries):
    root = codex_with_claude_entries
    before = _tree(root)
    preview, reported, changed = _configure(root)
    assert preview == reported == changed
    protected = _skill_paths("codex", (*USER_SAMPLES, "reviewer"))
    for path in protected | CLAUDE_WORKER | {"AGENTS.md"}:
        assert (root / path).read_bytes() == before[path][-1]
    assert load_install_manifest(root)["host"] == "both"
    _check_skills(root, "worker", "both")

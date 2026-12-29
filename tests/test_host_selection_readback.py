"""BUG-0050, event 170. Preserve readable skills and surviving host evidence."""

import pytest
import yaml
from test_host_selection_0050 import (
    CLAUDE_WORKER,
    CODEX,
    MANIFEST,
    STATE,
    _check_skills,
    _remove_entries,
    _scan,
    _tree,
)
from test_host_selection_0050 import private_home as private_home
from test_host_selection_compat import _add_entries, _expect_refusal
from test_host_selection_counterpart import (
    codex_with_claude_entries as codex_with_claude_entries,
)
from test_host_selection_records import ANCHOR
from test_install_r5_entry import _install_legacy_manual

from meta_flow import codex, install_r5
from meta_flow.host_adapter import CURRENT_RULE_VERSION
from meta_flow.host_adapter.disk import read_install_snapshot
from meta_flow.install import load_install_manifest
from meta_flow.inventory.entries import detect_hosts

AGENT = ".claude/agents/worker.md"


@pytest.mark.parametrize("dry_run", [True, False], ids=["preview", "apply"])
@pytest.mark.parametrize(
    ("entry", "code"),
    [
        pytest.param(AGENT, "SKILL_TRIGGER_INVALID", id="agent-triggers"),
        pytest.param(AGENT, "OLD_RULE_VERSION", id="agent-version"),
        pytest.param("CLAUDE.md", "OLD_RULE_VERSION", id="instructions-version"),
    ],
)
def test_unreadable_peer_cannot_replace_codex_registration(
    codex_with_claude_entries, entry, code, dry_run
):
    root = codex_with_claude_entries
    path = root / entry
    original = path.read_bytes()
    if code == "SKILL_TRIGGER_INVALID":
        (line,) = [s for s in original.splitlines(keepends=True) if b"<!-- skill-triggers:" in s]
        path.write_bytes(original.replace(line, b""))
    else:
        marker = f"rule_version={CURRENT_RULE_VERSION}".encode()
        assert original.count(marker) == 1
        path.write_bytes(original.replace(marker, b"rule_version=1.3.8"))

    # The peer's native skills are not installed yet. Isolate the entry diagnosis.
    peer = read_install_snapshot(root, role="worker", host="claude-code")
    assert {f["code"] for f in peer.findings if f["path"] == entry} == {code}
    _check_skills(root, "worker", "codex")
    _expect_refusal(root, dry_run)
    _check_skills(root, "worker", "codex")


def test_original_state_keeps_missing_claude_after_legacy_addition(tmp_path):
    root = tmp_path / "legacy"
    _install_legacy_manual(root, role="worker", project_kind="production", project_id="demo")
    original = yaml.safe_load((root / MANIFEST).read_bytes())
    assert (
        original["schema"] == 1 and original["tool_version"] == "1.3.8" and "host" not in original
    )
    codex.configure(root)
    _check_skills(root, "worker", "both")
    state = yaml.safe_load((root / STATE).read_bytes())
    assert state == {**original, install_r5.LEGACY_STATE_MARKER: True}

    (root / MANIFEST).unlink()
    (root / ANCHOR).unlink()
    _remove_entries(root, CLAUDE_WORKER)
    assert load_install_manifest(root) == state
    for dry_run in (True, False):
        _expect_refusal(root, dry_run)
    before = _tree(root)
    hosts = set(detect_hosts(root, "worker", [root]))
    present, missing = _scan(root)
    assert _tree(root) == before
    assert (hosts, present, missing) == ({"codex", "claude-code"}, CODEX, CLAUDE_WORKER)


@pytest.mark.parametrize(
    ("role", "project", "records"),
    [
        pytest.param("worker", "demo", {MANIFEST}, id="canonical-codex"),
        pytest.param("designer", "demo", set(), id="other-role"),
        pytest.param("worker", "other", {ANCHOR}, id="other-project"),
    ],
)
def test_stale_legacy_state_does_not_select_claude(tmp_path, role, project, records):
    root = tmp_path / "mixed"
    _install_legacy_manual(root, role=role, project_kind="production", project_id=project)
    install_r5.write_legacy_state(root, load_install_manifest(root))
    (root / MANIFEST).unlink()
    _remove_entries(root, {"CLAUDE.md", ".claude/settings.json", f".claude/agents/{role}.md"})
    # The project comparison needs an independent ID. Codex entry text alone has none.
    _add_entries(root, "codex", CODEX | records)
    before = _tree(root)
    assert detect_hosts(root, "worker", [root]) == ["codex"]
    assert _scan(root) == (CODEX, set())
    assert _tree(root) == before

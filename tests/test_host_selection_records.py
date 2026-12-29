"""BUG-0050, T022 review 140: damaged records must not hide host evidence."""

import json

import pytest
import yaml
from test_host_selection_0050 import (
    CLAUDE_WORKER,
    CODEX,
    MANIFEST,
    STATE,
    _install,
    _plan,
    _remove_entries,
    _scan,
    _snapshot_151,
    _tree,
)
from test_host_selection_0050 import private_home as private_home
from test_install_r5_entry import _install_legacy_manual

from meta_flow import codex, install_r5
from meta_flow.install import InstallError, load_install_manifest
from meta_flow.inventory import inspect

ANCHOR = ".meta-flow/anchors/worker.json"


def _save_state(root):
    install_r5.write_legacy_state(
        root, {**load_install_manifest(root), "workspace_root": str(root.parent)}
    )


@pytest.mark.parametrize("host", [None, ""], ids=["null", "empty"])
def test_blank_host_keeps_registered_peer(tmp_path, capsys, host):
    snap, now = _snapshot_151(tmp_path, "meta-flow", "both")
    root = snap / "workspace/meta-flow"
    _save_state(root)
    manifest = root / MANIFEST
    record = yaml.safe_load(manifest.read_bytes())
    record["host"] = host
    manifest.write_text(yaml.safe_dump(record, sort_keys=False))
    (root / ANCHOR).unlink()
    _remove_entries(root, CLAUDE_WORKER)

    before = _tree(snap)
    report = inspect("machine-a", "meta-flow", snapshot_root=snap, now=now)
    worker = next(d for d in report.directories if d.role == "worker")
    missing = {f.path for f in worker.findings if f.code == "entry_missing"}
    plan = _plan(snap, now, "meta-flow", capsys)["worker"]
    assert _tree(snap) == before
    assert set(worker.hosts_installed) == {"codex", "claude-code"}
    assert missing == {f"workspace/meta-flow/{name}" for name in CLAUDE_WORKER}
    assert plan["host"] == "both"
    assert "INVENTORY_CONFLICT" in {b["code"] for b in plan["blockers"]}
    assert not plan["operations"]


def test_added_host_survives_stale_single_host_state(tmp_path):
    root = tmp_path / "project"
    _install(root, "production", "worker", "claude-code")
    _save_state(root)
    codex.configure(root)
    assert yaml.safe_load((root / MANIFEST).read_bytes())["host"] == "both"
    assert yaml.safe_load((root / STATE).read_bytes())["host"] == "claude-code"
    (root / ANCHOR).unlink()
    _remove_entries(root, CODEX)
    assert _scan(root) == (CLAUDE_WORKER, CODEX)


@pytest.mark.parametrize("dry_run", [True, False], ids=["preview", "apply"])
def test_incomplete_canonical_identity_cannot_bypass_anchor(tmp_path, dry_run):
    root = tmp_path / "project"
    _install(root, "production", "worker", "codex")
    manifest = root / MANIFEST
    record = yaml.safe_load(manifest.read_bytes())
    assert record["schema"] == 3 and not (root / STATE).exists()
    del record["project_id"]
    manifest.write_text(yaml.safe_dump(record, sort_keys=False))
    anchor = root / ANCHOR
    anchor.write_text(json.dumps({**json.loads(anchor.read_bytes()), "host": "both"}))

    before = _tree(root)
    try:
        with pytest.raises(InstallError):
            codex.configure(root, dry_run=dry_run)
    finally:
        assert _tree(root) == before


def test_legacy_claude_can_add_codex(tmp_path):
    root = tmp_path / "legacy"
    _install_legacy_manual(root, role="worker", project_kind="production", project_id="demo")
    before = _tree(root)
    preview = codex.configure(root, dry_run=True)
    assert _tree(root) == before
    assert set(codex.configure(root)) == set(preview)
    assert _scan(root) == (CLAUDE_WORKER | CODEX, set())
    assert load_install_manifest(root)["host"] == "both"


def test_inventory_diagnoses_looping_entry(tmp_path):
    snap, now = _snapshot_151(tmp_path, "meta-flow", "codex")
    entry = snap / "workspace/meta-flow/AGENTS.md"
    entry.unlink()
    entry.symlink_to(entry.name)
    report = inspect("machine-a", "meta-flow", snapshot_root=snap, now=now)
    worker = next(d for d in report.directories if d.role == "worker")
    path = entry.relative_to(snap).as_posix()
    assert any(f.path == path for f in worker.findings)
    assert not any(e.path == path and e.present for e in worker.entries)
    assert entry.is_symlink() and entry.readlink().as_posix() == entry.name

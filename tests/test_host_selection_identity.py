"""BUG-0050, event 187. Independent workspace identity and blank host registration."""

import pytest
import yaml
from test_host_selection_0050 import (
    CLAUDE,
    CLAUDE_WORKER,
    CODEX,
    MANIFEST,
    STATE,
    _install,
    _remove_entries,
    _scan,
    _tree,
)
from test_host_selection_0050 import private_home as private_home
from test_host_selection_compat import _expect_refusal
from test_host_selection_records import ANCHOR
from test_install_r5_entry import _install_legacy_manual, _write_yaml
from test_upgrade_r5_support import write_file

from meta_flow import codex, identity, install_r5, inventory
from meta_flow.host_adapter import CURRENT_RULE_VERSION, render_install_artifact
from meta_flow.install import load_install_manifest

WORKSPACE = ".meta-flow/workspace.yaml"
MANAGER_ANCHOR = ".meta-flow/anchors/manager.json"
CLAUDE_MANAGER = {path.format(role="manager") for path in CLAUDE}


def _manager(root, workspace_id):
    _install_legacy_manual(root, role="manager", project_kind="production", project_id="bravo")
    original = load_install_manifest(root)
    assert original["schema"] == 1 and original["tool_version"] == "1.3.8"
    assert "host" not in original
    install_r5.write_legacy_state(root, original)
    (root / MANIFEST).unlink()
    assert not (root / MANAGER_ANCHOR).exists()
    workspace = root / WORKSPACE
    if workspace_id is None:
        workspace.unlink()
    else:
        _write_yaml(
            workspace, {**yaml.safe_load(workspace.read_bytes()), "project_id": workspace_id}
        )


@pytest.mark.parametrize("dry_run", [True, False], ids=["preview", "apply"])
def test_foreign_state_cannot_register_intact_manager(tmp_path, dry_run):
    root = tmp_path / "workspace"
    _manager(root, "alpha")
    assert identity.workspace_identity(root)["project_id"] == "alpha"
    assert install_r5.load_legacy_state(root)["project_id"] == "bravo"
    assert _scan(root, "manager") == (CLAUDE_MANAGER, set())
    _expect_refusal(root, dry_run)


@pytest.mark.parametrize(
    "workspace_id", ["alpha", "bravo", None], ids=["foreign", "same", "absent"]
)
def test_lost_manager_entries_need_compatible_state(tmp_path, workspace_id):
    root = tmp_path / "workspace"
    _manager(root, workspace_id)
    _remove_entries(root, CLAUDE_MANAGER)
    artifact = render_install_artifact(
        CURRENT_RULE_VERSION, "manager", "codex", "production", workspace_id or "bravo"
    )
    assert artifact.ok, artifact.deny
    for name in CODEX:
        write_file(root / name, artifact.file_map()[name].content)

    before = _tree(root)
    report = inventory.inspect(
        "t030", None, snapshot_root=tmp_path, authorized_roots=[root], probe={}
    )
    assert report.read_only_verified and _tree(root) == before
    (manager,) = [d for d in report.directories if d.role == "manager"]
    if workspace_id:
        assert report.project_id == manager.project_id == workspace_id
    missing = {f.path for f in report.findings if f.role == "manager" and f.code == "entry_missing"}
    for dry_run in (True, False):
        _expect_refusal(root, dry_run)
    if workspace_id == "alpha":
        assert (set(manager.hosts_installed), missing) == ({"codex"}, set())
    else:
        assert set(manager.hosts_installed) == {"codex", "claude-code"}
        assert missing == {f"workspace/{name}" for name in CLAUDE_MANAGER}


def test_matching_legacy_manager_can_add_codex(tmp_path):
    root = tmp_path / "workspace"
    _manager(root, "bravo")
    before = _tree(root)
    preview = codex.configure(root, dry_run=True)
    assert _tree(root) == before
    assert set(codex.configure(root)) == set(preview)
    for name in (MANIFEST, MANAGER_ANCHOR):
        record = yaml.safe_load((root / name).read_bytes())
        assert (record["project_id"], record["host"]) == ("bravo", "both")
    assert _scan(root, "manager") == (CODEX | CLAUDE_MANAGER, set())


@pytest.mark.parametrize("host", [" ", "codex"], ids=["blank", "explicit"])
def test_manifest_host_against_surviving_both_state(tmp_path, host):
    root = tmp_path / "worker"
    _install(root, "production", "worker", "both")
    install_r5.write_legacy_state(root, load_install_manifest(root))
    assert yaml.safe_load((root / STATE).read_bytes())["host"] == "both"
    (root / ANCHOR).unlink()
    _remove_entries(root, CLAUDE_WORKER)
    manifest = root / MANIFEST
    _write_yaml(manifest, {**yaml.safe_load(manifest.read_bytes()), "host": host})
    before = _tree(root)
    observed = _scan(root)
    assert _tree(root) == before
    if host == "codex":
        assert load_install_manifest(root)["host"] == "codex"
        assert observed == (CODEX, set())
        codex.configure(root)
        assert _scan(root) == observed
    else:
        assert load_install_manifest(root)["host"] == "both"
        for dry_run in (True, False):
            _expect_refusal(root, dry_run)
        assert observed == (CODEX, CLAUDE_WORKER)

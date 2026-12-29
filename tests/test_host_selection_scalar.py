"""BUG-0050 / T022 event 198: compare identities from real Manager artifacts."""

import json

import pytest
import yaml
from test_host_selection_0050 import CLAUDE, CODEX, MANIFEST, STATE, _configure, _scan, _tree

from meta_flow import codex, identity, install_r5
from meta_flow.install import InstallError, load_install_manifest

ANCHOR = ".meta-flow/anchors/manager.json"
WORKSPACE = ".meta-flow/workspace.yaml"
PEERS = {path.format(role="manager") for path in CLAUDE}


@pytest.fixture(autouse=True)
def private_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("META_FLOW_HOME", str(tmp_path / "home/.meta-flow"))


def _install(root, project, workspace):
    artifact = install_r5.render_artifact("manager", "both", project, "production")
    assert not install_r5.install_artifact_files(root, artifact)["conflicts"]
    for item in artifact.files:
        assert (root / item.path).read_bytes() == item.content
    if workspace is not None:
        data = {"schema": 1, "project_id": workspace, "project_kind": "production"}
        (root / WORKSPACE).write_text(yaml.safe_dump(data), encoding="utf-8")
        assert identity.workspace_identity(root)["project_id"] == workspace
    assert json.loads((root / ANCHOR).read_bytes())["project_id"] == project
    assert not (root / STATE).exists()


def _registration(root):
    return tuple(
        yaml.safe_load((root / path).read_bytes())["project_id"] if (root / path).exists() else None
        for path in (MANIFEST, STATE, ANCHOR)
    )


def _refusals(root):
    # Exercise both modes even when the preview incorrectly permits the write.
    before = _tree(root)
    results = []
    for dry_run in (True, False):
        try:
            paths = codex.configure(root, dry_run=dry_run)
        except InstallError as exc:
            results.append(str(exc))
        else:
            results.append([path.relative_to(root).as_posix() for path in paths])
        if dry_run:
            assert _tree(root) == before
    after = _tree(root)
    changed = sorted(p for p in before.keys() | after.keys() if before.get(p) != after.get(p))
    assert not changed, (results, changed, _registration(root))
    return results


def _assert_rejected(results, reason):
    for result in results:
        assert isinstance(result, str) and reason in result, results


@pytest.mark.parametrize("workspace", ["demo", "123", None], ids=["foreign", "same", "unknown"])
@pytest.mark.parametrize("intact", [True, False], ids=["intact", "missing"])
def test_numeric_state_after_loss(tmp_path, workspace, intact):
    source = tmp_path / "source"
    _install(source, "123", "123")
    assert _registration(source) == (123, None, "123")
    assert install_r5.manifest_identity(load_install_manifest(source)) == ("123", "production")
    assert _configure(source) == ({STATE}, {STATE}, {STATE})
    assert _registration(source) == (123, 123, "123")
    assert type(install_r5.load_legacy_state(source)["project_id"]) is int

    root = tmp_path / "target"
    _install(root, workspace or "123", workspace)
    for path in (MANIFEST, ANCHOR):
        (root / path).unlink()
    (root / STATE).write_bytes((source / STATE).read_bytes())
    if not intact:
        for path in PEERS:
            (root / path).unlink()

    before = _tree(root)
    assert _registration(root) == (None, 123, None)
    record = load_install_manifest(root)
    assert record["project_id"] == 123 and record["host"] == "both"
    conflict = workspace == "demo"
    assert bool(identity.project_mismatch(identity.workspace_identity(root), record)) == conflict
    observed = _scan(root, "manager")
    assert _tree(root) == before

    if conflict or not intact:
        results = _refusals(root)
        assert observed == (
            CODEX | (PEERS if intact else set()),
            set() if conflict else PEERS,
        )
        _assert_rejected(results, "项目身份冲突" if conflict else "Claude Code 入口缺失")
        assert _registration(root) == (None, 123, None)
    else:
        assert observed == (CODEX | PEERS, set())
        expected = {MANIFEST, ANCHOR}
        assert _configure(root) == (expected, expected, expected)
        assert _registration(root) == (123, 123, "123")
        assert (root / STATE).read_bytes() == (source / STATE).read_bytes()
        assert install_r5.manifest_identity(load_install_manifest(root)) == ("123", "production")


@pytest.mark.parametrize("project, workspace", [("123", "demo"), ("demo", "123")])
def test_foreign_manifest_cannot_seed_state(tmp_path, project, workspace):
    root = tmp_path / "target"
    _install(root, project, workspace)
    assert identity.project_mismatch(identity.workspace_identity(root), load_install_manifest(root))
    _assert_rejected(_refusals(root), "项目身份冲突")


def test_lost_anchor_cannot_rebind_leading_zeros(tmp_path):
    root = tmp_path / "target"
    _install(root, "00123", "00123")
    assert _registration(root) == (83, None, "00123")
    (root / ANCHOR).unlink()
    assert identity.project_mismatch(identity.workspace_identity(root), load_install_manifest(root))
    _assert_rejected(_refusals(root), "项目身份冲突")

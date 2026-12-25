from __future__ import annotations

from meta_flow.artifact_store import ArtifactStore


def test_artifact_store_basic_import(tmp_path):
    store = ArtifactStore("A", store_root=tmp_path / ".meta-flow", actor="worker")
    assert store.project == "A"
    assert store.revision() == 0

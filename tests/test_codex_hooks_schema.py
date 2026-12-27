"""Codex rejects unknown top-level fields even in otherwise valid hook files."""

import json
from pathlib import Path

import pytest
from test_upgrade_r5_support import make_actor, make_directory, make_inventory, make_service

from meta_flow.host_adapter.artifacts import codex_hooks_document
from meta_flow.host_adapter.disk import read_install_snapshot
from meta_flow.install_r5 import merge_codex_hooks
from meta_flow.upgrade_r5 import builtin_registry


def test_codex_hooks_migrate_and_preserve_customizations(tmp_path: Path) -> None:
    target = codex_hooks_document("1.5.0")
    payload = json.loads(target)
    assert set(payload) == {"hooks"}
    payload["description"] = "custom"
    payload["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": "true"}]}]
    legacy = json.dumps(dict(payload, version="1.5.0"))
    path = tmp_path / ".codex/hooks.json"
    path.parent.mkdir()
    path.write_text(legacy)
    snapshot = read_install_snapshot(tmp_path, role="worker", host="codex")
    assert any(
        f["code"] == "HOOKS_UNREADABLE" and "version" in f["message"] for f in snapshot.findings
    )
    result = merge_codex_hooks(legacy, target)
    assert json.loads(result["content"]) == payload
    assert merge_codex_hooks(result["content"].decode(), target)["action"] == "unchanged"


def test_upgrade_accepts_exact_old_codex_rendering(tmp_path: Path) -> None:
    registry = builtin_registry()
    directory = make_directory(
        tmp_path, directory_id="worker", host="codex", installed_version="1.3.8"
    )
    path = Path(directory.root) / ".codex/hooks.json"
    old = dict(json.loads(path.read_text()), version="1.3.8")
    path.write_text(json.dumps(old, indent=2, sort_keys=True) + "\n")
    service = make_service(tmp_path, registry)
    service.register_inventory(make_inventory("inv", [directory]))
    plan = service.plan("inv", registry.target_digest(), actor=make_actor())
    worker = plan.directories["worker"]
    assert not worker.conflicts
    assert any(op.path == ".codex/hooks.json" for op in worker.operations)


@pytest.mark.parametrize("host", ["claude-code", "codex", "both"])
def test_historical_upgrade_updates_both_anchors(tmp_path: Path, host: str) -> None:
    from meta_flow.upgrade_r5.baselines import historical_codex_baseline

    registry = builtin_registry()
    directory = make_directory(
        tmp_path,
        directory_id="worker",
        host=host,
        installed_version="1.5.0",
    )
    historical = historical_codex_baseline("worker", host, "meta-flow", "meta-flow")
    for rel, content in historical.items():
        (Path(directory.root) / rel).write_bytes(content)
    service = make_service(tmp_path, registry)
    service.register_inventory(make_inventory("inv", [directory]))
    plan = service.plan("inv", registry.target_digest(), actor=make_actor())
    worker = plan.directories["worker"]
    assert not worker.conflicts
    expected = {".meta-flow/install.yaml", ".meta-flow/anchors/worker.json"}
    if host != "codex":
        expected.add(".claude/agents/worker.md")
    if host != "claude-code":
        expected.add(".codex/hooks.json")
    target = registry.target_manifest(registry.version, "worker", host, "meta-flow", "meta-flow")
    expected.update(path for path, spec in target.items() if historical.get(path) != spec.content)
    assert {op.path for op in worker.operations} == expected


def test_merge_removes_duplicate_host_commands_only():
    target = codex_hooks_document("1.5.0")
    payload = json.loads(target)
    groups = payload["hooks"]["SessionStart"]
    custom = {"type": "command", "command": "echo local"}
    groups.append({"hooks": [*groups[0]["hooks"], custom]})
    result = merge_codex_hooks(json.dumps(payload), target)
    merged = json.loads(result["content"])["hooks"]["SessionStart"]
    assert merged == [groups[0], {"hooks": [custom]}]


def test_agent_header_repair_preserves_user_section(tmp_path):
    from test_upgrade_r5_support import customise_user_section

    from meta_flow.install_r5 import install_artifact_files, render_artifact
    from meta_flow.upgrade_r5.baselines import historical_codex_baseline

    directory = make_directory(
        tmp_path, directory_id="worker", host="both", installed_version="1.5.0"
    )
    root = Path(directory.root)
    for rel, content in historical_codex_baseline(
        "worker", "both", "meta-flow", "meta-flow"
    ).items():
        (root / rel).write_bytes(content)
    agent = root / ".claude/agents/worker.md"
    customise_user_section(agent, "local note")
    registry = builtin_registry()
    service = make_service(tmp_path, registry)
    service.register_inventory(make_inventory("inv", [directory]))
    plan = service.plan("inv", registry.target_digest(), actor=make_actor())
    worker = plan.directories["worker"]
    assert not worker.conflicts
    operation = next(op for op in worker.operations if op.path == ".claude/agents/worker.md")
    assert operation.target_content.startswith(b"---\nname: worker")
    assert b"local note" in operation.target_content
    artifact = render_artifact("worker", "both", "meta-flow", "meta-flow")
    result = install_artifact_files(root, artifact)
    assert not result["conflicts"]
    assert agent.read_bytes().startswith(b"---\nname: worker")
    assert "local note" in agent.read_text()
    assert not install_artifact_files(root, artifact)["updated"]

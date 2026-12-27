import json

import pytest

from meta_flow.host_adapter import CURRENT_RULE_VERSION
from meta_flow.host_adapter.artifacts import render_install_artifact, validate_install_artifacts
from meta_flow.install_r5 import install_artifact_files, merge_settings
from meta_flow.upgrade_r5.baselines import before_agent_policy, preserve_entry_user_bytes


@pytest.mark.parametrize("role", ["manager", "maintainer", "designer", "worker"])
@pytest.mark.parametrize("kind", ["production", "meta-flow"])
@pytest.mark.parametrize("dialog", [False, True, None])
def test_old_policy_upgrade(tmp_path, role, dialog, kind):
    project = "demo" if kind == "production" else kind
    artifact = render_install_artifact(CURRENT_RULE_VERSION, role, "both", kind, project)
    old = before_agent_policy(role, "both", kind, project, dialog=bool(dialog), released=dialog is None)
    if dialog is None and kind == "production":
        # Pinned from the v1.5.0 wheel (619492f), not this renderer.
        digest = {
            "worker": "fcc82b96cdcc3e6ab9d7899af2b76cc13ad29905b9d83b15a8ed8304d871cc7e",
            "designer": "7f8a9f9894bb118f30cbf622a9625513172c57e3dac33d61b32945ffccc06381",
            "manager": "4c2434d65072b3ad6e4fb7f8660a6a65cbd1b4753b48d39fec6342d5c1e00238",
            "maintainer": "c5af2b5fe9cb227161d4691c83ee485429e7fb9b1c6fdd1c834d08e4a1e1920d",
        }[role]
        assert f"artifact_digest: sha256:{digest}\n".encode() in old[".meta-flow/install.yaml"]
    for path, content in old.items():
        dest = tmp_path / path
        dest.parent.mkdir(exist_ok=True, parents=True)
        dest.write_bytes(content)
        dest.chmod(0o644)
    custom = tmp_path / ".claude/agents/reviewer.md"
    custom.write_bytes(b"custom")
    config = tmp_path / ".meta-flow/policy.yaml"
    config.write_bytes(b"logging: true\n")
    result = install_artifact_files(tmp_path, artifact)
    assert config.read_bytes() == b"logging: true\n"
    assert not result["conflicts"]
    assert custom.read_bytes() == b"custom"
    assert validate_install_artifacts(artifact, tmp_path).ok
    assert not install_artifact_files(tmp_path, artifact)["updated"]


def test_custom_section_and_separate_hook():
    old = before_agent_policy("manager", "both", "meta-flow", "meta-flow", dialog=False)
    artifact = render_install_artifact(CURRENT_RULE_VERSION, "manager", "both", "meta-flow", "meta-flow")
    new = {f.path: f.content for f in artifact.files}
    base = old["CLAUDE.md"]
    local = base.replace("（升级保留此区域内容）\n".encode(), b"@local")
    result = preserve_entry_user_bytes(base, local, new["CLAUDE.md"])
    assert b"@local<!-- mf:user:end" in result
    assert preserve_entry_user_bytes(base, b"extra" + local, new["CLAUDE.md"]) is None
    path = ".claude/settings.json"
    data = json.loads(old[path])
    group = data["hooks"]["PreToolUse"][0]
    custom = dict(type="command", command="user-tool")
    group["hooks"].append(custom)
    merged = merge_settings(json.dumps(data), new[path], "manager")
    groups = json.loads(merged["content"])["hooks"]["PreToolUse"]
    assert len(groups) == 2 and groups[1]["matcher"] == group["matcher"]
    assert groups[1]["hooks"] == [custom] and "^Agent$" in groups[0]["matcher"]

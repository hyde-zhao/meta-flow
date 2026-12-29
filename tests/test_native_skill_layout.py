"""Current installations use only the selected hosts' native skill trees."""

import pytest
from test_skill_triggers import HOSTS, NAMES

from meta_flow.host_adapter import CURRENT_RULE_VERSION, read_install_snapshot
from meta_flow.install_r5 import install_artifact_files, render_artifact
from meta_flow.upgrade_r5 import builtin_registry


@pytest.mark.parametrize("role", NAMES)
@pytest.mark.parametrize("kind", ["meta-flow", "production"])
@pytest.mark.parametrize("host", [*HOSTS, "both"])
def test_native_skill_layout(tmp_path, role, kind, host):
    artifact = render_artifact(role, host, "demo", kind)
    selected = tuple(HOSTS) if host == "both" else (host,)
    names = {*NAMES[role], "reviewer"}
    expected = {
        f"{HOSTS[tool]}/skills/{name}/SKILL.md": tool for tool in selected for name in names
    }
    skills = [item for item in artifact.files if item.kind in {"skill", "reviewer"}]
    assert len(skills) == len(expected)
    assert {item.path: item.host for item in skills} == expected
    assert {trigger["skill"] for trigger in artifact.skill_triggers} == set(NAMES[role])
    files = artifact.file_map()
    assert ".claude/agents/reviewer.md" not in files

    result = install_artifact_files(tmp_path, artifact)
    assert not result["conflicts"]
    assert {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("SKILL.md")} == set(expected)
    for tool, base in HOSTS.items():
        assert (tmp_path / base).exists() == (tool in selected)
    for tool in selected:
        snapshot = read_install_snapshot(
            tmp_path, role=role, host=tool, project_id="demo", project_kind=kind
        )
        assert snapshot.ok, snapshot.findings
        assert {s["path"] for s in snapshot.skills} == {p for p, h in expected.items() if h == tool}
        assert all(s["host"] == tool and s["version"] == CURRENT_RULE_VERSION for s in snapshot.skills)
    for name in names:
        paths = [f"{HOSTS[tool]}/skills/{name}/SKILL.md" for tool in selected]
        copies = [files[path] for path in paths]
        policy = ("reviewer", "protected") if name == "reviewer" else ("skill", "managed")
        assert all((item.kind, item.policy) == policy for item in copies)
        assert all((tmp_path / path).read_bytes() == copies[0].content for path in paths)
        if host == "both":
            assert not (tmp_path / paths[0]).samefile(tmp_path / paths[1])
        assert all(not (tmp_path / path).is_symlink() for path in paths)


def test_old_codex_customizations_stay_in_place(tmp_path):
    previous = builtin_registry().target_manifest("1.5.1", "worker", "codex", "production", "demo")
    custom = {}
    for name in ("skill-a", "skill-b", "skill-c", "reviewer"):
        path = f".claude/skills/{name}/SKILL.md"
        custom[path] = previous[path].content + b"local edits\r\n"
        (tmp_path / path).parent.mkdir(parents=True)
        (tmp_path / path).write_bytes(custom[path])

    artifact = render_artifact("worker", "codex", "demo", "production")
    result = install_artifact_files(tmp_path, artifact, force=True)
    assert not result["conflicts"]
    assert custom.keys().isdisjoint(result["by_path"])
    assert {path: (tmp_path / path).read_bytes() for path in custom} == custom
    reviewer = ".agents/skills/reviewer/SKILL.md"
    assert (tmp_path / reviewer).read_bytes() == artifact.file_map()[reviewer].content
    assert b"local edits" not in (tmp_path / reviewer).read_bytes()


@pytest.mark.parametrize("base", HOSTS.values())
def test_same_name_conflict_and_protected_reviewer(tmp_path, base):
    artifact = render_artifact("worker", "both", "demo", "production")
    assert not install_artifact_files(tmp_path, artifact)["conflicts"]
    managed = f"{base}/skills/readonly-review/SKILL.md"
    reviewer = f"{base}/skills/reviewer/SKILL.md"
    (tmp_path / reviewer).write_bytes(b"private reviewer")
    (tmp_path / managed).write_bytes(b"unrecognized skill")
    result = install_artifact_files(tmp_path, artifact, force=True)
    assert result["conflicts"] == [managed]
    assert (tmp_path / managed).read_bytes() == b"unrecognized skill"
    assert (tmp_path / reviewer).read_bytes() == b"private reviewer"
    for item in artifact.files:
        if item.kind == "reviewer" and item.path != reviewer:
            assert (tmp_path / item.path).read_bytes() == item.content

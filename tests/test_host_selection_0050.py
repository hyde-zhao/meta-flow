"""BUG-0050: shared skills must not turn a Codex installation into two hosts."""

import json
from pathlib import Path

import pytest
import yaml
from test_install_r5_entry import _install_138_baseline, _prepare_inventory_snapshot
from test_skill_triggers import HOSTS, NAMES
from test_upgrade_r5_support import install_files, write_file

from meta_flow import cli, codex, install_r5, skills
from meta_flow.host_adapter import CURRENT_RULE_VERSION, render_install_artifact
from meta_flow.install import InstallError, load_install_manifest
from meta_flow.inventory import inspect
from meta_flow.inventory.entries import scan_entries
from meta_flow.upgrade_r5 import builtin_registry

PROJECTS = {"meta-flow": "meta-flow", "production": "demo"}
ROLES = {
    "manager": ".",
    "designer": "meta-contract",
    "worker": "meta-flow",
    "maintainer": ".meta-flow/maintainer",
}
CODEX = {"AGENTS.md", ".codex/hooks.json"}
CLAUDE = {"CLAUDE.md", ".claude/settings.json", ".claude/agents/{role}.md"}
USER_SAMPLES = ("skill-a", "skill-b", "skill-c")
# The 1.5.1 manifest shipped these four files even for Codex alone.
SHARED = {
    f".claude/skills/{name}/SKILL.md" for name in ("skill-a", "skill-b", "skill-c", "reviewer")
}
MANIFEST = ".meta-flow/install.yaml"
STATE = ".meta-flow/install-state.yaml"
USER_END = b"<!-- mf:user:end id=custom -->"


@pytest.fixture(autouse=True)
def private_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("META_FLOW_HOME", str(tmp_path / "home/.meta-flow"))


def _tree(root):
    return {
        path.relative_to(root).as_posix(): (
            path.stat().st_mode,
            path.stat().st_mtime_ns,
            path.read_bytes() if path.is_file() else None,
        )
        for path in root.rglob("*")
    }


def _note(entry):
    content = entry.read_bytes()
    assert content.count(USER_END) == 1
    entry.write_bytes(content.replace(USER_END, "本地说明 0050\n".encode() + USER_END))


def _skill_paths(host, names):
    selected = tuple(HOSTS) if host == "both" else (host,)
    return {f"{HOSTS[tool]}/skills/{name}/SKILL.md" for tool in selected for name in names}


def _install(root, kind, role, host):
    artifact = render_install_artifact(CURRENT_RULE_VERSION, role, host, kind, PROJECTS[kind])
    assert artifact.ok, artifact.deny
    result = install_r5.install_artifact_files(root, artifact)
    assert not result["conflicts"]
    expected = _skill_paths(host, (*NAMES[role], "reviewer"))
    assert {p for p in result["updated"] if p.endswith("/SKILL.md")} == expected
    assert {p.relative_to(root).as_posix() for p in root.rglob("SKILL.md")} == expected
    for item in artifact.files:
        assert (root / item.path).read_bytes() == item.content
    for tool, base in HOSTS.items():
        if host not in (tool, "both"):
            assert not (root / base).exists()
            continue
        _note(root / ("CLAUDE.md" if tool == "claude-code" else "AGENTS.md"))
        # Current installs omit the old examples. Seed user-owned copies per host.
        for name in USER_SAMPLES:
            path = root / base / "skills" / name / "SKILL.md"
            assert not path.exists()
            write_file(path, f"# Local {tool} {name}\n")
        for name in ("reviewer", "skill-a"):
            path = root / base / "skills" / name / "SKILL.md"
            path.write_bytes(path.read_bytes() + b"\nLocal 0050\r\n")


def _scan(root, role="worker", host="auto"):
    entries, findings, _, _ = scan_entries(role, root, root, root, [root], hosts_filter=host)
    return {entry.path for entry in entries if entry.present}, {
        finding.path for finding in findings if finding.code == "entry_missing"
    }


@pytest.mark.parametrize("kind", PROJECTS)
@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("host", ["codex", "claude-code", "both"])
def test_fresh_inventory(tmp_path, kind, role, host):
    root = tmp_path / "project"
    _install(root, kind, role, host)
    before = _tree(root)
    claude = {path.format(role=role) for path in CLAUDE}
    expected = {"codex": CODEX, "claude-code": claude, "both": CODEX | claude}[host]
    assert (CODEX | claude) & before.keys() == expected
    if host != "both":
        assert _scan(root, role, host) == (expected, set())
    observed = _scan(root, role)
    assert _tree(root) == before
    assert observed == (expected, set())


def _check_skills(root, role, host):
    installed = skills.validate_skills(root)
    hosts = {"claude-code", "codex"} if host == "both" else {host}
    assert not [row["errors"] for row in installed if row["errors"]]
    assert {(row["host"], row["name"]) for row in installed} == {
        (selected, name) for name in NAMES[role] for selected in hosts
    }
    for name in NAMES[role]:
        shown = skills.show_skill(root, name)
        assert shown["body"] and shown["meta"]["roles"] == [role]
        assert Path(shown["path"]) in {
            root / HOSTS[selected] / "skills" / name / "SKILL.md" for selected in hosts
        }


def _configure(root):
    before = _tree(root)
    preview = {p.relative_to(root).as_posix() for p in codex.configure(root, dry_run=True)}
    assert _tree(root) == before
    reported = {p.relative_to(root).as_posix() for p in codex.configure(root)}
    after = _tree(root)
    files = {p for tree in (before, after) for p, (_, _, data) in tree.items() if data is not None}
    changed = {p for p in files if before.get(p) != after.get(p)}
    for dry_run in (True, False):
        assert not codex.configure(root, dry_run=dry_run)
        assert _tree(root) == after
    return preview, reported, changed


@pytest.mark.parametrize("kind", PROJECTS)
@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("host", ["codex", "claude-code", "both"])
def test_configure_write_set(tmp_path, kind, role, host):
    root = tmp_path / "project"
    _install(root, kind, role, host)
    before = _tree(root)
    assert STATE not in before
    expected = {STATE}
    if host == "claude-code":  # Explicitly adding Codex to a real Claude installation.
        expected |= CODEX | {MANIFEST, f".meta-flow/anchors/{role}.json"}
        expected |= _skill_paths("codex", (*NAMES[role], "reviewer"))
    preview, reported, changed = _configure(root)
    protected = _skill_paths(host, (*USER_SAMPLES, "reviewer"))
    for path in protected | ({"AGENTS.md", "CLAUDE.md"} & before.keys()):
        assert (root / path).read_bytes() == before[path][-1]
    state = install_r5.load_legacy_state(root)
    assert state and state["role"] == role and state["project_id"] == PROJECTS[kind]
    assert state["r5_canonical"] is True
    if host == "codex":
        assert state["host"] == "codex"
    assert (preview, reported, changed) == (expected, expected, expected)


@pytest.mark.parametrize("kind", PROJECTS)
@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize(
    "host,target", [("codex", "codex"), ("claude-code", "both"), ("both", "both")]
)
def test_configure_registration_and_skills(tmp_path, kind, role, host, target):
    root = tmp_path / "project"
    _install(root, kind, role, host)
    _check_skills(root, role, host)
    # Existing local machine binding must survive a repeat configuration.
    install_r5.write_legacy_state(
        root, {**load_install_manifest(root), "workspace_root": str(tmp_path)}
    )
    state = (root / STATE).read_bytes()
    preview, reported, changed = _configure(root)
    assert (root / STATE).read_bytes() == state
    assert preview == reported == changed
    anchor = json.loads((root / f".meta-flow/anchors/{role}.json").read_bytes())
    for record in (
        anchor,
        yaml.safe_load((root / MANIFEST).read_bytes()),
        load_install_manifest(root),
    ):
        assert (record["role"], record["project_id"], record["host"]) == (
            role,
            PROJECTS[kind],
            target,
        )
    _check_skills(root, role, target)
    if target == "codex":
        assert not changed


@pytest.mark.parametrize("kind", PROJECTS)
def test_codex_skills_after_initial_state_creation(tmp_path, kind):
    root = tmp_path / "project"
    _install(root, kind, "worker", "codex")
    _check_skills(root, "worker", "codex")
    codex.configure(root)
    _check_skills(root, "worker", "codex")


@pytest.mark.parametrize("damage", ["user-marker", "managed-skill", "role-conflict"])
def test_conflict_stops_before_writing(tmp_path, damage):
    root = tmp_path / "project"
    _install(root, "production", "worker", "codex")
    if damage == "user-marker":
        path = root / "AGENTS.md"
        path.write_bytes(path.read_bytes().replace(USER_END, b""))
        _, findings, _, _ = scan_entries("worker", root, root, root, [root])
        assert any(
            f.code == "entry_managed_markers_malformed" and f.path == "AGENTS.md" for f in findings
        )
    elif damage == "managed-skill":
        path = root / ".agents/skills/task-execution/SKILL.md"
        path.write_bytes(path.read_bytes() + b"changed\n")
    else:
        install_r5.write_legacy_state(root, {"role": "designer"})
    before = _tree(root)
    for dry_run in (True, False):
        with pytest.raises(InstallError):
            codex.configure(root, dry_run=dry_run)
        assert _tree(root) == before


def _snapshot_151(tmp_path, kind, host):
    project = PROJECTS[kind]
    snap, workspace, now = _prepare_inventory_snapshot(
        tmp_path / "snapshot",
        project_id=project,
        project_kind=kind,
        installed_version="1.5.1",
        roles=(),
    )
    registry = builtin_registry()
    for role, rel in ROLES.items():
        root = workspace / rel
        manifest = registry.target_manifest("1.5.1", role, host, kind, project)
        install_files(root, manifest)
        assert SHARED <= manifest.keys()
        entry = root / ("CLAUDE.md" if host == "claude-code" else "AGENTS.md")
        assert b"rule-version: 1.5.1" in entry.read_bytes()
        _note(entry)
        write_file(
            root / ".meta-flow/anchor.json",
            json.dumps(
                {
                    "role": role,
                    "project_id": project,
                    "session_id": f"sess-{role}",
                    "source": "session-start",
                    "updated_at": now,
                    "root": root.relative_to(snap).as_posix(),
                }
            ),
        )
    return snap, now


@pytest.mark.parametrize("kind", PROJECTS)
@pytest.mark.parametrize("host", ["codex", "claude-code", "both"])
def test_inventory_151(tmp_path, kind, host):
    snap, now = _snapshot_151(tmp_path, kind, host)
    before = _tree(snap)
    report = inspect("machine-a", PROJECTS[kind], snapshot_root=snap, now=now)
    assert _tree(snap) == before
    assert {d.role for d in report.directories} == set(ROLES)
    expected = {"codex", "claude-code"} if host == "both" else {host}
    assert set(report.hosts_detected) == expected
    for directory in report.directories:
        assert set(directory.hosts_installed) == expected
        assert not [f for f in directory.findings if f.code == "entry_missing"]


def _plan(snap, now, kind, capsys, host=None):
    before = _tree(snap)
    args = [
        "upgrade-r5",
        "plan",
        "--snapshot-root",
        str(snap),
        "--project-root",
        str(snap / "workspace"),
        "--state-dir",
        str(snap.parent / "state"),
        "--machine-alias",
        "machine-a",
        "--project-id",
        PROJECTS[kind],
        "--project-kind",
        kind,
        "--now",
        now,
        "--target-version",
        CURRENT_RULE_VERSION,
        "--json",
    ]
    if host:
        args.extend(["--host-filter", host])
    capsys.readouterr()
    rc = cli.main(args)
    output = capsys.readouterr()
    assert rc == 0, output
    assert _tree(snap) == before
    plans = json.loads(output.out)["directories"].values()
    assert sorted(d["role"] for d in plans) == sorted(ROLES)
    return {d["role"]: d for d in plans}


def _operations(plans, host):
    result = {}
    for role, plan in plans.items():
        assert not plan["blockers"] and not plan["conflicts"], (
            role,
            plan["blockers"],
            plan["conflicts"],
        )
        assert (plan["from_version"], plan["target_version"], plan["host"]) == (
            "1.5.1",
            CURRENT_RULE_VERSION,
            host,
        )
        assert plan["operations"] and plan["expected_write_set"]
        result[role] = (
            sorted(plan["expected_write_set"]),
            sorted(
                (op["path"], op["action"], op["target_digest"], op["target_mode"])
                for op in plan["operations"]
            ),
        )
    return result


@pytest.mark.parametrize("kind", PROJECTS)
@pytest.mark.parametrize("host", ["codex", "claude-code", "both"])
def test_upgrade_151(tmp_path, capsys, kind, host):
    snap, now = _snapshot_151(tmp_path, kind, host)
    auto = _plan(snap, now, kind, capsys)
    if host == "both":
        _operations(auto, host)
    else:
        explicit = _operations(_plan(snap, now, kind, capsys, host), host)
        assert _operations(auto, host) == explicit


@pytest.mark.parametrize("host", ["codex", "claude-code"])
def test_upgrade_keeps_real_conflicts(tmp_path, capsys, host):
    snap, now = _snapshot_151(tmp_path, "production", host)
    conflicts = {
        ".claude/skills/reviewer/SKILL.md": "PROTECTED_CUSTOMIZED",
        ".claude/skills/skill-a/SKILL.md": "CUSTOMIZED_CONFLICT",
    }
    # Keep parent and child copies identical to isolate customization from shadowing.
    for rel in ROLES.values():
        for path in conflicts:
            with (snap / "workspace" / rel / path).open("ab") as file:
                file.write(b"\nprivate text\n")
    for selection in (host, None):
        plan = _plan(snap, now, "production", capsys, selection)["worker"]
        assert not plan["operations"]
        assert {c["path"]: c["code"] for c in plan["conflicts"]} == conflicts
        assert not plan["blockers"]


CLAUDE_WORKER = {path.format(role="worker") for path in CLAUDE}


def _remove_entries(root, missing):
    for name in missing:
        (root / name).unlink()
    if missing == CODEX:
        (root / ".codex").rmdir()


@pytest.mark.parametrize("remaining", sorted(CLAUDE_WORKER | CODEX))
def test_single_registration_does_not_hide_other_host_entry(tmp_path, remaining):
    root = tmp_path / "project"
    host = "codex" if remaining in CLAUDE_WORKER else "claude-code"
    _install(root, "production", "worker", host)
    both = render_install_artifact(CURRENT_RULE_VERSION, "worker", "both", "production", "demo")
    assert both.ok
    write_file(root / remaining, both.file_map()[remaining].content)
    missing = (CLAUDE_WORKER if host == "codex" else CODEX) - {remaining}
    assert _scan(root) == ((CODEX | CLAUDE_WORKER) - missing, missing)


@pytest.mark.parametrize(
    "missing",
    [
        {"CLAUDE.md"},
        {".claude/settings.json"},
        {".claude/agents/worker.md"},
        CLAUDE_WORKER,
        {"AGENTS.md"},
        {".codex/hooks.json"},
        CODEX,
    ],
    ids=["instructions", "settings", "agent", "all-claude", "agents", "hooks", "all-codex"],
)
def test_both_reports_missing_entries(tmp_path, missing):
    root = tmp_path / "project"
    _install(root, "production", "worker", "both")
    _remove_entries(root, missing)
    before = _tree(root)
    actual = _scan(root)
    assert _tree(root) == before
    assert actual == ((CODEX | CLAUDE_WORKER) - missing, missing)


@pytest.mark.parametrize("missing", [CLAUDE_WORKER, CODEX], ids=["claude", "codex"])
def test_upgrade_does_not_downgrade_both(tmp_path, capsys, missing):
    snap, now = _snapshot_151(tmp_path, "meta-flow", "both")
    worker = snap / "workspace/meta-flow"
    _remove_entries(worker, missing)
    plan = _plan(snap, now, "meta-flow", capsys)["worker"]
    assert plan["host"] == "both"
    assert "INVENTORY_CONFLICT" in {b["code"] for b in plan["blockers"]}
    assert not plan["operations"]


@pytest.mark.parametrize("remaining", sorted(CLAUDE_WORKER | CODEX))
def test_legacy_without_manifest_keeps_partial_host_evidence(tmp_path, remaining):
    root = tmp_path / "legacy"
    _install_138_baseline(root, role="worker", project_kind="production", project_id="demo")
    (root / MANIFEST).unlink()
    (root / ".meta-flow/anchors/worker.json").unlink()
    partial = CLAUDE_WORKER if remaining in CLAUDE_WORKER else CODEX
    missing = partial - {remaining}
    for name in missing:
        (root / name).unlink()
    before = _tree(root)
    assert _scan(root) == ((CODEX | CLAUDE_WORKER) - missing, missing)
    for dry_run in (True, False):
        with pytest.raises(InstallError, match="缺少安装记录"):
            codex.configure(root, dry_run=dry_run)
    assert _tree(root) == before

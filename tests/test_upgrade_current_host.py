"""R5-P4-T035. Exercise the registered CLI against isolated installed bytes."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_host_selection_0050 import _note, _snapshot_151
from test_install_r5_entry import _anchor, _seed_workspace

from meta_flow import cli, roles, skills
from meta_flow.host_adapter import bind_installed, load_session_from_anchor, read_install_snapshot
from meta_flow.upgrade_r5 import builtin_registry

HOSTS = {"codex": "CODEX_THREAD_ID", "claude-code": "CLAUDE_CODE_SESSION_ID"}
ENTRIES = {"codex": "AGENTS.md", "claude-code": "CLAUDE.md"}
REGISTRATION = {".meta-flow/install.yaml", ".meta-flow/anchors/worker.json"}
WORKER = "meta-flow:meta-flow"


def _files(root):
    return {
        p.relative_to(root).as_posix(): (
            p.read_bytes(), p.stat().st_mode, p.stat().st_ino, p.stat().st_mtime_ns
        )
        for p in root.rglob("*") if p.is_file()
    }


@pytest.fixture
def project(tmp_path, monkeypatch, capsys, request):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("META_FLOW_HOME", str(tmp_path / ".meta-flow"))
    snap, _ = _snapshot_151(tmp_path, "meta-flow", "both")
    workspace = snap / "workspace"
    role = getattr(request, "param", "worker")
    roots = _seed_workspace(workspace, "meta-flow", "meta-flow")
    root = roots["worker"] if role == "worker" else workspace
    selected = WORKER if role == "worker" else "meta-flow:root"
    _note(root / "CLAUDE.md")

    def switch(host, sid=None):
        for key in roles.SESSION_ENVS:
            monkeypatch.delenv(key, raising=False)
        if host:
            sid = sid or f"{host}-{role}"
            monkeypatch.setenv(HOSTS[host], sid)
            _anchor(root, sid, role=role, host=host, project_id="meta-flow")
        return sid

    def command(action, *extra, expected=0):
        args = [
            "upgrade-r5", action, "--project-dir", str(root),
            "--state-dir", str(tmp_path / "state"), "--json",
        ]
        if action == "plan":
            args.extend([
                "--snapshot-root", str(snap), "--project-root", str(workspace),
                "--machine-alias", "machine-a", "--project-id", "meta-flow",
                "--project-kind", "meta-flow", "--now", datetime.now(UTC).isoformat(),
                "--directory", selected, "--target-version", "1.5.2",
            ])
        if action == "apply":
            args.extend(["--plan", str(tmp_path / "plan.json"), "--scope-directory", selected])
        before = _files(snap)
        capsys.readouterr()
        rc = cli.main([*args, *extra])
        output = capsys.readouterr()
        assert (rc == expected if expected is not None else rc != 0), output
        if action == "plan" or rc:
            assert before == _files(snap)
        payload = json.loads(output.out or output.err)
        if action == "plan" and rc == 0:
            (tmp_path / "plan.json").write_text(output.out)
            return payload["directories"][selected]
        return payload

    def select_worker():
        nonlocal root, role, selected
        root, role, selected = roots["worker"], "worker", WORKER

    command.select_worker = select_worker
    return root, switch, command


@pytest.mark.parametrize("first,second", [tuple(HOSTS), tuple(reversed(HOSTS))])
def test_two_sessions(project, first, second):
    root, switch, command = project
    registry = builtin_registry()
    target = registry.target_manifest("1.5.2", "worker", "both", "meta-flow", "meta-flow")
    for index, host in enumerate((first, second)):
        sid = switch(host)
        before = _files(root)
        plan = command("plan")
        assert (plan["host"], plan["from_version"]) == (host, "1.5.1")
        assert not plan["blockers"] and not plan["conflicts"]
        native = registry.target_manifest("1.5.2", "worker", host, "meta-flow", "meta-flow")
        expected = set(native) - REGISTRATION - {".codex/hooks.json"}
        if not index:
            expected |= REGISTRATION
        assert {op["path"] for op in plan["operations"]} == expected
        result = command("apply")
        assert result["status"] == "applied_pending_reload"
        assert not result["write_set_outside"]
        assert set(result["write_set_actual"]) == {str(root / path) for path in expected}
        after = _files(root)
        assert {p for p in before.keys() | after.keys() if before.get(p) != after.get(p)} == expected
        for rel in REGISTRATION:
            assert after[rel][0] == target[rel].content
        for entry in ENTRIES.values():
            assert "本地说明 0050".encode() in after[entry][0]
        ledger = json.loads(Path(result["ledger_path"]).read_text())
        assert ledger["actor"]["host"] == host and ledger["apply_session_id"] == sid
        assert ledger["directories"][WORKER]["host"] == host
        session = load_session_from_anchor(root, sid, role="worker", host=host, project_id="meta-flow")
        binding = bind_installed(root, role="worker", host=host, session=session)
        assert binding.ok, binding.deny
        assert skills.show_skill(root, "task-execution")["meta"]["version"] == "1.5.2"
        peer = read_install_snapshot(root, role="worker", host=second)
        assert peer.rule_version == ("1.5.1" if not index else "1.5.2")
        repeat = command("plan")
        assert repeat["from_version"] == "1.5.2"
        assert not repeat["blockers"] and not repeat["conflicts"] and not repeat["operations"]
        assert command("apply")["status"] == "empty"
        assert _files(root) == after


@pytest.mark.parametrize("project", ["manager"], indirect=True)
def test_root_registration_is_not_the_command_version(project):
    _, switch, command = project
    for host in HOSTS:
        switch(host)
        assert command("plan")["from_version"] == "1.5.1"
        assert command("apply")["status"] == "applied_pending_reload"
        repeat = command("plan")
        assert not repeat["operations"] and not repeat["blockers"] and not repeat["conflicts"]
    assert command("plan", "--running-version", "1.5.2")["blockers"]


@pytest.mark.parametrize("host", HOSTS)
def test_peer_damage_and_plan_replay(project, host):
    root, switch, command = project
    peer = next(other for other in HOSTS if other != host)
    peer_tree = ".claude" if peer == "claude-code" else ".agents"
    (root / ENTRIES[peer]).unlink()
    (root / peer_tree / "skills/task-execution/SKILL.md").write_bytes(b"custom")
    switch(host)
    before = _files(root)
    for option, value in (("--host-filter", peer), ("--actor-host", peer),
                          ("--session-id", "unused"), ("--actor-role", "maintainer")):
        failure = command("plan", option, value, expected=None)
        assert "全部重新安装最新版" in failure["recovery"]
    assert command("plan")["operations"]
    switch(peer)
    assert "HOST_MISMATCH" in command("apply", expected=None)["error"]["message"]
    switch(host)
    assert command("apply")["status"] == "applied_pending_reload"
    after = _files(root)
    for rel, original in before.items():
        if rel.startswith(peer_tree + "/"):
            assert after[rel] == original
    assert not (root / ENTRIES[peer]).exists()
    switch(peer)
    assert command("plan")["blockers"]


@pytest.mark.parametrize("rel", [
    ".meta-flow/anchors/worker.json", ".meta-flow/install.yaml",
    ".agents/skills/self-verification/SKILL.md", ".agents/skills/reviewer/SKILL.md",
])
def test_conflict_stops_before_writing(project, rel):
    root, switch, command = project
    switch("codex")
    (root / rel).parent.mkdir(exist_ok=True, parents=True)
    with (root / rel).open("ab") as stream:
        stream.write(b"\n# private\n")
    row = command("plan")
    assert (row["conflicts"] or row["blockers"]) and not row["operations"]
    failure = command("apply", expected=4)
    assert not failure["write_set_actual"] and not failure["run_id"]
    assert "保留" in failure["recovery"] and "本项目全部重新安装最新版" in failure["recovery"]


def test_reused_registration_drift(project):
    root, switch, command = project
    switch("codex")
    command("plan")
    command("apply")
    switch("claude-code")
    assert command("plan")["operations"]
    (root / ".meta-flow/anchors/worker.json").chmod(0o600)
    failure = command("apply", expected=4)
    assert not failure["write_set_actual"] and not failure["run_id"]


def test_offline_selection_and_real_parent_conflict(project):
    root, switch, command = project
    switch(None)
    assert command("plan")["host"] == "both"
    assert command("plan", "--host-filter", "claude-code")["host"] == "claude-code"
    switch("claude-code")
    command("plan")
    command("apply")
    with (root.parent / ".claude/skills/reviewer/SKILL.md").open("ab") as stream:
        stream.write(b"\nlocal reviewer\n")
    assert command("plan")["blockers"]


def test_session_identity_and_reload_evidence(project, monkeypatch):
    root, switch, command = project
    sid = switch("codex")
    _anchor(root, sid, role="worker", host="claude-code", project_id="meta-flow")
    assert "ANCHOR_INVALID" in command("plan", expected=None)["error"]["message"]
    switch("codex")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "foreign")
    assert "ANCHOR_INVALID" in command("plan", expected=None)["error"]["message"]
    switch("codex")
    command("plan")
    result = command("apply")
    switch("codex", "fresh-session")
    reload_args = ("reload", "--run-id", result["run_id"])
    assert "ANCHOR_INVALID" in command(*reload_args, "--host", "claude-code", expected=None)["error"]["message"]
    check = command(*reload_args, expected=3)
    assert check["status"] == "blocked" and not check["authority_granted"]
    assert len(check["disk_host_checks"]) == 1
    assert check["disk_host_checks"][0]["host"] == "codex"
    assert check["disk_host_checks"][0]["bind_ok"]



@pytest.mark.parametrize("project", ["manager"], indirect=True)
@pytest.mark.parametrize("host", HOSTS)
def test_root_then_worker(project, host):
    workspace, switch, command = project
    switch(host)
    command("plan")
    assert command("apply")["status"] == "applied_pending_reload"
    command.select_worker()
    switch(host)
    plan = command("plan")
    assert not plan["blockers"] and plan["operations"], plan["blockers"]
    assert command("apply")["status"] == "applied_pending_reload"
    before = _files(workspace)
    repeat = command("plan")
    assert not repeat["blockers"] and not repeat["conflicts"] and not repeat["operations"]
    assert command("apply")["status"] == "empty"
    assert _files(workspace) == before

    tree = ".agents" if host == "codex" else ".claude"
    with (workspace / tree / "skills/reviewer/SKILL.md").open("ab") as stream:
        stream.write(b"\nlocal reviewer\n")
    blocked = command("plan")
    assert blocked["blockers"] and not blocked["operations"]


@pytest.mark.parametrize("host", HOSTS)
def test_peer_broken_reference(project, host):
    root, switch, command = project
    peer = next(other for other in HOSTS if other != host)
    tree = ".claude" if peer == "claude-code" else ".agents"
    path = root / tree / "skills/task-execution/SKILL.md"
    with path.open("ab") as stream:
        stream.write(b"\n[missing](./missing.md)\n")
    switch(host)
    plan = command("plan")
    assert plan["operations"], plan["blockers"]
    switch(peer)
    plan = command("plan")
    assert plan["blockers"] and not plan["operations"], plan["conflicts"]

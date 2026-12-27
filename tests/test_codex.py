import io
import json
import os

import pytest
from host_session import start_session

from meta_flow import cli, codex, guard, roles
from meta_flow.global_store import bootstrap
from meta_flow.install import InstallError, install_designer, install_root
from meta_flow.workspace import workspace_add_project, workspace_init


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("META_FLOW_HOME", str(tmp_path / "global"))
    bootstrap()
    project = tmp_path / "demo"
    project.mkdir()
    install_root(project)
    workspace_init(project, "Demo")
    workspace_add_project(project, "web", "web")
    install_designer(project / "demo-contract", workspace_root=project)
    return project


def test_manager_help_and_bug_evidence_are_data(root):
    start_session(root, session_id="manager")

    def check(command):
        return codex.pretool({
            "cwd": str(root), "session_id": "manager", "tool_name": "Bash",
            "tool_input": {"command": command},
        })

    for command in (
        "mf role --json; mf hook session-start --help",
        "mf hook session-start -h && mf role --json",
        "mf role grant --help; mf hook session-start --help | head",
        "mf bug new --steps 'mf role --json; mf hook session-start --help'",
        "mf bug new --actual 'mf hook session-start 和 meta_flow.roles.write_anchor 被拒绝'",
        "mf bug new --actual '$(mf hook session-start)'",
    ):
        assert check(command) is None, command
    for command in (
        "mf role --json; mf hook session-start",
        "mf hook session-start -h && mf hook session-start",
        "mf bug new --actual 'help'; mf hook session-start",
        'mf bug new --actual "$(mf hook session-start)"',
        "mf hook session-start -- --help",
    ):
        assert check(command), command


def test_install_roundtrip(root, monkeypatch):
    monkeypatch.chdir(root)
    claude = (root / ".claude/settings.json").read_bytes()
    agents = root / "AGENTS.md"
    agents.write_text("local rules")
    hooks = root / ".codex/hooks.json"
    hooks.parent.mkdir()
    custom = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "echo hi"}]}]}}
    hooks.write_text(json.dumps(custom))
    assert cli.main(["install", "codex", "--workspace", "--dry-run"]) == 0
    assert not (root / "web/AGENTS.md").exists()
    assert cli.main(["install", "codex", "--workspace"]) == 0
    assert not codex.configure(root, workspace=True)
    for path, role in (
        (root, "manager"),
        (root / "web", "worker"),
        (root / "demo-contract", "designer"),
    ):
        assert f"Meta Flow · {role}" in (path / "AGENTS.md").read_text()
        assert (
            codex.HOOKS["PreToolUse"]
            in json.loads((path / ".codex/hooks.json").read_text())["hooks"]["PreToolUse"]
        )
    assert cli.main(["uninstall", "codex", "--workspace"]) == 0
    assert agents.read_text() == "local rules"
    assert json.loads(hooks.read_text()) == custom
    assert not (root / "web/AGENTS.md").exists()
    assert not (root / "web/.codex/hooks.json").exists()
    assert (root / ".claude/settings.json").read_bytes() == claude


def test_bad_child_config_does_not_partially_install(root):
    path = root / "web/AGENTS.md"
    path.write_text(codex.START)
    with pytest.raises(InstallError):
        codex.configure(root, workspace=True)
    assert not (root / "AGENTS.md").exists()
    path.unlink()
    path.symlink_to(root / "README.md")
    with pytest.raises(InstallError):
        codex.configure(root, workspace=True)


def test_session_and_pretool(root, monkeypatch, capsys):
    monkeypatch.chdir(root / "web")
    monkeypatch.setenv("CODEX_THREAD_ID", "thread")
    payload = {"cwd": str(root / "web"), "session_id": "thread"}
    assert codex.pretool(payload)
    monkeypatch.setattr(
        "sys.stdin", io.StringIO(json.dumps({**payload, "hook_event_name": "SessionStart"}))
    )
    assert cli.main(["hook", "session-start"]) == 0
    assert roles.read_anchor(root)["role"] == "worker"
    assert roles.read_anchor(root, "different") is None
    assert (
        codex.pretool({**payload, "tool_name": "Bash", "tool_input": {"command": "mf role --json"}})
        is None
    )
    command = "*** Begin Patch\n*** Add File: src/outside.py\n+oops\n*** End Patch"
    event = {**payload, "tool_name": "apply_patch", "tool_input": {"command": command}}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(event)))
    capsys.readouterr()
    assert cli.main(["hook", "codex-pretool"]) == 0
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_patch_all_paths_and_move(monkeypatch):
    monkeypatch.setattr(
        roles, "read_anchor", lambda *args: {"session_id": "thread", "source": "session-start"}
    )
    seen = []

    def check(payload, *, anchor):
        path = payload["tool_input"]["file_path"]
        seen.append(path)
        if path == "forbidden":
            return guard._deny("outside")

    monkeypatch.setattr(guard, "pretool_decision", check)
    payload = {"cwd": "/tmp", "session_id": "thread", "tool_name": "apply_patch"}
    command = """*** Begin Patch
*** Add File: a
+line
*** Delete File: b
*** Update File: c
*** Move to: forbidden
@@
-1
+2
*** End of File
*** End Patch"""
    assert codex.pretool({**payload, "tool_input": {"command": command}})
    assert seen == ["a", "b", "c", "forbidden"]
    assert (
        codex.pretool({**payload, "tool_input": {"command": command.replace("forbidden", "ok")}})
        is None
    )
    assert codex.pretool({**payload, "tool_input": {"command": "bad"}})


def test_session_identity(monkeypatch):
    monkeypatch.setenv("CODEX_SESSION_ID", "fallback")
    assert roles.current_session_id() == "fallback"
    monkeypatch.setenv("CODEX_THREAD_ID", "thread")
    assert roles.current_session_id() == "thread"
    assert roles.current_host() == "codex"
    assert roles.current_session_id("explicit") == "explicit"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "claude")
    assert roles.current_session_id() == "claude"
    assert roles.current_host() == "claude-code"
    for name in roles.SESSION_ENVS:
        assert guard._session_env_tamper(f"env -u {name} mf bug verify")
        assert guard._session_env_tamper(f"{name}=bad mf bug fix")


def test_worker_patch_lease_and_move(root, monkeypatch):
    from meta_flow import task

    result = task.create_task(
        root,
        "Codex worker",
        delivery="web",
        risk="low",
        allowed_paths=["src/**"],
        acceptance=[{"id": "A1", "method": "artifact", "expect": "完成"}],
    )
    sub = root / "web"
    monkeypatch.chdir(sub)
    monkeypatch.setenv("CODEX_THREAD_ID", "worker-one")
    start_session(sub, session_id="worker-one")
    start_session(sub, session_id="worker-two")

    def patch(body, sid="worker-one"):
        return codex.pretool(
            {
                "tool_name": "apply_patch",
                "session_id": sid,
                "cwd": str(sub),
                "tool_input": {"command": f"*** Begin Patch\n{body}\n*** End Patch"},
            }
        )

    add = "*** Add File: src/example.py\n+pass"
    assert patch(add)
    assert cli.main(["task", "start", result["task"]]) == 0
    assert patch(add) is None
    assert patch("*** Update File: src/example.py\n*** Move to: outside.py\n@@\n-pass\n+pass")
    assert patch(add, "worker-two")
    assert codex.pretool(
        {
            "tool_name": "Bash",
            "session_id": "worker-two",
            "cwd": str(sub),
            "tool_input": {"command": "echo x > src/example.py"},
        }
    )


@pytest.mark.parametrize("mask", [0o002, 0o022, 0o077])
def test_new_managed_codex_files_use_declared_mode(root, mask):
    from meta_flow.install import load_install_manifest

    artifact = codex._canonical_artifact(root, load_install_manifest(root))
    created = [item for item in artifact.files if not (root / item.path).exists()]
    assert "AGENTS.md" in {item.path for item in created}
    old = os.umask(mask)
    try:
        codex.configure(root)
    finally:
        os.umask(old)
    for item in created:
        assert (root / item.path).stat().st_mode & 0o777 == item.mode
    entry = root / "AGENTS.md"
    entry.chmod(0o600)
    entry.write_text(entry.read_text() + "\nlocal note\n")
    codex.configure(root)
    assert entry.stat().st_mode & 0o777 == 0o600
    assert "local note" in entry.read_text()
    assert codex.configure(root) == []

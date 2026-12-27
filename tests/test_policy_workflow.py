import json
from argparse import Namespace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
import yaml
from host_session import start_session

from meta_flow import agent_dispatch, codex, guard, project_access, roles
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.workspace import workspace_add_project, workspace_init


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("META_FLOW_HOME", str(tmp_path / "global"))
    bootstrap()
    root = tmp_path / "demo"
    root.mkdir()
    install_root(root)
    workspace_init(root, "Demo")
    workspace_add_project(root, "frontend", "frontend")
    monkeypatch.chdir(root)
    for key in roles.SESSION_ENVS:
        monkeypatch.delenv(key, raising=False)
    start_session(root, session_id="parent")
    return root


def event(root, tool, obj):
    key = "command" if tool == "Bash" else "file_path"
    return guard.pretool_decision(dict(tool_name=tool, cwd=str(root), session_id="parent",
                                      tool_input={key: str(obj)}))


def test_resource_policy(project):
    rules = project / ".meta-flow/grants/deny.yaml"
    rules.parent.mkdir(exist_ok=True)
    rules.write_text(yaml.safe_dump([
        dict(subject="manager", domain="shell", action="cd", object="private/**"),
        dict(subject="*", domain="file", action="write", object="private/**"),
        dict(subject="manager", domain="shell", action="whoami", object="*"),
    ]))
    private = project / "private"
    private.mkdir()
    (project / "link").symlink_to(private)
    assert event(project, "Bash", "cd link")
    assert event(project, "Bash", "whoami")
    assert not event(project, "Bash", "cd private2")
    assert not event(project, "Bash", "echo whoami")
    assert event(project, "Write", private / "text.md")
    assert event(project, "Bash", "echo sample > private/text.md")
    assert not event(project, "Read", private / "text.md")
    assert event(project, "Bash", "codex exec -C frontend task")
    assert not event(project, "Bash", "mf agent dispatch --target worker --directory frontend --check")
    rules.write_text("invalid")
    assert event(project, "Read", private)


def test_host_reviewer_is_not_a_worker_lease_or_a_named_identity(project, monkeypatch):
    from meta_flow import runtime_r5

    directory = project / "frontend"
    monkeypatch.chdir(directory)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "review")
    start_session(directory, session_id="review", agent_type="reviewer")
    paths = runtime_r5.resolve_paths(directory)
    binding = runtime_r5.resolve_binding(paths)
    assert binding.role == binding.actor_id == "reviewer"
    with pytest.raises(runtime_r5.R5RuntimeError):
        runtime_r5.resolve_binding(paths, owner="other")
    with pytest.raises(runtime_r5.R5RuntimeError):
        runtime_r5.ensure_roles(binding, ("worker",), "start")
    with pytest.raises(runtime_r5.R5RuntimeError):
        runtime_r5.resolve_binding(paths, require_named_actor=True)
    payload = dict(cwd=str(directory), session_id="review", tool_name="Write",
                   tool_input={"file_path": "src/a.py"})
    assert "REVIEW-001" in str(guard.pretool_decision(payload))
    policy = project / ".meta-flow/grants/deny.yaml"
    policy.parent.mkdir(exist_ok=True, parents=True)
    policy.write_text("- {subject: reviewer, domain: shell, action: pwd, object: '*'}\n")
    payload.update(tool_name="Bash", tool_input={"command": "pwd"})
    assert "DENY-1" in str(guard.pretool_decision(payload))
    monkeypatch.setattr(runtime_r5, "session_actor", lambda *args: "named-owner")
    assert runtime_r5.resolve_binding(paths).actor_id == "named-owner"


def test_review_read_scoped_to_active_submission(project, monkeypatch):
    import hashlib
    from contextlib import contextmanager

    from meta_flow import runtime_r5, task_access
    from meta_flow.task_flow.models import StageState, SubmissionRecord, SubmittedFile, TaskState

    directory = project / "frontend"
    (directory / "src").mkdir(exist_ok=True)
    (directory / "src/a.py").write_bytes(b"checked")
    record = SubmittedFile("src/a.py", "added", 0, 0, "sha256:" + hashlib.sha256(b"checked").hexdigest())
    sub = SubmissionRecord("s1-result", "demo", "T", "S1", 0, "worker", session_id="s1",
                           files=(record, SubmittedFile("outside","added",0,0,"")))
    stage = StageState("S2", status="ready", kind="review", review_scope=("src/**",))
    task = TaskState("demo","T",stage="S2", stages=[stage],review_mode="independent",submissions=[sub])
    binding = Namespace(session_id="s2", actor_id="reviewer", host="claude-code",role="reviewer")

    @contextmanager
    def session(args):
        yield Namespace(project_id="demo", binding=binding, flow=Namespace(tasks=lambda: [task]))

    monkeypatch.setattr(runtime_r5, "runtime_session", session)
    monkeypatch.setattr(runtime_r5, "resolve_paths", lambda root: Namespace(db_path=root / "README.md"))
    def check(name):
        access=task_access.current(directory,project/"demo-contract","s2")
        return access.allows(directory/name,write=False)
    assert check("src/a.py")
    for path in ("outside", "src/b.py", ".meta-flow/install.yaml"):
        assert not check(path)
    binding.actor_id = "worker"
    assert not check("src/a.py")
    binding.actor_id = "reviewer"
    task.open = False
    assert not check("src/a.py")


def test_cross_project_grant(project, monkeypatch):
    other = project.parent / "other"
    other.mkdir()
    install_root(other)
    workspace_init(other, "Other")
    path = other / "docs"
    path.mkdir()
    file = path / "example.md"
    file.write_text("sample")
    args = Namespace(session="parent", action="grant-read", path=path, minutes=2)
    assert event(project, "Read", file)
    assert event(project, "Bash", f"cat {file}")
    monkeypatch.setattr(roles, "is_tty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "YES")
    assert project_access.access_command(args) == 0
    assert not event(project, "Read", file)
    assert not event(project, "Bash", f"cat {file}")
    assert event(project, "Read", other / "sibling")
    from meta_flow import policy

    (project / policy.CONFIG).write_text(
        "tools: {SaveDocument: file.write}\ncommands: {save-doc: file.write}\n"
    )
    assert event(project, "SaveDocument", file)
    assert event(project, "Bash", f"save-doc {file}")
    assert event(project, "Write", file)
    assert event(project, "Bash", f"echo example > {file}")
    monkeypatch.setattr(project_access.time, "time", lambda: 9999999999)
    assert event(project, "Read", file)
    args.action = "revoke-read"
    assert project_access.access_command(args) == 0
    assert not project_access._record(project, "parent").exists()


def test_dispatch_requires_independent_receipt(project, monkeypatch):
    monkeypatch.setenv("CODEX_THREAD_ID", "parent")
    folder = project / "frontend"
    hooks = folder / ".codex/hooks.json"
    hooks.parent.mkdir(exist_ok=True)
    hooks.write_text(json.dumps({"hooks": {k: [v] for k, v in codex.HOOKS.items()}}))
    args = Namespace(target="worker", directory=folder, check=False, instruction="review")
    parent = roles.read_anchor(project, "parent")
    assert parent["role"] == "manager"
    response = dict(parent=parent)

    def run(argv, **kwargs):
        assert "CODEX_THREAD_ID" not in kwargs["env"]
        assert kwargs["cwd"] == folder and kwargs["input"].endswith("review")
        if response.get("fresh"):
            response["child"]["updated_at"] = datetime.now(UTC).isoformat()
        return SimpleNamespace(returncode=0, stdout='{"type":"thread.started","thread_id":"child"}\n'
                               '{"type":"turn.completed"}')

    monkeypatch.setattr(agent_dispatch.subprocess, "run", run)
    monkeypatch.setattr(roles, "read_anchor", lambda cwd, sid: response.get(sid))
    with pytest.raises(roles.RoleError, match="启动锚点"):
        agent_dispatch.dispatch(args)
    response["child"] = dict(parent, role="worker", root=folder, session_id="child",
                             updated_at=datetime.now(UTC).isoformat())
    with pytest.raises(roles.RoleError, match="启动锚点"):
        agent_dispatch.dispatch(args)
    response["fresh"] = True
    assert agent_dispatch.dispatch(args) == 0
    args.target = "reviewer"
    with pytest.raises(roles.RoleError, match="复核职责"):
        agent_dispatch.dispatch(args)
    args.target = "designer"
    with pytest.raises(roles.RoleError, match="派发权限"):
        agent_dispatch.dispatch(args)
    response["parent"] = dict(parent, role="worker")
    args.target = "worker"
    with pytest.raises(roles.RoleError, match="派发权限"):
        agent_dispatch.dispatch(args)


def test_reload_and_default_modes(project):
    from meta_flow import policy

    path = project / policy.CONFIG
    command = "novel-cli --data '../private/text' --future"
    assert event(project, "Bash", command) is None
    assert not (project / policy.LOG).exists()
    path.write_text("defaults: {shell: deny}\n")
    assert "POLICY-002" in str(event(project, "Bash", command))
    path.write_text("""defaults: {shell: deny}
allow:
  - {id: known, subject: manager, operation: shell.execute, object: novel-cli}
deny:
  - {id: no-out, subject: '*', operation: file.write, object: private/**}
""")
    assert event(project, "Bash", command) is None
    assert "no-out" in str(event(project, "Bash", command + " > private/new"))
    assert "no-out" in str(event(project, "Write", "private/new"))
    assert event(project, "Bash", command + "; next-command")
    assert event(project, "Bash", command + " | next-command")
    path.write_text("defaults: {shell: allow, shell: deny}")
    assert "POLICY-001" in str(event(project, "Bash", command))


def test_log_and_cli_outcome(project, capsys):
    from meta_flow import cli, policy

    path = project / policy.CONFIG
    path.write_text("""logging: true
defaults: {file.write: deny}
commands: {my-reader: file.read}
tools: {CustomRead: file.read}
deny:
  - {id: private, subject: manager, operation: file.read, object: private/**}
""")
    assert event(project, "Bash", "novel-cli secret-value") is None
    assert event(project, "Bash", "my-reader private/secret-value")
    assert event(project, "CustomRead", "private/secret-value")
    assert event(project, "Write", "docs/secret-value")
    assert cli.main(["role", "--json"]) == 0
    capsys.readouterr()
    log = project / policy.LOG
    events = [json.loads(line) for line in log.read_text().splitlines()]
    assert events[0] == dict(operation="Bash", object="novel-cli secret-value", result="allow")
    assert events[3] == dict(operation="Write", object="docs/secret-value", result="deny")
    assert events[4] == dict(operation="mf.role", object=["--json"], result="success")
    assert policy.run_cli(Namespace(command="role"), "manager", lambda: 1, ["role"]) == 1
    raw = log.read_text()
    assert json.loads(raw.splitlines()[-1])["result"] == "failure"
    path.write_text("logging: false")
    assert event(project, "Bash", "novel-cli") is None
    assert log.read_text() == raw
    assert cli.main(["policy", "reload"]) == 0


def test_agent_defaults_cannot_elevate(project):
    from meta_flow import policy

    def start(target):
        return guard.pretool_decision(dict(tool_name="Agent", cwd=str(project),
                                           session_id="parent", tool_input={"subagent_type": target}))

    path = project / policy.CONFIG
    path.write_text("defaults: {agent: deny}")
    assert start("worker")
    path.write_text("defaults: {agent: allow}")
    assert start("worker") is None
    assert start("maintainer")
    path.write_text("defaults: {mf: deny}")
    with pytest.raises(roles.RoleError):
        policy.run_cli(Namespace(command="role"), "manager", lambda: 0)


def test_apply_requires_maintainer_and_validates_before_replace(project, monkeypatch):
    import io
    import sys

    from meta_flow import cli, policy

    maintainer = project / ".meta-flow/maintainer"
    install_root(maintainer, agent="maintainer", workspace_root=project,
                 contract_dir=project / "demo-contract")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "parent")
    raw = b"logging: true\n"
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw)))
    assert cli.main(["policy", "apply"]) == 3
    monkeypatch.chdir(maintainer)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "maint")
    start_session(maintainer, session_id="maint")
    assert cli.main(["policy", "apply"]) == 0
    path = project / policy.CONFIG
    assert path.read_bytes() == raw
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"logging: wrong")))
    assert cli.main(["policy", "apply"]) == 3
    assert path.read_bytes() == raw


def test_logging_only_preserves_policy_decisions(project):
    from meta_flow import policy

    path = project / policy.CONFIG
    commands = [
        "unknown-tool '../private/data' '>'",
        "unknown-tool > private/data",
        "unknown-tool ; cd private",
        "unknown-tool ; git push origin main",
    ]
    base = """deny:
  - {id: block-private, subject: '*', operation: file.write, object: private/**}
  - {id: block-cd, subject: '*', operation: shell.chdir, object: private/**}
"""
    for enabled in ("false", "true", "false"):
        path.write_text(base + "logging: " + enabled + "\n")
        assert [bool(event(project, "Bash", cmd)) for cmd in commands] == [
            False, True, True, True
        ]
    recorded = (project / policy.LOG).read_text().splitlines()
    assert [json.loads(line) for line in recorded] == [
        dict(operation="Bash", object=cmd, result="allow" if i == 0 else "deny")
        for i, cmd in enumerate(commands)
    ]


def test_missing_file_objects_and_search_defaults(project):
    from meta_flow import policy

    (project / policy.CONFIG).write_text("""tools: {CustomRead: file.read}
commands: {exporter: file.write}
deny:
  - {id: no-root, subject: '*', operation: file.read, object: '.'}
""")
    for tool in ("Read", "Edit", "Write", "NotebookEdit", "MultiEdit", "CustomRead", "Bash"):
        payload = dict(cwd=str(project), session_id="parent", tool_name=tool, tool_input={})
        assert "POLICY-001" in str(guard.pretool_decision(payload))
    for tool in ("Grep", "Glob"):
        payload = dict(cwd=str(project), session_id="parent", tool_name=tool,
                       tool_input={"pattern": "../example"})
        assert "no-root" in str(guard.pretool_decision(payload))
    assert "POLICY-001" in str(event(project, "Bash", "exporter"))


def test_codex_review_requires_one_dispatch(project, monkeypatch):
    from meta_flow import runtime_r5

    folder = project / "frontend"
    env = {}
    monkeypatch.setenv("CODEX_THREAD_ID", "independent")
    with agent_dispatch.review_ticket(project, folder, "parent", env):
        monkeypatch.setenv(agent_dispatch.REVIEW_TICKET, env[agent_dispatch.REVIEW_TICKET])
        assert not agent_dispatch.consume_review_ticket(project, folder, "parent")
        start_session(folder, session_id="independent")
        binding = runtime_r5.resolve_binding(runtime_r5.resolve_paths(folder))
        assert binding.role == binding.actor_id == "reviewer"
        assert binding.host == "codex"
        start_session(folder, session_id="another")
        assert "agent_type" not in roles.read_anchor(folder, "another")
    assert not list((project / roles.ANCHOR_DIR).glob("review-*"))


def test_codex_hook_session_is_scoped_to_verified_event(project, monkeypatch):
    from meta_flow import runtime_r5

    folder = project / "frontend"
    start_session(folder, session_id="child")
    payload = dict(cwd=str(folder), session_id="child", tool_name="Bash",
                   tool_input={"command": "pwd"})

    def verify(payload, *, anchor):
        binding = runtime_r5.resolve_binding(runtime_r5.resolve_paths(folder))
        assert binding.session_id == anchor["session_id"] == "child"
        assert binding.host == "codex"

    monkeypatch.setattr(guard, "pretool_decision", verify)
    assert not roles.current_session_id()
    assert codex.pretool(payload) is None
    assert not roles.current_session_id()
    assert codex.pretool(dict(payload, session_id="unknown"))
    assert not roles.current_session_id()


def test_codex_patch_logs_each_path_without_content(project):
    from meta_flow import policy

    (project / policy.CONFIG).write_text("""logging: true
deny:
  - {id: no-private, subject: '*', operation: file.write, object: private/**}
""")
    command = "*** Begin Patch\n*** Update File: demo-contract/bugs/a.md\n*** Move to: private/b\n*** End Patch"
    payload = dict(cwd=str(project), session_id="parent", tool_name="apply_patch",
                   tool_input={"command": command})
    assert codex.pretool(payload)
    assert [json.loads(line) for line in (project / policy.LOG).read_text().splitlines()] == [
        dict(operation="apply_patch", object="demo-contract/bugs/a.md", result="allow"),
        dict(operation="apply_patch", object="private/b", result="deny"),
    ]

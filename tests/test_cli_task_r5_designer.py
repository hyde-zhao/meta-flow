"""Authorizations exercised through separate temporary SessionStart bindings."""

import json
import subprocess
from datetime import UTC, datetime, timedelta

import pytest
import yaml
from host_session import start_session
from test_cli_r5_rework import (
    _anchor_file,
    _args,
    _fail,
    _make_workspace,
    _ok,
    _stage_evidence,
    _write_anchor,
    _write_yaml,
)

from meta_flow.authority import local_control
from meta_flow.authority.models import sha256_hex


def independent_signer(tmp_path, monkeypatch):
    """Only the isolated issuer uses the private key. Runtime gets fixed public trust."""
    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    monkeypatch.setattr(local_control, "ROOT", control)
    monkeypatch.setattr(local_control, "ADMIN_UID", control.stat().st_uid)
    key = tmp_path / "offline-user"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], check=True)
    (control / "allowed_signers").write_text("mf-user " + key.with_suffix(".pub").read_text())
    (control / "allowed_signers").chmod(0o600)

    def issue(path, purpose="cutover", *, foreign=False):
        private = key
        if foreign:
            private = tmp_path / "executor"
            subprocess.run(
                ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", private], check=True
            )
        sig = subprocess.run(
            ["ssh-keygen", "-Y", "sign", "-f", private, "-n", "mf-r5-" + purpose],
            input=path.read_bytes(),
            capture_output=True,
            check=True,
        )
        path.with_suffix(".json.sig").write_bytes(sig.stdout)
        path.chmod(0o600)
        path.with_suffix(".json.sig").chmod(0o600)

    return issue


def dispatch(ws, sid, actor, issue, monkeypatch, capsys):
    path = _anchor_file(ws.root, sid)
    raw = yaml.safe_load(path.read_text())
    raw.pop("actor_id", None)
    _write_yaml(path, raw)
    before = path.read_bytes()
    ws.use(monkeypatch, sid)
    request = _ok(
        capsys, ["r5", "state", "session-request", "--project-dir", raw["root"], "--json"]
    )
    assert request["request"]["anchorSha256"] == sha256_hex(before)
    assert path.read_bytes() == before
    directory = local_control.ROOT / sha256_hex(ws.project_id)
    directory.mkdir(mode=0o700, exist_ok=True)
    order = directory / ("session-" + sha256_hex(sid) + ".json")
    if actor:
        now = datetime.now(UTC)
        order.write_text(
            json.dumps(
                {
                    **request["request"],
                    "actor_id": actor,
                    "issued": now.isoformat(),
                    "expires": (now + timedelta(hours=1)).isoformat(),
                }
            )
        )
        issue(order, "session")
    return order


def test_independence_includes_earlier_rounds():
    import pytest

    from meta_flow.task_flow.errors import TaskFlowError
    from meta_flow.task_flow.models import Actor, SubmissionRecord, TaskState
    from meta_flow.task_flow.resolve import validate_reviewer_independence

    first = SubmissionRecord("a", "P", "T", "S1", 0, "first", session_id="old")
    latest = SubmissionRecord("b", "P", "T", "S1", 1, "next", session_id="new")
    task = TaskState("P", "T", submissions=[first, latest], current_round=1)
    for name, session in (("first", "different"), ("another", "old")):
        with pytest.raises(TaskFlowError, match="review"):
            validate_reviewer_independence(Actor("P", name, session_id=session), task, latest)


def test_protected_dispatch(tmp_path, monkeypatch, capsys):
    ws = _make_workspace(tmp_path, "old-host")
    issue = independent_signer(tmp_path, monkeypatch)
    sid = "legacy-worker"
    path = ws.worker_anchor(sid)
    raw = yaml.safe_load(path.read_text())
    raw.pop("actor_id")
    _write_yaml(path, raw)
    ws.use(monkeypatch, sid)
    cmd = _args(ws, ws.store_root, "worker", "r5", "state", "info")
    def reason():
        return _fail(capsys, cmd, rule="anchor_actor")[1]["error"]["details"]["reason"]

    assert _ok(capsys, cmd)["session"]["actorId"] == "worker"
    assert _ok(capsys, _args(ws, ws.store_root, "worker", "r5", "task", "list"))["tasks"] == []
    _fail(capsys, [*cmd, "--owner", "named"], rule="anchor_actor")
    folder = local_control.ROOT / sha256_hex(ws.project_id)
    folder.mkdir(mode=0o700, parents=True)
    order = folder / ("session-" + sha256_hex(sid) + ".json")
    assignment = {
        **raw,
        "host": "claude-code",
        "actor_id": "named",
        "issued": datetime.now(UTC).isoformat(),
        "expires": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    }
    order.write_text(json.dumps(assignment))
    _fail(capsys, cmd, rule="anchor_actor")
    order = dispatch(ws, sid, "named", issue, monkeypatch, capsys)
    assignment = json.loads(order.read_text())
    issue(order, "session", foreign=True)
    assert reason() == "invalid_signature"
    issue(order)
    _fail(capsys, cmd, rule="anchor_actor")
    issue(order, "session")
    assert _ok(capsys, cmd)["session"]["actorId"] == "named"
    _fail(capsys, [*cmd, "--owner", "other"], rule="anchor_actor")
    order.write_text(json.dumps({**assignment, "role": "designer"}))
    issue(order, "session")
    assert reason() == "assignment_mismatch"
    order.write_text(json.dumps({**assignment, "expires": assignment["issued"]}))
    issue(order, "session")
    assert reason() == "assignment_time"
    order.write_text(json.dumps(assignment))
    issue(order, "session")
    path.write_bytes(path.read_bytes() + b"\n")
    _fail(capsys, cmd, rule="anchor_actor")


@pytest.mark.parametrize("anonymous", [False, True])
def test_designer_chain(tmp_path, monkeypatch, capsys, anonymous):
    ws = _make_workspace(tmp_path, "designer-chain")
    design = ws.root / "design"
    _write_yaml(
        design / ".meta-flow" / "install.yaml",
        {
            "role": "designer",
            "project_id": ws.project_id,
            "project_kind": "production",
            "install_scope": "subproject",
            "delivery": "demo",
            "workspace_root": str(ws.root),
            "contract_dir": str(ws.contract),
        },
    )
    for sid, actor in (
        ("design-one", "author"),
        ("design-two", "author"),
        ("design-other", "other"),
        ("design-missing", ""),
    ):
        _write_anchor(
            ws.root,
            role="designer",
            root_path=design,
            contract=ws.contract,
            project_id=ws.project_id,
            sid=sid,
            actor=actor,
            install_scope="subproject",
        )
    for sid, actor in (("self-review", "author"), ("unbound", ""), ("review", "reviewer-a")):
        _write_anchor(
            ws.root,
            role="worker",
            root_path=ws.project,
            contract=ws.contract,
            project_id=ws.project_id,
            sid=sid,
            actor=actor,
            install_scope="subproject",
        )

    if anonymous:
        issue = independent_signer(tmp_path, monkeypatch)
        use = ws.use

        def codex_use(patch, sid):
            use(patch, sid)
            patch.delenv("CLAUDE_CODE_SESSION_ID")
            patch.setenv("CODEX_THREAD_ID", sid)

        monkeypatch.setattr(ws, "use", codex_use)
        for sid in (
            "sess-worker",
            "sess-manager",
            "design-one",
            "design-two",
            "design-other",
            "design-missing",
            "self-review",
            "unbound",
            "review",
        ):
            actor = yaml.safe_load(_anchor_file(ws.root, sid).read_text())["actor_id"]
            dispatch(ws, sid, actor, issue, monkeypatch, capsys)

    def call(sid, owner, *args, deny=False):
        ws.use(monkeypatch, sid)
        root = (
            design
            if sid.startswith("design-")
            else ws.contract
            if sid == "sess-manager"
            else ws.project
        )
        argv = [
            "r5",
            *args,
            "--owner",
            owner,
            "--project-dir",
            str(root),
            "--store-root",
            str(ws.store_root),
            "--json",
        ]
        return _fail(capsys, argv)[1]["error"] if deny else _ok(capsys, argv)

    def task(*args, sid="design-one", owner="author", deny=False):
        return call(sid, owner, "task", *args, deny=deny)

    def manager(*args, deny=False):
        return task(*args, sid="sess-manager", owner="manager-1", deny=deny)

    call("sess-worker", "worker-1", "state", "init")
    ev = _stage_evidence(capsys, ws, ws.store_root)
    manager(
        "create",
        "--task-id",
        "X",
        "--title",
        "bad review",
        "--owner-role",
        "designer",
        "--review-mode",
        "manager",
        deny=True,
    )
    manager(
        "create",
        "--task-id",
        "D",
        "--title",
        "design",
        "--owner-role",
        "designer",
        "--task-owner",
        "author",
        "--allowed-path",
        "docs/**",
        "--review-stage",
        "S2",
    )
    manager("create", "--task-id", "W", "--title", "worker", "--allowed-path", "src/**")
    task("start", "W", deny=True)
    if anonymous:

        def worker(*args, deny=False):
            return task(*args, sid="sess-worker", owner="worker-1", deny=deny)

        assert worker("preflight", "W")["preflight"]["actionable"]
        worker("start", "W")
        assert worker("preflight", "W")["preflight"]["writeAuthorized"]
        order = (
            local_control.ROOT
            / sha256_hex(ws.project_id)
            / ("session-" + sha256_hex("sess-worker") + ".json")
        )
        signature = order.with_suffix(".json.sig")
        saved = signature.read_bytes()
        before = manager("show", "W")["task"]
        signature.unlink()
        worker("heartbeat", "W", deny=True)
        worker("submit", "W", "--evidence", ev, deny=True)
        assert manager("show", "W")["task"] == before
        signature.write_bytes(saved)
        signature.chmod(0o600)
        worker("heartbeat", "W")
        worker("submit", "W", "--evidence", ev)
    task("start", "D", sid="sess-worker", owner="worker-1", deny=True)
    task("start", "D", sid="design-missing", deny=True)
    task("start", "D", owner="other", deny=True)
    wrong = task("preflight", "D", sid="sess-worker", owner="worker-1")["preflight"]
    assert wrong["ready"] and not wrong["actionable"] and not wrong["writeAuthorized"]
    ready = task("preflight", "D")["preflight"]
    assert ready["ready"] and ready["actionable"] and not ready["writeAuthorized"]
    lease = task("start", "D")["lease"]
    assert task("preflight", "D")["preflight"]["writeAuthorized"]
    assert not task("preflight", "D", sid="design-two")["preflight"]["writeAuthorized"]
    task("start", "D", sid="design-two", deny=True)
    task("heartbeat", "D", sid="design-two", deny=True)
    task("heartbeat", "D")
    submit = ("submit", "D", "--evidence", ev)
    task(*submit, sid="design-two", deny=True)
    task(*submit, "--file", "../other", deny=True)
    (design / "wrong.txt").write_text("must stay outside scope")
    task(*submit, "--file", "wrong.txt", "--round-registration", "wrong.txt", deny=True)
    task("submit", "D", "--evidence", "unknown", deny=True)
    first = task(*submit)
    withdraw = (
        "withdraw",
        first["task"]["submissions"][-1]["submission_id"],
        "--expected-rev",
        str(first["task"]["rev"]),
    )
    task(*withdraw, sid="design-two", deny=True)
    task(*withdraw)
    task(*submit, "--lease-id", lease["lease_id"], deny=True)
    current = task(*submit, "--request-id", "resubmitted")["task"]
    version = ("assign-version", "D", "--target-version", "1.5.2", "--reason", "plan",
               "--expected-rev", str(current["rev"]))
    task(*version, sid="review", owner="reviewer-a", deny=True)
    annotated = manager(*version)["task"]
    assert annotated == dict(current, rev=current["rev"] + 1, target_version="1.5.2")
    manager(*version, deny=True)
    manager(*version[:-1], str(annotated["rev"]), deny=True)
    current = annotated
    from meta_flow.cli_task_r5 import dispatch_prompt
    prompt = dispatch_prompt(current)
    assert "NEEDS_REWORK" in prompt and "preflight" not in prompt
    opinion = ("resolve", "D", "--result", "NEEDS_REWORK", "--stage", "S2",
               "--revision", str(current["rev"]), "--basis", "missing comparison",
               "--verdict", "NEEDS_REWORK")
    task(*opinion, sid="self-review", deny=True)
    task(*opinion, "--new-session-id", "design-two", sid="review", owner="reviewer-a", deny=True)
    reviewed = task(*opinion, sid="review", owner="reviewer-a")
    assert reviewed["receipt"]["status"] == "review_needs_rework"
    pending = reviewed["task"]
    assert pending["current_lease"] is None and pending["current_round"] == 0
    assert pending["next_action"] == "manager-rework" and pending["owner_role"] == "manager"
    assert pending["stages"][-1]["verdict"] == "NEEDS_REWORK"
    assert pending["submissions"][-1]["review_claimed_session"] == "review"
    task(*opinion, sid="review", owner="reviewer-a", deny=True)
    manager("resolve", "D", "--result", "accept", "--basis", "not yet", deny=True)
    task("resolve", "D", "--result", "rework", "--basis", "change", "--new-session-id",
         "design-two", sid="review", owner="reviewer-a", deny=True)
    rework = ("resolve", "D", "--result", "rework", "--basis", "correct scope", "--new-session-id")
    manager(*rework, "sess-worker", deny=True)
    manager(*rework, "design-one", deny=True)
    manager(*rework, "design-missing", deny=True)
    manager(*rework, "design-other", deny=True)
    assert manager(*rework, "design-two")["receipt"]["lease"]["round"] == 1
    task("heartbeat", "D", deny=True)
    task("heartbeat", "D", sid="design-two")
    task(*submit, sid="design-two", deny=False)
    task("start", "D", sid="review", owner="reviewer-a", deny=True)
    review = ("resolve", "D", "--result", "review_pass", "--basis", "checked", "--verdict", "PASS")
    task(*review, sid="design-two", deny=True)
    before = manager("show", "D")["task"]
    task(*review, sid="self-review", deny=True)
    task(*review, sid="self-review", owner="reviewer-a", deny=True)
    task(*review, sid="unbound", owner="reviewer-a", deny=True)
    manager("resolve", "D", "--result", "accept", "--basis", "early", deny=True)
    assert manager("show", "D")["task"] == before
    task(*review, sid="review", owner="reviewer-a")
    assert manager("resolve", "D", "--result", "accept", "--basis", "reviewed")["receipt"]["closed"]


@pytest.mark.parametrize("host", ["CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"])
@pytest.mark.parametrize("legacy_card", [False, True])
def test_role_only_dispatch(tmp_path, monkeypatch, capsys, host, legacy_card):
    from test_cli_r5_rework import Workspace
    from test_widp import _create_accepted_dp, _env, _sp, _to_p3

    from meta_flow import cli, req, roadmap

    root, contract = _env(tmp_path, monkeypatch, "R5", "1.5.0")
    _to_p3(root, contract, "R5", dp_factory=lambda r, c: _create_accepted_dp(r, c, "R5", [_sp()]))
    assert roadmap.phase_exit(root, approved_by="user")["next"] == "P4"
    assert roadmap.phase_enter(root, "P4")["phase"] == "P4"

    ws = Workspace(tmp_path, root, root / "project", contract, tmp_path / "home",
                   tmp_path / "private", "demo")
    _write_yaml(ws.project / ".meta-flow/install.yaml", {
        "project_id": ws.project_id, "project_kind": "production", "role": "worker",
        "workspace_root": str(root), "contract_dir": str(contract),
        "install_scope": "subproject", "delivery": "demo",
    })
    ws.worker_anchor("sess-worker")
    ws.use(monkeypatch, "sess-worker")
    evidence = _stage_evidence(capsys, ws, ws.store_root)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    roots = {"manager": ws.contract, "worker": ws.project,
             "designer": ws.root / "design", "maintainer": ws.root / ".meta-flow/maintainer"}
    for role in ("designer", "maintainer"):
        _write_yaml(roots[role] / ".meta-flow/install.yaml", {
            "project_id": ws.project_id, "project_kind": "production", "role": role,
            "workspace_root": str(ws.root), "contract_dir": str(ws.contract),
            "install_scope": "subproject" if role == "designer" else "maintainer-standalone",
        })
    requirements = contract / req.REQ_PATH
    data = yaml.safe_load(requirements.read_text())
    data["requirements"].append({"id": "REQ-0040", "title": "permissions"})
    _write_yaml(requirements, data)

    def run(*args):
        return _ok(capsys, ["r5", *args, "--store-root", str(ws.store_root), "--json"])

    for role, root in roots.items():
        monkeypatch.chdir(root)
        sid = "fresh-" + role
        monkeypatch.setenv(host, sid)
        start_session(root, session_id=sid)
        assert run("task", "list")["tasks"] == []
        assert run("state", "info")["session"]["actorId"] == role
        assert run("view", "summary")["ok"]
        assert run("task", "records")["records"] == []
        assert _ok(capsys, ["req", "show", "REQ-0040", "--json"])["id"] == "REQ-0040"
        if role in ("designer", "worker"):
            assert "REQ-0040" in _ok(capsys, ["req", "trace", "REQ-0040", "--json"])
            assert cli.main(["req", "trace"]) == 3
            assert cli.main(["req", "update", "REQ-0040", "--title", "wrong"]) == 3
            assert cli.main(["req", "show", "REQ-0040", "--project-dir",
                             str(_make_workspace(tmp_path, "other", role).contract)]) == 3

    monkeypatch.chdir(ws.contract)
    monkeypatch.setenv(host, "fresh-manager")
    if legacy_card:
        # Reproduce the 1.5.1 registration path, with real persistence and receipts.
        monkeypatch.setattr("meta_flow.cli_task_r5._prepare_card_home", lambda runtime: None)
    run("task", "create", "--task-id", "D", "--title", "design", "--owner-role",
        "designer", "--allowed-path", "docs/**")
    assert run("task", "preflight", "D")["preflight"]["ready"]
    if not legacy_card:
        monkeypatch.setattr("meta_flow.runtime_r5.default_store_root", lambda: ws.store_root)
        cards = _ok(capsys, ["task", "list", "--json"])
        assert any(c["id"] == "D" and c["kind"] == "R5" for c in cards)
        assert cli.main(["task", "prompt", "D"]) == 0
        prompt = capsys.readouterr().out
        assert "next_owner=designer" in prompt and "preflight D" in prompt
    if legacy_card:
        assert run("state", "inspect-first")["candidate"]["source"]["taskId"] == "D"
        monkeypatch.chdir(roots["worker"])
        monkeypatch.setenv(host, "fresh-worker")
        for command in (["state", "init"], ["task", "start", "D"]):
            _fail(capsys, ["r5", *command, "--store-root", str(ws.store_root), "--json"])
        assert run("state", "info")["authority"]["state"] == "uninitialized"
    monkeypatch.chdir(roots["designer"])
    monkeypatch.setenv(host, "fresh-designer")
    preflight = run("task", "preflight", "D")["preflight"]
    assert preflight["actionable"] and not preflight["writeAuthorized"]
    assert run("state", "info")["authority"]["state"] == ("uninitialized" if legacy_card else "active")
    run("task", "start", "D")
    assert run("task", "preflight", "D")["preflight"]["writeAuthorized"]
    document = roots["designer"] / "docs/design.md"
    document.parent.mkdir(exist_ok=True)
    document.write_text("Design")
    submitted = run("task", "submit", "D", "--evidence", evidence,
                    "--file", "docs/design.md:added", "--round-registration", "docs/design.md")
    assert submitted["task"]["stage"] == "S2"


def test_contract_design_lease(tmp_path, monkeypatch, capsys):
    from meta_flow.guard import pretool_decision

    ws = _make_workspace(tmp_path, "design-write")
    store = ws.home / ".meta-flow"
    ws.use(monkeypatch, "sess-worker")
    evidence = _stage_evidence(capsys, ws, store)
    ws.use(monkeypatch, "sess-manager")
    file = "contract/roadmap/R5/phases/P4/design/plan.md"
    _ok(capsys, _args(ws, store, "manager", "r5", "task", "create", "--task-id", "D",
                      "--title", "design", "--owner-role", "designer", "--allowed-path", file))
    _write_yaml(ws.contract / ".meta-flow/install.yaml", {
        "role": "designer", "project_id": ws.project_id, "project_kind": "production",
        "install_scope": "contract", "workspace_root": str(ws.root), "contract_dir": str(ws.contract),
    })
    sid = "design-contract"
    _write_anchor(ws.root, role="designer", root_path=ws.contract, contract=ws.contract,
                  project_id=ws.project_id, sid=sid, actor="designer", install_scope="contract")
    ws.use(monkeypatch, sid)
    monkeypatch.chdir(ws.contract)

    def run(action, *args):
        return _ok(capsys, ["r5", "task", action, "D", *args, "--json"])

    def check(target, tool):
        data = {"command": f"echo test > {target}"} if tool == "Bash" else {"file_path": str(target)}
        return pretool_decision({"tool_name": tool, "tool_input": data,
                                 "cwd": str(ws.contract), "session_id": sid})

    path = ws.root / file
    assert check(path, "Write")
    run("start")
    for tool in ("Write", "Bash"):
        assert check(path, tool) is None
        assert check(path.with_name("other.md"), tool)
    path.parent.mkdir(parents=True)
    path.write_text("design")
    submitted = run("submit", "--evidence", evidence, "--file", file + ":added",
                    "--round-registration", file)
    assert submitted["task"]["stage"] == "S2"
    assert check(path, "Write")
    record = submitted["task"]["submissions"][-1]
    res = _ok(capsys, ["r5", "task", "withdraw", record["submission_id"],
                      "--expected-rev", str(submitted["task"]["rev"]), "--json"])
    assert res["receipt"]["lease"]["fence"] > record["lease_fence"]
    assert check(path, "Write") is None
    path.write_text("Revised design")
    second = run("submit", "--evidence", evidence, "--file", file + ":added",
                 "--round-registration", file)
    assert second["task"]["submissions"][-1]["submission_id"] != record["submission_id"]
    assert check(path, "Write")


def test_worker_hook_follows_r5_lease(tmp_path, monkeypatch, capsys):
    from meta_flow.guard import pretool_decision

    ws = _make_workspace(tmp_path, "worker-write")
    store = ws.home / ".meta-flow"
    _write_yaml(ws.project / "delivery.yaml", {"id": "demo"})
    ws.use(monkeypatch, "sess-worker")
    evidence = _stage_evidence(capsys, ws, store)
    ws.use(monkeypatch, "sess-manager")
    _ok(capsys, _args(ws, store, "manager", "r5", "task", "create", "--task-id", "W",
                      "--title", "worker", "--allowed-path", "src/**"))
    ws.use(monkeypatch, "sess-worker")
    monkeypatch.chdir(ws.project)

    def check(tool, name="src/example.py", sid="sess-worker"):
        data = {"file_path": str(ws.project / name)}
        if tool == "Bash":
            data = {"command": f"echo test > {name}"}
        return pretool_decision({"tool_name": tool, "tool_input": data,
                                 "cwd": str(ws.project), "session_id": sid})

    assert check("Edit")
    _ok(capsys, ["r5", "task", "start", "W", "--json"])
    ws.worker_anchor("another")
    for tool in ("Read", "Edit", "Bash"):
        assert check(tool) is None
        assert check(tool, "other/example.py")
        assert check(tool, sid="another")
    _ok(capsys, ["r5", "task", "submit", "W", "--evidence", evidence, "--json"])
    assert check("Edit")
    assert check("Bash")

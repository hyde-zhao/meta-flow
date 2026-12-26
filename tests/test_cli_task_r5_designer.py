"""Authorizations exercised through separate temporary SessionStart bindings."""

import json
import subprocess
from datetime import UTC, datetime, timedelta

import pytest
import yaml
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
    directory.mkdir(exist_ok=True)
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

    assert reason() == "missing_assignment"
    _fail(capsys, _args(ws, ws.store_root, "worker", "r5", "task", "list"), rule="anchor_actor")
    _fail(capsys, [*cmd, "--owner", "named"], rule="anchor_actor")
    folder = local_control.ROOT / sha256_hex(ws.project_id)
    folder.mkdir(parents=True)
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
    task(*submit, "--request-id", "resubmitted")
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

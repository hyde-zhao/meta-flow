"""Real TaskFlow store, sibling contract repo, independent host bindings."""

import hashlib

import pytest
from test_cli_r5_rework import _args, _make_workspace, _ok, _stage_evidence, _write_yaml

from meta_flow import guard

CARD = "R5-P4-T003"
OUTPUT = "contract/roadmap/R5/phases/P4/RELEASE-1.5.1.md"
INPUT = OUTPUT.replace("RELEASE-", "RELEASE-INPUT-")


@pytest.fixture
def layout(tmp_path, monkeypatch, capsys):
    ws = _make_workspace(tmp_path, "access-demo")
    ws.store_root = ws.home / ".meta-flow"
    _write_yaml(ws.project / "delivery.yaml", {"id": "demo"})
    (ws.root / OUTPUT).parent.mkdir(parents=True)
    (ws.root / INPUT).write_text("input")
    monkeypatch.chdir(ws.project)

    def call(role, *args):
        ws.use(monkeypatch, "sess-" + role)
        return _ok(capsys, _args(ws, ws.store_root, role, "r5", "task", *args))

    def access(tool, obj):
        key = "command" if tool == "Bash" else "file_path"
        return guard.pretool_decision(
            dict(
                tool_name=tool,
                session_id="sess-worker",
                cwd=str(ws.project),
                tool_input={key: str(obj)},
            )
        )

    return ws, call, access


def test_contract_worker(layout, capsys):
    ws, call, access = layout
    call(
        "manager",
        "create",
        "--task-id",
        CARD,
        "--title",
        "release",
        "--allowed-path",
        OUTPUT,
        "--review-stage",
        "S2",
    )
    call("worker", "start", CARD)
    file = ws.root / OUTPUT
    assert not access("Bash", f"stat {file}")
    assert not access("Bash", f"cat ../{OUTPUT}")
    assert not access("Bash", f"echo hello > ../{OUTPUT}")
    assert not access("Write", file)
    assert access("Read", ws.root / INPUT)
    assert access("Write", ws.root / INPUT)
    assert access("Bash", f"ls {file.parent}")
    assert access("Write", ws.project / OUTPUT)
    file.write_text("hello")
    evidence = _stage_evidence(capsys, ws, ws.store_root)

    def submit():
        return call(
            "worker",
            "submit",
            CARD,
            "--file",
            OUTPUT + ":added",
            "--round-registration",
            OUTPUT,
            "--evidence",
            evidence,
        )["task"]

    task = submit()
    record = task["submissions"][-1]
    assert record["files"][0]["digest"] == "sha256:" + hashlib.sha256(b"hello").hexdigest()
    assert access("Edit", file)
    restored = call(
        "worker", "withdraw", record["submission_id"], "--expected-rev", str(task["rev"])
    )
    assert restored["receipt"]["lease"]["fence"] > record["lease_fence"]
    assert not access("Edit", file)
    file.write_text("corrected")
    assert submit()["submissions"][-1]["submission_id"] != record["submission_id"]
    assert access("Edit", file)


@pytest.mark.parametrize("host,skills", [("codex", ".agents"), ("claude-code", ".claude")])
def test_configure_inputs_and_review(layout, capsys, monkeypatch, host, skills):
    import yaml
    from test_cli_r5_rework import _anchor_file, _fail, _run

    from meta_flow.req import trace_requirement

    ws, call, access = layout
    skill = f"contract/{skills}/skills/design-option-compare/SKILL.md"
    (ws.root / skill).parent.mkdir(parents=True)
    (ws.root / skill).write_text("design method")
    sibling = skill.replace("design-option-compare", "requirement-mapping")
    (ws.root / sibling).parent.mkdir(parents=True)
    (ws.root / sibling).write_text("other skill")
    private = f"contract/{skills}/settings.json"
    (ws.root / private).write_text("{}")
    call(
        "manager",
        "create",
        "--task-id",
        CARD,
        "--title",
        "REQ-0040 text only",
        "--allowed-path",
        OUTPUT,
        "--review-stage",
        "S2",
    )
    assert not trace_requirement(ws.contract, "REQ-0040")["tasks"]
    updated = call(
        "manager",
        "configure",
        CARD,
        "--expected-rev",
        "0",
        "--path-base",
        "workspace",
        "--read-path",
        INPUT,
        "--review-read-path",
        INPUT,
        "--review-read-path",
        skill,
        "--review-read-path",
        f"contract/{skills}/skills/*/SKILL.md",
        "--review-read-path",
        private,
        "--requirement",
        "REQ-0040",
        "--release-version",
        "1.5.1",
    )
    assert updated["task"]["rev"] == 1
    assert trace_requirement(ws.contract, "REQ-0040", roadmap="R5")["tasks"][0]["id"] == CARD
    assert not trace_requirement(ws.contract, "REQ-0040", roadmap="R4")["tasks"]
    ws.use(monkeypatch, "sess-worker")
    for action in [["prompt", CARD], ["show", CARD, "--packet"]]:
        code, out, err = _run(capsys, ["task", *action, "--project-dir", str(ws.project)])
        assert code == 0 and INPUT in out, (out, err)
    assert access("Read", ws.root / INPUT)
    call("worker", "start", CARD)
    assert not access("Read", ws.root / INPUT)
    assert access("Edit", ws.root / INPUT)
    assert not access("Write", ws.root / OUTPUT)
    ws.use(monkeypatch, "sess-manager")
    _fail(
        capsys,
        _args(
            ws,
            ws.store_root,
            "manager",
            "r5",
            "task",
            "configure",
            CARD,
            "--expected-rev",
            "1",
            "--read-path",
            "other",
        ),
        rule="maintenance_state",
    )
    ws.use(monkeypatch, "sess-worker")
    (ws.root / OUTPUT).write_text("doc")
    stage = _ok(
        capsys,
        _args(
            ws,
            ws.store_root,
            "worker",
            "r5",
            "evidence",
            "stage",
            OUTPUT,
            "--task-id",
            CARD,
            "--candidate",
            CARD,
            "--media",
            "text/plain",
        ),
    )
    assert stage["digest"] == "sha256:" + hashlib.sha256(b"doc").hexdigest()
    _ok(
        capsys,
        _args(
            ws,
            ws.store_root,
            "worker",
            "r5",
            "evidence",
            "attach",
            stage["uploadId"],
            "--object-version",
            "v1",
            "--expected-rev",
            "0",
        ),
    )
    evidence = "e1"
    call(
        "worker",
        "submit",
        CARD,
        "--file",
        OUTPUT + ":added",
        "--round-registration",
        OUTPUT,
        "--evidence",
        evidence,
    )
    ws.worker_anchor("review")
    path = _anchor_file(ws.root, "review")
    _write_yaml(
        path,
        {
            **yaml.safe_load(path.read_text()),
            "agent_type": "reviewer",
            "host": host,
            "actor_id": "independent",
        },
    )
    ws.use(monkeypatch, "review")
    if host == "codex":
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
        monkeypatch.setenv("CODEX_THREAD_ID", "review")

    def check(tool, target):
        return guard.pretool_decision(
            dict(
                tool_name=tool,
                session_id="review",
                cwd=str(ws.project),
                tool_input={"command" if tool == "Bash" else "file_path": str(target)},
            )
        )

    def expand(name, *options):
        return _run(capsys, [
            "context", "expand", name.removeprefix("contract/"),
            "--reason", "packet_missing", *options,
        ])

    for name, content in [(OUTPUT, "doc"), (INPUT, "input"), (skill, "design method")]:
        target = ws.root / name
        assert not check("Read", target)
        assert check("Write", target)
        code, out, err = expand(name)
        assert code == 0 and out.endswith(content + "\n"), (out, err)
    batch = f"wc -l ../{OUTPUT} ../{INPUT} ../{skill}"
    assert not check("Bash", batch)
    assert check("Bash", batch + f" ../{sibling}")
    for denied in (sibling, private):
        assert check("Read", ws.root / denied)
        assert expand(denied)[0] != 0
    (ws.root / skill).rename(ws.root / (skill + ".bak"))
    (ws.root / skill).symlink_to(ws.root / sibling)
    assert check("Read", ws.root / skill)
    assert expand(skill)[0] != 0
    assert expand(sibling, "--actor", "manager")[0] != 0
    assert expand(INPUT, "--max-bytes", "2")[1].endswith("in\n")
    policy = ws.root / ".meta-flow/policy.yaml"
    _write_yaml(policy, {"deny": [
        dict(id="blocked", subject="reviewer", operation="file.read", object=INPUT),
    ]})
    assert check("Read", ws.root / INPUT)
    assert expand(INPUT)[0] != 0
    policy.unlink()
    assert check("Read", ws.root / OUTPUT.replace("1.5.1", "1.5.2"))
    review = _args(
        ws,
        ws.store_root,
        "worker",
        "r5",
        "task",
        "resolve",
        CARD,
        "--result",
        "PASS",
        "--verdict",
        "PASS",
        "--basis",
        "checked",
    )
    (ws.root / OUTPUT).write_text("drift")
    assert check("Read", ws.root / OUTPUT)
    assert expand(OUTPUT)[0] != 0
    _fail(capsys, review, rule="submission_digest")
    (ws.root / OUTPUT).write_text("doc")
    assert _ok(capsys, review)["task"]["stages"][-1]["verdict"] == "PASS"
    assert expand(INPUT)[0] != 0
    assert not call("manager", "resolve", CARD, "--result", "accept", "--basis", "reviewed")[
        "task"
    ]["open"]
    from meta_flow.verify import _release_task_error

    assert _release_task_error(ws.contract, "R5", CARD, "1.5.1") is None


def maintainer(ws, capsys, monkeypatch):
    from test_cli_r5_rework import _fail, _write_anchor

    folder = ws.root / ".meta-flow/maintainer"
    _write_yaml(
        folder / ".meta-flow/install.yaml",
        dict(
            project_id=ws.project_id,
            role="maintainer",
            project_kind="production",
            install_scope="maintainer-standalone",
            workspace_root=str(ws.root),
            contract_dir=str(ws.contract),
        ),
    )
    _write_anchor(
        ws.root,
        role="maintainer",
        root_path=folder,
        contract=ws.contract,
        project_id=ws.project_id,
        sid="mt",
        install_scope="maintainer-standalone",
    )

    def run(*args, fail=None):
        ws.use(monkeypatch, "mt")
        argv = ["r5", "task", *args, "--project-dir", str(folder), "--json"]
        if fail:
            return _fail(capsys, argv, rule=fail)[1]["error"]
        return _ok(capsys, argv)

    return run


def test_maintenance_askuser(layout, capsys, monkeypatch):
    ws, call, access = layout
    run = maintainer(ws, capsys, monkeypatch)
    run("create", "--task-id", CARD, "--title", "release", "--allowed-path", OUTPUT)
    lease = call("worker", "start", CARD)["lease"]
    cmd = [
        "intervene",
        CARD,
        "--operation",
        "release",
        "--expected-rev",
        "0",
        "--reason",
        "stalled",
    ]
    ask = run(*cmd, fail="ask_user_required")
    assert ask["details"]["lease"] == lease["lease_id"]
    token = ask["details"]["confirm"]
    run(*cmd, "--confirm", token, "--user-response", "拒绝", fail="ask_user_required")
    run(*cmd, "--confirm", "stale", "--user-response", "同意", fail="ask_user_required")
    assert run("show", CARD)["activeLease"]["lease_id"] == lease["lease_id"]
    result = run(*cmd, "--confirm", token, "--user-response", "同意")
    assert result["receipt"]["detail"]["actor_role"] == "maintainer"
    assert not run("show", CARD)["activeLease"]
    run(*cmd, "--confirm", token, "--user-response", "同意", fail="expected_revision")
    ws.use(monkeypatch, "sess-worker")
    assert access("Edit", ws.root / OUTPUT)


def test_exception_is_not_a_pass(layout, capsys, monkeypatch):
    ws, call, access = layout
    run = maintainer(ws, capsys, monkeypatch)
    run(
        "create",
        "--task-id",
        CARD,
        "--title",
        "release",
        "--allowed-path",
        OUTPUT,
        "--review-stage",
        "S2",
    )
    call("worker", "start", CARD)
    (ws.root / OUTPUT).write_text("doc")
    evidence = _stage_evidence(capsys, ws, ws.store_root)
    call(
        "worker",
        "submit",
        CARD,
        "--file",
        OUTPUT + ":added",
        "--round-registration",
        OUTPUT,
        "--evidence",
        evidence,
    )

    def intervene(operation, rev):
        cmd = (
            "intervene",
            CARD,
            "--operation",
            operation,
            "--expected-rev",
            str(rev),
            "--reason",
            "test",
        )
        token = run(*cmd, fail="ask_user_required")["details"]["confirm"]
        return run(*cmd, "--confirm", token, "--user-response", "同意执行")["task"]

    task = intervene("recall", 1)
    assert task["submissions"][0]["withdrawn"] and task["stage"] == "S1"
    call("worker", "start", CARD)
    assert not access("Write", ws.root / OUTPUT)
    (ws.root / OUTPUT).write_text("new doc")
    call(
        "worker",
        "submit",
        CARD,
        "--file",
        OUTPUT + ":added",
        "--round-registration",
        OUTPUT,
        "--evidence",
        evidence,
    )
    task = intervene("waive-review", 3)
    assert task["stages"][-1]["verdict"] is None and task["review_waiver"]
    assert not run("resolve", CARD, "--result", "accept", "--basis", "user-waiver")["task"]["open"]
    reopened = intervene("reopen", 5)
    assert reopened["current_round"] == 1 and reopened["open"]
    taken = intervene("takeover", 6)
    assert taken["owner_role"] == "maintainer"
    assert run("start", CARD)["lease"]["owner_role"] == "maintainer"


def test_expired_claim_recovery(layout, capsys, monkeypatch):
    from datetime import timedelta

    from test_cli_r5_rework import _fail

    from meta_flow.authority.clock import SystemClock

    ws, call, access = layout
    run = maintainer(ws, capsys, monkeypatch)
    run("create", "--task-id", CARD, "--title", "release", "--allowed-path", OUTPUT)
    first = call("worker", "start", CARD)["lease"]
    assert run("show", CARD)["leaseState"]["status"] == "active"
    now = SystemClock().now()
    monkeypatch.setattr(SystemClock, "now", lambda self: now + timedelta(hours=1))
    report = run("show", CARD)
    assert not report["activeLease"] and report["leaseState"]["status"] == "expired"
    run(
        "configure",
        CARD,
        "--expected-rev",
        "0",
        "--requirement",
        "REQ-0040",
        fail="expired_lease_needs_reclaim",
    )
    pf = call("worker", "preflight", CARD)["preflight"]
    assert not pf["actionable"] and not pf["writeAuthorized"]
    assert pf["blocking_reasons"][0]["rule"] == "expired_lease_needs_reclaim"
    assert access("Write", ws.root / OUTPUT)
    _fail(capsys, _args(ws, ws.store_root, "worker", "r5", "task", "start", CARD))
    folder = ws.root / ".meta-flow/maintainer"

    def lease(*args, fail=False):
        ws.use(monkeypatch, "mt")
        argv = ["r5", "lease", *args, "--project-dir", str(folder), "--json"]
        return (_fail if fail else _ok)(capsys, argv)

    assert lease("list")["leases"][0]["status"] == "expired"
    args = [
        "reclaim",
        CARD,
        "--expected-rev",
        "0",
        "--isolation-evidence",
        "old host stopped",
        "--effects-evidence",
        "no delivery or external effects",
        "--lease-id",
    ]
    lease(*args, "wrong", fail=True)
    receipt = lease(*args, first["lease_id"])["receipt"]
    assert receipt["fence_after"] > first["fence"]
    assert lease("show", CARD)["leaseState"]["status"] == "reclaimed"
    lease(*args, first["lease_id"], fail=True)
    second = call("worker", "start", CARD)["lease"]
    assert second["fence"] > first["fence"] and second["lease_id"] != first["lease_id"]
    assert not access("Write", ws.root / OUTPUT)


def test_r5_release_binding(layout, capsys, monkeypatch):
    from meta_flow.verify import _release_task_error

    ws, call, _ = layout
    run = maintainer(ws, capsys, monkeypatch)
    run("create", "--task-id", CARD, "--title", "release", "--allowed-path", OUTPUT)
    run("configure", CARD, "--expected-rev", "0", "--release-version", "1.5.1")
    assert run("show", CARD)["task"]["release_version"] == "1.5.1"
    error = _release_task_error(ws.contract, "R5", CARD, "1.5.2")
    assert "1.5.1" in error and "1.5.2" in error
    assert _release_task_error(ws.contract, "R5", CARD, "1.5.1")
    run(
        "configure",
        CARD,
        "--expected-rev",
        "1",
        "--release-version",
        "1.5.2",
        fail="maintenance_state",
    )

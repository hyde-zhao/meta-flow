"""First local adoption uses isolated real registries and CLI host fixtures."""

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from multiprocessing import get_context
from pathlib import Path

import pytest
from host_session import start_session
from test_cli_r5_rework import (
    _args,
    _fail,
    _make_workspace,
    _ok,
    _stage_evidence,
    _write_anchor,
    _write_yaml,
)
from test_cli_task_r5_designer import dispatch, independent_signer

from meta_flow.authority import local_control
from meta_flow.authority.models import sha256_hex
from meta_flow.authority.registry import ProtectedRegistry, registry_db_path


@pytest.fixture
def legacy(tmp_path, monkeypatch, capsys, request):
    ws = _make_workspace(tmp_path, "first-local")
    issue = independent_signer(tmp_path, monkeypatch)
    projected = getattr(request, "param", "") == "136-projected"
    old = projected or getattr(request, "param", "") == "136"
    card = b"id: T\npipeline:\n  current_stage: P2\nowner_role: designer\n"
    if old:
        for name in ("manager", "worker"):
            dispatch(ws, "sess-" + name, name + "-1", issue, monkeypatch, capsys)
    ws.worker_anchor("other-worker")
    ws.manager_anchor("other-manager")

    def run(session, *command, deny=False, root=None):
        ws.use(monkeypatch, session)
        role = "manager" if "manager" in session else "worker"
        args = _args(ws, root or ws.store_root, role, "r5", *command)
        return _fail(capsys, args)[1]["error"] if deny else _ok(capsys, args)

    resume = (
        "task",
        "resume-open",
        "--work-id",
        "T",
        "--revision",
        sha256_hex(card) if old else "1",
        "--state",
        "pending",
        "--assignee",
        "designer" if old else "worker",
        "--content",
        "local",
        "--scope",
        "src/**",
        "--next-step",
        "execute",
    )
    before = run("sess-manager", "state", "info")
    resumed = run("sess-manager", *resume)
    assert resumed["receipt"]["action"] == "resumed_open"
    options = []
    if old:
        options = ["--owner-role", "designer", "--stage", "P2", "--review-stage", "P2-review"]
    if getattr(request, "param", "") == "designer":
        from meta_flow import cli_task_r5

        original = cli_task_r5.TaskState

        def old_card(**kwargs):
            kwargs.update(stages=kwargs["stages"][:1], review_mode="manager", review_required=False)
            return original(**kwargs)

        monkeypatch.setattr(cli_task_r5, "TaskState", old_card)
        options = ["--owner-role", "designer", "--task-owner", "author"]
    made = run(
        "sess-manager",
        "task",
        "create",
        "--task-id",
        "T",
        "--title",
        "original",
        "--allowed-path",
        "src/**",
        *options,
    )
    with sqlite3.connect(made["dbPath"]) as db:
        events = db.execute(
            "SELECT seq, kind, entity_kind, entity_id, subject, rule_version FROM events"
        ).fetchall()
        assert [e[2] for e in events] == ["task_flow_meta", "task_flow_resume", "task_flow_task"]
    after = run("sess-manager", "state", "info")
    candidate = run("sess-manager", "state", "inspect-first")["candidate"]
    directory = local_control.ROOT / sha256_hex(ws.project_id)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    audit = {
        "candidate": candidate,
        "verifier": "custodian",
        "decision": "exclusive-first",
        "issued": datetime.now(UTC).isoformat(),
        "expires": (datetime.now(UTC) + timedelta(minutes=15)).isoformat(),
        "digests": {},
        "format": "state-info",
    }
    for name, raw in {
        "pairing": json.dumps([before["paths"], before["authority"], after["store"]]).encode(),
        "inventory": b"test service inventory: old clients stopped and isolated",
        "ledger": b"test ledger: checked all operations, no unresolved effects",
    }.items():
        (directory / f"{name}.raw").write_bytes(raw)
        (directory / f"{name}.raw").chmod(0o600)
        audit["digests"][name] = sha256_hex(raw)
    for name, value in {
        "before": before,
        "after": after,
        "task": made,
        "resume": resumed,
        "isolation": {
            "project": ws.project_id,
            "inventory": "complete",
            "target": made["dbPath"],
            "otherWriters": [],
            "unknown": [],
            "evidence": audit["digests"]["inventory"],
        },
        "external": {
            "project": ws.project_id,
            "status": "reconciled",
            "pending": [],
            "unknown": [],
            "evidence": audit["digests"]["ledger"],
        },
    }.items():
        raw = json.dumps(value).encode()
        (directory / f"{name}.json").write_bytes(raw)
        (directory / f"{name}.json").chmod(0o600)
        audit["digests"][name] = sha256_hex(raw)
    if old:
        audit["format"] = "1.3.6"
        pair = f"{made['dbPath']} {_registry(ws)}"
        marker = sha256_hex(Path(after["authority"]["marker_path"]).read_bytes())

        def snapshot(seq):
            with sqlite3.connect(made["dbPath"]) as db:
                db.row_factory = sqlite3.Row
                rows = [
                    {**dict(row), "data": json.loads(row["data"]), "updatedAt": None}
                    for row in db.execute(
                        "SELECT project, kind, id, rev, data, seq FROM entity_history "
                        "WHERE seq<=? ORDER BY kind, id",
                        (seq,),
                    )
                ]
            return {
                "ok": True,
                "project": ws.project_id,
                "dbPath": made["dbPath"],
                "snapshot": {
                    "generation": 1,
                    "seq": seq,
                    "schema": "meta-flow-store/1",
                    "rows": rows,
                    "next": None,
                },
            }

        audit["markerType"] = "file"
        view_seq = 3
        if projected:
            view_seq = run("sess-manager", "view", "summary")["snapshot"]["seq"]
            assert view_seq == 4
            assert run("sess-manager", "state", "snapshot")["snapshot"]["seq"] == 3
        historical = {
            "before-resume-0426/r5-snapshot.json": snapshot(0),
            "production-snapshot.json": snapshot(3),
            "production-apply.json": {
                "project": ws.project_id,
                "task": "T",
                "revision": sha256_hex(card),
                "stage": "P2",
                "stage_status": "ready",
                "owner": "designer",
                "open_tasks": ["T"],
                "leases": [],
                "seq": 3,
                "isolated": False,
            },
            "continuation.json": {
                "production": {
                    "db_path": made["dbPath"],
                    "isolated": False,
                    "verified_as_of": datetime.now(UTC).isoformat(),
                    "generation": 1,
                    "seq": 3,
                    "before_seq": 0,
                    "rows": 3,
                    "view_seq": view_seq,
                    "open_tasks": 1 if projected else ["T"],
                    "revision": sha256_hex(card),
                    "execution_right": None,
                    "authority_state": "uninitialized",
                    "active_leases": [],
                    "submission_records": [],
                }
            },
            "TASK.yaml": card,
            "command-audit.raw": f"preflight {pair}\n".encode(),
            "maintenance.raw": f"maintenance {pair} sha256:{marker}\n".encode(),
            "custody.raw": b"test offline inventory and audit: original pair, no replacements",
        }
        for name, value in historical.items():
            path = directory / name
            path.parent.mkdir(mode=0o700, exist_ok=True)
            raw = value if isinstance(value, bytes) else json.dumps(value).encode()
            path.write_bytes(raw)
            path.chmod(0o600)
            audit["digests"][name] = sha256_hex(raw)
        for name in ("before", "after", "task", "resume", "pairing"):
            del audit["digests"][name]
    (directory / "cutover.json").write_text(json.dumps(audit))
    issue(directory / "cutover.json")
    run.issue = issue
    return ws, run, made, resume


def test_activation(legacy, tmp_path):
    ws, run, made, resume = legacy
    manager, worker = "sess-manager", "sess-worker"
    run(worker, "state", "init", deny=True)
    run(worker, "task", "start", "T", deny=True)
    run(worker, "state", "prepare-first", deny=True)
    run(manager, "state", "activate-first", "--proof", "fake", deny=True)
    plan = run(manager, "state", "prepare-first")
    assert (plan["generation"], plan["seq"]) == (1, 3)
    assert run(manager, "state", "prepare-first") == plan
    activate = ("state", "activate-first", "--proof", plan["proof"])
    run("other-manager", *activate, deny=True)
    run(worker, *activate, deny=True)
    run(manager, *activate[:-1], "wrong", deny=True)
    run(worker, "state", "init", root=tmp_path / "duplicate", deny=True)
    receipt = run(manager, *activate)
    assert receipt == run(manager, *activate)
    assert receipt["homeGeneration"] == 1
    assert run(manager, "task", "show", "T")["task"] == made["task"]
    assert run(manager, *resume)["receipt"]["replayed_from_dedupe"]
    with sqlite3.connect(made["dbPath"]) as db:
        assert db.execute("SELECT MAX(seq) FROM events").fetchone()[0] == 3
    run(worker, "task", "start", "T")
    run("other-worker", "task", "start", "T", deny=True)
    run(worker, "state", "init", root=tmp_path / "duplicate", deny=True)
    run(manager, "state", "prepare-first", deny=True)


def test_drift(legacy):
    _, run, made, _ = legacy
    plan = run("sess-manager", "state", "prepare-first")
    with sqlite3.connect(made["dbPath"]) as db:
        db.execute("DELETE FROM idempotency")
    run("sess-manager", "state", "activate-first", "--proof", plan["proof"], deny=True)
    run("sess-worker", "task", "start", "T", deny=True)


def _registry(ws):
    return registry_db_path(ws.project_id, ws.store_root / "projects" / ws.project_id / "protected")


def test_manager_queries_with_only_host_anchor(legacy, monkeypatch, capsys):
    import yaml

    ws, run, _, _ = legacy
    for sid in ("manager-first", "manager-next"):
        path = ws.manager_anchor(sid)
        raw = yaml.safe_load(path.read_text())
        del raw["actor_id"]
        _write_yaml(path, raw)
        for options in ((), ("--owner", "manager")):
            assert run(sid, "task", "list", *options)["tasks"]
        assert run(sid, "state", "inspect-first")["candidate"]["principal"]["session"] == sid
        mismatch = run(sid, "task", "list", "--owner", "other", deny=True)
        assert mismatch["details"]["reason"] == "owner_mismatch"
        denied = run(sid, "state", "prepare-first", deny=True)
        assert denied["rule"] == "anchor_actor"
        assert denied["details"]["reason"] == "missing_assignment"
        assert "session-request" in denied["alternative"]

    # Reproduce the workspace-root Codex invocation without --project-dir.

    _write_yaml(ws.root / ".meta-flow/install.yaml", {
        "role": "manager", "project_id": ws.project_id, "project_kind": "production",
        "workspace_root": str(ws.root), "contract_dir": str(ws.contract),
    })
    monkeypatch.chdir(ws.root)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    monkeypatch.setenv("CODEX_THREAD_ID", "codex-manager")
    assert start_session(ws.root, session_id="codex-manager")["role"] == "manager"
    for cmd in (["task", "list"], ["task", "list", "--owner", "manager"],
                ["state", "inspect-first"]):
        assert _ok(capsys, ["r5", *cmd, "--store-root", str(ws.store_root)])["ok"]


@pytest.mark.parametrize("legacy", ["136", "136-projected"], indirect=True)
def test_verified_136_receipts(legacy, monkeypatch, capsys):
    ws, run, made, resume = legacy
    directory = local_control.ROOT / sha256_hex(ws.project_id)
    path = directory / "cutover.json"
    audit = json.loads(path.read_bytes())
    candidate = audit["candidate"]
    manager = "sess-manager"
    assert candidate["source"]["resumeKey"].endswith(
        sha256_hex((directory / "TASK.yaml").read_bytes())
    )
    assert run(manager, "state", "inspect-first")["candidate"] == candidate
    assert not (ws.home / ".meta-flow" / "writer-homes").exists()
    run.issue(path, foreign=True)
    run(manager, "state", "prepare-first", deny=True)
    run.issue(path)
    for name, prior, other in [
        ("command-audit.raw", str(_registry(ws)), str(_registry(ws)) + ".other"),
        ("maintenance.raw", candidate["originalMarkerSha256"], "0" * 64),
        ("TASK.yaml", "T", "U"),
        ("before-resume-0426/r5-snapshot.json", '"seq": 0', '"seq": 1'),
        ("production-snapshot.json", "P2-review", "wrong"),
        ("production-apply.json", '"designer"', '"worker"'),
        ("continuation.json", '"seq": 3', '"seq": 4'),
        ("continuation.json", '"rows": 3', '"rows": 4'),
        ("continuation.json", '"active_leases": []', '"active_leases": ["L"]'),
        ("isolation.json", '"unknown": []', '"unknown": ["old"]'),
        ("external.json", '"pending": []', '"pending": ["op"]'),
    ]:
        artifact = directory / name
        raw = artifact.read_bytes()
        assert prior.encode() in raw
        artifact.write_bytes(raw.replace(prior.encode(), other.encode()))
        changed = {
            **audit,
            "digests": {
                **audit["digests"],
                name.removesuffix(".json")
                if name in ("isolation.json", "external.json")
                else name: sha256_hex(artifact.read_bytes()),
            },
        }
        path.write_text(json.dumps(changed))
        run.issue(path)
        run(manager, "state", "prepare-first", deny=True)
        artifact.write_bytes(raw)
    # A maintenance receipt may record the registration core instead of the
    # marker file hash. Both need independent continuity and old-end evidence.
    maintenance = directory / "maintenance.raw"
    maintenance.write_bytes(
        maintenance.read_bytes().replace(
            candidate["originalMarkerSha256"].encode(), candidate["marker"].encode()
        )
    )
    audit["markerType"] = "core"
    audit["digests"]["maintenance.raw"] = sha256_hex(maintenance.read_bytes())
    path.write_text(json.dumps(audit))
    run.issue(path)
    proof = run(manager, "state", "prepare-first")["proof"]
    activate = ("state", "activate-first", "--proof", proof)
    path.with_suffix(".json.sig").unlink()
    run(manager, *activate, deny=True)
    run.issue(path)
    for name in ("production-snapshot.json", "maintenance.raw", "inventory.raw", "ledger.raw"):
        original = directory / name
        raw = original.read_bytes()
        original.write_bytes(raw + b"changed")
        run(manager, *activate, deny=True)
        original.write_bytes(raw)
    with sqlite3.connect(_registry(ws)) as db:
        assert db.execute("SELECT count(*) FROM activations").fetchone()[0] == 0
    result = run(manager, *activate)
    assert result["audit"] == sha256_hex(path.read_bytes())
    assert result == run(manager, *activate)
    assert result["homeGeneration"] == result["fence"] == 1
    assert run(manager, "state", "snapshot") == json.loads(
        (directory / "production-snapshot.json").read_bytes()
    )
    assert run(manager, "task", "show", "T")["task"] == made["task"]
    assert run(manager, *resume)["receipt"]["replayed_from_dedupe"]
    with sqlite3.connect(_registry(ws)) as db:
        assert db.execute("SELECT count(*) FROM activations").fetchone()[0] == 1
    run("sess-worker", "state", "init", root=ws.base / "second", deny=True)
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
    _write_anchor(
        ws.root,
        role="designer",
        root_path=design,
        contract=ws.contract,
        project_id=ws.project_id,
        sid="new-design",
        install_scope="subproject",
    )
    dispatch(ws, "new-design", "new-author", run.issue, monkeypatch, capsys)
    lease = _ok(
        capsys,
        [
            "r5",
            "task",
            "start",
            "T",
            "--project-dir",
            str(design),
            "--store-root",
            str(ws.store_root),
            "--json",
        ],
    )["lease"]
    assert lease["stage"] == "P2"


@pytest.mark.parametrize("legacy", ["136-projected"], indirect=True)
def test_reject_unverified_legacy_view(legacy, monkeypatch):
    from meta_flow.goal_view import GoalView

    ws, run, _, _ = legacy
    directory = local_control.ROOT / sha256_hex(ws.project_id)
    path = directory / "cutover.json"
    audit = json.loads(path.read_bytes())
    exhibit = directory / "continuation.json"
    data = json.loads(exhibit.read_bytes())

    def check_denied(value):
        data["production"]["view_seq"] = value
        exhibit.write_text(json.dumps(data))
        audit["digests"][exhibit.name] = sha256_hex(exhibit.read_bytes())
        path.write_text(json.dumps(audit))
        run.issue(path)
        denied = run("sess-manager", "state", "prepare-first", deny=True)
        assert denied["rule"] == "historical_continuation"

    for value in (2, 5, "4", 4.0, None):
        check_denied(value)
    # A signed 4 is insufficient if replay does not reproduce it.
    monkeypatch.setattr(GoalView, "ApplyTaskFlow", lambda view, flow: view.current_snapshot())
    check_denied(4)
    assert run("sess-manager", "state", "info")["authority"]["state"] == "uninitialized"
    assert not (ws.home / ".meta-flow" / "writer-homes").exists()


def test_other_target_competes(legacy, tmp_path):
    import shutil
    from contextlib import redirect_stderr
    from io import StringIO

    from meta_flow.cli import main

    ws, run, made, _ = legacy
    target = tmp_path / "other"
    shutil.copytree(ws.store_root, target)
    manager = "sess-manager"
    proof = run(manager, "state", "prepare-first")["proof"]
    ctx = get_context("fork")
    args = ("r5", "state", "activate-first", "--proof", proof)

    def attempt_other():
        with redirect_stderr(StringIO()) as err:
            code = main(_args(ws, target, "manager", *args))
        assert (
            code != 0 and json.loads(err.getvalue())["error"]["rule"] == "exclusive_cutover_target"
        )

    other = ctx.Process(target=attempt_other)
    other.start()
    receipt = run(manager, *args[1:])
    other.join(30)
    assert other.exitcode == 0
    assert receipt == run(manager, *args[1:])
    run(manager, *args[1:], root=target, deny=True)
    for root, count in ((target, 0), (ws.store_root, 1)):
        with sqlite3.connect(root / _registry(ws).relative_to(ws.store_root)) as db:
            assert db.execute("SELECT count(*) FROM activations").fetchone()[0] == count
        with sqlite3.connect(root / Path(made["dbPath"]).relative_to(ws.store_root)) as db:
            assert db.execute("SELECT max(seq) FROM events").fetchone()[0] == 3


@pytest.mark.parametrize(
    "fault",
    [
        "absent",
        "before",
        "after",
        "task",
        "resume",
        "isolation",
        "external",
        "writable",
        "stale",
        "lost",
        "replaced",
    ],
)
def test_independent_evidence(legacy, fault):
    ws, run, made, _ = legacy
    directory = local_control.ROOT / sha256_hex(ws.project_id)
    path = directory / "cutover.json"
    audit = json.loads(path.read_bytes())
    if fault == "lost":
        proof = run("sess-manager", "state", "prepare-first")["proof"]
    if fault in ("absent", "lost"):
        path.unlink()
    elif fault == "writable":
        # The signer resets permissions to 0600. Change mode after signing.
        path.chmod(0o666)
    elif fault == "stale":
        audit["expires"] = audit["issued"]
        path.write_text(json.dumps(audit))
    elif fault == "replaced":
        db = Path(made["dbPath"])
        db.rename(db.with_suffix(".old"))
        db.write_bytes(db.with_suffix(".old").read_bytes())
    else:
        artifact = directory / f"{fault}.json"
        value = json.loads(artifact.read_bytes())
        if fault == "before":
            value["authority"]["db_path"] += ".other"
        elif fault == "after":
            value["store"]["seq"] = 4
        elif fault == "task":
            value["task"]["title"] = "different"
        elif fault == "resume":
            value["receipt"]["work_id"] = "different"
        else:
            value["unknown"] = ["unconfirmed"]
        artifact.write_text(json.dumps(value))
        audit["digests"][fault] = sha256_hex(artifact.read_bytes())
        path.write_text(json.dumps(audit))
    if fault == "lost":
        run("sess-manager", "state", "activate-first", "--proof", proof, deny=True)
    else:
        if path.exists() and fault != "writable":
            run.issue(path)
        run("sess-manager", "state", "prepare-first", deny=True)
    with sqlite3.connect(_registry(ws)) as db:
        assert db.execute("SELECT count(*) FROM activations").fetchone()[0] == 0
    with sqlite3.connect(made["dbPath"]) as db:
        assert db.execute("SELECT max(seq) FROM events").fetchone()[0] == 3


@pytest.mark.parametrize("old_first", [False, True])
def test_unindexed_old_writer(legacy, tmp_path, old_first):
    from meta_flow.runtime_r5 import open_runtime, resolve_binding, resolve_paths

    ws, run, made, _ = legacy
    directory = local_control.ROOT / sha256_hex(ws.project_id)
    cutover = directory / "cutover.json"
    original = cutover.read_bytes()
    original_mode = cutover.stat().st_mode & 0o777
    cutover.unlink()
    old = tmp_path / "old-private"
    run("sess-worker", "state", "info", root=old)
    paths = resolve_paths(ws.project, store_root=old)
    with open_runtime(paths, resolve_binding(paths)) as rt:
        rt.authority.initialize_new_project(rt.binding, empty_business=True)
    assert not (ws.home / ".meta-flow" / "writer-homes").exists()
    if old_first:
        run("sess-worker", "state", "info", root=old)
    run("sess-manager", "state", "prepare-first", deny=True)
    # Restore the signed order too. An indexed prior home blocks the target.
    cutover.write_bytes(original)
    cutover.chmod(original_mode)
    if not old_first:
        isolation = directory / "isolation.json"
        isolation.write_text(
            json.dumps({**json.loads(isolation.read_bytes()), "otherWriters": [str(old)]})
        )
        audit = json.loads(original)
        audit["digests"]["isolation"] = sha256_hex(isolation.read_bytes())
        cutover.write_text(json.dumps(audit))
        run.issue(cutover)
    run("sess-manager", "state", "prepare-first", deny=True)
    assert (
        run("sess-worker", "state", "init", root=old, deny=True)["rule"]
        == "exclusive_cutover_target"
    )
    with sqlite3.connect(_registry(ws)) as db:
        assert db.execute("SELECT count(*) FROM homes").fetchone()[0] == 0
    with sqlite3.connect(made["dbPath"]) as db:
        assert db.execute("SELECT max(seq) FROM events").fetchone()[0] == 3


@pytest.mark.parametrize("legacy", ["designer"], indirect=True)
def test_old_designer_requires_review(legacy, monkeypatch, capsys):
    ws, run, made, resume = legacy
    manager = "sess-manager"
    assert len(made["task"]["stages"]) == 1 and not made["task"]["review_required"]
    proof = run(manager, "state", "prepare-first")["proof"]
    run(manager, "state", "activate-first", "--proof", proof)
    assert run(manager, "task", "show", "T")["task"] == made["task"]
    assert run(manager, *resume)["receipt"]["replayed_from_dedupe"]
    run("sess-worker", "state", "info")
    ev = _stage_evidence(capsys, ws, ws.store_root)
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
    _write_anchor(
        ws.root,
        role="designer",
        root_path=design,
        contract=ws.contract,
        project_id=ws.project_id,
        sid="designer",
        actor="author",
        install_scope="subproject",
    )
    ws.use(monkeypatch, "designer")
    for action in (["start", "T"], ["submit", "T", "--evidence", ev]):
        result = _ok(
            capsys,
            [
                "r5",
                "task",
                *action,
                "--project-dir",
                str(design),
                "--store-root",
                str(ws.store_root),
                "--json",
            ],
        )
    assert result["task"]["review_mode"] == "independent"
    accept = ("task", "resolve", "T", "--result", "accept", "--basis", "check")
    run(manager, *accept, deny=True)
    run(
        "sess-worker",
        "task",
        "resolve",
        "T",
        "--result",
        "review_pass",
        "--basis",
        "checked",
        "--verdict",
        "PASS",
    )
    assert run(manager, *accept)["receipt"]["closed"]


@pytest.mark.parametrize("fault", ["missing", "in_flight", "history", "expired", "marker"])
def test_no_proof_no_activation(legacy, fault):
    ws, run, _, _ = legacy
    plan = run("sess-manager", "state", "prepare-first")
    registry = _registry(ws)
    if fault == "missing":
        registry.rename(registry.with_suffix(".saved"))
    elif fault == "marker":
        marker = next(registry.parent.glob("*.registration.json"))
        marker.write_text("{}")
    else:
        with sqlite3.connect(registry) as db:
            if fault == "in_flight":
                db.execute(
                    "INSERT INTO external_actions VALUES "
                    "('a','op',?,'old','T','S1',0,'worker','old',NULL,'pending','now',NULL,NULL)",
                    (ws.project_id,),
                )
            elif fault == "history":
                db.execute(
                    "INSERT INTO homes (generation,project_id,machine_id,state)"
                    " VALUES (0,?,'other','retired')",
                    (ws.project_id,),
                )
            else:
                db.execute(
                    "UPDATE meta SET value = json_set(value, '$.expires',"
                    " '2000-01-01T00:00:00+00:00') WHERE key = 'first_plan'"
                )
    run("sess-manager", "state", "activate-first", "--proof", plan["proof"], deny=True)
    run("sess-worker", "task", "start", "T", deny=True)


def test_interrupted_activation(legacy, monkeypatch):
    ws, run, _, _ = legacy
    manager = "sess-manager"
    plan = run(manager, "state", "prepare-first")
    activate = ("state", "activate-first", "--proof", plan["proof"])
    refresh = ProtectedRegistry.refresh_marker

    def fail_after_replace(self, conn, now):
        refresh(self, conn, now)
        raise OSError("simulated loss before commit")

    with monkeypatch.context() as patch:
        patch.setattr(ProtectedRegistry, "refresh_marker", fail_after_replace)
        run(manager, *activate, deny=True)
    run("sess-worker", "task", "start", "T", deny=True)
    run("other-manager", *activate, deny=True)
    assert run(manager, *activate) == run(manager, *activate)
    with sqlite3.connect(_registry(ws)) as db:
        assert db.execute("SELECT count(*) FROM homes").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM activations").fetchone()[0] == 1
    run("sess-worker", "task", "start", "T")


def test_existing_live_home_refuses_adoption(legacy, tmp_path):
    ws, run, _, _ = legacy
    (local_control.ROOT / sha256_hex(ws.project_id) / "cutover.json").unlink()
    run("sess-worker", "state", "init", root=tmp_path / "already-live")
    run("sess-manager", "state", "prepare-first", deny=True)


def test_registration_lock(legacy):
    import fcntl

    ws, run, _, _ = legacy
    plan = run("sess-manager", "state", "prepare-first")
    lock = next(_registry(ws).parent.glob("*.writer.lock"))
    activate = ("state", "activate-first", "--proof", plan["proof"])
    with lock.open("rb") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        run("sess-manager", *activate, deny=True)
    run("sess-manager", *activate)


def test_concurrent_cli(legacy):
    ws, run, _, _ = legacy
    manager = "sess-manager"
    proof = run(manager, "state", "prepare-first")["proof"]
    activate = ("state", "activate-first", "--proof", proof)
    args = _args(ws, ws.store_root, "manager", "r5", *activate)
    from contextlib import redirect_stderr, redirect_stdout
    from io import StringIO

    from meta_flow.cli import main

    ctx = get_context("fork")
    queue = ctx.Queue()

    def execute():
        with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
            code = main(args)
        queue.put((code, out.getvalue(), err.getvalue()))

    children = [ctx.Process(target=execute) for _ in range(2)]
    for child in children:
        child.start()
    results = [queue.get(timeout=30) for _ in children]
    for child in children:
        child.join(30)
        assert child.exitcode == 0
    receipt = run(manager, *activate)
    assert any(code == 0 for code, _, _ in results)
    for code, stdout, stderr in results:
        if code == 0:
            assert json.loads(stdout) == receipt
        else:
            assert json.loads(stderr)["ok"] is False
    with sqlite3.connect(_registry(ws)) as db:
        assert db.execute("SELECT count(*) FROM homes").fetchone()[0] == 1
        assert (
            db.execute("SELECT count(*) FROM events WHERE kind='home.first_import'").fetchone()[0]
            == 1
        )

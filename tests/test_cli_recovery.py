"""Real R5 storage, isolated host sessions and a separate test-only signer."""

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from test_cli_r5_rework import _anchor_file, _args, _fail, _make_workspace, _ok, _write_yaml
from test_cli_task_r5_designer import independent_signer

from meta_flow import cli_recovery
from meta_flow.authority import local_control
from meta_flow.authority.first_home import home_index
from meta_flow.authority.models import sha256_hex
from meta_flow.cli_release_r5 import task_db_path
from meta_flow.runtime_r5 import resolve_paths


@pytest.fixture
def project(tmp_path, monkeypatch, capsys):
    ws = _make_workspace(tmp_path, "open-only")
    signer = independent_signer(tmp_path, monkeypatch)
    anchor = _anchor_file(ws.root, "sess-manager")
    raw = yaml.safe_load(anchor.read_bytes())
    raw.pop("actor_id")
    _write_yaml(anchor, raw)

    def call(*args, role="manager", deny=False, root=None, sid=None):
        ws.use(monkeypatch, sid or "sess-" + role)
        opts = _args(ws, root or ws.store_root, role, *args)
        return _fail(capsys, opts)[1]["error"] if deny else _ok(capsys, opts)

    def sign(plan, **extra):
        folder = local_control.ROOT / sha256_hex(ws.project_id)
        folder.mkdir(mode=0o700, exist_ok=True)
        order = folder / ("recovery-" + plan["planId"] + ".json")
        now = datetime.now(UTC)
        approval = dict(
            request=plan["request"],
            verifier="admin",
            isolated=True,
            reconciled=True,
            reviewed=True,
            issued=now.isoformat(),
            expires=(now + timedelta(minutes=10)).isoformat(),
        )
        order.write_text(json.dumps({**approval, **extra}))
        signer(order, "recovery")
        return order

    return ws, call, sign


PLAN = ("recovery", "plan", "--mode", "open-only")
APPLY = ("recovery", "apply", "--plan")
VERIFY = ("recovery", "verify")
CREATE = ("r5", "task", "create", "--allowed-path", "src/**", "--task-id")


def imported(call):
    call(
        "r5",
        "task",
        "resume-open",
        "--work-id",
        "OLD",
        "--revision",
        "42",
        "--state",
        "pending",
        "--assignee",
        "designer",
        "--content",
        "finish the design",
        "--scope",
        "docs/**",
        "--next-step",
        "design",
    )
    return Path(
        call(
            *CREATE,
            "OLD",
            "--title",
            "old design",
            "--owner-role",
            "designer",
            "--obligation",
            "REQ-0016",
        )["dbPath"]
    )


def test_open_only(project):
    ws, call, sign = project
    db = imported(call)
    before = call("r5", "state", "snapshot")["snapshot"]
    plan = call(*PLAN)
    assert plan["authority"] == "uninitialized" and not plan["blockers"]
    assert plan == call(*PLAN)
    assert not home_index(ws.project_id).exists()
    assert len(plan["items"]) == 1
    item = plan["items"][0]
    assert item["notes"][0]["remaining"] == "finish the design"
    assert item["obligations"] == ["REQ-0016"]
    assert "owner" not in item and "lease" not in item
    assert call("recovery", "inspect")["items"] == [item]
    sign(plan)
    result = call(*APPLY, plan["planId"])
    assert not result["replay"]
    new = Path(result["receipt"]["target"]["db"])
    assert new != db and new == task_db_path(ws.project_id, store_root=ws.store_root)
    from argparse import Namespace

    from meta_flow.cli_upgrade_r5 import _open_store

    with _open_store(Namespace(store_root=ws.store_root), ws.project_id) as selected:
        assert selected.db_path == new
    with sqlite3.connect(db) as source:
        assert source.execute("SELECT value FROM meta WHERE key='phase'").fetchone()[0] == "sealed"
        assert source.execute("SELECT MAX(seq) FROM events").fetchone()[0] == before["seq"]
    assert call("r5", "task", "list")["tasks"] == []
    assert call(*VERIFY)["unmapped"] == ["1"]
    assert call(*CREATE, "NEW", "--title", "redo", "--requirement", "REQ-0016")["dbPath"] == str(
        new
    )
    assert call(*APPLY, plan["planId"])["replay"]
    assert call(*VERIFY, "--map", "1=OLD", deny=True)["rule"] == "missing_mapping"
    assert call(*VERIFY, "--map", "1=NEW")["covered"]
    assert call("r5", "task", "preflight", "NEW", role="worker")["preflight"]["actionable"]
    call("r5", "task", "start", "NEW", role="worker")
    assert call("r5", "task", "preflight", "NEW", role="worker")["preflight"]["writeAuthorized"]
    call("r5", "state", "init", role="worker", root=ws.base / "alternate", deny=True)


def test_signed_decision_and_no_mutations(project):
    ws, call, sign = project
    call("recovery", "inspect", deny=True)
    assert not ws.store_root.exists()
    imported(call)
    plan = call(*PLAN)
    before = call("r5", "state", "snapshot")
    args = (*APPLY, plan["planId"])
    assert call(*args, deny=True)["rule"] == "open_only_approval"
    for bad in (
        {"isolated": False},
        {"reconciled": False},
        {"reviewed": False},
        {"verifier": "manager"},
        {"expires": "2020-01-01T00:00:00Z"},
    ):
        sign(plan, **bad)
        assert call(*args, deny=True)["rule"] == "open_only_approval"
    path = sign(plan)
    path.write_bytes(path.read_bytes() + b" ")
    assert call(*args, deny=True)["rule"] == "open_only_approval"
    sign(plan)
    assert call(*args, role="worker", deny=True)["rule"] == "role_required"
    ws.manager_anchor("other")
    assert call(*args, sid="other", deny=True)["rule"] == "open_only_approval"
    assert not home_index(ws.project_id).exists()
    assert call("r5", "state", "snapshot") == before


def test_active_leases_and_drift(project):
    ws, call, sign = project
    call(*CREATE, "A", "--title", "one")
    plan = call(*PLAN)
    sign(plan)
    call("r5", "task", "create", "--task-id", "B", "--title", "two", "--allowed-path", "b/**")
    assert call(*APPLY, plan["planId"], deny=True)["rule"] == "plan_changed"
    call("r5", "task", "start", "A", role="worker")
    assert call(*PLAN)["blockers"]
    assert call(*APPLY, plan["planId"], deny=True)["rule"] == "plan_changed"
    assert len(call("r5", "task", "list")["tasks"]) == 2


def test_replan_many_to_many(project):
    ws, call, sign = project
    for name in ("A", "B", "C"):
        call(*CREATE, name, "--title", name)
    plan = call(*PLAN)
    sign(plan)
    call(*APPLY, plan["planId"])
    for name in ("X", "Y"):
        call(*CREATE, name, "--title", name)
    result = call(*VERIFY, "--map", "1=X", "--map", "2=X", "--map", "2=Y", "--map", "3=Y")
    assert result["covered"] and result["mappings"]["2"] == ["X", "Y"]


def test_resume_after_seal(project, monkeypatch):
    ws, call, sign = project
    old = imported(call)
    plan = call(*PLAN)
    sign(plan)
    args = (*APPLY, plan["planId"])
    with monkeypatch.context() as patch:

        def fail(*args):
            raise OSError("interrupted")

        patch.setattr(cli_recovery, "_publish", fail)
        call(*args, deny=True)
    assert resolve_paths(ws.contract, store_root=ws.store_root).db_path == old
    assert call(*PLAN)["pendingPublication"]
    assert call("r5", "task", "list", deny=True)["rule"] == "open_only_sealed"
    result = call(*args)
    assert result["receipt"]["planId"] == plan["planId"]
    assert call(*VERIFY)["sealed"]


def test_legacy_inventory(project):
    ws, call, _ = project
    for i, status in enumerate(("ready", "accepted", "cancelled", "submitted", "unknown")):
        path = ws.contract / f"roadmap/R1/phases/P1/tasks/T00{i}/TASK.yaml"
        path.parent.mkdir(parents=True)
        _write_yaml(path, {"id": f"R1-P1-T00{i}", "title": str(i), "status": status})
    inventory = call("recovery", "inspect", "--legacy")
    assert [item["title"] for item in inventory["items"]] == ["0", "3"]
    assert len(inventory["unresolved"]) == 1
    assert not ws.store_root.exists()


def test_closed_card_does_not_revive_resume(project):
    ws, call, sign = project
    db = imported(call)
    # Historical snapshot: the resumed task was subsequently closed.
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE entities SET data=json_set(data,'$.open',json('false')) "
            "WHERE kind='task_flow_task'"
        )
    plan = call(*PLAN)
    assert not plan["items"] and plan["closedExcluded"] == 1
    sign(plan)
    call(*APPLY, plan["planId"])
    assert call("r5", "task", "list")["tasks"] == []


def test_corrupt_pin_and_replaced_target(project):
    ws, call, sign = project
    imported(call)
    plan = call(*PLAN)
    sign(plan)
    target = Path(call(*APPLY, plan["planId"])["receipt"]["target"]["db"])
    pin = home_index(ws.project_id)
    original = pin.read_bytes()
    pin.write_text(json.dumps({**json.loads(original), "signature": "invalid"}))
    assert call("r5", "task", "list", deny=True)["rule"] == "recovery_home"
    pin.write_bytes(original)
    prior = target.rename(target.with_suffix(".original"))
    target.write_bytes(prior.read_bytes())
    assert call(*VERIFY, deny=True)["rule"] == "recovery_home"


def test_missing_requirements(project):
    ws, call, sign = project
    call(*CREATE, "A", "--title", "one", "--requirement", "REQ-0016")
    plan = call(*PLAN)
    sign(plan)
    call(*APPLY, plan["planId"])
    call(*CREATE, "B", "--title", "two")
    result = call(*VERIFY, "--map", "1=B")
    assert not result["covered"] and result["missingRequirements"] == {"1": ["REQ-0016"]}


def test_submitted_and_finished_work(project, monkeypatch, capsys):
    from test_cli_r5_rework import _stage_evidence

    ws, call, sign = project
    ws.use(monkeypatch, "sess-worker")
    evidence = _stage_evidence(capsys, ws, ws.store_root)
    for name in ("DONE", "REVIEW"):
        call(*CREATE, name, "--title", "deliver " + name)
        call("r5", "task", "start", name, role="worker")
        call("r5", "task", "submit", name, "--evidence", evidence, role="worker")
        if name == "DONE":
            call("r5", "task", "resolve", name, "--result", "accept", "--basis", "verified")
    plan = call(*PLAN)
    assert plan["closedExcluded"] == 1 and [i["source"] for i in plan["items"]] == ["REVIEW"]
    assert plan["items"][0]["reviewPending"]
    assert evidence not in json.dumps(plan["items"])
    assert not plan["blockers"]
    sign(plan)
    call(*APPLY, plan["planId"])
    assert not call("r5", "task", "records")["records"]
    call(*CREATE, "NEW", "--title", "inspect old deliverable")
    call("r5", "task", "start", "NEW", role="worker")
    ws.use(monkeypatch, "sess-worker")
    new = _stage_evidence(
        capsys,
        ws,
        ws.store_root,
        relative="src/new.txt",
        data=b"new",
        candidate="new-review",
        request_id="new-check",
    )
    call("r5", "task", "submit", "NEW", "--evidence", new, role="worker")
    accepted = call("r5", "task", "resolve", "NEW", "--result", "accept", "--basis", "fresh review")
    assert accepted["receipt"]["closed"]
    assert call(*VERIFY, "--map", "1=NEW")["covered"]


def test_external_action_and_original_registration(project):
    ws, call, sign = project
    imported(call)
    paths = resolve_paths(ws.contract, store_root=ws.store_root)
    registry = next(paths.protected_dir.rglob("*.registry.sqlite3"))
    with sqlite3.connect(registry) as db:
        db.execute(
            "INSERT INTO external_actions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "a",
                "o",
                ws.project_id,
                "l",
                "OLD",
                "S1",
                0,
                "one",
                "session",
                "target",
                "pending",
                "today",
                None,
                None,
            ),
        )
    assert "外部操作结果未确认" in call(*PLAN)["blockers"]
    key = next(paths.protected_dir.rglob("*.secret.key"))
    key.rename(key.with_suffix(".saved"))
    call(*PLAN, deny=True)
    assert not key.exists()


def test_switch_before_seal_fails_safely(project, monkeypatch):
    ws, call, sign = project
    old = imported(call)
    plan = call(*PLAN)
    sign(plan)
    with monkeypatch.context() as patch:

        def fail(*args):
            raise OSError("staging failed")

        patch.setattr(cli_recovery, "_sync", fail)
        call(*APPLY, plan["planId"], deny=True)
    assert resolve_paths(ws.contract, store_root=ws.store_root).db_path == old
    assert call("r5", "task", "show", "OLD")["task"]["open"]
    assert call(*PLAN)["planId"] == plan["planId"]
    assert call(*APPLY, plan["planId"])["ok"]


def test_another_explicit_plan_after_recovery(project):
    ws, call, sign = project
    imported(call)
    first = call(*PLAN)
    sign(first)
    call(*APPLY, first["planId"])
    call(*CREATE, "SECOND", "--title", "second")
    second = call(*PLAN)
    assert second["priorPlan"] == first["planId"]
    assert second["priorItemsForReconciliation"] == first["items"]
    assert second["items"][0]["source"] == "SECOND"
    call(*APPLY, second["planId"], deny=True)
    sign(second)
    call(*APPLY, second["planId"])
    call(*APPLY, first["planId"], deny=True)
    assert call(*VERIFY)["planId"] == second["planId"]


def test_preexisting_cutover_and_private_lock(project):
    ws, call, sign = project
    imported(call)
    plan = call(*PLAN)
    order = sign(plan)
    (order.parent / "cutover.json.sig").write_bytes(b"pending")
    assert call(*PLAN)["blockers"]
    assert call(*APPLY, plan["planId"], deny=True)["rule"] == "plan_changed"
    assert not home_index(ws.project_id).exists()


def test_default_store_designer_replan(project, monkeypatch, capsys):
    from test_cli_r5_rework import _write_anchor

    from meta_flow import req

    ws, call, sign = project
    ws.store_root = ws.home / ".meta-flow"
    imported(call)
    plan = call(*PLAN)
    sign(plan)
    call(*APPLY, plan["planId"])
    _write_yaml(
        ws.contract / req.REQ_PATH,
        {"requirements": [{"id": "REQ-0016", "title": "design", "roadmap": "R5"}]},
    )
    card = "R5-P4-T101"
    call(
        "r5",
        "task",
        "create",
        "--task-id",
        card,
        "--title",
        "new design",
        "--owner-role",
        "designer",
        "--requirement",
        "REQ-0016",
        "--allowed-path",
        "docs/**",
    )
    trace = _ok(capsys, ["req", "trace", "REQ-0016", "--project-dir", str(ws.contract), "--json"])
    assert [t["id"] for t in trace["REQ-0016"]["tasks"]] == [card]
    design = ws.root / "design"
    _write_yaml(
        design / ".meta-flow/install.yaml",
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
        sid="design-fresh",
        actor="designer",
        install_scope="subproject",
    )
    ws.use(monkeypatch, "design-fresh")
    monkeypatch.chdir(design)
    args = ["r5", "task", "preflight", card, "--json"]
    assert _ok(capsys, args)["preflight"]["actionable"]
    _ok(capsys, ["r5", "task", "start", card, "--json"])
    assert _ok(capsys, args)["preflight"]["writeAuthorized"]

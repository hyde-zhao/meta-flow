"""R5 CLI rework tests: F1 resolve outcomes, F2 untracked submit, F3 boundaries.

All fixtures live in isolated temporary directories (``tmp_path``); tests use
the real CLI entry (``meta_flow.cli.main``), real TaskFlow/Authority/
StateStore/ArtifactStore services and isolated fixture anchors only.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml

from meta_flow import roles
from meta_flow.cli import main

REPO_ROOT = Path(__file__).resolve().parents[1]
REAL_WORKSPACE = REPO_ROOT.parent


def _write_yaml(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")


def _anchor_file(workspace_root: Path, sid: str) -> Path:
    digest = hashlib.sha256(sid.encode("utf-8")).hexdigest()[:32]
    return workspace_root / roles.ANCHOR_DIR / f"{digest}.yaml"


def _write_anchor(
    workspace_root: Path,
    *,
    role: str,
    root_path: Path,
    contract: Path,
    project_id: str,
    sid: str,
    install_scope: str,
    actor: str | None = None,
) -> Path:
    root_resolved = workspace_root.resolve()
    assert not root_resolved.is_relative_to(REAL_WORKSPACE), "test anchor must stay isolated"
    target = _anchor_file(workspace_root, sid)
    assert target.resolve().is_relative_to(root_resolved)
    data = {
        "schema": 3,
        "actor_id": actor if actor is not None else f"{role}-1",
        "role": role,
        "root": str(root_path.resolve()),
        "cwd": str(root_path.resolve()),
        "workspace_root": str(root_resolved),
        "contract_dir": str(contract.resolve()),
        "project_id": project_id,
        "project_kind": "production",
        "install_scope": install_scope,
        "delivery": "demo",
        "source": "session-start",
        "session_id": sid,
        "updated_at": "2026-12-25T00:00:00+00:00",
    }
    _write_yaml(target, data)
    return target


@dataclass
class Workspace:
    base: Path
    root: Path
    project: Path
    contract: Path
    home: Path
    store_root: Path
    project_id: str

    def worker_anchor(self, sid: str) -> Path:
        return _write_anchor(
            self.root,
            role="worker",
            root_path=self.project,
            contract=self.contract,
            project_id=self.project_id,
            sid=sid,
            install_scope="subproject",
        )

    def manager_anchor(self, sid: str) -> Path:
        return _write_anchor(
            self.root,
            role="manager",
            root_path=self.contract,
            contract=self.contract,
            project_id=self.project_id,
            sid=sid,
            install_scope="contract",
        )

    def use(self, monkeypatch: pytest.MonkeyPatch, sid: str) -> None:
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)
        monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
        monkeypatch.delenv("CODEX_SESSION_ID", raising=False)
        monkeypatch.delenv("MF_ROLE", raising=False)
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv("META_FLOW_HOME", str(self.home / ".meta-flow"))


def _make_workspace(tmp_path: Path, project_id: str, name: str = "ws") -> Workspace:
    base = tmp_path / name
    root = base / "root"
    project = root / "project"
    contract = root / "contract"
    home = base / "home"
    project.mkdir(parents=True)
    (contract / "workspace").mkdir(parents=True)
    (root / ".meta-flow").mkdir(parents=True)
    (contract / ".meta-flow").mkdir(parents=True)
    (project / ".meta-flow").mkdir(parents=True)
    _write_yaml(
        root / ".meta-flow" / "workspace.yaml",
        {
            "schema": 1,
            "project_id": project_id,
            "project_kind": "production",
            "contract_dir": "contract",
            "subprojects": [{"id": "project", "path": "project", "delivery": "demo"}],
        },
    )
    _write_yaml(
        contract / "workspace" / "mf.workspace.yaml",
        {"project": {"id": project_id, "name": "R5 Rework Demo", "kind": "production"}},
    )
    _write_yaml(
        contract / ".meta-flow" / "role.yaml",
        {"role": "manager", "project_id": project_id},
    )
    _write_yaml(
        project / ".meta-flow" / "install.yaml",
        {
            "role": "worker",
            "project_id": project_id,
            "project_kind": "production",
            "install_scope": "subproject",
            "delivery": "demo",
            "workspace_root": str(root),
            "contract_dir": str(contract),
        },
    )
    ws = Workspace(
        base=base,
        root=root,
        project=project,
        contract=contract,
        home=home,
        store_root=base / "private",
        project_id=project_id,
    )
    ws.worker_anchor("sess-worker")
    ws.manager_anchor("sess-manager")
    return ws


def _args(
    ws: Workspace,
    store_root: Path | str,
    role: str,
    *rest: str,
    owner: str | None = None,
) -> list[str]:
    project_dir = ws.contract if role == "manager" else ws.project
    args = [*rest, "--project-dir", str(project_dir), "--store-root", str(store_root), "--json"]
    if owner:
        args.extend(["--owner", owner])
    return args


def _run(capsys: pytest.CaptureFixture[str], args: list[str]) -> tuple[int, str, str]:
    capsys.readouterr()
    code = main(args)
    out, err = capsys.readouterr()
    return code, out, err


def _ok(capsys: pytest.CaptureFixture[str], args: list[str]) -> dict[str, Any]:
    code, out, err = _run(capsys, args)
    assert code == 0, f"expected rc=0, got {code}; stdout={out!r}; stderr={err!r}"
    return json.loads(out)


def _fail(
    capsys: pytest.CaptureFixture[str],
    args: list[str],
    *,
    code: int | None = None,
    error_code: str | None = None,
    rule: str | None = None,
) -> tuple[int, dict[str, Any]]:
    rc, out, err = _run(capsys, args)
    assert rc != 0, f"expected failure; stdout={out!r}"
    if code is not None:
        assert rc == code, f"expected rc={code}, got {rc}; stdout={out!r}; stderr={err!r}"
    payload = json.loads(err)
    assert payload["ok"] is False
    error = payload["error"]
    if error_code is not None:
        assert error["code"] == error_code, payload
    if rule is not None:
        assert error.get("rule") == rule, payload
    return rc, payload


def _write_project_file(ws: Workspace, relative: str, data: bytes) -> Path:
    target = ws.project / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


def _stage_evidence(
    capsys: pytest.CaptureFixture[str],
    ws: Workspace,
    store_root: Path,
    *,
    relative: str = "src/evidence.txt",
    data: bytes = b"R5 rework evidence",
    candidate: str = "cand-rework",
    request_id: str = "ev-rework-1",
) -> str:
    _write_project_file(ws, relative, data)
    stage = _ok(
        capsys,
        _args(
            ws,
            store_root,
            "worker",
            "r5",
            "evidence",
            "stage",
            relative,
            "--candidate",
            candidate,
            "--media",
            "text/plain",
            "--request-id",
            request_id,
            owner="worker-1",
        ),
    )
    attach = _ok(
        capsys,
        _args(
            ws,
            store_root,
            "worker",
            "r5",
            "evidence",
            "attach",
            stage["uploadId"],
            "--object-version",
            stage["digest"],
            "--expected-rev",
            str(stage["indexRev"]),
            owner="worker-1",
        ),
    )
    assert attach["status"] == "verified"
    return attach["evidenceId"]


def _create_task(
    capsys: pytest.CaptureFixture[str],
    ws: Workspace,
    store_root: Path,
    task_id: str,
    *,
    allowed: str = "src/**",
    obligations: tuple[str, ...] = (),
) -> dict[str, Any]:
    args = [
        "r5",
        "task",
        "create",
        "--task-id",
        task_id,
        "--title",
        f"Task {task_id}",
        "--allowed-path",
        allowed,
        "--scope-path",
        allowed,
    ]
    for item in obligations:
        args.extend(["--obligation", item])
    return _ok(capsys, _args(ws, store_root, "manager", *args))


def _start(
    capsys: pytest.CaptureFixture[str],
    ws: Workspace,
    store_root: Path,
    task_id: str,
    *,
    owner: str = "worker-1",
    request_id: str | None = None,
) -> dict[str, Any]:
    args = [
        "r5",
        "task",
        "start",
        task_id,
        "--owner",
        owner,
    ]
    if request_id:
        args.extend(["--request-id", request_id])
    return _ok(capsys, _args(ws, store_root, "worker", *args, owner=owner))


def _submit(
    capsys: pytest.CaptureFixture[str],
    ws: Workspace,
    store_root: Path,
    task_id: str,
    evidence_id: str,
    *,
    owner: str = "worker-1",
    files: tuple[str, ...] = (),
    extra: tuple[str, ...] = (),
    request_id: str | None = None,
) -> dict[str, Any]:
    args = ["r5", "task", "submit", task_id, "--evidence", evidence_id, "--owner", owner]
    for item in files:
        args.extend(["--file", item])
    args.extend(extra)
    if request_id:
        args.extend(["--request-id", request_id])
    return _ok(capsys, _args(ws, store_root, "worker", *args, owner=owner))


def _show(
    capsys: pytest.CaptureFixture[str],
    ws: Workspace,
    store_root: Path,
    task_id: str,
    *,
    role: str = "manager",
    owner: str | None = None,
) -> dict[str, Any]:
    return _ok(capsys, _args(ws, store_root, role, "r5", "task", "show", task_id, owner=owner))


# ---------------------------------------------------------------------------
# F1 · resolve outcomes reachable + fail-closed parameter validation
# ---------------------------------------------------------------------------


def test_resolve_outcomes_and_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _make_workspace(tmp_path, "proj-f1")
    store_root = ws.store_root
    ws.use(monkeypatch, "sess-worker")
    _ok(capsys, _args(ws, store_root, "worker", "r5", "state", "init", owner="worker-1"))
    evidence_id = _stage_evidence(capsys, ws, store_root)

    # --- final_reject: missing formal disposition rejected before engine -----
    ws.use(monkeypatch, "sess-manager")
    _create_task(capsys, ws, store_root, "T-FR")
    ws.use(monkeypatch, "sess-worker")
    _start(capsys, ws, store_root, "T-FR")
    _submit(capsys, ws, store_root, "T-FR", evidence_id)
    ws.use(monkeypatch, "sess-manager")
    _, payload = _fail(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "resolve",
            "T-FR",
            "--result",
            "final_reject",
            "--basis",
            "verified duplicate",
        ),
        code=2,
        error_code="INPUT_GAP",
        rule="formal_disposition_required",
    )
    assert payload["error"]["alternative"]
    assert _show(capsys, ws, store_root, "T-FR")["task"]["open"] is True
    rejected = _ok(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "resolve",
            "T-FR",
            "--result",
            "final_reject",
            "--formal-disposition",
            "--basis",
            "verified duplicate proposal",
            "--request-id",
            "final-reject-1",
        ),
    )
    assert rejected["receipt"]["closed"] is True
    assert rejected["receipt"]["close_category"] == "final_rejected"
    assert rejected["task"]["result"] == "rejected_final"

    # --- final_reject: obligations block unless explicitly cleared -----------
    _create_task(capsys, ws, store_root, "T-OBL", obligations=("deliver docs",))
    ws.use(monkeypatch, "sess-worker")
    _start(capsys, ws, store_root, "T-OBL")
    _submit(capsys, ws, store_root, "T-OBL", evidence_id)
    ws.use(monkeypatch, "sess-manager")
    _, payload = _fail(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "resolve",
            "T-OBL",
            "--result",
            "final_reject",
            "--formal-disposition",
            "--basis",
            "duplicate",
        ),
        code=4,
        error_code="CONFLICT",
        rule="final_reject_no_obligation",
    )
    assert payload["error"]["details"]["remaining"] == ["deliver docs"]
    _fail(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "resolve",
            "T-OBL",
            "--result",
            "final_reject",
            "--formal-disposition",
            "--basis",
            "duplicate",
            "--remaining",
            "still owed",
        ),
        code=4,
        error_code="CONFLICT",
        rule="final_reject_no_obligation",
    )
    assert _show(capsys, ws, store_root, "T-OBL")["task"]["open"] is True
    cleared = _ok(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "resolve",
            "T-OBL",
            "--result",
            "final_reject",
            "--formal-disposition",
            "--clear-obligations",
            "--basis",
            "no remaining delivery obligation",
        ),
    )
    assert cleared["receipt"]["closed"] is True

    # --- transfer: required parameters fail closed, full params reachable ---
    _create_task(capsys, ws, store_root, "T-SRC", allowed="src/transfer/**")
    ws.use(monkeypatch, "sess-worker")
    _start(capsys, ws, store_root, "T-SRC")
    _submit(capsys, ws, store_root, "T-SRC", evidence_id)
    ws.use(monkeypatch, "sess-manager")
    _create_task(capsys, ws, store_root, "T-DST", allowed="src/transfer/**")
    _, payload = _fail(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "resolve",
            "T-SRC",
            "--result",
            "transfer",
            "--successor-task",
            "T-DST",
            "--successor-rev",
            "0",
            "--basis",
            "handoff",
        ),
        code=2,
        error_code="INPUT_GAP",
        rule="transfer_parameters_required",
    )
    assert "--recipient" in payload["error"]["details"]["missing"]
    assert _show(capsys, ws, store_root, "T-SRC")["task"]["open"] is True
    transferred = _ok(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "resolve",
            "T-SRC",
            "--result",
            "transfer",
            "--successor-task",
            "T-DST",
            "--successor-rev",
            "0",
            "--successor-scope",
            "src/transfer/**",
            "--recipient",
            "worker-1",
            "--recipient-confirmed",
            "--recipient-authorized",
            "--recipient-confirmation",
            "worker-1 explicitly accepts the remaining scope",
            "--scope-complete",
            "--basis",
            "handoff to successor",
            "--request-id",
            "transfer-1",
        ),
    )
    assert transferred["receipt"]["closed"] is True
    assert transferred["receipt"]["close_category"] == "transferred"
    assert transferred["receipt"]["result"] == "transferred"
    destination = _show(capsys, ws, store_root, "T-DST")["task"]
    assert destination["rev"] == 1 and destination["owner"] == "worker-1"

    # --- supersede: replacement verification required and reachable ----------
    _create_task(capsys, ws, store_root, "T-SUP", allowed="lib/sup/**")
    ws.use(monkeypatch, "sess-worker")
    _start(capsys, ws, store_root, "T-SUP")
    _submit(capsys, ws, store_root, "T-SUP", evidence_id)
    ws.use(monkeypatch, "sess-manager")
    _create_task(capsys, ws, store_root, "T-REP", allowed="lib/sup/**")
    _, payload = _fail(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "resolve",
            "T-SUP",
            "--result",
            "supersede",
            "--successor-task",
            "T-REP",
            "--successor-rev",
            "0",
            "--basis",
            "replaced",
        ),
        code=2,
        error_code="INPUT_GAP",
        rule="supersede_parameters_required",
    )
    assert "--replacement-verified" in payload["error"]["details"]["missing"]
    _, payload = _fail(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "resolve",
            "T-SUP",
            "--result",
            "supersede",
            "--successor-task",
            "T-REP",
            "--successor-rev",
            "0",
            "--replacement-verified",
            "--basis",
            "replaced",
        ),
        code=2,
        error_code="INPUT_GAP",
        rule="supersede_parameters_required",
    )
    assert "--verification-basis" in payload["error"]["details"]["missing"]
    superseded = _ok(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "resolve",
            "T-SUP",
            "--result",
            "supersede",
            "--successor-task",
            "T-REP",
            "--successor-rev",
            "0",
            "--replacement-verified",
            "--verification-basis",
            "replacement delivered and verified",
            "--basis",
            "verified replacement",
            "--request-id",
            "supersede-1",
        ),
    )
    assert superseded["receipt"]["closed"] is True
    assert superseded["receipt"]["close_category"] == "superseded"
    assert superseded["receipt"]["result"] == "superseded"
    replacement = _show(capsys, ws, store_root, "T-REP")["task"]
    assert replacement["rev"] == 1

    # Option/result mismatch is refused without touching state.
    _, payload = _fail(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "resolve",
            "T-REP",
            "--result",
            "accept",
            "--recipient",
            "worker-1",
            "--basis",
            "wrong option",
        ),
        code=2,
        error_code="INPUT_GAP",
        rule="resolve_option_result_mismatch",
    )
    assert payload["error"]["details"]["option"] == "--recipient"


def test_resolve_escalation_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _make_workspace(tmp_path, "proj-f1-esc")
    store_root = ws.store_root
    ws.use(monkeypatch, "sess-worker")
    _ok(capsys, _args(ws, store_root, "worker", "r5", "state", "init", owner="worker-1"))
    evidence_id = _stage_evidence(capsys, ws, store_root)
    ws.use(monkeypatch, "sess-manager")
    _create_task(capsys, ws, store_root, "T-ESC")
    ws.use(monkeypatch, "sess-worker")
    _start(capsys, ws, store_root, "T-ESC")
    _submit(capsys, ws, store_root, "T-ESC", evidence_id)

    # Normal rework requires a real target session anchor and new session id.
    ws.use(monkeypatch, "sess-manager")
    _fail(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "resolve",
            "T-ESC",
            "--result",
            "rework",
            "--basis",
            "findings round 0",
        ),
        code=2,
        error_code="INPUT_GAP",
        rule="new_session_required",
    )
    ws.worker_anchor("sess-worker-r1")
    ws.use(monkeypatch, "sess-worker")
    _fail(
        capsys,
        _args(
            ws,
            store_root,
            "worker",
            "r5",
            "task",
            "resolve",
            "T-ESC",
            "--result",
            "rework",
            "--new-session-id",
            "sess-worker-r1",
            "--basis",
            "worker cannot rework",
            owner="worker-1",
        ),
        code=3,
        error_code="DENIED",
        rule="role_required",
    )
    ws.use(monkeypatch, "sess-manager")
    first = _ok(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "resolve",
            "T-ESC",
            "--result",
            "rework",
            "--new-session-id",
            "sess-worker-r1",
            "--basis",
            "findings round 0",
            "--request-id",
            "rework-1",
        ),
    )
    assert first["receipt"]["status"] == "rework"
    assert first["receipt"]["lease"]["round"] == 1
    assert first["task"]["current_round"] == 1

    # manager_override is refused while not escalated.
    _fail(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "resolve",
            "T-ESC",
            "--result",
            "rework",
            "--manager-override",
            "--new-session-id",
            "sess-worker-r1",
            "--basis",
            "premature override",
        ),
        code=4,
        error_code="CONFLICT",
        rule="manager_override_requires_escalation",
    )

    ws.use(monkeypatch, "sess-worker-r1")
    _submit(capsys, ws, store_root, "T-ESC", evidence_id, request_id="submit-r1")
    ws.worker_anchor("sess-worker-r2")
    ws.use(monkeypatch, "sess-manager")
    second = _ok(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "resolve",
            "T-ESC",
            "--result",
            "rework",
            "--new-session-id",
            "sess-worker-r2",
            "--basis",
            "findings round 1",
            "--request-id",
            "rework-2",
        ),
    )
    assert second["receipt"]["status"] == "rework"
    assert second["receipt"]["lease"]["round"] == 2
    ws.use(monkeypatch, "sess-worker-r2")
    _submit(capsys, ws, store_root, "T-ESC", evidence_id, request_id="submit-r2")

    # Third rework escalates without issuing a new lease/session.
    ws.use(monkeypatch, "sess-manager")
    escalated = _ok(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "resolve",
            "T-ESC",
            "--result",
            "rework",
            "--basis",
            "findings round 2",
            "--request-id",
            "rework-3",
        ),
    )
    assert escalated["receipt"]["status"] == "escalated"
    assert escalated["receipt"]["escalated"] is True
    assert escalated["task"]["result"] == "escalated"
    assert escalated["receipt"].get("lease") is None

    # Escalated task cannot rework without explicit Manager override.
    _fail(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "resolve",
            "T-ESC",
            "--result",
            "rework",
            "--new-session-id",
            "sess-worker-r2",
            "--basis",
            "no override",
        ),
        code=4,
        error_code="CONFLICT",
        rule="escalation_manager_decision",
    )

    # Manager override explicitly opens another round with a bound target session.
    ws.worker_anchor("sess-worker-r3")
    reopened = _ok(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "resolve",
            "T-ESC",
            "--result",
            "rework",
            "--manager-override",
            "--new-session-id",
            "sess-worker-r3",
            "--basis",
            "manager authorizes another round",
            "--request-id",
            "rework-override-1",
        ),
    )
    assert reopened["receipt"]["status"] == "rework"
    assert reopened["receipt"]["lease"]["round"] == 3
    assert reopened["task"]["current_round"] == 3
    assert reopened["task"]["result"] == "rework"

    # Unknown target session anchor is refused (no implicit session creation).
    ws.use(monkeypatch, "sess-worker-r3")
    _submit(capsys, ws, store_root, "T-ESC", evidence_id, request_id="submit-r3")
    ws.use(monkeypatch, "sess-manager")
    _, payload = _fail(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "resolve",
            "T-ESC",
            "--result",
            "rework",
            "--new-session-id",
            "sess-missing-target",
            "--basis",
            "unknown target",
        ),
        code=3,
        error_code="DENIED",
        rule="target_anchor_missing",
    )
    assert payload["error"]["alternative"]


# ---------------------------------------------------------------------------
# F2 · real untracked state + round registration/ownership
# ---------------------------------------------------------------------------


def test_submit_untracked_ownership_and_round_attribution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _make_workspace(tmp_path, "proj-f2")
    store_root = ws.store_root
    # Initialize a real git worktree for tracked-file detection (no commit).
    init = subprocess.run(
        ["git", "-C", str(ws.project), "init", "-q"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert init.returncode == 0, init.stderr
    ws.use(monkeypatch, "sess-worker")
    _ok(capsys, _args(ws, store_root, "worker", "r5", "state", "init", owner="worker-1"))
    evidence_id = _stage_evidence(capsys, ws, store_root)

    # Tracked file (staged in git index) submits without untracked registration.
    tracked_path = _write_project_file(ws, "trk/tracked.py", b"tracked = True\n")
    add = subprocess.run(
        ["git", "-C", str(ws.project), "add", "trk/tracked.py"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert add.returncode == 0, add.stderr
    assert tracked_path.is_file()
    ws.use(monkeypatch, "sess-manager")
    _create_task(capsys, ws, store_root, "T-TRK", allowed="trk/**")
    ws.use(monkeypatch, "sess-worker")
    _start(capsys, ws, store_root, "T-TRK")
    tracked_submit = _submit(
        capsys, ws, store_root, "T-TRK", evidence_id, files=("trk/tracked.py",)
    )
    tracked_file = tracked_submit["receipt"]["submission"]["files"][0]
    assert tracked_file["path"] == "trk/tracked.py"
    assert tracked_file["tracked"] is True

    # Real untracked file without registration is refused.
    ws.use(monkeypatch, "sess-manager")
    _create_task(capsys, ws, store_root, "T-U", allowed="src/u/**")
    ws.use(monkeypatch, "sess-worker")
    lease_u = _start(capsys, ws, store_root, "T-U")["lease"]
    _write_project_file(ws, "src/u/new.py", b"v1")
    _, payload = _fail(
        capsys,
        _args(
            ws,
            store_root,
            "worker",
            "r5",
            "task",
            "submit",
            "T-U",
            "--evidence",
            evidence_id,
            "--file",
            "src/u/new.py",
            "--owner",
            "worker-1",
            owner="worker-1",
        ),
        code=3,
        error_code="DENIED",
    )
    denied = payload["error"]["details"]["denied"]
    assert any(item["code"] == "UNTRACKED_UNREGISTERED" for item in denied)
    shown = _show(capsys, ws, store_root, "T-U", role="worker", owner="worker-1")
    assert shown["task"]["rev"] == 0
    assert shown["activeLease"]["lease_id"] == lease_u["lease_id"]

    # Registered untracked first creation is accepted and persisted as untracked.
    first = _submit(
        capsys,
        ws,
        store_root,
        "T-U",
        evidence_id,
        files=("src/u/new.py",),
        extra=("--round-registration", "src/u/new.py"),
        request_id="submit-u-round0",
    )
    file_record = first["receipt"]["submission"]["files"][0]
    assert file_record["path"] == "src/u/new.py"
    assert file_record["tracked"] is False
    assert file_record["change"] == "added"
    assert file_record["origin_round"] == 0
    assert file_record["current_round"] == 0

    # Rework round 1 edits the first-round untracked file without re-registration.
    ws.worker_anchor("sess-worker-r1")
    ws.use(monkeypatch, "sess-manager")
    rework = _ok(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "resolve",
            "T-U",
            "--result",
            "rework",
            "--new-session-id",
            "sess-worker-r1",
            "--basis",
            "rework finds missing tests",
            "--request-id",
            "rework-u-1",
        ),
    )
    assert rework["receipt"]["status"] == "rework"
    ws.use(monkeypatch, "sess-worker-r1")
    _write_project_file(ws, "src/u/new.py", b"v2")
    rework_submit = _submit(
        capsys,
        ws,
        store_root,
        "T-U",
        evidence_id,
        files=("src/u/new.py",),
        request_id="submit-u-round1",
    )
    reworked = rework_submit["receipt"]["submission"]["files"][0]
    assert reworked["tracked"] is False
    assert reworked["origin_round"] == 0
    assert reworked["current_round"] == 1
    assert reworked["change"] == "modified"

    # Cross-task untracked ownership is exclusive even with current registration.
    ws.use(monkeypatch, "sess-manager")
    _create_task(capsys, ws, store_root, "T-OWN", allowed="own/**")
    ws.use(monkeypatch, "sess-worker")
    _start(capsys, ws, store_root, "T-OWN")
    _write_project_file(ws, "own/owned.py", b"owned-v1")
    _submit(
        capsys,
        ws,
        store_root,
        "T-OWN",
        evidence_id,
        files=("own/owned.py",),
        extra=("--round-registration", "own/owned.py"),
        request_id="submit-owner",
    )
    ws.use(monkeypatch, "sess-manager")
    accepted_owner = _ok(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "resolve",
            "T-OWN",
            "--result",
            "accept",
            "--revision",
            "1",
            "--basis",
            "accepted for ownership isolation test",
            "--request-id",
            "accept-owner",
        ),
    )
    assert accepted_owner["receipt"]["closed"] is True
    _create_task(capsys, ws, store_root, "T-CLAIM", allowed="own/**")
    ws.use(monkeypatch, "sess-worker")
    _start(capsys, ws, store_root, "T-CLAIM")
    _write_project_file(ws, "own/owned.py", b"owned-v2")
    _, payload = _fail(
        capsys,
        _args(
            ws,
            store_root,
            "worker",
            "r5",
            "task",
            "submit",
            "T-CLAIM",
            "--evidence",
            evidence_id,
            "--file",
            "own/owned.py",
            "--round-registration",
            "own/owned.py",
            "--owner",
            "worker-1",
            owner="worker-1",
        ),
        code=3,
        error_code="DENIED",
    )
    denied = payload["error"]["details"]["denied"]
    assert any(item["code"] == "OTHER_TASK_EXCLUSIVE" for item in denied)
    claim_after = _show(capsys, ws, store_root, "T-CLAIM", role="worker", owner="worker-1")
    assert claim_after["task"]["rev"] == 0
    assert claim_after["activeLease"] is not None

    # Explicit metadata contradicting persisted ownership is refused fail-closed.
    _, payload = _fail(
        capsys,
        _args(
            ws,
            store_root,
            "worker",
            "r5",
            "task",
            "submit",
            "T-CLAIM",
            "--evidence",
            evidence_id,
            "--file",
            "own/owned.py",
            "--first-created-by-task",
            "T-CLAIM",
            "--owner",
            "worker-1",
            owner="worker-1",
        ),
        code=4,
        error_code="CONFLICT",
        rule="ownership_conflict",
    )
    assert payload["error"]["details"]["derived"] == "T-OWN"

    # Ignored artifacts and ambiguous owners are denied with actionable codes.
    _write_project_file(ws, "own/ignored.py", b"ignored")
    _, payload = _fail(
        capsys,
        _args(
            ws,
            store_root,
            "worker",
            "r5",
            "task",
            "submit",
            "T-CLAIM",
            "--evidence",
            evidence_id,
            "--file",
            "own/ignored.py",
            "--round-registration",
            "own/ignored.py",
            "--ignored",
            "--owner",
            "worker-1",
            owner="worker-1",
        ),
        code=3,
        error_code="DENIED",
    )
    denied = payload["error"]["details"]["denied"]
    assert any(item["code"] == "IGNORED_ARTIFACT" for item in denied)
    _write_project_file(ws, "own/ambig.py", b"ambig")
    _, payload = _fail(
        capsys,
        _args(
            ws,
            store_root,
            "worker",
            "r5",
            "task",
            "submit",
            "T-CLAIM",
            "--evidence",
            evidence_id,
            "--file",
            "own/ambig.py",
            "--round-registration",
            "own/ambig.py",
            "--ambiguous-owner",
            "T-OWN",
            "--owner",
            "worker-1",
            owner="worker-1",
        ),
        code=3,
        error_code="DENIED",
    )
    denied = payload["error"]["details"]["denied"]
    assert any(item["code"] == "OWNERSHIP_AMBIGUOUS" for item in denied)


# ---------------------------------------------------------------------------
# F3 · evidence stage/fetch path boundaries are also asserted in N3 test_scope
# ---------------------------------------------------------------------------


def test_evidence_boundaries_positive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _make_workspace(tmp_path, "proj-f3")
    store_root = ws.store_root
    ws.use(monkeypatch, "sess-worker")
    _ok(capsys, _args(ws, store_root, "worker", "r5", "state", "init", owner="worker-1"))
    data = b"boundary-positive-evidence"
    inside = _write_project_file(ws, "src/inside.txt", data)
    stage = _ok(
        capsys,
        _args(
            ws,
            store_root,
            "worker",
            "r5",
            "evidence",
            "stage",
            str(inside),
            "--candidate",
            "cand-f3",
            "--media",
            "text/plain",
            "--request-id",
            "ev-f3-1",
            owner="worker-1",
        ),
    )
    attach = _ok(
        capsys,
        _args(
            ws,
            store_root,
            "worker",
            "r5",
            "evidence",
            "attach",
            stage["uploadId"],
            "--object-version",
            stage["digest"],
            "--expected-rev",
            str(stage["indexRev"]),
            owner="worker-1",
        ),
    )
    fetched = _ok(
        capsys,
        _args(
            ws,
            store_root,
            "worker",
            "r5",
            "evidence",
            "fetch",
            attach["evidenceId"],
            "--purpose",
            "verify",
            "--range",
            "full",
            "--output",
            "ok/out.bin",
            owner="worker-1",
        ),
    )
    exports = store_root / "projects" / ws.project_id / "exports"
    assert fetched["outputRoot"] == str(exports.resolve())
    assert (exports / "ok" / "out.bin").read_bytes() == data
    assert fetched["writtenBytes"] == len(data)
    assert Path(fetched["outputPath"]).is_relative_to(store_root.resolve())

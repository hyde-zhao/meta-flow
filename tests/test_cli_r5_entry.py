"""R5 CLI entry acceptance, security nodes and compatibility evidence.

Security card R5-P3-T026 negative-matrix nodes (T026-TaskFlow.yaml):
- N1 ``test_binding``  — 无真实绑定、错项目、旧会话重写
- N2 ``test_state``    — 跨进程、并发/重试、旧轮旧会话、缺证回退
- N3 ``test_scope``    — 跨项目查询、伪造证据、越权、外部受众拒绝

All fixtures live in isolated temporary directories (``tmp_path``); tests
never write to the real workspace or production ``~/.meta-flow`` and never
create real session anchors (only isolated fixture YAML files under the temp
workspace root, read by production code through ``roles.read_anchor``).
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml

from meta_flow import cli, cli_r5, roles
from meta_flow.cli import main
from meta_flow.goal_view import (
    Capability,
    DecisionOption,
    DecisionRecord,
    Goal,
    Requirement,
)
from meta_flow.state_store import StateStore, digest_of

REPO_ROOT = Path(__file__).resolve().parents[1]
REAL_WORKSPACE = REPO_ROOT.parent
SRC_DIR = REPO_ROOT / "src"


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
    project_kind: str = "production",
    install_scope: str = "subproject",
    delivery: str = "demo",
    source: str = "session-start",
    session_id_in_file: str | None = None,
    filename: str | None = None,
    actor: str | None = None,
) -> Path:
    """Write an isolated fixture anchor inside tmp workspace (never real)."""
    root_resolved = workspace_root.resolve()
    assert not root_resolved.is_relative_to(REAL_WORKSPACE), "test anchor must stay isolated"
    target = (
        workspace_root / roles.ANCHOR_DIR / filename
        if filename
        else _anchor_file(workspace_root, sid)
    )
    assert target.resolve().is_relative_to(root_resolved)
    data = {
        "schema": 3,
        "actor_id": actor or f"{role}-1",
        "role": role,
        "root": str(root_path.resolve()),
        "cwd": str(root_path.resolve()),
        "workspace_root": str(root_resolved),
        "contract_dir": str(contract.resolve()),
        "project_id": project_id,
        "project_kind": project_kind,
        "install_scope": install_scope,
        "delivery": delivery,
        "source": source,
        "session_id": session_id_in_file if session_id_in_file is not None else sid,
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

    def worker_anchor(
        self,
        sid: str = "sess-worker",
        *,
        root_path: Path | None = None,
        project_id: str | None = None,
        **overrides: Any,
    ) -> Path:
        return _write_anchor(
            self.root,
            role="worker",
            root_path=root_path or self.project,
            contract=self.contract,
            project_id=project_id or self.project_id,
            sid=sid,
            install_scope="subproject",
            **overrides,
        )

    def manager_anchor(
        self,
        sid: str = "sess-manager",
        *,
        root_path: Path | None = None,
        project_id: str | None = None,
        **overrides: Any,
    ) -> Path:
        return _write_anchor(
            self.root,
            role="manager",
            root_path=root_path or self.contract,
            contract=self.contract,
            project_id=project_id or self.project_id,
            sid=sid,
            install_scope="contract",
            **overrides,
        )

    def use(self, monkeypatch: pytest.MonkeyPatch, sid: str) -> None:
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)
        monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
        monkeypatch.delenv("CODEX_SESSION_ID", raising=False)
        monkeypatch.delenv("MF_ROLE", raising=False)
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv("META_FLOW_HOME", str(self.home / ".meta-flow"))

    def proc_env(self, sid: str) -> dict[str, str]:
        env = dict(os.environ)
        env["CLAUDE_CODE_SESSION_ID"] = sid
        for key in ("CODEX_THREAD_ID", "CODEX_SESSION_ID", "MF_ROLE"):
            env.pop(key, None)
        env["HOME"] = str(self.home)
        env["META_FLOW_HOME"] = str(self.home / ".meta-flow")
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(SRC_DIR) + (os.pathsep + existing if existing else "")
        return env


def _make_workspace(
    tmp_path: Path,
    project_id: str,
    *,
    name: str = "ws",
    anchors: bool = True,
) -> Workspace:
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
        {"project": {"id": project_id, "name": "R5 Isolated Demo", "kind": "production"}},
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
    if anchors:
        ws.worker_anchor()
        ws.manager_anchor()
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


def _proc(
    ws: Workspace,
    sid: str,
    args: list[str],
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "meta_flow.cli", *args],
        cwd=str(REPO_ROOT),
        env=ws.proc_env(sid),
        capture_output=True,
        text=True,
        check=False,
    )


def _proc_ok(proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    assert proc.returncode == 0, (
        f"expected rc=0, got {proc.returncode}; stdout={proc.stdout!r}; stderr={proc.stderr!r}"
    )
    return json.loads(proc.stdout)


def _proc_fail(
    proc: subprocess.CompletedProcess[str],
    *,
    code: int | None = None,
    error_code: str | None = None,
    rule: str | None = None,
) -> dict[str, Any]:
    assert proc.returncode != 0, f"expected failure; stdout={proc.stdout!r}"
    if code is not None:
        assert proc.returncode == code, (
            f"expected rc={code}, got {proc.returncode}; stderr={proc.stderr!r}"
        )
    payload = json.loads(proc.stderr)
    assert payload["ok"] is False
    error = payload["error"]
    if error_code is not None:
        assert error["code"] == error_code, payload
    if rule is not None:
        assert error.get("rule") == rule, payload
    return payload


def _write_project_file(ws: Workspace, relative: str, data: bytes) -> Path:
    target = ws.project / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


def _stage_and_attach(
    capsys: pytest.CaptureFixture[str],
    ws: Workspace,
    store_root: Path,
    *,
    role: str,
    sid: str,
    owner: str,
    relative: str,
    data: bytes,
    candidate: str = "cand-1",
    request_id: str = "ev-stage-1",
) -> dict[str, Any]:
    _write_project_file(ws, relative, data)
    stage = _ok(
        capsys,
        _args(
            ws,
            store_root,
            role,
            "r5",
            "evidence",
            "stage",
            relative,
            "--candidate",
            candidate,
            "--media",
            "text/plain",
            "--summary",
            "R5 evidence",
            "--request-id",
            request_id,
            owner=owner,
        ),
    )
    attach = _ok(
        capsys,
        _args(
            ws,
            store_root,
            role,
            "r5",
            "evidence",
            "attach",
            stage["uploadId"],
            "--object-version",
            stage["digest"],
            "--expected-rev",
            str(stage["indexRev"]),
            owner=owner,
        ),
    )
    assert attach["status"] == "verified"
    return attach


# ---------------------------------------------------------------------------
# N1 · 授权来源 (test_binding)
# ---------------------------------------------------------------------------


def test_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _make_workspace(tmp_path, "proj-n1", anchors=False)
    project_home_rel = Path("projects") / ws.project_id

    # 1) No real SessionStart anchor -> DENIED, zero private state written.
    ws.use(monkeypatch, "sess-missing-anchor")
    private_missing = tmp_path / "n1-private-missing"
    _fail(
        capsys,
        _args(ws, private_missing, "worker", "r5", "task", "list", owner="worker-1"),
        code=3,
        error_code="DENIED",
        rule="session_anchor_missing",
    )
    assert not (private_missing / project_home_rel).exists()

    # 2) Anchor bound to another project -> DENIED, zero private state written.
    ws.worker_anchor("sess-wrong-project", project_id="other-project")
    ws.use(monkeypatch, "sess-wrong-project")
    private_wrong = tmp_path / "n1-private-wrong"
    _, payload = _fail(
        capsys,
        _args(ws, private_wrong, "worker", "r5", "task", "list", owner="worker-1"),
        code=3,
        error_code="DENIED",
    )
    assert "mismatch" in payload["error"]["message"] or payload["error"].get("rule") == "anchor_invalid"
    assert not (private_wrong / project_home_rel).exists()

    # 3) Valid host SessionStart anchor -> allowed; anchor bytes stay read-only.
    worker_anchor = ws.worker_anchor("sess-valid")
    manager_anchor = ws.manager_anchor("sess-manager")
    before = {path: path.read_bytes() for path in (worker_anchor, manager_anchor)}
    anchors_dir = ws.root / roles.ANCHOR_DIR
    before_names = sorted(path.name for path in anchors_dir.iterdir())
    ws.use(monkeypatch, "sess-valid")
    private_ok = tmp_path / "n1-private-ok"
    ok = _ok(
        capsys,
        _args(ws, private_ok, "worker", "r5", "task", "list", owner="worker-1"),
    )
    assert ok["ok"] is True and ok["tasks"] == []
    assert (private_ok / project_home_rel / "state" / "task_flow.sqlite").is_file()
    again = _ok(
        capsys,
        _args(ws, private_ok, "worker", "r5", "state", "info", owner="worker-1"),
    )
    assert again["session"]["source"] == "session-start"
    assert {path: path.read_bytes() for path in (worker_anchor, manager_anchor)} == before
    assert sorted(path.name for path in anchors_dir.iterdir()) == before_names

    # 4) Anchor root differs from --project-dir -> DENIED.
    ws.worker_anchor("sess-wrong-root", root_path=ws.contract)
    ws.use(monkeypatch, "sess-wrong-root")
    private_wrong_root = tmp_path / "n1-private-wrong-root"
    _fail(
        capsys,
        _args(ws, private_wrong_root, "worker", "r5", "task", "list", owner="worker-1"),
        code=3,
        error_code="DENIED",
        rule="anchor_root_mismatch",
    )
    assert not (private_wrong_root / project_home_rel).exists()

    # 5) Old session id reused in a new session -> missing anchor, DENIED.
    ws.worker_anchor("sess-old")
    ws.use(monkeypatch, "sess-new")
    private_old = tmp_path / "n1-private-old"
    _fail(
        capsys,
        _args(ws, private_old, "worker", "r5", "task", "list", owner="worker-1"),
        code=3,
        error_code="DENIED",
        rule="session_anchor_missing",
    )
    assert not (private_old / project_home_rel).exists()

    # 6) Rewritten anchor file whose session_id differs from host session -> DENIED.
    ws.worker_anchor("sess-current", session_id_in_file="sess-stale")
    ws.use(monkeypatch, "sess-current")
    private_stale = tmp_path / "n1-private-stale"
    _fail(
        capsys,
        _args(ws, private_stale, "worker", "r5", "task", "list", owner="worker-1"),
        code=3,
        error_code="DENIED",
        rule="session_anchor_mismatch",
    )
    assert not (private_stale / project_home_rel).exists()

    # 7) user-tty role switch is not a trusted R5 session source.
    _write_anchor(
        ws.root,
        role="worker",
        root_path=ws.project,
        contract=ws.contract,
        project_id=ws.project_id,
        sid="user-tty",
        source="user-tty",
        filename="user-tty.yaml",
    )
    ws.use(monkeypatch, "sess-without-session-anchor")
    private_tty = tmp_path / "n1-private-tty"
    _fail(
        capsys,
        _args(ws, private_tty, "worker", "r5", "task", "list", owner="worker-1"),
        code=3,
        error_code="DENIED",
        rule="session_anchor_not_host",
    )
    assert not (private_tty / project_home_rel).exists()

    # 8) Self-reported role/session CLI flags are not accepted at all.
    for flag in (["--role", "manager"], ["--session-id", "sess-fake"]):
        with pytest.raises(SystemExit) as excinfo:
            main(
                _args(ws, private_ok, "worker", "r5", "task", "list", *flag)
            )
        assert excinfo.value.code == 2


# ---------------------------------------------------------------------------
# N2 · 写点唯一 (test_state)
# ---------------------------------------------------------------------------


def test_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _make_workspace(tmp_path, "proj-n2")
    store_root = ws.store_root

    # Home must be explicitly activated; task writes before activation cannot
    # obtain a lease and cannot be initialized over existing business rows.
    ws_early = _make_workspace(tmp_path, "proj-n2-early", name="ws-early")
    ws_early.use(monkeypatch, "sess-manager")
    _ok(
        capsys,
        _args(
            ws_early,
            ws_early.store_root,
            "manager",
            "r5",
            "task",
            "create",
            "--task-id",
            "T-EARLY",
            "--title",
            "未激活写点",
            "--allowed-path",
            "src/**",
        ),
    )
    ws_early.use(monkeypatch, "sess-worker")
    _, payload = _fail(
        capsys,
        _args(
            ws_early,
            ws_early.store_root,
            "worker",
            "r5",
            "task",
            "start",
            "T-EARLY",
            "--owner",
            "worker-1",
        ),
        code=3,
        error_code="DENIED",
    )
    assert payload["error"]["details"].get("authority_code") == "HOME_NOT_ACTIVE"
    _fail(
        capsys,
        _args(ws_early, ws_early.store_root, "worker", "r5", "state", "init", owner="worker-1"),
        code=4,
        error_code="CONFLICT",
        rule="empty_business_required",
    )

    # Positive: explicit init is idempotent and creates the private DB path.
    ws.use(monkeypatch, "sess-worker")
    init = _ok(capsys, _args(ws, store_root, "worker", "r5", "state", "init", owner="worker-1"))
    assert init["initialized"] is True
    assert init["authority"]["state"] == "active"
    expected_db = store_root / "projects" / ws.project_id / "state" / "task_flow.sqlite"
    assert Path(init["paths"]["taskFlowDbPath"]) == expected_db
    assert expected_db.is_file()
    init_again = _ok(capsys, _args(ws, store_root, "worker", "r5", "state", "init", owner="worker-1"))
    assert init_again["initialized"] is False

    ws.use(monkeypatch, "sess-manager")
    created = _ok(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "create",
            "--task-id",
            "T1",
            "--title",
            "写点唯一任务",
            "--allowed-path",
            "src/**",
            "--scope-path",
            "src/**",
            "--verify-scope",
            "src/**",
        ),
    )
    assert created["task"]["rev"] == 0
    _fail(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "create",
            "--task-id",
            "T1",
            "--title",
            "重复创建",
        ),
        code=4,
        error_code="CONFLICT",
    )

    # Worker acquires the unique lease; retry with the same request id is
    # idempotent across opens, while a competing claim is denied (LEASE_HELD).
    ws.use(monkeypatch, "sess-worker")
    _, wrong_round = _fail(
        capsys,
        _args(
            ws,
            store_root,
            "worker",
            "r5",
            "task",
            "start",
            "T1",
            "--round",
            "1",
            "--owner",
            "worker-1",
            owner="worker-1",
        ),
    )
    assert wrong_round["error"]["code"] in {"CONFLICT", "DENIED", "STALE"}
    start_args = _args(
        ws,
        store_root,
        "worker",
        "r5",
        "task",
        "start",
        "T1",
        "--owner",
        "worker-1",
        "--request-id",
        "claim-1",
        owner="worker-1",
    )
    lease1 = _ok(capsys, start_args)["lease"]
    retry = _ok(capsys, start_args)["lease"]
    assert retry["lease_id"] == lease1["lease_id"]
    assert retry["fence"] == lease1["fence"]
    ws.worker_anchor("sess-second", actor="worker-2")
    ws.use(monkeypatch, "sess-second")
    _, leaked = _fail(
        capsys,
        _args(
            ws,
            store_root,
            "worker",
            "r5",
            "task",
            "start",
            "T1",
            "--owner",
            "worker-2",
            owner="worker-2",
        ),
        code=4,
        error_code="CONFLICT",
    )
    assert leaked["error"]["details"].get("authority_code") == "LEASE_HELD"
    ws.use(monkeypatch, "sess-worker")
    shown = _ok(
        capsys,
        _args(ws, store_root, "worker", "r5", "task", "show", "T1", owner="worker-1"),
    )
    assert shown["activeLease"]["lease_id"] == lease1["lease_id"]

    # Real ArtifactStore evidence write + read + task binding.
    evidence_bytes = b"R5 N2 evidence bytes"
    attached = _stage_and_attach(
        capsys,
        ws,
        store_root,
        role="worker",
        sid="sess-worker",
        owner="worker-1",
        relative="src/a.py",
        data=evidence_bytes,
    )
    evidence_id = attached["evidenceId"]
    state = _ok(
        capsys,
        _args(ws, store_root, "worker", "r5", "evidence", "state", evidence_id, owner="worker-1"),
    )
    assert state["state"]["verified"] is True
    exports_dir = store_root / "projects" / ws.project_id / "exports"
    out_file = exports_dir / "n2-fetched.bin"
    fetched = _ok(
        capsys,
        _args(
            ws,
            store_root,
            "worker",
            "r5",
            "evidence",
            "fetch",
            evidence_id,
            "--purpose",
            "verify",
            "--range",
            "full",
            "--output",
            "n2-fetched.bin",
            owner="worker-1",
        ),
    )
    assert fetched["fetch"]["verified"] is True
    assert fetched["outputPath"] == str(out_file.resolve())
    assert fetched["outputRoot"] == str(exports_dir.resolve())
    assert out_file.read_bytes() == evidence_bytes

    # Stale revision and missing evidence are refused with zero task writes
    # and no fallback to legacy state files.
    _fail(
        capsys,
        _args(
            ws,
            store_root,
            "worker",
            "r5",
            "task",
            "submit",
            "T1",
            "--revision",
            "5",
            "--evidence",
            evidence_id,
            "--file",
            "src/a.py",
            "--round-registration",
            "src/a.py",
            owner="worker-1",
        ),
        code=4,
        error_code="STALE",
    )
    _fail(
        capsys,
        _args(
            ws,
            store_root,
            "worker",
            "r5",
            "task",
            "submit",
            "T1",
            "--revision",
            "0",
            "--evidence",
            "missing-evidence",
            owner="worker-1",
        ),
        code=1,
        error_code="MISSING",
        rule="evidence_verified_required",
    )
    still = _ok(
        capsys,
        _args(ws, store_root, "worker", "r5", "task", "show", "T1", owner="worker-1"),
    )
    assert still["task"]["rev"] == 0
    assert still["activeLease"]["lease_id"] == lease1["lease_id"]

    submitted = _ok(
        capsys,
        _args(
            ws,
            store_root,
            "worker",
            "r5",
            "task",
            "submit",
            "T1",
            "--revision",
            "0",
            "--evidence",
            evidence_id,
            "--file",
            "src/a.py",
            "--round-registration",
            "src/a.py",
            "--request-id",
            "submit-1",
            "--owner",
            "worker-1",
            owner="worker-1",
        ),
    )
    assert submitted["receipt"]["status"] == "submitted"
    assert submitted["task"]["rev"] == 1
    assert submitted["task"]["result"] == "submitted"
    records = _ok(
        capsys,
        _args(ws, store_root, "worker", "r5", "task", "records", "--task-id", "T1", owner="worker-1"),
    )
    assert len(records["records"]) == 1
    record = records["records"][0]
    assert record["task_id"] == "T1" and record["receipt_state"] == "valid"
    assert record["artifact_digest"]

    # Cross-process restart: a new CLI process reads the persisted task and
    # StateStore snapshot rows (reopen readback).
    show_proc = _proc(
        ws,
        "sess-worker",
        _args(ws, store_root, "worker", "r5", "task", "show", "T1", owner="worker-1"),
    )
    persisted = _proc_ok(show_proc)
    assert persisted["task"]["rev"] == 1 and persisted["task"]["result"] == "submitted"
    snap_proc = _proc(
        ws,
        "sess-worker",
        _args(ws, store_root, "worker", "r5", "state", "snapshot", owner="worker-1"),
    )
    snapshot = _proc_ok(snap_proc)["snapshot"]
    kinds = {row["kind"] for row in snapshot["rows"]}
    assert "task_flow_task" in kinds and "task_flow_submission_receipt" in kinds

    # Old session cannot write under the lease minted for another session.
    ws.use(monkeypatch, "sess-manager")
    _ok(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "create",
            "--task-id",
            "T2",
            "--title",
            "异常关闭任务",
            "--allowed-path",
            "tests/**",
            "--scope-path",
            "tests/**",
            "--verify-scope",
            "tests/**",
        ),
    )
    ws.use(monkeypatch, "sess-worker")
    lease2 = _ok(
        capsys,
        _args(
            ws,
            store_root,
            "worker",
            "r5",
            "task",
            "start",
            "T2",
            "--owner",
            "worker-1",
            "--request-id",
            "claim-2",
            owner="worker-1",
        ),
    )["lease"]
    ws.worker_anchor("sess-worker-old", root_path=ws.project)
    _write_project_file(ws, "tests/b.py", b"T2 file")
    ws.use(monkeypatch, "sess-worker-old")
    _fail(
        capsys,
        _args(
            ws,
            store_root,
            "worker",
            "r5",
            "task",
            "submit",
            "T2",
            "--revision",
            "0",
            "--evidence",
            evidence_id,
            "--file",
            "tests/b.py",
            "--round-registration",
            "tests/b.py",
            "--owner",
            "worker-1",
            owner="worker-1",
        ),
        code=3,
        error_code="DENIED",
    )
    ws.use(monkeypatch, "sess-worker")
    still2 = _ok(
        capsys,
        _args(ws, store_root, "worker", "r5", "task", "show", "T2", owner="worker-1"),
    )
    assert still2["task"]["rev"] == 0
    assert still2["activeLease"]["lease_id"] == lease2["lease_id"]

    submitted2 = _ok(
        capsys,
        _args(
            ws,
            store_root,
            "worker",
            "r5",
            "task",
            "submit",
            "T2",
            "--revision",
            "0",
            "--evidence",
            evidence_id,
            "--file",
            "tests/b.py",
            "--round-registration",
            "tests/b.py",
            "--request-id",
            "submit-2",
            "--owner",
            "worker-1",
            owner="worker-1",
        ),
    )
    assert submitted2["receipt"]["status"] == "submitted"

    ws.use(monkeypatch, "sess-manager")
    cancel = _ok(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "resolve",
            "T2",
            "--result",
            "cancel",
            "--revision",
            "1",
            "--basis",
            "终止试点",
            "--remaining",
            "one open item",
            "--request-id",
            "resolve-cancel-2",
        ),
    )
    assert cancel["receipt"]["status"] == "awaiting_user"
    request_id = cancel["receipt"]["request"]["request_id"]
    closed = _ok(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "confirm-close",
            request_id,
            "--decision",
            "confirm",
            "--user-identity",
            "alice",
            "--quote",
            "确认终止",
            "--basis",
            "Manager 确认终止",
        ),
    )
    assert closed["receipt"]["closed"] is True
    assert closed["receipt"]["close_category"] == "abnormal_user_confirmed"
    assert closed["task"]["open"] is False
    _fail(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "resolve",
            "T2",
            "--result",
            "accept",
            "--revision",
            "2",
            "--basis",
            "closed test",
        ),
        code=4,
        error_code="TASK_CLOSED",
        rule="closed_rejects_commands",
    )

    # Corrupt store fails closed (UNCERTAIN), never falls back to legacy paths.
    ws_fault = _make_workspace(tmp_path, "proj-n2-fault", name="ws-fault")
    fault_db = ws_fault.store_root / "projects" / ws_fault.project_id / "state" / "task_flow.sqlite"
    fault_db.parent.mkdir(parents=True, exist_ok=True)
    fault_db.write_bytes(b"not a sqlite database")
    ws_fault.use(monkeypatch, "sess-worker")
    _fail(
        capsys,
        _args(ws_fault, ws_fault.store_root, "worker", "r5", "task", "list", owner="worker-1"),
        code=4,
        error_code="UNCERTAIN",
        rule="state_store_unavailable",
    )

    # R5 never writes legacy task/state files or modifies real anchors.
    assert not list(ws.root.rglob("TASK.yaml"))
    assert not (ws.contract / "state").exists()
    assert not (ws.project / "state").exists()
    assert not (ws_fault.root / "state").exists()
    assert not list(ws_fault.root.rglob("TASK.yaml"))


# ---------------------------------------------------------------------------
# N3 · 资源隔离 (test_scope)
# ---------------------------------------------------------------------------


def test_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws_a = _make_workspace(tmp_path, "proj-a", name="ws-a")
    ws_b = _make_workspace(tmp_path, "proj-b", name="ws-b")
    store_root = tmp_path / "scope-private"

    # Both projects initialize their own private state/DB (no shared state).
    for ws in (ws_a, ws_b):
        ws.use(monkeypatch, "sess-worker")
        _ok(capsys, _args(ws, store_root, "worker", "r5", "state", "init", owner="worker-1"))
    ws_a.use(monkeypatch, "sess-worker")
    info_a = _ok(capsys, _args(ws_a, store_root, "worker", "r5", "state", "info", owner="worker-1"))
    ws_b.use(monkeypatch, "sess-worker")
    info_b = _ok(capsys, _args(ws_b, store_root, "worker", "r5", "state", "info", owner="worker-1"))
    assert info_a["paths"]["taskFlowDbPath"] != info_b["paths"]["taskFlowDbPath"]
    assert ws_a.project_id in info_a["paths"]["taskFlowDbPath"]
    assert ws_b.project_id in info_b["paths"]["taskFlowDbPath"]

    ws_a.use(monkeypatch, "sess-manager")
    _ok(
        capsys,
        _args(
            ws_a,
            store_root,
            "manager",
            "r5",
            "task",
            "create",
            "--task-id",
            "T-A",
            "--title",
            "A 任务",
            "--allowed-path",
            "src/a/**",
        ),
    )
    ws_b.use(monkeypatch, "sess-manager")
    _ok(
        capsys,
        _args(
            ws_b,
            store_root,
            "manager",
            "r5",
            "task",
            "create",
            "--task-id",
            "T-B",
            "--title",
            "B 任务",
            "--allowed-path",
            "src/b/**",
        ),
    )
    ws_a.use(monkeypatch, "sess-worker")
    list_a = _ok(capsys, _args(ws_a, store_root, "worker", "r5", "task", "list", owner="worker-1"))
    assert [task["task_id"] for task in list_a["tasks"]] == ["T-A"]

    # Cross-project anchor: project A's session anchor cannot read project B.
    ws_a.worker_anchor("sess-only-a")
    ws_a.use(monkeypatch, "sess-only-a")
    _fail(
        capsys,
        _args(ws_b, store_root, "worker", "r5", "task", "list", owner="worker-1"),
        code=3,
        error_code="DENIED",
    )
    copied = _anchor_file(ws_b.root, "sess-only-a")
    copied.parent.mkdir(parents=True, exist_ok=True)
    copied.write_bytes(_anchor_file(ws_a.root, "sess-only-a").read_bytes())
    try:
        _, payload = _fail(
            capsys,
            _args(ws_b, store_root, "worker", "r5", "task", "list", owner="worker-1"),
            code=3,
            error_code="DENIED",
        )
        assert payload["error"].get("rule") == "anchor_invalid"
    finally:
        copied.unlink()
    ws_b.use(monkeypatch, "sess-manager")
    list_b = _ok(capsys, _args(ws_b, store_root, "manager", "r5", "task", "list"))
    assert [task["task_id"] for task in list_b["tasks"]] == ["T-B"]

    # Evidence isolation and forged/tampered content fail closed.
    ws_a.use(monkeypatch, "sess-worker")
    _ok(
        capsys,
        _args(
            ws_a,
            store_root,
            "worker",
            "r5",
            "task",
            "start",
            "T-A",
            "--owner",
            "worker-1",
            "--request-id",
            "claim-a",
            owner="worker-1",
        ),
    )
    data = b"project-A-evidence"
    attached = _stage_and_attach(
        capsys,
        ws_a,
        store_root,
        role="worker",
        sid="sess-worker",
        owner="worker-1",
        relative="src/a/x.py",
        data=data,
        candidate="cand-a",
        request_id="ev-a-1",
    )
    evidence_id = attached["evidenceId"]
    _fail(
        capsys,
        _args(
            ws_a,
            store_root,
            "worker",
            "r5",
            "evidence",
            "fetch",
            f"artifact://{ws_b.project_id}/{evidence_id}",
            "--purpose",
            "cross-project",
            "--range",
            "full",
            owner="worker-1",
        ),
        code=3,
        error_code="CROSS_PROJECT",
    )
    ws_b.use(monkeypatch, "sess-manager")
    _fail(
        capsys,
        _args(
            ws_b,
            store_root,
            "manager",
            "r5",
            "evidence",
            "fetch",
            evidence_id,
            "--purpose",
            "other-project",
            owner="manager-1",
        ),
        code=1,
        error_code="MISSING",
    )

    # F3: evidence stage input and fetch output are confined to authorized roots.
    ws_a.use(monkeypatch, "sess-worker")
    outside_source = tmp_path / "scope-outside-secret.txt"
    outside_source.write_bytes(b"outside-secret")
    _fail(
        capsys,
        _args(
            ws_a,
            store_root,
            "worker",
            "r5",
            "evidence",
            "stage",
            str(outside_source),
            "--candidate",
            "cand-scope",
            "--media",
            "text/plain",
            owner="worker-1",
        ),
        code=3,
        error_code="DENIED",
        rule="evidence_input_scope",
    )
    link_source = ws_a.project / "src" / "a" / "outside-link.txt"
    link_source.parent.mkdir(parents=True, exist_ok=True)
    link_source.symlink_to(outside_source)
    _fail(
        capsys,
        _args(
            ws_a,
            store_root,
            "worker",
            "r5",
            "evidence",
            "stage",
            "src/a/outside-link.txt",
            "--candidate",
            "cand-scope",
            "--media",
            "text/plain",
            owner="worker-1",
        ),
        code=3,
        error_code="DENIED",
        rule="evidence_input_scope",
    )
    _fail(
        capsys,
        _args(
            ws_a,
            store_root,
            "worker",
            "r5",
            "evidence",
            "stage",
            "../outside-secret.txt",
            "--candidate",
            "cand-scope",
            "--media",
            "text/plain",
            owner="worker-1",
        ),
        code=3,
        error_code="DENIED",
        rule="evidence_input_scope",
    )
    bad_output = tmp_path / "scope-escaped.bin"
    _fail(
        capsys,
        _args(
            ws_a,
            store_root,
            "worker",
            "r5",
            "evidence",
            "fetch",
            evidence_id,
            "--purpose",
            "verify",
            "--range",
            "full",
            "--output",
            str(bad_output),
            owner="worker-1",
        ),
        code=3,
        error_code="DENIED",
        rule="evidence_output_scope",
    )
    assert not bad_output.exists()
    _fail(
        capsys,
        _args(
            ws_a,
            store_root,
            "worker",
            "r5",
            "evidence",
            "fetch",
            evidence_id,
            "--purpose",
            "verify",
            "--range",
            "full",
            "--output",
            "../escape.bin",
            owner="worker-1",
        ),
        code=3,
        error_code="DENIED",
        rule="evidence_output_scope",
    )
    exports_dir = store_root / "projects" / ws_a.project_id / "exports"
    exports_dir.mkdir(parents=True, exist_ok=True)
    outside_target = tmp_path / "scope-target-keep.bin"
    outside_target.write_bytes(b"keep-me")
    (exports_dir / "linked.bin").symlink_to(outside_target)
    _fail(
        capsys,
        _args(
            ws_a,
            store_root,
            "worker",
            "r5",
            "evidence",
            "fetch",
            evidence_id,
            "--purpose",
            "verify",
            "--range",
            "full",
            "--output",
            "linked.bin",
            owner="worker-1",
        ),
        code=3,
        error_code="DENIED",
        rule="evidence_output_scope",
    )
    assert outside_target.read_bytes() == b"keep-me"
    _fail(
        capsys,
        _args(
            ws_a,
            store_root,
            "worker",
            "r5",
            "evidence",
            "fetch",
            evidence_id,
            "--purpose",
            "verify",
            "--output",
            "no-range.bin",
            owner="worker-1",
        ),
        code=2,
        error_code="INPUT_GAP",
        rule="output_requires_range",
    )
    bounded = _ok(
        capsys,
        _args(
            ws_a,
            store_root,
            "worker",
            "r5",
            "evidence",
            "fetch",
            evidence_id,
            "--purpose",
            "verify",
            "--range",
            "full",
            "--output",
            "scope-ok.bin",
            owner="worker-1",
        ),
    )
    assert bounded["outputRoot"] == str(exports_dir.resolve())
    assert (exports_dir / "scope-ok.bin").read_bytes() == data

    artifacts_dir = store_root / "projects" / ws_a.project_id / "artifacts"
    objects = [
        path for path in artifacts_dir.rglob("*") if path.is_file() and path.read_bytes() == data
    ]
    assert len(objects) == 1
    tampered = data[:-1] + (b"X" if data[-1:] != b"X" else b"Y")
    objects[0].write_bytes(tampered)
    ws_a.use(monkeypatch, "sess-worker")
    _fail(
        capsys,
        _args(
            ws_a,
            store_root,
            "worker",
            "r5",
            "evidence",
            "fetch",
            evidence_id,
            "--purpose",
            "verify",
            "--range",
            "full",
            owner="worker-1",
        ),
        code=4,
        error_code="CONFLICT",
    )
    _, payload = _fail(
        capsys,
        _args(
            ws_a,
            store_root,
            "worker",
            "r5",
            "task",
            "submit",
            "T-A",
            "--revision",
            "0",
            "--evidence",
            evidence_id,
            "--file",
            "src/a/x.py",
            "--owner",
            "worker-1",
            owner="worker-1",
        ),
        code=4,
        error_code="CONFLICT",
    )
    assert payload["error"]["rule"] == "evidence_verified_required"
    still = _ok(
        capsys,
        _args(ws_a, store_root, "worker", "r5", "task", "show", "T-A", owner="worker-1"),
    )
    assert still["task"]["rev"] == 0 and still["activeLease"] is not None

    # Permissions and audience isolation: wrong role / external audience deny.
    _fail(
        capsys,
        _args(
            ws_a,
            store_root,
            "worker",
            "r5",
            "task",
            "create",
            "--task-id",
            "T-DENIED",
            "--title",
            "越权创建",
        ),
        code=3,
        error_code="DENIED",
        rule="role_required",
    )
    ws_a.use(monkeypatch, "sess-manager")
    _fail(
        capsys,
        _args(ws_a, store_root, "manager", "r5", "task", "start", "T-A", owner="manager-1"),
        code=3,
        error_code="DENIED",
        rule="role_required",
    )
    ws_a.use(monkeypatch, "sess-worker")
    _fail(
        capsys,
        _args(
            ws_a,
            store_root,
            "worker",
            "r5",
            "task",
            "resolve",
            "T-A",
            "--result",
            "accept",
            "--revision",
            "0",
        ),
        code=3,
        error_code="DENIED",
        rule="role_required",
    )
    ws_a.use(monkeypatch, "sess-manager")
    _fail(
        capsys,
        _args(
            ws_a,
            store_root,
            "manager",
            "r5",
            "view",
            "show",
            "--audience",
            "customer",
        ),
        code=3,
        error_code="DENIED",
        rule="audience_not_enabled",
    )
    local_view = _ok(
        capsys,
        _args(ws_a, store_root, "manager", "r5", "view", "show", "--audience", "local"),
    )
    open_ids = {item["itemId"] for item in local_view["view"]["openItems"]}
    assert "T-A" in open_ids
    ws_a.use(monkeypatch, "sess-worker")
    fresh_evidence = _stage_and_attach(
        capsys,
        ws_a,
        store_root,
        role="worker",
        sid="sess-worker",
        owner="worker-1",
        relative="src/a/ev2.txt",
        data=b"fresh evidence for untracked check",
        request_id="ev-a-f2",
    )
    _write_project_file(ws_a, "src/a/unregistered.py", b"untracked")
    _, payload = _fail(
        capsys,
        _args(
            ws_a,
            store_root,
            "worker",
            "r5",
            "task",
            "submit",
            "T-A",
            "--evidence",
            fresh_evidence["evidenceId"],
            "--file",
            "src/a/unregistered.py",
            "--owner",
            "worker-1",
            owner="worker-1",
        ),
        code=3,
        error_code="DENIED",
    )
    denied = payload["error"]["details"]["denied"]
    assert any(item["code"] == "UNTRACKED_UNREGISTERED" for item in denied)
    final_list = _ok(capsys, _args(ws_a, store_root, "worker", "r5", "task", "list", owner="worker-1"))
    assert {task["task_id"] for task in final_list["tasks"]} == {"T-A"}
    assert not list(ws_a.root.rglob("TASK.yaml"))
    assert not list(ws_b.root.rglob("TASK.yaml"))


# ---------------------------------------------------------------------------
# A1 · real CLI chain (subprocess per step) + process restart readback
# ---------------------------------------------------------------------------


def test_positive_cli_chain(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, "proj-chain")
    store_root = tmp_path / "chain-private"
    ws.worker_anchor(actor="worker-chain")

    init = _proc_ok(
        _proc(
            ws,
            "sess-worker",
            _args(ws, store_root, "worker", "r5", "state", "init", owner="worker-chain"),
        )
    )
    assert init["initialized"] is True

    created = _proc_ok(
        _proc(
            ws,
            "sess-manager",
            _args(
                ws,
                store_root,
                "manager",
                "r5",
                "task",
                "create",
                "--task-id",
                "T-CHAIN",
                "--title",
                "真实 CLI 链路",
                "--stage",
                "S1",
                "--allowed-path",
                "src/**",
                "--scope-path",
                "src/**",
                "--verify-scope",
                "src/**",
            ),
        )
    )
    assert created["task"]["task_id"] == "T-CHAIN"

    preflight = _proc_ok(
        _proc(
            ws,
            "sess-worker",
            _args(
                ws,
                store_root,
                "worker",
                "r5",
                "task",
                "preflight",
                "T-CHAIN",
                "--stage",
                "S1",
                owner="worker-chain",
            ),
        )
    )
    assert preflight["preflight"]["actionable"] is True

    lease = _proc_ok(
        _proc(
            ws,
            "sess-worker",
            _args(
                ws,
                store_root,
                "worker",
                "r5",
                "task",
                "start",
                "T-CHAIN",
                "--owner",
                "worker-chain",
                "--request-id",
                "chain-claim",
                owner="worker-chain",
            ),
        )
    )["lease"]
    assert lease["task_id"] == "T-CHAIN"

    heartbeat = _proc_ok(
        _proc(
            ws,
            "sess-worker",
            _args(
                ws,
                store_root,
                "worker",
                "r5",
                "task",
                "heartbeat",
                "T-CHAIN",
                "--state",
                "working",
                "--step",
                "开始真实链路",
                "--owner",
                "worker-chain",
                owner="worker-chain",
            ),
        )
    )
    assert heartbeat["leaseId"] == lease["lease_id"]
    assert heartbeat["observationOnly"] is True and heartbeat["renewed"] is False

    data = b"chain evidence bytes"
    _write_project_file(ws, "src/chain.py", data)
    stage = _proc_ok(
        _proc(
            ws,
            "sess-worker",
            _args(
                ws,
                store_root,
                "worker",
                "r5",
                "evidence",
                "stage",
                "src/chain.py",
                "--candidate",
                "cand-chain",
                "--media",
                "text/plain",
                "--summary",
                "chain evidence",
                "--request-id",
                "chain-ev-stage",
                owner="worker-chain",
            ),
        )
    )
    attached = _proc_ok(
        _proc(
            ws,
            "sess-worker",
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
                owner="worker-chain",
            ),
        )
    )
    assert attached["status"] == "verified"
    evidence_id = attached["evidenceId"]
    exports_dir = store_root / "projects" / ws.project_id / "exports"
    fetched_out = exports_dir / "chain-fetched.bin"
    fetched = _proc_ok(
        _proc(
            ws,
            "sess-worker",
            _args(
                ws,
                store_root,
                "worker",
                "r5",
                "evidence",
                "fetch",
                evidence_id,
                "--purpose",
                "verify",
                "--range",
                "full",
                "--output",
                "chain-fetched.bin",
                owner="worker-chain",
            ),
        )
    )
    assert fetched["fetch"]["verified"] is True
    assert fetched_out.read_bytes() == data

    submitted = _proc_ok(
        _proc(
            ws,
            "sess-worker",
            _args(
                ws,
                store_root,
                "worker",
                "r5",
                "task",
                "submit",
                "T-CHAIN",
                "--revision",
                "0",
                "--evidence",
                evidence_id,
                "--file",
                "src/chain.py",
                "--round-registration",
                "src/chain.py",
                "--request-id",
                "chain-submit",
                "--owner",
                "worker-chain",
                owner="worker-chain",
            ),
        )
    )
    assert submitted["receipt"]["status"] == "submitted"
    assert submitted["task"]["rev"] == 1

    # New process reads back persisted state and the T023 submit export.
    shown = _proc_ok(
        _proc(
            ws,
            "sess-worker",
            _args(
                ws,
                store_root,
                "worker",
                "r5",
                "task",
                "show",
                "T-CHAIN",
                owner="worker-chain",
            ),
        )
    )
    assert shown["task"]["rev"] == 1 and shown["task"]["result"] == "submitted"
    assert shown["activeLease"] is None
    records = _proc_ok(
        _proc(
            ws,
            "sess-worker",
            _args(
                ws,
                store_root,
                "worker",
                "r5",
                "task",
                "records",
                "--task-id",
                "T-CHAIN",
                owner="worker-chain",
            ),
        )
    )
    assert len(records["records"]) == 1
    assert records["records"][0]["receipt_state"] == "valid"

    # ResumeOpen is deduplicated and never grants execution rights.
    resume_args = _args(
        ws,
        store_root,
        "worker",
        "r5",
        "task",
        "resume-open",
        "--work-id",
        "W-CHAIN",
        "--revision",
        "1",
        "--state",
        "pending",
        "--assignee",
        "worker-chain",
        "--content",
        "续办说明",
        "--scope",
        "src/**",
        "--next-step",
        "execute",
        owner="worker-chain",
    )
    resumed = _proc_ok(_proc(ws, "sess-worker", resume_args))
    assert resumed["receipt"]["action"] == "resumed_open"
    assert resumed["receipt"]["lease"] is None
    assert resumed["receipt"]["execution_right"] is None
    resumed_again = _proc_ok(_proc(ws, "sess-worker", resume_args))
    assert resumed_again["receipt"]["replayed_from_dedupe"] is True

    # Manager accepts; retry with the same request id replays the receipt.
    accept_args = _args(
        ws,
        store_root,
        "manager",
        "r5",
        "task",
        "resolve",
        "T-CHAIN",
        "--result",
        "accept",
        "--revision",
        "1",
        "--basis",
        "验收通过",
        "--request-id",
        "chain-accept",
        owner="manager-1",
    )
    accepted = _proc_ok(_proc(ws, "sess-manager", accept_args))
    assert accepted["receipt"]["closed"] is True
    assert accepted["receipt"]["close_category"] == "accepted"
    replay = _proc_ok(_proc(ws, "sess-manager", accept_args))
    assert replay["receipt"]["replayed"] is True

    outcomes = _proc_ok(
        _proc(
            ws,
            "sess-manager",
            _args(ws, store_root, "manager", "r5", "task", "outcomes", owner="manager-1"),
        )
    )
    assert any(item["task_id"] == "T-CHAIN" and item["result"] == "accepted" for item in outcomes["outcomes"])
    view = _proc_ok(
        _proc(
            ws,
            "sess-manager",
            _args(
                ws,
                store_root,
                "manager",
                "r5",
                "view",
                "show",
                "--audience",
                "local",
                owner="manager-1",
            ),
        )
    )
    assert all(item["itemId"] != "T-CHAIN" for item in view["view"]["openItems"])
    assert view["snapshot"]["seq"] > 0


# ---------------------------------------------------------------------------
# A1 · GoalView query from real StateStore + TaskFlow (+ seeded decision row)
# ---------------------------------------------------------------------------


def test_goal_view_query_real_services(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = _make_workspace(tmp_path, "proj-view")
    store_root = ws.store_root
    ws.use(monkeypatch, "sess-worker")
    _ok(capsys, _args(ws, store_root, "worker", "r5", "state", "init", owner="worker-1"))
    ws.use(monkeypatch, "sess-manager")
    _ok(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "task",
            "create",
            "--task-id",
            "T-OPEN",
            "--title",
            "开放任务",
            "--allowed-path",
            "src/**",
        ),
    )
    db_path = store_root / "projects" / ws.project_id / "state" / "task_flow.sqlite"
    changes = [
        {
            "op": "upsert",
            "kind": "goal",
            "id": "G1",
            "data": Goal(
                goal_id="G1",
                title="可达目标",
                description="验证目标视图读取",
                capability_ids=("C1",),
                owner="manager",
                owner_role="manager",
            ).to_dict(),
        },
        {
            "op": "upsert",
            "kind": "capability",
            "id": "C1",
            "data": Capability(
                capability_id="C1",
                goal_id="G1",
                title="交付能力",
                requirement_ids=("R1",),
                acceptance_ids=("A1",),
            ).to_dict(),
        },
        {
            "op": "upsert",
            "kind": "requirement",
            "id": "R1",
            "data": Requirement(
                requirement_id="R1",
                title="目标需求",
                goal_ids=("G1",),
                capability_ids=("C1",),
            ).to_dict(),
        },
        {
            "op": "upsert",
            "kind": "decision",
            "id": "D1",
            "data": DecisionRecord(
                decision_id="D1",
                title="是否进入试点",
                question="选择试点范围",
                status="open",
                owner="user",
                owner_role="user",
                next_action="decide",
                scope_id=ws.project_id,
                scope_rev=1,
                options=(
                    DecisionOption(
                        option_id="OPT-1",
                        title="进入试点",
                        summary="小范围试点",
                        cost="1d",
                        impact="低",
                        deadline="2026-12-31",
                        alternatives=("OPT-2",),
                    ),
                ),
                related_goal_ids=("G1",),
            ).to_dict(),
        },
    ]
    store = StateStore(ws.project_id, db_path)
    try:
        receipt = store.commit(
            {
                "project": ws.project_id,
                "operation": "goal_view.seed",
                "requestId": "seed-goal-1",
                "payloadDigest": digest_of({"changes": len(changes)}),
                "generation": 1,
                "actor": "seed-service",
                "session": "seed-s1",
            },
            changes,
        )
        assert receipt["result"]["status"] == "COMMITTED"
    finally:
        store.close()

    view = _ok(
        capsys,
        _args(
            ws,
            store_root,
            "manager",
            "r5",
            "view",
            "show",
            "--audience",
            "local",
            "--kind",
            "task",
        ),
    )
    assert any(goal["goalId"] == "G1" for goal in view["view"]["goals"])
    assert any(decision["decisionId"] == "D1" for decision in view["view"]["decisions"])
    open_ids = {item["itemId"] for item in view["view"]["openItems"]}
    assert open_ids == {"T-OPEN"}
    summary = _ok(
        capsys,
        _args(ws, store_root, "manager", "r5", "view", "summary", "--audience", "local"),
    )
    assert summary["summary"]["goals"]["total"] >= 1
    assert summary["summary"]["decisions"] >= 1
    found = _ok(
        capsys,
        _args(ws, store_root, "manager", "r5", "view", "search", "开放", "--audience", "local"),
    )
    assert any(item["itemId"] == "T-OPEN" for item in found["search"]["items"])
    handoff = _ok(
        capsys,
        _args(ws, store_root, "manager", "r5", "view", "handoff", "--audience", "local"),
    )
    assert any(item["itemId"] == "T-OPEN" for item in handoff["handoff"]["openResponsibilities"])


# ---------------------------------------------------------------------------
# A2/A3 · dispatch, optional module wiring and legacy compatibility
# ---------------------------------------------------------------------------


def _fake_optional(module_name: str, command: str) -> types.ModuleType:
    module = types.ModuleType(module_name)

    def register(subparsers: Any) -> None:
        parser = subparsers.add_parser(command)
        parser.set_defaults(func=lambda args: 0)

    module.register = register  # type: ignore[attr-defined]
    return module


def test_optional_module_dispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Current registration is explicit; status command works without anchor.
    status = _ok(capsys, ["r5", "status", "--json"])
    assert status["ok"] is True
    assert status["entry"] == "meta_flow.cli_r5"
    assert status["optionalModules"]["modules"]
    assert {item["module"] for item in status["optionalModules"]["modules"]} == set(
        cli_r5.OPTIONAL_MODULES
    )

    # Missing optional modules never break existing CLI or r5 group, and are
    # recorded explicitly (not silently swallowed).
    monkeypatch.setattr(cli_r5, "_load_optional", lambda name: None)
    parser = cli.build_parser()
    missing = cli_r5.optional_registration()
    assert missing["allRegistered"] is False
    assert missing["missing"] == list(cli_r5.OPTIONAL_MODULES)
    parsed = parser.parse_args(["r5", "status", "--json"])
    assert parsed._r5_entry is True
    rc = parsed.func(parsed)
    assert rc == 0
    capsys.readouterr()
    with pytest.raises(SystemExit) as excinfo:
        parser.parse_args(["--version"])
    assert excinfo.value.code == 0

    # Both optional modules present: their register(subparsers) is called on
    # the top-level subparsers and the new commands are marked as R5 entries.
    fakes = {
        "meta_flow.cli_upgrade_r5": _fake_optional("meta_flow.cli_upgrade_r5", "r5-upgrade"),
        "meta_flow.cli_release_r5": _fake_optional("meta_flow.cli_release_r5", "r5-release"),
    }
    monkeypatch.setattr(cli_r5, "_load_optional", lambda name: fakes.get(name))
    parser2 = cli.build_parser()
    both = cli_r5.optional_registration()
    assert both["allRegistered"] is True
    assert both["registered"] == list(cli_r5.OPTIONAL_MODULES)
    upgrade_args = parser2.parse_args(["r5-upgrade"])
    release_args = parser2.parse_args(["r5-release"])
    assert upgrade_args._r5_entry is True and release_args._r5_entry is True
    cli._enforce_role(upgrade_args)
    cli._enforce_role(release_args)

    # Existing module with broken contract fails loudly (no degradation).
    broken = types.ModuleType("meta_flow.cli_upgrade_r5")
    monkeypatch.setattr(
        cli_r5,
        "_load_optional",
        lambda name: broken if name == "meta_flow.cli_upgrade_r5" else None,
    )
    with pytest.raises(RuntimeError):
        cli.build_parser()

    def boom(subparsers: Any) -> None:
        raise ValueError("register failed")

    broken.register = boom  # type: ignore[attr-defined]
    with pytest.raises(ValueError):
        cli.build_parser()


def test_legacy_compat(capsys: pytest.CaptureFixture[str]) -> None:
    parser = cli.build_parser()
    choices = set(parser._subparsers._group_actions[0].choices.keys())  # type: ignore[union-attr]
    assert set(cli_r5.LEGACY_COMMANDS).issubset(choices)
    assert "r5" in choices
    with pytest.raises(SystemExit) as excinfo:
        main(["--version"])
    assert excinfo.value.code == 0
    capsys.readouterr()
    assert (REPO_ROOT / "src" / "meta_flow" / "cli.py").is_file()
    assert (REPO_ROOT / "src" / "meta_flow" / "cli_r5.py").is_file()
    assert (REPO_ROOT / "src" / "meta_flow" / "cli_task_r5.py").is_file()
    assert (REPO_ROOT / "src" / "meta_flow" / "cli_state_r5.py").is_file()
    assert (REPO_ROOT / "src" / "meta_flow" / "runtime_r5.py").is_file()

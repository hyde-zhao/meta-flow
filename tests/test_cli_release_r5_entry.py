"""R5-P3-T027: real mf release/exit CLI entry with authoritative receipts
and persistent journal readback (CHG-0045, DESIGN-R5-ENTRY).

Security-card evidence nodes (roadmap/R5/phases/P3/security/T027-Release.yaml):
- N1 Receipt validity (wrong candidate / withdrawn / old state / forged input):
  ``tests/test_cli_release_r5_entry.py::test_receipt``
- N2 Independent authorization (missing / expired / receipt-as-grant):
  ``tests/test_cli_release_r5_entry.py::test_auth``
- N3 Exit unresolved retention (interrupted reopen / partial / missing receipt):
  ``tests/test_cli_release_r5_entry.py::test_exit``

All services are real production TaskFlow/StateStore/Reconcile/RoadmapExit
instances in isolated temporary directories; only the external Git ref backend
uses the local ``LocalRefPort`` double (no network, install, push or publish).
"""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_release_r5_support import (
    BRANCH_REF,
    TAG_REF,
    LocalRefPort,
    make_auth_request,
    make_grant,
    make_state,
)
from test_task_flow_support import evidence as evidence_ref
from test_task_flow_support import make_task, worker, write

from meta_flow import cli as legacy_cli
from meta_flow import cli_release_r5 as r5cli
from meta_flow.authority import ManualClock, TrustedBinding
from meta_flow.release_r5 import (
    Authorize,
    Journal,
    Reconcile,
    build_rule_manifest,
    write_rule_copies,
)
from meta_flow.release_r5.reconcile import Observation, PortUnavailable, ReceiptLost
from meta_flow.state_store import StateStore
from meta_flow.task_flow import (
    open_production_task_flow,
    read_task_submit_records,
    task_flow_store_authorizer,
)

PROJECT = "meta-flow"
VERSION = "1.5.0"
MACHINE = "machine-a"
WORKER_ID = "worker-cli-27"
SESSION = "sess-27"
SESSION_R2 = "sess-27-r2"
COMMIT = "a" * 40
START = datetime(2026, 12, 24, 8, 0, tzinfo=UTC)


def _write_install(project_dir: Path) -> None:
    meta = project_dir / ".meta-flow"
    meta.mkdir(parents=True, exist_ok=True)
    (meta / "install.yaml").write_text(
        yaml.safe_dump(
            {
                "role": "worker",
                "project_id": PROJECT,
                "project_kind": "meta-flow",
                "install_scope": "subproject",
                "delivery": PROJECT,
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )


def _set_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "home") -> Path:
    home = tmp_path / name
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    return home


def _prepare_tree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str = "case",
) -> tuple[Path, Path, Path, Path]:
    root = tmp_path / name
    home = _set_home(root, monkeypatch, "home")
    project_dir = root / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    _write_install(project_dir)
    protected_dir = root / "protected"
    protected_dir.mkdir(parents=True, exist_ok=True)
    package_dir = root / "package"
    _build_package(package_dir)
    return project_dir, protected_dir, package_dir, home


def _build_package(package_dir: Path) -> Path:
    manifest = build_rule_manifest(
        project=PROJECT,
        rule_version=VERSION,
        project_kind="meta-flow",
    )
    for entry in manifest.entries:
        target = package_dir / entry.file
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(entry.rendered_text, encoding="utf-8")
    embedded_dir = package_dir.parent / "embedded"
    write_rule_copies(manifest, embedded_dir)
    return embedded_dir


def _embedded_dir(package_dir: Path) -> Path:
    return package_dir.parent / "embedded"


def _binding(session_id: str = SESSION) -> TrustedBinding:
    return TrustedBinding(
        project_id=PROJECT,
        actor_id=WORKER_ID,
        role="worker",
        session_id=session_id,
        host="claude-code",
        machine_id=MACHINE,
    )


def _open_runtime(
    project_dir: Path,
    protected_dir: Path,
    clock: ManualClock,
    *,
    initialize_home: bool = True,
):
    state_dir = r5cli.project_state_dir(PROJECT)
    state_dir.mkdir(parents=True, exist_ok=True)
    return open_production_task_flow(
        project_id=PROJECT,
        project_dir=project_dir,
        protected_dir=protected_dir,
        state_dir=state_dir,
        machine_id=MACHINE,
        bindings=[_binding(), _binding(SESSION_R2)],
        clock=clock,
        initialize_home=initialize_home,
        default_ttl_seconds=300.0,
    )


def _submit_real(
    project_dir: Path,
    protected_dir: Path,
    *,
    task_id: str = "t1",
    with_review: bool = True,
    request_id: str = "submit-1",
):
    clock = ManualClock(START)
    runtime = _open_runtime(project_dir, protected_dir, clock)
    runtime.flow.register(
        make_task(
            task_id,
            project=PROJECT,
            with_review=with_review,
            allowed_paths=("src/a/**",),
            scope_paths=("src/a/**",),
        )
    )
    lease = runtime.lease_port.acquire(
        (PROJECT, task_id),
        stage="S1",
        round=0,
        owner=WORKER_ID,
        owner_role="worker",
        scope_digest="",
        host="claude-code",
        session_id=SESSION,
        expected_rev=0,
        now=clock.now(),
    )
    receipt = runtime.flow.Submit(
        lease,
        runtime.flow.task(PROJECT, task_id).rev,
        [],
        [evidence_ref("ev-1", "ev-digest-1", 16)],
        files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
        request_id=request_id,
        actor=worker(PROJECT, WORKER_ID, SESSION),
        now=clock.now(),
    )
    assert receipt.status == "submitted"
    record = read_task_submit_records(
        runtime.state_store, PROJECT, task_id=task_id
    )[0]
    return runtime, clock, receipt, record


def _requirements_file(
    path: Path,
    artifact_digest: str,
    *,
    task_id: str = "t1",
    stage: str = "S1",
    round_no: int | None = 0,
    extra: dict[str, Any] | None = None,
) -> Path:
    item: dict[str, Any] = {
        "requirement_id": "req-1",
        "task_id": task_id,
        "stage": stage,
        "round": round_no,
        "project_id": PROJECT,
        "version": VERSION,
        "artifact_digest": artifact_digest,
    }
    if extra:
        item.update(extra)
    path.write_text(
        json.dumps({"requirements": [item]}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


def _real_parser() -> argparse.ArgumentParser:
    parser = legacy_cli.build_parser()
    sub = next(
        action
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    r5cli.register(sub)
    return parser


def _run_cli(
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> tuple[int, dict[str, Any], str]:
    parser = _real_parser()
    args = parser.parse_args(argv)
    code = int(args.func(args))
    out = capsys.readouterr().out
    data = json.loads(out) if out.strip().startswith("{") else {}
    return code, data, out


def _preflight_argv(
    project_dir: Path,
    package_dir: Path,
    requirements: Path,
    *,
    legacy: bool = False,
    embedded_dir: Path | None = None,
) -> list[str]:
    head = ["release", "preflight", "--r5"] if legacy else ["release-r5", "preflight"]
    return [
        *head,
        "--project-dir",
        str(project_dir),
        "--version",
        VERSION,
        "--package-dir",
        str(package_dir),
        "--embedded-dir",
        str(embedded_dir if embedded_dir is not None else _embedded_dir(package_dir)),
        "--requirements",
        str(requirements),
        "--branch",
        "main",
        "--commit",
        COMMIT,
        "--build-inputs-digest",
        "build-1",
        "--dependencies-digest",
        "deps-1",
        "--verification-env",
        "local-sim",
        "--json",
    ]


def _candidate_flags(package_dir: Path | None = None) -> list[str]:
    flags = [
        "--branch",
        "main",
        "--commit",
        COMMIT,
        "--build-inputs-digest",
        "build-1",
        "--dependencies-digest",
        "deps-1",
        "--verification-env",
        "local-sim",
    ]
    if package_dir is not None:
        flags.extend(["--embedded-dir", str(_embedded_dir(package_dir))])
    return flags


def _candidate_id(project_dir: Path, package_dir: Path) -> str:
    built = r5cli.build_distribution_candidate(
        project_dir,
        VERSION,
        package_dir,
        embedded_dir=_embedded_dir(package_dir),
        branch="main",
        commit=COMMIT,
        build_inputs_digest="build-1",
        dependencies_digest="deps-1",
        verification_env="local-sim",
    )
    return built.report.candidate_id


def _auth_decision(candidate_id: str, *, expires_at: datetime | None = None):
    expires = expires_at or (START + timedelta(hours=1))
    request = make_auth_request(project=PROJECT, candidate_id=candidate_id)
    grant = make_grant(
        project=PROJECT,
        candidate_id=candidate_id,
        issued_at=START - timedelta(minutes=5),
        expires_at=expires,
    )
    state = make_state(
        project=PROJECT,
        candidate_id=candidate_id,
        frozen_candidate_id=candidate_id,
        now=START.isoformat(),
    )
    decision = Authorize(request, grant, state)
    assert decision.allowed, decision.reasons
    return decision


def _mutate_entity(
    db_path: Path,
    kind: str,
    row_id: str,
    mutate: Any,
) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT data FROM entities WHERE kind=? AND id=?", (kind, row_id)
        ).fetchone()
        assert row is not None, f"entity not found: {kind}/{row_id}"
        data = json.loads(row[0])
        mutate(data)
        conn.execute(
            "UPDATE entities SET data=? WHERE kind=? AND id=?",
            (json.dumps(data, ensure_ascii=False), kind, row_id),
        )
        conn.commit()
    finally:
        conn.close()


def _delete_entity(db_path: Path, kind: str, row_id: str) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("DELETE FROM entities WHERE kind=? AND id=?", (kind, row_id))
        conn.commit()
    finally:
        conn.close()


# -- N1: receipt validity (wrong candidate / withdrawn / old state / forged) --


def test_receipt(tmp_path, monkeypatch, capsys) -> None:
    project_dir, protected_dir, package_dir, _home = _prepare_tree(
        tmp_path, monkeypatch, "receipt"
    )
    runtime, _clock, receipt, record = _submit_real(project_dir, protected_dir)
    try:
        requirements = _requirements_file(
            tmp_path / "requirements.json", record.artifact_digest
        )
        code, data, out = _run_cli(
            capsys, _preflight_argv(project_dir, package_dir, requirements)
        )
        assert code == 0, out
        assert data["ok"] is True
        assert data["candidate"]["status"] == "pass"
        assert data["precheck"]["ok"] is True
        assert data["task_records"]["receipt_states"] == {"valid": 1}
        assert data["task_records"]["source"] == "bound-project-state-store"
        assert data["external_actions"] is False
        assert data["release_execution_performed"] is False
        assert data["authorization"]["status"] == "not_performed"
        assert data["authorization"]["grant_required"] is True
        assert data["authorization"]["receipt_cannot_authorize"] is True
        assert data["authorization"]["backend_calls"] == 0

        # Legacy command with explicit --r5 routes to the same R5 real path.
        legacy_code, legacy_data, legacy_out = _run_cli(
            capsys,
            _preflight_argv(
                project_dir, package_dir, requirements, legacy=True
            ),
        )
        assert legacy_code == 0, legacy_out
        assert legacy_data["ok"] is True
        assert legacy_data["precheck"]["ok"] is True

        # 1) Wrong candidate content: mutate an actual distribution file.
        bad_package = tmp_path / "bad-package"
        shutil.copytree(package_dir, bad_package)
        shutil.copytree(_embedded_dir(package_dir), _embedded_dir(bad_package))
        manager_entry = bad_package / "manager" / ".claude" / "agents" / "manager.md"
        if not manager_entry.is_file():
            manager_entry = next(
                path
                for path in bad_package.rglob("*.md")
                if "manager" in path.as_posix()
            )
        manager_entry.write_text(
            manager_entry.read_text(encoding="utf-8") + "\nEXTRA-UNEXPECTED-RULE\n",
            encoding="utf-8",
        )
        bad_code, bad_data, _ = _run_cli(
            capsys,
            _preflight_argv(project_dir, bad_package, requirements),
        )
        assert bad_code == 1
        assert bad_data["ok"] is False
        assert bad_data["candidate_report"]["status"] == "deny"
        assert bad_data["candidate_report"]["findings"]
        assert bad_data["precheck"]["ok"] is False

        # 2) Withdrawn submission invalidates the re-read receipt.
        withdrawn = runtime.flow.Withdraw(
            receipt.submission.submission_id,
            expected_rev=runtime.flow.task(PROJECT, "t1").rev,
            actor=worker(PROJECT, WORKER_ID, SESSION),
            request_id="withdraw-1",
            reason="superseded before release",
            now=START,
        )
        assert withdrawn.status == "withdrawn"
        wcode, wdata, _ = _run_cli(
            capsys,
            _preflight_argv(project_dir, package_dir, requirements),
        )
        assert wcode == 1
        assert wdata["ok"] is False
        assert wdata["task_records"]["receipt_states"] == {"withdrawn": 1}
        assert any(
            "withdrawn" in str(item)
            for item in wdata["precheck"]["stale"]
        )
    finally:
        runtime.state_store.close()

    # 3) T023 F4 defense receipt states: stale_stage, stale_revision,
    # missing_receipt, inconsistent — each must be detected from the bound DB.
    cases = ("stale_stage", "stale_revision", "missing_receipt", "inconsistent")
    for case in cases:
        case_root = tmp_path / f"f4-{case}"
        _set_home(case_root, monkeypatch, "home")
        project_dir_case = case_root / "project"
        project_dir_case.mkdir(parents=True, exist_ok=True)
        _write_install(project_dir_case)
        protected_dir_case = case_root / "protected"
        protected_dir_case.mkdir(parents=True, exist_ok=True)
        package_dir_case = case_root / "package"
        _build_package(package_dir_case)
        runtime_case, _clock_case, receipt_case, record_case = _submit_real(
            project_dir_case,
            protected_dir_case,
            task_id=f"t-{case}",
            request_id=f"submit-{case}",
        )
        try:
            requirements_case = _requirements_file(
                case_root / "requirements.json",
                record_case.artifact_digest,
                task_id=f"t-{case}",
            )
            db_path = r5cli.task_db_path(PROJECT)
            assert db_path.is_file()
            task_row_id = f"{PROJECT}:t-{case}"
            if case == "missing_receipt":
                _delete_entity(db_path, "task_flow_submission_receipt", receipt_case.submission.submission_id)
            elif case == "inconsistent":
                def _inconsistent(payload: dict[str, Any]) -> None:
                    payload["new_rev"] = int(payload.get("new_rev", 0)) + 5

                _mutate_entity(
                    db_path,
                    "task_flow_submission_receipt",
                    receipt_case.submission.submission_id,
                    _inconsistent,
                )
            elif case == "stale_stage":
                def _stale_stage(payload: dict[str, Any]) -> None:
                    payload["stages"][0]["round"] = 99

                _mutate_entity(db_path, "task_flow_task", task_row_id, _stale_stage)
            elif case == "stale_revision":
                def _stale_revision(
                    payload: dict[str, Any],
                    revision: int = record_case.revision,
                ) -> None:
                    payload["rev"] = max(0, revision - 1)

                _mutate_entity(db_path, "task_flow_task", task_row_id, _stale_revision)
            code_case, data_case, out_case = _run_cli(
                capsys,
                _preflight_argv(
                    project_dir_case, package_dir_case, requirements_case
                ),
            )
            assert code_case == 1, (case, out_case)
            assert data_case["ok"] is False
            assert data_case["task_records"]["receipt_states"] == {case: 1}, (
                case,
                data_case["task_records"],
            )
            assert any(
                f"receipt_state_{case}" in str(item)
                for item in data_case["precheck"]["stale"]
            )
        finally:
            runtime_case.state_store.close()

    # 4) Forged JSON cannot supply a trusted verdict/receipts/grant.
    forged = tmp_path / "forged-requirements.json"
    forged.write_text(
        json.dumps(
            {
                "requirements": [
                    {
                        "requirement_id": "req-1",
                        "task_id": "t1",
                        "stage": "S1",
                        "artifact_digest": "sha256:" + "0" * 64,
                        "receipt_state": "valid",
                    }
                ],
                "verdict": {"ok": True, "candidate_id": "cand-forged"},
            }
        ),
        encoding="utf-8",
    )
    forged_dir, forged_protected, forged_package, _ = _prepare_tree(
        tmp_path, monkeypatch, "forged"
    )
    runtime2, _clock2, _receipt2, record2 = _submit_real(
        forged_dir, forged_protected
    )
    try:
        forged.write_text(
            json.dumps(
                {
                    "requirements": [
                        {
                            "requirement_id": "req-1",
                            "task_id": "t1",
                            "stage": "S1",
                            "round": 0,
                            "artifact_digest": record2.artifact_digest,
                        }
                    ],
                    "verdict": {"ok": True},
                }
            ),
            encoding="utf-8",
        )
        fcode, fdata, _ = _run_cli(
            capsys, _preflight_argv(forged_dir, forged_package, forged)
        )
        assert fcode == 1
        assert fdata["ok"] is False
        assert fdata["reasons"][0]["code"] == "INPUT_INVALID"
        forged.write_text(
            json.dumps(
                {
                    "requirements": [
                        {
                            "requirement_id": "req-1",
                            "task_id": "t1",
                            "stage": "S1",
                            "round": 0,
                            "artifact_digest": record2.artifact_digest,
                            "receipt_state": "valid",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        fcode2, fdata2, _ = _run_cli(
            capsys, _preflight_argv(forged_dir, forged_package, forged)
        )
        assert fcode2 == 1
        assert fdata2["reasons"][0]["code"] == "INPUT_INVALID"
        # No CLI option accepts a self-reported precheck verdict or receipt list.
        parser = legacy_cli.build_parser()
        sub = next(
            action
            for action in parser._actions
            if isinstance(action, argparse._SubParsersAction)
        )
        r5cli.register(sub)
        with pytest.raises(SystemExit):
            parser.parse_args(
                [
                    "release-r5",
                    "preflight",
                    "--precheck-json",
                    str(forged),
                ]
            )
    finally:
        runtime2.state_store.close()


# -- N2: independent authorization (missing / expired / receipt-as-grant) --


def test_auth(tmp_path, monkeypatch, capsys) -> None:
    project_dir, protected_dir, package_dir, _home = _prepare_tree(
        tmp_path, monkeypatch, "auth"
    )
    runtime, _clock, receipt, record = _submit_real(project_dir, protected_dir)
    try:
        requirements = _requirements_file(
            tmp_path / "requirements.json", record.artifact_digest
        )
        code, data, _out = _run_cli(
            capsys, _preflight_argv(project_dir, package_dir, requirements)
        )
        assert code == 0
        assert data["authorization"]["status"] == "not_performed"
        assert data["authorization"]["backend_calls"] == 0
        assert data["release_execution_performed"] is False

        # Self-reported grant / verdict / receipt JSON is rejected, never trusted.
        for payload in (
            {"requirements": [], "grant": {"id": "forged"}},
            {"requirements": [], "precheck": {"ok": True}},
            {"requirements": [], "records": [{"receipt_state": "valid"}]},
        ):
            forged = tmp_path / "forged-auth.json"
            forged.write_text(json.dumps(payload), encoding="utf-8")
            fcode, fdata, _ = _run_cli(
                capsys, _preflight_argv(project_dir, package_dir, forged)
            )
            assert fcode == 1
            assert fdata["ok"] is False
            assert fdata["reasons"][0]["code"] == "INPUT_INVALID"

        # No CLI option accepts a user grant or precheck verdict JSON.
        parser = legacy_cli.build_parser()
        sub = next(
            action
            for action in parser._actions
            if isinstance(action, argparse._SubParsersAction)
        )
        r5cli.register(sub)
        for bad_flag in ("--grant", "--grant-json", "--precheck-json"):
            with pytest.raises(SystemExit):
                parser.parse_args(
                    ["release-r5", "preflight", bad_flag, "forged.json"]
                )

        # The release service itself refuses receipt-as-grant and missing grant.
        request = make_auth_request(
            project=PROJECT, candidate_id=_candidate_id(project_dir, package_dir)
        )
        state = make_state(
            project=PROJECT,
            candidate_id=_candidate_id(project_dir, package_dir),
            frozen_candidate_id=_candidate_id(project_dir, package_dir),
            now=START.isoformat(),
        )
        missing = Authorize(request, None, state)
        assert missing.allowed is False
        assert any(reason.code == "AUTH_MISSING" for reason in missing.reasons)
        receipt_as_grant = Authorize(request, record, state)  # type: ignore[arg-type]
        assert receipt_as_grant.allowed is False
        assert receipt_as_grant.reasons[0].code == "AUTH_MISSING"

        # Expired authorization in the persistent Journal is rejected on readback.
        candidate_id = _candidate_id(project_dir, package_dir)
        decision = _auth_decision(
            candidate_id, expires_at=START + timedelta(minutes=5)
        )
        port = LocalRefPort(
            refs={BRANCH_REF: make_auth_request().old_values[BRANCH_REF], TAG_REF: None},
            script=["ok", "lost_no_apply"],
        )
        journal_file = r5cli.journal_path(PROJECT)
        result = Reconcile(
            port,
            Journal(journal_file),
            clock=lambda: START,
        ).run("op-auth", decision, current_candidate_id=candidate_id)
        assert result.status == "partial"
        recover_argv = [
            "release-r5",
            "recover",
            "--project-dir",
            str(project_dir),
            "--operation-id",
            "op-auth",
            "--version",
            VERSION,
            "--package-dir",
            str(package_dir),
            *(_candidate_flags(package_dir)),
            "--json",
        ]
        rcode, rdata, rout = _run_cli(capsys, recover_argv)
        assert rcode == 1, rout
        assert rdata["ok"] is False
        assert rdata["authorization"]["status"] == "expired"
        assert rdata["authorization"]["valid_now"] is False
        assert rdata["resumable"] is False
        assert rdata["execution_performed"] is False
        assert rdata["writes"] == []
        assert any(
            reason["code"] == "AUTH_EXPIRED" for reason in rdata["reasons"]
        )
    finally:
        runtime.state_store.close()


# -- N3: exit unresolved retention (reopen / partial / missing receipt) --


class _LostReceiptThenUnavailable(LocalRefPort):
    """Apply branch then lose receipt and make authoritative observe unavailable."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.observe_count = 0

    def observe(self) -> Observation:
        self.observe_count += 1
        if self.observe_count >= 2:
            raise PortUnavailable("authoritative observation unavailable after loss")
        return super().observe()

    def apply_branch(self, update):  # type: ignore[no-untyped-def]
        self.calls.append(("branch", (update.step_key(),)))
        self.refs[update.ref] = update.new_value
        raise ReceiptLost("side effect applied but receipt lost")


def _empty_task_db() -> None:
    db_path = r5cli.task_db_path(PROJECT)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    store = StateStore(
        PROJECT, db_path, authorizer=task_flow_store_authorizer, create=True
    )
    store.close()


def _exit_argv(
    project_dir: Path,
    *,
    operation_ids: list[str] | None = None,
    package_dir: Path | None = None,
    extra: list[str] | None = None,
) -> list[str]:
    argv = [
        "release-r5",
        "exit",
        "--project-dir",
        str(project_dir),
        "--roadmap",
        "R5",
        "--rev",
        "7",
        "--phase",
        "P3",
        "--version",
        VERSION,
        "--json",
    ]
    if operation_ids:
        for op_id in operation_ids:
            argv.extend(["--operation-id", op_id])
    if package_dir is not None:
        argv.extend(["--package-dir", str(package_dir), *_candidate_flags(package_dir)])
    if extra:
        argv.extend(extra)
    return argv


def test_exit(tmp_path, monkeypatch, capsys) -> None:
    project_dir, _protected_dir, package_dir, _home = _prepare_tree(
        tmp_path, monkeypatch, "exit"
    )
    _empty_task_db()

    # Positive unpublished readback: no R5 journal -> unpublished, never closed.
    code, data, out = _run_cli(capsys, _exit_argv(project_dir))
    assert code == 0, out
    assert data["ok"] is True
    assert data["release_state"] == "unpublished"
    assert data["closed"] is False
    assert data["writes"] == []
    assert data["external_actions"] is False
    assert data["authorization"]["status"] == "not_performed"
    assert data["task_facts"]["source"] == "bound-project-taskflow-state-store"
    assert data["task_facts"]["task_count"] == 0

    candidate_id = _candidate_id(project_dir, package_dir)
    decision = _auth_decision(candidate_id)
    journal_file = r5cli.journal_path(PROJECT)

    # 1) Partial completion: branch applied, tag lost before side effect.
    partial_port = LocalRefPort(
        refs={BRANCH_REF: make_auth_request().old_values[BRANCH_REF], TAG_REF: None},
        script=["ok", "lost_no_apply"],
    )
    partial_result = Reconcile(
        partial_port,
        Journal(journal_file),
        clock=lambda: START,
    ).run("op-partial", decision, current_candidate_id=candidate_id)
    assert partial_result.status == "partial"
    pcode, pdata, pout = _run_cli(
        capsys,
        _exit_argv(
            project_dir,
            operation_ids=["op-partial"],
            package_dir=package_dir,
        ),
    )
    assert pcode == 1, pout
    assert pdata["ok"] is False
    assert pdata["release_records"][0]["status"] == "partial"
    assert pdata["release_state"] in {"partial", "unknown"}
    assert pdata["closed"] is False
    assert pdata["writes"] == []
    assert pdata["release_facts_ok"] is False
    assert any(
        reason["code"] in {
            "UNCONTAINED_REMEDIATION",
            "RELEASE_UNVERIFIED",
            "RELEASE_UNKNOWN",
        }
        for reason in pdata["reasons"]
    )

    # 2) Interrupted reopen without resupplying other_steps preserves persisted
    # unfinished facts (BUG-0053) and must stay non-closable.
    reopen_port = LocalRefPort(
        refs={BRANCH_REF: make_auth_request().old_values[BRANCH_REF], TAG_REF: None},
        script=["ok", "ok"],
        other_steps={"pypi": "pending"},
    )
    reopen_journal = Journal(journal_file)
    first = Reconcile(reopen_port, reopen_journal, clock=lambda: START).run(
        "op-reopen",
        decision,
        current_candidate_id=candidate_id,
        other_steps={"pypi": "pending"},
    )
    assert first.status == "incomplete"
    second = Reconcile(
        reopen_port, Journal(journal_file), clock=lambda: START
    ).run("op-reopen", decision, current_candidate_id=candidate_id)
    assert second.status == "incomplete"
    assert second.other_steps == {"pypi": "pending"}
    rcode, rdata, rout = _run_cli(
        capsys,
        _exit_argv(
            project_dir,
            operation_ids=["op-reopen"],
            package_dir=package_dir,
        ),
    )
    assert rcode == 1, rout
    assert rdata["ok"] is False
    assert rdata["release_records"][0]["status"] == "partial"
    assert rdata["release_state"] in {"partial", "unknown"}
    assert rdata["closed"] is False
    assert any(
        reason["code"] in {
            "RELEASE_UNVERIFIED",
            "RELEASE_UNKNOWN",
            "UNCONTAINED_REMEDIATION",
        }
        for reason in rdata["reasons"]
    )

    # 3) Receipt missing + observation unavailable: unknown release fact blocks.
    lost_port = _LostReceiptThenUnavailable(
        refs={BRANCH_REF: make_auth_request().old_values[BRANCH_REF], TAG_REF: None}
    )
    lost_result = Reconcile(
        lost_port, Journal(journal_file), clock=lambda: START
    ).run("op-lost", decision, current_candidate_id=candidate_id)
    assert lost_result.status == "unknown"
    lcode, ldata, lout = _run_cli(
        capsys,
        _exit_argv(
            project_dir,
            operation_ids=["op-lost"],
            package_dir=package_dir,
        ),
    )
    assert lcode == 1, lout
    assert ldata["ok"] is False
    assert ldata["release_records"][0]["status"] == "unknown"
    assert ldata["closed"] is False
    assert any(reason["code"] == "RELEASE_UNKNOWN" for reason in ldata["reasons"])

    # 4) Missing journal operation (receipt missing) is not treated as unpublished.
    mcode, mdata, mout = _run_cli(
        capsys,
        _exit_argv(
            project_dir,
            operation_ids=["op-missing"],
            package_dir=package_dir,
        ),
    )
    assert mcode == 1, mout
    assert mdata["ok"] is False
    assert mdata["release_records"][0]["status"] == "unknown"
    assert mdata["closed"] is False
    assert any(reason["code"] == "RELEASE_UNKNOWN" for reason in mdata["reasons"])
    assert mdata["writes"] == []

    # 5) Recover readback is also fail-closed for the missing operation.
    recover_missing = [
        "release-r5",
        "recover",
        "--project-dir",
        str(project_dir),
        "--operation-id",
        "op-missing",
        "--version",
        VERSION,
        "--package-dir",
        str(package_dir),
        *(_candidate_flags(package_dir)),
        "--json",
    ]
    xcode, xdata, xout = _run_cli(capsys, recover_missing)
    assert xcode == 1, xout
    assert xdata["ok"] is False
    assert xdata["release_record"]["status"] == "unknown"
    assert xdata["execution_performed"] is False
    assert xdata["writes"] == []

    # 6) A completed operation readback is idempotent and reports real facts.
    complete_port = LocalRefPort(
        refs={BRANCH_REF: make_auth_request().old_values[BRANCH_REF], TAG_REF: None},
        script=["ok", "ok"],
    )
    complete_result = Reconcile(
        complete_port, Journal(journal_file), clock=lambda: START
    ).run("op-complete", decision, current_candidate_id=candidate_id)
    assert complete_result.status == "complete"
    calls_before_replay = len(complete_port.calls)
    complete_replay = Reconcile(
        complete_port, Journal(journal_file), clock=lambda: START
    ).run("op-complete", decision, current_candidate_id=candidate_id)
    assert complete_replay.status == "complete"
    assert complete_replay.replayed is True
    assert len(complete_port.calls) == calls_before_replay
    ccode, cdata, cout = _run_cli(
        capsys,
        _exit_argv(
            project_dir,
            operation_ids=["op-complete"],
            package_dir=package_dir,
        ),
    )
    assert ccode == 0, cout
    assert cdata["ok"] is True
    assert cdata["release_state"] == "published"
    assert cdata["release_records"][0]["status"] == "published"
    assert cdata["closed"] is False
    recover_complete = [
        "release-r5",
        "recover",
        "--project-dir",
        str(project_dir),
        "--operation-id",
        "op-complete",
        "--version",
        VERSION,
        "--package-dir",
        str(package_dir),
        *(_candidate_flags(package_dir)),
        "--json",
    ]
    ycode, ydata, yout = _run_cli(capsys, recover_complete)
    assert ycode == 0, yout
    assert ydata["ok"] is True
    assert ydata["idempotent_replay"] is True
    assert ydata["execution_performed"] is False
    assert ydata["release_record"]["status"] == "published"

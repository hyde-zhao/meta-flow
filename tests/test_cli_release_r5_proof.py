"""R5-P3-T028 security-card proof: independent embedded copies and persistent
remediation acceptance (CHG-0045, DESIGN-R5-ENTRY, BUG-0056).

Specified negative-matrix evidence nodes
(``roadmap/R5/phases/P3/security/T028-Release.yaml``):
- N1 independent comparison (INV-1 不得拿受检入口自比):
  ``tests/test_cli_release_r5_proof.py::test_missing``
- N2 same-source integrity (INV-2 独立读取实际分发物且与当前候选一致):
  ``tests/test_cli_release_r5_proof.py::test_drift``
- N3 persistent acceptance (INV-3 未核实接收不得可关闭):
  ``tests/test_cli_release_r5_proof.py::test_owner``

Independent evidence comes from an isolated candidate wheel built offline from
the current worktree: its ``rule_copies`` module generates entry files and
embedded copies in separate directories or archives; tests never fabricate
two static copies of the expected text.  All work happens in isolated
temporary trees; no real installation, external service, Git commit/push or
publish/deploy action is performed.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from test_cli_release_r5_entry import (
    COMMIT,
    PROJECT,
    START,
    VERSION,
    _empty_task_db,
    _prepare_tree,
    _run_cli,
    _submit_real,
)
from test_release_r5_support import (
    BRANCH_REF,
    TAG_REF,
    LocalRefPort,
    make_auth_request,
    make_grant,
    make_state,
)
from test_roadmap_exit_support import (
    enter_closing,
    item_by_id,
    item_rev,
    make_engine,
    make_world,
)

from meta_flow import cli_release_r5 as r5cli
from meta_flow.release_r5 import (
    Authorize,
    Journal,
    Reconcile,
    release_record_from_reconcile,
)
from meta_flow.roadmap_exit import (
    ReleaseRecord,
    VerificationReceipt,
    read_persisted_dispositions,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
WHEEL_BUILDER = REPO_ROOT / "tests" / "test_packaging_r5.py"


@dataclass(frozen=True)
class CandidateArtifact:
    work: Path
    wheel: Path
    extracted: Path
    entries: Path
    copies: Path
    archive: Path
    extracted_copies: Path
    isolated_module_file: str


def _run_process(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    timeout: int = 300,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _isolated_env(extracted: Path, home: Path) -> dict[str, str]:
    home.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["PYTHONPATH"] = str(extracted)
    env.pop("PYTHONHOME", None)
    return env


def _run_isolated_module(
    extracted: Path,
    *,
    home: Path,
    runner: Path,
    args: list[str],
) -> tuple[int, dict[str, Any]]:
    runner.mkdir(parents=True, exist_ok=True)
    outcome = _run_process(
        [sys.executable, "-P", "-m", "meta_flow.release_r5.rule_copies", *args],
        cwd=runner,
        env=_isolated_env(extracted, home),
        timeout=120,
    )
    lines = [line for line in outcome.stdout.splitlines() if line.strip()]
    data = json.loads(lines[-1]) if lines else {}
    return outcome.returncode, data


def _copy_tree(source: Path, destination: Path) -> Path:
    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(source, destination)
    return destination


def _run_isolated_cli(
    extracted: Path,
    *,
    home: Path,
    runner: Path,
    args: list[str],
) -> tuple[int, dict[str, Any], str, str]:
    runner.mkdir(parents=True, exist_ok=True)
    outcome = _run_process(
        [
            sys.executable,
            "-P",
            "-c",
            "import sys; from meta_flow.cli import main; raise SystemExit(main())",
            *args,
        ],
        cwd=runner,
        env=_isolated_env(extracted, home),
        timeout=120,
    )
    stdout = outcome.stdout.strip()
    data: dict[str, Any] = {}
    start = stdout.find("{")
    if start != -1:
        try:
            parsed = json.loads(stdout[start:])
        except ValueError:
            parsed = {}
        if isinstance(parsed, dict):
            data = parsed
    return outcome.returncode, data, outcome.stdout, outcome.stderr


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture(scope="module")
def candidate_artifact(tmp_path_factory: pytest.TempPathFactory) -> CandidateArtifact:
    """Build the isolated 1.5.0 candidate wheel and derive independent copies."""

    work = tmp_path_factory.mktemp("t028-candidate-artifact")
    wheel_out = work / "wheel-out"
    build = _run_process(
        [
            sys.executable,
            str(WHEEL_BUILDER),
            "--version",
            VERSION,
            "--out-dir",
            str(wheel_out),
            "--keep-wheel",
        ],
        cwd=REPO_ROOT,
        timeout=600,
    )
    assert build.returncode == 0, (build.stdout, build.stderr)
    wheels = sorted(wheel_out.glob(f"meta_flow-{VERSION}-*.whl"))
    assert len(wheels) == 1, wheels
    wheel = wheels[0]

    extracted = work / "extracted"
    with zipfile.ZipFile(wheel) as archive:
        for info in archive.infolist():
            target = (extracted / info.filename).resolve()
            if extracted.resolve() not in target.parents and target != extracted.resolve():
                raise AssertionError(f"wheel 含非法路径: {info.filename}")
        archive.extractall(extracted)
    assert (extracted / "meta_flow" / "release_r5" / "rule_copies.py").is_file()

    home = work / "home"
    runner = work / "runner"
    runner.mkdir(parents=True, exist_ok=True)
    module_probe = _run_process(
        [
            sys.executable,
            "-P",
            "-c",
            "import json, meta_flow; print(json.dumps("
            "{'file': meta_flow.__file__, 'version': meta_flow.__version__}))",
        ],
        cwd=runner,
        env=_isolated_env(extracted, home),
        timeout=60,
    )
    assert module_probe.returncode == 0, (module_probe.stdout, module_probe.stderr)
    probe = json.loads(module_probe.stdout.strip().splitlines()[-1])
    module_file = str(Path(probe["file"]).resolve())
    assert Path(module_file).is_relative_to(extracted.resolve()), probe
    assert REPO_ROOT.resolve() not in Path(module_file).parents, probe
    assert probe["version"] == VERSION, probe

    entries = work / "artifact-entries"
    copies = work / "artifact-copies"
    code, generated = _run_isolated_module(
        extracted,
        home=home,
        runner=runner,
        args=[
            "generate",
            "--version",
            VERSION,
            "--project",
            PROJECT,
            "--project-kind",
            "meta-flow",
            "--entries-dir",
            str(entries),
            "--copies-dir",
            str(copies),
        ],
    )
    assert code == 0 and generated.get("ok") is True, generated
    assert len(generated.get("entries", [])) == 8, generated
    assert len(generated.get("copies", [])) == 8, generated

    archive_path = work / "distribution-copies.zip"
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(copies.rglob("*")):
            if path.is_file():
                rel = path.relative_to(copies).as_posix()
                zf.write(path, f"Embedded/{rel}")
    extracted_copies = work / "extracted-copies"
    code, extracted_result = _run_isolated_module(
        extracted,
        home=home,
        runner=runner,
        args=[
            "extract",
            "--artifact",
            str(archive_path),
            "--prefix",
            "Embedded",
            "--dest",
            str(extracted_copies),
            "--version",
            VERSION,
            "--project",
            PROJECT,
            "--project-kind",
            "meta-flow",
        ],
    )
    assert code == 0 and extracted_result.get("ok") is True, extracted_result
    assert len(extracted_result.get("extracted", [])) == 8, extracted_result
    for rel in generated["copies"]:
        assert (extracted_copies / rel).read_text(encoding="utf-8") == (
            copies / rel
        ).read_text(encoding="utf-8")

    return CandidateArtifact(
        work=work,
        wheel=wheel,
        extracted=extracted,
        entries=entries,
        copies=copies,
        archive=archive_path,
        extracted_copies=extracted_copies,
        isolated_module_file=module_file,
    )


def _check_argv(
    project_dir: Path,
    entries_dir: Path,
    *,
    embedded_dir: Path | None,
) -> list[str]:
    argv = [
        "release-r5",
        "check",
        "--project-dir",
        str(project_dir),
        "--version",
        VERSION,
        "--package-dir",
        str(entries_dir),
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
    if embedded_dir is not None:
        argv.extend(["--embedded-dir", str(embedded_dir)])
    return argv


def _preflight_argv(
    project_dir: Path,
    entries_dir: Path,
    embedded_dir: Path,
    requirements: Path,
) -> list[str]:
    return [
        "release-r5",
        "preflight",
        "--project-dir",
        str(project_dir),
        "--version",
        VERSION,
        "--package-dir",
        str(entries_dir),
        "--embedded-dir",
        str(embedded_dir),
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


def _candidate_flags(entries_dir: Path, embedded_dir: Path) -> list[str]:
    return [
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
        "--embedded-dir",
        str(embedded_dir),
    ]


def _exit_argv(
    project_dir: Path,
    entries_dir: Path,
    embedded_dir: Path,
    *,
    operation_ids: tuple[str, ...] = (),
    extra: tuple[str, ...] = (),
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
        "--package-dir",
        str(entries_dir),
        *_candidate_flags(entries_dir, embedded_dir),
    ]
    for op_id in operation_ids:
        argv.extend(["--operation-id", op_id])
    argv.extend(extra)
    argv.append("--json")
    return argv


def _recover_argv(
    project_dir: Path,
    entries_dir: Path,
    embedded_dir: Path,
    *,
    op_id: str,
    extra: tuple[str, ...] = (),
) -> list[str]:
    return [
        "release-r5",
        "recover",
        "--project-dir",
        str(project_dir),
        "--operation-id",
        op_id,
        "--version",
        VERSION,
        "--package-dir",
        str(entries_dir),
        *_candidate_flags(entries_dir, embedded_dir),
        *extra,
        "--json",
    ]


def _code_set(data: dict[str, Any]) -> set[str]:
    return {str(reason.get("code")) for reason in data.get("reasons") or ()}


# -- N1: independent comparison / missing embedded copy --------------------


def test_missing(tmp_path, monkeypatch, capsys, candidate_artifact) -> None:
    project_dir, _protected, _pkg, _home = _prepare_tree(
        tmp_path, monkeypatch, "proof-missing"
    )
    entries = _copy_tree(candidate_artifact.entries, tmp_path / "entries")
    copies = _copy_tree(candidate_artifact.copies, tmp_path / "copies")
    extracted_copies = _copy_tree(
        candidate_artifact.extracted_copies, tmp_path / "extracted-copies"
    )

    # Positive: independent entries + copies extracted from a distribution
    # archive generated by the isolated candidate wheel pass the real CLI.
    code, data, out = _run_cli(
        capsys, _check_argv(project_dir, entries, embedded_dir=extracted_copies)
    )
    assert code == 0, out
    assert data["ok"] is True
    assert data["candidate_report"]["status"] == "pass"
    assert data["candidate"]["entries"] == 8
    assert data["candidate"]["embedded_dir"] == str(extracted_copies.resolve())
    assert data["external_actions"] is False
    assert data["authorization"]["status"] == "not_performed"

    # Missing independent copy source must never degrade to self-comparison.
    missing_code, missing_data, missing_out = _run_cli(
        capsys, _check_argv(project_dir, entries, embedded_dir=None)
    )
    assert missing_code == 1, missing_out
    assert missing_data["ok"] is False
    assert missing_data["candidate_report"]["status"] == "deny"
    copy_missing = [
        finding
        for finding in missing_data["candidate_report"]["findings"]
        if finding["kind"] == "copy_missing"
    ]
    assert len(copy_missing) == 8
    assert missing_data["candidate"]["embedded_dir"] is None

    # A missing copy file in an explicit copy directory is also denied.
    partial_copies = _copy_tree(copies, tmp_path / "partial-copies")
    first_copy = sorted(partial_copies.rglob("*.md"))[0]
    relative = first_copy.relative_to(partial_copies).as_posix()
    first_copy.unlink()
    partial_code, partial_data, partial_out = _run_cli(
        capsys, _check_argv(project_dir, entries, embedded_dir=partial_copies)
    )
    assert partial_code == 1, partial_out
    assert partial_data["ok"] is False
    assert partial_data["candidate_report"]["status"] == "deny"
    assert any(
        finding["kind"] == "copy_missing" and finding["file"] == relative
        for finding in partial_data["candidate_report"]["findings"]
    )

    # Same-root alias (direct path and symlink) is rejected as self-compare.
    alias_code, alias_data, alias_out = _run_cli(
        capsys, _check_argv(project_dir, entries, embedded_dir=entries)
    )
    assert alias_code == 1, alias_out
    assert alias_data["ok"] is False
    assert "EMBEDDED_SELF_ALIAS" in _code_set(alias_data)
    symlink_alias = tmp_path / "embedded-symlink"
    symlink_alias.symlink_to(entries, target_is_directory=True)
    link_code, link_data, link_out = _run_cli(
        capsys, _check_argv(project_dir, entries, embedded_dir=symlink_alias)
    )
    assert link_code == 1, link_out
    assert link_data["ok"] is False
    assert "EMBEDDED_SELF_ALIAS" in _code_set(link_data)

    # The isolated wheel's verify tool uses the same independent files and
    # rejects the missing-copy layout.
    home = tmp_path / "isolated-home"
    runner = tmp_path / "isolated-runner"
    verify_code, verify_data = _run_isolated_module(
        candidate_artifact.extracted,
        home=home,
        runner=runner,
        args=[
            "verify",
            "--version",
            VERSION,
            "--project",
            PROJECT,
            "--project-kind",
            "meta-flow",
            "--package-dir",
            str(entries),
            "--embedded-dir",
            str(extracted_copies),
        ],
    )
    assert verify_code == 0 and verify_data.get("ok") is True, verify_data
    bad_verify_code, bad_verify_data = _run_isolated_module(
        candidate_artifact.extracted,
        home=home,
        runner=runner,
        args=[
            "verify",
            "--version",
            VERSION,
            "--project",
            PROJECT,
            "--project-kind",
            "meta-flow",
            "--package-dir",
            str(entries),
            "--embedded-dir",
            str(partial_copies),
        ],
    )
    assert bad_verify_code == 1 and bad_verify_data.get("ok") is False, bad_verify_data
    assert any(
        finding.get("kind") == "copy_missing"
        for finding in bad_verify_data.get("findings", ())
    )

    # Real command-level process from the isolated candidate artifact (wheel)
    # accepts independent copies and denies missing copies.
    iso_code, iso_data, iso_out, iso_err = _run_isolated_cli(
        candidate_artifact.extracted,
        home=tmp_path / "isolated-cli-home",
        runner=tmp_path / "isolated-cli-runner",
        args=_check_argv(project_dir, entries, embedded_dir=extracted_copies),
    )
    assert iso_code == 0, (iso_out, iso_err)
    assert iso_data.get("ok") is True, iso_data
    assert iso_data["candidate_report"]["status"] == "pass"
    iso_missing_code, iso_missing_data, iso_missing_out, iso_missing_err = (
        _run_isolated_cli(
            candidate_artifact.extracted,
            home=tmp_path / "isolated-cli-home",
            runner=tmp_path / "isolated-cli-runner",
            args=_check_argv(project_dir, entries, embedded_dir=None),
        )
    )
    assert iso_missing_code == 1, (iso_missing_out, iso_missing_err)
    assert iso_missing_data.get("ok") is False, iso_missing_data
    assert any(
        finding["kind"] == "copy_missing"
        for finding in iso_missing_data["candidate_report"]["findings"]
    )


# -- N2: same-source integrity / drift / file aliases -----------------------


def test_drift(tmp_path, monkeypatch, capsys, candidate_artifact) -> None:
    project_dir, protected_dir, _pkg, _home = _prepare_tree(
        tmp_path, monkeypatch, "proof-drift"
    )
    entries = _copy_tree(candidate_artifact.entries, tmp_path / "entries")
    copies = _copy_tree(candidate_artifact.copies, tmp_path / "copies")
    runtime, _clock, _receipt, record = _submit_real(project_dir, protected_dir)
    try:
        requirements = tmp_path / "requirements.json"
        requirements.write_text(
            json.dumps(
                {
                    "requirements": [
                        {
                            "requirement_id": "req-1",
                            "task_id": "t1",
                            "stage": "S1",
                            "round": 0,
                            "project_id": PROJECT,
                            "version": VERSION,
                            "artifact_digest": record.artifact_digest,
                        }
                    ]
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        code, data, out = _run_cli(
            capsys, _preflight_argv(project_dir, entries, copies, requirements)
        )
        assert code == 0, out
        assert data["ok"] is True
        assert data["candidate_report"]["status"] == "pass"
        assert data["precheck"]["ok"] is True
        assert data["task_records"]["receipt_states"] == {"valid": 1}
        assert data["release_execution_performed"] is False

        # Candidate content drift: mutate an actual distribution entry.
        drifted_entries = _copy_tree(entries, tmp_path / "drifted-entries")
        entry = sorted(drifted_entries.rglob("*.md"))[0]
        entry_text = entry.read_text(encoding="utf-8")
        entry.write_text(
            entry_text + "\nTAMPERED-DISTRIBUTION-RULE\n",
            encoding="utf-8",
        )
        dcode, ddata, dout = _run_cli(
            capsys,
            _preflight_argv(project_dir, drifted_entries, copies, requirements),
        )
        assert dcode == 1, dout
        assert ddata["ok"] is False
        assert ddata["candidate_report"]["status"] == "deny"
        assert any(
            finding["kind"] in {"render_mismatch", "copy_mismatch"}
            for finding in ddata["candidate_report"]["findings"]
        )

        # Embedded copy drift: mutate only the independent copy.
        drifted_copies = _copy_tree(copies, tmp_path / "drifted-copies")
        copy_file = sorted(drifted_copies.rglob("*.md"))[0]
        copy_file.write_text(
            copy_file.read_text(encoding="utf-8") + "\nSTALE-EMBEDDED-COPY\n",
            encoding="utf-8",
        )
        ccode, cdata, cout = _run_cli(
            capsys,
            _preflight_argv(project_dir, entries, drifted_copies, requirements),
        )
        assert ccode == 1, cout
        assert cdata["ok"] is False
        assert cdata["candidate_report"]["status"] == "deny"
        assert any(
            finding["kind"] == "copy_mismatch"
            for finding in cdata["candidate_report"]["findings"]
        )

        # Candidate swap: replace one entry with another role/host entry.
        swapped_entries = _copy_tree(entries, tmp_path / "swapped-entries")
        md_files = sorted(swapped_entries.rglob("*.md"))
        md_files[1].write_text(md_files[0].read_text(encoding="utf-8"), encoding="utf-8")
        scode, sdata, sout = _run_cli(
            capsys,
            _preflight_argv(project_dir, swapped_entries, copies, requirements),
        )
        assert scode == 1, sout
        assert sdata["ok"] is False
        assert sdata["candidate_report"]["status"] == "deny"

        # Same-file aliases: symlink and hardlink copy pointing at entry file.
        for label, make_link in (
            ("symlink", os.symlink),
            ("hardlink", os.link),
        ):
            alias_copies = _copy_tree(copies, tmp_path / f"alias-{label}")
            target_rel = sorted(entries.rglob("*.md"))[0].relative_to(entries)
            alias_file = alias_copies / target_rel
            if alias_file.exists():
                alias_file.unlink()
            make_link(entries / target_rel, alias_file)
            acode, adata, aout = _run_cli(
                capsys,
                _preflight_argv(project_dir, entries, alias_copies, requirements),
            )
            assert acode == 1, (label, aout)
            assert adata["ok"] is False
            assert "EMBEDDED_SELF_ALIAS" in _code_set(adata), (label, adata)

        # Same-root alias via explicit embedded-dir is denied before compare.
        rcode, rdata, rout = _run_cli(
            capsys, _preflight_argv(project_dir, entries, entries, requirements)
        )
        assert rcode == 1, rout
        assert rdata["ok"] is False
        assert "EMBEDDED_SELF_ALIAS" in _code_set(rdata)

        # Recovery: restoring the clean independent copy makes preflight pass.
        recovered = _copy_tree(copies, tmp_path / "recovered-copies")
        gcode, gdata, gout = _run_cli(
            capsys, _preflight_argv(project_dir, entries, recovered, requirements)
        )
        assert gcode == 0, gout
        assert gdata["ok"] is True
        assert gdata["precheck"]["ok"] is True
    finally:
        runtime.state_store.close()


# -- N3: persistent remediation acceptance only -----------------------------


def _far_auth_decision(candidate_id: str):
    request = make_auth_request(project=PROJECT, candidate_id=candidate_id)
    grant = make_grant(
        project=PROJECT,
        candidate_id=candidate_id,
        issued_at=START - timedelta(minutes=5),
        expires_at=datetime(2099, 1, 1, tzinfo=UTC),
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


def _partial_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    candidate_artifact: CandidateArtifact,
    *,
    op_id: str = "op-owner",
) -> tuple[Path, Path, Path, Any]:
    project_dir, _protected, _pkg, _home = _prepare_tree(
        tmp_path, monkeypatch, name
    )
    entries = _copy_tree(candidate_artifact.entries, tmp_path / f"{name}-entries")
    copies = _copy_tree(candidate_artifact.copies, tmp_path / f"{name}-copies")
    built = r5cli.build_distribution_candidate(
        project_dir,
        VERSION,
        entries,
        embedded_dir=copies,
        branch="main",
        commit=COMMIT,
        build_inputs_digest="build-1",
        dependencies_digest="deps-1",
        verification_env="local-sim",
    )
    assert built.report.status == "pass", built.report.findings
    candidate_id = built.report.candidate_id
    decision = _far_auth_decision(candidate_id)
    port = LocalRefPort(
        refs={
            BRANCH_REF: make_auth_request().old_values[BRANCH_REF],
            TAG_REF: None,
        },
        script=["ok", "lost_no_apply"],
    )
    result = Reconcile(
        port,
        Journal(r5cli.journal_path(PROJECT)),
        clock=lambda: START,
    ).run(op_id, decision, current_candidate_id=candidate_id)
    assert result.status == "partial", result
    _empty_task_db()
    return project_dir, entries, copies, built


def _persist_verified_acceptance(
    project_dir: Path,
    entries: Path,
    copies: Path,
    *,
    op_id: str = "op-owner",
) -> Path:
    built = r5cli.build_distribution_candidate(
        project_dir,
        VERSION,
        entries,
        embedded_dir=copies,
        branch="main",
        commit=COMMIT,
        build_inputs_digest="build-1",
        dependencies_digest="deps-1",
        verification_env="local-sim",
    )
    report = built.report
    assert report.status == "pass", report.findings
    record = release_record_from_reconcile(
        Journal(r5cli.journal_path(PROJECT)),
        op_id,
        version=VERSION,
        candidate_report=report,
        expected_project=PROJECT,
        expected_candidate_id=report.candidate_id,
    )
    assert record.status == "partial" and record.verified is True, record
    world = make_world(
        project=PROJECT,
        roadmap="R5",
        rev=7,
        phase="P3",
        releases=(record,),
    )
    ledger_path = r5cli.exit_ledger_path(PROJECT)
    engine = make_engine(world, ledger_path=ledger_path, authorized_user="alice")
    prepared = engine.PrepareExit("R5", 7, "P3")
    inspect = enter_closing(engine, prepared)
    item = item_by_id(inspect.items, record.release_id)
    engine.Settle(
        prepared.exit_id,
        item_rev(item),
        "verify",
        VerificationReceipt(
            verified_by="release-manager",
            status="partial",
            fields={
                "remediation_owner": "worker-fix",
                "remediation_deadline": "2027-01-31",
            },
            evidence_refs=("ev-owner-accept",),
        ),
    )
    return ledger_path


def test_owner(tmp_path, monkeypatch, capsys, candidate_artifact) -> None:
    # 1) Self-reported owner/deadline/evidence flags cannot make partial
    #    contained or closable; command status and exit judgment stay separate.
    project_dir, entries, copies, _built = _partial_case(
        tmp_path, monkeypatch, "proof-owner-self", candidate_artifact
    )
    proposal = (
        "--remediation-owner",
        "worker-fix",
        "--remediation-deadline",
        "2027-01-31",
        "--remediation-evidence",
        "unknown-credential",
    )
    code, data, out = _run_cli(
        capsys,
        _exit_argv(
            project_dir,
            entries,
            copies,
            operation_ids=("op-owner",),
            extra=proposal,
        ),
    )
    assert code == 1, out
    assert data["ok"] is False
    assert data["release_records"][0]["status"] == "partial"
    assert data["release_state"] in {"partial", "unknown"}
    assert data["closable"] is False
    assert data["closed"] is False
    assert data["writes"] == []
    assert data["external_actions"] is False
    assert "UNCONTAINED_REMEDIATION" in _code_set(data)
    assert "REMEDIATION_PROPOSAL_NOT_ACCEPTED" in _code_set(data)
    assert data["remediation_proposals"]["owner"] == "worker-fix"
    assert data["remediation_proposals"]["accepted"] is False
    assert data["command_status"]["ok"] is False
    assert data["exit_decision"]["closable"] is False
    assert data["exit_decision"]["closed"] is False
    assert data["exit_decision"]["user_final_decision_required"] is True
    assert any(
        entry["status"] == "missing"
        for entry in data["remediation_acceptances"]
    )

    # The same self-reported proposal cannot satisfy recover readback either.
    recover_code, recover_data, recover_out = _run_cli(
        capsys,
        _recover_argv(
            project_dir,
            entries,
            copies,
            op_id="op-owner",
            extra=(
                "--remediation-owner",
                "worker-fix",
                "--remediation-deadline",
                "2027-01-31",
                "--remediation-evidence",
                "unknown-credential",
            ),
        ),
    )
    assert recover_code == 1, recover_out
    assert recover_data["ok"] is False
    assert "UNCONTAINED_REMEDIATION" in _code_set(recover_data)
    assert "REMEDIATION_PROPOSAL_NOT_ACCEPTED" in _code_set(recover_data)
    assert recover_data["remediation_acceptance"]["status"] == "missing"
    assert recover_data["writes"] == []
    assert recover_data["execution_performed"] is False

    # 2) Unknown/invalid persisted credential is denied, not treated accepted.
    invalid_project, invalid_entries, invalid_copies, _ = _partial_case(
        tmp_path, monkeypatch, "proof-owner-invalid", candidate_artifact
    )
    invalid_ledger = r5cli.exit_ledger_path(PROJECT)
    invalid_ledger.parent.mkdir(parents=True, exist_ok=True)
    invalid_ledger.write_text("not-a-valid-ledger", encoding="utf-8")
    icode, idata, iout = _run_cli(
        capsys,
        _exit_argv(
            invalid_project,
            invalid_entries,
            invalid_copies,
            operation_ids=("op-owner",),
        ),
    )
    assert icode == 1, iout
    assert idata["ok"] is False
    assert idata["closable"] is False
    assert idata["closed"] is False
    assert "EXIT_LEDGER_INVALID" in _code_set(idata)
    assert "EXIT_LEDGER_INVALID" in idata["exit_decision"]["blocking_codes"]
    assert idata["writes"] == []

    # 3) A persistent verified acceptance recorded by the real RoadmapExit
    #    ledger is read independently; partial is contained, still not closed,
    #    and the persistent ledger is byte-for-byte unchanged by read-only CLI.
    valid_project, valid_entries, valid_copies, _ = _partial_case(
        tmp_path, monkeypatch, "proof-owner-valid", candidate_artifact
    )
    ledger_path = _persist_verified_acceptance(
        valid_project, valid_entries, valid_copies
    )
    ledger_before = _sha256(ledger_path)
    vcode, vdata, vout = _run_cli(
        capsys,
        _exit_argv(
            valid_project,
            valid_entries,
            valid_copies,
            operation_ids=("op-owner",),
        ),
    )
    assert vcode == 0, vout
    assert vdata["ok"] is True
    assert vdata["release_state"] == "partial"
    assert vdata["closed"] is False
    assert vdata["writes"] == []
    assert vdata["external_actions"] is False
    assert "UNCONTAINED_REMEDIATION" not in _code_set(vdata)
    assert vdata["release_records"][0]["status"] == "partial"
    assert vdata["release_records"][0]["remediation_owner"] == "worker-fix"
    acceptance = next(
        entry
        for entry in vdata["remediation_acceptances"]
        if entry["release_id"] == "release:op-owner"
    )
    assert acceptance["status"] == "verified-persistent"
    assert acceptance["owner"] == "worker-fix"
    assert acceptance["verified_by"] == "release-manager"
    assert acceptance["evidence_refs"] == ["ev-owner-accept"]
    release_item = next(
        item
        for item in vdata["release_items"]
        if item["item_id"] == "release:op-owner"
    )
    assert release_item["blocking"] is False
    # Command status (release facts verified) is distinct from the exit
    # judgment: an independent main-handoff blocker still prevents closing,
    # while the partial remediation containment is no longer blocking.
    assert vdata["command_status"]["ok"] is True
    assert vdata["exit_decision"]["closable"] is False
    assert vdata["closable"] is False
    assert "UNCONTAINED_REMEDIATION" not in vdata["exit_decision"]["blocking_codes"]
    assert "MAIN_HANDOFF_INCOMPLETE" in vdata["exit_decision"]["blocking_codes"]
    assert vdata["exit_decision"]["closed"] is False
    assert vdata["exit_decision"]["user_final_decision_required"] is True
    assert _sha256(ledger_path) == ledger_before

    # Persistent acceptance also satisfies recover readback without execution.
    rcode, rdata, rout = _run_cli(
        capsys,
        _recover_argv(valid_project, valid_entries, valid_copies, op_id="op-owner"),
    )
    assert rcode == 0, rout
    assert rdata["ok"] is True
    assert rdata["remediation_acceptance"]["status"] == "verified-persistent"
    assert rdata["release_record"]["status"] == "partial"
    assert rdata["execution_performed"] is False
    assert rdata["writes"] == []
    assert _sha256(ledger_path) == ledger_before


# -- F1: disposition type/lifecycle validation (published, unpublished, stale) --


def _journal_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    candidate_artifact: CandidateArtifact,
    *,
    op_id: str,
    script: list[str],
    atomic: bool = False,
) -> tuple[Path, Path, Path, Any, Any, Any, Any]:
    project_dir, _protected, _pkg, _home = _prepare_tree(tmp_path, monkeypatch, name)
    entries = _copy_tree(candidate_artifact.entries, tmp_path / f"{name}-entries")
    copies = _copy_tree(candidate_artifact.copies, tmp_path / f"{name}-copies")
    built = r5cli.build_distribution_candidate(
        project_dir,
        VERSION,
        entries,
        embedded_dir=copies,
        branch="main",
        commit=COMMIT,
        build_inputs_digest="build-1",
        dependencies_digest="deps-1",
        verification_env="local-sim",
    )
    assert built.report.status == "pass", built.report.findings
    candidate_id = built.report.candidate_id
    decision = _far_auth_decision(candidate_id)
    port = LocalRefPort(
        refs={
            BRANCH_REF: make_auth_request().old_values[BRANCH_REF],
            TAG_REF: None,
        },
        atomic=atomic,
        script=script,
    )
    result = Reconcile(
        port, Journal(r5cli.journal_path(PROJECT)), clock=lambda: START
    ).run(op_id, decision, current_candidate_id=candidate_id)
    _empty_task_db()
    return project_dir, entries, copies, built, decision, port, result


def _record_from_journal(built: Any, op_id: str) -> Any:
    return release_record_from_reconcile(
        Journal(r5cli.journal_path(PROJECT)),
        op_id,
        version=VERSION,
        candidate_report=built.report,
        expected_project=PROJECT,
        expected_candidate_id=built.report.candidate_id,
    )


def _unknown_release_for(record: Any) -> ReleaseRecord:
    return ReleaseRecord(
        release_id=record.release_id,
        version=record.version,
        status="unknown",
        manifest_digest=record.manifest_digest,
        candidate_id=record.candidate_id,
        verified=False,
        first_release=record.first_release,
        steps=(),
        receipts=(),
        evidence_refs=record.evidence_refs,
    )


def _persist_verify_disposition(
    record: Any,
    *,
    status: str,
    fields: dict[str, Any] | None = None,
    evidence_refs: tuple[str, ...] = ("ev-persisted-verify",),
    verified_by: str = "release-manager",
) -> Path:
    world = make_world(
        project=PROJECT,
        roadmap="R5",
        rev=7,
        phase="P3",
        releases=(record,),
    )
    ledger_path = r5cli.exit_ledger_path(PROJECT)
    engine = make_engine(world, ledger_path=ledger_path, authorized_user="alice")
    prepared = engine.PrepareExit("R5", 7, "P3")
    inspect = enter_closing(engine, prepared)
    item = item_by_id(inspect.items, record.release_id)
    engine.Settle(
        prepared.exit_id,
        item_rev(item),
        "verify",
        VerificationReceipt(
            verified_by=verified_by,
            status=status,
            fields=fields or {},
            evidence_refs=evidence_refs,
        ),
    )
    return ledger_path


def _acceptance_for_exit(data: dict[str, Any], release_id: str) -> dict[str, Any]:
    return next(
        entry
        for entry in data["remediation_acceptances"]
        if entry.get("release_id") == release_id
    )


def _tamper_disposition(ledger_path: Path, item_id: str, mutate: Any) -> None:
    conn = sqlite3.connect(str(ledger_path))
    try:
        row = conn.execute(
            "SELECT disposition_json FROM project_dispositions WHERE item_id = ?",
            (item_id,),
        ).fetchone()
        assert row is not None
        payload = json.loads(row[0])
        mutate(payload)
        conn.execute(
            "UPDATE project_dispositions SET disposition_json = ? WHERE item_id = ?",
            (json.dumps(payload, ensure_ascii=False), item_id),
        )
        conn.commit()
    finally:
        conn.close()


def test_persisted_published_unpublished_verify_readonly(
    tmp_path, monkeypatch, capsys, candidate_artifact
) -> None:
    project_dir, entries, copies, built, _decision, _port, result = _journal_case(
        tmp_path,
        monkeypatch,
        "proof-persisted-published",
        candidate_artifact,
        op_id="op-published",
        script=["ok", "ok"],
    )
    assert result.status == "complete", result
    record = _record_from_journal(built, "op-published")
    assert record.status == "published" and record.verified is True
    ledger_path = _persist_verify_disposition(
        _unknown_release_for(record),
        status="published",
        fields={
            "manifest_digest": record.manifest_digest,
            "version": VERSION,
            "receipts": ["rcpt-published-1"],
        },
        evidence_refs=("ev-published-verify",),
    )
    rows = read_persisted_dispositions(ledger_path, project=PROJECT, roadmap="R5")
    assert len(rows) == 1
    assert rows[0]["disposition"]["classification"] == "release_published"
    ledger_before = _sha256(ledger_path)

    code, data, out = _run_cli(
        capsys,
        _exit_argv(
            project_dir,
            entries,
            copies,
            operation_ids=("op-published",),
        ),
    )
    assert code == 0, out
    assert data["ok"] is True
    assert data["release_state"] == "published"
    assert data["release_records"][0]["status"] == "published"
    assert data["closed"] is False
    assert data["writes"] == []
    assert data["external_actions"] is False
    assert data["closable"] is False
    assert "REMEDIATION_ACCEPTANCE_INVALID" not in _code_set(data)
    assert (
        "REMEDIATION_ACCEPTANCE_INVALID"
        not in data["exit_decision"]["blocking_codes"]
    )
    acceptance = _acceptance_for_exit(data, "release:op-published")
    assert acceptance["status"] == "verified-persistent-readonly"
    assert acceptance["classification"] == "release_published"
    assert acceptance["applied"] is False
    assert "MAIN_HANDOFF_INCOMPLETE" in data["exit_decision"]["blocking_codes"]
    assert _sha256(ledger_path) == ledger_before

    rcode, rdata, rout = _run_cli(
        capsys,
        _recover_argv(project_dir, entries, copies, op_id="op-published"),
    )
    assert rcode == 0, rout
    assert rdata["ok"] is True
    assert rdata["release_record"]["status"] == "published"
    assert (
        rdata["remediation_acceptance"]["status"]
        == "verified-persistent-readonly"
    )
    assert (
        rdata["remediation_acceptance"]["classification"]
        == "release_published"
    )
    assert rdata["remediation_acceptance"]["applied"] is False
    assert rdata["execution_performed"] is False
    assert rdata["writes"] == []
    assert _sha256(ledger_path) == ledger_before

    up_dir, up_entries, up_copies, up_built, _d, _p, up_result = _journal_case(
        tmp_path,
        monkeypatch,
        "proof-persisted-unpublished",
        candidate_artifact,
        op_id="op-unpublished",
        script=["reject"],
        atomic=True,
    )
    assert up_result.status == "not_applied", up_result
    up_record = _record_from_journal(up_built, "op-unpublished")
    assert up_record.status == "unpublished" and up_record.verified is True
    up_ledger = _persist_verify_disposition(
        _unknown_release_for(up_record),
        status="unpublished",
        fields={"version": VERSION},
        evidence_refs=("ev-unpublished-verify",),
    )
    rows = read_persisted_dispositions(up_ledger, project=PROJECT, roadmap="R5")
    assert len(rows) == 1
    assert rows[0]["disposition"]["classification"] == "release_unpublished"
    up_before = _sha256(up_ledger)

    ucode, udata, uout = _run_cli(
        capsys,
        _exit_argv(
            up_dir,
            up_entries,
            up_copies,
            operation_ids=("op-unpublished",),
        ),
    )
    assert ucode == 0, uout
    assert udata["ok"] is True
    assert udata["release_state"] == "unpublished"
    assert udata["release_records"][0]["status"] == "unpublished"
    assert udata["closed"] is False
    assert udata["writes"] == []
    assert udata["external_actions"] is False
    assert "REMEDIATION_ACCEPTANCE_INVALID" not in _code_set(udata)
    assert (
        "REMEDIATION_ACCEPTANCE_INVALID"
        not in udata["exit_decision"]["blocking_codes"]
    )
    u_acceptance = _acceptance_for_exit(udata, "release:op-unpublished")
    assert u_acceptance["status"] == "verified-persistent-readonly"
    assert u_acceptance["classification"] == "release_unpublished"
    assert u_acceptance["applied"] is False
    assert _sha256(up_ledger) == up_before

    urcode, urdata, urout = _run_cli(
        capsys,
        _recover_argv(up_dir, up_entries, up_copies, op_id="op-unpublished"),
    )
    assert urcode == 0, urout
    assert urdata["ok"] is True
    assert urdata["release_record"]["status"] == "unpublished"
    assert (
        urdata["remediation_acceptance"]["status"]
        == "verified-persistent-readonly"
    )
    assert (
        urdata["remediation_acceptance"]["classification"]
        == "release_unpublished"
    )
    assert urdata["execution_performed"] is False
    assert urdata["writes"] == []
    assert _sha256(up_ledger) == up_before


def test_stale_partial_disposition_not_reused_after_reopen(
    tmp_path, monkeypatch, capsys, candidate_artifact
) -> None:
    project_dir, entries, copies, built, decision, port, result = _journal_case(
        tmp_path,
        monkeypatch,
        "proof-stale-partial",
        candidate_artifact,
        op_id="op-stale",
        script=["ok", "lost_no_apply"],
    )
    assert result.status == "partial", result
    partial_record = _record_from_journal(built, "op-stale")
    assert partial_record.status == "partial" and partial_record.verified is True
    ledger_path = _persist_verify_disposition(
        partial_record,
        status="partial",
        fields={
            "remediation_owner": "worker-fix",
            "remediation_deadline": "2027-01-31",
        },
        evidence_refs=("ev-partial-accept",),
    )
    rows = read_persisted_dispositions(ledger_path, project=PROJECT, roadmap="R5")
    assert rows[0]["disposition"]["classification"] == "release_partial"

    # Reopen the same operation (BUG-0053 shape) and complete it: the journal
    # becomes complete/published while the old partial disposition remains.
    resumed = Reconcile(
        LocalRefPort(refs=dict(port.refs), script=["ok"]),
        Journal(r5cli.journal_path(PROJECT)),
        clock=lambda: START,
    ).run(
        "op-stale",
        decision,
        current_candidate_id=built.report.candidate_id,
    )
    assert resumed.status == "complete", resumed
    published_record = _record_from_journal(built, "op-stale")
    assert published_record.status == "published"
    assert published_record.verified is True
    assert published_record.remediation_owner is None
    ledger_before = _sha256(ledger_path)

    code, data, out = _run_cli(
        capsys,
        _exit_argv(
            project_dir,
            entries,
            copies,
            operation_ids=("op-stale",),
        ),
    )
    assert code == 0, out
    assert data["ok"] is True
    assert data["release_state"] == "published"
    assert data["release_records"][0]["status"] == "published"
    assert data["release_records"][0]["remediation_owner"] is None
    assert data["closed"] is False
    assert data["writes"] == []
    assert data["external_actions"] is False
    assert "REMEDIATION_ACCEPTANCE_INVALID" not in _code_set(data)
    assert (
        "REMEDIATION_ACCEPTANCE_INVALID"
        not in data["exit_decision"]["blocking_codes"]
    )
    acceptance = _acceptance_for_exit(data, "release:op-stale")
    assert acceptance["status"] == "ignored-not-applicable"
    assert acceptance["classification"] == "release_partial"
    assert acceptance["record_status"] == "published"
    assert acceptance["applied"] is False
    assert "不一致" in acceptance["reason"]
    assert _sha256(ledger_path) == ledger_before

    rcode, rdata, rout = _run_cli(
        capsys,
        _recover_argv(project_dir, entries, copies, op_id="op-stale"),
    )
    assert rcode == 0, rout
    assert rdata["ok"] is True
    assert rdata["release_record"]["status"] == "published"
    assert rdata["release_record"]["remediation_owner"] is None
    assert rdata["remediation_acceptance"]["status"] == "ignored-not-applicable"
    assert (
        rdata["remediation_acceptance"]["classification"]
        == "release_partial"
    )
    assert rdata["remediation_acceptance"]["record_status"] == "published"
    assert rdata["execution_performed"] is False
    assert rdata["writes"] == []
    assert _sha256(ledger_path) == ledger_before


def test_persisted_disposition_negative_and_blocking_codes(
    tmp_path, monkeypatch, capsys, candidate_artifact
) -> None:
    # (a) A published-typed persisted disposition cannot contain a partial
    #     record; the partial record stays blocked and the disposition is
    #     reported as not applicable rather than invalid.
    project_dir, entries, copies, built, _d, _p, result = _journal_case(
        tmp_path,
        monkeypatch,
        "proof-negative-mismatch",
        candidate_artifact,
        op_id="op-mismatch",
        script=["ok", "lost_no_apply"],
    )
    assert result.status == "partial", result
    partial_record = _record_from_journal(built, "op-mismatch")
    ledger_path = _persist_verify_disposition(
        _unknown_release_for(partial_record),
        status="published",
        fields={
            "manifest_digest": partial_record.manifest_digest,
            "version": VERSION,
            "receipts": ["rcpt-mismatch"],
        },
        evidence_refs=("ev-mismatch-published",),
    )
    ledger_before = _sha256(ledger_path)
    code, data, out = _run_cli(
        capsys,
        _exit_argv(
            project_dir,
            entries,
            copies,
            operation_ids=("op-mismatch",),
        ),
    )
    assert code == 1, out
    assert data["ok"] is False
    assert data["release_records"][0]["status"] == "partial"
    assert data["closable"] is False
    assert data["closed"] is False
    assert data["writes"] == []
    assert "UNCONTAINED_REMEDIATION" in _code_set(data)
    assert "UNCONTAINED_REMEDIATION" in data["exit_decision"]["blocking_codes"]
    assert "REMEDIATION_ACCEPTANCE_INVALID" not in _code_set(data)
    assert (
        "REMEDIATION_ACCEPTANCE_INVALID"
        not in data["exit_decision"]["blocking_codes"]
    )
    acceptance = _acceptance_for_exit(data, "release:op-mismatch")
    assert acceptance["status"] == "ignored-not-applicable"
    assert acceptance["classification"] == "release_published"
    assert acceptance["record_status"] == "partial"
    assert _sha256(ledger_path) == ledger_before

    rcode, rdata, rout = _run_cli(
        capsys,
        _recover_argv(project_dir, entries, copies, op_id="op-mismatch"),
    )
    assert rcode == 1, rout
    assert rdata["ok"] is False
    assert rdata["release_record"]["status"] == "partial"
    assert (
        rdata["remediation_acceptance"]["status"]
        == "ignored-not-applicable"
    )
    assert "UNCONTAINED_REMEDIATION" in _code_set(rdata)
    assert rdata["execution_performed"] is False
    assert rdata["writes"] == []
    assert _sha256(ledger_path) == ledger_before

    # (b) A tampered/invalid persisted partial acceptance is rejected and the
    #     ledger blocker is reflected consistently in both reasons and
    #     exit_decision.blocking_codes.
    bad_dir, bad_entries, bad_copies, bad_built, _bd, _bp, bad_result = (
        _journal_case(
            tmp_path,
            monkeypatch,
            "proof-negative-tamper",
            candidate_artifact,
            op_id="op-tamper",
            script=["ok", "lost_no_apply"],
        )
    )
    assert bad_result.status == "partial", bad_result
    bad_record = _record_from_journal(bad_built, "op-tamper")
    bad_ledger = _persist_verify_disposition(
        bad_record,
        status="partial",
        fields={
            "remediation_owner": "worker-fix",
            "remediation_deadline": "2027-01-31",
        },
        evidence_refs=("ev-tamper-accept",),
    )

    def _drop_owner(payload: dict[str, Any]) -> None:
        payload["override"]["remediation_owner"] = ""

    _tamper_disposition(bad_ledger, bad_record.release_id, _drop_owner)
    bad_before = _sha256(bad_ledger)
    bcode, bdata, bout = _run_cli(
        capsys,
        _exit_argv(
            bad_dir,
            bad_entries,
            bad_copies,
            operation_ids=("op-tamper",),
        ),
    )
    assert bcode == 1, bout
    assert bdata["ok"] is False
    assert bdata["closable"] is False
    assert bdata["closed"] is False
    assert bdata["writes"] == []
    assert "REMEDIATION_ACCEPTANCE_INVALID" in _code_set(bdata)
    assert (
        "REMEDIATION_ACCEPTANCE_INVALID"
        in bdata["exit_decision"]["blocking_codes"]
    )
    bad_acceptance = _acceptance_for_exit(bdata, "release:op-tamper")
    assert bad_acceptance["status"] == "invalid"
    assert "remediation_owner" in bad_acceptance["reason"]
    assert bdata["release_records"][0]["status"] == "partial"
    assert _sha256(bad_ledger) == bad_before

    brcode, brdata, brout = _run_cli(
        capsys,
        _recover_argv(bad_dir, bad_entries, bad_copies, op_id="op-tamper"),
    )
    assert brcode == 1, brout
    assert brdata["ok"] is False
    assert brdata["remediation_acceptance"]["status"] == "invalid"
    assert "REMEDIATION_ACCEPTANCE_INVALID" in _code_set(brdata)
    assert brdata["execution_performed"] is False
    assert brdata["writes"] == []
    assert _sha256(bad_ledger) == bad_before

    # (c) A partial disposition from a different candidate lifecycle is not
    #     applicable to the current partial record and cannot contain it.
    cand_dir, cand_entries, cand_copies, cand_built, _cd, _cp, cand_result = (
        _journal_case(
            tmp_path,
            monkeypatch,
            "proof-negative-candidate",
            candidate_artifact,
            op_id="op-candidate",
            script=["ok", "lost_no_apply"],
        )
    )
    assert cand_result.status == "partial", cand_result
    current_record = _record_from_journal(cand_built, "op-candidate")
    stale_record = ReleaseRecord(
        release_id=current_record.release_id,
        version=current_record.version,
        status="partial",
        manifest_digest="manifest-old-candidate",
        candidate_id="candidate-old",
        verified=False,
        steps=(),
        receipts=("rcpt-old-candidate",),
        evidence_refs=current_record.evidence_refs,
    )
    cand_ledger = _persist_verify_disposition(
        stale_record,
        status="partial",
        fields={
            "remediation_owner": "worker-fix",
            "remediation_deadline": "2027-01-31",
        },
        evidence_refs=("ev-old-candidate",),
    )
    rows = read_persisted_dispositions(cand_ledger, project=PROJECT, roadmap="R5")
    assert rows[0]["disposition"]["classification"] == "release_partial"
    assert rows[0]["disposition"]["override"]["candidate_id"] == "candidate-old"
    cand_before = _sha256(cand_ledger)
    ccode, cdata, cout = _run_cli(
        capsys,
        _exit_argv(
            cand_dir,
            cand_entries,
            cand_copies,
            operation_ids=("op-candidate",),
        ),
    )
    assert ccode == 1, cout
    assert cdata["ok"] is False
    assert cdata["release_records"][0]["status"] == "partial"
    assert "UNCONTAINED_REMEDIATION" in _code_set(cdata)
    assert "REMEDIATION_ACCEPTANCE_INVALID" not in _code_set(cdata)
    assert (
        "REMEDIATION_ACCEPTANCE_INVALID"
        not in cdata["exit_decision"]["blocking_codes"]
    )
    cand_acceptance = _acceptance_for_exit(cdata, "release:op-candidate")
    assert cand_acceptance["status"] == "ignored-not-applicable"
    assert "候选" in cand_acceptance["reason"]
    assert _sha256(cand_ledger) == cand_before
    crcode, crdata, crout = _run_cli(
        capsys,
        _recover_argv(cand_dir, cand_entries, cand_copies, op_id="op-candidate"),
    )
    assert crcode == 1, crout
    assert crdata["ok"] is False
    assert crdata["remediation_acceptance"]["status"] == "ignored-not-applicable"
    assert "UNCONTAINED_REMEDIATION" in _code_set(crdata)
    assert _sha256(cand_ledger) == cand_before


def test_exit_release_fact_invalid_in_blocking_codes(
    tmp_path, monkeypatch, capsys, candidate_artifact
) -> None:
    project_dir, entries, copies, _built, _d, _p, result = _journal_case(
        tmp_path,
        monkeypatch,
        "proof-fact-invalid",
        candidate_artifact,
        op_id="op-fact-invalid",
        script=["ok", "ok"],
    )
    assert result.status == "complete", result
    code, data, out = _run_cli(
        capsys,
        _exit_argv(
            project_dir,
            entries,
            copies,
            operation_ids=("op-fact-invalid",),
            extra=("--build-inputs-digest", "build-2"),
        ),
    )
    assert code == 1, out
    assert data["ok"] is False
    assert data["release_records"][0]["status"] == "unknown"
    assert data["release_facts_ok"] is False
    assert data["closable"] is False
    assert data["closed"] is False
    assert data["writes"] == []
    assert data["validation_details"]
    assert "RELEASE_FACT_INVALID" in _code_set(data)
    assert "RELEASE_FACT_INVALID" in data["exit_decision"]["blocking_codes"]
    assert "RELEASE_UNKNOWN" in data["exit_decision"]["blocking_codes"]

"""R5-P3-T027: CLI registration compatibility, candidate check, readback and
legacy/R5 boundary behavior (CHG-0045, DESIGN-R5-ENTRY).
"""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

from test_cli_release_r5_entry import (
    COMMIT,
    PROJECT,
    START,
    VERSION,
    _embedded_dir,
    _open_runtime,
    _prepare_tree,
    _requirements_file,
    _run_cli,
)
from test_task_flow_support import make_task

from meta_flow import cli as legacy_cli
from meta_flow import cli_release_r5 as r5cli
from meta_flow.authority import ManualClock
from meta_flow.state_store import StateStore
from meta_flow.task_flow import StateStoreTaskFlowStore, TaskFlow, task_flow_store_authorizer


def _subparsers_action(parser: argparse.ArgumentParser) -> argparse._SubParsersAction:
    return next(
        action
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
    )


def _check_argv(
    project_dir: Path,
    package_dir: Path,
    embedded_dir: Path | None = None,
) -> list[str]:
    return [
        "release-r5",
        "check",
        "--project-dir",
        str(project_dir),
        "--version",
        VERSION,
        "--package-dir",
        str(package_dir),
        "--embedded-dir",
        str(embedded_dir if embedded_dir is not None else _embedded_dir(package_dir)),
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


def test_register_preserves_legacy_dispatch_and_exposes_r5_commands() -> None:
    from meta_flow import cli_r5

    parser = legacy_cli.build_parser()
    sub = _subparsers_action(parser)
    # T026 cli_r5 calls cli_release_r5.register(subparsers) after legacy commands.
    assert "release-r5" in sub.choices
    assert "meta_flow.cli_release_r5" in cli_r5.optional_registration()["registered"]
    release_sub = {
        name: child
        for action in sub.choices["release"]._actions
        if isinstance(action, argparse._SubParsersAction)
        for name, child in action.choices.items()
    }
    phase_sub = {
        name: child
        for action in sub.choices["phase"]._actions
        if isinstance(action, argparse._SubParsersAction)
        for name, child in action.choices.items()
    }
    roadmap_sub = {
        name: child
        for action in sub.choices["roadmap"]._actions
        if isinstance(action, argparse._SubParsersAction)
        for name, child in action.choices.items()
    }
    original_preflight = legacy_cli._cmd_release_preflight
    original_check = legacy_cli._cmd_release_check
    original_phase_exit = legacy_cli._cmd_phase_exit
    original_roadmap_close = legacy_cli._cmd_roadmap_close
    original_freeze = legacy_cli._cmd_release_freeze

    r5_parser = r5cli.register(sub)
    assert r5_parser is not None
    assert r5_parser is sub.choices["release-r5"]
    r5_sub = {
        name: child
        for action in r5_parser._actions
        if isinstance(action, argparse._SubParsersAction)
        for name, child in action.choices.items()
    }
    assert set(r5_sub) == {"preflight", "check", "recover", "exit"}

    # Legacy commands keep their original dispatch function behind the wrapper.
    for child, original in (
        (release_sub["preflight"], original_preflight),
        (release_sub["check"], original_check),
        (phase_sub["exit"], original_phase_exit),
        (roadmap_sub["close"], original_roadmap_close),
    ):
        wrapped = child.get_default("func")
        assert getattr(wrapped, "_mf_r5_wrapper", False) is True
        assert getattr(wrapped, "_mf_legacy_func", None) is original
    assert release_sub["freeze"].get_default("func") is original_freeze

    parsed_legacy = parser.parse_args(["release", "preflight", "--version", VERSION])
    assert parsed_legacy.r5 is False
    parsed_legacy_check = parser.parse_args(["release", "check", "--version", VERSION])
    assert parsed_legacy_check.r5 is False
    parsed_r5 = parser.parse_args(
        [
            "release",
            "preflight",
            "--r5",
            "--version",
            VERSION,
            "--package-dir",
            "pkg",
            "--requirements",
            "req.json",
        ]
    )
    assert parsed_r5.r5 is True
    assert getattr(parsed_r5.func, "_mf_r5_wrapper", False) is True
    parsed_phase = parser.parse_args(
        ["phase", "exit", "--r5", "--roadmap", "R5", "--rev", "7", "--phase", "P3"]
    )
    assert parsed_phase.r5 is True
    assert getattr(parsed_phase.func, "_mf_r5_wrapper", False) is True
    parsed_close = parser.parse_args(
        ["roadmap", "close", "R5", "--r5", "--rev", "7", "--phase", "P3"]
    )
    assert parsed_close.r5 is True
    assert parsed_close.roadmap_id == "R5"
    parsed_recover = parser.parse_args(
        [
            "release",
            "recover",
            "--operation-id",
            "op-1",
            "--version",
            VERSION,
        ]
    )
    assert parsed_recover.func.__name__ == "_cmd_recover"
    parsed_exit = parser.parse_args(
        ["release-r5", "exit", "--roadmap", "R5", "--rev", "7", "--phase", "P3"]
    )
    assert parsed_exit.func.__name__ == "_cmd_exit"
    # Idempotent registration must not duplicate parsers.
    same = r5cli.register(sub)
    assert same is r5_parser


def test_state_dir_and_journal_layout(tmp_path, monkeypatch) -> None:
    root = tmp_path.resolve()
    assert r5cli.project_state_dir(PROJECT, store_root=root) == (
        root / "projects" / PROJECT / "state"
    )
    assert r5cli.task_db_path(PROJECT, store_root=root) == (
        root / "projects" / PROJECT / "state" / "task_flow.sqlite"
    )
    assert r5cli.journal_path(PROJECT, store_root=root) == (
        root / "projects" / PROJECT / "state" / "release_journal.json"
    )
    home = root / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    assert r5cli.project_state_dir(PROJECT) == (
        home / ".meta-flow" / "projects" / PROJECT / "state"
    )


def test_check_distribution_positive_negative_and_embedded_copy(tmp_path, monkeypatch, capsys) -> None:
    project_dir, _protected, package_dir, home = _prepare_tree(
        tmp_path, monkeypatch, "check"
    )
    code, data, out = _run_cli(capsys, _check_argv(project_dir, package_dir))
    assert code == 0, out
    assert data["ok"] is True
    assert data["candidate_report"]["status"] == "pass"
    assert data["candidate_report"]["evidence_valid"] is True
    assert data["external_actions"] is False
    # Read-only commands must not create private state files.
    state_dir = home / ".meta-flow" / "projects" / PROJECT / "state"
    assert not (state_dir / "release_journal.json").exists()
    assert not (state_dir / "task_flow.sqlite").exists()

    # Missing actual distribution entry is denied.
    missing_package = tmp_path / "missing-package"
    shutil.copytree(package_dir, missing_package)
    deleted = next(missing_package.rglob("*.md"))
    deleted.unlink()
    mcode, mdata, _ = _run_cli(
        capsys,
        _check_argv(
            project_dir,
            missing_package,
            embedded_dir=_embedded_dir(package_dir),
        ),
    )
    assert mcode == 1
    assert mdata["ok"] is False
    assert mdata["candidate_report"]["status"] == "deny"
    assert any(
        finding["kind"] == "missing_entry"
        for finding in mdata["candidate_report"]["findings"]
    )

    # Embedded copy drift is denied (actual package copy mismatch).
    embedded = tmp_path / "embedded-drift"
    shutil.copytree(_embedded_dir(package_dir), embedded)
    altered = next(embedded.rglob("*.md"))
    altered.write_text(
        altered.read_text(encoding="utf-8") + "\nOLD-EMBEDDED-COPY\n",
        encoding="utf-8",
    )
    ecode, edata, _ = _run_cli(
        capsys, _check_argv(project_dir, package_dir, embedded_dir=embedded)
    )
    assert ecode == 1
    assert edata["ok"] is False
    assert any(
        finding["kind"] == "copy_mismatch"
        for finding in edata["candidate_report"]["findings"]
    )


def test_store_root_override_isolates_private_state(tmp_path, monkeypatch, capsys) -> None:
    project_dir, _protected, package_dir, _home = _prepare_tree(
        tmp_path, monkeypatch, "store-root"
    )
    store_root = tmp_path / "store"
    code, data, out = _run_cli(
        capsys,
        [*_check_argv(project_dir, package_dir), "--store-root", str(store_root)],
    )
    assert code == 0, out
    assert data["ok"] is True
    assert data["project"]["store_root"] == str(store_root.resolve())
    assert data["state"]["state_dir"] == str(
        store_root.resolve() / "projects" / PROJECT / "state"
    )
    # Private state root inside the project copy is rejected.
    inside_root = project_dir / "private-state"
    bad_code, bad_data, _ = _run_cli(
        capsys,
        [*_check_argv(project_dir, package_dir), "--store-root", str(inside_root)],
    )
    assert bad_code == 1
    assert bad_data["ok"] is False
    assert bad_data["reasons"][0]["code"] == "DENIED"


def test_candidate_binding_checks_local_git_head(tmp_path, monkeypatch, capsys) -> None:
    project_dir, _protected, package_dir, _home = _prepare_tree(
        tmp_path, monkeypatch, "git-head"
    )
    git_dir = project_dir / ".git"
    (git_dir / "refs" / "heads").mkdir(parents=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    head_commit = "b" * 40
    (git_dir / "refs" / "heads" / "main").write_text(
        head_commit + "\n", encoding="utf-8"
    )
    mismatch_code, mismatch_data, _ = _run_cli(
        capsys, _check_argv(project_dir, package_dir)
    )
    assert mismatch_code == 1
    assert mismatch_data["reasons"][0]["code"] == "CANDIDATE_MISMATCH"

    auto_argv = [
        "release-r5",
        "check",
        "--project-dir",
        str(project_dir),
        "--version",
        VERSION,
        "--package-dir",
        str(package_dir),
        "--embedded-dir",
        str(_embedded_dir(package_dir)),
        "--build-inputs-digest",
        "build-1",
        "--dependencies-digest",
        "deps-1",
        "--verification-env",
        "local-sim",
        "--json",
    ]
    auto_code, auto_data, auto_out = _run_cli(capsys, auto_argv)
    assert auto_code == 0, auto_out
    assert auto_data["candidate"]["binding"]["branch"] == "main"
    assert auto_data["candidate"]["binding"]["commit"] == head_commit


def test_exit_reads_real_taskflow_open_task_without_writing(tmp_path, monkeypatch, capsys) -> None:
    project_dir, protected_dir, _package_dir, _home = _prepare_tree(
        tmp_path, monkeypatch, "exit-task"
    )
    runtime = _open_runtime(project_dir, protected_dir, ManualClock(START))
    try:
        runtime.flow.register(
            make_task(
                "open-task",
                project=PROJECT,
                with_review=False,
                obligations=("finish remaining work",),
            )
        )
    finally:
        runtime.state_store.close()
    code, data, out = _run_cli(
        capsys,
        [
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
        ],
    )
    assert code == 0, out
    assert data["ok"] is True
    assert data["task_facts"]["task_count"] == 1
    assert data["closed"] is False
    assert data["writes"] == []
    assert data["closable"] is False
    assert data["command_status"]["ok"] is True
    assert data["exit_decision"]["closable"] is False
    assert data["exit_decision"]["closed"] is False
    assert any(
        code in {"UNRESOLVED_RESPONSIBILITY", "OPEN_RESPONSIBILITY"}
        for code in data["exit_decision"]["blocking_codes"]
    )
    assert any(
        reason["code"] in {"UNRESOLVED_RESPONSIBILITY", "OPEN_RESPONSIBILITY"}
        for reason in data["reasons"]
    )
    # Exit preflight must not mutate persisted TaskFlow state.
    db_path = r5cli.task_db_path(PROJECT)
    store = StateStore(
        PROJECT, db_path, authorizer=task_flow_store_authorizer, create=False
    )
    try:
        flow = TaskFlow(store=StateStoreTaskFlowStore(store, PROJECT))
        assert flow.task(PROJECT, "open-task").open is True
    finally:
        store.close()


def test_preflight_requires_bound_task_db(tmp_path, monkeypatch, capsys) -> None:
    project_dir, _protected, package_dir, _home = _prepare_tree(
        tmp_path, monkeypatch, "no-db"
    )
    requirements = _requirements_file(
        tmp_path / "requirements.json",
        "sha256:" + "0" * 64,
    )
    code, data, _ = _run_cli(
        capsys,
        [
            "release-r5",
            "preflight",
            "--project-dir",
            str(project_dir),
            "--version",
            VERSION,
            "--package-dir",
            str(package_dir),
            "--embedded-dir",
            str(_embedded_dir(package_dir)),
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
        ],
    )
    assert code == 1
    assert data["ok"] is False
    assert data["reasons"][0]["code"] == "TASK_DB_MISSING"


def test_recover_rejects_legacy_journal_and_does_not_create_state(tmp_path, monkeypatch, capsys) -> None:
    project_dir, _protected, _package_dir, _home = _prepare_tree(
        tmp_path, monkeypatch, "legacy-journal"
    )
    journal_file = r5cli.journal_path(PROJECT)
    journal_file.parent.mkdir(parents=True, exist_ok=True)
    legacy_content = json.dumps(
        {"schema": "1.3.8-release-record", "operations": {"op-old": {}}}
    )
    journal_file.write_text(legacy_content, encoding="utf-8")
    code, data, _ = _run_cli(
        capsys,
        [
            "release-r5",
            "recover",
            "--project-dir",
            str(project_dir),
            "--operation-id",
            "op-old",
            "--version",
            VERSION,
            "--json",
        ],
    )
    assert code == 1
    assert data["ok"] is False
    assert data["reasons"][0]["code"] == "JOURNAL_INVALID"
    assert journal_file.read_text(encoding="utf-8") == legacy_content
    journal_file.unlink()

    missing_code, missing_data, _ = _run_cli(
        capsys,
        [
            "release-r5",
            "recover",
            "--project-dir",
            str(project_dir),
            "--operation-id",
            "op-none",
            "--version",
            VERSION,
            "--json",
        ],
    )
    assert missing_code == 1
    assert missing_data["ok"] is False
    assert any(
        reason["code"] == "JOURNAL_OPERATION_MISSING"
        for reason in missing_data["reasons"]
    )
    assert not journal_file.exists()


def test_exit_r5_rejects_force_and_missing_task_db(tmp_path, monkeypatch, capsys) -> None:
    project_dir, _protected, _package_dir, _home = _prepare_tree(
        tmp_path, monkeypatch, "exit-guards"
    )
    force_code, force_data, _ = _run_cli(
        capsys,
        [
            "phase",
            "exit",
            "--r5",
            "--project-dir",
            str(project_dir),
            "--roadmap",
            "R5",
            "--rev",
            "7",
            "--phase",
            "P3",
            "--force",
            "--json",
        ],
    )
    assert force_code == 1
    assert force_data["ok"] is False
    assert force_data["reasons"][0]["code"] == "INPUT_INVALID"

    empty_code, empty_data, _ = _run_cli(
        capsys,
        [
            "phase",
            "exit",
            "--r5",
            "--project-dir",
            str(project_dir),
            "--roadmap",
            "R5",
            "--rev",
            "7",
            "--phase",
            "P3",
            "--empty",
            "--json",
        ],
    )
    assert empty_code == 1
    assert empty_data["reasons"][0]["code"] == "INPUT_INVALID"

    db_code, db_data, _ = _run_cli(
        capsys,
        [
            "roadmap",
            "close",
            "R5",
            "--r5",
            "--project-dir",
            str(project_dir),
            "--rev",
            "7",
            "--phase",
            "P3",
            "--json",
        ],
    )
    assert db_code == 1
    assert db_data["ok"] is False
    assert db_data["reasons"][0]["code"] == "TASK_DB_MISSING"

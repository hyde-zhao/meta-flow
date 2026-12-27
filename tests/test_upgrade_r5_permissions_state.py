"""R5-P3-T040 legacy permission exceptions and workspace state protection.

Security card R5-P3-T040 (security/T040-Upgrade.yaml) negative-matrix nodes:
* N1 ``test_mode``     -- only the exact real 1.3.8 known file/mode pair
  (``.claude/settings.json`` 0600) is accepted as a legacy permission
  baseline; other managed-file mode differences are rejected with
  ``PERMISSION_DIFF`` and leave original bytes/permissions untouched, while
  the normal legacy direct upgrade still applies.
* N2 ``test_sync``     -- ``workspace sync`` validation failures and
  ``--check`` never initialize boundary/snapshot/process state; clean sync
  creates only missing artifacts and repeats are zero-write.
* N3 ``test_existing`` -- existing boundary/snapshot/process bytes,
  permissions and user content are never rewritten; only a normally missing
  state file is created and repeated syncs write nothing.

Every scenario runs in isolated temporary directories and temporary
HOME/META_FLOW_HOME; no real workspace install, current environment, host
session, external service, Git commit, push, release or deployment is used.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest
import yaml
from host_session import start_session

from meta_flow import cli, install, templates, workspace
from meta_flow.global_store import bootstrap
from meta_flow.host_adapter import CURRENT_RULE_VERSION
from meta_flow.upgrade_r5.errors import CONFLICT_PERMISSION_DIFF
from meta_flow.upgrade_r5.models import TARGET_VERSION

# ---------------------------------------------------------------------------
# Common helpers
# ---------------------------------------------------------------------------


def _write(path: Path, text: str, mode: int | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if mode is not None:
        path.chmod(mode)
    return path


def _write_json(path: Path, payload: Any, mode: int | None = None) -> Path:
    return _write(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n", mode)


def _write_yaml(path: Path, payload: Any) -> Path:
    return _write(path, yaml.safe_dump(payload, sort_keys=False, allow_unicode=True))


def _run_cli(
    args: list[Any], capsys: pytest.CaptureFixture[str]
) -> tuple[int, str, str]:
    capsys.readouterr()
    rc = cli.main([str(item) for item in args])
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def _tree_snapshot(root: Path) -> dict[str, tuple[Any, ...]]:
    """Record path -> bytes digest/symlink target, mode and mtime (ns)."""
    result: dict[str, tuple[Any, ...]] = {}
    if not root.exists():
        return result
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        st = path.lstat()
        mode = stat.S_IMODE(st.st_mode)
        if path.is_symlink():
            result[rel] = ("symlink", os.readlink(path), mode, st.st_mtime_ns)
        elif path.is_dir():
            result[rel] = ("dir", mode, st.st_mtime_ns)
        else:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            result[rel] = ("file", digest, mode, st.st_mtime_ns)
    return result


def _file_state(path: Path) -> tuple[str, int, int]:
    st = path.lstat()
    return (
        hashlib.sha256(path.read_bytes()).hexdigest(),
        stat.S_IMODE(st.st_mode),
        st.st_mtime_ns,
    )


# ---------------------------------------------------------------------------
# N1 / A1: real legacy 1.3.8 machine fixture + public Upgrade CLI helpers
# ---------------------------------------------------------------------------


def _activate_machine(
    machine: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path]:
    home = machine / "home"
    global_home = home / ".meta-flow"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("META_FLOW_HOME", str(global_home))
    for name in (
        "CLAUDE_CODE_SESSION_ID",
        "CODEX_THREAD_ID",
        "CODEX_SESSION_ID",
        "MF_ROLE",
        "MF_ACTOR",
    ):
        monkeypatch.delenv(name, raising=False)
    bootstrap()
    return home, global_home


def _write_package_metadata(machine: Path, version: str = "1.3.8") -> None:
    _write(
        machine / "dist" / f"meta_flow-{version}.dist-info" / "METADATA",
        (
            "Metadata-Version: 2.1\n"
            "Name: meta-flow\n"
            f"Version: {version}\n"
            "Summary: meta-flow distribution\n"
        ),
    )
    _write(
        machine / "bin" / "mf",
        f"#!/usr/bin/env python3\n# meta-flow cli {version}\n",
        mode=0o755,
    )
    _write_json(
        machine / "cli_probe.json",
        {
            "command_name": "mf",
            "executable": "bin/mf",
            "resolution_chain": ["bin/mf"],
            "loaded_from": "bin/mf",
            "running_version": version,
            "version_output": f"meta-flow {version}",
            "inventory_command": False,
            "capabilities": {
                "session_start_hook": True,
                "skills": False,
                "inventory_command": False,
            },
        },
    )


def _legacy_settings_payload(role: str) -> dict[str, Any]:
    return {
        "agent": role,
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Read|Write|Edit|MultiEdit|NotebookEdit|Grep|Glob|Bash",
                    "hooks": [{"type": "command", "command": "mf hook pretool"}],
                }
            ],
            "SessionStart": [
                {
                    "matcher": "startup|resume|clear|compact",
                    "hooks": [{"type": "command", "command": "mf hook session-start"}],
                }
            ],
        },
    }


def _build_legacy_machine(
    machine: Path,
    *,
    monkeypatch: pytest.MonkeyPatch,
    project_id: str = "meta-flow",
    project_kind: str = "meta-flow",
    session_id: str = "perm-legacy",
    settings_mode: int = 0o644,
    agent_mode: int = 0o644,
) -> Path:
    """Write the real 1.3.8 disk layout (schema 1, project_kind only)."""
    home, global_home = _activate_machine(machine, monkeypatch)
    workspace_root = machine / "workspace"
    contract_name = f"{project_id}-contract"
    contract = workspace_root / contract_name
    for directory in (
        contract / "workspace",
        contract / ".meta-flow",
        workspace_root / ".meta-flow",
    ):
        directory.mkdir(parents=True, exist_ok=True)
    _write_yaml(
        workspace_root / ".meta-flow" / "workspace.yaml",
        {
            "schema": 1,
            "project_id": project_id,
            "project_kind": project_kind,
            "project_name": project_id,
            "contract_dir": contract_name,
            "readme_link_mode": "symlink",
            "subprojects": [],
        },
    )
    _write_yaml(
        contract / "workspace" / "mf.workspace.yaml",
        {
            "schema": 1,
            "project": {
                "name": project_id,
                "id": project_id,
                "kind": project_kind,
                "contract_dir": contract_name,
                "contract_remote": None,
                "link_mode": "symlink",
            },
            "subprojects": [],
            "template_version": "2026-12-09.1",
        },
    )
    _write_yaml(contract / ".meta-flow" / "role.yaml", {"role": "manager"})
    _write(contract / "workspace" / "CLAUDE.md", "# Legacy contract workspace\n")
    _write(contract / "docs" / "BASELINE.md", "# 基线\n")

    agent = workspace_root / ".claude" / "agents" / "manager.md"
    _write(agent, templates.AGENT_MANAGER, mode=agent_mode)
    reviewer = workspace_root / ".claude" / "agents" / "reviewer.md"
    _write(reviewer, templates.AGENT_REVIEWER)
    _write_json(
        workspace_root / ".claude" / "settings.json",
        _legacy_settings_payload("manager"),
        mode=settings_mode,
    )

    import_line = f"@{contract_name}/workspace/CLAUDE.md"
    claude_text = install._managed_block("manager", import_line)
    recorded_claude_digest = install._digest_text(claude_text)
    claude = workspace_root / "CLAUDE.md"
    _write(claude, claude_text)

    manifest = {
        "schema": 1,
        "role": "manager",
        "project_id": project_id,
        "project_kind": project_kind,
        "install_scope": "project-root",
        "project_dir": str(workspace_root),
        "workspace_root": str(workspace_root),
        "contract_dir": str(contract),
        "agents": ["manager", "reviewer"],
        "tool_version": "1.3.8",
        "template_version": "2026-12-09.1",
        "files": [
            {
                "path": ".claude/agents/manager.md",
                "digest": install._digest_file(agent),
            },
            {
                "path": ".claude/agents/reviewer.md",
                "digest": install._digest_file(reviewer),
            },
            {"path": "CLAUDE.md", "digest": recorded_claude_digest},
        ],
        "claude": {"path": "CLAUDE.md", "managed_role": "manager"},
        "settings": {"path": ".claude/settings.json", "agent": "manager"},
        "readme": {"path": "README.md", "created": False},
    }
    _write_yaml(workspace_root / ".meta-flow" / "install.yaml", manifest)
    _write_json(
        workspace_root / ".meta-flow" / "boundary.json",
        {
            "text_baseline": {"root": contract_name},
            "effective_snapshot": {"path": ".meta-flow/state/snapshot.json"},
            "local_process_area": {
                "path": ".meta-flow/process",
                "capacity_bytes": 1_000_000_000,
            },
            "archive": {"configured": False},
            "missing_continuation_inputs": [],
        },
    )
    _write_json(
        workspace_root / ".meta-flow" / "state" / "snapshot.json",
        {"version": "1.3.8", "format_version": 2},
    )
    _write(workspace_root / ".meta-flow" / "process" / "logs" / "session.log", "log\n")
    _write_package_metadata(machine, "1.3.8")
    anchor = start_session(cwd=workspace_root, session_id=session_id)
    assert anchor is not None and anchor["session_id"] == session_id
    assert home.is_dir() and global_home.is_dir()
    return workspace_root


def _plan_cli(
    *,
    machine: Path,
    workspace_root: Path,
    state_dir: Path,
    project_id: str = "meta-flow",
    project_kind: str = "meta-flow",
    session_id: str = "perm-legacy",
    capsys: pytest.CaptureFixture[str],
) -> tuple[int, str, str]:
    return _run_cli(
        [
            "upgrade-r5",
            "plan",
            "--snapshot-root",
            machine,
            "--project-root",
            workspace_root,
            "--state-dir",
            state_dir,
            "--machine-alias",
            "machine-a",
            "--project-id",
            project_id,
            "--project-kind",
            project_kind,
            "--session-id",
            session_id,
            "--target-version",
            CURRENT_RULE_VERSION,
            "--json",
        ],
        capsys,
    )


def _apply_cli(
    *,
    plan_file: Path,
    state_dir: Path,
    project_id: str = "meta-flow",
    project_kind: str = "meta-flow",
    session_id: str = "perm-apply",
    capsys: pytest.CaptureFixture[str],
) -> tuple[int, str, str]:
    return _run_cli(
        [
            "upgrade-r5",
            "apply",
            "--plan",
            plan_file,
            "--state-dir",
            state_dir,
            "--actor-role",
            "maintainer",
            "--actor-project-id",
            project_id,
            "--actor-project-kind",
            project_kind,
            "--session-id",
            session_id,
            "--json",
        ],
        capsys,
    )


def _manager_directory(plan: dict[str, Any]) -> dict[str, Any]:
    return next(
        item for item in plan["directories"].values() if item["role"] == "manager"
    )


def _conflict_codes(dir_plan: dict[str, Any], path: str) -> list[str]:
    return [
        str(item["code"])
        for item in dir_plan.get("conflicts") or []
        if item.get("path") == path
    ]


def test_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Positive: real 1.3.8 .claude/settings.json written via mkstemp is 0600.
    # The exact known file/mode is accepted and the normal direct upgrade
    # still plans and applies.
    machine = tmp_path / "known-mode"
    workspace_root = _build_legacy_machine(
        machine, monkeypatch=monkeypatch, settings_mode=0o600
    )
    state_dir = tmp_path / "state-known"
    before = _tree_snapshot(machine)
    rc, out, err = _plan_cli(
        machine=machine,
        workspace_root=workspace_root,
        state_dir=state_dir,
        capsys=capsys,
    )
    assert rc == 0, (out, err)
    plan = json.loads(out)
    assert _tree_snapshot(machine) == before
    assert not state_dir.exists()
    dir_plan = _manager_directory(plan)
    assert dir_plan["conflicts"] == [], dir_plan["conflicts"]
    assert dir_plan["blockers"] == [], dir_plan["blockers"]
    ops = {op["path"]: op for op in dir_plan["operations"]}
    assert ".claude/settings.json" in ops
    settings_op = ops[".claude/settings.json"]
    assert settings_op["action"] == "replace"
    assert settings_op["baseline_mode"] == 0o600
    assert settings_op["original_mode"] == 0o600
    assert settings_op["target_mode"] == 0o644

    plan_file = _write_json(tmp_path / "known-plan.json", plan)
    rc, out, err = _apply_cli(
        plan_file=plan_file, state_dir=state_dir, capsys=capsys
    )
    assert rc == 0, (out, err)
    applied = json.loads(out)
    assert applied["status"] == "applied_pending_reload", applied
    assert applied["write_set_outside"] == []
    settings_path = workspace_root / ".claude" / "settings.json"
    assert stat.S_IMODE(settings_path.stat().st_mode) == 0o644
    assert (
        "sha256:" + hashlib.sha256(settings_path.read_bytes()).hexdigest()
        == settings_op["target_digest"]
    )

    # Negative: a non-known managed legacy file with a chmod difference is
    # rejected with PERMISSION_DIFF, has no operation, and applying the
    # blocked plan leaves bytes/permissions unchanged (even though the known
    # settings 0600 exception coexists).
    machine_other = tmp_path / "other-chmod"
    workspace_other = _build_legacy_machine(
        machine_other,
        monkeypatch=monkeypatch,
        session_id="perm-other",
        settings_mode=0o600,
        agent_mode=0o600,
    )
    state_other = tmp_path / "state-other"
    before_other = _tree_snapshot(machine_other)
    rc, out, err = _plan_cli(
        machine=machine_other,
        workspace_root=workspace_other,
        state_dir=state_other,
        session_id="perm-other",
        capsys=capsys,
    )
    assert rc == 0, (out, err)
    plan_other = json.loads(out)
    dir_other = _manager_directory(plan_other)
    assert _conflict_codes(dir_other, ".claude/agents/manager.md") == [
        CONFLICT_PERMISSION_DIFF
    ]
    assert ".claude/agents/manager.md" not in {
        op["path"] for op in dir_other["operations"]
    }
    assert _tree_snapshot(machine_other) == before_other
    agent_path = workspace_other / ".claude" / "agents" / "manager.md"
    agent_before = agent_path.read_bytes()
    assert stat.S_IMODE(agent_path.stat().st_mode) == 0o600

    blocked_plan = _write_json(tmp_path / "other-plan.json", plan_other)
    rc, out, err = _apply_cli(
        plan_file=blocked_plan,
        state_dir=state_other,
        session_id="perm-other-apply",
        capsys=capsys,
    )
    assert rc == 4, (out, err)
    blocked = json.loads(out)
    assert blocked["status"] == "blocked", blocked
    assert _tree_snapshot(machine_other) == before_other
    assert agent_path.read_bytes() == agent_before
    assert stat.S_IMODE(agent_path.stat().st_mode) == 0o600
    assert (
        stat.S_IMODE(
            (workspace_other / ".claude" / "settings.json").stat().st_mode
        )
        == 0o600
    )

    # Negative: the known file with a non-exact permission (0640 instead of
    # 0600/0644) is still a permission difference and is rejected.
    machine_drift = tmp_path / "settings-drift"
    workspace_drift = _build_legacy_machine(
        machine_drift,
        monkeypatch=monkeypatch,
        session_id="perm-drift",
        settings_mode=0o640,
    )
    state_drift = tmp_path / "state-drift"
    before_drift = _tree_snapshot(machine_drift)
    rc, out, err = _plan_cli(
        machine=machine_drift,
        workspace_root=workspace_drift,
        state_dir=state_drift,
        session_id="perm-drift",
        capsys=capsys,
    )
    assert rc == 0, (out, err)
    dir_drift = _manager_directory(json.loads(out))
    assert _conflict_codes(dir_drift, ".claude/settings.json") == [
        CONFLICT_PERMISSION_DIFF
    ]
    assert ".claude/settings.json" not in {
        op["path"] for op in dir_drift["operations"]
    }
    assert _tree_snapshot(machine_drift) == before_drift
    settings_drift = workspace_drift / ".claude" / "settings.json"
    assert stat.S_IMODE(settings_drift.stat().st_mode) == 0o640


# ---------------------------------------------------------------------------
# N2 / N3: workspace sync state initialization and existing-state protection
# ---------------------------------------------------------------------------


def _build_sync_workspace(root: Path, *, project_id: str = "sync-proj") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    contract_rel = f"{project_id}-contract"
    contract = root / contract_rel
    (contract / "workspace").mkdir(parents=True, exist_ok=True)
    (root / ".meta-flow").mkdir(parents=True, exist_ok=True)
    _write(contract / "workspace" / "CLAUDE.md", "# contract workspace\n")
    _write(contract / "workspace" / "README.md", "# contract readme\n")
    manifest = {
        "schema": 1,
        "project": {
            "name": project_id,
            "id": project_id,
            "kind": "production",
            "contract_dir": contract_rel,
            "contract_remote": None,
            "link_mode": "symlink",
        },
        "subprojects": [],
        "template_version": TARGET_VERSION,
    }
    canonical = yaml.safe_dump(manifest, sort_keys=False, allow_unicode=True)
    _write(contract / "workspace" / "mf.workspace.yaml", canonical)
    reloaded = yaml.safe_load(canonical)
    normalized = yaml.safe_dump(reloaded, sort_keys=False, allow_unicode=True)
    digest = "sha256:" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    _write(
        root / "mf.workspace.yaml",
        (
            f"# generated by mf workspace sync from "
            f"{contract / 'workspace' / 'mf.workspace.yaml'}\n"
            f"# digest: {digest}\n"
            f"{normalized}"
        ),
    )
    import_line = "@" + os.path.relpath(
        contract / "workspace" / "CLAUDE.md", root
    ).replace(" ", "\\ ")
    _write(root / "CLAUDE.md", import_line + "\n")
    _write_yaml(
        root / ".meta-flow" / "workspace.yaml",
        {
            "schema": 1,
            "project_id": project_id,
            "project_kind": "production",
            "project_name": project_id,
            "contract_dir": contract_rel,
            "readme_link_mode": "symlink",
            "subprojects": [],
        },
    )
    readme_target = os.path.relpath(contract / "workspace" / "README.md", root)
    (root / "README.md").symlink_to(readme_target)
    return root


def _assert_state_absent(root: Path) -> None:
    assert not (root / ".meta-flow" / "boundary.json").exists()
    assert not (root / ".meta-flow" / "state" / "snapshot.json").exists()
    assert not (root / ".meta-flow" / "process").exists()


def test_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("META_FLOW_HOME", str(tmp_path / "home" / ".meta-flow"))

    # Validation failure (missing root CLAUDE.md) is zero-write and does not
    # initialize boundary/snapshot/process state.
    failed = _build_sync_workspace(tmp_path / "sync-fail")
    (failed / "CLAUDE.md").unlink()
    before = _tree_snapshot(failed)
    rc, out, err = _run_cli(
        ["workspace", "sync", "--project-dir", failed], capsys
    )
    assert rc == 1, (out, err)
    assert "FAIL" in out
    assert _tree_snapshot(failed) == before
    _assert_state_absent(failed)

    # --check on a valid workspace remains zero-write even though valid.
    checked = _build_sync_workspace(tmp_path / "sync-check")
    before = _tree_snapshot(checked)
    rc, out, err = _run_cli(
        ["workspace", "sync", "--project-dir", checked, "--check"], capsys
    )
    assert rc == 0, (out, err)
    assert "OK" in out
    assert _tree_snapshot(checked) == before
    _assert_state_absent(checked)
    result = workspace.workspace_sync(checked, check=True)
    assert result["ok"] is True
    assert "workspace_state" not in result
    assert _tree_snapshot(checked) == before

    # A clean non-check sync creates the normally missing state once; the
    # repeated run writes nothing.
    rc, out, err = _run_cli(
        ["workspace", "sync", "--project-dir", checked], capsys
    )
    assert rc == 0, (out, err)
    assert (checked / ".meta-flow" / "boundary.json").is_file()
    assert (checked / ".meta-flow" / "state" / "snapshot.json").is_file()
    assert (checked / ".meta-flow" / "process").is_dir()
    after_create = _tree_snapshot(checked)
    result = workspace.workspace_sync(checked)
    assert result["ok"] is True
    assert result["workspace_state"]["created"] == []
    assert _tree_snapshot(checked) == after_create
    rc, out, err = _run_cli(
        ["workspace", "sync", "--project-dir", checked], capsys
    )
    assert rc == 0, (out, err)
    assert _tree_snapshot(checked) == after_create


def test_existing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("META_FLOW_HOME", str(tmp_path / "home" / ".meta-flow"))
    root = _build_sync_workspace(tmp_path / "ws-existing")
    boundary = root / ".meta-flow" / "boundary.json"
    snapshot = root / ".meta-flow" / "state" / "snapshot.json"
    process_file = root / ".meta-flow" / "process" / "user-notes.txt"
    _write(boundary, '{"schema": 1, "user": "kept-boundary"}\n', mode=0o640)
    _write_json(
        snapshot,
        {"user": "kept-snapshot", "format_version": 99},
        mode=0o600,
    )
    _write(process_file, "user process content\n", mode=0o640)
    boundary_state = _file_state(boundary)
    snapshot_state = _file_state(snapshot)
    process_state = _file_state(process_file)

    before = _tree_snapshot(root)
    rc, out, err = _run_cli(
        ["workspace", "sync", "--project-dir", root], capsys
    )
    assert rc == 0, (out, err)
    assert _file_state(boundary) == boundary_state
    assert _file_state(snapshot) == snapshot_state
    assert _file_state(process_file) == process_state
    assert _tree_snapshot(root) == before
    result = workspace.workspace_sync(root)
    assert result["ok"] is True
    assert result["workspace_state"]["created"] == []
    assert _file_state(boundary) == boundary_state
    assert _file_state(snapshot) == snapshot_state
    assert _file_state(process_file) == process_state

    # Normal missing creation: deleting only boundary.json creates just that
    # file and never touches existing snapshot bytes/permissions or user
    # process content.
    boundary.unlink()
    result = workspace.workspace_sync(root)
    assert result["ok"] is True
    assert result["workspace_state"]["created"] == [".meta-flow/boundary.json"]
    assert boundary.is_file()
    assert _file_state(snapshot) == snapshot_state
    assert _file_state(process_file) == process_state
    after_repair = _tree_snapshot(root)

    # The public CLI and repeated execution are zero-write.
    rc, out, err = _run_cli(
        ["workspace", "sync", "--project-dir", root], capsys
    )
    assert rc == 0, (out, err)
    assert _tree_snapshot(root) == after_repair
    result = workspace.workspace_sync(root)
    assert result["ok"] is True
    assert result["workspace_state"]["created"] == []
    assert _tree_snapshot(root) == after_repair

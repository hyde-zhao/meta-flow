"""R5-P3-T033 real-install / real-disk upgrade chain integration tests.

Security card R5-P3-T033 negative-matrix nodes:
* N1 ``test_identity``  -- stepwise install/workspace init identity/rules,
  old-or-missing role after stepwise is denied, one-shot install, dual hosts,
  and custom-conflict upgrade rejection before global refresh (T030 F1/F7).
* N2 ``test_digest``    -- independent candidate template/entry digests,
  user-section vs managed/user/import separation, fake/synthetic template
  evidence, malformed markers and template drift are denied (T030 F2/F5).
* N3 ``test_binding``   -- real legacy 1.3.8 (project_kind only) inventory ->
  plan -> apply -> disk readback -> reload -> reopen, plus wrong project,
  old/stale anchor, missing evidence, truncation, drift and F6 rejection.

Every scenario runs in isolated temporary HOME/META_FLOW_HOME and temporary
project/machine directories; no real workspace install, host session, external
service, Git commit, push, release or deployment is performed.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from host_session import start_session

from meta_flow import cli, install, templates
from meta_flow.global_store import bootstrap
from meta_flow.host_adapter import (
    CURRENT_RULE_VERSION,
    ROLE_RULE_IDS,
    ROLE_RULES,
    read_install_snapshot,
    render_install_artifact,
)
from meta_flow.install import load_install_manifest
from meta_flow.inventory import compute_candidate_template_manifest
from meta_flow.inventory.fixtures import support_matrix, template_digest

FOUR_ROLES = ("manager", "designer", "worker", "maintainer")
TWO_HOSTS = ("claude-code", "codex")
PROJECT_KINDS = ("meta-flow", "production")
USER_START = "<!-- mf:user:start id=custom -->"
USER_END = "<!-- mf:user:end id=custom -->"
MANAGED_BODY_START = "<!-- mf:managed:start id=body -->"
MANAGED_BODY_END = "<!-- mf:managed:end id=body -->"


# ---------------------------------------------------------------------------
# Isolation and CLI helpers
# ---------------------------------------------------------------------------


def _write(path: Path, text: str, mode: int | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if mode is not None:
        os.chmod(path, mode)
    return path


def _write_json(path: Path, payload: Any) -> Path:
    return _write(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _write_yaml(path: Path, payload: Any) -> Path:
    return _write(path, yaml.safe_dump(payload, sort_keys=False, allow_unicode=True))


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


def _run_cli(args: list[Any], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    capsys.readouterr()
    rc = cli.main([str(item) for item in args])
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def _run_json(args: list[Any], capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    rc, out, err = _run_cli(args, capsys)
    assert rc == 0, f"rc={rc} stdout={out!r} stderr={err!r}"
    return json.loads(out)


def _tree_digest(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    if not root.exists():
        return result
    for path in sorted(root.rglob("*")):
        if path.is_file():
            result[path.relative_to(root).as_posix()] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
    return result


def _set_global_version(global_home: Path, version: str) -> None:
    (global_home / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    manifest_path = global_home / "manifest.yaml"
    data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    data["tool_version"] = version
    manifest_path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )


def _write_package_metadata(
    machine: Path, version: str, *, skills: bool = True
) -> None:
    dist_dir = machine / "dist"
    if dist_dir.is_dir():
        for existing in dist_dir.glob("meta_flow-*.dist-info"):
            shutil.rmtree(existing)
    _write(
        dist_dir / f"meta_flow-{version}.dist-info" / "METADATA",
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
                "skills": skills,
                "inventory_command": False,
            },
        },
    )


def _tools_for(host: str) -> dict[str, str]:
    prefix = "" if host == "claude-code" else "codex exec "
    return {
        "identity": f"{prefix}mf role --json",
        "claim": f"{prefix}mf task start",
        "verify": f"{prefix}mf task show --packet",
        "receipt": f"{prefix}mf task prompt",
        "handoff": f"{prefix}mf task submit --handoff",
    }


def _capabilities(host: str) -> dict[str, dict[str, Any]]:
    return {
        capability: {
            "tool": tool,
            "safe_equivalent": True,
            "semantics": capability,
        }
        for capability, tool in _tools_for(host).items()
    }


def _probe_fixture_payload(host: str = "claude-code") -> dict[str, Any]:
    semantics = {name: _capabilities(name) for name in TWO_HOSTS}
    return {
        "behavior": {
            "observed": True,
            "basis": "isolated_fixture",
            "events": [
                {
                    "requirement": "isolated-authorized-read",
                    "observed": "allow",
                    "description": "读取获准材料",
                }
            ],
        },
        "capabilities": _capabilities(host),
        "host_semantics": semantics,
        "host_evidence": {
            "claude-code": {
                "settings_selection": ".claude/settings.json -> agent",
                "tool_events": "Claude Code tool events (isolated fixture)",
            },
            "codex": {
                "project_entry": "AGENTS.md project entry",
                "thread_events": "Codex thread events (isolated fixture)",
            },
        },
    }


def _write_probe_fixture(path: Path, host: str = "claude-code") -> Path:
    return _write_json(path, _probe_fixture_payload(host))


def _fresh_session(workspace: Path, session_id: str) -> None:
    anchor = start_session(cwd=workspace, session_id=session_id)
    assert anchor is not None, "session-start must write the real hashed anchor"
    assert anchor["session_id"] == session_id


# ---------------------------------------------------------------------------
# Real legacy 1.3.8 (project_kind only) machine builder
# ---------------------------------------------------------------------------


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
    project_id: str,
    project_kind: str,
    monkeypatch: pytest.MonkeyPatch,
    session_id: str = "legacy-session",
    with_boundary: bool = True,
    custom_claude: str | None = None,
    custom_settings: dict[str, Any] | None = None,
) -> Path:
    """Write the real 1.3.8 disk layout (schema 1, project_kind only)."""
    home, global_home = _activate_machine(machine, monkeypatch)
    workspace = machine / "workspace"
    contract_name = f"{project_id}-contract"
    contract = workspace / contract_name
    for directory in (
        contract / "workspace",
        contract / ".meta-flow",
        workspace / ".meta-flow",
    ):
        directory.mkdir(parents=True, exist_ok=True)
    _write_yaml(
        workspace / ".meta-flow" / "workspace.yaml",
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

    agent = workspace / ".claude" / "agents" / "manager.md"
    _write(agent, templates.AGENT_MANAGER)
    reviewer = workspace / ".claude" / "agents" / "reviewer.md"
    _write(reviewer, templates.AGENT_REVIEWER)
    settings = _legacy_settings_payload("manager")
    if custom_settings:
        settings.update(custom_settings)
    _write_json(workspace / ".claude" / "settings.json", settings)

    import_line = f"@{contract_name}/workspace/CLAUDE.md"
    base_claude_text = install._managed_block("manager", import_line)
    recorded_claude_digest = install._digest_text(base_claude_text)
    claude_text = base_claude_text + (custom_claude or "")
    claude = workspace / "CLAUDE.md"
    _write(claude, claude_text)

    manifest = {
        # Real 1.3.8 record: only project_kind, no project_type.
        "schema": 1,
        "role": "manager",
        "project_id": project_id,
        "project_kind": project_kind,
        "install_scope": "project-root",
        "project_dir": str(workspace),
        "workspace_root": str(workspace),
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
    _write_yaml(workspace / ".meta-flow" / "install.yaml", manifest)
    if with_boundary:
        _write_json(
            workspace / ".meta-flow" / "boundary.json",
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
            workspace / ".meta-flow" / "state" / "snapshot.json",
            {"version": "1.3.8", "format_version": 2},
        )
        _write(workspace / ".meta-flow" / "process" / "logs" / "session.log", "log\n")
    _write_package_metadata(machine, "1.3.8", skills=False)
    _fresh_session(workspace, session_id)
    assert home.is_dir() and global_home.is_dir()
    return workspace


# ---------------------------------------------------------------------------
# Fresh stepwise / one-shot helpers
# ---------------------------------------------------------------------------


def _stepwise_install(
    workspace: Path,
    *,
    name: str,
    capsys: pytest.CaptureFixture[str],
) -> dict[str, str]:
    rc, out, err = _run_cli(
        ["install", "claude", "--project-dir", workspace, "--agent", "manager"],
        capsys,
    )
    assert rc == 0, (out, err)
    pending = load_install_manifest(workspace)
    assert pending.get("project_id") in {None, "pending", ""}
    rc, out, err = _run_cli(
        [
            "workspace",
            "init",
            "--project-dir",
            workspace,
            "--name",
            name,
            "--roadmap",
            "R1",
            "--phase",
            "P1",
            "--version",
            "1.0.0",
        ],
        capsys,
    )
    assert rc == 0, (out, err)
    manifest = load_install_manifest(workspace)
    return {
        "project_id": str(manifest["project_id"]),
        "project_kind": str(manifest["project_kind"]),
    }


def _assert_canonical_manager(
    workspace: Path, *, project_id: str, project_kind: str
) -> None:
    manifest = load_install_manifest(workspace)
    assert manifest.get("r5_canonical") is True
    assert manifest.get("rule_version") == CURRENT_RULE_VERSION
    assert manifest.get("host") == "claude-code"
    assert (workspace / ".meta-flow" / "install-state.yaml").is_file()
    install_yaml = yaml.safe_load(
        (workspace / ".meta-flow" / "install.yaml").read_text(encoding="utf-8")
    )
    assert install_yaml["schema"] == 3
    assert install_yaml["project_id"] == project_id
    assert install_yaml["project_kind"] == project_kind
    assert install_yaml["project_type"] == project_kind
    artifact = render_install_artifact(
        CURRENT_RULE_VERSION, "manager", "claude-code", project_kind, project_id
    )
    assert artifact.ok, artifact.deny
    manager_text = (workspace / ".claude" / "agents" / "manager.md").read_text(
        encoding="utf-8"
    )
    assert manager_text == artifact.file_map()[".claude/agents/manager.md"].text
    claude_text = (workspace / "CLAUDE.md").read_text(encoding="utf-8")
    for rule_id in ROLE_RULE_IDS["manager"]:
        assert ROLE_RULES["manager"][rule_id] in manager_text
        assert ROLE_RULES["manager"][rule_id] in claude_text
    assert USER_START in claude_text and USER_END in claude_text
    assert "@" in claude_text and "workspace/CLAUDE.md" in claude_text
    assert (workspace / ".claude" / "settings.json").is_file()
    assert (workspace / ".claude" / "skills").is_dir()


# ---------------------------------------------------------------------------
# N1 / A1: stepwise install, one-shot install, dual hosts and F7 conflict
# ---------------------------------------------------------------------------


def test_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # -- Two-step 1.3.8-style flow: install claude -> workspace init ----------
    for project_kind in PROJECT_KINDS:
        name = "meta-flow" if project_kind == "meta-flow" else "r5-step-prod"
        machine = tmp_path / f"step-{project_kind}"
        _activate_machine(machine, monkeypatch)
        workspace = machine / "workspace"
        workspace.mkdir(parents=True)
        identities = _stepwise_install(workspace, name=name, capsys=capsys)
        assert identities["project_id"] == name
        assert identities["project_kind"] == project_kind
        _assert_canonical_manager(
            workspace,
            project_id=identities["project_id"],
            project_kind=identities["project_kind"],
        )
        # No extra `mf upgrade` is required: the canonical rules bind/read now.
        _fresh_session(workspace, f"step-{project_kind}-session")
        status = _run_json(
            [
                "host",
                "status",
                "--project-dir",
                workspace,
                "--role",
                "manager",
                "--host",
                "claude-code",
                "--json",
            ],
            capsys,
        )
        assert status["ok"] is True, status
        bind = _run_json(
            [
                "host",
                "bind",
                "--project-dir",
                workspace,
                "--role",
                "manager",
                "--host",
                "claude-code",
                "--session",
                f"step-{project_kind}-session",
                "--json",
            ],
            capsys,
        )
        assert bind["ok"] is True, bind
        fixture = _write_probe_fixture(machine / "probe.json", "claude-code")
        probe = _run_json(
            [
                "host",
                "probe",
                "--project-dir",
                workspace,
                "--role",
                "manager",
                "--host",
                "claude-code",
                "--session",
                f"step-{project_kind}-session",
                "--fixture",
                fixture,
                "--json",
            ],
            capsys,
        )
        assert probe["ok"] is True, probe
        assert probe["probe"]["evidence_level"] == "isolated"
        assert probe["probe"]["real_host_verified"] is False
        # Dual-host same-source rules after configure-codex.
        rc, out, err = _run_cli(
            [
                "install",
                "codex",
                "--project-dir",
                workspace,
                "--workspace",
            ],
            capsys,
        )
        assert rc == 0, (out, err)
        codex_status = _run_json(
            [
                "host",
                "status",
                "--project-dir",
                workspace,
                "--role",
                "manager",
                "--host",
                "codex",
                "--json",
            ],
            capsys,
        )
        assert codex_status["ok"] is True, codex_status
        codex_agents = (workspace / "AGENTS.md").read_text(encoding="utf-8")
        claude_entry = (workspace / "CLAUDE.md").read_text(encoding="utf-8")
        for rule_id in ROLE_RULE_IDS["manager"]:
            assert ROLE_RULES["manager"][rule_id] in codex_agents
            assert ROLE_RULES["manager"][rule_id] in claude_entry
        # N1 negative: old rules or a missing role file after stepwise init
        # are denied, not silently accepted as current.
        manager_path = workspace / ".claude" / "agents" / "manager.md"
        canonical_bytes = manager_path.read_bytes()
        manager_path.write_text(templates.AGENT_MANAGER, encoding="utf-8")
        old_status_rc, out, _ = _run_cli(
            [
                "host",
                "bind",
                "--project-dir",
                workspace,
                "--role",
                "manager",
                "--host",
                "claude-code",
                "--session",
                f"step-{project_kind}-session",
                "--json",
            ],
            capsys,
        )
        assert old_status_rc == 3
        assert json.loads(out)["ok"] is False
        manager_path.write_bytes(canonical_bytes)
        manager_path.unlink()
        missing_rc, out, _ = _run_cli(
            [
                "host",
                "status",
                "--project-dir",
                workspace,
                "--role",
                "manager",
                "--host",
                "claude-code",
                "--json",
            ],
            capsys,
        )
        assert missing_rc == 3
        assert json.loads(out)["ok"] is False
        manager_path.write_bytes(canonical_bytes)
        # Truncation of the canonical rules is denied too.
        truncated = canonical_bytes.decode("utf-8").replace(
            ROLE_RULES["manager"]["M4"], "职责截断", 1
        )
        manager_path.write_text(truncated, encoding="utf-8")
        trunc_rc, out, _ = _run_cli(
            [
                "host",
                "bind",
                "--project-dir",
                workspace,
                "--role",
                "manager",
                "--host",
                "claude-code",
                "--session",
                f"step-{project_kind}-session",
                "--json",
            ],
            capsys,
        )
        assert trunc_rc == 3
        assert json.loads(out)["ok"] is False
        manager_path.write_bytes(canonical_bytes)

    # -- One-shot install --init-contract ------------------------------------
    for name, expected_kind in (("meta-flow", "meta-flow"), ("r5-once-prod", "production")):
        machine = tmp_path / f"once-{name}"
        _activate_machine(machine, monkeypatch)
        root = machine / name
        root.mkdir(parents=True)
        rc, out, err = _run_cli(
            ["install", "claude", "--project-dir", root, "--init-contract"],
            capsys,
        )
        assert rc == 0, (out, err)
        manifest = load_install_manifest(root)
        _assert_canonical_manager(
            root,
            project_id=str(manifest["project_id"]),
            project_kind=expected_kind,
        )
        snapshot = read_install_snapshot(
            root,
            role="manager",
            host="claude-code",
            project_id=str(manifest["project_id"]),
            project_kind=expected_kind,
        )
        assert snapshot.ok, snapshot.findings

    # -- N1: pending stepwise install (no workspace init) stays denied --------
    machine = tmp_path / "pending-only"
    _activate_machine(machine, monkeypatch)
    pending_root = machine / "workspace"
    pending_root.mkdir(parents=True)
    rc, out, err = _run_cli(
        ["install", "claude", "--project-dir", pending_root, "--agent", "manager"],
        capsys,
    )
    assert rc == 0, (out, err)
    assert load_install_manifest(pending_root)["project_id"] == "pending"
    rc, out, err = _run_cli(
        [
            "host",
            "status",
            "--project-dir",
            pending_root,
            "--role",
            "manager",
            "--host",
            "claude-code",
            "--json",
        ],
        capsys,
    )
    assert rc != 0, (out, err)
    failure_text = out or err
    assert "project_id" in failure_text or "identity" in failure_text or "pending" in failure_text

    # -- F7: custom conflict rejects BEFORE global template refresh ----------
    for project_kind in PROJECT_KINDS:
        legacy_machine = tmp_path / f"custom-{project_kind}"
        project_id = "meta-flow" if project_kind == "meta-flow" else "r5-custom-prod"
        workspace = _build_legacy_machine(
            legacy_machine,
            project_id=project_id,
            project_kind=project_kind,
            monkeypatch=monkeypatch,
            session_id=f"custom-{project_kind}",
            custom_claude="\nCUSTOM-CLAUDE-T033\n",
            custom_settings={"customT033": True},
        )
        home = legacy_machine / "home"
        contract = workspace / f"{project_id}-contract"
        contract_custom = install._managed_block(
            "manager", "# CUSTOM-CONTRACT-T033\n"
        )
        _write(contract / "workspace" / "CLAUDE.md", contract_custom)
        _write(workspace / ".claude" / "agents" / "manager.md.bak", "existing bak\n")
        _write(workspace / ".claude" / "agents" / "manager.md.new", "existing new\n")
        home_before = _tree_digest(home)
        workspace_before = _tree_digest(workspace)
        rc, out, err = _run_cli(
            ["upgrade", "--project-dir", workspace], capsys
        )
        assert rc != 0
        assert "升级冲突" in out + err
        assert "CLAUDE.md" in out + err
        assert _tree_digest(home) == home_before
        assert _tree_digest(workspace) == workspace_before
        assert "CUSTOM-CLAUDE-T033" in (workspace / "CLAUDE.md").read_text(
            encoding="utf-8"
        )
        assert (contract / "workspace" / "CLAUDE.md").read_text(
            encoding="utf-8"
        ) == contract_custom
        assert (workspace / ".claude" / "agents" / "manager.md.bak").read_text(
            encoding="utf-8"
        ) == "existing bak\n"
        assert (workspace / ".claude" / "agents" / "manager.md.new").read_text(
            encoding="utf-8"
        ) == "existing new\n"
        # --force preserves user/contract/old backups and refreshes rules.
        rc, out, err = _run_cli(
            ["upgrade", "--project-dir", workspace, "--force"], capsys
        )
        assert rc == 0, (out, err)
        manager_text = (workspace / ".claude" / "agents" / "manager.md").read_text(
            encoding="utf-8"
        )
        for rule_id in ROLE_RULE_IDS["manager"]:
            assert ROLE_RULES["manager"][rule_id] in manager_text
        claude_after = (workspace / "CLAUDE.md").read_text(encoding="utf-8")
        assert "CUSTOM-CLAUDE-T033" in claude_after
        assert f"@{project_id}-contract/workspace/CLAUDE.md" in claude_after
        assert (contract / "workspace" / "CLAUDE.md").read_text(
            encoding="utf-8"
        ) == contract_custom
        settings = json.loads(
            (workspace / ".claude" / "settings.json").read_text(encoding="utf-8")
        )
        assert settings["customT033"] is True
        assert (workspace / ".claude" / "agents" / "manager.md.bak").read_text(
            encoding="utf-8"
        ) == "existing bak\n"
        assert (workspace / ".claude" / "agents" / "manager.md.new").read_text(
            encoding="utf-8"
        ) == "existing new\n"
        assert (workspace / ".claude" / "agents" / "manager.md.bak.1").is_file()


# ---------------------------------------------------------------------------
# N2 / A2: real candidate digest, independent template data, separation
# ---------------------------------------------------------------------------


def _candidate_via_cli(
    project_id: str, project_kind: str, capsys: pytest.CaptureFixture[str]
) -> dict[str, Any]:
    payload = _run_json(
        [
            "inventory",
            "candidate",
            "--version",
            CURRENT_RULE_VERSION,
            "--project-id",
            project_id,
            "--project-kind",
            project_kind,
            "--json",
        ],
        capsys,
    )
    return payload["candidate"]


def _inspect_and_compare_cli(
    machine: Path,
    workspace: Path,
    *,
    project_id: str,
    project_kind: str,
    session_id: str,
    candidate: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
    out_dir: Path,
) -> tuple[dict[str, Any], dict[str, Any]]:
    inspect_payload = _run_json(
        [
            "inventory",
            "inspect",
            "--snapshot-root",
            machine,
            "--machine-alias",
            "machine-a",
            "--project-binding",
            project_id,
            "--workspace-rel",
            "workspace",
            "--session-id",
            session_id,
            "--json",
        ],
        capsys,
    )
    report = inspect_payload["report"]
    report_file = _write_json(out_dir / "inventory-report.json", report)
    candidate_file = _write_json(out_dir / "candidate.json", candidate)
    matrix_file = _write_json(out_dir / "matrix.json", support_matrix())
    compare_payload = _run_json(
        [
            "inventory",
            "compare",
            "--observations",
            report_file,
            "--candidate",
            candidate_file,
            "--matrix",
            matrix_file,
            "--json",
        ],
        capsys,
    )
    assert report["read_only_verified"] is True
    assert workspace.is_dir()
    return report, compare_payload["compare"]


def _conclusion(
    compare_report: dict[str, Any], *, role: str = "manager"
) -> dict[str, Any]:
    return next(
        item for item in compare_report["conclusions"] if item["role"] == role
    )


def _basis_codes(conclusion: dict[str, Any]) -> set[str]:
    return {str(item["code"]) for item in conclusion.get("basis") or []}


def test_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for project_kind in PROJECT_KINDS:
        project_id = "meta-flow" if project_kind == "meta-flow" else "r5-digest-prod"
        machine = tmp_path / f"digest-{project_kind}"
        home, global_home = _activate_machine(machine, monkeypatch)
        workspace = machine / "workspace"
        workspace.mkdir(parents=True)
        identities = _stepwise_install(workspace, name=project_id, capsys=capsys)
        _set_global_version(global_home, CURRENT_RULE_VERSION)
        _write_package_metadata(machine, CURRENT_RULE_VERSION, skills=True)
        # Boundary/snapshot evidence for a clean satisfied comparison.
        _write_json(
            workspace / ".meta-flow" / "boundary.json",
            {
                "text_baseline": {"root": f"{project_id}-contract"},
                "effective_snapshot": {"path": ".meta-flow/state/snapshot.json"},
                "local_process_area": {
                    "path": ".meta-flow/process",
                    "capacity_bytes": 1_000_000_000,
                },
                "archive": {"configured": False},
                "missing_continuation_inputs": [],
            },
        )
        (workspace / ".meta-flow" / "process").mkdir(parents=True, exist_ok=True)
        _write_json(
            workspace / ".meta-flow" / "state" / "snapshot.json",
            {"version": CURRENT_RULE_VERSION, "format_version": 2},
        )
        _fresh_session(workspace, f"digest-{project_kind}")
        candidate = _candidate_via_cli(
            identities["project_id"], identities["project_kind"], capsys
        )
        # Candidate template digest is computed from the candidate's own real
        # staged global store, never a synthetic version string.
        assert candidate["templates"]["version"] == CURRENT_RULE_VERSION
        assert candidate["templates"]["digest"] != template_digest(
            CURRENT_RULE_VERSION
        )
        staged_home = tmp_path / f"staged-{project_kind}" / ".meta-flow"
        previous = os.environ.get("META_FLOW_HOME")
        os.environ["META_FLOW_HOME"] = str(staged_home)
        try:
            bootstrap()
        finally:
            if previous is None:
                os.environ.pop("META_FLOW_HOME", None)
            else:
                os.environ["META_FLOW_HOME"] = previous
        staged = compute_candidate_template_manifest(staged_home)
        assert candidate["templates"]["digest"] == staged["digest"]
        claude_entry = candidate["role_rules"]["manager"]["hosts"]["claude-code"][
            "entries"
        ]["CLAUDE.md"]
        assert claude_entry.get("managed_sha256")
        assert claude_entry["managed_sha256"] != claude_entry["sha256"]
        # Normal user section (with retained workspace @import) is isolated.
        claude_path = workspace / "CLAUDE.md"
        original_claude = claude_path.read_text(encoding="utf-8")
        assert USER_START in original_claude and USER_END in original_claude
        assert f"@{project_id}-contract/workspace/CLAUDE.md" in original_claude
        custom_claude = original_claude.replace(
            USER_END,
            f"CUSTOM-DIGEST-T033\n{USER_END}",
            1,
        )
        claude_path.write_text(custom_claude, encoding="utf-8")
        report, compare_report = _inspect_and_compare_cli(
            machine,
            workspace,
            project_id=identities["project_id"],
            project_kind=identities["project_kind"],
            session_id=f"digest-{project_kind}",
            candidate=candidate,
            capsys=capsys,
            out_dir=machine / "digest-out",
        )
        manager = _conclusion(compare_report)
        assert manager["conclusion"] == "satisfied", manager
        assert "entry_digest_mismatch" not in _basis_codes(manager)
        assert "template_digest_mismatch" not in _basis_codes(manager)
        assert report["template"]["digest"] == candidate["templates"]["digest"]
        claude_path.write_text(original_claude, encoding="utf-8")

        # Classic upgrade case: user section retains the legacy @import line.
        legacy_machine = tmp_path / f"legacy-digest-{project_kind}"
        legacy_workspace = _build_legacy_machine(
            legacy_machine,
            project_id=project_id,
            project_kind=project_kind,
            monkeypatch=monkeypatch,
            session_id=f"legacy-digest-{project_kind}",
        )
        _set_global_version(
            legacy_machine / "home" / ".meta-flow", CURRENT_RULE_VERSION
        )
        legacy_candidate = _candidate_via_cli(project_id, project_kind, capsys)
        legacy_report, legacy_compare = _inspect_and_compare_cli(
            legacy_machine,
            legacy_workspace,
            project_id=project_id,
            project_kind=project_kind,
            session_id=f"legacy-digest-{project_kind}",
            candidate=legacy_candidate,
            capsys=capsys,
            out_dir=legacy_machine / "legacy-out",
        )
        assert legacy_report["install_schema"] == "1"
        assert legacy_report["identity_format"] == "legacy_schema1"
        legacy_manager = _conclusion(legacy_compare)
        assert legacy_manager["conclusion"] == "direct_upgrade", legacy_manager
        assert not (
            {
                "binding_mismatch",
                "entry_rule_version_missing",
                "entry_digest_mismatch",
            }
            & _basis_codes(legacy_manager)
        )

        # -- N2 negatives: managed tamper / markers / fake template / drift --
        canonical_machine = tmp_path / f"tamper-{project_kind}"
        home2, global2 = _activate_machine(canonical_machine, monkeypatch)
        target = canonical_machine / "workspace"
        target.mkdir(parents=True)
        ids = _stepwise_install(target, name=project_id, capsys=capsys)
        _set_global_version(global2, CURRENT_RULE_VERSION)
        _write_package_metadata(canonical_machine, CURRENT_RULE_VERSION, skills=True)
        _write_json(
            target / ".meta-flow" / "boundary.json",
            {
                "text_baseline": {"root": f"{project_id}-contract"},
                "effective_snapshot": {"path": ".meta-flow/state/snapshot.json"},
                "local_process_area": {"path": ".meta-flow/process"},
                "archive": {"configured": False},
                "missing_continuation_inputs": [],
            },
        )
        (target / ".meta-flow" / "process").mkdir(parents=True, exist_ok=True)
        _write_json(
            target / ".meta-flow" / "state" / "snapshot.json",
            {"version": CURRENT_RULE_VERSION, "format_version": 2},
        )
        _fresh_session(target, f"tamper-{project_kind}")
        candidate2 = _candidate_via_cli(
            ids["project_id"], ids["project_kind"], capsys
        )
        original_claude_text = (target / "CLAUDE.md").read_text(encoding="utf-8")
        original_agent_text = (
            target / ".claude" / "agents" / "manager.md"
        ).read_text(encoding="utf-8")
        tampered = original_claude_text.replace(
            ROLE_RULES["manager"]["M1"], "允许越权读写子项目源码", 1
        )
        assert tampered != original_claude_text
        (target / "CLAUDE.md").write_text(tampered, encoding="utf-8")
        _, tamper_compare = _inspect_and_compare_cli(
            canonical_machine,
            target,
            project_id=ids["project_id"],
            project_kind=ids["project_kind"],
            session_id=f"tamper-{project_kind}",
            candidate=candidate2,
            capsys=capsys,
            out_dir=canonical_machine / "tamper-out",
        )
        tamper_manager = _conclusion(tamper_compare)
        assert tamper_manager["conclusion"] == "conflict"
        assert "entry_digest_mismatch" in _basis_codes(tamper_manager)
        (target / "CLAUDE.md").write_text(original_claude_text, encoding="utf-8")

        # Duplicated user marker fails closed.
        agent_path = target / ".claude" / "agents" / "manager.md"
        agent_path.write_text(
            original_agent_text.replace(USER_START, USER_START + "\n" + USER_START, 1),
            encoding="utf-8",
        )
        _, marker_compare = _inspect_and_compare_cli(
            canonical_machine,
            target,
            project_id=ids["project_id"],
            project_kind=ids["project_kind"],
            session_id=f"tamper-{project_kind}",
            candidate=candidate2,
            capsys=capsys,
            out_dir=canonical_machine / "marker-out",
        )
        marker_manager = _conclusion(marker_compare)
        assert marker_manager["conclusion"] == "conflict"
        assert "entry_managed_markers_malformed" in _basis_codes(marker_manager)

        # Truncated managed marker fails closed.
        agent_path.write_text(
            original_agent_text.replace(MANAGED_BODY_END, "", 1),
            encoding="utf-8",
        )
        _, trunc_compare = _inspect_and_compare_cli(
            canonical_machine,
            target,
            project_id=ids["project_id"],
            project_kind=ids["project_kind"],
            session_id=f"tamper-{project_kind}",
            candidate=candidate2,
            capsys=capsys,
            out_dir=canonical_machine / "trunc-out",
        )
        trunc_manager = _conclusion(trunc_compare)
        assert trunc_manager["conclusion"] == "conflict"
        assert "entry_managed_markers_malformed" in _basis_codes(trunc_manager)
        agent_path.write_text(original_agent_text, encoding="utf-8")

        # Fake/synthetic candidate template digest is rejected (no self-proof).
        fake_candidate = json.loads(json.dumps(candidate2))
        fake_candidate["templates"]["digest"] = template_digest(
            CURRENT_RULE_VERSION
        )
        _, fake_compare = _inspect_and_compare_cli(
            canonical_machine,
            target,
            project_id=ids["project_id"],
            project_kind=ids["project_kind"],
            session_id=f"tamper-{project_kind}",
            candidate=fake_candidate,
            capsys=capsys,
            out_dir=canonical_machine / "fake-out",
        )
        fake_manager = _conclusion(fake_compare)
        assert fake_manager["conclusion"] == "conflict"
        assert "template_digest_mismatch" in _basis_codes(fake_manager)

        # Real template drift is rejected and does not change the candidate.
        template_file = global2 / "templates" / "standards" / "SECURITY.md"
        assert template_file.is_file()
        original_template = template_file.read_text(encoding="utf-8")
        template_file.write_text(
            original_template + "\n未登记模板漂移\n", encoding="utf-8"
        )
        candidate_after_drift = _candidate_via_cli(
            ids["project_id"], ids["project_kind"], capsys
        )
        assert (
            candidate_after_drift["templates"]["digest"]
            == candidate2["templates"]["digest"]
        )
        template_report, template_compare = _inspect_and_compare_cli(
            canonical_machine,
            target,
            project_id=ids["project_id"],
            project_kind=ids["project_kind"],
            session_id=f"tamper-{project_kind}",
            candidate=candidate2,
            capsys=capsys,
            out_dir=canonical_machine / "template-out",
        )
        assert (
            template_report["template"]["digest"]
            != candidate2["templates"]["digest"]
        )
        template_manager = _conclusion(template_compare)
        assert template_manager["conclusion"] == "conflict"
        assert "template_digest_mismatch" in _basis_codes(template_manager)
        template_file.write_text(original_template, encoding="utf-8")

        # Conflicting template version sources are rejected.
        (global2 / "VERSION").write_text("1.4.9\n", encoding="utf-8")
        _, version_compare = _inspect_and_compare_cli(
            canonical_machine,
            target,
            project_id=ids["project_id"],
            project_kind=ids["project_kind"],
            session_id=f"tamper-{project_kind}",
            candidate=candidate2,
            capsys=capsys,
            out_dir=canonical_machine / "version-out",
        )
        version_manager = _conclusion(version_compare)
        assert version_manager["conclusion"] == "conflict"
        assert "template_version_conflict" in _basis_codes(version_manager)
        assert home2.is_dir()


# ---------------------------------------------------------------------------
# N3 / A3: real legacy 1.3.8 plan -> apply -> readback -> reload -> reopen
# ---------------------------------------------------------------------------


def _plan_cli(
    *,
    machine: Path,
    workspace: Path,
    state_dir: Path,
    project_id: str,
    project_kind: str,
    session_id: str,
    capsys: pytest.CaptureFixture[str],
    binding: Path | None = None,
    extra: list[Any] | None = None,
    now_iso: str | None = None,
) -> tuple[int, str, str]:
    args: list[Any] = [
        "upgrade-r5",
        "plan",
        "--snapshot-root",
        machine,
        "--project-root",
        workspace,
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
    ]
    if now_iso is not None:
        args.extend(["--now", now_iso])
    if binding is not None:
        args.extend(["--binding", binding])
    if extra:
        args.extend(extra)
    return _run_cli(args, capsys)


def _apply_cli(
    *,
    plan_file: Path,
    state_dir: Path,
    project_id: str,
    project_kind: str,
    session_id: str,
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


def test_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for project_kind in PROJECT_KINDS:
        project_id = "meta-flow" if project_kind == "meta-flow" else "r5-bind-prod"
        session_id = f"legacy-{project_kind}"
        machine = tmp_path / f"plan-{project_kind}"
        workspace = _build_legacy_machine(
            machine,
            project_id=project_id,
            project_kind=project_kind,
            monkeypatch=monkeypatch,
            session_id=session_id,
        )
        candidate = _candidate_via_cli(project_id, project_kind, capsys)
        report, compare_report = _inspect_and_compare_cli(
            machine,
            workspace,
            project_id=project_id,
            project_kind=project_kind,
            session_id=session_id,
            candidate=candidate,
            capsys=capsys,
            out_dir=machine / "pre-out",
        )
        assert report["legacy_identity"] is True
        assert report["project_type"] == project_kind
        manager_compare = _conclusion(compare_report)
        assert manager_compare["conclusion"] == "direct_upgrade", manager_compare
        assert "legacy_pending_upgrade" in " ".join(manager_compare.get("notes") or [])

        state_dir = tmp_path / f"state-{project_kind}"
        before_machine = _tree_digest(machine)
        plan_now = (datetime.now(UTC) + timedelta(seconds=30)).isoformat()
        rc1, out1, err1 = _plan_cli(
            machine=machine,
            workspace=workspace,
            state_dir=state_dir,
            project_id=project_id,
            project_kind=project_kind,
            session_id=session_id,
            capsys=capsys,
            now_iso=plan_now,
        )
        assert rc1 == 0, (out1, err1)
        plan1 = json.loads(out1)
        rc2, out2, err2 = _plan_cli(
            machine=machine,
            workspace=workspace,
            state_dir=state_dir,
            project_id=project_id,
            project_kind=project_kind,
            session_id=session_id,
            capsys=capsys,
            now_iso=plan_now,
        )
        assert rc2 == 0, (out2, err2)
        plan2 = json.loads(out2)
        assert plan1["ok"] is True, plan1
        assert plan1["plan_id"] == plan2["plan_id"]
        assert (
            plan1["expected_manifest_digest"] == plan2["expected_manifest_digest"]
        )
        assert _tree_digest(machine) == before_machine
        assert not state_dir.exists()
        dir_plan = next(iter(plan1["directories"].values()))
        assert dir_plan["from_version"] == "1.3.8"
        assert dir_plan["target_version"] == CURRENT_RULE_VERSION
        assert dir_plan["operations"], dir_plan
        assert not dir_plan["conflicts"]
        assert not dir_plan["blockers"]

        # Drift after planning is rejected with zero project writes.
        drift_machine = tmp_path / f"drift-{project_kind}"
        drift_workspace = _build_legacy_machine(
            drift_machine,
            project_id=project_id,
            project_kind=project_kind,
            monkeypatch=monkeypatch,
            session_id=f"drift-{project_kind}",
        )
        drift_state = tmp_path / f"drift-state-{project_kind}"
        rc, out, err = _plan_cli(
            machine=drift_machine,
            workspace=drift_workspace,
            state_dir=drift_state,
            project_id=project_id,
            project_kind=project_kind,
            session_id=f"drift-{project_kind}",
            capsys=capsys,
        )
        assert rc == 0, (out, err)
        drift_plan = json.loads(out)
        drift_file = drift_workspace / "CLAUDE.md"
        drift_file.write_text(
            drift_file.read_text(encoding="utf-8") + "\nDRIFT-AFTER-PLAN\n",
            encoding="utf-8",
        )
        drifted_snapshot = _tree_digest(drift_workspace)
        drift_plan_file = _write_json(drift_machine / "drift-plan.json", drift_plan)
        rc, out, err = _apply_cli(
            plan_file=drift_plan_file,
            state_dir=drift_state,
            project_id=project_id,
            project_kind=project_kind,
            session_id="drift-apply",
            capsys=capsys,
        )
        assert rc == 4
        drift_result = json.loads(out)
        assert drift_result["status"] == "blocked"
        assert any(
            item["code"] == "DIGEST_DRIFT"
            for item in drift_result.get("rejected_directories") or []
        ), {
            key: drift_result.get(key)
            for key in ("status", "message", "rejected_directories", "conflicts", "next_action")
        }
        assert _tree_digest(drift_workspace) == drifted_snapshot

        # Apply the unchanged plan, then verify real disk readback + reload.
        plan_file = _write_json(machine / "plan.json", plan1)
        rc, out, err = _apply_cli(
            plan_file=plan_file,
            state_dir=state_dir,
            project_id=project_id,
            project_kind=project_kind,
            session_id=f"apply-{project_kind}",
            capsys=capsys,
        )
        assert rc == 0, (out, err)
        applied = json.loads(out)
        assert applied["status"] == "applied_pending_reload", applied
        assert applied["write_set_outside"] == []
        run_id = applied["run_id"]
        artifact = render_install_artifact(
            CURRENT_RULE_VERSION, "manager", "claude-code", project_kind, project_id
        )
        assert artifact.ok, artifact.deny
        manager_text = (workspace / ".claude" / "agents" / "manager.md").read_text(
            encoding="utf-8"
        )
        assert manager_text == artifact.file_map()[".claude/agents/manager.md"].text
        claude_text = (workspace / "CLAUDE.md").read_text(encoding="utf-8")
        for rule_id in ROLE_RULE_IDS["manager"]:
            assert ROLE_RULES["manager"][rule_id] in manager_text
            assert ROLE_RULES["manager"][rule_id] in claude_text
        assert (
            f"@{project_id}-contract/workspace/CLAUDE.md" in claude_text
        ), "legacy @import must stay in the canonical user section"
        install_yaml = yaml.safe_load(
            (workspace / ".meta-flow" / "install.yaml").read_text(encoding="utf-8")
        )
        assert install_yaml["schema"] == 3
        assert install_yaml["rule_version"] == CURRENT_RULE_VERSION
        snapshot = read_install_snapshot(
            workspace,
            role="manager",
            host="claude-code",
            project_id=project_id,
            project_kind=project_kind,
        )
        assert snapshot.ok, snapshot.findings

        # New session anchor + explicit isolated probe fixture + StateStore.
        reload_session = f"reload-{project_kind}"
        _fresh_session(workspace, reload_session)
        fixture_file = _write_probe_fixture(
            machine / f"reload-fixture-{project_kind}.json", "claude-code"
        )
        store_path = tmp_path / f"reload-{project_kind}.sqlite"
        reload_payload = _run_json(
            [
                "upgrade-r5",
                "reload",
                "--run-id",
                run_id,
                "--new-session-id",
                reload_session,
                "--state-dir",
                state_dir,
                "--store-sqlite",
                store_path,
                "--host",
                "claude-code",
                "--probe-fixture",
                fixture_file,
                "--expected-rule-version",
                CURRENT_RULE_VERSION,
                "--project-id",
                project_id,
                "--project-kind",
                project_kind,
                "--actor-role",
                "maintainer",
                "--actor-project-id",
                project_id,
                "--actor-project-kind",
                project_kind,
                "--json",
            ],
            capsys,
        )
        assert reload_payload["status"] == "verified", reload_payload
        assert reload_payload["authority_granted"] is True
        assert reload_payload["block_cleared"] is True
        checks = reload_payload["disk_host_checks"]
        assert checks and checks[0]["bind_ok"] is True
        assert checks[0]["probe_ok"] is True
        assert checks[0]["probe_evidence_level"] == "isolated"
        assert checks[0]["probe_real_host_verified"] is False
        assert checks[0]["actual_load_basis"] == "installed_disk_read"

        # After upgrade: real inventory + compare stay clean (reopen).
        _write_package_metadata(machine, CURRENT_RULE_VERSION, skills=True)
        _set_global_version(machine / "home" / ".meta-flow", CURRENT_RULE_VERSION)
        post_report, post_compare = _inspect_and_compare_cli(
            machine,
            workspace,
            project_id=project_id,
            project_kind=project_kind,
            session_id=reload_session,
            candidate=candidate,
            capsys=capsys,
            out_dir=machine / "post-out",
        )
        post_manager = _conclusion(post_compare)
        assert post_manager["conclusion"] in {"satisfied", "direct_upgrade"}
        assert "entry_digest_mismatch" not in _basis_codes(post_manager)
        assert "template_digest_mismatch" not in _basis_codes(post_manager)
        assert post_report["template"]["digest"] == candidate["templates"]["digest"]
        reopen_state = tmp_path / f"reopen-{project_kind}"
        rc, out, err = _plan_cli(
            machine=machine,
            workspace=workspace,
            state_dir=reopen_state,
            project_id=project_id,
            project_kind=project_kind,
            session_id=reload_session,
            capsys=capsys,
        )
        assert rc == 0, (out, err)
        reopened = json.loads(out)
        assert reopened["ok"] is True, reopened
        reopen_dir = next(iter(reopened["directories"].values()))
        assert reopen_dir["from_version"] == CURRENT_RULE_VERSION
        assert not reopen_dir["operations"]
        assert not reopen_dir["conflicts"]
        assert not reopen_dir["blockers"]

    # -- N3 negatives: wrong project, old anchor, missing evidence -----------
    project_id, project_kind = "meta-flow", "meta-flow"
    neg_machine = tmp_path / "neg-wrong-project"
    neg_workspace = _build_legacy_machine(
        neg_machine,
        project_id=project_id,
        project_kind=project_kind,
        monkeypatch=monkeypatch,
        session_id="neg-session",
    )
    neg_candidate = _candidate_via_cli(project_id, project_kind, capsys)
    wrong_report, wrong_compare = _inspect_and_compare_cli(
        neg_machine,
        neg_workspace,
        project_id=project_id,
        project_kind=project_kind,
        session_id="neg-session",
        candidate=neg_candidate,
        capsys=capsys,
        out_dir=neg_machine / "wrong-out",
    )
    assert wrong_report["project_type"] == project_kind
    # Wrong project binding in inspect/compare candidate identity.
    wrong_candidate = dict(neg_candidate)
    wrong_candidate["project_id"] = "other-project"
    wrong_candidate_file = _write_json(neg_machine / "candidate-wrong.json", wrong_candidate)
    wrong_report_file = _write_json(
        neg_machine / "wrong-out" / "inventory-report.json", wrong_report
    )
    rc, out, err = _run_cli(
        [
            "inventory",
            "compare",
            "--observations",
            wrong_report_file,
            "--candidate",
            wrong_candidate_file,
            "--json",
        ],
        capsys,
    )
    assert rc == 0, (out, err)
    wrong_manager = _conclusion(json.loads(out)["compare"])
    assert wrong_manager["conclusion"] == "conflict"
    assert "binding_mismatch" in _basis_codes(wrong_manager)
    # Wrong project binding for upgrade-r5 plan is rejected fail-closed.
    binding_file = _write_json(
        neg_machine / "wrong-binding.json",
        {
            "project_id": "other-project",
            "directories": {
                f"{project_id}:root": {
                    "root": str(neg_workspace),
                    "project_id": project_id,
                    "role": "manager",
                }
            },
        },
    )
    wrong_state = tmp_path / "neg-wrong-state"
    before_wrong = _tree_digest(neg_machine)
    rc, out, err = _plan_cli(
        machine=neg_machine,
        workspace=neg_workspace,
        state_dir=wrong_state,
        project_id=project_id,
        project_kind=project_kind,
        session_id="neg-session",
        capsys=capsys,
        binding=binding_file,
    )
    assert rc != 0
    assert "CROSS_PROJECT" in out + err
    assert _tree_digest(neg_machine) == before_wrong
    assert not wrong_state.exists()

    # Old / stale session anchor is rejected.
    anchor_file = next(
        (neg_workspace / ".meta-flow" / "session-roles").glob("*.yaml")
    )
    anchor_text = anchor_file.read_text(encoding="utf-8")
    old_time = (datetime.now(UTC) - timedelta(days=30)).isoformat()
    stale_text = anchor_text
    for line in anchor_text.splitlines():
        if line.startswith("updated_at:"):
            stale_text = anchor_text.replace(line, f"updated_at: {old_time}")
            break
    anchor_file.write_text(stale_text, encoding="utf-8")
    stale_report, stale_compare = _inspect_and_compare_cli(
        neg_machine,
        neg_workspace,
        project_id=project_id,
        project_kind=project_kind,
        session_id="neg-session",
        candidate=neg_candidate,
        capsys=capsys,
        out_dir=neg_machine / "stale-out",
    )
    assert stale_report["read_only_verified"] is True
    stale_manager = _conclusion(stale_compare)
    assert stale_manager["conclusion"] == "conflict"
    assert "anchor_stale" in _basis_codes(stale_manager)
    stale_state = tmp_path / "neg-stale-state"
    rc, out, err = _plan_cli(
        machine=neg_machine,
        workspace=neg_workspace,
        state_dir=stale_state,
        project_id=project_id,
        project_kind=project_kind,
        session_id="neg-session",
        capsys=capsys,
    )
    assert rc == 0, (out, err)
    stale_plan = json.loads(out)
    stale_dir = next(iter(stale_plan["directories"].values()))
    assert stale_dir["blockers"]
    assert not stale_dir["operations"]
    anchor_file.write_text(anchor_text, encoding="utf-8")

    # Old path anchor is rejected (anchor_mismatch / old_path).
    old_path_machine = tmp_path / "neg-old-path"
    old_path_workspace = _build_legacy_machine(
        old_path_machine,
        project_id=project_id,
        project_kind=project_kind,
        monkeypatch=monkeypatch,
        session_id="old-path-session",
    )
    old_anchor = next(
        (old_path_workspace / ".meta-flow" / "session-roles").glob("*.yaml")
    )
    old_anchor_text = old_anchor.read_text(encoding="utf-8")
    old_anchor.write_text(
        old_anchor_text.replace(
            f"root: {old_path_workspace}",
            f"root: {old_path_machine / 'old-root'}",
        ),
        encoding="utf-8",
    )
    old_report, old_compare = _inspect_and_compare_cli(
        old_path_machine,
        old_path_workspace,
        project_id=project_id,
        project_kind=project_kind,
        session_id="old-path-session",
        candidate=neg_candidate,
        capsys=capsys,
        out_dir=old_path_machine / "old-out",
    )
    assert old_report["read_only_verified"] is True
    old_manager = _conclusion(old_compare)
    assert old_manager["conclusion"] == "conflict"
    assert {"anchor_mismatch", "anchor_old_path"} & _basis_codes(old_manager)

    # Missing boundary/snapshot evidence is rejected (missing evidence denies).
    no_boundary_machine = tmp_path / "neg-no-boundary"
    no_boundary_workspace = _build_legacy_machine(
        no_boundary_machine,
        project_id=project_id,
        project_kind=project_kind,
        monkeypatch=monkeypatch,
        session_id="no-boundary-session",
        with_boundary=False,
    )
    no_boundary_candidate = _candidate_via_cli(project_id, project_kind, capsys)
    no_boundary_report, no_boundary_compare = _inspect_and_compare_cli(
        no_boundary_machine,
        no_boundary_workspace,
        project_id=project_id,
        project_kind=project_kind,
        session_id="no-boundary-session",
        candidate=no_boundary_candidate,
        capsys=capsys,
        out_dir=no_boundary_machine / "no-boundary-out",
    )
    assert no_boundary_report["read_only_verified"] is True
    no_boundary_manager = _conclusion(no_boundary_compare)
    assert no_boundary_manager["conclusion"] in {
        "unknown",
        "migration_required",
    }, no_boundary_manager
    assert "binding_mismatch" not in _basis_codes(no_boundary_manager)
    no_boundary_state = tmp_path / "neg-no-boundary-state"
    rc, out, err = _plan_cli(
        machine=no_boundary_machine,
        workspace=no_boundary_workspace,
        state_dir=no_boundary_state,
        project_id=project_id,
        project_kind=project_kind,
        session_id="no-boundary-session",
        capsys=capsys,
    )
    assert rc == 0, (out, err)
    no_boundary_plan = json.loads(out)
    no_boundary_dir = next(iter(no_boundary_plan["directories"].values()))
    assert no_boundary_dir["blockers"]
    assert not no_boundary_dir["operations"]

    # Missing session anchor (static record is not a session) denies plan.
    no_anchor_machine = tmp_path / "neg-no-anchor"
    no_anchor_workspace = _build_legacy_machine(
        no_anchor_machine,
        project_id=project_id,
        project_kind=project_kind,
        monkeypatch=monkeypatch,
        session_id="removed-anchor",
    )
    for path in (no_anchor_workspace / ".meta-flow" / "session-roles").glob("*.yaml"):
        path.unlink()
    no_anchor_state = tmp_path / "neg-no-anchor-state"
    rc, out, err = _plan_cli(
        machine=no_anchor_machine,
        workspace=no_anchor_workspace,
        state_dir=no_anchor_state,
        project_id=project_id,
        project_kind=project_kind,
        session_id="removed-anchor",
        capsys=capsys,
    )
    assert rc == 0, (out, err)
    no_anchor_plan = json.loads(out)
    no_anchor_dir = next(iter(no_anchor_plan["directories"].values()))
    assert no_anchor_dir["blockers"]
    assert not no_anchor_dir["operations"]

    # F6 preserved: copying a legacy install to a new path is rejected by the
    # absolute workspace_root check (no automatic relocation).
    f6_machine = tmp_path / "neg-f6"
    f6_workspace = _build_legacy_machine(
        f6_machine,
        project_id=project_id,
        project_kind=project_kind,
        monkeypatch=monkeypatch,
        session_id="f6-session",
    )
    relocated = tmp_path / "neg-f6-relocated" / "workspace"
    shutil.copytree(f6_workspace, relocated, symlinks=True)
    rc, out, err = _run_cli(
        ["upgrade", "--project-dir", relocated, "--dry-run"], capsys
    )
    assert rc != 0
    assert "workspace_root" in out + err


# ---------------------------------------------------------------------------
# Fixed legacy upgrade route (mf upgrade) also reopens cleanly
# ---------------------------------------------------------------------------


def test_legacy_mf_upgrade_route_reopens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for project_kind in PROJECT_KINDS:
        project_id = "meta-flow" if project_kind == "meta-flow" else "r5-upgrade-prod"
        machine = tmp_path / f"legacy-upgrade-{project_kind}"
        workspace = _build_legacy_machine(
            machine,
            project_id=project_id,
            project_kind=project_kind,
            monkeypatch=monkeypatch,
            session_id=f"upgrade-{project_kind}",
        )
        before = _tree_digest(machine)
        # Double dry-run: same plan semantics, zero writes.
        rc, out1, err = _run_cli(
            ["upgrade", "--project-dir", workspace, "--dry-run"], capsys
        )
        assert rc == 0, (out1, err)
        plan1 = json.loads(out1[out1.index("{") :])
        rc, out2, err = _run_cli(
            ["upgrade", "--project-dir", workspace, "--dry-run"], capsys
        )
        assert rc == 0, (out2, err)
        plan2 = json.loads(out2[out2.index("{") :])
        assert plan1["mutations"] == plan2["mutations"]
        assert plan1["mutations"] > 0
        assert _tree_digest(machine) == before
        rc, out, err = _run_cli(
            ["upgrade", "--project-dir", workspace], capsys
        )
        assert rc == 0, (out, err)
        manifest = load_install_manifest(workspace)
        assert manifest.get("r5_canonical") is True
        manager_text = (workspace / ".claude" / "agents" / "manager.md").read_text(
            encoding="utf-8"
        )
        claude_text = (workspace / "CLAUDE.md").read_text(encoding="utf-8")
        for rule_id in ROLE_RULE_IDS["manager"]:
            assert ROLE_RULES["manager"][rule_id] in manager_text
            assert ROLE_RULES["manager"][rule_id] in claude_text
        assert f"@{project_id}-contract/workspace/CLAUDE.md" in claude_text
        _set_global_version(machine / "home" / ".meta-flow", CURRENT_RULE_VERSION)
        _write_package_metadata(machine, CURRENT_RULE_VERSION, skills=True)
        session_id = f"upgrade-post-{project_kind}"
        _fresh_session(workspace, session_id)
        candidate = _candidate_via_cli(project_id, project_kind, capsys)
        _report, compare_report = _inspect_and_compare_cli(
            machine,
            workspace,
            project_id=project_id,
            project_kind=project_kind,
            session_id=session_id,
            candidate=candidate,
            capsys=capsys,
            out_dir=machine / "post",
        )
        manager_compare = _conclusion(compare_report)
        assert manager_compare["conclusion"] in {"satisfied", "direct_upgrade"}
        assert "entry_digest_mismatch" not in _basis_codes(manager_compare)
        assert "template_digest_mismatch" not in _basis_codes(manager_compare)
        reopen_state = tmp_path / f"legacy-upgrade-state-{project_kind}"
        rc, out, err = _plan_cli(
            machine=machine,
            workspace=workspace,
            state_dir=reopen_state,
            project_id=project_id,
            project_kind=project_kind,
            session_id=session_id,
            capsys=capsys,
        )
        assert rc == 0, (out, err)
        reopened = json.loads(out)
        assert reopened["ok"] is True
        reopen_dir = next(iter(reopened["directories"].values()))
        assert not reopen_dir["operations"]
        assert not reopen_dir["blockers"]

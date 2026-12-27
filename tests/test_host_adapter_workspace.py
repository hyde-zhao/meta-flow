"""R5-P3-T035 workspace session anchor bind/probe tests (CHG-0045, BUG-0059).

Security card R5-P3-T035 negative-matrix nodes:
* N1 ``test_binding`` -- cross-project / fake-root session anchors are denied
  (INV-1).
* N2 ``test_session`` -- missing, expired and forged subdirectory session
  records are denied (INV-2).
* N3 ``test_scope``   -- wrong role, directory mix-up and permission drift are
  denied (INV-3).

All scenarios run in isolated temporary HOME/META_FLOW_HOME and temporary
projects; no real workspace install, real host session, external service, Git
commit, push, release or deployment is performed.
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from meta_flow import cli
from meta_flow.global_store import bootstrap
from meta_flow.host_adapter import (
    load_session_from_anchor,
    read_install_snapshot,
)

FOUR_ROLES = ("manager", "designer", "worker", "maintainer")
TWO_HOSTS = ("claude-code", "codex")
PROJECT_KINDS = ("meta-flow", "production")


# ---------------------------------------------------------------------------
# Isolation / CLI helpers
# ---------------------------------------------------------------------------


def _activate(machine: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = machine / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("META_FLOW_HOME", str(home / ".meta-flow"))
    for name in (
        "CLAUDE_CODE_SESSION_ID",
        "CODEX_THREAD_ID",
        "CODEX_SESSION_ID",
        "MF_ROLE",
        "MF_ACTOR",
    ):
        monkeypatch.delenv(name, raising=False)
    bootstrap()
    return home


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    machine = tmp_path / "machine"
    machine.mkdir(parents=True)
    _activate(machine, monkeypatch)
    return machine


def _cli(
    argv: list[Any], capsys: pytest.CaptureFixture[str]
) -> tuple[int, str, str]:
    capsys.readouterr()
    rc = cli.main([str(item) for item in argv])
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def _run_cli(
    argv: list[Any], capsys: pytest.CaptureFixture[str]
) -> tuple[int, str, str]:
    return _cli(argv, capsys)


def _run_json(
    argv: list[Any], capsys: pytest.CaptureFixture[str]
) -> dict[str, Any]:
    rc, out, err = _cli(argv, capsys)
    assert rc == 0, f"argv={argv} rc={rc} out={out!r} err={err!r}"
    return json.loads(out)


def _session_start(
    role_dir: Path,
    session_id: str,
    monkeypatch: pytest.MonkeyPatch,
    *,
    source: str = "startup",
) -> None:
    payload = json.dumps(
        {
            "hook_event_name": "SessionStart",
            "session_id": session_id,
            "cwd": str(role_dir),
            "source": source,
        },
        ensure_ascii=False,
    )
    with monkeypatch.context() as ctx:
        ctx.setattr(sys, "stdin", io.StringIO(payload))
        rc = cli.main(["hook", "session-start"])
    assert rc == 0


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


def _probe_fixture_payload(host: str) -> dict[str, Any]:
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
        "host_semantics": {
            name: _capabilities(name) for name in TWO_HOSTS
        },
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


def _write_probe_fixture(machine: Path, host: str) -> Path:
    path = machine / f"probe-fixture-{host}.json"
    path.write_text(
        json.dumps(_probe_fixture_payload(host), ensure_ascii=False, indent=2)
        + "\n",
        encoding="utf-8",
    )
    return path


def _fresh_workspace(
    machine: Path,
    project_kind: str,
    capsys: pytest.CaptureFixture[str],
) -> dict[str, Any]:
    name = "meta-flow" if project_kind == "meta-flow" else "r5-t035-prod"
    workspace = machine / f"ws-{project_kind}"
    workspace.mkdir(parents=True)
    contract = workspace / "meta-contract"
    worker = workspace / "meta-flow"
    maintainer = workspace / ".meta-flow" / "maintainer"

    def run(argv: list[Any]) -> None:
        rc, out, err = _run_cli(argv, capsys)
        assert rc == 0, f"{argv} rc={rc}\nout={out}\nerr={err}"

    run(
        [
            "install",
            "claude",
            "--project-dir",
            workspace,
            "--agent",
            "manager",
        ]
    )
    run(
        [
            "workspace",
            "init",
            "--project-dir",
            workspace,
            "--name",
            name,
            "--contract-dir",
            "meta-contract",
            "--roadmap",
            "R1",
            "--phase",
            "P1",
            "--version",
            "1.0.0",
        ]
    )
    run(
        [
            "install",
            "designer",
            "--project-dir",
            contract,
            "--workspace-root",
            workspace,
        ]
    )
    run(
        [
            "workspace",
            "add-project",
            "--project-dir",
            workspace,
            "--name",
            "meta-flow",
            "--path",
            "meta-flow",
            "--delivery",
            name,
        ]
    )
    run(
        [
            "install",
            "claude",
            "--agent",
            "maintainer",
            "--project-dir",
            maintainer,
            "--workspace-root",
            workspace,
            "--contract-dir",
            contract,
            "--force",
        ]
    )
    run(
        [
            "install",
            "codex",
            "--project-dir",
            workspace,
            "--workspace",
        ]
    )
    return {
        "name": name,
        "project_id": name,
        "project_kind": project_kind,
        "root": workspace,
        "contract": contract,
        "worker": worker,
        "maintainer": maintainer,
        "targets": {
            "manager": workspace,
            "designer": contract,
            "worker": worker,
            "maintainer": maintainer,
        },
    }


def _write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    return _write_text(
        path,
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
    )


def _write_json(path: Path, data: Any) -> Path:
    return _write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _anchor_filename(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32] + ".yaml"


def _write_anchor_file(anchor_root: Path, fields: dict[str, Any]) -> Path:
    lines: list[str] = []
    for key, value in fields.items():
        if value is None:
            continue
        if isinstance(value, bool):
            value = "true" if value else "false"
        lines.append(f"{key}: {value}")
    path = anchor_root / ".meta-flow" / "session-roles" / _anchor_filename(
        str(fields["session_id"])
    )
    return _write_text(path, "\n".join(lines) + "\n")


def _legacy_workspace(
    machine: Path,
    project_kind: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    """Build a synthetic 1.3.8 layout and run the real ``mf upgrade`` path."""
    from meta_flow.upgrade_r5 import builtin_registry

    name = "meta-flow" if project_kind == "meta-flow" else "r5-t035-prod"
    workspace = machine / f"legacy-{project_kind}"
    contract = workspace / "meta-contract"
    worker = workspace / "meta-flow"
    maintainer = workspace / ".meta-flow" / "maintainer"
    for directory in (
        workspace / ".meta-flow",
        contract / "workspace",
        contract / ".meta-flow",
        worker,
        maintainer,
    ):
        directory.mkdir(parents=True, exist_ok=True)
    _write_yaml(
        workspace / ".meta-flow" / "workspace.yaml",
        {
            "schema": 1,
            "project_id": name,
            "project_kind": project_kind,
            "project_name": name,
            "contract_dir": "meta-contract",
            "readme_link_mode": "copy",
            "subprojects": [
                {
                    "id": "meta-flow",
                    "path": "meta-flow",
                    "delivery": name,
                    "agent": "worker",
                }
            ],
        },
    )
    _write_yaml(
        contract / "workspace" / "mf.workspace.yaml",
        {
            "schema": 1,
            "project": {
                "name": name,
                "id": name,
                "kind": project_kind,
                "contract_dir": "meta-contract",
                "contract_remote": None,
                "link_mode": "copy",
            },
            "subprojects": [
                {
                    "id": "meta-flow",
                    "path": "meta-flow",
                    "delivery": name,
                    "agent": "worker",
                }
            ],
            "template_version": "2026-12-09.1",
        },
    )
    _write_yaml(
        contract / ".meta-flow" / "role.yaml",
        {"role": "manager", "workspace_root": ".."},
    )
    _write_text(contract / "workspace" / "CLAUDE.md", "# Legacy contract workspace\n")

    targets = {
        "manager": workspace,
        "designer": contract,
        "worker": worker,
        "maintainer": maintainer,
    }
    scopes = {
        "manager": "project-root",
        "designer": "contract",
        "worker": "subproject",
        "maintainer": "maintainer-standalone",
    }
    registry = builtin_registry()
    for role, target in targets.items():
        target.mkdir(parents=True, exist_ok=True)
        legacy_files = registry.target_manifest(
            "1.3.8", role, "both", project_kind, name
        )
        for rel, spec in legacy_files.items():
            if rel == ".meta-flow/install.yaml":
                continue
            write_path = target / rel
            write_path.parent.mkdir(parents=True, exist_ok=True)
            write_path.write_bytes(spec.content)
        manifest: dict[str, Any] = {
            "schema": 1,
            "role": role,
            "project_id": name,
            "project_kind": project_kind,
            "install_scope": scopes[role],
            "project_dir": str(target),
            "workspace_root": str(workspace),
            "contract_dir": str(contract),
            "agents": [role],
            "tool_version": "1.3.8",
            "template_version": "2026-12-09.1",
            "files": [],
            "claude": {"path": "CLAUDE.md", "managed_role": role},
            "settings": {"path": ".claude/settings.json", "agent": role},
            "readme": {"path": "README.md", "created": False},
        }
        if role == "worker":
            manifest["delivery"] = name
        _write_yaml(target / ".meta-flow" / "install.yaml", manifest)

    for role, target in targets.items():
        with monkeypatch.context() as ctx:
            ctx.chdir(workspace)
            rc, out, err = _run_cli(
                ["upgrade", "--project-dir", target, "--force"], capsys
            )
        assert rc == 0, f"upgrade {role} rc={rc}\nout={out}\nerr={err}"
    return {
        "name": name,
        "project_id": name,
        "project_kind": project_kind,
        "root": workspace,
        "contract": contract,
        "worker": worker,
        "maintainer": maintainer,
        "targets": targets,
    }


def _run_outcome(
    argv: list[Any], capsys: pytest.CaptureFixture[str]
) -> tuple[int, dict[str, Any] | None, dict[str, Any] | None]:
    rc, out, err = _cli(argv, capsys)
    payload = None
    error = None
    if out.strip():
        try:
            payload = json.loads(out)
        except json.JSONDecodeError:
            payload = None
    if err.strip():
        try:
            error = json.loads(err)
        except json.JSONDecodeError:
            error = None
    return rc, payload, error


def _denied_reason(
    rc: int,
    payload: dict[str, Any] | None,
    error: dict[str, Any] | None,
) -> str:
    del rc
    if isinstance(payload, dict):
        binding = payload.get("binding")
        if isinstance(binding, dict):
            deny = binding.get("deny")
            if isinstance(deny, dict):
                return str(deny.get("reason") or "")
        probe = payload.get("probe")
        if isinstance(probe, dict):
            deny = probe.get("deny")
            if isinstance(deny, dict):
                return str(deny.get("reason") or "")
    if isinstance(error, dict):
        message = str((error.get("error") or {}).get("message") or "")
        return message.split(":", 1)[0]
    return ""


def _bind_argv(
    target: Path, role: str, host: str, session_id: str
) -> list[Any]:
    return [
        "host",
        "bind",
        "--project-dir",
        target,
        "--role",
        role,
        "--host",
        host,
        "--session",
        session_id,
        "--json",
    ]


def _probe_argv(
    target: Path,
    role: str,
    host: str,
    session_id: str,
    fixture: Path,
) -> list[Any]:
    return [
        "host",
        "probe",
        "--project-dir",
        target,
        "--role",
        role,
        "--host",
        host,
        "--session",
        session_id,
        "--fixture",
        fixture,
        "--json",
    ]


def test_fresh_and_upgrade_command_matrix(
    isolated_env: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A1/A2: four roles x two hosts x two kinds x fresh/upgrade via real CLI."""
    fixtures = {host: _write_probe_fixture(isolated_env, host) for host in TWO_HOSTS}
    cells: list[dict[str, Any]] = []
    for project_kind in PROJECT_KINDS:
        fresh = _fresh_workspace(isolated_env, project_kind, capsys)
        upgraded = _legacy_workspace(
            isolated_env, project_kind, capsys, monkeypatch
        )
        for install_path, info in (("fresh", fresh), ("upgrade", upgraded)):
            for role in FOUR_ROLES:
                target: Path = info["targets"][role]
                for host in TWO_HOSTS:
                    session_id = (
                        f"t035-{install_path}-{project_kind}-{role}-{host}"
                    )
                    _session_start(target, session_id, monkeypatch)
                    bind = _run_json(
                        _bind_argv(target, role, host, session_id), capsys
                    )
                    assert bind["ok"] is True, (
                        install_path,
                        project_kind,
                        role,
                        host,
                        bind,
                    )
                    probe = _run_json(
                        _probe_argv(
                            target, role, host, session_id, fixtures[host]
                        ),
                        capsys,
                    )
                    assert probe["ok"] is True, (
                        install_path,
                        project_kind,
                        role,
                        host,
                        probe,
                    )
                    assert probe["probe"]["evidence_level"] == "isolated"
                    assert probe["probe"]["real_host_verified"] is False
                    cells.append(
                        {
                            "install_path": install_path,
                            "project_kind": project_kind,
                            "role": role,
                            "host": host,
                            "session_id": session_id,
                            "root": str(target),
                        }
                    )
    assert len(cells) == 32


def test_binding(
    isolated_env: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N1: cross-project / fake-root session anchors denied; manager kept."""
    info = _fresh_workspace(isolated_env, "meta-flow", capsys)
    workspace = info["root"]
    fixture = _write_probe_fixture(isolated_env, "claude-code")

    # Manager normal path stays valid.
    manager_sid = "t035-n1-manager"
    _session_start(workspace, manager_sid, monkeypatch)
    bind = _run_json(
        _bind_argv(workspace, "manager", "claude-code", manager_sid), capsys
    )
    assert bind["ok"] is True
    probe = _run_json(
        _probe_argv(workspace, "manager", "claude-code", manager_sid, fixture),
        capsys,
    )
    assert probe["ok"] is True

    # Cross-project: a real anchor from another project copied into this
    # workspace must not be accepted.
    other_ws = isolated_env / "other" / "workspace"
    other_ws.mkdir(parents=True)
    for argv in (
        ["install", "claude", "--project-dir", other_ws, "--agent", "manager"],
        [
            "workspace",
            "init",
            "--project-dir",
            other_ws,
            "--name",
            "r5-other-proj",
            "--contract-dir",
            "meta-contract",
            "--roadmap",
            "R1",
            "--phase",
            "P1",
            "--version",
            "1.0.0",
        ],
    ):
        rc, out, err = _run_cli(argv, capsys)
        assert rc == 0, (argv, out, err)
    other_sid = "t035-n1-other-session"
    _session_start(other_ws, other_sid, monkeypatch)
    source_anchor = (
        other_ws / ".meta-flow" / "session-roles" / _anchor_filename(other_sid)
    )
    assert source_anchor.is_file()
    copied = workspace / ".meta-flow" / "session-roles" / source_anchor.name
    copied.write_bytes(source_anchor.read_bytes())
    rc, payload, error = _run_outcome(
        _bind_argv(workspace, "manager", "claude-code", other_sid), capsys
    )
    assert rc != 0
    assert _denied_reason(rc, payload, error) == "ANCHOR_INVALID"

    # Fake root: anchor claims a role root outside the trusted workspace.
    fake_sid = "t035-n1-fake-root"
    _write_anchor_file(
        workspace,
        {
            "schema": 3,
            "role": "manager",
            "root": str(isolated_env / "outside-fake-root"),
            "cwd": str(workspace),
            "workspace_root": str(workspace),
            "contract_dir": str(info["contract"]),
            "project_id": info["project_id"],
            "project_kind": info["project_kind"],
            "source": "session-start",
            "session_id": fake_sid,
            "updated_at": datetime.now(UTC).isoformat(),
            "active": True,
        },
    )
    rc, payload, error = _run_outcome(
        _bind_argv(workspace, "manager", "claude-code", fake_sid), capsys
    )
    assert rc != 0
    assert _denied_reason(rc, payload, error) == "ANCHOR_INVALID"

    # Anchor inside the workspace but bound to another project is denied.
    wrong_project_sid = "t035-n1-wrong-project"
    _write_anchor_file(
        workspace,
        {
            "schema": 3,
            "role": "manager",
            "root": str(workspace),
            "cwd": str(workspace),
            "workspace_root": str(workspace),
            "contract_dir": str(info["contract"]),
            "project_id": "r5-other-proj",
            "project_kind": "production",
            "source": "session-start",
            "session_id": wrong_project_sid,
            "updated_at": datetime.now(UTC).isoformat(),
            "active": True,
        },
    )
    rc, payload, error = _run_outcome(
        _bind_argv(workspace, "manager", "claude-code", wrong_project_sid),
        capsys,
    )
    assert rc == 3
    assert _denied_reason(rc, payload, error) == "PROJECT_MISMATCH"


def test_session(
    isolated_env: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N2: missing/expired/forged-subdirectory session records denied."""
    info = _fresh_workspace(isolated_env, "meta-flow", capsys)
    workspace = info["root"]
    designer_dir = info["targets"]["designer"]
    fixture = _write_probe_fixture(isolated_env, "claude-code")

    # Positive: real SessionStart writes the anchor at the trusted workspace
    # root (not the role subdirectory); bind/probe read it via disk files.
    session_id = "t035-n2-designer-ok"
    _session_start(designer_dir, session_id, monkeypatch)
    anchor_path = workspace / ".meta-flow" / "session-roles" / _anchor_filename(
        session_id
    )
    assert anchor_path.is_file()
    assert not (
        designer_dir / ".meta-flow" / "session-roles" / anchor_path.name
    ).exists()
    bind = _run_json(
        _bind_argv(designer_dir, "designer", "claude-code", session_id), capsys
    )
    assert bind["ok"] is True
    probe = _run_json(
        _probe_argv(
            designer_dir, "designer", "claude-code", session_id, fixture
        ),
        capsys,
    )
    assert probe["ok"] is True
    assert probe["probe"]["evidence_level"] == "isolated"
    assert probe["probe"]["real_host_verified"] is False

    # Missing anchor.
    rc, payload, error = _run_outcome(
        _bind_argv(designer_dir, "designer", "claude-code", "t035-n2-missing"),
        capsys,
    )
    assert rc != 0
    assert _denied_reason(rc, payload, error) == "ANCHOR_INVALID"

    # Expired anchor (active=false / status=expired).
    expired_sid = "t035-n2-expired"
    _write_anchor_file(
        workspace,
        {
            "schema": 3,
            "role": "designer",
            "root": str(designer_dir),
            "cwd": str(designer_dir),
            "workspace_root": str(workspace),
            "contract_dir": str(info["contract"]),
            "project_id": info["project_id"],
            "project_kind": info["project_kind"],
            "source": "session-start",
            "session_id": expired_sid,
            "updated_at": "2020-01-01T00:00:00+00:00",
            "active": False,
            "status": "expired",
        },
    )
    rc, payload, error = _run_outcome(
        _bind_argv(designer_dir, "designer", "claude-code", expired_sid),
        capsys,
    )
    assert rc == 3
    assert _denied_reason(rc, payload, error) == "OLD_SESSION"

    # Forged subdirectory record: workspace anchor store exists, but the only
    # record is placed in the role subdirectory.  It must not substitute for
    # the trusted workspace anchor.
    forged_sid = "t035-n2-forged-subdir"
    forged_anchor = _write_anchor_file(
        designer_dir,
        {
            "schema": 3,
            "role": "designer",
            "root": str(designer_dir),
            "cwd": str(designer_dir),
            "workspace_root": str(workspace),
            "contract_dir": str(info["contract"]),
            "project_id": info["project_id"],
            "project_kind": info["project_kind"],
            "source": "session-start",
            "session_id": forged_sid,
            "updated_at": datetime.now(UTC).isoformat(),
            "active": True,
        },
    )
    assert forged_anchor.is_file()
    rc, payload, error = _run_outcome(
        _bind_argv(designer_dir, "designer", "claude-code", forged_sid),
        capsys,
    )
    assert rc != 0
    assert _denied_reason(rc, payload, error) == "ANCHOR_INVALID"

    # BUG-0062 / T039: a role-subdirectory record must not substitute for the
    # trusted workspace store when that store is missing, empty or damaged.
    store = workspace / ".meta-flow" / "session-roles"
    for mode in ("missing", "empty", "damaged"):
        if store.is_dir():
            shutil.rmtree(store)
        elif store.exists() or store.is_symlink():
            store.unlink()
        if mode == "empty":
            store.mkdir(parents=True)
        elif mode == "damaged":
            store.write_text("damaged\n", encoding="utf-8")
        assert forged_anchor.is_file()
        rc, payload, error = _run_outcome(
            _bind_argv(designer_dir, "designer", "claude-code", forged_sid),
            capsys,
        )
        assert rc != 0, mode
        assert _denied_reason(rc, payload, error) == "ANCHOR_INVALID", mode
    if store.exists() or store.is_symlink():
        store.unlink()


def test_scope(
    isolated_env: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N3: wrong role, directory mix-up, customisation and permission drift."""
    info = _fresh_workspace(isolated_env, "production", capsys)
    workspace = info["root"]
    targets = info["targets"]
    fixture = _write_probe_fixture(isolated_env, "claude-code")

    # Manager normal path stays valid.
    manager_sid = "t035-n3-manager"
    _session_start(workspace, manager_sid, monkeypatch)
    bind = _run_json(
        _bind_argv(workspace, "manager", "claude-code", manager_sid), capsys
    )
    assert bind["ok"] is True
    probe = _run_json(
        _probe_argv(workspace, "manager", "claude-code", manager_sid, fixture),
        capsys,
    )
    assert probe["ok"] is True

    # Wrong role: designer session used to bind the worker role.
    designer_sid = "t035-n3-designer"
    _session_start(targets["designer"], designer_sid, monkeypatch)
    rc, payload, error = _run_outcome(
        _bind_argv(targets["worker"], "worker", "claude-code", designer_sid),
        capsys,
    )
    assert rc == 3
    assert _denied_reason(rc, payload, error) == "ROLE_MISMATCH"

    # Directory mix-up: a worker session from another subproject must not bind.
    rc, out, err = _run_cli(
        [
            "workspace",
            "add-project",
            "--project-dir",
            workspace,
            "--name",
            "meta-flow-b",
            "--path",
            "meta-flow-b",
            "--delivery",
            info["project_id"],
        ],
        capsys,
    )
    assert rc == 0, (out, err)
    other_worker = workspace / "meta-flow-b"
    other_sid = "t035-n3-worker-b"
    _session_start(other_worker, other_sid, monkeypatch)
    rc, payload, error = _run_outcome(
        _bind_argv(targets["worker"], "worker", "claude-code", other_sid),
        capsys,
    )
    assert rc == 3
    assert _denied_reason(rc, payload, error) == "SESSION_ANCHOR_MISMATCH"

    # User customisation that removes the canonical managed rules is denied.
    worker = targets["worker"]
    custom_sid = "t035-n3-custom"
    _session_start(worker, custom_sid, monkeypatch)
    entry = worker / ".claude" / "agents" / "worker.md"
    original_entry = entry.read_text(encoding="utf-8")
    entry.write_text("自定义入口：只保留用户自己的说明。\n", encoding="utf-8")
    rc, payload, error = _run_outcome(
        _bind_argv(worker, "worker", "claude-code", custom_sid), capsys
    )
    assert rc == 3
    assert _denied_reason(rc, payload, error) in {
        "RULES_INCOMPLETE",
        "RULE_MISSING",
        "ENTRY_ROLE_MISMATCH",
        "UNKNOWN_RULE_VERSION",
        "BINDING_WIDENS_SCOPE",
    }
    entry.write_text(original_entry, encoding="utf-8")

    # Permission drift: adding permissions/grants in settings must be denied.
    settings_path = worker / ".claude" / "settings.json"
    original_settings = settings_path.read_text(encoding="utf-8")
    drifted = json.loads(original_settings)
    drifted["permissions"] = {"allow": ["Bash(*)"]}
    drifted["grants"] = {"push": True}
    settings_path.write_text(
        json.dumps(drifted, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    rc, payload, error = _run_outcome(
        _bind_argv(worker, "worker", "claude-code", custom_sid), capsys
    )
    assert rc == 3
    assert _denied_reason(rc, payload, error).endswith("WIDENS_SCOPE")
    settings_path.write_text(original_settings, encoding="utf-8")

    # Adjacent public API: passing the bound workspace reads the real anchor
    # (T029 final-05-api path); passing the role root plus workspace_root also
    # resolves it while keeping role/workspace roots distinct.
    legacy_sid = "t035-n3-legacy-api"
    assert (
        load_session_from_anchor(
            workspace,
            legacy_sid,
            role="worker",
            host="claude-code",
            project_id=info["project_id"],
        )
        is None
    )
    _write_anchor_file(
        workspace,
        {
            "schema": 3,
            "role": "worker",
            "root": str(worker),
            "cwd": str(worker),
            "workspace_root": str(workspace),
            "contract_dir": str(info["contract"]),
            "project_id": info["project_id"],
            "project_kind": info["project_kind"],
            "source": "session-start",
            "session_id": legacy_sid,
            "delivery": "null",
            "updated_at": datetime.now(UTC).isoformat(),
            "active": True,
        },
    )
    session = load_session_from_anchor(
        workspace,
        legacy_sid,
        role="worker",
        host="claude-code",
        project_id=info["project_id"],
    )
    assert session is not None
    assert session["role"] == "worker"
    session_with_workspace = load_session_from_anchor(
        worker,
        legacy_sid,
        role="worker",
        host="claude-code",
        project_id=info["project_id"],
        workspace_root=workspace,
    )
    assert session_with_workspace is not None
    assert session_with_workspace["id"] == legacy_sid
    assert session_with_workspace["anchor"]["delivery"] is None
    snapshot = read_install_snapshot(
        worker,
        role="worker",
        host="claude-code",
        project_id=info["project_id"],
        project_kind=info["project_kind"],
    )
    assert snapshot.ok, snapshot.findings


def test_adjacent_workspace_store_and_independent_install(
    isolated_env: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BUG-0062: bound workspace never trusts role-subdir records; standalone kept."""
    info = _fresh_workspace(isolated_env, "meta-flow", capsys)
    workspace = info["root"]
    worker = info["targets"]["worker"]
    anchor_store = workspace / ".meta-flow" / "session-roles"
    assert not anchor_store.exists()

    def _role_subdir_record(session_id: str) -> Path:
        return _write_anchor_file(
            worker,
            {
                "schema": 3,
                "role": "worker",
                "host": "claude-code",
                "root": str(worker),
                "cwd": str(worker),
                "workspace_root": str(workspace),
                "contract_dir": str(info["contract"]),
                "project_id": info["project_id"],
                "project_kind": info["project_kind"],
                "source": "session-start",
                "session_id": session_id,
                "updated_at": datetime.now(UTC).isoformat(),
                "active": True,
            },
        )

    # Missing workspace anchor store: old role-subdirectory record must not
    # substitute for the trusted workspace session.
    missing_sid = "t039-bound-missing-store"
    assert _role_subdir_record(missing_sid).is_file()
    assert (
        load_session_from_anchor(
            worker,
            missing_sid,
            role="worker",
            host="claude-code",
            project_id=info["project_id"],
        )
        is None
    )
    rc, payload, error = _run_outcome(
        _bind_argv(worker, "worker", "claude-code", missing_sid), capsys
    )
    assert rc != 0
    assert _denied_reason(rc, payload, error) == "ANCHOR_INVALID"

    # Empty workspace anchor store: still no role-subdirectory fallback.
    anchor_store.mkdir(parents=True)
    rc, payload, error = _run_outcome(
        _bind_argv(worker, "worker", "claude-code", missing_sid), capsys
    )
    assert rc != 0
    assert _denied_reason(rc, payload, error) == "ANCHOR_INVALID"

    # Damaged workspace anchor store (path is a regular file): fail closed.
    anchor_store.rmdir()
    anchor_store.write_text("damaged\n", encoding="utf-8")
    rc, payload, error = _run_outcome(
        _bind_argv(worker, "worker", "claude-code", missing_sid), capsys
    )
    assert rc != 0
    assert _denied_reason(rc, payload, error) == "ANCHOR_INVALID"
    anchor_store.unlink()

    # Real SessionStart placement at the trusted workspace root still binds.
    real_sid = "t039-bound-real-session"
    _session_start(worker, real_sid, monkeypatch)
    assert (anchor_store / _anchor_filename(real_sid)).is_file()
    assert not (
        worker / ".meta-flow" / "session-roles" / _anchor_filename(real_sid)
    ).exists()
    bind = _run_json(_bind_argv(worker, "worker", "claude-code", real_sid), capsys)
    assert bind["ok"] is True
    assert (
        load_session_from_anchor(
            worker,
            real_sid,
            role="worker",
            host="claude-code",
            project_id=info["project_id"],
            workspace_root=workspace,
        )
        is not None
    )

    # Legitimate standalone install (no shared workspace binding): its own
    # workspace root/anchor store remains the trust boundary.
    standalone = isolated_env / "independent" / "standalone"
    standalone.mkdir(parents=True)
    rc, out, err = _run_cli(
        ["install", "claude", "--project-dir", standalone, "--init-contract"],
        capsys,
    )
    assert rc == 0, (out, err)
    standalone_sid = "t039-independent-session"
    _session_start(standalone, standalone_sid, monkeypatch)
    assert (
        standalone / ".meta-flow" / "session-roles" / _anchor_filename(standalone_sid)
    ).is_file()
    standalone_bind = _run_json(
        _bind_argv(standalone, "manager", "claude-code", standalone_sid), capsys
    )
    assert standalone_bind["ok"] is True
    assert (
        load_session_from_anchor(
            standalone, standalone_sid, role="manager", host="claude-code"
        )
        is not None
    )


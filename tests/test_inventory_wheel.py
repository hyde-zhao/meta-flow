"""Isolated real-wheel inventory/compare/upgrade-r5 verification (R5-P3-T036).

All scenarios use temporary isolated HOME/META_FLOW_HOME plus virtualenv
directories created from the real wheels:

* ``dist/meta_flow-1.3.8-py3-none-any.whl`` (old real wheel), and
* a candidate wheel built offline from a clean copy of the current tree
  with the T024 packaging helpers (local uv cache, no network, not touching
  the working tree, current install or release metadata).

Public ``mf`` commands are invoked through the installed console scripts.  No
boundary/state/process/probe fixture files are hand-written on positive paths:
workspace state is created by ``mf workspace init``/``mf workspace sync`` and
probe evidence is derived from the actual installed distribution, executable,
hooks and skills.  Network, external services, real host sessions, git commit,
push, release and deployment are never performed.

Security card R5-P3-T036 negative-matrix nodes:
* N1 ``test_evidence`` -- missing capability or forged process evidence denied
* N2 ``test_scope``    -- wrong role or cross-workspace binding denied
* N3 ``test_drift``    -- missing evidence or post-plan drift denied
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from meta_flow import __version__

REPO_ROOT = Path(__file__).resolve().parents[1]
OLD_WHEEL = REPO_ROOT / "dist" / "meta_flow-1.3.8-py3-none-any.whl"
OLD_VERSION = "1.3.8"
CANDIDATE_VERSION = __version__
ROLES = ("manager", "designer", "worker", "maintainer")
CLEAN_ENV_KEYS = (
    "CLAUDE_CODE_SESSION_ID",
    "CODEX_THREAD_ID",
    "CODEX_SESSION_ID",
    "MF_ROLE",
    "MF_ACTOR",
    "MF_INVENTORY_SNAPSHOT_ROOT",
    "PYTHONPATH",
)


# ---------------------------------------------------------------------------
# Isolation helpers
# ---------------------------------------------------------------------------


def _packaging_module():
    spec = importlib.util.spec_from_file_location(
        "t024_packaging_r5", REPO_ROOT / "tests" / "test_packaging_r5.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["t024_packaging_r5"] = module
    spec.loader.exec_module(module)
    return module


def _build_candidate(work: Path) -> Path:
    packaging = _packaging_module()
    copy = packaging.make_clean_copy(work / "candidate-copy")
    outcome = packaging.build_candidate_wheel(
        copy, work / "candidate-dist", CANDIDATE_VERSION, work_home=work / "build-home"
    )
    return outcome.wheel


def _clean_env(env: dict[str, str]) -> dict[str, str]:
    result = dict(env)
    for key in CLEAN_ENV_KEYS:
        result.pop(key, None)
    return result


def _run(
    cmd: list[str],
    *,
    env: dict[str, str],
    cwd: Path | None = None,
    timeout: int = 300,
    input_text: str | None = None,
    umask: int = -1,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        # The historical 1.3.8 baseline was installed with 0644 managed
        # files. Reproduce that baseline only for the old installer.
        umask=umask,
        env=env,
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _cli_json(
    tool: ToolEnvironment,
    env: dict[str, str],
    args: list[str],
    cwd: Path,
) -> tuple[int, Any, str, str]:
    proc = _run([str(tool.mf), *args], env=env, cwd=cwd)
    text = proc.stdout.strip() or proc.stderr.strip()
    payload: Any
    try:
        payload = json.loads(text) if text else None
    except json.JSONDecodeError:
        payload = text
    return proc.returncode, payload, proc.stdout, proc.stderr


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            digest.update(f"L:{rel}:{os.readlink(path)}".encode())
        elif path.is_dir():
            digest.update(f"D:{rel}".encode())
        elif path.is_file():
            digest.update(f"F:{rel}:".encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


def _session_anchor_file(machine: ProjectMachine, session_id: str) -> Path:
    stem = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
    return machine.ws / ".meta-flow" / "session-roles" / f"{stem}.yaml"


def _session_start(
    mf: Path, env: dict[str, str], *, cwd: Path, session_id: str
) -> subprocess.CompletedProcess[str]:
    payload = json.dumps(
        {
            "session_id": session_id,
            "cwd": str(cwd),
            "source": "startup",
            "hook_event_name": "SessionStart",
        }
    )
    return _run(
        [str(mf), "hook", "session-start"],
        env=env,
        cwd=cwd,
        input_text=payload,
    )


@dataclass
class ToolEnvironment:
    wheel: Path
    version: str
    venv: Path
    mf: Path
    env: dict[str, str]


@dataclass
class ProjectMachine:
    tool: ToolEnvironment
    machine: Path
    ws: Path
    contract: Path
    home: Path
    env: dict[str, str]
    project_id: str
    project_kind: str
    roles: dict[str, Path]
    sessions: dict[str, str]
    logs: dict[str, Any] = field(default_factory=dict)


def _prepare_tool(wheel: Path, work: Path, version: str) -> ToolEnvironment:
    install_home = work / "install-home"
    install_home.mkdir(parents=True, exist_ok=True)
    packaging = _packaging_module()
    install = packaging.install_candidate(wheel, work, install_home)
    return ToolEnvironment(
        wheel=wheel,
        version=version,
        venv=Path(install["venv"]),
        mf=Path(install["mf"]),
        env=dict(install["env"]),
    )


def _machine_env(tool: ToolEnvironment, machine: Path) -> dict[str, str]:
    home = machine / "home"
    home.mkdir(parents=True, exist_ok=True)
    env = _clean_env(tool.env)
    env["HOME"] = str(home)
    env["META_FLOW_HOME"] = str(home / ".meta-flow")
    return env


def _make_project_machine(
    tool: ToolEnvironment,
    root: Path,
    *,
    name: str,
    roadmap: str,
    phase: str,
    version: str,
    sub_name: str,
    sub_path: str,
) -> ProjectMachine:
    machine = root / "machine"
    if machine.exists():
        raise AssertionError(f"machine directory already exists: {machine}")
    machine.mkdir(parents=True)
    env = _machine_env(tool, machine)
    ws = machine / "workspace"
    ws.mkdir(parents=True)
    logs: dict[str, Any] = {}

    def step(label: str, args: list[str]) -> None:
        proc = _run([str(tool.mf), *args], env=env, cwd=ws,
                    umask=0o022 if tool.version == OLD_VERSION else -1)
        logs[label] = (proc.returncode, proc.stdout, proc.stderr)
        assert proc.returncode == 0, (
            f"{label} failed: rc={proc.returncode} stderr={proc.stderr}"
        )

    step("install_manager", ["install", "claude", "--project-dir", str(ws)])
    step(
        "workspace_init",
        [
            "workspace",
            "init",
            "--project-dir",
            str(ws),
            "--name",
            name,
            "--roadmap",
            roadmap,
            "--phase",
            phase,
            "--version",
            version,
        ],
    )
    project_id = name
    contract = ws / f"{project_id}-contract"
    assert contract.is_dir(), f"contract dir not created: {contract}"
    step(
        "install_designer",
        [
            "install",
            "designer",
            "--project-dir",
            str(contract),
            "--workspace-root",
            str(ws),
        ],
    )
    step(
        "add_project",
        [
            "workspace",
            "add-project",
            "--project-dir",
            str(ws),
            "--name",
            sub_name,
            "--path",
            sub_path,
        ],
    )
    maintainer = ws / ".meta-flow" / "maintainer"
    step(
        "install_maintainer",
        [
            "install",
            "claude",
            "--agent",
            "maintainer",
            "--project-dir",
            str(maintainer),
            "--workspace-root",
            str(ws),
            "--contract-dir",
            str(contract),
        ],
    )
    step(
        "install_codex",
        ["install", "codex", "--project-dir", str(ws), "--workspace"],
    )
    roles = {
        "manager": ws,
        "designer": contract,
        "worker": ws / sub_path,
        "maintainer": maintainer,
    }
    sessions = {
        role: f"sess-{project_id}-{role}"
        for role in ROLES
    }
    for role, session_id in sessions.items():
        proc = _session_start(tool.mf, env, cwd=roles[role], session_id=session_id)
        logs[f"session_{role}"] = (proc.returncode, proc.stdout, proc.stderr)
        assert proc.returncode == 0, proc.stderr
        stem = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
        assert (
            ws / ".meta-flow" / "session-roles" / f"{stem}.yaml"
        ).is_file()
    return ProjectMachine(
        tool=tool,
        machine=machine,
        ws=ws,
        contract=contract,
        home=machine / "home",
        env=env,
        project_id=project_id,
        project_kind="meta-flow" if project_id == "meta-flow" else "production",
        roles=roles,
        sessions=sessions,
        logs=logs,
    )


def _stage_machine_artifacts(
    machine: ProjectMachine, tool: ToolEnvironment, version: str
) -> None:
    dist_infos = [
        path
        for path in tool.venv.glob(
            f"lib/python*/site-packages/meta_flow-{version}.dist-info"
        )
        if path.is_dir()
    ]
    if len(dist_infos) != 1:
        raise AssertionError(f"expected one dist-info for {version}: {dist_infos}")
    target = machine.machine / "dist" / dist_infos[0].name
    if target.exists():
        shutil.rmtree(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(dist_infos[0], target)
    assert (target / "RECORD").is_file()
    bin_dir = machine.machine / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(tool.mf, bin_dir / "mf")
    os.chmod(bin_dir / "mf", 0o755)


def _replace_machine_artifacts(
    machine: ProjectMachine, tool: ToolEnvironment, version: str
) -> None:
    shutil.rmtree(machine.machine / "dist", ignore_errors=True)
    _stage_machine_artifacts(machine, tool, version)


@pytest.fixture(scope="module")
def support_matrix_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    from meta_flow.inventory.fixtures import support_matrix

    root = tmp_path_factory.mktemp("support-matrix")
    path = root / "support-matrix.json"
    path.write_text(
        json.dumps(support_matrix(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return path


@pytest.fixture(scope="module")
def candidate_tool(tmp_path_factory: pytest.TempPathFactory) -> ToolEnvironment:
    work = tmp_path_factory.mktemp("candidate-build")
    wheel = _build_candidate(work)
    env_work = tmp_path_factory.mktemp("candidate-tool")
    return _prepare_tool(wheel, env_work, CANDIDATE_VERSION)


@pytest.fixture(scope="module")
def old_tool(tmp_path_factory: pytest.TempPathFactory) -> ToolEnvironment:
    assert OLD_WHEEL.is_file(), f"missing old wheel: {OLD_WHEEL}"
    work = tmp_path_factory.mktemp("old-tool")
    return _prepare_tool(OLD_WHEEL, work, OLD_VERSION)


def _new_machine(
    tool: ToolEnvironment, root: Path, *, name: str, roadmap: str, phase: str, version: str, sub_name: str, sub_path: str
) -> ProjectMachine:
    machine = _make_project_machine(
        tool,
        root,
        name=name,
        roadmap=roadmap,
        phase=phase,
        version=version,
        sub_name=sub_name,
        sub_path=sub_path,
    )
    _stage_machine_artifacts(machine, tool, tool.version)
    return machine


def _minimal_manager_machine(
    tool: ToolEnvironment,
    root: Path,
    *,
    name: str = "meta-flow",
    install_designer: bool = False,
) -> ProjectMachine:
    """Real manager (and optional designer) install without extra roles."""
    machine_root = root / "machine"
    machine_root.mkdir(parents=True)
    env = _machine_env(tool, machine_root)
    ws = machine_root / "workspace"
    ws.mkdir(parents=True)
    steps = [
        ["install", "claude", "--project-dir", str(ws)],
        [
            "workspace",
            "init",
            "--project-dir",
            str(ws),
            "--name",
            name,
            "--roadmap",
            "R5",
            "--phase",
            "P3",
            "--version",
            "1.5.0",
        ],
    ]
    if install_designer:
        steps.append(
            [
                "install",
                "designer",
                "--project-dir",
                str(ws / f"{name}-contract"),
                "--workspace-root",
                str(ws),
            ]
        )
    for args in steps:
        proc = _run([str(tool.mf), *args], env=env, cwd=ws,
                    umask=0o022 if tool.version == OLD_VERSION else -1)
        assert proc.returncode == 0, f"{args} failed: rc={proc.returncode} stderr={proc.stderr}"
    contract = ws / f"{name}-contract"
    machine = ProjectMachine(
        tool=tool,
        machine=machine_root,
        ws=ws,
        contract=contract,
        home=machine_root / "home",
        env=env,
        project_id=name,
        project_kind="meta-flow",
        roles={"manager": ws},
        sessions={},
    )
    _stage_machine_artifacts(machine, tool, tool.version)
    manager_session = f"sess-{name}-manager"
    proc = _session_start(tool.mf, env, cwd=ws, session_id=manager_session)
    assert proc.returncode == 0, proc.stderr
    machine.sessions["manager"] = manager_session
    if install_designer:
        designer_session = f"sess-{name}-designer"
        proc = _session_start(
            tool.mf, env, cwd=contract, session_id=designer_session
        )
        assert proc.returncode == 0, proc.stderr
        machine.sessions["designer"] = designer_session
        machine.roles["designer"] = contract
    return machine


def _strip_role_host_entries(role_dir: Path) -> None:
    for relative in ("CLAUDE.md", "AGENTS.md", "AGENTS.override.md", ".claude", ".codex"):
        path = role_dir / relative
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.is_dir():
            shutil.rmtree(path)


@pytest.fixture(scope="module")
def new_meta(candidate_tool: ToolEnvironment, tmp_path_factory: pytest.TempPathFactory) -> ProjectMachine:
    return _new_machine(
        candidate_tool,
        tmp_path_factory.mktemp("new-meta"),
        name="meta-flow",
        roadmap="R5",
        phase="P3",
        version="1.5.0",
        sub_name="meta-flow",
        sub_path="meta-flow",
    )


@pytest.fixture(scope="module")
def new_prod(candidate_tool: ToolEnvironment, tmp_path_factory: pytest.TempPathFactory) -> ProjectMachine:
    return _new_machine(
        candidate_tool,
        tmp_path_factory.mktemp("new-prod"),
        name="r5-sample-prod",
        roadmap="R1",
        phase="P1",
        version="1.0.0",
        sub_name="app",
        sub_path="app",
    )


@pytest.fixture(scope="module")
def old_meta(old_tool: ToolEnvironment, tmp_path_factory: pytest.TempPathFactory) -> ProjectMachine:
    return _new_machine(
        old_tool,
        tmp_path_factory.mktemp("old-meta"),
        name="meta-flow",
        roadmap="R5",
        phase="P3",
        version="1.5.0",
        sub_name="meta-flow",
        sub_path="meta-flow",
    )


@pytest.fixture(scope="module")
def old_prod(old_tool: ToolEnvironment, tmp_path_factory: pytest.TempPathFactory) -> ProjectMachine:
    return _new_machine(
        old_tool,
        tmp_path_factory.mktemp("old-prod"),
        name="r5-sample-prod",
        roadmap="R1",
        phase="P1",
        version="1.0.0",
        sub_name="app",
        sub_path="app",
    )


def _tool_machine_env(tool: ToolEnvironment, machine: ProjectMachine) -> dict[str, str]:
    env = _clean_env(tool.env)
    env["HOME"] = str(machine.home)
    env["META_FLOW_HOME"] = str(machine.home / ".meta-flow")
    return env


def _candidate_manifest_file(
    tool: ToolEnvironment,
    tmp_path: Path,
    project_id: str,
    project_kind: str,
    *,
    tag: str = "candidate",
) -> tuple[Path, dict[str, Any]]:
    env = _clean_env(tool.env)
    rc, payload, _out, err = _cli_json(
        tool,
        env,
        [
            "inventory",
            "candidate",
            "--version",
            CANDIDATE_VERSION,
            "--project-id",
            project_id,
            "--project-kind",
            project_kind,
        ],
        cwd=tmp_path,
    )
    assert rc == 0, f"inventory candidate failed: {err}"
    assert isinstance(payload, dict) and payload.get("ok") is True
    candidate = payload["candidate"]
    path = tmp_path / f"{tag}-{project_id}-{project_kind}.json"
    path.write_text(json.dumps(candidate, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path, candidate


def _inspect_public(
    tool: ToolEnvironment,
    machine: ProjectMachine,
    tmp_path: Path,
    *,
    role: str = "manager",
    session_id: str | None = None,
    scope: str | None = None,
    project_binding: str | None = None,
    now: str,
    run: str,
    evidence_root: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any], Path]:
    root = evidence_root or (tmp_path / "evidence")
    args = [
        "inventory",
        "inspect",
        "--snapshot-root",
        str(machine.machine),
        "--machine-alias",
        "machine-test",
        "--project-binding",
        project_binding or machine.project_id,
        "--scope",
        scope or f"role:{role}",
        "--workspace-rel",
        "workspace",
        "--global-templates-rel",
        "home/.meta-flow/templates",
        "--now",
        now,
        "--evidence-root",
        str(root),
        "--run",
        run,
    ]
    if session_id is not False:
        args.extend(
            ["--session-id", session_id if session_id is not None else machine.sessions[role]]
        )
    rc, payload, _out, err = _cli_json(
        tool, _tool_machine_env(tool, machine), args, cwd=machine.ws
    )
    assert rc == 0, f"inventory inspect failed: {err}"
    assert isinstance(payload, dict) and payload.get("ok") is True, payload
    report = payload["report"]
    return payload, report, Path(report["evidence"]["json"])


def _compare_public(
    tool: ToolEnvironment,
    machine: ProjectMachine,
    tmp_path: Path,
    *,
    observations: Path,
    candidate: Path,
    matrix: Path,
    run: str,
    evidence_root: Path | None = None,
) -> dict[str, Any]:
    root = evidence_root or (tmp_path / "evidence")
    rc, payload, _out, err = _cli_json(
        tool,
        _tool_machine_env(tool, machine),
        [
            "inventory",
            "compare",
            "--observations",
            str(observations),
            "--candidate",
            str(candidate),
            "--matrix",
            str(matrix),
            "--evidence-root",
            str(root),
            "--run",
            run,
        ],
        cwd=machine.ws,
    )
    assert rc == 0, f"inventory compare failed: {err}"
    assert isinstance(payload, dict) and payload.get("ok") is True, payload
    return payload["compare"]


def _plan_public(
    tool: ToolEnvironment,
    machine: ProjectMachine,
    tmp_path: Path,
    *,
    role: str = "manager",
    state_dir: Path,
    now: str,
    session_id: str | None = None,
    scope: str | None = None,
    project_binding: str | None = None,
    machine_alias: str = "machine-test",
) -> tuple[int, Any, str]:
    args = [
        "upgrade-r5",
        "plan",
        "--project-dir",
        str(machine.ws),
        "--state-dir",
        str(state_dir),
        "--snapshot-root",
        str(machine.machine),
        "--machine-alias",
        machine_alias,
        "--project-binding",
        project_binding or machine.project_id,
        "--scope",
        scope or f"role:{role}",
        "--workspace-rel",
        "workspace",
        "--global-templates-rel",
        "home/.meta-flow/templates",
        "--now",
        now,
        "--max-age-seconds",
        "86400",
        "--session-id",
        session_id if session_id is not None else machine.sessions[role],
    ]
    rc, payload, _out, err = _cli_json(
        tool, _tool_machine_env(tool, machine), args, cwd=machine.ws
    )
    return rc, payload, err


def _apply_public(
    tool: ToolEnvironment,
    machine: ProjectMachine,
    *,
    plan_file: Path,
    state_dir: Path,
    session_id: str,
) -> tuple[int, Any, str]:
    rc, payload, _out, err = _cli_json(
        tool,
        _tool_machine_env(tool, machine),
        [
            "upgrade-r5",
            "apply",
            "--plan",
            str(plan_file),
            "--project-dir",
            str(machine.ws),
            "--state-dir",
            str(state_dir),
            "--actor-project-id",
            machine.project_id,
            "--actor-project-kind",
            machine.project_kind,
            "--session-id",
            session_id,
        ],
        cwd=machine.ws,
    )
    return rc, payload, err


def _conclusion(compare: dict[str, Any], role: str) -> dict[str, Any]:
    matches = [item for item in compare.get("conclusions", []) if item.get("role") == role]
    assert len(matches) == 1, f"expected one conclusion for role {role}, got {matches}"
    return matches[0]


def _basis_codes(conclusion: dict[str, Any]) -> set[str]:
    return {
        str(item.get("code"))
        for item in conclusion.get("basis", [])
        if isinstance(item, dict)
    }


def _plan_directory(plan: dict[str, Any], role: str) -> dict[str, Any]:
    matches = [
        item
        for item in (plan.get("directories") or {}).values()
        if isinstance(item, dict) and item.get("role") == role
    ]
    assert len(matches) == 1, f"expected one plan directory for role {role}, got {matches}"
    return matches[0]


def _finding_codes(report: dict[str, Any]) -> set[str]:
    return {str(item.get("code")) for item in report.get("findings", []) if isinstance(item, dict)}


def _write_json(path: Path, payload: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# N1 / A1: real evidence from installed artifacts; forged evidence denied
# ---------------------------------------------------------------------------


def test_evidence(
    new_meta: ProjectMachine,
    old_meta: ProjectMachine,
    candidate_tool: ToolEnvironment,
    support_matrix_path: Path,
    tmp_path: Path,
) -> None:
    now = _now()
    candidate_meta, _ = _candidate_manifest_file(
        candidate_tool, tmp_path, "meta-flow", "meta-flow", tag="evidence"
    )

    # Positive: real candidate wheel stepwise install (no test probe files).
    assert not (new_meta.machine / "cli_probe.json").exists()
    assert not (new_meta.machine / "probe.json").exists()
    assert (new_meta.ws / ".meta-flow" / "boundary.json").is_file()
    assert (new_meta.ws / ".meta-flow" / "state" / "snapshot.json").is_file()
    assert (new_meta.ws / ".meta-flow" / "process").is_dir()

    _payload, report, evidence = _inspect_public(
        candidate_tool,
        new_meta,
        tmp_path,
        role="manager",
        now=now,
        run="evidence-new-manager",
    )
    assert report["command"]["running_version"] == CANDIDATE_VERSION
    assert report["command"]["running_version_source"] == "install_artifacts"
    assert report["command"]["matches_package"] is True
    assert report["package"]["dist_info"] == f"dist/meta_flow-{CANDIDATE_VERSION}.dist-info"
    assert report["capabilities"]["capability_source"] == "install_artifacts"
    assert report["capabilities"]["session_start_hook"] is True
    assert report["capabilities"]["skills"] is True
    manager = report["directories"][0]
    assert manager["role"] == "manager"
    assert manager["anchor"]["status"] == "fresh"
    assert manager["anchor"]["fresh"] is True
    assert manager["boundary"]["effective_snapshot"]["present"] is True
    assert manager["boundary"]["effective_snapshot"]["format_version"] == 2
    assert manager["boundary"]["local_process_area"]["accessible"] is True
    assert manager["boundary"]["text_baseline"]["readable"] is True
    assert manager["boundary"]["text_baseline"]["root"] == "workspace/meta-flow-contract"
    assert not (
        _finding_codes(report)
        & {
            "binding_mismatch",
            "anchor_stale",
            "anchor_mismatch",
            "anchor_old_path",
            "identity_conflict",
            "identity_incomplete",
            "identity_invalid",
            "install_schema_unknown",
            "read_only_violation",
        }
    )
    compare = _compare_public(
        candidate_tool,
        new_meta,
        tmp_path,
        observations=evidence,
        candidate=candidate_meta,
        matrix=support_matrix_path,
        run="evidence-new-compare",
    )
    conclusion = _conclusion(compare, "manager")
    assert conclusion["conclusion"] == "satisfied", json.dumps(conclusion, ensure_ascii=False)
    assert compare["summary"]["unknown"] == 0
    assert compare["summary"]["conflict"] == 0

    # Positive: real old 1.3.8 wheel install derives evidence from its actual
    # installed artifacts (no test probe) and reports migration (not unknown).
    assert not (old_meta.machine / "cli_probe.json").exists()
    _payload, old_report, old_evidence = _inspect_public(
        candidate_tool,
        old_meta,
        tmp_path,
        role="manager",
        now=now,
        run="evidence-old-manager",
    )
    assert old_report["command"]["running_version"] == OLD_VERSION
    assert old_report["command"]["running_version_source"] == "install_artifacts"
    assert old_report["command"]["matches_package"] is True
    assert old_report["package"]["dist_info"] == "dist/meta_flow-1.3.8.dist-info"
    assert old_report["capabilities"]["capability_source"] == "install_artifacts"
    assert old_report["capabilities"]["session_start_hook"] is True
    assert old_report["capabilities"]["skills"] is True
    old_manager = old_report["directories"][0]
    assert old_manager["role"] == "manager"
    assert old_manager["anchor"]["status"] == "fresh"
    assert old_manager["boundary"]["local_process_area"]["accessible"] is None
    assert old_manager["boundary"]["effective_snapshot"]["present"] is False
    assert old_manager["boundary"]["text_baseline"]["readable"] is True
    old_compare = _compare_public(
        candidate_tool,
        old_meta,
        tmp_path,
        observations=old_evidence,
        candidate=candidate_meta,
        matrix=support_matrix_path,
        run="evidence-old-compare",
    )
    old_conclusion = _conclusion(old_compare, "manager")
    assert old_conclusion["conclusion"] == "migration_required"
    assert "state_missing" in _basis_codes(old_conclusion)
    assert not (
        _basis_codes(old_conclusion)
        & {
            "load_evidence_missing",
            "capability_unproven",
            "local_process_area_unavailable",
            "binding_mismatch",
            "anchor_mismatch",
            "anchor_old_path",
            "anchor_stale",
        }
    )

    # Negative N1: forged test probe cannot override actual host capabilities,
    # and a missing executable with forged probe still fails closed.
    bad = _make_project_machine(
        candidate_tool,
        tmp_path / "bad-evidence",
        name="meta-flow",
        roadmap="R5",
        phase="P3",
        version="1.5.0",
        sub_name="meta-flow",
        sub_path="meta-flow",
    )
    _stage_machine_artifacts(bad, candidate_tool, CANDIDATE_VERSION)
    bad_now = _now()
    for role, role_dir in bad.roles.items():
        settings = role_dir / ".claude" / "settings.json"
        if settings.is_file():
            settings.write_text(
                json.dumps({"agent": role, "hooks": {}}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        hooks = role_dir / ".codex" / "hooks.json"
        if hooks.is_file():
            hooks.write_text(
                json.dumps({"hooks": {}}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
    forged_probe = {
        "inventory_command": False,
        "running_version": "9.9.9",
        "version_output": "meta-flow 9.9.9",
        "capabilities": {"session_start_hook": True, "skills": True},
    }
    (bad.machine / "cli_probe.json").write_text(
        json.dumps(forged_probe, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    _payload, bad_report, bad_evidence = _inspect_public(
        candidate_tool,
        bad,
        tmp_path,
        role="manager",
        now=bad_now,
        run="evidence-bad-capability",
    )
    assert bad_report["command"]["running_version"] == CANDIDATE_VERSION
    assert bad_report["command"]["running_version_source"] == "install_artifacts"
    assert bad_report["capabilities"]["session_start_hook"] is False
    bad_compare = _compare_public(
        candidate_tool,
        bad,
        tmp_path,
        observations=bad_evidence,
        candidate=candidate_meta,
        matrix=support_matrix_path,
        run="evidence-bad-capability-compare",
    )
    bad_conclusion = _conclusion(bad_compare, "manager")
    assert bad_conclusion["conclusion"] == "unknown"
    assert "capability_not_satisfied" in _basis_codes(bad_conclusion)

    (bad.machine / "bin" / "mf").unlink()
    (bad.machine / "cli_probe.json").write_text(
        json.dumps(
            {
                "inventory_command": True,
                "running_version": CANDIDATE_VERSION,
                "capabilities": {"session_start_hook": True, "skills": True},
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    _payload, no_bin_report, no_bin_evidence = _inspect_public(
        candidate_tool,
        bad,
        tmp_path,
        role="manager",
        now=bad_now,
        run="evidence-bad-executable",
    )
    assert no_bin_report["command"]["running_version"] is None
    assert no_bin_report["command"]["running_version_source"] == "unproven"
    assert no_bin_report["capabilities"]["capability_source"] == "unavailable"
    assert no_bin_report["capabilities"].get("session_start_hook") is not True
    no_bin_compare = _compare_public(
        candidate_tool,
        bad,
        tmp_path,
        observations=no_bin_evidence,
        candidate=candidate_meta,
        matrix=support_matrix_path,
        run="evidence-bad-executable-compare",
    )
    no_bin_conclusion = _conclusion(no_bin_compare, "manager")
    assert no_bin_conclusion["conclusion"] == "unknown"
    assert "load_evidence_missing" in _basis_codes(no_bin_conclusion)
    assert "capability_unproven" in _basis_codes(no_bin_conclusion)


# ---------------------------------------------------------------------------
# N2 / A2: role scope, trusted session, workspace and legacy maintainer path
# ---------------------------------------------------------------------------


def test_scope(
    new_meta: ProjectMachine,
    old_meta: ProjectMachine,
    new_prod: ProjectMachine,
    candidate_tool: ToolEnvironment,
    support_matrix_path: Path,
    tmp_path: Path,
) -> None:
    now = _now()
    candidate_meta, _ = _candidate_manifest_file(
        candidate_tool, tmp_path, "meta-flow", "meta-flow", tag="scope"
    )

    # Positive: every role verifies with its own scope and own session.
    for role in ROLES:
        _payload, report, _evidence = _inspect_public(
            candidate_tool,
            new_meta,
            tmp_path,
            role=role,
            now=now,
            run=f"scope-new-{role}",
        )
        assert len(report["directories"]) == 1
        directory = report["directories"][0]
        assert directory["role"] == role
        assert directory["anchor"]["status"] == "fresh"
        assert directory["anchor"]["fresh"] is True
        assert directory["anchor"]["root_bound"] is True
        assert not (
            _finding_codes(report)
            & {"anchor_mismatch", "anchor_old_path", "anchor_stale", "binding_mismatch"}
        )

    # Positive: old 1.3.8 maintainer anchor rooted at the workspace is valid
    # for maintainer scope + matching session (no old-path conflict).
    _payload, old_report, old_evidence = _inspect_public(
        candidate_tool,
        old_meta,
        tmp_path,
        role="maintainer",
        now=now,
        run="scope-old-maintainer",
    )
    old_directory = old_report["directories"][0]
    assert old_directory["role"] == "maintainer"
    assert old_directory["anchor"]["status"] == "fresh"
    assert old_directory["anchor"]["fresh"] is True
    assert old_directory["anchor"]["root_bound"] is True
    assert "anchor_old_path" not in old_directory["anchor"]["reasons"]
    assert "anchor_old_path" not in _finding_codes(old_report)
    old_compare = _compare_public(
        candidate_tool,
        old_meta,
        tmp_path,
        observations=old_evidence,
        candidate=candidate_meta,
        matrix=support_matrix_path,
        run="scope-old-maintainer-compare",
    )
    old_conclusion = _conclusion(old_compare, "maintainer")
    assert old_conclusion["conclusion"] == "migration_required"
    assert not (
        _basis_codes(old_conclusion)
        & {
            "anchor_mismatch",
            "anchor_old_path",
            "anchor_stale",
            "binding_mismatch",
        }
    )

    # Project scope with the manager's session: manager is the target role;
    # the other roles are explicitly unselected (not mismatched/conflict).
    _payload, project_report, project_evidence = _inspect_public(
        candidate_tool,
        new_meta,
        tmp_path,
        role="manager",
        scope="project",
        now=now,
        run="scope-new-project",
    )
    by_role = {item["role"]: item for item in project_report["directories"]}
    assert set(by_role) == set(ROLES)
    assert by_role["manager"]["anchor"]["status"] == "fresh"
    for role in ("designer", "worker", "maintainer"):
        assert by_role[role]["anchor"]["status"] == "unselected"
        assert by_role[role]["anchor"]["fresh"] is not True
        assert "anchor_role_not_selected" in by_role[role]["anchor"]["reasons"]
    assert not (_finding_codes(project_report) & {"anchor_mismatch", "anchor_old_path"})
    project_compare = _compare_public(
        candidate_tool,
        new_meta,
        tmp_path,
        observations=project_evidence,
        candidate=candidate_meta,
        matrix=support_matrix_path,
        run="scope-new-project-compare",
    )
    assert project_compare["summary"]["conflict"] == 0
    assert _conclusion(project_compare, "manager")["conclusion"] == "satisfied"
    for role in ("designer", "worker", "maintainer"):
        conclusion = _conclusion(project_compare, role)
        assert conclusion["conclusion"] == "unknown"
        assert "anchor_not_selected" in _basis_codes(conclusion)

    # Negative: borrowing another role's session is rejected (wrong binding).
    _payload, wrong_report, wrong_evidence = _inspect_public(
        candidate_tool,
        new_meta,
        tmp_path,
        role="worker",
        session_id=new_meta.sessions["manager"],
        now=now,
        run="scope-wrong-role-session",
    )
    wrong_directory = wrong_report["directories"][0]
    assert wrong_directory["anchor"]["status"] == "mismatch"
    assert wrong_directory["anchor"]["fresh"] is not True
    assert "anchor_session_other_role" in wrong_directory["anchor"]["reasons"]
    wrong_compare = _compare_public(
        candidate_tool,
        new_meta,
        tmp_path,
        observations=wrong_evidence,
        candidate=candidate_meta,
        matrix=support_matrix_path,
        run="scope-wrong-role-session-compare",
    )
    wrong_conclusion = _conclusion(wrong_compare, "worker")
    assert wrong_conclusion["conclusion"] == "conflict"
    assert "anchor_mismatch" in _basis_codes(wrong_conclusion)
    rc, wrong_plan, err = _plan_public(
        candidate_tool,
        new_meta,
        tmp_path,
        role="worker",
        session_id=new_meta.sessions["manager"],
        state_dir=tmp_path / "state-wrong-role-session",
        now=now,
    )
    assert rc == 0, err
    assert isinstance(wrong_plan, dict)
    wrong_plan_dir = _plan_directory(wrong_plan, "worker")
    wrong_blockers = {item.get("code") for item in wrong_plan_dir["blockers"]}
    assert {"INVENTORY_CONFLICT", "BINDING_MISMATCH"} & wrong_blockers
    assert wrong_plan_dir["operations"] == []

    # Negative: old maintainer session cannot be borrowed for manager scope.
    _payload, old_wrong_report, old_wrong_evidence = _inspect_public(
        candidate_tool,
        old_meta,
        tmp_path,
        role="manager",
        session_id=old_meta.sessions["maintainer"],
        now=now,
        run="scope-old-maintainer-session-for-manager",
    )
    old_wrong_directory = old_wrong_report["directories"][0]
    assert old_wrong_directory["anchor"]["status"] == "mismatch"
    assert "anchor_session_other_role" in old_wrong_directory["anchor"]["reasons"]
    old_wrong_compare = _compare_public(
        candidate_tool,
        old_meta,
        tmp_path,
        observations=old_wrong_evidence,
        candidate=candidate_meta,
        matrix=support_matrix_path,
        run="scope-old-maintainer-session-for-manager-compare",
    )
    assert _conclusion(old_wrong_compare, "manager")["conclusion"] == "conflict"

    # Negative: an anchor copied from another workspace is rejected.
    scoped = _make_project_machine(
        candidate_tool,
        tmp_path / "scope-cross-workspace",
        name="meta-flow",
        roadmap="R5",
        phase="P3",
        version="1.5.0",
        sub_name="meta-flow",
        sub_path="meta-flow",
    )
    _stage_machine_artifacts(scoped, candidate_tool, CANDIDATE_VERSION)
    scoped_now = _now()
    foreign_session = new_prod.sessions["manager"]
    foreign_source = _session_anchor_file(new_prod, foreign_session)
    foreign_target = _session_anchor_file(scoped, foreign_session)
    foreign_target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(foreign_source, foreign_target)
    _payload, cross_report, cross_evidence = _inspect_public(
        candidate_tool,
        scoped,
        tmp_path,
        role="manager",
        session_id=foreign_session,
        now=scoped_now,
        run="scope-cross-workspace",
    )
    cross_directory = cross_report["directories"][0]
    assert cross_directory["anchor"]["status"] == "mismatch"
    assert cross_directory["anchor"]["fresh"] is not True
    assert any(
        reason
        in {
            "anchor_workspace_outside_snapshot",
            "anchor_root_outside_snapshot",
            "anchor_project_mismatch",
        }
        for reason in cross_directory["anchor"]["reasons"]
    )
    cross_compare = _compare_public(
        candidate_tool,
        scoped,
        tmp_path,
        observations=cross_evidence,
        candidate=candidate_meta,
        matrix=support_matrix_path,
        run="scope-cross-workspace-compare",
    )
    cross_conclusion = _conclusion(cross_compare, "manager")
    assert cross_conclusion["conclusion"] == "conflict"
    assert "anchor_mismatch" in _basis_codes(cross_conclusion)
    rc, cross_plan, err = _plan_public(
        candidate_tool,
        scoped,
        tmp_path,
        role="manager",
        session_id=foreign_session,
        state_dir=tmp_path / "state-cross-workspace",
        now=scoped_now,
    )
    assert rc == 0, err
    assert isinstance(cross_plan, dict)
    cross_plan_dir = _plan_directory(cross_plan, "manager")
    assert cross_plan_dir["operations"] == []
    assert {
        item.get("code") for item in cross_plan_dir["blockers"]
    } & {"INVENTORY_CONFLICT", "BINDING_MISMATCH"}


# ---------------------------------------------------------------------------
# T039 F1 regressions: contract skeleton vs incomplete managed install
# ---------------------------------------------------------------------------


def test_contract_skeleton_not_installed_designer(
    candidate_tool: ToolEnvironment,
    support_matrix_path: Path,
    tmp_path: Path,
) -> None:
    machine = _minimal_manager_machine(candidate_tool, tmp_path / "skeleton")
    assert (machine.contract / ".meta-flow" / "role.yaml").is_file()
    assert not (machine.contract / ".meta-flow" / "install.yaml").exists()
    assert not (machine.contract / ".meta-flow" / "install.json").exists()
    assert not any(
        (machine.contract / marker).exists()
        for marker in ("CLAUDE.md", "AGENTS.md", ".claude", ".codex")
    )
    now = _now()
    candidate_meta, _ = _candidate_manifest_file(
        candidate_tool, tmp_path, "meta-flow", "meta-flow", tag="skeleton"
    )

    _payload, report, evidence = _inspect_public(
        candidate_tool,
        machine,
        tmp_path,
        role="manager",
        scope="project",
        now=now,
        run="skeleton-project",
    )
    assert [item["role"] for item in report["directories"]] == ["manager"]
    assert report["directories"][0]["relative_path"] == "."

    compare = _compare_public(
        candidate_tool,
        machine,
        tmp_path,
        observations=evidence,
        candidate=candidate_meta,
        matrix=support_matrix_path,
        run="skeleton-project-compare",
    )
    manager_conclusion = _conclusion(compare, "manager")
    assert manager_conclusion["conclusion"] == "satisfied"
    assert all(item["role"] != "designer" for item in compare["conclusions"])

    rc, plan, err = _plan_public(
        candidate_tool,
        machine,
        tmp_path,
        role="manager",
        scope="project",
        state_dir=tmp_path / "skeleton-state",
        now=now,
    )
    assert rc == 0, err
    assert isinstance(plan, dict)
    plan_roles = [item.get("role") for item in plan.get("directories", {}).values()]
    assert plan_roles == ["manager"]
    manager_plan = _plan_directory(plan, "manager")
    assert manager_plan["blockers"] == []
    assert manager_plan["conflicts"] == []
    assert manager_plan["operations"] == []


def test_incomplete_managed_install_still_rejected(
    candidate_tool: ToolEnvironment,
    support_matrix_path: Path,
    tmp_path: Path,
) -> None:
    machine = _minimal_manager_machine(
        candidate_tool, tmp_path / "incomplete", install_designer=True
    )
    assert (machine.contract / ".meta-flow" / "install.yaml").is_file()
    _strip_role_host_entries(machine.contract)
    assert not (machine.contract / "CLAUDE.md").exists()
    assert not (machine.contract / "AGENTS.md").exists()
    assert not (machine.contract / ".claude").exists()
    assert not (machine.contract / ".codex").exists()
    now = _now()
    candidate_meta, _ = _candidate_manifest_file(
        candidate_tool, tmp_path, "meta-flow", "meta-flow", tag="incomplete"
    )

    _payload, report, _evidence = _inspect_public(
        candidate_tool,
        machine,
        tmp_path,
        role="designer",
        now=now,
        run="incomplete-designer",
    )
    assert [item["role"] for item in report["directories"]] == ["designer"]
    directory = report["directories"][0]
    assert directory["relative_path"] == "meta-flow-contract"
    assert directory["hosts_installed"] == []
    assert directory["entries"] == []

    rc, plan, err = _plan_public(
        candidate_tool,
        machine,
        tmp_path,
        role="designer",
        state_dir=tmp_path / "incomplete-state",
        now=now,
    )
    assert rc == 0, err
    assert isinstance(plan, dict)
    designer_plan = _plan_directory(plan, "designer")
    assert designer_plan["operations"] == []
    assert designer_plan["blockers"]
    assert "BINDING_MISMATCH" in {
        item.get("code") for item in designer_plan["blockers"]
    }

    # A partially populated host entry is still an incomplete managed install:
    # required entries missing must be rejected by compare and plan, not skipped.
    (machine.contract / ".claude").mkdir()
    now_host = _now()
    _payload, host_report, host_evidence = _inspect_public(
        candidate_tool,
        machine,
        tmp_path,
        role="designer",
        now=now_host,
        run="incomplete-designer-host",
    )
    host_directory = host_report["directories"][0]
    assert host_directory["hosts_installed"] == ["claude-code"]
    assert host_directory["entries"]
    assert all(not entry["present"] for entry in host_directory["entries"])
    host_compare = _compare_public(
        candidate_tool,
        machine,
        tmp_path,
        observations=host_evidence,
        candidate=candidate_meta,
        matrix=support_matrix_path,
        run="incomplete-designer-host-compare",
    )
    host_conclusion = _conclusion(host_compare, "designer")
    assert host_conclusion["conclusion"] in {"unknown", "conflict"}
    rc_host, host_plan, err_host = _plan_public(
        candidate_tool,
        machine,
        tmp_path,
        role="designer",
        state_dir=tmp_path / "incomplete-host-state",
        now=now_host,
    )
    assert rc_host == 0, err_host
    assert isinstance(host_plan, dict)
    host_plan_dir = _plan_directory(host_plan, "designer")
    assert host_plan_dir["operations"] == []
    assert host_plan_dir["blockers"]


# ---------------------------------------------------------------------------
# N3 / A3 negatives: double preview, drift after plan, missing state, wrong project
# ---------------------------------------------------------------------------


def test_drift(
    old_tool: ToolEnvironment,
    candidate_tool: ToolEnvironment,
    support_matrix_path: Path,
    tmp_path: Path,
) -> None:
    machine = _make_project_machine(
        old_tool,
        tmp_path / "drift-machine",
        name="meta-flow",
        roadmap="R5",
        phase="P3",
        version="1.5.0",
        sub_name="meta-flow",
        sub_path="meta-flow",
    )
    _stage_machine_artifacts(machine, old_tool, OLD_VERSION)
    now = _now()
    candidate_meta, _ = _candidate_manifest_file(
        candidate_tool, tmp_path, "meta-flow", "meta-flow", tag="drift-meta"
    )
    candidate_prod, _ = _candidate_manifest_file(
        candidate_tool, tmp_path, "r5-sample-prod", "production", tag="drift-prod"
    )

    # Public supported migration: workspace sync creates missing CHG-0042 state.
    sync = _run(
        [
            str(candidate_tool.mf),
            "workspace",
            "sync",
            "--project-dir",
            str(machine.ws),
            "--force",
        ],
        env=_tool_machine_env(candidate_tool, machine),
        cwd=machine.ws,
    )
    assert sync.returncode == 0, sync.stderr
    assert (machine.ws / ".meta-flow" / "boundary.json").is_file()
    assert (machine.ws / ".meta-flow" / "state" / "snapshot.json").is_file()
    assert (machine.ws / ".meta-flow" / "process").is_dir()

    # Double preview: same plan id, zero workspace writes.
    state_dir = tmp_path / "drift-state"
    digest_before = _tree_digest(machine.ws)
    rc1, plan1, err1 = _plan_public(
        candidate_tool,
        machine,
        tmp_path,
        role="manager",
        state_dir=state_dir,
        now=now,
    )
    assert rc1 == 0, err1
    assert isinstance(plan1, dict)
    plan_dir = _plan_directory(plan1, "manager")
    assert plan_dir["blockers"] == []
    assert plan_dir["conflicts"] == []
    assert len(plan_dir["operations"]) > 0
    assert _tree_digest(machine.ws) == digest_before
    plan_file = _write_json(tmp_path / "drift-plan-manager.json", plan1)

    rc2, plan2, err2 = _plan_public(
        candidate_tool,
        machine,
        tmp_path,
        role="manager",
        state_dir=state_dir,
        now=now,
    )
    assert rc2 == 0, err2
    assert isinstance(plan2, dict)
    assert plan2["plan_id"] == plan1["plan_id"]
    assert len(_plan_directory(plan2, "manager")["operations"]) == len(
        plan_dir["operations"]
    )
    assert _tree_digest(machine.ws) == digest_before

    # Post-plan drift: managed file edited after preview -> apply refuses.
    managed = machine.ws / ".claude" / "agents" / "manager.md"
    original = managed.read_text(encoding="utf-8")
    managed.write_text(original + "\n<!-- drift after plan -->\n", encoding="utf-8")
    rc_apply, apply_payload, err_apply = _apply_public(
        candidate_tool,
        machine,
        plan_file=plan_file,
        state_dir=state_dir,
        session_id=machine.sessions["manager"],
    )
    assert rc_apply != 0, err_apply
    assert isinstance(apply_payload, dict)
    assert apply_payload.get("status") in {"blocked", "stale"}
    assert apply_payload.get("write_set_actual") == []
    assert apply_payload.get("applied_directories") == []
    assert "<!-- drift after plan -->" in managed.read_text(encoding="utf-8")
    managed.write_text(original, encoding="utf-8")

    # Wrong project binding is refused by inspect/compare/plan.
    _payload, wrong_project_report, wrong_project_evidence = _inspect_public(
        candidate_tool,
        machine,
        tmp_path,
        role="manager",
        project_binding="r5-sample-prod",
        now=now,
        run="drift-wrong-project",
    )
    assert "binding_mismatch" in _finding_codes(wrong_project_report)
    wrong_project_compare = _compare_public(
        candidate_tool,
        machine,
        tmp_path,
        observations=wrong_project_evidence,
        candidate=candidate_prod,
        matrix=support_matrix_path,
        run="drift-wrong-project-compare",
    )
    wrong_project_conclusion = _conclusion(wrong_project_compare, "manager")
    assert wrong_project_conclusion["conclusion"] == "conflict"
    assert "binding_mismatch" in _basis_codes(wrong_project_conclusion)
    rc_wrong, plan_wrong, err_wrong = _plan_public(
        candidate_tool,
        machine,
        tmp_path,
        role="manager",
        project_binding="r5-sample-prod",
        state_dir=tmp_path / "drift-wrong-project-state",
        now=now,
    )
    assert rc_wrong == 0, err_wrong
    assert isinstance(plan_wrong, dict)
    wrong_conclusion_dir = _plan_directory(plan_wrong, "manager")
    assert wrong_conclusion_dir["operations"] == []
    assert {
        item.get("code") for item in wrong_conclusion_dir["blockers"]
    } & {"INVENTORY_CONFLICT", "BINDING_MISMATCH"}

    # Missing state evidence after preview -> migration required, no operations.
    snapshot = machine.ws / ".meta-flow" / "state" / "snapshot.json"
    snapshot.unlink()
    _payload, missing_report, missing_evidence = _inspect_public(
        candidate_tool,
        machine,
        tmp_path,
        role="manager",
        now=now,
        run="drift-missing-state",
    )
    missing_directory = missing_report["directories"][0]
    assert missing_directory["boundary"]["effective_snapshot"]["present"] is False
    missing_compare = _compare_public(
        candidate_tool,
        machine,
        tmp_path,
        observations=missing_evidence,
        candidate=candidate_meta,
        matrix=support_matrix_path,
        run="drift-missing-state-compare",
    )
    missing_conclusion = _conclusion(missing_compare, "manager")
    assert missing_conclusion["conclusion"] == "migration_required"
    assert "state_missing" in _basis_codes(missing_conclusion)
    rc_missing, plan_missing, err_missing = _plan_public(
        candidate_tool,
        machine,
        tmp_path,
        role="manager",
        state_dir=tmp_path / "drift-missing-state-plan",
        now=now,
    )
    assert rc_missing == 0, err_missing
    assert isinstance(plan_missing, dict)
    missing_plan_dir = _plan_directory(plan_missing, "manager")
    assert missing_plan_dir["operations"] == []
    assert "NEEDS_MIGRATION" in {
        item.get("code") for item in missing_plan_dir["blockers"]
    }


# ---------------------------------------------------------------------------
# A3 positive: new candidate stepwise install, both project types, all roles
# ---------------------------------------------------------------------------


def test_a3_new_install(
    new_meta: ProjectMachine,
    new_prod: ProjectMachine,
    candidate_tool: ToolEnvironment,
    support_matrix_path: Path,
    tmp_path: Path,
) -> None:
    for machine in (new_meta, new_prod):
        tag = machine.project_id
        now = _now()
        candidate_path, _ = _candidate_manifest_file(
            candidate_tool,
            tmp_path,
            machine.project_id,
            machine.project_kind,
            tag=f"a3new-{tag}",
        )
        for role in ROLES:
            _payload, report, evidence = _inspect_public(
                candidate_tool,
                machine,
                tmp_path,
                role=role,
                now=now,
                run=f"a3-new-{tag}-inspect-{role}",
            )
            assert report["command"]["running_version"] == CANDIDATE_VERSION
            assert report["command"]["running_version_source"] == "install_artifacts"
            assert report["directories"], (
                tag,
                role,
                report.get("project_id"),
                report.get("project_type"),
                report.get("findings"),
            )
            directory = report["directories"][0]
            assert directory["role"] == role
            assert directory["anchor"]["status"] == "fresh"
            assert directory["anchor"]["fresh"] is True
            assert directory["boundary"]["effective_snapshot"]["present"] is True
            assert directory["boundary"]["effective_snapshot"]["format_version"] == 2
            assert directory["boundary"]["local_process_area"]["accessible"] is True
            assert report["capabilities"]["session_start_hook"] is True
            assert report["capabilities"]["skills"] is True
            assert not (
                _finding_codes(report)
                & {
                    "binding_mismatch",
                    "anchor_mismatch",
                    "anchor_old_path",
                    "anchor_stale",
                    "identity_conflict",
                    "identity_incomplete",
                    "identity_invalid",
                    "entry_digest_mismatch",
                    "entry_managed_markers_malformed",
                }
            )
            compare = _compare_public(
                candidate_tool,
                machine,
                tmp_path,
                observations=evidence,
                candidate=candidate_path,
                matrix=support_matrix_path,
                run=f"a3-new-{tag}-compare-{role}",
            )
            conclusion = _conclusion(compare, role)
            assert conclusion["conclusion"] == "satisfied"
            assert compare["summary"]["conflict"] == 0
            assert compare["summary"]["unknown"] == 0

            state_dir = tmp_path / f"a3-new-{tag}-state-{role}"
            digest_before = _tree_digest(machine.ws)
            rc, plan, err = _plan_public(
                candidate_tool,
                machine,
                tmp_path,
                role=role,
                state_dir=state_dir,
                now=now,
            )
            assert rc == 0, err
            assert isinstance(plan, dict)
            plan_dir = _plan_directory(plan, role)
            assert plan_dir["blockers"] == []
            assert plan_dir["conflicts"] == []
            assert plan_dir["operations"] == []
            assert _tree_digest(machine.ws) == digest_before
            plan_file = _write_json(tmp_path / f"a3-new-{tag}-plan-{role}.json", plan)

            rc2, plan2, err2 = _plan_public(
                candidate_tool,
                machine,
                tmp_path,
                role=role,
                state_dir=state_dir,
                now=now,
            )
            assert rc2 == 0, err2
            assert isinstance(plan2, dict)
            assert plan2["plan_id"] == plan["plan_id"]
            assert _tree_digest(machine.ws) == digest_before

            rc_apply, apply_payload, err_apply = _apply_public(
                candidate_tool,
                machine,
                plan_file=plan_file,
                state_dir=state_dir,
                session_id=machine.sessions[role],
            )
            assert rc_apply == 0, err_apply
            assert isinstance(apply_payload, dict)
            assert apply_payload.get("write_set_actual") == []
            assert apply_payload.get("write_set_outside") == []
            assert _tree_digest(machine.ws) == digest_before

            rc_reopen, reopen, err_reopen = _plan_public(
                candidate_tool,
                machine,
                tmp_path,
                role=role,
                state_dir=tmp_path / f"a3-new-{tag}-reopen-{role}",
                now=now,
            )
            assert rc_reopen == 0, err_reopen
            assert isinstance(reopen, dict)
            reopen_dir = _plan_directory(reopen, role)
            assert reopen_dir["blockers"] == []
            assert reopen_dir["conflicts"] == []
            assert reopen_dir["operations"] == []
            assert reopen_dir["expected_write_set"] == []


# ---------------------------------------------------------------------------
# A3 positive: real old 1.3.8 wheel, both project types, public migration,
# inventory/compare, upgrade-r5 plan/apply/reopen
# ---------------------------------------------------------------------------


def test_a3_old_wheel(
    old_tool: ToolEnvironment,
    candidate_tool: ToolEnvironment,
    support_matrix_path: Path,
    tmp_path: Path,
) -> None:
    cases = (
        ("old-meta", "meta-flow", "meta-flow", "R5", "P3", "1.5.0", "meta-flow"),
        ("old-prod", "r5-sample-prod", "production", "R1", "P1", "1.0.0", "app"),
    )
    for tag, name, project_kind, roadmap, phase, version, sub_name in cases:
        machine = _make_project_machine(
            old_tool,
            tmp_path / tag,
            name=name,
            roadmap=roadmap,
            phase=phase,
            version=version,
            sub_name=sub_name,
            sub_path=sub_name,
        )
        _stage_machine_artifacts(machine, old_tool, OLD_VERSION)
        assert machine.project_kind == project_kind
        now = _now()
        sync = _run(
            [
                str(candidate_tool.mf),
                "workspace",
                "sync",
                "--project-dir",
                str(machine.ws),
                "--force",
            ],
            env=_tool_machine_env(candidate_tool, machine),
            cwd=machine.ws,
        )
        assert sync.returncode == 0, sync.stderr
        assert (machine.ws / ".meta-flow" / "boundary.json").is_file()
        assert (machine.ws / ".meta-flow" / "state" / "snapshot.json").is_file()
        assert (machine.ws / ".meta-flow" / "process").is_dir()
        bootstrap = _run(
            [str(candidate_tool.mf), "bootstrap"],
            env=_tool_machine_env(candidate_tool, machine),
            cwd=machine.ws,
        )
        assert bootstrap.returncode == 0, bootstrap.stderr

        candidate_path, _ = _candidate_manifest_file(
            candidate_tool,
            tmp_path,
            machine.project_id,
            machine.project_kind,
            tag=f"a3old-{tag}",
        )
        digest_before = _tree_digest(machine.ws)
        plans: dict[str, tuple[dict[str, Any], Path, Path]] = {}
        for role in ROLES:
            _payload, report, evidence = _inspect_public(
                candidate_tool,
                machine,
                tmp_path,
                role=role,
                now=now,
                run=f"a3-old-{tag}-inspect-{role}",
            )
            assert report["command"]["running_version"] == OLD_VERSION
            assert report["command"]["running_version_source"] == "install_artifacts"
            directory = report["directories"][0]
            assert directory["role"] == role
            assert directory["anchor"]["status"] == "fresh"
            assert directory["anchor"]["fresh"] is True
            assert directory["boundary"]["effective_snapshot"]["present"] is True
            assert directory["boundary"]["effective_snapshot"]["format_version"] == 2
            assert directory["boundary"]["local_process_area"]["accessible"] is True
            assert not (
                _finding_codes(report)
                & {
                    "binding_mismatch",
                    "anchor_mismatch",
                    "anchor_old_path",
                    "anchor_stale",
                    "identity_conflict",
                    "identity_incomplete",
                    "identity_invalid",
                }
            )
            compare = _compare_public(
                candidate_tool,
                machine,
                tmp_path,
                observations=evidence,
                candidate=candidate_path,
                matrix=support_matrix_path,
                run=f"a3-old-{tag}-compare-{role}",
            )
            conclusion = _conclusion(compare, role)
            assert conclusion["conclusion"] == "direct_upgrade"
            assert "direct_upgrade_proven" in _basis_codes(conclusion)
            assert compare["summary"]["conflict"] == 0
            assert compare["summary"]["unknown"] == 0

            state_dir = tmp_path / f"a3-old-{tag}-state-{role}"
            rc, plan, err = _plan_public(
                candidate_tool,
                machine,
                tmp_path,
                role=role,
                state_dir=state_dir,
                now=now,
            )
            assert rc == 0, err
            assert isinstance(plan, dict)
            plan_dir = _plan_directory(plan, role)
            assert plan_dir["blockers"] == []
            assert plan_dir["conflicts"] == []
            assert len(plan_dir["operations"]) > 0
            assert _tree_digest(machine.ws) == digest_before
            plan_file = _write_json(tmp_path / f"a3-old-{tag}-plan-{role}.json", plan)

            rc2, plan2, err2 = _plan_public(
                candidate_tool,
                machine,
                tmp_path,
                role=role,
                state_dir=state_dir,
                now=now,
            )
            assert rc2 == 0, err2
            assert isinstance(plan2, dict)
            assert plan2["plan_id"] == plan["plan_id"]
            assert len(_plan_directory(plan2, role)["operations"]) == len(
                plan_dir["operations"]
            )
            assert _tree_digest(machine.ws) == digest_before
            plans[role] = (plan, plan_file, state_dir)

        # Apply every role from the planned write set (no manual state files).
        for role in ROLES:
            _plan, plan_file, state_dir = plans[role]
            rc_apply, apply_payload, err_apply = _apply_public(
                candidate_tool,
                machine,
                plan_file=plan_file,
                state_dir=state_dir,
                session_id=machine.sessions[role],
            )
            assert rc_apply == 0, err_apply
            assert isinstance(apply_payload, dict)
            assert apply_payload.get("status") == "applied_pending_reload"
            assert apply_payload.get("rejected_directories") == []
            assert apply_payload.get("write_set_outside") == []
            assert len(apply_payload.get("write_set_actual", [])) > 0

        # New tool version is now installed: restage real candidate artifacts.
        _replace_machine_artifacts(machine, candidate_tool, CANDIDATE_VERSION)
        assert (machine.ws / "README.md").exists()
        assert (machine.contract / "workspace" / "CLAUDE.md").is_file()
        assert (machine.ws / ".meta-flow" / "boundary.json").is_file()
        assert (machine.ws / ".meta-flow" / "state" / "snapshot.json").is_file()
        assert (machine.ws / ".meta-flow" / "process").is_dir()

        for role in ROLES:
            _payload, report, evidence = _inspect_public(
                candidate_tool,
                machine,
                tmp_path,
                role=role,
                now=now,
                run=f"a3-old-{tag}-reopen-inspect-{role}",
            )
            assert report["command"]["running_version"] == CANDIDATE_VERSION
            assert report["command"]["running_version_source"] == "install_artifacts"
            directory = report["directories"][0]
            assert directory["anchor"]["status"] == "fresh"
            assert not (
                _finding_codes(report)
                & {
                    "binding_mismatch",
                    "anchor_mismatch",
                    "anchor_old_path",
                    "anchor_stale",
                    "identity_conflict",
                    "identity_incomplete",
                    "identity_invalid",
                    "entry_digest_mismatch",
                    "entry_managed_markers_malformed",
                }
            )
            compare = _compare_public(
                candidate_tool,
                machine,
                tmp_path,
                observations=evidence,
                candidate=candidate_path,
                matrix=support_matrix_path,
                run=f"a3-old-{tag}-reopen-compare-{role}",
            )
            conclusion = _conclusion(compare, role)
            assert conclusion["conclusion"] == "satisfied", json.dumps(
                conclusion, ensure_ascii=False
            )
            assert compare["summary"]["conflict"] == 0
            assert compare["summary"]["unknown"] == 0

            rc_reopen, reopen, err_reopen = _plan_public(
                candidate_tool,
                machine,
                tmp_path,
                role=role,
                state_dir=tmp_path / f"a3-old-{tag}-reopen-{role}",
                now=now,
            )
            assert rc_reopen == 0, err_reopen
            assert isinstance(reopen, dict)
            reopen_dir = _plan_directory(reopen, role)
            assert reopen_dir["blockers"] == []
            assert reopen_dir["conflicts"] == []
            assert reopen_dir["operations"] == []
            assert reopen_dir["expected_write_set"] == []


def test_legacy_mf_upgrade_creates_workspace_state(
    old_tool: ToolEnvironment,
    candidate_tool: ToolEnvironment,
    tmp_path: Path,
) -> None:
    machine = _make_project_machine(
        old_tool,
        tmp_path / "legacy-upgrade-state",
        name="meta-flow",
        roadmap="R5",
        phase="P3",
        version="1.5.0",
        sub_name="meta-flow",
        sub_path="meta-flow",
    )
    _stage_machine_artifacts(machine, old_tool, OLD_VERSION)
    assert not (machine.ws / ".meta-flow" / "boundary.json").exists()
    assert not (machine.ws / ".meta-flow" / "state" / "snapshot.json").exists()
    proc = _run(
        [str(candidate_tool.mf), "upgrade", "--project-dir", str(machine.ws)],
        env=_tool_machine_env(candidate_tool, machine),
        cwd=machine.ws,
    )
    assert proc.returncode == 0, proc.stderr
    assert (machine.ws / ".meta-flow" / "boundary.json").is_file()
    assert (machine.ws / ".meta-flow" / "state" / "snapshot.json").is_file()
    assert (machine.ws / ".meta-flow" / "process").is_dir()
    _replace_machine_artifacts(machine, candidate_tool, CANDIDATE_VERSION)
    _payload, report, _evidence = _inspect_public(
        candidate_tool,
        machine,
        tmp_path,
        role="manager",
        now=_now(),
        run="legacy-upgrade-inspect",
    )
    assert report["directories"][0]["role"] == "manager"
    assert report["directories"][0]["boundary"]["effective_snapshot"]["present"] is True
    assert report["directories"][0]["boundary"]["local_process_area"]["accessible"] is True
    assert not (
        _finding_codes(report)
        & {
            "binding_mismatch",
            "anchor_mismatch",
            "anchor_old_path",
            "anchor_stale",
            "identity_conflict",
            "identity_incomplete",
            "identity_invalid",
            "read_only_violation",
        }
    )









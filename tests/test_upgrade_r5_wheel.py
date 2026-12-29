"""R5-P3-T037 real 1.3.8 wheel isolated upgrade tests (CHG-0045 / BUG-0061).

Security card R5-P3-T037 negative-matrix nodes:
* N1 ``test_baseline`` -- real 1.3.8 managed entries/AGENTS.md/maintainer
  template recognition and tampered legacy segment denial.
* N2 ``test_scope`` -- role install_scope follows ROLE_SCOPES and wrong
  role/scope bindings are denied.
* N3 ``test_custom`` -- user custom/reviewer/backup preservation, conflict
  zero-write and ``--force`` permission boundary denial.

All scenarios use the real ``dist/meta_flow-1.3.8-py3-none-any.whl`` installed
in an isolated temporary venv/HOME plus the current worktree built into a
separate temporary candidate wheel.  No workspace installation, current
environment, real host session, external service, Git commit/push or release
is touched.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from meta_flow import __version__, install
from meta_flow.host_adapter import (
    CURRENT_RULE_VERSION,
    ROLE_RULE_IDS,
    ROLE_RULES,
    render_install_artifact,
    validate_install_artifacts,
)
from meta_flow.host_adapter.role_skills import role_triggers
from meta_flow.identity import ROLE_SCOPES
from meta_flow.upgrade_r5 import legacy_baseline
from meta_flow.upgrade_r5.models import FileSpec

REPO_ROOT = Path(__file__).resolve().parents[1]
OLD_WHEEL = REPO_ROOT / "dist" / "meta_flow-1.3.8-py3-none-any.whl"
CANDIDATE_VERSION = __version__
OLD_VERSION = "1.3.8"
PROJECT_KINDS = ("meta-flow", "production")
FOUR_ROLES = ("manager", "designer", "worker", "maintainer")
PYPROJECT_VERSION_RE = re.compile(r'(?m)^version = "([^"]+)"\s*$')
INIT_VERSION_RE = re.compile(r'(?m)^__version__ = "([^"]+)"\s*$')
CLEAN_COPY_IGNORE = (
    ".git",
    ".venv",
    "build",
    "dist",
    ".pytest_cache",
    ".ruff_cache",
    "__pycache__",
    ".meta-flow",
    ".claude",
    ".codex",
    "*.egg-info",
    "*.pyc",
    "*.pyo",
)
_SESSION_ENV_KEYS = (
    "CLAUDE_CODE_SESSION_ID",
    "CODEX_THREAD_ID",
    "CODEX_SESSION_ID",
    "MF_ROLE",
    "MF_ACTOR",
    "MF_WORKER_ID",
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_path(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _tree_digest(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    if not root.exists():
        return result
    for path in sorted(root.rglob("*")):
        if path.is_file():
            result[path.relative_to(root).as_posix()] = _sha256_path(path)
    return result


def _run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 300,
) -> dict[str, Any]:
    cp = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return {"cmd": cmd, "rc": cp.returncode, "stdout": cp.stdout, "stderr": cp.stderr}


def _run_checked(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    outcome = _run(cmd, cwd=cwd, env=env)
    if outcome["rc"] != 0:
        raise RuntimeError(
            f"command failed: {cmd}\nrc={outcome['rc']}\n"
            f"stdout={outcome['stdout'][-4000:]}\nstderr={outcome['stderr'][-4000:]}"
        )
    return outcome


def _uv_binary() -> str:
    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError("uv not found")
    return uv


def _select_python() -> Path:
    candidates: list[Path] = []
    for raw in (
        os.path.realpath(sys.executable),
        sys.executable,
        shutil.which("python3.12"),
        shutil.which("python3.11"),
        shutil.which("python3"),
    ):
        if raw:
            path = Path(raw)
            if path not in candidates:
                candidates.append(path)
    repo = REPO_ROOT.resolve()
    for path in candidates:
        if not path.exists():
            continue
        resolved = path.resolve()
        if resolved == repo or repo in resolved.parents:
            continue
        outcome = _run(
            [str(resolved), "-c", "import sys; print('%d.%d' % sys.version_info[:2])"]
        )
        if outcome["rc"] != 0:
            continue
        major, minor = (int(part) for part in outcome["stdout"].strip().split("."))
        if (major, minor) >= (3, 11):
            return resolved
    raise RuntimeError("no >=3.11 python outside repo")


def _uv_cache_dir(uv: str) -> Path | None:
    explicit = os.environ.get("UV_CACHE_DIR")
    if explicit and Path(explicit).is_dir():
        return Path(explicit)
    default = Path.home() / ".cache" / "uv"
    if default.is_dir():
        return default
    return None


def _iso_env(home: Path, *, uv: str, meta_home: Path | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["UV_OFFLINE"] = "1"
    env["UV_NO_PROGRESS"] = "1"
    env["UV_PYTHON_DOWNLOADS"] = "never"
    env.pop("PYTHONPATH", None)
    for key in _SESSION_ENV_KEYS:
        env.pop(key, None)
    cache = _uv_cache_dir(uv)
    if cache is not None:
        env["UV_CACHE_DIR"] = str(cache)
    if meta_home is not None:
        env["META_FLOW_HOME"] = str(meta_home)
    return env


def _install_wheel(wheel: Path, work: Path, home: Path) -> dict[str, Any]:
    uv = _uv_binary()
    python = _select_python()
    home.mkdir(parents=True, exist_ok=True)
    env = _iso_env(home, uv=uv)
    venv = work / "venv"
    _run_checked(
        [
            uv,
            "venv",
            "--offline",
            "--python",
            str(python),
            "--no-project",
            str(venv),
        ],
        env=env,
    )
    py = venv / "bin" / "python"
    _run_checked(
        [uv, "pip", "install", "--offline", "--python", str(py), str(wheel)],
        env=env,
    )
    runtime_env = dict(env)
    runtime_env["META_FLOW_HOME"] = str(home / ".meta-flow")
    runtime_env["PATH"] = f"{venv / 'bin'}:{env.get('PATH', '')}"
    probe = _run(
        [
            str(py),
            "-c",
            "import meta_flow, sysconfig; "
            "print(meta_flow.__version__); print(meta_flow.__file__); "
            "print(sysconfig.get_paths()['purelib'])",
        ],
        env=runtime_env,
    )
    assert probe["rc"] == 0, probe
    lines = probe["stdout"].strip().splitlines()
    module_path = Path(lines[1]).resolve()
    site_packages = Path(lines[2]).resolve()
    repo = REPO_ROOT.resolve()
    assert site_packages in module_path.parents, lines
    assert module_path != repo and repo not in module_path.parents, lines
    return {
        "venv": venv,
        "python": py,
        "mf": venv / "bin" / "mf",
        "home": home,
        "env": runtime_env,
        "module_version": lines[0],
        "module_file": str(module_path),
        "site_packages": str(site_packages),
    }


def _mf(env_info: dict[str, Any], args: list[str], *, cwd: Path | None = None) -> dict[str, Any]:
    return _run([str(env_info["mf"]), *args], cwd=cwd, env=env_info["env"])


def _for_home(env_info: dict[str, Any], home: Path) -> dict[str, Any]:
    env = dict(env_info["env"])
    env["HOME"] = str(home)
    env["META_FLOW_HOME"] = str(home / ".meta-flow")
    return {"mf": env_info["mf"], "env": env}


def _sync_candidate_version(copy: Path) -> None:
    pyproject = copy / "pyproject.toml"
    init = copy / "src" / "meta_flow" / "__init__.py"
    pyproject_text = pyproject.read_text(encoding="utf-8")
    init_text = init.read_text(encoding="utf-8")
    assert len(PYPROJECT_VERSION_RE.findall(pyproject_text)) == 1
    assert len(INIT_VERSION_RE.findall(init_text)) == 1
    pyproject.write_text(
        PYPROJECT_VERSION_RE.sub(f'version = "{CANDIDATE_VERSION}"', pyproject_text, count=1),
        encoding="utf-8",
    )
    init.write_text(
        INIT_VERSION_RE.sub(f'__version__ = "{CANDIDATE_VERSION}"', init_text, count=1),
        encoding="utf-8",
    )


def _build_candidate(work: Path) -> dict[str, Any]:
    uv = _uv_binary()
    python = _select_python()
    copy = work / "candidate-copy"
    shutil.copytree(
        REPO_ROOT,
        copy,
        ignore=shutil.ignore_patterns(*CLEAN_COPY_IGNORE),
        symlinks=False,
    )
    _sync_candidate_version(copy)
    build_home = work / "build-home"
    build_home.mkdir(parents=True, exist_ok=True)
    env = _iso_env(build_home, uv=uv)
    out_dir = work / "dist"
    out_dir.mkdir(parents=True, exist_ok=True)
    _run_checked(
        [
            uv,
            "build",
            "--offline",
            "--wheel",
            "--python",
            str(python),
            "--out-dir",
            str(out_dir),
            str(copy),
        ],
        cwd=copy,
        env=env,
    )
    wheels = sorted(out_dir.glob(f"meta_flow-{CANDIDATE_VERSION}-*.whl"))
    assert len(wheels) == 1, [path.name for path in wheels]
    wheel = wheels[0]
    env_info = _install_wheel(wheel, work / "candidate-runtime", work / "candidate-home")
    assert env_info["module_version"] == CANDIDATE_VERSION
    version = _mf(env_info, ["--version"])
    assert version["rc"] == 0 and CANDIDATE_VERSION in version["stdout"], version
    env_info["wheel"] = wheel
    env_info["work"] = work
    return env_info


@pytest.fixture(scope="session")
def old_env(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    work = tmp_path_factory.mktemp("old-1.3.8")
    home = work / "home"
    home.mkdir(parents=True, exist_ok=True)
    env_info = _install_wheel(OLD_WHEEL, work, home)
    assert env_info["module_version"] == OLD_VERSION
    version = _mf(env_info, ["--version"])
    assert version["rc"] == 0 and OLD_VERSION in version["stdout"], version
    env_info["work"] = work
    return env_info


@pytest.fixture(scope="session")
def candidate_env(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    work = tmp_path_factory.mktemp(f"candidate-{CANDIDATE_VERSION}")
    return _build_candidate(work)


def _project_meta(project_kind: str) -> dict[str, str]:
    if project_kind == "meta-flow":
        return {
            "name": "meta-flow",
            "roadmap": "R5",
            "phase": "P3",
            "version": "1.5.0",
        }
    return {
        "name": "r5-wheel-prod",
        "roadmap": "R1",
        "phase": "P1",
        "version": "1.0.0",
    }


def _generate_real_legacy_sample(
    old_env: dict[str, Any],
    sample_root: Path,
    *,
    project_kind: str,
) -> dict[str, Any]:
    """Generate a real 1.3.8 four-role dual-host sample with the old wheel."""
    sample_root.mkdir(parents=True, exist_ok=True)
    home = sample_root / "home"
    home.mkdir(parents=True, exist_ok=True)
    env_info = _for_home(old_env, home)
    meta = _project_meta(project_kind)
    workspace = sample_root / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    logs: list[dict[str, Any]] = []

    def step(args: list[str]) -> dict[str, Any]:
        out = _mf(env_info, args, cwd=workspace)
        logs.append(out)
        assert out["rc"] == 0, (args, out["rc"], out["stdout"], out["stderr"])
        return out

    step(["install", "claude", "--project-dir", str(workspace), "--agent", "manager"])
    step(
        [
            "workspace",
            "init",
            "--project-dir",
            str(workspace),
            "--name",
            meta["name"],
            "--roadmap",
            meta["roadmap"],
            "--phase",
            meta["phase"],
            "--version",
            meta["version"],
        ]
    )
    contract = workspace / f"{meta['name']}-contract"
    assert contract.is_dir(), contract
    step(
        [
            "install",
            "designer",
            "--project-dir",
            str(contract),
            "--workspace-root",
            str(workspace),
        ]
    )
    sub = workspace / "sub"
    sub.mkdir(parents=True, exist_ok=True)
    step(
        [
            "workspace",
            "add-project",
            "--project-dir",
            str(workspace),
            "--name",
            "sub",
            "--path",
            str(sub),
            "--delivery",
            "sub",
        ]
    )
    step(
        [
            "install",
            "worker",
            "--project-dir",
            str(sub),
            "--delivery",
            "sub",
            "--workspace-root",
            str(workspace),
            "--contract-dir",
            str(contract),
        ]
    )
    maintainer_dir = workspace / ".meta-flow" / "maintainer"
    maintainer_dir.mkdir(parents=True, exist_ok=True)
    step(
        [
            "install",
            "claude",
            "--project-dir",
            str(maintainer_dir),
            "--agent",
            "maintainer",
            "--workspace-root",
            str(workspace),
            "--contract-dir",
            str(contract),
        ]
    )
    step(["install", "codex", "--workspace", "--project-dir", str(workspace)])
    return {
        "root": sample_root,
        "workspace": workspace,
        "contract": contract,
        "sub": sub,
        "maintainer": maintainer_dir,
        "home": home,
        "project_id": meta["name"],
        "project_kind": project_kind,
        "logs": logs,
    }


def _role_dirs(sample: dict[str, Any]) -> dict[str, Path]:
    return {
        "manager": sample["workspace"],
        "designer": sample["contract"],
        "worker": sample["sub"],
        "maintainer": sample["maintainer"],
    }


def _fresh_install(
    candidate_env: dict[str, Any],
    sample_root: Path,
    *,
    project_kind: str,
) -> dict[str, Any]:
    sample_root.mkdir(parents=True, exist_ok=True)
    home = sample_root / "home"
    home.mkdir(parents=True, exist_ok=True)
    env_info = _for_home(candidate_env, home)
    meta = _project_meta(project_kind)
    workspace = sample_root / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)

    def step(args: list[str]) -> dict[str, Any]:
        out = _mf(env_info, args, cwd=workspace)
        assert out["rc"] == 0, (args, out["rc"], out["stdout"], out["stderr"])
        return out

    step(["install", "claude", "--project-dir", str(workspace), "--agent", "manager"])
    pending = install.load_install_manifest(workspace)
    assert pending.get("project_id") == "pending"
    step(
        [
            "workspace",
            "init",
            "--project-dir",
            str(workspace),
            "--name",
            meta["name"],
            "--roadmap",
            meta["roadmap"],
            "--phase",
            meta["phase"],
            "--version",
            meta["version"],
        ]
    )
    contract = workspace / f"{meta['name']}-contract"
    step(
        [
            "install",
            "designer",
            "--project-dir",
            str(contract),
            "--workspace-root",
            str(workspace),
        ]
    )
    sub = workspace / "sub"
    sub.mkdir(parents=True, exist_ok=True)
    step(
        [
            "workspace",
            "add-project",
            "--project-dir",
            str(workspace),
            "--name",
            "sub",
            "--path",
            str(sub),
            "--delivery",
            "sub",
        ]
    )
    step(
        [
            "install",
            "worker",
            "--project-dir",
            str(sub),
            "--delivery",
            "sub",
            "--workspace-root",
            str(workspace),
            "--contract-dir",
            str(contract),
        ]
    )
    maintainer_dir = workspace / ".meta-flow" / "maintainer"
    maintainer_dir.mkdir(parents=True, exist_ok=True)
    step(
        [
            "install",
            "claude",
            "--project-dir",
            str(maintainer_dir),
            "--agent",
            "maintainer",
            "--workspace-root",
            str(workspace),
            "--contract-dir",
            str(contract),
        ]
    )
    step(["install", "codex", "--workspace", "--project-dir", str(workspace)])
    return {
        "root": sample_root,
        "workspace": workspace,
        "contract": contract,
        "sub": sub,
        "maintainer": maintainer_dir,
        "home": home,
        "project_id": meta["name"],
        "project_kind": project_kind,
        "env": env_info,
    }


def _parse_upgrade_dry_run(stdout: str) -> dict[str, Any]:
    marker = stdout.find("{")
    assert marker != -1, stdout
    return json.loads(stdout[marker:])


def _assert_canonical_role(
    role_dir: Path,
    *,
    role: str,
    project_id: str,
    project_kind: str,
) -> None:
    manifest = install.load_install_manifest(role_dir)
    assert manifest.get("r5_canonical") is True
    assert manifest.get("rule_version") == CURRENT_RULE_VERSION
    assert manifest.get("host") == "both"
    assert manifest.get("project_id") == project_id
    assert manifest.get("project_kind") == project_kind
    assert manifest.get("install_scope") == ROLE_SCOPES[role]
    install_yaml_path = role_dir / ".meta-flow" / "install.yaml"
    fields = yaml.safe_load(install_yaml_path.read_text(encoding="utf-8"))
    assert isinstance(fields, dict)
    assert fields.get("schema") == 3
    assert fields.get("role") == role
    assert fields.get("host") == "both"
    assert fields.get("rule_version") == CURRENT_RULE_VERSION
    assert fields.get("version") == CURRENT_RULE_VERSION
    assert fields.get("project_id") == project_id
    assert fields.get("project_kind") == project_kind
    assert fields.get("install_scope") == ROLE_SCOPES[role]
    entries = (
        role_dir / "CLAUDE.md",
        role_dir / ".claude" / "agents" / f"{role}.md",
        role_dir / "AGENTS.md",
    )
    for entry in entries:
        text = entry.read_text(encoding="utf-8")
        assert f"<!-- rule-version: {CURRENT_RULE_VERSION} -->" in text
        for rule_id in ROLE_RULE_IDS[role]:
            assert ROLE_RULES[role][rule_id] in text, (entry, rule_id)
        assert "<!-- mf:managed:end -->" in text
        assert "<!-- mf:user:start id=custom -->" in text
    settings = json.loads(
        (role_dir / ".claude" / "settings.json").read_text(encoding="utf-8")
    )
    assert settings.get("agent") == role
    assert "permissions" not in settings and "grants" not in settings
    for base in (".claude", ".agents"):
        for name in (*role_triggers(role).values(), "reviewer"):
            assert (role_dir / base / "skills" / name / "SKILL.md").is_file()


def _legacy_target_file(role: str, host: str, path: str, project_id: str, project_kind: str) -> FileSpec:
    artifact = render_install_artifact(
        CURRENT_RULE_VERSION, role, host, project_kind, project_id
    )
    assert artifact.ok, artifact.deny
    item = artifact.file_map()[path]
    return FileSpec(
        path=item.path,
        kind=item.kind,
        policy=item.policy,
        content=item.content,
        mode=item.mode,
        version=CURRENT_RULE_VERSION,
    )


def _assert_real_legacy_baseline_recognised(sample: dict[str, Any]) -> None:
    role_dirs = _role_dirs(sample)
    for role in FOUR_ROLES:
        root = role_dirs[role]
        checks = (
            "AGENTS.md",
            "CLAUDE.md",
            f".claude/agents/{role}.md",
            ".claude/settings.json",
            ".codex/hooks.json",
            ".meta-flow/install.yaml",
        )
        for rel in checks:
            path = root / rel
            if not path.is_file():
                continue
            target = _legacy_target_file(
                role,
                "both",
                rel,
                sample["project_id"],
                sample["project_kind"],
            )
            baseline = legacy_baseline.legacy_file_baseline(
                rel,
                path.read_bytes(),
                None,
                target,
                role=role,
                project_kind=sample["project_kind"],
                from_version=OLD_VERSION,
                project_id=sample["project_id"],
            )
            assert baseline is not None, (role, rel)
            assert baseline.content == path.read_bytes(), (role, rel)
            # Without explicit project id (plan_mixin call shape) the rendered
            # maintainer template still matches through the placeholder slot.
            baseline_no_pid = legacy_baseline.legacy_file_baseline(
                rel,
                path.read_bytes(),
                None,
                target,
                role=role,
                project_kind=sample["project_kind"],
                from_version=OLD_VERSION,
            )
            assert baseline_no_pid is not None, (role, rel)


def _run_candidate_against(
    candidate_env: dict[str, Any],
    sample: dict[str, Any],
    args: list[str],
    *,
    cwd: Path | None = None,
) -> dict[str, Any]:
    env_info = _for_home(candidate_env, sample["home"])
    return _mf(env_info, args, cwd=cwd or sample["workspace"])


def test_baseline(
    old_env: dict[str, Any],
    candidate_env: dict[str, Any],
    tmp_path: Path,
) -> None:
    """N1: real 1.3.8 baseline recognition, tamper denial and no-force upgrade."""
    for project_kind in PROJECT_KINDS:
        sample = _generate_real_legacy_sample(
            old_env, tmp_path / f"upgrade-{project_kind}", project_kind=project_kind
        )
        _assert_real_legacy_baseline_recognised(sample)
        role_dirs = _role_dirs(sample)
        old_maintainer_text = (
            role_dirs["maintainer"] / ".claude/agents/maintainer.md"
        ).read_text(encoding="utf-8")
        assert "<project_id>" not in old_maintainer_text
        # Consecutive dry-runs are read-only and agree.
        before = _tree_digest(sample["root"])
        plans: list[dict[str, Any]] = []
        for role in FOUR_ROLES:
            for _attempt in range(2):
                outcome = _run_candidate_against(
                    candidate_env,
                    sample,
                    ["upgrade", "--project-dir", str(role_dirs[role]), "--dry-run"],
                )
                assert outcome["rc"] == 0, outcome
                plan = _parse_upgrade_dry_run(outcome["stdout"])
                assert plan.get("conflicts") == [], (role, plan.get("conflicts"))
                plans.append(plan)
        assert _tree_digest(sample["root"]) == before
        assert plans[0] == plans[1]
        for role in FOUR_ROLES:
            role_plans = [
                plans[index * 2]
                for index, name in enumerate(FOUR_ROLES)
                if name == role
            ]
            assert role_plans
        # Actual no-force direct upgrade of all four roles (dual host).
        for role in FOUR_ROLES:
            outcome = _run_candidate_against(
                candidate_env,
                sample,
                ["upgrade", "--project-dir", str(role_dirs[role])],
            )
            assert outcome["rc"] == 0, (role, outcome)
            assert "升级冲突" not in outcome["stdout"] + outcome["stderr"]
            _assert_canonical_role(
                role_dirs[role],
                role=role,
                project_id=sample["project_id"],
                project_kind=project_kind,
            )
        maintainer_after = (
            role_dirs["maintainer"] / ".claude/agents/maintainer.md"
        ).read_text(encoding="utf-8")
        assert maintainer_after != old_maintainer_text
        for rule_id in ROLE_RULE_IDS["maintainer"]:
            assert ROLE_RULES["maintainer"][rule_id] in maintainer_after
        # Normal upgraded projects produce no further mutations or writes.
        after_upgrade = _tree_digest(sample["root"])
        for role in FOUR_ROLES:
            outcome = _run_candidate_against(
                candidate_env,
                sample,
                ["upgrade", "--project-dir", str(role_dirs[role]), "--dry-run"],
            )
            assert outcome["rc"] == 0, outcome
            plan = _parse_upgrade_dry_run(outcome["stdout"])
            assert plan.get("conflicts") == [], (role, plan.get("conflicts"))
            assert int(plan.get("mutations") or 0) == 0, (role, plan.get("mutations"))
        assert _tree_digest(sample["root"]) == after_upgrade

    # N1 negative: a modified legacy managed segment cannot impersonate 1.3.8.
    tampered = _generate_real_legacy_sample(
        old_env, tmp_path / "tamper-agents", project_kind="meta-flow"
    )
    agents_path = tampered["workspace"] / "AGENTS.md"
    original_agents = agents_path.read_text(encoding="utf-8")
    assert "负责需求" in original_agents
    agents_path.write_text(
        original_agents.replace("负责需求", "负责需求X", 1), encoding="utf-8"
    )
    before = _tree_digest(tampered["root"])
    outcome = _run_candidate_against(
        candidate_env, tampered, ["upgrade", "--project-dir", str(tampered["workspace"])]
    )
    assert outcome["rc"] != 0
    combined = outcome["stdout"] + outcome["stderr"]
    assert "升级冲突" in combined and "AGENTS.md" in combined, combined
    assert _tree_digest(tampered["root"]) == before
    assert "负责需求X" in agents_path.read_text(encoding="utf-8")

    tampered_maintainer = _generate_real_legacy_sample(
        old_env, tmp_path / "tamper-maintainer", project_kind="meta-flow"
    )
    agent_path = tampered_maintainer["maintainer"] / ".claude/agents/maintainer.md"
    original_agent = agent_path.read_text(encoding="utf-8")
    assert "维护工作区" in original_agent
    agent_path.write_text(
        original_agent.replace("维护工作区", "维护工作区X", 1), encoding="utf-8"
    )
    before = _tree_digest(tampered_maintainer["root"])
    outcome = _run_candidate_against(
        candidate_env,
        tampered_maintainer,
        ["upgrade", "--project-dir", str(tampered_maintainer["maintainer"])],
    )
    assert outcome["rc"] != 0
    combined = outcome["stdout"] + outcome["stderr"]
    assert "升级冲突" in combined and "maintainer.md" in combined, combined
    assert _tree_digest(tampered_maintainer["root"]) == before
    assert "维护工作区X" in agent_path.read_text(encoding="utf-8")


def test_scope(
    candidate_env: dict[str, Any],
    tmp_path: Path,
) -> None:
    """N2: fresh install scope fidelity and wrong role/scope denial."""
    for project_kind in PROJECT_KINDS:
        sample = _fresh_install(
            candidate_env, tmp_path / f"fresh-{project_kind}", project_kind=project_kind
        )
        role_dirs = _role_dirs(sample)
        for role in FOUR_ROLES:
            _assert_canonical_role(
                role_dirs[role],
                role=role,
                project_id=sample["project_id"],
                project_kind=project_kind,
            )
        # L2: stepwise canonicalisation must not leave same-run temp sidecars.
        for rel in (
            "CLAUDE.md.bak",
            "CLAUDE.md.new",
            ".claude/agents/manager.md.bak",
            ".claude/agents/manager.md.new",
            ".claude/settings.json.bak",
            ".claude/settings.json.new",
            ".meta-flow/install.yaml.bak",
        ):
            assert not (sample["workspace"] / rel).exists(), rel
        # role --json reports the same role scope for all four roles.
        env_info = sample["env"]
        for role in FOUR_ROLES:
            outcome = _mf(env_info, ["role", "--json"], cwd=role_dirs[role])
            assert outcome["rc"] == 0, (role, outcome)
            payload = json.loads(outcome["stdout"])
            assert payload.get("role") == role, payload
            assert payload.get("install_scope") == ROLE_SCOPES[role], payload
            assert payload.get("project_id") == sample["project_id"], payload
            assert payload.get("project_kind") == project_kind, payload
        # Normal fresh installs are already canonical: dry-run has no mutations.
        before = _tree_digest(sample["root"])
        for role in FOUR_ROLES:
            outcome = _run_candidate_against(
                candidate_env,
                sample,
                ["upgrade", "--project-dir", str(role_dirs[role]), "--dry-run"],
            )
            assert outcome["rc"] == 0, (role, outcome)
            plan = _parse_upgrade_dry_run(outcome["stdout"])
            assert plan.get("conflicts") == [], (role, plan.get("conflicts"))
            assert int(plan.get("mutations") or 0) == 0, (role, plan.get("mutations"))
        assert _tree_digest(sample["root"]) == before

    # N2 negative: role directory mismatches are denied by the real CLI.
    sample = _fresh_install(
        candidate_env, tmp_path / "fresh-negative", project_kind="meta-flow"
    )
    env_info = sample["env"]
    mismatch = _mf(
        env_info,
        [
            "host",
            "status",
            "--project-dir",
            str(sample["contract"]),
            "--role",
            "manager",
            "--host",
            "claude-code",
            "--json",
        ],
        cwd=sample["workspace"],
    )
    assert mismatch["rc"] != 0, mismatch
    payload = json.loads(mismatch["stdout"]) if mismatch["stdout"].strip() else {}
    findings = [
        item.get("code")
        for item in (
            list(payload.get("findings") or [])
            + list((payload.get("snapshot") or {}).get("findings") or [])
        )
    ]
    assert "INSTALL_ROLE_MISMATCH" in findings, payload
    wrong_worker = _mf(
        env_info,
        [
            "install",
            "worker",
            "--project-dir",
            str(sample["workspace"]),
            "--delivery",
            "sub",
        ],
        cwd=sample["workspace"],
    )
    assert wrong_worker["rc"] != 0, wrong_worker
    assert "不能覆盖为 worker" in wrong_worker["stdout"] + wrong_worker["stderr"]
    wrong_designer = _mf(
        env_info,
        ["install", "designer", "--project-dir", str(sample["workspace"])],
        cwd=sample["workspace"],
    )
    assert wrong_designer["rc"] != 0, wrong_designer
    # N2 negative: wrong install_scope in install.yaml is rejected.
    artifact = render_install_artifact(
        CURRENT_RULE_VERSION,
        "manager",
        "both",
        sample["project_kind"],
        sample["project_id"],
    )
    assert artifact.ok, artifact.deny
    install_yaml = sample["workspace"] / ".meta-flow" / "install.yaml"
    original = install_yaml.read_text(encoding="utf-8")
    tampered = original.replace(
        f"install_scope: {ROLE_SCOPES['manager']}",
        "install_scope: subproject",
        1,
    )
    assert tampered != original
    install_yaml.write_text(tampered, encoding="utf-8")
    validation = validate_install_artifacts(artifact, sample["workspace"])
    assert validation.ok is False
    assert any(
        item.get("code") == "METADATA_MISMATCH"
        and "install_scope" in str(item.get("message"))
        for item in validation.findings
    ), validation.findings
    # Permission widening in settings is denied as well.
    install_yaml.write_text(original, encoding="utf-8")
    settings_path = sample["workspace"] / ".claude" / "settings.json"
    settings_original = settings_path.read_text(encoding="utf-8")
    settings = json.loads(settings_original)
    settings["permissions"] = ["*"]
    settings_path.write_text(
        json.dumps(settings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    widened = validate_install_artifacts(artifact, sample["workspace"])
    assert widened.ok is False
    assert any(
        item.get("code") == "PERMISSION_WIDENING" for item in widened.findings
    ), widened.findings
    settings_path.write_text(settings_original, encoding="utf-8")


def _customise_legacy_sample(sample: dict[str, Any]) -> dict[str, bytes]:
    workspace = sample["workspace"]
    claude = workspace / "CLAUDE.md"
    claude.write_text(
        claude.read_text(encoding="utf-8") + "\nCUSTOM-USER-CONTENT-T037\n",
        encoding="utf-8",
    )
    settings_path = workspace / ".claude" / "settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    settings["custom_keep"] = {"owner": "user", "value": "KEEP-T037"}
    settings_path.write_text(
        json.dumps(settings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    reviewer_path = workspace / ".claude/agents/reviewer.md"
    reviewer_text = reviewer_path.read_text(encoding="utf-8")
    reviewer_custom = reviewer_text + "\n# CUSTOM-REVIEWER-T037\n"
    reviewer_path.write_text(reviewer_custom, encoding="utf-8")
    reserved = {
        "user_notes": workspace / ".meta-flow/user-notes.txt",
        "claude_bak": workspace / "CLAUDE.md.bak",
        "manager_bak": workspace / ".claude/agents/manager.md.bak",
        "manager_new": workspace / ".claude/agents/manager.md.new",
        "reviewer_bak": workspace / ".claude/agents/reviewer.md.bak",
    }
    contents = {
        "user_notes": b"KEEP-USER-NOTES-T037\n",
        "claude_bak": b"RESERVED-CLAUDE-BAK-T037\n",
        "manager_bak": b"RESERVED-MANAGER-BAK-T037\n",
        "manager_new": b"RESERVED-MANAGER-NEW-T037\n",
        "reviewer_bak": b"RESERVED-REVIEWER-BAK-T037\n",
    }
    for key, path in reserved.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents[key])
    contents["reviewer_custom"] = reviewer_custom.encode("utf-8")
    return contents


def test_custom(
    old_env: dict[str, Any],
    candidate_env: dict[str, Any],
    tmp_path: Path,
) -> None:
    """N3: custom user/reviewer/backups preserved; conflict zero write; force bounded."""
    for project_kind in PROJECT_KINDS:
        sample = _generate_real_legacy_sample(
            old_env, tmp_path / f"custom-{project_kind}", project_kind=project_kind
        )
        workspace = sample["workspace"]
        reserved = _customise_legacy_sample(sample)
        before = _tree_digest(sample["root"])
        # No-force upgrade refuses the custom CLAUDE conflict with zero writes.
        outcome = _run_candidate_against(
            candidate_env,
            sample,
            ["upgrade", "--project-dir", str(workspace)],
        )
        assert outcome["rc"] != 0, outcome
        combined = outcome["stdout"] + outcome["stderr"]
        assert "升级冲突" in combined and "CLAUDE.md" in combined, combined
        assert _tree_digest(sample["root"]) == before
        # --force preserves user content, custom reviewer in place, and backups.
        outcome = _run_candidate_against(
            candidate_env,
            sample,
            ["upgrade", "--project-dir", str(workspace), "--force"],
        )
        assert outcome["rc"] == 0, outcome
        _assert_canonical_role(
            workspace,
            role="manager",
            project_id=sample["project_id"],
            project_kind=project_kind,
        )
        claude_after = (workspace / "CLAUDE.md").read_text(encoding="utf-8")
        assert "CUSTOM-USER-CONTENT-T037" in claude_after
        assert f"@{sample['contract'].name}/workspace/CLAUDE.md" in claude_after
        for rule_id in ROLE_RULE_IDS["manager"]:
            assert ROLE_RULES["manager"][rule_id] in claude_after
        settings_after = json.loads(
            (workspace / ".claude" / "settings.json").read_text(encoding="utf-8")
        )
        assert settings_after.get("custom_keep") == {
            "owner": "user",
            "value": "KEEP-T037",
        }
        assert "permissions" not in settings_after
        assert "grants" not in settings_after
        assert settings_after.get("agent") == "manager"
        # Customised reviewer stays in place byte-for-byte (not replaced/backup-only).
        reviewer_path = workspace / ".claude/agents/reviewer.md"
        assert reviewer_path.read_bytes() == reserved["reviewer_custom"]
        # Reserved old backups / user files are never clobbered or removed.
        assert (workspace / ".meta-flow/user-notes.txt").read_bytes() == reserved["user_notes"]
        assert (workspace / "CLAUDE.md.bak").read_bytes() == reserved["claude_bak"]
        assert (workspace / ".claude/agents/manager.md.bak").read_bytes() == reserved["manager_bak"]
        assert (workspace / ".claude/agents/manager.md.new").read_bytes() == reserved["manager_new"]
        assert (workspace / ".claude/agents/reviewer.md.bak").read_bytes() == reserved["reviewer_bak"]
        assert (workspace / "CLAUDE.md.bak.1").is_file()
        assert (workspace / ".claude/agents/manager.md.bak.1").is_file()
        assert reserved["claude_bak"] in (workspace / "CLAUDE.md.bak").read_bytes()
        # Repeated dry-runs remain clean; custom reviewer/backups untouched.
        after_force = _tree_digest(sample["root"])
        for _attempt in range(2):
            outcome = _run_candidate_against(
                candidate_env,
                sample,
                ["upgrade", "--project-dir", str(workspace), "--dry-run"],
            )
            assert outcome["rc"] == 0, outcome
            plan = _parse_upgrade_dry_run(outcome["stdout"])
            assert plan.get("conflicts") == [], plan.get("conflicts")
            assert int(plan.get("mutations") or 0) == 0, json.dumps(
                {
                    "mutations": plan.get("mutations"),
                    "conflicts": plan.get("conflicts"),
                    "claude": plan.get("claude"),
                    "settings": plan.get("settings"),
                    "agents": [
                        {
                            key: item.get(key)
                            for key in ("path", "action", "template_status", "diff_summary")
                        }
                        for item in (plan.get("agents") or [])
                    ],
                    "gitignore": plan.get("gitignore"),
                    "workspace": plan.get("workspace"),
                },
                ensure_ascii=False,
                indent=2,
            )[:6000]
        assert _tree_digest(sample["root"]) == after_force
        assert reviewer_path.read_bytes() == reserved["reviewer_custom"]
        assert (workspace / "CLAUDE.md.bak").read_bytes() == reserved["claude_bak"]
        assert (workspace / ".claude/agents/manager.md.new").read_bytes() == reserved["manager_new"]

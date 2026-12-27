"""R5 候选 wheel 打包、资源与隔离构建验证（R5-P3-T024 / CHG-0045）。

安全卡负向矩阵对应证据节点：
- N1 分发完整：``test_packages``（缺任一 R5 子包或关键资源可检出）
- N2 来源隔离：``test_isolation``（副本/安装不指向源码、不混入旧构建缓存）
- N3 版本与入口：``test_version``（候选版本一致、CLI 入口存在、旧 1.3.8 只读核对）

可复用方式：
- pytest：``.venv/bin/pytest -q tests/test_packaging_r5*.py``；
  ``--basetemp=<dir>`` 在该目录 ``r5-retained/`` 保留 JSON 报告与构建/安装全量日志；
  设置 ``MF_R5_KEEP_WHEEL_DIR=<dir>`` 同时保留该目录下的候选 wheel。
- 直接构建：``.venv/bin/python tests/test_packaging_r5.py --version 1.5.1
  --out-dir <dir> --keep-wheel``。

构建只在工作区外的干净临时副本进行（含未跟踪项目源文件，排除临时与敏感文件），
在临时副本同步版本源与工具元数据；通过 ``uv build --offline --wheel`` 使用已缓存
的本地构建工具，不执行远端操作、不下载外部依赖；安装与运行使用临时 venv 与隔离
HOME/META_FLOW_HOME，不修改工作区、当前安装或正式版本/发布元数据。
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from email.parser import BytesParser
from email.policy import default as email_policy
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CANDIDATE_VERSION = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())["project"]["version"]
OLD_WHEEL_VERSION = "1.3.8"
OLD_WHEEL = REPO_ROOT / "dist" / "meta_flow-1.3.8-py3-none-any.whl"
PYPROJECT_VERSION_RE = re.compile(r'(?m)^version = "([^"]+)"\s*$')
INIT_VERSION_RE = re.compile(r'(?m)^__version__ = "([^"]+)"\s*$')

R5_PACKAGES = (
    "meta_flow.artifact_store",
    "meta_flow.authority",
    "meta_flow.goal_view",
    "meta_flow.host_adapter",
    "meta_flow.inventory",
    "meta_flow.release_r5",
    "meta_flow.roadmap_exit",
    "meta_flow.state_store",
    "meta_flow.task_flow",
    "meta_flow.upgrade_r5",
)
REQUIRED_STANDARDS = (
    "AGENT-SKILL-CONTRACT.md",
    "BUGS.md",
    "CONTEXT.md",
    "IMPROVEMENTS.md",
    "NEGATIVE-MATRIX.md",
    "SECURITY-CARD.md",
    "SECURITY.md",
)
REQUIRED_SCHEMAS = ("review-verdict.json",)
EXPECTED_SCRIPT = ("mf", "meta_flow.cli:main")

# 干净副本排除项：临时/缓存/构建产物、VCS/安装镜像与敏感文件。
CLEAN_COPY_EXCLUDED_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "build",
        "dist",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".tox",
        ".nox",
        "htmlcov",
        "__pycache__",
        ".meta-flow",
        ".claude",
        ".codex",
    }
)
CLEAN_COPY_SENSITIVE_PATTERNS = (
    ".env",
    ".env.*",
    ".netrc",
    ".pypirc",
    "credentials*",
    "*.secret",
    "*.token",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa*",
    "id_ed25519*",
)
CLEAN_COPY_IGNORE = tuple(
    sorted(
        {
            *CLEAN_COPY_EXCLUDED_DIRS,
            "*.egg-info",
            "*.pyc",
            "*.pyo",
            *CLEAN_COPY_SENSITIVE_PATTERNS,
        }
    )
)
SOURCE_SNAPSHOT_FILES = (
    "pyproject.toml",
    "src/meta_flow/__init__.py",
    "delivery.yaml",
    "RELEASE-NOTES.md",
    "README.md",
    "templates/schemas/review-verdict.json",
)
FORBIDDEN_WHEEL_PARTS = (
    "__pycache__",
    ".venv",
    ".git",
    ".meta-flow",
    ".claude",
    ".codex",
    "tests",
)
WHEEL_PACKAGE_DIRS = tuple(pkg.split(".", 1)[1] for pkg in R5_PACKAGES)


class CleanCopyError(RuntimeError):
    """构建副本不干净、指向源码或包含被排除文件。"""


class WheelVerificationError(RuntimeError):
    """候选 wheel 不满足分发完整/版本/入口判据。"""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("; ".join(errors))


# ---------------------------------------------------------------------------
# 通用只读/子进程工具
# ---------------------------------------------------------------------------


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _source_snapshot(repo: Path = REPO_ROOT) -> dict[str, str]:
    return {rel: _sha256(repo / rel) for rel in SOURCE_SNAPSHOT_FILES if (repo / rel).is_file()}


def _run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 300,
) -> dict[str, Any]:
    try:
        cp = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except OSError as exc:
        return {"cmd": cmd, "error": repr(exc)}
    return {
        "cmd": cmd,
        "rc": cp.returncode,
        "stdout": cp.stdout,
        "stderr": cp.stderr,
    }


def _run_checked(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 300,
) -> dict[str, Any]:
    outcome = _run(cmd, cwd=cwd, env=env, timeout=timeout)
    if "error" in outcome or outcome.get("rc") != 0:
        raise RuntimeError(
            "命令失败: {}\n{}".format(
                " ".join(cmd),
                json.dumps(outcome, ensure_ascii=False, indent=2)[:4000],
            )
        )
    return outcome


def _log_record(title: str, outcome: dict[str, Any]) -> str:
    return (
        f"## {title}\n"
        f"cmd: {json.dumps(outcome.get('cmd'), ensure_ascii=False)}\n"
        f"rc: {outcome.get('rc')}\n"
        f"--- stdout ---\n{outcome.get('stdout', '')}\n"
        f"--- stderr ---\n{outcome.get('stderr', '')}\n"
    )


def _work_root() -> Path:
    candidate = Path("/var/tmp")
    if candidate.is_dir() and os.access(candidate, os.W_OK):
        return candidate
    return Path(tempfile.gettempdir())


@contextmanager
def _temp_workdir(prefix: str = "r5-T024-S1-"):
    root = _work_root()
    path = Path(tempfile.mkdtemp(prefix=prefix, dir=str(root)))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _uv_binary() -> str:
    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError("未找到本地可信构建工具 uv；无法离线构建候选 wheel")
    return uv


def _uv_cache_dir(uv: str) -> Path | None:
    explicit = os.environ.get("UV_CACHE_DIR")
    if explicit:
        path = Path(explicit)
        if path.is_dir():
            return path
    default = Path.home() / ".cache" / "uv"
    if default.is_dir():
        return default
    outcome = _run([uv, "cache", "dir"], timeout=30)
    if outcome.get("rc") == 0:
        path = Path(str(outcome.get("stdout", "")).strip())
        if path.is_dir():
            return path
    return None


def _python_version(python: Path) -> tuple[int, int] | None:
    outcome = _run(
        [str(python), "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
        timeout=30,
    )
    if outcome.get("rc") != 0:
        return None
    text = str(outcome.get("stdout", "")).strip()
    match = re.fullmatch(r"(\d+)\.(\d+)", text)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _select_python() -> Path:
    candidates: list[Path] = []
    for raw in (
        os.path.realpath(sys.executable),
        sys.executable,
        shutil.which("python3.12"),
        shutil.which("python3.11"),
        shutil.which("python3"),
        "/usr/bin/python3.12",
        "/usr/bin/python3.11",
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
        version = _python_version(resolved)
        if version and version >= (3, 11):
            return resolved
    raise RuntimeError("未找到 >=3.11 的本地可信 Python 解释器用于隔离构建/安装")


def _isolated_env(home: Path, uv: str, *, meta_home: Path | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["UV_OFFLINE"] = "1"
    env["UV_NO_PROGRESS"] = "1"
    env["UV_PYTHON_DOWNLOADS"] = "never"
    env.pop("PYTHONPATH", None)
    cache = _uv_cache_dir(uv)
    if cache is not None:
        env["UV_CACHE_DIR"] = str(cache)
    if meta_home is not None:
        env["META_FLOW_HOME"] = str(meta_home)
    return env


# ---------------------------------------------------------------------------
# 干净临时副本（含未跟踪源文件；排除临时与敏感文件）
# ---------------------------------------------------------------------------


def _matches_sensitive(name: str) -> bool:
    return any(fnmatch.fnmatch(name, pat) for pat in CLEAN_COPY_SENSITIVE_PATTERNS)


def assert_clean_copy(root: Path) -> dict[str, Any]:
    """验证构建副本位于工作区外且不含临时/敏感/旧构建文件。"""
    root = Path(root)
    if not root.is_dir():
        raise CleanCopyError(f"构建副本不存在: {root}")
    resolved = root.resolve()
    repo = REPO_ROOT.resolve()
    if resolved == repo or repo in resolved.parents or resolved in repo.parents:
        raise CleanCopyError(f"构建副本不得指向源码工作区: {resolved}")
    problems: list[str] = []
    file_count = 0
    total_bytes = 0
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        parts = rel.parts
        for part in parts:
            if part in CLEAN_COPY_EXCLUDED_DIRS:
                problems.append(f"包含排除目录: {rel.as_posix()}")
                break
        if any(part.endswith(".egg-info") for part in parts):
            problems.append(f"包含旧构建元数据: {rel.as_posix()}")
        if path.is_symlink():
            problems.append(f"包含符号链接: {rel.as_posix()}")
        if path.is_file():
            if _matches_sensitive(path.name):
                problems.append(f"包含敏感文件: {rel.as_posix()}")
            if path.suffix in {".pyc", ".pyo"}:
                problems.append(f"包含编译缓存: {rel.as_posix()}")
            file_count += 1
            total_bytes += path.stat().st_size
    for required in (
        "pyproject.toml",
        "README.md",
        "LICENSE",
        "src/meta_flow/__init__.py",
        "templates/standards",
        "templates/schemas",
    ):
        if not (root / required).exists():
            problems.append(f"缺少必需构建输入: {required}")
    if problems:
        raise CleanCopyError("构建副本不干净: " + "; ".join(problems[:20]))
    return {
        "files": file_count,
        "bytes": total_bytes,
        "root": str(root),
        "top_level": sorted(p.name for p in root.iterdir()),
    }


def make_clean_copy(dest: Path, *, source: Path = REPO_ROOT) -> Path:
    """复制当前项目（含未跟踪文件）到工作区外的干净临时副本。"""
    dest = Path(dest)
    if dest.exists():
        raise CleanCopyError(f"目标副本已存在: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        source,
        dest,
        ignore=shutil.ignore_patterns(*CLEAN_COPY_IGNORE),
        symlinks=False,
    )
    assert_clean_copy(dest)
    return dest


def _r5_package_dirs(copy: Path) -> dict[str, bool]:
    base = copy / "src" / "meta_flow"
    return {
        pkg: (base / pkg.split(".", 1)[1] / "__init__.py").is_file()
        for pkg in R5_PACKAGES
    }


# ---------------------------------------------------------------------------
# 版本源与工具元数据同步（仅临时副本；工作树与发布元数据不动）
# ---------------------------------------------------------------------------


def sync_candidate_version(copy: Path, version: str) -> dict[str, str]:
    """在构建副本同步版本源（__init__）与工具元数据（pyproject）。"""
    pyproject = copy / "pyproject.toml"
    init = copy / "src" / "meta_flow" / "__init__.py"
    pyproject_text = pyproject.read_text(encoding="utf-8")
    init_text = init.read_text(encoding="utf-8")
    matches = PYPROJECT_VERSION_RE.findall(pyproject_text)
    if len(matches) != 1:
        raise ValueError(f"pyproject.toml 中 version 字段数量异常: {len(matches)}")
    matches_init = INIT_VERSION_RE.findall(init_text)
    if len(matches_init) != 1:
        raise ValueError(f"__init__.py 中 __version__ 字段数量异常: {len(matches_init)}")
    pyproject.write_text(
        PYPROJECT_VERSION_RE.sub(f'version = "{version}"', pyproject_text, count=1),
        encoding="utf-8",
    )
    init.write_text(
        INIT_VERSION_RE.sub(f'__version__ = "{version}"', init_text, count=1),
        encoding="utf-8",
    )
    return validate_candidate_version(copy, version)


def validate_candidate_version(copy: Path, version: str) -> dict[str, str]:
    data = tomllib.loads((copy / "pyproject.toml").read_text(encoding="utf-8"))
    project_version = str(data.get("project", {}).get("version", ""))
    init_text = (copy / "src" / "meta_flow" / "__init__.py").read_text(encoding="utf-8")
    init_match = INIT_VERSION_RE.findall(init_text)
    init_version = init_match[0] if len(init_match) == 1 else ""
    if project_version != version:
        raise ValueError(
            f"版本门不通过: pyproject.toml={project_version!r}，期望 {version!r}"
        )
    if init_version != version:
        raise ValueError(
            f"版本门不通过: __init__.py={init_version!r}，期望 {version!r}"
        )
    return {"pyproject": project_version, "init": init_version}


def assert_version_only_edits(copy: Path, version: str) -> dict[str, Any]:
    """确认构建副本相对工作树只改了版本源与工具元数据两处版本行。"""
    original_pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    original_init = (REPO_ROOT / "src" / "meta_flow" / "__init__.py").read_text(
        encoding="utf-8"
    )
    expected_pyproject = PYPROJECT_VERSION_RE.sub(
        f'version = "{version}"', original_pyproject, count=1
    )
    expected_init = INIT_VERSION_RE.sub(
        f'__version__ = "{version}"', original_init, count=1
    )
    actual_pyproject = (copy / "pyproject.toml").read_text(encoding="utf-8")
    actual_init = (copy / "src" / "meta_flow" / "__init__.py").read_text(
        encoding="utf-8"
    )
    if actual_pyproject != expected_pyproject:
        raise ValueError("构建副本 pyproject.toml 超出允许的版本行同步")
    if actual_init != expected_init:
        raise ValueError("构建副本 __init__.py 超出允许的版本行同步")
    for rel in ("delivery.yaml", "RELEASE-NOTES.md"):
        src = REPO_ROOT / rel
        dst = copy / rel
        if src.is_file() and dst.is_file() and _sha256(src) != _sha256(dst):
            raise ValueError(f"构建副本不得同步发布元数据: {rel}")
    return {"version": version, "synced": ["pyproject.toml", "src/meta_flow/__init__.py"]}


# ---------------------------------------------------------------------------
# 离线构建与隔离安装
# ---------------------------------------------------------------------------


@dataclass
class BuildOutcome:
    wheel: Path
    out_dir: Path
    log: str
    command: list[str]
    python: str
    cache: str | None


def build_candidate_wheel(
    copy: Path,
    out_dir: Path,
    version: str,
    *,
    work_home: Path,
) -> BuildOutcome:
    """在干净副本同步版本并离线构建 wheel；拒绝不干净/源码树路径。"""
    assert_clean_copy(copy)
    sync_candidate_version(copy, version)
    uv = _uv_binary()
    python = _select_python()
    work_home.mkdir(parents=True, exist_ok=True)
    env = _isolated_env(work_home, uv)
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        uv,
        "build",
        "--offline",
        "--wheel",
        "--python",
        str(python),
        "--out-dir",
        str(out_dir),
        str(copy),
    ]
    outcome = _run_checked(cmd, cwd=copy, env=env)
    wheels = sorted(out_dir.glob(f"meta_flow-{version}-*.whl"))
    if len(wheels) != 1:
        raise RuntimeError(
            f"期望恰好 1 个候选 wheel，实际: {[p.name for p in wheels]}"
        )
    return BuildOutcome(
        wheel=wheels[0],
        out_dir=out_dir,
        log=_log_record("uv build", outcome),
        command=cmd,
        python=str(python),
        cache=env.get("UV_CACHE_DIR"),
    )


def install_candidate(
    wheel: Path,
    work: Path,
    home: Path,
    *,
    python: Path | None = None,
) -> dict[str, Any]:
    """在临时 venv 与隔离 HOME 下离线安装候选 wheel。"""
    uv = _uv_binary()
    python = python or _select_python()
    cache = _uv_cache_dir(uv)
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["UV_OFFLINE"] = "1"
    env["UV_NO_PROGRESS"] = "1"
    env["UV_PYTHON_DOWNLOADS"] = "never"
    env.pop("PYTHONPATH", None)
    if cache is not None:
        env["UV_CACHE_DIR"] = str(cache)
    venv = work / "venv"
    venv_outcome = _run_checked(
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
    install_outcome = _run_checked(
        [
            uv,
            "pip",
            "install",
            "--offline",
            "--python",
            str(py),
            str(wheel),
        ],
        env=env,
    )
    meta_home = home / ".meta-flow"
    runtime_env = dict(env)
    runtime_env["META_FLOW_HOME"] = str(meta_home)
    runtime_env["PATH"] = f"{venv / 'bin'}:{env.get('PATH', '')}"
    return {
        "venv": venv,
        "python": py,
        "mf": venv / "bin" / "mf",
        "home": home,
        "meta_home": meta_home,
        "env": runtime_env,
        "log": _log_record("uv venv", venv_outcome)
        + _log_record("uv pip install", install_outcome),
    }


# ---------------------------------------------------------------------------
# wheel 清单与验证
# ---------------------------------------------------------------------------


def _parse_entry_points(text: str) -> dict[str, dict[str, str]]:
    sections: dict[str, dict[str, str]] = {}
    current: str | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1]
            sections.setdefault(current, {})
            continue
        if current is not None and "=" in line:
            key, value = line.split("=", 1)
            sections[current][key.strip()] = value.strip()
    return sections


def _expected_wheel_entries(repo: Path = REPO_ROOT) -> dict[str, Any]:
    src = repo / "src" / "meta_flow"
    expected_files: dict[str, Path] = {}
    for path in sorted(src.rglob("*.py")):
        rel = path.relative_to(src)
        if "__pycache__" in rel.parts:
            continue
        expected_files[f"meta_flow/{rel.as_posix()}"] = path
    standards: dict[str, Path] = {}
    for path in sorted((repo / "templates" / "standards").glob("*.md")):
        key = f"meta_flow/_standards/{path.name}"
        standards[key] = path
        expected_files[key] = path
    schemas: dict[str, Path] = {}
    for path in sorted((repo / "templates" / "schemas").glob("*.json")):
        key = f"meta_flow/_schemas/{path.name}"
        schemas[key] = path
        expected_files[key] = path
    return {
        "files": expected_files,
        "standards": standards,
        "schemas": schemas,
    }


def verify_wheel(
    wheel: Path,
    expected_version: str,
    *,
    repo: Path = REPO_ROOT,
) -> dict[str, Any]:
    """校验候选 wheel 的版本、入口、十个子包、资源与隔离清单。"""
    errors: list[str] = []
    wheel = Path(wheel)
    if not wheel.is_file():
        raise WheelVerificationError([f"wheel 不存在: {wheel}"])
    if not wheel.name.startswith(f"meta_flow-{expected_version}-"):
        errors.append(
            f"wheel 文件名版本不匹配: {wheel.name}，期望 {expected_version}"
        )
    try:
        with zipfile.ZipFile(wheel) as zf:
            names = zf.namelist()
            metadata_names = [
                name
                for name in names
                if name.startswith("meta_flow-") and name.endswith(".dist-info/METADATA")
            ]
            entry_names = [
                name
                for name in names
                if name.startswith("meta_flow-") and name.endswith(".dist-info/entry_points.txt")
            ]
            metadata_bytes = zf.read(metadata_names[0]) if len(metadata_names) == 1 else b""
            entry_text = zf.read(entry_names[0]).decode("utf-8") if len(entry_names) == 1 else ""
            init_text = (
                zf.read("meta_flow/__init__.py").decode("utf-8")
                if "meta_flow/__init__.py" in names
                else ""
            )
            standards_present = sorted(
                name.rsplit("/", 1)[1]
                for name in names
                if name.startswith("meta_flow/_standards/")
            )
            schemas_present = sorted(
                name.rsplit("/", 1)[1]
                for name in names
                if name.startswith("meta_flow/_schemas/")
            )
            records = [name for name in names if name.endswith(".dist-info/RECORD")]
    except zipfile.BadZipFile as exc:
        raise WheelVerificationError([f"wheel 无法读取: {exc}"]) from exc

    if len(metadata_names) != 1:
        errors.append(f"dist-info/METADATA 数量异常: {len(metadata_names)}")
        meta_name, meta_version = "", ""
    else:
        message = BytesParser(policy=email_policy).parsebytes(metadata_bytes)
        meta_name = str(message.get("Name", ""))
        meta_version = str(message.get("Version", ""))
    if meta_name != "meta-flow":
        errors.append(f"发行包名不匹配: {meta_name!r}")
    if meta_version != expected_version:
        errors.append(
            f"候选版本不匹配: METADATA Version={meta_version!r}，期望 {expected_version!r}"
        )
    if len(records) != 1:
        errors.append(f"dist-info/RECORD 数量异常: {len(records)}")

    sections = _parse_entry_points(entry_text)
    script_value = sections.get("console_scripts", {}).get(EXPECTED_SCRIPT[0])
    if script_value != EXPECTED_SCRIPT[1]:
        errors.append(
            f"缺少 CLI 入口: console_scripts[{EXPECTED_SCRIPT[0]}]={script_value!r}，"
            f"期望 {EXPECTED_SCRIPT[1]!r}"
        )

    expected = _expected_wheel_entries(repo)
    name_set = set(names)
    for rel in sorted(expected["files"]):
        if rel not in name_set:
            errors.append(f"缺少分发文件: {rel}")
    for pkg, short in zip(R5_PACKAGES, WHEEL_PACKAGE_DIRS, strict=True):
        init_name = f"meta_flow/{short}/__init__.py"
        if init_name not in name_set:
            errors.append(f"缺少 R5 子包: {pkg}")
    for name in REQUIRED_STANDARDS:
        if not any(n == f"meta_flow/_standards/{name}" for n in names):
            errors.append(f"缺少标准资源: meta_flow/_standards/{name}")
    for name in REQUIRED_SCHEMAS:
        if not any(n == f"meta_flow/_schemas/{name}" for n in names):
            errors.append(f"缺少 schema 资源: meta_flow/_schemas/{name}")

    init_versions = INIT_VERSION_RE.findall(init_text)
    init_version = init_versions[0] if len(init_versions) == 1 else ""
    if init_version != expected_version:
        errors.append(
            f"wheel 内 __version__ 不匹配: {init_version!r}，期望 {expected_version!r}"
        )

    for name in names:
        parts = name.split("/")
        if any(part in FORBIDDEN_WHEEL_PARTS for part in parts):
            errors.append(f"wheel 混入临时/敏感路径: {name}")
        if name.startswith(("build/", "dist/")) or name.endswith((".pyc", ".pyo")):
            errors.append(f"wheel 混入构建缓存: {name}")
        if "/site-packages/" in name or name.startswith("/"):
            errors.append(f"wheel 包含非法路径: {name}")

    if errors:
        raise WheelVerificationError(errors)

    return {
        "wheel": str(wheel),
        "filename": wheel.name,
        "size": wheel.stat().st_size,
        "sha256": _sha256(wheel),
        "name": meta_name,
        "version": meta_version,
        "init_version": init_version,
        "entry_points": sections,
        "file_count": len(names),
        "r5_packages": list(R5_PACKAGES),
        "standards_required": list(REQUIRED_STANDARDS),
        "standards_present": standards_present,
        "schemas_required": list(REQUIRED_SCHEMAS),
        "schemas_present": schemas_present,
        "expected_file_count": len(expected["files"]),
        "files": sorted(names),
    }


def _rewrite_wheel(
    src: Path,
    dst: Path,
    *,
    drop: Any = None,
    replace: dict[str, bytes] | None = None,
    rename: Path | None = None,
) -> Path:
    """生成负向 wheel 副本（只写入测试临时目录）。"""
    target = rename or dst
    target.parent.mkdir(parents=True, exist_ok=True)
    replace = replace or {}
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(
        target, "w", compression=zipfile.ZIP_DEFLATED
    ) as zout:
        for info in zin.infolist():
            if drop and drop(info.filename):
                continue
            data = replace.get(info.filename, zin.read(info.filename))
            zout.writestr(info, data)
    return target


# ---------------------------------------------------------------------------
# 已安装 wheel 的公开入口与资源检查
# ---------------------------------------------------------------------------


_INSPECT_CODE = r"""
import importlib
import importlib.metadata as metadata
import json
import sys

import meta_flow
from meta_flow import global_store, templates

mods = {}
for name in %(packages)r:
    mod = importlib.import_module(name)
    mods[name] = {
        "file": getattr(mod, "__file__", None),
        "all_count": len(getattr(mod, "__all__", []) or []),
    }

standards = templates.standards_files()
schemas = global_store.schema_files()
schema_json = json.loads(schemas["review-verdict.json"])
dist = metadata.distribution("meta-flow")
direct_url = dist.read_text("direct_url.json")
print(json.dumps({
    "meta_flow_file": meta_flow.__file__,
    "version": meta_flow.__version__,
    "dist_version": metadata.version("meta-flow"),
    "entry_points": sorted(
        (ep.name, ep.value, ep.group)
        for ep in metadata.entry_points()
        if ep.group == "console_scripts" and ep.name == "mf"
    ),
    "modules": mods,
    "standards_keys": sorted(standards),
    "standards_required_present": sorted(%(standards)r),
    "schemas_keys": sorted(schemas),
    "schema_verdicts": sorted(schema_json.get("properties", {}).get("verdict", {}).get("enum", [])),
    "sys_path": sys.path,
    "direct_url": direct_url,
}, ensure_ascii=False, sort_keys=True))
"""


def inspect_installed(candidate: CandidateEnv) -> dict[str, Any]:
    code = _INSPECT_CODE % {
        "packages": list(R5_PACKAGES),
        "standards": list(REQUIRED_STANDARDS),
    }
    outcome = _run_checked(
        [str(candidate.python), "-c", code],
        cwd=candidate.home,
        env=candidate.env,
        timeout=120,
    )
    lines = [line for line in outcome["stdout"].splitlines() if line.strip()]
    if len(lines) != 1:
        raise RuntimeError(f"安装环境检查输出异常: {outcome['stdout']!r}")
    return json.loads(lines[0])


def assert_isolated_module(module_file: str | Path, site_packages: Path) -> None:
    path = Path(module_file).resolve()
    site = site_packages.resolve()
    repo = REPO_ROOT.resolve()
    if site not in path.parents:
        raise CleanCopyError(f"模块未从隔离 venv 加载: {path}（期望位于 {site} 下）")
    if path == repo or repo in path.parents:
        raise CleanCopyError(f"模块路径指向源码工作区: {path}")


# ---------------------------------------------------------------------------
# fixture 与报告
# ---------------------------------------------------------------------------


@dataclass
class CandidateEnv:
    work: Path
    copy: Path
    wheel: Path
    build_log: str
    build_command: list[str]
    install_log: str
    venv: Path
    python: Path
    mf: Path
    home: Path
    meta_home: Path
    env: dict[str, str]
    site_packages: Path
    clean_report: dict[str, Any]
    snapshot_before: dict[str, str]
    snapshot_after_build: dict[str, str]
    python_interpreter: str
    uv_cache: str | None
    extra: dict[str, Any] = field(default_factory=dict)


def _retain_dirs(request: pytest.FixtureRequest) -> tuple[Path | None, Path | None]:
    """返回 (报告/日志保留目录, wheel 保留目录)。"""
    explicit = os.environ.get("MF_R5_KEEP_WHEEL_DIR")
    basetemp = getattr(request.config.option, "basetemp", None)
    report_dir = Path(basetemp) / "r5-retained" if basetemp else None
    wheel_dir = None
    if explicit:
        report_dir = Path(explicit)
        wheel_dir = Path(explicit)
    return report_dir, wheel_dir


@pytest.fixture(scope="module")
def candidate_env(request: pytest.FixtureRequest) -> CandidateEnv:
    work = Path(tempfile.mkdtemp(prefix="r5-T024-S1-", dir=str(_work_root())))
    report_dir, wheel_dir = _retain_dirs(request)
    env_obj: CandidateEnv | None = None
    try:
        snapshot_before = _source_snapshot()
        copy = make_clean_copy(work / "candidate")
        clean_report = assert_clean_copy(copy)
        build = build_candidate_wheel(
            copy,
            work / "dist",
            CANDIDATE_VERSION,
            work_home=work / "build-home",
        )
        assert_version_only_edits(copy, CANDIDATE_VERSION)
        snapshot_after_build = _source_snapshot()
        home = work / "home"
        home.mkdir(parents=True, exist_ok=True)
        install = install_candidate(
            build.wheel,
            work,
            home,
            python=Path(build.python),
        )
        # 通过 venv 解释器确定真实 site-packages。
        probe_outcome = _run_checked(
            [
                str(install["python"]),
                "-c",
                "import sysconfig; print(sysconfig.get_paths()['purelib'])",
            ],
            env=install["env"],
        )
        site_packages = Path(probe_outcome["stdout"].strip())
        env_obj = CandidateEnv(
            work=work,
            copy=copy,
            wheel=build.wheel,
            build_log=build.log,
            build_command=build.command,
            install_log=install["log"],
            venv=install["venv"],
            python=install["python"],
            mf=install["mf"],
            home=home,
            meta_home=install["meta_home"],
            env=install["env"],
            site_packages=site_packages,
            clean_report=clean_report,
            snapshot_before=snapshot_before,
            snapshot_after_build=snapshot_after_build,
            python_interpreter=build.python,
            uv_cache=build.cache,
        )
        yield env_obj
    finally:
        if env_obj is not None and report_dir is not None:
            report_dir.mkdir(parents=True, exist_ok=True)
            if wheel_dir is not None:
                shutil.copy2(env_obj.wheel, wheel_dir / env_obj.wheel.name)
            report = env_obj.extra
            report.update(_base_report(env_obj))
            (report_dir / "report.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            (report_dir / "build.log").write_text(
                env_obj.build_log + "\n" + env_obj.install_log, encoding="utf-8"
            )
        shutil.rmtree(work, ignore_errors=True)


def _base_report(candidate: CandidateEnv) -> dict[str, Any]:
    wheel_report: dict[str, Any]
    try:
        wheel_report = verify_wheel(
            candidate.wheel, CANDIDATE_VERSION, repo=candidate.copy
        )
        wheel_report.pop("files", None)
    except WheelVerificationError as exc:
        wheel_report = {"errors": exc.errors}
    return {
        "candidate_version": CANDIDATE_VERSION,
        "workdir": str(candidate.work),
        "copy": str(candidate.copy),
        "clean_copy": candidate.clean_report,
        "python": candidate.python_interpreter,
        "uv_cache": candidate.uv_cache,
        "build_command": candidate.build_command,
        "wheel_report": wheel_report,
        "source_snapshot_before": candidate.snapshot_before,
        "source_snapshot_after_build": candidate.snapshot_after_build,
    }


# ---------------------------------------------------------------------------
# N1 分发完整：test_packages
# ---------------------------------------------------------------------------


def test_packages(candidate_env: CandidateEnv) -> None:
    """N1：十个 R5 子包与关键资源齐全；缺任一子包/资源可检出并拒绝。"""
    wheel = candidate_env.wheel
    report = verify_wheel(wheel, CANDIDATE_VERSION, repo=candidate_env.copy)
    assert report["name"] == "meta-flow"
    assert report["version"] == CANDIDATE_VERSION
    assert set(report["r5_packages"]) == set(R5_PACKAGES)
    for pkg, short in zip(R5_PACKAGES, WHEEL_PACKAGE_DIRS, strict=True):
        assert f"meta_flow/{short}/__init__.py" in report["files"], pkg
    for name in REQUIRED_STANDARDS:
        assert f"meta_flow/_standards/{name}" in report["files"], name
    for name in REQUIRED_SCHEMAS:
        assert f"meta_flow/_schemas/{name}" in report["files"], name

    # 真实安装后：十模块可导入、资源可读取、公开入口可调用。
    installed = inspect_installed(candidate_env)
    assert_isolated_module(installed["meta_flow_file"], candidate_env.site_packages)
    assert installed["version"] == CANDIDATE_VERSION
    assert installed["dist_version"] == CANDIDATE_VERSION
    for pkg in R5_PACKAGES:
        assert pkg in installed["modules"], pkg
        assert installed["modules"][pkg]["file"], pkg
        assert installed["modules"][pkg]["all_count"] > 0, pkg
    assert set(REQUIRED_STANDARDS) <= set(installed["standards_keys"])
    assert set(REQUIRED_SCHEMAS) <= set(installed["schemas_keys"])
    assert "PASS" in installed["schema_verdicts"]
    assert [list(item) for item in installed["entry_points"]] == [
        ["mf", "meta_flow.cli:main", "console_scripts"]
    ]

    # 公开入口：mf --version / mf bootstrap / python -m meta_flow.inventory。
    version_out = _run_checked(
        [str(candidate_env.mf), "--version"],
        cwd=candidate_env.home,
        env=candidate_env.env,
    )
    assert version_out["stdout"].strip() == f"mf {CANDIDATE_VERSION}"
    bootstrap_out = _run_checked(
        [str(candidate_env.mf), "bootstrap"],
        cwd=candidate_env.home,
        env=candidate_env.env,
    )
    assert "全局模板库" in bootstrap_out["stdout"]
    schema_copy = candidate_env.meta_home / "schemas" / "review-verdict.json"
    assert schema_copy.is_file()
    with zipfile.ZipFile(wheel) as zf:
        assert schema_copy.read_text(encoding="utf-8") == zf.read(
            "meta_flow/_schemas/review-verdict.json"
        ).decode("utf-8")
    for name in REQUIRED_STANDARDS:
        copied = candidate_env.meta_home / "templates" / "standards" / name
        assert copied.is_file(), name
        assert copied.read_text(encoding="utf-8").strip(), name
    inventory_help = _run_checked(
        [str(candidate_env.python), "-m", "meta_flow.inventory", "--help"],
        cwd=candidate_env.home,
        env=candidate_env.env,
    )
    assert "inspect" in inventory_help["stdout"]

    # 负向：缺任一 R5 子包（逐个构造缺包 wheel 清单）。
    neg_dir = candidate_env.work / "negative"
    canonical_name = f"meta_flow-{CANDIDATE_VERSION}-py3-none-any.whl"
    negative_missing_packages: dict[str, list[str]] = {}
    for pkg, short in zip(R5_PACKAGES, WHEEL_PACKAGE_DIRS, strict=True):
        broken = _rewrite_wheel(
            wheel,
            neg_dir / f"missing-{short}" / canonical_name,
            drop=lambda name, prefix=f"meta_flow/{short}/": name.startswith(prefix),
        )
        try:
            verify_wheel(broken, CANDIDATE_VERSION, repo=candidate_env.copy)
        except WheelVerificationError as exc:
            assert any("缺少 R5 子包" in err or "缺少分发文件" in err for err in exc.errors), exc.errors
            negative_missing_packages[pkg] = exc.errors
        else:  # pragma: no cover - 失败即缺陷
            raise AssertionError(f"缺少子包 {pkg} 未被检出")

    # 负向：缺任一关键资源（标准/schema）逐个检出。
    negative_missing_resources: dict[str, list[str]] = {}
    for key in [f"meta_flow/_standards/{n}" for n in REQUIRED_STANDARDS] + [
        f"meta_flow/_schemas/{n}" for n in REQUIRED_SCHEMAS
    ]:
        safe = key.replace("/", "_")
        broken = _rewrite_wheel(
            wheel,
            neg_dir / f"missing-{safe}" / canonical_name,
            drop=lambda name, target=key: name == target,
        )
        try:
            verify_wheel(broken, CANDIDATE_VERSION, repo=candidate_env.copy)
        except WheelVerificationError as exc:
            assert any("缺少" in err for err in exc.errors), exc.errors
            negative_missing_resources[key] = exc.errors
        else:  # pragma: no cover - 失败即缺陷
            raise AssertionError(f"缺少资源 {key} 未被检出")

    # 负向真实构建：副本缺关键 schema 资源 → 构建产物校验拒绝。
    with _temp_workdir() as work:
        copy = make_clean_copy(work / "candidate")
        (copy / "templates" / "schemas" / "review-verdict.json").unlink()
        build = build_candidate_wheel(
            copy, work / "dist", CANDIDATE_VERSION, work_home=work / "build-home"
        )
        try:
            verify_wheel(build.wheel, CANDIDATE_VERSION, repo=candidate_env.copy)
        except WheelVerificationError as exc:
            assert any("review-verdict.json" in err for err in exc.errors), exc.errors
            real_missing_schema = exc.errors
        else:  # pragma: no cover - 失败即缺陷
            raise AssertionError("真实构建缺 schema 资源未被检出")

    # 负向真实构建：副本缺任一 R5 子包目录 → 构建或校验必须拒绝。
    with _temp_workdir() as work:
        copy = make_clean_copy(work / "candidate")
        shutil.rmtree(copy / "src" / "meta_flow" / "state_store")
        build_error: list[str] = []
        try:
            build = build_candidate_wheel(
                copy, work / "dist", CANDIDATE_VERSION, work_home=work / "build-home"
            )
            try:
                verify_wheel(build.wheel, CANDIDATE_VERSION, repo=candidate_env.copy)
            except WheelVerificationError as exc:
                build_error = exc.errors
        except RuntimeError as exc:
            build_error = [str(exc)]
        assert build_error, "缺少 R5 子包目录未被构建或校验拒绝"
        real_missing_package = build_error

    # 负向运行时资源：缺 schema/标准资源时 bootstrap/模板加载 fail-closed。
    installed_meta = Path(installed["meta_flow_file"]).parent
    broken_schema = candidate_env.work / "broken-schema" / "meta_flow"
    shutil.copytree(installed_meta, broken_schema)
    (broken_schema / "_schemas" / "review-verdict.json").unlink()
    broken_env = dict(candidate_env.env)
    broken_env["PYTHONPATH"] = str(broken_schema.parent)
    broken_env["META_FLOW_HOME"] = str(candidate_env.work / "broken-home")
    schema_fail = _run(
        [
            str(candidate_env.python),
            "-c",
            "import meta_flow; from meta_flow import global_store; "
            f"assert meta_flow.__file__.startswith({str(broken_schema)!r}); "
            "global_store.bootstrap()",
        ],
        cwd=candidate_env.home,
        env=broken_env,
    )
    assert schema_fail.get("rc") != 0, schema_fail
    assert "缺少 schema 资源" in schema_fail.get("stderr", ""), schema_fail
    assert "review-verdict.json" in schema_fail.get("stderr", ""), schema_fail

    broken_standards = candidate_env.work / "broken-standards" / "meta_flow"
    shutil.copytree(installed_meta, broken_standards)
    (broken_standards / "_standards" / "SECURITY.md").unlink()
    standards_env = dict(broken_env)
    standards_env["PYTHONPATH"] = str(broken_standards.parent)
    standards_env["META_FLOW_HOME"] = str(candidate_env.work / "broken-home-2")
    standards_fail = _run(
        [str(candidate_env.python), "-c", "import meta_flow.templates"],
        cwd=candidate_env.home,
        env=standards_env,
    )
    assert standards_fail.get("rc") != 0, standards_fail
    assert (
        "缺少标准模板" in standards_fail.get("stderr", "")
        or "SECURITY.md" in standards_fail.get("stderr", "")
    ), standards_fail

    candidate_env.extra["packages"] = {
        "wheel": report,
        "installed": {
            key: installed[key]
            for key in (
                "meta_flow_file",
                "version",
                "dist_version",
                "entry_points",
                "modules",
                "standards_keys",
                "schemas_keys",
                "schema_verdicts",
                "sys_path",
                "direct_url",
            )
        },
        "negative_missing_packages": negative_missing_packages,
        "negative_missing_resources": negative_missing_resources,
        "real_missing_schema": real_missing_schema,
        "real_missing_package": real_missing_package,
        "schema_fail_stderr": schema_fail.get("stderr"),
        "standards_fail_stderr": standards_fail.get("stderr"),
    }


# ---------------------------------------------------------------------------
# N2 来源隔离：test_isolation
# ---------------------------------------------------------------------------


def test_isolation(candidate_env: CandidateEnv) -> None:
    """N2：副本/安装不指向源码、不混入旧构建缓存；排除临时与敏感文件。"""
    copy = candidate_env.copy
    assert copy.resolve() != REPO_ROOT.resolve()
    assert REPO_ROOT.resolve() not in copy.resolve().parents
    assert all(candidate_env.build_command)
    assert str(copy) in candidate_env.build_command
    assert str(REPO_ROOT) not in candidate_env.build_command
    assert "--offline" in candidate_env.build_command
    assert candidate_env.env["UV_OFFLINE"] == "1"
    assert "--offline" in candidate_env.install_log
    assert candidate_env.env["HOME"] == str(candidate_env.home)
    assert candidate_env.meta_home.is_relative_to(candidate_env.work)

    # 副本含未跟踪 R5 源文件，且构建前不含临时/敏感/旧构建目录。
    r5_presence = _r5_package_dirs(copy)
    assert all(r5_presence.values()), r5_presence
    prebuild_top = set(candidate_env.clean_report["top_level"])
    for forbidden in (
        ".git",
        ".venv",
        "build",
        "dist",
        "meta_flow.egg-info",
        ".meta-flow",
        ".claude",
        ".codex",
        ".pytest_cache",
        ".ruff_cache",
        "__pycache__",
    ):
        assert forbidden not in prebuild_top, forbidden
    # 构建后只允许临时副本内由本次构建生成的 build/egg-info，不得带回源工作区排除项。
    for forbidden in (".git", ".venv", ".meta-flow", ".claude", ".codex", ".pytest_cache"):
        assert not (copy / forbidden).exists(), forbidden
    assert (copy / "build").is_dir()  # 本次构建在隔离副本内生成

    # wheel 内容逐字节来自构建副本（证明含未跟踪 R5 模块而非旧构建缓存）。
    expected = _expected_wheel_entries(copy)
    with zipfile.ZipFile(candidate_env.wheel) as zf:
        names = set(zf.namelist())
        for rel, source_path in expected["files"].items():
            assert rel in names, rel
            assert zf.read(rel) == source_path.read_bytes(), rel
            if rel == "meta_flow/__init__.py":
                assert INIT_VERSION_RE.findall(zf.read(rel).decode("utf-8")) == [
                    CANDIDATE_VERSION
                ]
        assert not any(
            name.startswith(("build/", "dist/")) or "__pycache__" in name for name in names
        )

    # 安装隔离：模块从临时 venv 加载，sys.path 不含工作区或源码路径。
    installed = inspect_installed(candidate_env)
    assert_isolated_module(installed["meta_flow_file"], candidate_env.site_packages)
    sys_paths = [Path(p).resolve() for p in installed["sys_path"] if p]
    repo = REPO_ROOT.resolve()
    assert all(repo not in path.parents and path != repo for path in sys_paths), sys_paths
    assert installed["direct_url"] is None or str(REPO_ROOT) not in str(
        installed["direct_url"]
    )
    assert candidate_env.mf.is_file()
    mf_resolved = candidate_env.mf.resolve()
    assert candidate_env.venv.resolve() in mf_resolved.parents
    assert not any(
        repo == p or repo in p.parents or p == repo / ".venv"
        for p in (candidate_env.home, candidate_env.meta_home, candidate_env.venv)
    )

    # 负向：不干净/指向源码的副本必须拒绝。
    negative_checks: dict[str, str] = {}
    with _temp_workdir() as work:
        try:
            assert_clean_copy(REPO_ROOT)
        except CleanCopyError as exc:
            negative_checks["source_workspace"] = str(exc)
        else:  # pragma: no cover - 失败即缺陷
            raise AssertionError("直接指向源码工作区的副本未被拒绝")

        sample = work / "sample"
        sample.mkdir()
        for rel in (
            "pyproject.toml",
            "README.md",
            "LICENSE",
            "src/meta_flow/__init__.py",
            "templates/standards/SECURITY.md",
            "templates/schemas/review-verdict.json",
        ):
            path = sample / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x\n", encoding="utf-8")
        assert_clean_copy(sample)
        for rel, label in (
            ("build/lib/meta_flow/__init__.py", "stale_build"),
            ("dist/meta_flow-1.3.8-py3-none-any.whl", "stale_dist"),
            ("meta_flow.egg-info/PKG-INFO", "stale_egg_info"),
            (".venv/pyvenv.cfg", "venv"),
            (".git/HEAD", "git"),
            (".meta-flow/install.yaml", "meta_flow_dir"),
            (".claude/settings.json", "claude_dir"),
            (".codex/hooks.json", "codex_dir"),
            ("src/meta_flow/__pycache__/x.pyc", "pycache"),
            (".env", "dotenv"),
            ("credentials.json", "credentials"),
        ):
            bad = work / f"bad-{label}"
            shutil.copytree(sample, bad)
            target = bad / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("bad\n", encoding="utf-8")
            try:
                assert_clean_copy(bad)
            except CleanCopyError as exc:
                negative_checks[label] = str(exc)
            else:  # pragma: no cover - 失败即缺陷
                raise AssertionError(f"不干净副本 {label} 未被拒绝")

        # 构建入口同样拒绝指向源码/混入旧构建缓存的路径。
        try:
            build_candidate_wheel(
                REPO_ROOT, work / "dist", CANDIDATE_VERSION, work_home=work / "home"
            )
        except CleanCopyError as exc:
            negative_checks["build_source_workspace"] = str(exc)
        else:  # pragma: no cover - 失败即缺陷
            raise AssertionError("构建入口指向源码工作区未被拒绝")

        stale = work / "stale-copy"
        shutil.copytree(sample, stale)
        (stale / "build" / "lib").mkdir(parents=True)
        (stale / "build" / "lib" / "meta_flow").mkdir()
        (stale / "build" / "lib" / "meta_flow" / "__init__.py").write_text(
            "stale\n", encoding="utf-8"
        )
        try:
            build_candidate_wheel(
                stale, work / "dist2", CANDIDATE_VERSION, work_home=work / "home2"
            )
        except CleanCopyError as exc:
            negative_checks["build_stale_cache"] = str(exc)
        else:  # pragma: no cover - 失败即缺陷
            raise AssertionError("混入旧构建缓存的副本未被构建入口拒绝")

    # 负向：隔离导入检查会拒绝源码工作区路径。
    try:
        assert_isolated_module(REPO_ROOT / "src" / "meta_flow" / "__init__.py",
                               candidate_env.site_packages)
    except CleanCopyError as exc:
        negative_checks["import_from_source"] = str(exc)
    else:  # pragma: no cover - 失败即缺陷
        raise AssertionError("源码工作区路径未被隔离检查拒绝")

    candidate_env.extra["isolation"] = {
        "clean_copy": candidate_env.clean_report,
        "r5_presence": r5_presence,
        "sys_path": installed["sys_path"],
        "meta_flow_file": installed["meta_flow_file"],
        "site_packages": str(candidate_env.site_packages),
        "negative_checks": negative_checks,
    }


# ---------------------------------------------------------------------------
# N3 版本与入口：test_version
# ---------------------------------------------------------------------------


def test_version(candidate_env: CandidateEnv) -> None:
    """N3：候选版本一致、CLI 入口存在；旧 1.3.8 轮子只读核对。"""
    wheel = candidate_env.wheel
    report = verify_wheel(wheel, CANDIDATE_VERSION, repo=candidate_env.copy)
    assert report["version"] == CANDIDATE_VERSION
    assert report["init_version"] == CANDIDATE_VERSION
    assert report["entry_points"]["console_scripts"]["mf"] == "meta_flow.cli:main"

    installed = inspect_installed(candidate_env)
    assert installed["version"] == CANDIDATE_VERSION
    assert installed["dist_version"] == CANDIDATE_VERSION
    assert [list(item) for item in installed["entry_points"]] == [
        ["mf", "meta_flow.cli:main", "console_scripts"]
    ]
    version_out = _run_checked(
        [str(candidate_env.mf), "--version"],
        cwd=candidate_env.home,
        env=candidate_env.env,
    )
    assert version_out["stdout"].strip() == f"mf {CANDIDATE_VERSION}"

    # 正式工作树版本与发布元数据未被构建流程改写（仅临时副本同步）。
    assert candidate_env.snapshot_before == candidate_env.snapshot_after_build
    assert_version_only_edits(candidate_env.copy, CANDIDATE_VERSION)
    pyproject_after = tomllib.loads(
        (candidate_env.copy / "pyproject.toml").read_text(encoding="utf-8")
    )
    assert pyproject_after["project"]["version"] == CANDIDATE_VERSION
    worktree_data = tomllib.loads(
        (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    worktree_version = str(worktree_data.get("project", {}).get("version", ""))
    for rel in ("delivery.yaml", "RELEASE-NOTES.md"):
        src = REPO_ROOT / rel
        dst = candidate_env.copy / rel
        if src.is_file():
            assert dst.is_file() and _sha256(dst) == _sha256(src), rel

    # 版本门负向：隔离副本显式构造旧版本基线后只同步一处，两处不一致必须拒绝；
    # 两处同步到候选版本时必须通过（不依赖工作树当前版本）。
    gate_results: dict[str, str] = {}
    with _temp_workdir() as work:
        gate_copy = work / "gate"
        (gate_copy / "src" / "meta_flow").mkdir(parents=True)
        shutil.copy2(REPO_ROOT / "pyproject.toml", gate_copy / "pyproject.toml")
        shutil.copy2(
            REPO_ROOT / "src" / "meta_flow" / "__init__.py",
            gate_copy / "src" / "meta_flow" / "__init__.py",
        )
        baseline = sync_candidate_version(gate_copy, OLD_WHEEL_VERSION)
        assert baseline == {
            "pyproject": OLD_WHEEL_VERSION,
            "init": OLD_WHEEL_VERSION,
        }
        text = (gate_copy / "pyproject.toml").read_text(encoding="utf-8")
        (gate_copy / "pyproject.toml").write_text(
            PYPROJECT_VERSION_RE.sub(
                f'version = "{CANDIDATE_VERSION}"', text, count=1
            ),
            encoding="utf-8",
        )
        try:
            validate_candidate_version(gate_copy, CANDIDATE_VERSION)
        except ValueError as exc:
            assert "版本门不通过" in str(exc) and "__init__.py" in str(exc), exc
            gate_results["only_pyproject_synced"] = str(exc)
        else:  # pragma: no cover - 失败即缺陷
            raise AssertionError("只同步 pyproject 未触发版本门拒绝")

        gate_copy2 = work / "gate2"
        (gate_copy2 / "src" / "meta_flow").mkdir(parents=True)
        shutil.copy2(REPO_ROOT / "pyproject.toml", gate_copy2 / "pyproject.toml")
        shutil.copy2(
            REPO_ROOT / "src" / "meta_flow" / "__init__.py",
            gate_copy2 / "src" / "meta_flow" / "__init__.py",
        )
        baseline2 = sync_candidate_version(gate_copy2, OLD_WHEEL_VERSION)
        assert baseline2 == {
            "pyproject": OLD_WHEEL_VERSION,
            "init": OLD_WHEEL_VERSION,
        }
        init_text = (gate_copy2 / "src" / "meta_flow" / "__init__.py").read_text(
            encoding="utf-8"
        )
        (gate_copy2 / "src" / "meta_flow" / "__init__.py").write_text(
            INIT_VERSION_RE.sub(
                f'__version__ = "{CANDIDATE_VERSION}"', init_text, count=1
            ),
            encoding="utf-8",
        )
        try:
            validate_candidate_version(gate_copy2, CANDIDATE_VERSION)
        except ValueError as exc:
            assert "版本门不通过" in str(exc) and "pyproject.toml" in str(exc), exc
            gate_results["only_init_synced"] = str(exc)
        else:  # pragma: no cover - 失败即缺陷
            raise AssertionError("只同步 __init__ 未触发版本门拒绝")

        gate_copy_ok = work / "gate-ok"
        (gate_copy_ok / "src" / "meta_flow").mkdir(parents=True)
        shutil.copy2(REPO_ROOT / "pyproject.toml", gate_copy_ok / "pyproject.toml")
        shutil.copy2(
            REPO_ROOT / "src" / "meta_flow" / "__init__.py",
            gate_copy_ok / "src" / "meta_flow" / "__init__.py",
        )
        synced = sync_candidate_version(gate_copy_ok, CANDIDATE_VERSION)
        assert synced == {
            "pyproject": CANDIDATE_VERSION,
            "init": CANDIDATE_VERSION,
        }

    neg_dir = candidate_env.work / "negative-version"
    meta_name = next(
        name
        for name in report["files"]
        if name.endswith(".dist-info/METADATA")
    )
    with zipfile.ZipFile(wheel) as zf:
        metadata_text = zf.read(meta_name).decode("utf-8")
    mismatched = metadata_text.replace(
        f"Version: {CANDIDATE_VERSION}", f"Version: {OLD_WHEEL_VERSION}", 1
    )
    assert mismatched != metadata_text
    bad_version = _rewrite_wheel(
        wheel,
        neg_dir / "version-mismatch" / wheel.name,
        replace={meta_name: mismatched.encode("utf-8")},
    )
    try:
        verify_wheel(bad_version, CANDIDATE_VERSION, repo=candidate_env.copy)
    except WheelVerificationError as exc:
        assert any("候选版本不匹配" in err for err in exc.errors), exc.errors
        gate_results["version_mismatch"] = "; ".join(exc.errors)
    else:  # pragma: no cover - 失败即缺陷
        raise AssertionError("候选版本不匹配未被检出")

    entry_name = next(
        name
        for name in report["files"]
        if name.endswith(".dist-info/entry_points.txt")
    )
    _rewrite_wheel(
        wheel,
        neg_dir / "no-entry" / wheel.name,
        drop=lambda name: name == entry_name,
    )
    try:
        verify_wheel(
            neg_dir / "no-entry" / wheel.name,
            CANDIDATE_VERSION,
            repo=candidate_env.copy,
        )
    except WheelVerificationError as exc:
        assert any("缺少 CLI 入口" in err for err in exc.errors), exc.errors
        gate_results["missing_entry_points"] = "; ".join(exc.errors)
    else:  # pragma: no cover - 失败即缺陷
        raise AssertionError("缺少 CLI 入口未被检出")

    # 负向真实构建：副本移除 CLI 入口后构建 → 校验拒绝。
    with _temp_workdir() as work:
        copy = make_clean_copy(work / "candidate")
        pyproject = copy / "pyproject.toml"
        text = pyproject.read_text(encoding="utf-8")
        stripped = re.sub(r'(?m)^mf = "meta_flow\.cli:main"\n', "", text, count=1)
        assert stripped != text
        pyproject.write_text(stripped, encoding="utf-8")
        build = build_candidate_wheel(
            copy, work / "dist", CANDIDATE_VERSION, work_home=work / "build-home"
        )
        try:
            verify_wheel(build.wheel, CANDIDATE_VERSION, repo=candidate_env.copy)
        except WheelVerificationError as exc:
            assert any("缺少 CLI 入口" in err for err in exc.errors), exc.errors
            gate_results["built_without_cli_entry"] = "; ".join(exc.errors)
        else:  # pragma: no cover - 失败即缺陷
            raise AssertionError("真实构建缺 CLI 入口未被检出")

    # 旧 1.3.8 轮子：只读核对版本与内容（不改 dist）。
    old_wheel_report: dict[str, Any] = {"exists": OLD_WHEEL.is_file()}
    if OLD_WHEEL.is_file():
        old_sha_before = _sha256(OLD_WHEEL)
        with zipfile.ZipFile(OLD_WHEEL) as zf:
            old_names = sorted(zf.namelist())
            old_metadata = zf.read(
                next(n for n in old_names if n.endswith(".dist-info/METADATA"))
            ).decode("utf-8")
            old_init = zf.read("meta_flow/__init__.py").decode("utf-8")
            old_entry = zf.read(
                next(n for n in old_names if n.endswith(".dist-info/entry_points.txt"))
            ).decode("utf-8")
        old_version = re.search(r"(?m)^Version: (.+)$", old_metadata)
        assert old_version and old_version.group(1).strip() == OLD_WHEEL_VERSION
        assert INIT_VERSION_RE.findall(old_init) == [OLD_WHEEL_VERSION]
        assert _parse_entry_points(old_entry).get("console_scripts", {}).get("mf") == (
            "meta_flow.cli:main"
        )
        assert "meta_flow/_standards/SECURITY.md" in old_names
        assert "meta_flow/state_store/__init__.py" not in old_names
        assert "meta_flow/_schemas/review-verdict.json" not in old_names
        try:
            verify_wheel(OLD_WHEEL, CANDIDATE_VERSION, repo=candidate_env.copy)
        except WheelVerificationError as exc:
            assert any("候选版本不匹配" in err for err in exc.errors), exc.errors
            old_errors = exc.errors
        else:  # pragma: no cover - 失败即缺陷
            raise AssertionError("旧 1.3.8 轮子不应通过 1.5.1 候选校验")
        try:
            verify_wheel(OLD_WHEEL, OLD_WHEEL_VERSION, repo=candidate_env.copy)
        except WheelVerificationError as exc:
            assert any("缺少 R5 子包" in err for err in exc.errors), exc.errors
            old_completeness_errors = exc.errors
        else:  # pragma: no cover - 失败即缺陷
            raise AssertionError("旧 1.3.8 轮子缺少 R5 子包却通过完整校验")
        assert _sha256(OLD_WHEEL) == old_sha_before
        old_wheel_report.update(
            {
                "version": OLD_WHEEL_VERSION,
                "init_version": OLD_WHEEL_VERSION,
                "sha256": old_sha_before,
                "size": OLD_WHEEL.stat().st_size,
                "entry_point_present": True,
                "has_r5_packages": False,
                "has_schemas": False,
                "files_count": len(old_names),
                "errors_as_candidate": old_errors,
                "completeness_errors": old_completeness_errors,
                "read_only_unchanged": True,
            }
        )
    else:  # pragma: no cover - 当前环境有旧轮子
        old_wheel_report["skipped"] = "本地无 1.3.8 旧轮子"

    candidate_env.extra["version"] = {
        "wheel": {
            "filename": report["filename"],
            "version": report["version"],
            "init_version": report["init_version"],
            "entry_points": report["entry_points"],
            "sha256": report["sha256"],
        },
        "worktree_version": worktree_version,
        "worktree_unchanged": candidate_env.snapshot_before
        == candidate_env.snapshot_after_build,
        "gate_negative": gate_results,
        "old_wheel_1_3_8": old_wheel_report,
    }


def test_reusable_command_help() -> None:
    """可复用构建 CLI 提供参数说明（实际构建亦由各测试夹具执行）。"""
    outcome = _run_checked([sys.executable, __file__, "--help"], timeout=60)
    text = outcome["stdout"]
    assert "--version" in text
    assert "--out-dir" in text
    assert "--keep-wheel" in text


def test_reusable_cli_builds_and_keeps_wheel() -> None:
    """可复用构建 CLI 实际离线构建、校验并按选项保留 wheel。"""
    with _temp_workdir() as work:
        out_dir = work / "out"
        assert main(["--version", CANDIDATE_VERSION, "--out-dir", str(out_dir), "--keep-wheel"]) == 0
        wheels = sorted(out_dir.glob(f"meta_flow-{CANDIDATE_VERSION}-*.whl"))
        assert len(wheels) == 1
        verify_wheel(wheels[0], CANDIDATE_VERSION)
        build_log = out_dir / f"meta_flow-{CANDIDATE_VERSION}-build.log"
        assert build_log.is_file()
        assert "--offline" in build_log.read_text(encoding="utf-8")
        assert "--wheel" in build_log.read_text(encoding="utf-8")


def test_source_tree_schema_fallback() -> None:
    """源码树运行时 schema 资源回退可读取且为合法 JSON。"""
    from meta_flow import global_store

    schemas = global_store.schema_files()
    assert "review-verdict.json" in schemas
    data = json.loads(schemas["review-verdict.json"])
    assert "PASS" in data["properties"]["verdict"]["enum"]


# ---------------------------------------------------------------------------
# 可复用构建 CLI
# ---------------------------------------------------------------------------


def run_candidate_cli(args: argparse.Namespace) -> int:
    version = args.version
    out_dir = Path(args.out_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="r5-T024-S1-cli-", dir=str(_work_root())))
    try:
        copy = make_clean_copy(work / "candidate")
        build = build_candidate_wheel(
            copy, work / "dist", version, work_home=work / "build-home"
        )
        report = verify_wheel(build.wheel, version, repo=copy)
        report.pop("files", None)
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        if args.keep_wheel:
            target = out_dir / build.wheel.name
            shutil.copy2(build.wheel, target)
            print(f"wheel: {target}")
            print(f"sha256: {_sha256(target)}")
        (out_dir / f"meta_flow-{version}-build.log").write_text(
            build.log, encoding="utf-8"
        )
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="在干净临时副本离线构建并校验 meta-flow 候选 wheel"
    )
    parser.add_argument("--version", default=CANDIDATE_VERSION, help="候选版本号")
    parser.add_argument(
        "--out-dir",
        default="/var/tmp/meta-flow-candidate",
        help="输出/保留目录",
    )
    parser.add_argument(
        "--keep-wheel",
        action="store_true",
        help="将校验通过的 wheel 复制到 --out-dir",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    return run_candidate_cli(args)


if __name__ == "__main__":
    raise SystemExit(main())

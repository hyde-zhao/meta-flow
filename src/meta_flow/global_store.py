"""全局模板库与 meta-flow 源码维护。"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from . import __version__, template_sync, templates

DEFAULT_REPO_URL = "git@github.com:hyde-zhao/meta-flow.git"
# R3-P4-T054：新增按 project_kind 渲染的 maintainer 变体模板，提升模板版本，
# 让旧安装的 doctor/升级能识别模板落后（DP-R3-P4-1.3.3 §B.1）。
TEMPLATE_VERSION = "2026-12-09.1"


class GlobalStoreError(Exception):
    """全局模板库或源码操作失败。"""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


def global_home() -> Path:
    """返回全局模板库目录；测试可用 META_FLOW_HOME 覆盖。"""
    raw = os.environ.get("META_FLOW_HOME")
    if raw:
        return Path(raw).expanduser().resolve()
    return (Path.home() / ".meta-flow").resolve()


# 随包分发的 JSON schema 资源；缺任一必需项必须失败而不是静默跳过。
REQUIRED_SCHEMAS = ("review-verdict.json",)


def schema_files() -> dict[str, str]:
    """读取随包分发的 schema 资源；源码树回退 ``templates/schemas``。

    与 ``templates.standards_files`` 一致：构建时把 ``templates/schemas``
    映射到包内的 ``meta_flow/_schemas``。安装在 wheel 中时只认可包内副本；
    缺必需 schema 时抛出 :class:`GlobalStoreError`，避免 bootstrap 静默跳过。
    """
    package = Path(__file__).resolve().parent
    directory = package / "_schemas"
    if not directory.is_dir() and package.parent.name == "src":
        directory = package.parents[1] / "templates" / "schemas"
    files: dict[str, str] = {}
    if directory.is_dir():
        files = {
            path.name: path.read_text(encoding="utf-8")
            for path in sorted(directory.glob("*.json"))
        }
    if missing := set(REQUIRED_SCHEMAS) - files.keys():
        raise GlobalStoreError(
            f"安装缺少 schema 资源 {sorted(missing)}（查找目录: {directory}）；"
            "请重新安装 meta-flow"
        )
    return files


def manifest_path() -> Path:
    return global_home() / "manifest.yaml"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _write_if_changed(
    path: Path, content: str, force: bool, *, dry_run: bool = False
) -> bool:
    """写入全局文件；返回是否发生内容变更（dry-run 只报告）。"""
    if path.exists():
        current = path.read_text(encoding="utf-8")
        if current == content:
            return False
        if not force:
            return False
        if dry_run:
            return True
        path.parent.mkdir(parents=True, exist_ok=True)
        path.with_suffix(path.suffix + ".bak").write_text(current, encoding="utf-8")
    elif dry_run:
        return True
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return True


def _dump_yaml(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )


def load_manifest() -> dict[str, Any]:
    path = manifest_path()
    if not path.is_file():
        raise GlobalStoreError("未找到 ~/.meta-flow/manifest.yaml；先运行 mf bootstrap")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise GlobalStoreError(f"{path} 不是合法 YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise GlobalStoreError(f"{path} 顶层必须是映射")
    return data


def _managed_agent_templates() -> dict[str, str]:
    return {
        "manager": templates.AGENT_MANAGER,
        "designer": templates.AGENT_DESIGNER,
        "maintainer": templates.AGENT_MAINTAINER,
        # R3-P4-T054：按 project_kind 渲染的 maintainer 变体（安装时选择）。
        "maintainer-production": templates.AGENT_MAINTAINER_PRODUCTION,
        "maintainer-pending": templates.AGENT_MAINTAINER_PENDING,
        "worker": templates.AGENT_WORKER,
        "reviewer": templates.AGENT_REVIEWER,
    }


def _managed_claude_templates() -> dict[str, str]:
    return {
        "CLAUDE.manager.md": templates.MANAGER_CLAUDE,
        "CLAUDE.designer.md": templates.DESIGNER_CLAUDE,
        "CLAUDE.maintainer.md": templates.MAINTAINER_CLAUDE,
        "CLAUDE.maintainer-production.md": templates.MAINTAINER_PRODUCTION_CLAUDE,
        "CLAUDE.maintainer-pending.md": templates.MAINTAINER_PENDING_CLAUDE,
        "CLAUDE.worker.md": templates.WORKER_CLAUDE,
    }


def _managed_templates() -> dict[str, str]:
    """全局受管模板（相对 global_home）：agents 与 CLAUDE 模板。"""
    files: dict[str, str] = {}
    for name, content in _managed_agent_templates().items():
        files[f"agents/{name}.md"] = content
    for name, content in _managed_claude_templates().items():
        files[f"templates/{name}"] = content
    files["templates/workspace/CLAUDE.md"] = templates.MANAGER_CLAUDE
    return files


# MFP-0115 / M1：1.3.1 及以前的 template-state.yaml 只记录
# standards/artifacts/skills；这三个受管树是 1.3.2 才纳入状态跟踪的。
_MANAGED_TREE_KINDS = ("agents", "claude", "workspace")


def _legacy_agent_override_paths(home: Path) -> list[tuple[str, Path]]:
    """列出历史覆盖位置 ``templates/agents/*.md`` 中的受管 agent 文件。

    MFP-0125：1.3.2 之前的安装镜像读取顺序把该位置放在 ``agents/`` 之前，
    升级后旧文件会遮蔽已刷新的当前模板。非受管文件保持原样。
    """
    directory = home / "templates" / "agents"
    if not directory.is_dir():
        return []
    managed = set(_managed_agent_templates())
    return [
        (path.stem, path)
        for path in sorted(directory.glob("*.md"))
        if path.stem in managed
    ]


def _legacy_backup_path(path: Path) -> Path:
    """历史模板备份路径：优先 ``<file>.bak``；已存在且内容不同则递增序号。"""
    backup = path.with_suffix(path.suffix + ".bak")
    if not backup.exists():
        return backup
    try:
        if backup.read_text(encoding="utf-8") == path.read_text(encoding="utf-8"):
            return backup
    except OSError:
        pass
    index = 1
    while True:
        candidate = path.with_suffix(path.suffix + f".bak.{index}")
        if not candidate.exists():
            return candidate
        index += 1


def _migrate_legacy_agent_templates(
    home: Path, *, dry_run: bool = False
) -> list[dict[str, str]]:
    """迁移历史 ``templates/agents/*.md`` 覆盖位置（MFP-0125）。

    升级后当前模板位于 ``agents/*.md``；历史位置文件会遮蔽新内容。迁移时
    先把历史文件内容备份为 ``<file>.bak``（不覆盖不同内容的既有备份），再删除
    历史位置文件，并在计划中报告。``dry_run=True`` 只报告、不写文件。
    """
    migrations: list[dict[str, str]] = []
    for name, path in _legacy_agent_override_paths(home):
        backup = _legacy_backup_path(path)
        entry = {
            "agent": name,
            "path": str(path),
            "backup": str(backup),
            "action": "migrate" if dry_run else "migrated",
        }
        if not dry_run:
            try:
                content = path.read_text(encoding="utf-8")
                backup.parent.mkdir(parents=True, exist_ok=True)
                backup.write_text(content, encoding="utf-8")
                path.unlink()
            except OSError as exc:
                # 单个历史文件迁移失败不阻断 bootstrap；在计划中显式报告
                entry["action"] = "error"
                entry["error"] = str(exc)
        migrations.append(entry)
    return migrations


def _missing_managed_tree_state(state_path: Path) -> bool:
    """全局模板状态是否缺少 agents/claude/workspace 树记录（旧库迁移信号）。

    跨版本 ``mf dev install`` 由旧 mf 进程执行时不会走新增的 bootstrap 调用，
    且既有尾部逻辑会先把 manifest ``tool_version`` 改写为新版本；因此迁移检测
    不能只看版本号，必须同时识别缺少受管三树状态的旧全局库。
    """
    if not state_path.is_file():
        return True
    try:
        data = yaml.safe_load(state_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return True
    if not isinstance(data, dict):
        return True
    trees = data.get("trees")
    if not isinstance(trees, dict):
        return True
    return any(kind not in trees for kind in _MANAGED_TREE_KINDS)


def bootstrap(
    repo_url: str | None = None,
    force: bool = False,
    *,
    dry_run: bool = False,
    plan_out: dict[str, Any] | None = None,
) -> Path:
    """创建或刷新 ~/.meta-flow 全局模板库。

    standards/artifacts/skills 以及全局 agents/CLAUDE 模板按 ``template_sync``
    语义增量分发：缺失补齐、未修改旧版更新（覆盖前备份）、自定义不覆盖并写
    ``.new``、只读报告；``dry_run=True`` 只计算计划，不写任何文件。

    MFP-0115：全局 manifest 的工具版本与当前版本不一致（从旧版本升级）时，
    旧工具没有模板状态记录，无法区分“未定制的旧版”与自定义内容；此时对
    agents/CLAUDE 受管模板按 ``force`` 语义刷新（覆盖前写 ``.bak``），并在
    计划/输出中列出备份，避免继续静默沿用旧模板。

    M1：跨版本 ``mf dev install`` 可能由旧 mf 进程执行，先把 manifest
    ``tool_version`` 改写为新版本，之后新 mf 无法仅凭版本号识别迁移；因此
    ``template-state.yaml`` 缺少 agents/claude/workspace 任一树记录时同样按
    一次性迁移语义强制刷新受管模板并写 ``.bak``。

    MFP-0125：历史覆盖位置 ``templates/agents/*.md`` 会遮蔽已刷新的
    ``agents/*.md``；bootstrap 会把受管 agent 的历史文件备份为 ``.bak`` 后
    清理，并在计划/输出中报告迁移结果（``dry_run`` 只报告）。
    """
    home = global_home()
    old: dict[str, Any] = {}
    if manifest_path().is_file():
        try:
            loaded = yaml.safe_load(manifest_path().read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                old = loaded
        except yaml.YAMLError:
            old = {}
    legacy_manifest = bool(old) and str(old.get("tool_version") or "") != __version__
    legacy_state = bool(old) and _missing_managed_tree_state(
        home / template_sync.STATE_FILE
    )
    legacy_upgrade = legacy_manifest or legacy_state
    managed_force = force or legacy_upgrade

    if not dry_run:
        for directory in (
            home / "agents",
            home / "templates" / "standards",
            home / "templates" / "artifacts",
            home / "templates" / "skills",
            home / "schemas",
            home / "improvements" / "inbox",
        ):
            directory.mkdir(parents=True, exist_ok=True)
        (home / "VERSION").write_text(__version__ + "\n", encoding="utf-8")

    # REQ-0020 / R2-P4-T003：skills 与 standards/artifacts 一样走增量分发；
    # 内容来自 templates.SKILL_TEMPLATES（嵌入副本，wheel 安装亦可用）。
    skill_files = dict(getattr(templates, "SKILL_TEMPLATES", {}) or {})
    if not skill_files:
        repo_skills = Path(__file__).resolve().parents[2] / "templates" / "skills"
        if repo_skills.is_dir():
            skill_files = {
                path.name: path.read_text(encoding="utf-8")
                for path in sorted(repo_skills.glob("*.md"))
            }

    state_path = home / template_sync.STATE_FILE
    trees = [
        template_sync.sync_tree(
            "standards",
            templates.standards_files(),
            home / "templates" / "standards",
            state_path=state_path,
            force=force,
            dry_run=dry_run,
        ),
        template_sync.sync_tree(
            "artifacts",
            templates.ARTIFACT_TEMPLATES,
            home / "templates" / "artifacts",
            state_path=state_path,
            force=force,
            dry_run=dry_run,
        ),
        template_sync.sync_tree(
            "skills",
            skill_files,
            home / "templates" / "skills",
            state_path=state_path,
            force=force,
            dry_run=dry_run,
        ),
        # MFP-0115：全局 agents 与 CLAUDE 模板也必须随版本升级刷新。
        template_sync.sync_tree(
            "agents",
            {f"{name}.md": content for name, content in _managed_agent_templates().items()},
            home / "agents",
            state_path=state_path,
            force=managed_force,
            dry_run=dry_run,
        ),
        template_sync.sync_tree(
            "claude",
            _managed_claude_templates(),
            home / "templates",
            state_path=state_path,
            force=managed_force,
            dry_run=dry_run,
        ),
        template_sync.sync_tree(
            "workspace",
            {"CLAUDE.md": templates.MANAGER_CLAUDE},
            home / "templates" / "workspace",
            state_path=state_path,
            force=managed_force,
            dry_run=dry_run,
        ),
    ]
    legacy_migrations = _migrate_legacy_agent_templates(home, dry_run=dry_run)
    migrated_backups = [
        item["backup"] for item in legacy_migrations if item["action"] != "error"
    ]
    if plan_out is not None:
        if migrated_backups:
            agents_tree = next(
                (tree for tree in trees if tree.get("kind") == "agents"), None
            )
            if isinstance(agents_tree, dict):
                backups = agents_tree.setdefault("backups", [])
                if isinstance(backups, list):
                    backups.extend(migrated_backups)
        summary = template_sync.summarize(trees)
        if migrated_backups:
            summary["mutations"] = int(summary.get("mutations") or 0) + len(
                migrated_backups
            )
        if legacy_migrations:
            summary["legacy_agent_templates"] = legacy_migrations
        plan_out["templates"] = summary
        plan_out["managed_templates"] = {
            str(tree.get("kind")): tree for tree in trees
        }

    # 自动评审 verdict schema（T6-M5）：由随包分发的 _schemas 复制；源码树回退
    # templates/schemas。缺资源时 schema_files() 抛出 GlobalStoreError，禁止静默跳过。
    for name, content in schema_files().items():
        _write_if_changed(
            home / "schemas" / name,
            content,
            force,
            dry_run=dry_run,
        )

    for name, content in {
        "README.project.md": templates.PROJECT_README,
        "workspace/README.md": templates.PROJECT_README,
    }.items():
        _write_if_changed(home / "templates" / name, content, force, dry_run=dry_run)

    if not dry_run:
        _dump_yaml(
            manifest_path(),
            {
                "schema": 1,
                "tool_version": __version__,
                "template_version": TEMPLATE_VERSION,
                "repo_url": repo_url or old.get("repo_url") or DEFAULT_REPO_URL,
                "source_dir": old.get("source_dir") or str(home / "source"),
                "installed_at": old.get("installed_at") or _now(),
                "updated_at": _now(),
                "agents": ["manager", "designer", "maintainer", "worker", "reviewer"],
            },
        )
    return home


def _run(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            args,
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise GlobalStoreError(f"未找到命令: {args[0]}") from exc


def _source_dir(value: str | Path | None) -> Path:
    if value is not None:
        return Path(value).expanduser().resolve()
    return Path(load_manifest().get("source_dir", global_home() / "source")).expanduser()


def dev_clone(dest: str | Path | None = None, repo: str | None = None) -> Path:
    """克隆 meta-flow 源码到全局源码目录。"""
    manifest = load_manifest()
    source = _source_dir(dest)
    url = repo or manifest.get("repo_url", DEFAULT_REPO_URL)
    if source.exists() and any(source.iterdir()):
        raise GlobalStoreError(f"源码目录非空，拒绝覆盖: {source}")
    source.parent.mkdir(parents=True, exist_ok=True)
    result = _run(["git", "clone", str(url), str(source)])
    if result.returncode != 0:
        raise GlobalStoreError(f"git clone 失败: {result.stderr.strip()}")
    return source


def dev_update(source: str | Path | None = None) -> Path:
    """拉取 meta-flow 源码更新；工作区必须干净。"""
    path = _source_dir(source)
    if not (path / ".git").exists():
        raise GlobalStoreError(f"不是 git 仓库: {path}")
    dirty = _run(["git", "-C", str(path), "status", "--porcelain"])
    if dirty.returncode != 0:
        raise GlobalStoreError(f"git status 失败: {dirty.stderr.strip()}")
    if dirty.stdout.strip():
        raise GlobalStoreError("源码工作区不干净；先提交或暂存再更新")
    result = _run(["git", "-C", str(path), "pull", "--ff-only"])
    if result.returncode != 0:
        raise GlobalStoreError(f"git pull 失败: {result.stderr.strip()}")
    return path


def _source_version(path: Path) -> str | None:
    """读取源码 ``__version__``，用于同步全局 manifest 工具版本。"""
    init = path / "src" / "meta_flow" / "__init__.py"
    try:
        text = init.read_text(encoding="utf-8")
    except OSError:
        return None
    match = re.search(r'__version__\s*=\s*"([^"]+)"', text)
    return match.group(1) if match else None


def _installed_version() -> str | None:
    # 读取 PATH 中已安装 mf 的版本（dev 安装后自检）
    result = _run(["mf", "--version"])
    if result.returncode != 0:
        return None
    output = f"{result.stdout or ''}\n{result.stderr or ''}"
    match = re.search(r"(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)", output)
    return match.group(1) if match else None


def dev_install(source: str | Path | None = None, yes: bool = False) -> Path:
    """从本地源码安装/更新全局 mf 工具。"""
    if not yes:
        raise GlobalStoreError("该操作会更新全局 mf 工具；请加 --yes 确认")
    path = _source_dir(source)
    if not (path / "pyproject.toml").is_file():
        raise GlobalStoreError(f"源码目录缺少 pyproject.toml: {path}")
    result = _run(["uv", "tool", "install", "--force", str(path)])
    if result.returncode != 0:
        raise GlobalStoreError(f"uv tool install 失败: {result.stderr.strip()}")
    version = _source_version(path)
    if version:
        # A1 INV-3：安装后自检，拒绝 uv 缓存与入口异常导致的同版本假成功
        installed = _installed_version()
        if installed != version:
            raise GlobalStoreError(
                "安装后自检失败："
                f"mf --version={installed or '无法获取'}，源码版本={version}；"
                "拒绝假成功（检查 uv 缓存与 PATH 中的 mf 入口）",
                1,
            )
    if version == __version__:
        # MFP-0115：mf dev install 也必须刷新全局 agents/CLAUDE 模板，
        # 不再要求额外执行 mf bootstrap --force。
        bootstrap(force=False)
    if version and manifest_path().is_file():
        manifest = load_manifest()
        manifest["tool_version"] = version
        manifest["source_dir"] = str(path)
        manifest["updated_at"] = _now()
        _dump_yaml(manifest_path(), manifest)
    return path


def _status_source(source: str | Path | None) -> Path:
    if source is not None:
        return _source_dir(source)
    from .identity import install_identity
    from .workspace import WorkspaceError, registered_subprojects, resolve_contract

    root = Path.cwd()
    identity = install_identity(root) or {}
    if not (
        identity.get("role") == "maintainer"
        and identity.get("install_scope") == "maintainer-standalone"
        and identity.get("project_kind") == "meta-flow"
        and identity.get("project_id") == "meta-flow"
    ):
        return _source_dir(None)
    try:
        projects = registered_subprojects(resolve_contract(root))
    except WorkspaceError as exc:
        raise GlobalStoreError(str(exc)) from exc
    candidates = sorted({
        item["path"] for item in projects
        if (item["path"] / "src/meta_flow").is_dir()
        and (item["path"] / "pyproject.toml").is_file()
        and (item["path"] / ".git").exists()
    })
    if len(candidates) > 1:
        raise GlobalStoreError("多个源码目录，请用 --source 指定: " + ", ".join(map(str, candidates)))
    return candidates[0] if candidates else _source_dir(None)


def dev_status(source: str | Path | None = None) -> dict[str, Any]:
    """返回源码、全局工具与仓库信息；源码缺失/无效时显式报错（BUG-0005）。"""
    manifest = load_manifest()
    path = _status_source(source)
    if not path.exists():
        raise GlobalStoreError(
            f"源码目录不存在: {path}；运行 mf dev clone 或 mf dev status --source <源码目录>"
        )
    if not path.is_dir() or not (path / ".git").exists():
        raise GlobalStoreError(
            f"源码目录不是 git 仓库: {path}；运行 mf dev clone 或 --source 指向有效源码"
        )
    status: dict[str, Any] = {
        "repo_url": manifest.get("repo_url"),
        "source_dir": str(path),
        "tool_version": manifest.get("tool_version"),
        "template_version": manifest.get("template_version"),
        "source_exists": True,
    }
    branch = _run(["git", "-C", str(path), "branch", "--show-current"])
    commit = _run(["git", "-C", str(path), "rev-parse", "--short", "HEAD"])
    dirty = _run(["git", "-C", str(path), "status", "--porcelain"])
    status.update(
        {
            "branch": branch.stdout.strip() if branch.returncode == 0 else None,
            "commit": commit.stdout.strip() if commit.returncode == 0 else None,
            "dirty": bool(dirty.stdout.strip()) if dirty.returncode == 0 else None,
        }
    )
    return status


def copy_global_asset(relative: str) -> str:
    """读取全局模板库中的文本资产。"""
    path = global_home() / relative
    if not path.is_file():
        raise GlobalStoreError(f"缺少全局资产: {path}")
    return path.read_text(encoding="utf-8")


def template_drift_warnings() -> list[str]:
    """检测全局受管模板/manifest 与当前工具版本的不一致（MFP-0115）。

    只在全局库已 bootstrap（存在 manifest）时检查；返回 warning 列表，
    供 ``mf doctor --global``/``mf doctor`` 展示，不抛错。
    """
    home = global_home()
    if not manifest_path().is_file():
        return []
    warnings: list[str] = []
    try:
        manifest = load_manifest()
    except GlobalStoreError:
        manifest = {}
    tool_version = str(manifest.get("tool_version") or "")
    if tool_version and tool_version != __version__:
        warnings.append(
            f"全局 manifest 工具版本 {tool_version} 与当前 mf {__version__} 不一致；"
            "运行 mf dev install 或 mf bootstrap 刷新"
        )
    for relative, content in _managed_templates().items():
        path = home / relative
        try:
            if not path.is_file():
                warnings.append(f"全局模板缺失: {relative}（运行 mf bootstrap 刷新）")
            elif path.read_text(encoding="utf-8") != content:
                warnings.append(
                    f"全局模板与当前工具版本不一致: {relative}"
                    "（运行 mf bootstrap --force 刷新，或合并 .new 后重试）"
                )
        except OSError as exc:
            warnings.append(f"全局模板无法读取: {relative}（{exc}）")
    return warnings


def reset_for_tests(path: Path) -> None:
    """测试辅助：删除指定全局目录。"""
    if path.exists():
        shutil.rmtree(path)

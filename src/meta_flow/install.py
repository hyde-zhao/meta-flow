"""项目级安装、更新与卸载。"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from . import __version__, global_store, identity, templates
from .guard import HOOK_COMMAND, HOOK_MATCHER

INSTALL_SCHEMA = 1
INSTALL_REL = Path(".meta-flow/install.yaml")
SETTINGS_REL = Path(".claude/settings.json")
WORKTREE_KEY = "worktree"
BG_ISOLATION_KEY = "bgIsolation"
BG_ISOLATION_SHARED = "none"
CLAUDE_REL = Path("CLAUDE.md")
README_REL = Path("README.md")
GITIGNORE_REL = Path(".gitignore")
GITIGNORE_BLOCK_START = "# >>> meta-flow install mirror >>>"
GITIGNORE_BLOCK_END = "# <<< meta-flow install mirror <<<"
GITIGNORE_PATTERNS = (
    "CLAUDE.md",
    ".claude/",
    ".meta-flow/",
    "__pycache__/",
    "*.py[cod]",
    ".pytest_cache/",
    ".ruff_cache/",
    "*.bak",
)
SESSION_HOOK_COMMAND = "mf hook session-start"
SESSION_HOOK_MATCHER = "startup|resume|clear|compact"


class InstallError(Exception):
    """安装或卸载失败。"""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _digest_text(content: str) -> str:
    return "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()


def _digest_file(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


# T107/0145：全局模板版本头。包内 standards/skills/artifacts 模板以
# ``<!-- template_version: x.y.z -->`` 声明版本；doctor --global 据此检测
# “全局模板滞后于当前工具版本”并给出 warning（只读，不自动覆盖）。
GLOBAL_TEMPLATE_VERSION_RE = re.compile(r"template_version:\s*([0-9][^\s>]*)")
GLOBAL_TEMPLATE_DIRS = ("templates/standards", "templates/skills", "templates/artifacts")
MANAGED_FILE_STATES = ("identical", "template_newer", "customized")


def _template_version_header(content: str) -> str | None:
    """读取模板头部声明的 template_version；缺失返回 None（旧版模板）。"""
    match = GLOBAL_TEMPLATE_VERSION_RE.search(content[:2048])
    return match.group(1) if match else None


def _global_home() -> Path:
    """全局安装根：显式 META_FLOW_HOME 优先，否则 ~/.meta-flow（与 bootstrap 同源）。"""
    value = os.environ.get("META_FLOW_HOME") or "~/.meta-flow"
    return Path(value).expanduser()


def global_template_version_report() -> dict[str, Any]:
    """只读检查全局受管模板的 template_version 头与工具版本一致性（0145）。

    随包原文缺头时保留提示，避免把重复 bootstrap 无法解决的缺头误报为过期。
    旧版或未知模板缺头、声明版本不匹配、无法读取时仍报告 stale。
    """
    home = _global_home()
    tool_version = __version__
    entries: list[dict[str, Any]] = []
    bundled = {
        "templates/standards": templates.STANDARDS,
        "templates/artifacts": templates.ARTIFACT_TEMPLATES,
        "templates/skills": templates.SKILL_TEMPLATES,
    }
    unversioned: list[str] = []
    missing: list[str] = []
    mismatched: list[dict[str, str]] = []
    for directory in GLOBAL_TEMPLATE_DIRS:
        base = home / directory
        if not base.is_dir():
            continue
        for path in sorted(base.glob("*.md")):
            relative = f"{directory}/{path.name}"
            try:
                content = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                missing.append(relative)
                continue
            version = _template_version_header(content)
            entries.append({"path": relative, "template_version": version})
            if version is None:
                if content == bundled[directory].get(path.name):
                    unversioned.append(relative)
                else:
                    missing.append(relative)
            elif version != tool_version:
                mismatched.append(
                    {"path": relative, "template_version": version, "tool_version": tool_version}
                )
    warnings: list[str] = []
    if unversioned:
        warnings.append(
            f"随包模板缺 template_version 头: {len(unversioned)} 个"
            "（内容与安装包一致，无需刷新）"
        )
    if missing:
        preview = ", ".join(missing[:5]) + (" 等" if len(missing) > 5 else "")
        warnings.append(
            f"全局模板缺 template_version 头: {len(missing)} 个（旧版模板，"
            f"运行 mf bootstrap 刷新）: {preview}"
        )
    for item in mismatched:
        warnings.append(
            f"全局模板版本 {item['template_version']} 与工具 {tool_version} 不一致: "
            f"{item['path']}（运行 mf bootstrap 刷新）"
        )
    return {
        "tool_version": tool_version,
        "templates": entries,
        "stale": missing + [item["path"] for item in mismatched],
        "warnings": warnings,
    }


def _diff_summary(old: str, new: str, *, limit: int = 20) -> dict[str, Any]:
    """受管文件新旧内容的只读差异摘要（行级 unified diff 统计 + 预览）。"""
    lines = list(
        difflib.unified_diff(
            old.splitlines(),
            new.splitlines(),
            fromfile="installed",
            tofile="template",
            lineterm="",
        )
    )
    added = sum(1 for line in lines[2:] if line.startswith("+"))
    removed = sum(1 for line in lines[2:] if line.startswith("-"))
    return {"added": added, "removed": removed, "preview": lines[:limit]}


def _managed_template_status(
    current: str, new: str, recorded_digest: str | None
) -> str:
    """受管文件三态：identical / template_newer / customized（0145/A2）。

    - ``identical``：当前内容与新模板一致。
    - ``template_newer``：当前内容仍等于安装记录（未被本地修改），只是模板更新。
    - ``customized``：当前内容与安装记录不一致（本地定制），升级不得静默覆盖。
    """
    if current == new:
        return "identical"
    if recorded_digest and recorded_digest == _digest_text(current):
        return "template_newer"
    return "customized"


def _managed_block_body(text: str, role: str) -> str | None:
    """提取 CLAUDE.md 受管块正文；缺失返回 None（无受管块视为定制）。"""
    start = templates.MANAGED_BLOCK_START.format(role=role)
    end = templates.MANAGED_BLOCK_END.format(role=role)
    if start not in text or end not in text:
        return None
    return text.split(start, 1)[1].split(end, 1)[0].strip()


def _summarize_managed_files(
    agents: list[dict[str, Any]], claude: dict[str, Any] | None
) -> dict[str, Any]:
    """汇总受管文件三态、``.new`` 旁路与差异摘要（upgrade 计划的一等字段）。"""
    summary: dict[str, Any] = {state: [] for state in MANAGED_FILE_STATES}
    sidecars: list[str] = []
    diffs: dict[str, Any] = {}
    entries = list(agents) + ([claude] if isinstance(claude, dict) else [])
    for item in entries:
        status = str(item.get("template_status") or "")
        path = str(item.get("path") or "")
        if status in summary and path:
            summary[status].append(path)
        sidecar = item.get("sidecar")
        if sidecar:
            sidecars.append(str(sidecar))
        if status in {"template_newer", "customized"} and item.get("diff_summary"):
            diffs[path] = item["diff_summary"]
    summary["sidecars"] = sidecars
    summary["diffs"] = diffs
    return summary


def _managed_block(role: str, body: str) -> str:
    start = templates.MANAGED_BLOCK_START.format(role=role)
    end = templates.MANAGED_BLOCK_END.format(role=role)
    return f"{start}\n{body.rstrip()}\n{end}\n"


def _replace_managed_block(text: str, role: str, body: str) -> str:
    start = templates.MANAGED_BLOCK_START.format(role=role)
    end = templates.MANAGED_BLOCK_END.format(role=role)
    block = _managed_block(role, body)
    if start in text and end in text:
        before, rest = text.split(start, 1)
        _, after = rest.split(end, 1)
        return before + block + after.lstrip("\n")
    return block + ("\n" + text if text.strip() else "")


def _remove_managed_block(text: str, role: str) -> str:
    start = templates.MANAGED_BLOCK_START.format(role=role)
    end = templates.MANAGED_BLOCK_END.format(role=role)
    if start not in text or end not in text:
        return text
    before, rest = text.split(start, 1)
    _, after = rest.split(end, 1)
    return (before.rstrip() + "\n" + after.lstrip("\n")).strip() + "\n"


def _planned_template_change(name: str, plan: dict[str, Any]) -> bool:
    """dry-run 时判断某全局模板在本轮 bootstrap 计划中会被刷新。"""
    managed = plan.get("managed_templates")
    if not isinstance(managed, dict):
        return False
    if name.startswith("agents/"):
        summary = managed.get("agents") or {}
        filename = name.split("/", 1)[1]
    elif name.startswith("CLAUDE."):
        summary = managed.get("claude") or {}
        filename = name
    else:
        return False
    changed = list(summary.get("updated") or []) + list(summary.get("created") or [])
    return filename in changed


def _global_template(
    name: str,
    fallback: str,
    *,
    plan: dict[str, Any] | None = None,
    dry_run: bool = False,
) -> str:
    """读取全局模板；缺失时回退包内模板。

    MFP-0115：dry-run 时若 bootstrap 计划会刷新该全局模板，直接使用包内
    新模板计算安装镜像计划，保证 dry-run 与实际升级一致。
    """
    if dry_run and plan is not None and _planned_template_change(name, plan):
        return fallback
    # MFP-0125：agents 模板以全局 agents/<name>.md（当前受管位置）优先；
    # 历史覆盖位置 templates/agents/<name>.md 仅作兜底，bootstrap/upgrade 会
    # 备份并清理该历史文件，避免升级后安装镜像仍渲染旧内容。其他资产
    # （CLAUDE.*、workspace/CLAUDE.md、README.project.md）的当前受管位置仍在
    # templates/ 下，保持原有顺序。
    if name.startswith("agents/"):
        candidates = (name, f"templates/{name}")
    else:
        candidates = (f"templates/{name}", name)
    for relative in candidates:
        try:
            return global_store.copy_global_asset(relative)
        except global_store.GlobalStoreError:
            continue
    return fallback


def _workspace_claude_import(project: Path) -> str | None:
    """升级安装时保留工作区根 CLAUDE.md 的 contract 导入（不覆盖为内联模板）。"""
    local = project / ".meta-flow" / "workspace.yaml"
    if not local.is_file():
        return None
    try:
        data = yaml.safe_load(local.read_text(encoding="utf-8"))
    except (yaml.YAMLError, OSError):
        return None
    if not isinstance(data, dict):
        return None
    value = str(data.get("claude_import") or "").strip()
    return value or None


def _install_file(
    project: Path,
    relative: Path,
    content: str,
    force: bool,
    *,
    dry_run: bool = False,
    recorded_digest: str | None = None,
) -> dict[str, Any]:
    """安装/刷新单个受管文件。

    T107/0145：内容不同时区分 ``template_newer``（未定制的旧模板，可安全刷新）
    与 ``customized``（本地定制，不静默覆盖）；计划中给出差异摘要与 ``.new``
    旁路路径，``--force`` 实际刷新时写 ``.bak`` 并为定制文件保留 ``.new`` 副本。
    """
    target = project / relative
    if target.exists():
        current = target.read_text(encoding="utf-8")
        if current == content:
            return {
                "path": str(relative),
                "digest": _digest_text(current),
                "action": "unchanged",
                "template_status": "identical",
            }
        status = _managed_template_status(current, content, recorded_digest)
        info: dict[str, Any] = {
            "path": str(relative),
            "template_status": status,
            "diff_summary": _diff_summary(current, content),
        }
        sidecar_relative = str(Path(str(relative) + ".new"))
        sidecar = project / sidecar_relative
        if status == "customized":
            info["sidecar"] = sidecar_relative
        if not force:
            if dry_run:
                info.update(
                    {
                        "action": "conflict",
                        "reason": "已存在且内容不同；定制内容不会被静默覆盖，"
                        "确认差异后用 --force 刷新（旧内容写 .bak）",
                    }
                )
                return info
            raise InstallError(f"{target} 已存在且内容不同；使用 --force 覆盖")
        if dry_run:
            info.update({"action": "update", "backup": True})
            return info
        (target.with_suffix(target.suffix + ".bak")).write_text(current, encoding="utf-8")
        if status == "customized":
            # 定制文件刷新前先保留新模板副本，供人工合并；原文件旧内容在 .bak。
            sidecar.write_text(content, encoding="utf-8")
        target.write_text(content, encoding="utf-8")
        info.update(
            {"action": "update", "backup": True, "digest": _digest_text(content)}
        )
        return info
    elif dry_run:
        return {"path": str(relative), "action": "create", "template_status": "create"}
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return {
        "path": str(relative),
        "digest": _digest_text(content),
        "action": "create",
        "template_status": "create",
    }


def _ensure_hook(data: dict[str, Any]) -> None:
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        hooks = {}
        data["hooks"] = hooks
    entries = hooks.setdefault("PreToolUse", [])
    if not isinstance(entries, list):
        entries = []
        hooks["PreToolUse"] = entries
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        commands = entry.get("hooks") or []
        if any(isinstance(item, dict) and item.get("command") == HOOK_COMMAND for item in commands):
            entry["matcher"] = HOOK_MATCHER
            entry["hooks"] = [{"type": "command", "command": HOOK_COMMAND}]
            break
    else:
        entries.append(
            {
                "matcher": HOOK_MATCHER,
                "hooks": [{"type": "command", "command": HOOK_COMMAND}],
            }
        )
    # T033 A1：SessionStart 按宿主会话目录重写角色锚点；/clear 后不残留旧角色
    session_entries = hooks.setdefault("SessionStart", [])
    if not isinstance(session_entries, list):
        session_entries = []
        hooks["SessionStart"] = session_entries
    for entry in session_entries:
        if not isinstance(entry, dict):
            continue
        commands = entry.get("hooks") or []
        if any(
            isinstance(item, dict) and item.get("command") == SESSION_HOOK_COMMAND
            for item in commands
        ):
            entry["matcher"] = SESSION_HOOK_MATCHER
            entry["hooks"] = [{"type": "command", "command": SESSION_HOOK_COMMAND}]
            break
    else:
        session_entries.append(
            {
                "matcher": SESSION_HOOK_MATCHER,
                "hooks": [{"type": "command", "command": SESSION_HOOK_COMMAND}],
            }
        )


def _remove_hook(data: dict[str, Any]) -> None:
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return
    for event in ("PreToolUse", "SessionStart"):
        entries = hooks.get(event)
        if not isinstance(entries, list):
            continue
        kept = []
        for entry in entries:
            if not isinstance(entry, dict):
                kept.append(entry)
                continue
            commands = [
                item
                for item in entry.get("hooks") or []
                if not (
                    isinstance(item, dict)
                    and item.get("command") in {HOOK_COMMAND, SESSION_HOOK_COMMAND}
                )
            ]
            if not commands:
                continue
            entry["hooks"] = commands
            kept.append(entry)
        if kept:
            hooks[event] = kept
        else:
            hooks.pop(event, None)
    if not hooks:
        data.pop("hooks", None)


def _write_settings(path: Path, data: dict[str, Any]) -> None:
    """原子写入 settings：先写同目录临时文件再替换，失败不截断原文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _merge_worktree_bg_isolation(
    data: dict[str, Any], agent: str
) -> dict[str, Any] | None:
    """为 worker 合并 ``worktree.bgIsolation=none``（MFP-0122）。

    - 仅 worker 角色写入；manager/designer/maintainer 不碰该项目级键。
    - 已有 ``bgIsolation``（任意值，含 null）不覆盖，返回 ``action: kept``。
    - ``worktree`` 存在但不是对象时 fail-closed，交由调用方抛 ``InstallError``。
    """
    if agent != "worker":
        return None
    if WORKTREE_KEY not in data:
        data[WORKTREE_KEY] = {BG_ISOLATION_KEY: BG_ISOLATION_SHARED}
        return {"value": BG_ISOLATION_SHARED, "before": None, "action": "written"}
    worktree = data[WORKTREE_KEY]
    if not isinstance(worktree, dict):
        raise InstallError(
            f"{SETTINGS_REL} 的 {WORKTREE_KEY} 不是 JSON 对象；请手工修正后再安装"
        )
    if BG_ISOLATION_KEY in worktree:
        current = worktree.get(BG_ISOLATION_KEY)
        return {"value": current, "before": current, "action": "kept"}
    worktree[BG_ISOLATION_KEY] = BG_ISOLATION_SHARED
    return {"value": BG_ISOLATION_SHARED, "before": None, "action": "written"}


def _merge_settings(
    project: Path,
    agent: str,
    force: bool,
    *,
    dry_run: bool = False,
) -> tuple[dict[str, Any], str | None, bool]:
    """合并项目级 settings：agent、mf hooks 与 worker 共享 checkout 配置（MFP-0122）。"""
    path = project / SETTINGS_REL
    if not path.is_file():
        data = {"agent": agent}
        _ensure_hook(data)
        worktree_info = _merge_worktree_bg_isolation(data, agent)
        if not dry_run:
            try:
                _write_settings(path, data)
            except OSError as exc:
                raise InstallError(f"{path} 写入失败: {exc}") from exc
        info: dict[str, Any] = {
            "path": str(SETTINGS_REL),
            "agent": agent,
            "agent_before": None,
            "created": True,
        }
        if worktree_info is not None:
            info["worktree_bg_isolation"] = worktree_info
        return info, None, True

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise InstallError(f"{path} 不是合法 JSON: {exc}") from exc
    except OSError as exc:
        raise InstallError(f"{path} 读取失败: {exc}") from exc
    if not isinstance(data, dict):
        raise InstallError(f"{path} 顶层必须是 JSON 对象")

    before = data.get("agent")
    if before is not None and before != agent and not force:
        if dry_run:
            return (
                {
                    "path": str(SETTINGS_REL),
                    "agent": agent,
                    "agent_before": before,
                    "created": False,
                    "action": "conflict",
                },
                before,
                False,
            )
        raise InstallError(
            f"{path} 已设置 agent={before!r}；使用 --force 覆盖为 {agent!r}"
        )
    data["agent"] = agent
    _ensure_hook(data)
    worktree_info = _merge_worktree_bg_isolation(data, agent)
    if not dry_run:
        try:
            _write_settings(path, data)
        except OSError as exc:
            raise InstallError(f"{path} 写入失败: {exc}") from exc
    info = {
        "path": str(SETTINGS_REL),
        "agent": agent,
        "agent_before": before,
        "created": False,
    }
    if worktree_info is not None:
        info["worktree_bg_isolation"] = worktree_info
    return info, before, False


def _restore_settings(project: Path, info: dict[str, Any]) -> dict[str, Any]:
    """卸载时恢复 settings，并条件移除 mf 写入的 worktree.bgIsolation。

    仅当安装记录表明该键由 mf 写入（``action: written``）、当前值仍为
    ``none`` 且 ``worktree`` 无其他子键时移除；其余情况跳过并报告，不猜测恢复。
    """
    result: dict[str, Any] = {
        "path": str(SETTINGS_REL),
        "worktree_bg_isolation": None,
    }
    if not isinstance(info, dict):
        info = {}
    path = project / SETTINGS_REL
    if not path.is_file():
        return result
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        result["worktree_bg_isolation"] = {
            "action": "skipped",
            "reason": "invalid-json",
        }
        return result
    except OSError:
        result["worktree_bg_isolation"] = {
            "action": "skipped",
            "reason": "read-error",
        }
        return result
    if not isinstance(data, dict):
        result["worktree_bg_isolation"] = {
            "action": "skipped",
            "reason": "not-object",
        }
        return result

    worktree_info = info.get("worktree_bg_isolation") if isinstance(info, dict) else None
    if isinstance(worktree_info, dict):
        worktree = data.get(WORKTREE_KEY)
        if worktree_info.get("action") != "written":
            result["worktree_bg_isolation"] = {
                "action": "skipped",
                "reason": "not-written-by-mf",
            }
        elif not isinstance(worktree, dict):
            result["worktree_bg_isolation"] = {
                "action": "skipped",
                "reason": "worktree-not-object",
            }
        elif worktree.get(BG_ISOLATION_KEY) != BG_ISOLATION_SHARED:
            result["worktree_bg_isolation"] = {
                "action": "skipped",
                "reason": "value-changed",
            }
        else:
            others = [key for key in worktree if key != BG_ISOLATION_KEY]
            if others:
                result["worktree_bg_isolation"] = {
                    "action": "skipped",
                    "reason": "other-worktree-keys",
                }
            else:
                worktree.pop(BG_ISOLATION_KEY, None)
                if not worktree:
                    data.pop(WORKTREE_KEY, None)
                result["worktree_bg_isolation"] = {"action": "removed"}

    _remove_hook(data)
    if data.get("agent") != info.get("agent"):
        if data:
            try:
                _write_settings(path, data)
            except OSError as exc:
                raise InstallError(f"{path} 解除安装失败: {exc}") from exc
        elif info.get("created"):
            path.unlink()
        else:
            # 预存在 settings（created=False）：即使移除后结果为空也必须落盘，
            # 否则 mf 写入的 bgIsolation/hook 会残留在文件中而返回值假报 removed。
            try:
                _write_settings(path, {})
            except OSError as exc:
                raise InstallError(f"{path} 解除安装失败: {exc}") from exc
        return result
    before = info.get("agent_before")
    if before is None:
        data.pop("agent", None)
    else:
        data["agent"] = before
    if info.get("created") and not data:
        path.unlink()
        return result
    try:
        _write_settings(path, data)
    except OSError as exc:
        raise InstallError(f"{path} 解除安装失败: {exc}") from exc
    return result


def _write_manifest(project: Path, data: dict[str, Any]) -> Path:
    path = project / INSTALL_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    data["updated_at"] = _now()
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    return path


def _gitignore_block() -> str:
    lines = [GITIGNORE_BLOCK_START, *GITIGNORE_PATTERNS, GITIGNORE_BLOCK_END]
    return "\n".join(lines) + "\n"


def _is_git_repo(project: Path) -> bool:
    return (project / ".git").exists()


def _apply_gitignore_block(text: str) -> str:
    block = _gitignore_block()
    if GITIGNORE_BLOCK_START in text and GITIGNORE_BLOCK_END in text:
        before, rest = text.split(GITIGNORE_BLOCK_START, 1)
        _, after = rest.split(GITIGNORE_BLOCK_END, 1)
        after = after[1:] if after.startswith("\n") else after
        return before + block + after
    if not text.strip():
        return block
    prefix = text if text.endswith("\n") else text + "\n"
    return prefix + "\n" + block


def ensure_gitignore(project: Path, *, dry_run: bool = False) -> dict[str, Any]:
    """git 仓库维护安装镜像忽略块；非 git 仓库跳过。"""
    if not _is_git_repo(project):
        return {"path": None, "updated": False, "skipped": "not-a-git-repo"}
    target = project / GITIGNORE_REL
    current = target.read_text(encoding="utf-8") if target.is_file() else ""
    new_text = _apply_gitignore_block(current)
    if new_text == current:
        return {"path": str(GITIGNORE_REL), "updated": False, "skipped": None}
    if dry_run:
        return {"path": str(GITIGNORE_REL), "updated": True, "skipped": None, "dry_run": True}
    target.write_text(new_text, encoding="utf-8")
    return {"path": str(GITIGNORE_REL), "updated": True, "skipped": None}


def remove_gitignore(project: Path) -> dict[str, Any]:
    """卸载时移除安装镜像忽略块，保留项目自定义规则。"""
    target = project / GITIGNORE_REL
    if not target.is_file():
        return {"path": None, "removed": False}
    text = target.read_text(encoding="utf-8")
    if GITIGNORE_BLOCK_START not in text or GITIGNORE_BLOCK_END not in text:
        return {"path": str(GITIGNORE_REL), "removed": False}
    before, rest = text.split(GITIGNORE_BLOCK_START, 1)
    _, after = rest.split(GITIGNORE_BLOCK_END, 1)
    after = after[1:] if after.startswith("\n") else after
    new_text = (before.rstrip() + "\n" + after.lstrip("\n")).strip()
    if new_text:
        target.write_text(new_text + "\n", encoding="utf-8")
    else:
        target.unlink()
    return {"path": str(GITIGNORE_REL), "removed": True}


def load_install_manifest(project: Path) -> dict[str, Any]:
    path = project / INSTALL_REL
    if not path.is_file():
        raise InstallError(f"缺少安装记录: {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise InstallError(f"{path} 不是合法 YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise InstallError(f"{path} 顶层必须是映射")
    return data


def refresh_install_files(project: str | Path) -> dict[str, Any]:
    """刷新安装记录中根 CLAUDE.md 的 digest。

    workspace init/link/attach 会重写根 CLAUDE.md（改为 @ 导入），但不应
    顺带把用户改过的其他安装文件判为未修改；这里只同步 CLAUDE.md。
    """
    base = Path(project).expanduser().resolve()
    path = base / INSTALL_REL
    if not path.is_file():
        return {"updated": [], "files": 0}
    data = load_install_manifest(base)
    files = [item for item in data.get("files") or [] if isinstance(item, dict)]
    known = {str(item.get("path")) for item in files}
    updated: list[str] = []
    claude = base / CLAUDE_REL
    if not claude.is_file():
        return {"updated": [], "files": len(files)}
    digest = _digest_file(claude)
    if str(CLAUDE_REL) not in known:
        files.append({"path": str(CLAUDE_REL), "digest": digest})
        updated.append(str(CLAUDE_REL))
    else:
        for item in files:
            if str(item.get("path")) != str(CLAUDE_REL):
                continue
            if item.get("digest") != digest:
                item["digest"] = digest
                updated.append(str(CLAUDE_REL))
            break
    if updated:
        data["files"] = files
        _write_manifest(base, data)
    return {"updated": updated, "files": len(files)}


def _delivery_baseline(contract_dir: str | Path | None) -> tuple[str, str]:
    """worker 安装时从 contract 当前状态推导 delivery.yaml 的 version/roadmap。"""
    if not contract_dir:
        return "1.0.0", "R1"
    contract = Path(contract_dir).expanduser().resolve()
    current: dict[str, Any] = {}
    state_path = contract / "state" / "current.json"
    if state_path.is_file():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            current = loaded if isinstance(loaded, dict) else {}
        except json.JSONDecodeError:
            current = {}
    roadmap_data: dict[str, Any] = {}
    roadmap_path = contract / "roadmap" / "ROADMAP.yaml"
    if roadmap_path.is_file():
        try:
            loaded = yaml.safe_load(roadmap_path.read_text(encoding="utf-8")) or {}
            roadmap_data = loaded if isinstance(loaded, dict) else {}
        except yaml.YAMLError:
            roadmap_data = {}
    roadmaps = [
        item for item in roadmap_data.get("roadmaps") or [] if isinstance(item, dict)
    ]
    active = next((item for item in roadmaps if item.get("status") == "active"), {})
    selected = active or (roadmaps[-1] if roadmaps else {})
    roadmap = str(current.get("roadmap") or selected.get("id") or "R1")
    version = str(
        current.get("version") or selected.get("version_target") or "1.0.0"
    )
    return version, roadmap


def _git_init(path: Path) -> None:
    if (path / ".git").exists():
        return
    result = subprocess.run(
        ["git", "init", "-b", "main", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise InstallError(f"git init 失败: {result.stderr.strip()}")


def _git_remote_add(path: Path, remote: str | None) -> None:
    if not remote:
        return
    existing = subprocess.run(
        ["git", "-C", str(path), "remote", "get-url", "origin"],
        capture_output=True,
        text=True,
        check=False,
    )
    if existing.returncode == 0:
        if existing.stdout.strip() != remote:
            raise InstallError(
                f"{path} 已有 origin={existing.stdout.strip()}；拒绝改为 {remote}"
            )
        return
    result = subprocess.run(
        ["git", "-C", str(path), "remote", "add", "origin", remote],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise InstallError(f"git remote add 失败: {result.stderr.strip()}")


MAINTAINER_KINDS = ("meta-flow", "production", "pending")

# R3-P4-T054：project_kind → 全局模板名 / 内嵌常量（DP-R3-P4-1.3.3 §B.1）。
_MAINTAINER_AGENT_ATTRS = {
    "meta-flow": "AGENT_MAINTAINER",
    "production": "AGENT_MAINTAINER_PRODUCTION",
    "pending": "AGENT_MAINTAINER_PENDING",
}
_MAINTAINER_CLAUDE_ATTRS = {
    "meta-flow": "MAINTAINER_CLAUDE",
    "production": "MAINTAINER_PRODUCTION_CLAUDE",
    "pending": "MAINTAINER_PENDING_CLAUDE",
}


def _normalize_maintainer_kind(value: Any) -> str:
    """校验 maintainer project_kind；非法/伪造值 fail-closed（N3）。"""
    kind = str(value or "").strip()
    if kind in MAINTAINER_KINDS:
        return kind
    raise InstallError(
        f"maintainer project_kind 非法: {kind!r}；"
        "仅支持 meta-flow|production|pending（ROLE-R01/R07）"
    )


def _maintainer_template_names(kind: str) -> tuple[str, str]:
    """返回该 project_kind 的全局 agent/CLAUDE 模板相对路径。"""
    suffix = "" if kind == "meta-flow" else f"-{kind}"
    return f"agents/maintainer{suffix}.md", f"CLAUDE.maintainer{suffix}.md"


def _render_maintainer_content(content: str, project_id: Any) -> str:
    """把模板中的 ``<project_id>`` 占位替换为实际项目 id；pending 保留占位。"""
    value = str(project_id or "").strip()
    if value and value != identity.PENDING:
        return content.replace("<project_id>", value)
    return content


def _maintainer_templates(
    kind: str,
    project_id: Any,
    *,
    plan: dict[str, Any] | None = None,
    dry_run: bool = False,
) -> tuple[str, str]:
    """按 project_kind 选择并校验 maintainer agent/CLAUDE 模板。

    - 模板必需段落/越权职责校验失败时抛 ``InstallError``（写文件前 fail-closed，
      N1/N3/N6；保留原安装镜像）。
    - dry-run 时与真实升级使用同一模板选择（MFP-0115）。
    """
    agent_name, claude_name = _maintainer_template_names(kind)
    agent_content = _global_template(
        agent_name,
        getattr(templates, _MAINTAINER_AGENT_ATTRS[kind]),
        plan=plan,
        dry_run=dry_run,
    )
    claude_content = _global_template(
        claude_name,
        getattr(templates, _MAINTAINER_CLAUDE_ATTRS[kind]),
        plan=plan,
        dry_run=dry_run,
    )
    agent_content = _render_maintainer_content(agent_content, project_id)
    claude_content = _render_maintainer_content(claude_content, project_id)
    issues = templates.maintainer_template_issues(kind, agent_content)
    if issues:
        raise InstallError(
            "maintainer 模板不符合 project_kind 职责，拒绝安装/升级: "
            + "；".join(issues)
        )
    return agent_content, claude_content


def _maintainer_identity_status(kind: str) -> str:
    return "pending" if kind == identity.PENDING else "complete"


def _install_identity_fields(
    *,
    role: str,
    workspace_root: str | Path | None = None,
    contract_dir: str | Path | None = None,
    project: str | Path | None = None,
    pending: bool = False,
) -> dict[str, Any]:
    """安装记录的 project_id/project_kind/install_scope（ROLE-R01/R09）。

    未接入项目（无 workspace/contract 身份）写 pending，由
    ``mf workspace init/attach`` 或 ``mf upgrade`` 回填。
    """
    if pending:
        return {
            "project_id": identity.PENDING,
            "project_kind": identity.PENDING,
            "install_scope": identity.ROLE_SCOPES.get(role),
        }
    found = None
    if workspace_root:
        found = identity.workspace_identity(workspace_root)
    if found is None and contract_dir:
        found = identity.contract_identity(contract_dir)
    if found is None and project:
        found = identity.workspace_identity(project)
    if found is None:
        return {
            "project_id": identity.PENDING,
            "project_kind": identity.PENDING,
            "install_scope": identity.ROLE_SCOPES.get(role),
        }
    return {
        "project_id": found.get("project_id"),
        "project_kind": found.get("project_kind"),
        "install_scope": identity.ROLE_SCOPES.get(role),
    }


def install_root(
    project_dir: str | Path,
    *,
    agent: str = "manager",
    init_contract: bool = False,
    link_mode: str = "auto",
    force: bool = False,
    workspace_root: str | Path | None = None,
    contract_dir: str | Path | None = None,
) -> dict[str, Any]:
    """在项目根目录安装 manager，或在独立目录安装 maintainer（MFP-0072 A4）。"""
    project = Path(project_dir).expanduser().resolve()
    project.mkdir(parents=True, exist_ok=True)
    global_store.bootstrap()

    if agent not in {"manager", "maintainer"}:
        raise InstallError("根目录只支持 --agent manager 或 --agent maintainer")
    # MFP-0072：独立 maintainer 安装 = 显式 workspace_root 或约定目录
    # <root>/.meta-flow/maintainer。项目根旧用法（agent=maintainer 且无
    # workspace_root）保持 manager 根语义，仅额外安装 maintainer agents。
    # ROLE-R07 的 bootstrap（未接入项目创建 .meta-flow/maintainer）由 CLI
    # `mf install claude --agent maintainer --project-dir <root>` 执行。
    is_standalone = agent == "maintainer" and (
        workspace_root is not None or project.parent.name == ".meta-flow"
    )
    if is_standalone and init_contract:
        raise InstallError("maintainer 独立安装不支持 --init-contract")
    agents = ["manager", "maintainer", "reviewer"] if agent == "maintainer" else [
        "manager",
        "reviewer",
    ]

    # R3-P4-T054：standalone maintainer 先确定项目身份，再按 project_kind 渲染
    # （production/meta-flow/pending 占位），避免把生产项目渲染成 meta-flow 维护者。
    if is_standalone:
        from .workspace import find_workspace_root, resolve_contract

        if workspace_root is not None:
            ws = Path(workspace_root).expanduser().resolve()
        else:
            ws = find_workspace_root(project) or project
        if contract_dir is not None:
            cd: Path | None = Path(contract_dir).expanduser().resolve()
        else:
            try:
                cd = resolve_contract(ws)
            except Exception:
                cd = None
    else:
        ws, cd = project, None

    identity_fields = _install_identity_fields(
        role="maintainer" if is_standalone else "manager",
        workspace_root=ws,
        contract_dir=cd,
        project=project,
    )
    maintainer_kind = "meta-flow"
    maintainer_agent_content: str | None = None
    maintainer_claude_body: str | None = None
    maintainer_warnings: list[str] = []
    if is_standalone:
        maintainer_kind = _normalize_maintainer_kind(identity_fields["project_kind"])
        maintainer_agent_content, maintainer_claude_body = _maintainer_templates(
            maintainer_kind, identity_fields["project_id"]
        )
        if maintainer_kind == identity.PENDING:
            maintainer_warnings.append(
                "maintainer 安装为 pending 占位：完成 mf workspace init/attach 或 "
                "mf upgrade 后回填 project_id/project_kind（ROLE-R07）"
            )

    files: list[dict[str, Any]] = []
    for name in agents:
        if name == "maintainer" and is_standalone and maintainer_agent_content is not None:
            content = maintainer_agent_content
        else:
            content = _global_template(
                f"agents/{name}.md", getattr(templates, f"AGENT_{name.upper()}")
            )
        files.append(_install_file(project, Path(".claude/agents") / f"{name}.md", content, force))

    if is_standalone:
        assert maintainer_claude_body is not None
        manager_body = maintainer_claude_body
    else:
        manager_body = _workspace_claude_import(project) or _global_template(
            "CLAUDE.manager.md", templates.MANAGER_CLAUDE
        )
    claude_path = project / CLAUDE_REL
    existed = claude_path.exists()
    current = claude_path.read_text(encoding="utf-8") if existed else ""
    claude_path.write_text(
        _replace_managed_block(current, "maintainer" if is_standalone else "manager", manager_body),
        encoding="utf-8",
    )
    files.append({"path": str(CLAUDE_REL), "digest": _digest_file(claude_path)})

    readme_path = project / README_REL
    readme_created = False
    if not is_standalone and not readme_path.exists():
        readme_path.write_text(
            _global_template("README.project.md", templates.PROJECT_README).replace(
                "<项目名>", project.name
            ),
            encoding="utf-8",
        )
        readme_created = True

    settings_info, _, _ = _merge_settings(
        project, "maintainer" if is_standalone else "manager", force
    )

    manifest = {
        "schema": INSTALL_SCHEMA,
        "role": "maintainer" if is_standalone else "manager",
        "project_id": identity_fields["project_id"],
        "project_kind": identity_fields["project_kind"],
        "install_scope": identity_fields["install_scope"],
        "project_dir": str(project),
        "workspace_root": str(ws),
        "contract_dir": str(cd) if cd is not None else None,
        "agents": agents,
        "tool_version": __version__,
        "template_version": global_store.load_manifest().get("template_version"),
        "installed_at": _now(),
        "files": files,
        "claude": {
            "path": str(CLAUDE_REL),
            "managed_role": "maintainer" if is_standalone else "manager",
        },
        "settings": settings_info,
        "readme": {"path": str(README_REL), "created": readme_created},
    }
    if is_standalone:
        manifest["template"] = templates.MAINTAINER_TEMPLATE_BY_KIND[maintainer_kind]
        manifest["identity_status"] = _maintainer_identity_status(maintainer_kind)
        manifest["prompt_digest"] = _digest_text(maintainer_agent_content or "")
        manifest["maintainer"] = {
            "project_kind": maintainer_kind,
            "template": manifest["template"],
            "identity_status": manifest["identity_status"],
            "required_sections": list(
                templates.MAINTAINER_REQUIRED_SECTIONS.get(maintainer_kind, ())
            ),
        }
    if is_standalone:
        # 安装目录位于 <root>/.meta-flow 下，父工作区已忽略安装镜像；
        # 不写 .gitignore，避免在元数据目录内制造额外文件（MFP-0072）。
        manifest["gitignore"] = {
            "path": None,
            "updated": False,
            "skipped": "maintainer-install",
        }
    else:
        manifest["gitignore"] = ensure_gitignore(project)
    _write_manifest(project, manifest)

    result: dict[str, Any] = {
        "project_dir": str(project),
        "role": "maintainer" if is_standalone else "manager",
        "agents": agents,
        "install_manifest": str(project / INSTALL_REL),
        "contract": None,
        "gitignore": manifest["gitignore"],
    }
    if maintainer_warnings:
        result["warnings"] = maintainer_warnings
    if init_contract:
        from .workspace import workspace_init

        result["contract"] = workspace_init(
            project,
            project.name,
            link_mode=link_mode,
            force=force,
        )
    return result


def install_worker(
    project_dir: str | Path,
    delivery: str,
    *,
    workspace_root: str | Path | None = None,
    contract_dir: str | Path | None = None,
    remote: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """在子项目安装 worker，并写入 delivery 骨架。"""
    project = Path(project_dir).expanduser().resolve()
    project.mkdir(parents=True, exist_ok=True)
    global_store.bootstrap()

    existing = project / INSTALL_REL
    if existing.is_file():
        old = load_install_manifest(project)
        if old.get("role") != "worker":
            raise InstallError(f"{project} 已安装为 {old.get('role')}，不能覆盖为 worker")

    files: list[dict[str, Any]] = []
    content = _global_template("agents/worker.md", templates.AGENT_WORKER)
    files.append(_install_file(project, Path(".claude/agents/worker.md"), content, force))
    reviewer_content = _global_template("agents/reviewer.md", templates.AGENT_REVIEWER)
    files.append(
        _install_file(
            project, Path(".claude/agents/reviewer.md"), reviewer_content, force
        )
    )

    worker_body = _global_template("CLAUDE.worker.md", templates.WORKER_CLAUDE)
    claude_path = project / CLAUDE_REL
    current = claude_path.read_text(encoding="utf-8") if claude_path.exists() else ""
    claude_path.write_text(
        _replace_managed_block(current, "worker", worker_body),
        encoding="utf-8",
    )
    files.append({"path": str(CLAUDE_REL), "digest": _digest_file(claude_path)})

    readme_path = project / README_REL
    readme_created = False
    if not readme_path.exists():
        readme_path.write_text(f"# {project.name}\n\nMeta Flow worker 子项目。\n", encoding="utf-8")
        readme_created = True

    settings_info, _, _ = _merge_settings(project, "worker", force)

    if not (project / "delivery.yaml").exists():
        delivery_version, delivery_roadmap = _delivery_baseline(contract_dir)
        (project / "delivery.yaml").write_text(
            yaml.safe_dump(
                {
                    "id": delivery,
                    "version": delivery_version,
                    "roadmap": delivery_roadmap,
                    "responsibility": f"{delivery} 交付",
                    "contracts": [],
                    "artifacts": [],
                    "docs": {
                        "release_notes": "RELEASE-NOTES.md",
                        "user_manual": "USER-MANUAL.md",
                    },
                    "repo": remote or ".",
                },
                sort_keys=False,
                allow_unicode=True,
            ),
            encoding="utf-8",
        )
    for name, content in {
        "RELEASE-NOTES.md": templates.RELEASE_NOTES,
        "USER-MANUAL.md": templates.USER_MANUAL,
    }.items():
        path = project / name
        if not path.exists():
            path.write_text(content, encoding="utf-8")
    for directory in (
        "src",
        "tests",
        "release",
        ".meta-flow/dev-records",
        ".meta-flow/handoffs",
        ".meta-flow/improvements",
    ):
        (project / directory).mkdir(parents=True, exist_ok=True)

    if workspace_root is None:
        from .workspace import find_workspace_root

        found = find_workspace_root(project)
        if found is not None:
            workspace_root = found
    if contract_dir is None and workspace_root is not None:
        from .workspace import resolve_contract

        try:
            contract_dir = resolve_contract(Path(workspace_root))
        except Exception:
            contract_dir = None
    worker_identity = _install_identity_fields(
        role="worker",
        workspace_root=workspace_root,
        contract_dir=contract_dir,
        project=project,
    )
    manifest = {
        "schema": INSTALL_SCHEMA,
        "role": "worker",
        "project_id": worker_identity["project_id"],
        "project_kind": worker_identity["project_kind"],
        "install_scope": worker_identity["install_scope"],
        "project_dir": str(project),
        "workspace_root": str(Path(workspace_root).expanduser().resolve())
        if workspace_root
        else None,
        "contract_dir": str(Path(contract_dir).expanduser().resolve())
        if contract_dir
        else None,
        "delivery": delivery,
        "remote": remote,
        # MFP-0111：reviewer 与 worker 一起安装，也必须在 upgrade 时一起升级。
        "agents": ["worker", "reviewer"],
        "tool_version": __version__,
        "template_version": global_store.load_manifest().get("template_version"),
        "installed_at": _now(),
        "files": files,
        "claude": {"path": str(CLAUDE_REL), "managed_role": "worker"},
        "settings": settings_info,
        "readme": {"path": str(README_REL), "created": readme_created},
    }
    _git_init(project)
    _git_remote_add(project, remote)
    manifest["gitignore"] = ensure_gitignore(project)
    _write_manifest(project, manifest)

    return {
        "project_dir": str(project),
        "delivery": delivery,
        "install_manifest": str(project / INSTALL_REL),
        "gitignore": manifest["gitignore"],
        "settings": settings_info,
    }


def install_designer(
    contract_dir: str | Path,
    *,
    workspace_root: str | Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """在 contract 目录安装 designer（设计区，只读子项目源码、不写源码）。"""
    contract = Path(contract_dir).expanduser().resolve()
    if not contract.is_dir():
        raise InstallError(f"contract 目录不存在: {contract}")
    if not ((contract / ".meta-flow" / "role.yaml").is_file() or (contract / "workspace").is_dir()):
        raise InstallError(f"目标目录不是 contract（缺少 .meta-flow/role.yaml 或 workspace/）: {contract}")
    existing = contract / INSTALL_REL
    if existing.is_file():
        old = load_install_manifest(contract)
        if old.get("role") != "designer":
            raise InstallError(f"{contract} 已安装为 {old.get('role')}，不能覆盖为 designer")

    if workspace_root is None:
        from .workspace import find_workspace_root

        found = find_workspace_root(contract)
        workspace_root = found if found is not None else None

    files: list[dict[str, Any]] = []
    content = _global_template("agents/designer.md", templates.AGENT_DESIGNER)
    files.append(
        _install_file(contract, Path(".claude/agents/designer.md"), content, force)
    )

    designer_body = _global_template("CLAUDE.designer.md", templates.DESIGNER_CLAUDE)
    claude_path = contract / CLAUDE_REL
    current = claude_path.read_text(encoding="utf-8") if claude_path.exists() else ""
    claude_path.write_text(
        _replace_managed_block(current, "designer", designer_body),
        encoding="utf-8",
    )
    files.append({"path": str(CLAUDE_REL), "digest": _digest_file(claude_path)})

    settings_info, _, _ = _merge_settings(contract, "designer", force)
    designer_identity = _install_identity_fields(
        role="designer",
        workspace_root=workspace_root,
        contract_dir=contract,
        project=contract,
    )
    manifest = {
        "schema": INSTALL_SCHEMA,
        "role": "designer",
        "project_id": designer_identity["project_id"],
        "project_kind": designer_identity["project_kind"],
        "install_scope": designer_identity["install_scope"],
        "project_dir": str(contract),
        "workspace_root": str(Path(workspace_root).expanduser().resolve())
        if workspace_root
        else None,
        "contract_dir": str(contract),
        "agents": ["designer"],
        "tool_version": __version__,
        "template_version": global_store.load_manifest().get("template_version"),
        "installed_at": _now(),
        "files": files,
        "claude": {"path": str(CLAUDE_REL), "managed_role": "designer"},
        "settings": settings_info,
    }
    manifest["gitignore"] = ensure_gitignore(contract)
    _write_manifest(contract, manifest)
    return {
        "project_dir": str(contract),
        "contract_dir": str(contract),
        "agents": ["designer"],
        "install_manifest": str(contract / INSTALL_REL),
        "gitignore": manifest["gitignore"],
    }


def uninstall_claude(
    project_dir: str | Path,
    *,
    force: bool = False,
    purge: bool = False,
) -> dict[str, Any]:
    """按 .meta-flow/install.yaml 卸载项目或子项目安装。"""
    project = Path(project_dir).expanduser().resolve()
    manifest = load_install_manifest(project)
    removed: list[str] = []
    skipped: list[str] = []

    for item in manifest.get("files", []):
        relative = Path(str(item.get("path", "")))
        if not relative:
            continue
        if relative == CLAUDE_REL:
            continue
        path = project / relative
        if not path.exists():
            continue
        if not path.is_file():
            continue
        if force or _digest_file(path) == item.get("digest"):
            path.unlink()
            removed.append(str(relative))
        else:
            skipped.append(str(relative))

    role = manifest.get("claude", {}).get("managed_role")
    claude_path = project / CLAUDE_REL
    if role and claude_path.is_file():
        text = claude_path.read_text(encoding="utf-8")
        new_text = _remove_managed_block(text, role)
        if new_text.strip():
            claude_path.write_text(new_text, encoding="utf-8")
        else:
            claude_path.unlink()
            removed.append(str(CLAUDE_REL))

    settings_result = _restore_settings(project, manifest.get("settings", {}))

    readme = manifest.get("readme", {})
    if readme.get("created"):
        readme_path = project / README_REL
        if readme_path.is_file():
            readme_path.unlink()
            removed.append(str(README_REL))

    install_path = project / INSTALL_REL
    if install_path.is_file():
        install_path.unlink()
        removed.append(str(INSTALL_REL))
    gitignore = remove_gitignore(project)
    if gitignore["removed"]:
        removed.append(str(GITIGNORE_REL))
    if purge:
        for relative in (".meta-flow/workspace.yaml", "mf.workspace.yaml"):
            path = project / relative
            if path.is_file() or path.is_symlink():
                path.unlink()
                removed.append(relative)
    meta_dir = project / ".meta-flow"
    if meta_dir.is_dir() and not any(meta_dir.iterdir()):
        meta_dir.rmdir()

    return {
        "project_dir": str(project),
        "removed": removed,
        "skipped": skipped,
        "gitignore": gitignore,
        "settings": settings_result,
    }


def _auxiliary_agents(role: str, declared: list[str] | None) -> list[str]:
    """安装记录声明的 agents + 该角色随装辅助 agent（MFP-0111：reviewer）。

    旧版 install.yaml 可能只记录 ``["worker"]``；upgrade 也要把随装的
    reviewer 一并升级，而不是依赖额外 ``mf install worker --force``。
    """
    defaults = {
        "manager": ["manager", "reviewer"],
        "maintainer": ["manager", "maintainer", "reviewer"],
        "worker": ["worker", "reviewer"],
        "designer": ["designer"],
    }.get(role, [role])
    result: list[str] = []
    for name in [*(declared or []), *defaults]:
        if name and name not in result:
            result.append(name)
    return result


def _backfill_workspace_identity(
    project: Path, manifest: dict[str, Any], *, dry_run: bool
) -> dict[str, Any] | None:
    """回填 workspace.yaml 缺失的 project_id/project_kind（MFP-0111）。

    ``mf doctor`` 读取 ``.meta-flow/workspace.yaml``；旧版 workspace 只写
    project_id，缺少 project_kind 时会持续 warning。upgrade 用安装记录/
    身份推导值显式回填，不覆盖已有显式值。
    """
    path = project / ".meta-flow" / "workspace.yaml"
    if not path.is_file():
        return None
    relative = ".meta-flow/workspace.yaml"
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return {"path": relative, "action": "invalid"}
    if not isinstance(data, dict):
        return {"path": relative, "action": "invalid"}
    missing_id = str(data.get("project_id") or "") in {"", identity.PENDING}
    missing_kind = str(data.get("project_kind") or "") in {"", identity.PENDING}
    if not missing_id and not missing_kind:
        return {"path": relative, "action": "unchanged"}
    fields = _install_identity_fields(
        role=str(manifest.get("role") or "manager"),
        workspace_root=manifest.get("workspace_root") or project,
        # S3：与主流程一致，contract_dir 缺失时用 project 兜底，保证身份推导一致。
        contract_dir=manifest.get("contract_dir") or project,
        project=project,
    )
    changed: dict[str, Any] = {}
    if missing_id:
        value = manifest.get("project_id")
        if not value or value == identity.PENDING:
            value = fields.get("project_id")
        if value and value != identity.PENDING:
            data["project_id"] = value
            changed["project_id"] = value
    if missing_kind:
        value = manifest.get("project_kind")
        if not value or value == identity.PENDING:
            value = fields.get("project_kind")
        if value and value != identity.PENDING:
            data["project_kind"] = value
            changed["project_kind"] = value
    if changed and not dry_run:
        path.write_text(
            yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
    return {
        "path": relative,
        "action": "update" if changed else "unchanged",
        "fields": changed,
    }


def upgrade_project(
    project_dir: str | Path, *, force: bool = False, dry_run: bool = False
) -> dict[str, Any]:
    """按当前全局模板更新项目安装镜像。

    ``force`` 只覆盖安装镜像（``.claude/agents``、``CLAUDE.md`` 受管块、
    ``.claude/settings.json`` hook）；contract 骨架同步只补缺失文件，不覆盖
    contract 中项目自定义的 standards/templates/policies/README 与 phase plans
    （BUG-0015）。需要强制刷新 contract 内容时必须走 manager 的评审/变更流程，
    而不是安装升级。

    ``dry_run=True`` 只计算计划（含全局模板、安装镜像、contract 分发），
    不写任何文件；等价于 ``mf upgrade --dry-run`` 预检。
    """
    project = Path(project_dir).expanduser().resolve()
    manifest = load_install_manifest(project)
    from .workspace import find_workspace_root, resolve_contract

    if find_workspace_root(project) is not None:
        # 先校验显式绑定，避免在拒绝错误契约前已写入全局模板或项目导入。
        resolve_contract(project)
    plan: dict[str, Any] = {
        "dry_run": bool(dry_run),
        "agents": [],
        "settings": None,
        "claude": None,
        "contract": None,
        "gitignore": None,
        "global": None,
        "workspace": None,
        "conflicts": [],
        "mutations": 0,
    }
    # MFP-0115：upgrade 的 bootstrap 按 template_sync 语义刷新全局
    # agents/CLAUDE（旧版本升级时对受管模板写 .bak 后刷新）。
    global_store.bootstrap(dry_run=dry_run, plan_out=plan)
    plan["global"] = plan.pop("templates", None)
    role = str(manifest.get("role", "manager"))
    agents = _auxiliary_agents(role, manifest.get("agents"))

    # ROLE-R07 / MFP-0111 / R3-P4-T054：upgrade 先推导身份，再按 project_kind
    # 重新渲染 maintainer 模板（production/meta-flow/pending 占位）；非法 kind
    # 在写任何文件前 fail-closed（N3/N6）。
    identity_fields = _install_identity_fields(
        role=role,
        workspace_root=manifest.get("workspace_root") or project,
        contract_dir=manifest.get("contract_dir") or project,
        project=project,
    )
    maintainer_kind: str | None = None
    maintainer_project_id: str | None = None
    maintainer_agent_content: str | None = None
    maintainer_claude_body: str | None = None
    maintainer_warnings: list[str] = []
    if role == "maintainer":
        explicit_kind = str(manifest.get("project_kind") or "").strip()
        if explicit_kind and explicit_kind != identity.PENDING:
            maintainer_kind = _normalize_maintainer_kind(explicit_kind)
        elif identity_fields["project_kind"] != identity.PENDING:
            maintainer_kind = _normalize_maintainer_kind(identity_fields["project_kind"])
        else:
            maintainer_kind = identity.PENDING
        manifest_project_id = str(manifest.get("project_id") or "").strip()
        maintainer_project_id = (
            identity_fields["project_id"]
            if not manifest_project_id or manifest_project_id == identity.PENDING
            else manifest_project_id
        )
        if maintainer_kind == identity.PENDING:
            # pending 占位保留 <project_id> 占位，不渲染其他项目 id。
            maintainer_project_id = identity.PENDING
        maintainer_agent_content, maintainer_claude_body = _maintainer_templates(
            maintainer_kind,
            maintainer_project_id,
            plan=plan,
            dry_run=dry_run,
        )
        if maintainer_kind == identity.PENDING:
            maintainer_warnings.append(
                "maintainer 身份仍为 pending：完成 mf workspace init/attach 或 "
                "mf upgrade 后回填 project_id/project_kind（ROLE-R07）"
            )

    updated: list[str] = []
    # T107/0145：安装记录里的文件 digest 是区分“旧模板”与“本地定制”的依据。
    recorded_files = {
        str(item.get("path")): item.get("digest")
        for item in manifest.get("files") or []
        if isinstance(item, dict)
    }
    for name in agents:
        if name == "maintainer" and maintainer_agent_content is not None:
            content = maintainer_agent_content
        else:
            content = _global_template(
                f"agents/{name}.md",
                getattr(templates, f"AGENT_{name.upper()}"),
                plan=plan,
                dry_run=dry_run,
            )
        relative = Path(".claude/agents") / f"{name}.md"
        info = _install_file(
            project,
            relative,
            content,
            force,
            dry_run=dry_run,
            recorded_digest=recorded_files.get(str(relative)),
        )
        plan["agents"].append(info)
        if info.get("action") == "conflict":
            plan["conflicts"].append(info["path"])
        else:
            updated.append(info["path"])

    settings_info, _, _ = _merge_settings(
        project, role, force=force, dry_run=dry_run
    )
    plan["settings"] = settings_info
    if settings_info.get("action") == "conflict":
        plan["conflicts"].append(str(SETTINGS_REL))
    if not dry_run:
        manifest["settings"] = settings_info

    if role == "manager":
        contract_dir = manifest.get("contract_dir")
        if contract_dir:
            body = "@" + str(contract_dir).replace(" ", "\\ ") + "/workspace/CLAUDE.md"
        else:
            body = _global_template(
                "CLAUDE.manager.md",
                templates.MANAGER_CLAUDE,
                plan=plan,
                dry_run=dry_run,
            )
    elif role == "designer":
        body = _global_template(
            "CLAUDE.designer.md",
            templates.DESIGNER_CLAUDE,
            plan=plan,
            dry_run=dry_run,
        )
    elif role == "maintainer":
        # MFP-0111 / R3-P4-T054：按 project_kind 选择 maintainer CLAUDE 模板，
        # 不得走 worker 分支或把生产项目渲染成 meta-flow 维护者。
        assert maintainer_claude_body is not None
        body = maintainer_claude_body
    else:
        body = _global_template(
            "CLAUDE.worker.md",
            templates.WORKER_CLAUDE,
            plan=plan,
            dry_run=dry_run,
        )
    claude_path = project / CLAUDE_REL
    current = claude_path.read_text(encoding="utf-8") if claude_path.exists() else ""
    new_claude = _replace_managed_block(current, role, body)
    action = "unchanged" if current == new_claude else ("create" if not current else "update")
    # T107/0145：CLAUDE.md 按受管块判三态；块外内容不参与覆盖判断（升级只替换块）。
    block_current = _managed_block_body(current, role) if current else None
    recorded_claude = recorded_files.get(str(CLAUDE_REL))
    if current == new_claude or block_current == body.strip():
        claude_status = "identical"
    elif recorded_claude and recorded_claude == _digest_text(current):
        claude_status = "template_newer"
    else:
        claude_status = "customized"
    plan["claude"] = {
        "path": str(CLAUDE_REL),
        "action": action,
        "managed_role": role,
        "digest": _digest_text(body),
        "template_status": claude_status,
    }
    if claude_status != "identical":
        plan["claude"]["diff_summary"] = _diff_summary(block_current or "", body)
    if claude_status == "customized":
        # 块级更新：受管块被本地改过时不静默覆盖；块外内容始终保留。
        plan["claude"]["sidecar"] = str(Path(str(CLAUDE_REL) + ".new"))
    plan["managed_files"] = _summarize_managed_files(plan["agents"], plan["claude"])
    if role == "maintainer" and maintainer_kind is not None:
        plan["maintainer"] = {
            "project_kind": maintainer_kind,
            "template": templates.MAINTAINER_TEMPLATE_BY_KIND[maintainer_kind],
            "identity_status": _maintainer_identity_status(maintainer_kind),
            "prompt_digest": _digest_text(maintainer_agent_content or ""),
            "warnings": maintainer_warnings,
        }
    if not dry_run:
        claude_path.write_text(new_claude, encoding="utf-8")
        if claude_status == "customized" and action != "unchanged":
            # 受管块被本地改过：刷新后保留新模板块副本，便于人工核对合并。
            (project / (str(CLAUDE_REL) + ".new")).write_text(body, encoding="utf-8")

    contract_sync: dict[str, Any] | None = None
    if role == "manager" and (project / ".meta-flow" / "workspace.yaml").is_file():
        from .workspace import workspace_upgrade

        # BUG-0015：contract 是项目公共真相，安装升级的 --force 不得覆盖其自定义
        # 内容；骨架同步只补缺失文件（force=False）。
        contract_sync = workspace_upgrade(project, force=False, dry_run=dry_run)
        distribution = contract_sync.get("distribution")
        if isinstance(distribution, dict):
            plan["contract"] = distribution

    plan["gitignore"] = ensure_gitignore(project, dry_run=dry_run)

    # ROLE-R07 / MFP-0111：upgrade 回填 pending/缺失的项目身份（不覆盖显式值）。
    # identity_fields 已在模板渲染前计算，避免 pending 安装升级时用旧身份渲染。
    if not manifest.get("project_id") or manifest.get(
        "project_id"
    ) == identity.PENDING:
        if identity_fields["project_id"] != identity.PENDING:
            manifest["project_id"] = identity_fields["project_id"]
    # MFP-0111：旧版可能只有 project_id；project_kind 单独回填。
    if not manifest.get("project_kind") or manifest.get(
        "project_kind"
    ) == identity.PENDING:
        if identity_fields["project_kind"] != identity.PENDING:
            manifest["project_kind"] = identity_fields["project_kind"]
    plan["workspace"] = _backfill_workspace_identity(
        project, manifest, dry_run=dry_run
    )

    if not dry_run:
        try:
            template_version = global_store.load_manifest().get("template_version")
        except global_store.GlobalStoreError:
            template_version = None
        if not manifest.get("install_scope"):
            manifest["install_scope"] = identity.ROLE_SCOPES.get(role)
        # GUARD-R11：upgrade 回填缺失的 workspace_root 与 contract_dir（不覆盖显式值）
        if not manifest.get("workspace_root"):
            found_root = find_workspace_root(project)
            if found_root is not None:
                manifest["workspace_root"] = str(found_root)
        if not manifest.get("contract_dir") and manifest.get("workspace_root"):
            try:
                manifest["contract_dir"] = str(
                    resolve_contract(Path(str(manifest["workspace_root"])))
                )
            except Exception:
                pass
        manifest["tool_version"] = __version__
        manifest["template_version"] = template_version
        manifest["updated_at"] = _now()
        # R3-P4-T054：回写按 project_kind 渲染的 maintainer 模板/digest/身份状态。
        if role == "maintainer" and maintainer_kind is not None:
            manifest["project_kind"] = maintainer_kind
            if maintainer_project_id and maintainer_project_id != identity.PENDING:
                manifest["project_id"] = maintainer_project_id
            manifest["template"] = templates.MAINTAINER_TEMPLATE_BY_KIND[
                maintainer_kind
            ]
            manifest["identity_status"] = _maintainer_identity_status(maintainer_kind)
            manifest["prompt_digest"] = _digest_text(maintainer_agent_content or "")
            manifest["maintainer"] = {
                "project_kind": maintainer_kind,
                "template": manifest["template"],
                "identity_status": manifest["identity_status"],
                "required_sections": list(
                    templates.MAINTAINER_REQUIRED_SECTIONS.get(maintainer_kind, ())
                ),
            }
        # MFP-0111：把实际升级的 agents 清单写回安装记录，并补齐缺失的
        # files 条目（旧记录可能没有 reviewer）。
        manifest["agents"] = agents
        files = [
            item for item in manifest.get("files") or [] if isinstance(item, dict)
        ]
        known = {str(item.get("path")): item for item in files}
        for name in agents:
            relative = str(Path(".claude/agents") / f"{name}.md")
            path = project / relative
            if not path.is_file():
                continue
            entry = known.get(relative)
            if entry is None:
                files.append(
                    {"path": relative, "digest": _digest_file(path), "action": "create"}
                )
            else:
                entry["digest"] = _digest_file(path)
        manifest["files"] = files
        for item in files:
            path = project / str(item.get("path", ""))
            if path.is_file():
                item["digest"] = _digest_file(path)
        manifest["gitignore"] = plan["gitignore"]
        _write_manifest(project, manifest)

    # N6：dry-run 与实际升级一致；升级完成后连续 dry-run 的 mutations 应为 0。
    mutations = int(((plan.get("global") or {}).get("mutations")) or 0)
    mutations += sum(
        1 for item in plan["agents"] if item.get("action") in {"create", "update"}
    )
    if plan["settings"] and (
        plan["settings"].get("created")
        or plan["settings"].get("agent_before") not in (None, role)
    ):
        mutations += 1
    settings_worktree = (plan["settings"] or {}).get("worktree_bg_isolation") or {}
    if settings_worktree.get("action") == "written" and not (
        plan["settings"] or {}
    ).get("created"):
        mutations += 1
    if (plan.get("claude") or {}).get("action") in {"create", "update"}:
        mutations += 1
    if (plan.get("gitignore") or {}).get("updated"):
        mutations += 1
    if (plan.get("workspace") or {}).get("action") == "update":
        mutations += 1
    plan["mutations"] = mutations
    return {
        "project_dir": str(project),
        "updated": updated,
        "role": role,
        "contract": contract_sync,
        "gitignore": plan["gitignore"],
        "dry_run": bool(dry_run),
        "plan": plan,
    }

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

from . import __version__, global_store, identity, install_r5, templates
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


def _install_reviewer_agent(
    project: Path,
    relative: Path,
    content: str,
    *,
    dry_run: bool = False,
    recorded_digest: str | None = None,
) -> dict[str, Any]:
    """Install reviewer agent template while preserving custom reviewer in place.

    A customized reviewer (bytes differ from both the recorded template digest
    and the legacy/current reviewer template) is protected: even ``--force``
    leaves it at its original path without replacing it or relying on a backup.
    """
    target = project / relative
    if not target.exists():
        if dry_run:
            return {
                "path": str(relative),
                "action": "create",
                "template_status": "create",
            }
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return {
            "path": str(relative),
            "digest": _digest_text(content),
            "action": "create",
            "template_status": "create",
        }
    current = target.read_text(encoding="utf-8")
    if current == content:
        return {
            "path": str(relative),
            "digest": _digest_text(current),
            "action": "unchanged",
            "template_status": "identical",
        }
    unmodified = (
        current.rstrip("\n") == templates.AGENT_REVIEWER.rstrip("\n")
    )
    if not unmodified:
        return {
            "path": str(relative),
            "digest": _digest_text(current),
            "action": "kept-customized",
            "template_status": "customized",
            "policy": "protected",
        }
    if dry_run:
        return {
            "path": str(relative),
            "digest": _digest_text(content),
            "action": "update",
            "template_status": "template_newer",
        }
    backup = install_r5._backup_existing(
        project, str(relative), current.encode("utf-8")
    )
    target.write_text(content, encoding="utf-8")
    info: dict[str, Any] = {
        "path": str(relative),
        "digest": _digest_text(content),
        "action": "update",
        "template_status": "template_newer",
    }
    if backup:
        info["backup"] = backup
    return info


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


def _write_canonical_unsafe(project: Path, data: dict[str, Any]) -> Path:
    """Legacy fallback manifest write (non-canonical installs)."""
    path = project / INSTALL_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    data["updated_at"] = _now()
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    return path


def _write_manifest(project: Path, data: dict[str, Any]) -> Path:
    if data.get(install_r5.LEGACY_STATE_MARKER):
        return install_r5.write_legacy_state(project, data)
    return _write_canonical_unsafe(project, data)


_MIRROR_BLOCK = re.compile(
    rf"^{re.escape(GITIGNORE_BLOCK_START)}\r?\n(.*?)^{re.escape(GITIGNORE_BLOCK_END)}(?:\r?\n|\Z)",
    re.MULTILINE | re.DOTALL,
)


def _gitignore_block(paths: set[str]) -> str:
    lines = [GITIGNORE_BLOCK_START, *sorted(paths), *GITIGNORE_PATTERNS, GITIGNORE_BLOCK_END]
    return "\n".join(lines) + "\n"


def _is_git_repo(project: Path) -> bool:
    return (project / ".git").exists()


def _apply_gitignore_block(text: str, paths: set[str]) -> str:
    block = _gitignore_block(paths)
    match = _MIRROR_BLOCK.search(text)
    if match:
        return text[:match.start()] + block + text[match.end():]
    if not text:
        return block
    prefix = text if text.endswith("\n") else text + "\n"
    return prefix + block


def _mirror_root(project: Path) -> Path:
    if project.parts[-2:] == (".meta-flow", "maintainer") and not _is_git_repo(project):
        return project.parent.parent
    return project


def _add_install_paths(
    paths: set[str], project: Path, role: str, files: list[dict[str, Any]]
) -> None:
    """只从安装器收到路径。保留另一端和独立角色已登记的精确规则。"""
    prefix = "/" if project == _mirror_root(project) else "/.meta-flow/maintainer/"
    local = prefix + ".meta-flow/"
    paths.update(local + name for name in (
        "install.yaml", "install-state.yaml", "session-roles/*.yaml",
        "session-role.yaml", "grants/grants.yaml", "external-authorizations.yaml",
    ))
    if role == "worker":
        paths.update(local + name for name in ("dev-records/", "handoffs/", "improvements/"))
    for item in files:
        if not item or not item.get("path") or item.get("action") == "conflict":
            continue
        rel = prefix + item["path"]
        custom = item.get("user_content")
        if item["path"] == "CLAUDE.md" and not item.get("kind") and (project / CLAUDE_REL).is_file():
            text = (project / CLAUDE_REL).read_text(encoding="utf-8")
            custom = install_r5.restore_entry_text(text, role)
        if item.get("action") in {"remove", "kept-customized"} or custom:
            paths.discard(rel)
        elif item.get("created") is not False or item.get("kind") == "settings":
            paths.add(rel)
        for key in ("backup", "sidecar"):
            extra = item.get(key)
            if isinstance(extra, str) and not extra.endswith(".bak"):
                paths.add(prefix + extra)


def _install_files(
    files: list[dict[str, Any]], settings: dict[str, Any], result: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """规范产物保留写入器的定制/备份判定，并补全上层安装的辅助代理。"""
    if result is None:
        return [*files, settings]
    return [*result["files"], *(item for item in files if item["path"] not in result["by_path"])]


def _registered_files(project: Path) -> tuple[str, list[dict[str, Any]]]:
    """独立修复旧块时按安装登记与实物交集恢复，不扫描用户技能目录。"""
    from .inventory.entries import hosts_from_evidence

    manifest = load_install_manifest(project)
    role = manifest.get("role")
    if role not in install_r5.ROLE_IDS:
        return "", []
    host = manifest.get("host")
    candidates = {}
    if host in install_r5.CANONICAL_HOSTS and install_r5.manifest_identity_ready(manifest):
        if len(hosts_from_evidence(project, role, [project], host)) == 2:
            host = "both"
        artifact = install_r5.render_artifact(role, host, *install_r5.manifest_identity(manifest))
        candidates = {item.path: install_r5.digest_bytes(item.content) for item in artifact.files}
    # 旧记录中的路径不是任意忽略模式；仅补充本角色的旧入口及辅助代理。
    legacy = {"CLAUDE.md", *(f".claude/agents/{name}.md" for name in _auxiliary_agents(role, []))}
    for item in manifest.get("files") or []:
        if isinstance(item, dict) and item.get("path") in legacy and item.get("action") != "kept-customized":
            candidates.setdefault(item["path"], item.get("digest"))
    files = [
        {"path": rel} for rel, digest in candidates.items()
        if (project / rel).is_file() and _digest_file(project / rel) == digest
    ]
    if (manifest.get("settings") or {}).get("created") and (project / SETTINGS_REL).is_file():
        files.append({"path": str(SETTINGS_REL)})
    return role, files


def _generated_workspace_claude(root: Path) -> bool:
    """只认完整生成的 Manager 入口，包括工作区转正时合并的导入。"""
    if not (root / INSTALL_REL).is_file():
        return False
    manifest = load_install_manifest(root)
    if manifest.get("role") != "manager" or not install_r5.manifest_identity_ready(manifest):
        return False
    artifact = install_r5.render_artifact(
        "manager", "claude-code", *install_r5.manifest_identity(manifest)
    )
    target = next(item.content for item in artifact.files if item.path == "CLAUDE.md")
    current = (root / CLAUDE_REL).read_bytes()
    if current == target:
        return True
    line = _workspace_claude_import(root)
    if not line or not line.startswith("@") or len(line.splitlines()) != 1:
        return False
    expected = install_r5.merge_entry_text(
        line, target.decode("utf-8"), "manager", preserve_arbitrary=True
    )
    return current == expected.encode("utf-8")


def ensure_gitignore(
    project: Path, *, dry_run: bool = False, role: str = "",
    files: list[dict[str, Any]] | None = None, workspace: bool = False,
    contract: bool = False,
) -> dict[str, Any]:
    """按本次实际安装/预演清单维护所属仓根的同一个安装镜像块。"""
    root = _mirror_root(project)
    if not _is_git_repo(root):
        return {"path": None, "updated": False, "skipped": "not-a-git-repo"}
    target = root / GITIGNORE_REL
    if target.is_symlink():
        raise InstallError(f"拒绝修改符号链接: {target}")
    current = target.read_bytes().decode("utf-8") if target.is_file() else ""
    match = _MIRROR_BLOCK.search(current)
    paths = {line for line in match[1].splitlines() if line.startswith("/")} if match else set()
    # 旧版宽规则没有分端路径。单端重装前后，按登记和另一端实物补齐。
    planned = {item["path"] for item in files or [] if item and item.get("path")}
    missing_peer = any(
        name not in planned and "/" + name not in paths and (project / name).is_file()
        for name in ("AGENTS.md", "CLAUDE.md")
    )
    if not contract and (files is None or missing_peer) and (project / INSTALL_REL).is_file():
        registered_role, registered = _registered_files(project)
        if files is None:
            role, files = registered_role, registered
        elif role == registered_role:
            files = [*registered, *files]
    if files is not None and role:
        _add_install_paths(paths, project, role, files)
    if role == "manager" and (root / ".meta-flow/workspace.yaml").is_file():
        workspace = True
    if workspace:
        paths.update({
            "/mf.workspace.yaml", "/.meta-flow/workspace.yaml",
            "/.meta-flow/template-state.yaml", "/.meta-flow/boundary.json",
            "/.meta-flow/state/snapshot.json", "/.meta-flow/process/",
        })
        if (root / CLAUDE_REL).is_file():
            if _generated_workspace_claude(root):
                paths.add("/CLAUDE.md")
            else:
                paths.discard("/CLAUDE.md")
    if contract:
        paths.add("/.meta-flow/role.yaml")
    new_text = _apply_gitignore_block(current, paths)
    if new_text == current:
        return {"path": str(GITIGNORE_REL), "updated": False, "skipped": None}
    if dry_run:
        return {"path": str(GITIGNORE_REL), "updated": True, "skipped": None, "dry_run": True}
    target.write_text(new_text, encoding="utf-8")
    return {"path": str(GITIGNORE_REL), "updated": True, "skipped": None}


def remove_gitignore(project: Path, *, claude_only: bool = False) -> dict[str, Any]:
    """卸载时移除安装镜像忽略块，保留项目自定义规则。"""
    root = _mirror_root(project)
    target = root / GITIGNORE_REL
    if not _is_git_repo(root) or not target.is_file() or target.is_symlink():
        return {"path": None, "removed": False}
    text = target.read_bytes().decode("utf-8")
    match = _MIRROR_BLOCK.search(text)
    if not match:
        return {"path": str(GITIGNORE_REL), "removed": False}
    remaining = set()
    if claude_only:
        rules = {line for line in match[1].splitlines() if line.startswith("/")}
        nested = "/.meta-flow/maintainer/"
        if root != project:
            remaining = {line for line in rules if not line.startswith(nested)}
        else:
            remaining = {line for line in rules if line.startswith(nested)}
            if "/AGENTS.md" in rules and (root / "AGENTS.md").is_file():
                remaining.update(line for line in rules if line.startswith(
                    ("/.agents/", "/.codex/", "/AGENTS.md", "/.meta-flow/")
                ))
    block = _gitignore_block(remaining) if remaining else ""
    new_text = text[:match.start()] + block + text[match.end():]
    if new_text:
        target.write_text(new_text, encoding="utf-8")
    else:
        target.unlink()
    return {"path": str(GITIGNORE_REL), "removed": not remaining}


def _read_install_file(base: Path) -> dict[str, Any] | None:
    path = base / INSTALL_REL
    if not path.is_file():
        return None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise InstallError(f"{path} 不是合法 YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise InstallError(f"{path} 顶层必须是映射")
    return data


def _manifest_binding_root(base: Path) -> Path:
    for candidate in (base, *base.parents):
        if (candidate / ".meta-flow" / "workspace.yaml").is_file():
            return candidate
    return base


def _manifest_binding_path(base: Path, raw: Any) -> Path:
    root = _manifest_binding_root(base)
    path = Path(str(raw)).expanduser()
    if not path.is_absolute():
        path = root / path
    return path.resolve()


def _manifest_conflict_error(message: str) -> Exception:
    from .workspace import WorkspaceError

    class _InstallManifestConflict(InstallError, WorkspaceError):
        pass

    return _InstallManifestConflict(message, 3)


def _merge_install_manifests(
    base: Path, canonical: dict[str, Any], state: dict[str, Any]
) -> dict[str, Any]:
    """Safely merge canonical install.yaml and local install-state.yaml.

    Canonical (HostAdapter) manifest owns controlled identity fields; local
    state owns machine binding paths. Conflicting security fields fail closed.
    """

    def conflict(field: str, left: Any, right: Any) -> None:
        raise _manifest_conflict_error(
            f"install.yaml {field}={left} 与本地安装状态 {field}={right} 不一致"
            "，请核对 .meta-flow/workspace.yaml 和安装记录后重试"
        )

    for field in ("role", "delivery"):
        left = str(canonical.get(field) or "").strip()
        right = str(state.get(field) or "").strip()
        if left and right and left != right:
            conflict(field, left, right)
    for field in ("project_id", "project_kind"):
        left = str(canonical.get(field) or "").strip()
        right = str(state.get(field) or "").strip()
        if left == identity.PENDING:
            left = ""
        if right == identity.PENDING:
            right = ""
        if left and right and left != right:
            conflict(field, left, right)
    canonical_type = str(canonical.get("project_type") or "").strip()
    state_kind = str(state.get("project_kind") or "").strip()
    if (
        canonical_type
        and state_kind
        and canonical_type != identity.PENDING
        and state_kind != identity.PENDING
        and canonical_type != state_kind
    ):
        conflict("project_kind", canonical_type, state_kind)
    for field in ("workspace_root", "contract_dir"):
        left_raw = canonical.get(field)
        right_raw = state.get(field)
        if not left_raw or not right_raw:
            continue
        if _manifest_binding_path(base, left_raw) != _manifest_binding_path(
            base, right_raw
        ):
            conflict(field, left_raw, right_raw)
    merged = dict(canonical)
    merged.update(state)
    # BUG-0069 / T053：canonical install.yaml（schema 3）是受管版本元数据的
    # 权威来源；本地 legacy install-state.yaml 只能提供机器绑定路径与附加
    # 状态，不得覆盖 canonical 的版本/入口控制字段，否则发布预检会把已落后
    # 的根/子项目安装误判为最新，修复目标也会漏列。
    for field in (
        "schema",
        "version",
        "rule_version",
        "tool_version",
        "template_version",
        "host",
        "artifact_digest",
        "rule_source_digest",
        "install_scope",
    ):
        value = canonical.get(field)
        if value is not None and str(value).strip() != "":
            merged[field] = value
    return merged


def load_install_manifest(project: Path) -> dict[str, Any]:
    base = Path(project).expanduser().resolve()
    state = install_r5.load_legacy_state(base)
    canonical = _read_install_file(base)
    if state is None:
        if canonical is None:
            raise InstallError(f"缺少安装记录: {base / INSTALL_REL}")
        return canonical
    if canonical is None:
        return state
    return _merge_install_manifests(base, canonical, state)


def refresh_install_files(project: str | Path) -> dict[str, Any]:
    """刷新安装记录中根 CLAUDE.md 的 digest。

    workspace init/link/attach 会重写根 CLAUDE.md（改为 @ 导入），但不应
    顺带把用户改过的其他安装文件判为未修改；这里只同步 CLAUDE.md。
    """
    base = Path(project).expanduser().resolve()
    state_path = base / install_r5.LEGACY_STATE_REL
    path = base / INSTALL_REL
    if state_path.is_file():
        target_manifest = state_path
    elif path.is_file():
        target_manifest = path
    else:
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
        if target_manifest == state_path:
            install_r5.write_legacy_state(base, data)
        else:
            _write_canonical_unsafe(base, data)
    return {"updated": updated, "files": len(files)}


def _init_install_dir(root: Path) -> Path | None:
    if (root / INSTALL_REL).is_file():
        return root
    maintainer_dir = root / ".meta-flow" / "maintainer"
    if (maintainer_dir / INSTALL_REL).is_file():
        return maintainer_dir
    return None


def canonicalize_install_after_init(
    root: str | Path, *, force: bool = False, dry_run: bool = False
) -> dict[str, Any]:
    """Write canonical R5 artifacts once workspace identity is confirmed.

    T033 A1 / T030 F1: the two-step ``mf install claude`` -> ``mf workspace
    init`` flow (and ``attach``) must switch the pending legacy install image
    to the HostAdapter same-source rules immediately, without requiring a
    second ``mf upgrade``.  Existing user sections/import lines are preserved
    and pre-existing ``.bak``/``.new`` sidecars are never clobbered.
    """
    base = Path(root).expanduser().resolve()
    install_dir = _init_install_dir(base)
    if install_dir is None:
        return {"canonical": False, "reason": "install_record_missing"}
    manifest = load_install_manifest(install_dir)
    role = str(manifest.get("role") or "")
    project_id, project_kind = install_r5.manifest_identity(manifest)
    if role not in install_r5.ROLE_IDS or not install_r5.canonical_ready(
        project_id, project_kind
    ):
        return {
            "canonical": False,
            "reason": "identity_not_ready",
            "role": role,
            "project_id": project_id,
            "project_kind": project_kind,
        }
    host = _upgrade_host_for(install_dir, manifest)
    artifact = install_r5.render_artifact(role, host, project_id, project_kind)
    recorded_files = {
        str(item.get("path")): item.get("digest")
        for item in manifest.get("files") or []
        if isinstance(item, dict) and item.get("path") and item.get("digest")
    }
    was_pending = bool(manifest.get("pending_identity"))
    temp_digests: dict[str, str] = {}
    for rel, recorded_digest in recorded_files.items():
        current_path = install_dir / rel
        if current_path.is_file() and _digest_file(current_path) == recorded_digest:
            temp_digests[rel] = recorded_digest
    settings_record = manifest.get("settings")
    if isinstance(settings_record, dict) and settings_record.get("created"):
        settings_path = install_dir / ".claude/settings.json"
        if settings_path.is_file():
            temp_digests[".claude/settings.json"] = _digest_file(settings_path)
    manifest_path = install_dir / str(install_r5.MANIFEST_REL)
    pre_manifest_digest = (
        _digest_file(manifest_path) if manifest_path.is_file() else None
    )
    pre_existing_sidecars: set[str] = set()
    for item in artifact.files:
        if (install_dir / (item.path + ".new")).exists():
            pre_existing_sidecars.add(item.path + ".new")
    if (install_dir / ".claude/settings.json.new").exists():
        pre_existing_sidecars.add(".claude/settings.json.new")
    baseline = install_r5.install_baseline_for(
        artifact, host, project_kind, project_id, manifest, root=install_dir
    )
    result = install_r5.install_artifact_files(
        install_dir,
        artifact,
        manage_gitignore=False,
        force=force,
        dry_run=dry_run,
        recorded_digests=recorded_files,
        legacy_baseline=baseline,
    )
    if was_pending and not dry_run:
        for rel, entry in result["by_path"].items():
            backup_rel = entry.get("backup")
            expected_digest = temp_digests.get(rel)
            if rel == str(install_r5.MANIFEST_REL) and expected_digest is None:
                expected_digest = pre_manifest_digest
            if backup_rel and expected_digest:
                backup_path = install_dir / str(backup_rel)
                try:
                    if (
                        backup_path.is_file()
                        and _digest_file(backup_path) == expected_digest
                    ):
                        backup_path.unlink()
                        entry.pop("backup", None)
                except OSError:
                    pass
            sidecar_rel = entry.get("sidecar")
            if (
                sidecar_rel
                and sidecar_rel not in pre_existing_sidecars
                and (
                    rel in temp_digests
                    or rel in {str(install_r5.MANIFEST_REL), ".claude/settings.json"}
                )
            ):
                sidecar_path = install_dir / str(sidecar_rel)
                try:
                    if sidecar_path.is_file():
                        sidecar_path.unlink()
                        entry.pop("sidecar", None)
                except OSError:
                    pass
    if result["conflicts"] and not dry_run:
        raise InstallError(
            "安装冲突（未覆盖定制文件，使用 --force 确认）: "
            + ", ".join(result["conflicts"])
        )
    gitignore = ensure_gitignore(
        install_dir, role=role, files=result["files"], dry_run=dry_run,
        workspace=(base / ".meta-flow/workspace.yaml").is_file(),
    )
    if dry_run:
        return {
            "canonical": True,
            "dry_run": True,
            "gitignore": gitignore,
            "conflicts": list(result["conflicts"]),
            "files": result["files"],
        }
    files = [item for item in manifest.get("files") or [] if isinstance(item, dict)]
    known = {str(item.get("path")): item for item in files}
    for item in result["files"]:
        rel = str(item.get("path") or "")
        if not rel or rel == str(SETTINGS_REL):
            continue
        path = install_dir / rel
        if not path.is_file():
            continue
        digest = item.get("digest") or _digest_file(path)
        action = str(item.get("action") or "unchanged")
        entry = known.get(rel)
        if entry is None:
            entry = {"path": rel, "digest": digest, "action": action}
            files.append(entry)
            known[rel] = entry
        else:
            entry["digest"] = digest
            if action in {"create", "update"}:
                entry["action"] = action
    for entry in files:
        path = install_dir / str(entry.get("path") or "")
        if path.is_file():
            entry["digest"] = _digest_file(path)
    manifest["files"] = files
    settings_info = dict(result.get("settings") or {})
    for key in ("content", "template_status", "action", "kind", "policy"):
        settings_info.pop(key, None)
    if settings_info:
        manifest["settings"] = settings_info
    manifest.pop("pending_identity", None)
    manifest["project_id"] = project_id
    manifest["project_kind"] = project_kind
    manifest["role"] = role
    manifest["r5_canonical"] = True
    manifest["host"] = getattr(artifact, "host", host) or host
    manifest["rule_version"] = install_r5.CURRENT_RULE_VERSION
    manifest["artifact_digest"] = getattr(artifact, "artifact_digest", None)
    manifest["install_scope"] = identity.ROLE_SCOPES.get(role) or manifest.get(
        "install_scope"
    )
    manifest["updated_at"] = _now()
    _write_manifest(install_dir, manifest)
    return {
        "canonical": True,
        "gitignore": gitignore,
        "files": len(files),
        "updated": list(result.get("updated") or []),
        "install_dir": str(install_dir),
    }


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

    # R5-P3-T025 R1：--init-contract 新装先初始化 workspace/contract 身份，再按
    # 真实身份渲染同源规则。workspace_init 需要既有 manager 安装记录，故先写
    # 临时 legacy 记录与根 CLAUDE.md/README（保持旧 contract 复制语义），随后
    # canonical 产物覆盖临时安装镜像；临时步骤产生的 digest 供同次安装判定。
    init_contract_result: dict[str, Any] | None = None
    pre_recorded_digests: dict[str, str] = {}
    pre_backup_digests: dict[str, str] = {}
    pre_readme_created = False
    if init_contract and not is_standalone:
        manager_body = _workspace_claude_import(project) or _global_template(
            "CLAUDE.manager.md", templates.MANAGER_CLAUDE
        )
        claude_path = project / CLAUDE_REL
        current_claude = (
            claude_path.read_text(encoding="utf-8") if claude_path.exists() else ""
        )
        claude_path.write_text(
            _replace_managed_block(current_claude, "manager", manager_body),
            encoding="utf-8",
        )
        readme_path = project / README_REL
        if not readme_path.exists():
            readme_path.write_text(
                _global_template("README.project.md", templates.PROJECT_README).replace(
                    "<项目名>", project.name
                ),
                encoding="utf-8",
            )
            pre_readme_created = True
        _write_manifest(
            project,
            {
                "schema": INSTALL_SCHEMA,
                "role": "manager",
                "project_id": identity.PENDING,
                "project_kind": identity.PENDING,
                "install_scope": identity.ROLE_SCOPES.get("manager"),
                "project_dir": str(project),
                "workspace_root": str(project),
                "contract_dir": None,
                "agents": agents,
                "tool_version": __version__,
                "template_version": global_store.load_manifest().get("template_version"),
                "installed_at": _now(),
                "files": [
                    {"path": str(CLAUDE_REL), "digest": _digest_file(claude_path)}
                ],
                "claude": {"path": str(CLAUDE_REL), "managed_role": "manager"},
                "settings": {},
                "readme": {"path": str(README_REL), "created": pre_readme_created},
            },
        )
        from .workspace import workspace_init

        init_contract_result = workspace_init(
            project,
            project.name,
            link_mode=link_mode,
            force=force,
            canonicalize=False,
        )
        ws, cd = project, Path(init_contract_result["contract_dir"])
        pre_recorded_digests = {
            str(item.get("path")): str(item.get("digest"))
            for item in (load_install_manifest(project).get("files") or [])
            if isinstance(item, dict) and item.get("path") and item.get("digest")
        }
        pre_backup_digests = {
            str(CLAUDE_REL): pre_recorded_digests.get(str(CLAUDE_REL), ""),
            str(install_r5.MANIFEST_REL): _digest_file(project / INSTALL_REL),
        }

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

    primary_role = "maintainer" if is_standalone else "manager"
    canonical = install_r5.canonical_ready(
        identity_fields["project_id"], identity_fields["project_kind"]
    ) and primary_role in install_r5.ROLE_IDS
    canonical_result: dict[str, Any] | None = None
    artifact: Any = None
    if canonical:
        pid = str(identity_fields["project_id"])
        kind = str(identity_fields["project_kind"])
        artifact = install_r5.render_artifact(primary_role, "claude-code", pid, kind)
        baseline = install_r5.install_baseline_for(
            artifact, "claude-code", kind, pid, {}, root=project
        )
        canonical_result = install_r5.install_artifact_files(
            project,
            artifact,
            manage_gitignore=False,
            force=force,
            recorded_digests=pre_recorded_digests,
            legacy_baseline=baseline,
        )
        if canonical_result["conflicts"]:
            raise InstallError(
                "安装冲突（未覆盖定制文件）: " + ", ".join(canonical_result["conflicts"])
            )
        if init_contract_result is not None:
            # workspace_init 刚生成的根 CLAUDE.md @import 与临时 install.yaml
            # 只是同次安装中间产物；canonical 产物（含保留的 @import 用户段与
            # 规范规则）合并后，其临时备份无需保留为历史备份。
            for rel, pre_digest in pre_backup_digests.items():
                if not pre_digest:
                    continue
                entry = canonical_result["by_path"].get(rel)
                backup_rel = (entry or {}).get("backup")
                if not backup_rel:
                    continue
                backup_path = project / str(backup_rel)
                try:
                    if (
                        backup_path.is_file()
                        and _digest_file(backup_path) == pre_digest
                    ):
                        backup_path.unlink()
                        entry.pop("backup", None)
                except OSError:
                    pass
        files: list[dict[str, Any]] = [
            {
                "path": item["path"],
                "digest": item.get("digest")
                or install_r5.digest_bytes(
                    (project / item["path"]).read_bytes()
                ),
                "action": item.get("action", "unchanged"),
            }
            for item in canonical_result["files"]
            if (project / item["path"]).is_file()
            and item["path"] != ".claude/settings.json"
        ]
        for name in agents:
            if name == primary_role:
                continue
            if name in install_r5.ROLE_IDS:
                role_artifact = install_r5.render_artifact(
                    name, "claude-code", pid, kind
                )
                rel = f".claude/agents/{name}.md"
                role_result = install_r5.install_artifact_files(
                    project,
                    role_artifact,
                    only_paths={rel},
                    force=force,
                    recorded_digests={},
                    legacy_baseline=install_r5.install_baseline_for(
                        role_artifact, "claude-code", kind, pid, {}, root=project
                    ),
                )
                if role_result["conflicts"]:
                    raise InstallError(
                        "安装冲突（未覆盖定制文件）: "
                        + ", ".join(role_result["conflicts"])
                    )
                files.extend(
                    {
                        "path": item["path"],
                        "digest": item.get("digest")
                        or install_r5.digest_bytes(
                            (project / item["path"]).read_bytes()
                        ),
                        "action": item.get("action", "unchanged"),
                    }
                    for item in role_result["files"]
                    if (project / item["path"]).is_file()
                )
            else:
                reviewer_content = _global_template(
                    "agents/reviewer.md", templates.AGENT_REVIEWER
                )
                if name == "reviewer":
                    files.append(
                        _install_reviewer_agent(
                            project,
                            Path(".claude/agents") / f"{name}.md",
                            reviewer_content,
                            recorded_digest=None,
                        )
                    )
                else:
                    files.append(
                        _install_file(
                            project,
                            Path(".claude/agents") / f"{name}.md",
                            reviewer_content,
                            force,
                        )
                    )
        settings_info = dict(canonical_result["settings"] or {})
        settings_info.pop("content", None)
        settings_info.pop("template_status", None)
        settings_info.pop("action", None)
        settings_info.pop("kind", None)
        settings_info.pop("policy", None)
        readme_created = pre_readme_created
        if not is_standalone and not (project / README_REL).exists():
            (project / README_REL).write_text(
                _global_template("README.project.md", templates.PROJECT_README).replace(
                    "<项目名>", project.name
                ),
                encoding="utf-8",
            )
            readme_created = True
    else:
        files = []
        for name in agents:
            if name == "maintainer" and is_standalone and maintainer_agent_content is not None:
                content = maintainer_agent_content
            else:
                content = _global_template(
                    f"agents/{name}.md", getattr(templates, f"AGENT_{name.upper()}")
                )
            relative = Path(".claude/agents") / f"{name}.md"
            files.append(_install_file(project, relative, content, force))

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
        readme_created = pre_readme_created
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
    if not canonical and identity_fields["project_id"] == identity.PENDING:
        # Two-step install canonicalises right after workspace init; temporary
        # legacy bytes written here are same-run placeholders (no user old copy).
        manifest["pending_identity"] = True
    if canonical:
        manifest["r5_canonical"] = True
        manifest["host"] = "claude-code"
        manifest["rule_version"] = install_r5.CURRENT_RULE_VERSION
        manifest["artifact_digest"] = artifact.artifact_digest
    if is_standalone:
        manifest["template"] = templates.MAINTAINER_TEMPLATE_BY_KIND[maintainer_kind]
        manifest["identity_status"] = _maintainer_identity_status(maintainer_kind)
        manifest["prompt_digest"] = (
            _digest_file(project / ".claude/agents/maintainer.md")
            if canonical and (project / ".claude/agents/maintainer.md").is_file()
            else _digest_text(maintainer_agent_content or "")
        )
        manifest["maintainer"] = {
            "project_kind": maintainer_kind,
            "template": manifest["template"],
            "identity_status": manifest["identity_status"],
            "required_sections": list(
                templates.MAINTAINER_REQUIRED_SECTIONS.get(maintainer_kind, ())
            ),
        }
    if init_contract_result is not None:
        manifest["link_mode"] = init_contract_result.get("readme_link_mode")
    manifest["gitignore"] = ensure_gitignore(
        project, role=primary_role, files=_install_files(files, settings_info, canonical_result),
        workspace=init_contract_result is not None,
    )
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
        if init_contract_result is not None:
            result["contract"] = init_contract_result
        else:
            from .workspace import workspace_init

            result["contract"] = workspace_init(
                project,
                project.name,
                link_mode=link_mode,
                force=force,
                canonicalize=False,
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

    canonical = install_r5.canonical_ready(
        worker_identity["project_id"], worker_identity["project_kind"]
    )
    if canonical:
        pid = str(worker_identity["project_id"])
        kind = str(worker_identity["project_kind"])
        artifact = install_r5.render_artifact("worker", "claude-code", pid, kind)
        baseline = install_r5.install_baseline_for(
            artifact, "claude-code", kind, pid, {}, root=project
        )
        canonical_result = install_r5.install_artifact_files(
            project,
            artifact,
            manage_gitignore=False,
            force=force,
            recorded_digests={},
            legacy_baseline=baseline,
        )
        if canonical_result["conflicts"]:
            raise InstallError(
                "安装冲突（未覆盖定制文件）: " + ", ".join(canonical_result["conflicts"])
            )
        files: list[dict[str, Any]] = [
            {
                "path": item["path"],
                "digest": item.get("digest")
                or install_r5.digest_bytes((project / item["path"]).read_bytes()),
                "action": item.get("action", "unchanged"),
            }
            for item in canonical_result["files"]
            if (project / item["path"]).is_file()
            and item["path"] != ".claude/settings.json"
        ]
        reviewer_content = _global_template("agents/reviewer.md", templates.AGENT_REVIEWER)
        files.append(
            _install_reviewer_agent(
                project,
                Path(".claude/agents/reviewer.md"),
                reviewer_content,
                recorded_digest=None,
            )
        )
        settings_info = dict(canonical_result["settings"] or {})
        settings_info.pop("content", None)
        settings_info.pop("template_status", None)
        settings_info.pop("action", None)
        settings_info.pop("kind", None)
        settings_info.pop("policy", None)
    else:
        files = []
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
        settings_info, _, _ = _merge_settings(project, "worker", force)

    readme_path = project / README_REL
    readme_created = False
    if not readme_path.exists():
        readme_path.write_text(f"# {project.name}\n\nMeta Flow worker 子项目。\n", encoding="utf-8")
        readme_created = True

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
    if canonical:
        manifest["r5_canonical"] = True
        manifest["host"] = "claude-code"
        manifest["rule_version"] = install_r5.CURRENT_RULE_VERSION
        manifest["artifact_digest"] = artifact.artifact_digest
    _git_init(project)
    _git_remote_add(project, remote)
    manifest["gitignore"] = ensure_gitignore(
        project, role="worker",
        files=_install_files(files, settings_info, canonical_result if canonical else None),
    )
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

    designer_identity = _install_identity_fields(
        role="designer",
        workspace_root=workspace_root,
        contract_dir=contract,
        project=contract,
    )
    canonical = install_r5.canonical_ready(
        designer_identity["project_id"], designer_identity["project_kind"]
    )
    if canonical:
        pid = str(designer_identity["project_id"])
        kind = str(designer_identity["project_kind"])
        artifact = install_r5.render_artifact("designer", "claude-code", pid, kind)
        baseline = install_r5.install_baseline_for(
            artifact, "claude-code", kind, pid, {}, root=contract
        )
        canonical_result = install_r5.install_artifact_files(
            contract,
            artifact,
            manage_gitignore=False,
            force=force,
            recorded_digests={},
            legacy_baseline=baseline,
        )
        if canonical_result["conflicts"]:
            raise InstallError(
                "安装冲突（未覆盖定制文件）: " + ", ".join(canonical_result["conflicts"])
            )
        files = [
            {
                "path": item["path"],
                "digest": item.get("digest")
                or install_r5.digest_bytes((contract / item["path"]).read_bytes()),
                "action": item.get("action", "unchanged"),
            }
            for item in canonical_result["files"]
            if (contract / item["path"]).is_file()
            and item["path"] != ".claude/settings.json"
        ]
        settings_info = dict(canonical_result["settings"] or {})
        settings_info.pop("content", None)
        settings_info.pop("template_status", None)
        settings_info.pop("action", None)
        settings_info.pop("kind", None)
        settings_info.pop("policy", None)
    else:
        files = []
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
    if canonical:
        manifest["r5_canonical"] = True
        manifest["host"] = "claude-code"
        manifest["rule_version"] = install_r5.CURRENT_RULE_VERSION
        manifest["artifact_digest"] = artifact.artifact_digest
    manifest["gitignore"] = ensure_gitignore(
        contract, role="designer",
        files=_install_files(files, settings_info, canonical_result if canonical else None),
        contract=(contract / ".meta-flow/role.yaml").is_file(),
    )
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

    role = manifest.get("claude", {}).get("managed_role") or manifest.get("role")
    claude_path = project / CLAUDE_REL
    if role and claude_path.is_file():
        text = claude_path.read_text(encoding="utf-8")
        if "<!-- mf:user:start id=custom -->" in text or "<!-- mf:managed:start role=" in text:
            restored = install_r5.restore_entry_text(text, role)
            if restored and restored.strip():
                claude_path.write_text(
                    restored if restored.endswith("\n") else restored + "\n",
                    encoding="utf-8",
                )
            else:
                claude_path.unlink()
                removed.append(str(CLAUDE_REL))
        else:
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
    if install_r5.remove_legacy_state(project):
        removed.append(str(install_r5.LEGACY_STATE_REL))
    gitignore = remove_gitignore(project, claude_only=True)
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


def _upgrade_host_for(project: Path, manifest: dict[str, Any]) -> str:
    recorded = str(manifest.get("host") or "")
    if recorded in {"claude-code", "codex", "both"}:
        return recorded
    has_claude = (project / ".claude").exists() or (project / CLAUDE_REL).exists()
    has_codex = (project / "AGENTS.md").exists() or (project / ".codex").exists()
    if has_codex and has_claude:
        return "both"
    if has_codex:
        return "codex"
    return "claude-code"


def _preflight_upgrade_conflicts(
    project: Path, manifest: dict[str, Any]
) -> list[str]:
    """Detect upgrade conflicts read-only, before global templates refresh.

    T033 A1 / T030 F7: a customised conflict must be rejected before
    ``global_store.bootstrap`` writes the global home, leaving user files,
    contract files and existing backups unchanged.
    """
    pre_plan: dict[str, Any] = {}
    global_store.bootstrap(dry_run=True, plan_out=pre_plan)
    if "templates" not in pre_plan:
        pre_plan["templates"] = {}
    role = str(manifest.get("role", "manager"))
    agents = _auxiliary_agents(role, manifest.get("agents"))
    identity_fields = _install_identity_fields(
        role=role,
        workspace_root=manifest.get("workspace_root") or project,
        contract_dir=manifest.get("contract_dir") or project,
        project=project,
    )
    maintainer_agent_content: str | None = None
    if role == "maintainer":
        explicit_kind = str(manifest.get("project_kind") or "").strip()
        if explicit_kind and explicit_kind != identity.PENDING:
            maintainer_kind = _normalize_maintainer_kind(explicit_kind)
        elif identity_fields["project_kind"] != identity.PENDING:
            maintainer_kind = _normalize_maintainer_kind(
                identity_fields["project_kind"]
            )
        else:
            maintainer_kind = identity.PENDING
        manifest_project_id = str(manifest.get("project_id") or "").strip()
        maintainer_project_id = (
            identity_fields["project_id"]
            if not manifest_project_id or manifest_project_id == identity.PENDING
            else manifest_project_id
        )
        if maintainer_kind == identity.PENDING:
            maintainer_project_id = identity.PENDING
        maintainer_agent_content, _claude = _maintainer_templates(
            maintainer_kind,
            maintainer_project_id,
            plan=pre_plan,
            dry_run=True,
        )
    recorded_files = {
        str(item.get("path")): item.get("digest")
        for item in manifest.get("files") or []
        if isinstance(item, dict)
    }
    canonical = install_r5.canonical_ready(
        identity_fields["project_id"], identity_fields["project_kind"]
    ) and role in install_r5.ROLE_IDS
    conflicts: list[str] = []
    if canonical:
        pid = str(identity_fields["project_id"])
        kind = str(identity_fields["project_kind"])
        host = _upgrade_host_for(project, manifest)
        artifact = install_r5.render_artifact(role, host, pid, kind)
        pre = install_r5.install_artifact_files(
            project,
            artifact,
            force=False,
            dry_run=True,
            recorded_digests=recorded_files,
            legacy_baseline=install_r5.install_baseline_for(
                artifact, host, kind, pid, manifest, root=project
            ),
        )
        conflicts.extend(pre["conflicts"])
        has_claude = host in {"claude-code", "both"} or (
            (project / ".claude").exists() or (project / CLAUDE_REL).exists()
        )
        for name in agents:
            if name == role:
                continue
            relative = Path(".claude/agents") / f"{name}.md"
            if name in install_r5.ROLE_IDS:
                if not has_claude:
                    continue
                role_artifact = install_r5.render_artifact(
                    name, "claude-code", pid, kind
                )
                role_pre = install_r5.install_artifact_files(
                    project,
                    role_artifact,
                    only_paths={str(relative)},
                    force=False,
                    dry_run=True,
                    recorded_digests=recorded_files,
                    legacy_baseline=install_r5.install_baseline_for(
                        role_artifact, "claude-code", kind, pid, manifest, root=project
                    ),
                )
                conflicts.extend(role_pre["conflicts"])
            elif name == "reviewer":
                if not has_claude:
                    continue
                content = _global_template(
                    f"agents/{name}.md",
                    getattr(templates, f"AGENT_{name.upper()}"),
                    plan=pre_plan,
                    dry_run=True,
                )
                _install_reviewer_agent(
                    project,
                    relative,
                    content,
                    dry_run=True,
                    recorded_digest=recorded_files.get(str(relative)),
                )
    else:
        for name in agents:
            if name == "maintainer" and maintainer_agent_content is not None:
                content = maintainer_agent_content
            else:
                content = _global_template(
                    f"agents/{name}.md",
                    getattr(templates, f"AGENT_{name.upper()}"),
                    plan=pre_plan,
                    dry_run=True,
                )
            relative = Path(".claude/agents") / f"{name}.md"
            info = _install_file(
                project,
                relative,
                content,
                False,
                dry_run=True,
                recorded_digest=recorded_files.get(str(relative)),
            )
            if info.get("action") == "conflict":
                conflicts.append(str(info["path"]))
        settings_info, _, _ = _merge_settings(
            project, role, force=False, dry_run=True
        )
        if settings_info.get("action") == "conflict":
            conflicts.append(str(SETTINGS_REL))
    return list(dict.fromkeys(conflicts))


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
    if not dry_run and not force:
        preflight_conflicts = _preflight_upgrade_conflicts(project, manifest)
        if preflight_conflicts:
            raise InstallError(
                "升级冲突（未覆盖定制文件，使用 --force 确认）: "
                + ", ".join(preflight_conflicts)
            )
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
    canonical = install_r5.canonical_ready(
        identity_fields["project_id"], identity_fields["project_kind"]
    ) and role in install_r5.ROLE_IDS
    canonical_writer: dict[str, Any] | None = None
    artifact: Any = None
    if canonical:
        pid = str(identity_fields["project_id"])
        kind = str(identity_fields["project_kind"])
        host = _upgrade_host_for(project, manifest)
        artifact = install_r5.render_artifact(role, host, pid, kind)
        baseline = install_r5.install_baseline_for(
            artifact, host, kind, pid, manifest, root=project
        )
        writer_kwargs = {
            "manage_gitignore": False,
            "force": force,
            "dry_run": dry_run,
            "recorded_digests": recorded_files,
            "legacy_baseline": baseline,
        }
        if not force and not dry_run:
            precheck = install_r5.install_artifact_files(
                project, artifact, **{**writer_kwargs, "dry_run": True}
            )
            if precheck["conflicts"]:
                raise InstallError(
                    "升级冲突（未覆盖定制文件，使用 --force 确认）: "
                    + ", ".join(precheck["conflicts"])
                )
        canonical_writer = install_r5.install_artifact_files(
            project, artifact, **writer_kwargs
        )
        infos = list(canonical_writer["files"])
        updated.extend(canonical_writer["updated"])
        plan["conflicts"].extend(canonical_writer["conflicts"])
        has_claude = host in {"claude-code", "both"} or (
            (project / ".claude").exists() or (project / CLAUDE_REL).exists()
        )
        for name in agents:
            if name == role:
                continue
            relative = Path(".claude/agents") / f"{name}.md"
            if name in install_r5.ROLE_IDS:
                if not has_claude:
                    continue
                role_artifact = install_r5.render_artifact(
                    name, "claude-code", pid, kind
                )
                role_kwargs = {
                    "only_paths": {str(relative)},
                    "force": force,
                    "dry_run": dry_run,
                    "recorded_digests": recorded_files,
                    "legacy_baseline": install_r5.install_baseline_for(
                        role_artifact, "claude-code", kind, pid, manifest, root=project
                    ),
                }
                if not force and not dry_run:
                    precheck = install_r5.install_artifact_files(
                        project, role_artifact, **{**role_kwargs, "dry_run": True}
                    )
                    if precheck["conflicts"]:
                        raise InstallError(
                            "升级冲突（未覆盖定制文件，使用 --force 确认）: "
                            + ", ".join(precheck["conflicts"])
                        )
                role_result = install_r5.install_artifact_files(
                    project, role_artifact, **role_kwargs
                )
                infos.extend(role_result["files"])
                updated.extend(role_result["updated"])
                plan["conflicts"].extend(role_result["conflicts"])
            elif name == "reviewer":
                if not has_claude:
                    continue
                content = _global_template(
                    f"agents/{name}.md",
                    getattr(templates, f"AGENT_{name.upper()}"),
                    plan=plan,
                    dry_run=dry_run,
                )
                info = _install_reviewer_agent(
                    project,
                    relative,
                    content,
                    dry_run=dry_run,
                    recorded_digest=recorded_files.get(str(relative)),
                )
                infos.append({"kind": "role_rule", "policy": "managed", **info})
                if info.get("action") in {"create", "update"}:
                    updated.append(info["path"])
        canonical_writer["files"] = infos
        plan["agents"] = [
            item
            for item in infos
            if str(item.get("path", "")).startswith(".claude/agents/")
        ]
        plan["r5_files"] = [
            item
            for item in infos
            if not str(item.get("path", "")).startswith(".claude/agents/")
            and item.get("path") not in {str(CLAUDE_REL), ".claude/settings.json"}
        ]
        settings_info = dict(canonical_writer["settings"] or {})
        for key in ("content", "template_status", "action", "kind", "policy"):
            settings_info.pop(key, None)
        plan["settings"] = settings_info
        if settings_info.get("action") == "conflict":
            plan["conflicts"].append(str(SETTINGS_REL))
        if not dry_run:
            manifest["settings"] = settings_info
        claude_info = next(
            (item for item in infos if item.get("path") == str(CLAUDE_REL)), None
        )
        if claude_info is not None:
            claude_status = str(claude_info.get("template_status") or "customized")
            plan["claude"] = {
                "path": str(CLAUDE_REL),
                "action": claude_info.get("action", "unchanged"),
                "managed_role": role,
                "digest": claude_info.get("digest")
                or (
                    _digest_file(project / CLAUDE_REL)
                    if (project / CLAUDE_REL).is_file()
                    else None
                ),
                "template_status": claude_status,
            }
            if claude_info.get("diff_summary"):
                plan["claude"]["diff_summary"] = claude_info["diff_summary"]
            if claude_status == "customized":
                plan["claude"]["sidecar"] = str(Path(str(CLAUDE_REL) + ".new"))
        else:
            plan["claude"] = None
    else:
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
        if not dry_run:
            claude_path.write_text(new_claude, encoding="utf-8")
            if claude_status == "customized" and action != "unchanged":
                # 受管块被本地改过：刷新后保留新模板块副本，便于人工核对合并。
                (project / (str(CLAUDE_REL) + ".new")).write_text(body, encoding="utf-8")

    plan["managed_files"] = _summarize_managed_files(plan["agents"], plan["claude"])
    if role == "maintainer" and maintainer_kind is not None:
        plan["maintainer"] = {
            "project_kind": maintainer_kind,
            "template": templates.MAINTAINER_TEMPLATE_BY_KIND[maintainer_kind],
            "identity_status": _maintainer_identity_status(maintainer_kind),
            "prompt_digest": _digest_text(maintainer_agent_content or ""),
            "warnings": maintainer_warnings,
        }

    contract_sync: dict[str, Any] | None = None
    if role == "manager" and (project / ".meta-flow" / "workspace.yaml").is_file():
        from .workspace import ensure_workspace_state, workspace_upgrade

        # BUG-0015：contract 是项目公共真相，安装升级的 --force 不得覆盖其自定义
        # 内容；骨架同步只补缺失文件（force=False）。
        contract_sync = workspace_upgrade(project, force=False, dry_run=dry_run)
        distribution = contract_sync.get("distribution")
        if isinstance(distribution, dict):
            plan["contract"] = distribution
        if not dry_run:
            # CHG-0042/T036：正常 mf upgrade 后补齐缺失的 CHG-0042 工作区状态，
            # 使旧安装无需手工状态文件即可被 inventory 盘点；已有文件不覆盖。
            contract_dir = Path(str(contract_sync.get("contract_dir") or ""))
            try:
                contract_rel = contract_dir.resolve().relative_to(project).as_posix()
            except ValueError:
                contract_rel = None
            ensure_workspace_state(project, contract_rel=contract_rel)

    plan["gitignore"] = ensure_gitignore(
        project, dry_run=dry_run, role=role,
        files=canonical_writer["files"] if canonical_writer else [
            *plan["agents"], plan["claude"], plan["settings"],
        ],
        workspace=contract_sync is not None,
    )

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
        manifest["install_scope"] = identity.ROLE_SCOPES.get(role) or manifest.get(
            "install_scope"
        )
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
        if canonical:
            manifest["r5_canonical"] = True
            manifest["host"] = _upgrade_host_for(project, manifest)
            manifest["rule_version"] = install_r5.CURRENT_RULE_VERSION
            manifest["artifact_digest"] = artifact.artifact_digest if artifact else None
            for item in (canonical_writer or {}).get("files", []):
                rel = str(item.get("path") or "")
                path = project / rel
                if not rel or not path.is_file():
                    continue
                entry = known.get(rel)
                if entry is None:
                    files.append(
                        {"path": rel, "digest": _digest_file(path), "action": "create"}
                    )
                    known[rel] = files[-1]
                else:
                    entry["digest"] = _digest_file(path)
        manifest["files"] = files
        for item in files:
            path = project / str(item.get("path", ""))
            if path.is_file():
                item["digest"] = _digest_file(path)
        manifest["gitignore"] = plan["gitignore"]
        manifest.pop("pending_identity", None)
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

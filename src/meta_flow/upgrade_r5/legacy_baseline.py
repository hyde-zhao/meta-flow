"""Real legacy 1.3.8 disk layout recognition for R5 upgrade plans (T033).

Pre-1.5.0 installations on disk keep the legacy templates, the legacy
``<!-- meta-flow:<role>:start -->`` managed block (workspace import for the
manager), legacy settings/hooks JSON and schema 1/2 ``install.yaml`` metadata
(with ``project_kind`` only, no ``project_type``).  Upgrade ``Plan`` must
recognise that exact unmodified legacy layout as the proven 1.3.8 baseline so
the real old project can receive a safe direct-upgrade plan, while any
customised legacy content stays an owner decision (never silently replaced).

Synthetic fixture baselines produced by ``ManifestRegistry.target_manifest``
are intentionally NOT recognised here; they keep their existing synthetic
semantics.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .. import templates
from ..host_adapter.artifacts import parse_flat_yaml
from .models import FileSpec

LEGACY_VERSIONS = {"1.3.7", "1.3.8"}
_LEGACY_HOOK_COMMANDS = {
    "mf hook pretool",
    "mf hook session-start",
    "mf hook codex-pretool",
}
_CODEX_START = "<!-- meta-flow:codex:start -->"
_CODEX_END = "<!-- meta-flow:codex:end -->"
_LEGACY_CODEX_GUIDANCE = {
    "manager": (
        "负责需求、计划、派发与验收，不读写子项目源码。"
        "从 .meta-flow/workspace.yaml 解析 contract_dir，读取其 workspace/CLAUDE.md 中的项目约定。"
        "用 mf status 和 mf task list 核实当前阶段与任务。"
    ),
    "designer": "负责契约设计、规格和接口，只写授权设计区与任务 bundle。不改生产代码、需求、路标或验收标准。",
    "worker": (
        "只执行当前子项目的一张任务卡。先运行 mf task prompt <id> 和 mf task show <id> --packet，"
        "用 mf task start <id> 领取任务后，仅在 allowed_paths 与授权过程路径内工作。"
        "长命令前后执行 mf task heartbeat <id>。自测并记录开发与交接证据后 mf task submit <id>。"
        "评审任务只写评审与交接，不修改实现。提交或阻塞后结束会话。"
    ),
    "maintainer": (
        "负责工具、模板、安装和改进包。遵循本目录 CLAUDE.md 中的项目维护范围，"
        "不接管需求、任务或验收，不自行发布。"
    ),
}
_AGENT_ATTRS = {
    "manager": "AGENT_MANAGER",
    "designer": "AGENT_DESIGNER",
    "worker": "AGENT_WORKER",
}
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


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _legacy_agent_text(role: str, project_kind: str) -> str | None:
    if role == "maintainer":
        kind = project_kind if project_kind in _MAINTAINER_AGENT_ATTRS else "pending"
        attr = _MAINTAINER_AGENT_ATTRS[kind]
    else:
        attr = _AGENT_ATTRS.get(role)
    if attr is None:
        return None
    value = getattr(templates, attr, None)
    return value if isinstance(value, str) else None


def _legacy_claude_text(role: str, project_kind: str) -> str | None:
    if role == "manager":
        attr = "MANAGER_CLAUDE"
    elif role == "designer":
        attr = "DESIGNER_CLAUDE"
    elif role == "worker":
        attr = "WORKER_CLAUDE"
    elif role == "maintainer":
        kind = project_kind if project_kind in _MAINTAINER_CLAUDE_ATTRS else "pending"
        attr = _MAINTAINER_CLAUDE_ATTRS[kind]
    else:
        return None
    value = getattr(templates, attr, None)
    return value if isinstance(value, str) else None


def _same_text(left: str, right: str | None) -> bool:
    if right is None:
        return False
    return left.rstrip("\n") == right.rstrip("\n")


def _matches_template(
    text: str, template: str | None, project_id: str | None = None
) -> bool:
    """Match an installed legacy template, allowing only `<project_id>` fill.

    Real 1.3.8 installs render ``<project_id>`` into maintainer templates.  A
    customised file differs outside that single substitution point and must
    never be mistaken for the baseline.
    """
    if template is None:
        return False
    if "<project_id>" not in template:
        return _same_text(text, template)
    normalized = text.rstrip("\n")
    if project_id is not None:
        raw = str(project_id).strip()
        if raw and raw != "pending":
            if normalized == template.replace("<project_id>", raw).rstrip("\n"):
                return True
        elif normalized == template.rstrip("\n"):
            return True
        # Pending installs backfilled later keep the literal placeholder.
        return normalized == template.rstrip("\n")
    parts = template.rstrip("\n").split("<project_id>")
    if len(parts) == 1:
        return normalized == parts[0]
    pattern = re.escape(parts[0]) + r"(?P<pid>[^\n]+)"
    for index, part in enumerate(parts[1:], start=1):
        if index < len(parts) - 1:
            pattern += re.escape(part) + r"(?P=pid)"
        else:
            pattern += re.escape(part)
    return re.fullmatch(pattern, normalized) is not None


def _legacy_codex_agents_text(role: str) -> str | None:
    guidance = _LEGACY_CODEX_GUIDANCE.get(role)
    if guidance is None:
        return None
    return (
        f"{_CODEX_START}\n"
        f"## Meta Flow · {role}\n\n"
        f"在本目录启动独立 Codex 会话。先运行 `mf role --json`，确认角色为 {role}、\n"
        "会话 ID 与当前宿主一致且有 session-start 锚点。异常时暂停写入并检查 hooks。\n"
        f"{guidance}\n\n"
        "遵循任务包的读取、写入和验收边界。缺少输入时报告阻塞，不自行扩大权限。\n"
        "不要在同一会话切换角色或自审。独立评审需要不同 owner 和新会话。\n"
        "归档默认不可读。创建远程、推送、发布和部署前须获得用户明确授权。\n"
        f"{_CODEX_END}\n"
    )


def _legacy_managed_block(text: str, role: str, *, allow_import: bool) -> bool:
    start = templates.MANAGED_BLOCK_START.format(role=role)
    end = templates.MANAGED_BLOCK_END.format(role=role)
    if text.count(start) != 1 or text.count(end) != 1:
        return False
    if text.index(start) > text.index(end):
        return False
    before, rest = text.split(start, 1)
    if before.strip():
        return False
    inner, after = rest.split(end, 1)
    if after.strip():
        return False
    body = inner.strip()
    if not body:
        return False
    if allow_import and body.startswith("@") and len(body.splitlines()) == 1:
        return True
    return False


def _matches_agent(
    text: str, role: str, project_kind: str, project_id: str | None = None
) -> bool:
    current = _legacy_agent_text(role, project_kind)
    if _matches_template(text, current, project_id):
        return True
    # The bundled 1.3.8 wheel predates the dialog authorization wording.
    # Reconstruct the complete shipped text, then compare including all other lines.
    if current is None:
        return False
    original = current
    if role == "manager":
        original = original.replace(
            '外部动作（ROLE-R18）仅限 manager/maintainer。助手用 AskUserQuestion 或宿主等价工具说明动作与影响，\n用户同意后由助手通过 CLI 记录 dialog 授权并核对回执再执行。拒绝或未答时停止，不得伪造确认。\n',
            '外部动作（ROLE-R18）：仅 manager/maintainer 可经用户显式确认后执行，会话内确认\n+ CLI 记录 + ledger；无确认 fail-closed，AI 不得自授权或伪造确认。\n',
        )
    if role == "maintainer" and project_kind == "meta-flow":
        original = original.replace(
            '外部动作授权仅限 manager/maintainer。由助手用 AskUserQuestion 或宿主等价工具询问。\n',
            '外部动作授权：仅 manager/maintainer；`mf maintainer authorize-external`（用户终端）\n或会话内用户确认后 CLI 记录 + ledger；无授权 fail-closed，AI 不得静默自授权。\n',
        )
        original = original.replace(
            '- 推送、发布、部署、网络、全局安装、卸载和凭据变更前说明项目、目标、候选和影响。\n- 用户明确同意后，助手用 `mf maintainer authorize-external --source dialog` 记录动作、原因和用户原话，\n  核对本会话短时授权回执后执行获准操作。拒绝、未答、范围不明时停止，不得自行授权。\n- 授权文件只能经 CLI 写入，禁止直接改写或伪造确认。\n',
            "- `git push/merge/tag/fetch/pull`、发布/部署、网络、真实安装/卸载、凭据变更\n  仍需用户显式授权：用户在终端运行\n  `mf maintainer authorize-external --action '<动作>' --reason '<原因>'`（短时有效），\n  guard 才放行；无授权 BLOCKED，不得静默执行。\n- 授权文件只能由用户终端写入；AI/工具层伪造会被拒绝。\n",
        )
    return _matches_template(text, original, project_id)


def _matches_claude(
    text: str, role: str, project_kind: str, project_id: str | None = None
) -> bool:
    expected = _legacy_claude_text(role, project_kind)
    start = templates.MANAGED_BLOCK_START.format(role=role)
    end = templates.MANAGED_BLOCK_END.format(role=role)
    if start in text or end in text:
        if text.count(start) != 1 or text.count(end) != 1:
            return False
        if text.index(start) > text.index(end):
            return False
        before, rest = text.split(start, 1)
        if before.strip():
            return False
        inner, after = rest.split(end, 1)
        if after.strip():
            return False
        body = inner.strip()
        if not body:
            return False
        if role == "manager" and body.startswith("@") and len(body.splitlines()) == 1:
            return True
        return _matches_template(body, expected, project_id)
    return _matches_template(text, expected, project_id)


def _matches_agents(text: str, role: str) -> bool:
    expected = _legacy_codex_agents_text(role)
    if expected is not None and _same_text(text, expected):
        return True
    short = f"# Codex\n角色见 CLAUDE.md（{role}）"
    return _same_text(text, short)


def _hook_entries_are_legacy(entries: Any) -> bool:
    if not isinstance(entries, list) or not entries:
        return False
    for entry in entries:
        if not isinstance(entry, dict):
            return False
        if set(entry) - {"matcher", "hooks"}:
            return False
        hooks = entry.get("hooks")
        if not isinstance(hooks, list) or not hooks:
            return False
        for item in hooks:
            if not isinstance(item, dict):
                return False
            if set(item) - {"type", "command"}:
                return False
            if item.get("type") != "command":
                return False
            if str(item.get("command") or "") not in _LEGACY_HOOK_COMMANDS:
                return False
    return True


def _is_legacy_settings(text: str, role: str) -> bool:
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    if "version" in payload:
        return False
    if set(payload) - {"agent", "hooks", "worktree"}:
        return False
    if payload.get("agent") != role:
        return False
    worktree = payload.get("worktree")
    if worktree is not None:
        if not isinstance(worktree, dict):
            return False
        if set(worktree) - {"bgIsolation"}:
            return False
        if worktree.get("bgIsolation") != "none" or role != "worker":
            return False
    hooks = payload.get("hooks")
    if hooks is None:
        return False
    if not isinstance(hooks, dict):
        return False
    if set(hooks) - {"PreToolUse", "SessionStart"}:
        return False
    if "PreToolUse" not in hooks:
        return False
    for entries in hooks.values():
        if not _hook_entries_are_legacy(entries):
            return False
    return True


def _is_legacy_codex_hooks(text: str, from_version: str) -> bool:
    try:
        payload = json.loads(text)
    except (TypeError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    if set(payload) - {"hooks", "version"}:
        return False
    version = payload.get("version")
    if version is not None and str(version) != from_version:
        return False
    hooks = payload.get("hooks")
    if not isinstance(hooks, dict):
        return False
    if set(hooks) - {"PreToolUse", "SessionStart"}:
        return False
    for entries in hooks.values():
        if not _hook_entries_are_legacy(entries):
            return False
    return True


def _is_legacy_install_yaml(text: str, from_version: str) -> bool:
    fields = parse_flat_yaml(text)
    schema = str(fields.get("schema") or "").strip()
    if schema not in {"1", "2"}:
        return False
    version = str(fields.get("version") or fields.get("tool_version") or "").strip()
    if version and version != from_version:
        return False
    return True


def is_real_legacy_install(
    root: str | Path,
    *,
    role: str,
    host: str,
    project_kind: str,
    from_version: str | None,
) -> bool:
    """Return True when ``root`` holds the real unmodified 1.3.8 layout."""
    if from_version not in LEGACY_VERSIONS:
        return False
    base = Path(root)
    install_path = base / ".meta-flow" / "install.yaml"
    if not install_path.is_file():
        return False
    try:
        text = install_path.read_text(encoding="utf-8")
    except OSError:
        return False
    fields = parse_flat_yaml(text)
    if str(fields.get("schema") or "").strip() not in {"1", "2"}:
        return False
    if str(fields.get("version") or fields.get("tool_version") or "").strip() not in {
        "",
        str(from_version),
    }:
        return False
    if not (
        "files" in fields
        or "workspace_root" in fields
        or "project_dir" in fields
        or "tool_version" in fields
        or "project_type" not in fields
    ):
        return False
    # Keep synthetic ManifestRegistry baselines (which include project_type
    # and no real install fields) out of real-legacy recognition.
    if "project_type" in fields and not (
        "files" in fields or "workspace_root" in fields or "project_dir" in fields
    ):
        return False
    return True


def _current_spec(
    rel: str, current: bytes, fallback: FileSpec | None, target: FileSpec, from_version: str
) -> FileSpec:
    kind = fallback.kind if fallback is not None else target.kind
    policy = fallback.policy if fallback is not None else target.policy
    return FileSpec(
        path=rel,
        kind=kind,
        policy=policy,
        content=current,
        mode=0o644,
        shared_id=fallback.shared_id if fallback is not None else target.shared_id,
        version=from_version,
    )


def legacy_file_baseline(
    rel: str,
    current_bytes: bytes | None,
    fallback: FileSpec | None,
    target: FileSpec,
    *,
    role: str,
    project_kind: str,
    from_version: str,
    project_id: str | None = None,
) -> FileSpec | None:
    """Return the effective baseline for one target path in a real legacy tree."""
    if rel == f".claude/agents/{role}.md":
        if current_bytes is not None and _matches_agent(
            _decode(current_bytes), role, project_kind, project_id
        ):
            return _current_spec(rel, current_bytes, fallback, target, from_version)
        return None
    if rel == "AGENTS.md":
        if current_bytes is not None and _matches_agents(_decode(current_bytes), role):
            return _current_spec(rel, current_bytes, fallback, target, from_version)
        return None
    if rel == "CLAUDE.md":
        if current_bytes is not None and _matches_claude(
            _decode(current_bytes), role, project_kind, project_id
        ):
            return _current_spec(rel, current_bytes, fallback, target, from_version)
        return None
    if rel == ".claude/settings.json":
        if current_bytes is not None and _is_legacy_settings(
            _decode(current_bytes), role
        ):
            return _current_spec(rel, current_bytes, fallback, target, from_version)
        return None
    if rel == ".codex/hooks.json":
        if current_bytes is not None and _is_legacy_codex_hooks(
            _decode(current_bytes), from_version
        ):
            return _current_spec(rel, current_bytes, fallback, target, from_version)
        return None
    if rel == ".meta-flow/install.yaml":
        if current_bytes is not None and _is_legacy_install_yaml(
            _decode(current_bytes), from_version
        ):
            return _current_spec(rel, current_bytes, fallback, target, from_version)
        return None
    if rel.startswith(".claude/skills/") or rel.startswith(".meta-flow/anchors/"):
        return None
    return fallback


def legacy_merged_target(
    rel: str,
    current_bytes: bytes | None,
    candidate: FileSpec,
    *,
    role: str,
    project_kind: str,
) -> bytes | None:
    """Merge legacy user/import content into the canonical target entry text."""
    if current_bytes is None or rel not in {"CLAUDE.md", "AGENTS.md"}:
        return None
    from .. import install_r5

    current_text = _decode(current_bytes)
    target_text = candidate.content.decode("utf-8")
    if rel == "CLAUDE.md":
        if not _matches_claude(current_text, role, project_kind):
            return None
        try:
            merged = install_r5.merge_entry_text(current_text, target_text, role)
        except Exception:  # noqa: BLE001 - malformed legacy markers stay conflict
            return None
    else:
        if not _matches_agents(current_text, role):
            return None
        try:
            merged = install_r5.merge_agents_text(current_text, target_text, role)
        except Exception:  # noqa: BLE001 - malformed legacy markers stay conflict
            return None
    encoded = merged.encode("utf-8")
    if encoded == candidate.content:
        return None
    return encoded


__all__ = [
    "LEGACY_VERSIONS",
    "is_real_legacy_install",
    "legacy_file_baseline",
    "legacy_merged_target",
]

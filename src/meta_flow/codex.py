"""Codex 项目入口与 PreToolUse 协议适配。角色、任务和守卫复用 mf。"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

import yaml

from . import guard, install, install_r5, policy, roles
from .host_adapter.artifacts import (
    INSTALL_YAML_SCHEMA,
    InstallArtifact,
    default_agent_from_settings,
    managed_entry_text,
    parse_rule_paragraphs,
    settings_document,
    valid_agent_header,
)
from .host_adapter.disk import _check_role_skills, _instruction_entry
from .host_adapter.rules import CURRENT_RULE_VERSION, ROLE_RULE_IDS, ROLE_RULES
from .install import (
    InstallError,
    _digest_file,
    _managed_block_body,
    _write_manifest,
    load_install_manifest,
)
from .inventory.entries import (
    ENTRY_SPEC,
    _project_id_text,
    _project_ids_differ,
    _registration,
    hosts_from_evidence,
    legacy_claude_digests,
    workspace_project_conflict,
)
from .inventory.fsutil import read_json
from .workspace import registered_subprojects, resolve_contract

START = "<!-- meta-flow:codex:start -->"
END = "<!-- meta-flow:codex:end -->"
GUIDANCE = {
    "manager": (
        "负责需求、计划、派发与验收，不读写子项目源码。"
        "从 .meta-flow/workspace.yaml 解析 contract_dir，读取其 workspace/CLAUDE.md 中的项目约定。"
        "用 mf status 和 mf task list 核实当前阶段与任务。"
    ),
    "designer": (
        "负责契约设计、规格和接口，只写授权设计区与任务 bundle。"
        "不改生产代码、需求、路标或验收标准。"
    ),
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
HOOKS = {
    "SessionStart": {"hooks": [{"type": "command", "command": "mf hook session-start"}]},
    "PreToolUse": {
        "matcher": "^(Bash|apply_patch)$",
        "hooks": [{"type": "command", "command": "mf hook codex-pretool"}],
    },
}


def _rules_for_legacy(role: str) -> str:
    if role not in ROLE_RULES:
        return ""
    return "\n".join(
        ROLE_RULES[role][rule_id] for rule_id in ROLE_RULE_IDS[role]
    )


def _instructions(text: str, role: str, remove: bool) -> str:
    if START in text or END in text:
        if text.count(START) != 1 or text.count(END) != 1 or text.index(START) > text.index(END):
            raise InstallError("AGENTS.md 的 meta-flow:codex 标记损坏或重复")
        before, _, tail = text.partition(START)
        after = tail.partition(END)[2].removeprefix("\r").removeprefix("\n")
    else:
        before, after = "", text
    if remove:
        return before + after
    rules = _rules_for_legacy(role)
    return (
        before
        + f"""{START}
## Meta Flow · {role}

在本目录启动独立 Codex 会话。先运行 `mf role --json`，确认角色为 {role}、
会话 ID 与当前宿主一致且有 session-start 锚点。异常时暂停写入并检查 hooks。
{GUIDANCE[role]}

{rules}

遵循任务包的读取、写入和验收边界。缺少输入时报告阻塞，不自行扩大权限。
不要在同一会话切换角色或自审。独立评审需要不同 owner 和新会话。
归档默认不可读。创建远程、推送、发布和部署前须获得用户明确授权。
{END}
"""
        + after
    )


def _hooks(text: str, remove: bool) -> str:
    data = json.loads(text) if text else {"hooks": {}}
    if not isinstance(data, dict) or not isinstance(data.setdefault("hooks", {}), dict):
        raise InstallError("hooks.json 缺少 hooks 对象")
    events = data["hooks"]
    changed = data.pop("version", None) is not None
    for event, group in HOOKS.items():
        groups = events.get(event, [])
        if not isinstance(groups, list):
            raise InstallError(f"hooks.json 的 {event} 必须是数组")
        if remove and group in groups:
            groups.remove(group)
            if not groups:
                del events[event]
            changed = True
        elif not remove and group not in groups:
            events.setdefault(event, []).append(group)
            changed = True
    if not changed:
        return text
    if remove and data == {"hooks": {}}:
        return ""
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def _valid_claude_hooks(events: Any, role: str, *, legacy: bool) -> bool:
    if not isinstance(events, dict):
        return False
    expected = json.loads(settings_document(role, ""))["hooks"]
    for event in ("SessionStart", "PreToolUse"):
        groups = events.get(event)
        if not isinstance(groups, list):
            return False
        required = expected[event][0]
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                continue
            if required["hooks"][0] not in group["hooks"]:
                continue
            matcher = group.get("matcher")
            if not isinstance(matcher, str) or not matcher:
                continue
            if event == "SessionStart":
                try:
                    if re.fullmatch(matcher, "startup"):
                        break
                except (re.error, OverflowError, RecursionError):
                    continue
            elif matcher == required["matcher"] or (
                legacy and matcher == "Read|Write|Edit|MultiEdit|NotebookEdit|Grep|Glob|Bash"
            ):
                break
        else:
            return False
    return True


def _check_claude_entries(path: Path, role: str, legacy: dict[str, str]) -> None:
    """Validate the existing selection chain without replacing user content."""
    instructions = []
    marker_versions = {}
    for kind, template, required in ENTRY_SPEC["claude-code"]:
        if not required:
            continue
        rel = template.format(role=role)
        entry, _ = install_r5._target_path(path, rel)
        if not entry.is_file():
            raise InstallError(f"Claude Code 入口缺失: {entry}")
        if kind == "settings":
            settings = read_json(entry)
            if (
                not isinstance(settings, dict)
                or settings.get("agent") != role
                or default_agent_from_settings(settings) != role
                or not _valid_claude_hooks(settings.get("hooks"), role, legacy=bool(legacy))
            ):
                raise InstallError(f"Claude Code 设置选择链无效: {entry}")
            continue
        try:
            text = entry.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise InstallError(f"Claude Code 入口不可读: {entry}") from exc
        if legacy:
            if _digest_file(entry) != legacy[rel] or (
                kind == "instructions" and not _managed_block_body(text, role)
            ):
                raise InstallError(f"旧版 Claude Code 入口与登记不符: {entry}")
            continue
        _, marker, terminated = managed_entry_text(text)
        if (
            not terminated
            or not marker
            or marker.get("role") != role
            or marker.get("host") != "claude-code"
            or (kind == "agent" and not valid_agent_header(text, role))
            or not set(ROLE_RULE_IDS[role]).issubset(parse_rule_paragraphs(text, role))
        ):
            raise InstallError(f"Claude Code 入口角色或正文无效: {entry}")
        marker_versions[rel] = marker["version"]
        instructions.append(
            _instruction_entry(
                rel, host="claude-code", kind="role-file" if kind == "agent" else "claude-md",
                role=role, text=text,
            )
        )

    if legacy:
        return
    # Skills may still be pending installation. Only the two existing entry
    # documents must pass the disk reader's trigger and version checks here.
    findings: list[dict[str, Any]] = []
    _check_role_skills(instructions, [], role, "claude-code", findings)
    for finding in findings:
        if finding["code"] in {"SKILL_TRIGGER_INVALID", "OLD_RULE_VERSION", "UNKNOWN_RULE_VERSION"}:
            raise InstallError(f"{finding['code']}: {finding['message']}")
    # A separate header must not mask a malformed inner marker.
    for rel, version in marker_versions.items():
        if version != CURRENT_RULE_VERSION:
            raise InstallError(f"Claude Code 入口规则版本 {version} 与 {CURRENT_RULE_VERSION} 不符: {rel}")


def _canonical_artifact(path: Path, manifest: dict[str, Any]):
    role = str(manifest.get("role") or "")
    if role not in install_r5.ROLE_IDS:
        return None
    project_id, project_kind = install_r5.manifest_identity(manifest)
    canonical = str(manifest.get("schema")) == str(INSTALL_YAML_SCHEMA)
    if not install_r5.canonical_ready(project_id, project_kind):
        if canonical:
            raise InstallError(f"安装记录项目身份不完整: {path}")
        return None
    recorded = manifest.get("host")
    if ("host" in manifest or canonical) and recorded not in install_r5.CANONICAL_HOSTS:
        raise InstallError(f"安装记录宿主不可解析: {path}")
    legacy = legacy_claude_digests(manifest, role)
    if (
        str(manifest.get("schema")) == "1"
        and manifest.get("tool_version") == "1.3.8"
        and not recorded
        and not legacy
    ):
        raise InstallError(f"旧版 Claude Code 登记不完整: {path}")
    anchor, st = install_r5._target_path(path, f".meta-flow/anchors/{role}.json")
    if st:
        data = read_json(anchor)
        if not isinstance(data, dict):
            raise InstallError(f"安装锚点不可读: {anchor}")
        if (
            data.get("role") != role
            or data.get("project_id") != project_id
            or data.get("host") not in install_r5.CANONICAL_HOSTS
            or (recorded and recorded != data["host"])
        ):
            raise InstallError(f"安装锚点与安装记录冲突: {anchor}")
        recorded = data["host"]
    hosts = hosts_from_evidence(path, role, [path], recorded, "claude-code" if legacy else None)
    host = "both" if "claude-code" in hosts else "codex"
    if host == "both":
        # Adding Codex cannot supply missing Claude entries. Do not register a
        # broken peer as a working second installation.
        _check_claude_entries(path, role, legacy)
    return install_r5.render_artifact(role, host, project_id, project_kind)


def _plan_gitignore(
    path: Path, role: str, artifact: InstallArtifact | None, changes: dict[Path, bytes | None]
) -> tuple[Path, list[dict[str, Any]]] | None:
    """Preview the owning repository's block using the final, merged files."""
    repo = install._mirror_root(path)
    if not install._is_git_repo(repo):
        return None
    target, st = install_r5._target_path(repo, ".gitignore")
    if st:
        if not target.is_file():
            raise InstallError(f"Git 忽略规则不是普通文件: {target}")
        try:
            lines = target.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError) as exc:
            raise InstallError(f"Git 忽略规则不可读: {target}") from exc
        markers = [install.GITIGNORE_BLOCK_START, install.GITIGNORE_BLOCK_END]
        if [line for line in lines if line in markers] not in ([], markers):
            raise InstallError(f"Git 忽略规则受管标记损坏或重复: {target}")

    expected = (
        {item.path: item.content for item in artifact.files}
        if artifact else {
            "AGENTS.md": _instructions("", role, False).encode(),
            ".codex/hooks.json": _hooks("", False).encode(),
        }
    )
    files = []
    for rel, content in expected.items():
        entry = path / rel
        actual = changes[entry] if entry in changes else entry.read_bytes()
        custom = actual != content
        if custom and rel == "CLAUDE.md" and actual:
            # The workspace's generated import belongs to the installation.
            generated = install._workspace_claude_import(path)
            if generated:
                imported = install_r5.merge_entry_text(
                    generated, content.decode(), role, preserve_arbitrary=True
                )
                custom = actual != imported.encode()
        files.append({"path": rel, "user_content": custom,
                      "kind": artifact.file_map()[rel].kind if artifact else None})
    if install.ensure_gitignore(path, role=role, files=files, dry_run=True)["updated"]:
        return target, files
    return None


def configure(
    project: Path, *, workspace: bool = False, remove: bool = False, dry_run: bool = False
) -> list[Path]:
    """先校验所有目标，避免子项目配置错误时只安装了部分角色。"""
    root = project.expanduser().resolve()
    targets = [root]
    if workspace:
        contract = resolve_contract(root)
        if not (root / ".meta-flow/workspace.yaml").is_file():
            raise InstallError("--workspace 须指定工作区根")
        for path in [contract, root / ".meta-flow/maintainer"]:
            if (path / ".meta-flow/install.yaml").is_file():
                targets.append(path)
        targets.extend(item["path"] for item in registered_subprojects(contract))
    changes: dict[Path, bytes | None] = {}
    mirrors: dict[Path, list[tuple[Path, str, list[dict[str, Any]]]]] = {}
    modes: dict[Path, int] = {}
    state_updates: list[tuple[Path, dict[str, Any]]] = []
    state_creations: dict[Path, dict[str, Any]] = {}
    for path in targets:
        if not path.resolve().is_relative_to(root):
            raise InstallError(f"工作区外的目录需单独指定 --project-dir: {path}")
        for rel in (install_r5.MANIFEST_REL, install_r5.LEGACY_STATE_REL):
            record, st = install_r5._target_path(path, rel.as_posix())
            if st and not record.is_file():
                raise InstallError(f"安装记录不是普通文件: {record}")
        # Compare independent records before merging can mask a scalar project ID.
        raw_manifest = _registration(path, install_r5.MANIFEST_REL.as_posix(), [path])
        state = _registration(path, install_r5.LEGACY_STATE_REL.as_posix(), [path])
        raw_role = raw_manifest.get("role") or state.get("role")
        if isinstance(raw_role, str) and raw_role in GUIDANCE:
            records = (raw_manifest, state,
                       _registration(path, f".meta-flow/anchors/{raw_role}.json", [path]))
            projects = [
                record.get("project_id") for record in records
                if record.get("role") == raw_role and _project_id_text(record.get("project_id")).strip()
            ]
            if any(workspace_project_conflict(path, [path], pid)
                   or _project_ids_differ(projects[0], pid) for pid in projects):
                raise InstallError(f"工作区与安装记录的项目身份冲突: {path}")
        try:
            manifest = load_install_manifest(path)
        except UnicodeError as exc:
            raise InstallError(f"安装记录编码无效: {path}") from exc
        role = manifest.get("role")
        if not isinstance(role, str) or role not in GUIDANCE:
            raise InstallError(f"无法识别安装角色: {path}")
        if workspace_project_conflict(path, [path], manifest.get("project_id")):
            raise InstallError(f"工作区与安装记录的项目身份冲突: {path}")
        artifact = _canonical_artifact(path, manifest) if not remove else None
        if artifact is not None:
            modes.update({path / item.path: item.mode for item in artifact.files})
        for target in (path / "AGENTS.md", path / ".codex/hooks.json"):
            if target.is_symlink() or target.parent.is_symlink():
                raise InstallError(f"拒绝修改符号链接: {target}")
            if target.parent.exists() and not target.parent.is_dir():
                raise InstallError(f"配置文件父路径不是目录: {target.parent}")
            old_bytes = target.read_bytes() if target.exists() else b""
            old = old_bytes.decode("utf-8", errors="replace") if old_bytes else ""
            new_bytes: bytes | None
            if target.name == "AGENTS.md":
                if artifact is not None:
                    if remove:
                        restored = install_r5.restore_agents_text(old, role)
                        new_bytes = restored.encode("utf-8") if restored is not None else None
                    else:
                        target_text = artifact.file_map()["AGENTS.md"].text
                        merged = install_r5.merge_agents_text(old, target_text, role)
                        new_bytes = merged.encode("utf-8")
                        # Merge validates the markers, but rebuilding an already
                        # current entry would move or drop notes outside the user block.
                        generated = target_text.partition(install_r5.USER_START)[0]
                        before, marker, _ = old.partition(install_r5.USER_START)
                        if (
                            marker and generated in before
                            and managed_entry_text(old) == managed_entry_text(target_text)
                            and install_r5.CODEX_START not in old
                        ):
                            new_bytes = old_bytes
                elif remove and (
                    "<!-- mf:managed:start role=" in old
                    or "<!-- mf:user:start id=custom -->" in old
                ):
                    restored = install_r5.restore_agents_text(old, role)
                    new_bytes = restored.encode("utf-8") if restored is not None else None
                else:
                    new_text = _instructions(old, role, remove)
                    new_bytes = new_text.encode("utf-8") if new_text else None
            else:
                if artifact is not None:
                    hooks_bytes = artifact.file_map()[".codex/hooks.json"].content
                    merged_hooks = install_r5.merge_codex_hooks(
                        old if old_bytes else None, hooks_bytes, remove=remove
                    )
                    new_bytes = merged_hooks.get("content")
                elif remove and (
                    "mf hook codex-pretool" in old
                    and "hooks" in old
                    and START not in old
                ):
                    merged_hooks = install_r5.merge_codex_hooks(old, None, remove=True)
                    new_bytes = merged_hooks.get("content")
                else:
                    new_text = _hooks(old, remove)
                    new_bytes = new_text.encode("utf-8") if new_text else None
            if new_bytes != old_bytes:
                changes[target] = new_bytes
        if artifact is not None and not remove:
            # A new dual-host manifest requires readable native entries on both
            # hosts. Only migrate the digest-checked 1.3.8 templates.
            if legacy_claude_digests(manifest, role):
                files = artifact.file_map()
                for kind, template, _ in ENTRY_SPEC["claude-code"]:
                    rel = template.format(role=role)
                    target, _ = install_r5._target_path(path, rel)
                    current = target.read_bytes()
                    content = files[rel].content
                    if kind == "instructions":
                        content = install_r5.merge_entry_text(
                            current.decode("utf-8"), files[rel].text, role
                        ).encode("utf-8")
                    elif kind == "settings":
                        content = install_r5.merge_settings(
                            current.decode("utf-8"), content, role
                        )["content"]
                    if current != content:
                        changes[target] = content
            # Include native project skills for each selected host. Never
            # replace a local reviewer or a customised skill during setup.
            for item in artifact.files:
                if item.path not in {
                    ".meta-flow/install.yaml",
                    f".meta-flow/anchors/{role}.json",
                } and item.kind not in {"skill", "reviewer"}:
                    continue
                target, st = install_r5._target_path(path, item.path)
                old_bytes = target.read_bytes() if st else b""
                if st and item.kind in {"skill", "reviewer"} and old_bytes != item.content:
                    if item.policy == "managed":
                        raise InstallError(f"正式技能与安装目标冲突，保留原件，请核对: {target}")
                    continue
                if old_bytes != item.content:
                    changes[target] = item.content
            # Preserve the original local binding before replacing the manifest.
            # The rendered manifest already carries the selected host.
            if (
                not install_r5.legacy_state_path(path).exists()
                and (path / install_r5.MANIFEST_REL).is_file()
            ):
                state_creations[path] = manifest
        if not remove:
            plan = _plan_gitignore(path, role, artifact, changes)
            if plan:
                target, files = plan
                mirrors.setdefault(target, []).append((path, role, files))
        if remove:
            has_claude = (path / ".claude").exists() or (path / "CLAUDE.md").exists()
            mf_host = str(manifest.get("host") or "")
            if has_claude and mf_host in {"both", "codex"}:
                role_artifact = install_r5.render_artifact(
                    role,
                    "claude-code",
                    str(install_r5.manifest_identity(manifest)[0]),
                    str(install_r5.manifest_identity(manifest)[1]),
                )
                for item in role_artifact.files:
                    if item.path not in {
                        ".meta-flow/install.yaml",
                        f".meta-flow/anchors/{role}.json",
                    }:
                        continue
                    target = path / item.path
                    if target.is_symlink() or target.parent.is_symlink():
                        raise InstallError(f"拒绝修改符号链接: {target}")
                    old_bytes = target.read_bytes() if target.exists() else b""
                    if old_bytes != item.content:
                        changes[target] = item.content
                state_updates.append((path, {"host": "claude-code"}))
            elif (path / ".meta-flow/install.yaml").is_file() and mf_host in {
                "both",
                "codex",
            }:
                state_updates.append((path, {"host": None}))
    if not dry_run:
        for plans in mirrors.values():
            for path, role, files in plans:
                install.ensure_gitignore(path, role=role, files=files)
        for path, source in state_creations.items():
            install_r5.write_legacy_state(path, source)
        for target, content in changes.items():
            if content is not None:
                # A new managed file must match its artifact even under umask
                # 0002. Keep existing permissions on merged user files.
                if target in modes and not target.exists():
                    install_r5._write_bytes_atomic(target, content, modes[target])
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content)
            else:
                if target.exists():
                    target.unlink()
        for path, fields in state_updates:
            manifest = load_install_manifest(path)
            changed_manifest = False
            for key, value in fields.items():
                if value is None:
                    if key in manifest:
                        manifest.pop(key, None)
                        changed_manifest = True
                elif manifest.get(key) != value:
                    manifest[key] = value
                    changed_manifest = True
            if changed_manifest:
                if install_r5.load_legacy_state(path) is not None:
                    install_r5.write_legacy_state(path, manifest)
                else:
                    _write_manifest(path, manifest)
    return [*(install_r5.legacy_state_path(path) for path in state_creations), *changes, *mirrors]


def _patch_paths(command: str) -> list[str]:
    lines = command.rstrip().split("\n")
    if lines[0].strip() != "*** Begin Patch" or lines[-1].strip() != "*** End Patch":
        return []
    paths = []
    for line in lines[1:-1]:
        line = line.removesuffix("\r")
        if line == "*** End of File":
            continue
        match = re.fullmatch(r"\*\*\* (?:Add File|Delete File|Update File|Move to): (.+)", line)
        if match:
            name = match[1]
            if name != name.strip() or "\x00" in name:
                return []
            paths.append(name)
        elif line.lstrip().startswith("***"):
            return []
    return paths


def pretool(payload: dict[str, Any]) -> dict[str, Any] | None:
    """一个补丁的所有写入路径（包括重命名两端）必须通过相同守卫。"""
    sid = payload.get("session_id")
    cwd = payload.get("cwd")
    if not isinstance(sid, str) or not sid.strip() or not isinstance(cwd, str) or not cwd:
        return guard._deny("Codex 缺少 session_id 或 cwd")
    anchor = roles.read_anchor(Path(cwd), sid)
    if not anchor or anchor.get("source") != "session-start" or anchor.get("session_id") != sid:
        return guard._deny("请检查 Codex SessionStart 信任与角色锚点，重新启动会话")
    # Only the host event matched against this project's SessionStart may
    # supply a missing runtime session. Never persist it in process env.
    snapshot = guard.task_access.REQUEST.set({})
    token = roles.codex_hook_session.set(sid)
    try:
        return _bound_pretool(payload, anchor)
    finally:
        roles.codex_hook_session.reset(token)
        guard.task_access.REQUEST.reset(snapshot)


def _bound_pretool(payload: dict[str, Any], anchor: dict[str, Any]) -> dict[str, Any] | None:
    tool = payload.get("tool_name")
    if not isinstance(tool, str) or not tool.strip():
        return guard._deny("缺少 Codex 工具名")
    if tool != "apply_patch":
        return guard.pretool_decision(payload, anchor=anchor)
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str) or not command.strip():
        return guard._deny("缺少 Codex 工具命令")
    try:
        config = policy.Policy(Path(anchor["workspace_root"])) if anchor.get("workspace_root") else None
    except (ValueError, OSError, yaml.YAMLError, RuntimeError):
        return guard._deny("POLICY-001 策略无效，请核对 mf policy validate")
    # Check every path against one snapshot. Audit paths, never patch contents.
    paths = _patch_paths(command)
    decision = None if paths else guard._deny("无法确定 Codex 补丁写入路径")
    for path in paths:
        decision = guard.pretool_decision(
            {**payload, "tool_name": "Edit", "tool_input": {"file_path": path}},
            anchor=anchor, **({"batch_policy": config} if config else {}),
        )
        if config:
            config.record(tool, path, "deny" if decision else "allow")
        if decision:
            break
    return decision


def run_hook() -> int:
    try:
        payload = json.load(sys.stdin)
        decision = pretool(payload) if isinstance(payload, dict) else guard._deny("无效事件")
    except (ValueError, OSError, roles.RoleError) as exc:
        decision = guard._deny(f"Codex 事件检查失败: {exc}")
    if decision:
        print(json.dumps(decision, ensure_ascii=False))
    return 0

"""R5 install/upgrade bridge for the real ``mf install``/``mf upgrade`` paths.

T025 / CHG-0045 / DESIGN-R5-ENTRY §3.2: fresh installs and legacy 1.3.8
upgrades must write the HostAdapter generated install artifact bytes (unique
rule source), preserve user sections/settings/hooks/reviewer customisations and
leave legacy manifests readable.  Everything here works on explicit local
directories only; callers provide isolated roots in tests.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

from . import identity
from .host_adapter import (
    CURRENT_RULE_VERSION,
    HOST_IDS,
    PROJECT_KINDS,
    ROLE_IDS,
    render_install_artifact,
    validate_install_artifacts,
)
from .host_adapter.artifacts import (
    lstat_no_symlinks,
    parse_flat_yaml,
    parse_json_document,
    safe_relative_parts,
)

MANIFEST_REL = Path(".meta-flow/install.yaml")
LEGACY_STATE_REL = Path(".meta-flow/install-state.yaml")
CANONICAL_HOSTS = ("claude-code", "codex", "both")
USER_START = "<!-- mf:user:start id=custom -->"
USER_END = "<!-- mf:user:end id=custom -->"
DEFAULT_USER_BODY = "\n## 用户自定义区域\n\n（升级保留此区域内容）\n"
CODEX_START = "<!-- meta-flow:codex:start -->"
CODEX_END = "<!-- meta-flow:codex:end -->"
LEGACY_STATE_MARKER = "r5_canonical"


class _Errors:
    """Late-bound InstallError factory (install imports this module)."""

    @staticmethod
    def make(message: str, code: int = 1) -> Exception:
        from .install import InstallError

        return InstallError(message, code)


def _err(message: str, code: int = 1) -> Exception:
    return _Errors.make(message, code)


def digest_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def digest_text(text: str) -> str:
    return digest_bytes(text.encode("utf-8"))


def canonical_ready(project_id: Any, project_kind: Any) -> bool:
    pid = str(project_id or "").strip()
    kind = str(project_kind or "").strip()
    return (
        bool(pid)
        and pid != identity.PENDING
        and kind in PROJECT_KINDS
    )


def resolve_identity(
    role: str,
    *,
    workspace_root: str | Path | None = None,
    contract_dir: str | Path | None = None,
    project: str | Path | None = None,
) -> dict[str, Any]:
    """Mirror install._install_identity_fields without importing install.py."""
    found: dict[str, Any] | None = None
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


def manifest_identity(manifest: Mapping[str, Any]) -> tuple[str, str]:
    pid = str(manifest.get("project_id") or "").strip()
    kind = str(manifest.get("project_kind") or manifest.get("project_type") or "").strip()
    if kind not in PROJECT_KINDS:
        derived, _missing = identity.normalize_project_kind(kind, pid)
        kind = str(derived or kind)
    return pid, kind


def manifest_identity_ready(manifest: Mapping[str, Any]) -> bool:
    pid, kind = manifest_identity(manifest)
    return canonical_ready(pid, kind)


def render_artifact(
    role: str,
    host: str,
    project_id: str,
    project_kind: str,
    *,
    project_label: str | None = None,
):
    artifact = render_install_artifact(
        CURRENT_RULE_VERSION,
        role,
        host,
        project_kind,
        project_id,
        project_label=project_label,
    )
    if not artifact.ok:
        denial = artifact.deny
        reason = denial.reason if denial is not None else artifact.status
        message = denial.message if denial is not None else "HostAdapter 拒绝生成安装产物"
        raise _err(f"HostAdapter 安装产物生成被拒绝（{reason}）: {message}")
    return artifact


def legacy_state_path(project: Path) -> Path:
    return project / LEGACY_STATE_REL


def load_legacy_state(project: str | Path) -> dict[str, Any] | None:
    path = legacy_state_path(Path(project).expanduser().resolve())
    if not path.is_file():
        return None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise _err(f"{path} 读取失败: {exc}") from exc
    if not isinstance(data, dict):
        raise _err(f"{path} 顶层必须是映射")
    return data


def write_legacy_state(project: str | Path, data: dict[str, Any]) -> Path:
    path = legacy_state_path(Path(project).expanduser().resolve())
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(data)
    payload[LEGACY_STATE_MARKER] = True
    path.write_text(
        yaml.safe_dump(payload, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    return path


def remove_legacy_state(project: str | Path) -> bool:
    path = legacy_state_path(Path(project).expanduser().resolve())
    if path.is_file():
        path.unlink()
        return True
    return False


# ---------------------------------------------------------------------------
# Path safety and atomic writes
# ---------------------------------------------------------------------------


def _target_path(root: Path, rel: str) -> tuple[Path, os.stat_result | None]:
    if root.is_symlink():
        raise _err(f"安装根 {root} 是符号链接，拒绝写入受管文件")
    parts, error = safe_relative_parts(rel)
    if parts is None:
        raise _err(f"受管路径不安全（{rel!r}）：{error}")
    path, st, link_component, lstat_error = lstat_no_symlinks(root, parts)
    if lstat_error == "ENTRY_SYMLINK":
        raise _err(f"受管路径组件 {link_component} 是符号链接，拒绝写入: {rel}")
    if lstat_error is not None:
        raise _err(f"受管路径不可读（{rel}）：{lstat_error}")
    if st is None:
        return root.joinpath(*parts), None
    return path, st


def _write_bytes_atomic(path: Path, data: bytes, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _backup_existing(root: Path, rel: str, current: bytes) -> str | None:
    """Write a backup without clobbering pre-existing ``.bak`` sidecars."""
    base = root / (rel + ".bak")
    candidate = base
    index = 1
    while candidate.exists():
        candidate = root / f"{rel}.bak.{index}"
        index += 1
    candidate.parent.mkdir(parents=True, exist_ok=True)
    candidate.write_bytes(current)
    return candidate.relative_to(root).as_posix()


def _write_sidecar(root: Path, rel: str, content: bytes) -> str | None:
    """Keep an existing ``.new`` sidecar untouched; create only when absent."""
    candidate = root / (rel + ".new")
    if candidate.exists():
        return None
    candidate.parent.mkdir(parents=True, exist_ok=True)
    candidate.write_bytes(content)
    return candidate.relative_to(root).as_posix()


def _mode_of(st: os.stat_result | None) -> int | None:
    if st is None:
        return None
    import stat as stat_module

    return stat_module.S_IMODE(st.st_mode)


# ---------------------------------------------------------------------------
# Entry document user-section merge
# ---------------------------------------------------------------------------


def _split_markers(text: str, start: str, end: str) -> tuple[str, str, str] | None:
    if start not in text and end not in text:
        return None
    if text.count(start) != 1 or text.count(end) != 1 or text.index(start) > text.index(end):
        raise _err(f"受管标记损坏或重复: {start}")
    before, rest = text.split(start, 1)
    inner, after = rest.split(end, 1)
    return before, inner, after


def _user_body(text: str) -> str | None:
    found = _split_markers(text, USER_START, USER_END)
    if found is None:
        return None
    return found[1]


def _only_user_changes(current: str, target: str) -> bool:
    if current.count(USER_START) != 1 or current.count(USER_END) != 1:
        return False
    if current.index(USER_START) > current.index(USER_END):
        return False
    actual = _split_markers(current, USER_START, USER_END)
    expected = _split_markers(target, USER_START, USER_END)
    return bool(actual and expected and actual[::2] == expected[::2])


def _decode_user_body(body: str) -> str:
    if body.startswith("\n"):
        return body[1:]
    return body


def _encode_user_body(text: str) -> str:
    return "\n" + text


def _replace_user_body(target: str, user_text: str) -> str:
    found = _split_markers(target, USER_START, USER_END)
    if found is None:
        return target
    before, _inner, after = found
    return before + USER_START + _encode_user_body(user_text) + USER_END + after


def _legacy_markers(role: str) -> tuple[str, str]:
    return (
        f"<!-- meta-flow:{role}:start -->",
        f"<!-- meta-flow:{role}:end -->",
    )


def _legacy_outside(text: str, role: str) -> tuple[str | None, str]:
    start, end = _legacy_markers(role)
    found = _split_markers(text, start, end)
    if found is None:
        return None, ""
    before, inner, after = found
    after = after.removeprefix("\r").removeprefix("\n")
    return (before + after), inner


def merge_entry_text(
    current: str,
    target: str,
    role: str,
    *,
    legacy_role: str | None = None,
    preserve_arbitrary: bool = False,
) -> str:
    """Preserve canonical user section, legacy user content and import lines."""
    if not current:
        return target
    if current == target:
        return target
    target_default = _user_body(target) or DEFAULT_USER_BODY
    parts: list[str] = []

    raw_user = _user_body(current)
    if raw_user is not None:
        if raw_user != target_default:
            text = _decode_user_body(raw_user)
            if text.strip():
                parts.append(text)
        # Reconfiguring Codex must not discard notes appended below the
        # canonical user block. Import them once into the preserved section.
        if preserve_arbitrary:
            tail = current.partition(USER_END)[2]
            if tail.strip():
                parts.append(tail.strip("\n") + "\n")
    else:
        legacy_role_value = legacy_role or role
        outside, inner = _legacy_outside(current, legacy_role_value)
        canonical_marker = "<!-- mf:managed:start role=" in current
        if outside is not None:
            outside_clean = outside.strip("\n")
            if outside_clean.strip():
                parts.append(outside_clean)
            if legacy_role_value == "manager" and inner.strip().startswith("@"):
                parts.append(inner.strip())
        elif canonical_marker:
            # Canonical render block without user markers: keep custom text
            # outside the managed render block as user content.
            start_match = "<!-- mf:managed:start role="
            end_marker = "<!-- mf:managed:end -->"
            if end_marker in current:
                before_raw = current.split(start_match, 1)[0]
                rest = current.split(start_match, 1)[1]
                after_raw = rest.split(end_marker, 1)[1] if end_marker in rest else ""
                outside_text = (before_raw + after_raw).strip("\n")
                if outside_text.strip():
                    # Drop the generated heading so only custom text remains.
                    lines = [
                        line
                        for line in outside_text.splitlines()
                        if not line.startswith("# Meta Flow · ")
                    ]
                    cleaned = "\n".join(lines).strip("\n")
                    if cleaned.strip():
                        parts.append(cleaned)
        elif preserve_arbitrary and current.strip():
            parts.append(current)

    if not parts:
        return target
    custom = "\n\n".join(part for part in parts if part)
    # If the current file already carries exactly this custom text, target is
    # built deterministically and repeated installs compare equal.
    return _replace_user_body(target, custom)


def restore_entry_text(current: str, role: str) -> str | None:
    """Restore user content from an installed canonical/legacy entry file."""
    if not current:
        return None
    raw_user = _user_body(current)
    if raw_user is not None:
        target_default = DEFAULT_USER_BODY
        if raw_user == target_default:
            return None
        text = _decode_user_body(raw_user)
        default_text = _decode_user_body(target_default).strip()
        if not text.strip() or text.strip() == default_text:
            return None
        return text
    outside, _inner = _legacy_outside(current, role)
    if outside is not None:
        cleaned = outside.strip("\n")
        return cleaned if cleaned.strip() else None
    return current


def merge_agents_text(current: str, target: str, role: str) -> str:
    """Merge canonical Codex AGENTS.md with pre-existing local content."""
    if not current:
        return target
    if current == target:
        return target
    if CODEX_START in current or CODEX_END in current:
        found = _split_markers(current, CODEX_START, CODEX_END)
        assert found is not None
        before, _inner, after = found
        after = after.removeprefix("\r").removeprefix("\n")
        outside = (before + after).strip("\n")
        reduced = outside + ("\n" if outside.endswith("\n") else "")
        if not reduced.strip():
            return target
        current = reduced
    return merge_entry_text(
        current, target, role, legacy_role=role, preserve_arbitrary=True
    )


def restore_agents_text(current: str, role: str) -> str | None:
    if not current:
        return None
    if CODEX_START in current or CODEX_END in current:
        found = _split_markers(current, CODEX_START, CODEX_END)
        assert found is not None
        before, _inner, after = found
        after = after.removeprefix("\r").removeprefix("\n")
        cleaned = (before + after).strip("\n")
        return cleaned if cleaned.strip() else None
    return restore_entry_text(current, role)


# ---------------------------------------------------------------------------
# Settings / hooks merge
# ---------------------------------------------------------------------------


def _merge_hook_entries(
    data: dict[str, Any],
    artifact_payload: Mapping[str, Any],
    *,
    events: Sequence[str] = ("PreToolUse", "SessionStart"),
) -> None:
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise _err(".claude/settings.json 的 hooks 必须是 JSON 对象")
    desired = artifact_payload.get("hooks")
    if not isinstance(desired, Mapping):
        return
    for event in events:
        groups = desired.get(event)
        if not isinstance(groups, list) or not groups:
            continue
        current = hooks.setdefault(event, [])
        if not isinstance(current, list):
            raise _err(f".claude/settings.json 的 hooks.{event} 必须是数组")
        for group in groups:
            if not isinstance(group, Mapping):
                continue
            wanted_hooks = group.get("hooks") if isinstance(group.get("hooks"), list) else []
            commands = {
                item.get("command")
                for item in wanted_hooks
                if isinstance(item, Mapping) and isinstance(item.get("command"), str)
            }
            matched = False
            for entry in list(current):
                if not isinstance(entry, dict):
                    continue
                entry_hooks = entry.get("hooks") if isinstance(entry.get("hooks"), list) else []
                kept = [
                    item for item in entry_hooks
                    if not (
                        isinstance(item, dict) and item.get("type") == "command"
                        and item.get("command") in commands
                    )
                ]
                if len(kept) == len(entry_hooks):
                    continue
                if matched:
                    entry["hooks"] = kept
                    if not kept:
                        current.remove(entry)
                    continue
                if kept and entry.get("matcher") != group.get("matcher"):
                    # A new mf event must never expand a user's hook matcher.
                    entry["hooks"] = kept
                    current.insert(current.index(entry), dict(group))
                    matched = True
                    continue
                if "matcher" in group:
                    entry["matcher"] = group.get("matcher")
                else:
                    entry.pop("matcher", None)
                entry["hooks"] = [dict(item) for item in wanted_hooks] + kept
                matched = True
            if not matched:
                current.append(dict(group))


def merge_settings(
    current_text: str | None,
    artifact_bytes: bytes,
    role: str,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Merge canonical settings into existing project settings safely."""
    artifact_text = artifact_bytes.decode("utf-8")
    artifact_payload = parse_json_document(artifact_text)
    if not isinstance(artifact_payload, Mapping):
        raise _err("HostAdapter 生成的 settings 不是合法 JSON")
    if current_text is None:
        info: dict[str, Any] = {
            "path": ".claude/settings.json",
            "agent": role,
            "agent_before": None,
            "created": True,
            "action": "create",
            "content": artifact_bytes,
            "template_status": "create",
        }
        worktree = artifact_payload.get("worktree")
        if isinstance(worktree, Mapping) and "bgIsolation" in worktree:
            info["worktree_bg_isolation"] = {
                "value": worktree.get("bgIsolation"),
                "before": None,
                "action": "written",
            }
        return info
    try:
        data = json.loads(current_text)
    except json.JSONDecodeError as exc:
        raise _err(f".claude/settings.json 不是合法 JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise _err(".claude/settings.json 顶层必须是 JSON 对象")
    before_agent = data.get("agent")
    if before_agent is not None and before_agent != role and not force:
        return {
            "path": ".claude/settings.json",
            "agent": role,
            "agent_before": before_agent,
            "created": False,
            "action": "conflict",
            "template_status": "customized",
            "content": current_text.encode("utf-8"),
        }
    data["agent"] = role
    _merge_hook_entries(data, artifact_payload)
    from . import install as install_module

    worktree_info = install_module._merge_worktree_bg_isolation(data, role)
    version = artifact_payload.get("version")
    if version is not None and data.get("version") != version:
        data["version"] = version
    if data == dict(artifact_payload):
        new_bytes = artifact_bytes
        new_text = artifact_text
    else:
        new_text = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        new_bytes = new_text.encode("utf-8")
    info = {
        "path": ".claude/settings.json",
        "agent": role,
        "agent_before": before_agent,
        "created": False,
        "action": "unchanged" if new_text == current_text else "update",
        "template_status": "identical" if new_text == current_text else "customized",
        "content": new_bytes,
    }
    if worktree_info is not None:
        info["worktree_bg_isolation"] = worktree_info
    return info


def merge_codex_hooks(
    current_text: str | None,
    artifact_bytes: bytes | None,
    *,
    remove: bool = False,
) -> dict[str, Any]:
    """Merge/remove Codex hooks while preserving custom hook entries."""
    if current_text is None:
        if remove:
            return {"action": "unchanged", "content": None}
        assert artifact_bytes is not None
        return {"action": "create", "content": artifact_bytes}
    if not current_text.strip():
        if remove:
            return {"action": "unchanged", "content": None}
        assert artifact_bytes is not None
        return {"action": "create", "content": artifact_bytes}
    if (
        not remove
        and artifact_bytes is not None
        and current_text.encode("utf-8") == artifact_bytes
    ):
        return {"action": "unchanged", "content": artifact_bytes}
    try:
        data = json.loads(current_text)
    except json.JSONDecodeError as exc:
        raise _err(f".codex/hooks.json 不是合法 JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise _err(".codex/hooks.json 顶层必须是 JSON 对象")
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        raise _err(".codex/hooks.json 缺少 hooks 对象")
    artifact_payload = (
        parse_json_document(artifact_bytes.decode("utf-8"))
        if artifact_bytes is not None and not remove
        else None
    )
    if remove:
        from .codex import HOOKS

        changed = False
        for event, group in HOOKS.items():
            groups = hooks.get(event)
            if not isinstance(groups, list):
                continue
            kept = [item for item in groups if item != group]
            if len(kept) != len(groups):
                changed = True
            if kept:
                hooks[event] = kept
            else:
                hooks.pop(event, None)
        if not hooks:
            data.pop("hooks", None)
        if "version" in data:
            data.pop("version", None)
            changed = True
        if not data or data == {}:
            return {"action": "remove", "content": None}
        new_text = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        return {
            "action": "update" if changed or new_text != current_text else "unchanged",
            "content": new_text.encode("utf-8") if new_text != current_text else current_text.encode("utf-8"),
        }
    assert isinstance(artifact_payload, Mapping)
    _merge_hook_entries(
        data,
        artifact_payload,
        events=("PreToolUse", "SessionStart"),
    )
    # Older mf releases wrote this metadata into the strict Codex schema.
    data.pop("version", None)
    new_text = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if new_text == current_text:
        return {"action": "unchanged", "content": current_text.encode("utf-8")}
    return {"action": "update", "content": new_text.encode("utf-8")}


# ---------------------------------------------------------------------------
# Artifact file writer
# ---------------------------------------------------------------------------


def _baseline_manifest(
    manifest: Mapping[str, Any],
    role: str,
    host: str,
    project_kind: str,
    project_id: str,
) -> dict[str, bytes]:
    version = str(
        manifest.get("tool_version")
        or manifest.get("version")
        or manifest.get("rule_version")
        or ""
    )
    if not version:
        return {}
    try:
        from .upgrade_r5 import builtin_registry

        registry = builtin_registry()
        if not registry.known_baseline(version):
            return {}
        specs = registry.baseline_manifest(version, role, host, project_kind, project_id)
    except Exception:
        return {}
    return {path: spec.content for path, spec in specs.items()}


def _metadata_status(path: str, current: bytes | None) -> str:
    if current is None:
        return "create"
    text = current.decode("utf-8", errors="replace")
    if path.endswith("install.yaml"):
        fields = parse_flat_yaml(text)
        schema = str(fields.get("schema") or "")
        if schema in {"1", "2", "3"}:
            return "legacy"
        return "unknown"
    if path.endswith(".json"):
        payload = parse_json_document(text)
        if isinstance(payload, Mapping) and payload.get("role"):
            return "legacy"
        return "unknown"
    return "legacy"


def install_artifact_files(
    root: str | Path,
    artifact: Any,
    *,
    only_paths: set[str] | None = None,
    skip_paths: set[str] | None = None,
    force: bool = False,
    dry_run: bool = False,
    recorded_digests: Mapping[str, str] | None = None,
    legacy_baseline: Mapping[str, bytes] | None = None,
    preserve_user_content: bool = True,
    manage_gitignore: bool = True,
) -> dict[str, Any]:
    """Write (or plan) artifact files with customisation protection."""
    base = Path(root).expanduser().resolve()
    recorded = dict(recorded_digests or {})
    baseline = dict(legacy_baseline or {})
    # Select a complete shipped baseline by receipt before considering user sections.
    marker = ".meta-flow/install.yaml"
    if artifact.rule_version != "1.5.0" and (base / marker).is_file():
        from .upgrade_r5.baselines import historical_codex_baseline, policy_baselines

        receipt, _ = _target_path(base, marker)
        installed = receipt.read_bytes()
        if installed.startswith(b"version: 1.5.0\n"):
            args = (artifact.role, artifact.host, artifact.project_kind, artifact.project_id)
            canonical = _baseline_manifest({"version": "1.5.0"}, *args)
            historical = historical_codex_baseline(*args)
            if installed == historical.get(marker):
                baseline = {**canonical, **historical}
            elif installed == canonical.get(marker):
                baseline = canonical
            else:
                for old in policy_baselines(*args):
                    if installed == old.get(marker):
                        baseline = old
                        break
    only = set(only_paths) if only_paths is not None else None
    skip = set(skip_paths or ())
    infos: list[dict[str, Any]] = []
    updated: list[str] = []
    conflicts: list[str] = []

    for item in artifact.files:
        rel = item.path
        if only is not None and rel not in only:
            continue
        if rel in skip:
            continue
        target_path, stat_result = _target_path(base, rel)
        current = target_path.read_bytes() if stat_result is not None and target_path.is_file() else None
        current_text = current.decode("utf-8", errors="replace") if current is not None else None
        info: dict[str, Any] = {"path": rel, "kind": item.kind, "policy": item.policy}
        target_bytes = item.content
        action = "unchanged"
        template_status = "identical"

        if item.kind == "settings":
            settings_unmodified = current is not None and _is_unmodified(
                current_text or "", rel, recorded, baseline, template_status=None
            )
            merged = merge_settings(current_text, target_bytes, artifact.role, force=force)
            template_status = merged.get("template_status", "customized")
            action = str(merged.get("action"))
            if action == "conflict":
                info.update(
                    {
                        "action": "conflict",
                        "template_status": template_status,
                        "reason": "已存在且 agent 不同；使用 --force 覆盖",
                    }
                )
                conflicts.append(rel)
                infos.append(info)
                continue
            final_bytes = merged["content"]
            if settings_unmodified and action == "update":
                template_status = "template_newer"
                merged["template_status"] = template_status
            info.update(
                {
                    k: v
                    for k, v in merged.items()
                    if k not in {"content", "action", "template_status"}
                }
            )
            info["template_status"] = template_status
        elif item.kind == "hooks":
            hooks_unmodified = current is not None and _is_unmodified(
                current_text or "", rel, recorded, baseline, template_status=None
            )
            merged = merge_codex_hooks(current_text, target_bytes)
            action = str(merged.get("action"))
            final_bytes = merged.get("content")
            template_status = "create" if current is None else (
                "identical"
                if final_bytes == current
                else ("template_newer" if hooks_unmodified else "customized")
            )
            if final_bytes is None:
                action = "remove"
        elif item.kind in {"entry_doc", "role_rule"}:
            if current_text is None:
                final_text = target_bytes.decode("utf-8")
                template_status = "create"
                action = "create"
            elif current == target_bytes or (
                preserve_user_content and _only_user_changes(current_text, target_bytes.decode())
            ):
                final_text = current_text
                template_status = "identical"
                action = "unchanged"
            else:
                template_status = (
                    "customized"
                    if not (
                        preserve_user_content and rel in baseline
                        and _only_user_changes(current_text, baseline[rel].decode())
                    ) and not (
                        item.kind == "role_rule" and preserve_user_content
                        and target_bytes.startswith(b"---\n")
                        and _only_user_changes(
                            current_text, target_bytes.decode().partition("\n---\n\n")[2],
                        )
                    ) and not _is_unmodified(
                        current_text, rel, recorded, baseline, template_status=None
                    )
                    else "template_newer"
                )
                if template_status == "customized" and not force:
                    info.update(
                        {
                            "action": "conflict",
                            "template_status": "customized",
                            "reason": "已存在且内容不同；定制内容不会被静默覆盖，"
                            "确认差异后用 --force 刷新（旧内容写 .bak）",
                        }
                    )
                    conflicts.append(rel)
                    infos.append(info)
                    continue
                if preserve_user_content:
                    if rel == "AGENTS.md":
                        final_text = merge_agents_text(
                            current_text,
                            target_bytes.decode("utf-8"),
                            artifact.role,
                        )
                    else:
                        final_text = merge_entry_text(
                            current_text,
                            target_bytes.decode("utf-8"),
                            artifact.role,
                            preserve_arbitrary=rel
                            in {str(MANIFEST_REL), "CLAUDE.md", "AGENTS.md"},
                        )
                else:
                    final_text = target_bytes.decode("utf-8")
                action = "unchanged" if final_text == current_text else "update"
            final_bytes = final_text.encode("utf-8")
            if final_text != (current_text or ""):
                info["diff_summary"] = _diff_preview(current_text or "", final_text)
        elif item.kind in {"skill", "reviewer"}:
            if current is None:
                final_bytes = target_bytes
                action = "create"
                template_status = "create"
            elif current == target_bytes:
                final_bytes = current
                action = "unchanged"
                template_status = "identical"
            elif current == baseline.get(rel):
                final_bytes = target_bytes
                action = "update"
                template_status = "template_newer"
            elif item.policy == "managed":
                # Unknown same-name files are not proof of an earlier install.
                info.update(action="conflict", reason="正式技能内容冲突，请核对后修复")
                conflicts.append(rel)
                infos.append(info)
                continue
            else:
                # Preserve customised skill / protected reviewer skill bytes.
                final_bytes = current
                action = "kept-customized"
                template_status = "customized"
        elif item.kind == "anchor":
            if current is None:
                final_bytes = target_bytes
                action = "create"
                template_status = "create"
            elif current == target_bytes:
                final_bytes = current
                action = "unchanged"
                template_status = "identical"
            else:
                status = _metadata_status(rel, current)
                if status == "unknown" and not force:
                    info.update(
                        {
                            "action": "conflict",
                            "template_status": "customized",
                            "reason": "既有安装元数据不可识别，拒绝覆盖（不静默认作 R5）",
                        }
                    )
                    conflicts.append(rel)
                    infos.append(info)
                    continue
                final_bytes = target_bytes
                action = "update"
                template_status = "template_newer"
            if rel.endswith("install.yaml"):
                info["managed_role"] = artifact.role
        else:
            if current is None:
                final_bytes = target_bytes
                action = "create"
                template_status = "create"
            elif current == target_bytes:
                final_bytes = current
                action = "unchanged"
                template_status = "identical"
            else:
                final_bytes = target_bytes
                action = "update"
                template_status = "template_newer"

        if final_bytes is None:
            if not dry_run:
                if target_path.is_file():
                    backup = _backup_existing(base, rel, current or b"")
                    if backup:
                        info["backup"] = backup
                    target_path.unlink()
            info.update({"action": action, "template_status": template_status})
            infos.append(info)
            if action == "update" or action == "remove":
                updated.append(rel)
            continue

        # Git 只能按整文件忽略。合并后仍有用户配置/正文的文件应保持可见。
        if action == "kept-customized" or (
            item.kind in {"settings", "hooks"} and final_bytes != target_bytes
        ):
            info["user_content"] = True
        if item.kind == "entry_doc" and final_bytes != target_bytes:
            restore = restore_agents_text if rel == "AGENTS.md" else restore_entry_text
            if restore(final_bytes.decode("utf-8"), artifact.role):
                info["user_content"] = True
        if final_bytes == current and (target_path.exists() or current is not None):
            info.update({"action": "unchanged", "template_status": template_status})
            if st_mode := _mode_of(stat_result):
                if st_mode != item.mode and not dry_run and item.kind not in {"settings"}:
                    os.chmod(target_path, item.mode)
            infos.append(info)
            continue
        if current is not None and final_bytes != current:
            info["template_status"] = template_status or (
                "customized" if not _is_unmodified(
                    current_text or "", rel, recorded, baseline, template_status=None
                ) and item.kind in {"entry_doc", "role_rule"} and not force
                else "template_newer"
            )
            if (
                item.kind in {"entry_doc", "role_rule", "settings"}
                and info["template_status"] == "customized"
                and not (base / (rel + ".new")).exists()
            ):
                info["sidecar"] = rel + ".new"
        if action == "create" and current is not None:
            action = "update"
        info["action"] = action if current is None else ("update" if final_bytes != current else "unchanged")
        info["digest"] = digest_bytes(final_bytes)
        if info["action"] == "update" and current is not None and not dry_run:
            backup = _backup_existing(base, rel, current)
            info["backup"] = backup
            if item.kind in {"entry_doc", "role_rule"} and info.get("template_status") == "customized":
                sidecar = _write_sidecar(base, rel, target_bytes)
                if sidecar:
                    info["sidecar"] = sidecar
            elif item.kind == "settings" and info.get("template_status") == "customized":
                sidecar = _write_sidecar(base, rel, target_bytes)
                if sidecar:
                    info["sidecar"] = sidecar
        if info["action"] in {"create", "update"}:
            if not dry_run:
                try:
                    _write_bytes_atomic(target_path, final_bytes, item.mode)
                except OSError as exc:
                    raise _err(f"{target_path} 写入失败: {exc}") from exc
            updated.append(rel)
        infos.append(info)

    # 完整安装按实际产物维护规则。上层组合安装另有辅助代理，汇总后统一写一次。
    gitignore = None
    if manage_gitignore and only is None and not skip and not conflicts:
        from .install import ensure_gitignore

        gitignore = ensure_gitignore(base, role=artifact.role, files=infos, dry_run=dry_run)
    return {
        "gitignore": gitignore,
        "files": infos,
        "by_path": {item["path"]: item for item in infos},
        "updated": updated,
        "conflicts": conflicts,
        "settings": next((i for i in infos if i["path"] == ".claude/settings.json"), None),
        "claude": next((i for i in infos if i["path"] == "CLAUDE.md"), None),
    }


def _diff_preview(old: str, new: str, limit: int = 20) -> dict[str, Any]:
    import difflib

    lines = list(
        difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="")
    )
    added = sum(1 for line in lines[2:] if line.startswith("+"))
    removed = sum(1 for line in lines[2:] if line.startswith("-"))
    return {"added": added, "removed": removed, "preview": lines[:limit]}


def _is_unmodified(
    current_text: str,
    rel: str,
    recorded: Mapping[str, str],
    baseline: Mapping[str, bytes],
    *,
    template_status: str | None,
) -> bool:
    del template_status
    current_digest = digest_text(current_text)
    recorded_digest = recorded.get(rel)
    if recorded_digest and recorded_digest == current_digest:
        return True
    baseline_bytes = baseline.get(rel)
    if baseline_bytes is not None and baseline_bytes == current_text.encode("utf-8"):
        return True
    return False


def truncate_parts_for_inventory(paths: Sequence[str]) -> list[str]:
    return list(paths)


def _candidate_template_info(version: str) -> dict[str, str]:
    """Compute the candidate template digest from a real staged global store.

    The staged tree is bootstrapped from the candidate package's own embedded
    templates in an isolated temporary ``META_FLOW_HOME``; the observed
    machine snapshot is never consulted (no self-comparison) and the old
    synthetic ``meta-flow-templates:<version>`` digest is gone.
    """
    from . import global_store
    from .inventory.template_digest import compute_candidate_template_manifest

    previous = os.environ.get("META_FLOW_HOME")
    with tempfile.TemporaryDirectory(prefix="mf-candidate-template-") as tmp:
        home = Path(tmp) / ".meta-flow"
        try:
            os.environ["META_FLOW_HOME"] = str(home)
            global_store.bootstrap()
        finally:
            if previous is None:
                os.environ.pop("META_FLOW_HOME", None)
            else:
                os.environ["META_FLOW_HOME"] = previous
        staged_version = ""
        version_file = home / "VERSION"
        if version_file.is_file():
            lines = [
                line.strip()
                for line in version_file.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            staged_version = lines[0] if lines else ""
        elif (home / "manifest.yaml").is_file():
            staged_manifest = yaml.safe_load(
                (home / "manifest.yaml").read_text(encoding="utf-8")
            )
            if isinstance(staged_manifest, dict):
                staged_version = str(staged_manifest.get("tool_version") or "")
        if staged_version and staged_version != str(version):
            # Dev source trees keep the released placeholder version while
            # candidate manifests target CURRENT_RULE_VERSION.  Relabel only
            # the staged copy metadata (the digest excludes metadata files);
            # the template files themselves remain the candidate's own data.
            version_file.write_text(f"{version}\n", encoding="utf-8")
            manifest_path = home / "manifest.yaml"
            if manifest_path.is_file():
                data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    data["tool_version"] = str(version)
                    manifest_path.write_text(
                        yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
                        encoding="utf-8",
                    )
        info = compute_candidate_template_manifest(home, str(version))
    return {"version": str(info["version"]), "digest": str(info["digest"])}


def build_candidate_manifest(
    version: str = CURRENT_RULE_VERSION,
    *,
    project_id: str = "meta-flow",
    roles: Sequence[str] = ROLE_IDS,
    hosts: Sequence[str] = HOST_IDS,
    project_kind: str = "meta-flow",
) -> dict[str, Any]:
    """Candidate manifest derived from the same HostAdapter artifact source."""
    from .inventory.managed import MANAGED_SHA_FIELD, entry_compare_digest
    from .inventory.models import ROLE_DIRS

    role_rules: dict[str, Any] = {}
    skills: dict[str, Any] = {}
    for role in roles:
        rel_dir = ROLE_DIRS.get(role, role)
        prefix = "" if rel_dir == "." else rel_dir + "/"
        host_map: dict[str, Any] = {}
        for host in hosts:
            artifact = render_artifact(role, host, project_id, project_kind)
            entries: dict[str, Any] = {}
            for item in artifact.files:
                if item.kind in {"entry_doc", "role_rule"}:
                    digest_info = entry_compare_digest(item.text)
                    if digest_info.problem or not digest_info.digest:
                        raise ValueError(
                            f"candidate entry {item.path} managed/user markers "
                            f"malformed: {digest_info.problem}"
                        )
                    entries[prefix + item.path] = {
                        "sha256": hashlib.sha256(item.content).hexdigest(),
                        MANAGED_SHA_FIELD: digest_info.digest,
                    }
                elif item.kind in {"skill", "reviewer"}:
                    name = Path(item.path).parent.name
                    spec: dict[str, Any] = {
                        "version": artifact.rule_version,
                        "sha256": hashlib.sha256(item.content).hexdigest(),
                    }
                    if item.policy in {"protected", "managed"}:
                        spec["roles"] = [role]
                    current = skills.setdefault(name, spec)
                    if "roles" in current:
                        roles_set = set(current["roles"])
                        roles_set.add(role)
                        current["roles"] = sorted(roles_set)
            host_map[host] = {"rule_version": artifact.rule_version, "entries": entries}
        role_rules[role] = {"rule_version": CURRENT_RULE_VERSION, "hosts": host_map}
    return {
        "schema": "r5-candidate-manifest-1",
        "project_id": project_id,
        "candidate_version": version,
        "package": {"name": "meta-flow", "version": version},
        "role_rules": role_rules,
        "skills": skills,
        "templates": _candidate_template_info(version),
        "state_format": {"version": 2},
        "required_capabilities": ["session_start_hook", "skills"],
        "allowed_install_scopes": None,
        "supported_project_types": ["meta-flow", "production"],
        "directories": [ROLE_DIRS[role] for role in roles],
        "shared_items_modified": [],
    }


def install_baseline_for(
    artifact: Any,
    host: str,
    project_kind: str,
    project_id: str,
    manifest: Mapping[str, Any] | None = None,
    *,
    root: str | Path | None = None,
) -> dict[str, bytes]:
    """Return baseline bytes for unmodified-file detection.

    With ``root`` pointing at a real 1.3.8 installation, legacy files are
    recognised by :mod:`meta_flow.upgrade_r5.legacy_baseline` (exact old
    AGENTS.md/role/CLAUDE/settings/hooks layout, including the rendered
    ``<project_id>`` maintainer template).  Synthetic registry baselines are
    kept for non-legacy fixtures.
    """
    manifest = manifest or {}
    baseline = _baseline_manifest(manifest, artifact.role, host, project_kind, project_id)
    if root is None:
        return baseline
    from .upgrade_r5 import legacy_baseline
    from .upgrade_r5.models import FileSpec

    version = str(
        manifest.get("tool_version")
        or manifest.get("version")
        or manifest.get("rule_version")
        or ""
    )
    if version not in legacy_baseline.LEGACY_VERSIONS:
        return baseline
    base = Path(root).expanduser()
    if not legacy_baseline.is_real_legacy_install(
        base,
        role=artifact.role,
        host=host,
        project_kind=project_kind,
        from_version=version,
    ):
        return baseline
    result = dict(baseline)
    for item in artifact.files:
        rel = item.path
        fallback_bytes = baseline.get(rel)
        fallback_spec = (
            FileSpec(
                path=rel,
                kind=item.kind,
                policy=item.policy,
                content=fallback_bytes,
                mode=item.mode,
                version=version,
            )
            if fallback_bytes is not None
            else None
        )
        target_spec = FileSpec(
            path=rel,
            kind=item.kind,
            policy=item.policy,
            content=item.content,
            mode=item.mode,
            version=str(getattr(item, "rule_version", "") or artifact.rule_version),
        )
        current: bytes | None = None
        try:
            parts, error = safe_relative_parts(rel)
            if parts is not None:
                path, stat_result, _link, lstat_error = lstat_no_symlinks(base, parts)
                if lstat_error is None and stat_result is not None and path.is_file():
                    current = path.read_bytes()
        except OSError:
            current = None
        spec = legacy_baseline.legacy_file_baseline(
            rel,
            current,
            fallback_spec,
            target_spec,
            role=artifact.role,
            project_kind=project_kind,
            from_version=version,
            project_id=project_id,
        )
        if spec is None:
            result.pop(rel, None)
        else:
            result[rel] = spec.content
    return result


__all__ = [
    "CANONICAL_HOSTS",
    "DEFAULT_USER_BODY",
    "LEGACY_STATE_REL",
    "MANIFEST_REL",
    "USER_END",
    "USER_START",
    "build_candidate_manifest",
    "canonical_ready",
    "digest_bytes",
    "digest_text",
    "install_artifact_files",
    "install_baseline_for",
    "legacy_state_path",
    "load_legacy_state",
    "manifest_identity",
    "manifest_identity_ready",
    "merge_agents_text",
    "merge_codex_hooks",
    "merge_entry_text",
    "merge_settings",
    "remove_legacy_state",
    "render_artifact",
    "resolve_identity",
    "restore_agents_text",
    "restore_entry_text",
    "validate_install_artifacts",
    "write_legacy_state",
]

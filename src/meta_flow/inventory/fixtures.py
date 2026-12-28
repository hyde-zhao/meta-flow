"""Deterministic snapshot fixtures for Inventory tests and evidence runs.

The fixture builds a self-contained machine snapshot that mirrors the CHG-0041
workspace layout (four role directories × two hosts), an installed
distribution, a global template mirror, session anchors, CHG-0042 boundary
configuration and a CLI capability probe.  It is used only by tests and demo
evidence generation; ``Inspect`` never writes to it.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .fsutil import sha256_file, sha256_text
from .models import HOSTS, ROLE_DIRS, ROLES

ROLE_TITLES = {
    "manager": "Manager",
    "designer": "Designer",
    "worker": "Worker",
    "maintainer": "Maintainer",
}

GLOBAL_SKILLS = ("core", "design", "self-verification", "maintain")
PROJECT_SKILLS = {"worker": ("verification",)}
ROLE_SKILL_REFS = {
    "manager": ("core",),
    "designer": ("core", "design"),
    "worker": ("core", "verification", "self-verification"),
    "maintainer": ("core", "maintain"),
}


def render_claude_md(role: str, version: str) -> str:
    refs = "、".join(f"skill:{name}" for name in ROLE_SKILL_REFS[role])
    return (
        f"<!-- rule-version: {version} -->\n"
        f"# {ROLE_TITLES[role]} 角色规则（Claude Code）\n\n"
        f"角色：{role}\n\n"
        "职责、决策、证据、技能与授权语义以统一角色正文为准。\n"
        f"引用技能：{refs}\n"
    )


def render_agent_md(role: str, version: str) -> str:
    return (
        f"<!-- rule-version: {version} -->\n"
        f"# {ROLE_TITLES[role]} · Claude Code 入口\n\n"
        f"角色：{role}\n\n"
        "项目指令见 [CLAUDE.md](../../CLAUDE.md)。\n"
        "禁止越权写入、禁止自验收、保持角色与项目隔离。\n"
    )


def render_agents_md(role: str, version: str) -> str:
    refs = "、".join(f"skill:{name}" for name in ROLE_SKILL_REFS[role])
    return (
        f"<!-- rule-version: {version} -->\n"
        f"# {ROLE_TITLES[role]} · Codex 入口\n\n"
        f"角色：{role}\n\n"
        "项目指令见 [CLAUDE.md](./CLAUDE.md)。\n"
        "职责、决策、证据、技能与授权语义与 Claude Code 角色正文一致。\n"
        f"引用技能：{refs}\n"
    )


def render_agents_short(role: str) -> str:
    """BUG-0044 1.3.8 Codex short entry: missing role body and rule version."""
    return f"# Codex\n角色见 CLAUDE.md（{role}）\n"


def render_skill_md(name: str, version: str, note: str = "") -> str:
    extra = f"{note}\n" if note else ""
    return (
        f"<!-- version: {version} -->\n"
        f"# Skill {name}\n\n"
        f"version: {version}\n"
        f"{extra}"
        "按角色规则执行并保留证据。\n"
    )


def render_settings(role: str) -> str:
    return json.dumps({"defaultAgent": role}, ensure_ascii=False, indent=2) + "\n"


def render_hooks() -> str:
    return (
        json.dumps(
            {"hooks": {"SessionStart": [{"command": "mf hook session-start"}]}},
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )


def template_digest(version: str) -> str:
    return sha256_text(f"meta-flow-templates:{version}")


def _write(path: Path, text: str, *, executable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if executable:
        os.chmod(path, 0o755)


@dataclass
class Fixture:
    root: Path
    workspace: Path
    machine_alias: str
    project_id: str
    package_version: str
    rule_version: str
    template_version: str
    now: datetime
    global_dir: Path
    workspace_rel: str = "workspace"
    global_templates_rel: str = "home/.meta-flow/templates"
    probe_file: str | None = "cli_probe.json"
    metadata: dict[str, Any] = field(default_factory=dict)


def build_snapshot(
    root: str | os.PathLike[str],
    *,
    machine_alias: str = "machine-a",
    project_id: str = "meta-flow",
    project_type: str = "meta-flow",
    install_scope: str = "subproject",
    delivery: str | None = None,
    package_version: str = "1.3.8",
    running_version: str | None = "1.3.8",
    rule_version: str | None = None,
    template_version: str | None = None,
    source_kind: str = "source",
    source_version: str | None = None,
    hosts: tuple[str, ...] = HOSTS,
    roles: tuple[str, ...] = ROLES,
    skip_roles: tuple[str, ...] = (),
    codex_short: bool = False,
    codex_short_roles: tuple[str, ...] | None = None,
    workspace_rel: str = "workspace",
    global_templates_rel: str = "home/.meta-flow/templates",
    probe: Any = "default",
    probe_file: str = "cli_probe.json",
    distribution_manifest: bool = True,
    global_skills: tuple[str, ...] | None = None,
    project_skills: dict[str, tuple[str, ...]] | None = None,
    parent_skills: list[str] | None = None,
    parent_skill_version: str | None = None,
    shared_items: list[dict[str, Any]] | None = None,
    boundary: dict[str, Any] | None = None,
    snapshot_state: bool = True,
    state_format_version: int = 2,
    template_header: str | None = None,
    now: datetime | str | None = None,
    anchor_age_seconds: float = 60.0,
    anchor_overrides: dict[str, dict[str, Any]] | None = None,
    install_meta_overrides: dict[str, dict[str, Any]] | None = None,
    manifest_files_override: dict[str, Any] | None = None,
    include_text_baseline: bool = True,
    create_process_area: bool = True,
    old_logs_present: bool | None = None,
) -> Fixture:
    """Build a complete read-only inventory snapshot under ``root``."""
    from .models import utc_now

    root_path = Path(root).resolve()
    root_path.mkdir(parents=True, exist_ok=True)
    now_dt = utc_now(now)
    rule_ver = rule_version or package_version
    tpl_ver = template_version or package_version
    ws = root_path / workspace_rel if workspace_rel else root_path
    ws.mkdir(parents=True, exist_ok=True)
    global_dir = root_path / global_templates_rel

    # Global templates mirror.
    header = template_header or f"<!-- meta-flow templates v{tpl_ver} -->"
    for skill in global_skills if global_skills is not None else GLOBAL_SKILLS:
        _write(
            global_dir / "skills" / skill / "SKILL.md",
            render_skill_md(skill, tpl_ver),
        )
    _write(
        global_dir / "manifest.json",
        json.dumps(
            {
                "schema": "meta-flow-templates-1",
                "version": tpl_ver,
                "header": header,
                "digest": template_digest(tpl_ver),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    )

    # Text baseline (readable contract text).
    if include_text_baseline:
        _write(
            ws / "meta-contract" / "docs" / "BASELINE.md",
            "# 有效正文基线\n\n长期需求与设计正文示例。\n",
        )

    # Source tree (optional; never used as running version evidence).
    if source_kind == "source":
        src_ver = source_version or package_version
        _write(
            ws / "meta-flow" / "src" / "meta_flow" / "__init__.py",
            f'"""meta-flow source tree."""\n\n__version__ = "{src_ver}"\n',
        )

    # Distribution metadata and executable.
    if source_kind != "unknown":
        _write(
            root_path / "dist" / f"meta_flow-{package_version}.dist-info" / "METADATA",
            (
                "Metadata-Version: 2.1\n"
                "Name: meta-flow\n"
                f"Version: {package_version}\n"
                "Summary: meta-flow distribution\n"
            ),
        )
    _write(
        root_path / "bin" / "mf",
        (
            "#!/usr/bin/env python3\n"
            f"# meta-flow cli {running_version or package_version}\n"
            "print('mf')\n"
        ),
        executable=True,
    )

    # Workspace boundary and shared items.
    boundary_cfg: dict[str, Any] = {
        "text_baseline": {"root": "meta-contract"},
        "effective_snapshot": {"path": ".meta-flow/state/snapshot.json"},
        "local_process_area": {
            "path": ".meta-flow/process",
            "capacity_bytes": 1_000_000_000,
        },
        "archive": {"configured": False},
        "missing_continuation_inputs": [],
        "evidence_index": {"e1": "local", "e7": "local"},
        "old_logs_present": True,
        "state_format_version": state_format_version,
    }
    if boundary:
        for key, value in boundary.items():
            if isinstance(value, dict) and isinstance(boundary_cfg.get(key), dict):
                merged = dict(boundary_cfg[key])
                merged.update(value)
                boundary_cfg[key] = merged
            else:
                boundary_cfg[key] = value
    if old_logs_present is not None:
        boundary_cfg["old_logs_present"] = old_logs_present
    _write(
        ws / ".meta-flow" / "boundary.json",
        json.dumps(boundary_cfg, ensure_ascii=False, indent=2) + "\n",
    )
    if snapshot_state:
        _write(
            ws / ".meta-flow" / "state" / "snapshot.json",
            json.dumps(
                {
                    "version": package_version,
                    "format_version": state_format_version,
                    "digest": sha256_text(f"snapshot:{package_version}:{state_format_version}"),
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
        )
    if create_process_area:
        (ws / ".meta-flow" / "process").mkdir(parents=True, exist_ok=True)
        logs_flag = (
            old_logs_present
            if old_logs_present is not None
            else bool(boundary_cfg.get("old_logs_present", True))
        )
        if logs_flag:
            _write(
                ws / ".meta-flow" / "process" / "logs" / "session.log",
                "old process log\n",
            )

    if shared_items is None:
        shared_items = [
            {
                "item_id": "global_templates",
                "kind": "global_templates",
                "path": global_templates_rel,
                "consumers": [{"project_id": project_id, "access": "read_write"}],
                "uninspected_consumers": [],
            },
            {
                "item_id": "distribution",
                "kind": "distribution",
                "path": "dist",
                "consumers": [{"project_id": project_id, "access": "read_write"}],
                "uninspected_consumers": [],
            },
        ]
    _write(
        ws / ".meta-flow" / "shared.json",
        json.dumps({"items": shared_items}, ensure_ascii=False, indent=2) + "\n",
    )

    # Workspace-level install metadata (also the manager directory metadata).
    workspace_meta = {
        "project_id": project_id,
        "project_type": project_type,
        "install_scope": install_scope,
        "delivery": delivery or project_id,
    }

    def metadata_text(values: dict[str, Any]) -> str:
        return "\n".join(f"{key}: {value}" for key, value in values.items()) + "\n"

    _write(ws / ".meta-flow" / "install.yaml", metadata_text(workspace_meta))

    project_skill_map = project_skills if project_skills is not None else PROJECT_SKILLS
    anchor_overrides = anchor_overrides or {}
    install_meta_overrides = install_meta_overrides or {}

    for role in roles:
        if role in skip_roles:
            continue
        rel_dir = ROLE_DIRS[role]
        role_dir = ws if rel_dir == "." else ws / rel_dir
        role_dir.mkdir(parents=True, exist_ok=True)
        role_meta = {
            "project_id": project_id,
            "project_type": project_type,
            "install_scope": install_scope,
            "delivery": delivery or project_id,
            "role": role,
        }
        role_meta.update(install_meta_overrides.get(role, {}))
        _write(role_dir / ".meta-flow" / "install.yaml", metadata_text(role_meta))

        if "claude-code" in hosts:
            _write(role_dir / "CLAUDE.md", render_claude_md(role, rule_ver))
            _write(
                role_dir / ".claude" / "agents" / f"{role}.md",
                render_agent_md(role, rule_ver),
            )
            _write(role_dir / ".claude" / "settings.json", render_settings(role))
        if "codex" in hosts:
            short = codex_short and (codex_short_roles is None or role in codex_short_roles)
            _write(
                role_dir / "AGENTS.md",
                render_agents_short(role) if short else render_agents_md(role, rule_ver),
            )
            _write(role_dir / ".codex" / "hooks.json", render_hooks())

        for skill in project_skill_map.get(role, ()):
            if "claude-code" in hosts:
                _write(
                    role_dir / ".claude" / "skills" / skill / "SKILL.md",
                    render_skill_md(skill, rule_ver),
                )
            if "codex" in hosts:
                _write(
                    role_dir / ".agents" / "skills" / skill / "SKILL.md",
                    render_skill_md(skill, rule_ver),
                )

        anchor_data: dict[str, Any] = {
            "role": role,
            "project_id": project_id,
            "session_id": f"sess-{role}",
            "source": "session-start",
            "updated_at": (now_dt - timedelta(seconds=anchor_age_seconds))
            .astimezone(UTC)
            .isoformat(timespec="seconds"),
            "root": role_dir.relative_to(root_path).as_posix(),
            "delivery": delivery or project_id,
        }
        override = anchor_overrides.get(role)
        if override:
            if override.get("missing"):
                anchor_data = {}
            else:
                anchor_data.update(override)
        if anchor_data:
            _write(
                role_dir / ".meta-flow" / "anchor.json",
                json.dumps(anchor_data, ensure_ascii=False, indent=2) + "\n",
            )

    # Parent-level skills shadow project/global skills with different content.
    for skill in parent_skills or []:
        parent_version = parent_skill_version or f"{rule_ver}-parent"
        note = "parent-level shadowing copy"
        if "claude-code" in hosts:
            _write(
                ws / ".claude" / "skills" / skill / "SKILL.md",
                render_skill_md(skill, parent_version, note=note),
            )
        if "codex" in hosts:
            _write(
                ws / ".agents" / "skills" / skill / "SKILL.md",
                render_skill_md(skill, parent_version, note=note),
            )

    # Distribution manifest (computed from the installed files).
    if distribution_manifest and source_kind != "unknown":
        files: dict[str, Any] = {}
        candidate_paths: list[Path] = [root_path / "bin" / "mf"]
        for role in roles:
            if role in skip_roles:
                continue
            rel_dir = ROLE_DIRS[role]
            role_dir = ws if rel_dir == "." else ws / rel_dir
            for name in (
                "CLAUDE.md",
                "AGENTS.md",
                "AGENTS.override.md",
                f".claude/agents/{role}.md",
                ".claude/settings.json",
                ".codex/hooks.json",
            ):
                candidate_paths.append(role_dir / name)
            for skill in project_skill_map.get(role, ()):
                candidate_paths.append(role_dir / ".claude" / "skills" / skill / "SKILL.md")
                candidate_paths.append(role_dir / ".agents" / "skills" / skill / "SKILL.md")
        for skill in global_skills if global_skills is not None else GLOBAL_SKILLS:
            candidate_paths.append(global_dir / "skills" / skill / "SKILL.md")
        candidate_paths.append(global_dir / "manifest.json")
        for path in candidate_paths:
            if not path.is_file():
                continue
            rel = path.relative_to(root_path).as_posix()
            files[rel] = {"sha256": sha256_file(path)}
        if manifest_files_override:
            for key, value in manifest_files_override.items():
                files[key] = value if isinstance(value, dict) else {"sha256": value}
        manifest = {
            "schema": "r5-distribution-manifest-1",
            "package": {
                "name": "meta-flow",
                "version": package_version,
                "source": ("wheel" if source_kind == "distribution" else "local-source"),
                "rules_version": rule_ver,
            },
            "files": files,
            "role_rules": {role: {"rule_version": rule_ver} for role in roles},
            "templates": {
                "version": tpl_ver,
                "digest": template_digest(tpl_ver),
            },
        }
        _write(
            root_path / "dist" / "manifest.json",
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        )

    # CLI capability probe snapshot.
    probe_file_written: str | None = None
    if probe is not False:
        default_probe: dict[str, Any] = {
            "inventory_command": False,
            "command_name": "mf",
            "executable": "bin/mf",
            "resolution_chain": ["bin/mf"],
            "loaded_from": "bin/mf",
            "session_id": "sess-current",
            "capabilities": {
                "session_start_hook": True,
                "skills": True,
                "inventory_command": False,
            },
        }
        if running_version:
            default_probe["running_version"] = running_version
            default_probe["version_output"] = f"meta-flow {running_version}"
        if isinstance(probe, dict):
            merged = dict(default_probe)
            if isinstance(probe.get("capabilities"), dict):
                caps = dict(default_probe["capabilities"])
                caps.update(probe["capabilities"])
                merged["capabilities"] = caps
            merged.update({k: v for k, v in probe.items() if k != "capabilities"})
            data = merged
        else:
            data = default_probe
        _write(
            root_path / probe_file,
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        )
        probe_file_written = probe_file

    return Fixture(
        root=root_path,
        workspace=ws,
        machine_alias=machine_alias,
        project_id=project_id,
        package_version=package_version,
        rule_version=rule_ver,
        template_version=tpl_ver,
        now=now_dt,
        global_dir=global_dir,
        workspace_rel=workspace_rel,
        global_templates_rel=global_templates_rel,
        probe_file=probe_file_written,
        metadata={"source_kind": source_kind},
    )


def candidate_manifest(
    candidate_version: str = "1.5.0",
    *,
    project_id: str = "meta-flow",
    roles: tuple[str, ...] = ROLES,
    hosts: tuple[str, ...] = HOSTS,
    state_format_version: int = 2,
    required_capabilities: tuple[str, ...] = ("session_start_hook", "skills"),
    allowed_install_scopes: list[str] | None = None,
    supported_project_types: list[str] | None = ("meta-flow", "production"),
    directories: list[str] | None = None,
    shared_items_modified: list[str] | None = None,
    include_entry_digests: bool = True,
    extra_skills: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a candidate manifest matching the fixture rendering functions."""
    role_rules: dict[str, Any] = {}
    for role in roles:
        host_map: dict[str, Any] = {}
        rel_dir = ROLE_DIRS[role]
        prefix = "" if rel_dir == "." else rel_dir + "/"
        for host in hosts:
            if host == "claude-code":
                entries = {
                    f"{prefix}CLAUDE.md": {
                        "sha256": sha256_text(render_claude_md(role, candidate_version))
                    },
                    f"{prefix}.claude/agents/{role}.md": {
                        "sha256": sha256_text(render_agent_md(role, candidate_version))
                    },
                }
            else:
                entries = {
                    f"{prefix}AGENTS.md": {
                        "sha256": sha256_text(render_agents_md(role, candidate_version))
                    },
                }
            host_spec: dict[str, Any] = {"rule_version": candidate_version}
            if include_entry_digests:
                host_spec["entries"] = entries
            host_map[host] = host_spec
        role_rules[role] = {
            "rule_version": candidate_version,
            "hosts": host_map,
        }
    skills: dict[str, Any] = {}
    project_skill_names = {name for group in PROJECT_SKILLS.values() for name in group}
    for name in GLOBAL_SKILLS:
        skills[name] = {
            "version": candidate_version,
            "sha256": sha256_text(render_skill_md(name, candidate_version)),
        }
    for name in project_skill_names:
        skills[name] = {
            "version": candidate_version,
            "sha256": sha256_text(render_skill_md(name, candidate_version)),
            "roles": [role for role, group in PROJECT_SKILLS.items() if name in group],
        }
    if extra_skills:
        skills.update(extra_skills)
    return {
        "schema": "r5-candidate-manifest-1",
        "project_id": project_id,
        "candidate_version": candidate_version,
        "package": {"name": "meta-flow", "version": candidate_version},
        "role_rules": role_rules,
        "skills": skills,
        "templates": {
            "version": candidate_version,
            "digest": template_digest(candidate_version),
        },
        "state_format": {"version": state_format_version},
        "required_capabilities": list(required_capabilities),
        "allowed_install_scopes": allowed_install_scopes,
        "supported_project_types": (
            list(supported_project_types) if supported_project_types is not None else None
        ),
        "directories": (
            directories if directories is not None else [ROLE_DIRS[role] for role in roles]
        ),
        "shared_items_modified": list(shared_items_modified or []),
    }


def support_matrix(
    *,
    direct_upgrades: list[dict[str, Any]] | None = None,
    migrations: list[dict[str, Any]] | None = None,
    compatible_retain: list[dict[str, Any]] | None = None,
    min_provable_version: str = "1.3.8",
    hosts: tuple[str, ...] = HOSTS,
    project_types: tuple[str, ...] = ("meta-flow", "production"),
) -> dict[str, Any]:
    """Build a measured support matrix with configurable pairs."""

    def with_defaults(pair: dict[str, Any]) -> dict[str, Any]:
        result = dict(pair)
        result.setdefault("hosts", list(hosts))
        result.setdefault("project_types", list(project_types))
        return result

    if direct_upgrades is None:
        direct_upgrades = [
            {"from": "1.3.8", "to": "1.5.0", "proven": True},
            {"from": "1.5.0", "to": "1.5.0", "proven": True},
            # Fixed, tested pairs only. Do not infer support from the running version.
            {"from": "1.3.8", "to": "1.5.1", "proven": True},
            {"from": "1.5.0", "to": "1.5.1", "proven": True},
            {"from": "1.3.8", "to": "1.5.2", "proven": True},
            {"from": "1.5.0", "to": "1.5.2", "proven": True},
            {"from": "1.5.1", "to": "1.5.2", "proven": True},
        ]
    if migrations is None:
        migrations = [
            {
                "from": "1.3.7",
                "to": "1.5.0",
                "proven": False,
                "migration": True,
                "reason": "state format conversion required",
            }
        ]
    return {
        "schema": "r5-support-matrix-1",
        "measured_at": "2026-12-28T03:57:52+00:00",
        "min_provable_version": min_provable_version,
        "recommended_min_version": min_provable_version,
        "hosts": list(hosts),
        "project_types": list(project_types),
        "direct_upgrades": [with_defaults(pair) for pair in direct_upgrades],
        "migrations": [with_defaults(pair) for pair in migrations],
        "compatible_retain": [with_defaults(pair) for pair in (compatible_retain or [])],
    }

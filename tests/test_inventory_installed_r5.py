"""R5-P3-T032 installed-layout inventory compatibility tests.

Security card R5-P3-T032 negative-matrix nodes:
* N1 ``test_binding``  -- cross-project / path / unknown old identity is denied
* N2 ``test_anchor``   -- stale, misbound, cross-project and static install
  records cannot masquerade as a live current session
* N3 ``test_digest``   -- real managed/template changes are denied while the
  normal user section does not cause false drift

All scenarios use isolated temporary HOME/META_FLOW_HOME and temporary
installations (real product install services or explicit legacy 1.3.8 file
layouts); no real workspace install, host hook, external service, Git commit,
push, release or deployment is performed.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from meta_flow import __version__, codex, install, roles, templates
from meta_flow.global_store import bootstrap
from meta_flow.install import install_root
from meta_flow.inventory import (
    Inspect,
    compare,
    compute_candidate_template_manifest,
    compute_template_digest,
    entry_compare_digest,
    resolve_session_id,
    resolve_template_home,
    select_session_anchor,
    session_anchor_hash,
    session_anchor_path,
)
from meta_flow.inventory.fixtures import (
    build_snapshot,
    candidate_manifest,
    support_matrix,
)

FOUR_ROLES = ("manager", "designer", "worker", "maintainer")
PROJECT_KINDS = ("meta-flow", "production")
MANAGED_BODY_START = "<!-- mf:managed:start id=body -->"
MANAGED_BODY_END = "<!-- mf:managed:end id=body -->"
USER_START = "<!-- mf:user:start id=custom -->"
USER_END = "<!-- mf:user:end id=custom -->"


# ---------------------------------------------------------------------------
# Isolation helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def isolated_machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Real global-store layout + temp workspace root; no real install touched."""

    root = tmp_path / "machine"
    home = root / "home"
    global_home = home / ".meta-flow"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("META_FLOW_HOME", str(global_home))
    for name in (
        "CLAUDE_CODE_SESSION_ID",
        "CODEX_THREAD_ID",
        "CODEX_SESSION_ID",
        "MF_ROLE",
        "MF_ACTOR",
    ):
        monkeypatch.delenv(name, raising=False)
    bootstrap()
    return root


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return path


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _seed_workspace(root: Path, project_id: str = "meta-flow", project_kind: str = "meta-flow") -> Path:
    workspace = root / "workspace"
    contract = workspace / "meta-contract"
    worker = workspace / "meta-flow"
    maintainer = workspace / ".meta-flow" / "maintainer"
    for path in (contract / "workspace", contract / ".meta-flow", workspace / ".meta-flow", worker, maintainer):
        path.mkdir(parents=True, exist_ok=True)
    _write_yaml(
        workspace / ".meta-flow" / "workspace.yaml",
        {
            "schema": 1,
            "project_id": project_id,
            "project_kind": project_kind,
            "contract_dir": "meta-contract",
            "subprojects": [
                {"id": "meta-flow", "path": "meta-flow", "delivery": "meta-flow", "agent": "worker"}
            ],
        },
    )
    _write_yaml(
        contract / "workspace" / "mf.workspace.yaml",
        {
            "project": {"id": project_id, "name": f"{project_id} test", "kind": project_kind},
            "subprojects": [
                {"id": "meta-flow", "path": "meta-flow", "delivery": "meta-flow", "agent": "worker"}
            ],
        },
    )
    _write_yaml(
        contract / ".meta-flow" / "role.yaml",
        {"role": "manager", "project_id": project_id, "project_kind": project_kind},
    )
    _write(contract / "workspace" / "CLAUDE.md", "# Contract workspace\n")
    return workspace


def _seed_package(root: Path, version: str) -> None:
    dist = root / "dist" / f"meta_flow-{version}.dist-info"
    dist.mkdir(parents=True, exist_ok=True)
    _write(
        dist / "METADATA",
        (
            "Metadata-Version: 2.1\n"
            "Name: meta-flow\n"
            f"Version: {version}\n"
            "Summary: meta-flow distribution\n"
        ),
    )
    binary = root / "bin" / "mf"
    _write(binary, "#!/usr/bin/env python3\nprint('mf')\n")
    os.chmod(binary, 0o755)


def _probe(version: str) -> dict[str, Any]:
    return {
        "inventory_command": False,
        "command_name": "mf",
        "executable": "bin/mf",
        "resolution_chain": ["bin/mf"],
        "loaded_from": "bin/mf",
        "running_version": version,
        "version_output": f"meta-flow {version}",
        "capabilities": {"session_start_hook": True, "skills": True, "inventory_command": False},
    }


def _real_install(workspace: Path, *, project_id: str = "meta-flow", project_kind: str = "meta-flow") -> None:
    """Create a real canonical manager install via the product install service."""

    install_root(workspace)
    codex.configure(workspace)


def _make_legacy_install(
    workspace: Path,
    *,
    role: str = "manager",
    project_id: str = "meta-flow",
    project_kind: str = "meta-flow",
    project_type: str | None = None,
    schema: int = 1,
    include_identity: bool = True,
    with_boundary: bool = False,
) -> None:
    """Write a real legacy 1.3.8 schema-1 layout (old markers, no canonical).

    Real 1.3.8 install records write only ``project_kind`` (no
    ``project_type``).  ``project_type`` is only supplied by tests that inject
    conflicting or damaged legacy metadata.
    """

    agent_template = getattr(templates, f"AGENT_{role.upper()}")
    claude_body = {
        "manager": templates.MANAGER_CLAUDE,
        "designer": templates.DESIGNER_CLAUDE,
        "worker": templates.WORKER_CLAUDE,
        "maintainer": templates.MAINTAINER_CLAUDE,
    }[role]
    _write(workspace / ".claude" / "agents" / f"{role}.md", agent_template)
    _write(workspace / "CLAUDE.md", install._managed_block(role, claude_body))
    settings = {
        "agent": role,
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Read|Write|Edit|MultiEdit|NotebookEdit|Grep|Glob|Bash",
                    "hooks": [{"type": "command", "command": "mf hook pretool"}],
                }
            ],
            "SessionStart": [
                {
                    "matcher": "startup|resume|clear|compact",
                    "hooks": [{"type": "command", "command": "mf hook session-start"}],
                }
            ],
        },
    }
    _write(workspace / ".claude" / "settings.json", json.dumps(settings, indent=2) + "\n")
    files = [
        {
            "path": f".claude/agents/{role}.md",
            "digest": install._digest_file(workspace / ".claude" / "agents" / f"{role}.md"),
        },
        {
            "path": "CLAUDE.md",
            "digest": install._digest_file(workspace / "CLAUDE.md"),
        },
    ]
    manifest: dict[str, Any] = {
        "schema": schema,
        "role": role,
        "project_id": project_id,
        "install_scope": "project-root",
        "project_dir": str(workspace),
        "workspace_root": str(workspace),
        "contract_dir": None,
        "agents": [role],
        "tool_version": "1.3.8",
        "template_version": "1.3.8",
        "files": files,
        "claude": {"path": "CLAUDE.md", "managed_role": role},
        "settings": {"path": ".claude/settings.json", "agent": role},
        "readme": {"path": "README.md", "created": False},
    }
    if include_identity:
        manifest["project_kind"] = project_kind
        if project_type is not None:
            manifest["project_type"] = project_type
    _write_yaml(workspace / ".meta-flow" / "install.yaml", manifest)
    if with_boundary:
        _write(
            workspace / ".meta-flow" / "boundary.json",
            json.dumps(
                {
                    "text_baseline": {"root": "meta-contract"},
                    "effective_snapshot": {"path": ".meta-flow/state/snapshot.json"},
                    "local_process_area": {
                        "path": ".meta-flow/process",
                        "capacity_bytes": 1_000_000_000,
                    },
                    "archive": {"configured": False},
                    "missing_continuation_inputs": [],
                    "evidence_index": {},
                    "old_logs_present": True,
                    "state_format_version": 2,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
        )
        _write(
            workspace / ".meta-flow" / "state" / "snapshot.json",
            json.dumps({"version": "1.3.8", "format_version": 2}) + "\n",
        )
        _write(
            workspace / ".meta-flow" / "process" / "logs" / "session.log",
            "old process log\n",
        )


def _managed_sha_count(manifest: dict[str, Any]) -> int:
    """Count entry specs carrying a managed-section digest in a candidate."""

    total = 0
    for role_spec in manifest.get("role_rules", {}).values():
        for host_spec in role_spec.get("hosts", {}).values():
            entries = host_spec.get("entries")
            if not isinstance(entries, dict):
                continue
            total += sum(
                1
                for spec in entries.values()
                if isinstance(spec, dict) and spec.get("managed_sha256")
            )
    return total


def _strip_managed_digests(manifest: dict[str, Any]) -> dict[str, Any]:
    """Return a deep copy in the legacy candidate shape (no managed_sha256)."""

    legacy = copy.deepcopy(manifest)
    for role_spec in legacy.get("role_rules", {}).values():
        for host_spec in role_spec.get("hosts", {}).values():
            entries = host_spec.get("entries")
            if not isinstance(entries, dict):
                continue
            for spec in entries.values():
                if isinstance(spec, dict):
                    spec.pop("managed_sha256", None)
    return legacy


def _real_candidate_manifest(
    version: str,
    *,
    project_id: str = "meta-flow",
    project_kind: str = "meta-flow",
    template_info: dict[str, Any] | None = None,
    include_managed: bool = True,
) -> dict[str, Any]:
    from meta_flow.install_r5 import build_candidate_manifest, render_artifact
    from meta_flow.inventory.models import ROLE_DIRS

    manifest = build_candidate_manifest(version, project_id=project_id, project_kind=project_kind)
    if include_managed:
        for role, role_spec in manifest["role_rules"].items():
            rel_dir = ROLE_DIRS[role]
            prefix = "" if rel_dir == "." else rel_dir + "/"
            for host, host_spec in role_spec["hosts"].items():
                artifact = render_artifact(role, host, project_id, project_kind)
                for item in artifact.files:
                    if item.kind not in {"entry_doc", "role_rule"}:
                        continue
                    spec = host_spec["entries"].get(prefix + item.path)
                    if isinstance(spec, dict):
                        info = entry_compare_digest(item.text)
                        spec["managed_sha256"] = info.digest
    else:
        # Legacy candidate manifests predate managed_sha256; the current T033
        # builder emits it, so construct the old shape explicitly.
        manifest = _strip_managed_digests(manifest)
    if template_info is not None:
        manifest["templates"] = {
            "version": template_info["version"],
            "digest": template_info["digest"],
        }
    return manifest


def _restore_user_text(text: str, custom: str) -> str:
    start = text.index(USER_START) + len(USER_START)
    end = text.index(USER_END)
    return text[:start] + "\n" + custom + "\n" + text[end:]


def _managed_replace(text: str, old: str, new: str) -> str:
    start = text.index(MANAGED_BODY_START)
    end = text.index(MANAGED_BODY_END) + len(MANAGED_BODY_END)
    body = text[start:end]
    assert old in body
    return text[:start] + body.replace(old, new, 1) + text[end:]


def _inspect(
    machine: Path,
    *,
    version: str,
    project_id: str | None = "meta-flow",
    project_binding: str | None = "meta-flow",
    session_id: str | None = None,
    now: datetime | None = None,
    **kwargs: Any,
):
    return Inspect(
        "machine-a",
        project_binding,
        "project",
        "auto",
        snapshot_root=machine,
        workspace_rel="workspace",
        global_templates_rel="home/.meta-flow/templates",
        probe=_probe(version),
        now=now or datetime.now(UTC),
        session_id=session_id,
        **kwargs,
    )


def _conclusion(result: Any, role: str = "manager"):
    return next(item for item in result.conclusions if item.role == role)


# ---------------------------------------------------------------------------
# N1 / A1: identity binding, legacy project_kind + schema 1 vs new damage
# ---------------------------------------------------------------------------


def test_binding(isolated_machine: Path) -> None:
    workspace = _seed_workspace(isolated_machine)
    _seed_package(isolated_machine, "1.5.0")
    _real_install(workspace)

    report = _inspect(isolated_machine, version="1.5.0")
    assert report.project_id == "meta-flow"
    assert report.project_type == "meta-flow"
    assert report.install_schema == "3"
    assert report.identity_format == "canonical_schema3"
    assert report.legacy_identity is False
    assert report.template["layout"] == "global_store"
    assert report.template["present"] is True
    assert report.template["path"] == "home/.meta-flow"
    assert report.template["digest"]
    # Static install record exists but is not accepted as a live session.
    manager = next(d for d in report.directories if d.role == "manager")
    assert manager.anchor.status == "missing"
    assert manager.anchor.static_anchor_present is True
    assert "static_install_record_not_session" in manager.anchor.reasons
    assert "static_install_anchor_not_session" in {f.code for f in report.findings}

    candidate = _real_candidate_manifest("1.5.0")
    result = compare([report], candidate, support_matrix(), now=datetime.now(UTC))
    manager_conclusion = _conclusion(result)
    assert manager_conclusion.conclusion != "conflict"
    assert "binding_mismatch" not in manager_conclusion.basis_codes

    # -- Legacy schema 1 / project_kind only (T030 F3) -----------------------
    legacy_root = isolated_machine.parent / "legacy-machine"
    shutil.copytree(isolated_machine / "home", legacy_root / "home")
    legacy_ws = _seed_workspace(legacy_root)
    _seed_package(legacy_root, "1.3.8")
    _make_legacy_install(legacy_ws, with_boundary=True)
    legacy_meta = yaml.safe_load(
        (legacy_ws / ".meta-flow" / "install.yaml").read_text(encoding="utf-8")
    )
    assert legacy_meta["project_kind"] == "meta-flow"
    assert "project_type" not in legacy_meta
    roles.session_start(cwd=legacy_ws, session_id="legacy-session-1")
    legacy_report = _inspect(legacy_root, version="1.3.8", session_id="legacy-session-1")
    assert legacy_report.project_type == "meta-flow"
    assert legacy_report.install_schema == "1"
    assert legacy_report.identity_format == "legacy_schema1"
    assert legacy_report.legacy_identity is True
    legacy_manager = next(d for d in legacy_report.directories if d.role == "manager")
    assert legacy_manager.install_schema == "1"
    assert legacy_manager.legacy_identity is True
    assert legacy_manager.entries
    entry_codes = {code for entry in legacy_manager.entries for code in entry.findings}
    assert "legacy_entry_pending_upgrade" in entry_codes
    assert "entry_rule_version_missing" not in entry_codes
    finding_codes = {finding.code for finding in legacy_report.findings}
    assert "binding_mismatch" not in finding_codes
    assert "identity_incomplete" not in finding_codes
    legacy_compare = compare(
        [legacy_report],
        _real_candidate_manifest("1.5.0", include_managed=False),
        support_matrix(),
        now=datetime.now(UTC),
    )
    legacy_mgr = _conclusion(legacy_compare)
    assert legacy_mgr.conclusion == "direct_upgrade", legacy_mgr.basis
    assert "direct_upgrade_proven" in legacy_mgr.basis_codes
    assert any("legacy_pending_upgrade" in note for note in legacy_mgr.notes)

    # T030 old sample has no CHG-0042 boundary files; missing boundary/state
    # evidence is reported separately (unknown/migration), never as identity
    # damage or a conflict.
    no_boundary_root = isolated_machine.parent / "legacy-no-boundary"
    shutil.copytree(legacy_root / "home", no_boundary_root / "home")
    no_boundary_ws = _seed_workspace(no_boundary_root)
    _seed_package(no_boundary_root, "1.3.8")
    _make_legacy_install(no_boundary_ws, with_boundary=False)
    roles.session_start(cwd=no_boundary_ws, session_id="legacy-noboundary-session")
    no_boundary_report = _inspect(
        no_boundary_root, version="1.3.8", session_id="legacy-noboundary-session"
    )
    assert no_boundary_report.project_type == "meta-flow"
    assert no_boundary_report.identity_format == "legacy_schema1"
    assert "legacy_entry_pending_upgrade" in {
        code
        for directory in no_boundary_report.directories
        for entry in directory.entries
        for code in entry.findings
    }
    no_boundary_result = compare(
        [no_boundary_report],
        _real_candidate_manifest("1.5.0", include_managed=False),
        support_matrix(),
        now=datetime.now(UTC),
    )
    no_boundary_conclusion = _conclusion(no_boundary_result)
    assert no_boundary_conclusion.conclusion in ("unknown", "migration_required")
    assert not ({"binding_mismatch", "entry_rule_version_missing", "identity_incomplete"}
                & set(no_boundary_conclusion.basis_codes))

    # -- Legacy conflicting/invalid fields and unknown schema are rejected ---
    legacy_conflict_root = isolated_machine.parent / "legacy-conflict-machine"
    shutil.copytree(isolated_machine / "home", legacy_conflict_root / "home")
    legacy_conflict_ws = _seed_workspace(legacy_conflict_root)
    _seed_package(legacy_conflict_root, "1.3.8")
    _make_legacy_install(
        legacy_conflict_ws,
        project_kind="meta-flow",
        project_type="production",
        with_boundary=True,
    )
    legacy_conflict_report = _inspect(legacy_conflict_root, version="1.3.8")
    assert "identity_conflict" in {f.code for f in legacy_conflict_report.findings}
    legacy_conflict_result = compare(
        [legacy_conflict_report],
        _real_candidate_manifest("1.5.0", include_managed=False),
        support_matrix(),
        now=datetime.now(UTC),
    )
    legacy_conflict_conclusion = _conclusion(legacy_conflict_result)
    assert legacy_conflict_conclusion.conclusion == "conflict"
    assert "identity_conflict" in legacy_conflict_conclusion.basis_codes

    invalid_root = isolated_machine.parent / "legacy-invalid-machine"
    shutil.copytree(isolated_machine / "home", invalid_root / "home")
    invalid_ws = _seed_workspace(invalid_root)
    _seed_package(invalid_root, "1.3.8")
    _make_legacy_install(
        invalid_ws, project_kind="not-a-project-kind", with_boundary=True
    )
    invalid_report = _inspect(invalid_root, version="1.3.8")
    assert "identity_invalid" in {f.code for f in invalid_report.findings}
    assert invalid_report.project_type == "unknown"
    invalid_result = compare(
        [invalid_report],
        _real_candidate_manifest("1.5.0", include_managed=False),
        support_matrix(),
        now=datetime.now(UTC),
    )
    invalid_conclusion = _conclusion(invalid_result)
    assert invalid_conclusion.conclusion == "conflict"
    assert "identity_invalid" in invalid_conclusion.basis_codes

    unknown_schema_root = isolated_machine.parent / "legacy-unknown-schema"
    shutil.copytree(isolated_machine / "home", unknown_schema_root / "home")
    unknown_schema_ws = _seed_workspace(unknown_schema_root)
    _seed_package(unknown_schema_root, "1.3.8")
    _make_legacy_install(unknown_schema_ws, schema=9, with_boundary=True)
    unknown_schema_report = _inspect(unknown_schema_root, version="1.3.8")
    assert "install_schema_unknown" in {
        f.code for f in unknown_schema_report.findings
    }
    unknown_schema_result = compare(
        [unknown_schema_report],
        _real_candidate_manifest("1.5.0", include_managed=False),
        support_matrix(),
        now=datetime.now(UTC),
    )
    unknown_schema_conclusion = _conclusion(unknown_schema_result)
    assert unknown_schema_conclusion.conclusion == "conflict"
    assert "install_schema_unknown" in unknown_schema_conclusion.basis_codes

    # -- Canonical schema 3 conflicting / invalid fields are rejected --------
    schema3_root = isolated_machine.parent / "schema3-damaged-machine"
    shutil.copytree(isolated_machine / "home", schema3_root / "home")
    schema3_ws = _seed_workspace(schema3_root)
    _seed_package(schema3_root, "1.5.0")
    _real_install(schema3_ws)
    schema3_meta_path = schema3_ws / ".meta-flow" / "install.yaml"
    schema3_meta = yaml.safe_load(schema3_meta_path.read_text(encoding="utf-8"))
    schema3_meta["project_kind"] = "meta-flow"
    schema3_meta["project_type"] = "production"
    _write_yaml(schema3_meta_path, schema3_meta)
    schema3_conflict_report = _inspect(schema3_root, version="1.5.0")
    assert "identity_conflict" in {
        f.code for f in schema3_conflict_report.findings
    }
    schema3_conflict_result = compare(
        [schema3_conflict_report],
        _real_candidate_manifest("1.5.0"),
        support_matrix(),
        now=datetime.now(UTC),
    )
    schema3_conflict_conclusion = _conclusion(schema3_conflict_result)
    assert schema3_conflict_conclusion.conclusion == "conflict"
    assert "identity_conflict" in schema3_conflict_conclusion.basis_codes

    schema3_meta["project_kind"] = "meta-flow"
    schema3_meta["project_type"] = "not-a-project-type"
    _write_yaml(schema3_meta_path, schema3_meta)
    schema3_invalid_report = _inspect(schema3_root, version="1.5.0")
    assert "identity_invalid" in {f.code for f in schema3_invalid_report.findings}
    schema3_invalid_result = compare(
        [schema3_invalid_report],
        _real_candidate_manifest("1.5.0"),
        support_matrix(),
        now=datetime.now(UTC),
    )
    schema3_invalid_conclusion = _conclusion(schema3_invalid_result)
    assert schema3_invalid_conclusion.conclusion == "conflict"
    assert "identity_invalid" in schema3_invalid_conclusion.basis_codes

    # -- New schema 3 damaged (missing project_type) is a conflict -----------
    damaged_root = isolated_machine.parent / "damaged-machine"
    shutil.copytree(isolated_machine / "home", damaged_root / "home")
    damaged_ws = _seed_workspace(damaged_root)
    _seed_package(damaged_root, "1.5.0")
    _real_install(damaged_ws)
    meta_path = damaged_ws / ".meta-flow" / "install.yaml"
    meta = yaml.safe_load(meta_path.read_text(encoding="utf-8"))
    meta.pop("project_type", None)
    _write_yaml(meta_path, meta)
    damaged_report = _inspect(damaged_root, version="1.5.0")
    assert damaged_report.project_type == "unknown"
    assert "identity_incomplete" in {f.code for f in damaged_report.findings}
    damaged_result = compare(
        [damaged_report], _real_candidate_manifest("1.5.0"), support_matrix(), now=datetime.now(UTC)
    )
    damaged_conclusion = _conclusion(damaged_result)
    assert damaged_conclusion.conclusion == "conflict"
    assert "identity_incomplete" in damaged_conclusion.basis_codes

    # -- Unknown old identity is not guessed --------------------------------
    unknown_root = isolated_machine.parent / "unknown-machine"
    shutil.copytree(isolated_machine / "home", unknown_root / "home")
    unknown_ws = _seed_workspace(unknown_root)
    _seed_package(unknown_root, "1.3.8")
    _make_legacy_install(unknown_ws, include_identity=False)
    unknown_report = _inspect(unknown_root, version="1.3.8")
    assert unknown_report.project_type == "unknown"
    assert "identity_unproven" in {f.code for f in unknown_report.findings}
    unknown_result = compare(
        [unknown_report],
        _real_candidate_manifest("1.5.0", include_managed=False),
        support_matrix(),
        now=datetime.now(UTC),
    )
    unknown_conclusion = _conclusion(unknown_result)
    assert unknown_conclusion.conclusion in ("unknown", "conflict")
    assert "identity_unproven" in unknown_conclusion.basis_codes

    # -- Cross-project / conflicting identity is rejected -------------------
    project_meta_path = workspace / ".meta-flow" / "install.yaml"
    original_meta = project_meta_path.read_text(encoding="utf-8")
    conflicting = yaml.safe_load(original_meta)
    conflicting["project_id"] = "other-project"
    _write_yaml(project_meta_path, conflicting)
    cross_report = _inspect(isolated_machine, version="1.5.0")
    assert "binding_mismatch" in {f.code for f in cross_report.findings}
    cross_result = compare(
        [cross_report], _real_candidate_manifest("1.5.0"), support_matrix(), now=datetime.now(UTC)
    )
    cross_conclusion = _conclusion(cross_result)
    assert cross_conclusion.conclusion == "conflict"
    assert "binding_mismatch" in cross_conclusion.basis_codes
    project_meta_path.write_text(original_meta, encoding="utf-8")

    # Path/identity conflict: install.yaml and workspace.yaml disagree.
    ws_yaml_path = workspace / ".meta-flow" / "workspace.yaml"
    original_ws_yaml = ws_yaml_path.read_text(encoding="utf-8")
    ws_yaml_data = yaml.safe_load(original_ws_yaml)
    ws_yaml_data["project_id"] = "other-project"
    _write_yaml(ws_yaml_path, ws_yaml_data)
    path_report = _inspect(isolated_machine, version="1.5.0")
    assert "identity_conflict" in {f.code for f in path_report.findings}
    path_result = compare(
        [path_report], _real_candidate_manifest("1.5.0"), support_matrix(), now=datetime.now(UTC)
    )
    assert _conclusion(path_result).conclusion == "conflict"
    assert "identity_conflict" in _conclusion(path_result).basis_codes
    ws_yaml_path.write_text(original_ws_yaml, encoding="utf-8")

    # -- Production project identity is symmetric ---------------------------
    prod_root = isolated_machine.parent / "prod-machine"
    shutil.copytree(isolated_machine / "home", prod_root / "home")
    prod_ws = _seed_workspace(prod_root, project_id="r5-sample-prod", project_kind="production")
    _seed_package(prod_root, "1.5.0")
    _real_install(prod_ws, project_id="r5-sample-prod", project_kind="production")
    prod_report = _inspect(
        prod_root,
        version="1.5.0",
        project_id="r5-sample-prod",
        project_binding="r5-sample-prod",
    )
    assert prod_report.project_type == "production"
    assert prod_report.identity_format == "canonical_schema3"

    prod_legacy_root = isolated_machine.parent / "prod-legacy-machine"
    shutil.copytree(isolated_machine / "home", prod_legacy_root / "home")
    prod_legacy_ws = _seed_workspace(
        prod_legacy_root, project_id="r5-sample-prod", project_kind="production"
    )
    _seed_package(prod_legacy_root, "1.3.8")
    _make_legacy_install(
        prod_legacy_ws, project_id="r5-sample-prod", project_kind="production"
    )
    prod_legacy_report = _inspect(
        prod_legacy_root,
        version="1.3.8",
        project_id="r5-sample-prod",
        project_binding="r5-sample-prod",
    )
    assert prod_legacy_report.project_type == "production"
    assert prod_legacy_report.identity_format == "legacy_schema1"
    assert prod_legacy_report.legacy_identity is True


# ---------------------------------------------------------------------------
# N2 / A2: real session anchor selection and static-record non-substitution
# ---------------------------------------------------------------------------


def test_anchor(isolated_machine: Path) -> None:
    workspace = _seed_workspace(isolated_machine)
    _seed_package(isolated_machine, "1.5.0")
    _real_install(workspace)

    real_anchor = roles.session_start(cwd=workspace, session_id="session-real-1")
    assert real_anchor is not None
    expected_path = session_anchor_path(workspace, "session-real-1")
    assert expected_path.is_file()
    assert expected_path.name.startswith(session_anchor_hash("session-real-1"))
    assert resolve_session_id("explicit", env={}) == "explicit"
    assert (
        resolve_session_id(None, env={"CLAUDE_CODE_SESSION_ID": "session-real-1"})
        == "session-real-1"
    )
    assert resolve_session_id(None, env={"CODEX_THREAD_ID": "thread-1"}) == "thread-1"
    assert resolve_session_id(None, env={}) is None

    # Static install record alone must not masquerade as a session.
    static_only = _inspect(isolated_machine, version="1.5.0")
    manager_static = next(d for d in static_only.directories if d.role == "manager")
    assert manager_static.anchor.status == "missing"
    assert manager_static.anchor.fresh is not True
    assert manager_static.anchor.static_anchor_present is True
    static_result = compare(
        [static_only], _real_candidate_manifest("1.5.0"), support_matrix(), now=datetime.now(UTC)
    )
    assert _conclusion(static_result).conclusion == "unknown"
    assert "anchor_missing" in _conclusion(static_result).basis_codes

    # A static anchor copied into the legacy anchor path lacks session evidence.
    _write(
        workspace / ".meta-flow" / "anchor.json",
        json.dumps(
            {
                "role": "manager",
                "host": "both",
                "project_id": "meta-flow",
                "version": "1.5.0",
                "rule_version": "1.5.0",
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    )
    copied_static = _inspect(isolated_machine, version="1.5.0")
    assert next(d for d in copied_static.directories if d.role == "manager").anchor.status == (
        "unproven"
    )
    (workspace / ".meta-flow" / "anchor.json").unlink()

    # Positive: bound current session anchor is fresh.
    fresh = _inspect(isolated_machine, version="1.5.0", session_id="session-real-1")
    manager_fresh = next(d for d in fresh.directories if d.role == "manager")
    assert manager_fresh.anchor.status == "fresh"
    assert manager_fresh.anchor.fresh is True
    assert manager_fresh.anchor.selection_source == "session_anchor"
    assert manager_fresh.anchor.session_id == "session-real-1"
    assert manager_fresh.anchor.root_bound is True
    assert manager_fresh.anchor.workspace_bound is True
    assert manager_fresh.anchor.static_anchor_present is True

    selection = select_session_anchor(
        workspace,
        workspace,
        isolated_machine,
        role="manager",
        project_id="meta-flow",
        project_kind="meta-flow",
        session_id="session-real-1",
    )
    assert selection.status == "fresh"
    assert selection.path == expected_path.relative_to(isolated_machine).as_posix()

    fresh_result = compare(
        [fresh], _real_candidate_manifest("1.5.0"), support_matrix(), now=datetime.now(UTC)
    )
    assert "anchor_missing" not in _conclusion(fresh_result).basis_codes
    assert "anchor_mismatch" not in _conclusion(fresh_result).basis_codes

    # Stale: wrong clock / expired session anchor.
    stale_now = datetime.now(UTC) + timedelta(hours=3)
    stale = _inspect(isolated_machine, version="1.5.0", session_id="session-real-1", now=stale_now)
    manager_stale = next(d for d in stale.directories if d.role == "manager")
    assert manager_stale.anchor.status == "stale"
    assert "anchor_stale" in {f.code for f in stale.findings}
    stale_result = compare(
        [stale], _real_candidate_manifest("1.5.0"), support_matrix(), now=stale_now
    )
    assert _conclusion(stale_result).conclusion == "conflict"
    assert "anchor_stale" in _conclusion(stale_result).basis_codes

    # Wrong session id -> missing expected session file (not silently rebound).
    wrong_session = _inspect(isolated_machine, version="1.5.0", session_id="session-other")
    manager_wrong_session = next(d for d in wrong_session.directories if d.role == "manager")
    assert manager_wrong_session.anchor.status == "missing"
    assert "session_anchor_missing" in manager_wrong_session.anchor.reasons

    # Anchor content with a mismatched session id under the expected filename.
    anchor_data = yaml.safe_load(expected_path.read_text(encoding="utf-8"))
    anchor_data["session_id"] = "other-session"
    _write_yaml(expected_path, anchor_data)
    mismatch_session = _inspect(isolated_machine, version="1.5.0", session_id="session-real-1")
    manager_mismatch_session = next(
        d for d in mismatch_session.directories if d.role == "manager"
    )
    assert manager_mismatch_session.anchor.status == "mismatch"
    assert "anchor_session_mismatch" in manager_mismatch_session.anchor.reasons
    anchor_data["session_id"] = "session-real-1"

    # Cross-project anchor.
    anchor_data["project_id"] = "other-project"
    _write_yaml(expected_path, anchor_data)
    cross = _inspect(isolated_machine, version="1.5.0", session_id="session-real-1")
    manager_cross = next(d for d in cross.directories if d.role == "manager")
    assert manager_cross.anchor.status == "mismatch"
    assert "anchor_project_mismatch" in manager_cross.anchor.reasons
    cross_result = compare(
        [cross], _real_candidate_manifest("1.5.0"), support_matrix(), now=datetime.now(UTC)
    )
    assert _conclusion(cross_result).conclusion == "conflict"
    assert "anchor_mismatch" in _conclusion(cross_result).basis_codes
    anchor_data["project_id"] = "meta-flow"

    # Wrong role / wrong path / wrong workspace binding.
    anchor_data["role"] = "worker"
    _write_yaml(expected_path, anchor_data)
    wrong_role = _inspect(isolated_machine, version="1.5.0", session_id="session-real-1")
    assert next(d for d in wrong_role.directories if d.role == "manager").anchor.status == "mismatch"
    anchor_data["role"] = "manager"

    anchor_data["root"] = str(workspace / "meta-flow")
    _write_yaml(expected_path, anchor_data)
    old_path = _inspect(isolated_machine, version="1.5.0", session_id="session-real-1")
    manager_old_path = next(d for d in old_path.directories if d.role == "manager")
    assert manager_old_path.anchor.status == "old_path"
    assert "anchor_old_path" in manager_old_path.anchor.reasons
    old_path_result = compare(
        [old_path], _real_candidate_manifest("1.5.0"), support_matrix(), now=datetime.now(UTC)
    )
    assert _conclusion(old_path_result).conclusion == "conflict"
    assert "anchor_old_path" in _conclusion(old_path_result).basis_codes
    anchor_data["root"] = str(workspace)

    other_workspace = isolated_machine / "other-workspace"
    other_workspace.mkdir(parents=True, exist_ok=True)
    anchor_data["workspace_root"] = str(other_workspace)
    _write_yaml(expected_path, anchor_data)
    wrong_workspace = _inspect(isolated_machine, version="1.5.0", session_id="session-real-1")
    manager_ws = next(d for d in wrong_workspace.directories if d.role == "manager")
    assert manager_ws.anchor.status == "mismatch"
    assert "anchor_workspace_mismatch" in manager_ws.anchor.reasons
    anchor_data["workspace_root"] = str(workspace)

    # Out-of-bounds path (outside the snapshot root) is never bound.
    anchor_data["root"] = str(isolated_machine.parent / "outside-role")
    _write_yaml(expected_path, anchor_data)
    outside = _inspect(isolated_machine, version="1.5.0", session_id="session-real-1")
    manager_outside = next(d for d in outside.directories if d.role == "manager")
    assert manager_outside.anchor.status == "old_path"
    assert "anchor_root_outside_snapshot" in manager_outside.anchor.reasons
    outside_result = compare(
        [outside], _real_candidate_manifest("1.5.0"), support_matrix(), now=datetime.now(UTC)
    )
    assert _conclusion(outside_result).conclusion == "conflict"
    assert "anchor_old_path" in _conclusion(outside_result).basis_codes
    anchor_data["root"] = str(workspace)

    # A future anchor timestamp is a clock anomaly, never a fresh session.
    base_now = datetime.now(UTC)
    saved_updated = anchor_data.get("updated_at")
    anchor_data["updated_at"] = (base_now + timedelta(hours=1)).isoformat()
    _write_yaml(expected_path, anchor_data)
    future = _inspect(
        isolated_machine,
        version="1.5.0",
        session_id="session-real-1",
        now=base_now,
    )
    manager_future = next(d for d in future.directories if d.role == "manager")
    assert manager_future.anchor.status == "stale"
    assert manager_future.anchor.fresh is False
    assert "anchor_time_future" in manager_future.anchor.reasons
    assert "anchor_stale" in {f.code for f in future.findings}
    future_result = compare(
        [future],
        _real_candidate_manifest("1.5.0"),
        support_matrix(),
        now=base_now,
    )
    future_conclusion = _conclusion(future_result)
    assert future_conclusion.conclusion == "conflict"
    assert "anchor_stale" in future_conclusion.basis_codes
    future_selection = select_session_anchor(
        workspace,
        workspace,
        isolated_machine,
        role="manager",
        project_id="meta-flow",
        project_kind="meta-flow",
        session_id="session-real-1",
        now=base_now,
    )
    assert future_selection.status == "stale"
    assert future_selection.fresh is False
    assert "anchor_time_future" in future_selection.reasons
    if saved_updated is None:
        anchor_data.pop("updated_at", None)
    else:
        anchor_data["updated_at"] = saved_updated
    _write_yaml(expected_path, anchor_data)

    # Legacy fixture anchor compatibility (full session evidence accepted).
    _write(
        workspace / ".meta-flow" / "anchor.json",
        json.dumps(
            {
                "role": "manager",
                "project_id": "meta-flow",
                "session_id": "legacy-anchor-session",
                "source": "session-start",
                "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "root": "workspace",
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    )
    # Restore the real anchor content so the legacy file is the only candidate.
    expected_path.unlink()
    legacy_compat = _inspect(isolated_machine, version="1.5.0")
    manager_legacy = next(d for d in legacy_compat.directories if d.role == "manager")
    assert manager_legacy.anchor.status == "fresh"
    assert manager_legacy.anchor.selection_source == "legacy_anchor"


# ---------------------------------------------------------------------------
# N3 / A3: managed entries, user-section isolation and template digest
# ---------------------------------------------------------------------------


def test_digest(isolated_machine: Path) -> None:
    workspace = _seed_workspace(isolated_machine)
    _seed_package(isolated_machine, "1.5.0")
    _real_install(workspace)
    roles.session_start(cwd=workspace, session_id="digest-session")

    # Observed global store is the real layout; stage an independent candidate
    # global store home (same layout) and compute its template digest.
    observed_global = isolated_machine / "home" / ".meta-flow"
    for path in (observed_global / "VERSION",):
        path.write_text("1.5.0\n", encoding="utf-8")
    manifest_path = observed_global / "manifest.yaml"
    manifest_data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest_data["tool_version"] = "1.5.0"
    _write_yaml(manifest_path, manifest_data)

    candidate_global = isolated_machine.parent / "candidate-global"
    shutil.copytree(observed_global, candidate_global)
    candidate_template = compute_candidate_template_manifest(candidate_global, "1.5.0")
    assert candidate_template["version"] == "1.5.0"
    assert candidate_template["layout"] == "global_store"
    assert candidate_template["files"] > 0
    observed_digest, observed_files = compute_template_digest(observed_global)
    assert candidate_template["digest"] == observed_digest
    assert candidate_template["files"] == observed_files
    secret_path = observed_global / "credentials.json"
    secret_path.write_text('{"token": "supersecret-t032-token"}', encoding="utf-8")
    observed_digest_with_secret, _ = compute_template_digest(observed_global)
    assert observed_digest_with_secret == observed_digest
    assert resolve_template_home(observed_global / "templates") == (
        observed_global,
        "global_store",
    )
    with pytest.raises(ValueError):
        compute_candidate_template_manifest(candidate_global, "1.6.0")
    with pytest.raises(ValueError):
        compute_candidate_template_manifest(observed_global / "templates" / "standards", "1.5.0")

    candidate = _real_candidate_manifest("1.5.0", template_info=candidate_template)
    base_report = _inspect(isolated_machine, version="1.5.0", session_id="digest-session")
    assert base_report.read_only_verified is True
    assert "supersecret-t032-token" not in json.dumps(
        base_report.to_dict(), ensure_ascii=False
    )
    assert base_report.template["version"] == "1.5.0"
    assert base_report.template["digest"] == candidate_template["digest"]
    assert base_report.template["files"] == candidate_template["files"]
    assert base_report.template["layout"] == "global_store"
    base_result = compare(
        [base_report], candidate, support_matrix(), now=datetime.now(UTC)
    )
    manager_base = _conclusion(base_result)
    assert manager_base.conclusion != "conflict", manager_base.basis
    assert "entry_digest_mismatch" not in manager_base.basis_codes
    assert "template_digest_mismatch" not in manager_base.basis_codes

    # -- Normal user section (including retained legacy import) is isolated --
    claude_path = workspace / "CLAUDE.md"
    agent_path = workspace / ".claude" / "agents" / "manager.md"
    original_claude = claude_path.read_text(encoding="utf-8")
    original_agent = agent_path.read_text(encoding="utf-8")
    assert USER_START in original_claude and USER_END in original_claude
    claude_path.write_text(
        _restore_user_text(
            original_claude,
            "CUSTOM-CLAUDE-T032\n@meta-flow-contract/workspace/CLAUDE.md",
        ),
        encoding="utf-8",
    )
    agent_path.write_text(
        _restore_user_text(original_agent, "CUSTOM-AGENT-T032"),
        encoding="utf-8",
    )
    user_report = _inspect(isolated_machine, version="1.5.0", session_id="digest-session")
    managed_entries = [
        entry
        for entry in next(d for d in user_report.directories if d.role == "manager").entries
        if entry.present and entry.kind in ("instructions", "agent")
    ]
    assert managed_entries
    assert all(entry.managed_digest for entry in managed_entries)
    assert all(entry.managed_region_kind == "sectioned" for entry in managed_entries)
    user_result = compare(
        [user_report], candidate, support_matrix(), now=datetime.now(UTC)
    )
    manager_user = _conclusion(user_result)
    assert manager_user.conclusion != "conflict", manager_user.basis
    assert "entry_digest_mismatch" not in manager_user.basis_codes

    # Old manifest without managed_sha256 keeps exact full-digest semantics.
    # T033 now emits managed_sha256 from build_candidate_manifest, so the old
    # candidate shape is constructed explicitly instead of assuming omission.
    assert _managed_sha_count(candidate) > 0
    legacy_style_manifest = _real_candidate_manifest(
        "1.5.0", template_info=candidate_template, include_managed=False
    )
    assert _managed_sha_count(legacy_style_manifest) == 0
    old_result = compare(
        [user_report], legacy_style_manifest, support_matrix(), now=datetime.now(UTC)
    )
    manager_old = _conclusion(old_result)
    assert manager_old.conclusion == "conflict"
    assert "entry_digest_mismatch" in manager_old.basis_codes

    # Normal new-format control: with managed_sha256 present, the same user
    # section stays isolated and does not produce false drift.
    new_format_result = compare(
        [user_report], candidate, support_matrix(), now=datetime.now(UTC)
    )
    manager_new = _conclusion(new_format_result)
    assert manager_new.conclusion != "conflict", manager_new.basis
    assert "entry_digest_mismatch" not in manager_new.basis_codes

    # -- Real managed change is rejected even with a normal user section -----
    tampered = _managed_replace(
        claude_path.read_text(encoding="utf-8"),
        "禁止同会话切换角色",
        "允许同会话切换角色",
    )
    claude_path.write_text(tampered, encoding="utf-8")
    tamper_report = _inspect(isolated_machine, version="1.5.0", session_id="digest-session")
    tamper_result = compare([tamper_report], candidate, support_matrix(), now=datetime.now(UTC))
    manager_tamper = _conclusion(tamper_result)
    assert manager_tamper.conclusion == "conflict"
    assert "entry_digest_mismatch" in manager_tamper.basis_codes
    claude_path.write_text(original_claude, encoding="utf-8")

    # -- Real non-user change (heading outside user markers) is rejected -----
    heading_changed = original_claude.replace(
        "# Meta Flow 项目入口（manager）", "# 篡改的入口标题", 1
    )
    assert heading_changed != original_claude
    claude_path.write_text(heading_changed, encoding="utf-8")
    heading_report = _inspect(isolated_machine, version="1.5.0", session_id="digest-session")
    heading_result = compare([heading_report], candidate, support_matrix(), now=datetime.now(UTC))
    manager_heading = _conclusion(heading_result)
    assert manager_heading.conclusion == "conflict"
    assert "entry_digest_mismatch" in manager_heading.basis_codes
    claude_path.write_text(original_claude, encoding="utf-8")

    # -- Duplicated user markers fail closed ---------------------------------
    dup_user = original_agent.replace(USER_START, USER_START + "\n" + USER_START, 1)
    agent_path.write_text(dup_user, encoding="utf-8")
    dup_user_report = _inspect(isolated_machine, version="1.5.0", session_id="digest-session")
    assert "entry_managed_markers_malformed" in {f.code for f in dup_user_report.findings}
    dup_result = compare([dup_user_report], candidate, support_matrix(), now=datetime.now(UTC))
    assert _conclusion(dup_result).conclusion == "conflict"
    agent_path.write_text(original_agent, encoding="utf-8")

    # -- Truncated managed markers fail closed -------------------------------
    malformed = original_agent.replace(MANAGED_BODY_END, "")
    agent_path.write_text(malformed, encoding="utf-8")
    malformed_report = _inspect(isolated_machine, version="1.5.0", session_id="digest-session")
    manager_malformed = next(d for d in malformed_report.directories if d.role == "manager")
    assert "entry_managed_markers_malformed" in {f.code for f in malformed_report.findings}
    malformed_entries = [
        e for e in manager_malformed.entries if e.kind == "agent" and e.host == "claude-code"
    ]
    assert malformed_entries and malformed_entries[0].managed_problem
    malformed_result = compare(
        [malformed_report], candidate, support_matrix(), now=datetime.now(UTC)
    )
    assert _conclusion(malformed_result).conclusion == "conflict"
    assert "entry_managed_markers_malformed" in _conclusion(malformed_result).basis_codes
    agent_path.write_text(original_agent, encoding="utf-8")

    # -- Real template change is rejected (independent candidate digest) -----
    template_file = observed_global / "templates" / "standards" / "SECURITY.md"
    assert template_file.is_file()
    original_template = template_file.read_text(encoding="utf-8")
    template_file.write_text(original_template + "\n未登记漂移\n", encoding="utf-8")
    template_report = _inspect(isolated_machine, version="1.5.0", session_id="digest-session")
    assert template_report.template["digest"] != candidate_template["digest"]
    template_result = compare(
        [template_report], candidate, support_matrix(), now=datetime.now(UTC)
    )
    manager_template = _conclusion(template_result)
    assert manager_template.conclusion == "conflict"
    assert "template_digest_mismatch" in manager_template.basis_codes
    template_file.write_text(original_template, encoding="utf-8")

    # -- Conflicting template version sources are rejected -------------------
    (observed_global / "VERSION").write_text("1.4.9\n", encoding="utf-8")
    conflict_report = _inspect(isolated_machine, version="1.5.0", session_id="digest-session")
    assert conflict_report.template["version_conflict"] is True
    assert "template_version_conflict" in {f.code for f in conflict_report.findings}
    conflict_result = compare(
        [conflict_report], candidate, support_matrix(), now=datetime.now(UTC)
    )
    assert _conclusion(conflict_result).conclusion == "conflict"
    assert "template_version_conflict" in _conclusion(conflict_result).basis_codes

    # -- Missing candidate template content digest is rejected ---------------
    (observed_global / "VERSION").write_text("1.5.0\n", encoding="utf-8")
    healthy_report = _inspect(
        isolated_machine, version="1.5.0", session_id="digest-session"
    )
    missing_digest_candidate = copy.deepcopy(candidate)
    missing_digest_candidate["templates"] = {"version": "1.5.0"}
    missing_result = compare(
        [healthy_report], missing_digest_candidate, support_matrix(), now=datetime.now(UTC)
    )
    manager_missing = _conclusion(missing_result)
    assert manager_missing.conclusion == "conflict"
    assert "template_digest_missing" in manager_missing.basis_codes


# ---------------------------------------------------------------------------
# A2: candidate template digest independent computation interface
# ---------------------------------------------------------------------------


def test_a2_candidate_template_digest(isolated_machine: Path) -> None:
    global_home = isolated_machine / "home" / ".meta-flow"
    info = compute_candidate_template_manifest(global_home, __version__)
    assert info["version"] == __version__
    assert info["digest"]
    assert info["files"] > 0
    assert info["tool_version"] == __version__
    assert isinstance(info["template_version"], str)

    # Independent copy: same managed files -> same digest; modified template
    # file -> different digest; volatile metadata/backups/secrets excluded.
    copy_home = isolated_machine.parent / "candidate-copy"
    shutil.copytree(global_home, copy_home)
    same = compute_candidate_template_manifest(copy_home, __version__)
    assert same["digest"] == info["digest"]
    (copy_home / "templates" / "standards" / "SECURITY.md").write_text(
        "tampered\n", encoding="utf-8"
    )
    changed = compute_candidate_template_manifest(copy_home, __version__)
    assert changed["digest"] != info["digest"]
    (copy_home / "templates" / "standards" / "SECURITY.md.bak").write_text(
        "backup\n", encoding="utf-8"
    )
    (copy_home / "credentials.json").write_text('{"token": "secret"}', encoding="utf-8")
    after_noise = compute_candidate_template_manifest(copy_home, __version__)
    assert after_noise["digest"] == changed["digest"]

    # Only managed trees are read; a secret file outside them never changes it.
    before_secret = compute_candidate_template_manifest(copy_home, __version__)
    (copy_home / "secrets.env").write_text("TOKEN=supersecret\n", encoding="utf-8")
    after_secret = compute_candidate_template_manifest(copy_home, __version__)
    assert after_secret["digest"] == before_secret["digest"]

    # Credential-like file names inside managed trees are excluded by name
    # without being read into the content digest.
    before_managed_secret = compute_candidate_template_manifest(copy_home, __version__)
    (copy_home / "templates" / "credentials.json").write_text(
        '{"token": "managed-secret-t032"}', encoding="utf-8"
    )
    (copy_home / "agents" / ".env").write_text(
        "TOKEN=managed-env-secret\n", encoding="utf-8"
    )
    after_managed_secret = compute_candidate_template_manifest(copy_home, __version__)
    assert after_managed_secret["digest"] == before_managed_secret["digest"]
    assert after_managed_secret["files"] == before_managed_secret["files"]


def test_a2_empty_authorization_empty_template_and_missing_digest(
    isolated_machine: Path,
) -> None:
    workspace = _seed_workspace(isolated_machine)
    _seed_package(isolated_machine, "1.5.0")
    _real_install(workspace)
    roles.session_start(cwd=workspace, session_id="empty-template-session")
    observed_global = isolated_machine / "home" / ".meta-flow"
    (observed_global / "VERSION").write_text("1.5.0\n", encoding="utf-8")
    manifest_path = observed_global / "manifest.yaml"
    manifest_data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest_data["tool_version"] = "1.5.0"
    _write_yaml(manifest_path, manifest_data)

    candidate_template = compute_candidate_template_manifest(observed_global, "1.5.0")
    candidate = _real_candidate_manifest("1.5.0", template_info=candidate_template)
    base_report = _inspect(
        isolated_machine, version="1.5.0", session_id="empty-template-session"
    )
    base_result = compare(
        [base_report], candidate, support_matrix(), now=datetime.now(UTC)
    )
    assert _conclusion(base_result).conclusion != "conflict"

    # Explicit empty authorized roots fail closed: no files are read and no
    # component may be recorded as observed or satisfied.
    empty_auth = Inspect(
        "machine-a",
        "meta-flow",
        "project",
        "auto",
        snapshot_root=isolated_machine,
        workspace_rel="workspace",
        global_templates_rel="home/.meta-flow/templates",
        probe=_probe("1.5.0"),
        now=datetime.now(UTC),
        session_id="empty-template-session",
        authorized_roots=[],
    )
    assert empty_auth.sources == []
    assert empty_auth.directories == []
    assert empty_auth.findings == []
    assert empty_auth.template["present"] is False
    assert empty_auth.template["digest"] is None
    assert empty_auth.redaction["authorized_roots"] == []
    empty_auth_result = compare(
        [empty_auth], candidate, support_matrix(), now=datetime.now(UTC)
    )
    assert empty_auth_result.conclusions == []
    assert empty_auth_result.summary["satisfied"] == 0
    empty_anchor = select_session_anchor(
        workspace,
        workspace,
        isolated_machine,
        role="manager",
        project_id="meta-flow",
        project_kind="meta-flow",
        session_id="empty-template-session",
        allowed=[],
        now=datetime.now(UTC),
    )
    assert empty_anchor.status == "missing"
    assert empty_anchor.fresh is not True
    empty_digest, empty_files = compute_template_digest(
        observed_global, allowed_roots=[]
    )
    assert empty_files == 0
    assert empty_digest != candidate_template["digest"]
    with pytest.raises(ValueError):
        compute_candidate_template_manifest(
            observed_global, "1.5.0", allowed_roots=[]
        )

    # Candidate manifest declaring template version without content digest.
    missing_digest_candidate = copy.deepcopy(candidate)
    missing_digest_candidate["templates"] = {"version": "1.5.0"}
    missing_result = compare(
        [base_report],
        missing_digest_candidate,
        support_matrix(),
        now=datetime.now(UTC),
    )
    missing_conclusion = _conclusion(missing_result)
    assert missing_conclusion.conclusion == "conflict"
    assert "template_digest_missing" in missing_conclusion.basis_codes

    # Observation report declaring template version without content digest.
    missing_obs = copy.deepcopy(base_report.to_dict())
    missing_obs["template"]["digest"] = None
    missing_obs_result = compare(
        [missing_obs], candidate, support_matrix(), now=datetime.now(UTC)
    )
    missing_obs_conclusion = _conclusion(missing_obs_result)
    assert missing_obs_conclusion.conclusion == "conflict"
    assert "template_digest_missing" in missing_obs_conclusion.basis_codes

    # Metadata-only directory is not a candidate global store; an empty
    # managed tree has zero content files and cannot produce a candidate digest.
    metadata_only = isolated_machine.parent / "metadata-only-template"
    _write_yaml(
        metadata_only / "manifest.yaml",
        {"tool_version": "1.5.0", "template_version": "1.5.0"},
    )
    (metadata_only / "VERSION").write_text("1.5.0\n", encoding="utf-8")
    assert resolve_template_home(metadata_only)[1] == "legacy_mirror"
    with pytest.raises(ValueError):
        compute_candidate_template_manifest(metadata_only, "1.5.0")
    empty_global = isolated_machine.parent / "empty-global-template"
    shutil.copytree(metadata_only, empty_global)
    (empty_global / "templates").mkdir()
    assert resolve_template_home(empty_global) == (empty_global, "global_store")
    empty_candidate_digest, empty_candidate_files = compute_template_digest(
        empty_global
    )
    assert empty_candidate_files == 0
    assert empty_candidate_digest
    with pytest.raises(ValueError):
        compute_candidate_template_manifest(empty_global, "1.5.0")

    # Observed metadata-only global template tree is never observed success.
    empty_root = isolated_machine.parent / "empty-template-machine"
    shutil.copytree(isolated_machine / "home", empty_root / "home")
    empty_ws = _seed_workspace(empty_root)
    _seed_package(empty_root, "1.5.0")
    _real_install(empty_ws)
    roles.session_start(cwd=empty_ws, session_id="empty-template-session")
    empty_global_home = empty_root / "home" / ".meta-flow"
    for subdir in ("templates", "agents", "schemas"):
        shutil.rmtree(empty_global_home / subdir, ignore_errors=True)
    (empty_global_home / "templates").mkdir()
    (empty_global_home / "VERSION").write_text("1.5.0\n", encoding="utf-8")
    empty_manifest_path = empty_global_home / "manifest.yaml"
    empty_manifest = yaml.safe_load(empty_manifest_path.read_text(encoding="utf-8")) or {}
    empty_manifest["tool_version"] = "1.5.0"
    empty_manifest["template_version"] = "1.5.0"
    _write_yaml(empty_manifest_path, empty_manifest)
    empty_report = _inspect(
        empty_root, version="1.5.0", session_id="empty-template-session"
    )
    assert empty_report.template["layout"] == "global_store"
    assert empty_report.template["present"] is False
    assert empty_report.template["files"] == 0
    assert empty_report.template["digest"] is None
    assert "template_digest_missing" in {f.code for f in empty_report.findings}
    empty_compare = compare(
        [empty_report],
        _real_candidate_manifest("1.5.0", template_info=candidate_template),
        support_matrix(),
        now=datetime.now(UTC),
    )
    empty_conclusion = _conclusion(empty_compare)
    assert empty_conclusion.conclusion == "conflict"
    assert "template_digest_missing" in empty_conclusion.basis_codes

    # Legacy mirror with metadata but no content files is also rejected.
    legacy_empty_snap = build_snapshot(
        isolated_machine.parent / "legacy-empty-template",
        global_skills=[],
        now=datetime(2026, 12, 24, 12, 0, tzinfo=UTC),
    )
    legacy_empty_report = Inspect(
        "machine-a",
        "meta-flow",
        "project",
        "auto",
        snapshot_root=legacy_empty_snap.root,
        now=datetime(2026, 12, 24, 12, 0, tzinfo=UTC),
    )
    assert legacy_empty_report.template["layout"] == "legacy_mirror"
    assert legacy_empty_report.template["present"] is False
    assert legacy_empty_report.template["digest"] is None
    assert "template_digest_missing" in {
        f.code for f in legacy_empty_report.findings
    }
    legacy_empty_result = compare(
        [legacy_empty_report],
        candidate_manifest("1.5.0"),
        support_matrix(),
        now=datetime(2026, 12, 24, 12, 0, tzinfo=UTC),
    )
    legacy_empty_conclusion = _conclusion(legacy_empty_result)
    assert legacy_empty_conclusion.conclusion == "conflict"
    assert "template_digest_missing" in legacy_empty_conclusion.basis_codes


# ---------------------------------------------------------------------------
# Public entry point (python -m meta_flow.inventory) with real snapshot
# ---------------------------------------------------------------------------


def test_public_cli_entry(isolated_machine: Path) -> None:
    workspace = _seed_workspace(isolated_machine)
    _seed_package(isolated_machine, "1.5.0")
    _real_install(workspace)
    roles.session_start(cwd=workspace, session_id="cli-session-1")

    evidence_root = isolated_machine.parent / "evidence"
    project_root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(project_root / "src")
    env["HOME"] = str(isolated_machine / "home")
    env["META_FLOW_HOME"] = str(isolated_machine / "home" / ".meta-flow")
    for name in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID"):
        env.pop(name, None)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "meta_flow.inventory",
            "inspect",
            "--snapshot-root",
            str(isolated_machine),
            "--machine-alias",
            "machine-a",
            "--project-binding",
            "meta-flow",
            "--session-id",
            "cli-session-1",
            "--evidence-root",
            str(evidence_root),
            "--run",
            "cli-real",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "inspect: machine=machine-a project=meta-flow directories=" in proc.stdout
    assert "read_only=True" in proc.stdout
    report_json = evidence_root / "cli-real" / "inventory" / "inventory-report.json"
    assert report_json.is_file()
    payload = json.loads(report_json.read_text(encoding="utf-8"))
    assert payload["install_schema"] == "3"
    assert payload["identity_format"] == "canonical_schema3"
    assert payload["template"]["layout"] == "global_store"
    manager = next(d for d in payload["directories"] if d["role"] == "manager")
    assert manager["anchor"]["status"] == "fresh"
    assert manager["anchor"]["selection_source"] == "session_anchor"
    serialized = report_json.read_text(encoding="utf-8")
    assert str(isolated_machine) not in serialized
    assert "/root/" not in serialized

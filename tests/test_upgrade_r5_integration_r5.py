"""CHG-0044 U1-U3 integration: real Inventory/Compare -> Upgrade -> HostAdapter."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from test_upgrade_r5_support import (
    FaultRecorder,
    PowerLoss,
    host_session_evidence,
    make_actor,
    snapshot,
    write_file,
)

from meta_flow.host_adapter import (
    CURRENT_RULE_VERSION,
    ROLE_RULES,
    ROLE_SKILL_TRIGGERS,
)
from meta_flow.host_adapter import bind as host_bind
from meta_flow.inventory import Compare, Inspect, compare, export_sanitized
from meta_flow.inventory.fixtures import (
    candidate_manifest,
    support_matrix,
    template_digest,
)
from meta_flow.state_store import StateStore
from meta_flow.upgrade_r5 import (
    ReloadEvidence,
    UpgradeError,
    UpgradeService,
    builtin_registry,
    derive_directory_id,
    from_inventory_report,
    is_compare_report,
    is_inventory_report,
    normalize_observation,
)
from meta_flow.upgrade_r5.models import TARGET_VERSION

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
ROLE_DIRS = {
    "manager": ".",
    "designer": "meta-contract",
    "worker": "meta-flow",
    "maintainer": ".meta-flow/maintainer",
}


def _prepare_snapshot(
    tmp_path: Path,
    *,
    root_name: str = "snap",
    roles: tuple[str, ...] = ("worker",),
    project_id: str = "meta-flow",
    project_type: str = "meta-flow",
    installed_version: str = "1.3.8",
    override_metadata: dict[str, dict[str, str]] | None = None,
) -> tuple[Path, Path, dict[str, Path]]:
    root = tmp_path / root_name
    workspace = root / "workspace"
    registry = builtin_registry()
    # Manager install at the workspace root (real CHG-0041 layout); its
    # .meta-flow/install.yaml doubles as the workspace project metadata.
    manager_dir = workspace
    manager_dir.mkdir(parents=True, exist_ok=True)
    manager_manifest = registry.target_manifest(
        installed_version, "manager", "both", project_type, project_id
    )
    for rel_path, spec in manager_manifest.items():
        write_file(manager_dir / rel_path, spec.content, spec.mode)
    write_file(workspace / "meta-contract" / "docs" / "BASELINE.md", "# 基线\n")
    write_file(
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
                "missing_continuation_inputs": [
                    {
                        "input_id": "in-cont-1",
                        "task_id": "t1",
                        "reason": "need continuation input",
                        "source": "owner-a",
                    }
                ],
            },
            ensure_ascii=False,
        )
        + "\n",
    )
    write_file(
        workspace / ".meta-flow" / "state" / "snapshot.json",
        json.dumps({"version": installed_version, "format_version": 2}) + "\n",
    )
    write_file(workspace / ".meta-flow" / "process" / "logs" / "session.log", "log\n")
    write_file(
        root / "home" / ".meta-flow" / "templates" / "manifest.json",
        json.dumps(
            {
                "schema": "meta-flow-templates-1",
                "version": installed_version,
                "header": f"<!-- meta-flow templates v{installed_version} -->",
                "digest": template_digest(installed_version),
            },
            ensure_ascii=False,
        )
        + "\n",
    )
    write_file(
        root / "home" / ".meta-flow" / "templates" / "standards" / "SECURITY.md",
        "# template fixture\n",
    )
    write_file(
        root / "dist" / f"meta_flow-{installed_version}.dist-info" / "METADATA",
        f"Metadata-Version: 2.1\nName: meta-flow\nVersion: {installed_version}\n",
    )
    role_dirs: dict[str, Path] = {"manager": manager_dir}
    anchors = {
        "manager": (
            manager_dir,
            {
                "role": "manager",
                "project_id": project_id,
                "session_id": "sess-manager",
                "source": "session-start",
                "updated_at": (NOW - timedelta(seconds=60)).isoformat(
                    timespec="seconds"
                ),
                "root": "workspace",
                "delivery": project_id,
            },
        )
    }
    overrides = override_metadata or {}
    for role in roles:
        if role == "manager":
            continue
        rel = ROLE_DIRS[role]
        role_dir = workspace / rel
        role_dir.mkdir(parents=True, exist_ok=True)
        manifest = registry.target_manifest(
            installed_version, role, "both", project_type, project_id
        )
        for rel_path, spec in manifest.items():
            write_file(role_dir / rel_path, spec.content, spec.mode)
        if role in overrides:
            meta = {
                "project_id": project_id,
                "project_type": project_type,
                "project_kind": project_type,
                "install_scope": "subproject",
                "role": role,
            }
            meta.update(overrides[role])
            write_file(
                role_dir / ".meta-flow" / "install.yaml",
                "".join(f"{key}: {value}\n" for key, value in meta.items()),
            )
        anchor_root = role_dir.relative_to(root).as_posix()
        anchors[role] = (
            role_dir,
            {
                "role": role,
                "project_id": project_id,
                "session_id": f"sess-{role}",
                "source": "session-start",
                "updated_at": (NOW - timedelta(seconds=60)).isoformat(
                    timespec="seconds"
                ),
                "root": anchor_root,
                "delivery": project_id,
            },
        )
        role_dirs[role] = role_dir
    for role_dir, anchor in anchors.values():
        write_file(
            role_dir / ".meta-flow" / "anchor.json",
            json.dumps(anchor, ensure_ascii=False) + "\n",
        )
    return root, workspace, role_dirs


def _inspect_and_compare(
    root: Path,
    *,
    project_id: str = "meta-flow",
    machine_alias: str = "machine-a",
    candidate_version: str = TARGET_VERSION,
    now: datetime = NOW,
    scope: str = "role:worker",
):
    probe = {
        "inventory_command": False,
        "session_id": "sess-current",
        "executable": "bin/mf",
        "loaded_from": "bin/mf",
        "running_version": "1.3.8",
        "version_output": "meta-flow 1.3.8",
        "capabilities": {
            "session_start_hook": True,
            "skills": True,
            "inventory_command": False,
        },
    }
    report = Inspect(
        machine_alias,
        project_id,
        scope,
        "auto",
        snapshot_root=root,
        now=now,
        probe=probe,
    )
    candidate = candidate_manifest(candidate_version, project_id=project_id)
    matrix = support_matrix()
    compare_report = compare([report], candidate, matrix, now=now)
    return report, compare_report


def _binding(
    project_id: str,
    role: str,
    role_dir: Path,
    **extra: Any,
) -> dict[str, Any]:
    rel = ROLE_DIRS[role]
    dir_id = derive_directory_id(project_id, rel)
    spec: dict[str, Any] = {
        "root": str(role_dir),
        "project_id": project_id,
        "role": role,
        "binding_target": f"workspace:{project_id}",
        "capabilities": {"local_template_binding": False},
        "asset_roots": ["docs"],
    }
    spec.update(extra)
    return {dir_id: spec}


def _host_binding(
    directory_root: Path,
    *,
    role: str = "worker",
    project_id: str = "meta-flow",
    project_kind: str = "meta-flow",
    host: str = "claude-code",
    session_id: str = "session-reload-host",
):
    rule_version = CURRENT_RULE_VERSION
    if host == "claude-code":
        entries = [
            {
                "path": ".claude/settings.json",
                "host": host,
                "kind": "settings",
                "load": "actual",
                "default_agent": role,
                "session_start_hook": "mf hook session-start",
                "rule_version": rule_version,
            },
            {
                "path": f".claude/agents/{role}.md",
                "host": host,
                "kind": "role-file",
                "load": "actual",
                "role": role,
                "rule_version": rule_version,
                "rules": dict(ROLE_RULES[role]),
            },
        ]
    else:
        entries = [
            {
                "path": "AGENTS.md",
                "host": host,
                "kind": "agents-md",
                "load": "actual",
                "role": role,
                "rule_version": rule_version,
                "rules": dict(ROLE_RULES[role]),
            },
            {
                "path": ".codex/hooks.json",
                "host": host,
                "kind": "hooks",
                "load": "actual",
                "session_start_hook": "mf hook session-start",
                "rule_version": rule_version,
            },
        ]
    skills = [
        {
            "name": trigger["skill"],
            "version": rule_version,
            "source": "managed",
            "project_id": project_id,
            "role": role,
            "host": host,
        }
        for trigger in ROLE_SKILL_TRIGGERS[role]
    ]
    project = {
        "id": project_id,
        "kind": project_kind,
        "rule_version": rule_version,
        "bindings": {role: "."},
        "allowed_paths": ["**"],
        "operations": ["read", "edit", "test"],
        "task_scope": {"allowed_paths": ["**"], "operations": ["read", "edit", "test"]},
    }
    session = {
        "id": session_id,
        "host": host,
        "role": role,
        "project_id": project_id,
        "active": True,
        "anchor": {
            "session_id": session_id,
            "source": "session-start",
            "role": role,
            "host": host,
            "project_id": project_id,
            "active": True,
        },
    }
    result = host_bind(
        str(directory_root),
        str(directory_root),
        role,
        session,
        project,
        host=host,
        entries=entries,
        skills=skills,
        task_scope={"allowed_paths": ["**"], "operations": ["read", "edit", "test"]},
    )
    assert result.ok, result.deny
    return result


def _both_host_bindings(
    directory_root: Path,
    *,
    session_id: str,
    role: str = "worker",
    project_id: str = "meta-flow",
    project_kind: str = "meta-flow",
):
    """Independent new session per host for a host='both' directory."""
    return {
        "hosts": {
            "claude-code": _host_binding(
                directory_root,
                role=role,
                project_id=project_id,
                project_kind=project_kind,
                host="claude-code",
                session_id=session_id,
            ),
            "codex": _host_binding(
                directory_root,
                role=role,
                project_id=project_id,
                project_kind=project_kind,
                host="codex",
                session_id=f"{session_id}-codex",
            ),
        }
    }


def _make_service(tmp_path: Path, *, state_name: str = "state", **kwargs: Any) -> UpgradeService:
    return UpgradeService(
        state_dir=tmp_path / state_name,
        registry=builtin_registry(),
        **kwargs,
    )


def test_identity(tmp_path: Path) -> None:
    """N1: real Inventory+Compare binding; missing IDs / project-path mismatch deny."""
    root, workspace, role_dirs = _prepare_snapshot(tmp_path)
    worker_dir = role_dirs["worker"]
    write_file(worker_dir / "docs" / "business" / "RECORD-001.md", "# 业务记录\n")
    report, compare_report = _inspect_and_compare(root)
    assert is_inventory_report(report) and is_compare_report(compare_report)
    assert report.read_only_verified is True
    conclusion = next(
        item for item in compare_report.conclusions if item.role == "worker"
    )
    assert conclusion.conclusion == "direct_upgrade"

    binding = _binding("meta-flow", "worker", worker_dir)
    dir_id = next(iter(binding))
    before = snapshot(root)
    inventory = from_inventory_report(
        report, compare_report, binding=binding, max_age_seconds=3600, now=NOW
    )
    inventory_again = from_inventory_report(
        report.to_dict(), compare_report.to_dict(), binding=binding, max_age_seconds=3600,
        now=NOW,
    )
    assert inventory.inventory_id == inventory_again.inventory_id
    assert inventory.directories[dir_id].directory_id == dir_id
    assert inventory.directories[dir_id].installed_version == "1.3.8"
    assert inventory.directories[dir_id].conclusion == "direct"
    assert inventory.directories[dir_id].root == str(worker_dir)
    assert inventory.directories[dir_id].binding_ok is True
    assert inventory.source_provenance["report_digest"].startswith("sha256:")
    assert inventory.source_provenance["compare_digest"].startswith("sha256:")
    assert snapshot(root) == before

    service = _make_service(tmp_path)
    registered_id = service.register_inventory(report, compare=compare_report, binding=binding)
    assert registered_id == inventory.inventory_id
    plan = service.plan(registered_id, service.registry.target_digest(), actor=make_actor())
    dp = plan.directories[dir_id]
    assert dp.operations
    assert not plan.directories[dir_id].blockers and not plan.directories[dir_id].conflicts
    assert plan.input_gaps and plan.input_gaps[0].input_id == "in-cont-1"
    assert snapshot(root) == before
    assert not service.state_dir.exists()

    # Missing trusted report identifiers fail closed before any plan.
    for field in ("project_id", "machine_alias", "generated_at"):
        broken = report.to_dict()
        broken[field] = ""
        with pytest.raises(UpgradeError) as exc:
            from_inventory_report(broken, compare_report, binding=binding)
        assert exc.value.code in ("INPUT_GAP", "INVALID_INVENTORY"), field
    bad_schema = report.to_dict()
    bad_schema["schema_version"] = "unknown"
    with pytest.raises(UpgradeError):
        from_inventory_report(bad_schema, compare_report, binding=binding)
    read_only_broken = report.to_dict()
    read_only_broken["read_only_verified"] = False
    with pytest.raises(UpgradeError):
        from_inventory_report(read_only_broken, compare_report, binding=binding)

    # Sanitized report without explicit binding cannot infer a local write root.
    unbound = from_inventory_report(report, compare_report, binding=None)
    assert unbound.directories[dir_id].root == ""
    assert unbound.directories[dir_id].binding_ok is False
    assert unbound.directories[dir_id].conclusion == "unknown"
    service_unbound = _make_service(tmp_path, state_name="state-unbound")
    service_unbound.register_inventory(unbound)
    plan_unbound = service_unbound.plan(
        unbound.inventory_id, service_unbound.registry.target_digest(),
        actor=make_actor(),
    )
    assert plan_unbound.directories[dir_id].blockers
    assert not plan_unbound.directories[dir_id].operations
    assert snapshot(root) == before
    assert not service_unbound.state_dir.exists()

    # Missing CompareReport leaves the directory unknown; adapter never computes it.
    no_compare = from_inventory_report(report, None, binding=binding)
    assert no_compare.directories[dir_id].conclusion == "unknown"
    assert no_compare.source_provenance["directories"][dir_id]["compare_reason"] == (
        "compare_report_missing"
    )

    # Relative / cross-project / mismatched bindings fail closed.
    relative = _binding("meta-flow", "worker", Path("relative/worker"))
    rel_inv = from_inventory_report(report, compare_report, binding=relative)
    assert rel_inv.directories[dir_id].root == ""
    assert rel_inv.directories[dir_id].binding_ok is False
    assert rel_inv.directories[dir_id].conclusion in ("unknown", "conflict")
    with pytest.raises(UpgradeError) as exc:
        from_inventory_report(
            report,
            compare_report,
            binding={"project_id": "proj-b", **binding},
        )
    assert exc.value.code in ("CROSS_PROJECT", "INVALID_BINDING")
    mismatch_binding = _binding("meta-flow", "worker", worker_dir)
    mismatch_binding[dir_id]["project_id"] = "proj-b"
    mismatched = from_inventory_report(report, compare_report, binding=mismatch_binding)
    assert mismatched.directories[dir_id].root == ""
    assert mismatched.directories[dir_id].binding_ok is False
    assert mismatched.directories[dir_id].conclusion == "conflict"

    # Stale compare/report fails freshness.
    stale_compare = compare_report.to_dict()
    stale_compare["generated_at"] = (NOW - timedelta(hours=1)).isoformat(timespec="seconds")
    with pytest.raises(UpgradeError) as exc:
        from_inventory_report(report, stale_compare, binding=binding)
    assert exc.value.code == "INPUT_GAP"
    with pytest.raises(UpgradeError) as exc:
        from_inventory_report(
            report,
            compare_report,
            binding=binding,
            max_age_seconds=1,
            now=NOW + timedelta(hours=1),
        )
    assert exc.value.code == "INPUT_GAP"
    cross_compare = compare_report.to_dict()
    cross_compare["project_id"] = "proj-b"
    with pytest.raises(UpgradeError) as exc:
        from_inventory_report(report, cross_compare, binding=binding)
    assert exc.value.code == "CROSS_PROJECT"


def test_refresh(tmp_path: Path) -> None:
    """N2: pre-write same-source recheck rejects load loss, drift and conclusion change."""
    # 1) Compare conclusion changed after planning -> reject before any write.
    root, _workspace, role_dirs = _prepare_snapshot(tmp_path, root_name="snap-conclusion")
    worker_dir = role_dirs["worker"]
    report, compare_report = _inspect_and_compare(root)
    binding = _binding("meta-flow", "worker", worker_dir)
    dir_id = next(iter(binding))
    initial = from_inventory_report(report, compare_report, binding=binding)
    service = _make_service(tmp_path, state_name="state-conclusion")
    service.register_inventory(initial)
    plan = service.plan(
        initial.inventory_id, service.registry.target_digest(), actor=make_actor()
    )
    assert plan.directories[dir_id].operations
    mutated = initial.to_dict()
    mutated["directories"][dir_id]["conclusion"] = "unknown"
    refreshed = normalize_observation(mutated)
    assert refreshed.source_provenance["digest"] == initial.source_provenance["digest"]
    service.inventory_provider = lambda _inventory_id: refreshed
    before = snapshot(root)
    result = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=make_actor())
    rejected = {item["directory_id"]: item for item in result.rejected_directories}
    assert result.status == "blocked" and result.authority_granted is False
    assert rejected[dir_id]["code"] == "PLAN_BLOCKER"
    assert snapshot(root) == before
    assert not service.state_dir.exists()

    # 2) Load evidence lost after planning -> reject before any write.
    root2, _ws2, role_dirs2 = _prepare_snapshot(tmp_path, root_name="snap-load")
    worker_dir2 = role_dirs2["worker"]
    report2, compare_report2 = _inspect_and_compare(root2)
    binding2 = _binding("meta-flow", "worker", worker_dir2)
    initial2 = from_inventory_report(report2, compare_report2, binding=binding2)
    service2 = _make_service(tmp_path, state_name="state-load")
    service2.register_inventory(initial2)
    plan2 = service2.plan(
        initial2.inventory_id, service2.registry.target_digest(), actor=make_actor()
    )
    mutated2 = initial2.to_dict()
    entry_path = next(
        path for path in mutated2["directories"][dir_id]["entries"]
        if "CLAUDE.md" in path
    )
    mutated2["directories"][dir_id]["entries"][entry_path]["load_status"] = "unproven"
    refreshed2 = normalize_observation(mutated2)
    service2.inventory_provider = lambda _inventory_id: refreshed2
    before2 = snapshot(root2)
    result2 = service2.apply(plan2.plan_id, plan2.expected_manifest_digest, actor=make_actor())
    rejected2 = {item["directory_id"]: item for item in result2.rejected_directories}
    assert result2.status == "blocked"
    assert rejected2[dir_id]["code"] == "LOAD_MISMATCH"
    assert snapshot(root2) == before2
    assert not service2.state_dir.exists()

    # 3) Directory drift after planning -> reject directory and dependent group.
    root3, _ws3, role_dirs3 = _prepare_snapshot(tmp_path, root_name="snap-drift")
    worker_dir3 = role_dirs3["worker"]
    report3, compare_report3 = _inspect_and_compare(root3)
    binding3 = _binding("meta-flow", "worker", worker_dir3)
    initial3 = from_inventory_report(report3, compare_report3, binding=binding3)
    service3 = _make_service(tmp_path, state_name="state-drift")
    service3.register_inventory(initial3)
    plan3 = service3.plan(
        initial3.inventory_id, service3.registry.target_digest(), actor=make_actor()
    )
    target_file = worker_dir3 / "CLAUDE.md"
    target_file.write_text(target_file.read_text(encoding="utf-8") + "drift\n", encoding="utf-8")
    before3 = snapshot(root3)
    result3 = service3.apply(plan3.plan_id, plan3.expected_manifest_digest, actor=make_actor())
    rejected3 = {item["directory_id"]: item for item in result3.rejected_directories}
    assert result3.status == "blocked"
    assert rejected3[dir_id]["code"] == "DIGEST_DRIFT"
    assert snapshot(root3) == before3
    assert not service3.state_dir.exists()

    # 4) Same-source provenance changed after planning -> reject as source drift.
    root4, _ws4, role_dirs4 = _prepare_snapshot(tmp_path, root_name="snap-source")
    worker_dir4 = role_dirs4["worker"]
    report4, compare_report4 = _inspect_and_compare(root4)
    binding4 = _binding("meta-flow", "worker", worker_dir4)
    initial4 = from_inventory_report(report4, compare_report4, binding=binding4)
    service4 = _make_service(tmp_path, state_name="state-source")
    service4.register_inventory(initial4)
    plan4 = service4.plan(
        initial4.inventory_id, service4.registry.target_digest(), actor=make_actor()
    )
    mutated4 = initial4.to_dict()
    mutated4["source_provenance"]["digest"] = "sha256:changed-source"
    refreshed4 = normalize_observation(mutated4)
    assert refreshed4.inventory_id == initial4.inventory_id
    service4.inventory_provider = lambda _inventory_id: refreshed4
    before4 = snapshot(root4)
    result4 = service4.apply(plan4.plan_id, plan4.expected_manifest_digest, actor=make_actor())
    rejected4 = {item["directory_id"]: item for item in result4.rejected_directories}
    assert result4.status == "blocked"
    assert rejected4[dir_id]["code"] == "IDENTITY_CHANGED"
    assert "source changed" in rejected4[dir_id]["reason"]
    assert snapshot(root4) == before4
    assert not service4.state_dir.exists()


def test_reload(tmp_path: Path) -> None:
    """N3: reload requires new-session HostAdapter actual-load evidence."""
    root, _workspace, role_dirs = _prepare_snapshot(tmp_path)
    worker_dir = role_dirs["worker"]
    report, compare_report = _inspect_and_compare(root)
    binding = _binding("meta-flow", "worker", worker_dir)
    dir_id = next(iter(binding))
    adapted = from_inventory_report(report, compare_report, binding=binding)
    store = StateStore("meta-flow", tmp_path / "store.sqlite")
    service = _make_service(tmp_path, store_adapter=store)
    inventory_id = service.register_inventory(
        report, compare=compare_report, binding=binding
    )
    plan = service.plan(inventory_id, service.registry.target_digest(), actor=make_actor())
    applied = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=make_actor())
    assert applied.status == "applied_pending_reload"
    run_id = applied.run_id
    apply_session = make_actor().session_id

    # Old session (apply session) cannot verify reload.
    old_session = service.verify_reload(
        run_id, apply_session, actor=make_actor(session_id=apply_session)
    )
    assert old_session.status == "denied" and old_session.block_cleared is False

    # Declaration-only mapping/callable, missing evidence and old version are denied.
    declared = service.verify_reload(
        run_id,
        "session-declared",
        {dir_id: TARGET_VERSION},
        actor=make_actor(session_id="session-declared"),
    )
    assert declared.status == "blocked" and declared.block_cleared is False
    assert declared.evidence_source == "declared_only"
    assert "declared_version_without_actual_load_evidence" in declared.mismatches[0]["reason"]
    callable_declared = service.verify_reload(
        run_id,
        "session-callable",
        lambda _dir_id: TARGET_VERSION,
        actor=make_actor(session_id="session-callable"),
    )
    assert callable_declared.status == "blocked" and not callable_declared.authority_granted
    no_evidence = service.verify_reload(
        run_id,
        "session-none",
        actor=make_actor(session_id="session-none"),
    )
    assert no_evidence.status == "blocked" and no_evidence.evidence_source == "none"
    old_version = service.verify_reload(
        run_id,
        "session-old-version",
        host_session_evidence(service, run_id, "session-old-version", {dir_id: "1.3.8"}),
        actor=make_actor(session_id="session-old-version"),
    )
    assert old_version.status == "blocked" and old_version.mismatches[0]["code"] == "RELOAD_MISMATCH"

    # Evidence bound to another session / project / role / root is rejected.
    old_evidence = ReloadEvidence(
        project_id="meta-flow",
        role="worker",
        host="claude-code",
        root=str(worker_dir),
        session_id="session-old-host",
        observed_version=TARGET_VERSION,
        entries=(
            {
                "path": ".claude/agents/worker.md",
                "load": "actual",
                "rule_version": TARGET_VERSION,
            },
        ),
        session_start={
            "verified": True,
            "source": "session-start",
            "session_id": "session-old-host",
            "role": "worker",
            "host": "claude-code",
            "project_id": "meta-flow",
        },
        actual_load_verified=True,
    )
    wrong_session = service.verify_reload(
        run_id,
        "session-new",
        old_evidence,
        actor=make_actor(session_id="session-new"),
    )
    assert wrong_session.status == "blocked" and not wrong_session.block_cleared
    wrong_project_bind = _host_binding(
        worker_dir, session_id="session-wrong-project", project_id="proj-b"
    )
    wrong_project = service.verify_reload(
        run_id,
        "session-wrong-project",
        wrong_project_bind,
        actor=make_actor(session_id="session-wrong-project"),
    )
    assert wrong_project.status == "blocked" and not wrong_project.authority_granted

    # Direct verify_reload on a host='both' directory also refuses single-host
    # authorization and rejects one session proving both hosts.
    single_host = service.verify_reload(
        run_id,
        "session-single-host",
        _host_binding(worker_dir, session_id="session-single-host"),
        actor=make_actor(session_id="session-single-host"),
    )
    assert single_host.status == "pending_host_evidence", single_host.mismatches
    assert single_host.authority_granted is False and single_host.block_cleared is False
    single_ledger = service.state.read_ledger(run_id)
    assert single_ledger["authority_granted"] is False
    single_hosts = single_ledger["reload_host_evidence"][run_id][dir_id]
    assert single_hosts["claude-code"]["status"] == "verified_pending"
    assert "codex" not in single_hosts
    same_session_both = {
        "hosts": {
            "claude-code": _host_binding(worker_dir, session_id="session-both-same"),
            "codex": _host_binding(
                worker_dir, host="codex", session_id="session-both-same"
            ),
        }
    }
    same_session = service.verify_reload(
        run_id,
        "session-both-same",
        same_session_both,
        actor=make_actor(session_id="session-both-same"),
    )
    assert same_session.status == "blocked"
    assert same_session.authority_granted is False and same_session.block_cleared is False
    assert any(
        item.get("reason") == "hosts_require_independent_new_sessions"
        for item in same_session.mismatches
    )

    # Real HostAdapter BindResult verifies the new session; StateStore read recorded.
    host_binding = _both_host_bindings(worker_dir, session_id="session-host-ok")
    verified = service.verify_reload(
        run_id,
        "session-host-ok",
        host_binding,
        actor=make_actor(session_id="session-host-ok"),
    )
    assert verified.status == "verified", verified.mismatches
    assert verified.authority_granted is True and verified.block_cleared is True
    assert verified.evidence_source == "host_binding"
    assert verified.store_checks and verified.store_checks[0]["ok"] is True
    ledger = service.state.read_ledger(run_id)
    assert ledger["reload"]["evidence_source"] == "host_binding"
    assert ledger["reload"]["store_checks"][0]["schema"]

    # A state store bound to another project fails its public read closed.
    other_store = StateStore("proj-b", tmp_path / "store-b.sqlite")
    other_service = UpgradeService(
        state_dir=tmp_path / "state",
        registry=builtin_registry(),
        store_adapter=other_store,
    )
    store_fail = other_service.verify_reload(
        run_id,
        "session-store-fail",
        _both_host_bindings(worker_dir, session_id="session-store-fail"),
        actor=make_actor(session_id="session-store-fail"),
    )
    assert store_fail.status == "blocked" and store_fail.authority_granted is False
    assert any("store_read_failed" in m.get("reason", "") for m in store_fail.mismatches)
    assert adapted.inventory_id == inventory_id
    store.close()
    other_store.close()


def test_u1_u2_u3_joint_inventory_apply_reload(tmp_path: Path) -> None:
    """Joint U1-U3: real Inspect/Compare -> Upgrade plan/apply -> HostAdapter reload."""
    root, _workspace, role_dirs = _prepare_snapshot(tmp_path)
    worker_dir = role_dirs["worker"]
    docs_before = snapshot(worker_dir / "docs")
    report, compare_report = _inspect_and_compare(root)
    again = Inspect(
        "machine-a",
        "meta-flow",
        "role:worker",
        "auto",
        snapshot_root=root,
        now=NOW,
        probe={
            "inventory_command": False,
            "running_version": "1.3.8",
            "executable": "bin/mf",
            "loaded_from": "bin/mf",
            "capabilities": {"session_start_hook": True, "skills": True},
        },
    )
    sanitized_json = json.dumps(export_sanitized(report), ensure_ascii=False)
    assert str(tmp_path) not in sanitized_json
    assert sanitized_json
    compare_again = Compare([again], candidate_manifest(TARGET_VERSION), support_matrix(), now=NOW)
    assert [c.conclusion for c in compare_again.conclusions] == [
        c.conclusion for c in compare_report.conclusions
    ]
    binding = _binding("meta-flow", "worker", worker_dir)
    dir_id = next(iter(binding))
    store = StateStore("meta-flow", tmp_path / "joint.sqlite")
    service = _make_service(tmp_path, store_adapter=store)
    inventory_id = service.register_inventory(report, compare=compare_again, binding=binding)
    plan = service.plan(
        inventory_id, service.registry.target_digest(), actor=make_actor()
    )
    assert plan.directories[dir_id].operations
    applied = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=make_actor())
    assert applied.status == "applied_pending_reload"
    assert applied.write_set_outside == []
    assert snapshot(worker_dir / "docs") == docs_before
    manifest = service.registry.target_manifest(
        TARGET_VERSION, "worker", "both", "meta-flow", "meta-flow"
    )
    for rel, spec in manifest.items():
        assert (worker_dir / rel).read_bytes() == spec.content
    host_binding = _both_host_bindings(worker_dir, session_id="session-joint-reload")
    verified = service.verify_reload(
        applied.run_id,
        "session-joint-reload",
        host_binding,
        actor=make_actor(session_id="session-joint-reload"),
    )
    assert verified.status == "verified", verified.mismatches
    assert verified.authority_granted is True
    assert verified.store_checks[0]["ok"] is True
    assert verified.evidence_digest and verified.evidence_digest.startswith("sha256:")
    store.close()


def test_two_projects_shared_workspace_isolation(tmp_path: Path) -> None:
    """Two projects in one workspace: only the matching project directory may write."""
    root, _workspace, role_dirs = _prepare_snapshot(
        tmp_path,
        roles=("worker", "designer"),
        override_metadata={"designer": {"project_id": "proj-b", "project_type": "production"}},
    )
    manager_dir = role_dirs["manager"]
    worker_dir = role_dirs["worker"]
    designer_dir = role_dirs["designer"]
    report, compare_report = _inspect_and_compare(root, scope="project")
    manager_id = derive_directory_id("meta-flow", ".")
    worker_id = derive_directory_id("meta-flow", "meta-flow")
    designer_id = derive_directory_id("proj-b", "meta-contract")
    binding = {
        manager_id: {"root": str(manager_dir), "project_id": "meta-flow", "role": "manager"},
        worker_id: {"root": str(worker_dir), "project_id": "meta-flow", "role": "worker"},
        designer_id: {
            "root": str(designer_dir),
            "project_id": "proj-b",
            "role": "designer",
        },
    }
    inventory = from_inventory_report(report, compare_report, binding=binding)
    assert inventory.directories[manager_id].binding_ok is True
    assert inventory.directories[worker_id].binding_ok is True
    assert inventory.directories[designer_id].binding_ok is False
    assert inventory.directories[designer_id].root == ""
    assert inventory.directories[designer_id].conclusion == "conflict"

    designer_before = snapshot(designer_dir)
    service = _make_service(tmp_path)
    service.register_inventory(inventory)
    plan = service.plan(
        inventory.inventory_id, service.registry.target_digest(), actor=make_actor()
    )
    assert set(plan.directories) == {manager_id, worker_id}
    assert any(
        item["directory_id"] == designer_id for item in plan.filtered_directories
    )
    applied = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=make_actor())
    assert applied.status == "applied_pending_reload"
    assert set(applied.applied_directories) == {manager_id, worker_id}
    assert snapshot(designer_dir) == designer_before

    # The other project's actor cannot use this report to change its directory.
    actor_b = make_actor(role="designer", project_id="proj-b", project_kind="production")
    plan_b = service.plan(
        inventory.inventory_id,
        service.registry.target_digest(),
        dirs=[designer_id],
        actor=actor_b,
    )
    assert plan_b.directories[designer_id].blockers
    assert not plan_b.directories[designer_id].operations
    assert snapshot(designer_dir) == designer_before

    # Binding two directories to the same physical root fails both closed.
    root2, _ws2, role_dirs2 = _prepare_snapshot(
        tmp_path, root_name="snap-shared", roles=("worker", "designer")
    )
    report2, compare_report2 = _inspect_and_compare(root2, scope="project")
    worker2 = role_dirs2["worker"]
    manager2 = role_dirs2["manager"]
    bind2 = {
        derive_directory_id("meta-flow", "."): {
            "root": str(manager2),
            "project_id": "meta-flow",
            "role": "manager",
        },
        derive_directory_id("meta-flow", "meta-flow"): {
            "root": str(worker2),
            "project_id": "meta-flow",
            "role": "worker",
        },
        derive_directory_id("meta-flow", "meta-contract"): {
            "root": str(worker2),
            "project_id": "meta-flow",
            "role": "designer",
        },
    }
    shared = from_inventory_report(report2, compare_report2, binding=bind2)
    for role in ("worker", "designer"):
        directory_id = derive_directory_id("meta-flow", ROLE_DIRS[role])
        directory = shared.directories[directory_id]
        assert directory.root == ""
        assert directory.binding_ok is False
        assert directory.conclusion == "conflict"
        assert "duplicate_root_binding" in shared.source_provenance["directories"][
            directory_id
        ]["issues"]


def test_interrupt_and_drift_recovery(tmp_path: Path) -> None:
    """U2/U3: interruption recovery, third-value preservation and drift block."""
    root, _workspace, role_dirs = _prepare_snapshot(tmp_path)
    worker_dir = role_dirs["worker"]
    report, compare_report = _inspect_and_compare(root)
    binding = _binding("meta-flow", "worker", worker_dir)
    dir_id = next(iter(binding))
    adapted = from_inventory_report(report, compare_report, binding=binding)
    service = _make_service(tmp_path)
    service.register_inventory(adapted)
    plan = service.plan(
        adapted.inventory_id, service.registry.target_digest(), actor=make_actor()
    )
    ops = plan.directories[dir_id].operations
    # Native skills are creates on 1.3.8. Inject drift after the second
    # replacement with a pre-existing value to restore during recovery.
    index = [i for i, op in enumerate(ops) if (worker_dir / op.path).is_file()][1]
    second_op = ops[index]
    original_second = (worker_dir / second_op.path).read_bytes()
    service.fault_hook = FaultRecorder(crash_after_replace_count=index + 1)
    with pytest.raises(PowerLoss):
        service.apply(plan.plan_id, plan.expected_manifest_digest, actor=make_actor())
    service.fault_hook = None
    third_value = (worker_dir / second_op.path).read_bytes() + b"\nthird value\n"
    (worker_dir / second_op.path).write_bytes(third_value)
    blocked = service.resume("run-0001", actor=make_actor(session_id="session-resume"))
    assert blocked.status == "blocked"
    assert blocked.preserved and blocked.preserved[0]["reason"] == "THIRD_VALUE"
    assert (worker_dir / second_op.path).read_bytes() == third_value
    # Owner restores the original value; resume completes and reload is verified.
    (worker_dir / second_op.path).write_bytes(original_second)
    resumed = service.resume("run-0001", actor=make_actor(session_id="session-resume-2"))
    assert resumed.status == "resumed_pending_reload"
    verified = service.verify_reload(
        "run-0001",
        "session-reload-1",
        _both_host_bindings(worker_dir, session_id="session-reload-1"),
        actor=make_actor(session_id="session-reload-1"),
    )
    assert verified.status == "verified", verified.mismatches
    assert verified.authority_granted is True

    # Drift after reload blocks a fresh session; restoring the target unblocks it.
    drifted_path = worker_dir / ".claude/agents/worker.md"
    drifted_path.write_text(
        drifted_path.read_text(encoding="utf-8") + "drift\n", encoding="utf-8"
    )
    drift = service.verify_reload(
        "run-0001",
        "session-reload-drift",
        _both_host_bindings(worker_dir, session_id="session-reload-drift"),
        actor=make_actor(session_id="session-reload-drift"),
    )
    assert drift.status == "blocked" and drift.authority_granted is False
    assert any(m["code"] == "DIGEST_DRIFT" for m in drift.mismatches)
    target = service.registry.target_manifest(
        TARGET_VERSION, "worker", "both", "meta-flow", "meta-flow"
    )[".claude/agents/worker.md"]
    drifted_path.write_bytes(target.content)
    recovered = service.verify_reload(
        "run-0001",
        "session-reload-retry",
        _both_host_bindings(worker_dir, session_id="session-reload-retry"),
        actor=make_actor(session_id="session-reload-retry"),
    )
    assert recovered.status == "verified", recovered.mismatches
    assert recovered.authority_granted is True

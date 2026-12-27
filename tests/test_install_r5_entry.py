"""R5-P3-T025 entry tests: real install/upgrade/load, CLI wiring and N1–N3.

Security card R5-P3-T025 negative-matrix nodes:
* N1 ``test_rules``  – four roles/two hosts missing rules, truncation, old copy
* N2 ``test_upgrade`` – legacy 1.3.8 upgrade custom protection/drift/interrupt
* N3 ``test_load``   – wrong project/role, permission drift, missing evidence

All operations use isolated temporary HOME/META_FLOW_HOME and temporary
projects; no real installation, network, Git commit/push or external action.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_upgrade_r5_support import write_file

from meta_flow import cli, cli_r5, codex, install, install_r5, roles, templates
from meta_flow.global_store import bootstrap
from meta_flow.host_adapter import (
    CURRENT_RULE_VERSION,
    ROLE_RULE_IDS,
    ROLE_RULES,
    bind_installed,
    load_session_from_anchor,
    probe_installed,
    read_install_snapshot,
    render_install_artifact,
    validate_install_artifacts,
)
from meta_flow.install import (
    InstallError,
    install_designer,
    install_root,
    install_worker,
    load_install_manifest,
    upgrade_project,
)
from meta_flow.inventory.fixtures import template_digest
from meta_flow.upgrade_r5 import builtin_registry

FOUR_ROLES = ("manager", "designer", "worker", "maintainer")
TWO_HOSTS = ("claude-code", "codex")
PROJECT_KINDS = ("meta-flow", "production")


# ---------------------------------------------------------------------------
# Isolation / fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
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
    return tmp_path


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    return path


def _seed_workspace(root: Path, project_id: str, project_kind: str) -> dict[str, Path]:
    root.mkdir(parents=True, exist_ok=True)
    contract = root / "meta-contract"
    worker = root / "meta-flow"
    maintainer = root / ".meta-flow" / "maintainer"
    (contract / "workspace").mkdir(parents=True, exist_ok=True)
    (contract / ".meta-flow").mkdir(parents=True, exist_ok=True)
    (root / ".meta-flow").mkdir(parents=True, exist_ok=True)
    _write_yaml(
        root / ".meta-flow" / "workspace.yaml",
        {
            "schema": 1,
            "project_id": project_id,
            "project_kind": project_kind,
            "contract_dir": "meta-contract",
            "subprojects": [
                {
                    "id": "meta-flow",
                    "path": "meta-flow",
                    "delivery": "meta-flow",
                    "agent": "worker",
                }
            ],
        },
    )
    _write_yaml(
        contract / "workspace" / "mf.workspace.yaml",
        {
            "project": {
                "id": project_id,
                "name": f"{project_id} test",
                "kind": project_kind,
            },
            "subprojects": [
                {
                    "id": "meta-flow",
                    "path": "meta-flow",
                    "delivery": "meta-flow",
                    "agent": "worker",
                }
            ],
        },
    )
    _write_yaml(
        contract / ".meta-flow" / "role.yaml",
        {"role": "manager", "project_id": project_id, "project_kind": project_kind},
    )
    write_file(contract / "workspace" / "CLAUDE.md", "# Contract workspace\n")
    return {
        "root": root,
        "contract": contract,
        "worker": worker,
        "maintainer": maintainer,
    }


def _install_layout(
    tmp_path: Path,
    project_id: str,
    project_kind: str,
    *,
    configure_codex: bool = True,
) -> dict[str, Any]:
    paths = _seed_workspace(tmp_path / f"ws-{project_id}-{project_kind}", project_id, project_kind)
    root, contract, worker, maintainer = (
        paths["root"],
        paths["contract"],
        paths["worker"],
        paths["maintainer"],
    )
    results = {
        "manager": install_root(root),
        "designer": install_designer(contract, workspace_root=root),
        "worker": install_worker(
            worker, "meta-flow", workspace_root=root, contract_dir=contract
        ),
        "maintainer": install_root(
            maintainer,
            agent="maintainer",
            workspace_root=root,
            contract_dir=contract,
        ),
    }
    if configure_codex:
        for path in (root, contract, worker, maintainer):
            codex.configure(path)
    return {
        **paths,
        "results": results,
        "targets": {
            "manager": root,
            "designer": contract,
            "worker": worker,
            "maintainer": maintainer,
        },
        "project_id": project_id,
        "project_kind": project_kind,
    }


def _anchor(
    root: Path,
    session_id: str,
    *,
    role: str,
    host: str,
    project_id: str,
    active: bool = True,
    hashed: bool = True,
    source: str = "session-start",
) -> Path:
    """Place a session-start anchor in the trusted workspace store (real path)."""
    workspace = roles.workspace_root_for(root) or root
    now = datetime.now(UTC).isoformat()
    lines = [
        "schema: 3",
        f"role: {role}",
        f"host: {host}",
        f"project_id: {project_id}",
        f"session_id: {session_id}",
        f"source: {source}",
        f"root: {root}",
        f"cwd: {root}",
        f"workspace_root: {workspace}",
        f"active: {'true' if active else 'false'}",
        f"updated_at: {now}",
    ]
    name = (
        hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32] + ".yaml"
        if hashed
        else f"{session_id}.yaml"
    )
    path = workspace / ".meta-flow" / "session-roles" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _tools_for(host: str) -> dict[str, str]:
    prefix = "" if host == "claude-code" else "codex exec "
    return {
        "identity": f"{prefix}mf role --json",
        "claim": f"{prefix}mf task start",
        "verify": f"{prefix}mf task show --packet",
        "receipt": f"{prefix}mf task prompt",
        "handoff": f"{prefix}mf task submit --handoff",
    }


def _capabilities(host: str) -> dict[str, dict[str, Any]]:
    return {
        capability: {
            "tool": tool,
            "safe_equivalent": True,
            "semantics": capability,
        }
        for capability, tool in _tools_for(host).items()
    }


def _host_semantics() -> dict[str, dict[str, dict[str, Any]]]:
    return {host: _capabilities(host) for host in TWO_HOSTS}


def _host_evidence() -> dict[str, dict[str, str]]:
    return {
        "claude-code": {
            "settings_selection": ".claude/settings.json -> agent",
            "tool_events": "Claude Code tool events (isolated fixture)",
        },
        "codex": {
            "project_entry": "AGENTS.md project entry",
            "thread_events": "Codex thread events (isolated fixture)",
        },
    }


def _behavior() -> dict[str, Any]:
    return {
        "observed": True,
        "basis": "isolated_fixture",
        "events": [
            {
                "requirement": "isolated-authorized-read",
                "observed": "allow",
                "description": "读取获准材料",
            }
        ],
    }


def _probe_fixture_payload() -> dict[str, Any]:
    return {
        "behavior": _behavior(),
        "capabilities": _capabilities("claude-code"),
        "host_semantics": _host_semantics(),
        "host_evidence": _host_evidence(),
    }


# ---------------------------------------------------------------------------
# N1: real install/configure-codex rules, truncation, old copy (test_rules)
# ---------------------------------------------------------------------------


def test_rules(isolated_env: Path) -> None:
    for project_kind in PROJECT_KINDS:
        project_id = "meta-flow" if project_kind == "meta-flow" else "demo"
        layout = _install_layout(isolated_env, project_id, project_kind)
        targets = layout["targets"]
        for role in FOUR_ROLES:
            target = targets[role]
            # Fresh canonical install + configure-codex: both hosts exactly
            # match the single HostAdapter artifact bytes for host="both".
            artifact = render_install_artifact(
                CURRENT_RULE_VERSION, role, "both", project_kind, project_id
            )
            assert artifact.ok, artifact.deny
            validation = validate_install_artifacts(artifact, target)
            assert validation.ok, (role, project_kind, validation.findings)
            assert validation.rules_complete is True
            entry_paths = {
                "claude-code": f".claude/agents/{role}.md",
                "codex": "AGENTS.md",
            }
            for host, entry_rel in entry_paths.items():
                text = (target / entry_rel).read_text(encoding="utf-8")
                for rule_id in ROLE_RULE_IDS[role]:
                    assert ROLE_RULES[role][rule_id] in text, (
                        role,
                        host,
                        rule_id,
                    )
                # BUG-0044: Codex must not be a short prompt without role rules.
                assert "Meta Flow · " + role in text
                snapshot = read_install_snapshot(
                    target,
                    role=role,
                    host=host,
                    project_id=project_id,
                    project_kind=project_kind,
                )
                assert snapshot.ok, (role, host, snapshot.findings)
                assert snapshot.rule_version == CURRENT_RULE_VERSION
                rules = {
                    rule_id
                    for entry in snapshot.entries
                    for rule_id in entry.get("rules", {})
                }
                assert set(ROLE_RULE_IDS[role]).issubset(rules)
                # Positive Bind + Probe from actual disk bytes (isolated level).
                session_id = f"sess-{project_kind}-{role}-{host}"
                _anchor(
                    target,
                    session_id,
                    role=role,
                    host=host,
                    project_id=project_id,
                )
                session = load_session_from_anchor(
                    target,
                    session_id,
                    role=role,
                    host=host,
                    project_id=project_id,
                )
                assert session is not None
                binding = bind_installed(
                    target, role=role, host=host, session=session
                )
                assert binding.ok, (role, host, binding.deny)
                probe_result = probe_installed(
                    target,
                    role=role,
                    host=host,
                    binding=binding,
                    project_kind=project_kind,
                    project_id=project_id,
                    behavior=_behavior(),
                    capabilities=_capabilities(host),
                    host_semantics=_host_semantics(),
                    host_evidence=_host_evidence(),
                    evidence_level="isolated",
                )
                assert probe_result.ok, (role, host, probe_result.findings)
                assert probe_result.real_host_verified is False
                assert probe_result.evidence_level == "isolated"

        # -- N1 negative: missing rule / truncation / old copy / single-end --
        # Use the worker target of this project kind.
        worker = targets["worker"]
        artifact_worker = render_install_artifact(
            CURRENT_RULE_VERSION, "worker", "both", project_kind, project_id
        )
        role_file = worker / ".claude/agents/worker.md"
        original_role = role_file.read_text(encoding="utf-8")
        last_rule = ROLE_RULES["worker"][ROLE_RULE_IDS["worker"][-1]]

        # 1) Missing rule paragraph in the Claude role entry.
        role_file.write_text(
            original_role.replace(last_rule, "职责缺失的旧规则"), encoding="utf-8"
        )
        missing = validate_install_artifacts(artifact_worker, worker)
        assert missing.ok is False
        assert any(item["code"] == "RULE_MISSING" for item in missing.findings)
        _anchor(
            worker,
            f"neg-{project_kind}-missing",
            role="worker",
            host="claude-code",
            project_id=project_id,
        )
        session = load_session_from_anchor(
            worker,
            f"neg-{project_kind}-missing",
            role="worker",
            host="claude-code",
            project_id=project_id,
        )
        denied = bind_installed(
            worker, role="worker", host="claude-code", session=session
        )
        assert denied.ok is False and denied.deny is not None
        assert denied.deny.reason in {"RULES_INCOMPLETE", "INSTRUCTION_CONFLICT"}
        role_file.write_text(original_role, encoding="utf-8")

        # 2) Truncated Codex entry (dropped end marker + last paragraph).
        agents = worker / "AGENTS.md"
        original_agents = agents.read_text(encoding="utf-8")
        agents.write_text(original_agents.replace(last_rule, last_rule[:20]), encoding="utf-8")
        trunc = validate_install_artifacts(artifact_worker, worker)
        assert trunc.ok is False
        codes = {item["code"] for item in trunc.findings}
        assert "RULE_MISSING" in codes or "ENTRY_TRUNCATED" in codes
        _anchor(
            worker,
            f"neg-{project_kind}-trunc",
            role="worker",
            host="codex",
            project_id=project_id,
        )
        codex_session = load_session_from_anchor(
            worker,
            f"neg-{project_kind}-trunc",
            role="worker",
            host="codex",
            project_id=project_id,
        )
        trunc_bind = bind_installed(
            worker, role="worker", host="codex", session=codex_session
        )
        assert trunc_bind.ok is False and trunc_bind.deny is not None
        assert trunc_bind.deny.reason in {"RULES_INCOMPLETE", "ENTRY_TRUNCATED"}
        agents.write_text(original_agents, encoding="utf-8")

        # 3) Old 1.3.8 copy written over the real entry -> old rule version deny.
        registry = builtin_registry()
        old_manifest = registry.target_manifest(
            "1.3.8", "worker", "claude-code", project_kind, project_id
        )
        role_file.write_bytes(old_manifest[".claude/agents/worker.md"].content)
        old_validation = validate_install_artifacts(artifact_worker, worker)
        assert old_validation.ok is False
        old_bind = bind_installed(
            worker, role="worker", host="claude-code", session=session
        )
        assert old_bind.ok is False and old_bind.deny is not None
        assert old_bind.deny.reason in {"OLD_RULE_VERSION", "RULES_INCOMPLETE"}
        role_file.write_text(original_role, encoding="utf-8")

        # 4) Host mismatch: Claude role bytes copied over AGENTS.md.
        agents.write_bytes(role_file.read_bytes())
        mismatch = validate_install_artifacts(artifact_worker, worker)
        assert mismatch.ok is False
        assert any(
            item["code"] in {"ENTRY_HOST_MISMATCH", "DIGEST_DRIFT", "RULE_MISSING"}
            for item in mismatch.findings
        )
        mismatch_bind = bind_installed(
            worker, role="worker", host="codex", session=codex_session
        )
        assert mismatch_bind.ok is False
        agents.write_text(original_agents, encoding="utf-8")

        # 5) Single-end missing (codex entry removed) -> snapshot/Bind deny.
        agents.unlink()
        snap = read_install_snapshot(
            worker,
            role="worker",
            host="codex",
            project_id=project_id,
            project_kind=project_kind,
        )
        assert snap.ok is False
        assert any(item["code"] == "REQUIRED_ENTRY_MISSING" for item in snap.findings)
        agents.write_text(original_agents, encoding="utf-8")


# ---------------------------------------------------------------------------
# N2: legacy 1.3.8 upgrade, customisation, drift, interruption (test_upgrade)
# ---------------------------------------------------------------------------


def _install_138_baseline(
    root: Path,
    *,
    role: str,
    project_kind: str,
    project_id: str,
    host: str = "both",
) -> dict[str, Any]:
    registry = builtin_registry()
    manifest = registry.target_manifest(
        "1.3.8", role, host, project_kind, project_id
    )
    for rel_path, spec in manifest.items():
        write_file(root / rel_path, spec.content, spec.mode)
    return manifest


def test_upgrade(isolated_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for project_kind in PROJECT_KINDS:
        project_id = "meta-flow" if project_kind == "meta-flow" else "demo"
        paths = _seed_workspace(
            isolated_env / f"up-{project_kind}", project_id, project_kind
        )
        root, contract, worker, maintainer = (
            paths["root"],
            paths["contract"],
            paths["worker"],
            paths["maintainer"],
        )
        role_dirs = {
            "manager": root,
            "designer": contract,
            "worker": worker,
            "maintainer": maintainer,
        }
        for role in FOUR_ROLES:
            target = role_dirs[role]
            _install_138_baseline(
                target,
                role=role,
                project_kind=project_kind,
                project_id=project_id,
            )
            # Pre-existing customisation artifacts must survive the upgrade.
            write_file(target / ".claude/agents" / f"{role}.md.new", "existing new\n")
            write_file(target / ".claude/agents" / f"{role}.md.bak", "existing bak\n")
            before = {
                path.relative_to(target).as_posix(): path.read_bytes()
                for path in target.rglob("*")
                if path.is_file()
            }
            # Two dry-runs must not write anything and stay identical.
            first = upgrade_project(target, dry_run=True)
            second = upgrade_project(target, dry_run=True)
            after = {
                path.relative_to(target).as_posix(): path.read_bytes()
                for path in target.rglob("*")
                if path.is_file()
            }
            assert after == before
            assert first["plan"]["mutations"] >= 1
            assert first["plan"] == second["plan"]
            # Actual upgrade writes the canonical HostAdapter artifact bytes.
            result = upgrade_project(target)
            assert result["dry_run"] is False
            artifact = render_install_artifact(
                CURRENT_RULE_VERSION, role, "both", project_kind, project_id
            )
            assert artifact.ok
            validation = validate_install_artifacts(artifact, target)
            assert validation.ok, (role, project_kind, validation.findings)
            for rule_id in ROLE_RULE_IDS[role]:
                expected = ROLE_RULES[role][rule_id]
                assert expected in (
                    target / (f".claude/agents/{role}.md")
                ).read_text(encoding="utf-8")
                assert expected in (target / "AGENTS.md").read_text(encoding="utf-8")
            assert (target / ".claude/agents" / f"{role}.md.new").read_text(
                encoding="utf-8"
            ) == "existing new\n"
            assert (target / ".claude/agents" / f"{role}.md.bak").read_text(
                encoding="utf-8"
            ) == "existing bak\n"
            # Converged: two further dry-runs are idempotent (mutations == 0).
            converged_a = upgrade_project(target, dry_run=True)
            converged_b = upgrade_project(target, dry_run=True)
            assert converged_a["plan"]["mutations"] == 0, (
                role,
                converged_a["plan"]["conflicts"],
                converged_a["plan"]["agents"],
                converged_a["plan"]["settings"],
                converged_a["plan"].get("claude"),
            )
            assert converged_a["plan"] == converged_b["plan"]

    # -- Customisation preservation on upgrade (force) --
    paths = _seed_workspace(
        isolated_env / "up-custom", "meta-flow", "meta-flow"
    )
    root, worker = paths["root"], paths["worker"]
    _install_138_baseline(
        worker, role="worker", project_kind="meta-flow", project_id="meta-flow"
    )
    agents_path = worker / "AGENTS.md"
    agents_text = agents_path.read_text(encoding="utf-8")
    custom_marker = "我的自定义用户说明"
    assert "<!-- mf:user:start id=custom -->" in agents_text
    agents_path.write_text(
        agents_text.replace(
            "（升级保留此区域内容）", custom_marker
        ),
        encoding="utf-8",
    )
    # Custom worker settings keys and worktree bgIsolation must be preserved.
    settings_path = worker / ".claude/settings.json"
    settings_payload = json.loads(settings_path.read_text(encoding="utf-8"))
    settings_payload.setdefault("worktree", {})["bgIsolation"] = "host-default"
    settings_payload["worktree"]["customKey"] = "keep"
    settings_payload["theme"] = "dark"
    settings_path.write_text(
        json.dumps(settings_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    # A user-section edit is supported. Exercise a real managed edit separately.
    customized = agents_path.read_text(encoding="utf-8")
    managed_edit = customized.replace("<!-- mf:user:start", "managed drift\n<!-- mf:user:start", 1)
    agents_path.write_text(managed_edit, encoding="utf-8")
    with pytest.raises(InstallError):
        upgrade_project(worker)
    assert agents_path.read_text(encoding="utf-8") == managed_edit
    agents_path.write_text(customized, encoding="utf-8")
    result = upgrade_project(worker)
    assert not result["plan"]["conflicts"]
    merged_agents = agents_path.read_text(encoding="utf-8")
    assert custom_marker in merged_agents
    assert ROLE_RULES["worker"]["W4"] in merged_agents
    merged_settings = json.loads(settings_path.read_text(encoding="utf-8"))
    assert merged_settings["agent"] == "worker"
    assert merged_settings["version"] == CURRENT_RULE_VERSION
    assert merged_settings["theme"] == "dark"
    assert merged_settings["worktree"]["bgIsolation"] == "host-default"
    assert merged_settings["worktree"]["customKey"] == "keep"

    # -- Real legacy 1.3.8 install.yaml schema 1 marker (recorded digests) --
    legacy_root = _seed_workspace(
        isolated_env / "up-legacy-schema1", "demo", "production"
    )["root"]
    _install_legacy_manual(legacy_root, role="manager", project_id="demo", project_kind="production")
    legacy_result = upgrade_project(legacy_root)
    assert legacy_result["role"] == "manager"
    manifest = load_install_manifest(legacy_root)
    assert manifest.get("r5_canonical") is True
    assert (legacy_root / ".meta-flow/install-state.yaml").is_file()
    # Canonical install.yaml schema 3 is readable by HostAdapter disk reader.
    snap = read_install_snapshot(
        legacy_root,
        role="manager",
        host="claude-code",
        project_id="demo",
        project_kind="production",
    )
    assert snap.ok, snap.findings
    assert snap.metadata.get("schema") == "3"
    assert snap.metadata.get("rule_version") == CURRENT_RULE_VERSION

    # Unknown legacy metadata must not be silently overwritten.
    unknown = _seed_workspace(
        isolated_env / "up-unknown", "demo", "production"
    )["root"]
    _install_138_baseline(
        unknown, role="manager", project_kind="production", project_id="demo"
    )
    (unknown / ".meta-flow/install.yaml").write_text(
        "role: manager\nschema: 99\nproject_id: demo\n", encoding="utf-8"
    )
    before_unknown = (unknown / ".meta-flow/install.yaml").read_bytes()
    with pytest.raises(InstallError):
        upgrade_project(unknown)
    assert (unknown / ".meta-flow/install.yaml").read_bytes() == before_unknown

    # -- Interruption: fail during the second file write, then retry --
    interrupted = _seed_workspace(
        isolated_env / "up-interrupt", "meta-flow", "meta-flow"
    )
    interrupt_target = interrupted["worker"]
    _install_138_baseline(
        interrupt_target,
        role="worker",
        project_kind="meta-flow",
        project_id="meta-flow",
    )
    original_write = install_r5._write_bytes_atomic
    calls = {"count": 0}

    def flaky_write(path: Path, data: bytes, mode: int = 0o644) -> None:
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("simulated interruption")
        original_write(path, data, mode)

    monkeypatch.setattr(install_r5, "_write_bytes_atomic", flaky_write)
    with pytest.raises(InstallError):
        upgrade_project(interrupt_target, force=True)
    monkeypatch.setattr(install_r5, "_write_bytes_atomic", original_write)
    # Managed files are still readable after interruption; retry completes.
    assert (interrupt_target / ".claude/settings.json").is_file()
    retry = upgrade_project(interrupt_target, force=True)
    assert retry["dry_run"] is False

    # -- Drift after planning is rejected by Apply (real CLI Plan/Apply) --
    drift_snapshot, drift_workspace, drift_now = _prepare_inventory_snapshot(
        isolated_env / "up-drift-snap", project_id="meta-flow", project_kind="meta-flow",
        roles=("worker",),
    )
    state_dir = isolated_env / "up-drift-state"
    plan_payload = _run_cli_json(
        [
            "upgrade-r5",
            "plan",
            "--snapshot-root",
            str(drift_snapshot),
            "--project-root",
            str(drift_workspace),
            "--state-dir",
            str(state_dir),
            "--scope",
            "role:worker",
            "--machine-alias",
            "machine-a",
            "--project-id",
            "meta-flow",
            "--project-kind",
            "meta-flow",
            "--now",
            drift_now,
            "--target-version",
            CURRENT_RULE_VERSION,
        ]
    )
    assert plan_payload["ok"] is True
    assert plan_payload["directories"]
    assert not state_dir.exists()
    plan_file = isolated_env / "up-drift-plan.json"
    plan_file.write_text(json.dumps(plan_payload), encoding="utf-8")
    worker_dir = Path(plan_payload["directories"][next(iter(plan_payload["directories"]))]["root"])
    target_file = worker_dir / "CLAUDE.md"
    target_file.write_text(
        target_file.read_text(encoding="utf-8") + "\ndrift\n", encoding="utf-8"
    )
    apply_code, apply_out, apply_err = _run_cli_raw(
        [
            "upgrade-r5",
            "apply",
            "--plan",
            str(plan_file),
            "--state-dir",
            str(state_dir),
            "--actor-role",
            "maintainer",
            "--actor-project-id",
            "meta-flow",
            "--actor-project-kind",
            "meta-flow",
            "--session-id",
            "sess-apply-drift",
        ]
    )
    apply_payload = json.loads(apply_out) if apply_out.strip() else {}
    codes = {item.get("code") for item in apply_payload.get("rejected_directories", [])}
    # Drift after planning must not be silently overwritten.
    assert apply_payload.get("status") != "applied_pending_reload", (
        apply_code,
        apply_out,
        apply_err,
    )
    assert "DIGEST_DRIFT" in codes or apply_payload.get("status") in {
        "blocked",
        "partial",
        "stale",
    }
    assert "drift" in target_file.read_text(encoding="utf-8")


def _install_legacy_manual(
    target: Path, *, role: str, project_id: str, project_kind: str
) -> None:
    """Write a schema 1 legacy installation (recorded digests, old templates)."""
    scope = "project-root" if role == "manager" else "subproject"
    agent_template = getattr(templates, f"AGENT_{role.upper()}")
    claude_body = {
        "manager": templates.MANAGER_CLAUDE,
        "designer": templates.DESIGNER_CLAUDE,
        "worker": templates.WORKER_CLAUDE,
        "maintainer": templates.MAINTAINER_CLAUDE,
    }[role]
    write_file(target / f".claude/agents/{role}.md", agent_template)
    write_file(
        target / "CLAUDE.md",
        install._managed_block(role, claude_body),
    )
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
    write_file(
        target / ".claude/settings.json",
        json.dumps(settings, ensure_ascii=False, indent=2) + "\n",
    )
    files = [
        {
            "path": f".claude/agents/{role}.md",
            "digest": install._digest_file(target / f".claude/agents/{role}.md"),
        },
        {
            "path": "CLAUDE.md",
            "digest": install._digest_file(target / "CLAUDE.md"),
        },
    ]
    manifest = {
        "schema": 1,
        "role": role,
        "project_id": project_id,
        "project_kind": project_kind,
        "install_scope": scope,
        "project_dir": str(target),
        "workspace_root": str(target) if role == "manager" else str(target.parent.parent),
        "contract_dir": None,
        "agents": [role],
        "tool_version": "1.3.8",
        "template_version": "1.3.8",
        "files": files,
        "claude": {"path": "CLAUDE.md", "managed_role": role},
        "settings": {
            "path": ".claude/settings.json",
            "agent": role,
            "agent_before": None,
            "created": True,
        },
        "readme": {"path": "README.md", "created": False},
    }
    _write_yaml(target / ".meta-flow/install.yaml", manifest)
    if role == "manager":
        _write_yaml(
            target / ".meta-flow/workspace.yaml",
            {
                "schema": 1,
                "project_id": project_id,
                "project_kind": project_kind,
                "contract_dir": "meta-contract",
                "subprojects": [],
            },
        )


# ---------------------------------------------------------------------------
# N3: HostAdapter load/read-back, wrong project/role, drift, missing evidence
# ---------------------------------------------------------------------------


def test_load(
    isolated_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    layout = _install_layout(isolated_env, "meta-flow", "meta-flow")
    targets = layout["targets"]
    project_id = layout["project_id"]
    project_kind = layout["project_kind"]
    worker = targets["worker"]

    # Positive: actual disk readback + Bind + isolated Probe for both hosts.
    for host in TWO_HOSTS:
        session_id = f"load-ok-{host}"
        _anchor(worker, session_id, role="worker", host=host, project_id=project_id)
        session = load_session_from_anchor(
            worker, session_id, role="worker", host=host, project_id=project_id
        )
        assert session is not None
        binding = bind_installed(worker, role="worker", host=host, session=session)
        assert binding.ok, binding.deny
        assert binding.actual_load["basis"] == "installed_disk_read"
        probe_result = probe_installed(
            worker,
            role="worker",
            host=host,
            binding=binding,
            project_kind=project_kind,
            project_id=project_id,
            behavior=_behavior(),
            capabilities=_capabilities(host),
            host_semantics=_host_semantics(),
            host_evidence=_host_evidence(),
            evidence_level="isolated",
        )
        assert probe_result.ok
        assert probe_result.real_host_verified is False
        assert probe_result.evidence_level == "isolated"

    # -- Wrong project binding -> snapshot + Bind deny --
    wrong_project_snapshot = read_install_snapshot(
        worker,
        role="worker",
        host="claude-code",
        project_id="proj-b",
        project_kind=project_kind,
    )
    assert wrong_project_snapshot.ok is False
    assert any(
        item["code"] == "INSTALL_IDENTITY_MISMATCH"
        for item in wrong_project_snapshot.findings
    )
    _anchor(
        worker,
        "load-proj-b",
        role="worker",
        host="claude-code",
        project_id="proj-b",
    )
    wrong_session = load_session_from_anchor(
        worker, "load-proj-b", role="worker", host="claude-code", project_id="proj-b"
    )
    wrong_project_bind = bind_installed(
        worker,
        role="worker",
        host="claude-code",
        session=wrong_session,
        project={
            "id": project_id,
            "kind": project_kind,
            "bindings": {"worker": "."},
            "allowed_paths": ["**"],
            "operations": ["read", "edit", "test"],
            "task_scope": {"allowed_paths": ["**"], "operations": ["read", "edit", "test"]},
        },
    )
    assert wrong_project_bind.ok is False
    assert wrong_project_bind.deny is not None
    assert wrong_project_bind.deny.reason in {
        "INSTALL_IDENTITY_MISMATCH",
        "PROJECT_MISMATCH",
    }

    # -- Wrong role selection in settings.json -> deny ROLE_MISMATCH --
    settings_path = worker / ".claude/settings.json"
    original_settings = settings_path.read_bytes()
    data = json.loads(original_settings.decode("utf-8"))
    data["agent"] = "manager"
    settings_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    role_valid = validate_install_artifacts(
        render_install_artifact(
            CURRENT_RULE_VERSION, "worker", "both", project_kind, project_id
        ),
        worker,
    )
    assert role_valid.ok is False
    assert any(item["code"] == "SETTINGS_ROLE_MISMATCH" for item in role_valid.findings)
    role_bind = bind_installed(
        worker,
        role="worker",
        host="claude-code",
        session=load_session_from_anchor(
            worker,
            "load-ok-claude-code",
            role="worker",
            host="claude-code",
            project_id=project_id,
        ),
    )
    assert role_bind.ok is False and role_bind.deny is not None
    assert role_bind.deny.reason in {"ROLE_MISMATCH", "RULES_INCOMPLETE"}
    settings_path.write_bytes(original_settings)

    # -- Permission widening in settings/hooks -> deny and invalid --
    widened = json.loads(original_settings.decode("utf-8"))
    widened["permissions"] = {"allow": ["Bash"]}
    settings_path.write_text(
        json.dumps(widened, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    widening_validation = validate_install_artifacts(
        render_install_artifact(
            CURRENT_RULE_VERSION, "worker", "both", project_kind, project_id
        ),
        worker,
    )
    assert widening_validation.ok is False
    assert any(
        item["code"] == "PERMISSION_WIDENING" for item in widening_validation.findings
    )
    widened_bind = bind_installed(
        worker,
        role="worker",
        host="claude-code",
        session=load_session_from_anchor(
            worker,
            "load-ok-claude-code",
            role="worker",
            host="claude-code",
            project_id=project_id,
        ),
    )
    assert widened_bind.ok is False and widened_bind.deny is not None
    assert widened_bind.deny.reason in {"BINDING_WIDENS_SCOPE", "PARENT_WIDENS_SCOPE"}
    settings_path.write_bytes(original_settings)

    # -- Missing/inactive anchor or missing evidence -> fail closed --
    no_session = bind_installed(worker, role="worker", host="claude-code", session=None)
    assert no_session.ok is False and no_session.deny is not None
    assert no_session.deny.reason == "SESSION_ANCHOR_MISSING"
    _anchor(
        worker,
        "load-inactive",
        role="worker",
        host="claude-code",
        project_id=project_id,
        active=False,
    )
    inactive_session = load_session_from_anchor(
        worker, "load-inactive", role="worker", host="claude-code", project_id=project_id
    )
    inactive_bind = bind_installed(
        worker, role="worker", host="claude-code", session=inactive_session
    )
    assert inactive_bind.ok is False
    # Probe requires explicit fixture declarations; evidence alone must deny.
    ok_binding = bind_installed(
        worker,
        role="worker",
        host="claude-code",
        session=load_session_from_anchor(
            worker,
            "load-ok-claude-code",
            role="worker",
            host="claude-code",
            project_id=project_id,
        ),
    )
    assert ok_binding.ok
    unproven_probe = probe_installed(
        worker, role="worker", host="claude-code", binding=ok_binding
    )
    assert unproven_probe.ok is False

    # -- Symlinked entry file -> readback denies, never follows link --
    agents = worker / "AGENTS.md"
    original_agents = agents.read_bytes()
    outside = isolated_env / "outside-agents.md"
    outside.write_bytes(original_agents)
    agents.unlink()
    agents.symlink_to(outside)
    link_snapshot = read_install_snapshot(
        worker,
        role="worker",
        host="codex",
        project_id=project_id,
        project_kind=project_kind,
    )
    assert link_snapshot.ok is False
    assert any(item["code"] == "ENTRY_SYMLINK" for item in link_snapshot.findings)
    assert bind_installed(worker, role="worker", host="codex", session=None).ok is False
    agents.unlink()
    agents.write_bytes(original_agents)

    # -- Real CLI host diagnostics (status/bind/probe) --
    capsys.readouterr()
    rc = cli.main(
        [
            "host",
            "status",
            "--project-dir",
            str(worker),
            "--role",
            "worker",
            "--host",
            "claude-code",
            "--json",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert json.loads(out)["ok"] is True
    rc = cli.main(
        [
            "host",
            "bind",
            "--project-dir",
            str(worker),
            "--role",
            "worker",
            "--host",
            "claude-code",
            "--session",
            "load-ok-claude-code",
            "--json",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert json.loads(out)["ok"] is True
    fixture_file = isolated_env / "probe-fixture.json"
    fixture_file.write_text(
        json.dumps(_probe_fixture_payload(), ensure_ascii=False), encoding="utf-8"
    )
    rc = cli.main(
        [
            "host",
            "probe",
            "--project-dir",
            str(worker),
            "--role",
            "worker",
            "--host",
            "claude-code",
            "--session",
            "load-ok-claude-code",
            "--fixture",
            str(fixture_file),
            "--json",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0, out
    assert json.loads(out)["ok"] is True
    rc = cli.main(
        [
            "host",
            "bind",
            "--project-dir",
            str(worker),
            "--role",
            "worker",
            "--host",
            "claude-code",
            "--session",
            "load-inactive",
            "--json",
        ]
    )
    capsys.readouterr()
    assert rc == 3

    # BUG-0062 / T039: a role-subdirectory anchor record is rejected for a
    # role bound to a trusted workspace; only the workspace store counts.
    workspace_root = roles.workspace_root_for(worker)
    assert workspace_root is not None and workspace_root != worker
    legacy_sid = "legacy-role-subdir-record"
    legacy_path = (
        worker
        / ".meta-flow"
        / "session-roles"
        / (hashlib.sha256(legacy_sid.encode("utf-8")).hexdigest()[:32] + ".yaml")
    )
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text(
        "\n".join(
            [
                "schema: 3",
                "role: worker",
                "host: claude-code",
                f"project_id: {project_id}",
                f"session_id: {legacy_sid}",
                "source: session-start",
                f"root: {worker}",
                f"cwd: {worker}",
                f"workspace_root: {workspace_root}",
                "active: true",
                f"updated_at: {datetime.now(UTC).isoformat()}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert legacy_path.is_file()
    assert (
        load_session_from_anchor(
            worker,
            legacy_sid,
            role="worker",
            host="claude-code",
            project_id=project_id,
        )
        is None
    )
    legacy_rc, legacy_out, legacy_err = _run_cli_raw(
        [
            "host",
            "bind",
            "--project-dir",
            str(worker),
            "--role",
            "worker",
            "--host",
            "claude-code",
            "--session",
            legacy_sid,
            "--json",
        ]
    )
    assert legacy_rc != 0
    assert "ANCHOR_INVALID" in legacy_out + legacy_err


# ---------------------------------------------------------------------------
# A2/A3: CLI registration, inventory + upgrade-r5 plan/apply/reload
# ---------------------------------------------------------------------------


def _run_cli_raw(args: list[str]) -> tuple[int, str, str]:
    import io
    from contextlib import redirect_stderr, redirect_stdout

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = cli.main(args)
    return rc, out.getvalue(), err.getvalue()


def _run_cli_json(args: list[str]) -> dict[str, Any]:
    rc, out, err = _run_cli_raw(args)
    assert rc == 0, f"rc={rc} stdout={out!r} stderr={err!r}"
    return json.loads(out)


def _prepare_inventory_snapshot(
    snap_root: Path,
    *,
    project_id: str,
    project_kind: str,
    roles: tuple[str, ...] = FOUR_ROLES,
    installed_version: str = "1.3.8",
) -> tuple[Path, Path, str]:
    """Create a real-file 1.3.8 inventory snapshot (synthetic baseline)."""
    registry = builtin_registry()
    now = datetime.now(UTC).replace(microsecond=0)
    workspace = snap_root / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    role_dirs = {
        "manager": workspace,
        "designer": workspace / "meta-contract",
        "worker": workspace / "meta-flow",
        "maintainer": workspace / ".meta-flow" / "maintainer",
    }
    if "manager" not in roles:
        # Workspace-level install metadata keeps the stable project_id even
        # when the manager role itself is outside this scoped inventory.
        write_file(
            workspace / ".meta-flow" / "install.yaml",
            "\n".join(
                [
                    f"project_id: {project_id}",
                    f"project_type: {project_kind}",
                    f"project_kind: {project_kind}",
                    "install_scope: project-root",
                    "",
                ]
            ),
        )
    if not (workspace / ".meta-flow" / "shared.json").exists():
        write_file(
            workspace / ".meta-flow" / "shared.json",
            json.dumps(
                {
                    "items": [
                        {
                            "item_id": "global_templates",
                            "kind": "global_templates",
                            "path": "home/.meta-flow/templates",
                            "consumers": [
                                {"project_id": project_id, "access": "read_write"}
                            ],
                            "uninspected_consumers": [],
                        }
                    ]
                },
                ensure_ascii=False,
            )
            + "\n",
        )
    for role in roles:
        role_dir = role_dirs[role]
        role_dir.mkdir(parents=True, exist_ok=True)
        manifest = registry.target_manifest(
            installed_version, role, "both", project_kind, project_id
        )
        for rel, spec in manifest.items():
            write_file(role_dir / rel, spec.content, spec.mode)
        anchor_root = role_dir.relative_to(snap_root).as_posix()
        write_file(
            role_dir / ".meta-flow" / "anchor.json",
            json.dumps(
                {
                    "role": role,
                    "project_id": project_id,
                    "session_id": f"sess-{role}",
                    "source": "session-start",
                    "updated_at": (now - timedelta(seconds=30)).isoformat(
                        timespec="seconds"
                    ),
                    "root": anchor_root,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
        )
    # Workspace boundary + effective snapshot + process area.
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
                "missing_continuation_inputs": [],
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
    # Distribution metadata, executable and global template header.
    write_file(
        snap_root / "dist" / f"meta_flow-{installed_version}.dist-info" / "METADATA",
        f"Metadata-Version: 2.1\nName: meta-flow\nVersion: {installed_version}\n",
    )
    write_file(
        snap_root / "bin" / "mf",
        f"#!/usr/bin/env python3\n# meta-flow cli {installed_version}\n",
    )
    write_file(
        snap_root / "home" / ".meta-flow" / "templates" / "manifest.json",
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
        snap_root / "home" / ".meta-flow" / "templates" / "standards" / "SECURITY.md",
        "# template fixture\n",
    )
    return snap_root, workspace, now.isoformat()


def test_cli_registration_and_legacy_compat(
    isolated_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    parser = cli.build_parser()
    choices = set(parser._subparsers._group_actions[0].choices.keys())  # type: ignore[union-attr]
    assert {"inventory", "host", "upgrade-r5", "r5"} <= choices
    assert set(cli_r5.LEGACY_COMMANDS).issubset(choices)
    capsys.readouterr()
    rc = cli.main(["r5", "status", "--require-all", "--json"])
    out = capsys.readouterr().out
    assert rc == 0, out
    status = json.loads(out)
    assert status["ok"] is True
    assert status["optionalModules"]["allRegistered"] is True
    assert set(status["optionalModules"]["registered"]) == set(cli_r5.OPTIONAL_MODULES)
    assert "inventory" in status["topCommands"]
    assert "host" in status["topCommands"]
    assert "upgrade-r5" in status["topCommands"]
    # Legacy --version and legacy command parsing remain intact.
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--version"])
    assert excinfo.value.code == 0
    capsys.readouterr()
    parsed = cli.build_parser().parse_args(
        ["upgrade", "--project-dir", str(isolated_env), "--dry-run"]
    )
    assert parsed.command == "upgrade" and parsed.dry_run is True
    # Inventory candidate command is reachable and derives from HostAdapter.
    capsys.readouterr()
    rc = cli.main(["inventory", "candidate", "--version", CURRENT_RULE_VERSION, "--json"])
    out = capsys.readouterr().out
    assert rc == 0
    candidate = json.loads(out)["candidate"]
    assert candidate["candidate_version"] == CURRENT_RULE_VERSION
    assert set(candidate["role_rules"]) == set(FOUR_ROLES)
    assert "meta-flow/AGENTS.md" in candidate["role_rules"]["worker"]["hosts"]["codex"]["entries"]
    # Inventory demo (real Inspect/Compare fixtures) is reachable via mf.
    capsys.readouterr()
    rc = cli.main(["inventory", "demo", "--json"])
    out = capsys.readouterr().out
    assert rc == 0
    demo = json.loads(out)
    assert demo["ok"] is True
    assert demo["report"]["read_only_verified"] is True
    assert demo["compare"]["conclusions"]


def test_upgrade_r5_plan_apply_reload_and_mixed_boundary(
    isolated_env: Path,
) -> None:
    snap_root, workspace, snap_now = _prepare_inventory_snapshot(
        isolated_env / "snap-all",
        project_id="meta-flow",
        project_kind="meta-flow",
        roles=FOUR_ROLES,
    )
    state_dir = isolated_env / "state-all"
    before = _tree_digest(snap_root)
    plan_args = [
        "upgrade-r5",
        "plan",
        "--snapshot-root",
        str(snap_root),
        "--project-root",
        str(workspace),
        "--state-dir",
        str(state_dir),
        "--machine-alias",
        "machine-a",
        "--project-id",
        "meta-flow",
        "--project-kind",
        "meta-flow",
        "--now",
        snap_now,
        "--target-version",
        CURRENT_RULE_VERSION,
    ]
    plan1 = _run_cli_json(plan_args)
    plan2 = _run_cli_json(plan_args)
    assert plan1["ok"] is True
    assert plan1["plan_id"] == plan2["plan_id"]
    assert plan1["expected_manifest_digest"] == plan2["expected_manifest_digest"]
    assert set(plan1["directories"]) == {
        d["directory_id"] for d in plan1["directories"].values()
    }
    assert len(plan1["directories"]) == 4
    for dir_plan in plan1["directories"].values():
        assert dir_plan["operations"], dir_plan
        assert dir_plan["from_version"] == "1.3.8"
        assert dir_plan["target_version"] == CURRENT_RULE_VERSION
    assert _tree_digest(snap_root) == before
    assert not state_dir.exists(), "plan must not create state or write project"

    plan_file = isolated_env / "plan-all.json"
    plan_file.write_text(json.dumps(plan1), encoding="utf-8")
    apply_result = _run_cli_json(
        [
            "upgrade-r5",
            "apply",
            "--plan",
            str(plan_file),
            "--state-dir",
            str(state_dir),
            "--actor-role",
            "maintainer",
            "--actor-project-id",
            "meta-flow",
            "--actor-project-kind",
            "meta-flow",
            "--session-id",
            "sess-apply-all",
        ]
    )
    assert apply_result["status"] == "applied_pending_reload"
    assert apply_result["write_set_outside"] == []
    assert apply_result["run_id"]
    for role in FOUR_ROLES:
        role_dir = {
            "manager": workspace,
            "designer": workspace / "meta-contract",
            "worker": workspace / "meta-flow",
            "maintainer": workspace / ".meta-flow" / "maintainer",
        }[role]
        artifact = render_install_artifact(
            CURRENT_RULE_VERSION, role, "both", "meta-flow", "meta-flow"
        )
        validation = validate_install_artifacts(artifact, role_dir)
        assert validation.ok, (role, validation.findings)

    # -- Mixed/dual-host reload boundary on a worker-only run --
    reload_snap, reload_workspace, reload_now = _prepare_inventory_snapshot(
        isolated_env / "snap-reload",
        project_id="meta-flow",
        project_kind="meta-flow",
        roles=("worker",),
    )
    reload_state = isolated_env / "state-reload"
    reload_plan = _run_cli_json(
        [
            "upgrade-r5",
            "plan",
            "--snapshot-root",
            str(reload_snap),
            "--project-root",
            str(reload_workspace),
            "--state-dir",
            str(reload_state),
            "--scope",
            "role:worker",
            "--machine-alias",
            "machine-a",
            "--project-id",
            "meta-flow",
            "--project-kind",
            "meta-flow",
            "--now",
            reload_now,
            "--target-version",
            CURRENT_RULE_VERSION,
        ]
    )
    reload_plan_file = isolated_env / "plan-reload.json"
    reload_plan_file.write_text(json.dumps(reload_plan), encoding="utf-8")
    reload_apply = _run_cli_json(
        [
            "upgrade-r5",
            "apply",
            "--plan",
            str(reload_plan_file),
            "--state-dir",
            str(reload_state),
            "--actor-role",
            "maintainer",
            "--actor-project-id",
            "meta-flow",
            "--actor-project-kind",
            "meta-flow",
            "--session-id",
            "sess-apply-reload",
        ]
    )
    assert reload_apply["status"] == "applied_pending_reload"
    run_id = reload_apply["run_id"]
    worker_dir = reload_workspace / "meta-flow"
    fixture_payload = _probe_fixture_payload()
    fixture_payload["hosts"] = {
        "claude-code": {
            "capabilities": _capabilities("claude-code"),
            "behavior": _behavior(),
        },
        "codex": {
            "capabilities": _capabilities("codex"),
            "behavior": _behavior(),
        },
    }
    fixture_file = isolated_env / "reload-fixture.json"
    fixture_file.write_text(json.dumps(fixture_payload), encoding="utf-8")
    applied_store = isolated_env / "apply-store.sqlite"
    # apply/reload share a local StateStore (empty initial snapshot is valid).
    common_store = str(applied_store)

    _anchor(
        worker_dir,
        "reload-claude",
        role="worker",
        host="claude-code",
        project_id="meta-flow",
    )
    _anchor(
        worker_dir,
        "reload-codex",
        role="worker",
        host="codex",
        project_id="meta-flow",
    )
    base_reload = [
        "upgrade-r5",
        "reload",
        "--run-id",
        run_id,
        "--state-dir",
        str(reload_state),
        "--store-sqlite",
        common_store,
        "--probe-fixture",
        str(fixture_file),
        "--actor-role",
        "maintainer",
        "--actor-project-id",
        "meta-flow",
        "--actor-project-kind",
        "meta-flow",
    ]
    # host='both' without explicit host -> blocked (mixed run not inferred).
    rc, _, _ = _run_cli_raw(base_reload + ["--new-session-id", "reload-claude"])
    assert rc == 3
    # First host -> pending evidence (single session never proves both hosts).
    first = _run_cli_json(base_reload + ["--host", "claude-code", "--new-session-id", "reload-claude"])
    assert first["status"] == "pending_host_evidence"
    assert first["authority_granted"] is False
    assert {item["host"] for item in first["disk_host_checks"]} == {"claude-code"}
    # Same session trying the second host -> denied.
    rc, out, _ = _run_cli_raw(
        base_reload + ["--host", "codex", "--new-session-id", "reload-claude"]
    )
    assert rc == 3
    # Independent new session for the second host -> verified.
    final = _run_cli_json(base_reload + ["--host", "codex", "--new-session-id", "reload-codex"])
    assert final["status"] == "verified"
    assert final["authority_granted"] is True
    assert final["block_cleared"] is True
    assert {check["host"] for check in final["disk_host_checks"]} == set(TWO_HOSTS)
    for check in final["disk_host_checks"]:
        assert check["bind_ok"] is True
        assert check["probe_ok"] is True
        assert check["actual_load_basis"] == "installed_disk_read"
        assert check["probe_evidence_level"] == "isolated"
        assert check["probe_real_host_verified"] is False

    # -- Revert / resume entry points are reachable --
    revert_result = _run_cli_json(
        [
            "upgrade-r5",
            "revert",
            "--run-id",
            run_id,
            "--state-dir",
            str(reload_state),
            "--actor-role",
            "maintainer",
            "--actor-project-id",
            "meta-flow",
            "--actor-project-kind",
            "meta-flow",
            "--session-id",
            "sess-revert",
        ]
    )
    assert revert_result["run_id"] == run_id
    assert revert_result["status"] in {
        "reverted",
        "reverted_pending_reload",
        "partial",
        "blocked",
    }
    # Resume on the reverted run is reachable (not an unknown run).
    rc, out, err = _run_cli_raw(
        [
            "upgrade-r5",
            "resume",
            "--run-id",
            run_id,
            "--state-dir",
            str(reload_state),
            "--actor-role",
            "maintainer",
            "--actor-project-id",
            "meta-flow",
            "--actor-project-kind",
            "meta-flow",
            "--session-id",
            "sess-resume",
        ]
    )
    assert "UNKNOWN_RUN" not in out + err


def _tree_digest(root: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            result[path.relative_to(root).as_posix()] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
    return result


def test_install_cli_real_entry_and_readback(
    isolated_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Real mf install claude / install codex / upgrade CLI paths in isolation."""
    paths = _seed_workspace(
        isolated_env / "cli-ws", "demo", "production"
    )
    root, contract, worker = paths["root"], paths["contract"], paths["worker"]
    # install claude (manager)
    capsys.readouterr()
    assert cli.main(["install", "claude", "--project-dir", str(root), "--force"]) == 0
    # install designer/worker through public install functions (same real path
    # used by CLI); register worker in workspace manifest for codex --workspace.
    install_designer(contract, workspace_root=root)
    install_worker(worker, "meta-flow", workspace_root=root, contract_dir=contract)
    # Install codex over the real workspace (root/contract/subproject).
    capsys.readouterr()
    assert cli.main(["install", "codex", "--project-dir", str(root), "--workspace"]) == 0
    # Real upgrade CLI path (legacy command keeps parameters) on manager root.
    capsys.readouterr()
    assert cli.main(["upgrade", "--project-dir", str(root), "--dry-run"]) == 0
    assert cli.main(["upgrade", "--project-dir", str(root)]) == 0
    for role, target in (
        ("manager", root),
        ("designer", contract),
        ("worker", worker),
    ):
        snapshot = read_install_snapshot(
            target,
            role=role,
            host="codex",
            project_id="demo",
            project_kind="production",
        )
        assert snapshot.ok, (role, snapshot.findings)
        rules = {
            rule_id
            for entry in snapshot.entries
            for rule_id in entry.get("rules", {})
        }
        assert set(ROLE_RULE_IDS[role]).issubset(rules)
    capsys.readouterr()
    assert cli.main(["uninstall", "codex", "--project-dir", str(root), "--workspace"]) == 0
    assert (root / "AGENTS.md").exists() is False or (
        "<!-- mf:managed:start role=" not in (root / "AGENTS.md").read_text(encoding="utf-8")
    )


def test_fresh_install_init_contract_writes_canonical_rules(
    isolated_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """R1：新装 --init-contract 在身份初始化后直接写同源规则且预演零变更。"""
    for name, expected_kind in (("fresh-entry", "production"), ("meta-flow", "meta-flow")):
        root = isolated_env / f"fresh-{name}" / name
        root.mkdir(parents=True)
        capsys.readouterr()
        assert (
            cli.main(
                [
                    "install",
                    "claude",
                    "--project-dir",
                    str(root),
                    "--init-contract",
                ]
            )
            == 0
        )
        manifest = load_install_manifest(root)
        project_id = str(manifest["project_id"])
        project_kind = str(manifest["project_kind"])
        assert project_id == name
        assert project_kind == expected_kind
        assert manifest.get("r5_canonical") is True
        assert (root / ".meta-flow" / "install-state.yaml").is_file()

        artifact = render_install_artifact(
            CURRENT_RULE_VERSION,
            "manager",
            "claude-code",
            project_kind,
            project_id,
        )
        assert artifact.ok
        snapshot = read_install_snapshot(
            root,
            role="manager",
            host="claude-code",
            project_id=project_id,
            project_kind=project_kind,
        )
        assert snapshot.ok, snapshot.findings

        manager_text = (root / ".claude" / "agents" / "manager.md").read_text(
            encoding="utf-8"
        )
        claude_text = (root / "CLAUDE.md").read_text(encoding="utf-8")
        role_file = next(
            item for item in artifact.files if item.path == ".claude/agents/manager.md"
        )
        assert manager_text.encode("utf-8") == role_file.content
        for rule_id in ROLE_RULE_IDS["manager"]:
            assert ROLE_RULES["manager"][rule_id] in manager_text
            assert ROLE_RULES["manager"][rule_id] in claude_text
        assert f"rule-version: {CURRENT_RULE_VERSION}" in manager_text
        assert "<!-- mf:user:start id=custom -->" in claude_text
        workspace = yaml.safe_load(
            (root / ".meta-flow" / "workspace.yaml").read_text(encoding="utf-8")
        )
        assert workspace["project_id"] == project_id
        assert workspace["project_kind"] == project_kind
        # workspace_init 生成的 contract @import 必须保留在用户段中（doctor 依赖）
        assert workspace["claude_import"] in claude_text
        assert not (root / "CLAUDE.md.bak").exists()
        assert not (root / ".meta-flow" / "install.yaml.bak").exists()

        before = _tree_digest(root)
        first = upgrade_project(root, dry_run=True)
        second = upgrade_project(root, dry_run=True)
        after = _tree_digest(root)
        assert after == before
        assert first["plan"]["mutations"] == 0, (
            name,
            first["plan"].get("agents"),
            first["plan"].get("claude"),
            first["plan"].get("settings"),
            first["plan"].get("workspace"),
        )
        assert first["plan"] == second["plan"]

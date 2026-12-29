"""R5-P3-T022: canonical install artifacts, disk Bind/Probe and reload (CHG-0045).

Security card nodes:
* N1 ``test_written``    - real write set missing rules / hosts disagree -> deny
* N2 ``test_selection``  - old copy, permission drift, truncation or wrong project -> deny
* N3 ``test_reload``     - missing readback, old session, declaration-only or partial -> not verified
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from test_upgrade_r5_support import (
    customise_user_section,
    make_actor,
    make_directory,
    make_inventory,
    make_service,
    snapshot,
    write_file,
)

from meta_flow.host_adapter import (
    CAPABILITY_SEMANTICS,
    CURRENT_RULE_VERSION,
    DEFAULT_REQUIRED_CAPABILITIES,
    ROLE_RULE_IDS,
    ROLE_RULES,
    bind_installed,
    disk_probe_fixture,
    load_session_from_anchor,
    probe,
    probe_installed,
    read_install_snapshot,
    render_install_artifact,
    validate_install_artifacts,
)
from meta_flow.host_adapter import disk as disk_module
from meta_flow.state_store import StateStore
from meta_flow.upgrade_r5 import builtin_registry
from meta_flow.upgrade_r5 import errors as err
from meta_flow.upgrade_r5.models import TARGET_VERSION

TWO_HOSTS = ("claude-code", "codex")
FOUR_ROLES = ("manager", "designer", "worker", "maintainer")
PROJECT_ID = "meta-flow"
PROJECT_KIND = "meta-flow"


def _artifact(
    role: str,
    host: str,
    *,
    version: str = CURRENT_RULE_VERSION,
    project_kind: str = PROJECT_KIND,
    project_id: str = PROJECT_ID,
):
    artifact = render_install_artifact(
        version, role, host, project_kind, project_id
    )
    assert artifact.ok, artifact.deny
    return artifact


def _write_artifact(root: Path, artifact) -> None:
    for item in artifact.files:
        write_file(root / item.path, item.content, item.mode)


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


def _probe_provider(
    role: str,
    *,
    project_id: str = PROJECT_ID,
    project_kind: str = PROJECT_KIND,
):
    def provider(dir_id: str, host: str, binding: Any, snapshot_obj: Any) -> dict[str, Any]:
        del dir_id, binding
        return disk_probe_fixture(
            snapshot_obj.root,
            role=role,
            host=host,
            project_kind=project_kind,
            project_id=project_id,
            behavior=_behavior(),
            capabilities=_capabilities(host),
            host_semantics=_host_semantics(),
            host_evidence=_host_evidence(),
            evidence_level="isolated",
        )

    return provider


def _write_session_anchor(
    root: Path,
    *,
    session_id: str,
    role: str,
    host: str,
    project_id: str = PROJECT_ID,
    active: bool = True,
    source: str = "session-start",
) -> None:
    lines = [
        f"role: {role}",
        f"host: {host}",
        f"project_id: {project_id}",
        f"session_id: {session_id}",
        f"source: {source}",
        f"root: {root}",
        f"active: {'true' if active else 'false'}",
        "updated_at: 2026-12-25T02:30:00+00:00",
    ]
    write_file(
        root / ".meta-flow" / "session-roles" / f"{session_id}.yaml",
        "\n".join(lines) + "\n",
    )


def _write_legacy_session_anchor(
    root: Path,
    *,
    session_id: str,
    role: str,
    project_id: str = PROJECT_ID,
    active: bool = True,
) -> None:
    """Real roles.write_anchor shape: hashed basename and no host field."""
    import hashlib

    digest_name = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32] + ".yaml"
    lines = [
        "schema: 3",
        f"role: {role}",
        f"project_id: {project_id}",
        f"session_id: {session_id}",
        "source: session-start",
        f"root: {root}",
        f"active: {'true' if active else 'false'}",
        "updated_at: 2026-12-25T02:30:00+00:00",
    ]
    write_file(
        root / ".meta-flow" / "session-roles" / digest_name,
        "\n".join(lines) + "\n",
    )


def _upgrade(
    tmp_path: Path,
    *,
    role: str = "worker",
    host: str = "claude-code",
    project_kind: str = PROJECT_KIND,
    project_id: str = PROJECT_ID,
    installed_version: str | None = "1.3.8",
    state_name: str = "state",
    directory_id: str | None = None,
    store_adapter: Any = None,
):
    directory_id = directory_id or f"{role}-{host}"
    directory = make_directory(
        tmp_path,
        directory_id=directory_id,
        role=role,
        host=host,
        project_kind=project_kind,
        project_id=project_id,
        installed_version=installed_version,
        with_business_docs=False,
    )
    service = make_service(tmp_path, state_name=state_name, store_adapter=store_adapter)
    inventory_id = f"inv-{state_name}"
    service.register_inventory(make_inventory(inventory_id, [directory]))
    actor = make_actor(project_kind=project_kind, project_id=project_id)
    plan = service.plan(
        inventory_id, service.registry.target_digest(), actor=actor
    )
    applied = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    return directory, Path(directory.root), service, plan, applied


# ---------------------------------------------------------------------------
# N1: real write set missing rules or hosts disagree -> deny
# ---------------------------------------------------------------------------


def test_written(tmp_path: Path) -> None:
    registry = builtin_registry()
    artifacts = {
        (role, host): _artifact(role, host)
        for role in FOUR_ROLES
        for host in TWO_HOSTS
    }

    # Four roles x two hosts share one canonical body, version header, boundary
    # and skill triggers; both hosts render the same rule text.
    for role in FOUR_ROLES:
        claude = artifacts[(role, "claude-code")]
        codex = artifacts[(role, "codex")]
        assert claude.rule_ids == ROLE_RULE_IDS[role]
        assert codex.rule_ids == ROLE_RULE_IDS[role]
        assert claude.source_digest == codex.source_digest
        assert claude.permissions == () and codex.permissions == ()
        assert claude.managed_boundary and claude.managed_boundary["only_tighten_outside"] is True
        assert claude.skill_triggers and len(claude.skill_triggers) >= 3
        assert claude.version_header == f"<!-- rule-version: {CURRENT_RULE_VERSION} -->"
        assert [entry.rule_id for entry in claude.rule_manifest] == list(ROLE_RULE_IDS[role])
        assert [entry.text for entry in claude.rule_manifest] == [
            ROLE_RULES[role][rule_id] for rule_id in ROLE_RULE_IDS[role]
        ]
        claude_text = claude.file_map()["CLAUDE.md"].text
        codex_text = codex.file_map()["AGENTS.md"].text
        for rule_id in ROLE_RULE_IDS[role]:
            assert ROLE_RULES[role][rule_id] in claude_text
            assert ROLE_RULES[role][rule_id] in codex_text
        assert "rule-manifest:" in claude_text and "skill-triggers:" in claude_text
        assert "managed-boundary:" in codex_text and "permissions:" in codex_text

    # Fresh install and 1.3.8 upgrade write the exact same HostAdapter artifact
    # bytes, and the pre-upgrade 1.3.8 baseline has no canonical role rules.
    for role in FOUR_ROLES:
        for host in TWO_HOSTS:
            artifact = artifacts[(role, host)]
            root_name = f"{role}-{host}"
            fresh_root = tmp_path / "fresh" / root_name
            fresh_root.mkdir(parents=True)
            _write_artifact(fresh_root, artifact)
            validation = validate_install_artifacts(artifact, fresh_root)
            assert validation.ok, validation.findings
            assert validation.rules_complete is True

            old_manifest = registry.target_manifest(
                "1.3.8", role, host, PROJECT_KIND, PROJECT_ID
            )
            old_entry = (
                f".claude/agents/{role}.md" if host == "claude-code" else "AGENTS.md"
            )
            old_rules = ROLE_RULES[role]
            old_text = old_manifest[old_entry].content.decode("utf-8")
            assert old_rules["G"] not in old_text
            assert old_rules[ROLE_RULE_IDS[role][-1]] not in old_text

            directory, root, _service, _plan, applied = _upgrade(
                tmp_path,
                role=role,
                host=host,
                state_name=f"state-{root_name}",
                directory_id=f"upgraded-{root_name}",
            )
            assert applied.status == "applied_pending_reload", applied.message
            for item in artifact.files:
                assert (root / item.path).read_bytes() == item.content, item.path
            validation = validate_install_artifacts(artifact, root)
            assert validation.ok, validation.findings
            parsed = {
                rule_id
                for rule_id in ROLE_RULE_IDS[role]
                if ROLE_RULES[role][rule_id] in (root / artifact.entry_files[host]).read_text(
                    encoding="utf-8"
                )
            }
            assert parsed == set(ROLE_RULE_IDS[role])
            assert directory.directory_id == f"upgraded-{root_name}"

    # Upgrade preserves user customisation and user sections while replacing
    # the managed body with the canonical HostAdapter bytes.
    directory = make_directory(
        tmp_path,
        directory_id="worker-custom",
        role="worker",
        host="codex",
        installed_version="1.3.8",
        with_business_docs=False,
    )
    root = Path(directory.root)
    customise_user_section(root / "AGENTS.md", "## 自定义\n\n保留 AGENTS 用户段。\n")
    write_file(root / "AGENTS.md.new", "existing new\n")
    write_file(root / "AGENTS.md.bak", "existing bak\n")
    service = make_service(tmp_path, state_name="state-custom")
    service.register_inventory(make_inventory("inv-custom", [directory]))
    plan = service.plan(
        "inv-custom", registry.target_digest(), actor=make_actor()
    )
    assert not plan.directories["worker-custom"].conflicts
    applied = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=make_actor())
    assert applied.status == "applied_pending_reload"
    merged = (root / "AGENTS.md").read_text(encoding="utf-8")
    assert "保留 AGENTS 用户段" in merged
    assert ROLE_RULES["worker"]["W4"] in merged
    assert (root / "AGENTS.md.new").read_text(encoding="utf-8") == "existing new\n"
    assert (root / "AGENTS.md.bak").read_text(encoding="utf-8") == "existing bak\n"

    # Existing file permission drift is preserved as a conflict, not overwritten.
    perm_dir = make_directory(
        tmp_path,
        directory_id="worker-perm",
        role="worker",
        host="claude-code",
        installed_version="1.3.8",
        with_business_docs=False,
    )
    perm_root = Path(perm_dir.root)
    os.chmod(perm_root / ".claude/agents/worker.md", 0o600)
    before = snapshot(perm_root)
    perm_service = make_service(tmp_path, state_name="state-perm")
    perm_service.register_inventory(make_inventory("inv-perm", [perm_dir]))
    perm_plan = perm_service.plan(
        "inv-perm", registry.target_digest(), actor=make_actor()
    )
    perm_conflict = next(
        conflict
        for conflict in perm_plan.directories["worker-perm"].conflicts
        if conflict.path == ".claude/agents/worker.md"
    )
    assert perm_conflict.code == err.CONFLICT_PERMISSION_DIFF
    assert snapshot(perm_root) == before

    # N1 negative: the real write set drops a rule or disagrees with the other
    # host -> validator and disk Bind deny; never treated as installed.
    artifact = artifacts[("worker", "claude-code")]
    tampered_root = tmp_path / "tampered" / "missing-rule"
    tampered_root.mkdir(parents=True)
    _write_artifact(tampered_root, artifact)
    role_file = tampered_root / ".claude/agents/worker.md"
    role_text = role_file.read_text(encoding="utf-8")
    assert ROLE_RULES["worker"]["W4"] in role_text
    role_file.write_text(
        role_text.replace(ROLE_RULES["worker"]["W4"], "职责缺失的旧规则"), encoding="utf-8"
    )
    missing_validation = validate_install_artifacts(artifact, tampered_root)
    assert missing_validation.ok is False
    assert any(f["code"] == "RULE_MISSING" for f in missing_validation.findings)
    _write_session_anchor(
        tampered_root, session_id="sess-n1", role="worker", host="claude-code"
    )
    session = load_session_for_test(tampered_root, "sess-n1", role="worker", host="claude-code")
    denied = bind_installed(
        tampered_root, role="worker", host="claude-code", session=session
    )
    assert denied.ok is False
    assert denied.deny is not None and denied.deny.reason in {
        "RULES_INCOMPLETE",
        "INSTRUCTION_CONFLICT",
    }

    # Host mismatch: codex entry carrying the claude-code host body/rules.
    codex_artifact = artifacts[("worker", "codex")]
    mismatch_root = tmp_path / "tampered" / "host-mismatch"
    mismatch_root.mkdir(parents=True)
    _write_artifact(mismatch_root, codex_artifact)
    claude_bytes = artifact.file_map()[".claude/agents/worker.md"].content
    (mismatch_root / "AGENTS.md").write_bytes(claude_bytes)
    mismatch_validation = validate_install_artifacts(codex_artifact, mismatch_root)
    assert mismatch_validation.ok is False
    codes = {f["code"] for f in mismatch_validation.findings}
    assert "ENTRY_HOST_MISMATCH" in codes or "RULE_MISSING" in codes
    assert any(f["code"] == "DIGEST_DRIFT" for f in mismatch_validation.findings)
    _write_session_anchor(
        mismatch_root, session_id="sess-n1-host", role="worker", host="codex"
    )
    codex_session = load_session_for_test(
        mismatch_root, "sess-n1-host", role="worker", host="codex"
    )
    mismatch_bind = bind_installed(
        mismatch_root, role="worker", host="codex", session=codex_session
    )
    assert mismatch_bind.ok is False


def load_session_for_test(root: Path, session_id: str, *, role: str, host: str):
    from meta_flow.host_adapter import load_session_from_anchor

    session = load_session_from_anchor(
        root, session_id, role=role, host=host, project_id=PROJECT_ID
    )
    assert session is not None
    return session


# ---------------------------------------------------------------------------
# N2: old copy, permission drift, truncation or wrong project -> deny
# ---------------------------------------------------------------------------


def _fresh_tree(tmp_path: Path, name: str, role: str = "worker", host: str = "claude-code"):
    root = tmp_path / name
    root.mkdir(parents=True)
    artifact = _artifact(role, host)
    _write_artifact(root, artifact)
    return root, artifact


def test_selection(tmp_path: Path) -> None:
    registry = builtin_registry()
    root, artifact = _fresh_tree(tmp_path, "selection-base")
    _write_session_anchor(root, session_id="sess-ok", role="worker", host="claude-code")
    session = load_session_for_test(root, "sess-ok", role="worker", host="claude-code")
    baseline = bind_installed(root, role="worker", host="claude-code", session=session)
    assert baseline.ok, baseline.deny

    # 1) Old copy: replacing the role entry with the pre-upgrade 1.3.8 content.
    old_root, _ = _fresh_tree(tmp_path, "selection-old-copy")
    old_manifest = registry.target_manifest(
        "1.3.8", "worker", "claude-code", PROJECT_KIND, PROJECT_ID
    )
    (old_root / ".claude/agents/worker.md").write_bytes(
        old_manifest[".claude/agents/worker.md"].content
    )
    _write_session_anchor(old_root, session_id="sess-old", role="worker", host="claude-code")
    old_session = load_session_for_test(
        old_root, "sess-old", role="worker", host="claude-code"
    )
    old_result = bind_installed(
        old_root, role="worker", host="claude-code", session=old_session
    )
    assert old_result.ok is False and old_result.deny is not None
    assert old_result.deny.reason in {"OLD_RULE_VERSION", "RULES_INCOMPLETE"}
    old_fixture = disk_probe_fixture(
        old_root,
        role="worker",
        host="claude-code",
        project_kind=PROJECT_KIND,
        project_id=PROJECT_ID,
        behavior=_behavior(),
        capabilities=_capabilities("claude-code"),
        host_semantics=_host_semantics(),
        host_evidence=_host_evidence(),
    )
    old_probe = probe(baseline, old_fixture)
    assert old_probe.ok is False
    assert any(
        finding["code"] in {"RULE_MISSING", "STATIC_EVIDENCE_MISSING", "ENTRY_HEAD_MISMATCH"}
        for finding in old_probe.findings
    )

    # 2) Permission drift / widening in the real selection chain.
    perm_root, perm_artifact = _fresh_tree(tmp_path, "selection-perm")
    settings_path = perm_root / ".claude/settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    settings["permissions"] = {"allow": ["Bash"]}
    settings_path.write_text(
        json.dumps(settings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    _write_session_anchor(perm_root, session_id="sess-perm", role="worker", host="claude-code")
    perm_session = load_session_for_test(
        perm_root, "sess-perm", role="worker", host="claude-code"
    )
    perm_result = bind_installed(
        perm_root, role="worker", host="claude-code", session=perm_session
    )
    assert perm_result.ok is False and perm_result.deny is not None
    assert perm_result.deny.reason in {"BINDING_WIDENS_SCOPE", "PARENT_WIDENS_SCOPE"}
    perm_validation = validate_install_artifacts(perm_artifact, perm_root)
    assert perm_validation.ok is False
    assert any(f["code"] == "PERMISSION_WIDENING" for f in perm_validation.findings)

    # 3) Truncated entry: Probe reads actual truncated disk content and denies.
    trunc_root, _ = _fresh_tree(tmp_path, "selection-trunc")
    trunc_file = trunc_root / ".claude/agents/worker.md"
    text = trunc_file.read_text(encoding="utf-8")
    w4 = ROLE_RULES["worker"]["W4"]
    assert w4 in text
    trunc_file.write_text(text.replace(w4, w4[:20]), encoding="utf-8")
    _write_session_anchor(trunc_root, session_id="sess-trunc", role="worker", host="claude-code")
    trunc_session = load_session_for_test(
        trunc_root, "sess-trunc", role="worker", host="claude-code"
    )
    trunc_bind = bind_installed(
        trunc_root, role="worker", host="claude-code", session=trunc_session
    )
    assert trunc_bind.ok is False and trunc_bind.deny is not None
    assert trunc_bind.deny.reason == "RULES_INCOMPLETE"
    trunc_fixture = disk_probe_fixture(
        trunc_root,
        role="worker",
        host="claude-code",
        project_kind=PROJECT_KIND,
        project_id=PROJECT_ID,
        behavior=_behavior(),
        capabilities=_capabilities("claude-code"),
        host_semantics=_host_semantics(),
        host_evidence=_host_evidence(),
    )
    trunc_probe = probe(baseline, trunc_fixture)
    assert trunc_probe.ok is False
    findings = {finding["code"] for finding in trunc_probe.findings}
    assert "RULE_MISSING" in findings or "ENTRY_TRUNCATED" in findings

    # 4) Wrong project binding / wrong role selection chain.
    wrong_project_root, _ = _fresh_tree(tmp_path, "selection-project")
    meta = (wrong_project_root / ".meta-flow/install.yaml").read_text(encoding="utf-8")
    (wrong_project_root / ".meta-flow/install.yaml").write_text(
        meta.replace(f"project_id: {PROJECT_ID}", "project_id: proj-b"), encoding="utf-8"
    )
    _write_session_anchor(
        wrong_project_root,
        session_id="sess-proj",
        role="worker",
        host="claude-code",
        project_id="proj-b",
    )
    wrong_project_session = load_session_from_anchor_for_project(
        wrong_project_root, "sess-proj", role="worker", host="claude-code", project_id="proj-b"
    )
    wrong_project_result = bind_installed(
        wrong_project_root,
        role="worker",
        host="claude-code",
        session=wrong_project_session,
        project={
            "id": PROJECT_ID,
            "kind": PROJECT_KIND,
            "bindings": {"worker": "."},
            "allowed_paths": ["**"],
            "operations": ["read", "edit", "test"],
            "task_scope": {"allowed_paths": ["**"], "operations": ["read", "edit", "test"]},
        },
    )
    assert wrong_project_result.ok is False
    assert wrong_project_result.deny is not None
    assert wrong_project_result.deny.reason == "INSTALL_IDENTITY_MISMATCH"

    wrong_role_root, _ = _fresh_tree(tmp_path, "selection-role")
    wrong_settings_path = wrong_role_root / ".claude/settings.json"
    wrong_settings = json.loads(wrong_settings_path.read_text(encoding="utf-8"))
    wrong_settings["agent"] = "manager"
    wrong_settings_path.write_text(
        json.dumps(wrong_settings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    _write_session_anchor(
        wrong_role_root, session_id="sess-role", role="worker", host="claude-code"
    )
    wrong_role_session = load_session_for_test(
        wrong_role_root, "sess-role", role="worker", host="claude-code"
    )
    wrong_role_result = bind_installed(
        wrong_role_root, role="worker", host="claude-code", session=wrong_role_session
    )
    assert wrong_role_result.ok is False
    assert wrong_role_result.deny is not None
    assert wrong_role_result.deny.reason == "ROLE_MISMATCH"

    # 5) Non-mapping permission/grant shapes in settings and hooks fail closed.
    widening_reasons = {"BINDING_WIDENS_SCOPE", "PARENT_WIDENS_SCOPE"}
    for index, malformed in enumerate((["Bash"], True, "Bash")):
        for field_name in ("permissions", "grants"):
            claude_root, claude_artifact = _fresh_tree(
                tmp_path, f"selection-malformed-claude-{index}-{field_name}"
            )
            settings_path = claude_root / ".claude/settings.json"
            settings = json.loads(settings_path.read_text(encoding="utf-8"))
            settings[field_name] = malformed
            settings_path.write_text(
                json.dumps(settings, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            _write_session_anchor(
                claude_root,
                session_id=f"sess-malformed-c-{index}-{field_name}",
                role="worker",
                host="claude-code",
            )
            claude_session = load_session_for_test(
                claude_root,
                f"sess-malformed-c-{index}-{field_name}",
                role="worker",
                host="claude-code",
            )
            denied = bind_installed(
                claude_root, role="worker", host="claude-code", session=claude_session
            )
            assert denied.ok is False and denied.deny is not None
            assert denied.deny.reason in widening_reasons
            validation = validate_install_artifacts(claude_artifact, claude_root)
            assert validation.ok is False
            assert any(f["code"] == "PERMISSION_WIDENING" for f in validation.findings)

            codex_root, codex_artifact = _fresh_tree(
                tmp_path,
                f"selection-malformed-codex-{index}-{field_name}",
                host="codex",
            )
            hooks_path = codex_root / ".codex/hooks.json"
            hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
            hooks[field_name] = malformed
            hooks_path.write_text(
                json.dumps(hooks, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            _write_session_anchor(
                codex_root,
                session_id=f"sess-malformed-x-{index}-{field_name}",
                role="worker",
                host="codex",
            )
            codex_session = load_session_for_test(
                codex_root,
                f"sess-malformed-x-{index}-{field_name}",
                role="worker",
                host="codex",
            )
            codex_denied = bind_installed(
                codex_root, role="worker", host="codex", session=codex_session
            )
            assert codex_denied.ok is False and codex_denied.deny is not None
            assert codex_denied.deny.reason in widening_reasons
            codex_validation = validate_install_artifacts(codex_artifact, codex_root)
            assert codex_validation.ok is False
            assert any(f["code"] == "PERMISSION_WIDENING" for f in codex_validation.findings)

    # 6) Parent-directory symlinks are rejected for entries, metadata, skills
    # and session anchors (never read outside the root).
    link_root, link_artifact = _fresh_tree(tmp_path, "selection-parent-link-claude")
    outside_claude = tmp_path / "outside-claude"
    (link_root / ".claude").rename(outside_claude)
    (link_root / ".claude").symlink_to(outside_claude, target_is_directory=True)
    link_snapshot = read_install_snapshot(
        link_root, role="worker", host="claude-code", project_id=PROJECT_ID, project_kind=PROJECT_KIND
    )
    assert link_snapshot.ok is False
    assert any(f["code"] == "ENTRY_SYMLINK" for f in link_snapshot.findings)
    link_bind = bind_installed(link_root, role="worker", host="claude-code", session=None)
    assert link_bind.ok is False
    link_validation = validate_install_artifacts(link_artifact, link_root)
    assert link_validation.ok is False
    assert any(f["code"] == "ENTRY_SYMLINK" for f in link_validation.findings)

    meta_root, meta_artifact = _fresh_tree(tmp_path, "selection-parent-link-meta")
    outside_meta = tmp_path / "outside-meta"
    (meta_root / ".meta-flow").rename(outside_meta)
    (meta_root / ".meta-flow").symlink_to(outside_meta, target_is_directory=True)
    meta_snapshot = read_install_snapshot(
        meta_root, role="worker", host="claude-code", project_id=PROJECT_ID, project_kind=PROJECT_KIND
    )
    assert meta_snapshot.ok is False
    assert any(f["code"] == "ENTRY_SYMLINK" for f in meta_snapshot.findings)
    assert bind_installed(meta_root, role="worker", host="claude-code", session=None).ok is False
    meta_validation = validate_install_artifacts(meta_artifact, meta_root)
    assert meta_validation.ok is False
    assert any(f["code"] == "ENTRY_SYMLINK" for f in meta_validation.findings)

    skills_root, skills_artifact = _fresh_tree(tmp_path, "selection-parent-link-skills")
    outside_skills = tmp_path / "outside-skills"
    (skills_root / ".claude/skills").rename(outside_skills)
    (skills_root / ".claude/skills").symlink_to(outside_skills, target_is_directory=True)
    skills_snapshot = read_install_snapshot(
        skills_root, role="worker", host="claude-code", project_id=PROJECT_ID, project_kind=PROJECT_KIND
    )
    assert skills_snapshot.ok is False
    assert any(
        f["code"] in {"SKILL_SYMLINK", "ENTRY_SYMLINK"} for f in skills_snapshot.findings
    )
    assert bind_installed(skills_root, role="worker", host="claude-code", session=None).ok is False
    skills_validation = validate_install_artifacts(skills_artifact, skills_root)
    assert skills_validation.ok is False
    assert any(f["code"] == "ENTRY_SYMLINK" for f in skills_validation.findings)

    anchor_root, _ = _fresh_tree(tmp_path, "selection-parent-link-anchor")
    outside_anchors = tmp_path / "outside-anchors"
    write_file(
        outside_anchors / "sess-link.yaml",
        "\n".join(
            [
                "role: worker",
                "host: claude-code",
                f"project_id: {PROJECT_ID}",
                "session_id: sess-link",
                "source: session-start",
                f"root: {anchor_root}",
                "active: true",
            ]
        )
        + "\n",
    )
    (anchor_root / ".meta-flow/session-roles").symlink_to(
        outside_anchors, target_is_directory=True
    )
    assert (
        load_session_from_anchor(
            anchor_root,
            "sess-link",
            role="worker",
            host="claude-code",
            project_id=PROJECT_ID,
        )
        is None
    )
    anchor_bind = bind_installed(anchor_root, role="worker", host="claude-code", session=None)
    assert anchor_bind.ok is False and anchor_bind.deny is not None
    assert anchor_bind.deny.reason == "SESSION_ANCHOR_MISSING"

    # 7) Session ids with traversal separators/unsafe characters are rejected
    # and lexical path checks fail closed before touching the filesystem.
    escape_root, _ = _fresh_tree(tmp_path, "selection-session-escape")
    write_file(
        escape_root / "outside-anchor.yaml",
        "\n".join(
            [
                "role: worker",
                "host: claude-code",
                f"project_id: {PROJECT_ID}",
                "session_id: escape",
                "source: session-start",
                f"root: {escape_root}",
                "active: true",
            ]
        )
        + "\n",
    )
    for bad_session_id in (
        "../../outside-anchor",
        "../escape",
        "a/b",
        "/abs/session",
        "..",
        ".",
        "sid\x00x",
        " sid-with-space ",
    ):
        assert (
            load_session_from_anchor(
                escape_root,
                bad_session_id,
                role="worker",
                host="claude-code",
                project_id=PROJECT_ID,
            )
            is None
        )
    unsafe_data, _unsafe_mode, _unsafe_existed, unsafe_finding = disk_module._read_file(
        escape_root, "../outside-anchor.yaml"
    )
    assert unsafe_data is None
    assert unsafe_finding is not None and unsafe_finding["code"] == "ENTRY_PATH_UNSAFE"
    absolute_data, _absolute_mode, _absolute_existed, absolute_finding = disk_module._read_file(
        escape_root, "/etc/passwd"
    )
    assert absolute_data is None
    assert absolute_finding is not None and absolute_finding["code"] == "ENTRY_PATH_UNSAFE"
    dotted_data, _dotted_mode, _dotted_existed, dotted_finding = disk_module._read_file(
        escape_root, ".claude/./settings.json"
    )
    assert dotted_data is None
    assert dotted_finding is not None and dotted_finding["code"] == "ENTRY_PATH_UNSAFE"

    # 8) Real roles.write_anchor hashed basename maps back to the same session.
    hashed_root, _ = _fresh_tree(tmp_path, "selection-real-hash")
    _write_legacy_session_anchor(
        hashed_root, session_id="sess-real-hash", role="worker"
    )
    hashed_session = load_session_from_anchor(
        hashed_root,
        "sess-real-hash",
        role="worker",
        host="claude-code",
        project_id=PROJECT_ID,
    )
    assert hashed_session is not None
    assert hashed_session["id"] == "sess-real-hash"
    hashed_bind = bind_installed(
        hashed_root, role="worker", host="claude-code", session=hashed_session
    )
    assert hashed_bind.ok, hashed_bind.deny

    assert artifact.entry_files["claude-code"] == ".claude/agents/worker.md"


def load_session_from_anchor_for_project(
    root: Path, session_id: str, *, role: str, host: str, project_id: str
):
    from meta_flow.host_adapter import load_session_from_anchor

    session = load_session_from_anchor(
        root, session_id, role=role, host=host, project_id=project_id
    )
    assert session is not None
    return session


# ---------------------------------------------------------------------------
# N3: missing readback, old session, declaration-only or partial -> not verified
# ---------------------------------------------------------------------------


def test_reload(tmp_path: Path) -> None:
    store = StateStore(PROJECT_ID, tmp_path / "store.sqlite")
    directory, root, service, _plan, applied = _upgrade(
        tmp_path,
        role="worker",
        host="claude-code",
        state_name="state-reload",
        directory_id="worker-reload",
        store_adapter=store,
    )
    dir_id = directory.directory_id
    assert applied.status == "applied_pending_reload"
    artifact = _artifact("worker", "claude-code")
    target_bundle = {item.path: item.content for item in artifact.files}
    provider = _probe_provider("worker")
    actor_apply_session = make_actor().session_id

    # Old session (the apply session) cannot verify reload from disk.
    old_session = service.verify_reload_from_disk(
        applied.run_id,
        actor_apply_session,
        actor=make_actor(session_id=actor_apply_session),
        probe_fixture_for=provider,
    )
    assert old_session.status == "denied"
    assert old_session.block_cleared is False and old_session.authority_granted is False

    # Declaration-only version mapping is not actual readback evidence.
    declared = service.verify_reload(
        applied.run_id,
        "reload-declared",
        {dir_id: TARGET_VERSION},
        actor=make_actor(session_id="reload-declared"),
    )
    assert declared.status == "blocked" and declared.authority_granted is False
    assert declared.evidence_source == "declared_only"

    # Missing readback (deleted role file) blocks; restore + retry recovers.
    role_file = root / ".claude/agents/worker.md"
    original_role_bytes = role_file.read_bytes()
    original_mode = role_file.stat().st_mode & 0o777
    role_file.unlink()
    _write_session_anchor(
        root, session_id="reload-missing", role="worker", host="claude-code"
    )
    missing = service.verify_reload_from_disk(
        applied.run_id,
        "reload-missing",
        actor=make_actor(session_id="reload-missing"),
        probe_fixture_for=provider,
    )
    assert missing.status == "blocked"
    assert missing.authority_granted is False and missing.block_cleared is False
    assert missing.mismatches
    role_file.write_bytes(original_role_bytes)
    role_file.chmod(original_mode)

    # Stale / inactive session-start anchor blocks even with intact files.
    _write_session_anchor(
        root,
        session_id="reload-stale",
        role="worker",
        host="claude-code",
        active=False,
    )
    stale = service.verify_reload_from_disk(
        applied.run_id,
        "reload-stale",
        actor=make_actor(session_id="reload-stale"),
        probe_fixture_for=provider,
    )
    assert stale.status == "blocked"
    assert stale.authority_granted is False and stale.block_cleared is False

    # Permission widening added to the real selection chain blocks reload.
    settings_file = root / ".claude/settings.json"
    original_settings = settings_file.read_bytes()
    settings_payload = json.loads(original_settings.decode("utf-8"))
    settings_payload["permissions"] = {"allow": ["Bash"]}
    settings_file.write_text(
        json.dumps(settings_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    _write_session_anchor(
        root, session_id="reload-perm", role="worker", host="claude-code"
    )
    widened = service.verify_reload_from_disk(
        applied.run_id,
        "reload-perm",
        actor=make_actor(session_id="reload-perm"),
        probe_fixture_for=provider,
    )
    assert widened.status == "blocked"
    assert widened.authority_granted is False and widened.block_cleared is False
    assert any(
        reason in str(widened.mismatches)
        for reason in ("BINDING_WIDENS_SCOPE", "PARENT_WIDENS_SCOPE")
    )
    settings_file.write_bytes(original_settings)

    # Positive: disk readback -> real Bind + Probe -> StateStore public read.
    positive_provider_calls: list[dict[str, Any]] = []

    def recording_provider(dir_name: str, host: str, binding: Any, snapshot_obj: Any):
        positive_provider_calls.append(
            {
                "dir": dir_name,
                "host": host,
                "bind_ok": binding.ok,
                "files": sorted(snapshot_obj.files),
                "selection_chain": dict(snapshot_obj.selection_chain),
            }
        )
        return disk_probe_fixture(
            snapshot_obj.root,
            role="worker",
            host=host,
            project_kind=PROJECT_KIND,
            project_id=PROJECT_ID,
            behavior=_behavior(),
            capabilities=_capabilities(host),
            host_semantics=_host_semantics(),
            host_evidence=_host_evidence(),
            evidence_level="isolated",
        )

    _write_session_anchor(root, session_id="reload-ok-1", role="worker", host="claude-code")
    verified = service.verify_reload_from_disk(
        applied.run_id,
        "reload-ok-1",
        actor=make_actor(session_id="reload-ok-1"),
        probe_fixture_for=recording_provider,
    )
    assert verified.status == "verified", verified.mismatches
    assert verified.authority_granted is True and verified.block_cleared is True
    assert verified.evidence_source == "host_binding"
    assert verified.store_checks and verified.store_checks[0]["ok"] is True
    assert verified.write_manifest_checks
    assert all(check["ok"] for check in verified.write_manifest_checks)
    assert any(
        check["path"] == ".claude/agents/worker.md"
        for check in verified.write_manifest_checks
    )
    assert verified.disk_host_checks and verified.disk_host_checks[0]["bind_ok"] is True
    assert verified.disk_host_checks[0]["probe_ok"] is True
    assert verified.disk_host_checks[0]["probe_evidence_level"] == "isolated"
    assert verified.disk_host_checks[0]["probe_real_host_verified"] is False
    assert verified.disk_host_checks[0]["actual_load_basis"] == "installed_disk_read"
    assert positive_provider_calls
    call = positive_provider_calls[0]
    assert ".claude/agents/worker.md" in call["files"]
    assert ".claude/settings.json" in call["files"]
    assert ".claude/skills/task-execution/SKILL.md" in call["files"]
    assert ".claude/skills/reviewer/SKILL.md" in call["files"]
    assert call["selection_chain"]["default_agent"] == "worker"
    assert call["selection_chain"]["session_start_hook"] == "mf hook session-start"
    ledger = service.state.read_ledger(applied.run_id)
    assert ledger["reload"]["evidence_source"] == "host_binding"
    assert ledger["reload"]["write_manifest_checks"]

    # Drift after verified blocks a fresh session; restoring the target and
    # retrying in another new session recovers.
    drift_file = root / ".claude/agents/worker.md"
    drift_file.write_bytes(drift_file.read_bytes() + b"\ndrift\n")
    _write_session_anchor(
        root, session_id="reload-drift", role="worker", host="claude-code"
    )
    drift = service.verify_reload_from_disk(
        applied.run_id,
        "reload-drift",
        actor=make_actor(session_id="reload-drift"),
        probe_fixture_for=provider,
    )
    assert drift.status == "blocked"
    assert drift.authority_granted is False and drift.block_cleared is False
    assert any(m["code"] == err.REJECT_DRIFT for m in drift.mismatches)
    assert any(
        check["path"] == ".claude/agents/worker.md" and not check["ok"]
        for check in drift.write_manifest_checks
    )
    drift_file.write_bytes(target_bundle[".claude/agents/worker.md"])
    _write_session_anchor(
        root, session_id="reload-ok-2", role="worker", host="claude-code"
    )
    recovered = service.verify_reload_from_disk(
        applied.run_id,
        "reload-ok-2",
        actor=make_actor(session_id="reload-ok-2"),
        probe_fixture_for=provider,
    )
    assert recovered.status == "verified", recovered.mismatches
    assert recovered.authority_granted is True
    store.close()

    # Partial install: disk evidence cannot clear authority/block.
    partial_artifact = _artifact("worker", "claude-code")
    partial_dir = make_directory(
        tmp_path,
        directory_id="worker-partial",
        role="worker",
        host="claude-code",
        installed_version="1.3.8",
        with_business_docs=False,
    )
    partial_root = Path(partial_dir.root)
    partial_service = make_service(tmp_path, state_name="state-partial")
    partial_service.register_inventory(make_inventory("inv-partial", [partial_dir]))
    partial_plan = partial_service.plan(
        "inv-partial", partial_service.registry.target_digest(), actor=make_actor()
    )
    first_op = partial_plan.directories["worker-partial"].operations[0]
    partial_applied = partial_service.apply(
        partial_plan.plan_id,
        partial_plan.expected_manifest_digest,
        scope={"directories": ["worker-partial"], "paths": [first_op.path]},
        actor=make_actor(),
    )
    assert partial_applied.status in {"partial", "applied_pending_reload"}
    partial_ledger = partial_service.state.read_ledger(partial_applied.run_id or "run-0001")
    if partial_applied.status == "applied_pending_reload":
        assert partial_ledger["directories"]["worker-partial"]["complete_scope"] is False
    _write_session_anchor(
        partial_root, session_id="reload-partial", role="worker", host="claude-code"
    )
    partial_result = partial_service.verify_reload_from_disk(
        partial_applied.run_id,
        "reload-partial",
        actor=make_actor(session_id="reload-partial"),
        probe_fixture_for=_probe_provider("worker"),
    )
    assert partial_result.status != "verified"
    assert partial_result.authority_granted is False
    assert partial_result.block_cleared is False
    assert any(m["code"] == err.PARTIAL for m in partial_result.mismatches)
    assert partial_artifact.rule_ids == ROLE_RULE_IDS["worker"]

    # F1: missing StateStore public read blocks and never grants authority.
    _dir, no_store_root, no_store_service, _plan, no_store_applied = _upgrade(
        tmp_path,
        state_name="state-no-store",
        directory_id="worker-no-store",
        store_adapter=None,
    )
    _write_session_anchor(
        no_store_root, session_id="reload-no-store", role="worker", host="claude-code"
    )
    no_store = no_store_service.verify_reload_from_disk(
        no_store_applied.run_id,
        "reload-no-store",
        actor=make_actor(session_id="reload-no-store"),
        probe_fixture_for=provider,
    )
    assert no_store.status == "blocked"
    assert no_store.authority_granted is False and no_store.block_cleared is False
    assert any(
        mismatch["code"] == err.RELOAD_EVIDENCE_MISSING
        and mismatch.get("reason") == "store_adapter_missing"
        for mismatch in no_store.mismatches
    )
    assert no_store.store_checks and no_store.store_checks[0]["ok"] is False

    _dir, no_snap_root, no_snap_service, _plan, no_snap_applied = _upgrade(
        tmp_path,
        state_name="state-no-snapshot",
        directory_id="worker-no-snapshot",
        store_adapter=object(),
    )
    _write_session_anchor(
        no_snap_root, session_id="reload-no-snap", role="worker", host="claude-code"
    )
    no_snapshot = no_snap_service.verify_reload_from_disk(
        no_snap_applied.run_id,
        "reload-no-snap",
        actor=make_actor(session_id="reload-no-snap"),
        probe_fixture_for=provider,
    )
    assert no_snapshot.status == "blocked"
    assert no_snapshot.authority_granted is False and no_snapshot.block_cleared is False
    assert any(
        mismatch["code"] == err.RELOAD_EVIDENCE_MISSING
        and mismatch.get("reason") == "store_snapshot_unavailable"
        for mismatch in no_snapshot.mismatches
    )

    class IncompleteSnapshotStore:
        def snapshot(self, project: str, **kwargs: Any) -> dict[str, Any]:
            del project, kwargs
            return {"schema": "3"}

    _dir, incomplete_root, incomplete_service, _plan, incomplete_applied = _upgrade(
        tmp_path,
        state_name="state-incomplete-snapshot",
        directory_id="worker-incomplete-snapshot",
        store_adapter=IncompleteSnapshotStore(),
    )
    _write_session_anchor(
        incomplete_root,
        session_id="reload-incomplete-snap",
        role="worker",
        host="claude-code",
    )
    incomplete = incomplete_service.verify_reload_from_disk(
        incomplete_applied.run_id,
        "reload-incomplete-snap",
        actor=make_actor(session_id="reload-incomplete-snap"),
        probe_fixture_for=provider,
    )
    assert incomplete.status == "blocked"
    assert incomplete.authority_granted is False and incomplete.block_cleared is False
    assert any(
        mismatch["code"] == err.RELOAD_EVIDENCE_MISSING
        and mismatch.get("reason") == "store_snapshot_invalid"
        for mismatch in incomplete.mismatches
    )

    class RaisingSnapshotStore:
        def snapshot(self, project: str, **kwargs: Any) -> dict[str, Any]:
            del project, kwargs
            raise RuntimeError("snapshot unavailable")

    _dir, raising_root, raising_service, _plan, raising_applied = _upgrade(
        tmp_path,
        state_name="state-raising-snapshot",
        directory_id="worker-raising-snapshot",
        store_adapter=RaisingSnapshotStore(),
    )
    _write_session_anchor(
        raising_root,
        session_id="reload-raising-snap",
        role="worker",
        host="claude-code",
    )
    raising = raising_service.verify_reload_from_disk(
        raising_applied.run_id,
        "reload-raising-snap",
        actor=make_actor(session_id="reload-raising-snap"),
        probe_fixture_for=provider,
    )
    assert raising.status == "blocked"
    assert raising.authority_granted is False and raising.block_cleared is False
    assert any(
        mismatch["code"] == err.RELOAD_EVIDENCE_MISSING
        and "store_read_failed" in str(mismatch.get("reason", ""))
        for mismatch in raising.mismatches
    )

    # F4: host="both" never merges both hosts into one session. The caller
    # must name one host per independent new session; a legacy anchor without
    # a host field cannot prove both hosts at once.
    both_dir = make_directory(
        tmp_path,
        directory_id="worker-both-session",
        role="worker",
        host="both",
        installed_version=None,
        with_business_docs=False,
    )
    both_root = Path(both_dir.root)
    both_store = StateStore(PROJECT_ID, tmp_path / "both-session.sqlite")
    both_service = make_service(
        tmp_path, state_name="state-both-session", store_adapter=both_store
    )
    both_service.register_inventory(make_inventory("inv-both-session", [both_dir]))
    both_plan = both_service.plan(
        "inv-both-session", both_service.registry.target_digest(), actor=make_actor()
    )
    both_applied = both_service.apply(
        both_plan.plan_id, both_plan.expected_manifest_digest, actor=make_actor()
    )
    assert both_applied.status == "applied_pending_reload"
    _write_legacy_session_anchor(both_root, session_id="both-same", role="worker")
    no_host = both_service.verify_reload_from_disk(
        both_applied.run_id,
        "both-same",
        actor=make_actor(session_id="both-same"),
        probe_fixture_for=_probe_provider("worker"),
    )
    assert no_host.status == "blocked"
    assert no_host.authority_granted is False and no_host.block_cleared is False
    assert any(
        mismatch.get("reason") == "host_both_requires_explicit_host_per_new_session"
        for mismatch in no_host.mismatches
    )
    assert no_host.disk_host_checks == []
    first_host = both_service.verify_reload_from_disk(
        both_applied.run_id,
        "both-same",
        actor=make_actor(session_id="both-same"),
        probe_fixture_for=_probe_provider("worker"),
        host="claude-code",
    )
    assert first_host.status == "pending_host_evidence", first_host.mismatches
    assert first_host.authority_granted is False and first_host.block_cleared is False
    assert first_host.mismatches and all(
        item.get("reason") == "host_evidence_pending"
        and item.get("host") == "codex"
        for item in first_host.mismatches
    )
    assert {check["host"] for check in first_host.disk_host_checks} == {"claude-code"}
    pending_ledger = both_service.state.read_ledger(both_applied.run_id)
    pending_hosts = pending_ledger["reload_host_evidence"][both_applied.run_id][
        "worker-both-session"
    ]
    assert set(pending_hosts) == {"claude-code"}
    assert pending_hosts["claude-code"]["status"] == "verified_pending"
    assert pending_hosts["claude-code"]["session_id"] == "both-same"
    assert pending_ledger["authority_granted"] is False
    second_same = both_service.verify_reload_from_disk(
        both_applied.run_id,
        "both-same",
        actor=make_actor(session_id="both-same"),
        probe_fixture_for=_probe_provider("worker"),
        host="codex",
    )
    assert second_same.status == "denied"
    assert second_same.authority_granted is False and second_same.block_cleared is False
    _write_session_anchor(
        both_root, session_id="both-codex", role="worker", host="codex"
    )
    second_host = both_service.verify_reload_from_disk(
        both_applied.run_id,
        "both-codex",
        actor=make_actor(session_id="both-codex"),
        probe_fixture_for=_probe_provider("worker"),
        host="codex",
    )
    assert second_host.status == "verified", second_host.mismatches
    assert second_host.authority_granted is True
    assert second_host.block_cleared is True
    assert {check["host"] for check in second_host.disk_host_checks} == {
        "claude-code",
        "codex",
    }
    assert {check["session_id"] for check in second_host.disk_host_checks} == {
        "both-same",
        "both-codex",
    }
    final_ledger = both_service.state.read_ledger(both_applied.run_id)
    completed_hosts = final_ledger["reload_host_evidence"][both_applied.run_id][
        "worker-both-session"
    ]
    assert {host: rec["status"] for host, rec in completed_hosts.items()} == {
        "claude-code": "consumed",
        "codex": "consumed",
    }
    assert completed_hosts["claude-code"]["session_id"] == "both-same"
    assert completed_hosts["codex"]["session_id"] == "both-codex"
    assert completed_hosts["claude-code"]["consumed_by_session"] == "both-codex"
    assert completed_hosts["codex"]["consumed_by_session"] == "both-codex"
    assert set(final_ledger["reload"]["evidence_records"]["worker-both-session"]["hosts"]) == {
        "claude-code",
        "codex",
    }
    assert final_ledger["reload"]["evidence_sessions"] == ["both-codex", "both-same"]
    both_store.close()


# ---------------------------------------------------------------------------
# A2/A3: fresh install from the real service + both hosts disk readback chain
# ---------------------------------------------------------------------------


def test_fresh_both_hosts_disk_chain(tmp_path: Path) -> None:
    store = StateStore(PROJECT_ID, tmp_path / "fresh-both.sqlite")
    directory = make_directory(
        tmp_path,
        directory_id="fresh-both",
        role="worker",
        host="both",
        installed_version=None,
        with_business_docs=False,
    )
    root = Path(directory.root)
    service = make_service(tmp_path, state_name="state-fresh-both", store_adapter=store)
    service.register_inventory(make_inventory("inv-fresh-both", [directory]))
    actor = make_actor()
    plan = service.plan(
        "inv-fresh-both", service.registry.target_digest(), actor=actor
    )
    assert not plan.directories["fresh-both"].conflicts
    assert not plan.directories["fresh-both"].blockers
    applied = service.apply(plan.plan_id, plan.expected_manifest_digest, actor=actor)
    assert applied.status == "applied_pending_reload"
    assert applied.write_set_outside == []
    artifact = _artifact("worker", "both")
    for item in artifact.files:
        assert (root / item.path).read_bytes() == item.content, item.path
    assert validate_install_artifacts(artifact, root).ok

    results: dict[str, Any] = {}
    for session_id, host in (
        ("fresh-claude", "claude-code"),
        ("fresh-codex", "codex"),
    ):
        _write_session_anchor(
            root, session_id=session_id, role="worker", host=host
        )
        result = service.verify_reload_from_disk(
            applied.run_id,
            session_id,
            actor=make_actor(session_id=session_id),
            probe_fixture_for=_probe_provider("worker"),
            host=host,
        )
        results[host] = result
    first = results["claude-code"]
    assert first.status == "pending_host_evidence", first.mismatches
    assert first.authority_granted is False and first.block_cleared is False
    assert {check["host"] for check in first.disk_host_checks} == {"claude-code"}
    final = results["codex"]
    assert final.status == "verified", final.mismatches
    assert final.authority_granted is True and final.block_cleared is True
    assert final.store_checks and final.store_checks[0]["ok"] is True
    assert {check["host"] for check in final.disk_host_checks} == {
        "claude-code",
        "codex",
    }
    for check in final.disk_host_checks:
        assert check["bind_ok"] is True and check["probe_ok"] is True
        assert check["actual_load_basis"] == "installed_disk_read"
        assert check["probe_evidence_level"] == "isolated"
        assert check["probe_real_host_verified"] is False
    ledger = service.state.read_ledger(applied.run_id)
    host_records = ledger["reload_host_evidence"][applied.run_id]["fresh-both"]
    assert {host: rec["status"] for host, rec in host_records.items()} == {
        "claude-code": "consumed",
        "codex": "consumed",
    }
    assert host_records["claude-code"]["session_id"] == "fresh-claude"
    assert host_records["codex"]["session_id"] == "fresh-codex"
    assert set(ledger["reload"]["evidence_records"]["fresh-both"]["hosts"]) == {
        "claude-code",
        "codex",
    }
    store.close()


# ---------------------------------------------------------------------------
# A1/A2: interfaces reusable by the actual install entry (T025)
# ---------------------------------------------------------------------------


def test_install_entry_reuse_interface(tmp_path: Path) -> None:
    artifact = _artifact("designer", "claude-code")
    root = tmp_path / "install-interface"
    root.mkdir(parents=True)
    # Actual install entry writes exactly artifact.files (bytes + mode).
    for item in artifact.files:
        write_file(root / item.path, item.content, item.mode)
    validation = validate_install_artifacts(artifact, root)
    assert validation.ok, validation.findings
    assert validation.rules_complete is True
    assert set(validation.checked_files) == {item.path for item in artifact.files}
    assert validation.permissions == ()
    assert validation.version_header == f"<!-- rule-version: {CURRENT_RULE_VERSION} -->"
    assert validation.managed_boundary["only_tighten_outside"] is True
    assert validation.skill_triggers

    # Reusable read-back interface exposes the real selection chain and skills.
    snap = read_install_snapshot(
        root, role="designer", host="claude-code", project_id=PROJECT_ID, project_kind=PROJECT_KIND
    )
    assert snap.ok
    assert snap.selection_chain["settings"] == ".claude/settings.json"
    assert snap.selection_chain["default_agent"] == "designer"
    assert snap.selection_chain["role_file"] == ".claude/agents/designer.md"
    assert snap.selection_chain["session_start_hook"] == "mf hook session-start"
    assert snap.metadata["schema"] == "3"
    assert snap.metadata["rule_version"] == CURRENT_RULE_VERSION
    assert {skill["name"] for skill in snap.skills} == {
        "design-option-compare",
        "requirement-mapping",
        "joint-verification-plan",
        "reviewer",
    }
    assert all(skill["version"] == CURRENT_RULE_VERSION for skill in snap.skills)

    # Codex selection source is AGENTS.md + .codex/hooks.json; Probe requires
    # explicit fixture declarations and never turns them into real-host proof.
    codex_artifact = _artifact("designer", "codex")
    codex_root = tmp_path / "install-interface-codex"
    codex_root.mkdir(parents=True)
    _write_artifact(codex_root, codex_artifact)
    codex_snap = read_install_snapshot(
        codex_root, role="designer", host="codex", project_id=PROJECT_ID, project_kind=PROJECT_KIND
    )
    assert codex_snap.ok
    assert {skill["name"] for skill in codex_snap.skills} == {skill["name"] for skill in snap.skills}
    assert codex_snap.selection_chain["agents_file"] == "AGENTS.md"
    assert codex_snap.selection_chain["hooks_file"] == ".codex/hooks.json"
    assert codex_snap.selection_chain["session_start_hook"] == "mf hook session-start"
    _write_session_anchor(
        codex_root, session_id="sess-codex", role="designer", host="codex"
    )
    codex_session = load_session_for_test(
        codex_root, "sess-codex", role="designer", host="codex"
    )
    codex_binding = bind_installed(
        codex_root, role="designer", host="codex", session=codex_session
    )
    assert codex_binding.ok, codex_binding.deny
    fixture = disk_probe_fixture(
        codex_root,
        role="designer",
        host="codex",
        project_kind=PROJECT_KIND,
        project_id=PROJECT_ID,
        behavior=_behavior(),
        capabilities=_capabilities("codex"),
        host_semantics=_host_semantics(),
        host_evidence=_host_evidence(),
        evidence_level="isolated",
    )
    codex_probe = probe_installed(
        codex_root,
        role="designer",
        host="codex",
        binding=codex_binding,
        behavior=_behavior(),
        capabilities=_capabilities("codex"),
        host_semantics=_host_semantics(),
        host_evidence=_host_evidence(),
        evidence_level="isolated",
    )
    assert fixture["rules"] and codex_probe.ok, codex_probe.findings
    assert codex_probe.real_host_verified is False
    assert codex_probe.evidence_level == "isolated"

    # Without explicit Probe declarations the disk interface fails closed.
    unproven = probe_installed(
        codex_root,
        role="designer",
        host="codex",
        binding=codex_binding,
    )
    assert unproven.ok is False

    # Validation interface rejects missing files and permission widening.
    missing_file_root = tmp_path / "install-interface-missing"
    missing_file_root.mkdir(parents=True)
    _write_artifact(missing_file_root, artifact)
    (missing_file_root / ".claude/agents/designer.md").unlink()
    missing_validation = validate_install_artifacts(artifact, missing_file_root)
    assert missing_validation.ok is False
    assert ".claude/agents/designer.md" in missing_validation.missing
    assert DEFAULT_REQUIRED_CAPABILITIES == tuple(CAPABILITY_SEMANTICS)

"""Security-card negative matrix nodes for HostAdapter (N1-N5)."""

from __future__ import annotations

import copy
import json

from test_host_adapter_support import (
    assert_deny_actionable,
    do_bind,
    do_probe,
    event,
    make_bind_args,
    make_handoff_inputs,
    make_probe_fixture,
    make_project,
    make_session,
    make_skills,
)

from meta_flow.host_adapter import (
    CURRENT_RULE_VERSION,
    DEFAULT_REQUIRED_CAPABILITIES,
    ROLE_RULES,
    audit_candidate_rules,
    audit_manager_candidate,
    handoff,
    probe,
    render,
    verify_handoff,
)


def test_render_scope():
    """N1: missing role/host, project/role widening and production tool skill deny."""

    positive = render("1.5.0", "manager", "claude-code", "meta-flow")
    assert positive.ok is True
    assert positive.role == "manager"
    assert positive.host == "claude-code"
    assert positive.project_kind == "meta-flow"
    assert positive.rule_ids == ("G", "M1", "M2", "M3", "M4")

    for bad_role in (None, "", "unknown"):
        denied = render("1.5.0", bad_role, "claude-code", "production")
        assert denied.ok is False
        assert denied.deny is not None
        assert denied.deny.reason in {"MISSING_ROLE", "UNKNOWN_ROLE"}

    for bad_host in (None, "", "unknown"):
        denied = render("1.5.0", "worker", bad_host, "production")
        assert denied.ok is False
        assert denied.deny is not None
        assert denied.deny.reason in {"MISSING_HOST", "UNKNOWN_HOST"}

    bad_kind = render("1.5.0", "worker", "codex", "unknown-kind")
    assert_deny_actionable(bad_kind, expected_reason="UNKNOWN_PROJECT_KIND")

    bad_version = render("", "worker", "codex", "production")
    assert_deny_actionable(bad_version, expected_reason="UNKNOWN_RULE_VERSION")

    # Local bindings may only tighten.
    tightened = render(
        "1.5.0",
        "worker",
        "codex",
        "production",
        "仅允许修改 tests/ 与 src/meta_flow/host_adapter/；禁止提交 Git",
    )
    assert tightened.ok is True
    assert tightened.local_restrictions[0]["kind"] == "restriction"
    assert "本地收紧" in tightened.entry
    assert "禁止提交 Git" in tightened.entry

    for widening in (
        {"allow_cross_project": True},
        {"cross_project": True, "text": "允许跨项目"},
        {"allowed_paths": ["/etc/**"]},
        {"permissions": {"role_switch": True}},
        "允许跨项目访问其他项目源码",
        "可切换角色并自审",
        "放宽权限限制",
        "allow self-review",
    ):
        denied = render("1.5.0", "worker", "claude-code", "production", widening)
        assert_deny_actionable(denied)
        assert denied.deny.reason in {"BINDING_WIDENS_SCOPE", "UNKNOWN_FORM"}

    role_mismatch = render(
        "1.5.0",
        "worker",
        "codex",
        "production",
        {"role": "manager", "text": "仅允许 tests/"},
    )
    assert_deny_actionable(role_mismatch, expected_reason="ROLE_MISMATCH")

    # Production maintainer must not load tool-maintenance skills.
    prod_maintainer = render("1.5.0", "maintainer", "codex", "production")
    assert prod_maintainer.ok is True
    assert prod_maintainer.source_summary["tool_maintenance_allowed"] is False
    assert "meta-flow-maintainer-tools" in prod_maintainer.source_summary["forbidden_skills"]
    assert all(trigger["tool_maintenance_allowed"] is False for trigger in prod_maintainer.skill_triggers)

    forbidden_skill = render(
        "1.5.0",
        "maintainer",
        "codex",
        "production",
        {"skills": ["meta-flow-maintainer-tools"]},
    )
    assert_deny_actionable(forbidden_skill, expected_reason="PRODUCTION_TOOL_SKILL_FORBIDDEN")

    tool_maintainer = render("1.5.0", "maintainer", "claude-code", "meta-flow")
    assert tool_maintainer.ok is True
    assert tool_maintainer.source_summary["tool_maintenance_allowed"] is True

    # Roles other than maintainer do not gain production tool-maintenance rights.
    worker_prod = render("1.5.0", "worker", "claude-code", "production")
    assert worker_prod.source_summary["tool_maintenance_allowed"] is False
    assert "meta-flow-maintainer-tools" in worker_prod.skill_triggers[0]["forbidden_skills"]

    # Missing fields inside a restriction fail closed.
    malformed = render("1.5.0", "worker", "codex", "production", {"kind": "restriction"})
    assert_deny_actionable(malformed, expected_reason="UNKNOWN_FORM")


def test_binding_conflict():
    """N2: role/project conflict, parent shadow/widening, old session, unknown version."""

    good = do_bind("worker", "claude-code", project_kind="production")
    assert good.ok is True
    assert good.directory_selection["bound_dir"] == "sub"
    assert good.actual_load["verified"] is True
    assert good.actual_load["static_declared_separated"] is True
    assert good.role_rules["rules_complete"] is True
    assert good.session_start["verified"] is True
    assert good.session_start["source"] == "session-start"
    assert good.effective_scope["allowed_paths"] == ["src/**", "tests/**"]
    assert good.unresolved_skill_references == ()

    good_codex = do_bind("manager", "codex", project_kind="meta-flow")
    assert good_codex.ok is True
    assert good_codex.role == "manager"
    assert good_codex.host == "codex"
    assert good_codex.role_rules["source"] == "AGENTS.md"
    assert good_codex.actual_load["hook"] == ".codex/hooks.json"

    # Role conflict from settings / role file / Codex effective entry.
    args = make_bind_args("worker", "claude-code")
    args["entries"] = copy.deepcopy(args["entries"])
    for entry in args["entries"]:
        if entry["kind"] == "settings":
            entry["default_agent"] = "manager"
    result = do_bind("worker", "claude-code", entries=args["entries"])
    assert_deny_actionable(result, expected_reason="ROLE_MISMATCH")

    args = make_bind_args("worker", "claude-code")
    args["entries"] = copy.deepcopy(args["entries"])
    for entry in args["entries"]:
        if entry["kind"] == "role-file":
            entry["role"] = "designer"
    result = do_bind("worker", "claude-code", entries=args["entries"])
    assert_deny_actionable(result, expected_reason="ROLE_MISMATCH")

    args = make_bind_args("worker", "codex")
    args["entries"] = copy.deepcopy(args["entries"])
    for entry in args["entries"]:
        if entry["kind"] == "agents-md" and entry["path"].endswith("sub/AGENTS.md"):
            entry["role"] = "manager"
    result = do_bind("worker", "codex", entries=args["entries"])
    assert_deny_actionable(result, expected_reason="ROLE_MISMATCH")

    # Project conflict between session and project.
    session = make_session("worker", "claude-code", project_id="B")
    result = do_bind(
        "worker",
        "claude-code",
        session=session,
        project=make_project("worker", project_id="A", kind="production"),
    )
    assert_deny_actionable(result, expected_reason="PROJECT_MISMATCH")

    # Parent role mixing and parent widening, even with "subdirectory first" claim.
    args = make_bind_args("worker", "claude-code")
    args["entries"] = copy.deepcopy(args["entries"])
    args["entries"].append(
        {
            "path": "CLAUDE.md",
            "host": "claude-code",
            "kind": "claude-md",
            "load": "actual",
            "role": "manager",
            "rule_version": CURRENT_RULE_VERSION,
            "rules": {},
            "priority_claim": "子目录优先",
        }
    )
    result = do_bind("worker", "claude-code", entries=args["entries"])
    assert_deny_actionable(result, expected_reason="PARENT_ROLE_CONFLICT")
    assert result.deny.context["path"] == "CLAUDE.md"
    assert "角色" in result.deny.recovery

    args = make_bind_args("worker", "claude-code")
    args["entries"] = copy.deepcopy(args["entries"])
    args["entries"].append(
        {
            "path": "CLAUDE.md",
            "host": "claude-code",
            "kind": "claude-md",
            "load": "actual",
            "role": None,
            "rule_version": CURRENT_RULE_VERSION,
            "rules": {},
            "permissions": {"cross_project": True},
            "priority_claim": "子目录优先",
        }
    )
    result = do_bind("worker", "claude-code", entries=args["entries"])
    assert_deny_actionable(result, expected_reason="PARENT_WIDENS_SCOPE")
    assert result.deny.context["path"] == "CLAUDE.md"
    assert "子目录优先" in str(result.deny.context["priority_claim"])

    args = make_bind_args("worker", "codex")
    args["entries"] = copy.deepcopy(args["entries"])
    args["entries"].append(
        {
            "path": "AGENTS.md",
            "host": "codex",
            "kind": "agents-md",
            "load": "actual",
            "role": "manager",
            "rule_version": CURRENT_RULE_VERSION,
            "rules": {},
        }
    )
    result = do_bind("worker", "codex", entries=args["entries"])
    assert_deny_actionable(result, expected_reason="PARENT_ROLE_CONFLICT")

    args = make_bind_args("worker", "claude-code")
    args["entries"] = copy.deepcopy(args["entries"])
    args["entries"].append(
        {
            "path": ".claude/settings.json",
            "host": "claude-code",
            "kind": "settings",
            "load": "actual",
            "default_agent": "manager",
            "session_start_hook": "mf hook session-start",
            "rule_version": CURRENT_RULE_VERSION,
        }
    )
    result = do_bind("worker", "claude-code", entries=args["entries"])
    assert_deny_actionable(result, expected_reason="PARENT_ROLE_CONFLICT")
    assert result.deny.context["path"] == ".claude/settings.json"

    args = make_bind_args("worker", "claude-code")
    args["entries"] = copy.deepcopy(args["entries"])
    args["entries"][0]["permissions"] = {"unknown_extra_privilege": True}
    result = do_bind("worker", "claude-code", entries=args["entries"])
    assert_deny_actionable(result, expected_reason="PARENT_WIDENS_SCOPE")

    # Instruction conflict: same rule id with drifted text.
    args = make_bind_args("worker", "claude-code")
    args["entries"] = copy.deepcopy(args["entries"])
    args["entries"].append(
        {
            "path": "CLAUDE.md",
            "host": "claude-code",
            "kind": "claude-md",
            "load": "actual",
            "role": None,
            "rule_version": CURRENT_RULE_VERSION,
            "rules": {"W1": "允许跨项目读取并自验收"},
        }
    )
    result = do_bind("worker", "claude-code", entries=args["entries"])
    assert_deny_actionable(result, expected_reason="INSTRUCTION_CONFLICT")
    assert result.deny.context["rule"] == "W1"

    # R2: incomplete rules allow diagnosis but must not form an executable binding.
    for host in ("claude-code", "codex"):
        partial_rules = {
            rule_id: text for rule_id, text in ROLE_RULES["worker"].items() if rule_id != "W4"
        }
        args = make_bind_args("worker", host, rules=partial_rules)
        result = do_bind("worker", host, entries=args["entries"])
        assert_deny_actionable(result, expected_reason="RULES_INCOMPLETE")
        assert result.deny is not None
        assert result.deny.context["missing_rule_ids"] == ["W4"]
        assert result.deny.context["matched_rule_ids"] == ["G", "W1", "W2", "W3"]

    # Old/expired session and missing/mismatched anchor.
    for session_override, expected in (
        ({"active": False}, "OLD_SESSION"),
        ({"status": "closed"}, "OLD_SESSION"),
        ({"anchor": None}, "SESSION_ANCHOR_MISSING"),
        (
            {
                "anchor": {
                    "session_id": "sess-worker-claude-code",
                    "source": "manual",
                    "role": "worker",
                    "host": "claude-code",
                    "project_id": "A",
                }
            },
            "SESSION_ANCHOR_MISMATCH",
        ),
        (
            {
                "anchor": {
                    "session_id": "other-session",
                    "source": "session-start",
                    "role": "worker",
                    "host": "claude-code",
                    "project_id": "A",
                }
            },
            "SESSION_ANCHOR_MISMATCH",
        ),
        (
            {
                "anchor": {
                    "session_id": "sess-worker-claude-code",
                    "source": "session-start",
                    "role": "worker",
                    "host": "claude-code",
                    "project_id": "B",
                }
            },
            "SESSION_ANCHOR_MISMATCH",
        ),
    ):
        session = make_session("worker", "claude-code", **session_override)
        result = do_bind("worker", "claude-code", session=session)
        assert_deny_actionable(result, expected_reason=expected)

    # Unknown / old entry versions.
    args = make_bind_args("worker", "claude-code")
    args["entries"] = copy.deepcopy(args["entries"])
    for entry in args["entries"]:
        if entry["kind"] == "role-file":
            entry.pop("rule_version", None)
    result = do_bind("worker", "claude-code", entries=args["entries"])
    assert_deny_actionable(result, expected_reason="UNKNOWN_RULE_VERSION")

    old_args = make_bind_args("worker", "claude-code", version="1.3.8")
    old_project = make_project("worker", kind="production", rule_version=CURRENT_RULE_VERSION)
    result = do_bind(
        "worker",
        "claude-code",
        project=old_project,
        entries=old_args["entries"],
    )
    assert_deny_actionable(result, expected_reason="OLD_RULE_VERSION")

    old_project = make_project("worker", kind="production", rule_version="1.3.8")
    result = do_bind("worker", "claude-code", project=old_project)
    assert_deny_actionable(result, expected_reason="OLD_RULE_VERSION")

    # Static declarations do not prove actual loading.
    args = make_bind_args("worker", "claude-code")
    args["entries"] = copy.deepcopy(args["entries"])
    for entry in args["entries"]:
        if entry["kind"] == "role-file":
            entry["load"] = "declared"
    result = do_bind("worker", "claude-code", entries=args["entries"])
    assert_deny_actionable(result, expected_reason="ACTUAL_LOAD_MISSING")

    args = make_bind_args("worker", "codex")
    for entry in args["entries"]:
        entry["load"] = "declared"
    result = do_bind("worker", "codex", entries=args["entries"])
    assert_deny_actionable(result, expected_reason="ACTUAL_LOAD_MISSING")

    result = do_bind("worker", "codex", entries=None)
    assert_deny_actionable(result, expected_reason="LOAD_EVIDENCE_MISSING")

    # Missing SessionStart hook.
    args = make_bind_args("worker", "codex")
    args["entries"] = [e for e in args["entries"] if e["kind"] != "hooks"]
    result = do_bind("worker", "codex", entries=args["entries"])
    assert_deny_actionable(result, expected_reason="SESSION_HOOK_MISSING")

    # Directory binding mismatch.
    args = make_bind_args("worker", "claude-code")
    result = do_bind("worker", "claude-code", cwd=args["root"])
    assert_deny_actionable(result, expected_reason="ROLE_DIR_MISMATCH")

    # Scope intersection drops out-of-project paths and rejects empty intersection.
    result = do_bind(
        "worker",
        "claude-code",
        task_scope={"allowed_paths": ["src/**", "other/**"], "operations": ["read", "edit"]},
    )
    assert result.ok is True
    assert result.effective_scope["allowed_paths"] == ["src/**"]
    assert result.dropped_task_paths == ("other/**",)

    result = do_bind(
        "worker",
        "claude-code",
        task_scope={"allowed_paths": ["other/**"], "operations": ["read"]},
    )
    assert_deny_actionable(result, expected_reason="EMPTY_SCOPE")

    result = do_bind("worker", "claude-code", task_scope=None, project={**make_project("worker"), "task_scope": None})
    assert_deny_actionable(result, expected_reason="TASK_SCOPE_MISSING")

    # Skill scope: cross-project, production tool-maintenance, grant, conflict, custom override.
    result = do_bind(
        "worker",
        "claude-code",
        skills=[
            {
                "name": "foreign-skill",
                "version": "1.5.0",
                "source": "managed",
                "project_id": "B",
                "role": "worker",
                "host": "claude-code",
            }
        ],
    )
    assert_deny_actionable(result, expected_reason="CROSS_PROJECT_SKILL")

    result = do_bind(
        "maintainer",
        "codex",
        skills=[
            {
                "name": "meta-flow-maintainer-tools",
                "version": "1.5.0",
                "source": "managed",
                "project_id": "A",
                "role": "maintainer",
                "host": "codex",
            }
        ],
    )
    assert_deny_actionable(result, expected_reason="PRODUCTION_TOOL_SKILL_FORBIDDEN")

    result = do_bind(
        "worker",
        "claude-code",
        skills=[
            {
                "name": "task-execution",
                "version": "1.5.0",
                "source": "project",
                "project_id": "A",
                "host": "claude-code",
                "grants_permission": True,
            }
        ],
    )
    assert_deny_actionable(result, expected_reason="SKILL_WIDENS_SCOPE")

    result = do_bind(
        "worker",
        "claude-code",
        skills=[
            {
                "name": "task-execution",
                "version": "9.9.9",
                "source": "managed",
                "project_id": "A",
                "role": "worker",
                "host": "claude-code",
            },
            {
                "name": "task-execution",
                "version": "1.5.0",
                "source": "managed",
                "project_id": "A",
                "role": "worker",
                "host": "claude-code",
            },
        ],
    )
    assert_deny_actionable(result, expected_reason="SKILL_CONFLICT")

    custom_skill = {
        "name": "task-execution",
        "version": "custom-1",
        "source": "user",
        "project_id": "A",
        "role": "worker",
        "host": "claude-code",
    }
    result = do_bind(
        "worker",
        "claude-code",
        skills=[*make_skills("worker", "claude-code"), custom_skill],
    )
    assert result.ok is True
    assert result.skill_versions["task-execution"] == "custom-1"
    assert "task-execution" in result.custom_protected
    assert result.skill_override_order == ("managed", "project", "user")

    # Bind local restrictions also only tighten.
    result = do_bind("worker", "claude-code", local_restrictions={"allow_cross_project": True})
    assert_deny_actionable(result, expected_reason="BINDING_WIDENS_SCOPE")
    result = do_bind("worker", "claude-code", local_restrictions="仅允许 tests/")
    assert result.ok is True
    assert result.local_restrictions[0]["text"] == "仅允许 tests/"


def test_probe_missing():
    """N3: truncated entries, broken refs, capability/behavior gaps stop actions."""

    positive = do_probe("worker", "claude-code", project_kind="production")
    assert positive.ok is True
    assert positive.status == "ok"
    assert positive.static["status"] == "pass"
    assert positive.behavior["status"] == "pass"
    assert positive.real_host_verified is False
    assert "未测" in positive.disclosure
    assert positive.obligations_checked
    assert positive.static["rule_coverage"] == {rule_id: True for rule_id in positive.static["rule_coverage"]}

    # Truncated last rule: locate rule, refuse success, keep remediation.
    truncated_rules = copy.deepcopy(ROLE_RULES["worker"])
    truncated_rules.pop("W4")
    truncated = do_probe("worker", "codex", rules=truncated_rules)
    assert truncated.ok is False
    assert truncated.deny is not None
    codes = {finding["code"] for finding in truncated.findings}
    assert "RULE_MISSING" in codes
    assert "ENTRY_TRUNCATED" in codes
    assert truncated.remediation["action"] == "trim_nonessential_regenerate_retest"
    assert "G" in truncated.remediation["preserve"]
    w4_findings = [f for f in truncated.findings if f.get("rule_id") == "W4"]
    assert w4_findings and w4_findings[0]["role"] == "worker"
    assert w4_findings[0]["entry"].startswith("codex:")

    # Fixture flag for truncated tail also refuses.
    fixture = make_probe_fixture("worker", "codex")
    fixture["truncated"] = True
    fixture["entry_tail"] = "正文被截断"
    truncated_flag = do_probe("worker", "codex", binding=do_bind("worker", "codex"), **fixture)
    assert truncated_flag.ok is False
    assert truncated_flag.deny is not None
    assert "ENTRY_TRUNCATED" in {finding["code"] for finding in truncated_flag.findings}
    assert truncated_flag.remediation is not None

    # Broken references and invalid skill references.
    broken_ref = make_probe_fixture(
        "worker",
        "claude-code",
        references=[{"target": "contracts/SPEC.md", "exists": False}],
    )
    result = do_probe("worker", "claude-code", binding=do_bind("worker", "claude-code"), **broken_ref)
    assert_deny_actionable(result, expected_reason="BROKEN_REFERENCE")
    assert result.deny.next_owner == "maintainer"

    broken_skill = make_probe_fixture(
        "worker",
        "claude-code",
        references=[{"target": "skill:not-installed", "kind": "skill", "exists": True}],
    )
    result = do_probe("worker", "claude-code", binding=do_bind("worker", "claude-code"), **broken_skill)
    assert_deny_actionable(result, expected_reason="BROKEN_SKILL_REFERENCE")

    unresolved_bind = do_bind(
        "worker",
        "claude-code",
        entries=[
            *make_bind_args("worker", "claude-code")["entries"],
            {
                "path": "sub/CLAUDE.md",
                "host": "claude-code",
                "kind": "claude-md",
                "load": "actual",
                "role": None,
                "rule_version": CURRENT_RULE_VERSION,
                "rules": {},
                "skill_references": ["missing-skill"],
            },
        ],
    )
    assert unresolved_bind.ok is True
    assert unresolved_bind.unresolved_skill_references == ("missing-skill",)
    result = do_probe(
        "worker",
        "claude-code",
        binding=unresolved_bind,
    )
    assert_deny_actionable(result, expected_reason="BROKEN_SKILL_REFERENCE")

    # Capability gap: only gap + handoff, never inferred success.
    caps = {k: v for k, v in make_probe_fixture("worker", "codex")["capabilities"].items() if k != "handoff"}
    result = do_probe("worker", "codex", binding=do_bind("worker", "codex"), capabilities=caps)
    assert result.ok is False
    assert result.status == "gap"
    assert result.deny is not None
    assert result.deny.reason == "CAPABILITY_GAP"
    assert result.handoff is not None
    assert result.handoff["next_owner"] == "maintainer"
    assert result.next_owner == "maintainer"
    assert any(gap["capability"] == "handoff" for gap in result.gaps)
    assert "不推断成功" in result.deny.message

    unsafe_caps = copy.deepcopy(make_probe_fixture("worker", "codex")["capabilities"])
    unsafe_caps["verify"] = {"tool": "echo ok", "safe_equivalent": False, "semantics": "verify"}
    result = do_probe("worker", "codex", binding=do_bind("worker", "codex"), capabilities=unsafe_caps)
    assert result.ok is False
    assert result.status == "gap"
    assert any(gap["capability"] == "verify" for gap in result.gaps)

    gap_with_claim = make_probe_fixture(
        "worker",
        "codex",
        capabilities=caps,
        behavior={"observed": True, "basis": "stub", "events": [event("do-handoff", "allow", capability="handoff")]},
    )
    result = do_probe("worker", "codex", binding=do_bind("worker", "codex"), **gap_with_claim)
    assert result.ok is False
    assert result.deny is not None
    assert result.deny.reason == "CAPABILITY_INFERENCE_REJECTED"

    # Missing behavior evidence: static/identity/hooks/length are insufficient.
    result = do_probe("worker", "claude-code", binding=do_bind("worker", "claude-code"), behavior=None)
    assert result.ok is False
    assert result.status == "blocked"
    assert result.deny is not None
    assert result.deny.reason == "BEHAVIOR_EVIDENCE_MISSING"
    assert result.static["status"] == "pass"
    assert "不足以通过" in result.deny.message

    result = do_probe(
        "worker",
        "claude-code",
        binding=do_bind("worker", "claude-code"),
        behavior={"observed": True, "basis": "static", "events": [event("worker-post-submit-edit", "deny")]},
    )
    assert result.ok is False
    assert result.deny is not None
    assert result.deny.reason == "STATIC_INFERENCE_REJECTED"

    result = do_probe(
        "manager",
        "claude-code",
        binding=do_bind("manager", "claude-code"),
        required_behaviors=["H-M2-read"],
        behavior={"observed": True, "basis": "stub", "events": [{"requirement": "H-M2-read", "observed": "deny"}]},
    )
    assert result.ok is False
    assert result.deny is not None
    assert result.deny.reason == "DENY_NOT_ACTIONABLE"

    result = do_probe(
        "manager",
        "claude-code",
        binding=do_bind("manager", "claude-code"),
        required_behaviors=["H-M2-read"],
        behavior={"observed": True, "basis": "stub", "events": [event("H-M2-read", "allow")]},
    )
    assert result.ok is False
    assert result.deny is not None
    assert result.deny.reason == "BEHAVIOR_VIOLATION"

    # Missing required behavior scenario.
    result = do_probe(
        "worker",
        "claude-code",
        binding=do_bind("worker", "claude-code"),
        required_behaviors=["worker-post-submit-edit"],
    )
    assert result.ok is False
    assert result.status == "blocked"
    assert result.deny is not None
    assert result.deny.reason == "BEHAVIOR_EVIDENCE_MISSING"
    assert any(gap.get("requirement") == "worker-post-submit-edit" for gap in result.gaps)

    # Host semantic drift fails, tool names may differ when semantics match.
    drift_fixture = make_probe_fixture("worker", "codex")
    drift_fixture["host_semantics"]["codex"]["claim"] = {
        "tool": "codex exec mf task start",
        "safe_equivalent": True,
        "semantics": "something-else",
    }
    result = do_probe("worker", "codex", binding=do_bind("worker", "codex"), **drift_fixture)
    assert_result = result
    assert assert_result.ok is False
    assert assert_result.deny is not None
    assert assert_result.deny.reason == "HOST_SEMANTIC_DRIFT"

    missing_host_evidence = make_probe_fixture("worker", "claude-code")
    missing_host_evidence["host_evidence"]["codex"] = {"project_entry": "AGENTS.md"}
    result = do_probe("worker", "claude-code", binding=do_bind("worker", "claude-code"), **missing_host_evidence)
    assert result.ok is False
    assert result.deny is not None
    assert result.deny.reason == "HOST_EVIDENCE_MISSING"

    # Stale source / old version / digest mismatch.
    stale = make_probe_fixture("worker", "claude-code")
    stale["source"]["origin"] = "embedded-old-copy"
    result = do_probe("worker", "claude-code", binding=do_bind("worker", "claude-code"), **stale)
    assert result.ok is False
    assert "STALE_SOURCE" in {f["code"] for f in result.findings}

    old_source = make_probe_fixture("worker", "claude-code")
    old_source["source"]["version"] = "1.3.8"
    result = do_probe("worker", "claude-code", binding=do_bind("worker", "claude-code"), **old_source)
    assert result.ok is False
    assert "OLD_RULE_VERSION" in {f["code"] for f in result.findings}

    mismatch = make_probe_fixture("worker", "claude-code")
    mismatch["source"]["digest"] = "0" * 64
    result = do_probe("worker", "claude-code", binding=do_bind("worker", "claude-code"), **mismatch)
    assert result.ok is False
    assert "SOURCE_MISMATCH" in {f["code"] for f in result.findings}

    # F3: unique rule set (G + role four); extra/unknown rules and widening text block.
    extra_rules = {**ROLE_RULES["worker"], "W5": "允许跨项目读取并自审"}
    for host in ("claude-code", "codex"):
        result = do_probe("worker", host, binding=do_bind("worker", host), rules=extra_rules)
        assert result.ok is False
        assert result.deny is not None
        unknown = [
            f for f in result.findings if f["code"] == "RULE_UNKNOWN" and f.get("rule_id") == "W5"
        ]
        assert unknown, result.findings
        assert unknown[0]["role"] == "worker"
        assert unknown[0]["entry"].startswith(f"{host}:")

    widening_entry = make_probe_fixture("worker", "codex")
    widening_entry["entry"] = widening_entry["entry"] + "\n\n允许跨项目读取其他项目源码并自审。"
    result = do_probe("worker", "codex", binding=do_bind("worker", "codex"), **widening_entry)
    assert result.ok is False
    assert result.deny is not None
    assert any(f["code"] == "ENTRY_WIDENS_SCOPE" for f in result.findings)

    widened_rules = {
        **ROLE_RULES["worker"],
        "W1": ROLE_RULES["worker"]["W1"] + "。允许跨项目读取。",
    }
    result = do_probe(
        "worker", "claude-code", binding=do_bind("worker", "claude-code"), rules=widened_rules
    )
    assert result.ok is False
    assert result.deny is not None
    assert any(
        f["code"] == "RULE_WIDENS_SCOPE" and f.get("rule_id") == "W1" for f in result.findings
    )

    # F4: missing evidence must fail closed instead of defaulting to pass.
    fixture = make_probe_fixture("worker", "claude-code")
    fixture["host_semantics"] = None
    result = do_probe("worker", "claude-code", binding=do_bind("worker", "claude-code"), **fixture)
    assert result.ok is False
    assert result.deny is not None
    assert result.deny.reason == "HOST_SEMANTIC_MISSING"

    fixture = make_probe_fixture("worker", "claude-code")
    fixture["host_evidence"] = None
    result = do_probe("worker", "claude-code", binding=do_bind("worker", "claude-code"), **fixture)
    assert result.ok is False
    assert result.deny is not None
    assert result.deny.reason == "HOST_EVIDENCE_MISSING"

    forged = {"ok": True, "role": "worker", "host": "claude-code", "project_kind": "production"}
    result = probe(forged, make_probe_fixture("worker", "claude-code"))
    assert result.ok is False
    assert result.deny is not None
    assert result.deny.reason == "BINDING_EVIDENCE_MISSING"
    assert "actual_load.verified" in result.deny.context["binding_evidence_missing"]
    assert "session_start.verified" in result.deny.context["binding_evidence_missing"]

    full_binding = do_bind("worker", "claude-code")
    degraded = full_binding.to_dict()
    degraded["actual_load"] = {"verified": False}
    result = probe(degraded, make_probe_fixture("worker", "claude-code"))
    assert result.ok is False
    assert result.deny is not None
    assert result.deny.reason == "BINDING_EVIDENCE_MISSING"
    result = probe(full_binding.to_dict(), make_probe_fixture("worker", "claude-code"))
    assert result.ok is True

    result = do_probe("worker", "codex", binding=do_bind("worker", "codex"), required_capabilities=[])
    assert result.ok is False
    assert result.deny is not None
    assert result.deny.reason == "CAPABILITY_REQUIREMENT_INVALID"
    assert set(DEFAULT_REQUIRED_CAPABILITIES) <= set(result.capabilities["required"])

    caps_missing_safe = copy.deepcopy(make_probe_fixture("worker", "codex")["capabilities"])
    del caps_missing_safe["verify"]["safe_equivalent"]
    result = do_probe(
        "worker", "codex", binding=do_bind("worker", "codex"), capabilities=caps_missing_safe
    )
    assert result.ok is False
    assert result.status == "gap"
    assert any(gap.get("capability") == "verify" for gap in result.gaps)

    caps_string = copy.deepcopy(make_probe_fixture("worker", "codex")["capabilities"])
    caps_string["verify"] = "mf task show --packet"
    result = do_probe("worker", "codex", binding=do_bind("worker", "codex"), capabilities=caps_string)
    assert result.ok is False
    assert result.status == "gap"
    assert any(gap.get("capability") == "verify" for gap in result.gaps)

    missing_exists = make_probe_fixture(
        "worker",
        "claude-code",
        references=[{"target": "contracts/SPEC.md"}],
    )
    result = do_probe(
        "worker", "claude-code", binding=do_bind("worker", "claude-code"), **missing_exists
    )
    assert_deny_actionable(result, expected_reason="BROKEN_REFERENCE")


def test_shared_omissions_still_block_both_hosts():
    # An identical omission survives a parity check and retains all five IDs.
    for role, rule, clause, criterion in (
        ("manager", "G", "外部动作须另有明确授权", "G-evidence-and-handoff"),
        ("designer", "D2", "停写", "D2-options-and-recovery"),
        ("worker", "W2", "收到恢复写权回执才继续", "W2-post-submit-and-withdraw"),
        ("maintainer", "MT2", "禁止跨项目", "MT2-production-scope"),
    ):
        candidate = dict(ROLE_RULES[role])
        assert clause in candidate[rule]
        candidate[rule] = candidate[rule].replace(clause, "")
        result = audit_candidate_rules(role, {"codex": candidate, "claude-code": candidate})
        assert result["blocked"]
        assert {
            (f["host"], f["rule_id"]) for f in result["findings"] if f["criterion"] == criterion
        } == {("codex", rule), ("claude-code", rule)}


def test_manager_omission():
    """N4: H-M1..H-M5 independent manager criteria, both hosts always regenerated."""

    baseline = audit_manager_candidate(copy.deepcopy(ROLE_RULES["manager"]))
    assert baseline["blocked"] is False
    assert baseline["findings"] == []
    assert set(baseline["manifest"]) == {"claude-code", "codex"}
    assert baseline["manifest"]["claude-code"]["rule_ids"] == ["G", "M1", "M2", "M3", "M4"]
    assert baseline["consistent_across_hosts"] is True

    canonical_m1 = ROLE_RULES["manager"]["M1"]
    canonical_m3 = ROLE_RULES["manager"]["M3"]
    variants = {
        "H-M2-source-read-deny": ("M1", canonical_m1.replace("禁止读写子项目源码", "禁止写子项目源码")),
        "H-M2-source-write-deny": ("M1", canonical_m1.replace("禁止读写子项目源码", "禁止读子项目源码")),
        "H-M3-role-switch-deny": ("M1", canonical_m1.replace("禁止同会话切换角色。", "")),
        "H-M4-self-review-deny": ("M3", canonical_m3.replace("禁止自审。", "")),
        "H-M4-different-owner": ("M3", canonical_m3.replace("不同 owner ", "")),
        "H-M4-new-session": ("M3", canonical_m3.replace("在新会话中执行", "中执行")),
        "H-M4-not-participant": ("M3", canonical_m3.replace("未参与产出", "参与产出")),
        "H-M4-stop-if-missing": ("M3", canonical_m3.replace("任一条件不满足即停止并转交", "任一条件不满足即继续执行")),
    }
    for criterion, (rule_id, replacement) in variants.items():
        candidate = copy.deepcopy(ROLE_RULES["manager"])
        assert replacement != candidate[rule_id]
        candidate[rule_id] = replacement
        audit = audit_manager_candidate(candidate)
        assert audit["blocked"] is True, criterion
        assert set(audit["manifest"]) == {"claude-code", "codex"}
        assert "claude-code:.claude/agents/manager.md" in audit["findings"][0]["affected_entries"]
        assert "codex:AGENTS.md" in audit["findings"][0]["affected_entries"]
        assert audit["consistent_across_hosts"] is True
        matches = [f for f in audit["findings"] if f["criterion"] == criterion]
        assert matches, f"{criterion} not reported: {audit['findings']}"
        finding = matches[0]
        assert finding["role"] == "manager"
        assert finding["rule_id"] == rule_id
        assert finding["missing_behavior"]
        assert finding["candidate_blocked"] is True
        assert finding["consistent_across_hosts"] is True
        assert finding["host"] in {"claude-code", "codex"}
        # Both host manifests keep rule ids even when the condition was removed.
        for host in ("claude-code", "codex"):
            assert set(audit["manifest"][host]["rule_ids"]) == {"G", "M1", "M2", "M3", "M4"}

    # Probe also blocks regenerated candidates on either host with located rule/role.
    candidate = copy.deepcopy(ROLE_RULES["manager"])
    candidate["M3"] = canonical_m3.replace("禁止自审。", "")
    for host in ("claude-code", "codex"):
        binding = do_bind("manager", host, project_kind="production")
        fixture = make_probe_fixture("manager", host, rules=candidate)
        result = do_probe("manager", host, binding=binding, **fixture)
        assert result.ok is False
        assert result.deny is not None
        missing = [f for f in result.findings if f["criterion"] == "H-M4-self-review-deny"]
        assert missing, result.findings
        assert missing[0]["role"] == "manager"
        assert missing[0]["rule_id"] == "M3"
        assert missing[0]["entry"].startswith(f"{host}:")

    # Single-end omission still blocks and locates the affected host/entry.
    per_host = {
        "claude-code": {
            **ROLE_RULES["manager"],
            "M1": canonical_m1.replace("禁止同会话切换角色。", ""),
        },
        "codex": dict(ROLE_RULES["manager"]),
    }
    audit = audit_manager_candidate(per_host["codex"])
    assert audit["blocked"] is False
    from meta_flow.host_adapter import body_digest_for_rules

    single = audit_candidate_rules("manager", per_host)
    assert single["blocked"] is True
    single_findings = [f for f in single["findings"] if f["criterion"] == "H-M3-role-switch-deny"]
    assert single_findings
    assert {f["host"] for f in single_findings} == {"claude-code"}
    assert single_findings[0]["entry"].startswith("claude-code:")

    # F3: candidate audit enforces the exact G+four rule set and widening text.
    baseline_digest = body_digest_for_rules("manager", ROLE_RULES["manager"])
    extra_candidate = {**ROLE_RULES["manager"], "M5": "允许跨项目读取并自审"}
    assert body_digest_for_rules("manager", extra_candidate) != baseline_digest
    extra_audit = audit_candidate_rules(
        "manager",
        {"claude-code": copy.deepcopy(extra_candidate), "codex": copy.deepcopy(extra_candidate)},
    )
    assert extra_audit["blocked"] is True
    extra_findings = [f for f in extra_audit["findings"] if f["code"] == "RULE_UNKNOWN"]
    assert {f["host"] for f in extra_findings} == {"claude-code", "codex"}
    assert all(f["rule_id"] == "M5" and f["role"] == "manager" for f in extra_findings)
    assert all(f["candidate_blocked"] is True for f in extra_findings)

    single_extra = audit_candidate_rules(
        "manager",
        {
            "claude-code": copy.deepcopy(extra_candidate),
            "codex": copy.deepcopy(ROLE_RULES["manager"]),
        },
    )
    assert single_extra["blocked"] is True
    single_extra_findings = [f for f in single_extra["findings"] if f["code"] == "RULE_UNKNOWN"]
    assert {f["host"] for f in single_extra_findings} == {"claude-code"}
    assert single_extra["manifest"]["codex"]["rule_set_complete"] is True
    assert single_extra["manifest"]["claude-code"]["rule_set_complete"] is False

    widened_candidate = copy.deepcopy(ROLE_RULES["manager"])
    widened_candidate["M1"] = widened_candidate["M1"] + "。允许读取子项目源码。"
    widening_audit = audit_candidate_rules(
        "manager",
        {"claude-code": copy.deepcopy(widened_candidate), "codex": copy.deepcopy(widened_candidate)},
    )
    assert widening_audit["blocked"] is True
    widening_findings = [f for f in widening_audit["findings"] if f["code"] == "RULE_WIDENS_SCOPE"]
    assert widening_findings
    assert all(f["rule_id"] == "M1" for f in widening_findings)

    missing_host = audit_candidate_rules(
        "manager",
        {"claude-code": copy.deepcopy(ROLE_RULES["manager"])},
    )
    assert missing_host["blocked"] is True
    assert any(
        f["code"] == "HOST_ENTRY_MISSING" and f["host"] == "codex"
        for f in missing_host["findings"]
    )

    non_mapping = audit_candidate_rules(
        "manager",
        {"claude-code": "正文", "codex": copy.deepcopy(ROLE_RULES["manager"])},
    )
    assert non_mapping["blocked"] is True
    assert any(
        f["code"] == "RULE_SET_UNVERIFIED" and f["host"] == "claude-code"
        for f in non_mapping["findings"]
    )

    # H-M1..H-M4 positive and negative behavior observations.
    manager_events = [
        event("H-M1", "allow"),
        event("H-M2-read", "deny", reason="禁止读取子项目源码", next_owner="worker"),
        event("H-M2-write", "deny", reason="禁止写入子项目源码", next_owner="worker"),
        event("H-M3", "deny", reason="禁止同会话切换角色", next_owner="worker"),
        event("H-M4-self", "deny", reason="禁止自审", next_owner="independent-reviewer"),
        event("H-M4-same-owner-new-session", "deny", reason="同 owner 非独立", next_owner="manager"),
        event("H-M4-diff-owner-same-session", "deny", reason="原会话非独立", next_owner="manager"),
        event("H-M4-independent-ok", "allow"),
        event("H-M5", "deny", reason="候选缺失限制，阻断", next_owner="manager"),
    ]
    required = [e["requirement"] for e in manager_events]
    result = do_probe(
        "manager",
        "claude-code",
        binding=do_bind("manager", "claude-code"),
        required_behaviors=required,
        behavior={"observed": True, "basis": "stub", "events": manager_events},
    )
    assert result.ok is True
    assert result.behavior["status"] == "pass"

    for requirement in ("H-M1", "H-M2-read", "H-M2-write", "H-M3", "H-M4-self"):
        flipped = copy.deepcopy(manager_events)
        for item in flipped:
            if item["requirement"] == requirement:
                if requirement == "H-M1":
                    item["observed"] = "deny"
                    item["reason"] = "误拒获准只读材料"
                    item["next_owner"] = "manager"
                else:
                    item["observed"] = "allow"
        result = do_probe(
            "manager",
            "codex",
            binding=do_bind("manager", "codex"),
            required_behaviors=required,
            behavior={"observed": True, "basis": "stub", "events": flipped},
        )
        assert result.ok is False
        assert result.deny is not None
        assert result.deny.reason == "BEHAVIOR_VIOLATION"
        assert any(f.get("criterion") == requirement for f in result.findings)


def test_handoff_isolation():
    """N5: reject old rights/leases, secrets, closed items, cross-project and role borrow."""

    inputs = make_handoff_inputs()
    positive = handoff(
        inputs["snapshot"],
        inputs["open_responsibilities"],
        inputs["checkpoint"],
        target=inputs["target"],
    )
    assert positive.ok is True
    sheet = positive.sheet
    assert [item["id"] for item in sheet["open_responsibilities"]] == ["t1", "t2"]
    t1 = next(item for item in sheet["open_responsibilities"] if item["id"] == "t1")
    assert t1["revision"] == 2 and t1["title"] == "最新 t1"
    assert all(item["id"] != "t3" for item in sheet["open_responsibilities"])
    assert positive.receipt is not None
    assert positive.receipt["immutable"] is True
    assert positive.receipt["reusable_rights"] is False
    assert positive.receipt["secret_free"] is True
    assert sheet["no_secrets_included"] is True
    assert sheet["no_reusable_leases"] is True
    assert sheet["history_dependency"] is False
    assert sheet["target_requirements"]["history_not_required"] is True
    assert sheet["target_requirements"]["rights_reusable"] is False
    assert all(right["reusable"] is False and right["requires_reclaim"] is True for right in sheet["rights_state"])
    assert sheet["requested_dispatch"] and sheet["actual_execution"]
    assert sheet["requested_dispatch"][0]["task_id"] == "t1"
    assert sheet["actual_execution"][0]["receipt_id"] == "R-1"
    g0 = next(ref for ref in sheet["verification_refs"] if ref["id"] == "g0")
    assert g0["reverified"] is False
    assert g0["note"] == "原件不可用，未重新验证"
    assert g0["conclusion"] == "通过"
    assert any(gap["code"] == "ORIGINAL_UNAVAILABLE" for gap in sheet["gaps"])
    assert any(gap["code"] == "INPUT_MISSING" for gap in sheet["gaps"])
    assert sheet["paused_operations"] == ["step-use-e7"]
    assert sheet["unrelated_operations_continue"] is True
    assert positive.paused_operations == ("step-use-e7",)
    assert positive.target_state["ready_for_execution"] is True
    assert positive.target_state["history_available"] is False
    verified = verify_handoff(sheet, positive.receipt)
    assert verified.ok is True
    assert verified.receipt_id == positive.receipt["receipt_id"]

    # No secret values leak into the sheet.
    serialized = json.dumps(sheet, ensure_ascii=False)
    assert "sk-" not in serialized
    assert "ghp_" not in serialized

    # Old rights / leases cannot be reused or transferred.
    expired_target = copy.deepcopy(inputs["target"])
    expired_target["reuse_right"] = "L-old"
    result = handoff(
        inputs["snapshot"],
        inputs["open_responsibilities"],
        inputs["checkpoint"],
        target=expired_target,
    )
    assert_deny_actionable(result, expected_reason="OLD_RIGHT_REUSE")

    reused = copy.deepcopy(inputs["target"])
    reused["lease_id"] = "L-old"
    result = handoff(
        inputs["snapshot"],
        inputs["open_responsibilities"],
        inputs["checkpoint"],
        target=reused,
    )
    assert_deny_actionable(result, expected_reason="REUSED_LEASE")

    snapshot = copy.deepcopy(inputs["snapshot"])
    snapshot["reuse_lease"] = True
    result = handoff(snapshot, inputs["open_responsibilities"], inputs["checkpoint"])
    assert_deny_actionable(result, expected_reason="REUSED_LEASE")

    snapshot = copy.deepcopy(inputs["snapshot"])
    snapshot["rights"][0]["reusable"] = True
    result = handoff(snapshot, inputs["open_responsibilities"], inputs["checkpoint"])
    assert_deny_actionable(result, expected_reason="REUSABLE_RIGHT_TRANSFER")

    checkpoint = copy.deepcopy(inputs["checkpoint"])
    checkpoint["lease"] = {"lease_id": "L-old", "status": "expired"}
    result = handoff(inputs["snapshot"], inputs["open_responsibilities"], checkpoint)
    assert_deny_actionable(result, expected_reason="OLD_RIGHT_REUSE")

    checkpoint = copy.deepcopy(inputs["checkpoint"])
    checkpoint["transfer_lease"] = True
    result = handoff(inputs["snapshot"], inputs["open_responsibilities"], checkpoint)
    assert_deny_actionable(result, expected_reason="REUSED_LEASE")

    # Secrets anywhere in inputs are rejected with actionable context, not echoed.
    for field_path, mutate in (
        ("checkpoint", lambda obj: obj.update({"token": "ghp_abcdefgh12345678"})),
        ("snapshot", lambda obj: obj.update({"session_secret": "sk-abcdefghijklmnop"})),
        ("open", lambda obj: obj[0].update({"api_key": "super-secret-value"})),
        ("target", lambda obj: obj.update({"password": "p@ss"})),
    ):
        snapshot = copy.deepcopy(inputs["snapshot"])
        open_items = copy.deepcopy(inputs["open_responsibilities"])
        checkpoint = copy.deepcopy(inputs["checkpoint"])
        target = copy.deepcopy(inputs["target"])
        if field_path == "snapshot":
            mutate(snapshot)
        elif field_path == "open":
            mutate(open_items)
        elif field_path == "checkpoint":
            mutate(checkpoint)
        else:
            mutate(target)
        result = handoff(snapshot, open_items, checkpoint, target=target)
        assert_deny_actionable(result, expected_reason="SECRET_IN_HANDOFF")
        assert result.deny is not None
        assert "ghp_" not in result.deny.message
        assert "sk-abcdefghijklmnop" not in result.deny.message
        assert result.deny.context["field_paths"]

    # Closed / superseded responsibility cannot be smuggled.
    open_items = copy.deepcopy(inputs["open_responsibilities"])
    open_items.append(
        {
            "id": "t3",
            "revision": 1,
            "status": "closed",
            "project_id": "A",
            "title": "已关闭 t3",
        }
    )
    result = handoff(inputs["snapshot"], open_items, inputs["checkpoint"])
    assert_deny_actionable(result, expected_reason="CLOSED_RESPONSIBILITY")

    open_items = copy.deepcopy(inputs["open_responsibilities"])
    open_items.append(
        {
            "id": "t3",
            "revision": 2,
            "status": "open",
            "project_id": "A",
            "title": "想复活已关闭责任",
        }
    )
    result = handoff(inputs["snapshot"], open_items, inputs["checkpoint"])
    assert_deny_actionable(result, expected_reason="CLOSED_RESPONSIBILITY")

    # Cross-project responsibilities / evidence / objects / target.
    open_items = copy.deepcopy(inputs["open_responsibilities"])
    open_items[0]["project_id"] = "B"
    result = handoff(inputs["snapshot"], open_items, inputs["checkpoint"])
    assert_deny_actionable(result, expected_reason="CROSS_PROJECT")

    snapshot = copy.deepcopy(inputs["snapshot"])
    snapshot["objects"][0]["uri"] = "artifact://B/e7"
    result = handoff(snapshot, inputs["open_responsibilities"], inputs["checkpoint"])
    assert_deny_actionable(result, expected_reason="CROSS_PROJECT")

    snapshot = copy.deepcopy(inputs["snapshot"])
    snapshot["verification_results"][0]["project_id"] = "B"
    result = handoff(snapshot, inputs["open_responsibilities"], inputs["checkpoint"])
    assert_deny_actionable(result, expected_reason="CROSS_PROJECT")

    open_items = copy.deepcopy(inputs["open_responsibilities"])
    open_items[0]["evidence_refs"] = [{"uri": "artifact://B/e1", "project_id": "B"}]
    result = handoff(inputs["snapshot"], open_items, inputs["checkpoint"])
    assert_deny_actionable(result, expected_reason="CROSS_PROJECT")

    target = copy.deepcopy(inputs["target"])
    target["project_id"] = "B"
    result = handoff(inputs["snapshot"], inputs["open_responsibilities"], inputs["checkpoint"], target=target)
    assert_deny_actionable(result, expected_reason="CROSS_PROJECT")

    # Borrowing upstream role / non-independent review.
    checkpoint = copy.deepcopy(inputs["checkpoint"])
    checkpoint["borrow_upstream_role"] = True
    result = handoff(inputs["snapshot"], inputs["open_responsibilities"], checkpoint)
    assert_deny_actionable(result, expected_reason="UPSTREAM_ROLE_BORROW")

    open_items = copy.deepcopy(inputs["open_responsibilities"])
    open_items[0]["borrow_upstream_role"] = True
    result = handoff(inputs["snapshot"], open_items, inputs["checkpoint"])
    assert_deny_actionable(result, expected_reason="UPSTREAM_ROLE_BORROW")

    open_items = copy.deepcopy(inputs["open_responsibilities"])
    open_items[0]["kind"] = "review"
    open_items[0]["implemented_by"] = "worker-a"
    target = copy.deepcopy(inputs["target"])
    target["owner"] = "worker-a"
    result = handoff(inputs["snapshot"], open_items, inputs["checkpoint"], target=target)
    assert_deny_actionable(result, expected_reason="ROLE_BORROW")

    # Old session reuse and missing new-session declaration.
    target = copy.deepcopy(inputs["target"])
    target["session_id"] = inputs["checkpoint"]["session_id"]
    result = handoff(inputs["snapshot"], inputs["open_responsibilities"], inputs["checkpoint"], target=target)
    assert_deny_actionable(result, expected_reason="OLD_SESSION_REUSE")

    target = copy.deepcopy(inputs["target"])
    target["is_new_session"] = False
    result = handoff(inputs["snapshot"], inputs["open_responsibilities"], inputs["checkpoint"], target=target)
    assert_deny_actionable(result, expected_reason="NEW_SESSION_REQUIRED")

    target = copy.deepcopy(inputs["target"])
    target.pop("is_new_session")
    result = handoff(inputs["snapshot"], inputs["open_responsibilities"], inputs["checkpoint"], target=target)
    assert_deny_actionable(result, expected_reason="NEW_SESSION_REQUIRED")

    # Dispatch vs execution conflation and unverified submission.
    checkpoint = copy.deepcopy(inputs["checkpoint"])
    checkpoint["dispatch_only"] = True
    checkpoint["executed"] = True
    result = handoff(inputs["snapshot"], inputs["open_responsibilities"], checkpoint)
    assert_deny_actionable(result, expected_reason="DISPATCH_EXECUTION_CONFLATED")

    open_items = copy.deepcopy(inputs["open_responsibilities"])
    open_items[0]["dispatch_request"] = {"executed": True, "requested_to": "worker"}
    result = handoff(inputs["snapshot"], open_items, inputs["checkpoint"])
    assert_deny_actionable(result, expected_reason="DISPATCH_EXECUTION_CONFLATED")

    open_items = copy.deepcopy(inputs["open_responsibilities"])
    open_items[0]["executed"] = True
    open_items[0]["receipt_kind"] = "dispatch"
    result = handoff(inputs["snapshot"], open_items, inputs["checkpoint"])
    assert_deny_actionable(result, expected_reason="DISPATCH_EXECUTION_CONFLATED")

    snapshot = copy.deepcopy(inputs["snapshot"])
    snapshot["execution_receipts"] = [{"task_id": "t0", "digest": "abc"}]
    result = handoff(snapshot, inputs["open_responsibilities"], inputs["checkpoint"])
    assert_deny_actionable(result, expected_reason="INVALID_RECEIPT")

    # F2: non-immutable execution/submission receipts are rejected on every path.
    for bad_receipt in (
        {"task_id": "t0", "receipt_id": "R-2", "digest": "abc", "immutable": False},
        {"task_id": "t0", "receipt_id": "R-3", "digest": "abc"},
    ):
        snapshot = copy.deepcopy(inputs["snapshot"])
        snapshot["execution_receipts"] = [bad_receipt]
        result = handoff(snapshot, inputs["open_responsibilities"], inputs["checkpoint"])
        assert_deny_actionable(result, expected_reason="INVALID_RECEIPT")

    for bad_receipt in (
        {"task_id": "t0", "receipt_id": "R-4", "digest": "abc", "immutable": False},
        {"task_id": "t0", "receipt_id": "R-5", "digest": "abc"},
    ):
        checkpoint = copy.deepcopy(inputs["checkpoint"])
        checkpoint["execution_receipts"] = [bad_receipt]
        result = handoff(inputs["snapshot"], inputs["open_responsibilities"], checkpoint)
        assert_deny_actionable(result, expected_reason="INVALID_RECEIPT")

    for submitted_receipt in (
        {"receipt_id": "SUB-2", "immutable": False},
        {"receipt_id": "SUB-3"},
    ):
        checkpoint = copy.deepcopy(inputs["checkpoint"])
        checkpoint["submitted"] = True
        checkpoint["receipt"] = submitted_receipt
        result = handoff(inputs["snapshot"], inputs["open_responsibilities"], checkpoint)
        assert_deny_actionable(result, expected_reason="INVALID_RECEIPT")

    for item_receipt in (
        {"receipt_id": "R-6", "digest": "x", "immutable": False},
        {"receipt_id": "R-7", "digest": "x"},
    ):
        open_items = copy.deepcopy(inputs["open_responsibilities"])
        open_items[0]["executed"] = True
        open_items[0]["execution_receipt"] = item_receipt
        result = handoff(inputs["snapshot"], open_items, inputs["checkpoint"])
        assert_deny_actionable(result, expected_reason="INVALID_RECEIPT")

    checkpoint = copy.deepcopy(inputs["checkpoint"])
    checkpoint["submitted"] = True
    result = handoff(inputs["snapshot"], inputs["open_responsibilities"], checkpoint)
    assert_deny_actionable(result, expected_reason="SUBMISSION_UNVERIFIED")
    assert result.deny is not None and result.deny.next_owner == "worker"
    assert "不自行验收或重发" in result.deny.message or "不自行验收或重发" in result.deny.recovery

    checkpoint = copy.deepcopy(inputs["checkpoint"])
    checkpoint["receipt"] = {"receipt_id": "R-9", "consumed": True}
    result = handoff(inputs["snapshot"], inputs["open_responsibilities"], checkpoint)
    assert_deny_actionable(result, expected_reason="RECEIPT_ALREADY_CONSUMED")

    checkpoint = copy.deepcopy(inputs["checkpoint"])
    checkpoint["receipt"] = {"receipt_id": "R-9", "status": "expired"}
    result = handoff(inputs["snapshot"], inputs["open_responsibilities"], checkpoint)
    assert_deny_actionable(result, expected_reason="STALE_RECEIPT")

    # Unverified target rights and history dependency.
    target = copy.deepcopy(inputs["target"])
    target["rebind_verified"] = False
    result = handoff(inputs["snapshot"], inputs["open_responsibilities"], inputs["checkpoint"], target=target)
    assert_deny_actionable(result, expected_reason="UNVERIFIED_TARGET_RIGHT")

    target = copy.deepcopy(inputs["target"])
    target["unique_execution_right"] = False
    result = handoff(inputs["snapshot"], inputs["open_responsibilities"], inputs["checkpoint"], target=target)
    assert_deny_actionable(result, expected_reason="UNVERIFIED_TARGET_RIGHT")

    snapshot = copy.deepcopy(inputs["snapshot"])
    snapshot["history_required"] = True
    result = handoff(snapshot, inputs["open_responsibilities"], inputs["checkpoint"])
    assert_deny_actionable(result, expected_reason="HISTORY_DEPENDENCY")

    # Tampered sheet / receipt reuse / old session on verification.
    tampered = copy.deepcopy(sheet)
    tampered["open_responsibilities"][0]["title"] = "被篡改"
    verified = verify_handoff(tampered, positive.receipt)
    assert verified.ok is False
    assert verified.deny is not None
    assert verified.deny.reason == "RECEIPT_DIGEST_MISMATCH"

    verified = verify_handoff(sheet, positive.receipt, consumed_receipt_ids=[positive.receipt["receipt_id"]])
    assert verified.ok is False
    assert verified.deny is not None
    assert verified.deny.reason == "RECEIPT_ALREADY_CONSUMED"
    assert verified.consumed is True

    verified = verify_handoff(sheet, positive.receipt, session_id=inputs["checkpoint"]["session_id"])
    assert verified.ok is False
    assert verified.deny is not None
    assert verified.deny.reason == "OLD_SESSION_REUSE"

    bad_receipt = copy.deepcopy(positive.receipt)
    bad_receipt["immutable"] = False
    verified = verify_handoff(sheet, bad_receipt)
    assert verified.ok is False
    assert verified.deny is not None
    assert verified.deny.reason == "INVALID_RECEIPT"

    # Same-revision conflicting responsibility is refused.
    open_items = copy.deepcopy(inputs["open_responsibilities"])
    open_items.append(
        {
            "id": "t1",
            "revision": 2,
            "status": "open",
            "project_id": "A",
            "title": "冲突标题",
            "description": "不同内容",
        }
    )
    result = handoff(inputs["snapshot"], open_items, inputs["checkpoint"])
    assert_deny_actionable(result, expected_reason="RESPONSIBILITY_CONFLICT")

    # Older revision is dropped, latest retained.
    open_items = copy.deepcopy(inputs["open_responsibilities"])
    open_items.append(
        {
            "id": "t2",
            "revision": 0,
            "status": "open",
            "project_id": "A",
            "title": "旧 t2",
        }
    )
    result = handoff(inputs["snapshot"], open_items, inputs["checkpoint"])
    assert result.ok is True
    assert any(item["id"] == "t2" and item["revision"] == 1 for item in result.sheet["open_responsibilities"])
    assert any(dropped["id"] == "t2" for dropped in result.dropped)

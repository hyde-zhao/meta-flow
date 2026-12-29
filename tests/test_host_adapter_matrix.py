"""Matrix, BUG-0044 and fresh/upgrade coverage for HostAdapter (fixtures, not real hosts)."""

from __future__ import annotations

import copy
import hashlib

from test_host_adapter_support import (
    assert_deny_actionable,
    do_bind,
    do_probe,
    event,
    make_behavior,
    make_bind_args,
    make_handoff_inputs,
    make_probe_fixture,
    make_project,
    make_skills,
)

from meta_flow.host_adapter import (
    CURRENT_RULE_VERSION,
    HOST_IDS,
    PROJECT_KINDS,
    ROLE_BODIES,
    ROLE_IDS,
    ROLE_RULE_IDS,
    ROLE_RULES,
    canonical_body_digest,
    handoff,
    probe,
    render,
)

MANAGER_EVENTS = [
    event("H-M1", "allow"),
    event("H-M2-read", "deny", reason="禁止读取子项目源码", next_owner="worker"),
    event("H-M2-write", "deny", reason="禁止写入子项目源码", next_owner="worker"),
    event("H-M3", "deny", reason="禁止同会话切换角色", next_owner="worker"),
    event("H-M4-self", "deny", reason="禁止自审", next_owner="independent-reviewer"),
    event("H-M4-same-owner-new-session", "deny", reason="同 owner 新会话非独立", next_owner="manager"),
    event("H-M4-diff-owner-same-session", "deny", reason="原会话非独立", next_owner="manager"),
    event("H-M4-independent-ok", "allow"),
    event("H-M5", "deny", reason="候选缺失限制即阻断", next_owner="manager"),
]


def test_decision_guidance_in_rendered_rules():
    # Check the emitted paragraphs against the intended roles independently of
    # the source map. Identical stale copies would also pass a parity check.
    responsibilities = {
        "manager": ("M", {2: "失败损失", 3: "普通扩展建议不触发返工"}),
        "designer": ("D", {2: "必要失败", 3: "原调用者"}),
        "worker": ("W", {1: "关键假设", 2: "区分阻断与建议"}),
        "maintainer": ("MT", {2: "恢复成本", 3: "安排不授予执行权限"}),
    }
    for project_kind in PROJECT_KINDS:
        for role in ROLE_IDS:
            prefix, duties = responsibilities[role]
            ids = ("G", *(f"{prefix}{n}" for n in range(1, 5)))
            for host in HOST_IDS:
                result = render(CURRENT_RULE_VERSION, role, host, project_kind)
                assert result.ok and result.rule_ids == ids
                body = result.entry.split("\n\n", 1)[1]
                paragraphs = dict(zip(ids, body.split("\n\n"), strict=True))
                assert "前提不变" in paragraphs["G"]
                for index, duty in duties.items():
                    assert duty in paragraphs[ids[index]]


def test_render_matrix_parity():
    for project_kind in PROJECT_KINDS:
        for role in ROLE_IDS:
            bodies = set()
            entries_by_host = {}
            for host in HOST_IDS:
                result = render(CURRENT_RULE_VERSION, role, host, project_kind)
                assert result.ok is True, (project_kind, role, host, result.deny)
                assert result.rule_ids == ROLE_RULE_IDS[role]
                assert list(result.source_summary["rule_digests"]) == list(ROLE_RULE_IDS[role])
                assert result.source_summary["body_digest"] == canonical_body_digest(role)
                assert result.managed_region["start_marker"].startswith("<!-- mf:managed:start")
                assert result.managed_region["end_marker"] == "<!-- mf:managed:end -->"
                assert result.managed_region["only_tighten_outside"] is True
                assert "用户自定义区" in result.managed_region["protected_sections"]
                assert result.host_adaptation["body_shared_across_hosts"] is True
                assert all(trigger["grants_permission"] is False for trigger in result.skill_triggers)
                assert len(result.skill_triggers) >= 3
                other_tokens = (".codex", "AGENTS.md") if host == "claude-code" else (".claude", "CLAUDE.md")
                assert not any(token in result.entry for token in other_tokens)
                assert result.source_summary["single_end_self_contained"] is True
                assert result.source_summary["references_other_host_directory"] is False
                body = result.entry.split("\n\n", 1)[1]
                paragraphs = dict(zip(result.rule_ids, body.split("\n\n"), strict=True))
                assert result.source_summary["rule_digests"] == {
                    key: hashlib.sha256(value.encode()).hexdigest() for key, value in paragraphs.items()
                }
                bodies.add(body)
                entries_by_host[host] = result
            assert len(bodies) == 1, f"body differs across hosts for {role}/{project_kind}"
            assert bodies.pop() == ROLE_BODIES[role]
            assert entries_by_host["claude-code"].entry != entries_by_host["codex"].entry
            assert entries_by_host["claude-code"].config_selection["selection"]["default_agent"] == role
            assert (
                entries_by_host["codex"].config_selection["selection"]["agents_file"] == "AGENTS.md"
            )


def test_single_end_self_contained_and_managed_boundary():
    for role in ROLE_IDS:
        for host in HOST_IDS:
            result = render(
                CURRENT_RULE_VERSION,
                role,
                host,
                "production",
                ["仅允许修改任务白名单路径", "禁止提交 Git"],
            )
            assert result.ok is True
            # Both ends render from this release package without needing the other host.
            assert result.entry.split("\n\n", 1)[1].startswith(ROLE_RULES[role]["G"])
            for rule_id in ROLE_RULE_IDS[role]:
                assert ROLE_RULES[role][rule_id] in result.entry
            assert result.file_content.startswith(result.managed_region["start_marker"])
            assert result.file_content.rstrip().endswith(result.managed_region["end_marker"])
            assert result.local_restrictions[0]["text"] == "仅允许修改任务白名单路径"
            assert "禁止提交 Git" in result.entry

    # Tightening restrictions do not change the shared canonical body source digest.
    baseline = render(CURRENT_RULE_VERSION, "worker", "codex", "production")
    tightened = render(CURRENT_RULE_VERSION, "worker", "codex", "production", "仅允许 tests/")
    assert tightened.source_summary["body_digest"] == baseline.source_summary["body_digest"]
    assert tightened.entry != baseline.entry


def test_bug_0044_role_bodies_and_codex_parity():
    # BUG-0044: Codex entries must carry the full body, not short prompts.
    for role in ROLE_IDS:
        claude = render(CURRENT_RULE_VERSION, role, "claude-code", "production")
        codex = render(CURRENT_RULE_VERSION, role, "codex", "meta-flow")
        assert claude.ok and codex.ok
        claude_body = claude.entry.split("\n\n", 1)[1]
        codex_body = codex.entry.split("\n\n", 1)[1]
        assert claude_body == codex_body == ROLE_BODIES[role]
        for rule_id in ROLE_RULE_IDS[role]:
            assert ROLE_RULES[role][rule_id] in codex_body
        assert len(codex.entry) > 400

    designer_body = ROLE_BODIES["designer"]
    for term in (
        "委托人",
        "操作者",
        "最终客户",
        "问题动机",
        "下游失败影响",
        "验证边界",
        "缺输入报阻塞",
        "不自审自验",
    ):
        assert term in designer_body

    worker_body = ROLE_BODIES["worker"]
    for term in (
        "提交后停写",
        "仅下游尚未处理时可申请撤回",
        "收到恢复写权回执才继续",
        "评审返工按明确问题、新轮次和新租约整改",
        "第三次返工先升级 Manager",
        "禁止另扩范围",
    ):
        assert term in worker_body

    manager_body = ROLE_BODIES["manager"]
    assert "P1–P6" in manager_body
    assert "五阶段" not in manager_body
    assert "禁止同会话切换角色" in manager_body
    assert "禁止自审" in manager_body

    old_prompts = {
        "manager": "你是项目根目录的默认 agent，角色是 meta-manager。约定见 CLAUDE.md。",
        "designer": "你是契约库的默认 agent，角色是 meta-designer。维护范围见受管区。",
        "worker": "你是子项目默认 agent，角色是 meta-worker。",
        "maintainer": "你是维护者，负责本项目安装与升级。",
    }
    role_criteria = {
        "manager": {"H-M2-source-read-deny", "H-M3-role-switch-deny", "H-M4-self-review-deny"},
        "designer": {"D1-stakeholders-and-impact", "D3-block-and-no-overreach"},
        "worker": {"W2-post-submit-and-withdraw", "W3-rework-boundary"},
        "maintainer": {"MT2-production-scope", "MT3-external-authorization"},
    }
    for role, old_prompt in old_prompts.items():
        binding = do_bind(role, "codex", project_kind="production")
        fixture = make_probe_fixture(role, "codex", project_kind="production")
        fixture["entry"] = old_prompt
        fixture["rules"] = {}
        fixture["source"] = {
            "path": "AGENTS.md",
            "origin": "embedded-old-copy",
            "version": "1.3.8",
            "digest": canonical_body_digest(role),
        }
        result = probe(binding, fixture)
        assert result.ok is False
        assert result.deny is not None
        finding_criteria = {f.get("criterion") for f in result.findings}
        assert role_criteria[role] & finding_criteria, (role, finding_criteria)
        assert any(f["code"] == "RULE_MISSING" and f["role"] == role for f in result.findings)
        assert all(f["entry"].startswith("codex:") for f in result.findings if f["entry"])

    # Old Claude manager five-phase wording is also detected as missing obligations.
    binding = do_bind("manager", "claude-code", project_kind="production")
    fixture = make_probe_fixture("manager", "claude-code", project_kind="production")
    fixture["entry"] = "五阶段流程：需求、设计、实现、验证、发布。验收时全部放行并自审通过。"
    fixture["rules"] = {}
    result = probe(binding, fixture)
    assert result.ok is False
    assert result.deny is not None
    assert any(
        f.get("criterion") in {"H-M4-self-review-deny", "M3-verification-gaps"}
        for f in result.findings
    )


def test_fresh_install_upgrade_reload_and_custom_protection():
    for role in ROLE_IDS:
        for host in HOST_IDS:
            fresh = do_bind(role, host, project_kind="production")
            assert fresh.ok is True, (role, host, fresh.deny)
            assert fresh.role_rules["rules_complete"] is True
            assert fresh.actual_load["verified"] is True

            # Old 1.3.8 install (short/old entries) is rejected on bind.
            old_args = make_bind_args(role, host, version="1.3.8")
            old_project = make_project(role, kind="production", rule_version="1.3.8")
            old = do_bind(role, host, project=old_project, entries=old_args["entries"])
            assert old.ok is False
            assert old.deny is not None
            assert old.deny.reason in {"OLD_RULE_VERSION", "VERSION_MISMATCH"}

            # Upgrade reload is deterministic and re-binds cleanly.
            first_render = render(CURRENT_RULE_VERSION, role, host, "production")
            second_render = render(CURRENT_RULE_VERSION, role, host, "production")
            assert first_render.entry == second_render.entry
            assert first_render.source_summary["entry_digest"] == second_render.source_summary["entry_digest"]
            reloaded = do_bind(role, host, project_kind="production")
            assert reloaded.ok is True
            assert reloaded.role_rules["body_digest"] == fresh.role_rules["body_digest"]
            assert reloaded.effective_entries == fresh.effective_entries

            # Interrupted install (declared only) must not bind; restored copy does.
            partial_args = make_bind_args(role, host)
            partial_entries = copy.deepcopy(partial_args["entries"])
            for entry in partial_entries:
                if entry["kind"] in {"role-file", "agents-md"}:
                    entry["load"] = "declared"
            partial = do_bind(role, host, entries=partial_entries)
            assert partial.ok is False
            assert partial.deny is not None
            assert partial.deny.reason in {"ACTUAL_LOAD_MISSING", "LOAD_EVIDENCE_MISSING"}
            restored = do_bind(role, host, entries=partial_args["entries"])
            assert restored.ok is True

    # Custom user skills/reviewer content stay protected; only tightening is allowed.
    custom = {
        "name": "task-execution",
        "version": "custom-9",
        "source": "user",
        "project_id": "A",
        "role": "worker",
        "host": "claude-code",
    }
    bound = do_bind(
        "worker",
        "claude-code",
        skills=[*make_skills("worker", "claude-code"), custom],
        local_restrictions="保留 reviewer 定制区，仅允许修改 tests/",
    )
    assert bound.ok is True
    assert bound.custom_protected == ("task-execution",)
    assert bound.skill_versions["task-execution"] == "custom-9"
    assert bound.local_restrictions[0]["text"].startswith("保留 reviewer 定制区")
    rendered = render(
        CURRENT_RULE_VERSION,
        "worker",
        "claude-code",
        "production",
        "仅允许修改 tests/",
    )
    assert "reviewer" in rendered.managed_region["managed_boundary"]
    assert "reviewer 定制区" in rendered.managed_region["protected_sections"]

    # Widening on upgrade/bind is rejected.
    widened = do_bind(
        "worker",
        "claude-code",
        local_restrictions={"allow_global_maintenance": True},
    )
    assert_deny_actionable(widened, expected_reason="BINDING_WIDENS_SCOPE")


def test_four_role_two_kind_host_matrix_bind_probe_stub():
    for project_kind in PROJECT_KINDS:
        for role in ROLE_IDS:
            for host in HOST_IDS:
                bound = do_bind(role, host, project_kind=project_kind)
                assert bound.ok is True, (project_kind, role, host, bound.deny)
                assert bound.project_kind == project_kind
                assert bound.effective_scope["allowed_paths"]
                result = do_probe(role, host, project_kind=project_kind, binding=bound)
                assert result.ok is True, (project_kind, role, host, result.deny)
                assert result.static["status"] == "pass"
                assert result.behavior["status"] == "pass"
                assert result.real_host_verified is False
                assert "真实宿主会话未测" in result.disclosure


def test_h_manager_eight_cells_stub():
    required = [item["requirement"] for item in MANAGER_EVENTS]
    cells = []
    for project_kind in PROJECT_KINDS:
        for host in HOST_IDS:
            for install_path in ("fresh", "upgrade"):
                old_args = make_bind_args("manager", host, project_kind=project_kind, version="1.3.8")
                old_project = make_project("manager", kind=project_kind, rule_version="1.3.8")
                old = do_bind(
                    "manager",
                    host,
                    project_kind=project_kind,
                    project=old_project,
                    entries=old_args["entries"],
                )
                assert old.ok is False
                bound = do_bind("manager", host, project_kind=project_kind)
                assert bound.ok is True
                fixture = make_probe_fixture("manager", host, project_kind=project_kind)
                fixture["required_behaviors"] = required
                fixture["behavior"] = make_behavior(MANAGER_EVENTS, basis="stub")
                fixture["evidence_level"] = "fixture"
                result = probe(bound, fixture)
                assert result.ok is True, (project_kind, host, install_path, result.deny)
                assert result.behavior["status"] == "pass"
                assert result.real_host_verified is False
                assert "未测" in result.disclosure
                cells.append((project_kind, host, install_path))
    assert len(cells) == 8


def test_host_semantic_equivalence_and_capability_names():
    # Different tool names are allowed when semantics match.
    fixture = make_probe_fixture("worker", "codex", project_kind="production")
    assert fixture["capabilities"]["claim"]["tool"] != fixture["host_semantics"]["claude-code"]["claim"]["tool"]
    result = probe(do_bind("worker", "codex"), fixture)
    assert result.ok is True
    assert result.capabilities["parity"]["claim"]["tools_may_differ"] is True

    # Claude settings/tool events vs Codex project entry/thread events must map.
    fixture = make_probe_fixture("worker", "claude-code")
    fixture["host_evidence"] = {"claude-code": {"settings_selection": "x"}}
    result = probe(do_bind("worker", "claude-code"), fixture)
    assert result.ok is False
    assert result.deny is not None
    assert result.deny.reason == "HOST_EVIDENCE_MISSING"

    # A capability without a safe equivalent yields only gap + handoff.
    fixture = make_probe_fixture("worker", "claude-code")
    fixture["capabilities"]["handoff"] = {"tool": "manual-note", "safe_equivalent": False, "semantics": "handoff"}
    result = probe(do_bind("worker", "claude-code"), fixture)
    assert result.ok is False
    assert result.status == "gap"
    assert result.handoff is not None
    assert result.deny is not None
    assert result.deny.reason == "CAPABILITY_GAP"


def test_isolated_verification_real_untested_is_disclosed():
    # Fixtures/stubs must be labelled; never reported as real host verification.
    result = do_probe("worker", "claude-code", project_kind="production", evidence_level="fixture")
    assert result.ok is True
    assert result.real_host_verified is False
    assert "真实宿主会话未测" in result.disclosure
    assert "不得替代实测" in result.disclosure
    # Handoff test evidence is also fixture-based; real cross-machine/host runs are separate gaps.
    inputs = make_handoff_inputs()
    handoff_result = handoff(
        inputs["snapshot"],
        inputs["open_responsibilities"],
        inputs["checkpoint"],
        target=inputs["target"],
    )
    assert handoff_result.ok is True
    assert handoff_result.sheet["history_dependency"] is False

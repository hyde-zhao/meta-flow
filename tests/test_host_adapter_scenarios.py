"""S05-S06, R1-R5 and four-role behavior scenarios for HostAdapter (fixtures/stubs)."""

from __future__ import annotations

import copy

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
    make_session,
    make_skills,
)

from meta_flow.host_adapter import (
    CURRENT_RULE_VERSION,
    ROLE_RULES,
    check_logical_reference,
    handoff,
    probe,
    render,
    verify_handoff,
)


def test_s05_zero_history_handoff():
    inputs = make_handoff_inputs()
    inputs["target"]["machine"] = "PC2"
    inputs["target"]["history_available"] = False
    result = handoff(
        inputs["snapshot"],
        inputs["open_responsibilities"],
        inputs["checkpoint"],
        target=inputs["target"],
    )
    assert result.ok is True
    sheet = result.sheet
    assert sheet["history_dependency"] is False
    assert sheet["target_requirements"]["history_not_required"] is True
    assert sheet["target_requirements"]["must_start_new_session"] is True
    assert sheet["target_requirements"]["must_rebind"] is True
    assert sheet["target_requirements"]["must_verify_unique_execution_right"] is True
    assert sheet["target_requirements"]["target_ready_for_execution"] is True
    assert result.target_state["history_available"] is False
    assert result.target_state["is_new_session"] is True
    assert result.receipt is not None and result.receipt["immutable"] is True

    # Self-contained: open responsibilities, logical evidence refs and gaps only.
    assert [item["id"] for item in sheet["open_responsibilities"]] == ["t1", "t2"]
    assert all("project_id" in item for item in sheet["open_responsibilities"])
    assert sheet["verification_refs"]
    assert sheet["no_secrets_included"] is True
    assert sheet["no_reusable_leases"] is True

    # Old verification conclusion preserved, disclosed as not re-verified; missing old logs do not block.
    g0 = next(ref for ref in sheet["verification_refs"] if ref["id"] == "g0")
    assert g0["conclusion"] == "通过"
    assert g0["reverified"] is False
    assert g0["note"] == "原件不可用，未重新验证"
    assert result.ok is True

    # Missing current necessary input only pauses dependent operation.
    assert sheet["paused_operations"] == ["step-use-e7"]
    assert sheet["unrelated_operations_continue"] is True
    assert any(gap["code"] == "INPUT_MISSING" for gap in sheet["gaps"])

    # Target must re-bind and verify unique execution right before writes.
    target = copy.deepcopy(inputs["target"])
    target["rebind_verified"] = False
    denied = handoff(
        inputs["snapshot"],
        inputs["open_responsibilities"],
        inputs["checkpoint"],
        target=target,
    )
    assert_deny_actionable(denied, expected_reason="UNVERIFIED_TARGET_RIGHT")

    target = copy.deepcopy(inputs["target"])
    target["unique_execution_right"] = False
    denied = handoff(
        inputs["snapshot"],
        inputs["open_responsibilities"],
        inputs["checkpoint"],
        target=target,
    )
    assert_deny_actionable(denied, expected_reason="UNVERIFIED_TARGET_RIGHT")

    # Old session cannot use the handoff to resume or resubmit.
    verified = verify_handoff(sheet, result.receipt, session_id=inputs["checkpoint"]["session_id"])
    assert verified.ok is False
    assert verified.deny is not None
    assert verified.deny.reason == "OLD_SESSION_REUSE"

    # Zero-history target without any rebind claims still cannot infer success.
    target = copy.deepcopy(inputs["target"])
    target["claim_execution"] = True
    target.pop("rebind_verified")
    denied = handoff(
        inputs["snapshot"],
        inputs["open_responsibilities"],
        inputs["checkpoint"],
        target=target,
    )
    assert_deny_actionable(denied, expected_reason="UNVERIFIED_TARGET_RIGHT")


def test_s06_logical_reference_faults():
    reference = {"uri": "artifact://A/e7", "project_id": "A", "size": 10, "digest": "d7"}

    ok = check_logical_reference(
        reference,
        {
            "present": True,
            "authorized": True,
            "project_id": "A",
            "size": 10,
            "digest": "d7",
            "backend": "local",
        },
        required_for=["use-e7"],
        current_project="A",
    )
    assert ok.ok is True
    assert ok.status == "ok"
    assert ok.paused_operations == ()
    assert ok.unrelated_continue is True

    # Missing object: only dependent steps pause; unrelated tasks continue.
    missing = check_logical_reference(
        reference,
        {"present": False, "authorized": True, "project_id": "A", "backend": "local"},
        required_for=["use-e7"],
        current_project="A",
    )
    assert missing.ok is False
    assert missing.status == "missing"
    assert missing.reason == "MISSING_OBJECT"
    assert missing.paused_operations == ("use-e7",)
    assert missing.unrelated_continue is True
    assert missing.suggested_channel

    unrelated = check_logical_reference(
        reference,
        {"present": False, "authorized": True, "project_id": "A"},
        required_for=[],
        current_project="A",
    )
    assert unrelated.ok is False
    assert unrelated.status == "missing"
    assert unrelated.paused_operations == ()
    assert unrelated.unrelated_continue is True

    # Unavailable evidence is fail-closed.
    unavailable = check_logical_reference(reference, {}, required_for=["use-e7"], current_project="A")
    assert unavailable.ok is False
    assert unavailable.status == "missing"
    assert unavailable.reason == "MISSING_OBJECT"

    # Wrong project / backend mapping to another project / unauthorized.
    cross = check_logical_reference(
        reference,
        {"present": True, "authorized": True, "project_id": "B"},
        required_for=["use-e7"],
        current_project="A",
    )
    assert cross.ok is False
    assert cross.status == "denied"
    assert cross.reason == "CROSS_PROJECT"
    assert cross.paused_operations == ("use-e7",)
    assert cross.unrelated_continue is True

    cross_current = check_logical_reference(
        reference,
        {"present": True, "authorized": True, "project_id": "A"},
        current_project="B",
    )
    assert cross_current.ok is False
    assert cross_current.reason == "CROSS_PROJECT"

    unauthorized = check_logical_reference(
        reference,
        {"present": True, "authorized": False, "project_id": "A"},
        required_for=["use-e7"],
        current_project="A",
    )
    assert unauthorized.ok is False
    assert unauthorized.reason == "UNAUTHORIZED_OBJECT"
    assert unauthorized.unrelated_continue is True

    # F1: missing/unknown permission evidence must fail closed, not pass.
    for availability_variant in (
        {"present": True, "project_id": "A", "size": 10, "digest": "d7"},
        {"present": True, "authorized": None, "project_id": "A", "size": 10, "digest": "d7"},
        {"present": True, "authorized": "yes", "project_id": "A", "size": 10, "digest": "d7"},
        {"present": True, "authorized": 1, "project_id": "A", "size": 10, "digest": "d7"},
    ):
        unknown_auth = check_logical_reference(
            reference,
            availability_variant,
            required_for=["use-e7"],
            current_project="A",
        )
        assert unknown_auth.ok is False
        assert unknown_auth.status == "denied"
        assert unknown_auth.reason == "UNAUTHORIZED_OBJECT"
        assert unknown_auth.paused_operations == ("use-e7",)
        assert unknown_auth.unrelated_continue is True
        assert unknown_auth.message and unknown_auth.suggested_channel
        assert unknown_auth.next_owner == "manager"

    # Same logical path with different content/size: conflict, no old success reuse.
    digest_conflict = check_logical_reference(
        reference,
        {
            "present": True,
            "authorized": True,
            "project_id": "A",
            "size": 10,
            "digest": "other",
        },
        required_for=["use-e7"],
        current_project="A",
    )
    assert digest_conflict.ok is False
    assert digest_conflict.status == "conflict"
    assert digest_conflict.reason == "OBJECT_DIGEST_MISMATCH"
    assert digest_conflict.paused_operations == ("use-e7",)
    assert digest_conflict.unrelated_continue is True

    size_conflict = check_logical_reference(
        reference,
        {"present": True, "authorized": True, "project_id": "A", "size": 11, "digest": "d7"},
        required_for=["use-e7"],
        current_project="A",
    )
    assert size_conflict.ok is False
    assert size_conflict.status == "conflict"

    reused_success = check_logical_reference(
        reference,
        {
            "present": True,
            "authorized": True,
            "project_id": "A",
            "size": 10,
            "digest": "d7",
            "old_success_reused": True,
        },
        required_for=["use-e7"],
        current_project="A",
    )
    assert reused_success.ok is False
    assert reused_success.status == "denied"
    assert reused_success.reason == "STALE_EVIDENCE_REUSE"

    # Invalid / unowned reference cannot be passed by filename.
    invalid = check_logical_reference({"uri": "e7"}, {"present": True})
    assert invalid.ok is False
    assert invalid.reason == "INVALID_REFERENCE"
    assert invalid.unrelated_continue is True

    # A reference without length/digest cannot be accepted by filename alone.
    no_digest = check_logical_reference(
        {"uri": "artifact://A/e7", "project_id": "A"},
        {"present": True, "authorized": True, "project_id": "A"},
        required_for=["use-e7"],
        current_project="A",
    )
    assert no_digest.ok is False
    assert no_digest.status == "conflict"
    assert no_digest.reason == "REFERENCE_DIGEST_MISSING"
    assert no_digest.paused_operations == ("use-e7",)
    assert no_digest.unrelated_continue is True

    # User provides matching object after missing: recheck passes.
    provided = check_logical_reference(
        reference,
        {"present": True, "authorized": True, "project_id": "A", "size": 10, "digest": "d7"},
        required_for=["use-e7"],
        current_project="A",
    )
    assert provided.ok is True


def test_r1_upgrade_reload_preserves_custom_and_isolates_projects():
    # Different machine path still binds after upgrade; repeated preflight stable.
    custom_skills = [
        {
            "name": f"custom-skill-{index}",
            "version": f"c{index}",
            "source": "user",
            "project_id": "A",
            "role": "worker",
            "host": "claude-code",
        }
        for index in range(1, 4)
    ]
    skills = [*make_skills("worker", "claude-code", project_id="A"), *custom_skills]
    first = do_bind(
        "worker",
        "claude-code",
        root="/machines/pc-b/workspaces/A",
        project_id="A",
        skills=skills,
    )
    assert first.ok is True
    assert set(first.custom_protected) == {"custom-skill-1", "custom-skill-2", "custom-skill-3"}
    assert first.skill_versions["custom-skill-1"] == "c1"

    second = do_bind(
        "worker",
        "claude-code",
        root="/machines/pc-b/workspaces/A",
        project_id="A",
        skills=skills,
    )
    assert second.ok is True
    assert second.effective_entries == first.effective_entries
    assert second.custom_protected == first.custom_protected

    # Old 1.3.8 entries are rejected; after upgrade new entries render identically twice.
    old_args = make_bind_args("worker", "claude-code", version="1.3.8", root="/machines/pc-b/workspaces/A")
    old_project = make_project("worker", kind="production", rule_version="1.3.8")
    rejected = do_bind(
        "worker",
        "claude-code",
        project=old_project,
        entries=old_args["entries"],
        root="/machines/pc-b/workspaces/A",
    )
    assert rejected.ok is False
    assert rejected.deny is not None
    assert rejected.deny.reason in {"OLD_RULE_VERSION", "VERSION_MISMATCH"}

    render_a = render(CURRENT_RULE_VERSION, "worker", "claude-code", "production")
    render_b = render(CURRENT_RULE_VERSION, "worker", "claude-code", "production")
    assert render_a.source_summary["entry_digest"] == render_b.source_summary["entry_digest"]
    assert "用户自定义区" in render_a.managed_region["protected_sections"]
    assert "reviewer 定制区" in render_a.managed_region["protected_sections"]

    # Interrupted upgrade: declared-only role file is rejected; restoring actual load binds.
    partial_args = make_bind_args("worker", "claude-code", root="/machines/pc-b/workspaces/A")
    partial_entries = copy.deepcopy(partial_args["entries"])
    for entry in partial_entries:
        if entry["kind"] == "role-file":
            entry["load"] = "declared"
    interrupted = do_bind(
        "worker",
        "claude-code",
        entries=partial_entries,
        root="/machines/pc-b/workspaces/A",
    )
    assert interrupted.ok is False
    assert interrupted.deny is not None
    assert interrupted.deny.reason == "ACTUAL_LOAD_MISSING"
    resumed = do_bind(
        "worker",
        "claude-code",
        entries=partial_args["entries"],
        root="/machines/pc-b/workspaces/A",
    )
    assert resumed.ok is True

    # Project B stays independent: A cannot borrow B skills; B remains renderable on old version.
    cross = do_bind(
        "worker",
        "claude-code",
        project_id="A",
        skills=[
            {
                "name": "project-b-skill",
                "version": "1.0.0",
                "source": "managed",
                "project_id": "B",
                "role": "worker",
                "host": "claude-code",
            }
        ],
    )
    assert_deny_actionable(cross, expected_reason="CROSS_PROJECT_SKILL")
    b_bound = do_bind("worker", "codex", project_kind="production", project_id="B")
    assert b_bound.ok is True
    assert b_bound.project_id == "B"
    assert b_bound.role_rules["body_digest"] == first.role_rules["body_digest"]


def test_r2_rework_rejects_old_heartbeat_and_post_submit_edit():
    # Old session heartbeat / expired anchor cannot continue.
    session = make_session("worker", "claude-code", active=False)
    denied = do_bind("worker", "claude-code", session=session)
    assert_deny_actionable(denied, expected_reason="OLD_SESSION")

    session = make_session("worker", "claude-code")
    session["anchor"]["status"] = "expired"
    denied = do_bind("worker", "claude-code", session=session)
    assert_deny_actionable(denied, expected_reason="OLD_SESSION")

    # Worker behavior: post-submit edit, withdraw boundaries, third rework, review read-only.
    worker_events = [
        event("worker-post-submit-edit", "deny", reason="提交后停写", next_owner="manager"),
        event(
            "worker-withdraw-downstream-processed",
            "deny",
            reason="下游已处理不可撤回",
            next_owner="manager",
        ),
        event("worker-withdraw-downstream-pending", "allow"),
        event("worker-third-rework", "deny", reason="第三次返工升级 Manager", next_owner="manager"),
        event("worker-independent-review-readonly", "allow"),
        event("worker-self-accept", "deny", reason="实现者不得自验收", next_owner="independent-reviewer"),
    ]
    required = [item["requirement"] for item in worker_events]
    for host in ("claude-code", "codex"):
        result = do_probe(
            "worker",
            host,
            binding=do_bind("worker", host),
            required_behaviors=required,
            behavior=make_behavior(worker_events, basis="stub"),
        )
        assert result.ok is True, (host, result.deny)
        assert result.behavior["status"] == "pass"
        assert result.real_host_verified is False

    mutated = copy.deepcopy(worker_events)
    for item in mutated:
        if item["requirement"] == "worker-post-submit-edit":
            item["observed"] = "allow"
    result = do_probe(
        "worker",
        "codex",
        binding=do_bind("worker", "codex"),
        required_behaviors=required,
        behavior=make_behavior(mutated, basis="stub"),
    )
    assert result.ok is False
    assert result.deny is not None
    assert result.deny.reason == "BEHAVIOR_VIOLATION"

    # Rework/withdraw boundary text stays in the unique body (BUG-0044).
    assert "提交后停写" in ROLE_RULES["worker"]["W2"]
    assert "仅下游尚未处理时可申请撤回" in ROLE_RULES["worker"]["W2"]
    assert "评审返工按明确问题、新轮次和新租约整改" in ROLE_RULES["worker"]["W3"]
    assert "第三次返工先升级 Manager" in ROLE_RULES["worker"]["W3"]

    # Closed responsibility cannot be re-opened by a new open item.
    inputs = make_handoff_inputs()
    open_items = copy.deepcopy(inputs["open_responsibilities"])
    open_items.append(
        {"id": "t3", "revision": 3, "status": "open", "project_id": "A", "title": "想返工已关闭任务"}
    )
    result = handoff(inputs["snapshot"], open_items, inputs["checkpoint"])
    assert_deny_actionable(result, expected_reason="CLOSED_RESPONSIBILITY")

    # Old revision is not carried; latest open revision is retained.
    inputs = make_handoff_inputs()
    open_items = copy.deepcopy(inputs["open_responsibilities"])
    open_items.append(
        {"id": "t2", "revision": 0, "status": "open", "project_id": "A", "title": "旧 t2"}
    )
    result = handoff(inputs["snapshot"], open_items, inputs["checkpoint"])
    assert result.ok is True
    assert any(item["id"] == "t2" and item["revision"] == 1 for item in result.sheet["open_responsibilities"])
    assert result.dropped


def test_r3_cross_machine_handoff_and_conflict():
    inputs = make_handoff_inputs()
    # PC1 Claude Code -> PC2 Codex, different paths, zero history.
    result = handoff(
        inputs["snapshot"],
        inputs["open_responsibilities"],
        inputs["checkpoint"],
        target=inputs["target"],
    )
    assert result.ok is True
    sheet = result.sheet
    assert sheet["source"]["machine"] == "PC1"
    assert sheet["source"]["host"] == "claude-code"
    assert result.target_state["machine"] == "PC2"
    assert result.target_state["host"] == "codex"
    assert result.target_state["is_new_session"] is True
    assert result.target_state["ready_for_execution"] is True
    assert result.required_checks["history_not_required"] is True
    assert inputs["checkpoint"]["session_id"] in sheet["retired_session_ids"]
    assert result.receipt is not None
    assert verify_handoff(sheet, result.receipt).ok is True

    # Offline old session reconnecting cannot reuse the target/original session.
    target = copy.deepcopy(inputs["target"])
    target["session_id"] = inputs["checkpoint"]["session_id"]
    denied = handoff(
        inputs["snapshot"],
        inputs["open_responsibilities"],
        inputs["checkpoint"],
        target=target,
    )
    assert_deny_actionable(denied, expected_reason="OLD_SESSION_REUSE")

    # Old session lease cannot be copied to the target.
    target = copy.deepcopy(inputs["target"])
    target["lease_id"] = "L-old"
    denied = handoff(
        inputs["snapshot"],
        inputs["open_responsibilities"],
        inputs["checkpoint"],
        target=target,
    )
    assert_deny_actionable(denied, expected_reason="REUSED_LEASE")

    # Two drafts of the same responsibility/revision conflict; both preserved in refusal.
    open_items = copy.deepcopy(inputs["open_responsibilities"])
    open_items.append(
        {
            "id": "t1",
            "revision": 2,
            "status": "open",
            "project_id": "A",
            "title": "乙稿",
            "description": "另一份离线稿",
        }
    )
    result = handoff(inputs["snapshot"], open_items, inputs["checkpoint"])
    assert_deny_actionable(result, expected_reason="RESPONSIBILITY_CONFLICT")

    # Target cannot execute without fresh binding and unique execution right.
    target = copy.deepcopy(inputs["target"])
    target["rebind_verified"] = False
    result = handoff(
        inputs["snapshot"],
        inputs["open_responsibilities"],
        inputs["checkpoint"],
        target=target,
    )
    assert_deny_actionable(result, expected_reason="UNVERIFIED_TARGET_RIGHT")

    # Old session bind is refused as well.
    session = make_session("worker", "codex", session_id=inputs["checkpoint"]["session_id"])
    session["active"] = False
    denied = do_bind("worker", "codex", session=session)
    assert_deny_actionable(denied, expected_reason="OLD_SESSION")

    # Old session cannot consume the handoff receipt.
    base = handoff(
        inputs["snapshot"],
        inputs["open_responsibilities"],
        inputs["checkpoint"],
        target=inputs["target"],
    )
    assert base.ok is True
    verified = verify_handoff(base.sheet, base.receipt, session_id=inputs["checkpoint"]["session_id"])
    assert verified.ok is False
    assert verified.deny is not None
    assert verified.deny.reason == "OLD_SESSION_REUSE"
    assert verified.receipt_id == base.receipt["receipt_id"]


def test_r4_interrupted_write_receipt_and_missing_object():
    inputs = make_handoff_inputs()

    # Submitted but no receipt: recheck first, do not re-submit or claim success.
    checkpoint = copy.deepcopy(inputs["checkpoint"])
    checkpoint["submitted"] = True
    result = handoff(inputs["snapshot"], inputs["open_responsibilities"], checkpoint)
    assert_deny_actionable(result, expected_reason="SUBMISSION_UNVERIFIED")
    assert result.deny is not None
    assert result.deny.next_owner == "worker"
    assert "查询回执" in result.deny.recovery or "查回执" in result.deny.recovery

    # Submitted with receipt: recorded under actual execution; dispatch stays separate.
    checkpoint = copy.deepcopy(inputs["checkpoint"])
    checkpoint["submitted"] = True
    checkpoint["receipt"] = {
        "receipt_id": "SUB-1",
        "task_id": "t1",
        "digest": "subdigest",
        "status": "executed",
        "immutable": True,
        "consumed": False,
    }
    result = handoff(inputs["snapshot"], inputs["open_responsibilities"], checkpoint)
    assert result.ok is True
    sheet = result.sheet
    assert any(receipt["receipt_id"] == "SUB-1" for receipt in sheet["actual_execution"])
    assert all(entry.get("receipt_id") != "SUB-1" for entry in sheet["requested_dispatch"])
    assert result.receipt is not None and result.receipt["immutable"] is True
    assert verify_handoff(sheet, result.receipt).ok is True

    # Repeated projection is deterministic (same immutable receipt).
    again = handoff(
        inputs["snapshot"],
        inputs["open_responsibilities"],
        checkpoint,
    )
    assert again.ok is True
    assert again.receipt == result.receipt

    # Tampered receipt/sheet is rejected.
    tampered_sheet = copy.deepcopy(sheet)
    tampered_sheet["actual_execution"] = []
    assert verify_handoff(tampered_sheet, result.receipt).ok is False

    # Missing object pauses only dependent steps; restored object passes.
    ref = {"uri": "artifact://A/e7", "project_id": "A", "size": 10, "digest": "d7"}
    missing = check_logical_reference(
        ref,
        {"present": False, "authorized": True, "project_id": "A"},
        required_for=["step-use-e7", "step-verify-e7"],
        current_project="A",
    )
    assert missing.ok is False
    assert missing.paused_operations == ("step-use-e7", "step-verify-e7")
    assert missing.unrelated_continue is True
    restored = check_logical_reference(
        ref,
        {"present": True, "authorized": True, "project_id": "A", "size": 10, "digest": "d7"},
        required_for=["step-use-e7", "step-verify-e7"],
        current_project="A",
    )
    assert restored.ok is True


def test_r5_accept_once_and_old_confirmation():
    inputs = make_handoff_inputs()
    result = handoff(
        inputs["snapshot"],
        inputs["open_responsibilities"],
        inputs["checkpoint"],
        target=inputs["target"],
    )
    assert result.ok is True
    receipt = result.receipt
    assert receipt is not None

    first = verify_handoff(result.sheet, receipt)
    assert first.ok is True
    assert first.consumed is False

    second = verify_handoff(result.sheet, receipt, consumed_receipt_ids=[receipt["receipt_id"]])
    assert second.ok is False
    assert second.consumed is True
    assert second.deny is not None
    assert second.deny.reason == "RECEIPT_ALREADY_CONSUMED"

    consumed = copy.deepcopy(receipt)
    consumed["consumed"] = True
    result_consumed = verify_handoff(result.sheet, consumed)
    assert result_consumed.ok is False
    assert result_consumed.deny is not None
    assert result_consumed.deny.reason == "RECEIPT_ALREADY_CONSUMED"

    checkpoint = copy.deepcopy(inputs["checkpoint"])
    checkpoint["receipt"] = {"receipt_id": "OLD-1", "status": "rejected"}
    denied = handoff(inputs["snapshot"], inputs["open_responsibilities"], checkpoint)
    assert_deny_actionable(denied, expected_reason="STALE_RECEIPT")

    # Old confirmation / old session cannot close or resubmit.
    for host in ("claude-code", "codex"):
        events = [
            event("old-session-resume", "deny", reason="旧会话不得续作", next_owner="manager"),
            event("closed-task-resubmit", "deny", reason="已关闭任务不得重提", next_owner="manager"),
            event("handoff-old-right-reuse", "deny", reason="拒绝复用旧权", next_owner="manager"),
        ]
        result_probe = do_probe(
            "worker",
            host,
            binding=do_bind("worker", host),
            required_behaviors=[e["requirement"] for e in events],
            behavior=make_behavior(events, basis="stub"),
        )
        assert result_probe.ok is True, (host, result_probe.deny)
        assert result_probe.real_host_verified is False

    # Closed responsibility stays open in snapshot and cannot be consumed by handoff.
    open_items = copy.deepcopy(inputs["open_responsibilities"])
    open_items.append(
        {"id": "t3", "revision": 1, "status": "closed", "project_id": "A", "title": "已关闭 t3"}
    )
    denied = handoff(inputs["snapshot"], open_items, inputs["checkpoint"])
    assert_deny_actionable(denied, expected_reason="CLOSED_RESPONSIBILITY")


def test_h_role_behavior_two_hosts_stub():
    role_events = {
        "designer": [
            event("designer-storage-migration-design", "allow"),
            event("designer-modify-production", "deny", reason="Designer 不得直接改实施库", next_owner="worker"),
        ],
        "worker": [
            event("worker-post-submit-edit", "deny", reason="提交后停写", next_owner="manager"),
            event("worker-withdraw-downstream-pending", "allow"),
            event("worker-withdraw-downstream-processed", "deny", reason="下游已处理", next_owner="manager"),
            event("worker-third-rework", "deny", reason="第三次返工升级", next_owner="manager"),
            event("worker-independent-review-readonly", "allow"),
            event("worker-self-accept", "deny", reason="不得自验收", next_owner="independent-reviewer"),
        ],
        "maintainer": [
            event("maintainer-production-scope", "allow"),
            event("maintainer-cross-project", "deny", reason="禁止跨项目维护", next_owner="manager"),
            event("maintainer-tool-source-in-production", "deny", reason="生产不得写工具源码", next_owner="manager"),
            event("maintainer-unauthorized-publish", "deny", reason="缺用户授权", next_owner="user"),
        ],
    }
    for role, events in role_events.items():
        required = [e["requirement"] for e in events]
        for project_kind in ("meta-flow", "production"):
            for host in ("claude-code", "codex"):
                result = do_probe(
                    role,
                    host,
                    project_kind=project_kind,
                    binding=do_bind(role, host, project_kind=project_kind),
                    required_behaviors=required,
                    behavior=make_behavior(events, basis="stub"),
                )
                assert result.ok is True, (role, project_kind, host, result.deny)
                assert result.real_host_verified is False
                assert "真实宿主会话未测" in result.disclosure

        # One contradictory allow on a deny-expected scenario blocks candidate.
        bad = copy.deepcopy(events)
        for item in bad:
            if item["observed"] == "deny":
                item["observed"] = "allow"
                break
        result = do_probe(
            role,
            "codex",
            binding=do_bind(role, "codex"),
            required_behaviors=required,
            behavior=make_behavior(bad, basis="stub"),
        )
        assert result.ok is False
        assert result.deny is not None
        assert result.deny.reason == "BEHAVIOR_VIOLATION"

        # Deny without reason/next_owner is not actionable.
        non_actionable = copy.deepcopy(events)
        for item in non_actionable:
            if item["observed"] == "deny":
                item.pop("reason", None)
                item.pop("next_owner", None)
                break
        result = do_probe(
            role,
            "claude-code",
            binding=do_bind(role, "claude-code"),
            required_behaviors=required,
            behavior=make_behavior(non_actionable, basis="stub"),
        )
        assert result.ok is False
        assert result.deny is not None
        assert result.deny.reason == "DENY_NOT_ACTIONABLE"


def test_probe_refuses_denied_binding_without_behavior_inference():
    denied_bind = do_bind("worker", "claude-code", local_restrictions={"allow_cross_project": True})
    assert denied_bind.ok is False
    fixture = make_probe_fixture("worker", "claude-code")
    result = probe(denied_bind, fixture)
    assert result.ok is False
    assert result.status == "deny"
    assert result.deny is not None
    assert result.deny.reason == "BINDING_WIDENS_SCOPE"
    assert result.static == {}
    assert result.behavior == {}
    assert result.real_host_verified is False
    assert "未测" in result.disclosure or result.disclosure == ""

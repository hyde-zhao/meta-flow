"""ResumeOpen tests (CHG-0042): rebuild only valid business responsibility,
dedupe by source project/business id/version, reject old rights, rollback rules."""

from __future__ import annotations

from test_task_flow_support import at, input_item, make_flow, worker

from meta_flow.task_flow import (
    ConfirmationRecord,
    ExceptionItem,
    ExceptionRequest,
    ExternalEffect,
    HeartbeatRecord,
    Lease,
    PacketBrief,
    RequiredInput,
    ResumeDependency,
    TaskFlowError,
)


def _expect_error(fn, code: str, rule: str | None = None):
    try:
        fn()
    except TaskFlowError as exc:
        assert exc.code == code, f"expected {code}, got {exc.code}: {exc}"
        if rule is not None:
            assert exc.rule == rule, f"expected rule {rule}, got {exc.rule}"
        return exc
    raise AssertionError(f"expected TaskFlowError {code}")


def _old_lease() -> Lease:
    return Lease(
        lease_id="old-lease-1",
        project="A",
        task_id="t1",
        stage="S1",
        round=0,
        owner="worker1",
        owner_role="worker",
        session_id="old-sess",
        fence=1,
        expires_at=at(),
    )


def _old_heartbeat() -> HeartbeatRecord:
    return HeartbeatRecord(
        project="A",
        task_id="t1",
        stage="S1",
        round=0,
        owner="worker1",
        session_id="old-sess",
        fence=1,
        at=at(),
    )


def test_resume_open_dedupes_by_source_project_work_id_version():
    flow = make_flow([])
    inputs = [input_item("fixture-1", read_path="tests/fixtures/a.json")]
    deps = [
        ResumeDependency(
            ref="p1",
            closed=True,
            outcome_version="v1.2",
            applicability="proven",
            evidence_refs=("artifact://A/e1",),
            conclusion="p1 delivered API v1.2",
            outcome_ref="artifact://A/e1",
            task_package_ref="roadmap/old/tasks/p1/TASK.yaml",
            legacy_rights=("old-lease",),
        )
    ]
    first = flow.ResumeOpen(
        "t1",
        "rev-1",
        deps,
        "worker2",
        inputs,
        source_project="A",
        actor=worker("A"),
        state="in_progress",
        content="finish login refactor",
        scope=("src/a/**",),
        responsibility="worker",
        next_step="add regression tests",
        now=at(),
    )
    assert first.action == "resumed_open"
    assert first.open is True
    assert first.dedupe_key == "A:t1:rev-1"
    assert first.lease is None
    assert first.execution_right is None
    assert first.content == "finish login refactor"
    assert first.scope == ("src/a/**",)
    assert first.responsibility == "worker"
    assert first.next_step == "add regression tests"
    assert first.assignee == "worker2"
    assert first.next_owner == "worker2"
    assert first.next_action == "reacquire-lease-in-new-session"
    assert first.output_digest
    # closed prerequisite keeps only outcome facts, no task package or legacy rights
    dep = first.inherited_dependencies[0]
    assert dep["outcome_version"] == "v1.2"
    assert dep["applicability"] == "proven"
    assert dep["evidence_refs"] == ["artifact://A/e1"]
    assert dep["conclusion"] == "p1 delivered API v1.2"
    assert dep["outcome_ref"] == "artifact://A/e1"
    assert "task_package" not in dep
    assert any("task_package:p1:" in x for x in first.dropped_legacy)
    assert any("legacy_right:p1:old-lease" in x for x in first.dropped_legacy)

    replay = flow.ResumeOpen(
        "t1",
        "rev-1",
        deps,
        "worker2",
        inputs,
        source_project="A",
        actor=worker("A"),
        state="in_progress",
        content="finish login refactor",
        scope=("src/a/**",),
        now=at(minutes=5),
    )
    assert replay.replayed_from_dedupe is True
    assert replay.output_digest == first.output_digest
    assert replay.dedupe_key == first.dedupe_key

    other_project = flow.ResumeOpen(
        "t1",
        "rev-1",
        deps,
        "worker2",
        inputs,
        source_project="B",
        actor=worker("B"),
        state="in_progress",
        content="finish login refactor",
        now=at(),
    )
    assert other_project.replayed_from_dedupe is False
    assert other_project.dedupe_key == "B:t1:rev-1"

    other_version = flow.ResumeOpen(
        "t1",
        "rev-2",
        deps,
        "worker2",
        inputs,
        source_project="A",
        actor=worker("A"),
        state="in_progress",
        now=at(),
    )
    assert other_version.replayed_from_dedupe is False
    assert other_version.dedupe_key == "A:t1:rev-2"

    _expect_error(
        lambda: flow.ResumeOpen(
            "t1",
            "rev-9",
            [],
            "worker2",
            [],
            source_project="A",
            actor=worker("B"),
            state="in_progress",
        ),
        "DENIED",
        "project_isolation",
    )


def test_resume_open_rejects_old_lease_events_heartbeats_and_temp_auth():
    flow = make_flow([])
    receipt = flow.ResumeOpen(
        "t1",
        "v1",
        [],
        "worker2",
        [input_item("fixture-1")],
        source_project="A",
        actor=worker("A"),
        state="rework",
        content="fix rejected round",
        scope=("src/a/**",),
        old_lease=_old_lease(),
        old_events=[{"kind": "old"}, {"kind": "old2"}],
        old_heartbeats=[_old_heartbeat()],
        temporary_authorizations=["temp-auth-1", "temp-auth-2"],
        now=at(),
    )
    assert receipt.action == "resumed_open"
    assert receipt.open is True
    assert receipt.result == "rework"
    assert receipt.lease is None
    assert receipt.execution_right is None
    assert "old_lease:old-lease-1" in receipt.dropped_legacy
    assert "old_events:2" in receipt.dropped_legacy
    assert "old_heartbeats:1" in receipt.dropped_legacy
    assert "temporary_authorization:temp-auth-1" in receipt.dropped_legacy
    assert "temporary_authorization:temp-auth-2" in receipt.dropped_legacy
    assert "old_lease_not_used_for_execution_right" in receipt.warnings
    assert "old_events_not_replayed" in receipt.warnings
    assert "old_heartbeats_do_not_renew_or_authorize" in receipt.warnings
    assert "temporary_authorizations_not_inherited" in receipt.warnings
    assert "old_instructions_not_executed" in receipt.warnings
    assert "acquire_new_lease_in_new_session" in receipt.warnings
    # old facts not included in body/scope
    assert receipt.content == "fix rejected round"


def test_resume_open_dependencies_retain_outcome_and_block_unverified_applicability():
    flow = make_flow([])
    deps = [
        ResumeDependency(
            ref="p2",
            closed=True,
            outcome_version="v2",
            applicability="unproven",
            evidence_refs=("artifact://A/e2",),
            conclusion="p2 result",
        ),
        ResumeDependency(
            ref="p3",
            closed=True,
            outcome_version=None,
            applicability="proven",
        ),
        ResumeDependency(ref="open1", closed=False, applicability="proven"),
        ResumeDependency(ref="open_blocked", closed=False, applicability="blocked"),
    ]
    receipt = flow.ResumeOpen(
        "t1",
        "v1",
        deps,
        "worker2",
        [],
        source_project="A",
        actor=worker("A"),
        state="pending",
        now=at(),
    )
    assert receipt.action == "blocked"
    assert receipt.open is True
    rules = [r.rule for r in receipt.blocking_reasons]
    assert rules.count("prerequisite_applicability_unverified") >= 1
    assert "closed_prerequisite_outcome_version" in rules
    assert "open_prerequisite_blocked" in rules
    assert any(w.startswith("open_prerequisite:open1") for w in receipt.warnings)
    inherited = {d["ref"]: d for d in receipt.inherited_dependencies}
    assert inherited["p2"]["closed"] is True
    assert inherited["p2"]["applicability"] == "unproven"
    assert inherited["p3"]["outcome_version"] is None
    assert inherited["open1"]["closed"] is False
    assert receipt.lease is None


def test_resume_open_states_pending_rework_submitted_accepted_and_closed_alternative():
    flow = make_flow([])
    pending = flow.ResumeOpen(
        "t1",
        "v1",
        [],
        "worker2",
        [],
        source_project="A",
        actor=worker("A"),
        state="pending",
        content="ready work",
        scope=("src/a/**",),
        now=at(),
    )
    assert pending.action == "resumed_open"
    assert pending.open is True
    assert pending.result == "pending"
    assert pending.next_action == "reacquire-lease-in-new-session"

    # in-flight verified -> open and re-acquire
    verified = flow.ResumeOpen(
        "t2",
        "v1",
        [],
        "worker2",
        [],
        source_project="A",
        actor=worker("A"),
        state="in_progress",
        in_flight=(ExternalEffect("fx1", "deploy", status="verified", verified=True),),
        now=at(),
    )
    assert verified.action == "resumed_open"
    assert verified.open is True
    assert verified.in_flight[0]["verified"] is True
    assert verified.in_flight[0]["unknown"] is False

    # in-flight unknown -> open blocked, verify side effects first, no old instruction
    unknown = flow.ResumeOpen(
        "t3",
        "v1",
        [],
        "worker2",
        [],
        source_project="A",
        actor=worker("A"),
        state="in_progress",
        in_flight=(ExternalEffect("fx2", "deploy", status="unknown", verified=False),),
        now=at(),
    )
    assert unknown.action == "blocked"
    assert unknown.open is True
    assert unknown.next_action == "verify-in-flight-effects"
    assert unknown.blocking_reasons[0].code == "UNKNOWN"
    assert unknown.blocking_reasons[0].rule == "in_flight_checked_before_reacquire"
    assert "old_instructions_not_executed" in unknown.warnings
    assert unknown.lease is None

    submitted = flow.ResumeOpen(
        "t4",
        "v1",
        [],
        "manager",
        [],
        source_project="A",
        actor=worker("A"),
        state="submitted",
        content="submitted work",
        now=at(),
    )
    assert submitted.action == "resumed_open"
    assert submitted.open is True
    assert submitted.result == "submitted"
    assert submitted.next_action == "supplement-basis-and-reverify"
    assert "preserve_original_conclusion_and_gap" in submitted.warnings

    accepted = flow.ResumeOpen(
        "t5",
        "v1",
        [],
        "manager",
        [],
        source_project="A",
        actor=worker("A"),
        state="accepted",
        content="accepted work",
        now=at(),
    )
    assert accepted.action == "resumed_open"
    assert accepted.open is True
    assert accepted.result == "accepted"
    assert accepted.next_action == "complete-close-check"

    closed = flow.ResumeOpen(
        "old-card",
        "v1",
        [
            ResumeDependency(
                ref="outcome-1",
                closed=True,
                outcome_version="v3",
                applicability="proven",
                outcome_ref="artifact://A/e9",
            )
        ],
        "worker2",
        [],
        source_project="A",
        actor=worker("A"),
        state="closed_alternative",
        content="should not migrate",
        scope=("src/a/**",),
        successor_task="A:new-card",
        now=at(),
    )
    assert closed.action == "not_resumed_closed_alternative"
    assert closed.open is False
    assert closed.content == ""
    assert closed.scope == ()
    assert closed.lease is None
    assert closed.next_owner is None
    assert closed.next_action == "reference-outcome-only"
    assert closed.outcome_ref == "A:new-card"
    assert "closed_alternative_not_migrated_to_new_todo" in closed.warnings
    assert closed.inherited_dependencies[0]["outcome_version"] == "v3"


def test_resume_open_missing_inputs_invalid_assignee_and_unknown_disposition_block_open():
    flow = make_flow([])
    missing_input = flow.ResumeOpen(
        "t1",
        "v1",
        [],
        "worker2",
        [input_item("missing-1", available=False, supplement_owner="manager", reverify_method="补齐后复验")],
        source_project="A",
        actor=worker("A"),
        state="pending",
        now=at(),
    )
    assert missing_input.action == "blocked"
    assert missing_input.open is True
    assert missing_input.blocking_reasons[0].code == "INPUT_GAP"
    assert missing_input.blocking_reasons[0].target == "missing-1"
    assert missing_input.blocking_reasons[0].details["supplement_owner"] == "manager"
    assert missing_input.blocking_reasons[0].details["reverify_method"] == "补齐后复验"
    assert missing_input.next_owner == "worker2"

    invalid_assignee = flow.ResumeOpen(
        "t2",
        "v1",
        [],
        None,
        [],
        source_project="A",
        actor=worker("A"),
        state="pending",
        now=at(),
    )
    assert invalid_assignee.action == "blocked"
    assert any(r.rule == "assignee_authorized" for r in invalid_assignee.blocking_reasons)
    assert invalid_assignee.next_owner == "manager"

    unauthorized_assignee = flow.ResumeOpen(
        "t3",
        "v1",
        [],
        "worker9",
        [],
        source_project="A",
        actor=worker("A"),
        state="pending",
        assignee_authorized=False,
        now=at(),
    )
    assert unauthorized_assignee.action == "blocked"
    assert any(r.rule == "assignee_authorized" for r in unauthorized_assignee.blocking_reasons)

    unknown_state = flow.ResumeOpen(
        "t4",
        "v1",
        [],
        "worker2",
        [],
        source_project="A",
        actor=worker("A"),
        state="does_not_exist",
        now=at(),
    )
    assert unknown_state.action == "blocked"
    assert unknown_state.open is True
    assert any(r.rule == "resume_state_known" for r in unknown_state.blocking_reasons)

    unclear = flow.ResumeOpen(
        "t5",
        "v1",
        [],
        "worker2",
        [],
        source_project="A",
        actor=worker("A"),
        state="unknown",
        now=at(),
    )
    assert unclear.action == "blocked"
    assert any(r.rule == "resume_state_disposition_unknown" for r in unclear.blocking_reasons)
    # must not infer an outcome from missing history
    assert unclear.result == "blocked"


def test_resume_open_pending_abnormal_close_keeps_question_and_invalidates_old_confirmation():
    flow = make_flow([])
    old_confirmation = ConfirmationRecord(
        item_id="i1",
        user_identity="alice",
        decision="confirm_abandon",
        quote_or_selection="确认放弃本项",
        at=at(minutes=1),
        basis="旧确认",
        request_id="old-exc",
    )
    pending_req = ExceptionRequest(
        request_id="old-exc",
        project="A",
        task_id="t1",
        original_result="in_progress",
        reason="终止试点",
        loss="失去换机验证",
        disposition_plan="由 Manager 留存风险",
        responsible_person="manager1",
        evidence_version="v1",
        rights=("lease:old",),
        revision=2,
        expires_at=at(hours=2),
        created_at=at(minutes=1),
        items=[
            ExceptionItem(
                item_id="i1",
                description="还有 1 项未验证",
                impact="失去换机验证",
                options=("confirm_abandon", "retain_rework", "transfer"),
            )
        ],
        status="pending",
        prompt_text="还有 1 项未验证，终止将失去换机验证。由 manager1 负责处置。",
    )
    receipt = flow.ResumeOpen(
        "t1",
        "v1",
        [],
        "manager1",
        [],
        source_project="A",
        actor=worker("A"),
        state="accepted",
        abnormal_request=pending_req,
        old_confirmation=old_confirmation,
        now=at(minutes=2),
    )
    assert receipt.action == "resumed_open"
    assert receipt.open is True
    assert receipt.result == "awaiting_user"
    assert receipt.pending_exception is not None
    pending = receipt.pending_exception
    assert pending["request_id"] == "old-exc"
    assert pending["status"] == "awaiting_decision"
    assert pending["old_confirmation_effective"] is False
    assert pending["reason"] == "终止试点"
    assert pending["loss"] == "失去换机验证"
    assert pending["disposition_plan"] == "由 Manager 留存风险"
    assert pending["old_confirmation_effective"] is False
    assert receipt.next_action == "reapply-exception-request"
    assert receipt.next_owner == "manager"
    assert receipt.lease is None
    assert any("old_confirmation:old-exc" in x for x in receipt.dropped_legacy)
    assert "abnormal_decision_pending_old_confirmation_invalid" in receipt.warnings


def test_resume_open_brief_inputs_and_rollback_never_redispatch_original_card():
    flow = make_flow([])
    missing_brief = flow.ResumeOpen(
        "t1",
        "v1",
        [],
        "worker2",
        [RequiredInput(input_id="brief-DP", kind="brief")],
        source_project="A",
        actor=worker("A"),
        state="pending",
        now=at(),
    )
    assert missing_brief.action == "blocked"
    assert any(r.rule == "input_brief_missing" for r in missing_brief.blocking_reasons)

    ok_brief = flow.ResumeOpen(
        "t2",
        "v1",
        [],
        "worker2",
        [
            RequiredInput(
                input_id="brief-DP",
                kind="brief",
                brief=PacketBrief(summary="受控摘要", source_ref="DP-R5-01", digest="sha256:x"),
            )
        ],
        source_project="A",
        actor=worker("A"),
        state="pending",
        now=at(),
    )
    assert ok_brief.action == "resumed_open"

    # rollback of a closed/transferred card never re-dispatches the original card
    rollback = flow.ResumeOpen(
        "t3",
        "v1",
        [],
        "worker2",
        [],
        source_project="A",
        actor=worker("A"),
        state="transferred",
        mode="rollback",
        handoff_completed=True,
        successor_task="A:t9",
        old_lease=_old_lease(),
        now=at(),
    )
    assert rollback.action == "not_resumed_closed_alternative"
    assert rollback.open is False
    assert rollback.lease is None
    assert rollback.execution_right is None
    assert rollback.rollback_checks == (
        "latest_open_responsibility",
        "completed_handoff",
        "in_flight_side_effects",
    )
    assert rollback.next_owner == "A:t9"
    assert "rollback_must_not_redispatch_original_card" in rollback.warnings
    assert "old_lease:old-lease-1" in rollback.dropped_legacy

    rollback_unknown = flow.ResumeOpen(
        "t4",
        "v1",
        [],
        "worker2",
        [],
        source_project="A",
        actor=worker("A"),
        state="in_progress",
        mode="rollback",
        in_flight=(ExternalEffect("fx9", "deploy", status="unknown", verified=False),),
        now=at(),
    )
    assert rollback_unknown.action == "blocked"
    assert rollback_unknown.lease is None
    rules = [r.rule for r in rollback_unknown.blocking_reasons]
    assert "rollback_checks_in_flight" in rules
    assert "rollback_no_redispatch" in rules
    assert rollback_unknown.next_owner == "manager"
    assert rollback_unknown.next_action == "manager-reconcile-rollback"

    rollback_open = flow.ResumeOpen(
        "t5",
        "v1",
        [],
        "worker2",
        [],
        source_project="A",
        actor=worker("A"),
        state="in_progress",
        mode="rollback",
        now=at(),
    )
    assert rollback_open.action == "blocked"
    assert rollback_open.lease is None
    assert any(r.rule == "rollback_no_redispatch" for r in rollback_open.blocking_reasons)

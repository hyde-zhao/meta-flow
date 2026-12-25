"""Command tests: Decide binding/proof/scope, Notify revalidation, requirement edits."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from test_goal_view_support import (
    customer_viewer,
    local_viewer,
    open_set_source,
    proof,
    sample,
)

from meta_flow.goal_view import (
    BLOCKED,
    CAP_OPEN_ITEMS,
    CAP_READ,
    CONFLICT,
    DENIED,
    IDEMPOTENCY_CONFLICT,
    INVALID_ARGUMENT,
    NOT_FOUND,
    REFRESH_REQUIRED,
    GoalView,
    NotificationItem,
    TaskItem,
    Viewer,
    ViewError,
)


def _decidable_source():
    """Missing-evidence sample with evidence restored: open decision without blockers."""

    base = sample("missing_evidence")
    acceptance = base.acceptances[0]
    acceptance = replace(
        acceptance,
        evidence_refs=("E1",),
        evidence_digests=(("E1", "sha256:aaa"),),
    )
    evidence = replace(
        base.evidence[0],
        evidence_id="E1",
        alias="E1",
        digest="sha256:aaa",
        available=True,
        verified=True,
        verification_reason=None,
    )
    return replace(base, acceptances=(acceptance,), evidence=(evidence,))


def _text(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def test_decide_binds_cost_impact_deadline_alternatives_and_old_snapshot_readonly():
    view = GoalView("p1", _decidable_source())
    old_snapshot = view.current_snapshot().to_dict()
    receipt = view.Decide(
        "OPT-WAIT",
        1,
        proof("OPT-WAIT"),
        viewer=local_viewer(),
        now="2026-12-24T10:30:00Z",
    )
    assert receipt["status"] == "decided"
    assert receipt["decisionId"] == "D1"
    assert receipt["optionId"] == "OPT-WAIT"
    assert receipt["newScopeRev"] == 2
    assert receipt["replayed"] is False
    binding = receipt["binding"]
    assert binding["cost"] == "低"
    assert binding["impact"] == "暂缓交付"
    assert binding["deadline"] == "2027-01-15"
    assert binding["alternatives"] == ["先采用不合格证据"]
    assert binding["userIdentity"] == "alice"
    assert binding["basis"] == "比较代价与影响后决定"
    env = view.ReadViews("p1", "local", viewer=local_viewer())
    decision = env["decisions"][0]
    assert decision["status"] == "decided"
    assert decision["statusLabel"] == "已决定"
    assert decision["selectedOptionId"] == "OPT-WAIT"
    assert decision["scopeRev"] == 2
    assert decision["binding"]["cost"] == "低"
    # old snapshot can only be re-read, not written or reused
    with pytest.raises(ViewError) as exc:
        view.ReadViews("p1", "local", snapshot=old_snapshot, viewer=local_viewer())
    assert exc.value.code == REFRESH_REQUIRED
    with pytest.raises(ViewError) as exc:
        view.Decide("OPT-ACCEPT", 1, proof("OPT-ACCEPT"), viewer=local_viewer())
    assert exc.value.code == REFRESH_REQUIRED
    # already bound scope cannot be rebound
    with pytest.raises(ViewError) as exc:
        view.Decide("OPT-WAIT", 2, proof("OPT-WAIT"), viewer=local_viewer())
    assert exc.value.code == CONFLICT and exc.value.rule == "decision_already_bound"


def test_decide_request_id_idempotency_and_conflict():
    view = GoalView("p1", _decidable_source())
    first = view.Decide("OPT-WAIT", 1, proof("OPT-WAIT"), viewer=local_viewer(), request_id="req-dec-1")
    replay = view.Decide("OPT-WAIT", 1, proof("OPT-WAIT"), viewer=local_viewer(), request_id="req-dec-1")
    assert replay["replayed"] is True
    assert replay["operationId"] == first["operationId"]
    assert replay["binding"] == first["binding"]
    with pytest.raises(ViewError) as exc:
        view.Decide("OPT-ACCEPT", 1, proof("OPT-ACCEPT"), viewer=local_viewer(), request_id="req-dec-1")
    assert exc.value.code == IDEMPOTENCY_CONFLICT


def test_decide_proof_and_capability_validation():
    view = GoalView("p1", _decidable_source())
    bad_cases = [
        (proof("OPT-WAIT", user_identity=""), "proof_identity_missing"),
        (proof("OPT-WAIT", choice=""), "proof_choice_missing"),
        (proof("OPT-WAIT", choice="OPT-ACCEPT"), "proof_choice_mismatch"),
        (proof("OPT-WAIT", quote_or_selection=""), "proof_quote_missing"),
        (proof("OPT-WAIT", basis=""), "proof_basis_missing"),
        (proof("OPT-WAIT", credential_valid=False), "proof_credential_invalid"),
        (proof("OPT-WAIT", credential_valid="yes"), "proof_credential_invalid"),
        (proof("OPT-WAIT", project="p2"), "proof_project_mismatch"),
        (proof("OPT-WAIT", at="not-a-time"), "proof_time_invalid"),
    ]
    for bad_proof, rule in bad_cases:
        with pytest.raises(ViewError) as exc:
            view.Decide("OPT-WAIT", 1, bad_proof, viewer=local_viewer())
        assert exc.value.code == DENIED
        assert exc.value.rule == rule
    no_decide = Viewer.local("p1", capabilities=frozenset({CAP_READ}))
    with pytest.raises(ViewError) as exc:
        view.Decide("OPT-WAIT", 1, proof("OPT-WAIT"), viewer=no_decide)
    assert exc.value.code == DENIED and exc.value.rule == "capability_missing"
    with pytest.raises(ViewError) as exc:
        view.Decide("OPT-WAIT", 1, proof("OPT-WAIT"), viewer=customer_viewer())
    assert exc.value.code == DENIED
    with pytest.raises(ViewError) as exc:
        view.Decide("OPT-WAIT", 1, proof("OPT-WAIT"), project="p2", viewer=local_viewer())
    assert exc.value.code == DENIED and exc.value.rule == "project_boundary"
    with pytest.raises(ViewError) as exc:
        view.Decide("OPT-WAIT", "1", proof("OPT-WAIT"), viewer=local_viewer())
    assert exc.value.code == INVALID_ARGUMENT
    with pytest.raises(ViewError) as exc:
        view.Decide("OPT-WAIT", 5, proof("OPT-WAIT"), viewer=local_viewer())
    assert exc.value.code == CONFLICT and exc.value.rule == "scope_rev_unknown"


def test_decide_hidden_closed_and_blocked_decisions():
    view = GoalView("p1", _decidable_source())
    with pytest.raises(ViewError) as unknown:
        view.Decide("OPT-NOPE", 1, proof("OPT-NOPE"), viewer=local_viewer())
    assert unknown.value.code == NOT_FOUND
    assert unknown.value.rule == "option_not_found"
    superseded = GoalView("p1", sample("superseded"))
    # OPT-OLD belongs to a closed decision: hidden like a nonexistent option
    with pytest.raises(ViewError) as hidden:
        superseded.Decide("OPT-OLD", 1, proof("OPT-OLD"), viewer=local_viewer())
    assert hidden.value.code == unknown.value.code == NOT_FOUND
    assert hidden.value.rule == unknown.value.rule == "option_not_found"
    assert hidden.value.message == unknown.value.message
    # informational decision cannot be bound
    normal = GoalView("p1", sample("normal"))
    with pytest.raises(ViewError) as exc:
        normal.Decide("OPT-KEEP", 1, proof("OPT-KEEP"), viewer=local_viewer())
    assert exc.value.code == CONFLICT and exc.value.rule == "decision_not_open"
    # missing evidence blocks the decision (暂缓依赖决定)
    blocked = GoalView("p1", sample("missing_evidence"))
    with pytest.raises(ViewError) as exc:
        blocked.Decide("OPT-WAIT", 1, proof("OPT-WAIT"), viewer=local_viewer())
    assert exc.value.code == BLOCKED and exc.value.rule == "decision_deferred_by_evidence"
    assert "补证" in exc.value.alternative


def test_notify_rechecks_open_status_replays_and_suppresses_closed():
    source = open_set_source()
    view = GoalView("p1", source)
    viewer = local_viewer()
    first = view.Notify("EV-OPEN", "local", viewer=viewer)
    assert first["delivered"] is True and first["status"] == "delivered"
    assert first["item"]["eventId"] == "EV-OPEN"
    assert first["item"]["taskId"] == "T-OPEN-1"
    assert "请处理补测校验正文" in first["item"]["message"]
    replay = view.Notify("EV-OPEN", "local", viewer=viewer)
    assert replay["replayed"] is True and replay["delivered"] is True
    assert view.Reminders("p1", "local", viewer=viewer)["reminders"] == []
    # revoked closed notification is suppressed without repeating stale message
    suppressed = view.Notify("EV-CLOSED", "local", viewer=viewer)
    assert suppressed["delivered"] is False and suppressed["status"] == "suppressed"
    assert suppressed["item"] is None
    text = _text(suppressed)
    for forbidden in ("T-CLOSED-9", "敏感关闭原因", "历史关闭任务旧编号"):
        assert forbidden not in text
    unknown = view.Notify("EV-NOPE", "local", viewer=viewer)
    assert unknown["delivered"] is False and unknown["status"] == "not_found"
    assert unknown["item"] is None
    # closing the task before delivery suppresses queued notification
    view2 = GoalView("p1", source)
    new_tasks = tuple(
        replace(task, open=False, closed_category="ACCEPTED", close_reason="已完成关闭")
        if task.task_id == "T-OPEN-1"
        else task
        for task in source.tasks
    )
    view2.apply_source(replace(source, tasks=new_tasks))
    closed = view2.Notify("EV-OPEN", "local", viewer=viewer)
    assert closed["delivered"] is False and closed["status"] == "suppressed"
    assert closed["reason"] == "closed" and closed["item"] is None
    assert "已完成关闭" not in _text(closed)
    assert view2.Reminders("p1", "local", viewer=viewer)["reminders"] == []


def test_notify_audience_filter_customer_redaction_and_offline_hold():
    source = open_set_source()
    local_only_task = TaskItem(
        project="p1",
        task_id="T-LOCAL-ONLY",
        title="仅本地任务",
        owner="worker-a",
        owner_role="worker",
        next_action="execute",
        result="in_progress",
        customer_visible=False,
    )
    local_only_event = NotificationItem(
        event_id="EV-LOCAL",
        project="p1",
        kind="task_open",
        target_audience=("local",),
        task_id="T-LOCAL-ONLY",
        title="本地专属提醒",
        message="本地任务提醒",
        customer_message="不应外发",
        owner_role="worker",
    )
    source = replace(
        source,
        tasks=source.tasks + (local_only_task,),
        notifications=source.notifications + (local_only_event,),
    )
    view = GoalView("p1", source)
    customer = customer_viewer()
    # customer receives redacted customer_message without internal ids/details
    customer_receipt = view.Notify("EV-OPEN", "customer", viewer=customer)
    assert customer_receipt["delivered"] is True
    item = customer_receipt["item"]
    assert item["message"] == "校验正文待处理"
    assert "taskId" not in item and "decisionId" not in item and "ownerRole" not in item
    assert item["responsibleRole"] == "执行者"
    # local-only event is invisible to customer: same not_found as nonexistent
    hidden = view.Notify("EV-LOCAL", "customer", viewer=customer)
    missing = view.Notify("EV-NOPE", "customer", viewer=customer)
    assert hidden["status"] == missing["status"] == "not_found"
    assert hidden["delivered"] is False and missing["delivered"] is False
    assert hidden["item"] is None and missing["item"] is None
    # local viewer still gets the local-only event
    local_receipt = view.Notify("EV-LOCAL", "local", viewer=local_viewer())
    assert local_receipt["delivered"] is True
    # offline cannot prove open: held and not stored/dequeued
    view_off = GoalView("p1", source)
    held = view_off.Notify("EV-OPEN", "local", viewer=local_viewer(), online=False)
    assert held["delivered"] is False and held["status"] == "held"
    assert held["reason"] == "offline_unverified" and held["item"] is None
    delivered = view_off.Notify("EV-OPEN", "local", viewer=local_viewer(), online=True)
    assert delivered["delivered"] is True and delivered["replayed"] is False


def test_notify_capability_and_idempotency_conflict():
    view = GoalView("p1", open_set_source())
    no_notify = Viewer.local("p1", capabilities=frozenset({CAP_READ, CAP_OPEN_ITEMS}))
    with pytest.raises(ViewError) as exc:
        view.Notify("EV-OPEN", "local", viewer=no_notify)
    assert exc.value.code == DENIED and exc.value.rule == "capability_missing"
    with pytest.raises(ViewError) as exc:
        view.Notify("EV-OPEN", "customer", viewer=Viewer.customer("p1"))
    assert exc.value.code == DENIED and exc.value.rule == "external_basis_missing"
    first = view.Notify("EV-OPEN", "local", viewer=local_viewer(), request_id="req-n-1")
    replay = view.Notify("EV-OPEN", "local", viewer=local_viewer(), request_id="req-n-1")
    assert replay["replayed"] is True and replay["operationId"] == first["operationId"]
    with pytest.raises(ViewError) as exc:
        view.Notify("EV-NOPE", "local", viewer=local_viewer(), request_id="req-n-1")
    assert exc.value.code == IDEMPOTENCY_CONFLICT
    no_receive = Viewer.local("p1", capabilities=frozenset({CAP_READ, CAP_OPEN_ITEMS}))
    with pytest.raises(ViewError) as exc:
        view.Notify("EV-OPEN", "local", viewer=no_receive)
    assert exc.value.code == DENIED


def test_notify_decision_resolved_after_decision():
    source = sample("missing_evidence")
    acceptance = replace(source.acceptances[0], evidence_refs=("E1",), evidence_digests=(("E1", "sha256:aaa"),))
    evidence = replace(source.evidence[0], evidence_id="E1", alias="E1", digest="sha256:aaa", available=True, verified=True)
    decision_event = NotificationItem(
        event_id="EV-DECIDE",
        project="p1",
        kind="decision_pending",
        target_audience=("local",),
        decision_id="D1",
        title="待决定提醒",
        message="请决定是否等待补证",
        owner_role="user",
    )
    source = replace(source, acceptances=(acceptance,), evidence=(evidence,), notifications=(decision_event,))
    view = GoalView("p1", source)
    view.Decide("OPT-WAIT", 1, proof("OPT-WAIT"), viewer=local_viewer())
    receipt = view.Notify("EV-DECIDE", "local", viewer=local_viewer())
    assert receipt["delivered"] is False and receipt["status"] == "suppressed"
    assert receipt["reason"] == "resolved"


def test_register_requirement_edit_description_only_vs_substantive():
    view = GoalView("p1", sample("normal"))
    before = view.current_snapshot().to_dict()
    receipt = view.RegisterRequirementEdit(
        "R1",
        "designer",
        description="交接须可核实并保留凭据（说明补充，不改变语义）",
        now="2026-12-24T10:40:00Z",
    )
    assert receipt["substantive"] is False
    assert receipt["descriptionRev"] == "r2"
    assert receipt["substantiveRev"] == "r1"
    assert receipt["descriptionChanged"] is True
    updated = view.export_snapshot()["source"]["requirements"][0]
    assert updated["descriptionRev"] == "r2"
    assert updated["substantiveRev"] == "r1"
    assert receipt["seq"] == before["seq"] + 1
    assert receipt["snapshot"]["openSetVersion"] == before["openSetVersion"]
    # no effective change rejected
    with pytest.raises(ViewError) as exc:
        view.RegisterRequirementEdit("R1", "designer", description="交接须可核实并保留凭据（说明补充，不改变语义）")
    assert exc.value.code == INVALID_ARGUMENT and exc.value.rule == "no_effective_change"
    # substantive clause edit requires business decision command
    with pytest.raises(ViewError) as exc:
        view.RegisterRequirementEdit("R1", "designer", clauses=("交接可核实", "凭据须第三方签核"))
    assert exc.value.code == DENIED and exc.value.rule == "business_decision_required"
    substantive = view.RegisterRequirementEdit(
        "R1",
        "designer",
        clauses=("交接可核实", "凭据须第三方签核"),
        business_decision_id="DEC-42",
        now="2026-12-24T10:50:00Z",
    )
    assert substantive["substantive"] is True
    assert substantive["substantiveRev"] == "r2"
    assert substantive["businessDecisionId"] == "DEC-42"
    # unknown requirement / missing author
    with pytest.raises(ViewError) as exc:
        view.RegisterRequirementEdit("R-NOPE", "designer", description="x")
    assert exc.value.code == NOT_FOUND
    with pytest.raises(ViewError) as exc:
        view.RegisterRequirementEdit("R1", " ", description="x")
    assert exc.value.code == DENIED and exc.value.rule == "author_required"

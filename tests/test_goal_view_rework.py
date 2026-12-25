"""Rework negative tests for S2 findings F1-F7 (independent of happy-path suites)."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from test_goal_view_support import (
    SOURCE_REVS,
    customer_generator,
    customer_viewer,
    local_viewer,
    open_set_source,
    proof,
    sample,
)

from meta_flow.goal_view import (
    CAP_DECISIONS,
    CAP_EVIDENCE,
    CAP_GAPS,
    CAP_GOALS,
    CAP_OPEN_ITEMS,
    CAP_PROJECT,
    CAP_READ,
    CAP_TECHNICAL,
    CUSTOMER_DEFAULT_CAPABILITIES,
    DENIED,
    IDEMPOTENCY_CONFLICT,
    PROJECTION_KINDS,
    GoalView,
    NotificationItem,
    Viewer,
    ViewError,
)


def _text(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _keys(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _keys(item)


def _decidable_source():
    base = sample("missing_evidence")
    acceptance = replace(
        base.acceptances[0],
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


def test_project_views_rejects_audience_confusion_and_delivery_bypass():
    view = GoalView("p1", open_set_source())
    snapshot_id = view.current_snapshot().snapshot_id
    bare_customer = Viewer.customer(
        "p1",
        subject="cust-bare",
        capabilities=set(CUSTOMER_DEFAULT_CAPABILITIES) | {CAP_PROJECT},
    )
    with pytest.raises(ViewError) as exc:
        view.ProjectViews("status_report", snapshot_id, SOURCE_REVS, "local", "tpl-1", viewer=bare_customer)
    assert exc.value.code == DENIED and exc.value.rule == "audience_mismatch"
    tech_customer = Viewer.customer(
        "p1",
        subject="cust-tech",
        isolation_basis="i",
        privacy_basis="p",
        compliance_basis="c",
        capabilities=set(CUSTOMER_DEFAULT_CAPABILITIES) | {CAP_PROJECT, CAP_TECHNICAL},
    )
    with pytest.raises(ViewError) as exc:
        view.ProjectViews("task_packet", snapshot_id, SOURCE_REVS, "local", "tpl-1", viewer=tech_customer)
    assert exc.value.code == DENIED and exc.value.rule == "audience_mismatch"
    # Even on the customer audience, technical capability remains role confusion.
    with pytest.raises(ViewError) as exc:
        view.ProjectViews("task_packet", snapshot_id, SOURCE_REVS, "customer", "tpl-1", viewer=tech_customer)
    assert exc.value.code == DENIED and exc.value.rule == "role_confusion"
    # Customer audience still requires isolation/privacy/compliance bases.
    no_basis = Viewer.customer(
        "p1",
        subject="cust-no-basis",
        capabilities=set(CUSTOMER_DEFAULT_CAPABILITIES) | {CAP_PROJECT},
    )
    with pytest.raises(ViewError) as exc:
        view.ProjectViews("status_report", snapshot_id, SOURCE_REVS, "customer", "tpl-1", viewer=no_basis)
    assert exc.value.code == DENIED and exc.value.rule == "external_basis_missing"
    # delivery=False cannot be used by user-facing or customer calls to bypass filtering.
    with pytest.raises(ViewError) as exc:
        view.ProjectViews(
            "task_packet", snapshot_id, SOURCE_REVS, "local", "tpl-1", viewer=local_viewer(), delivery=False
        )
    assert exc.value.code == DENIED and exc.value.rule == "delivery_disable_denied"
    with pytest.raises(ViewError) as exc:
        view.ProjectViews(
            "task_packet",
            snapshot_id,
            SOURCE_REVS,
            "customer",
            "tpl-1",
            viewer=customer_generator(),
            delivery=False,
        )
    assert exc.value.code == DENIED and exc.value.rule == "delivery_disable_denied"
    # Only an authorized internal auditor may disable delivery filtering.
    audit = view.ProjectViews(
        "task_packet",
        snapshot_id,
        SOURCE_REVS,
        "internal_audit",
        "tpl-1",
        viewer=Viewer.auditor("p1"),
        delivery=False,
    )
    assert audit["deliveryApplied"] is False
    assert audit["fromCache"] is False


def test_projection_delivery_removes_closed_tasks_from_all_task_derived_entries():
    source = open_set_source()
    view = GoalView("p1", source)
    old_snapshot_id = view.current_snapshot().snapshot_id
    before = view.ProjectViews("status_report", old_snapshot_id, SOURCE_REVS, "local", "tpl-1", viewer=local_viewer())
    assert any(step.get("target") == "补测校验正文" for step in before["content"]["nextSteps"])
    closed_tasks = tuple(
        replace(task, open=False, closed_category="ACCEPTED", close_reason="已完成关闭")
        if task.task_id == "T-OPEN-1"
        else task
        for task in source.tasks
    )
    view.apply_source(replace(source, tasks=closed_tasks))
    expected_open = {
        "status_report": {
            "local": ("试点评估", "worker-b"),
            "customer": ("试点评估进行中", ""),
        },
        "handoff_report": {
            "local": ("试点评估", "worker-b"),
            "customer": ("试点评估进行中", ""),
        },
    }
    first_after = None
    for audience, viewer in (("local", local_viewer()), ("customer", customer_generator())):
        for kind in ("status_report", "handoff_report"):
            result = view.ProjectViews(kind, old_snapshot_id, SOURCE_REVS, audience, "tpl-1", viewer=viewer)
            if audience == "local" and kind == "status_report":
                first_after = result
            text = _text(result["content"])
            for forbidden in ("T-OPEN-1", "补测校验正文", "校验正文持续交付", "worker-a", "[已隐藏]"):
                assert forbidden not in text, (kind, audience, forbidden)
            target, owner_name = expected_open[kind][audience]
            assert target in text, (kind, audience, target)
            if owner_name:
                assert owner_name in text, (kind, audience, owner_name)
            if kind == "status_report":
                assert result["content"]["nextOwner"]["target"] == target
            else:
                assert result["content"]["takeoverSuggestions"][0]["target"] == target
                assert result["content"]["openResponsibilities"]
                assert result["content"]["rights"] == []
    local_handoff = view.ProjectViews(
        "handoff_report", old_snapshot_id, SOURCE_REVS, "local", "tpl-1", viewer=local_viewer()
    )
    assert [item["itemId"] for item in local_handoff["content"]["openResponsibilities"]] == ["T-OPEN-2"]
    assert "T-OPEN-1" not in _text(local_handoff["content"]["sourceRefs"])
    assert local_handoff["content"]["sourceRefs"]["rights"] == []
    customer_handoff = view.ProjectViews(
        "handoff_report", old_snapshot_id, SOURCE_REVS, "customer", "tpl-1", viewer=customer_generator()
    )
    assert [item["title"] for item in customer_handoff["content"]["openResponsibilities"]] == ["试点评估进行中"]
    # Cache key uses the current open-set version: old cached entry is not reused blindly.
    after = view.ProjectViews("status_report", old_snapshot_id, SOURCE_REVS, "local", "tpl-1", viewer=local_viewer())
    assert first_after is not None and first_after["fromCache"] is False
    assert first_after["cacheKey"] != before["cacheKey"]
    assert first_after["deliveryOpenSetVersion"] > before["deliveryOpenSetVersion"]
    assert after["fromCache"] is True
    assert after["digest"] == first_after["digest"]
    assert "T-OPEN-1" not in _text(after["content"])


def test_projections_strip_evidence_and_technical_by_capability():
    source = open_set_source()
    view = GoalView("p1", source)
    snapshot_id = view.current_snapshot().snapshot_id
    base_caps = {
        CAP_READ,
        CAP_GOALS,
        CAP_OPEN_ITEMS,
        CAP_DECISIONS,
        CAP_GAPS,
        CAP_PROJECT,
    }
    no_evidence = Viewer.local("p1", capabilities=frozenset(base_caps))
    for kind in PROJECTION_KINDS:
        result = view.ProjectViews(kind, snapshot_id, SOURCE_REVS, "local", "tpl-1", viewer=no_evidence)
        text = _text(result["content"])
        keys = set(_keys(result["content"]))
        for hidden_key in (
            "evidenceAliases",
            "evidenceIds",
            "evidenceRefs",
            "necessaryEvidenceRefs",
            "missingEvidence",
            "conflictEvidence",
            "evidenceAvailable",
            "verificationRefs",
            "acceptanceId",
        ):
            assert hidden_key not in keys, (kind, hidden_key)
        assert "E1" not in text, kind
        assert "A1" not in text, kind
        source_refs = result["content"].get("sourceRefs", {})
        assert "acceptances" not in source_refs, kind
        assert "evidence" not in source_refs, kind
    # Non-technical viewer with view.evidence: raw evidence ids never appear.
    raw_evidence = replace(source.evidence[0], evidence_id="artifact://p1/e7", alias="E1")
    raw_source = replace(
        source,
        acceptances=(replace(source.acceptances[0], evidence_refs=("artifact://p1/e7",)),),
        evidence=(raw_evidence,),
    )
    raw_view = GoalView("p1", raw_source)
    raw_snapshot_id = raw_view.current_snapshot().snapshot_id
    no_technical = Viewer.local("p1", capabilities=frozenset(base_caps | {"view.evidence"}))
    for kind in PROJECTION_KINDS:
        result = raw_view.ProjectViews(kind, raw_snapshot_id, SOURCE_REVS, "local", "tpl-1", viewer=no_technical)
        text = _text(result["content"])
        keys = set(_keys(result["content"]))
        assert "artifact://p1/e7" not in text, kind
        for hidden_key in ("scopePaths", "allowedPaths", "evidenceIds", "acceptanceId", "binding", "cost", "optionId"):
            assert hidden_key not in keys, (kind, hidden_key)
        source_refs = result["content"].get("sourceRefs", {})
        assert "evidence" not in source_refs, kind
        assert "acceptances" not in source_refs, kind
    # Technical viewer keeps technical detail (positive control).
    technical_result = raw_view.ProjectViews(
        "verification_summary", raw_snapshot_id, SOURCE_REVS, "local", "tpl-1", viewer=local_viewer()
    )
    assert "artifact://p1/e7" in _text(technical_result["content"])


@pytest.mark.parametrize("actual", ["", None, "  "])
def test_empty_actual_digest_is_not_matched_evidence(actual):
    base = sample("missing_evidence")
    acceptance = replace(
        base.acceptances[0],
        evidence_refs=("E1",),
        evidence_digests=(("E1", "sha256:expected"),),
        outcome_alias="不应达成",
    )
    evidence = replace(
        base.evidence[0],
        evidence_id="E1",
        alias="E1",
        digest=actual,
        available=True,
        verified=True,
        verification_reason=None,
    )
    view = GoalView("p1", replace(base, acceptances=(acceptance,), evidence=(evidence,)))
    env = view.ReadViews("p1", "local", viewer=local_viewer())
    goal = env["goals"][0]
    assert goal["achieved"] is False
    assert goal["status"] == "missing_evidence"
    assert env["gaps"][0]["type"] == "missing_evidence"
    assert all(gap["type"] != "conflict" for gap in env["gaps"])
    summary = view.ProjectViews(
        "verification_summary",
        view.current_snapshot().snapshot_id,
        SOURCE_REVS,
        "local",
        "tpl-1",
        viewer=local_viewer(),
    )
    item = summary["content"]["items"][0]
    assert item["reverifyStatus"] != "verified_available"
    assert item["canReusePass"] is False
    assert item["missingEvidence"] == ["E1"]
    assert summary["content"]["reverifyItems"]
    view.apply_source(replace(base, acceptances=(acceptance,), evidence=(replace(evidence, digest="sha256:expected"),)))
    assert view.ReadViews("p1", "local", viewer=local_viewer())["goals"][0]["achieved"]
    recovered = view.ProjectViews(
        "verification_summary", view.current_snapshot().snapshot_id, SOURCE_REVS, "local", viewer=local_viewer()
    )
    assert recovered["content"]["items"][0]["canReusePass"] is True


def test_decide_idempotent_replay_without_at_across_clock_progress():
    clock = {"now": "2026-12-24T10:00:00Z"}
    view = GoalView("p1", _decidable_source(), clock=lambda: clock["now"])
    payload = proof("OPT-WAIT")
    payload.pop("at")
    first = view.Decide("OPT-WAIT", 1, payload, viewer=local_viewer(), request_id="req-no-at")
    assert first["replayed"] is False
    assert first["proof"]["at"] == clock["now"]
    clock["now"] = "2026-12-24T10:00:05Z"
    replay = view.Decide("OPT-WAIT", 1, payload, viewer=local_viewer(), request_id="req-no-at")
    assert replay["replayed"] is True
    assert replay["operationId"] == first["operationId"]
    assert replay["binding"] == first["binding"]
    # Explicit proof times still participate in the idempotency digest.
    view2 = GoalView("p1", _decidable_source())
    view2.Decide(
        "OPT-WAIT",
        1,
        proof("OPT-WAIT", at="2026-12-24T10:00:00Z"),
        viewer=local_viewer(),
        request_id="req-with-at",
    )
    with pytest.raises(ViewError) as exc:
        view2.Decide(
            "OPT-WAIT",
            1,
            proof("OPT-WAIT", at="2026-12-24T10:00:01Z"),
            viewer=local_viewer(),
            request_id="req-with-at",
        )
    assert exc.value.code == IDEMPOTENCY_CONFLICT


def test_notify_not_redelivered_after_source_update_and_new_request_id():
    tick = {"n": 0}

    def clock() -> str:
        tick["n"] += 1
        return f"2026-12-24T10:00:{tick['n']:02d}Z"

    source = open_set_source()
    view = GoalView("p1", source, clock=clock)
    first = view.Notify("EV-OPEN", "local", viewer=local_viewer(), request_id="req-1")
    assert first["delivered"] is True and first["replayed"] is False
    assert view.Reminders("p1", "local", viewer=local_viewer())["reminders"] == []
    # Business update carries the original notification rows (dequeued/revoked reset).
    updated_tasks = tuple(
        replace(task, title=task.title + "（更新）") if task.task_id == "T-OPEN-2" else task
        for task in source.tasks
    )
    view.apply_source(replace(source, tasks=updated_tasks))
    replay = view.Notify("EV-OPEN", "local", viewer=local_viewer())
    assert replay["replayed"] is True and replay["delivered"] is True
    assert replay["operationId"] == first["operationId"]
    second = view.Notify("EV-OPEN", "local", viewer=local_viewer(), request_id="req-2")
    assert second["replayed"] is True and second["delivered"] is True
    assert second["operationId"] == first["operationId"]
    assert second["time"] == first["time"]
    assert second["seq"] == first["seq"]
    assert view.Reminders("p1", "local", viewer=local_viewer())["reminders"] == []
    # Revoked terminal state also survives a source update that carries the original row.
    source2 = open_set_source()
    view2 = GoalView("p1", source2)
    closed_tasks = tuple(
        replace(task, open=False, closed_category="ACCEPTED", close_reason="已完成关闭")
        if task.task_id == "T-OPEN-1"
        else task
        for task in source2.tasks
    )
    view2.apply_source(replace(source2, tasks=closed_tasks))
    view2.apply_source(source2)
    suppressed = view2.Notify("EV-OPEN", "local", viewer=local_viewer(), request_id="req-after-reopen")
    assert suppressed["delivered"] is False
    assert suppressed["status"] == "suppressed"
    assert suppressed["reason"] == "revoked"


def test_customer_redaction_never_falls_back_to_internal_text():
    source = open_set_source()
    raw_task = replace(
        source.tasks[0],
        title="内部敏感标题-API密钥轮换",
        customer_summary="",
        owner="internal-owner",
    )
    view = GoalView("p1", replace(source, tasks=(raw_task,) + source.tasks[1:]))
    customer_env = view.ReadViews("p1", "customer", viewer=customer_viewer())
    customer_text = _text(customer_env)
    assert "内部敏感标题-API密钥轮换" not in customer_text
    assert "internal-owner" not in customer_text
    assert any(item.get("title") == "试点评估进行中" for item in customer_env["openItems"])
    # Task packet also hides tasks lacking a redacted customer summary.
    snapshot_id = view.current_snapshot().snapshot_id
    packet = view.ProjectViews(
        "task_packet", snapshot_id, SOURCE_REVS, "customer", "tpl-1", viewer=customer_generator()
    )
    assert "内部敏感标题-API密钥轮换" not in _text(packet["content"])
    assert {task["taskId"] for task in packet["content"]["tasks"]} == {"T-OPEN-2"}
    # Missing customer_message: hidden from customer, still deliverable locally.
    raw_event = NotificationItem(
        event_id="EV-RAW",
        project="p1",
        kind="task_open",
        target_audience=("local", "customer"),
        task_id="T-OPEN-2",
        title="内部提醒标题-敏感",
        message="内部消息",
        customer_message="",
        owner_role="worker",
    )
    view2 = GoalView("p1", replace(source, notifications=source.notifications + (raw_event,)))
    receipt = view2.Notify("EV-RAW", "customer", viewer=customer_viewer())
    assert receipt["delivered"] is False
    assert receipt["status"] == "not_found"
    receipt_text = _text(receipt)
    assert "内部提醒标题-敏感" not in receipt_text
    assert "内部消息" not in receipt_text
    local_receipt = view2.Notify("EV-RAW", "local", viewer=local_viewer())
    assert local_receipt["delivered"] is True
    assert "内部提醒标题-敏感" in _text(local_receipt)
    reminders = view2.Reminders("p1", "customer", viewer=customer_viewer())["reminders"]
    assert all(item.get("eventId") != "EV-RAW" for item in reminders)
    # Decision option without customer_impact never exposes the internal impact text.
    missing_evidence = GoalView("p1", sample("missing_evidence"))
    cust_env = missing_evidence.ReadViews("p1", "customer", viewer=customer_viewer())
    decision_text = _text(cust_env["decisions"])
    assert "暂缓交付" not in decision_text
    assert "缺证放行风险" not in decision_text
    assert "影响待评估" in decision_text
    # Goal without customer_summary is hidden from external customers.
    bare_goal = replace(sample("missing_evidence").goals[0], customer_summary="", title="内部目标标题-秘密")
    goal_view = GoalView("p1", replace(sample("missing_evidence"), goals=(bare_goal,)))
    goal_env = goal_view.ReadViews("p1", "customer", viewer=customer_viewer())
    assert "内部目标标题-秘密" not in _text(goal_env)
    assert goal_env["goals"] == []


@pytest.mark.parametrize("change", ["closed", "removed", "hidden", "no_summary"])
def test_historical_projection_filters_before_deriving_tasks_and_rights(change):
    source = open_set_source()
    task = replace(source.tasks[0], result="rework", next_action="rework")
    source = replace(source, tasks=(task, *source.tasks[1:]))
    view = GoalView("p1", source)
    old = view.current_snapshot().snapshot_id
    changes = {
        "closed": {"open": False},
        "removed": {},
        "hidden": {"customer_visible": False},
        "no_summary": {"customer_summary": "  "},
    }
    kept = () if change == "removed" else (replace(task, **changes[change]),)
    view.apply_source(replace(source, tasks=(*kept, *source.tasks[1:])))
    viewers = [customer_generator()]
    if change in {"closed", "removed"}:
        viewers.append(local_viewer())
    for viewer in viewers:
        for kind in PROJECTION_KINDS:
            for cached in (False, True):
                report = view.ProjectViews(kind, old, SOURCE_REVS, viewer.audience, viewer=viewer)
                assert report["fromCache"] is cached
                body = _text(report["content"])
                for private in (task.task_id, task.title, task.customer_summary, task.owner, "_taskRef"):
                    assert private not in body, (kind, private)
                if kind in {"task_packet", "status_report", "handoff_report"}:
                    assert "试点评估" in body
                if kind == "handoff_report":
                    assert report["content"]["rights"] == []


@pytest.mark.parametrize("granted", [CAP_EVIDENCE, CAP_TECHNICAL])
def test_restricted_projection_hides_references_in_gap_text_and_trace(granted):
    source = open_set_source()
    ref = "artifact://p1/missing-raw"
    evidence = replace(source.evidence[0], evidence_id=ref, alias="公开别名", available=False)
    acceptance = replace(source.acceptances[0], acceptance_id="ACC-PRIVATE", evidence_refs=(ref,))
    view = GoalView("p1", replace(source, acceptances=(acceptance,), evidence=(evidence,)))
    viewer = local_viewer(capabilities={CAP_PROJECT, CAP_READ, CAP_OPEN_ITEMS, CAP_GOALS, CAP_GAPS, granted})
    for kind in PROJECTION_KINDS:
        report = view.ProjectViews(kind, view.current_snapshot().snapshot_id, SOURCE_REVS, "local", viewer=viewer)
        body = _text(report["content"])
        assert ref not in body, kind
        assert "ACC-PRIVATE" not in body, kind
        if granted != CAP_EVIDENCE:
            assert "公开别名" not in body
        elif kind == "verification_summary":
            assert "公开别名" in body


@pytest.mark.parametrize("audience", ["local", "customer"])
def test_notify_replay_cannot_repeat_closed_content(audience):
    source = open_set_source()
    view = GoalView("p1", source)
    viewer = customer_viewer() if audience == "customer" else local_viewer()
    original = view.Notify("EV-OPEN", audience, viewer=viewer, request_id="first")
    assert original["delivered"]
    view.apply_source(replace(source, tasks=(replace(source.tasks[0], open=False), *source.tasks[1:])))
    for request in ("first", "second", None):
        receipt = view.Notify("EV-OPEN", audience, viewer=viewer, request_id=request)
        assert receipt["item"] is None
        assert receipt["delivered"] is False
        if audience == "customer":
            assert receipt["status"] == receipt["reason"] == "not_found"


def test_customer_projection_never_uses_internal_requirement_or_capability_titles():
    source = open_set_source()
    req = replace(source.requirements[0], title="内部需求", customer_summary="")
    cap = replace(source.capabilities[0], title="内部能力", customer_summary="")
    view = GoalView("p1", replace(source, requirements=(req,), capabilities=(cap,)))
    for kind in PROJECTION_KINDS:
        report = view.ProjectViews(
            kind, view.current_snapshot().snapshot_id, SOURCE_REVS, "customer", viewer=customer_generator()
        )
        assert "内部" not in _text(report["content"]), kind

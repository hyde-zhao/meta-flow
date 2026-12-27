"""Open-set filtering and user-visible view tests (CHG-0040 customer example)."""

from __future__ import annotations

import json

from test_task_flow_support import (
    at,
    make_flow,
    make_task,
    manager,
    reviewer,
    submit_ready,
    worker,
    write,
)
from test_task_flow_support import (
    evidence as ev_ref,
)

from meta_flow.task_flow import (
    ConfirmationProof,
    ExceptionItemSpec,
    ExceptionSpec,
    ItemDecision,
    NotificationRecord,
    OpenSnapshot,
    OutcomeRecord,
    TaskFlowError,
    TaskViews,
    redact_closed_references,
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


def _pilot_spec() -> ExceptionSpec:
    return ExceptionSpec(
        reason="异常终止试点",
        loss="试点缺口保留",
        disposition_plan="由 Manager 留存风险",
        responsible_person="manager1",
        evidence_version="v1",
        expires_at=at(hours=2),
        request_id="exc-pilot",
        items=(
            ExceptionItemSpec(
                item_id="pilot-gap",
                description="试点缺口保留",
                impact="试点缺口保留",
                options=("confirm_abandon", "retain_rework", "transfer"),
            ),
        ),
        authorized_user="alice",
    )


def build_customer_scenario():
    flow = make_flow(
        [
            make_task("body", title="Body Check Card", with_review=False),
            make_task("retest", title="补测", with_review=True),
            make_task("pilot", title="Pilot Task Card", with_review=False),
        ]
    )
    # body: accepted but pending close check (open)
    submit_ready(
        flow,
        task_id="body",
        files=[write("src/a/body.py", digest="d1", previous_digest="d0")],
        now=at(),
    )
    body = flow.task("A", "body")
    flow.Resolve(
        body.rev,
        "accept",
        "body accepted, pending final check",
        remaining=["final body check"],
        task_key=("A", "body"),
        actor=manager("A"),
        now=at(minutes=2),
    )
    # retest: rejected pending rework (open)
    submit_ready(
        flow,
        task_id="retest",
        files=[write("src/a/retest.py", digest="d1", previous_digest="d0")],
        now=at(minutes=1),
    )
    retest = flow.task("A", "retest")
    flow.Resolve(
        retest.rev,
        "rework",
        "补测 needs more cases",
        remaining=["add cases"],
        task_key=("A", "retest"),
        actor=manager("A"),
        new_session_id="sess-retest-2",
        now=at(minutes=3),
    )
    # pilot: awaiting abnormal user confirmation (open)
    pilot = flow.task("A", "pilot")
    flow.Resolve(
        pilot.rev,
        "cancel",
        "terminate pilot",
        exception=_pilot_spec(),
        task_key=("A", "pilot"),
        actor=manager("A"),
        request_id="resolve-pilot",
        now=at(minutes=4),
    )
    return flow


def close_customer_scenario(flow):
    # 1. body close check completed
    body = flow.task("A", "body")
    flow.Resolve(
        body.rev,
        "accept",
        "body close check done",
        clear_obligations=True,
        task_key=("A", "body"),
        actor=manager("A"),
        now=at(minutes=10),
    )
    # 2. retest rework complete, reviewed and accepted
    retest = flow.task("A", "retest")
    lease = retest.current_lease
    assert lease is not None
    flow.Submit(
        lease,
        retest.rev,
        [],
        [ev_ref("e-retest", "d-retest", 30)],
        files=[write("src/a/retest.py", digest="d2", previous_digest="d1")],
        actor=worker("A", "worker1", "sess-retest-2"),
        now=at(minutes=11),
    )
    retest = flow.task("A", "retest")
    flow.Resolve(
        retest.rev,
        "PASS",
        "retest round passed",
        task_key=("A", "retest"),
        actor=reviewer(subject="rev2", session_id="sess-r2"),
        now=at(minutes=12),
    )
    retest = flow.task("A", "retest")
    flow.Resolve(
        retest.rev,
        "accept",
        "retest accepted",
        clear_obligations=True,
        task_key=("A", "retest"),
        actor=manager("A"),
        now=at(minutes=13),
    )
    # 3. pilot: user confirms per item and task closes normally-abnormal
    proof = ConfirmationProof(
        user_identity="alice",
        decision="confirm",
        quote_or_selection="确认放弃本项",
        at=at(minutes=14),
        basis="用户逐项确认",
        credential_valid=True,
        items=(
            ItemDecision(
                item_id="pilot-gap",
                decision="confirm_abandon",
                user_identity="alice",
                quote_or_selection="确认放弃本项",
                at=at(minutes=14),
                basis="用户逐项确认",
            ),
        ),
    )
    flow.ConfirmClose("exc-pilot", "confirm", proof, now=at(minutes=14))


def test_customer_example_before_and_after_all_visible_exits():
    flow = build_customer_scenario()
    notification = NotificationRecord(
        notification_id="n-pilot",
        project="A",
        task_id="pilot",
        message="请决定是否放弃试点",
    )
    before = TaskViews(
        flow.tasks(),
        outcomes=flow.list_outcomes("A"),
        notifications=[notification],
        open_set_version=1,
    )
    listing = before.list_tasks("A")
    assert listing.total == 3
    assert {i.task_id for i in listing.items} == {"body", "retest", "pilot"}
    search = before.search_tasks("A", "补测")
    assert search.total == 1
    assert search.search_hits == 1
    assert search.items[0].task_id == "retest"
    assert before.count("A") == 3
    assert before.detail("retest", viewer_project="A") is not None
    summary = before.summary("A")
    assert summary["open_count"] == 3
    assert len(summary["pending_decisions"]) == 1
    assert summary["pending_decisions"][0]["task_id"] == "pilot"
    assert summary["risks"]
    assert "试点缺口保留" in json.dumps(summary, ensure_ascii=False)
    pending = before.pending_decisions("A")
    assert pending.total == 1
    assert pending.items[0].task_id == "pilot"
    assert before.my_queue("A", "manager1").total >= 1
    assert len(before.recommendations("A")) == 3
    handoff = before.handoff("A")
    assert len(handoff["open_tasks"]) == 3
    notes = before.notifications("A")
    assert [n["notification_id"] for n in notes] == ["n-pilot"]

    # close all three
    close_customer_scenario(flow)
    after = TaskViews(
        flow.tasks(),
        outcomes=flow.list_outcomes("A"),
        notifications=[notification],
        open_set_version=1,
    )
    listing_after = after.list_tasks("A")
    assert listing_after.items == ()
    assert listing_after.total == 0
    search_after = after.search_tasks("A", "补测")
    assert search_after.items == ()
    assert search_after.total == 0
    assert search_after.search_hits == 0
    assert after.count("A") == 0
    assert after.detail("retest", viewer_project="A") is None
    assert after.detail("body", viewer_project="A") is None
    assert after.detail("pilot", viewer_project="A") is None
    summary_after = after.summary("A")
    assert summary_after["open_count"] == 0
    assert summary_after["open_tasks"] == []
    assert summary_after["pending_decisions"] == []
    assert after.pending_decisions("A").total == 0
    assert after.my_queue("A", "manager1").total == 0
    assert after.recommendations("A") == []
    assert after.notifications("A") == []
    assert notification.revoked is True
    assert notification.active is False
    assert after.dequeue_notification("n-pilot", viewer_project="A") is None
    handoff_after = after.handoff("A")
    assert handoff_after["open_tasks"] == []
    # outcomes remain traceable, risks retain the gap without task references
    assert handoff_after["outcomes"]
    assert all("task_id" not in o for o in handoff_after["outcomes"])
    assert handoff_after["risks"]
    risk = handoff_after["risks"][0]
    assert "缺口" in risk["gap"] or "试点缺口保留" in risk["gap"]
    assert "task_id" not in risk
    assert risk["owner"] == "manager1"
    # closed task ids / titles / confirmation quotes do not leak in user exits
    exported = json.dumps(
        [
            listing_after.to_dict(),
            search_after.to_dict(),
            summary_after,
            handoff_after,
            after.recommendations("A"),
            after.notifications("A"),
        ],
        ensure_ascii=False,
    )
    for leaked in (
        "Body Check Card",
        "Pilot Task Card",
        "body",
        "pilot",
        "确认放弃本项",
        "用户逐项确认",
    ):
        assert leaked not in exported, f"leaked closed reference: {leaked}"
    # outcomes keep evidence aliases / availability without task path
    customer_handoff = after.handoff("A", audience="customer")
    assert customer_handoff["outcomes"]
    for outcome in customer_handoff["outcomes"]:
        assert set(outcome).issuperset({"outcome_alias", "evidence_aliases", "evidence_available"})
        assert "task_id" not in outcome
        assert "title" not in outcome
        assert "path" not in outcome
    # internal audit still has full close details
    auditor = manager("A", "auditor", "sess-audit", internal_audit=True)
    audit = after.internal_audit(auditor)
    closed_ids = {c["task_id"] for c in audit["closed_tasks"]}
    assert closed_ids == {"body", "retest", "pilot"}
    pilot_audit = next(c for c in audit["closed_tasks"] if c["task_id"] == "pilot")
    assert pilot_audit["close"]["category"] == "abnormal_user_confirmed"
    assert "异常终止试点" in pilot_audit["close_reason"]
    assert pilot_audit["close"]["confirmation_records"]
    assert {r["user_identity"] for r in pilot_audit["close"]["confirmation_records"]} == {"alice"}
    assert pilot_audit["exception_requests"][0]["request_id"] == "exc-pilot"
    body_outcomes = after.outcomes
    assert body_outcomes


def test_stale_snapshots_caches_and_async_queues_revalidate_open_set():
    flow = build_customer_scenario()
    before = TaskViews(flow.tasks(), outcomes=flow.list_outcomes("A"), open_set_version=3)
    snapshot = before.current_snapshot()
    assert isinstance(snapshot, OpenSnapshot)
    assert len(snapshot.open_ids) == 3
    close_customer_scenario(flow)
    after = TaskViews(flow.tasks(), outcomes=flow.list_outcomes("A"), open_set_version=3)
    # old snapshot no longer matches the current open set
    stale = after.list_tasks("A", snapshot=snapshot)
    assert stale.revalidation_required is True
    assert stale.reason == "stale_snapshot_open_set"
    assert stale.items == ()
    assert stale.total == 0
    assert after.search_tasks("A", "补测", snapshot=snapshot).total == 0
    assert after.detail("retest", viewer_project="A", snapshot=snapshot) is None
    assert after.count("A", snapshot=snapshot) == 0
    assert after.summary("A", snapshot=snapshot)["revalidation_required"] is True
    assert after.handoff("A", snapshot=snapshot)["revalidation_required"] is True
    assert after.notifications("A", snapshot=snapshot) == []
    stale_version = OpenSnapshot(version=1, open_ids=snapshot.open_ids)
    assert after.list_tasks("A", snapshot=stale_version).reason == "stale_snapshot_version"
    # cannot validate current open set -> do not return tasks
    no_validation = TaskViews(flow.tasks(), outcomes=flow.list_outcomes("A"))
    blocked = no_validation.list_tasks("A", validate_current=False)
    assert blocked.revalidation_required is True
    assert blocked.reason == "cannot_validate_current_open_set"
    assert blocked.items == ()
    assert no_validation.dequeue_notification(
        "n-x", viewer_project="A", validate_current=False
    ) is None


def test_project_isolation_and_internal_audit_authorization():
    flow = make_flow(
        [
            make_task("a1", project="A", with_review=False),
            make_task("b1", project="B", with_review=False),
        ]
    )
    views = TaskViews(flow.tasks(), open_set_version=0)
    a_list = views.list_tasks("A")
    assert [i.task_id for i in a_list.items] == ["a1"]
    assert views.list_tasks("B").total == 1
    assert views.list_tasks("A", project_allowed=False).total == 0
    assert views.detail("b1", viewer_project="A") is None
    # internal audit requires explicit internal authorization and stays in project
    _expect_error(
        lambda: views.internal_audit(worker("A")),
        "DENIED",
        "internal_audit_authorized",
    )
    auditor_a = manager("A", "aud-a", internal_audit=True)
    audit_a = views.internal_audit(auditor_a)
    assert audit_a["project"] == "A"
    assert all(c["project"] == "A" for c in audit_a["closed_tasks"])
    # cross-project view actor does not expand visibility
    assert views.detail("b1", viewer_project="A", actor=worker("B")) is None


def test_customer_evidence_redaction_and_unavailable_original_note():
    outcome = OutcomeRecord(
        outcome_id="outcome:A:body",
        alias="outcome-abc123",
        project="A",
        task_id="body",
        title="Body Check Card",
        result="accepted",
        evidence_refs=("artifact://A/e1", "artifact://A/e2"),
        evidence_available=False,
    )
    closed_task = make_task("body", title="Body Check Card", with_review=False)
    closed_task.open = False
    views = TaskViews([closed_task], outcomes=[outcome], open_set_version=0)
    customer = views.customer_outcomes("A")
    assert customer[0]["outcome_alias"] == "outcome-abc123"
    assert customer[0]["evidence_available"] is False
    assert customer[0]["note"] == "原件不可用，未重新验证"
    blob = json.dumps(customer, ensure_ascii=False)
    assert "body" not in blob
    assert "Body Check Card" not in blob
    assert "artifact://" not in blob
    user_outcomes = views.summary("A")["outcomes"]
    user_blob = json.dumps(user_outcomes, ensure_ascii=False)
    assert "task_id" not in user_outcomes[0]
    assert "body" not in user_blob
    assert "Body Check Card" not in user_blob
    text = redact_closed_references(
        "成果见 body，原路径 /tmp/body.py，标题 Body Check Card",
        ["body", "Body Check Card", "/tmp/body.py"],
    )
    assert "body" not in text
    assert "Body Check Card" not in text
    assert "已关闭" in text


def test_pagination_and_sort_apply_after_open_filter_and_closed_excluded():
    tasks = []
    for i in range(15):
        tasks.append(make_task(f"open-{i:02d}", with_review=False))
    closed = make_task("closed-01", with_review=False, title="Closed Card")
    closed.open = False
    closed.result = "final_rejected"
    closed.close = None  # inconsistent closed state is also hidden
    tasks.append(closed)
    views = TaskViews(tasks, open_set_version=0)
    page = views.list_tasks("A", page=1, page_size=5)
    assert page.total == 15
    assert len(page.items) == 5
    assert all(not i.task_id.startswith("closed") for i in page.items)
    page3 = views.list_tasks("A", page=3, page_size=5)
    assert len(page3.items) == 5
    assert page3.total == 15
    assert views.search_tasks("A", "Closed Card").total == 0
    assert views.detail("closed-01", viewer_project="A") is None
    # sort by task_id after open filter
    assert [i.task_id for i in views.list_tasks("A", page_size=3).items] == [
        "open-00",
        "open-01",
        "open-02",
    ]

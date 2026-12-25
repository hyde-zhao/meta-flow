"""Read-side tests: ReadViews scenarios, fixed watermark, filtering, leakage and redaction."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from test_goal_view_support import (
    customer_viewer,
    forbidden_strings,
    local_viewer,
    open_set_source,
    sample,
)

from meta_flow.goal_view import (
    CAP_DECISIONS,
    CAP_GAPS,
    CAP_GOALS,
    CAP_OPEN_ITEMS,
    CAP_READ,
    DENIED,
    INVALID_CURSOR,
    REFRESH_REQUIRED,
    GoalView,
    TaskItem,
    Viewer,
    ViewError,
)
from meta_flow.goal_view.util import canonical_json


def _keys(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _keys(item)


def _text(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def test_normal_scenario_three_views_and_decision_basis():
    view = GoalView("p1", sample("normal"))
    env = view.ReadViews("p1", "local", viewer=local_viewer())
    assert env["generation"] == 1 and env["seq"] == 1 and env["asOf"] == "2026-12-24T10:00:00Z"
    goal = env["goals"][0]
    assert goal["status"] == "achieved" and goal["statusLabel"] == "已达成"
    assert goal["achieved"] is True
    assert goal["evidenceAliases"] == ["E1"]
    assert goal["outcomes"][0]["outcomeAlias"] == "换机交接已验证"
    assert env["openItems"] == []
    assert env["gaps"] == []
    decision = env["decisions"][0]
    assert decision["status"] == "informational"
    assert decision["selectedOptionId"] == "OPT-KEEP"
    options = {item["optionId"]: item for item in decision["options"]}
    assert options["OPT-KEEP"]["cost"] == "低"
    assert options["OPT-KEEP"]["impact"] == "不改变验收事实"
    assert options["OPT-KEEP"]["deadline"] == "2027-01-10"
    assert options["OPT-KEEP"]["alternatives"] == ["重写全文"]
    assert env["nextOwner"] is None
    # three views share the same fixed watermark
    for name in ("progress", "myQueue", "designDecisions"):
        sub = env["views"][name]
        assert sub["generation"] == env["generation"]
        assert sub["seq"] == env["seq"]
        assert sub["asOf"] == env["asOf"]
        assert sub["freshness"] == env["freshness"]
    assert env["views"]["progress"]["goals"] == env["goals"]
    assert env["views"]["designDecisions"]["decisions"] == env["decisions"]


def test_missing_evidence_scenario():
    view = GoalView("p1", sample("missing_evidence"))
    env = view.ReadViews("p1", "local", viewer=local_viewer())
    goal = env["goals"][0]
    assert goal["status"] == "missing_evidence" and goal["statusLabel"] == "待验证"
    assert goal["achieved"] is False
    gap = env["gaps"][0]
    assert gap["type"] == "missing_evidence"
    assert gap["owner"] == "maintainer" and gap["ownerRole"] == "maintainer"
    assert gap["nextAction"] == "补证"
    assert gap["evidenceIds"] == ["E2"]
    assert len(env["openItems"]) == 1
    item = env["openItems"][0]
    assert item["kind"] == "evidence_gap"
    assert item["owner"] == "maintainer"
    assert item["nextAction"] == "补证"
    assert env["nextOwner"]["owner"] == "maintainer"
    decision = env["decisions"][0]
    assert decision["status"] == "deferred"
    assert decision["statusLabel"] == "暂缓依赖决定"
    assert decision["blockedBy"][0]["type"] == "missing_evidence"
    # myQueue uses viewer responsibility (maintainer)
    maintainer = local_viewer(subject="maintainer", role="maintainer")
    queue = view.ReadViews("p1", "local", viewer=maintainer)["views"]["myQueue"]
    assert queue["total"] == 1
    assert queue["items"][0]["kind"] == "evidence_gap"
    operator_queue = env["views"]["myQueue"]
    assert operator_queue["total"] == 0


def test_conflict_scenario():
    view = GoalView("p1", sample("conflict"))
    env = view.ReadViews("p1", "local", viewer=local_viewer())
    goal = env["goals"][0]
    assert goal["status"] == "conflict" and goal["statusLabel"] == "待核对"
    gap = env["gaps"][0]
    assert gap["type"] == "conflict"
    assert gap["owner"] == "author" and gap["nextAction"] == "核两稿"
    assert gap["conflictVersions"] == ["正文稿 A", "正文稿 B"]
    assert "验证" in gap["reverifyImpact"]
    item = env["openItems"][0]
    assert item["kind"] == "conflict_review"
    assert item["ownerLabel"] == "作者 核两稿"
    decision = env["decisions"][0]
    assert decision["status"] == "conflict"
    assert decision["statusLabel"] == "待核对：列可选版本和重验影响"
    assert decision["conflictVersions"] == ["正文稿 A", "正文稿 B"]
    assert "验证" in decision["reverifyImpact"]
    assert env["nextOwner"]["owner"] == "author"


def test_superseded_scenario_hides_closed_and_lists_open_successor():
    view = GoalView("p1", sample("superseded"))
    env = view.ReadViews("p1", "local", viewer=local_viewer())
    goal = env["goals"][0]
    assert goal["status"] == "rework" and goal["statusLabel"] == "差距"
    assert "成果差距" in env["gaps"][0]["message"]
    assert len(env["openItems"]) == 1
    assert env["openItems"][0]["kind"] == "task"
    assert env["openItems"][0]["itemId"] == "T-NEW"
    assert env["openItems"][0]["owner"] == "worker-new"
    decisions = env["decisions"]
    assert [item["decisionId"] for item in decisions] == ["D1"]
    assert decisions[0]["selectedOptionId"] == "OPT-NEW"
    assert env["nextOwner"]["owner"] == "worker-new"
    text = _text(env)
    for forbidden in ("T-OLD", "D-CLOSED", "OPT-OLD", "已关闭旧方案", "旧会话不再重开"):
        assert forbidden not in text
    customer_env = view.ReadViews("p1", "customer", viewer=customer_viewer())
    customer_text = _text(customer_env)
    for forbidden in ("T-OLD", "D-CLOSED", "OPT-OLD", "已关闭旧方案", "旧会话不再重开"):
        assert forbidden not in customer_text
    assert customer_env["openItems"][0]["title"] == "交接能力持续交付"
    assert customer_env["openItems"][0]["responsibleRole"] == "执行者"
    # internal audit viewer can see the closed decision for audit purposes
    audit_env = view.ReadViews("p1", "internal_audit", viewer=Viewer.auditor("p1"))
    assert any(item.get("decisionId") == "D-CLOSED" for item in audit_env["decisions"])


def test_overdue_scenario():
    view = GoalView("p1", sample("overdue"))
    env = view.ReadViews("p1", "local", viewer=local_viewer())
    goal = env["goals"][0]
    assert goal["status"] == "overdue" and goal["statusLabel"] == "交付暂停"
    assert goal["risks"][0]["decisionOwner"] == "manager"
    assert "交付暂停" in goal["risks"][0]["impact"]
    gap = env["gaps"][0]
    assert gap["type"] == "overdue"
    assert gap["decisionOwner"] == "manager"
    assert gap["nextAction"] == "核在途、回收后重派"
    item = env["openItems"][0]
    assert item["kind"] == "overdue_handling"
    assert item["owner"] == "manager"
    assert item["nextAction"] == "核在途、回收后重派"
    assert env["nextOwner"]["owner"] == "manager"
    decision = env["decisions"][0]
    assert decision["status"] == "overdue_pending"
    titles = [option["title"] for option in decision["options"]]
    assert titles == ["继续等待", "安全接管"]
    assert any("风险" in option["impact"] or "丢失" in option["impact"] for option in decision["options"])


@pytest.mark.parametrize("name", ["normal", "missing_evidence", "conflict", "superseded", "overdue"])
def test_customer_scenarios_are_redacted(name):
    view = GoalView("p1", sample(name))
    local_env = view.ReadViews("p1", "local", viewer=local_viewer())
    customer_env = view.ReadViews("p1", "customer", viewer=customer_viewer())
    assert customer_env["generation"] == local_env["generation"]
    assert customer_env["seq"] == local_env["seq"]
    text = _text(customer_env)
    for forbidden in forbidden_strings():
        assert forbidden not in text
    keys = set(_keys(customer_env))
    for hidden_key in (
        "scopePaths",
        "allowedPaths",
        "evidenceIds",
        "binding",
        "userIdentity",
        "quoteOrSelection",
        "cost",
        "alternatives",
        "optionId",
        "owner",
        "gapId",
        "acceptanceId",
    ):
        assert hidden_key not in keys
    assert "OPT-" not in text
    assert "C1" not in text
    # customer goals never expose internal capability ids
    for goal in customer_env["goals"]:
        assert "capabilities" not in goal
        assert set(goal).issuperset({"title", "status", "statusLabel", "outcomes"})


def test_fixed_watermark_dialog_and_cli_identical_and_replayable():
    view = GoalView("p1", open_set_source())
    viewer = local_viewer()
    first = view.ReadViews("p1", "local", viewer=viewer)
    snapshot = view.current_snapshot().to_dict()
    cli = view.ReadViews("p1", "local", snapshot=snapshot, viewer=viewer)
    dialog = view.ReadViews("p1", "local", snapshot=snapshot, viewer=viewer)
    assert canonical_json(cli) == canonical_json(dialog) == canonical_json(first)
    # returned structure is a copy: mutating it does not poison cache
    cli["goals"].clear()
    again = view.ReadViews("p1", "local", snapshot=snapshot, viewer=viewer)
    assert again["goals"]
    assert canonical_json(again) == canonical_json(first)


def test_offline_hides_unprovable_tasks():
    view = GoalView("p1", open_set_source())
    viewer = local_viewer()
    env = view.ReadViews("p1", "local", viewer=viewer, online=False)
    assert env["freshness"]["state"] == "offline"
    assert env["freshness"]["provenOpen"] is False
    assert env["openItems"] == []
    assert env["views"]["myQueue"]["items"] == []
    assert env["goals"]  # accepted conclusions remain readable with offline freshness
    assert "T-OPEN-1" not in _text(env)
    assert view.GetItem("p1", "T-OPEN-1", "local", viewer=viewer, online=False)["found"] is False
    assert view.Recommend("p1", "local", viewer=viewer, online=False)["recommendations"] == []
    assert view.Reminders("p1", "local", viewer=viewer, online=False)["reminders"] == []


def test_open_set_and_audience_filter_before_query_and_pagination():
    view = GoalView("p1", open_set_source())
    viewer = local_viewer()
    env = view.ReadViews("p1", "local", viewer=viewer)
    assert env["page"]["total"] == 2
    assert {item["itemId"] for item in env["openItems"]} == {"T-OPEN-1", "T-OPEN-2"}
    assert "T-CLOSED-9" not in _text(env)
    # closed task is not searchable/countable anywhere
    closed_search = view.Search("p1", "历史关闭任务旧编号", "local", viewer=viewer)
    assert closed_search["total"] == 0 and closed_search["searchHits"] == 0 and closed_search["items"] == []
    closed_summary = view.ReadSummary("p1", "local", filter={"query": "历史关闭任务旧编号"}, viewer=viewer)
    assert closed_summary["total"] == 0
    closed_filter = view.ReadViews("p1", "local", filter={"query": "T-CLOSED-9"}, viewer=viewer)
    assert closed_filter["page"]["total"] == 0 and closed_filter["openItems"] == []
    # open task search hits
    open_search = view.Search("p1", "补测", "local", viewer=viewer)
    assert open_search["total"] == 1
    assert open_search["items"][0]["itemId"] == "T-OPEN-1"
    # pagination after open-set filter
    page1 = view.ReadViews("p1", "local", filter={"page_size": 1}, viewer=viewer)
    assert page1["page"]["total"] == 2 and page1["page"]["hasMore"] is True
    assert page1["cursor"]
    page2 = view.ReadViews("p1", "local", filter={"page_size": 1}, cursor=page1["cursor"], viewer=viewer)
    assert page2["page"]["total"] == 2 and page2["page"]["hasMore"] is False
    ids = {page1["openItems"][0]["itemId"], page2["openItems"][0]["itemId"]}
    assert ids == {"T-OPEN-1", "T-OPEN-2"}
    # invalid cursor and mismatched filter cursor
    with pytest.raises(ViewError) as exc:
        view.ReadViews("p1", "local", filter={"page_size": 1}, cursor="not-a-cursor", viewer=viewer)
    assert exc.value.code == INVALID_CURSOR
    with pytest.raises(ViewError) as exc:
        view.ReadViews(
            "p1",
            "local",
            filter={"page_size": 1, "query": "补测"},
            cursor=page1["cursor"],
            viewer=viewer,
        )
    assert exc.value.code == INVALID_CURSOR


def test_close_event_invalidates_cursor_cache_and_reminders():
    source = open_set_source()
    view = GoalView("p1", source)
    viewer = local_viewer()
    first = view.ReadViews("p1", "local", filter={"page_size": 1}, viewer=viewer)
    old_snapshot = view.current_snapshot().to_dict()
    old_cursor = first["cursor"]
    assert view.Reminders("p1", "local", viewer=viewer)["reminders"][0]["eventId"] == "EV-OPEN"
    # close T-OPEN-1 and T-OPEN-2
    new_tasks = tuple(replace(task, open=False, closed_category="ACCEPTED", close_reason="已完成关闭") for task in source.tasks)
    view.apply_source(replace(source, tasks=new_tasks))
    with pytest.raises(ViewError) as exc:
        view.ReadViews("p1", "local", snapshot=old_snapshot, viewer=viewer)
    assert exc.value.code == REFRESH_REQUIRED
    with pytest.raises(ViewError) as exc:
        view.ReadViews("p1", "local", filter={"page_size": 1}, cursor=old_cursor, viewer=viewer)
    assert exc.value.code == REFRESH_REQUIRED
    fresh = view.ReadViews("p1", "local", viewer=viewer)
    assert fresh["openItems"] == [] and fresh["page"]["total"] == 0
    assert view.Reminders("p1", "local", viewer=viewer)["reminders"] == []


def test_direct_query_invisible_equals_missing():
    source = open_set_source()
    local_only = TaskItem(
        project="p1",
        task_id="T-LOCAL-ONLY",
        title="仅本地可见任务",
        owner="worker-a",
        owner_role="worker",
        next_action="execute",
        result="in_progress",
        customer_visible=False,
    )
    source = replace(source, tasks=source.tasks + (local_only,))
    view = GoalView("p1", source)
    local = local_viewer()
    customer = customer_viewer()
    assert view.GetItem("p1", "T-OPEN-1", "local", viewer=local)["found"] is True
    assert view.GetItem("p1", "T-OPEN-1", "customer", viewer=customer)["found"] is True
    closed = view.GetItem("p1", "T-CLOSED-9", "local", viewer=local)
    missing = view.GetItem("p1", "T-NOT-EXIST", "local", viewer=local)
    assert closed["found"] is False and closed["item"] is None
    assert missing["found"] is False and missing["item"] is None
    assert set(closed) == set(missing)
    assert closed["freshness"] == missing["freshness"]
    invisible = view.GetItem("p1", "T-LOCAL-ONLY", "customer", viewer=customer)
    missing_customer = view.GetItem("p1", "T-NOT-EXIST", "customer", viewer=customer)
    assert invisible["found"] is False and invisible["item"] is None
    assert set(invisible) == set(missing_customer)
    assert view.GetItem("p1", "T-LOCAL-ONLY", "local", viewer=local)["found"] is True
    # customer recommendations/handoff/list never leak local-only or closed tasks
    customer_env = view.ReadViews("p1", "customer", viewer=customer)
    customer_text = _text(customer_env)
    assert "T-LOCAL-ONLY" not in customer_text
    assert "T-CLOSED-9" not in customer_text
    assert "仅本地可见任务" not in customer_text
    assert view.GetItem("p1", "T-CLOSED-9", "local", viewer=local)["item"] is None


def test_capability_based_decisions_and_external_basis():
    view = GoalView("p1", open_set_source())
    with pytest.raises(ViewError) as exc:
        view.ReadViews("p1", "customer", viewer=Viewer.customer("p1"))
    assert exc.value.code == DENIED
    assert exc.value.rule == "external_basis_missing"
    assert set(exc.value.details["missing"]) == {
        "isolation_basis",
        "privacy_basis",
        "compliance_basis",
    }
    with pytest.raises(ViewError) as exc:
        view.ReadViews("p1", "customer", viewer=customer_viewer(extra=("view.technical_details",)))
    assert exc.value.code == DENIED and exc.value.rule == "role_confusion"
    no_goals = Viewer.local(
        "p1",
        capabilities=frozenset({CAP_READ, CAP_OPEN_ITEMS, CAP_DECISIONS, CAP_GAPS}),
    )
    env = view.ReadViews("p1", "local", viewer=no_goals)
    assert env["goals"] == []
    assert len(env["openItems"]) == 2
    assert env["decisions"]
    no_read = Viewer.local("p1", capabilities=frozenset({CAP_GOALS}))
    with pytest.raises(ViewError) as exc:
        view.ReadViews("p1", "local", viewer=no_read)
    assert exc.value.code == DENIED and exc.value.rule == "capability_missing"
    unauthorized = Viewer.local("p1", authorized=False)
    with pytest.raises(ViewError) as exc:
        view.ReadViews("p1", "local", viewer=unauthorized)
    assert exc.value.code == DENIED
    cross_project = local_viewer("p2")
    with pytest.raises(ViewError) as exc:
        view.ReadViews("p1", "local", viewer=cross_project)
    assert exc.value.code == DENIED and exc.value.rule == "project_boundary"
    with pytest.raises(ViewError) as exc:
        view.ReadViews("p1", "customer", viewer=local_viewer())
    assert exc.value.code == DENIED and exc.value.rule == "audience_mismatch"


def test_no_technical_details_without_capability_and_no_evidence_without_capability():
    view = GoalView("p1", open_set_source())
    no_tech = Viewer.local(
        "p1",
        subject="operator",
        role="worker",
        capabilities=frozenset(
            {
                CAP_READ,
                CAP_GOALS,
                CAP_OPEN_ITEMS,
                CAP_DECISIONS,
                CAP_GAPS,
            }
        ),
    )
    env = view.ReadViews("p1", "local", viewer=no_tech)
    text = _text(env)
    assert "src/secret/module.py" not in text
    keys = set(_keys(env))
    assert "scopePaths" not in keys and "allowedPaths" not in keys
    assert "evidenceAliases" not in keys or env["evidenceAliases"] == []

    def _nonempty_evidence(value):
        found = []
        if isinstance(value, dict):
            for key, item in value.items():
                if key in {"evidenceAliases", "evidenceIds"} and item:
                    found.append((key, item))
                found.extend(_nonempty_evidence(item))
        elif isinstance(value, list):
            for item in value:
                found.extend(_nonempty_evidence(item))
        return found

    assert _nonempty_evidence(env) == []


def test_split_tasks_do_not_change_goal_conclusion():
    base = sample("normal")
    split_tasks = (
        TaskItem(
            project="p1",
            task_id="T-SPLIT-1",
            title="拆分之一",
            owner="worker-a",
            owner_role="worker",
            next_action="execute",
            result="in_progress",
            capability_id="C1",
            goal_id="G1",
            requirement_ids=("R1",),
        ),
        TaskItem(
            project="p1",
            task_id="T-SPLIT-2",
            title="拆分之二",
            owner="worker-b",
            owner_role="worker",
            next_action="execute",
            result="in_progress",
            capability_id="C1",
            goal_id="G1",
            requirement_ids=("R1",),
        ),
    )
    split = replace(base, tasks=split_tasks)
    base_view = GoalView("p1", base).ReadViews("p1", "local", viewer=local_viewer())
    split_view = GoalView("p1", split).ReadViews("p1", "local", viewer=local_viewer())

    def _conclusion(goal):
        return {
            "goalId": goal["goalId"],
            "status": goal["status"],
            "statusLabel": goal["statusLabel"],
            "achieved": goal["achieved"],
            "evidenceAliases": goal["evidenceAliases"],
            "evidenceIds": goal["evidenceIds"],
            "gapIds": goal["gapIds"],
            "outcomes": goal["outcomes"],
            "risks": goal["risks"],
            "capabilityCount": len(goal["capabilities"]),
            "capabilityConclusions": [
                {key: cap[key] for key in ("capabilityId", "title", "required", "status", "achieved", "evidenceAliases", "evidenceIds", "gapIds")}
                for cap in goal["capabilities"]
            ],
        }

    assert _conclusion(split_view["goals"][0]) == _conclusion(base_view["goals"][0])
    assert split_view["goals"][0]["achieved"] is True
    assert split_view["goals"][0]["evidenceIds"] == base_view["goals"][0]["evidenceIds"]
    assert split_view["goals"][0]["status"] == "achieved"
    assert len(split_view["openItems"]) == 2
    # splitting does not change trace/goal weight in projections either
    from test_goal_view_support import SOURCE_REVS

    base_gv = GoalView("p1", base)
    split_gv = GoalView("p1", split)
    base_snap = base_gv.current_snapshot().snapshot_id
    split_snap = split_gv.current_snapshot().snapshot_id
    base_report = base_gv.ProjectViews("status_report", base_snap, SOURCE_REVS, "local", "tpl-1", viewer=local_viewer())
    split_report = split_gv.ProjectViews("status_report", split_snap, SOURCE_REVS, "local", "tpl-1", viewer=local_viewer())

    def _report_conclusion(goal):
        caps = [{key: cap[key] for key in ("capabilityId", "status", "achieved", "evidenceAliases", "evidenceIds", "gapIds")} for cap in goal["capabilities"]]
        return {key: goal[key] for key in ("goalId", "status", "statusLabel", "achieved", "gapIds", "outcomes", "evidenceAliases", "evidenceIds")} | {"capabilities": caps}

    assert _report_conclusion(split_report["content"]["goals"][0]) == _report_conclusion(base_report["content"]["goals"][0])

"""S1 second rework. Regressions for the six S2 findings on isolated fixtures."""

import json
from dataclasses import replace

import pytest
from test_goal_view_support import (
    SOURCE_REVS,
    customer_generator,
    local_viewer,
    open_set_source,
    sample,
)

from meta_flow.goal_view import (
    CAP_GOALS,
    CAP_OPEN_ITEMS,
    CAP_PROJECT,
    CAP_READ,
    DENIED,
    GoalView,
    ViewError,
)


def text(value):
    return json.dumps(value, ensure_ascii=False)


def project(view, viewer, kind="status_report", snapshot=None, revision="r1"):
    return view.ProjectViews(
        kind,
        snapshot or view.current_snapshot().snapshot_id,
        dict(SOURCE_REVS, requirements=revision),
        viewer.audience,
        viewer=viewer,
    )


@pytest.mark.parametrize("factory", [local_viewer, customer_generator])
def test_r1_all_readers_bind_request_and_viewer_to_instance(factory):
    view = GoalView("p1", open_set_source())
    for method, args in (
        (view.ReadViews, ()),
        (view.ReadSummary, ()),
        (view.Search, ("校验",)),
        (view.GetItem, ("T-OPEN-1",)),
        (view.Recommend, ()),
        (view.HandoffView, ()),
        (view.Reminders, ()),
    ):
        viewer = factory()
        assert method("p1", *args, viewer.audience, viewer=viewer)["project"] == "p1"
        for requested, bound in (("p2", "p2"), ("p1", "p2"), ("p2", "p1")):
            with pytest.raises(ViewError) as error:
                method(requested, *args, viewer.audience, viewer=factory(bound))
            assert error.value.code == DENIED
            assert error.value.rule == "project_boundary"


@pytest.mark.parametrize("alias", [None, "", "凭据甲"])
def test_r2_only_explicit_aliases_are_searchable(alias):
    src = open_set_source()
    ref = "artifact://p1/T-CLOSED-9/private.log"
    acc = replace(src.acceptances[0], evidence_refs=(ref,), outcome_alias="")
    task = replace(src.tasks[0], evidence_refs=(ref,))
    evidence = () if alias is None else (replace(src.evidence[0], evidence_id=ref, alias=alias),)
    view = GoalView(
        "p1", replace(src, acceptances=(acc,), evidence=evidence, tasks=(task, *src.tasks[1:]))
    )
    viewer = customer_generator()
    direct = view.GetItem("p1", task.task_id, "customer", viewer=viewer)
    assert direct["item"]["evidenceAliases"] == ([alias] if alias else [])
    assert view.Search("p1", "private.log", "customer", viewer=viewer)["total"] == 0
    assert view.Search("p1", "凭据甲", "customer", viewer=viewer)["total"] == int(bool(alias))
    result = view.ReadViews("p1", "customer", viewer=viewer)
    assert result == view.ReadViews("p1", "customer", viewer=viewer)
    if alias is None:
        assert result["goals"][0]["status"] == "missing_evidence"
    else:
        assert result["goals"][0]["outcomes"][0]["outcomeAlias"] == "成果待确认"
    handoff = view.HandoffView("p1", "customer", viewer=viewer)
    assert handoff["necessaryEvidenceRefs"] == ([alias] if alias else [])
    reports = [project(view, viewer, kind) for kind in view.SupportedProjectionKinds()]
    body = text([direct, result, handoff, reports])
    for hidden in ("private.log", "T-CLOSED-9", "artifact://", '"A1"'):
        assert hidden not in body


@pytest.mark.parametrize("mode", ["hidden", "removed", "missing_summary", "retained"])
def test_r3_history_obeys_current_goal_audience_on_cold_and_cached_reads(mode):
    src = open_set_source()
    view = GoalView("p1", src)
    old = view.current_snapshot().snapshot_id
    viewer = customer_generator()
    goal = src.goals[0]
    assert goal.customer_summary in text(project(view, viewer))
    updated = {
        "hidden": (replace(goal, audience_visible=False),),
        "removed": (),
        "missing_summary": (replace(goal, customer_summary=" "),),
        "retained": (replace(goal, description="补充说明"),),
    }
    view.apply_source(replace(src, goals=updated[mode]))
    for kind in view.SupportedProjectionKinds():
        for hit in (False, True):
            result = project(view, viewer, kind, old)
            assert result["fromCache"] is hit
            if mode != "retained":
                assert goal.customer_summary not in text(result)
                assert src.acceptances[0].outcome_alias not in text(result)
                if kind == "status_report":
                    assert result["content"]["goals"] == result["content"]["outcomes"] == []
                    assert not result["content"].get("nextOwner")
            elif kind == "status_report":
                assert goal.customer_summary in text(result)
                assert src.acceptances[0].outcome_alias in text(result)


@pytest.mark.parametrize("factory", [customer_generator, local_viewer])
@pytest.mark.parametrize("grant", [None, CAP_GOALS, CAP_OPEN_ITEMS])
def test_r4_status_filters_sections_before_deriving_owner(factory, grant):
    view = GoalView("p1", open_set_source())
    caps = {CAP_READ, CAP_PROJECT}
    if grant:
        caps.add(grant)
    viewer = replace(factory(), capabilities=frozenset(caps))
    normal = view.ReadViews("p1", viewer.audience, viewer=viewer)
    for hit in (False, True):
        result = project(view, viewer)
        assert result["fromCache"] is hit
        body = result["content"]
        assert bool(body["goals"]) == bool(normal["goals"]) == (grant == CAP_GOALS)
        assert bool(body["outcomes"]) == (grant == CAP_GOALS)
        assert bool(body["nextSteps"]) == bool(normal["openItems"]) == (grant == CAP_OPEN_ITEMS)
        assert bool(body.get("nextOwner")) == (grant == CAP_OPEN_ITEMS)
        if grant != CAP_OPEN_ITEMS:
            for hidden in ("T-OPEN-1", "worker-a", "试点评估", "补测校验正文"):
                assert hidden not in text(result)
        if grant != CAP_GOALS:
            assert "换机交接已验证" not in text(result)
    if not grant:
        for kind in set(view.SupportedProjectionKinds()) - {"status_report"}:
            with pytest.raises(ViewError) as error:
                project(view, viewer, kind)
            assert error.value.code == DENIED


def test_r4_hidden_responsibilities_still_count_toward_goal_status():
    src = open_set_source()
    task = replace(src.tasks[0], result="rework", next_action="rework")
    view = GoalView("p1", replace(src, tasks=(task, *src.tasks[1:])))
    viewer = local_viewer(capabilities=local_viewer().capabilities - {CAP_OPEN_ITEMS})
    report = project(view, viewer)["content"]
    assert report["goals"][0]["status"] == "rework"
    assert not report["nextSteps"]
    assert task.owner not in text(report) and task.task_id not in text(report)


def test_r5_rebuild_and_unrelated_edits_preserve_pending_gate_until_reassessment():
    src = open_set_source()
    req = replace(src.requirements[0], requirement_id="R2", capability_ids=("C2",))
    cap = replace(
        src.capabilities[0], capability_id="C2", requirement_ids=("R2",), acceptance_ids=("A2",)
    )
    acc = replace(src.acceptances[0], acceptance_id="A2", requirement_id="R2", capability_id="C2")
    src = replace(
        src,
        requirements=(*src.requirements, req),
        capabilities=(*src.capabilities, cap),
        acceptances=(*src.acceptances, acc),
    )
    view = GoalView("p1", src)
    original = view.current_snapshot().snapshot_id
    viewer = local_viewer()
    kind = "verification_summary"
    old = project(view, viewer, kind)["content"]["acceptanceConclusions"]
    view.RegisterRequirementEdit(
        "R1", "designer", clauses=("交接可核实", "凭据须第三方签核"), business_decision_id="DEC-42"
    )
    rebuilt = GoalView.from_snapshot("p1", view.export_snapshot())
    assert rebuilt.current_snapshot() == view.current_snapshot()

    def check(service, revision):
        for name in view.SupportedProjectionKinds():
            report = project(service, viewer, name, revision=revision)
            assert report["gatesPaused"] == ["R1"]
            assert report["impactNotices"][0]["affected"] == ["R1"]
        summary = project(service, viewer, kind, revision=revision)["content"]
        assert summary["acceptanceConclusions"] == old
        affected, unaffected = summary["items"]
        assert affected["reverifyStatus"] == "gate_paused" and not affected["canReusePass"]
        assert unaffected["reverifyStatus"] == "verified_available" and unaffected["canReusePass"]

    for service in (view, rebuilt):
        check(service, "r2")
        service.RegisterRequirementEdit("R1", "designer", description="补充说明")
        check(service, "r3")
        service.RegisterRequirementEdit("R2", "designer", description="另一条说明")
        check(service, "r3")
    assert project(view, viewer, kind, original)["content"]["acceptanceConclusions"] == old
    active = rebuilt.snapshot_source(rebuilt.current_snapshot().snapshot_id)
    first, second = active.requirements
    # A source without assessment information is not a new assessment.
    rebuilt.apply_source(
        replace(active, requirements=(replace(first, pending_reassessment=None), second))
    )
    check(GoalView.from_snapshot("p1", rebuilt.export_snapshot()), "r3")
    rebuilt.apply_source(
        replace(active, requirements=(replace(first, pending_reassessment=False), second))
    )
    resolved = project(rebuilt, viewer, kind, revision="r3")
    assert not resolved["gatesPaused"]
    assert resolved["content"]["items"][0]["canReusePass"]


@pytest.mark.parametrize(
    ("scenario", "missing", "expected"),
    [
        ("normal", True, "missing_evidence"),
        ("conflict", False, "conflict"),
        ("conflict", True, "conflict"),
    ],
)
def test_r6_conflict_precedes_missing_capability_in_both_views(scenario, missing, expected):
    src = sample(scenario)
    goal = src.goals[0]
    if missing:
        src = replace(
            src, goals=(replace(goal, capability_ids=(*goal.capability_ids, "C-missing")),)
        )
    view = GoalView("p1", src)
    snapshot = view.current_snapshot()
    for viewer in (local_viewer(), customer_generator()):
        cli = view.ReadViews("p1", viewer.audience, snapshot=snapshot, viewer=viewer)
        dialog = view.ReadViews("p1", viewer.audience, snapshot=snapshot, viewer=viewer)
        assert cli == dialog
        assert cli["goals"][0]["status"] == expected
        assert project(view, viewer)["content"]["goals"][0]["status"] == expected
        if missing and scenario == "conflict":
            assert [gap["type"] for gap in cli["gaps"]] == ["conflict", "missing_evidence"]
            if viewer.audience == "local":
                assert cli["goals"][0]["gapIds"] == [
                    "gap:conflict:C1",
                    "gap:missing_evidence:C-missing",
                ]

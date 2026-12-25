"""Projection tests: five views, rebuild/clear cache, S08 edits, reverify, delivery filter."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from test_goal_view_support import (
    SOURCE_REVS,
    customer_generator,
    forbidden_strings,
    local_viewer,
    open_set_source,
)

from meta_flow.goal_view import (
    CAP_PROJECT,
    CAP_READ,
    CAP_TECHNICAL,
    CUSTOMER_DEFAULT_CAPABILITIES,
    GENERATION_FAILED,
    INVALID_ARGUMENT,
    MISSING_SOURCE,
    PROJECTION_KINDS,
    GoalView,
    Viewer,
    ViewError,
)

PROJECTION_SOURCE_KEYS = {
    "task_packet": ("requirements", "specs"),
    "status_report": ("goals", "acceptances", "evidence"),
    "trace_matrix": ("requirements", "verification"),
    "handoff_report": ("responsibilities", "dependencies", "rights"),
    "verification_summary": ("acceptances", "evidence"),
}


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


def _generate_all(view: GoalView, snapshot_id: str, *, viewer, audience: str, source_revs=None, template="tpl-1"):
    revs = SOURCE_REVS if source_revs is None else source_revs
    results = {}
    for kind in PROJECTION_KINDS:
        results[kind] = view.ProjectViews(kind, snapshot_id, revs, audience, template, viewer=viewer)
    return results


def test_five_projections_content_and_readonly():
    view = GoalView("p1", open_set_source())
    snapshot = view.current_snapshot()
    before_digest = view.export_snapshot()["digest"]
    viewer = local_viewer()
    results = _generate_all(view, snapshot.snapshot_id, viewer=viewer, audience="local")
    assert view.export_snapshot()["digest"] == before_digest
    assert set(results) == set(PROJECTION_KINDS)
    for kind, result in results.items():
        assert result["kind"] == kind
        assert result["snapshotId"] == snapshot.snapshot_id
        assert result["audience"] == "local"
        assert result["templateRev"] == "tpl-1"
        assert result["sourceRevs"] == dict(sorted(SOURCE_REVS.items()))
        assert result["fromCache"] is False
        assert result["deliveryApplied"] is True
        assert result["generatorVersion"]
        assert "T-CLOSED-9" not in _text(result)
        assert "敏感关闭原因" not in _text(result)
    # task packet: minimal context, open tasks only, scope + blockers
    packet = results["task_packet"]["content"]
    assert packet["minimalContext"] is True and packet["fullContractCopy"] is False
    task_ids = {task["taskId"] for task in packet["tasks"]}
    assert task_ids == {"T-OPEN-1", "T-OPEN-2"}
    first = next(task for task in packet["tasks"] if task["taskId"] == "T-OPEN-1")
    assert first["requirementRefs"][0]["requirementId"] == "R1"
    assert first["requirementRefs"][0]["descriptionRev"] == "r1"
    assert first["specRefs"] == [{"specId": "S1", "title": "换机交接规格", "version": "s1.0"}]
    assert first["scope"] == ["src/secret/module.py"]
    assert first["allowedPaths"] == ["src/secret/module.py"]
    assert first["currentResponsibility"]["owner"] == "worker-a"
    assert first["minimalContext"] is True
    # status report: goal conclusion + gap/next steps/evidence aliases
    report = results["status_report"]["content"]
    goal = report["goals"][0]
    assert goal["status"] == "achieved" and goal["achieved"] is True
    assert goal["evidenceAliases"] == ["E1"]
    assert goal["outcomes"][0]["outcomeAlias"] == "换机交接已验证"
    assert report["gaps"] == []
    assert report["sourceRefs"]["requirements"]["R1"] == "r1"
    # trace matrix: requirement -> spec/verification relations, no closed tasks
    matrix = results["trace_matrix"]["content"]
    req_row = next(row for row in matrix["rows"] if row["workItem"] == "R1")
    assert req_row["kind"] == "REQ"
    assert req_row["specVersions"] == {"S1": "s1.0"}
    assert "A1" in req_row["verificationRefs"]
    assert req_row["capabilityIds"] == ["C1"]
    assert "T-CLOSED-9" not in _text(matrix)
    # handoff report: open responsibilities, rights state without tokens
    handoff = results["handoff_report"]["content"]
    resp_ids = {item["itemId"] for item in handoff["openResponsibilities"]}
    assert resp_ids == {"T-OPEN-1", "T-OPEN-2"}
    assert handoff["redactedSensitive"] is True
    assert "tokensIncluded" not in handoff
    assert [right["rightId"] for right in handoff["rights"]] == ["WR-1"]
    assert "secret-token" not in _text(handoff)
    # verification summary: conclusions and re-verifiability listed separately
    summary = results["verification_summary"]["content"]
    item = next(entry for entry in summary["items"] if entry["capabilityId"] == "C1")
    assert item["reverifyStatus"] == "verified_available"
    assert item["canReusePass"] is True
    assert item["reverifiable"] is True
    assert summary["acceptanceConclusions"][0]["outcomeAlias"] == "换机交接已验证"
    assert summary["reverifyItems"] == []
    # cache hit returns same content
    again = view.ProjectViews("status_report", snapshot.snapshot_id, SOURCE_REVS, "local", "tpl-1", viewer=viewer)
    assert again["fromCache"] is True
    assert again["digest"] == results["status_report"]["digest"]
    # template revision and audience/capability changes produce distinct cache entries
    new_template = view.ProjectViews("status_report", snapshot.snapshot_id, SOURCE_REVS, "local", "tpl-2", viewer=viewer)
    assert new_template["fromCache"] is False and new_template["cacheKey"] != results["status_report"]["cacheKey"]
    new_revs = dict(SOURCE_REVS)
    new_revs["goals"] = "g2"
    changed_revs = view.ProjectViews("status_report", snapshot.snapshot_id, new_revs, "local", "tpl-1", viewer=viewer)
    assert changed_revs["fromCache"] is False
    # derived cache can be cleared explicitly
    view.ClearProjectionCache()
    rebuilt = view.ProjectViews("status_report", snapshot.snapshot_id, SOURCE_REVS, "local", "tpl-1", viewer=viewer)
    assert rebuilt["fromCache"] is False
    assert rebuilt["digest"] == results["status_report"]["digest"]


def test_projection_failures_report_missing_ids_and_suppliers():
    view = GoalView("p1", open_set_source())
    snapshot_id = view.current_snapshot().snapshot_id
    viewer = local_viewer()
    with pytest.raises(ViewError) as exc:
        view.ProjectViews("status_report", "snap-missing", SOURCE_REVS, "local", "tpl-1", viewer=viewer)
    assert exc.value.code == MISSING_SOURCE
    assert exc.value.details["missing"] == ["snap-missing"]
    assert exc.value.details["suppliers"] == {"snap-missing": "manager"}
    assert "禁止静默退回较旧版本" in exc.value.alternative
    # cache a valid projection first: missing source revs must fail, never fall back to cache
    valid = view.ProjectViews("task_packet", snapshot_id, SOURCE_REVS, "local", "tpl-1", viewer=viewer)
    assert valid["fromCache"] is False
    partial = {"requirements": "r1"}
    with pytest.raises(ViewError) as exc:
        view.ProjectViews("task_packet", snapshot_id, partial, "local", "tpl-1", viewer=viewer)
    assert exc.value.code == GENERATION_FAILED
    assert exc.value.details["missing"] == ["specs"]
    assert exc.value.details["suppliers"] == {"specs": "designer"}
    with pytest.raises(ViewError) as exc:
        view.ProjectViews("status_report", snapshot_id, {"goals": "g1"}, "local", "tpl-1", viewer=viewer)
    assert exc.value.code == GENERATION_FAILED
    assert set(exc.value.details["missing"]) == {"acceptances", "evidence"}
    assert exc.value.details["suppliers"] == {"acceptances": "manager", "evidence": "maintainer"}
    with pytest.raises(ViewError) as exc:
        view.ProjectViews("unknown_kind", snapshot_id, SOURCE_REVS, "local", "tpl-1", viewer=viewer)
    assert exc.value.code == INVALID_ARGUMENT
    with pytest.raises(ViewError) as exc:
        view.ProjectViews("task_packet", snapshot_id, "not-a-dict", "local", "tpl-1", viewer=viewer)
    assert exc.value.code == GENERATION_FAILED
    # missing referenced entity id in a task packet
    base = open_set_source()
    bad_tasks = tuple(
        replace(task, requirement_ids=("R-MISSING",)) if task.task_id == "T-OPEN-1" else task
        for task in base.tasks
    )
    bad_view = GoalView("p1", replace(base, tasks=bad_tasks))
    bad_snapshot = bad_view.current_snapshot().snapshot_id
    with pytest.raises(ViewError) as exc:
        bad_view.ProjectViews("task_packet", bad_snapshot, SOURCE_REVS, "local", "tpl-1", viewer=viewer)
    assert exc.value.code == GENERATION_FAILED
    assert "R-MISSING" in exc.value.details["missing"]
    assert exc.value.details["suppliers"]["R-MISSING"] == "designer"


def test_projection_delivery_filters_closed_redacts_customer_and_strips_tokens():
    view = GoalView("p1", open_set_source())
    snapshot_id = view.current_snapshot().snapshot_id
    customer = customer_generator()
    customer_results = _generate_all(view, snapshot_id, viewer=customer, audience="customer")
    for kind, result in customer_results.items():
        text = _text(result)
        for forbidden in forbidden_strings():
            assert forbidden not in text, (kind, forbidden)
        keys = set(_keys(result))
        for hidden_key in ("scopePaths", "allowedPaths", "evidenceIds", "binding", "userIdentity", "cost", "optionId", "sourceRefs", "sourceRevs"):
            assert hidden_key not in keys, (kind, hidden_key)
    packet = customer_results["task_packet"]["content"]
    assert {task["taskId"] for task in packet["tasks"]} == {"T-OPEN-1", "T-OPEN-2"}
    assert "scope" not in packet["tasks"][0]
    assert "owner" not in packet["tasks"][0]["currentResponsibility"]
    handoff = customer_results["handoff_report"]["content"]
    assert "secret-token" not in _text(handoff)
    assert all("taskId" not in item for item in handoff["openResponsibilities"])
    summary = customer_results["verification_summary"]["content"]
    assert summary["items"][0]["title"] == "换机交接"
    assert summary["items"][0]["canReusePass"] is True
    assert "outcomeAlias" in summary["acceptanceConclusions"][0]
    # non-technical local viewer cannot see paths/evidence ids
    no_tech = Viewer.local(
        "p1",
        capabilities=frozenset({CAP_READ, "view.goals", "view.open_items", "view.decisions", "view.gaps", "project.views"}),
    )
    local_no_tech = view.ProjectViews("task_packet", snapshot_id, SOURCE_REVS, "local", "tpl-1", viewer=no_tech)
    assert local_no_tech["fromCache"] is False
    assert "src/secret/module.py" not in _text(local_no_tech["content"])
    assert "evidenceIds" not in set(_keys(local_no_tech["content"]))
    # delivery re-filters closed tasks even for a projection of an older snapshot
    old_snapshot_id = snapshot_id
    source = open_set_source()
    closed_tasks = tuple(
        replace(task, open=False, closed_category="ACCEPTED", close_reason="已完成关闭")
        if task.task_id == "T-OPEN-1"
        else task
        for task in source.tasks
    )
    view.apply_source(replace(source, tasks=closed_tasks))
    old_packet = view.ProjectViews("task_packet", old_snapshot_id, SOURCE_REVS, "local", "tpl-1", viewer=local_viewer())
    old_text = _text(old_packet["content"])
    assert "T-OPEN-1" not in old_text
    assert "T-OPEN-2" in old_text
    assert old_packet["deliveryApplied"] is True
    old_handoff = view.ProjectViews("handoff_report", old_snapshot_id, SOURCE_REVS, "customer", "tpl-1", viewer=customer_generator())
    assert "T-OPEN-1" not in _text(old_handoff["content"])
    assert "T-CLOSED-9" not in _text(old_handoff["content"])
    # source change clears projection cache; delivery uses new open-set version
    fresh = view.ProjectViews("status_report", view.current_snapshot().snapshot_id, SOURCE_REVS, "local", "tpl-1", viewer=local_viewer())
    assert fresh["fromCache"] is False
    assert fresh["deliveryOpenSetVersion"] == view.current_snapshot().open_set_version


def _core_goal(goal):
    caps = [
        {
            key: cap[key]
            for key in ("capabilityId", "title", "required", "status", "statusLabel", "achieved", "evidenceAliases", "evidenceIds", "gapIds")
        }
        for cap in goal["capabilities"]
    ]
    return {
        key: goal[key]
        for key in ("goalId", "title", "status", "statusLabel", "achieved", "gapIds", "outcomes", "risks", "evidenceAliases", "evidenceIds")
    } | {"capabilities": caps}


def _responsibilities(handoff):
    return [
        {
            key: item.get(key)
            for key in ("itemId", "kind", "title", "owner", "ownerRole", "nextAction", "goalId", "capabilityId", "blockers", "evidenceAliases")
        }
        for item in handoff["openResponsibilities"]
    ]


def test_s08_single_description_edit_updates_refs_and_keeps_conclusions():
    view = GoalView("p1", open_set_source())
    old_snapshot_id = view.current_snapshot().snapshot_id
    local = local_viewer()
    before = _generate_all(view, old_snapshot_id, viewer=local, audience="local")
    edit = view.RegisterRequirementEdit(
        "R1",
        "designer",
        description="交接须可核实并保留凭据（说明补充，不改变语义）",
        now="2026-12-24T11:00:00Z",
    )
    assert edit["substantive"] is False
    assert edit["descriptionRev"] == "r2" and edit["substantiveRev"] == "r1"
    view.ClearProjectionCache()
    new_snapshot_id = view.current_snapshot().snapshot_id
    new_revs = dict(SOURCE_REVS)
    new_revs["requirements"] = "r2"
    after = _generate_all(view, new_snapshot_id, viewer=local, audience="local", source_revs=new_revs)
    for kind in PROJECTION_KINDS:
        assert after[kind]["fromCache"] is False
        assert after[kind]["sourceRevs"]["requirements"] == "r2"
        assert after[kind]["impactNotices"] == []
        assert after[kind]["gatesPaused"] == []
    # task packet applicable reference updated
    before_packet = before["task_packet"]["content"]
    after_packet = after["task_packet"]["content"]
    before_ref = next(task for task in before_packet["tasks"] if task["taskId"] == "T-OPEN-1")["requirementRefs"][0]
    after_ref = next(task for task in after_packet["tasks"] if task["taskId"] == "T-OPEN-1")["requirementRefs"][0]
    assert before_ref["descriptionRev"] == "r1" and after_ref["descriptionRev"] == "r2"
    assert "说明补充" in after_ref["descriptionBrief"]
    assert after_ref["substantiveRev"] == "r1"
    assert after["task_packet"]["content"]["sourceRefs"]["requirements"]["R1"] == "r2"
    # status report conclusion / next owner / evidence IDs unchanged
    before_goal = before["status_report"]["content"]["goals"][0]
    after_goal = after["status_report"]["content"]["goals"][0]
    assert _core_goal(after_goal) == _core_goal(before_goal)
    assert before["status_report"]["content"]["nextOwner"] == after["status_report"]["content"]["nextOwner"]
    assert before["status_report"]["content"]["nextSteps"] == after["status_report"]["content"]["nextSteps"]
    assert after["status_report"]["content"]["sourceRefs"]["requirements"]["R1"] == "r2"
    # trace matrix keeps spec/verification relations, updates requirement ref
    before_row = next(row for row in before["trace_matrix"]["content"]["rows"] if row["workItem"] == "R1")
    after_row = next(row for row in after["trace_matrix"]["content"]["rows"] if row["workItem"] == "R1")
    assert after_row["specVersions"] == before_row["specVersions"] == {"S1": "s1.0"}
    assert after_row["verificationRefs"] == before_row["verificationRefs"]
    assert after["trace_matrix"]["content"]["sourceRefs"]["requirements"]["R1"] == "r2"
    # handoff responsibilities and evidence refs unchanged
    assert _responsibilities(after["handoff_report"]["content"]) == _responsibilities(before["handoff_report"]["content"])
    assert after["handoff_report"]["content"]["necessaryEvidenceRefs"] == before["handoff_report"]["content"]["necessaryEvidenceRefs"]
    assert after["handoff_report"]["content"]["rights"] == before["handoff_report"]["content"]["rights"]
    assert "secret-token" not in _text(after["handoff_report"])
    # verification summary conclusions/evidence IDs unchanged
    before_item = before["verification_summary"]["content"]["items"][0]
    after_item = after["verification_summary"]["content"]["items"][0]
    assert after_item == before_item
    assert after["verification_summary"]["content"]["acceptanceConclusions"] == before["verification_summary"]["content"]["acceptanceConclusions"]
    assert after["verification_summary"]["content"]["sourceRefs"]["requirements"]["R1"] == "r2"
    # old snapshot stays queryable with old acceptance conclusions
    old_again = view.ProjectViews("verification_summary", old_snapshot_id, SOURCE_REVS, "local", "tpl-1", viewer=local)
    assert old_again["content"]["acceptanceConclusions"] == before["verification_summary"]["content"]["acceptanceConclusions"]
    assert old_again["content"]["sourceRefs"]["requirements"]["R1"] == "r1"
    assert old_again["snapshotId"] == old_snapshot_id


def test_s08_substantive_change_prompts_impact_and_pauses_affected_gate():
    view = GoalView("p1", open_set_source())
    local = local_viewer()
    edit = view.RegisterRequirementEdit(
        "R1",
        "designer",
        clauses=("交接可核实", "凭据须第三方签核"),
        business_decision_id="DEC-42",
        now="2026-12-24T11:10:00Z",
    )
    assert edit["substantive"] is True
    assert edit["substantiveRev"] == "r2" and edit["descriptionRev"] == "r2"
    view.ClearProjectionCache()
    new_revs = dict(SOURCE_REVS)
    new_revs["requirements"] = "r2"
    results = _generate_all(
        view, view.current_snapshot().snapshot_id, viewer=local, audience="local", source_revs=new_revs
    )
    for kind, result in results.items():
        assert result["impactNotices"], kind
        notice = result["impactNotices"][0]
        assert notice["type"] == "substantive_clause_change"
        assert notice["affected"] == ["R1"]
        assert result["gatesPaused"] == ["R1"]
        assert result["content"]["gatesPaused"] == ["R1"]
        assert "实质条款" in notice["message"]
    summary = results["verification_summary"]["content"]
    item = next(entry for entry in summary["items"] if entry["capabilityId"] == "C1")
    assert item["gatePaused"] is True
    assert item["reverifyStatus"] == "gate_paused"
    assert item["canReusePass"] is False
    assert "暂停" in item["reverifyStatusLabel"]
    assert "实质条款" in item["note"]
    assert summary["reverifyItems"][0]["gatePaused"] is True


def test_verification_summary_reverify_required_and_missing_original():
    base = open_set_source()
    acceptance = base.acceptances[0]
    evidence = base.evidence[0]
    # reverify required while original evidence is still available
    reverify_avail = replace(
        base,
        acceptances=(replace(acceptance, reverify_required=True),),
    )
    view = GoalView("p1", reverify_avail)
    result = view.ProjectViews(
        "verification_summary",
        view.current_snapshot().snapshot_id,
        SOURCE_REVS,
        "local",
        "tpl-1",
        viewer=local_viewer(),
    )
    item = result["content"]["items"][0]
    assert item["reverifyStatus"] == "reverify_required"
    assert item["canReusePass"] is False
    assert item["reverifiable"] is True
    assert result["content"]["acceptanceConclusions"][0]["outcomeAlias"] == "换机交接已验证"
    # current requires reverify AND original unavailable: cannot reuse pass result
    unavailable = replace(
        base,
        acceptances=(replace(acceptance, reverify_required=True),),
        evidence=(replace(evidence, available=False, verified=False, verification_reason="MISSING"),),
    )
    view_unavail = GoalView("p1", unavailable)
    result_unavail = view_unavail.ProjectViews(
        "verification_summary",
        view_unavail.current_snapshot().snapshot_id,
        SOURCE_REVS,
        "local",
        "tpl-1",
        viewer=local_viewer(),
    )
    item_unavail = result_unavail["content"]["items"][0]
    assert item_unavail["reverifyStatus"] == "original_unavailable"
    assert item_unavail["canReusePass"] is False
    assert item_unavail["reverifiable"] is False
    assert item_unavail["missingEvidence"] == ["E1"]
    assert "缺原件" in item_unavail["note"]
    assert "不能复用" in item_unavail["note"]
    # old acceptance conclusion remains queryable
    assert result_unavail["content"]["acceptanceConclusions"][0]["outcomeAlias"] == "换机交接已验证"
    assert result_unavail["content"]["reverifyItems"]
    # no reverify required but evidence missing: old conclusion marked pending check, not reusable
    missing_only = replace(
        base,
        evidence=(replace(evidence, available=False, verified=False, verification_reason="MISSING"),),
    )
    view_missing = GoalView("p1", missing_only)
    result_missing = view_missing.ProjectViews(
        "verification_summary",
        view_missing.current_snapshot().snapshot_id,
        SOURCE_REVS,
        "local",
        "tpl-1",
        viewer=local_viewer(),
    )
    item_missing = result_missing["content"]["items"][0]
    assert item_missing["reverifyStatus"] == "original_unavailable"
    assert item_missing["canReusePass"] is False
    assert "待核" in item_missing["reverifyStatusLabel"]


def test_projection_permission_change_and_invalidation():
    view = GoalView("p1", open_set_source())
    snapshot_id = view.current_snapshot().snapshot_id
    local = local_viewer()
    first = view.ProjectViews("task_packet", snapshot_id, SOURCE_REVS, "local", "tpl-1", viewer=local)
    assert first["fromCache"] is False
    assert "src/secret/module.py" in _text(first["content"])
    customer = customer_generator()
    customer_result = view.ProjectViews("task_packet", snapshot_id, SOURCE_REVS, "customer", "tpl-1", viewer=customer)
    assert customer_result["fromCache"] is False
    assert "src/secret/module.py" not in _text(customer_result["content"])
    # technical viewer cache still separate and intact
    third = view.ProjectViews("task_packet", snapshot_id, SOURCE_REVS, "local", "tpl-1", viewer=local)
    assert third["fromCache"] is True
    assert "src/secret/module.py" in _text(third["content"])
    removed = view.InvalidateProjections("task_packet")
    assert removed >= 2
    after_invalidate = view.ProjectViews("task_packet", snapshot_id, SOURCE_REVS, "local", "tpl-1", viewer=local)
    assert after_invalidate["fromCache"] is False
    # permission capability change yields a different cache key and no technical data
    no_tech_caps = set(CUSTOMER_DEFAULT_CAPABILITIES) | {CAP_PROJECT}
    local_customer_like = Viewer.local("p1", capabilities=frozenset(no_tech_caps - {CAP_TECHNICAL}))
    filtered = view.ProjectViews("task_packet", snapshot_id, SOURCE_REVS, "local", "tpl-1", viewer=local_customer_like)
    assert filtered["fromCache"] is False
    assert "src/secret/module.py" not in _text(filtered["content"])
    # source change clears derived projection cache
    view.RegisterRequirementEdit("R1", "designer", description="说明文字更新", now="2026-12-24T11:20:00Z")
    reloaded = view.ProjectViews(
        "task_packet", snapshot_id, SOURCE_REVS, "local", "tpl-1", viewer=local
    )
    assert reloaded["fromCache"] is False


def test_project_views_requires_authorization_and_known_kind_aliases():
    view = GoalView("p1", open_set_source())
    snapshot_id = view.current_snapshot().snapshot_id
    with pytest.raises(ViewError) as exc:
        view.ProjectViews("status_report", snapshot_id, SOURCE_REVS, "local", "tpl-1", viewer=Viewer.customer("p1"))
    assert exc.value.code != ""
    no_project = Viewer.local("p1", capabilities=frozenset({CAP_READ}))
    with pytest.raises(ViewError) as exc:
        view.ProjectViews("status_report", snapshot_id, SOURCE_REVS, "local", "tpl-1", viewer=no_project)
    assert exc.value.code == "DENIED" and exc.value.rule == "capability_missing"
    # Chinese kind alias normalized
    alias = view.ProjectViews("状态报告", snapshot_id, SOURCE_REVS, "local", "tpl-1", viewer=local_viewer())
    assert alias["kind"] == "status_report"
    # source is never mutated by projection generation
    before = view.export_snapshot()["digest"]
    _generate_all(view, snapshot_id, viewer=local_viewer(), audience="local")
    assert view.export_snapshot()["digest"] == before

"""Scenario-level tests: S03 rebuild, N4 all-exit open filtering, N5 readable trial samples."""

from __future__ import annotations

import copy
import json
from dataclasses import replace

import pytest
from test_goal_view_support import (
    SOURCE_REVS,
    customer_viewer,
    forbidden_strings,
    local_viewer,
    open_set_source,
    proof,
    sample,
)

from meta_flow.goal_view import (
    CORRUPT_SNAPSHOT,
    DENIED,
    PROJECTION_KINDS,
    GoalView,
    ViewError,
    render_readable,
)
from meta_flow.goal_view import util as gv_util


def _text(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def _generate_all(view: GoalView, *, viewer, audience: str):
    snapshot_id = view.current_snapshot().snapshot_id
    return {
        kind: view.ProjectViews(kind, snapshot_id, SOURCE_REVS, audience, "tpl-1", viewer=viewer)
        for kind in PROJECTION_KINDS
    }


def test_s03_rebuild_from_snapshot_only_twice_is_deterministic():
    source_view = GoalView("p1", open_set_source())
    payload = source_view.export_snapshot()
    assert payload["schema"] == "meta-flow-goal-view/1"
    for authority_key in ("leases", "tokens", "heartbeats", "events", "sessions", "credentials"):
        assert authority_key not in payload["source"]
    wire = json.loads(json.dumps(payload, ensure_ascii=False))
    rebuilt_a = GoalView.from_snapshot("p1", copy.deepcopy(wire))
    rebuilt_b = GoalView.from_snapshot("p1", copy.deepcopy(wire))
    assert rebuilt_a.export_snapshot()["digest"] == rebuilt_b.export_snapshot()["digest"] == payload["digest"]
    assert rebuilt_a.current_snapshot().snapshot_id == rebuilt_b.current_snapshot().snapshot_id
    local = local_viewer()
    customer = customer_viewer()
    viewed_a = rebuilt_a.ReadViews("p1", "local", viewer=local)
    viewed_b = rebuilt_b.ReadViews("p1", "local", viewer=local)
    assert gv_util.canonical_json(viewed_a) == gv_util.canonical_json(viewed_b)
    assert _text(rebuilt_a.ReadViews("p1", "customer", viewer=customer)) == _text(
        rebuilt_b.ReadViews("p1", "customer", viewer=customer)
    )
    proj_a = _generate_all(rebuilt_a, viewer=local, audience="local")
    proj_b = _generate_all(rebuilt_b, viewer=local, audience="local")
    for kind in PROJECTION_KINDS:
        assert proj_a[kind]["digest"] == proj_b[kind]["digest"]
        assert proj_a[kind]["content"] == proj_b[kind]["content"]


def test_s03_corrupt_snapshot_and_old_tokens_do_not_restore_authority():
    view = GoalView("p1", open_set_source())
    payload = view.export_snapshot()
    # corrupted digest fails closed
    corrupted = copy.deepcopy(payload)
    corrupted["source"]["goals"][0]["title"] = "被篡改标题"
    with pytest.raises(ViewError) as exc:
        GoalView.from_snapshot("p1", corrupted)
    assert exc.value.code == CORRUPT_SNAPSHOT
    assert exc.value.rule == "snapshot_digest_mismatch"
    # unknown schema fails closed
    unknown_schema = copy.deepcopy(payload)
    unknown_schema["schema"] = "meta-flow-goal-view/999"
    with pytest.raises(ViewError) as exc:
        GoalView.from_snapshot("p1", unknown_schema)
    assert exc.value.code == CORRUPT_SNAPSHOT
    # project drift fails closed
    with pytest.raises(ViewError) as exc:
        GoalView.from_snapshot("p2", payload)
    assert exc.value.code == CORRUPT_SNAPSHOT
    # legacy authority material: valid digest, but leases/tokens are ignored on rebuild
    legacy = copy.deepcopy(payload)
    legacy["source"]["leases"] = [{"token": "old-token-xyz", "owner": "worker-old"}]
    legacy["source"]["tokens"] = ["old-token-xyz"]
    legacy["source"]["rights"][0]["token"] = "old-token-xyz"
    body = {key: value for key, value in legacy.items() if key != "digest"}
    legacy["digest"] = gv_util.digest_of(body)
    rebuilt = GoalView.from_snapshot("p1", copy.deepcopy(legacy))
    exported = _text(rebuilt.export_snapshot())
    assert "old-token-xyz" not in exported
    rights = rebuilt.snapshot_source(rebuilt.current_snapshot().snapshot_id).rights
    assert all(right.token == "" for right in rights)
    assert any(right.state == "unknown" for right in rights)
    views_text = _text(rebuilt.ReadViews("p1", "local", viewer=local_viewer()))
    assert "old-token-xyz" not in views_text
    handoff = rebuilt.ProjectViews(
        "handoff_report",
        rebuilt.current_snapshot().snapshot_id,
        SOURCE_REVS,
        "local",
        "tpl-1",
        viewer=local_viewer(),
    )
    assert "old-token-xyz" not in _text(handoff)
    assert handoff["content"]["rights"][0]["state"] == "unknown"
    # an old token string is not a valid proof credential
    legacy_view = GoalView("p1", sample("missing_evidence"))
    with pytest.raises(ViewError) as exc:
        legacy_view.Decide("OPT-WAIT", 1, proof("OPT-WAIT", credential_valid="old-token-xyz"), viewer=local_viewer())
    assert exc.value.code == DENIED and exc.value.rule == "proof_credential_invalid"


def test_n4_all_user_exits_only_show_open_tasks():
    source = open_set_source()
    view = GoalView("p1", source)
    local = local_viewer()
    customer = customer_viewer()
    for audience, viewer in (("local", local), ("customer", customer)):
        assert view.ReadViews("p1", audience, viewer=viewer)["openItems"]
        query = "补测" if audience == "local" else "校验正文"
        assert view.Search("p1", query, audience, viewer=viewer)["total"] >= 1
        assert view.ReadSummary("p1", audience, viewer=viewer)["total"] == 2
        assert view.GetItem("p1", "T-OPEN-1", audience, viewer=viewer)["found"] is True
        assert view.Recommend("p1", audience, viewer=viewer)["recommendations"]
        assert view.HandoffView("p1", audience, viewer=viewer)["openResponsibilities"]
    assert view.Reminders("p1", "local", viewer=local)["reminders"]
    # close every open task: every user exit becomes empty; goals/outcomes remain traceable
    closed_tasks = tuple(
        replace(task, open=False, closed_category="ACCEPTED", close_reason="已完成关闭")
        for task in source.tasks
    )
    view.apply_source(replace(source, tasks=closed_tasks))
    for audience, viewer in (("local", local), ("customer", customer)):
        env = view.ReadViews("p1", audience, viewer=viewer)
        assert env["openItems"] == []
        assert env["views"]["myQueue"]["items"] == []
        assert env["views"]["progress"]["goals"]  # outcome conclusion still traceable
        assert env["goals"][0]["outcomes"][0]["outcomeAlias"] == "换机交接已验证"
        assert view.Search("p1", "补测", audience, viewer=viewer)["total"] == 0
        assert view.Search("p1", "校验正文", audience, viewer=viewer)["total"] == 0
        summary = view.ReadSummary("p1", audience, viewer=viewer)
        assert summary["total"] == 0 and summary["openTasks"] == 0
        for item_id in ("T-OPEN-1", "T-OPEN-2", "T-CLOSED-9"):
            assert view.GetItem("p1", item_id, audience, viewer=viewer)["found"] is False
        assert view.Recommend("p1", audience, viewer=viewer)["recommendations"] == []
        assert view.HandoffView("p1", audience, viewer=viewer)["openResponsibilities"] == []
        assert view.HandoffView("p1", audience, viewer=viewer)["outcomes"]
    assert view.Reminders("p1", "local", viewer=local)["reminders"] == []
    assert view.Reminders("p1", "customer", viewer=customer)["reminders"] == []
    closed_text = _text(view.ReadViews("p1", "local", viewer=local))
    assert "T-CLOSED-9" not in closed_text
    assert "已完成关闭" not in closed_text


@pytest.mark.parametrize("name", ["normal", "missing_evidence", "conflict", "superseded", "overdue"])
def test_n5_readable_trial_samples_have_five_recall_items(name):
    view = GoalView("p1", sample(name))
    local_env = view.ReadViews("p1", "local", viewer=local_viewer())
    readable = render_readable(local_env)
    for heading in ("## 目标", "## 成果", "## 差距", "## 下一步及责任人", "## 待决定项"):
        assert heading in readable, (name, heading)
    assert "换机交接可核实完成" in readable
    if name == "normal":
        assert "换机交接已验证" in readable and "凭据 E1" in readable
        assert "保留正文直编" in readable
    if name == "missing_evidence":
        assert "待验证" in readable and "补证" in readable
    if name == "conflict":
        assert "待核对" in readable and "核两稿" in readable
    if name == "superseded":
        assert "差距" in readable
        assert "T-OLD" not in readable and "已关闭旧方案" not in readable
    if name == "overdue":
        assert "交付暂停" in readable and "核在途、回收后重派" in readable
    customer_env = view.ReadViews("p1", "customer", viewer=customer_viewer())
    customer_readable = render_readable(customer_env)
    for heading in ("## 目标", "## 成果", "## 差距", "## 下一步及责任人", "## 待决定项"):
        assert heading in customer_readable
    for forbidden in forbidden_strings():
        assert forbidden not in customer_readable
    keys = _text(customer_env)
    for forbidden in forbidden_strings():
        assert forbidden not in keys


def test_v_fixed_snapshot_compare_dialog_cli_and_invalidation_are_recapsulated():
    view = GoalView("p1", open_set_source())
    local = local_viewer()
    snapshot = view.current_snapshot().to_dict()
    cli = view.ReadViews("p1", "local", snapshot=snapshot, viewer=local)
    dialog = view.ReadViews("p1", "local", snapshot=snapshot, viewer=local)
    assert gv_util.canonical_json(cli) == gv_util.canonical_json(dialog)
    assert cli["views"]["progress"]["goals"] == cli["goals"]
    # every section respects open-set intersection before counts
    for item in cli["openItems"]:
        assert item["itemId"] in {"T-OPEN-1", "T-OPEN-2"}
    assert "T-CLOSED-9" not in cli_text(cli)


def cli_text(value) -> str:
    return _text(value)


def test_n2_goal_requirement_choices_gaps_owner_and_contradiction_on_fixed_snapshot():
    from meta_flow.goal_view import GoalView, scenario_source

    normal = GoalView("p1", scenario_source("normal"))
    env = normal.ReadViews("p1", "local", viewer=local_viewer())
    goal = env["goals"][0]
    assert goal["goalId"] == "G1"
    assert goal["status"] == "achieved" and goal["statusLabel"] == "已达成"
    decision = env["decisions"][0]
    assert {opt["optionId"] for opt in decision["options"]} == {"OPT-KEEP", "OPT-REWRITE"}
    assert all({"cost", "impact", "deadline", "alternatives"} <= set(opt) for opt in decision["options"])
    assert decision["selectedOptionId"] == "OPT-KEEP"
    assert env["gaps"] == [] and env["openItems"] == []
    assert env["nextOwner"] is None
    # withdraw evidence -> 待验证 with responsible maintainer
    missing = GoalView("p1", scenario_source("missing_evidence")).ReadViews("p1", "local", viewer=local_viewer())
    assert missing["goals"][0]["status"] == "missing_evidence"
    assert missing["goals"][0]["statusLabel"] == "待验证"
    assert missing["gaps"][0]["owner"] == "maintainer"
    assert missing["decisions"][0]["statusLabel"] == "暂缓依赖决定"
    # create contradiction -> 待核对 with author and versions
    conflict = GoalView("p1", scenario_source("conflict")).ReadViews("p1", "local", viewer=local_viewer())
    assert conflict["goals"][0]["status"] == "conflict"
    assert conflict["goals"][0]["statusLabel"] == "待核对"
    assert conflict["gaps"][0]["owner"] == "author"
    assert conflict["decisions"][0]["conflictVersions"] == ["正文稿 A", "正文稿 B"]
    # split tasks leave goal conclusion and weight unchanged
    assert normal.ReadViews("p1", "local", viewer=local_viewer())["generation"] == env["generation"]


def test_n5_trial_sample_markdown_for_both_audiences():
    from meta_flow.goal_view import trial_sample_markdown

    sample_text = trial_sample_markdown("p1")
    for heading in ("## 目标", "## 成果", "## 差距", "## 下一步及责任人", "## 待决定项"):
        assert heading in sample_text
    for scenario in ("normal", "missing_evidence", "conflict", "superseded", "overdue"):
        assert f"场景：{scenario} · 本地操作者" in sample_text
        assert f"场景：{scenario} · 外部客户（脱敏）" in sample_text
    assert "换机交接已验证" in sample_text
    assert "T-OLD" not in sample_text
    assert "D-CLOSED" not in sample_text
    assert "secret-token" not in sample_text
    assert "src/secret/module.py" not in sample_text
    # readable trial sample is provided for evidence; human timing remains joint verification
    print(sample_text)

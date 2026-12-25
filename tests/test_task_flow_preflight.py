"""Preflight tests: required reads (S01/MFP-0150/0153), briefs, file ownership (MFP-0155)."""

from __future__ import annotations

import copy

from test_task_flow_support import (
    at,
    input_item,
    make_flow,
    make_task,
    worker,
    write,
)

from meta_flow.task_flow import (
    PacketBrief,
    PreflightPolicy,
    RequiredInput,
    derive_verify_scope,
    normalize_path,
    path_allowed,
)


def _codes(result) -> list[str]:
    return [r.code for r in result.blocking_reasons]


def _rules(result) -> list[str]:
    return [r.rule for r in result.blocking_reasons]


def test_preflight_actionable_with_inputs_readonly_and_writes():
    flow = make_flow([make_task("t1")])
    reads = [
        input_item("fixture-1", kind="fixture", read_path="tests/fixtures/a.json"),
        input_item("baseline-1", kind="assertion_baseline", read_path="tests/baseline.txt"),
        input_item("dep-1", kind="dependency", read_path="deps/list.json"),
    ]
    writes = [write("src/a/mod.py", digest="d1", previous_digest="d0")]
    result = flow.Preflight(("A", "t1"), "S1", reads, writes, actor=worker(), now=at())
    assert result.actionable is True
    assert result.blocking_reasons == ()
    assert result.owner == "worker"
    assert result.owner_role == "worker"
    assert result.stage == "S1"
    assert result.round == 0
    assert {g.input_id for g in result.read_grants} == {"fixture-1", "baseline-1", "dep-1"}
    assert all(g.read_only and g.approved for g in result.read_grants)
    assert [c.path for c in result.file_changes] == ["src/a/mod.py"]
    assert result.write_decisions[0].allowed is True
    assert result.write_decisions[0].included_in_change_list is True
    # read-only grants never grant write: a read-only path cannot be proposed
    ro_write = flow.Preflight(
        ("A", "t1"),
        "S1",
        [input_item("fixture-1", read_path="src/a/mod.py")],
        [write("src/a/mod.py", digest="d1", previous_digest="d0")],
        actor=worker(),
        now=at(),
    )
    assert ro_write.actionable is False
    assert "READ_ONLY_INPUT" in ro_write.write_decisions[0].code


def test_s01_missing_one_input_reports_id_owner_reverify_and_only_blocks_step():
    flow = make_flow([make_task("t1")])
    reads = [
        input_item("fixture-1", kind="fixture", read_path="tests/fixtures/a.json"),
        input_item(
            "assertion-2",
            kind="assertion_baseline",
            read_path=None,
            available=False,
            supplement_owner="manager",
            reverify_method="补齐断言基准后重跑 S1 验证",
        ),
    ]
    result = flow.Preflight(("A", "t1"), "S1", reads, [write("src/a/x.py")], now=at())
    assert result.actionable is False
    assert len(result.input_gaps) == 1
    gap = result.input_gaps[0]
    assert gap.input_id == "assertion-2"
    assert gap.supplement_owner == "manager"
    assert gap.reverify_method == "补齐断言基准后重跑 S1 验证"
    assert gap.affected_steps == ("S1",)
    reason = result.blocking_reasons[0]
    assert reason.code == "INPUT_GAP"
    assert reason.target == "assertion-2"
    assert reason.details["gap_code"] == "INPUT_UNAVAILABLE"
    assert reason.details["supplement_owner"] == "manager"
    assert "补齐" in reason.remediation
    # the present fixture still received a read-only grant
    assert [g.input_id for g in result.read_grants] == ["fixture-1"]
    # writes remain checked, but the step is not actionable until input is supplemented
    assert result.write_decisions[0].allowed is True


def test_s01_context_and_closed_prerequisite_outcome():
    flow = make_flow([make_task("t1")])
    reads = [
        input_item("ctx-project", kind="context", read_path="project/PROJECT.yaml", context_kind="project"),
        input_item("ctx-target", kind="context", read_path="project/goals.yml", context_kind="target"),
        input_item("ctx-req", kind="context", read_path="requirements/REQ-0037.md", context_kind="requirement"),
        input_item("ctx-roadmap", kind="context", read_path="roadmap/ROADMAP.yaml", context_kind="roadmap"),
        input_item("ctx-decision", kind="context", read_path="requirements/changes/CHG-0042.md", context_kind="decision"),
        input_item("ctx-resp", kind="context", read_path="state/responsibility.json", context_kind="responsibility"),
        input_item("ctx-action", kind="context", read_path="state/next-action.json", context_kind="action"),
        input_item(
            "p1-outcome",
            kind="prerequisite_outcome",
            read_path="outcomes/p1.md",
            context_kind="prerequisite_outcome",
            prerequisite_result="p1 delivered API v1.2",
            applicability="proven",
        ),
    ]
    result = flow.Preflight(("A", "t1"), "S1", reads, [], now=at())
    assert result.actionable is True
    outcome_grant = next(g for g in result.read_grants if g.input_id == "p1-outcome")
    assert outcome_grant.prerequisite_result == "p1 delivered API v1.2"
    # missing p1 outcome conclusion -> INPUT_GAP, not inferred from history
    missing = copy.deepcopy(reads)
    missing[-1] = input_item(
        "p1-outcome",
        kind="prerequisite_outcome",
        read_path="outcomes/p1.md",
        context_kind="prerequisite_outcome",
        prerequisite_result=None,
    )
    bad = flow.Preflight(("A", "t1"), "S1", missing, [], now=at())
    assert bad.actionable is False
    assert bad.input_gaps[0].code == "PREREQUISITE_OUTCOME_MISSING"
    assert bad.blocking_reasons[0].target == "p1-outcome"


def test_mfp0150_controlled_brief_present_missing_over_budget_and_full_copy():
    task = make_task("t1", with_review=False)
    flow = make_flow([task])
    brief = PacketBrief(
        summary="M 方案：SQLite 本地事务权威，Git 保留长期正文与快照；用户负责跨机同步。",
        source_ref="DP-R5-01",
        digest="sha256:abc",
        max_bytes=512,
    )
    reads = [RequiredInput(input_id="brief-DP", kind="brief", brief=brief)]
    ok = flow.Preflight(("A", "t1"), "S1", reads, [], now=at())
    assert ok.actionable is True
    grant = ok.read_grants[0]
    assert grant.summary_included is True
    assert grant.source_ref == "DP-R5-01"
    assert grant.path == "brief://DP-R5-01"
    assert grant.read_only is True
    assert ok.packet_briefs[0]["input_id"] == "brief-DP"
    assert ok.packet_briefs[0]["bytes"] <= 512

    missing = flow.Preflight(
        ("A", "t1"), "S1", [RequiredInput(input_id="brief-DP", kind="brief")], [], now=at()
    )
    assert missing.actionable is False
    assert missing.input_gaps[0].code == "INPUT_BRIEF_MISSING"
    assert missing.blocking_reasons[0].code == "INPUT_GAP"
    assert missing.blocking_reasons[0].rule == "input_brief_missing"
    assert missing.blocking_reasons[0].details["supplement_owner"] == "manager"

    oversized = PacketBrief(
        summary="超长摘要" * 40, source_ref="SPM-R5-01", digest="sha256:def", max_bytes=32
    )
    over = flow.Preflight(
        ("A", "t1"),
        "S1",
        [RequiredInput(input_id="brief-SPM", kind="brief", brief=oversized)],
        [],
        now=at(),
    )
    assert over.actionable is False
    assert over.input_gaps[0].code == "BRIEF_OVER_BUDGET"
    assert over.blocking_reasons[0].rule == "brief_budget"

    full_copy = PacketBrief(
        summary="整份契约全文", source_ref="SPEC-R5-TASK", full_contract_copy=True
    )
    denied = flow.Preflight(
        ("A", "t1"),
        "S1",
        [RequiredInput(input_id="brief-full", kind="brief", brief=full_copy)],
        [],
        now=at(),
    )
    assert denied.actionable is False
    assert denied.input_gaps[0].code == "BRIEF_FULL_COPY_DENIED"


def test_mfp0153_verify_scope_empty_fails_closed_with_suggestion():
    task = make_task(
        "v1",
        with_review=False,
        stage_kind="verify",
        verify_commands=("ruff check .", "pytest -q tests/test_guard.py"),
        verify_scope=(),
    )
    flow = make_flow([task])
    result = flow.Preflight(
        ("A", "v1"),
        "S1",
        [input_item("guard-test", kind="fixture", read_path="tests/test_guard.py")],
        [],
        now=at(),
    )
    assert result.actionable is False
    assert result.input_gaps[0].code == "READ_SCOPE_MISSING"
    assert result.blocking_reasons[0].code == "INPUT_GAP"
    assert result.blocking_reasons[0].rule == "verify_scope_required_or_derived"
    assert set(result.derived_verify_scope) == {".", "tests/test_guard.py"}
    assert "verify_scope" in result.blocking_reasons[0].remediation


def test_mfp0153_declared_scope_allows_command_paths_and_rejects_out_of_bounds():
    task = make_task(
        "v2",
        with_review=False,
        stage_kind="verify",
        verify_commands=("pytest -q tests/test_guard.py",),
        verify_scope=("tests/**",),
    )
    flow = make_flow([task])
    allowed = flow.Preflight(
        ("A", "v2"),
        "S1",
        [input_item("guard-test", kind="fixture", read_path="tests/test_guard.py")],
        [],
        now=at(),
    )
    assert allowed.actionable is True
    assert allowed.read_grants[0].path == "tests/test_guard.py"

    out_task = make_task(
        "v3",
        with_review=False,
        stage_kind="verify",
        verify_commands=("ruff check .",),
        verify_scope=("tests/**",),
    )
    flow.register(out_task)
    out = flow.Preflight(("A", "v3"), "S1", [], [], now=at())
    assert out.actionable is False
    assert out.blocking_reasons[0].code == "DENIED"
    assert out.blocking_reasons[0].rule == "verify_scope_bounds"
    assert out.input_gaps[0].code == "READ_OUT_OF_SCOPE"

    root_task = make_task(
        "v4",
        with_review=False,
        stage_kind="verify",
        verify_commands=("ruff check .",),
        verify_scope=(".",),
    )
    flow.register(root_task)
    root = flow.Preflight(
        ("A", "v4"),
        "S1",
        [input_item("src-read", kind="fixture", read_path="src/meta_flow/task.py")],
        [],
        now=at(),
    )
    assert root.actionable is True

    # read outside declared verify scope is refused
    read_out = flow.Preflight(
        ("A", "v2"),
        "S1",
        [input_item("src-read", kind="fixture", read_path="src/meta_flow/task.py")],
        [],
        now=at(),
    )
    assert read_out.actionable is False
    assert read_out.input_gaps[0].code == "READ_OUT_OF_SCOPE"


def test_mfp0153_auto_derive_and_legacy_verify_without_commands():
    task = make_task(
        "v5",
        with_review=False,
        stage_kind="verify",
        verify_commands=("pytest -q tests/test_x.py",),
        verify_scope=(),
    )
    flow = make_flow([task])
    auto = flow.Preflight(
        ("A", "v5"),
        "S1",
        [],
        [],
        now=at(),
        policy=PreflightPolicy(auto_derive_verify_scope=True),
    )
    assert auto.actionable is True
    assert any("verify_scope_derived_from_commands" in w for w in auto.warnings)
    assert auto.derived_verify_scope == ("tests/test_x.py",)

    legacy = make_task(
        "v6",
        with_review=False,
        stage_kind="verify",
        verify_commands=(),
        verify_scope=(),
    )
    flow.register(legacy)
    blocked = flow.Preflight(
        ("A", "v6"),
        "S1",
        [input_item("t", read_path="tests/test_legacy.py")],
        [],
        now=at(),
    )
    assert blocked.actionable is False
    assert blocked.input_gaps[0].code == "READ_SCOPE_MISSING"
    assert any("verify_scope" in r.remediation for r in blocked.blocking_reasons)

    derived_ok = flow.Preflight(
        ("A", "v6"),
        "S1",
        [input_item("t", read_path="tests/test_legacy.py")],
        [],
        now=at(),
        policy=PreflightPolicy(auto_derive_verify_scope=True),
    )
    assert derived_ok.actionable is True
    assert any("verify_scope_derived_from_reads" in w for w in derived_ok.warnings)

    assert derive_verify_scope(["uv run pytest -q tests/test_a.py && ruff check .", "mf docs check"]) == (
        ".",
        "tests/test_a.py",
    )


def test_mfp0155_untracked_ownership_rework_and_isolation_in_preflight():
    task = make_task("t1", with_review=False)
    flow = make_flow([task])
    # first-round untracked file owned by this task, later edited in rework round
    rework_task = copy.deepcopy(task)
    rework_task.current_round = 1
    rework_task.round = 1
    rework_task.stage_state("S1").status = "in_progress"
    rework_task.stage_state("S1").round = 1
    flow.register(rework_task, overwrite=True)
    owned = write(
        "src/a/new.py",
        change="modified",
        tracked=False,
        digest="v2",
        previous_digest="v1",
        first_created_by_task="t1",
        first_created_round=0,
        first_created_scope=("src/a/**",),
        registered_round=0,
    )
    tracked_change = write("src/a/mod.py", digest="d2", previous_digest="d1")
    unchanged = write("src/a/same.py", digest="d1", previous_digest="d1")
    reads = [input_item("fixture-1", read_path="src/a/prereq.py")]
    result = flow.Preflight(
        ("A", "t1"),
        "S1",
        reads,
        [owned, tracked_change, unchanged],
        now=at(hours=1),
    )
    assert result.actionable is True
    paths = [c.path for c in result.file_changes]
    assert paths == ["src/a/new.py", "src/a/mod.py"]
    new_change = result.file_changes[0]
    assert new_change.origin_round == 0
    assert new_change.current_round == 1
    assert new_change.previous_digest == "v1"
    assert new_change.digest == "v2"
    assert new_change.tracked is False
    assert new_change.first_created_scope == ("src/a/**",)
    decisions = {d.path: d for d in result.write_decisions}
    assert decisions["src/a/new.py"].reason.startswith("untracked owned by task")
    assert decisions["src/a/same.py"].code == "UNCHANGED"
    assert decisions["src/a/same.py"].included_in_change_list is False
    assert result.unchanged_files == ("src/a/same.py",)
    # read-only prerequisite file untouched; it is not in file_changes
    assert "src/a/prereq.py" not in paths

    # negative matrix: each violation is isolated and actionable
    bad_writes = [
        write("src/a/prereq.py", digest="d9", previous_digest="d8"),  # read-only input
        write("build/out.o", tracked=False, ignored=True, digest="d1"),
        write("src/a/other.py", owner_task="t9"),
        write("src/a/shared.py", ambiguous_owners=("t1", "t2")),
        write("src/b/x.py"),
        write("../escape.py", digest="d1"),
        write("src/a/unreg.py", tracked=False, digest="d1", previous_digest=None, change="added"),
        write(
            "src/a/wrongscope.py",
            tracked=False,
            digest="d1",
            previous_digest=None,
            first_created_by_task="t1",
            first_created_round=0,
            first_created_scope=("tests/**",),
            registered_round=0,
            change="modified",
        ),
        write(
            "src/a/othertask.py",
            tracked=False,
            digest="d1",
            previous_digest=None,
            first_created_by_task="t9",
            first_created_round=0,
            first_created_scope=("src/a/**",),
            registered_round=0,
            change="added",
        ),
    ]
    denied = flow.Preflight(
        ("A", "t1"), "S1", reads, bad_writes, now=at(hours=1)
    )
    assert denied.actionable is False
    codes = {d.path: d.code for d in denied.write_decisions}
    assert codes["src/a/prereq.py"] == "READ_ONLY_INPUT"
    assert codes["build/out.o"] == "IGNORED_ARTIFACT"
    assert codes["src/a/other.py"] == "OTHER_TASK_EXCLUSIVE"
    assert codes["src/a/shared.py"] == "OWNERSHIP_AMBIGUOUS"
    assert codes["src/b/x.py"] == "OUT_OF_SCOPE"
    assert codes["../escape.py"] == "PATH_TRAVERSAL"
    assert codes["src/a/unreg.py"] == "UNTRACKED_UNREGISTERED"
    assert codes["src/a/wrongscope.py"] == "FIRST_CREATION_OUT_OF_SCOPE"
    assert codes["src/a/othertask.py"] == "OTHER_TASK_EXCLUSIVE"


def test_preflight_rejects_closed_frozen_escalated_and_cross_project():
    closed_task = make_task("t1", with_review=False)
    closed_task.open = False
    flow = make_flow([closed_task])
    closed = flow.Preflight(("A", "t1"), "S1", [], [], now=at())
    assert closed.actionable is False
    assert any(r.code == "TASK_CLOSED" for r in closed.blocking_reasons)

    frozen_task = make_task("t2", with_review=False)
    frozen_task.frozen = True
    frozen_task.result = "awaiting_user"
    flow.register(frozen_task)
    frozen = flow.Preflight(("A", "t2"), "S1", [], [], now=at())
    assert frozen.actionable is False
    assert any(r.rule == "exception_confirmation_freeze" for r in frozen.blocking_reasons)

    escalated = make_task("t3", with_review=False)
    escalated.result = "escalated"
    escalated.owner = "manager"
    escalated.owner_role = "manager"
    flow.register(escalated)
    esc = flow.Preflight(("A", "t3"), "S1", [], [], now=at())
    assert esc.actionable is False
    assert any(r.rule == "third_rework_escalation" for r in esc.blocking_reasons)

    from meta_flow.task_flow import TaskFlowError

    try:
        flow.Preflight(("A", "t2"), "S1", [], [], actor=worker(project="B"))
    except TaskFlowError as exc:
        assert exc.code == "DENIED"
        assert exc.rule == "project_isolation"
    else:  # pragma: no cover
        raise AssertionError("cross-project preflight must be denied")


def test_path_helpers_reject_unsafe_paths_and_match_scopes():
    assert normalize_path("src/a/x.py") == "src/a/x.py"
    for bad in ("/etc/passwd", "../x", "a/../b", "C:\\x", ""):
        try:
            normalize_path(bad)
        except ValueError:
            pass
        else:  # pragma: no cover
            raise AssertionError(f"path should be rejected: {bad!r}")
    assert path_allowed("src/a/sub/x.py", ("src/a/**",)) is True
    assert path_allowed("tests/test_task.py", ("tests/test_task*.py",)) is True
    assert path_allowed("tests/other.py", ("tests/test_task*.py",)) is False
    assert path_allowed("tests/x.py", (".",)) is True

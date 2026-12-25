"""Acceptance scenarios: S01, S10 isolated regression sample, T group, N3–4,
R2, R5, MFP-0156 exit blockers and confirmation disconnect before/after."""

from __future__ import annotations

from test_task_flow_support import (
    acquire,
    at,
    heartbeat_for,
    input_item,
    make_flow,
    make_task,
    manager,
    review_and_accept,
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
    HeartbeatRecord,
    ItemDecision,
    PacketBrief,
    RequiredInput,
    ResultKind,
    ResumeDependency,
    TaskFlowError,
    TaskViews,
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


def _closed_accepted_task(task_id: str) -> object:
    flow = make_flow([make_task(task_id, with_review=False)])
    submit_ready(
        flow,
        task_id=task_id,
        files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
        now=at(),
    )
    t = flow.task("A", task_id)
    flow.Resolve(
        t.rev,
        "accept",
        "accepted with evidence",
        task_key=("A", task_id),
        actor=manager("A"),
        now=at(minutes=2),
    )
    return flow.task("A", task_id)


# ---------------------------------------------------------------------------
# S01 · resume normal and rework continuation, full inputs vs one missing input
# ---------------------------------------------------------------------------
def test_s01_resume_normal_and_rework_with_full_or_missing_single_input():
    flow = make_flow(
        [
            make_task("t1", with_review=False),
            make_task("t2"),
        ]
    )
    deps = [
        ResumeDependency(
            ref="p1",
            closed=True,
            outcome_version="v1.2",
            applicability="proven",
            evidence_refs=("artifact://A/p1-api",),
            conclusion="p1 delivered stable API v1.2",
            outcome_ref="artifact://A/p1-api",
            task_package_ref="historical/tasks/p1/TASK.yaml",
        )
    ]
    all_context = [
        input_item("ctx-project", read_path="project/PROJECT.yaml", context_kind="project"),
        input_item("ctx-target", read_path="project/goals.yml", context_kind="target"),
        input_item("ctx-req", read_path="requirements/REQ-0037.md", context_kind="requirement"),
        input_item("ctx-roadmap", read_path="roadmap/ROADMAP.yaml", context_kind="roadmap"),
        input_item("ctx-decision", read_path="requirements/changes/CHG-0042.md", context_kind="decision"),
        input_item("ctx-resp", read_path="state/responsibility.json", context_kind="responsibility"),
        input_item("ctx-action", read_path="state/next-action.json", context_kind="action"),
        input_item("fixture-1", read_path="tests/fixtures/t1.json"),
        input_item(
            "p1-outcome",
            kind="prerequisite_outcome",
            read_path="outcomes/p1.md",
            context_kind="prerequisite_outcome",
            prerequisite_result="p1 delivered stable API v1.2",
            applicability="proven",
        ),
    ]
    t1_full = flow.ResumeOpen(
        "t1",
        "rev-full",
        deps,
        "worker2",
        all_context,
        source_project="A",
        actor=worker("A"),
        state="pending",
        content="continue t1 normal flow",
        scope=("src/a/**",),
        responsibility="worker",
        next_step="finish t1 implementation",
        now=at(minutes=1),
    )
    assert t1_full.action == "resumed_open"
    assert t1_full.open is True
    assert t1_full.content == "continue t1 normal flow"
    assert t1_full.scope == ("src/a/**",)
    assert t1_full.responsibility == "worker"
    assert t1_full.next_step == "finish t1 implementation"
    assert t1_full.assignee == "worker2"
    assert t1_full.next_owner == "worker2"
    assert t1_full.lease is None
    assert t1_full.dropped_legacy  # p1 task package not imported
    dep = t1_full.inherited_dependencies[0]
    assert dep["outcome_version"] == "v1.2"
    assert dep["conclusion"] == "p1 delivered stable API v1.2"
    assert "task_package" not in dep

    # only one missing input blocks t1; input ID, supplement owner and re-verify method are reported
    missing = flow.ResumeOpen(
        "t1",
        "rev-missing",
        deps,
        "worker2",
        [
            input_item("fixture-1", read_path="tests/fixtures/t1.json"),
            input_item(
                "assertion-2",
                kind="assertion_baseline",
                available=False,
                supplement_owner="manager",
                reverify_method="补齐断言基准后复验 t1",
            ),
        ],
        source_project="A",
        actor=worker("A"),
        state="pending",
        now=at(minutes=2),
    )
    assert missing.action == "blocked"
    assert missing.open is True
    gap = missing.blocking_reasons[0]
    assert gap.code == "INPUT_GAP"
    assert gap.target == "assertion-2"
    assert gap.details["supplement_owner"] == "manager"
    assert gap.details["reverify_method"] == "补齐断言基准后复验 t1"

    # t2 rework continuation: preserve responsibility/remaining, reject old lease rights
    submit_ready(
        flow,
        task_id="t2",
        files=[write("src/a/t2.py", digest="d1", previous_digest="d0")],
        now=at(),
    )
    t2 = flow.task("A", "t2")
    rework = flow.Resolve(
        t2.rev,
        "rework",
        "t2 rework needed",
        remaining=["fix t2 branch coverage"],
        task_key=("A", "t2"),
        actor=reviewer(),
        new_session_id="sess-t2-2",
        now=at(minutes=3),
    )
    t2_resume = flow.ResumeOpen(
        "t2",
        "rev-rework",
        [],
        "worker3",
        [input_item("fixture-2", read_path="tests/fixtures/t2.json")],
        source_project="A",
        actor=worker("A"),
        state="rework",
        content="fix rejected round for t2",
        scope=("src/a/**",),
        responsibility="worker",
        next_step="fix branch coverage",
        old_lease=rework.lease,
        now=at(minutes=4),
    )
    assert t2_resume.action == "resumed_open"
    assert t2_resume.open is True
    assert t2_resume.result == "rework"
    assert t2_resume.content == "fix rejected round for t2"
    assert t2_resume.next_action == "reacquire-lease-in-new-session"
    assert t2_resume.lease is None
    assert t2_resume.execution_right is None
    assert any("old_lease:" in x for x in t2_resume.dropped_legacy)
    assert "old_instructions_not_executed" in t2_resume.warnings

    # after supplementing the missing input, t1 can be re-acquired under a new revision
    fixed = flow.ResumeOpen(
        "t1",
        "rev-fixed",
        deps,
        "worker2",
        [
            input_item("fixture-1", read_path="tests/fixtures/t1.json"),
            input_item("assertion-2", kind="assertion_baseline", read_path="tests/baseline.txt"),
        ],
        source_project="A",
        actor=worker("A"),
        state="pending",
        content="continue t1 normal flow",
        scope=("src/a/**",),
        responsibility="worker",
        next_step="finish t1 implementation",
        now=at(minutes=5),
    )
    assert fixed.action == "resumed_open"
    assert fixed.dedupe_key == "A:t1:rev-fixed"
    assert fixed.output_digest


# ---------------------------------------------------------------------------
# S10 / T · isolated regression fixtures (T079/T085→T091, T095/T096)
# ---------------------------------------------------------------------------
def test_s10_t079_t085_to_t091_ready_replay_two_and_executable_zero():
    successor = _closed_accepted_task("T091")
    # two original ready cards whose verified replacement is T091
    old1 = make_task("T079", with_review=False, title="Old ready card")
    old2 = make_task("T085", with_review=False, title="Old ready card 2")
    old1.superseded_by = "A:T091"
    old2.superseded_by = "A:T091"
    flow = make_flow([old1, old2, successor])
    views = TaskViews(flow.tasks(), open_set_version=0)
    # read-only replay: original ready 2, executable 0
    assert views.count("A") == 2
    assert views.recommendations("A")
    for tid in ("T079", "T085"):
        pre = flow.Preflight(("A", tid), "S1", [], [], actor=worker(), now=at())
        assert pre.actionable is False
        assert any(
            r.rule == "verified_replacement_disables_dispatch"
            for r in pre.blocking_reasons
        )
        assert "T091" in pre.blocking_reasons[-1].alternative
    # verified replacement closes both normal cards, exit not blocked by them
    for tid in ("T079", "T085"):
        t = flow.task("A", tid)
        receipt = flow.Resolve(
            t.rev,
            "supersede",
            "replacement verified",
            replacement_verified=True,
            verification_basis=f"T091 verified replacement for {tid}",
            successor_key=("A", "T091"),
            successor_rev=flow.task("A", "T091").rev,
            task_key=("A", tid),
            actor=manager("A"),
            now=at(minutes=5),
        )
        assert receipt.closed is True
        assert receipt.close.category == "superseded"
        assert receipt.close.successor == "T091"
        assert flow.validate_terminal_state(("A", tid), now=at(minutes=6)).ok is True
    after = TaskViews(flow.tasks(), outcomes=flow.list_outcomes("A"))
    assert after.count("A") == 0
    assert after.recommendations("A") == []


def test_s10_t095_t096_decided_and_pending_rejections_judged_by_events_not_ids():
    def variant(task_id: str, decided: bool):
        flow = make_flow([make_task(task_id, with_review=False)])
        submit_ready(
            flow,
            task_id=task_id,
            files=[write("src/a/x.py", digest="d1", previous_digest="d0")],
            now=at(),
        )
        t = flow.task("A", task_id)
        if decided:
            receipt = flow.Resolve(
                t.rev,
                "final_reject",
                "verified duplicate; decided rejection",
                formal_disposition=True,
                task_key=("A", task_id),
                actor=manager("A"),
                now=at(minutes=2),
            )
        else:
            receipt = flow.Resolve(
                t.rev,
                "rework",
                "rejection still pending work",
                remaining=["finish pending rejection work"],
                task_key=("A", task_id),
                actor=manager("A"),
                new_session_id="sess-pending",
                now=at(minutes=2),
            )
        return flow, receipt

    for task_id in ("T095", "T096"):
        decided_flow, decided_receipt = variant(task_id, decided=True)
        assert decided_receipt.closed is True
        assert decided_receipt.close.category == "final_rejected"
        assert decided_receipt.close.confirmation_basis == "verified duplicate; decided rejection"
        assert TaskViews(decided_flow.tasks()).count("A") == 0

        def reopen_decided(flow_obj=decided_flow, tid=task_id):
            return flow_obj.Resolve(
                flow_obj.task("A", tid).rev,
                "rework",
                "reopen decided rejection",
                task_key=("A", tid),
                actor=manager("A"),
                now=at(minutes=3),
            )

        _expect_error(
            reopen_decided,
            "TASK_CLOSED",
            "closed_rejects_commands",
        )
        pending_flow, pending_receipt = variant(task_id, decided=False)
        assert pending_receipt.open is True
        assert pending_receipt.result == ResultKind.REWORK.value
        assert pending_receipt.next_owner == "worker1"
        assert pending_receipt.details["rejection_reason"] == "rejection still pending work"
        assert pending_receipt.lease is not None and pending_receipt.lease.round == 1
        assert TaskViews(pending_flow.tasks()).count("A") == 1
        pre = pending_flow.Preflight(
            ("A", task_id),
            "S1",
            [],
            [],
            actor=worker("A", "worker1", "sess-pending"),
            now=at(minutes=3),
        )
        # not blocked by id; open pending work keeps responsibility with worker
        assert all(r.rule != "third_rework_escalation" for r in pre.blocking_reasons)
        assert pending_flow.task("A", task_id).rework_count == 1


# ---------------------------------------------------------------------------
# S10 / T · T107/T121 rework, T118 edit again, T125/T126 read gap
# ---------------------------------------------------------------------------
def test_s10_t107_t121_rework_and_t118_rework_untracked_edit_again():
    for task_id, session in (("T107", "sess-107-2"), ("T121", "sess-121-2")):
        flow = make_flow([make_task(task_id)])
        submit_ready(
            flow,
            task_id=task_id,
            files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
            now=at(),
        )
        t = flow.task("A", task_id)
        rework = flow.Resolve(
            t.rev,
            "rework",
            "review round 0 needs fixes",
            remaining=["fix round 0 findings"],
            task_key=("A", task_id),
            actor=reviewer(),
            new_session_id=session,
            now=at(minutes=1),
        )
        t = flow.task("A", task_id)
        resubmit = flow.Submit(
            rework.lease,
            t.rev,
            [],
            [ev_ref("e2", "d2", 20)],
            files=[write("src/a/mod.py", digest="d2", previous_digest="d1")],
            actor=worker("A", "worker1", session),
            now=at(minutes=2),
        )
        assert resubmit.status == "submitted"
        t = flow.task("A", task_id)
        flow.Resolve(
            t.rev,
            "PASS",
            "rework round passed",
            task_key=("A", task_id),
            actor=reviewer(subject="rev2", session_id="sess-r2"),
            now=at(minutes=3),
        )
        t = flow.task("A", task_id)
        accept = flow.Resolve(
            t.rev,
            "accept",
            "accepted after rework",
            clear_obligations=True,
            task_key=("A", task_id),
            actor=manager("A"),
            now=at(minutes=4),
        )
        assert accept.closed is True
        assert flow.validate_terminal_state(("A", task_id), now=at(minutes=5)).ok is True

    # T118: first round newly added untracked file edited again in rework
    flow = make_flow([make_task("T118")])
    first, _ = submit_ready(
        flow,
        task_id="T118",
        files=[
            write(
                "src/a/new_untracked.py",
                change="added",
                tracked=False,
                digest="v1",
                previous_digest=None,
                first_created_by_task="T118",
                first_created_round=0,
                first_created_scope=("src/a/**",),
                registered_round=0,
            )
        ],
        round_registrations=("src/a/new_untracked.py",),
        now=at(),
    )
    assert [f.path for f in first.submission.files] == ["src/a/new_untracked.py"]
    t = flow.task("A", "T118")
    rework = flow.Resolve(
        t.rev,
        "rework",
        "edit the new untracked file again",
        remaining=["edit again"],
        task_key=("A", "T118"),
        actor=reviewer(),
        new_session_id="sess-118-2",
        now=at(minutes=1),
    )
    t = flow.task("A", "T118")
    edited = flow.Submit(
        rework.lease,
        t.rev,
        [],
        [ev_ref("e2", "d2", 20)],
        files=[
            write(
                "src/a/new_untracked.py",
                change="modified",
                tracked=False,
                digest="v2",
                previous_digest="v1",
                first_created_by_task="T118",
                first_created_round=0,
                first_created_scope=("src/a/**",),
                registered_round=0,
            ),
            write("src/a/tracked.py", digest="d2", previous_digest="d1"),
        ],
        actor=worker("A", "worker1", "sess-118-2"),
        now=at(minutes=2),
    )
    files = receipt_files = edited.submission.files
    assert [f.path for f in receipt_files] == [
        "src/a/new_untracked.py",
        "src/a/tracked.py",
    ]
    untracked = files[0]
    assert untracked.origin_round == 0
    assert untracked.current_round == 1
    assert untracked.digest == "v2"
    assert untracked.previous_digest == "v1"
    assert untracked.tracked is False


def test_s10_t125_t126_read_gap_preflight_and_resume():
    for task_id in ("T125", "T126"):
        flow = make_flow([make_task(task_id, with_review=False)])
        pre = flow.Preflight(
            ("A", task_id),
            "S1",
            [
                input_item(
                    "assertion-baseline",
                    kind="assertion_baseline",
                    available=False,
                    supplement_owner="manager",
                    reverify_method="补齐断言基准后重验",
                )
            ],
            [],
            actor=worker(),
            now=at(),
        )
        assert pre.actionable is False
        assert pre.input_gaps[0].input_id == "assertion-baseline"
        assert pre.input_gaps[0].supplement_owner == "manager"
        assert pre.input_gaps[0].reverify_method == "补齐断言基准后重验"
        brief_gap = flow.Preflight(
            ("A", task_id),
            "S1",
            [RequiredInput(input_id="brief-DP", kind="brief")],
            [],
            actor=worker(),
            now=at(),
        )
        assert brief_gap.actionable is False
        assert brief_gap.input_gaps[0].code == "INPUT_BRIEF_MISSING"
        # supplement then resume under a new revision
        resumed = flow.ResumeOpen(
            task_id,
            "v1",
            [],
            "worker2",
            [
                input_item(
                    "assertion-baseline",
                    kind="assertion_baseline",
                    read_path="tests/baseline.txt",
                ),
                RequiredInput(
                    input_id="brief-DP",
                    kind="brief",
                    brief=PacketBrief(
                        summary="受控摘要：按当前门重验",
                        source_ref="DP-R5-01",
                        digest="sha256:x",
                    ),
                ),
            ],
            source_project="A",
            actor=worker("A"),
            state="pending",
            now=at(minutes=2),
        )
        assert resumed.action == "resumed_open"
        assert resumed.lease is None


# ---------------------------------------------------------------------------
# S10 / T · T130/T132 legal terminal vs deliberately retained active lease
# ---------------------------------------------------------------------------
def test_s10_t130_t132_legal_terminal_and_retained_lease_negative():
    # T130 legal terminal
    legal_flow = make_flow([make_task("T130")])
    submit_ready(
        legal_flow,
        task_id="T130",
        files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
        now=at(),
    )
    review_and_accept(legal_flow, task_id="T130", now=at(minutes=10))
    legal = legal_flow.validate_terminal_state(("A", "T130"), now=at(minutes=11))
    assert legal.ok is True
    assert legal.violations == ()
    assert TaskViews(legal_flow.tasks()).count("A") == 0

    # T132 negative: closed task keeps a deliberately retained valid lease
    bad_flow = make_flow([make_task("T132")])
    submit_ready(
        bad_flow,
        task_id="T132",
        files=[write("src/a/mod.py", digest="d1", previous_digest="d0")],
        now=at(),
    )
    review_and_accept(bad_flow, task_id="T132", now=at(minutes=10))
    # simulate old session retaining a valid lease instead of yielding
    retained = acquire(
        bad_flow,
        "A",
        "T132",
        stage="S2",
        round_no=0,
        owner="worker1",
        session_id="sess-stale",
        now=at(minutes=10),
    )
    bad = bad_flow.validate_terminal_state(("A", "T132"), now=at(minutes=11))
    assert bad.ok is False
    assert any(v.code == "ACTIVE_LEASE" for v in bad.violations)
    assert bad.active_lease_id == retained.lease_id
    # old heartbeat on a legal closed task (T130) is legal and ignored
    old_hb = HeartbeatRecord(
        project="A",
        task_id="T130",
        stage="S1",
        round=0,
        owner="worker1",
        session_id="sess-w1",
        fence=1,
        at=at(),
    )
    legal_with_old = legal_flow.validate_terminal_state(
        ("A", "T130"), now=at(minutes=12), heartbeats=[old_hb]
    )
    assert legal_with_old.ok is True
    assert legal_with_old.ignored_heartbeats == (old_hb,)


# ---------------------------------------------------------------------------
# T confirm · disconnect before/after confirmation consumption once
# ---------------------------------------------------------------------------
def test_t_confirm_disconnect_before_and_after_commit_consumes_at_most_once():
    flow = make_flow([make_task("t-confirm", title="Confirm Task", with_review=False)])
    spec = ExceptionSpec(
        reason="终止未验证项",
        loss="还有 1 项未验证",
        disposition_plan="由 Manager 留存风险",
        responsible_person="manager1",
        evidence_version="v1",
        expires_at=at(hours=2),
        request_id="exc-confirm-1",
        items=(
            ExceptionItemSpec(
                item_id="i1",
                description="还有 1 项未验证",
                impact="终止将失去换机验证",
                options=("confirm_abandon", "retain_rework", "transfer"),
            ),
        ),
        authorized_user="alice",
    )
    flow.Resolve(
        0,
        "cancel",
        "terminate incomplete work",
        exception=spec,
        task_key=("A", "t-confirm"),
        actor=manager("A"),
        now=at(minutes=1),
    )
    # disconnect before confirming: no record, no assumed consent
    stored = flow.task("A", "t-confirm")
    assert stored.open is True
    assert stored.close is None
    assert stored.exception_requests[0].status == "pending"
    assert stored.exception_requests[0].consumed is False
    assert [e["kind"] for e in flow.events("A", "t-confirm")].count("task_closed") == 0
    proof = ConfirmationProof(
        user_identity="alice",
        decision="confirm",
        quote_or_selection="确认放弃本项",
        at=at(minutes=2),
        basis="用户原话",
        credential_valid=True,
        items=(
            ItemDecision(
                item_id="i1",
                decision="confirm_abandon",
                user_identity="alice",
                quote_or_selection="确认放弃本项",
                at=at(minutes=2),
                basis="用户原话",
            ),
        ),
    )
    # first confirmation commits; response lost
    first = flow.ConfirmClose("exc-confirm-1", "confirm", proof, now=at(minutes=2))
    assert first.closed is True
    events_after_commit = len(flow.events("A", "t-confirm"))
    # reconnect retries by request id: original result, at most one consumption
    reconnect = flow.ConfirmClose("exc-confirm-1", "confirm", proof, now=at(minutes=3))
    assert reconnect.replayed is True
    assert reconnect.closed is True
    assert len(flow.events("A", "t-confirm")) == events_after_commit
    assert [e["kind"] for e in flow.events("A", "t-confirm")].count("task_closed") == 1
    assert [e["kind"] for e in flow.events("A", "t-confirm")].count("confirmation_recorded") == 1
    assert flow.task("A", "t-confirm").rev == first.new_rev


# ---------------------------------------------------------------------------
# R2 / R5 · mixed rework, old heartbeat, acceptance and one-time confirmation
# ---------------------------------------------------------------------------
def test_r2_r5_mixed_rework_old_heartbeat_rejection_and_one_time_close():
    flow = make_flow([make_task("t2")])
    first, lease_round0 = submit_ready(
        flow,
        task_id="t2",
        files=[
            write(
                "src/a/untracked.py",
                change="added",
                tracked=False,
                digest="v1",
                previous_digest=None,
                first_created_by_task="t2",
                first_created_round=0,
                first_created_scope=("src/a/**",),
                registered_round=0,
            )
        ],
        round_registrations=("src/a/untracked.py",),
        now=at(),
    )
    t = flow.task("A", "t2")
    # reject pending -> open rework new round/lease/owner
    rework1 = flow.Resolve(
        t.rev,
        "rework",
        "round 0 needs changes",
        remaining=["edit hidden file"],
        task_key=("A", "t2"),
        actor=reviewer(),
        new_session_id="sess-r2-1",
        now=at(minutes=1),
    )
    assert rework1.open is True
    assert rework1.lease is not None and rework1.lease.round == 1
    assert rework1.lease.owner == "worker1"
    # round 1 submission edits the first-round untracked file again
    t = flow.task("A", "t2")
    round1_submit = flow.Submit(
        rework1.lease,
        t.rev,
        [],
        [ev_ref("e1", "d1", 10)],
        files=[
            write(
                "src/a/untracked.py",
                change="modified",
                tracked=False,
                digest="v2",
                previous_digest="v1",
                first_created_by_task="t2",
                first_created_round=0,
                first_created_scope=("src/a/**",),
                registered_round=0,
            )
        ],
        actor=worker("A", "worker1", "sess-r2-1"),
        now=at(minutes=2),
    )
    assert [f.origin_round for f in round1_submit.submission.files] == [0]
    old_round_heartbeat = heartbeat_for(lease_round0, at_time=at())
    assert flow.authority.is_heartbeat_current(
        old_round_heartbeat, task_key=("A", "t2"), now=at(minutes=2)
    ) is False
    # reject pending again -> round 2 open; old-round heartbeat cannot submit
    t = flow.task("A", "t2")
    rework2 = flow.Resolve(
        t.rev,
        "rework",
        "round 1 still needs changes",
        remaining=["fix hidden file"],
        task_key=("A", "t2"),
        actor=reviewer(subject="rev2", session_id="sess-r2-rev"),
        new_session_id="sess-r2-2",
        now=at(minutes=3),
    )
    assert rework2.open is True
    assert rework2.lease is not None and rework2.lease.round == 2
    t = flow.task("A", "t2")
    _expect_error(
        lambda: flow.Submit(
            rework2.lease,
            t.rev,
            [],
            [ev_ref("e2", "d2", 20)],
            files=[write("src/a/untracked.py", tracked=True, digest="d3", previous_digest="v2")],
            actor=worker("A", "worker1", "sess-r2-2"),
            heartbeat=old_round_heartbeat,
            now=at(minutes=4),
        ),
        "DENIED",
        "heartbeat_not_current",
    )
    # old round lease cannot submit
    _expect_error(
        lambda: flow.Submit(
            lease_round0,
            t.rev,
            [],
            [ev_ref("e2", "d2", 20)],
            files=[write("src/a/untracked.py", tracked=True, digest="d3", previous_digest="v2")],
            actor=worker("A", "worker1", "sess-w1"),
            now=at(minutes=4),
        ),
        "CONFLICT",
        "round_mismatch",
    )
    assert flow.task("A", "t2").current_round == 2
    assert flow.task("A", "t2").owner == "worker1"
    # valid current heartbeat + round 2 submit, review and accept -> closed
    t = flow.task("A", "t2")
    current_hb = heartbeat_for(rework2.lease, at_time=at(minutes=4))
    submit2 = flow.Submit(
        rework2.lease,
        t.rev,
        [],
        [ev_ref("e2", "d2", 20)],
        files=[
            write(
                "src/a/untracked.py",
                change="modified",
                tracked=False,
                digest="v3",
                previous_digest="v2",
                first_created_by_task="t2",
                first_created_round=0,
                first_created_scope=("src/a/**",),
                registered_round=0,
            )
        ],
        actor=worker("A", "worker1", "sess-r2-2"),
        heartbeat=current_hb,
        now=at(minutes=4),
    )
    assert submit2.status == "submitted"
    t = flow.task("A", "t2")
    flow.Resolve(
        t.rev,
        "PASS",
        "round 2 review passed",
        task_key=("A", "t2"),
        actor=reviewer(subject="rev3", session_id="sess-r3"),
        now=at(minutes=5),
    )
    t = flow.task("A", "t2")
    closed = flow.Resolve(
        t.rev,
        "accept",
        "accepted after two rework rounds",
        clear_obligations=True,
        task_key=("A", "t2"),
        actor=manager("A"),
        now=at(minutes=6),
    )
    assert closed.closed is True
    assert closed.close.category == "accepted"
    validation = flow.validate_terminal_state(
        ("A", "t2"), now=at(minutes=7), heartbeats=[old_round_heartbeat, current_hb]
    )
    assert validation.ok is True
    assert len(validation.ignored_heartbeats) == 2
    assert flow.authority.current_lease(("A", "t2"), now=at(minutes=7)) is None
    assert len(flow.list_outcomes("A")) == 1

    # R5 abnormal close variant still closes once via per-item confirmation
    flow2 = make_flow([make_task("t-r5", with_review=False)])
    spec = ExceptionSpec(
        reason="R5 异常关闭",
        loss="保留缺口",
        disposition_plan="Manager 留存",
        responsible_person="manager1",
        evidence_version="v1",
        expires_at=at(hours=2),
        request_id="exc-r5",
        items=(
            ExceptionItemSpec(
                item_id="r5i1",
                description="未验证项",
                impact="风险留存",
                options=("confirm_abandon", "retain_rework", "transfer"),
            ),
        ),
        authorized_user="alice",
    )
    flow2.Resolve(
        0,
        "cancel",
        "abnormal close variant",
        exception=spec,
        task_key=("A", "t-r5"),
        actor=manager("A"),
        now=at(minutes=1),
    )
    proof = ConfirmationProof(
        user_identity="alice",
        decision="confirm",
        quote_or_selection="确认放弃本项",
        at=at(minutes=2),
        basis="用户确认",
        items=(
            ItemDecision(
                item_id="r5i1",
                decision="confirm_abandon",
                user_identity="alice",
                quote_or_selection="确认放弃本项",
                at=at(minutes=2),
                basis="用户确认",
            ),
        ),
    )
    closed2 = flow2.ConfirmClose("exc-r5", "confirm", proof, now=at(minutes=2))
    assert closed2.closed is True
    replay2 = flow2.ConfirmClose("exc-r5", "confirm", proof, now=at(minutes=3))
    assert replay2.replayed is True
    assert [e["kind"] for e in flow2.events("A", "t-r5")].count("task_closed") == 1
    assert flow2.validate_terminal_state(("A", "t-r5"), now=at(minutes=4)).ok is True


# ---------------------------------------------------------------------------
# MFP-0156 · replaced/rejected cards, exit blockers and verified closure
# ---------------------------------------------------------------------------
def test_mfp0156_verified_replacement_decided_rejection_pending_and_real_blockers():
    flow = make_flow(
        [
            make_task("replaced-verified", with_review=False, title="Replaced verified"),
            make_task("replaced-unverified", with_review=False, title="Replaced unverified"),
            make_task("rejected-decided", with_review=False, title="Rejected decided"),
            make_task("rejected-pending", title="Rejected pending"),
            make_task("real-unfinished", with_review=False, title="Real unfinished"),
            make_task("replacement-target", with_review=False, title="Replacement target"),
            make_task("alt", with_review=False, title="Alternative outcome"),
        ]
    )
    # a fulfilled alternative outcome (closed accepted) usable as verified replacement
    submit_ready(
        flow,
        task_id="alt",
        files=[write("src/a/alt.py", digest="d1", previous_digest="d0")],
        now=at(),
    )
    alt_task = flow.task("A", "alt")
    flow.Resolve(
        alt_task.rev,
        "accept",
        "alternative delivered",
        task_key=("A", "alt"),
        actor=manager("A"),
        now=at(minutes=1),
    )
    assert flow.task("A", "alt").open is False
    assert flow.list_outcomes("A")

    # 1. verified replacement closes normally with rationale/next owner None
    src = flow.task("A", "replaced-verified")
    verified = flow.Resolve(
        src.rev,
        "supersede",
        "replacement verified",
        replacement_verified=True,
        verification_basis="verified replacement evidence alt-e1",
        successor_key=("A", "alt"),
        successor_rev=flow.task("A", "alt").rev,
        task_key=("A", "replaced-verified"),
        actor=manager("A"),
        now=at(minutes=2),
    )
    assert verified.closed is True
    assert verified.close.category == "superseded"
    assert verified.close.successor == "alt"
    assert verified.close.confirmation_basis == "verified replacement evidence alt-e1"

    # 2. unverified replacement cannot close; stays open and blocks exit
    src = flow.task("A", "replaced-unverified")
    _expect_error(
        lambda: flow.Resolve(
            src.rev,
            "supersede",
            "replacement supposed but not verified",
            replacement_verified=False,
            successor_key=("A", "alt"),
            successor_rev=flow.task("A", "alt").rev,
            task_key=("A", "replaced-unverified"),
            actor=manager("A"),
            now=at(minutes=3),
        ),
        "CONFLICT",
        "replacement_unverified",
    )
    unverified = flow.task("A", "replaced-unverified")
    assert unverified.open is True
    assert unverified.result != "superseded"

    # 3. decided rejection closes with formal basis and retains original evidence
    submit_ready(
        flow,
        task_id="rejected-decided",
        files=[write("src/a/r.py", digest="d1", previous_digest="d0")],
        now=at(),
    )
    t = flow.task("A", "rejected-decided")
    decided = flow.Resolve(
        t.rev,
        "final_reject",
        "verified duplicate; rejection decided",
        formal_disposition=True,
        task_key=("A", "rejected-decided"),
        actor=manager("A"),
        now=at(minutes=3),
    )
    assert decided.closed is True
    assert decided.close.category == "final_rejected"
    assert decided.close.original_result == "rejected_final"
    assert decided.close.confirmation_basis == "verified duplicate; rejection decided"
    assert decided.evidence_refs == ("e1",)

    # 4. rejection still needing work stays open with next owner and blocks exit
    submit_ready(
        flow,
        task_id="rejected-pending",
        files=[write("src/a/p.py", digest="d1", previous_digest="d0")],
        now=at(),
    )
    t = flow.task("A", "rejected-pending")
    pending = flow.Resolve(
        t.rev,
        "rework",
        "rejection still pending work",
        remaining=["complete rejection work"],
        task_key=("A", "rejected-pending"),
        actor=reviewer(),
        new_session_id="sess-pending",
        now=at(minutes=4),
    )
    assert pending.open is True
    assert pending.result == ResultKind.REWORK.value
    assert pending.next_owner == "worker1"
    assert pending.lease is not None and pending.lease.round == 1

    # 5. real unfinished task and active lease remain blockers
    unfinished = flow.task("A", "real-unfinished")
    acquire(
        flow,
        "A",
        "real-unfinished",
        stage="S1",
        round_no=0,
        owner="worker1",
        session_id="sess-real",
        now=at(minutes=5),
    )

    open_view = TaskViews(flow.tasks(), open_set_version=0)
    open_ids = {i.task_id for i in open_view.list_tasks("A").items}
    assert open_ids == {
        "replaced-unverified",
        "rejected-pending",
        "real-unfinished",
        "replacement-target",
    }
    assert "replaced-verified" not in open_ids
    assert "rejected-decided" not in open_ids
    # no fixed id exclusion: blockers are the ones with real open responsibility/lease
    blockers = []
    if unverified.open:
        blockers.append(("replaced-unverified", "unverified_replacement"))
    if pending.open:
        blockers.append(("rejected-pending", "pending_rejection"))
    if unfinished.open:
        blockers.append(("real-unfinished", "real_unfinished"))
    assert len(blockers) == 3
    lease = flow.authority.current_lease(("A", "real-unfinished"), now=at(minutes=6))
    assert lease is not None and lease.owner == "worker1"
    # verified replacement can be viewed via outcome alias / evidence; rejected decided has audit
    locked_out = TaskViews(flow.tasks(), outcomes=flow.list_outcomes("A"))
    handoff = locked_out.handoff("A")
    assert all(
        row["task_id"] not in ("replaced-verified", "rejected-decided")
        for row in handoff["open_tasks"]
    )
    assert handoff["outcomes"]

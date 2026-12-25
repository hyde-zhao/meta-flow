"""Reusable five-scenario samples (SPEC-R5-VIEW) and human-readable trial page."""

from __future__ import annotations

from typing import Any

from .models import (
    Acceptance,
    Capability,
    ConflictRecord,
    DecisionOption,
    DecisionRecord,
    EvidenceItem,
    Goal,
    OverdueRecord,
    Requirement,
    SpecRecord,
    TaskItem,
    ViewSource,
)

SCENARIOS = ("normal", "missing_evidence", "conflict", "superseded", "overdue")

_AS_OF = "2026-12-24T10:00:00Z"


def _base_goal() -> Goal:
    return Goal(
        goal_id="G1",
        title="换机交接可核实完成",
        description="目标经能力、增量、需求与验收证据按稳定 ID 追踪",
        capability_ids=("C1",),
        increment_ids=("I1",),
        owner="manager",
        owner_role="manager",
        customer_summary="换机交接能力稳定可用",
    )


def _base_requirement() -> Requirement:
    return Requirement(
        requirement_id="R1",
        title="换机交接能力",
        description="交接须可核实并保留凭据",
        description_rev="r1",
        substantive_rev="r1",
        goal_ids=("G1",),
        capability_ids=("C1",),
        spec_ids=("S1",),
        clauses=("交接可核实", "凭据可追溯"),
        supplier="designer",
        customer_summary="换机交接结果可核实",
    )


def _base_spec() -> SpecRecord:
    return SpecRecord(
        spec_id="S1",
        title="换机交接规格",
        version="s1.0",
        requirement_ids=("R1",),
    )


def _evidence(evidence_id: str = "E1", alias: str | None = None, digest: str = "sha256:aaa", **kwargs: Any) -> EvidenceItem:
    defaults = {
        "evidence_id": evidence_id,
        "alias": alias or evidence_id,
        "digest": digest,
        "available": True,
        "verified": True,
        "summary": "换机交接凭据",
        "redacted_summary": "交接凭据已核",
        "supplier": "maintainer",
    }
    defaults.update(kwargs)
    return EvidenceItem(**defaults)


def _acceptance(**kwargs: Any) -> Acceptance:
    defaults = {
        "acceptance_id": "A1",
        "capability_id": "C1",
        "requirement_id": "R1",
        "decision": "accepted",
        "applicable_version": "v1",
        "effective": True,
        "evidence_refs": ("E1",),
        "evidence_digests": (("E1", "sha256:aaa"),),
        "verified_at": _AS_OF,
        "outcome_alias": "换机交接已验证",
    }
    defaults.update(kwargs)
    return Acceptance(**defaults)


def scenario_source(name: str, *, project: str = "p1", as_of: str = _AS_OF) -> ViewSource:
    """Build the fixed snapshot for one of the five SPEC-R5-VIEW scenarios."""

    if name not in SCENARIOS:
        raise ValueError(f"unknown scenario: {name}")
    goal = _base_goal()
    requirement = _base_requirement()
    spec = _base_spec()
    increment = None  # increments are optional metadata for tracing
    del increment
    base = dict(
        project=project,
        generation=1,
        seq=1,
        as_of=as_of,
        open_set_version=1,
        goals=(goal,),
        requirements=(requirement,),
        specs=(spec,),
    )
    if name == "normal":
        option_keep = DecisionOption(
            option_id="OPT-KEEP",
            title="保留正文直编",
            summary="保留现有正文直编流程",
            cost="低",
            impact="不改变验收事实",
            deadline="2027-01-10",
            alternatives=["重写全文"],
            risk="无",
            customer_impact="流程保持不变",
        )
        option_rewrite = DecisionOption(
            option_id="OPT-REWRITE",
            title="重写全文",
            summary="重写交接正文",
            cost="高",
            impact="影响 2 项条款，需重新验证",
            deadline="2027-01-20",
            alternatives=["保留正文直编"],
            risk="中",
            customer_impact="交付可能延后",
        )
        decision = DecisionRecord(
            decision_id="D1",
            title="正文直编方案",
            question="是否保留正文直编？",
            status="informational",
            owner="user",
            owner_role="user",
            next_action="review",
            scope_id="SCOPE-1",
            scope_rev=1,
            options=(option_keep, option_rewrite),
            selected_option_id="OPT-KEEP",
            related_goal_ids=("G1",),
            related_capability_ids=("C1",),
            deadline="2027-01-10",
            note="保留正文直编，列依据与代价",
        )
        return ViewSource(
            **base,
            capabilities=(
                Capability(
                    capability_id="C1",
                    goal_id="G1",
                    title="换机交接",
                    customer_summary="换机交接",
                    increment_ids=("I1",),
                    requirement_ids=("R1",),
                    acceptance_ids=("A1",),
                    affected_decision_ids=("D1",),
                ),
            ),
            acceptances=(_acceptance(),),
            evidence=(_evidence(),),
            decisions=(decision,),
            traces=(),
        )
    if name == "missing_evidence":
        decision = DecisionRecord(
            decision_id="D1",
            title="依赖补证的决定",
            question="是否在证据补回前采用现有结论？",
            status="open",
            owner="user",
            owner_role="user",
            next_action="decide",
            scope_id="SCOPE-2",
            scope_rev=1,
            options=(
                DecisionOption(
                    option_id="OPT-WAIT",
                    title="等待补证",
                    summary="补回对象后再决定",
                    cost="低",
                    impact="暂缓交付",
                    deadline="2027-01-15",
                    alternatives=["先采用不合格证据"],
                ),
                DecisionOption(
                    option_id="OPT-ACCEPT",
                    title="先采用现有结论",
                    summary="不等补证",
                    cost="中",
                    impact="缺证放行风险",
                    deadline="2027-01-15",
                    alternatives=["等待补证"],
                ),
            ),
            related_goal_ids=("G1",),
            related_capability_ids=("C1",),
            note="暂缓依赖决定",
        )
        return ViewSource(
            **base,
            capabilities=(
                Capability(
                    capability_id="C1",
                    goal_id="G1",
                    title="换机交接",
                    customer_summary="换机交接",
                    requirement_ids=("R1",),
                    acceptance_ids=("A1",),
                    affected_decision_ids=("D1",),
                    supplement_owner="maintainer",
                ),
            ),
            acceptances=(
                _acceptance(
                    evidence_refs=("E2",),
                    evidence_digests=(("E2", "sha256:bbb"),),
                    outcome_alias="换机交接待验证",
                ),
            ),
            evidence=(
                _evidence(
                    "E2",
                    digest="sha256:bbb",
                    available=False,
                    verified=False,
                    verification_reason="MISSING",
                    summary="对象未取回",
                    redacted_summary="对象未取回，待验证",
                ),
            ),
            decisions=(decision,),
        )
    if name == "conflict":
        conflict = ConflictRecord(
            conflict_id="CF1",
            target_id="A1",
            capability_id="C1",
            goal_id="G1",
            author="author",
            summary="正文摘要不符，待核对",
            versions=("正文稿 A", "正文稿 B"),
            affected_decision_ids=("D1",),
            reverify_impact="两种版本影响 2 项验收，需重新验证",
            next_action="核两稿",
            evidence_ids=("E1",),
            customer_summary="内容摘要不一致，待核对",
        )
        decision = DecisionRecord(
            decision_id="D1",
            title="正文版本选择",
            question="采用哪一稿正文？",
            status="open",
            owner="user",
            owner_role="user",
            next_action="decide",
            scope_id="SCOPE-3",
            scope_rev=1,
            options=(
                DecisionOption(
                    option_id="OPT-A",
                    title="采用稿 A",
                    summary="以第一稿为准",
                    cost="低",
                    impact="需重验受影响结论 1 项",
                    deadline="2027-01-18",
                    alternatives=["采用稿 B"],
                ),
                DecisionOption(
                    option_id="OPT-B",
                    title="采用稿 B",
                    summary="以第二稿为准",
                    cost="中",
                    impact="需重验受影响结论 2 项",
                    deadline="2027-01-18",
                    alternatives=["采用稿 A"],
                ),
            ),
            related_goal_ids=("G1",),
            related_capability_ids=("C1",),
        )
        return ViewSource(
            **base,
            capabilities=(
                Capability(
                    capability_id="C1",
                    goal_id="G1",
                    title="换机交接",
                    customer_summary="换机交接",
                    requirement_ids=("R1",),
                    acceptance_ids=("A1",),
                    affected_decision_ids=("D1",),
                ),
            ),
            acceptances=(
                _acceptance(
                    evidence_refs=("E1",),
                    evidence_digests=(("E1", "sha256:expect"),),
                    outcome_alias="换机交接待核对",
                ),
            ),
            evidence=(_evidence("E1", digest="sha256:other"),),
            conflicts=(conflict,),
            decisions=(decision,),
        )
    if name == "superseded":
        old_task = TaskItem(
            project=project,
            task_id="T-OLD",
            title="旧交接实现",
            owner="worker-old",
            owner_role="worker",
            next_action="closed",
            result="superseded",
            stage="S2",
            open=False,
            requirement_ids=("R1",),
            capability_id="C1",
            goal_id="G1",
            closed_category="SUPERSEDED",
            close_reason="被后继任务替代，旧会话不再重开",
            successor="T-NEW",
            superseded_by="T-NEW",
        )
        new_task = TaskItem(
            project=project,
            task_id="T-NEW",
            title="新交接实现",
            owner="worker-new",
            owner_role="worker",
            next_action="execute",
            result="in_progress",
            stage="S2",
            open=True,
            requirement_ids=("R1",),
            capability_id="C1",
            goal_id="G1",
            customer_visible=True,
            customer_summary="交接能力持续交付",
        )
        closed_decision = DecisionRecord(
            decision_id="D-CLOSED",
            title="已关闭旧方案",
            question="旧方案是否继续？",
            status="hidden_closed",
            owner="user",
            owner_role="user",
            scope_id="SCOPE-OLD",
            scope_rev=1,
            options=(
                DecisionOption(
                    option_id="OPT-OLD",
                    title="已关闭旧方案选项",
                    summary="不再展示",
                    cost="无",
                    impact="无",
                ),
            ),
            closed=True,
            closed_reason="原责任已结束并关闭，编号 T-OLD",
        )
        current_decision = DecisionRecord(
            decision_id="D1",
            title="当前交接方案",
            question="采用哪一方案继续交接？",
            status="informational",
            owner="user",
            owner_role="user",
            next_action="review",
            scope_id="SCOPE-4",
            scope_rev=1,
            options=(
                DecisionOption(
                    option_id="OPT-NEW",
                    title="新交接方案",
                    summary="由后继任务继续",
                    cost="中",
                    impact="保留当前进展",
                    deadline="2027-01-25",
                    alternatives=["恢复旧方案"],
                ),
            ),
            selected_option_id="OPT-NEW",
            related_goal_ids=("G1",),
            related_capability_ids=("C1",),
            closed=False,
        )
        return ViewSource(
            **base,
            capabilities=(
                Capability(
                    capability_id="C1",
                    goal_id="G1",
                    title="换机交接",
                    customer_summary="换机交接",
                    requirement_ids=("R1",),
                    acceptance_ids=(),
                    affected_decision_ids=("D1",),
                ),
            ),
            tasks=(old_task, new_task),
            decisions=(closed_decision, current_decision),
            evidence=(_evidence(),),
        )
    # overdue
    overdue = OverdueRecord(
        overdue_id="O1",
        task_id="T1",
        capability_id="C1",
        goal_id="G1",
        title="换机交接试点",
        reason="deadline_expired",
        deadline="2026-12-24T09:00:00Z",
        decision_owner="manager",
        owner_role="manager",
        next_action="核在途、回收后重派",
        paused=True,
        impact="交付暂停，试点无法继续",
        affected_decision_ids=("D1",),
        customer_summary="交付已暂停，等待处理决定",
    )
    decision = DecisionRecord(
        decision_id="D1",
        title="到期后续办选择",
        question="继续等待还是安全接管？",
        status="open",
        owner="user",
        owner_role="user",
        next_action="decide",
        scope_id="SCOPE-5",
        scope_rev=1,
        options=(
            DecisionOption(
                option_id="OPT-WAIT",
                title="继续等待",
                summary="等待原责任人恢复",
                cost="低",
                impact="延后交付，风险由等待方承担",
                deadline="2027-01-20",
                alternatives=["安全接管"],
            ),
            DecisionOption(
                option_id="OPT-TAKEOVER",
                title="安全接管",
                summary="核在途后回收并重派",
                cost="高",
                impact="可能丢失未核实进度，需重新验证",
                deadline="2027-01-20",
                alternatives=["继续等待"],
            ),
        ),
        related_goal_ids=("G1",),
        related_capability_ids=("C1",),
        deadline="2027-01-20",
    )
    return ViewSource(
        **base,
        capabilities=(
            Capability(
                capability_id="C1",
                goal_id="G1",
                title="换机交接",
                customer_summary="换机交接",
                requirement_ids=("R1",),
                acceptance_ids=(),
                affected_decision_ids=("D1",),
            ),
        ),
        overdues=(overdue,),
        decisions=(decision,),
        evidence=(_evidence(),),
    )


def all_scenarios(*, project: str = "p1", as_of: str = _AS_OF) -> dict[str, ViewSource]:
    return {name: scenario_source(name, project=project, as_of=as_of) for name in SCENARIOS}


def trial_sample_markdown(project: str = "p1") -> str:
    """First-read trial sample for local operator and external customer audiences (N5/V).

    Human recall timing (60s, five items) stays in joint verification; this text is
    the shared content shown to both audiences with audience-specific redaction.
    """

    from .models import Viewer
    from .render import render_readable
    from .views import GoalView

    local = Viewer.local(project)
    customer = Viewer.customer(
        project,
        subject="customer-trial",
        isolation_basis="trial-isolation",
        privacy_basis="trial-privacy",
        compliance_basis="trial-compliance",
    )
    lines = [
        "# GoalView 试读样例（同一固定快照，本地操作者与外部客户分列）",
        "",
        "说明：五类场景来自 SPEC-R5-VIEW；真人首读计时与五项复述留联合验证，",
        "内部试读结果不得外推为对外准入。",
        "",
    ]
    for name in SCENARIOS:
        source = scenario_source(name, project=project)
        view = GoalView(project, source)
        lines.append(f"## 场景：{name} · 本地操作者")
        lines.append("")
        lines.append(render_readable(view.ReadViews(project, "local", viewer=local)))
        lines.append(f"## 场景：{name} · 外部客户（脱敏）")
        lines.append("")
        lines.append(render_readable(view.ReadViews(project, "customer", viewer=customer)))
        lines.append("---")
        lines.append("")
    return "\n".join(lines)

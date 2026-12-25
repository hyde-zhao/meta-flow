"""Shared fixtures/helpers for GoalView isolated tests (no production imports beyond goal_view)."""

from __future__ import annotations

from meta_flow.goal_view import (
    CAP_AUDIT,
    CAP_NOTIFY,
    CAP_PROJECT,
    CAP_READ,
    CAP_TECHNICAL,
    CUSTOMER_DEFAULT_CAPABILITIES,
    NotificationItem,
    RightRecord,
    TaskItem,
    Viewer,
    ViewSource,
    scenario_source,
)

SOURCE_REVS = {
    "requirements": "r1",
    "specs": "s1",
    "goals": "g1",
    "acceptances": "a1",
    "evidence": "e1",
    "responsibilities": "p1",
    "dependencies": "d1",
    "rights": "w1",
    "verification": "v1",
}


def local_viewer(
    project: str = "p1",
    *,
    subject: str = "operator",
    role: str = "worker",
    capabilities=None,
    internal_audit: bool = False,
) -> Viewer:
    return Viewer.local(
        project,
        subject=subject,
        role=role,
        capabilities=capabilities,
        internal_audit=internal_audit,
    )


def customer_viewer(project: str = "p1", *, subject: str = "customer-a", extra: tuple[str, ...] = ()) -> Viewer:
    caps = set(CUSTOMER_DEFAULT_CAPABILITIES) | set(extra)
    return Viewer.customer(
        project,
        subject=subject,
        isolation_basis="customer-isolation",
        privacy_basis="privacy-reviewed",
        compliance_basis="compliance-checked",
        capabilities=caps,
    )


def customer_generator(project: str = "p1") -> Viewer:
    caps = set(CUSTOMER_DEFAULT_CAPABILITIES) | {CAP_PROJECT}
    return Viewer.customer(
        project,
        subject="customer-generator",
        isolation_basis="customer-isolation",
        privacy_basis="privacy-reviewed",
        compliance_basis="compliance-checked",
        capabilities=caps,
    )


def auditor_viewer(project: str = "p1") -> Viewer:
    return Viewer.auditor(project)


def proof(option_id: str, **overrides):
    data = {
        "user_identity": "alice",
        "choice": option_id,
        "quote_or_selection": f"我选择 {option_id}",
        "basis": "比较代价与影响后决定",
        "credential_valid": True,
        "credential_ref": "cred-1",
        "at": "2026-12-24T10:05:00Z",
    }
    data.update(overrides)
    return data


def sample(name: str, project: str = "p1") -> ViewSource:
    return scenario_source(name, project=project)


def open_set_source(project: str = "p1") -> ViewSource:
    """Source with open tasks, one closed task, a token-bearing right and notifications."""

    open_task = TaskItem(
        project=project,
        task_id="T-OPEN-1",
        title="补测校验正文",
        owner="worker-a",
        owner_role="worker",
        next_action="execute",
        result="in_progress",
        capability_id="C1",
        goal_id="G1",
        requirement_ids=("R1",),
        scope_paths=("src/secret/module.py",),
        allowed_paths=("src/secret/module.py",),
        customer_visible=True,
        customer_summary="校验正文持续交付",
    )
    open_task_2 = TaskItem(
        project=project,
        task_id="T-OPEN-2",
        title="试点评估",
        owner="worker-b",
        owner_role="worker",
        next_action="execute",
        result="in_progress",
        capability_id="C1",
        goal_id="G1",
        requirement_ids=("R1",),
        scope_paths=("src/pilot.py",),
        allowed_paths=("src/pilot.py",),
        customer_visible=True,
        customer_summary="试点评估进行中",
    )
    closed_task = TaskItem(
        project=project,
        task_id="T-CLOSED-9",
        title="历史关闭任务旧编号",
        owner="worker-old",
        owner_role="worker",
        next_action="closed",
        result="accepted",
        capability_id="C1",
        goal_id="G1",
        open=False,
        closed_category="ACCEPTED",
        close_reason="敏感关闭原因：历史凭证已失效",
        evidence_refs=("E1",),
    )
    rights = (
        RightRecord(
            right_id="WR-1",
            task_id="T-OPEN-1",
            state="active",
            owner_role="worker",
            holder="worker-a",
            next_action="继续执行",
            token="secret-token-abc123",
        ),
        RightRecord(
            right_id="WR-CLOSED",
            task_id="T-CLOSED-9",
            state="released",
            owner_role="worker",
            holder="worker-old",
            next_action="无",
            token="secret-token-old",
        ),
    )
    notifications = (
        NotificationItem(
            event_id="EV-OPEN",
            project=project,
            kind="task_open",
            target_audience=("local", "customer"),
            task_id="T-OPEN-1",
            title="补测待办提醒",
            message="请处理补测校验正文",
            customer_message="校验正文待处理",
            owner_role="worker",
            impact="交付进度",
        ),
        NotificationItem(
            event_id="EV-CLOSED",
            project=project,
            kind="task_open",
            target_audience=("local", "customer"),
            task_id="T-CLOSED-9",
            title="已关闭任务提醒",
            message="旧任务 T-CLOSED-9 已关闭：敏感关闭原因：历史凭证已失效",
            customer_message="历史关闭任务旧编号 已关闭",
            owner_role="worker",
            impact="无",
            revoked=True,
        ),
    )
    base = scenario_source("normal", project=project)
    return ViewSource(
        project=project,
        generation=1,
        seq=3,
        as_of=base.as_of,
        open_set_version=2,
        goals=base.goals,
        capabilities=base.capabilities,
        increments=base.increments,
        requirements=base.requirements,
        acceptances=base.acceptances,
        evidence=base.evidence,
        specs=base.specs,
        tasks=(open_task, open_task_2, closed_task),
        decisions=base.decisions,
        conflicts=base.conflicts,
        overdues=base.overdues,
        dependencies=(),
        rights=rights,
        traces=(),
        notifications=notifications,
        sources=dict(base.sources),
    )


def forbidden_strings() -> tuple[str, ...]:
    return (
        "T-CLOSED-9",
        "敏感关闭原因",
        "secret-token",
        "src/secret/module.py",
    )


__all__ = [
    "CAP_AUDIT",
    "CAP_NOTIFY",
    "CAP_PROJECT",
    "CAP_READ",
    "CAP_TECHNICAL",
    "SOURCE_REVS",
    "auditor_viewer",
    "customer_generator",
    "customer_viewer",
    "forbidden_strings",
    "local_viewer",
    "open_set_source",
    "proof",
    "sample",
]

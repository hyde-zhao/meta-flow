"""Versioned task metadata edits and explicit user-confirmed interventions."""

from __future__ import annotations

import re
from copy import deepcopy

from .errors import TaskFlowError
from .models import stable_digest
from .paths import is_safe_relative_path, path_allowed

IMPACTS = {
    "release": "终止现有租约，当前执行者将失去写权，须重新领取",
    "recall": "撤回未关闭提交并中止下游复核，原执行者须重新领取、重提并重新复核",
    "takeover": "将待执行阶段转交当前 Maintainer，原责任人将不能领取",
    "reopen": "重开已验收任务，保留原验收记录，重新实施、复核及验收",
    "waive-review": "例外免除本次提交的复核要求，保留缺口，仍须单独验收",
}


RECOVERY = {
    "release": "核对在途操作及文件后重新领取，不复用原租约",
    "recall": "保留原提交与处理记录，重新领取、重提和复核",
    "takeover": "先核对原责任人及未完成工作，必要时另行移交",
    "reopen": "保留原验收记录，恢复后须重新验收",
    "waive-review": "验收前可撤回重提，独立复核结论须通过正式复核产生",
}


def _set_version(task, version, *, release=False):
    from ..task_links import valid_task_version

    if not valid_task_version(version):
        raise TaskFlowError("INPUT_GAP", "版本格式无效", rule="release_version")
    _require(not task.release_version and not task.target_version, "已有版本归属，不能重复绑定或覆盖")
    if release:
        task.release_version = version
    else:
        task.target_version = version


def configure(task, args):
    """Add explicit references. No grants are derived from the title or obligations."""
    version = getattr(args, "release_version", None)
    if version is not None and task.release_version != version:
        _set_version(task, version, release=True)
    target = getattr(args, "target_version", None)
    if target is not None and task.target_version != target:
        _set_version(task, target)
    if args.path_base:
        task.path_base = args.path_base
    if task.path_base not in ("workspace", "project", "auto"):
        raise TaskFlowError("INPUT_GAP", "路径基准无效", rule="path_base")
    if any(not re.fullmatch(r"REQ-[0-9]{4}", item) for item in args.requirement):
        raise TaskFlowError("INPUT_GAP", "需求编号无效", rule="requirement_id")
    task.requirements = tuple(dict.fromkeys((*task.requirements, *args.requirement)))
    for review, paths in [(False, args.read_path), (True, args.review_read_path)]:
        if not paths:
            continue
        stage = next((s for s in task.stages if (s.kind == "review") == review), None)
        if not stage or any(not is_safe_relative_path(p) or p == "." for p in paths):
            raise TaskFlowError("INPUT_GAP", "缺少对应阶段或输入路径非法", rule="stage_input")
        stage.read_paths = tuple(dict.fromkeys((*stage.read_paths, *paths)))


def _require(valid, reason):
    if not valid:
        raise TaskFlowError("CONFLICT", reason, rule="maintenance_state")


def handoff_record(flow, task, path, source_id, digest):
    """Bind a single untracked modification to its accepted, immutable baseline."""
    source = flow.task(task.project, source_id)
    sub = source.current_submission()
    _require(
        not source.open and source.result == "accepted" and source.close
        and source.close.category == "accepted" and not source.superseded_by
        and not source.review_waiver and sub and not sub.rejected_round
        and source.target_version and source.target_version == task.target_version
        and source.path_base == task.path_base == "workspace"
        and task.review_required and task.review_mode == "independent",
        "需要同版本、同工作区的正常验收来源和独立复核目标",
    )
    stage = task.stage_state()
    _require(
        stage and path in stage.allowed_paths and not path_allowed(path, stage.read_paths)
        and is_safe_relative_path(path) and not any(c in path for c in "*?["),
        "交接必须逐文件列入当前阶段写集且不与只读输入重叠",
    )
    files = [f for f in sub.files if f.path == path and f.workspace_path == path]
    _require(
        len(files) == 1 and not files[0].tracked and files[0].change == "added"
        and files[0].origin_round == task.current_round == 0
        and path in files[0].first_created_scope and files[0].digest == digest
        and re.fullmatch(r"sha256:[0-9a-f]{64}", digest),
        "首次创建范围或原件摘要不符",
    )
    for other in flow.tasks():
        if other.task_id in (task.task_id, source_id) or other.project != task.project:
            continue
        _require(not any(
            f.workspace_path == path or f.path == path
            for submission in other.submissions for f in submission.files
        ), "存在其他任务的文件记录，不能确定唯一来源")
        if other.open:
            _require(not any(
                e["kind"] == "task_configure"
                and e["detail"].get("handoff", {}).get("path") == path
                for e in flow.events(*other.key())
            ), "该文件已交接给其他开放任务")
    return dict(path=path, source=source_id, digest=digest, submission=sub.submission_id,
                source_rev=source.rev, stage=task.stage, round=task.current_round)


def _confirm(args, binding, task, lease):
    from ..roles import dialog_approved

    action = args.operation
    _require(args.reason.strip(), "需说明流程例外原因")
    _require(binding.role == "maintainer", "流程例外仅限 Maintainer")
    facts = dict(
        project=task.project,
        task_id=task.task_id,
        revision=task.rev,
        actor=binding.actor_id,
        session=binding.session_id,
        host=binding.host,
        operation=action,
        reason=args.reason,
        impact=IMPACTS[action],
        recovery=RECOVERY[action],
        stage=task.stage,
        owner=task.owner,
        lease=lease.lease_id if lease else None,
    )
    fingerprint = stable_digest([facts, task.to_dict(), lease.to_dict() if lease else None])
    if args.confirm != fingerprint or not dialog_approved(args.user_response):
        raise TaskFlowError(
            "DENIED",
            "AskUser：请确认是否允许本次流程例外。" + IMPACTS[action],
            target=task.task_id,
            rule="ask_user_required",
            alternative="向用户说明影响。仅在明确同意后带 --confirm 和 --user-response 重试",
            details={**facts, "confirm": fingerprint},
        )
    return dict(
        **facts, confirmation=fingerprint, source="dialog", user_response=args.user_response
    )


def _resume_implementation(task, submission, now, reason):
    stage = task.stage_state(submission.stage)
    _require(stage and stage.kind in ("implement", "design"), "缺少原实施阶段")
    submission.withdrawn = True
    submission.withdrawn_at = now
    submission.withdrawal_reason = reason
    task.owner, task.owner_role = submission.owner, submission.owner_role
    task.stage_id = task.stage = submission.stage
    task.result, task.result_basis, task.next_action = "in_progress", None, "execute"
    for s in task.stages:
        if s == stage or s.kind == "review":
            s.status = "ready" if s == stage else "planned"
            s.verdict = s.completed_at = s.started_at = None
            s.evidence = s.gate_evidence = ()
            s.round = task.current_round


def change(runtime, args):
    """Never impersonate an executor. The event and changed card share a store commit."""
    actor = runtime.binding
    flow = runtime.flow
    action = args.operation
    task = flow.task(runtime.project_id, args.task_id)
    key = task.key()
    if actor.role not in ("manager", "maintainer"):
        raise TaskFlowError("DENIED", "需管理权限", rule="role_required")
    if args.expected_rev != task.rev:
        raise TaskFlowError("STALE", "请重新读取任务及其提交和租约", rule="expected_revision")
    _require(
        not task.frozen and not task.in_flight and not task.pending_exception,
        "请先处理冻结、异常或在途责任",
    )
    _require(task.open == (action != "reopen"), "当前任务开闭状态不适用")
    now = runtime.now()
    if runtime.authority.lease_state(task.task_id)["status"] == "expired":
        raise TaskFlowError("UNCERTAIN", "过期租约未回收", rule="expired_lease_needs_reclaim",
                            alternative=f"核实旧执行后运行 mf r5 lease reclaim {task.task_id}")
    lease = runtime.lease_port.current_lease(key)
    sub = task.current_submission()
    stage = task.stage_state()
    before = task.to_dict()
    detail = {"operation": action, "actor_role": actor.role}
    if action == "release":
        _require(lease, "没有可收回的有效租约")
    else:
        _require(not lease, "存在有效租约，请先归还，不能修改在途授权")
    if action in {"configure", "takeover"}:
        _require(
            stage
            and stage.kind in ("implement", "design")
            and task.result == "in_progress"
            and not sub
            and stage.status == "ready",
            "只能修改待领取的实施阶段",
        )
    if action == "assign-version":
        _require(task.result in ("submitted", "in_progress") and args.reason.strip(),
                 "需开放待处理的任务及可核实的版本归属依据")
        _set_version(task, args.target_version)
        detail.update(target_version=task.target_version, reason=args.reason.strip(),
                      actor_session=actor.session_id)
    elif action == "configure":
        _require(not task.submissions, "已有提交历史，不能追改本轮输入")
        configure(task, args)
        directory = getattr(args, "drop_read_dir", None)
        if directory is not None:
            _require(
                directory in stage.read_paths and directory not in args.read_path
                and not any(c in p for p in stage.allowed_paths for c in "*?[")
                and any(p.startswith(directory + "/") for p in stage.allowed_paths),
                "只能移除覆盖明确产出的只读父目录",
            )
            stage.read_paths = tuple(p for p in stage.read_paths if p != directory)
            detail["removed_read_dir"] = directory
        handoff = getattr(args, "handoff_untracked", None)
        if handoff:
            _require(not any(e["detail"].get("handoff") for e in flow.events(*key)),
                     "已有交接登记，请先核对原回执")
            detail["handoff"] = handoff_record(flow, task, *handoff)
        _require(task.to_dict() != before or handoff, "未提供新关联或范围")
        detail.update(
            requirements=task.requirements, release_version=task.release_version,
            target_version=task.target_version,
            path_base=task.path_base,
            inputs={s.stage_id: s.read_paths for s in task.stages},
        )
    else:
        if action in {"recall", "waive-review", "reopen"}:
            _require(
                sub and not sub.withdrawn and sub.round == task.current_round, "缺少本轮有效提交"
            )
        detail.update(_confirm(args, actor, task, lease))
        if action == "takeover":
            task.owner = actor.actor_id
            stage.owner_role = stage.executor_role = task.owner_role = "maintainer"
        elif action == "release":
            runtime.lease_port.revoke(lease, reason="maintainer:" + detail["confirmation"])
            task.current_lease = None
        elif action == "waive-review":
            _require(
                not task.review_waiver
                and task.result == "submitted"
                and task.review_required
                and stage
                and stage.kind == "review"
                and not sub.review_claimed_by
                and not sub.review_claimed_session,
                "仅限未被认领的待复核提交",
            )
            detail["submission_id"] = sub.submission_id
            task.review_waiver = sub.submission_id
            task.owner = task.owner_role = "manager"
            task.next_action = "manager-accept"
            stage.status = "cancelled"
        elif action in {"recall", "reopen"}:
            detail["submission"] = deepcopy(sub.to_dict())
            if action == "reopen":
                _require(
                    task.result == "accepted"
                    and task.close
                    and not task.successor
                    and not task.responsibility_edges,
                    "仅支持无后继责任的已验收任务",
                )
                detail["prior_close"] = task.close.to_dict()
                task.current_round += 1
                task.round = task.current_round
                task.open, task.close = True, None
            else:
                _require(task.result == "submitted", "仅限待验收的提交")
            task.review_waiver = None
            _resume_implementation(task, sub, now, args.reason)
    task.rev += 1
    event = dict(
        kind="task_" + action,
        actor=actor.actor_id,
        at=now.isoformat(),
        revision_before=args.expected_rev,
        revision_after=task.rev,
        detail=detail,
    )
    with runtime.authority.registry.transaction() as db:
        runtime.authority.registry.require_fresh(db)
        _require(not db.execute("SELECT 1 FROM leases WHERE task_id=? AND status='active'",
                                (task.task_id,)).fetchone(), "租约已变化，请重新核对")
        flow._commit({key: task}, [(key, event)])
        flow._persist(actor=actor.actor_id, session=actor.session_id)
    return {"ok": True, "task": task.to_dict(), "receipt": event}

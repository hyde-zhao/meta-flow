"""R5 TaskFlow command group (``mf r5 task ...``).

Every handler resolves a read-only SessionStart trusted binding, enforces the
command role, opens the real production TaskFlow/Authority/StateStore runtime
and calls public service methods.  The CLI adds no task semantics, defaults or
state writes of its own.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import cli_r5
from .artifact_store import ArtifactError
from .authority.first_home import first_home
from .runtime_r5 import (
    EXECUTION_ROLES,
    R5Runtime,
    R5RuntimeError,
    ensure_roles,
    open_runtime,
    resolve_binding,
    resolve_paths,
    resolve_target_binding,
    runtime_session,
    to_jsonable,
)
from .task_flow import (
    Actor,
    ConfirmationProof,
    EvidenceRef,
    ExceptionItemSpec,
    ExceptionSpec,
    ItemDecision,
    ProposedWrite,
    ResultKind,
    ResumeDependency,
    StageState,
    SupersedeSpec,
    TaskState,
    TransferSpec,
    normalize_path,
    read_task_submit_records,
)
from .task_flow.production import execution_preflight

_MANAGER_RESULTS = frozenset(
    {
        "accept",
        "accepted",
        "final_reject",
        "final-reject",
        "final_rejected",
        "transfer",
        "transferred",
        "supersede",
        "superseded",
        "abnormal_request",
        "abnormal",
        "cancel",
        "cancelled",
        "canceled",
    }
)
HEARTBEAT_STATES = ("working", "waiting", "long_tool", "blocked", "error", "done")


def _add_task_common(parser: argparse.ArgumentParser) -> None:
    cli_r5.add_common_arguments(parser)


def _register_task(subparsers: Any) -> None:
    task_p = subparsers.add_parser("task", help="R5 TaskFlow 真实任务/租约/提交流程")
    task_sub = task_p.add_subparsers(dest="r5_task_action", required=True)

    create_p = task_sub.add_parser("create", help="创建并持久化任务（manager）")
    _add_task_common(create_p)
    create_p.add_argument("--task-id", required=True)
    create_p.add_argument("--title", required=True)
    create_p.add_argument("--stage", default="S1", help="当前实施阶段 ID")
    create_p.add_argument("--round", type=int, default=0)
    create_p.add_argument("--owner-role", default="worker")
    create_p.add_argument("--task-owner", help="任务卡初始 owner，默认使用获派角色")
    create_p.add_argument("--allowed-path", action="append", default=None)
    create_p.add_argument("--scope-path", action="append", default=None)
    create_p.add_argument("--verify-scope", action="append", default=None)
    create_p.add_argument("--verify-command", action="append", default=None)
    create_p.add_argument("--release-version", help="正式发布卡绑定版本")
    create_p.add_argument("--target-version", help="普通任务所属版本")
    create_p.add_argument("--path-base", choices=("workspace", "project", "auto"), default="auto")
    create_p.add_argument("--read-path", action="append", default=[])
    create_p.add_argument("--review-read-path", action="append", default=[])
    create_p.add_argument("--requirement", action="append", default=[])
    create_p.add_argument("--obligation", action="append", default=None)
    create_p.add_argument("--review-stage", default=None, help="附加 review 阶段 ID（如 S2）")
    create_p.add_argument("--review-mode", choices=["manager", "independent"], default=None)
    create_p.add_argument("--review-required", action="store_true")
    create_p.set_defaults(func=cli_r5.command(_task_create))

    from .task_flow.maintenance import IMPACTS
    for command, help_text in [("configure", "登记未领取任务的需求和只读输入"),
                               ("assign-version", "为未标版本的开放任务补登记归属，保留提交和评审"),
                               ("intervene", "Maintainer 流程例外，先返回 AskUser 确认信息")]:
        parser = task_sub.add_parser(command, help=help_text)
        _add_task_common(parser)
        parser.add_argument("task_id")
        parser.add_argument("--expected-rev", type=int, required=True)
        if command == "configure":
            parser.set_defaults(operation="configure")
            parser.add_argument("--drop-read-dir", help="移除实施阶段覆盖明确产出的只读父目录")
            parser.add_argument("--handoff-untracked", nargs=3, metavar=("PATH", "TASK", "DIGEST"),
                                help="登记同版本已验收任务的单文件修改交接，提交时重核")
            parser.add_argument("--release-version")
            parser.add_argument("--target-version")
            parser.add_argument("--path-base", choices=("workspace", "project"))
            for option in ("--read-path", "--review-read-path", "--requirement"):
                parser.add_argument(option, action="append", default=[])
        elif command == "assign-version":
            parser.set_defaults(operation="assign-version")
            parser.add_argument("--target-version", required=True)
            parser.add_argument("--reason", required=True)
        else:
            parser.add_argument("--operation", required=True, choices=tuple(IMPACTS))
            parser.add_argument("--reason", required=True)
            parser.add_argument("--confirm")
            parser.add_argument("--user-response")
        parser.set_defaults(func=cli_r5.command(_task_change))

    start_p = task_sub.add_parser("start", help="获派 Worker 或 Designer 领取当前阶段唯一租约")
    _add_task_common(start_p)
    start_p.add_argument("task_id")
    start_p.add_argument("--stage", default=None)
    start_p.add_argument("--round", type=int, default=None)
    start_p.add_argument("--expected-rev", type=int, default=None)
    start_p.add_argument("--ttl-seconds", type=float, default=None)
    start_p.add_argument("--request-id", default=None)
    start_p.set_defaults(func=cli_r5.command(_task_start))

    heartbeat_p = task_sub.add_parser("heartbeat", help="记录租约观察心跳（不续租）")
    _add_task_common(heartbeat_p)
    heartbeat_p.add_argument("task_id")
    heartbeat_p.add_argument("--state", choices=HEARTBEAT_STATES, default="working")
    heartbeat_p.add_argument("--step", default="")
    heartbeat_p.set_defaults(func=cli_r5.command(_task_heartbeat))

    submit_p = task_sub.add_parser("submit", help="以当前租约提交并原子收回执行权")
    _add_task_common(submit_p)
    submit_p.add_argument("task_id")
    submit_p.add_argument("--revision", type=int, default=None)
    submit_p.add_argument("--lease-id", default=None)
    submit_p.add_argument("--input", action="append", default=None)
    submit_p.add_argument("--evidence", action="append", default=None, help="已核验证据 ID")
    submit_p.add_argument("--file", action="append", default=None, help="提交文件 PATH[:added|modified|deleted]")
    submit_p.add_argument(
        "--round-registration",
        action="append",
        default=None,
        help="本轮登记文件 PATH 或 PATH=SCOPE1,SCOPE2（未跟踪文件必须登记或已有轮次事实）",
    )
    submit_p.add_argument(
        "--first-created-by-task",
        default=None,
        help="未跟踪文件首次创建任务（仅当无持久历史时显式登记；与历史冲突拒绝）",
    )
    submit_p.add_argument("--first-created-round", type=int, default=None)
    submit_p.add_argument("--first-created-scope", action="append", default=None)
    submit_p.add_argument("--owner-task", default=None, help="显式声明文件归属任务")
    submit_p.add_argument("--registered-round", type=int, default=None)
    submit_p.add_argument("--registered-scope", action="append", default=None)
    submit_p.add_argument("--ignored", action="store_true", help="标记 ignored 构建产物（拒绝进入提交）")
    submit_p.add_argument("--touched-by-other-task", action="store_true")
    submit_p.add_argument("--ambiguous-owner", action="append", default=None)
    submit_p.add_argument("--unchanged", action="store_true", help="显式声明内容未变")
    submit_p.add_argument("--previous-digest", default=None)
    submit_p.add_argument("--request-id", default=None)
    submit_p.set_defaults(func=cli_r5.command(_task_submit))

    withdraw_p = task_sub.add_parser("withdraw", help="撤回未处理提交并恢复可编辑租约")
    _add_task_common(withdraw_p)
    withdraw_p.add_argument("submission_id")
    withdraw_p.add_argument("--expected-rev", type=int, required=True)
    withdraw_p.add_argument("--reason", default="")
    withdraw_p.add_argument("--request-id", default=None)
    withdraw_p.set_defaults(func=cli_r5.command(_task_withdraw))

    resolve_p = task_sub.add_parser("resolve", help="评审/Manager 结果与关闭处置")
    _add_task_common(resolve_p)
    resolve_p.add_argument("task_id")
    resolve_p.add_argument("--result", required=True, help=(
        "Reviewer 以 PASS、PASS_WITH_RISK 或 NEEDS_REWORK 登记本轮意见，"
        "带 --stage、--revision 和 --basis。Manager 另用 rework 启动新轮次"
    ))
    resolve_p.add_argument("--revision", type=int, default=None)
    resolve_p.add_argument("--basis", default=None)
    resolve_p.add_argument("--remaining", action="append", default=None)
    resolve_p.add_argument("--verdict", default=None)
    resolve_p.add_argument("--stage", default=None, help="限定结果所属阶段（默认当前阶段）")
    resolve_p.add_argument("--round", type=int, default=None, help="限定结果所属轮次（默认当前轮次）")
    resolve_p.add_argument("--successor-task", default=None)
    resolve_p.add_argument("--successor-project", default=None)
    resolve_p.add_argument("--successor-rev", type=int, default=None, help="后继任务锁定修订（transfer/supersede 必需）")
    resolve_p.add_argument("--successor-scope", action="append", default=None, help="后继范围（可重复）")
    resolve_p.add_argument("--successor-remaining", action="append", default=None, help="转交后继承担的剩余义务")
    resolve_p.add_argument(
        "--new-session-id",
        default=None,
        help="rework 新轮次租约绑定的目标会话 ID（需存在真实 SessionStart 锚点）",
    )
    resolve_p.add_argument("--request-id", default=None)
    resolve_p.add_argument(
        "--formal-disposition",
        action="store_true",
        help="final_reject 的正式处置依据已具备（仍需 --basis）",
    )
    resolve_p.add_argument(
        "--clear-obligations",
        action="store_true",
        help="显式声明无遗留交付义务（accept/final_reject 用）",
    )
    resolve_p.add_argument(
        "--has-obligation",
        action="store_true",
        help="显式声明仍负交付义务（final_reject 将拒绝）",
    )
    resolve_p.add_argument("--risk-accepted-by", default=None, help="PASS_WITH_RISK 风险接受人")
    resolve_p.add_argument("--recipient", default=None, help="transfer 接收人")
    resolve_p.add_argument("--recipient-confirmed", action="store_true")
    resolve_p.add_argument("--recipient-authorized", action="store_true")
    resolve_p.add_argument("--recipient-confirmation", default=None, help="接收人明确接责的原话/依据")
    resolve_p.add_argument("--scope-complete", action="store_true", help="transfer 范围完整")
    resolve_p.add_argument("--confirmed-at", default=None, help="接收确认时间（ISO8601）")
    resolve_p.add_argument("--replacement-verified", action="store_true", help="supersede 替换已验证")
    resolve_p.add_argument("--verification-basis", default=None, help="supersede 替换验证依据")
    resolve_p.add_argument(
        "--manager-override",
        action="store_true",
        help="第 3 次返工升级后 Manager 显式开启新一轮（仅 rework，需 escalated 状态）",
    )
    resolve_p.add_argument("--new-requirement", action="append", default=None)
    resolve_p.add_argument("--exception-reason", default=None)
    resolve_p.add_argument("--exception-loss", default=None)
    resolve_p.add_argument("--exception-plan", default=None)
    resolve_p.add_argument("--exception-responsible", default=None)
    resolve_p.add_argument("--exception-evidence-version", default=None)
    resolve_p.add_argument("--exception-expires-minutes", type=float, default=120.0)
    resolve_p.add_argument("--exception-request-id", default=None)
    resolve_p.add_argument("--exception-item", action="append", default=None)
    resolve_p.add_argument("--exception-authorized-user", default=None)
    resolve_p.add_argument("--exception-right", action="append", default=None)
    resolve_p.add_argument("--exception-evidence-conflict", action="store_true")
    resolve_p.add_argument("--exception-invalid-recipient", action="store_true")
    resolve_p.add_argument("--exception-valid-execution-right", action="store_true")
    resolve_p.add_argument("--exception-unknown-history", action="store_true")
    resolve_p.add_argument(
        "--exception-no-abandon-unfinished",
        dest="exception_abandon_unfinished",
        action="store_false",
        default=True,
    )
    resolve_p.add_argument(
        "--exception-no-responsibility-destination",
        dest="exception_has_responsibility_destination",
        action="store_false",
        default=True,
    )
    resolve_p.set_defaults(func=cli_r5.command(_task_resolve))

    confirm_p = task_sub.add_parser("confirm-close", help="逐项用户确认异常关闭请求")
    _add_task_common(confirm_p)
    confirm_p.add_argument("request_id")
    confirm_p.add_argument("--decision", choices=["confirm", "reject", "pending"], default="confirm")
    confirm_p.add_argument("--user-identity", default="")
    confirm_p.add_argument("--quote", default="")
    confirm_p.add_argument("--basis", default="")
    confirm_p.add_argument("--item", action="append", default=None, help="ID=DECISION")
    confirm_p.add_argument("--credential-invalid", action="store_true")
    confirm_p.set_defaults(func=cli_r5.command(_task_confirm_close))

    resume_p = task_sub.add_parser("resume-open", help="按业务事实续办开放责任（不发租约）")
    _add_task_common(resume_p)
    resume_p.add_argument("--work-id", required=True)
    resume_p.add_argument("--revision", required=True)
    resume_p.add_argument("--state", default="pending")
    resume_p.add_argument("--assignee", default=None)
    resume_p.add_argument("--content", default="")
    resume_p.add_argument("--scope", action="append", default=None)
    resume_p.add_argument("--responsibility", default=None)
    resume_p.add_argument("--next-step", default=None)
    resume_p.add_argument("--mode", choices=["resume", "rebuild"], default="resume")
    resume_p.add_argument("--handoff-completed", action="store_true")
    resume_p.add_argument("--dependency", action="append", default=None)
    resume_p.add_argument("--closed-dependency", action="append", default=None)
    resume_p.set_defaults(func=cli_r5.command(_task_resume_open))

    show_p = task_sub.add_parser("show", help="读取持久任务状态与当前租约")
    _add_task_common(show_p)
    show_p.add_argument("task_id")
    show_p.set_defaults(func=cli_r5.command(_task_show))

    list_p = task_sub.add_parser("list", help="列出项目任务")
    _add_task_common(list_p)
    list_p.set_defaults(func=cli_r5.command(_task_list))

    events_p = task_sub.add_parser("events", help="读取任务事件流水")
    _add_task_common(events_p)
    events_p.add_argument("task_id")
    events_p.set_defaults(func=cli_r5.command(_task_events))

    records_p = task_sub.add_parser("records", help="读取持久提交回执（T023 发布读接口）")
    _add_task_common(records_p)
    records_p.add_argument("--task-id", default=None)
    records_p.set_defaults(func=cli_r5.command(_task_records))

    outcomes_p = task_sub.add_parser("outcomes", help="列出项目成果记录")
    _add_task_common(outcomes_p)
    outcomes_p.set_defaults(func=cli_r5.command(_task_outcomes))

    preflight_p = task_sub.add_parser("preflight", help="读取任务 Preflight 判定")
    _add_task_common(preflight_p)
    preflight_p.add_argument("task_id")
    preflight_p.add_argument("--stage", default=None)
    preflight_p.set_defaults(func=cli_r5.command(_task_preflight))


def _actor(runtime: R5Runtime) -> Actor:
    return Actor(
        project=runtime.project_id,
        subject=runtime.binding.actor_id,
        role=runtime.binding.role,
        session_id=runtime.binding.session_id,
        host=runtime.binding.host,
    )


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _evidence_refs(runtime: R5Runtime, evidence_ids: list[str] | None) -> tuple[EvidenceRef, ...]:
    refs: list[EvidenceRef] = []
    for raw_id in evidence_ids or ():
        evidence_id = str(raw_id).strip()
        if not evidence_id:
            raise R5RuntimeError(
                "INPUT_GAP",
                "--evidence 不能为空",
                target="evidence",
                rule="evidence_id_required",
                alternative="通过 mf r5 evidence stage/attach 生成证据 ID 后再提交",
            )
        try:
            state = runtime.artifact_store.evidence_state(
                evidence_id, actor=runtime.binding.actor_id
            )
            if not state.get("verified"):
                raise R5RuntimeError(
                    "MISSING",
                    f"证据 {evidence_id} 未通过本机核验",
                    target=evidence_id,
                    rule="evidence_verified_required",
                    alternative="补件或重新 Attach 核实后提交；缺证不得判通过",
                    details={"verificationReason": state.get("verificationReason")},
                )
            fetched = runtime.artifact_store.fetch(
                evidence_id,
                range="full",
                purpose="task-submit",
                actor=runtime.binding.actor_id,
            )
        except ArtifactError as exc:
            code = exc.code if exc.code in {"MISSING", "CONFLICT", "DENIED", "STALE", "INVALID_ARGUMENT"} else "UNCERTAIN"
            raise R5RuntimeError(
                code,
                f"证据 {evidence_id} 核验失败：{exc.message}",
                target=evidence_id,
                rule="evidence_verified_required",
                alternative="先用 mf r5 evidence stage/attach 写入并核实对象，再提交；缺证不判通过",
                details={"artifact_code": exc.code, "artifact_rule": exc.rule},
            ) from exc
        if not fetched.verified:
            raise R5RuntimeError(
                "CONFLICT",
                f"证据 {evidence_id} 本次复核未通过",
                target=evidence_id,
                rule="evidence_verified_required",
                alternative="补件或重新 Attach 核实后提交；缺证不得判通过",
            )
        metadata = fetched.metadata or {}
        size = metadata.get("size")
        refs.append(
            EvidenceRef(
                evidence_id=evidence_id,
                digest=str(metadata.get("digest") or ""),
                size=int(size) if isinstance(size, (int, float)) and not isinstance(size, bool) else None,
                media=str(metadata.get("media") or ""),
                verified=True,
                verified_at=_parse_iso(fetched.verified_at),
            )
        )
    return tuple(refs)


def _git_run(project_root: Path, args: list[str]) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "-C", str(project_root), *args],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None


def _git_is_worktree(project_root: Path) -> bool:
    proc = _git_run(project_root, ["rev-parse", "--is-inside-work-tree"])
    return bool(proc is not None and proc.returncode == 0 and proc.stdout.strip() == "true")


def _git_file_state(project_root: Path, rel_path: str, is_worktree: bool) -> tuple[bool, bool]:
    """Return real (tracked, ignored) status; non-git projects cannot prove tracking."""
    if not is_worktree:
        return False, False
    tracked_proc = _git_run(project_root, ["ls-files", "--error-unmatch", "--", rel_path])
    tracked = bool(tracked_proc is not None and tracked_proc.returncode == 0)
    ignored = False
    if not tracked:
        ignore_proc = _git_run(project_root, ["check-ignore", "-q", "--", rel_path])
        ignored = bool(ignore_proc is not None and ignore_proc.returncode == 0)
    return tracked, ignored


def _parse_registrations(
    specs: list[str] | None,
) -> tuple[dict[str, tuple[str, ...]], tuple[str, ...]]:
    registrations: dict[str, tuple[str, ...]] = {}
    ordered: list[str] = []
    for raw in specs or ():
        text = str(raw)
        scope: tuple[str, ...] = ()
        if "=" in text:
            left, right = text.split("=", 1)
            text = left
            scope = tuple(item.strip() for item in right.split(",") if item.strip())
        try:
            norm = normalize_path(text)
        except ValueError as exc:
            raise R5RuntimeError(
                "INPUT_GAP",
                f"--round-registration 路径不合法: {raw!r}",
                target=str(raw),
                rule="round_registration_format",
                alternative="使用相对项目路径：PATH 或 PATH=SCOPE1,SCOPE2",
            ) from exc
        registrations[norm] = scope
        if norm not in ordered:
            ordered.append(norm)
    return registrations, tuple(ordered)


def _untracked_history(runtime: R5Runtime, norm_path: str) -> dict[str, list[tuple[int, int, Any]]]:
    creators: dict[str, list[tuple[int, int, Any]]] = {}
    for task in runtime.flow.tasks():
        for submission in task.submissions:
            for item in submission.files:
                if item.path != norm_path or item.tracked:
                    continue
                if item.change not in ("added", "modified"):
                    continue
                creators.setdefault(task.task_id, []).append(
                    (submission.round, item.origin_round, item)
                )
    return creators


def _derive_untracked_metadata(
    creators: dict[str, list[tuple[int, int, Any]]],
    *,
    task_id: str,
    norm_path: str,
    registrations: dict[str, tuple[str, ...]],
    round_no: int,
) -> dict[str, Any]:
    current = creators.get(task_id, [])
    others = sorted(name for name in creators if name != task_id)
    metadata: dict[str, Any] = {
        "first_created_by_task": None,
        "first_created_round": None,
        "first_created_scope": (),
        "owner_task": None,
        "ambiguous_owners": (),
        "registered_round": None,
        "registered_scope": (),
    }
    if others:
        metadata["owner_task"] = others[0]
        metadata["first_created_by_task"] = others[0]
        earliest = min(creators[others[0]], key=lambda entry: (entry[1], entry[0]))
        metadata["first_created_round"] = earliest[1]
        metadata["first_created_scope"] = tuple(
            earliest[2].first_created_scope or earliest[2].scope
        )
        if len(others) > 1 or current:
            metadata["ambiguous_owners"] = tuple(
                sorted({*others, *([task_id] if current else [])})
            )
    elif current:
        metadata["first_created_by_task"] = task_id
        first_round = min(entry[1] for entry in current)
        first_files = [entry for entry in current if entry[1] == first_round]
        earliest = min(first_files, key=lambda entry: entry[0])
        metadata["first_created_round"] = first_round
        metadata["first_created_scope"] = tuple(
            earliest[2].first_created_scope or earliest[2].scope
        )
        latest = max(current, key=lambda entry: entry[0])
        metadata["registered_round"] = latest[0]
        metadata["registered_scope"] = tuple(latest[2].scope or ())
    if norm_path in registrations:
        metadata["registered_round"] = round_no
        reg_scope = registrations.get(norm_path) or ()
        if reg_scope:
            metadata["registered_scope"] = reg_scope
    return metadata


def _merge_explicit_metadata(
    metadata: dict[str, Any],
    args: argparse.Namespace,
    *,
    round_no: int,
) -> None:
    def conflict(field: str, provided: Any, derived: Any) -> None:
        raise R5RuntimeError(
            "CONFLICT",
            f"显式 {field} 与持久归属事实冲突：provided={provided!r}, derived={derived!r}",
            target=field,
            rule="ownership_conflict",
            alternative="以持久任务提交事实为准；移除冲突参数或核对首次创建任务/轮次/范围",
            details={"provided": provided, "derived": derived},
        )

    explicit_creator = getattr(args, "first_created_by_task", None)
    if explicit_creator:
        derived = metadata.get("first_created_by_task")
        if derived is not None and derived != explicit_creator:
            conflict("first_created_by_task", explicit_creator, derived)
        metadata["first_created_by_task"] = explicit_creator
    explicit_owner = getattr(args, "owner_task", None)
    if explicit_owner:
        derived = metadata.get("owner_task")
        if derived is not None and derived != explicit_owner:
            conflict("owner_task", explicit_owner, derived)
        metadata["owner_task"] = explicit_owner
    explicit_round = getattr(args, "first_created_round", None)
    if explicit_round is not None:
        derived = metadata.get("first_created_round")
        if derived is not None and derived != explicit_round:
            conflict("first_created_round", explicit_round, derived)
        metadata["first_created_round"] = explicit_round
    explicit_scope = tuple(getattr(args, "first_created_scope", None) or ())
    if explicit_scope:
        derived_scope = tuple(metadata.get("first_created_scope") or ())
        if derived_scope and derived_scope != explicit_scope:
            conflict("first_created_scope", list(explicit_scope), list(derived_scope))
        metadata["first_created_scope"] = explicit_scope
    registered_round = getattr(args, "registered_round", None)
    if registered_round is not None:
        if registered_round != round_no:
            raise R5RuntimeError(
                "INPUT_GAP",
                f"--registered-round 必须是当前轮次 {round_no}: {registered_round}",
                target="registered_round",
                rule="registered_round_current",
                alternative="本轮登记使用当前轮次或 --round-registration 登记路径",
            )
        derived = metadata.get("registered_round")
        if derived is None or derived <= round_no:
            metadata["registered_round"] = round_no
    explicit_reg_scope = tuple(getattr(args, "registered_scope", None) or ())
    if explicit_reg_scope:
        metadata["registered_scope"] = explicit_reg_scope


def _parse_files(
    runtime: R5Runtime,
    args: argparse.Namespace,
    task: TaskState,
) -> tuple[tuple[ProposedWrite, ...], tuple[str, ...]]:
    writes: list[ProposedWrite] = []
    project_root = runtime.paths.project_dir
    registrations, ordered_registrations = _parse_registrations(
        getattr(args, "round_registration", None)
    )
    round_no = task.current_round
    from .task_access import submission_location
    from .workspace import find_workspace_root
    workspace = find_workspace_root(project_root)

    for raw in getattr(args, "file", None) or ():
        text = str(raw)
        change = "modified"
        path_part = text
        if ":" in text:
            left, right = text.rsplit(":", 1)
            if right in {"added", "modified", "deleted"}:
                path_part = left
                change = right
        candidate = Path(path_part)
        if not path_part or candidate.is_absolute() or ".." in candidate.parts:
            raise R5RuntimeError(
                "INPUT_GAP",
                f"提交文件必须位于项目内的相对路径: {raw!r}",
                target=str(raw),
                rule="submit_file_relative",
                alternative="使用相对 --project-dir 的路径（不得为绝对路径或包含 ..）",
            )
        try:
            norm_path = normalize_path(candidate.as_posix())
        except ValueError as exc:
            raise R5RuntimeError(
                "INPUT_GAP",
                f"提交文件路径不合法: {raw!r}",
                target=str(raw),
                rule="submit_file_relative",
                alternative="使用规范的相对项目路径（不得为绝对路径或包含 ..）",
            ) from exc
        location = submission_location(project_root, task, norm_path, role=runtime.binding.role)
        resolved = location.repository / location.local
        digest: str | None = None
        if change != "deleted":
            if not resolved.is_file():
                raise R5RuntimeError(
                    "INPUT_GAP",
                    f"提交文件不存在: {path_part}",
                    target=str(path_part),
                    rule="submit_file_exists",
                    alternative="先在项目目录内生成真实文件，再提交其路径",
                )
            digest = "sha256:" + hashlib.sha256(resolved.read_bytes()).hexdigest()
        tracked, git_ignored = _git_file_state(location.repository, location.local, _git_is_worktree(location.repository))
        if tracked:
            metadata: dict[str, Any] = {
                "first_created_by_task": None,
                "first_created_round": None,
                "first_created_scope": (),
                "owner_task": None,
                "ambiguous_owners": (),
                "registered_round": None,
                "registered_scope": (),
            }
        else:
            metadata = _derive_untracked_metadata(
                _untracked_history(runtime, norm_path),
                task_id=task.task_id,
                norm_path=norm_path,
                registrations=registrations,
                round_no=round_no,
            )
        _merge_explicit_metadata(metadata, args, round_no=round_no)
        ambiguous = tuple(
            dict.fromkeys(
                [
                    *tuple(metadata.get("ambiguous_owners") or ()),
                    *tuple(getattr(args, "ambiguous_owner", None) or ()),
                ]
            )
        )
        previous_digest = getattr(args, "previous_digest", None)
        writes.append(
            ProposedWrite(
                path=norm_path,
                workspace_path=resolved.relative_to(workspace).as_posix() if workspace and resolved.is_relative_to(workspace) else None,
                change=change,
                tracked=tracked,
                digest=digest,
                previous_digest=previous_digest,
                first_created_by_task=metadata.get("first_created_by_task"),
                first_created_round=metadata.get("first_created_round"),
                first_created_scope=tuple(metadata.get("first_created_scope") or ()),
                registered_round=metadata.get("registered_round"),
                registered_scope=tuple(metadata.get("registered_scope") or ()),
                owner_task=metadata.get("owner_task"),
                ignored=bool(getattr(args, "ignored", False) or git_ignored),
                content_changed=not bool(getattr(args, "unchanged", False)),
                touched_by_other_task=bool(getattr(args, "touched_by_other_task", False)),
                ambiguous_owners=ambiguous,
            )
        )
    return tuple(writes), ordered_registrations


def _require_current_lease(runtime: R5Runtime, task_id: str):
    lease = runtime.lease_port.current_lease((runtime.project_id, task_id))
    if lease is not None:
        return lease
    now = runtime.now()
    for item in runtime.authority.active_leases():
        if item.project_id != runtime.project_id or item.task_id != task_id:
            continue
        expires = item.expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        if expires <= now:
            raise R5RuntimeError(
                "EXPIRED",
                f"租约 {item.lease_id} 已在写点时钟过期，拒绝旧写",
                target=item.lease_id,
                rule="lease_not_expired",
                alternative="隔离旧执行并核实副作用后重新领取；旧租约不可继续写入",
            )
    raise R5RuntimeError(
        "CONFLICT",
        "任务没有当前有效租约",
        target=task_id,
        rule="current_lease_required",
        alternative="在当前 worker 绑定会话中执行 mf r5 task start 领取租约；旧轮/旧会话不可复用",
    )


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------


def _prepare_card_home(runtime: R5Runtime) -> None:
    from .cli_state_r5 import _initialize_empty

    if runtime.authority.registration_status().state == "active":
        return
    with runtime.authority.registry.writer_lock(), runtime.state_store.transaction() as db:
        # A pending resume uses the existing first-import protocol.
        kinds = [row[0] for row in db.execute("SELECT entity_kind FROM events ORDER BY seq LIMIT 3")]
        if kinds == ["task_flow_meta", "task_flow_resume"]:
            return
        _initialize_empty(runtime)


def _task_change(args):
    from .task_flow.maintenance import change
    required = ("manager", "maintainer") if args.operation in ("configure", "assign-version") else ("maintainer",)
    with runtime_session(args, required_roles=required) as runtime:
        return change(runtime, args)


def _task_create(args: argparse.Namespace) -> dict[str, Any]:
    with runtime_session(args, required_roles=("manager", "maintainer")) as runtime:
        allowed = tuple(args.allowed_path or ())
        scope = tuple(args.scope_path or ()) or allowed
        verify_scope = tuple(args.verify_scope or ())
        verify_commands = tuple(args.verify_command or ())
        obligations = tuple(args.obligation or ())
        review_stage = args.review_stage or ("S2" if args.owner_role == "designer" else None)
        review_mode = args.review_mode or ("independent" if review_stage else "manager")
        if review_stage == args.stage or (args.owner_role == "designer" and review_mode != "independent"):
            raise R5RuntimeError("DENIED", "需独立复核阶段", rule="independent_review_stage")
        review_required = bool(review_stage) or bool(args.review_required)
        if review_required and review_mode == "independent" and not review_stage:
            raise R5RuntimeError(
                "INPUT_GAP",
                "独立评审模式需要声明 --review-stage",
                target=args.task_id,
                rule="review_stage_required",
                alternative="增加 --review-stage S2，或使用 --review-mode manager",
            )
        stages = [
            StageState(
                stage_id=args.stage,
                kind="implement",
                owner_role=args.owner_role,
                executor_role=args.owner_role,
                status="ready",
                round=args.round,
                allowed_paths=allowed,
                read_paths=tuple(args.read_path),
                verify_scope=verify_scope,
                verify_commands=verify_commands,
            )
        ]
        if review_stage:
            stages.append(
                StageState(
                    stage_id=review_stage,
                    kind="review",
                    owner_role="worker",
                    executor_role="worker",
                    status="planned",
                    round=args.round,
                    review_scope=allowed or scope,
                    read_paths=tuple(args.review_read_path),
                )
            )
        task = TaskState(
            project=runtime.project_id,
            task_id=args.task_id,
            title=args.title,
            open=True,
            rev=0,
            result=ResultKind.IN_PROGRESS.value,
            owner=args.task_owner or args.owner_role,
            owner_role=args.owner_role,
            stage=args.stage,
            round=args.round,
            current_round=args.round,
            stages=stages,
            allowed_paths=allowed,
            scope_paths=scope,
            verify_scope=verify_scope,
            verify_commands=verify_commands,
            review_required=review_required,
            review_mode=review_mode,
            obligations=obligations,
            path_base=args.path_base,
            requirements=tuple(args.requirement),
        )
        from .task_flow.maintenance import configure
        configure(task, args)
        _prepare_card_home(runtime)
        stored = runtime.flow.register(task)
        return {
            "ok": True,
            "project": runtime.project_id,
            "task": stored.to_dict(),
            "dbPath": str(runtime.paths.db_path),
        }


def _task_start(args: argparse.Namespace) -> dict[str, Any]:
    with runtime_session(args, required_roles=EXECUTION_ROLES) as runtime:
        task = runtime.flow.task(runtime.project_id, args.task_id)
        stage = args.stage or task.stage
        round_no = args.round if args.round is not None else task.current_round
        expected_rev = args.expected_rev if args.expected_rev is not None else task.rev
        if (runtime.authority.registration_status().state == "uninitialized"
                and (stage, round_no, expected_rev) == (task.stage, task.current_round, task.rev)):
            first_home(runtime, None, claim=task)
        lease = runtime.lease_port.acquire(
            (runtime.project_id, args.task_id),
            stage=stage,
            round=round_no,
            owner=runtime.binding.actor_id,
            owner_role=runtime.binding.role,
            scope_digest="",
            host=runtime.binding.host,
            session_id=runtime.binding.session_id,
            expected_rev=expected_rev,
            request_id=args.request_id,
            ttl_seconds=args.ttl_seconds,
        )
        return {
            "ok": True,
            "project": runtime.project_id,
            "taskId": args.task_id,
            "revision": task.rev,
            "lease": lease.to_dict(),
            "dbPath": str(runtime.paths.db_path),
        }


def _task_heartbeat(args: argparse.Namespace) -> dict[str, Any]:
    with runtime_session(args, required_roles=EXECUTION_ROLES) as runtime:
        task = runtime.flow.task(runtime.project_id, args.task_id)
        current = _require_current_lease(runtime, args.task_id)
        now = runtime.now()
        check = runtime.lease_port.validate_current(
            current,
            task_key=(runtime.project_id, args.task_id),
            stage=task.stage,
            round=task.current_round,
            now=now,
        )
        if not check.valid:
            raise R5RuntimeError(
                "DENIED",
                f"心跳前租约校验失败：{check.status} {check.reason}",
                target=current.lease_id,
                rule="lease_current_required",
                alternative="在当前绑定会话重新领取有效租约；旧心跳不续租、不授权",
                details={"status": check.status},
            )
        receipt = runtime.authority.heartbeat(
            runtime.binding,
            lease_id=current.lease_id,
            task_id=args.task_id,
            stage=current.stage,
            round=current.round,
            observed_at=now.isoformat(),
        )
        return {
            "ok": True,
            "project": runtime.project_id,
            "taskId": args.task_id,
            "leaseId": current.lease_id,
            "stage": current.stage,
            "round": current.round,
            "fence": current.fence,
            "status": receipt.status,
            "observationOnly": True,
            "renewed": False,
            "recordedAt": to_jsonable(receipt.recorded_at),
            "state": args.state,
            "step": args.step,
            "receipt": to_jsonable(receipt),
        }


def _task_submit(args: argparse.Namespace) -> dict[str, Any]:
    with runtime_session(args, required_roles=EXECUTION_ROLES) as runtime:
        task = runtime.flow.task(runtime.project_id, args.task_id)
        current = _require_current_lease(runtime, args.task_id)
        from .task_flow.production import owns_current_lease
        if not owns_current_lease(runtime.production, task, runtime.binding, runtime.now()):
            raise R5RuntimeError("DENIED", "提交前需核实当前有效会话租约", rule="current_lease_match")
        if args.lease_id and args.lease_id != current.lease_id:
            raise R5RuntimeError(
                "CONFLICT",
                "提交租约与当前登记租约不一致",
                target=args.lease_id,
                rule="current_lease_match",
                alternative=f"使用当前登记租约 {current.lease_id}，或在绑定会话重新领取",
                details={"currentLeaseId": current.lease_id},
            )
        revision = args.revision if args.revision is not None else task.rev
        evidence = _evidence_refs(runtime, args.evidence)
        files, registrations = _parse_files(runtime, args, task)
        receipt = runtime.flow.Submit(
            current,
            revision,
            tuple(args.input or ()),
            evidence,
            files=files,
            round_registrations=registrations,
            request_id=args.request_id,
            actor=_actor(runtime),
        )
        task_after = runtime.flow.task(runtime.project_id, args.task_id)
        return {
            "ok": True,
            "project": runtime.project_id,
            "receipt": receipt.to_dict(),
            "task": task_after.to_dict(),
        }


def _task_withdraw(args: argparse.Namespace) -> dict[str, Any]:
    with runtime_session(args, required_roles=EXECUTION_ROLES) as runtime:
        receipt = runtime.flow.Withdraw(
            args.submission_id,
            expected_rev=args.expected_rev,
            actor=_actor(runtime),
            request_id=args.request_id,
            reason=args.reason,
        )
        task_after = runtime.flow.task(runtime.project_id, receipt.task_id)
        return {
            "ok": True,
            "project": runtime.project_id,
            "receipt": receipt.to_dict(),
            "task": task_after.to_dict(),
        }


def _parse_exception_items(raw_items: list[str] | None) -> tuple[ExceptionItemSpec, ...]:
    items: list[ExceptionItemSpec] = []
    for raw in raw_items or ():
        parts = str(raw).split(":", 2)
        if not parts or not parts[0] or len(parts) < 2 or not parts[1]:
            raise R5RuntimeError(
                "INPUT_GAP",
                f"--exception-item 格式应为 ID:DESCRIPTION[:IMPACT]: {raw!r}",
                target=str(raw),
                rule="exception_item_format",
                alternative="使用 --exception-item i1:描述[:影响]",
            )
        items.append(
            ExceptionItemSpec(
                item_id=parts[0],
                description=parts[1],
                impact=parts[2] if len(parts) > 2 else "",
            )
        )
    return tuple(items)


def _normalize_resolve_result(value: str) -> str:
    text = (value or "").strip()
    upper = text.upper()
    lower = text.lower()
    if upper in ("PASS", "PASS_WITH_RISK"):
        return "review_pass"
    if lower in ("review_pass", "review-pass"):
        return "review_pass"
    if upper == "NEEDS_REWORK" or lower in ("review_rework", "review-rework"):
        return "review_rework"
    if lower in ("rework", "reject_pending_rework"):
        return "rework"
    if lower in ("accept", "accepted"):
        return "accept"
    if lower in ("final_reject", "final-reject", "final_rejected"):
        return "final_reject"
    if lower in ("transfer", "transferred"):
        return "transfer"
    if lower in ("supersede", "superseded"):
        return "supersede"
    if lower in ("abnormal_request", "abnormal"):
        return "abnormal_request"
    if lower in ("cancel", "cancelled", "canceled"):
        return "cancel"
    raise R5RuntimeError(
        "INPUT_GAP",
        f"不支持的 resolve 结果: {value!r}",
        target="result",
        rule="resolve_result_known",
        alternative=(
            "使用 accept/rework/final_reject/transfer/supersede/"
            "abnormal_request/cancel/review_pass/NEEDS_REWORK"
        ),
    )


def _resolve_option_mismatch(option: str, result_norm: str) -> R5RuntimeError:
    return R5RuntimeError(
        "INPUT_GAP",
        f"参数 {option} 不适用于 resolve 结果 {result_norm}",
        target=option,
        rule="resolve_option_result_mismatch",
        alternative="只传入与该结果匹配的参数；见 mf r5 task resolve --help",
        details={"option": option, "result": result_norm},
    )


def _rework_will_escalate(task: TaskState, args: argparse.Namespace) -> bool:
    if task.rework_count < 2:
        return False
    override = task.result == "escalated" and bool(
        getattr(args, "manager_override", False)
    )
    return not override


def _validate_resolve_args(
    args: argparse.Namespace,
    task: TaskState,
    binding: Any,
    result_norm: str,
) -> None:
    if result_norm == "review_rework":
        if args.revision is None or not args.stage:
            raise R5RuntimeError("INPUT_GAP", "需绑定当前评审阶段和修订号",
                                 rule="review_revision", alternative="核实 --stage 和 --revision")
        if args.verdict not in (None, "NEEDS_REWORK") or args.remaining or args.new_requirement:
            raise _resolve_option_mismatch("verdict/remaining/new-requirement", result_norm)
    if args.manager_override:
        if result_norm != "rework":
            raise _resolve_option_mismatch("--manager-override", result_norm)
        if binding.role not in ("manager", "maintainer"):
            raise R5RuntimeError(
                "DENIED",
                "仅 Manager 可在第 3 次返工升级后开启新一轮",
                target="manager_override",
                rule="manager_override_manager_only",
                alternative="由 Manager 会话执行 resolve rework --manager-override",
            )
        if task.result != "escalated":
            raise R5RuntimeError(
                "CONFLICT",
                "当前任务未处于第 3 次返工升级状态，--manager-override 不适用",
                target=task.task_id,
                rule="manager_override_requires_escalation",
                alternative="先按普通 rework 记录评审意见；仅 escalated 后由 Manager 显式开启新一轮",
                details={"result": task.result},
            )
    if args.formal_disposition and result_norm != "final_reject":
        raise _resolve_option_mismatch("--formal-disposition", result_norm)
    if args.has_obligation and result_norm != "final_reject":
        raise _resolve_option_mismatch("--has-obligation", result_norm)
    if args.clear_obligations and result_norm not in ("accept", "final_reject"):
        raise _resolve_option_mismatch("--clear-obligations", result_norm)
    transfer_only: list[tuple[bool, str]] = [
        (bool(args.recipient), "--recipient"),
        (bool(args.recipient_confirmed), "--recipient-confirmed"),
        (bool(args.recipient_authorized), "--recipient-authorized"),
        (bool(args.recipient_confirmation), "--recipient-confirmation"),
        (bool(args.scope_complete), "--scope-complete"),
        (bool(args.confirmed_at), "--confirmed-at"),
        (bool(args.successor_remaining), "--successor-remaining"),
    ]
    if result_norm != "transfer":
        for present, option in transfer_only:
            if present:
                raise _resolve_option_mismatch(option, result_norm)
    if args.successor_scope and result_norm not in ("transfer", "supersede"):
        raise _resolve_option_mismatch("--successor-scope", result_norm)
    if args.successor_rev is not None and result_norm not in ("transfer", "supersede"):
        raise _resolve_option_mismatch("--successor-rev", result_norm)
    if args.replacement_verified and result_norm != "supersede":
        raise _resolve_option_mismatch("--replacement-verified", result_norm)
    if args.verification_basis and result_norm != "supersede":
        raise _resolve_option_mismatch("--verification-basis", result_norm)
    if args.risk_accepted_by and result_norm != "review_pass":
        raise _resolve_option_mismatch("--risk-accepted-by", result_norm)
    if args.new_session_id and result_norm != "rework":
        raise _resolve_option_mismatch("--new-session-id", result_norm)

    if result_norm == "final_reject":
        if not args.formal_disposition:
            raise R5RuntimeError(
                "INPUT_GAP",
                "final_reject 需要 --formal-disposition 与 --basis 的正式处置依据",
                target=task.task_id,
                rule="formal_disposition_required",
                alternative=(
                    "提供 --formal-disposition --basis <依据>（如已核实重复）；"
                    "仍有交付义务时改用 rework/transfer 或 abnormal_request/cancel 流程"
                ),
            )
        if not (args.basis and str(args.basis).strip()):
            raise R5RuntimeError(
                "INPUT_GAP",
                "final_reject 需要非空 --basis 正式处置依据",
                target=task.task_id,
                rule="final_reject_basis_required",
                alternative="提供 --basis <正式处置依据>",
            )
        remaining = tuple(args.remaining or ())
        effective_remaining = (
            remaining
            if remaining
            else (() if args.clear_obligations else tuple(task.obligations))
        )
        if effective_remaining or args.has_obligation:
            raise R5RuntimeError(
                "CONFLICT",
                "final_reject 被拒绝：仍存在交付义务或已声明 has-obligation",
                target=task.task_id,
                rule="final_reject_no_obligation",
                alternative="改用 rework/transfer 或 abnormal_request/cancel；有遗留义务不得最终拒绝",
                details={
                    "remaining": list(effective_remaining),
                    "hasObligation": bool(args.has_obligation),
                    "clearObligations": bool(args.clear_obligations),
                },
            )
    elif result_norm == "transfer":
        checks = [
            (args.successor_task, "successor_required", "--successor-task"),
            (args.successor_rev is not None, "successor_rev_required", "--successor-rev"),
            (args.recipient, "recipient_required", "--recipient"),
            (args.recipient_confirmed, "recipient_confirmed", "--recipient-confirmed"),
            (args.recipient_authorized, "recipient_authorized", "--recipient-authorized"),
            (
                args.recipient_confirmation,
                "recipient_confirmation_basis",
                "--recipient-confirmation",
            ),
            (args.scope_complete, "transfer_scope_complete", "--scope-complete"),
        ]
        missing = [option for ok, _rule, option in checks if not ok]
        if missing:
            raise R5RuntimeError(
                "INPUT_GAP",
                "transfer 缺少必需的接收/范围参数: " + ", ".join(missing),
                target=task.task_id,
                rule="transfer_parameters_required",
                alternative=(
                    "提供 --successor-task --successor-rev --recipient --recipient-confirmed "
                    "--recipient-authorized --recipient-confirmation --scope-complete；"
                    "source 在接收未确认前保持开放"
                ),
                details={"missing": missing},
            )
    elif result_norm == "supersede":
        checks = [
            (args.successor_task, "successor_required", "--successor-task"),
            (args.successor_rev is not None, "successor_rev_required", "--successor-rev"),
            (args.replacement_verified, "replacement_unverified", "--replacement-verified"),
            (
                args.verification_basis and str(args.verification_basis).strip(),
                "verification_basis_required",
                "--verification-basis",
            ),
        ]
        missing = [option for ok, _rule, option in checks if not ok]
        if missing:
            raise R5RuntimeError(
                "INPUT_GAP",
                "supersede 缺少替换验证参数: " + ", ".join(missing),
                target=task.task_id,
                rule="supersede_parameters_required",
                alternative=(
                    "提供 --successor-task --successor-rev --replacement-verified "
                    "--verification-basis；未验证替换不得关闭源任务"
                ),
                details={"missing": missing},
            )
    elif result_norm == "rework":
        if task.result == "escalated" and not args.manager_override:
            raise R5RuntimeError(
                "CONFLICT",
                "第 3 次返工已升级 Manager；需显式决定下一处置",
                target=task.task_id,
                rule="escalation_manager_decision",
                alternative=(
                    "Manager 选择 transfer/abnormal_request/cancel，"
                    "或 rework --manager-override 显式开启新一轮"
                ),
            )
        if not (args.new_session_id and str(args.new_session_id).strip()):
            if not _rework_will_escalate(task, args):
                raise R5RuntimeError(
                    "INPUT_GAP",
                    "rework 需要 --new-session-id 为原执行者的新会话签发新轮次租约",
                    target="new_session_id",
                    rule="new_session_required",
                    alternative=(
                        "提供存在真实 SessionStart 锚点的原执行者的新会话 ID（--new-session-id）；"
                        "不接受自报角色，旧轮/旧会话不可复用"
                    ),
                )


def _task_resolve(args: argparse.Namespace) -> dict[str, Any]:
    result_norm = _normalize_resolve_result(args.result)
    required = (
        ("manager", "maintainer")
        if result_norm in _MANAGER_RESULTS or result_norm == "rework"
        else ("worker", "manager", "reviewer", "maintainer")
    )
    extra_bindings: tuple[Any, ...] = ()
    if result_norm == "rework":
        paths = resolve_paths(args.project_dir, store_root=getattr(args, "store_root", None))
        binding = resolve_binding(paths, owner=getattr(args, "owner", None))
        ensure_roles(binding, required, "resolve")
        with open_runtime(paths, binding) as probe:
            probe_task = probe.flow.task(probe.project_id, args.task_id)
            _validate_resolve_args(args, probe_task, binding, result_norm)
            if not _rework_will_escalate(probe_task, args):
                submission = probe_task.current_submission() or probe_task.latest_submission()
                if submission is None:
                    raise R5RuntimeError(
                        "CONFLICT",
                        "no active submission to reject",
                        target=probe_task.task_id,
                        rule="submission_exists",
                        alternative="worker must submit before review/acceptance",
                    )
                target_binding = resolve_target_binding(
                    paths,
                    prior_sessions=tuple(s.session_id for s in probe_task.submissions),
                    session_id=args.new_session_id or "",
                    actor_id=submission.owner,
                    role=submission.owner_role,
                    host=submission.host,
                )
                extra_bindings = (target_binding,)
    with runtime_session(args, required_roles=required, extra_bindings=extra_bindings) as runtime:
        task = runtime.flow.task(runtime.project_id, args.task_id)
        _validate_resolve_args(args, task, runtime.binding, result_norm)
        if result_norm in ("review_pass", "review_rework"):
            from .task_access import verify_review
            verify_review(runtime, task)
        revision = args.revision if args.revision is not None else task.rev
        confirmed_at = None
        if args.confirmed_at:
            confirmed_at = _parse_iso(args.confirmed_at)
            if confirmed_at is None:
                raise R5RuntimeError(
                    "INPUT_GAP",
                    f"--confirmed-at 不是合法 ISO8601 时间: {args.confirmed_at!r}",
                    target=args.confirmed_at,
                    rule="confirmed_at_format",
                    alternative="使用 ISO8601 时间（如 2026-12-25T00:00:00+00:00）",
                )
        exception_spec = None
        if args.exception_reason:
            exception_spec = ExceptionSpec(
                reason=args.exception_reason,
                loss=args.exception_loss or "",
                disposition_plan=args.exception_plan or "",
                responsible_person=args.exception_responsible or runtime.binding.actor_id,
                evidence_version=args.exception_evidence_version or "v1",
                expires_at=runtime.now()
                + timedelta(minutes=args.exception_expires_minutes),
                request_id=args.exception_request_id
                or f"req:{runtime.project_id}:{args.task_id}:{uuid.uuid4().hex[:8]}",
                items=_parse_exception_items(args.exception_item),
                rights=tuple(args.exception_right or ()),
                abandon_unfinished=bool(args.exception_abandon_unfinished),
                evidence_conflict=bool(args.exception_evidence_conflict),
                invalid_recipient=bool(args.exception_invalid_recipient),
                valid_execution_right=bool(args.exception_valid_execution_right),
                unknown_history=bool(args.exception_unknown_history),
                authorized_user=args.exception_authorized_user,
                has_responsibility_destination=bool(
                    args.exception_has_responsibility_destination
                ),
            )
        successor_key = None
        if args.successor_task:
            successor_key = (
                args.successor_project or runtime.project_id,
                args.successor_task,
            )
        transfer_spec = None
        if result_norm == "transfer":
            transfer_spec = TransferSpec(
                successor_project=args.successor_project,
                successor_task=args.successor_task or "",
                successor_rev=args.successor_rev,
                recipient=args.recipient or "",
                recipient_confirmed=bool(args.recipient_confirmed),
                recipient_authorized=bool(args.recipient_authorized),
                recipient_confirmation=args.recipient_confirmation or "",
                scope_complete=bool(args.scope_complete),
                confirmed_at=confirmed_at,
                successor_scope=tuple(args.successor_scope or ()),
                successor_remaining=tuple(args.successor_remaining or ()),
            )
        supersede_spec = None
        if result_norm == "supersede":
            supersede_spec = SupersedeSpec(
                successor_project=args.successor_project,
                successor_task=args.successor_task or "",
                replacement_verified=bool(args.replacement_verified),
                verification_basis=args.verification_basis or "",
                successor_rev=args.successor_rev,
                successor_scope=tuple(args.successor_scope or ()),
            )
        receipt = runtime.flow.Resolve(
            revision,
            args.result,
            args.basis,
            remaining=tuple(args.remaining or ()),
            successor_rev=args.successor_rev,
            task_key=(runtime.project_id, args.task_id),
            actor=_actor(runtime),
            request_id=args.request_id,
            stage=args.stage,
            round_no=args.round,
            successor_key=successor_key,
            transfer=transfer_spec,
            supersede=supersede_spec,
            exception=exception_spec,
            new_requirements=tuple(args.new_requirement or ()),
            formal_disposition=bool(args.formal_disposition),
            has_obligation=bool(args.has_obligation),
            risk_accepted_by=args.risk_accepted_by,
            verdict=args.verdict,
            recipient=args.recipient,
            recipient_confirmed=bool(args.recipient_confirmed),
            recipient_authorized=bool(args.recipient_authorized),
            recipient_confirmation=args.recipient_confirmation or "",
            scope_complete=bool(args.scope_complete),
            confirmed_at=confirmed_at,
            successor_scope=tuple(args.successor_scope or ()),
            replacement_verified=bool(args.replacement_verified),
            verification_basis=args.verification_basis or "",
            new_session_id=args.new_session_id,
            manager_override=bool(args.manager_override),
            clear_obligations=bool(args.clear_obligations),
        )
        task_after = runtime.flow.task(runtime.project_id, args.task_id)
        return {
            "ok": True,
            "project": runtime.project_id,
            "receipt": receipt.to_dict(),
            "task": task_after.to_dict(),
        }


def _task_confirm_close(args: argparse.Namespace) -> dict[str, Any]:
    with runtime_session(args, required_roles=("manager", "maintainer")) as runtime:
        now = runtime.now()
        credential_valid = not args.credential_invalid
        if args.decision == "pending":
            proof = None
        else:
            if not args.user_identity.strip():
                raise R5RuntimeError(
                    "INPUT_GAP",
                    "用户确认必须提供 --user-identity",
                    target="user_identity",
                    rule="user_identity_required",
                    alternative="记录用户身份、原话/选择与依据后重试",
                )
            items: list[ItemDecision] = []
            for raw in args.item or ():
                if "=" not in str(raw):
                    raise R5RuntimeError(
                        "INPUT_GAP",
                        f"--item 格式应为 ID=DECISION: {raw!r}",
                        target=str(raw),
                        rule="confirmation_item_format",
                        alternative="使用 --item i1=confirm_abandon",
                    )
                item_id, choice = str(raw).split("=", 1)
                if not item_id.strip() or not choice.strip():
                    raise R5RuntimeError(
                        "INPUT_GAP",
                        f"--item 缺少项 ID 或选择: {raw!r}",
                        target=str(raw),
                        rule="confirmation_item_format",
                        alternative="使用 --item i1=confirm_abandon",
                    )
                items.append(
                    ItemDecision(
                        item_id=item_id.strip(),
                        decision=choice.strip(),
                        user_identity=args.user_identity,
                        quote_or_selection=(
                            f"{args.quote}:{choice.strip()}" if args.quote else choice.strip()
                        ),
                        at=now,
                        basis=args.basis or args.quote,
                        credential_valid=credential_valid,
                    )
                )
            proof = ConfirmationProof(
                user_identity=args.user_identity,
                decision=args.decision,
                quote_or_selection=args.quote,
                at=now,
                basis=args.basis or args.quote,
                credential_valid=credential_valid,
                items=tuple(items),
            )
        receipt = runtime.flow.ConfirmClose(
            args.request_id,
            args.decision,
            proof,
            actor=_actor(runtime),
            project=runtime.project_id,
        )
        task_after = runtime.flow.task(runtime.project_id, receipt.task_id)
        return {
            "ok": True,
            "project": runtime.project_id,
            "receipt": receipt.to_dict(),
            "task": task_after.to_dict(),
        }


def _resume_dependencies(args: argparse.Namespace) -> tuple[ResumeDependency, ...]:
    deps: list[ResumeDependency] = []
    for raw in args.dependency or ():
        deps.append(ResumeDependency(ref=str(raw), kind="task", closed=False))
    for raw in args.closed_dependency or ():
        text = str(raw)
        if "=" not in text:
            raise R5RuntimeError(
                "INPUT_GAP",
                f"--closed-dependency 格式应为 REF=VERSION[:APPLICABILITY]: {raw!r}",
                target=str(raw),
                rule="closed_dependency_format",
                alternative="使用 --closed-dependency REF=VERSION[:proven|unproven|unknown]",
            )
        ref, rest = text.split("=", 1)
        if ":" in rest:
            version, applicability = rest.split(":", 1)
        else:
            version, applicability = rest, "proven"
        deps.append(
            ResumeDependency(
                ref=ref,
                kind="task",
                closed=True,
                outcome_version=version,
                applicability=applicability,
            )
        )
    return tuple(deps)


def _task_resume_open(args: argparse.Namespace) -> dict[str, Any]:
    with runtime_session(args) as runtime:
        receipt = runtime.flow.ResumeOpen(
            args.work_id,
            args.revision,
            _resume_dependencies(args),
            args.assignee,
            (),
            source_project=runtime.project_id,
            actor=_actor(runtime),
            state=args.state,
            content=args.content,
            scope=tuple(args.scope or ()),
            responsibility=args.responsibility,
            next_step=args.next_step,
            mode=args.mode,
            handoff_completed=args.handoff_completed,
        )
        return {
            "ok": True,
            "project": runtime.project_id,
            "receipt": receipt.to_dict(),
        }


def dispatch_prompt(card: dict[str, Any]) -> str:
    """Describe current responsibility without implying a lease or write grant."""
    task_id = card["task_id"]
    stage = next((s for s in card["stages"] if s["stage_id"] == card["stage"]), {})
    lines = [
        f'{task_id} {card["title"]}',
        f'阶段 {card["stage"]} · {stage.get("status", card["result"])} · '
        f'next_owner={card["owner_role"]} · {card["next_action"]}',
        *([f'任务归属版本 {card["target_version"]}'] if card.get("target_version") else []),
        *([f'发布版本 {card["release_version"]}'] if card.get("release_version") else []),
        f'范围 {json.dumps(stage.get("allowed_paths", []), ensure_ascii=False)}',
        f'只读输入 {json.dumps(stage.get("read_paths", []), ensure_ascii=False)}',
        f'路径基准 {card.get("path_base", "auto")} · 需求 {", ".join(card.get("requirements", []))}',
        f'验证命令 {json.dumps(stage.get("verify_commands", []), ensure_ascii=False)}',
        f'复核范围 {json.dumps(stage.get("review_scope", []), ensure_ascii=False)}',
        f'核对 mf r5 task show {task_id}',
    ]
    if card["open"] and not card["frozen"] and stage.get("kind") == "review":
        if stage.get("status") != "completed":
            lines.append(
                f"只读复核，无需领取实施租约或心跳。核对本轮提交后用 mf r5 task resolve {task_id} "
                f"--stage {card['stage']} --revision {card['rev']} --result <结论> --basis <依据>。"
                "结论可为 PASS、PASS_WITH_RISK 或 NEEDS_REWORK。交 Manager 续办。"
            )
        elif stage.get("verdict") == "NEEDS_REWORK":
            lines.append("Manager 核实返工意见后用 resolve --result rework 为原执行者的新会话办理返工。")
        else:
            lines.append("评审结束，由 Manager 核对结论和后续处置。")
    elif card["open"] and not card["frozen"]:
        lines.append(f"在对应角色的新会话运行 mf r5 task preflight {task_id}，"
                     "核对资格与租约后再操作。提交后停写，复核须不同 owner。")
    else:
        lines.append("任务已关闭或冻结，停止派发。")
    return "\n".join(lines)


def _task_show(args: argparse.Namespace) -> dict[str, Any]:
    with runtime_session(args) as runtime:
        task = runtime.flow.task(runtime.project_id, args.task_id)
        lease = runtime.lease_port.current_lease((runtime.project_id, args.task_id))
        return {
            "ok": True,
            "project": runtime.project_id,
            "task": task.to_dict(),
            "activeLease": lease.to_dict() if lease is not None else None,
            "leaseState": runtime.authority.lease_state(task.task_id),
            "dbPath": str(runtime.paths.db_path),
        }


def _task_list(args: argparse.Namespace) -> dict[str, Any]:
    with runtime_session(args) as runtime:
        tasks = [task.to_dict() for task in runtime.flow.tasks()]
        status = runtime.authority.registration_status()
        return {"ok": True, "project": runtime.project_id, "tasks": tasks,
                "activeLeaseIds": status.active_lease_ids, "expiredLeaseIds": status.expired_lease_ids}


def _task_events(args: argparse.Namespace) -> dict[str, Any]:
    with runtime_session(args) as runtime:
        events = runtime.flow.events(runtime.project_id, args.task_id)
        return {"ok": True, "project": runtime.project_id, "taskId": args.task_id, "events": events}


def _task_records(args: argparse.Namespace) -> dict[str, Any]:
    with runtime_session(args) as runtime:
        records = read_task_submit_records(
            runtime.state_store, runtime.project_id, task_id=args.task_id
        )
        return {
            "ok": True,
            "project": runtime.project_id,
            "dbPath": str(runtime.paths.db_path),
            "records": [record.to_dict() for record in records],
        }


def _task_outcomes(args: argparse.Namespace) -> dict[str, Any]:
    with runtime_session(args) as runtime:
        outcomes = [outcome.to_dict() for outcome in runtime.flow.list_outcomes(runtime.project_id)]
        return {"ok": True, "project": runtime.project_id, "outcomes": outcomes}


def _task_preflight(args: argparse.Namespace) -> dict[str, Any]:
    with runtime_session(args) as runtime:
        task = runtime.flow.task(runtime.project_id, args.task_id)
        stage = args.stage or task.stage
        result = runtime.flow.Preflight(
            (runtime.project_id, args.task_id),
            stage,
            actor=_actor(runtime),
        )
        recoverable = False
        if (runtime.authority.registration_status().state == "uninitialized"
                and runtime.binding.role == task.owner_role and stage == task.stage
                and result.actionable):
            first_home(runtime, None, inspect=True, claim=task)
            recoverable = True
        payload = execution_preflight(runtime.production, task, result, runtime.binding, runtime.now(),
                                      recoverable=recoverable)
        return {"ok": True, "project": runtime.project_id, "preflight": payload}


def register(subparsers: Any) -> None:
    _register_task(subparsers)


__all__ = ["HEARTBEAT_STATES", "register"]

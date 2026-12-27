"""R5 state, GoalView query and ArtifactStore command groups.

Commands call real services only: StateStore snapshot/init, GoalView read
methods built from StateStore + TaskFlow + ArtifactStore, and ArtifactStore
stage/attach/fetch/state.  No business rules or direct file writes live here.
"""

from __future__ import annotations

import argparse
import hashlib
import sqlite3
from pathlib import Path
from typing import Any

from . import cli_r5
from .artifact_store import load_project_config
from .authority.first_home import check_local_home, first_home
from .goal_view import GoalView, Viewer
from .runtime_r5 import (
    R5Runtime,
    R5RuntimeError,
    binding_payload,
    paths_payload,
    resolve_paths,
    runtime_session,
    to_jsonable,
    unsigned_session_request,
)

TASK_FLOW_KINDS = (
    "task_flow_meta",
    "task_flow_task",
    "task_flow_event",
    "task_flow_idempotency",
    "task_flow_submission_receipt",
    "task_flow_confirm_receipt",
    "task_flow_resume",
    "task_flow_outcome",
)


def _register_state(subparsers: Any) -> None:
    state_p = subparsers.add_parser("state", help="R5 项目主库 StateStore 状态命令")
    state_sub = state_p.add_subparsers(dest="r5_state_action", required=True)

    request = state_sub.add_parser("session-request", help="只读核对无名宿主会话，不授予身份")
    request.add_argument("--project-dir", default=".")
    request.add_argument("--json", action="store_true")
    request.set_defaults(func=cli_r5.command(_session_request))

    init_p = state_sub.add_parser("init", help="激活项目 Authority 写点（空业务初始化）")
    cli_r5.add_common_arguments(init_p)
    init_p.set_defaults(func=cli_r5.command(_state_init))

    inspect = state_sub.add_parser("inspect-first", help="只核对首次续办原库，不预留写点")
    cli_r5.add_common_arguments(inspect)
    inspect.set_defaults(func=cli_r5.command(_state_first), proof=None)
    prepare = state_sub.add_parser("prepare-first", help="Manager 核实本机首次续办库并准备激活")
    cli_r5.add_common_arguments(prepare)
    prepare.set_defaults(func=cli_r5.command(_state_first), proof=None)
    activate = state_sub.add_parser("activate-first", help="同一 Manager 会话确认首次写点")
    cli_r5.add_common_arguments(activate)
    activate.add_argument("--proof", required=True, help="本机 prepare-first 签发的短期凭据")
    activate.set_defaults(func=cli_r5.command(_state_first))

    info_p = state_sub.add_parser("info", help="显示项目私有路径、写点与 DB 路径交接")
    cli_r5.add_common_arguments(info_p)
    info_p.set_defaults(func=cli_r5.command(_state_info))

    snapshot_p = state_sub.add_parser("snapshot", help="读取 StateStore 一致快照")
    cli_r5.add_common_arguments(snapshot_p)
    snapshot_p.add_argument("--at", type=int, default=None, help="历史水位")
    snapshot_p.add_argument("--limit", type=int, default=None, help="分页上限")
    snapshot_p.add_argument("--cursor", default=None, help="分页游标")
    snapshot_p.set_defaults(func=cli_r5.command(_state_snapshot))


def _register_view(subparsers: Any) -> None:
    view_p = subparsers.add_parser("view", help="R5 GoalView 目标/待办/决策查询")
    view_sub = view_p.add_subparsers(dest="r5_view_action", required=True)

    show_p = view_sub.add_parser("show", help="读取完整视图（目标、待办、决策、差距）")
    cli_r5.add_common_arguments(show_p)
    _add_view_filter_args(show_p)
    show_p.set_defaults(func=cli_r5.command(_view_show))

    summary_p = view_sub.add_parser("summary", help="读取视图摘要")
    cli_r5.add_common_arguments(summary_p)
    _add_view_filter_args(summary_p, include_cursor=False)
    summary_p.set_defaults(func=cli_r5.command(_view_summary))

    search_p = view_sub.add_parser("search", help="按关键词搜索当前开放项")
    cli_r5.add_common_arguments(search_p)
    search_p.add_argument("query", help="非空搜索词")
    _add_view_filter_args(search_p, include_query=False)
    search_p.set_defaults(func=cli_r5.command(_view_search))

    handoff_p = view_sub.add_parser("handoff", help="读取交接视图")
    cli_r5.add_common_arguments(handoff_p)
    handoff_p.add_argument("--audience", default="local", help="受众（当前只开放 local）")
    handoff_p.set_defaults(func=cli_r5.command(_view_handoff))


def _add_view_filter_args(
    parser: argparse.ArgumentParser,
    *,
    include_query: bool = True,
    include_cursor: bool = True,
) -> None:
    parser.add_argument("--audience", default="local", help="受众（当前只开放 local）")
    if include_query:
        parser.add_argument("--query", default=None, help="关键词过滤")
    parser.add_argument("--kind", default=None, help="条目类型过滤")
    parser.add_argument("--status", default=None, help="状态过滤")
    parser.add_argument("--page", type=int, default=None, help="页码")
    parser.add_argument("--page-size", type=int, default=None, help="每页条数")
    if include_cursor:
        parser.add_argument("--cursor", default=None, help="分页游标")


def _register_evidence(subparsers: Any) -> None:
    ev_p = subparsers.add_parser("evidence", help="R5 ArtifactStore 证据读写命令")
    ev_sub = ev_p.add_subparsers(dest="r5_evidence_action", required=True)

    stage_p = ev_sub.add_parser("stage", help="按真实文件字节暂存证据对象")
    cli_r5.add_common_arguments(stage_p)
    stage_p.add_argument("file", help="项目目录内的证据文件路径（越界/外部符号链接拒绝）")
    stage_p.add_argument("--task-id", help="按当前领取的任务范围解析产出，使用任务卡相对路径")
    stage_p.add_argument("--candidate", required=True, help="候选/任务绑定标识")
    stage_p.add_argument("--media", required=True, help="媒体类型")
    stage_p.add_argument("--summary", default=None, help="证据摘要")
    stage_p.add_argument("--request-id", default=None, help="幂等请求号")
    stage_p.set_defaults(func=cli_r5.command(_evidence_stage))

    attach_p = ev_sub.add_parser("attach", help="关联暂存对象并核验摘要/长度")
    cli_r5.add_common_arguments(attach_p)
    attach_p.add_argument("upload_id", help="Stage 返回的 uploadId")
    attach_p.add_argument("--object-version", required=True, help="对象版本标识")
    attach_p.add_argument("--expected-rev", type=int, required=True, help="本地索引期望版本")
    attach_p.set_defaults(func=cli_r5.command(_evidence_attach))

    fetch_p = ev_sub.add_parser("fetch", help="读取证据元数据或原件（需用途）")
    cli_r5.add_common_arguments(fetch_p)
    fetch_p.add_argument("evidence_id", help="逻辑证据 ID 或 artifact://<project>/<id>")
    fetch_p.add_argument("--purpose", required=True, help="读取用途（服务强制要求）")
    fetch_p.add_argument("--range", dest="range_spec", default=None, help="full 或 START:END 半开区间")
    fetch_p.add_argument(
        "--output",
        default=None,
        help="写入私有项目根 exports 目录（相对路径按该目录解析；越界/符号链接拒绝）",
    )
    fetch_p.set_defaults(func=cli_r5.command(_evidence_fetch))

    state_p = ev_sub.add_parser("state", help="读取证据状态与核验结论")
    cli_r5.add_common_arguments(state_p)
    state_p.add_argument("evidence_id", help="逻辑证据 ID 或 artifact://<project>/<id>")
    state_p.set_defaults(func=cli_r5.command(_evidence_state))


# ---------------------------------------------------------------------------
# StateStore handlers
# ---------------------------------------------------------------------------


def _session_request(args: argparse.Namespace) -> dict[str, Any]:
    return {"ok": True, "request": unsigned_session_request(resolve_paths(args.project_dir))}


def _state_first(args: argparse.Namespace) -> dict[str, Any]:
    with runtime_session(args, required_roles=("manager",)) as runtime:
        try:
            return {"ok": True, **first_home(
                runtime, args.proof, inspect=args.r5_state_action == "inspect-first"
            )}
        except (sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, OSError, OverflowError) as exc:
            raise R5RuntimeError(
                "UNCERTAIN", "原库或登记不完整，停止激活", target=runtime.project_id,
                rule="verified_first_import", alternative="保留原库，核对来源与受保护登记后重试",
            ) from exc


def _state_init(args: argparse.Namespace) -> dict[str, Any]:
    with runtime_session(args, required_roles=("worker",)) as runtime:
        with runtime.authority.registry.writer_lock(), runtime.state_store.transaction():
            return _initialize_empty(runtime)


def _initialize_empty(runtime: R5Runtime) -> dict[str, Any]:
    runtime.authority.verify_freshness()
    status = runtime.authority.registration_status()
    if status.state == "active":
        return {
            "ok": True,
            "project": runtime.project_id,
            "initialized": False,
            "authority": to_jsonable(runtime.authority.registration_status()),
            "paths": paths_payload(runtime.paths),
        }
    if status.state != "uninitialized":
        raise R5RuntimeError(
            "DENIED",
            f"项目写点状态为 {status.state}，停止初始化",
            target=runtime.project_id,
            rule="home_initializable",
            alternative="按 Lease/MoveHome 恢复流程核实本机登记后再操作",
            details={"state": status.state},
        )
    snapshot = runtime.state_store.snapshot(
        runtime.project_id,
        actor=runtime.binding.actor_id,
        session=runtime.binding.session_id,
    )
    if snapshot.get("rows") or snapshot.get("seq"):
        raise R5RuntimeError(
            "CONFLICT",
            "现有业务数据不可按新项目初始化",
            target=runtime.project_id,
            rule="empty_business_required",
            alternative="首次续办由 Manager 核验 prepare-first，已有登记走交接或隔离",
            details={"rowCount": len(snapshot.get("rows") or [])},
        )
    check_local_home(runtime.paths, runtime.authority.registry, reserve=True)
    receipt = runtime.authority.initialize_new_project(runtime.binding, empty_business=True)
    return {
        "ok": True,
        "project": runtime.project_id,
        "initialized": True,
        "receipt": to_jsonable(receipt),
        "authority": to_jsonable(runtime.authority.registration_status()),
        "paths": paths_payload(runtime.paths),
    }


def _state_info(args: argparse.Namespace) -> dict[str, Any]:
    with runtime_session(args) as runtime:
        snapshot = runtime.state_store.snapshot(
            runtime.project_id,
            actor=runtime.binding.actor_id,
            session=runtime.binding.session_id,
        )
        status = runtime.authority.registration_status()
        config = load_project_config(runtime.paths.store_root, runtime.project_id)
        optional = cli_r5.optional_registration()
        return {
            "ok": True,
            "project": {"id": runtime.project_id, "kind": runtime.paths.project_kind},
            "session": {
                **binding_payload(runtime.binding),
                "identitySource": runtime.paths.identity_source,
            },
            "paths": paths_payload(runtime.paths, artifacts_dir=config.artifacts_dir),
            "authority": to_jsonable(status),
            "store": {
                "generation": snapshot["generation"],
                "seq": snapshot["seq"],
                "schema": snapshot["schema"],
                "rowCount": len(snapshot["rows"]),
            },
            "releaseReadSide": {
                "taskFlowDbPath": str(runtime.paths.db_path),
                "stateDir": str(runtime.paths.state_dir),
                "stateDbName": runtime.paths.db_path.name,
                "stateStoreAuthorizer": "meta_flow.task_flow.task_flow_store_authorizer",
                "readTaskSubmitRecords": "meta_flow.task_flow.read_task_submit_records",
                "recordMethod": "TaskFlow.task_submit_records",
                "taskFlowKinds": list(TASK_FLOW_KINDS),
            },
            "optionalModules": optional,
        }


def _state_snapshot(args: argparse.Namespace) -> dict[str, Any]:
    with runtime_session(args) as runtime:
        snapshot = runtime.state_store.snapshot(
            runtime.project_id,
            at=args.at,
            limit=args.limit,
            cursor=args.cursor,
            actor=runtime.binding.actor_id,
            session=runtime.binding.session_id,
        )
        return {
            "ok": True,
            "project": runtime.project_id,
            "dbPath": str(runtime.paths.db_path),
            "snapshot": snapshot,
        }


# ---------------------------------------------------------------------------
# GoalView handlers
# ---------------------------------------------------------------------------


def _build_goal_view(runtime: R5Runtime) -> GoalView:
    snapshot = runtime.state_store.snapshot(
        runtime.project_id,
        actor=runtime.binding.actor_id,
        session=runtime.binding.session_id,
    )
    view = GoalView(runtime.project_id)
    view.ApplyStateSnapshot(
        snapshot,
        sources={"state_store": f"g{snapshot['generation']}:s{snapshot['seq']}"},
    )
    view.ApplyTaskFlow(runtime.flow)
    evidence_ids: set[str] = set()
    for task in runtime.flow.tasks():
        evidence_ids.update(str(item) for item in task.evidence_refs)
    for outcome in runtime.flow.list_outcomes(runtime.project_id):
        evidence_ids.update(str(item) for item in outcome.evidence_refs)
    if evidence_ids:
        view.AddEvidenceFromArtifactStore(
            runtime.artifact_store,
            sorted(evidence_ids),
            actor=runtime.binding.actor_id,
            purpose="goal-view",
        )
    return view


def _viewer(runtime: R5Runtime, audience: str) -> Viewer:
    if audience != "local":
        raise R5RuntimeError(
            "DENIED",
            f"R5 CLI 当前只开放 local 视图（请求 audience={audience}）",
            target="audience",
            rule="audience_not_enabled",
            alternative=(
                "使用 --audience local；外部客户/内部审计视图需隔离、隐私、合规依据"
                "与授权主体后另行开放"
            ),
            details={"audience": audience, "enabled": ["local"]},
        )
    return Viewer.local(
        runtime.project_id,
        subject=runtime.binding.actor_id,
        role=runtime.binding.role,
        session_id=runtime.binding.session_id,
    )


def _filter_payload(args: argparse.Namespace) -> dict[str, Any] | None:
    payload: dict[str, Any] = {}
    for key in ("query", "kind", "status", "page", "page_size"):
        value = getattr(args, key, None)
        if value is not None:
            payload[key] = value
    return payload or None


def _view_show(args: argparse.Namespace) -> dict[str, Any]:
    with runtime_session(args) as runtime:
        viewer = _viewer(runtime, args.audience)
        view = _build_goal_view(runtime)
        envelope = view.ReadViews(
            runtime.project_id,
            args.audience,
            filter=_filter_payload(args),
            cursor=getattr(args, "cursor", None),
            viewer=viewer,
        )
        return {
            "ok": True,
            "project": runtime.project_id,
            "snapshot": view.current_snapshot().to_dict(),
            "view": envelope,
        }


def _view_summary(args: argparse.Namespace) -> dict[str, Any]:
    with runtime_session(args) as runtime:
        viewer = _viewer(runtime, args.audience)
        view = _build_goal_view(runtime)
        summary = view.ReadSummary(
            runtime.project_id,
            args.audience,
            filter=_filter_payload(args),
            viewer=viewer,
        )
        return {
            "ok": True,
            "project": runtime.project_id,
            "snapshot": view.current_snapshot().to_dict(),
            "summary": summary,
        }


def _view_search(args: argparse.Namespace) -> dict[str, Any]:
    with runtime_session(args) as runtime:
        viewer = _viewer(runtime, args.audience)
        view = _build_goal_view(runtime)
        result = view.Search(
            runtime.project_id,
            args.query,
            args.audience,
            filter=_filter_payload(args),
            cursor=getattr(args, "cursor", None),
            viewer=viewer,
        )
        return {
            "ok": True,
            "project": runtime.project_id,
            "snapshot": view.current_snapshot().to_dict(),
            "search": result,
        }


def _view_handoff(args: argparse.Namespace) -> dict[str, Any]:
    with runtime_session(args) as runtime:
        viewer = _viewer(runtime, args.audience)
        view = _build_goal_view(runtime)
        handoff = view.HandoffView(runtime.project_id, args.audience, viewer=viewer)
        return {
            "ok": True,
            "project": runtime.project_id,
            "snapshot": view.current_snapshot().to_dict(),
            "handoff": handoff,
        }


# ---------------------------------------------------------------------------
# ArtifactStore handlers
# ---------------------------------------------------------------------------


def _resolve_stage_input(runtime: R5Runtime, raw: str) -> Path:
    """Resolve a stage input strictly inside the project directory (no escapes)."""
    candidate = Path(raw).expanduser()
    if ".." in candidate.parts:
        raise R5RuntimeError(
            "DENIED",
            f"证据输入不得包含上级路径: {raw!r}",
            target=str(raw),
            rule="evidence_input_scope",
            alternative="使用 --project-dir 项目目录内的相对路径或绝对路径",
        )
    project_root = runtime.paths.project_dir
    source = candidate if candidate.is_absolute() else project_root / candidate
    resolved = source.resolve()
    if not resolved.is_relative_to(project_root):
        raise R5RuntimeError(
            "DENIED",
            f"证据输入越出项目目录: {raw!r}",
            target=str(raw),
            rule="evidence_input_scope",
            alternative=(
                "只允许读取 --project-dir 项目目录内的真实文件；"
                "指向范围外的路径或符号链接一律拒绝"
            ),
            details={"projectDir": str(project_root), "resolved": str(resolved)},
        )
    return resolved


def _resolve_fetch_output(runtime: R5Runtime, raw: str) -> tuple[Path, Path]:
    """Resolve an output file strictly inside the private project exports root."""
    exports_root = (runtime.paths.project_home / "exports").resolve()
    candidate = Path(raw).expanduser()
    if ".." in candidate.parts:
        raise R5RuntimeError(
            "DENIED",
            f"证据输出路径不得包含上级路径: {raw!r}",
            target=str(raw),
            rule="evidence_output_scope",
            alternative=f"写入私有项目根 exports 目录内（{exports_root}）",
        )
    target = candidate if candidate.is_absolute() else exports_root / candidate
    if target.is_symlink():
        raise R5RuntimeError(
            "DENIED",
            f"证据输出路径不得是符号链接: {raw!r}",
            target=str(raw),
            rule="evidence_output_scope",
            alternative=f"使用私有项目根 exports 目录内的普通文件路径（{exports_root}）",
        )
    resolved = target.resolve()
    if not resolved.is_relative_to(exports_root):
        raise R5RuntimeError(
            "DENIED",
            f"证据输出越出私有项目根 exports 目录: {raw!r}",
            target=str(raw),
            rule="evidence_output_scope",
            alternative=(
                f"只允许写入 {exports_root} 内；相对路径按该目录解析，"
                "越界或符号链接指向范围外一律拒绝"
            ),
            details={"exportsRoot": str(exports_root), "resolved": str(resolved)},
        )
    if resolved.exists() and resolved.is_dir():
        raise R5RuntimeError(
            "INPUT_GAP",
            f"证据输出路径是目录: {raw!r}",
            target=str(raw),
            rule="evidence_output_file",
            alternative="提供 exports 目录内的文件路径（含新文件名）",
        )
    return resolved, exports_root


def _evidence_stage(args: argparse.Namespace) -> dict[str, Any]:
    with runtime_session(args) as runtime:
        if getattr(args, "task_id", None):
            from .task_access import check_policy, submission_location
            from .task_flow.production import owns_current_lease

            task = runtime.flow.task(runtime.project_id, args.task_id)
            if not owns_current_lease(runtime.production, task, runtime.binding, runtime.now()):
                raise R5RuntimeError("DENIED", "需本会话有效租约", rule="evidence_task_lease")
            location = submission_location(runtime.paths.project_dir, task, args.file, role=runtime.binding.role)
            source = location.repository / location.local
            check_policy(runtime.paths.project_dir, runtime.binding.role, source, write=False)
        else:
            source = _resolve_stage_input(runtime, args.file)
        if not source.is_file():
            raise R5RuntimeError(
                "INPUT_GAP",
                f"证据文件不存在: {source}",
                target=str(source),
                rule="evidence_file_exists",
                alternative="提供项目目录内可读取的本机证据文件路径后重试",
            )
        data = source.read_bytes()
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        policy = {"summary": args.summary} if args.summary else None
        result = runtime.artifact_store.stage(
            runtime.project_id,
            args.candidate,
            digest,
            len(data),
            args.media,
            policy,
            data=data,
            request_id=args.request_id,
        )
        return {
            "ok": True,
            "project": runtime.project_id,
            "uploadId": result.upload_id,
            "digest": result.digest,
            "size": result.size,
            "indexRev": result.index_rev,
            "stage": result.to_dict(),
        }


def _evidence_attach(args: argparse.Namespace) -> dict[str, Any]:
    with runtime_session(args) as runtime:
        result = runtime.artifact_store.attach(
            args.upload_id,
            args.object_version,
            args.expected_rev,
            actor=runtime.binding.actor_id,
        )
        return {
            "ok": True,
            "project": runtime.project_id,
            "evidenceId": result.evidence_id,
            "status": result.status,
            "verified": result.status == "verified",
            "attach": result.to_dict(),
        }


def _parse_range(raw: str | None) -> Any:
    if raw is None:
        return None
    if raw == "full":
        return "full"
    if ":" in raw:
        left, right = raw.split(":", 1)
        try:
            return [int(left), int(right)]
        except ValueError as exc:
            raise R5RuntimeError(
                "INPUT_GAP",
                "--range 区间端点必须是整数",
                target=raw,
                rule="range_format",
                alternative="使用 --range full 或 --range START:END（半开区间）",
            ) from exc
    raise R5RuntimeError(
        "INPUT_GAP",
        f"--range 格式不合法: {raw}",
        target=raw,
        rule="range_format",
        alternative='使用 --range full 或 --range START:END（半开区间）',
    )


def _evidence_fetch(args: argparse.Namespace) -> dict[str, Any]:
    with runtime_session(args) as runtime:
        if args.output and args.range_spec is None:
            raise R5RuntimeError(
                "INPUT_GAP",
                "--output 需要同时指定 --range full 或 START:END",
                target=args.output,
                rule="output_requires_range",
                alternative="先请求原件范围（如 --range full），再按需 --output",
            )
        output_target: Path | None = None
        output_root: Path | None = None
        if args.output:
            output_target, output_root = _resolve_fetch_output(runtime, args.output)
        result = runtime.artifact_store.fetch(
            args.evidence_id,
            range=_parse_range(args.range_spec),
            purpose=args.purpose,
            actor=runtime.binding.actor_id,
        )
        payload: dict[str, Any] = {
            "ok": True,
            "project": runtime.project_id,
            "fetch": result.to_dict(),
        }
        if result.data is not None:
            payload["dataSha256"] = "sha256:" + hashlib.sha256(result.data).hexdigest()
            if output_target is not None and output_root is not None:
                output_target.parent.mkdir(parents=True, exist_ok=True)
                if output_target.is_symlink():
                    raise R5RuntimeError(
                        "DENIED",
                        "证据输出路径不得是符号链接",
                        target=str(output_target),
                        rule="evidence_output_scope",
                        alternative=f"使用 {output_root} 内普通文件路径",
                    )
                output_target.write_bytes(result.data)
                payload["writtenBytes"] = len(result.data)
                payload["outputPath"] = str(output_target)
                payload["outputRoot"] = str(output_root)
        return payload


def _evidence_state(args: argparse.Namespace) -> dict[str, Any]:
    with runtime_session(args) as runtime:
        state = runtime.artifact_store.evidence_state(
            args.evidence_id,
            actor=runtime.binding.actor_id,
        )
        return {"ok": True, "project": runtime.project_id, "state": state}


def register(subparsers: Any) -> None:
    _register_state(subparsers)
    _register_view(subparsers)
    _register_evidence(subparsers)


__all__ = ["register"]

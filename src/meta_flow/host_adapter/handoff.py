"""Handoff: project only latest open responsibilities into an immutable receipt."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from .common import (
    canonical_digest,
    normalize_host,
    normalize_project_kind,
    normalize_role,
    version_state,
)
from .models import (
    Denial,
    HandoffResult,
    ReceiptVerificationResult,
    ReferenceCheckResult,
)
from .rules import CURRENT_RULE_VERSION

_DOCS = "specs/SPEC-R5-HOST.md §接口与数据契约 Handoff; standards/SECURITY.md §5"

_SECRET_EXACT = frozenset(
    {
        "secret",
        "token",
        "password",
        "passwd",
        "credential",
        "credentials",
        "api_key",
        "apikey",
        "private_key",
        "cookie",
        "session_secret",
        "auth_token",
        "access_key",
        "bearer",
        "lease_token",
        "session_token",
        "client_secret",
    }
)
_SECRET_SUFFIXES = (
    "_token",
    "_secret",
    "_secret_key",
    "_password",
    "_private_key",
    "_api_key",
    "_credential",
    "_credentials",
    "_access_key",
    "_auth_key",
)
_SECRET_VALUE_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bghp_[A-Za-z0-9]{8,}"),
    re.compile(r"\bAKIA[0-9A-Z]{12,}"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._-]{8,}"),
)
_OPEN_STATUSES = frozenset({"open", "pending", "active", "ready"})
_CLOSED_STATUSES = frozenset(
    {"closed", "done", "verified", "accepted", "completed", "cancelled", "canceled", "rejected"}
)
_ACTIVE_RIGHT_STATUSES = frozenset({"active", "effective", "valid", "open", "claimable"})
_INACTIVE_RIGHT_STATUSES = frozenset(
    {"expired", "released", "closed", "superseded", "revoked", "stale", "invalid", "used"}
)
_DISCLOSED_NOT_REVERIFIED = "原件不可用，未重新验证"


def _deny(
    reason: str,
    message: str,
    *,
    role: str = "",
    host: str = "",
    project_id: str = "",
    project_kind: str = "",
    task: str = "",
    target: str = "Handoff",
    context: Mapping[str, Any] | None = None,
    recovery: str = "",
    next_owner: str = "manager",
    suggested_channel: str = "mf task show <id> --packet；按拒绝原因修正快照/开放责任/目标会话后重新 Handoff",
) -> HandoffResult:
    ctx = {
        "role": role,
        "host": host,
        "project": project_id,
        "project_kind": project_kind,
        "task": task,
        "target": target,
    }
    ctx.update(context or {})
    return HandoffResult(
        ok=False,
        status="deny",
        deny=Denial(
            reason=reason,
            message=message,
            suggested_channel=suggested_channel,
            docs=_DOCS,
            context=ctx,
            retryable=False,
            recovery=recovery or "只移交最新开放责任与有效权利状态；不得携带秘密、旧租约或跨项目输入。",
            next_owner=next_owner,
        ),
        next_owner=next_owner,
    )


def _find_secrets(value: Any, path: str = "$") -> list[str]:
    found: list[str] = []
    if isinstance(value, Mapping):
        for key, item in value.items():
            key_text = str(key).lower().replace("-", "_")
            current = f"{path}.{key}"
            if key_text in _SECRET_EXACT or key_text.endswith(_SECRET_SUFFIXES):
                found.append(current)
                continue
            found.extend(_find_secrets(item, current))
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        for index, item in enumerate(value):
            found.extend(_find_secrets(item, f"{path}[{index}]"))
    elif isinstance(value, str):
        if any(pattern.search(value) for pattern in _SECRET_VALUE_PATTERNS):
            found.append(path)
    return found


def _clamp_revision(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _normalize_revision_map(items: Any) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Return latest snapshot responsibility per id and closed ids."""

    latest: dict[str, dict[str, Any]] = {}
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        return latest, []
    for raw in items:
        if not isinstance(raw, Mapping):
            continue
        item_id = str(raw.get("id", "")).strip()
        if not item_id:
            continue
        candidate = dict(raw)
        existing = latest.get(item_id)
        if existing is None or _clamp_revision(candidate.get("revision")) >= _clamp_revision(existing.get("revision")):
            latest[item_id] = candidate
    closed_ids: list[str] = []
    for item_id, candidate in latest.items():
        status = str(candidate.get("status", "")).strip().lower()
        if candidate.get("closed") is True or status in _CLOSED_STATUSES:
            closed_ids.append(item_id)
    return latest, closed_ids


def _rights_identifiers(snapshot: Mapping[str, Any]) -> tuple[set[str], dict[str, str], bool]:
    ids: set[str] = set()
    states: dict[str, str] = {}
    reusable = False
    rights = snapshot.get("rights")
    if isinstance(rights, Sequence) and not isinstance(rights, (str, bytes)):
        for raw in rights:
            if not isinstance(raw, Mapping):
                continue
            status = str(raw.get("status", "")).strip().lower()
            task_id = str(raw.get("task_id") or raw.get("id") or "")
            if task_id:
                states[task_id] = status or "unknown"
            for key in ("lease_id", "right_id", "id"):
                if raw.get(key) is not None:
                    ids.add(str(raw[key]))
            if raw.get("reusable") is True or raw.get("transferable") is True:
                reusable = True
    return ids, states, reusable


def _normalize_events(items: Any) -> list[Mapping[str, Any]]:
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        return []
    return [item for item in items if isinstance(item, Mapping)]


def _normalize_receipts(items: Any) -> tuple[list[dict[str, Any]], list[str]]:
    result: list[dict[str, Any]] = []
    invalid: list[str] = []
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        return result, invalid
    for index, raw in enumerate(items, start=1):
        if not isinstance(raw, Mapping):
            invalid.append(f"receipts[{index}]")
            continue
        receipt_id = raw.get("receipt_id") or raw.get("id")
        if not receipt_id:
            invalid.append(f"receipts[{index}]:missing_id")
            continue
        if raw.get("immutable") is not True:
            invalid.append(f"receipts[{index}]:immutable_required")
            continue
        result.append(
            {
                "task_id": raw.get("task_id"),
                "receipt_id": str(receipt_id),
                "digest": raw.get("digest"),
                "status": str(raw.get("status", "executed")),
                "immutable": True,
            }
        )
    return result, invalid


def handoff(
    snapshot: Any,
    open_responsibilities: Any,
    checkpoint: Any,
    *,
    target: Any = None,
) -> HandoffResult:
    """Build a self-contained, verifiable handoff sheet and immutable receipt."""

    if not isinstance(snapshot, Mapping):
        return _deny("SNAPSHOT_INVALID", "缺少有效快照，无法构建可复核交接单。")
    snapshot_id = str(snapshot.get("snapshot_id") or "").strip()
    project_id = str(snapshot.get("project_id") or "").strip()
    if not snapshot_id:
        return _deny("SNAPSHOT_INVALID", "快照缺少 snapshot_id。", project_id=project_id)
    if not project_id:
        return _deny("PROJECT_ID_MISSING", "快照缺少项目 ID，无法阻止跨项目交接。", context={"snapshot_id": snapshot_id})
    project_kind = normalize_project_kind(snapshot.get("project_kind"))
    if project_kind is None:
        return _deny(
            "UNKNOWN_PROJECT_KIND",
            f"快照项目类型未知（{snapshot.get('project_kind')!r}）。",
            project_id=project_id,
        )
    snapshot_version = snapshot.get("rule_version")
    version_observed = version_state(snapshot_version, CURRENT_RULE_VERSION)
    if version_observed == "unknown":
        return _deny(
            "UNKNOWN_RULE_VERSION",
            f"快照规则版本不明（{snapshot_version!r}）。",
            project_id=project_id,
            project_kind=project_kind,
        )
    if version_observed in {"old", "newer"}:
        return _deny(
            "OLD_RULE_VERSION" if version_observed == "old" else "VERSION_MISMATCH",
            f"快照规则版本 {snapshot_version!r} 与当前 {CURRENT_RULE_VERSION!r} 不一致。",
            project_id=project_id,
            project_kind=project_kind,
            recovery="按有效资产升级/重建快照后重新交接；旧权与旧规则不得复用。",
        )

    if not isinstance(checkpoint, Mapping):
        return _deny("CHECKPOINT_INVALID", "缺少 checkpoint，无法复核交接来源。", project_id=project_id, project_kind=project_kind)
    checkpoint_session = str(checkpoint.get("session_id") or checkpoint.get("id") or "").strip()
    checkpoint_host = normalize_host(checkpoint.get("host"))
    checkpoint_role = normalize_role(checkpoint.get("role"))
    checkpoint_project = str(checkpoint.get("project_id") or "").strip()
    if not checkpoint_session:
        return _deny(
            "CHECKPOINT_INVALID",
            "checkpoint 缺少 session_id。",
            project_id=project_id,
            project_kind=project_kind,
        )
    if checkpoint_host is None or checkpoint_role is None:
        return _deny(
            "CHECKPOINT_INVALID",
            f"checkpoint 宿主或角色无效（host={checkpoint.get('host')!r}, role={checkpoint.get('role')!r}）。",
            role=str(checkpoint.get("role", "")),
            host=str(checkpoint.get("host", "")),
            project_id=project_id,
            project_kind=project_kind,
        )
    if not checkpoint_project or checkpoint_project != project_id:
        return _deny(
            "CROSS_PROJECT",
            f"checkpoint 项目 {checkpoint_project!r} 与快照项目 {project_id!r} 不一致；拒绝跨项目交接。",
            role=checkpoint_role,
            host=checkpoint_host,
            project_id=project_id,
            project_kind=project_kind,
            context={"checkpoint_project": checkpoint_project},
            recovery="在对应项目内分别交接；项目 B 不得借用项目 A 的归档或输入。",
        )
    checkpoint_status = str(checkpoint.get("status", "")).strip().lower()
    if (
        checkpoint.get("active") is False
        or checkpoint.get("closed") is True
        or checkpoint_status in _CLOSED_STATUSES | {"expired"}
    ):
        return _deny(
            "OLD_SESSION",
            f"会话 {checkpoint_session} 已结束/过期，旧会话不得重启或重复提交。",
            role=checkpoint_role,
            host=checkpoint_host,
            project_id=project_id,
            project_kind=project_kind,
            context={"session_id": checkpoint_session, "status": checkpoint_status or "inactive"},
            recovery="由用户在目标端启动新会话并重新核绑定与唯一执行权。",
        )
    if checkpoint.get("borrow_upstream_role") or checkpoint.get("role_borrow"):
        return _deny(
            "UPSTREAM_ROLE_BORROW",
            "交接 checkpoint 试图借用上游角色执行权。",
            role=checkpoint_role,
            host=checkpoint_host,
            project_id=project_id,
            project_kind=project_kind,
            context={"session_id": checkpoint_session},
            recovery="请求派发与实际执行分记；按当前责任角色重新派发并由对应角色执行。",
        )
    if checkpoint.get("history_required") or snapshot.get("history_required"):
        return _deny(
            "HISTORY_DEPENDENCY",
            "交接输入声明依赖历史过程库/原件；零历史目标无法据此启动。",
            role=checkpoint_role,
            host=checkpoint_host,
            project_id=project_id,
            project_kind=project_kind,
            recovery="从有效快照按开放集合投影，移除历史依赖；缺旧日志可跳过，缺必要原件标未重验。",
        )
    if snapshot.get("reuse_lease") or checkpoint.get("transfer_lease") or checkpoint.get("lease_transfer"):
        return _deny(
            "REUSED_LEASE",
            "交接试图移交或复用旧租约/会话执行权；租约不可跨机器复用。",
            role=checkpoint_role,
            host=checkpoint_host,
            project_id=project_id,
            project_kind=project_kind,
            recovery="只传有效权利状态；目标端重新核绑定与唯一执行权后自行领取。",
        )
    if not isinstance(open_responsibilities, Sequence) or isinstance(open_responsibilities, (str, bytes)):
        return _deny(
            "UNKNOWN_FORM",
            "open_responsibilities 必须是开放责任记录列表。",
            role=checkpoint_role,
            host=checkpoint_host,
            project_id=project_id,
            project_kind=project_kind,
        )

    secrets_found = _find_secrets(snapshot, "$.snapshot")
    secrets_found.extend(_find_secrets(open_responsibilities, "$.open_responsibilities"))
    secrets_found.extend(_find_secrets(checkpoint, "$.checkpoint"))
    if target is not None:
        secrets_found.extend(_find_secrets(target, "$.target"))
    if secrets_found:
        return _deny(
            "SECRET_IN_HANDOFF",
            f"交接输入含会话秘密、令牌或凭据字段（{len(secrets_found)} 处，未回显内容）；拒绝交接。",
            role=checkpoint_role,
            host=checkpoint_host,
            project_id=project_id,
            project_kind=project_kind,
            context={"field_paths": secrets_found[:20], "count": len(secrets_found)},
            recovery="移除会话秘密/凭据后再投影；交接只传开放责任与不可复用权利状态。",
        )

    right_ids, right_states, reusable_rights = _rights_identifiers(snapshot)
    if reusable_rights:
        return _deny(
            "REUSABLE_RIGHT_TRANSFER",
            "快照声明可复用/可转移权利；交接拒绝携带可复用权利。",
            role=checkpoint_role,
            host=checkpoint_host,
            project_id=project_id,
            project_kind=project_kind,
            recovery="只保留权利状态；目标端重新领取。",
        )
    checkpoint_lease = checkpoint.get("lease")
    checkpoint_lease_ids: set[str] = set()
    if isinstance(checkpoint_lease, Mapping):
        for key in ("lease_id", "id", "token"):
            if checkpoint_lease.get(key) is not None:
                checkpoint_lease_ids.add(str(checkpoint_lease[key]))
        status = str(checkpoint_lease.get("status", "")).strip().lower()
        if checkpoint.get("transfer_lease") or status in _INACTIVE_RIGHT_STATUSES:
            return _deny(
                "OLD_RIGHT_REUSE" if status in _INACTIVE_RIGHT_STATUSES else "REUSED_LEASE",
                "交接输入包含旧租约/失效权利；不得复用或移交。",
                role=checkpoint_role,
                host=checkpoint_host,
                project_id=project_id,
                project_kind=project_kind,
                recovery="以目标端新会话重新申请执行权，旧租约与旧会话不复活。",
            )

    snapshot_latest, snapshot_closed = _normalize_revision_map(snapshot.get("responsibilities"))
    raw_closed = snapshot.get("closed_responsibilities")
    if isinstance(raw_closed, Sequence) and not isinstance(raw_closed, (str, bytes)):
        for raw in raw_closed:
            if isinstance(raw, Mapping) and raw.get("id") and str(raw["id"]) not in snapshot_closed:
                snapshot_closed.append(str(raw["id"]))
            elif isinstance(raw, str) and raw not in snapshot_closed:
                snapshot_closed.append(raw)

    effective: dict[str, dict[str, Any]] = {}
    dropped: list[dict[str, Any]] = []
    paused_operations: list[str] = []
    gaps: list[dict[str, Any]] = []

    for response in [*_normalize_events(open_responsibilities)]:
        item_id = str(response.get("id") or "").strip()
        if not item_id:
            return _deny(
                "INVALID_RESPONSIBILITY",
                "开放责任缺少 id。",
                role=checkpoint_role,
                host=checkpoint_host,
                project_id=project_id,
                project_kind=project_kind,
            )
        item = dict(response)
        status = str(item.get("status", "open")).strip().lower()
        if item.get("closed") is True or status in _CLOSED_STATUSES:
            return _deny(
                "CLOSED_RESPONSIBILITY",
                f"开放责任 {item_id} 实际为已关闭/已结状态（{status or 'closed'}），不得夹带进交接。",
                role=checkpoint_role,
                host=checkpoint_host,
                project_id=project_id,
                project_kind=project_kind,
                task=item_id,
                context={"status": status},
                recovery="只移交仍开放的责任；已关闭责任留在原任务记录，不重复提交。",
            )
        if item_id in snapshot_closed:
            return _deny(
                "CLOSED_RESPONSIBILITY",
                f"快照记录责任 {item_id} 已关闭，但交接仍将其列为开放责任。",
                role=checkpoint_role,
                host=checkpoint_host,
                project_id=project_id,
                project_kind=project_kind,
                task=item_id,
                recovery="按快照最新状态移除已关闭责任；异常关闭须逐项取用户确认。",
            )
        item_project = item.get("project_id", project_id)
        if item_project != project_id:
            return _deny(
                "CROSS_PROJECT",
                f"开放责任 {item_id} 归属项目 {item_project!r}，与交接项目 {project_id!r} 不一致。",
                role=checkpoint_role,
                host=checkpoint_host,
                project_id=project_id,
                project_kind=project_kind,
                task=item_id,
                context={"item_project": item_project},
                recovery="跨项目责任分别由对应项目处理；禁止借用其他项目输入或证据。",
            )
        if item.get("borrow_upstream_role") or item.get("borrow_role") or item.get("role_borrow"):
            return _deny(
                "UPSTREAM_ROLE_BORROW",
                f"开放责任 {item_id} 拒绝借用上游角色执行权。",
                role=checkpoint_role,
                host=checkpoint_host,
                project_id=project_id,
                project_kind=project_kind,
                task=item_id,
                recovery="请求派发与实际执行分记；借角色须回到职责链，不绕过独立评审/授权。",
            )
        if item.get("role") not in (None, "") and normalize_role(item.get("role")) is None and str(item.get("role")) != "reviewer":
            return _deny(
                "UNKNOWN_ROLE",
                f"开放责任 {item_id} 的角色 {item.get('role')!r} 未知。",
                role=checkpoint_role,
                host=checkpoint_host,
                project_id=project_id,
                project_kind=project_kind,
                task=item_id,
            )
        if item.get("requires_history"):
            return _deny(
                "HISTORY_DEPENDENCY",
                f"开放责任 {item_id} 要求历史过程库/原件才能启动；零历史交接不成立。",
                role=checkpoint_role,
                host=checkpoint_host,
                project_id=project_id,
                project_kind=project_kind,
                task=item_id,
                recovery="改为逻辑引用与必要当前输入；缺旧日志可跳过并标注未重验。",
            )
        if item.get("reuse_lease") or item.get("reuse_right") or item.get("carry_lease") or item.get("lease_id"):
            return _deny(
                "REUSED_LEASE",
                f"开放责任 {item_id} 携带旧租约/可复用权利；交接只传权利状态。",
                role=checkpoint_role,
                host=checkpoint_host,
                project_id=project_id,
                project_kind=project_kind,
                task=item_id,
                recovery="移除租约标识；目标端重新核绑定与执行权后领取。",
            )
        item_status = status or "open"
        item["status"] = "open" if item_status in _OPEN_STATUSES else item_status
        existing = effective.get(item_id)
        if existing is not None:
            if _clamp_revision(existing.get("revision")) > _clamp_revision(item.get("revision")):
                dropped.append({"id": item_id, "reason": "superseded", "revision": item.get("revision")})
                continue
            if _clamp_revision(existing.get("revision")) == _clamp_revision(item.get("revision")):
                if existing.get("title") != item.get("title") or existing.get("description") != item.get("description"):
                    return _deny(
                        "RESPONSIBILITY_CONFLICT",
                        f"开放责任 {item_id} 同轮次出现冲突内容，无法确定最新开放责任。",
                        role=checkpoint_role,
                        host=checkpoint_host,
                        project_id=project_id,
                        project_kind=project_kind,
                        task=item_id,
                    )
                continue
            dropped.append(
                {
                    "id": item_id,
                    "reason": "superseded",
                    "revision": existing.get("revision"),
                }
            )
        effective[item_id] = item

    for item_id, snapshot_item in snapshot_latest.items():
        status = str(snapshot_item.get("status", "")).strip().lower()
        if snapshot_item.get("closed") is True or status in _CLOSED_STATUSES:
            continue
        if item_id in effective:
            current = effective[item_id]
            if _clamp_revision(snapshot_item.get("revision")) > _clamp_revision(current.get("revision")):
                dropped.append(
                    {
                        "id": item_id,
                        "reason": "superseded_by_snapshot",
                        "revision": current.get("revision"),
                    }
                )
                effective[item_id] = {**snapshot_item, "status": "open"}
            continue
        effective[item_id] = {**snapshot_item, "status": "open"}

    for item_id, item in effective.items():
        item_project = item.get("project_id", project_id)
        if item_project != project_id:
            return _deny(
                "CROSS_PROJECT",
                f"快照开放责任 {item_id} 归属项目 {item_project!r}，与交接项目不一致。",
                role=checkpoint_role,
                host=checkpoint_host,
                project_id=project_id,
                project_kind=project_kind,
                task=item_id,
                recovery="跨项目责任不得混入本项目交接。",
            )
        if not item.get("title"):
            gaps.append(
                {
                    "code": "RESPONSIBILITY_INCOMPLETE",
                    "id": item_id,
                    "message": "开放责任缺少标题/摘要，接手人需补齐或重新核对。",
                }
            )

    # Evidence/object references must stay within this project.
    for source_name, values in (
        ("evidence", snapshot.get("verification_results")),
        ("objects", snapshot.get("objects")),
        ("artifacts", snapshot.get("artifacts")),
    ):
        if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
            continue
        for index, raw in enumerate(values):
            if not isinstance(raw, Mapping):
                continue
            ref_project = raw.get("project_id")
            if ref_project not in (None, project_id):
                return _deny(
                    "CROSS_PROJECT",
                    f"{source_name}[{index}] 引用项目 {ref_project!r}，与交接项目 {project_id!r} 不一致。",
                    role=checkpoint_role,
                    host=checkpoint_host,
                    project_id=project_id,
                    project_kind=project_kind,
                    recovery="只引用本项目逻辑证据；项目 B 不得借用项目 A 的归档读取。",
                )
            uri = raw.get("uri") or raw.get("target")
            if isinstance(uri, str) and uri.startswith("artifact://"):
                uri_project = uri[len("artifact://") :].split("/", 1)[0]
                if uri_project and uri_project != project_id:
                    return _deny(
                        "CROSS_PROJECT",
                        f"{source_name}[{index}] 逻辑引用 {uri} 属于其他项目。",
                        role=checkpoint_role,
                        host=checkpoint_host,
                        project_id=project_id,
                        project_kind=project_kind,
                        recovery="仅按本机配置解析本项目逻辑引用；不得跨项目取证。",
                    )
    for item_id, item in effective.items():
        for ref in item.get("evidence_refs", []) or []:
            if isinstance(ref, Mapping):
                ref_project = ref.get("project_id")
                if ref_project not in (None, project_id):
                    return _deny(
                        "CROSS_PROJECT",
                        f"开放责任 {item_id} 引用其他项目证据，拒绝交接。",
                        role=checkpoint_role,
                        host=checkpoint_host,
                        project_id=project_id,
                        project_kind=project_kind,
                        task=item_id,
                    )
                uri = ref.get("uri") or ref.get("target")
                if isinstance(uri, str) and uri.startswith("artifact://"):
                    uri_project = uri[len("artifact://") :].split("/", 1)[0]
                    if uri_project and uri_project != project_id:
                        return _deny(
                            "CROSS_PROJECT",
                            f"开放责任 {item_id} 引用其他项目对象 {uri}。",
                            role=checkpoint_role,
                            host=checkpoint_host,
                            project_id=project_id,
                            project_kind=project_kind,
                            task=item_id,
                        )

    # Dispatch requests and actual execution stay separate.
    if checkpoint.get("conflate_dispatch_execution") or (
        checkpoint.get("dispatch_only") and checkpoint.get("executed")
    ):
        return _deny(
            "DISPATCH_EXECUTION_CONFLATED",
            "交接把请求派发与实际执行混为一体。",
            role=checkpoint_role,
            host=checkpoint_host,
            project_id=project_id,
            project_kind=project_kind,
            recovery="请求派发与实际执行分记；实际执行须有不可变回执。",
        )
    requested_dispatch = [dict(item) for item in _normalize_events(snapshot.get("dispatch_requests"))]
    requested_dispatch.extend(dict(item) for item in _normalize_events(checkpoint.get("dispatch_requests")))
    actual_execution: list[dict[str, Any]] = []
    snapshot_receipts, invalid_receipts = _normalize_receipts(snapshot.get("execution_receipts"))
    checkpoint_receipts, checkpoint_invalid = _normalize_receipts(checkpoint.get("execution_receipts"))
    actual_execution.extend(snapshot_receipts)
    actual_execution.extend(checkpoint_receipts)
    invalid_receipts.extend(checkpoint_invalid)
    if invalid_receipts:
        return _deny(
            "INVALID_RECEIPT",
            f"执行回执缺少不可变标识/摘要：{', '.join(invalid_receipts)}。",
            role=checkpoint_role,
            host=checkpoint_host,
            project_id=project_id,
            project_kind=project_kind,
            recovery="补齐不可变回执 ID 与摘要后重新交接；不得从派发请求推断执行成功。",
        )
    submitted_receipt = checkpoint.get("receipt")
    if checkpoint.get("submitted") is True and not submitted_receipt and not checkpoint.get(
        "execution_receipts"
    ):
        return _deny(
            "SUBMISSION_UNVERIFIED",
            "checkpoint 声明已提交但无回执；未核实提交先查结果，不自行验收或重发。",
            role=checkpoint_role,
            host=checkpoint_host,
            project_id=project_id,
            project_kind=project_kind,
            context={"session_id": checkpoint_session},
            recovery="按提交键查询回执并核实状态后再交接；禁止重发或声称成功。",
            next_owner="worker",
        )
    if isinstance(submitted_receipt, Mapping):
        if submitted_receipt.get("consumed") is True or submitted_receipt.get("used") is True:
            return _deny(
                "RECEIPT_ALREADY_CONSUMED",
                "回执已被消费；同一处置仅能消费一次，旧确认不得重复使用。",
                role=checkpoint_role,
                host=checkpoint_host,
                project_id=project_id,
                project_kind=project_kind,
                recovery="按原请求号查证结果；后继失效需保留补救责任，不重复执行。",
            )
        receipt_status = str(submitted_receipt.get("status", "")).strip().lower()
        if receipt_status in _INACTIVE_RIGHT_STATUSES | {"rejected", "replaced"}:
            return _deny(
                "STALE_RECEIPT",
                f"回执状态 {receipt_status!r} 已过期/失效，不得作为有效交接依据。",
                role=checkpoint_role,
                host=checkpoint_host,
                project_id=project_id,
                project_kind=project_kind,
                recovery="重新核对提交事实或按新轮次重新领取。",
            )
        if not submitted_receipt.get("receipt_id") and not submitted_receipt.get("id"):
            return _deny(
                "INVALID_RECEIPT",
                "提交回执缺少 receipt_id，无法复核。",
                role=checkpoint_role,
                host=checkpoint_host,
                project_id=project_id,
                project_kind=project_kind,
            )
        if submitted_receipt.get("immutable") is not True:
            return _deny(
                "INVALID_RECEIPT",
                "提交回执缺少不可变标识（immutable 必须为 true）；非不可变回执不得作为已核实执行事实进入交接单。",
                role=checkpoint_role,
                host=checkpoint_host,
                project_id=project_id,
                project_kind=project_kind,
                context={"receipt_id": str(submitted_receipt.get("receipt_id") or submitted_receipt.get("id")), "immutable": submitted_receipt.get("immutable")},
                recovery="取得不可变提交回执（immutable=true，含 receipt_id 与摘要）后重新交接；未核实提交先查结果。",
            )
        actual_execution.append(
            {
                "task_id": submitted_receipt.get("task_id"),
                "receipt_id": str(submitted_receipt.get("receipt_id") or submitted_receipt.get("id")),
                "digest": submitted_receipt.get("digest"),
                "status": submitted_receipt.get("status", "executed"),
                "immutable": True,
            }
        )

    for item_id, item in effective.items():
        dispatch_req = item.get("dispatch_request")
        if isinstance(dispatch_req, Mapping):
            if dispatch_req.get("executed") is True and not item.get("execution_receipt"):
                return _deny(
                    "DISPATCH_EXECUTION_CONFLATED",
                    f"责任 {item_id} 的派发请求标记已执行但无执行回执。",
                    role=checkpoint_role,
                    host=checkpoint_host,
                    project_id=project_id,
                    project_kind=project_kind,
                    task=item_id,
                    recovery="请求派发与实际执行分记；实际执行须有不可变回执。",
                )
            requested_dispatch.append({"task_id": item_id, **dict(dispatch_req)})
        if item.get("executed") is True:
            if not item.get("execution_receipt") or item.get("receipt_kind") == "dispatch":
                return _deny(
                    "DISPATCH_EXECUTION_CONFLATED",
                    f"责任 {item_id} 仅有派发请求却声称已执行。",
                    role=checkpoint_role,
                    host=checkpoint_host,
                    project_id=project_id,
                    project_kind=project_kind,
                    task=item_id,
                    recovery="按实际执行回执核对；缺回执不得推断执行完成。",
                )
            receipt = item.get("execution_receipt")
            if isinstance(receipt, Mapping):
                if not (receipt.get("receipt_id") or receipt.get("id")):
                    return _deny(
                        "INVALID_RECEIPT",
                        f"责任 {item_id} 执行回执缺少标识。",
                        role=checkpoint_role,
                        host=checkpoint_host,
                        project_id=project_id,
                        project_kind=project_kind,
                        task=item_id,
                    )
                if receipt.get("immutable") is not True:
                    return _deny(
                        "INVALID_RECEIPT",
                        f"责任 {item_id} 执行回执缺少不可变标识（immutable 必须为 true），不得作为已核实执行事实。",
                        role=checkpoint_role,
                        host=checkpoint_host,
                        project_id=project_id,
                        project_kind=project_kind,
                        task=item_id,
                        context={"receipt_id": str(receipt.get("receipt_id") or receipt.get("id")), "immutable": receipt.get("immutable")},
                        recovery="补齐不可变回执后重新交接；未核实提交先查结果，不自行验收或重发。",
                    )
                actual_execution.append(
                    {
                        "task_id": item_id,
                        "receipt_id": str(receipt.get("receipt_id") or receipt.get("id")),
                        "digest": receipt.get("digest"),
                        "status": receipt.get("status", "executed"),
                        "immutable": True,
                    }
                )
    for dispatch_item in requested_dispatch:
        dispatch_item.setdefault("status", "requested")
        if dispatch_item.get("executed") is True:
            return _deny(
                "DISPATCH_EXECUTION_CONFLATED",
                "派发记录标记已执行；实际执行须有独立不可变回执。",
                role=checkpoint_role,
                host=checkpoint_host,
                project_id=project_id,
                project_kind=project_kind,
                recovery="请求派发与实际执行分记。",
            )

    # Verification conclusions are preserved; missing originals are flagged, not hidden.
    verification_refs: list[dict[str, Any]] = []
    raw_verification = snapshot.get("verification_results")
    if isinstance(raw_verification, Sequence) and not isinstance(raw_verification, (str, bytes)):
        for raw in raw_verification:
            if not isinstance(raw, Mapping):
                continue
            original_available = raw.get("original_available", True)
            entry = {
                "id": raw.get("id"),
                "conclusion": raw.get("conclusion"),
                "evidence_ref": raw.get("evidence_ref"),
                "original_available": bool(original_available),
                "reverified": bool(raw.get("verified_this_run", False)) if original_available else False,
                "note": None if original_available else _DISCLOSED_NOT_REVERIFIED,
            }
            verification_refs.append(entry)
            if not original_available:
                gaps.append(
                    {
                        "code": "ORIGINAL_UNAVAILABLE",
                        "id": entry["id"],
                        "conclusion_preserved": True,
                        "message": f"验证结论 {entry['id']} 保留，原件不可用，未重新验证。",
                    }
                )

    required_inputs: list[dict[str, Any]] = []
    raw_inputs = snapshot.get("required_inputs")
    if raw_inputs is None:
        raw_inputs = snapshot.get("inputs", [])
    if isinstance(raw_inputs, Sequence) and not isinstance(raw_inputs, (str, bytes)):
        for index, raw in enumerate(raw_inputs, start=1):
            if isinstance(raw, str):
                entry = {"id": raw, "provided": True, "required_for": []}
            elif isinstance(raw, Mapping):
                entry = {
                    "id": str(raw.get("id") or raw.get("name") or f"input-{index}"),
                    "provided": bool(raw.get("provided", True)),
                    "required_for": list(raw.get("required_for", []) or []),
                    "kind": raw.get("kind"),
                    "logical_ref": raw.get("logical_ref"),
                }
            else:
                continue
            required_inputs.append(entry)
            if not entry["provided"]:
                operations = [str(op) for op in entry["required_for"]] or [entry["id"]]
                for op in operations:
                    if op not in paused_operations:
                        paused_operations.append(op)
                gaps.append(
                    {
                        "code": "INPUT_MISSING",
                        "input": entry["id"],
                        "paused_operations": operations,
                        "message": f"必要输入 {entry['id']} 缺失，仅暂停依赖步骤；补齐或复验后继续。",
                        "next_owner": "manager",
                    }
                )
    for item_id, item in effective.items():
        for missing in item.get("missing_inputs", []) or []:
            op = str(item_id)
            if op not in paused_operations:
                paused_operations.append(op)
            gaps.append(
                {
                    "code": "INPUT_MISSING",
                    "input": str(missing),
                    "task": item_id,
                    "paused_operations": [op],
                    "message": f"责任 {item_id} 缺必要输入 {missing}，仅暂停该步骤。",
                    "next_owner": "manager",
                }
            )

    # Target session checks: new session, no old lease/session reuse, re-bind before write.
    target_state: dict[str, Any] = {}
    target_ready = False
    if target is not None:
        if not isinstance(target, Mapping):
            return _deny(
                "UNKNOWN_FORM",
                "target 必须是目标端会话映射。",
                role=checkpoint_role,
                host=checkpoint_host,
                project_id=project_id,
                project_kind=project_kind,
            )
        target_session = str(target.get("session_id") or target.get("id") or "").strip()
        if not target_session:
            return _deny(
                "CHECKPOINT_INVALID",
                "target 缺少 session_id。",
                role=checkpoint_role,
                host=checkpoint_host,
                project_id=project_id,
                project_kind=project_kind,
            )
        if (
            target_session == checkpoint_session
            or target.get("reuse_session") is True
            or target_session in set(target.get("old_session_ids", []) or [])
        ):
            return _deny(
                "OLD_SESSION_REUSE",
                f"目标端复用旧会话 {target_session}；旧会话不得重启、续作或重复提交。",
                role=checkpoint_role,
                host=checkpoint_host,
                project_id=project_id,
                project_kind=project_kind,
                context={"old_session": checkpoint_session, "target_session": target_session},
                recovery="在目标端启动全新独立会话，重新核 session-start、绑定与唯一执行权。",
            )
        if target.get("is_new_session") is not True:
            return _deny(
                "NEW_SESSION_REQUIRED",
                "目标端必须声明并使用新会话（is_new_session=true），不能沿用旧会话记忆/令牌。",
                role=checkpoint_role,
                host=checkpoint_host,
                project_id=project_id,
                project_kind=project_kind,
                recovery="以新会话启动目标端，再按交接单重新核绑定与执行权。",
            )
        if target.get("project_id") not in (None, project_id):
            return _deny(
                "CROSS_PROJECT",
                f"目标端项目 {target.get('project_id')!r} 与交接项目 {project_id!r} 不一致。",
                role=checkpoint_role,
                host=checkpoint_host,
                project_id=project_id,
                project_kind=project_kind,
            )
        target_lease_id = target.get("lease_id")
        if target.get("reuse_lease") is True or (
            target_lease_id is not None
            and (str(target_lease_id) in right_ids or str(target_lease_id) in checkpoint_lease_ids)
        ):
            return _deny(
                "REUSED_LEASE",
                "目标端试图复用源端租约/权利标识；必须先重新领取。",
                role=checkpoint_role,
                host=checkpoint_host,
                project_id=project_id,
                project_kind=project_kind,
                recovery="目标端重新核唯一执行权并申请新租约；不得复制旧租约。",
            )
        if target.get("reuse_right") is not None:
            referenced = str(target.get("reuse_right"))
            if referenced in right_ids or right_states.get(referenced) in _INACTIVE_RIGHT_STATUSES:
                return _deny(
                    "OLD_RIGHT_REUSE",
                    "目标端试图复用旧权利；旧权利状态不可跨会话复用。",
                    role=checkpoint_role,
                    host=checkpoint_host,
                    project_id=project_id,
                    project_kind=project_kind,
                    recovery="目标端以新会话重新核权并领取。",
                )
        for item_id, item in effective.items():
            if str(item.get("kind", "")).lower() in {"review", "verify"}:
                target_owner = str(target.get("owner", ""))
                if target_owner and target_owner == str(item.get("implemented_by", "")):
                    return _deny(
                        "ROLE_BORROW",
                        f"目标 owner {target_owner} 参与过 {item_id} 的实现，不得承接独立评审。",
                        role=checkpoint_role,
                        host=checkpoint_host,
                        project_id=project_id,
                        project_kind=project_kind,
                        task=item_id,
                        recovery="交给未参与产出、不同 owner 且新会话的独立评审者。",
                    )
        claims_execution = bool(target.get("claim_execution") or target.get("execute"))
        rebind_verified = target.get("rebind_verified") is True
        unique_right = target.get("unique_execution_right") is True
        if claims_execution and not (rebind_verified and unique_right):
            return _deny(
                "UNVERIFIED_TARGET_RIGHT",
                "目标端未重新核绑定与唯一执行权即声称执行；暂停相关写入。",
                role=checkpoint_role,
                host=checkpoint_host,
                project_id=project_id,
                project_kind=project_kind,
                context={
                    "rebind_verified": rebind_verified,
                    "unique_execution_right": unique_right,
                },
                recovery="目标端先运行 Bind 核 session-start/入口/项目，再核唯一执行权；缺一不可执行。",
            )
        target_ready = rebind_verified and unique_right
        target_state = {
            "machine": target.get("machine"),
            "session_id": target_session,
            "host": normalize_host(target.get("host")) or target.get("host"),
            "is_new_session": True,
            "history_available": target.get("history_available"),
            "rebind_verified": rebind_verified,
            "unique_execution_right": unique_right,
            "claim_execution": claims_execution,
            "ready_for_execution": target_ready,
        }

    # Build projected sheet: only latest open responsibilities + non-reusable rights state.
    open_sheet_items: list[dict[str, Any]] = []
    for item_id in sorted(effective):
        item = effective[item_id]
        projection = {
            "id": item_id,
            "revision": _clamp_revision(item.get("revision")),
            "title": item.get("title"),
            "description": item.get("description"),
            "project_id": project_id,
            "status": "open",
            "role": item.get("role"),
            "owner": item.get("owner"),
            "kind": item.get("kind"),
            "depends_on": list(item.get("depends_on", []) or []),
            "inputs": list(item.get("inputs", []) or []),
            "evidence_refs": [
                dict(ref) if isinstance(ref, Mapping) else ref
                for ref in (item.get("evidence_refs", []) or [])
            ],
            "next_action": item.get("next_action"),
        }
        open_sheet_items.append(projection)

    rights_state: list[dict[str, Any]] = []
    for item_id in sorted(effective):
        state = right_states.get(item_id, "unverified")
        effective_source = state in _ACTIVE_RIGHT_STATUSES
        rights_state.append(
            {
                "task_id": item_id,
                "source_right_state": state,
                "source_right_effective": effective_source,
                "reusable": False,
                "requires_reclaim": True,
                "reclaim_on_target": True,
            }
        )

    sheet: dict[str, Any] = {
        "handoff_version": 1,
        "snapshot_id": snapshot_id,
        "snapshot_version": snapshot.get("version"),
        "project_id": project_id,
        "project_kind": project_kind,
        "rule_version": snapshot_version,
        "source": {
            "machine": checkpoint.get("machine"),
            "session_id": checkpoint_session,
            "host": checkpoint_host,
            "role": checkpoint_role,
            "owner": checkpoint.get("owner"),
            "checkpoint_id": checkpoint.get("checkpoint_id"),
        },
        "open_responsibilities": open_sheet_items,
        "rights_state": rights_state,
        "requested_dispatch": requested_dispatch,
        "actual_execution": actual_execution,
        "verification_refs": verification_refs,
        "required_inputs": required_inputs,
        "blocked_steps": sorted(set(paused_operations)),
        "paused_operations": sorted(set(paused_operations)),
        "unrelated_operations_continue": True,
        "gaps": gaps,
        "dropped": dropped,
        "target_requirements": {
            "must_start_new_session": True,
            "must_rebind": True,
            "must_verify_unique_execution_right": True,
            "history_not_required": True,
            "rights_reusable": False,
            "target_ready_for_execution": target_ready if target is not None else False,
        },
        "retired_session_ids": [checkpoint_session],
        "history_dependency": False,
        "no_secrets_included": True,
        "no_reusable_leases": True,
    }
    digest = canonical_digest(sheet)
    receipt = {
        "receipt_id": f"HO-{digest[:16]}",
        "digest": digest,
        "snapshot_id": snapshot_id,
        "project_id": project_id,
        "immutable": True,
        "consumed": False,
        "reusable_rights": False,
        "secret_free": True,
    }
    return HandoffResult(
        ok=True,
        status="ok",
        sheet=sheet,
        receipt=receipt,
        dropped=tuple(dropped),
        gaps=tuple(gaps),
        paused_operations=tuple(sorted(set(paused_operations))),
        required_checks=sheet["target_requirements"],
        target_state=target_state,
        next_owner=str(checkpoint.get("next_owner") or "manager"),
    )


def verify_handoff(
    sheet: Any,
    receipt: Any,
    *,
    session_id: str | None = None,
    consumed_receipt_ids: Sequence[str] = (),
) -> ReceiptVerificationResult:
    """Verify immutable receipt digest, single-use consumption and old sessions."""

    if not isinstance(sheet, Mapping) or not isinstance(receipt, Mapping):
        denial = Denial(
            reason="INVALID_RECEIPT",
            message="交接单或回执形态无效，无法复核。",
            suggested_channel="按 Handoff 输出原样保存 sheet 与 receipt 后重试 verify_handoff",
            docs=_DOCS,
            context={"target": "verify_handoff"},
            recovery="不要修改回执或交接单；重新生成后复核。",
            next_owner="manager",
        )
        return ReceiptVerificationResult(ok=False, status="deny", deny=denial, next_owner="manager")
    receipt_id = str(receipt.get("receipt_id") or "")
    digest = str(receipt.get("digest") or "")
    if not receipt_id or not digest or receipt.get("immutable") is not True:
        denial = Denial(
            reason="INVALID_RECEIPT",
            message="回执缺少不可变标识/摘要。",
            suggested_channel="重新运行 Handoff 获取不可变回执",
            docs=_DOCS,
            context={"receipt_id": receipt_id, "target": "verify_handoff"},
            recovery="回执须由 Handoff 生成并保持不可变。",
            next_owner="manager",
        )
        return ReceiptVerificationResult(ok=False, status="deny", deny=denial, next_owner="manager")
    computed = canonical_digest(sheet)
    if computed != digest or receipt_id != f"HO-{computed[:16]}":
        denial = Denial(
            reason="RECEIPT_DIGEST_MISMATCH",
            message="交接单内容与不可变回执摘要不符，或回执标识被篡改。",
            suggested_channel="回到原 Handoff 输出核对，不要沿用修改后的交接单",
            docs=_DOCS,
            context={"receipt_id": receipt_id, "expected_digest": computed},
            recovery="重新生成交接单与回执；旧回执作废。",
            next_owner="manager",
        )
        return ReceiptVerificationResult(
            ok=False,
            status="deny",
            receipt_id=receipt_id,
            digest=digest,
            deny=denial,
            next_owner="manager",
        )
    if receipt.get("consumed") is True or receipt_id in set(consumed_receipt_ids):
        denial = Denial(
            reason="RECEIPT_ALREADY_CONSUMED",
            message="回执已消费；同一处置/确认只能消费一次。",
            suggested_channel="按原请求号查证事实并恢复开放责任，不重复执行",
            docs=_DOCS,
            context={"receipt_id": receipt_id, "target": "verify_handoff"},
            recovery="重复提交/旧确认不得再次关闭或验收。",
            next_owner="manager",
        )
        return ReceiptVerificationResult(
            ok=False,
            status="deny",
            receipt_id=receipt_id,
            digest=digest,
            consumed=True,
            deny=denial,
            next_owner="manager",
        )
    if session_id and session_id in (sheet.get("retired_session_ids") or []):
        denial = Denial(
            reason="OLD_SESSION_REUSE",
            message=f"旧会话 {session_id} 不得使用交接单重启或重复提交。",
            suggested_channel="在目标端启动新会话并重新核绑定与唯一执行权",
            docs=_DOCS,
            context={"session_id": session_id, "receipt_id": receipt_id},
            recovery="旧会话只读；由新会话重新领取开放责任。",
            next_owner="manager",
        )
        return ReceiptVerificationResult(
            ok=False,
            status="deny",
            receipt_id=receipt_id,
            digest=digest,
            deny=denial,
            next_owner="manager",
        )
    return ReceiptVerificationResult(
        ok=True,
        status="ok",
        receipt_id=receipt_id,
        digest=digest,
        consumed=False,
        deny=None,
        next_owner=None,
    )


def check_logical_reference(
    reference: Any,
    availability: Any,
    *,
    required_for: Sequence[str] = (),
    current_project: str | None = None,
    backend: str = "local",
) -> ReferenceCheckResult:
    """Check one user-designated logical object; pause only dependent steps."""

    paused = tuple(str(op) for op in required_for)
    if isinstance(reference, str):
        ref = {"uri": reference}
    elif isinstance(reference, Mapping):
        ref = dict(reference)
    else:
        return ReferenceCheckResult(
            ok=False,
            status="denied",
            reason="INVALID_REFERENCE",
            message="逻辑引用形态未知，不能按文件名放行。",
            paused_operations=paused,
            unrelated_continue=True,
            suggested_channel="提供 artifact://<项目>/<对象> 逻辑引用及长度/摘要后重核",
            next_owner="manager",
            evidence_backend=backend,
        )
    uri = str(ref.get("uri") or ref.get("target") or "")
    project_id = str(ref.get("project_id") or "")
    if not project_id and uri.startswith("artifact://"):
        project_id = uri[len("artifact://") :].split("/", 1)[0]
    if not project_id:
        return ReferenceCheckResult(
            ok=False,
            status="denied",
            reason="INVALID_REFERENCE",
            reference=uri,
            message="逻辑引用缺少项目归属，无法阻止跨项目访问。",
            paused_operations=paused,
            unrelated_continue=True,
            suggested_channel="补充项目 ID 与摘要后重核；缺项不放行",
            next_owner="manager",
            evidence_backend=backend,
        )
    if current_project is not None and project_id != current_project:
        return ReferenceCheckResult(
            ok=False,
            status="denied",
            reference=uri,
            project_id=project_id,
            reason="CROSS_PROJECT",
            message=f"引用 {uri} 属于项目 {project_id}，当前项目为 {current_project}；拒绝跨项目取证。",
            paused_operations=paused,
            unrelated_continue=True,
            suggested_channel="在项目内单独提供本项目对象；项目 B 不得借 A 归档",
            next_owner="manager",
            evidence_backend=backend,
        )
    if not isinstance(availability, Mapping):
        return ReferenceCheckResult(
            ok=False,
            status="missing",
            reference=uri,
            project_id=project_id,
            reason="OBJECT_UNAVAILABLE",
            message=f"对象 {uri} 无可用性证据，无法确认可用；仅暂停依赖步骤。",
            paused_operations=paused,
            unrelated_continue=True,
            suggested_channel="用户提供当前输入或指定归档后按项目/权限/长度/摘要重核",
            next_owner="manager",
            evidence_backend=backend,
        )
    avail_project = availability.get("project_id")
    if avail_project not in (None, project_id):
        return ReferenceCheckResult(
            ok=False,
            status="denied",
            reference=uri,
            project_id=project_id,
            reason="CROSS_PROJECT",
            message=f"后端返回对象项目 {avail_project!r} 与逻辑引用项目 {project_id!r} 不符。",
            paused_operations=paused,
            unrelated_continue=True,
            suggested_channel="用户纠正映射或提供匹配原件后重核",
            next_owner="manager",
            evidence_backend=str(availability.get("backend", backend)),
        )
    if availability.get("present") is not True:
        return ReferenceCheckResult(
            ok=False,
            status="missing",
            reference=uri,
            project_id=project_id,
            reason="MISSING_OBJECT",
            message=f"对象 {uri} 缺失或无可用性证据；仅暂停依赖步骤，不影响无关任务。",
            paused_operations=paused,
            unrelated_continue=True,
            suggested_channel="用户提供当前输入/归档后按项目、权限、长度和摘要重核",
            next_owner="manager",
            evidence_backend=str(availability.get("backend", backend)),
        )
    authorized = availability.get("authorized")
    if authorized is not True:
        if authorized is False:
            unauthorized_message = f"无权读取对象 {uri}；不能利用旧配置成功记录。"
            unauthorized_channel = "用户授权或纠正映射后重核；无权限不读取"
        else:
            unauthorized_message = (
                f"对象 {uri} 权限证据缺失或不明（authorized={authorized!r}）；"
                "无法证明执行权，拒绝放行，仅暂停依赖步骤。"
            )
            unauthorized_channel = "用户补齐当前权限证据（authorized 须显式为 true）后重核；权限不明不读取"
        return ReferenceCheckResult(
            ok=False,
            status="denied",
            reference=uri,
            project_id=project_id,
            reason="UNAUTHORIZED_OBJECT",
            message=unauthorized_message,
            paused_operations=paused,
            unrelated_continue=True,
            suggested_channel=unauthorized_channel,
            next_owner="manager",
            evidence_backend=str(availability.get("backend", backend)),
        )
    expected_digest = ref.get("digest")
    expected_size = ref.get("size")
    if not expected_digest:
        return ReferenceCheckResult(
            ok=False,
            status="conflict",
            reference=uri,
            project_id=project_id,
            reason="REFERENCE_DIGEST_MISSING",
            message=f"逻辑引用 {uri} 缺少长度/摘要，不能按文件名放行；仅暂停依赖步骤。",
            paused_operations=paused,
            unrelated_continue=True,
            suggested_channel="补齐逻辑引用的长度与摘要后按项目、权限、字节和摘要重核",
            next_owner="manager",
            evidence_backend=str(availability.get("backend", backend)),
        )
    digest_match = availability.get("digest_match")
    size_match = availability.get("size_match")
    actual_digest = availability.get("digest")
    actual_size = availability.get("size")
    if (
        digest_match is False
        or size_match is False
        or str(expected_digest) != str(actual_digest)
        or (expected_size is not None and expected_size != actual_size)
    ):
        return ReferenceCheckResult(
            ok=False,
            status="conflict",
            reference=uri,
            project_id=project_id,
            reason="OBJECT_DIGEST_MISMATCH",
            message=f"对象 {uri} 长度/摘要冲突；拒绝激活，不能沿用旧成功记录。",
            paused_operations=paused,
            unrelated_continue=True,
            suggested_channel="用户纠正映射或提供匹配原件后重核；不能按文件名放行",
            next_owner="manager",
            evidence_backend=str(availability.get("backend", backend)),
        )
    if availability.get("old_success_reused") is True:
        return ReferenceCheckResult(
            ok=False,
            status="denied",
            reference=uri,
            project_id=project_id,
            reason="STALE_EVIDENCE_REUSE",
            message="不能利用旧配置的成功记录推断本次可用。",
            paused_operations=paused,
            unrelated_continue=True,
            suggested_channel="按当前映射重新核对项目、权限、长度与摘要",
            next_owner="manager",
            evidence_backend=str(availability.get("backend", backend)),
        )
    return ReferenceCheckResult(
        ok=True,
        status="ok",
        reference=uri,
        project_id=project_id,
        reason="",
        message=f"对象 {uri} 已按逻辑索引核验，可在依赖步骤使用。",
        paused_operations=(),
        unrelated_continue=True,
        suggested_channel="",
        next_owner=None,
        evidence_backend=str(availability.get("backend", backend)),
    )

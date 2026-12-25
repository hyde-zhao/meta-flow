"""Adapters for real upstream modules and test doubles."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from contextlib import contextmanager
from copy import copy
from dataclasses import replace
from typing import Any, Protocol

from .errors import ExitError
from .models import (
    DeliveredOutcome,
    EvidenceRecord,
    ExecutionRight,
    ExitWorldSnapshot,
    ExternalFact,
    InFlightEffect,
    LegacyCardRecord,
    MaintenanceBranch,
    PilotRecord,
    ReleaseRecord,
    ResponsibilityItem,
    SnapshotWatermark,
)
from .util import digest_of, iso, jsonable, utc_now


class ExitFactsSource(Protocol):
    def snapshot(self, roadmap: str, rev: int, phase: str) -> ExitWorldSnapshot:
        ...


class SnapshotPort(Protocol):
    def closed_exit_id(self, project: str, roadmap: str) -> str | None:
        """Check the effective snapshot even if the local ledger is new."""
        ...

    def read_exit_summary(self, project: str, exit_id: str) -> Mapping[str, Any] | None:
        """Read a committed summary without creating it on a retry."""
        ...

    def watermark(self, project: str, rev: int) -> SnapshotWatermark:
        ...

    def commit_exit_summary(
        self,
        project: str,
        exit_id: str,
        summary: Mapping[str, Any],
        request_id: str,
        *,
        expected_watermark: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        ...


def _watermark_matches(
    expected: Mapping[str, Any] | None, current: Mapping[str, Any]
) -> bool:
    if expected is None:
        return True
    exp_seq = expected.get("seq")
    if exp_seq is not None and current.get("seq") != exp_seq:
        return False
    exp_digest = expected.get("digest")
    if exp_digest and current.get("digest") != exp_digest:
        return False
    exp_gen = expected.get("generation")
    if exp_gen is not None and current.get("generation") != exp_gen:
        return False
    return True


class DispositionPort(Protocol):
    def register_responsibility(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        ...

    def confirm_recipient(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        ...

    def confirm_individual_exception(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        ...

    def revoke_right(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        ...

    def verify_fact(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        ...


class StaticFactsSource:
    """Mutable static source used by isolated fixtures and drift injection."""

    def __init__(self, world: ExitWorldSnapshot) -> None:
        self.world = world

    def set_world(self, world: ExitWorldSnapshot) -> None:
        self.world = world

    def snapshot(self, roadmap: str, rev: int, phase: str) -> ExitWorldSnapshot:
        return self.world


class InMemorySnapshotPort:
    """Deterministic snapshot double used when no StateStore is wired.

    Implements the same verifiable watermark precondition and replayable
    exit-summary semantics as ``StateStoreSnapshotPort``: an existing summary
    for the same ``exitId`` is only replayed when its content matches, and a
    fresh commit must still match the watermark bound in the exit manifest.
    """

    def __init__(self) -> None:
        self.summaries: dict[str, dict[str, Any]] = {}
        self.requests: dict[str, str] = {}
        self.version = 0
        self._lock = threading.Lock()

    def bump(self) -> None:
        with self._lock:
            self.version += 1

    def closed_exit_id(self, project: str, roadmap: str) -> str | None:
        with self._lock:
            return next((
                key for key, row in self.summaries.items()
                if row["project"] == project and row["summary"].get("roadmap") == roadmap
            ), None)

    def read_exit_summary(self, project: str, exit_id: str) -> Mapping[str, Any] | None:
        with self._lock:
            row = self.summaries.get(exit_id)
            if row is None or row["project"] != project:
                return None
            return {"data": jsonable(row["summary"]), "seq": row["sequence"]}

    def _watermark_locked(self, project: str, rev: int) -> SnapshotWatermark:
        digest = digest_of(
            {
                "project": project,
                "summaries": sorted(self.summaries),
                "version": self.version,
            }
        )
        return SnapshotWatermark(
            rev=rev,
            digest=digest,
            seq=self.version,
            generation=1,
            schema="meta-flow-test-snapshot/1",
        )

    def watermark(self, project: str, rev: int) -> SnapshotWatermark:
        with self._lock:
            return self._watermark_locked(project, rev)

    def commit_exit_summary(
        self,
        project: str,
        exit_id: str,
        summary: Mapping[str, Any],
        request_id: str,
        *,
        expected_watermark: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            existing = self.summaries.get(exit_id)
            if existing is not None:
                if jsonable(existing["summary"]) != jsonable(summary):
                    raise ExitError(
                        "CONFLICT",
                        f"有效快照已存在不同的退出摘要：{exit_id}",
                        obj=exit_id,
                        rule="退出摘要按 exitId 唯一且不可覆盖，重试只读原回执",
                        alternative="按 exitId 读取原回执并核对差异",
                        remediation="不得用新摘要覆盖已提交的退出摘要",
                        details={
                            "committed": True,
                            "exit_id": exit_id,
                            "existing_sequence": existing.get("sequence"),
                        },
                    )
                expected_seq = (
                    expected_watermark.get("seq")
                    if expected_watermark is not None
                    else None
                )
                if expected_seq is not None and int(
                    existing.get("sequence") or 0
                ) != int(expected_seq) + 1:
                    raise ExitError(
                        "CONFLICT",
                        f"退出摘要提交时水位已并发变化：{exit_id}",
                        obj=exit_id,
                        rule="排他复核水位后才能提交退出摘要，并发插入不能伪装成功",
                        alternative="核对并发项目写入后重新准备退出",
                        remediation="确认并发变更后在新清单上重新确认",
                        details={
                            "committed": True,
                            "exit_id": exit_id,
                            "expected_seq": int(expected_seq),
                            "actual_sequence": existing.get("sequence"),
                        },
                    )
                return {
                    "status": "COMMITTED",
                    "id": exit_id,
                    "sequence": existing["sequence"],
                    "seq": existing["sequence"],
                    "replayed": True,
                    "requestId": existing.get("request_id"),
                    "reconciled": True,
                }
            if expected_watermark is not None:
                current = self._watermark_locked(
                    project, int(expected_watermark.get("rev", 0) or 0)
                ).to_dict()
                if not _watermark_matches(expected_watermark, current):
                    raise ExitError(
                        "STALE_MANIFEST",
                        "快照水位在清单复核后已变化，拒绝提交退出摘要",
                        obj=exit_id,
                        rule="SPEC-R5-EXIT 以项目排他事务复查最新水位；提交前水位变化必须重算清单",
                        alternative="Inspect 获取最新 manifestDigest 并重新取得用户决定",
                        remediation="重新 Inspect 并按新清单确认后重试",
                        details={
                            "committed": False,
                            "expected_watermark": dict(expected_watermark),
                            "current_watermark": current,
                        },
                    )
            self.version += 1
            sequence = self.version
            if expected_watermark is not None and expected_watermark.get("seq") is not None:
                if sequence != int(expected_watermark.get("seq")) + 1:
                    raise ExitError(
                        "CONFLICT",
                        f"提交后复核发现并发项目写入插入本次摘要之前：{exit_id}",
                        obj=exit_id,
                        rule="退出摘要必须绑定最新水位，提交后复核失败",
                        alternative="核对并发写入后重新准备退出",
                        remediation="重新 Inspect 并重新取得用户决定",
                        details={
                            "committed": True,
                            "expected_seq": int(expected_watermark.get("seq")),
                            "actual_sequence": sequence,
                        },
                    )
            self.summaries[exit_id] = {
                "project": project,
                "summary": dict(summary),
                "sequence": sequence,
                "request_id": request_id,
            }
            self.requests[exit_id] = request_id
            return {
                "status": "COMMITTED",
                "id": exit_id,
                "sequence": sequence,
                "seq": sequence,
                "replayed": False,
                "requestId": request_id,
            }


class StateStoreSnapshotPort:
    """Real StateStore adapter: snapshot watermark + effective snapshot commit."""

    def __init__(self, store: Any) -> None:
        self.store = store

    def closed_exit_id(self, project: str, roadmap: str) -> str | None:
        snapshot = self.store.snapshot(project)
        return next((
            row["id"] for row in snapshot["rows"]
            if row["kind"] == "exit_summary" and row["data"].get("roadmap") == roadmap
        ), None)

    def read_exit_summary(self, project: str, exit_id: str) -> Mapping[str, Any] | None:
        snapshot = self.store.snapshot(project)
        return next(
            (row for row in snapshot["rows"]
             if row["kind"] == "exit_summary" and row["id"] == exit_id),
            None,
        )

    def _guarded_commit(self, envelope, changes, expected):
        # StateStore checks revisions of changed rows only. Decorate the
        # public transaction on a per-call view, never on the shared store.
        # Keep StateStore's own authorization, idempotency and write path.
        project = envelope["project"]
        writer = copy(self.store)
        if writer is self.store:
            raise ExitError(
                "CONFLICT", "无法独立绑定本次写事务", obj=project,
                rule="禁止修改共享写入端口", alternative="使用支持独立事务的快照适配器",
            )

        @contextmanager
        def transaction():
            with self.store.transaction() as conn:
                current = self._watermark_dict(project, expected["rev"])
                if not _watermark_matches(expected, current):
                    raise ExitError(
                        "STALE_MANIFEST", "写事务内快照水位已变化", obj=project,
                        rule="提交时必须与用户决定绑定的快照一致",
                        alternative="重新 Inspect 并取得最新决定",
                    )
                yield conn
                row = self.read_exit_summary(project, changes[0]["id"])
                if (not row or row["seq"] != expected["seq"] + 1
                        or row["data"] != jsonable(changes[0]["data"])):
                    raise ExitError(
                        "CONFLICT", "退出摘要在写事务内复核失败", obj=project,
                        rule="摘要必须紧接清单水位并与关闭意图一致",
                        alternative="核对项目水位与退出记录后重试",
                    )

        writer.transaction = transaction
        return writer.commit(envelope, changes=changes)

    def _watermark_dict(self, project: str, rev: int) -> dict[str, Any]:
        snap = self.store.snapshot(project)
        generation = getattr(self.store, "generation", snap.get("generation"))
        digest = digest_of({"generation": generation, "snapshot": snap})
        return SnapshotWatermark(
            rev=rev,
            digest=digest,
            seq=snap.get("seq"),
            generation=generation,
            schema=snap.get("schema"),
        ).to_dict()

    def watermark(self, project: str, rev: int) -> SnapshotWatermark:
        data = self._watermark_dict(project, rev)
        return SnapshotWatermark(
            rev=rev,
            digest=data["digest"],
            seq=data["seq"],
            generation=data["generation"],
            schema=data["schema"],
        )

    def commit_exit_summary(
        self,
        project: str,
        exit_id: str,
        summary: Mapping[str, Any],
        request_id: str,
        *,
        expected_watermark: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        from meta_flow.state_store import digest_of as store_digest_of

        snapshot = self.store.snapshot(project)
        exit_rows = [
            row
            for row in snapshot.get("rows", [])
            if row.get("kind") == "exit_summary" and row.get("id") == exit_id
        ]
        if exit_rows:
            row = exit_rows[0]
            existing = row.get("data") or {}
            if jsonable(existing) != jsonable(summary):
                raise ExitError(
                    "CONFLICT",
                    f"有效快照中已存在不同的退出摘要：{exit_id}",
                    obj=exit_id,
                    rule="退出摘要按 exitId 唯一且不可覆盖，重试只读原回执",
                    alternative="按 exitId 读取原回执并核对差异",
                    remediation="不得用新摘要覆盖已提交的退出摘要",
                    details={
                        "committed": True,
                        "exit_id": exit_id,
                        "existing_seq": row.get("seq"),
                    },
                )
            row_seq = int(row.get("seq") or 0)
            if (
                expected_watermark is not None
                and expected_watermark.get("seq") is not None
                and row_seq != int(expected_watermark["seq"]) + 1
            ):
                raise ExitError(
                    "CONFLICT",
                    f"退出摘要提交时水位已并发变化：{exit_id}",
                    obj=exit_id,
                    rule="排他复核水位后才能提交退出摘要，并发插入不能伪装成功",
                    alternative="核对并发项目写入后重新准备退出",
                    remediation="确认并发变更后在新清单上重新确认",
                    details={
                        "committed": True,
                        "exit_id": exit_id,
                        "expected_seq": int(expected_watermark["seq"]),
                        "actual_row_seq": row_seq,
                    },
                )
            return {
                "status": "COMMITTED",
                "id": exit_id,
                "sequence": row_seq,
                "seq": row_seq,
                "replayed": True,
                "requestId": request_id,
                "reconciled": True,
            }
        if expected_watermark is not None:
            current = self._watermark_dict(
                project, int(expected_watermark.get("rev", 0) or 0)
            )
            if not _watermark_matches(expected_watermark, current):
                raise ExitError(
                    "STALE_MANIFEST",
                    "快照水位在清单复核后已变化，拒绝提交退出摘要",
                    obj=exit_id,
                    rule="SPEC-R5-EXIT 以项目排他事务复查最新水位；提交前水位变化必须重算清单",
                    alternative="Inspect 获取最新 manifestDigest 并重新取得用户决定",
                    remediation="重新 Inspect 并按新清单确认后重试",
                    details={
                        "committed": False,
                        "expected_watermark": dict(expected_watermark),
                        "current_watermark": current,
                    },
                )
        payload = {"project": project, "exitId": exit_id, "summary": dict(summary)}
        envelope = {
            "project": project,
            "operation": "exit_summary",
            "requestId": request_id,
            "payloadDigest": store_digest_of(payload),
            "generation": getattr(self.store, "generation", snapshot.get("generation")),
            "payload": payload,
            "expectedRev": {},
        }
        changes = [{"kind": "exit_summary", "id": exit_id, "data": dict(summary)}]
        receipt = self._guarded_commit(envelope, changes, expected_watermark or self._watermark_dict(project, 0))
        if (
            expected_watermark is not None
            and expected_watermark.get("seq") is not None
        ):
            expected_seq = int(expected_watermark["seq"])
            after = self.store.snapshot(project)
            after_rows = [
                row
                for row in after.get("rows", [])
                if row.get("kind") == "exit_summary" and row.get("id") == exit_id
            ]
            if not after_rows:
                raise ExitError(
                    "CONFLICT",
                    f"退出摘要提交后未在快照中找到记录：{exit_id}",
                    obj=exit_id,
                    rule="提交后复核必须能读回退出摘要",
                    alternative="核对快照存储状态",
                    remediation="重新读取有效快照确认结果",
                    details={"committed": False, "exit_id": exit_id},
                )
            row = after_rows[0]
            if jsonable(row.get("data") or {}) != jsonable(summary):
                raise ExitError(
                    "CONFLICT",
                    f"退出摘要提交后复核内容不一致：{exit_id}",
                    obj=exit_id,
                    rule="提交后复核退出摘要内容必须与意图一致",
                    alternative="核对快照存储与并发写入",
                    remediation="人工核对有效快照内容",
                    details={
                        "committed": True,
                        "exit_id": exit_id,
                        "row_seq": row.get("seq"),
                    },
                )
            row_seq = int(row.get("seq") or 0)
            if row_seq != expected_seq + 1:
                raise ExitError(
                    "CONFLICT",
                    f"提交后复核发现并发项目写入插入本次摘要之前：{exit_id}",
                    obj=exit_id,
                    rule="退出摘要必须绑定最新水位，提交后复核失败",
                    alternative="核对并发写入后重新准备退出",
                    remediation="重新 Inspect 并重新取得用户决定",
                    details={
                        "committed": True,
                        "expected_seq": expected_seq,
                        "actual_row_seq": row_seq,
                        "receipt_sequence": receipt.get("sequence")
                        if isinstance(receipt, Mapping)
                        else None,
                    },
                )
        return receipt


class WatermarkingFactsSource:
    """Wrap a source and overwrite snapshot watermark from a SnapshotPort."""

    def __init__(self, inner: ExitFactsSource, port: SnapshotPort) -> None:
        self.inner = inner
        self.port = port

    def snapshot(self, roadmap: str, rev: int, phase: str) -> ExitWorldSnapshot:
        world = self.inner.snapshot(roadmap, rev, phase)
        return replace(world, watermark=self.port.watermark(world.project, world.rev))


class LocalDispositionPort:
    """Default disposition port: records normalized confirmations locally.

    Test doubles or real upstream adapters can replace it to exercise
    responsibility registration, recipient confirmation and item confirmation.
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def register_responsibility(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self.calls.append({"method": "register_responsibility", "request": dict(request)})
        return {
            "registered": True,
            "registration_id": f"queue:{request.get('item_id')}",
            "receiver": request.get("receiver"),
        }

    def confirm_recipient(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self.calls.append({"method": "confirm_recipient", "request": dict(request)})
        return {
            "confirmed": request.get("recipient_confirmed") is True,
            "recipient_valid": request.get("recipient_valid", True) is True,
            "confirmation_id": f"transfer:{request.get('item_id')}",
        }

    def confirm_individual_exception(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self.calls.append({"method": "confirm_individual_exception", "request": dict(request)})
        return {
            "confirmed": request.get("confirmed") is True,
            "confirmation_id": f"confirm:{request.get('item_id')}",
        }

    def revoke_right(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self.calls.append({"method": "revoke_right", "request": dict(request)})
        return {
            "revoked": request.get("right_inactive") is True,
            "in_flight_checked": request.get("in_flight_checked") is True,
            "in_flight_unknown": list(request.get("in_flight_unknown") or ()),
        }

    def verify_fact(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        self.calls.append({"method": "verify_fact", "request": dict(request)})
        return {"verified": request.get("verified", True) is True}


class TaskFlowFactsSource:
    """Read real TaskFlow state into an ExitWorldSnapshot.

    TaskFlow supplies open tasks, active leases, in-flight effects and closed
    historical cards. Releases/pilots/branches/main handoff are merged from an
    optional ``extra`` snapshot (fixed input for isolated tests).
    """

    def __init__(
        self,
        taskflow: Any,
        project: str,
        roadmap: str,
        *,
        rev: int = 1,
        phase: str = "P6",
        extra: ExitWorldSnapshot | None = None,
        include_closed: bool = True,
    ) -> None:
        self.taskflow = taskflow
        self.project = project
        self.roadmap = roadmap
        self.rev = rev
        self.phase = phase
        self.extra = extra
        self.include_closed = include_closed

    def snapshot(self, roadmap: str, rev: int, phase: str) -> ExitWorldSnapshot:
        now = utc_now()
        tasks = [t for t in self.taskflow.tasks() if getattr(t, "project", None) == self.project]
        responsibilities: list[ResponsibilityItem] = []
        rights: list[ExecutionRight] = []
        effects: list[InFlightEffect] = []
        legacy: list[LegacyCardRecord] = []
        for task in tasks:
            revision = int(getattr(task, "rev", 0) or 0) + 1
            evidence_refs = tuple(getattr(task, "evidence_refs", ()) or ())
            obligations = tuple(getattr(task, "obligations", ()) or ())
            if getattr(task, "open", True):
                result = getattr(task, "result", None)
                pending = result == "accepted"
                responsibilities.append(
                    ResponsibilityItem(
                        item_id=task.task_id,
                        title=getattr(task, "title", "") or task.task_id,
                        owner=getattr(task, "owner", "worker") or "worker",
                        status="open",
                        next_action=getattr(task, "next_action", "") or (
                            "补核验收依据与结束条件" if pending else "execute"
                        ),
                        impact="；".join(obligations) or ("已验收待核" if pending else ""),
                        has_obligation=bool(obligations),
                        details={"open": True, "original_result": result, "obligations": obligations},
                        evidence_refs=evidence_refs,
                        revision=revision,
                    )
                )
            elif self.include_closed:
                close = getattr(task, "close", None)
                close_category = str(getattr(close, "category", "") or "").upper()
                successor = (
                    getattr(task, "superseded_by", None)
                    or getattr(task, "successor", None)
                    or (getattr(close, "successor", None) if close else None)
                )
                close_evidence = tuple(getattr(close, "evidence_refs", ()) or ()) if close else ()
                close_reason = str(
                    (getattr(close, "close_reason", None) or getattr(close, "failure_reason", None) or "")
                    if close
                    else ""
                )
                result_text = str(getattr(task, "result", "") or "")
                rejection_reason = str(getattr(task, "rejection_reason", "") or "")
                original = str(getattr(close, "original_result", "") or result_text)
                is_rejected = close_category == "FINAL_REJECTED" or (
                    close_category != "FINAL_ACCEPTED"
                    and original in {"rejected", "rework"}
                )
                is_superseded = bool(successor) or close_category == "SUPERSEDED"
                if is_superseded:
                    original_result = "superseded"
                    replacement_verified = bool(
                        successor
                        and close is not None
                        and close_category in {"SUPERSEDED", "TRANSFERRED"}
                        and (close_evidence or close_reason)
                    )
                    legacy.append(
                        LegacyCardRecord(
                            card_id=task.task_id,
                            title=getattr(task, "title", "") or task.task_id,
                            owner=getattr(task, "owner", "manager") or "manager",
                            original_result=original_result,
                            successor=successor,
                            successor_owner=None,
                            replacement_verified=replacement_verified,
                            verification_basis=close_reason,
                            reason=close_reason,
                            evidence_refs=tuple(evidence_refs) + close_evidence,
                            rejected=False,
                            impact="；".join(obligations),
                            next_action=getattr(task, "next_action", "") or "",
                            revision=revision,
                        )
                    )
                elif is_rejected:
                    rejected_closed = close is not None and close_category == "FINAL_REJECTED"
                    rejected_open = task.open is False and not close
                    has_obligation = bool(obligations) or rejected_open
                    legacy.append(
                        LegacyCardRecord(
                            card_id=task.task_id,
                            title=getattr(task, "title", "") or task.task_id,
                            owner=getattr(task, "owner", "manager") or "manager",
                            original_result="rejected",
                            successor=successor,
                            reason=close_reason or rejection_reason,
                            rejected=True,
                            formal_disposition=rejected_closed,
                            rejection_resolved=rejected_closed and close is not None and not rejected_open,
                            rework_pending=original == "rework" or bool(obligations),
                            has_obligation=has_obligation,
                            impact="；".join(obligations) or getattr(task, "title", ""),
                            next_action=getattr(task, "next_action", "") or "处理未决拒绝",
                            evidence_refs=tuple(evidence_refs) + close_evidence,
                            revision=revision,
                        )
                    )
                else:
                    original_result = original or "closed"
                    legacy.append(
                        LegacyCardRecord(
                            card_id=task.task_id,
                            title=getattr(task, "title", "") or task.task_id,
                            owner=getattr(task, "owner", "manager") or "manager",
                            original_result=original_result,
                            reason=close_reason,
                            evidence_refs=tuple(evidence_refs) + close_evidence,
                            revision=revision,
                            has_obligation=bool(obligations),
                            rework_pending=False,
                        )
                    )
            lease = getattr(task, "current_lease", None)
            if lease is not None:
                expires_at = getattr(lease, "expires_at", None)
                active = (
                    getattr(lease, "revoked", False) is not True
                    and (expires_at is None or expires_at > now)
                )
                rights.append(
                    ExecutionRight(
                        right_id=f"lease:{getattr(lease, 'lease_id', task.task_id)}",
                        title=f"{task.task_id} 执行租约",
                        owner=getattr(lease, "owner", "worker") or "worker",
                        kind="lease",
                        task_ref=task.task_id,
                        active=active,
                        revoked=getattr(lease, "revoked", False) is True,
                        revoked_reason=getattr(lease, "revoked_reason", None),
                        expires_at=expires_at,
                        scope=getattr(lease, "scope_digest", "") or "",
                        revision=revision,
                    )
                )
            for effect in getattr(task, "in_flight", ()) or ():
                raw_status = str(getattr(effect, "status", "unknown") or "unknown").lower()
                verified = getattr(effect, "verified", False) is True
                if raw_status in {"confirmed", "drained"} and verified:
                    mapped = raw_status
                elif raw_status in {"unknown", "unverified", "pending"} or not verified:
                    mapped = "unknown"
                else:
                    mapped = "confirmed" if verified else "unknown"
                effects.append(
                    InFlightEffect(
                        effect_id=f"{task.task_id}:{getattr(effect, 'effect_id', 'effect')}",
                        title=getattr(effect, "description", "") or "in-flight effect",
                        owner=getattr(task, "owner", "worker") or "worker",
                        reference=task.task_id,
                        status=mapped,
                        description=getattr(effect, "description", "") or "",
                        revision=revision,
                    )
                )
        extra = self.extra
        release_manifest_missing = extra.release_manifest_missing if extra else False
        external_facts: tuple[ExternalFact, ...] = extra.external_facts if extra else ()
        releases: tuple[ReleaseRecord, ...] = extra.releases if extra else ()
        pilots: tuple[PilotRecord, ...] = extra.pilots if extra else ()
        branches: tuple[MaintenanceBranch, ...] = extra.branches if extra else ()
        evidence: tuple[EvidenceRecord, ...] = extra.evidence if extra else ()
        main_handoff = extra.main_handoff if extra else None
        delivered: tuple[DeliveredOutcome, ...] = extra.delivered if extra else ()
        if extra:
            responsibilities.extend(extra.responsibilities)
            legacy.extend(extra.legacy_cards)
            rights.extend(extra.execution_rights)
            effects.extend(extra.in_flight_effects)
        source_recommendations: tuple[str, ...] = ()
        try:
            views = self.taskflow.views()
            recs = views.recommendations(self.project)
            tf_recs = tuple(
                str(r.get("task_id") or r.get("title") or r)
                for r in recs
            )
        except Exception:  # pragma: no cover - defensive for projection failures
            tf_recs = ()
        extra_recs = tuple(self.extra.recommendations) if self.extra else ()
        source_recommendations = tuple(
            dict.fromkeys(tuple(tf_recs) + extra_recs)
        )
        watermark = extra.watermark if extra else None
        current_phase = extra.current_phase if extra and extra.current_phase else phase
        authorized_user = extra.authorized_user if extra else None
        return ExitWorldSnapshot(
            project=self.project,
            roadmap=roadmap,
            rev=rev,
            phase=phase,
            watermark=watermark,
            current_phase=current_phase,
            responsibilities=tuple(responsibilities),
            legacy_cards=tuple(legacy),
            pilots=pilots,
            execution_rights=tuple(rights),
            in_flight_effects=tuple(effects),
            branches=branches,
            releases=releases,
            evidence=evidence,
            external_facts=external_facts,
            main_handoff=main_handoff,
            delivered=delivered,
            recommendations=source_recommendations,
            release_manifest_missing=release_manifest_missing,
            authorized_user=authorized_user,
            details=dict(extra.details) if extra else {},
        )


__all__ = [
    "DispositionPort",
    "ExitFactsSource",
    "InMemorySnapshotPort",
    "LocalDispositionPort",
    "SnapshotPort",
    "StateStoreSnapshotPort",
    "StaticFactsSource",
    "TaskFlowFactsSource",
    "WatermarkingFactsSource",
    "iso",
]

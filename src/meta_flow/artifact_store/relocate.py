"""Relocate：单件归档与按需定位切换（SPEC-R5-BLOB）。

- archive：先核源，再写指定目标并完整读回核验后登记；保留本地原件；
  不处理其他对象，不自动重传或删除。
- switch：切换已有后端时只按需核目标对象，不搬数据；目标缺失或配置已变
  时保持未核，不套用旧核验。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .config import backend_fingerprint
from .errors import (
    CONFLICT,
    DENIED,
    INVALID_ARGUMENT,
    MISSING,
    NOT_CONFIGURED,
    STALE,
    TIMEOUT,
    UNAVAILABLE,
    ArtifactError,
)
from .models import RelocateResult
from .refs import (
    canonical_object_key,
    normalize_digest,
    validate_operation_id,
    validate_relative_key,
)


class _RelocateMixin:
    """Relocate 与操作号查证。"""

    def relocate(
        self,
        evidence_id: str,
        expected_location_rev: int,
        target: Any,
        operation_id: str,
        *,
        actor: str | None = None,
        purpose: str | None = None,
        timeout: float | None = None,
    ) -> RelocateResult:
        ev_id = self._selector(evidence_id)
        self._authorize("relocate", actor=actor, purpose=purpose, evidence_id=ev_id)
        op_id = validate_operation_id(operation_id)
        expected_rev = self._require_nonnegative_int(
            expected_location_rev, "expected_location_rev"
        )
        target_shape = self._parse_relocate_target(target)
        effective_timeout = self._effective_timeout(timeout)
        config = self._load_config()
        with self._lock_index() as index:
            record = index["evidence"].get(ev_id)
            if not isinstance(record, Mapping):
                raise ArtifactError(
                    MISSING,
                    "未找到证据引用或元数据",
                    rule="evidence_not_found",
                    alternative="核对逻辑引用或从契约导入元数据后再定位；不跨项目搜索。",
                    details={"evidenceId": ev_id},
                )
            metadata = self._contract_view(record)
            _, digest_hex = normalize_digest(metadata["digest"])
            default_key = canonical_object_key(ev_id, digest_hex)
            target_key = target_shape["key"] or default_key
            target_canon = {
                "backend": target_shape["backend"],
                "mode": target_shape["mode"],
                "key": target_key,
            }
            mode = target_canon["mode"]
            target_fp = backend_fingerprint(config, target_canon["backend"])
            op = index["operations"].get(op_id)
            if isinstance(op, Mapping):
                self._check_operation_match(
                    op, ev_id=ev_id, expected_rev=expected_rev, target=target_canon, op_id=op_id
                )
                if op.get("status") in ("archived", "switched"):
                    receipt = op.get("receipt")
                    if not isinstance(receipt, Mapping):
                        raise ArtifactError(
                            "STATE_INVALID",
                            "已完成操作号缺少回执",
                            rule="operation_receipt_missing",
                            alternative="隔离本地索引并核对；不要重复提交。",
                            details={"operationId": op_id, "evidenceId": ev_id},
                        )
                    return self._relocate_result_from_dict(receipt)
                if target_fp is None or op.get("configFingerprint") != target_fp:
                    op_dict = index["operations"][op_id]
                    op_dict["status"] = "stale_config"
                    op_dict["message"] = "目标后端本机配置已变，先前操作保持未核，未登记成功。"
                    op_dict["updatedAt"] = self._now()
                    self._save_index(index)
                    raise ArtifactError(
                        STALE,
                        "目标后端本机配置已变，先前操作保持未核",
                        rule="target_config_changed",
                        alternative=(
                            "核对本机目标配置后使用新的 operationId 重新发起；"
                            "目标未核前不自动重传、不切换位置。"
                        ),
                        details={"operationId": op_id, "evidenceId": ev_id},
                    )
                if int(record.get("locationRev", 0)) != expected_rev:
                    raise ArtifactError(
                        STALE,
                        "证据位置修订已变化",
                        rule="location_rev_stale",
                        alternative="读取当前 locationRev 后重新发起 Relocate；不覆盖并发变更。",
                        details={
                            "evidenceId": ev_id,
                            "expectedLocationRev": expected_rev,
                            "currentLocationRev": int(record.get("locationRev", 0)),
                        },
                    )
            else:
                if target_canon["backend"] == "s3" and config.s3 is None:
                    raise ArtifactError(
                        NOT_CONFIGURED,
                        "本机未配置该项目的 S3 兼容归档",
                        rule="s3_not_configured",
                        alternative="完成本机项目配置后重新发起；本地原件与无关任务继续。",
                        details={"evidenceId": ev_id},
                    )
                if target_fp is None:
                    raise ArtifactError(
                        NOT_CONFIGURED,
                        "目标后端本机配置不可用",
                        rule="target_not_configured",
                        alternative="完成本机目标配置后重新发起；不自动改用其他位置。",
                        details={"evidenceId": ev_id, "backend": target_canon["backend"]},
                    )
                if int(record.get("locationRev", 0)) != expected_rev:
                    raise ArtifactError(
                        STALE,
                        "证据位置修订已过期",
                        rule="location_rev_stale",
                        alternative="读取当前 locationRev 后重新发起 Relocate；不覆盖并发变更。",
                        details={
                            "evidenceId": ev_id,
                            "expectedLocationRev": expected_rev,
                            "currentLocationRev": int(record.get("locationRev", 0)),
                        },
                    )
                primary = record.get("primaryLocation")
                same_location = (
                    isinstance(primary, Mapping)
                    and primary.get("backend") == target_canon["backend"]
                    and primary.get("key") == target_canon["key"]
                    and primary.get("configFingerprint") == target_fp
                )
                if same_location:
                    rule = (
                        "archive_target_same_as_primary"
                        if mode == "archive"
                        else "switch_target_same_as_primary"
                    )
                    raise ArtifactError(
                        INVALID_ARGUMENT,
                        "目标位置与当前主要位置相同",
                        rule=rule,
                        alternative="选择不同后端或不同项目内相对键；配置变化后可重新按需核验。",
                        details={"evidenceId": ev_id, "operationId": op_id},
                    )
                now = self._now()
                intent = {
                    "operationId": op_id,
                    "kind": "relocate",
                    "project": self.project,
                    "evidenceId": ev_id,
                    "expectedLocationRev": expected_rev,
                    "target": dict(target_canon),
                    "configFingerprint": target_fp,
                    "status": "intent",
                    "createdAt": now,
                    "updatedAt": now,
                    "message": None,
                    "receipt": None,
                }
                index["operations"][op_id] = intent
                self._save_index(index)
                self._fault("relocate_after_intent")
            if mode == "archive":
                return self._relocate_archive(
                    index,
                    record,
                    metadata=metadata,
                    config=config,
                    target_canon=target_canon,
                    target_fp=target_fp,
                    expected_rev=expected_rev,
                    op_id=op_id,
                    ev_id=ev_id,
                    timeout=effective_timeout,
                )
            return self._relocate_switch(
                index,
                record,
                metadata=metadata,
                config=config,
                target_canon=target_canon,
                target_fp=target_fp,
                expected_rev=expected_rev,
                op_id=op_id,
                ev_id=ev_id,
                timeout=effective_timeout,
            )

    def _relocate_archive(
        self,
        index: dict[str, Any],
        record: Mapping[str, Any],
        *,
        metadata: Mapping[str, Any],
        config: Any,
        target_canon: Mapping[str, Any],
        target_fp: str,
        expected_rev: int,
        op_id: str,
        ev_id: str,
        timeout: float,
    ) -> RelocateResult:
        primary = record.get("primaryLocation")
        if not isinstance(primary, Mapping) or not primary.get("backend") or not primary.get("key"):
            raise ArtifactError(
                MISSING,
                "证据尚未登记可解析的源位置",
                rule="location_missing",
                alternative="补件后 Repair 重核或登记源位置后再归档；未核源前不写目标。",
                details={"evidenceId": ev_id},
            )
        source_backend_name = str(primary["backend"])
        source_key = str(primary["key"])
        source_backend = self._backend_for(
            config, primary, timeout=timeout, evidence_id=ev_id
        )
        source_data = self._invoke(
            ev_id,
            source_backend_name,
            "read",
            source_backend.get,
            source_key,
            timeout=timeout,
        )
        self._verify_bytes(source_data, metadata, context="归档源对象")
        source_fp = backend_fingerprint(config, source_backend_name)
        target_backend = self._backend_for(
            config,
            {"backend": target_canon["backend"], "key": target_canon["key"]},
            timeout=timeout,
            evidence_id=ev_id,
        )
        target_key = str(target_canon["key"])
        reused_target = False
        existing_target = self._try_target_get(
            target_backend,
            backend_name=str(target_canon["backend"]),
            key=target_key,
            timeout=timeout,
            evidence_id=ev_id,
            op_id=op_id,
        )
        if existing_target is not None:
            self._verify_target_or_conflict(
                existing_target,
                metadata,
                op_id=op_id,
                context="目标位置既有对象",
            )
            reused_target = True
        else:
            self._fault("relocate_before_write")
            self._invoke(
                ev_id,
                str(target_canon["backend"]),
                "write",
                target_backend.put,
                target_key,
                source_data,
                timeout=timeout,
            )
            self._fault("relocate_after_write")
            readback = self._invoke(
                ev_id,
                str(target_canon["backend"]),
                "read",
                target_backend.get,
                target_key,
                timeout=timeout,
            )
            self._verify_target_or_conflict(
                readback,
                metadata,
                op_id=op_id,
                context="目标写入读回对象",
            )
        if int(record.get("locationRev", 0)) != expected_rev:
            raise ArtifactError(
                STALE,
                "证据位置修订在归档期间变化",
                rule="location_rev_stale",
                alternative="重新读取当前 locationRev 后发起新的操作号；不覆盖并发变更。",
                details={
                    "evidenceId": ev_id,
                    "expectedLocationRev": expected_rev,
                    "currentLocationRev": int(record.get("locationRev", 0)),
                },
            )
        now = self._now()
        new_location_rev = int(record.get("locationRev", 0)) + 1
        record_dict = index["evidence"][ev_id]
        if source_fp is not None:
            record_dict["primaryLocation"] = {
                "backend": source_backend_name,
                "key": source_key,
                "configFingerprint": source_fp,
            }
        locations = record_dict.setdefault("locations", [])
        if not isinstance(locations, list):
            locations = []
            record_dict["locations"] = locations
        locations.append(
            {
                "backend": target_canon["backend"],
                "key": target_key,
                "role": "archive",
                "configFingerprint": target_fp,
                "verifiedAt": now,
                "locationRev": new_location_rev,
            }
        )
        record_dict["locationRev"] = new_location_rev
        record_dict["status"] = "verified"
        record_dict["verifiedAt"] = now
        record_dict["verified"] = {
            "at": now,
            "backend": source_backend_name,
            "key": source_key,
            "configFingerprint": source_fp,
            "locationRev": new_location_rev,
        }
        record_dict["pendingLocation"] = None
        record_dict["rev"] = int(record_dict.get("rev", 0)) + 1
        record_dict["updatedAt"] = now
        index["rev"] = int(index["rev"]) + 1
        primary_view = self._primary_view(record_dict)
        result = RelocateResult(
            operation_id=op_id,
            evidence_id=ev_id,
            project=self.project,
            mode="archive",
            target={"backend": target_canon["backend"], "key": target_key},
            status="archived",
            verified_at=now,
            location_rev=new_location_rev,
            index_rev=int(index["rev"]),
            primary_location=primary_view,
            reused_target=reused_target,
            message=(
                "源对象已核验，指定目标已完整读回核验并登记；本地原件保留，"
                "未处理其他对象，未自动重传或删除。"
            ),
        )
        op_dict = index["operations"][op_id]
        op_dict["status"] = "archived"
        op_dict["message"] = result.message
        op_dict["receipt"] = result.to_dict()
        op_dict["updatedAt"] = now
        self._save_index(index)
        return result

    def _relocate_switch(
        self,
        index: dict[str, Any],
        record: Mapping[str, Any],
        *,
        metadata: Mapping[str, Any],
        config: Any,
        target_canon: Mapping[str, Any],
        target_fp: str,
        expected_rev: int,
        op_id: str,
        ev_id: str,
        timeout: float,
    ) -> RelocateResult:
        target_backend_name = str(target_canon["backend"])
        target_key = str(target_canon["key"])
        target_backend = self._backend_for(
            config,
            {"backend": target_backend_name, "key": target_key},
            timeout=timeout,
            evidence_id=ev_id,
        )
        try:
            data = self._invoke(
                ev_id,
                target_backend_name,
                "read",
                target_backend.get,
                target_key,
                timeout=timeout,
            )
        except ArtifactError as exc:
            if exc.code == MISSING:
                self._record_unverified_switch(
                    index,
                    ev_id=ev_id,
                    op_id=op_id,
                    target_canon=target_canon,
                    target_fp=target_fp,
                    reason="目标位置缺失，切换保持未核",
                )
                raise ArtifactError(
                    MISSING,
                    "目标位置缺失，切换保持未核",
                    rule="switch_target_missing",
                    alternative=(
                        "用户同步或补件至目标位置后按同一 operationId 重试核验；"
                        "未核前不切换、不搬数据。"
                    ),
                    details={"evidenceId": ev_id, "operationId": op_id},
                ) from exc
            if exc.code in (TIMEOUT, UNAVAILABLE, DENIED):
                op_dict = index["operations"][op_id]
                op_dict["status"] = "unverified"
                op_dict["message"] = "目标位置不可访问，切换保持未核。"
                op_dict["updatedAt"] = self._now()
                self._save_index(index)
            raise
        try:
            self._verify_bytes(data, metadata, context="切换目标对象")
        except ArtifactError as exc:
            if exc.code == CONFLICT:
                self._record_unverified_switch(
                    index,
                    ev_id=ev_id,
                    op_id=op_id,
                    target_canon=target_canon,
                    target_fp=target_fp,
                    reason="目标内容冲突，切换保持未核",
                )
                conflict_details = {
                    "evidenceId": ev_id,
                    "operationId": op_id,
                }
                for key in ("expectedDigest", "actualDigest", "expectedSize", "actualSize"):
                    if key in exc.details:
                        conflict_details[key] = exc.details[key]
                raise ArtifactError(
                    CONFLICT,
                    "目标对象内容与引用摘要或长度不符，切换保持未核",
                    rule="switch_target_conflict",
                    alternative=(
                        "核对目标映射或补件后按同一 operationId 重试；"
                        "不得套用旧核验结果或旧配置的成功记录。"
                    ),
                    details=conflict_details,
                ) from exc
            raise
        if int(record.get("locationRev", 0)) != expected_rev:
            raise ArtifactError(
                STALE,
                "证据位置修订在切换核验期间变化",
                rule="location_rev_stale",
                alternative="重新读取当前 locationRev 后发起新的操作号；不覆盖并发变更。",
                details={
                    "evidenceId": ev_id,
                    "expectedLocationRev": expected_rev,
                    "currentLocationRev": int(record.get("locationRev", 0)),
                },
            )
        now = self._now()
        new_location_rev = int(record.get("locationRev", 0)) + 1
        record_dict = index["evidence"][ev_id]
        old_primary = record_dict.get("primaryLocation")
        locations = record_dict.setdefault("locations", [])
        if not isinstance(locations, list):
            locations = []
            record_dict["locations"] = locations
        if isinstance(old_primary, Mapping):
            locations.append(
                {
                    "backend": old_primary.get("backend"),
                    "key": old_primary.get("key"),
                    "role": "previous",
                    "configFingerprint": old_primary.get("configFingerprint"),
                    "verifiedAt": record_dict.get("verifiedAt"),
                    "locationRev": int(record.get("locationRev", 0)),
                }
            )
        new_primary = {
            "backend": target_backend_name,
            "key": target_key,
            "configFingerprint": target_fp,
        }
        locations.append(
            {
                "backend": target_backend_name,
                "key": target_key,
                "role": "primary",
                "configFingerprint": target_fp,
                "verifiedAt": now,
                "locationRev": new_location_rev,
            }
        )
        record_dict["primaryLocation"] = new_primary
        record_dict["locationRev"] = new_location_rev
        record_dict["status"] = "verified"
        record_dict["verifiedAt"] = now
        record_dict["verified"] = {
            "at": now,
            "backend": target_backend_name,
            "key": target_key,
            "configFingerprint": target_fp,
            "locationRev": new_location_rev,
        }
        record_dict["pendingLocation"] = None
        record_dict["rev"] = int(record_dict.get("rev", 0)) + 1
        record_dict["updatedAt"] = now
        index["rev"] = int(index["rev"]) + 1
        result = RelocateResult(
            operation_id=op_id,
            evidence_id=ev_id,
            project=self.project,
            mode="switch",
            target={"backend": target_backend_name, "key": target_key},
            status="switched",
            verified_at=now,
            location_rev=new_location_rev,
            index_rev=int(index["rev"]),
            primary_location={"backend": target_backend_name, "key": target_key},
            reused_target=True,
            message=(
                "已按需完整核验目标对象并登记切换；未搬数据，保留各位置原件，"
                "未处理其他对象，未自动同步或删除。"
            ),
        )
        op_dict = index["operations"][op_id]
        op_dict["status"] = "switched"
        op_dict["message"] = result.message
        op_dict["receipt"] = result.to_dict()
        op_dict["updatedAt"] = now
        self._save_index(index)
        return result

    def _record_unverified_switch(
        self,
        index: dict[str, Any],
        *,
        ev_id: str,
        op_id: str,
        target_canon: Mapping[str, Any],
        target_fp: str,
        reason: str,
    ) -> None:
        now = self._now()
        record_dict = index["evidence"][ev_id]
        record_dict["pendingLocation"] = {
            "backend": target_canon["backend"],
            "key": target_canon["key"],
            "configFingerprint": target_fp,
            "observedAt": now,
        }
        record_dict["rev"] = int(record_dict.get("rev", 0)) + 1
        record_dict["updatedAt"] = now
        index["rev"] = int(index["rev"]) + 1
        op_dict = index["operations"][op_id]
        op_dict["status"] = "unverified"
        op_dict["message"] = reason
        op_dict["updatedAt"] = now
        self._save_index(index)

    def _try_target_get(
        self,
        backend: Any,
        *,
        backend_name: str,
        key: str,
        timeout: float,
        evidence_id: str,
        op_id: str,
    ) -> bytes | None:
        try:
            return self._invoke(
                evidence_id, backend_name, "read", backend.get, key, timeout=timeout
            )
        except ArtifactError as exc:
            if exc.code == MISSING:
                return None
            raise ArtifactError(
                exc.code,
                exc.message,
                rule=exc.rule,
                alternative=exc.alternative,
                details={**exc.details, "operationId": op_id},
            ) from exc

    def _verify_target_or_conflict(
        self,
        data: bytes,
        metadata: Mapping[str, Any],
        *,
        op_id: str,
        context: str,
    ) -> None:
        try:
            self._verify_bytes(data, metadata, context=context)
        except ArtifactError as exc:
            if exc.code == CONFLICT:
                details = {
                    "evidenceId": str(metadata["evidenceId"]),
                    "operationId": op_id,
                }
                for key in ("expectedDigest", "actualDigest", "expectedSize", "actualSize"):
                    if key in exc.details:
                        details[key] = exc.details[key]
                raise ArtifactError(
                    CONFLICT,
                    "目标位置内容与引用不符，未覆盖且保持未核",
                    rule="target_content_mismatch",
                    alternative=(
                        "核对目标映射或同步原件；目标已有不同内容时不覆盖，"
                        "保持操作未核，不登记成功。"
                    ),
                    details=details,
                ) from exc
            raise

    @staticmethod
    def _parse_relocate_target(target: Any) -> dict[str, Any]:
        if not isinstance(target, Mapping):
            raise ArtifactError(
                INVALID_ARGUMENT,
                "target 必须是映射",
                rule="target_type",
                alternative="使用 {backend: 'local'|'s3', mode: 'archive'|'switch', key: 可选相对键}。",
            )
        unknown = sorted(set(target.keys()) - {"backend", "mode", "key"})
        if unknown:
            raise ArtifactError(
                INVALID_ARGUMENT,
                "target 含未知字段",
                rule="target_unknown_fields",
                alternative="仅使用 backend/mode/key；端点、桶与凭据只来自本机项目配置。",
                details={"fields": unknown},
            )
        backend = target.get("backend")
        if backend not in ("local", "s3"):
            raise ArtifactError(
                INVALID_ARGUMENT,
                "target.backend 不受支持",
                rule="target_backend",
                alternative="使用 local（本机 artifacts）或 s3（本机配置的可选归档）。",
            )
        mode = target.get("mode", "archive")
        if mode not in ("archive", "switch"):
            raise ArtifactError(
                INVALID_ARGUMENT,
                "target.mode 不受支持",
                rule="target_mode",
                alternative="使用 archive（写入指定目标并读回）或 switch（只按需核验目标不搬数据）。",
            )
        key = target.get("key")
        if key is not None:
            key = validate_relative_key(key)
        return {"backend": backend, "mode": mode, "key": key}

    @staticmethod
    def _check_operation_match(
        op: Mapping[str, Any],
        *,
        ev_id: str,
        expected_rev: int,
        target: Mapping[str, Any],
        op_id: str,
    ) -> None:
        if (
            op.get("kind") != "relocate"
            or op.get("evidenceId") != ev_id
            or op.get("expectedLocationRev") != expected_rev
            or op.get("target") != dict(target)
        ):
            raise ArtifactError(
                "IDEMPOTENCY_CONFLICT",
                "同一操作号被用于不同的单件定位操作",
                rule="operation_id_reused",
                alternative="使用新的操作号发起不同定位变更，或按原操作号查询原结果。",
                details={"operationId": op_id, "evidenceId": ev_id},
            )

    @staticmethod
    def _relocate_result_from_dict(data: Mapping[str, Any]) -> RelocateResult:
        primary = data.get("primaryLocation")
        target = data.get("target") or {}
        return RelocateResult(
            operation_id=str(data["operationId"]),
            evidence_id=str(data["evidenceId"]),
            project=str(data["project"]),
            mode=str(data["mode"]),
            target=dict(target),
            status=str(data["status"]),
            verified_at=str(data["verifiedAt"]),
            location_rev=int(data["locationRev"]),
            index_rev=int(data["indexRev"]),
            primary_location=dict(primary) if isinstance(primary, Mapping) else None,
            reused_target=bool(data.get("reusedTarget", False)),
            message=str(data.get("message", "")),
        )

    def operation_status(self, operation_id: str, *, actor: str | None = None) -> dict[str, Any]:
        op_id = validate_operation_id(operation_id)
        self._authorize("operation_status", actor=actor)
        index = self._load_index()
        op = index["operations"].get(op_id)
        if not isinstance(op, Mapping):
            raise ArtifactError(
                MISSING,
                "未找到该操作号",
                rule="operation_not_found",
                alternative="核对操作号；仅可查询本项目本机操作记录。",
                details={"operationId": op_id},
            )
        receipt = op.get("receipt")
        return {
            "operationId": op_id,
            "kind": op.get("kind"),
            "evidenceId": op.get("evidenceId"),
            "project": op.get("project"),
            "mode": (op.get("target") or {}).get("mode") if isinstance(op.get("target"), Mapping) else None,
            "target": dict(op.get("target") or {}),
            "status": op.get("status"),
            "expectedLocationRev": op.get("expectedLocationRev"),
            "message": op.get("message"),
            "receipt": dict(receipt) if isinstance(receipt, Mapping) else None,
            "createdAt": op.get("createdAt"),
            "updatedAt": op.get("updatedAt"),
        }

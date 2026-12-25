"""Stage / Attach 与契约元数据导入导出（SPEC-R5-BLOB）。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .config import backend_fingerprint
from .errors import (
    CONFLICT,
    CROSS_PROJECT,
    DENIED,
    IDEMPOTENCY_CONFLICT,
    INVALID_ARGUMENT,
    LIMIT_EXCEEDED,
    MISSING,
    STALE,
    STATE_INVALID,
    ArtifactError,
)
from .models import (
    AttachResult,
    MetadataImportResult,
    Policy,
    StageResult,
    contract_metadata_view,
    validate_metadata_record,
)
from .refs import (
    normalize_digest,
    validate_evidence_id,
    validate_project_id,
    validate_request_id,
)


class _StageAttachMixin:
    """Stage：本地受限暂存；Attach：读回核对后关联并登记 pending/verified。"""

    # ---- Stage ----------------------------------------------------------

    def stage(
        self,
        project: str,
        candidate: str,
        digest: str,
        size: int,
        media: str,
        policy: Any = None,
        *,
        data: Any = None,
        source: Any = None,
        request_id: str | None = None,
    ) -> StageResult:
        pol = Policy.coerce(policy)
        project_value = validate_project_id(project)
        if project_value != self.project:
            raise ArtifactError(
                CROSS_PROJECT,
                "Stage 项目与当前项目绑定不一致",
                rule="cross_project_stage",
                alternative="切换到对应项目绑定后再提交；禁止跨项目写入。",
            )
        candidate_hint = candidate if isinstance(candidate, str) else None
        self._authorize("stage", actor=pol.actor, purpose=pol.purpose, candidate=candidate_hint, project=project_value)
        candidate_value = self._validate_text_field(candidate, "candidate", max_length=256)
        media_value = self._validate_text_field(media, "media", max_length=255)
        summary_value = self._validate_text_field(
            pol.summary if pol.summary is not None else "", "summary", max_length=4096, allow_empty=True
        )
        digest_canon, digest_hex = normalize_digest(digest)
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise ArtifactError(
                INVALID_ARGUMENT,
                "size 必须是非负整数",
                rule="size_format",
                alternative="提供对象字节长度。",
            )
        request_value = validate_request_id(request_id) if request_id is not None else None
        explicit_id = (
            validate_evidence_id(pol.evidence_id) if pol.evidence_id is not None else None
        )
        if pol.timeout is not None:
            self._effective_timeout(pol.timeout)
        if pol.max_bytes is not None:
            if isinstance(pol.max_bytes, bool) or not isinstance(pol.max_bytes, int) or pol.max_bytes < 0:
                raise ArtifactError(
                    INVALID_ARGUMENT,
                    "policy.max_bytes 必须是非负整数",
                    rule="policy_max_bytes",
                    alternative="提供非负整数上限。",
                )
            max_bytes = pol.max_bytes
        else:
            max_bytes = self._max_stage_bytes
        if size > max_bytes:
            raise ArtifactError(
                LIMIT_EXCEEDED,
                "对象长度超过策略上限",
                rule="max_bytes_exceeded",
                alternative="调整 policy 上限或拆分对象后重试；不写入不受限对象。",
                details={"expectedSize": size, "maxBytes": max_bytes},
            )
        if pol.allowed_media is not None and media_value not in pol.allowed_media:
            raise ArtifactError(
                DENIED,
                "媒体类型不在策略允许范围内",
                rule="media_not_allowed",
                alternative="调整 policy.allowed_media 或转换格式后重试。",
                details={"media": media_value},
            )
        if data is not None and source is not None:
            raise ArtifactError(
                INVALID_ARGUMENT,
                "Stage 需要且仅接受 data 或 source 之一",
                rule="source_required",
                alternative="传入 data 字节或 source 本地文件路径；不能同时提供。",
            )
        if data is None and source is None and request_value is None:
            raise ArtifactError(
                INVALID_ARGUMENT,
                "Stage 需要 data 或 source",
                rule="source_required",
                alternative="传入 data 字节或 source 本地文件路径；按请求号查询原结果时可不传。",
            )
        config = self._load_config()
        local_backend = self._local_backend(config)
        upload_id = self._new_upload_id(request_value)
        stage_params = {
            "project": project_value,
            "candidate": candidate_value,
            "digest": digest_canon,
            "size": size,
            "media": media_value,
            "summary": summary_value,
            "requestedEvidenceId": explicit_id,
        }
        with self._lock_index() as index:
            replay = self._lookup_stage_replay(index, request_value, upload_id)
            if replay is not None:
                self._check_stage_params(replay, stage_params, request_id=request_value)
                if data is not None or source is not None:
                    self._verify_source_content(
                        data,
                        source,
                        digest_hex=digest_hex,
                        size=size,
                        candidate=candidate_value,
                    )
                return self._stage_result(replay, int(index["rev"]), request_value)
        if data is None and source is None:
            raise ArtifactError(
                INVALID_ARGUMENT,
                "未找到原请求号结果，且未提供 data 或 source",
                rule="source_required",
                alternative="提供 data 字节或 source 本地文件路径后重新 Stage。",
            )
        staged_key = f"_staging/{upload_id}.obj"
        reuse = False
        if self._staging_exists(local_backend, staged_key):
            existing_hex, existing_size = self._invoke(
                None, "local", "read", local_backend.hash_file, staged_key, allow_staging=True
            )
            if existing_size == size and existing_hex == digest_hex:
                reuse = True
            else:
                self._cleanup_staging_candidate(local_backend, staged_key)
        if not reuse:
            chunks = self._source_chunks(data, source)
            try:
                temp_key, actual_hex, actual_size = self._invoke(
                    None,
                    "local",
                    "write",
                    local_backend.stage_stream,
                    staged_key,
                    chunks,
                    limit=size,
                )
            except ArtifactError as exc:
                if exc.rule == "size_mismatch":
                    raise ArtifactError(
                        CONFLICT,
                        "对象长度超过声明长度",
                        rule="size_mismatch",
                        alternative="核对提交长度与摘要后重新 Stage；未登记任何证据。",
                        details={"candidate": candidate_value, "expectedSize": size},
                    ) from exc
                raise
            if actual_size != size:
                self._cleanup_staging_candidate(local_backend, temp_key)
                raise ArtifactError(
                    CONFLICT,
                    "对象长度与声明不符",
                    rule="size_mismatch",
                    alternative="核对提交长度与摘要后重新 Stage；未登记任何证据。",
                    details={"candidate": candidate_value, "expectedSize": size, "actualSize": actual_size},
                )
            if actual_hex != digest_hex:
                self._cleanup_staging_candidate(local_backend, temp_key)
                raise ArtifactError(
                    CONFLICT,
                    "对象摘要与声明不符",
                    rule="digest_mismatch",
                    alternative="核对原件与摘要后重新 Stage；未登记任何证据。",
                    details={
                        "candidate": candidate_value,
                        "expectedDigest": digest_canon,
                        "actualDigest": f"sha256:{actual_hex}",
                    },
                )
            self._fault("stage_after_write")
            self._invoke(
                None, "local", "write", local_backend.commit_stage, temp_key, staged_key
            )
        self._fault("stage_before_record")
        with self._lock_index() as index:
            replay = self._lookup_stage_replay(index, request_value, upload_id)
            if replay is not None:
                self._check_stage_params(replay, stage_params, request_id=request_value)
                self._verify_source_content(
                    data,
                    source,
                    digest_hex=digest_hex,
                    size=size,
                    candidate=candidate_value,
                )
                return self._stage_result(replay, int(index["rev"]), request_value)
            planned = self._allocate_evidence_id(
                index,
                explicit_id,
                upload_id=upload_id,
                project=project_value,
                candidate=candidate_value,
                digest=digest_canon,
                size=size,
                media=media_value,
                summary=summary_value,
            )
            created_at = self._now()
            record = {
                "uploadId": upload_id,
                "project": project_value,
                "candidate": candidate_value,
                "digest": digest_canon,
                "digestHex": digest_hex,
                "size": size,
                "media": media_value,
                "summary": summary_value,
                "stagedKey": staged_key,
                "requestedEvidenceId": explicit_id,
                "plannedEvidenceId": planned,
                "status": "staged",
                "requestId": request_value,
                "createdAt": created_at,
                "updatedAt": created_at,
            }
            index["uploads"][upload_id] = record
            if request_value is not None:
                index["requests"][f"stage:{request_value}"] = {
                    "kind": "stage",
                    "uploadId": upload_id,
                }
            self._save_index(index)
            result = self._stage_result(record, int(index["rev"]), request_value)
            return result

    def _lookup_stage_replay(
        self, index: Mapping[str, Any], request_id: str | None, upload_id: str
    ) -> Mapping[str, Any] | None:
        if request_id is not None:
            request = index["requests"].get(f"stage:{request_id}")
            if isinstance(request, Mapping):
                existing = index["uploads"].get(request.get("uploadId"))
                if isinstance(existing, Mapping):
                    return existing
                raise ArtifactError(
                    STATE_INVALID,
                    "请求号记录缺少对应上传记录",
                    rule="request_upload_missing",
                    alternative="隔离本地索引并核对；不要静默覆盖。",
                    details={"requestId": request_id},
                )
        existing_upload = index["uploads"].get(upload_id)
        if isinstance(existing_upload, Mapping):
            return existing_upload
        return None

    def _check_stage_params(
        self,
        upload: Mapping[str, Any],
        params: Mapping[str, Any],
        *,
        request_id: str | None,
    ) -> None:
        mismatched = [
            field for field in params if upload.get(field) != params[field]
        ]
        if mismatched:
            raise ArtifactError(
                IDEMPOTENCY_CONFLICT,
                "同一请求号或上传被用于不同参数",
                rule="request_reused_with_different_params",
                alternative="同一请求号只回放原结果；不同内容请使用新请求号重新 Stage。",
                details={
                    "uploadId": upload.get("uploadId"),
                    "requestId": request_id,
                    "fields": mismatched,
                },
            )

    @staticmethod
    def _stage_result(
        upload: Mapping[str, Any], index_rev: int, request_id: str | None
    ) -> StageResult:
        return StageResult(
            upload_id=str(upload["uploadId"]),
            project=str(upload["project"]),
            candidate=str(upload["candidate"]),
            digest=str(upload["digest"]),
            size=int(upload["size"]),
            media=str(upload["media"]),
            summary=str(upload.get("summary") or ""),
            status="staged",
            created_at=str(upload["createdAt"]),
            request_id=request_id,
            index_rev=index_rev,
        )

    def _allocate_evidence_id(
        self,
        index: dict[str, Any],
        explicit_id: str | None,
        *,
        upload_id: str,
        project: str,
        candidate: str,
        digest: str,
        size: int,
        media: str,
        summary: str,
    ) -> str:
        uploads = index["uploads"]
        evidence = index["evidence"]

        def check_existing(ev_id: str) -> str:
            existing = evidence.get(ev_id)
            if isinstance(existing, Mapping):
                if existing.get("status") == "verified":
                    raise ArtifactError(
                        CONFLICT,
                        "证据 ID 已存在且已核验，不能覆盖",
                        rule="evidence_already_verified",
                        alternative="新内容请使用新的证据 ID；原结论与核验记录保留。",
                        details={"evidenceId": ev_id},
                    )
                self._check_existing_pending_metadata(
                    existing,
                    evidence_id=ev_id,
                    project=project,
                    candidate=candidate,
                    digest=digest,
                    size=size,
                    media=media,
                    summary=summary,
                )
            for existing_upload in uploads.values():
                if (
                    isinstance(existing_upload, Mapping)
                    and existing_upload.get("uploadId") != upload_id
                    and existing_upload.get("plannedEvidenceId") == ev_id
                ):
                    raise ArtifactError(
                        CONFLICT,
                        "证据 ID 已被其他提交占用",
                        rule="evidence_id_in_use",
                        alternative="使用新的证据 ID，或完成原提交后重放原 uploadId。",
                        details={"evidenceId": ev_id},
                    )
            return ev_id

        if explicit_id is not None:
            return check_existing(explicit_id)
        seq = int(index.get("nextEvidenceSeq", 1))
        while True:
            candidate_id = f"e{seq}"
            seq += 1
            if candidate_id in evidence:
                continue
            if any(
                isinstance(item, Mapping)
                and item.get("plannedEvidenceId") == candidate_id
                and item.get("uploadId") != upload_id
                for item in uploads.values()
            ):
                continue
            index["nextEvidenceSeq"] = seq
            return candidate_id

    # ---- Attach ---------------------------------------------------------

    def attach(
        self,
        upload_id: str,
        object_version: str,
        expected_rev: int,
        *,
        actor: str | None = None,
    ) -> AttachResult:
        if not isinstance(upload_id, str) or not upload_id.strip() or len(upload_id) > 128 or "\x00" in upload_id:
            raise ArtifactError(
                INVALID_ARGUMENT,
                "uploadId 不合法",
                rule="upload_id_format",
                alternative="使用 Stage 返回的 uploadId。",
            )
        if (
            not isinstance(object_version, str)
            or not object_version.strip()
            or len(object_version) > 128
            or "\x00" in object_version
        ):
            raise ArtifactError(
                INVALID_ARGUMENT,
                "objectVersion 不合法",
                rule="object_version_format",
                alternative="提供非空对象版本标识（最长 128 字符）。",
            )
        expected = self._require_nonnegative_int(expected_rev, "expected_rev")
        self._authorize("attach", actor=actor)
        with self._lock_index() as index:
            upload = index["uploads"].get(upload_id)
            if not isinstance(upload, Mapping):
                raise ArtifactError(
                    MISSING,
                    "未找到暂存提交",
                    rule="upload_not_found",
                    alternative="核对 uploadId，或按原请求号重新 Stage；不在其他项目或历史中查找。",
                    details={"uploadId": upload_id},
                )
            evidence_id = str(upload["plannedEvidenceId"])
            self._authorize(
                "attach",
                actor=actor,
                candidate=str(upload["candidate"]),
                evidence_id=evidence_id,
            )
            status = upload.get("status")
            if status == "attached":
                info = upload.get("attachInfo")
                if not isinstance(info, Mapping):
                    raise ArtifactError(
                        STATE_INVALID,
                        "已关联提交缺少关联记录",
                        rule="upload_attach_info_missing",
                        alternative="隔离本地索引并核对；不要重复提交。",
                        details={"uploadId": upload_id, "evidenceId": evidence_id},
                    )
                if info.get("objectVersion") != object_version or info.get("expectedRev") != expected:
                    raise ArtifactError(
                        IDEMPOTENCY_CONFLICT,
                        "该提交已关联，重试参数不一致",
                        rule="upload_already_attached",
                        alternative="按首次 Attach 的对象版本与 expectedRev 重试，或重新 Stage 新对象。",
                        details={"uploadId": upload_id, "evidenceId": evidence_id},
                    )
                receipt = upload.get("attachResult")
                if isinstance(receipt, Mapping):
                    return AttachResult.from_dict(receipt)
                raise ArtifactError(
                    STATE_INVALID,
                    "已关联提交缺少回执",
                    rule="upload_attach_result_missing",
                    alternative="隔离本地索引并核对；不要重复提交。",
                    details={"uploadId": upload_id, "evidenceId": evidence_id},
                )

            resume_pending = False
            if status == "pending":
                info = upload.get("attachInfo")
                if not isinstance(info, Mapping):
                    raise ArtifactError(
                        STATE_INVALID,
                        "待证提交缺少关联记录",
                        rule="upload_attach_info_missing",
                        alternative="隔离本地索引并核对。",
                        details={"uploadId": upload_id, "evidenceId": evidence_id},
                    )
                if info.get("objectVersion") not in (None, object_version) or info.get("expectedRev") not in (
                    None,
                    expected,
                ):
                    raise ArtifactError(
                        IDEMPOTENCY_CONFLICT,
                        "待证提交重试参数不一致",
                        rule="pending_attach_params_mismatch",
                        alternative="按原对象版本与 expectedRev 重试，或重新 Stage 新对象。",
                        details={"uploadId": upload_id, "evidenceId": evidence_id},
                    )
                resume_pending = True
            elif status != "staged":
                raise ArtifactError(
                    STATE_INVALID,
                    "提交状态未知",
                    rule="upload_status_invalid",
                    alternative="隔离本地索引并核对；不要静默改写。",
                    details={"uploadId": upload_id},
                )
            elif expected != int(index["rev"]):
                raise ArtifactError(
                    STALE,
                    "Attach 的 expectedRev 已过期",
                    rule="stale_rev",
                    alternative="读取当前 revision 后重新提交 Attach；不覆盖并发变更。",
                    details={
                        "expectedRev": expected,
                        "currentRev": int(index["rev"]),
                        "evidenceId": evidence_id,
                    },
                )

            record = index["evidence"].get(evidence_id)
            if isinstance(record, Mapping):
                self._check_existing_pending_metadata(
                    record,
                    evidence_id=evidence_id,
                    project=str(upload["project"]),
                    candidate=str(upload["candidate"]),
                    digest=str(upload["digest"]),
                    size=int(upload["size"]),
                    media=str(upload["media"]),
                    summary=str(upload.get("summary") or ""),
                )
                if record.get("status") == "verified":
                    if not resume_pending:
                        raise ArtifactError(
                            CONFLICT,
                            "证据 ID 已存在且已核验，不能覆盖",
                            rule="evidence_already_verified",
                            alternative="新内容请使用新的证据 ID；原结论保留。",
                            details={"evidenceId": evidence_id},
                        )
                    result = self._attach_result_from_record(
                        index,
                        record,
                        object_version=object_version,
                        upload_id=upload_id,
                        message="原对象已核验，重试关联完成。",
                    )
                    upload_dict = index["uploads"][upload_id]
                    upload_dict["status"] = "attached"
                    upload_dict["evidenceId"] = evidence_id
                    upload_dict["attachInfo"] = {
                        "objectVersion": object_version,
                        "expectedRev": expected,
                        "evidenceId": evidence_id,
                    }
                    upload_dict["attachResult"] = result.to_dict()
                    upload_dict["updatedAt"] = self._now()
                    self._save_index(index)
                    return result
                existing_obj_version = record.get("objectVersion")
                if existing_obj_version is not None and existing_obj_version != object_version:
                    raise ArtifactError(
                        CONFLICT,
                        "对象版本与待证记录不一致",
                        rule="object_version_mismatch",
                        alternative="核对原对象版本，或使用新的证据 ID 提交。",
                        details={
                            "evidenceId": evidence_id,
                            "expectedObjectVersion": existing_obj_version,
                            "actualObjectVersion": object_version,
                        },
                    )

            config = self._load_config()
            local_backend = self._local_backend(config)
            have_bytes = self._prepare_attach_bytes(
                evidence_id, upload, local_backend
            )
            now = self._now()
            if not have_bytes:
                if resume_pending:
                    assert isinstance(record, Mapping)
                    return AttachResult(
                        evidence_id=evidence_id,
                        project=self.project,
                        status="pending",
                        verified_at=None,
                        metadata=self._contract_view(record),
                        location=self._primary_view(record),
                        location_rev=int(record.get("locationRev", 0)),
                        index_rev=int(index["rev"]),
                        object_version=object_version,
                        message="字节尚未就绪，仍为 pending；补齐原件后按同一上传重试 Attach 或 Repair 重核。",
                        upload_id=upload_id,
                    )
                key = self._canonical_key(evidence_id, str(upload["digestHex"]))
                if isinstance(record, Mapping):
                    metadata = self._contract_view(record)
                    pending_record = record
                else:
                    fp = backend_fingerprint(config, "local")
                    metadata = self._metadata_from_upload(upload, evidence_id)
                    pending_record = {
                        "metadata": metadata,
                        "status": "pending",
                        "rev": 1,
                        "locationRev": 0,
                        "primaryLocation": {
                            "backend": "local",
                            "key": key,
                            "configFingerprint": fp,
                        },
                        "verified": None,
                        "verifiedAt": None,
                        "locations": [],
                        "repairs": [],
                        "pendingLocation": None,
                        "objectVersion": None,
                        "createdAt": now,
                        "updatedAt": now,
                        "source": "attach",
                    }
                    index["evidence"][evidence_id] = pending_record
                    index["rev"] = int(index["rev"]) + 1
                upload_dict = index["uploads"][upload_id]
                upload_dict["status"] = "pending"
                upload_dict["evidenceId"] = evidence_id
                upload_dict["attachInfo"] = {
                    "objectVersion": object_version,
                    "expectedRev": expected,
                    "evidenceId": evidence_id,
                }
                upload_dict["updatedAt"] = now
                self._save_index(index)
                return AttachResult(
                    evidence_id=evidence_id,
                    project=self.project,
                    status="pending",
                    verified_at=None,
                    metadata=metadata,
                    location=self._primary_view(pending_record),
                    location_rev=int(pending_record.get("locationRev", 0)),
                    index_rev=int(index["rev"]),
                    object_version=object_version,
                    message="字节尚未就绪，已记 pending；补齐原件后按同一上传重试 Attach 或 Repair 重核。",
                    upload_id=upload_id,
                )

            self._fault("attach_before_record")
            key = self._canonical_key(evidence_id, str(upload["digestHex"]))
            fp = backend_fingerprint(config, "local")
            if isinstance(record, Mapping):
                record_dict = record
                new_location_rev = int(record_dict.get("locationRev", 0)) + 1
                record_dict["status"] = "verified"
                record_dict["locationRev"] = new_location_rev
                record_dict["verifiedAt"] = now
                record_dict["primaryLocation"] = {
                    "backend": "local",
                    "key": key,
                    "configFingerprint": fp,
                }
                record_dict["verified"] = {
                    "at": now,
                    "backend": "local",
                    "key": key,
                    "configFingerprint": fp,
                    "locationRev": new_location_rev,
                }
                record_dict["objectVersion"] = object_version
                record_dict["pendingLocation"] = None
                locations = record_dict.setdefault("locations", [])
                if not isinstance(locations, list):
                    locations = []
                    record_dict["locations"] = locations
                locations.append(
                    {
                        "backend": "local",
                        "key": key,
                        "role": "primary",
                        "configFingerprint": fp,
                        "verifiedAt": now,
                        "locationRev": new_location_rev,
                    }
                )
                record_dict["rev"] = int(record_dict.get("rev", 0)) + 1
                record_dict["updatedAt"] = now
                record_final = record_dict
            else:
                metadata = self._metadata_from_upload(upload, evidence_id)
                record_final = {
                    "metadata": metadata,
                    "status": "verified",
                    "rev": 1,
                    "locationRev": 1,
                    "primaryLocation": {
                        "backend": "local",
                        "key": key,
                        "configFingerprint": fp,
                    },
                    "verified": {
                        "at": now,
                        "backend": "local",
                        "key": key,
                        "configFingerprint": fp,
                        "locationRev": 1,
                    },
                    "verifiedAt": now,
                    "locations": [
                        {
                            "backend": "local",
                            "key": key,
                            "role": "primary",
                            "configFingerprint": fp,
                            "verifiedAt": now,
                            "locationRev": 1,
                        }
                    ],
                    "repairs": [],
                    "pendingLocation": None,
                    "objectVersion": object_version,
                    "createdAt": now,
                    "updatedAt": now,
                    "source": "attach",
                }
                index["evidence"][evidence_id] = record_final
            index["rev"] = int(index["rev"]) + 1
            upload_dict = index["uploads"][upload_id]
            upload_dict["status"] = "attached"
            upload_dict["evidenceId"] = evidence_id
            upload_dict["attachInfo"] = {
                "objectVersion": object_version,
                "expectedRev": expected,
                "evidenceId": evidence_id,
            }
            upload_dict["updatedAt"] = now
            result = self._attach_result_from_record(
                index,
                record_final,
                object_version=object_version,
                upload_id=upload_id,
                message="读回核对长度与摘要后关联成功；本地已核可用于相应门。",
            )
            upload_dict["attachResult"] = result.to_dict()
            self._save_index(index)
            return result

    def _prepare_attach_bytes(
        self, evidence_id: str, upload: Mapping[str, Any], local_backend: Any
    ) -> bool:
        expected_digest = str(upload["digest"])
        expected_hex = str(upload["digestHex"])
        expected_size = int(upload["size"])
        staged_key = str(upload["stagedKey"])
        final_key = self._canonical_key(evidence_id, expected_hex)
        existing_final = self._try_get_local_object(evidence_id, local_backend, final_key)
        if existing_final is not None:
            self._verify_claim_bytes(
                evidence_id, existing_final, expected_digest, expected_size, context="既有正式对象"
            )
            if self._staging_exists(local_backend, staged_key):
                self._cleanup_staging_candidate(local_backend, staged_key)
            return True
        if not self._staging_exists(local_backend, staged_key):
            return False
        actual_hex, actual_size = self._invoke(
            evidence_id,
            "local",
            "read",
            local_backend.hash_file,
            staged_key,
            allow_staging=True,
        )
        if actual_size != expected_size or actual_hex != expected_hex:
            raise ArtifactError(
                CONFLICT,
                "暂存对象与声明摘要或长度不符",
                rule="staged_content_mismatch",
                alternative="该对象未关联；重新 Stage 新对象并保留原结论。",
                details={
                    "evidenceId": evidence_id,
                    "expectedDigest": expected_digest,
                    "actualDigest": f"sha256:{actual_hex}",
                    "expectedSize": expected_size,
                    "actualSize": actual_size,
                },
            )
        try:
            self._invoke(
                evidence_id,
                "local",
                "write",
                local_backend.promote_staging,
                staged_key,
                final_key,
            )
        except ArtifactError as exc:
            if exc.rule == "target_exists":
                raced = self._try_get_local_object(evidence_id, local_backend, final_key)
                if raced is None:
                    raise
                self._verify_claim_bytes(
                    evidence_id, raced, expected_digest, expected_size, context="既有正式对象"
                )
                return True
            raise
        self._fault("attach_after_promote")
        readback = self._try_get_local_object(evidence_id, local_backend, final_key)
        if readback is None:
            raise ArtifactError(
                MISSING,
                "对象提升后不可读",
                rule="readback_missing",
                alternative="核对本机存储后按同一 uploadId 重试 Attach；不重复提交。",
                details={"evidenceId": evidence_id},
            )
        self._verify_claim_bytes(
            evidence_id, readback, expected_digest, expected_size, context="读回对象"
        )
        return True

    def _attach_result_from_record(
        self,
        index: Mapping[str, Any],
        record: Mapping[str, Any],
        *,
        object_version: str,
        upload_id: str,
        message: str,
    ) -> AttachResult:
        metadata = self._contract_view(record)
        return AttachResult(
            evidence_id=str(metadata["evidenceId"]),
            project=self.project,
            status="verified",
            verified_at=record.get("verifiedAt"),
            metadata=metadata,
            location=self._primary_view(record),
            location_rev=int(record.get("locationRev", 0)),
            index_rev=int(index["rev"]),
            object_version=object_version,
            message=message,
            upload_id=upload_id,
        )

    # ---- 契约元数据与修订 -------------------------------------------------

    def import_metadata(self, record: Mapping[str, Any], *, actor: str | None = None) -> MetadataImportResult:
        self._authorize("import_metadata", actor=actor)
        meta = validate_metadata_record(record)
        if meta["project"] != self.project:
            raise ArtifactError(
                CROSS_PROJECT,
                "导入的证据元数据属于其他项目",
                rule="metadata_project_mismatch",
                alternative="按正确的本机项目绑定导入；禁止跨项目采用元数据或原件。",
                details={"evidenceId": meta["evidenceId"]},
            )
        evidence_id = meta["evidenceId"]
        with self._lock_index() as index:
            existing = index["evidence"].get(evidence_id)
            if isinstance(existing, Mapping):
                existing_meta = self._contract_view(existing)
                if existing_meta != meta:
                    raise ArtifactError(
                        CONFLICT,
                        "同一证据 ID 的元数据内容不一致",
                        rule="same_id_different_content",
                        alternative="隔离冲突记录并人工核对；保留原结论，不覆盖。",
                        details={"evidenceId": evidence_id},
                    )
                return MetadataImportResult(
                    evidence_id=evidence_id,
                    project=self.project,
                    status=str(existing.get("status", "pending")),
                    created=False,
                    index_rev=int(index["rev"]),
                    metadata=existing_meta,
                )
            config = self._load_config()
            fp = backend_fingerprint(config, "local")
            _, digest_hex = normalize_digest(meta["digest"])
            key = self._canonical_key(evidence_id, digest_hex)
            now = self._now()
            new_record = {
                "metadata": meta,
                "status": "pending",
                "rev": 1,
                "locationRev": 0,
                "primaryLocation": {
                    "backend": "local",
                    "key": key,
                    "configFingerprint": fp,
                },
                "verified": None,
                "verifiedAt": None,
                "locations": [],
                "repairs": [],
                "pendingLocation": None,
                "objectVersion": None,
                "createdAt": now,
                "updatedAt": now,
                "source": "import_metadata",
            }
            index["evidence"][evidence_id] = new_record
            index["rev"] = int(index["rev"]) + 1
            self._save_index(index)
            return MetadataImportResult(
                evidence_id=evidence_id,
                project=self.project,
                status="pending",
                created=True,
                index_rev=int(index["rev"]),
                metadata=contract_metadata_view(meta),
            )

    def contract_metadata(
        self,
        evidence_id: str,
        *,
        actor: str | None = None,
        purpose: str | None = None,
    ) -> dict[str, Any]:
        ev_id = self._selector(evidence_id)
        self._authorize("contract_metadata", actor=actor, purpose=purpose, evidence_id=ev_id)
        index = self._load_index()
        record = index["evidence"].get(ev_id)
        if not isinstance(record, Mapping):
            raise ArtifactError(
                MISSING,
                "未找到证据引用或元数据",
                rule="evidence_not_found",
                alternative="核对逻辑引用，或从契约导入该证据的 7 字段元数据后重试。",
                details={"evidenceId": ev_id},
            )
        return self._contract_view(record)

    def revision(self) -> int:
        return int(self._load_index()["rev"])

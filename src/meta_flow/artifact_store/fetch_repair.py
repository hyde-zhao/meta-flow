"""Fetch / Repair / 逻辑引用解析与缺件局部阻断（SPEC-R5-BLOB）。"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .config import backend_fingerprint
from .errors import (
    CONFLICT,
    CROSS_PROJECT,
    DENIED,
    INVALID_ARGUMENT,
    MISSING,
    NOT_CONFIGURED,
    TIMEOUT,
    UNAVAILABLE,
    WRITE_FAILED,
    ArtifactError,
)
from .models import (
    FetchResult,
    PreflightReport,
    ReferenceStatus,
    RepairResult,
)
from .refs import (
    REF_SCHEME,
    canonical_object_key,
    format_ref,
    normalize_digest,
    normalize_range,
    parse_ref,
    validate_evidence_id,
    validate_relative_key,
)
from .runtime import VerificationStatus


class _FetchRepairMixin:
    """编号 1–5 的可观察行为：元数据/原件读取、单件补件核验、依赖预检。"""

    # ---- Fetch ----------------------------------------------------------

    def fetch(
        self,
        evidence_id: str,
        range: Any = None,
        purpose: str | None = None,
        *,
        actor: str | None = None,
        timeout: float | None = None,
    ) -> FetchResult:
        ev_id = self._selector(evidence_id)
        self._authorize("fetch", actor=actor, purpose=purpose, evidence_id=ev_id, require_purpose=True)
        index = self._load_index()
        record = index["evidence"].get(ev_id)
        if not isinstance(record, Mapping):
            raise ArtifactError(
                MISSING,
                "未找到证据引用或元数据",
                rule="evidence_not_found",
                alternative="核对逻辑引用，或从契约导入该证据的 7 字段元数据后重试；禁止跨项目或历史搜索。",
                details={"evidenceId": ev_id},
            )
        metadata = self._contract_view(record)
        mode, bounds = normalize_range(range, int(metadata["size"]))
        config = self._load_config()
        primary = record.get("primaryLocation")
        location_view = self._primary_view(record)
        location_rev = int(record.get("locationRev", 0))
        if mode == "metadata":
            status = self._verification_status(record, config)
            return FetchResult(
                evidence_id=ev_id,
                project=self.project,
                mode="metadata",
                metadata=metadata,
                data=None,
                range=None,
                verified=status.verified,
                verified_at=status.verified_at,
                reason=status.reason,
                message=status.message,
                location=location_view,
                location_rev=location_rev,
            )
        if not isinstance(primary, Mapping) or not primary.get("key") or not primary.get("backend"):
            raise ArtifactError(
                MISSING,
                "证据尚未登记可解析位置",
                rule="location_missing",
                alternative="补件后 Repair 重核，或登记可核位置后重试；缺证不得判通过。",
                details={"evidenceId": ev_id},
            )
        effective_timeout = self._effective_timeout(timeout)
        backend_name = str(primary["backend"])
        backend = self._backend_for(
            config, primary, timeout=effective_timeout, evidence_id=ev_id
        )
        key = str(primary["key"])
        if mode == "full":
            data = self._invoke(
                ev_id,
                backend_name,
                "read",
                backend.get,
                key,
                timeout=effective_timeout,
            )
            self._verify_bytes(data, metadata, context="对象")
            now = self._now()
            return FetchResult(
                evidence_id=ev_id,
                project=self.project,
                mode="full",
                metadata=metadata,
                data=data,
                range=None,
                verified=True,
                verified_at=now,
                reason=None,
                message="内容与引用摘要和长度相符；本次按当前地址核验通过。",
                location=location_view,
                location_rev=location_rev,
            )
        assert bounds is not None
        start, end = bounds
        actual_size = self._invoke(
            ev_id,
            backend_name,
            "read",
            backend.size,
            key,
            timeout=effective_timeout,
        )
        if actual_size != int(metadata["size"]):
            raise ArtifactError(
                CONFLICT,
                "对象长度与引用不符",
                rule="size_mismatch",
                alternative="核对映射或补件后重核；缺证不得判通过，不覆盖原结论。",
                details={
                    "evidenceId": ev_id,
                    "expectedSize": int(metadata["size"]),
                    "actualSize": actual_size,
                },
            )
        data = self._invoke(
            ev_id,
            backend_name,
            "read",
            backend.get_range,
            key,
            start,
            end,
            timeout=effective_timeout,
        )
        if len(data) != end - start:
            raise ArtifactError(
                CONFLICT,
                "区间读取长度不完整",
                rule="short_read",
                alternative="重试完整读取或按引用重新核验；区间结果不构成完整验证。",
                details={"evidenceId": ev_id, "expectedSize": end - start, "actualSize": len(data)},
            )
        return FetchResult(
            evidence_id=ev_id,
            project=self.project,
            mode="range",
            metadata=metadata,
            data=data,
            range=(start, end),
            verified=False,
            verified_at=None,
            reason="partial_range_not_verified",
            message="区间读取不构成完整验证；需要门禁依据时请完整 Fetch 或 Repair 复核摘要。",
            location=location_view,
            location_rev=location_rev,
        )

    # ---- Repair ---------------------------------------------------------

    def repair(
        self,
        evidence_id: str,
        supplied_object: Any,
        *,
        actor: str | None = None,
        purpose: str | None = None,
        install: bool = True,
        timeout: float | None = None,
    ) -> RepairResult:
        ev_id = self._selector(evidence_id)
        self._authorize("repair", actor=actor, purpose=purpose, evidence_id=ev_id)
        if not isinstance(install, bool):
            raise ArtifactError(
                INVALID_ARGUMENT,
                "install 必须是布尔值",
                rule="install_type",
                alternative="使用 True 或 False。",
            )
        index = self._load_index()
        record = index["evidence"].get(ev_id)
        if not isinstance(record, Mapping):
            raise ArtifactError(
                MISSING,
                "未找到证据引用或元数据，无法核验补给对象",
                rule="evidence_not_found",
                alternative="先核对逻辑引用或从契约导入证据元数据，再提供同引用的单个原件。",
                details={"evidenceId": ev_id},
            )
        metadata = self._contract_view(record)
        config = self._load_config()
        local_backend = self._local_backend(config)
        effective_timeout = self._effective_timeout(timeout)
        data, source_kind = self._read_supplied_object(
            supplied_object, metadata, config, effective_timeout, ev_id
        )
        self._verify_bytes(data, metadata, context="补给对象")
        self._fault("repair_after_verify")
        _, digest_hex = normalize_digest(metadata["digest"])
        final_key = canonical_object_key(ev_id, digest_hex)
        fp = backend_fingerprint(config, "local")
        installed = False
        install_error: ArtifactError | None = None
        if install:
            existing = self._try_get_local_object(ev_id, local_backend, final_key)
            needs_write = True
            if existing is not None:
                try:
                    self._verify_bytes(existing, metadata, context="本机既有对象")
                    needs_write = False
                    installed = True
                except ArtifactError as exc:
                    if exc.code != CONFLICT:
                        raise
                    needs_write = True
            if needs_write:
                try:
                    self._invoke(
                        ev_id, "local", "write", local_backend.put, final_key, data, timeout=None
                    )
                    stored = self._invoke(
                        ev_id, "local", "read", local_backend.get, final_key, timeout=None
                    )
                    self._verify_bytes(stored, metadata, context="本机落盘对象")
                    installed = True
                except ArtifactError as exc:
                    if exc.code == WRITE_FAILED:
                        install_error = exc
                        installed = False
                    else:
                        raise
        if installed:
            self._fault("repair_after_install")
        with self._lock_index() as locked_index:
            locked_record = locked_index["evidence"].get(ev_id)
            if not isinstance(locked_record, Mapping):
                raise ArtifactError(
                    MISSING,
                    "证据记录在核验期间缺失",
                    rule="evidence_not_found",
                    alternative="重新核对引用后重试；不覆盖并发变更。",
                    details={"evidenceId": ev_id},
                )
            if self._contract_view(locked_record) != metadata:
                raise ArtifactError(
                    CONFLICT,
                    "证据元数据在核验期间变化",
                    rule="metadata_changed",
                    alternative="重新读取当前引用后重试；不覆盖并发修改。",
                    details={"evidenceId": ev_id},
                )
            now = self._now()
            repairs = locked_record.get("repairs")
            if not isinstance(repairs, list):
                repairs = []
                locked_record["repairs"] = repairs
            if installed:
                primary = locked_record.get("primaryLocation")
                location_changed = not (
                    isinstance(primary, Mapping)
                    and primary.get("backend") == "local"
                    and primary.get("key") == final_key
                    and primary.get("configFingerprint") == fp
                )
                needs_location_bump = (
                    location_changed
                    or int(locked_record.get("locationRev", 0)) == 0
                    or locked_record.get("status") != "verified"
                )
                if needs_location_bump:
                    new_location_rev = int(locked_record.get("locationRev", 0)) + 1
                    locked_record["locationRev"] = new_location_rev
                    locked_record["primaryLocation"] = {
                        "backend": "local",
                        "key": final_key,
                        "configFingerprint": fp,
                    }
                    locations = locked_record.setdefault("locations", [])
                    if not isinstance(locations, list):
                        locations = []
                        locked_record["locations"] = locations
                    locations.append(
                        {
                            "backend": "local",
                            "key": final_key,
                            "role": "primary",
                            "configFingerprint": fp,
                            "verifiedAt": now,
                            "locationRev": new_location_rev,
                        }
                    )
                else:
                    new_location_rev = int(locked_record.get("locationRev", 0))
                locked_record["status"] = "verified"
                locked_record["verifiedAt"] = now
                locked_record["verified"] = {
                    "at": now,
                    "backend": "local",
                    "key": final_key,
                    "configFingerprint": fp,
                    "locationRev": new_location_rev,
                }
                locked_record["pendingLocation"] = None
                repairs.append(
                    {
                        "at": now,
                        "result": "verified",
                        "installed": True,
                        "digest": metadata["digest"],
                        "size": metadata["size"],
                        "actor": actor if actor is not None else self.actor,
                        "source": source_kind,
                    }
                )
                locked_record["rev"] = int(locked_record.get("rev", 0)) + 1
                locked_record["updatedAt"] = now
                locked_index["rev"] = int(locked_index["rev"]) + 1
                result_status = "verified"
                result_kind = "verified"
                location_view = {"backend": "local", "key": final_key}
                location_rev = new_location_rev
                message = "补给对象长度与摘要相符，已记录本次核验结果。"
            else:
                result_kind = "verified_not_installed"
                result_status = "verified_not_installed"
                if install_error is not None:
                    message = (
                        "补给对象内容已核实，但本机 artifacts 目录不可写，未落盘；"
                        "修复目录后可重试 Repair；不影响已核验结论。"
                    )
                else:
                    message = "补给对象内容已核实，按请求未落盘；需要本机可用时请安装后重试。"
                repairs.append(
                    {
                        "at": now,
                        "result": result_kind,
                        "installed": False,
                        "digest": metadata["digest"],
                        "size": metadata["size"],
                        "actor": actor if actor is not None else self.actor,
                        "source": source_kind,
                    }
                )
                locked_record["rev"] = int(locked_record.get("rev", 0)) + 1
                locked_record["updatedAt"] = now
                locked_index["rev"] = int(locked_index["rev"]) + 1
                location_view = self._primary_view(locked_record)
                location_rev = int(locked_record.get("locationRev", 0))
            result = RepairResult(
                evidence_id=ev_id,
                project=self.project,
                status=result_status,
                verified_at=now,
                metadata=metadata,
                installed=installed,
                location=location_view,
                location_rev=location_rev,
                index_rev=int(locked_index["rev"]),
                message=message,
                result=result_kind,
            )
            self._save_index(locked_index)
            return result

    def _read_supplied_object(
        self,
        supplied_object: Any,
        metadata: Mapping[str, Any],
        config: Any,
        timeout: float,
        evidence_id: str,
    ) -> tuple[bytes, str]:
        if isinstance(supplied_object, (bytes, bytearray, memoryview)):
            return bytes(supplied_object), "bytes"
        if isinstance(supplied_object, (str, Path)):
            return self._read_user_path(supplied_object, metadata), "path"
        if not isinstance(supplied_object, Mapping):
            raise ArtifactError(
                INVALID_ARGUMENT,
                "suppliedObject 必须是路径、字节或描述映射",
                rule="supplied_object_type",
                alternative="传入本地文件路径、bytes，或 {path/data/bytes} / {backend,key} 映射。",
                details={"evidenceId": evidence_id},
            )
        allowed = {
            "path",
            "data",
            "bytes",
            "backend",
            "key",
            "project",
            "candidate",
            "media",
            "size",
            "digest",
        }
        unknown = sorted(set(supplied_object.keys()) - allowed)
        if unknown:
            raise ArtifactError(
                INVALID_ARGUMENT,
                "suppliedObject 含未知字段",
                rule="supplied_object_fields",
                alternative="使用 path/data/bytes 或 backend+key，可附 project/candidate/size/digest/media 核验声明。",
                details={"fields": unknown, "evidenceId": evidence_id},
            )
        self._check_supplied_claims(supplied_object, metadata, evidence_id)
        has_backend = "backend" in supplied_object or "key" in supplied_object
        has_path = "path" in supplied_object
        both_data = "data" in supplied_object and "bytes" in supplied_object
        has_data = ("data" in supplied_object) or ("bytes" in supplied_object)
        active = sum(1 for flag in (has_backend, has_path, has_data) if flag)
        if both_data or active != 1:
            raise ArtifactError(
                INVALID_ARGUMENT,
                "补给对象必须且只能提供一种来源",
                rule="supplied_source_required",
                alternative="提供 path、data/bytes 或 backend+key 中的一种，不混用。",
                details={"evidenceId": evidence_id},
            )
        if has_path:
            return self._read_user_path(supplied_object["path"], metadata), "path"
        if has_data:
            payload = supplied_object["data"] if "data" in supplied_object else supplied_object["bytes"]
            if not isinstance(payload, (bytes, bytearray, memoryview)):
                raise ArtifactError(
                    INVALID_ARGUMENT,
                    "补给 data/bytes 必须是字节",
                    rule="supplied_data_type",
                    alternative="传入 bytes/bytearray/memoryview。",
                    details={"evidenceId": evidence_id},
                )
            return bytes(payload), "bytes"
        if "backend" not in supplied_object or "key" not in supplied_object:
            raise ArtifactError(
                INVALID_ARGUMENT,
                "backend 与 key 必须同时提供",
                rule="supplied_backend_key",
                alternative="提供 {backend: 'local'|'s3', key: '<evidenceId>/<digest>'}。",
                details={"evidenceId": evidence_id},
            )
        backend_name = supplied_object["backend"]
        if backend_name not in ("local", "s3"):
            raise ArtifactError(
                INVALID_ARGUMENT,
                "未知存储后端",
                rule="unknown_backend",
                alternative="仅支持 local 或 s3 归档位置。",
                details={"evidenceId": evidence_id},
            )
        key = validate_relative_key(supplied_object["key"])
        if backend_name == "local":
            backend = self._local_backend(config)
        else:
            backend = self._s3_backend(config, timeout=timeout, evidence_id=evidence_id)
        try:
            data = self._invoke(
                evidence_id,
                backend_name,
                "read",
                backend.get,
                key,
                timeout=timeout,
            )
        except ArtifactError as exc:
            if exc.code == MISSING:
                raise ArtifactError(
                    MISSING,
                    "补给位置缺少对象原件",
                    rule="supplied_missing",
                    alternative="补件后重试 Repair；缺证不得判通过。",
                    details={"evidenceId": evidence_id, "backend": backend_name},
                ) from exc
            raise
        return data, "backend"

    def _check_supplied_claims(
        self,
        supplied: Mapping[str, Any],
        metadata: Mapping[str, Any],
        evidence_id: str,
    ) -> None:
        if "project" in supplied:
            project_claim = supplied["project"]
            if not isinstance(project_claim, str):
                raise ArtifactError(
                    INVALID_ARGUMENT,
                    "补给对象 project 声明必须是字符串",
                    rule="supplied_project_type",
                    alternative="提供当前项目 ID 的声明或省略。",
                    details={"evidenceId": evidence_id},
                )
            if project_claim != self.project:
                raise ArtifactError(
                    CROSS_PROJECT,
                    "补给对象所属项目与当前项目不一致",
                    rule="supplied_project_mismatch",
                    alternative="提供当前项目的原件，或切换到对应项目绑定；禁止跨项目采用。",
                    details={"evidenceId": evidence_id, "claimedProject": project_claim[:64]},
                )
        if "candidate" in supplied:
            candidate_claim = supplied["candidate"]
            if not isinstance(candidate_claim, str) or not candidate_claim.strip():
                raise ArtifactError(
                    INVALID_ARGUMENT,
                    "补给对象 candidate 声明必须是非空字符串",
                    rule="supplied_candidate_type",
                    alternative="提供候选标识或省略该声明。",
                    details={"evidenceId": evidence_id},
                )
            if candidate_claim != metadata["candidate"]:
                raise ArtifactError(
                    CONFLICT,
                    "补给对象候选与引用不一致",
                    rule="candidate_mismatch",
                    alternative="按原引用提供同候选字节；新候选请另建证据 ID 并保留原结论。",
                    details={
                        "evidenceId": evidence_id,
                        "expectedCandidate": metadata["candidate"],
                        "actualCandidate": candidate_claim[:256],
                    },
                )
        if "digest" in supplied:
            claimed_digest, _ = normalize_digest(supplied["digest"], rule="supplied_digest_format")
            if claimed_digest != metadata["digest"]:
                raise ArtifactError(
                    CONFLICT,
                    "补给对象摘要声明与引用不一致",
                    rule="supplied_digest_mismatch",
                    alternative="核对引用与原件；新内容请另建证据 ID（Stage/Attach），保留原结论。",
                    details={
                        "evidenceId": evidence_id,
                        "expectedDigest": metadata["digest"],
                        "actualDigest": claimed_digest,
                    },
                )
        if "size" in supplied:
            size_claim = supplied["size"]
            if isinstance(size_claim, bool) or not isinstance(size_claim, int) or size_claim < 0:
                raise ArtifactError(
                    INVALID_ARGUMENT,
                    "补给对象 size 声明必须是非负整数",
                    rule="supplied_size_type",
                    alternative="提供对象字节长度声明或省略。",
                    details={"evidenceId": evidence_id},
                )
            if size_claim != metadata["size"]:
                raise ArtifactError(
                    CONFLICT,
                    "补给对象长度声明与引用不一致",
                    rule="supplied_size_mismatch",
                    alternative="核对引用与原件；新内容请另建证据 ID，保留原结论。",
                    details={
                        "evidenceId": evidence_id,
                        "expectedSize": metadata["size"],
                        "actualSize": size_claim,
                    },
                )
        if "media" in supplied:
            media_claim = supplied["media"]
            if not isinstance(media_claim, str) or not media_claim.strip():
                raise ArtifactError(
                    INVALID_ARGUMENT,
                    "补给对象 media 声明必须是非空字符串",
                    rule="supplied_media_type",
                    alternative="提供媒体类型声明或省略。",
                    details={"evidenceId": evidence_id},
                )
            if media_claim != metadata["media"]:
                raise ArtifactError(
                    CONFLICT,
                    "补给对象媒体类型与引用不一致",
                    rule="supplied_media_mismatch",
                    alternative="按原引用提供同类型原件；新类型请另建证据 ID。",
                    details={"evidenceId": evidence_id, "actualMedia": media_claim[:255]},
                )

    def _read_user_path(self, path_value: Any, metadata: Mapping[str, Any]) -> bytes:
        if not isinstance(path_value, (str, Path)):
            raise ArtifactError(
                INVALID_ARGUMENT,
                "path 必须是本地文件路径",
                rule="supplied_path_type",
                alternative="提供单个可读文件路径。",
                details={"evidenceId": metadata["evidenceId"]},
            )
        path = Path(path_value).expanduser()
        expected_size = int(metadata["size"])
        try:
            if path.is_dir():
                raise ArtifactError(
                    INVALID_ARGUMENT,
                    "补给路径不是普通文件",
                    rule="supplied_not_file",
                    alternative="提供单个可读文件。",
                    details={"evidenceId": metadata["evidenceId"]},
                )
            with path.open("rb") as handle:
                data = handle.read(expected_size + 1)
        except ArtifactError:
            raise
        except FileNotFoundError as exc:
            raise ArtifactError(
                MISSING,
                "补给对象文件不存在",
                rule="supplied_missing",
                alternative="补件后重试 Repair；缺证不得判通过。",
                details={"evidenceId": metadata["evidenceId"]},
            ) from exc
        except PermissionError as exc:
            raise ArtifactError(
                UNAVAILABLE,
                "补给对象不可读",
                rule="supplied_unreadable",
                alternative="恢复文件可读或另备可读单件后重试。",
                details={"evidenceId": metadata["evidenceId"]},
            ) from exc
        except OSError as exc:
            raise ArtifactError(
                UNAVAILABLE,
                "补给对象不可读",
                rule="supplied_unreadable",
                alternative="恢复文件可读或另备可读单件后重试。",
                details={"evidenceId": metadata["evidenceId"]},
            ) from exc
        if len(data) > expected_size:
            raise ArtifactError(
                CONFLICT,
                "补给对象长度超过引用长度",
                rule="size_mismatch",
                alternative="核对原件；新内容另建证据 ID（Stage/Attach），保留原结论。",
                details={
                    "evidenceId": metadata["evidenceId"],
                    "expectedSize": expected_size,
                    "actualSizeAtLeast": expected_size + 1,
                },
            )
        if len(data) != expected_size:
            raise ArtifactError(
                CONFLICT,
                "补给对象长度与引用不符",
                rule="size_mismatch",
                alternative="核对原件或补件后重核；缺证不得判通过，不覆盖原结论。",
                details={
                    "evidenceId": metadata["evidenceId"],
                    "expectedSize": expected_size,
                    "actualSize": len(data),
                },
            )
        return data

    # ---- 逻辑引用解析、缺件局部阻断、状态视图 ------------------------------

    def resolve(
        self,
        reference: str,
        *,
        purpose: str | None = None,
        actor: str | None = None,
        verify: bool = True,
    ) -> ReferenceStatus:
        report = self.preflight([reference], purpose=purpose, actor=actor, verify=verify)
        return report.refs[0]

    def preflight(
        self,
        references: Any,
        *,
        purpose: str | None = None,
        actor: str | None = None,
        verify: bool = True,
    ) -> PreflightReport:
        if isinstance(references, (str, bytes)):
            items: list[Any] = [references]
        else:
            try:
                items = list(references)
            except TypeError as exc:
                raise ArtifactError(
                    INVALID_ARGUMENT,
                    "references 必须是引用列表或单个引用",
                    rule="references_type",
                    alternative="传入逻辑引用或证据 ID 列表。",
                ) from exc
        self._authorize("preflight", actor=actor, purpose=purpose, require_purpose=True)
        config = self._load_config()
        index = self._load_index()
        statuses: list[ReferenceStatus] = []
        for item in items:
            if isinstance(item, str) and item.startswith(REF_SCHEME):
                project, ev_id = parse_ref(item)
                ref_display = format_ref(project, ev_id)
                if project != self.project:
                    statuses.append(
                        ReferenceStatus(
                            ref=ref_display,
                            project=project,
                            evidence_id=ev_id,
                            usable=False,
                            reason="cross_project_rejected",
                            message="引用属于其他项目，当前项目绑定不得跨项目解析。",
                            alternative="切换到该项目绑定后再操作；禁止跨项目搜索。",
                            metadata=None,
                            verified_at=None,
                            location_rev=None,
                        )
                    )
                    continue
            else:
                ev_id = validate_evidence_id(item)
                project = self.project
                ref_display = format_ref(project, ev_id)
            self._authorize(
                "preflight",
                actor=actor,
                purpose=purpose,
                evidence_id=ev_id,
                require_purpose=True,
            )
            record = index["evidence"].get(ev_id)
            if not isinstance(record, Mapping):
                statuses.append(
                    ReferenceStatus(
                        ref=ref_display,
                        project=project,
                        evidence_id=ev_id,
                        usable=False,
                        reason="missing_metadata",
                        message="未找到证据元数据，无法核验。",
                        alternative="核对逻辑引用或从契约导入元数据（import_metadata）；缺证不得判通过。",
                        metadata=None,
                        verified_at=None,
                        location_rev=None,
                    )
                )
                continue
            metadata = self._contract_view(record)
            verification = self._verification_status(record, config, check_local=True)
            if verification.verified and verify:
                primary = record.get("primaryLocation")
                if not isinstance(primary, Mapping) or not primary.get("backend") or not primary.get("key"):
                    verification = VerificationStatus(
                        False, None, "original_unavailable", "原件不可用，未重新验证；历史结论保留。"
                    )
                else:
                    try:
                        effective_timeout = self._effective_timeout(None)
                        backend = self._backend_for(
                            config, primary, timeout=effective_timeout, evidence_id=ev_id
                        )
                        data = self._invoke(
                            ev_id,
                            str(primary["backend"]),
                            "read",
                            backend.get,
                            str(primary["key"]),
                            timeout=effective_timeout,
                        )
                        self._verify_bytes(data, metadata, context="对象")
                    except ArtifactError as exc:
                        reason, message = self._preflight_failure_reason(exc)
                        statuses.append(
                            ReferenceStatus(
                                ref=ref_display,
                                project=project,
                                evidence_id=ev_id,
                                usable=False,
                                reason=reason,
                                message=message,
                                alternative=exc.alternative
                                or "补件后 Repair 重核、恢复指定位置可读或另行复验；缺证不得判通过。",
                                metadata=metadata,
                                verified_at=None,
                                location_rev=int(record.get("locationRev", 0)),
                            )
                        )
                        continue
            if verification.verified:
                statuses.append(
                    ReferenceStatus(
                        ref=ref_display,
                        project=project,
                        evidence_id=ev_id,
                        usable=True,
                        reason=None,
                        message="已按当前本机配置核验，可用于相应门。",
                        alternative=None,
                        metadata=metadata,
                        verified_at=record.get("verifiedAt"),
                        location_rev=int(record.get("locationRev", 0)),
                    )
                )
            else:
                statuses.append(
                    ReferenceStatus(
                        ref=ref_display,
                        project=project,
                        evidence_id=ev_id,
                        usable=False,
                        reason=verification.reason,
                        message=verification.message,
                        alternative=(
                            "补件后 Repair 重核、恢复指定位置后完整 Fetch 核验或另行复验；"
                            "缺证不得判通过，历史结论保留。"
                        ),
                        metadata=metadata,
                        verified_at=None,
                        location_rev=int(record.get("locationRev", 0)),
                    )
                )
        return PreflightReport(refs=statuses)

    @staticmethod
    def _preflight_failure_reason(exc: ArtifactError) -> tuple[str, str]:
        if exc.code == MISSING:
            reason = "original_missing"
        elif exc.code == TIMEOUT:
            reason = "original_timeout"
        elif exc.code == UNAVAILABLE:
            reason = "original_inaccessible"
        elif exc.code == DENIED:
            reason = "denied"
        elif exc.code == CONFLICT:
            reason = "content_conflict"
        elif exc.code == NOT_CONFIGURED:
            reason = "configuration_missing"
        else:
            reason = "original_unavailable"
        return reason, f"原件不可用（{exc.message}）；历史结论保留，未重新验证。"

    def evidence_state(
        self,
        evidence_id: str,
        *,
        actor: str | None = None,
        purpose: str | None = None,
    ) -> dict[str, Any]:
        ev_id = self._selector(evidence_id)
        self._authorize("state", actor=actor, purpose=purpose, evidence_id=ev_id)
        index = self._load_index()
        record = index["evidence"].get(ev_id)
        if not isinstance(record, Mapping):
            raise ArtifactError(
                MISSING,
                "未找到证据引用或元数据",
                rule="evidence_not_found",
                alternative="核对逻辑引用，或从契约导入证据元数据后重试。",
                details={"evidenceId": ev_id},
            )
        config = self._load_config()
        verification = self._verification_status(record, config, check_local=True)
        locations_raw = record.get("locations")
        locations = (
            [self._location_summary(entry) for entry in locations_raw if isinstance(entry, Mapping)]
            if isinstance(locations_raw, list)
            else []
        )
        repairs_raw = record.get("repairs")
        repairs = (
            [dict(entry) for entry in repairs_raw if isinstance(entry, Mapping)]
            if isinstance(repairs_raw, list)
            else []
        )
        pending_raw = record.get("pendingLocation")
        pending_view: dict[str, Any] | None = None
        if isinstance(pending_raw, Mapping):
            pending_view = {
                "backend": pending_raw.get("backend"),
                "key": pending_raw.get("key"),
                "observedAt": pending_raw.get("observedAt"),
            }
        return {
            "evidenceId": ev_id,
            "project": self.project,
            "metadata": self._contract_view(record),
            "status": record.get("status"),
            "verified": verification.verified,
            "verifiedAt": record.get("verifiedAt"),
            "verificationReason": verification.reason,
            "verificationMessage": verification.message,
            "locationRev": int(record.get("locationRev", 0)),
            "primaryLocation": self._primary_view(record),
            "pendingLocation": pending_view,
            "locations": locations,
            "repairs": repairs,
            "objectVersion": record.get("objectVersion"),
            "updatedAt": record.get("updatedAt"),
        }

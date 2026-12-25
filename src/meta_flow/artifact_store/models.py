"""ArtifactStore 数据模型、策略与回执（SPEC-R5-BLOB）。

回执仅包含逻辑引用、项目内相对键、摘要、长度与校验结论；不包含本机路径、
端点、桶、密钥或临时地址。
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import INVALID_ARGUMENT, ArtifactError
from .refs import validate_evidence_id, validate_project_id

METADATA_FIELDS = ("project", "evidenceId", "candidate", "summary", "digest", "size", "media")
METADATA_FIELD_SET = frozenset(METADATA_FIELDS)


@dataclass(frozen=True)
class S3Settings:
    """本机项目 S3 兼容归档配置（仅本机保存，不随契约或交接传播）。"""

    endpoint: str
    bucket: str
    prefix: str
    credential_ref: str


@dataclass(frozen=True)
class ProjectConfig:
    """本机项目绑定配置。"""

    project: str
    artifacts_dir: Path
    s3: S3Settings | None = None

    def validate(self) -> ProjectConfig:
        validate_project_id(self.project)
        return self


@dataclass(frozen=True)
class Policy:
    """Stage 等操作的策略参数；缺省项由 store 默认值补齐。"""

    actor: str | None = None
    purpose: str | None = None
    max_bytes: int | None = None
    allowed_media: tuple[str, ...] | None = None
    summary: str | None = None
    evidence_id: str | None = None
    timeout: float | None = None
    install: bool = True

    _ALLOWED_KEYS = frozenset(
        {
            "actor",
            "purpose",
            "max_bytes",
            "allowed_media",
            "summary",
            "evidence_id",
            "timeout",
            "install",
        }
    )

    @classmethod
    def coerce(cls, value: Any) -> Policy:
        if value is None:
            return cls()
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise ArtifactError(
                INVALID_ARGUMENT,
                "policy 必须是映射或 Policy",
                rule="policy_type",
                alternative="传入 Policy(...) 或字段映射。",
            )
        unknown = sorted(set(value.keys()) - cls._ALLOWED_KEYS)
        if unknown:
            raise ArtifactError(
                INVALID_ARGUMENT,
                "policy 含未知字段",
                rule="policy_unknown_fields",
                alternative="仅使用 actor/purpose/max_bytes/allowed_media/summary/evidence_id/timeout/install。",
                details={"fields": unknown},
            )
        allowed_media = value.get("allowed_media")
        if allowed_media is not None:
            if isinstance(allowed_media, str) or not isinstance(allowed_media, (list, tuple, set, frozenset)):
                raise ArtifactError(
                    INVALID_ARGUMENT,
                    "allowed_media 必须是字符串列表",
                    rule="policy_allowed_media",
                    alternative="传入媒体类型列表，例如 ['text/plain']。",
                )
            allowed_media = tuple(str(item) for item in allowed_media)
        install = value.get("install", True)
        if not isinstance(install, bool):
            raise ArtifactError(
                INVALID_ARGUMENT,
                "install 必须是布尔值",
                rule="policy_install",
                alternative="使用 True/False。",
            )
        return cls(
            actor=value.get("actor"),
            purpose=value.get("purpose"),
            max_bytes=value.get("max_bytes"),
            allowed_media=allowed_media,
            summary=value.get("summary"),
            evidence_id=value.get("evidence_id"),
            timeout=value.get("timeout"),
            install=install,
        )


@dataclass(frozen=True)
class AccessRequest:
    """传递到自定义授权回调的访问上下文。"""

    action: str
    project: str
    actor: str | None
    purpose: str | None = None
    evidence_id: str | None = None
    candidate: str | None = None
    target_project: str | None = None


@dataclass(frozen=True)
class StageResult:
    upload_id: str
    project: str
    candidate: str
    digest: str
    size: int
    media: str
    summary: str
    status: str
    created_at: str
    request_id: str | None
    index_rev: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation": "stage",
            "uploadId": self.upload_id,
            "project": self.project,
            "candidate": self.candidate,
            "digest": self.digest,
            "size": self.size,
            "media": self.media,
            "summary": self.summary,
            "status": self.status,
            "createdAt": self.created_at,
            "requestId": self.request_id,
            "indexRev": self.index_rev,
        }


@dataclass(frozen=True)
class AttachResult:
    evidence_id: str
    project: str
    status: str  # verified | pending
    verified_at: str | None
    metadata: dict[str, Any]
    location: dict[str, Any] | None
    location_rev: int
    index_rev: int
    object_version: str
    message: str
    upload_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "operation": "attach",
            "evidenceId": self.evidence_id,
            "project": self.project,
            "status": self.status,
            "verifiedAt": self.verified_at,
            "metadata": dict(self.metadata),
            "location": dict(self.location) if self.location else None,
            "locationRev": self.location_rev,
            "indexRev": self.index_rev,
            "objectVersion": self.object_version,
            "message": self.message,
        }
        if self.upload_id:
            data["uploadId"] = self.upload_id
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AttachResult:
        return cls(
            evidence_id=str(data["evidenceId"]),
            project=str(data["project"]),
            status=str(data["status"]),
            verified_at=data.get("verifiedAt"),
            metadata=dict(data["metadata"]),
            location=dict(data["location"]) if data.get("location") else None,
            location_rev=int(data["locationRev"]),
            index_rev=int(data["indexRev"]),
            object_version=str(data["objectVersion"]),
            message=str(data.get("message", "")),
            upload_id=data.get("uploadId"),
        )


@dataclass(frozen=True)
class FetchResult:
    evidence_id: str
    project: str
    mode: str  # metadata | full | range
    metadata: dict[str, Any]
    data: bytes | None
    range: tuple[int, int] | None
    verified: bool
    verified_at: str | None
    reason: str | None
    message: str
    location: dict[str, Any] | None
    location_rev: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation": "fetch",
            "evidenceId": self.evidence_id,
            "project": self.project,
            "mode": self.mode,
            "metadata": dict(self.metadata),
            "dataLength": len(self.data) if self.data is not None else None,
            "range": list(self.range) if self.range is not None else None,
            "verified": self.verified,
            "verifiedAt": self.verified_at,
            "reason": self.reason,
            "message": self.message,
            "location": dict(self.location) if self.location else None,
            "locationRev": self.location_rev,
        }


@dataclass(frozen=True)
class RepairResult:
    evidence_id: str
    project: str
    status: str  # verified | verified_not_installed
    verified_at: str
    metadata: dict[str, Any]
    installed: bool
    location: dict[str, Any] | None
    location_rev: int
    index_rev: int
    message: str
    result: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation": "repair",
            "evidenceId": self.evidence_id,
            "project": self.project,
            "status": self.status,
            "verifiedAt": self.verified_at,
            "metadata": dict(self.metadata),
            "installed": self.installed,
            "location": dict(self.location) if self.location else None,
            "locationRev": self.location_rev,
            "indexRev": self.index_rev,
            "message": self.message,
            "result": self.result,
        }


@dataclass(frozen=True)
class RelocateResult:
    operation_id: str
    evidence_id: str
    project: str
    mode: str  # archive | switch
    target: dict[str, Any]
    status: str  # archived | switched
    verified_at: str
    location_rev: int
    index_rev: int
    primary_location: dict[str, Any] | None
    reused_target: bool
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation": "relocate",
            "operationId": self.operation_id,
            "evidenceId": self.evidence_id,
            "project": self.project,
            "mode": self.mode,
            "target": dict(self.target),
            "status": self.status,
            "verifiedAt": self.verified_at,
            "locationRev": self.location_rev,
            "indexRev": self.index_rev,
            "primaryLocation": dict(self.primary_location) if self.primary_location else None,
            "reusedTarget": self.reused_target,
            "message": self.message,
        }


@dataclass(frozen=True)
class MetadataImportResult:
    evidence_id: str
    project: str
    status: str  # pending | verified
    created: bool
    index_rev: int
    metadata: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation": "import_metadata",
            "evidenceId": self.evidence_id,
            "project": self.project,
            "status": self.status,
            "created": self.created,
            "indexRev": self.index_rev,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class ReferenceStatus:
    ref: str
    project: str
    evidence_id: str
    usable: bool
    reason: str | None
    message: str
    alternative: str | None
    metadata: dict[str, Any] | None
    verified_at: str | None
    location_rev: int | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "project": self.project,
            "evidenceId": self.evidence_id,
            "usable": self.usable,
            "reason": self.reason,
            "message": self.message,
            "alternative": self.alternative,
            "metadata": dict(self.metadata) if self.metadata else None,
            "verifiedAt": self.verified_at,
            "locationRev": self.location_rev,
        }


@dataclass(frozen=True)
class PreflightReport:
    refs: list[ReferenceStatus] = field(default_factory=list)

    @property
    def all_usable(self) -> bool:
        return all(item.usable for item in self.refs)

    @property
    def usable(self) -> list[ReferenceStatus]:
        return [item for item in self.refs if item.usable]

    @property
    def blocked(self) -> list[ReferenceStatus]:
        return [item for item in self.refs if not item.usable]

    def to_dict(self) -> dict[str, Any]:
        return {
            "allUsable": self.all_usable,
            "refs": [item.to_dict() for item in self.refs],
            "usable": [item.ref for item in self.usable],
            "blocked": [item.ref for item in self.blocked],
        }


def contract_metadata_view(metadata: Mapping[str, Any]) -> dict[str, Any]:
    """只保留契约允许保存的 7 个逻辑字段。"""
    return {name: metadata[name] for name in METADATA_FIELDS}


def digest_of_bytes(data: bytes) -> tuple[str, str]:
    """返回 (规范摘要 sha256:<hex>, 64 位小写 hex)。"""
    hex_value = hashlib.sha256(data).hexdigest()
    return f"sha256:{hex_value}", hex_value


def validate_metadata_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """校验契约元数据记录（只允许 7 个字段）并返回规范化副本。"""
    if not isinstance(record, Mapping):
        raise ArtifactError(
            INVALID_ARGUMENT,
            "证据元数据必须是映射",
            rule="metadata_type",
            alternative="提供 {project, evidenceId, candidate, summary, digest, size, media}。",
        )
    keys = frozenset(record.keys())
    if keys != METADATA_FIELD_SET:
        missing = sorted(METADATA_FIELD_SET - keys)
        extra = sorted(keys - METADATA_FIELD_SET)
        raise ArtifactError(
            INVALID_ARGUMENT,
            "证据元数据字段与契约不一致",
            rule="metadata_fields",
            alternative="契约只保存 project/evidenceId/candidate/summary/digest/size/media；本机配置与位置不随契约传播。",
            details={"missing": missing, "extra": extra},
        )
    from .refs import normalize_digest

    project = validate_project_id(record["project"])
    evidence_id = validate_evidence_id(record["evidenceId"])
    candidate = _validate_text(record["candidate"], "candidate", max_length=256)
    summary = _validate_text(record["summary"], "summary", max_length=4096, allow_empty=True)
    digest, _ = normalize_digest(record["digest"], rule="metadata_digest")
    size = record["size"]
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise ArtifactError(
            INVALID_ARGUMENT,
            "证据长度必须是非负整数",
            rule="metadata_size",
            alternative="提供对象字节长度。",
        )
    media = _validate_text(record["media"], "media", max_length=255)
    return {
        "project": project,
        "evidenceId": evidence_id,
        "candidate": candidate,
        "summary": summary,
        "digest": digest,
        "size": size,
        "media": media,
    }


def _validate_text(value: Any, field_name: str, *, max_length: int, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ArtifactError(
            INVALID_ARGUMENT,
            f"{field_name} 必须是字符串",
            rule=f"metadata_{field_name}",
            alternative=f"提供合法的 {field_name} 字符串。",
        )
    if not allow_empty and not value.strip():
        raise ArtifactError(
            INVALID_ARGUMENT,
            f"{field_name} 不能为空",
            rule=f"metadata_{field_name}",
            alternative=f"提供非空的 {field_name}。",
        )
    if len(value) > max_length or "\x00" in value:
        raise ArtifactError(
            INVALID_ARGUMENT,
            f"{field_name} 长度或字符不合法",
            rule=f"metadata_{field_name}",
            alternative=f"{field_name} 最长 {max_length} 字符且不含控制空字节。",
        )
    return value

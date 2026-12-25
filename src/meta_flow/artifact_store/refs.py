"""逻辑引用、标识校验、摘要规范化与区间解析（SPEC-R5-BLOB）。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from .errors import INVALID_ARGUMENT, INVALID_REF, ArtifactError

REF_SCHEME = "artifact://"

_PROJECT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
_EVIDENCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_HEX_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_RELATIVE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")
_OPERATION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_REQUEST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


def validate_project_id(value: Any, *, code: str = INVALID_ARGUMENT) -> str:
    if not isinstance(value, str) or not _PROJECT_RE.match(value):
        raise ArtifactError(
            code,
            "项目 ID 不合法",
            rule="project_id_format",
            alternative="使用字母开头的项目 ID（字母、数字、下划线、连字符，最长 64）。",
            details={"project": value if isinstance(value, str) else None},
        )
    return value


def validate_evidence_id(value: Any, *, code: str = INVALID_ARGUMENT) -> str:
    if not isinstance(value, str) or not _EVIDENCE_RE.match(value):
        raise ArtifactError(
            code,
            "证据 ID 不合法",
            rule="evidence_id_format",
            alternative="使用字母或数字开头的证据 ID（字母、数字、下划线、连字符，最长 64）。",
            details={"evidenceId": value if isinstance(value, str) else None},
        )
    return value


def validate_operation_id(value: Any) -> str:
    if not isinstance(value, str) or not _OPERATION_RE.match(value):
        raise ArtifactError(
            INVALID_ARGUMENT,
            "操作号不合法",
            rule="operation_id_format",
            alternative="使用字母或数字开头、最长 128 的安全操作号；重试同一操作时复用原操作号。",
        )
    return value


def validate_request_id(value: Any) -> str:
    if not isinstance(value, str) or not _REQUEST_RE.match(value):
        raise ArtifactError(
            INVALID_ARGUMENT,
            "请求号不合法",
            rule="request_id_format",
            alternative="使用字母或数字开头、最长 128 的安全请求号；重试同一提交时复用原请求号。",
        )
    return value


def normalize_digest(value: Any, *, code: str = INVALID_ARGUMENT, rule: str = "digest_format") -> tuple[str, str]:
    """返回 (规范摘要 sha256:<hex>, 64 位小写 hex)。"""
    if not isinstance(value, str):
        raise ArtifactError(
            code,
            "摘要格式不合法",
            rule=rule,
            alternative="提供 SHA-256 摘要（sha256:<64位十六进制> 或 64 位十六进制）。",
        )
    candidate = value.strip()
    lowered = candidate.lower()
    if lowered.startswith("sha256:"):
        hex_part = lowered[len("sha256:") :]
    else:
        hex_part = lowered
    if not _HEX_DIGEST_RE.match(hex_part):
        raise ArtifactError(
            code,
            "摘要格式不合法",
            rule=rule,
            alternative="提供 SHA-256 摘要（sha256:<64位十六进制> 或 64 位十六进制）。",
        )
    return f"sha256:{hex_part}", hex_part


def validate_relative_key(value: Any, *, allow_staging: bool = False) -> str:
    if not isinstance(value, str) or not value or len(value) > 512:
        raise ArtifactError(
            INVALID_ARGUMENT,
            "项目内相对键不合法",
            rule="relative_key_format",
            alternative="使用项目内相对键（如 <evidenceId>/<digest>），不得包含绝对路径或上级目录。",
        )
    if "\\" in value or value.startswith("/") or value.endswith("/") or "\x00" in value:
        raise ArtifactError(
            INVALID_ARGUMENT,
            "项目内相对键不合法",
            rule="relative_key_format",
            alternative="使用项目内相对键（如 <evidenceId>/<digest>），不得包含绝对路径或上级目录。",
        )
    parts = value.split("/")
    for part in parts:
        if part in ("", ".", "..") or not _RELATIVE_SEGMENT_RE.match(part):
            raise ArtifactError(
                INVALID_ARGUMENT,
                "项目内相对键不合法",
                rule="relative_key_format",
                alternative="使用项目内相对键（如 <evidenceId>/<digest>），不得包含绝对路径或上级目录。",
            )
    if parts[0] == "_staging" and not allow_staging:
        raise ArtifactError(
            INVALID_ARGUMENT,
            "项目内相对键不得指向内部暂存区",
            rule="relative_key_reserved",
            alternative="引用项目内正式对象键（如 <evidenceId>/<digest>）。",
        )
    return value


def parse_ref(ref: Any) -> tuple[str, str]:
    """解析 artifact://<project>/<evidenceId>，返回 (project, evidenceId)。"""
    if not isinstance(ref, str) or not ref.startswith(REF_SCHEME):
        raise ArtifactError(
            INVALID_REF,
            "逻辑引用格式不合法",
            rule="ref_format",
            alternative="使用 artifact://<project>/<evidenceId>（例如 artifact://A/e7）。",
            details={"ref": ref if isinstance(ref, str) and len(ref) <= 200 else None},
        )
    remainder = ref[len(REF_SCHEME) :]
    parts = remainder.split("/")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ArtifactError(
            INVALID_REF,
            "逻辑引用格式不合法",
            rule="ref_format",
            alternative="使用 artifact://<project>/<evidenceId>（例如 artifact://A/e7）。",
            details={"ref": ref if len(ref) <= 200 else None},
        )
    project = validate_project_id(parts[0], code=INVALID_REF)
    evidence_id = validate_evidence_id(parts[1], code=INVALID_REF)
    return project, evidence_id


def format_ref(project: str, evidence_id: str) -> str:
    return f"{REF_SCHEME}{validate_project_id(project)}/{validate_evidence_id(evidence_id)}"


def canonical_object_key(evidence_id: str, digest_hex: str) -> str:
    """项目内相对键：<evidenceId>/<digest>。"""
    validate_evidence_id(evidence_id)
    if not _HEX_DIGEST_RE.match(digest_hex):
        raise ArtifactError(
            INVALID_ARGUMENT,
            "摘要格式不合法",
            rule="digest_format",
            alternative="提供 SHA-256 摘要十六进制部分。",
        )
    return f"{evidence_id}/{digest_hex}"


def normalize_range(range_value: Any, size: int) -> tuple[str, tuple[int, int] | None]:
    """解析 Fetch 的 range 参数。

    None → metadata；"full" → 完整原件；(...) / {"start","end"} → 半开区间 [start, end)。
    """
    if range_value is None:
        return "metadata", None
    if range_value == "full":
        return "full", None
    start: Any
    end: Any
    if isinstance(range_value, (tuple, list)) and len(range_value) == 2:
        start, end = range_value
    elif isinstance(range_value, Mapping):
        if set(range_value.keys()) != {"start", "end"}:
            raise _invalid_range("区间需提供 start 与 end 两个字段")
        start, end = range_value["start"], range_value["end"]
    else:
        raise _invalid_range('range 仅接受 None、"full"、[start, end] 或 {"start","end"}')
    if not _is_int(start) or not _is_int(end):
        raise _invalid_range("区间端点必须是整数")
    if start < 0 or end < 0 or start > end or end > size:
        raise _invalid_range(
            "区间必须满足 0 <= start <= end <= size",
            details={"start": start, "end": end, "size": size},
        )
    return "range", (int(start), int(end))


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _invalid_range(message: str, *, details: dict[str, Any] | None = None) -> ArtifactError:
    return ArtifactError(
        INVALID_ARGUMENT,
        message,
        rule="range_invalid",
        alternative="使用对象长度内的半开区间 [start, end)，或使用 \"full\" 读取完整原件。",
        details=details,
    )

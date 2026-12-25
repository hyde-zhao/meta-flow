"""Small shared helpers for HostAdapter normalization and digests."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any

from .rules import CURRENT_RULE_VERSION

_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")


def normalize_role(role: Any) -> str | None:
    if role is None:
        return None
    value = str(role).strip().lower()
    if value in {"manager", "designer", "worker", "maintainer"}:
        return value
    return None


def normalize_host(host: Any) -> str | None:
    if host is None:
        return None
    value = str(host).strip().lower().replace("_", "-")
    if value in {"claude-code", "claude", "claudecode"}:
        return "claude-code"
    if value == "codex":
        return "codex"
    return None


def normalize_project_kind(project_kind: Any) -> str | None:
    if project_kind is None:
        return None
    value = str(project_kind).strip().lower().replace("_", "-")
    if value in {"meta-flow", "metaflow", "tool", "tool-project"}:
        return "meta-flow"
    if value in {"production", "production-project", "prod"}:
        return "production"
    return None


def current_rule_version() -> str:
    return CURRENT_RULE_VERSION


def is_version_like(version: Any) -> bool:
    if not isinstance(version, str):
        return False
    return bool(_SEMVER_RE.match(version.strip()))


def version_state(version: Any, expected: str = CURRENT_RULE_VERSION) -> str:
    """Classify an observed rule version relative to ``expected``."""

    if not isinstance(version, str) or not version.strip():
        return "unknown"
    normalized = version.strip()
    if not is_version_like(normalized):
        return "unknown"
    if normalized == expected:
        return "current"
    try:
        observed_tuple = tuple(int(part) for part in normalized.split("-")[0].split("+")[0].split("."))
        expected_tuple = tuple(int(part) for part in expected.split("-")[0].split("+")[0].split("."))
    except (TypeError, ValueError):
        return "unknown"
    return "old" if observed_tuple < expected_tuple else "newer"


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def canonical_digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def stable_mapping(value: Mapping[str, Any] | None) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}

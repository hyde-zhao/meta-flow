"""Shared deterministic helpers for StateStore."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any, Dict, Iterable, List, Optional, Tuple

SCHEMA_VERSION = "meta-flow-store/1"
CHECKPOINT_SCHEMA = "meta-flow-checkpoint/1"
PROJECT_DECLARATION_SCHEMA = "meta-flow-project/1"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical_json(value: Any) -> str:
    """Deterministic JSON used for digests and idempotency fingerprints."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest_of(value: Any) -> str:
    return sha256_hex(canonical_json(value).encode("utf-8"))


def to_bytes(value: Any) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, bytearray):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8")
    raise TypeError(f"unsupported document payload type: {type(value)!r}")


def normalize_rel_path(path: str) -> str:
    """Normalize a contract-relative POSIX path, rejecting traversal.

    Relative links inside long-term documents may use ``..``; resolution is
    done by :func:`resolve_relative`, which keeps the result inside the
    document root.  Absolute paths and Windows drive prefixes are refused.
    """
    if not isinstance(path, str) or not path:
        raise ValueError("empty path")
    if "\\" in path or path.startswith("/") or (
        len(path) > 1 and path[1] == ":"
    ):
        raise ValueError(f"path must be a relative POSIX path: {path!r}")
    parts: List[str] = []
    for part in path.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                raise ValueError(f"path escapes document root: {path!r}")
            parts.pop()
            continue
        parts.append(part)
    if not parts:
        raise ValueError(f"path resolves to root: {path!r}")
    return "/".join(parts)


def resolve_relative(base_path: str, link: str) -> str:
    """Resolve a relative link from ``base_path`` to a document path."""
    if link.startswith(("http://", "https://", "mailto:", "#", "data:")):
        raise ValueError("not a relative document link")
    link = link.split("#", 1)[0].split("?", 1)[0]
    if not link:
        raise ValueError("empty link target")
    base_dir = PurePosixPath(normalize_rel_path(base_path)).parent
    joined = str(base_dir / link) if str(base_dir) != "." else link
    return normalize_rel_path(joined)


def encode_cursor(payload: Dict[str, Any]) -> str:
    raw = canonical_json(payload).encode("utf-8")
    check = sha256_hex(raw)[:16]
    body = base64.urlsafe_b64encode(raw).decode("ascii")
    return f"{body}.{check}"


def decode_cursor(token: str) -> Dict[str, Any]:
    try:
        body, check = token.rsplit(".", 1)
        raw = base64.urlsafe_b64decode(body.encode("ascii"))
    except Exception as exc:  # pragma: no cover - defensive
        raise ValueError(f"malformed cursor: {exc}") from exc
    if sha256_hex(raw)[:16] != check:
        raise ValueError("cursor checksum mismatch")
    value = json.loads(raw.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("cursor payload must be an object")
    return value


def stable_sort(items: Iterable[Dict[str, Any]], *keys: str) -> List[Dict[str, Any]]:
    def key_fn(item: Dict[str, Any]) -> Tuple[Any, ...]:
        return tuple(item.get(k) if item.get(k) is not None else "" for k in keys)

    return sorted(items, key=key_fn)


def as_list(value: Any) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return [value]


def find_duplicate_ids(items: Iterable[Dict[str, Any]], id_field: str = "id") -> List[Dict[str, Any]]:
    """Return duplicates that share an ID but differ in canonical content."""
    seen: Dict[str, str] = {}
    conflicts: List[Dict[str, Any]] = []
    for item in items:
        ident = str(item.get(id_field))
        body = canonical_json({k: v for k, v in item.items() if k != id_field})
        if ident in seen and seen[ident] != body:
            conflicts.append({"id": ident, "reason": "same_id_different_content"})
        else:
            seen.setdefault(ident, body)
    return conflicts

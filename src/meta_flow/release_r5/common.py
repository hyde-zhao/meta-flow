"""Shared primitives for the R5 release domain (SP-10).

Only local, deterministic operations live here: canonical digests, Git blob/tree
object identifiers, time parsing and the structured denial/authorization types
used across CheckCandidate, Authorize, Reconcile, CheckContract and Measure.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

EXACT_OBJECT_RE = re.compile(r"^[0-9a-f]{40}$")
_SAFE_PATH_RE = re.compile(r"^[A-Za-z0-9._\-/]+$")

KNOWN_ACTIONS = frozenset({"publish", "push", "deploy", "tag"})
BRANCH_REF_PREFIX = "refs/heads/"
TAG_REF_PREFIX = "refs/tags/"


def canonical_json(value: Any) -> str:
    """Serialize deterministically for bound digests."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=_json_default)


def _json_default(obj: Any) -> Any:
    if isinstance(obj, (set, frozenset)):
        return sorted(obj)
    if isinstance(obj, tuple):
        return list(obj)
    if isinstance(obj, bytes):
        return {"bytes_sha256": hashlib.sha256(obj).hexdigest()}
    if isinstance(obj, datetime):
        return iso(obj)
    if hasattr(obj, "to_dict"):
        return obj.to_dict()
    raise TypeError(f"unsupported value for canonical json: {type(obj)!r}")


def digest(value: Any, *, prefix: str = "sha256:") -> str:
    """Stable digest bound to the canonical representation of ``value``."""
    return prefix + hashlib.sha256(canonical_json(value).encode()).hexdigest()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def git_blob_id(content: bytes) -> str:
    """Git blob object id (SHA-1) for a local tree double."""
    header = f"blob {len(content)}\0".encode("ascii")
    return hashlib.new("sha1", header + content).hexdigest()


def git_tree_id(entries: dict[str, tuple[str, str]]) -> str:
    """Git tree object id from ``path -> (mode, object_id)`` entries.

    Entries must use normalized POSIX relative paths without empty or ``..``
    segments.  The empty mapping yields Git's well-known empty tree id.
    """
    root: dict[str, Any] = {}
    for path, value in entries.items():
        parts = normalize_rel_path(path).split("/")
        node = root
        for part in parts[:-1]:
            child = node.setdefault(part, {})
            if not isinstance(child, dict):
                raise ValueError(f"path conflict in tree: {path}")
            node = child
        leaf = parts[-1]
        if leaf in node:
            raise ValueError(f"duplicate path in tree: {path}")
        node[leaf] = value
    return _hash_tree(root)


def _hash_tree(node: dict[str, Any]) -> str:
    items: list[tuple[str, str, str, str]] = []
    for name, value in node.items():
        if isinstance(value, dict):
            child_oid = _hash_tree(value)
            items.append((name + "/", name, "40000", child_oid))
        else:
            mode, oid = value
            items.append((name, name, mode, oid))
    items.sort(key=lambda item: item[0])
    payload = b"".join(
        f"{mode} {name}\0".encode() + bytes.fromhex(oid)
        for _sort_key, name, mode, oid in items
    )
    header = f"tree {len(payload)}\0".encode("ascii")
    return hashlib.new("sha1", header + payload).hexdigest()


def normalize_rel_path(path: str) -> str:
    """Validate a repository-relative POSIX path (no ``..``/absolute paths)."""
    if not isinstance(path, str) or not path:
        raise ValueError("path must be a non-empty string")
    if path.startswith("/") or path.endswith("/"):
        raise ValueError(f"path must be relative: {path!r}")
    if "\\" in path or "\x00" in path:
        raise ValueError(f"path contains forbidden characters: {path!r}")
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"path is not normalized: {path!r}")
    if not _SAFE_PATH_RE.match(path):
        raise ValueError(f"path contains unsupported characters: {path!r}")
    return path


def normalize_path_lenient(path: str) -> str:
    """Normalize common separators for classification without raising."""
    return path.replace("\\", "/").strip()


def parse_time(value: str | datetime) -> datetime:
    """Parse ISO-8601 timestamps as aware UTC datetimes."""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    else:
        raise ValueError(f"invalid timestamp: {value!r}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat()


def is_exact_object(value: Any) -> bool:
    return isinstance(value, str) and bool(EXACT_OBJECT_RE.match(value))


def is_exact_ref(ref: Any) -> bool:
    if not isinstance(ref, str) or not ref:
        return False
    if any(marker in ref for marker in ("*", "?", "~", "^", ":", " ", "@{", "...")):
        return False
    if ref.startswith("-") or ref in {"HEAD", "all"}:
        return False
    return bool(re.match(r"^refs/(?:heads|tags)/[A-Za-z0-9._/-]+$", ref))


@dataclass(frozen=True)
class DenyReason:
    """Actionable refusal: who/object/rule/alternative/evidence."""

    code: str
    message: str
    object: str = ""
    rule: str = ""
    alternative: str = ""
    evidence: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "message": self.message,
            "object": self.object,
            "rule": self.rule,
            "alternative": self.alternative,
            "evidence": self.evidence,
        }


@dataclass(frozen=True)
class ProtectionPolicy:
    """Current protection constraints observed for a ref target set."""

    allow_branch_update: bool = True
    allow_tag_create: bool = True
    allow_atomic: bool = True
    require_atomic: bool = False
    atomic_available: bool = True
    requires_force: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "allow_branch_update": self.allow_branch_update,
            "allow_tag_create": self.allow_tag_create,
            "allow_atomic": self.allow_atomic,
            "require_atomic": self.require_atomic,
            "atomic_available": self.atomic_available,
            "requires_force": self.requires_force,
        }

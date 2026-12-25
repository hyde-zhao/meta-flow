"""Path normalization, scope digests and path-overlap helpers."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import re
from collections.abc import Iterable

from .errors import AuthorityDenied, Code

_DRIVE = re.compile(r"^[A-Za-z]:")
_WILDCARD_CHARS = ("*", "?", "[")


def normalize_path(path: str) -> str:
    """Normalize a relative POSIX-like path; reject escapes and absolute paths."""
    if not isinstance(path, str) or not path.strip():
        raise AuthorityDenied(
            "path is empty",
            code=Code.PATH_INVALID,
            obj=repr(path),
            rule="paths must be non-empty relative paths",
            alternative="supply a project-relative path",
            evidence="path_empty",
        )
    value = path.strip().replace("\\", "/")
    if "\x00" in value:
        raise AuthorityDenied(
            "path contains NUL",
            code=Code.PATH_INVALID,
            obj=repr(path),
            rule="paths must not contain control bytes",
            alternative="supply a clean project-relative path",
            evidence="path_nul_byte",
        )
    if value.startswith("/") or _DRIVE.match(value) or value.startswith("~"):
        raise AuthorityDenied(
            "absolute or home path is not allowed",
            code=Code.PATH_INVALID,
            obj=path,
            rule="scope paths are relative to the project root",
            alternative="strip the prefix and retry with a relative path",
            evidence="path_absolute_or_home",
        )
    parts: list[str] = []
    for segment in value.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            raise AuthorityDenied(
                "parent traversal is not allowed",
                code=Code.PATH_INVALID,
                obj=path,
                rule="scope paths must stay inside their declared root",
                alternative="use a normalized path without '..'",
                evidence="path_parent_traversal",
            )
        parts.append(segment)
    if not parts:
        raise AuthorityDenied(
            "path resolves to the project root",
            code=Code.PATH_INVALID,
            obj=path,
            rule="scope paths must name a file or directory inside the project",
            alternative="name a concrete path",
            evidence="path_root_only",
        )
    return "/".join(parts)


def normalize_paths(paths: Iterable[str]) -> tuple[str, ...]:
    return tuple(sorted({normalize_path(p) for p in paths}))


def _has_wildcard(path: str) -> bool:
    return any(ch in path for ch in _WILDCARD_CHARS)


def _literal_prefix(path: str) -> str:
    segments = path.split("/")
    kept: list[str] = []
    for segment in segments:
        if _has_wildcard(segment):
            break
        kept.append(segment)
    return "/".join(kept)


def paths_overlap(first: str, second: str) -> bool:
    """Return True when two normalized paths may touch the same file.

    Wildcard patterns are treated conservatively: only provably disjoint literal
    prefixes are reported as non-overlapping (fail-closed for path conflicts).
    """
    if first == second:
        return True
    like_fs = first.startswith(second + "/") or second.startswith(first + "/")
    if like_fs:
        return True
    if _has_wildcard(first) or _has_wildcard(second):
        if _has_wildcard(first) and _has_wildcard(second):
            prefix_a = _literal_prefix(first)
            prefix_b = _literal_prefix(second)
            if not prefix_a or not prefix_b:
                return True
            if prefix_a == prefix_b:
                return True
            return prefix_a.startswith(prefix_b + "/") or prefix_b.startswith(prefix_a + "/")
        pattern, literal = (first, second) if _has_wildcard(first) else (second, first)
        if fnmatch.fnmatchcase(literal, pattern):
            return True
        prefix = _literal_prefix(pattern)
        if prefix and (literal == prefix or literal.startswith(prefix + "/")):
            return True
        if literal.startswith(pattern.rstrip("/") + "/"):
            return True
        return False
    return False


def find_overlaps(first: Iterable[str], second: Iterable[str]) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for left in normalize_paths(first):
        for right in normalize_paths(second):
            if paths_overlap(left, right):
                found.append((left, right))
    return found


def compute_scope_digest(paths: Iterable[str]) -> str:
    normalized = normalize_paths(paths)
    payload = json.dumps(
        {"schema": "scope-v1", "paths": list(normalized)},
        separators=(",", ":"),
        sort_keys=True,
        ensure_ascii=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def path_in_scope(path: str, scope_paths: Iterable[str]) -> bool:
    candidate = normalize_path(path)
    for scope in normalize_paths(scope_paths):
        if _has_wildcard(scope):
            if fnmatch.fnmatchcase(candidate, scope):
                return True
            continue
        if candidate == scope or candidate.startswith(scope + "/"):
            return True
    return False

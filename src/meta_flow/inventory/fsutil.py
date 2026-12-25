"""Small filesystem, digest and version helpers for the Inventory module."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import yaml

DEFAULT_IGNORE = ("__pycache__", ".pytest_cache", ".DS_Store")

_VERSION_RE = re.compile(r"(\d+(?:\.\d+){1,2}(?:[-+][A-Za-z0-9.\-]+)?)")
_RULE_VERSION_PATTERNS = (
    re.compile(r"(?i)<!--\s*rule[_-]?version\s*:\s*([0-9][\w.\-]*)"),
    re.compile(r"(?i)^\s*rule[_-]?version\s*[:=]\s*([0-9][\w.\-]*)", re.M),
    re.compile(r"(?i)\brule[_-]?version\s*[:=]\s*([0-9][\w.\-]*)"),
)
_HEADER_VERSION_PATTERNS = (
    re.compile(r"(?i)^\s*version\s*[:=]\s*([0-9][\w.\-]*)", re.M),
    re.compile(r"(?i)^\s*>\s*version\s*[:=]\s*([0-9][\w.\-]*)", re.M),
    re.compile(r"(?i)\"version\"\s*:\s*\"([^\"]+)\""),
)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def sha256_file(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        return sha256_bytes(path.read_bytes())
    except OSError:
        return None


def is_within(path: Path, root: Path) -> bool:
    """True when the resolved path stays inside the resolved root."""
    try:
        path_real = os.path.realpath(str(path))
        root_real = os.path.realpath(str(root))
        return os.path.commonpath([path_real, root_real]) == root_real
    except (OSError, ValueError):
        return False


def directory_digest(
    root: Path,
    allowed_roots: Iterable[Path] | None = None,
    ignore: Iterable[str] = DEFAULT_IGNORE,
) -> str:
    """Deterministic summary of every file/symlink under root (read-only)."""
    ignore_set = set(ignore)
    allowed = [Path(p) for p in allowed_roots] if allowed_roots is not None else None
    entries: list[str] = []
    if not root.exists():
        return sha256_text("missing")
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in ignore_set)
        base = Path(dirpath)
        for name in sorted(filenames):
            if name in ignore_set:
                continue
            path = base / name
            if allowed is not None and not any(is_within(path, r) for r in allowed):
                continue
            rel = path.relative_to(root).as_posix()
            try:
                if path.is_symlink():
                    entries.append(f"L:{rel}:{os.readlink(path)}")
                    continue
                data = path.read_bytes()
                entries.append(f"F:{rel}:{len(data)}:{sha256_bytes(data)}")
            except OSError:
                entries.append(f"E:{rel}")
    return sha256_bytes("\n".join(entries).encode("utf-8"))


def read_text(path: Path, max_bytes: int | None = None) -> str | None:
    try:
        if not path.is_file():
            return None
        raw = path.read_bytes()
        if max_bytes is not None and len(raw) > max_bytes:
            raw = raw[:max_bytes]
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return None


def read_json(path: Path) -> Any | None:
    try:
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def parse_simple_yaml(text: str) -> dict[str, Any]:
    """Parse a flat ``key: value`` YAML subset used by install/anchor metadata."""
    result: dict[str, Any] = {}
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].rstrip()
        if not line.strip() or line.lstrip().startswith("-"):
            continue
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip().strip("\"'")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        lower = value.lower()
        if lower in ("true", "false"):
            result[key] = lower == "true"
        elif lower in ("null", "none", "~", ""):
            result[key] = None
        elif re.fullmatch(r"-?\d+", value):
            result[key] = int(value)
        else:
            result[key] = value
    return result


def load_structured(path: Path) -> Any | None:
    """Load JSON or the flat YAML subset; return None when unreadable."""
    try:
        if not path.is_file():
            return None
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    stripped = text.lstrip()
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            return json.loads(text)
        except ValueError:
            return None
    if path.suffix.lower() in (".yaml", ".yml"):
        return parse_simple_yaml(text)
    return None


def load_mapping(path: Path) -> dict[str, Any]:
    """Load a mapping from full YAML (preferred) or the flat fallback."""

    try:
        if not path.is_file():
            return {}
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        parsed = yaml.safe_load(text)
    except yaml.YAMLError:
        parsed = load_structured(path)
    return parsed if isinstance(parsed, dict) else {}


def extract_version(text: str | None) -> str | None:
    if not text:
        return None
    match = _VERSION_RE.search(text)
    return match.group(1) if match else None


def extract_rule_version(text: str | None) -> str | None:
    if not text:
        return None
    for pattern in _RULE_VERSION_PATTERNS:
        match = pattern.search(text)
        if match:
            return match.group(1).rstrip(".")
    return None


def extract_header_version(text: str | None) -> str | None:
    if not text:
        return None
    for pattern in _HEADER_VERSION_PATTERNS:
        match = pattern.search(text)
        if match:
            return match.group(1).rstrip(".")
    return None


def semver_tuple(version: str | None) -> tuple[int, ...] | None:
    if not version:
        return None
    match = re.match(r"(\d+(?:\.\d+)*)", str(version).strip())
    if not match:
        return None
    parts = [int(p) for p in match.group(1).split(".")]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def compare_versions(left: str | None, right: str | None) -> int | None:
    """Return -1/0/1 comparing versions, or None when either is unparsable."""
    lv = semver_tuple(left)
    rv = semver_tuple(right)
    if lv is None or rv is None:
        return None
    if lv < rv:
        return -1
    if lv > rv:
        return 1
    return 0


def version_lt(left: str | None, right: str | None) -> bool:
    return compare_versions(left, right) == -1


def version_gt(left: str | None, right: str | None) -> bool:
    return compare_versions(left, right) == 1

"""Redaction helpers: hide credentials and personal absolute paths.

Reports produced by :mod:`meta_flow.inventory` already store relative paths,
but evidence export and third-party report import still pass through this
module as defence in depth.
"""

from __future__ import annotations

import re
from typing import Any

REDACTED = "<redacted>"

_SECRET_VALUE = re.compile(
    r"(?i)((?:token|password|passwd|secret|api[_-]?key|access[_-]?key|"
    r"private[_-]?key|credential|authorization|session[_-]?key|signature)"
    r"\s*[:=]\s*)([^\s'\",;}\]&]+)"
)
_URL_CREDENTIALS = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s@]+)@")
_TOKEN_PATTERNS = (
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"sk-[A-Za-z0-9]{16,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
)
_QUERY_SECRET = re.compile(
    r"(?i)([?&](?:token|key|secret|signature|password|credential|access_key)=)([^&\s]+)"
)
_PERSONAL_PATHS = (
    re.compile(r"(?<![A-Za-z0-9_])/root(?=/|$)"),
    re.compile(r"/(?:home|Users)/[^/\s\"'<>]+"),
    re.compile(r"[A-Za-z]:\\Users\\[^\\\s\"'<>]+"),
)


class Sanitizer:
    """Apply path aliasing and credential redaction, counting replacements."""

    def __init__(
        self,
        roots: list[str] | None = None,
        alias: str = "machine",
        extra_secrets: list[str] | None = None,
    ) -> None:
        self.alias = alias
        self.counts = {"paths": 0, "secrets": 0}
        pairs: list[tuple[str, str]] = []
        for root in roots or []:
            if not root:
                continue
            cleaned = str(root).rstrip("/\\")
            if not cleaned:
                continue
            pairs.append((cleaned, f"<machine:{alias}>"))
        # Longest roots first so nested roots are replaced deterministically.
        self._roots = sorted(pairs, key=lambda item: len(item[0]), reverse=True)
        self._extra = [s for s in (extra_secrets or []) if s]

    def text(self, value: Any) -> Any:
        if value is None:
            return None
        if not isinstance(value, str):
            return value
        out = value
        for root, replacement in self._roots:
            if root in out:
                out = out.replace(root, replacement)
                self.counts["paths"] += 1
        for secret in self._extra:
            if secret and secret in out:
                out = out.replace(secret, REDACTED)
                self.counts["secrets"] += 1
        out, n = _SECRET_VALUE.subn(lambda m: m.group(1) + REDACTED, out)
        self.counts["secrets"] += n
        out, n = _URL_CREDENTIALS.subn(lambda m: m.group(1) + REDACTED + "@", out)
        self.counts["secrets"] += n
        out, n = _QUERY_SECRET.subn(lambda m: m.group(1) + REDACTED, out)
        self.counts["secrets"] += n
        for pattern in _TOKEN_PATTERNS:
            out, n = pattern.subn(REDACTED, out)
            self.counts["secrets"] += n
        for pattern in _PERSONAL_PATHS:
            out, n = pattern.subn("<home>", out)
            self.counts["paths"] += n
        return out

    def value(self, obj: Any) -> Any:
        if isinstance(obj, dict):
            return {k: self.value(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [self.value(v) for v in obj]
        if isinstance(obj, str):
            return self.text(obj)
        return obj


def sanitize_text(
    text: str,
    *,
    roots: list[str] | None = None,
    alias: str = "machine",
    extra_secrets: list[str] | None = None,
) -> str:
    """Sanitise one string (paths and credentials)."""
    sanitizer = Sanitizer(roots=roots, alias=alias, extra_secrets=extra_secrets)
    return sanitizer.text(text)


def sanitize_structure(
    obj: Any,
    *,
    roots: list[str] | None = None,
    alias: str = "machine",
    extra_secrets: list[str] | None = None,
) -> tuple[Any, dict[str, int]]:
    """Deep-sanitise a JSON-like structure; returns (value, redaction counts)."""
    sanitizer = Sanitizer(roots=roots, alias=alias, extra_secrets=extra_secrets)
    return sanitizer.value(obj), dict(sanitizer.counts)


def sanitize_path(
    path: str,
    *,
    root: str | None = None,
    alias: str = "machine",
) -> str:
    """Return an alias/relative path without leaking a personal absolute path."""
    if not path:
        return ""
    text = str(path).replace("\\", "/")
    if root:
        cleaned_root = str(root).replace("\\", "/").rstrip("/")
        if text == cleaned_root:
            return f"<machine:{alias}>"
        if text.startswith(cleaned_root + "/"):
            return f"<machine:{alias}>/" + text[len(cleaned_root) + 1 :]
    sanitizer = Sanitizer(roots=None, alias=alias)
    return sanitizer.text(text)

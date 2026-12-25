"""Body text helpers: front matter, managed fields, links and custom zones.

Long-term documents are stored byte-for-byte.  These helpers only inspect
metadata the store needs (managed fields, reachable relative links and
user-owned customization zones) without rewriting the original text.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from .util import digest_of, resolve_relative

MANAGED_FIELDS_DEFAULT = ("id", "type", "status", "owner", "schema", "version")

_CUSTOM_START = re.compile(r"<!--\s*(?:meta-flow:)?custom:start\s*-->", re.IGNORECASE)
_CUSTOM_END = re.compile(r"<!--\s*(?:meta-flow:)?custom:end\s*-->", re.IGNORECASE)
_INLINE_LINK = re.compile(r"!?\[[^\]]*\]\(\s*<?([^)>\s]+)>?(?:\s+['\"][^'\"]*['\"])?\s*\)")
_REFERENCE_LINK = re.compile(r"^\s*\[[^\]]+\]:\s*<?(\S+?)>?(?:\s+.*)?$", re.MULTILINE)


def parse_front_matter(text: str) -> Tuple[Dict[str, str], str]:
    """Parse a simple ``---`` delimited key: value front matter block.

    Returns ``(fields, body_without_front_matter)``.  Files without front
    matter yield an empty mapping.  Values stay strings; callers compare
    canonical string forms so trivial formatting changes still count.
    """
    if not text.startswith("---\n") and not text.startswith("---\r\n"):
        return {}, text
    lines = text.splitlines(keepends=True)
    end = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end = idx
            break
    if end is None:
        return {}, text
    fields: Dict[str, str] = {}
    for line in lines[1:end]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in stripped:
            continue
        key, value = stripped.split(":", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        fields[key] = value
    return fields, "".join(lines[end + 1 :])


def managed_field_diff(
    old_text: str,
    new_text: str,
    managed_fields: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """Return managed-field changes between two body revisions."""
    names = tuple(managed_fields) if managed_fields is not None else MANAGED_FIELDS_DEFAULT
    old_fields, _ = parse_front_matter(old_text)
    new_fields, _ = parse_front_matter(new_text)
    diffs: List[Dict[str, Any]] = []
    for name in names:
        before = old_fields.get(name)
        after = new_fields.get(name)
        if before != after:
            diffs.append({"field": name, "before": before, "after": after})
    return diffs


def extract_links(text: str, body_path: str) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
    """Extract relative links reachable from a document.

    Returns ``(reachable, external)``.  Each reachable entry has ``raw`` and
    resolved ``path`` (relative to the document root).  Links that escape the
    root raise ``ValueError`` so callers can reject them as unapproved.
    """
    raw_targets: List[str] = []
    for match in _INLINE_LINK.finditer(text):
        raw_targets.append(match.group(1).strip())
    for match in _REFERENCE_LINK.finditer(text):
        raw_targets.append(match.group(1).strip())

    reachable: Dict[str, Dict[str, str]] = {}
    external: Dict[str, Dict[str, str]] = {}
    for raw in raw_targets:
        if raw.startswith(("http://", "https://", "mailto:", "#", "data:")):
            external.setdefault(raw, {"raw": raw})
            continue
        resolved = resolve_relative(body_path, raw)
        reachable.setdefault(
            resolved, {"raw": raw, "path": resolved, "digest": digest_of(resolved)}
        )
    return (
        [reachable[k] for k in sorted(reachable)],
        [external[k] for k in sorted(external)],
    )


def customization_zones(text: str) -> List[Dict[str, Any]]:
    """Return user customization zones delimited by custom markers."""
    zones: List[Dict[str, Any]] = []
    cursor = 0
    while True:
        start = _CUSTOM_START.search(text, cursor)
        if not start:
            break
        end = _CUSTOM_END.search(text, start.end())
        if not end:
            zones.append(
                {
                    "start": start.start(),
                    "end": len(text),
                    "content": text[start.end() :],
                    "closed": False,
                }
            )
            break
        zones.append(
            {
                "start": start.start(),
                "end": end.end(),
                "content": text[start.end() : end.start()],
                "closed": True,
            }
        )
        cursor = end.end()
    return zones


def customization_diff(old_text: str, new_text: str) -> List[Dict[str, Any]]:
    """Compare customization zone payloads between two body revisions."""
    old_zones = customization_zones(old_text)
    new_zones = customization_zones(new_text)
    diffs: List[Dict[str, Any]] = []
    for idx, (before, after) in enumerate(zip(old_zones, new_zones)):
        if before["content"] != after["content"]:
            diffs.append(
                {
                    "zone": idx,
                    "before_digest": digest_of(before["content"]),
                    "after_digest": digest_of(after["content"]),
                }
            )
    if len(old_zones) != len(new_zones):
        diffs.append({"zone_count_before": len(old_zones), "zone_count_after": len(new_zones)})
    return diffs

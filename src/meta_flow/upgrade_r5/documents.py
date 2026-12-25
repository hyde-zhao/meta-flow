"""Three-way comparison and merge for managed sectioned documents.

Managed documents delimit tool-owned and user-owned sections with HTML comment
markers. Text outside any marker is user-owned. Files without markers are
treated as one managed section (whole-file three-way merge); if both sides
changed the same file the result is a conflict for the owner to decide.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from . import errors
from .digest import object_digest

_START_RE = re.compile(r"^\s*<!--\s*mf:(managed|user):start\s+id=([A-Za-z0-9_.-]+)\s*-->\s*$")
_END_RE = re.compile(r"^\s*<!--\s*mf:(managed|user):end\s+id=([A-Za-z0-9_.-]+)\s*-->\s*$")


@dataclass(frozen=True)
class RawToken:
    text: str


@dataclass(frozen=True)
class BlockToken:
    kind: str  # managed | user
    block_id: str
    start_line: str
    inner: str
    end_line: str


@dataclass(frozen=True)
class ParsedDocument:
    tokens: tuple[RawToken | BlockToken, ...]
    has_markers: bool
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error


@dataclass(frozen=True)
class _LogicalBlock:
    kind: str
    block_id: str
    inner: str


@dataclass
class MergeOutcome:
    ok: bool
    merged: bytes | None = None
    code: str | None = None
    message: str = ""
    merged_sections: list[str] = field(default_factory=list)
    preserved_sections: list[str] = field(default_factory=list)
    conflict_section: str | None = None
    user_section_digest: str | None = None
    changed: bool = False
    detail: dict[str, Any] = field(default_factory=dict)


def parse_document(data: bytes) -> ParsedDocument:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return ParsedDocument(tokens=(), has_markers=False, error="binary_or_non_utf8")
    tokens: list[RawToken | BlockToken] = []
    raw_lines: list[str] = []
    in_block: tuple[str, str, str, list[str]] | None = None
    seen_ids: set[str] = set()

    def flush_raw() -> None:
        if raw_lines:
            tokens.append(RawToken("".join(raw_lines)))
            raw_lines.clear()

    for line in text.splitlines(keepends=True):
        start = _START_RE.match(line.rstrip("\r\n"))
        end = _END_RE.match(line.rstrip("\r\n"))
        if start:
            if in_block is not None:
                return ParsedDocument((), True, error="nested_block")
            flush_raw()
            kind, block_id = start.group(1), start.group(2)
            if block_id in seen_ids:
                return ParsedDocument((), True, error=f"duplicate_block:{block_id}")
            seen_ids.add(block_id)
            in_block = (kind, block_id, line, [])
            continue
        if end:
            if in_block is None:
                return ParsedDocument((), True, error="unmatched_end")
            kind, block_id, start_line, inner_lines = in_block
            if (end.group(1), end.group(2)) != (kind, block_id):
                return ParsedDocument((), True, error="mismatched_end")
            tokens.append(BlockToken(kind, block_id, start_line, "".join(inner_lines), line))
            in_block = None
            continue
        if in_block is not None:
            in_block[3].append(line)
        else:
            raw_lines.append(line)
    if in_block is not None:
        return ParsedDocument((), True, error="unterminated_block")
    flush_raw()
    has_markers = any(isinstance(t, BlockToken) for t in tokens)
    return ParsedDocument(tuple(tokens), has_markers)


def _logical_blocks(parsed: ParsedDocument) -> list[_LogicalBlock]:
    if not parsed.has_markers:
        text = "".join(t.text for t in parsed.tokens if isinstance(t, RawToken))
        return [_LogicalBlock("managed", "whole", text)]
    blocks: list[_LogicalBlock] = []
    raw_index = 0
    for token in parsed.tokens:
        if isinstance(token, BlockToken):
            blocks.append(_LogicalBlock(token.kind, token.block_id, token.inner))
        else:
            blocks.append(_LogicalBlock("user", f"raw-{raw_index}", token.text))
            raw_index += 1
    return blocks


def _user_content_digest(blocks: list[_LogicalBlock]) -> str:
    user_items = [[b.block_id, b.inner] for b in blocks if b.kind == "user"]
    return object_digest(user_items)


def _render_marker_document(
    parsed: ParsedDocument, merged_values: dict[tuple[str, str], str]
) -> bytes:
    parts: list[str] = []
    raw_index = 0
    for token in parsed.tokens:
        if isinstance(token, RawToken):
            parts.append(merged_values.get(("user", f"raw-{raw_index}"), token.text))
            raw_index += 1
        else:
            inner = merged_values.get((token.kind, token.block_id), token.inner)
            parts.append(token.start_line)
            parts.append(inner)
            parts.append(token.end_line)
    return "".join(parts).encode("utf-8")


def current_only_changed_user_sections(base: bytes, current: bytes) -> bool:
    """True when a customizable marker document only changed user-owned parts."""
    base_parsed = parse_document(base)
    current_parsed = parse_document(current)
    if not base_parsed.ok or not current_parsed.ok:
        return False
    if not base_parsed.has_markers or not current_parsed.has_markers:
        return False
    base_blocks = {(b.kind, b.block_id): b.inner for b in _logical_blocks(base_parsed)}
    current_blocks = {(b.kind, b.block_id): b.inner for b in _logical_blocks(current_parsed)}
    if {k for k in base_blocks if k[0] == "managed"} != {
        k for k in current_blocks if k[0] == "managed"
    }:
        return False
    for key, inner in base_blocks.items():
        if key[0] == "managed" and current_blocks.get(key) != inner:
            return False
    return True


def _check_candidate_preserves_user_sections(
    base: bytes, candidate: bytes
) -> MergeOutcome | None:
    base_parsed = parse_document(base)
    candidate_parsed = parse_document(candidate)
    if not base_parsed.ok:
        return MergeOutcome(
            ok=False,
            code=errors.CONFLICT_UNPARSEABLE,
            message=f"baseline unparseable: {base_parsed.error}",
            detail={"parse_error": base_parsed.error, "side": "baseline"},
        )
    if not candidate_parsed.ok:
        return MergeOutcome(
            ok=False,
            code=errors.CONFLICT_UNPARSEABLE,
            message=f"candidate unparseable: {candidate_parsed.error}",
            detail={"parse_error": candidate_parsed.error, "side": "candidate"},
        )
    if base_parsed.has_markers != candidate_parsed.has_markers:
        return MergeOutcome(
            ok=False,
            code=errors.CONFLICT_STRUCTURE,
            message="section markers differ between baseline and candidate",
        )
    if not base_parsed.has_markers:
        return None

    def user_blocks(parsed: ParsedDocument) -> list[tuple[str, str, str]]:
        return [
            (block.kind, block.block_id, block.inner)
            for block in _logical_blocks(parsed)
            if block.kind == "user"
        ]

    if user_blocks(base_parsed) != user_blocks(candidate_parsed):
        return MergeOutcome(
            ok=False,
            code=errors.CONFLICT_TOOL_MODIFIED_USER,
            message="candidate modifies user-owned sections",
            detail={"baseline_user_sections": user_blocks(base_parsed),
                    "candidate_user_sections": user_blocks(candidate_parsed)},
        )
    return None


def three_way_merge(base: bytes | None, current: bytes, candidate: bytes) -> MergeOutcome:
    """Merge candidate (target) into current against the installed baseline."""

    if base is None:
        return MergeOutcome(ok=False, code=errors.CONFLICT_MISSING_BASELINE,
                            message="baseline content missing; owner decision required")

    # Exact fast paths (no merge needed).
    if current == base:
        if candidate == base:
            return MergeOutcome(ok=True, merged=current, changed=False)
        guard = _check_candidate_preserves_user_sections(base, candidate)
        if guard is not None:
            return guard
        return MergeOutcome(ok=True, merged=candidate, changed=(candidate != current))
    if candidate == base:
        return MergeOutcome(ok=True, merged=current, changed=False,
                            preserved_sections=["customization"])
    if current == candidate:
        return MergeOutcome(ok=True, merged=current, changed=False)

    base_parsed = parse_document(base)
    current_parsed = parse_document(current)
    candidate_parsed = parse_document(candidate)
    if not base_parsed.ok:
        return MergeOutcome(
            ok=False,
            code=errors.CONFLICT_UNPARSEABLE,
            message=f"baseline unparseable: {base_parsed.error}",
            detail={"parse_error": base_parsed.error, "side": "baseline"},
        )
    if not candidate_parsed.ok:
        return MergeOutcome(
            ok=False,
            code=errors.CONFLICT_UNPARSEABLE,
            message=f"candidate unparseable: {candidate_parsed.error}",
            detail={"parse_error": candidate_parsed.error, "side": "candidate"},
        )
    if not current_parsed.ok:
        return MergeOutcome(
            ok=False,
            code=errors.CONFLICT_UNPARSEABLE,
            message=f"current unparseable: {current_parsed.error}",
            detail={"parse_error": current_parsed.error, "side": "current"},
        )

    marker_docs = (base_parsed.has_markers, current_parsed.has_markers,
                   candidate_parsed.has_markers)
    if any(marker_docs) and not all(marker_docs):
        return MergeOutcome(
            ok=False,
            code=errors.CONFLICT_STRUCTURE,
            message="section markers differ between baseline, current and candidate",
            detail={"markers": {"baseline": marker_docs[0], "current": marker_docs[1],
                                "candidate": marker_docs[2]}},
        )

    if not all(marker_docs):
        # Plain whole-file blob: both sides changed the same section.
        if current == candidate:
            return MergeOutcome(ok=True, merged=current, changed=False)
        return MergeOutcome(
            ok=False,
            code=errors.CONFLICT_SAME_SECTION,
            message="both current and candidate changed the same file section",
            conflict_section="whole",
            detail={"section": "whole"},
        )

    base_blocks = _logical_blocks(base_parsed)
    current_blocks = _logical_blocks(current_parsed)
    candidate_blocks = _logical_blocks(candidate_parsed)
    base_map = {(b.kind, b.block_id): b for b in base_blocks}
    current_map = {(b.kind, b.block_id): b for b in current_blocks}
    candidate_map = {(b.kind, b.block_id): b for b in candidate_blocks}

    base_keys = [(b.kind, b.block_id) for b in base_blocks]
    current_keys = [(b.kind, b.block_id) for b in current_blocks]
    candidate_keys = [(b.kind, b.block_id) for b in candidate_blocks]

    # Candidate must not alter user-owned content (blocks or raw text).
    for key, block in candidate_map.items():
        if key[0] != "user":
            continue
        base_block = base_map.get(key)
        if base_block is None or base_block.inner != block.inner:
            return MergeOutcome(
                ok=False,
                code=errors.CONFLICT_TOOL_MODIFIED_USER,
                message=f"candidate modifies user-owned section {key[1]}",
                conflict_section=key[1],
                detail={"section": key[1]},
            )
    user_keys_base = [k for k in base_keys if k[0] == "user"]
    user_keys_candidate = [k for k in candidate_keys if k[0] == "user"]
    if user_keys_base != user_keys_candidate:
        return MergeOutcome(
            ok=False,
            code=errors.CONFLICT_TOOL_MODIFIED_USER,
            message="candidate adds, removes or reorders user-owned sections",
            detail={"baseline_user_sections": [k[1] for k in user_keys_base],
                    "candidate_user_sections": [k[1] for k in user_keys_candidate]},
        )

    # Current must not restructure the document when the candidate also changes.
    if current_keys != base_keys:
        return MergeOutcome(
            ok=False,
            code=errors.CONFLICT_STRUCTURE,
            message="current changed document structure and candidate changed content",
            detail={"baseline_keys": [f"{k[0]}:{k[1]}" for k in base_keys],
                    "current_keys": [f"{k[0]}:{k[1]}" for k in current_keys]},
        )

    # Candidate deletion of a managed block: allowed only if current is untouched.
    for key in base_keys:
        if key[0] != "managed":
            continue
        if key not in candidate_map:
            if current_map[key].inner != base_map[key].inner:
                return MergeOutcome(
                    ok=False,
                    code=errors.CONFLICT_SAME_SECTION,
                    message=f"candidate removes section {key[1]} but current customized it",
                    conflict_section=key[1],
                    detail={"section": key[1], "reason": "removed_by_candidate"},
                )

    merged_values: dict[tuple[str, str], str] = {}
    merged_sections: list[str] = []
    preserved_sections: list[str] = []
    for key in candidate_keys:
        kind, block_id = key
        cand_block = candidate_map[key]
        if kind == "user":
            merged_values[key] = current_map[key].inner
            continue
        base_block = base_map.get(key)
        current_block = current_map.get(key)
        if base_block is None:
            # New managed section introduced by candidate.
            merged_values[key] = cand_block.inner
            merged_sections.append(block_id)
            continue
        if current_block is None:
            merged_values[key] = cand_block.inner
            merged_sections.append(block_id)
            continue
        base_inner = base_block.inner
        current_inner = current_block.inner
        cand_inner = cand_block.inner
        if cand_inner == base_inner:
            merged_values[key] = current_inner
            if current_inner != base_inner:
                preserved_sections.append(block_id)
        elif current_inner == base_inner or current_inner == cand_inner:
            merged_values[key] = cand_inner
            merged_sections.append(block_id)
        else:
            return MergeOutcome(
                ok=False,
                code=errors.CONFLICT_SAME_SECTION,
                message=f"both current and candidate changed managed section {block_id}",
                conflict_section=block_id,
                detail={"section": block_id},
            )

    merged_bytes = _render_marker_document(candidate_parsed, merged_values)
    current_user_digest = _user_content_digest(current_blocks)
    merged_parsed = parse_document(merged_bytes)
    if not merged_parsed.ok:
        return MergeOutcome(
            ok=False,
            code=errors.CONFLICT_UNPARSEABLE,
            message=f"merged document unparseable: {merged_parsed.error}",
            detail={"parse_error": merged_parsed.error, "side": "merged"},
        )
    merged_user_digest = _user_content_digest(_logical_blocks(merged_parsed))
    if merged_user_digest != current_user_digest:
        return MergeOutcome(
            ok=False,
            code=errors.CONFLICT_TOOL_MODIFIED_USER,
            message="merged document user-section digest mismatch",
            detail={"current_user_digest": current_user_digest,
                    "merged_user_digest": merged_user_digest},
        )
    if merged_bytes == current:
        return MergeOutcome(ok=True, merged=merged_bytes, changed=False,
                            user_section_digest=current_user_digest,
                            preserved_sections=preserved_sections)
    return MergeOutcome(
        ok=True,
        merged=merged_bytes,
        changed=True,
        merged_sections=merged_sections,
        preserved_sections=preserved_sections,
        user_section_digest=current_user_digest,
        detail={"merged_sections": merged_sections, "preserved_sections": preserved_sections,
                "user_section_digest": current_user_digest},
    )

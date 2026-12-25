"""Managed entry / user-section comparison helpers (SPEC-R5-HOST).

Canonical installed entries carry a managed body and a user section::

    # Meta Flow ... heading

    <!-- mf:managed:start id=body -->
    ... canonical rule body + render markers ...
    <!-- mf:managed:end id=body -->
    <!-- mf:user:start id=custom -->
    ... user customised text (preserved by upgrade) ...
    <!-- mf:user:end id=custom -->

Only the content between the user-section markers is user owned.  For a
candidate comparison both sides are reduced with :func:`entry_compare_digest`
by removing exactly that inner user content; every other byte (heading,
managed body, render markers, boundaries) must match.  Files without canonical
managed markers keep the legacy full-content digest rule.

The marker constants come from :mod:`meta_flow.host_adapter.artifacts` so this
module and the HostAdapter generator share one source (DESIGN-R5-ENTRY §3.2).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..host_adapter.artifacts import (
    MANAGED_BODY_END,
    MANAGED_BODY_START,
    RENDER_END,
    RENDER_START_RE,
    USER_SECTION,
)
from .fsutil import sha256_text

_user_lines = [line for line in USER_SECTION.strip().splitlines() if line.strip()]
USER_SECTION_START = _user_lines[0]
USER_SECTION_END = _user_lines[-1]

# Candidate manifest entry field carrying :func:`entry_compare_digest` output.
MANAGED_SHA_FIELD = "managed_sha256"


@dataclass(frozen=True)
class EntryDigest:
    """Result of reducing one entry document for candidate comparison."""

    digest: str | None
    kind: str  # sectioned | render_block | plain | malformed
    problem: str | None = None
    user_section_present: bool = False
    managed_region: str = field(default="", repr=False)
    analysis_text: str = field(default="", repr=False)

    @property
    def has_managed_region(self) -> bool:
        return self.kind in ("sectioned", "render_block")


def _malformed(text: str, problem: str, *, kind: str = "malformed") -> EntryDigest:
    return EntryDigest(
        digest=None,
        kind=kind,
        problem=problem,
        analysis_text=text,
    )


def entry_compare_digest(text: str) -> EntryDigest:
    """Reduce ``text`` by removing only the inner user-section content.

    * Canonical files with managed markers -> ``kind="sectioned"`` (managed
      body markers) or ``"render_block"`` (render markers only).  The returned
      digest covers heading, managed body, markers and the user-section marker
      pair, but not the text between the user markers.
    * Plain files without any canonical managed marker -> ``kind="plain"`` and
      the digest is the full text digest (legacy/compatibility behaviour).
    * Partial, duplicated or ordered-wrong markers -> ``problem`` set and
      ``digest=None`` (callers must fail closed).
    """

    if not isinstance(text, str):
        return _malformed("", "entry_text_unreadable")
    has_body_start = MANAGED_BODY_START in text
    has_body_end = MANAGED_BODY_END in text
    render_starts = RENDER_START_RE.findall(text)
    render_ends = text.count(RENDER_END)
    has_any_marker = (
        has_body_start or has_body_end or bool(render_starts) or render_ends > 0
    )
    if not has_any_marker:
        return EntryDigest(
            digest=sha256_text(text),
            kind="plain",
            problem=None,
            user_section_present=False,
            managed_region="",
            analysis_text=text,
        )

    managed_start = 0
    managed_end = 0
    if has_body_start or has_body_end:
        if text.count(MANAGED_BODY_START) != 1 or text.count(MANAGED_BODY_END) != 1:
            return _malformed(text, "managed_body_markers_malformed")
        managed_start = text.index(MANAGED_BODY_START)
        end_at = text.index(MANAGED_BODY_END)
        if end_at < managed_start:
            return _malformed(text, "managed_body_markers_out_of_order")
        managed_end = end_at + len(MANAGED_BODY_END)
        kind = "sectioned"
        if render_starts or render_ends:
            if len(render_starts) != 1 or render_ends != 1:
                return _malformed(text, "render_markers_malformed")
            render_match = RENDER_START_RE.search(text)
            assert render_match is not None
            render_end_at = text.find(RENDER_END, render_match.end())
            if render_end_at < render_match.end():
                return _malformed(text, "render_markers_out_of_order")
            if not (
                managed_start <= render_match.start()
                and render_end_at + len(RENDER_END) <= managed_end
            ):
                return _malformed(text, "render_markers_outside_managed_body")
    else:
        if len(render_starts) != 1 or render_ends != 1:
            return _malformed(text, "render_markers_malformed")
        render_match = RENDER_START_RE.search(text)
        assert render_match is not None
        render_end_at = text.find(RENDER_END, render_match.end())
        if render_end_at < render_match.end():
            return _malformed(text, "render_markers_out_of_order")
        managed_start = render_match.start()
        managed_end = render_end_at + len(RENDER_END)
        kind = "render_block"

    managed_region = text[managed_start:managed_end]

    user_start_count = text.count(USER_SECTION_START)
    user_end_count = text.count(USER_SECTION_END)
    user_present = user_start_count > 0 or user_end_count > 0
    if user_present:
        if user_start_count != 1 or user_end_count != 1:
            return _malformed(text, "user_section_markers_malformed")
        user_start = text.index(USER_SECTION_START)
        user_end = text.index(USER_SECTION_END)
        if user_end < user_start:
            return _malformed(text, "user_section_markers_out_of_order")
        if user_start < managed_end:
            return _malformed(text, "user_section_overlaps_managed_body")
        skeleton = text[: user_start + len(USER_SECTION_START)] + text[user_end:]
    else:
        skeleton = text

    return EntryDigest(
        digest=sha256_text(skeleton),
        kind=kind,
        problem=None,
        user_section_present=user_present,
        managed_region=managed_region,
        analysis_text=managed_region,
    )


def entry_analysis_text(text: str) -> str:
    """Text used for rule version / role / reference extraction.

    Canonical entries contribute only their managed region so user-section
    text cannot supply or alter role rules.  Plain/legacy entries keep the
    full text, and malformed entries also return full text (the malformed
    marker finding already fails closed).
    """

    info = entry_compare_digest(text)
    if info.problem or not info.analysis_text:
        return text
    return info.analysis_text


__all__ = [
    "EntryDigest",
    "MANAGED_SHA_FIELD",
    "USER_SECTION_END",
    "USER_SECTION_START",
    "entry_analysis_text",
    "entry_compare_digest",
]

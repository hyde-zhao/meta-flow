"""Compatibility and rollback preservation for exit kinds (SPEC-R5-EXIT)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .util import jsonable


@dataclass(frozen=True)
class CompatibilityDecision:
    exit_kind: str
    supported_kinds: tuple[str, ...]
    compatible: bool
    mode: str  # read_write | read_only
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return jsonable(self)


def check_exit_compatibility(
    exit_kind: str, supported_kinds: Iterable[str]
) -> CompatibilityDecision:
    """Older tools that cannot interpret an exit kind stay read-only."""
    supported = tuple(dict.fromkeys(str(k) for k in supported_kinds))
    kind = str(exit_kind)
    if kind in supported:
        return CompatibilityDecision(
            exit_kind=kind,
            supported_kinds=supported,
            compatible=True,
            mode="read_write",
            reason="退出类型可解释，按当前规则读取",
        )
    return CompatibilityDecision(
        exit_kind=kind,
        supported_kinds=supported,
        compatible=False,
        mode="read_only",
        reason=(
            f"旧工具无法解释退出类型 {kind}，只读保留新事件与撤权，"
            "不回退或重放空阶段"
        ),
    )


def rollback_preview(closed_event_payload: Mapping[str, Any]) -> dict[str, Any]:
    """Preview rollback that keeps the new exit event and revocations.

    Rollback never replays empty stages/skipped phases and never reopens a
    closed roadmap by fabricating records.
    """
    audit = closed_event_payload.get("internal_audit") or {}
    items = audit.get("items") or []
    revoked: list[str] = []
    for item in items:
        disposition = item.get("disposition") or {}
        if disposition.get("action") == "revoke" or item.get("classification") == "revoked":
            item_id = item.get("item_id")
            if item_id and item_id not in revoked:
                revoked.append(str(item_id))
    return {
        "mode": "read_only",
        "exit_event_preserved": True,
        "exit_id": audit.get("exit_id") or closed_event_payload.get("exit_id"),
        "exit_kind": audit.get("exit_kind"),
        "actual_phase": audit.get("actual_phase"),
        "skipped": list(audit.get("skipped") or []),
        "preserved_revocations": revoked,
        "preserved_exit_event": {
            "kind": "roadmap.exit.closed",
            "exit_id": audit.get("exit_id") or closed_event_payload.get("exit_id"),
        },
        "replay_empty_stages": False,
        "note": "回退保留新退出事件和撤权，不重放空阶段",
    }

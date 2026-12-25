"""Fail-closed helpers for Rebuild and recovery inputs.

Business snapshots never carry credentials or execution rights. Old leases,
heartbeats, events, business snapshots and recent Git commits are never an
authority source (security card INV-4 / N6).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .errors import AuthorityDenied, Code

AUTHORITY_SNAPSHOT_KEYS = frozenset(
    {
        "authority",
        "execution_authority",
        "execution_credential",
        "execution_credentials",
        "execution_right",
        "execution_rights",
        "credential",
        "credentials",
        "lease",
        "leases",
        "lease_id",
        "heartbeat",
        "heartbeats",
        "token",
        "tokens",
        "session_token",
        "retire_credential",
        "activation_receipt",
        "activations",
        "moves",
        "revocations",
        "events",
        "event",
        "signature",
        "fence",
    }
)

FORBIDDEN_PROOF_KINDS = frozenset(
    {
        "git_commit",
        "git",
        "old_lease",
        "old_leases",
        "old_heartbeat",
        "old_heartbeats",
        "old_event",
        "old_events",
        "old_snapshot",
        "business_snapshot",
        "snapshot",
    }
)


def authorized_snapshot_paths(value: Any, prefix: str = "") -> list[str]:
    """Return paths of authority/credential-shaped keys inside a mapping."""
    found: list[str] = []
    if isinstance(value, Mapping):
        for raw_key, child in value.items():
            key = str(raw_key)
            normalized = key.strip().lower().replace("-", "_")
            here = f"{prefix}.{key}" if prefix else key
            if normalized in AUTHORITY_SNAPSHOT_KEYS:
                found.append(here)
                continue
            found.extend(authorized_snapshot_paths(child, here))
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            if isinstance(child, (Mapping, list, tuple)):
                found.extend(authorized_snapshot_paths(child, f"{prefix}[{index}]"))
    return found


def reject_authority_material_in_snapshot(value: Any, *, obj: str) -> None:
    paths = authorized_snapshot_paths(value)
    if paths:
        raise AuthorityDenied(
            "snapshot carries credentials or authority records",
            code=Code.CREDENTIAL_IN_SNAPSHOT,
            obj=obj,
            rule=(
                "contracts, valid snapshots and rebuild inputs must not carry "
                "credentials, tokens, leases, heartbeats or execution rights"
            ),
            alternative=(
                "strip authority material from the snapshot; obtain execution "
                "right only from the protected registration and current session"
            ),
            evidence=f"paths={','.join(paths[:8])}",
            details={"paths": paths},
        )


def reject_forbidden_proof(proof_kind: str | None, git_commit: str | None) -> None:
    if git_commit:
        raise AuthorityDenied(
            "recent Git commit cannot substitute for handoff or isolation",
            code=Code.INVALID_AUTHORITY_SOURCE,
            obj="git_commit",
            rule=(
                "old leases, heartbeats, events, business snapshots and the "
                "latest Git commit never grant execution authority"
            ),
            alternative=(
                "use a registered MoveHome handoff or complete old-end "
                "isolation with a fresh protected registration"
            ),
            evidence=f"git_commit={git_commit}",
        )
    if proof_kind is not None and proof_kind.strip().lower() in FORBIDDEN_PROOF_KINDS:
        raise AuthorityDenied(
            "old record cannot be used as an authority source",
            code=Code.INVALID_AUTHORITY_SOURCE,
            obj=f"proof_kind={proof_kind}",
            rule=(
                "old leases, heartbeats, events, business snapshots and the "
                "latest Git commit never grant execution authority"
            ),
            alternative=(
                "perform MoveHome to register the handoff or complete old-end "
                "isolation, then acquire with a fresh session"
            ),
            evidence=f"proof_kind={proof_kind}",
        )

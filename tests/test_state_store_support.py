"""Shared helpers for StateStore test modules (no test cases here)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from meta_flow.state_store import (
    DeterministicAuthorizer,
    StateStore,
    StateStoreError,
)

PROJECT = "proj-A"


def make_store(
    tmp_path: Path,
    project: str = PROJECT,
    *,
    authorizer: Optional[Any] = None,
    binding_check: Optional[Any] = None,
    work_root: Optional[Path] = None,
    export_dir: Optional[Path] = None,
    export_hook: Optional[Any] = None,
    db_name: Optional[str] = None,
) -> StateStore:
    db_path = tmp_path / (db_name or f"{project}.sqlite")
    if authorizer is None:
        authorizer = DeterministicAuthorizer(allow_all=True)
    return StateStore(
        project,
        db_path,
        authorizer=authorizer,
        binding_check=binding_check,
        work_root=work_root,
        export_dir=export_dir,
        export_hook=export_hook,
    )


def envelope(
    project: str = PROJECT,
    request_id: str = "req-1",
    *,
    generation: int = 1,
    operation: str = "commit",
    payload_digest: str = "pd-1",
    actor: str = "worker-1",
    session: str = "sess-1",
    **extra: Any,
) -> Dict[str, Any]:
    base = {
        "project": project,
        "operation": operation,
        "requestId": request_id,
        "payloadDigest": payload_digest,
        "generation": generation,
        "actor": actor,
        "session": session,
    }
    base.update(extra)
    return base


def upsert(
    kind: str,
    ident: str,
    data: Dict[str, Any],
    *,
    expected_rev: Optional[int] = None,
) -> Dict[str, Any]:
    change: Dict[str, Any] = {"kind": kind, "id": ident, "data": data}
    if expected_rev is not None:
        change["expectedRev"] = expected_rev
    return change


def do_commit(
    store: StateStore,
    request_id: str,
    changes: Optional[List[Dict[str, Any]]] = None,
    *,
    body_refs: Optional[List[Dict[str, Any]]] = None,
    evidence_refs: Optional[List[Dict[str, Any]]] = None,
    generation: Optional[int] = None,
    **envelope_extra: Any,
) -> Dict[str, Any]:
    gen = store.generation if generation is None else generation
    env = envelope(
        store.project,
        request_id,
        generation=gen,
        payload_digest=f"pd-{request_id}",
        **envelope_extra,
    )
    return store.commit(
        env,
        changes=changes or [],
        body_refs=body_refs or [],
        evidence_refs=evidence_refs or [],
    )


def bootstrap_project(
    store: StateStore,
    project: str = PROJECT,
    *,
    version: str = "1.5.0",
    requirements: Iterable[str] = ("REQ-0033",),
    decisions: Iterable[str] = ("ADR-013",),
) -> Dict[str, Any]:
    """Seed the minimum effective project facts used across scenarios."""
    req_list = list(requirements)
    dec_list = list(decisions)
    changes = [
        upsert(
            "project",
            project,
            {
                "subprojects": ["meta-flow"],
                "version": version,
                "currentRoadmap": "R5",
                "currentPhase": "P3",
                "releaseStatus": "unreleased",
                "goalRelations": [],
                "requirementRefs": req_list,
                "decisionRefs": dec_list,
                "scope": {"applicability": ["meta-flow"]},
            },
        )
    ]
    for rid in req_list:
        changes.append(
            upsert(
                "requirement",
                rid,
                {
                    "title": f"Requirement {rid}",
                    "status": "effective",
                    "version": version,
                    "applicability": ["meta-flow"],
                },
            )
        )
    for did in dec_list:
        changes.append(
            upsert(
                "decision",
                did,
                {
                    "title": f"Decision {did}",
                    "status": "accepted",
                    "version": version,
                    "binding": True,
                },
            )
        )
    changes.append(
        upsert(
            "goal",
            "g1",
            {
                "statement": "Deliver consistent project store",
                "status": "active",
                "version": version,
                "requirementRefs": req_list,
                "decisionRefs": dec_list,
                "applicability": ["meta-flow"],
            },
        )
    )
    return do_commit(store, "bootstrap", changes)


def assert_error(callable_obj, code: str):
    try:
        callable_obj()
    except StateStoreError as exc:
        assert exc.code == code, f"expected {code}, got {exc.code}: {exc}"
        return exc
    raise AssertionError(f"expected StateStoreError({code}) was not raised")


def write_doc(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path

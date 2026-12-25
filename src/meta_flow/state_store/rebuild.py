"""Rebuild the current business view from documents + effective snapshot.

``rebuild(docSet, checkpoint, targetEmpty)`` only needs the long-term
documents and the effective business snapshot; it never touches the source
SQLite store, old task packages, object services or events.  Identical input
produces the same business digest; same ID with different content, unknown
schemas or corrupt snapshots are quarantined.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .bodies import extract_links, managed_field_diff, parse_front_matter  # noqa: F401
from .checkpoint import (
    EXCLUDED_KINDS,
    checkpoint_digest,
    compute_business,
)
from .errors import (
    CORRUPT_CHECKPOINT,
    PATH_NOT_APPROVED,
    PROJECT_MISMATCH,
    QUARANTINE,
    TARGET_NOT_EMPTY,
    UNKNOWN_SCHEMA,
    StateStoreError,
)
from .store import StateStore
from .util import (
    CHECKPOINT_SCHEMA,
    PROJECT_DECLARATION_SCHEMA,
    canonical_json,
    digest_of,
    find_duplicate_ids,
    normalize_rel_path,
    sha256_hex,
    to_bytes,
    utc_now,
)

_REQUIRED_CHECKPOINT_KEYS = (
    "schema",
    "projectId",
    "snapshotId",
    "revision",
    "parentDigest",
    "bodyRefs",
    "business",
    "digest",
)

_CATEGORY_TO_KIND = {
    "goals": "goal",
    "requirements": "requirement",
    "decisions": "decision",
    "todos": "work",
    "responsibilities": "responsibility",
    "dependencies": "dependency",
    "effectiveConclusions": "conclusion",
}


def _quarantine(
    target: Optional[Path],
    code: str,
    message: str,
    reasons: List[Dict[str, Any]],
    **kwargs: Any,
) -> StateStoreError:
    report = {"code": code, "message": message, "reasons": reasons, **kwargs}
    if target is not None:
        try:
            target.mkdir(parents=True, exist_ok=True)
            (target / "quarantine.json").write_text(
                canonical_json(report), encoding="utf-8"
            )
        except OSError:  # pragma: no cover
            pass
    return StateStoreError(
        code,
        message,
        rule="rebuild validates format, digest, body and associations",
        alternative="restore a valid document set and snapshot; keep corrupt input isolated",
        details={"reasons": reasons, **kwargs},
    )


def _load_doc_set(doc_set: Any) -> Dict[str, bytes]:
    if isinstance(doc_set, (str, os.PathLike)):
        root = Path(doc_set)
        if not root.is_dir():
            raise StateStoreError(
                QUARANTINE,
                f"docSet directory does not exist: {root}",
                obj=str(root),
                rule="documents and snapshot are the only inputs",
            )
        docs: Dict[str, bytes] = {}
        for path in sorted(root.rglob("*")):
            if path.is_file():
                rel = path.relative_to(root).as_posix()
                docs[rel] = path.read_bytes()
        return docs
    if isinstance(doc_set, dict):
        out: Dict[str, bytes] = {}
        for key, value in doc_set.items():
            out[str(key)] = to_bytes(value)
        return out
    raise StateStoreError(QUARANTINE, "docSet must be a mapping or a directory path")


def _normalize_docs(
    docs: Dict[str, bytes], target: Optional[Path]
) -> Dict[str, bytes]:
    normalized: Dict[str, bytes] = {}
    reasons: List[Dict[str, Any]] = []
    for raw_path, content in docs.items():
        try:
            rel = normalize_rel_path(raw_path)
        except ValueError as exc:
            reasons.append({"reason": "invalid_path", "path": raw_path, "detail": str(exc)})
            continue
        if rel in normalized and normalized[rel] != content:
            reasons.append({"reason": "same_path_different_content", "path": rel})
            continue
        normalized[rel] = content
    if reasons:
        raise _quarantine(target, QUARANTINE, "document set quarantined", reasons)
    return normalized


def _parse_project_declaration(
    docs: Dict[str, bytes], target: Optional[Path]
) -> Dict[str, Any]:
    for name in ("project.json", "PROJECT.json", "project.yaml"):
        if name not in docs:
            continue
        raw = docs[name]
        if name.endswith(".json"):
            try:
                data = json.loads(raw.decode("utf-8"))
            except Exception as exc:
                raise _quarantine(
                    target,
                    QUARANTINE,
                    "project declaration is not valid JSON",
                    [{"reason": "project_declaration_invalid", "path": name, "detail": str(exc)}],
                ) from exc
        else:
            data = {}
            for line in raw.decode("utf-8").splitlines():
                if ":" in line and not line.strip().startswith("#"):
                    key, value = line.split(":", 1)
                    data[key.strip()] = value.strip().strip("'\"")
        fmt = data.get("format") or data.get("schema")
        project_id = data.get("projectId") or data.get("id")
        if fmt != PROJECT_DECLARATION_SCHEMA:
            raise _quarantine(
                target,
                UNKNOWN_SCHEMA,
                f"unknown project declaration schema: {fmt!r}",
                [{"reason": "unknown_schema", "path": name, "schema": fmt}],
            )
        if not project_id:
            raise _quarantine(
                target,
                QUARANTINE,
                "project declaration is missing projectId",
                [{"reason": "project_id_missing", "path": name}],
            )
        return {"projectId": str(project_id), "format": fmt, "path": name}
    raise _quarantine(
        target,
        QUARANTINE,
        "project declaration not found in document set",
        [{"reason": "project_declaration_missing"}],
    )


def _check_duplicate_doc_ids(docs: Dict[str, bytes], target: Optional[Path]) -> None:
    seen: Dict[str, Tuple[str, str]] = {}
    reasons: List[Dict[str, Any]] = []
    for path in sorted(docs):
        if not path.lower().endswith((".md", ".markdown")):
            continue
        try:
            text = docs[path].decode("utf-8")
        except UnicodeDecodeError:
            continue
        fields, _ = parse_front_matter(text)
        ident = fields.get("id")
        if not ident:
            continue
        digest = sha256_hex(docs[path])
        if ident in seen and seen[ident][1] != digest:
            reasons.append(
                {
                    "reason": "same_id_different_content",
                    "id": ident,
                    "paths": [seen[ident][0], path],
                }
            )
        else:
            seen.setdefault(ident, (path, digest))
    if reasons:
        raise _quarantine(target, QUARANTINE, "same document ID with different content", reasons)


def _validate_checkpoint_payload(
    payload: Any, target: Optional[Path]
) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise _quarantine(
            target, CORRUPT_CHECKPOINT, "checkpoint must be an object", [{"reason": "not_an_object"}]
        )
    schema = payload.get("schema")
    if schema != CHECKPOINT_SCHEMA:
        raise _quarantine(
            target,
            UNKNOWN_SCHEMA,
            f"unknown checkpoint schema: {schema!r}",
            [{"reason": "unknown_schema", "schema": schema}],
        )
    missing = [key for key in _REQUIRED_CHECKPOINT_KEYS if key not in payload]
    if missing:
        raise _quarantine(
            target,
            CORRUPT_CHECKPOINT,
            "checkpoint is missing required fields",
            [{"reason": "missing_fields", "fields": missing}],
        )
    computed = checkpoint_digest(payload)
    if computed != payload.get("digest"):
        raise _quarantine(
            target,
            CORRUPT_CHECKPOINT,
            "checkpoint digest mismatch",
            [{"reason": "corrupt_snapshot", "expected": payload.get("digest"), "computed": computed}],
        )
    expected_snapshot_id = f"snap-{str(payload.get('digest'))[:24]}"
    if payload.get("snapshotId") != expected_snapshot_id:
        raise _quarantine(
            target,
            CORRUPT_CHECKPOINT,
            "checkpoint snapshotId does not match its content digest",
            [
                {
                    "reason": "snapshot_id_mismatch",
                    "expected": expected_snapshot_id,
                    "actual": payload.get("snapshotId"),
                }
            ],
        )
    business = payload.get("business")
    if not isinstance(business, dict):
        raise _quarantine(
            target, CORRUPT_CHECKPOINT, "checkpoint business must be an object", [{"reason": "bad_business"}]
        )
    # historical defect fixtures must never enter the formal migration manifest
    fixture_reasons: List[Dict[str, Any]] = []
    for category, items in business.items():
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("kind") in EXCLUDED_KINDS or item.get("fixture") is True or item.get("isFixture") is True:
                fixture_reasons.append(
                    {
                        "reason": "fixture_in_formal_manifest",
                        "category": category,
                        "id": item.get("id"),
                        "kind": item.get("kind"),
                    }
                )
    if fixture_reasons:
        raise _quarantine(
            target,
            QUARANTINE,
            "defect fixtures must stay in isolated regression sets, not the migration manifest",
            fixture_reasons,
        )
    dup_reasons: List[Dict[str, Any]] = []
    for category in _CATEGORY_TO_KIND:
        items = business.get(category, []) or []
        if not isinstance(items, list):
            continue
        for dup in find_duplicate_ids([i for i in items if isinstance(i, dict)]):
            dup_reasons.append({"category": category, **dup})
    if dup_reasons:
        raise _quarantine(
            target, QUARANTINE, "same business ID with different content in snapshot", dup_reasons
        )
    return payload


def _doc_front_matter_ids(docs: Dict[str, bytes]) -> Dict[str, List[str]]:
    by_id: Dict[str, List[str]] = {}
    for path in sorted(docs):
        if not path.lower().endswith((".md", ".markdown")):
            continue
        try:
            text = docs[path].decode("utf-8")
        except UnicodeDecodeError:
            continue
        fields, _ = parse_front_matter(text)
        ident = fields.get("id")
        if ident:
            by_id.setdefault(ident, []).append(path)
    return by_id


def _dedupe_items(items: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen: Dict[str, Dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict) or "id" not in item:
            continue
        seen.setdefault(str(item["id"]), item)
    return [seen[key] for key in sorted(seen)]


def rebuild(
    doc_set: Any,
    checkpoint_payload: Any,
    target_empty: str | os.PathLike[str],
    *,
    project: Optional[str] = None,
) -> Dict[str, Any]:
    """Rebuild a fresh store in ``target_empty`` from documents + checkpoint."""
    target = Path(target_empty)
    if target.exists():
        if not target.is_dir() or any(target.iterdir()):
            raise StateStoreError(
                TARGET_NOT_EMPTY,
                f"rebuild target must be empty: {target}",
                obj=str(target),
                rule="rebuild happens in an empty directory",
                alternative="choose a new empty target directory",
            )
    else:
        target.mkdir(parents=True, exist_ok=True)

    if isinstance(checkpoint_payload, (str, os.PathLike)):
        try:
            payload = json.loads(Path(checkpoint_payload).read_text(encoding="utf-8"))
        except Exception as exc:
            raise _quarantine(
                target,
                CORRUPT_CHECKPOINT,
                f"cannot read checkpoint file: {exc}",
                [{"reason": "unreadable_checkpoint", "detail": str(exc)}],
            ) from exc
    else:
        payload = checkpoint_payload
    payload = _validate_checkpoint_payload(payload, target)
    project_id = str(payload["projectId"])
    if project is not None and project != project_id:
        raise _quarantine(
            target,
            PROJECT_MISMATCH,
            f"requested project {project!r} differs from checkpoint {project_id!r}",
            [{"reason": "project_mismatch", "requested": project, "checkpoint": project_id}],
        )

    docs = _normalize_docs(_load_doc_set(doc_set), target)
    declaration = _parse_project_declaration(docs, target)
    if declaration["projectId"] != project_id:
        raise _quarantine(
            target,
            PROJECT_MISMATCH,
            "document set project ID differs from checkpoint project ID",
            [
                {
                    "reason": "project_mismatch",
                    "documents": declaration["projectId"],
                    "checkpoint": project_id,
                }
            ],
        )
    _check_duplicate_doc_ids(docs, target)

    gaps: List[Dict[str, Any]] = []
    body_refs: List[Dict[str, Any]] = payload.get("bodyRefs", []) or []
    verified_bodies: Dict[str, Dict[str, Any]] = {}
    for ref in body_refs:
        body_id = str(ref.get("id"))
        version = int(ref.get("version", 0))
        try:
            path = normalize_rel_path(str(ref.get("path")))
        except ValueError as exc:
            raise _quarantine(
                target,
                QUARANTINE,
                f"body reference path is invalid: {exc}",
                [{"reason": "invalid_body_path", "id": body_id, "path": ref.get("path")}],
            ) from exc
        if path not in docs:
            gaps.append(
                {
                    "reason": "MISSING_BODY",
                    "id": body_id,
                    "version": version,
                    "path": path,
                    "detail": "required document bytes are not present; ledger built with gap",
                }
            )
            continue
        raw = docs[path]
        digest = sha256_hex(raw)
        if digest != ref.get("digest"):
            raise _quarantine(
                target,
                QUARANTINE,
                f"body digest mismatch for {body_id}@{path}",
                [
                    {
                        "reason": "body_digest_mismatch",
                        "id": body_id,
                        "version": version,
                        "path": path,
                        "expected": ref.get("digest"),
                        "actual": digest,
                    }
                ],
            )
        if ref.get("length") is not None and int(ref["length"]) != len(raw):
            raise _quarantine(
                target,
                QUARANTINE,
                f"body length mismatch for {body_id}@{path}",
                [
                    {
                        "reason": "body_length_mismatch",
                        "id": body_id,
                        "version": version,
                        "path": path,
                    }
                ],
            )
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = ""
        try:
            refs, _external = extract_links(text, path)
        except ValueError as exc:
            raise _quarantine(
                target,
                PATH_NOT_APPROVED,
                f"relative link escapes document root: {exc}",
                [{"reason": "link_escapes_root", "id": body_id, "path": path}],
            ) from exc
        verified_bodies[body_id] = {
            "raw": raw,
            "path": path,
            "refs": refs,
            "ref": ref,
        }

    business = payload["business"]
    categories = {category: _dedupe_items(business.get(category, []) or []) for category in _CATEGORY_TO_KIND}

    # verify relation endpoints inside the checkpoint business
    entity_ids = {("project", project_id)}
    for category, kind in _CATEGORY_TO_KIND.items():
        for item in categories[category]:
            entity_ids.add((kind, str(item["id"])))
    relation_reasons: List[Dict[str, Any]] = []
    relations = []
    for rel in business.get("relations", []) or []:
        src = (str(rel.get("src", {}).get("kind")), str(rel.get("src", {}).get("id")))
        dst = (str(rel.get("dst", {}).get("kind")), str(rel.get("dst", {}).get("id")))
        if src not in entity_ids or dst not in entity_ids:
            relation_reasons.append(
                {"reason": "relation_endpoint_missing", "src": list(src), "dst": list(dst), "rel": rel.get("rel")}
            )
        else:
            relations.append(rel)
    if relation_reasons:
        raise _quarantine(
            target, QUARANTINE, "snapshot relations cannot be located in rebuilt facts", relation_reasons
        )

    # open ledger first; missing bodies remain gaps and do not block the build
    db_path = target / "state.sqlite"
    store = StateStore(project_id, db_path, create=True)
    now = utc_now()
    try:
        baseline_entities: List[Dict[str, Any]] = []
        baseline_relations: List[Dict[str, Any]] = []
        with store.transaction() as conn:
            project_data = {
                k: v for k, v in (business.get("project") or {}).items() if k not in ("id", "projectId")
            }
            project_entry = {"kind": "project", "id": project_id, "rev": 1, "data": project_data}
            baseline_entities.append(project_entry)
            conn.execute(
                "INSERT INTO entities(project, kind, id, rev, data, seq, updated_at) VALUES(?,?,?,?,?,?,?)",
                (project_id, "project", project_id, 1, canonical_json(project_data), 0, now),
            )
            conn.execute(
                "INSERT INTO entity_history(project, kind, id, rev, data, seq, deleted) VALUES(?,?,?,?,?,?,0)",
                (project_id, "project", project_id, 1, canonical_json(project_data), 0),
            )
            for category, kind in _CATEGORY_TO_KIND.items():
                for item in categories[category]:
                    ident = str(item["id"])
                    data = {k: v for k, v in item.items() if k != "id"}
                    baseline_entities.append({"kind": kind, "id": ident, "rev": 1, "data": data})
                    conn.execute(
                        "INSERT INTO entities(project, kind, id, rev, data, seq, updated_at) VALUES(?,?,?,?,?,?,?)",
                        (project_id, kind, ident, 1, canonical_json(data), 0, now),
                    )
                    conn.execute(
                        "INSERT INTO entity_history(project, kind, id, rev, data, seq, deleted) VALUES(?,?,?,?,?,?,0)",
                        (project_id, kind, ident, 1, canonical_json(data), 0),
                    )
            for rel in relations:
                src = rel["src"]
                dst = rel["dst"]
                valid_from = str(rel.get("validFrom") or "")
                valid_to = str(rel.get("validTo") or "")
                data = rel.get("data", {})
                baseline_relations.append(
                    {
                        "rel": rel["rel"],
                        "src": src,
                        "dst": dst,
                        "validFrom": rel.get("validFrom"),
                        "rev": 1,
                        "data": data,
                    }
                )
                conn.execute(
                    "INSERT INTO relations(project, rel, src_kind, src_id, dst_kind, dst_id, valid_from, "
                    "valid_to, rev, data, seq, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        project_id,
                        rel["rel"],
                        src["kind"],
                        src["id"],
                        dst["kind"],
                        dst["id"],
                        valid_from,
                        valid_to,
                        1,
                        canonical_json(data),
                        0,
                        now,
                    ),
                )
                conn.execute(
                    "INSERT INTO relation_history(project, rel, src_kind, src_id, dst_kind, dst_id, valid_from, "
                    "rev, valid_to, data, seq, deleted) VALUES(?,?,?,?,?,?,?,?,?,?,?,0)",
                    (
                        project_id,
                        rel["rel"],
                        src["kind"],
                        src["id"],
                        dst["kind"],
                        dst["id"],
                        valid_from,
                        1,
                        valid_to,
                        canonical_json(data),
                        0,
                    ),
                )
            for body_id, info in sorted(verified_bodies.items()):
                ref = info["ref"]
                raw = info["raw"]
                owner = ref.get("owner") or {"kind": "document", "id": body_id}
                field = ref.get("field", "body")
                baseline_entities.append(
                    {
                        "kind": "body",
                        "id": body_id,
                        "version": int(ref["version"]),
                        "owner": owner,
                        "field": field,
                    }
                )
                parent_version = ref.get("parentVersion")
                base_rev = ref.get("baseRev")
                conn.execute(
                    "INSERT INTO bodies(project, body_id, version, repo, commit_ref, path, digest, length, "
                    "parent_version, base_rev, state, refs, managed_fields, content, approval_ref, "
                    "merged_from, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,'associated',?,?,?,NULL,NULL,?)",
                    (
                        project_id,
                        body_id,
                        int(ref["version"]),
                        str(ref.get("repo") or "contract"),
                        str(ref.get("commit") or ""),
                        info["path"],
                        ref["digest"],
                        len(raw),
                        parent_version,
                        base_rev,
                        canonical_json(info["refs"]),
                        "[]",
                        sqlite3.Binary(raw),
                        now,
                    ),
                )
                conn.execute(
                    "INSERT INTO body_assoc(project, body_id, version, owner_kind, owner_id, field, seq, "
                    "created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        project_id,
                        body_id,
                        int(ref["version"]),
                        owner.get("kind", "document"),
                        owner.get("id", body_id),
                        field,
                        0,
                        now,
                    ),
                )
            baseline_digest = digest_of(
                {"entities": baseline_entities, "relations": baseline_relations}
            )
            conn.execute(
                "INSERT INTO recovery_source(project, generation, source_generation, source_revision, "
                "source_snapshot_id, source_digest, baseline_digest, baseline_entities, baseline_relations, "
                "recovery_start_seq, created_at) VALUES(?,?,?,?,?,?,?,?,?,0,?)",
                (
                    project_id,
                    1,
                    None,
                    int(payload["revision"]),
                    payload["snapshotId"],
                    payload["digest"],
                    baseline_digest,
                    canonical_json(baseline_entities),
                    canonical_json(baseline_relations),
                    now,
                ),
            )

        # verify relative link reachability (missing non-core documents become gaps)
        doc_ids = _doc_front_matter_ids(docs)
        known_paths = set(docs)
        for body_id, info in sorted(verified_bodies.items()):
            for ref in info["refs"]:
                target_path = ref["path"]
                if target_path not in known_paths:
                    gaps.append(
                        {
                            "reason": "MISSING_LINK_TARGET",
                            "body": body_id,
                            "path": info["path"],
                            "target": target_path,
                        }
                    )

        # recompute effective business from the rebuilt store and compare item by item
        rebuilt_business, rebuilt_body_refs = compute_business(store, project_id)
        rebuilt_digest = digest_of(
            {
                "schema": CHECKPOINT_SCHEMA,
                "projectId": project_id,
                "bodyRefs": rebuilt_body_refs,
                "business": rebuilt_business,
            }
        )
        comparison: Dict[str, Any] = {}
        mapping = {
            "goals": "goals",
            "decisions": "decisions",
            "todos": "todos",
            "dependencies": "dependencies",
            "responsibilities": "responsibilities",
            "acceptanceConclusions": "effectiveConclusions",
        }
        mismatch: List[Dict[str, Any]] = []
        for label, key in mapping.items():
            expected_items = categories["effectiveConclusions"] if key == "effectiveConclusions" else categories[key]
            expected_map = {str(i["id"]): digest_of(i) for i in expected_items}
            rebuilt_map = {
                str(i["id"]): digest_of(i) for i in rebuilt_business.get(key, []) or []
            }
            matches = expected_map == rebuilt_map
            diff_ids = sorted(set(expected_map) ^ set(rebuilt_map)) + sorted(
                ident for ident in set(expected_map) & set(rebuilt_map) if expected_map[ident] != rebuilt_map[ident]
            )
            comparison[label] = {
                "expected": len(expected_map),
                "rebuilt": len(rebuilt_map),
                "match": matches,
                "differences": diff_ids,
                "ids": sorted(rebuilt_map),
            }
            if not matches:
                mismatch.append({"category": label, "differences": diff_ids})
        comparison["bodyRefs"] = {
            "expected": len(body_refs),
            "rebuilt": len(rebuilt_body_refs),
            "match": {str(r["id"]): r["digest"] for r in body_refs}
            == {str(r["id"]): r["digest"] for r in rebuilt_body_refs},
            "missing": sorted(g["id"] for g in gaps if g.get("reason") == "MISSING_BODY"),
        }
        comparison["inputGaps"] = {
            "expected": len(business.get("inputGaps", []) or []),
            "rebuilt": len(rebuilt_business.get("inputGaps", []) or []),
            "match": canonical_json(business.get("inputGaps", []) or [])
            == canonical_json(rebuilt_business.get("inputGaps", []) or []),
        }
        if mismatch:
            raise _quarantine(
                target,
                CORRUPT_CHECKPOINT,
                "rebuilt facts do not match the snapshot",
                [{"reason": "rebuild_mismatch", "categories": mismatch}],
            )

        # verifiability: keep prior conclusions, never claim re-verification without originals
        verifiability: List[Dict[str, Any]] = []
        for item in categories["effectiveConclusions"]:
            checks = []
            for evidence in item.get("evidence", []) or []:
                logical_id = str(evidence.get("logicalId") or evidence.get("id") or "")
                found_path = None
                raw = None
                if logical_id in docs:
                    found_path = logical_id
                    raw = docs[logical_id]
                elif logical_id in doc_ids:
                    found_path = doc_ids[logical_id][0]
                    raw = docs[found_path]
                elif logical_id in verified_bodies:
                    found_path = verified_bodies[logical_id]["path"]
                    raw = verified_bodies[logical_id]["raw"]
                if raw is None:
                    checks.append(
                        {
                            "logicalId": logical_id,
                            "available": False,
                            "claim": "原件不可用，未重新验证",
                        }
                    )
                else:
                    actual = sha256_hex(raw)
                    expected = evidence.get("digest")
                    checks.append(
                        {
                            "logicalId": logical_id,
                            "available": True,
                            "path": found_path,
                            "digestMatches": expected is None or actual == expected,
                            "claim": "原件可用，本次未重新验证历史结论"
                            if expected is None or actual == expected
                            else "摘要冲突，待核对",
                        }
                    )
            pending_actions = []
            for action in item.get("pendingExternalActions", []) or []:
                entry = dict(action) if isinstance(action, dict) else {"action": action}
                entry.setdefault("verification", "external_effect_unknown_verify_first")
                pending_actions.append(entry)
            verifiability.append(
                {
                    "conclusionId": item["id"],
                    "capability": item.get("capability"),
                    "acceptanceDecision": item.get("acceptanceDecision"),
                    "applicableVersion": item.get("applicableVersion"),
                    "evidence": checks,
                    "pendingExternalActions": pending_actions,
                    "reverified": False,
                }
            )

        # remaining gaps from recomputed input gaps
        for gap in rebuilt_business.get("inputGaps", []) or []:
            if gap not in gaps:
                gaps.append(gap)
        gaps.sort(key=lambda g: canonical_json(g))

        snapshot = store.snapshot(project_id)
        ids_by_kind: Dict[str, List[str]] = {}
        for row in snapshot["rows"]:
            kind = row["kind"] if row["kind"] != "relation" else f"relation:{row.get('rel')}"
            ids_by_kind.setdefault(kind, []).append(str(row["id"]))
        index_path = target / "index.json"
        view_path = target / "view.json"
        index_path.write_text(
            canonical_json(
                {
                    "projectId": project_id,
                    "snapshotId": payload["snapshotId"],
                    "businessDigest": rebuilt_digest,
                    "counts": {k: len(v) for k, v in sorted(ids_by_kind.items())},
                    "ids": {k: sorted(set(v)) for k, v in sorted(ids_by_kind.items())},
                    "generatedAt": now,
                }
            ),
            encoding="utf-8",
        )
        view_path.write_text(
            canonical_json(
                {
                    "projectId": project_id,
                    "schema": CHECKPOINT_SCHEMA,
                    "snapshotId": payload["snapshotId"],
                    "snapshotRevision": int(payload["revision"]),
                    "runtimeSeq": snapshot["seq"],
                    "rows": snapshot["rows"],
                    "generatedAt": now,
                }
            ),
            encoding="utf-8",
        )
        result = {
            "status": "REBUILT",
            "projectId": project_id,
            "schema": CHECKPOINT_SCHEMA,
            "target": str(target),
            "storePath": str(db_path),
            "indexPath": str(index_path),
            "viewPath": str(view_path),
            "snapshotId": payload["snapshotId"],
            "snapshotRevision": int(payload["revision"]),
            "snapshotDigest": payload["digest"],
            "businessDigest": rebuilt_digest,
            "snapshotMatches": rebuilt_digest == payload["digest"],
            "comparison": comparison,
            "gaps": gaps,
            "verifiability": verifiability,
            "leases": store.list_leases(project_id),
            "permissions": store.list_permissions(project_id),
            "recoverySource": {
                "generation": store.generation,
                "sourceRevision": int(payload["revision"]),
                "sourceSnapshotId": payload["snapshotId"],
                "sourceDigest": payload["digest"],
                "recoveryStartSeq": 0,
            },
            "rebuiltAt": now,
        }
        store.close()
        return result
    except Exception:
        store.close()
        raise


# Alias matching the SPEC domain interface name.
Rebuild = rebuild

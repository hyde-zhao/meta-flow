"""Body version methods mixed into :class:`StateStore`."""

from __future__ import annotations

import json
import sqlite3
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional

from .bodies import extract_links, managed_field_diff
from .errors import (
    CONFLICT,
    INPUT_GAP,
    INVALID_REQUEST,
    MANAGED_FIELD_MODIFIED,
    MISSING,
    PATH_NOT_APPROVED,
    STALE_BODY,
    StateStoreError,
)
from .util import canonical_json, normalize_rel_path, sha256_hex, to_bytes

if TYPE_CHECKING:  # pragma: no cover
    from .store import StateStore


class BodyMixin:
    """Pin exact bytes, inspect versions and publish only associated bodies."""

    @staticmethod
    def _path_approved(path: str, approved_paths: Optional[Iterable[str]]) -> bool:
        if approved_paths is None:
            return True
        for pattern in approved_paths:
            pat = str(pattern)
            if pat.endswith("/**"):
                if path == pat[:-3] or path.startswith(pat[:-2]):
                    return True
            elif pat.endswith("/*"):
                if path.startswith(pat[:-1]) and "/" not in path[len(pat[:-1]) :]:
                    return True
            elif path == pat:
                return True
        return False

    def pin_body(
        self: "StateStore",
        project: str,
        body_id: str,
        *,
        repo: str,
        commit: str,
        path: str,
        base_rev: Optional[int] = None,
        parent_version: Optional[int] = None,
        approved_paths: Optional[Iterable[str]] = None,
        content: Optional[Any] = None,
        managed_fields: Optional[List[str]] = None,
        merged_from: Optional[List[int]] = None,
        approval_ref: Optional[str] = None,
        actor: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Pin exact bytes and reachable relative references for a body version."""
        self._check_project(project)
        try:
            rel_path = normalize_rel_path(path)
        except ValueError as exc:
            raise StateStoreError(
                PATH_NOT_APPROVED,
                str(exc),
                obj=f"path:{path}",
                rule="approved document path",
                alternative="use a relative path inside the document root",
            ) from exc
        if not self._path_approved(rel_path, approved_paths):
            raise StateStoreError(
                PATH_NOT_APPROVED,
                f"path {rel_path!r} is outside the approved paths",
                obj=f"path:{rel_path}",
                rule="approved path",
                alternative="pin only documents under approved paths",
                details={"approvedPaths": list(approved_paths or [])},
            )
        if content is None:
            if self.work_root is None:
                raise StateStoreError(
                    MISSING,
                    "no work root configured and no content supplied",
                    obj=f"body:{body_id}",
                    rule="body unreadable returns MISSING, never filled from elsewhere",
                    alternative="supply readable content or configure work_root",
                )
            full = self.work_root / rel_path
            try:
                if not full.is_file():
                    raise FileNotFoundError(str(full))
                raw = full.read_bytes()
            except OSError as exc:
                raise StateStoreError(
                    MISSING,
                    f"body at {rel_path!r} is unreadable: {exc}",
                    obj=f"body:{body_id}@{rel_path}",
                    rule="unreadable body returns MISSING, not filled from worktree",
                    alternative="restore the file or supply exact bytes",
                ) from exc
        else:
            raw = to_bytes(content)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        refs: List[Dict[str, str]] = []
        if text is not None:
            try:
                reachable, _external = extract_links(text, rel_path)
            except ValueError as exc:
                raise StateStoreError(
                    PATH_NOT_APPROVED,
                    f"relative link escapes the document root: {exc}",
                    obj=f"body:{body_id}@{rel_path}",
                    rule="reachable references stay inside approved paths",
                    alternative="fix the link or approve its target path",
                ) from exc
            for item in reachable:
                if not self._path_approved(item["path"], approved_paths):
                    raise StateStoreError(
                        PATH_NOT_APPROVED,
                        f"reachable reference {item['path']!r} is outside approved paths",
                        obj=f"body:{body_id}@{rel_path}",
                        rule="reachable references stay inside approved paths",
                        alternative="approve the referenced path or fix the link",
                        details={"reference": item},
                    )
            refs = reachable

        with self.transaction() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS v FROM bodies WHERE project=? AND body_id=?",
                (project, body_id),
            ).fetchone()
            next_version = int(row["v"]) + 1
            parent = None
            if parent_version is not None:
                parent = conn.execute(
                    "SELECT * FROM bodies WHERE project=? AND body_id=? AND version=?",
                    (project, body_id, parent_version),
                ).fetchone()
                if parent is None:
                    raise StateStoreError(
                        MISSING,
                        f"parent body version {body_id}@{parent_version} does not exist",
                        obj=f"body:{body_id}@{parent_version}",
                        rule="parent version must exist",
                        alternative="pin the parent version first",
                    )
                parent_text: Optional[str]
                try:
                    parent_text = bytes(parent["content"]).decode("utf-8")
                except Exception:
                    parent_text = None
                if parent_text is not None and text is not None:
                    diffs = managed_field_diff(parent_text, text, managed_fields)
                    if diffs:
                        raise StateStoreError(
                            MANAGED_FIELD_MODIFIED,
                            "managed field change is rejected directly",
                            obj=f"body:{body_id}@{rel_path}",
                            rule="managed fields are not user-editable",
                            alternative="restore managed fields; edit only unmanaged content",
                            details={"changes": diffs},
                        )
            digest = sha256_hex(raw)
            conn.execute(
                "INSERT INTO bodies(project, body_id, version, repo, commit_ref, path, digest, length, "
                "parent_version, base_rev, state, refs, managed_fields, content, approval_ref, merged_from, "
                "created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    project,
                    body_id,
                    next_version,
                    repo,
                    commit,
                    rel_path,
                    digest,
                    len(raw),
                    parent_version,
                    base_rev if base_rev is not None else parent_version,
                    "pinned",
                    canonical_json(refs),
                    canonical_json(list(managed_fields or [])),
                    sqlite3.Binary(raw),
                    approval_ref,
                    canonical_json(list(merged_from)) if merged_from is not None else None,
                    self._clock(),
                ),
            )
            return {
                "id": body_id,
                "version": next_version,
                "repo": repo,
                "commit": commit,
                "path": rel_path,
                "digest": digest,
                "length": len(raw),
                "parent": parent_version,
                "parentVersion": parent_version,
                "baseRev": base_rev if base_rev is not None else parent_version,
                "state": "pinned",
                "refs": refs,
                "approvalRef": approval_ref,
                "mergedFrom": merged_from,
            }

    def read_body(self: "StateStore", project: str, body_id: str, version: int) -> bytes:
        """Read pinned bytes; never falls back to the working tree."""
        self._check_project(project)
        row = self._conn.execute(
            "SELECT content FROM bodies WHERE project=? AND body_id=? AND version=?",
            (project, body_id, version),
        ).fetchone()
        if row is None or row["content"] is None:
            raise StateStoreError(
                MISSING,
                f"body {body_id}@{version} bytes are missing in the store",
                obj=f"body:{body_id}@{version}",
                rule="body unreadable returns MISSING, not filled from worktree",
                alternative="restore the pinned bytes from an approved source and re-pin",
            )
        return bytes(row["content"])

    def body_info(self: "StateStore", project: str, body_id: str, version: int) -> Dict[str, Any]:
        self._check_project(project)
        row = self._conn.execute(
            "SELECT * FROM bodies WHERE project=? AND body_id=? AND version=?",
            (project, body_id, version),
        ).fetchone()
        if row is None:
            raise StateStoreError(MISSING, f"body {body_id}@{version} not found")
        return self._body_dict(row, include_state=True)

    @staticmethod
    def _body_dict(row: sqlite3.Row, *, include_state: bool = True) -> Dict[str, Any]:
        out = {
            "id": row["body_id"],
            "version": int(row["version"]),
            "repo": row["repo"],
            "commit": row["commit_ref"],
            "path": row["path"],
            "digest": row["digest"],
            "length": int(row["length"]),
            "parent": row["parent_version"],
            "parentVersion": row["parent_version"],
            "baseRev": row["base_rev"],
            "refs": json.loads(row["refs"]),
        }
        if include_state:
            out["state"] = row["state"]
            out["approvalRef"] = row["approval_ref"]
            out["mergedFrom"] = json.loads(row["merged_from"]) if row["merged_from"] else None
        return out

    def query_bodies(
        self: "StateStore",
        project: str,
        *,
        include_unassociated: bool = False,
        at: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        self._check_project(project)
        watermark = self._current_seq() if at is None else at
        if include_unassociated:
            rows = self._conn.execute(
                "SELECT * FROM bodies WHERE project=? ORDER BY body_id, version",
                (project,),
            ).fetchall()
            return [self._body_dict(row) for row in rows]
        rows = self._conn.execute(
            "SELECT b.*, a.owner_kind, a.owner_id, a.field, a.seq AS assoc_seq "
            "FROM bodies b JOIN body_assoc a ON a.project=b.project AND a.body_id=b.body_id "
            "AND a.version=b.version WHERE b.project=? AND a.seq<=? ORDER BY b.body_id, b.version",
            (project, watermark),
        ).fetchall()
        latest: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            item = self._body_dict(row)
            item["owner"] = {"kind": row["owner_kind"], "id": row["owner_id"]}
            item["field"] = row["field"]
            latest[item["id"]] = item
        return [latest[body_id] for body_id in sorted(latest)]

    def associated_body_versions(self: "StateStore", project: str) -> set:
        """All associated (body_id, version) pairs ever registered for the project."""
        self._check_project(project)
        rows = self._conn.execute(
            "SELECT body_id, version FROM body_assoc WHERE project=?", (project,)
        ).fetchall()
        return {(row["body_id"], int(row["version"])) for row in rows}

    def publish_manifest(self: "StateStore", project: str) -> List[Dict[str, Any]]:
        """Bodies eligible for publication; unassociated versions are excluded."""
        self._check_project(project)
        return [
            {
                "id": item["id"],
                "version": item["version"],
                "path": item["path"],
                "digest": item["digest"],
                "length": item["length"],
            }
            for item in self.query_bodies(project, include_unassociated=False)
        ]

    def check_body_links(
        self: "StateStore", project: str, doc_paths: Optional[Iterable[str]] = None
    ) -> Dict[str, Any]:
        self._check_project(project)
        available = set(doc_paths) if doc_paths is not None else None
        missing: List[Dict[str, Any]] = []
        bodies = self.query_bodies(project, include_unassociated=False)
        for item in bodies:
            for ref in item["refs"]:
                target = ref["path"]
                if available is not None and target not in available:
                    missing.append(
                        {"body": item["id"], "version": item["version"], "target": target, "raw": ref["raw"]}
                    )
        return {"ok": not missing, "missing": missing, "checked": len(bodies)}

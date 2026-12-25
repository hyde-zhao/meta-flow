"""Read-only session anchor selection and verification (SPEC-R5-HOST Bind).

Real ``SessionStart`` writes ``<workspace>/.meta-flow/session-roles/
<sha256(session_id)[:32]>.yaml`` (``roles.write_anchor``) with
``schema/role/root/cwd/workspace_root/contract_dir/project_id/project_kind/
install_scope/delivery/source/session_id/updated_at``.  Optional user-tty
switches live in ``user-tty.yaml``.  The HostAdapter install static record
``<role_dir>/.meta-flow/anchors/<role>.json`` is *not* a session proof.

Minimal interface for T033:

* :func:`resolve_session_id` -- resolve an explicit value or current host
  session environment variables (same precedence as ``roles.current_session_id``).
* :func:`session_anchor_path` -- expected real session file for a session id.
* :func:`select_session_anchor` -- read-only selection and verification for a
  role directory/project path, returning an :class:`AnchorObservation`.

The legacy per-role ``<role_dir>/.meta-flow/anchor.json|anchor.yaml`` files
produced by older fixtures are accepted only when they carry complete session
evidence (source, session_id, updated_at, role, project_id, root); they are
marked ``selection_source="legacy_anchor"``.  Static install records never
satisfy the session check.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from .fsutil import is_within, load_mapping, load_structured
from .models import (
    MISSING,
    OBSERVED,
    UNPROVEN,
    AnchorObservation,
    iso,
    parse_iso,
    utc_now,
)
from .sanitize import sanitize_path

SESSION_ANCHOR_DIR = Path(".meta-flow") / "session-roles"
USER_ANCHOR_NAME = "user-tty.yaml"
STATIC_ANCHOR_DIR = Path(".meta-flow") / "anchors"
LEGACY_ANCHOR_NAMES = ("anchor.json", "anchor.yaml")
SESSION_ENV_NAMES = ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID")
VALID_SOURCES = ("session-start", "user-tty")
VALID_ROLES = ("manager", "designer", "worker", "maintainer")
VALID_PROJECT_KINDS = ("meta-flow", "production")
# Existing project norm (authority CLOCK_ANOMALY): a timestamp in the future
# relative to the evaluation clock is not trusted as fresh.  The default
# allowance is zero; an explicit non-zero allowance may only be supplied by a
# caller that owns the clock-boundary decision.
FUTURE_TIME_TOLERANCE_SECONDS = 0.0


def resolve_session_id(
    explicit: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Resolve current session id: explicit value then host env variables."""

    if explicit is not None and str(explicit).strip():
        return str(explicit).strip()
    source = os.environ if env is None else env
    for key in SESSION_ENV_NAMES:
        value = source.get(key)
        if value and str(value).strip():
            return str(value).strip()
    return None


def session_anchor_path(
    workspace_root: str | os.PathLike[str], session_id: str
) -> Path:
    """Return the real session anchor path for ``session_id``."""

    digest = hashlib.sha256(str(session_id).encode("utf-8")).hexdigest()[:32]
    return Path(workspace_root) / SESSION_ANCHOR_DIR / f"{digest}.yaml"


def _authorized(path: Path, allowed: Sequence[Path] | None) -> bool:
    if allowed is None:
        return True
    return any(is_within(path, root) for root in allowed)


def _rel(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            return sanitize_path(str(path), root=str(root), alias="machine")


def _norm_path(value: Any, root: Path) -> tuple[str, bool]:
    """Return ``(normalized_path, bindable)``.

    A path inside the snapshot root becomes a relative path.  A relative input
    is kept relative (legacy fixture anchors).  An absolute path outside the
    snapshot root cannot be bound to this machine and returns ``bindable=False``.
    """

    if value is None:
        return "", False
    text = str(value).replace("\\", "/")
    if text.startswith("/"):
        path = Path(text)
        if is_within(path, root):
            return _rel(path, root), True
        return sanitize_path(text, root=str(root), alias="machine"), False
    return text.strip("/"), True


def _read_static_anchor(
    role: str,
    role_dir: Path,
    root: Path,
    allowed: Sequence[Path] | None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Read HostAdapter's static install record (never a session proof)."""

    for name in (f"{role}.json", f"{role}.yaml"):
        path = role_dir / STATIC_ANCHOR_DIR / name
        if not path.is_file() or not _authorized(path, allowed):
            continue
        data = load_structured(path)
        if not isinstance(data, dict):
            return {"path": _rel(path, root), "readable": False}, _rel(path, root)
        return (
            {
                "path": _rel(path, root),
                "readable": True,
                "role": data.get("role"),
                "host": data.get("host"),
                "project_id": data.get("project_id"),
                "version": data.get("version"),
                "rule_version": data.get("rule_version"),
            },
            _rel(path, root),
        )
    return None, None


def _load_anchor_payload(
    path: Path,
    *,
    root: Path,
    allowed: Sequence[Path] | None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Return ``(payload, unreadable_reason)`` for an anchor file."""

    if not _authorized(path, allowed):
        return None, "anchor_outside_authorized_scope"
    data = load_structured(path)
    if not isinstance(data, dict):
        return None, "anchor_unreadable"
    return data, None


def _role_root_rels(
    workspace_path: Path,
    root_path: Path,
    allowed: list[Path] | None,
) -> dict[str, set[str]]:
    """Return legal normalized anchor-root paths per role for this workspace."""

    workspace_rel = _rel(workspace_path, root_path)

    def join(rel: str) -> str | None:
        text = str(rel).strip().replace("\\", "/")
        if not text or text == ".":
            return workspace_rel
        path = Path(text)
        if path.is_absolute():
            try:
                sub = path.resolve().relative_to(workspace_path.resolve()).as_posix()
            except (ValueError, OSError):
                return None
        else:
            parts = [part for part in text.split("/") if part not in ("", ".")]
            if ".." in parts:
                return None
            sub = "/".join(parts)
        if not sub or sub == ".":
            return workspace_rel
        if workspace_rel in ("", "."):
            return sub
        return f"{workspace_rel}/{sub}"

    maintainer_rel = join(".meta-flow/maintainer")
    roots: dict[str, set[str]] = {
        "manager": {workspace_rel},
        "designer": set(),
        "worker": set(),
        "maintainer": {workspace_rel},
    }
    if maintainer_rel:
        roots["maintainer"].add(maintainer_rel)
    data: dict[str, Any] = {}
    workspace_yaml = workspace_path / ".meta-flow" / "workspace.yaml"
    if workspace_yaml.is_file() and _authorized(workspace_yaml, allowed):
        loaded = load_mapping(workspace_yaml)
        if isinstance(loaded, dict):
            data = loaded
    contract_rel = data.get("contract_dir")
    if not contract_rel and (workspace_path / "meta-contract").is_dir():
        contract_rel = "meta-contract"
    if not contract_rel:
        contract_rel = "meta-contract"
    designer_rel = join(str(contract_rel))
    if designer_rel:
        roots["designer"].add(designer_rel)
    raw_subprojects = data.get("subprojects")
    if isinstance(raw_subprojects, list):
        for item in raw_subprojects:
            if not isinstance(item, dict):
                continue
            agent = str(item.get("agent") or "worker").strip().lower()
            if agent not in ("", "worker") or not item.get("path"):
                continue
            rel = join(str(item["path"]))
            if rel:
                roots["worker"].add(rel)
    if not roots["worker"]:
        fallback = join("meta-flow")
        if fallback:
            roots["worker"].add(fallback)
    return roots


def _other_role_anchor(
    payload: dict[str, Any],
    *,
    expected_role: str,
    expected_workspace: str,
    role_roots: dict[str, set[str]],
    root_path: Path,
) -> bool:
    """True when the payload is a legitimate anchor of a different role."""

    declared = payload.get("role")
    declared_role = str(declared).strip().lower() if declared else ""
    if not declared_role or declared_role == expected_role or declared_role not in VALID_ROLES:
        return False
    raw_workspace = payload.get("workspace_root")
    if raw_workspace:
        norm_ws, bindable = _norm_path(raw_workspace, root_path)
        if not bindable or norm_ws != expected_workspace:
            return False
    elif payload.get("schema") is not None:
        return False
    raw_root = payload.get("root")
    if not raw_root:
        return False
    norm_root, bindable = _norm_path(raw_root, root_path)
    if not bindable:
        return False
    return norm_root in role_roots.get(declared_role, set())


def _role_session_observation(
    *,
    payload: dict[str, Any],
    path: Path,
    root_path: Path,
    status: str,
    reasons: list[str],
    selection_source: str,
    session_file_expected: str | None,
    static_anchor: dict[str, Any] | None,
    static_path: str | None,
    static_present: bool,
    host: str | None,
) -> AnchorObservation:
    anchor_pid = payload.get("project_id") or payload.get("project")
    anchor_role = payload.get("role")
    anchor_session = payload.get("session_id")
    anchor_source = payload.get("source")
    updated_raw = payload.get("updated_at") or payload.get("updatedAt")
    updated_dt = parse_iso(str(updated_raw)) if updated_raw else None
    return AnchorObservation(
        present=True,
        role=str(anchor_role).strip().lower() if anchor_role else None,
        project_id=str(anchor_pid) if anchor_pid else None,
        session_id=str(anchor_session).strip() if anchor_session else None,
        source=str(anchor_source).strip() if anchor_source else None,
        updated_at=iso(updated_dt) if updated_dt else None,
        fresh=False,
        status=status,
        reasons=reasons,
        path=_rel(path, root_path),
        confidence=UNPROVEN,
        selection_source=selection_source,
        session_file_expected=session_file_expected,
        static_anchor_present=static_present,
        static_anchor=static_anchor,
        static_anchor_path=static_path,
        host=str(host) if host not in (None, "", "auto", "any") else None,
    )


def select_session_anchor(
    role_dir: str | os.PathLike[str],
    workspace_root: str | os.PathLike[str],
    root: str | os.PathLike[str],
    *,
    role: str,
    project_id: str | None = None,
    project_kind: str | None = None,
    session_id: str | None = None,
    host: str | None = None,
    allowed: Iterable[str | os.PathLike[str]] | None = None,
    now: datetime | str | None = None,
    max_age_seconds: float = 7200,
    future_tolerance_seconds: float = FUTURE_TIME_TOLERANCE_SECONDS,
    target_role: str | None = None,
) -> AnchorObservation:
    """Select and verify read-only session evidence for one role directory.

    Actual parameters:
      * ``role_dir``: role install directory (manager ``.``, designer
        ``meta-contract`` or the workspace contract dir, worker subproject
        dir, maintainer ``.meta-flow/maintainer``).
      * ``workspace_root`` / ``root``: workspace directory and snapshot root
        used for relative paths and path-binding checks.
      * ``role`` / ``project_id`` / ``project_kind``: expected binding.
      * ``session_id``: current host session id (resolve with
        :func:`resolve_session_id`); when omitted only the user-tty anchor and
        legacy role anchor are considered.
      * ``host``: optional expected host (``auto``/``any`` ignored).
      * ``allowed`` / ``now`` / ``max_age_seconds``: read confinement, fixed
        clock and freshness window.
      * ``future_tolerance_seconds``: optional explicit allowance for a tested
        clock skew; defaults to ``0`` so a future ``updated_at`` is stale and
        never proves a fresh session.
      * ``target_role``: role selected by an explicit ``role:<id>`` scan; when
        set, another role's session anchor is a wrong binding (mismatch), not
        an unselected role.
    """

    role_path = Path(role_dir)
    workspace_path = Path(workspace_root)
    root_path = Path(root)
    allowed_paths = [Path(p) for p in allowed] if allowed is not None else None
    if future_tolerance_seconds < 0:
        raise ValueError("future_tolerance_seconds must be >= 0")
    now_dt = utc_now(now)
    expected_role = str(role).strip().lower()
    expected_root = _rel(role_path, root_path)
    expected_workspace = _rel(workspace_path, root_path)
    expected_roots = {expected_root}
    if expected_role == "maintainer":
        # Legacy 1.3.8 maintainer anchors were rooted at the workspace; accept
        # that proven workspace root for maintainer without weakening other
        # role/workspace binding checks.
        expected_roots.add(expected_workspace)
    expected_kind = (
        str(project_kind).strip()
        if project_kind and str(project_kind).strip() in VALID_PROJECT_KINDS
        else None
    )
    requested_session = (
        str(session_id).strip() if session_id and str(session_id).strip() else None
    )
    target_role_norm = str(target_role).strip().lower() if target_role else None
    role_roots = _role_root_rels(workspace_path, root_path, allowed_paths)

    static_anchor, static_path = _read_static_anchor(
        expected_role, role_path, root_path, allowed_paths
    )
    static_present = static_anchor is not None

    requested_host = str(host) if host not in (None, "", "auto", "any") else None
    expected_session_rel = (
        _rel(session_anchor_path(workspace_path, requested_session), root_path)
        if requested_session
        else None
    )

    candidates: list[dict[str, Any]] = []
    reasons: list[str] = []
    other_role: dict[str, Any] | None = None

    def classify_foreign(payload: dict[str, Any], path: Path, rel: str) -> AnchorObservation | None:
        nonlocal other_role
        if not _other_role_anchor(
            payload,
            expected_role=expected_role,
            expected_workspace=expected_workspace,
            role_roots=role_roots,
            root_path=root_path,
        ):
            return None
        if target_role_norm is not None:
            return _role_session_observation(
                payload=payload,
                path=path,
                root_path=root_path,
                status="mismatch",
                reasons=["anchor_role_mismatch", "anchor_session_other_role"],
                selection_source="other_role_session",
                session_file_expected=expected_session_rel,
                static_anchor=static_anchor,
                static_path=static_path,
                static_present=static_present,
                host=requested_host,
            )
        if other_role is None:
            other_role = {"payload": payload, "path": path, "rel": rel}
        return None

    if requested_session:
        real_path = session_anchor_path(workspace_path, requested_session)
        if real_path.is_file() and _authorized(real_path, allowed_paths):
            payload, _err = _load_anchor_payload(
                real_path, root=root_path, allowed=allowed_paths
            )
            foreign = (
                classify_foreign(payload, real_path, _rel(real_path, root_path))
                if isinstance(payload, dict)
                else None
            )
            if foreign is not None:
                return foreign
            if not _other_role_anchor(
                payload or {},
                expected_role=expected_role,
                expected_workspace=expected_workspace,
                role_roots=role_roots,
                root_path=root_path,
            ):
                candidates.append(
                    {
                        "path": real_path,
                        "rel": _rel(real_path, root_path),
                        "selection_source": "session_anchor",
                        "expected_session_id": requested_session,
                        "requires_workspace": True,
                    }
                )
        # Legacy compatibility: accept a legacy per-role anchor only when it
        # carries the same explicit session id and full session evidence.
        for name in LEGACY_ANCHOR_NAMES:
            legacy_path = role_path / ".meta-flow" / name
            if not legacy_path.is_file() or not _authorized(legacy_path, allowed_paths):
                continue
            data, _err = _load_anchor_payload(
                legacy_path, root=root_path, allowed=allowed_paths
            )
            if isinstance(data, dict) and str(data.get("session_id") or "") == requested_session:
                foreign = classify_foreign(
                    data, legacy_path, _rel(legacy_path, root_path)
                )
                if foreign is not None:
                    return foreign
                if not _other_role_anchor(
                    data,
                    expected_role=expected_role,
                    expected_workspace=expected_workspace,
                    role_roots=role_roots,
                    root_path=root_path,
                ):
                    candidates.append(
                        {
                            "path": legacy_path,
                            "rel": _rel(legacy_path, root_path),
                            "selection_source": "legacy_anchor",
                            "expected_session_id": requested_session,
                            "requires_workspace": False,
                        }
                    )
                break
    else:
        user_path = workspace_path / SESSION_ANCHOR_DIR / USER_ANCHOR_NAME
        if user_path.is_file() and _authorized(user_path, allowed_paths):
            candidates.append(
                {
                    "path": user_path,
                    "rel": _rel(user_path, root_path),
                    "selection_source": "user_tty",
                    "expected_session_id": None,
                    "requires_workspace": True,
                }
            )
        for name in LEGACY_ANCHOR_NAMES:
            legacy_path = role_path / ".meta-flow" / name
            if legacy_path.is_file() and _authorized(legacy_path, allowed_paths):
                data, _err = _load_anchor_payload(
                    legacy_path, root=root_path, allowed=allowed_paths
                )
                if isinstance(data, dict):
                    foreign = classify_foreign(
                        data, legacy_path, _rel(legacy_path, root_path)
                    )
                    if foreign is not None:
                        return foreign
                    if _other_role_anchor(
                        data,
                        expected_role=expected_role,
                        expected_workspace=expected_workspace,
                        role_roots=role_roots,
                        root_path=root_path,
                    ):
                        break
                candidates.append(
                    {
                        "path": legacy_path,
                        "rel": _rel(legacy_path, root_path),
                        "selection_source": "legacy_anchor",
                        "expected_session_id": None,
                        "requires_workspace": False,
                    }
                )
                break

    if not candidates:
        if other_role is not None:
            return _role_session_observation(
                payload=other_role["payload"],
                path=other_role["path"],
                root_path=root_path,
                status="unselected",
                reasons=["anchor_role_not_selected"],
                selection_source="other_role_session",
                session_file_expected=expected_session_rel,
                static_anchor=static_anchor,
                static_path=static_path,
                static_present=static_present,
                host=requested_host,
            )
        reasons.append("anchor_missing")
        if requested_session:
            reasons.append("session_anchor_missing")
        if static_present:
            reasons.append("static_install_record_not_session")
        return AnchorObservation(
            present=False,
            status="missing",
            reasons=reasons,
            confidence=MISSING,
            selection_source=None,
            session_file_expected=expected_session_rel,
            static_anchor_present=static_present,
            static_anchor=static_anchor,
            static_anchor_path=static_path,
            host=str(host) if host not in (None, "", "auto", "any") else None,
        )

    # Pick the newest parsed timestamp when multiple candidates exist.
    def _sort_key(item: dict[str, Any]) -> str:
        data = load_structured(item["path"])
        if isinstance(data, dict):
            return str(data.get("updated_at") or data.get("updatedAt") or "")
        return ""

    candidates.sort(key=_sort_key, reverse=True)
    candidate = candidates[0]
    selected_path = candidate["path"]
    selection_source = str(candidate["selection_source"])
    candidate_summaries = [
        {
            "path": item["rel"],
            "selection_source": item["selection_source"],
            "selected": item is candidate,
        }
        for item in candidates
    ]
    data, unreadable = _load_anchor_payload(
        selected_path, root=root_path, allowed=allowed_paths
    )
    if unreadable or not isinstance(data, dict):
        reasons.append(unreadable or "anchor_unreadable")
        return AnchorObservation(
            present=True,
            path=_rel(selected_path, root_path),
            status="unproven",
            reasons=reasons,
            confidence=UNPROVEN,
            selection_source=selection_source,
            session_file_expected=expected_session_rel,
            static_anchor_present=static_present,
            static_anchor=static_anchor,
            static_anchor_path=static_path,
            candidates=candidate_summaries,
            host=str(host) if host not in (None, "", "auto", "any") else None,
        )

    mismatch = False
    old_path = False
    stale = False
    unproven = False

    anchor_role = data.get("role")
    anchor_role_norm = str(anchor_role).strip().lower() if anchor_role else None
    if anchor_role_norm is None:
        unproven = True
        reasons.append("anchor_role_missing")
    elif anchor_role_norm != expected_role:
        mismatch = True
        reasons.append("anchor_role_mismatch")

    anchor_pid = data.get("project_id") or data.get("project")
    if not anchor_pid:
        unproven = True
        reasons.append("anchor_project_missing")
    elif project_id and str(anchor_pid) != str(project_id):
        mismatch = True
        reasons.append("anchor_project_mismatch")

    anchor_kind = data.get("project_kind")
    if anchor_kind and expected_kind:
        if str(anchor_kind).strip() != expected_kind:
            mismatch = True
            reasons.append("anchor_project_kind_mismatch")

    anchor_source = data.get("source")
    source_text = str(anchor_source).strip() if anchor_source else None
    if source_text is None:
        unproven = True
        reasons.append("anchor_source_missing")
    elif source_text not in VALID_SOURCES:
        unproven = True
        reasons.append("anchor_source_unproven")

    anchor_session = data.get("session_id")
    session_text = str(anchor_session).strip() if anchor_session else None
    if candidate["expected_session_id"]:
        if source_text == "session-start" and session_text is None:
            unproven = True
            reasons.append("anchor_session_missing")
        elif session_text is not None and session_text != candidate["expected_session_id"]:
            mismatch = True
            reasons.append("anchor_session_mismatch")
    elif selection_source in ("session_anchor", "legacy_anchor") and source_text == "session-start":
        if session_text is None:
            unproven = True
            reasons.append("anchor_session_missing")

    if selection_source == "session_anchor":
        if not candidate["expected_session_id"]:
            mismatch = True
            reasons.append("anchor_session_unproven")
        elif _anchor_filename_hash(selected_path) != session_anchor_hash(
            candidate["expected_session_id"]
        ):
            mismatch = True
            reasons.append("anchor_session_filename_mismatch")

    anchor_host = data.get("host")
    requested_host = str(host) if host not in (None, "", "auto", "any") else None
    if anchor_host and requested_host and str(anchor_host) != requested_host:
        mismatch = True
        reasons.append("anchor_host_mismatch")

    raw_root = data.get("root")
    root_bound: bool | None = None
    if not raw_root:
        unproven = True
        root_bound = False
        reasons.append("anchor_root_missing")
    else:
        norm_root, bindable = _norm_path(raw_root, root_path)
        root_bound = bindable and norm_root in expected_roots
        if not bindable:
            old_path = True
            reasons.append("anchor_root_outside_snapshot")
        elif not root_bound:
            old_path = True
            reasons.append("anchor_old_path")

    raw_workspace = data.get("workspace_root")
    workspace_bound: bool | None = None
    if raw_workspace:
        norm_ws, bindable = _norm_path(raw_workspace, root_path)
        workspace_bound = bindable and norm_ws == expected_workspace
        if not workspace_bound:
            mismatch = True
            reasons.append(
                "anchor_workspace_outside_snapshot"
                if not bindable
                else "anchor_workspace_mismatch"
            )
    elif candidate.get("requires_workspace") or data.get("schema") is not None:
        unproven = True
        workspace_bound = False
        reasons.append("anchor_workspace_missing")

    updated_raw = data.get("updated_at") or data.get("updatedAt")
    updated_dt = parse_iso(str(updated_raw)) if updated_raw else None
    age: float | None = None
    if updated_dt is not None:
        age = (now_dt - updated_dt).total_seconds()
        if age > max_age_seconds:
            stale = True
            reasons.append("anchor_stale")
        elif age < -future_tolerance_seconds:
            # A future timestamp cannot prove a fresh session (clock anomaly).
            stale = True
            reasons.append("anchor_time_future")
    else:
        unproven = True
        reasons.append("anchor_time_unproven")

    if mismatch:
        status = "mismatch"
    elif old_path:
        status = "stale" if stale else "old_path"
    elif unproven:
        status = "unproven"
    elif stale:
        status = "stale"
    else:
        status = "fresh"
    fresh = status == "fresh" if updated_dt is not None else None
    confidence = OBSERVED if updated_dt else UNPROVEN
    return AnchorObservation(
        present=True,
        role=anchor_role_norm,
        project_id=str(anchor_pid) if anchor_pid else None,
        session_id=session_text,
        source=source_text,
        updated_at=iso(updated_dt) if updated_dt else None,
        age_seconds=age,
        fresh=fresh,
        status=status,
        reasons=reasons,
        path=_rel(selected_path, root_path),
        confidence=confidence,
        selection_source=selection_source,
        session_file_expected=expected_session_rel,
        static_anchor_present=static_present,
        static_anchor=static_anchor,
        static_anchor_path=static_path,
        root_bound=root_bound,
        workspace_bound=workspace_bound,
        host=str(anchor_host) if anchor_host else None,
        candidates=candidate_summaries,
    )


def _anchor_filename_hash(path: Path) -> str | None:
    """Return the 32-hex digest part of a real session anchor filename."""

    try:
        stem = path.stem
    except AttributeError:
        return None
    return stem if len(stem) == 32 and all(ch in "0123456789abcdef" for ch in stem) else None


def session_anchor_hash(session_id: str) -> str:
    return hashlib.sha256(str(session_id).encode("utf-8")).hexdigest()[:32]


__all__ = [
    "SESSION_ANCHOR_DIR",
    "SESSION_ENV_NAMES",
    "STATIC_ANCHOR_DIR",
    "resolve_session_id",
    "select_session_anchor",
    "session_anchor_hash",
    "session_anchor_path",
]

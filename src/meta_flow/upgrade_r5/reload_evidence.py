"""Reload evidence adapters for UpgradeService.verify_reload (CHG-0044).

A plain caller-supplied version mapping/callable is only a declaration and
cannot clear the reload block.  Accepted actual-load evidence is either:

* a real ``meta_flow.host_adapter`` ``BindResult`` (optionally paired with a
  ``ProbeResult``), validating actual load, session-start anchor, project/
  role/host/root identity, complete role rules and entry versions; or
* an explicit :class:`ReloadEvidence` record (or mapping with the same fields)
  captured in the new session for cases HostAdapter cannot bind (e.g., a
  reverted older version or an absent fresh install).  It must carry a
  verified ``session-start`` anchor for the new session, verified actual-load
  evidence and actual loaded entries with rule versions (empty only when
  ``absent`` is explicitly proven).

Any missing, mismatched or self-declared-only input fails closed with a
structured mismatch record.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from meta_flow.host_adapter import BindResult, ProbeResult

from . import errors
from .digest import object_digest
from .fsops import path_identity, validate_rel_path

KNOWN_HOSTS = {"claude-code", "codex"}
HOST_SESSION_SOURCES = {"host_session", "host_load"}


@dataclass(frozen=True)
class ReloadEvidence:
    """Explicit new-session actual-load evidence for one directory."""

    project_id: str
    role: str
    host: str
    root: str
    session_id: str
    observed_version: str | None = None
    absent: bool = False
    source: str = "host_session"
    entries: tuple[dict[str, Any], ...] = ()
    session_start: Mapping[str, Any] = field(default_factory=dict)
    actual_load_verified: bool = False
    evidence_level: str = "isolated"

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "role": self.role,
            "host": self.host,
            "root": self.root,
            "session_id": self.session_id,
            "observed_version": self.observed_version,
            "absent": self.absent,
            "source": self.source,
            "entries": [dict(item) for item in self.entries],
            "session_start": dict(self.session_start),
            "actual_load_verified": self.actual_load_verified,
            "evidence_level": self.evidence_level,
        }


def _plain(value: Any) -> Any:
    if hasattr(value, "to_dict") and callable(value.to_dict):
        value = value.to_dict()
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def plain_evidence(value: Any) -> Any:
    """Return a JSON-serializable copy of caller evidence (fail-closed reading)."""
    return _plain(value)


def _unwrap_pair(raw: Any) -> Any:
    if isinstance(raw, Mapping) and (
        "binding" in raw or "bind" in raw or "probe" in raw
    ):
        binding = raw.get("binding", raw.get("bind"))
        if binding is not None:
            return binding
    return raw


def evidence_host(raw: Any) -> str:
    """Best-effort host claimed by one evidence item (before validation)."""
    data = _plain(_unwrap_pair(raw))
    if isinstance(data, Mapping):
        return str(data.get("host") or "")
    return ""


def evidence_session_id(raw: Any) -> str:
    """Best-effort session id claimed by one evidence item (before validation)."""
    data = _plain(_unwrap_pair(raw))
    if not isinstance(data, Mapping):
        return ""
    if data.get("session_id") not in (None, ""):
        return str(data.get("session_id"))
    session_start = data.get("session_start")
    if isinstance(session_start, Mapping):
        return str(session_start.get("session_id") or "")
    return ""


def _mismatch(code: str, reason: str, detail: dict[str, Any] | None = None) -> dict[str, Any]:
    item = {"code": code, "reason": reason}
    if detail:
        item["detail"] = detail
    return item


def _looks_like_bind(value: Any) -> bool:
    if isinstance(value, BindResult):
        return True
    if isinstance(value, Mapping):
        keys = set(value)
        return {
            "ok",
            "status",
            "rule_version",
            "actual_load",
            "session_start",
            "role_rules",
            "root",
            "project_id",
        } <= keys
    return False


def _looks_like_probe(value: Any) -> bool:
    if isinstance(value, ProbeResult):
        return True
    if isinstance(value, Mapping):
        keys = set(value)
        return {
            "ok",
            "status",
            "rule_version",
            "expected_rule_version",
            "host",
            "role",
            "project_kind",
        } <= keys and not _looks_like_bind(value) and "actual_load" not in value
    return False


def _looks_like_structured(value: Any) -> bool:
    if isinstance(value, ReloadEvidence):
        return True
    if isinstance(value, Mapping):
        return bool(
            set(value)
            & {"entries", "session_start", "actual_load", "actual_load_verified", "absent"}
        ) or ("source" in value and "observed_version" in value)
    return False


def _evidence_source_of(raw: Any) -> dict[str, Any]:
    if _looks_like_bind(raw):
        return {"kind": "host_binding"}
    if _looks_like_probe(raw):
        return {"kind": "host_probe_only"}
    if _looks_like_structured(raw):
        return {"kind": "structured"}
    if isinstance(raw, Mapping) and (
        "binding" in raw or "bind" in raw or "probe" in raw
    ):
        return {"kind": "binding_pair"}
    return {"kind": "declared"}


def evidence_identity(raw: Any) -> dict[str, str] | None:
    """Best-effort identity of an evidence item for list/sequence matching."""
    if isinstance(raw, Mapping) and isinstance(raw.get("hosts"), Mapping):
        for item in raw["hosts"].values():
            identity = evidence_identity(item)
            if identity is not None:
                return identity
        return None
    if _looks_like_bind(raw):
        data = _plain(raw)
        return {
            "project_id": str(data.get("project_id") or ""),
            "role": str(data.get("role") or ""),
            "host": str(data.get("host") or ""),
            "root": str(data.get("root") or ""),
        }
    if _looks_like_structured(raw):
        data = _plain(raw)
        if isinstance(data, Mapping):
            return {
                "project_id": str(data.get("project_id") or ""),
                "role": str(data.get("role") or ""),
                "host": str(data.get("host") or ""),
                "root": str(data.get("root") or ""),
            }
    return None


def is_single_evidence(value: Any) -> bool:
    """True when the value is one evidence record rather than a directory map."""
    if isinstance(value, ReloadEvidence):
        return True
    if _looks_like_bind(value) or _looks_like_probe(value) or _looks_like_structured(value):
        return True
    if isinstance(value, Mapping) and isinstance(value.get("hosts"), Mapping):
        return True
    return isinstance(value, Mapping) and bool(
        {"binding", "bind", "probe"} & set(value)
    )


def identity_matches(identity: Mapping[str, str] | None, dir_ctx: Mapping[str, Any]) -> bool:
    if identity is None:
        return False
    if identity.get("project_id") and identity["project_id"] != str(
        dir_ctx.get("project_id") or ""
    ):
        return False
    if identity.get("role") and identity["role"] != str(dir_ctx.get("role") or ""):
        return False
    host = identity.get("host") or ""
    dir_host = str(dir_ctx.get("host") or "both")
    if host and host not in KNOWN_HOSTS:
        return False
    if host and dir_host != "both" and host != dir_host:
        return False
    return _root_matches(identity.get("root") or "", str(dir_ctx.get("root") or ""))


def _root_matches(evidence_root: str, expected_root: str) -> bool:
    if not evidence_root or not expected_root:
        return False
    left = path_identity(evidence_root)
    right = path_identity(expected_root)
    if left is None or right is None:
        return str(evidence_root) == str(expected_root)
    if left.get("kind") != right.get("kind"):
        return False
    if left.get("kind") == "directory":
        return left.get("realpath") == right.get("realpath")
    return str(evidence_root) == str(expected_root)


def _identity_errors(
    *,
    evidence_host: str,
    evidence_role: str,
    evidence_project: str,
    evidence_kind: str,
    evidence_root: str,
    dir_id: str,
    dir_ctx: Mapping[str, Any],
    source_label: str,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if evidence_role != str(dir_ctx.get("role") or ""):
        items.append(
            _mismatch(
                errors.RELOAD_EVIDENCE_MISSING,
                f"{source_label}_role_mismatch",
                {"expected": dir_ctx.get("role"), "observed": evidence_role},
            )
        )
    if evidence_project != str(dir_ctx.get("project_id") or ""):
        items.append(
            _mismatch(
                errors.RELOAD_EVIDENCE_MISSING,
                f"{source_label}_project_mismatch",
                {"expected": dir_ctx.get("project_id"), "observed": evidence_project},
            )
        )
    if evidence_kind and str(dir_ctx.get("project_kind") or "") not in ("", "unknown"):
        if evidence_kind != str(dir_ctx.get("project_kind")):
            items.append(
                _mismatch(
                    errors.RELOAD_EVIDENCE_MISSING,
                    f"{source_label}_project_kind_mismatch",
                    {"expected": dir_ctx.get("project_kind"), "observed": evidence_kind},
                )
            )
    if evidence_host not in KNOWN_HOSTS:
        items.append(
            _mismatch(
                errors.RELOAD_EVIDENCE_MISSING,
                f"{source_label}_host_unknown",
                {"host": evidence_host},
            )
        )
    elif str(dir_ctx.get("host") or "both") != "both" and evidence_host != str(
        dir_ctx.get("host")
    ):
        items.append(
            _mismatch(
                errors.RELOAD_EVIDENCE_MISSING,
                f"{source_label}_host_mismatch",
                {"expected": dir_ctx.get("host"), "observed": evidence_host},
            )
        )
    if not _root_matches(evidence_root, str(dir_ctx.get("root") or "")):
        items.append(
            _mismatch(
                errors.RELOAD_EVIDENCE_MISSING,
                f"{source_label}_root_mismatch",
                {"expected": dir_ctx.get("root"), "observed": evidence_root},
            )
        )
    return items


def _session_errors(
    session_start: Any,
    *,
    new_session_id: str,
    dir_ctx: Mapping[str, Any],
    evidence_host: str,
    evidence_role: str,
    evidence_project: str,
    source_label: str,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if not isinstance(session_start, Mapping):
        return [
            _mismatch(
                errors.RELOAD_EVIDENCE_MISSING,
                f"{source_label}_session_start_missing",
            )
        ]
    if session_start.get("verified") is not True:
        items.append(
            _mismatch(
                errors.RELOAD_EVIDENCE_MISSING,
                f"{source_label}_session_start_unverified",
            )
        )
    if str(session_start.get("source") or "") != "session-start":
        items.append(
            _mismatch(
                errors.RELOAD_EVIDENCE_MISSING,
                f"{source_label}_session_start_source_invalid",
                {"source": session_start.get("source")},
            )
        )
    if str(session_start.get("session_id") or "") != new_session_id:
        items.append(
            _mismatch(
                errors.RELOAD_EVIDENCE_MISSING,
                f"{source_label}_session_mismatch",
                {
                    "expected": new_session_id,
                    "observed": session_start.get("session_id"),
                },
            )
        )
    role = session_start.get("role")
    host = session_start.get("host")
    project = session_start.get("project_id")
    if role is not None and str(role) != evidence_role:
        items.append(
            _mismatch(
                errors.RELOAD_EVIDENCE_MISSING,
                f"{source_label}_session_role_mismatch",
            )
        )
    status_value = str(session_start.get("status", "")).strip().lower()
    if session_start.get("active") is False or status_value in {
        "closed",
        "expired",
        "retired",
        "stale",
    }:
        items.append(
            _mismatch(
                errors.RELOAD_EVIDENCE_MISSING,
                f"{source_label}_session_stale",
                {"session_status": status_value or "inactive"},
            )
        )
    anchor = session_start.get("anchor")
    if isinstance(anchor, Mapping):
        anchor_status = str(anchor.get("status", "")).strip().lower()
        anchor_source = str(anchor.get("source", "")).strip().lower()
        if anchor.get("active") is False or anchor_status in {
            "closed",
            "expired",
            "retired",
            "stale",
        }:
            items.append(
                _mismatch(
                    errors.RELOAD_EVIDENCE_MISSING,
                    f"{source_label}_session_anchor_stale",
                    {"session_status": anchor_status or "inactive"},
                )
            )
        if anchor_source and anchor_source != "session-start":
            items.append(
                _mismatch(
                    errors.RELOAD_EVIDENCE_MISSING,
                    f"{source_label}_session_anchor_source_invalid",
                    {"anchor_source": anchor_source},
                )
            )
    if host is not None and str(host) != evidence_host:
        items.append(
            _mismatch(
                errors.RELOAD_EVIDENCE_MISSING,
                f"{source_label}_session_host_mismatch",
            )
        )
    if project is not None and str(project) != evidence_project:
        items.append(
            _mismatch(
                errors.RELOAD_EVIDENCE_MISSING,
                f"{source_label}_session_project_mismatch",
            )
        )
    if dir_ctx.get("role") and role is not None and str(role) != str(dir_ctx["role"]):
        items.append(
            _mismatch(
                errors.RELOAD_EVIDENCE_MISSING,
                f"{source_label}_session_directory_mismatch",
            )
        )
    return items


def _parse_bind(
    raw: Any,
    *,
    directory_id: str,
    dir_ctx: Mapping[str, Any],
    new_session_id: str,
    operation_paths: set[str],
    pair_probe: Any | None = None,
) -> dict[str, Any]:
    data = _plain(raw)
    assert isinstance(data, Mapping)
    errors_list: list[dict[str, Any]] = []
    source = "host_binding"
    if data.get("ok") is not True or str(data.get("status") or "") != "ok":
        errors_list.append(
            _mismatch(
                errors.RELOAD_EVIDENCE_MISSING,
                "host_binding_not_ok",
                {"status": data.get("status"), "deny": data.get("deny")},
            )
        )
    host = str(data.get("host") or "")
    role = str(data.get("role") or "")
    project_id = str(data.get("project_id") or "")
    project_kind = str(data.get("project_kind") or "")
    root = str(data.get("root") or "")
    version = str(data.get("rule_version") or "")
    errors_list.extend(
        _identity_errors(
            evidence_host=host,
            evidence_role=role,
            evidence_project=project_id,
            evidence_kind=project_kind,
            evidence_root=root,
            dir_id=directory_id,
            dir_ctx=dir_ctx,
            source_label="host_binding",
        )
    )
    actual_load = data.get("actual_load")
    if not isinstance(actual_load, Mapping) or actual_load.get("verified") is not True:
        errors_list.append(
            _mismatch(
                errors.RELOAD_EVIDENCE_MISSING,
                "host_binding_actual_load_unverified",
            )
        )
    errors_list.extend(
        _session_errors(
            data.get("session_start"),
            new_session_id=new_session_id,
            dir_ctx=dir_ctx,
            evidence_host=host,
            evidence_role=role,
            evidence_project=project_id,
            source_label="host_binding",
        )
    )
    role_rules = data.get("role_rules")
    if not isinstance(role_rules, Mapping) or role_rules.get("rules_complete") is not True:
        errors_list.append(
            _mismatch(
                errors.RELOAD_EVIDENCE_MISSING,
                "host_binding_rules_incomplete",
            )
        )
    elif role_rules.get("rule_version") not in (None, "", version):
        errors_list.append(
            _mismatch(
                errors.RELOAD_EVIDENCE_MISSING,
                "host_binding_rules_version_mismatch",
                {"rule_version": role_rules.get("rule_version"), "version": version},
            )
        )
    if not version:
        errors_list.append(
            _mismatch(errors.RELOAD_EVIDENCE_MISSING, "host_binding_version_missing")
        )
    entries_raw = data.get("effective_entries")
    entries: list[dict[str, Any]] = []
    if not isinstance(entries_raw, Sequence) or isinstance(entries_raw, (str, bytes)):
        entries_raw = []
    for item in entries_raw:
        if not isinstance(item, Mapping):
            continue
        path = str(item.get("path") or "")
        entry_version = item.get("rule_version")
        if entry_version is not None and str(entry_version) != version:
            errors_list.append(
                _mismatch(
                    errors.RELOAD_MISMATCH,
                    "host_binding_entry_version_mismatch",
                    {"path": path, "entry_version": entry_version, "version": version},
                )
            )
        load = item.get("load")
        if load is not None and str(load) != "actual":
            errors_list.append(
                _mismatch(
                    errors.RELOAD_EVIDENCE_MISSING,
                    "host_binding_entry_not_actual",
                    {"path": path, "load": load},
                )
            )
        entries.append(
            {
                "path": path,
                "kind": item.get("kind"),
                "rule_version": entry_version or version,
                "load": "actual",
            }
        )
    if not entries:
        errors_list.append(
            _mismatch(errors.RELOAD_EVIDENCE_MISSING, "host_binding_entries_missing")
        )
    elif not any(str(item.get("path") or "") in operation_paths for item in entries):
        errors_list.append(
            _mismatch(
                errors.RELOAD_EVIDENCE_MISSING,
                "host_binding_entries_not_in_run",
            )
        )
    probe_summary: dict[str, Any] | None = None
    probe = pair_probe if pair_probe is not None else data.get("probe")
    if probe is not None:
        probe_summary, probe_errors = _validate_probe(
            probe, version=version, host=host, role=role, project_kind=project_kind
        )
        errors_list.extend(probe_errors)
        if probe_summary is not None:
            source = "host_binding"
    record: dict[str, Any] = {
        "source": source,
        "directory_id": directory_id,
        "project_id": project_id,
        "role": role,
        "host": host,
        "project_kind": project_kind,
        "root": root,
        "session_id": new_session_id,
        "observed_version": version or None,
        "absent": False,
        "entries": entries,
        "session_start": _plain(data.get("session_start")),
        "actual_load_verified": bool(
            isinstance(actual_load, Mapping) and actual_load.get("verified") is True
        ),
        "actual_load_basis": (
            str(actual_load.get("basis")) if isinstance(actual_load, Mapping) else None
        ),
        "actual_load_evidence_level": (
            str(actual_load.get("evidence_level"))
            if isinstance(actual_load, Mapping)
            else None
        ),
        "role_rules_complete": bool(
            isinstance(role_rules, Mapping) and role_rules.get("rules_complete") is True
        ),
        "probe": probe_summary,
    }
    record["digest"] = object_digest(
        {
            "source": source,
            "directory_id": directory_id,
            "identity": [project_id, role, host, project_kind, root],
            "session_id": new_session_id,
            "observed_version": record["observed_version"],
            "entries": entries,
            "probe": probe_summary,
        }
    )
    return {
        "observed": record["observed_version"],
        "source": source,
        "record": record,
        "errors": errors_list,
    }


def _validate_probe(
    probe: Any,
    *,
    version: str,
    host: str,
    role: str,
    project_kind: str,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    errors_list: list[dict[str, Any]] = []
    if not _looks_like_probe(probe):
        errors_list.append(
            _mismatch(errors.RELOAD_EVIDENCE_MISSING, "host_probe_invalid")
        )
        return None, errors_list
    data = _plain(probe)
    assert isinstance(data, Mapping)
    if data.get("ok") is not True or str(data.get("status") or "") != "ok":
        errors_list.append(
            _mismatch(
                errors.RELOAD_EVIDENCE_MISSING,
                "host_probe_not_ok",
                {"status": data.get("status"), "deny": data.get("deny")},
            )
        )
    probe_version = str(data.get("rule_version") or "")
    expected_version = str(data.get("expected_rule_version") or "")
    if probe_version != version or expected_version != version:
        errors_list.append(
            _mismatch(
                errors.RELOAD_MISMATCH,
                "host_probe_version_mismatch",
                {
                    "probe_version": probe_version,
                    "expected_rule_version": expected_version,
                    "binding_version": version,
                },
            )
        )
    if str(data.get("host") or "") != host:
        errors_list.append(
            _mismatch(errors.RELOAD_EVIDENCE_MISSING, "host_probe_host_mismatch")
        )
    if str(data.get("role") or "") != role:
        errors_list.append(
            _mismatch(errors.RELOAD_EVIDENCE_MISSING, "host_probe_role_mismatch")
        )
    if str(data.get("project_kind") or "") != project_kind:
        errors_list.append(
            _mismatch(errors.RELOAD_EVIDENCE_MISSING, "host_probe_project_kind_mismatch")
        )
    summary = {
        "host": data.get("host"),
        "role": data.get("role"),
        "project_kind": data.get("project_kind"),
        "rule_version": probe_version,
        "expected_rule_version": expected_version,
        "evidence_level": data.get("evidence_level"),
    }
    summary["digest"] = object_digest(summary)
    return summary, errors_list


def _parse_structured(
    raw: Any,
    *,
    directory_id: str,
    dir_ctx: Mapping[str, Any],
    new_session_id: str,
    operation_paths: set[str],
) -> dict[str, Any]:
    if isinstance(raw, ReloadEvidence):
        data = raw.to_dict()
        actual_load_verified = raw.actual_load_verified
        in_entries = list(raw.entries)
    else:
        assert isinstance(raw, Mapping)
        data = _plain(raw)
        assert isinstance(data, Mapping)
        actual_load = data.get("actual_load")
        actual_load_verified = bool(
            data.get("actual_load_verified") is True
            or (isinstance(actual_load, Mapping) and actual_load.get("verified") is True)
        )
        in_entries = list(data.get("entries") or [])
    errors_list: list[dict[str, Any]] = []
    source_raw = str(data.get("source") or "host_session").strip().lower()
    if source_raw not in HOST_SESSION_SOURCES:
        errors_list.append(
            _mismatch(
                errors.RELOAD_EVIDENCE_MISSING,
                "structured_evidence_source_invalid",
                {"source": source_raw},
            )
        )
    host = str(data.get("host") or "").strip().lower()
    role = str(data.get("role") or "").strip().lower()
    project_id = str(data.get("project_id") or "")
    root = str(data.get("root") or "")
    session_id = str(data.get("session_id") or "")
    errors_list.extend(
        _identity_errors(
            evidence_host=host,
            evidence_role=role,
            evidence_project=project_id,
            evidence_kind="",
            evidence_root=root,
            dir_id=directory_id,
            dir_ctx=dir_ctx,
            source_label="host_session",
        )
    )
    if session_id != new_session_id:
        errors_list.append(
            _mismatch(
                errors.RELOAD_EVIDENCE_MISSING,
                "host_session_session_mismatch",
                {"expected": new_session_id, "observed": session_id},
            )
        )
    errors_list.extend(
        _session_errors(
            data.get("session_start"),
            new_session_id=new_session_id,
            dir_ctx=dir_ctx,
            evidence_host=host,
            evidence_role=role,
            evidence_project=project_id,
            source_label="host_session",
        )
    )
    if not actual_load_verified:
        errors_list.append(
            _mismatch(errors.RELOAD_EVIDENCE_MISSING, "host_session_actual_load_unverified")
        )
    absent = data.get("absent") is True
    declared_version = data.get("observed_version")
    entries: list[dict[str, Any]] = []
    observed: str | None
    if absent:
        if in_entries:
            errors_list.append(
                _mismatch(
                    errors.RELOAD_EVIDENCE_MISSING, "absent_evidence_has_entries"
                )
            )
        if declared_version not in (None, "", "absent"):
            errors_list.append(
                _mismatch(
                    errors.RELOAD_MISMATCH,
                    "absent_evidence_has_version",
                    {"observed_version": declared_version},
                )
            )
        observed = "absent"
    else:
        if not in_entries:
            errors_list.append(
                _mismatch(errors.RELOAD_EVIDENCE_MISSING, "host_session_entries_missing")
            )
        versions: set[str] = set()
        for item in in_entries:
            if not isinstance(item, Mapping):
                errors_list.append(
                    _mismatch(errors.RELOAD_EVIDENCE_MISSING, "host_session_entry_invalid")
                )
                continue
            path = str(item.get("path") or "")
            try:
                validate_rel_path(path, label="entry")
            except Exception:  # noqa: BLE001 - invalid evidence path is rejected
                errors_list.append(
                    _mismatch(
                        errors.RELOAD_EVIDENCE_MISSING,
                        "host_session_entry_path_invalid",
                        {"path": path},
                    )
                )
                continue
            if str(item.get("load") or "").strip().lower() != "actual":
                errors_list.append(
                    _mismatch(
                        errors.RELOAD_EVIDENCE_MISSING,
                        "host_session_entry_not_actual",
                        {"path": path, "load": item.get("load")},
                    )
                )
                continue
            version = item.get("rule_version", item.get("version"))
            if not isinstance(version, str) or not version.strip():
                errors_list.append(
                    _mismatch(
                        errors.RELOAD_EVIDENCE_MISSING,
                        "host_session_entry_version_missing",
                        {"path": path},
                    )
                )
                continue
            versions.add(version.strip())
            entries.append(
                {
                    "path": path,
                    "kind": item.get("kind"),
                    "rule_version": version.strip(),
                    "load": "actual",
                }
            )
        if len(versions) > 1:
            errors_list.append(
                _mismatch(
                    errors.RELOAD_MISMATCH,
                    "host_session_entry_versions_disagree",
                    {"versions": sorted(versions)},
                )
            )
        observed = next(iter(versions)) if len(versions) == 1 else None
        if observed and declared_version not in (None, "", observed):
            errors_list.append(
                _mismatch(
                    errors.RELOAD_MISMATCH,
                    "declared_observed_version_mismatch",
                    {"declared": declared_version, "entries": observed},
                )
            )
        if entries and not any(item["path"] in operation_paths for item in entries):
            errors_list.append(
                _mismatch(
                    errors.RELOAD_EVIDENCE_MISSING,
                    "host_session_entries_not_in_run",
                )
            )
    record: dict[str, Any] = {
        "source": "host_session",
        "directory_id": directory_id,
        "project_id": project_id,
        "role": role,
        "host": host,
        "project_kind": _plain(data.get("project_kind")),
        "root": root,
        "session_id": session_id,
        "observed_version": None if absent else observed,
        "absent": absent,
        "entries": entries,
        "session_start": _plain(data.get("session_start")),
        "actual_load_verified": actual_load_verified,
        "evidence_level": data.get("evidence_level") or "isolated",
    }
    record["digest"] = object_digest(
        {
            "source": "host_session",
            "directory_id": directory_id,
            "identity": [project_id, role, host, root],
            "session_id": session_id,
            "observed": record["observed_version"],
            "absent": absent,
            "entries": entries,
            "actual_load_verified": actual_load_verified,
        }
    )
    return {
        "observed": observed,
        "source": "host_session",
        "record": record,
        "errors": errors_list,
    }


def parse_reload_evidence(
    raw: Any,
    *,
    directory_id: str,
    dir_ctx: Mapping[str, Any],
    new_session_id: str,
    operation_paths: set[str],
) -> dict[str, Any]:
    """Validate one directory's evidence; never returns success on missing proof."""
    if _looks_like_bind(raw):
        return _parse_bind(
            raw,
            directory_id=directory_id,
            dir_ctx=dir_ctx,
            new_session_id=new_session_id,
            operation_paths=operation_paths,
        )
    if _looks_like_probe(raw):
        return {
            "observed": None,
            "source": "host_probe_only",
            "record": {"source": "host_probe_only", "directory_id": directory_id},
            "errors": [
                _mismatch(
                    errors.RELOAD_EVIDENCE_MISSING,
                    "host_probe_requires_verified_binding",
                )
            ],
        }
    if isinstance(raw, Mapping) and (
        "binding" in raw or "bind" in raw or "probe" in raw
    ):
        binding = raw.get("binding", raw.get("bind"))
        probe = raw.get("probe")
        if binding is None:
            return {
                "observed": None,
                "source": "host_probe_only",
                "record": {"source": "host_probe_only", "directory_id": directory_id},
                "errors": [
                    _mismatch(
                        errors.RELOAD_EVIDENCE_MISSING,
                        "host_probe_requires_verified_binding",
                    )
                ],
            }
        result = _parse_bind(
            binding,
            directory_id=directory_id,
            dir_ctx=dir_ctx,
            new_session_id=new_session_id,
            operation_paths=operation_paths,
            pair_probe=probe,
        )
        return result
    if _looks_like_structured(raw):
        return _parse_structured(
            raw,
            directory_id=directory_id,
            dir_ctx=dir_ctx,
            new_session_id=new_session_id,
            operation_paths=operation_paths,
        )
    declared = raw if isinstance(raw, (str, int, float)) else None
    if isinstance(raw, Mapping):
        for key in ("version", "observed_version", "effective_version"):
            if key in raw:
                declared = raw.get(key)
                break
    return {
        "observed": str(declared) if declared is not None else None,
        "source": "declared_only",
        "record": {
            "source": "declared_only",
            "directory_id": directory_id,
            "declared": _plain(raw),
        },
        "errors": [
            _mismatch(
                errors.RELOAD_EVIDENCE_MISSING,
                "declared_version_without_actual_load_evidence",
                {"declared": _plain(raw)},
            )
        ],
    }

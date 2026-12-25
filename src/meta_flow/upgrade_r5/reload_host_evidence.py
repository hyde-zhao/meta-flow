"""Per directory x run x host persisted reload evidence for host='both'.

F4-R: a ``host='both'`` directory only becomes verified/authorized when every
configured host has current, independent new-session disk readback ->
Bind/Probe -> WriteManifest -> StateStore evidence.  Single-host calls are
pending (never authorized).  Evidence is keyed by run, directory and host in
the run ledger so a restarted service can continue, drift/stale anchors
invalidate old evidence, and consumed evidence is never replayed.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from meta_flow.host_adapter import load_session_from_anchor, read_install_snapshot

from . import errors
from .digest import object_digest
from .reload_evidence import (
    KNOWN_HOSTS,
    evidence_host,
    evidence_session_id,
    parse_reload_evidence,
    plain_evidence,
)

BOTH_HOSTS = tuple(sorted(KNOWN_HOSTS))
HOST_EVIDENCE_STATUS_PENDING = "verified_pending"
HOST_EVIDENCE_STATUS_CONSUMED = "consumed"
HOST_EVIDENCE_STATUS_INVALIDATED = "invalidated"


class ReloadHostEvidenceMixin:
    @staticmethod
    def _now_iso() -> str:
        return datetime.now(UTC).isoformat()

    @staticmethod
    def _snapshot_fingerprint(snapshot: Any) -> str:
        if hasattr(snapshot, "to_dict") and callable(snapshot.to_dict):
            return object_digest(snapshot.to_dict())
        if isinstance(snapshot, Mapping):
            return object_digest(dict(snapshot))
        return object_digest(str(snapshot))

    @staticmethod
    def _hard_used_sessions(ledger: Mapping[str, Any]) -> set[str]:
        values: list[Any] = [
            ledger.get("apply_session_id"),
            ledger.get("resume_session_id"),
            *ledger.get("recovery_sessions", []),
        ]
        return {str(value) for value in values if value}

    @staticmethod
    def _host_evidence_run_bucket(
        ledger: Mapping[str, Any],
        run_id: str,
        *,
        create: bool = False,
    ) -> dict[str, Any]:
        root = ledger.get("reload_host_evidence")
        if not isinstance(root, dict):
            if not create:
                return {}
            root = {}
            ledger["reload_host_evidence"] = root
        bucket = root.get(run_id)
        if not isinstance(bucket, dict):
            if not create:
                return {}
            bucket = {}
            root[run_id] = bucket
        return bucket

    @staticmethod
    def _archive_host_record(
        ledger: dict[str, Any], record: Mapping[str, Any], reason: str
    ) -> None:
        history = ledger.setdefault("reload_host_evidence_history", [])
        if not isinstance(history, list):
            history = []
            ledger["reload_host_evidence_history"] = history
        item = dict(record)
        item["archived_reason"] = reason
        item["archived_at"] = datetime.now(UTC).isoformat()
        history.append(item)

    @staticmethod
    def _invalidate_host_record(
        ledger: dict[str, Any], record: dict[str, Any], reason: str
    ) -> None:
        record["status"] = HOST_EVIDENCE_STATUS_INVALIDATED
        record["reason"] = reason
        record["invalidated_at"] = datetime.now(UTC).isoformat()

    def _invalidate_pending_hosts_for_dir(
        self,
        ledger: dict[str, Any],
        run_id: str,
        dir_id: str,
        reason: str,
    ) -> list[str]:
        bucket = self._host_evidence_run_bucket(ledger, run_id)
        dir_bucket = bucket.get(dir_id) if isinstance(bucket, Mapping) else None
        if not isinstance(dir_bucket, dict):
            return []
        invalidated: list[str] = []
        for host, record in sorted(dir_bucket.items()):
            if not isinstance(record, dict):
                continue
            if record.get("status") == HOST_EVIDENCE_STATUS_PENDING:
                self._invalidate_host_record(ledger, record, reason)
                invalidated.append(str(host))
        return invalidated

    def _store_host_record(
        self,
        ledger: dict[str, Any],
        *,
        run_id: str,
        dir_id: str,
        host: str,
        session_id: str,
        raw: Any,
        parsed: Mapping[str, Any],
        meta: Mapping[str, Any] | None,
        status: str,
        consumed_by_session: str | None = None,
    ) -> dict[str, Any]:
        run_bucket = self._host_evidence_run_bucket(ledger, run_id, create=True)
        dir_bucket = run_bucket.setdefault(dir_id, {})
        existing = dir_bucket.get(host)
        if isinstance(existing, Mapping):
            replace = (
                existing.get("session_id") != session_id
                or existing.get("evidence_digest") != parsed["record"].get("digest")
                or existing.get("status") != status
            )
            if replace:
                self._archive_host_record(ledger, existing, f"superseded_by_{status}")
        meta_map = meta if isinstance(meta, Mapping) else {}
        session_start = parsed["record"].get("session_start")
        anchor = (
            session_start.get("anchor") if isinstance(session_start, Mapping) else None
        )
        anchor_digest = (
            object_digest(dict(anchor)) if isinstance(anchor, Mapping) else None
        )
        host_check = meta_map.get("host_check")
        record = {
            "run_id": run_id,
            "directory_id": dir_id,
            "host": host,
            "session_id": session_id,
            "status": status,
            "reason": None,
            "collected_at": self._now_iso(),
            "consumed_at": self._now_iso() if consumed_by_session else None,
            "consumed_by_session": consumed_by_session,
            "evidence": plain_evidence(raw),
            "parse_record": parsed["record"],
            "evidence_digest": parsed["record"].get("digest"),
            "snapshot_fingerprint": meta_map.get("snapshot_fingerprint"),
            "session_anchor_digest": anchor_digest,
            "host_check": dict(host_check) if isinstance(host_check, Mapping) else None,
            "disk_verified": bool(
                meta_map.get(
                    "disk_verified", meta_map.get("snapshot_fingerprint") is not None
                )
            ),
        }
        dir_bucket[host] = record
        return record

    def _host_session_freshness_errors(
        self,
        session_id: str,
        *,
        run_id: str,
        host: str,
        new_session_id: str,
        ledger: Mapping[str, Any],
        persisted: Mapping[str, Any],
        dir_id: str,
    ) -> list[tuple[str, dict[str, Any]]]:
        errors_list: list[tuple[str, dict[str, Any]]] = []
        if not session_id:
            return [("host_evidence_session_missing", {"host": host})]
        hard = self._hard_used_sessions(ledger)
        verified = {
            str(value)
            for value in (ledger.get("verified_reload_sessions") or [])
            if value
        }
        attempts = {
            str(value)
            for value in (ledger.get("reload_attempt_sessions") or [])
            if value
        }
        persisted_record = persisted.get(host)
        persisted_match = (
            isinstance(persisted_record, Mapping)
            and persisted_record.get("status") == HOST_EVIDENCE_STATUS_PENDING
            and str(persisted_record.get("session_id") or "") == session_id
            and str(persisted_record.get("run_id") or "") == run_id
            and str(persisted_record.get("directory_id") or "") == dir_id
            and str(persisted_record.get("host") or "") == host
        )
        if session_id in hard:
            errors_list.append(
                (
                    "host_session_not_new",
                    {
                        "host": host,
                        "session_id": session_id,
                        "reason": "apply_resume_or_recovery_session",
                    },
                )
            )
        elif session_id in verified:
            errors_list.append(
                (
                    "host_session_already_verified",
                    {"host": host, "session_id": session_id},
                )
            )
        elif session_id == new_session_id:
            # The current session is already required to be fresh relative to
            # apply/resume/recovery/previous reload attempts by verify_reload.
            pass
        elif session_id in attempts and not persisted_match:
            errors_list.append(
                (
                    "host_session_reused",
                    {"host": host, "session_id": session_id},
                )
            )
        elif session_id in attempts and persisted_match:
            # Re-stating an already persisted pending host evidence is
            # allowed only when it is byte-for-byte the same evidence
            # (digest checked by the caller after parsing).
            pass
        return errors_list

    def _validate_pending_host_record(
        self,
        ledger: Mapping[str, Any],
        run_id: str,
        dir_id: str,
        dir_ctx: Mapping[str, Any],
        host: str,
        record: Mapping[str, Any],
        operation_paths: set[str],
        expected: str | None,
    ) -> tuple[dict[str, Any] | None, str | None, dict[str, Any] | None]:
        if (
            str(record.get("run_id") or "") != run_id
            or str(record.get("directory_id") or "") != dir_id
            or str(record.get("host") or "") != host
        ):
            return None, "host_evidence_identity_mismatch", None
        if record.get("status") != HOST_EVIDENCE_STATUS_PENDING:
            return None, "host_evidence_not_pending", None
        raw = record.get("evidence")
        session_id = str(record.get("session_id") or "")
        if not session_id or evidence_session_id(raw) != session_id:
            return None, "host_evidence_session_mismatch", None
        hard = self._hard_used_sessions(ledger)
        if session_id in hard:
            return (
                None,
                "host_session_not_new",
                {"session_id": session_id, "reason": "apply_resume_or_recovery_session"},
            )
        verified = {
            str(value)
            for value in (ledger.get("verified_reload_sessions") or [])
            if value
        }
        if session_id in verified:
            return None, "host_session_already_verified", {"session_id": session_id}
        parsed = parse_reload_evidence(
            raw,
            directory_id=dir_id,
            dir_ctx=dict(dir_ctx),
            new_session_id=session_id,
            operation_paths=operation_paths,
        )
        parsed_record = parsed["record"]
        if parsed["errors"]:
            return (
                None,
                "host_evidence_invalid",
                {"errors": [dict(item) for item in parsed["errors"][:3]]},
            )
        if str(parsed_record.get("host") or "") != host:
            return None, "host_evidence_host_mismatch", None
        stored_digest = record.get("evidence_digest")
        if stored_digest and parsed_record.get("digest") != stored_digest:
            return None, "host_evidence_digest_mismatch", None
        expected_ok = (
            parsed["observed"] == "absent"
            if expected is None
            else parsed["observed"] == expected
        )
        if not expected_ok:
            return (
                None,
                "host_version_mismatch",
                {"expected": expected, "observed": parsed["observed"]},
            )
        if record.get("disk_verified"):
            root = str(dir_ctx.get("root") or "")
            role = str(dir_ctx.get("role") or "")
            stored_fingerprint = str(record.get("snapshot_fingerprint") or "")
            if not stored_fingerprint:
                return None, "host_snapshot_fingerprint_missing", None
            snap = read_install_snapshot(
                root,
                role=role,
                host=host,
                project_id=dir_ctx.get("project_id"),
                project_kind=dir_ctx.get("project_kind"),
            )
            if not snap.ok:
                return (
                    None,
                    "host_snapshot_invalid",
                    {"findings": [dict(item) for item in snap.findings]},
                )
            if self._snapshot_fingerprint(snap) != stored_fingerprint:
                return None, "host_snapshot_drift", None
            anchor_digest = str(record.get("session_anchor_digest") or "")
            if not anchor_digest:
                return None, "host_session_anchor_digest_missing", None
            session = load_session_from_anchor(
                root,
                session_id,
                role=role,
                host=host,
                project_id=str(dir_ctx.get("project_id") or "") or None,
            )
            if session is None:
                return None, "host_session_anchor_missing", None
            session_status = str(session.get("status", "")).strip().lower()
            if session.get("active") is False or session_status in {
                "closed",
                "expired",
                "retired",
                "stale",
            }:
                return (
                    None,
                    "host_session_anchor_expired",
                    {"session_status": session_status or "inactive"},
                )
            anchor = session.get("anchor")
            if not isinstance(anchor, Mapping):
                return None, "host_session_anchor_missing", None
            if (
                str(anchor.get("source") or "").strip().lower()
                != "session-start"
            ):
                return None, "host_session_anchor_source_invalid", None
            if object_digest(dict(anchor)) != anchor_digest:
                return None, "host_session_anchor_expired", None
        return parsed, None, None

    def _resolve_both_dir_evidence(
        self,
        raw: Any,
        *,
        run_id: str,
        dir_id: str,
        dir_ctx: Mapping[str, Any],
        new_session_id: str,
        operation_paths: set[str],
        expected: str | None,
        ledger: dict[str, Any],
        meta: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        errors_list: list[dict[str, Any]] = []
        pending_list: list[dict[str, Any]] = []
        candidates: list[dict[str, Any]] = []
        used_records: list[dict[str, Any]] = []
        invalidations: list[tuple[dict[str, Any], str]] = []
        evidence_sessions: list[str] = []
        host_records: dict[str, dict[str, Any]] = {}
        host_sessions: dict[str, str] = {}
        observed_by_host: dict[str, str | None] = {}
        sources: set[str] = set()
        included_hosts: set[str] = set()

        def add_error(
            reason: str,
            *,
            code: str = errors.RELOAD_EVIDENCE_MISSING,
            host: str | None = None,
            detail: dict[str, Any] | None = None,
            observed: str | None = None,
        ) -> None:
            item: dict[str, Any] = {
                "directory_id": dir_id,
                "expected": expected,
                "observed": observed,
                "reason": reason,
                "code": code,
            }
            if host:
                item["host"] = host
            if detail:
                item["detail"] = detail
            errors_list.append(item)

        provided_raw: dict[str, Any] = {}
        fallback_observed: str | None = None
        from_hosts_mapping = isinstance(raw, Mapping) and "hosts" in raw
        if from_hosts_mapping:
            hosts_raw = raw.get("hosts")
            if not isinstance(hosts_raw, Mapping):
                add_error(
                    "hosts_evidence_invalid",
                    detail={"type": type(hosts_raw).__name__},
                )
                hosts_raw = {}
            for key, value in hosts_raw.items():
                host = str(key)
                if host not in BOTH_HOSTS:
                    add_error(
                        "host_evidence_host_unknown",
                        host=host,
                        detail={"hosts": list(BOTH_HOSTS)},
                    )
                    continue
                provided_raw[host] = value
        else:
            host = evidence_host(raw)
            if host not in BOTH_HOSTS:
                parsed_unknown = parse_reload_evidence(
                    raw,
                    directory_id=dir_id,
                    dir_ctx=dict(dir_ctx),
                    new_session_id=new_session_id,
                    operation_paths=operation_paths,
                )
                fallback_observed = parsed_unknown["observed"]
                if parsed_unknown["source"]:
                    sources.add(parsed_unknown["source"])
                for err in parsed_unknown["errors"]:
                    add_error(
                        str(err.get("reason") or "host_evidence_invalid"),
                        code=str(err.get("code") or errors.RELOAD_EVIDENCE_MISSING),
                        detail=err.get("detail"),
                        observed=fallback_observed,
                    )
                if not parsed_unknown["errors"]:
                    add_error(
                        "host_evidence_host_missing_or_unknown",
                        host=host or None,
                        detail={"hosts": list(BOTH_HOSTS)},
                        observed=fallback_observed,
                    )
            else:
                provided_raw[host] = raw

        run_bucket = self._host_evidence_run_bucket(ledger, run_id)
        dir_bucket = run_bucket.get(dir_id) if isinstance(run_bucket, Mapping) else None
        persisted = {
            str(host): record
            for host, record in (dir_bucket or {}).items()
            if isinstance(record, Mapping) and str(host) in BOTH_HOSTS
        }
        meta_by_host = meta if isinstance(meta, Mapping) else {}

        for host in BOTH_HOSTS:
            if host in provided_raw:
                sub_raw = provided_raw[host]
                if from_hosts_mapping:
                    session_id = evidence_session_id(sub_raw)
                    parse_session = session_id or "__missing_host_session__"
                    for reason, detail in self._host_session_freshness_errors(
                        session_id,
                        run_id=run_id,
                        host=host,
                        new_session_id=new_session_id,
                        ledger=ledger,
                        persisted=persisted,
                        dir_id=dir_id,
                    ):
                        add_error(reason, host=host, detail=detail)
                    matched_pending = (
                        isinstance(persisted.get(host), Mapping)
                        and persisted[host].get("status") == HOST_EVIDENCE_STATUS_PENDING
                        and str(persisted[host].get("session_id") or "") == session_id
                    )
                else:
                    session_id = new_session_id
                    parse_session = new_session_id
                    matched_pending = False
                parsed = parse_reload_evidence(
                    sub_raw,
                    directory_id=dir_id,
                    dir_ctx=dict(dir_ctx),
                    new_session_id=parse_session,
                    operation_paths=operation_paths,
                )
                observed = parsed["observed"]
                record_host = str(parsed["record"].get("host") or "")
                if record_host and record_host != host:
                    add_error(
                        "host_evidence_host_key_mismatch",
                        host=host,
                        detail={
                            "expected_host": host,
                            "observed_host": record_host,
                        },
                        observed=observed,
                    )
                for err in parsed["errors"]:
                    add_error(
                        str(err.get("reason") or "host_evidence_invalid"),
                        code=str(err.get("code") or errors.RELOAD_EVIDENCE_MISSING),
                        host=host,
                        detail=err.get("detail"),
                        observed=observed,
                    )
                if not parsed["errors"]:
                    version_ok = (
                        observed == "absent"
                        if expected is None
                        else observed == expected
                    )
                    if not version_ok:
                        add_error(
                            "host_version_mismatch",
                            code=errors.RELOAD_MISMATCH,
                            host=host,
                            detail={"expected": expected},
                            observed=observed,
                        )
                if matched_pending:
                    stored_digest = persisted[host].get("evidence_digest")
                    if (
                        stored_digest
                        and parsed["record"].get("digest") != stored_digest
                    ):
                        add_error(
                            "host_evidence_digest_mismatch",
                            host=host,
                            observed=observed,
                        )
                sources.add(parsed["source"])
                observed_by_host[host] = observed
                host_sessions[host] = session_id
                if session_id:
                    evidence_sessions.append(session_id)
                host_errors = any(item.get("host") == host for item in errors_list)
                if not host_errors:
                    included_hosts.add(host)
                    host_records[host] = parsed["record"]
                    candidates.append(
                        {
                            "directory_id": dir_id,
                            "host": host,
                            "session_id": session_id,
                            "raw": sub_raw,
                            "parsed": parsed,
                            "meta": (
                                meta_by_host.get(host)
                                if isinstance(meta_by_host, Mapping)
                                else None
                            ),
                        }
                    )
                elif parsed["record"]:
                    host_records[host] = parsed["record"]
            else:
                record = persisted.get(host)
                if (
                    isinstance(record, Mapping)
                    and record.get("status") == HOST_EVIDENCE_STATUS_PENDING
                ):
                    parsed, reason, detail = self._validate_pending_host_record(
                        ledger,
                        run_id,
                        dir_id,
                        dir_ctx,
                        host,
                        record,
                        operation_paths,
                        expected,
                    )
                    if reason is not None or parsed is None:
                        invalid_reason = reason or "host_evidence_invalid"
                        invalidations.append((record, invalid_reason))  # type: ignore[arg-type]
                        drift_reason = (
                            "drift" in invalid_reason
                            or "snapshot_invalid" in invalid_reason
                        )
                        add_error(
                            invalid_reason,
                            code=(
                                errors.REJECT_DRIFT
                                if drift_reason
                                else errors.RELOAD_EVIDENCE_MISSING
                            ),
                            host=host,
                            detail=detail,
                        )
                    else:
                        included_hosts.add(host)
                        host_records[host] = parsed["record"]
                        stored_session = str(record.get("session_id") or "")
                        host_sessions[host] = stored_session
                        observed_by_host[host] = parsed["observed"]
                        sources.add(parsed["source"])
                        if stored_session:
                            evidence_sessions.append(stored_session)
                        used_records.append(record)  # type: ignore[arg-type]

        if host_sessions and new_session_id not in host_sessions.values():
            add_error(
                "host_evidence_missing_current_session",
                detail={
                    "new_session_id": new_session_id,
                    "evidence_sessions": sorted(
                        value for value in set(host_sessions.values()) if value
                    ),
                },
            )
        session_values = [value for value in host_sessions.values() if value]
        if len(session_values) != len(set(session_values)):
            add_error(
                "hosts_require_independent_new_sessions",
                detail={"sessions": sorted(session_values)},
            )

        observed_values = {
            value for value in observed_by_host.values() if value is not None
        }
        observed: str | None = None
        if len(observed_values) == 1:
            observed = next(iter(observed_values))
        elif len(observed_values) > 1:
            add_error(
                "host_observed_versions_disagree",
                code=errors.RELOAD_MISMATCH,
                detail={"observed": sorted(str(v) for v in observed_values)},
            )
        if observed is None and fallback_observed is not None:
            observed = fallback_observed
        pending_hosts = [
            host
            for host in BOTH_HOSTS
            if host not in included_hosts
            and not any(item.get("host") == host for item in errors_list)
        ]
        for host in pending_hosts:
            pending_list.append(
                {
                    "directory_id": dir_id,
                    "host": host,
                    "expected": expected,
                    "observed": None,
                    "reason": "host_evidence_pending",
                    "code": errors.RELOAD_EVIDENCE_MISSING,
                    "pending_hosts": pending_hosts,
                }
            )
        source = ""
        if len(sources) == 1:
            source = next(iter(sources))
        elif sources:
            source = "mixed"
        record = {
            "source": source or "none",
            "directory_id": dir_id,
            "hosts": host_records,
            "observed_version": observed,
            "pending_hosts": pending_hosts,
        }
        record["digest"] = object_digest(
            {
                "directory_id": dir_id,
                "hosts": {
                    host: host_records[host].get("digest")
                    for host in sorted(host_records)
                },
                "observed": observed,
                "pending_hosts": pending_hosts,
            }
        )
        return {
            "observed": observed,
            "source": source,
            "record": record,
            "errors": errors_list,
            "pending": pending_list,
            "candidates": candidates,
            "used_records": used_records,
            "invalidations": invalidations,
            "evidence_sessions": evidence_sessions,
        }

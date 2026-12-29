"""New-session evidence and installed anchor verification for UpgradeService."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from meta_flow.host_adapter import (
    bind_installed,
    load_session_from_anchor,
    probe_installed,
    read_install_snapshot,
)
from meta_flow.host_adapter import (
    probe as host_probe,
)

from . import errors
from .digest import object_digest
from .errors import UnsafePathError
from .fsops import path_identity, read_bytes, read_state, safe_join
from .models import Actor, DirectoryPlan, ReloadResult
from .reload_evidence import (
    evidence_identity,
    identity_matches,
    is_single_evidence,
    parse_reload_evidence,
)
from .reload_host_evidence import (
    HOST_EVIDENCE_STATUS_CONSUMED,
    HOST_EVIDENCE_STATUS_PENDING,
    ReloadHostEvidenceMixin,
)


class ReloadMixin(ReloadHostEvidenceMixin):
    @staticmethod
    def _parse_anchor_fields(text: str) -> dict[str, str]:
        fields: dict[str, str] = {}
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or ":" not in stripped:
                continue
            key, value = stripped.split(":", 1)
            key = key.strip()
            if key and " " not in key:
                fields[key] = value.strip().strip("'\"")
        return fields

    def _anchor_check(
        self,
        dir_id: str,
        dir_ctx: dict[str, Any],
        ledger: dict[str, Any],
        kind: str,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        ops = [op for op in ledger["operations"] if op["directory_id"] == dir_id]
        anchor_ops = [op for op in ops if op["path"] == ".meta-flow/install.yaml"]
        # A same-version repair may leave the anchor untouched. Bind it to
        # the plan snapshot even when it was outside the operation list.
        anchor = dir_ctx.get("original_anchor") or {}
        op = anchor_ops[0] if anchor_ops else {}
        if kind == "install":
            expected_version = dir_ctx.get("target_version")
            expected_digest = op.get("target_digest", anchor.get("digest"))
            expected_mode = op.get("target_mode", anchor.get("mode"))
        else:
            expected_version = dir_ctx.get("from_version")
            expected_digest = op.get("original_digest", anchor.get("digest"))
            expected_mode = op.get("original_mode", anchor.get("mode"))
        check: dict[str, Any] = {
            "directory_id": dir_id,
            "path": ".meta-flow/install.yaml",
            "checked": True,
            "ok": False,
            "source": "ledger_anchor",
            "expected_version": expected_version,
            "expected_digest": expected_digest,
            "expected_mode": expected_mode,
        }

        def fail(
            reason: str,
            *,
            observed: str | None = None,
            detail: dict[str, Any] | None = None,
        ) -> tuple[dict[str, Any], dict[str, Any]]:
            check["ok"] = False
            check["reason"] = reason
            check["observed_version"] = observed
            if detail is not None:
                check["detail"] = detail
            mismatch: dict[str, Any] = {
                "directory_id": dir_id,
                "expected": expected_version,
                "observed": observed,
                "reason": reason,
                "anchor": True,
                "code": errors.RELOAD_ANCHOR_MISMATCH,
            }
            if detail is not None:
                mismatch["detail"] = detail
            return check, mismatch

        root = Path(dir_ctx["root"])
        try:
            path = safe_join(root, ".meta-flow/install.yaml")
            state = read_state(path)
        except (UnsafePathError, OSError) as exc:
            return fail("anchor_unsafe_path", detail={"error": str(exc)})
        check["actual_digest"] = state.digest if state.exists else None
        check["actual_mode"] = state.mode if state.exists else None
        if expected_digest is None:
            if expected_version is not None:
                return fail("anchor_baseline_missing")
            if state.exists:
                return fail("anchor_should_be_absent", detail={"actual_exists": True})
            check["ok"] = True
            check["identity_ok"] = True
            return check, None
        if not state.exists or state.is_dir:
            return fail(
                "anchor_missing",
                detail={"exists": state.exists, "is_dir": state.is_dir},
            )
        if state.digest != expected_digest or state.mode != expected_mode:
            try:
                fields = self._parse_anchor_fields(
                    read_bytes(path).decode("utf-8", "replace")
                )
                observed_version = fields.get("version")
            except OSError:
                observed_version = None
            return fail(
                "anchor_digest_mismatch",
                observed=observed_version,
                detail={
                    "expected_digest": expected_digest,
                    "actual_digest": state.digest,
                    "expected_mode": expected_mode,
                    "actual_mode": state.mode,
                },
            )
        try:
            fields = self._parse_anchor_fields(read_bytes(path).decode("utf-8"))
        except (OSError, UnicodeDecodeError) as exc:
            return fail("anchor_unreadable", detail={"error": str(exc)})
        observed_version = fields.get("version")
        expected_fields = {
            "version": expected_version,
            "role": dir_ctx.get("role"),
            "host": dir_ctx.get("host"),
            "project_id": dir_ctx.get("project_id"),
            "project_kind": dir_ctx.get("project_kind"),
        }
        if (kind == "install" and fields.get("host") == "both"
                and dir_ctx.get("host") in {"codex", "claude-code"}):
            # The ledger digest above still authenticates the shared registration.
            expected_fields["host"] = "both"
        mismatched = {
            key: {"expected": value, "actual": fields.get(key)}
            for key, value in expected_fields.items()
            if value is not None and fields.get(key) != value
        }
        check["observed_version"] = observed_version
        check["identity_ok"] = not mismatched
        if mismatched:
            return fail(
                "anchor_identity_mismatch",
                observed=observed_version,
                detail={"fields": mismatched},
            )
        check["ok"] = True
        return check, None

    def _record_reload_attempt(
        self,
        run_id: str,
        ledger: dict[str, Any],
        *,
        new_session_id: str,
        actor: Actor | None,
        kind: str,
        evidence_source: str,
        expected: dict[str, str | None],
        observed: dict[str, str | None],
        mismatches: list[dict[str, Any]],
        anchor_checks: list[dict[str, Any]],
        verified: bool,
        evidence_digest: str | None = None,
        event: str | None = None,
        write: bool = True,
        store_checks: list[dict[str, Any]] | None = None,
        evidence_records: dict[str, Any] | None = None,
        write_manifest_checks: list[dict[str, Any]] | None = None,
        evidence_sessions: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        record = {
            "session_id": new_session_id,
            "at": datetime.now(UTC).isoformat(),
            "kind": kind,
            "verified": verified,
            "evidence_source": evidence_source,
            "evidence_digest": evidence_digest,
            "actor": actor.to_dict() if actor is not None else None,
            "expected": expected,
            "observed": observed,
            "mismatches": mismatches,
            "anchor_checks": anchor_checks,
            "store_checks": list(store_checks or []),
            "write_manifest_checks": list(write_manifest_checks or []),
            "evidence_records": dict(evidence_records or {}),
            "evidence_sessions": [
                sid
                for sid in dict.fromkeys(
                    [new_session_id, *(evidence_sessions or [])]
                )
                if sid
            ],
        }
        ledger["reload"] = record
        if not verified:
            ledger["authority_granted"] = False
            ledger["status"] = {
                "reload_verified": "installed_pending_reload",
                "reverted_reload_verified": "reverted_pending_reload",
            }.get(ledger["status"], ledger["status"])
        attempt_sessions = ledger.setdefault("reload_attempt_sessions", [])
        for sid in dict.fromkeys([new_session_id, *(evidence_sessions or [])]):
            if sid and sid not in attempt_sessions:
                attempt_sessions.append(sid)
        event_name = event or ("reload_verified" if verified else "reload_mismatch")
        self._append_event(
            ledger,
            event_name,
            session_id=new_session_id,
            kind=kind,
            evidence_source=evidence_source,
            evidence_digest=evidence_digest,
        )
        if write:
            self.state.write_ledger(run_id, ledger)
        return record

    @staticmethod
    def _reload_operation_paths(ledger: Mapping[str, Any], dir_id: str) -> set[str]:
        return {
            str(op.get("path"))
            for op in ledger.get("operations", [])
            if op.get("directory_id") == dir_id and op.get("path")
        }

    def _reload_store_checks(
        self,
        dirs: Mapping[str, Mapping[str, Any]],
        actor: Actor,
        new_session_id: str,
        *,
        require_store: bool = False,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        adapter = self.store_adapter
        reader = getattr(adapter, "snapshot", None) if adapter is not None else None
        projects = sorted(
            {
                str(ctx.get("project_id") or "")
                for ctx in dirs.values()
                if ctx.get("project_kind") != "shared" and ctx.get("project_id")
            }
        )
        if not callable(reader):
            if not require_store:
                return [], []
            reason = (
                "store_adapter_missing"
                if adapter is None
                else "store_snapshot_unavailable"
            )
            checks = [
                {"project_id": project_id, "ok": False, "reason": reason}
                for project_id in projects
            ]
            mismatches = [
                {
                    "directory_id": None,
                    "project_id": project_id,
                    "code": errors.RELOAD_EVIDENCE_MISSING,
                    "reason": reason,
                }
                for project_id in projects
            ]
            if not projects:
                # No project directory to read means no public state evidence.
                checks = [{"project_id": None, "ok": False, "reason": reason}]
                mismatches = [
                    {
                        "directory_id": None,
                        "project_id": None,
                        "code": errors.RELOAD_EVIDENCE_MISSING,
                        "reason": reason,
                    }
                ]
            return checks, mismatches
        checks: list[dict[str, Any]] = []
        mismatches: list[dict[str, Any]] = []
        for project_id in projects:
            try:
                result = reader(project_id, actor=actor.role, session=new_session_id)
            except Exception as exc:  # noqa: BLE001 - store read failure is fail-closed
                mismatches.append(
                    {
                        "directory_id": None,
                        "project_id": project_id,
                        "code": errors.RELOAD_EVIDENCE_MISSING,
                        "reason": f"store_read_failed: {exc}",
                    }
                )
                checks.append(
                    {"project_id": project_id, "ok": False, "reason": str(exc)}
                )
                continue
            if not isinstance(result, Mapping) or not all(
                result.get(key) is not None for key in ("schema", "generation", "seq")
            ):
                mismatches.append(
                    {
                        "directory_id": None,
                        "project_id": project_id,
                        "code": errors.RELOAD_EVIDENCE_MISSING,
                        "reason": "store_snapshot_invalid",
                    }
                )
                checks.append(
                    {
                        "project_id": project_id,
                        "ok": False,
                        "reason": "snapshot result missing schema/generation/seq",
                    }
                )
                continue
            payload = {
                "schema": result.get("schema"),
                "generation": result.get("generation"),
                "seq": result.get("seq"),
            }
            checks.append(
                {
                    "project_id": project_id,
                    "ok": True,
                    "schema": payload["schema"],
                    "generation": payload["generation"],
                    "seq": payload["seq"],
                    "digest": object_digest(payload),
                }
            )
        return checks, mismatches

    @staticmethod
    def _match_evidence_dir(
        raw: Any,
        dir_items: list[tuple[str, Mapping[str, Any]]],
    ) -> tuple[str | None, str | None]:
        identity = evidence_identity(raw)
        if identity is not None:
            matches = [dir_id for dir_id, ctx in dir_items if identity_matches(identity, ctx)]
            if len(matches) == 1:
                return matches[0], None
            if len(matches) > 1:
                return None, "evidence_ambiguous_for_directories"
        if len(dir_items) == 1:
            return dir_items[0][0], None
        return None, "evidence_missing_directory_binding"

    def _write_manifest_checks(
        self,
        dirs: Mapping[str, Mapping[str, Any]],
        ledger: Mapping[str, Any],
        kind: str,
        *,
        unsafe_roots: set[str],
        collect_only: bool = False,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        prefix = "target" if kind == "install" else "original"
        checks: list[dict[str, Any]] = []
        mismatches: list[dict[str, Any]] = []
        for op in ledger["operations"]:
            dir_id = op["directory_id"]
            if dir_id in unsafe_roots or dir_id not in dirs:
                continue
            path = op["path"]
            expected_digest = op[f"{prefix}_digest"]
            expected_mode = op[f"{prefix}_mode"]
            actual: dict[str, Any]
            ok = False
            try:
                state = read_state(safe_join(dirs[dir_id]["root"], path))
                ok = (state.exists, state.digest, state.mode) == (
                    expected_digest is not None,
                    expected_digest,
                    expected_mode,
                )
                actual = {
                    "exists": state.exists,
                    "digest": state.digest,
                    "mode": state.mode,
                }
            except (UnsafePathError, OSError) as exc:
                actual = {"error": str(exc)}
            checks.append(
                {
                    "directory_id": dir_id,
                    "path": path,
                    "expected_digest": expected_digest,
                    "expected_mode": expected_mode,
                    "ok": ok,
                    **actual,
                }
            )
            if not ok and not collect_only:
                mismatches.append(
                    {
                        "directory_id": dir_id,
                        "path": path,
                        "code": errors.REJECT_DRIFT,
                    }
                )
        return checks, mismatches

    def _deny_reload(
        self,
        run_id: str,
        new_session_id: str,
        message: str,
        next_action: str = "open_new_session_and_reload",
    ) -> ReloadResult:
        return ReloadResult(
            status="denied",
            run_id=run_id,
            new_session_id=new_session_id,
            message=message,
            next_action=next_action,
        )

    def verify_reload(
        self,
        run_id: str,
        new_session_id: str,
        effective_versions: Mapping[str, Any] | Callable[[str], Any] | None = None,
        *,
        actor: Actor | None = None,
        reload_evidence: Any | None = None,
        require_store: bool = False,
        host_evidence_meta: Mapping[str, Any] | None = None,
    ) -> ReloadResult:
        ledger = self.state.read_ledger(run_id)
        status = ledger.get("status")

        def denied(message: str, next_action: str = "open_new_session_and_reload") -> ReloadResult:
            return ReloadResult(
                status="denied",
                run_id=run_id,
                new_session_id=new_session_id,
                message=message,
                next_action=next_action,
            )

        used_sessions = {
            value
            for value in (
                ledger.get("apply_session_id"),
                ledger.get("resume_session_id"),
                *ledger.get("recovery_sessions", []),
                *ledger.get("reload_attempt_sessions", []),
                *ledger.get("verified_reload_sessions", []),
            )
            if value
        }
        if not isinstance(new_session_id, str) or not new_session_id.strip():
            return denied("reload verification requires a non-empty session id")
        if new_session_id in used_sessions:
            return denied(
                "reload verification requires a new session distinct from apply, "
                "recovery and previous reload attempts"
            )
        if actor is None:
            return denied(
                "reload verification requires an authenticated actor bound to a project and role",
                "bind_actor_and_retry",
            )
        if actor.session_id != new_session_id:
            return denied("the authenticated session must match the reload session")
        bound = ledger["actor"]
        if not actor.role or any(
            getattr(actor, field) != bound.get(field)
            for field in ("role", "project_kind", "project_id")
        ):
            return denied("reload requires the project's original upgrade role")
        dirs = ledger.get("directories", {})
        id_error = self._validate_ledger_ids(dirs)
        if id_error:
            return denied(id_error, "repair_ledger_identifiers")
        for dir_id, dir_ctx in sorted(dirs.items()):
            fake_dp = DirectoryPlan(
                directory_id=dir_id,
                root=dir_ctx["root"],
                role=dir_ctx.get("role", "worker"),
                host=dir_ctx.get("host", "both"),
                project_id=dir_ctx.get("project_id", ""),
                project_kind=dir_ctx.get("project_kind", "meta-flow"),
                from_version=dir_ctx.get("from_version"),
                target_version=dir_ctx.get("target_version", ""),
            )
            code = self._actor_allowed_for_directory(fake_dp, actor)
            if code:
                return denied(
                    f"actor may not verify reload for directory {dir_id}: {code}",
                    "delegate_to_authorized_owner",
                )
        # Every new session needs fresh evidence, including after a previous
        # successful verification. Partial runs must remain partial on retry.
        status = {
            "reload_verified": "installed_pending_reload",
            "reverted_reload_verified": "reverted_pending_reload",
            "partial_reload_verified": "partial",
            "reverted_partial_verified": "reverted_partial",
        }.get(status, status)
        if status in ("installed_pending_reload", "partial"):
            kind = "install"
        elif status in ("reverted_pending_reload", "reverted_partial"):
            kind = "revert"
        else:
            return ReloadResult(
                status="blocked",
                run_id=run_id,
                new_session_id=new_session_id,
                message=f"run status {status!r} is not ready for reload verification",
                next_action="resume_or_fix_run",
            )

        expected: dict[str, str | None] = {}
        for dir_id, dir_ctx in sorted(dirs.items()):
            if dir_ctx.get("project_kind") == "shared":
                continue
            if kind == "install":
                expected[dir_id] = dir_ctx.get("target_version")
            else:
                expected[dir_id] = dir_ctx.get("from_version")

        if not expected:
            return denied("no project directory to verify")

        def same_version(expected_value: str | None, observed: str | None) -> bool:
            if expected_value is None:
                return observed == "absent"
            return observed == expected_value

        if effective_versions is not None and reload_evidence is not None:
            return denied(
                "provide either effective_versions or reload_evidence, not both",
                "choose_one_evidence_argument",
            )
        evidence_input = (
            reload_evidence if reload_evidence is not None else effective_versions
        )
        if evidence_input is None:
            self._record_reload_attempt(
                run_id,
                ledger,
                new_session_id=new_session_id,
                actor=actor,
                kind=kind,
                evidence_source="none",
                expected=expected,
                observed={},
                mismatches=[],
                anchor_checks=[],
                verified=False,
                event="reload_evidence_missing",
            )
            return ReloadResult(
                status="blocked",
                run_id=run_id,
                new_session_id=new_session_id,
                effective_versions={},
                mismatches=[],
                authority_granted=False,
                block_cleared=False,
                message=(
                    "HostAdapter bind/probe or new-session actual-load evidence is "
                    "required; reading the anchor written by apply or caller-declared "
                    "versions cannot by itself clear the block"
                ),
                next_action="collect_effective_version_evidence_in_new_session",
                evidence_source="none",
            )
        dir_items = sorted((dir_id, dirs[dir_id]) for dir_id in expected)
        is_callable = callable(evidence_input)
        keyed_mapping: Mapping[str, Any] | None = None
        sequence_items: list[Any] | None = None
        single_item = False
        if not is_callable:
            if isinstance(evidence_input, Mapping):
                if is_single_evidence(evidence_input):
                    single_item = True
                else:
                    keyed_mapping = evidence_input
            elif isinstance(evidence_input, Sequence) and not isinstance(
                evidence_input, (str, bytes)
            ):
                sequence_items = list(evidence_input)
            elif is_single_evidence(evidence_input):
                single_item = True
            else:
                return ReloadResult(
                    status="blocked",
                    run_id=run_id,
                    new_session_id=new_session_id,
                    message=(
                        "unsupported reload evidence type: "
                        f"{type(evidence_input).__name__}; expected HostAdapter "
                        "BindResult/ProbeResult pair or new-session actual-load evidence"
                    ),
                    next_action="provide_host_bind_or_actual_load_evidence",
                    evidence_source="invalid",
                )

        assigned: dict[str, Any] = {}
        callable_errors: dict[str, str] = {}
        global_error: str | None = None
        if is_callable:
            for dir_id, _ctx in dir_items:
                try:
                    assigned[dir_id] = evidence_input(dir_id)
                except Exception as exc:  # noqa: BLE001 - fail-closed evidence
                    callable_errors[dir_id] = str(exc)
        elif keyed_mapping is not None:
            for dir_id, ctx in dir_items:
                if dir_id in keyed_mapping:
                    assigned[dir_id] = keyed_mapping[dir_id]
                elif ctx["root"] in keyed_mapping:
                    assigned[dir_id] = keyed_mapping[ctx["root"]]
        elif single_item:
            matched, error = self._match_evidence_dir(evidence_input, dir_items)
            if matched is None:
                global_error = error or "evidence_missing_directory_binding"
            else:
                assigned[matched] = evidence_input
        elif sequence_items is not None:
            for item in sequence_items:
                matched, error = self._match_evidence_dir(item, dir_items)
                if matched is None:
                    global_error = error or "evidence_item_unmatched"
                    break
                if matched in assigned:
                    global_error = "evidence_duplicate_for_directory"
                    break
                assigned[matched] = item

        observed_versions: dict[str, str | None] = {}
        mismatches: list[dict[str, Any]] = []
        pending_entries: list[dict[str, Any]] = []
        host_candidates: list[dict[str, Any]] = []
        used_host_records: list[dict[str, Any]] = []
        host_invalidations: list[tuple[dict[str, Any], str]] = []
        evidence_sessions_used: list[str] = []
        sources: set[str] = set()
        evidence_records: dict[str, Any] = {}
        for dir_id, dir_ctx in dir_items:
            if dir_id in callable_errors:
                observed_versions[dir_id] = None
                sources.add("invalid")
                mismatches.append(
                    {
                        "directory_id": dir_id,
                        "expected": expected[dir_id],
                        "observed": None,
                        "reason": f"evidence_error: {callable_errors[dir_id]}",
                        "code": errors.RELOAD_EVIDENCE_MISSING,
                    }
                )
                continue
            if global_error is not None:
                observed_versions[dir_id] = None
                sources.add("invalid")
                mismatches.append(
                    {
                        "directory_id": dir_id,
                        "expected": expected[dir_id],
                        "observed": None,
                        "reason": global_error,
                        "code": errors.RELOAD_EVIDENCE_MISSING,
                    }
                )
                continue
            if dir_id not in assigned:
                observed_versions[dir_id] = None
                mismatches.append(
                    {
                        "directory_id": dir_id,
                        "expected": expected[dir_id],
                        "observed": None,
                        "reason": "missing_evidence_for_directory",
                        "code": errors.RELOAD_EVIDENCE_MISSING,
                    }
                )
                continue
            raw_evidence = assigned[dir_id]
            configured_host = str(dir_ctx.get("host") or "both")
            if configured_host == "both":
                dir_meta = (
                    host_evidence_meta.get(dir_id)
                    if isinstance(host_evidence_meta, Mapping)
                    else None
                )
                outcome = self._resolve_both_dir_evidence(
                    raw_evidence,
                    run_id=run_id,
                    dir_id=dir_id,
                    dir_ctx=dir_ctx,
                    new_session_id=new_session_id,
                    operation_paths=self._reload_operation_paths(ledger, dir_id),
                    expected=expected[dir_id],
                    ledger=ledger,
                    meta=dir_meta,
                )
                observed_versions[dir_id] = outcome["observed"]
                if outcome["source"]:
                    sources.add(outcome["source"])
                evidence_records[dir_id] = outcome["record"]
                evidence_sessions_used.extend(outcome["evidence_sessions"])
                host_candidates.extend(outcome["candidates"])
                used_host_records.extend(outcome["used_records"])
                host_invalidations.extend(outcome["invalidations"])
                mismatches.extend(outcome["errors"])
                pending_entries.extend(outcome["pending"])
                continue
            if isinstance(raw_evidence, Mapping) and "hosts" in raw_evidence:
                observed_versions[dir_id] = None
                sources.add("invalid")
                mismatches.append(
                    {
                        "directory_id": dir_id,
                        "expected": expected[dir_id],
                        "observed": None,
                        "reason": "multi_host_evidence_for_single_host_directory",
                        "code": errors.RELOAD_EVIDENCE_MISSING,
                    }
                )
                continue
            parsed = parse_reload_evidence(
                raw_evidence,
                directory_id=dir_id,
                dir_ctx=dir_ctx,
                new_session_id=new_session_id,
                operation_paths=self._reload_operation_paths(ledger, dir_id),
            )
            observed = parsed["observed"]
            observed_versions[dir_id] = observed
            sources.add(parsed["source"])
            evidence_records[dir_id] = parsed["record"]
            if parsed["errors"]:
                for err in parsed["errors"]:
                    item = {
                        "directory_id": dir_id,
                        "expected": expected[dir_id],
                        "observed": observed,
                        "reason": err["reason"],
                        "code": err["code"],
                    }
                    if err.get("detail"):
                        item["detail"] = err["detail"]
                    mismatches.append(item)
                continue
            if not same_version(expected[dir_id], observed):
                mismatches.append(
                    {
                        "directory_id": dir_id,
                        "expected": expected[dir_id],
                        "observed": observed,
                        "reason": "version_mismatch",
                        "code": errors.RELOAD_MISMATCH,
                        "detail": evidence_records[dir_id].get("digest"),
                    }
                )
        if not sources:
            evidence_source = "missing" if evidence_input is not None else "none"
        elif len(sources) == 1:
            evidence_source = next(iter(sources))
        else:
            evidence_source = "mixed"

        anchor_checks: list[dict[str, Any]] = []
        if drift := self._binding_drift(ledger):
            mismatches.append({"code": errors.REJECT_BINDING_REBOUND, "reason": drift})
        unsafe_roots = set()
        for dir_id, ctx in dirs.items():
            if path_identity(ctx["root"]) != ctx.get("root_identity"):
                mismatches.append({"directory_id": dir_id, "code": errors.ROOT_DRIFT})
                unsafe_roots.add(dir_id)
            if kind == "install" and not ctx.get("complete_scope", False):
                mismatches.append({"directory_id": dir_id, "code": errors.PARTIAL})
        for dir_id in sorted(expected.keys() - unsafe_roots):
            check, anchor_mismatch = self._anchor_check(dir_id, dirs[dir_id], ledger, kind)
            anchor_checks.append(check)
            if anchor_mismatch is not None:
                mismatches.append(anchor_mismatch)

        # A valid anchor alone cannot vouch for the other installed files.
        # Partial runs already keep the block, including preserved user edits.
        pending_statuses = ("installed_pending_reload", "reverted_pending_reload")
        write_manifest_checks, write_manifest_mismatches = self._write_manifest_checks(
            dirs,
            ledger,
            kind,
            unsafe_roots=unsafe_roots,
            collect_only=status not in pending_statuses,
        )
        mismatches.extend(write_manifest_mismatches)

        store_checks, store_mismatches = self._reload_store_checks(
            dirs,
            actor,
            new_session_id,
            require_store=require_store,
        )
        mismatches.extend(store_mismatches)

        for record, reason in host_invalidations:
            self._invalidate_host_record(ledger, record, reason)
        integrity_bad_dirs = {
            str(check.get("directory_id"))
            for check in write_manifest_checks
            if not check.get("ok") and check.get("directory_id")
        }
        for check in anchor_checks:
            if not check.get("ok") and check.get("directory_id"):
                integrity_bad_dirs.add(str(check.get("directory_id")))
        for mismatch in mismatches:
            if mismatch.get("code") in (
                errors.ROOT_DRIFT,
                errors.PARTIAL,
                errors.RELOAD_ANCHOR_MISMATCH,
            ) and mismatch.get("directory_id"):
                integrity_bad_dirs.add(str(mismatch.get("directory_id")))
        for dir_id in sorted(integrity_bad_dirs):
            self._invalidate_pending_hosts_for_dir(
                ledger, run_id, dir_id, "directory_integrity_drift"
            )

        digest_mismatches = mismatches or pending_entries
        evidence_digest = object_digest(
            {
                "run_id": run_id,
                "session_id": new_session_id,
                "actor": actor.to_dict(),
                "mismatches": digest_mismatches,
                "expected": expected,
                "observed": observed_versions,
                "anchor_checks": anchor_checks,
                "write_manifest_checks": write_manifest_checks,
                "store_checks": store_checks,
                "evidence_records": evidence_records,
                "evidence_source": evidence_source,
            }
        )
        if mismatches:
            blocked_mismatches = (
                [*mismatches, *pending_entries] if pending_entries else mismatches
            )
            self._record_reload_attempt(
                run_id,
                ledger,
                new_session_id=new_session_id,
                actor=actor,
                kind=kind,
                evidence_source=evidence_source,
                expected=expected,
                observed=observed_versions,
                mismatches=blocked_mismatches,
                anchor_checks=anchor_checks,
                verified=False,
                evidence_digest=evidence_digest,
                store_checks=store_checks,
                evidence_records=evidence_records,
                write_manifest_checks=write_manifest_checks,
                evidence_sessions=evidence_sessions_used,
            )
            return ReloadResult(
                status="blocked",
                run_id=run_id,
                new_session_id=new_session_id,
                effective_versions=observed_versions,
                mismatches=blocked_mismatches,
                authority_granted=False,
                block_cleared=False,
                message=(
                    "effective loaded version or anchor evidence does not match the run "
                    "target; block kept"
                ),
                next_action="collect_effective_version_evidence_in_new_session",
                evidence_source=evidence_source,
                evidence_digest=evidence_digest,
                anchor_checks=anchor_checks,
                store_checks=store_checks,
                write_manifest_checks=write_manifest_checks,
            )
        if pending_entries:
            for candidate in host_candidates:
                self._store_host_record(
                    ledger,
                    run_id=run_id,
                    dir_id=candidate["directory_id"],
                    host=candidate["host"],
                    session_id=candidate["session_id"],
                    raw=candidate["raw"],
                    parsed=candidate["parsed"],
                    meta=candidate["meta"],
                    status=HOST_EVIDENCE_STATUS_PENDING,
                )
            self._record_reload_attempt(
                run_id,
                ledger,
                new_session_id=new_session_id,
                actor=actor,
                kind=kind,
                evidence_source=evidence_source,
                expected=expected,
                observed=observed_versions,
                mismatches=pending_entries,
                anchor_checks=anchor_checks,
                verified=False,
                evidence_digest=evidence_digest,
                store_checks=store_checks,
                evidence_records=evidence_records,
                write_manifest_checks=write_manifest_checks,
                event="reload_host_evidence_pending",
                evidence_sessions=evidence_sessions_used,
            )
            return ReloadResult(
                status="pending_host_evidence",
                run_id=run_id,
                new_session_id=new_session_id,
                effective_versions=observed_versions,
                mismatches=pending_entries,
                authority_granted=False,
                block_cleared=False,
                message=(
                    "host evidence collected and persisted; waiting for the "
                    "remaining configured hosts in independent new sessions"
                ),
                next_action="verify_remaining_hosts_in_independent_new_sessions",
                evidence_source=evidence_source,
                evidence_digest=evidence_digest,
                anchor_checks=anchor_checks,
                store_checks=store_checks,
                write_manifest_checks=write_manifest_checks,
            )

        consumed_at = self._now_iso()
        for candidate in host_candidates:
            self._store_host_record(
                ledger,
                run_id=run_id,
                dir_id=candidate["directory_id"],
                host=candidate["host"],
                session_id=candidate["session_id"],
                raw=candidate["raw"],
                parsed=candidate["parsed"],
                meta=candidate["meta"],
                status=HOST_EVIDENCE_STATUS_CONSUMED,
                consumed_by_session=new_session_id,
            )
        for record in used_host_records:
            if record.get("status") == HOST_EVIDENCE_STATUS_PENDING:
                record["status"] = HOST_EVIDENCE_STATUS_CONSUMED
                record["consumed_at"] = consumed_at
                record["consumed_by_session"] = new_session_id
        self._record_reload_attempt(
            run_id,
            ledger,
            new_session_id=new_session_id,
            actor=actor,
            kind=kind,
            evidence_source=evidence_source,
            expected=expected,
            observed=observed_versions,
            mismatches=[],
            anchor_checks=anchor_checks,
            verified=True,
            evidence_digest=evidence_digest,
            write=False,
            store_checks=store_checks,
            evidence_records=evidence_records,
            write_manifest_checks=write_manifest_checks,
            evidence_sessions=evidence_sessions_used,
        )
        ledger.setdefault("verified_reload_sessions", [])
        for sid in dict.fromkeys([new_session_id, *evidence_sessions_used]):
            if sid and sid not in ledger["verified_reload_sessions"]:
                ledger["verified_reload_sessions"].append(sid)

        if kind == "install":
            if status == "partial":
                ledger["status"] = "partial_reload_verified"
                result_status = "partial_not_authorized"
                authority = False
                block_cleared = False
                message = "partial install verified but cannot grant authority"
                next_action = "repair_or_revert_rejected_directories"
            else:
                ledger["status"] = "reload_verified"
                ledger["authority_granted"] = True
                result_status = "verified"
                authority = True
                block_cleared = True
                message = "effective version verified in new session; authority granted"
                next_action = "none"
        else:
            if status == "reverted_partial":
                ledger["status"] = "reverted_partial_verified"
                result_status = "partial_reverted"
                authority = False
                block_cleared = False
                message = "partial revert verified; preserved changes need owner merge"
                next_action = "owner_merge_preserved_changes"
            else:
                ledger["status"] = "reverted_reload_verified"
                result_status = "verified"
                authority = False
                block_cleared = True
                message = "reverted effective version verified in new session"
                next_action = "none"
        ledger["reload"]["result_status"] = result_status
        ledger["authority_granted"] = authority
        ledger["reload"]["authority_granted"] = authority
        ledger["reload"]["block_cleared"] = block_cleared
        self.state.write_ledger(run_id, ledger)
        return ReloadResult(
            status=result_status,
            run_id=run_id,
            new_session_id=new_session_id,
            effective_versions=observed_versions,
            mismatches=[],
            authority_granted=authority,
            block_cleared=block_cleared,
            message=message,
            next_action=next_action,
            evidence_source=evidence_source,
            evidence_digest=evidence_digest,
            anchor_checks=anchor_checks,
            store_checks=store_checks,
            write_manifest_checks=write_manifest_checks,
        )

    @staticmethod
    def _disk_session_for(
        session_anchors: Any,
        *,
        dir_id: str,
        host: str,
        root: str,
        new_session_id: str,
        role: str,
        project_id: str,
    ) -> Any:
        if isinstance(session_anchors, Mapping):
            for key in ((dir_id, host), dir_id, host):
                value = session_anchors.get(key)
                if not isinstance(value, Mapping):
                    continue
                nested = value.get(host)
                if isinstance(nested, Mapping) and ("id" in nested or "anchor" in nested):
                    return dict(nested)
                if "id" in value or "anchor" in value:
                    return dict(value)
        return load_session_from_anchor(
            root,
            new_session_id,
            role=role,
            host=host,
            project_id=project_id or None,
        )

    def verify_reload_from_disk(
        self,
        run_id: str,
        new_session_id: str,
        *,
        actor: Actor | None = None,
        session_anchors: Mapping[str, Any] | None = None,
        probe_fixture_for: Callable[[str, str, Any, Any], Mapping[str, Any] | None] | None = None,
        expected_rule_version: str | None = None,
        host: str | None = None,
    ) -> ReloadResult:
        """Verify reload from installed disk bytes -> Bind/Probe -> StateStore.

        Every directory's files are read back from disk (never from expected
        render values); Bind and Probe run on that read-back content; the
        existing ``verify_reload`` checks the WriteManifest digests/modes,
        anchors, session freshness and StateStore public read before granting
        authority.  A missing/unusable StateStore or incomplete snapshot
        result blocks with ``RELOAD_EVIDENCE_MISSING``.  Callers must supply
        explicit Probe declarations/behavior through ``probe_fixture_for`` or
        Probe fails closed.  Directories configured for ``host='both'`` require
        an explicit ``host`` and one independent new session per host; a
        single session never proves both hosts.
        """

        ledger = self.state.read_ledger(run_id)
        dirs = ledger.get("directories", {})
        if not isinstance(dirs, Mapping) or not dirs:
            return ReloadResult(
                status="blocked",
                run_id=run_id,
                new_session_id=new_session_id,
                message="run ledger has no directories to verify from disk",
                next_action="resume_or_fix_run",
            )
        status = ledger.get("status")
        mapped_status = {
            "reload_verified": "installed_pending_reload",
            "reverted_reload_verified": "reverted_pending_reload",
            "partial_reload_verified": "partial",
            "reverted_partial_verified": "reverted_partial",
        }.get(status, status)
        if mapped_status in ("installed_pending_reload", "partial"):
            kind = "install"
        elif mapped_status in ("reverted_pending_reload", "reverted_partial"):
            return ReloadResult(
                status="blocked",
                run_id=run_id,
                new_session_id=new_session_id,
                message=(
                    "disk HostAdapter bind/probe verifies current-rule install evidence; "
                    "revert runs need revert evidence via verify_reload"
                ),
                next_action="collect_revert_evidence_in_new_session",
            )
        else:
            return ReloadResult(
                status="blocked",
                run_id=run_id,
                new_session_id=new_session_id,
                message=f"run status {status!r} is not ready for disk reload verification",
                next_action="resume_or_fix_run",
            )

        evidence_map: dict[str, Any] = {}
        host_meta: dict[str, dict[str, Any]] = {}
        host_checks: list[dict[str, Any]] = []
        for dir_id, dir_ctx in sorted(dirs.items()):
            if dir_ctx.get("project_kind") == "shared":
                continue
            root = str(dir_ctx.get("root") or "")
            role = str(dir_ctx.get("role") or "")
            configured_host = str(dir_ctx.get("host") or "claude-code")
            if configured_host == "both":
                if host is None:
                    return ReloadResult(
                        status="blocked",
                        run_id=run_id,
                        new_session_id=new_session_id,
                        mismatches=[
                            {
                                "directory_id": dir_id,
                                "code": errors.RELOAD_EVIDENCE_MISSING,
                                "reason": "host_both_requires_explicit_host_per_new_session",
                            }
                        ],
                        authority_granted=False,
                        block_cleared=False,
                        message=(
                            f"directory {dir_id} is configured for host='both'; "
                            "pass host='claude-code' or host='codex' with one "
                            "independent new session per host (one session cannot prove both hosts)"
                        ),
                        next_action="provide_host_session_evidence",
                    )
                if host in {"claude-code", "codex"}:
                    hosts = [host]
                else:
                    return ReloadResult(
                        status="blocked",
                        run_id=run_id,
                        new_session_id=new_session_id,
                        message=f"requested host {host!r} is not claude-code or codex",
                        next_action="provide_host_session_evidence",
                    )
            elif host is None:
                hosts = [configured_host]
            elif host == configured_host:
                hosts = [configured_host]
            else:
                return ReloadResult(
                    status="blocked",
                    run_id=run_id,
                    new_session_id=new_session_id,
                    message=(
                        f"directory {dir_id} is configured for host {configured_host!r}, "
                        f"not {host!r}"
                    ),
                    next_action="provide_matching_host_session_evidence",
                )
            per_host: dict[str, dict[str, Any]] = {}
            current_check: dict[str, Any] | None = None
            for current_host in hosts:
                snapshot = read_install_snapshot(
                    root,
                    role=role,
                    host=current_host,
                    project_id=dir_ctx.get("project_id"),
                    project_kind=dir_ctx.get("project_kind"),
                    check_peer=configured_host == "both",
                )
                session = self._disk_session_for(
                    session_anchors,
                    dir_id=dir_id,
                    host=current_host,
                    root=root,
                    new_session_id=new_session_id,
                    role=role,
                    project_id=str(dir_ctx.get("project_id") or ""),
                )
                binding = bind_installed(
                    root,
                    role=role,
                    host=current_host,
                    session=session,
                    check_peer=configured_host == "both",
                    expected_rule_version=expected_rule_version,
                )
                fixture = None
                if probe_fixture_for is not None:
                    fixture = probe_fixture_for(dir_id, current_host, binding, snapshot)
                if fixture is not None:
                    probe_result = host_probe(binding, fixture)
                else:
                    probe_result = probe_installed(
                        root,
                        role=role,
                        host=current_host,
                        binding=binding,
                        project_kind=dir_ctx.get("project_kind"),
                        project_id=dir_ctx.get("project_id"),
                        expected_rule_version=expected_rule_version,
                    )
                per_host[current_host] = {
                    "bind": binding,
                    "probe": probe_result,
                    "snapshot": snapshot,
                }
                current_check = {
                    "directory_id": dir_id,
                    "host": current_host,
                    "session_id": new_session_id,
                    "source": "disk",
                    "bind_ok": bool(getattr(binding, "ok", False)),
                    "bind_status": getattr(binding, "status", ""),
                    "bind_deny": (
                        getattr(binding.deny, "reason", None)
                        if getattr(binding, "deny", None) is not None
                        else None
                    ),
                    "probe_ok": bool(getattr(probe_result, "ok", False)),
                    "probe_status": getattr(probe_result, "status", ""),
                    "probe_evidence_level": getattr(probe_result, "evidence_level", ""),
                    "probe_real_host_verified": bool(
                        getattr(probe_result, "real_host_verified", False)
                    ),
                    "actual_load_basis": (
                        dict(getattr(binding, "actual_load", {}) or {}).get("basis")
                    ),
                    "files_read": sorted(snapshot.files),
                    "selection_chain": dict(snapshot.selection_chain),
                    "snapshot_findings": [dict(item) for item in snapshot.findings],
                }
                host_checks.append(current_check)
            if not per_host or current_check is None:
                continue
            if len(hosts) != 1 or len(per_host) != 1:
                # Never merge multiple hosts into one session's evidence and
                # never pick only the first passing host.
                return ReloadResult(
                    status="blocked",
                    run_id=run_id,
                    new_session_id=new_session_id,
                    mismatches=[
                        {
                            "directory_id": dir_id,
                            "code": errors.RELOAD_EVIDENCE_MISSING,
                            "reason": "multiple_hosts_require_independent_new_sessions",
                        }
                    ],
                    authority_granted=False,
                    block_cleared=False,
                    message=(
                        "each host requires its own new session; a single session "
                        "cannot prove both hosts"
                    ),
                    next_action="provide_host_session_evidence",
                )
            chosen_host = hosts[0]
            chosen = per_host[chosen_host]
            if configured_host == "both":
                evidence_map[dir_id] = {
                    "hosts": {
                        chosen_host: {
                            "bind": chosen["bind"],
                            "probe": chosen["probe"],
                        }
                    }
                }
                host_meta.setdefault(dir_id, {})[chosen_host] = {
                    "snapshot_fingerprint": self._snapshot_fingerprint(
                        chosen["snapshot"]
                    ),
                    "host_check": current_check,
                    "disk_verified": True,
                }
            else:
                evidence_map[dir_id] = {
                    "bind": chosen["bind"],
                    "probe": chosen["probe"],
                }

        result = self.verify_reload(
            run_id,
            new_session_id,
            evidence_map,
            actor=actor,
            require_store=True,
            host_evidence_meta=host_meta if host_meta else None,
        )
        checks_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for check in host_checks:
            key = (
                str(check.get("directory_id") or ""),
                str(check.get("host") or ""),
            )
            checks_by_key[key] = check
        try:
            ledger_after = self.state.read_ledger(run_id)
        except Exception:  # noqa: BLE001 - early denial may have no ledger writes
            ledger_after = {}
        run_bucket = (
            (ledger_after.get("reload_host_evidence") or {}).get(run_id)
            if isinstance(ledger_after, Mapping)
            else None
        )
        if isinstance(run_bucket, Mapping):
            for dir_id, host_map in sorted(run_bucket.items()):
                if not isinstance(host_map, Mapping):
                    continue
                for current_host, record in sorted(host_map.items()):
                    if not isinstance(record, Mapping):
                        continue
                    status = record.get("status")
                    used_now = status == HOST_EVIDENCE_STATUS_PENDING or (
                        status == HOST_EVIDENCE_STATUS_CONSUMED
                        and record.get("consumed_by_session") == result.new_session_id
                    )
                    stored_check = record.get("host_check")
                    if not used_now or not isinstance(stored_check, Mapping):
                        continue
                    check = dict(stored_check)
                    check["directory_id"] = dir_id
                    check["host"] = current_host
                    check["session_id"] = record.get("session_id")
                    check["source"] = "ledger"
                    check["evidence_status"] = status
                    checks_by_key[(str(dir_id), str(current_host))] = check
        result.disk_host_checks = [
            checks_by_key[key] for key in sorted(checks_by_key)
        ]
        if not result.write_manifest_checks:
            fresh_ledger = self.state.read_ledger(run_id)
            checks, _ = self._write_manifest_checks(
                dirs,
                fresh_ledger,
                kind,
                unsafe_roots=set(),
                collect_only=False,
            )
            result.write_manifest_checks = checks
        if result.status == "verified" and any(
            not check.get("ok") for check in result.write_manifest_checks
        ):
            result.status = "blocked"
            result.authority_granted = False
            result.block_cleared = False
            result.message = "write manifest drift detected; reload block kept"
            result.next_action = "restore_target_or_retry"
            result.mismatches.extend(
                {
                    "directory_id": check.get("directory_id"),
                    "path": check.get("path"),
                    "code": errors.REJECT_DRIFT,
                }
                for check in result.write_manifest_checks
                if not check.get("ok")
            )
        return result

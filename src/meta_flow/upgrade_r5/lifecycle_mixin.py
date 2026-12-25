"""Recovery operations for UpgradeService: Resume and Revert."""


from __future__ import annotations

import base64
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import errors
from .digest import digest_bytes
from .errors import (
    UnsafeIdentifierError,
    UnsafePathError,
    UpgradeError,
)
from .fsops import (
    FileState,
    path_identity,
    read_bytes,
    read_state,
    remove_empty_dirs,
    remove_file,
    safe_join,
    validate_identifier,
    write_atomic,
)
from .inventory_adapter import conclusion_blocker, load_blockers
from .models import (
    Actor,
    DirectoryPlan,
    ResumeResult,
    RevertCompatibility,
    RevertResult,
)

# ---------------------------------------------------------------------------
# Error code aliases (single source: errors module)
# ---------------------------------------------------------------------------

BLOCKER_NEEDS_MIGRATION = errors.BLOCKER_NEEDS_MIGRATION
BLOCKER_UNKNOWN_STATE = errors.BLOCKER_UNKNOWN_STATE
BLOCKER_BINDING_MISMATCH = errors.BLOCKER_BINDING_MISMATCH
BLOCKER_LOAD_MISMATCH = errors.BLOCKER_LOAD_MISMATCH
BLOCKER_UNPROVEN_LOAD = errors.BLOCKER_UNPROVEN_LOAD
BLOCKER_SHARED_UNSUPPORTED = errors.BLOCKER_SHARED_UNSUPPORTED
BLOCKER_GLOBAL_FORBIDDEN = errors.BLOCKER_GLOBAL_FORBIDDEN
BLOCKER_BUSINESS_COLLISION = errors.BLOCKER_BUSINESS_COLLISION


def _now() -> str:
    return datetime.now(UTC).isoformat()


class LifecycleMixin:
    def _preserve_revert_conflict(
        self,
        run_id: str,
        op: dict[str, Any],
        current: FileState,
        target: Path,
        reason: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        base_rel = f"runs/{run_id}"
        current_rel = self.state.preserved_rel(
            base_rel, "revert", op["directory_id"], op["path"] + ".current"
        )
        run_version_rel = self.state.preserved_rel(
            base_rel, "revert", op["directory_id"], op["path"] + ".run-version"
        )
        current_path: str | None = None
        if current.exists and not current.is_dir:
            data = read_bytes(target)
            current_path = str(self.state.write_bytes(current_rel, data, 0o600))
        run_content = base64.b64decode(op["target_content_b64"])
        self.state.write_bytes(run_version_rel, run_content, 0o600)
        entry = {
            "op_id": op["op_id"],
            "directory_id": op["directory_id"],
            "path": op["path"],
            "reason": reason,
            "current_digest": current.digest if current.exists else None,
            "preserved_path": current_path,
            "run_digest": op["target_digest"],
            "original_digest": op["original_digest"],
        }
        proposal = {
            "op_id": op["op_id"],
            "directory_id": op["directory_id"],
            "path": op["path"],
            "reason": reason,
            "current": {
                "exists": current.exists,
                "digest": current.digest if current.exists else None,
                "preserved_path": current_path,
            },
            "run_version": {
                "digest": op["target_digest"],
                "content_path": str(self.state.abs_path(run_version_rel)),
            },
            "original": {
                "existed": op["original_digest"] is not None,
                "digest": op["original_digest"],
                "backup_path": (
                    str(self.state.abs_path(op["backup_rel"]))
                    if op["original_digest"] is not None
                    else None
                ),
            },
            "next_action": "owner_merge_and_revalidate",
        }
        return entry, proposal

    @staticmethod
    def _validate_ledger_ids(dirs: Mapping[str, Any]) -> str | None:
        try:
            for dir_id in dirs:
                validate_identifier(dir_id, kind="directory_id")
        except UnsafeIdentifierError as exc:
            return str(exc)
        return None

    def _binding_drift(self, ledger: dict[str, Any]) -> str | None:
        """Recheck live bindings when SP-07 observations are available."""
        try:
            inventory = self._current_inventory(ledger["inventory_id"])
        except Exception as exc:
            return f"could not refresh directory bindings: {exc}"
        if inventory is None:
            return None
        for dir_id, ctx in ledger["directories"].items():
            if ctx["project_kind"] == "shared":
                drift = inventory.shared_impact_drift(
                    dir_id.removeprefix("shared:"), ctx["root"],
                    set(ctx.get("consumer_project_ids", [])), ledger["target_version"],
                )
                if drift:
                    return drift
                continue
            obs = inventory.directories.get(dir_id)
            if obs is None or not obs.binding_ok or any(
                getattr(obs, key) != ctx.get(key)
                for key in ("root", "project_id", "project_kind", "role", "host", "binding_target")
            ):
                return f"directory binding changed for {dir_id}"
            if not obs.matches_dependencies(ctx.get("dependency_groups", [])):
                return f"directory dependencies changed for {dir_id}"
            if blocker := conclusion_blocker(obs) or next(load_blockers(obs), None):
                return f"{dir_id}: {blocker.message}"
        return None

    def _root_drift_entry(
        self,
        dir_id: str,
        root: Path,
        reason: str,
        *,
        identity: dict[str, Any] | None = None,
        recorded: dict[str, Any] | None = None,
        message: str = "",
    ) -> dict[str, Any]:
        return {
            "directory_id": dir_id,
            "path": str(root),
            "reason": errors.ROOT_DRIFT,
            "detail": reason,
            "message": message or f"directory root drifted: {reason}",
            "identity": identity,
            "recorded_identity": recorded,
        }

    def _root_drift(
        self,
        dir_id: str,
        dir_ctx: dict[str, Any],
        ops: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        root = Path(dir_ctx["root"])
        identity = path_identity(root)
        recorded = dir_ctx.get("root_identity")
        has_original = any(op.get("original_digest") is not None for op in ops)
        if identity is None:
            if recorded is not None or has_original:
                return self._root_drift_entry(
                    dir_id, root, "root_missing", identity=None, recorded=recorded,
                    message="directory root recorded by the run is missing; owner decision required",
                )
            if not self._write_probe(root, True):
                return self._root_drift_entry(
                    dir_id, root, "root_missing_not_writable", identity=None,
                    recorded=recorded,
                    message="fresh directory root is missing and cannot be created",
                )
            return None
        if identity["kind"] == "symlink":
            return self._root_drift_entry(
                dir_id, root, "root_symlink", identity=identity, recorded=recorded,
                message="directory root was replaced by a symlink; refusing to write through it",
            )
        if identity["kind"] != "directory":
            return self._root_drift_entry(
                dir_id, root, "root_not_directory", identity=identity, recorded=recorded,
                message="directory root is not a directory",
            )
        if isinstance(recorded, dict):
            if recorded.get("kind") != "directory":
                return self._root_drift_entry(
                    dir_id, root, "recorded_root_invalid", identity=identity,
                    recorded=recorded,
                )
            if (
                recorded.get("device") != identity.get("device")
                or recorded.get("inode") != identity.get("inode")
            ):
                return self._root_drift_entry(
                    dir_id, root, "root_identity_changed", identity=identity,
                    recorded=recorded,
                    message="directory root identity changed after the run started",
                )
        if not self._write_probe(root, True):
            return self._root_drift_entry(
                dir_id, root, "root_not_writable", identity=identity, recorded=recorded,
                message="directory root is not writable",
            )
        return None

    def _record_root_drift(
        self,
        run_id: str,
        entries: list[dict[str, Any]],
        *,
        phase: str,
    ) -> None:
        rel = f"runs/{run_id}/drift/{phase}-root-drift.json"
        path = self.state.abs_path(rel)
        payload = {"run_id": run_id, "phase": phase, "at": _now(), "details": entries}
        self.state.write_json(path, payload)
        for entry in entries:
            entry["evidence_path"] = str(path)

    @staticmethod
    def _receipt_entry(op: dict[str, Any]) -> dict[str, Any]:
        return {
            "op_id": op["op_id"],
            "directory_id": op["directory_id"],
            "path": op["path"],
            "action": op["action"],
            "before": op.get("before"),
            "after": op.get("after"),
            "receipt": op.get("receipt"),
        }

    @staticmethod
    def _may_have_written(op: dict[str, Any]) -> bool:
        if op["status"] == "failed":
            # An ordinary exception can happen on either side of replace.
            return any(e["event"] == "replacing" for e in op["events"])
        return op["status"] in ("replacing", "applied", "reconciled")

    @staticmethod
    def _reset_for_redo(op: dict[str, Any]) -> None:
        op["receipt"] = None
        op["status"] = "pending"
        op["after"] = None
        op["staged_digest"] = None
        op["backup_digest"] = None
        op["error"] = None

    def _store_compatibility(self, run_id: str, ledger: dict[str, Any]) -> RevertCompatibility:
        adapter = self.store_adapter
        if adapter is None:
            return RevertCompatibility()
        if hasattr(adapter, "revert_compatibility"):
            fn = adapter.revert_compatibility
        elif callable(adapter):
            fn = adapter
        else:
            return RevertCompatibility(
                can_represent=False,
                reason="store adapter has no revert_compatibility interface",
            )
        result = fn(run_id=run_id, ledger=ledger)
        if isinstance(result, RevertCompatibility):
            return result
        if isinstance(result, Mapping):
            return RevertCompatibility(
                can_represent=bool(result.get("can_represent", True)),
                reason=str(result.get("reason", "")),
                before_bytes=result.get("before_bytes"),
                after_bytes=result.get("after_bytes"),
                current_bytes=result.get("current_bytes"),
                before_label=str(result.get("before_label", "business-head.before")),
                after_label=str(result.get("after_label", "business-head.after")),
                current_label=str(result.get("current_label", "business-head.current")),
            )
        return RevertCompatibility(can_represent=bool(result))

    def resume(self, run_id: str, *, actor: Actor) -> ResumeResult:
        ledger = self.state.read_ledger(run_id)
        status = ledger.get("status")
        dirs = ledger.get("directories", {})
        receipts_all = [
            self._receipt_entry(op) for op in ledger["operations"] if op.get("receipt")
        ]
        ledger_path = str(self.state.ledger_path(run_id))
        id_error = self._validate_ledger_ids(dirs)
        if id_error:
            return ResumeResult(
                status="blocked",
                run_id=run_id,
                message=id_error,
                ledger_path=ledger_path,
                next_action="repair_ledger_identifiers",
            )
        if status == "reload_verified":
            return ResumeResult(
                status="already_complete",
                run_id=run_id,
                message="run already reload-verified",
                receipts=receipts_all,
                authority_granted=False,
                reload_required=False,
                ledger_path=ledger_path,
                next_action="none",
            )
        if status in (
            "reverted_reload_verified",
            "reverted_partial_verified",
            "reverted_pending_reload",
            "reverted_partial",
        ):
            return ResumeResult(
                status="already_reverted",
                run_id=run_id,
                message="run was reverted; verify reload if not done",
                receipts=receipts_all,
                authority_granted=False,
                reload_required=status in ("reverted_pending_reload", "reverted_partial"),
                ledger_path=ledger_path,
                next_action=(
                    "verify_reload_in_new_session"
                    if status in ("reverted_pending_reload", "reverted_partial")
                    else "none"
                ),
            )
        if status in ("reverting", "revert_error", "revert_blocked_label"):
            return ResumeResult(
                status="blocked", run_id=run_id, ledger_path=ledger_path,
                message="revert is incomplete; do not resume installation",
                next_action="resolve_revert_and_retry",
            )
        if status == "revert_blocked_forward_fix":
            return ResumeResult(
                status="blocked",
                run_id=run_id,
                message="revert blocked by STORE compatibility; forward fix required",
                receipts=receipts_all,
                reload_required=False,
                ledger_path=ledger_path,
                next_action="forward_fix",
            )
        if status in ("installed_pending_reload", "partial_reload_verified"):
            pending = any(
                op.get("status") not in ("applied", "reconciled")
                for op in ledger["operations"]
                if dirs.get(op["directory_id"], {}).get("status") != "rejected"
            )
            if not pending:
                return ResumeResult(
                    status="partial_pending_reload" if status != "installed_pending_reload"
                    else "pending_reload",
                    run_id=run_id,
                    message="operations complete; pending new-session reload verification",
                    receipts=receipts_all,
                    authority_granted=False,
                    reload_required=True,
                    ledger_path=ledger_path,
                    next_action="verify_reload_in_new_session",
                )
        if status == "partial":
            if all(
                op.get("status") in ("applied", "reconciled")
                for op in ledger["operations"]
            ):
                return ResumeResult(
                    status="partial_pending_reload",
                    run_id=run_id,
                    message="partial install applied; rejected directories remain",
                    receipts=receipts_all,
                    authority_granted=False,
                    reload_required=True,
                    ledger_path=ledger_path,
                    next_action="review_rejected_directories",
                )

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
                return ResumeResult(
                    status="blocked",
                    run_id=run_id,
                    message=f"actor may not resume directory {dir_id}: {code}",
                    ledger_path=ledger_path,
                    next_action="delegate_to_authorized_owner",
                )

        if drift := self._binding_drift(ledger):
            return ResumeResult(
                status="blocked", run_id=run_id, message=drift,
                ledger_path=ledger_path, next_action="rebind_and_retest",
            )
        op_by_dir: dict[str, list[dict[str, Any]]] = {}
        for op in ledger["operations"]:
            op_by_dir.setdefault(op["directory_id"], []).append(op)
        drift_entries: list[dict[str, Any]] = []
        for dir_id, dir_ctx in sorted(dirs.items()):
            entry = self._root_drift(dir_id, dir_ctx, op_by_dir.get(dir_id, []))
            if entry is not None:
                drift_entries.append(entry)
        if drift_entries:
            self._record_root_drift(run_id, drift_entries, phase="resume")
            ledger["status"] = "blocked_root_drift"
            ledger["resume"] = {
                "status": "blocked",
                "reason": errors.ROOT_DRIFT,
                "at": _now(),
                "details": drift_entries,
            }
            self._append_event(ledger, "resume_blocked", reason=errors.ROOT_DRIFT)
            self.state.write_ledger(run_id, ledger)
            return ResumeResult(
                status="blocked",
                run_id=run_id,
                message="directory root drifted or is not safe; no writes performed",
                preserved=drift_entries,
                authority_granted=False,
                reload_required=False,
                ledger_path=ledger_path,
                next_action="restore_directory_root_and_resume_or_revert",
            )

        self.state.ensure_layout()
        acquired: list[str] = []
        for dir_id in sorted(dirs):
            try:
                self.state.acquire_lock(
                    dir_id, run_id, actor.session_id, takeover_run=run_id
                )
                acquired.append(dir_id)
            except UpgradeError as exc:
                for held in acquired:
                    self.state.release_lock(held, run_id)
                return ResumeResult(
                    status="blocked",
                    run_id=run_id,
                    message=exc.message,
                    ledger_path=ledger_path,
                    next_action="wait_for_lock",
                )

        redone: list[str] = []
        reconciled: list[str] = []
        preserved: list[dict[str, Any]] = []
        crashed = False
        try:
            try:
                ledger["resume_session_id"] = actor.session_id
                ledger.setdefault("recovery_sessions", []).append(actor.session_id)
                self.state.write_ledger(run_id, ledger)
                stopped = False
                for op in ledger["operations"]:
                    if stopped:
                        break
                    dir_ctx = dirs[op["directory_id"]]
                    root = Path(dir_ctx["root"])
                    try:
                        target = safe_join(root, op["path"])
                        current = read_state(target)
                    except UnsafePathError as exc:
                        preserved.append(
                            {
                                "op_id": op["op_id"],
                                "directory_id": op["directory_id"],
                                "path": op["path"],
                                "reason": "unsafe_path",
                                "message": str(exc),
                            }
                        )
                        op["status"] = "third_value"
                        op["preserved_digest"] = None
                        op["receipt"] = None
                        stopped = True
                        break
                    if current.is_dir:
                        preserved.append(
                            {
                                "op_id": op["op_id"],
                                "directory_id": op["directory_id"],
                                "path": op["path"],
                                "reason": "unexpected_directory",
                            }
                        )
                        op["status"] = "third_value"
                        op["receipt"] = None
                        stopped = True
                        break

                    if (
                        current.exists
                        and current.digest == op["target_digest"]
                        and current.mode == op["target_mode"]
                        and self._may_have_written(op)
                    ):
                        if op.get("receipt"):
                            if op.get("status") not in ("applied", "reconciled"):
                                op["status"] = "reconciled"
                            continue
                        receipt = {
                            "seq": self._next_seq(ledger),
                            "at": _now(),
                            "post_digest": current.digest,
                            "post_mode": current.mode,
                            "backup_digest": op.get("backup_digest"),
                            "reconciled": True,
                        }
                        op["receipt"] = receipt
                        op["after"] = {
                            "exists": True,
                            "digest": current.digest,
                            "mode": current.mode,
                        }
                        op["status"] = "reconciled"
                        op["events"].append(
                            {"at": _now(), "event": "reconciled", "seq": receipt["seq"]}
                        )
                        self._append_event(
                            ledger,
                            "op_reconciled",
                            op_id=op["op_id"],
                            directory_id=op["directory_id"],
                            seq=receipt["seq"],
                        )
                        reconciled.append(op["op_id"])
                        self.state.write_ledger(run_id, ledger)
                        continue

                    if not current.exists:
                        if op["original_digest"] is None:
                            self._reset_for_redo(op)
                            self._execute_operation(ledger, op, dir_ctx, run_id)
                            redone.append(op["op_id"])
                            continue
                        preserved.append(
                            {
                                "op_id": op["op_id"],
                                "directory_id": op["directory_id"],
                                "path": op["path"],
                                "reason": "current_missing",
                                "expected_digest": op["original_digest"],
                            }
                        )
                        op["status"] = "third_value"
                        op["preserved_digest"] = None
                        op["receipt"] = None
                        stopped = True
                        break

                    if (
                        op["original_digest"] is not None
                        and current.digest == op["original_digest"]
                        and current.mode == op["original_mode"]
                    ):
                        self._reset_for_redo(op)
                        self._execute_operation(ledger, op, dir_ctx, run_id)
                        redone.append(op["op_id"])
                        continue

                    # Third value (content or mode differs from both target and
                    # original): keep it, stop the run and ask the owner.
                    preserved_rel = self.state.preserved_rel(
                        f"runs/{run_id}", "third-value", op["directory_id"], op["path"]
                    )
                    self.state.write_bytes(preserved_rel, read_bytes(target), 0o600)
                    preserved_entry = {
                        "op_id": op["op_id"],
                        "directory_id": op["directory_id"],
                        "path": op["path"],
                        "reason": errors.RESUME_THIRD_VALUE,
                        "current_digest": current.digest,
                        "expected_digest": op["target_digest"],
                        "original_digest": op["original_digest"],
                        "current_mode": current.mode,
                        "original_mode": op.get("original_mode"),
                        "target_mode": op.get("target_mode"),
                        "preserved_path": str(self.state.abs_path(preserved_rel)),
                    }
                    preserved.append(preserved_entry)
                    op["status"] = "third_value"
                    op["preserved_digest"] = current.digest
                    op["receipt"] = None
                    op["events"].append({"at": _now(), "event": "third_value"})
                    stopped = True
                    break

                if stopped:
                    ledger["status"] = "blocked_third_value"
                    for dir_ctx in dirs.values():
                        if dir_ctx.get("status") == "applying":
                            dir_ctx["status"] = "blocked_third_value"
                    self._append_event(
                        ledger, "resume_blocked", reason=errors.RESUME_THIRD_VALUE
                    )
                    self.state.write_ledger(run_id, ledger)
                    return ResumeResult(
                        status="blocked",
                        run_id=run_id,
                        message=(
                            "third value or missing managed file detected; preserved and stopped"
                        ),
                        redone=redone,
                        reconciled=reconciled,
                        preserved=preserved,
                        receipts=[
                            self._receipt_entry(op)
                            for op in ledger["operations"]
                            if op.get("receipt")
                        ],
                        authority_granted=False,
                        reload_required=False,
                        ledger_path=ledger_path,
                        next_action="owner_decide_merge_or_retry",
                    )

                for dir_id, dir_ctx in dirs.items():
                    dir_ops = [
                        op
                        for op in ledger["operations"]
                        if op["directory_id"] == dir_id
                    ]
                    if dir_ops and all(
                        op.get("status") in ("applied", "reconciled")
                        for op in dir_ops
                    ):
                        dir_ctx["status"] = "applied"
                        if not dir_ctx.get("receipt"):
                            dir_ctx["receipt"] = {
                                "seq": self._next_seq(ledger),
                                "at": _now(),
                                "operations": len(dir_ops),
                            }
                partial = bool(ledger.get("plan_partial")) or bool(
                    ledger.get("rejected_directories")
                )
                ledger["status"] = "partial" if partial else "installed_pending_reload"
                ledger["finished_at"] = _now()
                self._append_event(ledger, "resume_finished", status=ledger["status"])
                self.state.write_ledger(run_id, ledger)
                return ResumeResult(
                    status="resumed_partial" if partial else "resumed_pending_reload",
                    run_id=run_id,
                    message="resume reconciled operations; pending reload verification",
                    redone=redone,
                    reconciled=reconciled,
                    preserved=preserved,
                    receipts=[
                        self._receipt_entry(op)
                        for op in ledger["operations"]
                        if op.get("receipt")
                    ],
                    authority_granted=False,
                    reload_required=True,
                    ledger_path=ledger_path,
                    next_action=(
                        "review_rejected_directories" if partial
                        else "verify_reload_in_new_session"
                    ),
                )
            except Exception as exc:  # noqa: BLE001 - recorded on ledger
                ledger["status"] = "error"
                ledger["resume_error"] = str(exc)
                self._append_event(ledger, "resume_failed", error=str(exc))
                self.state.write_ledger(run_id, ledger)
                return ResumeResult(
                    status="blocked",
                    run_id=run_id,
                    message=f"resume failed: {exc}",
                    redone=redone,
                    reconciled=reconciled,
                    preserved=preserved,
                    receipts=[
                        self._receipt_entry(op)
                        for op in ledger["operations"]
                        if op.get("receipt")
                    ],
                    authority_granted=False,
                    reload_required=False,
                    ledger_path=ledger_path,
                    next_action="inspect_ledger_and_retry",
                )
            except BaseException:
                crashed = True
                raise
        finally:
            if not crashed:
                for dir_id in acquired:
                    self.state.release_lock(dir_id, run_id)

    def revert(self, run_id: str, *, actor: Actor) -> RevertResult:
        ledger = self.state.read_ledger(run_id)
        status = ledger.get("status")
        dirs = ledger.get("directories", {})
        ledger_path = str(self.state.ledger_path(run_id))
        id_error = self._validate_ledger_ids(dirs)
        if id_error:
            return RevertResult(
                status="blocked",
                run_id=run_id,
                message=id_error,
                ledger_path=ledger_path,
                next_action="repair_ledger_identifiers",
            )
        if status in ("reverted_reload_verified", "reverted_partial_verified"):
            return RevertResult(
                status="already_reverted",
                run_id=run_id,
                message="run already reverted",
                authority_granted=False,
                reload_required=False,
                ledger_path=ledger_path,
                next_action="none",
            )
        if status == "revert_blocked_forward_fix":
            return RevertResult(
                status="blocked",
                run_id=run_id,
                message="previous revert was blocked; forward fix required",
                read_only=True,
                ledger_path=ledger_path,
                next_action="forward_fix",
            )
        if status == "revert_blocked_label":
            return RevertResult(
                status="blocked",
                run_id=run_id,
                message="previous revert was blocked by an unsafe store adapter label",
                ledger_path=ledger_path,
                next_action="fix_store_adapter_labels",
            )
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
                return RevertResult(
                    status="blocked",
                    run_id=run_id,
                    message=f"actor may not revert directory {dir_id}: {code}",
                    ledger_path=ledger_path,
                    next_action="delegate_to_authorized_owner",
                )

        if drift := self._binding_drift(ledger):
            return RevertResult(
                status="blocked", run_id=run_id, message=drift,
                ledger_path=ledger_path, next_action="rebind_and_retest",
            )
        op_by_dir: dict[str, list[dict[str, Any]]] = {}
        for op in ledger["operations"]:
            op_by_dir.setdefault(op["directory_id"], []).append(op)
        drift_entries: list[dict[str, Any]] = []
        for dir_id, dir_ctx in sorted(dirs.items()):
            entry = self._root_drift(dir_id, dir_ctx, op_by_dir.get(dir_id, []))
            if entry is not None:
                drift_entries.append(entry)
        if drift_entries:
            self._record_root_drift(run_id, drift_entries, phase="revert")
            ledger["revert"] = {
                "status": "blocked",
                "reason": errors.ROOT_DRIFT,
                "at": _now(),
                "details": drift_entries,
                "read_only": False,
            }
            self._append_event(ledger, "revert_blocked", reason=errors.ROOT_DRIFT)
            self.state.write_ledger(run_id, ledger)
            return RevertResult(
                status="blocked",
                run_id=run_id,
                message="directory root drifted or is not safe; no writes performed",
                preserved=drift_entries,
                authority_granted=False,
                reload_required=False,
                ledger_path=ledger_path,
                next_action="restore_directory_root_and_resume_or_revert",
            )

        try:
            compat = self._store_compatibility(run_id, ledger)
        except Exception as exc:  # noqa: BLE001 - recorded on ledger
            reason = f"store compatibility check failed: {exc}"
            ledger["revert"] = {
                "status": "blocked",
                "reason": reason,
                "error": str(exc),
                "at": _now(),
                "read_only": False,
            }
            self._append_event(ledger, "revert_failed", error=str(exc))
            self.state.write_ledger(run_id, ledger)
            return RevertResult(
                status="blocked",
                run_id=run_id,
                message=reason,
                authority_granted=False,
                reload_required=False,
                ledger_path=ledger_path,
                next_action="fix_store_adapter_then_retry",
            )
        if not compat.can_represent:
            preserved: list[dict[str, Any]] = []
            pairs = (
                (compat.before_label, compat.before_bytes),
                (compat.after_label, compat.after_bytes),
                (compat.current_label, compat.current_bytes),
            )
            try:
                for label, _ in pairs:
                    validate_identifier(label, kind="store label")
            except UnsafeIdentifierError as exc:
                reason = f"store adapter label is not a safe state path segment: {exc}"
                ledger["status"] = "revert_blocked_label"
                ledger["revert"] = {
                    "status": "blocked",
                    "reason": reason,
                    "at": _now(),
                    "read_only": False,
                }
                self._append_event(ledger, "revert_blocked_label", reason=reason)
                self.state.write_ledger(run_id, ledger)
                return RevertResult(
                    status="blocked",
                    run_id=run_id,
                    message=reason,
                    authority_granted=False,
                    reload_required=False,
                    ledger_path=ledger_path,
                    next_action="fix_store_adapter_labels",
                )
            for label, data in pairs:
                if data is None:
                    continue
                rel = self.state.preserved_rel(
                    f"runs/{run_id}", "business-head", label
                )
                path = self.state.write_bytes(rel, data, 0o600)
                preserved.append(
                    {
                        "label": label,
                        "path": str(path),
                        "digest": digest_bytes(data),
                    }
                )
            reason = compat.reason or (
                "new business head cannot be safely represented by old version; "
                "both copies preserved for forward fix"
            )
            ledger["status"] = "revert_blocked_forward_fix"
            ledger["revert"] = {
                "status": "blocked",
                "reason": reason,
                "at": _now(),
                "preserved": preserved,
                "read_only": True,
            }
            self._append_event(
                ledger, "revert_blocked_forward_fix", reason=reason
            )
            self.state.write_ledger(run_id, ledger)
            return RevertResult(
                status="blocked",
                run_id=run_id,
                message=reason,
                preserved=preserved,
                business_assets=ledger.get("business_asset_changes", []),
                read_only=True,
                authority_granted=False,
                reload_required=False,
                ledger_path=ledger_path,
                next_action="forward_fix",
            )

        self.state.ensure_layout()
        acquired: list[str] = []
        for dir_id in sorted(dirs):
            try:
                self.state.acquire_lock(
                    dir_id, run_id, actor.session_id, takeover_run=run_id
                )
                acquired.append(dir_id)
            except UpgradeError as exc:
                for held in acquired:
                    self.state.release_lock(held, run_id)
                return RevertResult(
                    status="blocked",
                    run_id=run_id,
                    message=exc.message,
                    ledger_path=ledger_path,
                    next_action="wait_for_lock",
                )

        reverted: list[dict[str, Any]] = []
        already_original: list[str] = []
        preserved = []
        proposals: list[dict[str, Any]] = []
        crashed = False
        try:
            try:
                ledger["status"] = "reverting"
                ledger["authority_granted"] = False
                ledger.setdefault("recovery_sessions", []).append(actor.session_id)
                self.state.write_ledger(run_id, ledger)
                for op in reversed(ledger["operations"]):
                    dir_ctx = dirs[op["directory_id"]]
                    root = Path(dir_ctx["root"])
                    try:
                        target = safe_join(root, op["path"])
                        current = read_state(target)
                    except UnsafePathError as exc:
                        preserved_entry = {
                            "op_id": op["op_id"],
                            "directory_id": op["directory_id"],
                            "path": op["path"],
                            "reason": "unsafe_path",
                            "message": str(exc),
                        }
                        preserved.append(preserved_entry)
                        op["revert_status"] = "preserved_third_value"
                        continue
                    if current.is_dir:
                        entry, proposal = self._preserve_revert_conflict(
                            run_id, op, current, target, "unexpected_directory"
                        )
                        preserved.append(entry)
                        proposals.append(proposal)
                        op["revert_status"] = "preserved_third_value"
                        self.state.write_ledger(run_id, ledger)
                        continue
                    write_possible = self._may_have_written(op)
                    at_target = (
                        current.exists
                        and current.digest == op["target_digest"]
                        and current.mode == op["target_mode"]
                    )
                    if at_target and write_possible:
                        if op["original_digest"] is not None:
                            backup_abs = self.state.abs_path(op["backup_rel"])
                            if not backup_abs.is_file():
                                entry, proposal = self._preserve_revert_conflict(
                                    run_id, op, current, target, "backup_missing"
                                )
                                preserved.append(entry)
                                proposals.append(proposal)
                                op["revert_status"] = "preserved_third_value"
                                self.state.write_ledger(run_id, ledger)
                                continue
                            backup_bytes = backup_abs.read_bytes()
                            if digest_bytes(backup_bytes) != op["original_digest"]:
                                entry, proposal = self._preserve_revert_conflict(
                                    run_id, op, current, target,
                                    "backup_digest_mismatch",
                                )
                                preserved.append(entry)
                                proposals.append(proposal)
                                op["revert_status"] = "preserved_third_value"
                                self.state.write_ledger(run_id, ledger)
                                continue
                            write_atomic(target, backup_bytes, op["original_mode"])
                            post = read_state(target)
                            if (
                                post.digest != op["original_digest"]
                                or post.mode != op["original_mode"]
                            ):
                                raise UpgradeError(
                                    "REVERT_POST_DIGEST_MISMATCH", op["path"]
                                )
                            entry = {
                                "op_id": op["op_id"],
                                "directory_id": op["directory_id"],
                                "path": op["path"],
                                "action": "restored",
                                "from_digest": op["target_digest"],
                                "to_digest": op["original_digest"],
                                "mode": op["original_mode"],
                            }
                        else:
                            remove_file(target)
                            remove_empty_dirs(root, op.get("created_parent_dirs", []))
                            if target.exists():
                                raise UpgradeError(
                                    "REVERT_REMOVE_FAILED", op["path"]
                                )
                            entry = {
                                "op_id": op["op_id"],
                                "directory_id": op["directory_id"],
                                "path": op["path"],
                                "action": "removed",
                                "from_digest": op["target_digest"],
                                "to_digest": None,
                            }
                        op["revert_status"] = "reverted"
                        op["revert_receipt"] = {
                            "seq": self._next_seq(ledger),
                            "at": _now(),
                            "action": entry["action"],
                        }
                        reverted.append(entry)
                        self._append_event(
                            ledger,
                            "op_reverted",
                            op_id=op["op_id"],
                            directory_id=op["directory_id"],
                            action=entry["action"],
                        )
                        self.state.write_ledger(run_id, ledger)
                        continue
                    if (
                        op["original_digest"] is not None
                        and current.exists
                        and current.digest == op["original_digest"]
                        and current.mode == op["original_mode"]
                    ):
                        already_original.append(op["op_id"])
                        op["revert_status"] = "already_original"
                        continue
                    if op["original_digest"] is None and not current.exists:
                        already_original.append(op["op_id"])
                        op["revert_status"] = "already_original"
                        continue
                    if op.get("status") == "third_value":
                        reason = "third_value_not_reverted"
                    elif at_target and not write_possible:
                        reason = "unexpected_target_value_not_written_by_run"
                    elif not current.exists:
                        reason = "missing_after_run"
                    else:
                        reason = "user_modified_after_run"
                    entry, proposal = self._preserve_revert_conflict(
                        run_id, op, current, target, reason
                    )
                    preserved.append(entry)
                    proposals.append(proposal)
                    op["revert_status"] = "preserved_third_value"
                    self.state.write_ledger(run_id, ledger)

                ledger["status"] = (
                    "reverted_partial" if preserved or proposals
                    else "reverted_pending_reload"
                )
                ledger["revert"] = {
                    "status": ledger["status"],
                    "at": _now(),
                    "reverted": reverted,
                    "already_original": already_original,
                    "preserved": preserved,
                    "merge_proposals": proposals,
                    "read_only": False,
                    "store": compat.to_dict(),
                }
                self._append_event(
                    ledger, "revert_finished", status=ledger["status"]
                )
                self.state.write_ledger(run_id, ledger)
            except Exception as exc:  # noqa: BLE001 - recorded on ledger
                ledger["status"] = "revert_error"
                ledger["revert"] = {
                    "status": "error",
                    "error": str(exc),
                    "at": _now(),
                    "reverted": reverted,
                    "preserved": preserved,
                    "merge_proposals": proposals,
                    "read_only": False,
                }
                self._append_event(ledger, "revert_failed", error=str(exc))
                self.state.write_ledger(run_id, ledger)
                return RevertResult(
                    status="blocked",
                    run_id=run_id,
                    message=f"revert failed: {exc}",
                    reverted=reverted,
                    already_original=already_original,
                    preserved=preserved,
                    merge_proposals=proposals,
                    authority_granted=False,
                    reload_required=False,
                    ledger_path=ledger_path,
                    next_action="inspect_ledger_and_retry",
                )
            except BaseException:
                crashed = True
                raise
        finally:
            if not crashed:
                for dir_id in acquired:
                    self.state.release_lock(dir_id, run_id)

        partial = bool(preserved or proposals)
        return RevertResult(
            status="partial" if partial else "reverted",
            run_id=run_id,
            message=(
                "managed files reverted; user-modified files preserved with merge proposals"
                if partial
                else "managed files reverted; pending new-session reload verification"
            ),
            reverted=reverted,
            already_original=already_original,
            preserved=preserved,
            merge_proposals=proposals,
            business_assets=ledger.get("business_asset_changes", []),
            read_only=False,
            authority_granted=False,
            reload_required=True,
            ledger_path=ledger_path,
            next_action=(
                "owner_merge_preserved_changes" if partial
                else "verify_reload_in_new_session"
            ),
        )



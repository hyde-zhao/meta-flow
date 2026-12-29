"""Apply mixin for UpgradeService: pre-checks, ledger, staged writes and recovery."""


from __future__ import annotations

import base64
import os
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import errors
from .digest import digest_bytes
from .errors import (
    UnknownPlanError,
    UnsafeIdentifierError,
    UnsafePathError,
    UpgradeError,
)
from .fsops import (
    ensure_parent_dirs,
    path_identity,
    read_bytes,
    read_state,
    safe_join,
    validate_identifier,
    write_atomic,
)
from .inventory_adapter import conclusion_blocker, load_blockers
from .models import (
    STATUS_APPLIED,
    STATUS_BLOCKED,
    STATUS_EMPTY,
    STATUS_PARTIAL,
    STATUS_STALE,
    Actor,
    ApplyResult,
    DirectoryPlan,
    Inventory,
    InventoryDirectory,
    PlannedOperation,
    PlanResult,
    Scope,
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


class ApplyMixin:
    def _actor_allowed_for_directory(self, dp: DirectoryPlan, actor: Actor) -> str | None:
        if dp.project_kind == "shared":
            if not actor.is_global_maintainer:
                return errors.REJECT_GLOBAL_FORBIDDEN
            return None
        if actor.project_id != dp.project_id:
            return errors.REJECT_CROSS_PROJECT
        return None

    def _append_event(self, ledger: dict[str, Any], event: str, **fields: Any) -> int:
        seq = self._next_seq(ledger)
        entry = {"seq": seq, "at": _now(), "event": event}
        entry.update(fields)
        ledger["events"].append(entry)
        ledger["updated_at"] = _now()
        return seq

    @staticmethod
    def _asset_roots_for_plan(dp: DirectoryPlan):
        from .models import AssetRoot

        if dp.asset_roots:
            return [
                AssetRoot(str(item.get("path", "")), str(item.get("kind", "mixed")))
                for item in dp.asset_roots
                if item.get("path")
            ]
        roots: dict[str, AssetRoot] = {}
        for asset in dp.business_assets:
            path = asset.path
            kind = asset.kind
            top = path.split("/", 1)[0]
            if "/" in path:
                roots.setdefault(top, AssetRoot(top, "mixed"))
            else:
                roots.setdefault(path, AssetRoot(path, kind))
        return list(roots.values())

    def _build_install_ledger(
        self,
        run_id: str,
        plan: PlanResult,
        accepted_ids: list[str],
        selected_ops: dict[str, list[PlannedOperation]],
        rejected: dict[str, dict[str, Any]],
        actor: Actor,
        asset_changes: list[dict[str, Any]],
        plan_affected: bool,
    ) -> dict[str, Any]:
        run_rel = f"runs/{run_id}"
        ledger: dict[str, Any] = {
            "run_id": run_id,
            "kind": "install",
            "status": "applying",
            "plan_id": plan.plan_id,
            "inventory_id": plan.inventory_id,
            "target_version": plan.target_version,
            "apply_session_id": actor.session_id,
            "actor": actor.to_dict(),
            "started_at": _now(),
            "updated_at": _now(),
            "seq": 0,
            "events": [],
            "directories": {},
            "operations": [],
            "rejected_directories": [rejected[k] for k in sorted(rejected)],
            "plan_partial": bool(rejected),
            "business_asset_changes": asset_changes,
            "plan_affected": plan_affected,
            "reload": None,
            "revert": None,
        }
        self._append_event(ledger, "run_created", plan_id=plan.plan_id, run_id=run_id)
        for directory_id in accepted_ids:
            dp = plan.directories[directory_id]
            ledger["directories"][directory_id] = {
                "directory_id": directory_id,
                "root": dp.root,
                "role": dp.role,
                "host": dp.host,
                "project_id": dp.project_id,
                "project_kind": dp.project_kind,
                "from_version": dp.from_version,
                "target_version": dp.target_version,
                "status": "pending",
                "backup_root": f"{run_rel}/backups/{directory_id}",
                "dependency_groups": list(dp.dependency_groups),
                "binding_target": dp.binding_target,
                "root_identity": path_identity(dp.root),
                "original_anchor": dp.original_manifest.get(".meta-flow/install.yaml"),
                "complete_scope": len(selected_ops[directory_id]) == len(dp.operations),
                "receipt": None,
            }
            if dp.project_kind == "shared":
                ledger["directories"][directory_id]["consumer_project_ids"] = sorted(
                    {c["project_id"] for c in dp.shared_consumers}
                )
            for op in selected_ops[directory_id]:
                op_dict = op.to_dict()
                op_dict.update(
                    {
                        "run_id": run_id,
                        "status": "pending",
                        "receipt": None,
                        "backup_rel": self.state.backup_rel(
                            run_rel, directory_id, op.path
                        ),
                        "staged_rel": self.state.staging_rel(
                            run_rel, directory_id, op.path
                        ),
                        "backup_digest": None,
                        "staged_digest": None,
                        "created_parent_dirs": [],
                        "before": {
                            "exists": op.original_digest is not None,
                            "digest": op.original_digest,
                            "mode": op.original_mode,
                        },
                        "after": None,
                        "events": [],
                        "error": None,
                    }
                )
                ledger["operations"].append(op_dict)
        return ledger

    def _check_assets(
        self, plan: PlanResult, dp: DirectoryPlan, ops: list[PlannedOperation]
    ) -> tuple[list[dict[str, Any]], bool]:
        del plan
        changes: list[dict[str, Any]] = []
        op_paths = {op.path for op in ops}
        known = {asset.path: asset for asset in dp.business_assets}
        refreshed = self._scan_assets(
            InventoryDirectory(
                directory_id=dp.directory_id,
                root=dp.root,
                role=dp.role,
                host=dp.host,
                project_id=dp.project_id,
                project_kind=dp.project_kind,
                asset_roots=self._asset_roots_for_plan(dp),
            )
        )
        refreshed_map = {asset.path: asset for asset in refreshed}
        for path in sorted(set(known) | set(refreshed_map)):
            old = known.get(path)
            new = refreshed_map.get(path)
            old_exists = old.exists if old else False
            old_digest = old.digest if old else None
            new_exists = new.exists if new else False
            new_digest = new.digest if new else None
            if old_exists == new_exists and old_digest == new_digest:
                continue
            if not old_exists and new_exists:
                change = "created"
            elif old_exists and not new_exists:
                change = "removed"
            else:
                change = "modified"
            changes.append(
                {
                    "directory_id": dp.directory_id,
                    "path": path,
                    "kind": (new or old).kind,
                    "change": change,
                    "inventory_digest": old_digest,
                    "current_digest": new_digest,
                }
            )
            if change in ("created", "modified") and path in op_paths:
                changes[-1]["conflict_with_plan"] = True
        return changes, bool(changes)

    @staticmethod
    def _compare_refreshed_identity(
        dp: DirectoryPlan, new_obs: InventoryDirectory
    ) -> tuple[str, str, str] | None:
        for attr in ("root", "role", "host", "project_id", "project_kind"):
            old = getattr(dp, attr)
            new = getattr(new_obs, attr)
            if old != new:
                return (
                    errors.REJECT_IDENTITY,
                    f"directory {attr} changed after planning",
                    "replan",
                )
        if not new_obs.binding_ok:
            return (
                errors.REJECT_BINDING_REBOUND,
                "directory binding became invalid after planning",
                "rebind_and_replan",
            )
        if new_obs.binding_target != dp.binding_target:
            return (
                errors.REJECT_BINDING_REBOUND,
                (
                    "directory binding target changed after planning: "
                    f"{dp.binding_target!r} -> {new_obs.binding_target!r}"
                ),
                "rebind_and_replan",
            )
        if new_obs.installed_version != dp.from_version:
            return (
                errors.REJECT_IDENTITY,
                "installed version changed after planning",
                "replan",
            )
        if blocker := conclusion_blocker(new_obs):
            return (
                errors.REJECT_BLOCKER,
                f"inventory conclusion {new_obs.conclusion} blocks upgrade. Resolve and replan.",
                blocker.next_action,
            )
        if blocker := next(load_blockers(new_obs), None):
            return (
                errors.REJECT_LOAD_MISMATCH,
                f"{blocker.message}. Replan after verifying the load.",
                blocker.next_action,
            )
        if not new_obs.matches_dependencies(dp.dependency_groups):
            return (
                errors.REJECT_IMPACT_CHANGED,
                "directory dependencies changed after planning",
                "replan",
            )
        if dp.shared_mode == "local_copy" and not new_obs.can_bind_local_template:
            return (
                errors.REJECT_IMPACT_CHANGED,
                "project-local template binding capability was lost",
                "replan",
            )
        return None

    def _execute_operation(
        self,
        ledger: dict[str, Any],
        op: dict[str, Any],
        dir_ctx: dict[str, Any],
        run_id: str,
    ) -> None:
        root = Path(dir_ctx["root"])
        target = safe_join(root, op["path"])
        content = base64.b64decode(op["target_content_b64"])
        if digest_bytes(content) != op["target_digest"]:
            raise UpgradeError(
                "PLAN_CONTENT_DIGEST_MISMATCH",
                f"planned content digest mismatch for {op['path']}",
                {"op_id": op["op_id"]},
            )
        existed = op["original_digest"] is not None
        info = {
            "run_id": run_id,
            "directory_id": op["directory_id"],
            "op_id": op["op_id"],
            "path": op["path"],
            "action": op["action"],
        }

        self._fault("before_backup", info)
        if existed:
            current = read_state(target)
            if not current.exists or current.digest != op["original_digest"]:
                raise UpgradeError(
                    errors.REJECT_DRIFT,
                    f"backup source drifted for {op['path']}",
                    {"op_id": op["op_id"], "expected": op["original_digest"],
                     "actual": current.digest},
                )
            data = read_bytes(target)
            backup_abs = self.state.abs_path(op["backup_rel"])
            self.state.write_bytes(op["backup_rel"], data, 0o600)
            if digest_bytes(backup_abs.read_bytes()) != op["original_digest"]:
                raise UpgradeError("BACKUP_DIGEST_MISMATCH", op["path"])
            op["backup_digest"] = op["original_digest"]
        op["status"] = "backed_up"
        op["events"].append({"at": _now(), "event": "backed_up"})
        self._append_event(ledger, "op_backed_up", op_id=op["op_id"],
                           directory_id=op["directory_id"])
        self.state.write_ledger(run_id, ledger)
        self._fault("after_backup", info)

        self._fault("before_stage", info)
        self.state.write_bytes(op["staged_rel"], content, 0o600)
        staged_abs = self.state.abs_path(op["staged_rel"])
        if digest_bytes(staged_abs.read_bytes()) != op["target_digest"]:
            raise UpgradeError("STAGE_DIGEST_MISMATCH", op["path"])
        op["staged_digest"] = op["target_digest"]
        op["status"] = "staged"
        op["events"].append({"at": _now(), "event": "staged"})
        self._append_event(ledger, "op_staged", op_id=op["op_id"],
                           directory_id=op["directory_id"])
        self.state.write_ledger(run_id, ledger)
        self._fault("after_stage", info)

        self._fault("before_replace", info)
        # Staging and backup can take time. Recheck the actual destination
        # before recording replacement intent, including an expected absence.
        if path_identity(root) != dir_ctx.get("root_identity"):
            raise UpgradeError(errors.ROOT_DRIFT, str(root))
        target = safe_join(root, op["path"])
        current = read_state(target)
        if (
            current.exists != existed or current.is_dir
            or current.digest != op["original_digest"]
            or current.mode != op["original_mode"]
        ):
            raise UpgradeError(errors.REJECT_DRIFT, op["path"])
        created = ensure_parent_dirs(root, target)
        if dir_ctx.get("root_identity") is None:
            dir_ctx["root_identity"] = path_identity(root)
        op["created_parent_dirs"] = sorted(
            set(op.get("created_parent_dirs", [])) | set(created)
        )
        op["status"] = "replacing"
        op["events"].append({"at": _now(), "event": "replacing"})
        self._append_event(ledger, "op_replacing", op_id=op["op_id"],
                           directory_id=op["directory_id"])
        self.state.write_ledger(run_id, ledger)
        if op["action"] == "mode_update":
            os.chmod(target, op["target_mode"])
        else:
            write_atomic(target, content, op["target_mode"])
        self._fault("after_replace", info)

        post = read_state(target)
        if post.is_dir or post.digest != op["target_digest"] or (
            post.mode != op["target_mode"]
        ):
            raise UpgradeError(
                "POST_WRITE_DIGEST_MISMATCH",
                f"post-write verification failed for {op['path']}",
                {"op_id": op["op_id"], "expected": op["target_digest"],
                 "actual": post.digest, "mode": post.mode},
            )
        receipt_seq = self._next_seq(ledger)
        receipt = {
            "seq": receipt_seq,
            "at": _now(),
            "post_digest": post.digest,
            "post_mode": post.mode,
            "backup_digest": op.get("backup_digest"),
            "reconciled": False,
        }
        op["receipt"] = receipt
        op["after"] = {"exists": True, "digest": post.digest, "mode": post.mode}
        op["status"] = "applied"
        op["events"].append({"at": _now(), "event": "applied", "seq": receipt_seq})
        self._append_event(ledger, "op_applied", op_id=op["op_id"],
                           directory_id=op["directory_id"], seq=receipt_seq)
        self.state.write_ledger(run_id, ledger)
        self._fault("after_receipt", info)

    @staticmethod
    def _next_seq(ledger: dict[str, Any]) -> int:
        ledger["seq"] = int(ledger.get("seq", 0)) + 1
        return ledger["seq"]

    def _normalize_scope(
        self, plan: PlanResult, scope: Scope | Sequence[str] | None
    ) -> tuple[set[str], set[str] | None, set[str]]:
        all_ids = set(plan.directories)
        if scope is None:
            return all_ids, None, set()
        if isinstance(scope, Scope):
            dirs = set(scope.directories) if scope.directories is not None else all_ids
            paths = set(scope.paths) if scope.paths is not None else None
        elif isinstance(scope, Mapping):
            raw_dirs = scope.get("directories")
            raw_paths = scope.get("paths")
            if raw_dirs is not None and not isinstance(raw_dirs, (list, tuple, set, frozenset)):
                raise UpgradeError(
                    "INVALID_SCOPE",
                    "scope.directories must be a sequence of directory IDs",
                )
            if raw_paths is not None and not isinstance(raw_paths, (list, tuple, set, frozenset)):
                raise UpgradeError(
                    "INVALID_SCOPE",
                    "scope.paths must be a sequence of paths",
                )
            dirs = set(raw_dirs) if raw_dirs is not None else all_ids
            paths = set(raw_paths) if raw_paths is not None else None
        elif isinstance(scope, str):
            dirs = {scope}
            paths = None
        elif isinstance(scope, (list, tuple, set, frozenset)):
            dirs = set(scope)
            paths = None
        else:
            raise UpgradeError(
                "INVALID_SCOPE",
                f"unsupported scope type: {type(scope).__name__}",
            )
        unknown = dirs - all_ids
        return dirs & all_ids, paths, unknown

    def _inventory_rejection(
        self, dp: DirectoryPlan, refreshed: Inventory
    ) -> dict[str, Any] | None:
        dir_id = dp.directory_id
        if dp.project_kind == "shared":
            shared_id = dir_id.removeprefix("shared:")
            drift = refreshed.shared_impact_drift(
                shared_id, dp.root, {c["project_id"] for c in dp.shared_consumers},
                dp.target_version,
            )
            if drift:
                return self._rejection(
                    dir_id, errors.REJECT_IMPACT_CHANGED, drift, "replan", shared_id=shared_id
                )
            return None
        new_obs = refreshed.directories.get(dir_id)
        if new_obs is None:
            return self._rejection(
                dir_id, errors.REJECT_IDENTITY, "directory removed from refreshed inventory",
                "replan",
            )
        changed = self._compare_refreshed_identity(dp, new_obs)
        return self._rejection(dir_id, *changed) if changed else None

    def _precheck_directory(
        self,
        dp: DirectoryPlan,
        actor: Actor,
        ops: list[PlannedOperation],
    ) -> dict[str, Any] | None:
        dir_id = dp.directory_id

        def reject(code: str, reason: str, next_action: str = "owner_decision",
                   **detail: Any) -> dict[str, Any]:
            return self._rejection(dir_id, code, reason, next_action, **detail)

        actor_code = self._actor_allowed_for_directory(dp, actor)
        if actor_code:
            return reject(
                actor_code,
                f"actor {actor.project_id}/{actor.role} may not modify {dir_id}",
                "delegate_to_authorized_owner",
            )

        root = Path(dp.root)
        root_stat = path_identity(root)
        if root_stat is not None and root_stat["kind"] == "symlink":
            return reject(
                errors.REJECT_PATH_UNSAFE,
                f"directory root {root} is a symlink",
                "restore_directory_root_and_replan",
            )
        if not root.exists():
            if any(op.original_digest is not None for op in ops):
                return reject(
                    errors.REJECT_DRIFT,
                    "directory root disappeared after planning",
                    "replan",
                )
            if not self._write_probe(root, True):
                return reject(
                    errors.REJECT_READ_ONLY,
                    f"cannot create directory root {root}",
                    "grant_write_access_or_choose_directory",
                )
        else:
            if not root.is_dir():
                return reject(errors.REJECT_IDENTITY, "root is not a directory", "replan")
            if not self._write_probe(root, True):
                return reject(
                    errors.REJECT_READ_ONLY,
                    f"directory {root} is not writable",
                    "grant_write_access_or_choose_directory",
                )

        # A second host reuses both receipts without scheduling writes. Check
        # them again here just as we recheck a receipt that will be replaced.
        if dp.host in {"codex", "claude-code"}:
            for rel in (".meta-flow/install.yaml", f".meta-flow/anchors/{dp.role}.json"):
                original = dp.original_manifest.get(rel)
                if not original or not original["exists"] or any(op.path == rel for op in ops):
                    continue
                try:
                    current = read_state(safe_join(dp.root, rel))
                except UnsafePathError as exc:
                    return reject(errors.REJECT_PATH_UNSAFE, str(exc), "owner_decision")
                if current.digest != original["digest"] or current.mode != original["mode"]:
                    return reject(errors.REJECT_DRIFT, f"{rel} changed after planning", "replan")

        # The shared ignore block is derived from this host's manifest and local
        # rules. Recompute it before allowing any writes from a serialized plan.
        ignores = [op for op in ops if op.path == ".gitignore"]
        if ignores or ".gitignore" in dp.original_manifest:
            native = self.registry.target_manifest(
                dp.target_version, dp.role, dp.host, dp.project_kind, dp.project_id,
            )
            try:
                original, target = self._gitignore_specs(dp, native)
            except (OSError, ValueError, UnsafePathError) as exc:
                return reject(errors.REJECT_DRIFT, str(exc), "replan")
            if (not target or len(ignores) != int(original != target)
                    or any(op.target_content != target.content or op.target_mode != target.mode
                           or op.target_digest != target.digest for op in ignores)):
                return reject(errors.REJECT_DRIFT, ".gitignore changed after planning", "replan")

        needed_bytes = 0
        for op in ops:
            try:
                path = safe_join(dp.root, op.path)
            except UnsafePathError as exc:
                return reject(errors.REJECT_PATH_UNSAFE, str(exc), "owner_decision")
            try:
                current = read_state(path)
            except UnsafePathError as exc:
                return reject(errors.REJECT_PATH_UNSAFE, str(exc), "owner_decision")
            if current.is_dir:
                return reject(
                    errors.REJECT_DRIFT,
                    f"target path {op.path} became a directory",
                    "replan",
                )
            if op.original_digest is None:
                if current.exists:
                    return reject(
                        errors.REJECT_DRIFT,
                        f"target {op.path} appeared after planning",
                        "replan",
                        path=op.path,
                        expected="absent",
                        actual=current.digest,
                    )
            else:
                if not current.exists:
                    return reject(
                        errors.REJECT_DRIFT,
                        f"target {op.path} disappeared after planning",
                        "replan",
                        path=op.path,
                        expected=op.original_digest,
                        actual=None,
                    )
                if current.digest != op.original_digest or current.mode != op.original_mode:
                    return reject(
                        errors.REJECT_DRIFT,
                        f"target {op.path} changed after planning",
                        "replan",
                        path=op.path,
                        expected_digest=op.original_digest,
                        actual_digest=current.digest,
                        expected_mode=op.original_mode,
                        actual_mode=current.mode,
                    )
            if not self._write_probe(path, False):
                return reject(
                    errors.REJECT_READ_ONLY,
                    f"target {op.path} is not writable",
                    "grant_write_access_or_choose_directory",
                    path=op.path,
                )
            needed_bytes += len(op.target_content)
            if op.original_digest is not None:
                needed_bytes += current.size
        if not self._space_probe(root, needed_bytes):
            return reject(
                errors.REJECT_INSUFFICIENT_SPACE,
                f"insufficient free space in {root} for {needed_bytes} bytes",
                "free_space_then_retry",
                needed_bytes=needed_bytes,
            )
        return None

    @staticmethod
    def _rejection(
        directory_id: str, code: str, reason: str, next_action: str,
        **detail: Any,
    ) -> dict[str, Any]:
        return {
            "directory_id": directory_id,
            "code": code,
            "reason": reason,
            "next_action": next_action,
            "detail": detail,
        }

    def apply(
        self,
        plan_id: str,
        expected_manifest: str,
        scope: Scope | Sequence[str] | None = None,
        *,
        actor: Actor,
        plan: PlanResult | None = None,
    ) -> ApplyResult:
        plan_obj = plan if plan is not None else self._plans.get(plan_id)
        if plan_obj is None or plan_obj.plan_id != plan_id:
            raise UnknownPlanError(plan_id)
        try:
            for directory_id in plan_obj.directories:
                validate_identifier(directory_id, kind="directory_id")
        except UnsafeIdentifierError as exc:
            return ApplyResult(
                status=STATUS_BLOCKED,
                plan_id=plan_id,
                message=str(exc),
                rejected_directories=[
                    self._rejection(
                        "plan",
                        errors.REJECT_PATH_UNSAFE,
                        str(exc),
                        "fix_plan_identifiers_and_replan",
                    )
                ],
                next_action="fix_plan_identifiers_and_replan",
            )

        selected_ids, path_scope, unknown_dirs = self._normalize_scope(plan_obj, scope)
        if unknown_dirs:
            return ApplyResult(
                status=STATUS_BLOCKED,
                plan_id=plan_id,
                message="scope references unknown directories",
                rejected_directories=[
                    self._rejection(
                        directory_id,
                        errors.REJECT_SCOPE_DENIED,
                        f"directory {directory_id} is not in the plan",
                        "choose_planned_directories",
                    )
                    for directory_id in sorted(unknown_dirs)
                ],
                next_action="choose_planned_directories",
            )

        if expected_manifest != plan_obj.expected_manifest_digest:
            return ApplyResult(
                status=STATUS_STALE,
                plan_id=plan_id,
                message="expectedManifest does not match the plan manifest snapshot",
                rejected_directories=[
                    {
                        "directory_id": directory_id,
                        "code": errors.REJECT_PLAN_STALE,
                        "reason": "expected manifest digest mismatch",
                        "next_action": "replan",
                    }
                    for directory_id in sorted(selected_ids)
                ],
                next_action="replan",
            )

        selected_ops: dict[str, list[PlannedOperation]] = {}
        for directory_id in sorted(selected_ids):
            dp = plan_obj.directories.get(directory_id)
            if dp is None:
                continue
            ops = list(dp.operations)
            if path_scope is not None:
                ops = [
                    op
                    for op in ops
                    if op.path in path_scope
                    or op.abs_path in path_scope
                    or op.op_id in path_scope
                ]
            if ops:
                selected_ops[directory_id] = ops

        selected_dirs = [
            plan_obj.directories[directory_id] for directory_id in sorted(selected_ids)
            if directory_id in plan_obj.directories
        ]
        any_conflicts_or_blockers = any(dp.is_blocked for dp in selected_dirs)
        if not selected_ops:
            if any_conflicts_or_blockers:
                return ApplyResult(
                    status=STATUS_BLOCKED,
                    plan_id=plan_id,
                    message="no applicable operations; directory conflicts or blockers require owner decision",
                    conflicts=[
                        c.to_dict() for dp in selected_dirs for c in dp.conflicts
                    ],
                    rejected_directories=[
                        {
                            "directory_id": dp.directory_id,
                            "code": errors.REJECT_CONFLICT if dp.conflicts else errors.REJECT_BLOCKER,
                            "reason": "; ".join(
                                [c.code for c in dp.conflicts] + [b.code for b in dp.blockers]
                            ),
                            "next_action": "owner_decision",
                        }
                        for dp in selected_dirs
                        if dp.is_blocked
                    ],
                    input_gaps=[g.to_dict() for g in plan_obj.input_gaps],
                    shared_decisions=[s.to_dict() for s in plan_obj.shared_decisions],
                    next_action="resolve_conflicts_or_blockers",
                )
            return ApplyResult(
                status=STATUS_EMPTY,
                plan_id=plan_id,
                message="empty plan: no lock, backup, placeholder or target write created",
                write_set_expected=plan_obj.write_set,
                input_gaps=[g.to_dict() for g in plan_obj.input_gaps],
                shared_decisions=[s.to_dict() for s in plan_obj.shared_decisions],
                next_action="nothing_to_do",
            )

        refreshed = self._current_inventory(plan_obj.inventory_id)

        rejected: dict[str, dict[str, Any]] = {}
        if (
            refreshed is not None
            and plan_obj.source_digest
            and refreshed.source_provenance.get("digest") != plan_obj.source_digest
        ):
            for directory_id in sorted(selected_ids):
                if directory_id not in plan_obj.directories:
                    continue
                rejected[directory_id] = self._rejection(
                    directory_id,
                    errors.REJECT_IDENTITY,
                    "inventory/compare source changed after planning; replan",
                    "replan",
                    expected_source=plan_obj.source_digest,
                    actual_source=refreshed.source_provenance.get("digest"),
                )
        plan_conflicts = [c.to_dict() for dp in selected_dirs for c in dp.conflicts]
        for dp in selected_dirs:
            if dp.directory_id not in selected_ops and not dp.is_blocked:
                continue
            if dp.conflicts or dp.blockers:
                rejected[dp.directory_id] = {
                    "directory_id": dp.directory_id,
                    "code": errors.REJECT_CONFLICT if dp.conflicts else errors.REJECT_BLOCKER,
                    "reason": "; ".join(
                        [c.code for c in dp.conflicts] + [b.code for b in dp.blockers]
                    ),
                    "next_action": "owner_decision",
                }

        # An unchanged template or a scoped-out directory can still be a
        # dependency. Compare inventory only, without probing those paths.
        if refreshed is not None:
            for directory_id, dp in plan_obj.directories.items():
                if directory_id not in rejected and not dp.is_blocked:
                    if rejection := self._inventory_rejection(dp, refreshed):
                        rejected[directory_id] = rejection

        asset_changes: list[dict[str, Any]] = []
        plan_affected = False
        for directory_id in sorted(selected_ops):
            if directory_id in rejected:
                continue
            dp = plan_obj.directories[directory_id]
            rejection = self._precheck_directory(dp, actor, selected_ops[directory_id])
            if rejection is not None:
                rejected[directory_id] = rejection
                continue
            changes, affected = self._check_assets(plan_obj, dp, selected_ops[directory_id])
            asset_changes.extend(changes)
            plan_affected = plan_affected or affected

        # Dependency groups: any rejected member rejects the whole group.
        group_changed = True
        while group_changed:
            group_changed = False
            for _group_id, members in plan_obj.dependency_groups.items():
                rejected_members = [m for m in members if m in rejected]
                if not rejected_members:
                    continue
                for member in members:
                    if member in rejected:
                        continue
                    rejected[member] = {
                        "directory_id": member,
                        "code": errors.REJECT_DEPENDENCY,
                        "reason": (
                            f"dependency group rejected via "
                            f"{rejected_members[0]}: {rejected[rejected_members[0]]['reason']}"
                        ),
                        "next_action": rejected[rejected_members[0]].get(
                            "next_action", "owner_decision"
                        ),
                    }
                    group_changed = True

        rejected = {
            key: value for key, value in rejected.items()
            if key in selected_ops or (key in selected_ids and plan_obj.directories[key].is_blocked)
        }
        accepted_ids = [
            directory_id for directory_id in sorted(selected_ops)
            if directory_id not in rejected
        ]
        shared_decisions = [s.to_dict() for s in plan_obj.shared_decisions]

        if not accepted_ids:
            return ApplyResult(
                status=STATUS_BLOCKED,
                plan_id=plan_id,
                message="all selected directories were rejected before any write",
                rejected_directories=[rejected[k] for k in sorted(rejected)],
                conflicts=plan_conflicts,
                write_set_expected=plan_obj.write_set,
                input_gaps=[g.to_dict() for g in plan_obj.input_gaps],
                business_asset_changes=asset_changes,
                shared_decisions=shared_decisions,
                next_action="resolve_rejections",
            )

        # Lock conflicts reject without touching the state directory.
        for directory_id in list(accepted_ids):
            lock = self.state.read_lock(directory_id)
            if lock is not None:
                info = self._rejection(
                    directory_id,
                    errors.REJECT_BUSY,
                    f"directory locked by {lock.get('run_id') or 'unknown'}",
                    "wait_or_resume_other_run",
                )
                rejected[directory_id] = info
                for _group_id, members in plan_obj.dependency_groups.items():
                    if directory_id in members:
                        for member in members:
                            if member in accepted_ids and member != directory_id:
                                rejected[member] = self._rejection(
                                    member,
                                    errors.REJECT_DEPENDENCY,
                                    f"dependency group rejected via {directory_id}: locked",
                                    "wait_or_resume_other_run",
                                )
        accepted_ids = [
            directory_id for directory_id in accepted_ids if directory_id not in rejected
        ]
        if not accepted_ids:
            return ApplyResult(
                status=STATUS_BLOCKED,
                plan_id=plan_id,
                message="directories locked by another run; no writes performed",
                rejected_directories=[rejected[k] for k in sorted(rejected)],
                conflicts=plan_conflicts,
                write_set_expected=plan_obj.write_set,
                input_gaps=[g.to_dict() for g in plan_obj.input_gaps],
                business_asset_changes=asset_changes,
                shared_decisions=shared_decisions,
                next_action="wait_or_resume_other_run",
            )

        self.state.ensure_layout()
        locked: list[str] = []
        try:
            for directory_id in accepted_ids:
                self.state.acquire_lock(directory_id, "pending", actor.session_id)
                locked.append(directory_id)
        except UpgradeError as exc:
            for directory_id in locked:
                self.state.release_lock(directory_id, "pending")
            rejected[exc.details.get("directory_id", accepted_ids[0]) if exc.details else
                     accepted_ids[0]] = self._rejection(
                accepted_ids[0], errors.REJECT_BUSY, exc.message, "wait_for_lock"
            )
            return ApplyResult(
                status=STATUS_BLOCKED,
                plan_id=plan_id,
                message=exc.message,
                rejected_directories=[rejected[k] for k in sorted(rejected)],
                conflicts=plan_conflicts,
                write_set_expected=plan_obj.write_set,
                next_action="wait_for_lock",
            )

        run_id: str | None = None
        crashed = False
        keep_locks = False
        try:
            run_id = self.state.reserve_run()
            run_locked: list[str] = []
            try:
                for directory_id in accepted_ids:
                    self.state.release_lock(directory_id, "pending")
                    self.state.acquire_lock(directory_id, run_id, actor.session_id,
                                            takeover_run=run_id)
                    run_locked.append(directory_id)
            except UpgradeError as exc:
                for directory_id in run_locked:
                    self.state.release_lock(directory_id, run_id)
                for directory_id in accepted_ids:
                    self.state.release_lock(directory_id, "pending")
                failed_id = exc.details.get("directory_id") if exc.details else None
                failed_id = failed_id if failed_id in accepted_ids else accepted_ids[0]
                rejected[failed_id] = self._rejection(
                    failed_id, errors.REJECT_BUSY, exc.message, "wait_for_lock"
                )
                return ApplyResult(
                    status=STATUS_BLOCKED,
                    plan_id=plan_id,
                    message=exc.message,
                    rejected_directories=[rejected[k] for k in sorted(rejected)],
                    conflicts=plan_conflicts,
                    write_set_expected=plan_obj.write_set,
                    next_action="wait_for_lock",
                )
            ledger = self._build_install_ledger(
                run_id, plan_obj, accepted_ids, selected_ops, rejected, actor,
                asset_changes, plan_affected,
            )
            self.state.write_ledger(run_id, ledger)
            fault_error: str | None = None
            failed_directory: str | None = None
            for directory_id in accepted_ids:
                dir_ctx = ledger["directories"][directory_id]
                dir_ops = [
                    op for op in ledger["operations"]
                    if op["directory_id"] == directory_id
                ]
                dir_ctx["status"] = "applying"
                self._append_event(ledger, "directory_start",
                                   directory_id=directory_id)
                self.state.write_ledger(run_id, ledger)
                failed = False
                for op in dir_ops:
                    try:
                        self._execute_operation(ledger, op, dir_ctx, run_id)
                    except Exception as exc:  # noqa: BLE001 - recorded on ledger
                        op["status"] = "failed"
                        op["error"] = str(exc)
                        dir_ctx["status"] = "failed"
                        dir_ctx["error"] = str(exc)
                        ledger["status"] = "error"
                        self._append_event(
                            ledger, "op_failed",
                            directory_id=directory_id,
                            op_id=op["op_id"],
                            error=str(exc),
                        )
                        self.state.write_ledger(run_id, ledger)
                        fault_error = str(exc)
                        failed_directory = directory_id
                        failed = True
                        break
                if failed:
                    break
                dir_ctx["status"] = "applied"
                dir_ctx["receipt"] = {
                    "seq": self._next_seq(ledger),
                    "at": _now(),
                    "operations": len(dir_ops),
                }
                self._append_event(ledger, "directory_applied",
                                   directory_id=directory_id)
                self.state.write_ledger(run_id, ledger)

            if fault_error is not None:
                if failed_directory is not None:
                    rejected[failed_directory] = self._rejection(
                        failed_directory, "APPLY_ERROR", fault_error,
                        "inspect_ledger_and_resume",
                    )
                ledger["status"] = "error"
                self.state.write_ledger(run_id, ledger)
                status = STATUS_PARTIAL if any(
                    d.get("status") == "applied"
                    for d in ledger["directories"].values()
                ) else STATUS_BLOCKED
            else:
                partial = bool(rejected) or bool(ledger.get("plan_partial"))
                ledger["status"] = "partial" if partial else "installed_pending_reload"
                ledger["finished_at"] = _now()
                self._append_event(ledger, "apply_finished", status=ledger["status"])
                self.state.write_ledger(run_id, ledger)
                status = STATUS_PARTIAL if partial else STATUS_APPLIED

            receipts = [
                {
                    "op_id": op["op_id"],
                    "directory_id": op["directory_id"],
                    "path": op["path"],
                    "action": op["action"],
                    "before": op["before"],
                    "after": op["after"],
                    "receipt": op["receipt"],
                }
                for op in ledger["operations"]
                if op.get("receipt")
            ]
            # Keep the run lock on error/partial runs until resume or revert so
            # another run cannot start on top of an unrecovered ledger. Complete
            # successful installs release the run lock immediately.
            keep_locks = ledger.get("status") in ("error", "partial")
            write_actual = sorted(
                op["abs_path"] for op in ledger["operations"]
                if op.get("status") in ("applied", "reconciled")
            )
            outside = sorted(set(write_actual) - set(plan_obj.write_set))
            return ApplyResult(
                status=status,
                plan_id=plan_id,
                message=(
                    "upgrade applied; pending new-session reload verification"
                    if status == STATUS_APPLIED
                    else "some directories were rejected or failed; partial install cannot grant authority"
                ),
                run_id=run_id,
                applied_directories=[
                    directory_id for directory_id in accepted_ids
                    if ledger["directories"][directory_id].get("status") == "applied"
                ],
                rejected_directories=[rejected[k] for k in sorted(rejected)],
                conflicts=plan_conflicts,
                receipts=receipts,
                write_set_expected=plan_obj.write_set,
                write_set_actual=write_actual,
                write_set_outside=outside,
                backup_location=str(self.state.abs_path(f"runs/{run_id}/backups")),
                ledger_path=str(self.state.ledger_path(run_id)),
                authority_granted=False,
                reload_required=True,
                input_gaps=[g.to_dict() for g in plan_obj.input_gaps],
                business_asset_changes=asset_changes,
                shared_decisions=shared_decisions,
                next_action=(
                    "verify_reload_in_new_session" if status == STATUS_APPLIED
                    else "review_rejected_directories"
                ),
            )
        except Exception:
            raise
        except BaseException:
            crashed = True
            raise
        finally:
            if not crashed:
                for directory_id in locked:
                    self.state.release_lock(directory_id, "pending")
                if run_id is not None and not keep_locks:
                    for directory_id in accepted_ids:
                        lock = self.state.read_lock(directory_id)
                        if lock and lock.get("run_id") == run_id:
                            self.state.release_lock(directory_id, run_id)


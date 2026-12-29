"""Planning mixin for UpgradeService: pure-read Plan and three-way decisions."""


from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from . import documents, errors, legacy_baseline
from .baselines import MIGRATION_ONLY_VERSIONS, historical_codex_baseline, policy_baselines
from .digest import digest_bytes, object_digest
from .errors import (
    UnsafePathError,
    UpgradeError,
)
from .fsops import (
    FileState,
    check_links,
    read_bytes,
    read_state,
    safe_join,
    scan_asset_files,
)
from .inventory_adapter import conclusion_blocker, load_blockers
from .models import (
    BINDING,
    CUSTOMIZABLE,
    PROTECTED,
    SHARED,
    Actor,
    AssetCheck,
    Blocker,
    Conflict,
    DirectoryPlan,
    FileSpec,
    InputGap,
    Inventory,
    InventoryDirectory,
    PlannedOperation,
    PlanResult,
    PreservedEntry,
    SharedConsumer,
    SharedDecision,
    compute_plan_id,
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


_LEGACY_NOMINAL_MODE = 0o644
# Real 1.3.8 installers wrote managed files either through Path.write_text /
# write_bytes (default umask, recorded as the 0644 legacy baseline) or, for
# .claude/settings.json only, through tempfile.mkstemp which always creates
# 0600.  Only these exact (path, from_version, mode) pairs are accepted as
# known legacy permissions; every other mode change on a managed file stays a
# permission difference and is rejected without touching the original mode.
_LEGACY_KNOWN_FILE_MODES: dict[str, frozenset[int]] = {
    ".claude/settings.json": frozenset({0o600}),
}


def _is_known_legacy_permission(
    rel: str,
    from_version: str | None,
    current_mode: int | None,
    baseline_mode: int,
) -> bool:
    if str(from_version or "") != "1.3.8":
        return False
    if baseline_mode != _LEGACY_NOMINAL_MODE:
        return False
    allowed = _LEGACY_KNOWN_FILE_MODES.get(rel)
    return allowed is not None and current_mode in allowed


class PlanningMixin:
    @staticmethod
    def _gitignore_specs(
        dp: DirectoryPlan, manifest: dict[str, FileSpec],
    ) -> tuple[FileSpec | None, FileSpec | None]:
        """Render the installer block without writing to the selected repository."""
        from ..install import ensure_gitignore
        from ..install_r5 import restore_agents_text, restore_entry_text

        root = Path(dp.root)
        if not (root / ".git").exists() or ".meta-flow/install.yaml" not in manifest:
            return None, None
        path = safe_join(root, ".gitignore")
        current = read_state(path)
        if current.is_dir:
            raise ValueError(".gitignore is a directory")
        original = read_bytes(path) if current.exists else b""
        # A partial mirror would make the installer append a second block.
        markers = (b"# >>> meta-flow install mirror >>>", b"# <<< meta-flow install mirror <<<")
        boundaries = tuple(line for line in original.splitlines() if line in markers)
        if boundaries and boundaries != markers:
            raise ValueError("ambiguous .gitignore managed block")
        spec = FileSpec(
            path=".gitignore", kind="gitignore", policy=CUSTOMIZABLE, content=original,
            mode=current.mode if current.exists else 0o644,
        )
        # Old mirror blocks may hide either entry, including the peer's.
        hooks = ".codex/hooks.json"
        files = [{"path": rel} for rel in manifest if rel not in {"AGENTS.md", "CLAUDE.md", hooks}]
        if hooks in manifest:
            config = safe_join(root, hooks)
            # A managed old template may be replaced in this very plan.
            planned = next((op for op in dp.operations if op.path == hooks), None)
            if planned is not None:
                custom = planned.target_content != manifest[hooks].content
            else:
                custom = config.is_file() and read_bytes(config) != manifest[hooks].content
            files.append({"path": hooks, "user_content": custom})
        for rel, restore in (("AGENTS.md", restore_agents_text), ("CLAUDE.md", restore_entry_text)):
            entry = safe_join(root, rel)
            custom = entry.is_file() and bool(restore(read_bytes(entry).decode("utf-8"), dp.role))
            if rel in manifest or custom:
                files.append({"path": rel, "kind": "entry_doc", "user_content": custom})
        preview = ensure_gitignore(root, role=dp.role, files=files, dry_run=True)
        if not preview["updated"]:
            return (spec, spec) if current.exists else (None, None)

        # The public dry run reports the change but does not return its bytes.
        # Mirror the inputs whose existing content affects installer exclusions.
        with TemporaryDirectory() as tmp:
            scratch = Path(tmp)
            (scratch / ".git").mkdir()
            for rel in (
                "AGENTS.md", "CLAUDE.md", ".codex/hooks.json", ".claude/settings.json",
                ".meta-flow/install.yaml",
            ):
                source = root / rel
                if not source.parent.is_symlink() and not source.is_symlink() and source.is_file():
                    (scratch / rel).parent.mkdir(exist_ok=True)
                    (scratch / rel).write_bytes(read_bytes(source))
            target = scratch / ".gitignore"
            if current.exists:
                target.write_bytes(original)
            rendered = ensure_gitignore(scratch, role=dp.role, files=files, dry_run=False)
            if not rendered["updated"]:
                raise ValueError(".gitignore preview and rendering differ")
            candidate = replace(spec, content=target.read_bytes())
        return spec if current.exists else None, candidate

    def _registration_host(self, obs: InventoryDirectory, version: str) -> str:
        """Use both only with a known dual registration, never infer it from directories."""
        if obs.host == "both" or not obs.installed_version:
            return obs.host
        try:
            installed = read_state(safe_join(obs.root, ".meta-flow/install.yaml"))
        except UnsafePathError:
            return obs.host  # regular scan reports the unsafe path
        for release in dict.fromkeys((obs.installed_version, version)):
            manifest = self.registry.baseline_manifest(
                release, obs.role, "both", obs.project_kind, obs.project_id,
            )
            marker = manifest.get(".meta-flow/install.yaml")
            if marker and installed.digest == marker.digest:
                return "both"
        return obs.host

    @staticmethod
    def _check_retired_skill(dp: DirectoryPlan, spec: FileSpec) -> None:
        """Old managed samples remain in place. Never install or migrate them."""
        try:
            current = read_state(safe_join(dp.root, spec.path))
        except UnsafePathError as exc:
            dp.conflicts.append(Conflict(
                directory_id=dp.directory_id, path=spec.path,
                code=errors.CONFLICT_UNSAFE_PATH, message=str(exc),
            ))
            return
        if not current.exists:
            return
        if current.digest == spec.digest and current.mode == spec.mode:
            return
        code = (errors.CONFLICT_PROTECTED_CUSTOMIZED if spec.policy == PROTECTED
                else errors.CONFLICT_CUSTOMIZED)
        if current.is_dir:
            code = errors.CONFLICT_UNEXPECTED_TYPE
        elif current.mode != spec.mode:
            code = errors.CONFLICT_PERMISSION_DIFF
        dp.conflicts.append(Conflict(
            directory_id=dp.directory_id, path=spec.path, code=code,
            message="旧版受管技能已更改，请保留原件并由所有者确认。",
            baseline_digest=spec.digest, current_digest=current.digest,
        ))

    @staticmethod
    def _collect_ignored_history(
        inventory: Inventory, selected: list[InventoryDirectory]
    ) -> list[dict[str, Any]]:
        del inventory
        ignored: list[dict[str, Any]] = []
        for dir_obs in selected:
            if dir_obs.historical_artifacts:
                ignored.append(
                    {
                        "directory_id": dir_obs.directory_id,
                        "artifacts": sorted(dir_obs.historical_artifacts),
                        "gate": False,
                        "note": "missing historical process material never gates upgrade",
                    }
                )
        return ignored

    def _evaluate_file(
        self,
        *,
        dir_id: str,
        root: str,
        rel: str,
        candidate: FileSpec,
        baseline: FileSpec | None,
        current: FileState,
        path: Path,
        policy: str,
        steps: tuple[dict[str, Any], ...],
        action_for_create: str = "create",
        baseline_missing_code: str | None = None,
    ) -> tuple[PlannedOperation | None, Conflict | None, PreservedEntry | None]:
        kind = candidate.kind

        def conflict(code: str, message: str, detail: dict[str, Any] | None = None,
                     next_action: str = "owner_decision") -> tuple[None, Conflict, None]:
            return (
                None,
                Conflict(
                    directory_id=dir_id,
                    path=rel,
                    code=code,
                    message=message,
                    baseline_digest=baseline.digest if baseline else None,
                    current_digest=current.digest if current.exists else None,
                    target_digest=candidate.digest,
                    detail=detail or {},
                    next_action=next_action,
                ),
                None,
            )

        def make_op(
            action: str,
            target_content: bytes,
            target_digest: str,
            *,
            merged: bool = False,
            user_section_digest: str | None = None,
        ) -> PlannedOperation:
            return PlannedOperation(
                op_id=f"{dir_id}:{rel}",
                directory_id=dir_id,
                path=rel,
                abs_path=str(Path(root) / rel),
                kind=kind,
                policy=policy,
                action=action,
                baseline_digest=baseline.digest if baseline else None,
                original_digest=current.digest if current.exists else None,
                target_digest=target_digest,
                baseline_mode=baseline.mode if baseline else None,
                original_mode=current.mode if current.exists else None,
                target_mode=candidate.mode,
                target_content=target_content,
                merged=merged,
                user_section_digest=user_section_digest,
                upgrade_steps=steps,
                shared_id=candidate.shared_id,
            )

        if baseline is not None and current.exists and current.mode != baseline.mode:
            return conflict(
                errors.CONFLICT_PERMISSION_DIFF,
                f"file mode {current.mode!r} differs from baseline {baseline.mode!r}",
                {"current_mode": current.mode, "baseline_mode": baseline.mode,
                 "target_mode": candidate.mode},
            )

        if baseline is None:
            if not current.exists:
                return (
                    make_op(action_for_create, candidate.content, candidate.digest),
                    None,
                    None,
                )
            if current.digest == candidate.digest and current.mode == candidate.mode:
                return (
                    None,
                    None,
                    PreservedEntry(
                        directory_id=dir_id,
                        path=rel,
                        reason="already_target",
                        digest=current.digest,
                        kind=kind,
                    ),
                )
            if baseline_missing_code:
                return conflict(
                    baseline_missing_code,
                    "baseline missing for existing file; owner decision required",
                )
            return conflict(
                errors.CONFLICT_EXISTING_FILE,
                "a different file already exists at a managed target path",
                {"current_digest": current.digest, "target_digest": candidate.digest,
                 "current_mode": current.mode, "target_mode": candidate.mode},
            )

        if not current.exists:
            return conflict(
                errors.CONFLICT_CURRENT_MISSING,
                "baseline file is missing on disk; owner decision required",
                {"baseline_digest": baseline.digest},
            )

        if current.digest == baseline.digest:
            if candidate.digest == baseline.digest:
                if current.mode != candidate.mode:
                    content = read_bytes(path)
                    return (
                        make_op("mode_update", content, candidate.digest),
                        None,
                        None,
                    )
                return None, None, None
            return (
                make_op("replace", candidate.content, candidate.digest),
                None,
                None,
            )

        # Current differs from baseline: customization or user edit present.
        current_bytes = read_bytes(path)
        if candidate.digest == baseline.digest:
            return (
                None,
                None,
                PreservedEntry(
                    directory_id=dir_id,
                    path=rel,
                    reason="customization_preserved",
                    digest=current.digest,
                    kind=kind,
                ),
            )

        if policy == PROTECTED:
            return conflict(
                errors.CONFLICT_PROTECTED_CUSTOMIZED,
                "protected file (reviewer/customization) was modified and candidate changed",
                {"policy": policy, "kind": kind},
            )
        if policy == CUSTOMIZABLE:
            if not documents.current_only_changed_user_sections(
                baseline.content, current_bytes
            ):
                return conflict(
                    errors.CONFLICT_CUSTOMIZED,
                    "customized file changed outside user sections; owner decision required",
                    {"policy": policy, "kind": kind},
                )
            outcome = documents.three_way_merge(
                baseline.content, current_bytes, candidate.content
            )
            if not outcome.ok:
                return conflict(
                    errors.CONFLICT_CUSTOMIZED,
                    outcome.message or "customized file merge conflict",
                    {"policy": policy, "kind": kind, "merge_code": outcome.code,
                     "merge_detail": outcome.detail},
                )
            if not outcome.changed or outcome.merged is None:
                return (
                    None,
                    None,
                    PreservedEntry(
                        directory_id=dir_id,
                        path=rel,
                        reason="customization_preserved",
                        digest=current.digest,
                        kind=kind,
                    ),
                )
            merged_digest = digest_bytes(outcome.merged)
            return (
                make_op(
                    "merge",
                    outcome.merged,
                    merged_digest,
                    merged=True,
                    user_section_digest=outcome.user_section_digest,
                ),
                None,
                None,
            )

        outcome = documents.three_way_merge(
            baseline.content, current_bytes, candidate.content
        )
        if not outcome.ok:
            return conflict(
                outcome.code or errors.CONFLICT_SAME_SECTION,
                outcome.message or "three-way merge conflict",
                {"merge_detail": outcome.detail, "policy": policy},
            )
        if not outcome.changed or outcome.merged is None:
            return (
                None,
                None,
                PreservedEntry(
                    directory_id=dir_id,
                    path=rel,
                    reason="merged_no_change",
                    digest=current.digest,
                    kind=kind,
                ),
            )
        merged_digest = digest_bytes(outcome.merged)
        return (
            make_op(
                "merge",
                outcome.merged,
                merged_digest,
                merged=True,
                user_section_digest=outcome.user_section_digest,
            ),
            None,
            None,
        )

    def _file_steps(
        self,
        path_chain: tuple[str, ...],
        dir_obs: InventoryDirectory,
        rel: str,
    ) -> tuple[dict[str, Any], ...]:
        if len(path_chain) <= 1:
            return ()
        steps: list[dict[str, Any]] = []
        for idx in range(len(path_chain) - 1):
            step_from = path_chain[idx]
            step_to = path_chain[idx + 1]
            digest = self.registry.step_digest(
                step_to, dir_obs.role, dir_obs.host, dir_obs.project_kind,
                dir_obs.project_id, rel,
            )
            steps.append({"from": step_from, "to": step_to, "expected_digest": digest})
        return tuple(steps)

    def _plan_binding_update(
        self,
        dp: DirectoryPlan,
        dir_obs: InventoryDirectory,
        binding_entries: dict[str, list[tuple[FileSpec, str]]],
        version: str,
    ) -> None:
        dir_id = dir_obs.directory_id
        binding_rel = ".meta-flow/template-bindings.json"
        try:
            path = safe_join(dir_obs.root, binding_rel)
            current = read_state(path)
        except UnsafePathError as exc:
            dp.conflicts.append(
                Conflict(
                    directory_id=dir_id,
                    path=binding_rel,
                    code=errors.CONFLICT_UNSAFE_PATH,
                    message=str(exc),
                )
            )
            return
        if current.is_dir:
            dp.conflicts.append(
                Conflict(
                    directory_id=dir_id,
                    path=binding_rel,
                    code=errors.CONFLICT_UNEXPECTED_TYPE,
                    message="binding path is a directory",
                )
            )
            return
        if current.exists:
            try:
                existing = json.loads(read_bytes(path).decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                dp.conflicts.append(
                    Conflict(
                        directory_id=dir_id,
                        path=binding_rel,
                        code=errors.CONFLICT_UNPARSEABLE,
                        message=f"binding file unparseable: {exc}",
                        current_digest=current.digest,
                    )
                )
                return
            if not isinstance(existing, dict):
                dp.conflicts.append(
                    Conflict(
                        directory_id=dir_id,
                        path=binding_rel,
                        code=errors.CONFLICT_UNPARSEABLE,
                        message="binding file root must be an object",
                        current_digest=current.digest,
                    )
                )
                return
            data = dict(existing)
            bindings = data.get("bindings", {})
            if not isinstance(bindings, dict):
                dp.conflicts.append(
                    Conflict(
                        directory_id=dir_id,
                        path=binding_rel,
                        code=errors.CONFLICT_UNPARSEABLE,
                        message="binding 'bindings' must be an object",
                        current_digest=current.digest,
                    )
                )
                return
            bindings = dict(bindings)
            target_mode = current.mode if current.mode is not None else 0o644
            original_digest = current.digest
            original_mode = current.mode
        else:
            data = {}
            bindings = {}
            target_mode = 0o644
            original_digest = None
            original_mode = None
        for shared_id in sorted(binding_entries):
            files_map = {
                spec.path: {"path": local_rel, "digest": spec.digest}
                for spec, local_rel in binding_entries[shared_id]
            }
            bindings[shared_id] = {
                "mode": "local",
                "version": version,
                "files": files_map,
            }
        data["bindings"] = bindings
        target_bytes = (
            json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        ).encode("utf-8")
        target_digest = digest_bytes(target_bytes)
        dp.original_manifest[binding_rel] = {
            "exists": current.exists,
            "digest": current.digest,
            "mode": current.mode,
            "kind": "binding",
            "policy": BINDING,
        }
        dp.target_manifest[binding_rel] = {
            "digest": target_digest,
            "mode": target_mode,
            "kind": "binding",
            "policy": BINDING,
        }
        if current.exists and current.digest == target_digest:
            return
        dp.operations.append(
            PlannedOperation(
                op_id=f"{dir_id}:{binding_rel}",
                directory_id=dir_id,
                path=binding_rel,
                abs_path=str(path),
                kind="binding",
                policy=BINDING,
                action="binding_update",
                baseline_digest=None,
                original_digest=original_digest,
                target_digest=target_digest,
                baseline_mode=None,
                original_mode=original_mode,
                target_mode=target_mode,
                target_content=target_bytes,
                shared_id=",".join(sorted(binding_entries)),
                upgrade_steps=(
                    {"from": "fresh", "to": version, "expected_digest": target_digest},
                ),
            )
        )

    def _plan_directory(
        self,
        inventory: Inventory,
        dir_obs: InventoryDirectory,
        version: str,
        target_digest: str,
        run_number: int,
        shared_ctx: dict[str, dict[str, Any]],
    ) -> DirectoryPlan:
        dir_id = dir_obs.directory_id
        from_version = dir_obs.installed_version
        path_chain = self.registry.upgrade_path(from_version)
        dp = DirectoryPlan(
            directory_id=dir_id,
            root=dir_obs.root,
            role=dir_obs.role,
            host=dir_obs.host,
            project_id=dir_obs.project_id,
            project_kind=dir_obs.project_kind,
            from_version=from_version,
            target_version=version,
            upgrade_path=list(path_chain) if path_chain else [],
            planned_run_number=run_number,
            binding_target=dir_obs.binding_target,
        )
        if dir_obs.dependency_group:
            dp.dependency_groups.append(f"explicit:{dir_obs.dependency_group}")

        # Business assets are inventoried read-only: location and digest only.
        dp.asset_roots = [root.to_dict() for root in dir_obs.asset_roots]
        dp.business_assets = self._scan_assets(dir_obs)
        for asset in dp.business_assets:
            if asset.exists and not asset.links_ok:
                dp.blockers.append(
                    Blocker(
                        directory_id=dir_id,
                        code=errors.BLOCKER_BUSINESS_LINK,
                        message=f"long-term document {asset.path} has broken relative links",
                        detail={"path": asset.path, "links": asset.links},
                        next_action="fix_links_or_reinventory",
                    )
                )

        # Input gaps for open items only (missing history never gates upgrade).
        for item in dir_obs.open_items:
            for required in item.required_inputs:
                if not required.present:
                    dp.input_gaps.append(
                        InputGap(
                            directory_id=dir_id,
                            item_id=item.item_id,
                            input_id=required.input_id,
                            owner=required.owner,
                            revalidate=required.revalidate,
                            message=(
                                f"开放事项 {item.item_id} 缺少必要输入 {required.input_id}；"
                                f"责任方 {required.owner}；需 {required.revalidate}"
                            ),
                        )
                    )

        if blocker := conclusion_blocker(dir_obs):
            dp.blockers.append(blocker)
        elif from_version in MIGRATION_ONLY_VERSIONS:
            dp.blockers.append(
                Blocker(
                    directory_id=dir_id,
                    code=BLOCKER_NEEDS_MIGRATION,
                    message=f"version {from_version} has no proven direct upgrade path",
                    detail={"installed_version": from_version},
                    next_action="migrate_then_replan",
                )
            )
        elif path_chain is None:
            dp.blockers.append(
                Blocker(
                    directory_id=dir_id,
                    code=BLOCKER_UNKNOWN_STATE,
                    message=f"no proven upgrade path from version {from_version!r}",
                    detail={"installed_version": from_version},
                    next_action="collect_inventory_evidence",
                )
            )
        if not dir_obs.binding_ok:
            dp.blockers.append(
                Blocker(
                    directory_id=dir_id,
                    code=BLOCKER_BINDING_MISMATCH,
                    message="directory binding does not match project identity",
                    detail={"binding_target": dir_obs.binding_target},
                    next_action="rebind_and_reinventory",
                )
            )
        dp.blockers.extend(load_blockers(dir_obs))

        if dp.blockers or path_chain is None:
            return dp

        registration_host = self._registration_host(dir_obs, version)
        baseline_manifest = self.registry.baseline_manifest(
            from_version, dir_obs.role, registration_host, dir_obs.project_kind,
            dir_obs.project_id,
        )
        target_manifest = self.registry.target_manifest(
            version, dir_obs.role, dir_obs.host, dir_obs.project_kind,
            dir_obs.project_id,
        )
        registrations = {".meta-flow/install.yaml", f".meta-flow/anchors/{dir_obs.role}.json"}
        split = registration_host != dir_obs.host
        if split:
            installed_target = self.registry.target_manifest(
                version, dir_obs.role, registration_host, dir_obs.project_kind, dir_obs.project_id,
            )
            for rel in registrations:
                target_manifest[rel] = installed_target[rel]
        for rel in sorted(baseline_manifest.keys() - target_manifest.keys()):
            spec = baseline_manifest[rel]
            if spec.policy in {CUSTOMIZABLE, PROTECTED} and rel.startswith(".claude/skills/"):
                if split and dir_obs.host == "codex" and spec.policy == PROTECTED:
                    continue  # Claude's reviewer is independently managed on that side.
                self._check_retired_skill(dp, spec)
        historical_files = {}
        previous_policy = {}
        if from_version == "1.5.0":
            # Use one coherent rendering selected by the installed receipt.
            # Leave user sections and third values to the normal merge logic.
            for previous in policy_baselines(
                dir_obs.role, registration_host, dir_obs.project_kind, dir_obs.project_id,
            ):
                marker = ".meta-flow/install.yaml"
                try:
                    installed = read_state(safe_join(dir_obs.root, marker))
                except UnsafePathError:
                    break  # regular file scan reports the unsafe path
                if marker in previous and installed.digest == digest_bytes(previous[marker]):
                    previous_policy = previous
                    break
            historical_files = historical_codex_baseline(
                dir_obs.role, dir_obs.host, dir_obs.project_kind, dir_obs.project_id,
            )
        legacy_mode = legacy_baseline.is_real_legacy_install(
            dir_obs.root,
            role=dir_obs.role,
            host=dir_obs.host,
            project_kind=dir_obs.project_kind,
            from_version=from_version,
        )

        asset_paths = {asset.path for asset in dp.business_assets}
        asset_roots = [root.path.rstrip("/") for root in dir_obs.asset_roots]

        def collides_with_asset(rel: str) -> bool:
            if rel in asset_paths:
                return True
            return any(rel == r or rel.startswith(r + "/") for r in asset_roots)

        # Evaluate hooks before rendering the mirror, including legacy merges.
        for rel in [*sorted(target_manifest), ".gitignore"]:
            if rel == ".gitignore":
                try:
                    original, updated = self._gitignore_specs(dp, target_manifest)
                except (OSError, ValueError, UnsafePathError) as exc:
                    dp.conflicts.append(Conflict(
                        directory_id=dir_id, path=rel, message=str(exc),
                        code=errors.CONFLICT_UNSAFE_PATH if isinstance(exc, UnsafePathError)
                        else errors.CONFLICT_UNPARSEABLE,
                    ))
                    continue
                if updated is None:
                    continue
                candidate = updated
                if original:
                    baseline_manifest = {**baseline_manifest, rel: original}
            else:
                candidate = target_manifest[rel]
            if collides_with_asset(rel):
                dp.blockers.append(
                    Blocker(
                        directory_id=dir_id,
                        code=BLOCKER_BUSINESS_COLLISION,
                        message=f"managed target {rel} overlaps a business asset path",
                        detail={"path": rel, "asset_roots": asset_roots},
                        next_action="owner_decision",
                    )
                )
                continue
            try:
                path = safe_join(dir_obs.root, rel)
                current = read_state(path)
            except UnsafePathError as exc:
                dp.conflicts.append(
                    Conflict(
                        directory_id=dir_id,
                        path=rel,
                        code=errors.CONFLICT_UNSAFE_PATH,
                        message=str(exc),
                        target_digest=candidate.digest,
                        next_action="owner_decision",
                    )
                )
                continue
            if current.is_dir:
                dp.conflicts.append(
                    Conflict(
                        directory_id=dir_id,
                        path=rel,
                        code=errors.CONFLICT_UNEXPECTED_TYPE,
                        message="target path is a directory",
                        target_digest=candidate.digest,
                        next_action="owner_decision",
                    )
                )
                continue
            baseline_spec = baseline_manifest.get(rel)
            if baseline_spec and rel in previous_policy:
                baseline_spec = replace(baseline_spec, content=previous_policy[rel])
                if (candidate.kind in {"entry_doc", "role_rule"} and current.exists
                        and current.digest != baseline_spec.digest):
                    from .baselines import preserve_entry_user_bytes

                    original = read_bytes(path)
                    updated = preserve_entry_user_bytes(baseline_spec.content, original, candidate.content)
                    if updated is not None:
                        baseline_spec = replace(baseline_spec, content=original)
                        candidate = replace(candidate, content=updated)
            # Accept only the exact historical mf rendering as an alternate baseline.
            if baseline_spec and rel in historical_files:
                historical = historical_files[rel]
                if current.digest == digest_bytes(historical):
                    baseline_spec = replace(baseline_spec, content=historical)
                elif current.exists and candidate.kind == "role_rule":
                    from .baselines import preserve_entry_user_bytes

                    original = read_bytes(path)
                    updated = preserve_entry_user_bytes(historical, original, candidate.content)
                    if updated is not None:
                        baseline_spec = replace(baseline_spec, content=original)
                        candidate = replace(candidate, content=updated)
            if legacy_mode:
                current_bytes: bytes | None = None
                if current.exists and not current.is_dir:
                    try:
                        current_bytes = read_bytes(path)
                    except Exception:  # noqa: BLE001 - evaluator keeps fail-closed
                        current_bytes = None
                baseline_spec = legacy_baseline.legacy_file_baseline(
                    rel,
                    current_bytes,
                    baseline_spec,
                    candidate,
                    role=dir_obs.role,
                    project_kind=dir_obs.project_kind,
                    from_version=str(from_version or ""),
                )
                if (
                    baseline_spec is not None
                    and current.exists
                    and not current.is_dir
                    and baseline_spec.mode != current.mode
                ):
                    if _is_known_legacy_permission(
                        rel, from_version, current.mode, baseline_spec.mode
                    ):
                        baseline_spec = FileSpec(
                            path=baseline_spec.path,
                            kind=baseline_spec.kind,
                            policy=baseline_spec.policy,
                            content=baseline_spec.content,
                            mode=current.mode,
                            shared_id=baseline_spec.shared_id,
                            version=baseline_spec.version,
                        )
                merged = legacy_baseline.legacy_merged_target(
                    rel,
                    current_bytes,
                    candidate,
                    role=dir_obs.role,
                    project_kind=dir_obs.project_kind,
                )
                if merged is not None:
                    candidate = FileSpec(
                        path=candidate.path,
                        kind=candidate.kind,
                        policy=candidate.policy,
                        content=merged,
                        mode=candidate.mode,
                        shared_id=candidate.shared_id,
                        version=candidate.version,
                    )
            dp.original_manifest[rel] = {
                "exists": current.exists,
                "digest": current.digest,
                "mode": current.mode,
                "kind": candidate.kind,
                "policy": candidate.policy,
            }
            dp.target_manifest[rel] = {
                "digest": candidate.digest,
                "mode": candidate.mode,
                "kind": candidate.kind,
                "policy": candidate.policy,
            }
            if (rel in registrations and baseline_spec and current.exists
                    and baseline_spec.digest == candidate.digest != current.digest):
                dp.conflicts.append(Conflict(
                    directory_id=dir_id, path=rel, code=errors.CONFLICT_SAME_SECTION,
                    message="安装登记与已知版本不一致，请核对原件。",
                    baseline_digest=baseline_spec.digest, current_digest=current.digest,
                    target_digest=candidate.digest,
                ))
                continue
            step_obs = dir_obs
            if split and rel in registrations:
                if current.digest == candidate.digest and current.mode == candidate.mode:
                    continue
                step_obs = replace(dir_obs, host=registration_host)
            steps = () if rel == ".gitignore" else self._file_steps(path_chain, step_obs, rel)
            op, conflict, keep = self._evaluate_file(
                dir_id=dir_id,
                root=dir_obs.root,
                rel=rel,
                candidate=candidate,
                baseline=baseline_spec,
                current=current,
                path=path,
                policy=candidate.policy,
                steps=steps,
            )
            if op:
                dp.operations.append(op)
            if conflict:
                dp.conflicts.append(conflict)
            if keep:
                dp.keeps.append(keep)

        # Project-local versioned shared copies + binding updates.
        binding_entries: dict[str, list[tuple[FileSpec, str]]] = {}
        for shared_id in sorted(set(dir_obs.shared_deps)):
            ctx = shared_ctx.get(shared_id)
            if not ctx or ctx["mode"] != "local_copy":
                continue
            local_info = ctx["local"].get(dir_id)
            if not local_info:
                continue
            binding_entries[shared_id] = list(local_info["entries"])
            for spec, local_rel in local_info["entries"]:
                candidate = FileSpec(
                    path=local_rel,
                    kind=spec.kind,
                    policy=SHARED,
                    content=spec.content,
                    mode=spec.mode,
                    shared_id=shared_id,
                    version=version,
                )
                try:
                    path = safe_join(dir_obs.root, local_rel)
                    current = read_state(path)
                except UnsafePathError as exc:
                    dp.conflicts.append(
                        Conflict(
                            directory_id=dir_id,
                            path=local_rel,
                            code=errors.CONFLICT_UNSAFE_PATH,
                            message=str(exc),
                            target_digest=candidate.digest,
                            next_action="owner_decision",
                        )
                    )
                    continue
                if current.is_dir:
                    dp.conflicts.append(
                        Conflict(
                            directory_id=dir_id,
                            path=local_rel,
                            code=errors.CONFLICT_UNEXPECTED_TYPE,
                            message="local shared copy path is a directory",
                            target_digest=candidate.digest,
                        )
                    )
                    continue
                dp.original_manifest[local_rel] = {
                    "exists": current.exists,
                    "digest": current.digest,
                    "mode": current.mode,
                    "kind": spec.kind,
                    "policy": SHARED,
                }
                dp.target_manifest[local_rel] = {
                    "digest": candidate.digest,
                    "mode": candidate.mode,
                    "kind": spec.kind,
                    "policy": SHARED,
                }
                steps = ({"from": "fresh", "to": version,
                          "expected_digest": spec.digest},)
                op, conflict, keep = self._evaluate_file(
                    dir_id=dir_id,
                    root=dir_obs.root,
                    rel=local_rel,
                    candidate=candidate,
                    baseline=None,
                    current=current,
                    path=path,
                    policy=SHARED,
                    steps=steps,
                    action_for_create="shared_copy",
                )
                if op:
                    dp.operations.append(op)
                if conflict:
                    dp.conflicts.append(conflict)
                if keep:
                    dp.keeps.append(keep)
        if binding_entries:
            self._plan_binding_update(dp, dir_obs, binding_entries, version)

        if dp.conflicts or dp.blockers:
            dp.operations = []
            dp.expected_write_set = []
            dp.backup_location = None
            dp.recovery_point = None
            return dp

        dp.expected_write_set = sorted(op.abs_path for op in dp.operations)
        if dp.operations:
            run_rel = f"runs/run-{run_number:04d}"
            dp.backup_location = str(self.state.abs_path(f"{run_rel}/backups/{dir_id}"))
            dp.recovery_point = str(self.state.abs_path(run_rel))
        return dp

    def _plan_shared(
        self,
        inventory: Inventory,
        selected: list[InventoryDirectory],
        version: str,
        actor: Actor,
        run_number: int,
    ) -> tuple[
        dict[str, dict[str, Any]],
        list[SharedDecision],
        list[DirectoryPlan],
    ]:
        users: dict[str, list[InventoryDirectory]] = {}
        for dir_obs in selected:
            for shared_id in sorted(set(dir_obs.shared_deps)):
                users.setdefault(shared_id, []).append(dir_obs)
        ctx: dict[str, dict[str, Any]] = {}
        decisions: list[SharedDecision] = []
        pseudo_dirs: list[DirectoryPlan] = []
        shared_manifest = self.registry.shared_manifest(version)

        for shared_id in sorted(users):
            consuming = users[shared_id]
            consumers = inventory.shared_consumers.get(shared_id, [])
            consumer_dicts = [c.to_dict() for c in consumers]
            if shared_id not in shared_manifest:
                reason = "unknown_shared_template"
                ctx.setdefault(shared_id, {})["consumers"] = consumer_dicts
                decisions.append(
                    SharedDecision(
                        shared_id=shared_id,
                        mode="blocked",
                        reason=reason,
                        consumers=consumer_dicts,
                        directories=sorted(d.directory_id for d in consuming),
                    )
                )
                ctx[shared_id] = {"mode": "blocked", "reason": reason,
                                  "consumers": consumer_dicts, "local": {}}
                continue

            all_follow = bool(consumers) and all(c.can_follow(version) for c in consumers)
            global_allowed = (
                all_follow
                and actor.is_global_maintainer
                and bool(inventory.shared_root)
            )
            if global_allowed:
                pseudo, decision = self._plan_shared_global(
                    inventory,
                    shared_id,
                    consuming,
                    version,
                    consumers,
                    actor,
                    run_number,
                )
                pseudo_dirs.append(pseudo)
                decisions.append(decision)
                ctx[shared_id] = {
                    "mode": "global",
                    "reason": decision.reason,
                    "consumers": consumer_dicts,
                    "local": {},
                }
                continue

            if not all_follow:
                reason = "consumer_left_old_or_unknown"
            elif not actor.is_global_maintainer:
                reason = "actor_cannot_write_global"
            else:
                reason = "shared_root_missing"

            local: dict[str, dict[str, Any]] = {}
            target_files: list[str] = []
            binding_files: list[str] = []
            for dir_obs in consuming:
                if not dir_obs.can_bind_local_template:
                    continue
                entries: list[tuple[FileSpec, str]] = []
                for spec in shared_manifest[shared_id]:
                    local_rel = f".meta-flow/versions/{version}/templates/{spec.path}"
                    entries.append((spec, local_rel))
                    target_files.append(str(Path(dir_obs.root) / local_rel))
                binding_rel = ".meta-flow/template-bindings.json"
                binding_files.append(str(Path(dir_obs.root) / binding_rel))
                local[dir_obs.directory_id] = {
                    "shared_id": shared_id,
                    "version": version,
                    "entries": entries,
                    "binding_rel": binding_rel,
                }
            mode = "local_copy" if local else "blocked"
            if mode == "blocked":
                reason = reason + ";no_project_local_binding_capability"
            decisions.append(
                SharedDecision(
                    shared_id=shared_id,
                    mode=mode,
                    reason=reason,
                    consumers=consumer_dicts,
                    target_files=sorted(target_files),
                    binding_files=sorted(binding_files),
                    directories=sorted(d.directory_id for d in consuming),
                )
            )
            ctx[shared_id] = {
                "mode": mode,
                "reason": reason,
                "consumers": consumer_dicts,
                "local": local,
            }
        return ctx, decisions, pseudo_dirs

    def _plan_shared_global(
        self,
        inventory: Inventory,
        shared_id: str,
        consuming: list[InventoryDirectory],
        version: str,
        consumers: list[SharedConsumer],
        actor: Actor,
        run_number: int,
    ) -> tuple[DirectoryPlan, SharedDecision]:
        root = str(inventory.shared_root)
        dir_id = f"shared:{shared_id}"
        versions = {c.installed_version for c in consumers}
        base_version: str | None = None
        if len(versions) == 1:
            candidate_version = next(iter(versions))
            if candidate_version and self.registry.upgrade_path(candidate_version):
                base_version = candidate_version
        baseline_specs: dict[str, FileSpec] = {}
        if base_version is not None:
            baseline_specs = {
                spec.path: spec
                for spec in self.registry.shared_manifest(base_version).get(shared_id, [])
            }
        upgrade_path = list(self.registry.upgrade_path(base_version) or (version,))

        dp = DirectoryPlan(
            directory_id=dir_id,
            root=root,
            role="shared",
            host="both",
            project_id="__shared__",
            project_kind="shared",
            from_version=base_version,
            target_version=version,
            upgrade_path=upgrade_path,
            shared_consumers=[c.to_dict() for c in consumers],
            planned_run_number=run_number,
            shared_mode="global",
            dependency_groups=[f"shared:{shared_id}"],
        )
        target_specs = self.registry.shared_manifest(version).get(shared_id, [])
        for spec in target_specs:
            baseline_spec = baseline_specs.get(spec.path)
            if base_version is None and baseline_spec is None:
                baseline_spec = None
            rel = spec.path
            try:
                path = safe_join(root, rel)
                current = read_state(path)
            except UnsafePathError as exc:
                dp.conflicts.append(
                    Conflict(
                        directory_id=dir_id,
                        path=rel,
                        code=errors.CONFLICT_UNSAFE_PATH,
                        message=str(exc),
                        target_digest=spec.digest,
                        next_action="owner_decision",
                    )
                )
                continue
            if current.is_dir:
                dp.conflicts.append(
                    Conflict(
                        directory_id=dir_id,
                        path=rel,
                        code=errors.CONFLICT_UNEXPECTED_TYPE,
                        message="target path is a directory",
                        target_digest=spec.digest,
                    )
                )
                continue
            dp.original_manifest[rel] = {
                "exists": current.exists,
                "digest": current.digest,
                "mode": current.mode,
                "kind": spec.kind,
                "policy": SHARED,
            }
            dp.target_manifest[rel] = {
                "digest": spec.digest,
                "mode": spec.mode,
                "kind": spec.kind,
                "policy": SHARED,
            }
            steps = self._shared_steps(shared_id, rel, base_version, version)
            op, conflict, keep = self._evaluate_file(
                dir_id=dir_id,
                root=root,
                rel=rel,
                candidate=spec,
                baseline=baseline_spec,
                current=current,
                path=path,
                policy=SHARED,
                steps=steps,
                baseline_missing_code=errors.CONFLICT_MISSING_BASELINE,
            )
            if op:
                dp.operations.append(op)
            if conflict:
                dp.conflicts.append(conflict)
            if keep:
                dp.keeps.append(keep)
        dp.expected_write_set = sorted(op.abs_path for op in dp.operations)
        if dp.operations:
            run_rel = f"runs/run-{run_number:04d}"
            dp.backup_location = str(self.state.abs_path(f"{run_rel}/backups/{dir_id}"))
            dp.recovery_point = str(self.state.abs_path(run_rel))
        decision = SharedDecision(
            shared_id=shared_id,
            mode="global",
            reason="all_consumers_follow_target_and_actor_has_global_write",
            consumers=[c.to_dict() for c in consumers],
            target_files=sorted(op.abs_path for op in dp.operations),
            directories=sorted(d.directory_id for d in consuming),
        )
        return dp, decision

    def _scan_assets(self, dir_obs: InventoryDirectory) -> list[AssetCheck]:
        assets: list[AssetCheck] = []
        scanned = scan_asset_files(dir_obs.root, dir_obs.asset_roots)
        all_paths = sorted(set(scanned) | set(dir_obs.asset_records))
        for rel in all_paths:
            kind = scanned.get(rel)
            record = dir_obs.asset_records.get(rel)
            if kind is None and record is not None:
                kind = record.kind
            kind = kind or "other"
            try:
                path = safe_join(dir_obs.root, rel)
                state = read_state(path)
            except UnsafePathError:
                assets.append(
                    AssetCheck(
                        directory_id=dir_obs.directory_id,
                        path=rel,
                        kind=kind,
                        exists=False,
                        digest=None,
                        location=str(Path(dir_obs.root) / rel),
                        links_ok=False,
                    )
                )
                continue
            links_ok = True
            links: list[dict[str, Any]] = []
            if state.exists and not state.is_dir:
                try:
                    text = read_bytes(path).decode("utf-8")
                except UnicodeDecodeError:
                    text = ""
                links_ok, links = check_links(dir_obs.root, rel, text)
            changed = False
            if record is not None:
                if record.exists != state.exists or record.digest != state.digest:
                    changed = True
            in_inventory = record is not None
            assets.append(
                AssetCheck(
                    directory_id=dir_obs.directory_id,
                    path=rel,
                    kind=kind,
                    exists=state.exists,
                    digest=state.digest,
                    location=str(Path(dir_obs.root) / rel),
                    changed_since_inventory=changed,
                    links_ok=links_ok,
                    links=links,
                    in_inventory=in_inventory,
                )
            )
        return assets

    def _shared_steps(
        self, shared_id: str, rel_path: str, base_version: str | None, version: str
    ) -> tuple[dict[str, Any], ...]:
        if base_version is None:
            return ()
        chain = self.registry.upgrade_path(base_version) or ()
        if base_version not in chain or version not in chain:
            return ()
        start = chain.index(base_version)
        end = chain.index(version)
        if start >= end:
            return ()
        steps: list[dict[str, Any]] = []
        for idx in range(start, end):
            step_to = chain[idx + 1]
            specs = self.registry.shared_manifest(step_to).get(shared_id, [])
            digest = next((s.digest for s in specs if s.path == rel_path), None)
            steps.append({"from": chain[idx], "to": step_to, "expected_digest": digest})
        return tuple(steps)

    def plan(
        self,
        inventory_id: str,
        target_digest: str,
        dirs: Sequence[str] | None = None,
        *,
        actor: Actor,
    ) -> PlanResult:
        inventory = self._resolve_inventory(inventory_id)
        version = self.registry.resolve_target(target_digest)
        if version is None:
            raise UpgradeError(
                errors.BLOCKER_UNKNOWN_TARGET,
                f"target digest {target_digest} is not a known distribution",
                {"target_digest": target_digest},
            )
        candidate_version = inventory.source_provenance.get("candidate_version")
        if candidate_version and str(candidate_version) != version:
            raise UpgradeError(
                "INPUT_GAP",
                (
                    f"compare candidate_version {candidate_version!r} does not match "
                    f"plan target {version!r}; rerun Compare for the target distribution"
                ),
                {"candidate_version": candidate_version, "target_version": version},
            )
        if dirs is None:
            candidates = [inventory.directories[k] for k in sorted(inventory.directories)]
        else:
            requested: list[str] = []
            for directory_id in dirs:
                if directory_id not in inventory.directories:
                    raise UpgradeError(
                        "UNKNOWN_DIRECTORY",
                        f"directory {directory_id} not in inventory {inventory_id}",
                        {"directory_id": directory_id},
                    )
                if directory_id not in requested:
                    requested.append(directory_id)
            candidates = [inventory.directories[k] for k in sorted(requested)]

        selected: list[InventoryDirectory] = []
        filtered: list[dict[str, Any]] = []
        for dir_obs in candidates:
            if dir_obs.project_id != actor.project_id:
                if dirs is not None:
                    raise UpgradeError(
                        errors.REJECT_CROSS_PROJECT,
                        (
                            f"actor {actor.project_id}/{actor.role} may not plan directory "
                            f"{dir_obs.directory_id} owned by project {dir_obs.project_id}"
                        ),
                        {
                            "directory_id": dir_obs.directory_id,
                            "project_id": dir_obs.project_id,
                            "actor_project_id": actor.project_id,
                            "actor_role": actor.role,
                        },
                    )
                filtered.append(
                    {
                        "directory_id": dir_obs.directory_id,
                        "project_id": dir_obs.project_id,
                        "code": errors.REJECT_CROSS_PROJECT,
                        "reason": (
                            "directory belongs to another project; excluded from plan "
                            "so cross-project files are not read or exposed"
                        ),
                    }
                )
                continue
            selected.append(dir_obs)

        run_number = self.state.next_run_number()
        shared_ctx, shared_decisions, shared_pseudo = self._plan_shared(
            inventory, selected, version, actor, run_number
        )

        plan = PlanResult(
            plan_id="",
            inventory_id=inventory.inventory_id,
            target_version=version,
            target_digest=target_digest,
            shared_decisions=shared_decisions,
            filtered_directories=filtered,
            source_digest=inventory.source_provenance.get("digest"),
        )

        for dir_obs in selected:
            dp = self._plan_directory(
                inventory, dir_obs, version, target_digest, run_number, shared_ctx
            )
            for shared_id in sorted(dir_obs.shared_deps):
                ctx = shared_ctx.get(shared_id)
                if not ctx:
                    continue
                dp.shared_consumers.extend(ctx["consumers"])
                if ctx["mode"] == "global":
                    dp.dependency_groups.append(f"shared:{shared_id}")
                    if dp.shared_mode is None:
                        dp.shared_mode = "global_shared"
                elif dir_obs.directory_id in ctx["local"]:
                    dp.dependency_groups.append(
                        f"local:{dir_obs.project_id}:{shared_id}"
                    )
                    dp.shared_mode = "local_copy"
                else:
                    dp.shared_mode = "blocked"
                    dp.blockers.append(
                        Blocker(
                            directory_id=dir_obs.directory_id,
                            code=BLOCKER_SHARED_UNSUPPORTED,
                            message=(
                                f"shared template {shared_id} cannot update global and "
                                "project has no local versioned binding capability"
                            ),
                            detail={
                                "shared_id": shared_id,
                                "reason": ctx["reason"],
                                "consumers": ctx["consumers"],
                            },
                            next_action="enable_local_template_binding_or_owner_decision",
                        )
                    )
                    dp.operations = []
                    dp.expected_write_set = []
                    dp.backup_location = None
                    dp.recovery_point = None
            plan.directories[dp.directory_id] = dp

        for pseudo in shared_pseudo:
            plan.directories[pseudo.directory_id] = pseudo

        groups: dict[str, set[str]] = {}
        for dp in plan.directories.values():
            for group_id in dp.dependency_groups:
                groups.setdefault(group_id, set()).add(dp.directory_id)
        plan.dependency_groups = {g: sorted(v) for g, v in sorted(groups.items())}

        plan.ignored_history = self._collect_ignored_history(inventory, selected)
        plan.input_gaps = [
            gap
            for dp in plan.directories.values()
            for gap in dp.input_gaps
        ]

        manifest_payload: dict[str, Any] = {}
        for dir_id, dp in sorted(plan.directories.items()):
            manifest_payload[dir_id] = {
                "identity": {
                    "root": dp.root,
                    "role": dp.role,
                    "host": dp.host,
                    "project_id": dp.project_id,
                    "project_kind": dp.project_kind,
                    "from_version": dp.from_version,
                    "target_version": dp.target_version,
                    "binding_target": dp.binding_target,
                },
                "managed": dp.original_manifest,
                "assets": {
                    asset.path: {
                        "kind": asset.kind,
                        "exists": asset.exists,
                        "digest": asset.digest,
                        "location": asset.location,
                    }
                    for asset in dp.business_assets
                },
            }
        plan.expected_manifest_digest = object_digest(manifest_payload)
        plan.input_gaps = sorted(
            plan.input_gaps, key=lambda g: (g.directory_id, g.item_id, g.input_id)
        )
        plan.plan_id = compute_plan_id(plan.to_dict(include_plan_id=False))
        self._plans[plan.plan_id] = plan
        return plan


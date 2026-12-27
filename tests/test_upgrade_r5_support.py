"""Shared fixtures and helpers for R5 Upgrade isolated tests."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any

from meta_flow.upgrade_r5 import Actor, ManifestRegistry, RevertCompatibility, builtin_registry
from meta_flow.upgrade_r5.digest import digest_bytes
from meta_flow.upgrade_r5.fsops import default_write_probe
from meta_flow.upgrade_r5.models import (
    TARGET_VERSION,
    AssetRoot,
    BusinessAssetRecord,
    Inventory,
    InventoryDirectory,
    InventoryEntryRecord,
    OpenItem,
    SharedConsumer,
)
from meta_flow.upgrade_r5.upgrade import UpgradeService

BASE_DOCS: dict[str, str] = {
    "docs/architecture/ARCH-001.md": "# 架构\n\n见 [ADR](../adr/ADR-001.md)。\n",
    "docs/design/DESIGN-001.md": "# 设计\n\n关联 [SPEC](../specs/SPEC-001.md)。\n",
    "docs/adr/ADR-001.md": "# ADR-001\n\n决定：本地优先。\n",
    "docs/specs/SPEC-001.md": "# SPEC-001\n\n规格正文 v1。\n",
    "docs/interfaces/API-001.md": "# API-001\n\n接口契约 v1。\n",
    "docs/ops/RUNBOOK-001.md": "# RUNBOOK-001\n\n运维步骤 v1。\n",
    "docs/custom/NOTES.md": "# 自定义长期文档\n\n用户补充。\n",
}


class PowerLoss(BaseException):
    """Simulated abrupt power loss (bypasses normal Exception handling)."""


class FaultRecorder:
    def __init__(
        self,
        *,
        crash_steps: tuple[str, ...] = (),
        crash_after_replace_count: int | None = None,
        crash_op_id: str | None = None,
    ):
        self.crash_steps = set(crash_steps)
        self.crash_after_replace_count = crash_after_replace_count
        self.crash_op_id = crash_op_id
        self.calls: list[tuple[str, str]] = []
        self._replace_count = 0

    def __call__(self, step: str, info: dict[str, Any]) -> None:
        op_id = info.get("op_id", "")
        self.calls.append((step, op_id))
        if self.crash_op_id is not None and op_id != self.crash_op_id:
            return
        if step == "after_replace":
            self._replace_count += 1
            if (
                self.crash_after_replace_count is not None
                and self._replace_count == self.crash_after_replace_count
            ):
                raise PowerLoss(
                    f"power loss after replace #{self._replace_count} on {op_id}"
                )
        if step in self.crash_steps:
            raise PowerLoss(f"power loss at {step} on {op_id}")


def make_actor(
    *,
    role: str = "maintainer",
    project_id: str = "meta-flow",
    project_kind: str = "meta-flow",
    session_id: str = "session-apply-1",
    host: str = "claude-code",
    can_write_global: bool = False,
) -> Actor:
    return Actor(
        role=role,
        project_id=project_id,
        project_kind=project_kind,
        session_id=session_id,
        host=host,
        can_write_global=can_write_global,
    )


def write_file(path: Path, content: bytes | str, mode: int = 0o644) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = content.encode("utf-8") if isinstance(content, str) else content
    path.write_bytes(data)
    os.chmod(path, mode)
    return path


def install_files(root: Path, manifest: dict[str, Any]) -> None:
    for rel, spec in sorted(manifest.items()):
        write_file(root / rel, spec.content, spec.mode)


def snapshot(root: Path) -> dict[str, Any]:
    files: dict[str, dict[str, Any]] = {}
    dirs: list[str] = []
    if not root.exists():
        return {"files": files, "dirs": dirs}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        base = Path(dirpath)
        for name in dirnames:
            path = base / name
            if not path.is_symlink():
                dirs.append(path.relative_to(root).as_posix())
        for name in sorted(filenames):
            path = base / name
            if path.is_symlink():
                continue
            st = path.lstat()
            files[path.relative_to(root).as_posix()] = {
                "digest": digest_bytes(path.read_bytes()),
                "mode": stat.S_IMODE(st.st_mode),
                "size": st.st_size,
            }
    return {"files": files, "dirs": sorted(dirs)}


def snapshot_files(root: Path) -> dict[str, str]:
    return {k: v["digest"] for k, v in snapshot(root)["files"].items()}


def setup_business_docs(root: Path) -> tuple[list[AssetRoot], dict[str, BusinessAssetRecord]]:
    for rel, content in BASE_DOCS.items():
        write_file(root / rel, content)
    roots = [AssetRoot("docs", "mixed")]
    records: dict[str, BusinessAssetRecord] = {}
    kind_map = {
        "architecture": "architecture",
        "design": "design",
        "adr": "adr",
        "specs": "spec",
        "interfaces": "interface",
        "ops": "ops",
        "custom": "other",
    }
    for rel in BASE_DOCS:
        parts = rel.split("/")
        kind = kind_map.get(parts[1], "other")
        records[rel] = BusinessAssetRecord(
            path=rel,
            kind=kind,
            digest=digest_bytes((root / rel).read_bytes()),
            exists=True,
        )
    return roots, records


def make_directory(
    tmp_path: Path,
    *,
    directory_id: str,
    registry: ManifestRegistry | None = None,
    role: str = "worker",
    host: str = "claude-code",
    project_kind: str = "meta-flow",
    project_id: str = "meta-flow",
    installed_version: str | None = "1.3.8",
    root_name: str | None = None,
    install_baseline: bool = True,
    with_business_docs: bool = True,
    capability: bool = False,
    shared_deps: list[str] | None = None,
    conclusion: str | None = None,
    binding_ok: bool = True,
    binding_target: str | None = None,
    load_status: str = "observed",
    entries_override: dict[str, InventoryEntryRecord] | None = None,
    asset_roots: list[AssetRoot] | None = None,
    asset_records: dict[str, BusinessAssetRecord] | None = None,
    open_items: list[OpenItem] | None = None,
    historical_artifacts: list[str] | None = None,
    dependency_group: str | None = None,
) -> InventoryDirectory:
    registry = registry or builtin_registry()
    root = tmp_path / (root_name or f"dir-{directory_id}") / directory_id
    root.mkdir(parents=True, exist_ok=True)
    if install_baseline and installed_version is not None:
        manifest = registry.target_manifest(
            installed_version, role, host, project_kind, project_id
        )
        install_files(root, manifest)
    if with_business_docs:
        roots, records = setup_business_docs(root)
        if asset_roots is None:
            asset_roots = roots
        if asset_records is None:
            asset_records = records
    entries: dict[str, InventoryEntryRecord] = {}
    if entries_override is not None:
        entries = dict(entries_override)
    elif installed_version is not None:
        manifest = registry.target_manifest(
            installed_version, role, host, project_kind, project_id
        )
        for path, spec in manifest.items():
            entries[path] = InventoryEntryRecord(
                path=path,
                kind=spec.kind,
                policy=spec.policy,
                baseline_version=installed_version,
                load_status="observed",
            )
    return InventoryDirectory(
        directory_id=directory_id,
        root=str(root),
        role=role,
        host=host,
        project_id=project_id,
        project_kind=project_kind,
        installed_version=installed_version,
        conclusion=conclusion,
        binding_ok=binding_ok,
        binding_target=binding_target,
        capabilities={"local_template_binding": capability},
        load_status=load_status,
        entries=entries,
        shared_deps=list(shared_deps or []),
        asset_roots=list(asset_roots or []),
        asset_records=dict(asset_records or {}),
        open_items=list(open_items or []),
        historical_artifacts=list(historical_artifacts or []),
        dependency_group=dependency_group,
    )


def make_inventory(
    inventory_id: str,
    directories: list[InventoryDirectory],
    *,
    shared_root: Path | None = None,
    shared_consumers: dict[str, list[SharedConsumer]] | None = None,
    machine_alias: str = "machine-local",
) -> Inventory:
    return Inventory(
        inventory_id=inventory_id,
        directories={d.directory_id: d for d in directories},
        machine_alias=machine_alias,
        shared_root=str(shared_root) if shared_root is not None else None,
        shared_consumers=dict(shared_consumers or {}),
    )


def make_shared_root(
    tmp_path: Path,
    version: str = "1.3.8",
    registry: ManifestRegistry | None = None,
) -> Path:
    registry = registry or builtin_registry()
    root = tmp_path / "global-templates"
    root.mkdir(parents=True, exist_ok=True)
    for _shared_id, specs in registry.shared_manifest(version).items():
        for spec in specs:
            write_file(root / spec.path, spec.content, spec.mode)
    return root


def make_service(
    tmp_path: Path,
    registry: ManifestRegistry | None = None,
    *,
    state_name: str = "state",
    **kwargs: Any,
) -> UpgradeService:
    return UpgradeService(
        state_dir=tmp_path / state_name,
        registry=registry or builtin_registry(),
        **kwargs,
    )


def make_readonly_probe(readonly_roots: list[Path]):
    def probe(path: Path, is_dir: bool) -> bool:
        resolved = path.resolve(strict=False)
        for root in readonly_roots:
            root_resolved = root.resolve(strict=False)
            if resolved == root_resolved or root_resolved in resolved.parents:
                return False
        return default_write_probe(path, is_dir=is_dir)

    return probe


def customise_user_section(path: Path, new_text: str) -> None:
    text = path.read_text(encoding="utf-8")
    marker_start = "<!-- mf:user:start id=custom -->\n"
    marker_end = "<!-- mf:user:end id=custom -->"
    start = text.index(marker_start) + len(marker_start)
    end = text.index(marker_end)
    updated = text[:start] + new_text + ("\n" if not new_text.endswith("\n") else "") + text[end:]
    path.write_text(updated, encoding="utf-8")


def customise_managed_section(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def append_user_text(path: Path, addition: str) -> None:
    text = path.read_text(encoding="utf-8")
    path.write_text(text + addition, encoding="utf-8")


def expected_target_manifest(
    registry: ManifestRegistry,
    role: str,
    host: str,
    project_kind: str,
    project_id: str,
    version: str = TARGET_VERSION,
) -> dict[str, Any]:
    return registry.target_manifest(version, role, host, project_kind, project_id)


def host_session_evidence(
    service: UpgradeService,
    run_id: str,
    new_session_id: str,
    versions: dict[str, str | None],
) -> dict[str, dict[str, Any]]:
    """Build structured new-session actual-load evidence from a run ledger.

    This is an isolated test fixture for the documented ``ReloadEvidence``
    mapping shape; HostAdapter BindResult integration is exercised separately
    in ``test_upgrade_r5_integration_r5.py``.
    """
    ledger = service.state.read_ledger(run_id)
    dirs = ledger.get("directories", {})
    evidence: dict[str, dict[str, Any]] = {}
    for dir_id, version in versions.items():
        ctx = dirs.get(dir_id)
        if ctx is None:
            continue
        ops = [
            op["path"]
            for op in ledger.get("operations", [])
            if op.get("directory_id") == dir_id and op.get("path")
        ]
        entry_path = ops[0] if ops else ".meta-flow/install.yaml"
        host = ctx.get("host") or "claude-code"
        absent = version in (None, "absent")
        def session_start(
            current_host: str,
            session_id: str,
            role: Any,
            project_id: Any,
        ) -> dict[str, Any]:
            return {
                "verified": True,
                "source": "session-start",
                "session_id": session_id,
                "role": role,
                "host": current_host,
                "project_id": project_id,
            }

        if host == "both":
            host_items: dict[str, dict[str, Any]] = {}
            for current_host in ("claude-code", "codex"):
                if current_host == "claude-code":
                    session_id = new_session_id
                    candidates = [
                        path
                        for path in ops
                        if path.startswith(".claude/agents/")
                        or path == "CLAUDE.md"
                    ]
                else:
                    session_id = f"{new_session_id}-codex-{len(evidence)}"
                    candidates = [
                        path
                        for path in ops
                        if path in {"AGENTS.md", ".codex/hooks.json"}
                    ]
                host_entry = candidates[0] if candidates else entry_path
                host_items[current_host] = {
                    "source": "host_session",
                    "project_id": ctx.get("project_id"),
                    "role": ctx.get("role"),
                    "host": current_host,
                    "root": ctx.get("root"),
                    "session_id": session_id,
                    "observed_version": None if absent else version,
                    "absent": absent,
                    "entries": []
                    if absent
                    else [
                        {
                            "path": host_entry,
                            "load": "actual",
                            "rule_version": version,
                        }
                    ],
                    "session_start": session_start(
                        current_host,
                        session_id,
                        ctx.get("role"),
                        ctx.get("project_id"),
                    ),
                    "actual_load_verified": True,
                    "evidence_level": "isolated",
                }
            evidence[dir_id] = {
                "source": "host_session",
                "hosts": host_items,
            }
            continue
        evidence[dir_id] = {
            "source": "host_session",
            "project_id": ctx.get("project_id"),
            "role": ctx.get("role"),
            "host": host,
            "root": ctx.get("root"),
            "session_id": new_session_id,
            "observed_version": None if absent else version,
            "absent": absent,
            "entries": []
            if absent
            else [{"path": entry_path, "load": "actual", "rule_version": version}],
            "session_start": session_start(
                host, new_session_id, ctx.get("role"), ctx.get("project_id")
            ),
            "actual_load_verified": True,
            "evidence_level": "isolated",
        }
    return evidence


class StoreDouble:
    def __init__(self, compatibility: RevertCompatibility | None = None):
        self.compatibility = compatibility or RevertCompatibility()
        self.calls: list[str] = []

    def revert_compatibility(self, *, run_id: str, ledger: dict[str, Any]) -> RevertCompatibility:
        self.calls.append(run_id)
        assert ledger["run_id"] == run_id
        return self.compatibility


class RecordingSpaceProbe:
    def __init__(self, allow: bool = True):
        self.allow = allow
        self.calls: list[int] = []

    def __call__(self, path: Path, needed: int) -> bool:
        del path
        self.calls.append(needed)
        return self.allow

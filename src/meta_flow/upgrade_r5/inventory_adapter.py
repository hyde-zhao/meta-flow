"""Adapter from SP-07 Inventory observation records to normalized upgrade input.

The normalized input follows the SP-07 conventions: stable project IDs and
relative paths, explicit confidence/load evidence (observed/static/missing/
mismatch/stale/unproven), sanitized reports without hidden credentials, and a
local binding resolver that never copies absolute directories from machine A.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import errors
from .digest import object_digest
from .errors import UpgradeError
from .fsops import path_identity, validate_identifier, validate_rel_path
from .models import (
    AssetRoot,
    Blocker,
    BusinessAssetRecord,
    Inventory,
    InventoryDirectory,
    InventoryEntryRecord,
    OpenItem,
    RequiredInput,
    SharedConsumer,
)


def conclusion_blocker(obs: InventoryDirectory) -> Blocker | None:
    """Keep explicit inventory decisions separate from version path checks."""
    if obs.conclusion == "needs_migration":
        return Blocker(
            obs.directory_id, errors.BLOCKER_NEEDS_MIGRATION,
            "inventory conclusion requires migration",
            detail={"conclusion": obs.conclusion, "installed_version": obs.installed_version},
            next_action="migrate_then_replan",
        )
    if obs.conclusion == "unknown":
        return Blocker(
            obs.directory_id, errors.BLOCKER_UNKNOWN_STATE,
            "inventory conclusion is unknown; collect evidence first",
            detail={"conclusion": obs.conclusion},
            next_action="collect_inventory_evidence",
        )
    if obs.conclusion == "conflict":
        return Blocker(
            obs.directory_id, "INVENTORY_CONFLICT",
            "inventory reported a conflict; rebind and re-inventory",
            detail={"conclusion": obs.conclusion, "binding_target": obs.binding_target},
            next_action="resolve_inventory_conflict",
        )
    return None


def load_blockers(obs: InventoryDirectory) -> Iterator[Blocker]:
    """Plan reports every failure. A live recheck can stop at the first."""
    if obs.load_status == "mismatch":
        yield Blocker(
            obs.directory_id, errors.BLOCKER_LOAD_MISMATCH,
            "actual loaded path does not match installed entry",
            detail={"load_status": obs.load_status},
            next_action="rebind_and_retest",
        )
    elif obs.load_status in ("unproven", "stale"):
        yield Blocker(
            obs.directory_id, errors.BLOCKER_UNPROVEN_LOAD,
            "effective load could not be proven",
            detail={"load_status": obs.load_status},
            next_action="collect_load_evidence",
        )
    for entry in obs.entries.values():
        if entry.load_status == "mismatch" or (
            entry.loaded_path is not None and entry.loaded_path != entry.path
        ):
            yield Blocker(
                obs.directory_id, errors.BLOCKER_LOAD_MISMATCH,
                f"entry {entry.path} actually loads another path",
                detail={"path": entry.path, "loaded_path": entry.loaded_path,
                        "load_status": entry.load_status},
                next_action="rebind_and_retest",
            )
        elif entry.load_status in ("unproven", "stale"):
            yield Blocker(
                obs.directory_id, errors.BLOCKER_UNPROVEN_LOAD,
                f"entry {entry.path} has unproven load status",
                detail={"path": entry.path, "load_status": entry.load_status},
                next_action="collect_load_evidence",
            )


def validate_inventory(inventory: Inventory) -> Inventory:
    """Fail-closed validation of identifiers that enter local state paths."""
    for key, dir_obs in inventory.directories.items():
        validate_identifier(key, kind="directory_id")
        validate_identifier(dir_obs.directory_id, kind="directory_id")
        if key != dir_obs.directory_id:
            raise UpgradeError(
                "INVALID_INVENTORY",
                f"directory key {key!r} does not match directory_id {dir_obs.directory_id!r}",
                {"key": key, "directory_id": dir_obs.directory_id},
            )
        for shared_id in dir_obs.shared_deps:
            validate_identifier(shared_id, kind="shared_id")
        for entry in dir_obs.entries.values():
            if entry.shared_id is not None:
                validate_identifier(entry.shared_id, kind="shared_id")
    for shared_id in inventory.shared_consumers:
        validate_identifier(shared_id, kind="shared_id")
    return inventory


def _pick(data: Mapping[str, Any], camel: str, snake: str, default: Any = None) -> Any:
    if camel in data:
        return data[camel]
    if snake in data:
        return data[snake]
    return default


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def normalize_observation(
    record: Mapping[str, Any],
    *,
    root_resolver: Callable[[Mapping[str, Any]], str] | None = None,
) -> Inventory:
    inventory_id = _pick(record, "inventoryId", "inventory_id")
    if not inventory_id:
        raise UpgradeError("INVALID_INVENTORY", "observation missing inventoryId")
    machine_alias = _pick(record, "machineAlias", "machine_alias", "machine-local")
    shared_root = _pick(record, "sharedRoot", "shared_root")

    raw_dirs = _pick(record, "directories", "directories", [])
    dir_items: list[tuple[str, Mapping[str, Any]]] = []
    if isinstance(raw_dirs, Mapping):
        for key, value in raw_dirs.items():
            dir_items.append((str(key), value))
    else:
        for value in _as_list(raw_dirs):
            if not isinstance(value, Mapping):
                raise UpgradeError("INVALID_INVENTORY", "directory record must be a mapping")
            dir_id = _pick(value, "directoryId", "directory_id")
            if not dir_id:
                raise UpgradeError("INVALID_INVENTORY", "directory missing directoryId")
            dir_items.append((str(dir_id), value))

    directories: dict[str, InventoryDirectory] = {}
    for fallback_id, raw in dir_items:
        raw = dict(raw)
        directory_id = str(_pick(raw, "directoryId", "directory_id", fallback_id))
        validate_identifier(directory_id, kind="directory_id")
        binding = raw.get("binding") if isinstance(raw.get("binding"), Mapping) else {}
        binding_ok = _pick(raw, "bindingOk", "binding_ok", binding.get("ok", True))
        binding_target = _pick(
            raw, "bindingTarget", "binding_target", binding.get("target")
        )
        root = raw.get("root") or binding.get("localRoot") or binding.get("local_root")
        project_id = _pick(raw, "projectId", "project_id", "unknown")
        install_scope = _pick(raw, "installScope", "install_scope", "subproject")
        if not root:
            if root_resolver is None:
                raise UpgradeError(
                    "INVALID_INVENTORY",
                    f"directory {directory_id} has no local root binding",
                    {"directory_id": directory_id, "project_id": project_id},
                )
            root = root_resolver(
                {
                    "directory_id": directory_id,
                    "project_id": project_id,
                    "install_scope": install_scope,
                    "role": _pick(raw, "role", "role"),
                }
            )

        entries: dict[str, InventoryEntryRecord] = {}
        raw_entries = _pick(raw, "entries", "entries", {})
        if isinstance(raw_entries, Mapping):
            entry_iter = list(raw_entries.items())
        else:
            entry_iter = []
            for entry in _as_list(raw_entries):
                if isinstance(entry, Mapping):
                    path = _pick(entry, "path", "path")
                    if path:
                        entry_iter.append((str(path), entry))
        for path_key, entry in entry_iter:
            if not isinstance(entry, Mapping):
                continue
            path = str(_pick(entry, "path", "path", path_key))
            entries[path] = InventoryEntryRecord(
                path=path,
                kind=str(_pick(entry, "kind", "kind", "managed")),
                policy=str(_pick(entry, "policy", "policy", "managed")),
                baseline_version=_pick(entry, "baselineVersion", "baseline_version"),
                load_status=str(
                    _pick(entry, "loadStatus", "load_status", "observed")
                ),
                loaded_path=_pick(entry, "loadedPath", "loaded_path"),
                shared_id=_pick(entry, "sharedId", "shared_id"),
                observed_path=_pick(entry, "observedPath", "observed_path", path),
            )

        asset_roots: list[AssetRoot] = []
        for asset_root in _as_list(_pick(raw, "assetRoots", "asset_roots", [])):
            if isinstance(asset_root, str):
                asset_roots.append(AssetRoot(asset_root))
            elif isinstance(asset_root, Mapping):
                path = _pick(asset_root, "path", "path")
                if path:
                    asset_roots.append(
                        AssetRoot(str(path), str(_pick(asset_root, "kind", "kind", "mixed")))
                    )

        asset_records: dict[str, BusinessAssetRecord] = {}
        for asset in _as_list(
            _pick(raw, "assets", "assets", _pick(raw, "assetRecords", "asset_records", []))
        ):
            if not isinstance(asset, Mapping):
                continue
            path = _pick(asset, "path", "path")
            if not path:
                continue
            asset_records[str(path)] = BusinessAssetRecord(
                path=str(path),
                kind=str(_pick(asset, "kind", "kind", "other")),
                digest=_pick(asset, "digest", "digest"),
                exists=bool(_pick(asset, "exists", "exists", True)),
            )

        open_items: list[OpenItem] = []
        for item in _as_list(_pick(raw, "openItems", "open_items", [])):
            if not isinstance(item, Mapping):
                continue
            required = []
            for req in _as_list(_pick(item, "requiredInputs", "required_inputs", [])):
                if isinstance(req, Mapping):
                    required.append(
                        RequiredInput(
                            input_id=str(_pick(req, "inputId", "input_id", "")),
                            present=bool(req.get("present", False)),
                            owner=str(req.get("owner", "")),
                            revalidate=str(req.get("revalidate", "")),
                        )
                    )
            open_items.append(
                OpenItem(
                    item_id=str(_pick(item, "itemId", "item_id", "")),
                    title=str(_pick(item, "title", "title", "")),
                    required_inputs=tuple(required),
                )
            )

        capabilities = dict(raw.get("capabilities", {}) or {})
        if _pick(raw, "canBindLocalTemplate", "can_bind_local_template") is not None:
            capabilities["local_template_binding"] = bool(
                _pick(raw, "canBindLocalTemplate", "can_bind_local_template")
            )

        directories[directory_id] = InventoryDirectory(
            directory_id=directory_id,
            root=str(root),
            role=str(_pick(raw, "role", "role", "worker")),
            host=str(_pick(raw, "host", "host", "both")),
            project_id=str(project_id),
            project_kind=str(_pick(raw, "projectKind", "project_kind", "meta-flow")),
            install_scope=str(install_scope),
            installed_version=_pick(raw, "installedVersion", "installed_version"),
            conclusion=_pick(raw, "conclusion", "conclusion"),
            binding_ok=bool(binding_ok),
            binding_target=binding_target,
            capabilities=capabilities,
            load_status=str(_pick(raw, "loadStatus", "load_status", "observed")),
            entries=entries,
            shared_deps=[
                str(x) for x in _as_list(_pick(raw, "sharedDeps", "shared_deps", []))
            ],
            asset_roots=asset_roots,
            asset_records=asset_records,
            open_items=open_items,
            historical_artifacts=[
                str(x)
                for x in _as_list(
                    _pick(raw, "historicalArtifacts", "historical_artifacts", [])
                )
            ],
            dependency_group=_pick(raw, "dependencyGroup", "dependency_group"),
        )

    shared_consumers: dict[str, list[SharedConsumer]] = {}
    raw_consumers = _pick(record, "sharedConsumers", "shared_consumers", {}) or {}
    if isinstance(raw_consumers, Mapping):
        for shared_id, consumers in raw_consumers.items():
            validate_identifier(str(shared_id), kind="shared_id")
            parsed: list[SharedConsumer] = []
            for consumer in _as_list(consumers):
                if isinstance(consumer, Mapping):
                    parsed.append(
                        SharedConsumer(
                            project_id=str(_pick(consumer, "projectId", "project_id", "")),
                            installed_version=_pick(
                                consumer, "installedVersion", "installed_version"
                            ),
                            status=str(_pick(consumer, "status", "status", "observed")),
                            target_compatible=bool(
                                _pick(
                                    consumer,
                                    "targetCompatible",
                                    "target_compatible",
                                    False,
                                )
                            ),
                        )
                    )
            shared_consumers[str(shared_id)] = parsed

    confidence = _pick(record, "sourceConfidence", "source_confidence", {}) or {}
    provenance = _pick(record, "sourceProvenance", "source_provenance", {}) or {}
    inventory = Inventory(
        inventory_id=str(inventory_id),
        machine_alias=str(machine_alias),
        shared_root=str(shared_root) if shared_root else None,
        directories=directories,
        shared_consumers=shared_consumers,
        source_confidence={str(k): str(v) for k, v in confidence.items()},
        source_provenance=dict(provenance) if isinstance(provenance, Mapping) else {},
    )
    return validate_inventory(inventory)


# ---------------------------------------------------------------------------
# Real InventoryReport / CompareReport adapter (CHG-0044)
# ---------------------------------------------------------------------------

INVENTORY_SCHEMA = "r5-inventory-1"
COMPARE_SCHEMA = "r5-inventory-compare-1"
CONCLUSION_MAP = {
    "direct_upgrade": "direct",
    "migration_required": "needs_migration",
    "satisfied": "satisfied",
    "conflict": "conflict",
    "unknown": "unknown",
}
COMPARE_PRECEDENCE = (
    "conflict",
    "unknown",
    "migration_required",
    "direct_upgrade",
    "satisfied",
)
IDENTITY_FINDING_CODES = {
    "binding_mismatch",
    "command_package_mismatch",
    "anchor_stale",
    "anchor_mismatch",
    "anchor_old_path",
    "parent_entry_shadowing",
    "entry_wrong_role",
    "template_digest_mismatch",
    "read_only_violation",
}
ENTRY_IDENTITY_FINDINGS = {"entry_wrong_role", "parent_entry_shadowing"}
ENTRY_BLOCKING_FINDINGS = {
    "entry_wrong_role",
    "entry_unreadable",
    "entry_role_unproven",
    "entry_rule_version_missing",
    "parent_entry_shadowing",
}
LOAD_RANK = {
    "observed": 0,
    "static": 1,
    "missing": 2,
    "stale": 3,
    "unproven": 4,
    "mismatch": 5,
}
KNOWN_ROLES = {"manager", "designer", "worker", "maintainer"}
KNOWN_HOSTS = {"claude-code", "codex"}


def _plain(value: Any) -> Any:
    if hasattr(value, "to_dict") and callable(value.to_dict):
        value = value.to_dict()
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def is_inventory_report(value: Any) -> bool:
    plain = _plain(value)
    return isinstance(plain, Mapping) and plain.get("schema_version") == INVENTORY_SCHEMA


def is_compare_report(value: Any) -> bool:
    plain = _plain(value)
    return isinstance(plain, Mapping) and plain.get("schema_version") == COMPARE_SCHEMA


def _normalize_rel_path(value: Any, *, field: str) -> str:
    if value is None:
        raise UpgradeError("INVALID_INVENTORY", f"missing {field}")
    text = str(value).strip()
    if text in ("", "."):
        return "."
    if text.startswith("/") or "\\" in text or "\x00" in text:
        raise UpgradeError(
            "INVALID_INVENTORY", f"{field} must be a relative POSIX path", {"value": text}
        )
    parts = text.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise UpgradeError(
            "INVALID_INVENTORY",
            f"{field} contains empty, '.' or '..' component",
            {"value": text},
        )
    return "/".join(parts)


def derive_directory_id(project_id: str, relative_path: str) -> str:
    """Stable directory ID derived from explicit project binding + relative path."""
    validate_identifier(project_id, kind="project_id")
    rel = _normalize_rel_path(relative_path, field="relative_path")
    slug = "root" if rel == "." else rel.lstrip(".").replace("/", ".")
    if not slug:
        raise UpgradeError("INVALID_INVENTORY", "directory_id cannot be derived from empty path")
    return validate_identifier(f"{project_id}:{slug}", kind="directory_id")


def _parse_ts(value: Any, *, field: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise UpgradeError(
            "INPUT_GAP", f"inventory {field} missing; freshness cannot be verified"
        )
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise UpgradeError("INVALID_INVENTORY", f"invalid {field}: {value!r}") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _worst_load(statuses: list[str]) -> str:
    if not statuses:
        return "observed"
    valid = [s if s in LOAD_RANK else "unproven" for s in statuses]
    return max(valid, key=lambda s: LOAD_RANK[s])


def _entry_load_status(entry: Mapping[str, Any]) -> tuple[str, str | None]:
    loaded_from = entry.get("loaded_from") or entry.get("loadedFrom")
    loaded_from = str(loaded_from) if loaded_from else None
    if not entry.get("present", False):
        return "missing", None
    confidence = str(entry.get("confidence") or "unproven")
    findings = {str(code) for code in entry.get("findings") or []}
    if confidence == "mismatched" or "entry_wrong_role" in findings:
        return "mismatch", loaded_from
    if (
        confidence == "stale_copy"
        or bool(entry.get("old_copy"))
        or findings & {"entry_old_copy", "entry_manifest_mismatch"}
    ):
        return ("mismatch", loaded_from) if loaded_from else ("stale", None)
    if findings & ENTRY_BLOCKING_FINDINGS:
        return "unproven", None
    if entry.get("legacy_pending_upgrade") and confidence != "mismatched":
        # Real 1.3.8 entries are present with a verified role but no rule
        # version yet; they are the proven legacy baseline (T033), not an
        # unproven current load.  Identity/binding still requires a fresh
        # session anchor and the upgrade replaces the legacy rules.
        return "static", loaded_from
    if confidence in ("observed", "static"):
        return confidence, None
    if confidence == "missing":
        return "missing", None
    return "unproven", None


def _derive_entry_rel_path(
    raw_path: Any, rel_path: str, workspace_prefix: str | None
) -> str | None:
    if not isinstance(raw_path, str) or not raw_path:
        return None
    if raw_path.startswith("/") or "\\" in raw_path or "\x00" in raw_path:
        return None
    if rel_path == ".":
        if workspace_prefix is None:
            return None
        if workspace_prefix == "":
            tail = raw_path
        elif raw_path.startswith(workspace_prefix + "/"):
            tail = raw_path[len(workspace_prefix) + 1:]
        else:
            return None
    else:
        expected_prefix = (
            f"{workspace_prefix}/{rel_path}/" if workspace_prefix else f"{rel_path}/"
        )
        if raw_path.startswith(expected_prefix):
            tail = raw_path[len(expected_prefix):]
        elif raw_path.startswith(rel_path + "/"):
            tail = raw_path[len(rel_path) + 1:]
        else:
            return None
    try:
        return validate_rel_path(tail, label="entry")
    except Exception:  # noqa: BLE001 - unsafe/unparseable entry path is unresolved
        return None


def _derive_workspace_prefix(
    dirs_plain: list[Mapping[str, Any]], explicit: str | None
) -> str | None:
    if explicit is not None:
        return explicit
    prefixes: set[str] = set()
    for directory in dirs_plain:
        rel = str(directory.get("relative_path") or ".")
        if rel == ".":
            continue
        paths = [str(e.get("path") or "") for e in directory.get("entries") or []
                 if isinstance(e, Mapping)]
        anchor = directory.get("anchor")
        if isinstance(anchor, Mapping) and anchor.get("path"):
            paths.append(str(anchor.get("path")))
        for path in paths:
            if not path:
                continue
            marker = f"/{rel}/"
            if path.startswith(rel + "/"):
                prefixes.add("")
            elif marker in path:
                prefixes.add(path[: path.rfind(marker)])
    if "" in prefixes:
        return ""
    if len(prefixes) == 1:
        return next(iter(prefixes))
    return None


def _normalize_workspace_rel(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if text in ("", "."):
        return ""
    return _normalize_rel_path(text, field="workspace_rel")


def _binding_top_options(mapping: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    remaining = dict(mapping)
    top: dict[str, Any] = {}
    for key, target in (
        ("workspace_rel", "workspace_rel"),
        ("workspaceRel", "workspace_rel"),
        ("shared_root", "shared_root"),
        ("sharedRoot", "shared_root"),
        ("shared_consumers", "shared_consumers"),
        ("sharedConsumers", "shared_consumers"),
        ("project_id", "project_id"),
        ("projectId", "project_id"),
        ("project_binding", "project_binding"),
        ("projectBinding", "project_binding"),
    ):
        if key in remaining:
            top[target] = remaining.pop(key)
    return top, remaining


def _looks_like_single_binding(mapping: Mapping[str, Any]) -> bool:
    markers = {
        "root",
        "binding_ok",
        "bindingOk",
        "capabilities",
        "asset_roots",
        "assetRoots",
        "shared_deps",
        "sharedDeps",
    }
    return bool(set(mapping) & markers)


def _match_directory_selector(
    selector: Any, dirs_info: list[dict[str, Any]]
) -> dict[str, Any]:
    if not isinstance(selector, str) or not selector:
        raise UpgradeError("INVALID_INVENTORY", "binding selector must be a non-empty string")
    matches = [
        info for info in dirs_info
        if selector in (info["directory_id"], info["relative_path"], info["role"])
    ]
    if not matches:
        raise UpgradeError(
            "INPUT_GAP",
            f"binding selector {selector!r} does not match any inventory directory",
            {"selector": selector},
        )
    if len(matches) > 1:
        raise UpgradeError(
            "INVALID_INVENTORY",
            f"binding selector {selector!r} matches {len(matches)} directories; be explicit",
            {"selector": selector},
        )
    return matches[0]


def _normalize_binding(
    binding: Any, dirs_info: list[dict[str, Any]]
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    specs: dict[str, Any] = {}
    top: dict[str, Any] = {}
    issues: list[dict[str, Any]] = []
    if binding is None:
        return specs, top, issues
    if callable(binding):
        for info in dirs_info:
            try:
                resolved = binding(dict(info))
            except Exception as exc:  # noqa: BLE001 - resolver failure is fail-closed
                issues.append(
                    {
                        "directory_id": info["directory_id"],
                        "reason": f"binding_resolver_error: {exc}",
                    }
                )
                continue
            if resolved in (None, ""):
                continue
            specs[info["directory_id"]] = resolved
        return specs, top, issues
    mapping = _plain(binding)
    if not isinstance(mapping, Mapping):
        raise UpgradeError("INVALID_INVENTORY", "binding must be a mapping, callable or None")
    top, remaining = _binding_top_options(mapping)
    if "directories" in remaining:
        inner = remaining.pop("directories")
        if remaining:
            top.update(remaining)
        if isinstance(inner, Mapping):
            remaining = dict(inner)
            mapping_items: Any = remaining
        elif isinstance(inner, list):
            mapping_items = inner
        else:
            raise UpgradeError("INVALID_INVENTORY", "binding directories must be mapping or list")
    else:
        mapping_items = remaining
    if isinstance(mapping_items, list):
        for item in mapping_items:
            if not isinstance(item, Mapping):
                raise UpgradeError("INVALID_INVENTORY", "binding directory entry must be mapping")
            selector = (
                item.get("directory_id")
                or item.get("directoryId")
                or item.get("relative_path")
                or item.get("relativePath")
                or item.get("role")
            )
            info = _match_directory_selector(selector, dirs_info)
            if info["directory_id"] in specs:
                raise UpgradeError("INVALID_INVENTORY", "duplicate binding for directory")
            specs[info["directory_id"]] = dict(item)
        return specs, top, issues
    if not isinstance(mapping_items, Mapping):
        raise UpgradeError("INVALID_INVENTORY", "binding must provide directory selectors")
    if not mapping_items:
        return specs, top, issues
    if _looks_like_single_binding(mapping_items):
        if len(dirs_info) != 1:
            issues.append(
                {
                    "directory_id": None,
                    "reason": "binding_single_entry_ambiguous_for_multiple_directories",
                }
            )
            return specs, top, issues
        specs[dirs_info[0]["directory_id"]] = dict(mapping_items)
        return specs, top, issues
    for selector, value in mapping_items.items():
        info = _match_directory_selector(selector, dirs_info)
        if info["directory_id"] in specs:
            raise UpgradeError("INVALID_INVENTORY", "duplicate binding for directory")
        specs[info["directory_id"]] = value
    return specs, top, issues


def _parse_dir_binding(
    raw: Any, info: Mapping[str, Any], *, workspace_prefix: str | None
) -> dict[str, Any]:
    issues: list[str] = []
    if isinstance(raw, str):
        spec: dict[str, Any] = {"root": raw}
    elif isinstance(raw, Mapping):
        spec = dict(raw)
    else:
        return {
            "root": "",
            "issues": ["binding_invalid_type"],
            "binding_target": None,
            "capabilities": {},
            "asset_roots": [],
            "asset_records": {},
            "shared_deps": [],
            "dependency_group": None,
            "workspace_rel": None,
        }
    project_id = spec.get("project_id", spec.get("projectId"))
    if project_id is not None and str(project_id) != info["project_id"]:
        issues.append(f"binding_project_mismatch:{project_id}")
    role = spec.get("role")
    if role is not None and str(role).lower() != info["role"]:
        issues.append(f"binding_role_mismatch:{role}")
    rel = spec.get("relative_path", spec.get("relativePath"))
    if rel is not None:
        try:
            normalized_rel = _normalize_rel_path(rel, field="binding.relative_path")
        except UpgradeError:
            issues.append("binding_relative_path_invalid")
        else:
            if normalized_rel != info["relative_path"]:
                issues.append(f"binding_relative_path_mismatch:{normalized_rel}")
    host = spec.get("host")
    if host is not None:
        normalized_host = str(host).strip().lower()
        if normalized_host not in KNOWN_HOSTS:
            issues.append(f"binding_host_unknown:{host}")
        elif info["host"] != "both" and normalized_host != info["host"]:
            issues.append(f"binding_host_mismatch:{host}")
    root = ""
    root_raw = spec.get("root")
    if root_raw is None:
        issues.append("root_missing")
    elif not isinstance(root_raw, str) or not root_raw.strip():
        issues.append("root_invalid")
    else:
        root_text = root_raw.strip()
        if "\x00" in root_text or not Path(root_text).is_absolute():
            issues.append("root_not_explicit_absolute")
        else:
            root = str(Path(root_text))
    if spec.get("binding_ok", spec.get("bindingOk", True)) is not True:
        issues.append("binding_marked_invalid")
    capabilities = dict(spec.get("capabilities") or {})
    if "localTemplateBinding" in spec and "local_template_binding" not in capabilities:
        capabilities["local_template_binding"] = bool(spec["localTemplateBinding"])
    asset_roots: list[AssetRoot] = []
    for item in _as_list(spec.get("asset_roots", spec.get("assetRoots", []))):
        if isinstance(item, str):
            asset_roots.append(AssetRoot(item))
        elif isinstance(item, Mapping) and item.get("path"):
            asset_roots.append(AssetRoot(str(item["path"]), str(item.get("kind", "mixed"))))
    asset_records: dict[str, BusinessAssetRecord] = {}
    raw_assets = spec.get("asset_records", spec.get("assetRecords", spec.get("assets", [])))
    for item in _as_list(raw_assets):
        if not isinstance(item, Mapping) or not item.get("path"):
            continue
        asset_records[str(item["path"])] = BusinessAssetRecord(
            path=str(item["path"]),
            kind=str(item.get("kind", "other")),
            digest=item.get("digest"),
            exists=bool(item.get("exists", True)),
        )
    shared_deps: list[str] = []
    for item in _as_list(spec.get("shared_deps", spec.get("sharedDeps", []))):
        shared_deps.append(validate_identifier(str(item), kind="shared_id"))
    dep_group = spec.get("dependency_group", spec.get("dependencyGroup"))
    workspace_explicit = spec.get("workspace_rel", spec.get("workspaceRel"))
    workspace_explicit_flag = workspace_explicit is not None
    workspace = workspace_explicit
    if workspace is not None:
        try:
            workspace = _normalize_workspace_rel(workspace)
        except UpgradeError:
            issues.append("binding_workspace_rel_invalid")
            workspace = None
    else:
        workspace = workspace_prefix
    return {
        "root": root,
        "issues": issues,
        "binding_target": spec.get("target", spec.get("binding_target", spec.get("bindingTarget"))),
        "capabilities": capabilities,
        "asset_roots": asset_roots,
        "asset_records": asset_records,
        "shared_deps": shared_deps,
        "dependency_group": str(dep_group) if dep_group else None,
        "workspace_rel": workspace,
        "workspace_explicit": workspace_explicit_flag,
    }


def _parse_shared_consumers(
    raw: Any,
) -> dict[str, list[SharedConsumer]]:
    consumers: dict[str, list[SharedConsumer]] = {}
    if raw is None:
        return consumers
    if not isinstance(raw, Mapping):
        raise UpgradeError("INVALID_INVENTORY", "shared_consumers must be a mapping")
    for shared_id, items in raw.items():
        validate_identifier(str(shared_id), kind="shared_id")
        parsed: list[SharedConsumer] = []
        for consumer in _as_list(items):
            if not isinstance(consumer, Mapping):
                continue
            parsed.append(
                SharedConsumer(
                    project_id=str(
                        consumer.get("project_id", consumer.get("projectId", ""))
                    ),
                    installed_version=consumer.get(
                        "installed_version", consumer.get("installedVersion")
                    ),
                    status=str(consumer.get("status", "observed")),
                    target_compatible=bool(
                        consumer.get("target_compatible", consumer.get("targetCompatible", False))
                    ),
                )
            )
        consumers[str(shared_id)] = parsed
    return consumers


def _parse_compare_conclusion(
    compare_plain: Mapping[str, Any] | None,
    *,
    machine_alias: str,
    project_id: str,
    relative_path: str,
    role: str,
) -> dict[str, Any]:
    if compare_plain is None:
        return {
            "conclusion": "unknown",
            "basis": [],
            "gaps": [],
            "notes": [],
            "next_action": None,
            "reason": "compare_report_missing",
        }
    matches = []
    for item in compare_plain.get("conclusions") or []:
        if not isinstance(item, Mapping):
            continue
        if (
            str(item.get("machine_alias") or "") == machine_alias
            and str(item.get("project_id") or "") == project_id
            and str(item.get("directory") or "") == relative_path
            and str(item.get("role") or "") == role
        ):
            matches.append(item)
    if not matches:
        return {
            "conclusion": "unknown",
            "basis": [],
            "gaps": [],
            "notes": [],
            "next_action": None,
            "reason": "compare_conclusion_missing",
        }
    distinct = {str(item.get("conclusion") or "unknown") for item in matches}
    if len(distinct) > 1:
        conclusion_code = "conflict"
        reason = "compare_conclusion_inconsistent"
    else:
        conclusion_code = str(matches[0].get("conclusion") or "unknown")
        reason = ""
    if conclusion_code not in CONCLUSION_MAP:
        conclusion_code = "unknown"
        reason = reason or "compare_conclusion_unknown"
    basis = list(matches[0].get("basis") or [])
    return {
        "conclusion": CONCLUSION_MAP[conclusion_code],
        "compare_code": conclusion_code,
        "basis": basis,
        "gaps": list(matches[0].get("gaps") or []),
        "notes": list(matches[0].get("notes") or []),
        "next_action": matches[0].get("next_action"),
        "reason": reason,
    }


def from_inventory_report(
    report: Any,
    compare: Any | None = None,
    binding: Any | None = None,
    *,
    inventory_id: str | None = None,
    workspace_rel: str | None = None,
    root_resolver: Callable[[dict[str, Any]], Any] | None = None,
    now: datetime | str | None = None,
    max_age_seconds: float | None = None,
) -> Inventory:
    """Adapt a real SP-07 InventoryReport (+ CompareReport) to Upgrade input.

    Rules (CHG-0044 / DESIGN-R5-INTEGRATION §2.2):
    - ``inventory_id`` is derived from a stable content digest (or explicit).
    - ``directory_id`` is derived from the explicit project binding + relative
      path; no directory root is guessed from a sanitized report.
    - ``conclusion`` comes from CompareReport; the adapter never computes
      compatibility conclusions itself.
    - Missing/bad bindings keep only the affected directory blocked; other
      independent directories remain usable.  Roots must be explicit absolute
      local paths supplied by the caller's binding.
    """
    if max_age_seconds is not None and max_age_seconds < 0:
        raise UpgradeError("INVALID_INVENTORY", "max_age_seconds must be >= 0")
    now_dt = (
        now
        if isinstance(now, datetime)
        else _parse_ts(now, field="now")
        if isinstance(now, str)
        else datetime.now(UTC)
    )
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=UTC)
    report_plain = _plain(report)
    if not isinstance(report_plain, Mapping):
        raise UpgradeError("INVALID_INVENTORY", "inventory report must be a mapping")
    if report_plain.get("schema_version") != INVENTORY_SCHEMA:
        raise UpgradeError(
            "INVALID_INVENTORY",
            f"unsupported inventory schema: {report_plain.get('schema_version')!r}",
        )
    machine_alias = str(report_plain.get("machine_alias") or "").strip()
    project_id = str(report_plain.get("project_id") or "").strip()
    if not machine_alias:
        raise UpgradeError("INPUT_GAP", "inventory report missing machine_alias")
    if not project_id:
        raise UpgradeError("INPUT_GAP", "inventory report missing project_id")
    validate_identifier(project_id, kind="project_id")
    report_ts = _parse_ts(report_plain.get("generated_at"), field="report.generated_at")
    if report_plain.get("read_only_verified") is not True:
        raise UpgradeError(
            "INVALID_INVENTORY", "inventory report read-only verification did not pass"
        )
    before = report_plain.get("directory_digest_before")
    after = report_plain.get("directory_digest_after")
    if before and after and before != after:
        raise UpgradeError(
            "INVALID_INVENTORY", "inventory report digest before/after differ; read-only violated"
        )
    if report_plain.get("reachable") is False:
        raise UpgradeError("INPUT_GAP", "inventory report indicates the machine is unreachable")
    if max_age_seconds is not None:
        age = (now_dt - report_ts).total_seconds()
        if age > max_age_seconds:
            raise UpgradeError(
                "INPUT_GAP",
                f"inventory report is stale ({age:.0f}s > {max_age_seconds:.0f}s)",
                {"generated_at": report_plain.get("generated_at")},
            )
    project_binding = report_plain.get("project_binding")
    project_type_default = str(report_plain.get("project_type") or "unknown")
    install_scope_default = str(report_plain.get("install_scope") or "unknown")

    compare_plain: dict[str, Any] | None = None
    compare_ts: datetime | None = None
    if compare is not None:
        compare_plain_raw = _plain(compare)
        if not isinstance(compare_plain_raw, Mapping):
            raise UpgradeError("INVALID_INVENTORY", "compare report must be a mapping")
        if compare_plain_raw.get("schema_version") != COMPARE_SCHEMA:
            raise UpgradeError(
                "INVALID_INVENTORY",
                f"unsupported compare schema: {compare_plain_raw.get('schema_version')!r}",
            )
        compare_project = str(compare_plain_raw.get("project_id") or "").strip()
        if compare_project and compare_project != project_id:
            raise UpgradeError(
                errors.REJECT_CROSS_PROJECT,
                f"compare report belongs to project {compare_project!r}, not {project_id!r}",
                {"compare_project_id": compare_project, "report_project_id": project_id},
            )
        compare_ts = _parse_ts(
            compare_plain_raw.get("generated_at"), field="compare.generated_at"
        )
        if compare_ts < report_ts:
            raise UpgradeError(
                "INPUT_GAP",
                "compare report is older than the inventory report; rerun Compare",
                {
                    "report_generated_at": report_plain.get("generated_at"),
                    "compare_generated_at": compare_plain_raw.get("generated_at"),
                },
            )
        if max_age_seconds is not None:
            age = (now_dt - compare_ts).total_seconds()
            if age > max_age_seconds:
                raise UpgradeError(
                    "INPUT_GAP",
                    f"compare report is stale ({age:.0f}s > {max_age_seconds:.0f}s)",
                    {"generated_at": compare_plain_raw.get("generated_at")},
                )
        compare_plain = dict(compare_plain_raw)

    raw_directories = report_plain.get("directories") or []
    if not isinstance(raw_directories, list):
        raise UpgradeError("INVALID_INVENTORY", "inventory directories must be a list")
    dirs_plain = [d for d in raw_directories if isinstance(d, Mapping)]
    dirs_info: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for raw_dir in dirs_plain:
        role = str(raw_dir.get("role") or "").strip().lower()
        rel_path = _normalize_rel_path(raw_dir.get("relative_path"), field="relative_path")
        dir_pid = str(raw_dir.get("project_id") or project_id).strip() or project_id
        dir_id = derive_directory_id(dir_pid, rel_path)
        if dir_id in seen_ids:
            raise UpgradeError(
                "INVALID_INVENTORY",
                f"duplicate directory {dir_id!r} in inventory report",
                {"directory_id": dir_id},
            )
        seen_ids.add(dir_id)
        hosts = []
        for host in raw_dir.get("hosts_installed") or []:
            normalized = str(host).strip().lower()
            if normalized in KNOWN_HOSTS and normalized not in hosts:
                hosts.append(normalized)
        if not hosts:
            entry_hosts = {
                str(e.get("host") or "").strip().lower()
                for e in raw_dir.get("entries") or []
                if isinstance(e, Mapping) and e.get("present", True)
            }
            hosts = sorted(h for h in entry_hosts if h in KNOWN_HOSTS)
        if set(hosts) == KNOWN_HOSTS:
            host_value = "both"
        elif len(hosts) == 1:
            host_value = hosts[0]
        else:
            host_value = "both"
        dirs_info.append(
            {
                "directory_id": dir_id,
                "relative_path": rel_path,
                "role": role,
                "project_id": dir_pid,
                "project_type": str(raw_dir.get("project_type") or project_type_default),
                "install_scope": str(
                    raw_dir.get("install_scope") or install_scope_default
                ),
                "host": host_value,
                "hosts": hosts,
            }
        )

    effective_binding = binding if binding is not None else root_resolver
    specs, top, binding_globals = _normalize_binding(effective_binding, dirs_info)
    if top.get("project_id") is not None and str(top["project_id"]) != project_id:
        raise UpgradeError(
            errors.REJECT_CROSS_PROJECT,
            f"binding project {top['project_id']!r} does not match report {project_id!r}",
            {"binding_project_id": top["project_id"], "report_project_id": project_id},
        )
    top_project_binding = top.get("project_binding", project_binding)
    explicit_ws = workspace_rel if workspace_rel is not None else top.get("workspace_rel")
    if explicit_ws is not None:
        explicit_ws = _normalize_workspace_rel(explicit_ws)
    workspace_prefix = _derive_workspace_prefix(dirs_plain, explicit_ws)
    shared_root_raw = top.get("shared_root")
    shared_root: str | None = None
    if shared_root_raw is not None:
        if not isinstance(shared_root_raw, str) or not shared_root_raw.strip():
            raise UpgradeError("INVALID_INVENTORY", "binding shared_root must be a path")
        if not Path(shared_root_raw).is_absolute() or "\x00" in shared_root_raw:
            raise UpgradeError(
                "INVALID_INVENTORY", "binding shared_root must be an explicit absolute path"
            )
        shared_root = str(Path(shared_root_raw))
    shared_consumers = _parse_shared_consumers(top.get("shared_consumers"))

    shared_guards: list[dict[str, Any]] = []
    for item in report_plain.get("shared_items") or []:
        if not isinstance(item, Mapping):
            continue
        if (
            item.get("modify_allowed") is False
            or item.get("impact_known") is False
            or item.get("uninspected_consumers")
        ):
            shared_guards.append(
                {
                    "item_id": item.get("item_id"),
                    "path": item.get("path"),
                    "modify_allowed": False,
                    "reason": item.get("reason") or "unknown shared item impact",
                    "uninspected_consumers": list(item.get("uninspected_consumers") or []),
                }
            )

    directories: dict[str, InventoryDirectory] = {}
    provenance_dirs: dict[str, dict[str, Any]] = {}
    binding_fingerprint: list[dict[str, Any]] = []
    global_issues = list(binding_globals)
    for index, info in enumerate(dirs_info):
        raw_dir = dirs_plain[index]
        dir_id = info["directory_id"]
        rel_path = info["relative_path"]
        role = info["role"]
        dir_pid = info["project_id"]
        host_value = info["host"]
        binding_raw = specs.get(dir_id)
        parsed_binding = _parse_dir_binding(
            binding_raw, info, workspace_prefix=workspace_prefix
        )
        issues = list(parsed_binding["issues"])
        relation_issue: str | None = None
        if dir_pid != project_id:
            relation_issue = "report_directory_project_mismatch"
            issues.append(relation_issue)
        if role not in KNOWN_ROLES:
            issues.append(f"role_unknown:{role}")
        project_kind = info["project_type"]
        if project_kind not in ("meta-flow", "production"):
            issues.append(f"project_kind_unknown:{project_kind}")
        if host_value not in ("both", "claude-code", "codex") or not info["hosts"]:
            issues.append("host_unknown")
        if relation_issue:
            binding_ok_relation = False
            root = ""
        else:
            binding_ok_relation = True
            root = parsed_binding["root"]
        if issues:
            # A directory without a valid explicit binding never gets a local root.
            fatal_root_issues = {
                "root_missing",
                "root_invalid",
                "root_not_explicit_absolute",
                "binding_marked_invalid",
                "binding_project_mismatch",
                "binding_role_mismatch",
                "binding_relative_path_mismatch",
                "binding_host_mismatch",
                "binding_host_unknown",
                "report_directory_project_mismatch",
            }
            if any(code.split(":", 1)[0] in fatal_root_issues for code in issues):
                root = ""
        effective_dir_ws = workspace_prefix
        if parsed_binding.get("workspace_explicit"):
            if workspace_prefix is not None and parsed_binding["workspace_rel"] != workspace_prefix:
                issues.append("binding_workspace_rel_mismatch")
                effective_dir_ws = None
            else:
                effective_dir_ws = parsed_binding["workspace_rel"]
        entries, unresolved, entry_statuses, entry_findings = _build_entries(
            raw_dir, rel_path, effective_dir_ws
        )
        anchor = raw_dir.get("anchor") if isinstance(raw_dir.get("anchor"), Mapping) else {}
        anchor_status = str(anchor.get("status") or "missing")
        anchor_fresh = anchor_status == "fresh" and anchor.get("fresh") is not False
        if not anchor_fresh:
            if anchor_status in ("stale", "mismatch", "old_path"):
                issues.append(f"anchor_{anchor_status}")
            else:
                issues.append(f"anchor_{anchor_status}")
        findings = [
            f for f in report_plain.get("findings") or [] if isinstance(f, Mapping)
        ]
        findings = [
            f for f in findings if not f.get("role") or str(f.get("role")) == role
        ] + [f for f in raw_dir.get("findings") or [] if isinstance(f, Mapping)]
        finding_codes = {str(f.get("code")) for f in findings}
        identity_conflict = bool(
            finding_codes & IDENTITY_FINDING_CODES
            or entry_findings & ENTRY_IDENTITY_FINDINGS
        )
        compare_info = _parse_compare_conclusion(
            compare_plain,
            machine_alias=machine_alias,
            project_id=dir_pid,
            relative_path=rel_path,
            role=role,
        )
        conclusion = compare_info["conclusion"]
        if compare_info["reason"] == "compare_conclusion_inconsistent":
            identity_conflict = True
        command = report_plain.get("command") if isinstance(
            report_plain.get("command"), Mapping
        ) else {}
        command_matches = command.get("matches_package")
        if command_matches is False:
            identity_conflict = True
            issues.append("command_package_mismatch")
        if "read_only_violation" in finding_codes:
            identity_conflict = True
            issues.append("read_only_violation")
        if any(
            code.startswith(
                (
                    "binding_project_mismatch",
                    "binding_role_mismatch",
                    "binding_relative_path_mismatch",
                    "binding_host_mismatch",
                    "binding_host_unknown",
                    "report_directory_project_mismatch",
                    "binding_marked_invalid",
                )
            )
            for code in issues
        ):
            identity_conflict = True
        if not anchor_fresh:
            binding_ok = False
        else:
            binding_ok = binding_ok_relation
        load_status = _worst_load(entry_statuses)
        if unresolved:
            load_status = _worst_load([load_status, "unproven"])
            issues.append("entry_paths_unresolved")
        installed_version, version_conflict, version_notes = _resolve_version(
            raw_dir, command, compare_info, conclusion
        )
        if version_conflict:
            identity_conflict = True
            issues.append("version_evidence_conflict")
        if identity_conflict:
            conclusion = "conflict"
        elif conclusion in ("direct", "satisfied"):
            if root == "" or not binding_ok or installed_version is None:
                conclusion = "unknown"
        binding_ok = bool(
            binding_ok
            and root
            and binding_ok_relation
            and not issues
            and anchor_fresh
            and not identity_conflict
        )
        shared_deps = parsed_binding["shared_deps"] if binding_ok else []
        asset_roots = parsed_binding["asset_roots"] if binding_ok else []
        asset_records = parsed_binding["asset_records"] if binding_ok else {}
        if (
            parsed_binding.get("workspace_explicit")
            and workspace_prefix is not None
            and parsed_binding["workspace_rel"] != workspace_prefix
            and workspace_prefix is not None
        ):
            binding_ok = False
            conclusion = "unknown" if conclusion in ("direct", "satisfied") else conclusion
        open_items = _continuation_items(raw_dir)
        boundary = raw_dir.get("boundary") if isinstance(
            raw_dir.get("boundary"), Mapping
        ) else {}
        historical = [
            str(x) for x in boundary.get("affected_evidence_ids") or [] if str(x)
        ] if binding_ok else []
        dir_obs = InventoryDirectory(
            directory_id=dir_id,
            root=root,
            role=role,
            host=host_value,
            project_id=dir_pid,
            project_kind=project_kind,
            install_scope=info["install_scope"],
            installed_version=installed_version,
            conclusion=conclusion,
            binding_ok=binding_ok,
            binding_target=parsed_binding["binding_target"] or top_project_binding,
            capabilities=dict(parsed_binding["capabilities"]),
            load_status=load_status,
            entries=entries,
            shared_deps=shared_deps,
            asset_roots=asset_roots,
            asset_records=asset_records,
            open_items=open_items,
            historical_artifacts=historical,
            dependency_group=parsed_binding["dependency_group"],
        )
        directories[dir_id] = dir_obs
        provenance_dirs[dir_id] = {
            "relative_path": rel_path,
            "role": role,
            "project_id": dir_pid,
            "root_bound": bool(root),
            "binding_ok": binding_ok,
            "issues": issues,
            "conclusion": conclusion,
            "compare_conclusion": compare_info.get("compare_code") or compare_info["conclusion"],
            "compare_reason": compare_info.get("reason") or "",
            "basis_codes": [
                str(b.get("code")) for b in compare_info.get("basis") or [] if isinstance(b, Mapping)
            ],
            "gaps": compare_info.get("gaps") or [],
            "notes": compare_info.get("notes") or [],
            "next_action": compare_info.get("next_action"),
            "installed_version": installed_version,
            "version_notes": version_notes,
            "entries_unresolved": unresolved,
        }
        binding_fingerprint.append(
            {
                "directory_id": dir_id,
                "root": root,
                "binding_ok": binding_ok,
                "binding_target": dir_obs.binding_target,
                "issues": issues,
                "capabilities": dict(parsed_binding["capabilities"]),
                "shared_deps": shared_deps,
                "asset_roots": [r.to_dict() for r in asset_roots],
                "asset_records": {k: v.to_dict() for k, v in sorted(asset_records.items())},
                "dependency_group": dir_obs.dependency_group,
                "load_status": load_status,
                "conclusion": conclusion,
                "installed_version": installed_version,
                "entry_paths": sorted(entries),
            }
        )

    if shared_guards:
        for directory in directories.values():
            for shared_id in directory.shared_deps:
                consumers = list(shared_consumers.get(shared_id, []))
                if not any(c.status == "unknown" for c in consumers):
                    consumers.append(
                        SharedConsumer(
                            project_id="uninspected",
                            installed_version=None,
                            status="unknown",
                            target_compatible=False,
                        )
                    )
                shared_consumers[shared_id] = consumers

    # Two directories must not bind the same local root; otherwise one report
    # could route another role/project's writes.  Affected groups fail closed
    # while unrelated directories remain usable.
    root_groups: dict[str, list[str]] = {}
    for dir_id, obs in directories.items():
        if not obs.root:
            continue
        identity = path_identity(obs.root)
        if identity and identity.get("kind") == "directory":
            key = str(identity.get("realpath"))
        else:
            key = str(Path(obs.root))
        root_groups.setdefault(key, []).append(dir_id)
    fingerprint_by_id = {
        item["directory_id"]: item for item in binding_fingerprint
    }
    for _key, dir_ids in root_groups.items():
        if len(dir_ids) <= 1:
            continue
        for dir_id in dir_ids:
            obs = directories[dir_id]
            obs.root = ""
            obs.binding_ok = False
            obs.conclusion = "conflict"
            obs.shared_deps = []
            obs.asset_roots = []
            obs.asset_records = {}
            provenance_dirs[dir_id]["issues"].append("duplicate_root_binding")
            provenance_dirs[dir_id]["root_bound"] = False
            provenance_dirs[dir_id]["binding_ok"] = False
            provenance_dirs[dir_id]["conclusion"] = "conflict"
            item = fingerprint_by_id.get(dir_id)
            if item is not None:
                item.update(
                    root="",
                    binding_ok=False,
                    conclusion="conflict",
                    shared_deps=[],
                    asset_roots=[],
                    asset_records={},
                    issues=provenance_dirs[dir_id]["issues"],
                )

    report_digest = object_digest(report_plain)
    compare_digest = object_digest(compare_plain) if compare_plain is not None else None
    binding_payload = {
        "workspace_prefix": workspace_prefix,
        "shared_root": shared_root,
        "shared_consumers": {
            k: [c.to_dict() for c in v] for k, v in sorted(shared_consumers.items())
        },
        "directories": sorted(binding_fingerprint, key=lambda item: item["directory_id"]),
        "issues": global_issues,
    }
    binding_digest = object_digest(binding_payload)
    overall_digest = object_digest(
        {
            "schema": "r5-upgrade-inventory-1",
            "report": report_digest,
            "compare": compare_digest,
            "binding": binding_digest,
        }
    )
    if inventory_id is not None:
        derived_id = validate_identifier(str(inventory_id), kind="inventory_id")
    else:
        derived_id = "inv-" + overall_digest.split(":", 1)[-1][:16]
    provenance = {
        "adapter": "inventory_report",
        "digest": overall_digest,
        "report_digest": report_digest,
        "compare_digest": compare_digest,
        "binding_digest": binding_digest,
        "machine_alias": machine_alias,
        "project_id": project_id,
        "report_generated_at": report_plain.get("generated_at"),
        "compare_generated_at": (
            compare_plain.get("generated_at") if compare_plain is not None else None
        ),
        "candidate_version": (
            compare_plain.get("candidate_version") if compare_plain is not None else None
        ),
        "compare_summary": (
            dict(compare_plain.get("summary") or {}) if compare_plain is not None else {}
        ),
        "shared_guards": shared_guards,
        "directories": provenance_dirs,
    }
    inventory = Inventory(
        inventory_id=derived_id,
        machine_alias=machine_alias,
        shared_root=shared_root,
        directories=directories,
        shared_consumers=shared_consumers,
        source_provenance=provenance,
    )
    return validate_inventory(inventory)


def _build_entries(
    raw_dir: Mapping[str, Any],
    rel_path: str,
    workspace_prefix: str | None,
) -> tuple[dict[str, InventoryEntryRecord], list[str], list[str], set[str]]:
    entries: dict[str, InventoryEntryRecord] = {}
    unresolved: list[str] = []
    statuses: list[str] = []
    entry_findings: set[str] = set()
    raw_entries = raw_dir.get("entries") or []
    if not isinstance(raw_entries, list):
        raw_entries = []
    for entry in raw_entries:
        if not isinstance(entry, Mapping):
            continue
        raw_path = entry.get("path")
        tail = _derive_entry_rel_path(raw_path, rel_path, workspace_prefix)
        if tail is None:
            unresolved.append(str(raw_path or ""))
            continue
        status, loaded_from = _entry_load_status(entry)
        entry_findings.update(str(code) for code in entry.get("findings") or [])
        loaded_path = None
        if loaded_from:
            loaded_path = _derive_entry_rel_path(loaded_from, rel_path, workspace_prefix)
            if loaded_path is None:
                loaded_path = str(loaded_from)
                status = "mismatch"
            elif loaded_path != tail:
                status = "mismatch"
            else:
                loaded_path = None
        record = InventoryEntryRecord(
            path=tail,
            kind=str(entry.get("kind") or "managed"),
            policy=str(entry.get("policy") or "managed"),
            baseline_version=entry.get("role_rule_version") or entry.get("loaded_version"),
            load_status=status,
            loaded_path=loaded_path,
            shared_id=None,
            observed_path=str(raw_path) if raw_path else tail,
        )
        if tail in entries:
            previous = entries[tail]
            record = InventoryEntryRecord(
                path=tail,
                kind=previous.kind,
                policy=previous.policy,
                baseline_version=previous.baseline_version or record.baseline_version,
                load_status=_worst_load([previous.load_status, record.load_status]),
                loaded_path=previous.loaded_path or record.loaded_path,
                shared_id=previous.shared_id,
                observed_path=previous.observed_path,
            )
        entries[tail] = record
        statuses.append(record.load_status)
    return entries, unresolved, statuses, entry_findings


def _resolve_version(
    raw_dir: Mapping[str, Any],
    command: Mapping[str, Any],
    compare_info: Mapping[str, Any],
    conclusion: str,
) -> tuple[str | None, bool, list[str]]:
    notes: list[str] = []
    entry_versions: set[str] = set()
    for entry in raw_dir.get("entries") or []:
        if not isinstance(entry, Mapping) or not entry.get("present", False):
            continue
        if entry.get("kind") not in ("instructions", "agent", "override"):
            continue
        if entry.get("confidence") in ("missing", "mismatched"):
            continue
        version = entry.get("role_rule_version") or entry.get("loaded_version")
        if isinstance(version, str) and version.strip():
            entry_versions.add(version.strip())
    command_version = command.get("running_version")
    command_version = (
        command_version.strip()
        if isinstance(command_version, str) and command_version.strip()
        else None
    )
    source = str(command.get("running_version_source") or "unproven")
    if source == "unproven" or command.get("matches_package") is False:
        if command_version and source == "unproven":
            notes.append("command_running_version_unproven")
        cli_version = None
    else:
        cli_version = command_version
    conflict = False
    if len(entry_versions) > 1:
        conflict = True
        notes.append(f"entry_versions_disagree:{sorted(entry_versions)}")
    dir_version = next(iter(entry_versions)) if len(entry_versions) == 1 else None
    if dir_version and cli_version and dir_version != cli_version:
        # One host can still use the previous entry after the other advanced the
        # shared registration. The tool must independently match its package.
        anchor = raw_dir.get("anchor") or {}
        static = anchor.get("static_anchor") or {}
        selected = raw_dir.get("hosts_installed") or []
        if not (
            len(selected) == 1 and selected[0] in KNOWN_HOSTS
            and command.get("matches_package") is True
            and static.get("readable") and static.get("host") in {"both", selected[0]}
            and static.get("role") == raw_dir.get("role")
            and static.get("project_id") == raw_dir.get("project_id")
            and static.get("rule_version") == static.get("version")
            and static.get("version") == "1.5.2"
            and {dir_version, cli_version} == {"1.5.1", "1.5.2"}
        ):
            conflict = True
        notes.append(f"entry_vs_command_version:{dir_version}!={cli_version}")
    if command.get("matches_package") is False:
        conflict = True
        notes.append("command_package_mismatch")
    installed = dir_version or cli_version
    if installed is None:
        notes.append("version_evidence_missing")
    if conclusion in ("direct", "satisfied") and installed is None:
        notes.append(f"compare_{conclusion}_without_version_evidence")
    return installed, conflict, notes


def _continuation_items(raw_dir: Mapping[str, Any]) -> list[OpenItem]:
    boundary = raw_dir.get("boundary")
    if not isinstance(boundary, Mapping):
        return []
    raw_inputs = boundary.get("missing_continuation_inputs") or []
    if not isinstance(raw_inputs, list):
        return []
    items: list[OpenItem] = []
    for index, item in enumerate(raw_inputs):
        if not isinstance(item, Mapping):
            continue
        input_id = str(item.get("input_id") or f"continuation-{index + 1}")
        task_id = str(item.get("task_id") or f"inventory-continuation-{index + 1}")
        items.append(
            OpenItem(
                item_id=task_id,
                title=str(item.get("reason") or "missing continuation input"),
                required_inputs=(
                    RequiredInput(
                        input_id=input_id,
                        present=False,
                        owner="manager",
                        revalidate=str(item.get("source") or "补齐输入后重新盘点并复验"),
                    ),
                ),
            )
        )
    return items

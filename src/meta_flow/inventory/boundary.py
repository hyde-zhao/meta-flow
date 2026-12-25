"""CHG-0042 inventory boundary: local state, process area and optional archive.

Inspect lists the readable text baseline, effective snapshot version, local
process-area capacity/accessibility, optional archive configuration and
reachability, missing continuation inputs and affected evidence IDs.  Missing
old logs never create a version conflict and an unavailable archive does not
hide a usable local upgrade judgement.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

from .fsutil import is_within, load_mapping, load_structured, read_text, sha256_file, sha256_text
from .models import MISSING, OBSERVED, UNPROVEN, BoundaryObservation
from .sanitize import sanitize_text

TEXT_SUFFIXES = (".md", ".txt", ".yaml", ".yml", ".json")
HIDDEN_DIRS = {".meta-flow", ".claude", ".codex", ".git"}


def _authorized(path: Path, allowed: list[Path]) -> bool:
    return any(is_within(path, root) for root in allowed)


def _rel(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            return path.name


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _load_config(workspace_root: Path, role_dir: Path, allowed: list[Path]) -> dict[str, Any]:
    config: dict[str, Any] = {}
    workspace_cfg = workspace_root / ".meta-flow" / "boundary.json"
    if _authorized(workspace_cfg, allowed):
        data = load_structured(workspace_cfg)
        if isinstance(data, dict):
            config = _merge(config, data)
    if role_dir != workspace_root:
        role_cfg = role_dir / ".meta-flow" / "boundary.json"
        if _authorized(role_cfg, allowed):
            data = load_structured(role_cfg)
            if isinstance(data, dict):
                config = _merge(config, data)
    archive_cfg = workspace_root / ".meta-flow" / "archive.json"
    if "archive" not in config and _authorized(archive_cfg, allowed):
        data = load_structured(archive_cfg)
        if isinstance(data, dict):
            config["archive"] = data
    return config


def _workspace_contract_rel(workspace_root: Path, allowed: list[Path]) -> str | None:
    """Resolve the actual contract directory relative to the workspace root."""

    for config_name in (".meta-flow/workspace.yaml", "mf.workspace.yaml"):
        config_path = workspace_root / config_name
        if not _authorized(config_path, allowed) or not config_path.is_file():
            continue
        data = load_mapping(config_path)
        if not isinstance(data, dict):
            continue
        raw = data.get("contract_dir")
        if not raw and isinstance(data.get("project"), dict):
            raw = data["project"].get("contract_dir")
        if not raw:
            continue
        text = str(raw).strip().replace("\\", "/")
        candidate = Path(text)
        if candidate.is_absolute():
            try:
                rel = candidate.resolve().relative_to(workspace_root.resolve()).as_posix()
            except (ValueError, OSError):
                continue
        else:
            parts = [part for part in text.split("/") if part not in ("", ".")]
            if ".." in parts:
                continue
            rel = "/".join(parts)
        if rel and (workspace_root / rel).is_dir():
            return rel
    if (workspace_root / "meta-contract").is_dir():
        return "meta-contract"
    return None


def _text_baseline(
    config: dict[str, Any], workspace_root: Path, role_dir: Path, root: Path, allowed: list[Path]
) -> dict[str, Any]:
    cfg = config.get("text_baseline")
    if isinstance(cfg, dict):
        rel_root = cfg.get("root") or cfg.get("path")
    elif isinstance(cfg, str):
        rel_root = cfg
    else:
        rel_root = _workspace_contract_rel(workspace_root, allowed)
        if rel_root is None:
            try:
                rel_root = role_dir.resolve().relative_to(workspace_root.resolve()).as_posix()
            except (ValueError, OSError):
                rel_root = "."
    text_root = (workspace_root / rel_root) if rel_root else workspace_root
    if not _authorized(text_root, allowed) or not text_root.is_dir():
        return {
            "root": rel_root or "",
            "readable": False,
            "files": 0,
            "digest": None,
            "confidence": MISSING,
        }
    readable = os.access(text_root, os.R_OK | os.X_OK)
    files: list[str] = []
    digest_parts: list[str] = []
    if readable:
        for dirpath, dirnames, filenames in os.walk(text_root):
            dirnames[:] = sorted(d for d in dirnames if d not in HIDDEN_DIRS)
            for name in sorted(filenames):
                path = Path(dirpath) / name
                if path.suffix.lower() not in TEXT_SUFFIXES:
                    continue
                if not _authorized(path, allowed):
                    continue
                content = read_text(path)
                if content is None:
                    continue
                files.append(_rel(path, root))
                digest_parts.append(f"{_rel(path, root)}:{sha256_text(content)}")
    explicit = None
    if isinstance(cfg, dict) and isinstance(cfg.get("readable"), bool):
        explicit = cfg["readable"]
    if explicit is False:
        readable = False
    return {
        "root": _rel(text_root, root),
        "readable": readable,
        "files": len(files),
        "digest": sha256_text("\n".join(digest_parts)) if digest_parts else None,
        "confidence": OBSERVED if readable else MISSING,
    }


def _effective_snapshot(
    config: dict[str, Any],
    workspace_root: Path,
    role_dir: Path,
    root: Path,
    allowed: list[Path],
) -> tuple[dict[str, Any], int | None]:
    cfg = config.get("effective_snapshot")
    if cfg is None:
        cfg = {"path": ".meta-flow/state/snapshot.json"}
    elif isinstance(cfg, str):
        cfg = {"path": cfg}
    if not isinstance(cfg, dict) or cfg.get("present") is False or not cfg.get("path"):
        return {
            "present": False,
            "version": None,
            "format_version": None,
            "digest": None,
            "path": "",
            "confidence": MISSING,
            "reason": "no effective snapshot configured",
        }, config.get("state_format_version")
    base = role_dir if cfg.get("relative_to") == "role" else workspace_root
    path = base / cfg["path"]
    path_rel = _rel(path, root)
    if not _authorized(path, allowed) or not path.is_file():
        return {
            "present": False,
            "version": None,
            "format_version": None,
            "digest": None,
            "path": path_rel,
            "confidence": MISSING,
            "reason": "effective snapshot file absent",
        }, config.get("state_format_version")
    payload = load_structured(path)
    if not isinstance(payload, dict):
        return {
            "present": True,
            "version": None,
            "format_version": None,
            "digest": sha256_file(path),
            "path": path_rel,
            "confidence": UNPROVEN,
            "reason": "snapshot unreadable",
        }, config.get("state_format_version")
    format_version = (
        payload.get("format_version")
        if payload.get("format_version") is not None
        else payload.get("state_format_version")
    )
    if format_version is None:
        format_version = config.get("state_format_version")
    return {
        "present": True,
        "version": payload.get("version") or payload.get("snapshot_version"),
        "format_version": format_version,
        "digest": sha256_file(path),
        "path": path_rel,
        "confidence": OBSERVED if len(payload) > 0 else UNPROVEN,
        "reason": "",
    }, format_version


def _local_process_area(
    config: dict[str, Any], workspace_root: Path, root: Path, allowed: list[Path]
) -> dict[str, Any]:
    raw_cfg = config.get("local_process_area")
    configured = raw_cfg is not None
    cfg = raw_cfg or {"path": ".meta-flow/process"}
    if isinstance(cfg, str):
        cfg = {"path": cfg}
    path = workspace_root / cfg.get("path", ".meta-flow/process")
    path_rel = _rel(path, root)
    exists = _authorized(path, allowed) and path.is_dir()
    if "accessible" in cfg:
        accessible: bool | None = bool(cfg.get("accessible"))
    elif exists:
        accessible = os.access(path, os.R_OK | os.X_OK)
    else:
        # Older 1.3.8 installations have no CHG-0042 process area at all;
        # absent default (not explicitly configured unavailable) is reported
        # as unobserved instead of a hard "area unavailable" evidence conflict.
        accessible = False if configured else None
    if "writable" in cfg:
        writable: bool | None = bool(cfg.get("writable"))
    elif exists:
        writable = os.access(path, os.W_OK)
    else:
        writable = False if configured else None
    capacity = cfg.get("capacity_bytes")
    if capacity is None and exists:
        try:
            capacity = shutil.disk_usage(path).total
        except OSError:
            capacity = None
    used = None
    if exists:
        total = 0
        for dirpath, _dirnames, filenames in os.walk(path):
            for name in filenames:
                try:
                    total += (Path(dirpath) / name).stat().st_size
                except OSError:
                    pass
        used = total
    if used is None and cfg.get("used_bytes") is not None:
        used = cfg.get("used_bytes")
    return {
        "path": path_rel,
        "present": exists,
        "accessible": accessible,
        "writable": writable,
        "capacity_bytes": capacity,
        "used_bytes": used,
        "configured": configured,
        "reason": "" if exists else "local process area absent",
        "confidence": OBSERVED if exists else MISSING,
    }


def _archive(config: dict[str, Any]) -> dict[str, Any]:
    cfg = config.get("archive")
    if not isinstance(cfg, dict) or not cfg.get("configured"):
        return {
            "configured": False,
            "backend": None,
            "mode": "local",
            "reachable": None,
            "endpoint_alias": None,
            "bucket_alias": None,
            "confidence": OBSERVED,
        }
    reachable = cfg.get("reachable")
    if reachable is not None:
        reachable = bool(reachable)
    endpoint = cfg.get("endpoint_alias") or cfg.get("endpoint") or cfg.get("url")
    bucket = cfg.get("bucket_alias") or cfg.get("bucket")
    return {
        "configured": True,
        "backend": cfg.get("backend", "s3"),
        "mode": "archive",
        "reachable": reachable,
        "endpoint_alias": sanitize_text(str(endpoint)) if endpoint else None,
        "bucket_alias": sanitize_text(str(bucket)) if bucket else None,
        "confidence": OBSERVED if isinstance(reachable, bool) else UNPROVEN,
    }


def _normalize_inputs(raw: Any) -> list[dict[str, Any]]:
    inputs: list[dict[str, Any]] = []
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        return inputs
    for item in raw:
        if isinstance(item, str):
            inputs.append({"input_id": sanitize_text(item), "task_id": None, "reason": ""})
        elif isinstance(item, dict):
            inputs.append(
                {
                    "input_id": sanitize_text(str(item.get("input_id") or item.get("id") or "")),
                    "task_id": sanitize_text(str(item["task_id"])) if item.get("task_id") else None,
                    "reason": sanitize_text(str(item.get("reason") or "")),
                    "source": sanitize_text(str(item["source"])) if item.get("source") else None,
                }
            )
    return inputs


def collect_boundary(
    role_dir: Path,
    workspace_root: Path,
    root: Path,
    allowed: list[Path],
    *,
    explicit_config: dict[str, Any] | None = None,
) -> BoundaryObservation:
    """Collect CHG-0042 boundary facts for one role directory."""
    config = _load_config(workspace_root, role_dir, allowed)
    if explicit_config:
        config = _merge(config, explicit_config)

    text_baseline = _text_baseline(config, workspace_root, role_dir, root, allowed)
    snapshot, format_version = _effective_snapshot(config, workspace_root, role_dir, root, allowed)
    local_area = _local_process_area(config, workspace_root, root, allowed)
    archive = _archive(config)

    missing_continuation = _normalize_inputs(config.get("missing_continuation_inputs"))
    evidence_index_raw = config.get("evidence_index")
    evidence_index: dict[str, str] = {}
    if isinstance(evidence_index_raw, dict):
        for key, value in evidence_index_raw.items():
            evidence_index[str(key)] = sanitize_text(str(value))

    affected: list[str] = []
    raw_affected = config.get("affected_evidence_ids")
    if isinstance(raw_affected, list):
        affected = [sanitize_text(str(item)) for item in raw_affected]
    elif archive["configured"] and archive["reachable"] is False:
        for evidence_id, backend in sorted(evidence_index.items()):
            if str(backend).lower() not in ("local", "local_file", ""):
                affected.append(evidence_id)

    logs_present = config.get("old_logs_present")
    if logs_present is None:
        logs_dir = workspace_root / ".meta-flow" / "process" / "logs"
        logs_present = logs_dir.is_dir() and any(logs_dir.iterdir())

    return BoundaryObservation(
        text_baseline=text_baseline,
        effective_snapshot=snapshot,
        local_process_area=local_area,
        archive=archive,
        missing_continuation_inputs=missing_continuation,
        affected_evidence_ids=affected,
        missing_old_logs=not bool(logs_present),
        state_format_version=format_version,
        evidence_index=evidence_index,
    )

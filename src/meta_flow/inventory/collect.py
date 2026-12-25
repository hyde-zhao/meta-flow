"""Inspect: read-only collection of tool, role and installation sources.

``Inspect(machineAlias, projectBinding, scope, host)`` first asks the CLI for
its capabilities.  When the inventory command is unavailable (legacy CLI), the
authorised local operator collects read-only evidence from the existing
version output, command resolution path, actual load path, local distribution
metadata, managed manifest, entries and anchors.  Without source code the
distribution manifest is cross-checked; missing load evidence stays unknown and
a repository version is never substituted for the running version.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from . import entries as entries_mod
from .boundary import collect_boundary
from .fsutil import (
    compare_versions,
    directory_digest,
    extract_version,
    is_within,
    load_mapping,
    load_structured,
    read_text,
    sha256_file,
    sha256_text,
    version_lt,
)
from .models import (
    MISMATCHED,
    MISSING,
    OBSERVED,
    ROLE_DIRS,
    STALE_COPY,
    STATIC,
    UNPROVEN,
    AnchorObservation,
    FieldEvidence,
    Finding,
    InventoryReport,
    SharedItem,
    iso,
    utc_now,
)
from .sanitize import Sanitizer, sanitize_path, sanitize_text
from .template_digest import (
    compute_template_digest,
    read_template_versions,
    resolve_template_home,
)

SOURCE_TREE_CANDIDATES = (
    "meta-flow/src/meta_flow/__init__.py",
    "src/meta_flow/__init__.py",
)
VALID_PROJECT_KINDS = ("meta-flow", "production")


def _authorized(path: Path, allowed: list[Path]) -> bool:
    return any(is_within(path, root) for root in allowed)


def _rel(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            return sanitize_path(str(path), root=str(root), alias="machine")


def _norm_path(value: Any, root: Path) -> str:
    if value is None:
        return ""
    text = str(value).replace("\\", "/")
    if text.startswith("/"):
        path = Path(text)
        if is_within(path, root):
            return _rel(path, root)
        return sanitize_path(text, root=str(root), alias="machine")
    return text


def _note_source(sources: set[str], path: Path, root: Path, allowed: list[Path]) -> None:
    if _authorized(path, allowed) and path.is_file():
        sources.add(_rel(path, root))


def _derive_project_id(binding: str | None) -> str:
    if not binding:
        return "pid-unknown"
    text = str(binding).replace("\\", "/").rstrip("/")
    name = text.rsplit("/", 1)[-1] if "/" in text else text
    return "pid-" + sha256_text(name.strip().lower())[:12]


def _workspace_rel_dir(value: Any, workspace_root: Path) -> str | None:
    """Normalize a workspace-relative directory reference (fail-closed)."""

    if value is None:
        return None
    text = str(value).strip().replace("\\", "/")
    if not text:
        return None
    path = Path(text)
    if path.is_absolute():
        try:
            rel = path.resolve().relative_to(workspace_root.resolve()).as_posix()
        except (ValueError, OSError):
            return None
        return rel or "."
    while text.startswith("./"):
        text = text[2:]
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if ".." in parts:
        return None
    return "/".join(parts) or "."


def _resolve_role_dirs(
    workspace_root: Path,
    ws_yaml: dict[str, Any],
    project_id: str,
) -> list[tuple[str, str, Path]]:
    """Resolve the four role directories from actual workspace metadata.

    ``ROLE_DIRS`` only holds the default CHG-0041 layout; real projects may
    use ``<project>-contract`` and arbitrary registered worker subproject
    paths.  Manager, designer, worker(s) and maintainer are still reported
    with stable relative paths so Compare/Adapter can bind them.
    """

    entries: list[tuple[str, str, Path]] = [("manager", ".", workspace_root)]
    contract_rel = _workspace_rel_dir(ws_yaml.get("contract_dir"), workspace_root)
    if not contract_rel:
        for candidate in ("meta-contract", f"{project_id}-contract"):
            if candidate and (workspace_root / candidate).is_dir():
                contract_rel = candidate
                break
    if not contract_rel:
        contract_rel = ROLE_DIRS["designer"]
    entries.append(("designer", contract_rel, workspace_root / contract_rel))

    worker_rels: list[str] = []
    raw_subprojects = ws_yaml.get("subprojects")
    if isinstance(raw_subprojects, list):
        for item in raw_subprojects:
            if not isinstance(item, dict):
                continue
            agent = str(item.get("agent") or "worker").strip().lower()
            if agent not in ("", "worker"):
                continue
            rel = _workspace_rel_dir(item.get("path"), workspace_root)
            if rel and rel != "." and rel not in worker_rels:
                worker_rels.append(rel)
    if not worker_rels:
        for candidate in (ROLE_DIRS["worker"], "meta-flow"):
            if (workspace_root / candidate).is_dir():
                worker_rels.append(candidate)
                break
        if not worker_rels:
            worker_rels = [ROLE_DIRS["worker"]]
    for rel in sorted(worker_rels):
        entries.append(("worker", rel, workspace_root / rel))

    maintainer_rel = ROLE_DIRS["maintainer"]
    entries.append(("maintainer", maintainer_rel, workspace_root / maintainer_rel))
    return entries


def _session_hook_observed(role_dirs: list[tuple[str, str, Path]], allowed: list[Path]) -> bool | None:
    seen = False
    unreadable = False
    for _role, _rel, role_dir in role_dirs:
        if not _authorized(role_dir, allowed) or not role_dir.is_dir():
            continue
        for relative in (
            Path(".claude") / "settings.json",
            Path(".codex") / "hooks.json",
        ):
            path = role_dir / relative
            if not path.is_file() or not _authorized(path, allowed):
                continue
            payload = load_structured(path)
            if not isinstance(payload, dict):
                unreadable = True
                continue
            seen = True
            hooks = payload.get("hooks")
            session_hooks = hooks.get("SessionStart") if isinstance(hooks, dict) else None
            if isinstance(session_hooks, list) and session_hooks:
                text = json.dumps(session_hooks, ensure_ascii=False)
                if "session-start" in text:
                    return True
    if seen:
        return False
    if unreadable:
        return None
    return None


def _skill_directory_present(base: Path, allowed: list[Path]) -> bool | None:
    if not base.is_dir() or not _authorized(base, allowed):
        return None
    try:
        children = sorted(base.iterdir())
    except OSError:
        return None
    for child in children:
        if child.is_file() and child.suffix.lower() == ".md" and child.name.upper() != "INDEX.MD":
            if _authorized(child, allowed) and child.is_file():
                return True
    for child in children:
        if child.is_dir():
            skill_file = child / "SKILL.md"
            if skill_file.is_file() and _authorized(skill_file, allowed):
                return True
    return False


def _skills_observed(
    role_dirs: list[tuple[str, str, Path]],
    allowed: list[Path],
    template_home: Path,
    template_layout: str,
) -> bool | None:
    observed_false = False
    for _role, _rel, role_dir in role_dirs:
        if not role_dir.is_dir() or not _authorized(role_dir, allowed):
            continue
        for relative in (
            Path(".claude") / "skills",
            Path(".agents") / "skills",
            Path(".codex") / "skills",
        ):
            outcome = _skill_directory_present(role_dir / relative, allowed)
            if outcome is True:
                return True
            if outcome is False:
                observed_false = True
    if template_layout == "global_store":
        global_candidates = [
            template_home / "templates" / "skills",
            template_home / "skills",
        ]
    else:
        global_candidates = [template_home / "skills"]
    for base in global_candidates:
        outcome = _skill_directory_present(base, allowed)
        if outcome is True:
            return True
        if outcome is False:
            observed_false = True
    return False if observed_false else None


def _inventory_command_observed(
    root: Path, package: dict[str, Any], allowed: list[Path]
) -> bool | None:
    dist_info = package.get("dist_info")
    if not dist_info:
        return None
    record = root / str(dist_info) / "RECORD"
    if not _authorized(record, allowed) or not record.is_file():
        return None
    text = read_text(record)
    if text is None:
        return None
    for line in text.splitlines():
        rel = line.split(",", 1)[0].replace("\\", "/")
        if rel == "meta_flow/inventory/__init__.py" or rel.startswith("meta_flow/inventory/"):
            return True
    return False


def _install_artifacts_expected(
    root: Path, package: dict[str, Any], allowed: list[Path]
) -> bool:
    """True when the snapshot contains a real installed distribution RECORD.

    Test fixtures write only ``METADATA`` and a dummy ``bin/mf``; real wheel
    installs always carry ``<dist-info>/RECORD``.  For real installations the
    probe is derived from actual artifacts and caller/test probe claims are
    never allowed to substitute for missing process evidence.
    """

    if package.get("source_kind") != "distribution":
        return False
    dist_info = package.get("dist_info")
    if not dist_info:
        return False
    record = root / str(dist_info) / "RECORD"
    return _authorized(record, allowed) and record.is_file()


def _observe_installed_probe(
    root: Path,
    workspace_root: Path,
    role_dirs: list[tuple[str, str, Path]],
    allowed: list[Path],
    package: dict[str, Any],
    template_home: Path,
    template_layout: str,
) -> dict[str, Any] | None:
    """Derive probe evidence from actual controlled installation artifacts.

    No test-only probe file and no external program is executed.  The version
    comes from the installed distribution metadata matching its dist-info
    directory, the executable must be a real ``meta_flow`` console script, and
    host capabilities are read from installed hook/skill artifacts.  Any
    missing or inconsistent evidence yields ``None`` so the caller keeps the
    existing unknown/blocked judgement (fail-closed).
    """

    del workspace_root
    if package.get("source_kind") != "distribution":
        return None
    version = package.get("version")
    dist_info = package.get("dist_info")
    if package.get("name") not in (None, "meta-flow") or not version or not dist_info:
        return None
    info_dir = root / str(dist_info)
    if info_dir.name != f"meta_flow-{version}.dist-info":
        return None
    binary = root / "bin" / "mf"
    if not _authorized(binary, allowed) or not binary.is_file():
        return None
    binary_text = read_text(binary)
    if not binary_text or "meta_flow" not in binary_text:
        return None
    capabilities: dict[str, Any] = {}
    hook = _session_hook_observed(role_dirs, allowed)
    if hook is not None:
        capabilities["session_start_hook"] = hook
    skills = _skills_observed(role_dirs, allowed, template_home, template_layout)
    if skills is not None:
        capabilities["skills"] = skills
    inventory_cmd = _inventory_command_observed(root, package, allowed)
    if inventory_cmd is not None:
        capabilities["inventory_command"] = inventory_cmd
    return {
        "running_version": str(version),
        "capabilities": capabilities,
        "probe_origin": "installed_artifacts",
    }


def _parse_install_metadata(path: Path, allowed: list[Path]) -> dict[str, Any]:
    if not _authorized(path, allowed):
        return {}
    data = load_structured(path)
    if isinstance(data, dict):
        return data
    return {}


def _meta_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _classify_install_metadata(meta: dict[str, Any], *, label: str) -> dict[str, Any]:
    """Classify legacy 1.3.8 (schema 1/2, project_kind) vs new schema 3 identity.

    Returns normalised identity fields and ``(code, detail, severity)``
    findings.  Unknown/conflicting/out-of-scope values are never guessed into a
    supported project type.
    """

    result: dict[str, Any] = {
        "project_id": None,
        "project_type": "unknown",
        "install_scope": None,
        "delivery": None,
        "install_schema": None,
        "identity_format": None,
        "legacy_identity": False,
        "findings": [],
    }
    if not meta:
        return result
    raw_schema = meta.get("schema")
    schema = None if raw_schema is None else str(raw_schema).strip()
    if schema == "":
        schema = None
    result["install_schema"] = schema
    kind = _meta_text(meta.get("project_kind"))
    ptype = _meta_text(meta.get("project_type"))
    result["project_id"] = _meta_text(meta.get("project_id") or meta.get("project"))
    result["install_scope"] = _meta_text(meta.get("install_scope"))
    result["delivery"] = _meta_text(meta.get("delivery"))
    valid_kind = kind if kind in VALID_PROJECT_KINDS else None
    valid_type = ptype if ptype in VALID_PROJECT_KINDS else None
    findings: list[tuple[str, str, str]] = result["findings"]

    if schema == "3":
        result["identity_format"] = "canonical_schema3"
        if kind and not valid_kind:
            findings.append(
                ("identity_invalid", f"{label}: invalid project_kind {kind!r}", "error")
            )
        if ptype and not valid_type:
            findings.append(
                ("identity_invalid", f"{label}: invalid project_type {ptype!r}", "error")
            )
        if valid_kind and valid_type:
            if valid_kind != valid_type:
                findings.append(
                    (
                        "identity_conflict",
                        f"{label}: project_kind {valid_kind!r} != project_type {valid_type!r}",
                        "error",
                    )
                )
            else:
                result["project_type"] = valid_kind
        elif valid_kind or valid_type or kind or ptype:
            findings.append(
                (
                    "identity_incomplete",
                    f"{label}: schema 3 install metadata missing project_type/project_kind",
                    "error",
                )
            )
        else:
            findings.append(
                (
                    "identity_incomplete",
                    f"{label}: schema 3 install metadata has no project identity",
                    "error",
                )
            )
        return result

    if schema in (None, "1", "2"):
        legacy_schema = schema in ("1", "2")
        if kind and not valid_kind:
            findings.append(
                ("identity_invalid", f"{label}: invalid project_kind {kind!r}", "error")
            )
        if ptype and not valid_type:
            findings.append(
                ("identity_invalid", f"{label}: invalid project_type {ptype!r}", "error")
            )
        if valid_kind and valid_type:
            if valid_kind != valid_type:
                findings.append(
                    (
                        "identity_conflict",
                        f"{label}: project_kind {valid_kind!r} != project_type {valid_type!r}",
                        "error",
                    )
                )
            else:
                result["project_type"] = valid_kind
        elif valid_kind:
            result["project_type"] = valid_kind
        elif valid_type:
            result["project_type"] = valid_type
        if result["project_type"] != "unknown":
            if legacy_schema:
                result["identity_format"] = f"legacy_schema{schema}"
                result["legacy_identity"] = True
            elif valid_kind and not ptype:
                result["identity_format"] = "legacy_project_kind"
                result["legacy_identity"] = True
            else:
                result["identity_format"] = "unscoped_project_type"
        elif legacy_schema:
            result["identity_format"] = f"legacy_schema{schema}"
            result["legacy_identity"] = True
            if not (kind or ptype):
                findings.append(
                    (
                        "identity_unproven",
                        f"{label}: legacy schema {schema} metadata has no project identity",
                        "warning",
                    )
                )
        elif kind or ptype:
            findings.append(
                (
                    "identity_unproven",
                    f"{label}: project identity could not be validated",
                    "warning",
                )
            )
        else:
            findings.append(
                (
                    "identity_unproven",
                    f"{label}: install metadata has no project identity",
                    "warning",
                )
            )
        return result

    findings.append(
        ("install_schema_unknown", f"{label}: unrecognized install schema {schema!r}", "error")
    )
    return result


def _workspace_yaml_identity(
    workspace_root: Path,
    root: Path,
    allowed: list[Path],
    sources: set[str],
) -> dict[str, Any]:
    path = workspace_root / ".meta-flow" / "workspace.yaml"
    if not _authorized(path, allowed) or not path.is_file():
        return {}
    data = load_mapping(path)
    if not isinstance(data, dict):
        return {}
    sources.add(_rel(path, root))
    return data


def _load_manifest_files(
    root: Path, allowed: list[Path]
) -> tuple[dict[str, Any], dict[str, Any], str | None]:
    """Return (files, raw manifest, manifest digest)."""
    manifest_path = root / "dist" / "manifest.json"
    if not _authorized(manifest_path, allowed) or not manifest_path.is_file():
        return {}, {}, None
    payload = load_structured(manifest_path)
    if not isinstance(payload, dict):
        return {}, {}, sha256_file(manifest_path)
    files_raw = payload.get("files")
    files: dict[str, Any] = {}
    if isinstance(files_raw, dict):
        for key, value in files_raw.items():
            rel_key = str(key).replace("\\", "/")
            if isinstance(value, dict):
                files[rel_key] = value
            elif isinstance(value, str):
                files[rel_key] = {"sha256": value}
    return files, payload, sha256_file(manifest_path)


def _load_package(
    root: Path,
    workspace_root: Path,
    allowed: list[Path],
    manifest: dict[str, Any],
    manifest_digest: str | None,
    sources: set[str],
) -> dict[str, Any]:
    name: str | None = None
    version: str | None = None
    dist_dir: Path | None = None
    dist_root = root / "dist"
    if _authorized(dist_root, allowed) and dist_root.is_dir():
        try:
            dist_infos = sorted(dist_root.glob("*.dist-info"))
        except OSError:
            dist_infos = []
        for info_dir in dist_infos:
            metadata = info_dir / "METADATA"
            text = read_text(metadata) if _authorized(metadata, allowed) else None
            if not text:
                continue
            for line in text.splitlines():
                if line.lower().startswith("name:") and name is None:
                    name = line.split(":", 1)[1].strip()
                if line.lower().startswith("version:") and version is None:
                    version = line.split(":", 1)[1].strip()
            if name or version:
                dist_dir = info_dir
                sources.add(_rel(metadata, root))
                break

    manifest_pkg = manifest.get("package") if isinstance(manifest, dict) else None
    if isinstance(manifest_pkg, dict):
        name = manifest_pkg.get("name") or name
        version = manifest_pkg.get("version") or version
    manifest_present = bool(manifest)
    if manifest_present:
        sources.add("dist/manifest.json")

    source_present = False
    source_tree_version: str | None = None
    for rel in SOURCE_TREE_CANDIDATES:
        init_path = workspace_root / rel
        if not _authorized(init_path, allowed) or not init_path.is_file():
            continue
        source_present = True
        text = read_text(init_path)
        if text:
            match = re.search(r"__version__\s*=\s*[\"']([^\"']+)[\"']", text)
            if match:
                source_tree_version = match.group(1)
        sources.add(_rel(init_path, root))
        break

    if manifest_present or dist_dir is not None:
        source_kind = "source" if source_present else "distribution"
    elif source_present:
        source_kind = "source"
    else:
        source_kind = "unknown"

    source_label: str | None = None
    if isinstance(manifest_pkg, dict) and manifest_pkg.get("source"):
        source_label = str(manifest_pkg["source"])
    elif source_kind == "distribution":
        source_label = "distribution"
    elif source_kind == "source":
        source_label = "local-source"

    if version is None and manifest_present:
        # Package metadata may be absent in a bare source tree; never use the
        # repository version as the running version.
        version = None

    return {
        "name": name or "meta-flow",
        "version": version,
        "source_kind": source_kind,
        "source": source_label,
        "provenance_known": source_kind in ("source", "distribution"),
        "manifest_present": manifest_present,
        "manifest_digest": manifest_digest,
        "dist_info": _rel(dist_dir, root) if dist_dir else None,
        "source_tree_version": source_tree_version,
        "confidence": OBSERVED if (manifest_present or dist_dir) else UNPROVEN,
        "role_rules": manifest.get("role_rules") if isinstance(manifest, dict) else None,
        "templates": manifest.get("templates") if isinstance(manifest, dict) else None,
    }


def _legacy_template_content_count(global_dir: Path, allowed: list[Path]) -> int:
    """Count actual template content files in a legacy mirror (no metadata)."""

    if not _authorized(global_dir, allowed) or not global_dir.is_dir():
        return 0
    count = 0
    for dirpath, dirnames, filenames in os.walk(global_dir, followlinks=False):
        dirnames[:] = sorted(
            name for name in dirnames if not name.startswith(".") and name != "__pycache__"
        )
        for name in sorted(filenames):
            if name in ("manifest.json", "manifest.yaml", "VERSION", "template-state.yaml"):
                continue
            if name.endswith((".bak", ".new", ".old")) or ".bak." in name:
                continue
            path = Path(dirpath) / name
            if not _authorized(path, allowed):
                continue
            if path.is_file() or path.is_symlink():
                count += 1
    return count


def _load_template(
    root: Path,
    global_dir: Path,
    allowed: list[Path],
    sources: set[str],
    *,
    template_home: Path | None = None,
    template_layout: str | None = None,
) -> dict[str, Any]:
    home = template_home if template_home is not None else global_dir
    layout = template_layout or resolve_template_home(global_dir)[1]
    if layout == "global_store":
        info = read_template_versions(home, allowed_roots=allowed)
        manifest_path = home / "manifest.yaml"
        version_path = home / "VERSION"
        if _authorized(manifest_path, allowed) and manifest_path.is_file():
            sources.add(_rel(manifest_path, root))
        if _authorized(version_path, allowed) and version_path.is_file():
            sources.add(_rel(version_path, root))
        digest, file_count = compute_template_digest(home, allowed_roots=allowed)
        conflict = info.get("version_conflict")
        metadata_present = bool(
            info.get("manifest_present") or info.get("version_file_present")
        )
        content_present = file_count > 0
        # Metadata-only trees (for example VERSION + manifest.yaml with no
        # managed content) cannot provide a content digest or prove a template.
        content_missing = metadata_present and not content_present
        present = content_present
        version = None if conflict else info.get("version")
        return {
            "present": present,
            "path": _rel(home, root),
            "version": version,
            "template_version": info.get("template_version"),
            "tool_version": info.get("tool_version"),
            "version_file": info.get("version_file"),
            "header": info.get("template_version"),
            "digest": digest if content_present else None,
            "files": file_count,
            "layout": layout,
            "version_conflict": bool(conflict),
            "version_conflict_detail": conflict or "",
            "content_missing": content_missing,
            "digest_missing": content_missing,
            "confidence": (
                OBSERVED
                if present and version
                else (UNPROVEN if (present or metadata_present) else MISSING)
            ),
        }

    manifest_path = global_dir / "manifest.json"
    version_path = global_dir / "VERSION"
    manifest: dict[str, Any] = {}
    header: str | None = None
    manifest_authorized = _authorized(manifest_path, allowed)
    version_authorized = _authorized(version_path, allowed)
    manifest_file_present = manifest_authorized and manifest_path.is_file()
    version_file_present = version_authorized and version_path.is_file()
    if manifest_file_present:
        data = load_structured(manifest_path)
        if isinstance(data, dict):
            manifest = data
        sources.add(_rel(manifest_path, root))
    elif version_file_present:
        text = read_text(version_path)
        if text:
            header = text.strip().splitlines()[0]
        sources.add(_rel(version_path, root))
    version = manifest.get("version") or (header if header else None)
    if version:
        version = extract_version(str(version)) or str(version).strip()
    header = manifest.get("header", header)
    metadata_present = manifest_file_present or version_file_present
    content_files = _legacy_template_content_count(global_dir, allowed)
    content_missing = metadata_present and content_files == 0
    present = content_files > 0
    digest = None if content_missing else manifest.get("digest")
    if not digest and present:
        digest = directory_digest(global_dir, allowed_roots=allowed)
    return {
        "present": present,
        "path": _rel(global_dir, root),
        "version": version,
        "header": header,
        "digest": digest,
        "files": None,
        "layout": "legacy_mirror",
        "version_conflict": False,
        "version_conflict_detail": "",
        "content_missing": content_missing,
        "digest_missing": content_missing,
        "confidence": (
            OBSERVED if present else (UNPROVEN if metadata_present else MISSING)
        ),
    }


def _read_probe(
    probe: dict[str, Any] | Callable[[], Any] | None,
    root: Path,
    allowed: list[Path],
    sources: set[str],
) -> tuple[dict[str, Any], str]:
    data: Any = None
    source = "unavailable"
    if callable(probe):
        try:
            data = probe()
            source = "callable"
        except Exception as exc:  # pragma: no cover - defensive
            data = {"_probe_error": str(exc)}
            source = "callable_error"
    elif isinstance(probe, dict):
        data = probe
        source = "provided"
    else:
        for name in ("cli_probe.json", "probe.json"):
            candidate = root / name
            if not _authorized(candidate, allowed) or not candidate.is_file():
                continue
            loaded = load_structured(candidate)
            if isinstance(loaded, dict):
                data = loaded
                source = f"snapshot:{name}"
                sources.add(name)
                break
    if not isinstance(data, dict):
        return {}, source
    if isinstance(data.get("probe"), dict):
        data = data["probe"]
    return data, source


def _read_anchor(
    role: str,
    role_dir: Path,
    workspace_root: Path,
    root: Path,
    allowed: list[Path],
    project_id: str,
    now: datetime,
    max_age_seconds: float,
    sources: set[str],
    *,
    project_kind: str | None = None,
    session_id: str | None = None,
    host: str | None = None,
    target_role: str | None = None,
) -> AnchorObservation:
    from .session import select_session_anchor

    observation = select_session_anchor(
        role_dir,
        workspace_root,
        root,
        role=role,
        project_id=project_id,
        project_kind=project_kind,
        session_id=session_id,
        host=host,
        allowed=allowed,
        now=now,
        max_age_seconds=max_age_seconds,
        target_role=target_role,
    )
    for path in (
        observation.path,
        observation.static_anchor_path,
        *(candidate.get("path") for candidate in observation.candidates),
    ):
        if path:
            sources.add(str(path))
    return observation


def _load_shared_items(
    workspace_root: Path,
    root: Path,
    allowed: list[Path],
    project_id: str,
    global_dir: Path,
    sources: set[str],
) -> list[SharedItem]:
    items: list[SharedItem] = []
    shared_path = workspace_root / ".meta-flow" / "shared.json"
    raw_items: list[dict[str, Any]] = []
    if _authorized(shared_path, allowed) and shared_path.is_file():
        data = load_structured(shared_path)
        sources.add(_rel(shared_path, root))
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            raw_items = [item for item in data["items"] if isinstance(item, dict)]
    if not raw_items:
        raw_items = [
            {
                "item_id": "global_templates",
                "kind": "global_templates",
                "path": _rel(global_dir, root),
                "consumers": [{"project_id": project_id, "access": "read_write"}],
                "uninspected_consumers": [],
            },
            {
                "item_id": "distribution",
                "kind": "distribution",
                "path": "dist",
                "consumers": [{"project_id": project_id, "access": "read_write"}],
                "uninspected_consumers": [],
            },
        ]
    for item in raw_items:
        consumers = item.get("consumers")
        if not isinstance(consumers, list):
            consumers = []
        normalized_consumers = [
            {
                "project_id": str(c.get("project_id", "")) if isinstance(c, dict) else str(c),
                "access": str(c.get("access", "unknown")) if isinstance(c, dict) else "unknown",
            }
            for c in consumers
        ]
        uninspected = item.get("uninspected_consumers")
        if not isinstance(uninspected, list):
            uninspected = []
        uninspected = [str(c) for c in uninspected]
        impact_known = bool(item.get("impact_known", True)) and not uninspected
        modify_allowed = bool(item.get("modify_allowed", True)) and impact_known
        access = str(item.get("read_write") or "")
        if not access:
            accesses = {c["access"] for c in normalized_consumers}
            if accesses & {"read_write", "write"}:
                access = "read_write"
            elif "read" in accesses:
                access = "read"
            else:
                access = "unknown"
        reason = str(item.get("reason") or "")
        if not modify_allowed and not reason:
            if uninspected:
                reason = "unknown impact: uninspected consumers " + ", ".join(sorted(uninspected))
            else:
                reason = "unknown impact: shared item must not be modified"
        path_rel = str(item.get("path") or "")
        if path_rel.startswith("/"):
            path_rel = _norm_path(path_rel, root)
        items.append(
            SharedItem(
                item_id=str(item.get("item_id") or item.get("id") or "shared"),
                kind=str(item.get("kind") or "shared"),
                path=path_rel,
                consumers=normalized_consumers,
                uninspected_consumers=uninspected,
                impact_known=impact_known,
                modify_allowed=modify_allowed,
                read_write=access,
                reason=reason,
            )
        )
    return items


def _aggregate_confidence(values: list[str]) -> str:
    order = [OBSERVED, STATIC, UNPROVEN, MISSING, STALE_COPY, MISMATCHED]
    worst = OBSERVED
    for value in values:
        if value in order and order.index(value) > order.index(worst):
            worst = value
    return worst


def _apply_observation(
    observation: dict[str, Any],
    command: dict[str, Any],
    package: dict[str, Any],
    template: dict[str, Any],
) -> None:
    if obs_version := observation.get("running_version"):
        command["running_version"] = str(obs_version)
        command["running_version_source"] = "cli:inventory"
        command["confidence"] = OBSERVED
    if isinstance(observation.get("program"), dict):
        for key in ("executable", "loaded_from", "resolution_chain"):
            if key in observation["program"]:
                command[key] = observation["program"][key]
    if isinstance(observation.get("package"), dict):
        for key in ("name", "version", "source", "source_kind"):
            if key in observation["package"]:
                package[key] = observation["package"][key]
        package["confidence"] = OBSERVED
    if isinstance(observation.get("template"), dict):
        for key in ("version", "header", "digest"):
            if key in observation["template"]:
                template[key] = observation["template"][key]
        template["confidence"] = OBSERVED


def Inspect(
    machine_alias: str,
    project_binding: str | None,
    scope: str = "project",
    host: str = "auto",
    **kwargs: Any,
) -> InventoryReport:
    """Public SPEC-R5-SCAN ``Inspect`` entry point."""
    return inspect(machine_alias, project_binding, scope, host, **kwargs)


def inspect(
    machine_alias: str,
    project_binding: str | None,
    scope: str = "project",
    host: str = "auto",
    *,
    snapshot_root: str | os.PathLike[str] | None = None,
    root: str | os.PathLike[str] | None = None,
    workspace_rel: str = "workspace",
    global_templates_rel: str = "home/.meta-flow/templates",
    authorized_roots: list[str | os.PathLike[str]] | None = None,
    probe: dict[str, Any] | Callable[[], Any] | None = None,
    now: datetime | str | None = None,
    anchor_max_age_seconds: float = 7200,
    boundary_config: dict[str, Any] | None = None,
    session_id: str | None = None,
) -> InventoryReport:
    """Inspect one machine's installation read-only and return a report."""
    now_dt = utc_now(now)
    root_path = Path(
        snapshot_root or root or os.environ.get("MF_INVENTORY_SNAPSHOT_ROOT", ".")
    ).resolve()
    if authorized_roots is not None:
        # Explicit authorized_roots (including an empty list) is authoritative;
        # an empty list means no readable roots and fails closed.
        allowed = [
            Path(p).resolve() if Path(p).is_absolute() else (root_path / p).resolve()
            for p in authorized_roots
        ]
    else:
        allowed = [root_path]

    workspace_root = root_path / workspace_rel
    if not workspace_root.is_dir():
        workspace_root = root_path
    global_dir = root_path / global_templates_rel
    template_home, template_layout = resolve_template_home(global_dir)

    sources: set[str] = set()
    sanitizer = Sanitizer(roots=[str(root_path)], alias=machine_alias)

    digest_before = directory_digest(root_path, allowed)

    findings: list[Finding] = []

    # Workspace-level install metadata (legacy schema 1 project_kind or
    # canonical schema 3 project_kind/project_type are kept distinct).
    workspace_meta = _parse_install_metadata(
        workspace_root / ".meta-flow" / "install.yaml", allowed
    )
    if not workspace_meta:
        workspace_meta = _parse_install_metadata(
            workspace_root / ".meta-flow" / "install.json", allowed
        )
    if workspace_meta:
        for name in ("install.yaml", "install.json"):
            _note_source(sources, workspace_root / ".meta-flow" / name, root_path, allowed)

    workspace_cls = _classify_install_metadata(workspace_meta, label="workspace")
    for code, detail, severity in workspace_cls["findings"]:
        findings.append(Finding(code=code, detail=detail, severity=severity))
    metadata_pid = workspace_cls["project_id"]
    ws_yaml = _workspace_yaml_identity(workspace_root, root_path, allowed, sources)
    yaml_pid = _meta_text(ws_yaml.get("project_id"))
    yaml_kind = _meta_text(ws_yaml.get("project_kind"))
    if ws_yaml and workspace_meta:
        if metadata_pid and yaml_pid and str(metadata_pid) != str(yaml_pid):
            findings.append(
                Finding(
                    code="identity_conflict",
                    detail=(
                        f"install metadata project_id {metadata_pid!r} != "
                        f"workspace.yaml {yaml_pid!r}"
                    ),
                    severity="error",
                )
            )
        if (
            workspace_cls["project_type"] != "unknown"
            and yaml_kind in VALID_PROJECT_KINDS
            and yaml_kind != workspace_cls["project_type"]
        ):
            findings.append(
                Finding(
                    code="identity_conflict",
                    detail=(
                        f"install metadata project_type {workspace_cls['project_type']!r} != "
                        f"workspace.yaml project_kind {yaml_kind!r}"
                    ),
                    severity="error",
                )
            )
    if not workspace_meta and ws_yaml:
        if yaml_pid:
            metadata_pid = yaml_pid
        if yaml_kind in VALID_PROJECT_KINDS:
            workspace_cls["project_type"] = yaml_kind
            workspace_cls["identity_format"] = "workspace_yaml"
        elif yaml_kind:
            findings.append(
                Finding(
                    code="identity_invalid",
                    detail=f"workspace.yaml invalid project_kind {yaml_kind!r}",
                    severity="error",
                )
            )

    project_id = str(metadata_pid) if metadata_pid else _derive_project_id(project_binding)
    project_type = workspace_cls["project_type"]
    install_scope_default = workspace_cls["install_scope"] or "unknown"
    delivery = workspace_cls["delivery"]
    install_schema = workspace_cls["install_schema"]
    identity_format = workspace_cls["identity_format"]
    legacy_identity = workspace_cls["legacy_identity"]

    if project_binding and metadata_pid and str(project_binding) != str(metadata_pid):
        # A plain binding string that names a different project is a binding error.
        binding_text = str(project_binding)
        is_path_like = "/" in binding_text or "\\" in binding_text
        if not is_path_like:
            findings.append(
                Finding(
                    code="binding_mismatch",
                    detail=(
                        f"project binding {binding_text!r} does not match "
                        f"install metadata project_id {metadata_pid!r}"
                    ),
                    severity="error",
                )
            )
            project_id = str(metadata_pid)

    manifest_files, manifest, manifest_digest = _load_manifest_files(root_path, allowed)
    package = _load_package(root_path, workspace_root, allowed, manifest, manifest_digest, sources)
    role_dirs = _resolve_role_dirs(workspace_root, ws_yaml, project_id)
    template = _load_template(
        root_path,
        global_dir,
        allowed,
        sources,
        template_home=template_home,
        template_layout=template_layout,
    )
    if template.get("version_conflict"):
        findings.append(
            Finding(
                code="template_version_conflict",
                detail=str(template.get("version_conflict_detail") or "template version conflict"),
                severity="error",
                path=str(template.get("path") or ""),
            )
        )
    if template.get("content_missing") or (
        template.get("present") and not template.get("digest")
    ):
        findings.append(
            Finding(
                code="template_digest_missing",
                detail=(
                    "observed template content digest missing (empty template)"
                    if template.get("content_missing")
                    else "observed template content digest missing"
                ),
                severity="error",
                path=str(template.get("path") or ""),
            )
        )

    if _install_artifacts_expected(root_path, package, allowed):
        derived_probe = _observe_installed_probe(
            root_path,
            workspace_root,
            role_dirs,
            allowed,
            package,
            template_home,
            template_layout,
        )
        if derived_probe is not None:
            probe_data = derived_probe
            probe_source = "install_artifacts"
            sources.add("bin/mf")
            if dist_info := package.get("dist_info"):
                sources.add(f"{dist_info}/METADATA")
        else:
            # Missing/inconsistent executable or metadata on a real install is
            # unproven evidence; never fall back to a caller/test probe claim.
            probe_data, probe_source = {}, "unavailable"
    else:
        probe_data, probe_source = _read_probe(probe, root_path, allowed, sources)
    capabilities: dict[str, Any] = {}
    raw_caps = probe_data.get("capabilities")
    if isinstance(raw_caps, dict):
        capabilities.update(raw_caps)
    inventory_command = probe_data.get("inventory_command")
    if inventory_command is None:
        inventory_command = capabilities.get("inventory_command")
    if inventory_command is None:
        inventory_command = False
    capabilities["inventory_command"] = bool(inventory_command)
    capabilities["capability_source"] = probe_source
    if probe_data.get("_probe_error"):
        capabilities["probe_error"] = sanitize_text(str(probe_data["_probe_error"]))

    running_version = probe_data.get("running_version") or extract_version(
        str(probe_data.get("version_output") or "")
    )
    if running_version:
        running_version = str(running_version)
    resolution_chain = probe_data.get("resolution_chain")
    if isinstance(resolution_chain, list):
        resolution_chain = [_norm_path(item, root_path) for item in resolution_chain]
    else:
        resolution_chain = []
    executable = _norm_path(probe_data.get("executable"), root_path)
    loaded_from = _norm_path(probe_data.get("loaded_from"), root_path)
    if not executable:
        binary = root_path / "bin" / "mf"
        if _authorized(binary, allowed) and binary.exists():
            executable = _rel(binary, root_path)
            if not resolution_chain:
                resolution_chain = [executable]
            if not loaded_from:
                loaded_from = (
                    _norm_path(Path(os.path.realpath(str(binary))), root_path)
                    if binary.is_symlink()
                    else executable
                )
    command = {
        "name": str(probe_data.get("command_name") or "mf"),
        "executable": executable or None,
        "resolution_chain": resolution_chain,
        "loaded_from": loaded_from or None,
        "running_version": running_version,
        "running_version_source": (
            "install_artifacts"
            if probe_source == "install_artifacts"
            else "cli_probe"
            if probe_source in ("callable", "provided", "snapshot:cli_probe.json")
            else "version_output"
            if probe_data.get("version_output")
            else "unproven"
        )
        if running_version
        else "unproven",
        "matches_package": None,
        "confidence": (
            UNPROVEN
            if not running_version
            else STATIC
            if probe_source == "install_artifacts"
            else OBSERVED
        ),
    }

    # Record the capability question outcome; when the new CLI is available and
    # returns an observation, use it as observed evidence.
    observation = probe_data.get("observation")
    if capabilities["inventory_command"] and isinstance(observation, dict):
        capabilities["observation_used"] = True
        _apply_observation(observation, command, package, template)
        sources.add("cli:inventory")
    elif capabilities["inventory_command"]:
        capabilities["observation_used"] = False

    if command["running_version"] and package.get("version"):
        cmp = compare_versions(command["running_version"], package["version"])
        if cmp is not None and cmp != 0:
            command["matches_package"] = False
            findings.append(
                Finding(
                    code="command_package_mismatch",
                    detail=(
                        f"running version {command['running_version']} differs from "
                        f"package metadata version {package['version']}"
                    ),
                    severity="error",
                    path=command.get("executable") or "",
                )
            )
        elif cmp == 0:
            command["matches_package"] = True

    # Template vs distribution manifest (managed mirror lag is informational).
    if isinstance(package.get("templates"), dict):
        dist_tpl = package["templates"]
        template["distribution_version"] = dist_tpl.get("version")
        if template.get("version") and dist_tpl.get("version"):
            template["behind_distribution"] = version_lt(
                template.get("version"), dist_tpl.get("version")
            )
        elif dist_tpl.get("version") and not template.get("version"):
            template["distribution_version"] = dist_tpl.get("version")

    shared_global_dir = template_home if template_layout == "global_store" else global_dir
    shared_items = _load_shared_items(
        workspace_root, root_path, allowed, project_id, shared_global_dir, sources
    )

    # Directories for the four roles (resolved from workspace metadata).
    directories: list[Any] = []
    hosts_detected: list[str] = []
    role_filter = None
    if scope.startswith("role:"):
        role_filter = scope.split(":", 1)[1].strip().lower() or None
    for role, rel_dir, role_dir in role_dirs:
        if role_filter and role != role_filter:
            continue
        if not _authorized(role_dir, allowed) or not role_dir.is_dir():
            continue
        meta = _parse_install_metadata(role_dir / ".meta-flow" / "install.yaml", allowed)
        if not meta:
            meta = _parse_install_metadata(role_dir / ".meta-flow" / "install.json", allowed)
        if meta:
            for name in ("install.yaml", "install.json"):
                _note_source(sources, role_dir / ".meta-flow" / name, root_path, allowed)
        dir_cls = _classify_install_metadata(meta, label=f"role {role}")
        dir_identity_findings = [
            Finding(
                code=code,
                detail=detail,
                severity=severity,
                path=rel_dir if rel_dir != "." else ".",
                role=role,
            )
            for code, detail, severity in dir_cls["findings"]
        ]
        dir_pid = str(dir_cls["project_id"] or project_id)
        if meta:
            if dir_cls["project_type"] != "unknown":
                dir_type = dir_cls["project_type"]
            elif dir_cls["install_schema"] in ("3",):
                dir_type = "unknown"
            else:
                dir_type = project_type
            dir_scope = str(dir_cls["install_scope"] or install_scope_default)
            dir_delivery = dir_cls["delivery"] or delivery
            dir_schema = dir_cls["install_schema"]
            dir_identity_format = dir_cls["identity_format"]
            dir_legacy = bool(dir_cls["legacy_identity"] or legacy_identity)
        else:
            dir_type = project_type
            dir_scope = str(install_scope_default)
            dir_delivery = delivery
            dir_schema = install_schema
            dir_identity_format = identity_format
            dir_legacy = legacy_identity
        if dir_pid != project_id:
            findings.append(
                Finding(
                    code="binding_mismatch",
                    detail=(
                        f"role directory {rel_dir} project_id {dir_pid!r} "
                        f"does not match {project_id!r}"
                    ),
                    severity="error",
                    path=rel_dir,
                    role=role,
                )
            )
        # Install evidence is either metadata above or a role host entry.  A
        # contract skeleton such as ``.meta-flow/role.yaml`` is workspace
        # metadata, not proof of an installed designer role.
        if not meta and not any(
            (role_dir / marker).exists()
            for marker in (
                "CLAUDE.md",
                "AGENTS.md",
                ".claude",
                ".codex",
            )
        ):
            continue

        dir_digest_before = directory_digest(role_dir, allowed)
        detected_hosts = entries_mod.detect_hosts(role_dir, role, allowed)
        hosts_detected.extend(h for h in detected_hosts if h not in hosts_detected)

        dir_entries, dir_findings, parent_records, load_order = entries_mod.scan_entries(
            role,
            role_dir,
            workspace_root,
            root_path,
            allowed,
            manifest_files=manifest_files,
            hosts_filter=host,
            legacy_identity=dir_legacy,
            legacy_role=role,
        )
        dir_findings = list(dir_identity_findings) + dir_findings
        dir_hosts = sorted({entry.host for entry in dir_entries}) or detected_hosts
        if host not in ("auto", "any", None):
            dir_hosts = [h for h in dir_hosts if h == host]

        dir_skills, skill_findings = entries_mod.scan_skills(
            role,
            role_dir,
            workspace_root,
            root_path,
            allowed,
            dir_hosts,
            global_dir,
            manifest_files=manifest_files,
            template_home=template_home,
            template_layout=template_layout,
        )
        entries_mod.resolve_skill_references(dir_entries, dir_skills, skill_findings)
        dir_findings.extend(skill_findings)
        for entry in dir_entries:
            if entry.present:
                sources.add(entry.path)
        for skill in dir_skills:
            if skill.present:
                sources.add(skill.path)

        boundary = collect_boundary(
            role_dir,
            workspace_root,
            root_path,
            allowed,
            explicit_config=boundary_config,
        )
        for key in ("text_baseline", "effective_snapshot", "local_process_area"):
            path_value = boundary.__dict__[key].get("path") or boundary.__dict__[key].get("root")
            if path_value:
                _note_source(sources, root_path / str(path_value), root_path, allowed)
        if boundary.effective_snapshot.get("path"):
            _note_source(
                sources,
                root_path / str(boundary.effective_snapshot["path"]),
                root_path,
                allowed,
            )
        _note_source(sources, workspace_root / ".meta-flow" / "boundary.json", root_path, allowed)
        _note_source(sources, role_dir / ".meta-flow" / "boundary.json", root_path, allowed)

        anchor = _read_anchor(
            role,
            role_dir,
            workspace_root,
            root_path,
            allowed,
            dir_pid,
            now_dt,
            anchor_max_age_seconds,
            sources,
            project_kind=dir_type if dir_type in VALID_PROJECT_KINDS else None,
            session_id=session_id,
            host=host,
            target_role=role_filter,
        )
        if anchor.status in ("stale", "mismatch", "old_path"):
            dir_findings.append(
                Finding(
                    code=(
                        "anchor_stale"
                        if anchor.status == "stale"
                        else "anchor_old_path"
                        if anchor.status == "old_path"
                        else "anchor_mismatch"
                    ),
                    detail="; ".join(anchor.reasons) or anchor.status,
                    severity="error",
                    path=anchor.path or "",
                    role=role,
                )
            )
        elif anchor.status == "missing":
            dir_findings.append(
                Finding(
                    code="anchor_missing",
                    detail=(
                        "session anchor missing"
                        + (
                            "; static install record is not a session anchor"
                            if anchor.static_anchor_present
                            else ""
                        )
                    ),
                    severity="warning",
                    role=role,
                )
            )
            if anchor.static_anchor_present:
                dir_findings.append(
                    Finding(
                        code="static_install_anchor_not_session",
                        detail=(
                            "static install record "
                            f"{anchor.static_anchor_path or ''} cannot prove a live session"
                        ),
                        severity="warning",
                        path=anchor.static_anchor_path or "",
                        role=role,
                    )
                )

        dir_digest_after = directory_digest(role_dir, allowed)
        confidence = {
            "entries": _aggregate_confidence(
                [entry.confidence for entry in dir_entries] or [MISSING]
            ),
            "skills": _aggregate_confidence(
                [skill.confidence for skill in dir_skills if skill.effective] or [MISSING]
            ),
            "anchor": anchor.confidence,
        }
        directories.append(
            {
                "role": role,
                "relative_path": rel_dir,
                "project_id": dir_pid,
                "project_type": dir_type,
                "install_scope": dir_scope,
                "delivery": str(dir_delivery) if dir_delivery else None,
                "hosts_installed": dir_hosts,
                "entries": dir_entries,
                "skills": dir_skills,
                "anchor": anchor,
                "boundary": boundary,
                "load_order": load_order,
                "parent_entries": parent_records,
                "findings": dir_findings,
                "confidence": confidence,
                "directory_digest_before": dir_digest_before,
                "directory_digest_after": dir_digest_after,
                "install_schema": dir_schema,
                "identity_format": dir_identity_format,
                "legacy_identity": dir_legacy,
            }
        )
        findings.extend(dir_findings)

    digest_after = directory_digest(root_path, allowed)
    read_only_verified = digest_before == digest_after
    if not read_only_verified:
        findings.append(
            Finding(
                code="read_only_violation",
                detail="snapshot digest changed during Inspect",
                severity="error",
            )
        )

    report = InventoryReport(
        generated_at=iso(now_dt),
        machine_alias=machine_alias,
        project_binding=str(project_binding) if project_binding is not None else None,
        project_id=project_id,
        project_type=project_type,
        install_scope=install_scope_default,
        delivery=delivery,
        requested_scope=scope,
        requested_host=host,
        hosts_detected=hosts_detected,
        reachable=True,
        capabilities=capabilities,
        command=command,
        package=package,
        template=template,
        fields=[],
        directories=[],  # populated below from dicts
        shared_items=shared_items,
        findings=findings,
        directory_digest_before=digest_before,
        directory_digest_after=digest_after,
        read_only_verified=read_only_verified,
        redaction={
            "absolute_paths_replaced": sanitizer.counts["paths"],
            "secrets_redacted": sanitizer.counts["secrets"],
            "authorized_roots": [
                _rel(a, root_path) if is_within(a, root_path) else sanitize_path(str(a))
                for a in allowed
            ],
        },
        sources=sorted(sources),
        install_schema=install_schema,
        identity_format=identity_format,
        legacy_identity=legacy_identity,
        _raw_roots=[str(root_path)] + [str(a) for a in allowed],
    )
    # Convert directory dicts into typed observations.
    from .models import DirectoryObservation

    report.directories = [
        DirectoryObservation(**item) if isinstance(item, dict) else item for item in directories
    ]
    report.fields = _build_fields(report)
    return report


def _build_fields(report: InventoryReport) -> list[FieldEvidence]:
    fields: list[FieldEvidence] = []
    fields.append(
        FieldEvidence(
            field="machine_alias",
            value=report.machine_alias,
            confidence=OBSERVED,
            source="request",
        )
    )
    meta_conf = OBSERVED if report.project_type != "unknown" else UNPROVEN
    fields.append(
        FieldEvidence(
            field="project_binding",
            value={
                "project_id": report.project_id,
                "project_type": report.project_type,
                "install_scope": report.install_scope,
                "delivery": report.delivery,
                "install_schema": report.install_schema,
                "identity_format": report.identity_format,
                "legacy_identity": report.legacy_identity,
            },
            confidence=meta_conf,
            source="install metadata",
        )
    )
    fields.append(
        FieldEvidence(
            field="capabilities",
            value={
                "inventory_command": report.capabilities.get("inventory_command"),
                "capability_source": report.capabilities.get("capability_source"),
            },
            confidence=OBSERVED
            if report.capabilities.get("capability_source") not in (None, "unavailable")
            else UNPROVEN,
            source=str(report.capabilities.get("capability_source", "unavailable")),
        )
    )
    command = report.command
    fields.append(
        FieldEvidence(
            field="command",
            value={
                "name": command.get("name"),
                "executable": command.get("executable"),
                "resolution_chain": command.get("resolution_chain"),
                "loaded_from": command.get("loaded_from"),
                "running_version": command.get("running_version"),
                "matches_package": command.get("matches_package"),
            },
            confidence=(
                MISMATCHED
                if command.get("matches_package") is False
                else command.get("confidence", UNPROVEN)
            ),
            source=str(command.get("running_version_source", "unproven")),
        )
    )
    package = report.package
    fields.append(
        FieldEvidence(
            field="package",
            value={
                "name": package.get("name"),
                "version": package.get("version"),
                "source_kind": package.get("source_kind"),
                "source": package.get("source"),
                "source_tree_version": package.get("source_tree_version"),
            },
            confidence=package.get("confidence", UNPROVEN),
            source="distribution manifest/metadata",
        )
    )
    template = report.template
    tpl_conf = template.get("confidence", MISSING)
    pkg_templates = package.get("templates")
    if (
        template.get("version")
        and isinstance(pkg_templates, dict)
        and pkg_templates.get("version")
        and template.get("behind_distribution")
    ):
        tpl_conf = STATIC
    fields.append(
        FieldEvidence(
            field="global_template",
            value={
                "version": template.get("version"),
                "header": template.get("header"),
                "digest": template.get("digest"),
                "behind_distribution": template.get("behind_distribution"),
                "layout": template.get("layout"),
                "template_version": template.get("template_version"),
                "files": template.get("files"),
                "version_conflict": template.get("version_conflict"),
            },
            confidence=tpl_conf,
            source=str(template.get("path", "")),
        )
    )
    for directory in report.directories:
        entries_summary: dict[str, list[str]] = {}
        for entry in directory.entries:
            entries_summary.setdefault(entry.host, []).append(f"{entry.kind}:{entry.path}")
        fields.append(
            FieldEvidence(
                field=f"entries.{directory.role}",
                value={
                    "hosts": directory.hosts_installed,
                    "entries": entries_summary,
                    "load_order": directory.load_order,
                },
                confidence=directory.confidence.get("entries", UNPROVEN),
                source=directory.relative_path,
            )
        )
        effective_skills: dict[str, dict[str, dict[str, Any]]] = {}
        for skill in directory.skills:
            if skill.effective and skill.present:
                effective_skills.setdefault(skill.host or "", {})[skill.name] = {
                    "path": skill.path,
                    "version": skill.version,
                    "shadowed": skill.shadowed,
                    "parent_shadowing": skill.parent_shadowing,
                }
        fields.append(
            FieldEvidence(
                field=f"skills.{directory.role}",
                value=effective_skills,
                confidence=directory.confidence.get("skills", UNPROVEN),
                source=directory.relative_path,
            )
        )
        fields.append(
            FieldEvidence(
                field=f"anchor.{directory.role}",
                value={
                    "status": directory.anchor.status,
                    "fresh": directory.anchor.fresh,
                    "session_id": directory.anchor.session_id,
                    "age_seconds": directory.anchor.age_seconds,
                    "reasons": directory.anchor.reasons,
                    "selection_source": directory.anchor.selection_source,
                    "static_anchor_present": directory.anchor.static_anchor_present,
                    "root_bound": directory.anchor.root_bound,
                    "workspace_bound": directory.anchor.workspace_bound,
                },
                confidence=directory.anchor.confidence,
                source=directory.anchor.path or "",
            )
        )
        boundary = directory.boundary
        fields.extend(
            [
                FieldEvidence(
                    field=f"boundary.text_baseline.{directory.role}",
                    value=boundary.text_baseline,
                    confidence=boundary.text_baseline.get("confidence", UNPROVEN),
                    source=str(boundary.text_baseline.get("root", "")),
                ),
                FieldEvidence(
                    field=f"boundary.snapshot.{directory.role}",
                    value=boundary.effective_snapshot,
                    confidence=boundary.effective_snapshot.get("confidence", MISSING),
                    source=str(boundary.effective_snapshot.get("path", "")),
                ),
                FieldEvidence(
                    field=f"boundary.local_process_area.{directory.role}",
                    value=boundary.local_process_area,
                    confidence=boundary.local_process_area.get("confidence", MISSING),
                    source=str(boundary.local_process_area.get("path", "")),
                ),
                FieldEvidence(
                    field=f"boundary.archive.{directory.role}",
                    value={
                        "configured": boundary.archive.get("configured"),
                        "mode": boundary.archive.get("mode"),
                        "backend": boundary.archive.get("backend"),
                        "reachable": boundary.archive.get("reachable"),
                    },
                    confidence=boundary.archive.get("confidence", UNPROVEN),
                    source=str(boundary.archive.get("endpoint_alias") or "local"),
                ),
                FieldEvidence(
                    field=f"boundary.continuation.{directory.role}",
                    value={
                        "missing_continuation_inputs": boundary.missing_continuation_inputs,
                        "missing_old_logs": boundary.missing_old_logs,
                    },
                    confidence=OBSERVED,
                    source=directory.relative_path,
                ),
            ]
        )
    if report.shared_items:
        fields.append(
            FieldEvidence(
                field="shared_items",
                value=[
                    {
                        "item_id": item.item_id,
                        "path": item.path,
                        "read_write": item.read_write,
                        "consumers": item.consumers,
                        "uninspected_consumers": item.uninspected_consumers,
                        "modify_allowed": item.modify_allowed,
                    }
                    for item in report.shared_items
                ],
                confidence=OBSERVED,
                source="shared inventory",
            )
        )
    fields.append(
        FieldEvidence(
            field="read_only",
            value={
                "digest_before": report.directory_digest_before,
                "digest_after": report.directory_digest_after,
                "verified": report.read_only_verified,
            },
            confidence=OBSERVED if report.read_only_verified else MISMATCHED,
            source="directory digest",
        )
    )
    return fields

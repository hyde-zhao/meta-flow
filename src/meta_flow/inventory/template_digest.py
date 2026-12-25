"""Global template layout observation and candidate template digest.

The real ``global_store`` layout writes::

    <home>/.meta-flow/manifest.yaml
    <home>/.meta-flow/VERSION
    <home>/.meta-flow/templates/{standards,skills,artifacts}/...
    <home>/.meta-flow/templates/{CLAUDE.*.md,workspace/**,README.project.md}
    <home>/.meta-flow/agents/*.md
    <home>/.meta-flow/schemas/*.json

Older fixtures/tests used a simplified ``templates/`` mirror with
``manifest.json``.  :func:`resolve_template_home` recognises both layouts.

Template digest rule (shared by observation and candidate computation):

* walk only the managed template trees ``templates``, ``agents`` and
  ``schemas`` below the global home (never the whole home directory, so
  credentials or private files outside those trees are never read);
* ignore metadata/state files, backup copies (``.bak/.new/.old``) and
  secret-like file names;
* sort files by POSIX relative path (relative to the global home) and hash
  ``"<rel>:<sha256>"`` lines joined by ``"\\n"``.

``compute_candidate_template_manifest`` is the minimal interface for T033:
run ``global_store.bootstrap`` for the candidate package in an isolated temp
home (real service, no observed snapshot), then call it with that staged
``<home>/.meta-flow`` path; place the returned ``version`` and ``digest`` into
the candidate manifest ``templates`` field.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from .fsutil import is_within, load_structured, read_text, sha256_file, sha256_text

MANAGED_TEMPLATE_DIRS = ("templates", "agents", "schemas")
MANAGED_TEMPLATE_METADATA = ("manifest.yaml", "VERSION")
_SKIP_NAMES = {
    "manifest.yaml",
    "manifest.json",
    "VERSION",
    "template-state.yaml",
}
_BACKUP_SUFFIXES = (".bak", ".new", ".old")
_SECRET_NAME_RE = re.compile(
    r"(?i)(^|/)(\.env(\..*)?|credentials?(\..*)?|secrets?(\..*)?|tokens?(\..*)?|"
    r"[^/]+\.(pem|key|p12|pfx))$"
)


def _allowed(path: Path, allowed: Sequence[Path] | None) -> bool:
    # ``None`` means no confinement (existing callers); an explicit empty list
    # means "no authorised roots" and must fail closed, never read everything.
    if allowed is None:
        return True
    return any(is_within(path, root) for root in allowed)


def _looks_global_store(path: Path) -> bool:
    has_metadata = (path / "manifest.yaml").is_file() or (path / "VERSION").is_file()
    has_managed_tree = any((path / subdir).is_dir() for subdir in MANAGED_TEMPLATE_DIRS)
    if has_managed_tree and has_metadata:
        return True
    return (path / "templates").is_dir() and (
        (path / "agents").is_dir() or (path / "schemas").is_dir()
    )


def resolve_template_home(global_dir: str | os.PathLike[str]) -> tuple[Path, str]:
    """Return ``(template_home, layout)`` for a global template path.

    ``layout`` is ``"global_store"`` for the real ``~/.meta-flow`` layout or
    ``"legacy_mirror"`` for the simplified ``templates/manifest.json`` mirror.
    """

    path = Path(global_dir)
    if (path / "manifest.json").is_file():
        return path, "legacy_mirror"
    if _looks_global_store(path):
        return path, "global_store"
    if path.name == "templates" and _looks_global_store(path.parent):
        return path.parent, "global_store"
    return path, "legacy_mirror"


def _normalized_version(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


def read_template_versions(
    global_home: str | os.PathLike[str],
    *,
    allowed_roots: Iterable[str | os.PathLike[str]] | None = None,
) -> dict[str, Any]:
    """Read version metadata from the real global store layout (read-only)."""

    home = Path(global_home)
    allowed = [Path(p) for p in allowed_roots] if allowed_roots is not None else None
    manifest_path = home / "manifest.yaml"
    version_path = home / "VERSION"
    manifest_present = manifest_path.is_file() and _allowed(manifest_path, allowed)
    version_file_present = version_path.is_file() and _allowed(version_path, allowed)
    manifest: dict[str, Any] = {}
    if manifest_present:
        data = load_structured(manifest_path)
        if isinstance(data, dict):
            manifest = data
    version_file: str | None = None
    if version_file_present:
        text = read_text(version_path) or ""
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        version_file = lines[0] if lines else None
    tool_version = _normalized_version(
        manifest.get("tool_version") or manifest.get("version")
    )
    template_version = _normalized_version(manifest.get("template_version"))
    version_conflict: str | None = None
    if tool_version and version_file:
        tool_norm = tool_version.strip()
        file_norm = version_file.strip()
        if tool_norm != file_norm:
            version_conflict = (
                f"manifest.yaml tool_version={tool_norm!r} != VERSION {file_norm!r}"
            )
    return {
        "manifest_present": manifest_present,
        "version_file_present": version_file_present,
        "tool_version": tool_version,
        "version_file": version_file,
        "template_version": template_version,
        "version": tool_version or version_file,
        "version_conflict": version_conflict,
    }


def managed_template_files(
    global_home: str | os.PathLike[str],
    *,
    allowed_roots: Iterable[str | os.PathLike[str]] | None = None,
) -> list[tuple[str, str]]:
    """Return sorted ``(relative_path, sha256)`` for managed template files."""

    home = Path(global_home)
    allowed = [Path(p) for p in allowed_roots] if allowed_roots is not None else None
    entries: list[tuple[str, str]] = []
    for subdir in MANAGED_TEMPLATE_DIRS:
        base = home / subdir
        if not base.is_dir() or not _allowed(base, allowed):
            continue
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            dirnames[:] = sorted(
                name
                for name in dirnames
                if not name.startswith(".") and name not in ("__pycache__",)
            )
            for name in sorted(filenames):
                if name in _SKIP_NAMES:
                    continue
                if name.endswith(_BACKUP_SUFFIXES) or ".bak." in name:
                    continue
                path = Path(dirpath) / name
                if not _allowed(path, allowed):
                    continue
                try:
                    rel = path.relative_to(home).as_posix()
                except ValueError:
                    continue
                if _SECRET_NAME_RE.search(rel):
                    continue
                if path.is_symlink():
                    try:
                        target = os.readlink(path)
                    except OSError:
                        continue
                    entries.append((rel, "L:" + sha256_text(str(target))))
                    continue
                if not path.is_file():
                    continue
                digest = sha256_file(path)
                if digest is None:
                    continue
                entries.append((rel, digest))
    entries.sort(key=lambda item: item[0])
    return entries


def compute_template_digest(
    global_home: str | os.PathLike[str],
    *,
    allowed_roots: Iterable[str | os.PathLike[str]] | None = None,
) -> tuple[str, int]:
    """Return ``(canonical_digest, file_count)`` for a global template home."""

    files = managed_template_files(global_home, allowed_roots=allowed_roots)
    payload = "\n".join(f"{rel}:{sha}" for rel, sha in files)
    return sha256_text(payload), len(files)


def compute_candidate_template_manifest(
    template_home: str | os.PathLike[str],
    version: str | None = None,
    *,
    allowed_roots: Iterable[str | os.PathLike[str]] | None = None,
) -> dict[str, Any]:
    """Compute candidate manifest ``templates`` fields independently.

    Actual parameters:
      * ``template_home``: staged candidate global-store home directory (same
        layout as ``<home>/.meta-flow``); must resolve to ``global_store``.
      * ``version``: expected candidate version (e.g. ``1.5.0``).  When both
        the staged tree and this argument declare a version they must match;
        when omitted the staged tree version is used.
      * ``allowed_roots``: optional read confinement roots.

    Returns ``{"version", "digest", "files", "layout", "tool_version",
    "template_version"}``.  Callers must not substitute the observed snapshot
    digest here: the digest is computed from the candidate's own staged tree.
    """

    home, layout = resolve_template_home(template_home)
    if layout != "global_store":
        raise ValueError(
            f"candidate template source must use the global_store layout: {template_home}"
        )
    allowed = (
        list(allowed_roots) if allowed_roots is not None else None
    )
    if allowed is not None and not allowed:
        raise ValueError("candidate template allowed_roots must not be empty")
    info = read_template_versions(home, allowed_roots=allowed)
    if info.get("version_conflict"):
        raise ValueError(f"staged candidate template version conflict: {info['version_conflict']}")
    observed_version = info.get("version")
    if version is not None:
        expected = str(version).strip()
        if not expected:
            raise ValueError("candidate template version must not be empty")
        if observed_version and expected != str(observed_version).strip():
            raise ValueError(
                f"candidate template version {expected!r} != staged tree {observed_version!r}"
            )
        resolved_version = expected
    else:
        if not observed_version:
            raise ValueError("candidate template version is required")
        resolved_version = str(observed_version).strip()
    digest, files = compute_template_digest(home, allowed_roots=allowed)
    if files <= 0 or not digest:
        raise ValueError(
            "candidate template tree has no readable managed content files; "
            "an empty template cannot prove a candidate digest"
        )
    return {
        "version": resolved_version,
        "digest": digest,
        "files": files,
        "layout": "global_store",
        "tool_version": info.get("tool_version"),
        "template_version": info.get("template_version"),
    }


__all__ = [
    "MANAGED_TEMPLATE_DIRS",
    "compute_candidate_template_manifest",
    "compute_template_digest",
    "managed_template_files",
    "read_template_versions",
    "resolve_template_home",
]

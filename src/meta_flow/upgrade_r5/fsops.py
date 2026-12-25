"""Safe filesystem helpers for upgrade planning and application."""

from __future__ import annotations

import fnmatch
import os
import posixpath
import re
import shutil
import stat
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .digest import digest_bytes
from .errors import UnsafeIdentifierError, UnsafePathError, UpgradeError
from .models import AssetRoot

_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")
_KIND_BY_DIR = {
    "architecture": "architecture",
    "arch": "architecture",
    "design": "design",
    "adr": "adr",
    "spec": "spec",
    "specs": "spec",
    "interface": "interface",
    "interfaces": "interface",
    "ops": "ops",
    "operations": "ops",
    "business": "business",
    "records": "business",
}


@dataclass(frozen=True)
class FileState:
    exists: bool
    digest: str | None
    mode: int | None
    size: int = 0
    is_dir: bool = False


def mode_writable(mode: int | None) -> bool:
    return mode is not None and bool(mode & 0o222)


def validate_identifier(value: object, *, kind: str = "identifier") -> str:
    """Validate a token that becomes one path segment inside local state.

    Fail-closed: empty, absolute, traversal (``..``), separators, NUL or
    unsupported characters are rejected before any path is formed.
    """
    if not isinstance(value, str) or not value:
        raise UnsafeIdentifierError(str(value), "must be a non-empty string", kind=kind)
    if value in (".", "..") or ".." in value:
        raise UnsafeIdentifierError(value, "path traversal", kind=kind)
    if "/" in value or "\\" in value or "\x00" in value or value.startswith("/"):
        raise UnsafeIdentifierError(value, "path separator or absolute path", kind=kind)
    if not _IDENTIFIER_RE.fullmatch(value):
        raise UnsafeIdentifierError(
            value, "unsupported characters (allowed: letters, digits, _ . : -)", kind=kind
        )
    return value


def validate_rel_path(rel: object, *, label: str = "path") -> str:
    """Validate a relative POSIX path (no traversal, separators or NUL)."""
    if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel:
        raise UnsafePathError(str(rel), f"{label} must be a relative POSIX path")
    if "\x00" in rel:
        raise UnsafePathError(str(rel), f"{label} contains NUL")
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise UnsafePathError(rel, f"{label} contains traversal or empty component")
    return rel


def safe_join(root: str | Path, rel: str) -> Path:
    parts = validate_rel_path(rel).split("/")
    root_path = Path(root)
    try:
        root_st = root_path.lstat()
    except FileNotFoundError:
        root_st = None
    if root_st is not None:
        if stat.S_ISLNK(root_st.st_mode):
            raise UnsafePathError(rel, "root is a symlink")
        if not stat.S_ISDIR(root_st.st_mode):
            raise UnsafePathError(rel, "root is not a directory")
    target_path = root_path.joinpath(*parts)
    current = root_path
    for part in parts:
        current = current / part
        try:
            st = current.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode):
            raise UnsafePathError(rel, f"symlink component: {part}")
        if current != target_path and not stat.S_ISDIR(st.st_mode):
            raise UnsafePathError(rel, f"non-directory parent: {part}")
    try:
        resolved_root = root_path.resolve(strict=False)
        resolved = current.resolve(strict=False)
        resolved.relative_to(resolved_root)
    except ValueError as exc:
        raise UnsafePathError(rel, "path escapes directory root") from exc
    return current


def path_identity(path: str | Path) -> dict[str, Any] | None:
    """Snapshot the identity of a directory root without following symlinks."""
    path_obj = Path(path)
    try:
        st = path_obj.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(st.st_mode):
        return {"kind": "symlink"}
    if stat.S_ISDIR(st.st_mode):
        return {
            "kind": "directory",
            "device": int(st.st_dev),
            "inode": int(st.st_ino),
            "realpath": str(path_obj.resolve()),
        }
    return {"kind": "other"}


def read_state(path: Path) -> FileState:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return FileState(False, None, None, 0, False)
    if stat.S_ISLNK(st.st_mode):
        raise UnsafePathError(str(path), "target is a symlink")
    if stat.S_ISDIR(st.st_mode):
        return FileState(True, None, stat.S_IMODE(st.st_mode), 0, True)
    data = path.read_bytes()
    return FileState(True, digest_bytes(data), stat.S_IMODE(st.st_mode), len(data), False)


def read_bytes(path: Path) -> bytes:
    return path.read_bytes()


def ensure_parent_dirs(root: str | Path, target: Path) -> list[str]:
    """Create missing parents under root and return newly created relative dirs."""
    root_path = Path(root)
    if not root_path.exists():
        root_path.mkdir(parents=True, exist_ok=True)
    rel_parent = target.parent
    created: list[str] = []
    missing: list[Path] = []
    current = rel_parent
    while not current.exists() and current != root_path and current != current.parent:
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o755, exist_ok=True)
        try:
            rel = directory.relative_to(root_path).as_posix()
        except ValueError:
            rel = str(directory)
        created.append(rel)
    return created


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def write_atomic(path: Path, data: bytes, mode: int) -> None:
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    temp = parent / f".mf-upgrade-tmp-{os.getpid()}-{uuid.uuid4().hex}"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, mode)
        os.replace(temp, path)
        _fsync_dir(parent)
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:
                pass


def remove_file(path: Path) -> None:
    if path.exists():
        path.unlink()
        _fsync_dir(path.parent)


def remove_empty_dirs(root: str | Path, rel_dirs: list[str]) -> list[str]:
    root_path = Path(root)
    removed: list[str] = []
    for rel in sorted(rel_dirs, key=lambda r: r.count("/"), reverse=True):
        try:
            path = safe_join(root_path, rel)
        except UnsafePathError:
            continue
        try:
            path.rmdir()
            removed.append(rel)
        except OSError:
            continue
    return removed


def default_write_probe(path: Path, *, is_dir: bool) -> bool:
    target = path
    if not target.exists():
        ancestor = target.parent
        while not ancestor.exists() and ancestor != ancestor.parent:
            ancestor = ancestor.parent
        if not ancestor.is_dir():
            return False
        st = ancestor.lstat()
        if stat.S_ISLNK(st.st_mode):
            return False
        return mode_writable(stat.S_IMODE(st.st_mode)) and os.access(ancestor, os.W_OK)
    try:
        st = target.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return False
    mode = stat.S_IMODE(st.st_mode)
    if is_dir:
        return mode_writable(mode) and os.access(target, os.W_OK)
    parent_mode = stat.S_IMODE(target.parent.lstat().st_mode)
    return (
        mode_writable(mode)
        and mode_writable(parent_mode)
        and os.access(target, os.W_OK)
        and os.access(target.parent, os.W_OK)
    )


def default_space_probe(path: Path, needed: int) -> bool:
    ancestor = path if path.exists() else path.parent
    while not ancestor.exists() and ancestor != ancestor.parent:
        ancestor = ancestor.parent
    try:
        usage = shutil.disk_usage(ancestor)
    except OSError:
        return True
    return usage.free >= needed + 4096


def extract_relative_links(text: str, doc_rel_path: str) -> list[dict[str, Any]]:
    links: list[dict[str, Any]] = []
    base_dir = posixpath.dirname(doc_rel_path)
    for match in _LINK_RE.finditer(text):
        target = match.group(1).strip().split()[0] if match.group(1).strip() else ""
        if not target or target.startswith(("#", "http://", "https://", "mailto:")):
            continue
        if "://" in target:
            continue
        clean = target.split("#", 1)[0]
        if not clean:
            continue
        resolved = posixpath.normpath(posixpath.join(base_dir, clean))
        links.append({"target": target, "resolved": resolved})
    return links


def check_links(root: str | Path, doc_rel_path: str, text: str) -> tuple[bool, list[dict[str, Any]]]:
    links = extract_relative_links(text, doc_rel_path)
    root_path = Path(root)
    all_ok = True
    for link in links:
        resolved = link["resolved"]
        if resolved.startswith("..") or resolved.startswith("/"):
            link["ok"] = False
        else:
            try:
                path = safe_join(root_path, resolved)
                link["ok"] = path.exists()
            except UnsafePathError:
                link["ok"] = False
        all_ok = all_ok and bool(link["ok"])
    return all_ok, links


def _classify_asset(rel_path: str, root: AssetRoot) -> str:
    if root.kind != "mixed":
        return root.kind
    parts = rel_path.split("/")
    if len(parts) > 1:
        mapped = _KIND_BY_DIR.get(parts[1].lower())
        if mapped:
            return mapped
    return "other"


def scan_asset_files(root: str | Path, asset_roots: list[AssetRoot]) -> dict[str, str]:
    """Scan declared business asset roots; returns relative path -> kind."""
    root_path = Path(root)
    found: dict[str, str] = {}
    for asset_root in sorted(asset_roots, key=lambda r: r.path):
        try:
            target = safe_join(root_path, asset_root.path)
        except UnsafePathError:
            continue
        if target.is_file():
            found[asset_root.path] = _classify_asset(asset_root.path, asset_root)
            continue
        if not target.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
            dirnames.sort()
            base = Path(dirpath)
            # Skip symlinked directories explicitly.
            dirnames[:] = [
                d for d in dirnames if not (base / d).is_symlink()
            ]
            for name in sorted(filenames):
                file_path = base / name
                if file_path.is_symlink() or not file_path.is_file():
                    continue
                rel = file_path.relative_to(root_path).as_posix()
                found[rel] = _classify_asset(rel, asset_root)
    return found


def looks_like_business_doc(kind: str) -> bool:
    return kind in {
        "architecture",
        "design",
        "adr",
        "spec",
        "interface",
        "ops",
    }


def glob_contains(patterns: list[str], path: str) -> bool:
    return any(fnmatch.fnmatch(path, pattern) for pattern in patterns)


def make_probes(
    write_probe: Callable[[Path, bool], bool] | None = None,
    space_probe: Callable[[Path, int], bool] | None = None,
) -> tuple[Callable[[Path, bool], bool], Callable[[Path, int], bool]]:
    write_fn = write_probe or (lambda p, is_dir: default_write_probe(p, is_dir=is_dir))
    space_fn = space_probe or default_space_probe
    return write_fn, space_fn


def ensure_upgrade_error(exc: Exception, code: str = "IO_ERROR") -> UpgradeError:
    if isinstance(exc, UpgradeError):
        return exc
    return UpgradeError(code, str(exc))

"""Local upgrade state: operation ledger, backups, staging and directory locks.

All state lives below one explicitly configured local state directory (outside
any contract Git repository). Empty plans never touch it.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path
from typing import Any

from . import errors
from .errors import UnknownRunError, UpgradeError
from .fsops import safe_join, validate_identifier, validate_rel_path

_RUN_RE = re.compile(r"^run-(\d+)$")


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


class LocalState:
    def __init__(self, root: str | Path):
        self.root = Path(root)

    # -- layout ---------------------------------------------------------
    @property
    def runs_dir(self) -> Path:
        return self.abs_path("runs")

    @property
    def locks_dir(self) -> Path:
        return self.abs_path("locks")

    def ensure_layout(self) -> None:
        runs, locks = self.runs_dir, self.locks_dir
        runs.mkdir(parents=True, exist_ok=True)
        locks.mkdir(exist_ok=True)

    def run_dir(self, run_id: str) -> Path:
        if not isinstance(run_id, str) or not _RUN_RE.fullmatch(run_id):
            raise UnknownRunError(str(run_id))
        return self.abs_path(f"runs/{run_id}")

    def ledger_path(self, run_id: str) -> Path:
        return safe_join(self.run_dir(run_id), "ledger.json")

    def backup_rel(self, run_dir_rel: str, directory_id: str, rel_path: str) -> str:
        validate_rel_path(run_dir_rel, label="run_rel")
        validate_identifier(directory_id, kind="directory_id")
        validate_rel_path(rel_path, label="backup path")
        return f"{run_dir_rel}/backups/{directory_id}/{rel_path}"

    def staging_rel(self, run_dir_rel: str, directory_id: str, rel_path: str) -> str:
        validate_rel_path(run_dir_rel, label="run_rel")
        validate_identifier(directory_id, kind="directory_id")
        validate_rel_path(rel_path, label="staging path")
        return f"{run_dir_rel}/staging/{directory_id}/{rel_path}"

    def preserved_rel(self, run_dir_rel: str, *parts: str) -> str:
        validate_rel_path(run_dir_rel, label="run_rel")
        for part in parts:
            validate_rel_path(part, label="preserved path")
        suffix = "/".join(parts)
        return f"{run_dir_rel}/preserved/{suffix}" if suffix else f"{run_dir_rel}/preserved"

    def abs_path(self, rel: str) -> Path:
        return safe_join(self.root, rel)

    # -- run numbering --------------------------------------------------
    def list_run_ids(self) -> list[str]:
        if not self.runs_dir.is_dir():
            return []
        ids = [
            entry.name
            for entry in self.runs_dir.iterdir()
            if _RUN_RE.fullmatch(entry.name) and self.run_dir(entry.name).is_dir()
        ]
        return sorted(ids)

    def next_run_number(self) -> int:
        numbers = []
        for run_id in self.list_run_ids():
            match = _RUN_RE.match(run_id)
            if match:
                numbers.append(int(match.group(1)))
        return (max(numbers) + 1) if numbers else 1

    def predict_run_id(self) -> str:
        return f"run-{self.next_run_number():04d}"

    def reserve_run(self) -> str:
        self.ensure_layout()
        while True:
            number = self.next_run_number()
            run_id = f"run-{number:04d}"
            path = self.run_dir(run_id)
            try:
                path.mkdir()
                return run_id
            except FileExistsError:
                if not path.is_dir():
                    raise
                continue

    def run_exists(self, run_id: str) -> bool:
        try:
            return self.ledger_path(run_id).is_file()
        except UnknownRunError:
            return False

    # -- ledger ---------------------------------------------------------
    def write_json(self, path: Path, data: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.parent / f".tmp-{path.name}-{os.getpid()}-{uuid.uuid4().hex}"
        payload = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, path)
            _fsync_dir(path.parent)
        finally:
            if temp.exists():
                try:
                    temp.unlink()
                except OSError:
                    pass

    def write_ledger(self, run_id: str, ledger: dict[str, Any]) -> None:
        self.write_json(self.ledger_path(run_id), ledger)

    def read_ledger(self, run_id: str) -> dict[str, Any]:
        path = self.ledger_path(run_id)
        if not path.is_file():
            raise UnknownRunError(run_id)
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)

    def write_bytes(self, rel: str, data: bytes, mode: int = 0o600) -> Path:
        path = self.abs_path(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.parent / f".tmp-{path.name}-{os.getpid()}-{uuid.uuid4().hex}"
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temp, mode)
            os.replace(temp, path)
            _fsync_dir(path.parent)
        finally:
            if temp.exists():
                try:
                    temp.unlink()
                except OSError:
                    pass
        return path

    # -- locks ----------------------------------------------------------
    def _lock_file(self, directory_id: str) -> Path:
        validate_identifier(directory_id, kind="directory_id")
        safe = re.sub(r"[^A-Za-z0-9_.-]", "__", directory_id)
        return self.abs_path(f"locks/{safe}.json")

    def read_lock(self, directory_id: str) -> dict[str, Any] | None:
        path = self._lock_file(directory_id)
        if not path.is_file():
            return None
        try:
            with path.open("r", encoding="utf-8") as handle:
                return json.load(handle)
        except (OSError, ValueError):
            return {"run_id": None, "corrupt": True}

    def acquire_lock(
        self,
        directory_id: str,
        run_id: str,
        session_id: str,
        *,
        takeover_run: str | None = None,
    ) -> None:
        self.ensure_layout()
        path = self._lock_file(directory_id)
        if path.exists():
            info = self.read_lock(directory_id) or {}
            if takeover_run is not None and info.get("run_id") == takeover_run:
                return
            raise UpgradeError(
                errors.REJECT_BUSY,
                f"directory {directory_id} is locked by {info.get('run_id') or 'unknown'}",
                {"directory_id": directory_id, "lock": info},
            )
        payload = {
            "directory_id": directory_id,
            "run_id": run_id,
            "session_id": session_id,
            "pid": os.getpid(),
        }
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as exc:
            raise UpgradeError(
                errors.REJECT_BUSY,
                f"directory {directory_id} lock raced",
                {"directory_id": directory_id},
            ) from exc
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            _fsync_dir(self.locks_dir)
        except BaseException:
            try:
                path.unlink()
            except OSError:
                pass
            raise

    def release_lock(self, directory_id: str, run_id: str) -> None:
        path = self._lock_file(directory_id)
        if not path.exists():
            return
        try:
            info = self.read_lock(directory_id) or {}
        except Exception:
            info = {}
        if info.get("run_id") == run_id:
            try:
                path.unlink()
            except OSError:
                pass

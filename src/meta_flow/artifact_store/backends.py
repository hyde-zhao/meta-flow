"""本地文件与 S3 兼容后端适配（SPEC-R5-BLOB）。

本地后端只在项目 artifacts 目录内操作，拒绝符号链接逃逸与绝对/上级路径；
S3 后端只访问本机配置的桶内 ``<prefix>/<projectId>/``，不提供列举或跨项目搜索。
真实 S3 客户端由本机注入的 ``s3_client_factory`` 提供，测试使用故障替身；
本模块不自动重试、不自动同步、不删除用户原件。
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, Protocol

from .config import validate_s3_settings
from .errors import INVALID_ARGUMENT, ArtifactError, BackendFailure
from .models import S3Settings
from .refs import validate_project_id, validate_relative_key

_CHUNK_SIZE = 64 * 1024


class Backend(Protocol):
    """对象存储后端协议；只暴露单对象读写，不提供列举/删除。"""

    def put(self, key: str, data: bytes, *, timeout: float | None = None) -> None: ...

    def get(self, key: str, *, timeout: float | None = None) -> bytes: ...

    def get_range(
        self, key: str, start: int, end: int, *, timeout: float | None = None
    ) -> bytes: ...

    def size(self, key: str, *, timeout: float | None = None) -> int: ...


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


class LocalBackend:
    """项目 artifacts 目录内的本地对象存储与受限暂存。"""

    def __init__(self, artifacts_dir: Path) -> None:
        self._root = Path(artifacts_dir)

    def _safe_path(self, rel_key: str, *, allow_staging: bool = False) -> Path:
        validate_relative_key(rel_key, allow_staging=allow_staging)
        resolved_root = self._root.resolve(strict=False)
        path = self._root
        for part in rel_key.split("/"):
            path = path / part
            if path.is_symlink():
                raise BackendFailure("conflict", "symlink_not_allowed")
        resolved = path.resolve(strict=False)
        if not resolved.is_relative_to(resolved_root):
            raise BackendFailure("conflict", "path_escape")
        return path

    @staticmethod
    def _map_os_error(exc: OSError, *, operation: str) -> BackendFailure:
        if isinstance(exc, FileNotFoundError):
            return BackendFailure("missing", "object_not_found")
        if isinstance(exc, IsADirectoryError):
            return BackendFailure("conflict", "not_a_file")
        if isinstance(exc, PermissionError):
            return BackendFailure("unavailable", f"{operation}_permission")
        return BackendFailure("unavailable", f"{operation}_failed")

    def put(self, key: str, data: bytes, *, timeout: float | None = None) -> None:
        del timeout
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise ArtifactError(
                INVALID_ARGUMENT,
                "对象数据必须是字节",
                rule="object_data_type",
                alternative="传入 bytes/bytearray/memoryview。",
            )
        payload = bytes(data)
        path = self._safe_path(key)
        temp_path: Path | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, temp_name = tempfile.mkstemp(prefix=".tmp-obj-", dir=str(path.parent))
            temp_path = Path(temp_name)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temp_path, path)
                temp_path = None
                _fsync_dir(path.parent)
            finally:
                if temp_path is not None:
                    try:
                        temp_path.unlink()
                    except OSError:
                        pass
        except ArtifactError:
            raise
        except BackendFailure:
            raise
        except OSError as exc:
            raise self._map_os_error(exc, operation="write") from exc

    def get(self, key: str, *, timeout: float | None = None) -> bytes:
        del timeout
        path = self._safe_path(key)
        try:
            if path.is_dir():
                raise BackendFailure("conflict", "not_a_file")
            return path.read_bytes()
        except BackendFailure:
            raise
        except OSError as exc:
            raise self._map_os_error(exc, operation="read") from exc

    def get_range(
        self, key: str, start: int, end: int, *, timeout: float | None = None
    ) -> bytes:
        del timeout
        path = self._safe_path(key)
        try:
            if path.is_dir():
                raise BackendFailure("conflict", "not_a_file")
            with path.open("rb") as handle:
                handle.seek(start)
                data = handle.read(end - start)
        except BackendFailure:
            raise
        except OSError as exc:
            raise self._map_os_error(exc, operation="read") from exc
        if len(data) != end - start:
            raise BackendFailure("conflict", "short_read")
        return data

    def size(self, key: str, *, timeout: float | None = None) -> int:
        del timeout
        path = self._safe_path(key)
        try:
            if path.is_dir():
                raise BackendFailure("conflict", "not_a_file")
            return path.stat().st_size
        except BackendFailure:
            raise
        except OSError as exc:
            raise self._map_os_error(exc, operation="stat") from exc

    # ---- 受限暂存（仅本地） -------------------------------------------------

    def staging_exists(self, staging_key: str) -> bool:
        path = self._safe_path(staging_key, allow_staging=True)
        return path.exists() and not path.is_symlink()

    def hash_file(self, rel_key: str, *, allow_staging: bool = False) -> tuple[str, int]:
        path = self._safe_path(rel_key, allow_staging=allow_staging)
        hasher = hashlib.sha256()
        total = 0
        try:
            if path.is_dir():
                raise BackendFailure("conflict", "not_a_file")
            with path.open("rb") as handle:
                while True:
                    chunk = handle.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    total += len(chunk)
                    hasher.update(chunk)
        except BackendFailure:
            raise
        except OSError as exc:
            raise self._map_os_error(exc, operation="read") from exc
        return hasher.hexdigest(), total

    def stage_stream(
        self, staging_key: str, chunks: Iterable[bytes], *, limit: int
    ) -> tuple[str, str, int]:
        """把数据流写入暂存临时文件，返回 (temp_key, sha256_hex, 字节数)。

        超过 limit 立即中止并清理临时文件；写入失败只影响该对象。
        """
        stage_path = self._safe_path(staging_key, allow_staging=True)
        temp_key = f"{staging_key}.tmp-{os.urandom(8).hex()}"
        temp_path = self._safe_path(temp_key, allow_staging=True)
        hasher = hashlib.sha256()
        total = 0
        try:
            stage_path.parent.mkdir(parents=True, exist_ok=True)
            with temp_path.open("wb") as handle:
                for chunk in chunks:
                    if not isinstance(chunk, (bytes, bytearray, memoryview)):
                        raise ArtifactError(
                            INVALID_ARGUMENT,
                            "暂存数据块必须是字节",
                            rule="object_data_type",
                            alternative="提供字节块迭代器。",
                        )
                    payload = bytes(chunk)
                    if not payload:
                        continue
                    total += len(payload)
                    if total > limit:
                        raise BackendFailure("conflict", "size_exceeded")
                    hasher.update(payload)
                    try:
                        handle.write(payload)
                    except OSError as exc:
                        raise self._map_os_error(exc, operation="write") from exc
                try:
                    handle.flush()
                    os.fsync(handle.fileno())
                except OSError as exc:
                    raise self._map_os_error(exc, operation="write") from exc
        except BaseException:
            try:
                temp_path.unlink()
            except OSError:
                pass
            raise
        return temp_key, hasher.hexdigest(), total

    def commit_stage(self, temp_key: str, staging_key: str) -> None:
        temp_path = self._safe_path(temp_key, allow_staging=True)
        stage_path = self._safe_path(staging_key, allow_staging=True)
        try:
            stage_path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(temp_path, stage_path)
            _fsync_dir(stage_path.parent)
        except BackendFailure:
            raise
        except OSError as exc:
            raise self._map_os_error(exc, operation="write") from exc

    def promote_staging(self, staging_key: str, final_key: str) -> None:
        """把已核暂存对象原子移入正式键；不覆盖既有不同对象。"""
        stage_path = self._safe_path(staging_key, allow_staging=True)
        final_path = self._safe_path(final_key)
        if final_path.exists():
            raise BackendFailure("conflict", "target_exists")
        try:
            final_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(stage_path, final_path)
            except FileExistsError as exc:
                raise BackendFailure("conflict", "target_exists") from exc
            except FileNotFoundError as exc:
                raise BackendFailure("missing", "staged_missing") from exc
            except OSError as exc:
                raise self._map_os_error(exc, operation="promote") from exc
            try:
                os.unlink(stage_path)
            except OSError:
                pass
            _fsync_dir(final_path.parent)
        except BackendFailure:
            raise
        except OSError as exc:
            raise self._map_os_error(exc, operation="write") from exc

    def delete_staging(self, staging_key: str) -> None:
        """仅清理内部暂存文件；不会删除正式对象或用户原件。"""
        validate_relative_key(staging_key, allow_staging=True)
        if not staging_key.startswith("_staging/"):
            raise ArtifactError(
                INVALID_ARGUMENT,
                "仅可清理内部暂存文件",
                rule="staging_cleanup_scope",
                alternative="正式对象与用户原件不会被自动删除。",
            )
        path = self._safe_path(staging_key, allow_staging=True)
        try:
            path.unlink()
        except FileNotFoundError:
            return
        except OSError:
            return


class S3Backend:
    """S3 兼容后端适配；客户端由本机注入，键始终限定在项目前缀内。"""

    def __init__(
        self,
        settings: S3Settings,
        project: str,
        client: Any,
        *,
        default_timeout: float = 5.0,
    ) -> None:
        self._settings = validate_s3_settings(settings)
        self._project = validate_project_id(project)
        self._client = client
        self._default_timeout = default_timeout

    def full_key(self, rel_key: str) -> str:
        validate_relative_key(rel_key)
        parts: list[str] = []
        if self._settings.prefix:
            parts.extend(self._settings.prefix.split("/"))
        parts.append(self._project)
        parts.extend(rel_key.split("/"))
        return "/".join(parts)

    def _effective_timeout(self, timeout: float | None) -> float:
        return timeout if timeout is not None else self._default_timeout

    def _call(self, method_name: str, *args: Any, timeout: float | None) -> Any:
        method = getattr(self._client, method_name, None)
        if method is None or not callable(method):
            raise BackendFailure("unavailable", "client_protocol_missing")
        try:
            return method(*args, timeout=self._effective_timeout(timeout))
        except ArtifactError:
            raise
        except BackendFailure:
            raise
        except TimeoutError as exc:
            raise BackendFailure("timeout", "backend_timeout") from exc
        except PermissionError as exc:
            raise BackendFailure("denied", "access_denied") from exc
        except FileNotFoundError as exc:
            raise BackendFailure("missing", "object_not_found") from exc
        except KeyError as exc:
            raise BackendFailure("missing", "object_not_found") from exc
        except ConnectionError as exc:
            raise BackendFailure("unavailable", "connection_failed") from exc
        except OSError as exc:
            raise BackendFailure("unavailable", "io_failed") from exc
        except Exception as exc:
            raise BackendFailure("unavailable", "backend_error") from exc

    def put(self, key: str, data: bytes, *, timeout: float | None = None) -> None:
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise ArtifactError(
                INVALID_ARGUMENT,
                "对象数据必须是字节",
                rule="object_data_type",
                alternative="传入 bytes/bytearray/memoryview。",
            )
        full = self.full_key(key)
        self._call("put_object", full, bytes(data), timeout=timeout)

    def get(self, key: str, *, timeout: float | None = None) -> bytes:
        full = self.full_key(key)
        data = self._call("get_object", full, timeout=timeout)
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise BackendFailure("unavailable", "invalid_response")
        return bytes(data)

    def get_range(
        self, key: str, start: int, end: int, *, timeout: float | None = None
    ) -> bytes:
        full = self.full_key(key)
        data = self._call("get_object_range", full, start, end, timeout=timeout)
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise BackendFailure("unavailable", "invalid_response")
        return bytes(data)

    def size(self, key: str, *, timeout: float | None = None) -> int:
        full = self.full_key(key)
        result = self._call("head_object", full, timeout=timeout)
        value: Any
        if isinstance(result, Mapping):
            value = result.get("size", result.get("contentLength", result.get("ContentLength")))
        else:
            value = result
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise BackendFailure("unavailable", "invalid_response")
        return value

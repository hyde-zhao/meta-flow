"""ArtifactStore 运行时基础：配置、索引、授权、后端映射与校验辅助。

本模块不直接实现领域命令；Stage/Attach/Fetch/Repair/Relocate 位于同包的
stage_attach / fetch_repair / relocate mixin，由 ArtifactStore 组合。
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .backends import LocalBackend, S3Backend
from .config import (
    backend_fingerprint,
    default_credential_resolver,
    default_store_root,
    load_project_config,
    project_home,
)
from .errors import (
    CONFLICT,
    CROSS_PROJECT,
    DENIED,
    INVALID_ARGUMENT,
    MISSING,
    NOT_CONFIGURED,
    STATE_INVALID,
    TIMEOUT,
    UNAVAILABLE,
    WRITE_FAILED,
    ArtifactError,
    BackendFailure,
)
from .models import (
    METADATA_FIELDS,
    AccessRequest,
    ProjectConfig,
    contract_metadata_view,
    digest_of_bytes,
)
from .refs import (
    REF_SCHEME,
    canonical_object_key,
    parse_ref,
    validate_evidence_id,
    validate_project_id,
)

INDEX_SCHEMA = 1
DEFAULT_MAX_STAGE_BYTES = 512 * 1024 * 1024
DEFAULT_TIMEOUT = 5.0
STAGE_CHUNK_SIZE = 64 * 1024

FAULT_EVENTS = (
    "stage_after_write",
    "stage_before_record",
    "attach_after_promote",
    "attach_before_record",
    "repair_after_verify",
    "repair_after_install",
    "relocate_after_intent",
    "relocate_before_write",
    "relocate_after_write",
)


@dataclass(frozen=True)
class VerificationStatus:
    verified: bool
    verified_at: str | None
    reason: str | None
    message: str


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


def _utc_now() -> datetime:
    return datetime.now(UTC)


class _BaseService:
    """配置/索引/授权/后端访问与通用校验。"""

    def __init__(
        self,
        project: str,
        *,
        store_root: Path | str | None = None,
        actor: str | None = None,
        authorizer: Callable[[AccessRequest], Any] | None = None,
        credential_resolver: Callable[[str], object | None] | None = None,
        s3_client_factory: Callable[[Any, object], Any] | None = None,
        fault_injector: Callable[[str], None] | None = None,
        clock: Callable[[], datetime] | datetime | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        max_stage_bytes: int = DEFAULT_MAX_STAGE_BYTES,
        backends: Mapping[str, Any] | None = None,
        credential_resolver_enabled: bool = True,
    ) -> None:
        del credential_resolver_enabled
        self.project = validate_project_id(project)
        root = Path(store_root).expanduser() if store_root is not None else default_store_root()
        self._store_root = root
        self.actor = actor
        self._authorizer = authorizer
        self._credential_resolver = credential_resolver or default_credential_resolver
        self._s3_client_factory = s3_client_factory
        self._fault_injector = fault_injector
        self._clock: Callable[[], datetime] | datetime = clock or _utc_now
        self._timeout = self._validate_timeout_value(timeout, field="timeout")
        self._max_stage_bytes = self._validate_positive_int(max_stage_bytes, field="max_stage_bytes")
        self._backends: dict[str, Any] = dict(backends or {})

    # ---- 时间/故障注入 ---------------------------------------------------

    def _now(self) -> str:
        value = self._clock() if callable(self._clock) else self._clock
        if isinstance(value, str):
            return value
        if not isinstance(value, datetime):
            raise ArtifactError(
                INVALID_ARGUMENT,
                "时钟必须返回 datetime 或时间字符串",
                rule="clock_invalid",
                alternative="注入返回 timezone-aware datetime 的时钟。",
            )
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")

    def _fault(self, event: str) -> None:
        if self._fault_injector is not None:
            self._fault_injector(event)

    # ---- 配置 ------------------------------------------------------------

    def _load_config(self) -> ProjectConfig:
        return load_project_config(self._store_root, self.project)

    def _effective_timeout(self, timeout: float | None) -> float:
        if timeout is None:
            return self._timeout
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ArtifactError(
                INVALID_ARGUMENT,
                "timeout 必须是正数",
                rule="timeout_invalid",
                alternative="提供大于 0 的秒数；默认使用本store配置的限时。",
            )
        return float(timeout)

    @staticmethod
    def _validate_timeout_value(value: Any, *, field: str) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise ArtifactError(
                INVALID_ARGUMENT,
                f"{field} 必须是正数",
                rule=f"{field}_invalid",
                alternative="提供大于 0 的秒数。",
            )
        return float(value)

    @staticmethod
    def _validate_positive_int(value: Any, *, field: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ArtifactError(
                INVALID_ARGUMENT,
                f"{field} 必须是正整数",
                rule=f"{field}_invalid",
                alternative="提供大于 0 的整数。",
            )
        return value

    @staticmethod
    def _require_nonnegative_int(value: Any, field: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ArtifactError(
                INVALID_ARGUMENT,
                f"{field} 必须是非负整数",
                rule=f"{field}_invalid",
                alternative="读取当前修订号后重试。",
            )
        return value

    # ---- 索引读写与本地锁 -------------------------------------------------

    def _index_path(self) -> Path:
        return project_home(self._store_root, self.project) / "index.json"

    def _empty_index(self) -> dict[str, Any]:
        return {
            "schema": INDEX_SCHEMA,
            "project": self.project,
            "rev": 0,
            "nextEvidenceSeq": 1,
            "evidence": {},
            "uploads": {},
            "requests": {},
            "operations": {},
        }

    def _load_index(self) -> dict[str, Any]:
        path = self._index_path()
        if not path.exists():
            return self._empty_index()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ArtifactError(
                STATE_INVALID,
                "本地对象索引不可读或损坏",
                rule="index_corrupt",
                alternative="隔离该本地索引并从契约元数据重建当前视图；不要静默覆盖或猜测历史。",
            ) from exc
        if not isinstance(raw, Mapping) or raw.get("schema") != INDEX_SCHEMA:
            raise ArtifactError(
                STATE_INVALID,
                "本地对象索引模式不受支持",
                rule="index_schema",
                alternative="使用当前工具版本创建的索引；未知模式应隔离并核对，不要自动改写。",
            )
        if raw.get("project") != self.project:
            raise ArtifactError(
                STATE_INVALID,
                "本地对象索引项目与当前项目不匹配",
                rule="index_project_mismatch",
                alternative="核对项目绑定；禁止把其他项目索引套用到当前项目。",
            )
        index = self._empty_index()
        for key in ("evidence", "uploads", "requests", "operations"):
            value = raw.get(key, {})
            if not isinstance(value, Mapping):
                raise ArtifactError(
                    STATE_INVALID,
                    "本地对象索引结构不合法",
                    rule="index_structure",
                    alternative="隔离损坏索引并核对；不要静默覆盖。",
                )
            index[key] = dict(value)
        rev = raw.get("rev", 0)
        seq = raw.get("nextEvidenceSeq", 1)
        if (
            isinstance(rev, bool)
            or not isinstance(rev, int)
            or rev < 0
            or isinstance(seq, bool)
            or not isinstance(seq, int)
            or seq < 1
        ):
            raise ArtifactError(
                STATE_INVALID,
                "本地对象索引计数不合法",
                rule="index_counters",
                alternative="隔离损坏索引并核对；不要静默覆盖。",
            )
        index["rev"] = rev
        index["nextEvidenceSeq"] = seq
        return index

    def _save_index(self, index: Mapping[str, Any]) -> None:
        path = self._index_path()
        temp_name: str | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, temp_name = tempfile.mkstemp(prefix=".index.json.tmp-", dir=str(path.parent))
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(index, handle, ensure_ascii=False, sort_keys=True, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, path)
            temp_name = None
            _fsync_dir(path.parent)
        except OSError as exc:
            raise ArtifactError(
                WRITE_FAILED,
                "本地对象索引写入失败",
                rule="index_write_failed",
                alternative="仅该对象提交/登记未完成；其他对象不受影响。检查本机项目目录后可重试原请求。",
            ) from exc
        finally:
            if temp_name is not None:
                try:
                    os.unlink(temp_name)
                except OSError:
                    pass

    @contextmanager
    def _lock_index(self) -> Iterator[dict[str, Any]]:
        home = project_home(self._store_root, self.project)
        try:
            home.mkdir(parents=True, exist_ok=True)
            lock_path = home / "index.lock"
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        except OSError as exc:
            raise ArtifactError(
                WRITE_FAILED,
                "无法打开本地对象索引锁",
                rule="index_lock_failed",
                alternative="检查本机项目目录权限后重试；不退回契约库。",
            ) from exc
        locked = False
        try:
            try:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX)
                locked = True
            except (ImportError, OSError):
                locked = False
            yield self._load_index()
        finally:
            if locked:
                try:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
                except (ImportError, OSError):
                    pass
            os.close(fd)

    # ---- 主体/项目/用途/权限 ----------------------------------------------

    def _authorize(
        self,
        action: str,
        *,
        actor: str | None = None,
        purpose: str | None = None,
        evidence_id: str | None = None,
        candidate: str | None = None,
        project: str | None = None,
        target_project: str | None = None,
        require_purpose: bool = False,
    ) -> None:
        effective_project = project if project is not None else self.project
        if effective_project != self.project:
            raise ArtifactError(
                CROSS_PROJECT,
                "操作项目与当前项目绑定不一致",
                rule="cross_project_denied",
                alternative="切换到对应项目绑定后再操作；禁止跨项目写入或搜索。",
                details={"evidenceId": evidence_id},
            )
        if target_project is not None and target_project != self.project:
            raise ArtifactError(
                CROSS_PROJECT,
                "目标项目与当前项目绑定不一致",
                rule="cross_project_target",
                alternative="只允许当前项目的单件归档或定位变更。",
                details={"evidenceId": evidence_id},
            )
        actor_value = actor if actor is not None else self.actor
        if not isinstance(actor_value, str) or not actor_value.strip():
            raise ArtifactError(
                DENIED,
                "未提供当前主体，无法核实权限",
                rule="actor_missing",
                alternative="在会话或 policy 中提供当前主体标识后重试。",
            )
        if require_purpose and (not isinstance(purpose, str) or not purpose.strip()):
            raise ArtifactError(
                DENIED,
                "读取或解析证据必须提供用途",
                rule="purpose_required",
                alternative="说明当前用途并重新请求；无用途或权限不明一律拒绝。",
                details={"evidenceId": evidence_id},
            )
        if self._authorizer is None:
            return
        request = AccessRequest(
            action=action,
            project=self.project,
            actor=actor_value,
            purpose=purpose,
            evidence_id=evidence_id,
            candidate=candidate,
            target_project=target_project,
        )
        try:
            decision = self._authorizer(request)
        except Exception as exc:
            raise ArtifactError(
                DENIED,
                "权限核实失败，按无权处理",
                rule="authorizer_error",
                alternative="核对项目授权配置或向项目负责人确认权限后重试。",
            ) from exc
        allowed = decision is True or (
            isinstance(decision, Mapping) and decision.get("allowed") is True
        )
        if not allowed:
            reason = "authorizer_denied"
            if isinstance(decision, Mapping):
                raw_reason = decision.get("reason")
                if isinstance(raw_reason, str) and raw_reason.strip():
                    reason = raw_reason.strip()[:128]
            raise ArtifactError(
                DENIED,
                "当前主体无权执行该操作",
                rule=reason,
                alternative="向项目负责人确认权限、用途与项目绑定后重试。",
                details={"action": action, "evidenceId": evidence_id},
            )

    def _selector(self, value: Any) -> str:
        """接受 evidenceId 或 artifact://<project>/<evidenceId>；跨项目拒绝。"""
        if isinstance(value, str) and value.startswith(REF_SCHEME):
            project, evidence_id = parse_ref(value)
            if project != self.project:
                raise ArtifactError(
                    CROSS_PROJECT,
                    "逻辑引用属于其他项目，当前项目绑定不得跨项目解析",
                    rule="cross_project_reference",
                    alternative="切换到该项目绑定后再操作；禁止跨项目搜索或复用其他项目路径。",
                    details={"ref": value, "evidenceId": evidence_id},
                )
            return evidence_id
        return validate_evidence_id(value)

    # ---- 后端构建与调用 ---------------------------------------------------

    def _local_backend(self, config: ProjectConfig) -> Any:
        override = self._backends.get("local")
        if override is not None:
            return override
        return LocalBackend(config.artifacts_dir)

    def _s3_backend(
        self, config: ProjectConfig, *, timeout: float | None, evidence_id: str | None = None
    ) -> Any:
        if config.s3 is None:
            raise ArtifactError(
                NOT_CONFIGURED,
                "本机未配置该项目的 S3 兼容归档",
                rule="s3_not_configured",
                alternative=(
                    "本机默认继续使用本地原件；需要访问指定归档时，在本机配置端点、桶、"
                    "前缀与凭据引用后主动重试指定对象。"
                ),
                details={"evidenceId": evidence_id},
            )
        override = self._backends.get("s3")
        if override is not None:
            return override
        credential = self._credential_resolver(config.s3.credential_ref)
        if credential is None:
            raise ArtifactError(
                DENIED,
                "本机凭据管理未提供所需凭据",
                rule="credential_missing",
                alternative="由本机凭据管理提供该凭据引用后重试；不回退到其他位置或旧配置。",
                details={"evidenceId": evidence_id},
            )
        if self._s3_client_factory is None:
            raise ArtifactError(
                NOT_CONFIGURED,
                "未提供本机 S3 客户端适配器",
                rule="s3_client_unavailable",
                alternative="在获授权的联合验证中注入真实 S3 客户端；本机场景继续使用本地原件。",
                details={"evidenceId": evidence_id},
            )
        try:
            client = self._s3_client_factory(config.s3, credential)
        except ArtifactError:
            raise
        except Exception as exc:
            raise ArtifactError(
                UNAVAILABLE,
                "本机 S3 客户端不可用",
                rule="s3_client_failed",
                alternative="检查本机 S3 配置与客户端适配后重试；本地原件不受影响。",
            ) from exc
        if client is None:
            raise ArtifactError(
                NOT_CONFIGURED,
                "本机 S3 客户端未就绪",
                rule="s3_client_unavailable",
                alternative="配置可用的本机 S3 客户端适配器后重试指定对象。",
                details={"evidenceId": evidence_id},
            )
        effective = timeout if timeout is not None else self._timeout
        return S3Backend(config.s3, self.project, client, default_timeout=effective)

    def _backend_for(
        self,
        config: ProjectConfig,
        location: Mapping[str, Any],
        *,
        timeout: float | None,
        evidence_id: str | None = None,
    ) -> Any:
        backend_name = location.get("backend")
        if backend_name == "local":
            return self._local_backend(config)
        if backend_name == "s3":
            return self._s3_backend(config, timeout=timeout, evidence_id=evidence_id)
        raise ArtifactError(
            INVALID_ARGUMENT,
            "未知存储后端",
            rule="unknown_backend",
            alternative="仅支持本机 local 与可选 s3 归档。",
            details={"evidenceId": evidence_id, "backend": backend_name},
        )

    def _backend_error(
        self,
        failure: BackendFailure,
        *,
        operation: str,
        evidence_id: str | None = None,
        backend: str | None = None,
    ) -> ArtifactError:
        kind = failure.kind
        reason = failure.reason or "backend_failure"
        details = {"evidenceId": evidence_id, "backend": backend, "reason": reason}
        if operation == "write" and kind == "unavailable" and reason in (
            "write_failed",
            "write_permission",
            "promote_failed",
        ):
            return ArtifactError(
                WRITE_FAILED,
                "写入本机过程存储失败",
                rule=reason,
                alternative="仅该对象未提交；其他对象不受影响。检查本机存储空间或目录权限后按原请求号重试。",
                details=details,
            )
        if kind == "missing":
            return ArtifactError(
                MISSING,
                "指定位置缺少对象原件",
                rule=reason,
                alternative="补件后用 Repair 重核、恢复指定位置可读或另行复验；不得静默使用其他项目或旧版本。",
                details=details,
            )
        if kind == "denied":
            return ArtifactError(
                DENIED,
                "无权访问指定对象或凭据不可用",
                rule=reason,
                alternative="核对当前主体权限、项目绑定或本机凭据后重试。",
                details=details,
            )
        if kind == "timeout":
            return ArtifactError(
                TIMEOUT,
                "访问指定位置超时",
                rule=reason,
                alternative="核对连接后按同一引用主动重试；本地其他对象与无关任务可继续。",
                details=details,
            )
        if kind == "conflict":
            if reason == "size_exceeded":
                return ArtifactError(
                    CONFLICT,
                    "对象内容长度超过声明长度",
                    rule="size_mismatch",
                    alternative="核对提交长度与摘要后重新 Stage。",
                    details=details,
                )
            if reason in ("symlink_not_allowed", "path_escape"):
                return ArtifactError(
                    CONFLICT,
                    "拒绝不安全的存储路径形态",
                    rule=reason,
                    alternative="使用项目内普通对象键；不跟随符号链接、不越出项目目录。",
                    details=details,
                )
            return ArtifactError(
                CONFLICT,
                "对象内容或目标状态冲突",
                rule=reason,
                alternative="核对映射、原件或目标状态后重试；不覆盖未知对象，不套用旧核验结果。",
                details=details,
            )
        return ArtifactError(
            UNAVAILABLE,
            "指定位置不可访问",
            rule=reason,
            alternative="检查本机配置、目录或服务连接后重试；不影响无关对象与本地任务。",
            details=details,
        )

    def _invoke(
        self,
        evidence_id: str | None,
        backend_name: str,
        operation: str,
        func: Callable[..., Any],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        try:
            return func(*args, **kwargs)
        except ArtifactError:
            raise
        except BackendFailure as exc:
            raise self._backend_error(
                exc, operation=operation, evidence_id=evidence_id, backend=backend_name
            ) from exc
        except TimeoutError as exc:
            raise self._backend_error(
                BackendFailure("timeout", "backend_timeout"),
                operation=operation,
                evidence_id=evidence_id,
                backend=backend_name,
            ) from exc
        except PermissionError as exc:
            raise self._backend_error(
                BackendFailure("denied", "access_denied"),
                operation=operation,
                evidence_id=evidence_id,
                backend=backend_name,
            ) from exc
        except FileNotFoundError as exc:
            raise self._backend_error(
                BackendFailure("missing", "object_not_found"),
                operation=operation,
                evidence_id=evidence_id,
                backend=backend_name,
            ) from exc
        except ConnectionError as exc:
            raise self._backend_error(
                BackendFailure("unavailable", "connection_failed"),
                operation=operation,
                evidence_id=evidence_id,
                backend=backend_name,
            ) from exc
        except OSError as exc:
            raise self._backend_error(
                BackendFailure("unavailable", f"{operation}_failed"),
                operation=operation,
                evidence_id=evidence_id,
                backend=backend_name,
            ) from exc

    # ---- 摘要/长度校验与核验视图 ------------------------------------------

    def _verify_claim_bytes(
        self,
        evidence_id: str,
        data: bytes,
        expected_digest: str,
        expected_size: int,
        *,
        context: str = "对象",
    ) -> tuple[str, str]:
        actual_size = len(data)
        if actual_size != expected_size:
            raise ArtifactError(
                CONFLICT,
                f"{context}长度与引用不符",
                rule="size_mismatch",
                alternative="核对原件或补件后重核；缺证不得判通过，不覆盖原结论。",
                details={
                    "evidenceId": evidence_id,
                    "expectedSize": expected_size,
                    "actualSize": actual_size,
                },
            )
        digest, digest_hex = digest_of_bytes(data)
        if digest != expected_digest:
            raise ArtifactError(
                CONFLICT,
                f"{context}摘要与引用不符",
                rule="digest_mismatch",
                alternative="核对映射或补件后重核；新内容请另建证据 ID（Stage/Attach），保留原结论。",
                details={
                    "evidenceId": evidence_id,
                    "expectedDigest": expected_digest,
                    "actualDigest": digest,
                },
            )
        return digest, digest_hex

    def _verify_bytes(
        self, data: bytes, metadata: Mapping[str, Any], *, context: str = "对象"
    ) -> tuple[str, str]:
        return self._verify_claim_bytes(
            str(metadata["evidenceId"]),
            data,
            str(metadata["digest"]),
            int(metadata["size"]),
            context=context,
        )

    def _verification_status(
        self,
        record: Mapping[str, Any],
        config: ProjectConfig,
        *,
        check_local: bool = False,
    ) -> VerificationStatus:
        primary = record.get("primaryLocation")
        if not isinstance(primary, Mapping) or not primary.get("backend") or not primary.get("key"):
            return VerificationStatus(
                False, None, "original_unavailable", "原件不可用，未重新验证；历史结论保留。"
            )
        backend_name = str(primary["backend"])
        current_fp = backend_fingerprint(config, backend_name)
        if backend_name == "s3" and config.s3 is None:
            return VerificationStatus(
                False,
                None,
                "configuration_missing",
                "本机缺少该后端的配置，原件可用性未核；历史结论保留。",
            )
        verified = record.get("verified")
        if record.get("status") == "verified" and isinstance(verified, Mapping):
            if current_fp is None:
                return VerificationStatus(
                    False, None, "configuration_missing", "本机缺少该后端的配置，原件可用性未核；历史结论保留。"
                )
            if (
                verified.get("backend") == primary.get("backend")
                and verified.get("key") == primary.get("key")
                and verified.get("configFingerprint") == current_fp
            ):
                if check_local and backend_name == "local":
                    # 只读本地元数据层面的存在性检查；不访问远端、不读取字节。
                    try:
                        self._local_backend(config).size(str(primary["key"]), timeout=None)
                    except Exception:
                        return VerificationStatus(
                            False,
                            None,
                            "original_missing",
                            "原件缺失，未重新验证；历史结论保留。",
                        )
                message = (
                    "已按当前本机配置核验，可用于相应门。"
                    if check_local
                    else "已有当前配置下的核验记录（本次仅读元数据，未读取原件）。"
                )
                return VerificationStatus(
                    True,
                    record.get("verifiedAt"),
                    None,
                    message,
                )
            return VerificationStatus(
                False,
                None,
                "verification_stale",
                "本机配置或位置已变，既有核验不适用于当前位置；需按引用重新核验。",
            )
        return VerificationStatus(
            False, None, "original_unavailable", "原件不可用，未重新验证；历史结论保留。"
        )

    @staticmethod
    def _primary_view(record: Mapping[str, Any]) -> dict[str, Any] | None:
        primary = record.get("primaryLocation")
        if not isinstance(primary, Mapping):
            return None
        return {"backend": primary.get("backend"), "key": primary.get("key")}

    @staticmethod
    def _location_summary(entry: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "backend": entry.get("backend"),
            "key": entry.get("key"),
            "role": entry.get("role"),
            "verifiedAt": entry.get("verifiedAt"),
            "locationRev": entry.get("locationRev"),
        }

    def _canonical_key(self, evidence_id: str, digest_hex: str) -> str:
        return canonical_object_key(evidence_id, digest_hex)

    def _try_get_local_object(
        self, evidence_id: str, local_backend: Any, key: str
    ) -> bytes | None:
        try:
            return self._invoke(evidence_id, "local", "read", local_backend.get, key)
        except ArtifactError as exc:
            if exc.code == MISSING:
                return None
            raise

    def _source_chunks(
        self, data: Any, source: Any
    ) -> Iterable[bytes]:
        if data is not None:
            if not isinstance(data, (bytes, bytearray, memoryview)):
                raise ArtifactError(
                    INVALID_ARGUMENT,
                    "data 必须是字节",
                    rule="source_type",
                    alternative="传入 bytes/bytearray/memoryview，或改用 source 文件路径。",
                )
            yield bytes(data)
            return
        if isinstance(source, (str, Path)):
            path = Path(source).expanduser()
        else:
            raise ArtifactError(
                INVALID_ARGUMENT,
                "source 必须是本地文件路径",
                rule="source_type",
                alternative="传入单个可读文件路径，或直接传入 data 字节。",
            )
        try:
            if path.is_dir():
                raise ArtifactError(
                    INVALID_ARGUMENT,
                    "来源路径不是普通文件",
                    rule="source_not_file",
                    alternative="提供单个可读文件或直接传入字节。",
                )
            handle = path.open("rb")
        except ArtifactError:
            raise
        except FileNotFoundError as exc:
            raise ArtifactError(
                MISSING,
                "来源文件不存在",
                rule="source_missing",
                alternative="提供可读原件路径或直接传入字节。",
                ) from exc
        except PermissionError as exc:
            raise ArtifactError(
                UNAVAILABLE,
                "来源文件不可读",
                rule="source_unreadable",
                alternative="恢复该文件可读或提供其他可读原件后重试。",
            ) from exc
        except OSError as exc:
            raise ArtifactError(
                UNAVAILABLE,
                "来源文件不可读",
                rule="source_unreadable",
                alternative="恢复该文件可读或提供其他可读原件后重试。",
            ) from exc
        try:
            with handle:
                while True:
                    try:
                        chunk = handle.read(STAGE_CHUNK_SIZE)
                    except OSError as exc:
                        raise ArtifactError(
                            UNAVAILABLE,
                            "读取来源文件失败",
                            rule="source_unreadable",
                            alternative="恢复该文件可读后重试。",
                        ) from exc
                    if not chunk:
                        break
                    yield chunk
        finally:
            handle.close()

    def _verify_source_content(
        self,
        data: Any,
        source: Any,
        *,
        digest_hex: str,
        size: int,
        candidate: str,
    ) -> None:
        hasher = hashlib.sha256()
        total = 0
        for chunk in self._source_chunks(data, source):
            total += len(chunk)
            if total > size:
                raise ArtifactError(
                    CONFLICT,
                    "对象长度超过声明长度",
                    rule="size_mismatch",
                    alternative="核对提交长度与摘要后重新 Stage；未登记任何证据。",
                    details={
                        "candidate": candidate,
                        "expectedSize": size,
                        "actualSizeAtLeast": total,
                    },
                )
            hasher.update(chunk)
        if total != size:
            raise ArtifactError(
                CONFLICT,
                "对象长度与声明不符",
                rule="size_mismatch",
                alternative="核对提交长度与摘要后重新 Stage；未登记任何证据。",
                details={"candidate": candidate, "expectedSize": size, "actualSize": total},
            )
        actual_hex = hasher.hexdigest()
        if actual_hex != digest_hex:
            raise ArtifactError(
                CONFLICT,
                "对象摘要与声明不符",
                rule="digest_mismatch",
                alternative="核对原件与摘要后重新 Stage；未登记任何证据。",
                details={
                    "candidate": candidate,
                    "expectedDigest": f"sha256:{digest_hex}",
                    "actualDigest": f"sha256:{actual_hex}",
                },
            )

    def _cleanup_staging_candidate(self, backend: Any, staging_key: str) -> None:
        delete = getattr(backend, "delete_staging", None)
        if callable(delete):
            try:
                delete(staging_key)
            except ArtifactError:
                pass

    def _staging_exists(self, backend: Any, staging_key: str) -> bool:
        exists = getattr(backend, "staging_exists", None)
        if not callable(exists):
            return False
        return bool(exists(staging_key))

    def _new_upload_id(self, request_id: str | None) -> str:
        if request_id is not None:
            material = f"{self.project}\x00{request_id}".encode()
            return "up-" + hashlib.sha256(material).hexdigest()[:24]
        return "up-" + uuid.uuid4().hex[:24]

    def _validate_text_field(
        self, value: Any, field: str, *, max_length: int, allow_empty: bool = False
    ) -> str:
        if not isinstance(value, str):
            raise ArtifactError(
                INVALID_ARGUMENT,
                f"{field} 必须是字符串",
                rule=f"{field}_format",
                alternative=f"提供合法的 {field} 字符串。",
            )
        if not allow_empty and not value.strip():
            raise ArtifactError(
                INVALID_ARGUMENT,
                f"{field} 不能为空",
                rule=f"{field}_format",
                alternative=f"提供非空的 {field}。",
            )
        if len(value) > max_length or "\x00" in value:
            raise ArtifactError(
                INVALID_ARGUMENT,
                f"{field} 长度或字符不合法",
                rule=f"{field}_format",
                alternative=f"{field} 最长 {max_length} 字符且不含空字节。",
            )
        return value

    def _check_existing_pending_metadata(
        self,
        record: Mapping[str, Any],
        *,
        evidence_id: str,
        project: str,
        candidate: str,
        digest: str,
        size: int,
        media: str,
        summary: str,
    ) -> None:
        meta = record.get("metadata")
        if not isinstance(meta, Mapping):
            raise ArtifactError(
                STATE_INVALID,
                "本地证据记录缺少元数据",
                rule="evidence_metadata_missing",
                alternative="隔离该记录并核对；不要覆盖原结论。",
                details={"evidenceId": evidence_id},
            )
        mismatched: list[str] = []
        if meta.get("project") != project:
            mismatched.append("project")
        if meta.get("candidate") != candidate:
            mismatched.append("candidate")
        if meta.get("digest") != digest:
            mismatched.append("digest")
        if meta.get("size") != size:
            mismatched.append("size")
        if meta.get("media") != media:
            mismatched.append("media")
        if mismatched:
            raise ArtifactError(
                CONFLICT,
                "待证记录元数据与提交不一致",
                rule="pending_metadata_mismatch",
                alternative="核对原待证记录与原件；同 ID 异内容应隔离，不能覆盖原结论。",
                details={"evidenceId": evidence_id, "fields": mismatched},
            )
        if summary and meta.get("summary") and summary != meta.get("summary"):
            raise ArtifactError(
                CONFLICT,
                "待证记录摘要说明与提交不一致",
                rule="summary_mismatch",
                alternative="保持原摘要说明，或使用新的证据 ID 登记新内容。",
                details={"evidenceId": evidence_id},
            )

    def _metadata_from_upload(self, upload: Mapping[str, Any], evidence_id: str) -> dict[str, Any]:
        return {
            "project": upload["project"],
            "evidenceId": evidence_id,
            "candidate": upload["candidate"],
            "summary": upload.get("summary") or "",
            "digest": upload["digest"],
            "size": upload["size"],
            "media": upload["media"],
        }

    def _contract_view(self, record: Mapping[str, Any]) -> dict[str, Any]:
        metadata = record.get("metadata")
        if not isinstance(metadata, Mapping) or set(metadata.keys()) != set(METADATA_FIELDS):
            raise ArtifactError(
                STATE_INVALID,
                "本地证据记录元数据不完整",
                rule="evidence_metadata_invalid",
                alternative="隔离该记录并核对；不要静默改写原结论。",
            )
        return contract_metadata_view(metadata)

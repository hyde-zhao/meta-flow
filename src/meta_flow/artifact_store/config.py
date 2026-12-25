"""本机项目配置、路径校验、凭据引用解析与配置指纹（SPEC-R5-BLOB）。

默认 artifacts 目录：~/.meta-flow/projects/<projectId>/artifacts/，必须位于 Git
工作树之外。配置缺失时使用本地默认，不影响本地启动；配置只保留在本机，不随
契约或交接传播，也不进入回执。S3 仅保存端点、桶、前缀与凭据引用，凭据值由
本机凭据管理通过 resolver 提供。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from .errors import CONFIG_INVALID, ArtifactError
from .models import ProjectConfig, S3Settings
from .refs import validate_project_id

CONFIG_SCHEMA = 1
_ROOT_KEYS = frozenset({"schema", "project", "artifacts_dir", "s3"})
_S3_KEYS = frozenset({"endpoint", "bucket", "prefix", "credential_ref"})
_BUCKET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,254}$")
_PREFIX_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def default_store_root() -> Path:
    return Path.home() / ".meta-flow"


def project_home(store_root: Path | str, project: str) -> Path:
    validate_project_id(project)
    return Path(store_root).expanduser() / "projects" / project


def _config_path(store_root: Path | str, project: str) -> Path:
    return project_home(store_root, project) / "config.yaml"


def default_project_config(store_root: Path | str, project: str) -> ProjectConfig:
    home = project_home(store_root, project)
    artifacts_dir = _absolute_path(home / "artifacts", rule="artifacts_dir_not_absolute")
    return ProjectConfig(project=project, artifacts_dir=artifacts_dir, s3=None)


def _absolute_path(value: Any, *, rule: str) -> Path:
    if isinstance(value, Path):
        candidate = value
    elif isinstance(value, str) and value.strip():
        candidate = Path(value).expanduser()
    else:
        raise ArtifactError(
            CONFIG_INVALID,
            "本机 artifacts 目录路径不合法",
            rule=rule,
            alternative="在本机项目配置中提供绝对路径（或 ~ 开头），且位于 Git 工作树之外。",
        )
    if not candidate.is_absolute():
        raise ArtifactError(
            CONFIG_INVALID,
            "本机 artifacts 目录必须是绝对路径",
            rule=rule,
            alternative="在本机项目配置中提供绝对路径（或 ~ 开头），且位于 Git 工作树之外。",
        )
    return candidate.resolve(strict=False)


def _inside_git_worktree(path: Path) -> bool:
    candidate = path.resolve(strict=False)
    for parent in (candidate, *candidate.parents):
        if (parent / ".git").exists():
            return True
    return False


def validate_artifacts_dir(path: Path) -> Path:
    resolved = path.resolve(strict=False)
    if _inside_git_worktree(resolved):
        raise ArtifactError(
            CONFIG_INVALID,
            "本机过程原件目录不得位于 Git 工作树内",
            rule="artifacts_dir_inside_git",
            alternative="将本机项目 artifacts 目录改到 Git 工作树之外的本地数据盘，然后重试；禁止退回契约库。",
        )
    if resolved.exists() and not resolved.is_dir():
        raise ArtifactError(
            CONFIG_INVALID,
            "本机 artifacts 目录路径已被非目录占用",
            rule="artifacts_dir_not_directory",
            alternative="选择其他本地目录或修复该路径后重试。",
        )
    return resolved


def validate_s3_settings(settings: S3Settings) -> S3Settings:
    if not isinstance(settings, S3Settings):
        raise ArtifactError(
            CONFIG_INVALID,
            "S3 配置类型不合法",
            rule="s3_config_type",
            alternative="使用 S3Settings(endpoint, bucket, prefix, credential_ref)。",
        )
    endpoint = settings.endpoint
    if not isinstance(endpoint, str) or not endpoint.strip() or any(ch.isspace() for ch in endpoint):
        raise ArtifactError(
            CONFIG_INVALID,
            "S3 端点格式不合法",
            rule="s3_endpoint",
            alternative="提供 http:// 或 https:// 的 S3 兼容端点。",
        )
    parsed = urlsplit(endpoint)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ArtifactError(
            CONFIG_INVALID,
            "S3 端点格式不合法",
            rule="s3_endpoint",
            alternative="提供 http:// 或 https:// 的 S3 兼容端点。",
        )
    bucket = settings.bucket
    if not isinstance(bucket, str) or not _BUCKET_RE.match(bucket):
        raise ArtifactError(
            CONFIG_INVALID,
            "S3 桶名格式不合法",
            rule="s3_bucket",
            alternative="提供合法的 S3 桶名（字母/数字开头，可含 . _ -）。",
        )
    prefix = settings.prefix
    if not isinstance(prefix, str) or len(prefix) > 512 or "\x00" in prefix:
        raise ArtifactError(
            CONFIG_INVALID,
            "S3 前缀格式不合法",
            rule="s3_prefix",
            alternative="提供项目内安全前缀（可留空），不得包含空段或上级目录。",
        )
    normalized_prefix = prefix.strip("/")
    if normalized_prefix:
        for segment in normalized_prefix.split("/"):
            if not segment or segment in (".", "..") or not _PREFIX_SEGMENT_RE.match(segment):
                raise ArtifactError(
                    CONFIG_INVALID,
                    "S3 前缀格式不合法",
                    rule="s3_prefix",
                    alternative="提供项目内安全前缀（可留空），不得包含空段或上级目录。",
                )
    credential_ref = settings.credential_ref
    if (
        not isinstance(credential_ref, str)
        or not credential_ref.strip()
        or len(credential_ref) > 512
        or any(ord(ch) < 32 or ch.isspace() for ch in credential_ref)
    ):
        raise ArtifactError(
            CONFIG_INVALID,
            "S3 凭据引用格式不合法",
            rule="s3_credential_ref",
            alternative="提供本机凭据管理中的引用名（不含密钥值）。",
        )
    return S3Settings(
        endpoint=endpoint,
        bucket=bucket,
        prefix=normalized_prefix,
        credential_ref=credential_ref,
    )


def load_project_config(store_root: Path | str, project: str) -> ProjectConfig:
    """读取本机项目配置；文件缺失返回默认本地配置，不触发远端访问。"""
    validate_project_id(project)
    path = _config_path(store_root, project)
    if not path.exists():
        config = default_project_config(store_root, project)
        validate_artifacts_dir(config.artifacts_dir)
        return config
    if _inside_git_worktree(path.parent):
        raise ArtifactError(
            CONFIG_INVALID,
            "本机项目配置不得位于 Git 工作树内",
            rule="config_inside_git",
            alternative="将本机项目配置保存在 ~/.meta-flow/projects/<projectId>/ 下，不写入契约或交付仓。",
        )
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ArtifactError(
            CONFIG_INVALID,
            "本机项目配置不可读或损坏",
            rule="config_corrupt",
            alternative="核对本机项目配置格式后重试；缺失配置时默认只使用本地 artifacts 目录。",
        ) from exc
    if not isinstance(raw, Mapping):
        raise ArtifactError(
            CONFIG_INVALID,
            "本机项目配置必须是映射",
            rule="config_format",
            alternative="参考项目配置字段 schema/project/artifacts_dir/s3。",
        )
    unknown = sorted(set(raw.keys()) - _ROOT_KEYS)
    if unknown:
        raise ArtifactError(
            CONFIG_INVALID,
            "本机项目配置含未知字段",
            rule="config_unknown_fields",
            alternative="仅使用 schema/project/artifacts_dir/s3。",
            details={"fields": unknown},
        )
    if raw.get("schema") != CONFIG_SCHEMA:
        raise ArtifactError(
            CONFIG_INVALID,
            "本机项目配置模式不受支持",
            rule="config_schema",
            alternative="使用 schema 1 的配置格式。",
        )
    if raw.get("project") != project:
        raise ArtifactError(
            CONFIG_INVALID,
            "本机项目配置与当前项目不匹配",
            rule="config_project_mismatch",
            alternative="核对项目绑定，禁止把其他项目配置套用到当前项目。",
        )
    artifacts_value = raw.get("artifacts_dir")
    if artifacts_value is None:
        config = default_project_config(store_root, project)
        artifacts_dir = config.artifacts_dir
    else:
        artifacts_dir = _absolute_path(artifacts_value, rule="artifacts_dir_not_absolute")
    artifacts_dir = validate_artifacts_dir(artifacts_dir)
    s3: S3Settings | None = None
    s3_raw = raw.get("s3")
    if s3_raw is not None:
        if not isinstance(s3_raw, Mapping):
            raise ArtifactError(
                CONFIG_INVALID,
                "本机 S3 配置必须是映射",
                rule="s3_config_format",
                alternative="使用 endpoint/bucket/prefix/credential_ref 字段。",
            )
        unknown_s3 = sorted(set(s3_raw.keys()) - _S3_KEYS)
        if unknown_s3:
            raise ArtifactError(
                CONFIG_INVALID,
                "本机 S3 配置含未知字段",
                rule="s3_config_unknown_fields",
                alternative="仅使用 endpoint/bucket/prefix/credential_ref。",
                details={"fields": unknown_s3},
            )
        s3 = validate_s3_settings(
            S3Settings(
                endpoint=s3_raw.get("endpoint"),  # type: ignore[arg-type]
                bucket=s3_raw.get("bucket"),  # type: ignore[arg-type]
                prefix=s3_raw.get("prefix", ""),  # type: ignore[arg-type]
                credential_ref=s3_raw.get("credential_ref"),  # type: ignore[arg-type]
            )
        )
    return ProjectConfig(project=project, artifacts_dir=artifacts_dir, s3=s3)


def save_project_config(store_root: Path | str, config: ProjectConfig) -> None:
    """校验并原子保存本机项目配置（不写入契约或 Git 工作树）。"""
    if not isinstance(config, ProjectConfig):
        raise ArtifactError(
            CONFIG_INVALID,
            "配置类型不合法",
            rule="config_type",
            alternative="使用 ProjectConfig(project, artifacts_dir, s3)。",
        )
    validate_project_id(config.project)
    if not isinstance(config.artifacts_dir, Path):
        raise ArtifactError(
            CONFIG_INVALID,
            "本机 artifacts 目录必须是绝对路径",
            rule="artifacts_dir_not_absolute",
            alternative="在本机项目配置中提供绝对路径（或 ~ 开头），且位于 Git 工作树之外。",
        )
    expanded_artifacts = config.artifacts_dir.expanduser()
    if not expanded_artifacts.is_absolute():
        raise ArtifactError(
            CONFIG_INVALID,
            "本机 artifacts 目录必须是绝对路径",
            rule="artifacts_dir_not_absolute",
            alternative="在本机项目配置中提供绝对路径（或 ~ 开头），且位于 Git 工作树之外。",
        )
    artifacts_dir = validate_artifacts_dir(expanded_artifacts)
    path = _config_path(store_root, config.project)
    if _inside_git_worktree(path.parent):
        raise ArtifactError(
            CONFIG_INVALID,
            "本机项目配置不得写入 Git 工作树",
            rule="config_inside_git",
            alternative=f"使用默认本机目录 ~/.meta-flow/projects/{config.project}/ 保存本机配置。",
        )
    payload: dict[str, Any] = {
        "schema": CONFIG_SCHEMA,
        "project": config.project,
        "artifacts_dir": str(artifacts_dir),
    }
    if config.s3 is not None:
        s3 = validate_s3_settings(config.s3)
        payload["s3"] = {
            "endpoint": s3.endpoint,
            "bucket": s3.bucket,
            "prefix": s3.prefix,
            "credential_ref": s3.credential_ref,
        }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=".config.yaml.tmp-", dir=str(path.parent))
        try:
            os.chmod(temp_name, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                yaml.safe_dump(payload, handle, sort_keys=False, allow_unicode=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, path)
        except BaseException:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise
        _fsync_dir(path.parent)
    except OSError as exc:
        raise ArtifactError(
            CONFIG_INVALID,
            "本机项目配置写入失败",
            rule="config_write_failed",
            alternative="检查本机配置目录权限后重试；配置缺失时仍可按默认本地配置运行。",
        ) from exc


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


def backend_fingerprint(config: ProjectConfig, backend: str) -> str | None:
    """计算本机后端配置指纹（仅保存摘要，不暴露端点/桶/路径/凭据引用）。"""
    if backend == "local":
        material = json.dumps({"backend": "local", "dir": str(config.artifacts_dir)}, sort_keys=True)
    elif backend == "s3":
        if config.s3 is None:
            return None
        s3 = config.s3
        material = json.dumps(
            {
                "backend": "s3",
                "endpoint": s3.endpoint,
                "bucket": s3.bucket,
                "prefix": s3.prefix,
                "credential_ref": s3.credential_ref,
            },
            sort_keys=True,
        )
    else:
        return None
    return "sha256:" + hashlib.sha256(material.encode("utf-8")).hexdigest()


def default_credential_resolver(ref: str) -> object | None:
    """默认凭据解析：仅支持 env:<NAME>；其余引用需由本机凭据管理注入 resolver。"""
    if not isinstance(ref, str) or not ref.startswith("env:"):
        return None
    name = ref[len("env:") :]
    if not _ENV_NAME_RE.match(name):
        return None
    value = os.environ.get(name)
    return value if value else None

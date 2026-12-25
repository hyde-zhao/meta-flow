"""ArtifactStore 测试替身与辅助（不直接含测试用例）。"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from meta_flow.artifact_store import (
    ArtifactStore,
    LocalBackend,
    ProjectConfig,
    S3Settings,
    default_project_config,
    save_project_config,
)
from meta_flow.artifact_store.errors import BackendFailure


def digest_pair(data: bytes) -> tuple[str, str]:
    hex_value = hashlib.sha256(data).hexdigest()
    return f"sha256:{hex_value}", hex_value


def s3_cfg(
    *,
    endpoint: str = "https://s3-a.example.test",
    bucket: str = "bucket-a",
    prefix: str = "pfx",
    credential_ref: str = "cred:fake",
) -> S3Settings:
    return S3Settings(
        endpoint=endpoint, bucket=bucket, prefix=prefix, credential_ref=credential_ref
    )


def configure_project(
    base: Path,
    project: str = "A",
    *,
    s3: S3Settings | None = None,
    artifacts_dir: Path | None = None,
) -> Path:
    root = Path(base) / ".meta-flow"
    cfg = default_project_config(root, project)
    if artifacts_dir is not None:
        cfg = ProjectConfig(project=project, artifacts_dir=Path(artifacts_dir), s3=cfg.s3)
    if s3 is not None:
        cfg = ProjectConfig(project=cfg.project, artifacts_dir=cfg.artifacts_dir, s3=s3)
    save_project_config(root, cfg)
    return root


class FakeS3Central:
    """内存 S3 故障替身；按 (bucket, full_key) 存储，只记录显式调用。"""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}
        self.calls: list[dict[str, Any]] = []
        self.timeout = False
        self.offline = False
        self.denied_buckets: set[str] = set()
        self.denied_keys: set[tuple[str, str]] = set()

    def put(self, bucket: str, key: str, data: bytes) -> None:
        self.objects[(bucket, key)] = bytes(data)

    def get(self, bucket: str, key: str) -> bytes | None:
        return self.objects.get((bucket, key))

    def delete(self, bucket: str, key: str) -> None:
        self.objects.pop((bucket, key), None)

    def call_log(self, op: str | None = None) -> list[dict[str, Any]]:
        if op is None:
            return list(self.calls)
        return [entry for entry in self.calls if entry["op"] == op]


class FakeS3Client:
    def __init__(self, central: FakeS3Central, endpoint: str, bucket: str, credential: Any) -> None:
        self.central = central
        self.endpoint = endpoint
        self.bucket = bucket
        self.credential = credential

    def _guard(self, op: str, key: str, timeout: float | None) -> None:
        self.central.calls.append(
            {
                "op": op,
                "endpoint": self.endpoint,
                "bucket": self.bucket,
                "key": key,
                "timeout": timeout,
                "credential_present": self.credential is not None,
            }
        )
        if self.central.timeout:
            raise TimeoutError("simulated timeout")
        if self.central.offline:
            raise ConnectionError("simulated offline")
        if self.bucket in self.central.denied_buckets or (self.bucket, key) in self.central.denied_keys:
            raise PermissionError("simulated denied")

    def put_object(self, key: str, data: bytes, *, timeout: float | None = None) -> None:
        self._guard("put", key, timeout)
        self.central.objects[(self.bucket, key)] = bytes(data)

    def get_object(self, key: str, *, timeout: float | None = None) -> bytes:
        self._guard("get", key, timeout)
        try:
            return bytes(self.central.objects[(self.bucket, key)])
        except KeyError as exc:
            raise KeyError(key) from exc

    def get_object_range(
        self, key: str, start: int, end: int, *, timeout: float | None = None
    ) -> bytes:
        self._guard("get_range", key, timeout)
        try:
            data = self.central.objects[(self.bucket, key)]
        except KeyError as exc:
            raise KeyError(key) from exc
        return bytes(data[start:end])

    def head_object(self, key: str, *, timeout: float | None = None) -> int:
        self._guard("head", key, timeout)
        try:
            return len(self.central.objects[(self.bucket, key)])
        except KeyError as exc:
            raise KeyError(key) from exc


def s3_factory(central: FakeS3Central):
    def factory(settings: Any, credential: Any) -> FakeS3Client:
        return FakeS3Client(central, settings.endpoint, settings.bucket, credential)

    return factory


def fake_credential_resolver(ref: str) -> object | None:
    if ref == "cred:fake":
        return {"token": "top-secret-token"}
    return None


def make_store(
    base: Path,
    project: str = "A",
    *,
    actor: str | None = "worker",
    s3: S3Settings | None = None,
    artifacts_dir: Path | None = None,
    central: FakeS3Central | None = None,
    **kwargs: Any,
) -> ArtifactStore:
    root = Path(base) / ".meta-flow"
    if s3 is not None or artifacts_dir is not None:
        cfg = default_project_config(root, project)
        resolved_artifacts = Path(artifacts_dir) if artifacts_dir is not None else cfg.artifacts_dir
        save_project_config(
            root,
            ProjectConfig(project=project, artifacts_dir=resolved_artifacts, s3=s3),
        )
    if central is not None:
        kwargs.setdefault("s3_client_factory", s3_factory(central))
        kwargs.setdefault("credential_resolver", fake_credential_resolver)
    return ArtifactStore(project, store_root=root, actor=actor, **kwargs)


def stage_and_attach(
    store: ArtifactStore,
    data: bytes,
    *,
    candidate: str = "c1",
    media: str = "text/plain",
    summary: str = "证据摘要",
    evidence_id: str | None = None,
    object_version: str = "v1",
    request_id: str | None = None,
    policy: dict[str, Any] | None = None,
):
    digest, _ = digest_pair(data)
    merged: dict[str, Any] = {"summary": summary}
    if evidence_id is not None:
        merged["evidence_id"] = evidence_id
    if policy:
        merged.update(policy)
    staged = store.stage(
        store.project,
        candidate,
        digest,
        len(data),
        media,
        merged,
        data=data,
        request_id=request_id,
    )
    attached = store.attach(staged.upload_id, object_version, staged.index_rev)
    return staged, attached, digest


class FailingPutLocal(LocalBackend):
    """读正常、写失败的本机后端替身。"""

    def put(self, key: str, data: bytes, *, timeout: float | None = None) -> None:
        del key, data, timeout
        raise BackendFailure("unavailable", "write_failed")


class TimeoutLocal(LocalBackend):
    """读取超时的本机后端替身。"""

    def get(self, key: str, *, timeout: float | None = None) -> bytes:
        del key, timeout
        raise BackendFailure("timeout", "backend_timeout")

    def get_range(
        self, key: str, start: int, end: int, *, timeout: float | None = None
    ) -> bytes:
        del key, start, end, timeout
        raise BackendFailure("timeout", "backend_timeout")

    def size(self, key: str, *, timeout: float | None = None) -> int:
        del key, timeout
        raise BackendFailure("timeout", "backend_timeout")


class FaultOnce:
    """在指定事件触发一次异常（模拟中断/崩溃）。"""

    def __init__(self, event: str, *, repeat: bool = False) -> None:
        self.event = event
        self.repeat = repeat
        self.events: list[str] = []
        self.fired = 0

    def __call__(self, event: str) -> None:
        self.events.append(event)
        if event == self.event and (self.repeat or self.fired == 0):
            self.fired += 1
            raise RuntimeError(f"simulated fault: {event}")


def expect_error(exc_type, func, *args: Any, **kwargs: Any):
    try:
        func(*args, **kwargs)
    except exc_type as exc:  # type: ignore[misc]
        return exc
    raise AssertionError("expected error was not raised")

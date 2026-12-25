"""Deterministic digest helpers for plans, manifests and operation ledgers."""

from __future__ import annotations

import hashlib
import json
from typing import Any


def sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def digest_bytes(data: bytes) -> str:
    return sha256_bytes(data)


def digest_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def object_digest(value: Any) -> str:
    return digest_text(canonical_json(value))


def short_digest(value: str) -> str:
    return value.split(":", 1)[-1][:16]

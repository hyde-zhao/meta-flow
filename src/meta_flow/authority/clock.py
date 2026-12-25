"""Clocks and timestamp helpers for the Authority module.

Authority always evaluates expiry and anomaly detection with the write point's
own clock; client supplied timestamps are observations only.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Protocol


def utcnow() -> datetime:
    return datetime.now(UTC)


def ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def iso(value: datetime) -> str:
    return ensure_utc(value).isoformat(timespec="microseconds")


def from_iso(text: str) -> datetime:
    parsed = datetime.fromisoformat(text)
    return ensure_utc(parsed)


def epoch(value: datetime) -> float:
    return ensure_utc(value).timestamp()


def from_epoch(value: float) -> datetime:
    return datetime.fromtimestamp(value, tz=UTC)


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    """Production write-point clock."""

    def now(self) -> datetime:
        return utcnow()


class ManualClock:
    """Deterministic clock used by fixed-input tests and fault doubles."""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = ensure_utc(start) if start is not None else datetime(2026, 1, 1, tzinfo=UTC)

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> datetime:
        self._now = self._now + timedelta(seconds=seconds)
        return self._now

    def rewind(self, seconds: float) -> datetime:
        self._now = self._now - timedelta(seconds=seconds)
        return self._now

    def set(self, value: datetime) -> datetime:
        self._now = ensure_utc(value)
        return self._now

"""GoalView public service (SPEC-R5-VIEW): ReadViews, Decide, Notify, ProjectViews."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .commands import CommandMixin
from .core import GENERATOR_VERSION, CoreMixin
from .models import ViewSource
from .projections_api import ProjectionMixin
from .readers import ReadMixin
from .source import verify_snapshot_payload
from .util import utc_now


class GoalView(CoreMixin, ReadMixin, CommandMixin, ProjectionMixin):
    """Target, open-item and design-decision views plus five derived projections."""

    def __init__(
        self,
        project: str,
        source: ViewSource | None = None,
        *,
        generator_version: str = GENERATOR_VERSION,
        clock: Callable[[], str] = utc_now,
    ) -> None:
        self._init_core(project, source, generator_version=generator_version, clock=clock)

    @classmethod
    def from_source(
        cls,
        source: ViewSource,
        *,
        generator_version: str = GENERATOR_VERSION,
        clock: Callable[[], str] = utc_now,
    ) -> GoalView:
        return cls(source.project, source, generator_version=generator_version, clock=clock)

    @classmethod
    def from_snapshot(
        cls,
        project: str,
        payload: Any,
        *,
        generator_version: str = GENERATOR_VERSION,
        clock: Callable[[], str] = utc_now,
    ) -> GoalView:
        """Rebuild from a valid snapshot payload only (no old database/logs/tokens)."""

        source = verify_snapshot_payload(payload, project=project)
        return cls(project, source, generator_version=generator_version, clock=clock)


__all__ = ["GoalView", "GENERATOR_VERSION"]

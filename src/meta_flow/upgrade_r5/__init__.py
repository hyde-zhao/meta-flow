"""R5 Upgrade module (SP-08, SPEC-R5-UPGRADE)."""

from __future__ import annotations

from .baselines import ManifestRegistry, builtin_registry
from .errors import UpgradeError
from .inventory_adapter import (
    derive_directory_id,
    from_inventory_report,
    is_compare_report,
    is_inventory_report,
    normalize_observation,
)
from .models import (
    Actor,
    ApplyResult,
    PlanResult,
    ReloadResult,
    ResumeResult,
    RevertCompatibility,
    RevertResult,
    Scope,
)
from .reload_evidence import ReloadEvidence
from .upgrade import UpgradeService

Plan = UpgradeService.plan
Apply = UpgradeService.apply
Resume = UpgradeService.resume
Revert = UpgradeService.revert

__all__ = [
    "Actor",
    "Apply",
    "ApplyResult",
    "ManifestRegistry",
    "Plan",
    "PlanResult",
    "ReloadEvidence",
    "ReloadResult",
    "Revert",
    "RevertCompatibility",
    "RevertResult",
    "Resume",
    "ResumeResult",
    "Scope",
    "UpgradeError",
    "UpgradeService",
    "builtin_registry",
    "derive_directory_id",
    "from_inventory_report",
    "is_compare_report",
    "is_inventory_report",
    "normalize_observation",
]

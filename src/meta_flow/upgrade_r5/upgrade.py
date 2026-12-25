"""R5 Upgrade service: Plan, Apply, Resume, Revert and reload verification.

Interfaces follow SPEC-R5-UPGRADE (SP-08). Upstream Inventory (SP-07) and
StateStore (SP-01) are consumed through normalized adapters and explicit fault
doubles so this module can be unit tested in isolation; joint validation binds
the real upstream implementations.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import errors
from .apply_mixin import ApplyMixin
from .baselines import ManifestRegistry, builtin_registry
from .errors import (
    UnknownInventoryError,
    UpgradeError,
)
from .fsops import (
    make_probes,
)
from .inventory_adapter import (
    from_inventory_report,
    is_compare_report,
    is_inventory_report,
    normalize_observation,
    validate_inventory,
)
from .lifecycle_mixin import LifecycleMixin
from .models import (
    Inventory,
    PlanResult,
)
from .plan_mixin import PlanningMixin
from .reload_mixin import ReloadMixin
from .state import LocalState

# ---------------------------------------------------------------------------
# Error code aliases (single source: errors module)
# ---------------------------------------------------------------------------

BLOCKER_NEEDS_MIGRATION = errors.BLOCKER_NEEDS_MIGRATION
BLOCKER_UNKNOWN_STATE = errors.BLOCKER_UNKNOWN_STATE
BLOCKER_BINDING_MISMATCH = errors.BLOCKER_BINDING_MISMATCH
BLOCKER_LOAD_MISMATCH = errors.BLOCKER_LOAD_MISMATCH
BLOCKER_UNPROVEN_LOAD = errors.BLOCKER_UNPROVEN_LOAD
BLOCKER_SHARED_UNSUPPORTED = errors.BLOCKER_SHARED_UNSUPPORTED
BLOCKER_GLOBAL_FORBIDDEN = errors.BLOCKER_GLOBAL_FORBIDDEN
BLOCKER_BUSINESS_COLLISION = errors.BLOCKER_BUSINESS_COLLISION


def _now() -> str:
    return datetime.now(UTC).isoformat()


class UpgradeService(PlanningMixin, ApplyMixin, LifecycleMixin, ReloadMixin):
    def __init__(
        self,
        *,
        state_dir: str | Path,
        registry: ManifestRegistry | None = None,
        inventory_provider: Callable[[str], Inventory | Mapping[str, Any]] | None = None,
        fault_hook: Callable[[str, dict[str, Any]], None] | None = None,
        store_adapter: Any | None = None,
        write_probe: Callable[[Path, bool], bool] | None = None,
        space_probe: Callable[[Path, int], bool] | None = None,
    ):
        self.state = LocalState(state_dir)
        self.state_dir = Path(state_dir)
        self.registry = registry or builtin_registry()
        self.inventory_provider = inventory_provider
        self.fault_hook = fault_hook
        self.store_adapter = store_adapter
        self._write_probe, self._space_probe = make_probes(write_probe, space_probe)
        self._plans: dict[str, PlanResult] = {}
        self._inventories: dict[str, Inventory] = {}

    def _fault(self, step: str, info: dict[str, Any]) -> None:
        if self.fault_hook is not None:
            self.fault_hook(step, info)

    def _current_inventory(self, inventory_id: str) -> Inventory | None:
        """Use Plan's source priority, including same-ID registration updates."""
        if self.inventory_provider is None and inventory_id not in self._inventories:
            return None
        return self._resolve_inventory(inventory_id)

    def _resolve_inventory(self, inventory_id: str) -> Inventory:
        if self.inventory_provider is not None:
            raw = self.inventory_provider(inventory_id)
            if isinstance(raw, Inventory):
                inv = raw
            elif isinstance(raw, Mapping):
                inv = normalize_observation(raw)
            else:
                raise UnknownInventoryError(inventory_id)
        elif inventory_id in self._inventories:
            inv = self._inventories[inventory_id]
        else:
            raise UnknownInventoryError(inventory_id)
        if inv.inventory_id != inventory_id:
            raise UpgradeError(
                "INVENTORY_MISMATCH",
                f"received inventory {inv.inventory_id} for {inventory_id}",
            )
        return validate_inventory(inv)

    def register_inventory(
        self,
        inventory: Inventory | Mapping[str, Any] | Any,
        *,
        root_resolver: Callable[[Mapping[str, Any]], str] | None = None,
        compare: Any | None = None,
        binding: Any | None = None,
        inventory_id: str | None = None,
        workspace_rel: str | None = None,
        now: Any | None = None,
        max_age_seconds: float | None = None,
    ) -> str:
        if is_compare_report(inventory) and not is_inventory_report(inventory):
            raise UpgradeError(
                "INVALID_INVENTORY",
                "register_inventory expects an InventoryReport and optional CompareReport; "
                "pass the report first",
            )
        if compare is not None or is_inventory_report(inventory):
            normalized = from_inventory_report(
                inventory,
                compare,
                binding,
                inventory_id=inventory_id,
                workspace_rel=workspace_rel,
                root_resolver=root_resolver,
                now=now,
                max_age_seconds=max_age_seconds,
            )
        elif isinstance(inventory, Inventory):
            normalized = validate_inventory(inventory)
        else:
            normalized = normalize_observation(inventory, root_resolver=root_resolver)
        self._inventories[normalized.inventory_id] = normalized
        return normalized.inventory_id


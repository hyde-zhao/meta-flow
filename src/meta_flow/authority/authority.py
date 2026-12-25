"""AuthorityService facade composed from focused operation mixins."""

from __future__ import annotations

from .base import AuthorityBase
from .lease_ops import LeaseOpsMixin
from .managed import ManagedWriteMixin
from .movehome import MoveHomeMixin
from .recovery_ops import RecoveryMixin


class AuthorityService(
    AuthorityBase,
    LeaseOpsMixin,
    MoveHomeMixin,
    ManagedWriteMixin,
    RecoveryMixin,
):
    """Execution rights, cross-machine takeover and managed write arbitration.

    Domain methods mirror SPEC-R5-LEASE: ``acquire``/``Acquire``,
    ``renew``/``Renew``, ``yield_lease``/``Yield`` and ``move_home``/``MoveHome``.
    """

    Acquire = LeaseOpsMixin.acquire
    Renew = LeaseOpsMixin.renew
    Yield = LeaseOpsMixin.yield_lease
    MoveHome = MoveHomeMixin.move_home

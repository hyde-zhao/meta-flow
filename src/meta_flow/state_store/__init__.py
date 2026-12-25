"""StateStore — project main store, body versions, effective snapshots and rebuild.

Domain interfaces (SPEC-R5-STORE):
  Snapshot / Commit / Cutover / Checkpoint / Rebuild
"""

from __future__ import annotations

from . import errors
from .bodies import (
    customization_diff,
    customization_zones,
    extract_links,
    managed_field_diff,
    parse_front_matter,
)
from .checkpoint import (
    CLOSED_STATUSES,
    EXCLUDED_KINDS,
    assess_copy,
    checkpoint,
    compute_business,
    export_checkpoint,
    latest_checkpoint_row,
    mark_synced,
    resume_pending_export,
    snapshot_barrier,
    snapshot_status,
)
from .checks import (
    DeterministicAuthorizer,
    ExclusiveBindingDouble,
    rebind_session,
    registry_authorizer,
)
from .cutover import CUTOVER_STEPS, cutover
from .errors import (
    BUSY,
    CONFLICT,
    CONFLICT_OWNER_DECISION,
    CONSUMER_GAP,
    CORRUPT_CHECKPOINT,
    CURSOR_WATERMARK_MISMATCH,
    DENIED,
    EXPIRED,
    IDEMPOTENCY_CONFLICT,
    INPUT_GAP,
    INVALID_REQUEST,
    MANAGED_FIELD_MODIFIED,
    MISSING,
    NO_SUCH_ENTITY,
    PARTIAL,
    PATH_NOT_APPROVED,
    PROJECT_MISMATCH,
    QUARANTINE,
    READ_ONLY,
    RECOVERY_POINT_PENDING,
    SEALED,
    STALE,
    STALE_BODY,
    STALE_EXPORT,
    STALE_GENERATION,
    STALE_SEQ,
    TARGET_NOT_EMPTY,
    UNCERTAIN,
    UNKNOWN,
    UNKNOWN_SCHEMA,
    StateStoreError,
)
from .projections import build_projections
from .rebuild import Rebuild, rebuild
from .store import StateStore
from .util import (
    CHECKPOINT_SCHEMA,
    PROJECT_DECLARATION_SCHEMA,
    SCHEMA_VERSION,
    canonical_json,
    digest_of,
    sha256_hex,
)

# Domain interface aliases (SPEC-R5-STORE names).
Snapshot = StateStore.snapshot
Commit = StateStore.commit
Checkpoint = checkpoint
Cutover = cutover

__all__ = [
    "StateStore",
    "StateStoreError",
    "Snapshot",
    "Commit",
    "Checkpoint",
    "Cutover",
    "Rebuild",
    "checkpoint",
    "export_checkpoint",
    "resume_pending_export",
    "cutover",
    "rebuild",
    "build_projections",
    "compute_business",
    "snapshot_status",
    "snapshot_barrier",
    "assess_copy",
    "mark_synced",
    "latest_checkpoint_row",
    "DeterministicAuthorizer",
    "ExclusiveBindingDouble",
    "registry_authorizer",
    "rebind_session",
    "extract_links",
    "parse_front_matter",
    "managed_field_diff",
    "customization_zones",
    "customization_diff",
    "EXCLUDED_KINDS",
    "CUTOVER_STEPS",
    "SCHEMA_VERSION",
    "CHECKPOINT_SCHEMA",
    "PROJECT_DECLARATION_SCHEMA",
    "canonical_json",
    "digest_of",
    "sha256_hex",
    "errors",
    "BUSY",
    "CONFLICT",
    "CONFLICT_OWNER_DECISION",
    "CONSUMER_GAP",
    "CORRUPT_CHECKPOINT",
    "CURSOR_WATERMARK_MISMATCH",
    "DENIED",
    "EXPIRED",
    "IDEMPOTENCY_CONFLICT",
    "INPUT_GAP",
    "INVALID_REQUEST",
    "MANAGED_FIELD_MODIFIED",
    "MISSING",
    "NO_SUCH_ENTITY",
    "PARTIAL",
    "PATH_NOT_APPROVED",
    "PROJECT_MISMATCH",
    "QUARANTINE",
    "READ_ONLY",
    "RECOVERY_POINT_PENDING",
    "SEALED",
    "STALE",
    "STALE_BODY",
    "STALE_EXPORT",
    "STALE_GENERATION",
    "STALE_SEQ",
    "TARGET_NOT_EMPTY",
    "UNCERTAIN",
    "UNKNOWN",
    "UNKNOWN_SCHEMA",
]

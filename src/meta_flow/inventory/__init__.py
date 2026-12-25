"""R5/SP-07 Inventory: multi-machine source and compatibility inventory."""

from .collect import Inspect, inspect
from .compare import Compare, compare, match_reports
from .managed import (
    MANAGED_SHA_FIELD,
    EntryDigest,
    entry_analysis_text,
    entry_compare_digest,
)
from .models import (
    CONCLUSION_LABELS,
    CONCLUSIONS,
    CONFLICT,
    DIRECT_UPGRADE,
    MIGRATION_REQUIRED,
    SATISFIED,
    SCHEMA_VERSION,
    SPEC_VERSION,
    UNKNOWN,
    CompareReport,
    DirectoryConclusion,
    InventoryReport,
)
from .report import (
    export_sanitized,
    render_compare_markdown,
    render_inventory_markdown,
    write_compare_evidence,
    write_evidence,
    write_inventory_evidence,
)
from .session import (
    resolve_session_id,
    select_session_anchor,
    session_anchor_hash,
    session_anchor_path,
)
from .template_digest import (
    compute_candidate_template_manifest,
    compute_template_digest,
    managed_template_files,
    read_template_versions,
    resolve_template_home,
)

__all__ = [
    "Inspect",
    "inspect",
    "Compare",
    "compare",
    "match_reports",
    "SCHEMA_VERSION",
    "SPEC_VERSION",
    "CONCLUSIONS",
    "CONCLUSION_LABELS",
    "CONFLICT",
    "UNKNOWN",
    "DIRECT_UPGRADE",
    "MIGRATION_REQUIRED",
    "SATISFIED",
    "InventoryReport",
    "CompareReport",
    "DirectoryConclusion",
    "export_sanitized",
    "render_inventory_markdown",
    "render_compare_markdown",
    "write_evidence",
    "write_inventory_evidence",
    "write_compare_evidence",
    "EntryDigest",
    "MANAGED_SHA_FIELD",
    "entry_compare_digest",
    "entry_analysis_text",
    "resolve_session_id",
    "select_session_anchor",
    "session_anchor_path",
    "session_anchor_hash",
    "resolve_template_home",
    "read_template_versions",
    "managed_template_files",
    "compute_template_digest",
    "compute_candidate_template_manifest",
]

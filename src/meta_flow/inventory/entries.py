"""Entries (four roles x two hosts) and skill-source inventory (CHG-0041).

Load order is recorded from parent directories to the role directory.  Skill
source precedence (lowest to highest) is::

    distribution < global < project_managed < project < parent

A parent-level skill with the same name as a project-level skill therefore
shadows it (``parent_shadowing``); the winning source is always recorded with
its digest and version so the shadowing can be reviewed or rejected.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import yaml

from .. import identity
from ..host_adapter.artifacts import INSTALL_SKILLS, lstat_no_symlinks
from .fsutil import (
    extract_header_version,
    extract_rule_version,
    is_within,
    read_json,
    read_text,
    sha256_file,
)
from .managed import entry_compare_digest
from .models import (
    MISMATCHED,
    MISSING,
    OBSERVED,
    STALE_COPY,
    STATIC,
    UNPROVEN,
    EntryObservation,
    EntryReference,
    Finding,
    SkillObservation,
)

ROLE_PATTERN = re.compile(r"\b(manager|designer|worker|maintainer)\b", re.IGNORECASE)
SKILL_REF_PATTERN = re.compile(r"skill:([A-Za-z0-9_][A-Za-z0-9_.-]*)")
AT_IMPORT_PATTERN = re.compile(r"(?<![\w`])@([^\s)\]\"'<>]+)")
MD_LINK_PATTERN = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
LEGACY_ENTRY_MARKER_PATTERN = re.compile(
    r"<!--\s*meta-flow:(manager|designer|worker|maintainer):(?:start|end)\s*-->"
)

ENTRY_SPEC: dict[str, list[tuple[str, str, bool]]] = {
    "claude-code": [
        ("instructions", "CLAUDE.md", True),
        ("agent", ".claude/agents/{role}.md", True),
        ("settings", ".claude/settings.json", True),
    ],
    "codex": [
        ("instructions", "AGENTS.md", True),
        ("hooks", ".codex/hooks.json", True),
        ("config", ".codex/config.toml", False),
        ("override", "AGENTS.override.md", False),
    ],
}

SKILL_PRECEDENCE = {
    "distribution": 0,
    "global": 1,
    "project_managed": 2,
    "project": 3,
    "parent": 4,
}


def _authorized(path: Path, allowed: list[Path]) -> bool:
    return any(is_within(path, root) for root in allowed)


def _rel(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError, RuntimeError):
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            return path.name


def _read(path: Path, allowed: list[Path]) -> str | None:
    if not _authorized(path, allowed):
        return None
    return read_text(path)


def _exists(path: Path, allowed: list[Path]) -> bool:
    return _authorized(path, allowed) and (path.exists() or path.is_symlink())


def hosts_from_evidence(
    role_dir: Path, role: str, allowed: list[Path], *registrations: object
) -> list[str]:
    """Keep registered hosts even after total entry loss, and retain partial peers."""
    # Older Codex distributions also shipped .claude/skills. It is not an entry.
    return [
        host
        for host, specs in ENTRY_SPEC.items()
        if any(value in (host, "both") for value in registrations)
        or any(_exists(role_dir / template.format(role=role), allowed) for _, template, _ in specs)
    ]


def _registration(role_dir: Path, rel: str, allowed: list[Path]) -> dict[str, Any]:
    """Read only local, authorized records. Never infer a host from YAML fragments."""
    if not _authorized(role_dir, allowed) or role_dir.is_symlink():
        return {}
    path, st, _, error = lstat_no_symlinks(role_dir, Path(rel).parts)
    if error or st is None or not _authorized(path, allowed) or not path.is_file():
        return {}
    try:
        data = read_json(path) if path.suffix == ".json" else yaml.safe_load(path.read_bytes())
    except (OSError, ValueError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


def _project_id_text(value: object) -> str:
    """Compare decoded YAML scalars without treating zero or false as absent."""
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (int, float)):
        return str(value)
    return str(value or "")


def _project_ids_differ(left: object, right: object) -> bool:
    # Keep strict registration checks for IDs that project_mismatch skips.
    a, b = _project_id_text(left).strip(), _project_id_text(right).strip()
    if a in ("", identity.PENDING) or b in ("", identity.PENDING):
        return left != right
    return identity.project_mismatch({"project_id": a}, {"project_id": b}) is not None


def workspace_project_conflict(role_dir: Path, allowed: list[Path], project_id: object) -> bool:
    """Only a known project at this authorized root can contradict a registration."""
    if not _project_id_text(project_id).strip():
        return False
    workspace = _registration(role_dir, ".meta-flow/workspace.yaml", allowed)
    known = workspace.get("project_id")
    if _project_id_text(known).strip() in ("", identity.PENDING):
        return False
    return _project_ids_differ(known, project_id)


def legacy_claude_digests(manifest: dict[str, Any], role: str) -> dict[str, str]:
    """Recognize the hostless 1.3.8 registration independently of surviving files."""
    claude = manifest.get("claude")
    settings = manifest.get("settings")
    files = manifest.get("files")
    if not (
        str(manifest.get("schema")) == "1"
        and manifest.get("tool_version") == "1.3.8"
        and not manifest.get("host")
        and manifest.get("role") == role
        and manifest.get("project_id")
        and manifest.get("project_kind")
        and isinstance(claude, dict)
        and claude.get("path") == "CLAUDE.md"
        and claude.get("managed_role") == role
        and isinstance(settings, dict)
        and settings.get("path") == ".claude/settings.json"
        and settings.get("agent") == role
        and isinstance(files, list)
    ):
        return {}
    digests = {}
    for rel in ("CLAUDE.md", f".claude/agents/{role}.md"):
        values = [
            item.get("digest") for item in files
            if isinstance(item, dict) and item.get("path") == rel
        ]
        if len(values) != 1 or not isinstance(values[0], str) or not values[0]:
            return {}
        digests[rel] = values[0]
    return digests


def _expected_hosts(role_dir: Path, role: str, allowed: list[Path]) -> list[str]:
    """Combine installation evidence with the actual host-specific entries."""
    if not ROLE_PATTERN.fullmatch(role):
        return []

    def local_registration(rel: str) -> dict[str, Any]:
        # Only matching records can set the project or suppress state fallback.
        data = _registration(role_dir, rel, allowed)
        if data.get("role") != role:
            return {}
        if workspace_project_conflict(role_dir, allowed, data.get("project_id")):
            return {}
        return data

    manifest = local_registration(".meta-flow/install.yaml")
    # Local state may still name the original host after adding a second one.
    state = {}
    host = manifest.get("host")
    if host is None or (isinstance(host, str) and not host.strip()):
        state = local_registration(".meta-flow/install-state.yaml")
    anchor = local_registration(f".meta-flow/anchors/{role}.json")
    # A surviving role anchor can disprove the local state's project even
    # when the manifest is gone. A directory name cannot establish identity.
    project_id = manifest.get("project_id")
    if not _project_id_text(project_id):
        project_id = anchor.get("project_id")

    def registered_host(data: dict[str, Any]) -> str | None:
        if _project_id_text(project_id) and _project_ids_differ(project_id, data.get("project_id")):
            return None
        if legacy_claude_digests(data, role):
            return "claude-code"
        return data.get("host")

    return hosts_from_evidence(
        role_dir, role, allowed, registered_host(manifest), registered_host(state),
        registered_host(anchor),
    )


def _registration_only(
    hosts: list[str], role_dir: Path, role: str, allowed: list[Path]
) -> bool:
    if len(hosts) != 1 or hosts_from_evidence(role_dir, role, allowed):
        return False
    directory = role_dir / (".claude" if hosts[0] == "claude-code" else ".codex")
    return directory.is_symlink() or not _authorized(directory, allowed) or not directory.is_dir()


def detect_hosts(role_dir: Path, role: str, allowed: list[Path]) -> list[str]:
    """An empty single-host registration is diagnostic evidence only."""
    hosts = _expected_hosts(role_dir, role, allowed)
    if _registration_only(hosts, role_dir, role, allowed):
        return []
    return hosts


def infer_role(text: str | None) -> str | None:
    if not text:
        return None
    head = text[:2000]
    match = ROLE_PATTERN.search(head)
    return match.group(1).lower() if match else None


def extract_default_agent(payload: Any) -> str | None:
    """Find the Claude Code default agent binding in settings.json."""
    if not isinstance(payload, dict):
        return None
    for key in ("defaultAgent", "default_agent", "defaultAgentName", "agent"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    for nested_key in ("agents", "claude", "settings"):
        nested = payload.get(nested_key)
        if isinstance(nested, dict):
            found = extract_default_agent(nested)
            if found:
                return found
    return None


def _looks_like_path(ref: str) -> bool:
    if not ref:
        return False
    if "/" in ref or "\\" in ref:
        return True
    if ref.startswith("."):
        return True
    return ref.lower().endswith((".md", ".json", ".yaml", ".yml", ".toml", ".py", ".txt", ".diff"))


def _make_file_reference(
    raw_ref: str,
    base_dir: Path,
    root: Path,
    allowed: list[Path],
) -> EntryReference:
    ref = raw_ref.strip().strip("`")
    ref = ref.split("#", 1)[0].strip()
    ref = ref.strip("<>")
    if not ref:
        return EntryReference(ref=raw_ref)
    if ref.startswith("/"):
        candidate = Path(ref)
    else:
        candidate = Path(os.path.normpath(str(base_dir / ref)))
    exists = candidate.exists()
    resolved = _rel(candidate, root) if is_within(candidate, root) else ""
    if not exists:
        return EntryReference(ref=ref, resolved=resolved, exists=False, broken=True, kind="file")
    if not _authorized(candidate, allowed):
        return EntryReference(
            ref=ref,
            resolved="",
            exists=None,
            broken=False,
            kind="file",
            note="outside authorized scope",
        )
    return EntryReference(ref=ref, resolved=resolved, exists=True, broken=False, kind="file")


def extract_references(
    text: str | None,
    base_dir: Path,
    root: Path,
    allowed: list[Path],
) -> list[EntryReference]:
    """Extract file references (markdown links, @imports) and skill refs."""
    if not text:
        return []
    refs: list[EntryReference] = []
    seen: set[tuple[str, str]] = set()

    def add_file(raw: str) -> None:
        cleaned = raw.strip()
        if not cleaned or cleaned.startswith("#"):
            return
        if re.match(r"(?i)^(https?|mailto|data):", cleaned):
            return
        title_split = cleaned.split()
        if title_split:
            cleaned = title_split[0]
        if not cleaned:
            return
        if (cleaned, "file") in seen:
            return
        seen.add((cleaned, "file"))
        refs.append(_make_file_reference(cleaned, base_dir, root, allowed))

    for match in MD_LINK_PATTERN.finditer(text):
        add_file(match.group(1))
    for match in AT_IMPORT_PATTERN.finditer(text):
        token = match.group(1).rstrip(".,;:")
        if not _looks_like_path(token):
            continue
        add_file(token)
    for match in SKILL_REF_PATTERN.finditer(text):
        name = match.group(1)
        if (name, "skill") in seen:
            continue
        seen.add((name, "skill"))
        refs.append(EntryReference(ref=name, kind="skill", exists=None, broken=False))
    return refs


def _entry_findings(
    findings: list[Finding],
    entry: EntryObservation,
    code: str,
    detail: str,
    *,
    severity: str = "error",
) -> None:
    entry.findings.append(code)
    findings.append(
        Finding(
            code=code,
            detail=detail,
            severity=severity,
            path=entry.path,
            host=entry.host,
            role=entry.role,
        )
    )


def _parent_entries(
    role: str,
    role_dir: Path,
    workspace_root: Path,
    root: Path,
    allowed: list[Path],
    hosts: list[str],
) -> list[dict[str, Any]]:
    """Collect instruction entries from ancestor directories (outermost first)."""
    records: list[dict[str, Any]] = []
    ancestors: list[Path] = []
    current = role_dir.parent
    while True:
        ancestors.append(current)
        if current == workspace_root or current == current.parent:
            break
        current = current.parent
    ancestors = list(reversed(ancestors))
    for parent in ancestors:
        if parent == role_dir:
            continue
        candidates: list[tuple[str, str, Path]] = []
        if "claude-code" in hosts:
            candidates.append(("claude-code", "instructions", parent / "CLAUDE.md"))
            candidates.append(
                (
                    "claude-code",
                    "agent",
                    parent / ".claude" / "agents" / f"{role}.md",
                )
            )
        if "codex" in hosts:
            candidates.append(("codex", "instructions", parent / "AGENTS.md"))
            candidates.append(("codex", "override", parent / "AGENTS.override.md"))
        for host, kind, path in candidates:
            if not _exists(path, allowed):
                continue
            text = _read(path, allowed)
            records.append(
                {
                    "path": _rel(path, root),
                    "host": host,
                    "kind": kind,
                    "role_inferred": infer_role(text),
                    "digest": sha256_file(path) if path.is_file() else None,
                    "scope": "parent",
                }
            )
    return records


def scan_entries(
    role: str,
    role_dir: Path,
    workspace_root: Path,
    root: Path,
    allowed: list[Path],
    manifest_files: dict[str, dict[str, Any]] | None = None,
    hosts_filter: str = "auto",
    *,
    legacy_identity: bool = False,
    legacy_role: str | None = None,
) -> tuple[list[EntryObservation], list[Finding], list[dict[str, Any]], list[str]]:
    """Scan host entries for one role directory."""
    manifest_files = manifest_files or {}
    findings: list[Finding] = []
    entries: list[EntryObservation] = []
    hosts = _expected_hosts(role_dir, role, allowed)
    registration_only = _registration_only(hosts, role_dir, role, allowed)
    if hosts_filter not in ("auto", "any", None):
        hosts = [h for h in hosts if h == hosts_filter]

    parent_records = _parent_entries(role, role_dir, workspace_root, root, allowed, hosts)
    load_order = [record["path"] for record in parent_records]

    for host in hosts:
        for kind, template, required in ENTRY_SPEC[host]:
            rel = template.format(role=role)
            path = role_dir / rel
            file_key = _rel(path, root)
            present = _exists(path, allowed) and path.is_file()
            entry = EntryObservation(
                role=role,
                host=host,
                kind=kind,
                path=file_key,
                present=present,
            )
            if not present:
                entry.confidence = MISSING
                if required:
                    if not registration_only:
                        entries.append(entry)
                    _entry_findings(
                        findings,
                        entry,
                        "entry_missing",
                        f"{host} {kind} entry missing in role directory",
                    )
                continue

            data = path.read_bytes() if _authorized(path, allowed) else b""
            entry.bytes = len(data)
            entry.digest = sha256_file(path)
            entry.static = True
            entry.confidence = STATIC
            entry.loaded_from = file_key
            entry.loaded_digest = entry.digest
            text: str | None = None
            if kind in ("instructions", "agent", "override"):
                text = _read(path, allowed)
                digest_info = entry_compare_digest(text or "")
                entry.managed_digest = digest_info.digest
                entry.managed_region_kind = digest_info.kind
                entry.managed_problem = digest_info.problem
                entry.user_section_present = digest_info.user_section_present
                if digest_info.problem:
                    entry.confidence = UNPROVEN
                    _entry_findings(
                        findings,
                        entry,
                        "entry_managed_markers_malformed",
                        (
                            f"{host} {kind} managed/user markers malformed: "
                            f"{digest_info.problem}"
                        ),
                    )
                analysis_text = text or ""
                if digest_info.kind in ("sectioned", "render_block"):
                    analysis_text = digest_info.analysis_text or analysis_text
                has_canonical = (
                    digest_info.kind in ("sectioned", "render_block")
                    or "mf:managed:start" in (text or "")
                )
                legacy_format = not has_canonical and (
                    legacy_identity
                    or bool(LEGACY_ENTRY_MARKER_PATTERN.search(text or ""))
                )
                entry.legacy_format = legacy_format
                entry.role_rule_version = extract_rule_version(analysis_text)
                entry.role_inferred = infer_role(analysis_text)
                entry.references = extract_references(analysis_text, path.parent, root, allowed)
            elif kind == "settings":
                text = _read(path, allowed)
                payload = read_json(path) if _authorized(path, allowed) else None
                if payload is None:
                    entry.confidence = UNPROVEN
                    _entry_findings(
                        findings,
                        entry,
                        "entry_unreadable",
                        f"{host} settings is not valid JSON",
                    )
                else:
                    entry.default_agent = extract_default_agent(payload)
                    if entry.default_agent and entry.default_agent != role:
                        entry.confidence = MISMATCHED
                        _entry_findings(
                            findings,
                            entry,
                            "entry_wrong_role",
                            f"settings default agent is {entry.default_agent!r}, expected {role!r}",
                        )
                    else:
                        entry.confidence = OBSERVED
            elif kind in ("hooks", "config"):
                text = _read(path, allowed)
                if kind == "hooks":
                    payload = read_json(path) if _authorized(path, allowed) else None
                    if payload is None:
                        entry.confidence = UNPROVEN
                        _entry_findings(
                            findings,
                            entry,
                            "entry_unreadable",
                            f"{host} hooks is not valid JSON",
                        )
                    else:
                        entry.confidence = OBSERVED
                else:
                    entry.confidence = STATIC

            # Role content checks for rule-bearing entries.
            if kind in ("instructions", "agent", "override"):
                if entry.legacy_format:
                    if entry.role_inferred is None and legacy_role == role:
                        entry.role_inferred = legacy_role
                    if entry.role_inferred is None:
                        entry.confidence = UNPROVEN
                        _entry_findings(
                            findings,
                            entry,
                            "entry_role_unproven",
                            f"{host} {kind} does not declare its role",
                        )
                    elif entry.role_inferred != role:
                        entry.confidence = MISMATCHED
                        _entry_findings(
                            findings,
                            entry,
                            "entry_wrong_role",
                            f"{host} {kind} declares role {entry.role_inferred!r}, "
                            f"expected {role!r}",
                        )
                    if entry.role_rule_version is None:
                        entry.legacy_pending_upgrade = True
                        if entry.confidence != MISMATCHED:
                            entry.confidence = UNPROVEN
                        _entry_findings(
                            findings,
                            entry,
                            "legacy_entry_pending_upgrade",
                            (
                                f"{host} {kind} uses the legacy 1.3.8 rule format; "
                                "rules pending upgrade"
                            ),
                            severity="warning",
                        )
                    else:
                        entry.loaded_version = entry.role_rule_version
                        if entry.confidence != MISMATCHED:
                            entry.confidence = STATIC
                else:
                    if entry.role_inferred is None:
                        entry.confidence = UNPROVEN
                        _entry_findings(
                            findings,
                            entry,
                            "entry_role_unproven",
                            f"{host} {kind} does not declare its role",
                        )
                    elif entry.role_inferred != role:
                        entry.confidence = MISMATCHED
                        _entry_findings(
                            findings,
                            entry,
                            "entry_wrong_role",
                            f"{host} {kind} declares role {entry.role_inferred!r}, "
                            f"expected {role!r}",
                        )
                    if entry.role_rule_version is None:
                        entry.confidence = UNPROVEN
                        _entry_findings(
                            findings,
                            entry,
                            "entry_rule_version_missing",
                            f"{host} {kind} has no rule-version header",
                        )
                    else:
                        entry.loaded_version = entry.role_rule_version
                        if entry.confidence != MISMATCHED:
                            entry.confidence = STATIC

            # Symlink / old-copy detection.
            if path.is_symlink():
                target = Path(os.path.realpath(str(path)))
                target_rel = _rel(target, root)
                if not is_within(target, role_dir) or not is_within(target, root):
                    entry.loaded_from = target_rel
                    entry.old_copy = True
                    entry.confidence = STALE_COPY
                    _entry_findings(
                        findings,
                        entry,
                        "entry_old_copy",
                        f"{host} {kind} symlink resolves outside the role directory to {target_rel}",
                    )
            for suffix in (".new", ".bak", ".old"):
                stale = path.with_name(path.name + suffix)
                if _exists(stale, allowed):
                    findings.append(
                        Finding(
                            code="stale_copy_present",
                            detail=f"old copy {_rel(stale, root)} exists beside {file_key}",
                            severity="warning",
                            path=_rel(stale, root),
                            host=host,
                            role=role,
                        )
                    )

            # Cross-check against the installed distribution manifest.
            manifest_item = manifest_files.get(file_key)
            if isinstance(manifest_item, dict):
                expected_digest = manifest_item.get("sha256")
                if expected_digest and entry.digest and expected_digest != entry.digest:
                    entry.old_copy = True
                    entry.confidence = STALE_COPY
                    _entry_findings(
                        findings,
                        entry,
                        "entry_manifest_mismatch",
                        f"{host} {kind} digest differs from installed distribution manifest",
                    )
                elif (
                    expected_digest == entry.digest
                    and entry.confidence == STATIC
                    and not entry.findings
                ):
                    entry.confidence = OBSERVED
            elif file_key in manifest_files:
                expected_digest = manifest_files[file_key]
                if isinstance(expected_digest, str) and entry.digest:
                    if expected_digest != entry.digest:
                        entry.old_copy = True
                        entry.confidence = STALE_COPY
                        _entry_findings(
                            findings,
                            entry,
                            "entry_manifest_mismatch",
                            f"{host} {kind} digest differs from installed distribution manifest",
                        )

            # Parent role file shadowing: a parent-level same-role agent file
            # is loaded with higher precedence and shadows the project copy.
            for record in parent_records:
                if record["host"] != host:
                    continue
                if record["kind"] == "agent" and record["path"] != file_key:
                    if record["digest"] and entry.digest and record["digest"] != entry.digest:
                        entry.loaded_from = record["path"]
                        entry.loaded_digest = record["digest"]
                        entry.loaded_version = entry.role_rule_version
                        entry.old_copy = True
                        entry.confidence = STALE_COPY
                        _entry_findings(
                            findings,
                            entry,
                            "parent_entry_shadowing",
                            f"parent entry {record['path']} shadows {file_key} with different content",
                        )
                elif record["kind"] == "override":
                    entry.loaded_from = record["path"]
                    entry.loaded_digest = record["digest"]
                    if record["digest"] and entry.digest and record["digest"] != entry.digest:
                        entry.old_copy = True
                        entry.confidence = STALE_COPY
                    _entry_findings(
                        findings,
                        entry,
                        "parent_entry_shadowing",
                        f"parent override {record['path']} shadows {file_key}",
                    )

            entries.append(entry)
            load_order.append(file_key)

    # Manifest expected entries that are absent from an installed host.
    known_paths = {entry.path for entry in entries}
    for rel_key in manifest_files:
        if rel_key in known_paths:
            continue
        if rel_key.endswith(("CLAUDE.md", "AGENTS.md", "settings.json", "hooks.json")):
            # Only report when it belongs to this role directory.
            prefix = "" if role_dir == workspace_root else _rel(role_dir, root).rstrip("/") + "/"
            if prefix and rel_key.startswith(prefix):
                findings.append(
                    Finding(
                        code="entry_manifest_missing",
                        detail=f"manifest entry {rel_key} not present on disk",
                        severity="warning",
                        path=rel_key,
                        role=role,
                    )
                )

    return entries, findings, parent_records, load_order


# ---------------------------------------------------------------------------
# Skills
# ---------------------------------------------------------------------------


def _skill_roots(
    host: str,
    role_dir: Path,
    workspace_root: Path,
    root: Path,
    global_templates_dir: Path,
    *,
    template_home: Path | None = None,
    template_layout: str = "legacy_mirror",
) -> list[tuple[str, Path, str]]:
    if template_layout == "global_store" and template_home is not None:
        global_root = (template_home / "templates" / "skills", "flat")
    else:
        global_root = (global_templates_dir / "skills", "dirs")
    roots: list[tuple[str, Path, str]] = [
        ("distribution", root / "dist" / "skills", "dirs"),
        ("global", global_root[0], global_root[1]),
        ("project_managed", role_dir / ".meta-flow" / "skills", "dirs"),
    ]
    if host == "claude-code":
        roots.append(("project", role_dir / ".claude" / "skills", "dirs"))
        if role_dir != workspace_root:
            roots.append(("parent", workspace_root / ".claude" / "skills", "dirs"))
    else:
        roots.append(("project", role_dir / ".agents" / "skills", "dirs"))
        roots.append(("project", role_dir / ".codex" / "skills", "dirs"))
        if role_dir != workspace_root:
            roots.append(("parent", workspace_root / ".agents" / "skills", "dirs"))
            roots.append(("parent", workspace_root / ".codex" / "skills", "dirs"))
    return roots


def _observe_skill_file(
    role: str,
    name: str,
    skill_file: Path,
    scope: str,
    host: str,
    root: Path,
    allowed: list[Path],
    manifest_files: dict[str, Any],
    findings: list[Finding],
    base_dir: Path,
) -> SkillObservation:
    text = _read(skill_file, allowed) or ""
    digest = sha256_file(skill_file)
    version = extract_header_version(text)
    file_key = _rel(skill_file, root)
    confidence = STATIC
    manifest_item = manifest_files.get(file_key)
    expected = None
    if isinstance(manifest_item, dict):
        expected = manifest_item.get("sha256")
    elif isinstance(manifest_item, str):
        expected = manifest_item
    if expected and digest == expected:
        confidence = OBSERVED
    elif expected and digest != expected:
        confidence = STALE_COPY
    refs: list[EntryReference] = []
    for ref in extract_references(text, base_dir, root, allowed):
        if ref.kind == "file":
            refs.append(ref)
    broken = [r for r in refs if r.broken]
    for ref in broken:
        findings.append(
            Finding(
                code="broken_reference",
                detail=f"skill {name} references missing {ref.ref}",
                severity="error",
                path=file_key,
                host=host,
                role=role,
            )
        )
    return SkillObservation(
        name=name,
        scope=scope,
        host=host,
        path=file_key,
        present=True,
        digest=digest,
        version=version,
        broken_references=refs,
        confidence=confidence,
    )


def _legacy_codex_skills(role: str, role_dir: Path, allowed: list[Path]) -> bool:
    """A split upgrade can advance the shared manifest before AGENTS.md."""
    manifest = _registration(role_dir, ".meta-flow/install.yaml", allowed)
    if (
        manifest.get("role") != role
        or manifest.get("host") not in ("codex", "both")
        or workspace_project_conflict(role_dir, allowed, manifest.get("project_id"))
    ):
        return False
    entry = _read(role_dir / "AGENTS.md", allowed)
    version = extract_rule_version(entry) if entry else manifest.get("version")
    return version in ("1.3.7", "1.3.8", "1.5.0", "1.5.1")


def _scan_skill_candidates(
    role: str,
    role_dir: Path,
    workspace_root: Path,
    root: Path,
    allowed: list[Path],
    host: str,
    global_templates_dir: Path,
    manifest_files: dict[str, Any],
    findings: list[Finding],
    *,
    template_home: Path | None = None,
    template_layout: str = "legacy_mirror",
) -> list[SkillObservation]:
    observations: list[SkillObservation] = []
    roots = _skill_roots(
        host,
        role_dir,
        workspace_root,
        root,
        global_templates_dir,
        template_home=template_home,
        template_layout=template_layout,
    )
    if host == "codex" and _legacy_codex_skills(role, role_dir, allowed):
        roots.append(("project", role_dir / ".claude" / "skills", "legacy_shared"))
    for scope, base, mode in roots:
        if not _exists(base, allowed) or not base.is_dir():
            continue
        if mode == "flat":
            try:
                files = sorted(
                    child
                    for child in base.iterdir()
                    if child.is_file()
                    and child.suffix.lower() == ".md"
                    and child.name.upper() != "INDEX.MD"
                )
            except OSError:
                continue
            for skill_file in files:
                observations.append(
                    _observe_skill_file(
                        role,
                        skill_file.stem,
                        skill_file,
                        scope,
                        host,
                        root,
                        allowed,
                        manifest_files,
                        findings,
                        base,
                    )
                )
            continue
        if mode == "legacy_shared":
            # Only the four historically distributed names were shared.
            # A native copy wins even when its peer has a different digest.
            native = {
                item.name for item in observations if item.scope == "project" and item.present
            }
            children = [
                base / name for name, *_ in INSTALL_SKILLS
                if name not in native and _exists(base / name, allowed)
            ]
        else:
            try:
                children = sorted(child for child in base.iterdir() if child.is_dir())
            except OSError:
                continue
        for child in children:
            name = child.name
            skill_file = child / "SKILL.md"
            if not _exists(skill_file, allowed) or not skill_file.is_file():
                observations.append(
                    SkillObservation(
                        name=name,
                        scope=scope,
                        host=host,
                        path=_rel(child, root),
                        present=False,
                        confidence=MISSING,
                    )
                )
                findings.append(
                    Finding(
                        code="skill_missing_manifest",
                        detail=f"skill directory {_rel(child, root)} has no SKILL.md",
                        severity="warning",
                        path=_rel(child, root),
                        host=host,
                        role=role,
                    )
                )
                continue
            observations.append(
                _observe_skill_file(
                    role,
                    name,
                    skill_file,
                    scope,
                    host,
                    root,
                    allowed,
                    manifest_files,
                    findings,
                    child,
                )
            )
    return observations


def scan_skills(
    role: str,
    role_dir: Path,
    workspace_root: Path,
    root: Path,
    allowed: list[Path],
    hosts: list[str],
    global_templates_dir: Path,
    manifest_files: dict[str, Any] | None = None,
    *,
    template_home: Path | None = None,
    template_layout: str = "legacy_mirror",
) -> tuple[list[SkillObservation], list[Finding]]:
    """Scan skills per host and resolve effective sources and overrides."""
    manifest_files = manifest_files or {}
    findings: list[Finding] = []
    all_obs: list[SkillObservation] = []
    for host in hosts:
        candidates = _scan_skill_candidates(
            role,
            role_dir,
            workspace_root,
            root,
            allowed,
            host,
            global_templates_dir,
            manifest_files,
            findings,
            template_home=template_home,
            template_layout=template_layout,
        )
        present = [c for c in candidates if c.present]
        by_name: dict[str, list[SkillObservation]] = {}
        for candidate in present:
            by_name.setdefault(candidate.name, []).append(candidate)
        for _name, group in sorted(by_name.items()):
            ordered = sorted(
                group,
                key=lambda item: (SKILL_PRECEDENCE.get(item.scope, -1), item.path),
            )
            winner = ordered[-1]
            winner.effective = True
            losers = ordered[:-1]
            winner.shadowed = [item.path for item in losers]
            for loser in losers:
                loser.overridden_by = winner.path
            if winner.scope == "parent" and losers:
                differing = any(
                    item.digest and winner.digest and item.digest != winner.digest
                    for item in losers
                )
                if differing:
                    winner.parent_shadowing = True
                    findings.append(
                        Finding(
                            code="parent_skill_shadowing",
                            detail=(
                                f"parent skill {winner.path} shadows {', '.join(winner.shadowed)}"
                            ),
                            severity="error",
                            path=winner.path,
                            host=host,
                            role=role,
                        )
                    )
        all_obs.extend(candidates)
    return all_obs, findings


def resolve_skill_references(
    entries: list[EntryObservation],
    skills: list[SkillObservation],
    findings: list[Finding],
) -> None:
    """Resolve ``skill:<name>`` references against effective skills per host."""
    effective_by_host: dict[str | None, dict[str, SkillObservation]] = {}
    for skill in skills:
        if skill.effective and skill.present:
            effective_by_host.setdefault(skill.host, {})[skill.name] = skill
    for entry in entries:
        for ref in entry.references:
            if ref.kind != "skill":
                continue
            effective = effective_by_host.get(entry.host, {})
            target = effective.get(ref.ref)
            if target is None:
                ref.exists = False
                ref.broken = True
                if "broken_skill_reference" not in entry.findings:
                    entry.findings.append("broken_skill_reference")
                findings.append(
                    Finding(
                        code="broken_skill_reference",
                        detail=(f"{entry.host} {entry.kind} references missing skill {ref.ref}"),
                        severity="error",
                        path=entry.path,
                        host=entry.host,
                        role=entry.role,
                    )
                )
            else:
                ref.exists = True
                ref.broken = False
                ref.resolved = target.path

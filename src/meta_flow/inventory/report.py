"""Evidence export and human-readable reports for Inventory."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .models import CompareReport, InventoryReport, as_plain
from .sanitize import Sanitizer


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return value
    if hasattr(value, "to_dict"):
        return value.to_dict()
    return as_plain(value)


def export_sanitized(
    value: Any,
    *,
    roots: list[str] | None = None,
    alias: str | None = None,
) -> Any:
    """Return a plain JSON-compatible, sanitised copy of a report/compare."""
    plain = _plain(value)
    if not isinstance(plain, dict):
        return plain
    raw_roots = list(roots or [])
    if not raw_roots:
        transient = getattr(value, "_raw_roots", None)
        if transient:
            raw_roots = list(transient)
    machine_alias = alias or plain.get("machine_alias") or "machine"
    # Compare reports cover several machines; use a neutral alias for any
    # residual absolute path that slipped in from an imported payload.
    if not plain.get("machine_alias") and alias is None:
        machine_alias = "machine"
    sanitizer = Sanitizer(roots=raw_roots, alias=str(machine_alias))
    return sanitizer.value(plain)


def _format_value(value: Any, limit: int = 160) -> str:
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    elif value is None:
        text = "—"
    else:
        text = str(value)
    text = text.replace("|", "\\|").replace("\n", " ")
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def render_inventory_markdown(
    value: Any,
    *,
    roots: list[str] | None = None,
    alias: str | None = None,
) -> str:
    """Render an inventory report as a compact Markdown document."""
    data = export_sanitized(value, roots=roots, alias=alias)
    lines: list[str] = []
    lines.append("# Inventory report — SPEC-R5-SCAN")
    lines.append("")
    lines.append(f"- machine: `{data.get('machine_alias', '')}`")
    lines.append(f"- project_id: `{data.get('project_id', '')}`")
    lines.append(f"- project_type: `{data.get('project_type', '')}`")
    lines.append(f"- install_scope: `{data.get('install_scope', '')}`")
    lines.append(f"- generated_at: `{data.get('generated_at', '')}`")
    lines.append(
        f"- requested: scope=`{data.get('requested_scope', '')}`, "
        f"host=`{data.get('requested_host', '')}`"
    )
    lines.append(
        f"- read_only_verified: `{data.get('read_only_verified')}` "
        f"(digest `{str(data.get('directory_digest_before', ''))[:16]}` → "
        f"`{str(data.get('directory_digest_after', ''))[:16]}`)"
    )
    capabilities = data.get("capabilities") or {}
    lines.append(
        f"- capabilities: inventory_command=`{capabilities.get('inventory_command')}`, "
        f"source=`{capabilities.get('capability_source')}`"
    )
    command = data.get("command") or {}
    lines.append(
        f"- command: executable=`{command.get('executable')}`, "
        f"running_version=`{command.get('running_version')}`, "
        f"loaded_from=`{command.get('loaded_from')}`, "
        f"matches_package=`{command.get('matches_package')}`"
    )
    package = data.get("package") or {}
    lines.append(
        f"- package: `{package.get('name')}` `{package.get('version')}` "
        f"source_kind=`{package.get('source_kind')}` source=`{package.get('source')}`"
    )
    template = data.get("template") or {}
    lines.append(
        f"- global_template: version=`{template.get('version')}` "
        f"header=`{template.get('header')}` digest=`{str(template.get('digest') or '')[:16]}`"
    )
    lines.append("")
    lines.append("## Fields")
    lines.append("")
    lines.append("| field | confidence | value | source |")
    lines.append("|---|---|---|---|")
    for field in data.get("fields") or []:
        lines.append(
            "| {field} | {conf} | {value} | {source} |".format(
                field=_format_value(field.get("field"), 80),
                conf=field.get("confidence", ""),
                value=_format_value(field.get("value")),
                source=_format_value(field.get("source"), 80),
            )
        )
    lines.append("")
    lines.append("## Directories")
    lines.append("")
    lines.append("| role | path | hosts | anchor | snapshot | archive |")
    lines.append("|---|---|---|---|---|---|")
    for directory in data.get("directories") or []:
        anchor = directory.get("anchor") or {}
        boundary = directory.get("boundary") or {}
        snapshot = boundary.get("effective_snapshot") or {}
        archive = boundary.get("archive") or {}
        lines.append(
            "| {role} | {path} | {hosts} | {anchor} | {snapshot} | {archive} |".format(
                role=directory.get("role"),
                path=directory.get("relative_path"),
                hosts=", ".join(directory.get("hosts_installed") or []),
                anchor=anchor.get("status"),
                snapshot=(
                    f"{snapshot.get('version')} (fmt {snapshot.get('format_version')})"
                    if snapshot.get("present")
                    else "missing"
                ),
                archive=(
                    f"{archive.get('backend')} reachable={archive.get('reachable')}"
                    if archive.get("configured")
                    else "local mode"
                ),
            )
        )
    lines.append("")
    lines.append("## Entries (four roles × two hosts)")
    lines.append("")
    lines.append("| role | host | kind | path | present | rule_version | confidence | findings |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for directory in data.get("directories") or []:
        for entry in directory.get("entries") or []:
            lines.append(
                "| {role} | {host} | {kind} | {path} | {present} | {version} | {conf} | {findings} |".format(
                    role=entry.get("role"),
                    host=entry.get("host"),
                    kind=entry.get("kind"),
                    path=entry.get("path"),
                    present=entry.get("present"),
                    version=entry.get("role_rule_version") or "—",
                    conf=entry.get("confidence"),
                    findings=", ".join(entry.get("findings") or []) or "—",
                )
            )
    lines.append("")
    lines.append("## Effective skills")
    lines.append("")
    lines.append("| role | host | skill | scope | version | effective | shadowed | broken refs |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for directory in data.get("directories") or []:
        for skill in directory.get("skills") or []:
            if not skill.get("effective"):
                continue
            broken = [
                ref.get("ref")
                for ref in (skill.get("broken_references") or [])
                if isinstance(ref, dict) and ref.get("broken")
            ]
            lines.append(
                "| {role} | {host} | {name} | {scope} | {version} | {eff} | {shadow} | {broken} |".format(
                    role=directory.get("role"),
                    host=skill.get("host"),
                    name=skill.get("name"),
                    scope=skill.get("scope"),
                    version=skill.get("version") or "—",
                    eff=skill.get("effective"),
                    shadow=", ".join(skill.get("shadowed") or []) or "—",
                    broken=", ".join(str(b) for b in broken) or "—",
                )
            )
    lines.append("")
    lines.append("## CHG-0042 boundary")
    lines.append("")
    lines.append(
        "| role | text readable | snapshot | local area | archive | affected evidence | missing inputs | old logs |"
    )
    lines.append("|---|---|---|---|---|---|---|---|")
    for directory in data.get("directories") or []:
        boundary = directory.get("boundary") or {}
        tb = boundary.get("text_baseline") or {}
        snap = boundary.get("effective_snapshot") or {}
        local = boundary.get("local_process_area") or {}
        archive = boundary.get("archive") or {}
        inputs = boundary.get("missing_continuation_inputs") or []
        input_ids = ", ".join(
            str(item.get("input_id")) for item in inputs if isinstance(item, dict)
        )
        lines.append(
            "| {role} | {tb} ({n} files) | {snap} | accessible={acc} writable={wr} cap={cap} | {mode} reachable={reach} | {ev} | {inp} | {logs} |".format(
                role=directory.get("role"),
                tb=tb.get("readable"),
                n=tb.get("files", 0),
                snap=(
                    f"present {snap.get('version')} fmt {snap.get('format_version')}"
                    if snap.get("present")
                    else "missing"
                ),
                acc=local.get("accessible"),
                wr=local.get("writable"),
                cap=local.get("capacity_bytes"),
                mode=archive.get("mode"),
                reach=archive.get("reachable"),
                ev=", ".join(boundary.get("affected_evidence_ids") or []) or "—",
                inp=input_ids or "—",
                logs="missing" if boundary.get("missing_old_logs") else "present",
            )
        )
    lines.append("")
    lines.append("## Shared items")
    lines.append("")
    lines.append(
        "| item | kind | path | read_write | consumers | uninspected | modify_allowed | reason |"
    )
    lines.append("|---|---|---|---|---|---|---|---|")
    for item in data.get("shared_items") or []:
        consumers = ", ".join(
            f"{c.get('project_id')}({c.get('access')})"
            for c in (item.get("consumers") or [])
            if isinstance(c, dict)
        )
        lines.append(
            "| {item_id} | {kind} | {path} | {rw} | {consumers} | {uninspected} | {allowed} | {reason} |".format(
                item_id=item.get("item_id"),
                kind=item.get("kind"),
                path=item.get("path"),
                rw=item.get("read_write"),
                consumers=consumers or "—",
                uninspected=", ".join(item.get("uninspected_consumers") or []) or "—",
                allowed=item.get("modify_allowed"),
                reason=_format_value(item.get("reason"), 80),
            )
        )
    lines.append("")
    lines.append("## Findings")
    lines.append("")
    lines.append("| code | severity | role | host | path | detail |")
    lines.append("|---|---|---|---|---|---|")
    for finding in data.get("findings") or []:
        lines.append(
            "| {code} | {sev} | {role} | {host} | {path} | {detail} |".format(
                code=finding.get("code"),
                sev=finding.get("severity", ""),
                role=finding.get("role", ""),
                host=finding.get("host", ""),
                path=finding.get("path", ""),
                detail=_format_value(finding.get("detail"), 120),
            )
        )
    lines.append("")
    lines.append("## Sources (authorised, relative)")
    lines.append("")
    for source in data.get("sources") or []:
        lines.append(f"- `{source}`")
    lines.append("")
    return "\n".join(lines)


def render_compare_markdown(
    value: Any,
    *,
    roots: list[str] | None = None,
    alias: str | None = None,
) -> str:
    """Render a Compare report as a compact Markdown document."""
    data = export_sanitized(value, roots=roots, alias=alias)
    lines: list[str] = []
    lines.append("# Inventory compare — SPEC-R5-SCAN")
    lines.append("")
    lines.append(f"- generated_at: `{data.get('generated_at', '')}`")
    lines.append(f"- project_id: `{data.get('project_id', '')}`")
    lines.append(f"- candidate_version: `{data.get('candidate_version', '')}`")
    summary = data.get("summary") or {}
    lines.append(
        "- summary: " + ", ".join(f"{key}={summary.get(key, 0)}" for key in sorted(summary))
    )
    lines.append("")
    lines.append("## Per-directory conclusions")
    lines.append("")
    lines.append("| machine | directory | role | conclusion | basis | next_action | affected |")
    lines.append("|---|---|---|---|---|---|---|")
    for conclusion in data.get("conclusions") or []:
        basis = ", ".join(item.get("code", "") for item in (conclusion.get("basis") or []))
        action = conclusion.get("next_action") or {}
        lines.append(
            "| {machine} | {directory} | {role} | {label} (`{code}`) | {basis} | {action} | {affected} |".format(
                machine=conclusion.get("machine_alias"),
                directory=conclusion.get("directory"),
                role=conclusion.get("role"),
                label=conclusion.get("label"),
                code=conclusion.get("conclusion"),
                basis=_format_value(basis, 120),
                action=f"{action.get('code')}: {action.get('text')}",
                affected=_format_value(", ".join(conclusion.get("affected") or []), 120),
            )
        )
    lines.append("")
    for conclusion in data.get("conclusions") or []:
        action = conclusion.get("next_action") or {}
        lines.append(
            f"### {conclusion.get('machine_alias')} · "
            f"{conclusion.get('directory')} · {conclusion.get('role')}"
        )
        lines.append("")
        lines.append(f"- conclusion: `{conclusion.get('conclusion')}` ({conclusion.get('label')})")
        lines.append(f"- next_action: `{action.get('code')}` — {action.get('text')}")
        for item in conclusion.get("basis") or []:
            detail = item.get("detail") or ""
            lines.append(f"- basis `{item.get('code')}`" + (f": {detail}" if detail else ""))
        for gap in conclusion.get("gaps") or []:
            detail = gap.get("detail") or gap.get("reason") or ""
            lines.append(f"- gap `{gap.get('code')}`" + (f": {detail}" if detail else ""))
        if conclusion.get("affected"):
            lines.append("- affected: " + ", ".join(conclusion["affected"]))
        for note in conclusion.get("notes") or []:
            lines.append(f"- note: {note}")
        lines.append("")
    if data.get("matched"):
        lines.append("## Cross-machine matches (stable project ID + relative path)")
        lines.append("")
        lines.append("| project_id | directory | role | machines | digest_match |")
        lines.append("|---|---|---|---|---|")
        for item in data["matched"]:
            lines.append(
                f"| {item.get('project_id')} | {item.get('relative_path')} | "
                f"{item.get('role')} | {', '.join(item.get('machines') or [])} | "
                f"{item.get('digest_match')} |"
            )
        lines.append("")
    if data.get("unmatched"):
        lines.append("## Unmatched directories")
        lines.append("")
        for item in data["unmatched"]:
            lines.append(
                f"- {item.get('machine_alias')} / {item.get('relative_path')} ({item.get('role')})"
            )
        lines.append("")
    if data.get("shared_item_guards"):
        lines.append("## Shared item guards")
        lines.append("")
        for guard in data["shared_item_guards"]:
            lines.append(
                f"- `{guard.get('item_id')}`: modify_allowed="
                f"{guard.get('modify_allowed')} — {guard.get('reason')}"
            )
        lines.append("")
    return "\n".join(lines)


def _default_markdown(value: Any, roots: list[str] | None, alias: str | None) -> str:
    if isinstance(value, CompareReport) or (isinstance(value, dict) and "conclusions" in value):
        return render_compare_markdown(value, roots=roots, alias=alias)
    return render_inventory_markdown(value, roots=roots, alias=alias)


def write_evidence(
    value: Any,
    evidence_root: str | Path,
    run: str,
    *,
    name: str = "inventory-report",
    markdown: str | None = None,
    roots: list[str] | None = None,
    alias: str | None = None,
) -> dict[str, str]:
    """Write sanitised JSON and Markdown under ``evidence/{run}/inventory/``."""
    target_dir = Path(evidence_root) / str(run) / "inventory"
    target_dir.mkdir(parents=True, exist_ok=True)
    sanitized = export_sanitized(value, roots=roots, alias=alias)
    json_path = target_dir / f"{name}.json"
    json_path.write_text(
        json.dumps(sanitized, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    md_text = markdown if markdown is not None else _default_markdown(value, roots, alias)
    md_path = target_dir / f"{name}.md"
    md_path.write_text(md_text, encoding="utf-8")
    return {
        "dir": str(target_dir),
        "json": str(json_path),
        "markdown": str(md_path),
    }


def write_inventory_evidence(
    report: InventoryReport | dict[str, Any],
    evidence_root: str | Path,
    run: str,
    *,
    name: str = "inventory-report",
) -> dict[str, str]:
    return write_evidence(report, evidence_root, run, name=name)


def write_compare_evidence(
    compare_report: CompareReport | dict[str, Any],
    evidence_root: str | Path,
    run: str,
    *,
    name: str = "compare-report",
    roots: list[str] | None = None,
) -> dict[str, str]:
    return write_evidence(compare_report, evidence_root, run, name=name, roots=roots)

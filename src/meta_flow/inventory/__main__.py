"""Command-line entry point for the Inventory module.

Examples::

    python -m meta_flow.inventory inspect --snapshot-root /path/to/snap \\
        --machine-alias machine-a --project-binding meta-flow \\
        --evidence-root /path/to/evidence --run run1

    python -m meta_flow.inventory compare --observations a.json b.json \\
        --candidate candidate.json --matrix matrix.json \\
        --evidence-root /path/to/evidence --run run1

    python -m meta_flow.inventory demo --evidence-root /path/to/evidence --run run1
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .collect import inspect
from .compare import compare
from .fixtures import build_snapshot, candidate_manifest, support_matrix
from .report import (
    export_sanitized,
    write_compare_evidence,
    write_inventory_evidence,
)


def _cmd_inspect(args: argparse.Namespace) -> int:
    report = inspect(
        args.machine_alias,
        args.project_binding,
        args.scope,
        args.host,
        snapshot_root=args.snapshot_root,
        workspace_rel=args.workspace_rel,
        global_templates_rel=args.global_templates_rel,
        authorized_roots=args.authorized_root,
        now=args.now,
        session_id=args.session_id,
    )
    payload = export_sanitized(report)
    if args.evidence_root:
        paths = write_inventory_evidence(report, args.evidence_root, args.run)
        print(f"evidence: {paths['dir']}")
    print(
        f"inspect: machine={report.machine_alias} project={report.project_id} directories={len(report.directories)} findings={len(report.findings)} read_only={report.read_only_verified}"
    )
    if args.print_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


def _cmd_compare(args: argparse.Namespace) -> int:
    observations = []
    for path_text in args.observations:
        data = json.loads(Path(path_text).read_text(encoding="utf-8"))
        if isinstance(data, list):
            observations.extend(data)
        else:
            observations.append(data)
    candidate = json.loads(Path(args.candidate).read_text(encoding="utf-8"))
    matrix = None
    if args.matrix:
        matrix = json.loads(Path(args.matrix).read_text(encoding="utf-8"))
    result = compare(observations, candidate, matrix)
    if args.evidence_root:
        paths = write_compare_evidence(result, args.evidence_root, args.run)
        print(f"evidence: {paths['dir']}")
    print(
        f"compare: project={result.project_id} candidate={result.candidate_version} conclusions={len(result.conclusions)}"
    )
    for code, count in sorted(result.summary.items()):
        print(f"  {code}: {count}")
    if args.print_json:
        print(json.dumps(export_sanitized(result), ensure_ascii=False, indent=2, sort_keys=True))
    return 0


def _cmd_demo(args: argparse.Namespace) -> int:
    import tempfile

    from .models import utc_now

    now = utc_now(args.now)
    with tempfile.TemporaryDirectory(prefix="mf-inventory-demo-") as tmp:
        root = Path(tmp) / "machine-a"
        build_snapshot(
            root,
            machine_alias="machine-a",
            package_version="1.3.8",
            running_version="1.3.8",
            now=now,
        )
        report = inspect("machine-a", "meta-flow", "project", "auto", snapshot_root=root, now=now)
        candidate = candidate_manifest("1.5.0")
        matrix = support_matrix()
        comparison = compare([report], candidate, matrix, now=now)
        if args.evidence_root:
            inv_paths = write_inventory_evidence(report, args.evidence_root, args.run)
            cmp_paths = write_compare_evidence(comparison, args.evidence_root, args.run)
            print(f"evidence: {inv_paths['dir']} ({cmp_paths['dir']})")
        print(
            f"demo: directories={len(report.directories)} findings={len(report.findings)} read_only={report.read_only_verified}"
        )
        for conclusion in comparison.conclusions:
            print(
                "  {} dir={} role={} -> {} ({}) action={} basis={}".format(
                    conclusion.machine_alias,
                    conclusion.directory,
                    conclusion.role,
                    conclusion.conclusion,
                    conclusion.label,
                    conclusion.next_action.code,
                    ",".join(conclusion.basis_codes),
                )
            )
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m meta_flow.inventory",
        description="SPEC-R5-SCAN multi-machine source and compatibility inventory",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_inspect = sub.add_parser("inspect", help="read-only inventory of one machine")
    p_inspect.add_argument("--snapshot-root", required=True)
    p_inspect.add_argument("--machine-alias", required=True)
    p_inspect.add_argument("--project-binding", default=None)
    p_inspect.add_argument("--scope", default="project")
    p_inspect.add_argument("--host", default="auto")
    p_inspect.add_argument("--workspace-rel", default="workspace")
    p_inspect.add_argument("--global-templates-rel", default="home/.meta-flow/templates")
    p_inspect.add_argument("--authorized-root", action="append", default=None)
    p_inspect.add_argument("--now", default=None)
    p_inspect.add_argument("--session-id", default=None)
    p_inspect.add_argument("--evidence-root", default=None)
    p_inspect.add_argument("--run", default="run")
    p_inspect.add_argument("--print-json", action="store_true")
    p_inspect.set_defaults(func=_cmd_inspect)

    p_compare = sub.add_parser("compare", help="compare observations with a candidate")
    p_compare.add_argument("--observations", nargs="+", required=True)
    p_compare.add_argument("--candidate", required=True)
    p_compare.add_argument("--matrix", default=None)
    p_compare.add_argument("--evidence-root", default=None)
    p_compare.add_argument("--run", default="run")
    p_compare.add_argument("--print-json", action="store_true")
    p_compare.set_defaults(func=_cmd_compare)

    p_demo = sub.add_parser("demo", help="run a fixed isolated sample and write evidence")
    p_demo.add_argument("--evidence-root", default=None)
    p_demo.add_argument("--run", default="run")
    p_demo.add_argument("--now", default=None)
    p_demo.set_defaults(func=_cmd_demo)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

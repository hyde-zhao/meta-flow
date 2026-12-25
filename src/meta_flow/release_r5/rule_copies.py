"""Same-source embedded rule copies: generate, extract and verify.

Release candidate checks compare actual distribution entry files with copies
embedded in the distribution artifact.  Copies must come from the same
HostAdapter rule source (never a second static rule set) and must be read
independently from the entries (missing copies and path/file aliases are
fail-closed).

Operational paths (isolated local directories only, no external actions)::

    python -m meta_flow.release_r5.rule_copies generate \\
        --version 1.5.0 --project meta-flow --project-kind meta-flow \\
        --entries-dir <dir> --copies-dir <dir>

    python -m meta_flow.release_r5.rule_copies extract \\
        --artifact <distribution-dir-or-zip> --prefix <embedded-prefix> \\
        --dest <dir> --version 1.5.0 --project meta-flow --project-kind meta-flow

    python -m meta_flow.release_r5.rule_copies verify \\
        --package-dir <entries-dir> --embedded-dir <copies-dir> \\
        --version 1.5.0 --project meta-flow --project-kind meta-flow

``mf release-r5 check|preflight`` performs the authoritative candidate check
(including binding and findings) on the same independent copy layout.
"""

from __future__ import annotations

import argparse
import json
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from .candidate import RuleManifest
from .host_manifest import HostManifestError, build_rule_manifest, read_package_entries


class RuleCopyError(ValueError):
    """Fail-closed rule-copy generation/extraction error."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.details = dict(details or {})


@dataclass(frozen=True)
class RuleCopyFile:
    host: str
    role: str
    file: str
    text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "role": self.role,
            "file": self.file,
            "bytes": len(self.text.encode("utf-8")),
        }


def _safe_relative(file: str) -> PurePosixPath:
    if not isinstance(file, str) or not file.strip():
        raise RuleCopyError("INPUT_INVALID", "规则副本相对路径不能为空")
    normalized = PurePosixPath(file.replace("\\", "/"))
    if normalized.is_absolute() or ".." in normalized.parts or not normalized.parts:
        raise RuleCopyError(
            "OUT_OF_SCOPE",
            f"规则副本路径越出根目录：{file!r}",
            details={"file": file},
        )
    return normalized


def generate_rule_copies(manifest: RuleManifest) -> tuple[RuleCopyFile, ...]:
    """Derive embedded copy content from the authoritative manifest entries."""

    return tuple(
        RuleCopyFile(
            host=entry.host,
            role=entry.role,
            file=entry.file,
            text=entry.rendered_text,
        )
        for entry in sorted(manifest.entries, key=lambda item: (item.host, item.role, item.file))
    )


def _write_tree(manifest: RuleManifest, dest: str | Path) -> tuple[str, ...]:
    root = Path(dest).expanduser()
    if root.exists() and not root.is_dir():
        raise RuleCopyError(
            "INPUT_INVALID",
            f"输出根不是目录：{root}",
            details={"path": str(root)},
        )
    root.mkdir(parents=True, exist_ok=True)
    files = generate_rule_copies(manifest)
    written: list[str] = []
    for item in files:
        rel = _safe_relative(item.file)
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_symlink():
            raise RuleCopyError(
                "EMBEDDED_SELF_ALIAS",
                f"输出目标不得为符号链接：{target}",
                details={"file": str(rel)},
            )
        target.write_text(item.text, encoding="utf-8")
        written.append(rel.as_posix())
    return tuple(written)


def write_rule_copies(manifest: RuleManifest, destination: str | Path) -> tuple[str, ...]:
    """Write same-source embedded rule copies to an independent directory."""

    return _write_tree(manifest, destination)


def write_distribution_entries(manifest: RuleManifest, destination: str | Path) -> tuple[str, ...]:
    """Write rendered entry files to an independent distribution directory."""

    return _write_tree(manifest, destination)


def extract_rule_copies(
    artifact: str | Path,
    destination: str | Path,
    *,
    files: Sequence[str],
    prefix: str = "",
) -> tuple[str, ...]:
    """Extract embedded copies from an existing distribution directory/zip.

    Files are read only from the artifact; missing entries, path traversal and
    self-alias destinations are rejected.
    """

    source = Path(artifact).expanduser()
    root = Path(destination).expanduser()
    if source.is_dir():
        source_resolved = source.resolve()
        root_resolved = root.resolve(strict=False)
        if source_resolved == root_resolved:
            raise RuleCopyError(
                "EMBEDDED_SELF_ALIAS",
                "提取目标不能与产物目录相同（自身路径别名）",
                details={"artifact": str(source), "destination": str(root)},
            )
        clean_prefix = prefix.strip("/\\").replace("\\", "/")
        base = source / clean_prefix if clean_prefix else source
        if not base.is_dir():
            raise RuleCopyError(
                "EMBEDDED_SOURCE_MISSING",
                f"产物缺少内嵌副本前缀目录：{base}",
                details={"artifact": str(source), "prefix": clean_prefix},
            )
        base_resolved = base.resolve()
        root.mkdir(parents=True, exist_ok=True)
        written: list[str] = []
        for raw in files:
            rel = _safe_relative(raw)
            candidate = base / rel
            if not candidate.is_file():
                raise RuleCopyError(
                    "COPY_MISSING",
                    f"产物缺少内嵌副本：{rel.as_posix()}",
                    details={"file": rel.as_posix()},
                )
            resolved = candidate.resolve()
            if resolved != base_resolved and base_resolved not in resolved.parents:
                raise RuleCopyError(
                    "OUT_OF_SCOPE",
                    f"产物内嵌副本路径越出根目录：{rel.as_posix()}",
                    details={"file": rel.as_posix()},
                )
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(candidate.read_text(encoding="utf-8"), encoding="utf-8")
            written.append(rel.as_posix())
        return tuple(written)
    if source.is_file() and zipfile.is_zipfile(source):
        clean_prefix = prefix.strip("/\\").replace("\\", "/")
        root.mkdir(parents=True, exist_ok=True)
        written = []
        with zipfile.ZipFile(source) as archive:
            names = set(archive.namelist())
            for raw in files:
                rel = _safe_relative(raw)
                name = f"{clean_prefix}/{rel.as_posix()}" if clean_prefix else rel.as_posix()
                if name not in names:
                    raise RuleCopyError(
                        "COPY_MISSING",
                        f"产物缺少内嵌副本：{name}",
                        details={"file": rel.as_posix(), "archive_name": name},
                    )
                target = root / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(archive.read(name).decode("utf-8"), encoding="utf-8")
                written.append(rel.as_posix())
        return tuple(written)
    raise RuleCopyError(
        "INPUT_INVALID",
        f"产物既不是目录也不是可读 zip/wheel：{source}",
        details={"artifact": str(source)},
    )


def verify_rule_copies(
    manifest: RuleManifest,
    package_root: str | Path,
    embedded_root: str | Path,
) -> dict[str, Any]:
    """Independently read entries and copies and report integrity findings."""

    try:
        entries = read_package_entries(
            manifest,
            package_root,
            embedded_copies_root=embedded_root,
        )
    except HostManifestError as exc:
        deny = dict(exc.deny or {})
        return {
            "ok": False,
            "error": {
                "code": str(deny.get("code") or "PACKAGE_INVALID"),
                "message": str(exc),
                "details": deny,
            },
            "findings": [],
        }
    expected = {(item.host, item.role, item.file): item for item in manifest.entries}
    findings: list[dict[str, Any]] = []
    present: set[tuple[str, str, str]] = set()
    for entry in entries:
        key = (entry.host, entry.role, entry.file)
        present.add(key)
        expected_entry = expected.get(key)
        if expected_entry is None:
            findings.append({"kind": "unexpected_entry", "file": entry.file})
            continue
        if entry.rendered_text != expected_entry.rendered_text:
            findings.append(
                {
                    "kind": "render_mismatch",
                    "host": entry.host,
                    "role": entry.role,
                    "file": entry.file,
                }
            )
        if entry.package_copy is None:
            findings.append(
                {
                    "kind": "copy_missing",
                    "host": entry.host,
                    "role": entry.role,
                    "file": entry.file,
                }
            )
        elif entry.package_copy != entry.rendered_text:
            findings.append(
                {
                    "kind": "copy_mismatch",
                    "host": entry.host,
                    "role": entry.role,
                    "file": entry.file,
                }
            )
    for host, role, file in sorted(set(expected) - present):
        findings.append(
            {"kind": "missing_entry", "host": host, "role": role, "file": file}
        )
    return {
        "ok": not findings,
        "findings": findings,
        "checked": len(entries),
        "files": sorted(entry.file for entry in entries),
    }


def _manifest_from_args(args: argparse.Namespace) -> RuleManifest:
    return build_rule_manifest(
        project=args.project,
        rule_version=args.version,
        project_kind=args.project_kind,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="同源内嵌规则副本生成、提取与校验（本地隔离，无外部动作）"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(child: argparse.ArgumentParser) -> None:
        child.add_argument("--version", required=True)
        child.add_argument("--project", default="meta-flow")
        child.add_argument("--project-kind", default="meta-flow")
        child.add_argument("--json", action="store_true")

    generate = sub.add_parser("generate", help="从 HostAdapter 规则源生成条目与内嵌副本")
    add_common(generate)
    generate.add_argument("--entries-dir")
    generate.add_argument("--copies-dir")

    extract = sub.add_parser("extract", help="从实际分发目录/zip 提取内嵌副本")
    add_common(extract)
    extract.add_argument("--artifact", required=True)
    extract.add_argument("--dest", required=True)
    extract.add_argument("--prefix", default="")

    verify = sub.add_parser("verify", help="独立读取并校验条目与内嵌副本")
    add_common(verify)
    verify.add_argument("--package-dir", required=True)
    verify.add_argument("--embedded-dir", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    try:
        manifest = _manifest_from_args(args)
        if args.command == "generate":
            result: dict[str, Any] = {
                "command": "rule-copies generate",
                "ok": True,
                "version": manifest.rule_version,
                "entries": [],
                "copies": [],
            }
            if args.entries_dir:
                result["entries"] = list(
                    write_distribution_entries(manifest, args.entries_dir)
                )
            if args.copies_dir:
                result["copies"] = list(write_rule_copies(manifest, args.copies_dir))
            if not args.entries_dir and not args.copies_dir:
                raise RuleCopyError(
                    "INPUT_GAP", "generate 需要 --entries-dir 或 --copies-dir"
                )
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 0
        if args.command == "extract":
            files = [item.file for item in manifest.entries]
            written = extract_rule_copies(
                args.artifact,
                args.dest,
                files=files,
                prefix=args.prefix,
            )
            result = {
                "command": "rule-copies extract",
                "ok": True,
                "version": manifest.rule_version,
                "extracted": list(written),
            }
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 0
        result = verify_rule_copies(manifest, args.package_dir, args.embedded_dir)
        result["command"] = "rule-copies verify"
        result["version"] = manifest.rule_version
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0 if result["ok"] else 1
    except (RuleCopyError, HostManifestError) as exc:
        payload: dict[str, Any] = {
            "command": f"rule-copies {args.command}",
            "ok": False,
            "code": getattr(exc, "code", "PACKAGE_INVALID"),
            "message": str(exc),
        }
        deny = getattr(exc, "deny", None)
        if isinstance(deny, dict):
            payload["details"] = dict(deny)
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return 1


if __name__ == "__main__":  # pragma: no cover - module CLI
    raise SystemExit(main())

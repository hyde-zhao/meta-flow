"""CheckContract (SP-10 / CHG-0042, SPEC-R5-RELEASE).

Fixed-baseline tree check for both contract project kinds in local and optional
archive modes: whole-tree confidentiality scan first, then exact path / content
object id / type / mode comparison against the pre-change baseline, with
projection allow-list and original protection.
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .common import digest, git_blob_id, git_tree_id, normalize_rel_path, sha256_hex

EMPTY_TREE_ID = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
PROJECT_KIND_ALIASES = {
    "meta-flow": "meta-flow",
    "meta-contract": "meta-flow",
    "production": "production",
    "production-contract": "production",
}
PROJECT_KINDS = ("meta-flow", "production")
CONTRACT_MODES = ("local", "archive")
STAGES = ("commit", "release")
_OBJECT_RE = re.compile(r"^[0-9a-f]{40}$")


def _canonical_kind(value: str) -> str:
    return PROJECT_KIND_ALIASES.get(value, value)


@dataclass(frozen=True)
class TreeEntry:
    path: str
    content: bytes | str
    kind: str = "file"  # file | symlink | submodule
    mode: str = "100644"

    def __post_init__(self) -> None:
        content = self.content.encode() if isinstance(self.content, str) else bytes(self.content)
        object.__setattr__(self, "content", content)

    def content_bytes(self) -> bytes:
        assert isinstance(self.content, bytes)
        return self.content

    def git_mode(self) -> str:
        if self.kind == "symlink":
            return "120000"
        if self.kind == "submodule":
            return "160000"
        return self.mode

    def oid(self) -> str:
        if self.kind == "submodule":
            text = self.content_bytes().decode("ascii").strip()
            if not _OBJECT_RE.match(text):
                raise ValueError(f"invalid submodule object id: {text!r}")
            return text
        return git_blob_id(self.content_bytes())

    def validate(self) -> str | None:
        if self.kind not in {"file", "symlink", "submodule"}:
            return f"unsupported entry kind: {self.kind}"
        if self.kind == "file" and self.mode not in {"100644", "100755"}:
            return f"unsupported file mode: {self.mode}"
        if self.kind == "symlink" and self.mode not in {"100644", "120000"}:
            return f"unsupported symlink mode: {self.mode}"
        if self.kind == "submodule" and self.mode not in {"100644", "160000"}:
            return f"unsupported submodule mode: {self.mode}"
        try:
            self.oid()
        except ValueError as exc:
            return str(exc)
        return None

    def descriptor(self) -> dict[str, Any]:
        try:
            oid = self.oid()
        except ValueError:
            oid = None
        return {
            "kind": self.kind,
            "mode": self.git_mode(),
            "oid": oid,
            "content_sha256": sha256_hex(self.content_bytes()),
        }


@dataclass(frozen=True)
class ContractTree:
    project: str
    project_kind: str
    repo: str
    branch: str
    commit: str
    entries: Mapping[str, TreeEntry]
    declared_tree_id: str | None = None
    declared_retained: tuple[str, ...] = ()

    def compute_tree_id(self) -> str:
        mapping: dict[str, tuple[str, str]] = {}
        for path in sorted(self.entries):
            entry = self.entries[path]
            if entry.path != path:
                raise ValueError(f"entry path mismatch: {path!r} vs {entry.path!r}")
            mapping[normalize_rel_path(path)] = (entry.git_mode(), entry.oid())
        return git_tree_id(mapping)


@dataclass(frozen=True)
class Baseline:
    project: str
    repo: str
    branch: str
    commit: str | None = None
    tree_id: str | None = None
    entries: Mapping[str, TreeEntry] | None = None
    verified: bool = False
    empty: bool = False
    branch_relation_verified: bool = True

    def describe(self) -> dict[str, Any]:
        return {
            "project": self.project,
            "repo": self.repo,
            "branch": self.branch,
            "commit": self.commit,
            "tree_id": self.tree_id,
            "verified": self.verified,
            "empty": self.empty,
            "branch_relation_verified": self.branch_relation_verified,
        }


@dataclass(frozen=True)
class AllowedProjection:
    path_pattern: str
    scope: str
    category: str
    source: str
    version: str
    reviewed: bool
    retention_reason: str | None = None
    recovery_reason: str | None = None
    project: str | None = None

    def validate(self, project: str) -> tuple[bool, str]:
        if not self.path_pattern:
            return False, "缺少路径模式"
        if self.project and self.project != project:
            return False, "允许投影项目与当前项目不一致"
        if not self.scope:
            return False, "缺少范围"
        if not self.category:
            return False, "缺少内容类别"
        if not self.source:
            return False, "缺少来源"
        if not self.version:
            return False, "缺少版本"
        if not self.reviewed:
            return False, "缺少审阅"
        if not (self.retention_reason or self.recovery_reason):
            return False, "缺少长期保留或恢复理由"
        return True, ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "path_pattern": self.path_pattern,
            "scope": self.scope,
            "category": self.category,
            "source": self.source,
            "version": self.version,
            "reviewed": self.reviewed,
            "retention_reason": self.retention_reason,
            "recovery_reason": self.recovery_reason,
            "project": self.project,
        }


@dataclass(frozen=True)
class DeletionAuthorization:
    path: str
    content_oid: str
    authorized_by: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        return {
            "path": self.path,
            "content_oid": self.content_oid,
            "authorized_by": self.authorized_by,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class EvidenceRef:
    id: str
    digest_value: str
    location: str = "local"  # local | archive
    available: bool = True
    local_copy: bool = False
    same_digest_restore: bool = False
    required_for_gate: bool = False
    affected_gate: str = ""
    recovery: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "digest": self.digest_value,
            "location": self.location,
            "available": self.available,
            "local_copy": self.local_copy,
            "same_digest_restore": self.same_digest_restore,
            "required_for_gate": self.required_for_gate,
            "affected_gate": self.affected_gate,
            "recovery": self.recovery,
        }


@dataclass(frozen=True)
class AllowedManifest:
    project: str
    project_kind: str
    repo: str
    target_branch: str
    rule_version: str
    baseline: Baseline | None = None
    projections: tuple[AllowedProjection, ...] = ()
    deletion_authorizations: tuple[DeletionAuthorization, ...] = ()
    evidence_refs: tuple[EvidenceRef, ...] = ()
    archive_available: bool = True


@dataclass(frozen=True)
class ContractFinding:
    path: str
    change: str
    verdict: str
    rule: str
    category: str | None = None
    detail: str = ""
    baseline_oid: str | None = None
    target_oid: str | None = None
    entry_kind: str | None = None
    entry_mode: str | None = None
    baseline_kind: str | None = None
    baseline_mode: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "change": self.change,
            "verdict": self.verdict,
            "rule": self.rule,
            "category": self.category,
            "detail": self.detail,
            "baseline_oid": self.baseline_oid,
            "target_oid": self.target_oid,
            "entry_kind": self.entry_kind,
            "entry_mode": self.entry_mode,
            "baseline_kind": self.baseline_kind,
            "baseline_mode": self.baseline_mode,
        }


@dataclass(frozen=True)
class ConfidentialityFinding:
    path: str
    rule: str
    pattern: str
    line: int | None
    object_oid: str | None
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "rule": self.rule,
            "pattern": self.pattern,
            "line": self.line,
            "object_oid": self.object_oid,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ContractReport:
    project_kind: str
    mode: str
    stage: str
    rule_version: str
    status: str
    baseline: Mapping[str, Any]
    target: Mapping[str, Any]
    findings: tuple[ContractFinding, ...]
    confidential: tuple[ConfidentialityFinding, ...]
    evidence_gaps: tuple[Mapping[str, Any], ...]
    evidence_blockers: tuple[Mapping[str, Any], ...]
    archive_gap: str | None
    binding: str
    summary: Mapping[str, int]

    def is_current(
        self,
        projectKind: str,
        mode: str,
        candidateTree: ContractTree,
        allowedManifest: AllowedManifest,
    ) -> bool:
        return self.binding == contract_binding(projectKind, mode, candidateTree, allowedManifest)

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_kind": self.project_kind,
            "mode": self.mode,
            "stage": self.stage,
            "rule_version": self.rule_version,
            "status": self.status,
            "baseline": dict(self.baseline),
            "target": dict(self.target),
            "findings": [item.to_dict() for item in self.findings],
            "confidential": [item.to_dict() for item in self.confidential],
            "evidence_gaps": [dict(item) for item in self.evidence_gaps],
            "evidence_blockers": [dict(item) for item in self.evidence_blockers],
            "archive_gap": self.archive_gap,
            "binding": self.binding,
            "summary": dict(self.summary),
        }


_CREDENTIAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("aws-access-key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("private-key-block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("github-token", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")),
    ("api-token", re.compile(r"sk-[A-Za-z0-9]{20,}")),
    (
        "secret-assignment",
        re.compile(
            r"(?im)^\s*(?:export\s+)?[A-Z0-9_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|API_KEY|ACCESS_KEY)"
            r"\s*[:=]\s*[\"']?[A-Za-z0-9+/_.\-]{8,}"
        ),
    ),
)
_PRIVATE_LOCATION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "home-path",
        re.compile(r"(?:^|[\s\"'(=])(?:/home/[A-Za-z0-9._-]+|/Users/[A-Za-z0-9._-]+|/root(?:/|\b)|[A-Za-z]:\\\\Users\\\\[A-Za-z0-9._-]+)"),
    ),
    (
        "ssh-key-path",
        re.compile(r"(?:~|/root|/home/[A-Za-z0-9._-]+)/\.ssh/|(?:^|/)id_rsa\b|\.pem\b"),
    ),
)
_PROJECT_ID_RE = re.compile(r"(?im)\bproject_id\s*[:=]\s*[\"']?([A-Za-z0-9][A-Za-z0-9._-]*)")
_PROJECT_PATH_RE = re.compile(r"(?<![\w.-])(?:projects|contracts|deliveries)/([A-Za-z0-9][A-Za-z0-9._-]*)")
_PROCESS_DIRS = {
    "evidence",
    ".meta-flow",
    "logs",
    "log",
    "__pycache__",
    ".pytest_cache",
    "tmp",
    "cache",
    "artifacts",
    "reports",
}
_PROCESS_NAMES = {
    "handoff.md",
    "dev-record.md",
    "review.md",
    "review-handoff.md",
    "report.md",
    "report.txt",
    "run.log",
    "pytest.log",
    "ruff.log",
}
_PROCESS_SUFFIXES = (
    ".log",
    ".diff",
    ".patch",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".bmp",
    ".zip",
    ".tmp",
    ".bak",
    ".pyc",
    ".orig",
)
_IMAGE_MAGIC = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"RIFF", b"BM")


def _decode_text(content: bytes) -> str | None:
    if b"\x00" in content:
        return None
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _excluded_path_category(path: str) -> tuple[str, str] | None:
    lower = path.lower()
    parts = lower.split("/")
    for part in parts[:-1]:
        if part in _PROCESS_DIRS:
            return "process-material", f"过程目录 {part}/"
    name = parts[-1]
    if name in _PROCESS_NAMES:
        return "process-material", f"过程文件名 {name}"
    for prefix in ("handoff", "dev-record", "review", "report"):
        if name.startswith(prefix) and name.endswith(".md"):
            return "process-material", f"过程文档 {name}"
    for suffix in _PROCESS_SUFFIXES:
        if name.endswith(suffix):
            return "process-material", f"过程文件后缀 {suffix}"
    if "screenshot" in lower or "截图" in path:
        return "screenshot", "截图路径"
    return None


def _excluded_content_category(content: bytes) -> tuple[str, str] | None:
    for magic in _IMAGE_MAGIC:
        if content.startswith(magic):
            return "screenshot", "二进制图片签名"
    text = _decode_text(content)
    if text is None:
        return None
    if re.search(r"(?m)^diff --git ", text) or (
        re.search(r"(?m)^--- ", text)
        and re.search(r"(?m)^\+\+\+ ", text)
        and re.search(r"(?m)^@@ ", text)
    ):
        return "diff", "git diff 内容"
    if re.search(r"(?m)^\s*(?:operationId|operation_id)\s*[:=]", text):
        return "execution-material", "操作账/执行材料内容"
    log_lines = sum(
        1
        for line in text.splitlines()
        if re.match(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}", line)
    )
    if log_lines >= 2 or re.search(r"(?m)^=+ .* in [\d.]+s =+$", text) or re.search(
        r"(?m)^collected \d+ items$", text
    ):
        return "log", "日志/测试输出内容"
    return None


def _classify_excluded(path: str, entry: TreeEntry) -> tuple[str, str] | None:
    path_category = _excluded_path_category(path)
    content_category = _excluded_content_category(entry.content_bytes())
    if content_category is not None:
        return content_category
    return path_category


def _path_private_pattern(path: str) -> str | None:
    lower = path.lower()
    parts = lower.split("/")
    for part in parts:
        if part in {".ssh", ".aws", ".gnupg"}:
            return f"private-dir:{part}"
        if part.startswith("id_rsa") or part == ".env" or part.startswith(".env."):
            return f"private-file:{part}"
    if "/private/" in lower or lower.startswith("private/"):
        return "private-path"
    return None


def _line_of(text: str, index: int) -> int:
    return text.count("\n", 0, index) + 1


def _scan_confidentiality(
    tree: ContractTree, manifest: AllowedManifest
) -> list[ConfidentialityFinding]:
    findings: list[ConfidentialityFinding] = []
    allowed_projects = {manifest.project}
    if manifest.repo:
        allowed_projects.add(manifest.repo)
    for path in sorted(tree.entries):
        entry = tree.entries[path]
        try:
            oid = entry.oid()
        except ValueError:
            oid = None
        private_path = _path_private_pattern(path)
        if private_path is not None:
            findings.append(
                ConfidentialityFinding(
                    path=path,
                    rule="R-CONF-PRIVATE-LOCATION",
                    pattern=private_path,
                    line=None,
                    object_oid=oid,
                    detail="路径指向私有位置（值已隐去）",
                )
            )
        for match in _PROJECT_PATH_RE.finditer(path):
            owner = match.group(1)
            if owner not in allowed_projects:
                findings.append(
                    ConfidentialityFinding(
                        path=path,
                        rule="R-CONF-CROSS-PROJECT",
                        pattern="project-path",
                        line=None,
                        object_oid=oid,
                        detail="路径引用其他项目数据（值已隐去）",
                    )
                )
        text = _decode_text(entry.content_bytes())
        if text is None:
            continue
        for pattern_name, regex in _CREDENTIAL_PATTERNS:
            match = regex.search(text)
            if match:
                findings.append(
                    ConfidentialityFinding(
                        path=path,
                        rule="R-CONF-CREDENTIAL",
                        pattern=pattern_name,
                        line=_line_of(text, match.start()),
                        object_oid=oid,
                        detail=f"匹配凭据模式 {pattern_name}（敏感值已隐去）",
                    )
                )
        for pattern_name, regex in _PRIVATE_LOCATION_PATTERNS:
            match = regex.search(text)
            if match:
                findings.append(
                    ConfidentialityFinding(
                        path=path,
                        rule="R-CONF-PRIVATE-LOCATION",
                        pattern=pattern_name,
                        line=_line_of(text, match.start()),
                        object_oid=oid,
                        detail=f"匹配私有位置模式 {pattern_name}（敏感值已隐去）",
                    )
                )
        for match in _PROJECT_ID_RE.finditer(text):
            owner = match.group(1)
            if owner not in allowed_projects:
                findings.append(
                    ConfidentialityFinding(
                        path=path,
                        rule="R-CONF-CROSS-PROJECT",
                        pattern="project-id",
                        line=_line_of(text, match.start()),
                        object_oid=oid,
                        detail="内容声明其他项目标识（敏感值已隐去）",
                    )
                )
        for match in _PROJECT_PATH_RE.finditer(text):
            owner = match.group(1)
            if owner not in allowed_projects:
                findings.append(
                    ConfidentialityFinding(
                        path=path,
                        rule="R-CONF-CROSS-PROJECT",
                        pattern="project-path",
                        line=_line_of(text, match.start()),
                        object_oid=oid,
                        detail="内容引用其他项目路径（敏感值已隐去）",
                    )
                )
    findings.sort(key=lambda item: (item.path, item.rule, item.pattern, item.line or 0))
    return findings


def _pattern_matches(pattern: str, path: str) -> bool:
    if not pattern:
        return False
    if pattern == path:
        return True
    if pattern.endswith("/"):
        return path.startswith(pattern)
    if any(char in pattern for char in "*?["):
        return fnmatch.fnmatchcase(path, pattern)
    return False


def _match_projection(path: str, projections: tuple[AllowedProjection, ...]) -> AllowedProjection | None:
    matches = [projection for projection in projections if _pattern_matches(projection.path_pattern, path)]
    if not matches:
        return None

    def specificity(projection: AllowedProjection) -> tuple[int, int]:
        pattern = projection.path_pattern
        if pattern == path:
            return (3, len(pattern))
        if pattern.endswith("/"):
            return (2, len(pattern))
        return (1, len(pattern))

    matches.sort(key=specificity, reverse=True)
    return matches[0]


def _manifest_digest(manifest: AllowedManifest) -> str:
    return digest(
        {
            "project": manifest.project,
            "project_kind": _canonical_kind(manifest.project_kind),
            "repo": manifest.repo,
            "target_branch": manifest.target_branch,
            "rule_version": manifest.rule_version,
            "projections": [projection.to_dict() for projection in manifest.projections],
            "deletion_authorizations": [item.to_dict() for item in manifest.deletion_authorizations],
            "evidence_refs": [item.to_dict() for item in manifest.evidence_refs],
            "archive_available": manifest.archive_available,
        },
        prefix="contract-manifest:",
    )


def _entries_digest(entries: Mapping[str, TreeEntry] | None) -> str:
    if entries is None:
        return "none"
    return digest(
        {path: entries[path].descriptor() for path in sorted(entries)},
        prefix="tree:",
    )


def _baseline_entries_digest(baseline: Baseline) -> str:
    if baseline.empty:
        return "empty"
    return _entries_digest(baseline.entries)


def contract_binding(
    projectKind: str,
    mode: str,
    candidateTree: ContractTree,
    allowedManifest: AllowedManifest,
) -> str:
    baseline = allowedManifest.baseline
    if baseline is None:
        baseline_block: dict[str, Any] = {"missing": True, "entries": "none"}
    else:
        baseline_block = {
            "project": baseline.project,
            "repo": baseline.repo,
            "branch": baseline.branch,
            "commit": baseline.commit,
            "tree_id": baseline.tree_id,
            "verified": baseline.verified,
            "empty": baseline.empty,
            "branch_relation_verified": baseline.branch_relation_verified,
            "entries": _baseline_entries_digest(baseline),
        }
    return digest(
        {
            "project_kind": _canonical_kind(projectKind),
            "mode": mode,
            "manifest": _manifest_digest(allowedManifest),
            "baseline": baseline_block,
            "target": {
                "project": candidateTree.project,
                "project_kind": _canonical_kind(candidateTree.project_kind),
                "repo": candidateTree.repo,
                "branch": candidateTree.branch,
                "commit": candidateTree.commit,
                "declared_tree_id": candidateTree.declared_tree_id,
                "declared_retained": list(candidateTree.declared_retained),
                "entries": _entries_digest(candidateTree.entries),
            },
        },
        prefix="contract:",
    )


def _build_report(
    kind: str,
    mode: str,
    stage: str,
    manifest: AllowedManifest,
    tree: ContractTree,
    binding: str,
    status: str,
    findings: list[ContractFinding],
    confidential: list[ConfidentialityFinding],
    evidence_gaps: list[dict[str, Any]],
    evidence_blockers: list[dict[str, Any]],
    archive_gap: str | None,
    target_tree_id: str | None,
) -> ContractReport:
    summary = {
        "allowed": sum(1 for item in findings if item.verdict == "allowed"),
        "blocked": sum(1 for item in findings if item.verdict == "blocked"),
        "retained": sum(1 for item in findings if item.change == "retained"),
        "added": sum(1 for item in findings if item.change == "added"),
        "modified": sum(1 for item in findings if item.change == "modified"),
        "proposed_delete": sum(1 for item in findings if item.change == "proposed_delete"),
        "confidential": len(confidential),
    }
    return ContractReport(
        project_kind=kind,
        mode=mode,
        stage=stage,
        rule_version=manifest.rule_version,
        status=status,
        baseline=manifest.baseline.describe() if manifest.baseline is not None else {"missing": True},
        target={
            "project": tree.project,
            "project_kind": _canonical_kind(tree.project_kind),
            "repo": tree.repo,
            "branch": tree.branch,
            "commit": tree.commit,
            "tree_id": target_tree_id,
            "declared_tree_id": tree.declared_tree_id,
        },
        findings=tuple(findings),
        confidential=tuple(confidential),
        evidence_gaps=tuple(evidence_gaps),
        evidence_blockers=tuple(evidence_blockers),
        archive_gap=archive_gap,
        binding=binding,
        summary=summary,
    )


def _baseline_check(
    kind: str,
    tree: ContractTree,
    manifest: AllowedManifest,
) -> tuple[list[ContractFinding], dict[str, TreeEntry] | None, str | None, list[ConfidentialityFinding]]:
    """Return (blocking findings, baseline entries, baseline tree id, confidential)."""
    baseline = manifest.baseline
    findings: list[ContractFinding] = []

    def block(rule: str, detail: str, path: str = "") -> None:
        findings.append(ContractFinding(path=path, change="invalid", verdict="blocked", rule=rule, detail=detail))

    if baseline is None:
        block("R-BASELINE-MISSING", "既有库缺少基线；提示补核基线，禁止自动放宽")
        confidential = _scan_confidentiality(tree, manifest)
        return findings, None, None, confidential

    if _canonical_kind(manifest.project_kind) != kind:
        block("R-BASELINE-PROJECT-MISMATCH", "清单项目类型与 CheckContract projectKind 不一致")
    if not manifest.project or tree.project != manifest.project or baseline.project != manifest.project:
        block(
            "R-BASELINE-PROJECT-MISMATCH",
            f"项目错配：manifest={manifest.project} tree={tree.project} baseline={baseline.project}",
        )
    if not manifest.repo or tree.repo != manifest.repo or baseline.repo != manifest.repo:
        block(
            "R-BASELINE-REPO-MISMATCH",
            f"仓库错配：manifest={manifest.repo} tree={tree.repo} baseline={baseline.repo}",
        )
    if (
        not manifest.target_branch
        or tree.branch != manifest.target_branch
        or baseline.branch != manifest.target_branch
    ):
        block(
            "R-BASELINE-BRANCH-MISMATCH",
            f"目标分支错配：manifest={manifest.target_branch} tree={tree.branch} baseline={baseline.branch}",
        )
    if _canonical_kind(tree.project_kind) != kind:
        block("R-BASELINE-PROJECT-MISMATCH", "候选树项目类型与 projectKind 不一致")
    if not baseline.verified:
        block("R-BASELINE-UNVERIFIED", "既有库基线未核实；提示补核基线，禁止自动放宽")
    if not baseline.branch_relation_verified:
        block("R-BASELINE-BRANCH-RELATION", "基线分支关系无法核实；提示补核基线，禁止自动放宽")

    baseline_entries: dict[str, TreeEntry] | None
    if baseline.empty:
        baseline_entries = {}
        if baseline.entries:
            block("R-BASELINE-TREE-ID", "空库基线的树必须为空")
        if baseline.tree_id not in (None, EMPTY_TREE_ID):
            block("R-BASELINE-TREE-ID", "空库基线的树 ID 必须为空树 ID")
        if baseline.commit is not None:
            if baseline.commit == tree.commit:
                block("R-BASELINE-CANDIDATE-AS-BASELINE", "候选自身被当作基线提交（禁止）")
        computed_baseline_tree = EMPTY_TREE_ID
    else:
        if baseline.entries is None or not baseline.commit or not baseline.tree_id:
            block("R-BASELINE-MISSING", "既有库缺少基线提交/树 ID/条目；提示补核基线")
            baseline_entries = None
            computed_baseline_tree = None
        else:
            baseline_entries = {}
            valid = True
            for path in sorted(baseline.entries):
                entry = baseline.entries[path]
                try:
                    normalize_rel_path(path)
                except ValueError as exc:
                    block("R-BASELINE-INVALID-PATH", f"基线路径非法：{exc}", path=path)
                    valid = False
                    continue
                if entry.path != path:
                    block("R-BASELINE-INVALID-PATH", "基线条目路径不一致", path=path)
                    valid = False
                    continue
                error = entry.validate()
                if error:
                    block("R-BASELINE-ENTRY-INVALID", error, path=path)
                    valid = False
                    continue
                baseline_entries[path] = entry
            if not valid:
                computed_baseline_tree = None
            else:
                try:
                    computed_baseline_tree = git_tree_id(
                        {
                            path: (entry.git_mode(), entry.oid())
                            for path, entry in baseline_entries.items()
                        }
                    )
                except ValueError as exc:
                    block("R-BASELINE-INVALID", f"基线树无法计算：{exc}")
                    computed_baseline_tree = None
                if computed_baseline_tree is not None and computed_baseline_tree != baseline.tree_id:
                    block(
                        "R-BASELINE-TREE-ID-MISMATCH",
                        f"基线树 ID 与绑定不一致：expected={baseline.tree_id} computed={computed_baseline_tree}；提示补核基线",
                    )
                if baseline.commit == tree.commit:
                    block(
                        "R-BASELINE-CANDIDATE-AS-BASELINE",
                        "基线提交与候选提交相同（候选自认存量/基线错绑，禁止）",
                    )

    # Whole-tree confidentiality is evaluated even before baseline comparison;
    # baseline recheck still takes precedence when baseline issues exist.
    confidential = _scan_confidentiality(tree, manifest)
    return findings, baseline_entries, computed_baseline_tree, confidential


def CheckContract(
    projectKind: str,
    mode: str,
    candidateTree: ContractTree,
    allowedManifest: AllowedManifest,
    *,
    stage: str = "commit",
) -> ContractReport:
    """Check a planned commit/release tree against the fixed pre-change baseline."""
    kind = _canonical_kind(projectKind)
    binding = contract_binding(projectKind, mode, candidateTree, allowedManifest)
    findings: list[ContractFinding] = []
    confidential: list[ConfidentialityFinding] = []
    evidence_gaps: list[dict[str, Any]] = []
    evidence_blockers: list[dict[str, Any]] = []

    if kind not in PROJECT_KINDS:
        findings.append(
            ContractFinding(
                path="",
                change="invalid",
                verdict="blocked",
                rule="R-PROJECT-KIND",
                detail=f"不支持的 projectKind：{projectKind}",
            )
        )
        return _build_report(
            kind,
            mode,
            stage,
            allowedManifest,
            candidateTree,
            binding,
            "blocked",
            findings,
            confidential,
            evidence_gaps,
            evidence_blockers,
            None,
            None,
        )
    if mode not in CONTRACT_MODES:
        findings.append(
            ContractFinding(
                path="",
                change="invalid",
                verdict="blocked",
                rule="R-MODE",
                detail=f"不支持的检查模式：{mode}",
            )
        )
        return _build_report(
            kind,
            mode,
            stage,
            allowedManifest,
            candidateTree,
            binding,
            "blocked",
            findings,
            confidential,
            evidence_gaps,
            evidence_blockers,
            None,
            None,
        )
    if stage not in STAGES:
        findings.append(
            ContractFinding(
                path="",
                change="invalid",
                verdict="blocked",
                rule="R-STAGE",
                detail=f"不支持的阶段：{stage}",
            )
        )
        return _build_report(
            kind,
            mode,
            stage,
            allowedManifest,
            candidateTree,
            binding,
            "blocked",
            findings,
            confidential,
            evidence_gaps,
            evidence_blockers,
            None,
            None,
        )

    baseline_findings, baseline_entries, _baseline_tree, confidential = _baseline_check(
        kind, candidateTree, allowedManifest
    )
    if baseline_findings:
        return _build_report(
            kind,
            mode,
            stage,
            allowedManifest,
            candidateTree,
            binding,
            "baseline_recheck",
            baseline_findings,
            confidential,
            evidence_gaps,
            evidence_blockers,
            None,
            None,
        )

    # Candidate tree validation and path confinement.
    tree_issues: list[ContractFinding] = []
    valid_candidate: dict[str, TreeEntry] = {}
    for path in sorted(candidateTree.entries):
        entry = candidateTree.entries[path]
        try:
            normalize_rel_path(path)
        except ValueError as exc:
            tree_issues.append(
                ContractFinding(
                    path=path,
                    change="invalid",
                    verdict="blocked",
                    rule="R-PATH-INVALID",
                    detail=f"候选路径非法：{exc}",
                )
            )
            continue
        if entry.path != path:
            tree_issues.append(
                ContractFinding(
                    path=path,
                    change="invalid",
                    verdict="blocked",
                    rule="R-PATH-INVALID",
                    detail="候选条目路径与键不一致",
                )
            )
            continue
        error = entry.validate()
        if error:
            tree_issues.append(
                ContractFinding(
                    path=path,
                    change="invalid",
                    verdict="blocked",
                    rule="R-ENTRY-INVALID",
                    detail=error,
                )
            )
            continue
        valid_candidate[path] = entry
    if tree_issues:
        return _build_report(
            kind,
            mode,
            stage,
            allowedManifest,
            candidateTree,
            binding,
            "blocked",
            tree_issues,
            confidential,
            evidence_gaps,
            evidence_blockers,
            None,
            None,
        )

    computed_target_tree: str | None = None
    try:
        computed_target_tree = git_tree_id(
            {path: (entry.git_mode(), entry.oid()) for path, entry in valid_candidate.items()}
        )
    except ValueError as exc:
        findings.append(
            ContractFinding(
                path="",
                change="invalid",
                verdict="blocked",
                rule="R-TARGET-TREE-ID",
                detail=f"候选树 ID 无法计算：{exc}",
            )
        )
    if computed_target_tree is not None and candidateTree.declared_tree_id:
        if candidateTree.declared_tree_id != computed_target_tree:
            findings.append(
                ContractFinding(
                    path="",
                    change="invalid",
                    verdict="blocked",
                    rule="R-TARGET-TREE-ID",
                    detail=(
                        f"候选声明树 ID 与重算不一致：expected={candidateTree.declared_tree_id} "
                        f"computed={computed_target_tree}"
                    ),
                )
            )

    # Evidence availability (local gates stay usable when only archive fails).
    archive_gap: str | None = None
    if not allowedManifest.archive_available:
        archive_gap = "远程归档不可用；可在本地核实的门不受影响"
    for ref in allowedManifest.evidence_refs:
        available = ref.available
        if ref.location == "archive" and not allowedManifest.archive_available:
            available = False
        if available:
            continue
        reason = "archive-unavailable" if ref.location == "archive" else "evidence-unavailable"
        if ref.local_copy:
            evidence_gaps.append(
                {
                    "id": ref.id,
                    "digest": ref.digest_value,
                    "location": ref.location,
                    "reason": reason,
                    "affected_gate": ref.affected_gate,
                    "recovery": ref.recovery or "使用已核副本",
                    "local_copy": True,
                    "restore_available": ref.same_digest_restore,
                    "blocking": False,
                }
            )
            continue
        recovery = ref.recovery
        if not recovery:
            recovery = (
                "先换已核副本或同摘要恢复已核副本；否则新建证据并独立复验"
                if ref.same_digest_restore
                else "补齐原件后重核，或新建证据并独立复验"
            )
        gap = {
            "id": ref.id,
            "digest": ref.digest_value,
            "location": ref.location,
            "reason": reason,
            "affected_gate": ref.affected_gate,
            "recovery": recovery,
            "local_copy": ref.local_copy,
            "restore_available": ref.same_digest_restore,
            "blocking": bool(ref.required_for_gate),
        }
        if ref.required_for_gate:
            evidence_blockers.append(gap)
            findings.append(
                ContractFinding(
                    path=f"evidence:{ref.id}",
                    change="invalid",
                    verdict="blocked",
                    rule="R-EVIDENCE-MISSING",
                    detail=(
                        f"必要证据不可用：{ref.id}；影响 {ref.affected_gate or '验证/验收门'}；"
                        f"恢复：{recovery}"
                    ),
                )
            )
        else:
            evidence_gaps.append(gap)

    # Baseline excluded content identities (for rename/copy detection).
    baseline_excluded_oids: dict[str, str] = {}
    for path, entry in baseline_entries.items():
        excluded = _classify_excluded(path, entry)
        if excluded is not None:
            baseline_excluded_oids[entry.oid()] = path

    declared_retained_bad: set[str] = set()
    for raw_path in candidateTree.declared_retained:
        try:
            path = normalize_rel_path(raw_path)
        except ValueError:
            path = raw_path
        base_entry = baseline_entries.get(path)
        cand_entry = valid_candidate.get(path)
        same = (
            base_entry is not None
            and cand_entry is not None
            and base_entry.oid() == cand_entry.oid()
            and base_entry.kind == cand_entry.kind
            and base_entry.git_mode() == cand_entry.git_mode()
        )
        if not same:
            declared_retained_bad.add(path)
            findings.append(
                ContractFinding(
                    path=path,
                    change="added" if cand_entry is not None else "invalid",
                    verdict="blocked",
                    rule="R-SELF-CLAIMED",
                    detail="候选自认存量但固定基线无同路径、同内容、同类型与模式的原条目",
                    target_oid=cand_entry.oid() if cand_entry is not None else None,
                    baseline_oid=base_entry.oid() if base_entry is not None else None,
                )
            )

    all_paths = sorted(set(baseline_entries) | set(valid_candidate))
    conf_by_path: dict[str, ConfidentialityFinding] = {}
    for item in confidential:
        conf_by_path.setdefault(item.path, item)

    for path in all_paths:
        base_entry = baseline_entries.get(path)
        cand_entry = valid_candidate.get(path)
        base_excl = _classify_excluded(path, base_entry) if base_entry is not None else None
        cand_excl = _classify_excluded(path, cand_entry) if cand_entry is not None else None
        base_oid = base_entry.oid() if base_entry is not None else None
        cand_oid = cand_entry.oid() if cand_entry is not None else None
        conf_hit = conf_by_path.get(path)

        if base_entry is not None and cand_entry is not None:
            same = (
                base_oid == cand_oid
                and base_entry.kind == cand_entry.kind
                and base_entry.git_mode() == cand_entry.git_mode()
            )
            if same:
                if base_excl is not None:
                    rule = "R-EXCL-RETAINED"
                    detail = (
                        f"既有排除件原样保留（{base_excl[0]}：{base_excl[1]}）；"
                        "不作为新增证据或验证依据"
                    )
                    category = base_excl[0]
                else:
                    rule = "R-RETAINED"
                    detail = "与基线同路径、同内容、同类型与模式，原样保留"
                    category = None
                verdict = "blocked" if conf_hit is not None else "allowed"
                if conf_hit is not None:
                    rule = "R-CONF-VIOLATION"
                    detail = "命中保密/项目隔离规则（值已隐去，详见 confidential）"
                findings.append(
                    ContractFinding(
                        path=path,
                        change="retained",
                        verdict=verdict,
                        rule=rule,
                        category=category,
                        detail=detail,
                        baseline_oid=base_oid,
                        target_oid=cand_oid,
                        entry_kind=cand_entry.kind,
                        entry_mode=cand_entry.git_mode(),
                        baseline_kind=base_entry.kind,
                        baseline_mode=base_entry.git_mode(),
                    )
                )
                continue

            # Modified in place.
            change_parts = []
            if base_oid != cand_oid:
                change_parts.append("content")
            if base_entry.kind != cand_entry.kind:
                change_parts.append("type")
            if base_entry.git_mode() != cand_entry.git_mode():
                change_parts.append("mode")
            change_desc = "+".join(change_parts) or "unknown"
            if base_excl is not None or cand_excl is not None:
                if base_excl is not None:
                    rule = "R-EXCL-MODIFIED"
                    detail = (
                        f"已跟踪排除项被修改（{change_desc}；原路径 {path}，"
                        f"{base_excl[0]}）；禁止借旧路径覆盖原始资料或仅改一字节"
                    )
                    category = base_excl[0]
                else:
                    rule = "R-EXCL-REPLACED"
                    detail = (
                        f"允许路径被改放排除内容（{change_desc}；{cand_excl[0]}：{cand_excl[1]}）"
                    )
                    category = cand_excl[0] if cand_excl else None
                verdict = "blocked"
            elif base_entry.kind != cand_entry.kind or base_entry.git_mode() != cand_entry.git_mode():
                rule = "R-TYPE-MODE"
                detail = (
                    f"类型或模式变化（{change_desc}）："
                    f"{base_entry.kind}/{base_entry.git_mode()} -> {cand_entry.kind}/{cand_entry.git_mode()}"
                )
                category = None
                verdict = "blocked"
            else:
                projection = _match_projection(path, allowedManifest.projections)
                if projection is None:
                    rule = "R-NOT-ALLOWED"
                    detail = "变更路径不在允许投影清单"
                    category = None
                    verdict = "blocked"
                else:
                    ok, why = projection.validate(allowedManifest.project)
                    if not ok:
                        rule = "R-PROJECTION-INVALID"
                        detail = f"允许投影无效：{why}"
                        category = projection.category
                        verdict = "blocked"
                    else:
                        rule = "R-PROJECTION-OK"
                        detail = (
                            f"符合允许投影（scope={projection.scope}，category={projection.category}，"
                            f"来源={projection.source}，版本={projection.version}，已审阅）"
                        )
                        category = projection.category
                        verdict = "allowed"
            if conf_hit is not None:
                rule = "R-CONF-VIOLATION"
                detail = "命中保密/项目隔离规则（值已隐去，详见 confidential）"
                verdict = "blocked"
            findings.append(
                ContractFinding(
                    path=path,
                    change="modified",
                    verdict=verdict,
                    rule=rule,
                    category=category,
                    detail=detail,
                    baseline_oid=base_oid,
                    target_oid=cand_oid,
                    entry_kind=cand_entry.kind,
                    entry_mode=cand_entry.git_mode(),
                    baseline_kind=base_entry.kind,
                    baseline_mode=base_entry.git_mode(),
                )
            )
            continue

        if base_entry is None and cand_entry is not None:
            # New path.
            if cand_oid in baseline_excluded_oids and baseline_excluded_oids[cand_oid] != path:
                original = baseline_excluded_oids[cand_oid]
                rule = "R-EXCL-RENAMED"
                detail = (
                    f"新增路径含与基线排除件 {original} 相同内容（改名/复制，"
                    f"扩展名不豁免，{cand_excl[0] if cand_excl else 'excluded'}）"
                )
                category = cand_excl[0] if cand_excl else "process-material"
                verdict = "blocked"
            elif cand_excl is not None:
                rule = "R-EXCL-NEW"
                detail = f"新增排除类过程材料（{cand_excl[0]}：{cand_excl[1]}）"
                category = cand_excl[0]
                verdict = "blocked"
            elif path in declared_retained_bad:
                rule = "R-SELF-CLAIMED"
                detail = "候选自认存量但固定基线无同路径条目"
                category = None
                verdict = "blocked"
            else:
                projection = _match_projection(path, allowedManifest.projections)
                if projection is None:
                    rule = "R-NOT-ALLOWED"
                    detail = "新增路径不在允许投影清单"
                    category = None
                    verdict = "blocked"
                else:
                    ok, why = projection.validate(allowedManifest.project)
                    if not ok:
                        rule = "R-PROJECTION-INVALID"
                        detail = f"允许投影无效：{why}"
                        category = projection.category
                        verdict = "blocked"
                    else:
                        rule = "R-PROJECTION-OK"
                        detail = (
                            f"符合允许投影（scope={projection.scope}，category={projection.category}，"
                            f"来源={projection.source}，版本={projection.version}，已审阅）"
                        )
                        category = projection.category
                        verdict = "allowed"
            if conf_hit is not None:
                rule = "R-CONF-VIOLATION"
                detail = "命中保密/项目隔离规则（值已隐去，详见 confidential）"
                verdict = "blocked"
            findings.append(
                ContractFinding(
                    path=path,
                    change="added",
                    verdict=verdict,
                    rule=rule,
                    category=category,
                    detail=detail,
                    target_oid=cand_oid,
                    entry_kind=cand_entry.kind,
                    entry_mode=cand_entry.git_mode(),
                )
            )
            continue

        if base_entry is not None and cand_entry is None:
            authorized = any(
                item.path == path
                and item.content_oid == base_oid
                and bool(item.authorized_by.strip())
                and bool(item.reason.strip())
                for item in allowedManifest.deletion_authorizations
            )
            if authorized:
                rule = "R-DELETE-AUTHORIZED"
                detail = "拟删除原件已有显式删除授权"
                verdict = "allowed"
            else:
                rule = "R-DELETE-UNAUTHORIZED"
                detail = (
                    "基线原件在候选缺失（拟删除）；原件受保护，不得以清理历史为提交前提，"
                    "不自动删除、迁移或改写；无删除授权则阻断"
                )
                verdict = "blocked"
            findings.append(
                ContractFinding(
                    path=path,
                    change="proposed_delete",
                    verdict=verdict,
                    rule=rule,
                    detail=detail,
                    baseline_oid=base_oid,
                    baseline_kind=base_entry.kind,
                    baseline_mode=base_entry.git_mode(),
                )
            )

    findings.sort(key=lambda item: (item.path, item.change, item.rule))
    if evidence_blockers or any(item.verdict == "blocked" for item in findings) or confidential:
        status = "blocked"
    else:
        status = "allowed"
    return _build_report(
        kind,
        mode,
        stage,
        allowedManifest,
        candidateTree,
        binding,
        status,
        findings,
        confidential,
        evidence_gaps,
        evidence_blockers,
        archive_gap,
        computed_target_tree,
    )

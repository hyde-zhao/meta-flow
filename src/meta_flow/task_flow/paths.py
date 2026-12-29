"""Path scope, verify scope derivation and file ownership rules.

Covers MFP-0153 (verify_scope required/derived; out-of-bounds still denied)
and MFP-0155 (rework includes first-round untracked files that belong to the
task; untouched prerequisites, ignored build products and other tasks'
exclusive paths stay isolated).
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from .models import (
    FileChange,
    ProposedWrite,
    TaskState,
    WriteDecision,
    stable_digest,
)


@dataclass
class WriteClassification:
    decisions: tuple[WriteDecision, ...] = ()
    changes: tuple[FileChange, ...] = ()
    unchanged: tuple[str, ...] = ()
    scope_digest: str = ""
    allowed_scopes: tuple[str, ...] = ()
    denied_count: int = 0

    def blocking_reasons(self) -> list:
        return [d.to_blocking_reason() for d in self.decisions if not d.allowed]


def normalize_path(path: str) -> str:
    if path is None:
        raise ValueError("path is required")
    raw = str(path).strip()
    if not raw:
        raise ValueError("empty path")
    if "\x00" in raw:
        raise ValueError("NUL in path")
    raw = raw.replace("\\", "/")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise ValueError("absolute path is not allowed")
    parts: list[str] = []
    for part in raw.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError("parent traversal is not allowed")
        parts.append(part)
    if not parts:
        raise ValueError("path resolves to repository root")
    return "/".join(parts)


def is_safe_relative_path(path: str) -> bool:
    try:
        normalize_path(path)
        return True
    except ValueError:
        return False


def _pattern_to_regex(pattern: str) -> re.Pattern[str]:
    out: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
            continue
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        ch = pattern[i]
        if ch == "*":
            out.append("[^/]*")
        elif ch == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(ch))
        i += 1
    return re.compile("^" + "".join(out) + "$")


def path_matches(path: str, pattern: str) -> bool:
    """Match a repository-relative path against a scope pattern.

    Supports ``**`` (any depth), ``*`` (single segment), directory scopes and
    the special ``.`` scope (repository root, used by verify commands such as
    ``ruff check .``).
    """
    if not pattern:
        return False
    try:
        norm = normalize_path(path)
    except ValueError:
        return False
    pat = str(pattern).strip().replace("\\", "/")
    while pat.startswith("./"):
        pat = pat[2:]
    if pat.startswith("/"):
        return False
    if pat.endswith("/"):
        pat = pat.rstrip("/")
    if not pat:
        return False
    if pat == ".":
        return True
    if pat == "**":
        return True
    if any(c in pat for c in "*?["):
        return bool(_pattern_to_regex(pat).match(norm))
    # plain file or directory scope
    if norm == pat:
        return True
    return norm.startswith(pat + "/")


def path_allowed(path: str, scopes: Iterable[str]) -> bool:
    if not is_safe_relative_path(path):
        return False
    return any(path_matches(path, scope) for scope in scopes if scope)


def path_in_read_only(path: str, read_only_paths: Iterable[str]) -> bool:
    try:
        norm = normalize_path(path)
    except ValueError:
        return False
    for ro in read_only_paths:
        if not ro:
            continue
        if any(c in ro for c in "*?["):
            if path_matches(norm, ro):
                return True
            continue
        try:
            ro_norm = normalize_path(ro.rstrip("/")) if ro.strip() not in ("", ".") else ""
        except ValueError:
            continue
        if not ro_norm:
            # a read-only grant on the repository root would forbid all writes
            continue
        if norm == ro_norm or norm.startswith(ro_norm + "/"):
            return True
    return False


_VERIFY_COMMAND_SUBCOMMANDS = frozenset(
    {
        "run",
        "python",
        "pytest",
        "ruff",
        "check",
        "mf",
        "docs",
        "doctor",
        "uv",
        "pip",
        "npm",
        "npx",
        "node",
        "git",
        "make",
        "sh",
        "bash",
        "-q",
        "--frozen",
        "--quiet",
        "and",
        "or",
        "||",
        "&&",
    }
)


def derive_verify_scope(commands: Sequence[str]) -> tuple[str, ...]:
    """Derive read-only path scopes mentioned by verify/acceptance commands.

    ``ruff check .`` -> ``.``; ``pytest -q tests/test_guard.py`` ->
    ``tests/test_guard.py``.  Used as an actionable suggestion when
    ``verify_scope`` is empty (MFP-0153).
    """
    found: set[str] = set()
    for command in commands or ():
        if not command:
            continue
        text = str(command).replace("&&", " && ").replace("||", " || ").replace(";", " ; ")
        try:
            tokens = shlex.split(text)
        except ValueError:
            tokens = text.split()
        for token in tokens:
            tok = token.strip().strip(",")
            if not tok or tok.startswith("-"):
                continue
            if tok in ("&&", "||", ";", "|"):
                continue
            if "::" in tok:
                tok = tok.split("::", 1)[0]
            if tok.startswith("./"):
                tok = tok[2:]
            if tok == ".":
                found.add(".")
                continue
            if "://" in tok:
                continue
            if "/" in tok:
                candidate = tok.rstrip("/")
                if candidate and not any(c in candidate for c in "*?["):
                    try:
                        found.add(normalize_path(candidate))
                    except ValueError:
                        # keep safe path-like tokens only; drop traversal attempts
                        continue
                elif candidate:
                    found.add(candidate)
                continue
            if tok in ("tests", "src", "docs") and tok not in _VERIFY_COMMAND_SUBCOMMANDS:
                found.add(tok)
    return tuple(sorted(found))


def check_verify_scope(
    task: TaskState,
    stage_scope: Sequence[str],
    *,
    auto_derive: bool = False,
    commands: Sequence[str] | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...], str | None, list[str]]:
    """Resolve verify scope.

    Returns ``(effective_scopes, derived_scopes, blocking_message, warnings)``.
    When verify commands exist and no scope is declared, legacy/manual tasks
    fail closed with an actionable message carrying the derived suggestion.
    With ``auto_derive=True`` the scopes are derived and a warning is kept.
    """
    verify_commands = tuple(commands) if commands is not None else tuple(task.verify_commands)
    scope = tuple(stage_scope) or tuple(task.verify_scope)
    derived = derive_verify_scope(verify_commands)
    warnings: list[str] = []
    if verify_commands and not scope:
        if auto_derive and derived:
            warnings.append(
                "verify_scope_derived_from_commands:" + ",".join(derived)
            )
            return derived, derived, None, warnings
        suggestion = ", ".join(derived) if derived else "(no path found in commands)"
        message = (
            "verify_scope 为空且验收命令包含路径："
            f"{suggestion}；请在建卡/start 前补 verify_scope 或在策略中启用自动推导"
        )
        return (), derived, message, warnings
    return scope, derived, None, warnings


def _default_change_for(write: ProposedWrite, origin_round: int, current_round: int) -> str:
    if write.change in ("added", "modified", "deleted"):
        if write.change == "modified" and not write.tracked and origin_round == current_round:
            return "added"
        return write.change
    return "modified"


def classify_proposed_writes(
    task: TaskState,
    stage_id: str,
    round_no: int,
    proposed_writes: Sequence[ProposedWrite],
    *,
    allowed_scopes: Sequence[str],
    read_only_paths: Sequence[str] = (),
    round_registrations: Sequence[str] = (),
    stage_kind: str = "implement",
    handoff: dict | None = None,
    require_digest: bool = True,
) -> WriteClassification:
    scopes = tuple(allowed_scopes)
    allowed_set = {s for s in scopes if s}
    decisions: list[WriteDecision] = []
    changes: list[FileChange] = []
    unchanged: list[str] = []
    registrations: set[str] = set()
    for reg in round_registrations or ():
        try:
            registrations.add(normalize_path(reg))
        except ValueError:
            continue

    if stage_kind in ("verify", "review") and proposed_writes and not allowed_set:
        # verify/review are read-only unless an explicit write scope exists
        for write in proposed_writes:
            decisions.append(
                WriteDecision(
                    path=write.path,
                    allowed=False,
                    code="READ_ONLY_STAGE",
                    message="verify/review stage is read-only; no write scope declared",
                    rule="stage_read_only",
                    alternative="write evidence through the task bundle process paths",
                    change=write.change,
                    tracked=write.tracked,
                )
            )
        return WriteClassification(
            decisions=tuple(decisions),
            changes=(),
            unchanged=(),
            scope_digest=stable_digest(
                {"task": task.task_id, "stage": stage_id, "round": round_no, "allowed": []}
            ),
            allowed_scopes=(),
            denied_count=len(decisions),
        )

    for write in proposed_writes:
        raw_path = write.path
        try:
            norm = normalize_path(raw_path)
        except ValueError as exc:
            decisions.append(
                WriteDecision(
                    path=raw_path,
                    allowed=False,
                    code="PATH_TRAVERSAL",
                    message=f"unsafe path rejected: {exc}",
                    rule="path_scope_relative",
                    alternative="use a normalized repository-relative path inside allowed_paths",
                    change=write.change,
                    tracked=write.tracked,
                    reason=str(exc),
                )
            )
            continue

        def deny(
            code: str,
            message: str,
            rule: str,
            alternative: str,
            reason: str = "",
            _norm: str = norm,
            _write: ProposedWrite = write,
        ) -> None:
            decisions.append(
                WriteDecision(
                    path=_norm,
                    allowed=False,
                    code=code,
                    message=message,
                    rule=rule,
                    alternative=alternative,
                    change=_write.change,
                    tracked=_write.tracked,
                    digest=_write.digest,
                    previous_digest=_write.previous_digest,
                    reason=reason,
                )
            )

        if write.ignored:
            deny(
                "IGNORED_ARTIFACT",
                "ignored build artifact cannot enter the submission",
                "artifact_isolation",
                "remove build outputs from proposed writes; they stay outside task ownership",
            )
            continue
        transferred = handoff is not None and norm == handoff["path"]
        if transferred and not (
            not write.tracked and write.change == "modified" and write.workspace_path == norm
            and write.owner_task == write.first_created_by_task == handoff["source"]
            and norm in write.first_created_scope and norm in registrations
            and write.registered_round == round_no and write.content_changed
            and write.previous_digest in (None, handoff["digest"])
            and write.digest and write.digest != handoff["digest"]
        ):
            deny("HANDOFF_MISMATCH", "交接要求本轮登记并提交原文件修改", "task_ownership",
                 "核对交接来源、工作区路径和修改摘要")
            continue
        if not transferred and write.owner_task and write.owner_task != task.task_id and write.first_created_by_task != task.task_id:
            deny(
                "OTHER_TASK_EXCLUSIVE",
                f"path is owned by another task: {write.owner_task}",
                "task_ownership",
                "keep the other task's exclusive path isolated; only submit this task's changes",
            )
            continue
        if write.touched_by_other_task or len(write.ambiguous_owners) > 1:
            deny(
                "OWNERSHIP_AMBIGUOUS",
                "ownership is ambiguous across tasks or the path was touched by another task",
                "task_ownership",
                "resolve the owning task before re-submitting; do not guess attribution",
                reason="ambiguous owners",
            )
            continue
        if write.ambiguous_owners and any(o != task.task_id for o in write.ambiguous_owners):
            deny(
                "OWNERSHIP_AMBIGUOUS",
                "path is listed under multiple tasks",
                "task_ownership",
                "resolve the owning task before re-submitting",
            )
            continue
        if path_in_read_only(norm, read_only_paths):
            deny(
                "READ_ONLY_INPUT",
                "read-only required input cannot be modified",
                "read_only_does_not_grant_write",
                "leave the input unchanged; propose a new file inside allowed_paths instead",
            )
            continue
        if not allowed_set:
            deny(
                "NO_WRITE_SCOPE",
                "no allowed_paths scope is declared for this stage",
                "scope_required",
                "declare allowed_paths before dispatch (fail-closed)",
            )
            continue
        if not path_allowed(norm, allowed_set):
            deny(
                "OUT_OF_SCOPE",
                "path is outside allowed_paths",
                "allowed_paths",
                "allowed scopes: " + ", ".join(sorted(allowed_set)),
            )
            continue
        if write.change not in ("added", "modified", "deleted"):
            deny(
                "INVALID_CHANGE",
                f"unsupported change type: {write.change}",
                "change_type",
                "use added/modified/deleted",
            )
            continue

        first_created_scope: tuple[str, ...]
        origin_round: int
        registered_round: int | None
        if write.tracked:
            first_created_scope = tuple(write.first_created_scope)
            origin_round = write.first_created_round if write.first_created_round is not None else round_no
            registered_round = write.registered_round
        elif not transferred and write.first_created_by_task is not None and write.first_created_by_task != task.task_id:
            deny(
                "OTHER_TASK_EXCLUSIVE",
                f"untracked file was first created by task {write.first_created_by_task}",
                "task_ownership",
                "keep other task's creation isolated; do not claim it in this rework",
            )
            continue
        else:
            if transferred or write.first_created_by_task == task.task_id:
                # previously created by this task, possibly in an earlier round
                fcs = tuple(write.first_created_scope)
                if not fcs:
                    if (
                        write.first_created_round is not None
                        and write.first_created_round < round_no
                    ):
                        deny(
                            "OWNERSHIP_SCOPE_UNKNOWN",
                            "first creation scope is unknown for an earlier-round untracked file",
                            "untracked_first_creation_scope",
                            "record first creation scope and round registration; cannot claim by default",
                        )
                        continue
                    fcs = allowed_set
                if not path_allowed(norm, fcs):
                    deny(
                        "FIRST_CREATION_OUT_OF_SCOPE",
                        "path was outside the first creation scope",
                        "untracked_first_creation_scope",
                        "first creation scope: " + ", ".join(sorted(fcs)),
                    )
                    continue
                if not path_allowed(norm, allowed_set):
                    deny(
                        "OUT_OF_SCOPE",
                        "path is outside the current round allowed_paths",
                        "allowed_paths",
                        "allowed scopes: " + ", ".join(sorted(allowed_set)),
                    )
                    continue
                registered = (
                    write.registered_round is not None
                    or norm in registrations
                )
                if not registered:
                    deny(
                        "UNTRACKED_UNREGISTERED",
                        "untracked path is not registered in any round",
                        "untracked_round_registration",
                        "register the path in this round's file list with its scope",
                    )
                    continue
                if write.registered_scope and not path_allowed(norm, write.registered_scope):
                    deny(
                        "REGISTRATION_OUT_OF_SCOPE",
                        "round registration scope does not cover the path",
                        "untracked_round_registration",
                        "registration scope: "
                        + ", ".join(sorted(write.registered_scope)),
                    )
                    continue
                first_created_scope = fcs
                origin_round = (
                    write.first_created_round if write.first_created_round is not None else round_no
                )
                registered_round = (
                    write.registered_round if write.registered_round is not None else round_no
                )
            elif write.first_created_by_task is None:
                # first creation this round: path must be registered now
                if write.registered_round is None and norm not in registrations:
                    deny(
                        "UNTRACKED_UNREGISTERED",
                        "new untracked path is not in this round's file registration",
                        "untracked_round_registration",
                        "list the path in the round file registration with its scope",
                    )
                    continue
                if write.registered_scope and not path_allowed(norm, write.registered_scope):
                    deny(
                        "REGISTRATION_OUT_OF_SCOPE",
                        "round registration scope does not cover the path",
                        "untracked_round_registration",
                        "registration scope: "
                        + ", ".join(sorted(write.registered_scope)),
                    )
                    continue
                first_created_scope = allowed_set
                origin_round = round_no
                registered_round = write.registered_round if write.registered_round is not None else round_no
            else:
                deny(
                    "OWNERSHIP_AMBIGUOUS",
                    "untracked file ownership cannot be established",
                    "task_ownership",
                    "establish first creation scope and round registration",
                )
                continue
            if origin_round > round_no:
                deny(
                    "INVALID_ROUND",
                    "first creation round is in the future",
                    "round_attribution",
                    "correct the round attribution",
                )
                continue
            if origin_round < round_no and not write.tracked:
                # still requires current-round scope check above; good
                pass

        change = "modified" if transferred else _default_change_for(write, origin_round, round_no)
        digest = write.digest
        previous_digest = handoff["digest"] if transferred else write.previous_digest
        if write.change == "deleted" and digest is None:
            digest = "deleted"
        if require_digest and change != "deleted" and not digest:
            deny(
                "DIGEST_MISSING",
                "content digest is required to prove the change",
                "content_digest_required",
                "provide the content digest of the file version",
            )
            continue
        unchanged_content = (
            not write.content_changed
            or (
                digest is not None
                and previous_digest is not None
                and digest == previous_digest
            )
        )
        if unchanged_content and change != "deleted":
            unchanged.append(norm)
            decisions.append(
                WriteDecision(
                    path=norm,
                    allowed=True,
                    code="UNCHANGED",
                    message="content unchanged; omitted from the change list",
                    rule="provable_content_change",
                    change=change,
                    tracked=write.tracked,
                    included_in_change_list=False,
                    origin_round=origin_round,
                    digest=digest,
                    previous_digest=previous_digest,
                    reason="content unchanged",
                )
            )
            continue
        change_record = FileChange(
            path=norm,
            workspace_path=write.workspace_path,
            change=change,
            origin_round=origin_round,
            current_round=round_no,
            digest=digest or "",
            previous_digest=previous_digest,
            tracked=write.tracked,
            scope=tuple(allowed_set),
            first_created_scope=tuple(first_created_scope),
            registered_round=registered_round,
        )
        changes.append(change_record)
        decisions.append(
            WriteDecision(
                path=norm,
                allowed=True,
                code="ALLOWED",
                message="write allowed within task scope",
                rule="allowed_paths",
                change=change,
                tracked=write.tracked,
                included_in_change_list=True,
                origin_round=origin_round,
                digest=digest,
                previous_digest=previous_digest,
                reason=(
                    "untracked owned by task, included in rework"
                    if (not write.tracked and origin_round < round_no)
                    else "tracked change"
                    if write.tracked
                    else "untracked first-round creation"
                ),
            )
        )

    scope_digest = stable_digest(
        {
            "project": task.project,
            "task": task.task_id,
            "stage": stage_id,
            "round": round_no,
            "allowed": sorted(allowed_set),
            "registrations": sorted(registrations),
            "changes": [(c.path, c.change, c.digest, c.origin_round) for c in changes],
        }
    )
    denied = sum(1 for d in decisions if not d.allowed)
    return WriteClassification(
        decisions=tuple(decisions),
        changes=tuple(changes),
        unchanged=tuple(unchanged),
        scope_digest=scope_digest,
        allowed_scopes=tuple(sorted(allowed_set)),
        denied_count=denied,
    )


def effective_allowed_scopes(task: TaskState, stage_id: str | None = None) -> tuple[str, ...]:
    stage = task.stage_state(stage_id)
    if stage is not None and stage.allowed_paths:
        return tuple(stage.allowed_paths)
    if task.allowed_paths:
        return tuple(task.allowed_paths)
    return ()

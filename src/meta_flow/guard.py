"""PreToolUse 守卫：在 Claude Code 工具层拦截越界 Read/Write/Edit/Bash。"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from . import identity, roles
from .workspace import detect_role, find_workspace_root, resolve_contract

HOOK_COMMAND = "mf hook pretool"
HOOK_MATCHER = "Read|Write|Edit|MultiEdit|NotebookEdit|Grep|Glob|Bash"
PATH_KEYS = ("file_path", "path", "notebook_path")
WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
READ_TOOLS = {"Read", "Grep", "Glob"}

# Bash 路径策略（BUG-0014）：识别常见读写命令、重定向与运行时目录
BASH_READ_COMMANDS = {
    "cat",
    "head",
    "tail",
    "less",
    "more",
    "grep",
    "egrep",
    "fgrep",
    "rg",
    "awk",
    "sed",
    "cut",
    "sort",
    "uniq",
    "wc",
    "strings",
    "xxd",
    "od",
    "md5sum",
    "sha1sum",
    "sha256sum",
    "stat",
    "file",
}
BASH_WRITE_COMMANDS = {
    "tee",
    "cp",
    "mv",
    "rm",
    "ln",
    "touch",
    "mkdir",
    "rmdir",
    "truncate",
    "chmod",
    "chown",
    "dd",
    "install",
    "rsync",
}
BASH_WRITE_OPS = {">", ">>", ">|", "&>", "&>>"}
BASH_RUNTIME_PARTS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "dist",
    "build",
}


def _runtime_part(part: str) -> bool:
    """运行时/构建目录：清理或写入不视为源码越界（MFP-0030）。"""
    return part in BASH_RUNTIME_PARTS or part.endswith(".egg-info")


# R3-P4-T012/PROC-R08：`.impl-wt` 是旧实现工作副本目录；不得作为读取/写入
# 白名单或扩大边界。即使任务 allowed_paths 显式包含，也 fail-closed。
IMPL_WT_PART = ".impl-wt"


def _impl_wt_path(path: Path) -> bool:
    return IMPL_WT_PART in path.parts
BASH_SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
MAX_SHELL_DEPTH = 4
PROCESS_SUBST_RE = re.compile(r"[<>]\(([^()]*)\)")
SECOND_EVAL_RE = re.compile(r"(^|[\s;&|])(?:eval|source)\b|(^|[\s;&|])\.\s")
PROCESS_WRITE_NAMES = {"dev-record.md", "handoff.md", "review.md", "review-handoff.md"}


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _deny(reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": f"Meta Flow 边界: {reason}",
        }
    }


def _glob_regex(pattern: str) -> re.Pattern[str]:
    raw = pattern.replace("\\", "/").strip()
    while raw.startswith("./"):
        raw = raw[2:]
    parts = ["^"]
    index = 0
    while index < len(raw):
        char = raw[index]
        if char == "*":
            if index + 1 < len(raw) and raw[index + 1] == "*":
                parts.append(".*")
                index += 2
            else:
                parts.append("[^/]*")
                index += 1
        elif char == "?":
            parts.append("[^/]")
            index += 1
        else:
            parts.append(re.escape(char))
            index += 1
    parts.append("$")
    return re.compile("".join(parts))


def _matches(path: str, patterns: list[str], *, base: Path | None = None) -> bool:
    """GUARD-R01：文件与目录（带或不带尾斜杠）与绝对路径条目归一化匹配。"""
    normalized = str(path).replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    for pattern in patterns:
        raw = str(pattern).replace("\\", "/").strip()
        while raw.startswith("./"):
            raw = raw[2:]
        if not raw:
            continue
        candidate = Path(raw).expanduser()
        if candidate.is_absolute():
            if base is None:
                continue
            try:
                raw = candidate.resolve().relative_to(Path(base).resolve()).as_posix()
            except (ValueError, OSError):
                continue
        if _glob_regex(raw).match(normalized):
            return True
        if not any(char in raw for char in "*?["):
            prefix = raw.rstrip("/")
            if prefix and (normalized == prefix or normalized.startswith(prefix + "/")):
                return True
    return False

def _load_yaml(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (yaml.YAMLError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def _global_home() -> Path:
    """全局 ~/.meta-flow（测试可用 META_FLOW_HOME 覆盖）。"""
    raw = os.environ.get("META_FLOW_HOME")
    if raw:
        return Path(raw).expanduser().resolve()
    return (Path.home() / ".meta-flow").resolve()


def _role_project_identity(
    role: str,
    role_root: Path | None,
    cwd: Path,
    session_id: str | None,
) -> dict[str, Any] | None:
    """ROLE-R03/R04：当前角色所属项目身份（锚点优先，其次安装/工作区记录）。"""
    anchor = roles.read_anchor(cwd, session_id)
    if anchor is not None:
        ident = roles._anchor_identity(anchor)
        if ident and ident.get("project_id"):
            return ident
    if role_root is not None:
        ident = identity.install_identity(role_root) or identity.workspace_identity(
            role_root
        )
        if ident is not None:
            return ident
    return identity.workspace_identity(cwd)


def _anchor_identity_error(cwd: Path, session_id: str | None) -> str | None:
    """锚点 project_id 与 cwd 工作区身份不一致 → guard fail-closed（ROLE-R04）。"""
    anchor = roles.read_anchor(cwd, session_id)
    if anchor is None:
        return None
    anchor_identity = roles._anchor_identity(anchor)
    cwd_identity = identity.workspace_identity(cwd)
    mismatch = identity.project_mismatch(anchor_identity, cwd_identity)
    if mismatch is not None:
        return f"{mismatch}；guard fail-closed（不得按 cwd 静默切换项目）"
    return None


def _global_home_write_error(
    path: Path,
    *,
    role: str,
    project_id: str | None,
    project_kind: str | None,
) -> str | None:
    """ROLE-R06：~/.meta-flow 全局边界（仅 meta-flow maintainer 可写管理文件）。"""
    home = _global_home()
    try:
        relative = path.relative_to(home)
    except ValueError:
        return None
    parts = relative.parts
    pid = str(project_id or "").strip()
    if pid == identity.PENDING:
        pid = ""
    own_mfp = (
        len(parts) >= 3
        and parts[0] == "improvements"
        and parts[1] in {"inbox", "drafts"}
        and bool(pid)
        and parts[2] == pid
    )
    if role == "maintainer" and project_kind == "meta-flow":
        return None
    if own_mfp:
        return None
    if role == "maintainer" and project_kind == "production":
        own_archive = (
            len(parts) >= 3
            and parts[0] == "improvements"
            and parts[1] == "archive"
            and bool(pid)
            and parts[2] == pid
        )
        if own_archive:
            return None
        return (
            "生产 maintainer 只能写自己项目的 MFP（improvements/inbox|drafts|archive/"
            f"{pid or '<project>'}）；"
            "manifest.yaml/templates/agents/schemas/source/patch/VERSION 仅 meta-flow "
            "maintainer 可写"
        )
    if role in {"manager", "designer", "worker"}:
        return (
            "~/.meta-flow 全局模板/agents/schemas/source/patch/VERSION 仅 meta-flow "
            "maintainer 可写；"
            f"该项目 MFP 只能写 improvements/inbox|drafts/{pid or '<project>'}"
        )
    return "当前角色不能写 ~/.meta-flow"


def _maintainer_project_isolation_error(
    path: Path,
    role: str,
    project_kind: str | None,
    own_project_id: str | None,
) -> str | None:
    """ROLE-R04/R05：maintainer 不得跨项目直写。

    - 生产 maintainer 只能维护本项目：写其他项目 contract/交付库一律 deny；
      目标身份缺失/未回填时 fail-closed（不能证明属于本项目就不放行）。
    - meta-flow maintainer 不写生产项目业务文件（仅 MFP 归档/审计只读）。
    """
    if role != "maintainer" or path.is_relative_to(_global_home()):
        return None
    target = identity.identity_for_path(path)
    if target is None:
        return None
    target_kind = str(target.get("project_kind") or "")
    target_pid = str(target.get("project_id") or "").strip()
    own_pid = str(own_project_id or "").strip()
    if project_kind == "production":
        if not target_pid or target_pid == identity.PENDING or target_pid != own_pid:
            return (
                "生产 maintainer 只能维护本项目"
                f"（project_id={own_pid or '-'}）的 contract/交付库；"
                f"目标 project_id={target_pid or '-'} 属于其他项目/未回填，"
                "跨项目写入 fail-closed（ROLE-R04/R05）"
            )
        return None
    if (
        project_kind == "meta-flow"
        and target_kind == "production"
        and target_pid
        and target_pid != own_pid
    ):
        return (
            "meta-flow maintainer 不写生产项目业务文件（仅 MFP 归档/审计只读）: "
            f"{target_pid}"
        )
    return None


def _maintainer_read_isolation_error(
    path: Path,
    role: str,
    project_kind: str | None,
    own_project_id: str | None,
) -> str | None:
    """ROLE-R04/R05 读侧：生产 maintainer 不得读其他项目文件。

    - meta-flow 项目文件一律拒绝（含源码/workspace/contract）；
    - 其他项目的 contract/交付库同样拒绝，只允许本项目与全局模板/agent。
    """
    if role != "maintainer" or path.is_relative_to(_global_home()):
        return None
    if project_kind != "production":
        return None
    target = identity.identity_for_path(path)
    if target is None:
        return None
    target_kind = str(target.get("project_kind") or "")
    target_pid = str(target.get("project_id") or "").strip()
    own_pid = str(own_project_id or "").strip()
    if target_kind == "meta-flow":
        return (
            "生产 maintainer 不得读写 meta-flow 项目文件"
            f"（目标 project_id={target_pid or '-'}）"
        )
    if target_pid and target_pid != own_pid:
        return (
            "生产 maintainer 只能读本项目"
            f"（project_id={own_pid or '-'}）的 contract/交付库；"
            f"目标 project_id={target_pid} 属于其他项目，跨项目读取 fail-closed"
            "（ROLE-R04/R05）"
        )
    return None


def _production_mfp_write_error(
    path: Path, role: str, project_kind: str | None
) -> str | None:
    """ROLE-R20：生产项目 manager/designer/worker 不写生产 contract 的 MFP 正文。"""
    if role not in {"manager", "designer", "worker"}:
        return None
    target = identity.identity_for_path(path)
    if target is None or str(target.get("project_kind") or "") != "production":
        return None
    raw_contract = target.get("contract_dir") or target.get("install_dir")
    if not raw_contract:
        return None
    contract_root = Path(str(raw_contract)).expanduser().resolve()
    try:
        relative = path.resolve().relative_to(contract_root).as_posix()
    except (ValueError, OSError):
        return None
    name = Path(relative).name
    if (
        relative.startswith("improvements/")
        and name.startswith("MFP-")
        and name.endswith(".yaml")
    ):
        return (
            "生产项目 MFP 正文不得写生产 contract（ROLE-R20）："
            f"{relative}；请写 ~/.meta-flow/improvements/inbox|drafts/<project_id>/"
        )
    return None


def _cross_project_write_error(
    path: Path, role: str, project_id: str | None
) -> str | None:
    """ROLE-R04：当前角色写其它 project_id 的文件拒绝（不含 maintainer root）。"""
    if role == "maintainer":
        return None
    pid = str(project_id or "").strip()
    if not pid or pid == identity.PENDING:
        return None
    target = identity.identity_for_path(path)
    if target is None:
        return None
    target_pid = str(target.get("project_id") or "").strip()
    if not target_pid or target_pid == identity.PENDING:
        return None
    if target_pid != pid:
        return (
            f"project mismatch: 当前项目 {pid} 不能写项目 {target_pid} 的文件；"
            "跨项目写入 fail-closed（ROLE-R04）"
        )
    return None


def _resolve_role(cwd: Path, session_id: str | None = None) -> tuple[str, Path | None]:
    """解析 effective role：会话锚点 > 显式 MF_ROLE（受控）> 目录推导。

    T033 A1：锚点由 SessionStart/TTY 用户切换写入，用来抵御 cwd 漂移；
    ``MF_ROLE=designer`` 不得由 worker/manager 会话通过环境变量伪造，
    只有目录/锚点本身是 designer 时才生效（fail-closed）。
    """
    detected_role, detected_root = detect_role(cwd)
    anchor = roles.read_anchor(cwd, session_id)
    if anchor is not None:
        return anchor["role"], anchor["root"]
    env_role = roles.normalize_role(os.environ.get("MF_ROLE"))
    if env_role:
        if env_role == detected_role:
            return env_role, detected_root
        if env_role == "designer":
            # designer 必须来自目录安装或锚点，环境变量不能提权
            pass
        elif env_role in {"worker", "maintainer"}:
            # 显式降权/维护角色：保持原有语义，但 root 只在与目录一致时绑定
            return env_role, None
        elif env_role == "manager":
            # manager 只允许与目录推导一致，避免 worker 会话借 MF_ROLE 提权
            pass
    if detected_role != "unbound":
        return detected_role, detected_root
    return "unbound", None


def _bash_tokens(command: str) -> list[str]:
    try:
        return shlex.split(command, posix=True)
    except ValueError:
        return command.split()


def _resolve_token_path(token: str, base: Path) -> Path:
    cleaned = os.path.expandvars(token.strip("'\""))
    candidate = Path(cleaned).expanduser()
    return candidate.resolve() if candidate.is_absolute() else (base / candidate).resolve()


def _unresolved_path(raw: str) -> bool:
    # GUARD-R03：$? 是只读校验语法（echo rc=$?），不构成动态路径；其余变量与命令替换仍不可静态解析。
    text = str(raw).replace("$?", "")
    return "$" in text or "`" in text or "$(" in text


def _nested_shell_parts(tokens: list[str], index: int) -> tuple[str, int] | None:
    name = Path(tokens[index].strip("'\"")).name
    if name not in BASH_SHELLS:
        return None
    cursor = index + 1
    while cursor < len(tokens) - 1:
        option = tokens[cursor]
        if option == "--":
            cursor += 1
            continue
        if option in {"-c"} or re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", option):
            return tokens[cursor + 1], cursor + 2
        if not option.startswith("-"):
            return None
        cursor += 1
    return None


def _bash_extract(
    command: str,
    cwd: Path,
    *,
    depth: int = 0,
    seen: set[str] | None = None,
) -> tuple[list[Path], set[Path], bool]:
    """从 Bash 命令提取路径/写目标；展开变量并递归解析 sh -c/bash -c。

    返回 (paths, writes, unsafe)。无法安全解析的变量/命令替换/嵌套过深置
    unsafe，由 _bash_decision 对涉及路径的 worker 读写保守拒绝。
    """
    if seen is None:
        seen = set()
    if depth > MAX_SHELL_DEPTH or command in seen:
        return [], set(), True
    seen.add(command)
    tokens = _bash_tokens(command)
    paths: list[Path] = []
    writes: set[Path] = set()
    unsafe = False
    base = cwd

    # R13：进程替换 <(...) / >(...) 内部命令会实际执行，递归解析；
    # 与 eval/source/. 组合属于二次求值，无法静态确认时保守标记 unsafe。
    if "<(" in command or ">(" in command:
        if SECOND_EVAL_RE.search(command):
            unsafe = True
        for match in PROCESS_SUBST_RE.finditer(command):
            inner = match.group(1).strip()
            if not inner:
                unsafe = True
                continue
            inner_paths, inner_writes, inner_unsafe = _bash_extract(
                inner, base, depth=depth + 1, seen=seen
            )
            paths.extend(inner_paths)
            writes.update(inner_writes)
            unsafe = unsafe or inner_unsafe

    index = 0
    expect_command = True
    assigned_vars: set[str] = set()
    while index < len(tokens):
        token = tokens[index]
        if token in {"&&", ";", "||", "|", "&"}:
            expect_command = True
            index += 1
            continue
        if expect_command and Path(token.strip("'\"")).name in {
            "sudo",
            "env",
            "command",
            "builtin",
            "nohup",
            "time",
            "nice",
            "stdbuf",
        }:
            index += 1
            continue
        if expect_command and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", token):
            assigned_vars.add(token.split("=", 1)[0])
            index += 1
            continue
        if expect_command and (token == "eval" or Path(token.strip("'\"")).name == "eval"):
            # eval 对剩余参数二次求值；递归解析其命令文本
            nested_command = " ".join(tokens[index + 1 :]).strip()
            if not nested_command:
                unsafe = True
            else:
                nested_paths, nested_writes, nested_unsafe = _bash_extract(
                    nested_command, base, depth=depth + 1, seen=seen
                )
                paths.extend(nested_paths)
                writes.update(nested_writes)
                unsafe = unsafe or nested_unsafe
            index = len(tokens)
            continue
        if expect_command and token in {"source", "."}:
            # source/. 执行目标脚本；进程替换组合已在上方标记 unsafe；
            # 普通文件路径沿用后续路径策略校验。
            if "<(" in command or ">(" in command:
                unsafe = True
            expect_command = False
            index += 1
            continue
        nested = _nested_shell_parts(tokens, index) if expect_command else None
        if nested is not None:
            nested_command, next_index = nested
            nested_paths, nested_writes, nested_unsafe = _bash_extract(
                nested_command, base, depth=depth + 1, seen=seen
            )
            paths.extend(nested_paths)
            writes.update(nested_writes)
            unsafe = unsafe or nested_unsafe
            expect_command = False
            index = next_index
            continue
        if expect_command and token == "cd" and index + 1 < len(tokens):
            raw = os.path.expandvars(tokens[index + 1].strip("'\""))
            if _unresolved_path(raw):
                unsafe = True
            else:
                base = _resolve_token_path(raw, base)
                # M1a：cd 目标也纳入作用域校验，防止借 cd 逃逸路径检查
                paths.append(base)
            expect_command = False
            index += 2
            continue
        if token in BASH_WRITE_OPS or re.fullmatch(r"\d?>>?", token):
            if index + 1 < len(tokens):
                raw = os.path.expandvars(tokens[index + 1].strip("'\""))
                if _unresolved_path(raw):
                    unsafe = True
                else:
                    target = _resolve_token_path(raw, base)
                    paths.append(target)
                    writes.add(target)
                index += 2
                continue
        name = Path(token.strip("'\"")).name
        if name in BASH_WRITE_COMMANDS:
            cursor = index + 1
            while cursor < len(tokens) and tokens[cursor] not in {"&&", ";", "||", "|"}:
                candidate = tokens[cursor]
                if not candidate.startswith("-") and candidate not in BASH_WRITE_OPS:
                    raw = os.path.expandvars(candidate.strip("'\""))
                    if _unresolved_path(raw):
                        unsafe = True
                    else:
                        target = _resolve_token_path(raw, base)
                        paths.append(target)
                        writes.add(target)
                cursor += 1
        cleaned = token.strip("'\"")
        if "=" in cleaned and cleaned.startswith("--"):
            cleaned = cleaned.split("=", 1)[1]
        if cleaned and not cleaned.startswith("-") and cleaned not in {
            "&&",
            ";",
            "||",
            "|",
            "&",
        }:
            if not cleaned.startswith(("http://", "https://", "git@")):
                expanded = os.path.expandvars(cleaned)
                if _unresolved_path(expanded):
                    unsafe = True
                candidate = Path(expanded).expanduser()
                if "/" in expanded or candidate.is_absolute():
                    paths.append(_resolve_token_path(expanded, base))
        if expect_command:
            expect_command = False
        index += 1
    # 嵌入命令字符串的绝对路径（如 python -c / heredoc 中的 open('/path')）
    for match in re.finditer(r"(?<![\w.-])(/[^\s'\"`;|&<>]+)", command):
        raw = os.path.expandvars(match.group(1))
        if _unresolved_path(raw):
            unsafe = True
            continue
        paths.append(Path(raw).expanduser().resolve())
    # 引号内的相对路径（heredoc/python 写入等），保守纳入写路径策略
    for match in re.finditer(r"""['"]([^'"\n]+)['"]""", command):
        raw = match.group(1).strip()
        if not raw or raw.startswith(("http://", "https://", "git@")):
            continue
        if (
            "/" in raw
            or raw.startswith(".")
            or re.fullmatch(r"[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,5}", raw)
        ):
            expanded = os.path.expandvars(raw)
            if _unresolved_path(expanded):
                unsafe = True
                continue
            paths.append(_resolve_token_path(expanded, cwd))
    if _unresolved_path(command) and ("/" in command or "$(" in command or "`" in command):
        # 命令替换/反引号可能构造受保护路径；无法静态解析时保守标记
        if "$(" in command or "`" in command:
            unsafe = True
    for var in assigned_vars:
        if re.search(rf"\$\{{{re.escape(var)}\}}|\${re.escape(var)}\b", command):
            # 环境变量赋值后的引用可能改变路径语义，静态无法确认时保守标记
            unsafe = True
    deduped: list[Path] = []
    seen_paths: set[str] = set()
    for path in paths:
        key = str(path)
        if key in seen_paths:
            continue
        seen_paths.add(key)
        deduped.append(path)
    return deduped, writes, unsafe


def _bash_read_like(command: str) -> bool:
    names = {Path(token.strip("'\"")).name for token in _bash_tokens(command)}
    return bool(names & BASH_READ_COMMANDS)


def _has_redirect_write(command: str) -> bool:
    """检测写文件重定向；``2>&1``/``>&2``/``2>/dev/null`` 不算写。"""
    for match in re.finditer(r"\d?>>?", command):
        tail = command[match.end() :].lstrip()
        if tail.startswith("&"):
            continue
        if tail.startswith("/dev/null"):
            continue
        if tail[:1].isdigit() and command[match.start() : match.end()].startswith(">"):
            continue
        return True
    return False


def _bash_write_heuristic(command: str) -> bool:
    if _has_redirect_write(command):
        return True
    if re.search(r"(open\(|write_text|\.write\(|--output|--out\b|tee\b)", command):
        return True
    names = {Path(token.strip("'\"")).name for token in _bash_tokens(command)}
    if names & BASH_WRITE_COMMANDS:
        return True
    if "sed" in names and any(token in {"-i", "--in-place"} for token in _bash_tokens(command)):
        return True
    return False


def _contract_process_write(relative: str) -> bool:
    posix = "/" + relative.replace("\\", "/")
    if "/tasks/" not in posix:
        return False
    if "/evidence/" in posix or posix.endswith("/evidence"):
        return True
    return Path(relative).name in PROCESS_WRITE_NAMES


def _local_mfp_write(relative: str) -> bool:
    parts = relative.replace("\\", "/").split("/")
    return (
        len(parts) == 3
        and parts[0] == ".meta-flow"
        and parts[1] == "improvements"
        and parts[2].startswith("MFP-")
        and parts[2].endswith(".yaml")
    )


def _delivery_write_allowed(
    relative: str, tasks: list[dict[str, Any]], base: Path | None = None
) -> bool:
    parts = relative.replace("\\", "/").split("/")
    if any(_runtime_part(part) for part in parts):
        return True
    if _local_mfp_write(relative):
        return True
    if relative.startswith(".meta-flow/"):
        for task in tasks:
            task_id = str(task.get("id") or "")
            if relative in {
                f".meta-flow/dev-records/{task_id}.md",
                f".meta-flow/handoffs/{task_id}.md",
            }:
                return True
        return False
    for task in tasks:
        stage = _task_current_stage(task)
        if stage is not None:
            if _stage_readonly(stage):
                continue
            patterns = _stage_allowed_paths(stage)
        else:
            patterns = [str(item) for item in task.get("allowed_paths") or []]
        if _matches(relative, patterns, base=base):
            return True
    return False


def _delivery_read_allowed(
    relative: str,
    tasks: list[dict[str, Any]],
    *,
    base: Path | None = None,
    session_id: str | None = None,
) -> bool:
    """R3-P4-T012：worker 交付库读取只认当前任务的 allowed_paths/review_scope。

    之前交付库读取一律 allow，导致 review 任务可读 scope 外小文件；这里改为
    与任务授权一致，review_scope 只来自当前任务（继承目标 allowed_paths）。
    """
    for task in _current_tasks(tasks, session_id):
        stage = _task_current_stage(task)
        if stage is not None:
            if _stage_readonly(stage):
                paths = _stage_scope_paths(task, stage)
            else:
                paths = _stage_allowed_paths(stage)
                paths.extend(_review_scope_paths(task, None))
        else:
            paths = [str(item) for item in task.get("allowed_paths") or []]
            paths.extend(_review_scope_paths(task, None))
        if _matches(relative, paths, base=base):
            return True
    return False


def _path_under_known_delivery(path: Path, workspace_root: Path | None) -> bool:
    if workspace_root is None:
        return False
    local = _load_yaml(workspace_root / ".meta-flow" / "workspace.yaml")
    for item in local.get("subprojects") or []:
        sub = (workspace_root / str(item.get("path") or "")).resolve()
        if path == sub or sub in path.parents:
            return True
    return False


def _read_segment_requested(tool_input: dict[str, Any]) -> bool:
    """Read 是否使用 offset 与 limit 分段（GUARD-R06）。"""
    return isinstance(tool_input.get("offset"), int) or isinstance(
        tool_input.get("limit"), int
    )


def _read_segment_error(
    path: Path, tool_input: dict[str, Any], *, size: int
) -> str | None:
    """GUARD-R06：Read 分段参数校验；非法区间或超段拒绝。"""
    offset = tool_input.get("offset")
    limit = tool_input.get("limit")
    if offset is None and limit is None:
        return None
    if offset is not None and (
        not isinstance(offset, int) or isinstance(offset, bool) or offset < 0
    ):
        return f"Read offset 必须是非负整数: {offset!r}"
    if limit is not None and (
        not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0
    ):
        return f"Read limit 必须是正整数: {limit!r}"
    if offset is not None and size < offset:
        return f"Read offset {offset} 超出文件大小 {size}；请用合法区间分段读取"
    return None


def _read_budget(contract: Path, role: str) -> int:
    policy_data = _load_yaml(contract / "policies" / "CONTEXT-POLICY.yaml")
    budget = ((policy_data.get("roles") or {}).get(role) or {}).get("budget") or {}
    default = 131072 if role in {"manager", "designer"} else 65536
    return int(budget.get("bytes") or default)


def _sanitize_command(command: str) -> str:
    """审计命令前脱敏常见凭据；只记录截断后的命令文本（R11）。"""
    redacted = re.sub(r"(?i)(bearer\s+)(\S+)", r"\1***", command)
    redacted = re.sub(
        r"(?i)((?:token|secret|password|passwd|api[_-]?key|authorization)[=:\s]+)(\S+)",
        r"\1***",
        redacted,
    )
    return redacted[:500]


def _task_summary_for_hint(
    contract: Path, role_root: Path | None
) -> tuple[str, str, str, str]:
    delivery = _worker_delivery(role_root)
    tasks = _active_tasks(contract, delivery) if delivery else []
    if not tasks:
        return "无", "-", "-", "-"
    task = tasks[0]
    lease = str((task.get("lease") or {}).get("expires_at") or "-")
    comma = ","
    allowed = comma.join(str(item) for item in task.get("allowed_paths") or []) or "-"
    scope = comma.join(_review_scope_paths(task, contract)) or "-"
    return str(task.get("id") or "-"), lease, allowed, scope

def _worker_hint(
    contract: Path, role_root: Path | None, *, target: str | None = None
) -> str:
    task_id, lease, allowed, scope = _task_summary_for_hint(contract, role_root)
    target = target or "-"
    return (
        f"[role=worker task={task_id} lease={lease} allowed={allowed} "
        f"scope={scope} target={target}; "
        "合法通道: mf task show --packet / mf context show|expand；"
        "提交后不可编辑；review NEEDS_REWORK 会自动回流，用 mf task rework <id> 开始；"
        "范围外事项用 needs: acceptance|bug|mfp|chg 标注，manager 另开单，不阻塞返工；"
        "角色切换请在用户终端 mf role --as <role> --reason <原因>；"
        "本地 MFP 用 mf improve new --local 或写 .meta-flow/improvements/MFP-*.yaml]"
    )


def _deny_with_hint(
    reason: str,
    *,
    contract: Path | None,
    role: str,
    role_root: Path | None,
    target: str | None = None,
) -> dict[str, Any]:
    if role == "worker" and contract is not None:
        reason = f"{reason}；{_worker_hint(contract, role_root, target=target)}"
    elif role == "designer":
        reason = (
            f"{reason}；[role=designer；设计区写 architecture/specs/P2；"
            "角色切换请在用户终端运行 mf role --as <role> --reason <原因>]"
        )
    elif role:
        reason = f"{reason}；[role={role}]"
    return _deny(reason)


def _audit_guard(
    contract: Path | None,
    *,
    role: str,
    task: str | None,
    tool: str,
    decision: str,
    path: str | None = None,
    paths: list[str] | None = None,
    reason: str | None = None,
    command: str | None = None,
    parsed: list[str] | None = None,
    unsafe: bool = False,
    project_id: str | None = None,
    offset: int | None = None,
    limit: int | None = None,
    bytes: int | None = None,
) -> None:
    """持久化 guard allow/deny（role/task/path/reason/tool），供查询与审计。"""
    if contract is None:
        return
    try:
        log_path = contract / "state" / "READ-LOG.ndjson"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        record: dict[str, Any] = {
            "ts": _now(),
            "event": "guard",
            "actor": role,
            "role": role,
            "task": task or "无",
            "tool": tool,
            "decision": decision,
            "project_id": project_id,
        }
        if offset is not None:
            record["offset"] = offset
        if limit is not None:
            record["limit"] = limit
        if bytes is not None:
            record["bytes"] = bytes
        if path:
            record["path"] = path
        if paths:
            record["paths"] = paths[:8]
        if reason:
            record["reason"] = reason
        if command is not None:
            record["command"] = _sanitize_command(command)
        if parsed is not None:
            record["parsed_paths"] = parsed[:8]
        if unsafe:
            record["unsafe"] = True
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        return


def _hook_path(payload: dict[str, Any], cwd: Path) -> Path | None:
    tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        return None
    raw = next((tool_input.get(key) for key in PATH_KEYS if tool_input.get(key)), None)
    if raw is None:
        return None
    path = Path(str(raw)).expanduser()
    # BUG-0032：绝对路径同样 resolve，防止 symlink/../ 绕过跨项目隔离判定。
    return (path if path.is_absolute() else cwd / path).resolve()


def _worker_delivery(root: Path | None) -> str | None:
    if root is None:
        return None
    data = _load_yaml(root / "delivery.yaml")
    return str(data.get("id")) if data.get("id") else None


def _task_scope_mode(task: dict[str, Any]) -> str:
    scope = task.get("scope")
    scope = scope if isinstance(scope, dict) else {}
    return str(scope.get("mode") or "single_subproject")


def _task_scope_projects(task: dict[str, Any]) -> list[str]:
    scope = task.get("scope")
    scope = scope if isinstance(scope, dict) else {}
    return [str(item) for item in scope.get("projects") or []]


def _task_scope_operations(task: dict[str, Any]) -> list[str]:
    scope = task.get("scope")
    scope = scope if isinstance(scope, dict) else {}
    return [str(item) for item in scope.get("operations") or []]


# ---------------------------------------------------------------------------
# 任务链（pipeline）阶段感知（R3-P4-T050）
# 写入只认当前阶段 allowed_paths；review/verify 阶段只读；阶段并集不放行。
# ---------------------------------------------------------------------------
PIPELINE_READONLY_STAGE_KINDS = {"review", "verify", "final-review"}


def _task_pipeline(task: dict[str, Any]) -> dict[str, Any] | None:
    raw = task.get("pipeline")
    if not isinstance(raw, dict):
        return None
    stages = raw.get("stages")
    if not isinstance(stages, list) or not stages:
        return None
    return raw


def _task_current_stage(task: dict[str, Any]) -> dict[str, Any] | None:
    pipeline = _task_pipeline(task)
    if pipeline is None:
        return None
    current = str(pipeline.get("current_stage") or "")
    stages = [item for item in pipeline.get("stages") or [] if isinstance(item, dict)]
    for item in stages:
        if str(item.get("id") or "") == current:
            return item
    return stages[0] if stages else None


def _stage_readonly(stage: dict[str, Any] | None) -> bool:
    return str((stage or {}).get("kind") or "") in PIPELINE_READONLY_STAGE_KINDS


def _stage_allowed_paths(stage: dict[str, Any] | None) -> list[str]:
    return [
        str(item) for item in (stage or {}).get("allowed_paths") or [] if str(item)
    ]


def _stage_scope_paths(task: dict[str, Any], stage: dict[str, Any]) -> list[str]:
    """review/verify 阶段可读范围：阶段 review_scope + 之前实现阶段 allowed。"""
    pipeline = _task_pipeline(task)
    if pipeline is None:
        return []
    paths = [str(item) for item in stage.get("review_scope") or [] if str(item)]
    if _stage_readonly(stage):
        stages = [
            item for item in pipeline.get("stages") or [] if isinstance(item, dict)
        ]
        for item in stages:
            if str(item.get("id")) == str(stage.get("id")):
                break
            paths.extend(
                str(one) for one in item.get("allowed_paths") or [] if str(one)
            )
    return list(dict.fromkeys(item for item in paths if item))


def _stage_identity_session(stage: dict[str, Any] | None) -> str:
    """阶段身份会话（R3-P4-T050 M2）：review/verify 只认 independence，
    实现阶段认阶段 lease；缺失返回空串（调用方 fail-closed）。"""
    if stage is None:
        return ""
    if _stage_readonly(stage):
        independence = stage.get("independence")
        independence = independence if isinstance(independence, dict) else {}
        return str(independence.get("session_id") or "").strip()
    lease = stage.get("lease")
    lease = lease if isinstance(lease, dict) else {}
    return str(lease.get("session_id") or "").strip()


def _stage_session_match(stage: dict[str, Any] | None, session_id: str | None) -> bool:
    expected = _stage_identity_session(stage)
    actual = roles.current_session_id(session_id)
    return bool(expected) and bool(actual) and expected == actual


def _task_process_write(
    relative: str, task: dict[str, Any], *, session_id: str | None = None
) -> bool:
    """阶段流程文件写白名单：review/verify 只写评审文件且必须是该阶段评审会话，
    实现写 handoff/dev-record；旧任务无 pipeline 时保持原白名单（M1）。"""
    posix = "/" + relative.replace("\\", "/")
    if "/tasks/" not in posix:
        return False
    in_evidence = "/evidence/" in posix or posix.endswith("/evidence")
    stage = _task_current_stage(task)
    if stage is None:
        return _contract_process_write(relative)
    name = Path(relative).name
    if _stage_readonly(stage):
        if not _stage_session_match(stage, session_id):
            return False
        return name in {"review.md", "review-handoff.md"} or in_evidence
    return name in {"handoff.md", "dev-record.md"} or in_evidence


def _current_roadmap(contract: Path) -> str:
    """当前路标（版本隔离：worker 只能访问当前 R 的任务/过程文档）。"""
    data = _load_yaml(contract / "state" / "current.json")
    return str(data.get("roadmap") or "") if isinstance(data, dict) else ""


def _active_tasks(contract: Path, delivery: str | None) -> list[dict[str, Any]]:
    items = []
    current = _current_roadmap(contract)
    for path in sorted((contract / "roadmap").glob("*/phases/*/tasks/T*/TASK.yaml")):
        task = _load_yaml(path)
        if task.get("status") != "in_progress":
            continue
        # 版本隔离（REQ-0020/DOCUMENT-MODEL §1）：worker 只读当前 R；
        # 旧 R 的在途任务不应继续放行其 bundle/过程文档。
        if current and str(task.get("roadmap") or "") and str(task.get("roadmap")) != current:
            continue
        mode = _task_scope_mode(task)
        # workspace 作用域由 manager 执行，不进入 worker guard 任务集。
        if mode == "workspace":
            continue
        if delivery:
            if mode == "cross_subproject":
                if delivery not in _task_scope_projects(task):
                    continue
            elif task.get("delivery") and task.get("delivery") != delivery:
                continue
        task["_bundle"] = path.parent
        items.append(task)
    return items


def _task_session_ids(task: dict[str, Any]) -> list[str]:
    """任务绑定的会话 id：lease（新任务/阶段）、评审独立性、实现提交记录。"""
    ids: list[str] = []
    lease = task.get("lease") if isinstance(task.get("lease"), dict) else {}
    review = task.get("review") if isinstance(task.get("review"), dict) else {}
    independence = (
        review.get("independence") if isinstance(review.get("independence"), dict) else {}
    )
    stage = _task_current_stage(task)
    stage_lease = (
        stage.get("lease") if isinstance((stage or {}).get("lease"), dict) else {}
    )
    stage_independence = (
        stage.get("independence")
        if isinstance((stage or {}).get("independence"), dict)
        else {}
    )
    for value in (
        lease.get("session_id"),
        stage_lease.get("session_id"),
        stage_independence.get("session_id"),
        independence.get("session_id"),
        task.get("implemented_session_id"),
    ):
        text = str(value or "").strip()
        if text and text not in ids:
            ids.append(text)
    return ids


def _task_started_key(task: dict[str, Any]) -> str:
    lease = task.get("lease") if isinstance(task.get("lease"), dict) else {}
    return str(lease.get("started_at") or task.get("started_at") or "")


def _current_tasks(
    tasks: list[dict[str, Any]], session_id: str | None = None
) -> list[dict[str, Any]]:
    """R3-P4-T012：只认当前会话的最新 in_progress 任务。

    review_scope 只继承目标任务；不得用其他任务/其他会话的 scope 扩大读取。
    M1（BUG-0030）：任务已记录 session_id 且与当前会话不一致时 fail-closed；
    仅 legacy（未记录 session_id）的唯一活动任务可回退。
    """
    if not tasks:
        return []
    sid = roles.current_session_id(session_id)
    if sid:
        matched = [task for task in tasks if sid in _task_session_ids(task)]
        if matched:
            return [max(matched, key=_task_started_key)]
    if len(tasks) == 1 and not _task_session_ids(tasks[0]):
        return tasks
    return []


def _cross_project_read_allowed(
    path: Path,
    tasks: list[dict[str, Any]],
    workspace_root: Path | None,
) -> bool:
    """cross_subproject 任务只读/测试例外：声明项目内读取放行，写仍拒绝。"""
    if workspace_root is None:
        return False
    local_path = workspace_root / ".meta-flow" / "workspace.yaml"
    if not local_path.is_file():
        return False
    local = _load_yaml(local_path)
    allowed_projects: set[str] = set()
    for task in tasks:
        if _task_scope_mode(task) != "cross_subproject":
            continue
        operations = set(_task_scope_operations(task))
        if not operations & {"read", "test"}:
            continue
        allowed_projects.update(_task_scope_projects(task))
    if not allowed_projects:
        return False
    for item in local.get("subprojects") or []:
        sub_id = str(item.get("id") or "")
        if sub_id not in allowed_projects:
            continue
        sub = (workspace_root / str(item.get("path") or "")).resolve()
        if path == sub or sub in path.parents:
            return True
    return False


def _cross_project_write_denied(
    path: Path,
    tasks: list[dict[str, Any]],
    workspace_root: Path | None,
) -> bool:
    """cross_subproject 例外任务对声明项目的写入一律拒绝。"""
    if workspace_root is None:
        return False
    local_path = workspace_root / ".meta-flow" / "workspace.yaml"
    if not local_path.is_file():
        return False
    local = _load_yaml(local_path)
    projects: set[str] = set()
    for task in tasks:
        if _task_scope_mode(task) == "cross_subproject":
            projects.update(_task_scope_projects(task))
    if not projects:
        return False
    for item in local.get("subprojects") or []:
        if str(item.get("id") or "") not in projects:
            continue
        sub = (workspace_root / str(item.get("path") or "")).resolve()
        if path == sub or sub in path.parents:
            return True
    return False


def _designer_tasks(contract: Path) -> list[dict[str, Any]]:
    """designer 活动 design 任务（用于放行任务 bundle 的流程文件写入）。"""
    items = []
    for path in sorted((contract / "roadmap").glob("*/phases/*/tasks/T*/TASK.yaml")):
        task = _load_yaml(path)
        if task.get("status") != "in_progress":
            continue
        if task.get("kind") != "design" and task.get("owner_role") != "designer":
            continue
        if str(task.get("owner_role") or "designer") != "designer":
            continue
        task["_bundle"] = path.parent
        items.append(task)
    return items


def _task_bundle_prefix(task: dict[str, Any]) -> str:
    task_id = str(task.get("id") or "")
    parts = task_id.split("-")
    if len(parts) == 3 and parts[0] and parts[1] and parts[2]:
        return f"roadmap/{parts[0]}/phases/{parts[1]}/tasks/{parts[2]}/"
    roadmap = str(task.get("roadmap") or "")
    phase = str(task.get("phase") or "")
    bundle = Path(str(task.get("_bundle") or "")).name
    if roadmap and phase and bundle:
        return f"roadmap/{roadmap}/phases/{phase}/tasks/{bundle}/"
    return ""


def _id_bundle_prefix(task_id: str) -> str:
    parts = str(task_id or "").split("-")
    if len(parts) != 3:
        return ""
    return f"roadmap/{parts[0]}/phases/{parts[1]}/tasks/{parts[2]}/"


def _path_in_prefix(relative: str, prefix: str) -> bool:
    if not prefix:
        return False
    rel = relative.replace("\\", "/").lstrip("/")
    return rel == prefix.rstrip("/") or rel.startswith(prefix)


def _bundle_match(relative: str, tasks: list[dict[str, Any]]) -> dict[str, Any] | None:
    for task in tasks:
        if _path_in_prefix(relative, _task_bundle_prefix(task)):
            return task
    return None


def _review_target_match(relative: str, tasks: list[dict[str, Any]]) -> dict[str, Any] | None:
    """评审任务可读其 reviews 目标 bundle（含 evidence），按完整任务 ID 匹配。"""
    for task in tasks:
        if task.get("kind") != "review":
            continue
        target = str(task.get("reviews") or "")
        if _path_in_prefix(relative, _id_bundle_prefix(target)):
            return task
    return None


def _review_output_match(relative: str, tasks: list[dict[str, Any]]) -> dict[str, Any] | None:
    """返工任务可读自己被评审任务（reviewed_by_task）的评审输出，按完整 ID。"""
    for task in tasks:
        if task.get("kind") == "review":
            continue
        review_task = str(task.get("reviewed_by_task") or "")
        if _path_in_prefix(relative, _id_bundle_prefix(review_task)):
            return task
    return None


def _find_task_data(contract: Path, task_id: str) -> dict[str, Any] | None:
    """按完整任务 ID 读取任务卡（guard 只读，不扩范围）。"""
    parts = str(task_id or "").split("-")
    if len(parts) != 3:
        return None
    path = Path(
        contract,
        "roadmap",
        parts[0],
        "phases",
        parts[1],
        "tasks",
        parts[2],
        ("TASK" + chr(46) + "yaml"),
    )
    if not path.is_file():
        return None
    data = _load_yaml(path)
    return data if isinstance(data, dict) else None


def _review_scope_values(task: dict[str, Any]) -> list[str]:
    review = task.get("review") if isinstance(task.get("review"), dict) else {}
    scope = review.get("scope")
    if isinstance(scope, str):
        return [scope]
    return [str(item) for item in scope or []]


def _review_scope_paths(task: dict[str, Any], contract: Path | None) -> list[str]:
    """GUARD-R08 与 R14：review 与 verify 可读范围。

    - 任务自身 review.scope；
    - review 任务继承被评审任务 allowed_paths（scope 为空也继承）；
    - verify 任务默认附加 contract specs、standards、architecture 基线。
    """
    kind = str(task.get("kind") or "")
    stage = _task_current_stage(task)
    if stage is not None:
        if not _stage_readonly(stage):
            return [
                str(item) for item in stage.get("review_scope") or [] if str(item)
            ]
        return _stage_scope_paths(task, stage)
    scope = _review_scope_values(task)
    if kind == "review":
        target = str(task.get("reviews") or "")
        if target and contract is not None:
            data = _find_task_data(contract, target)
            if data is not None:
                scope.extend(str(item) for item in data.get("allowed_paths") or [])
    elif kind == "verify":
        scope.extend(
            [
                "specs/**",
                "standards/**",
            ]
        )
    return list(dict.fromkeys(item for item in scope if item))


def _review_scope_match(
    relative: str,
    tasks: list[dict[str, Any]],
    contract: Path | None = None,
    *,
    base: Path | None = None,
    session_id: str | None = None,
) -> dict[str, Any] | None:
    """review 与 verify 任务可只读 review_scope 内文件（MFP-0027 与 ROLE-R14）。

    R3-P4-T012：只检查当前会话/当前任务；不得用其他评审任务的 scope 放行。
    """
    for task in _current_tasks(tasks, session_id):
        stage = _task_current_stage(task)
        if stage is not None:
            if not _stage_readonly(stage):
                continue
            scope = _stage_scope_paths(task, stage)
            if scope and _matches(relative, scope, base=base):
                return task
            continue
        if task.get("kind") not in {"review", "verify"}:
            continue
        scope = _review_scope_paths(task, contract)
        if scope and _matches(relative, scope, base=base):
            return task
    return None

def _verifier_bundle_match(
    relative: str, tasks: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """GUARD-R14：返工任务可只读 verifies 指向的验证任务报告（写仍拒绝）。"""
    names = {"handoff.md", "dev-record.md"}
    parts = Path(relative).parts
    for task in tasks:
        for verify_id in task.get("verifies") or []:
            prefix = _id_bundle_prefix(str(verify_id))
            if not _path_in_prefix(relative, prefix):
                continue
            if Path(relative).name in names or "evidence" in parts:
                return task
    return None


CONTROLLED_PREFIXES = {"sudo", "env", "command", "builtin", "nohup", "time"}


ANCHOR_API_RE = re.compile(
    r"\b(?:session_start|write_anchor|switch_role)\b",
    re.IGNORECASE,
)
INTERPRETER_RE = re.compile(r"\b(?:python[0-9.]*|uv|bash|sh|zsh|dash)\b", re.IGNORECASE)
_COMPACT_RE = re.compile(r"[\s'\"+_\[\](),;:`]+")


_SHELL_SPLIT_RE = re.compile(r"(?:&&|\|\||;|\n|\r|\|)")
_LAUNCHER_PREFIXES = {
    "builtin",
    "command",
    "exec",
    "env",
    "sudo",
    "nohup",
    "time",
    "nice",
    "stdbuf",
}


def _command_segments(command: str) -> list[str]:
    """按 shell 操作符粗分命令段（引号内的 ; | && 不分割）。

    R1 返工：``(...)``、``{...}``、函数定义与 shell 保留字同样构成命令边界，
    不能把 ``(git push ...)`` / ``{ git push ...; }`` / ``f(){ ...; }`` 当成
    不可解析的命令名而漏检；``$(...)`` / ``${...}`` / ``<(...)`` / ``>(...)``
    保持原样，交给动态 ref 规则 fail-closed。
    """
    segments: list[str] = []
    buffer: list[str] = []
    quote: str | None = None
    escaped = False
    index = 0
    while index < len(command):
        char = command[index]
        if escaped:
            buffer.append(char)
            escaped = False
            index += 1
            continue
        if char == "\\" and quote != "'":
            buffer.append(char)
            escaped = True
            index += 1
            continue
        if quote is not None:
            buffer.append(char)
            if char == quote:
                quote = None
            index += 1
            continue
        if char in {"'", '"'}:
            quote = char
            buffer.append(char)
            index += 1
            continue
        if char in {"(", ")", "{", "}"}:
            previous = command[index - 1] if index else ""
            if (char == "(" and previous in {"$", "<", ">"}) or (
                char == "{" and previous == "$"
            ):
                # 命令替换/进程替换/参数展开：保留给动态 ref 规则
                buffer.append(char)
                index += 1
                continue
            segment = "".join(buffer).strip()
            if segment:
                segments.append(segment)
            buffer = []
            index += 1
            continue
        if command.startswith("&&", index) or command.startswith("||", index):
            segment = "".join(buffer).strip()
            if segment:
                segments.append(segment)
            buffer = []
            index += 2
            continue
        if char in {";", "\n", "\r", "|"}:
            segment = "".join(buffer).strip()
            if segment:
                segments.append(segment)
            buffer = []
            index += 1
            continue
        buffer.append(char)
        index += 1
    tail = "".join(buffer).strip()
    if tail:
        segments.append(tail)
    return segments


def _segment_program(segment: str) -> tuple[str, list[str]] | None:
    tokens = _bash_tokens(segment)
    index = 0
    while index < len(tokens):
        raw = tokens[index]
        name = Path(raw.strip("'\"")).name
        if name in _LAUNCHER_PREFIXES or re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]*=.*", raw
        ):
            index += 1
            continue
        return name, tokens[index + 1 :]
    return None


def _segment_runs_interpreter(name: str, rest: list[str]) -> bool:
    """段首命令是否在执行解释器代码（而非把代码/词元当参数传给 git/grep）。"""
    if re.fullmatch(r"python[0-9.]*", name):
        return True
    if name in BASH_SHELLS:
        return True
    if name == "uv":
        if rest and rest[0] == "run" and len(rest) > 1:
            return _segment_runs_interpreter(Path(rest[1]).name, rest[2:])
        return False
    if name in {"mf", "mf.exe", "meta_flow", "meta_flow.cli"}:
        return True
    return False


def _session_hook_command(command: str) -> bool:
    """识别实际执行段中的 SessionStart hook 调用（M1a/R4/R8）。

    只检查解释器/uv/mf 执行段；``git commit -m`` 消息与只读 grep/cat
    中的同名词元不算调用，避免误伤（MFP-0039/REQ-0023）。
    """
    lowered = command.lower()
    if not any(word in lowered for word in ("hook", "session-start", "sessionstart")):
        return False
    for segment in _command_segments(command):
        low = segment.lower()
        if "hook" not in low and "session-start" not in low and "sessionstart" not in low:
            continue
        program = _segment_program(segment)
        if program is None:
            continue
        name, rest = program
        if name in BASH_READ_COMMANDS or name in {"git", "gh"}:
            continue
        if not _segment_runs_interpreter(name, rest):
            continue
        compact = re.sub(r"[\s'\"+_\[\](),;:`-]+", "", low)
        if "hook" in compact and "session" in compact and "start" in compact:
            return True
    return False


def _anchor_api_command(command: str) -> bool:
    """识别解释器/uv/mf 段调用锚点 API（含别名/importlib/拼接拆分）。

    只看实际执行段（MFP-0039/REQ-0023）；提交消息或只读检索里的
    ``anchor``/``session`` 词元不再触发 fail-closed。
    """
    for segment in _command_segments(command):
        program = _segment_program(segment)
        if program is None:
            continue
        name, rest = program
        if name in BASH_READ_COMMANDS or name in {"git", "gh"}:
            continue
        if not _segment_runs_interpreter(name, rest):
            continue
        if ANCHOR_API_RE.search(segment):
            return True
        lowered = segment.lower()
        compacted = _COMPACT_RE.sub("", lowered)
        if any(
            fragment in compacted
            for fragment in ("sessionstart", "writeanchor", "switchrole")
        ) and re.search(r"\b(?:meta_flow|getattr|importlib|roles)\b", lowered):
            return True
        if re.search(r"\b(?:meta_flow|getattr|importlib)\b", lowered) and re.search(
            r"anchor|session|switch", lowered
        ):
            return True
    return False


def _is_anchor_path(path: Path) -> bool:
    """会话锚点文件（legacy 单文件与 per-session 目录）。"""
    if path.name == "session-role.yaml" and path.parent.name == ".meta-flow":
        return True
    return (
        path.parent.name == "session-roles"
        and path.suffix.lower() == ".yaml"
        and ".meta-flow" in path.parts
    )


def _is_external_auth_path(path: Path) -> bool:
    """外部动作授权文件只能由用户 TTY（mf maintainer authorize-external）写入。"""
    return path.name == "external-authorizations.yaml" and ".meta-flow" in path.parts


def _anchor_delete_command(command: str, write_paths: list[Path]) -> bool:
    """maintainer 清理锚点：仅允许单一 rm/unlink 删除锚点文件（MFP-0037）。

    删除锚点只会降权/清理，不构成伪造角色；创建/改写仍由 SessionStart 或
    用户终端 ``mf role --as`` 独占。
    """
    if not write_paths or any(not _is_anchor_path(item) for item in write_paths):
        return False
    if any(
        marker in command
        for marker in ("&&", "||", ";", "|", ">", "<", "`", "$(", "\n", "\r", "&")
    ):
        return False
    tokens = _bash_tokens(command)
    index = 0
    while index < len(tokens):
        raw = tokens[index]
        name = Path(raw.strip("'\"")).name
        if name in CONTROLLED_PREFIXES:
            index += 1
            continue
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", raw):
            index += 1
            continue
        break
    if index >= len(tokens):
        return False
    return Path(tokens[index].strip("'\"")).name in {"rm", "unlink"}


READONLY_MF_PREFIXES = (
    ("context", "expand"),
    ("context", "show"),
    ("archive", "show"),
    # export 会写 contract inputs/，但由 context.archive_export 校验 grant、
    # inputs/ 白名单、字节/文件上限并写 ledger；guard 不再叠加路径误判。
    ("archive", "export"),
)


def _help_only_command(command: str) -> bool:
    """GUARD-R02：mf 子命令 help 是只读帮助，不按外部动作或写命令误判。

    BUG-0023：help 混入文件重定向时不属于只读，仍走写路径校验。
    """
    if _has_redirect_write(command):
        return False
    if len(_command_segments(command)) != 1:
        return False
    tokens = _bash_tokens(command)
    program = _program_at(tokens)
    if program is None:
        return False
    _index, name, rest = program
    if name not in {"mf", "mf.exe", "meta_flow", "meta_flow.cli"}:
        return False
    return any(item in {"--help", "-h"} for item in rest)


def _readonly_mf_command(command: str) -> bool:
    """识别纯只读的 `mf context expand/show`、`mf archive show` 命令。

    只读命令由 context/archive 自身做路径授权并写 READ-LOG；guard 不再把
    路径参数误判为 Bash 写入。仅当首个可执行 token（允许 env/sudo 等受控
    前缀与 VAR=value 赋值后）为 `mf`（或以 `/mf` 结尾的可执行路径）且紧接
    白名单子命令时豁免；带 shell 操作符/重定向/替换/前置命令不豁免。
    """
    if any(
        marker in command
        for marker in ("&&", "||", ";", "|", ">", "<", "`", "$(", "\n", "\r", "&")
    ):
        return False
    tokens = _bash_tokens(command)
    index = 0
    while index < len(tokens):
        raw = tokens[index]
        name = Path(raw.strip("'\"")).name
        if name in CONTROLLED_PREFIXES:
            index += 1
            continue
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", raw):
            index += 1
            continue
        break
    if index >= len(tokens):
        return False
    if Path(tokens[index].strip("'\"")).name != "mf":
        return False
    rest = [
        Path(token.strip("'\"")).name for token in tokens[index + 1 : index + 3]
    ]
    return tuple(rest) in READONLY_MF_PREFIXES


# 向后兼容旧名（T038 测试/调用）；语义扩展为 context expand/show、archive show。
_readonly_expand = _readonly_mf_command


def _maintainer_source_roots() -> list[Path]:
    """maintainer 可维护的 meta-flow 源码仓库（全局 manifest.source_dir）。"""
    home = Path(os.environ.get("META_FLOW_HOME", Path.home() / ".meta-flow"))
    roots: list[Path] = []
    manifest = home / "manifest.yaml"
    if manifest.is_file():
        try:
            data = yaml.safe_load(manifest.read_text(encoding="utf-8")) or {}
        except (yaml.YAMLError, OSError):
            data = {}
        raw = data.get("source_dir") if isinstance(data, dict) else None
        if raw:
            roots.append(Path(str(raw)).expanduser().resolve())
    roots.append((home / "source").resolve())
    return roots


EXTERNAL_PROGRAMS = {
    "gh": "network",
    "ssh": "network",
    "scp": "network",
    "sftp": "network",
    "rsync": "network",
    "curl": "network",
    "wget": "network",
    "aria2c": "network",
    "http": "network",
    "https": "network",
    "httpie": "network",
    "nc": "network",
    "netcat": "network",
    "telnet": "network",
    "socat": "network",
    "ftp": "network",
    "docker": "deploy",
    "kubectl": "deploy",
    "terraform": "deploy",
    "ansible": "deploy",
    "ansible-playbook": "deploy",
    "deploy": "deploy",
    "aws": "credentials",
    "gcloud": "credentials",
    "az": "credentials",
    "uvx": "install",
    "pipx": "install",
    "npx": "install",
    "pip": "install",
    "pip3": "install",
    "npm": "install",
    "pnpm": "install",
    "yarn": "install",
    "poetry": "install",
    "conda": "install",
}
EXTERNAL_GIT_SUBCOMMANDS = {
    "push",
    "merge",
    "tag",
    "fetch",
    "pull",
    "clone",
    "remote",
    "submodule",
}
EXTERNAL_UV_SUBCOMMANDS = {"tool", "pip", "python", "add", "sync"}
EXTERNAL_MF_ACTIONS = {"install", "uninstall", "upgrade", "bootstrap"}
# git 全局选项中的取值选项：跳过其参数，避免 `git -C . push` / `-c k=v push` 绕过。
GIT_VALUE_OPTIONS = {
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--exec-path",
    "--config-env",
    "--super-prefix",
    "--shallow-file",
}
PY_EXTERNAL_KEYWORDS = (
    "pip install",
    "pip3 install",
    "pip download",
    "python -m pip",
    "subprocess",
    "os.system",
    "os.popen",
    "urlopen",
    "requests.",
    "http://",
    "https://",
    "git push",
    "git tag",
    "git merge",
)


def _program_at(tokens: list[str]) -> tuple[int, str, list[str]] | None:
    """返回首个可执行 token 的下标/名称/剩余参数（跳过 env/sudo/VAR=value）。"""
    index = 0
    while index < len(tokens):
        raw = tokens[index]
        name = Path(raw.strip("'\"")).name
        if name in _LAUNCHER_PREFIXES or re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]*=.*", raw
        ):
            index += 1
            continue
        return index, name, tokens[index + 1 :]
    return None


def _git_external_action(rest: list[str]) -> str | None:
    index = 0
    while index < len(rest):
        token = rest[index]
        if token == "--":
            if index + 1 < len(rest):
                sub = rest[index + 1]
                return f"git {sub}" if sub in EXTERNAL_GIT_SUBCOMMANDS else None
            return None
        if token in GIT_VALUE_OPTIONS:
            index += 2
            continue
        if any(token.startswith(f"{option}=") for option in GIT_VALUE_OPTIONS if option.startswith("--")):
            index += 1
            continue
        if token.startswith("-"):
            index += 1
            continue
        return f"git {token}" if token in EXTERNAL_GIT_SUBCOMMANDS else None
    return None


def _python_external_action(rest: list[str]) -> str | None:
    index = 0
    while index < len(rest):
        token = rest[index]
        if token == "-m" and index + 1 < len(rest):
            module = Path(rest[index + 1].strip("'\"")).name.lower()
            if module in {"pip", "pip3", "uv", "pipx", "poetry", "conda"}:
                return "install"
            return None
        if token in {"-c"} and index + 1 < len(rest):
            code = " ".join(rest[index + 1 :]).lower()
            if any(keyword in code for keyword in PY_EXTERNAL_KEYWORDS):
                # 解释器内联脚本无法静态判定：涉及外部动作关键字时 fail-closed
                return "python -c 外部动作"
            return None
        if token.startswith("-"):
            index += 1
            continue
        return None
    return None


def _external_action(
    command: str, *, depth: int = 0, seen: set[str] | None = None
) -> str | None:
    """识别 maintainer 的外部/不可逆动作（DP-ROLE-01 §7.1）。

    覆盖 git 全局选项/包装器（-C/-c/--git-dir/--work-tree）、sh/bash -c、
    python -m pip、pipx/uvx/npx、nc/telnet 等；无法静态判定的内联脚本
    涉及外部关键字时 fail-closed。这些动作不随 maintainer root 自动授权。
    """
    if seen is None:
        seen = set()
    if depth > MAX_SHELL_DEPTH or command in seen:
        return "无法判定的嵌套外部动作"
    seen.add(command)
    for segment in _command_segments(command):
        tokens = _bash_tokens(segment)
        program = _program_at(tokens)
        if program is None:
            continue
        index, name, rest = program
        if name in BASH_SHELLS:
            nested = _nested_shell_parts(tokens, index)
            if nested is not None:
                nested_command, next_index = nested
                if next_index < len(tokens):
                    # `bash -c git push`（无引号）只取下一个 token 会漏掉参数
                    nested_command = " ".join(tokens[next_index - 1 :])
                action = _external_action(
                    nested_command, depth=depth + 1, seen=seen
                )
                if action is not None:
                    return action
            continue
        if name in {"python", "python3"} or re.fullmatch(r"python[0-9.]*", name):
            action = _python_external_action(rest)
            if action is not None:
                return action
            continue
        if name == "git":
            action = _git_external_action(rest)
            if action is not None:
                return action
            continue
        if name in EXTERNAL_PROGRAMS:
            if name in {"npm", "pnpm", "yarn"}:
                sub = next((item for item in rest if not item.startswith("-")), "")
                if sub in {"install", "i", "add", "ci"}:
                    return "install"
                continue
            return EXTERNAL_PROGRAMS[name]
        if name == "uv" and rest:
            first = next((item for item in rest if not item.startswith("-")), "")
            if first == "tool" or first in EXTERNAL_UV_SUBCOMMANDS:
                return "install"
        elif name == "mf" and rest:
            if any(item in {"--help", "-h"} for item in rest):
                # GUARD-R02：help 只读，不视为外部或不可逆动作
                continue
            action = next((item for item in rest if not item.startswith("-")), "")
            if action in EXTERNAL_MF_ACTIONS:
                return f"mf {action}"
    return None


ROLE_ADMIN_ACTIONS = {
    ("role", "grant"),
    ("role", "revoke"),
    ("maintainer", "authorize-external"),
}


def _role_admin_action(command: str) -> str | None:
    """识别提权/授权管理命令（ROLE-R19/R18）。

    ``mf role grant/revoke`` 仅 maintainer；``mf maintainer authorize-external``
    仅 manager/maintainer。designer/worker 若通过 Bash 调用，guard 直接拒绝，
    避免被授权方自行提权或授权。
    """
    for segment in _command_segments(command):
        tokens = _bash_tokens(segment)
        program = _program_at(tokens)
        if program is None:
            continue
        _index, name, rest = program
        if name not in {"mf", "mf.exe"}:
            continue
        positional = [item.strip("'\"") for item in rest if not item.startswith("-")]
        if len(positional) >= 2 and (positional[0], positional[1]) in ROLE_ADMIN_ACTIONS:
            return f"mf {positional[0]} {positional[1]}"
    return None


def _external_authorization_valid(workspace_root: Path | None, action: str) -> bool:
    """读取用户 TTY 写入的短时授权（`.meta-flow/external-authorizations.yaml`）。"""
    if workspace_root is None:
        return False
    path = workspace_root / ".meta-flow" / "external-authorizations.yaml"
    if not path.is_file():
        return False
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (yaml.YAMLError, OSError):
        return False
    items = data.get("authorizations") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return False
    now = datetime.now(UTC)
    for item in items:
        if not isinstance(item, dict):
            continue
        if str(item.get("approved_by") or "") != "user":
            continue
        granted = str(item.get("action") or "")
        if granted != action and not (action.startswith(granted) or granted.startswith(action)):
            continue
        expires = str(item.get("expires_at") or "")
        try:
            deadline = datetime.fromisoformat(expires)
        except ValueError:
            continue
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=UTC)
        if deadline <= now:
            continue
        return True
    return False


# --- SP-04 branch-aware push guard（SPEC-R2-VERSION §S4.3/§S10） ---
# 只对可证明解析的 git push fail-closed：目标 ref != 当前分支、ref 删除、
# --all/--mirror、动态/不可解析 ref 一律 deny；不可防范围见安全卡 uncovered。
GIT_GLOBAL_VALUE_OPTIONS = {
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--exec-path",
    "--config-env",
    "--super-prefix",
    "--shallow-file",
}
GIT_GLOBAL_REPO_OPTIONS = {"-C"}
GIT_GLOBAL_UNPROVABLE_OPTIONS = {"--git-dir", "--work-tree", "--namespace"}
GIT_PUSH_SAFE_LONG = {
    "--set-upstream",
    "--force",
    "--force-with-lease",
    "--force-if-includes",
    "--no-verify",
    "--verbose",
    "--progress",
    "--no-progress",
    "--dry-run",
    "--porcelain",
    "--thin",
    "--no-thin",
    "--atomic",
    "--no-atomic",
    "--ipv4",
    "--ipv6",
    "--quiet",
    "--no-recurse-submodules",
    "--help",
}
GIT_PUSH_SAFE_SHORT = set("ufnvqh")
GIT_PUSH_DENY_LONG = {
    "--all",
    "--mirror",
    "--delete",
    "--prune",
    "--tags",
    "--follow-tags",
    "--exec",
    "--receive-pack",
}
GIT_ENV_BRANCH_VARS = {
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_NAMESPACE",
    "GIT_INDEX_FILE",
    "GIT_CONFIG",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_SYSTEM",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
}
GIT_ENV_BRANCH_PREFIXES = ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")
GIT_CONFIG_DENY_PREFIXES = (
    "alias.",
    "remote.",
    "push.",
    "include.",
    "includeif.",
    "url.",
)
# R5 返工：持久化 `git config` 是 push fail-closed 的一部分，不能只拦一次性
# `-c`/`--config-env`；未知子命令/alias 与 push-capable 包装器同样 deny。
GIT_CONFIG_DENY_SECTIONS = {"alias", "remote", "push", "include", "includeif", "url"}
GIT_CONFIG_READ_ACTIONS = {
    "--get",
    "--get-all",
    "--get-regexp",
    "--get-urlmatch",
    "--list",
    "-l",
}
GIT_CONFIG_VALUE_OPTIONS = {
    "--file",
    "-f",
    "--blob",
    "--type",
    "--default",
    "--comment",
}
GIT_CONFIG_MUTATING_OPTIONS = {
    "--add",
    "--unset",
    "--unset-all",
    "--replace-all",
    "--remove-section",
    "--rename-section",
}
# push-capable 或可执行任意命令的 git 子命令：无法静态证明 push 目标，fail-closed。
GIT_PUSH_CAPABLE_SUBCOMMANDS = {
    "send-pack",
    "receive-pack",
    "for-each-repo",
    "submodule--helper",
    "hook",
}
# `git --list-cmds=builtins` 的非 push 子命令（不含 push/config，二者单独校验）；
# 未列出的子命令可能是 alias 或外部 git-foo，一律 deny（DP-R2-01 §10.3）。
GIT_KNOWN_SUBCOMMANDS = frozenset(
    {
        "add",
        "am",
        "annotate",
        "apply",
        "archive",
        "bisect",
        "blame",
        "branch",
        "bugreport",
        "bundle",
        "cat-file",
        "check-attr",
        "check-ignore",
        "check-mailmap",
        "check-ref-format",
        "checkout",
        "checkout--worker",
        "checkout-index",
        "cherry",
        "cherry-pick",
        "clean",
        "clone",
        "column",
        "commit",
        "commit-graph",
        "commit-tree",
        "count-objects",
        "credential",
        "credential-cache",
        "credential-cache--daemon",
        "credential-store",
        "describe",
        "diagnose",
        "diff",
        "diff-files",
        "diff-index",
        "diff-tree",
        "difftool",
        "fast-export",
        "fast-import",
        "fetch",
        "fetch-pack",
        "fmt-merge-msg",
        "for-each-ref",
        "format-patch",
        "fsck",
        "fsck-objects",
        "fsmonitor--daemon",
        "gc",
        "get-tar-commit-id",
        "grep",
        "hash-object",
        "help",
        "index-pack",
        "init",
        "init-db",
        "interpret-trailers",
        "log",
        "ls-files",
        "ls-remote",
        "ls-tree",
        "mailinfo",
        "mailsplit",
        "maintenance",
        "merge",
        "merge-base",
        "merge-file",
        "merge-index",
        "merge-ours",
        "merge-recursive",
        "merge-recursive-ours",
        "merge-recursive-theirs",
        "merge-subtree",
        "merge-tree",
        "mktag",
        "mktree",
        "multi-pack-index",
        "mv",
        "name-rev",
        "notes",
        "pack-objects",
        "pack-redundant",
        "pack-refs",
        "patch-id",
        "pickaxe",
        "prune",
        "prune-packed",
        "pull",
        "range-diff",
        "read-tree",
        "rebase",
        "reflog",
        "remote",
        "remote-ext",
        "remote-fd",
        "repack",
        "replace",
        "rerere",
        "reset",
        "restore",
        "rev-list",
        "rev-parse",
        "revert",
        "rm",
        "shortlog",
        "show",
        "show-branch",
        "show-index",
        "show-ref",
        "sparse-checkout",
        "stage",
        "stash",
        "status",
        "stripspace",
        "switch",
        "symbolic-ref",
        "tag",
        "unpack-file",
        "unpack-objects",
        "update-index",
        "update-ref",
        "update-server-info",
        "upload-archive",
        "upload-archive--writer",
        "upload-pack",
        "var",
        "verify-commit",
        "verify-pack",
        "verify-tag",
        "version",
        "whatchanged",
        "worktree",
        "write-tree",
    }
)
GIT_PUSH_SAFE_DEFAULT = {"nothing", "current", "simple"}
DYNAMIC_REF_RE = re.compile(r"\$\(|`|\$\{")

# MFP-0114：shell 重定向/文件描述符复制片段不是 git push 的 positional
# refspec；解析 push 参数前按 shell 语法丢弃（不改变 fail-closed 语义）。
_REDIRECT_OPS = ("<<<", "<<", "<&", "<>", ">>", ">|", ">&", ">", "<")
_REDIRECT_WORD_STOP = set(" \t\r\n;&|<>()")


def _skip_shell_word(text: str, position: int) -> int:
    """跳过重定向目标词（支持引号与反斜杠），返回下一个扫描位置。"""
    index = position
    length = len(text)
    while index < length and text[index] in " \t":
        index += 1
    if index >= length:
        return index
    if text[index] in {"'", '"'}:
        quote = text[index]
        index += 1
        while index < length:
            if text[index] == "\\" and quote == '"' and index + 1 < length:
                index += 2
                continue
            if text[index] == quote:
                return index + 1
            index += 1
        return index
    while index < length and text[index] not in _REDIRECT_WORD_STOP:
        if text[index] == "\\" and index + 1 < length:
            index += 2
            continue
        index += 1
    return index


def _strip_shell_redirects_text(text: str) -> str:
    """按 shell 语法移除未加引号的重定向片段（操作符与目标）。

    必须基于原始命令文本判断引号：``git push origin '2>&1'`` 中带引号的
    词元是 refspec 而非重定向，不能因为 shlex 丢失引号信息而误删（否则会
    放宽 branch guard）。只移除未加引号的 ``>``/``<`` 重定向与其目标。
    """
    output: list[str] = []
    index = 0
    length = len(text)
    quote: str | None = None
    while index < length:
        char = text[index]
        if quote is not None:
            output.append(char)
            if char == "\\" and quote == '"' and index + 1 < length:
                output.append(text[index + 1])
                index += 2
                continue
            if char == quote:
                quote = None
            index += 1
            continue
        if char in {"'", '"'}:
            quote = char
            output.append(char)
            index += 1
            continue
        if char == "\\" and index + 1 < length:
            output.append(char)
            output.append(text[index + 1])
            index += 2
            continue
        if char not in "<>":
            output.append(char)
            index += 1
            continue
        # 处理 fd 前缀（`2>`）与 `&>`：只在前缀本身是未加引号词元时移除。
        if char == ">" and output and output[-1] == "&":
            if len(output) >= 2 and output[-2] == "\\":
                # `\&>`：转义的 & 属于前一个词元，`>` 才是重定向。
                pass
            else:
                # `&>`/`main&>out`：`&>` 是操作符词元，`&` 不属于 refspec。
                output.pop()
        else:
            cursor = len(output) - 1
            while cursor >= 0 and output[cursor].isdigit():
                cursor -= 1
            # fd 前缀必须是独立的未加引号词元（`2>`），不能跨引号/转义删除：
            # `'main'2>f` 中的 2 属于 `'main'2` 词元，删除会放宽 refspec。
            if cursor < len(output) - 1 and (
                cursor < 0 or output[cursor] in _REDIRECT_WORD_STOP
            ):
                del output[cursor + 1 :]
        operator = next((op for op in _REDIRECT_OPS if text.startswith(op, index)), ">")
        index += len(operator)
        index = _skip_shell_word(text, index)
    return "".join(output)


# MFP-0113：发布 tag 只能经用户显式授权推送，且必须与 release manifest
# （contract/release/RELEASE-<version>.yaml）匹配并指向 annotated tag。
RELEASE_TAG_RE = re.compile(r"^v(\d+\.\d+\.\d+)$")


def _git_ref_object_type(repo: Path, ref: str) -> str | None:
    """返回 git ref 指向的对象类型（tag/commit/...）；不存在或失败返回 None。"""
    result = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "-t", ref],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _release_tag_manifest_error(contract: Path | None, version: str) -> str | None:
    """校验 release manifest：版本一致且处于 frozen/published 状态。"""
    if contract is None:
        return "无法解析 contract，无法验证 release manifest"
    relative = f"release/RELEASE-{version}.yaml"
    path = contract / "release" / f"RELEASE-{version}.yaml"
    if not path.is_file():
        return f"release manifest 不存在: {relative}"
    data = _load_yaml(path)
    if not data:
        return f"release manifest 无法解析: {relative}"
    if str(data.get("project_version") or "") != version:
        return (
            f"release manifest 版本 {data.get('project_version') or '-'} "
            f"与 tag v{version} 不匹配"
        )
    if str(data.get("status") or "") not in {"frozen", "published"}:
        return f"release manifest 状态 {data.get('status') or '-'} 不允许发布 tag"
    return None


def _release_tag_push_check(
    spec: str,
    repo: Path,
    contract: Path | None,
    *,
    allow_unobservable: bool,
    role: str,
) -> tuple[bool, str | None]:
    """MFP-0113：授权后仅放行与 release manifest 匹配的 annotated tag。

    返回 ``(是否已按 tag 语义处理, deny reason)``；未按 tag 处理时回落到
    普通分支 refspec 校验，既有 fail-closed 不变。授权检查在放行 tag
    之前执行（INV-3），无授权时不会因 tag 名称匹配 manifest 而放行。
    """
    raw = spec.strip("'\"")
    if not raw or raw.startswith((":", "+")) or DYNAMIC_REF_RE.search(raw):
        return False, None
    if ":" in raw:
        src, dst = raw.split(":", 1)
        if not (src.startswith("refs/tags/") or dst.startswith("refs/tags/")):
            return False, None
        src_name = src[len("refs/tags/") :] if src.startswith("refs/tags/") else src
        dst_name = dst[len("refs/tags/") :] if dst.startswith("refs/tags/") else dst
        if src_name != dst_name:
            return True, f"tag push 源/目标不一致: {spec}"
        tag_part = f"refs/tags/{src_name}"
        explicit_tag = True
    elif raw.startswith("refs/tags/"):
        tag_part = raw
        explicit_tag = True
    else:
        tag_part = f"refs/tags/{raw}"
        explicit_tag = False
    tag_name = tag_part[len("refs/tags/") :]
    match = RELEASE_TAG_RE.fullmatch(tag_name)
    if match is None:
        if explicit_tag:
            return True, f"仅允许推送发布 tag v<version>；拒绝 tag {tag_name}"
        return False, None
    if not explicit_tag and _git_ref_object_type(repo, tag_part) is None:
        # 裸 ref 可能同名分支；本地不是 tag 时按普通分支 refspec 校验。
        return False, None
    if role not in {"manager", "maintainer"} or not allow_unobservable:
        return True, (
            f"release tag push 需要用户显式外部授权: {spec}；"
            '请在用户终端运行 mf maintainer authorize-external --action "git push"'
        )
    version = match.group(1)
    manifest_error = _release_tag_manifest_error(contract, version)
    if manifest_error is not None:
        return True, f"{manifest_error}；拒绝 tag push {spec}"
    if _git_ref_object_type(repo, tag_part) != "tag":
        return True, f"git push tag {tag_name} 必须是 annotated tag（轻量 tag 拒绝）"
    peeled = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", f"{tag_part}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if peeled.returncode != 0:
        return True, f"annotated tag {tag_name} 未指向 commit，拒绝 push"
    return True, None


def _observe_push_branch(repo: Path) -> dict[str, Any]:
    """观察 push 目标仓库当前分支（只读；失败返回 None，由调用方 fail-closed）。"""
    inside = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
        check=False,
    )
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        return {"is_repo": False, "branch": None, "detached": False}
    result = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return {"is_repo": True, "branch": None, "detached": False}
    raw = result.stdout.strip()
    return {
        "is_repo": True,
        "branch": None if raw == "HEAD" else raw,
        "detached": raw == "HEAD",
    }


def release_preflight_push_probe(
    contract: str | Path,
    version: str,
    *,
    role: str,
    source_dir: str | Path,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    """MFP-0118 A1/N6：发布 preflight 的 push guard 固定探针（只读）。

    在真实交付仓库上按固定命令清单验证 guard 判定：
    - 当前分支管道 push（含 ``2>&1 | tail``，MFP-0114）在已授权时可解析通过；
    - 未授权 release tag push 一律拒绝（需用户显式外部授权）；
    - ``--all``/``--mirror`` 等全量/镜像 push 即使授权也拒绝；
    - 已授权且与 frozen manifest 匹配的 annotated tag push 通过；tag 尚未
      创建时记为 pending（preflight 不创建 tag，不伪造 tag 证据）。
    """
    repo = Path(source_dir).expanduser().resolve()
    contract_path = Path(contract).expanduser().resolve()
    role_root = (
        Path(workspace_root).expanduser().resolve()
        if workspace_root is not None
        else repo
    )
    checks: list[dict[str, Any]] = []

    def record(
        name: str, ok: bool, detail: str, *, skipped: bool = False
    ) -> None:
        checks.append(
            {"name": name, "ok": bool(ok), "detail": detail, "skipped": skipped}
        )

    def deny_reason(command: str, allow: bool) -> str | None:
        return _git_push_command_error(
            command,
            repo,
            role=role,
            role_root=role_root,
            allow_unobservable=allow,
            contract=contract_path,
        )

    observed = _observe_push_branch(repo)
    branch = observed.get("branch")
    if not observed["is_repo"] or not branch:
        record(
            "push_pipeline_authorized",
            False,
            f"无法观察交付仓库当前分支: {repo}",
        )
    else:
        command = f"git push origin {branch} 2>&1 | tail -20"
        error = deny_reason(command, True)
        record(
            "push_pipeline_authorized",
            error is None,
            "已授权管道 push 可按当前分支解析"
            if error is None
            else error,
        )
    for flag, label in (("--all", "全量"), ("--mirror", "镜像")):
        error = deny_reason(f"git push {flag}", True)
        record(
            f"push_{label}_denied",
            error is not None,
            error or f"{flag} 未被拒绝",
        )
    tag_ref = f"refs/tags/v{version}"
    tag_exists = _git_ref_object_type(repo, tag_ref) is not None
    unauthorized = deny_reason(f"git push origin v{version}", False)
    record(
        "tag_push_unauthorized_denied",
        unauthorized is not None,
        unauthorized or "未授权 tag push 未被拒绝",
    )
    if not tag_exists:
        record(
            "tag_push_authorized",
            True,
            f"tag v{version} 尚未创建；推送前用 "
            f'git tag -a v{version} -m "Release {version}" 创建',
            skipped=True,
        )
    else:
        authorized = deny_reason(f"git push origin v{version}", True)
        record(
            "tag_push_authorized",
            authorized is None,
            "已授权 annotated tag push 与 frozen manifest 匹配"
            if authorized is None
            else authorized,
        )
    errors = [
        item["detail"]
        for item in checks
        if not item["ok"] and not item["skipped"]
    ]
    return {
        "repo": str(repo),
        "branch": branch,
        "checks": checks,
        "errors": errors,
    }


def _push_refspec_error(spec: str, current: str) -> str | None:
    """校验单个 refspec：目标必须等于当前分支；删除/动态一律拒绝。"""
    raw = spec.strip("'\"")
    if not raw or DYNAMIC_REF_RE.search(raw):
        return f"git push refspec 无法静态解析（动态/空）: {spec}"
    if raw.startswith(":"):
        return f"拒绝 ref 删除: {spec}"
    if raw.startswith("+"):
        raw = raw[1:]
    if ":" in raw:
        src, dst = raw.split(":", 1)
        if not src or not dst:
            return f"拒绝 ref 删除/空 refspec: {spec}"
        if dst not in {current, f"refs/heads/{current}"}:
            return f"git push 目标 {dst} 不是当前分支 {current}"
        if src not in {current, f"refs/heads/{current}", "HEAD"}:
            return f"git push 源 {src} 不是当前分支 {current}"
        return None
    if raw in {current, f"refs/heads/{current}", "HEAD"}:
        return None
    return f"git push 目标 {raw} 不是当前分支 {current}"


def _git_config_entries(repo: Path) -> dict[str, list[str]] | None:
    """读取仓库有效 git 配置（含 system/global/local/include）；失败返回 None。

    R5：持久化 `git config` 可改写 alias/remote.push 等推送行为；push 前必须
    检查已存在配置，不能只校验命令行 refspec。
    """
    result = subprocess.run(
        ["git", "-C", str(repo), "config", "--list", "--null"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    entries: dict[str, list[str]] = {}
    for item in result.stdout.split("\0"):
        if not item:
            continue
        key, _, value = item.partition("\n")
        entries.setdefault(key.strip().lower(), []).append(value)
    return entries


def _config_enabled(value: str) -> bool:
    """git 布尔配置；`remote.<name>.mirror=push` 也视为启用。"""
    return value.strip().lower() not in {"", "false", "no", "off", "0"}


def _config_key_push_related(key: str) -> bool:
    """持久化写入是否会改写推送目标/推送行为。"""
    lowered = key.strip().lower()
    if not lowered:
        return False
    if lowered in GIT_CONFIG_DENY_SECTIONS:
        return True
    if lowered.startswith(GIT_CONFIG_DENY_PREFIXES):
        return True
    parts = lowered.split(".")
    return (
        len(parts) >= 3
        and parts[0] == "branch"
        and parts[-1] in {"merge", "remote"}
    )


def _git_config_write_error(args: list[str]) -> str | None:
    """R5：持久化 `git config` 写入命中不可证明推送配置即 deny。

    只读 `--get/--get-all/--get-regexp/--get-urlmatch/--list` 不误伤；
    `--edit`、动态键、`--remove-section`/`--rename-section` 触碰危险区一律
    fail-closed。
    """
    positionals: list[str] = []
    read_action = False
    mutating: str | None = None
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            positionals.extend(args[index + 1 :])
            break
        if token.startswith("-") and token != "-":
            key, sep, _value = token.partition("=")
            if key in {"-e", "--edit"}:
                return "git config --edit 无法静态证明写入内容，保守拒绝"
            if key in GIT_CONFIG_MUTATING_OPTIONS:
                mutating = key
            if key in GIT_CONFIG_READ_ACTIONS:
                read_action = True
            if key in GIT_CONFIG_VALUE_OPTIONS:
                if sep:
                    index += 1
                else:
                    if index + 1 >= len(args):
                        return f"git config 选项 {key} 缺少参数，保守拒绝"
                    index += 2
                continue
            index += 1
            continue
        positionals.append(token)
        index += 1
    if mutating is None and (read_action or len(positionals) < 2):
        return None
    if mutating == "--remove-section":
        if not positionals:
            return "git config --remove-section 缺少 section，保守拒绝"
        keys = [positionals[0]]
    elif mutating == "--rename-section":
        if len(positionals) < 2:
            return "git config --rename-section 缺少参数，保守拒绝"
        keys = positionals[:2]
    else:
        if not positionals:
            return "git config 写入缺少配置键，保守拒绝"
        keys = [positionals[0]]
    for key in keys:
        if DYNAMIC_REF_RE.search(key):
            return f"git config 键含动态变量，无法证明不会改写推送配置: {key}"
        if _config_key_push_related(key):
            return f"git config 写入不可证明推送配置 {key}，保守拒绝"
    return None


def _git_alias_error(repo: Path | None, subcommand: str) -> str | None:
    """R5：已配置 alias 可能把任意 git 子命令改写成 push，fail-closed。

    `git config --get` 读取 system/global/local 的有效值；无法读取或 alias
    存在均拒绝，避免 ``git p`` / alias 覆盖内建子命令绕过 push 守卫。
    """
    if repo is None:
        return (
            f"无法证明 git 子命令 {subcommand} 的仓库，"
            "无法排除 alias 改写，保守拒绝"
        )
    result = subprocess.run(
        ["git", "-C", str(repo), "config", "--get", f"alias.{subcommand}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 0 and result.stdout.strip():
        return (
            f"git 子命令 {subcommand} 被 alias 改写，无法证明不会推送，保守拒绝"
        )
    if result.returncode not in {0, 1}:
        return f"无法读取 git alias 配置（git {subcommand}），保守拒绝"
    return None


def _git_remote_mutation_error(args: list[str]) -> str | None:
    """R5：`git remote` 也可持久化改写 push 行为（非 `git config` 路径）。"""
    if not args:
        return None
    action = args[0].strip("'\"")
    if action in {"add", "set-url"}:
        if any(
            token == "--mirror" or token.startswith("--mirror=")
            for token in args
        ):
            return "git remote --mirror 可改写推送为全量/镜像，保守拒绝"
        if action == "set-url" and "--push" in args:
            return "git remote set-url --push 可改写推送目标，保守拒绝"
    return None


def _git_push_config_error(
    repo: Path,
    current: str,
    remote: str | None,
    *,
    has_refspec: bool,
) -> str | None:
    """R5：检查仓库已持久化的 push 行为配置；无法证明目标即 deny。"""
    entries = _git_config_entries(repo)
    if entries is None:
        return "无法读取仓库 git 配置，无法证明推送目标，保守拒绝"
    target_remote = (remote or "").strip()
    if not target_remote:
        target_remote = (entries.get("remote.pushdefault") or [""])[-1].strip()
    if not target_remote:
        target_remote = (
            entries.get(f"branch.{current.lower()}.remote") or [""]
        )[-1].strip()
    if not target_remote:
        target_remote = "origin"
    remote_key = target_remote.lower()
    if not has_refspec:
        push_default = (
            (entries.get("push.default") or [""])[-1].strip().lower()
        )
        if push_default and push_default not in GIT_PUSH_SAFE_DEFAULT:
            return f"push.default={push_default} 可推送非当前分支，保守拒绝"
        if remote_key:
            pushes = [
                value
                for value in entries.get(f"remote.{remote_key}.push", [])
                if value.strip()
            ]
            if pushes:
                return (
                    f"remote.{target_remote}.push 已配置 refspec，"
                    "无法证明推送目标，保守拒绝"
                )
    if remote_key:
        mirror = (entries.get(f"remote.{remote_key}.mirror") or [""])[-1]
        if _config_enabled(mirror):
            return f"remote.{target_remote}.mirror 已启用，保守拒绝"
        receivepack = [
            value
            for value in entries.get(
                f"remote.{remote_key}.receivepack", []
            )
            if value.strip()
        ]
        if receivepack:
            return f"remote.{target_remote}.receivepack 已配置，保守拒绝"
        tagopt = (entries.get(f"remote.{remote_key}.tagopt") or [""])[-1]
        if "--tags" in tagopt.lower():
            return f"remote.{target_remote}.tagOpt 含 --tags，保守拒绝"
    follow_tags = (entries.get("push.followtags") or [""])[-1]
    if _config_enabled(follow_tags):
        return "push.followTags 已启用，可能推送标签，保守拒绝"
    return None


def _git_push_args_error(
    args: list[str],
    repo: Path | None,
    *,
    role: str,
    role_root: Path | None,
    allow_unobservable: bool = False,
    contract: Path | None = None,
) -> str | None:
    """校验 git push 参数（含 flags/refspec）与当前分支；无法证明即拒绝。"""
    if any(DYNAMIC_REF_RE.search(token) for token in args):
        return "git push 参数含动态/不可解析 ref，保守拒绝"
    if repo is None:
        return "无法证明 git push 目录（pushd 或 popd 后 cwd 未知），保守拒绝"
    observed = _observe_push_branch(repo)
    if not observed["is_repo"]:
        if allow_unobservable:
            return None
        return f"无法观察 git push 仓库分支: {repo}"
    current = observed["branch"]
    if observed["detached"] or not current:
        return "detached HEAD / 无当前分支，拒绝 git push"
    alias_error = _git_alias_error(repo, "push")
    if alias_error is not None:
        return alias_error
    if role == "worker":
        if role_root is None:
            return "worker 无交付根绑定，拒绝 git push"
        if not (repo == role_root or role_root in repo.parents):
            return f"worker 只能在交付库当前分支 push: {repo}"
    positional: list[str] = []
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            index += 1
            continue
        if token.startswith("--"):
            key, sep, value = token.partition("=")
            if key in GIT_PUSH_DENY_LONG:
                return f"拒绝 git push 选项 {key}（删除/全量/镜像/标签）"
            if key == "--force-with-lease":
                if sep and value:
                    ref = value.split(":", 1)[0]
                    if ref and ref not in {current, f"refs/heads/{current}", "HEAD"}:
                        return f"--force-with-lease 目标 {ref} 不是当前分支 {current}"
                index += 1
                continue
            if key == "--push-option" and not sep:
                index += 2
                continue
            if key == "--recurse-submodules" and not sep:
                index += 2
                continue
            if key in GIT_PUSH_SAFE_LONG:
                index += 1
                continue
            return f"未知/不安全 git push 选项 {key}（fail-closed）"
        if token.startswith("-") and token != "-":
            for char in token[1:]:
                if char not in GIT_PUSH_SAFE_SHORT:
                    return f"未知/不安全 git push 选项 -{char}（fail-closed）"
            index += 1
            continue
        positional.append(token)
        index += 1
    config_error = _git_push_config_error(
        repo,
        current,
        positional[0] if positional else None,
        has_refspec=len(positional) >= 2,
    )
    if config_error is not None:
        return config_error
    if len(positional) <= 1:
        return None
    if len(positional) > 2:
        return "仅允许单个 refspec（fail-closed）"
    handled, tag_error = _release_tag_push_check(
        positional[1],
        repo,
        contract,
        allow_unobservable=allow_unobservable,
        role=role,
    )
    if handled:
        return tag_error
    return _push_refspec_error(positional[1], current)


_SHELL_KEYWORD_PREFIXES = {
    "!",
    "then",
    "do",
    "else",
    "elif",
    "if",
    "while",
    "until",
    "for",
    "select",
    "case",
    "esac",
    "fi",
    "done",
    "in",
    "function",
    "{",
    "}",
    "(",
    ")",
}

_LAUNCHER_FLAGS: dict[str, set[str]] = {
    "builtin": set(),
    "command": {"-p"},
    "env": {
        "-i",
        "--ignore-environment",
        "-0",
        "--null",
        "-v",
        "--verbose",
        "--debug",
    },
    "exec": {"-c", "-l"},
    "nohup": set(),
    "sudo": {
        "-A",
        "-b",
        "-E",
        "-H",
        "-n",
        "-S",
        "-s",
        "-i",
        "-P",
        "--askpass",
        "--background",
        "--non-interactive",
        "--preserve-env",
        "--set-home",
        "--login",
        "--shell",
        "--stdin",
    },
    "time": {"-p", "--portability", "-v", "--verbose", "--quiet", "-a", "--append"},
}

_LAUNCHER_VALUE_OPTIONS: dict[str, set[str]] = {
    "env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
    "exec": {"-a"},
    "sudo": {
        "-u",
        "--user",
        "-g",
        "--group",
        "-h",
        "--host",
        "-p",
        "--prompt",
        "-C",
        "--close-from",
        "-D",
        "--chdir",
        "-r",
        "--role",
        "-t",
        "--type",
        "-U",
        "--other-user",
        "-T",
        "--command-timeout",
    },
    "time": {"-o", "--output", "-f", "--format"},
}

_LAUNCHER_NO_EXEC: dict[str, set[str]] = {
    "command": {"-v", "-V"},
    "nohup": {"--help", "--version"},
    "sudo": {
        "-v",
        "-V",
        "-k",
        "-K",
        "-l",
        "--list",
        "-e",
        "--edit",
        "--validate",
        "--remove-timestamp",
        "--reset-timestamp",
        "--version",
        "--help",
    },
    "time": {"--help", "--version"},
}

_LAUNCHER_CHDIR_OPTIONS: dict[str, set[str]] = {
    "env": {"-C", "--chdir"},
    "sudo": {"-D", "--chdir"},
}


def _launcher_skip(
    name: str,
    tokens: list[str],
    index: int,
    base: Path | None,
) -> tuple[int, Path | None, str | None, bool]:
    """跳过 launcher 选项（含带值项与 --），无法证明时 fail-closed。

    R1 返工：此前只跳过 launcher 自身，``command -p git push ...``、
    ``env -i /usr/bin/git push ...``、``nohup -- git push ...`` 会把选项当作
    命令名，导致后续 git push 漏检。返回 (下一 token, cwd, error, 是否执行后续命令)。
    """
    flags = _LAUNCHER_FLAGS.get(name, set())
    values = _LAUNCHER_VALUE_OPTIONS.get(name, set())
    no_exec = _LAUNCHER_NO_EXEC.get(name, set())
    chdir_options = _LAUNCHER_CHDIR_OPTIONS.get(name, set())
    cursor = index + 1
    while cursor < len(tokens):
        token = tokens[cursor]
        if token == "--":
            return cursor + 1, base, None, True
        if not token.startswith("-") or token == "-":
            return cursor, base, None, True
        key, sep, value = token.partition("=")
        if token in no_exec or (sep and key in no_exec):
            return cursor + 1, base, None, False
        if token in flags or (sep and key in flags):
            cursor += 1
            continue
        if token in values or (sep and key in values):
            if sep:
                raw_value = value
                next_cursor = cursor + 1
            else:
                if cursor + 1 >= len(tokens):
                    return (
                        cursor,
                        base,
                        f"{name} 选项 {token} 缺少参数，保守拒绝",
                        False,
                    )
                raw_value = tokens[cursor + 1]
                next_cursor = cursor + 2
            if key in chdir_options:
                if _unresolved_path(raw_value):
                    return (
                        next_cursor,
                        base,
                        f"{name} 目录选项含动态变量，无法证明 push 仓库",
                        False,
                    )
                expanded = Path(
                    os.path.expandvars(raw_value.strip("'\""))
                ).expanduser()
                if base is None and not os.path.isabs(expanded):
                    return next_cursor, None, None, True
                base = _resolve_token_path(raw_value, base or Path("/"))
            if name == "env" and key in {"-S", "--split-string"}:
                return next_cursor, base, "env -S 分割字符串无法静态解析，保守拒绝", False
            cursor = next_cursor
            continue
        return cursor, base, f"{name} 选项 {token} 无法静态解析，保守拒绝", False
    return cursor, base, None, True


def _directory_builtin_target(
    name: str,
    tokens: list[str],
    index: int,
    base: Path | None,
) -> tuple[Path | None, str | None]:
    """解析 cd/pushd 目标；None 表示后续 cwd 不可证明（push 时 fail-closed）。"""
    cursor = index + 1
    while cursor < len(tokens):
        token = tokens[cursor]
        if token == "--":
            cursor += 1
            break
        if name == "pushd" and token == "-n":
            # pushd -n 只压栈不切目录
            return base, None
        if name == "pushd" and re.fullmatch(r"[+-]\d+", token):
            return None, None
        if name == "cd" and token in {"-L", "-P", "-e", "-@", "-Pe", "-LP"}:
            cursor += 1
            continue
        if token.startswith("-") and token != "-":
            return None, f"{name} 选项 {token} 无法静态解析，保守拒绝"
        break
    if cursor >= len(tokens):
        # cd 无参数走 HOME，pushd 无参数交换目录栈，均不可证明
        return None, None
    raw = tokens[cursor].strip("'\"")
    if raw == "-":
        return None, None
    if _unresolved_path(raw):
        return None, f"{name} 目标含动态变量，无法证明 push 仓库"
    expanded = Path(os.path.expandvars(raw)).expanduser()
    if base is None:
        if not os.path.isabs(expanded):
            return None, None
        return _resolve_token_path(raw, Path("/")), None
    return _resolve_token_path(raw, base), None


_ENV_DECLARE_BUILTINS = {"export", "declare", "typeset", "readonly", "local"}


def _git_risky_env_in_command(command: str) -> bool:
    """R2/R6：同一命令内前段的赋值/声明也会影响后续 git push（shell 状态持久）。

    逐段解析命令起始的赋值与 export/declare/typeset/readonly/local 声明内建；
    跳过声明自身选项（``-x``/``--export``/``-g``/``-a``/组合短选项/``--``），
    继续扫描被声明的 GIT_* 名称并 fail-closed，避免
    ``declare -x GIT_DIR=...; git push`` 跨段绕过。
    """
    for segment in _command_segments(command):
        tokens = _bash_tokens(segment)
        index = 0
        while index < len(tokens):
            raw = tokens[index]
            name = Path(raw.strip("'\"")).name
            if raw in _SHELL_KEYWORD_PREFIXES or name in _SHELL_KEYWORD_PREFIXES:
                index += 1
                continue
            if name in {"builtin", "command"}:
                # `builtin export ...` / `command -p export ...` 仍执行声明内建。
                index += 1
                while index < len(tokens) and tokens[index].startswith("-"):
                    index += 1
                continue
            if name in _ENV_DECLARE_BUILTINS:
                index += 1
                while index < len(tokens):
                    token = tokens[index]
                    if token == "--" or (
                        token.startswith("-") and token != "-"
                    ):
                        index += 1
                        continue
                    declaration = re.fullmatch(
                        r"([A-Za-z_][A-Za-z0-9_]*)(?:=.*)?", token
                    )
                    if declaration is None:
                        if any(marker in token for marker in ("$", "`", "(")):
                            # ANSI-C/参数展开可构造 GIT_* 名称，无法证明即拒绝。
                            return True
                        break
                    variable = declaration.group(1)
                    if variable in GIT_ENV_BRANCH_VARS or variable.startswith(
                        GIT_ENV_BRANCH_PREFIXES
                    ):
                        return True
                    index += 1
                continue
            assignment = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", raw)
            if assignment:
                variable = assignment.group(1)
                if variable in GIT_ENV_BRANCH_VARS or variable.startswith(
                    GIT_ENV_BRANCH_PREFIXES
                ):
                    return True
                index += 1
                continue
            break
    return False


def _git_config_injection_error(tokens: list[str]) -> str | None:
    """R2：git -c 或 --config-env 可注入 alias、remote.push 等改写推送目标。

    只扫描 git 子命令前的全局选项；键名大小写不敏感，不可证明键 fail-closed。
    """
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if not token.startswith("-") or token == "-":
            break
        key, sep, value = token.partition("=")
        config_value: str | None = None
        if token == "-c" and index + 1 < len(tokens):
            config_value = tokens[index + 1]
            index += 2
        elif token.startswith("-c") and not token.startswith("--") and len(token) > 2:
            config_value = token[2:]
            index += 1
        elif token == "--config-env" and index + 1 < len(tokens):
            config_value = tokens[index + 1]
            index += 2
        elif token.startswith("--config-env="):
            config_value = value
            index += 1
        elif key in GIT_GLOBAL_VALUE_OPTIONS or key in GIT_GLOBAL_REPO_OPTIONS:
            index += 1 if sep else 2
        else:
            index += 1
        if config_value is None:
            continue
        config_key = config_value.split("=", 1)[0].strip().lower()
        if config_key and any(
            config_key.startswith(prefix) for prefix in GIT_CONFIG_DENY_PREFIXES
        ):
            return f"git -c 或 --config-env 注入不可证明配置 {config_key}，保守拒绝"
    return None


def _git_push_segment_error(
    segment: str,
    base: Path | None,
    *,
    role: str,
    role_root: Path | None,
    depth: int,
    seen: set[str],
    allow_unobservable: bool = False,
    command_env_unprovable: bool = False,
    contract: Path | None = None,
) -> tuple[str | None, Path | None]:
    """分析单个命令段；返回 (deny reason, 段后 cwd；None 表示不可证明)。"""
    # MFP-0114：先按 shell 语法剔除未加引号的重定向片段，避免 `2>&1`/`> file`
    # 的目标被当作 refspec；带引号的同名词元保留为 refspec（fail-closed）。
    tokens = _bash_tokens(_strip_shell_redirects_text(segment))
    index = 0
    env_vars: set[str] = set()
    while index < len(tokens):
        raw = tokens[index]
        name = Path(raw.strip("'\"")).name
        if raw in _SHELL_KEYWORD_PREFIXES or name in _SHELL_KEYWORD_PREFIXES:
            index += 1
            continue
        if name in _LAUNCHER_PREFIXES:
            index, base, error, run_command = _launcher_skip(name, tokens, index, base)
            if error is not None:
                return error, base
            if not run_command:
                return None, base
            continue
        assignment = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", raw)
        if assignment:
            env_vars.add(assignment.group(1))
            index += 1
            continue
        break
    if index >= len(tokens):
        return None, base
    name = Path(tokens[index].strip("'\"")).name
    rest = tokens[index + 1 :]
    if name in {"cd", "pushd"}:
        target, error = _directory_builtin_target(name, tokens, index, base)
        if error is not None:
            return error, base
        return None, target
    if name == "popd":
        # 目录栈内容无法静态证明；若后续未用 cd/pushd 复位，push 时 fail-closed。
        return None, None
    if name in BASH_SHELLS:
        nested = _nested_shell_parts(tokens, index)
        if nested is None:
            return None, base
        nested_command, next_index = nested
        if next_index < len(tokens):
            # `bash -c git push origin x`（无引号）：剩余 token 属于嵌套命令
            nested_command = " ".join(tokens[next_index - 1 :])
        return (
            _git_push_command_error(
                nested_command,
                base,
                role=role,
                role_root=role_root,
                depth=depth + 1,
                seen=seen,
                allow_unobservable=allow_unobservable,
                command_env_unprovable=command_env_unprovable,
                contract=contract,
            ),
            base,
        )
    if name == "eval":
        return (
            _git_push_command_error(
                " ".join(rest),
                base,
                role=role,
                role_root=role_root,
                depth=depth + 1,
                seen=seen,
                allow_unobservable=allow_unobservable,
                command_env_unprovable=command_env_unprovable,
                contract=contract,
            ),
            base,
        )
    if name == "alias":
        if re.search(r"\bgit\b[\s\S]*\bpush\b", segment):
            return "alias 定义包含 git push，无法证明目标，保守拒绝", base
        return None, base
    if name in {"xargs", "find"}:
        if any(Path(item.strip("'\"")).name == "git" for item in rest):
            return f"{name} 调用 git，无法证明 push 目标，保守拒绝", base
        return None, base
    if re.fullmatch(r"python[0-9.]*", name) or name in {"uv", "python"}:
        compact = re.sub(r"[\s'\"+_\[\](),;:`]+", "", segment.lower())
        if "gitpush" in compact:
            return "解释器内联 git push，无法静态证明目标，保守拒绝", base
        if "git" in compact and "push" in compact and any(
            marker in compact
            for marker in (
                "subprocess",
                "ossystem",
                "popen",
                "importlib",
                "getattr",
                "__import__",
                "run",
                "call",
            )
        ):
            return "解释器内联 git push，无法静态证明目标，保守拒绝", base
        return None, base
    if name != "git":
        return None, base
    lowered = segment.lower()
    if "push" in lowered and (
        DYNAMIC_REF_RE.search(segment) or "<(" in segment or ">(" in segment
    ):
        return "git 命令含动态替换，无法证明 push 目标，保守拒绝", base
    config_error = _git_config_injection_error(tokens[index:])
    if config_error is not None:
        return config_error, base
    sub_index = index + 1
    repo = base
    unprovable = False
    while sub_index < len(tokens):
        token = tokens[sub_index]
        if token == "--":
            sub_index += 1
            break
        if token in GIT_GLOBAL_VALUE_OPTIONS or token in GIT_GLOBAL_REPO_OPTIONS:
            if token == "-C":
                if sub_index + 1 >= len(tokens):
                    return "git -C 缺少路径", base
                raw = tokens[sub_index + 1].strip("'\"")
                if _unresolved_path(raw):
                    return "git -C 路径含动态变量，无法证明当前分支", base
                expanded = Path(os.path.expandvars(raw)).expanduser()
                if os.path.isabs(expanded):
                    repo = _resolve_token_path(raw, Path("/"))
                elif repo is None:
                    # pushd/popd 后相对 -C 无法证明
                    unprovable = True
                else:
                    repo = _resolve_token_path(raw, repo)
            elif token in GIT_GLOBAL_UNPROVABLE_OPTIONS:
                unprovable = True
            sub_index += 2
            continue
        if token.startswith("--") and "=" in token:
            key = token.split("=", 1)[0]
            if key in GIT_GLOBAL_VALUE_OPTIONS or key in GIT_GLOBAL_REPO_OPTIONS:
                if key in GIT_GLOBAL_UNPROVABLE_OPTIONS:
                    unprovable = True
                sub_index += 1
                continue
        if token.startswith("-"):
            sub_index += 1
            continue
        break
    if sub_index >= len(tokens):
        return None, base
    subcommand = tokens[sub_index].strip("'\"")
    sub_args = rest[sub_index - index :]
    env_unprovable = (
        command_env_unprovable
        or bool(env_vars & GIT_ENV_BRANCH_VARS)
        or any(
            variable.startswith(prefix)
            for variable in env_vars
            for prefix in GIT_ENV_BRANCH_PREFIXES
        )
    )
    if subcommand == "push":
        if env_unprovable or unprovable:
            return "git push 带 GIT_* / --git-dir 等环境或全局选项，无法证明当前分支，保守拒绝", base
        if repo is None:
            return "pushd 或 popd 后无法证明 git push 目录，保守拒绝", base
        return (
            _git_push_args_error(
                sub_args,
                repo,
                role=role,
                role_root=role_root,
                allow_unobservable=allow_unobservable,
                contract=contract,
            ),
            base,
        )
    if subcommand == "config":
        # R5：持久化配置写入是 push 主线，不是只读查询；安全键仍允许。
        if env_unprovable or unprovable:
            return "git config 带 GIT_* / --git-dir 等环境或全局选项，无法证明写入目标，保守拒绝", base
        return _git_config_write_error(sub_args), base
    if env_unprovable:
        return "git 命令带 GIT_* 环境，无法排除 alias/配置注入，保守拒绝", base
    if unprovable:
        return "git 全局选项使仓库不可证明，无法排除 alias 改写，保守拒绝", base
    if subcommand in GIT_PUSH_CAPABLE_SUBCOMMANDS:
        return f"git {subcommand} 可执行推送/任意命令，无法证明目标，保守拒绝", base
    if subcommand not in GIT_KNOWN_SUBCOMMANDS:
        return f"未知 git 子命令/alias {subcommand}，无法证明不会推送，保守拒绝", base
    if subcommand == "remote":
        remote_error = _git_remote_mutation_error(sub_args)
        if remote_error is not None:
            return remote_error, base
    alias_error = _git_alias_error(repo, subcommand)
    if alias_error is not None:
        return alias_error, base
    return None, base


def _git_push_command_error(
    command: str,
    cwd: Path | None,
    *,
    role: str,
    role_root: Path | None,
    depth: int = 0,
    seen: set[str] | None = None,
    allow_unobservable: bool = False,
    command_env_unprovable: bool = False,
    contract: Path | None = None,
) -> str | None:
    """分析 shell 命令（含嵌套 shell/eval/操作符）中的 git push；保守 fail-closed。"""
    if seen is None:
        seen = set()
    if depth > MAX_SHELL_DEPTH or command in seen:
        return "嵌套 shell 过深或循环，保守拒绝"
    seen.add(command)
    risky_env = command_env_unprovable or _git_risky_env_in_command(command)
    base = cwd
    for segment in _command_segments(command):
        error, base = _git_push_segment_error(
            segment,
            base,
            role=role,
            role_root=role_root,
            depth=depth,
            seen=seen,
            allow_unobservable=allow_unobservable,
            command_env_unprovable=risky_env,
            contract=contract,
        )
        if error is not None:
            return error
    return None


def _manager_source_denied(path: Path, workspace_root: Path | None) -> bool:
    if workspace_root is None:
        return False
    local = _load_yaml(workspace_root / ".meta-flow" / "workspace.yaml")
    for item in local.get("subprojects") or []:
        sub = (workspace_root / str(item.get("path") or "")).resolve()
        if path == sub or sub in path.parents:
            relative = path.relative_to(sub).as_posix()
            if relative.startswith(("src/", "tests/", "lib/", "app/", "packages/")):
                return True
    return False


DESIGNER_CONTRACT_FILES = {"templates/DESIGN-PACKAGE.md"}


def _designer_contract_write(relative: str) -> bool:
    """designer 可写 contract 设计区：architecture/、specs/、P2 设计包、DP 模板。"""
    rel = relative.replace("\\", "/").lstrip("/")
    if rel.startswith(("architecture/", "specs/")):
        return True
    if rel in DESIGNER_CONTRACT_FILES:
        return True
    parts = rel.split("/")
    return (
        len(parts) >= 4
        and parts[0] == "roadmap"
        and re.fullmatch(r"R\d+", parts[1]) is not None
        and parts[2] == "phases"
        and parts[3] == "P2"
    )


def _bash_decision(payload: dict[str, Any], cwd: Path) -> dict[str, Any] | None:
    """Bash 路径策略与审计（BUG-0014/R7/R8/R10/R11）。

    覆盖常见读写命令、重定向、引号/绝对路径，展开 `$HOME` 等变量并递归解析
    `sh -c`/`bash -c`；无法安全解析的变量/命令替换/嵌套过深且涉及路径时保守
    deny。契约/交付/读预算 deny 区不放宽；本地 `.meta-flow/improvements/MFP-*.yaml`
    作为受控 write 白名单（带审计）。允许/拒绝持久化到 READ-LOG。
    """
    role, role_root = _resolve_role(cwd, payload.get("session_id"))
    if role == "unbound":
        return None
    tool_input = payload.get("tool_input") or {}
    command = str(tool_input.get("command") or "") if isinstance(tool_input, dict) else ""
    if not command.strip():
        return None
    paths, write_paths, unsafe = _bash_extract(command, cwd)
    try:
        contract = resolve_contract(role_root or cwd)
    except Exception:
        contract = None
    workspace_root = find_workspace_root(role_root or cwd)
    if contract is None:
        if role in {"worker", "designer", "manager"}:
            return _deny_with_hint(
                "无法解析 contract/工作区绑定（install.yaml 的 workspace_root 缺失、"
                "目录不在工作区或绑定不一致）；guard 对 Bash fail-closed。"
                "请从工作区根/子项目目录运行；子项目绑定漂移由 manager 运行 "
                "mf install worker --workspace-root <根> --contract-dir <contract> 修复",
                contract=None,
                role=role,
                role_root=role_root,
            )
        return None
    role_identity = _role_project_identity(
        role, role_root, cwd, payload.get("session_id")
    )
    project_id = (role_identity or {}).get("project_id")
    project_kind = (role_identity or {}).get("project_kind")
    anchor_error = _anchor_identity_error(cwd, payload.get("session_id"))
    if anchor_error is not None:
        _audit_guard(
            contract,
            role=role,
            task="无",
            tool="Bash",
            decision="deny",
            command=command,
            reason=anchor_error,
            project_id=project_id,
        )
        return _deny_with_hint(
            anchor_error, contract=contract, role=role, role_root=role_root
        )
    delivery = _worker_delivery(role_root) if role == "worker" else None
    tasks: list[dict[str, Any]] = []
    if role == "worker" and delivery:
        tasks = _active_tasks(contract, delivery)
    elif role == "designer":
        tasks = _designer_tasks(contract)
    audit_task = str(tasks[0].get("id")) if tasks else "无"
    authorized_external = False
    # ROLE-R18：外部/不可逆动作仅 manager/maintainer 可经用户确认授权执行；
    # designer/worker 不具备外部动作授权（git push 仍由 branch guard 校验当前分支）。
    external = _external_action(command)
    if external == "python -c 外部动作":
        lowered = command.lower()
        if "git" in lowered and "push" in lowered:
            # 交给 branch guard 的解释器内联 push 校验（fail-closed）
            external = "git push"
    if external is not None:
        if role in {"designer", "worker"} and external in {
            "network",
            "install",
            "deploy",
            "credentials",
        }:
            _audit_guard(
                contract,
                role=role,
                task=audit_task,
                tool="Bash",
                decision="deny",
                command=command,
                reason=f"{role} 无外部动作授权: {external}",
                project_id=project_id,
            )
            return _deny_with_hint(
                f"{role} 不具备外部动作授权（{external}）："
                "外部/不可逆动作仅 manager/maintainer 可在用户显式确认后执行；"
                "无授权 BLOCKED，不得静默执行",
                contract=contract,
                role=role,
                role_root=role_root,
            )
        if role in {"designer", "worker"} and (
            external == "python -c 外部动作"
            or external == "无法判定的嵌套外部动作"
            or str(external).startswith("mf ")
        ):
            _audit_guard(
                contract,
                role=role,
                task=audit_task,
                tool="Bash",
                decision="deny",
                command=command,
                reason=f"{role} 无外部动作授权: {external}",
                project_id=project_id,
            )
            return _deny_with_hint(
                f"{role} 不具备外部动作授权（{external}）："
                "外部/不可逆动作仅 manager/maintainer 可在用户显式确认后执行；"
                "无授权 BLOCKED，不得静默执行",
                contract=contract,
                role=role,
                role_root=role_root,
            )
        if role in {"manager", "maintainer"} and not _external_authorization_valid(
            workspace_root, external
        ):
            _audit_guard(
                contract,
                role=role,
                task=audit_task,
                tool="Bash",
                decision="deny",
                command=command,
                reason=f"外部动作 {external} 未获用户授权",
                project_id=project_id,
            )
            return _deny_with_hint(
                f"{role} 外部动作（{external}）需要用户显式授权："
                "请在用户终端运行 mf maintainer authorize-external "
                f"--action \"{external}\" --reason <原因>（短时有效），"
                "或由用户直接在终端执行；无授权 BLOCKED，不得静默执行",
                contract=contract,
                role=role,
                role_root=role_root,
            )
        if role in {"manager", "maintainer"}:
            authorized_external = True
    admin_action = _role_admin_action(command)
    if admin_action is not None:
        maintainer_only = admin_action in {"mf role grant", "mf role revoke"}
        allowed = role == "maintainer" if maintainer_only else role in {
            "manager",
            "maintainer",
        }
        if not allowed:
            who = "maintainer" if maintainer_only else "manager/maintainer"
            reason = (
                f"{admin_action} 只允许 {who} 执行；当前角色 {role} "
                "（被授权方不得自行提权/授权，ROLE-R18/R19）"
            )
            _audit_guard(
                contract,
                role=role,
                task=audit_task,
                tool="Bash",
                decision="deny",
                command=command,
                reason=reason,
                project_id=project_id,
            )
            return _deny_with_hint(
                reason, contract=contract, role=role, role_root=role_root
            )
    # SP-04：可证明解析的 git push 只允许当前分支（fail-closed）。
    # maintainer 已获用户显式外部授权时视为“用户显式授权 push”（uncovered 范围），
    # 仅在无法观察当前分支时豁免；可观察仓库仍校验目标 = 当前分支。
    push_error = _git_push_command_error(
        command,
        cwd,
        role=role,
        role_root=role_root,
        allow_unobservable=authorized_external,
        contract=contract,
    )
    if push_error is not None:
        _audit_guard(
            contract,
            role=role,
            task=audit_task,
            tool="Bash",
            decision="deny",
            command=command,
            reason=push_error,
            project_id=project_id,
        )
        return _deny_with_hint(
            push_error, contract=contract, role=role, role_root=role_root
        )
    write_all = bool(write_paths) or _bash_write_heuristic(command)
    read_like = _bash_read_like(command)
    max_bytes = _read_budget(contract, role)
    if _help_only_command(command):
        # GUARD-R02：mf 子命令 help 是只读帮助，不按外部动作或写命令误判
        _audit_guard(
            contract,
            role=role,
            task=audit_task,
            tool="Bash",
            decision="allow",
            command=command,
            project_id=project_id,
        )
        return None
    if _session_hook_command(command) or _anchor_api_command(command):
        # 防止 AI 通过 Bash 手动触发 SessionStart 锚点写入或直接调用锚点 API
        return _deny_with_hint(
            "SessionStart hook / 锚点写入 API 只能由宿主 SessionStart 或用户终端 "
            "mf role --as 调用，不能通过 Bash/解释器手动执行",
            contract=contract,
            role=role,
            role_root=role_root,
        )
    if write_all and any(_is_anchor_path(item) for item in write_paths):
        # 锚点只由 SessionStart hook / 用户终端 mf role --as 通过 CLI 写入；
        # 任何工具层直接写（含 manager 委托）都拒绝，防止伪造角色。
        # MFP-0037：maintainer 是最高维护权限，允许删除遗留锚点（降权清理），
        # 但仍禁止创建/改写锚点内容。
        if not (role == "maintainer" and _anchor_delete_command(command, write_paths)):
            return _deny_with_hint(
                "会话角色锚点只能由 SessionStart 或用户终端 mf role --as 写入；"
                "maintainer 仅可删除遗留锚点文件",
                contract=contract,
                role=role,
                role_root=role_root,
            )
    if write_all and any(_is_external_auth_path(item) for item in write_paths):
        return _deny_with_hint(
            "外部动作授权只能由用户在终端运行 mf maintainer authorize-external 写入；"
            "AI/工具层不得伪造",
            contract=contract,
            role=role,
            role_root=role_root,
        )
    if write_all and any(identity.is_grant_path(item) for item in write_paths):
        return _deny_with_hint(
            "designer grant 只能由 maintainer 在用户终端运行 mf role grant/revoke 写入；"
            "AI/工具层不得伪造或自授权",
            contract=contract,
            role=role,
            role_root=role_root,
        )
    if not write_all and _readonly_mf_command(command):
        # 纯只读 expand/show：路径授权、grant 校验与 READ-LOG 由
        # context/archive 命令负责，不把路径参数误判为 Bash 写入（MFP-0025/0027/0051）。
        _audit_guard(
            contract,
            role=role,
            task=audit_task,
            tool="Bash",
            decision="allow",
            paths=[str(path) for path in paths],
            command=command,
            parsed=[str(path) for path in paths],
            project_id=project_id,
        )
        return None
    deny_reason: str | None = None
    audit_paths = [str(path) for path in paths]
    parsed_paths = audit_paths

    if role == "worker" and unsafe:
        deny_reason = (
            "无法安全解析 shell 路径（变量/命令替换/嵌套 shell），保守拒绝"
        )

    # BUG-0032：生产 maintainer 不能借变量/命令替换/eval 隐藏跨项目目标；
    # 无法静态证明写/读目标属于本项目时 fail-closed。
    if (
        deny_reason is None
        and role == "maintainer"
        and project_kind == "production"
        and unsafe
        and (write_all or read_like or SECOND_EVAL_RE.search(command))
    ):
        deny_reason = (
            "生产 maintainer 无法安全解析 shell 路径（变量/命令替换/嵌套 shell/"
            "eval/source），保守拒绝；请使用显式路径"
        )

    if deny_reason is None and not paths:
        return None

    for path in paths:
        if deny_reason is not None:
            break
        if role == "worker" and _impl_wt_path(path):
            deny_reason = (
                "旧 .impl-wt 工作副本路径不可读/写（fail-closed）；"
                "请使用当前交付库路径，不得用旧副本扩大读取边界"
            )
            break
        global_write = (
            _global_home_write_error(
                path,
                role=role,
                project_id=project_id,
                project_kind=project_kind,
            )
            if write_all
            else None
        )
        if global_write is not None:
            deny_reason = global_write
            break
        if path.is_relative_to(_global_home()):
            # 全局 ~/.meta-flow 路径由 _global_home_write_error 统一判定；
            # 非写读取模板/agent 放行，不进入项目路径策略。
            continue
        if write_all:
            isolation = _maintainer_project_isolation_error(
                path, role, project_kind, project_id
            )
            if isolation is not None:
                deny_reason = isolation
                break
            cross_error = _cross_project_write_error(path, role, project_id)
            if cross_error is not None:
                deny_reason = cross_error
                break
            mfp_error = _production_mfp_write_error(path, role, project_kind)
            if mfp_error is not None:
                deny_reason = mfp_error
                break
        else:
            isolation = _maintainer_read_isolation_error(
                path, role, project_kind, project_id
            )
            if isolation is not None:
                deny_reason = isolation
                break
        if path.is_relative_to(contract):
            relative = path.relative_to(contract).as_posix()
            if role == "manager":
                if relative.startswith("archive/") or (
                    write_all and relative.startswith("state/")
                ):
                    deny_reason = f"manager Bash 不能直接访问 {relative}"
                continue
            if role == "maintainer":
                # maintainer root：contract/delivery/workspace/archive 读写执行，
                # 仅保留锚点写入限制（角色来源防伪造）与非阻断审计。
                continue
            if role == "designer":
                if relative.startswith("archive/") and not write_all:
                    deny_reason = (
                        "designer 不直接访问 archive/**；默认 deny，用户 grant 后 "
                        "用 mf archive show/export --grant"
                    )
                    continue
                own_design_task = _bundle_match(relative, tasks)
                grants_root = find_workspace_root(role_root or cwd) or role_root
                granted = (
                    grants_root is not None
                    and write_all
                    and identity.grant_scope_allows(
                        grants_root, str(path), "Bash"
                    )
                )
                if (
                    write_all
                    and not granted
                    and not _designer_contract_write(relative)
                    and not (
                        own_design_task is not None
                        and _contract_process_write(relative)
                    )
                ):
                    deny_reason = f"designer 只能写 contract 设计区/本任务流程文件: {relative}"
                    continue
                if read_like and path.is_file() and path.stat().st_size > max_bytes:
                    deny_reason = (
                        f"{path.name} 超过 designer 读预算 {max_bytes}B；"
                        "请用 mf context expand <path> --reason packet_missing"
                    )
                continue
            if role == "worker":
                if role_root is None:
                    deny_reason = (
                        "worker 无交付根绑定；请从交付库目录运行，"
                        "或在 CLI 任务命令中使用 --project-dir 指定交付库"
                    )
                    continue
                if not delivery:
                    deny_reason = f"交付库缺少 delivery.yaml，无法确定任务作用域: {role_root}"
                    continue
                own = _bundle_match(relative, tasks)
                review_target = _review_target_match(relative, tasks)
                review_output = _review_output_match(relative, tasks)
                review_scope = _review_scope_match(
                    relative,
                    tasks,
                    contract,
                    session_id=payload.get("session_id"),
                )
                verifier_output = _verifier_bundle_match(relative, tasks)
                if not (
                    own
                    or review_target
                    or review_output
                    or review_scope
                    or verifier_output
                ):
                    deny_reason = (
                        "worker Bash 只能访问任务包/自己的 bundle、"
                        "评审任务的目标 bundle、review/verify review_scope "
                        "或返工任务的评审输出"
                    )
                    continue
                if review_output is not None and not (own or review_target):
                    if write_all or Path(relative).name not in {
                        "review.md",
                        "review-handoff.md",
                    }:
                        deny_reason = f"返工任务只能读评审输出: {relative}"
                        continue
                if verifier_output is not None and not (own or review_target):
                    if write_all:
                        deny_reason = f"返工任务只能只读验证报告: {relative}"
                        continue
                if write_all and not _task_process_write(
                    relative,
                    own or {},
                    session_id=payload.get("session_id"),
                ):
                    deny_reason = f"worker Bash 只能写任务 bundle 流程文件: {relative}"
                    continue
                if (
                    read_like
                    and path.is_file()
                    and path.stat().st_size > max_bytes
                ):
                    deny_reason = (
                        f"{path.name} 超过 worker 读预算 {max_bytes}B；"
                        "请用 mf context expand <path> --reason packet_missing"
                    )
                continue
        if role == "designer":
            if write_all:
                grants_root = find_workspace_root(role_root or cwd) or role_root
                if grants_root is not None and identity.grant_scope_allows(
                    grants_root, str(path), "Bash"
                ):
                    continue
                deny_reason = (
                    "designer 只能写 contract 设计区；不能写子项目源码/交付库"
                )
                continue
            if read_like and path.is_file() and path.stat().st_size > max_bytes:
                deny_reason = (
                    f"{path.name} 超过 designer 读预算 {max_bytes}B；"
                    "请用 mf context expand <path> --reason packet_missing"
                )
            continue
        if role == "worker":
            if role_root is None:
                if workspace_root is not None and path.is_relative_to(workspace_root):
                    deny_reason = "worker 无交付根绑定；请从交付库目录运行"
                continue
            if path.is_relative_to(role_root):
                relative = path.relative_to(role_root).as_posix()
                if write_all and not _delivery_write_allowed(
                    relative, tasks, base=role_root
                ):
                    deny_reason = f"worker Bash 写入不在任务 allowed_paths 内: {relative}"
                    continue
                if (
                    not write_all
                    and read_like
                    and not _delivery_read_allowed(
                        relative,
                        tasks,
                        base=role_root,
                        session_id=payload.get("session_id"),
                    )
                ):
                    deny_reason = (
                        "worker Bash 只能读当前任务 allowed_paths/review_scope "
                        f"内的交付库文件: {relative}"
                    )
                    continue
                reviewed = _review_scope_match(
                    relative,
                    tasks,
                    contract,
                    base=role_root,
                    session_id=payload.get("session_id"),
                )
                if (
                    read_like
                    and reviewed is None
                    and path.is_file()
                    and path.stat().st_size > max_bytes
                ):
                    deny_reason = (
                        f"{path.name} 超过 worker 读预算 {max_bytes}B；"
                        "请用 mf context expand <path> --reason packet_missing"
                    )
                continue
            if workspace_root is not None and path.is_relative_to(workspace_root):
                if _cross_project_write_denied(path, tasks, workspace_root):
                    deny_reason = (
                        "cross_subproject 任务对声明子项目只读/测试，写拒绝: "
                        f"{path}"
                    )
                elif not write_all and _cross_project_read_allowed(
                    path, tasks, workspace_root
                ):
                    continue
                else:
                    deny_reason = "worker 不读/写其他交付库或工作区"
            continue
        if role == "manager":
            if _manager_source_denied(path, workspace_root):
                deny_reason = "manager 不直接读交付库源码"
            continue
        if role == "maintainer":
            continue

    _audit_guard(
        contract,
        role=role,
        task=audit_task,
        tool="Bash",
        decision="deny" if deny_reason else "allow",
        paths=audit_paths,
        reason=deny_reason,
        command=command,
        parsed=parsed_paths,
        unsafe=unsafe,
        project_id=project_id,
    )
    if deny_reason is not None:
        target = None
        if write_all and write_paths:
            target = sorted(str(item) for item in write_paths)[0]
        elif audit_paths:
            target = audit_paths[0]
        return _deny_with_hint(
            deny_reason,
            contract=contract,
            role=role,
            role_root=role_root,
            target=target,
        )
    return None


def pretool_decision(payload: dict[str, Any]) -> dict[str, Any] | None:
    tool = str(payload.get("tool_name") or "")
    cwd = Path(str(payload.get("cwd") or os.getcwd())).expanduser().resolve()
    if tool == "Bash":
        return _bash_decision(payload, cwd)
    if tool not in READ_TOOLS | WRITE_TOOLS:
        return None
    path = _hook_path(payload, cwd)
    if path is None:
        return None
    role, role_root = _resolve_role(cwd, payload.get("session_id"))
    if role == "unbound":
        return None
    try:
        contract = resolve_contract(role_root or cwd)
    except Exception:
        contract = None
    workspace_root = find_workspace_root(role_root or cwd)
    if contract is None:
        if role in {"worker", "designer", "manager"}:
            return _deny_with_hint(
                "无法解析 contract/工作区绑定（install.yaml 的 workspace_root 缺失、"
                "目录不在工作区或绑定不一致）；guard fail-closed，拒绝工具调用。"
                "请从工作区根/子项目目录运行；子项目绑定漂移由 manager 运行 "
                "mf install worker --workspace-root <根> --contract-dir <contract> 修复",
                contract=None,
                role=role,
                role_root=role_root,
            )
        return None
    delivery = _worker_delivery(role_root) if role == "worker" else None
    tasks: list[dict[str, Any]] = []
    if role == "worker" and delivery:
        tasks = _active_tasks(contract, delivery)
    elif role == "designer":
        tasks = _designer_tasks(contract)
    audit_task = str(tasks[0].get("id")) if tasks else "无"
    anchor_error = _anchor_identity_error(cwd, payload.get("session_id"))
    role_identity = _role_project_identity(
        role, role_root, cwd, payload.get("session_id")
    )
    project_id = (role_identity or {}).get("project_id")
    project_kind = (role_identity or {}).get("project_kind")
    read_input = payload.get("tool_input") if tool in READ_TOOLS else None
    read_input = read_input if isinstance(read_input, dict) else {}
    read_segment = _read_segment_requested(read_input)

    def display(item: Path) -> str:
        try:
            return item.relative_to(contract).as_posix()
        except ValueError:
            return str(item)

    def audit(decision: str, reason: str | None = None) -> None:
        _audit_guard(
            contract,
            role=role,
            task=audit_task,
            tool=tool,
            decision=decision,
            path=display(path),
            reason=reason,
            project_id=project_id,
            offset=read_input.get("offset") if read_segment else None,
            limit=read_input.get("limit") if read_segment else None,
            bytes=path.stat().st_size if path.is_file() else None,
        )

    def allow() -> None:
        audit("allow")
        return None

    def deny(reason: str) -> dict[str, Any]:
        audit("deny", reason)
        return _deny_with_hint(
            reason,
            contract=contract,
            role=role,
            role_root=role_root,
            target=display(path),
        )

    if role == "worker" and _impl_wt_path(path):
        return deny(
            "旧 .impl-wt 工作副本路径不可读/写（fail-closed）；"
            "请使用当前交付库路径，不得用旧副本扩大读取边界"
        )
    if anchor_error is not None:
        return deny(anchor_error)
    if tool in READ_TOOLS:
        read_isolation = _maintainer_read_isolation_error(
            path, role, project_kind, project_id
        )
        if read_isolation is not None:
            return deny(read_isolation)
    if tool in READ_TOOLS and path.is_file():
        max_bytes = _read_budget(contract, role)
        segment_error = _read_segment_error(
            path, read_input, size=path.stat().st_size
        )
        if segment_error is not None:
            return deny(segment_error)
        exempt = read_segment
        if role == "worker":
            if path.is_relative_to(contract):
                relative = path.relative_to(contract).as_posix()
                if (
                    _bundle_match(relative, tasks) is not None
                    or _review_target_match(relative, tasks) is not None
                    or _review_output_match(relative, tasks) is not None
                ):
                    exempt = True
            elif role_root is not None and path.is_relative_to(role_root):
                exempt = exempt or (
                    _review_scope_match(
                        path.relative_to(role_root).as_posix(),
                        tasks,
                        contract,
                        base=role_root,
                        session_id=payload.get("session_id"),
                    )
                    is not None
                )
        if not exempt and path.stat().st_size > max_bytes:
            return deny(
                f"{path.name} 超过 {role} 读预算 {max_bytes}B；"
                "请用 mf context expand <path> --reason packet_missing 分段读取"
            )

    if tool in WRITE_TOOLS:
        if _is_anchor_path(path):
            return deny(
                "会话角色锚点只能由 SessionStart 或用户终端 mf role --as 写入"
            )
        if _is_external_auth_path(path):
            return deny(
                "外部动作授权只能由用户在终端运行 mf maintainer authorize-external 写入"
            )
        if identity.is_grant_path(path):
            return deny(
                "designer grant 只能由 maintainer 在用户终端运行 mf role grant/revoke "
                "写入；AI/工具层不得伪造或自授权"
            )
        global_write = _global_home_write_error(
            path, role=role, project_id=project_id, project_kind=project_kind
        )
        if global_write is not None:
            return deny(global_write)
        if path.is_relative_to(_global_home()):
            return allow()
        write_isolation = _maintainer_project_isolation_error(
            path, role, project_kind, project_id
        )
        if write_isolation is not None:
            return deny(write_isolation)
        cross_error = _cross_project_write_error(path, role, project_id)
        if cross_error is not None:
            return deny(cross_error)
        mfp_error = _production_mfp_write_error(path, role, project_kind)
        if mfp_error is not None:
            return deny(mfp_error)
        if path.is_relative_to(contract):
            relative = path.relative_to(contract).as_posix()
            if role == "maintainer":
                # DP-ROLE-01：root 可写 contract/archive/state（直接改派生状态
                # 允许但写审计；锚点/外部授权文件已在上面单独拒绝）。
                return allow()
            if relative.startswith("archive/"):
                return deny("archive 只读；写入请通过版本关闭流程")
            if relative.startswith("state/"):
                return deny("state 由 mf 派生写入，禁止直接改")
            if role == "designer":
                if relative.startswith("archive/"):
                    return deny("archive 只读；designer 不直接写归档")
                if _designer_contract_write(relative):
                    return allow()
                grants_root = find_workspace_root(role_root or cwd) or role_root
                if grants_root is not None and identity.grant_scope_allows(
                    grants_root, str(path), "Write"
                ):
                    return allow()
                if (
                    _bundle_match(relative, tasks) is not None
                    and _contract_process_write(relative)
                ):
                    return allow()
                return deny(
                    "designer 只能写 contract 设计区/本任务流程文件；"
                    "角色切换请在用户终端运行 mf role --as <role> --reason <原因>"
                )
            if role == "worker":
                if role_root is None:
                    return deny(
                        "worker 无交付根绑定；请从交付库目录运行，"
                        "或在 CLI 任务命令中使用 --project-dir 指定交付库"
                    )
                if not delivery:
                    return deny(
                        f"交付库缺少 delivery.yaml，无法确定任务作用域: {role_root}"
                    )
                task = _bundle_match(relative, tasks)
                if task is None:
                    return deny(
                        "worker 只能写自己 in_progress 任务的 bundle；"
                        "提交后不可编辑；review NEEDS_REWORK 后用 mf task rework <id> 开始，"
                        "不要用 mf task start"
                    )
                stage = _task_current_stage(task)
                if (
                    stage is not None
                    and _stage_readonly(stage)
                    and not _stage_session_match(stage, payload.get("session_id"))
                ):
                    return deny(
                        "评审阶段流程文件只能由该阶段评审会话写入"
                        "（阶段 independence session 不一致，fail-closed）"
                    )
                if not _task_process_write(
                    relative, task, session_id=payload.get("session_id")
                ):
                    return deny("worker 不能写契约基线或其他任务")
                return allow()
            if role == "manager":
                if _manager_source_denied(path, workspace_root):
                    return deny("manager 不直接改交付库源码")
                return allow()
            return deny("当前角色不能写契约库")
        if role == "designer":
            grants_root = find_workspace_root(role_root or cwd) or role_root
            if grants_root is not None and identity.grant_scope_allows(
                grants_root, str(path), "Write"
            ):
                return allow()
            return deny(
                "designer 只能写 contract 设计区（architecture/specs/P2）；"
                "不能写子项目源码或交付库"
            )
        if role == "worker":
            root = role_root
            if root is None:
                return deny(
                    "worker 无交付根绑定；请从交付库目录运行，"
                    "或在 CLI 任务命令中使用 --project-dir 指定交付库"
                )
            if not delivery:
                return deny(f"交付库缺少 delivery.yaml，无法确定任务作用域: {root}")
            if path.is_relative_to(root):
                relative = path.relative_to(root).as_posix()
                for task in tasks:
                    if _matches(
                        relative, [str(item) for item in task.get("forbidden") or []]
                    ):
                        return deny(f"路径在任务 forbidden 内: {relative}")
                # R10/MFP-0025/MFP-0030：本地 MFP、当前任务本地副本与
                # 构建产物（gitignored 运行时目录）是受控 write 白名单，
                # 带审计；其余仍只允许 allowed_paths。
                if _delivery_write_allowed(relative, tasks, base=root):
                    return allow()
                return deny(
                    "worker 写入不在当前任务 allowed_paths 内；提交后不可编辑；"
                    "review NEEDS_REWORK 自动回流后用 mf task rework <id> 开始；"
                    "本地 MFP 可写 .meta-flow/improvements/MFP-*.yaml"
                )
            if _cross_project_write_denied(path, tasks, workspace_root):
                return deny(
                    "cross_subproject 任务对声明子项目只读/测试；写入一律拒绝"
                )
            return deny("worker 只能写自己的交付库")
        if role == "manager":
            if _manager_source_denied(path, workspace_root):
                return deny("manager 不直接改交付库源码")
            return allow()
        if role == "maintainer":
            global_root = Path(
                os.environ.get("META_FLOW_HOME", Path.home() / ".meta-flow")
            ).resolve()
            if path.is_relative_to(global_root):
                return allow()
            # MFP-0037：maintainer 需要维护 manifest.source_dir 指向的工具源码仓库
            if any(path.is_relative_to(root) for root in _maintainer_source_roots()):
                return allow()
            # DP-ROLE-01：maintainer root 可读写 contract/delivery/workspace。
            if role_root is not None and path.is_relative_to(role_root):
                return allow()
            return allow()
        return allow()

    # Read / Grep / Glob
    if path.is_relative_to(contract):
        relative = path.relative_to(contract).as_posix()
        if role == "manager":
            if relative.startswith("archive/"):
                return deny("archive 默认 deny；用户 grant 后用 mf archive show/export --grant")
            return allow()
        if role == "worker":
            if relative == "state/current.json":
                return allow()
            if role_root is None:
                return deny(
                    "worker 无交付根绑定；请从交付库目录运行，"
                    "或在 CLI 任务命令中使用 --project-dir 指定交付库"
                )
            if not delivery:
                return deny(
                    f"交付库缺少 delivery.yaml，无法确定任务作用域: {role_root}"
                )
            if _bundle_match(relative, tasks) is not None:
                return allow()
            if _review_target_match(relative, tasks) is not None:
                return allow()
            if (
                _review_scope_match(
                    relative,
                    tasks,
                    contract,
                    session_id=payload.get("session_id"),
                )
                is not None
            ):
                return allow()
            if _verifier_bundle_match(relative, tasks) is not None:
                return allow()
            review_output = _review_output_match(relative, tasks)
            if review_output is not None and Path(relative).name in {
                "review.md",
                "review-handoff.md",
            }:
                return allow()
            return deny(
                "worker 只能读任务包/自己的 bundle、评审目标、review/verify "
                "review_scope 或返工评审输出"
            )
        if role == "designer":
            if relative.startswith("archive/"):
                return deny("archive 默认 deny；用户 grant 后用 mf archive show/export --grant")
            return allow()
        if role == "maintainer":
            return allow()
        return allow()
    if role == "worker":
        root = role_root
        if root is None:
            return deny(
                "worker 无交付根绑定；请从交付库目录运行，"
                "或在 CLI 任务命令中使用 --project-dir 指定交付库"
            )
        if not delivery:
            return deny(f"交付库缺少 delivery.yaml，无法确定任务作用域: {root}")
        if path.is_relative_to(root):
            relative = path.relative_to(root).as_posix()
            if _delivery_read_allowed(
                relative,
                tasks,
                base=root,
                session_id=payload.get("session_id"),
            ):
                return allow()
            return deny(
                "worker 只能读当前任务 allowed_paths 或 review_scope 内的交付库文件；"
                "review_scope 只继承目标任务，其他任务/其他会话范围仍拒绝"
            )
        if _cross_project_read_allowed(path, tasks, workspace_root):
            return allow()
        return deny("worker 不读其他交付库")
    if role == "manager":
        if _manager_source_denied(path, workspace_root):
            return deny("manager 不直接读交付库源码")
        return allow()
    if role == "maintainer":
        return allow()
    return allow()


def run_hook() -> int:
    import sys

    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    if not isinstance(payload, dict):
        return 0
    decision = pretool_decision(payload)
    if decision:
        print(json.dumps(decision, ensure_ascii=False))
    return 0

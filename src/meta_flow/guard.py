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
from .yaml_io import read_yaml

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
# R15：shell 调用中可证明“不带取值”的选项。其余选项（含 -o/-O/--rcfile/
# --init-file 等空格取值选项与未知选项）无法静态定位脚本/``-c`` 命令，
# 一律 fail-closed（不建模 shell 程序语义）。
SHELL_VALUELESS_SHORT_OPTIONS = frozenset("abefhkmnptuvxBCEHPTlirDs")
SHELL_VALUELESS_LONG_OPTIONS = frozenset(
    {
        "--debugger",
        "--dump-po-strings",
        "--dump-strings",
        "--help",
        "--login",
        "--noediting",
        "--noprofile",
        "--norc",
        "--posix",
        "--restricted",
        "--verbose",
        "--version",
    }
)
# 哨兵：带值/未知 shell 选项 → 调用方按 unsafe 保守拒绝。
SHELL_OPTIONS_UNSAFE = "__shell_options_unsafe__"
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
        data = read_yaml(path)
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
    anchor: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """ROLE-R03/R04：当前角色所属项目身份（锚点优先，其次安装/工作区记录）。"""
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


def _anchor_identity_error(cwd: Path, anchor: dict[str, Any] | None) -> str | None:
    """锚点 project_id 与 cwd 工作区身份不一致 → guard fail-closed（ROLE-R04）。"""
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
    return _event_role(cwd, roles.read_anchor(cwd, session_id))


def _event_role(cwd: Path, anchor: dict[str, Any] | None) -> tuple[str, Path | None]:
    if anchor is not None:
        return anchor["role"], anchor["root"]
    detected_role, detected_root = detect_role(cwd)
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


def _shell_option_kind(option: str) -> str:
    """R15：shell 选项分类（``skip``/``c``/``unsafe``/``positional``）。

    - ``skip``：可证明无取值的选项（含 ``--``）；
    - ``c``：``-c``/组合短选项含 ``c``（下个 token 为命令字符串）；
    - ``unsafe``：带值选项（``-o``/``-O``/``--rcfile``/``--init-file`` 等
      空格取值）或未知选项，无法静态定位脚本/``-c`` 命令；
    - ``positional``：非选项 token（脚本入口或参数）。

    ``--`` 之后的 token 仍按原有习惯继续按选项扫描（保守拒绝只会更严格，
    不会放宽放行）。
    """
    if option == "--":
        return "skip"
    if option.startswith("--"):
        return "skip" if option in SHELL_VALUELESS_LONG_OPTIONS else "unsafe"
    if option.startswith("-") and option != "-":
        letters = set(option[1:])
        if not letters - SHELL_VALUELESS_SHORT_OPTIONS:
            return "skip"
        if "c" in letters and not letters - SHELL_VALUELESS_SHORT_OPTIONS - {"c"}:
            return "c"
        return "unsafe"
    return "positional"


def _nested_shell_parts(
    tokens: list[str], index: int
) -> tuple[str, int] | str | None:
    """``-c``/``-lc`` 形态的内层命令；带值/未知选项返回 unsafe 哨兵。

    R15：``bash --rcfile /dev/null ../outside.sh`` 这类带空格取值的选项会
    使“首个非选项 token 即脚本”的假设失效；因此任何无法证明为无取值的
    选项（``-o``/``-O``/``--rcfile``/``--init-file`` 与未知选项）都返回
    ``SHELL_OPTIONS_UNSAFE``，由调用方 fail-closed。
    """
    name = Path(tokens[index].strip("'\"")).name
    if name not in BASH_SHELLS:
        return None
    cursor = index + 1
    while cursor < len(tokens):
        option = tokens[cursor]
        kind = _shell_option_kind(option)
        if kind == "unsafe":
            return SHELL_OPTIONS_UNSAFE
        if kind == "skip":
            cursor += 1
            continue
        if kind == "c":
            if cursor + 1 >= len(tokens):
                # ``-c`` 后缺少命令字符串，无法证明执行内容。
                return SHELL_OPTIONS_UNSAFE
            return tokens[cursor + 1], cursor + 2
        return None
    return None


def _shell_script_token(tokens: list[str], index: int) -> str | None:
    """R12：非 ``-c`` shell 调用的脚本路径 token（跳过无取值选项与 ``--``）。

    ``bash ../outside.sh`` / ``sh -x ../outside.sh`` / ``bash -- ../outside.sh``
    的首个非选项 token 是执行入口，必须纳入读授权；无法解析由调用方
    fail-closed。R15：带值选项（``--rcfile``/``--init-file``/``-o``/``-O``）
    或未知选项无法证明其取值，返回 ``SHELL_OPTIONS_UNSAFE`` 由调用方拒绝。
    组合短选项中的 ``c`` 已由 ``_nested_shell_parts`` 优先处理。
    """
    cursor = index + 1
    while cursor < len(tokens):
        token = tokens[cursor]
        kind = _shell_option_kind(token)
        if kind == "unsafe":
            return SHELL_OPTIONS_UNSAFE
        if kind in {"skip", "c"}:
            cursor += 1
            continue
        return token
    return None


_FILE_EXT_RE = re.compile(r"\.[A-Za-z0-9]{1,8}$")
PYTHON_PROGRAM_RE = re.compile(r"python[0-9.]*")
# F4/0131：读/写实参分类（D2-7）。读命令的位置参数按读处理；写命令只把
# 真实写目标（重定向/目标参数）纳入写路径；未知形态由调用方 fail-closed。
READ_PATTERN_COMMANDS = {"grep", "egrep", "fgrep", "rg"}
READ_TOOL_PROGRAMS = {"pytest", "ruff", "py.test"}
GIT_READ_SUBCOMMANDS = {
    "status",
    "diff",
    "log",
    "show",
    "rev-parse",
    "rev-list",
    "ls-files",
    "ls-tree",
    "cat-file",
    "check-ignore",
    "check-attr",
    "describe",
    "blame",
    "grep",
    "shortlog",
    "show-ref",
    "for-each-ref",
    "name-rev",
    "merge-base",
    "diff-files",
    "diff-index",
    "diff-tree",
    "count-objects",
    "var",
    "version",
    "help",
    "whatchanged",
}
GIT_MUTATION_SUBCOMMANDS = {
    "add",
    "commit",
    "checkout",
    "switch",
    "restore",
    "reset",
    "clean",
    "mv",
    "rm",
    "apply",
    "am",
    "cherry-pick",
    "rebase",
    "merge",
    "stash",
    "tag",
    "config",
    "remote",
    "push",
    "fetch",
    "pull",
    "clone",
}
# R13：写语义明确的 git 子命令。路径参数（含引号）纳入读/写授权；
# commit/tag/stash 等仍沿用“排除引号 message”的旧保守收集。
GIT_PATH_MUTATION_SUBCOMMANDS = {
    "add",
    "apply",
    "checkout",
    "clean",
    "mv",
    "reset",
    "restore",
    "rm",
    "switch",
}
# 这些选项的取值是分支/ref/模式名而非路径，避免 ``checkout -b feature/x``
# 被误判为写路径；带 ``=`` 的长选项按 token 前缀跳过。
GIT_PATH_MUTATION_VALUE_OPTIONS = {
    "-b",
    "-B",
    "-c",
    "-C",
    "--orphan",
    "--conflict",
    "-s",
    "--source",
    "-e",
    "--exclude",
}
CONTROL_PROGRAMS = {
    "echo",
    "printf",
    "!",
    "if",
    "then",
    "else",
    "elif",
    "fi",
    "do",
    "done",
    "while",
    "until",
    "for",
    "case",
    "esac",
    "true",
    "false",
    ":",
    "test",
    "[",
    "export",
    "declare",
    "typeset",
    "readonly",
    "unset",
    "set",
    "sleep",
    "date",
    "pwd",
    "whoami",
    "id",
    "hostname",
    "alias",
    "umask",
    "wait",
    "jobs",
    "kill",
    "trap",
    "shift",
    "return",
    "exit",
    "break",
    "continue",
    "seq",
    "yes",
    "basename",
    "dirname",
    "which",
    "type",
    "hash",
    "read",
    "mapfile",
    "shopt",
    "ulimit",
    "ls",
    "tree",
    "realpath",
    "readlink",
    "diff",
    "cmp",
}
def _argument_path(token: str, base: Path) -> tuple[Path | None, bool]:
    """写命令/重定向目标解析：不要求路径形态（允许新文件/新目录）。"""
    raw = token.strip("'\"")
    if not raw or raw in {"-", "/dev/null", "null"}:
        return None, False
    if raw.startswith(("http://", "https://", "git@")):
        return None, False
    expanded = os.path.expandvars(raw)
    if _unresolved_path(expanded):
        return None, True
    return _resolve_token_path(expanded, base), False


def _pathish_token(
    token: str, base: Path, *, include_bare: bool = False
) -> tuple[Path | None, bool]:
    """读命令位置参数解析：只把像路径的 token 纳入读路径。

    ``include_bare``（R17：cd/pushd 之后或写命令源）把裸文件名按 base
    解析：已存在的裸文件/目录、含通配符的 token 与显式路径同等纳入读
    授权；不存在的裸 token（如 grep 模式、``head -n 5`` 的计数）仍跳过，
    保留“不误伤只读检索”的旧行为（MFP-0039/REQ-0023）。
    """
    raw = token.strip("'\"")
    if not raw or raw in {"-", "/dev/null", "null"}:
        return None, False
    if raw.startswith(("http://", "https://", "git@")):
        return None, False
    raw = raw.split("::", 1)[0]
    expanded = os.path.expandvars(raw)
    if _unresolved_path(expanded):
        return None, True
    candidate = Path(expanded).expanduser()
    # 读命令/未知命令只把显式路径（含 /、绝对或 ./）纳入作用域；
    # 裸文件名（如 README.md）保持旧行为不误伤只读检索（MFP-0039/REQ-0023）。
    looks = candidate.is_absolute() or "/" in expanded or expanded.startswith(".")
    if not looks:
        if not include_bare:
            return None, False
        if any(char in expanded for char in "*?["):
            return _resolve_token_path(expanded, base), False
        if not (base / candidate).exists():
            return None, False
    return _resolve_token_path(expanded, base), False


def _existing_argument_path(token: str, base: Path) -> tuple[Path | None, bool]:
    """测试工具位置参数：显式路径或已存在文件/目录；跳过 -k/-m 等的值。"""
    raw = token.strip("'\"")
    if not raw or raw.startswith("-") or raw in {"-", "/dev/null"}:
        return None, False
    candidate = Path(os.path.expandvars(raw)).expanduser()
    if (
        candidate.is_absolute()
        or "/" in raw
        or raw.startswith(".")
        or (base / candidate).exists()
    ):
        return _argument_path(raw, base)
    return None, False


def _control_read_path_checkable(token: str) -> bool:
    """R5：ls/tree/diff/cmp/find 的绝对/父目录路径按读授权校验。

    相对交付库内目录（如 ``tests/``）保留旧行为（GUARD-R02 不误伤只读
    检索）；绝对路径与含 ``..`` 的越界路径仍逐条校验。
    """
    raw = token.strip("'\"")
    if not raw:
        return False
    if raw.startswith(("http://", "https://")):
        return False
    expanded = os.path.expandvars(raw)
    if Path(expanded).expanduser().is_absolute():
        return True
    return ".." in Path(expanded).parts


def _space_redirects(text: str) -> str:
    """在引号外的重定向操作符两侧加空格，便于 token 分类（不改变语义）。"""
    output: list[str] = []
    index = 0
    quote: str | None = None
    length = len(text)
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
        if char == "&" and text.startswith("&>>", index):
            output.append(" &>> ")
            index += 3
            continue
        if char == "&" and text.startswith("&>", index):
            output.append(" &> ")
            index += 2
            continue
        if char == ">":
            operator = ">>" if text.startswith(">>", index) else ">"
            output.append(" " + operator + " ")
            index += len(operator)
            continue
        if char == "<":
            if text.startswith("<(", index):
                output.append(char)
                index += 1
                continue
            if text.startswith("<<<", index):
                output.append(" <<< ")
                index += 3
                continue
            if text.startswith("<<", index):
                output.append(" << ")
                index += 2
                continue
            if text.startswith("<&", index):
                output.append(" <& ")
                index += 2
                continue
            output.append(" < ")
            index += 1
            continue
        output.append(char)
        index += 1
    return "".join(output)


def _split_heredocs(
    command: str,
) -> tuple[str, list[tuple[str, str]], bool]:
    """剥离 heredoc 正文：返回 (清洗后命令, [(前缀命令段, 正文)], unsafe)。

    CHG-0034：不解析正文程序语义；调用方对解释器 heredoc 直接 fail-closed，
    其他命令的正文按数据忽略（重定向目标仍从清洗后命令解析）。
    """
    cleaned: list[str] = []
    scripts: list[tuple[str, str]] = []
    unsafe = False
    index = 0
    last = 0
    quote: str | None = None
    length = len(command)
    while index < length:
        char = command[index]
        if quote is not None:
            if char == "\\" and quote == '"' and index + 1 < length:
                index += 2
                continue
            if char == quote:
                quote = None
            index += 1
            continue
        if char in {"'", '"'}:
            quote = char
            index += 1
            continue
        if char == "\\" and index + 1 < length:
            index += 2
            continue
        if command.startswith("<<", index) and not command.startswith("<<<", index):
            operator_start = index
            strip_tabs = command.startswith("<<-", operator_start)
            cursor = index + (3 if strip_tabs else 2)
            while cursor < length and command[cursor] in " \t":
                cursor += 1
            delimiter_quote: str | None = None
            if cursor < length and command[cursor] in {"'", '"'}:
                delimiter_quote = command[cursor]
                cursor += 1
            start = cursor
            while cursor < length and command[cursor] not in " \t\r\n":
                if delimiter_quote and command[cursor] == delimiter_quote:
                    break
                cursor += 1
            delimiter = command[start:cursor]
            if delimiter_quote and cursor < length and command[cursor] == delimiter_quote:
                cursor += 1
            line_end = command.find("\n", cursor)
            if not delimiter or line_end == -1:
                unsafe = True
                index = cursor
                continue
            body_lines: list[str] = []
            position = line_end + 1
            terminator: int | None = None
            while position <= length:
                next_end = command.find("\n", position)
                current = command[position : next_end if next_end != -1 else length]
                compare = current.lstrip("\t") if strip_tabs else current
                if compare == delimiter:
                    terminator = position
                    position = next_end + 1 if next_end != -1 else length
                    break
                body_lines.append(current)
                if next_end == -1:
                    position = length + 1
                    break
                position = next_end + 1
            prefix = command[last:operator_start]
            remainder = command[cursor:line_end]
            cleaned.append(prefix + remainder)
            if terminator is None:
                unsafe = True
                last = length
                index = length
                continue
            scripts.append((prefix, "\n".join(body_lines)))
            last = position
            index = position
            continue
        index += 1
    cleaned.append(command[last:])
    return "".join(cleaned), scripts, unsafe


def _python_module_read_paths(
    rest: list[str], base: Path
) -> tuple[list[Path], bool]:
    """CHG-0034 最小门卫：只放行 ``python -m pytest|ruff`` 与 mf CLI 模块。

    ``-m`` 模块入口不做程序文本建模；pytest/ruff 与 ``meta_flow*`` CLI
    模块按读处理（路径仍需校验），其他未知模块与 ``-c``/脚本/heredoc
    一律 fail-closed；verify 执行走 ``mf task check`` 受控通道。
    """
    if "-m" in rest:
        index = rest.index("-m")
        module = (
            Path(rest[index + 1].strip("'\"")).name
            if index + 1 < len(rest)
            else ""
        )
        allowed = module in READ_TOOL_PROGRAMS or module == "meta_flow" or module.startswith(
            "meta_flow."
        )
        if allowed:
            reads: list[Path] = []
            unsafe = False
            for token in rest[index + 2 :]:
                if token.startswith("-"):
                    continue
                path, unresolved = _existing_argument_path(token, base)
                unsafe = unsafe or unresolved
                if path is not None:
                    reads.append(path)
            return reads, unsafe
    return [], True


def _option_value(rest: list[str], names: set[str]) -> str | None:
    for index, token in enumerate(rest):
        if token in names and index + 1 < len(rest):
            return rest[index + 1]
        for name in names:
            if name.startswith("--") and token.startswith(name + "="):
                return token.split("=", 1)[1]
    return None


def _positional_args(rest: list[str]) -> list[str]:
    values: list[str] = []
    for token in rest:
        if token == "--":
            continue
        if token.startswith("-") and token != "-":
            continue
        values.append(token)
    return values


UNRESOLVABLE_PROGRAM = "__unresolvable__"




def _write_form_intent(command: str) -> bool:
    """结构化写意图：写命令/写重定向出现（INV-1 fail-closed 依据）。

    CHG-0034：读命令的写形态（sed -i/sort -o/uniq OUT/awk inplace）不再
    细粒度建模；出现这些危险形态直接按 unsafe fail-closed。
    """
    if _has_redirect_write(command):
        return True
    for segment in _command_segments(command):
        program = _segment_program(segment)
        if program is not None and program[0] in BASH_WRITE_COMMANDS:
            return True
    return False


def _write_command_targets(
    name: str, rest: list[str]
) -> tuple[list[str], list[str]]:
    """写命令：返回 (读源/输入, 写目标)。只有真实目标进入写路径。"""
    target_dir = _option_value(
        rest, {"-t", "--target-directory", "--output", "-o"}
    )
    positionals = _positional_args(rest)
    if name in {"cp", "mv", "install"}:
        if target_dir:
            # -t DIR 的值会出现在 positionals 中，但它不是源；实际写入发生在
            # DIR 内部（文件名未知），用目录内占位目标按 DIR/** 白名单校验。
            sources = [item for item in positionals if item != target_dir]
            targets = [target_dir.rstrip("/") + "/__target_directory__"]
        elif positionals:
            sources = positionals[:-1]
            targets = [positionals[-1]]
        else:
            return [], []
        if name == "mv":
            # R17：mv 源会被删除（写语义），必须同时按写授权校验。
            return sources, targets + sources
        return sources, targets
    if name == "rsync":
        if len(positionals) < 2:
            return positionals, []
        return positionals[:-1], [positionals[-1]]
    if name == "ln":
        if target_dir:
            return (
                [item for item in positionals if item != target_dir],
                [target_dir.rstrip("/") + "/__target_directory__"],
            )
        if len(positionals) >= 2:
            return positionals[:-1], [positionals[-1]]
        return [], positionals[:1]
    if name == "tee":
        return [], positionals
    if name in {"chmod", "chown"}:
        # 第一个位置参数是 mode/owner，不是路径
        return [], positionals[1:]
    if name == "dd":
        reads: list[str] = []
        writes: list[str] = []
        for token in rest:
            if token.startswith("if="):
                reads.append(token.split("=", 1)[1])
            elif token.startswith("of="):
                writes.append(token.split("=", 1)[1])
        return reads, writes
    return [], positionals


def _split_segment_redirects(
    segment: str, base: Path
) -> tuple[list[Path], set[Path], list[str], bool]:
    tokens = _bash_tokens(segment)
    reads: list[Path] = []
    writes: set[Path] = set()
    remaining: list[str] = []
    unsafe = False
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in {">", ">>", ">|", "&>", "&>>", "<", "<<<"}:
            if index + 1 >= len(tokens):
                unsafe = True
                index += 1
                continue
            target = tokens[index + 1]
            index += 2
            if token == "<<<" or target.startswith("&") or target in {
                "/dev/null",
                "-",
            }:
                continue
            path, unresolved = _argument_path(target, base)
            unsafe = unsafe or unresolved
            if path is None:
                continue
            if token == "<":
                reads.append(path)
            else:
                writes.add(path)
            continue
        if token.startswith(">") and not token.startswith(">&") and len(token) > 1:
            target = token[1:]
            index += 1
            if target.startswith("&") or target in {"/dev/null"}:
                continue
            path, unresolved = _argument_path(target, base)
            unsafe = unsafe or unresolved
            if path is not None:
                writes.add(path)
            continue
        remaining.append(token)
        index += 1
    return reads, writes, remaining, unsafe


def _unquoted_path_tokens(text: str, base: Path) -> list[Path]:
    """引号外的像路径 token（未知命令 fail-closed 用）。"""
    paths: list[Path] = []
    index = 0
    quote: str | None = None
    length = len(text)
    buffer: list[str] = []

    def flush() -> None:
        if not buffer:
            return
        word = "".join(buffer)
        buffer.clear()
        path, _unresolved = _pathish_token(word, base)
        if path is not None:
            paths.append(path)

    while index < length:
        char = text[index]
        if quote is not None:
            if char == "\\" and quote == '"' and index + 1 < length:
                index += 2
                continue
            if char == quote:
                quote = None
            index += 1
            continue
        if char in {"'", '"'}:
            flush()
            quote = char
            index += 1
            continue
        if char.isspace() or char in ";&|<>()":
            flush()
            index += 1
            continue
        buffer.append(char)
        index += 1
    flush()
    return paths


def _git_mutation_path_tokens(args: list[str], base: Path) -> tuple[list[Path], bool]:
    """R13：引号感知收集 git 写子命令的路径参数 (paths, unresolved)。

    shlex 分词已去除引号，``'../outside.py'`` 与未加引号的路径同样纳入
    读/写授权。commit/tag 等的 message 不走本函数（调用方仍用未引号
    token 排除 message 词元）。分支/ref/clean 排除模式等选项取值不是
    路径（跳过取值）；显式路径或已存在的文件/目录按路径解析，裸文件名
    仅在其实际存在时纳入；显式路径 token 无法静态解析时由调用方
    fail-closed。
    """
    paths: list[Path] = []
    unresolved = False
    skip_next = False
    for token in args:
        if skip_next:
            skip_next = False
            continue
        if token == "--":
            continue
        if token.startswith("-") and token != "-":
            key = token.split("=", 1)[0]
            if key in GIT_PATH_MUTATION_VALUE_OPTIONS and "=" not in token:
                skip_next = True
            continue
        path, unresolved_token = _existing_argument_path(token, base)
        unresolved = unresolved or unresolved_token
        if path is not None:
            paths.append(path)
    return paths, unresolved


def _short_cluster_has(token: str, letter: str) -> bool:
    """短选项簇是否包含指定字母（如 ``-vf``/``-ro``；不做语义建模）。"""
    return (
        token.startswith("-")
        and not token.startswith("--")
        and len(token) > 1
        and letter in token[1:]
    )


def _read_command_danger_option(name: str, rest: list[str]) -> bool:
    """CHG-0034：读命令的写形态/文件输入选项不做细粒度建模，直接拒绝。

    - sort：``-o/--output`` 写目标、``--files0-from`` 文件列表、执行型选项；
    - uniq：两个位置参数即 ``IN OUT`` 写形态；
    - grep/rg：``-f/--file/--exclude-from/--ignore-file/--pre`` 文件或
      可执行程序输入（含 ``-vf`` 组合短选项）。
    """
    for token in rest:
        key = token.split("=", 1)[0]
        if name == "sort" and (
            key
            in {
                "-o",
                "--output",
                "--files0-from",
                "--random-source",
                "--compress-program",
            }
            or _short_cluster_has(token, "o")
        ):
            return True
        if name in {"grep", "egrep", "fgrep", "rg"} and (
            key in {"-f", "--file", "--exclude-from", "--ignore-file", "--pre"}
            or _short_cluster_has(token, "f")
        ):
            return True
    return name == "uniq" and len(_positional_args(rest)) >= 2


def _worker_query_form(command: str) -> str:
    """Map narrowly defined queries to equivalent path checks, retaining the original audit."""
    query = command.strip()
    if query in {'echo "$CODEX_THREAD_ID"', 'echo "${CODEX_THREAD_ID}"'}:
        return "printenv CODEX_THREAD_ID"
    if re.fullmatch(r"(?:\.venv/bin/)?python3? (?:--version|-V)", query):
        return "pwd"
    # Only a numeric print range and one literal path. No scripts or in-place options.
    match = re.fullmatch(r"""sed -n (['"]?)\d+(?:,\d+)?p\1 ([\w./][\w./-]*)""", query)
    if match:
        return "cat " + match[2]
    return command


def _bash_extract(
    command: str,
    cwd: Path,
    *,
    depth: int = 0,
    seen: set[str] | None = None,
    strict_bare_reads: bool = False,
) -> tuple[list[Path], set[Path], bool, list[Path]]:
    """从 Bash 命令提取 (读路径, 写目标, unsafe, 未知路径)。

    CHG-0034 最小门卫：写目标只来自重定向与已知写命令目标参数；读实参
    （cp 源、pytest/ruff 参数等）按读处理；解释器 heredoc/-c、python 脚本、
    sed/awk、未知前缀一律 fail-closed；shell 非 ``-c`` 脚本路径按读授权
    校验；不解析程序文本/AST。

    R17：``cd``/``pushd`` 目标目录纳入读授权（无法证明目标 → unsafe），
    切换后读命令的裸文件名（及 ``bash -c`` 内层）按新 base 解析并校验；
    ``strict_bare_reads`` 由外层 cd 传入嵌套 shell。``popd`` 的目录栈
    无法静态证明，直接 unsafe。
    """
    if seen is None:
        seen = set()
    if depth > MAX_SHELL_DEPTH or command in seen:
        return [], set(), True, []
    seen.add(command)
    cleaned, scripts, unsafe = _split_heredocs(command)
    reads: list[Path] = []
    writes: set[Path] = set()
    unknown: list[Path] = []
    soft_paths: list[Path] = []
    base = cwd

    for prefix, _body in scripts:
        token_names = {
            Path(token.strip("'\"")).name for token in _bash_tokens(prefix)
        }
        # CHG-0034 最小门卫：解释器 heredoc 不做 AST/程序文本建模，正文与
        # 写目标无法证明 → 直接 fail-closed（含 timeout/chrt/taskset 等未
        # 登记前缀）；非解释器命令的 heredoc 正文只是数据。
        if any(
            PYTHON_PROGRAM_RE.fullmatch(token_name)
            or token_name in BASH_SHELLS
            or token_name == "uv"
            for token_name in token_names
        ):
            unsafe = True

    if "<(" in command or ">(" in command:
        if SECOND_EVAL_RE.search(command):
            unsafe = True
        for match in PROCESS_SUBST_RE.finditer(command):
            inner = match.group(1).strip()
            if not inner:
                unsafe = True
                continue
            inner_reads, inner_writes, inner_unsafe, inner_unknown = _bash_extract(
                inner,
                base,
                depth=depth + 1,
                seen=seen,
                strict_bare_reads=strict_bare_reads,
            )
            reads.extend(inner_reads)
            writes.update(inner_writes)
            unknown.extend(inner_unknown)
            unsafe = unsafe or inner_unsafe

    spaced = _space_redirects(cleaned)
    unknown_program = False
    # BUG-0035：launcher 的 chdir 只作用于该 launcher 的一条命令；下一
    # 命令段恢复原 base（cd/pushd 的 base 变化则跨段保留）。
    pending_restore: tuple[Path, bool] | None = None
    for segment in _command_segments(spaced):
        if pending_restore is not None:
            base, strict_bare_reads = pending_restore
            pending_restore = None
        seg_reads, seg_writes, tokens, seg_unsafe = _split_segment_redirects(
            segment, base
        )
        reads.extend(seg_reads)
        writes.update(seg_writes)
        unsafe = unsafe or seg_unsafe
        if not tokens:
            continue
        program = _program_at(tokens, base)
        if program is None:
            continue
        p_index, name, rest, program_base = program
        if program_base is not None and program_base != base:
            # launcher 携带 chdir 语义（env -C/--chdir、sudo -D/--chdir）：
            # 目标目录按读授权校验，切换后的裸文件名按新 base 解析；无法
            # 证明的目标在上游已返回 UNRESOLVABLE_PROGRAM。
            pending_restore = (base, strict_bare_reads)
            reads.append(program_base)
            base = program_base
            strict_bare_reads = True
        if name == UNRESOLVABLE_PROGRAM:
            # R3 返工：launcher 选项无法静态证明；按未知命令保守拒绝。
            unsafe = True
            unknown_program = True
            for token in rest:
                if token.startswith("-"):
                    continue
                path, unresolved = _pathish_token(token, base)
                unsafe = unsafe or unresolved
                if path is not None:
                    unknown.append(path)
            continue
        if name in BASH_SHELLS:
            nested = _nested_shell_parts(tokens, p_index)
            if nested == SHELL_OPTIONS_UNSAFE:
                # R15：带值（--rcfile/--init-file/-o/-O）或未知 shell 选项
                # 无法静态定位脚本/`-c` 命令 → 保守拒绝，避免脚本与内层
                # 命令完全不校验。
                unsafe = True
                continue
            if nested is None:
                # R12：无 -c 时 shell 以脚本文件为执行入口，脚本路径必须
                # 纳入读授权（含 --/组合短选项后的首个非选项 token）。
                # 无脚本 token 时只有可校验的文件 stdin（bash < script）
                # 能证明代码来源；管道/here-string 等一律 fail-closed。
                script = _shell_script_token(tokens, p_index)
                if script == SHELL_OPTIONS_UNSAFE:
                    unsafe = True
                elif script is not None:
                    if script.strip("'\"") == "-":
                        unsafe = True
                    else:
                        path, unresolved = _argument_path(script, base)
                        unsafe = unsafe or unresolved
                        if path is not None:
                            reads.append(path)
                elif "<" not in _bash_tokens(segment):
                    unsafe = True
                continue
            nested_command, next_index = nested
            if next_index < len(tokens):
                nested_command = " ".join(tokens[next_index - 1 :])
            inner_reads, inner_writes, inner_unsafe, inner_unknown = _bash_extract(
                nested_command,
                base,
                depth=depth + 1,
                seen=seen,
                strict_bare_reads=strict_bare_reads,
            )
            reads.extend(inner_reads)
            writes.update(inner_writes)
            unknown.extend(inner_unknown)
            unsafe = unsafe or inner_unsafe
            continue
        if name == "eval":
            nested_command = " ".join(rest).strip()
            if not nested_command:
                unsafe = True
            else:
                inner_reads, inner_writes, inner_unsafe, inner_unknown = _bash_extract(
                    nested_command,
                    base,
                    depth=depth + 1,
                    seen=seen,
                    strict_bare_reads=strict_bare_reads,
                )
                reads.extend(inner_reads)
                writes.update(inner_writes)
                unknown.extend(inner_unknown)
                unsafe = unsafe or inner_unsafe
            continue
        if name in {"source", "."}:
            if "<(" in command or ">(" in command:
                unsafe = True
            for token in rest[:1]:
                # R17：cd/pushd 之后裸脚本名同样按 base 解析校验。
                path, unresolved = _pathish_token(
                    token, base, include_bare=strict_bare_reads
                )
                unsafe = unsafe or unresolved
                if path is not None:
                    reads.append(path)
            continue
        if name in {"cd", "pushd"}:
            # R17：cd/pushd 目标目录纳入读授权（1.3.3 保守语义）；无参数走
            # HOME、``cd -``、``pushd +N``、动态变量与未知选项无法证明
            # 目标 → unsafe。pushd -n 只压栈不切目录，不改变 base。
            target, cd_error = _directory_builtin_target(
                name, tokens, p_index, base
            )
            if cd_error is not None or target is None:
                unsafe = True
                continue
            if target != base:
                # 目录切换本身不读文件；目标目录必须落在读授权内，避免
                # `cd <scope 外> && cat <裸文件名>` 绕过读 scope。切换后
                # 裸文件名按新 base 解析校验。cd/pushd 的 base 跨段保留。
                pending_restore = None
                reads.append(target)
                base = target
                strict_bare_reads = True
            continue
        if name == "popd":
            # R17：目录栈内容无法静态证明；后续相对路径 base 未知 →
            # fail-closed（不静默沿用旧 base）。
            unsafe = True
            continue
        if name in BASH_WRITE_COMMANDS:
            read_tokens, write_tokens = _write_command_targets(name, rest)
            for token in read_tokens:
                # R17：写命令的源（cp/mv/install 源、dd if=）按读授权校验；
                # 裸文件名/通配符按 base 解析（不再沿用裸名豁免）。
                path, unresolved = _pathish_token(
                    token, base, include_bare=True
                )
                unsafe = unsafe or unresolved
                if path is not None:
                    reads.append(path)
            for token in write_tokens:
                path, unresolved = _argument_path(token, base)
                unsafe = unsafe or unresolved
                if path is not None:
                    writes.add(path)
            continue
        if name in BASH_READ_COMMANDS:
            if name in {"sed", "awk"}:
                # CHG-0034 最小门卫：sed/awk 程序文本与 -i/-f/w/r/e 等
                # 不做语义建模；无法证明读写目标，直接 fail-closed。
                unsafe = True
                continue
            if _read_command_danger_option(name, rest):
                unsafe = True
                continue
            positionals = _positional_args(rest)
            if name in READ_PATTERN_COMMANDS and positionals:
                has_pattern_option = any(
                    token in {"-e", "--regexp"}
                    or token.startswith("--regexp=")
                    or (token.startswith("-e") and not token.startswith("--"))
                    for token in rest
                )
                if not has_pattern_option:
                    positionals = positionals[1:]
            for token in positionals:
                # R17：cd/pushd 之后裸文件名按新 base 解析并校验。
                path, unresolved = _pathish_token(
                    token, base, include_bare=strict_bare_reads
                )
                unsafe = unsafe or unresolved
                if path is not None:
                    reads.append(path)
            continue
        if name in READ_TOOL_PROGRAMS:
            for token in rest:
                if token.startswith("-"):
                    continue
                path, unresolved = _existing_argument_path(token, base)
                unsafe = unsafe or unresolved
                if path is not None:
                    reads.append(path)
            continue
        if name == "uv":
            rest_clean = [token for token in rest if token != "--"]
            if rest_clean and rest_clean[0] == "run":
                tail = list(rest_clean[1:])
                # 跳过 uv run 的前置选项（--frozen/--python 等），保留命令参数。
                position = 0
                while position < len(tail) and tail[position].startswith("-"):
                    position += 1
                tail = tail[position:]
                if tail and PYTHON_PROGRAM_RE.fullmatch(Path(tail[0]).name):
                    tool_reads, tool_unsafe = _python_module_read_paths(
                        tail[1:], base
                    )
                    reads.extend(tool_reads)
                    unsafe = unsafe or tool_unsafe
                elif tail and Path(tail[0]).name in READ_TOOL_PROGRAMS:
                    for token in tail[1:]:
                        if token.startswith("-"):
                            continue
                        path, unresolved = _existing_argument_path(token, base)
                        unsafe = unsafe or unresolved
                        if path is not None:
                            reads.append(path)
                elif tail:
                    # 未登记 uv run 目标执行语义无法证明：fail-closed。
                    unsafe = True
            continue
        if PYTHON_PROGRAM_RE.fullmatch(name):
            tool_reads, tool_unsafe = _python_module_read_paths(rest, base)
            reads.extend(tool_reads)
            unsafe = unsafe or tool_unsafe
            continue
        if name == "git":
            subcommand = None
            cursor = 0
            repo_base = base
            while cursor < len(rest):
                token = rest[cursor]
                if token == "--":
                    cursor += 1
                    continue
                if token in {"-C", "-c", "--git-dir", "--work-tree"}:
                    if token == "-C" and cursor + 1 < len(rest):
                        # R13：-C 目录允许裸相对名（如 `git -C repo ...`），
                        # 后续路径参数按该目录解析。
                        path, unresolved = _argument_path(rest[cursor + 1], base)
                        unsafe = unsafe or unresolved
                        if path is not None:
                            repo_base = path
                    cursor += 2
                    continue
                if token.startswith("-"):
                    cursor += 1
                    continue
                subcommand = token
                rest_after = rest[cursor + 1 :]
                break
            else:
                rest_after = []
            if subcommand in GIT_READ_SUBCOMMANDS:
                for token in rest_after:
                    if token.startswith("-"):
                        continue
                    path, unresolved = _pathish_token(token, repo_base)
                    unsafe = unsafe or unresolved
                    if path is not None:
                        reads.append(path)
            elif subcommand in GIT_MUTATION_SUBCOMMANDS:
                if subcommand == "config":
                    # git config 的 push 风险由 branch guard 的
                    # _git_config_write_error 负责；配置键不是文件路径。
                    continue
                if subcommand in GIT_PATH_MUTATION_SUBCOMMANDS:
                    # R13：写语义明确的子命令按引号感知收集路径，纳入
                    # 读/写授权（commit message 不在本分支）；且引号路径
                    # 同样是真实读写目标。无显式目标的破坏性形态
                    # （如 git clean -fdx）以仓库根为写目标 fail-closed。
                    mutation_paths, unresolved = _git_mutation_path_tokens(
                        rest_after, repo_base
                    )
                    unsafe = unsafe or unresolved
                    if not mutation_paths:
                        mutation_paths = [repo_base]
                    for path in mutation_paths:
                        reads.append(path)
                        writes.add(path)
                else:
                    # commit/tag/stash 等：仍只对未加引号的路径 token
                    # fail-closed（message 中的路径词元不算写目标；
                    # 重定向目标已按写路径校验）。
                    unknown_program = True
                    unknown.extend(
                        _unquoted_path_tokens(
                            _strip_shell_redirects_text(segment), cwd
                        )
                    )
            continue
        if name == "find":
            # R5/R14：显式路径按读授权；-delete/-exec/-ok/-fprint* 等
            # 删除/执行/写文件动作不做语义建模，直接 fail-closed。
            if any(
                token
                in {
                    "-delete",
                    "-exec",
                    "-execdir",
                    "-ok",
                    "-okdir",
                    "-fprint",
                    "-fprint0",
                    "-fprintf",
                }
                for token in rest
            ):
                unsafe = True
                continue
            for token in _positional_args(rest):
                if not _control_read_path_checkable(token):
                    continue
                path, unresolved = _pathish_token(token, base)
                unsafe = unsafe or unresolved
                if path is not None:
                    reads.append(path)
            continue
        if name in CONTROL_PROGRAMS or name in {"mf", "mf.exe", "meta_flow"}:
            if name in {"echo", "printf"}:
                # 管道数据中的路径（echo <path> | xargs ...）只在存在未知
                # 命令时用于 fail-closed；单独 echo 不构成读。
                for token in rest:
                    if token.startswith("-"):
                        continue
                    path, unresolved = _pathish_token(token, base)
                    unsafe = unsafe or unresolved
                    if path is not None:
                        soft_paths.append(path)
            elif name in {"ls", "tree", "diff", "cmp"}:
                # R5 返工：这些命令的显式路径按读授权（与 cat/grep 一致）。
                # R17：cd/pushd 之后裸文件名/目录按新 base 解析并校验。
                for token in _positional_args(rest):
                    if not (
                        _control_read_path_checkable(token)
                        or strict_bare_reads
                    ):
                        continue
                    path, unresolved = _pathish_token(
                        token, base, include_bare=strict_bare_reads
                    )
                    unsafe = unsafe or unresolved
                    if path is not None:
                        reads.append(path)
            continue
        unknown_program = True
        for token in rest:
            if token.startswith("-"):
                continue
            path, unresolved = _pathish_token(token, base)
            unsafe = unsafe or unresolved
            if path is not None:
                unknown.append(path)

    if unknown_program:
        unknown.extend(soft_paths)
    if "$(" in cleaned or "`" in cleaned:
        unsafe = True
    for variable in set(re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*)=", cleaned)):
        if re.search(rf"\$\{{{re.escape(variable)}\}}|\${re.escape(variable)}\b", cleaned):
            unsafe = True
    deduped_reads: list[Path] = []
    seen_reads: set[str] = set()
    for path in reads:
        key = str(path)
        if key in seen_reads:
            continue
        seen_reads.add(key)
        deduped_reads.append(path)
    deduped_unknown: list[Path] = []
    seen_unknown: set[str] = set()
    for path in unknown:
        key = str(path)
        if key in seen_unknown:
            continue
        seen_unknown.add(key)
        deduped_unknown.append(path)
    return deduped_reads, writes, unsafe, deduped_unknown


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


def _evidence_scoped_pattern(value: Any) -> bool:
    """0142：路径是否属于任务 bundle evidence/（bundle 基座，不是交付库）。"""
    text = str(value or "").replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    return text == "evidence" or text.startswith("evidence/")


def _verify_evidence_task(task: dict[str, Any]) -> bool:
    """0142/F2：任务是否使用 bundle evidence 基座（含 legacy kind 推导）。

    新卡以 ``evidence_base: bundle`` 或 ``kind: verify`` 表达；pipeline 任务另按
    当前阶段 kind 推导。blocked 上报任务不参与交付写授权。
    """
    if str(task.get("status") or "") == "blocked":
        return False
    if str(task.get("evidence_base") or "") == "bundle":
        return True
    stage = _task_current_stage(task)
    if stage is not None and str(stage.get("kind") or "") == "verify":
        return True
    return str(task.get("kind") or "") == "verify"


def _delivery_write_allowed(
    relative: str, tasks: list[dict[str, Any]], base: Path | None = None,
    *, session_id: str | None = None,
) -> bool:
    if _evidence_scoped_pattern(relative) and any(
        _verify_evidence_task(task) for task in tasks
    ):
        # F2/0142：verify 的 evidence 基座是任务 bundle；交付库 evidence 目标一律
        # 拒绝，不依赖 allowed_paths 形态（绝对路径/通配/`?` 均不可绕过）。
        return False
    parts = relative.replace("\\", "/").split("/")
    if any(_runtime_part(part) for part in parts):
        return True
    if _local_mfp_write(relative):
        return True
    if relative.startswith(".meta-flow/"):
        for task in tasks:
            task_id = str(task.get("id") or "")
            if relative == f".meta-flow/handoffs/{task_id}.md":
                return True
            # blocked 任务（无 lease）只允许 handoff 上报副本，不允许改 dev-record。
            if str(task.get("status") or "") == "blocked":
                continue
            if relative == f".meta-flow/dev-records/{task_id}.md":
                return True
        return False
    for task in tasks:
        # blocked 任务不得继续写交付源码；上报只走上报通道（handoff）。
        if str(task.get("status") or "") == "blocked":
            continue
        stage = _task_current_stage(task)
        if stage is not None:
            if _stage_readonly(stage):
                continue
            patterns = _stage_allowed_paths(stage)
        else:
            patterns = [str(item) for item in task.get("allowed_paths") or []]
        # 0142：standalone verify 的 evidence 基座是任务 bundle；allowed_paths
        # 中的 evidence 模式不授权交付库写入（bundle evidence 由 process paths
        # 授权），避免 verify 证据落进交付库。
        if _verify_evidence_task(task):
            if _evidence_scoped_pattern(relative):
                continue
            patterns = [
                item for item in patterns if not _evidence_scoped_pattern(item)
            ]
        if _matches(relative, patterns, base=base):
            return True
    return _worker_lease_allows(base, relative, session_id)


def _worker_skill_read(base: Path, relative: str) -> bool:
    """Allow only role documents, including a glob if every match belongs to Worker."""
    if not relative.startswith((".agents/skills/", ".claude/skills/")):
        return False
    from .host_adapter.role_skills import SKILL_ROOTS, role_triggers

    parts = relative.split("/")
    if len(parts) != 4 or "/".join(parts[:2]) not in SKILL_ROOTS.values() or parts[3] != "SKILL.md":
        return False
    names = role_triggers("worker").values()
    if parts[2] != "*" and parts[2] not in names:
        return False
    try:
        paths = list(base.glob(relative)) if parts[2] == "*" else [base / relative]
        return bool(paths) and all(
            path.parent.name in names and path.is_file() and path.resolve(strict=True) == path
            for path in paths
        )
    except (OSError, RuntimeError):
        return False


def _delivery_read_allowed(
    relative: str,
    tasks: list[dict[str, Any]],
    *,
    base: Path | None = None,
    session_id: str | None = None,
) -> bool:
    """Worker instructions are available before claim. Delivery files require task scope."""
    if base is not None and _worker_skill_read(base, relative):
        return True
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
        if _read_scope_directory(relative, paths):
            return True
    return _worker_lease_allows(base, relative, session_id)


def _read_scope_directory(relative: str, patterns: list[str]) -> bool:
    """读侧目录节点：``src/**`` 允许读目录 ``src``（copytree 源等）。

    只用于读授权；写侧仍不把目录节点当白名单（``rm -rf src`` 仍拒绝）。
    """
    rel = relative.replace("\\", "/").rstrip("/")
    for pattern in patterns:
        raw = str(pattern).replace("\\", "/").strip().rstrip("/")
        if not raw.endswith("/**"):
            continue
        prefix = raw[:-3].rstrip("/")
        if prefix and rel == prefix:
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


def _budget_hint(role: str) -> str:
    if role == "worker":
        return "请用 mf context expand <path> --reason packet_missing 分段读取"
    return "请在授权范围内用 Read 的 offset 和 limit 分段读取，或申请拆分输入"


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
        "跨角色事项交由对应角色的独立会话处理；"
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
            "跨角色事项交由对应角色的独立会话处理]"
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
    实现写 handoff/dev-record；旧任务无 pipeline 时保持原白名单（M1）。
    blocked 任务（无 lease）只允许 handoff.md 上报，不得继续改实现证据。"""
    posix = "/" + relative.replace("\\", "/")
    if "/tasks/" not in posix:
        return False
    if str(task.get("status") or "") == "blocked":
        return Path(relative).name == "handoff.md"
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


def _active_tasks(
    contract: Path, delivery: str | None, session_id: str | None = None
) -> list[dict[str, Any]]:
    items = []
    current = _current_roadmap(contract)
    for path in sorted((contract / "roadmap").glob("*/phases/*/tasks/T*/TASK.yaml")):
        task = _load_yaml(path)
        if task.get("status") != "in_progress":
            continue
        # 写授权只认当前租约，不能借用同交付库另一会话的 allowed_paths，
        # 也不能凭历史 implemented_session_id 获得返工阶段的写权限。
        stage = _task_current_stage(task)
        lease = (stage or {}).get("lease") or task.get("lease") or {}
        if not isinstance(lease, dict):
            continue
        if lease.get("session_id") and lease["session_id"] != roles.current_session_id(session_id):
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


def _reporting_tasks(
    contract: Path, delivery: str | None, session_id: str | None = None
) -> list[dict[str, Any]]:
    """blocked 任务 handoff 上报通道（MFP-0134）。

    blocked 任务无 lease；同一实现会话（implemented_session_id/旧 lease）可写
    本任务 handoff 上报。legacy 卡未记录任何会话时仅在唯一 blocked 任务上回退；
    其他情况 fail-closed（不能证明同一会话）。
    """
    items: list[dict[str, Any]] = []
    current = _current_roadmap(contract)
    for path in sorted((contract / "roadmap").glob("*/phases/*/tasks/T*/TASK.yaml")):
        task = _load_yaml(path)
        if task.get("status") != "blocked":
            continue
        if current and str(task.get("roadmap") or "") and str(task.get("roadmap")) != current:
            continue
        mode = _task_scope_mode(task)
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
    if not items:
        return []
    sid = roles.current_session_id(session_id)
    matched = [task for task in items if sid and sid in _task_session_ids(task)]
    if matched:
        return matched
    if len(items) == 1 and not _task_session_ids(items[0]):
        return items
    return []


def _reporting_handoff_match(
    relative: str, reporting: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """blocked 任务只放行本任务 handoff.md（contract bundle 上报）。"""
    for task in reporting:
        if _path_in_prefix(relative, _task_bundle_prefix(task)) and (
            Path(relative).name == "handoff.md"
        ):
            return task
    return None


def _reporting_local_handoff(relative: str, reporting: list[dict[str, Any]]) -> bool:
    """blocked 任务本地 handoff 副本（.meta-flow/handoffs/<task>.md）上报。"""
    for task in reporting:
        task_id = str(task.get("id") or "")
        if task_id and relative == f".meta-flow/handoffs/{task_id}.md":
            return True
    return False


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


def _guard_contract_input_path(contract: Path, ref: Any) -> str | None:
    """任务 inputs 引用解析为 contract 相对路径（只读继承）。"""
    text = str(ref or "").strip()
    if not text or text.startswith(("http://", "https://")):
        return None
    root = contract.resolve()
    candidate = Path(text).expanduser()
    candidates = (
        [candidate]
        if candidate.is_absolute()
        else [contract / candidate, contract / "standards" / f"{text}.md"]
    )
    for item in candidates:
        try:
            resolved = item.resolve()
        except OSError:
            continue
        if resolved.is_relative_to(root) and resolved.is_file():
            return resolved.relative_to(root).as_posix()
    return None


def _guard_task_input_paths(
    contract: Path | None, task: dict[str, Any]
) -> list[str]:
    if contract is None:
        return []
    paths: list[str] = []
    inputs = task.get("inputs")
    inputs = inputs if isinstance(inputs, dict) else {}
    for refs in inputs.values():
        values = refs if isinstance(refs, list) else [refs]
        for ref in values:
            resolved = _guard_contract_input_path(contract, ref)
            if resolved:
                paths.append(resolved)
    review = task.get("review")
    review = review if isinstance(review, dict) else {}
    for record in review.get("inputs") or []:
        if isinstance(record, dict):
            value = str(record.get("path") or "").strip()
            if value:
                paths.append(value)
    return paths


def _guard_command_path_tokens(text: Any) -> list[str]:
    tokens: list[str] = []
    for raw in re.split(r"[\s;|&()]+", str(text or "")):
        token = raw.strip("\"'`,:=")
        if not token or token.startswith(("-", "$", "~", "!")):
            continue
        if "=" in token or token.startswith(("http://", "https://")):
            continue
        token = token.split("::", 1)[0].replace("\\", "/")
        if token.startswith("/") or re.match(r"^[A-Za-z]:/", token):
            continue
        if "/" in token or _FILE_EXT_RE.search(token):
            tokens.append(token)
    return tokens


def _guard_verify_scope_paths(
    contract: Path | None, task: dict[str, Any]
) -> list[str]:
    """verify 任务读取/执行范围：verifies 目标 allowed_paths + 验收命令路径。"""
    paths: list[str] = []
    if contract is not None:
        for target_id in task.get("verifies") or []:
            data = _find_task_data(contract, str(target_id))
            if data is not None:
                paths.extend(str(item) for item in data.get("allowed_paths") or [])
    verify_scope = task.get("verify_scope")
    if isinstance(verify_scope, list):
        for record in verify_scope:
            if isinstance(record, dict):
                value = str(record.get("path") or "").strip()
                if value:
                    paths.append(value)
    refs: list[str] = []
    if task.get("verify"):
        refs.append(str(task["verify"]))
    for item in task.get("acceptance") or []:
        if isinstance(item, dict) and item.get("command"):
            refs.append(str(item["command"]))
    for ref in refs:
        paths.extend(_guard_command_path_tokens(ref))
    return paths


def _review_scope_paths(task: dict[str, Any], contract: Path | None) -> list[str]:
    """GUARD-R08 与 R14：review 与 verify 可读范围。

    - 任务自身 review.scope；
    - review 任务继承被评审任务 allowed_paths、must_read（inputs）与 review_scope；
    - verify 任务默认附加 contract specs/standards 与被验证对象 verify_scope。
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
                scope.extend(_guard_task_input_paths(contract, data))
                target_review = data.get("review")
                target_review = target_review if isinstance(target_review, dict) else {}
                scope.extend(
                    str(item) for item in target_review.get("scope") or [] if item
                )
        scope.extend(_guard_task_input_paths(contract, task))
    elif kind == "verify":
        scope.extend(
            [
                "specs/**",
                "standards/**",
            ]
        )
        scope.extend(_guard_verify_scope_paths(contract, task))
        scope.extend(_guard_task_input_paths(contract, task))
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


def _task_input_match(
    relative: str,
    tasks: list[dict[str, Any]],
    contract: Path | None,
    *,
    session_id: str | None = None,
) -> dict[str, Any] | None:
    """0133：任务 inputs/must_read 的精确路径可只读，只认当前会话活动任务。

    与 review/verify 的 review_scope 不同，这里不扩大到任务 bundle 或目录，
    只放行任务卡 inputs 明确列出的 contract 相对路径；未列入的其他任务
    evidence 仍拒绝（fail-closed）。
    """
    for task in _current_tasks(tasks, session_id):
        paths = _guard_task_input_paths(contract, task)
        if paths and _matches(relative, paths):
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
    """段内首个可执行程序（launcher 选项/取值由 ``_program_at`` 跳过）。"""
    tokens = _bash_tokens(segment)
    program = _program_at(tokens)
    if program is None:
        return None
    _index, name, rest, _base = program
    return name, rest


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


def _has_nested_execution(segment: str) -> bool:
    quote = ""
    escaped = False
    for index, char in enumerate(segment):
        if escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif char == quote:
            quote = ""
        elif not quote and char in {"'", '"'}:
            quote = char
        elif quote != "'" and (char == "`" or segment.startswith("$(", index)):
            return True
        elif not quote and (char == "&" or segment.startswith(("<(", ">("), index)):
            return True
    return bool(quote or escaped)


def _mf_literal_arguments(segment: str, name: str, rest: list[str]) -> bool:
    """Only direct CLI arguments are data. Keep checking nested execution."""
    if name not in {"mf", "mf.exe", "meta_flow", "meta_flow.cli"}:
        return False
    # Only classify the program here. Redirect targets still go through write checks.
    if _help_only_command(_strip_shell_redirects_text(segment)):
        return True
    if _has_nested_execution(segment):
        return False
    return rest[:1] == ["bug"]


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
        if _mf_literal_arguments(segment, name, rest):
            continue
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
        if _mf_literal_arguments(segment, name, rest):
            continue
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
    """外部动作授权文件只能通过授权 CLI 写入。"""
    return path.name == "external-authorizations.yaml" and ".meta-flow" in path.parts


def _manager_managed_write(path: Path, contract: Path) -> str | None:
    if path.match(".meta-flow/anchors/*.json"):
        return "角色静态绑定由 mf 安装维护，请交 Maintainer 核对"
    if path.is_relative_to(contract) and path.match("roadmap/*/phases/*/tasks/*/TASK.yaml"):
        return "任务状态请通过 mf task 或 mf r5 task 更新"
    return None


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
    # F4/D2-8：verify 受控执行通道；命令/路径门由 check_task 校验并以
    # shell=False 执行，guard 不把 acceptance 参数误判为写路径。
    ("task", "check"),
)


_PIPELINE_FILTER_COMMANDS = {
    "head",
    "tail",
    "wc",
    "cut",
    "tr",
    "column",
    "nl",
    "fmt",
    "fold",
    "rev",
    "tac",
    "paste",
    "join",
    "cat",
    "sort",
    "uniq",
    "grep",
    "egrep",
    "fgrep",
    "rg",
}


def _looks_pathlike_token(token: str, base: Path) -> bool:
    """管道过滤器 token 是否像显式路径（有路径就交给正常读授权）。"""
    raw = token.strip("'\"")
    if not raw or raw in {"-", "inplace"}:
        return False
    if raw.startswith(("http://", "https://")):
        return False
    expanded = os.path.expandvars(raw)
    candidate = Path(expanded).expanduser()
    if candidate.is_absolute() or "/" in expanded or expanded.startswith("."):
        return True
    try:
        return (base / candidate).exists()
    except OSError:
        return True


def _pipeline_filter_only(segment: str, base: Path) -> bool:
    """纯过滤器段：无写形态、无选项值文件输入、无显式读路径。"""
    program = _segment_program(segment)
    if program is None:
        return False
    name, rest = program
    if name not in _PIPELINE_FILTER_COMMANDS:
        return False
    if _read_command_danger_option(name, rest):
        return False
    positionals = _positional_args(rest)
    if name in READ_PATTERN_COMMANDS and positionals:
        has_pattern_option = any(
            token in {"-e", "--regexp"}
            or token.startswith("--regexp=")
            or (token.startswith("-e") and not token.startswith("--"))
            for token in rest
        )
        if not has_pattern_option:
            positionals = positionals[1:]
    for token in positionals:
        if _looks_pathlike_token(token, base):
            return False
    return True


def _readonly_pipeline(command: str, cwd: Path) -> bool:
    """只读管道/串联命令：mf 只读子命令 + 无路径纯过滤器（MFP-0131）。

    R2 返工：非 mf 段不得再以“读命令”身份跳过路径校验；只有无写形态、
    无显式路径的纯过滤器（head/tail/wc/...）可与 mf 只读命令同管道早退；
    含路径的段交给正常读授权逐条校验（越界仍拒绝）。
    """
    if any(marker in command for marker in ("<(", ">(", "`", "$(")):
        return False
    if _has_redirect_write(command):
        return False
    segments = _command_segments(command)
    if not segments:
        return False
    saw_readonly_mf = False
    for segment in segments:
        program = _segment_program(segment)
        if program is None:
            return False
        name, rest = program
        if name in {"mf", "mf.exe", "meta_flow", "meta_flow.cli"}:
            sub = tuple(Path(token.strip("'\"")).name for token in rest[:2])
            if sub in READONLY_MF_PREFIXES:
                saw_readonly_mf = True
                continue
            return False
        if not _pipeline_filter_only(segment, cwd):
            return False
    return saw_readonly_mf


def _tool_read_command(command: str) -> bool:
    """pytest/ruff/uv run pytest|ruff 参数按读处理（F4/D2-8）。"""
    for segment in _command_segments(command):
        program = _segment_program(segment)
        if program is None:
            continue
        name, rest = program
        if name in READ_TOOL_PROGRAMS:
            return True
        if name == "uv" and rest and rest[0] == "run":
            tail = list(rest[1:])
            position = 0
            while position < len(tail) and tail[position].startswith("-"):
                position += 1
            tail = tail[position:]
            if tail and Path(tail[0]).name in READ_TOOL_PROGRAMS:
                return True
            if (
                tail
                and PYTHON_PROGRAM_RE.fullmatch(Path(tail[0]).name)
                and "-m" in rest
            ):
                index = rest.index("-m")
                if (
                    index + 1 < len(rest)
                    and Path(rest[index + 1]).name in READ_TOOL_PROGRAMS
                ):
                    return True
        if PYTHON_PROGRAM_RE.fullmatch(name) and "-m" in rest:
            index = rest.index("-m")
            if index + 1 < len(rest) and Path(rest[index + 1]).name in READ_TOOL_PROGRAMS:
                return True
    return False


def _session_env_tamper(command: str) -> bool:
    """R7 返工：命令是否显式移除/覆盖宿主会话标识（env -u/-i/赋值）。

    ``env -u CLAUDE_CODE_SESSION_ID``、``env -i`` 与
    ``CLAUDE_CODE_SESSION_ID=...`` 前缀会让 CLI 拿不到 viewer_session，
    不能成为静默绕过 viewer 独立性的通道。
    """
    for segment in _command_segments(command):
        tokens = _bash_tokens(segment)
        first_name = Path(tokens[0].strip("'\"")).name if tokens else ""
        for index, token in enumerate(tokens):
            if token in {"-i", "--ignore-environment"} and first_name == "env":
                return True
            if token in roles.SESSION_ENVS:
                previous = tokens[index - 1] if index else ""
                if previous in {"-u", "--unset"}:
                    return True
            key, sep, value = token.partition("=")
            if sep and key in roles.SESSION_ENVS:
                return True
            if key == "--unset" and value in roles.SESSION_ENVS:
                return True
    return False


def _mf_bug_viewer_command(command: str) -> bool:
    """R7 返工：命令是否执行 ``mf bug verify|close|fix``（viewer/session 链）。"""
    for segment in _command_segments(command):
        tokens = _bash_tokens(segment)
        program = _program_at(tokens)
        if program is None:
            continue
        _index, name, rest, _base = program
        if name not in {"mf", "mf.exe", "meta_flow", "meta_flow.cli"}:
            continue
        positional = [token for token in rest if not token.startswith("-")]
        if (
            len(positional) >= 2
            and positional[0] == "bug"
            and positional[1] in {"verify", "close", "fix"}
        ):
            return True
    return False


def _explicit_viewer_session(command: str) -> bool:
    """命令是否显式给出 ``--viewer-session``（合法通道，不依赖 env）。"""
    for token in _bash_tokens(command):
        if token == "--viewer-session" or token.startswith("--viewer-session="):
            return True
    return False


def _acceptance_command_match(
    command: str, tasks: list[dict[str, Any]]
) -> bool:
    """命令是否等于任务卡 acceptance/verify 命令（验收命令放行依据）。"""
    normalized = " ".join(_bash_tokens(command)).strip()
    for task in tasks:
        values: list[str] = []
        if task.get("verify"):
            values.append(str(task["verify"]))
        for item in task.get("acceptance") or []:
            if isinstance(item, dict) and item.get("command"):
                values.append(str(item["command"]))
        for raw in values:
            try:
                candidate = " ".join(_bash_tokens(str(raw))).strip()
            except ValueError:
                candidate = str(raw).strip()
            if candidate and candidate == normalized:
                return True
    return False


def _help_only_command(command: str) -> bool:
    """GUARD-R02：mf 子命令 help 是只读帮助，不按外部动作或写命令误判。

    BUG-0023：help 混入文件重定向时不属于只读，仍走写路径校验。
    """
    if _has_redirect_write(command) or _has_nested_execution(command):
        return False
    if len(_command_segments(command)) != 1:
        return False
    tokens = _bash_tokens(command)
    program = _program_at(tokens)
    if program is None:
        return False
    _index, name, rest, _base = program
    if name not in {"mf", "mf.exe", "meta_flow", "meta_flow.cli"}:
        return False
    options = rest[:rest.index("--")] if "--" in rest else rest
    return any(item in {"--help", "-h"} for item in options)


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


def _tool_source_file(path: Path, workspace: Path) -> bool:
    if not path.is_relative_to(workspace):
        return False
    if any(path.is_relative_to(root) for root in _maintainer_source_roots()):
        return True
    local = _load_yaml(workspace / ".meta-flow" / "workspace.yaml")
    for entry in local.get("subprojects") or []:
        if not isinstance(entry, dict) or not entry.get("path"):
            continue
        repo = (workspace / entry["path"]).resolve()
        if (repo.is_relative_to(workspace) and path.is_relative_to(repo)
                and (repo / "src/meta_flow").is_dir() and (repo / "pyproject.toml").is_file()):
            return True
    return False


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
    "twine": "publish",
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


def _program_at(
    tokens: list[str], base: Path | None = None
) -> tuple[int, str, list[str], Path | None] | None:
    """返回首个可执行 token 的下标/名称/剩余参数/launcher 后的 cwd。

    launcher（env/sudo/time/...）的选项与取值跳过沿用既有 branch guard
    工具（``_launcher_skip``）；无法解析时返回 ``UNRESOLVABLE_PROGRAM``
    哨兵，由调用方保守拒绝。解释器程序文本本身不再建模（CHG-0034）。

    BUG-0035：``base`` 透传给 ``_launcher_skip``，env -C/--chdir、
    sudo -D/--chdir 的目录变化随返回值交给调用方，不再丢弃后按旧 base
    解析裸文件名。
    """
    index = 0
    current = base
    while index < len(tokens):
        raw = tokens[index]
        name = Path(raw.strip("'\"")).name
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", raw):
            index += 1
            continue
        if name in _LAUNCHER_PREFIXES:
            index, current, error, runs = _launcher_skip(
                name, tokens, index, current
            )
            if error is not None:
                return 0, UNRESOLVABLE_PROGRAM, tokens, current
            if not runs:
                return None
            continue
        return index, name, tokens[index + 1 :], current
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


_PIP_READONLY_SUBCOMMANDS = {"list", "show", "freeze", "check", "help"}
# MFP-0052：外部动作识别额外覆盖的 launcher 形态。读/写路径分类仍只
# 使用 ``_LAUNCHER_PREFIXES``（xargs 等对读语义的建模超出最小门卫范围）。
_EXTERNAL_LAUNCHER_PREFIXES = _LAUNCHER_PREFIXES | {
    "setsid",
    "timeout",
    "xargs",
}
_EXTERNAL_LAUNCHER_FLAGS: dict[str, set[str]] = {
    "setsid": {"-f", "--fork", "-w", "--wait", "-c", "--ctty"},
    "timeout": {"-v", "--verbose", "--foreground", "--preserve-status"},
    "xargs": {
        "-0",
        "--null",
        "-r",
        "--no-run-if-empty",
        "-t",
        "--verbose",
        "-p",
        "--interactive",
        "-x",
        "--exit",
        "-o",
        "--open-tty",
        "--show-limits",
    },
}
_EXTERNAL_LAUNCHER_VALUE_OPTIONS: dict[str, set[str]] = {
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
    "xargs": {
        "-a",
        "--arg-file",
        "-d",
        "--delimiter",
        "-E",
        "--eof",
        "-I",
        "--replace",
        "-L",
        "--max-lines",
        "-n",
        "--max-args",
        "-P",
        "--max-procs",
        "-s",
        "--max-chars",
        "--process-slot-var",
    },
}
_EXTERNAL_LAUNCHER_NO_EXEC: dict[str, set[str]] = {
    "setsid": {"--help", "--version"},
    "timeout": {"--help", "--version"},
    "xargs": {"--help", "--version"},
}


def _pip_external_action(rest: list[str]) -> str | None:
    """pip 子命令最小分类：只读子命令不按外部动作误伤（N6）。

    ``install/download/uninstall`` 等（含带全局选项的写法）保守按 install
    处理；``list/show/freeze/check/help`` 与 ``--version`` 为只读。
    """
    positionals = [token.strip("'\"") for token in rest if not token.startswith("-")]
    if not positionals:
        return None
    if positionals[0] in _PIP_READONLY_SUBCOMMANDS:
        return None
    return "install"


def _python_external_action(rest: list[str]) -> str | None:
    index = 0
    while index < len(rest):
        token = rest[index]
        if token == "-m" and index + 1 < len(rest):
            module = Path(rest[index + 1].strip("'\"")).name.lower()
            if module == "twine" and "upload" in rest[index + 2 :]:
                return "publish"
            if module == "uv" and "publish" in rest[index + 2 :]:
                return "publish"
            if module in {"pip", "pip3"}:
                return _pip_external_action(rest[index + 2 :])
            if module in {"uv", "pipx", "poetry", "conda"}:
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


def _external_launcher_skip(
    name: str, tokens: list[str], index: int
) -> tuple[int, str | None, bool]:
    """跳过外部动作识别用 launcher 选项；返回 (下一 token, error, 是否执行命令)。"""
    if name in _LAUNCHER_PREFIXES:
        next_index, _base, error, runs = _launcher_skip(name, tokens, index, None)
        return next_index, error, runs
    flags = _EXTERNAL_LAUNCHER_FLAGS.get(name, set())
    values = _EXTERNAL_LAUNCHER_VALUE_OPTIONS.get(name, set())
    no_exec = _EXTERNAL_LAUNCHER_NO_EXEC.get(name, set())
    cursor = index + 1
    while cursor < len(tokens):
        token = tokens[cursor]
        if token == "--":
            cursor += 1
            break
        if not token.startswith("-") or token == "-":
            break
        key, sep, _value = token.partition("=")
        if token in no_exec or (sep and key in no_exec):
            return cursor + 1, None, False
        if token in flags or (sep and key in flags):
            cursor += 1
            continue
        attached_value: str | None = None
        if (
            not token.startswith("--")
            and len(token) > 2
            and token[:2] in values
        ):
            attached_value = token[2:]
            key = token[:2]
        if token in values or (sep and key in values) or attached_value is not None:
            if attached_value is not None or sep:
                cursor += 1
            else:
                if cursor + 1 >= len(tokens):
                    return cursor, f"{name} 选项 {token} 缺少参数，保守拒绝", False
                cursor += 2
            continue
        return cursor, f"{name} 选项 {token} 无法静态解析，保守拒绝", False
    if name == "timeout":
        if cursor >= len(tokens):
            return cursor, f"{name} 缺少超时时间与命令，保守拒绝", False
        cursor += 1  # timeout 的首个位置参数是超时时长，不是命令
    if cursor >= len(tokens):
        if name == "xargs":
            # 无命令时 xargs 默认执行 echo，不构成外部动作。
            return cursor, None, False
        return cursor, f"{name} 缺少命令，保守拒绝", False
    return cursor, None, True


def _contains_external_program(tokens: list[str]) -> bool:
    """参数/子命令中是否出现外部动作候选程序（未知包装保守拒绝）。"""
    for token in tokens:
        name = Path(token.strip("'\"")).name
        if (
            name in _EXTERNAL_LAUNCHER_PREFIXES
            or name in EXTERNAL_PROGRAMS
            or name in BASH_SHELLS
            or name in {"git", "pip", "pip3"}
            or re.fullmatch(r"python[0-9.]*", name)
        ):
            return True
    return False


def _external_program_at(
    tokens: list[str],
) -> tuple[int, str, list[str], bool] | None:
    """返回外部动作识别用的首个程序与是否经过 launcher 包装。"""
    index = 0
    wrapped = False
    while index < len(tokens):
        raw = tokens[index]
        name = Path(raw.strip("'\"")).name
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", raw):
            index += 1
            continue
        if name in _EXTERNAL_LAUNCHER_PREFIXES:
            wrapped = True
            index, error, runs = _external_launcher_skip(name, tokens, index)
            if error is not None:
                return 0, UNRESOLVABLE_PROGRAM, tokens, wrapped
            if not runs:
                return None
            continue
        return index, name, tokens[index + 1 :], wrapped
    return None


def _maintenance_shell(command: str) -> str:
    """A quoted cat heredoc contains literal file data, not shell commands."""
    return re.sub(
        r"""(?m)^(?P<head>[ \t]*cat[ \t]+(?:>>?[ \t]*(?:"[^"\n]+"|'[^'\n]+'|[\w./-]+)[ \t]+)?)"""
        r"""<<[ \t]*(?P<quote>['"])(?P<end>\w+)(?P=quote)[ \t]*\n"""
        r"""(?s:.*?)^(?P=end)$""",
        r"\g<head>",
        command,
    )


def _offline_test_install(command: str, cwd: Path, root: Path) -> bool:
    """One direct uv invocation with a literal wheel and an evidence-local venv."""
    if not command.startswith("uv pip install ") or not re.fullmatch(r"""[\w./ '"-]+""", command):
        return False
    try:
        args = shlex.split(command)
        if len(args) != 7 or args[:3] != ["uv", "pip", "install"]:
            return False
        if args[3:5] != ["--offline", "--python"]:
            return False
        if any(arg.startswith("-") or ".." in Path(arg).parts for arg in args[5:]):
            return False
        evidence = root / "evidence"
        python = cwd / args[5]
        wheel = cwd / args[6]
        env = python.parent.parent
        if not (env.is_relative_to(evidence) and env != evidence and env.resolve() == env
                and python == env / "bin/python" and python.parent.resolve() == python.parent
                and python.is_file() and wheel.suffix == ".whl" and wheel.is_file()
                and wheel.resolve() == wheel and wheel.is_relative_to(evidence)):
            return False
        cfg = env / "pyvenv.cfg"
        if not cfg.is_file() or cfg.is_symlink():
            return False
        lines = cfg.read_text(encoding="utf-8").lower().splitlines()
        return "include-system-site-packages = false" in lines and any(
            site.is_dir() and site.resolve() == site
            for site in env.glob("lib/python*/site-packages")
        )
    except (ValueError, OSError, RuntimeError):
        return False


def _local_maintenance_command(name: str, args: list[str]) -> bool:
    """Classify one direct command only. Later segments still need inspection."""
    if name == "git":
        while len(args) >= 2 and args[0] == "-C":
            args = args[2:]
        return args in (
            ["tag"], ["tag", "-l"], ["tag", "--list"], ["remote"],
            ["remote", "-v"], ["remote", "--verbose"],
        ) or args[:2] == ["remote", "get-url"]
    if name in {"pip", "pip3", "uv"} and args[-1:] in (["--help"], ["-h"]):
        return args[:-1] in (["install"], ["tool", "install"], ["pip", "install"])
    if name == "uv":
        if args[:2] == ["pip", "install"] and {"--offline", "--dry-run"}.issubset(args):
            wheels = [arg for arg in args[2:] if arg not in {"--offline", "--dry-run"}]
            return bool(wheels) and all(
                arg.endswith(".whl") and not arg.startswith("-") and "://" not in arg
                for arg in wheels
            )
        return args in (["tool", "list"], ["tool", "dir"], ["python", "list"]) or (
            len(args) >= 2 and args[0] == "pip" and args[1] in _PIP_READONLY_SUBCOMMANDS
        )
    return name == "mf" and args[:1] in (["install"], ["upgrade"], ["bootstrap"])


def _substitution_bodies(command: str):
    """Inspect common substitutions without treating single-quoted examples as execution."""
    quote = ""
    escaped = False
    for index, char in enumerate(command):
        if escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif char == quote:
            quote = ""
        elif not quote and char in {"'", '"'}:
            quote = char
        elif quote != "'" and (char == "`" or command.startswith("$(", index)):
            end = "`" if char == "`" else ")"
            start = index + (1 if char == "`" else 2)
            yield command[start:].partition(end)[0]


def _external_action_info(
    command: str, *, depth: int = 0, seen: set[str] | None = None,
    local_maintenance: bool = False,
) -> tuple[str | None, bool]:
    """识别外部动作，并标记是否经 launcher 包装（MFP-0052）。

    返回值 ``(action, wrapped)``：``action`` 为空表示未发现外部动作；
    ``wrapped`` 为 True 表示命令经 sudo/env/command/nohup/time/nice/stdbuf/
    xargs/setsid/timeout 等 launcher 包装（或包装形态无法证明），授权后
    也只允许直接形式。
    """
    if seen is None:
        seen = set()
    if depth > MAX_SHELL_DEPTH or command in seen:
        return "无法判定的嵌套外部动作", True
    seen.add(command)
    if "$(" in command or "`" in command:
        for body in _substitution_bodies(command):
            action, _ = _external_action_info(body, depth=depth + 1, seen=seen.copy())
            if action:
                return action, True
    for segment in _command_segments(command):
        tokens = _bash_tokens(segment)
        program = _external_program_at(tokens)
        if program is None:
            continue
        index, name, rest, wrapped = program
        if local_maintenance and not wrapped and _local_maintenance_command(name, rest):
            continue
        if name == UNRESOLVABLE_PROGRAM:
            return "无法判定的 launcher 外部动作", True
        if name in BASH_SHELLS:
            nested = _nested_shell_parts(tokens, index)
            if nested == SHELL_OPTIONS_UNSAFE:
                # R15：带值/未知选项无法定位 -c 内层；外部动作识别保持原语义
                # （不递归），读写分类由 _bash_extract 保守拒绝。
                continue
            if nested is not None:
                nested_command, next_index = nested
                if next_index < len(tokens):
                    # `bash -c git push`（无引号）只取下一个 token 会漏掉参数
                    nested_command = " ".join(tokens[next_index - 1 :])
                action, inner_wrapped = _external_action_info(
                    nested_command, depth=depth + 1, seen=seen
                )
                if action is not None:
                    return action, wrapped or inner_wrapped
            continue
        if name in {"python", "python3"} or re.fullmatch(r"python[0-9.]*", name):
            action = _python_external_action(rest)
            if action is not None:
                return action, wrapped
            continue
        if name == "git":
            action = _git_external_action(rest)
            if action is not None:
                return action, wrapped
            continue
        if name in {"pip", "pip3"}:
            action = _pip_external_action(rest)
            if action is not None:
                return action, wrapped
            continue
        if name == "twine" and "upload" not in rest:
            continue
        if name in EXTERNAL_PROGRAMS:
            if name in {"npm", "pnpm", "yarn"}:
                sub = next((item for item in rest if not item.startswith("-")), "")
                if sub in {"install", "i", "add", "ci"}:
                    return "install", wrapped
                continue
            return EXTERNAL_PROGRAMS[name], wrapped
        if name == "uv" and rest:
            first = next((item for item in rest if not item.startswith("-")), "")
            if first == "publish":
                return "publish", wrapped
            if first == "tool" or first in EXTERNAL_UV_SUBCOMMANDS:
                return "install", wrapped
        elif name == "mf" and rest:
            if any(item in {"--help", "-h"} for item in rest):
                # GUARD-R02：help 只读，不视为外部或不可逆动作
                continue
            action = next((item for item in rest if not item.startswith("-")), "")
            if action == "dev" and len(rest) >= 2 and rest[1] in DEV_EXTERNAL_ACTIONS:
                return DEV_EXTERNAL_ACTIONS[rest[1]], wrapped
            if action in EXTERNAL_MF_ACTIONS:
                return f"mf {action}", wrapped
        elif (
            name in BASH_READ_COMMANDS
            or name in BASH_WRITE_COMMANDS
            or name in CONTROL_PROGRAMS
            or name in READ_TOOL_PROGRAMS
        ):
            continue
        else:
            # 未知程序可能把外部动作作为参数/子命令执行（如未登记 launcher）；
            # 出现外部动作候选时无法证明，fail-closed（A3 未知形态）。
            if _contains_external_program(rest):
                return "无法判定的嵌套外部动作", True
    return None, False


DEV_EXTERNAL_ACTIONS = {"clone": "git clone", "update": "git pull", "install": "install"}


def _external_action(
    command: str, *, depth: int = 0, seen: set[str] | None = None
) -> str | None:
    """识别 maintainer 的外部/不可逆动作（DP-ROLE-01 §7.1）。"""
    action, _wrapped = _external_action_info(command, depth=depth, seen=seen)
    return action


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
        _index, name, rest, _base = program
        if name not in {"mf", "mf.exe"}:
            continue
        if _help_only_command(segment):
            continue
        positional = [item.strip("'\"") for item in rest if not item.startswith("-")]
        if len(positional) >= 2 and (positional[0], positional[1]) in ROLE_ADMIN_ACTIONS:
            return f"mf {positional[0]} {positional[1]}"
    return None


def _archive_move_command_error(command: str, role: str) -> str | None:
    """T106/0036：archive move 是命令级用户授权的写操作，角色侧 fail-closed。

    manager/maintainer 由 CLI 授权门校验 ``--authorized-by/--reason``（AI 不得
    自授权）；worker/designer 不得调用。guard 不放宽 archive 写路径，本检查
    只增加角色防线（命令内受控迁移是唯一通道）。
    """
    if role in {"manager", "maintainer"}:
        return None
    for segment in _command_segments(command):
        program = _segment_program(segment)
        if program is None:
            continue
        name, rest = program
        if name not in {"mf", "mf.exe", "meta_flow", "meta_flow.cli"}:
            continue
        if _help_only_command(segment):
            continue
        positional = [item.strip("'\"") for item in rest if not item.startswith("-")]
        if (
            len(positional) >= 2
            and positional[0] == "archive"
            and positional[1] == "move"
        ):
            return (
                "archive move 只允许 manager/maintainer 在命令级用户授权下执行；"
                f"{role} 不得迁移归档（fail-closed）"
            )
    return None


def _external_authorization_valid(
    workspace_root: Path | None, action: str, *, session_id: str | None = None
) -> bool:
    """Validate the exact action and scope. Dialog grants belong to one host session."""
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
        if granted != action:
            continue
        if item.get("workspace_root") and item["workspace_root"] != str(workspace_root):
            continue
        if item.get("project_id"):
            project = identity.workspace_identity(workspace_root) or {}
            if item["project_id"] != project.get("project_id"):
                continue
        if item.get("source") == "dialog":
            sid = roles.current_session_id(session_id)
            if not sid or item.get("session_id") != sid or not str(item.get("user_response") or "").strip():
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
            + roles.external_dialog_hint("git push")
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
        # F1（T102 返工）：-k/--reset-timestamp 可与命令同用（sudo -k cmd），
        # 只重置凭据缓存，不改变“后续命令会被执行”；按 flag 跳过并继续解析
        # 后续程序，避免被当作 no-exec 吞掉整条命令（外部动作/chdir 绕过）。
        "-k",
        "--reset-timestamp",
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
    "nice": {"--help", "--version"},
    "stdbuf": {"--help", "--version"},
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
    "nice": {"-n", "--adjustment"},
    "stdbuf": {
        "-i",
        "--input",
        "-o",
        "--output",
        "-e",
        "--error",
    },
}

_LAUNCHER_NO_EXEC: dict[str, set[str]] = {
    "command": {"-v", "-V"},
    "nohup": {"--help", "--version"},
    "sudo": {
        "-v",
        "-V",
        "-K",
        "-l",
        "--list",
        "-e",
        "--edit",
        "--validate",
        "--remove-timestamp",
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
        attached_value: str | None = None
        if (
            not token.startswith("--")
            and len(token) > 2
            and token[:2] in values
        ):
            attached_value = token[2:]
            key = token[:2]
        if (
            token in values
            or (sep and key in values)
            or attached_value is not None
        ):
            if attached_value is not None:
                raw_value = attached_value
                next_cursor = cursor + 1
            elif sep:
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
        # Preserve unknown cwd for the read guard and any later push.
        return None, None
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
        if nested is None or nested == SHELL_OPTIONS_UNSAFE:
            # R15：带值/未知选项无法定位 -c 内层；push 识别保持原语义
            # （不递归），读写分类由 _bash_extract 保守拒绝。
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
            return "cd、pushd 或 popd 后无法证明 git push 目录，保守拒绝", base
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


def _worker_lease_allows(root: Path | None, relative: str, session_id: str | None) -> bool:
    if not root or not session_id or relative.split("/")[0] in {
        ".meta-flow", ".agents", ".claude", ".codex", ".git",
    }:
        return False
    return _leased_path_allowed(root, "worker", session_id, (relative,))


def _leased_design_write(root: Path, contract: Path, relative: str, session_id: str | None) -> bool:
    if not session_id or not re.fullmatch(r"roadmap/R\d+/phases/P\d+/design/.+", relative):
        return False
    workspace = find_workspace_root(root)
    if not workspace or not contract.is_relative_to(workspace):
        return False
    target = (contract / relative).relative_to(workspace).as_posix()
    candidates = (target, relative) if root == contract else (target,)
    return _leased_path_allowed(root, "designer", session_id, candidates)


def _leased_path_allowed(
    root: Path, role: str, session_id: str, candidates: tuple[str, ...]
) -> bool:
    """Use the same live R5 lease as preflight, rooted at the bound project."""
    from types import SimpleNamespace

    from .runtime_r5 import resolve_paths, runtime_session
    from .task_flow.paths import effective_allowed_scopes, path_allowed
    from .task_flow.production import owns_current_lease

    try:
        if not resolve_paths(root).db_path.is_file():
            return False
        with runtime_session(SimpleNamespace(project_dir=root), required_roles=(role,)) as rt:
            if rt.binding.session_id != session_id:
                return False
            for lease in rt.authority.active_leases():
                if lease.session_id != session_id:
                    continue
                task = rt.flow.task(rt.project_id, lease.task_id)
                scopes = effective_allowed_scopes(task, task.stage)
                if any(path_allowed(path, scopes) for path in candidates):
                    if owns_current_lease(rt.production, task, rt.binding, rt.now()):
                        return True
    except Exception:
        # An unavailable registry cannot expand the existing path policy.
        return False
    return False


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


def _bash_decision(payload: dict[str, Any], cwd: Path, anchor: dict[str, Any] | None) -> dict[str, Any] | None:
    """Bash 路径策略与审计（BUG-0014/R7/R8/R10/R11）。

    覆盖常见读写命令、重定向、引号/绝对路径，展开 `$HOME` 等变量并递归解析
    `sh -c`/`bash -c`；无法安全解析的变量/命令替换/嵌套过深且涉及路径时保守
    deny。契约/交付/读预算 deny 区不放宽；本地 `.meta-flow/improvements/MFP-*.yaml`
    作为受控 write 白名单（带审计）。允许/拒绝持久化到 READ-LOG。
    """
    role, role_root = _event_role(cwd, anchor)
    if role == "unbound":
        return None
    tool_input = payload.get("tool_input") or {}
    command = str(tool_input.get("command") or "") if isinstance(tool_input, dict) else ""
    if not command.strip():
        return None
    analysis_command = command
    if role == "worker":
        analysis_command = _worker_query_form(command)
    read_paths, write_paths, unsafe, unknown_paths = _bash_extract(analysis_command, cwd)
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
        role, role_root, cwd, anchor
    )
    project_id = (role_identity or {}).get("project_id")
    project_kind = (role_identity or {}).get("project_kind")
    anchor_error = _anchor_identity_error(cwd, anchor)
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
    reporting: list[dict[str, Any]] = []
    if role == "worker" and delivery:
        tasks = _active_tasks(contract, delivery, payload.get("session_id"))
        reporting = _reporting_tasks(contract, delivery, payload.get("session_id"))
    elif role == "designer":
        tasks = _designer_tasks(contract)
    write_tasks = tasks + [task for task in reporting if task not in tasks]
    audit_task = str(tasks[0].get("id")) if tasks else (
        str(reporting[0].get("id")) if reporting else "无"
    )
    authorized_external = False
    # ROLE-R18：外部/不可逆动作仅 manager/maintainer 可经用户确认授权执行；
    # designer/worker 不具备外部动作授权（git push 仍由 branch guard 校验当前分支）。
    local_maintenance = (
        role == "maintainer" and project_kind == "meta-flow" and project_id == "meta-flow"
        and anchor is not None and anchor.get("source") == "session-start"
    )
    if local_maintenance:
        command = _maintenance_shell(command)
    if local_maintenance and role_root and _offline_test_install(command, cwd, role_root):
        external, external_wrapped = None, False
    else:
        external, external_wrapped = _external_action_info(
            command, local_maintenance=local_maintenance,
        )
    if external == "python -c 外部动作":
        lowered = command.lower()
        if "git" in lowered and "push" in lowered:
            # 交给 branch guard 的解释器内联 push 校验（fail-closed）
            external = "git push"
    if (
        external is not None
        and external_wrapped
        and role in {"manager", "maintainer"}
    ):
        # MFP-0052：launcher 包装的外部动作无法证明执行形态；授权只覆盖
        # 直接形式，不得用包装器绕过（INV-2）。该授权绕过只针对具备外部
        # 授权的 manager/maintainer；worker/designer 的外部动作由既有角色门
        # 拒绝，git push 仍由 branch guard 校验当前分支（既有 allow 不回归）。
        # branch guard 能给出的更具体拒绝原因（如“不是当前分支”）一并保留。
        push_error = _git_push_command_error(
            command,
            cwd,
            role=role,
            role_root=role_root,
            allow_unobservable=False,
            contract=contract,
        )
        detail = f"；{push_error}" if push_error else ""
        reason = (
            f"launcher 包装的外部动作（{external}）或命令替换不适用用户授权（MFP-0052）："
            "sudo/env/command/nohup/time/nice/stdbuf/xargs/setsid/timeout 等"
            "包装无法证明执行形态，请改用 guard "
            "可证明的直接形式，由助手用 AskUserQuestion 或宿主等价工具询问，获准后再执行；"
            f"未知包装形态保守拒绝（fail-closed）{detail}"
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
    if external is not None:
        if role in {"designer", "worker"} and external in {
            "network",
            "publish",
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
                "请交给 manager/maintainer 用 AskUserQuestion 或宿主等价工具询问，用户同意后由其执行；"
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
                "请交给 manager/maintainer 用 AskUserQuestion 或宿主等价工具询问，用户同意后由其执行；"
                "无授权 BLOCKED，不得静默执行；无法证明的包装形态保守拒绝"
                "（fail-closed）",
                contract=contract,
                role=role,
                role_root=role_root,
            )
        if role in {"manager", "maintainer"} and not _external_authorization_valid(
            workspace_root, external, session_id=payload.get("session_id")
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
                + roles.external_dialog_hint(external),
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
    archive_move_error = _archive_move_command_error(command, role)
    if archive_move_error is not None:
        _audit_guard(
            contract,
            role=role,
            task=audit_task,
            tool="Bash",
            decision="deny",
            command=command,
            reason=archive_move_error,
            project_id=project_id,
        )
        return _deny_with_hint(
            archive_move_error, contract=contract, role=role, role_root=role_root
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
    if (
        _mf_bug_viewer_command(command)
        and _session_env_tamper(command)
        and not _explicit_viewer_session(command)
    ):
        # R7 返工：viewer 会话只能来自宿主 / --viewer-session / 锚点兜底；
        # 不允许用 env -u/-i 或变量覆盖静默移除 CLAUDE_CODE_SESSION_ID。
        reason = (
            "不得通过 env -u/env -i 或 CLAUDE_CODE_SESSION_ID 覆盖移除会话标识；"
            "bug verify/close 的 viewer 会话必须由宿主、--viewer-session 或锚点"
            "提供并记 ledger（fail-closed）"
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
    write_all = bool(write_paths)
    # R1/R6 返工：写意图来自结构化命令分类（写命令/读命令写形态）；
    # 真正的写路径授权仍只认 write_paths（INV-1），无目标时下方 fail-closed。
    write_intent = write_all or _write_form_intent(command)
    max_bytes = _read_budget(contract, role)
    # F4/0131：验收/测试命令按读+执行处理，不套 64KB 单文件预算。
    tool_read = _tool_read_command(command)
    acceptance_command = _acceptance_command_match(command, tasks)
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
    if role == "manager":
        for target in write_paths:
            if reason := _manager_managed_write(target, contract):
                return _deny_with_hint(reason, contract=contract, role=role, role_root=role_root)
    if any(_is_anchor_path(item) for item in write_paths):
        # 锚点只由 SessionStart hook / 用户终端 mf role --as 通过 CLI 写入；
        # 任何工具层直接写（含 manager 委托）都拒绝，防止伪造角色。
        # MFP-0037：maintainer 是最高维护权限，允许删除遗留锚点（降权清理），
        # 但仍禁止创建/改写锚点内容。
        if not (
            role == "maintainer"
            and _anchor_delete_command(command, sorted(write_paths, key=str))
        ):
            return _deny_with_hint(
                "会话角色锚点只能由 SessionStart 或用户终端 mf role --as 写入；"
                "maintainer 仅可删除遗留锚点文件",
                contract=contract,
                role=role,
                role_root=role_root,
            )
    if any(_is_external_auth_path(item) for item in write_paths):
        return _deny_with_hint(
            "外部动作授权只能经 AskUserQuestion 确认后由助手用 mf maintainer authorize-external 写入；"
            "AI/工具层不得伪造",
            contract=contract,
            role=role,
            role_root=role_root,
        )
    if any(identity.is_grant_path(item) for item in write_paths):
        return _deny_with_hint(
            "designer grant 只能由 maintainer 在用户终端运行 mf role grant/revoke 写入；"
            "AI/工具层不得伪造或自授权",
            contract=contract,
            role=role,
            role_root=role_root,
        )
    if not write_intent and (
        _readonly_mf_command(command) or _readonly_pipeline(command, cwd)
    ):
        # 纯只读 expand/show（含 2>&1 | head 等只读管道）：路径授权、grant
        # 校验与 READ-LOG 由 context/archive/check 命令负责，不把路径参数
        # 误判为 Bash 写入（MFP-0025/0027/0051/0128/0131）。
        _audit_guard(
            contract,
            role=role,
            task=audit_task,
            tool="Bash",
            decision="allow",
            paths=[str(path) for path in read_paths],
            command=command,
            parsed=[str(path) for path in read_paths],
            project_id=project_id,
        )
        return None
    deny_reason: str | None = None
    audit_paths = [str(path) for path in read_paths] + sorted(
        str(path) for path in write_paths
    )
    parsed_paths = audit_paths

    if not local_maintenance and write_intent and not write_paths and not unsafe:
        # R1/R6 返工：声明了写形态却解析不到写目标（如 sed -i 无文件、
        # sort -o 缺值）一律 fail-closed，不让“写意图”绕过写边界。
        deny_reason = (
            "检测到写意图但未解析到写目标（fail-closed）：请给出明确输出路径，"
            "或改用已登记的只读命令"
        )
    if role == "worker" and unsafe:
        deny_reason = (
            "无法安全解析 shell 路径（变量/命令替换/嵌套 shell/未知命令），保守拒绝"
        )
    if role == "worker" and deny_reason is None and unknown_paths:
        preview = ", ".join(str(item) for item in unknown_paths[:3])
        deny_reason = (
            "未知命令/无法静态解析的路径参数（fail-closed）: "
            f"{preview}；请使用登记命令（如 mf task check）或显式路径"
        )

    # BUG-0032：生产 maintainer 不能借变量/命令替换/eval 隐藏跨项目目标；
    # 无法静态证明写/读目标属于本项目时 fail-closed。
    if (
        deny_reason is None
        and role == "maintainer"
        and project_kind == "production"
        and unsafe
        and (write_intent or read_paths or SECOND_EVAL_RE.search(command))
    ):
        deny_reason = (
            "生产 maintainer 无法安全解析 shell 路径（变量/命令替换/嵌套 shell/"
            "eval/source），保守拒绝；请使用显式路径"
        )

    def write_path_error(path: Path) -> str | None:
        if role == "worker" and _impl_wt_path(path):
            return (
                "旧 .impl-wt 工作副本路径不可读/写（fail-closed）；"
                "请使用当前交付库路径，不得用旧副本扩大读取边界"
            )
        global_write = _global_home_write_error(
            path,
            role=role,
            project_id=project_id,
            project_kind=project_kind,
        )
        if global_write is not None:
            return global_write
        if path.is_relative_to(_global_home()):
            return None
        isolation = _maintainer_project_isolation_error(
            path, role, project_kind, project_id
        )
        if isolation is not None:
            return isolation
        cross_error = _cross_project_write_error(path, role, project_id)
        if cross_error is not None:
            return cross_error
        mfp_error = _production_mfp_write_error(path, role, project_kind)
        if mfp_error is not None:
            return mfp_error
        if path.is_relative_to(contract):
            relative = path.relative_to(contract).as_posix()
            if role == "maintainer":
                # maintainer root：contract/delivery/workspace/archive 读写执行，
                # 仅保留锚点写入限制（角色来源防伪造）与非阻断审计。
                return None
            if relative.startswith("archive/"):
                return "archive 只读；写入请通过版本关闭流程"
            if relative.startswith("state/"):
                return "state 由 mf 派生写入，禁止直接改"
            if role == "designer":
                if _designer_contract_write(relative) or _leased_design_write(
                    role_root or cwd, contract, relative, payload.get("session_id")
                ):
                    return None
                grants_root = find_workspace_root(role_root or cwd) or role_root
                if grants_root is not None and identity.grant_scope_allows(
                    grants_root, str(path), "Bash"
                ):
                    return None
                own_design_task = _bundle_match(relative, tasks)
                if (
                    own_design_task is not None
                    and _contract_process_write(relative)
                ):
                    return None
                return f"designer 只能写 contract 设计区/本任务流程文件: {relative}"
            if role == "worker":
                if role_root is None:
                    return (
                        "worker 无交付根绑定；请从交付库目录运行，"
                        "或在 CLI 任务命令中使用 --project-dir 指定交付库"
                    )
                if not delivery:
                    return f"交付库缺少 delivery.yaml，无法确定任务作用域: {role_root}"
                task = _bundle_match(relative, write_tasks)
                if task is None:
                    return (
                        "worker 只能写自己 in_progress 或 blocked 上报任务的 bundle；"
                        "提交后不可编辑；blocked 仅可写 handoff.md 上报；"
                        "review NEEDS_REWORK 后用 mf task rework <id> 开始，"
                        "不要用 mf task start"
                    )
                stage = _task_current_stage(task)
                if (
                    stage is not None
                    and _stage_readonly(stage)
                    and not _stage_session_match(stage, payload.get("session_id"))
                ):
                    return (
                        "评审阶段流程文件只能由该阶段评审会话写入"
                        "（阶段 independence session 不一致，fail-closed）"
                    )
                if not _task_process_write(
                    relative, task, session_id=payload.get("session_id")
                ):
                    return "worker 不能写契约基线或其他任务"
                return None
            if role == "manager":
                if _manager_source_denied(path, workspace_root):
                    return "manager 不直接改交付库源码"
                return None
            return "当前角色不能写契约库"
        if role == "designer":
            grants_root = find_workspace_root(role_root or cwd) or role_root
            if grants_root is not None and identity.grant_scope_allows(
                grants_root, str(path), "Bash"
            ):
                return None
            return "designer 只能写 contract 设计区；不能写子项目源码/交付库"
        if role == "worker":
            if role_root is None:
                return (
                    "worker 无交付根绑定；请从交付库目录运行，"
                    "或在 CLI 任务命令中使用 --project-dir 指定交付库"
                )
            if not delivery:
                return f"交付库缺少 delivery.yaml，无法确定任务作用域: {role_root}"
            if path.is_relative_to(role_root):
                relative = path.relative_to(role_root).as_posix()
                for task in write_tasks:
                    if _matches(
                        relative, [str(item) for item in task.get("forbidden") or []]
                    ):
                        return f"路径在任务 forbidden 内: {relative}"
                if _delivery_write_allowed(
                    relative, write_tasks, base=role_root, session_id=payload.get("session_id")
                ):
                    return None
                return (
                    "worker 写入不在当前任务 allowed_paths 内: "
                    f"{relative}；提交后不可编辑；review NEEDS_REWORK 自动回流后"
                    "用 mf task rework <id> 开始；本地 MFP 可写 "
                    ".meta-flow/improvements/MFP-*.yaml"
                )
            if workspace_root is not None and path.is_relative_to(workspace_root):
                if _cross_project_write_denied(path, tasks, workspace_root):
                    return "cross_subproject 任务对声明子项目只读/测试，写拒绝"
                return "worker 不读/写其他交付库或工作区"
            # 工作区外目标（如 /tmp 输出）沿用旧行为：不扩大为交付库写权限，
            # 也不因位于工作区外而误伤只读/临时输出命令。
            return None
        if role == "manager":
            if _manager_source_denied(path, workspace_root):
                return "manager 不直接改交付库源码"
            return None
        return None

    def read_path_error(path: Path) -> str | None:
        if role == "worker" and _impl_wt_path(path):
            return (
                "旧 .impl-wt 工作副本路径不可读/写（fail-closed）；"
                "请使用当前交付库路径，不得用旧副本扩大读取边界"
            )
        isolation = _maintainer_read_isolation_error(
            path, role, project_kind, project_id
        )
        if isolation is not None:
            return isolation
        if path.is_relative_to(_global_home()):
            return None
        if path.is_relative_to(contract):
            relative = path.relative_to(contract).as_posix()
            if role == "manager":
                if relative.startswith("archive/"):
                    return (
                        "archive 默认 deny；用户 grant 后用 "
                        "mf archive show/export --grant"
                    )
                return None
            if role == "worker":
                if relative == "state/current.json":
                    return None
                if role_root is None:
                    return (
                        "worker 无交付根绑定；请从交付库目录运行，"
                        "或在 CLI 任务命令中使用 --project-dir 指定交付库"
                    )
                if not delivery:
                    return f"交付库缺少 delivery.yaml，无法确定任务作用域: {role_root}"
                if _reporting_handoff_match(relative, reporting) is not None:
                    return None
                if (
                    _bundle_match(relative, tasks) is not None
                    or _review_target_match(relative, tasks) is not None
                    or _review_scope_match(
                        relative,
                        tasks,
                        contract,
                        session_id=payload.get("session_id"),
                    )
                    is not None
                    or _verifier_bundle_match(relative, tasks) is not None
                    or _task_input_match(
                        relative,
                        tasks,
                        contract,
                        session_id=payload.get("session_id"),
                    )
                    is not None
                ):
                    return None
                review_output = _review_output_match(relative, tasks)
                if review_output is not None and Path(relative).name in {
                    "review.md",
                    "review-handoff.md",
                }:
                    return None
                return (
                    "worker Bash 只能访问任务包/自己的 bundle、评审任务的目标 "
                    "bundle、review/verify review_scope 或返工任务的评审输出"
                )
            if role == "designer":
                if relative.startswith("archive/"):
                    return (
                        "designer 不直接访问 archive/**；默认 deny，用户 grant 后 "
                        "用 mf archive show/export --grant"
                    )
                return None
            return None
        if role == "worker":
            if role_root is None:
                if workspace_root is not None and path.is_relative_to(workspace_root):
                    return "worker 无交付根绑定；请从交付库目录运行"
                return None
            if path.is_relative_to(role_root):
                relative = path.relative_to(role_root).as_posix()
                if _reporting_local_handoff(relative, reporting):
                    return None
                if not _delivery_read_allowed(
                    relative,
                    tasks,
                    base=role_root,
                    session_id=payload.get("session_id"),
                ):
                    return (
                        "worker Bash 只能读当前任务 allowed_paths/review_scope "
                        f"内的交付库文件: {relative}"
                    )
                return None
            if workspace_root is not None and path.is_relative_to(workspace_root):
                if _cross_project_read_allowed(path, tasks, workspace_root):
                    return None
                return "worker 不读/写其他交付库或工作区"
            return None
        if role == "designer":
            return None
        if role == "manager":
            if _manager_source_denied(path, workspace_root):
                return "manager 不直接读交付库源码"
            return None
        return None

    def read_budget_exempt(path: Path) -> bool:
        if tool_read or acceptance_command:
            return True
        if role_root is not None and path.is_relative_to(role_root):
            if (
                _review_scope_match(
                    path.relative_to(role_root).as_posix(),
                    tasks,
                    contract,
                    base=role_root,
                    session_id=payload.get("session_id"),
                )
                is not None
            ):
                return True
        if path.is_relative_to(contract):
            relative = path.relative_to(contract).as_posix()
            if (
                _bundle_match(relative, tasks) is not None
                or _review_target_match(relative, tasks) is not None
                or _review_scope_match(
                    relative,
                    tasks,
                    contract,
                    session_id=payload.get("session_id"),
                )
                is not None
                or _verifier_bundle_match(relative, tasks) is not None
                or _task_input_match(
                    relative,
                    tasks,
                    contract,
                    session_id=payload.get("session_id"),
                )
                is not None
                or _review_output_match(relative, tasks) is not None
            ):
                return True
        return False

    if deny_reason is None:
        for path in sorted(write_paths, key=str):
            deny_reason = write_path_error(path)
            if deny_reason is not None:
                break
    if deny_reason is None:
        for path in read_paths:
            deny_reason = read_path_error(path)
            if deny_reason is not None:
                break
            if (
                role in {"worker", "designer"}
                and path.is_file()
                and path.stat().st_size > max_bytes
                and not read_budget_exempt(path)
            ):
                deny_reason = (
                    f"{path.name} 超过 {role} 读预算 {max_bytes}B；"
                    f"{_budget_hint(role)}"
                )
                break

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


def pretool_decision(
    payload: dict[str, Any], *, anchor: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    tool = str(payload.get("tool_name") or "")
    cwd = Path(str(payload.get("cwd") or os.getcwd())).expanduser().resolve()
    # Only the host adapter can supply a verified snapshot, never the event JSON.
    if tool not in READ_TOOLS | WRITE_TOOLS | {"Bash"}:
        return None
    if anchor is None:
        anchor = roles.read_anchor(cwd, payload.get("session_id"))
    if tool == "Bash":
        return _bash_decision(payload, cwd, anchor)
    path = _hook_path(payload, cwd)
    if path is None:
        return None
    role, role_root = _event_role(cwd, anchor)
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
    reporting: list[dict[str, Any]] = []
    if role == "worker" and delivery:
        tasks = _active_tasks(contract, delivery, payload.get("session_id"))
        reporting = _reporting_tasks(contract, delivery, payload.get("session_id"))
    elif role == "designer":
        tasks = _designer_tasks(contract)
    write_tasks = tasks + [task for task in reporting if task not in tasks]
    audit_task = str(tasks[0].get("id")) if tasks else (
        str(reporting[0].get("id")) if reporting else "无"
    )
    anchor_error = _anchor_identity_error(cwd, anchor)
    role_identity = _role_project_identity(
        role, role_root, cwd, anchor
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
        exempt = read_segment or (
            role == "maintainer" and project_kind == project_id == "meta-flow"
            and anchor is not None and anchor.get("source") == "session-start"
            and workspace_root is not None and _tool_source_file(path, workspace_root)
        )
        if role == "worker":
            if path.is_relative_to(contract):
                relative = path.relative_to(contract).as_posix()
                if (
                    _reporting_handoff_match(relative, reporting) is not None
                    or _bundle_match(relative, tasks) is not None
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
                f"{_budget_hint(role)}"
            )

    if tool in WRITE_TOOLS:
        if role == "manager" and (reason := _manager_managed_write(path, contract)):
            return deny(reason)
        if _is_anchor_path(path):
            return deny(
                "会话角色锚点只能由 SessionStart 或用户终端 mf role --as 写入"
            )
        if _is_external_auth_path(path):
            return deny(
                "外部动作授权只能经 AskUserQuestion 确认后由助手用 mf maintainer authorize-external 写入"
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
                if _designer_contract_write(relative) or _leased_design_write(
                    role_root or cwd, contract, relative, payload.get("session_id")
                ):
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
                task = _bundle_match(relative, write_tasks)
                if task is None:
                    return deny(
                        "worker 只能写自己 in_progress 或 blocked 上报任务的 bundle；"
                        "提交后不可编辑；blocked 仅可写 handoff.md 上报；"
                        "review NEEDS_REWORK 后用 mf task rework <id> 开始，"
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
                for task in write_tasks:
                    if _matches(
                        relative, [str(item) for item in task.get("forbidden") or []]
                    ):
                        return deny(f"路径在任务 forbidden 内: {relative}")
                # R10/MFP-0025/MFP-0030：本地 MFP、当前任务本地副本与
                # 构建产物（gitignored 运行时目录）是受控 write 白名单，
                # 带审计；其余仍只允许 allowed_paths。
                if _delivery_write_allowed(
                    relative, write_tasks, base=root, session_id=payload.get("session_id")
                ):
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
            if _reporting_handoff_match(relative, reporting) is not None:
                return allow()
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
            if (
                _task_input_match(
                    relative,
                    tasks,
                    contract,
                    session_id=payload.get("session_id"),
                )
                is not None
            ):
                return allow()
            review_output = _review_output_match(relative, tasks)
            if review_output is not None and Path(relative).name in {
                "review.md",
                "review-handoff.md",
            }:
                return allow()
            return deny(
                "worker 只能读任务包/自己的 bundle、任务 inputs/must_read、"
                "评审目标、review/verify review_scope 或返工评审输出"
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
            if _reporting_local_handoff(relative, reporting):
                return allow()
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

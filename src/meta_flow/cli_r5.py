"""Unified R5 CLI dispatcher: ``mf r5 ...`` plus optional sibling modules.

``cli.py`` registers all legacy commands first and then calls
``cli_r5.register(subparsers)`` exactly once.  This module owns that dispatch
point: it registers the R5 task/state/view/evidence groups and centrally wires
the parallel ``cli_upgrade_r5`` and ``cli_release_r5`` modules through their
``register(subparsers)`` entry (top-level argparse subparsers).

Optional modules are checked explicitly: absence is recorded as an explicit
gap (never swallowed as a generic error, never replaced by legacy services),
while an existing module whose import/register fails propagates the failure.
"""

from __future__ import annotations

import argparse
import functools
import importlib
import json
import sys
from collections.abc import Callable
from typing import Any

from .artifact_store import ArtifactError
from .authority import AuthorityError
from .goal_view import ViewError
from .roles import RoleError
from .runtime_r5 import R5RuntimeError, to_jsonable
from .state_store import StateStoreError
from .task_flow import TaskFlowError

OPTIONAL_MODULES: tuple[str, ...] = (
    "meta_flow.cli_upgrade_r5",
    "meta_flow.cli_release_r5",
)
LEGACY_COMMANDS: tuple[str, ...] = (
    "bootstrap",
    "install",
    "uninstall",
    "workspace",
    "task",
    "state",
    "release",
    "verify",
    "hook",
    "role",
    "status",
    "doctor",
    "upgrade",
    "maintainer",
    "req",
    "roadmap",
    "phase",
    "bug",
    "knowledge",
    "context",
    "archive",
    "log",
    "improve",
    "work",
    "design",
    "skill",
    "docs",
    "dev",
)
DOMAIN_ERRORS = (
    R5RuntimeError,
    TaskFlowError,
    AuthorityError,
    StateStoreError,
    ArtifactError,
    ViewError,
    RoleError,
)

_EXIT_CODES = {
    "DENIED": 3,
    "PROJECT_MISMATCH": 3,
    "PROJECT_KIND_MISMATCH": 3,
    "CROSS_PROJECT": 3,
    "AUTH_MISSING": 3,
    "ROLE_MISMATCH": 3,
    "ROLE_REQUIRED": 3,
    "ANCHOR_INVALID": 3,
    "ANCHOR_ROLE_MISMATCH": 3,
    "INPUT_GAP": 2,
    "INVALID_ARGUMENT": 2,
    "INVALID_REQUEST": 2,
    "INVALID_CURSOR": 2,
    "INVALID_REF": 2,
    "CONFIG_INVALID": 2,
    "CONFLICT": 4,
    "CONFLICT_OWNER_DECISION": 4,
    "STALE": 4,
    "STALE_BODY": 4,
    "STALE_GENERATION": 4,
    "STALE_EXPORT": 4,
    "STALE_SEQ": 4,
    "EXPIRED": 4,
    "UNCERTAIN": 4,
    "BUSY": 4,
    "BLOCKED": 4,
    "TASK_CLOSED": 4,
    "IDEMPOTENCY_CONFLICT": 4,
    "REFRESH_REQUIRED": 4,
    "SEALED": 4,
    "READ_ONLY": 4,
    "UNKNOWN": 1,
    "PARTIAL": 1,
    "MISSING": 1,
    "NOT_FOUND": 1,
    "UNAVAILABLE": 1,
    "TIMEOUT": 1,
}

_REGISTRATION: dict[str, Any] = {
    "optional": {"modules": [], "registered": [], "missing": [], "allRegistered": True},
    "topCommands": [],
}


def add_common_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--project-dir",
        default=".",
        help="项目/工作区目录（按该目录解析项目身份与可信会话锚点）",
    )
    parser.add_argument(
        "--store-root",
        default=None,
        help="用户私有 R5 根目录（默认 ~/.meta-flow；测试隔离时显式指定）",
    )
    parser.add_argument(
        "--owner",
        default=None,
        help="可信会话内的执行者标识；跨进程续办同一租约时须使用相同值",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="输出机器可读 JSON（R5 命令始终输出稳定 JSON）",
    )


def _exit_code(code: Any) -> int:
    if isinstance(code, int):
        if code in (1, 2, 3):
            return code
        return 3 if code == 3 else 1
    text = str(code or "").upper()
    return _EXIT_CODES.get(text, 1)


def error_payload(exc: Exception) -> dict[str, Any]:
    if hasattr(exc, "to_dict"):
        raw = exc.to_dict()
        data = dict(raw) if isinstance(raw, dict) else {"message": str(exc)}
    else:
        data = {"message": str(exc)}
    if isinstance(exc, RoleError):
        data.setdefault("code", "DENIED")
        data.setdefault("rule", "role_error")
    elif "code" not in data or not isinstance(data.get("code"), str):
        numeric = data.get("code")
        if numeric == 3:
            data["code"] = "DENIED"
        elif numeric == 2:
            data["code"] = "INPUT_GAP"
        else:
            data["code"] = "ERROR"
            if numeric is not None:
                data["numericCode"] = numeric
    data.setdefault("message", str(exc) or data["code"])
    return {"ok": False, "error": data}


def command(func: Callable[[argparse.Namespace], Any]) -> Callable[[argparse.Namespace], int]:
    """Run an R5 handler, emit stable JSON and map domain refusals to exits."""

    @functools.wraps(func)
    def wrapper(args: argparse.Namespace) -> int:
        try:
            payload = func(args)
        except DOMAIN_ERRORS as exc:
            failure = error_payload(exc)
            print(json.dumps(failure, ensure_ascii=False, indent=2), file=sys.stderr)
            return _exit_code(failure["error"].get("code"))
        except OSError as exc:
            failure = error_payload(
                R5RuntimeError(
                    "UNCERTAIN",
                    f"本机 I/O 失败：{exc}",
                    rule="local_io_error",
                    alternative="核实本机私有目录/文件权限后重试；不回退旧写点",
                )
            )
            print(json.dumps(failure, ensure_ascii=False, indent=2), file=sys.stderr)
            return _exit_code("UNCERTAIN")
        print(json.dumps(to_jsonable(payload), ensure_ascii=False, indent=2))
        return 0

    return wrapper


def _load_optional(name: str) -> Any | None:
    """Import an optional sibling module; missing module is explicit None."""
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name == name:
            return None
        raise


def _register_optional(subparsers: Any) -> dict[str, Any]:
    records: list[dict[str, Any]] = []
    for name in OPTIONAL_MODULES:
        module = _load_optional(name)
        if module is None:
            records.append({"module": name, "status": "missing"})
            continue
        register = getattr(module, "register", None)
        if not callable(register):
            raise RuntimeError(
                f"optional R5 module {name} 缺少可调用的 register(subparsers)"
            )
        register(subparsers)
        records.append({"module": name, "status": "registered"})
    registered = [item["module"] for item in records if item["status"] == "registered"]
    missing = [item["module"] for item in records if item["status"] == "missing"]
    return {
        "modules": records,
        "registered": registered,
        "missing": missing,
        "allRegistered": not missing,
    }


def optional_registration() -> dict[str, Any]:
    status = _REGISTRATION.get("optional") or {}
    return {
        "modules": [dict(item) for item in status.get("modules", [])],
        "registered": list(status.get("registered", [])),
        "missing": list(status.get("missing", [])),
        "allRegistered": bool(status.get("allRegistered", False)),
    }


def _cmd_status(args: argparse.Namespace) -> dict[str, Any]:
    optional = optional_registration()
    if getattr(args, "require_all", False) and not optional["allRegistered"]:
        raise R5RuntimeError(
            "INPUT_GAP",
            "必需的可选 R5 模块尚未注册：" + ", ".join(optional["missing"]),
            target="optional_modules",
            rule="optional_r5_modules_missing",
            alternative="安装包联验前交付 cli_upgrade_r5/cli_release_r5 并使两者 register(subparsers) 已注册",
            details={"optionalModules": optional},
        )
    return {
        "ok": True,
        "entry": "meta_flow.cli_r5",
        "commands": {
            "task": "meta_flow.cli_task_r5",
            "state": "meta_flow.cli_state_r5",
            "view": "meta_flow.cli_state_r5",
            "evidence": "meta_flow.cli_state_r5",
        },
        "topCommands": list(_REGISTRATION.get("topCommands", [])),
        "optionalModules": optional,
        "legacy": {
            "commandsUnchanged": True,
            "registered": [name for name in LEGACY_COMMANDS if name in (_REGISTRATION.get("legacyPresent") or [])],
            "routing": "显式 mf r5 子命令；旧项目/旧命令保持原路径；不双写、不回退",
        },
        "writePoint": {
            "stateStore": "StateStore(project_id, <private>/projects/<id>/state/task_flow.sqlite)",
            "authority": "Authority protected registry under <private>/projects/<id>/protected",
            "artifacts": "ArtifactStore under <private>/projects/<id>/artifacts (or config.yaml)",
            "taskFlow": "open_production_task_flow (real Authority + StateStore)",
            "goalView": "GoalView from StateStore snapshot + TaskFlow + ArtifactStore",
        },
    }


def _subparser_choices(subparsers: Any) -> dict[str, Any]:
    choices = getattr(subparsers, "choices", None)
    if isinstance(choices, dict):
        return choices
    mapping = getattr(subparsers, "_name_parser_map", None)
    return mapping if isinstance(mapping, dict) else {}


def register(subparsers: Any) -> None:
    """Register ``mf r5`` and central optional R5 modules (top-level subparsers)."""
    existing = set(_subparser_choices(subparsers).keys())

    r5_parser = subparsers.add_parser(
        "r5",
        help="R5 真实任务/状态/视图/证据命令（新权威写点，显式子命令）",
    )
    r5_parser.set_defaults(_r5_entry=True)
    r5_sub = r5_parser.add_subparsers(dest="r5_action", required=True)

    from . import cli_lease_r5, cli_state_r5, cli_task_r5

    cli_lease_r5.register(r5_sub)

    cli_task_r5.register(r5_sub)
    cli_state_r5.register(r5_sub)

    status_parser = r5_sub.add_parser("status", help="显示 R5 注册状态与可选模块缺口")
    status_parser.add_argument("--json", action="store_true", help="输出 JSON")
    status_parser.add_argument(
        "--require-all",
        action="store_true",
        help="要求 cli_upgrade_r5 与 cli_release_r5 均已注册（联验用）",
    )
    status_parser.set_defaults(func=command(_cmd_status))

    optional = _register_optional(subparsers)

    choices = _subparser_choices(subparsers)
    if choices:
        for name in sorted(set(choices.keys()) - existing - {"r5"}):
            parser = choices.get(name)
            if parser is not None:
                parser.set_defaults(_r5_entry=True)
        current = [name for name in choices.keys() if name != "help"]
    else:
        current = []
    _REGISTRATION["optional"] = optional
    _REGISTRATION["topCommands"] = current
    _REGISTRATION["legacyPresent"] = [name for name in LEGACY_COMMANDS if name in current]


__all__ = [
    "DOMAIN_ERRORS",
    "LEGACY_COMMANDS",
    "OPTIONAL_MODULES",
    "add_common_arguments",
    "command",
    "error_payload",
    "optional_registration",
    "register",
]

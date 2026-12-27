"""Project policy overlay. A match never grants a business capability."""
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from pathlib import Path

import yaml

from . import roles
from .authorization import AGENT_GRANTS

DEFAULTS = dict(shell="allow", file="allow", agent="deny", mf="allow", external="allow")
SUBJECTS = {"manager", "maintainer", "worker", "reviewer", "designer", "*"}
AGENT_RULES = [
    dict(id=grant.subject + "-" + ("agents" if target == "*" else target),
         subject=grant.subject, operation="agent.*", object=target)
    for grant in AGENT_GRANTS for target in sorted(grant.targets)
]
LOG = ".meta-flow/operation-log.ndjson"
CONFIG = ".meta-flow/policy.yaml"


def _valid(key, pattern=r"[a-zA-Z0-9_.-]{1,96}"):
    return isinstance(key, str) and bool(re.fullmatch(pattern, key))


class Loader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep)
        if len(mapping) != len(node.value):
            raise ValueError("重复策略字段")
        return mapping


class Policy:
    def __init__(self, root, raw=None):
        self.root = root
        path = root / CONFIG
        if path.resolve() != path:
            raise ValueError("策略路径不能重定向")
        if raw is None:
            if path.exists() and not path.is_file():
                raise ValueError("策略必须是普通文件")
            raw = path.read_bytes() if path.exists() else b"{}"
        data = yaml.load(raw, Loader=Loader)
        if not isinstance(data, dict) or set(data) - {
            "defaults", "allow", "deny", "logging", "commands", "tools"
        }:
            raise ValueError("策略文件字段无效")
        self.version = hashlib.sha256(raw).hexdigest()[:16]
        self.logging = data.get("logging", False)
        if not isinstance(self.logging, bool):
            raise ValueError("logging 必须为布尔值")
        self.defaults = DEFAULTS.copy()
        values = data.get("defaults", {})
        if not isinstance(values, dict):
            raise ValueError("defaults 必须是映射")
        for op, value in values.items():
            if (not _valid(op) or op.split(".")[0] not in DEFAULTS
                    or value not in ("allow", "deny")):
                raise ValueError("未知默认策略")
            self.defaults[op] = value
        self.commands = data.get("commands", {})
        self.tools = data.get("tools", {})
        for mapping in (self.commands, self.tools):
            if not isinstance(mapping, dict) or any(
                not _valid(k) or v not in ("file.read", "file.write", "shell.execute")
                for k, v in mapping.items()
            ):
                raise ValueError("工具分类无效")
        self.rules = []
        ids = set()
        for effect in ("deny", "allow"):
            rows = data.get(effect, [])
            if not isinstance(rows, list):
                raise ValueError("名单必须为列表")
            if (effect == "allow" and not any(
                isinstance(row, dict) and str(row.get("operation")).startswith("agent.")
                for row in rows
            ) and "agent" not in values):
                rows = rows + AGENT_RULES
            for row in rows:
                if (not isinstance(row, dict)
                        or set(row) != {"id", "subject", "operation", "object"}
                        or not all(isinstance(v, str) and v.strip() for v in row.values())
                        or not _valid(row["id"]) or row["id"] in ids
                        or row["subject"] not in SUBJECTS):
                    raise ValueError("规则字段或编号无效")
                domain, _, action = row["operation"].partition(".")
                if domain not in DEFAULTS or not (action == "*" or _valid(action)):
                    raise ValueError("规则操作无效")
                obj = row["object"]
                if obj != "*" and "*" in obj.removesuffix("/**"):
                    raise ValueError("对象仅支持精确值、* 或目录后缀 /**")
                ids.add(row["id"])
                self.rules.append((effect, row))

    def decide(self, role, operation, target):
        domain = operation.split(".")[0]
        for effect, row in self.rules:
            subjects = {"*", role}
            if role == "reviewer" and effect == "deny":
                subjects.add("worker")
            if (row["subject"] not in subjects
                    or row["operation"] not in (domain + ".*", operation)):
                continue
            obj = row["object"]
            if obj != "*":
                if isinstance(target, Path):
                    base = (self.root / (obj.removesuffix("/**") or "/")).resolve()
                    if target != base and not (obj.endswith("/**") and target.is_relative_to(base)):
                        continue
                elif target != obj:
                    continue
            return effect, row["id"]
        return self.defaults.get(operation, self.defaults[domain]), "default"

    def record(self, operation, obj, result):
        if not self.logging:
            return
        try:
            path = self.root / LOG
            if path.resolve() != path or (path.exists() and not path.is_file()):
                return
            event = dict(operation=operation, object=obj, result=result)
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT
                         | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            with os.fdopen(fd, "ab") as stream:
                info = os.fstat(fd)
                if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    stream.write((json.dumps(event, ensure_ascii=False, default=str) + "\n").encode(errors="backslashreplace"))
        except (OSError, RuntimeError):
            # Optional telemetry must never change authorization.
            pass


def command(args):
    root = roles.workspace_root_for(Path.cwd())
    if not root:
        raise roles.RoleError("没有项目绑定", 3)
    try:
        if args.action == "apply":
            anchor = roles.read_anchor(Path.cwd()) or {}
            if (anchor.get("role") != "maintainer" or anchor.get("source") != "session-start"
                    or anchor.get("session_id") != roles.current_session_id()
                    or anchor.get("workspace_root") != str(root)):
                raise roles.RoleError("仅本项目已核验的 Maintainer 会话可更新策略", 3)
            raw = sys.stdin.buffer.read()
            policy = Policy(root, raw)
            path = root / CONFIG
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
                temp = Path(stream.name)
                try:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                    os.replace(temp, path)
                finally:
                    temp.unlink(missing_ok=True)
            policy.record("mf.policy.apply", CONFIG, "success")
        else:
            policy = Policy(root)
        result = dict(version=policy.version, defaults=policy.defaults, logging=policy.logging)
        if args.action == "show":
            result.update(commands=policy.commands, tools=policy.tools, rules=policy.rules)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (ValueError, OSError, RuntimeError, yaml.YAMLError) as exc:
        raise roles.RoleError("策略无效或不可读", 3) from exc


def run_cli(args, role, execute, argv=()):
    """Record the CLI exit status separately from a host permission decision."""
    command = argv[0] if argv else args.command
    if command in ("policy", "hook"):
        return execute()
    cwd = Path.cwd()
    root = roles.workspace_root_for(cwd)
    if not root or not os.path.lexists(root / CONFIG):
        return execute()
    try:
        policy = Policy(root)
    except (OSError, ValueError, RuntimeError, yaml.YAMLError) as exc:
        raise roles.RoleError("POLICY-001 策略不可读，请核对 mf policy validate", 3) from exc
    anchor = roles.read_anchor(cwd) or {}
    subject = anchor.get("role") or role or "unbound"
    if anchor.get("agent_type") == "reviewer":
        subject = "reviewer"
    if command == "agent":
        operation, target = "agent.dispatch", args.target
    else:
        parts = [command, getattr(args, "action", None),
                 getattr(args, "r5_action", None), getattr(args, "r5_task_action", None),
                 getattr(args, "r5_lease_action", None)]
        operation = "mf." + ".".join(str(p) for p in parts if p)
        target = getattr(args, "task_id", None)
    effect, rule = policy.decide(subject, operation, target)
    obj = list(argv[1:]) if argv else target
    if effect == "deny":
        policy.record(operation, obj, "deny")
        raise roles.RoleError(f"POLICY-002 {operation} 命中 {rule}", 3)
    outcome = "failure"
    try:
        result = execute()
        if result == 0:
            outcome = "success"
        return result
    finally:
        policy.record(operation, obj, outcome)

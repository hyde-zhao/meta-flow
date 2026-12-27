"""Role grants for structured host events. A grant never establishes identity."""

from dataclasses import dataclass
from pathlib import Path

import yaml

AGENT_TOOLS = ("Agent", "Task")
PRETOOL_MATCHER = "Read|Write|Edit|MultiEdit|NotebookEdit|Grep|Glob|Bash|" + "|".join(
    f"^{tool}$" for tool in AGENT_TOOLS
)


@dataclass(frozen=True)
class Grant:
    subject: str
    actions: frozenset[str]
    targets: frozenset[str]


_AGENT_ACTIONS = frozenset({"start", "dispatch"})
AGENT_GRANTS = (
    Grant("maintainer", _AGENT_ACTIONS, frozenset({"*"})),
    Grant("manager", _AGENT_ACTIONS, frozenset({"worker", "reviewer"})),
)


def agent_allowed(subject: str, action: str, target: str) -> bool:
    if not target.strip():
        return False
    return any(
        subject == grant.subject and action in grant.actions
        and ("*" in grant.targets or target in grant.targets)
        for grant in AGENT_GRANTS
    )


@dataclass(frozen=True)
class Restriction:
    subject: str
    domain: str
    action: str
    path: Path | None
    descendants: bool

    def matches(self, subject, domain, action, path):
        if (self.subject not in {"*", subject} or self.domain != domain
                or self.action not in {"*", action}):
            return False
        if self.path is None:
            return True
        if path is None:
            return False
        return path == self.path or (self.descendants and path.is_relative_to(self.path))


def restrictions(root: Path | None, *, reviewer=False) -> tuple[Restriction, ...]:
    """Local policy can narrow permissions only. Never execute configuration."""
    if root is None:
        return ()
    file = root / ".meta-flow/grants/deny.yaml"
    if not file.exists() and not file.is_symlink():
        return ()
    if file.resolve() != file:
        raise ValueError("拒绝重定向规则文件")
    rows = yaml.safe_load(file.read_text(encoding="utf-8"))
    if not isinstance(rows, list):
        raise ValueError("拒绝规则应为列表")
    rules = []
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {"subject", "domain", "action", "object"}
                or not all(isinstance(v, str) and v.strip() for v in row.values())):
            raise ValueError("规则必须指定 subject、domain、action、object")
        domain, action, obj = row["domain"], row["action"], row["object"]
        if domain not in {"shell", "file"} or row["subject"] not in {
            "*", "manager", "maintainer", "worker", "designer", "reviewer"
        }:
            raise ValueError("未知规则域或角色")
        if domain == "file" and action not in {"*", "read", "write"}:
            raise ValueError("文件规则支持 read、write、*")
        if domain == "shell" and obj != "*" and action not in {"cd", "pushd"}:
            raise ValueError("命令对象限 cd、pushd，文件对象请用 file 规则")
        tree = obj.endswith("/**")
        name = obj[:-3] or "/" if tree else obj
        if obj != "*" and "*" in name:
            raise ValueError("只支持整个对象通配或目录后缀 /**")
        path = None if obj == "*" else (root / name).resolve()
        # Reviewer sessions retain the worker directory binding and its restrictions.
        subject = "worker" if reviewer and row["subject"] == "reviewer" else row["subject"]
        rules.append(Restriction(subject, domain, action, path, tree))
    return tuple(rules)


def denial(rules, subject, domain, action, path=None):
    for index, rule in enumerate(rules, 1):
        if rule.matches(subject, domain, action, path):
            return f"DENY-{index} {subject} {domain}.{action} {path or '*'}"
    return None

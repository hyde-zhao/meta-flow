"""Start an independent host session in a verified project binding."""

import json
import os
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path

from . import codex, identity, roles
from .authorization import PRETOOL_MATCHER, agent_allowed
from .workspace import detect_role


def _check(ok, message):
    if not ok:
        raise roles.RoleError(f"AGENT-003 {message}", 3)


REVIEW_TICKET = "MF_CODEX_REVIEW_TICKET"


@contextmanager
def review_ticket(root, directory, sid, env):
    """Bind one Codex startup to the dispatching session, never to a prompt."""
    directory_path = root / roles.ANCHOR_DIR
    _check(directory_path.resolve() == directory_path, "启动锚点目录不能重定向")
    with tempfile.TemporaryDirectory(dir=directory_path, prefix="review-") as temp:
        ticket = Path(temp) / "dispatch.json"
        ticket.write_text(json.dumps([sid, str(directory), time.time() + 120]))
        env[REVIEW_TICKET] = Path(temp).name
        yield


def consume_review_ticket(root, directory, child_sid):
    name = os.environ.get(REVIEW_TICKET, "")
    if not name.startswith("review-") or Path(name).name != name:
        return False
    ticket = root / roles.ANCHOR_DIR / name / "dispatch.json"
    try:
        if ticket.resolve() != ticket or not ticket.is_file():
            return False
        parent_sid, target, expires = json.loads(ticket.read_text())
        if not time.time() < expires <= time.time() + 120:
            return False
        if not isinstance(parent_sid, str) or not parent_sid or parent_sid == child_sid:
            return False
        parent = roles.read_anchor(directory, parent_sid) or {}
        if (target != str(directory) or parent.get("session_id") != parent_sid
                or parent.get("workspace_root") != str(root)
                or parent.get("source") != "session-start"
                or parent.get("project_id") != (identity.install_identity(directory) or {}).get("project_id")
                or not agent_allowed(parent["role"], "dispatch", "reviewer")):
            return False
        ticket.unlink()
        return True
    except (OSError, ValueError, TypeError, KeyError):
        return False


def dispatch(args) -> int:
    cwd = Path.cwd().resolve()
    sid = roles.current_session_id()
    parent = roles.read_anchor(cwd, sid) or {}
    root = roles.workspace_root_for(cwd)
    project = (identity.workspace_identity(cwd) or {}).get("project_id")
    _check(root and sid and parent.get("source") == "session-start"
           and parent.get("session_id") == sid and parent.get("workspace_root") == str(root)
           and project and project != identity.PENDING and parent.get("project_id") == project,
           "缺少本项目真实启动身份")
    _check(agent_allowed(parent["role"], "dispatch", args.target), "没有目标角色派发权限")
    directory = args.directory.expanduser().resolve()
    binding = identity.install_identity(directory) or {}
    role = "worker" if args.target == "reviewer" else args.target
    _check(directory.is_dir() and directory.is_relative_to(root)
           and roles.workspace_root_for(directory) == root
           and binding.get("project_id") == project and binding.get("role") == role
           and detect_role(directory) == (role, directory), "目标不是本项目对应角色的绑定目录")
    host = getattr(args, "host", None) or roles.current_host()
    claude = host == "claude-code"
    config = directory / (".claude/settings.json" if claude else ".codex/hooks.json")
    required_hooks = codex.HOOKS
    if claude:
        profile = directory / ".claude/agents" / f"{args.target}.md"
        _check(profile.is_file() and profile.resolve() == profile, "目标缺少本地 Agent 绑定")
        required_hooks = {
            "SessionStart": {**codex.HOOKS["SessionStart"], "matcher": "startup|resume|clear|compact"},
            "PreToolUse": {"matcher": PRETOOL_MATCHER,
                           "hooks": [{"type": "command", "command": "mf hook pretool"}]},
        }
    try:
        _check(config.resolve() == config, "宿主配置不能重定向")
        hooks = json.loads(config.read_text())["hooks"]
        for event, required in required_hooks.items():
            _check(any(group.get("matcher") == required.get("matcher")
                       and all(item in group.get("hooks", ()) for item in required["hooks"])
                       for group in hooks[event]), f"目标缺少 {event} 入口或匹配范围不一致")
    except (KeyError, AttributeError, TypeError, ValueError, OSError) as exc:
        raise roles.RoleError(f"AGENT-003 无法验证目标 {host} Hook", 3) from exc
    if args.check:
        print(json.dumps(dict(directory=str(directory), target=args.target, host=host, started=False)))
        return 0
    _check(args.instruction and args.instruction.strip(), "缺少任务说明")
    prompt = f"使用非登录 shell，mf 入口为 {Path(sys.executable).parent / 'mf'}。本次职责为 {args.target}。先核对 mf role 和独立启动锚点，遵循本项目任务归属及租约。"
    if args.target == "reviewer":
        prompt += "仅执行独立复核，不得修改被审产物或自审。"
    env = os.environ.copy()
    for key in (*roles.SESSION_ENVS, "MF_ROLE", "MF_ACTOR", "MF_OWNER", REVIEW_TICKET):
        env.pop(key, None)
    started = datetime.now(UTC)
    argv = (
        ["claude", "-p", "--output-format", "json", "--agent", args.target] if claude
        else ["codex", "exec", "--json", "--sandbox", "workspace-write", "-C", str(directory), "-"]
    )
    try:
        review = not claude and args.target == "reviewer"
        with review_ticket(root, directory, sid, env) if review else nullcontext():
            result = subprocess.run(
                argv, cwd=directory, env=env, text=True,
                input=prompt + "\n" + args.instruction, stdout=subprocess.PIPE, check=False,
            )
    except OSError as exc:
        raise roles.RoleError(f"无法启动 {host}：{exc}", 3) from exc
    threads = []
    finished = False
    for line in result.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if claude:
            if event.get("type") == "result":
                threads.append(event.get("session_id"))
                finished = event.get("subtype") == "success" and not event.get("is_error")
            continue
        if event.get("type") == "thread.started":
            threads.append(event.get("thread_id"))
        if event.get("type") == "turn.completed":
            finished = True
    _check(len(threads) == 1 and isinstance(threads[0], str)
           and threads[0].strip() and threads[0] != sid, "缺少独立线程回执，请先核对在途状态")
    child = roles.read_anchor(directory, threads[0]) or {}
    _check((child.get("agent_type") == "reviewer") == (args.target == "reviewer")
           and child.get("host", host) == host,
           "子会话复核职责与派发目标不一致")
    try:
        fresh = started <= datetime.fromisoformat(child["updated_at"]) <= datetime.now(UTC)
    except (KeyError, TypeError, ValueError):
        fresh = False
    _check(child.get("source") == "session-start" and child.get("session_id") == threads[0]
           and child.get("project_id") == project and child.get("role") == role
           and child.get("root") == directory and child.get("workspace_root") == str(root)
           and fresh,
           f"线程 {threads[0]} 启动锚点不匹配，请核实后再派发")
    print(json.dumps(dict(thread=threads[0], project=project, target=args.target,
                          completed=finished and result.returncode == 0)))
    _check(result.returncode == 0 and finished, "子会话异常，请核对任务回执")
    return 0

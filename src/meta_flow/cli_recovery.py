"""Open-only recovery. Old records supply planning inputs, never new grants."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import yaml

from . import cli_r5, roles
from .authority import local_control
from .authority.first_home import _identity, _pristine, check_local_home, home_index
from .authority.models import canonical_json, digest_mapping, sha256_hex
from .authority.registry import SCHEMA_VERSION as REGISTRY_SCHEMA
from .authority.registry import ProtectedRegistry, atomic_write_text
from .runtime_r5 import (
    R5_TASK_FLOW_DB,
    R5RuntimeError,
    ensure_roles,
    resolve_binding,
    resolve_paths,
)
from .state_store import StateStore
from .state_store.util import SCHEMA_VERSION
from .task_flow.persistence import TASK_FLOW_KINDS


def register(subparsers):
    parser = subparsers.add_parser("recovery", help="盘点开放事项，独占切换后按新版重新建卡")
    actions = parser.add_subparsers(dest="action", required=True)
    for name, help_text in (
        ("inspect", "只读检查当前任务、状态及阻塞项"),
        ("plan", "只读生成仅保留待办的切换计划和独立批准请求"),
        ("apply", "Manager 按独立批准的计划封存原库并切换到空库"),
        ("verify", "验证当前库、封存状态及重新规划覆盖情况"),
    ):
        action = actions.add_parser(name, help=help_text)
        cli_r5.add_common_arguments(action)
        action.set_defaults(func=run, _r5_entry=True)
        if name == "inspect":
            action.add_argument("--legacy", action="store_true", help="单独列出原契约目录活动任务")
        if name == "plan":
            action.add_argument("--mode", choices=["open-only"], required=True)
        if name == "apply":
            action.add_argument("--plan", required=True, help="plan 输出的 planId")
        if name == "verify":
            action.add_argument(
                "--map", action="append", default=[], help="可重复，事项编号=新卡号"
            )


def _check(condition, rule, message):
    if not condition:
        raise R5RuntimeError(
            "CONFLICT", message, rule=rule, alternative="保留原件，重新盘点并核实差异"
        )


@contextmanager
def _database(path, *, write=False):
    _check(
        path.is_file()
        and path.resolve() == path
        and path.stat().st_nlink == 1
        and path.stat().st_size,
        "original_database",
        "缺少原始数据库或路径不安全",
    )
    mode = "rw" if write else "ro"
    with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db
        db.commit()


def _read_meta(db, project):
    meta = dict(db.execute("SELECT key, value FROM meta"))
    _check(meta["project_id"] == project, "project_isolation", "数据库项目不符")
    return meta


def _legacy(paths, binding):
    """Optional independent inventory for Manager. Never rewrite contract files."""
    from . import superseded
    from .task import ACTIVE_STATUSES
    from .workspace import resolve_contract

    ensure_roles(binding, ("manager",), "inspect --legacy")
    contract = resolve_contract(paths.project_dir)
    anchor = roles.read_anchor(paths.project_dir, session_id=binding.session_id)
    _check(
        contract == Path(anchor["contract_dir"]).resolve()
        and contract.is_relative_to(Path(anchor["workspace_root"]).resolve()),
        "contract_binding",
        "契约目录不属于本次绑定",
    )
    items, unresolved = [], []
    for path in sorted((contract / "roadmap").glob("*/phases/*/tasks/T*/TASK.yaml")):
        relative = str(path.relative_to(contract))
        if path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1:
            unresolved.append(relative)
            continue
        try:
            card = yaml.safe_load(path.read_bytes())
            if not isinstance(card, dict) or not card.get("id"):
                unresolved.append(relative)
                continue
            if card.get("status") in {"accepted", "cancelled", "closed", "done"}:
                continue
            relation = superseded.exclusion(contract, path, card)
            if relation and relation["state"] == "superseded":
                continue
            if relation or card.get("status") not in ACTIVE_STATUSES:
                unresolved.append(relative)
                continue
            items.append(
                dict(
                    source=card["id"],
                    title=card.get("title"),
                    requirements=(card.get("inputs") or {}).get("requirements", []),
                    acceptance=card.get("acceptance"),
                    status=card.get("status"),
                    remaining=card.get("rejection_reason"),
                    path=relative,
                )
            )
        except (ValueError, TypeError, AttributeError, OSError, yaml.YAMLError):
            unresolved.append(relative)
    return dict(
        ok=True,
        project=paths.project_id,
        items=items,
        unresolved=unresolved,
        next="人工核实待办与未决事项，去重后重新规划。旧任务和授权不自动迁入。",
    )


def _work(db, project):
    """Read raw business fields even if old cards cannot be decoded by today's TaskFlow."""
    items, cards, resumes, unsafe = [], {}, [], []
    # Stream history-bearing rows into the plan digest without retaining old payloads.
    digest = hashlib.sha256()
    for row in db.execute("SELECT project,kind,id,rev,seq,data FROM entities ORDER BY kind,id"):
        digest.update(canonical_json(dict(row)).encode())
        kind = row["kind"]
        _check(
            row["project"] == project and kind in TASK_FLOW_KINDS,
            "unclassified_entity",
            "存在其他项目或无法分类的业务数据",
        )
        if kind not in ("task_flow_task", "task_flow_resume"):
            continue
        data = json.loads(row["data"])
        _check(type(data["open"]) is bool, "open_status", "无法确认任务开闭状态")
        if kind == "task_flow_task":
            refs = data.get("requirements", [])
            _check(
                isinstance(refs, list) and all(isinstance(ref, str) for ref in refs),
                "requirements_format",
                "无法确认旧卡需求关联",
            )
        if (
            data.get("in_flight")
            or data.get("current_lease")
            or data.get("lease")
            or data.get("execution_right")
        ):
            unsafe.append(row["id"])
        if kind == "task_flow_resume":
            _check(
                data["source_project"] == project and row["id"] == data["dedupe_key"],
                "resume_project",
                "续办记录归属不符",
            )
            if data["open"]:
                resumes.append(data)
            continue
        key = data["task_id"]
        _check(
            data["project"] == project and key and row["id"] == f"{project}:{key}",
            "card_project",
            "原卡归属不符",
        )
        cards[key] = {"open": data["open"], "requirements": data.get("requirements", [])}
        if data["open"]:
            items.append(
                {
                    "source": key,
                    "title": data.get("title"),
                    "next": data.get("next_action"),
                    "requirements": data.get("requirements", []),
                    "obligations": data.get("obligations", []),
                    "reason": data.get("rejection_reason") or data.get("result_basis"),
                    "scope": data.get("scope_paths") or data.get("allowed_paths", []),
                    "reviewPending": data.get("result") == "submitted",
                    "stage": data.get("stage"),
                    "acceptance": data.get("acceptance"),
                    "verifyScope": data.get("verify_scope", []),
                    "decisionPending": bool(data.get("pending_exception")),
                    "inputs": [
                        p for stage in data.get("stages", []) for p in stage.get("read_paths", [])
                    ],
                }
            )
        for remedy in data.get("remedy_items", []):
            if remedy["status"] == "open":
                items.append({"source": key, "remedy": remedy["reason"]})

    # A resume is historical once its card exists. Never reopen a closed card.
    by_id = {item["source"]: item for item in items if "remedy" not in item}
    for data in resumes:
        key = data["work_id"]
        if key in cards and not cards[key]["open"]:
            continue
        if key not in by_id:
            by_id[key] = {"source": key}
            items.append(by_id[key])
        deps = [
            {k: dep.get(k) for k in ("ref", "conclusion", "applicability", "outcome_version")}
            for dep in data.get("inherited_dependencies", [])
        ]
        by_id[key].setdefault("notes", []).append(
            {
                "remaining": data.get("content"),
                "next": data.get("next_step"),
                "scope": data.get("scope"),
                "dependencies": deps,
            }
        )
    for number, item in enumerate(items, 1):
        item["item"] = str(number)
    return items, cards, unsafe, digest.hexdigest()


def _status(registry, conn, project):
    meta = _read_meta(conn, project)
    _check(
        meta["machine_id"] == registry.machine_id and meta["schema"] == REGISTRY_SCHEMA,
        "machine_binding",
        "写点登记与当前主机或版本不符",
    )
    registry.require_fresh(conn)
    return meta


def _plan(paths, binding, registry, conn, db):
    project = paths.project_id
    meta = _read_meta(db, project)
    auth = _status(registry, conn, project)
    items, cards, unsafe, digest = _work(db, project)
    blockers = []
    if unsafe:
        blockers.append("存在在途任务、旧租约或执行权，先核对并收回")
    if auth["state"] not in ("uninitialized", "active") or (
        "first_plan" in auth and "first_receipt" not in auth
    ):
        blockers.append("已有其他写点切换计划或登记状态异常")
    if registry.active_leases(conn):
        blockers.append("仍有租约未收回")
    if conn.execute("SELECT 1 FROM external_actions WHERE state != 'confirmed' LIMIT 1").fetchone():
        blockers.append("外部操作结果未确认")
    if conn.execute("SELECT 1 FROM moves LIMIT 1").fetchone():
        blockers.append("存在 MoveHome 记录，先核对原交接")
    if any(
        os.path.lexists(local_control.ROOT / sha256_hex(project) / name)
        for name in ("cutover.json", "cutover.json.sig")
    ):
        blockers.append("已有独立原库切换令，不得并行切换")
    retry = meta["phase"] == "sealed" and "open_only_seal" in meta
    if meta["schema_version"] != SCHEMA_VERSION or (meta["phase"] != "active" and not retry):
        blockers.append("主库版本或阶段不支持直接切换")
    prior = None
    if "open_only_receipt" in meta:
        prior = _checked(registry, meta["open_only_receipt"])
        _check(prior["target"] == _identity(paths), "prior_target", "上次恢复回执不匹配")
    for table in ("permissions", "leases", "relations", "bodies", "conflicts", "cutover_log"):
        if db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
            blockers.append(f"需先核实独立业务数据或权限记录 {table}")
    seq = db.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0]
    if not seq:
        blockers.append("空库可直接按正常流程建卡")
    facts = {
        "mode": "open-only",
        "project": project,
        "home": _identity(paths),
        "generation": int(meta["generation"]),
        "seq": seq,
        "entitiesDigest": digest,
        "marker": registry.marker_file_digest(),
        "authority": auth["state"],
        "items": items,
        "closedExcluded": sum(not card["open"] for card in cards.values()),
    }
    if prior:
        facts["priorPlan"] = prior["planId"]
    plan_id = digest_mapping(facts)
    if retry:
        sealed = _checked(registry, meta["open_only_seal"])
        _check(sealed["planId"] == plan_id, "seal_plan", "封存后数据变化或计划不符")
    result = dict(
        ok=True,
        **facts,
        planId=plan_id,
        blockers=blockers,
        pendingPublication=retry,
        recommendation="已激活且可用时直接续用。仅在无法兼容时选择重新规划。"
        if seq
        else "直接新建任务，无需恢复。",
    )
    if prior:
        result["priorItemsForReconciliation"] = prior["items"]
    if not blockers and binding.role == "manager":
        anchor = roles.read_anchor(
            paths.project_dir, session_id=binding.session_id, include_record=True
        )
        result["approvalFile"] = "recovery-" + plan_id + ".json"
        result["request"] = {
            "decision": "replace-open-only",
            "planId": plan_id,
            "project": project,
            "root": str(paths.project_dir),
            "host": binding.host,
            "session": binding.session_id,
            "actor": binding.actor_id,
            "anchorSha256": anchor["_record"][2],
            "machine": binding.machine_id,
            "source": str(paths.db_path),
            "openCount": len(items),
        }
    return result


def _approve(plan):
    """The independent user signs this cutover only, never grants a general identity."""
    try:
        approval, digest = local_control.approved(
            plan["project"], "recovery-" + plan["planId"], "recovery"
        )
        if (
            canonical_json(approval["request"]) == canonical_json(plan["request"])
            and approval["isolated"] is True
            and approval["reconciled"] is True
            and approval["reviewed"] is True
            and approval["verifier"].strip()
            and approval["verifier"].strip() != plan["request"]["actor"]
            and local_control.current(approval, datetime.now(UTC), 30)
        ):
            return digest
    except (KeyError, ValueError, TypeError, AttributeError, OSError):
        pass
    raise R5RuntimeError(
        "DENIED",
        "本次重新规划缺少有效的独立批准或隔离核实",
        rule="open_only_approval",
        alternative="按本次 Manager 计划独立核对并签署恢复请求",
    )


def _signed(registry, value):
    return {"value": value, "signature": registry.sign(canonical_json(value).encode())}


def _checked(registry, raw):
    record = json.loads(raw)
    _check(
        registry.verify_signature(canonical_json(record["value"]).encode(), record["signature"]),
        "receipt_signature",
        "恢复回执不匹配",
    )
    return record["value"]


def _sync(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _prepare(paths, registry, db, plan, approval):
    # Stage under a new name. Until publication no normal CLI resolves this file.
    directory = paths.project_home / ("state-" + secrets.token_hex(32))
    directory.mkdir(mode=0o700)
    target = replace(paths, state_dir=directory, db_path=directory / R5_TASK_FLOW_DB)
    with StateStore(paths.project_id, target.db_path) as fresh:
        receipt = {
            "planId": plan["planId"],
            "source": plan["home"],
            "target": _identity(target),
            "items": plan["items"],
            "approval": approval,
            "request": plan["request"],
            "generation": plan["generation"] + 1,
            "entitiesDigest": plan["entitiesDigest"],
        }
        encoded = canonical_json(_signed(registry, receipt))
        with fresh.transaction():
            fresh._meta_set("generation", receipt["generation"])
            fresh._meta_set("open_only_receipt", encoded)
    with target.db_path.open("rb") as handle:
        os.fsync(handle.fileno())
    _sync(directory)
    _sync(paths.project_home)
    # One SQLite commit fences even old clients and leaves the exact retry target.
    db.execute("INSERT INTO meta(key,value) VALUES('open_only_seal',?)", (encoded,))
    db.execute("UPDATE meta SET value='sealed' WHERE key='phase'")
    return receipt


def _publish(paths, registry, receipt):
    target = Path(receipt["target"]["db"])
    new = replace(paths, state_dir=target.parent, db_path=target)
    _check(
        receipt["source"] == _identity(paths) and _identity(new) == receipt["target"],
        "recovery_pair",
        "源库或新库已被替换",
    )
    with _database(target, write=True) as db:
        meta = _read_meta(db, paths.project_id)
        _check(
            _checked(registry, meta["open_only_receipt"]) == receipt
            and meta["phase"] == "active"
            and int(meta["generation"]) == receipt["generation"]
            and not db.execute("SELECT 1 FROM events LIMIT 1").fetchone()
            and not db.execute("SELECT 1 FROM entities LIMIT 1").fetchone(),
            "empty_target",
            "新库不再为空或回执不符",
        )
        check_local_home(paths, registry, required=True)
        pin = home_index(paths.project_id)
        home = receipt["target"]
        atomic_write_text(
            pin,
            canonical_json(
                {
                    "home": home,
                    "signature": registry.sign(canonical_json(home).encode()),
                }
            ),
        )
        _sync(pin.parent)


def _apply(paths, binding, registry, plan_id):
    # Keep the registry writer lock across both commits. A failed switch leaves
    # either the old head live, the old head sealed for retry, or the new pin.
    with registry.writer_lock(), _database(paths.db_path, write=True) as db:
        with _database(registry.db_path, write=True) as conn:
            meta = _read_meta(db, paths.project_id)
            if "open_only_receipt" in meta:
                receipt = _checked(registry, meta["open_only_receipt"])
                _check(receipt["target"] == _identity(paths), "prior_target", "恢复目标不一致")
                if receipt["planId"] == plan_id:
                    _status(registry, conn, paths.project_id)
                    return dict(ok=True, replay=True, receipt=receipt)
            plan = _plan(paths, binding, registry, conn, db)
            if plan["authority"] == "uninitialized":
                _pristine(conn, registry.meta(conn))
            _check(
                not plan["blockers"] and plan["planId"] == plan_id,
                "plan_changed",
                "计划变化或存在阻塞，请重新盘点",
            )
            approval = _approve(plan)
            check_local_home(paths, registry, reserve=True)
            if plan["pendingPublication"]:
                receipt = _checked(registry, meta["open_only_seal"])
            else:
                receipt = _prepare(paths, registry, db, plan, approval)
            db.commit()
            _publish(paths, registry, receipt)
            return dict(
                ok=True,
                replay=False,
                receipt=receipt,
                next="由 Manager 重新规划并使用 mf r5 task create 建卡，不继承旧权限",
            )


def _verify(paths, registry, db, conn, mappings):
    meta = _read_meta(db, paths.project_id)
    _check("open_only_receipt" in meta, "no_receipt", "当前库没有重新规划回执")
    receipt = _checked(registry, meta["open_only_receipt"])
    _check(
        receipt["target"] == _identity(paths)
        and meta["phase"] == "active"
        and int(meta["generation"]) == receipt["generation"],
        "target_changed",
        "新库已变化",
    )
    source = Path(receipt["source"]["db"])
    with _database(source) as old:
        sealed = _read_meta(old, paths.project_id)
        original = replace(paths, state_dir=source.parent, db_path=source)
        _check(
            sealed["phase"] == "sealed"
            and _checked(registry, sealed["open_only_seal"]) == receipt
            and receipt["source"] == _identity(original)
            and _work(old, paths.project_id)[3] == receipt["entitiesDigest"],
            "seal_missing",
            "原库封存回执异常",
        )
    auth = _status(registry, conn, paths.project_id)
    _, cards, _, _ = _work(db, paths.project_id)
    items = {item["item"]: item for item in receipt["items"]}
    links = {key: [] for key in items}
    for entry in mappings:
        key, _, task = entry.partition("=")
        _check(key in items and task in cards, "missing_mapping", "清单项或新卡不存在")
        if task not in links[key]:
            links[key].append(task)
    pending = [key for key, matched in links.items() if not matched]
    missing = {}
    for key, matched in links.items():
        expected = set(items[key].get("requirements", []))
        actual = {req for task in matched for req in cards[task].get("requirements", [])}
        if expected - actual:
            missing[key] = sorted(expected - actual)
    return dict(
        ok=True,
        planId=receipt["planId"],
        items=receipt["items"],
        mappings=links,
        unmapped=pending,
        cards=sorted(cards),
        authority=auth["state"],
        sealed=True,
        missingRequirements=missing,
        covered=not pending and not missing and auth["state"] == "active",
        next="按实际需求核实映射，获派角色另行 preflight、领取并核实 writeAuthorized",
    )


@cli_r5.command
def run(args):
    paths = resolve_paths(args.project_dir, store_root=args.store_root)
    binding = resolve_binding(paths, owner=args.owner)
    allowed = ("manager",) if args.action == "apply" else ("manager", "maintainer")
    ensure_roles(binding, allowed, args.action)
    try:
        if args.action == "inspect" and args.legacy:
            return _legacy(paths, binding)
        _check(
            paths.protected_dir.resolve() == paths.protected_dir, "protected_path", "登记目录重定向"
        )
        _check(
            not paths.project_home.is_relative_to(roles.workspace_root_for(paths.project_dir)),
            "private_store",
            "恢复目录必须在工作区外",
        )
        registry = ProtectedRegistry(
            paths.project_id,
            paths.protected_dir,
            binding.machine_id,
            project_dir=paths.project_dir,
            existing_only=True,
        )
        _check(not registry.lock_path.is_symlink(), "lock_path", "写入锁路径被重定向")
        check_local_home(paths, registry, required=paths.state_dir.name != "state")
        if args.action == "apply":
            return _apply(paths, binding, registry, args.plan)
        with _database(paths.db_path) as db, _database(registry.db_path) as conn:
            if args.action == "verify":
                return _verify(paths, registry, db, conn, args.map)
            result = _plan(paths, binding, registry, conn, db)
            if args.action == "inspect":
                result.pop("request", None)
                result.pop("approvalFile", None)
            return result
    except (sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, OSError) as exc:
        raise R5RuntimeError(
            "UNCERTAIN",
            "无法确认原库、受保护登记或恢复记录",
            rule="recovery_source",
            alternative="保留现状，检查原始文件和计划回执",
        ) from exc

"""Read registered lease state and recover an isolated, expired execution."""

from dataclasses import asdict

from . import cli_r5
from .runtime_r5 import R5RuntimeError, runtime_session
from .task_flow.models import stable_digest


def register(subparsers):
    lease = subparsers.add_parser("lease", help="R5 写权登记与过期回收")
    actions = lease.add_subparsers(dest="r5_lease_action", required=True)
    for name in ("list", "show", "reclaim"):
        cmd = actions.add_parser(name)
        cli_r5.add_common_arguments(cmd)
        if name != "list":
            cmd.add_argument("task_id")
        if name == "reclaim":
            cmd.add_argument("--lease-id", required=True)
            cmd.add_argument("--expected-rev", type=int, required=True)
            cmd.add_argument("--isolation-evidence", required=True, help="核实旧线程已停止的依据")
            cmd.add_argument("--effects-evidence", required=True, help="核实交付和外部动作的依据")
        cmd.set_defaults(func=cli_r5.command(_handle))


def _handle(args):
    action = args.r5_lease_action
    required = ("maintainer",) if action == "reclaim" else ("manager", "maintainer")
    with runtime_session(args, required_roles=required) as runtime:
        authority = runtime.authority
        result = {"ok": True, "project": runtime.project_id}
        if action == "list":
            states = [authority.lease_state(t.task_id) for t in runtime.flow.tasks()]
            return {**result, "leases": [s for s in states if s["status"] != "none"]}
        task = runtime.flow.task(runtime.project_id, args.task_id)
        state = authority.lease_state(task.task_id)
        if action == "show":
            return {**result, "revision": task.rev, "leaseState": state}
        if task.rev != args.expected_rev or state.get("lease_id") != args.lease_id:
            raise R5RuntimeError("STALE", "任务或租约已变化，请重新核对", rule="expected_lease")
        if (
            state["status"] != "expired"
            or task.in_flight
            or task.pending_exception
            or not task.open
            or task.frozen
            or state["stage"] != task.stage
            or state["round"] != task.current_round
            or state["session"] == runtime.binding.session_id
        ):
            raise R5RuntimeError(
                "CONFLICT", "仅能回收当前阶段已隔离且无在途责任的过期租约", rule="reclaim_state"
            )
        evidence = dict(
            lease=state,
            revision=task.rev,
            operator=runtime.binding.actor_id,
            session=runtime.binding.session_id,
            isolation=args.isolation_evidence.strip(),
            effects=args.effects_evidence.strip(),
        )
        if not evidence["isolation"] or not evidence["effects"]:
            raise R5RuntimeError("INPUT_GAP", "需提供隔离与副作用核实依据", rule="reclaim_evidence")
        receipt = authority.reclaim_expired(
            runtime.binding,
            task.task_id,
            task.stage,
            task.current_round,
            old_execution_isolated=True,
            expected_lease_id=args.lease_id,
            verification_digest=stable_digest(evidence),
        )
        return {
            **result,
            "receipt": asdict(receipt),
            "verification": evidence,
            "leaseState": authority.lease_state(task.task_id),
        }

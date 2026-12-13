# DISPATCH-CARD <task-id>

> 后台派发卡：manager 派发独立 CLI 会话（worker/reviewer）时记录。只记录派发状态
> 与回退，不新增真实 spawn/自动回调。`submitted` 是唯一完成信号。
> worker 安装后项目级 `.claude/settings.json` 含 `worktree.bgIsolation=none`（共享
> checkout，Claude Code 2.1.335 适配）；后台会话不再强制 worktree，但仍受
> mf guard 的任务/租约与 `allowed_paths` 约束。

```yaml
task: R3-P4-T010
role: worker               # worker|reviewer
cwd: <子项目或 contract 绝对路径>
agent: worker              # claude --agent 值
owner: <owner>
session_id: <新会话 id>
worktree_isolation: none   # 共享 checkout；Claude Code 2.1.335 适配，宿主升级需复核
dispatch_mode: background  # background|foreground；同一任务恢复/续跑必须全新会话
role_anchor_before: worker # spawn 前在 cwd 执行 mf role --json 的结果
role_anchor_after: worker  # spawn 后新会话首条命令再次校验
anchor_check_command: mf role --json
failure_handling: fail-closed  # 环境/工具阻塞：blocked 证据 → 修复环境 → 全新 worker 会话
rollback: <误写回退步骤/证据路径>
spawn_state: requested     # requested|spawned|running|done|stopped|fallback
log: <session JSONL 或日志路径>
next_owner: worker         # 提交后的下一责任
fallback: manual           # manual|rerun|blocked
check_command: mf task show <task-id> --json
heartbeat: mf task heartbeat <task-id> --state working --step <步骤>
terminal_states: [submitted, blocked, accepted, rejected, cancelled]
watch_until: terminal      # terminal|stage:<id>|timeout
watch_incomplete_action: background-watcher  # keep-watching|background-watcher|manager-check|stop-and-report
watch_command: "mf task watch <task-id> --until-terminal --timeout 3600 --stale 300 --interval 30 --json"
watch_log: <后台 watcher 日志路径>
watch_pid: <后台 watcher pid>
preflight:                 # spawn 前检查，全部 ok 才派发（fail-closed）
  role_anchor: ok          # ok|fail：cwd 执行 mf role --json 为目标角色
  task_ready: ok           # ok|fail：任务包/验收/依赖/路径已就绪
  allowed_paths: ok        # ok|fail：写域无重叠、目标路径存在
  budget: ok               # ok|fail：effort/packet_budget 可满足
attempt_count: 0           # 第 3 次失败停止自动重试并升级 manager/user
attempts: []               # [{at, action, result, evidence}]；问题定位须留研究证据
effort: {vu: 0, effort_hours: 0, packet_budget: {files: 0, bytes: 0}}
excluded: []               # 明确不在本派发范围的路径/事项（如其他任务未提交改动）
stop_conditions: [submitted, blocked, accepted, rejected, cancelled, stuck]
```

## 规则

- **preflight（1.3.6）**：spawn 前检查角色锚点、任务就绪、allowed_paths 写域与预算，
  四项全部 `ok` 才派发；任一项 `fail` 按 fail-closed 停止并写证据，不得带病启动。
- **attempts（1.3.6）**：每次尝试记录 action/result/evidence；同一问题 3 次仍未解决
  必须查官方文档/规范/RFC、项目/依赖 issues/discussions/源码并留 URL/版本/结论，
  再写 BLOCKED；缺研究证据的 submit 会被拒绝。
- **effort/excluded（1.3.6）**：effort 与 packet_budget 取自任务卡；`excluded` 列明
  不在派发范围的路径/事项（如其他任务的未提交改动），不修改、不回退、不提交、
  不纳入 diff.patch。
- **stop_conditions（1.3.6）**：命中任一条件即停止并写终态；`stuck` 先写 stuck-report，
  `--stop-on-stuck` 才停止且不自动 kill。
- **终态契约（DP-R3-P4-1.3.3 §A.4）**：`terminal_states` 默认
  `[submitted, blocked, accepted, rejected, cancelled]`；`watch_until=terminal`。
  `mf task watch --until-terminal` 返回 classification=`terminal`（exit 0/2）才算完成。
- `submitted`/`accepted` 是终态；`done`/`stopped` 只是会话状态，不替代 `mf task submit`。
- **不得以短时 working 结束回合**：派发后要么保持 watcher 到终态，要么交接后台
  watcher 并记录 `watch_command/watch_log/watch_pid`；报告/交接前必须检查
  `mf task show`/`mf task list` 的任务状态。
- watch 返回 `timeout`/`status_changed`/`stale-heartbeat`（exit 3）时，按
  `watch_incomplete_action` 继续/后台/检查，不得声称完成；`stuck`（exit 4）先写
  `stuck-report.md`，默认 notify-only，`--stop-on-stuck` 才停止且不自动 kill；
  `done-without-submit`（exit 5）→ BLOCKED/fallback；无心跳/legacy（exit 6）
  按 `fallback` 处置。
- watch 以 `lease.session_id` 为权威，heartbeat 只提供新鲜度/step；heartbeat 与 lease
  不一致（rework 后尤其常见）→ `stale-heartbeat` 继续监视，不写 stuck-report、
  不误报 done-without-submit。`--legacy-exit-codes` 仅一版兼容 rework=2。
- 共享 checkout：并行任务可见彼此未提交文件；派发前用 `mf task graph` 检查写域，
  同一交付库并行任务写域必须不重叠（MFP-0011 残余风险由 manager 接受）。
- `bgIsolation=none` 只关闭宿主 worktree 隔离；后台会话仍受任务/租约、`allowed_paths`
  与 guard 的 git 边界约束，不得据此放宽写入。
- `done`/`stopped` 且未提交 → 按 BLOCKED/fallback 处理（重派、补提交或人工接管），
  不自动回调、不自动接下一任务。
- 恢复/续跑必须开全新 CLI 会话；不得用 `claude --resume`/`--fork-session` 冒充
  worker（角色锚点按 session 判定）。新会话先 `mf role --json` 再 `mf task prompt <id>`。
- 锚点校验（MFP-0121）：spawn 前在 cwd 执行 `mf role --json` 并记录
  role/project_id/delivery；spawn 后新会话首条命令再次执行 `mf role --json`。
  **锚点不是 worker 时立即停止，不得写入任何交付文件**（读也不得越过任务作用域），
  保留会话日志/证据后按下面的处置树修复。
- 派发失败 fail-closed 处置树（MFP-0121）：worktree 隔离 guard、角色锚点不是
  worker、安装/升级失败等环境/工具阻塞 → 保留 blocked 证据（任务 bundle
  `evidence/dispatch-failure-*.log`）→ handoff 结论写 BLOCKED 并标注
  `needs: bug|mfp|chg` → 修复派发环境 → 用**全新 worker 会话**重试。
  **禁止** `mf task reject` + `--resume`/`--fork-session`、禁止 manager/恢复会话
  执行实现或写入交付库。
- 误写回退：立即停止误写会话（不提交）→ `git status --short` 记录越界文件
  → 保存越界改动 patch 作为证据 → 仅回退本会话越界文件（不得夹带他人改动）
  → 重新派发全新 worker 会话；回退过程与结果写入 handoff/evidence。
- 停止卡死会话仅用 `mf task watch --stop-on-stuck`，且以 heartbeat 的 `session_id` 为准。

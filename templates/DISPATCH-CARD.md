# DISPATCH-CARD <task-id>

> 后台派发卡：manager 派发独立 CLI 会话（worker/reviewer）时记录。只记录派发状态
> 与回退，不新增真实 spawn/自动回调。`submitted` 是唯一完成信号。

```yaml
task: R3-P4-T010
role: worker               # worker|reviewer
cwd: <子项目或 contract 绝对路径>
agent: worker              # claude --agent 值
owner: <owner>
session_id: <新会话 id>
spawn_state: requested     # requested|spawned|running|done|stopped|fallback
log: <session JSONL 或日志路径>
next_owner: worker         # 提交后的下一责任
fallback: manual           # manual|rerun|blocked
check_command: mf task show <task-id> --json
heartbeat: mf task heartbeat <task-id> --state working --step <步骤>
watch: mf task watch <task-id> --timeout <秒>   # 默认 notify-only；--stop-on-stuck 可选
```

## 规则

- `submitted` 是唯一完成信号；`done`/`stopped` 只是会话状态，不替代 `mf task submit`。
- `done`/`stopped` 且未提交 → 按 BLOCKED/fallback 处理（重派、补提交或人工接管），
  不自动回调、不自动接下一任务。
- 停止卡死会话仅用 `mf task watch --stop-on-stuck`，且以 heartbeat 的 `session_id` 为准。

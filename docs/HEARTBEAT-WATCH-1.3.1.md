# 后台任务监视：mf task heartbeat / mf task watch（1.3.1）

**范围**：R3-P4-T007/T010（W1-1）；依据 SPEC-R3-PROCESS PROC-R01–R04/R13、PROC-A1–A4/A12 与 CHG-0015/0016。
**定位**：规范 + 手工命令；工具只做心跳、有界轮询与报告，不真实 spawn、不自动回调，
不解析 TUI/CPU/内存/ML。

## 1. worker：写心跳

```bash
mf task heartbeat <task-id> --state working --step "实现 watch" --last-tool Bash
```

- 只允许任务 `in_progress` 且 lease 有效的执行者调用（manager 不能给实现任务写心跳）。
- 写入任务 bundle 的 `heartbeat.json`：
  `task` / `session_id` / `state` / `step` / `last_tool` / `note` / `at`，
  另带 `owner` 与 `lease_expires_at`。
- `--state` 取值：`working`（默认）、`waiting`、`long_tool`、`blocked`、`error`、`done`。
  其中 `error` 表示执行者报告异常，`mf task watch` 归类为 `blocked`（退出码 2），
  需要人工处理/重派。
- 调用时机：`mf task start` 后、长命令前后、异常时、`mf task submit` 前。
- 缺少 `session_id`（无 `CLAUDE_CODE_SESSION_ID` 且未传 `--session-id`）时拒绝。

## 2. manager：有界监督

```bash
mf task watch <task-id> --timeout 1800 --stale 300 --interval 10
mf task watch <task-id> --timeout 600 --stale 120 --json
mf task watch <task-id> --timeout 600 --stale 120 --stop-on-stuck
```

监视数据源：

1. 任务状态与 lease（`TASK.yaml`）；刷新任务每次轮询重新读取。
2. 任务 bundle 的 `heartbeat.json`。
3. `claude agents --json`（只读，失败/缺失不阻塞，记录 `agents_error`）。
4. `~/.claude/projects/<project-slug>/<session_id>.jsonl` 尾部（最后事件时间/日志尾部）。

默认 **notify-only**：只写报告并返回退出码，不停止任何会话。
只有 `--stop-on-stuck` 才会停止 agent，且**只认 heartbeat.json 的 `session_id`**：
向与该 session 一致的 **background** agent 发送 `SIGTERM`；`--session-id` 只影响
监视数据源，不能授权停止；interactive 会话、heartbeat 缺失/不一致、无 pid 一律
不停止。停止前先落盘 `stuck-report.md`/`watch-report.json`（证据先行），停止结果
再追加到报告。

## 3. 退出码与分类

| 退出码 | 分类 | 含义 |
|---|---|---|
| 0 | `done` / `cancelled` | 任务 submitted/accepted（或取消），监视结束 |
| 2 | `blocked` / `waiting` | 任务 BLOCKED/rework、未开始或心跳 waiting/error，需要人工处理 |
| 3 | `working` / `long_tool` | 超时但心跳新鲜（仍可能在工作），继续等待 |
| 4 | `stuck` | heartbeat 超过 `--stale` 未更新（超时卡死；`--stop-on-stuck` 时同时停止） |
| 5 | `done-without-submit` | agent 已结束（或心跳 done）但任务未提交，需重新派发/补提交 |
| 6 | `legacy` | 无 heartbeat 且无法从 session/agent 判断进展（旧会话/旧工具） |

`done-without-submit`、`blocked` 在轮询中立即返回；`waiting`/`legacy`/`stuck`
在超时后返回（`stuck` 配合 `--stop-on-stuck` 时立即返回）。
任务状态 `rework` 归入 `waiting`（退出码 2），等待 worker 用 `mf task rework` 重开；
`claude agents` 的 `done/stopped` 只作会话状态，不替代 `mf task submit`。

## 4. 报告

- `watch-report.json`：每次 watch 的最终快照（任务/lease/heartbeat/session/agent/分类/
  轮询历史/退出码/报告路径）。
- `stuck-report.md`：非 2 的告警结论（stuck/waiting/blocked/done-without-submit/legacy）
  额外写人读报告，含最后心跳、任务状态与 lease、Session/JSONL、Agent 状态、日志尾部。

报告写入任务 bundle（`roadmap/<R>/phases/<P>/tasks/<T>/`），由 `mf task watch` 内部写入。

## 5. 边界

- 不检查/推断 CPU、内存、ML 指标；不做 TUI 屏幕解析。
- 工具不自动 spawn、不自动回调；是否派发独立会话由 manager/用户按后台派发卡执行（PROC-R13）。
- `mf task watch` 不修改任务状态；停止 agent 只是 `--stop-on-stuck` 的显式动作。
- worker 只写本任务 bundle；manager 用 `--project-dir` 指向 contract 或子项目均可。
- `heartbeat`/`watch` 入口校验角色锚点 project_id 与任务 contract 身份；不一致
  rc=3 且不写 heartbeat/报告（ROLE-R04 fail-closed）。

## 6. 角色速查：会话边界与后台派发卡（R3-P4-T010）

| 角色 | 会话边界 | heartbeat/监视 |
|---|---|---|
| manager | 阶段点/批次完成写交接（含未决/决策与 next_owner）→ `/clear` 或新会话；新会话开场读交接 + `mf role --json` + `mf task prompt` | `mf task watch --timeout` 默认 notify-only；`--stop-on-stuck` 可选 |
| worker | 一次会话一个任务；提交/阻塞后结束会话；`/clear` 不算独立评审会话 | start/长命令前后/异常/提交前 `mf task heartbeat` |
| reviewer | 新 session + 不同 owner；不跨任务；`/clear` 不构成独立 | 只读验证命令 |

后台派发卡字段：`task/role/cwd/agent/owner/session_id/spawn_state/log/next_owner/fallback/check_command/heartbeat/watch`（模板 `templates/DISPATCH-CARD.md`）。`submitted` 是唯一完成信号；`done`/`stopped` 未提交 → BLOCKED/fallback；不新增真实 spawn/自动回调。

相关提示词/技能：`agents/manager.md`、`agents/worker.md`、`templates/skills/handoff.md`、
`templates/skills/work-package-execution.md`。

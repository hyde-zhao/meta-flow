# 派发失败 fail-closed 与批次收口（1.3.2，MFP-0121）

> 适用版本：meta-flow 1.3.2；关联：MFP-0121、PROC-R13/A12、CHG-0015/0016、
> `docs/BACKGROUND-WORKER-1.3.2.md`（MFP-0122 共享 checkout）、
> `templates/DISPATCH-CARD.md`、`templates/skills/work-package-plan.md`、
> `templates/skills/handoff.md`。
>
> 背景：2026-12-03 ptm-team R0-P4 W2 后台 worker 被 worktree 隔离 guard 阻塞后，
> manager 用 `mf task reject` + `claude --resume --fork-session` 恢复旧会话，
> 恢复会话继承 user-tty 的 manager 锚点，无法 `mf task start`，却继续写交付库，
> 产生无租约、非 worker 锚点的改动，只能人工回退重派；批次收口也未提醒 `/clear`。

## 1. 派发模式与角色锚点

| 项 | 要求 |
|---|---|
| 派发模式 | `dispatch_mode: background`（`claude --bg ... --agent worker`）或 `foreground`（前台独立新会话）；不得在 manager 会话内执行实现 |
| spawn 前 | 在任务 cwd 执行 `mf role --json`，确认 `role=worker`、`project_id`/`delivery` 与任务一致；记录到派发卡 `role_anchor_before` |
| spawn 后 | 新会话首条命令再次执行 `mf role --json`，记录 `role_anchor_after`；确认仍是 worker |
| 锚点不是 worker | **立即停止，不得写入任何交付文件**；保留会话日志与 `mf role --json` 输出后按处置树修复 |
| 恢复/续跑 | 必须开**全新 CLI 会话**；不得用 `claude --resume`/`--fork-session` 冒充 worker |

恢复旧会话可能命中 user-tty 的 manager 锚点（MFP-0039/MFP-0072 语义），导致
`mf task start` 被拒绝但仍能绕过写入边界，因此锚点校验必须在写入前完成。

## 2. 派发失败 fail-closed 处置树

```text
派发请求
  ├─ spawn 成功且 mf role --json = worker
  │    └─ 正常执行（任务租约 + allowed_paths）
  └─ 失败/阻塞（worktree guard、锚点不是 worker、安装/升级失败、会话 done/stopped 未提交）
       ├─ 1. 保留证据
       │     ├─ evidence/dispatch-failure-<时间>.log（会话 id、错误输出、mf role --json）
       │     └─ handoff 结论 BLOCKED + needs: bug|mfp|chg
       ├─ 2. 归因：环境/工具阻塞 vs 任务本身缺陷
       ├─ 3. 修复环境（安装/升级、共享 checkout/前台派发、workspace/contract 路径）
       ├─ 4. 全新 worker 会话重试（spawn 前后各校验一次 mf role --json）
       └─ 5. 若旧会话已误写：按第 4 节回退后重新派发
```

明确禁止：

- `mf task reject` 后用 `--resume`/`--fork-session` 继续执行；
- manager/恢复会话执行实现或写入交付库；
- 角色锚点未确认时继续写入；
- 把会话 `done`/`stopped` 当作完成信号（`submitted` 才是唯一完成信号）。

## 3. 派发卡字段

`templates/DISPATCH-CARD.md` 增加：

- `dispatch_mode`：background|foreground；
- `role_anchor_before` / `role_anchor_after` / `anchor_check_command`；
- `failure_handling: fail-closed`；
- `rollback`：误写回退步骤或证据路径。

## 4. 误写回退步骤

1. 立即停止误写会话，不执行 `mf task submit`。
2. `git status --short` 记录越界文件；保存越界改动 patch 到任务 evidence 作为取证。
3. 仅回退本会话越界的改动，不夹带其他任务/他人未提交改动。
4. 在 handoff/evidence 记录回退文件、patch 路径与原因。
5. 修复派发环境后用**全新 worker 会话**重新派发（必要时 manager 先 `mf task reject`/`rework`）。

## 5. 可执行门禁

`mf doctor process` 检查当前路标（如 R3）的批次/阶段交接 `HANDOFF-*.md`
（`handoff/`、`handoffs/` 或 `roadmap/R*/**/` 下）：

- 缺「下一会话开场」→ issue，提示 `mf role --json`、读 handoff、`mf task prompt`；
- 收口缺 `/clear` 或新会话提醒 → issue；
- 其他路标或无路标标记的历史文件按 legacy 跳过，避免误报。

批次/阶段交接模板见 `templates/skills/handoff.md` 的「批次/阶段交接模板」。

## 6. 验收映射（任务 R3-P4-T042）

| 验收 | 落点 |
|---|---|
| A1 | `agents/manager.md` 派发失败处置树（提示词）+ `templates/skills/work-package-plan.md` 技能正文 + 本文件 + `INDEX.md` |
| A2 | `templates/DISPATCH-CARD.md` 派发模式/锚点字段/规则/回退 |
| A3 | `templates/skills/handoff.md` 下一会话开场模板与 `/clear` 收口提醒；`agents/manager.md` 收口回复提醒 |
| A4 | `src/meta_flow/doctor.py` + `mf doctor process` |
| A5 | `tests/test_dispatch_failure_flow.py`（guard 拒绝无写入、新会话恢复） |

模板/技能/提示词按“源文件 + 代码内嵌常量”双份机制维护：修改 `templates/**` 或
`agents/manager.md` 必须同步 `src/meta_flow/templates.py`（`AGENT_MANAGER`、
`ARTIFACT_TEMPLATES`）与 `src/meta_flow/widp_templates.py`（`SKILL_TEMPLATES`、
`ARTIFACT_OVERRIDES`），否则逐字节一致性测试失败。

# 后台 worker 与共享 checkout（1.3.2，MFP-0122）

> 适用版本：meta-flow 1.3.2；宿主行为适配基线：Claude Code 2.1.335。
> 关联：MFP-0122（后台 worker worktree 隔离阻断）、MFP-0011（并行任务快照互污染，P5）、
> DP-R3-P4-1.3.2 §3.2、`templates/DISPATCH-CARD.md`。

## 1. 安装行为

`mf workspace install` / `mf workspace add-project` / `mf install worker` / `mf upgrade`
在 worker 角色下会合并项目级 `.claude/settings.json`：

```json
{
  "worktree": {
    "bgIsolation": "none"
  }
}
```

- 仅 worker 角色写入；manager/designer/maintainer 的项目级 settings 不受影响。
- 新建 settings 时同时写入 `agent`、mf hooks 与 `worktree.bgIsolation=none`。
- 已有其他 `worktree` 子键时保留，仅补缺失的 `bgIsolation`。
- `bgIsolation` 已有任意值（含 `null`）时不覆盖，安装记录为 `action: kept` 并在结果中报告。
- `install.yaml` 的 `settings.worktree_bg_isolation` 记录 `value`、写入前值 `before` 与
  `action`（`written|kept`）。
- uninstall 仅在以下条件同时满足时移除该键：安装记录为 mf 写入（`action: written`）、
  当前值仍为 `none`、`worktree` 无其他子键；否则跳过并报告原因，不猜测恢复。
- 安装前已存在的 settings 文件不会被删除：移除 worktree 子键与 mf hook 后即使内容为空，
  也会写回 `{}`，保证卸载结果与文件实际一致（不残留 `bgIsolation`/mf hook）。

### 失败语义（fail-closed）

| 场景 | 行为 |
|---|---|
| settings.json 非法 JSON | install/upgrade 失败（`InstallError`），原文件不写 |
| 顶层不是 JSON 对象 | install/upgrade 失败，原文件不写 |
| `worktree` 存在但不是对象 | install/upgrade 失败并提示手工修正，不覆盖用户配置 |
| 读取/写入 IO 或权限失败 | install/upgrade 失败；先写临时文件再原子替换，原文件不被截断 |
| dry-run | 只计算计划，不写任何文件 |
| uninstall 时 settings 非法/值被改 | 移除动作跳过并报告，不猜测恢复 |

## 2. 安全边界

`worktree.bgIsolation=none` 只关闭宿主对后台会话的 worktree 隔离要求，**不放宽**
meta-flow 的写入与发布边界：

- 无任务/无有效租约时不得写交付库；有任务时仅允许写任务 `allowed_paths`。
- `allowed_paths` 外写入仍由 `mf hook pretool` 拒绝；后台会话不例外。
- 未授权的 git push/tag 等外部动作仍由既有 guard 拒绝。
- 该配置是项目级本地忽略文件（`.claude/` 不入库），不会进入交付仓或契约仓。

## 3. 共享 checkout 与并行约束

后台 worker 在交付库共享 checkout 中执行，因此：

- 并行任务能看到彼此未提交的文件；提交快照/diff 可能包含他人改动（MFP-0011）。
- 1.3.2 的缓解是**写域不重叠**：manager 派发前用 `mf task graph` 检查冲突，同一交付库
  并行任务的 `allowed_paths` 必须不重叠；任务证据只限定在 allowed_paths diff。
- **MFP-0011 未解决前**，快照互污染属残余风险，由 manager 接受并在派发卡/发布说明记录；
  不建议同一交付库多 worker 并行写同一批文件。
- `submitted` 是唯一完成信号；会话 `done`/`stopped` 未提交按 BLOCKED/fallback 处理。

## 4. 恢复与续跑

- 恢复/续跑必须开**全新 CLI 会话**，开场先 `mf role --json`（确认 project_id/delivery）
  再 `mf task prompt <id>`。
- **不得**用 `claude --resume` / `--fork-session` 冒充 worker：角色锚点按 session 判定，
  恢复旧会话可能命中 user-tty 的 manager 锚点（MFP-0039/MFP-0072 语义），导致越权或
  无法 start worker 任务。
- 失败/超时按派发卡 `fallback: manual|rerun|blocked` 处理，不自动回调、不自动接下一任务。

## 5. 宿主升级与回滚

- 该键名/语义来自 Claude Code 2.1.335 的后台会话行为；宿主升级后需复核
  `worktree.bgIsolation` 是否仍生效，失效时重新评估（EnterWorktree 方案留 1.3.3+）。
- 回滚：删除 `.claude/settings.json` 中的 `worktree.bgIsolation`，或运行
  `mf uninstall`（按上述条件移除），无需改动交付库源码。

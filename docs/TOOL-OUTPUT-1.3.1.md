# 工具输出压缩与角色命令速查（1.3.1）

**范围**：R3-P4-T015（W2-2 WP-P3）；依据 SPEC-R3-PROCESS PROC-R09/A8。
**原则**：会话只回传退出码、关键行与证据路径；全量输出落 evidence；常用 mf 命令走速查，
不反复 `--help` 探测。压缩的是对话输出，不是验收质量。

## 1. 输出压缩规则（A1）

| 场景 | 默认做法 | 落盘/索引进 evidence |
|---|---|---|
| pytest | `pytest -q`；只回传摘要、失败断言与尾部（如 `... 2>&1 \| tail -20`） | 全量日志写 `evidence/<场景>.log`，记录命令/退出码/关键行 |
| git status / diff | `git status --short`、`git diff --stat`、`git diff --name-only` 先看范围；需要细节再按路径查看 | 变更范围、关键 hunk 与 sha256 写 evidence 索引 |
| grep / rg | 必须限定路径（文件或目录）并带 `-n`；不递归扫描工作区根或全盘 | 命中文件/行号写 dev-record，不复制大段上下文 |
| Bash 通用 | 只回传退出码、关键行与证据路径；长输出先落盘再取摘要 | 原始输出写 evidence 文件，交接只写摘要与指针 |
| 大文件读取 | 先索引后分段（`mf context expand --start/--end`），>64KB 禁止整文件 `Read`/`cat` | READ-LOG 与 evidence 索引 |

- 禁止把全量 pytest/ruff/git diff/grep 结果复制进对话、dev-record、handoff 或 review.md。
- 失败时保留失败断言与最小复现；修复后重跑并更新同一证据文件。
- 证据完整性不因压缩降低：每个 acceptance 仍要有命令、期望、实际、退出码与 payload 指针。

## 2. 角色速查：常用 mf 命令（A2）

角色提示词（`agents/*.md`）的“工具输出与命令速查”小节与本节保持一致；新命令先 `mf <cmd> --help`
一次，再把高频项补进对应角色提示词与本节。

| 角色 | 高频命令 |
|---|---|
| manager | `mf role --json`、`mf req`、`mf roadmap`、`mf phase`、`mf task show/create/start/submit/accept/reject/prompt/watch`、`mf work create/task/decision/accept`、`mf context show/expand`、`mf release freeze`、`mf improve new/submit/list`、`mf doctor` |
| designer | `mf role --json`、`mf task show/start/submit`、`mf task prompt`、`mf work show`、`mf context show/expand`、`mf improve new`、`mf skill list --role designer` |
| worker | `mf role --json`、`mf task show <id> --packet`、`mf task start/submit/rework`、`mf task prompt`、`mf task heartbeat`、`mf context show/expand`、`mf improve new --local`、`mf skill list --role worker` |
| maintainer | `mf role --json`、`mf dev status/clone/update/install`、`mf dev improve import/update/archive`、`mf improve list/show/sync`、`mf install claude/worker`、`mf doctor --global`、`mf workspace status`、`mf maintainer authorize-external`、`mf release` |
| reviewer | `mf role --json`、`mf task show <id> --review-packet`、`mf task start/submit`、`mf task prompt`、`mf context expand`、`pytest -q`、`ruff check` |

- 任务命令带 `--project-dir` 仅在无交付根绑定时使用；已有绑定不重复传。
- 长命令前后、异常时写 `mf task heartbeat`；监视用 `mf task watch --timeout`（默认 notify-only）。

## 3. Bash tool_result 字符基线与 W4 对比方法（A4）

目标：W4 验证 1.3.1 相比 1.3.0 baseline，Bash `tool_result` 字符数合计下降 **≥30%**。
本任务只记录方法，不声称已达标。

### 3.1 数据源与口径

- 数据源：Claude Code 会话日志
  `~/.claude/projects/<project-slug>/<session_id>.jsonl`（只读统计）。
- 统计对象：`tool_use.name == "Bash"` 对应的 `tool_result` 内容字符数（`len(content)`），
  按任务会话汇总 `total_chars`、`bash_calls`、单次 `p50/p95`。
- 分类：`pytest`、`git`、`grep/rg`、其他；分类可再汇总为合计。
- 采样：同类任务（实现/自验/验证）、同等验收深度（定向 + 全量 pytest + ruff）；
  排除失败重试、环境安装/克隆输出、人工调试会话。

### 3.2 baseline 与 after

- baseline：1.3.0 发布版本（tag `v1.3.0` / 对应 commit）下，W1–W2 同类任务会话；
  采样会话 ID、任务类型与命令类别，原始汇总 JSON 存 W4 evidence。
- after：1.3.1 启用本规范后的同类任务会话，使用同一脚本/字段口径（同一统计代码、
  同一 JSONL 字段、同一分类规则）。
- 汇总表字段：`session_id / task / phase / bash_calls / total_chars / p50 / p95 / category`。

### 3.3 对比与门禁

- 降幅：`1 - after_total / baseline_total`；同时报告 pytest/git/grep/其他分类降幅。
- W4 验收：合计降幅 ≥30%，且证据完整性检查不降低（每 acceptance 仍有命令/退出码/关键行/路径）。
- 若合计未达标：说明原因（任务构成差异、失败重试、必要长输出），不得删除必要证据或
  降低验收项来凑指标；由 manager 决定补测或调整目标。

### 3.4 示例统计口径

```bash
# 示意：按 JSONL 实际字段调整；只读、不解析正文
jq -r 'select(.type=="assistant" and .message.content[]?.type=="tool_use"
  and .message.content[]?.name=="Bash") | ...' \
  ~/.claude/projects/<project-slug>/<session_id>.jsonl
```

具体脚本与采样清单在 W4 验证任务 evidence 中固化；本文件只定义方法，避免口径漂移。

## 4. 相关文件

- 角色提示词：`agents/manager.md`、`agents/designer.md`、`agents/worker.md`、
  `agents/maintainer.md`、`agents/reviewer.md`（“工具输出与命令速查”）。
- 技能：`templates/skills/work-package-execution.md`、`self-verification.md`、
  `verification.md`、`handoff.md`、`INDEX.md`。
- 读取策略：`docs/READ-POLICY-1.3.1.md`；后台心跳/监视：`docs/HEARTBEAT-WATCH-1.3.1.md`。
- 一致性测试：`tests/test_tool_output_compression.py`。

<!-- template_version: 1.3.6 -->
# BUG 标准（全局）

适用于所有项目的缺陷登记、分诊、修复、独立验证与关闭。BUG 记录由 `mf bug`
统一管理，禁止直接手改状态字段。

## 1. 两层 flow

| flow | 适用 | 验证/关闭 |
|---|---|---|
| external | 跨项目/接口/外部可见/安全/需求级缺陷 | 修复后由非修复者复验 → pending_user_close → 用户显式确认后关闭 |
| verification | 同子项目验证期发现的缺陷 | 修复后由同子项目非修复者 viewer 复验 → verified → close |

verification 命中跨项目、接口、外部可见、安全或需求级影响时，用
`mf bug escalate` 转为 external，不按同子项目内部缺陷私自关闭。

## 2. 登记（open）

```bash
mf bug add --title "<一句话结论>" --severity blocker|critical|major|minor|trivial \
  [--flow external|verification] [--task <任务>] [--environment <环境>] \
  --steps "<复现步骤>" --expected "<期望>" --actual "<实际>" --evidence <路径或命令>
```

登记必须可复核：复现步骤、期望/实际、证据路径或命令缺一不可。登记后状态
`open`，等待 triage。

## 3. Triage 三态

```bash
mf bug triage <BUG> --decision fix|defer|reject --target <版本/路标> --reason "<原因>"
```

| decision | 含义 | 后续动作 |
|---|---|---|
| fix | 进入修复 | 排入 target 版本/路标，创建修复任务；`mf bug fix <BUG> --task <任务>` 记录修复者与任务 |
| defer | 延后处理 | 记录 target 与原因，进入待办清单；重新评估时再次 triage，不得静默遗忘 |
| reject | 不修复 | 记录原因与影响面；保留记录与审计，不得删除证据 |

triage 后状态为 `triaged`。fix 的修复者不得自验；验证由未参与修复的独立
viewer 执行。

## 4. 状态机

```text
open → triaged(fix) → fixing → fixed → verified / pending_user_close → closed
open → triaged(defer|reject)   （终态；重启需新开记录或重新 triage 并说明原因）
```

- verification：`mf bug verify` 由非修复者 viewer 复验，结果为 verified。
- external：修复复验后进入 pending_user_close，`mf bug close --verification ...`
  必须带用户确认（`--confirmed-by`），无用户确认不得关闭。
- 直接改状态、绕过 CLI 的痕迹由 `mf bug audit` 检查；发现即回退并记录。

## 5. 证据与审计

- 修复与验证都要写任务 bundle evidence：命令、期望、实际输出/退出码、日志路径。
- 证据只用摘要与可复核 digest；原始日志按证据治理阈值留索引，不大量入库。
- BUG 的关闭依据、风险与残余必须写进交接或验证记录，不留对话。

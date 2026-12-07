# 记录/排期/实施三态（1.3.2，MFP-0127）

> 适用：manager 记录问题、安排修复、worker 修复 BUG。设计见 `specs/DP-R3-P4-1.3.2.md` §3.3。
> 目标：用户要求“只记录、不要开任务”时，记录不会自动推进为实施；记录 ≠ 排期 ≠ 实施。

## 1. triage 字段（向后兼容）

BUG 新增可选字段（不新增 BUG status）：

```yaml
triage: pending        # pending|scheduled|deferred|rejected|implementing
triage_target: null    # 目标版本/路标（fix/defer 必填）
triage_decided_by: null
triage_decided_at: null
```

- `mf bug add`（external）写入 `triage: pending`；verification flow 不受 triage 约束。
- 缺字段的旧 BUG 按 `status` + `fix_task` 推导：`rejected/wontfix → rejected`、
  `deferred → deferred`、有 `fix_task` → `scheduled`（`in_fix/fixed` 为 `implementing`）、
  否则 `pending`。推导只读，不批量写回历史 BUG。
- `rejected` 复用现有 BUG status（历史 `wontfix` 按 rejected 推导），不新增 status。

## 2. 命令映射

| 命令 | triage | BUG status | fix_task |
|---|---|---|---|
| `mf bug add` | pending | open | null |
| `mf bug triage <id> --decision fix --target <v/R> --reason` | scheduled | triaged（deferred 恢复 open） | 不变（需为空） |
| `mf bug triage <id> --decision defer --target <v/R> --reason` | deferred | deferred | 需为空 |
| `mf bug triage <id> --decision reject --reason` | rejected | rejected | 必须为空 |
| `mf bug fix <id> --task <T>`（external） | implementing | in_fix/fixed | T |
| `mf bug fix <id> --task <T>`（verification） | 不变 | in_fix/fixed | T |
| `mf task accept`（含 fixes） | 保持 implementing | fixed | T |

排期后仍可用 `mf bug triage --decision fix` 更新目标版本（pending/scheduled/deferred→scheduled）。

## 3. 门禁（fail-closed）

- `mf task create --fixes <BUG>`：`pending/deferred/rejected` 拒绝（exit 非零）并提示先 triage；
  `scheduled/implementing` 允许。不带 `--fixes` 的普通任务不受影响。
- `mf bug fix --task`（external）：要求 triage ∈ {scheduled, implementing}；pending/deferred/rejected
  拒绝并提示先 triage。
- 旧 BUG（无 triage 字段）首次关联任务：自动补写 `triage` + `triage_decided_by: legacy-derived`、
  写 ledger `bug.triaged`（decision=derived）并输出 warning；保证旧数据兼容。
- 已有修复任务的 BUG 不能 defer/reject（先处理任务）；已关闭 BUG 需重新打开后再 triage。

## 4. 可见性

- `mf status`：`next_action.type=triage_bug`（“待排期：由用户/计划阶段决定是否修复及目标版本；
  不要据此创建实施任务”）、`bugs_pending_triage` 计数、活跃 BUG 标 `[pending-triage]`。
- `mf bug list --triage <state>`：按 triage 过滤；legacy 推导行标 `(derived)`。
- `mf bug show`：输出 triage 与待排期提示。
- `mf bug audit`：报告非法 triage、triage=pending 但已关联任务、legacy 缺失（derived）供复核；
  不自动迁移。

## 5. 提示词/技能

- manager 提示词新增“记录/排期/实施三态”，记录后 `next_owner=manager`（待排期）；指令歧义按 D0 确认；
  已有任务回退（ready：`mf task withdraw`；in_progress：`mf task release --force` 后处理）。
- `templates/skills/INDEX.md` manager BUG 入口为 `bug-intake`；新增 `bug-intake`（roles=[manager]，
  仅记录不建任务门禁）；`bug-fix`/`verification-bug` 仍为 worker 技能。
- `work-package-plan`：记录态 BUG 不进入实施规划；`--fixes` 建卡前必须 triage。

## 6. 迁移与回滚

- 不批量写回历史 BUG；`mf status`/`mf bug list` 对推导值标 `(derived)`，由 manager 复核后显式 triage。
- 回滚：删除 triage 字段或回退代码即恢复旧行为；任务/ledger 记录保留，不删审计。

## 7. 验证

- 单元/集成：`uv run --frozen pytest -q tests/test_record_mode.py`。
- 固定 CLI 场景：`bash evidence/record-mode-scenario.sh`（任务 bundle evidence；覆盖
  bug add → status 无 fix_bug → task create --fixes 拒绝 → bug triage → 允许）。
- LLM 自由文本歧义判断不在自动化范围，由会话验收证据补足。

---
name: bug-intake
roles: [manager]
trigger: 用户要求记录问题/仅记录不解决，或 BUG 记录后待排期（MFP-0127）
inputs: [问题现象/复现/期望/实际, 当前阶段/版本, 关联 REQ/MFP]
outputs: [BUG/MFP 记录（记录态）, 待排期结论, 回退/纠正路径]
read: [bugs/, improvements/, 当前 PLAN/ROADMAP]
write: [bugs/, improvements/]
budget: 按 manager 预算
---

# SKILL bug-intake

> 适用角色: manager
> 触发: 记录问题、仅记录不建任务、BUG 待排期（MFP-0127）
> 输出: 记录态 BUG/MFP、待排期结论与下一步

## 步骤

1. 复述问题与期望，确认是“仅记录”还是“现在实施”；指令歧义（如“审核并同步补充”）按 D0 先问用户，不默认建任务。
2. 记录：`mf bug add --title ... --steps ... --expected ... --actual ...`（external，triage=pending）；工具缺口记录 MFP。
3. 记录态只写 BUG/MFP/REQ 与必要证据；不创建 implement/review 任务，不写 next_owner=worker。
4. 输出待排期结论：`mf status` 的 next_action=triage_bug、`mf bug show` 的待排期提示；next_owner=manager。
5. 用户/计划阶段决定后：`mf bug triage <id> --decision fix --target <版本> --reason ...`（或 defer/reject）；排期后才允许 `mf task create --fixes`。
6. 已有任务回退：ready 用 `mf task withdraw --reason ...`；in_progress 用 `mf task release --force` 后处理；保留 ledger 与 BUG 记录。

## 门禁

- 仅记录不建任务：用户要求“只记录”时不得创建任何实施/评审任务（记录 ≠ 排期 ≠ 实施）。
- 未 triage 的 pending BUG 不得建修复任务：`mf task create --fixes` 对 pending/deferred/rejected fail-closed（非零退出）。
- external BUG 关联修复任务要求 triage ∈ {scheduled, implementing}；verification flow 不受 triage 约束。
- 记录后 next_owner=manager（待排期），不诱导“创建修复任务”。

## 失败/升级

- 指令歧义/需求语义 → D0 用户确认。
- 已排期需变更 → 重新 triage 并写理由；实施中变更 → 决策点。
- 下一责任: manager（待排期）或 worker（排期后修复）。

## 证据

- BUG/MFP 记录、ledger `bug.recorded`/`bug.triaged`、`mf status` 与 `mf bug show` 输出。

## 反模式

- 记录后自动建任务/写 next_owner=worker；把“补充/同步”当实施指令；未 triage 直接建修复任务；删除记录掩盖问题。

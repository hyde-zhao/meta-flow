---
name: decision-point
roles: [manager, worker, designer]
trigger: 工作被不确定项阻塞，或触发 PG/DL 用户门禁
inputs: [问题/影响/选项/建议/级别]
outputs: [决策点（DEC）/门禁记录（plan_approval、design_gates）+ 暂停/恢复]
read: [工作包, 设计/规格]
write: [工作包 bundle]
budget: 任务包
---

# SKILL decision-point

> 适用角色: manager/worker/designer
> 触发: 阻塞需要拍板或计划/设计门禁
> 输出: 决策点、PG/DL 门禁记录与恢复

## 步骤

1. `mf work decision <wp> --problem ... --impact ... --option ... --recommendation ... --level D0-D3 --decision-owner user|manager`。
2. D0/D1 升级用户；D2 manager 决定；D3 自动并审计。
3. 决策后 `mf work decision <wp> --decision-id <id> --decision ... --decided-by ...` 恢复。
4. 决策结果写回设计/规格/工作包，不在对话口头闭环。

## PG/DL 门禁（R2+）

- **PG（计划确认门）**：manager 写计划/工作包/任务前先向用户提案（任务数/owner/人工点/范围/预算/路径/风险）；用户 approve 后记录 `plan_approval: {approved_by, at, task_count, human_points}` 再落盘。
- **DL-0–DL-4（分层设计门）**：designer 按层给必要信息，用户逐层确认；记录 `design_gates`。已确认层变更从变更层起重新确认。
- **空阶段**：manager 以 D2 记录 `empty=true` 与理由（ledger）；P6 不允许空。
- **发布授权**：P3 `x.y.0` 与 P4/P5 `x.y.z` 均由用户授权，不由 worker/自动流程代替。
- 以上均为 D-gate；manager 设计验收不替代 D0/D1 用户确认。

## 安全与成本（1.3.6）

- 安全/合规/不可逆风险按 D0 升级用户；残余风险必须写明范围、接受人与日期，接受后
  在发布说明/交接披露，未接受不得继续实现或发布。
- 安全门（安全卡、负向矩阵、类封闭、delta-only）不因计划/成本压力放宽；需要减少
  投入时由用户显式接受残余，不由执行者自行降级。
- 决策点记录 effort/成本与替代方案，避免用“先做再补安全”绕过决策门。

## 门禁

- 决策点必须有问题/影响/选项/建议/级别/owner；计划未确认不得落盘。
- 不把决策藏进实现任务；D0/D1 不得自行决定。

## 失败/升级

- 决策仍不明确 → 用户门禁（D0）。
- 下一责任: 提出者（恢复执行）。

## 证据

- WORK-PACKAGE 决策任务、plan_approval/design_gates、ledger `work_package.decision_*`。

## 反模式

- 只写“需要确认”；决策后不写回文档；用 manager 验收替代用户 D0/D1 确认。

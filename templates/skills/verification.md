---
name: verification
roles: [worker, designer]
trigger: 独立验证任务/工作包最终验证（含发布/关闭门）
inputs: [验证任务包, 验收项, 负向矩阵, 实现证据]
outputs: [验证记录与结论]
read: [review_scope, 目标 bundle]
write: [验证任务 bundle 流程文件]
budget: 验证任务包
---

# SKILL verification

> 适用角色: 非实现者 worker / designer（跨项目）
> 触发: 验证
> 输出: PASS/PASS_WITH_RISK/NEEDS_REWORK/BLOCKED

## 步骤

1. 确认非实现者；读任务包/验收/负向矩阵。
2. 执行正向/负向/边界检查；pytest 默认 `-q` + 摘要/失败尾部，全量日志落 evidence；记录命令、期望、实际、退出码。
3. 安全任务复现负向矩阵全部命令；缺证据不得 PASS。
4. 发布/关闭类核对：release task 步骤表与 next_owner、版本 `x.y.z=V.R.patch`、当前分支、open REQ/BUG、merge 证据、archive/main_handoff、P6 关闭门。
5. 历史回归：R0/R1 legacy 只读解析与文件 hash 不得变化。
6. 结论四值；失败列必须整改项（ID/文件/行/要求/验收方法），用人话写原因/风险/影响/期望。
7. 写验证记录/交接；明确下一责任（worker 返工/决策点/manager）。

## 安全与成本（1.3.6）

- 安全卡任务按冻结范围、类封闭与 delta-only 复验：第 1 轮覆盖全部类别，第 2 轮起
  只复验变更类，最多 3 轮；同轮新增类别需新 BUG/MFP/CHG，不扩类重跑。
- 逐条复现负向矩阵（入口×变形×shell×环境），证据含命令/期望/实际/退出码；缺证据
  或矩阵缺类不得 PASS。PASS_WITH_RISK 写风险与接受人。
- 成本：验证命令默认定向，全量日志归档 evidence 并索引路径/退出码；不复制全量输出，
  不做常态化 token 统计。

## 门禁

- 不修改实现/验收标准；只读验证范围。
- 不评审自己参与的任务；PASS_WITH_RISK 写风险与接受人。
- 多轮/多阶段评审：本轮 `mf task start` 后重写 review.md/review-handoff.md 并写轮次与结论；沿用旧轮会被 submit 拒绝（T051 R2）。

## 失败/升级

- 同子项目验证期缺陷 → `verification-bug`（viewer 关闭）。
- 跨项目/接口/外部可见/安全/需求级 → 升级 external BUG。
- 下一责任: 实现 worker 直接返工（NEEDS_REWORK）。

## 证据

- 验证记录、命令输出、负向矩阵、hash 对比、ledger；输出只保留退出码/关键行/证据路径，全量日志归档不复制进会话。

## 反模式

- 高层条目代替命令证据；自验自关；PASS 无证据。

## 证据组织

- 按证据索引核对场景证据与 digest；碎片化 warning 不阻断合规结论，但应记录影响。
- 不复制完整实现文档；需要时按 review_scope 受控读取。

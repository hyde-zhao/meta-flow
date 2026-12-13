---
name: security-review
roles: [manager, worker]
trigger: 安全卡任务评审/验收（security.applies）与安全类设计复核
inputs: [安全卡/威胁模型, 负向不变量, 负向矩阵, 实现与验证证据, review_budget]
outputs: [评审结论 PASS|PASS_WITH_RISK|NEEDS_REWORK|BLOCKED, findings, 残余接受记录]
read: [review_scope, 目标 bundle, 安全卡, 负向矩阵]
write: [评审任务 bundle 流程文件]
budget: 任务包 review_budget
---

# SKILL security-review

> 适用角色: manager（设计/验收复核）/ 未参与实现的 worker（安全卡评审）
> 触发: `security.applies: true` 任务或安全类设计
> 输出: 四值结论 + findings + 残余接受；不代替 manager 最终验收

## 步骤

1. 确认独立性：实现者/同 session 不得评审；读任务卡 `security`（schema/compat）、
   安全卡、负向矩阵、`review_budget` 与本轮 delta 清单。
2. 核对威胁模型四要素：资产、攻击者能力、信任边界、入口；缺项或与实现不一致 →
   NEEDS_REWORK（写明缺项与期望）。
3. 核对用户画像与拒绝语义：画像只影响节奏/证据/成本，不降低安全门；拒绝必须可操作
   （对象/规则/替代路径/证据），静默放行或只回“拒绝” → NEEDS_REWORK。
4. 核对可证明 fail_closed 范围：逐条复现负向矩阵（入口×变形×shell×环境），缺类、
   缺证据或以高层条目替代 → 不得 PASS。
5. 类封闭与 delta-only：第 1 轮覆盖安全卡冻结的类别清单；第 2 轮起只复验变更类，
   `max_rounds: 3`；同轮不得新增类别/全量重跑，扩类需新 BUG/MFP/CHG。
6. 残余与接受：不可防范围写明范围、接受人、日期；PASS_WITH_RISK 记录风险与接受人，
   未接受残余不得 PASS。
7. 结论四值；findings 用 ID/severity/location/issue/expectation/status/evidence；
   NEEDS_REWORK 用人话写原因/风险/影响/期望，范围内自动回流 worker。
8. 写评审记录/交接并明确 next_owner；manager 设计复核结论只作为验收输入。

## 门禁

- 安全卡任务缺威胁模型/负向不变量/负向矩阵/fail_closed 可证明范围 → evaluate 前
  即 NEEDS_REWORK/BLOCKED，不补验收、不放宽门。
- 证据必须含命令、期望、实际、退出码与证据路径；PASS 不得引用失效 receipt。
- 不修改实现/验收标准/测试；不评审自己参与的任务。
- 类封闭与 delta-only 是执行门，不是新 acceptance；任务 acceptance 唯一。

## 失败/升级

- 同类绕过连续两轮出现 → 暂停自动返工，回到威胁模型/设计，BLOCKED 记录并升级
  manager/user。
- 范围外事项标 `needs: bug|mfp|chg` 开单，不阻塞范围内返工。
- 下一责任: 实现 worker（NEEDS_REWORK）或 manager（PASS/PASS_WITH_RISK/BLOCKED）。

## 证据

- 评审记录、负向矩阵复现命令/退出码、类封闭/轮次记录、残余接受人；全量日志归档
  evidence 并只索引路径与 digest。

## 反模式

- 读代码即 PASS；用实现者自证代替独立复现；逐轮全量重跑或扩类；以“无法完全防绕过”
  为由跳过可证明范围；未写接受人即 PASS_WITH_RISK。

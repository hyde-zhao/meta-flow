---
name: design-intake
roles: [designer]
trigger: manager 派发设计任务包（DTP/RP）
inputs: [DTP, RP, REQ/MFP, 约束, 用户交互偏好]
outputs: [设计计划, DG/DL 门记录, DP-lite/DP, 问题清单, required outputs 覆盖表]
read: ["requirements/", "architecture/", "specs/", "roadmap/R{n}/phases/"]
write: ["specs/", "architecture/", "roadmap/R{n}/phases/P2/design/", "roadmap/R{n}/phases/P4/design/"]
budget: 按任务包
---

# SKILL design-intake

> 适用角色: designer
> 触发: 接收设计任务包（DTP）与需求包（RP）
> 输出: 设计计划、分层确认记录、DP-lite/DP、required outputs 覆盖表

## 步骤

1. `mf task prompt <id>` 与 `mf task show <id> --packet`：确认 design 任务、allowed_paths、DTP/RP；
   只写 contract 设计区与任务 bundle，不写子项目源码。
2. 读 DTP/RP/REQ/MFP/约束；列出未知项、冲突与 D0/D1；输出设计计划。
3. 建立 **required outputs 覆盖表**：逐项记录 `O-id → artifact/path/schema/acceptance`；缺字段或无法产出
   → 问题清单/BLOCKED，不进入详细设计。
4. **DG-1 交互方式**：与用户确认评审方式/检查点/摘要格式/需拍板的 D0/D1/回复方式，写入设计计划/handoff；
   未确认不直接产出完整设计。
5. **DG-2 影响面**（重构/流程/架构/安全/跨项目/不可逆/多模块）：先出影响面分析（受影响 REQ/SPEC/ADR/
   模块/文档/历史/兼容/数据/状态/风险/回滚/范围/决策点/预估），用户确认后再写详细设计。
6. **DL-0–DL-4 分层确认**：问题目标→影响面选项→方案架构→规格详细→实施映射；每层给必要信息并记录
   `design_gates`；小改可合并 DL-0/1、DL-2/3，DL-4 可并入计划门。
7. 输出 DP/DP-lite：`pipeline: WIDP`、`spec_packages`（SPM）、`spec_acceptance`；front matter 使用
   `requirements/mfps/specs/subprojects`（不用 `related_reqs/related_specs`）。
8. P4/P5 设计可选且无 P2 DP 时：产出 DP-lite（`specs/` 或阶段目录），记录设计级 SP 与
   `spec_acceptance: manual`，说明工具 P2-only SP 注册缺口；不擅自写已退出的 P2 design/冻结 SPM。
9. 完成交接 `spec-authoring`/`spec-package-authoring`；D0/D1 → 用户/manager；D2 → 记录结论；明确 next_owner。

## 客户场景与验证投入

在设计计划中把用户意图对应到手册里的一个可观察结果。区分委托人、操作者和最终客户，
写明环境、数据、信任边界和失败后果。对照历史缺陷，说明各档能证明什么、漏掉什么、
准备和维护成本，以及改变哪个前提就要升级。简单变更引用原结论，只写差异。

| 场景 | 最低可用 | 推荐 | 增强 |
|---|---|---|---|
| 本地 mf | 只改汇报措辞，用固定快照手核五行和来源，成本低，无法证明能领取。动到推荐或写入即升级 | 推荐逻辑变化时，准备隔离副本和两个独立会话，比对合法领取、拒绝、争领及恢复，能发现历史误拒 | 改宿主绑定、跨项目权限或并发缺陷反复出现时，维护多宿主、多工作区组合，重放中断 |
| 外部工单服务（假设） | 封闭演示用两家模拟客户和合成数据手核提交、查询、隔离与恢复，准备少。对外试用或接触客户数据前升级 | 对外试用前，由服务与数据负责人准备隔离预演环境和分权账号，核对重试、权限、隐私及适用合规要求，安排独立复核 | 新增敏感附件、扩大客户范围、提高可用性目标或发生重大事件时，协调多团队和专用环境，复核数据流与权限，演练容量和灾难恢复 |

按 `spec-authoring` 的手册样例说明选择。请 Manager 结合实际变更确认档位、保留项、
省略理由、升级条件与试用范围。各档均保留已有强制检查、独立复核和用户授权。
目标变化、扩大授权或接受重大风险时，暂停相关动作，按原决策机制提请有权人裁决。

## 门禁

- 输入不完整不猜；D0/D1 升级用户/manager；D-gate 不得由 designer/manager 验收替代。
- required outputs 未逐项覆盖不得进入详细设计；不写源码、不改验收标准。
- 一个 SP 只能属于一个子项目；多子项目拆多 SP；未 accepted SP 不派发 IT。
- 角色切换只在用户终端 `mf role --as designer --reason ...`；AI 会话不得自升级。

## 失败/升级

- 范围冲突 → manager；需求语义 → D0 用户；接口/方案不决 → D1 用户；已确认层变更 → 从该层起重确认下游并记录 diff。
- 缺输入/目标/路径/依赖 → BLOCKED，不猜。
- 下一责任: designer（spec-authoring）或 manager（设计验收）。

## 证据

- 设计计划、问题清单、required outputs 覆盖表、design_gates、DP/SPM、ledger `design.package_created`。

## 反模式

- 一次性倾倒完整设计再确认；跳过 DG-1/DG-2；直接给实现方案；manager 代写设计正文；
  在 P2 退出后擅自改写 P2 design/冻结 SPM；把 DTP 要求输出当可选。

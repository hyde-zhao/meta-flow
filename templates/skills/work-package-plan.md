---
name: work-package-plan
roles: [manager]
trigger: 设计验收通过，PG 计划确认后进入实施（P3/P4/P5）
inputs: [DP/SPEC/SPM, REQ/MFP, 接口, accepted SP]
outputs: [每子项目工作包（SP→IT/决策/验证/release task）]
read: ["roadmap/R{n}/phases/P2/", "architecture/"]
write: ["roadmap/R{n}/phases/P3/work-packages/"]
budget: 按 manager 预算
---

# SKILL work-package-plan

> 适用角色: manager
> 触发: 规划实施工作包（WIDP/CHG-0005/CHG-0013）
> 输出: 工作包、SP→IT 派发与 release task

## 步骤

1. **PG 计划确认门**：先向用户提交计划提案（任务数、任务 ID/kind/owner/依赖/wave、人工参与点、范围/非目标、预算、allowed_paths、风险、退出条件）；用户 approve 后写计划并记录 `plan_approval`；未确认不落盘、不建 WP/任务。记录态 BUG（triage=pending/deferred/rejected）不进入实施规划；`mf task create --fixes` 前必须先 `mf bug triage`（工具 fail-closed 与技能规则一致）。
2. P3（R 级）：按 accepted SP 派发 IT，默认 1 SP = 1 IT；任务数 = SP 数 + release 任务（+ 独立设计任务）；P2 为空则 P3 必须为空。
3. P4/P5（单阶段形态）：WI →（设计可选）→ SP → IT；同一子项目/模块的小 WI 合并 1 SP；多子项目拆多 SP/IT；P5 只接 bug，不接新需求/MFP。
4. `mf work create --subproject <sub> --requirement ... --spec ... --allowed-path ... --acceptance ...`；每版本只建一个 release task。
5. 仅在“需要人工决策/必要独立验证”时 `mf work task` 拆分；连续实现用一个任务；IT 写 `spec_package`（P4/P5 轻量 IT 可 null + spec-lite）。
6. 决策用 `mf work decision`（问题/影响/选项/建议/级别/owner），阻塞工作包。
7. 默认 `mf task create` 为 `single` 且不自动建 review；需要独立评审卡时显式 `--review-mode independent`，需要阶段化时用 `--pipeline implement-review|fix-verify|design-review|release`（阶段 gate 不是新 acceptance，链视图 `mf task show <id> --stages`/`summary`/`graph`）；`--legacy-separate-review` 仅一版兼容。工作包完成做子项目最终验证，再 `mf work accept`。
8. 必要独立验证场景：安全/角色/guard/权限、跨子项目接口/E2E、用户可见/UAT、高风险不可逆、manager/designer 判定必要。
9. 派发独立 CLI 会话时写后台派发卡（`templates/DISPATCH-CARD.md`），记录 `dispatch_mode`（background|foreground）、spawn 前后 `mf role --json` 角色锚点、spawn_state/fallback；`submitted` 是唯一完成信号，done/stopped 未提交 → BLOCKED/fallback；用 `mf task watch` 默认 notify-only 有界监视。派发失败按下方处置树执行。

## 一页进展与决策

Manager 在对话或现有 REPORT 中标明版本、工作包、截至时点。对齐同一时点的材料，每行就近标来源，页脚列证据位置。不同快照分开写。

- **长期目标**　从需求或变更和 PLAN 找到目标用户与预期能力，指出设计在本轮补哪一段。
- **本轮成果**　对照计划写可观察结果。实现看交付与验证，验收看规定的复核与 Manager 结论，发布看正式记录对应的版本。任务数只表示工作量。
- **差距**　根据试用与剩余风险，分开写已知限制和待验证结果，注明影响、核实人。
- **下一步与责任人**　根据计划和资格记录写谁在什么条件下做什么。按卡片 ID 与明确替代依据分清原始就绪和可执行，无卡可派就写规划或排障动作。
- **待用户决定**　从决策记录提取问题、选项及代价、建议和不决定的影响。确认没有才写「无」，信息不足写「待验证」并指定核实人。

缺证保留已证实阶段，如「已验收，发布待验证」。同一时点、同一口径有冲突就列双方出处，标「待核对」，由 Manager 核对原记录并同步各入口。资格有争议时暂停推荐该项，不据此领取、取消或发布。涉及目标变化、扩大授权或接受重大风险时，按原决策分级暂停并升级。

## 派发失败 fail-closed 处置树（MFP-0121）

判定为环境/工具阻塞（worktree 隔离 guard、角色锚点不是 worker、安装/升级失败）时：

1. **保留证据**：任务 bundle `evidence/dispatch-failure-<时间>.log` 记录会话 id、错误输出、`mf role --json` 结果；handoff 结论写 `BLOCKED` 并标注 `needs: bug|mfp|chg`。
2. **归因**：区分环境/工具阻塞与任务本身缺陷；环境问题不得靠改任务状态掩盖。
3. **修复环境**：安装/升级、worktree/共享 checkout 配置、workspace/contract/delivery 路径；修复前不重试写入。
4. **全新 worker 会话**：`claude --bg "<prompt>" --agent worker` 或前台新会话；spawn 前后都在 cwd 执行 `mf role --json`，确认 role=worker 且 project_id/delivery 正确。
5. **禁止**：`mf task reject` 后 `claude --resume`/`--fork-session` 续跑；manager 会话执行实现；角色锚点未确认时继续写入交付库。
6. **误写回退**：立即停止误写会话（不提交）→ `git status --short` 记录越界文件 → 保存 patch 证据 → 仅回退本会话越界文件（不夹带他人改动）→ 重新派发全新 worker 会话。

锚点不是 worker 时立即停止且不得写入；恢复会话可能继承 user-tty 的 manager 锚点（MFP-0039/MFP-0072）。

## 安全与成本（1.3.6）

- 安全/角色/guard/权限类工作包必须按 `standards/SECURITY-CARD.md`（v3）写安全卡、
  负向不变量、负向矩阵与 fail_closed 可证明范围；`review_budget` 默认
  `max_rounds: 3`、`delta_only_from_round: 2`、`class_closure_required: true`。
- 规划时给出 effort/VU、证据分层（directed → compatibility → full）与派发预算；
  安全类任务预留一次独立评审，禁止用“完全防绕过”作为验收承诺。
- 残余风险/不可防范围写进计划与任务卡（范围/接受人/日期），未接受不得进入实现。
- 成本：只对需要度量的任务启用 token/耗时统计，不把统计报告作为常态交付物；
  证据按场景汇总并索引路径，不复制全量日志。

## 门禁

- 工作包必须有 DP/SPEC/SP 引用、allowed_paths、预算、验收；未 accepted SP 不得派发 IT。
- 默认不机械建 review；高风险/必要独立评审显式 `--review-mode independent` 或用 `--pipeline implement-review`；`design-review` 的 manager 评审不得与设计阶段同会话（禁止自审）。
- 记录态 BUG 不进入实施规划；修复任务 `--fixes` 只接受 triage ∈ {scheduled, implementing}，pending/deferred/rejected 先 triage。
- 设计未验收/PG 未确认不得建实现工作包；空阶段不得建任务。
- P2 冻结 SPM 后新增/变更 SP 需 CHG 重新基线。
- 派发/监视不自动回调；停止卡死会话仅用 `mf task watch --stop-on-stuck`。
- 任何交付写入前必须确认 `mf role --json` 为 worker 且持有有效任务租约；锚点不符立即停止且不得写入。

## 失败/升级

- 验证失败：reviewer 用人话写原因/风险/期望，实现 worker 直接返工。
- 范围外事项 → CHG/BUG/MFP/新卡，不阻塞范围内返工。
- 下一责任: worker（执行）或 manager（验收）。

## 证据

- WORK-PACKAGE.yaml、SPM/SP、release task 步骤表、ledger `work_package.*`。

## 反模式

- 每文件/命令一个任务包；把决策藏进实现；按任务机械开 review；未确认计划先落盘。
- 派发失败后 `mf task reject` + `--resume`/`--fork-session` 续跑；manager/恢复会话代执行实现；锚点不是 worker 仍写入交付库。

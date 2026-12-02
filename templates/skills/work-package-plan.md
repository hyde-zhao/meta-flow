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

1. **PG 计划确认门**：先向用户提交计划提案（任务数、任务 ID/kind/owner/依赖/wave、人工参与点、范围/非目标、预算、allowed_paths、风险、退出条件）；用户 approve 后写计划并记录 `plan_approval`；未确认不落盘、不建 WP/任务。
2. P3（R 级）：按 accepted SP 派发 IT，默认 1 SP = 1 IT；任务数 = SP 数 + release 任务（+ 独立设计任务）；P2 为空则 P3 必须为空。
3. P4/P5（单阶段形态）：WI →（设计可选）→ SP → IT；同一子项目/模块的小 WI 合并 1 SP；多子项目拆多 SP/IT；P5 只接 bug，不接新需求/MFP。
4. `mf work create --subproject <sub> --requirement ... --spec ... --allowed-path ... --acceptance ...`；每版本只建一个 release task。
5. 仅在“需要人工决策/必要独立验证”时 `mf work task` 拆分；连续实现用一个任务；IT 写 `spec_package`（P4/P5 轻量 IT 可 null + spec-lite）。
6. 决策用 `mf work decision`（问题/影响/选项/建议/级别/owner），阻塞工作包。
7. 默认不按任务生成 review 任务；工作包完成做子项目最终验证，再 `mf work accept`。
8. 必要独立验证场景：安全/角色/guard/权限、跨子项目接口/E2E、用户可见/UAT、高风险不可逆、manager/designer 判定必要。
9. 派发独立 CLI 会话时写后台派发卡（`templates/DISPATCH-CARD.md`），记录 spawn_state/fallback；`submitted` 是唯一完成信号，done/stopped 未提交 → BLOCKED/fallback；用 `mf task watch` 默认 notify-only 有界监视。

## 门禁

- 工作包必须有 DP/SPEC/SP 引用、allowed_paths、预算、验收；未 accepted SP 不得派发 IT。
- 设计未验收/PG 未确认不得建实现工作包；空阶段不得建任务。
- P2 冻结 SPM 后新增/变更 SP 需 CHG 重新基线。
- 派发/监视不自动回调；停止卡死会话仅用 `mf task watch --stop-on-stuck`。

## 失败/升级

- 验证失败：reviewer 用人话写原因/风险/期望，实现 worker 直接返工。
- 范围外事项 → CHG/BUG/MFP/新卡，不阻塞范围内返工。
- 下一责任: worker（执行）或 manager（验收）。

## 证据

- WORK-PACKAGE.yaml、SPM/SP、release task 步骤表、ledger `work_package.*`。

## 反模式

- 每文件/命令一个任务包；把决策藏进实现；按任务机械开 review；未确认计划先落盘。

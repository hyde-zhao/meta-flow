---
name: work-package-execution
roles: [worker]
trigger: 接收 IT/工作包任务（P3/P4/P5）
inputs: [WORK-PACKAGE.yaml, SPEC/SP, allowed_paths, 任务包]
outputs: [实现/证据/dev-record/handoff]
read: [工作包, SPEC/SP, 子项目源码]
write: [allowed_paths, 任务 bundle 流程文件]
budget: 任务包 budget
---

# SKILL work-package-execution

> 适用角色: worker
> 触发: 执行 IT/工作包任务
> 输出: 可独立验证增量 + 证据

## 步骤

1. `mf work show <wp>` 读上下文/任务/验收；`mf task prompt <id>` 确认责任（有任务卡时）。
2. `mf work start <wp>` / `mf task start <id>` 取得范围；任务卡有 `pipeline` 时先 `mf task show <id> --stages` 看阶段表、`--packet --stage <Sx>` 读阶段包，按当前阶段 `mf task start/submit`（阶段 lease/allowed_paths 独立）；只写 allowed_paths；确认任务显示的 roadmap/version/branch；start 后 `mf task heartbeat <id> --state working --step "开始 <步骤>"`。
3. 按 IT 引用实施：P3/P4/P5 的 IT 核对 `spec_package`（accepted SP）；P4/P5 轻量 IT 使用任务内 spec-lite（范围/接口/验收/依赖）；release task 只做发布，不夹带功能源码。
4. 按验收实现；先写负例/边界，再做最小实现切片。
5. 自验 L1（targeted → compatibility → full）；pytest 默认 `-q` + 摘要/尾部，全量日志写 evidence，只回传退出码/关键行/证据路径；需要独立验证时说明场景。
6. 长命令前后、异常时写 heartbeat（`long_tool`/`error`/`working`）；`mf task submit` 前写 heartbeat；提交后结束本会话，新会话从任务包 + handoff 恢复。
7. 写 dev-record/handoff/evidence；`mf task submit`。

## 安全与成本（1.3.6）

- 安全类任务先核对威胁模型、负向不变量与负向矩阵，先写负例/边界再实现；L1 证据含
  正/负例表与攻击面矩阵（命令、期望、实际、退出码），不得用高层条目替代。
- 拒绝提示可操作（对象/规则/替代路径/证据）；无法证明安全或缺少输入 → BLOCKED，
  不静默放行、不构造 shell 绕过 guard/读预算/租约。
- 成本：按任务 effort/packet_budget 控制读取与证据体积；定向测试优先，全量日志写
  evidence 并只回传摘要/退出码/路径；不做常态化 token 统计。

## 门禁

- 缺目标/输入/交付物/验收/路径/依赖 → BLOCKED，不猜。
- 空阶段不得建任务；未 accepted SP 不得实施；不跨子项目/其他 R；不自验收；不声称 L2/L3 通过。
- 发布/关闭证据由 release task/P6 负责，IT 不代替发布门。
- 一个会话只执行一个任务；提交/阻塞后结束会话；`/clear` 不构成独立评审会话。
- pipeline 的 review/verify 阶段只读，必须与实现/设计阶段不同 session/owner；评审提交必须在本轮 start 后更新 review.md/review-handoff.md（多轮/多阶段模板）。

## 失败/升级

- D0/D1 写 BLOCKED/决策点；D2 记关键决策；D3 留提交说明。
- 下一责任: verifier/manager。

## 证据

- dev-record、handoff、evidence（含未跟踪新增测试文件）、L1 命令矩阵。

## 反模式

- 扩范围；改验收标准；用 shell 绕过 guard/读预算；把 release task 当实现任务；同一会话连续接多个任务；不写 heartbeat。

## 证据组织

- 每个 acceptance 或场景一个汇总，payload 归档到 evidence 目录并索引路径与 sha256。
- dev-record 与 handoff 只写摘要与指针，不复制完整日志或 diff；评审包按索引读取。
- 会话与交接只写退出码/关键行/证据路径，全量 pytest/git/grep 输出留 evidence 文件。

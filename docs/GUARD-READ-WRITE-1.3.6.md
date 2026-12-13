# GUARD-READ-WRITE 1.3.6 — 与最小门卫契约的对齐说明

**状态**：源码文档（R3-P4-T099），随 1.3.6 候选交付；不新增 shell 门卫或语义承诺。
**基线**：`docs/GUARD-READ-WRITE-1.3.5.md`（CHG-0034 最小读/写分类、R17、独立性）；
本文件只说明 1.3.6 的提示词/skills/模板/标准如何与其对齐。

## 1. 不变部分

- 门卫范围不变：只防 meta-flow 自家子 agent 误操作/角色混淆/越界写，不防第三方攻击/
  OS 隔离/同用户任意代码；未知或无法证明安全的形态一律 fail-closed。
- 读写分类、`mf context expand`/`review_scope`/`verify_scope`、`mf task check` 受控执行、
  session/owner 独立性与 R17 `cd`/裸路径语义均沿用 1.3.5，不在本版本扩展。
- 1.3.5 已知残余（R16 `+` 前缀选项）保持披露，不因 1.3.6 文档而改变；
  BUG-0035/MFP-0052 已由 T102 修复（launcher chdir 更新读 base、外部动作
  deny-with-hint），不再列为 1.3.6 残余。

## 2. 1.3.6 对齐点

| 层 | 对齐内容 |
|---|---|
| agents | manager/designer must、worker/reviewer 精简 must、maintainer should 的安全摘要；写明不攻击 CLI、拒绝可操作、BLOCKED/残余接受 |
| skills | 新增 `security-review`；work-package-plan/execution/verification/self-verification/decision-point/INDEX 同步安全与成本条款；类封闭、delta-only、`max_rounds: 3` |
| 模板 | DISPATCH-CARD 增 preflight/attempts/effort/excluded/stop；TASK.yaml 增 test_impact/inputs.evidence/must_read 预算；VERIFICATION-RECORD 增 receipt/证据分层/定向清单 |
| standards | `SECURITY.md`、`AGENT-SKILL-CONTRACT.md` 新增；`SECURITY-CARD.md` 升级 v3；`NEGATIVE-MATRIX.md` 扩充入口类别 |
| 分发 | contract templates 权威 → source templates → templates.py/widp_templates.py → 全局安装层，保持同源、无漂移 |

## 2.1 C2 补充（R3-P4-T103，0142/0133）

- **任务 inputs/must_read 受控读取**：worker 的 `Read`/Bash 只读放行当前活动任务
  `inputs` 中解析出的 contract 相对路径（此前仅 review/verify 继承 inputs）；
  未列入的路径、其他任务/其他版本仍拒绝。
- **standalone verify evidence 基座**：`kind=verify` 任务 `evidence_base: bundle`；
  guard 对 verify 任务的交付库 `evidence/` 写入**无条件拒绝**，不依赖 `allowed_paths`
  形态（绝对路径/通配同样拒绝）；bundle `evidence/` 仍由 process paths 授权。
  `allowed_paths`/`deliverables`/`acceptance.target` 中 evidence 路径不得用 `..`
  逃逸 bundle（create/validate/start fail-closed）。
- **fix 任务前置 verify evidence**：start/rework（含非 pipeline rework）时把
  `depends_on` 中 verify 任务 evidence 的精确路径补进
  `inputs.depends_on_verify_evidence` 与 packet `must_read`；guard 只放行这些路径，
  未列入 evidence 仍拒绝。
- 以上为证据基座与读取范围修正，不新增 shell 语义/第三方防护；C2 之外仍沿用
  1.3.5 的读/写分类与 fail-closed 口径。

## 3. 拒绝语义与残余

- 1.3.6 在提示词/技能/标准层要求拒绝提示含对象、规则、替代路径与证据；CLI 拒绝提示
  保持可操作。C2 仅按 0142/0133 修正 evidence 基座与 inputs 读取范围，不扩展 shell 门卫。
- 残余披露：R16、宿主 worktree 语义、第三方/OS 隔离等继续在升级与发布文档
  披露；BUG-0035/MFP-0052 已修复（T102），不再列为残余。接受人缺失视为未接受。
- 生产项目模板不得包含或引用 `GUARD-MINIMAL-POLICY` 或 meta-flow 专属路径/命令；
  生产项目“恰到好处”的边界由后续试用度量，不在 1.3.6 追求 shell 级完备性。

## 4. 验证口径

- 模板治理：`uv run --frozen pytest -q` 相关用例、`mf skill validate`、
  `mf task validate`、`mf docs check`（manager/designer 或发布门执行）。
- 安全类任务：安全卡 v3 + 负向矩阵复现 + 独立评审；L1 自验不替代独立评审/验收。
- 本文不声称新增 shell 防护；任何新增防护需新 CHG/BUG 与威胁模型，不靠文档默认生效。

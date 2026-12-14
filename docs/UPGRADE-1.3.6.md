# UPGRADE 1.3.6 — 安全提示词/skills、模板与“恰到好处”标准

**状态**：1.3.6 已于 2026-12-13 发布（commit `3382aca`、annotated tag `v1.3.6`，
origin main/tag 已推送）。本文为 1.3.6 升级指导；2026-12-14 勘误 §1/§1.1/§4：
**wheel 安装下 `mf bootstrap`/`mf upgrade` 会回退旧内嵌 standards 常量**
（BUG-0038，target 1.3.7），全局模板分发与项目升级必须用源码树 CLI 执行
（§1.1），否则升级结果不一致。

1.3.6 建立在 1.3.5 之上，安全卡与负向矩阵向 v3/类封闭演进；不新增 shell 门卫，
旧任务卡/旧安全卡只读兼容。

## 1. 升级步骤

> **重要（BUG-0038）**：wheel 安装（`uv tool install`/`mf dev install`）不含
> `templates/standards/` 源目录，wheel 版 `mf bootstrap`/`mf upgrade` 会退回旧
> 内嵌 `STANDARDS` 常量，把全局 `BUGS.md`/`CONTEXT.md`/`IMPROVEMENTS.md` 回退为
> 旧内容。**全局模板分发与项目升级必须用源码树 CLI 执行**（见 §1.1）；该缺陷
> 计划在 1.3.7 修复（MFP-0154），修复发布前所有设备按本节操作。

1. `mf dev install --yes`（同版本号源码迭代带 `UV_NO_CACHE=1`/`--reinstall`）或
   `UV_NO_CACHE=1 uv tool install --force .`：刷新全局 CLI；安装后自检
   `mf --version` 为目标版本（1.3.6）。
2. 用**源码树 CLI**分发全局模板（不要用 wheel 版 `mf bootstrap`）：

   ```bash
   uv run --project <源码仓路径> --no-sync mf bootstrap --force
   # 或：<源码仓路径>/.venv/bin/mf bootstrap --force
   ```

   覆盖前写 `.bak`，自定义内容写 `.new`。
3. 用**源码树 CLI** 对项目根、contract、`<workspace>/.meta-flow/maintainer` 与
   每个注册子项目执行 `mf upgrade --dry-run`，确认 `plan.mutations`，再实际
   `mf upgrade`（必要时 `--force`）。
4. 校验：源码树 CLI 执行 `mf doctor --global`、`mf doctor --path <根/子项目>`、
   `mf skill validate`；manager/designer 或发布门执行 `mf docs check`；并按
   §1.1 核对全局 standards 与源码逐字一致。
5. 连续两次 `mf upgrade --dry-run`，`plan.mutations` 应为 0（幂等）。

### 1.1 wheel 安装限制与升级校验（BUG-0038，1.3.7 修复）

- **原因**：wheel（uv tool）安装的 `src/meta_flow/templates.py` 用
  `Path(__file__).parents[2]/"templates"/"standards"` 查找源模板；site-packages
  上层无 `templates/`，`standards_files()` 退回内嵌 `STANDARDS` 常量，而该常量
  在 1.3.6 未同步新内容（无 `template_version` 头，BUGS.md 约 1053B）。
- **影响**：wheel 版 `mf bootstrap --force` 分发旧 `BUGS.md`/`CONTEXT.md`/
  `IMPROVEMENTS.md`；wheel 版 `mf upgrade --dry-run` 把已正确的全局内容判为
  3 处 drift（回退更新）。
- **规避**：§1 的 bootstrap/upgrade 用源码树 CLI（`uv run --project
  <源码仓路径> --no-sync mf ...` 或 `.venv/bin/mf ...`），参考 1.3.6 发布 S3
  的 `evidence/s3-bootstrap-source.log`。
- **升级后必检**：

  ```bash
  head -1 ~/.meta-flow/templates/standards/BUGS.md    # 应为 <!-- template_version: 1.3.6 -->
  head -1 ~/.meta-flow/templates/standards/CONTEXT.md # 应为 <!-- template_version: 1.3.6 -->
  diff -q ~/.meta-flow/templates/standards/BUGS.md <源码仓路径>/templates/standards/BUGS.md
  diff -q ~/.meta-flow/templates/standards/CONTEXT.md <源码仓路径>/templates/standards/CONTEXT.md
  ```

  已回退时：用源码树 CLI 重跑 `mf bootstrap --force`（旧内容写 `.bak`），
  再执行上述校验。
- **跟踪**：BUG-0038（发布文档/升级路径缺陷，triage=fix，target 1.3.7）；
  MFP-0154（工具缺口：内嵌常量与 `templates/standards` 单一来源、wheel 打包
  `templates/`、wheel 形态回归测试）。修复发布后本节限制解除，升级恢复常规
  命令；修复发布前不得宣称 wheel 版 `mf bootstrap`/`mf upgrade` 可用。

## 2. 行为变化

- **agents**：manager/designer 增加 must 安全摘要（画像/拒绝语义/BLOCKED/残余接受/
  不攻击 CLI）；worker/reviewer 精简 must；maintainer/maintainer-production should。
  `agents/designer.md` 的“设计说明”与嵌入副本同步（修复既有漂移）。
- **skills**：新增 `security-review`；work-package-plan/execution/verification/
  self-verification/decision-point/INDEX 同步安全与成本条款（类封闭、delta-only、
  `max_rounds: 3`）。
- **模板**：DISPATCH-CARD 增 `preflight`/`attempts`/`effort`/`excluded`/
  `stop_conditions`；TASK.yaml 增 `test_impact`、`inputs.must_read`/`inputs.evidence`/
  `inputs.packet_budget`；VERIFICATION-RECORD 增 `receipt`/`evidence_layers`/
  `directed_checklist`。旧任务卡缺字段按默认值/legacy 处理。
- **standards**：新增 `SECURITY.md`、`AGENT-SKILL-CONTRACT.md`、`IMPROVEMENTS.md`
  （MFP 字段分层/inbox 布局/生命周期分发标准）；`SECURITY-CARD.md`
  升级 v3（画像/拒绝语义/类封闭/delta-only/证据分层，v2 兼容）；`NEGATIVE-MATRIX.md`
  扩充入口类别（命令首词/前缀、参数伪装、操作符/替换、跨项目、alias/importlib/
  getattr/拼接、cd/嵌套 shell/env/session_id 等）。
- **文档**：新增 `docs/SECURITY-1.3.6.md`、`docs/GUARD-READ-WRITE-1.3.6.md`、
  `docs/EVIDENCE-1.3.6.md` 与本文。
- **证据治理（C2/0143/0142/0133）**：submit 记录 `evidence_summary`（文件数/字节/
  tree digest/阈值）；`mf doctor process` 检查活动任务证据入库阈值；standalone
  verify 的 evidence 基座改为任务 bundle（不写交付库）；fix 任务 start/rework 把
  `depends_on` 中 verify 任务 evidence 补进 inputs/must_read；移除 ruff 对
  `evidence` 的 exclude 兜底。

### 全局模板滞后与升级差异检测（0145/T107/T114）

- **模板版本头**：包内 `templates/standards/BUGS.md`（BUG triage 三态
  `fix|defer|reject`）与 `CONTEXT.md`（会话角色锚点章节）以
  `<!-- template_version: x.y.z -->` 声明版本。
- **standards 分发语义（T114/MFP-0151）**：`mf bootstrap` 对 standards 采用
  `templates/standards/*.md` 源文件优先合并内嵌 `STANDARDS` 常量——同名文件内容
  覆盖旧常量，`BUGS.md`/`CONTEXT.md` 的版本头与新章节随源文件分发；无源模板目录
  （wheel 安装）退回内嵌常量（1.3.6 wheel 下该常量未同步新内容，升级必须按 §1.1
  用源码树 CLI；BUG-0038，1.3.7 修复）。全局目标端仍按增量分发：未修改的旧版更新前写
  `.bak`，本地定制内容写 `.new`，不静默覆盖；全局分发内容应与包内文件逐字一致。
- **upgrade --dry-run 三态**：`plan.managed_files` 对受管文件（`.claude/agents/*.md`、
  `CLAUDE.md` 受管块）输出 `identical`/`template_newer`/`customized`，差异项附
  `diff_summary`（added/removed/preview）与 `sidecars`（`.new` 路径）；首行摘要给出
  三态计数，第二行起仍是完整 JSON 计划（机读格式不变）。
- **不静默覆盖**：`customized`（本地定制）文件在非 `--force` 时 fail-closed；
  `--force` 刷新时旧内容写 `.bak`、新模板写 `.new` 供人工合并；`template_newer`
  表示未定制的旧模板，可安全刷新。
- **doctor --global 校验**：读取全局 `templates/standards|skills|artifacts` 的
  template_version 头，缺头或与工具版本不一致时输出 warning（不改变 OK/退出码），
  `--json` 附 `template_versions` 清单与 `template_version_stale` 列表。

发布/升级校验命令（A4）：

```bash
mf doctor --global --json                      # 模板版本清单/滞后 warning
mf upgrade --dry-run                           # plan.managed_files 三态 + mutations
mf upgrade --dry-run && mf upgrade --dry-run   # 连续两次 mutations=0（幂等）
```

evidence：定向测试 `tests/test_install.py tests/test_cli.py tests/test_doctor.py`
日志、ruff 与 `mf task validate` 输出存放于
`roadmap/R3/phases/P4/tasks/T107/evidence/`（发布门以同一命令复核）。

### 1.3.6 其他变更包（T100/T101/T105/T106/T108/T113）

- **任务状态机与派发/评审链（T100；0134+0069+0135+0136+0137+0130）**：
  任务状态机、派发与评审链按 1.3.6 变更包调整；review 独立性、实现者不
  自验收、阶段 gate 与任务 acceptance 唯一性不变。细节见任务链与测试。
- **发布链与 BUG 生命周期（T101；0140+0141+0139+0138+0148）**：
  release pipeline 在 S3 publish `in_progress` + S2 `PASS` 窗口可 freeze；
  无 pipeline legacy 任务仍只认 `accepted|submitted`；`pipeline.disabled=true`
  失败回退同卡 legacy 后按 legacy 窗口。聚合门只严格发布相关卡，其他版本卡/
  管理卡等放宽并写 `release.gate.relaxed` 审计；同版本未取消重复发布卡拒绝
  （`superseded` 放宽）。release scope 一次授权覆盖 freeze/tag/push/
  install-smoke/upgrade 并留回执。
- **并行快照最小隔离与 status manager-pending（T105；0011+0044）**：
  并行任务快照最小隔离与 `mf status` manager-pending 呈现；写域不重叠约束
  不变，不扩大快照对比范围。
- **archive move 受控授权（T106；0036）**：归档移动需受控授权并留审计，
  不自动删除/迁移。
- **跨 PC 路径可移植（T108；0146）**：跨 PC 路径/配置可移植性修复；细节
  以任务链与测试为准。
- **submit 快照只校验实际变更与只读项目豁免（T113；BUG-0037）**：
  workspace scope 任务 submit 只比较任务活动窗口内实际变更，只读子项目/
  未变更文件豁免；external BUG 终关待用户确认（`pending_user_close`）。

## 3. 兼容与不变量

- 安全卡 v2 字段保留兼容；旧卡只读、不自动迁移；新任务使用 v3。
- 旧 TASK.yaml/DISPATCH-CARD/VERIFICATION-RECORD 缺新字段不视为错误；新卡按模板填写。
- 验证/发布/安全门不因画像或成本偏好放宽；提示词摘要与 contract 冲突时以 contract 为准。
- 不新增 shell 语义承诺；1.3.5 门卫与 R17 语义不变。

## 4. 已知残余与未交付

1. **wheel 安装 standards 回退（BUG-0038/MFP-0154，1.3.7 修复）**：wheel 版
   `mf bootstrap`/`mf upgrade` 会把全局 `BUGS.md`/`CONTEXT.md`/`IMPROVEMENTS.md`
   回退为旧内嵌常量；升级必须按 §1.1 用源码树 CLI 执行分发与校验。1.3.6 发布
   S3/S4 已用源码树 CLI 完成正确分发并记录残余（见
   `roadmap/R3/phases/P4/tasks/T112/evidence/s3-bootstrap-source.log`）。
2. R16（`+` 前缀 shell 选项）沿用 1.3.5 披露（BUG-0034，wontfix，接受人
   user+manager，目标后续版本）；**BUG-0035/MFP-0052 已由 T102 修复**
   （launcher chdir 更新读 base、外部动作 deny-with-hint，BUG-0035 closed
   verification），不再作为 1.3.6 残余。未接受不得视为关闭。
3. 模板对比覆盖安装镜像受管文件三态与全局模板版本头；不做全局模板内容的全量
   diff（定制内容由 bootstrap/upgrade 的 `.bak`/`.new` 承接）；不证明 agent 一定
   阅读提示词，以独立评审+试点度量补足。
4. 生产项目模板“恰到好处”的边界依赖后续试用度量；1.3.6 不追求生产项目 shell 级完备性。

## 5. MFP 队列升级与清理（0009/0147）

### 5.1 字段分层（0009）

- 契约/提案层只存契约字段：`id/title/source/priority/acceptance/category` +
  `inbox_ref`/`source_record`/`resolution` 指针 + triage/重编号审计；
  `problem/context/evidence/affected/testing_plan/rollback/privacy` 等实施细节与
  `status/lifecycle/classification/digest/submitted_at/imported_from/archive_ref`
  只在全局 inbox **完整传输快照**与 meta-flow 源码实施层。
- `mf improve submit` 写完整 inbox 快照，并只回写契约字段 + `inbox_ref`；
  提案层已收敛时再次 submit 从 inbox 快照补齐实施细节（幂等）。`triage` 只写评估记录。
- `mf improve validate` 分层：inbox 快照做完整校验；契约/草稿只校验契约字段；
  存量包带实施字段只读兼容。

### 5.2 源码 inbox 必须扁平（0147）

- 源码实施层 `improvements/inbox` 现行且唯一合法布局为扁平
  `improvements/inbox/MFP-*.yaml`；`mf dev improve import` 新导入写扁平，
  **禁止 `<project_id>/` 子目录**。
- 历史 shard 子目录（如 `improvements/inbox/quant-lab/`）由 meta maintainer 治理：

```bash
mf dev improve list --scope inbox                       # _layout=shard 未归类条目
mf dev improve reconcile --source <meta-flow-source>     # dry-run：报告 inbox_shards
mf dev improve migrate-shards --source <meta-flow-source>  # dry-run
mf dev improve migrate-shards --source <meta-flow-source> --apply \
  --authorized-by user --reason "<原因>"
```

  `--apply` 仅 maintainer，需授权 + reason，逐文件写 `mfp.moved`；同 ID 同内容 dedupe、
  不同内容/层级非法/symlink/文件名与 id 不一致 conflict 不覆盖。全局 inbox 的
  `inbox/<project_id>/` 布局保持，历史平铺仍用 `mf dev improve migrate-inbox`。

### 5.3 两侧角色边界与只读检查

- **生产 maintainer（生产项目侧）**：负责生产子项目 `.meta-flow/improvements/` 本地
  队列与 `<project>-contract/improvements/` 历史副本；先只读检查（`mf improve list`
  / `mf upgrade --dry-run`），再逐项 `mf improve submit <MFP>`（补交）或移除草稿；
  生产 contract 误创建正文用 `mf improve cleanup`（默认 dry-run，`--apply` 需用户授权
  与 reason；非空包 `--move-to-drafts`，skeleton 仅 `--discard-empty`）。`--move-to-drafts`
  的 drafts 只写契约字段，完整实施包保留在全局 `inbox/<project_id>/` 传递层副本。
- **meta maintainer（meta-flow 源码侧）**：负责源码 `improvements/` 实施层的 inbox
  扁平/shard/重复/index；用 `migrate-shards`、`reconcile`（默认 dry-run，`--apply`
  需授权 + reason + ledger）与 `index --rebuild`；不读生产项目源码。
- `mf upgrade --dry-run`/`mf upgrade` 与 `mf doctor` 的 `improvements_report` 同源输出：
  `misplaced_mfp`（生产 contract 正文）、`local_queue`（生产本地队列）、
  `source_inbox_shards`（源码 shard）、`boundaries`（两侧职责）；升级只读，
  **不自动删除/迁移任何 MFP**。

### 5.4 现状清单（2026-12）

- **quant-lab**（production，project_id=quant-lab，contract 目录名 `quant-contract`）：
  历史 MFP 为 `MFP-quant-lab-<seq>`；meta-flow 源码实施层 inbox 现存 `quant-lab/`
  shard 30 个文件（部分与扁平 `MFP-quant-lab-*.yaml` 同名）。升级后由 meta maintainer
  执行 `migrate-shards`：同内容 dedupe、不同内容保留并报告。
- **ptm-team**（production）：MFP 以 `MFP-<seq>` 经全局 inbox 提交（本仓库 commit
  记录 sync submitted MFPs 0017–0087）。本任务不读取其 contract；生产侧本地队列/
  历史副本由 ptm-team 的生产 maintainer 只读检查与清理/提交。

### 5.5 验收与回滚

- 验收：`mf upgrade --dry-run` 连续两次 `plan.mutations` 为 0；`mf doctor` 无新增
  error；`mf dev improve list --scope inbox` 无 `_layout=shard`；迁移后
  `git status --short` 仅预期文件；定向测试/ruff 通过。
- 回滚：迁移只移动/删除 inbox shard 副本（dedupe 仅删除与扁平完全相同的副本），
  不触碰 archive/open/closed 的 ID/digest/lifecycle；如需回滚，从 git 恢复
  `improvements/inbox/` 变更即可，ledger 为只追加审计（不删除历史事件）。
  不 force push，不覆盖已推送 commit/tag；发布回滚按发布清单与用户授权执行。
- 存量兼容：旧全局平铺、源码 shard、带实施字段或旧 lifecycle 值的包不阻断升级；
  只在需要规范化时显式执行迁移/对账命令；MFP 提出者验收标准不得改写。

## 6. 回滚

- 模板/skills/standards 为增量字段与新增文件；回退源码后用源码树 CLI 执行
  `mf bootstrap --force` + `mf upgrade --force` 恢复旧分发（wheel 版会回退旧
  内嵌常量，见 §1.1），`.bak` 可恢复自定义内容。
- 旧任务卡/旧安全卡无需数据迁移；如已按 v3 填写，回退后多余字段按未知字段容忍。
- 回滚后重跑 `mf doctor --global`、`mf skill validate`、两次 `mf upgrade --dry-run`。
- 不 force push 已推送的 commit/tag；发布回滚按发布清单与用户授权执行。

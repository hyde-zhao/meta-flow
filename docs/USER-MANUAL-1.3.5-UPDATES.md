# USER-MANUAL 1.3.5 更新摘要

> 对应 1.3.5（V1/R3 P4；跳过 1.3.4，用户 2026-12-10 决定）。范围：REQ-0030/0031/0032；
> MFP-0053/0064/0081/0129/0131/0128/0045/0133、quant-lab 0029/0030/0021/0013-B2/0014、
> 本地 quant 0005/0006/0007（Tier A+B）。发布门（freeze/preflight/安装升级 smoke/
> annotated tag/push/安装面发布）仍由 maintainer 在用户显式授权后执行；本文件是源码侧
> 用户手册更新摘要，**不构成已发布声明**。guard 读取链细节见
> `docs/GUARD-READ-WRITE-1.3.5.md`；升级步骤以 `docs/UPGRADE-1.3.5.md` 为准
> （以 1.3.3 为基线），1.3.5 差异见本文 §1 与 §2。

## 1. maintainer 安装：两种方案与选择条件（MFP-0133）

### 1.1 方案 A：已接入项目根追加 maintainer agent

```bash
cd <项目根>
mf install claude --agent maintainer
```

- 结果：向 `<root>/.claude/agents/` 安装 `manager`、`maintainer`、`reviewer` 三个
  agent；`CLAUDE.md` 受管块与 `.claude/settings.json` 的默认 agent **仍为 manager**。
- CLI 会明确输出：maintainer agent 已追加到项目根、项目根默认 agent 仍为 manager，
  并给出方案 B 的 standalone 命令。
- 适用：项目根仍由 manager 负责，只需要 maintainer 提示词/工具脚本在项目 checkout
  内可用；**不要**在项目根以 maintainer 身份启动会话（根 settings 的 agent 是 manager）。

### 1.2 方案 B：standalone maintainer 目录（已接入项目确切命令）

```bash
mf install claude --agent maintainer \
  --project-dir <root>/.meta-flow/maintainer \
  --workspace-root <root> \
  --contract-dir <root>/<项目名>-contract \
  --force
```

- 结果：maintainer agent、`CLAUDE.maintainer*` 受管块与 settings 安装到
  `<root>/.meta-flow/maintainer`；`install_scope=maintainer-standalone`；
  **不覆盖**项目根 manager 的 CLAUDE.md/settings。
- 在 `<root>/.meta-flow/maintainer` 目录启动 Claude Code；`mf role --json` 预期：

  ```text
  role=maintainer
  install_scope=maintainer-standalone
  project_id=<项目>
  project_kind=production|meta-flow
  identity_status=complete   # 未回填身份时为 pending
  ```

- 适用：需要独立的 maintainer 会话（维护本项目 meta-flow 流程/工具、管理
  `~/.meta-flow/improvements/inbox|drafts/<project_id>/`），与项目根 manager 会话分离。

### 1.3 未接入项目（无工作区）

- `mf install claude --agent maintainer --project-dir <root>` 保持 ROLE-R07 自动落位：
  安装到 `<root>/.meta-flow/maintainer`，身份为 pending 并给出 warning。
- 完成 `mf workspace init`/`attach` 后运行 `mf upgrade` 重渲染并回填
  `project_id`/`project_kind`。
- **不要**为 standalone 指定 `--project-dir <root> --workspace-root <root>` 把
  maintainer 装到项目根：那会以 maintainer 受管块替换根 CLAUDE.md 的 manager 块。

### 1.4 选择条件

| 需求 | 选择 |
|---|---|
| 项目根仍由 manager 管理；只需 maintainer agent 提示词/脚本可用 | 方案 A |
| 需要 maintainer 角色会话；与 manager 隔离；维护本项目流程/工具 | 方案 B |
| 未接入 meta-flow 的新项目 | 自动落位（方案 B 的 bootstrap 形态） |

## 2. MFP 生命周期：新路径、ID 与清理

- **ID 命名空间**：meta-flow 项目用 `MFP-<seq>`；生产项目用
  `MFP-<project_id>-<seq>`（`project_id` 原样保留，允许连字符）。生产项目
  `MFP-<seq>` 在 create/validate/import 拒绝并提示正确形式；项目限定 ID 的
  `project` 段必须与 `source.project` 一致（或导入时显式重编号）。
- **身份解析（BUG-0036 修复）**：生产 `project_id` 一律按注册身份
  （install.yaml / `.meta-flow/workspace.yaml` / workspace registry）解析，
  **不由 contract 目录名推导**（如 quant-contract 不再误判为 quant）；namespace/
  drafts/inbox/find/cleanup 目标同源。T087 修复、T088 V1b 非修复者复验。
- **生产路径**：`mf improve new` 写全局
  `~/.meta-flow/improvements/drafts/<project_id>/`；`mf improve submit` 写
  `~/.meta-flow/improvements/inbox/<project_id>/<MFP-ID>.yaml`；生产 contract
  不再接收新 MFP 正文。生产项目 `--local` 拒绝，提示使用全局 drafts。
- **导入冲突**：同 ID 同 digest 为 no-op；同 ID 不同来源/内容默认拒绝；显式
  `--renumber` 才重编号并写 `original_id`/`source_project`/`renumbered_at`，
  绝不覆盖已有包（`mf improve import --from <src> --renumber --reason <原因>`、
  `mf dev improve import <ref> --renumber --reason <原因>`）。
- **消费/去重**：`(project_id, mfp_id)` 为去重键；import/archive 共享消费标记，
  重复执行幂等；archive index 由 `lifecycle_status` + `resolution` 派生，不再
  固定 `archived`（必要时 `mf dev improve index --rebuild`）。
- **移动登记**：submit/import/archive/update/sync/renumber/cleanup 写 append-only
  ledger `mfp.moved`（mover_role/source_project/mfp_id/action/target/status/at/
  dedupe_key）；跨项目移动无登记时 validate 给 warning。
- **原生清理/对账**（默认 dry-run，不手工 `rm`/绕过 guard）：
  - `mf improve cleanup --project-dir <production-contract>`：报告错位/错号的
    生产 MFP；`--move-to-drafts` 移动非空包；`--discard-empty` 仅删除 skeleton；
    `--apply` 需 `--authorized-by` + `--reason` 并写 ledger。
  - `mf dev improve reconcile [--source <源码目录>]`：报告重复/冲突/缺失消费标记/
    index 漂移；`--apply` 需 maintainer + 授权 + ledger，补消费标记、移动重复项、
    重建 index，保留备份与回滚依据。

## 3. state 投影与 rejected 返工

- `rework_tasks`/`next_action` 只包含 `status=rework` 且关联 review 当前为
  NEEDS_REWORK 的任务；**rejected 不再进入**（历史残留放 `stale_rework_tasks`
  提示，不进入 next_action）。
- `mf state show` 增加投影一致性检查：与 TASK/ledger 不一致时输出
  `投影不一致` + 期望/实际/修复建议；必要时 `mf state rebuild`（从 TASK/ledger 重建）。
- worker 对 `rejected` 任务执行 `mf task rework` 会 fail-closed；manager 需显式裁决：
  `mf task rework <id> --manager-decision --reason <原因>`（校验 review 仍
  NEEDS_REWORK、整改项在范围内，写 ledger `task.rework.override`，不改写历史 review）。

## 4. 归档 VR legacy 与 doctor

- `mf verify record` 分配新 VR ID 时扫描活动 `verification/` 与
  `archive/*/verification/`，归档后不再复用已归档 ID。
- doctor 对活动 `verification/` 仍按当前 schema 严格校验；对
  `archive/*/verification/VR-*.yaml` 的 legacy `layer`（如 `integration`）只给
  warning，不加入 errors、不改变退出码，默认不改写历史数据。
- 显式迁移（可选）：

  ```bash
  mf verify migrate-archive VR-0001 --dry-run --mapping integration=design
  mf verify migrate-archive VR-0001 --apply --mapping integration=design --reason "<原因>"
  ```

  迁移前备份原文件，写 ledger `verify.archive.migrated`；无 `--apply` 不改写；
  未知 layer 无映射时报告/BLOCKED。新记录必须使用当前 schema。

## 5. 评审/验证读取链与 guard 最小门卫（CHG-0034）

- **review 任务**：start 时继承被评审任务的 `inputs`（must_read）与
  `review.scope`（只读），记录到 `review.inputs`；`mf task show <review-id>
  --review-packet` 只列路径/大小/digest 索引，不内联全文；`mf context expand`
  在范围内可用并写 READ-LOG，超预算用 `--start/--end/--max-bytes` 分段。
- **verify 任务**：从 `verifies` 目标推导 `verify_scope`（只读）；受控执行通道
  `mf task check <id> -- <acceptance 命令>`（只接受 acceptance/verify 或
  pytest/ruff/uv run 验证命令，无 shell 透传，写 evidence/READ-LOG/ledger）。
- **guard 读/写分类**：写目标只来自重定向与已知写命令的目标参数；已知读参数/
  只读命令放行；allowed_paths 内 >64KB 文件的 `mf context expand` 与验收命令放行；
  未知命令/参数/解释器 heredoc/`python -c`/sed/awk 等无法证明形态一律 fail-closed
  并给提示（不静默放行）。
- **R17（cd/pushd 裸文件名）**：`cd`/`pushd` 目标目录纳入读授权；切换后读命令
  裸文件名、`bash -c` 内层裸名与 `cp/mv` 源/`dd if=` 裸源按当前 base 校验；
  无参数 `cd`、`cd -`、动态变量、未知选项与 `popd` 无法证明目标时 fail-closed。
- **独立性**：任务级 review 要求 `implemented_by`/`implemented_session_id`，同
  session 拒绝；bug verify/close 先比 `fix_session` 再比唯一 viewer identity，
  同名不同 session 允许并写 ledger，同 session 拒绝。
- **边界（CHG-0034）**：该门卫只用于 meta-flow 自家子 agent 防误操作/角色混淆，
  **不是防第三方攻击的安全边界**，不追求 shell 语义完备性；未知/无法建模形态
  一律拒绝，属已知残余。详见 `docs/GUARD-READ-WRITE-1.3.5.md`。

## 6. 已知问题与残余风险（1.3.5）

- **T057 B-push / MFP-quant-lab-0023 延后**：受控 MFP 推送
  `mf improve push` 与 quant B-push 不在 1.3.5；生产 MFP 仍走全局
  `~/.meta-flow/improvements/inbox/<project_id>/` → meta-flow maintainer 导入/归档。
- **归档 VR legacy warning**：历史归档 layer 只 warning；如需统一 schema 用
  `mf verify migrate-archive` 显式迁移（默认不改写）。
- **R16 `+` 前缀 shell 选项残余（1.3.5 wontfix）**：`bash +x ../outside.sh`、
  `bash +x -c '…'` 等 `+` 前缀选项未被识别为选项，`+x` 会被当作脚本 token；
  `cd <allowed 目录>` 后伪路径（如 `src/+x`）落在 allowed_paths 内时可能被放行，
  相对已安装 1.3.3 构成新增越权读/写/执行通道。用户 2026-12-10 显式接受为 1.3.5
  残余风险（**接受人：user + manager**），目标 **R4/1.3.6**，由 `BUG-0034` 跟踪；
  1.3.5 独立验证（V1）不将其作为失败项。使用不可信脚本/目录名时请人工复核
  `+` 开头的 token。
- **guard 残余**：CHG-0034 明确不建模的形态（sed/awk 程序文本、解释器 heredoc/
  `python -c`、launcher 选项取值、读命令选项值文件、`git apply` 补丁内容等）直接
  拒绝；这是保守策略而非完备性保证。
- **BUG-0035（open，major，既有观察）**：launcher chdir（`env -C/--chdir`、
  `sudo -D/--chdir`）当前不更新读 base，裸文件名校验缺口（R17 同类但未覆盖）；
  相对已安装 1.3.3 为既有读通道、非 1.3.5 新增；1.3.5 未修复（无 fix_task），
  作为已知观察留待后续 triage/修复。
- **UAT/验证口径**：1.3.5 独立验证 V1（R3-P4-T078）首轮 NEEDS_REWORK
  （BUG-0036 blocker）；T087 修复后 T088 V1b 非修复者复验 PASS（含
  quant-lab-r2 真实 UAT：new/submit/find/cleanup）。UAT 最终门由发布门确认，
  本文件不声称 L3/用户验收已完成。

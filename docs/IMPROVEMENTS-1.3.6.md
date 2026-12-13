# IMPROVEMENTS 1.3.6 — MFP 层级、inbox 布局与队列治理（0009/0147）

**状态**：源码文档（R3-P4-T104），随 1.3.6 候选交付；不代表已发布或已通过发布门。
**范围**：MFP 契约层/实施层字段拆分、源码 inbox 扁平布局与迁移、队列对账、ID 与
生命周期口径、存量兼容；不新增 shell 门卫，不改变 MFP 提出者的验收标准。

## 1. 字段分层（0009）

MFP 数据分三层写入：

| 层 | 位置 | 写入内容 |
|---|---|---|
| 契约/提案层 | 业务 contract `improvements/`、生产全局 `drafts/<project_id>/`、`.meta-flow/improvements/`（`--local`） | 契约字段：id/title/source/priority/acceptance/category + inbox_ref/source_record/resolution 指针 + triage/重编号审计 |
| 传递层 | 全局 `~/.meta-flow/improvements/inbox/<project_id>/` | submit 生成的**完整快照**：全部提案内容 + problem/context/evidence/affected/testing_plan/rollback/privacy + status/lifecycle/inbox_ref/digest/submitted_at |
| 实施层 | meta-flow 源码 `improvements/{inbox,open,closed,archive}/` | import/update/archive 注入的完整包与 status/classification/source_record/resolution/lifecycle/digest |

- `improve.py` 导出 `CONTRACT_FIELDS`、`IMPLEMENTATION_FIELDS`、`contract_view()`、
  `implementation_view()`、`split_mfp_fields()`（`PROPOSAL_FIELDS` 为兼容别名）；
  `_base_package` 只生成契约字段。
- `submit`：对完整传输包做完整校验，写全局 inbox 完整快照；契约层文件只回写契约字段
  + `inbox_ref`（不写 status/lifecycle/digest/problem/context）。提案层已收敛时再次
  submit 从 inbox 快照补齐实施细节，幂等且不丢字段。
- 生产/元项目 `import` 写 drafts/contract 时只写契约字段；来源位于全局 inbox 时记录
  `inbox_ref` 指针。实施层 `source_import`/`source_update`/`archive` 完成后把
  `source_record`/`resolution` 回填契约层（无提案副本时由 `mf improve sync` 传递）。
- `validate` 分层：`level=contract` 只校验 id/title/source/priority/acceptance 与引用
  类型；`level=full` 另校验 problem/context/testing_plan/privacy（submit/import/
  archive 使用）。`mf improve validate` 对 inbox 快照用 full、契约/草稿用 contract。
- `triage` 只写 `triage`/`target` 评估记录；不再向提案层写 status/lifecycle/digest。
- `cleanup --move-to-drafts`（生产 contract 误创建包）：drafts 只写契约字段（含重编号
  映射与 `inbox_ref`）；完整实施包写入全局 `inbox/<project_id>/` 传递层副本，不再向
  契约/提案层新写 problem/context/testing_plan/rollback/lifecycle/digest。
- 存量包带实施字段/旧实施细节保持只读兼容；`_content_digest` 继续剔除易变字段用于
  同 ID 同内容判断。

## 2. 源码 inbox 扁平布局与迁移（0147）

- **源码仓 `improvements/inbox` 必须扁平**：`improvements/inbox/MFP-*.yaml`；
  `source_import` 新导入一律写扁平路径，**禁止 `<project_id>/` 子目录**。
- 历史 shard 子目录（本仓库现存 `improvements/inbox/quant-lab/` 30 个文件，部分与
  扁平 `MFP-quant-lab-*.yaml` 同名）视为未归类条目：
  - `mf dev improve list --scope inbox` 用 `_layout: shard` 标记并给迁移提示；
  - `mf upgrade --dry-run`/`mf upgrade` 与 `mf doctor` 报告 shard 文件数量与命令；
  - `mf dev improve reconcile` 报告 `inbox_shards`（id/path/target）；
  - 迁移命令 `mf dev improve migrate-shards`：默认 dry-run；`--apply` 仅 maintainer，
    需 `--authorized-by` 与 `--reason`，逐文件写 `mfp.moved`。
- 迁移规则：扁平目标同 ID 同内容按 dedupe（删除 shard 副本，扁平 bytes 不变）；
  不同内容、层级非法（非一层 `<dir>/<MFP>.yaml`）、symlink、文件名与 id 不一致、
  坏 YAML 一律 conflict，保留原文件、不覆盖、其他文件继续迁移（不部分破坏）。
- `reconcile --apply` 先执行 shard → 扁平迁移，再重算 duplicates/missing_lifecycle/
  dangling/index 漂移；`reconcile` 的重复副本 canonical 优先 archive > closed > open >
  扁平 inbox > shard inbox。
- 全局 inbox 布局保持 `inbox/<project_id>/`；历史平铺只读兼容，迁移用
  `mf dev improve migrate-inbox`（方向与源码 inbox 相反，互不影响）。
- **A6 归档不变量**：迁移/对账不改变已归档 MFP 的 ID/digest/lifecycle；归档缺
  `consumed_by` 只读派生 `archived-legacy`（`archive_legacy` 报告），不补齐、不重写；
  ledger 只追加不改写历史事件。

## 3. 队列对账、ID 与生命周期口径

- ID：meta-flow/standalone `MFP-<seq>`；生产 `MFP-<project_id>-<seq>`（project_id 原样
  保留，允许连字符）。生产 contract 不接收 `MFP-<seq>` 正文；源码实施层重编号使用
  `MFP-<seq>` 命名空间。
- 重编号：同 ID 冲突/跨项目同号/伪造来源默认拒绝；显式 `--renumber` 写
  `original_id/source_project/renumbered_at/renumber_reason`，绝不覆盖。契约层同 ID
  冲突判定：双方都带实施细节时按完整内容比较；至少一方已收敛为契约摘要时只比较契约
  字段（实施细节以 inbox 快照为准）。
- 生命周期：`draft → submitted → accepted → in_design → in_implementation → verified
  → closed`，另有 rejected/deferred/archived；archive index 状态由
  `lifecycle_status + resolution` 派生（缺 lifecycle 的存量包标 `archived-legacy`）。
- 悬空引用：`inbox_ref`（契约/实施层指针）与 `lifecycle.consumed_path` 指向的文件
  不存在时，`reconcile` 报告 `dangling_refs`（kind=inbox_ref|consumed_path），只报告、
  不静默改写。
- 存量兼容：无 `id` 的旧包用 inbox 文件名；旧全局平铺/源码 shard 布局只读兼容并可
  由迁移/对账命令显式治理；不删除、不改写历史包与证据。

## 4. 升级指导与两侧角色边界

- **生产 maintainer（生产项目侧）**：负责 `<subproject>/.meta-flow/improvements/`
  本地队列与 `<project>-contract/improvements/` 历史副本的只读检查、清理/提交；
  迁移/清理默认 dry-run，`--apply` 需用户授权与 reason，不自动删除。
- **meta maintainer（meta-flow 源码侧）**：负责源码 `improvements/` 实施层
  （inbox 扁平、shard/重复/索引）；`migrate-shards`/`reconcile` 默认 dry-run，
  `--apply` 需 `--authorized-by`/`--reason` 并写 `mfp.moved`。
- `workspace_upgrade` 的 `improvements_report` 与 `doctor_warnings` 同源派生
  project_kind，输出 `misplaced_mfp`/`local_queue`/`source_inbox_shards`/
  `boundaries`；升级只读，不自动删除/迁移任何 MFP。
- 现状清单（2026-12，仅供发布升级参考）：
  - **quant-lab**（production，project_id=quant-lab，contract 目录名 `quant-contract`）：
    历史 MFP 使用 `MFP-quant-lab-<seq>`；meta-flow 源码实施层 inbox 现存
    `quant-lab/` shard 30 个文件，扁平区另有 `MFP-quant-lab-*.yaml`，需由 meta
    maintainer 执行 `migrate-shards`（同内容 dedupe、冲突保留）。
  - **ptm-team**（production）：MFP 以 `MFP-<seq>` 经全局 inbox 提交（本仓库
    commit 记录 sync submitted MFPs 0017–0087）；本任务不读取其 contract，生产侧
    清理/提交由 ptm-team 的生产 maintainer 负责。

## 5. 验证与负向矩阵（A5）

- 定向：`uv run --frozen pytest -q tests/test_improve.py tests/test_workspace.py
  tests/test_cli.py`；ruff；`mf task validate`。
- 负向矩阵（命令/期望/证据）：

| 类别 | 构造 | 期望 |
|---|---|---|
| shard 未归类 | `improvements/inbox/demo/MFP-x.yaml` | `list --scope inbox` 标 `_layout=shard`；doctor/upgrade 报告；reconcile 报告 inbox_shards；dry-run 不动文件 |
| 重复 shard | shard 与扁平同 ID 同内容 | dedupe 删除 shard 副本，扁平 bytes 不变；写 `mfp.moved` |
| 同 ID 冲突 | shard 与扁平同 ID 不同内容 | conflict，保留两份，不覆盖 |
| 悬空引用 | `inbox_ref`/`consumed_path` 指向不存在文件 | `dangling_refs` 报告（kind 区分），不静默改写 |
| 无授权 apply | `migrate-shards --apply` 非 maintainer/缺 authorized-by/reason | 拒绝（rc 非 0），文件不动 |
| 部分失败 | shard 目录含坏 YAML/symlink | conflict 报告；其他 shard 正常迁移，不部分破坏 |
| 同 ID 冲突（导入） | 契约字段不同 | 默认拒绝/`--renumber`，原 bytes 不变 |
| 归档不变量 | 已归档 MFP + 迁移/对账 | archive bytes/ID/digest/lifecycle 不变；ledger 只追加 |

- L1 自验不替代独立评审与 manager 验收；本任务不改 MFP 提出者验收标准。

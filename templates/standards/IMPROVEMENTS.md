<!-- template_version: 1.3.7 -->
# IMPROVEMENTS — MFP 改进包标准（1.3.7）

本文件是 MFP（Meta Flow Improvement）的分发标准，由 `mf bootstrap`/`mf upgrade`
同步到项目 `standards/`。MFP 数据分两层，字段、目录与生命周期口径如下。

## 1. 两层职责

| 层 | 路径 | 职责 |
|---|---|---|
| 契约/提案层 | `<project>-contract/improvements/`、生产项目全局 `~/.meta-flow/improvements/drafts/<project_id>/`、`.meta-flow/improvements/`（`--local`） | 只存契约字段：id/title/source/priority/acceptance + inbox_ref/映射 |
| 传递层 | `~/.meta-flow/improvements/inbox/<project_id>/` | `mf improve submit` 生成的**完整传输快照**（含实施细节与 status/lifecycle） |
| 实施层 | meta-flow 源码 `improvements/{inbox,open,closed,archive}/` | maintainer 实施队列、分类记录与归档索引（含完整实施包） |

- 契约层回答“为什么提、验收什么”；传递/实施层回答“怎么实现、对应哪个 BUG/REQ/CHG”。
- **契约层只存契约字段**：`id`、`title`、`source`、`priority`、`acceptance`、
  `category`、`inbox_ref`、`source_record`/`resolution`（实施后回填的指针映射）、
  重编号审计（`original_id`/`source_project`/`renumbered_at`/`renumber_reason`）与
  triage 评估记录（`triage`/`decision`/`decision_note`/`target`）。
- **实施细节不在契约层校验或保存**：`problem`、`context`、`evidence`、`affected`、
  `testing_plan`、`rollback`、`privacy` 只存在全局 inbox 传输快照与实施层；
  `status`、`lifecycle`、`classification`、`digest`、`submitted_at`、
  `imported_from/at`、`archive_ref/at` 同属实施状态，只在传递/实施层。
- `mf improve submit` 写完整 inbox 快照，并只把契约字段 + `inbox_ref` 回写提案文件；
  `triage` 只写评估记录，不向提案层写 `status`/`lifecycle`/`digest`。
- 存量包带实施字段/旧实施细节不报错（只读兼容）；新包按分层写入。

## 2. ID 与命名空间

| 项目形态 | `new` 位置 | ID |
|---|---|---|
| meta-flow / standalone 安装 | contract `improvements/` 或 `.meta-flow/improvements/`（`--local`） | `MFP-<seq>` |
| 多子项目 production 工作区 | 全局 `~/.meta-flow/improvements/drafts/<project_id>/` | `MFP-<project_id>-<seq>` |

- meta-flow 自身实施层使用 `MFP-<seq>`；生产项目来源 `MFP-<project_id>-<seq>`，
  `project_id` 原样保留（允许连字符），不 slug 化/截断；ID 项目段只允许字母/数字/连字符。
- 生产项目 contract 不接收 MFP 正文；`MFP-<seq>` 在生产项目 create/validate/import
  阶段拒绝（`MFP-<project_id>-<seq>` 才合法）。
- 同 ID 不同内容默认拒绝覆盖（N2/N7）；显式 `--renumber` 写
  `original_id/source_project/renumbered_at/renumber_reason`，绝不覆盖原包。
- 历史包无 `id` 时沿用 inbox 文件名（安全白名单校验后）。

## 3. 全局 inbox 布局与迁移

```text
~/.meta-flow/improvements/
├── drafts/<project_id>/   # 生产项目提案草稿（契约/提案层）
└── inbox/<project_id>/    # submit 传递副本（现行布局，完整快照）
```

- 现行布局：`inbox/<project_id>/MFP-<...>.yaml`。
- 历史平铺 `inbox/MFP-<project>-<seq>.yaml` 只读兼容：`mf dev improve import/archive`
  按 ID 项目段或 `source.project` 匹配后读取。
- 迁移：`mf dev improve migrate-inbox`（默认 dry-run；`--apply` 仅 maintainer，需
  `--authorized-by` 与 `--reason`，写 `mfp.moved` ledger）。同 ID 目标同内容按 dedupe
  处理；不同内容/无法判定项目段冲突报告，不覆盖、不部分写入。
- 悬空引用由 `mf dev improve reconcile` 报告（`inbox_ref` 指向的 inbox 快照不存在、
  或 `lifecycle.consumed_path` 指向的文件不存在），只报告、不静默改写。

## 4. 源码实施队列布局

```text
improvements/
├── inbox/MFP-*.yaml      # 从全局 inbox 导入的原始 MFP（必须扁平）
├── open/                 # 已分类、尚未实现
├── closed/               # 已实现/已验证/关闭
├── archive/              # 归档（index.json 由 lifecycle 派生）
└── records/              # BUG / REQ / CHG 记录
```

- **源码 `improvements/inbox` 必须扁平，禁止 `<project_id>/` 子目录**（MFP-0147）。
  `mf dev improve import` 新导入一律写 `inbox/MFP-*.yaml`。
- 历史 shard 子目录（如 `inbox/quant-lab/`）视为未归类条目：
  `mf dev improve list --scope inbox` 用 `_layout: shard` 标记；
  `mf upgrade`/`mf doctor` 报告数量与命令；`mf dev improve reconcile` 报告
  `inbox_shards`；迁移用 `mf dev improve migrate-shards`（默认 dry-run；`--apply`
  仅 maintainer，需 `--authorized-by` 与 `--reason`，写 `mfp.moved`）。
- shard → 扁平迁移：同 ID 扁平目标同内容按 dedupe 删除 shard 副本；不同内容、层级
  非法、symlink、文件名与 id 不一致一律 conflict，保留原文件、不覆盖、不部分破坏。
- `archive/index.json` 只由 lifecycle 派生（`mf dev improve index --rebuild`），不手工改。
- `reconcile` 同时报告重复副本、缺失 lifecycle（open/closed）、`inbox_shards`、
  `archive_legacy`（归档缺消费标记只读报告）、`dangling_refs` 与 index 漂移；默认 dry-run。
- **A6 归档不变量**：迁移/对账不改变已归档 MFP 的 ID/digest/lifecycle；归档文件
  只读派生 `archived-legacy`，不补齐、不重写；迁移只动 inbox shard 副本并写
  `mfp.moved` ledger。

## 5. 生命周期口径

`lifecycle.lifecycle_status` 取值（传递/实施层）：

```text
draft → submitted → accepted → in_design → in_implementation → verified → closed
                     ↘ rejected            ↘ deferred
                     archived（归档终态）
```

- `status` 与 `lifecycle_status` 同步由传递/实施层命令写入，不手工分叉；archive index
  状态由 `lifecycle_status` + `resolution` 派生（缺 lifecycle 的存量包标
  `archived-legacy` 并给 warning）。
- `submit` 对完整传输包做完整校验后写传递层快照并保留草稿；`triage`（manager）只写
  accepted/rejected/deferred 评估记录与理由；`import`/`archive` 共享消费标记
  （`consumed_by/consumed_at/consumed_path`），重复执行幂等；实施后把
  `source_record`/`resolution` 回填契约层指针（找不到提案副本时由 sync 传递）。
- 所有 submit/import/archive/update/renumber/cleanup/migrate/reconcile 写 `mfp.moved`
  ledger（mover_role/source_project/mfp_id/action/target_project/target_dir/status/at/
  dedupe_key）。

## 6. 清理与生产项目升级

- 生产 contract 误创建 MFP：`mf improve cleanup --project-dir <contract>`（默认
  dry-run）。`--apply` 需 `--authorized-by` 与 `--reason`；skeleton 仅
  `--discard-empty` 删除，非空包必须 `--move-to-drafts`（重编号并写 `original_id`）。
  `--move-to-drafts` 的 drafts 只写契约字段（含重编号映射与 `inbox_ref`），完整实施包
  保留在全局 `inbox/<project_id>/` 传递层副本；不向契约/提案层新写
  problem/context/testing_plan/rollback/lifecycle/digest。
- 生产项目本地队列 `.meta-flow/improvements/` 由**生产 maintainer**负责只读检查后
  逐项 `mf improve submit <MFP>`（补交）或移除草稿；升级/doctor 只报告，不自动删除。
- meta-flow 源码实施层的 shard/重复/索引由**meta maintainer**负责
  （`mf dev improve migrate-shards`/`reconcile`，默认 dry-run）。
- `mf upgrade --dry-run`/`mf upgrade` 与 `mf doctor` 对 production contract 的
  `improvements/MFP-*.yaml` 给出清理命令提示（不自动删除/迁移）。
- 迁移/清理失败保留原文件；未知/冲突 fail-closed；不静默覆盖。

## 7. 存量兼容

- 旧提案包带 `status`/`classification`/`resolution`/`lifecycle` 按只读兼容处理：
  validate 不报错，`_content_digest` 剔除易变字段用于同内容判断。
- 旧 TASK/模板/安全卡缺新字段不视为错误；新卡按模板填写。
- 不删除、不改写历史 MFP/证据；跨层导入/编号冲突由 maintainer 处理。

## 8. 常用命令

```bash
mf improve new --title "..."                 # 提案草稿（provider: manager）
mf improve validate <MFP>                    # 分层校验（契约层/inbox 自动选择）
mf improve submit <MFP>                      # → 全局 inbox/<project_id>/（完整快照）
mf improve triage <MFP> --decision accepted --next-step design
mf dev improve import <project>/<MFP> --kind requirement
mf dev improve list --scope inbox            # 可发现 shard 未归类条目（_layout=shard）
mf dev improve migrate-inbox [--apply --authorized-by user --reason "..."]
mf dev improve migrate-shards --source <meta-flow-source> [--apply ...]
mf dev improve reconcile [--apply --authorized-by user --reason "..."]
mf dev improve archive <project>/<MFP>
mf dev improve index --rebuild
mf improve cleanup --project-dir <contract> [--move-to-drafts|--discard-empty] [--apply ...]
mf improve sync --project-dir <production>    # 归档 resolution → state.json
```

MFP 验收标准由提出者写定，maintainer 不得改写；maintainer 只负责分类、实施与归档。

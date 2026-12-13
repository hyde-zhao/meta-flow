# Meta Flow Improvements（实施队列层）

本目录是 **meta-flow 源码/交付库的 MFP 实施队列**，不是提案真相。

## 两层目录

| 层 | 路径 | 角色 |
|---|---|---|
| 提案/登记 | 业务项目的 `<project>-contract/improvements/`（meta-flow 自身为 `meta-flow-contract/improvements/`） | MFP 提案、验收标准、`inbox_ref` |
| 实施队列 | 本目录 `meta-flow/improvements/` | maintainer 的 `inbox/open/closed/records` |

- 提案层回答“为什么提、验收什么”；本目录回答“怎么实施、对应哪个 BUG/REQ/CHG”。
- 源码 `BUG/REQ/CHG` 记录只放本目录 `records/`，不放契约库。
- 生产项目不需要、也不建议 clone `meta-flow-contract`；每个项目使用自己的 `<project>-contract`，MFP 通过全局 inbox 传递。

## 目录

```text
improvements/
├── inbox/MFP-*.yaml    # 从全局 inbox 导入的原始 MFP（必须扁平，禁止 project 子目录）
├── open/               # 已分类、尚未实现；meta-flow 源码会话在这里工作
├── closed/             # 已实现/已验证/关闭的 MFP
└── records/            # 对应 meta-flow 的 BUG / REQ / CHG 记录
```

## 传递流程

```text
业务项目 contract/improvements/（或 meta-flow-contract/improvements/）
  → mf improve submit → ~/.meta-flow/improvements/inbox/<project-id>/
  → maintainer: mf dev improve import <project-id>/MFP-xxxx
  → 本目录 inbox/ → 分类 → open/ 或 records/
  → 实施/测试 → closed/
  → maintainer: mf dev improve archive → archive/（index 由 lifecycle 派生）
```

- 跨机器：把已脱敏 MFP YAML 复制到目标机全局 inbox，再 `mf dev improve import`；不 clone 生产项目 contract。
- 团队集中收集：建独立 MFP inbox 仓/制品库，不要用 `meta-flow-contract` 承担跨项目 inbox。

## 1.3.5 生命周期与命名空间

| 项目形态 | `new` | `validate/submit` 查找 | ID |
|---|---|---|---|
| meta-flow / standalone 安装 | contract `improvements/` 或 `.meta-flow/improvements/`（`--local`） | contract → local | `MFP-<seq>` |
| 多子项目 production 工作区 | 全局 `~/.meta-flow/improvements/drafts/<project_id>/` | drafts → inbox（兼容 local） | `MFP-<project_id>-<seq>`（project_id 原样保留，允许连字符） |

- 生产 contract 不再接收新 MFP 正文；`MFP-<seq>` 在生产项目 create/validate/import 阶段拒绝。
- `submit` 校验后写 `~/.meta-flow/improvements/inbox/<project_id>/`，保留 draft；`digest` 基于剔除
  status/lifecycle/移动元数据后的内容。
- `import` 同 ID 同 digest 为 no-op；同 ID 不同来源/内容默认拒绝；`--renumber` 写
  `original_id/source_project/renumbered_at/renumber_reason`，绝不覆盖。
- `lifecycle`（可选）记录 `dedupe_key/consumed_by/consumed_at/consumed_path/lifecycle_status`；
  `import` 与 `archive` 共享消费标记，重复执行幂等。
- 所有 submit/import/archive/update/renumber/cleanup 写 ledger `mfp.moved`
  （mover_role/source_project/mfp_id/action/target_project/target_dir/status/at/dedupe_key）。

## 1.3.6 字段分层与 inbox 布局治理

### 字段分层（MFP-0009）

- 契约/提案层（业务 contract、生产 `drafts/`、`.meta-flow/improvements/`）只存契约字段：
  `id/title/source/priority/acceptance/category` + `inbox_ref`/`source_record`/
  `resolution` 指针映射 + triage/重编号审计；**不写** `problem/context/testing_plan/
  rollback/privacy` 等实施细节，也不写 `status/lifecycle/classification/digest/
  submitted_at/imported_from/archive_ref` 等实施状态。
- 全局 inbox 保存**完整传输快照**（提案字段 + 实施细节 + 实施状态）；契约层在
  submit 后只回写契约字段 + `inbox_ref`（指针），不写实施细节。
- 实施层（源码 `improvements/`）保存完整包；实施后把 `source_record`/`resolution`
  回填契约层指针（无提案副本时由 `mf improve sync` 写生产 `state.json`）。
- `mf improve triage` 只写评估记录（triage/target），不向提案层写
  status/lifecycle/digest；存量包带实施字段按只读兼容处理（validate 不报错）。

### inbox 布局与迁移（MFP-0147）

- 全局 inbox 现行布局：`~/.meta-flow/improvements/inbox/<project_id>/`。
- 历史平铺 `inbox/MFP-<project>-<seq>.yaml` 只读兼容；迁移命令：

```bash
mf dev improve migrate-inbox                # 默认 dry-run
mf dev improve migrate-inbox --apply --authorized-by user --reason "<原因>"
```

- 同 ID 目标已存在且同内容按 dedupe 合并；不同内容/无法判定 project_id 冲突报告，
  不覆盖、不部分写入。`--apply` 仅 maintainer，需授权 + ledger。
- **源码仓 inbox 必须扁平** `improvements/inbox/MFP-*.yaml`，禁止 `<project_id>/`
  子目录；新导入写扁平。历史 shard 子目录视为未归类条目：
  - `mf dev improve list --scope inbox` 用 `_layout=shard` 标记；
  - `mf upgrade`/`mf doctor` 报告数量与迁移命令；
  - `mf dev improve reconcile` 报告 `inbox_shards`；
  - 迁移用 `mf dev improve migrate-shards`（默认 dry-run；`--apply` 仅 maintainer，
    需 `--authorized-by` + `--reason`，写 `mfp.moved`）。同 ID 同内容 dedupe、
    不同内容/层级非法/symlink/文件名与 id 不一致冲突不覆盖。
- 归档不变量（A6）：迁移/对账不改变已归档 MFP 的 ID/digest/lifecycle；归档文件只读
  派生 `archived-legacy`，不补齐、不重写；迁移只动 inbox shard 副本。
- 生产项目升级：`mf upgrade --dry-run`/`mf upgrade` 与 `mf doctor` 会对 production
  contract `improvements/MFP-*.yaml` 给出 `mf improve cleanup --move-to-drafts`
  提示；同时报告生产子项目 `.meta-flow/improvements/` 本地队列（生产 maintainer
  负责）与源码 inbox shard（meta maintainer 负责）。清理/迁移默认 dry-run，
  `--apply` 需用户授权与 reason，升级不自动删除/迁移任何 MFP。

## 误创建清理与 source 对账

```bash
# 生产 contract 误创建 MFP：默认 dry-run；--apply 需用户授权 + ledger
mf improve cleanup --project-dir <production-contract> --dry-run
mf improve cleanup --project-dir <production-contract> --apply \
  --discard-empty --move-to-drafts --authorized-by user --reason "<原因>"

# meta-flow source 重复/消费标记/index 漂移：默认 dry-run
mf dev improve reconcile --source <meta-flow-source> --dry-run
mf dev improve reconcile --source <meta-flow-source> --apply \
  --authorized-by user --reason "<原因>"

# 全局 inbox 历史平铺 shard 迁移：默认 dry-run
mf dev improve migrate-inbox --project-dir <workspace-or-contract> --dry-run

# 源码 inbox shard 子目录 → 扁平迁移：默认 dry-run
mf dev improve migrate-shards --source <meta-flow-source> --dry-run
mf dev improve migrate-shards --source <meta-flow-source> --apply \
  --authorized-by user --reason "<原因>"

# archive index 由 lifecycle 派生（不手工改 index）
mf dev improve index --rebuild
```

- `--discard-empty` 仅删除 skeleton（problem/context/acceptance/testing_plan 全空）；
- 非空包必须 `--move-to-drafts`（重命名/重编号并写 `original_id`）；drafts 只写契约
  字段（含重编号映射与 `inbox_ref`），完整实施包保留在全局 `inbox/<project_id>/`
  传递层副本，不向契约/提案层新写 problem/context/testing_plan/rollback/lifecycle/digest；
- 失败保留原文件，不部分写入；未知/冲突 fail-closed。


## 分类建议

| 情况 | 记录 | 处理 |
|---|---|---|
| 现有行为错误 | `BUG-*` | 已实现则记录版本/commit 并关闭 MFP；未实现则修复 |
| 新增能力 | `REQ-*` | 已实现则记录对应版本；未实现则进入 open |
| 改变现有行为/模板兼容性 | `CHG-*` | 已实现则记录变更；未实现则进入 open |

## 命令

```bash
mf dev improve list --scope open
mf dev improve import <project>/MFP-0001 --kind bug
mf dev improve import <project>/MFP-0001 --kind requirement --already-implemented --version 1.0.0 --commit abc123
mf dev improve update MFP-0001 --status verified --version 1.0.1 --commit def456 --note "tests passed"
```

- 已实现的 MFP：直接记录 `BUG/REQ/CHG`，MFP 移入 `closed/`。
- 未实现的 MFP：完整包留在 `open/`，由 meta-flow 源码会话按 MFP 的上下文和验收标准实施。
- 验收标准由 MFP 提出者写定，maintainer 不得改写。

完整规则见 `meta-flow-contract/standards/IMPROVEMENTS.md`。

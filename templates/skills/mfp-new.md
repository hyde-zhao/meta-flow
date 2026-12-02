---
name: mfp-new
roles: [manager, worker]
trigger: 新建 MFP 前的粒度/去重/合并检查（ROLE-R21）
inputs: [MFP 标题/主题, 现有活跃 MFP 列表]
outputs: 决策：新建 / 扩展现有 / 合并
read: [improvements/]
write: [improvements/]
budget: 按角色预算
---

# SKILL mfp-new（MFP 新建检查）

> 适用角色: manager / worker
> 触发: 新建 MFP 前
> 输出: 新建 / 扩展 / 合并决策

## 步骤

1. `mf improve list --active`：列出现有活跃 MFP
2. 对照标题/主题检查重叠（或调用 `dedup_check(project, title)`）
3. **合并条件**：同一主题/机制/验收范围 → `mf improve update <existing-id>` 扩展已有 MFP，不新建
4. **拆分条件**：不同根因/处理路径/负责人/验收范围 → 可新建
5. **不可拆分**：角色差异/文件差异/症状差异 ≠ 拆分理由；改用 `context.affected` 覆盖多角色/多文件
6. 决定新建时：`mf improve new --title "..." --problem "..."`
7. 提交前再次确认：`mf improve list --active`，无重复/可合并后再 `mf improve submit`

## 门禁

- 至少搜索一次现有 MFP（步骤 1）；跳过去重检查的新建会被 manager 评审拒绝。
- 单 MFP 可覆盖多角色/多文件（`context.affected`），不必拆分。
- 无法判断是否重复时写进 MFP 的 `context.scenario` 并上报 manager 裁决。

## 失败/升级

- 现有 MFP 状态不明 → 读 MFP `status` 字段再决策。
- 合并后仍有歧义 → 在 MFP 注明合并关系并由 manager 评审。
- 下一责任: manager（评审新建或扩展决策）。

## 证据

- `mf improve list --active` 输出截图/日志；新建/扩展的 MFP ID 写进 handoff。

## 反模式

- 未搜索直接新建导致重复 MFP；按角色/文件/症状机械拆分；忽略 context.affected 字段。

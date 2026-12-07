# UPGRADE 1.3.2 — 发布版升级指南（1.3.1 → 1.3.2）

> 本文件随发布交付，是 `docs/UPGRADE-1.3.2.md` 的发布版摘要；完整语义、
> 错误示例与失败恢复步骤以 `docs/UPGRADE-1.3.2.md` 为准。
> 状态：1.3.2 发布候选；freeze、preflight、真实 1.3.1→1.3.2 升级 smoke、
> annotated tag 与 push 由 maintainer 在用户显式授权后执行，本文不构成已发布
> 声明。

## 1. 升级步骤

1. `mf dev install --yes`：刷新全局工具；随后 `mf bootstrap`（如需强制刷新
   全局模板用 `--force`）会依据 `template-state.yaml` 缺失的 agents/claude/
   workspace 状态树识别旧库并执行一次性模板迁移（覆盖前写 `.bak`）。
2. 对项目根、contract、`<workspace>/.meta-flow/maintainer`（存在安装记录时）
   与每个注册子项目执行 `mf upgrade --dry-run`，检查：
   - `plan.global.updated` / `plan.global.backups`：受管旧模板将刷新并写 `.bak`；
   - `plan.global.legacy_agent_templates`：历史 `templates/agents/*.md` 将备份
     `.bak` 后清理；
   - `plan.global.custom_skipped`：自定义模板不覆盖，实际执行写 `.new`；
   - `plan.workspace`：workspace 身份（含 `project_kind`）回填；
   - `plan.claude.managed_role`：maintainer 目录必须是 `maintainer`。
3. 执行实际 `mf upgrade`（必要时 `--force` 刷新项目安装镜像）。
4. `mf doctor --global`、`mf doctor --path <根/子项目>`、`mf skill validate`。
5. 连续两次 `mf upgrade --dry-run`，`plan.mutations` 应为 0（幂等）。
6. 角色切换与外部授权（用户终端）：`mf role --as maintainer --reason "发布"`；
   `mf maintainer authorize-external --action release|"git push"|"git tag" --reason "发布"`。
7. `mf release freeze --version 1.3.2 --task R3-P4-T045` →
   `mf release preflight --version 1.3.2 --source-dir <交付库>`；通过后
   创建/推送 annotated tag `v1.3.2` →
   `mf release check --version 1.3.2 --require-tag`。顺序不得颠倒：
   preflight 依赖 freeze 生成的发布清单。
8. 发布 smoke 使用 `docs/templates/RELEASE-SMOKE-1.3.2.md`，引用真实 workspace
   路径、命令、退出码与 preflight 记录路径/digest。

## 2. preflight 失败记录恢复（MFP-0126 R3）

```text
mf release preflight --reset --version 1.3.2 --reason "<重置原因>"
```

- 仅删除失败/无法解析的 preflight 记录并写 ledger `release.preflight.reset`
  （含版本、路径、原因、角色与旧记录错误摘要）；
- 不改变 `release/RELEASE-1.3.2.yaml`、`state/current.json`、git tag 或其他
  发布门禁；重置后必须重新运行 preflight；
- 通过状态的记录不允许 reset（直接重跑 preflight）；
- 记录不是防篡改安全边界。

## 3. 记录边界声明（MFP-0126 R2，manager 接受）

preflight 记录是“发布状态新鲜度/防误操作门”，**不是防篡改安全边界**：
信任边界为同一 OS 用户；固定路径、`manifest_digest`、`tool_version` 与 24h
过期只防“旧记录复用/清单变更后复用”，不防伪造。CLI 是唯一发布入口且默认
`require_preflight=True`；`release_check`/`release_freeze` API 默认 `False`
属内部语义，调用方自行承担门禁责任。HMAC/密钥锚、记录纳入发布清单附件等
硬化项留 R4 评估，1.3.2 不实现。

## 4. 记录模式迁移口径（MFP-0127）

- 新 BUG：`mf bug add` 写入 `triage: pending`；记录 ≠ 排期 ≠ 实施。
- 旧 BUG（无 `triage` 字段）：按 `status` + `fix_task` 只读推导
  （`(derived)`），**不批量写回**；首次 `--fixes` 关联时补写
  `triage` + `triage_decided_by: legacy-derived` 并写 ledger/warning。
- 建卡门禁：`mf task create --fixes` 与 `mf bug fix --task`（external）
  要求 `scheduled`/`implementing`；pending/deferred/rejected 拒绝。
- 需要修复时先 `mf bug triage <id> --decision fix --target <v/R> --reason ...`。
- 回滚：删除 triage 字段或回退代码即恢复旧行为；任务/ledger 审计保留。

## 5. 后台 worker 共享 checkout 风险（MFP-0122）

- worker 安装/升级写入项目级 `.claude/settings.json` 的
  `worktree.bgIsolation=none`（已有值不覆盖、非法配置 fail-closed、卸载条件
  移除）；仅影响后台会话的 worktree 隔离要求，不放宽任务租约、`allowed_paths`
  或外部动作 guard。
- 后台 worker 在交付库共享 checkout 执行：并行任务能看到彼此未提交文件，
  提交快照/diff 可能互相污染（MFP-0011，P5）；1.3.2 以写域不重叠 +
  `mf task graph` 冲突检查 + 派发卡约束缓解，残余风险由 manager 接受。
- 恢复/续跑必须开全新 CLI 会话；不得用 `claude --resume`/`--fork-session`
  冒充 worker（角色锚点按 session 判定）。
- 宿主升级后复核 `worktree.bgIsolation` 键名/语义；EnterWorktree 方案留
  1.3.3+。

## 6. production 交付库版本源（MFP-0119）

`delivery.yaml` 可选：

```yaml
version_sources:
  pyproject: pyproject.toml            # 相对交付库根；false 关闭
  source: script/ptm_team/__init__.py  # 相对交付库根；false 关闭
```

key 缺失 = 默认路径（不是关闭）；绝对路径与 `..` 拒绝；未传 `--source-dir`
时按 release task → workspace 注册表（唯一/cwd；多候选 fail-closed）→ 旧名称
回退解析。完整表格与错误示例见 `docs/UPGRADE-1.3.2.md` §6.2。

## 7. 回滚

- 全局模板：用同目录 `.bak` 恢复；项目安装镜像：恢复 `.bak`/受管块与
  `.meta-flow/install.yaml` 备份；contract 内容不因 upgrade 被覆盖。
- 回滚不影响已推送的 commit/tag（远端操作由 maintainer 在用户授权下单独处理，
  不得 force push）。
- 回滚后重跑 `mf doctor --global`、`mf doctor --path`、`mf skill validate`，
  并连续两次 `mf upgrade --dry-run` 确认 `plan.mutations=0`。

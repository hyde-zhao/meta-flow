# UPGRADE 1.3.2 — 升级路径与全局模板刷新

**状态**：随 1.3.2 交付；对应任务 R3-P4-T026（升级路径/全局模板刷新，
MFP-0111/0115、BUG-0045）与 R3-P4-T028（发布/升级 preflight，MFP-0118）；
push guard 授权 tag 与 shell 解析（MFP-0113/0114，T024）见发布说明。本文说明
升级语义、`.bak`/`.new` 行为、发布 preflight 与迁移步骤；发布任务执行
（版本号/tag/push）仍需按发布清单与用户授权进行。

## 1. 全局 agents/CLAUDE 刷新

`mf dev install --yes`、`mf upgrade`、`mf bootstrap` 都会刷新
`~/.meta-flow/agents/*.md`、`~/.meta-flow/templates/CLAUDE.*.md` 与
`~/.meta-flow/templates/workspace/CLAUDE.md` 到当前工具版本。刷新由
`template-state.yaml` 记录工具写入摘要，按以下规则处理：

| 场景 | 行为 |
|---|---|
| 文件缺失 | 创建为当前版本 |
| 内容与当前模板一致 | 不变（`unchanged`） |
| 工具写入后未修改（旧版） | 覆盖前写 `.bak`，更新为当前版本 |
| 检测到自定义修改 | **不覆盖**；写同目录 `.new` 侧车并在 upgrade 输出/doctor 报告 |
| 从 ≤1.3.1 升级（manifest `tool_version` 与当前版本不一致，**或缺少 `template-state.yaml` 的 agents/claude/workspace 树记录**） | 旧工具没有模板状态；即使旧版 `mf dev install` 已先把 manifest 版本改写为新版本，缺失三树状态同样触发一次性迁移：受管模板按强制语义刷新，覆盖前写 `.bak`（见 §5） |
| `mf bootstrap --force` | 显式强制覆盖全部模板，覆盖前写 `.bak` |

`mf doctor --global` 与 `mf doctor` 现在会比较全局受管模板与当前工具版本：
模板缺失、内容不一致或 manifest `tool_version` 不一致时输出 warning，不再静默 OK。
自定义模板保留时会持续 warning，直到合并/删除 `.new` 或显式强制刷新。

补充：安装镜像读取全局 agent 模板时优先 `templates/agents/*.md`（历史覆盖位置），
其次 `agents/*.md`；两者都没有时使用包内模板。

## 2. reviewer 等辅助 agents 随 upgrade 升级

- `install_worker` 的安装记录 `agents` 现在写入 `[worker, reviewer]`。
- `mf upgrade` 按“安装记录声明的 agents + 角色随装辅助 agent”升级；旧版
  `agents: [worker]` 的记录会自动补升 `reviewer`，并把实际升级清单写回
  `install.yaml.agents` 与 `files`。
- 不再需要额外执行 `mf install worker --force` 升级 reviewer。

## 3. maintainer 独立安装目录

- `role: maintainer` 的安装目录（如 `<root>/.meta-flow/maintainer`）执行
  `mf upgrade` 时使用 `MAINTAINER_CLAUDE` 渲染 CLAUDE.md 受管块，不再落入
  worker 分支；结果与 `mf install claude --agent maintainer` 等价。
- `mf upgrade --dry-run` 的计划包含 `claude.managed_role=maintainer` 与模板
  digest，可直接核对不会写入 worker 模板。
- 项目身份 `project_id/project_kind` 缺失/pending 时，upgrade 用 workspace/
  contract 身份回填（不覆盖显式值）。

## 4. workspace project_kind 回填

旧版 `.meta-flow/workspace.yaml` 可能只有 `project_id` 而没有 `project_kind`，
导致 `mf doctor --path` 持续输出“workspace 安装记录缺少 project_kind”。
`mf upgrade` 现在会：

1. 单独回填安装记录缺失的 `project_kind`（不再只在 project_id 缺失时整组回填）；
2. 读取 `.meta-flow/workspace.yaml`，缺失 `project_id/project_kind` 时用身份推导值
   显式回填，保留其他字段与用户显式值；
3. `mf upgrade --dry-run` 在 `plan.workspace` 中报告将回填的字段，dry-run 不写文件。

回填后 `mf doctor` 不再输出该 warning。

## 5. 从 1.3.1 及更早版本迁移

1. 在源码目录执行 `mf dev install --yes`。该命令先刷新全局工具；若由旧版 mf
   执行，manifest 版本可能被提前改写为新版本，但随后新 mf 的 bootstrap/upgrade
   会依据 `template-state.yaml` 缺失的 agents/claude/workspace 树记录识别旧库，
   刷新全局 agents/CLAUDE 并写 `.bak`（迁移检测不只看 manifest 版本）。
2. 对项目根/contract/子项目逐个执行 `mf upgrade --dry-run`，检查：
   - `plan.global.updated`：受管旧模板将被刷新；实际执行 `mf upgrade` 时输出
     `backup: <路径>.bak`（`.bak` 为旧内容，dry-run 不写备份）；
   - `plan.global.custom_skipped`：自定义全局模板将不被覆盖；实际执行时写
     `.new` 并输出 warning，审阅 `.new` 后手工合并或删除；
   - `plan.workspace`：workspace 身份回填；
   - `plan.claude.managed_role`：maintainer 目录必须是 `maintainer`。
3. 执行实际 `mf upgrade`（必要时 `--force` 刷新项目安装镜像）。
4. 运行 `mf doctor --global` 与 `mf doctor --path <根/子项目>`，确认无漂移 warning。
5. 连续执行两次 `mf upgrade --dry-run`，`plan.mutations` 应为 0（幂等）。

> 一次性迁移说明：1.3.1 及以前没有记录全局模板状态，无法区分“未定制的旧版”与
> “曾手工修改的全局模板”。升级到 1.3.2 时受管模板会备份为 `.bak` 后刷新；如果
> 曾手工修改过全局模板，请从对应 `.bak` 恢复并重新应用。1.3.2 之后由状态文件
> 跟踪，自定义内容不会再被升级覆盖。
>
> 迁移检测同时检查模板状态树：即使 manifest `tool_version` 已与当前版本一致
> （旧版 mf 执行 `dev install` 会提前改写），只要 `template-state.yaml` 缺少
> agents/claude/workspace 任一树记录，仍会触发上述一次性迁移。

## 6. 发布/升级 preflight（MFP-0118）

`mf release preflight --version <v> --source-dir <交付库>` 是 1.3.2 新增的
发布/升级固定清单。它要求：

- 调用者角色为 **maintainer**（manager/worker 会被拒绝并提示
  `mf role --as maintainer`）；
- workspace 根存在 `release` / `git push` / `git tag` 三项用户外部授权
  （短时有效；缺失时提示 `mf maintainer authorize-external`）；
- 全局工具/agents/CLAUDE 模板与当前版本一致（漂移提示 `mf bootstrap --force`）；
- 根安装、contract 安装与所有注册子项目 `install.yaml` 的
  `tool_version/template_version` 与当前一致，且 `mf upgrade --dry-run`
  的 `plan.mutations=0`；
- `mf doctor` 与 `mf skill validate` 无错误；
- 交付库版本单源（pyproject/源码常量/RELEASE-NOTES/delivery.yaml）与
  `release/RELEASE-<v>.yaml` 一致；
- push guard 探针：已授权的 annotated tag/管道 push 可放行，
  未授权 tag push 与 `--all`/`--mirror` 等非法 push 被拒绝。

preflight 结果写入 `<workspace>/.meta-flow/release-preflight/<v>.yaml`
（24 小时有效，含 manifest digest 与 tool 版本）。`mf release check` 默认
要求该记录存在且未过期；记录缺失、失败、过期或 manifest 在 preflight 后
变更时 fail-closed。已存在**失败** preflight 记录时，`mf release freeze`
也会拒绝，直到修复后重新运行 preflight。

### 6.1 修复顺序

1. `mf dev install --yes`：刷新全局 mf 工具到源码 HEAD（含安装后自检）。
2. `mf bootstrap --force`：强制刷新全局 agents/CLAUDE 模板（覆盖前写 `.bak`）。
3. 对项目根、contract 与每个注册子项目执行
   `mf upgrade --project-dir <路径>`；先 `--dry-run` 确认
   `plan.mutations=0`，再实际执行。
4. `mf doctor --global`、`mf doctor --path <项目根>`、`mf doctor --path <子项目>` 与
   `mf skill validate --project-dir <项目根>` 全部通过。
5. 用户在终端切换角色并授权：
   `mf role --as maintainer --reason "发布"`；
   `mf maintainer authorize-external --action release|"git push"|"git tag" --reason "发布"`。
6. 需要冻结时先 `mf release freeze --version <v> --task <release-task>`，
   再运行 `mf release preflight --version <v> --source-dir <交付库>`；
   preflight 通过后再创建/推送 annotated tag 并执行
   `mf release check --version <v> --source-dir <交付库> --require-tag`。
7. 发布 smoke 证据使用 `docs/templates/RELEASE-SMOKE-1.3.2.md` 模板，
   必须引用真实 workspace 路径、命令、退出码与 preflight 记录路径/digest。

preflight 只做增量检查与文档，不降低 `mf release freeze/check` 的既有
阶段门、版本单源与 tag 门禁。

## 7. 回滚

- 全局模板：用同目录 `.bak` 覆盖回旧内容（或 `git` 恢复自定义副本）。
- 项目安装镜像：恢复 `.claude/agents/*.md.bak`、`CLAUDE.md` 受管块与
  `.meta-flow/install.yaml` 备份；contract 内容不因 upgrade 被覆盖（BUG-0015）。
- 无数据迁移；本版本只改安装/升级路径与元数据回填。
- 回滚后重新运行 `mf doctor --global`、`mf doctor --path <根/子项目>` 与
  `mf skill validate`，并连续两次 `mf upgrade --dry-run` 确认 `plan.mutations=0`。
- 回滚只影响本地/项目安装面；**不会**回退远端已推送的 commit/tag（远端操作需
  maintainer 在用户授权下单独处理，且不得 force push）。

## 8. 已知风险与边界

1. **preflight 覆盖范围**：只校验门禁、版本单源、模板/安装一致性与 push guard
   探针；不覆盖远端服务器侧分支保护/远端 hook，也不判定发布内容语义正确性。
   这些仍由用户发布门与独立评审承担。
2. **一次性迁移的不可判定性**：1.3.1 及更早没有全局模板状态记录，无法区分
   “未定制的旧版”与“曾手工修改的全局模板”。升级时受管模板会先备份为 `.bak`
   再刷新；如曾定制全局模板，请从 `.bak` 恢复并重新应用（1.3.2 之后由状态文件
   跟踪，自定义内容不再被覆盖）。
3. **授权时效与范围**：外部动作授权短时有效（默认 10 分钟，`--ttl-minutes`
   1..120），过期需在用户终端重新授权；授权不放大普通分支限制（仍限当前分支、
   动态 ref 与多 refspec 仍拒绝），也不覆盖 tag 删除/`--all`/`--mirror`/
   `--tags`/`--follow-tags`。
4. **push guard 解析为启发式**：无法安全解析的复杂 shell（变量展开、嵌套
   shell、进程替换、动态 ref）保守拒绝（fail-closed），可能误拒合法命令；
   遇到误拒时改用简单、可静态解析的命令分段执行，不要尝试绕过 guard。
5. **preflight 记录时效**：记录写入 `<workspace>/.meta-flow/release-preflight/<v>.yaml`，
   24 小时有效且含 manifest digest；manifest 在 preflight 后变更、记录过期或
   失败都会使 `mf release check` fail-closed，需修复后重新运行 preflight。
6. **未完成的发布动作**：本文与 1.3.2 发布说明均不构成已发布声明；freeze、
   preflight、真实 1.3.1→1.3.2 升级 smoke、annotated tag、push 与终审由
   maintainer/manager 按发布步骤表在用户授权后执行。
7. **既有安全硬化不变**：branch guard/外部动作绕过（BUG-0026、BUG-0019/0020）
   与 REQ-0014/0022 保留到 R4 安全阶段，1.3.2 不降低也不新增相关承诺。

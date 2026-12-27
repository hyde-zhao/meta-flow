# UPGRADE 1.3.2 — 升级路径与全局模板刷新

**状态**：随 1.3.2 交付；对应任务 R3-P4-T026（升级路径/全局模板刷新，
MFP-0111/0115、BUG-0045）、R3-P4-T028（发布/升级 preflight，MFP-0118）、
R3-P4-T041（历史 `templates/agents` 优先级/迁移，MFP-0125）与 R3-P4-T045
（1.3.2 发布/升级文档与版本准备）；push guard 授权 tag 与 shell 解析
（MFP-0113/0114，T024）见发布说明。本文说明升级语义、`.bak`/`.new` 行为、
发布 preflight 与迁移步骤；发布任务执行（版本号/tag/push）仍需按发布清单与
用户授权进行。发布版精炼指南见 `release/UPGRADE-1.3.2.md`。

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

**MFP-0125：历史 `templates/agents/*.md` 覆盖位置。** 1.3.2 起安装镜像读取
agent 模板时**优先 `agents/*.md`（当前受管位置）**，仅当前文件缺失时才回退到
历史位置 `templates/agents/*.md`，最后才使用包内模板。`mf bootstrap`/`mf upgrade`/
`mf dev install` 会迁移受管 agent 的历史文件：先把旧内容备份为
`templates/agents/<name>.md.bak`（若 `.bak` 已存在且内容不同则递增为
`.bak.1`、`.bak.2`……），再删除历史位置文件，避免旧内容继续遮蔽已刷新的
`agents/*.md`。迁移结果在 `mf upgrade --dry-run` 计划的
`plan.global.legacy_agent_templates`（`path/backup/action`）与
`plan.global.backups` 中报告；实际执行时同一备份也会出现在 `backup:` 输出。
无历史文件时行为不变；该迁移不改变 §1 表格中的一次性模板刷新语义。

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
   - `plan.global.legacy_agent_templates`：历史 `templates/agents/*.md` 将被
     备份并清理（见 §1）；dry-run 不写文件，实际执行后该路径不再存在，
     旧内容在对应 `.bak`；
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
- 根安装、contract 安装、`<workspace>/.meta-flow/maintainer`（存在
  `install.yaml` 时）与所有注册子项目 `install.yaml` 的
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
也会拒绝。按是否已有清单选择 §6.3 的恢复步骤。

**记录边界（MFP-0126 R2）**：preflight 记录是“发布状态新鲜度/防误操作门”，
**不是防篡改安全边界**。信任边界为**同一 OS 用户**：同一用户既能修改
contract/发布清单/ledger，也能修改本地记录；在无密钥锚的签名方案下，
工具不承诺防同用户伪造。现有完整性手段仅防止“旧记录复用”（固定路径、
`manifest_digest`、`tool_version`、24h 过期）。CLI 是唯一发布入口且默认
`require_preflight=True`；`release_check`/`release_freeze` API 默认
`require_preflight=False` 属内部语义（preflight 内部调用避免循环），
调用方自行负责门禁，不承诺“API 默认安全”。HMAC/密钥锚、记录纳入发布
清单附件等硬化项留 R4 评估，1.3.2 不实现。

### 6.1 修复顺序

1. `mf dev install --yes`：刷新全局 mf 工具到源码 HEAD（含安装后自检）。
2. `mf bootstrap --force`：强制刷新全局 agents/CLAUDE 模板（覆盖前写 `.bak`）。
3. 对项目根、contract、`<workspace>/.meta-flow/maintainer`（存在安装记录时）
   与每个注册子项目执行 `mf upgrade --project-dir <路径>`；先 `--dry-run`
   确认 `plan.mutations=0`，再实际执行。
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

preflight 非 JSON 输出只对**失败项**打印修复命令；“修复顺序”按本节
1→6 固定排序（dev install → bootstrap → upgrade（根/contract/maintainer/
子项目）→ doctor/skill validate → 角色/授权 → preflight），与发布 smoke
模板一致。通过项不打印修复命令，避免把已满足步骤误当成待修项。

preflight 只做增量检查与文档，不降低 `mf release freeze/check` 的既有
阶段门、版本单源与 tag 门禁。

### 6.2 production 交付库版本源配置（MFP-0119）

meta-flow 自身布局以外的 production 交付库（如 ptm-team、ptm-atomic）可在
`delivery.yaml` 声明版本源；`--source-dir` 也可不传，由工具解析：

```yaml
version_sources:
  pyproject: pyproject.toml            # 相对交付库根目录；false 关闭该项
  source: script/ptm_team/__init__.py  # 相对交付库根目录；false 关闭该项
```

缺省/部分配置语义（key 缺失 = 默认路径，不是关闭）：

| 配置 | `pyproject` 检查 | `source` 检查 |
|---|---|---|
| 无 `version_sources` 块 | 默认 `pyproject.toml` | 默认 `src/meta_flow/__init__.py` |
| `version_sources: {}` | 默认 | 默认 |
| 只写 `pyproject` | 指定路径 | 默认 |
| 只写 `source` | 默认 | 指定路径 |
| `pyproject: false` | SKIP（`detail` 说明关闭） | 按上 |
| `source: false` | 按上 | SKIP；tag 内源码检查同步 SKIP |

- 路径基准是交付库根目录，只接受相对路径；绝对路径、`..` 越界、非字符串
  （除 `false`）按配置错误失败并给出修正提示。
- 显式路径缺失/无法解析 → 失败，`detail` 指出 `version_sources.<key>` 与
  路径，修复提示“修正 delivery.yaml 路径或设为 false（并在发布说明记录理由）”。
- `source` 仍按 `__version__ = "..."` 解析；`pyproject` 用 tomllib 读
  `[project].version`。tag 内读取**同一配置路径**，关闭项同步 SKIP。
- 包版本与项目交付版本分离：production 项目可保持 `pyproject` 包版本
  （如 0.1.0）不动，`source` 指向项目版本常量或设为 `false`，项目版本由
  `delivery.yaml.version`、`RELEASE-NOTES.md` 与发布清单承载；关闭项须在
  发布说明记录理由。
- `release freeze`/`release check`/`release preflight` 共用同一版本源解析
  （`delivery_version_checks`）与目录解析，一处生效。

**交付源码目录解析优先级（MFP-0119 §3.1B）**

1. 显式 `--source-dir`（最高优先）；
2. release task 绑定：`mf release freeze --task <T>` 用任务卡的 `project_dir`；
   `mf release check` 从发布清单 `release_task` 查任务卡 `project_dir`，
   仅有 `delivery` 时按 workspace 注册表 id 匹配；
3. workspace 注册表：筛选同时存在 `pyproject.toml` 与 `delivery.yaml` 的
   注册子项目；唯一候选直接使用，cwd 在候选中时使用 cwd；多个候选
   fail-closed 并列出候选，提示用 `--source-dir`；
4. 旧名称约定回退：无可用注册候选时使用当前目录或
   `<contract 名去 -contract>` 同级目录（老工作区兼容）。

错误示例：

```text
$ mf release check --version 0.0.4
错误: workspace 注册了多个可用交付库，无法唯一确定源码目录：
  - /home/user/projects/ptm-team/ptm-team
  - /home/user/projects/ptm-atomic/ptm-atomic
用 --source-dir 指定交付库目录后重试

$ mf release check --version 0.0.4 --source-dir /home/user/projects/ptm-team/ptm-team
错误: source_version：version_sources.source 指向 script/ptm_team/__init__.py
不存在；修正 delivery.yaml 路径或设为 false（并在发布说明记录理由）
```

清单中的其它审批/例外字段不在 1.3.2/MFP-0119 范围（独立项），本文与工具均
不改变该行为。

### 6.3 preflight 失败记录恢复（MFP-0126 R3）

常规发布顺序为先冻结生成清单，再取得发布授权，由 Maintainer 运行
`mf release preflight` 和 `mf release check`。没有预检记录时可以冻结。
已有清单时，修复失败项后直接重跑常规预检。若在冻结前误跑预检而留下失败记录，
或记录损坏，先核实原因并保留回执，再按实际原因重置。

```text
mf release preflight --reset --version <v> --reason "<重置原因>"
```

- 仅删除 `<workspace>/.meta-flow/release-preflight/<v>.yaml` 中的**失败/
  无法解析**记录，并写 ledger 事件 `release.preflight.reset`（含版本、路径、
  原因、角色与旧记录错误摘要）；
- **不改变** `release/RELEASE-<v>.yaml` 清单、`state/current.json`、git
  tag 或其他发布门禁。尚无清单时先预演并冻结。清单生成后仍须按授权重新运行
  `mf release preflight`，缺少通过记录时 `mf release check` 拒绝放行。
- 通过状态的记录不允许用 `--reset` 删除（提示直接重跑 preflight）；
- 记录本身不是防篡改安全边界（见 §6 记录边界），reset 只是可审计的本地
  状态恢复入口。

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
   失败记录可用 `mf release preflight --reset --version <v> --reason ...`
   审计化清除（见 §6.3）。记录不是防篡改安全边界（信任边界=同一 OS 用户；
   签名/密钥锚留 R4）。
6. **未完成的发布动作**：本文与 1.3.2 发布说明均不构成已发布声明；freeze、
   preflight、真实 1.3.1→1.3.2 升级 smoke、annotated tag、push 与终审由
   maintainer/manager 按发布步骤表在用户授权后执行。
7. **既有安全硬化不变**：branch guard/外部动作绕过（BUG-0026、BUG-0019/0020）
   与 REQ-0014/0022 保留到 R4 安全阶段，1.3.2 不降低也不新增相关承诺。

# Meta Flow

> AI 项目操作系统：角色（manager/designer/worker/maintainer）、契约库与多仓交付、规格驱动。

## Codex 入口

已有工作区在根目录运行 `mf install codex --workspace --dry-run` 预览，
再执行 `mf install codex --workspace`。在各角色目录启动独立 Codex 会话，
审查并信任项目 hooks 后重启，用 `mf role --json` 验证角色和会话锚点。

[启动、安装和守卫范围](docs/CODEX.md) · [存储实测与改进建议](docs/STORAGE-ASSESSMENT.md)

## 状态

**v1.3.8 / R3 1.3.x（P4 维护版本）**。Manager 用[一页进展与决策](USER-MANUAL.md#一页进展与决策)说明成果、差距和下一步。Designer 按客户场景说明验证取舍和结束条件。详见[发布说明](RELEASE-NOTES.md)与[升级及回滚](docs/UPGRADE-1.3.8.md)。

当前已实现安装/升级、工作区、MFP、P1–P6 发布列车、WIDP、角色/守卫/状态/发布可用性治理、后台任务心跳/监视与质量/控制闭环：

```text
mf bootstrap
mf install claude [--agent maintainer]
mf install designer --project-dir <contract>
mf install worker --project-dir <sub>
mf workspace init/attach/add-project/link/sync/status
mf req add/list/show/update/trace/validate
mf roadmap show/plan/close/sizing/classify
mf phase show/enter/review/exit
mf task create/list/show/validate/start/submit/accept/reject/prompt
mf task create --pipeline single|implement-review|fix-verify|design-review|release  # 任务链（1.3.3）
mf task show <id> --stages               # 链接/阶段视图（1.3.3）
mf task heartbeat/watch                  # 心跳与有界监视；watch 支持 --until-terminal/--until-stage（1.3.3）
mf task check <id> -- <验收命令>          # verify 受控执行通道（1.3.5）
mf task graph/plan/next/release/summary
mf task withdraw                         # 提交后自撤回（下游未处理）
mf task review dispatch <review-id> ...  # 自动 reviewer（spawn-requested/fallback）
mf bug add/list/show --packet/update/close
mf bug triage <id> --decision fix|defer|reject --target <v/R> --reason <text>  # 记录/排期/实施三态（1.3.2）
mf knowledge add/list/show/render
mf verify record/list/show/index
mf verify migrate-archive <VR-ID>        # 归档 VR legacy 显式迁移（1.3.5，默认 dry-run）
mf release freeze/check/list/show
mf release preflight [--reset]           # 发布/升级固定清单与失败记录恢复（1.3.2）
mf context show/expand/log/policy        # expand 支持 --start/--end/--max-bytes 分段
mf archive list/show/authorize/revoke/export  # 默认 deny，需用户 TTY grant
mf maintainer authorize-external --action '<动作>' --reason '<原因>'
mf status / mf log / mf doctor [docs|process]
mf uninstall claude
mf dev clone/update/install/status
mf role/status/doctor
mf role --as <role> --reason <text>   # 仅用户终端
mf hook pretool / mf hook session-start
```

1.3.6 聚焦安全提示词/证据治理/模板治理与发布/任务链硬化（R3-P4-T099–T114；
用户画像 `USER-PROFILE-1.3.6-v1` 只影响协作节奏/证据粒度/成本偏好）：
安全提示词/skills 与模板（agents 安全摘要、`security-review`、DISPATCH/TASK/
VERIFICATION 字段、standards SECURITY/AGENT-SKILL-CONTRACT/IMPROVEMENTS/
SECURITY-CARD v3/NEGATIVE-MATRIX）、证据治理（`evidence_summary`、verify
evidence bundle 基座、fix 前置 verify evidence）、MFP 分层与 inbox 治理
（0009/0147）、模板治理（模板版本头、`mf upgrade --dry-run` 三态、
`mf doctor --global`、`mf bootstrap` 源模板优先，0145/MFP-0151）、发布链
（release 窗口/聚合门/发布单卡/一次授权）、任务链与并行快照最小隔离、
archive move 受控授权、跨 PC 路径可移植（0146）、BUG-0035/MFP-0052
launcher chdir 修复、BUG-0037 submit 快照修复（T113）。
**已知问题/未交付**：BUG-0034 R16 `+` 前缀 shell 选项残余（wontfix，接受人
user+manager，目标后续版本）沿用；MFP-0124 按 R3 计划排期、MFP-0146 残余由
发布门复核；BUG-0037 为 external `pending_user_close`（终关待用户显式确认）；
T107 不单独声称闭环，以 T114 闭环为准（MFP-0151）；1.3.5 及更早已接受风险
不变。
1.3.5 为 MFP 生命周期、state 投影、归档 VR 与评审读取链（历史），1.3.3 为
watch 终态、生产 maintainer 与任务链（历史），1.3.2 为发布/升级链、派发批次
与记录模式治理（历史），1.3.1 为上下文与文档冗余治理（历史），1.3.0 为 R3
首发（历史）。
1.3.6 非目标：R4 安全硬化（branch guard/外部动作绕过）、成本治理
（MFP-0116/0117/0120）、release 工具化。发布门残余风险（用户确认）：
R16 残余、CHG-0034 门卫只防自家子 agent 误操作/不防第三方/不追求完备性、
1.3.3/1.3.5 及更早已接受风险不变（preflight 记录非防篡改（R4 签名）、
MFP-0011 并行快照（P5）、宿主 `worktree.bgIsolation` 语义、1.3.1 W4
PASS_WITH_RISK、BUG-0026/0019/0020 等）。R2 1.2.x（1.2.0 首发 P1–P6/WIDP；
1.2.1–1.2.3 热修复与增量）、R1 1.1.x 与 R0 1.0.x 历史见
[RELEASE-NOTES](RELEASE-NOTES.md)。

## 安装

### 1. 全局模板库

```bash
UV_NO_CACHE=1 uv tool install --force git+ssh://git@github.com/hyde-zhao/meta-flow@main
mf --version        # 核对所装源码版本，1.3.8 发布后应为 1.3.8
mf bootstrap
```

> 1.3.8 为 R3 P4 维护版本，发布后可用 `@v1.3.8` 安装。1.3.7 为上一 P4 维护
> 发布（历史）。1.3.4 已跳过（用户 2026-12-10 决定）。1.3.3 为 R3 P4 维护
> 发布（历史），1.3.2 为 R3 P4 维护发布（历史），1.3.1 为 R3 P4 维护发布
> （历史），1.3.0 为 R3 首发（历史）。同版本号源码迭代必须带
> `UV_NO_CACHE=1` 或 `--reinstall`（MFP-0029）。

生成 `~/.meta-flow/`：

```text
~/.meta-flow/
├── manifest.yaml      # tool/template 版本、repo_url、source_dir
├── agents/            # manager / designer / maintainer / worker
└── templates/         # 19 份规范 + 25 份制品模板 + 19 个技能 + 根配置模板
```

### 2. 项目安装

```bash
cd <项目根>
mf install claude                       # 只装 manager
mf install claude --agent maintainer    # 追加 maintainer agent；项目根默认 agent 仍为 manager
mf install designer --project-dir <contract>   # 在契约库装 designer（设计区）
```

maintainer 有两种安装方案（1.3.5 起 CLI 会明确提示）：

```bash
# A. 已接入项目根：追加 maintainer agent（manager/reviewer 同时安装；根默认 agent 仍为 manager）
mf install claude --agent maintainer

# B. standalone：独立 maintainer 目录（推荐用于 maintainer 会话；不覆盖根 manager）
mf install claude --agent maintainer \
  --project-dir <root>/.meta-flow/maintainer \
  --workspace-root <root> --contract-dir <root>/<项目名>-contract --force
```

选择条件：项目根仍由 manager 管理、只需 maintainer 提示词/脚本可用 → A；需要
maintainer 角色会话并与 manager 隔离 → B。未接入项目执行 A 会自动落位
`<root>/.meta-flow/maintainer`（ROLE-R07，pending 身份）；完成
`mf workspace init/attach` 后 `mf upgrade` 回填身份。`mf role` 预期与迁移见
[docs/USER-MANUAL-1.3.5-UPDATES.md](docs/USER-MANUAL-1.3.5-UPDATES.md) §1。

写入：

```text
<项目根>/
├── CLAUDE.md
├── README.md
├── .claude/
│   ├── agents/manager.md
│   ├── agents/maintainer.md   # 可选：方案 A（根默认 agent 仍为 manager）
│   └── settings.json          # {"agent":"manager","hooks":{...}}
└── .meta-flow/
    ├── install.yaml
    └── maintainer/            # 可选：方案 B standalone maintainer 安装

<项目名>-contract/
├── .claude/agents/designer.md
├── .claude/settings.json      # {"agent":"designer","hooks":{...}}
├── CLAUDE.md                  # designer 受管块
└── .meta-flow/install.yaml    # role: designer
```

不创建 `contracts/` 或 `deliveries/`。

### 更新与升级

```bash
mf bootstrap --force                         # 只刷新 ~/.meta-flow 全局模板库
mf upgrade --project-dir <项目根> --dry-run   # 预检：只输出将创建/更新/跳过/冲突清单
mf upgrade --project-dir <项目根> --force
mf upgrade --project-dir <子项目> --force
```

升级分发语义（standards/artifacts/skills 一致）：

- **缺失补齐**；**已安装且未修改的旧版**在覆盖前备份 `.bak` 后更新；
- **用户自定义**不覆盖，写 `.new` 旁路文件并报告冲突；
- **只读**目标需要更新时显式报告，不写、不部分写；
- 重复执行幂等；无内容变化时实际内容 mutation=0；
- `--dry-run` 只输出计划，不写任何文件（含全局模板、安装镜像与 contract 分发）。

`--force` 只覆盖安装镜像（`.claude/agents`、`CLAUDE.md` 受管块、settings hook），
旧文件保留 `.bak`；contract 骨架只补缺失文件，不覆盖项目自定义的 standards/
templates/skills/policies/README 与 phase plans（BUG-0015）。contract 内容变更走
manager 的评审/变更流程。安装状态记录在工作区根 `.meta-flow/template-state.yaml`
（本机忽略，不入库）。

1.3.0 安装/升级行为：

- 1.3.0 起：`mf dev install` 在源码版本号不变但代码有变更时强制真实生效并自检；
  `mf upgrade`/`mf workspace attach` 回填 install.yaml 的
  `project_id/project_kind/workspace_root/contract_dir`；`mf doctor` 与
  `mf upgrade --dry-run` 对 install/全局 manifest 版本不一致给出 warning 或非零判定；
  `mf install claude --agent maintainer --project-dir <root>` 支持未接入项目的
  maintainer bootstrap（安装到 `<root>/.meta-flow/maintainer`）。

1.3.5 安装/升级行为：`mf install claude --agent maintainer` 在已接入项目根只追加
maintainer agent，并明确提示“项目根默认 agent 仍为 manager”与 standalone 命令；
独立 maintainer 会话使用 `<root>/.meta-flow/maintainer`
（`install_scope=maintainer-standalone`，不覆盖根 manager）；未接入项目保持自动落位，
`mf workspace init/attach` 后由 `mf upgrade` 回填身份。1.3.5 无数据迁移；旧 MFP
drafts/inbox 与归档 VR 只读兼容。详见
[docs/USER-MANUAL-1.3.5-UPDATES.md](docs/USER-MANUAL-1.3.5-UPDATES.md)。

1.3.3 安装/升级行为：`mf install claude --agent maintainer` 与 `mf upgrade`
按 `project_kind` 渲染 maintainer 模板（`meta-flow`/`production`/`pending`；
安装位置仍为 `<root>/.meta-flow/maintainer`，不覆盖项目根 manager），
`mf upgrade` 重渲染并由 `mf doctor` 检查模板/身份/必需段落；
`mf role --json` 输出 `identity_status`。watch 终态/任务链为工具行为变更，
不涉及安装面；详见 [docs/UPGRADE-1.3.3.md](docs/UPGRADE-1.3.3.md)。

1.3.2 安装/升级行为：worker 的项目级 `.claude/settings.json` 合并
`worktree.bgIsolation=none`（已有值不覆盖，非法配置 fail-closed，卸载条件移除）；
`mf dev install`/`mf upgrade`/`mf bootstrap` 刷新全局 agents/CLAUDE 模板并迁移
历史 `templates/agents/*.md`（备份 `.bak`），未定制旧版写 `.bak`、自定义写
`.new`；`mf upgrade` 升级 install.yaml 声明的全部 agents（含 reviewer）并回填
workspace `project_kind`；`mf doctor` 报告全局模板漂移；`mf release preflight`
校验安装面、授权与发布门禁。详见 [docs/UPGRADE-1.3.2.md](docs/UPGRADE-1.3.2.md)。

1.3.1 安装/升级行为：无安装面变更；新增 `mf task heartbeat/watch`、
`mf task create --spec-lite` 与后台派发卡模板 `templates/DISPATCH-CARD.md`，
随 `mf upgrade` 分发；`mf task watch` 默认 notify-only。

### 3. manager 初始化工作区

在项目根启动：

```bash
claude        # 默认 manager
```

manager 与用户确认项目名、contract 仓路径/远程、子项目后执行：

```bash
# 新项目
mf workspace init --name <项目名> --contract-dir <项目名>-contract [--contract-remote <url>] \
  [--roadmap R0 --phase P1 --version 1.0.0]
# 已有 contract：接入并导入路标/阶段/版本/workspace 注册，不覆盖既有内容
mf workspace attach --name <项目名> --contract-dir <项目名>-contract [--contract-remote <url>]
mf workspace add-project --name frontend --path frontend [--remote <url>]
mf workspace link
mf doctor
```

生成：

```text
<项目根>/
├── CLAUDE.md                  # @<项目名>-contract/workspace/CLAUDE.md
├── README.md                  # 软链或生成副本
├── mf.workspace.yaml
├── <项目名>-contract/          # git 仓库：契约库
│   ├── workspace/{CLAUDE.md,README.md,mf.workspace.yaml}
│   ├── project/ roadmap/ requirements/ architecture/ specs/
│   ├── standards/ templates/ tasks/ dev-records/ verification/
│   ├── handoffs/ reviews/ bugs/ knowledge/ policies/ state/ archive/
│   └── .meta-flow/role.yaml
└── frontend/                  # git 仓库：子项目
    ├── CLAUDE.md
    ├── .claude/agents/worker.md
    ├── .claude/settings.json  # {"agent":"worker","hooks":{...}}
    ├── .meta-flow/install.yaml
    ├── delivery.yaml
    └── src/ tests/ release/
```

### 4. 启动角色

```bash
cd <项目根> && claude                 # manager
claude --agent maintainer             # maintainer
cd <项目名>-contract && claude        # designer（设计区）
cd frontend && claude                 # worker（独立会话）
```

子项目必须单独启动 Claude Code，才能读取它自己的 `.claude/settings.json`。
SessionStart hook 会按宿主会话目录写角色锚点；用户终端可用
`mf role --as <role> --reason <text>` 切换角色（非 TTY 拒绝，`/clear` 不残留）。

## 角色锚点与责任主体

- 会话锚点：`<workspace>/.meta-flow/session-roles/<session_id>.yaml`（按会话隔离）。
  SessionStart hook 按宿主会话写本会话锚点；用户终端 `mf role --as` 写
  `session-roles/user-tty.yaml`（人工切换，按更新时间优先，下一次本会话 SessionStart
  覆盖）。不同会话互不覆盖；无 `session_id` 时不回退到共享会话锚点（fail-closed）。
  user-tty 锚点仅用户终端可写：`write_anchor(source="user-tty")` 非 TTY 一律拒绝，
  AI/解释器不能写全局人工切换锚点。
- 会话绑定：锚点由宿主 SessionStart 的 `session_id` 或 `CLAUDE_CODE_SESSION_ID`
  绑定；guard 使用当前会话 ID 读取；AI 会话不能通过 `MF_ROLE` 环境变量提权。
- `mf role` 显示 effective role、来源（anchor/directory）与复位建议；worker 不能借
  `MF_ROLE` 环境变量冒充 designer/manager。
- 任务责任主体与执行者分离：`kind: design` 默认 `owner_role=designer` /
  `executor_role=designer`，其他默认 worker；非默认主责需 manager
  `--owner-confirmed-by` 显式确认并写 ledger。
- designer 只写 contract 设计区（`architecture/`、`specs/`、P2 设计包、
  `templates/DESIGN-PACKAGE.md`）与任务 bundle；子项目源码只读、禁止写入。
- 设计包模板 `templates/DESIGN-PACKAGE.md`（WIDP）：`pipeline: WIDP`、`spec_packages`
  （SPM）、`spec_acceptance`；front matter 使用工具字段
  `requirements/mfps/specs/subprojects`，信息流、子项目/职责/接口、模块/接口、
  REQ/MFP→SPEC→子项目/模块映射、跨子项目验证、预研计划与 manager 设计验收。
- WIDP 交付件模板：`RP.md`、`DTP.md`、`DESIGN-PACKAGE.md`、`SPEC-MODULE-MATRIX.md`
  （SP/SPM 视图，SP 默认嵌入 DP `spec_packages`）、`TASK.yaml`（IT：
  `spec_package`/`spec_ids`/`spec_lite`）、`WORK-PACKAGE.md`、`VERIFICATION-RECORD.yaml`、
  `RELEASE.md`（发布步骤表/next_owner）。

## PreToolUse 守卫

安装时会写入：

```json
{
  "agent": "manager",
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Read|Write|Edit|MultiEdit|NotebookEdit|Grep|Glob|Bash",
        "hooks": [{"type": "command", "command": "mf hook pretool"}]
      }
    ],
    "SessionStart": [
      {
        "matcher": "startup|resume|clear|compact",
        "hooks": [{"type": "command", "command": "mf hook session-start"}]
      }
    ]
  }
}
```

`mf hook pretool` 根据会话锚点 / cwd / `MF_ROLE` 推导角色，并在工具层拦截：

- manager 直接读 `archive/**`；直接读/写交付库 `src/**`、`tests/**`。
- designer 写非设计区（需求/验收/发布/子项目源码）或读 `archive/**`。
- worker 读完整契约、其他任务 bundle、其他交付库。
- worker 写非当前任务 bundle、`allowed_paths` 之外的交付源码。
- 直接改 `state/**`、写 `archive/**`、maintainer 改项目契约。
- Bash 命令同样经过路径策略与审计：worker 不能借 shell 读契约基线/其他交付库或绕过读预算；写操作受 `allowed_paths` 约束（BUG-0014）。`$HOME`/环境变量会展开，`sh -c`/`bash -c` 会递归解析；`eval`、`source`/`.`、进程替换 `<(...)`/`>(...)` 与转义变量 `\$HOME` 同样纳入解析或保守拒绝；无法安全解析且涉及路径时 deny。
- guard allow/deny 持久化到 READ-LOG（role/task/path/reason/tool），可用 `mf context log` 查询；拒绝信息包含当前任务/lease/allowed_paths 与合法通道。
- 提交后不可直接编辑；返工需 manager reject 后 `mf task start`。本地 `.meta-flow/improvements/MFP-*.yaml` 是受控写入白名单（或 `mf improve new --local`），其他越界写仍拒绝。
- bundle 匹配使用完整任务 ID/contract 相对路径；跨 roadmap/phase 的同尾号任务不会互相放行。
- 读取策略（1.3.1）：任务包 `## Code entry index` 对 >64KB 文件给入口（行号/字节
  偏移）；`mf context expand --start/--end/--max-bytes` 分段并写 READ-LOG；
  `.impl-wt` 路径 fail-closed；review 任务 start 继承目标 allowed_paths 到
  `review.scope`；review-packet 超预算输出 `## Truncation notice`（详见
  `docs/READ-POLICY-1.3.1.md`）。
- 读取/写入分类（1.3.5）：写目标只来自重定向与已知写命令的目标参数；已知读参数、
  pytest/ruff/uv 验收命令与 allowed_paths 内 >64KB 的 `mf context expand` 放行
  （READ-LOG/命令证据）；解释器 heredoc、`python -c`、sed/awk 等无法证明形态
  fail-closed。CHG-0034 口径：本门卫只防 meta-flow 自家子 agent 误操作/角色混淆，
  **不防第三方攻击、不追求 shell 语义完备性**；R16 `+` 前缀 shell 选项为已接受
  残余（wontfix → R4/1.3.6，接受人 user+manager，`BUG-0034` 跟踪）。详见
  `docs/GUARD-READ-WRITE-1.3.5.md`。
- review/verify 读取链（1.3.5）：review 任务继承被评审目标的 must_read/inputs 到只读
  `review.inputs`（READ-LOG、预算内 `mf context expand`）；`--review-packet` 只给
  索引；verify 任务可经 `mf task check <id> -- <验收命令>` 受控执行（无 shell 透传，
  写 evidence/READ-LOG/ledger）；bug verify/close 先比 `fix_session` 再比唯一 viewer
  identity，同 session 拒绝。

`--force` 只影响 CLI 技术校验；hook 对直接 Read/Write 的边界仍然生效。`mf uninstall` 会移除该 hook，保留其他自定义 hook。

## 维护者

`maintainer` 负责 meta-flow 自身与项目安装更新；生产项目安装的
`maintainer`（`project_kind=production`）只维护本项目 meta-flow 流程/工具与
`~/.meta-flow/improvements/inbox|drafts/<project_id>/`，不读写本机 meta-flow
源码/全局管理文件；本项目 MFP 推送仍走全局 inbox + meta-flow maintainer
导入/归档（`mf improve push` 受控推送在 1.3.3/1.3.5 未交付；T057 B-push 与
MFP-quant-lab-0023 延后，post-release）：

```bash
mf dev status
mf dev clone            # 克隆到 ~/.meta-flow/source
mf dev update           # git pull --ff-only
mf dev install --yes    # 从本地源码更新全局 mf
mf install claude --project-dir <root> --force
mf install worker --project-dir <sub> --force
mf uninstall claude --project-dir <path>
```

1.3.5：项目根 `mf install claude --agent maintainer` 只追加 maintainer agent（根默认
agent 仍为 manager）并提示 standalone 命令；独立 maintainer 会话使用
`<root>/.meta-flow/maintainer`：
`mf install claude --agent maintainer --project-dir <root>/.meta-flow/maintainer
--workspace-root <root> --contract-dir <contract> --force`。两种方案的选择条件见
`docs/USER-MANUAL-1.3.5-UPDATES.md` §1。

源码仓库地址记录在 `~/.meta-flow/manifest.yaml` 的 `repo_url`。commit 可用，push 必须用户显式授权。`mf dev status` 在 `source_dir` 缺失或不是 git 仓库时会显式报错，并提示 `mf dev clone` 或 `--source`。

MFP-0029：uv 在 `pyproject.toml` 版本号不变时会复用缓存构建，`mf dev install`
可能静默安装旧代码。CLI 已默认注入 `UV_NO_CACHE=1` 强制重建；同版本源码迭代后
请用 `UV_NO_CACHE=1 mf dev install --yes` 并检查 `mf --version`，或在安装后运行
`mf task --help` 等确认新命令存在。完整修复（`uv tool install --reinstall` 与
安装后自检）见 MFP-0029。

## MFP 改进包

manager 在 contract 仓创建工具改进包，提交到全局 inbox；worker 创建本地包，由 manager 导入；maintainer 读取并导入源码仓。

```bash
# manager
mf improve new --title "补充 task 命令"
# 填写上下文与验收标准后
mf improve validate MFP-0001
mf improve submit MFP-0001

# worker
mf improve new --local --title "worker 被工具缺口阻塞"

# maintainer
mf improve list --inbox
mf dev improve import <project>/MFP-0001 --kind requirement
mf dev improve import <project>/MFP-0001 --kind bug --already-implemented --version 0.1.1 --commit abc123
mf dev improve list --scope open
mf dev improve update MFP-0001 --status verified --version 0.1.2 --commit def456
```

已实现的 MFP 记录为 `BUG/REQ/CHG` 并关闭；未实现的完整包进入源码 `improvements/open/`，由 meta-flow 源码会话实施。

1.3.5 MFP 生命周期（MFP-0053/0064/0030/0014/0013-B2）：

- ID：meta-flow `MFP-<seq>`；生产 `MFP-<project_id>-<seq>`（`project_id` 原样保留，
  允许连字符）。错误 namespace 在 create/validate/import 拒绝。
- 路径：生产 `mf improve new` 写 `~/.meta-flow/improvements/drafts/<project_id>/`，
  `submit` 写 `~/.meta-flow/improvements/inbox/<project_id>/`；生产 contract 不接收
  新 MFP 正文（误创建用 `mf improve cleanup` 原生清理，默认 dry-run）。
- 冲突：同 ID 同 digest 为 no-op；不同来源/内容默认拒绝；`--renumber` 显式重编号
  （写 `original_id`/`source_project`，绝不覆盖）。消费/去重键
  `(project_id, mfp_id)`；archive index 由 lifecycle 派生
  （`mf dev improve index --rebuild`）。
- 对账：`mf dev improve reconcile [--source <源码>]` 报告重复/消费标记/index 漂移；
  `--apply` 需 maintainer + 授权 + ledger。移动登记写 append-only ledger `mfp.moved`。

### 信息流闭环（REQ-0018）

- MFP 本地 ID：`MFP-<project>-<seq>`（如 `MFP-demo-0001`）；只有 meta-flow maintainer 可归档/同步。
  生产项目正文新位置：`~/.meta-flow/improvements/drafts|inbox/<project_id>/`（1.3.5）。
- `mf improve triage <id> --decision accepted|rejected|deferred [--reason] [--next-step design|direct]`
- `mf dev improve archive <project>/<MFP> --source <源码目录>`（写 `improvements/archive/` + `index.json`）
- `mf improve sync --project-dir <生产项目根> --source <源码目录>`（显示 resolved/rejected/accepted-not-resolved/deferred）
- REQ 评估：`mf req update <REQ> --status accepted|deferred|rejected`；
  design/direct 由后续设计包/工作包选择
- BUG 两层：
  - external：`mf bug add` → `mf bug fix` → `mf bug verify` → `pending_user_close` →
    `mf bug close <id> --verification <VR-id> --confirmed-by <用户> --note <意见>`
    （`--verification` 必填；缺确认人拒绝；新 schema
    仅 `pending_user_close` 可关，`fixed/verifying` 直关仅限 T038 前无 flow 历史 BUG）
  - verification：`mf bug add --flow verification --subproject <sub>` → `mf bug fix <id>` →
    非修复者 `mf bug verify <id> --by <viewer>` →
    `mf bug close <id> --verification <VR-id> --by <viewer>`；
    fix_owner 必须存在，同一宿主会话（fix_session/viewer_session）不能自验自关
  - 升级：`mf bug escalate <id> --reason <跨项目/接口/外部可见/安全/需求级>`
  - closed 默认不可见；查询需 `--include-closed --authorized-by <用户> --reason <理由>` 并写 READ-LOG；
    同子项目当前 R 的 closed verification BUG 对 worker 只读可见
  - 审计：`mf bug audit` 检查绕过 CLI 的状态篡改（缺确认/缺 viewer 证据/新 schema legacy_close）

## 工作包与技能（REQ-0019/REQ-0020，CHG-0005）

```bash
# manager：每子项目每设计周期一个工作包；只在需要决策/独立验证时拆任务
mf work create --subproject backend --requirement REQ-0001 --spec SPEC-001 \
  --allowed-path "src/**" --acceptance "命令成功"
mf work task WP-01 --type implement --goal "实现登录" --acceptance "测试通过"
mf work decision WP-01 --problem "接口 A/B" --impact "M4" --option A --recommendation A \
  --level D1 --decision-owner user
mf work decision WP-01 --decision-id T2 --decision A --decided-by <用户/manager> \
  --confirmed-by <用户> --note "用户确认意见"      # D0/D1 需用户确认
mf work verify WP-01 --result PASS --evidence evidence/l1.txt   # 子项目最终验证
mf work accept WP-01 --verdict PASS                              # manager 验收

# 设计包（designer 产出，manager 验收）
mf design create --title "登录设计" --requirement REQ-0001 --spec SPEC-001 --subproject backend
mf design accept DP-R1-01 --verdict PASS --note "设计通过"

# 技能与文档模型
mf skill list --role worker
mf skill show verification
mf skill validate
mf docs check            # 继承/过程文档、SPEC P2 兼容、版本隔离
mf docs summary
```

- 默认不按任务机械生成 review 任务：worker 自验 → 工作包/批次完成做子项目最终验证 →
  manager 验收；仅安全/角色/guard/权限、跨子项目接口/E2E、用户可见/UAT、高风险不可逆、
  manager/designer 判定必要时才追加独立评审（CHG-0005）。
- 决策点：D0/D1 只能由 manager 记录用户确认（`--confirmed-by` + `--note`）；D2 仅
  manager；D3 自动并审计；worker/designer 不得代记用户/manager 决策。
- worker 的工作包/设计包命令按子项目 + 当前 R 隔离；跨子项目/其他 R 读写拒绝（rc=3）。
- 角色提示词只定义身份/权限/工作区；活动步骤见 `mf skill`（安装于
  `~/.meta-flow/templates/skills/` 或项目 `contract/skills/`）。发现顺序：
  子项目 `skills/`、`templates/skills/` → contract `skills/` → 全局
  `~/.meta-flow/templates/skills/`（最低优先级；项目同名技能覆盖全局）。
- 文档模型：架构/标准/知识/模板为继承文档；DP/SPEC/WP/TASK/VR/BUG/RELEASE 为过程文档；
  SPEC 目标 `roadmap/R{n}/phases/P2/specs/`（legacy `specs/` 兼容读取）；worker 只读当前 R。

## 任务与评审

```bash
# manager 创建任务；必须绑定子项目（子项目 cwd 内可自动绑定）；
# 默认 single，不自动生成 review 任务；需要独立评审时显式建链/指定评审模式
# （--pipeline implement-review|fix-verify|design-review 或 --review-mode independent）
mf task create --title "实现 X" --risk high --delivery backend \
  --allowed-path "src/**" --acceptance "命令 mf X 成功"
mf task validate R1-P1-T001

# 查看下一步责任 agent（worker 或 manager）
mf task prompt R1-P1-T001

# worker 实现（在子项目目录启动）
mf task show R1-P1-T001 --packet
mf task start R1-P1-T001 --owner worker-1
mf task heartbeat R1-P1-T001 --state working --step "实现 X" --last-tool Bash
mf task watch R1-P1-T001 --timeout 1800 --stale 300 --interval 10
mf task submit R1-P1-T001 --handoff <bundle>/handoff.md

# worker2 评审（review 任务，独立身份；只写 review.md + review-handoff.md）
mf task show R1-P1-T002 --review-packet
mf task start R1-P1-T002 --owner reviewer-2
mf task submit R1-P1-T002

# manager 验收（在项目根启动）
mf task accept R1-P1-T002 --verdict PASS
mf task accept R1-P1-T001 --verdict PASS
# 设计评审卡（owner_role/executor_role=manager）由 manager 自己执行并验收：
# mf task start R1-P1-T003 && mf task submit R1-P1-T003
# mf task accept R1-P1-T003 --verdict PASS
# ready 自持卡可取消（review 取消后目标解除评审门）：
# mf task reject R1-P1-T003 --reason "评审改期/合并"
# critical 任务必须追加：
# mf task accept <task> --verdict PASS --user-approved-by <用户/记录>
```

- 低风险：manager 先 review，再验收。
- 心跳/后台监视（1.3.1 引入，1.3.3 终态语义）：worker 在 start 后、长命令前后、
  异常与 submit 前写 `mf task heartbeat`（state=working 默认/waiting/long_tool/
  blocked/error/done；仅 in_progress 且 lease 有效可写）；manager 用
  `mf task watch` 有界轮询（默认 notify-only；`--stop-on-stuck` 只停止
  heartbeat.session_id 匹配的 background agent）。1.3.3 起 watch 输出
  `classification`（terminal/timeout/status_changed/stuck/stale-heartbeat/
  done-without-submit），**非终态不 exit 0**，`--until-terminal`/
  `--until-stage` 等到真正终态，`rework` 退出码 3（`--legacy-exit-codes`
  仅一版兼容）；派发卡字段 `terminal_states`/`watch_until`/
  `watch_incomplete_action`/`watch_command`/`watch_log`/`watch_pid` 见
  `templates/DISPATCH-CARD.md`。
- P4/P5 轻量派发：单子项目 IT 可用 `spec_package: null` + `--spec-lite`
  （scope/interfaces/acceptance/dependencies）；P2/P3 仍必须 accepted SP。
- 中/高风险：默认仍不机械建 review 任务（`single` = worker 自验 + manager 验收）；
  需要独立评审时用 `--pipeline implement-review`（或 `--review-mode independent`）
  在链内评审，或显式建独立 review 卡；高风险不能降级为 manager 自审。
  `--legacy-separate-review` 仅一版恢复旧“按默认 review mode 自动建卡”行为。
- 评审结论从 `review-handoff.md` / `review.md` 读取；manager 不能用 `--verdict` 覆盖相反结论。
- 评审不通过：`review-handoff.md` 用“人话”列出原因/风险/影响/期望与必须整改项；
  实现 worker 直接 `mf task rework <id>` 返工（CHG-0004，不经 manager 范围裁决），返工后复审。
- rejected 任务（1.3.5）：不进入 `rework_tasks`/`next_action`；worker `mf task rework`
  fail-closed；manager 显式裁决 `mf task rework <id> --manager-decision --reason <原因>`
  （校验 review 仍 NEEDS_REWORK/整改项在范围内，写 ledger `task.rework.override`）。
  `mf state show` 报告派生投影与 TASK/ledger 不一致；`mf state rebuild` 重建。
- review/verify 读取（1.3.5）：review 任务继承被评审目标的 must_read/inputs 到只读范围
  （READ-LOG、预算内分段 expand），`--review-packet` 只给索引；verify 任务用
  `mf task check <id> -- <验收命令>` 受控执行（无 shell 透传，写 evidence/READ-LOG/
  ledger）；独立性按 session/owner，bug viewer 同名不同 session 允许、同 session 拒绝。
- critical 任务必须记录用户验收 `--user-approved-by`。
- 每个任务状态都有 `next_owner`；`mf task prompt` 明确下一责任 agent。
- 角色守卫：manager 只能 `task start/submit` 自己拥有的 `review/verify/document/decision`
  任务（实现/设计任务仍 worker/designer-only，manager 不自验收实现）；
  worker 不能 `req/roadmap/phase/bug/verify/release/task accept`；
  designer 只能执行 `kind: design`（owner_role=designer）任务，不能执行 implement/fix/review。
- 设计任务：manager `mf task create --kind design ...`；worker 不得冒充 designer；
  designer 在 contract 写 DP/SPEC，manager 验收设计；非 designer 主责需
  `--owner-confirmed-by` 并写 ledger。
- 任务包按 effort（XS/S/M/L/XL）分配预算，并预置 allowed_paths 前缀的代码入口清单；
  超预算用 `mf context expand <path> --reason packet_missing` 或拆分任务。worker 可用
  `mf context show/expand` 受控查看活动任务 bundle、评审目标或 allowed_paths，并写
  READ-LOG。
- 评审包（`--review-packet`）按 `reviews` 目标嵌入被评审任务的 dev-record、handoff 与
  diff；证据缺失时显式报错，不再静默显示 missing。
- review 任务提交只需 `review.md` + `review-handoff.md`；handoff/dev-record 要求仅适用于
  implement/fix 任务（MFP-0013）。返工任务可读自己评审任务的 review 输出。
- handoff/dev-record/evidence 由 packet 的 process paths 显式授权，独立于
  `allowed_paths`/`forbidden`；`mf task submit` 支持 `.meta-flow/dev-records|handoffs`
  本地副本（仅当前任务，guard 放行并审计）。packet 的必须读取项（TASK.yaml/REQ/SPEC/
  标准/BUG/MFP）可用 `mf context expand --reason packet_missing` 只读补读（READ-LOG）。
- BLOCKED 流转（MFP-0026）：handoff 结论写 `BLOCKED` 或 `mf task submit --blocked`
  时任务转 `blocked`、next_owner=manager，关联 review 保持 draft/ready 不推进；
  manager 改卡/扩 allowed_paths 后 worker 用 `mf task start/rework` 重新开始。
- 任务卡按机器需要最小化：支持 `module`、`spec_ids`、`verification`/`evidence`；
  `mf task show` 输出人读摘要并显示 `delivery`/`project_dir`/`allowed_paths_base`/`scope`。
  `mf task list` 默认活跃，`--all` 含 accepted/cancelled。
- 子项目绑定（T033 A2）：`create` 必须绑定已注册 `delivery`；`cross_subproject`/`workspace`
  仅 manager 创建，cross 例外只读/测试、写拒绝；`mf task validate` 校验作用域、责任映射
  与安全字段。
- 安全类任务（T033 A3/R3）：命中 guard/权限/白名单/路径策略/hook/发布门禁或声明
  `security.applies: true` 的任务都必须含威胁模型、负面不变量、负向矩阵（每条含
  `id/category/command/expected/evidence`）与 `fail_closed` 可证明范围；缺项时
  create/start/validate/doctor 拒绝。CLI 用 `mf task create --security <file|yaml>`
  写入安全字段；doctor 对历史任务缺项与矩阵覆盖不足输出 warning（退出码不变）。
- review 任务可读取 review_scope 内任意大小文件（Read 或 `mf context expand`），
  guard 不把 expand 误判为写入；review_scope 外仍拒绝。
- 并行任务：提交时按任务活动窗口隔离其他并行任务的 diff；单任务越界仍拒绝，
  非活动/非重叠改动不被静默计入；diff.patch 包含未跟踪新增文件。
- worker 无交付根绑定时任务命令要求 `--project-dir <交付库>`，否则 rc=3；若子项目
  `install.yaml` 丢失 `workspace_root` 但位于已注册工作区内，按父工作区解析；绑定与
  所在工作区不一致时拒绝。guard 在无法解析 contract 时对 worker/designer/manager
  fail-closed。

## R1 流程重构（REQ-0024/0025/0026/0027）

```bash
# VU/工作量与版本流程（建议不自动分类；用户 TTY 决定）
mf roadmap sizing R1
mf roadmap classify R1 --flow program --decided-by user --reason "单阶段重构"  # 用户终端
mf phase show                       # required/merged_into/skipped
mf task create --estimate "{vu: 2, effort_hours: 3, confidence: medium}" --verify "pytest ..."

# 任务提交后自撤回（下游未处理；review draft/ready 取消/挂起）
mf task withdraw R1-P1-T001 --reason "补充证据"

# 自动评审（实现/verify=独立 worker；设计=manager）；第 3 次 NEEDS_REWORK 升级人工
mf task review dispatch R1-P1-T002 --host claude-code --owner reviewer-2 --session-id <uuid>

# 分段上下文（超预算/大文件；写 READ-LOG）
mf context expand src/app.py --reason packet_missing --start 0 --end 65536

# 归档默认 deny：用户 TTY 授权后 manager/designer 读取/导出；maintainer root 免 grant
mf archive authorize --role manager --roadmap R0 --scope "phases/P4/tasks/T048/**" \
  --purpose human_audit --ttl-minutes 30
mf archive show R0 --reason human_audit --grant ARC-xxxx
mf archive export --grant ARC-xxxx --to roadmap/R1/inputs/archive-r0

# maintainer 外部动作仍需用户 TTY 短时授权（--ttl-minutes 1..120，默认 10）
mf maintainer authorize-external --action "git push" --reason "发布前推送" --ttl-minutes 120

# 文档/过程检查与证据索引
mf doctor docs / mf doctor process
mf verify index
```

- 评审独立性：同 session/owner/实现者拒绝；`/clear` 不改变 session_id。
- 安全卡 v2：`security.schema: 2` / `compat: v2` / 可执行 evidence；活跃 fail-closed，
  历史任务 warning。
- 证据 E0–E3：VR `items[]`（command/environment/result_digest/reuse_of/retention）；
  PASS 摘要+digest，FAIL/BLOCKED/高风险保留原始；`mf verify index` 列出 evidence debt。

## 规划闭环

```bash
# 需求基线与 DoR（标题、来源、优先级、可验收标准）
mf req add --title "用户登录" --priority must --acceptance "登录成功" --non-goal "不做第三方登录"
mf req list
mf req show REQ-0001
mf req update REQ-0001 --status verified
mf req trace REQ-0001
mf req trace                      # 生成 requirements/TRACE.md（当前路标，排除 archive）
mf req trace --archive            # 审计历史：显式包含 archive
mf req trace --check              # 孤儿/未闭环检查（REQ/SPEC/TASK/证据/VR/BUG/MFP/CHG/RELEASE），有孤儿返回 1

# 路标/版本
mf roadmap show
mf roadmap plan R2 --title "v2" --version-target 2.0.0 --goal "第二版"

# 五阶段：exit 记录门禁，enter 推进；不能跳级
mf phase exit --approved-by user  # P1 退出（用户确认）
mf phase enter P2
mf phase review                   # 生成阶段 REPORT.md
mf phase exit --approved-by user  # P2 退出；P3 不需要用户门禁
mf phase enter P3
# P3 exit -> enter P4 -> exit --approved-by user -> enter P5
# P5 exit --approved-by user

mf release freeze                 # 阶段策略：P3 结束后可发；P4/P5 修复随时可发；P1/P2 禁止
mf roadmap close R1               # 需要 P5 退出 + 用户批准 + 已冻结
```

`roadmap close` 生成关闭报告、下一版本交接、`LESSONS-R{n}.md`，并把任务、阶段计划/报告、VR、BUG、release 清单迁入 `archive/R{n}/`。阶段退出生成 `HANDOFF-TO-P{n}.md`。`--force` 只能绕过技术校验，不能绕过用户门禁。

## 质量闭环

```bash
# L1/L2/L3 验证
mf verify record --layer implementation --scope "登录" --result PASS \
  --task R1-P1-T001 --requirement REQ-0001
mf verify list --layer implementation
mf verify migrate-archive VR-0001 --mapping integration=design   # 归档 VR legacy 迁移计划（默认 dry-run）

# 缺陷
mf bug add --title "登录报错" --severity major --requirement REQ-0001
mf bug update BUG-0001 --status fixed --fix-task R1-P1-T001
mf bug close BUG-0001 --verification "回归通过" \
  --confirmed-by <用户> --note "用户确认关闭"

# 知识（可限定交付库）
mf knowledge add --kind term --text "契约库=项目公共规范和计划"
mf knowledge add --kind lesson --text "先写验收再实现"
mf knowledge add --kind convention --text "前端统一用 pnpm" --delivery frontend
mf knowledge render

# 版本冻结与发布一致性（不等于发布）
mf release freeze
mf release check --source-dir ../meta-flow
mf release show
```

- `FAIL` 验证必须关联 `--bug`。
- 归档 VR（1.3.5）：新记录 ID 扫描活动 `verification/` 与 `archive/*/verification/`，
  归档后不再复用；doctor 对归档 legacy `layer`（如 `integration`）只给 warning
  （活动记录仍严格），默认不改写。需要统一 schema 时显式
  `mf verify migrate-archive <VR-ID> --dry-run|--apply --mapping <旧>=<新> --reason <原因>`
  （备份原文件 + ledger `verify.archive.migrated`）。
- `PASS` 验证把关联 BUG 置为 `verifying`，最终关闭仍由 manager 执行 `mf bug close`。
- `task accept` 会把 fix 任务关联 BUG 置为 `fixed`；manager 验证后再关闭。
- `release freeze` 按阶段策略检查：P1/P2 禁止冻结/发布；P3 active 仅允许
  alpha/预发布；P3 阶段结束（exited/done）后允许正式发布；P4/P5 的修复/补丁
  可随时冻结，不要求阶段结束或 P5 退出。同时检查需求、任务、blocker/critical
  BUG 与版本策略，写 `release/RELEASE-<version>.yaml`；`published: false`。
  阶段门属用户门禁，`--force` 不能绕过；版本/技术校验仍可用 `--force`。
- 版本一致性（MFP-0028）：冻结前校验交付库版本单源——`pyproject.toml`、
  源码 `__version__`、`delivery.yaml`、`RELEASE-NOTES.md`、git tag 与发布清单
  `release/RELEASE-<version>.yaml` 必须一致，任一处不一致时失败（不得静默沿用
  旧版本号）。production 交付库可在 `delivery.yaml` 用可选 `version_sources`
  指定 `pyproject`/`source` 相对路径（`false` 关闭该项；key 缺失 = 默认
  `pyproject.toml`/`src/meta_flow/__init__.py`；绝对路径与 `..` 越界被拒绝）。
  交付源码目录按 `--source-dir` > release task 的 `project_dir`/`delivery` >
  workspace 注册表（唯一候选或 cwd）解析；多个候选 fail-closed 并提示
  `--source-dir`，无可用注册候选时回退契约同级目录。`mf release check
  [--require-tag] [--json]` 做发布前/后审计：一致返回 0，不一致返回 1 并列出
  失败字段；`--require-tag` 要求 `v<version>` tag 存在，且 tag 指向的
  `pyproject.toml`/源码版本必须与目标版本一致。版本一致性属技术校验，
  `--force` 不可绕过。
- 版本策略：优先读取 ROADMAP 的 `version_major`/`version_range` 声明映射（支持
  R0/V1 1.0.x）；未声明的 MAJOR 不一致默认拒绝。`--force` 必须带
  `--reason` 与 `--approved-by`，并写入发布清单 `override` 与 ledger。
- 知识条目按交付库/项目/路标与任务相关性过滤后注入任务包，不跨项目匹配同名任务 ID。
- 测试已隔离 cwd/MF_ROLE，工作区内与 `/tmp` 运行全量 pytest 结果一致。

## 控制闭环

```bash
# 依赖、wave、写冲突与下一批（manager）
mf task graph
mf task plan
mf task next
mf task summary

# lease：start 写 2 小时租约；manager 回收
# worker 在子项目运行：
mf task start R1-P1-T001 --owner worker-1
# manager 在项目根回收：
mf task release R1-P1-T001 --force

# 热区、读扩展与归档（manager）
mf context show
mf context expand requirements/REQ-0001.md --reason human_audit
mf context log
mf archive list
mf archive show R1 --reason human_audit --grant <id>

# 状态、审计与自检
mf status
mf state show                     # 对账 TASK.yaml+ledger 与 state 派生快照
mf state rebuild                  # 从 TASK.yaml/ledger 重建 state（幂等、保留 lease、审计）
mf log
mf doctor
```

- `state/current.json` 只存指针/计数，≤8KB；TASK.yaml + ledger 是任务真相，state 是派生快照。
  手工漂移由 `mf doctor` 对账报警，用 `mf state rebuild` 重建（幂等、保留活动任务/lease、写审计）；
  截断时写 `state.truncate`，完整列表用 `mf task summary`。
- 缺失或损坏时从 ROADMAP/tasks/handoff 重建；修订历史进 `ledger.ndjson`。
- 任务 start 写 lease，并检查依赖、同 wave 写冲突和 `owner`；`task release --force` 由 manager 回收。
- `task submit` 用 git diff + 工作树快照校验 `allowed_paths`/`forbidden`，越界拒绝；
  gitignored 构建产物与 task start 前已存在的未跟踪文件不阻塞提交（MFP-0030）。
- `context expand` 和 `archive show` 必须带 reason；archive 只允许 manager，并写 `READ-LOG.ndjson`。
- `context show` 显示热区文件大小、总量和 manager 8KB/128KB 预算；超出预算的整文件读取被拒绝。
- worker 只能通过 `task show --packet` 获取上下文；任务包声明 read policy、预算和 `packet_digest`。
- `task plan` 按 wave 分组并检查同一 wave 的 `allowed_paths` 冲突；`task start` 会拒绝未满足依赖或冲突任务。
- `mf req list` / `mf req trace` / `mf bug list` / `mf verify list` 默认只读当前路标；用 `--all` 查看历史。
- `mf knowledge render` 生成热区 `KNOWLEDGE.md`（≤8KB）和冷区 `LESSONS.md`；任务包只注入热区知识。
- `mf log` / `mf context log` 从文件尾部读取，避免全量载入 ledger/READ-LOG。
- `mf doctor` 校验需求 DoR、追踪、任务/依赖、BUG、知识、VR、路标/阶段、策略文件、归档引用和 state 大小。

### 热区 / 温区 / 冷区

| 层 | 内容 | 读取方式 |
|---|---|---|
| 热 | `state/current.json`、ROADMAP、当前 R/阶段 PLAN、需求/架构 INDEX、`KNOWLEDGE.md`、上一阶段 handoff | manager 会话；`mf context show` 统计大小 |
| 温 | 当前路标 REQ 详情、DESIGN/SPEC、当前阶段任务 bundle、当前版本 VR/BUG | 按 ID/任务包读取；默认列表当前路标 |
| 冷 | `archive/R{n}/`（任务、阶段报告、VR、BUG、release、需求快照）、旧 lessons | 只能 `mf archive show <R> --reason <原因> --grant <id>`；直接 Read 被 hook 拒绝 |

版本关闭时，`roadmap close` 会把该版本的任务、阶段文档、VR、BUG、release 清单和需求快照迁入 `archive/R{n}/`。

## 卸载

```bash
mf uninstall claude --project-dir <root>
mf uninstall claude --project-dir <sub>
```

按 `.meta-flow/install.yaml` 记录删除管理的 agent、CLAUDE.md managed block、settings 中的 `agent` 字段和安装记录；默认保留 contract 仓与子项目源码。`--purge` 额外移除 workspace 元数据。

## 开发

```bash
uv sync
uv run pytest
uv run ruff check src tests
```

## License

MIT。见 [LICENSE](LICENSE)。

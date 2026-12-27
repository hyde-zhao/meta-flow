# Meta Flow v1 设计文档

```yaml
status: draft
version: 0.1
date: 2026-11-21
owner: hyde
product: Meta Flow
cli: mf
supersedes: meta-flow v0.x（归档，不再演进）
```

## 0. 文档目的

权限设计以 [角色、操作与资源授权](docs/AUTHORIZATION.md) 为准。项目可按控制域和操作配置默认行为、允许名单与拒绝名单。未知操作继承所属域的默认值。Shell 默认允许，明确的文件重定向复用文件规则。Agent 启动与派发受角色上限约束。三字段操作日志默认关闭，复盘 Skill 暂缓。

BUG-0024 见 [任务授权与文件访问统一设计](docs/TASK-FILE-ACCESS.md)。宿主守卫、任务提交和复核共用任务来源与文件定位规则。需求追踪复用任务关联，不能据此授予文件权限。发布状态以对应候选的实际回执为准。

本轮权限决议优先于下文历史角色矩阵。Worker 和 Designer 均可撤回本人尚未被下游处理的提交，取得新租约后自行返工并重提。Maintainer 在授权作用域内拥有 mf 最高操作权限。偏离流程且可能造成异常后果的操作，执行前通过 AskUser 取得针对该操作的明确授权。详见[角色权限与例外处理](docs/AUTHORIZATION.md)。

本文是 Meta Flow v1 的第一个契约，定义产品定位、角色边界、工作区结构、版本体系、五阶段流程、任务卡与验收协议、并行编排、状态 CLI 和路线图。

v1 不再是一个“工作流产物工厂”，而是一个 **AI 项目操作系统**：用三个角色管理一个由契约库和多个交付库组成的项目，以规格驱动交付。

> **当前实现（2026-11-23 重构）**：安装/初始化以 §3.1、§8.2、§9 为准。根目录不再创建 `contracts/`/`deliveries/`；contract 仓为 `<project>-contract/`，子项目为独立 git 仓库。项目内 agent 名为 `manager`/`maintainer`/`worker`（角色标签 meta-*）。每个项目/子项目有 `.meta-flow/install.yaml` 供卸载；maintainer 用 `mf dev` 维护源码和全局工具。

---

## 1. 产品定位

### 1.1 从 v0 到 v1

| 维度 | v0（归档） | v1 |
|---|---|---|
| 核心对象 | 工作流、Agent、Skill、CP0–CP8 | 项目、路标、版本、阶段、模块、任务卡 |
| 角色 | 6 个功能 Agent + Host Orchestrator + profiles | 3 个角色：maintainer / manager / worker |
| 治理 | CR、checkpoint、ledger、projection、context capsule | 路标 + 五阶段 + 任务卡 + 验收记录 |
| 状态 | 多文件投影 + 派生状态 | 文件真相 + 单一 CLI + 追加 ledger |
| 规格 | 产品/设计/Story/LLD 多层文档 | 契约库中的 SPEC/DESIGN + 任务卡 |
| 交付 | 工作流资产包 | 契约库 + 一个或多个交付库 |

### 1.2 目标

1. 用户只面对一个角色：`meta-manager`。
2. manager 用路标、版本、五阶段管理项目，而不是用 CP0–CP8。
3. worker 只接收任务卡，在独立上下文里执行，提交交接文件。
4. 契约库是项目公共真相源；交付库是完整交付单元；跨库信息只走契约库。
5. 状态由 CLI 统一读写的文本文件承载，可用 git 审计。
6. 并行任务由 manager 规划为 wave，多个 worker 独立推进。
7. 安装、升级、初始化、验收都有明确流程。

### 1.3 非目标

- 不做 Web UI、SaaS、多租户。
- 不迁移 v0 项目；v0 项目留在旧仓。
- 不恢复 CP0–CP8、CR/ledger/projection 全套治理。
- 不自动发布、不自动 push、不自动改生产。
- 不做 Skill 市场或插件生态。

### 1.4 设计原则

1. **角色是权限边界，不是人格**：每个角色只写自己该写的地方。
2. **验收标准先于实现**：任务卡创建时写定，worker 不可修改。
3. **文件是真相，CLI 是唯一写入口**：派生状态可重建。
4. **任务包自包含**：worker 用全新会话也能独立完成任务。
5. **契约库是消息总线**：manager 与 worker 不直接互读对方仓库。
6. **默认轻量，例外显式**：高风险、多交付库、外部合同才增加复杂度。
7. **命令预算**：核心命令约 30 个，缺陷/知识/维护扩展不超过 10 个；每个命令必须有明确角色和门禁用途。

### 1.5 参考与取舍

| 来源 | 借鉴 | 不照搬 |
|---|---|---|
| GitHub Spec Kit | constitution、clarify、spec → plan → tasks | 单特性工作流；无项目路标/多交付库 |
| OpenSpec | change delta + archive | 无角色、无项目层、无阶段门禁 |
| BMAD | 任务卡/交接/验收、角色边界 | 多具名角色、重流程 |
| Kiro | EARS 可测试验收、需求 ID、任务依赖 | IDE 绑定、单特性闭环 |
| cc-sdd | 文件边界、独立 reviewer | 命令与 skill 堆叠 |
| Agent OS | 分层上下文、standards 按需注入 | 无版本/发布门禁 |
| meta-flow v0 | 证据链、门禁、追踪矩阵、验收独立性 | CP0–CP8、CR/ledger/projection、超长文档、自治理 |

原则：只保留能直接降低交付风险、支撑验收或追踪的机制；不恢复 v0 的过程仪式。

---

## 2. 三角色

### 2.1 角色表

| 角色 | 中文 | 面向 | 核心职责 | 可写范围 | 禁止 |
|---|---|---|---|---|---|
| `meta-maintainer` | 维护者 | 工作区 / 工具 | 建仓、安装 agent、`mf doctor/upgrade`、跨仓健康；在工具源码仓维护 CLI/模板/测试/发布 | 工作区清单、agent 安装、工具源码 | 需求、路标、任务验收、交付代码 |
| `meta-manager` | 项目管理者 | 用户 | 需求对齐、模块规划、路标、版本、五阶段、规范、任务卡、wave 规划、验收、路标刷新 | `contracts/` 全部；任务卡与验收记录 | 交付库源码；事后修改验收标准 |
| `meta-worker` | 执行者 | 任务卡 | 领取任务包、执行、自验、写交接、提交证据 | 自己交付库的 `allowed_paths`；自己的任务状态 | 契约库、其他交付库、路标/需求/阶段；直接问用户 |

### 2.2 两个作用域的 maintainer

`meta-maintainer` 有两个作用域，同一角色定义：

1. **工作区维护者**：工作区根目录。负责两仓初始化、agent 安装、工具升级、`mf doctor`、跨仓健康。不碰项目需求和交付代码。
2. **工具维护者**：meta-flow 源码仓。负责 CLI、模板、agent 定义、安装器、测试、版本发布。手动安装，不由 `mf setup` 自动安装。

### 2.3 目录级默认角色

平台事实：Claude Code 没有“按 cwd 自动切换主 agent”的原生开关。v1 用三层实现等价效果：

| 层 | 机制 | 作用 |
|---|---|---|
| 1 | 目录级 `CLAUDE.md` / `AGENTS.md` | 根目录 = maintainer；`contracts/` = manager；`deliveries/**` = worker。子目录文件显式声明父级角色不适用。 |
| 2 | SessionStart hook | 读取 cwd，写 `.meta-flow/session-role.json`，打印角色横幅；agent 第一条规则是读取它。 |
| 3 | CLI 强制 | `mf` 每个命令检查 cwd、`MF_ROLE`、路径白名单；越权命令拒绝。 |

| 目录 | 默认角色 | 允许 | 禁止 |
|---|---|---|---|
| 工作区根目录 | `meta-maintainer` | `mf init/setup/doctor/upgrade/agent/worker install`、工作区清单 | `mf req`、`mf roadmap`、`mf task accept`、改 contracts/deliveries |
| `contracts/` | `meta-manager` | 契约库读写、任务卡、验收、wave 规划 | 交付库源码 |
| `deliveries/**` | `meta-worker` | 任务包读取、`allowed_paths` 内写入、任务提交 | 契约库、其他交付库、路标/需求 |

补充：

- `mf role` 显示当前目录推导出的角色。
- `mf status --role` 可按角色裁剪视图。
- 如果平台支持指定主 agent 的启动参数，`mf claude` 启动器可作为可选硬入口；不作为默认路径。
- 角色路由的最终安全边界在 CLI 和 hook，不在 agent 名字。

### 2.4 设计工作：任务类型，不新增角色

设计是工作类型，不是权限边界。v1 先不加 `meta-designer`。

- 设计任务使用 `kind: design`，由 `meta-worker` 执行。
- 输出写 `contracts/architecture/drafts/<task-id>/`（任务卡显式允许）。
- manager 验收后，把草案提升为 `contracts/architecture/` 的正式文档。
- 高风险设计加一个 `kind: review` 任务，由另一个 worker 独立评审。
- 如果 R2 发现设计长期占满 manager，再引入可选的 `meta-designer`，权限限定为架构/规格草案，不碰需求、路标、任务、验收。

设计任务验收清单：

1. 需求覆盖（REQ ID 逐条映射）。
2. 候选方案与 trade-off。
3. 接口/数据契约。
4. 风险与缓解。
5. 可测试性。
6. 与现有架构/ADR 一致性。
7. 迁移/回滚（如适用）。

### 2.5 平台支持节奏

| 平台 | R1 | R2 |
|---|---|---|
| Claude Code | ✓ | ✓ |
| DeepSeek Harness (DSH) | - | ✓ |
| Codex | - | ✓ |

R1 只实现 Claude Code 适配；R2 增加 DSH 与 Codex。角色定义、任务卡、契约、CLI 保持平台无关；平台差异只放在安装器/路径适配层，避免把 Claude 特有行为写进核心。R1 的 `agents/*.md` 保持 Claude 可安装格式；R2 拆出 canonical 角色正文与平台 frontmatter。

---

## 3. 工作区与仓库

### 3.1 项目工作区布局

项目根是容器目录，不是 git 仓；contract 仓和子项目各自是独立 git 仓库：

```text
<project-root>/
├── CLAUDE.md                  # manager；@<project>-contract/workspace/CLAUDE.md
├── README.md                  # 软链或生成副本
├── mf.workspace.yaml          # 从 contract/workspace 生成
├── .claude/
│   ├── agents/manager.md
│   ├── agents/maintainer.md   # 可选
│   └── settings.json          # {"agent":"manager"}
├── .meta-flow/
│   ├── install.yaml           # 安装记录，供卸载
│   └── workspace.yaml         # 本工作区状态
├── <project>-contract/        # git repo A：契约库
│   ├── workspace/
│   │   ├── CLAUDE.md          # canonical 根配置
│   │   ├── README.md
│   │   └── mf.workspace.yaml
│   ├── project/ roadmap/ requirements/ architecture/ specs/
│   ├── standards/ templates/ tasks/ dev-records/ verification/
│   ├── handoffs/ reviews/ bugs/ knowledge/ policies/ state/ archive/
│   └── .meta-flow/role.yaml
└── frontend/                  # git repo B：子项目
    ├── CLAUDE.md
    ├── .claude/agents/worker.md
    ├── .claude/settings.json  # {"agent":"worker"}
    ├── .meta-flow/install.yaml
    ├── delivery.yaml
    └── src/ tests/ release/
```

为什么是 contract + 子项目多仓：

- contract 仓是项目公共真相和跨库集成点。
- 每个子项目是独立 git 仓库和独立交付单元，有自己的 remote、版本、发布。
- 根目录只是容器和启动入口；不创建 `contracts/` 或 `deliveries/` 目录。
- 根 `CLAUDE.md` 用官方 `@` 导入 contract/workspace/CLAUDE.md；README 用软链或生成副本。
- 每个项目/子项目都有 `.meta-flow/install.yaml`，`mf uninstall claude` 按记录卸载。
- meta-flow 自身只有一个交付物：CLI 包 + agents/templates；不使用 contract/子项目布局。

### 3.1.1 接入已有 contract（workspace attach）

`mf workspace init` 只适用于新建 contract。已有 contract（存量项目迁移）使用
`mf workspace attach --name <项目> --contract-dir <contract>`：

- 只导入 contract 的路标/阶段/版本/workspace 注册与子项目登记，生成根
  `.meta-flow/workspace.yaml`、`mf.workspace.yaml`、CLAUDE/README 链接并登记
  install.yaml；必要时补齐缺失的 `workspace/CLAUDE.md`、`workspace/README.md`、
  `workspace/mf.workspace.yaml`、`.meta-flow/role.yaml`、`state/current.json`。
- 不覆盖已有 contract 内容，不复制任何源码/实现；已注册项目 id/名称冲突、
  根工作区已存在、目标不是 contract 时显式报错。
- 接入后 `mf workspace link` 仍可重建根链接；`mf workspace attach` 不初始化
  git、不添加 remote（contract 仓的 git 由原项目维护）。

### 3.2 契约库职责

> 路径映射：本章旧称 `contracts/`，当前实现为 `<project>-contract/`；内部结构相同。

契约库存放：

- 项目元数据、模块/交付库注册表、当前路标与阶段。
- 项目计划 `PROJECT-PLAN.md`：过程、过程交付件、最终交付件能力。
- 路标、需求、变更单、追踪矩阵。
- 16 份项目规范。
- 系统架构图、ADR、端到端设计。
- 端到端规格、跨交付库接口/数据契约。
- 任务卡、验收记录、交接副本、事件 ledger。
- 版本结束归档。

契约库不存放：

- 交付库的私有源码、构建产物、私有实现设计。
- 交付库的用户手册/发布说明正文（副本或引用可以）。

### 3.3 交付库职责

每个交付库是完整交付单元：

- 源码与测试。
- 构建/发布产物。
- `RELEASE-NOTES.md`。
- `USER-MANUAL.md`。
- `delivery.yaml`：标识、版本、责任、引用的契约、产物清单、文档路径、仓库位置。

交付库之间不直接引用；共享接口/数据契约必须放契约库。

### 3.4 跨库信息流

```text
manager 在 contracts 写任务卡与契约
        │
        ▼
mf task show --packet  →  worker 只看到任务包
        │
        ▼
worker 在 delivery 内执行、写交接与证据
        │
        ▼
mf task submit  →  证据/交接摘要固化到 contracts/verification 与 contracts/handoffs
        │
        ▼
manager 在 contracts 验收，mf task accept/reject
        │
        ▼
mf task prompt 生成下一任务提示词
```

契约库是消息总线；manager 不读交付库源码，worker 不读契约库全文。

### 3.5 上下文隔离三层

1. **角色会话隔离**：根目录、`contracts/`、`deliveries/` 三个入口，各自只有自己的角色指令和读写白名单。
2. **任务上下文隔离**：`mf task show --packet` 只返回任务卡 + 声明的契约片段 + 允许路径；`mf task submit` 把证据摘要和交接固化进契约库。
3. **路径守卫**：CLI 角色守卫拦截越权命令；`mf task submit` 用任务启动快照校验
   `allowed_paths`/`forbidden`，越界拒绝；同一工作区并行任务按任务活动窗口隔离，
   只把其他重叠任务 allowed_paths 内的变更排除出本任务 diff，单任务/非活动改动仍
   拒绝；安装时写入 PreToolUse hook（`mf hook pretool`）拦截越界
   Read/Write/Edit 与 Bash 路径访问；Bash 展开 `$HOME`/环境变量并递归解析
   `sh -c`/`bash -c`、`eval`、`source`/`.` 与进程替换 `<(...)`/`>(...)`，转义变量
   不得绕过；命中契约/交付/读预算时 deny；无法安全解析且涉及路径的读写保守拒绝；
   allow/deny（role/task/path/reason/tool）写 READ-LOG 审计。
   worker 提交后仍可写本地 `.meta-flow/improvements/MFP-*.yaml`（受控白名单/审计），
   其他 deny 区不放宽。
   worker 无交付根绑定时，任务命令必须用 `--project-dir` 指定交付库，guard 同规则。

这三层比“多拆几个仓库”更有效地防止幻觉和上下文污染；仓库数量只解决 git/发布边界。

### 3.6 项目制品清单

> 路径映射：本章旧称 `contracts/`，当前实现为 `<project>-contract/`；内部结构相同。

| 制品 | 路径 | 所有者 | 创建时机 | 用途 |
|---|---|---|---|---|
| 项目计划 | `contracts/project/PROJECT-PLAN.md` | manager | init / P1 | 目标、最终交付件能力、过程、交付库 |
| 初始化清单 | `contracts/project/INIT-CHECKLIST.md` | manager | init | 初始化逐项确认 |
| 路标 | `contracts/roadmap/ROADMAP.yaml` | manager | init / P1 | R1/R2 目标、范围、进入退出 |
| 版本计划表 | `contracts/roadmap/R{n}-PLAN.md` | manager | P1 | 里程碑、阶段、交付件、时间、风险 |
| 阶段计划 | `contracts/roadmap/phases/R{n}-P{n}-PLAN.md` | manager | 每阶段进入 | 阶段目标、WBS、任务、验证计划 |
| 阶段报告 | `contracts/roadmap/phases/R{n}-P{n}-REPORT.md` | manager | 每阶段退出 | 目标核对、验证结果、调整建议 |
| 需求 | `contracts/requirements/REQUIREMENTS.yaml` | manager | P1 | REQ 基线 |
| 变更 | `contracts/requirements/changes/CHG-*.md` | manager | 任意 | 基线后变更 |
| 追踪矩阵 | `contracts/requirements/TRACE.md` | manager | 生成 | REQ→SPEC→TASK→DEV→VR→BUG→RELEASE |
| 规格 | `contracts/specs/SPEC-*.md` | manager/design 任务 | P2 | 可验证规格 |
| 设计 | `contracts/architecture/DESIGN-*.md`、`ADR-*.md` | manager/design 任务 | P2 | 架构、接口、数据、决策 |
| 任务卡 | `contracts/tasks/R{n}/P{n}/T*.yaml` | manager | P3 | 可执行任务 |
| 开发记录 | `contracts/dev-records/T*.md` | worker | P3 | 实现摘要、决策、测试、偏差 |
| 验证记录 | `contracts/verification/VR-*.yaml` | manager/verifier | P3/P4 | 分层验证证据 |
| 交接文档 | `contracts/handoffs/T*.md` | worker | P3 | 完成摘要、证据、未决问题 |
| 缺陷 | `contracts/bugs/BUG-*.yaml` | manager | P3/P4 | 缺陷生命周期 |
| 知识 | `contracts/knowledge/KNOWLEDGE.yaml` | manager | 任意 | 术语、行为、约定、偏好、复盘 |
| 模板 | `contracts/templates/*` | manager | init | 全部制品的模板 |
| 发布说明/用户手册 | `deliveries/<id>/...` | worker/manager | P5 | 交付文档 |

`mf init` 在 `contracts/templates/` 放入：`INIT-CHECKLIST.md`、`ROADMAP-PLAN.md`、`PHASE-PLAN.md`、`PHASE-REPORT.md`、`REQUIREMENT.md`、`SPEC.md`、`DESIGN.md`、`ADR.md`、`TASK.yaml`、`DEV-RECORD.md`、`VERIFICATION-RECORD.yaml`、`HANDOFF.md`、`CHG.md`、`REVIEW.md`。manager 可以项目化修改，worker 只读。

### 3.7 读写范围与上下文控制

目标：manager 能看到长期共享真相和当前版本工作集；worker 只看到 state 与任务相关文档；历史版本默认不读；热状态保持小。

#### 3.7.1 文档分层

| 层 | 内容 | 默认读取 | 写入 | 生命周期 |
|---|---|---|---|---|
| **A 长期共享真相** | PROJECT-PLAN、ROADMAP、REQUIREMENTS、ARCHITECTURE、SPECS、STANDARDS、KNOWLEDGE | manager 读索引 + 相关文档；worker 只读任务包片段 | manager；design 任务写 draft | 跨版本保留，用 status/roadmap/supersedes 标记 |
| **B 当前版本工作集** | 当前 R 的阶段计划/报告、任务卡、开发记录、验证记录、交接、缺陷 | manager 默认；worker 任务相关 | manager/worker 按角色 | 版本关闭后归档 |
| **C 冷历史** | `contracts/archive/R{n}/` | 默认不读；`mf archive` 显式查询 | 只读 | 归档 |
| **D 热状态** | `contracts/state/current.json` | 每次会话读 | 仅 CLI | 派生，≤8KB |
| **E 审计日志** | `contracts/state/ledger.ndjson`、`READ-LOG.ndjson` | `mf log` 按需 | 仅追加 | 永久 |

#### 3.7.2 角色读写矩阵

| 路径 | manager | worker | maintainer |
|---|---|---|---|
| `contracts/project/**`、`roadmap/**`、`requirements/**`、`architecture/**`、`specs/**`、`standards/**`、`knowledge/**` | 读写 | 只读任务包声明的片段 | 不读 |
| `contracts/tasks/R{current}/**` | 读写 | 只读自己的任务 | 不读 |
| `contracts/dev-records`、`verification`、`handoffs`、`bugs` 的当前 R | 读写 | 写自己的交付库副本，`mf` 固化 | 不读 |
| `contracts/archive/**` | 默认不读；显式查询 | 禁止 | 不读 |
| `contracts/state/current.json` | 读 | 读 worker 视图 | 读工作区摘要 |
| `deliveries/<id>/src/**` | 禁止 | 读写 `allowed_paths` | 禁止 |
| `deliveries/<id>/delivery.yaml`、证据 | 只读 | 写自己的 | 不读 |

#### 3.7.3 任务包

`mf task show --packet` 只输出：

- 任务卡
- `inputs` 声明的 REQ/SPEC/DESIGN/标准/知识片段
- `allowed_paths` / `forbidden`
- `must_read` / `may_read` / `do_not_read`
- budget（默认 10 文件 / 64KB）
- `packet_digest`

不包含完整路标、完整需求、完整架构、归档或其他交付库。

#### 3.7.4 热状态

`contracts/state/current.json` 只存指针和计数，不存正文：

```json
{
  "schema": 1,
  "project_id": "demo",
  "roadmap": "R1",
  "phase": "P3",
  "version": "1.0.0-alpha.3",
  "counts": {"ready": 2, "in_progress": 3, "submitted": 1, "open_bugs": 2},
  "active_tasks": ["R1-P3-T013"],
  "next_action": {"type": "accept", "task": "R1-P3-T012"},
  "updated_at": "...",
  "state_digest": "..."
}
```

- ≤8KB；截断时保留计数与 `active_tasks_total`，写 `state.truncate` 审计事件；完整列表从任务卡或 `mf task summary` 重建。
- 修订历史只进 ledger；`HISTORY.md` 按需生成。
- 缺失或损坏时从 ROADMAP/tasks/阶段 handoff 重建。
- worker 视图按 delivery 过滤 `active_tasks`。

#### 3.7.5 归档

- `mf roadmap close R{n}` 把当前版本的 tasks、phase plans/reports、verification、bugs、release 清单和需求快照迁入 `contracts/archive/R{n}/`，生成 `INDEX.md`。
- 长期共享文档不移动，只更新 `status`/`roadmap`/`supersedes`。
- 活动文档不得引用归档；`mf doctor` 检查。
- 读归档用 `mf archive show R{n} --reason <reason>`，写 READ-LOG；直接 Read 由 PreToolUse hook 拒绝。
- 默认列表（需求/缺陷/验证）只读当前路标；历史用 `--all`。

#### 3.7.6 读扩展

默认只读 `must_read` / `may_read`；需要更多时：

```bash
mf context expand <path> --reason <reason>
```

允许的 reason：`packet_missing`、`field_conflict`、`schema_validation_failed`、`human_audit`、`summary_insufficient`。

- 记录到 `READ-LOG.ndjson`：时间、角色、任务、路径、原因、字节数；不记录内容。
- expand 是预算外的受控补读：单文件不超过 256KB；worker 仅可 expand 活动任务
  bundle、评审任务的目标 bundle、返工任务的 review 输出，或 allowed_paths/
  review_scope 内交付文件；契约基线、其他任务与 archive 不因此放宽。
- archive 只允许 manager。
- `mf context show` 显示热区文件大小、总量和预算；worker 显示活动任务 bundle。
- `mf log` / `mf context log` 从文件尾部读取，不加载完整 ledger。

#### 3.7.7 强制机制

- **CLI**：角色矩阵守卫；`mf context`、`mf archive`、`mf status`；路径/预算校验。
- **Hook**：安装 `PreToolUse` → `mf hook pretool`；拦截越界 Read/Write/Edit/Bash，
  manager 直读 archive、worker 读完整契约/其他 bundle、越界写交付源码；Bash 路径策略
  与读预算同 Read，展开变量并递归解析嵌套 shell、eval/source/进程替换，无法安全解析
  时保守拒绝；allow/deny 持久化 READ-LOG（role/task/path/reason/tool，命令脱敏），
  可用 `mf context log` 查询。deny 输出角色/当前任务/lease/allowed_paths 与合法通道；
  提交后编辑需 manager reject 后 `mf task start`。本地 MFP 是受控白名单。
- **Agent 提示**：read allowlist + “先 packet 后文档”。
- **标准**：`CONTEXT.md`；策略：`contracts/policies/CONTEXT-POLICY.yaml`；分层：hot / warm / cold。

#### 3.7.8 参考与取舍

| 来源 | 借鉴 | 不照搬 |
|---|---|---|
| meta-flow v0 | `must_read` / `allowed_reads` / `do_not_read_by_default`、读扩展理由、5 对象限制 | context capsule/ledger/projection 全套 |
| Claude Code | CLAUDE.md 层级、hooks、目录级作用域 | 无 |
| Cursor rules | glob + 激活模式（always/auto/manual） | 无 |
| GitHub Copilot instructions | `applyTo` glob | 无 |
| Spec Kit | constitution 常读、feature specs 按需 | 单特性 |
| OpenSpec | 当前 specs + changes / archive | 无角色 |
| BMAD | story 文件自包含上下文 | 重流程 |
| Agent OS | 三层上下文注入 | 无版本门禁 |
| Anthropic context engineering | just-in-time retrieval、compaction、structured notes、sub-agents | 无 |

### 3.8 版本、阶段、任务工作区

contract 仓按“版本 → 阶段 → 任务”分层：

```text
contracts/
├── state/{current.json,ledger.ndjson,READ-LOG.ndjson}
├── project/{PROJECT-PLAN.md,INIT-CHECKLIST.md}
├── roadmap/
│   ├── ROADMAP.yaml
│   └── R1/
│       ├── PLAN.md
│       ├── CLOSE.md
│       ├── HANDOFF-TO-R2.md
│       └── phases/
│           ├── P1/{PLAN.md,REPORT.md,HANDOFF-TO-P2.md}
│           ├── P2/{PLAN.md,REPORT.md,HANDOFF-TO-P3.md,tasks/}
│           ├── P3/{PLAN.md,REPORT.md,HANDOFF-TO-P4.md,tasks/,verification/,reviews/,bugs/}
│           ├── P4/{PLAN.md,REPORT.md,HANDOFF-TO-P5.md,tasks/,verification/,reviews/,bugs/}
│           └── P5/{PLAN.md,REPORT.md,tasks/,verification/,reviews/,bugs/}
├── requirements/{REQUIREMENTS.yaml,INDEX.md,changes/}
├── architecture/{INDEX.md,DESIGN-*.md,ADR-*.md,drafts/}
├── specs/
├── standards/ templates/ knowledge/ policies/
└── archive/R1/    # 版本关闭后从 roadmap/R1/ 移入
```

任务工作区：

```text
phases/P3/tasks/T001/
├── TASK.yaml
├── packet.md              # mf task show --packet
├── evidence/
├── dev-record.md          # worker1
├── handoff.md             # worker1
├── review.md              # worker2
├── review-handoff.md      # worker2
└── acceptance.md          # manager
```

- 任务 bundle 是跨角色唯一接口；worker 不读其他任务、阶段或版本。
- 阶段退出写 `HANDOFF-TO-P{next}.md`；下一阶段默认只读该 handoff，不读上一阶段全过程。
- 版本关闭把 `roadmap/R{n}/` 移入 `archive/R{n}/`；下一版本默认只读 `HANDOFF-TO-R{n+1}.md`。
- 实现状态：任务/评审命令与 phase 工作区在 R0.4 落地；当前 contract 已有扁平 `tasks/`、`dev-records/` 等目录，R0.4 迁移到本结构。

---

## 4. 版本与路标

### 4.1 双轨

| 对象 | 编号 | 说明 |
|---|---|---|
| 工具 | SemVer | `meta-flow` 自身：`v1.0.0`、`v1.1.0`、`v2.0.0` |
| 路标 | `R{n}` | 规划单位：`R0`、`R1`、`R2`；可选年份前缀 `2026.R1` |
| 项目交付 | SemVer | 项目版本 = 路标版本：`R1 → 1.x.y` |
| 交付库 | SemVer | 仅用于被管理项目；`project.yaml.version_policy` 决定 `same-major` / `exact` / `independent`；meta-flow 自身交付物是 CLI 包，版本 = 工具 SemVer |
| 阶段预发布 | SemVer prerelease | `1.0.0-alpha.N`（P3）、`-beta.N`（P4）、`-rc.N`（P5） |
| 任务 | 复合 ID | `R1-P3-T013` |
| 需求 | 稳定 ID + 路标字段 | `REQ-0001`，`roadmap: R1` |
| 变更 | `CHG-{序号}` | `CHG-0001` |
| 外部合同映射 | 可选 | `V01R01C00` 等，仅写入发布说明，不参与内部排序 |

### 4.2 映射规则

> **路标 `R{n}` 拥有主版本号 `n`。`R{n}` ↔ `n.x.y`。**

| 路标 | 版本范围 | 首发 | 阶段预发布 | 补丁 |
|---|---|---|---|---|
| R0 骨架 | `0.x.y` | `0.1.0` | `0.1.0-alpha/beta/rc.N` | `0.1.x` |
| R1 MVP | `1.x.y` | `1.0.0` | `1.0.0-alpha/beta/rc.N` | `1.0.x` |
| R2 规模化 | `2.x.y` | `2.0.0` | `2.0.0-alpha/beta/rc.N` | `2.0.x` |

升降规则：

- 破坏性变更 → 新路标，MAJOR + 1。
- 向后兼容新增 → 同一路标 MINOR + 1。
- 修复 → PATCH + 1，不新开路标。
- 路标内不允许破坏性变更。

`contracts/roadmap/ROADMAP.yaml` 显式记录：

```yaml
schema: 1
roadmaps:
  - id: R1
    title: MVP
    status: active
    version_major: 1       # 项目版本策略：声明后 release freeze 以它为准
    version_minor: 0
    version_range: "1.x"
    version_target: "1.0.0"
    goal: ...
    entry_criteria: [...]
    exit_criteria: [...]
    non_goals: [...]
  - id: R2
    title: 规模化
    status: planned
    version_range: "2.x"
    version_target: "2.0.0"
```

`mf release freeze` 优先按 `version_major`（其次 `version_range`）校验；未声明时才回退
`R{n}=MAJOR`。因此可以声明 R0 ↔ V1 1.0.x 这类项目映射；未声明的 MAJOR 不一致默认
拒绝。`--force` 仅用于可审计例外，必须带 `--reason` 与 `--approved-by`，并把
reason/approver/version 写入发布清单 `override` 与 ledger（BUG-0011/MFP-0006）。

### 4.3 外部版本映射

如果客户合同要求 `V01R01C00`：

```yaml
external_versions:
  - roadmap: R1
    project_version: 1.0.0
    external: V01R01C00
```

`external` 只出现在发布说明书和合同文档，不参与 CLI 排序、依赖解析或 git tag。

---

## 5. 五阶段与门禁

### 5.1 阶段表

| 阶段 | 目标 | 进入条件 | 退出条件 | 主要产出 | 非目标 |
|---|---|---|---|---|---|
| **P1 计划** | 端到端计划 | 需求草案 + 路标草案 | 用户确认；REQ 覆盖 R 范围；任务可估算 | 计划、需求基线、路标映射、验收策略 | 详细架构 |
| **P2 设计** | 规格与架构基线 | P1 退出 | 设计评审通过；接口/数据/测试设计可实施 | SPEC、DESIGN、ADR、TEST-PLAN | 产品代码 |
| **P3 实施** | 按任务卡交付 | P2 退出 | 所有任务 PASS 或 WAIVED；无阻塞缺陷 | 代码、测试、验收记录 | 发布 |
| **P4 试运行** | 端到端验证与用户试用 | P3 退出 | 回归通过；用户试用通过；缺陷关闭/接受 | 验证报告、UAT、回归记录 | 新增范围 |
| **P5 发布** | 发布与归档 | P4 退出 | 发布清单完成；版本冻结；用户批准；路标刷新 | 发布说明、用户手册、release.yaml、R 关闭报告 | 下一版本开发 |

### 5.2 用户门禁

| 门 | 是否必须 | 说明 |
|---|---|---|
| 路标规划（R） | 必须 | 用户确认目标、范围、非目标、版本目标 |
| P1 退出 | 必须 | 用户确认端到端计划 |
| P2 退出 | 必须 | 用户确认关键设计、接口与取舍 |
| P3 退出 | 不需要用户逐卡 | manager 逐卡验收；阶段报告汇总 |
| P4 退出 | 必须 | 用户试用验收 |
| P5 退出 | 必须 | 用户批准发布 |

一个版本 3–4 次人工门，避免门禁疲劳。

### 5.3 阶段报告

每个阶段结束生成 `PHASE-REPORT`：

```text
# PHASE-REPORT R1-P3
1. 阶段目标核对（逐条目标 → 达成/未达成/证据）
2. 需求覆盖（REQ → 任务 → 验收）
3. 交付物与证据清单
4. 未决问题、风险、技术债
5. 下一阶段计划调整建议
6. 路标影响与刷新建议
7. 用户确认记录
```

`mf phase review` 生成草案；manager 补充判断；用户确认后 `mf phase exit` 记录门禁并把当前阶段置为 `exited`，再由 `mf phase enter` 推进到下一阶段。`--force` 只能绕过任务/缺陷/设计物等技术校验，不能绕过用户门禁。

### 5.4 路标刷新

版本结束固定动作：

1. `mf phase exit --approved-by <用户>` 完成 P5 退出（阶段置为 `exited`）。
2. `mf release freeze` 校验 P5 门禁后写发布清单。
3. `mf roadmap close R1`：校验 P5 退出/用户批准/发布冻结，核对 REQ 状态、生成 R1 关闭报告、未完成项转入 R2/backlog。
4. `mf roadmap plan R2`：manager 起草下一路标目标/范围/进入退出条件，用户确认。
5. `mf status` 显示新路标。

### 5.5 项目过程与交付件规划

manager 在 P1 必须与用户确认并写入 `contracts/project/PROJECT-PLAN.md`：

1. 项目目标、成功指标、非目标。
2. 最终交付件清单与能力：每个交付件“能做什么”、对应 REQ、验收方式。
3. 交付库划分：职责、最终产物、版本策略。
4. 过程计划：P1–P5 每阶段的目标、过程交付件、退出条件。
5. 能力地图：能力 → REQ → 验收场景 → 交付件。
6. 风险、假设、变更记录。

门禁：

- P1 退出前用户确认 PROJECT-PLAN。
- 每个阶段退出时核对本阶段过程交付件。
- P5 退出时逐项核对最终交付件能力；缺项必须返工或由用户显式接受。

版本策略写在 `project.yaml.version_policy`：

| 值 | 含义 |
|---|---|
| `same-major` | 交付库与项目同 MAJOR（R1 默认） |
| `exact` | 交付库版本必须等于项目版本 |
| `independent` | 交付库完全独立，需在契约库声明兼容范围（R2） |

### 5.6 项目初始化检查清单

manager 在 init/P1 必须逐项完成并写入 `contracts/project/INIT-CHECKLIST.md`：

1. 项目目标、范围、非目标、成功指标已确认。
2. `PROJECT-PLAN.md` 已填写：最终交付件与能力、交付库、过程、能力地图。
3. 交付库与 `version_policy` 已确认。
4. `ROADMAP.yaml` R1 与 `R1-PLAN.md` 已确认：里程碑、阶段、交付件、时间、风险。
5. 需求基线满足 DoR，并关联路标。
6. P1–P5 阶段计划已生成，含过程交付件与退出条件。
7. 验证计划已生成：L1/L2/L3 分层、证据、追踪矩阵。
8. `contracts/templates/` 已就位；worker 只读。
9. 任务就绪标准、验收规则、用户门禁已确认。
10. 初始术语/偏好已记录到 `KNOWLEDGE.yaml`。
11. 用户确认初始化结果；`mf doctor` 通过。

未完成项不得进入 P1 退出。

---

## 6. 需求与追踪

### 6.1 REQ 对象

```yaml
id: REQ-0001
title: 用户可以初始化工作区
source: user
priority: must            # must|should|could
status: accepted          # proposed|accepted|in_roadmap|in_progress|verified|released|deferred
roadmap: R1
acceptance:
  - 初始化后存在 contracts/ 与 deliveries/
  - mf doctor 通过
trace:
  specs: [SPEC-INIT-001]
  tasks: [R1-P3-T001]
  verification: [VR-0001]
```

需求质量（DoR）：

- 单一、明确、可验收；有来源、优先级、范围、非目标、依赖。
- 验收标准可执行/可观察，禁止“优化”“更好”等不可判定词。
- 每条需求关联路标、规格、任务、验证。
- 不满足 DoR 不得进入 P1 基线。

### 6.2 追踪矩阵

`mf req trace REQ-0001` 输出：

```text
REQ-0001 → R1 → SPEC/DESIGN → TASK → DEV-RECORD → VR-L1/L2/L3 → BUG → RELEASE
```

路标关闭时，`mf roadmap close` 检查每条 REQ 是否处于 `verified/released/deferred`，否则阻止关闭或要求显式降级。

### 6.3 变更单

基线后的需求变更使用 `CHG-{序号}`：

```yaml
id: CHG-0001
title: 增加离线安装
reason: 客户现场无网络
affected: [REQ-0007, SPEC-INSTALL-001]
impact: 中
decision: accepted        # proposed|accepted|rejected|deferred
approved_by: user
```

变更单放 `contracts/requirements/changes/`；版本结束时归档到 `contracts/archive/R{n}/changes/`。

---

## 7. 任务卡与并行编排

### 7.1 任务卡

```yaml
id: R1-P3-T013
title: 实现状态机
kind: implement           # implement|design|verify|document|review|fix
delivery: frontend
wave: W2
depends_on: [R1-P3-T010]
status: ready             # draft|ready|in_progress|submitted|accepted|rejected|cancelled
inputs:
  contracts: [SPEC-CLI-001]
  design: [DESIGN-STATE-001]
  standards: [TASK-CARD, ACCEPTANCE]
allowed_paths:
  - src/state/**
  - tests/state/**
forbidden:
  - contracts/**
  - ../backend/**
risk: medium
authorization:
  network: false
  production_write: false
  credentials: false
deliverables:
  - path: src/state/machine.py
  - path: tests/state/test_machine.py
acceptance:
  - id: A1
    method: automated
    command: uv run pytest tests/state/test_machine.py
    expect: exit_code=0
  - id: A2
    method: artifact
    target: src/state/machine.py
    expect: 状态转换枚举与 SPEC-CLI-001 一致
  - id: A3
    method: demonstration
    steps: [mf task start R1-P3-T013, mf task submit R1-P3-T013]
    expect: 状态依次为 in_progress/submitted
handoff: required
lease:
  owner: null
  expires_at: null
```

### 7.2 任务类型

| kind | 用途 | 典型产出 |
|---|---|---|
| `implement` | 代码/配置实现 | 源码、测试、构建脚本 |
| `design` | 架构/规格设计 | `contracts/architecture/drafts/<task>/` 草案 |
| `verify` | 独立验证 | 验证报告、证据 |
| `document` | 发布说明/用户手册 | `RELEASE-NOTES.md`、`USER-MANUAL.md` |
| `review` | 同行评审 | 评审报告 |
| `fix` | 返工 | 修复与回归证据 |

`verify` 和 `review` 必须派给未参与实现的另一个 worker。

### 7.3 任务状态机

```text
draft --(manager ready)--> ready --(worker start)--> in_progress
in_progress --(worker submit)--> submitted
submitted --(manager accept)--> accepted
submitted --(manager reject)--> rejected --(worker start)--> in_progress
ready --(manager reject/withdraw 自持 review/verify/document/decision)--> cancelled|rejected
```

角色权限：

| 动作 | manager | worker |
|---|---|---|
| create / plan / ready | ✓ | - |
| prompt / graph / accept / reject / release | ✓ | - |
| list / show | 全部 | 仅本交付库 |
| start / submit | ✓（仅自持 review/verify/document/decision；实现/设计仍 worker-only） | ✓ |
| 修改验收标准 | 禁止（只能返工/CHG） | 禁止 |

### 7.4 DAG、wave 与冲突检测

`mf task plan`：

1. 计算依赖图，拒绝环。
2. 把无依赖或依赖已 accepted 的任务列为 ready。
3. 按 `wave` 分组；同一 wave 内检查 `allowed_paths` 是否重叠。
4. 不同交付库的任务天然可并行；同一交付库内写路径重叠的任务串行。
5. 契约库写入只允许 manager；design 任务只写 draft 路径。

`mf task graph` 输出：

```text
W1: T010 (frontend) ✓
W2: T011 (frontend) ready | T013 (backend) ready | T014 (docs) ready
W3: T012 (frontend) blocked by T011
```

### 7.5 租约与并发

- `mf task start <id>` 写 lease：`owner`、`started_at`、`expires_at`。
- lease 未过期时，另一个 worker 不能 start。
- `mf task submit` 校验 lease owner 与证据。
- 超时或 worker 退出：manager 用 `mf task release <id> --force` 回收。
- `mf status` 显示活跃 lease、submitted 队列、阻塞任务。

### 7.6 交接文件

canonical 位置是任务 bundle 的 `handoff.md` 与 `dev-record.md`；交付库本地副本统一为
`.meta-flow/handoffs/<task-id>.md` 与 `.meta-flow/dev-records/<task-id>.md`，`mf task submit`
优先读 bundle，缺失时回退本地副本。流程文件由任务包 `process paths` 白名单授权，
与 `allowed_paths`/`forbidden` 独立；forbidden 只约束交付工作区路径。

```markdown
# HANDOFF R1-P3-T013

## 完成摘要
## 变更文件
## 验证结果（逐项对应 acceptance）
## 未决问题
## 下一步建议
## 证据索引
```

必需章节缺失时 `mf task submit` 拒绝。

### 7.7 验收协议

`contracts/standards/ACCEPTANCE.md` 规定：

1. **验收标准前置**：任务卡创建时写定，worker 不可修改。
2. **可判定**：每项必须有 method / command / expect / evidence；主观描述必须转成 artifact 或 demonstration。
3. **独立性**：worker 自验只作为提交证据；manager 必须独立重跑自动项、抽查证据。
4. **范围校验**：`mf task submit` 用任务启动快照比对 `allowed_paths`/`forbidden`，越界拒绝；并行任务按活动窗口隔离（其他重叠任务路径不计入本任务），单任务与非活动改动仍拒绝。
5. **证据绑定**：每条结果绑定证据文件 digest；证据缺失或不可复现不得 PASS。
6. **结论枚举**：`PASS / PASS_WITH_RISK / NEEDS_REWORK / BLOCKED`；`PASS_WITH_RISK` 必须写风险、影响和接受人。
7. **不可事后加项**：验收中发现问题只能返工并开新卡或 `CHG-*`，不得临时追加标准。
8. **阶段验收** = 任务验收汇总 + 阶段目标逐条核对 + 开放风险清单 + 用户确认（按门禁策略）。

验收方法：

| 方法 | 适用 | 证据 |
|---|---|---|
| automated | 代码/CLI/schema | 命令、退出码、日志 |
| artifact | 文档/设计/配置 | 文件 + schema/内容检查 |
| demonstration | 用户可见行为 | 步骤 + 观察结果 + 截图/录屏 |
| metric | 性能/覆盖率 | 指标报告 |

### 7.8 下一任务提示词

`mf task prompt <id>` 输出标准提示词：

```text
你是 meta-worker，负责 frontend 交付库。
任务：R1-P3-T014（wave W2）
工作目录：.../deliveries/frontend
第一步：运行 mf task show R1-P3-T014 --packet
允许写：src/state/**, tests/state/**
禁止：contracts/**、backend/**、其他任务路径
完成后：mf task submit R1-P3-T014 --handoff <contract-task-bundle>/handoff.md
（本地副本：.meta-flow/handoffs/R1-P3-T014.md）
```

manager 验收通过后，用 `mf task ready` 找解锁任务，再用 `mf task prompt` 生成下一条提示词。

### 7.9 缺陷跟踪

所有验证过程中发现的缺陷必须记录为 `BUG-*`，存放在 `contracts/bugs/`。缺陷是契约库的一等对象，不是任务卡里的备注。

#### 对象

```yaml
id: BUG-0001
title: 登录后状态未刷新
severity: blocker|critical|major|minor|trivial
status: open|triaged|in_progress|fixed|verifying|closed|reopened|deferred|wontfix
found_in:
  phase: P4
  task: R1-P4-T003
  verification: VR-0001
delivery: frontend
related_reqs: [REQ-0007]
environment: ...
steps: ...
expected: ...
actual: ...
evidence: [...]
fix_task: null
root_cause: null
changed_files: []
regression: []
resolution: null
```

#### 生命周期

```text
open → triaged → in_progress → fixed → verifying → closed
closed → reopened
open/triaged → deferred | wontfix（需理由和用户接受）
```

#### 与验证、任务联动

- `mf verify record --result FAIL` 必须带 `--bug BUG-*` 或 `--create-bug`；否则拒绝。
- `mf task reject` 若是交付行为缺陷，创建/关联 bug；只是未完成则写返工原因。
- 修复使用 `kind: fix` 任务，`fixes: [BUG-0001]`。
- fix 任务交接必须含 `## 根因`、`## 修复`、`## 回归证据`；`mf task submit` 校验。
- `mf task accept` 将 bug 置 `fixed`；`mf verify record --result PASS` 将 bug 置 `closed`。
- `mf phase exit P4` 检查 open blocker/critical；未关闭必须用户显式接受。
- `mf release freeze` 列出 fixed bugs 与 known issues；open blocker/critical 阻止发布。

#### CLI 与角色

| 命令 | manager | worker |
|---|---|---|
| `mf bug add/list/show/update/close` | ✓ | 只读本任务相关 |
| 交接 `## 缺陷` | 审核 | ✓ 上报 |

worker 不直接写契约库；在交接文件 `## 缺陷` 上报，由 manager `mf bug add` 记录。

#### 为什么不是 hook

缺陷有状态、链接、门禁和审计需求；hook 无法可靠判定“这是缺陷”或保存生命周期。hook 适合提醒，真相由 CLI 管理。

### 7.10 知识沉淀与纠正记录

manager 和 worker 都需要在与用户/上游交互中提炼知识，减少重复纠正，形成项目级默契。

#### 对象类型

| 类型 | 记录什么 | 示例 |
|---|---|---|
| `term` | 术语纠正 | “交付库”统一叫“交付库（delivery library）” |
| `behavior` | 行为纠正 | 用户说“先别写代码”时，先复述并确认 |
| `convention` | 项目约定 | 所有任务卡先写验收标准 |
| `preference` | 沟通/格式偏好 | 先给结论，再给理由 |
| `lesson` | 阶段/版本复盘 | 设计任务必须先确认接口契约 |

#### 存放

```text
contracts/knowledge/
├── KNOWLEDGE.yaml       # 结构化真相
├── KNOWLEDGE.md         # mf knowledge render 生成
└── LESSONS-R1.md        # 版本结束复盘
```

#### 记录时机与角色

- 用户纠正术语、行为、格式时，manager 立即 `mf knowledge add`。
- 用户拒绝方案并说明原因时，记录为 `behavior` 或 `convention`。
- 阶段结束 `mf phase review` 增加“用户纠正与知识沉淀”章节；版本结束 `mf roadmap close` 写 `LESSONS-R{n}.md`。
- worker 不直接写契约库；在交接 `## 纠正与经验` 上报，manager 审核后合并。
- 知识条目必须有 `source`（user/manager/worker）、日期、上下文。

#### 读取与注入

- manager 会话启动时读取 `KNOWLEDGE.md` 摘要。
- `mf task show --packet` 按交付库、项目、路标和任务相关性注入术语/约定；显式
  `project`/`delivery`/`roadmap` 不匹配即跳过；裸任务 ID（如 T013）若同时出现外部
  项目名，不与当前项目的同名任务匹配（MFP-0007 A1）。
- SessionStart hook 打印最近纠正、开放 bug 摘要；hook 只做注入，不做语义捕获。

#### 总结提炼

- `mf knowledge render` 生成人类可读版本。
- `mf phase review` 的 PHASE-REPORT 包含“用户纠正与知识沉淀”章节。
- `mf roadmap close` 生成 `LESSONS-R{n}.md`，作为下一路标输入。

#### 为什么不是纯 hook

用户纠正是自然语言，hook 无法可靠识别语义；记录由 agent 指令 + CLI 完成，hook 只负责把已有知识注入会话。

### 7.11 分层验证与追踪

验证必须分层，三层都要，不能互相替代：

| 层 | 验证对象 | 要回答的问题 | 主要证据 | 门禁 |
|---|---|---|---|---|
| **L1 实现验证** | worker 的实现 | 代码是否正确、健壮、符合开发规范？ | 单测、集成测试、lint、build、开发记录 | `task accept` |
| **L2 设计验证** | 设计规格 | 实现是否符合 SPEC/DESIGN/接口/数据契约？ | 契约测试、schema 校验、接口测试、设计评审 | P3 退出 |
| **L3 需求验证** | 原始需求 | 用户要的能力是否真的可用？ | 验收场景、E2E、UAT、演示 | P4/P5 退出 |

- L1 通过不代表 L2/L3 通过；L3 通过也不能替代 L1/L2。
- `mf verify record --layer implementation|design|requirement`。
- 验证记录 `VR-*` 必须写 layer、scope、requirement_refs、design_refs、task_refs、method、result、evidence、bugs、verifier。
- 追踪矩阵：`REQ → SPEC/DESIGN → TASK → DEV-RECORD → VR(L1/L2/L3) → BUG → RELEASE`。
- `mf req trace` 显示三层验证状态；`mf doctor` 检查孤儿 REQ、未关联任务、缺失验证层。

### 7.12 任务就绪标准（DoR）

任务卡只有满足以下条件才能从 `draft` 进入 `ready`：

1. 单一、明确的结果；一句话能说清“做什么、为什么、完成是什么样”。
2. 输入已列出且存在：REQ、SPEC/DESIGN、标准、上下文。
3. 交付物路径/格式明确。
4. 验收项可执行/可判定，至少一项自动或 artifact 检查。
5. `allowed_paths` / `forbidden` 明确。
6. 依赖已 accepted 或不存在。
7. 交付库有效；同一 wave 内无写路径冲突。
8. 规模可在一次 worker 会话内完成；过大必须拆分。
9. `risk` / `authorization` 已设置。
10. 没有未决澄清问题。

manager 不得把不满足条件的任务标记 ready；worker 发现缺失字段应 `BLOCKED` 并指出缺项，不得猜测执行。

### 7.13 MFP 改进包

`MFP-0001` 是针对 meta-flow 工具本身的改进包，和业务项目 `REQ`/`TASK` 分开。

| 角色 | 能做什么 |
|---|---|
| manager | 在 `contract/improvements/` 创建 MFP，补全上下文与验收标准，`mf improve submit` 到全局 inbox |
| worker | 在 `.meta-flow/improvements/` 创建本地 MFP，写进交接；由 manager `mf improve import` |
| maintainer | 读取 `~/.meta-flow/improvements/inbox/`，导入源码仓，分类为 bug/requirement/change，实施或记录 |

必填上下文：`title`、`problem`、`context.reproduction`、`context.expected`、`context.actual`、`context.affected`、`context.evidence`、`acceptance`、`testing_plan`、`source`、`mf_version`、`privacy.sanitized=true`。不齐全只能停在 `draft`。

生命周期：

```text
draft → submitted → triaged → accepted → implementing → implemented → verified → closed
draft/submitted → rejected | deferred | duplicate
```

源码仓分类建议：

- `BUG-*`：现有行为错误；
- `REQ-*`：新增能力；
- `CHG-*`：改变现有行为/模板兼容性。

源码导入分两种情况：

- **已实现**：记录对应 BUG/REQ/CHG，写版本、commit、测试证据，MFP 移入 `closed/`。
- **未实现**：完整 MFP 复制到源码 `improvements/open/`，由 meta-flow 源码会话按 MFP 上下文和验收标准实施；完成后 `mf dev improve update` 置 `verified/closed`。

命令：

```bash
mf improve new [--local] --title ...
mf improve list [--local|--inbox]
mf improve show <id> [--local|--inbox]
mf improve validate <id>
mf improve submit <id>
mf improve import --from <path>
mf dev improve import <project>/<MFP> [--kind bug|requirement|change] \
  [--already-implemented --version --commit]
mf dev improve list [--scope open|closed|records]
mf dev improve update <MFP> --status verified --version ... --commit ... --note ...
```

### 7.14 风险分级与评审路由

manager 在写任务卡时按五维评分（每维 1–3）：

| 维度 | 1 | 2 | 3 |
|---|---|---|---|
| 影响面/爆炸半径 | 单文件/局部 | 单模块/单交付 | 跨交付/公共契约/生产/安全 |
| 复杂度/不确定性 | 直接 | 多模块/有未知 | 新架构/并发/迁移 |
| 可逆性 | 易回滚 | 需返工 | 不可逆/数据迁移/公开发布 |
| 验证难度 | 自动化 | 部分手工 | UAT/无观测 |
| 安全/合规 | 无 | 权限/数据 | 凭据/生产/审计/PII |

总分 5–15：

- 5–7：`low`
- 8–10：`medium`
- 11–13：`high`
- 14–15：`critical`

强制升级（任一命中至少 `high`）：

- 凭据、权限、生产写、公共契约、不可逆数据迁移；
- 跨交付/跨模块架构、安装器、agent prompt、平台适配；
- `critical` 必须追加用户验收。

工作量独立评估：`effort: S|M|L`（S≤半天，M 1–2 天，L>2 天或大面积文件）。大工作量不等于高风险；但 `effort=L` 且任一维度 ≥2 时至少 `medium`。

评审路由：

| 风险 | 评审方式 |
|---|---|
| `low` | manager 先做 review，再验收 |
| `medium` | 独立 review 推荐；命中强制升级则必须 |
| `high` | worker2 独立 review 必须，之后 manager 验收 |
| `critical` | worker2 独立 review + 用户验收 |

`high`/`critical` 实现任务不能降级为 manager 自审或 `--no-review`；`critical` 验收必须带 `--user-approved-by`。`medium` 默认独立评审，manager 可显式改为 manager 评审。

任务卡记录：

```yaml
effort: M
risk:
  level: high
  score: 12
  factors: {impact: 3, complexity: 3, reversibility: 1, verification: 2, security: 3}
  rationale: "涉及安装器与权限边界"
review:
  mode: independent     # manager|independent|user
  scope: [src/install/**, tests/install/**]
  checklist: [requirements, design, contracts, tests, security, scope, maintainability]
```

### 7.15 任务提示词与评审回环

`mf task prompt <id>` 按风险与角色输出明确下一步：

- **低风险实现任务**：完成后 submit，等待 manager 评审和验收；不要自行找评审。
- **中/高风险实现任务**：完成后 submit；manager 派 worker2 独立 review；评审通过后 manager 验收；不通过按 review-handoff 整改。
- **评审任务**：
  - 通过：写 `review.md`（PASS）+ `review-handoff.md`，直接 `mf task submit <review-id>`（无需 handoff.md）；manager 验收；
  - 不通过：写 `review.md`（NEEDS_REWORK）+ `review-handoff.md`，列出必须整改项（ID/文件/行/要求/验收方法），直接 submit；manager 退回 worker1。
- **返工任务**：只读原任务 bundle + `review.md`/`review-handoff.md`，按整改项修改，重新自验、更新开发记录和交接、submit；再次评审。

评审者不能是实现者；manager 不把最终验收交给实现者；严重问题必须记录 `BUG-*`。`mf task accept` 从 `review-handoff.md`/`review.md` 读取 verdict，manager 不能用 CLI 参数覆盖相反结论。

### 7.16 Manager 与 Worker 的读取原则

**Manager 热区（每次会话）**：

- `state/current.json`
- `project/PROJECT-PLAN.md`
- `roadmap/ROADMAP.yaml`、`roadmap/R{current}/PLAN.md`
- `requirements/INDEX.md`、`architecture/INDEX.md`
- `knowledge/KNOWLEDGE.md`
- `policies/CONTEXT-POLICY.yaml`
- 当前阶段：`phases/P{current}/PLAN.md`、活跃任务索引、上一阶段 `HANDOFF-TO-P{current}.md`

**Manager 按需**：任务引用的 REQ/SPEC/DESIGN、当前阶段验证/评审/缺陷详情。

**Manager 冷区（默认不读）**：

- 上一阶段/更早阶段的完整过程文档；
- `archive/R{older}/`；
- 未被任务引用的完整需求/架构/规格。

只有 `mf context expand <path> --reason ...` 才读，并写 READ-LOG。阶段切换只读上一阶段 handoff；版本切换只读上一版本 handoff。

**Worker 实现任务**：

- `mf task show <id> --packet`：任务卡、引用的 REQ/SPEC/DESIGN 片段、标准、知识、`allowed_paths`、验收、交接模板；
- 自己的任务 bundle（dev-record/handoff/evidence）；
- 自己子项目的 `allowed_paths` 源码/测试。

**Worker 评审任务**：

- `mf task show <id> --review-packet`：任务卡、被评审任务的 diff、dev-record、handoff、
  evidence、review 检查清单、review_scope；证据缺失时命令显式报错；
- 可读 `reviews` 目标 bundle（含 evidence），其他任务仍拒绝；
- 只读 review_scope 内的源码；
- 提交只需 `review.md` + `review-handoff.md`，无需 handoff.md；
- 不读完整契约、其他任务/阶段/版本、归档。

**返工 Worker**：原任务 bundle + 自己的评审任务 `review.md`/`review-handoff.md`；
只整改必须项，不扩大范围。

**禁止**：worker 读完整路标/需求/架构、其他子项目、归档；manager 读交付库源码；任何角色读历史版本除非显式 reason。

---

## 8. 状态与 CLI

### 8.1 文件真相与派生状态

当前布局为“项目根容器 + contract 仓 + 子项目仓”（REQ-0009/ADR-001；旧
`contracts/`、`deliveries/` 名称已废弃）：

| 类型 | 文件/目录 | 归属 | 是否 tracked | 说明 |
|---|---|---|---|---|
| 项目元数据 | `workspace/mf.workspace.yaml`（contract） | contract | 是 | 项目 id/名称、contract 与子项目注册的 canonical 副本 |
| 工作区注册 | `<root>/mf.workspace.yaml`、`<root>/.meta-flow/workspace.yaml` | 项目根（容器） | 否 | 由 `mf workspace` 生成/刷新，不入库 |
| 路标 | `roadmap/ROADMAP.yaml` | contract | 是 | R0/R1/R2 与版本映射 |
| 需求/变更 | `requirements/REQUIREMENTS.yaml`、`requirements/changes/CHG-*.md` | contract | 是 | 需求真相与变更记录 |
| 设计/架构/规格 | `architecture/`、`specs/` | contract | 是 | contract 是设计真相；`specs/` 为 P2 过程文档过渡位置 |
| 任务/评审 | `roadmap/R{n}/phases/{P}/tasks/T*/` | contract | 是 | 每任务一 bundle：TASK.yaml、dev-record、handoff、evidence、review |
| 验证/BUG/知识 | `verification/`、`bugs/` 或 `roadmap/R{n}/bugs/`、`knowledge/` | contract | 是 | VR、BUG 热区与知识 |
| 审计 | `state/ledger.ndjson`、`state/READ-LOG.ndjson` | contract | 是 | 追加式事件与读取审计 |
| 当前状态 | `state/current.json` | contract | 否 | 派生缓存，可由 `mf state` 从 TASK/ledger 重建 |
| 源码/测试 | `src/`、`tests/`（子项目根） | 子项目 | 是 | 实现与测试只进交付仓 |
| 交付文档 | `delivery.yaml`、`RELEASE-NOTES.md`、`USER-MANUAL.md`、`DESIGN.md`、`README.md` | 子项目 | 是 | `DESIGN.md` 为 contract 设计的交付摘要/指针（是否删除由 REQ-0009 D1 决策） |
| 安装镜像 | `CLAUDE.md`、`.claude/`、`.meta-flow/install.yaml`、`.claude/settings.json` | 项目根/子项目本地 | 否 | 受控 `.gitignore` 块覆盖，不入库 |
| 全局模板 | `~/.meta-flow/` | 用户全局 | — | agent/模板库，由 `mf bootstrap`/`mf dev install` 维护 |

边界规则：

- contract 仓是需求/设计/任务/验证/状态真相；项目根只是工作区容器，不是 git 仓。
- 子项目只放实现与交付文档；不复制 contract 设计正文（`DESIGN.md` 仅摘要/指针）。
- 安装镜像（`.claude/`、`.meta-flow/install.yaml` 等）由 `mf install`/`mf upgrade`
  管理，必须被受控 `.gitignore` 块覆盖；`git status` 不应出现。
- `state/current.json` 是派生缓存；`TASK.yaml` + ledger 为真相，可重建。
- 超预算读取走 `mf context expand --reason` 并写 READ-LOG；archive 默认不读。

### 8.2 命令集

已实现：

| 域 | 命令 |
|---|---|
| 全局 | `mf bootstrap` |
| 安装/卸载 | `mf install claude`、`mf install worker`、`mf uninstall claude` |
| 工作区 | `mf workspace init`、`mf workspace attach`、`mf workspace add-project`、`mf workspace link`、`mf workspace sync`、`mf workspace status` |
| 维护 | `mf dev clone`、`mf dev update`、`mf dev install`、`mf dev status`、`mf upgrade` |
| 改进包 | `mf improve new/list/show/validate/submit/import`、`mf dev improve import/list/update` |
| 任务 | `mf task create/list/show/start/submit/accept/reject/prompt`（`--packet` / `--review-packet`） |
| 基础 | `mf role`、`mf status`、`mf doctor`（`--global`） |

下一阶段（规划与执行）：

| 域 | 命令 |
|---|---|
| 路标 | `mf roadmap show`、`mf roadmap plan`、`mf roadmap close` |
| 阶段 | `mf phase enter`、`mf phase review`、`mf phase exit` |
| 需求 | `mf req add`、`mf req list`、`mf req trace` |
| 缺陷 | `mf bug add`、`mf bug list`、`mf bug show`、`mf bug update`、`mf bug close` |
| 知识 | `mf knowledge add`、`mf knowledge list`、`mf knowledge show`、`mf knowledge render` |
| 验证 | `mf verify record` |
| 上下文 | `mf context`、`mf archive` |
| 发布 | `mf release freeze` |

约定：

- `--json` 给 agent；默认表格给用户。
- 安装/卸载按 `.meta-flow/install.yaml` 的 digest 判断文件是否被修改；被修改的文件默认跳过，`--force` 才删。
- 退出码：0 成功，1 校验失败，2 角色/权限拒绝，3 状态冲突或作用域缺失（如 worker 无交付根绑定且未提供 `--project-dir`）。
- `mf status` 输出 manager 上下文预算（12 文件/128KB）、热/暖/冷分层、expand `--reason` 约束、按 work_areas 生成的可读区与评审门/责任链；不以“contract 全部可读”替代。
- `mf req trace` 默认只追踪当前路标并排除 archive；BUG 按 id 去重；SPEC 只匹配 `SPEC-*.md`；`--archive` 显式审计历史。
- `mf release freeze` 使用 ROADMAP 的 `version_major`/`version_range` 声明映射；`--force` 必须带 `--reason` 与 `--approved-by` 并写入发布清单 override。

### 8.3 角色权限矩阵

| 命令域 | maintainer | manager | worker |
|---|---|---|---|
| bootstrap / dev / upgrade | ✓ | - | - |
| install claude / uninstall | ✓ | ✓ | - |
| install worker | ✓ | ✓（通过 workspace add-project） | - |
| workspace init/add-project/link/sync | - | ✓ | - |
| workspace status / role / doctor | ✓ | ✓ | ✓ |
| roadmap/phase/req | - | ✓ | - |
| task create/plan/graph/prompt/accept/reject/release | - | ✓ | - |
| task list/show | - | ✓（全部） | ✓（本库） |
| task start/submit | - | ✓（仅自持 review/verify/document/decision） | ✓ |
| bug add/list/show/update/close | - | ✓ | 只读（本任务相关） |
| knowledge add/list/show/render | - | ✓ | 只读（任务包注入） |
| verify record | - | ✓ | ✓（本人任务） |
| context / archive | 只读工作区摘要 | ✓ | 只读任务包；archive 禁止 |
| release freeze | - | ✓ | - |

### 8.4 ledger

每次状态转换追加一行：

```json
{"ts":"2026-11-21T12:00:00Z","actor":"meta-worker","role":"worker","command":"task.submit","object":"R1-P3-T013","from":"in_progress","to":"submitted","evidence_digest":"sha256:...","version":"1.0.0-alpha.1"}
```

`mf log --object <id>` 查询；`mf log --render` 生成 `HISTORY.md`。

---

## 9. 安装与升级

### 9.1 全局模板库

```bash
uv tool install git+ssh://git@github.com/hyde-zhao/meta-flow@main
mf bootstrap
```

生成：

```text
~/.meta-flow/
├── manifest.yaml      # tool/template 版本、repo_url、source_dir
├── agents/            # manager / maintainer / worker
└── templates/         # 16 份规范 + 18 份制品模板 + 根配置模板
```

不发布 PyPI；用户不需要 clone 源码。正式版本使用 Git tag + GitHub Release。

### 9.2 项目安装

```bash
cd <项目根>
mf install claude                       # 默认只装 manager
mf install claude --agent maintainer    # maintainer + manager
```

写入：

- 根 `CLAUDE.md` 的 manager managed block；
- `.claude/agents/manager.md`、可选 `maintainer.md`；
- `.claude/settings.json` 的 `"agent": "manager"`；
- `.meta-flow/install.yaml`：记录 tool/template 版本、agents、文件 digest、settings 原值、README 是否由安装创建。

**不创建** `contracts/` 或 `deliveries/`。

### 9.3 工作区初始化

用户在根目录启动 `claude`，默认 manager。确认项目名、contract 仓路径/远程、子项目后：

```bash
mf workspace init --name <项目名> --contract-dir <项目名>-contract [--contract-remote <url>]
mf workspace add-project --name frontend --path frontend [--remote <url>]
mf workspace link
mf doctor
```

结果：

- `<项目名>-contract/workspace/CLAUDE.md` 是 canonical 根配置；
- 根 `CLAUDE.md` 用官方 `@` 导入它，不复制内容；
- 根 `README.md` 用相对软链（POSIX）或生成副本（Windows）；
- 每个子项目安装 `worker`、`.claude/settings.json {"agent":"worker"}`、`delivery.yaml`、`.meta-flow/install.yaml`；
- contract 和子项目 `git init`；远程地址只在用户确认后添加，不自动 push。

### 9.4 卸载

```bash
mf uninstall claude --project-dir <root|sub>
```

按 `.meta-flow/install.yaml` 删除管理的 agent 文件、CLAUDE.md managed block、settings 中的 `agent` 字段和安装记录；默认保留 contract 仓、子项目源码和项目数据。`--purge` 额外移除 workspace 元数据。

### 9.5 维护者能力

`maintainer` 通过 `mf dev` 维护 meta-flow 自身：

```bash
mf dev status
mf dev clone            # 克隆到 ~/.meta-flow/source
mf dev update           # git pull --ff-only
mf dev install --yes    # 从本地源码更新全局 mf
```

- 仓库地址记录在 `~/.meta-flow/manifest.yaml` 的 `repo_url`。
- 可以修改/测试/提交；push 必须用户显式授权。
- 可以更新项目安装：`mf install claude --project-dir <root> --force`、`mf install worker --project-dir <sub> --force`。
- 不管理需求、路标、任务、验收。

---

## 10. 规范清单

`contracts/standards/` 下 16 份，每份不超过 2 页：

| 文件 | 内容 |
|---|---|
| `VERSION.md` | R ↔ SemVer 映射、预发布、补丁、外部映射、冻结规则 |
| `PROJECT.md` | 项目计划、初始化清单、最终交付件能力、P1 确认 |
| `ROADMAP.md` | 路标、版本计划表、阶段计划、关闭与刷新 |
| `PHASE.md` | 五阶段目标、阶段计划/报告、过程交付件、用户门禁 |
| `REQUIREMENTS.md` | REQ/CHG 字段、需求 DoR、优先级、追踪矩阵 |
| `DESIGN.md` | 架构/设计/ADR/规格模板与质量 |
| `CONTEXT.md` | 文档分层、角色读写矩阵、任务包、热状态、归档、读扩展 |
| `TASK-CARD.md` | 任务字段、任务就绪标准、状态机、并行规则 |
| `DEVELOPMENT.md` | 开发记录、worker 遵守、代码/测试、禁止越界 |
| `VERIFICATION.md` | L1/L2/L3 分层验证、证据、追踪矩阵、回归 |
| `ACCEPTANCE.md` | DoD、验收方法、结论枚举、独立性、返工 |
| `DELIVERY.md` | 发布说明/手册、发布清单、最终能力核对 |
| `BUGS.md` | 缺陷对象、生命周期、验证/修复联动、发布门禁 |
| `KNOWLEDGE.md` | 术语/行为/约定/偏好/复盘、记录时机、注入与总结 |
| `IMPROVEMENTS.md` | MFP 改进包、分类、源码导入、验收 |
| `DOCUMENTATION.md` | 制品目录、模板、命名、front matter、单一真相源 |

规范由工具提供默认版本，`mf init` 复制到项目；项目可修改，`project.yaml` 记录规范版本。

---

## 11. 路线图

| 路标 | 目标 | 进入条件 | 退出条件 | 非目标 |
|---|---|---|---|---|
| **R0 骨架**（0.x） | 可跑通的最小闭环 | 新仓建立 | 玩具项目完成 P1–P5；`mf doctor` 通过 | 多平台、迁移、并发 |
| **R1 MVP**（1.x） | 真实项目可用 | R0 退出 | 1 个真实项目完成一个版本；10+ 任务卡验收；用户确认 | 多交付库并发、审计增强、DSH/Codex 平台 |
| **R2 规模化**（2.x） | 多模块/多交付库/多 worker | R1 退出 | 2 个项目、3 个模块、2 个交付库、3 个并发 worker | Web UI、SaaS、多租户 |

R0 交付物：

1. 新仓骨架：`pyproject.toml`、`src/meta_flow/`（含 `templates.py`）、`tests/`、`agents/`。
2. `mf` CLI：`bootstrap`、`install claude/worker`、`uninstall claude`、`workspace init/add-project/link/sync/status`、`dev clone/update/install/status`、`improve`、`dev improve`、`req`、`roadmap`、`phase`、`task`、`bug`、`knowledge`、`verify`、`release`、`context`、`archive`、`log`、`role/status/doctor`。
3. 三个短名角色定义：`manager.md`、`maintainer.md`、`worker.md`。
4. 全局 `~/.meta-flow` 模板库；项目 `.meta-flow/install.yaml`；contract/子项目多仓布局；根 `CLAUDE.md` `@` 导入；README 软链/副本；doctor；contract `improvements/` 与全局 MFP inbox。
5. 玩具项目 E2E：bootstrap → install → workspace init → add-project → req/roadmap/phase → task/review/accept → bug/verify/release → context/archive → MFP → doctor → uninstall。
6. CLI 安装/工作区/卸载/MFP/任务状态机/需求/路标/阶段/缺陷/知识/验证/发布/上下文测试。

> R0 已完成安装、工作区、MFP、规划闭环（req/roadmap/phase）、质量闭环（bug/knowledge/verify/release）与控制闭环（task graph/plan/lease、state/ledger、context/archive、doctor）。下一步进入 R1：真实项目试点、多交付库发布聚合与安装升级加固。

R1 交付物：

1. 真实项目试点：1 个项目、1 个版本、10+ 任务卡验收、用户确认。
2. 多交付库版本/发布聚合与交付库验收。
3. 安装/升级/迁移加固：老工作区自动补齐新目录与模板。
4. 工具文档、CHANGELOG、CI 与 Git tag/GitHub Release 打包。
5. 阶段/版本门禁在真实项目中的可操作性验证。
6. 缺陷、知识、分层验证与追踪矩阵的真实项目闭环。

R2 交付物：

1. 多交付库独立版本与发布节奏。
2. 多 worker 并发与冲突检测增强。
3. 可选 `meta-designer`、可选 `audit` profile。
4. DSH（DeepSeek Harness）与 Codex 平台适配与对等验证。

---

## 12. 风险与缓解

| 风险 | 缓解 |
|---|---|
| 新系统再次膨胀 | 命令预算 ≤45（核心约 35）；规范 ≤16 份；agent ≤250 行/个；不引入 CP/CR/ledger 全套 |
| manager 验收瓶颈 | WIP 限制；`task graph` 显示 submitted 队列；设计/验证通过任务类型分派 |
| worker 自证自洽 | 验收标准前置；证据绑定；manager 重跑；越界 diff 拒绝；独立 verify/review 任务 |
| 状态并发冲突 | 每任务一文件；`current.json` 派生；lease；追加 ledger |
| 多仓同步复杂 | `mf workspace status`、`mf doctor` 校验；contract/子项目各自 git 边界；不自动 push |
| 上下文膨胀/越界读取 | 文档分层 A/B/C/D/E；task packet；archive 默认不读；state ≤8KB；读扩展写 READ-LOG |
| 平台差异 | R1 只 Claude Code；R2 再支持 DSH/Codex；未测试不宣称对等 |
| 设计工作量压垮 manager | `kind: design` 任务分派；R2 可选 `meta-designer` |
| 强审计行业要求 | 核心保持轻量；R2 可选 `audit` profile |

---

## 13. 待决事项

无。仓库命名/归档、平台支持节奏（R1 Claude；R2 DSH + Codex）、分发方式（Git 安装，不发布 PyPI）、License（MIT）、`mf verify record`（保留）、交付库版本策略（按项目 `version_policy`）均已决定。

---

## 14. 决策记录

| 日期 | 决策 | 理由 |
|---|---|---|
| 2026-11-21 | 产品名保留 Meta Flow；v1 新仓 | 品牌连续；旧仓归档 |
| 2026-11-21 | 三角色：meta-maintainer / meta-manager / meta-worker | 权限边界清晰；manager/worker 成对；maintainer 替代有歧义的 po/operator |
| 2026-11-21 | 版本双轨：R{n} ↔ n.x.y + SemVer | 路标管范围，SemVer 管产物；一一对应可追踪 |
| 2026-11-21 | 两仓：contracts + deliveries | 契约库是公共真相；交付库是完整交付单元 |
| 2026-11-21 | 目录级角色 + hook + CLI 强制 | 平台无原生按目录切 agent；三层等价实现 |
| 2026-11-21 | 设计作为任务类型，不新增角色 | 保持三角色；设计是工作类型，不是权限边界 |
| 2026-11-21 | 并行 wave + 任务包 + 交接固化 | worker 独立上下文；manager 不读交付源码 |
| 2026-11-21 | 最终命名：新仓 `meta-flow`；旧仓 `meta-flow-v0` 归档 | 产品名与仓库一致；旧链接保留归档说明 |
| 2026-11-21 | R1 只支持 Claude Code；R2 支持 DSH + Codex | 先跑通核心，平台适配后置 |
| 2026-11-21 | 不发布 PyPI；用户 Git 安装，维护者源码安装 | 降低分发复杂度；用户无需 clone |
| 2026-11-21 | MIT License | 开源、宽松、简单 |
| 2026-11-21 | 保留 `mf verify record` | 阶段级/端到端证据可查询；发布门可强制 |
| 2026-11-21 | 交付库版本按项目 `version_policy`；meta-flow 自身单一交付 | 通用规则不绑定 meta-flow 自身；R1 默认 same-major |
| 2026-11-21 | manager 在 P1 生成 `PROJECT-PLAN.md` | 明确过程、过程交付件、最终交付件能力 |
| 2026-11-21 | 读写控制：A/B/C/D/E 分层 + CONTEXT-POLICY + 8KB 热状态 | 控制上下文污染与 state 膨胀；参考 v0/Claude Code/Cursor/Spec Kit，不搬 v0 capsule/ledger |
| 2026-11-23 | 安装/初始化分离：bootstrap + install + workspace init | 安装不建项目结构；manager 与用户确认项目名/远程 |
| 2026-11-23 | 根 CLAUDE.md 用官方 `@` 导入 contract/workspace/CLAUDE.md | 内容只有一份；避免 symlink 的 Edit/Write 和 Windows 问题 |
| 2026-11-23 | 项目内 agent 短名 manager/maintainer/worker | 与 `claude --agent maintainer` 一致；角色标签仍 meta-* |
| 2026-11-23 | 每个项目/子项目写 `.meta-flow/install.yaml` | 支持 `mf uninstall claude` 按 digest 安全卸载 |
| 2026-11-23 | maintainer 通过 `mf dev` 维护源码与全局工具 | 记录 repo_url/source_dir；commit 可用，push 需授权 |
| 2026-11-23 | R0 拆为安装/工作区层 + 规划执行层 | 先跑通安装闭环，再实现 req/roadmap/phase/task |
| 2026-11-23 | MFP 改进包：manager/worker 记录，maintainer 导入源码并分类 | 工具缺口有完整上下文；已实现记 BUG/REQ/CHG，未实现进源码 open |
| 2026-11-23 | 不新增常驻 reviewer 角色；用 `kind: review` 任务 + 可选 reviewer profile | manager 拥有评审门，评审者必须是未参与实现的另一个 worker |
| 2026-11-23 | 任务状态机内置 `next_owner`，`mf task prompt` 明确下一责任 agent | worker 提交后转 manager 或 reviewer；评审通过转 manager；返工转 worker |

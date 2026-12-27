# Meta Flow 用户手册

> 适用版本：meta-flow **1.3.8**（V1/R3 1.3.x）。R2 1.2.x、R1 1.1.x 与 R0 1.0.x 为历史版本，仅作迁移参考。
> 本手册描述 R3 的 P1–P6 发布列车、角色职责/流程可用性治理与信息流/任务流程；具体参数以 `mf <命令> --help` 为准。

## 目录

- [0. 版本、范围与阅读指南](#0-版本范围与阅读指南)
- [1. 框架总览](#1-框架总览)
- [2. 安装、升级与角色](#2-安装升级与角色)
- [3. 快速开始](#3-快速开始)
- [4. 操作手册](#4-操作手册)
  - [一页进展与决策](#一页进展与决策)
- [5. 故障排查](#5-故障排查)
- [6. 附录：命令速查](#6-附录命令速查)

## 0. 版本、范围与阅读指南

### 0.1 版本规则

- 版本公式：`x.y.z = V.R.patch`。当前 **V1/R3 = 1.3.x（工具版本 1.3.8）**；
  V1/R2 = 1.2.x（已发布，历史）；V1/R1 = 1.1.x（已关闭，历史）；V1/R0 = 1.0.x（已关闭，历史）。
- 版本单一来源：`pyproject.toml`、源码 `__version__`、`delivery.yaml`、
  `RELEASE-NOTES.md` 与发布清单 `release/RELEASE-<version>.yaml` 必须一致；
  发布前用 `mf release check` 校验，`--force` 不可绕过版本一致性。
- 路标版本范围在 contract 的 `roadmap/ROADMAP.yaml` 声明
  （`version_major`/`version_range`）；未声明的 MAJOR 不一致默认拒绝。
- 每个 R 的生命周期固定为 P1–P6；P3 首发 `x.y.0`，P4/P5 维护 `x.y.z`，
  P6 关闭。R2+ 不再使用 `flow_profile`。

### 0.2 近期变化摘要

#### 1.3.8 变化摘要

- 需要了解进展时，请 Manager 按同一时点的证据写[一页进展与决策](#一页进展与决策)，区分已实现、已验收和已发布。
- 需要确定验证范围时，请 Designer 说明谁操作、谁承担失败后果，比较最低可用、推荐、增强三档投入，由 Manager 确认取舍及结束条件。
- 从 1.3.7 升级时，按[升级与回滚](docs/UPGRADE-1.3.8.md)核对两份角色提示和六项技能，保留项目定制。

#### 1.3.7 变化摘要

- 升级前核对工作区与契约库绑定。运行 `mf upgrade --dry-run`，确认变更范围后升级。
  保留定制标准，人工合并同目录的 `.new`。详见[升级与回滚](docs/UPGRADE-1.3.7.md)。
- `state` 是派生快照。状态有疑问时，用 `mf task show <id>` 核对原任务，
  遇到替代标记时按本手册“已被替代的任务”处理。
- Codex 安装见[宿主说明](docs/CODEX.md)。混合宿主协作尚未完成联合验收。

### 0.3 1.3.6 变化摘要

1.3.6（V1/R3 P4）主题是**安全提示词与证据治理、模板治理、发布/任务链硬化**
（R3-P4-T099–T114；用户画像 `USER-PROFILE-1.3.6-v1` 只影响协作节奏、证据
粒度与成本偏好，不降低任何安全/验证/发布门）：

- **安全提示词/skills/模板**：manager/designer must、worker/reviewer 精简 must、
  maintainer should 安全摘要；新增 `security-review` 技能；DISPATCH/TASK/
  VERIFICATION 模板增 preflight/attempts/effort/stop_conditions、inputs 预算、
  receipt/证据分层/定向清单；`templates/standards` 增 SECURITY/
  AGENT-SKILL-CONTRACT/IMPROVEMENTS，SECURITY-CARD 升级 v3，
  NEGATIVE-MATRIX 扩充入口类别。
- **证据治理**：`mf task submit` 写 `evidence_summary`；standalone verify
  evidence 只写任务 bundle `evidence/`（交付库写入拒绝）；fix 任务 start/
  rework 受控读取前置 verify evidence；`mf doctor process` 检查入库阈值。
- **MFP 治理**：契约/传递/实施三层字段；源码 inbox 扁平
  `improvements/inbox/MFP-*.yaml`；`mf dev improve migrate-shards`/`reconcile`
  （默认 dry-run，`--apply` 仅 maintainer + 授权 + reason + ledger）。
- **模板治理**：模板版本头；`mf upgrade --dry-run` 受管文件
  `identical|template_newer|customized` 三态 + `diff_summary`/`sidecars`；
  `mf doctor --global` 模板版本报告；`mf bootstrap` 源模板文件优先于内嵌常量
  （T107/T114，0145/MFP-0151）。
- **发布/任务链**：release pipeline S3 publish 窗口 freeze、聚合门放宽与
  `release.gate.relaxed` 审计、发布单卡、release scope 一次授权；任务状态机/
  派发评审链（T100/T101）；并行快照最小隔离与 status manager-pending
  （T105）；archive move 受控授权（T106）；跨 PC 路径可移植（T108，0146）。
- **缺陷修复**：BUG-0035/MFP-0052（launcher chdir 读 base、外部动作
  deny-with-hint）已修复（BUG-0035 closed verification，非修复者复验）；
  BUG-0037（workspace scope submit 快照误判全部文件越界）由 T113 修复，
  external 终关待用户确认（`pending_user_close`）。
- **未交付/已知问题**：BUG-0034 R16 `+` 前缀残余（wontfix，接受人
  user+manager，目标后续版本）沿用披露；MFP-0124 按 R3 计划排期、MFP-0146
  残余由发布门复核；T107 不单独声称闭环，以 T114 闭环为准；1.3.5 及更早
  已接受风险不变。
- **专题文档**：`docs/UPGRADE-1.3.6.md`（升级/回滚/发布步骤）、
  `docs/SECURITY-1.3.6.md`、`docs/GUARD-READ-WRITE-1.3.6.md`、
  `docs/EVIDENCE-1.3.6.md`、`docs/IMPROVEMENTS-1.3.6.md`。

### 0.4 1.3.5 变化摘要

1.3.5（V1/R3 P4）主题是**MFP 生命周期、state 投影、归档 VR 与评审读取链**
（REQ-0030/0031/0032；跳过 1.3.4，用户 2026-12-10 决定；Tier A+B）：

- **MFP 生命周期**：生产项目 ID 为 `MFP-<project_id>-<seq>`，`new`/`submit` 写
  全局 `~/.meta-flow/improvements/drafts|inbox/<project_id>/`；导入冲突默认
  拒绝、`--renumber` 显式重编号（不覆盖）；`(project_id, mfp_id)` 消费/去重与
  移动登记 ledger `mfp.moved`；新增 `mf improve cleanup` 与
  `mf dev improve reconcile`（默认 dry-run，`--apply` 需授权 + ledger）；生产
  `project_id` 按注册身份解析，不由 contract 目录名推导（BUG-0036 修复，
  T087/T088 V1b 复验）。
- **state 投影**：rejected 任务不进入 `rework_tasks`/`next_action`；`mf state
  show` 输出投影一致性检查；manager 显式 `mf task rework <id>
  --manager-decision --reason <原因>` 恢复 rejected。
- **归档 VR/doctor**：新 VR ID 扫描归档目录不复用；doctor phase 与 P1–P6
  同源；归档 legacy `layer` 只 warning，可用 `mf verify migrate-archive`
  显式迁移（默认 dry-run，apply 备份 + ledger）。
- **评审/验证读取链与 guard**：review 任务继承目标 must_read 只读范围与
  READ-LOG；verify 任务用 `mf task check <id> -- <验收命令>` 受控执行；guard
  区分读/写实参（CHG-0034 最小门卫，不防第三方、不追求语义完备）；R17
  `cd`/`pushd` 目标与切换后裸文件名纳入读授权校验；bug viewer 按
  `fix_session`/唯一身份判定。
- **maintainer-standalone（MFP-0133）**：已接入项目根 `mf install claude
  --agent maintainer` 只追加 maintainer agent（根默认仍 manager）并提示
  standalone 命令；未接入项目保持自动落位 `<root>/.meta-flow/maintainer`。
- **未交付/已知问题（不得宣称完成）**：T057 B-push 与 MFP-quant-lab-0023
  延后；归档 VR legacy warning 按设计；R16 `+` 前缀 shell 选项残余
  （wontfix → R4/1.3.6，接受人 user+manager，BUG-0034）；BUG-0035（open，
  major，既有观察）launcher chdir（`env -C`/`sudo -D`）不更新读 base；V1
  首轮 NEEDS_REWORK 已由 T087/T088 修复并以 V1b PASS（UAT 由发布门确认）。
- **专题文档**：`docs/UPGRADE-1.3.5.md`、`docs/USER-MANUAL-1.3.5-UPDATES.md`、
  `docs/GUARD-READ-WRITE-1.3.5.md`。

### 0.5 1.3.3 变化摘要

1.3.3（V1/R3 P4）主题是**watch 终态、生产 maintainer 与任务链**（REQ-0032；
用户 D1-3/D1-4 将 pipeline 并入本版本）：

- **watch 终态**：`mf task watch` 输出
  `classification=terminal|timeout|status_changed|stuck|stale-heartbeat|done-without-submit`；
  **非终态不再 exit 0**；新增 `--until-terminal`/`--terminal-states`/
  `--until-stage`。退出码：0 终态 submitted/accepted，2 blocked/rejected/
  cancelled，3 非终态/超时/status_changed/stale-heartbeat，4 stuck，5
  done-without-submit，6 无心跳/legacy；`rework` 由 2 改为 3。
  `--legacy-exit-codes` 仅一版兼容 `rework`。`mf task rework` 重置 heartbeat，
  watch 以 `lease.session_id` 为权威，旧会话 heartbeat 判 `stale-heartbeat`
  继续监视，不误报完成。
- **任务链（pipeline）**：`mf task create --pipeline
  {implement-review,fix-verify,design-review,release}` 建链；链是验收/用户
  可见单位，阶段是 session/lease/allowed_paths/证据单位；**默认不再机械创建
  review 任务**（`--legacy-separate-review` 一版兼容）。旧任务无 `pipeline`
  等价 `single`，只读兼容；`mf task show --stages`/`--packet --stage <Sx>`、
  `mf task list` 的 `chain=`、`mf task summary`/`graph` 显示链进度。
- **生产 maintainer**：`mf install claude --agent maintainer` 与 `mf upgrade`
  按 `project_kind` 渲染 meta-flow/production/pending 模板；生产模板明确
  维护本项目 meta-flow 流程/工具、管理
  `~/.meta-flow/improvements/inbox|drafts/<project_id>/`、不读写本机
  meta-flow 源码/全局管理文件；`doctor` 检查模板/身份/必需段落。
- **缺陷修复**：BUG-0031（回归 2 failed）、BUG-0032（生产 maintainer
  guard 跨项目直写未拒绝）、BUG-0033（回归 25 failed + rework TypeError）；
  均经非修复者独立复验（verified）。
- **未交付（不得宣称完成）**：REQ-0032 A5 `mf improve push` 受控 MFP 推送
  跳过（T057，post-release），推送仍走全局 inbox + meta-flow maintainer
  归档；MFP-quant-lab-0013 A8/A10/A11（移动登记/消费/对账）defer 1.3.4
  （T059）。生产 maintainer 模板中的 `mf improve push` 指引在 1.3.3 不可用。
- **残余风险**（发布门确认）：watch 退出码与默认评审行为变化影响旧脚本/
  习惯（legacy 开关仅一版）；release 链 dogfood 或 legacy 回退由 manager 在
  发布记录确认；1.3.2 及更早已接受风险不变。
- **专题文档**：`docs/UPGRADE-1.3.3.md`、`docs/MAINTAINER-1.3.3.md`、
  `docs/PIPELINE-1.3.3.md`。

### 0.6 1.3.2 变化摘要

1.3.2（V1/R3 P4）是发布/升级链、派发批次与记录模式治理的补丁发布
（REQ-0031，方案 M）：

- **发布/升级链**：`mf release preflight` 固定清单（角色/外部授权/模板/版本/
  doctor/push guard 探针，fail-closed，24h 记录）；`--reset` 审计化清除失败
  记录；production 交付库 `delivery.yaml.version_sources` 版本源与源码目录解析；
  授权 annotated `v<version>` tag push 与 push 管道/重定向解析（MFP-0118/0113/
  0114/0119/0126）。
- **安装/升级**：`mf dev install`/`mf upgrade`/`mf bootstrap` 刷新全局
  agents/CLAUDE 模板（旧受管模板写 `.bak`、自定义写 `.new`）；迁移历史
  `templates/agents/*.md`；upgrade 升级 install.yaml 声明的全部 agents（含
  reviewer）、回填 workspace `project_kind`、maintainer 目录使用
  `MAINTAINER_CLAUDE`；doctor 报告全局模板漂移（MFP-0111/0115、BUG-0045、
  MFP-0125）。
- **后台派发**：worker 项目级 `worktree.bgIsolation=none`（共享 checkout，
  已有值不覆盖，非法配置 fail-closed）；并行任务写域必须不重叠；派发失败
  fail-closed 处置树与角色锚点校验；批次收口 `/clear` 与「下一会话开场」门禁
  （MFP-0121/0122）。
- **记录模式**：BUG `triage` 记录/排期/实施三态；`mf bug triage`；
  `--fixes` 建卡前必须排期（fail-closed）；`next_action` 为“待排期”不诱导建
  任务；manager `bug-intake` 技能（MFP-0127）。
- **任务创建**：`mf task create --from` 完整保留 allowed_paths/deliverables/
  inputs，空路径/不可读 inputs 在 create/validate/start 拒绝或警告（MFP-0123）。
- **残余风险**（发布门确认）：preflight 记录非防篡改（签名/密钥锚留 R4；
  manager 接受）；MFP-0011 并行快照互污染仍按 P5（1.3.2 以写域不重叠缓解）；
  宿主 `worktree.bgIsolation` 语义需升级复核；1.3.0/1.3.1 已接受风险
  （BUG-0026/0019/0020 等）不变。
- **专题文档**：`docs/UPGRADE-1.3.2.md`、`docs/USER-MANUAL-1.3.2-UPDATES.md`、
  `docs/BACKGROUND-WORKER-1.3.2.md`、`docs/RECORD-MODE-1.3.2.md`、
  `docs/DISPATCH-FAILURE-1.3.2.md`。

### 0.7 1.3.1 变化摘要

1.3.1（V1/R3 P4）主题是**上下文与文档冗余治理**（REQ-0030；SP-06 W1–W3）：

- **后台监视与派发**：`mf task heartbeat` / `mf task watch`（`heartbeat.json`、
  `watch-report.json`/`stuck-report.md`、退出码 0/2/3/4/5/6、默认 notify-only）；
  会话边界与后台派发卡模板 `templates/DISPATCH-CARD.md`。
- **派发**：P4/P5 单子项目轻量任务 `spec_lite`；`mf task create --spec-lite`；
  `mf design list/show/accept` 对 P4/P5 DP-lite 兜底。
- **上下文与证据**：任务包 >64KB 大文件入口索引；`mf context expand`
  分段/READ-LOG；packet/review-packet 瘦身；证据组织 warning；review_scope 继承。
- **输出与文档**：角色“工具输出与命令速查”与输出压缩规范；新增 READ-POLICY/
  TOOL-OUTPUT/HEARTBEAT-WATCH/MAINTENANCE 1.3.1 专题文档；修正 1.3.0 草稿工作项
  计数（F3）与 heartbeat state 文档（F6）。
- **残余风险**（发布门确认）：W4 独立验证 PASS_WITH_RISK，F1/F2 由发布门确认；
  1.3.0 已接受风险（BUG-0026/0019/0020 等）不变。

### 0.8 1.3.0 变化摘要

1.3.0（V1/R3）是 R3 首发，主题是**角色职责与流程可用性治理**：

- **角色与派发**：项目身份贯穿安装/任务；task kind→owner；review 独立性
  （不同 owner/session）；外部动作授权（manager/maintainer 会话确认 + ledger；
  designer/worker 不具备）；designer grant。
- **守卫与上下文**：路径归一化、shell 首词/前缀命令/操作符/变量与嵌套 shell
  解析；`mf context expand`/READ-LOG 审计；review.scope；install 绑定 fail-closed。
- **状态与提交**：提交快照内容判定；submit/blocked；review 提交；current/rework
  （review NEEDS_REWORK 自动/一键重开）。
- **安装/升级/发布**：dev install 同版本真实生效；install_root/contract_dir；
  maintainer bootstrap；upgrade 绑定回填；真实 contract 同步门禁；版本不一致提示；
  发布步骤表与 next_owner；会话内外部授权；生产 maintainer 隔离与 MFP 同步；
  READ-LOG 去 dirty。
- **流程规则**：MFP 粒度/合并规则；`mf improve`/`mf skill`/manager prompt 对齐。
- **残余风险**（发布门确认）：BUG-0026（R4）、BUG-0019/0020（R4）、F5/F7/F9、
  T014 R1–R4；REQ-0014/0022 保留长远目标。

### 0.9 1.2.0 变化摘要

1.2.0（V1/R2）是 R2 首发，主题是**R 版本发布列车 P1–P6 + 工作项交付管线（WIDP）**：

- 阶段固定为 P1–P6；R2+ 不再使用 `flow_profile`/`phase_plan` 阶段门禁。
- 发布与关闭分离：P3 首发 `x.y.0`；P4 小需求/MFP、P5 仅 bug，发布 `x.y.z`；
  P6 关闭/可选合并/main 交接。
- 版本公式 `x.y.z = V.R.patch`；R2/1.2.0 不再要求 `mf release freeze --force`。
- 工具/任务/发布显示当前 roadmap/version/branch；只允许推当前分支（可证明范围）。
- WIDP：WI→RP→DTP→DP/SPM→SP→IT；DP/TASK 模板新增 `spec_packages`/
  `spec_package`/`spec_acceptance` 字段。

### 0.10 1.1.0 变化摘要（历史）

1.1.0 不是 1.0.x 的补丁，而是 R1 流程与工具的整体换代：

- **信息流闭环**：REQ/MFP/BUG 分层流转，MFP 不再由生产项目直接实施或归档。
- **工作包与设计包**：manager 每子项目每设计周期建工作包；designer 产出设计包/SPEC；
  任务只在人工决策或必要独立验证处拆分，默认不做逐任务评审（CHG-0005）。
- **角色与责任**：manager/designer/worker/maintainer 职责分离；责任主体与执行者分离；
  角色切换只在用户终端进行。
- **文档与证据**：继承文档/过程文档分层；SPEC 放 P2；验证 E0–E3、VR `items[]`、
  `mf verify index`；安全卡 v2。
- **R1 流程工具**：`flow_profile`/`mf roadmap classify`、`mf phase show`、
  `mf task withdraw`、`mf task review dispatch`、`mf archive authorize/show/export`、
  `mf doctor docs|process` 等。
- **安全修复**：T010/BUG-0001（N14）修复 MFP 内容 id/ref 路径穿越；完整链路
  submit→inbox→import 有负例回归。
- **范围调整**：DSH/试点验证移出 R1，不随 1.1.0 交付。

### 0.11 阅读路径

| 角色 | 建议顺序 |
|---|---|
| manager | §1 框架 → §2 安装 → §3.1 快速开始 → §4 操作 → §5 故障排查 |
| designer | §1.1–§1.6 → §3.1 → §4.3 设计/工作包 → §4.7 文档/技能 |
| worker | §1.1–§1.6 → §4.4 任务/评审 → §4.5 上下文/guard → §5 故障排查 |
| maintainer | §2 → §4.9 维护者 → §5 故障排查 |

## 1. 框架总览

### 1.1 角色、责任主体与执行者

| 角色 | 责任 | 工作区与边界 |
|---|---|---|
| **manager** | 需求/MFP/BUG 接收与评估、路标/版本/阶段计划、任务卡与 wave、工作包、设计派发与验收、验收、发布、上下文授权 | 项目根；只读 `mf` 固化证据、`delivery.yaml`、发布文档与交付元数据；**不读子项目源码、不写子项目源码** |
| **designer** | 设计责任主体：信息流/架构/子项目/模块/接口/规格/映射/跨项目验证 | contract 设计区；可写 `architecture/`、`specs/`、P2 设计包/规格与任务 bundle；**不写生产源码** |
| **worker** | 子项目实现、自验、独立验证、BUG 修复、文档 | 所属子项目 cwd；只写任务 `allowed_paths` 与任务 bundle 流程文件 |
| **maintainer** | meta-flow 工具、全局模板、MFP 归档与同步 | meta-flow 源码与全局；外部动作仍需用户授权 |
| **生产项目 maintainer** | 维护生产项目 | 不维护 meta-flow，不归档 MFP |

关键原则：

- **责任主体与执行者分离**：任务卡有 `owner_role`/`executor_role`。`kind: design`
  默认 designer；implement/fix/document/verify 默认 worker；review 由**未参与实现**的
  独立评审者执行。非默认主责需 manager `--owner-confirmed-by` 显式确认并写 ledger。
- **实现者不自验收**；评审者不得是作者/实现者；manager 验收不等于评审。
- **角色切换只在用户终端**：`mf role --as <role> --reason <原因>`；AI 会话不能
  通过 `MF_ROLE` 或锚点 API 自升级。
- **一个 worker 会话只服务一个子项目**；需要多组件时注册兄弟子项目，分别派任务卡。

### 1.2 信息流：REQ / MFP / BUG / CHG

#### REQ（需求）

1. 用户提出需求 → manager `mf req add` 记录（标题、来源、优先级、可验收标准、非目标）。
2. manager 评估：`mf req update <REQ> --status accepted|deferred|rejected`；
   accept 后按需选择 design（设计包/SPEC）或 direct（直接工作包/任务）。
3. 需要设计 → designer 设计包/SPEC → manager 设计验收；可直接开发 → 工作包/任务。
4. 工作包或批次完成 → 子项目最终验证 → manager 验收；必要场景追加独立评审。
5. 发布 → 用户门禁；需求状态按流程更新（`mf req update`）。

#### MFP（meta-flow 工具缺口）

MFP 分两层，生产项目**不 clone meta-flow-contract**：

1. **提案/登记层**：生产项目中的 manager/designer/worker 只记录到
   `.meta-flow/improvements/`（`mf improve new` 或 `mf improve new --local`），
   补齐复现、期望、实际、证据、影响面；不直接改 contract 或全局 inbox。
2. **实施队列**：manager 评估（`mf improve triage`）并提交；maintainer 唯一执行
   归档（`mf dev improve archive`）与同步（`mf improve sync`）；meta-flow manager
   评估后，由 maintainer 把 resolution 同步回生产项目。
3. 已实现的 MFP 记录为 `BUG/REQ/CHG` 并关闭；未实现的完整包进入源码
   `improvements/open/`，由 meta-flow 源码会话实施。

#### BUG（两层）

- **external（试运行/用户可见）**：manager 登记/分派 → worker 查 open → 修复/独立
  验证 → `pending_user_close` → 用户显式确认关闭
  （`mf bug close <id> --verification <VR-id> --confirmed-by <用户> --note <意见>`）。
  `--verification` 为必填；closed 默认不可见，
  查询需用户授权并写 READ-LOG。
- **verification（实施内）**：同子项目 worker 提出/修复 → **非修复者** viewer 复验关闭
  （`--by`）；`fix_owner` 必填，同一宿主会话不能自验自关；manager/用户不参与。
- **升级**：跨子项目/接口/外部可见/安全/需求级用
  `mf bug escalate <id> --reason <原因>` 升级为 external。

#### CHG（变更）

范围、基线或验收变化走 `CHG-*`，由 manager 记录/评审；不直接改已 accepted 的任务卡。
返工只在原任务范围内整改；范围外事项由 reviewer 标注 `needs: acceptance|bug|mfp|chg`，
manager 另开单，不阻塞范围内返工。

### 1.3 规划与执行：Roadmap → Phase → 工作包 → 任务

- **路标**：`mf roadmap show/plan/close/sizing/classify`。R 的版本范围在 ROADMAP 声明。
- **五阶段**：P1 需求/目标、P2 设计/规格、P3 实施、P4 验证/收口、P5 发布；
  `mf phase show/enter/review/exit`。阶段退出生成 `HANDOFF-TO-P{n}.md`；
  merged/skipped 阶段不单独进入、不建任务/空报告。
- **设计周期**：designer 产出设计包与 SPEC（P2 `design/`、`specs/`），
  manager `mf design accept` 验收；设计文档/规格评审由 manager 担任。
- **工作包**：manager 每子项目每设计周期创建一个（`mf work create`）；工作包内用
  `mf work task` 拆任务。只在**人工决策/独立验证**处拆卡，不按文件或命令机械拆分。
- **任务粒度**：按“可独立验证的增量”定义；跨模块规格由独立 verify 任务验证，
  不在单模块任务内假装覆盖。
- **批处理**：决策完成后，不需要人工参与的实施合并为批次任务；一个批处理只提交一次，
  避免并行快照污染；批次必须写清决策结论、范围、验收、BLOCKED/返工规则与预算。

### 1.4 决策、评审与人工节点

**决策分级**：

| 级别 | 内容 | 谁能决定 |
|---|---|---|
| D0 | 需求语义、用户可见、重大影响、安全合规 | 用户确认，manager 记录 |
| D1 | 跨模块接口、数据模型、发布范围 | 用户确认，manager 记录 |
| D2 | 技术细节 | 执行者可自主决策并记录结论；工作包 decision 记录仅 manager |
| D3 | 自动化操作 | 执行者留审计 |

D0/D1 不得由执行者在实施中自行决定；缺失时写 BLOCKED/交接升级。
`mf work decision` 记录问题/影响/选项/建议/级别/owner；D0/D1 只能由 manager
`--confirmed-by`+`--note` 记录用户确认。

**评审门（CHG-0005）**：

- 默认流程：worker 自验 L1 → 工作包/批次完成做**子项目最终验证** → manager 验收。
- 只有必要场景追加独立 review 任务：安全/角色/guard/权限、跨子项目接口/E2E、
  用户可见/UAT、高风险不可逆、manager/designer 判定必要。
- 评审结论仅 `PASS` / `PASS_WITH_RISK` / `NEEDS_REWORK` / `BLOCKED`；
  `PASS_WITH_RISK` 必须写风险与接受人；评审结论不代替 manager 验收。
- `NEEDS_REWORK` **即返工**：实现 worker 直接 `mf task rework <id>`，不经 manager
  范围裁决；评审者用“人话”写清原因/风险/影响/期望与必须整改项。
- 第 3 次 `NEEDS_REWORK` 停止自动评审并升级 manager/user。

**人工节点**（默认只保留）：

1. 需求提出/确认；
2. 批处理启动与批量验收/试用；
3. 阶段/发布门禁；
4. D0/D1 高风险决策；
5. 试运行期 BUG/MFP/REQ 关闭确认。

异常汇总为一次问题清单，不逐个打断用户。

### 1.5 文档模型

- **继承文档（长期）**：`architecture/`、`standards/`、`knowledge/`、`PROJECT-PLAN`、
  `ROADMAP` 等。
- **过程文档**：SPEC、设计包、工作包、TASK、验证/VR、BUG、RELEASE；SPEC 目标
  `roadmap/R{n}/phases/P2/specs/`，legacy `specs/` 兼容只读。
- **交付文档**：`delivery.yaml`、`RELEASE-NOTES.md`、`USER-MANUAL.md`、`DESIGN.md`、
  `README.md` 入交付仓；contract 只放项目/跨库契约。
- **版本隔离**：worker 只读当前 R；跨 R/历史需 archive grant。
- **检查**：`mf docs check/summary` 查看文档模型；
  `mf doctor docs|process` 检查 front matter、入口行数、重复 ID、篇幅、孤儿、
  rounds、open findings 与过程字段。

### 1.6 验证与证据

- **分层**：L1 任务自验（单元/CLI/静态检查）→ L2 契约/兼容/集成测试 →
  L3 用户/发布验收。worker 只声称 L1；任务卡要求时跑 L2；**不得声称 L3/用户验收**。
- **顺序**：targeted → compatibility → full。PASS receipt 必须绑定 source/profile
  fingerprint、check layer、command identity、环境摘要与 result digest；
  fingerprint 变化、FAIL、命令漂移或 partial mutation 不得复用。
- **证据 E0–E3**：任务证据 → 验证项 → 阶段 VR → 版本报告；证据单元=验收条件/测试/E2E，
  不是任务/规格。VR `items[]` 含 command/environment/result_digest/reuse_of/retention；
  `mf verify index` 列出 evidence debt。
- **安全类任务**：必须写威胁模型、负面不变量、负向矩阵（每条含
  id/category/command/expected/evidence）与 `fail_closed` 可证明范围；
  缺项时 create/start/validate/doctor 拒绝（历史任务 warning）。
- **失败结论**只使用 `PASS`、`PASS_WITH_RISK`、`BLOCKED`、`NEEDS_REWORK`、
  `NEEDS_DESIGN_CLARIFICATION`、`WAIVED`；`CHECK_HARNESS_ERROR` 单独标记，
  不能伪装真实内容失败。

### 1.7 版本与发布

```bash
mf phase show                 # P1–P6 状态、version_target、最新发布、branch
mf phase enter P4 --empty     # P1–P5 可空阶段；P6 不可空
mf phase enter P4 --reason "用户批准增量"   # active-empty 转非空（恢复路径）
mf phase exit --empty         # 空阶段退出不建 REPORT/HANDOFF
mf phase exit --approved-by user   # 非空阶段按门禁退出（P1/P3/P4/P5/P6 用户门）

mf release freeze --version 1.3.0 --task R3-P3-T016   # P3 退出后正式首发
mf release check --version 1.3.0
mf release check --version 1.3.0 --require-tag
mf release list --roadmap R3
mf release show --version 1.3.0
```

- 阶段固定 P1–P6、单向推进，不能跳阶/并行/回退；P1–P5 可空（显式 `--empty`，
  不建任务/PLAN/REPORT），P6 不可空。P3 退出只记录 `x.y.0` 发布授权；
  **正式 freeze 在 P3 退出后、P4 进入前**。
- **空阶段决策与恢复**：仅在本阶段确认没有 PLAN/任务/报告需求时用
  `--empty` 进入；空阶段建任务会被拒绝，`mf phase show`/`mf doctor` 对空阶段
  残留 PLAN/任务给出告警（不判脏数据、不自动删除）。若先声明空阶段后发现
  已批准的增量：在当前 `active-empty` 阶段运行 `mf phase enter <P>
  --reason <原因>` 即追加 `phase.enter<empty=false>` 事件并转非空，原因写入
  ledger 与 `phase_history`；转换后已有 PLAN/任务即合法。**只能空转非空**：
  非空阶段不能改为空阶段；已 `exited/passed/skipped` 的阶段不可重入
  （`--force` 也不绕过）。新路标 `mf roadmap plan <R> --activate` 默认 P1
  active 非空，可直接写 PLAN/创建任务。
- R2+ 不再使用 `flow_profile`/`phase_plan` 阶段门禁；`mf roadmap classify`
  对 R2+ 活动路标非 0 退出。`roadmap_kind` 仅用于报告。
- 发布分层：`x.y.0` 首发/安装面/工具链由 maintainer 发布；P4/P5 常规 `x.y.z`
  可由 manager 直发（用户授权、`mf release check` 通过、不改功能源码）。
- 版本公式 `x.y.z = V.R.patch`；正式 freeze 必须 `--task` 且任务
  `release_version` 匹配、状态 accepted/submitted。发布≠关闭，归档/REPORT/close
  归 P6；`mf roadmap close` 生成关闭报告、下一版本交接、`LESSONS-R{n}.md`，
  并把任务、阶段报告、VR、BUG、release 清单迁入 `archive/R{n}/`。

## 2. 安装、升级与角色

### 2.1 安装工具与全局模板

```bash
git clone git@github.com:hyde-zhao/meta-flow.git
cd meta-flow
UV_NO_CACHE=1 uv tool install --force .
mf --version        # 核对所装源码版本，1.3.8 发布后应为 1.3.8
mf bootstrap
mf doctor --global
```

- 同版本号源码迭代时，uv 可能复用缓存构建（MFP-0029），必须带 `UV_NO_CACHE=1`
  或 `uv tool install --force --reinstall .`；安装后确认 `mf --version` 输出源码版本。
- 1.3.8 为当前 P4 维护版本，发布后可用 `@v1.3.8` 源码 tag 安装。1.3.7 为上一
  P4 维护发布（历史）；1.3.0 为 R3 首发（历史）；1.2.0 为 R2 首发（历史）。
  1.3.8 升级差异见 [docs/UPGRADE-1.3.8.md](docs/UPGRADE-1.3.8.md)。
- `mf bootstrap` 生成 `~/.meta-flow/`：manifest、agents（manager/designer/worker/
  maintainer）与 templates（19 份规范、25 份制品模板、19 个技能），并写入
  `templates/skills/` 供 `mf skill list/validate` 全局发现。

### 2.2 项目、contract 与子项目安装

```bash
cd <项目根>
mf install claude                       # 只装 manager
mf install claude --agent maintainer    # 1.3.5：追加 maintainer agent（根默认仍 manager）
mf install designer --project-dir <项目根>/<项目名>-contract   # 设计区
mf install worker --project-dir <项目根>/<子项目>
```

1.3.5 maintainer 有两种方案：A. 已接入项目根追加 maintainer agent（根默认仍
manager）；B. standalone 独立目录 `<root>/.meta-flow/maintainer`（推荐用于
maintainer 会话）。选择条件与确切命令见
[docs/USER-MANUAL-1.3.5-UPDATES.md](docs/USER-MANUAL-1.3.5-UPDATES.md) §1。

若子项目 `install.yaml` 丢失 `workspace_root`，用
`mf install worker --workspace-root <项目根> --contract-dir <项目根>/<项目名>-contract`
修复。

生成内容：

```text
<项目根>/
├── CLAUDE.md                  # @<项目名>-contract/workspace/CLAUDE.md
├── README.md
├── .claude/agents/{manager,maintainer,reviewer}.md
├── .claude/settings.json      # agent + hooks
└── .meta-flow/install.yaml

<项目名>-contract/
├── .claude/agents/designer.md
├── CLAUDE.md                  # designer 受管块
├── .meta-flow/install.yaml    # role: designer
└── workspace/{CLAUDE.md,README.md,mf.workspace.yaml}

<子项目>/
├── CLAUDE.md
├── .claude/agents/worker.md
├── .meta-flow/install.yaml
├── delivery.yaml
└── src/ tests/ release/
```

安装镜像（CLAUDE.md/.claude/.meta-flow）不入库；`delivery.yaml`、`RELEASE-NOTES.md`、
`USER-MANUAL.md`、`DESIGN.md`、`README.md` 入交付仓。不创建 `contracts/`/`deliveries/`。

### 2.3 升级、回滚与卸载

```bash
mf bootstrap --force                         # 只刷新 ~/.meta-flow 全局模板
mf upgrade --project-dir <项目根> --dry-run   # 预检：只输出计划，不写文件
mf upgrade --project-dir <项目根> --force
mf upgrade --project-dir <contract> --force
mf upgrade --project-dir <子项目> --force
mf doctor --path <项目根>
mf workspace sync --check
```

- 升级分发（standards/artifacts/skills）：缺失补齐；已安装且未修改的旧版在覆盖前
  备份 `.bak` 后更新；用户自定义不覆盖并写 `.new`/报告冲突；只读目标显式报告、
  不写、不部分写；重复执行幂等，无内容变化时内容 mutation=0。
- `--dry-run` 输出将创建/更新/跳过/冲突的清单，不写全局模板、安装镜像或 contract。
  安装状态记录在工作区根 `.meta-flow/template-state.yaml`（本机忽略）。
- 1.3.0：`mf upgrade`/`mf workspace attach` 回填 install.yaml 的
  `project_id/project_kind/workspace_root/contract_dir`，不一致时拒绝；
  `mf doctor`/`mf upgrade --dry-run` 对 install 与全局 manifest 版本不一致给出
  warning/非零判定（如 “project install 1.2.2 vs global 1.3.0 — run mf upgrade”）。
  `mf dev install` 同版本源码迭代强制真实生效并自检（MFP-0029）。
- 1.3.2：`mf dev install`/`mf upgrade`/`mf bootstrap` 刷新全局
  `agents/*.md` 与 `templates/CLAUDE.*.md`（未定制旧版覆盖前写 `.bak`，自定义
  写 `.new` 并报告）；一次性迁移检测依据 `template-state.yaml` 缺失状态树，
  不只看 manifest 版本；历史 `templates/agents/*.md` 备份 `.bak` 后清理；
  `mf upgrade` 升级 install.yaml 声明的全部 agents（含 reviewer）并回填
  workspace `project_kind`；maintainer 独立目录使用 `MAINTAINER_CLAUDE`。
  升级步骤与失败处理见 [docs/UPGRADE-1.3.2.md](docs/UPGRADE-1.3.2.md)；
  发布/升级前用 `mf release preflight --version <v>` 做固定清单检查
  （maintainer 角色 + 外部授权；失败记录用 `--reset` 审计化清除）。
- 1.3.5：升级无数据迁移；生产 MFP `new`/`submit` 改全局
  `~/.meta-flow/improvements/drafts|inbox/<project_id>/`（旧路径只读兼容）；
  归档 VR legacy 只读宽松；maintainer standalone 安装/身份回填与 state 预期见
  [docs/UPGRADE-1.3.5.md](docs/UPGRADE-1.3.5.md)；投影不一致时可用
  `mf state rebuild`。
- `--force` 只覆盖安装镜像（`.claude/agents`、`CLAUDE.md` 受管块、
  `.claude/settings.json` hook），旧文件保留 `.bak`；contract 的 standards/templates/
  skills/policies/improvements README 与 phase plans 只补缺失文件，**不覆盖项目自定义
  内容**（BUG-0015）。
- 回滚：恢复全局 `mf` 到上一版本源码/工具快照，项目侧恢复 `.meta-flow/install.yaml`
  与全局模板，contract 按 git 历史回退。
- 卸载：`mf uninstall claude --project-dir <path>`；`--purge` 额外移除 workspace 元数据；
  默认保留 contract 与子项目源码。

### 2.4 角色锚点与切换

- 会话锚点：`<workspace>/.meta-flow/session-roles/<session_id>.yaml`。SessionStart hook
  按宿主会话写本会话锚点；`/clear` 只重写本会话；不同会话互不覆盖。
- 用户终端 `mf role --as <role> --reason <原因>` 写 `session-roles/user-tty.yaml`
  （人工切换，按更新时间优先，本会话下一次 SessionStart 覆盖）。
- 无 `session_id` 时不回退共享会话锚点（fail-closed）；user-tty 锚点仅用户终端可写
  （`write_anchor(source="user-tty")` 非 TTY 一律拒绝）；guard/CLI 优先使用锚点，
  cwd 漂移不改变角色。
- 角色短名：manager/designer/worker/maintainer；别名 `mgr/dsg/wkr/mnt` 与 `meta-*` 命名空间。
- maintainer 复位：`mf role --reset` 只清理 user-tty/当前会话/遗留锚点，写
  `role.reset` ledger；维护批次结束必须 reset，不得把临时 maintainer 锚点遗留给
  manager 验收会话。

```bash
mf role                                    # 显示 effective role/来源/复位建议
mf role --as designer --reason "设计工作包"   # 仅用户终端
mf role --as mgr --reason "回到 manager"
```

### 2.5 安全边界与读写规则

- **worker**：只写任务 `allowed_paths`；流程文件（handoff/dev-record/evidence）写任务
  bundle；本地副本 `.meta-flow/handoffs|dev-records/<task>.md` 仅当前任务可写；
  本地 MFP `.meta-flow/improvements/MFP-*.yaml` 受控可写。其他 `.meta-flow/**` 拒绝。
- **designer**：只写 contract 设计区与任务 bundle；子项目源码只读；禁止写需求/验收/发布。
- **manager**：不读子项目源码、不写子项目源码；跨项目写通过受控命令或 worker 任务。
- **guard 覆盖 Bash**：`$HOME`/环境变量展开、`sh -c`/`bash -c` 递归解析；
  `eval`/`source`/`.`/进程替换/转义变量同样受策略约束；无法安全解析且涉及路径时保守拒绝。
  allow/deny 写 READ-LOG，可用 `mf context log` 查询。
- **1.3.5 读/写分类（CHG-0034 最小门卫）**：写目标只来自重定向/写命令目标
  参数；已知读参数、pytest/ruff/uv 验收命令与 allowed_paths 内 >64KB 的
  `mf context expand` 放行（READ-LOG/命令证据）；解释器 heredoc、`python -c`、
  sed/awk 等无法证明形态 fail-closed；不防第三方、不追求 shell 语义完备性。
  详见 [docs/GUARD-READ-WRITE-1.3.5.md](docs/GUARD-READ-WRITE-1.3.5.md)。
- **archive 默认 deny**：只有用户 TTY grant 或 maintainer root 可读/导出；
  archive 读取必须带 reason。
- **外部动作**（推送、合并、打标签、发布、部署、联网、安装等）需要授权时，
  由 Manager 或 Maintainer 使用 AskUserQuestion 或宿主等价提问工具在会话中询问。
  用户明确同意后由助手记录、执行并核对结果。授权有效期默认 10 分钟，范围为 1 到 120 分钟。
- Worker 和 Designer 将需要外部授权的操作交给 Manager 或 Maintainer。

## 3. 快速开始

### 3.1 全新项目：从需求到发布

目标：从空目录完成安装、工作区、设计、工作包、worker 实施、验收与发布准备。

#### 1. 初始化工作区（manager）

```bash
cd <项目根>
mf workspace init --name "示例项目" --contract-dir 示例项目-contract \
  --roadmap R3 --phase P1 --version 1.3.0
mf workspace add-project --name backend --path backend
mf workspace link
mf doctor --path .
```

检查点：`mf role` 为 manager；`mf status` 显示当前 R/阶段与子项目；
`<项目根>/CLAUDE.md` 只含 `@示例项目-contract/workspace/CLAUDE.md` 导入行；
contract 的 `roadmap/ROADMAP.yaml` 含 `version_major`/`version_range`；
`mf doctor` 输出 OK。

#### 2. 需求、路标与阶段（manager）

```bash
mf req add --title "用户可登录" --priority must --acceptance "登录成功"
mf req update REQ-0001 --status accepted   # design/direct 由后续设计包/工作包决定
mf roadmap sizing R1
mf phase show
mf phase enter P1
```

R2+ 使用固定 P1–P6，不再需要 `flow_profile`：`mf roadmap classify` 对 R2+ 活动
路标非 0 退出；R0/R1 历史 profile 只读兼容。phase 计划不由工具自动创建，须经
manager 计划确认门后落盘。

#### 3. 设计周期（designer）

```bash
# manager 创建 design 任务（designer 主责）
mf task create --kind design --title "登录设计"
mf task prompt <design-task>
# designer 在 contract（设计区）会话中执行
mf design create --title "登录设计" --requirement REQ-0001 --spec SPEC-001 \
  --subproject backend
# manager 验收设计
mf design accept DP-R1-01 --verdict PASS --note "设计通过"
```

设计任务只由 designer 执行；worker 不得 start/submit design 任务。设计文档/规格评审
由 manager 担任；实现/verify 评审才由未参与实现的独立 worker 担任。

#### 4. 工作包与任务（manager → worker）

```bash
# manager：每子项目每设计周期一个工作包
mf work create --subproject backend --requirement REQ-0001 --spec SPEC-001 \
  --allowed-path "src/**" --acceptance "接口返回 200"
mf work task WP-01 --type implement --goal "实现登录接口" --acceptance "测试通过"
mf work decision WP-01 --problem "接口 A/B" --impact "M4" --option A \
  --recommendation A --level D1 --decision-owner user
# 用户确认后
mf work decision WP-01 --decision-id T2 --decision A --decided-by <用户> \
  --confirmed-by <用户> --note "用户确认意见"
```

工作包/设计包按**子项目 + 当前 R** 隔离；跨子项目/其他 R 读写拒绝（rc=3）。
工作包引用 design_package 时必须存在、已验收且同 R。

#### 5. worker 实施与自验

```bash
cd backend
mf task prompt R1-P1-T001
mf task show R1-P1-T001 --packet
mf task start R1-P1-T001
```

任务包给出 `delivery`、`project_dir`、`allowed_paths` 基准、验收、预算、代码入口、
process paths（handoff/dev-record/evidence）。worker 只改本子项目 `allowed_paths`
内文件；完成后写 dev-record/handoff（或交付库本地副本），自验 L1：

```bash
pytest -q && ruff check .
mf task submit R1-P1-T001 \
  --handoff ../示例项目-contract/roadmap/R1/phases/P1/tasks/T001/handoff.md
mf task prompt R1-P1-T001
```

超过读预算的单文件不要用 `cat` 硬读：用 `mf context show` 查看活动任务 bundle，
或 `mf context expand <path> --reason packet_missing` 分段补读（写 READ-LOG）。

#### 6. 验收与必要评审

```bash
# 默认：工作包/批次完成 → 子项目最终验证
mf work verify WP-01 --result PASS --evidence evidence/l1.txt

# 必要场景才派独立 review（安全/跨项目/用户可见/高风险等）
mf task review dispatch R1-P1-T002 --host claude-code --owner reviewer-2 \
  --session-id <uuid>
mf task accept R1-P1-T002 --verdict PASS   # review 任务验收
mf task accept R1-P1-T001 --verdict PASS   # 实现任务验收

# manager 工作包验收
mf work accept WP-01 --verdict PASS
```

评审者只写 `review.md` + `review-handoff.md`，结论
`PASS|PASS_WITH_RISK|NEEDS_REWORK|BLOCKED`；`NEEDS_REWORK` 后实现 worker 直接
`mf task rework <id>` 返工。实现者不自验收。

#### 7. 发布准备

```bash
mf release freeze
mf release check
mf release show
# P5 退出 + 用户批准后
mf roadmap close R1
```

版本元数据（`pyproject.toml`/源码 `__version__`/`delivery.yaml`/`RELEASE-NOTES.md`/
发布清单）必须一致；阶段门和用户门禁不能 `--force` 绕过。

### 3.2 迁移已有项目

目标：把已有项目接入 meta-flow，保留原项目内容与历史，不丢源码/文档/任务。

#### 1. 盘点与环境

```text
- 原项目源码、测试、构建脚本、发布文档；
- 已有需求/设计/任务/缺陷记录（Markdown、Excel、issue 列表均需导出摘要）；
- 已有 contract 仓（若存在）及其远程地址；
- 交付库清单、分支、版本号（旧版本标注 V0 cold）。
```

```bash
cd <原项目根>
mf bootstrap
mf install claude --project-dir .
```

#### 2. 重建或接入 contract

```bash
# 新 contract
mf workspace init --name "迁移项目" --contract-dir 迁移项目-contract \
  --roadmap R3 --phase P1 --version 1.3.0

# 已有 contract：clone 后接入，保留原内容
git clone <contract-remote> 迁移项目-contract
mf workspace attach --name "迁移项目" --contract-dir 迁移项目-contract \
  --contract-remote <contract-remote>
mf workspace link
mf doctor --path .
```

`workspace attach` 只导入 roadmap/phase/version/workspace 注册与子项目登记，
不覆盖已有 contract；已注册项目 id/名称冲突时直接报错；不导入源码或实现。

#### 3. 迁移文档与任务

1. 需求：按原需求逐条 `mf req add`，保留原编号到 `source`/描述，补验收标准；
   用 `mf req update --status accepted|deferred|rejected` 评估；design/direct 由后续
   设计包/工作包决定。
2. 路标/阶段：在 ROADMAP.yaml 声明 `version_major`（旧 0.x 记为 V0 cold）；
   当前工作放到对应 R/阶段。
3. 设计/规范：跨库真相放 contract；交付库文档（delivery.yaml、RELEASE-NOTES、
   USER-MANUAL、DESIGN、README）留在交付库并入库。
4. 任务：历史任务不伪造完成证据；未完成工作用工作包/任务重建，`inputs` 引用原需求，
   `allowed_paths` 只列本次要改的路径。
5. 子项目：`mf workspace add-project --name backend --path backend` 并 `mf workspace link`。

检查点：`mf doctor` OK、`mf workspace sync --check` OK；交付仓 `git status` 只含
交付文档与源码，不出现 CLAUDE.md/.claude/.meta-flow；contract 原内容未被覆盖；
`mf role` 在根为 manager、在子项目为 worker。

#### 4. 首个工作包与验收

```bash
mf task plan
mf work create --subproject backend --requirement REQ-0001 --spec SPEC-001 \
  --allowed-path "tests/**" --acceptance "全量测试通过"
mf work task WP-01 --type implement --goal "迁移后回归基线" --acceptance "全量测试通过"
mf task prompt <task-id>
cd backend
mf task show <task-id> --packet
mf task start <task-id>
# 实现 + 测试 + dev-record + handoff
mf task submit <task-id>
cd ..
mf work verify WP-01 --result PASS --evidence evidence/l1.txt
mf work accept WP-01 --verdict PASS
```

### 3.3 R0 → R1 迁移（1.0.x → 1.1.x）

1. **升级工具**：`UV_NO_CACHE=1 uv tool install --force .`（或 `mf dev install --yes`），
   确认 `mf --version` 输出 1.1.0；再对项目根、contract、子项目执行
   `mf upgrade --project-dir <p> --force`，最后 `mf doctor --path <根>` 与
   `mf workspace sync --check`。
2. **路标与 flow_profile**：ROADMAP 声明 `version_major`/`version_range`（1.1.x）；
   `mf roadmap sizing R1` 查看 VU/effort 建议后，由用户在终端执行
   `mf roadmap classify R1 --flow ... --decided-by user --reason ...` 固化
   flow_profile；`mf phase show` 确认 required/merged/skipped 阶段。
3. **流程切换**：R1 默认“工作包 + 子项目最终验证 + manager 验收”，不再逐任务生成
   review；只在安全/跨项目/用户可见/高风险等必要场景派独立 review。设计责任主体是
   designer；worker 不自验收。
4. **任务与证据**：新任务补 `estimate/slice/verify`；旧任务缺字段只 warning。
   R0 任务/阶段/VR/BUG/release 留在 `archive/R0/`，worker 只读当前 R；需要审计时由
   用户授权 `mf archive authorize ...`，再执行
   `mf archive show R0 --reason human_audit --grant <id>`。
5. **文档与验证**：`mf doctor docs`/`mf doctor process` 检查 front matter、入口行数、
   重复 ID、篇幅、孤儿与 rounds/open findings；安全类任务按安全卡 v2
   （`security.schema: 2`/`compat: v2`/可执行 evidence）补齐；`mf verify index`
   查看 evidence debt。
6. **MFP/BUG 流程**：MFP 先在本地登记（`mf improve new`/`--local`），由 manager
   评估/提交、maintainer 导入/归档；BUG 区分 external 与 verification，
   external 关闭需用户显式确认。
7. **回滚**：恢复全局 `mf` 到 1.0.x 源码/工具快照，项目侧恢复 `.meta-flow/install.yaml`，
   contract 按 git 历史回退；R1 新增字段/文件对旧工具为增量。

### 3.4 R1 → R2 迁移（1.1.x → 1.2.x）

1. **升级工具**：`UV_NO_CACHE=1 uv tool install --force .`（或 `mf dev install --yes`），
   确认 `mf --version` 输出 1.2.0；再对项目根、contract、子项目执行
   `mf upgrade --project-dir <p> --force`，最后 `mf doctor --path <根>` 与
   `mf workspace sync --check`。
2. **路标与阶段**：R2 使用固定 P1–P6，`mf phase show` 确认当前阶段与
   `version_target=1.2.0`；不再需要 `flow_profile` 分类。历史 R0/R1
   `flow_profile`/VERSION/ROADMAP/release 记录只读兼容，不迁移。
3. **发布变化**：P3 退出记录 `x.y.0` 发布授权；正式 freeze 用
   `mf release freeze --version 1.2.0 --task <release-task>`；P4/P5 维护版本
   每次单独 release task + 用户授权；发布≠关闭，关闭归 P6。
4. **WIDP**：R2+ 的 IT 任务使用 `spec_package` 引用 accepted SP；P4/P5 轻量
   IT 可 `spec_package: null` + 任务内 spec-lite。R2 使用人工 SP accepted 过渡，
   R3+ 工具强制。交付件模板随 `mf bootstrap/upgrade` 安装：RP、DTP、DP（含
   `spec_packages`/`spec_acceptance`）、SPEC-MODULE-MATRIX、TASK（`spec_package`/
   `spec_lite`）、WORK-PACKAGE、VERIFICATION-RECORD、RELEASE；SP 默认嵌入 DP
   `spec_packages`，不单设文件。
5. **回滚**：恢复全局 `mf` 到 1.1.x 源码/工具快照，项目侧恢复
   `.meta-flow/install.yaml`，contract 按 git 历史回退；R2 新增字段/文件对旧工具
   为增量。

## 4. 操作手册

### 4.1 工作区

| 命令 | 说明 |
|---|---|
| `mf workspace init` | 新建 contract 与工作区注册，可声明 roadmap/phase/version |
| `mf workspace attach` | 接入已有 contract；不覆盖 contract，不导入源码 |
| `mf workspace add-project` | 安装 worker 子项目并登记 |
| `mf workspace link` | 重建根 CLAUDE/README 链接并刷新安装 digest |
| `mf workspace sync [--check]` | 校验/刷新根生成文件 |
| `mf workspace status` | 查看 contract/子项目 git 与版本 |
| `mf doctor --path <p>` / `--global` | 校验安装、工作区、契约、规划数据 |

规则：子项目必须绑定已注册 delivery；任务、guard、packet 都按 `delivery` +
`project_dir` + `allowed_paths_base` 解析；跨子项目任务仅 manager 可创建，
`cross_subproject` 只读/测试、写入一律拒绝。

### 4.2 需求、路标与版本

```bash
mf req add --title "用户登录" --priority must --acceptance "登录成功" \
  --non-goal "不做第三方登录"
mf req list
mf req show REQ-0001
mf req update REQ-0001 --status accepted   # 评估：accepted|deferred|rejected
mf req update REQ-0001 --status verified
mf req trace REQ-0001
mf req trace --check          # 孤儿/未闭环检查，有孤儿返回 1
mf req trace --archive        # 审计历史
```

- `mf req trace` 默认只追踪当前路标，排除 archive；BUG 按 id 去重；SPEC 只匹配
  `SPEC-*.md`；`--check` 输出 REQ→SPEC→TASK→证据→VR→BUG/MFP/CHG→RELEASE 链路。
- `mf roadmap sizing <R>` 汇总 VU/effort/confidence/风险并给 large/small/split 建议
  （仅建议）。R2+ 不再使用 `flow_profile`：`mf roadmap classify` 对 R2+ 活动路标
  非 0 退出；R0/R1 历史 profile 只读兼容。
- `mf phase show` 显示 P1–P6 状态、`version_target`、最新发布与 branch；
  `mf phase enter/review/exit` 推进阶段；P1–P5 可 `--empty` 空阶段（不建
  REPORT/HANDOFF），P6 不可空；阶段退出生成 HANDOFF。
- `mf state show/rebuild`：TASK.yaml + ledger 是任务真相，`state/current.json` 是
  派生快照；`mf doctor` 做状态对账，漂移用 `mf state rebuild` 重建（禁止手工编辑）。
- `mf release freeze/check/show`：阶段策略与版本单源校验见 §4.8。

### 4.3 设计与工作包

```bash
# 设计包（designer 产出，manager 验收；P2 design/）
mf design create --title "登录设计" --requirement REQ-0001 --spec SPEC-001 \
  --subproject backend
mf design accept DP-R1-01 --verdict PASS --note "设计通过"

# 工作包（manager；每子项目每设计周期一个）
mf work create --subproject backend --requirement REQ-0001 --spec SPEC-001 \
  --allowed-path "src/**" --acceptance "命令成功"
mf work task WP-01 --type implement --goal "实现登录" --acceptance "测试通过"
mf work start WP-01
mf work decision WP-01 --problem "接口 A/B" --impact "M4" --option A \
  --recommendation A --level D1 --decision-owner user
mf work decision WP-01 --decision-id T2 --decision A --decided-by <用户> \
  --confirmed-by <用户> --note "用户确认意见"
mf work verify WP-01 --result PASS --evidence evidence/l1.txt
mf work accept WP-01 --verdict PASS
mf work list
mf work show WP-01
```

- **任务拆分**：只在需要人工决策/独立验证时拆任务；否则一个工作包内连续实施，
  完成后统一子项目最终验证与 manager 验收。
- **决策点**：D0/D1 只能由 manager 记录用户确认（`--confirmed-by` + `--note`）；
  D2 技术细节可由执行者自主决策并在交接记录，工作包 decision 记录仅 manager；
  worker/designer 不得代记 D0/D1。决策记录后恢复工作包。
- **隔离**：工作包/设计包按子项目 + 当前 R 隔离；跨子项目/其他 R 读写拒绝（rc=3）。
- **设计包引用**：工作包引用 `design_package` 时必须存在、已验收且同 R。
- **默认评审**：不按任务机械生成 review；仅 CHG-0005 必要场景追加独立评审。
- **WIDP（R2+ 工作项交付管线）**：WI→RP→DTP→DP/SPM→SP→IT。manager 拆需求
  （WI→RP），designer 拆规格（RP→DP/SPM/SP，按子项目×模块），manager 验收 SP
  并派发 IT（默认 1 SP=1 IT），worker 只实施 IT。一个 SP 只属于一个子项目；
  SPM 无孤儿；未 accepted SP 不得派发 IT；P2 空→P3 空。R2 使用人工 SP accepted
  过渡，R3+ 工具强制。DP 用 `spec_packages`（SPM），IT 任务用 `spec_package`
  引用 accepted SP；P4/P5 轻量 IT 可 `spec_package: null` + 任务内 spec-lite。

#### 一页进展与决策

想知道现在该做什么，可以请 Manager「按指定版本、工作包和截至时点，用一页说明进展和我需要决定的事」。Manager 在对话或现有 REPORT 中按下例写五行，每行就近标来源，页脚给出证据位置。只用同一时点的材料，保留历史快照。任务数只表示工作量。

> **1.3.7 工作包 B｜2026-12-23 发布时快照**
>
> **长期目标**　项目负责人打开项目就能看清进展和下一步，只在需要判断时介入。〔1〕
>
> **本轮成果**　计划消除旧卡误推荐。T079、T085 已由 T091 替代，保留历史记录，所以**原始就绪 2，可执行 0**。推荐已修正，通过独立复审和 Manager 验收，随 v1.3.7 发布。〔2、3、4〕
>
> **差距**　试用时读对了契约库，仍提示旧终端绑定被拒。混合宿主协作能否正常完成待验证，由 Manager 核实。〔2、4〕
>
> **下一步与责任人**　Manager 根据试用反馈规划 1.3.8。两张旧卡都不用领。〔1、2〕
>
> **待用户决定**　无。〔2、4〕
>
> **依据**　〔1〕CHG-0038 与 P4 计划。以下均见 P4 发布报告 REPORT-1.3.7 的对应部分。〔2〕开头与用户试用。〔3〕开发验证与独立评审（T118）。〔4〕正式发布（最终候选 `a9ee677` 对应 `v1.3.7`）与已知限制。

**怎样换成自己的工作包**

用需求或变更与计划说明谁将获得什么能力，按设计和交付验证写实际效果。验收看规定的复核与 Manager 结论，发布看正式记录与版本的对应关系。已知限制和未知结果分开写，注明影响与核实人。原始就绪统计保留的就绪记录，可执行只统计符合领取条件的任务。按卡片 ID 和明确的替代依据核对，不能从标题推断。没有任务可派也要写明谁在什么条件下规划或排障。

从决策记录列出问题、选项及代价、建议和不决定的影响。确认没有才写「无」，例中的「无」只适用于该快照。信息不足写「待验证」并指定核实人。例行核实交给责任人，涉及目标变化、扩大授权或接受重大风险时暂停相关动作，按原决策分级升级。

**在隔离副本中分别改变一项输入**

| 对照 | 输入与依据 | 应改写的结论及动作 |
|---|---|---|
| 缺发布证据 | 保留〔2、3〕中的实现与验收，移去〔4〕的正式发布记录及版本映射 | 已验收，发布待验证。Manager 核实正式发布记录和版本，不用候选推断已发布。 |
| 替代冲突 | 同一时点，副本甲的 T079 替代标记指向 T091，副本乙的替代依据指向另一后继 | T079 的后继待核对。列出甲、乙两处，由 Manager 核对原记录并同步各入口。暂停推荐该项，不据此领取、取消或发布。 |

以上对照仅用于演练。缺证只影响相应结论，同一口径的冲突才需核对双方出处。原始就绪和可执行的口径不同，2 和 0 可以同时成立。不要在真实旧卡上试操作。

**如何独立试读**

1. 由未参与编写或实现的另一位负责人开新会话，确认项目身份与读取范围。固定版本、工作包、时点和来源，核对目标、交付、复审、验收与正式发布，分别检查两个对照。
2. 只给试读者看上方引用的一页，事先不透露答案。从整页可见计时到首次独立准确复述完五项，含阅读和回答。60 秒内独立完成才计达标。对照来源逐项记正确、遗漏或误解，记录求助、翻卡、误领意图与原因，超时或中止也记实际秒数。
3. 在现有 REPORT 或交接中记日期、场景、版本、快照、会话与试读者代号、首次或复试、原话摘要、证据位置、处理人、处置与复试结果。按场景分列独立人数、首次达标数 / 首次试读数、完整试走、中止和复试次数。重复阅读不增加首次样本。未执行或分母为零写「未测」，无依据写「待核对」。

若同时跟踪协作成本，从接收意图到交付反馈前，因已有信息能回答的问题而停下等用户回复，每次合并询问计一次例行打断。必要授权、重大决策和访谈单列。核实身份、范围和有效租约后，记误拒数 / 合法尝试数及恢复耗时，单纯警告另列。按事先确认的范围，记录因无关要求实际返工的独立事项数、原因与耗时。建议、范围内修复和重大风险处置另列。推演与实跑分开统计。

### 4.4 任务、评审与返工

```bash
# manager 创建任务（必须绑定子项目；默认 single，不自动生成 review 任务；
# 需要独立评审时用 --pipeline implement-review|fix-verify 或 --review-mode independent）
mf task create --title "实现 X" --risk high --delivery backend \
  --allowed-path "src/**" --acceptance "命令 mf X 成功" \
  --estimate "{vu: 2, effort_hours: 3, confidence: medium}" \
  --verify "pytest tests/x.py::test_y" --slice S1
mf task validate R1-P1-T001
mf task prompt R1-P1-T001

# worker
mf task show R1-P1-T001 --packet
mf task start R1-P1-T001 --owner worker-1
mf task submit R1-P1-T001 --handoff <bundle>/handoff.md
mf task prompt R1-P1-T001

# P4/P5 轻量任务：spec_package 为空时用 --spec-lite（P2/P3 仍必须 accepted SP）
mf task create --title "P4 轻量任务" --delivery backend --spec-lite spec-lite.yaml \
  --allowed-path "src/**" --acceptance "测试通过"

# worker 心跳与 manager 后台监控（1.3.1 引入；1.3.3 终态语义）
mf task heartbeat R3-P4-T001 --state working --step "实现 X" --last-tool Bash
mf task watch R3-P4-T001 --timeout 1800 --stale 300 --interval 10
mf task watch R3-P4-T001 --until-terminal --timeout 3600 --stale 300 --json
mf task watch R3-P4-T001 --timeout 600 --stale 120 --stop-on-stuck --json

# 独立评审（review 任务，未参与实现）
mf task show R1-P1-T002 --review-packet
mf task start R1-P1-T002 --owner reviewer-2
mf task submit R1-P1-T002        # 只需 review.md + review-handoff.md

# manager 验收
mf task accept R1-P1-T002 --verdict PASS
mf task accept R1-P1-T001 --verdict PASS
# 设计评审卡（manager 自持）：manager 自己 start/submit/accept
# mf task start R1-P1-T003 && mf task submit R1-P1-T003
# mf task accept R1-P1-T003 --verdict PASS
# critical 任务必须记录用户验收：
# mf task accept <task> --verdict PASS --user-approved-by <用户/记录>
```

**manager 自持任务（review/verify/document/decision）**：

- 设计文档/规格评审卡由 manager 执行（owner_role/executor_role=manager）；
  manager 可 `mf task start/submit` 并验收该卡，实现/设计任务仍由 worker/designer
  执行，manager 不得执行或自验收实现。
- 独立评审卡（executor_role=worker）manager 只验收，不能 start/submit；
  评审者不得是实现者。
- ready 状态的自持卡可取消：`mf task reject <id> --reason ...`（review 卡置
  cancelled 并解除目标评审门）或 `mf task withdraw <id> --reason ...`；
  manager 不能用这两个命令代取消 worker/designer 的 ready 任务。

**已被替代的任务（1.3.7）**

- 在原任务目录的 `SUPERSEDED.md` 中分两行填写
  `superseded_by: <后继任务完整 ID>` 和 `basis: <CHG/BUG/MFP 编号>`。
  保留原正文中的替代标记。凡有替代标记，禁止派发和执行原任务。
- manager 应核实本地依据明确关联原任务与后继任务。信息缺失或标记冲突时，
  暂停核对，禁止执行或取消。无标记的普通 `ready` 任务按原流程处理。
- 仅当依据明确、原任务由 worker 负责、无人占用、处于 `draft` 或 `ready`
  且为文档或发布任务时，manager 才可显式取消原任务，命令格式为
  `mf task supersede <task_id> --reason "superseded-by CHG-xxxx ..."`。
  取消会记录理由和事件，不推进 pipeline 或后继任务。请勿用历史任务试跑。

**任务包与上下文**：

- 任务包按 effort（XS/S/M/L/XL）分配预算，并预置 allowed_paths 前缀的代码入口清单；
  `## Code entry index` 对 >64KB 文件追加 Top 入口（Python 顶层 class/def、
  Markdown 1–3 级标题，行号+字节偏移；最多 5 个文件×12 入口）。
  超预算用 `mf context expand <path> --reason packet_missing` 分段读取或拆分任务；
  单段 >256KB、非法区间、非 UTF-8 边界拒绝；`.impl-wt` 路径一律 fail-closed。
  详见 `docs/READ-POLICY-1.3.1.md`。
- worker 可受控 `mf context show/expand` 活动任务 bundle、评审目标、allowed_paths 与
  任务包 must_read 契约基线（TASK.yaml/REQ/SPEC/标准/BUG/MFP，写 READ-LOG）；
  非 must_read 仍拒绝。
- review 任务可读 `review_scope` 内任意大小文件；start 时自动继承目标任务的
  allowed_paths（记录 `scope_inherited_from`），guard 只认当前会话最新 in_progress
  任务；`review_scope` 外仍拒绝。
- 评审包按 `reviews` 目标嵌入被评审任务的摘要/关键 hunk/证据索引；证据缺失显式报错；
  超预算输出 `## Truncation notice`，用 `mf context expand --reason packet_missing`
  只读补读。
- **心跳与后台监视（1.3.1 引入，1.3.3 终态语义）**：worker 在 start 后、长命令
  前后、异常时与 submit 前 `mf task heartbeat <task> --state ...`（working 默认/
  waiting/long_tool/blocked/error/done；仅 in_progress 且 lease 有效可写）。
  manager 用 `mf task watch <task> --timeout/--stale/--interval` 有界轮询，
  输出 `classification`（terminal/timeout/status_changed/stuck/stale-heartbeat/
  done-without-submit）；**非终态不 exit 0**。需要等任务真正结束时用
  `--until-terminal`（终态默认 submitted/blocked/accepted/rejected/cancelled，
  可用 `--terminal-states` 覆盖）；链任务可用 `--until-stage <Sx>` 等阶段终态。
  退出码：0 终态 submitted/accepted，2 blocked/rejected/cancelled，3 非终态/
  超时/status_changed/stale-heartbeat，4 stuck，5 done-without-submit，6 无心跳/
  legacy；`rework` 为 3，旧脚本可加 `--legacy-exit-codes` 一版把 rework 映射回 2
  （不恢复非终态 exit 0）。`mf task rework` 重置 heartbeat，watch 以
  `lease.session_id` 为权威：旧会话 heartbeat 判 stale-heartbeat 继续监视，
  不误报 done-without-submit。默认 notify-only；`--stop-on-stuck` 只停止
  heartbeat.session_id 匹配的 background agent；`done/stopped` 会话状态不代替
  `submitted` 终态。

**状态与流转**：

- 每个任务状态都有 `next_owner`；`mf task prompt` 明确下一责任 agent。
- `mf task list` 默认只列活跃任务；`--all` 含 accepted/cancelled。
- `mf task withdraw <id> --reason ...`：仅 submitted 且下游未处理（review 仍
  draft/ready、依赖未开始、父任务未验收）可自撤回；review 取消/挂起；已处理拒绝。
- `mf task submit --blocked`（或 handoff 结论写 `BLOCKED`）转 manager 裁决：
  任务状态 `blocked`、next_owner=manager，关联 review 保持 draft/ready；
  manager 改卡/扩 allowed_paths 后 worker 用 `mf task start/rework` 重新开始。
- 提交后不可直接编辑；review `NEEDS_REWORK` 后实现 worker 直接
  `mf task rework <id>` 返工；范围外事项用 `needs: acceptance|bug|mfp|chg` 标注。
- **发布任务**：每个版本一个 release task（`release_version` 字段）；步骤表写
  `step/executor/next_owner/evidence/gate`，每一步交接前 `next_owner` 必填，
  `mf task prompt` 显示下一责任；发布≠关闭，归档/REPORT/close 归 P6。
  1.3.3 起可 `--pipeline release` 建发布链（prepare→review→publish→smoke→
  final-review，阶段共享一个任务 ID 与验收）；legacy `release_steps` 只读兼容。
- `mf task submit` 只校验本任务变更：并行任务按活动窗口隔离；单任务越界仍拒绝；
  diff.patch 包含未跟踪新增文件；task start 前的未跟踪文件与 gitignored 构建产物
  不阻塞提交（MFP-0030）。
- 任务 bundle 匹配使用完整任务 ID；跨 roadmap/phase 的同尾号任务不会互相放行。

**自动评审（REQ-0026）**：

```bash
mf task review dispatch R1-P1-T002 --host claude-code --owner reviewer-2 \
  --session-id <uuid> [--fallback ...]
```

- 只记录 `spawn-requested`，不伪装已执行；宿主不可用时用 `--fallback` 记录
  `orchestration.fallback`，由 manager 人工派单。
- 设计评审=manager；实现/verify 评审=独立 worker（不同 owner/session）；
  同 session/owner/实现者拒绝。
- `rework_count` 第 3 次 `NEEDS_REWORK` 停止自动并升级 manager/user；
  3 次尝试未果必须查官方文档/GitHub/论坛并留证，否则 BLOCKED 提交被拒绝。

**安全卡 v2**：

- 安全类任务（guard/权限/白名单/路径策略/hook/发布门禁或 `security.applies: true`）
  必须含威胁模型、负面不变量、负向矩阵（`id/category/command/expected/evidence`）
  与 `fail_closed` 可证明范围；缺项 create/start/validate/doctor 拒绝。
- 用 `mf task create --security <security.yaml>` 写入安全字段；活跃任务按
  `security.schema: 2`/`compat: v2`/可执行 evidence，历史任务 warning。
- 安全类任务先写负例再实现；L1 证据必须含正/负例表与攻击面矩阵，不用高层条目替代。

### 4.5 上下文、guard 与归档

```bash
mf context show                      # 热区文件大小/总量/预算
mf context expand src/app.py --reason packet_missing --start 0 --end 65536
mf context log                       # READ-LOG / allow/deny 查询
mf archive list
mf archive show R1 --reason human_audit --grant <id>
mf archive authorize --role manager --roadmap R0 --scope 'phases/P4/tasks/T048/**' \
  --purpose human_audit --ttl-minutes 30
mf archive revoke <id>
mf archive export --grant <id> --to roadmap/R1/inputs/archive-r0
```

- `mf context expand` 分段读取并写 READ-LOG；`2>&1`/`2>/dev/null` 不再误判写入；
  超段/非法区间/超 `--max-bytes` 拒绝；任务包对 >64KB 文件提供入口索引（行号/字节
  偏移），先索引后分段；`.impl-wt` 路径 fail-closed（即使 allowed_paths 显式包含）。
  详见 `docs/READ-POLICY-1.3.1.md`。
- guard 覆盖 Read/Write/Edit/Grep/Glob/Bash；拒绝信息含角色/当前任务/lease/
  allowed_paths 与合法通道；allow/deny 持久化，可用 `mf context log` 查询。
- **archive 默认 deny**：用户 TTY `mf archive authorize` 生成短时 grant
  （role/roadmap/scope/purpose/TTL/bytes/files/one-shot）；`archive show` 必须带
  reason；`archive export` 到 `inputs/` 并带 digest/SOURCES；maintainer root 免 grant。
- **maintainer root**：meta-flow 内读写执行、非阻断审计、防自升级；外部动作仍需用户
  短时授权。

### 4.6 MFP 与 BUG

**MFP**：

```bash
# 生产项目（manager/designer/worker）
mf improve new --title "补充 task 命令"
mf improve new --local --title "worker 被工具缺口阻塞"
mf improve validate MFP-0001
mf improve submit MFP-0001
mf improve triage MFP-0001 --decision accepted --next-step design
mf improve sync --project-dir <生产项目根> --source <源码目录>

# meta-flow maintainer
mf improve list --inbox
mf dev improve import <project>/MFP-0001 --kind requirement
mf dev improve import <project>/MFP-0001 --kind bug --already-implemented \
  --version 1.0.3 --commit <sha>
mf dev improve archive <project>/<MFP> --source <源码目录>
mf dev improve update MFP-0001 --status verified --version 1.1.0 --commit <sha>
```

- 本地 ID：`MFP-<project>-<seq>`；只有 meta-flow maintainer 可归档/同步；
  非 maintainer 归档/同步拒绝（rc=3）。
- **生产 maintainer（1.3.3）**：安装镜像按 `project_kind=production` 渲染，
  维护本项目 meta-flow 流程/工具，管理
  `~/.meta-flow/improvements/inbox|drafts/<project_id>/`；不读写本机 meta-flow
  源码/全局管理文件，不代替 manager 决策。本项目 MFP 推送仍走“全局 inbox →
  meta-flow maintainer 导入/归档”；`mf improve push` 受控推送在 1.3.3 未交付
  （T057 跳过，post-release），不要按模板中该命令执行。
- **T010/BUG-0001（N14）**：`mf dev improve import`/`update` 对 MFP 内容 id 与
  `source_record` ref 做白名单校验，拒绝 `../`、绝对路径、路径分隔符、空/保留名与
  symlink 目录/目标；inbox/open/closed/records 写入限定在 `improvements/` 内；
  合法旧 MFP 不受影响。

**BUG**：

```bash
# external（试运行/用户可见）
mf bug add --title "登录报错" --severity major --requirement REQ-0001
mf bug fix BUG-0001
mf bug verify BUG-0001
mf bug close BUG-0001 --verification <VR-id> --confirmed-by <用户> --note "用户确认关闭"

# verification（实施内）
mf bug add --flow verification --subproject backend --title "回归失败"
mf bug fix BUG-0002          # fix_owner 必填（按命令提示填写）
mf bug verify BUG-0002 --by worker-2
mf bug close BUG-0002 --verification <VR-id> --by worker-2

# 升级与审计
mf bug escalate BUG-0002 --reason "跨子项目接口"
mf bug show BUG-0001 --packet      # 最小修复上下文
mf bug audit                       # 检测绕过 CLI 的状态篡改
```

- external 新 schema 仅 `pending_user_close` 可关，必须用户确认；`fixed/verifying`
  直关仅限 T038 前无 flow 历史 BUG。
- verification `open→in_fix→fixed→verified→closed`；fix_owner 必填；非修复者 viewer
  关闭（`closure_type=viewer`）；同一宿主会话不能自验自关。
- closed 默认不可见；查询需 `--include-closed --authorized-by <用户> --reason <理由>`
  并写 READ-LOG；同子项目当前 R 的 closed verification 对 worker 只读可见。

### 4.7 文档、技能与验证

```bash
mf docs check
mf docs summary
mf skill list --role worker
mf skill show verification
mf skill validate
mf verify record --layer implementation --scope "登录" --result PASS \
  --task R1-P1-T001 --requirement REQ-0001 --command "pytest ..." \
  --result-digest <sha256> [--reuse-of <VR>] [--artifact <path>]
mf verify list --layer implementation
mf verify index                      # 证据索引与 evidence debt
mf bug show BUG-0001 --packet
```

- **文档模型**：继承文档（architecture/standards/knowledge/ROADMAP）与过程文档
  （SPEC/DP/WP/TASK/VR/BUG/RELEASE）分层；SPEC 目标 P2 `specs/`，legacy `specs/`
  兼容读取；worker 只读当前 R。
- **技能**：角色提示词只定义身份/权限/工作区；活动步骤见 `mf skill`；
  `mf bootstrap/upgrade` 分发 `~/.meta-flow/templates/skills/` 与
  `contract/skills/`，`mf skill validate` 校验所有已发现技能。发现顺序：
  子项目 `skills/`、`templates/skills/` → contract `skills/` → 全局（最低优先级；
  项目同名技能覆盖全局）。
- **验证记录**：VR `items[]` 含 command/environment/result_digest/reuse_of/retention；
  `PASS` 摘要+digest，FAIL/BLOCKED/高风险保留原始；fingerprint 不变才可复用。
- **安全卡**：`mf verify security-card --path <SECURITY-CARD.md>` 校验信任边界/
  攻击者能力/可证明 fail_closed/不可防残余/风险接受人；活跃任务 fail-closed，
  历史任务 warning，design 豁免。
- **工具输出压缩（1.3.1）**：pytest 用 `-q` 并只回传摘要/失败断言/尾部；git 先
  `--stat/--name-only`；grep 限定路径并带 `-n`；Bash 只回传退出码、关键行与证据
  路径，全量日志写 evidence。禁止把全量输出复制进对话/dev-record/handoff。
  统计口径与 W4 对比方法见 `docs/TOOL-OUTPUT-1.3.1.md`。
- **1.3.1 专题文档**：读取策略 `docs/READ-POLICY-1.3.1.md`、输出压缩
  `docs/TOOL-OUTPUT-1.3.1.md`、心跳/监视 `docs/HEARTBEAT-WATCH-1.3.1.md`、
  维护/派发 `docs/MAINTENANCE-1.3.1.md`。

### 4.8 发布、branch-aware 与归档

```bash
mf release freeze --version 1.3.0 --task R3-P3-T016   # P3 退出后正式首发
mf release check --version 1.3.0 [--require-tag] [--json]
mf release list --roadmap R3
mf release show --version 1.3.0
mf phase exit --approved-by user
mf roadmap branch --use --approved-by <user>   # P5 维护分支（默认 r3-maint）
mf roadmap branch --clear
mf roadmap close R3
```

- 发布阶段：P1/P2 禁止；P3 active 仅预发布（alpha/beta/rc.N）；P3 退出后可正式
  `x.y.0`；P4/P5 可发布 `x.y.z`（首发后 z≥1）；P6/closed 禁止。阶段门属用户门禁，
  `--force` 不能绕过。
- 发布分层：`x.y.0` 首发/安装面/工具链由 maintainer 发布；P4/P5 常规 `x.y.z`
  可由 manager 直发（用户授权、`mf release check` 通过、不改功能源码）。
- 版本一致性（MFP-0028）：发布清单、`pyproject.toml`、源码 `__version__`、
  `delivery.yaml`、`RELEASE-NOTES.md` 与 git tag 必须与目标版本一致；
  `--require-tag` 要求 `v<version>` tag 存在且指向的版本文件一致；技术校验不可绕过。
- `mf release freeze` 记录 branch/commit/worktree_dirty；R2+ 正式 freeze 必须
  `--task <release-task>` 且任务 `release_version` 匹配、状态 accepted/submitted。
- branch-aware：默认 main；`mf roadmap branch --use [name] --approved-by <user>`
  记录 `maintenance_branch`（默认 `r{n}-maint`），`--clear` 清除。guard 对可证明
  解析的 `git push` 只允许当前分支；非当前分支/删除/`--all`/`--mirror`/动态 ref
  拒绝。工具不自动创建/切换/合并分支。
- 不可防范围：GUI/IDE、guard 外 shell、用户终端、PATH 劫持、改名 git/source、
  global/system/include 配置等（BUG-0019/BUG-0020）；风险接受人 manager/user。
- `mf roadmap close` 需要 P5 退出 + 用户批准 + 已冻结；生成关闭报告、下一版本交接、
  `LESSONS-R{n}.md`，并把任务/阶段报告/VR/BUG/release 清单迁入 `archive/R{n}/`；
  如使用维护分支，需合并证据（`merge_commit`/`reviewed_by`）与 main 交接。

### 4.9 维护者

在绑定的项目目录运行维护命令。`mf dev clone`、`mf dev update`、`mf dev install`
分别需要本项目有效的 `git clone`、`git pull`、`install` 外部动作授权。
助手在会话内说明项目、目标、具体操作、候选和影响，用 AskUserQuestion 或宿主等价工具询问，
提供「同意执行」和「拒绝」选项。附带条件的回复不能直接当作授权。
用户明确同意后，助手通过 `mf maintainer authorize-external --source dialog` 记录原话、原因和动作，
核对授权回执再执行。拒绝、未答或范围不明时停止。全局安装还需助手传入 `--yes`。
授权按动作名精确匹配。对话确认仅在原宿主会话有效，不能跨会话复用。
工具项目本地源码、模板、测试和项目内安装维护沿用原有范围。
工具 Maintainer 可以用 `uv pip install --offline --python evidence/test-env/bin/python evidence/<文件名>.whl`
在本项目维护目录下验证构建结果。解释器必须属于 evidence 下已创建的隔离虚拟环境，wheel 也必须位于 evidence 内。
超出读取预算时，可对已授权文件使用 Read 的 offset 和 limit 分段读取。

Manager 用 `mf task list` 查看本地旧卡和已登记的 R5 卡，同编号以 R5 为准。
`mf task prompt <id>` 显示 R5 当前阶段和复核范围。派发前核对
`mf r5 task show <id>`，由接手人在独立会话执行 `mf r5 task preflight <id>`。
提示文本不授予租约或写权。

#### R5 任务输入、撤回与维护

Manager 在建卡时可用 `--requirement REQ-0040` 登记需求，用 `--path-base workspace` 指定工作区相对路径。实施输入用 `--read-path`，复核输入用 `--review-read-path`，产出仍用 `--allowed-path`。输入只读。对尚无提交历史、无有效租约且处于待领取实施阶段的卡，先看 `mf r5 task show <id>`，再用 `mf r5 task configure <id> --expected-rev <当前版本> ...` 补充关联、路径基准和输入。完成后按新版本领取。

当卡上产出在同项目契约库时，文件工具以实际工作目录定位。暂存和提交使用卡上路径，如 `mf r5 evidence stage demo-contract/roadmap/report.md --task-id T --candidate T --media text/markdown`。挂接证据后提交该路径，未跟踪文件还需本轮登记。不要在提交参数中加 `../`。复核会重新核对本轮文件摘要。

Worker 和 Designer 可主动撤回本人本轮未被下游处理的提交。先查任务当前版本和提交 ID，在原会话执行 `mf r5 task withdraw <提交ID> --expected-rev <当前版本> --reason <原因>`。只有确认取得新租约后才可修改、自验和重提。下游已接手时走正常返工流程。

Maintainer 在绑定范围内以本人身份办理 R5 任务。例外操作先运行 `mf r5 task intervene <id> --operation <动作> --expected-rev <当前版本> --reason <原因>`。动作包括 release（收回租约）、takeover（接管待执行阶段）、recall（撤回待验收提交）、reopen（重开已验收任务）和 waive-review（例外免审）。先核对返回的对象、影响、恢复办法，使用 AskUser 询问用户。用户明确同意后，保留原参数并带上返回的 `--confirm` 值和用户原话 `--user-response` 重试。目标或版本变化后重新核对。免审不产生独立 PASS，不能用作独立复核的发布证据。

Manager 可以先用 `mf agent dispatch --target worker --directory <子项目> --check` 检查绑定和 Hook。
实际派发时去掉 `--check`，通过 `--instruction` 传入本轮任务说明。
S1 提交并归还租约后，使用相同目录和 `--target reviewer` 启动独立复核。
每次派发后回读任务、提交、复核结论和租约。若启动失败，先查在途状态，避免重复派发。

`mf policy validate` 核对项目策略，Maintainer 在绑定目录用
`mf policy apply < candidate.yaml` 替换通过校验的配置。
`.meta-flow/policy.yaml` 的 `logging` 默认关闭。开启后命令原文可能包含敏感信息。
跨项目读取由用户在独立终端按会话授权。详见[角色、操作与资源授权](docs/AUTHORIZATION.md)。

```bash
mf dev status
mf dev clone
mf dev update
mf dev install --yes
mf install claude --project-dir <根> --force
mf install worker --project-dir <子项目> --force
mf uninstall claude --project-dir <path>
mf dev improve import/list/update
mf dev improve archive <project>/<MFP> --source <源码目录>
mf improve sync --project-dir <生产项目根> --source <源码目录>
```

- `mf dev status` 在 `source_dir` 缺失/不是 git 仓库时显式报错，提示 `mf dev clone`
  或 `--source`。
- MFP-0029：`mf dev install` 已默认注入 `UV_NO_CACHE=1`；安装后务必用 `mf --version`
  与关键命令（如 `mf task --help`）确认全局工具与源码 HEAD 一致。
- `mf bootstrap --force` 只刷新 `~/.meta-flow`，不触碰 contract；contract 内容变更走
  manager 的评审/变更流程。
- Git：`mf task submit` 不创建 commit；push/merge/tag、发布/部署、网络与真实安装
  必须用户显式授权。
- MFP 归档/同步是 maintainer 唯一职责；生产项目 maintainer 不归档 MFP。
- 1.3.5 maintainer 安装：已接入项目根 `mf install claude --agent maintainer`
  只追加 maintainer agent（根默认仍 manager）；独立 maintainer 会话用
  standalone（`--project-dir <root>/.meta-flow/maintainer --workspace-root
  <root> --contract-dir <contract> --force`）。生产 MFP 仍写
  `~/.meta-flow/improvements/drafts|inbox/<project_id>/`，不写 contract；
  详见 [docs/USER-MANUAL-1.3.5-UPDATES.md](docs/USER-MANUAL-1.3.5-UPDATES.md) §1。

## 5. 故障排查

| 现象 | 处理 |
|---|---|
| `角色: unbound` | 在 workspace 根/contract/子项目运行，或显式 `MF_ROLE`；首次 init/attach 由安装角色 bootstrap |
| cwd 在子项目但角色显示 manager/worker 不符 | 查看 `mf role` 来源；会话锚点由 SessionStart 写入。用户终端 `mf role --as <role> --reason <原因>` 重置，`/clear` 会按会话目录重写 |
| `mf role --as` 报非 TTY | 只允许用户在终端执行；AI Bash 工具不能切换角色（防自升级） |
| designer 写文件被拒 | designer 只能写 `architecture/`、`specs/`、P2 设计包与任务 bundle；子项目源码/需求/发布禁止写入 |
| design 任务 worker start 被拒 | design 责任主体是 designer；worker 不得冒充；manager 派 designer 任务并等待 designer 会话 |
| `mf install designer` 被拒 | 目标目录必须是 contract（含 `.meta-flow/role.yaml` 或 `workspace/`）；设计区安装不写交付库 |
| worker 任务命令 rc=3 | 无交付根绑定：加 `--project-dir <交付库>` 或进入交付库目录 |
| 根 CLAUDE.md 被判 modified | 运行 `mf workspace link` 刷新 install digest；再 `mf doctor` |
| `mf dev status` 报源码不存在 | 运行 `mf dev clone` 或 `--source <有效源码目录>` |
| `mf roadmap classify` 被拒/要求用户终端 | R2+ 已取消 flow_profile（非 0 退出属预期）；仅 R0/R1 历史 profile 只读，AI 会话不能代选（防自升级） |
| `mf task withdraw` 被拒 | 仅 submitted 且下游未处理（review 仍 draft/ready、依赖未开始、父任务未验收）可撤回；已处理改用 rework/CHG/BUG/新任务 |
| review dispatch 显示 spawn-requested 但未执行 | dispatch 只记录调度请求，不伪装执行；宿主不可用时用 `--fallback` 记录 `orchestration.fallback`，由 manager 人工派单 |
| review 任务提交提示缺少 handoff | review 只需 `review.md` + `review-handoff.md`；implement/fix 才要求 handoff/dev-record |
| review `NEEDS_REWORK` 后如何返工 | 实现 worker 直接 `mf task rework <id>`；范围外事项由 reviewer 标注 `needs`，manager 另开单 |
| `mf work` 命令被拒/跨项目 | 工作包/设计包按子项目 + 当前 R 隔离；确认 cwd/子项目/路标一致 |
| `mf work decision` 记录 D0/D1 被拒 | D0/D1 只能由 manager 记录用户确认（`--confirmed-by`+`--note`）；worker/designer 不得代记 |
| `mf design accept` 失败 | 设计包必须存在、已提交且同 R/子项目；designer 产出后由 manager 验收 |
| archive show/export 被拒 | archive 默认 deny；用户终端 `mf archive authorize --role ... --roadmap ... --scope ... --purpose human_audit` 生成 grant，再带 `--grant <id>`；maintainer root 免 grant |
| `mf doctor docs` 报 legacy 文档问题 | 1.1.0 对 legacy 文档输出 F3 docs debt（当前 27 条）；新/活跃文档按 front matter/篇幅/孤儿检查整改，迁移/R2 收尾 |
| MFP import/update 报非法 id/ref | 1.1.0 起校验内容 id 与 `source_record` ref（拒绝 `../`、绝对路径、分隔符、空/保留名、symlink）；修正 MFP 内容后重试 |
| 安全卡提示 schema/compat 不符合 | 活跃任务按 v2：`security.schema: 2`、`compat: v2`、可执行 evidence；历史任务 warning 不阻断 |
| release freeze 拒绝 MAJOR | 在 ROADMAP 声明 `version_major`/`version_range`；例外用 `--force --reason --approved-by` |
| release freeze 阶段被拒 | P1/P2 禁止发布；P3 active 仅 alpha/预发布，先 `mf phase exit` 再正式冻结；P4/P5 修复可直接冻结（阶段门不可 `--force` 绕过） |
| release freeze/check 报版本不一致 | 同步 `pyproject.toml`、源码 `__version__`、`delivery.yaml`、`RELEASE-NOTES.md` 与发布清单；tag 指向旧版本时重打 `v<version>`（MFP-0028） |
| `mf --version` 仍是旧版本 | 源码 `__version__` 未更新，或全局工具未重装：`UV_NO_CACHE=1 mf dev install --yes`（MFP-0028/0029） |
| 追踪矩阵出现旧任务/重复 BUG | 使用默认当前路标追踪；仅在审计时 `--archive` |
| `mf req trace --check` 返回 1 | 按输出逐项补 SPEC/TASK/证据/VR，关闭 BUG/MFP/CHG 或登记原因；仅审计历史时用 `--archive` |
| 工作区内 pytest 角色门失败 | 0.1.1 起测试已隔离 cwd/MF_ROLE；仍失败时检查是否自定义 fixture 设置了角色 |
| worker 读到 >64KB 文件被拒 | 用 `mf context expand <path> --reason packet_missing`；常规 Read/cat 受预算限制 |
| 评审包显示证据缺失 | 目标任务未提交或未固化 dev-record/handoff/diff；先完成目标任务 submit 再生成 |
| Bash 被 guard 拒绝 | 检查路径是否在契约基线/其他交付库/allowed_paths 之外；worker 用任务 bundle 与合法 CLI；变量/嵌套 shell/eval/source/进程替换无法安全解析时会被保守拒绝 |
| 提交后需要修改文件 | 不能直接编辑；review NEEDS_REWORK 后 `mf task rework <id>`；本地 MFP 例外（`.meta-flow/improvements/MFP-*.yaml`） |
| 看不到 guard 拦截原因/审计 | deny 信息含角色/任务/lease/allowed_paths；manager 用 `mf context log` 查询 allow/deny |
| 任务提交提示越界但文件属于并行任务 | 确认两个任务都处于重叠活动窗口且 allowed_paths 不相交；非活动改动仍会被拒绝 |
| 提交仍报 egg-info/构建产物越界 | 1.0.2 起提交快照排除 gitignored 与 start 前未跟踪文件；若仍报错，确认 `.gitignore` 规则并运行 `git status --ignored` 核对 |
| `mf doctor` 报“状态对账” | state 派生快照过期：运行 `mf state rebuild`；不要手工编辑 `state/current.json` |
| worker `mf bug show` 被拒 | 1.0.2 起只允许读取活动任务 `fixes`/`inputs.bugs` 关联的 BUG；非关联 BUG 由 manager 读取 |
| 写 `.meta-flow/handoffs|dev-records/<task>.md` 被拒 | 1.0.2 起仅当前 in_progress 任务的本地副本可写；提交后需 manager 重开 |
| 安装镜像被 git 跟踪 | 确认 `.gitignore` 含 `# >>> meta-flow install mirror >>>` 块；运行 `mf install/upgrade` 修复 |
| `mf roadmap classify` 对 R2+ 非 0 退出 | 预期：`flow_profile` 已退场，使用固定 P1–P6；R0/R1 历史 profile 只读 |
| `mf task create` 报当前阶段为空阶段 | 若增量已获批准：`mf phase enter <P> --reason <原因>` 将 active-empty 转非空（追加 `phase.enter<empty=false>`）；否则 `mf phase exit --empty` 退出。已 `exited` 阶段不可重入，`--force` 不绕过 |
| `mf phase show` 报空阶段存在 PLAN/任务 | fail-closed 告警：先确认增量并转非空，或移除 PLAN/清理任务卡；工具不自动删除、不判脏数据 |
| 新路标激活后能否直接建任务 | `mf roadmap plan <R> --activate` 默认 P1 active 非空；若历史状态残留 `phase_empty=true`，用 `mf phase enter P1 --reason <原因>` 转非空 |
| `mf release freeze` 报“仅允许 alpha/预发布” | P3 active 不能正式 freeze；先 `mf phase exit P3 --approved-by user` 再冻结 `x.y.0` |
| `mf release freeze` 报 `--task` 缺失 | R2+ 正式发布必须链接 release task（`--task R2-P3-T008`）且 `release_version` 匹配 |
| `mf release check` 报 `release_notes` | 根 `RELEASE-NOTES.md` 缺少 `## <version>` 小节；先同步发布说明再 check |
| 非 main 分支 freeze 被拒 | P5 用 `mf roadmap branch --use [name] --approved-by <user>` 记录维护分支 |
| worker 执行 `mf release *` rc=3 | release 命令只允许 manager/maintainer；worker 只准备证据 |

## 6. 附录：命令速查

| 领域 | 命令 |
|---|---|
| 安装/工作区 | `mf bootstrap`、`mf install`、`mf uninstall`、`mf upgrade`、`mf workspace init/attach/add-project/link/sync/status` |
| 角色/上下文 | `mf role`、`mf context show/expand/log/policy`、`mf hook pretool/session-start` |
| 规划 | `mf req add/list/show/update/trace/validate`、`mf roadmap show/plan/close/sizing/classify/branch`、`mf phase show/enter/review/exit` |
| 设计/工作包 | `mf design create/list/show/accept`、`mf work create/task/start/decision/verify/accept/list/show` |
| 任务/评审 | `mf task create/list/show/validate/start/submit/accept/reject/prompt/rework/withdraw/heartbeat/watch`、`mf task graph/plan/next/release/summary`、`mf task review dispatch` |
| 文档/技能 | `mf docs check/summary`、`mf skill list/show/validate`、`mf doctor [docs|process]` |
| 验证/发布 | `mf verify record/list/show/index`、`mf release freeze/check/list/show` |
| MFP/BUG | `mf improve new/triage/validate/submit/sync`、`mf dev improve import/list/update/archive`、`mf bug add/list/show --packet/update/fix/verify/close/escalate/audit` |
| 归档/维护 | `mf archive list/show/authorize/revoke/export`、`mf maintainer authorize-external`、`mf dev clone/update/install/status` |
| 状态/审计 | `mf status`、`mf log`、`mf doctor`、`mf state show/rebuild` |

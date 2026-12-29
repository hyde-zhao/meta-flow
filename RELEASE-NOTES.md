# 发布说明

## 1.5.2

### 角色协作和技能

- Manager 先明确使用者、成功条件和约束来源。Designer 比较复用、调整现有职责和新增机制的代价，走通正常操作和失败恢复。Worker 报告可复现的偏差，独立复核按影响区分阻断项和建议。
- 首次查询任务无需领取。提交时重新核对文件归属、轮次和写权。交接遇到冲突时先保留已有工作，再按文件确认责任人。
- Manager 通过项目契约生成角色入口和技能。Codex 从 `.agents/skills` 读取，Claude Code 从 `.claude/skills` 读取。每端有三项角色技能和独立的 `reviewer`。加装另一端时保留已有定制。各仓按实际生成文件维护 Git 忽略规则，保留已跟踪文件的状态。

### 从 1.5.1 升级

1. 备份用户区、reviewer、自定义钩子和有效状态。用 `mf upgrade-r5 plan` 核对当前宿主、角色、版本、冲突和预计写入的文件。无阻断后在同一端运行 `mf upgrade-r5 apply`，核对回执与实际差异。
2. 双宿主需分别制定并执行计划。若旧忽略规则已隐藏定制的 `.codex/hooks.json`，先升级 Claude Code 时，该文件可能到 Codex 升级后才重新可见。
3. `applied_pending_reload` 表示文件已写入。请从本端绑定目录重开会话，运行 `mf role --json` 和 `mf upgrade-r5 reload`，核对技能来源、触发行为和项目状态。再次预演应无新增操作。
4. 遇到身份、登记或定制冲突时停止写入，保留已成功升级的一端。中断后先按回执核实写入结果，保全定制，再评估是否需要整体重装。请勿假定可以自动回退单端。

真实宿主验收安排在发布后。请分别核实新装和升级后的角色、技能加载、定制保留与失败恢复。离线回归尚未查明并发领取时偶发拒绝码异常的原因。

### 旧库恢复与独立复核

- R5 旧库与新版不兼容时，可用 `mf recovery inspect` 和 `mf recovery plan --mode open-only` 只读核对未完成事项。能继续使用原库的项目无需切换。
- 需要切换时，先停用旧客户端并备份。经独立签名批准后，Manager 可用 `mf recovery apply` 封存旧库并切换到空库。请按新版流程重新建卡，用 `mf recovery verify` 核对待办与需求覆盖情况。旧租约、审批和评审结论不会转到新卡。若操作中断，先运行 `verify` 核实状态，详见[切换与续办指南](docs/LOCAL-RECOVERY-R5.md#升级时只保留未完成的工作)。
- [旧版本机恢复](docs/LOCAL-RECOVERY-R5.md)现可识别两种历史续办凭据。主库序号和记录数均为 3 时，视图序号可以是 3，也可以是导入任务后产生的 4。后者须通过原始快照和同一张开放任务卡重放核验。请保留原凭据，无需手工改写序号。
- 修复 BUG-0048。独立 Reviewer 在 S2 可直接读取本轮已提交且摘要一致的复核对象和明确授权的输入，也可用 `mf context expand requirements/REQ-0041.md --reason packet_missing` 这类契约相对路径分段读取。无需重新绑定会话或领取实施租约。
- 复核需要参考 Designer 的标准技能时，任务须在复核阶段的 `read_paths` 中逐项列出对应的 `SKILL.md`。目录和通配符不会授予技能读取权限。项目拒绝策略、写入限制和跨项目隔离继续生效。

## 1.5.1

- R5 文件授权覆盖同项目契约库，证据、提交和独立复核按任务路径定位。Worker、Designer 撤回未处理的本人提交后可凭新租约返工重提。
- R5 支持登记结构化需求与阶段只读输入。Maintainer 可办理任务管理及受控例外操作，风险操作通过 AskUser 确认并记录结果。
- Manager 可以通过 `mf agent dispatch` 启动独立 Worker 和 Reviewer。Claude Code 与 Codex 均核对启动锚点、目标目录和复核职责。
- 新增动态项目策略和可选的三字段操作日志。Shell 重定向与文件工具共用路径规则，文档中的命令示例按文本处理。
- 跨项目读取需按来源会话、目录和有效期授权。升级保留用户区、Reviewer 定制和已有项目策略。

- 外部动作统一在会话内询问。用户同意后，助手记录短时授权并执行，无需用户操作终端。
- 工具 Maintainer 可在绑定目录的 `evidence/` 下使用独立虚拟环境离线安装本地 wheel 进行验证。

- Manager 的 `mf task list` 和 `mf task prompt` 可读取已登记的 R5 任务。派发前核对当前阶段、接手角色和复核范围。
- 修正帮助重定向、缺陷示例文本和部分 Worker 只读命令的误拦截。工具项目 Maintainer 可直接读取已绑定源码库中的大型文件。
- 统一 `mf dev clone`、`update`、`install` 与底层外部动作的授权检查。授权按动作名匹配，对话授权限原会话。更新前请查看用户手册第 4.9 节。
- 加强任务卡和角色绑定保护，改进 Designer 写入范围、租约检查和本机首次恢复诊断。

升级前备份本机状态与定制，升级后从各角色绑定目录重开会话，用 `mf role --json` 和 `mf doctor` 检查。遇到本机登记冲突时按 [恢复说明](docs/LOCAL-RECOVERY-R5.md) 核对原机资料，避免覆盖现有状态。

守卫只识别常见 Shell 形式，无法替代系统隔离。对话确认依赖宿主记录真实用户回应。本次定向回归未覆盖所有跨机迁移和真实外部服务。

## 1.5.0

### Added

- **R5 发布与升级基础能力**。公开命令支持盘点与比较（`mf inventory`）、只读预演/应用/恢复与宿主重载（`mf upgrade-r5 plan`、`apply`、`reopen`、`reload`）、持久任务与回执（`mf task` 提交/返工/撤回/验收/重读）、发布预检与恢复（`mf release check`、`preflight`）及作用域核对（`mf role --json`）。
- **双宿主与统一规则**。Claude Code 与 Codex 安装使用同源角色规则，支持两类项目四角色新装及从 1.3.8 直升；保留定制技能、reviewer、用户段与已有备份。

### Upgrade notes

- 升级前备份工作区配置、定制技能与 reviewer、有效状态及开放事项所需输入，核对可恢复性；先执行 `mf upgrade-r5 plan` 只读预演，遇冲突、权限变化、未知来源或预演后漂移时停止受影响写入并人工合并。
- 升级后重开宿主会话，用 `mf role --json` 核对角色、项目与作用域。升级前旧会话中的 Maintainer 锚点可能仍报 `project-root`，新会话应为 `maintainer-standalone`；不要用强制同步绕过失败。

### Known issues / Residual risks

- **真实未测**。真实 Claude Code/Codex 宿主新会话加载与行为、真实全局环境安装、外部服务与远端 Git/发布/部署、双机与试点未实测；隔离验证不能替代真实宿主证据。BUG-0044 按用户决定在隔离验证后关闭，发布后试用如遇问题另行跟踪。
- **BUG-0034 边界**。命令参数保护仅覆盖受控入口，无法保证绕过受控入口的终端操作或 shell 语义完备性，接受范围见 `standards/SECURITY.md`。

## 1.3.8（V1/R3 P4 维护版本）

### Changed

- **C · 一页进展与决策**。Manager 在对话或现有报告里按同一时点写明长期目标、本轮成果、差距、下一步与责任人、待用户决定事项。实现、验收和发布分别列依据。缺发布证据时写“发布待验证”。替代依据冲突时列出来源，写“待核对”并暂停推荐。见[手册示例](USER-MANUAL.md#一页进展与决策)。
- **D · 按客户场景验证**。Designer 根据操作人、数据、环境和失败后果，比较最低可用、推荐、增强三档投入。Manager 确认保留项、省略理由和升级条件。实施者记录正常操作、误用和恢复证据，独立复核后由 Manager 确认剩余风险与结束条件。

### Fixed

- **BUG-0041**。源模板已更新，内嵌副本仍缺少 C/D 段落，依赖内嵌内容时可能拿到旧提示。已同步 Manager、Designer 和六项技能。定向初验 40 项通过、3 项失败，修复后原组 43 项全部通过，缺陷经独立复验关闭。

### Known issues / Residual risks

- 本次调整角色提示、技能与手册，沿用现有任务资格、权限、独立复核和发布授权要求。摘要不会自动改变任务状态。
- 未测用户能否在 60 秒内独立复述五项内容。手册里的原始就绪 2、可执行 0 仅对应 1.3.7 工作包 B 发布快照。
- 本地争领与恢复、外部多客户工单服务均为手册推演。未实跑双会话争领，未接入外部服务，不能据此推断实际隔离与恢复效果。

### Upgrade notes

从 1.3.7 升级前备份定制内容。按[升级指南](docs/UPGRADE-1.3.8.md)预检并核对角色和技能的实际来源，遇到冲突时人工合并。

## 1.3.7（V1/R3 P4 维护发布）

2026-12-23

### Changed

- 安装与升级校验工作区、项目及契约库绑定。旧 `user-tty` 锚点与当前绑定冲突时会被拒绝。
- 任务状态以 `TASK.yaml` 和事件记录为准。已标记替代的原任务停止派发和执行。
  manager 可在核实依据和后继任务后，对符合条件的原任务执行 `mf task supersede`。
- wheel 携带标准文件。BUGS、CONTEXT 和 IMPROVEMENTS 的版本头更新至 1.3.7。
  CONTEXT 补充角色读写范围。全局诊断区分随包原样无头模板与需要核对的旧模板。
- 增加 Codex 工作区安装入口，调整守卫检查，优化 YAML 读取。
- 修复并行提交时的文件归属判断。仅当任务执行时间重叠且文件内容与已验收任务的提交记录一致时，
  才从当前任务的变更中排除该文件。内部文件摘要不计入业务证据，也不会列入前置验证清单。

### Known issues / Residual risks

- Codex 与 Claude 混合宿主协作尚未完成联合验收。各角色需在独立会话核对身份和锚点。
- 工作区移动后可能遗留旧绝对路径。请先核实绑定。定制标准及缺少安装摘要的标准需要人工合并。
- MFP-0155：返工时，自动生成的变更清单可能遗漏已有未跟踪文件的内容变化。
  提交前请逐项核对未跟踪文件的内容和清单，在交接记录中注明遗漏项。

### Upgrade notes

从 1.3.6 升级前备份本地配置。按[升级指南](docs/UPGRADE-1.3.7.md)预检、升级并复查。

## 1.3.6（V1/R3 P4：安全提示词/证据治理/模板治理与 1.3.6 变更包）

- 版本：1.3.6（V1/R3 P4 维护发布；用户 2026-12-12 指令：完成后提交并推送到
  GitHub；tag/push 以用户显式授权为准）
- 日期：2026-12-13
- 状态：**P4 发布候选（准备完成，未发布）**。版本单源已统一为 1.3.6
  （`pyproject.toml`、`src/meta_flow/__init__.py`、`delivery.yaml`）；
  `RELEASE-NOTES`/`CHANGELOG`/`README`/`USER-MANUAL`/`docs` 的 1.3.6 引用与
  已知问题由 1.3.6 发布任务 S1（R3-P4-T112）准备。`release/RELEASE-1.3.6.yaml`
  由 maintainer 在 S3 用 `mf release freeze` 生成；正式 freeze/preflight/
  安装升级 smoke/annotated tag/push/安装面发布由 maintainer 在用户显式授权后执行；
  本说明**不构成已发布声明**。
- 范围：1.3.6 变更包（W0 设计 R3-P4-T093/T094；实施 R3-P4-T099–T114；用户画像
  `USER-PROFILE-1.3.6-v1` 只影响协作节奏、证据粒度与成本偏好，不降低任何
  安全/验证/发布门）：
  - **安全提示词/skills 与模板（T099，S-doc）**：manager/designer must、
    worker/reviewer 精简 must、maintainer should 安全摘要（画像、拒绝语义、
    BLOCKED、残余接受/披露、不攻击 CLI）；新增 `security-review` 技能；
    DISPATCH-CARD/TASK/VERIFICATION-RECORD 模板增 preflight/attempts/effort/
    excluded/stop_conditions、test_impact/inputs 预算、receipt/证据分层/定向
    清单；`templates/standards` 新增 `SECURITY.md`、`AGENT-SKILL-CONTRACT.md`、
    `IMPROVEMENTS.md`，`SECURITY-CARD.md` 升级 v3（v2 兼容），
    `NEGATIVE-MATRIX.md` 扩充入口类别（命令首词/前缀、参数伪装、操作符/替换、
    跨项目、alias/importlib/getattr/拼接、cd/嵌套 shell/env/session_id 等）。
  - **任务状态机与派发/评审链（T100；0134+0069+0135+0136+0137+0130）**：
    1.3.6 变更包，任务状态机/派发与评审链细节以任务链 dev-record/handoff 与
    对应测试为准；不改变 review 独立性、实现者不自验收等既有门禁。
  - **发布链与 BUG 生命周期（T101；0140+0141+0139+0138+0148）**：
    release pipeline 在 S3 publish `in_progress` + S2 `PASS` 窗口可 freeze
    （legacy 无 pipeline 仍只认 `accepted|submitted`；`disabled=true` 失败回退
    同卡 legacy 后按 legacy 窗口）；聚合门只严格发布相关卡，其他版本卡/管理卡
    等放宽并写 `release.gate.relaxed` 审计；同版本未取消重复发布卡拒绝
    （`superseded` 放宽）；release scope 一次授权覆盖
    freeze/tag/push/install-smoke/upgrade 并留回执；BUG 生命周期与发布链
    配套加固（0138/0139/0148）。
  - **guard launcher chdir 与外部动作提示（T102；BUG-0035+MFP-0052）**：
    `env -C/--chdir`、`sudo -D/--chdir` 更新读 base；外部动作拒绝给出可操作
    提示（deny-with-hint）；不新增 shell 语义承诺。
  - **证据治理与受控读取（T103；0143+0142+0133）**：`mf task submit` 写
    `evidence_summary`（files/bytes/raw_files/raw_bytes/tree_digest/thresholds）
    与 ledger `task.submit.evidence_tree_digest`；standalone verify evidence
    基座改为任务 bundle（交付库 `evidence/` 写入无条件拒绝）；fix 任务
    start/rework 从 `depends_on` verify 任务注入 evidence 精确路径到
    inputs/must_read；`mf doctor process` 检查证据入库阈值；移除 ruff
    `exclude` 兜底。
  - **MFP 层级与 inbox 治理（T104；0009+0147）**：契约/传递/实施三层字段
    （`CONTRACT_FIELDS`/`IMPLEMENTATION_FIELDS`、`contract_view`/
    `implementation_view`/`split_mfp_fields`）；`mf improve submit` 写完整
    inbox 快照、契约层只回写契约字段；源码 inbox 必须扁平
    `improvements/inbox/MFP-*.yaml`，历史 shard 由 `mf dev improve
    migrate-shards`/`reconcile` 治理（默认 dry-run，`--apply` 仅 maintainer +
    `--authorized-by`/`--reason` + ledger）；生产/元项目两侧角色边界与只读
    `improvements_report`。
  - **并行快照最小隔离与 status manager-pending（T105；0011+0044）**：并行
    任务快照最小隔离与 `status` manager-pending 呈现；写域不重叠约束不变。
  - **archive move 受控授权（T106；0036）**：归档移动需受控授权并留审计，
    不自动删除/迁移；`mf archive list/show/authorize/revoke/export` 默认 deny。
  - **全局模板滞后与升级差异检测（T107；0145）**：包内
    `templates/standards/BUGS.md`、`CONTEXT.md` 增
    `<!-- template_version: x.y.z -->` 版本头；`mf upgrade --dry-run` 的
    `plan.managed_files` 对受管文件输出 `identical|template_newer|customized`
    三态与 `diff_summary`（added/removed/preview）/`sidecars`（`.new` 路径）；
    `customized` 非 `--force` fail-closed，`--force` 刷新写 `.bak`/`.new`；
    `mf doctor --global` 报告模板版本清单与滞后 warning（不改变 OK/退出码）。
  - **跨 PC 路径可移植（T108；0146）**：跨 PC 路径/配置可移植性修复；细节以
    任务链与测试为准。
  - **submit 快照只校验实际变更与只读项目豁免（T113；BUG-0037）**：workspace
    scope 任务 submit 只比较任务活动窗口内实际变更，只读子项目/未变更文件
    豁免，不再把只读快照全量误判为越界。
  - **全局模板分发文件优先（T114；MFP-0151，T107 残余）**：`mf bootstrap` 对
    `templates/standards/*.md` 采用源文件优先合并内嵌常量——同名文件内容覆盖
    旧常量，`BUGS.md`/`CONTEXT.md` 版本头与新章节随源文件分发；无源模板目录
    （wheel 安装）退回内嵌常量；全局目标仍按增量分发（`.bak`/`.new`，不静默
    覆盖），全局分发内容与包内文件逐字一致。

### Known issues / Residual risks（发布门由 manager/用户确认）

- **BUG-0034 残余（R16 `+` 前缀 shell 选项）**：1.3.6 未修复（wontfix），
  沿用 1.3.5 披露；`bash +x`、`bash +x -c '…'` 等 `+` 前缀选项未被识别为
  选项；相对已安装 1.3.3 构成越权读/写/执行通道。接受人 **user + manager**，
  目标后续版本；发布门不得记为已关闭。
- **BUG-0035 / MFP-0052 已修复（T102，1.3.6）**：launcher chdir
  （`env -C/--chdir`、`sudo -D/--chdir`）更新读 base，裸文件名校验缺口关闭；
  外部动作拒绝给可操作提示。BUG-0035 已 closed verification（非修复者复验），
  MFP-0052 随 T102 修复；发布门以 T102/T109 证据复核，不再作为 1.3.6 残余。
- **BUG-0037 pending_user_close（external）**：`mf task submit` 对 workspace
  scope 只读项目快照误判全部文件越界；fix_task R3-P4-T113 已实施、由
  T101 S2 reviewer（非修复者）验证；external BUG 终关需用户显式确认
  （`--confirmed-by` + `--note`），发布说明不代用户关闭。
- **MFP-0124 排期/残余**：按 R3 计划排期，未纳入 1.3.6 已完成声明；发布门
  不得记为已交付。
- **MFP-0146 排期/残余**：跨 PC 路径可移植随 T108 实施；残余部分（如适用）
  在发布门复核，不以本说明宣称全量覆盖。
- **1.3.6 变更包编号说明（0145/0146/0149/0150/0152/0153）**：
  - 0145：全局模板滞后与升级差异检测（T107）；
  - 0146：跨 PC 路径可移植（T108）；
  - 0149/0150/0152/0153：随 1.3.6 实施包（T100/T101/T103 等）合入的变更项，
    具体行为与边界见任务链 dev-record/handoff、对应测试与 `docs/` 文档。
- **T107 异常状态（T114 闭环）**：T107（0145）实施后存在包内
  `templates/standards/*.md` 被内嵌常量遮蔽的残余（MFP-0151）；T114 修复并补
  分发测试（同名源文件覆盖旧常量、版本头随源分发）。T107 不单独声称完整
  闭环，1.3.6 以 T114 闭环为准。
- **全局模板校验（A2，发布清单）**：发布清单含 `mf dev install --yes` +
  `mf bootstrap --force` 后检查 designer 提示词与设计说明两层影响（全局
  `~/.meta-flow/agents/designer.md` 与包内源文件一致）、skills/standards 与
  源码一致，以及生产项目 `mf upgrade --dry-run`/`mf upgrade` 后再抽查
  `.claude/agents/` 与 `CLAUDE.md` 受管块；实际执行与证据留 S3/S4，
  S1 只定义命令与 evidence 模板（见 `release/RELEASE-CHECKLIST-1.3.6.md`）。
- 1.3.2/1.3.3/1.3.5 已接受风险不变（preflight 记录非防篡改、MFP-0011 并行
  快照、宿主 `worktree.bgIsolation` 语义、1.3.1 W4 PASS_WITH_RISK、
  BUG-0026/0019/0020 等继续按后续版本处理）。

### Upgrade notes

- 升级顺序（与 1.3.5 一致）：`mf dev install --yes`（同版本源码迭代带
  `UV_NO_CACHE=1`）→ `mf bootstrap --force`（如需）→ 根/contract/
  `<workspace>/.meta-flow/maintainer`/每个注册子项目 `mf upgrade --dry-run`
  后实际 upgrade（必要时 `--force`）→ `mf doctor --global`、
  `mf doctor --path <根/子项目>`、`mf skill validate` →
  `mf release freeze` → `mf release preflight` → annotated tag →
  `mf release check --require-tag`。详见 `docs/UPGRADE-1.3.6.md`。
- 1.3.6 无数据迁移：旧任务卡/旧安全卡（v2）/旧 MFP 包只读兼容；安全卡 v3
  仅用于新卡；源码 inbox 历史 shard 只在显式 `migrate-shards` 时移动。
- 行为变化：任务链/发布链（release 窗口、聚合门、发布单卡、一次授权）、
  证据入库阈值与 bundle 基座、模板三态升级与模板版本头、MFP 字段分层、
  `+` 前缀残余（未修复，见 known issues）、launcher chdir 修复
  （BUG-0035/MFP-0052）。

### Evidence

- S1（R3-P4-T112，本任务）：版本单源一致性（`pyproject.toml` /
  `src/meta_flow/__init__.py` / `delivery.yaml` / `RELEASE-NOTES.md` 均为
  1.3.6）；`templates/RELEASE.md` 与 contract 模板逐字一致（消除唯一基线
  漂移）；全量 `uv run --frozen pytest -q` 与 `uv run --frozen ruff check`；
  证据见 R3-P4-T112 任务 bundle `evidence/`。
- V1（R3-P4-T109/T110）：1.3.6 独立验证（全量一次 + receipt/负向矩阵/发布前）；
  结论与证据见 T109/T110 任务 bundle。
- T099–T114 各任务 bundle 的 dev-record/handoff/evidence；freeze/preflight/
  安装升级 smoke/tag/push 证据由 maintainer 在用户授权后按发布步骤表执行；
  本节不构成已发布声明。

## 1.3.5（V1/R3 P4：MFP 生命周期、state 投影、归档 VR 与评审读取链）

- 版本：1.3.5（V1/R3 P4 维护发布；跳过 1.3.4，用户 2026-12-10 D0/D1 决定）
- 日期：2026-12-11
- 状态：**P4 发布候选（准备完成，未发布）**。版本单源已统一为 1.3.5
  （`pyproject.toml`、`src/meta_flow/__init__.py`、`delivery.yaml`）；
  `RELEASE-NOTES`/`CHANGELOG`/`README`/`USER-MANUAL`/`docs` 的 1.3.5 引用与
  已知问题由 F5（R3-P4-T077）更新、1.3.5 发布任务 S1（R3-P4-T085）最终化。
  `release/RELEASE-1.3.5.yaml` 由 maintainer 在 S3 用 `mf release freeze` 生成；
  正式 freeze/preflight/安装升级 smoke/annotated tag/push/安装面发布由 maintainer
  在用户显式授权后执行；本说明**不构成已发布声明**。
- 范围：REQ-0030/0031/0032；用户 2026-12-10 范围决策（U1–U9）：
  - **Tier A**：MFP 生命周期（0030/0053/0064/0014/0013-B2）、state 投影
    （quant 0029）、归档 VR/doctor（0021-C/0081；0015 按 T072 验证结论处理）、
    0133 maintainer-standalone 入口/文档。
  - **Tier B**：review 任务受控读取目标 must_read（0129/本地 0005）、guard
    读/写实参分类（0131+0128/本地 0006）、评审独立性/viewer 身份
    （0045/本地 0007）。
  - **非目标/延后**：T057 B-push 与 MFP-quant-lab-0023（quant B-push）延后；
    R4 安全硬化、成本治理（0116/0117/0132）、release 工具化（0034）。

### Added

- **MFP 生命周期（F1，MFP-0053/0064/0030/0014/0013-B2）**：
  - ID 命名空间：meta-flow `MFP-<seq>`；生产 `MFP-<project_id>-<seq>`
    （`project_id` 原样保留，允许连字符）；错误 namespace 在 create/validate/
    import 拒绝。
  - 路径：生产 `mf improve new` 写
    `~/.meta-flow/improvements/drafts/<project_id>/`，`submit` 写
    `~/.meta-flow/improvements/inbox/<project_id>/<MFP-ID>.yaml`；生产 contract
    不再接收新 MFP 正文（ROLE-R20 保持），误创建走 `mf improve cleanup`。
  - 导入冲突：同 ID 同 digest no-op；不同来源/内容默认拒绝；`--renumber` 显式
    重编号并写 `original_id`/`source_project`/`renumbered_at`，绝不覆盖。
  - 消费/去重：`(project_id, mfp_id)` 去重键；`lifecycle` 可选块；import/archive
    共享消费标记且幂等；archive index 由 lifecycle 派生
    （`mf dev improve index --rebuild`）。
  - 移动登记：append-only ledger `mfp.moved`（mover_role/source_project/
    mfp_id/action/target_project/target_dir/status/at/dedupe_key）。
  - 原生清理/对账：`mf improve cleanup --project-dir <production-contract>`
    （默认 dry-run；`--move-to-drafts`/`--discard-empty`；`--apply` 需
    `--authorized-by`+`--reason`+ledger）；`mf dev improve reconcile`
    （source 重复/消费标记/index 漂移；`--apply` 需 maintainer+授权+ledger，
    备份/可回滚）。
- **state 投影（F2，quant 0029）**：rejected 任务不再进入 `rework_tasks`/
  `next_action`；残留进 `stale_rework_tasks` 提示；`mf state show` 输出投影
  一致性检查（不一致给期望/实际/修复建议）；`mf state rebuild` 从 TASK/ledger
  重建。
- **归档 VR/doctor（F3，0021-C/0081）**：`_next_vr` 扫描活动
  `verification/` + `archive/*/verification/`，归档后不复用 ID；doctor phase
  与 `state.VALID_PHASES` 同源（P1–P6，P7/p6/随机仍 FAIL）；归档 VR legacy
  `layer` 只 warning、不 FAIL；新增
  `mf verify migrate-archive <VR-ID> [--mapping <旧>=<新>] [--dry-run|--apply
  --reason <原因>]`（默认 dry-run；apply 备份原文件 + ledger
  `verify.archive.migrated`）。
- **评审/验证读取链与 guard（F4，0129/0131/0128/0045 + 本地 0005/0006/0007）**：
  review 任务 start 继承被评审任务 `inputs`（must_read）与 `review.scope` 到
  只读 `review.inputs`（READ-LOG、预算内 `mf context expand` 分段）；
  `mf task show --review-packet` 只给路径/大小/digest 索引；verify 任务推导
  `verify_scope`，新增受控执行通道 `mf task check <id> -- <验收命令>`
  （只接受 acceptance/verify 或 pytest/ruff/uv run 验证命令，无 shell 透传，
  写 evidence/READ-LOG/ledger）；guard 区分读实参与写目标（重定向/写命令目标
  参数、allowed_paths 内 >64KB expand/验收命令放行；未知形态 fail-closed）；
  bug verify/close 先比 `fix_session` 再比唯一 viewer identity，同名不同
  session 允许并写 ledger，同 session 拒绝。R17：`cd`/`pushd` 目标目录纳入读
  授权，切换后裸文件名/裸源按当前 base 解析校验；无参数 `cd`/`cd -`/动态变量
  等无法证明目标 fail-closed（`tests/test_guard.py` N14）。
- **maintainer-standalone 入口/文档（F5，MFP-0133）**：已接入项目根
  `mf install claude --agent maintainer` 明确输出 maintainer agent 已追加、
  项目根默认 agent 仍为 manager，并给出 standalone 命令；未接入项目保持
  ROLE-R07 自动落位 `<root>/.meta-flow/maintainer`；两种方案与选择条件见
  `docs/USER-MANUAL-1.3.5-UPDATES.md` §1。

### Changed

- **rejected 返工语义（U8）**：worker `mf task rework` 对 rejected fail-closed；
  manager 显式 `mf task rework <id> --manager-decision --reason <原因>` 恢复
  （校验 review 仍 NEEDS_REWORK、整改项在范围内，写 ledger
  `task.rework.override`，不改写历史 review）；rejected 不进入 rework 队列/
  next_action。
- **生产 MFP 路径/ID**：生产 `new`/`submit` 改为全局 drafts/inbox
  `<project_id>/`；旧 drafts/inbox 只读兼容，不回写历史；依赖旧路径的脚本需
  按 1.3.5 调整。
- **归档 VR 宽松仅限 archive**：活动 `verification/` 仍严格校验；归档数据
  默认不改写，迁移必须显式 `--apply`。
- **guard 最小门卫口径（CHG-0034）**：只守角色/session/lease/scope 与明确
  路径边界；未知或无法证明形态 fail-closed；**不防第三方攻击、不追求 shell
  语义完备性**；`+` 前缀 shell 选项为已接受残余（见下）。详见
  `docs/GUARD-READ-WRITE-1.3.5.md`。
- 1.3.5 为增量，不重新定义 1.3.3 已验收的 ROLE/GUARD/STATE/RELEASE 基线；
  无数据迁移。

### Fixed

- state 投影把 rejected 任务继续放入 `rework_tasks`/`next_action`（quant 0029）。
- doctor phase 集合 `{P1..P5, done}` 与 `state.VALID_PHASES`（P1–P6）不一致，
  P6 active/closed 误报、发布只能 force（0081）。
- 归档 VR ID 复用与 legacy `layer` 永久 FAIL、无迁移路径（0021-C）。
- review/verify 读取设计输入被 guard 误拒、验收命令/expand 被读预算误伤
  （0129/0131/0128）；bug verification viewer 按角色名误判自验（0045）。
- 0015：按 T072 验证结论处理（fixed → 关闭；残余并入 state/任务链修复，
  不重做已实现部分）。
- 生产 `project_id` 按 contract 目录名推导（quant-contract→quant）与注册身份
  不符（BUG-0036，blocker）：namespace/drafts/inbox/find/cleanup 目标错误、
  存量 MFP 被跨项目拒绝；改为按注册身份（install.yaml / workspace registry）
  解析；T087 修复、T088 V1b 非修复者复验（verified）。

### Known issues / Residual risks（发布门由 manager/用户确认）

- **T057 B-push / MFP-quant-lab-0023 延后**：受控 MFP 推送 `mf improve push`
  与 quant B-push 不在 1.3.5；生产 MFP 仍走全局
  `~/.meta-flow/improvements/inbox/<project_id>/` → meta-flow maintainer
  导入/归档。发布门不得把该项记为完成。
- **归档 VR legacy warning**：历史归档 `layer`（如 `integration`）只 warning，
  不 FAIL、不自动改写；如需统一 schema 用 `mf verify migrate-archive` 显式迁移。
- **R16 `+` 前缀 shell 选项残余（1.3.5 wontfix）**：`bash +x ../outside.sh`、
  `bash +x -c '…'` 等 `+` 前缀选项未被识别为选项，`+x` 被当作脚本 token；
  `cd <allowed 目录>` 后伪路径（如 `src/+x`）落在 allowed_paths 内时可能被放行，
  相对已安装 1.3.3 构成新增越权读/写/执行通道。用户 2026-12-10 显式接受为
  1.3.5 残余风险（**接受人：user + manager**；任务卡
  `security.risk_acceptor: manager`），目标 **R4/1.3.6**，由 `BUG-0034` 跟踪；
  V1 复验不将其作为 F4 失败项。发布说明必须持续披露该残余。
- **BUG-0035（open，major，既有观察）**：guard launcher chdir
  （`env -C/--chdir`、`sudo -D/--chdir`）不更新读 base，裸文件名校验缺口
  （R17 同类但未覆盖）；相对已安装 1.3.3 为既有读通道、非 1.3.5 新增；
  1.3.5 未修复（无 fix_task），作为已知观察留待后续 triage/修复；不构成本次
  发布门失败项。
- **UAT/验证口径**：1.3.5 独立验证 V1（R3-P4-T078）首轮 NEEDS_REWORK
  （BUG-0036 blocker）；T087 修复后 T088 V1b 非修复者复验 PASS（含
  quant-lab-r2 真实 UAT：new/submit/find/cleanup）。V1b 作为发布门输入；
  本说明不声称 L3/用户验收已完成，UAT 由发布门确认。
- **CHG-0034 最小门卫边界**：只防 meta-flow 自家子 agent 误操作/角色混淆/
  范围误解，不是防第三方攻击的安全边界；sed/awk 程序文本、解释器 heredoc/
  `python -c`、launcher 选项取值、读命令选项值文件、`git apply` 补丁内容等
  不建模形态直接拒绝（保守策略，非完备性保证）。
- 1.3.2/1.3.3 已接受风险不变（preflight 记录非防篡改、MFP-0011 并行快照、
  宿主 `worktree.bgIsolation` 语义、1.3.1 W4 PASS_WITH_RISK、BUG-0026/
  0019/0020 等继续按 R4 处理）。

### Upgrade notes

- **maintainer 两种安装方案（MFP-0133）**：
  - **A. 已接入项目根追加**：`mf install claude --agent maintainer`。安装
    manager/maintainer/reviewer 三个 agent，项目根默认 agent 仍为 manager；
    CLI 会说明并提示 standalone。适用：根仍由 manager 管理，只需 maintainer
    提示词/脚本可用。
  - **B. standalone（推荐用于 maintainer 会话）**：

    ```bash
    mf install claude --agent maintainer \
      --project-dir <root>/.meta-flow/maintainer \
      --workspace-root <root> \
      --contract-dir <root>/<项目名>-contract \
      --force
    ```

    在 `<root>/.meta-flow/maintainer` 启动会话；`mf role --json` 预期
    `role=maintainer`、`install_scope=maintainer-standalone`
    （identity_status=complete；未回填身份为 pending）。
  - 未接入项目执行 A 自动落位 `<root>/.meta-flow/maintainer`；
    `mf workspace init/attach` 后 `mf upgrade` 回填身份。详见
    `docs/USER-MANUAL-1.3.5-UPDATES.md` §1。
- 升级顺序沿用 1.3.3：`mf dev install --yes`（同版本源码迭代带
  `UV_NO_CACHE=1`）→ `mf bootstrap --force`（如需）→ 根/contract/
  `<workspace>/.meta-flow/maintainer`/子项目 `mf upgrade --dry-run` 后实际
  upgrade → `mf doctor`/`mf skill validate` → 角色/外部授权 → `mf release
  freeze` → `mf release preflight` → annotated tag → `mf release check
  --require-tag`。详见 `docs/UPGRADE-1.3.5.md`（以 1.3.3 为基线）与
  `release/UPGRADE-1.3.5.md`。
- 1.3.3→1.3.5 无数据迁移：旧 MFP drafts/inbox 只读兼容；归档 VR 只读；
  `mf state rebuild` 可选（投影不一致时使用）；活动 VR 新记录仍用当前 schema。
- 行为变化清单见 `docs/USER-MANUAL-1.3.5-UPDATES.md`（MFP 路径/ID、
  cleanup/reconcile、guard 读取链、rejected 返工、归档 VR legacy）。

### Evidence

- S1（R3-P4-T085，本任务）：版本单源一致性检查（`pyproject.toml` /
  `src/meta_flow/__init__.py` / `delivery.yaml` 均为 1.3.5，RELEASE-NOTES 标题
  匹配）；全量 `uv run --frozen pytest -q` 与 `uv run --frozen ruff check`；
  证据见 R3-P4-T085 任务 bundle `evidence/`。
- F5（R3-P4-T077）：`uv run --frozen pytest -q tests/test_cli.py
  tests/test_install.py` 65 passed；全量 pytest/ruff 退出码 0；证据见任务
  bundle `evidence/`。
- F1–F4：各任务 bundle 的 dev-record/handoff/evidence；V1（R3-P4-T078）
  首轮 NEEDS_REWORK 由 T087 修复、T088 V1b 独立复验 PASS（BUG-0036 verified），
  作为发布门输入。
- freeze/preflight/安装升级 smoke/tag/push 证据由 maintainer 在用户授权后按
  发布步骤表执行；本节不构成已发布声明。

## 1.3.3（V1/R3 P4：watch 终态、生产 maintainer 与任务链）

- 版本：1.3.3（V1/R3 P4 维护发布）
- 日期：2026-12-10
- 状态：**P4 发布候选（准备完成，未发布）**。版本单源同步
  `pyproject.toml`、`src/meta_flow/__init__.py`、`delivery.yaml` 与本节；
  正式 freeze、preflight、安装/升级 smoke、annotated tag、push 与安装面发布由
  maintainer 在用户显式授权后执行；契约库 `release/RELEASE-1.3.3.yaml` 与真实
  contract 同步同由 maintainer 完成。
- 范围：REQ-0032（1.3.3 试运行任务终态监视与生产 maintainer 职责/推送治理）+
  用户 2026-12-09 D1-3/D1-4 决定将任务链（pipeline）并入本版本：
  - **A watch 终态**（A1–A3）：`mf task watch` 终态分类/退出码、
    `--until-terminal`、rework 后 heartbeat/lease 一致性、阶段级 watch；
  - **B 生产 maintainer 渲染与职责**（A4/A6）：按 `project_kind` 渲染模板、
    职责/权限矩阵、项目绑定与 doctor 检查；
  - **C 任务链与默认评审**（A8/A9）：pipeline/阶段执行单元、release/
    implement-review/fix-verify/design-review 模板、默认不再机械建 review 任务。
  - 关联修复：BUG-0031（major）、BUG-0032（major）、BUG-0033（critical）。
- **本版本未交付 / defer（不得宣称完成）**：
  - **REQ-0032 A5 未完成**：受控 MFP 推送入口 `mf improve push` 被跳过
    （T057 B-push 取消，post-release）；当前生产项目 MFP 推送仍走“提交到
    `~/.meta-flow/improvements/inbox/<project_id>/` → meta-flow maintainer
    导入/归档”的既有路径，不新增远端分片推送能力。生产 maintainer 模板中关于
    `mf improve push` 的指引在本版本不可用。
  - **MFP-quant-lab-0013 A8/A10/A11 未完成**：移动登记/消费标记/对账
    （B-ledger，T059）defer 到 1.3.4，设计见 DP-R3-P4-1.3.3 §B.4，本版本只
    保留既有行为。
  - 非目标：R4 安全硬化（BUG-0026/0019/0020、MFP-0046/0052/0053/0124）、
    MFP-0116/0117 成本治理、BUG.yaml 文档口径、MFP-0128–0131 triage。

### Added

- **watch 终态监视（A，T052/T053）**：`mf task watch` 输出
  `classification=terminal|timeout|status_changed|stuck|stale-heartbeat|done-without-submit`
  与 `terminal`/`terminal_state`/`stage` 字段；**非终态不再 exit 0**。新增
  `--until-terminal`（等待终态集合）、`--terminal-states`（覆盖默认
  `submitted,blocked,accepted,rejected,cancelled`）与 `--until-stage`
  （等待指定阶段终态）；`--json` 输出稳定字段。rework 后以 `lease.session_id`
  为权威：heartbeat 会话不一致或缺失时分类为 `stale-heartbeat` 继续监视，
  不误报 `done-without-submit`、不写 stuck-report。
- **任务链与阶段执行（C，T050/T051）**：`TASK.yaml` 可选 `pipeline`（链=验收/
  用户可见单位，阶段=session/lease/allowed_paths/证据单位）；阶段状态
  `planned|ready|in_progress|submitted|passed|failed|blocked|skipped`；
  `mf task start/submit/accept/rework/release/withdraw` 阶段感知；阶段级
  ledger 事件（`stage.started/submitted/verdict/rework/reset`、
  `pipeline.created/accepted/rejected`）；`mf task show --stages`、
  `--packet --stage <Sx>`、`mf task list` 的 `chain=` 标注、`mf task summary`
  链汇总与 `mf task graph` pipeline 标注。无 `pipeline` 的旧任务等价 `single`，
  只读兼容。
- **链模板与默认评审策略（C，T056）**：`mf task create --pipeline
  {single,implement-review,fix-verify,design-review,release}`；`release` 模板
  （prepare→review→publish→smoke→final-review）用于每版本发布；
  `implement-review`/`fix-verify`/`design-review` 用于必要独立评审场景。
  **默认不再机械创建 review 任务**：`single` 任务由 worker 自验 + manager
  验收；高风险任务如需独立评审，显式使用 `--pipeline` 或
  `--review-mode independent|user`。
- **生产 maintainer 渲染（B，T054/T055）**：`mf install claude --agent
  maintainer` 与 `mf upgrade` 按 `project_kind` 渲染 `meta-flow` /
  `production` / `pending` 模板；生产模板明确本项目 meta-flow 流程/工具维护、
  `~/.meta-flow/improvements/inbox|drafts/<project_id>/` 管理、MFP 推送边界与
  “不读写本机 meta-flow 源码/全局管理文件”职责；安装位置仍为
  `<root>/.meta-flow/maintainer`，不覆盖项目根 manager。`doctor` 检查
  project_kind/模板名/identity_status/必需段落/digest/CLAUDE 受管块；
  `mf role --json` 输出 `identity_status`。

### Changed

- **watch 退出码语义（1.3.3）**：0=submitted/accepted（终态），2=blocked/
  rejected/cancelled，3=非终态/超时/status_changed/stale-heartbeat，
  4=stuck，5=done-without-submit，6=无心跳/legacy；`rework` 由旧版 exit 2
  改为 3（status_changed）。`--legacy-exit-codes` 仅把 `rework` 映射回 2
  一版，**不恢复**“非终态 exit 0”。
- **默认评审行为**：`mf task create` 默认 `single`、不自动创建独立 review 卡；
  `review.mode` 仍记录策略但仅显式 `--review-mode independent|user` 或
  `--legacy-separate-review`（一版兼容开关）才建独立 review 卡；产物字段
  `review.separate`/`review.legacy_separate_review` 写 ledger 便于审计与回滚。
  旧 review 任务与旧 `release_steps` 保持只读兼容，不迁移。
- **多轮评审校验**：review/verify 阶段或独立 review 任务 `start` 记录
  review 文件基线（mtime+digest），`submit` 要求本轮 `review.md`/
  `review-handoff.md` 已更新，拒绝“沿用上一轮评审”；无基线的旧 review 任务
  跳过校验。design-review 的 manager 评审阶段与设计阶段同会话/同 owner 时
  拒绝 start（禁止自审）。
- **派发契约**：`templates/DISPATCH-CARD.md` 与 manager 提示词补
  `terminal_states`/`watch_until`/`watch_incomplete_action`/`watch_command`/
  `watch_log`/`watch_pid`；派发后不得以短时 `working` 结束回合，
  `done/stopped` 会话状态不代替任务 `submitted` 终态。

### Fixed

- **BUG-0031（major，T065/T066）**：1.3.3 全量回归 2 failed——watch
  `stage-passed` 断言与 DISPATCH-CARD notify-only 文案不一致；已同步测试断言
  与模板字段（`terminal_states`/`watch_until`/`watch_incomplete_action`），
  非修复者独立复验通过（status=verified）。
- **BUG-0032（major，T067/T068）**：生产 maintainer guard 直写其他项目
  contract 未被拒绝（T054 负向矩阵 N4 PARTIAL，XFAIL）；已补 guard
  跨项目直写隔离并让 `mf role --json` 输出 `identity_status`；负向用例转为
  正向断言拒绝，非修复者独立复验通过（status=verified）。
- **BUG-0033（critical，T069/T070）**：1.3.3 全量回归 25 failed——跨任务
  测试/模板未同步 + `mf task rework` 路径 TypeError；已同步测试/模板并修复
  rework 接口，非修复者独立复验通过（status=verified；全量 895 passed /
  0 failed）。
- 注：上述 BUG 为 verification 流，关闭按同子项目非修复者复验流程完成；
  本说明只声称“已修复并独立复验（verified）”，不声称已关闭。

### Residual risks（发布门由 manager/用户确认）

- **REQ-0032 A5 未完成（T057 B-push 跳过，post-release）**：`mf improve push`
  受控推送入口、远端分片路径白名单与 push ledger 未交付；生产 maintainer
  模板中的该指引在 1.3.3 不可用，推送仍由 meta-flow maintainer 经全局 inbox
  导入/归档。发布门不得把 A5 记为完成。
- **MFP-quant-lab-0013 A8/A10/A11 defer 1.3.4（T059 B-ledger 取消）**：
  完整 MFP 移动登记/消费标记/对账未实施；1.3.3 不改变既有 MFP 流转行为。
- **watch 退出码变化影响旧脚本**：`rework` 2→3、非终态不再 0；仅
  `--legacy-exit-codes` 一版兼容 `rework`，无其他回退开关。依赖旧退出码的
  自动化需在升级时调整。
- **默认不自动建 review 的行为变更**：可能影响既有高风险任务习惯；
  `--legacy-separate-review` 仅一版兼容，后续版本移除前需改用显式
  `--pipeline`/`--review-mode`。
- **release 链 dogfood**：1.3.3 发布任务当前按 legacy 单任务（`release_steps`）
  准备；若 manager 在发布准备评审时切换为 `pipeline: release` 链，阶段/评审
  记录见任务 bundle；回退 legacy 的风险由 manager 在发布记录中确认（A6）。
- 1.3.2 已接受风险不变：preflight 记录非防篡改（签名留 R4）、MFP-0011 并行
  快照（P5）、宿主 `worktree.bgIsolation` 语义；1.3.0/1.3.1 风险（BUG-0026/
  0019/0020 等）继续按 R4 处理。

### Upgrade notes

- 详细步骤见 `docs/UPGRADE-1.3.3.md` 与 `release/UPGRADE-1.3.3.md`：
  `mf dev install --yes` → `mf bootstrap --force`（如需）→ 根/contract/
  maintainer/子项目 `mf upgrade --dry-run` 后实际 upgrade → `mf doctor --global`
  与 `mf skill validate` → 角色切换/外部授权 → `mf release freeze` →
  `mf release preflight` → annotated tag → `mf release check --require-tag`。
  顺序不得颠倒：preflight 依赖 freeze 生成的发布清单。
- 1.3.2→1.3.3 无数据迁移；无 `pipeline` 的旧任务保持 `single` 只读兼容。
  生产 maintainer 安装目录在 `mf upgrade` 后按 `project_kind` 重渲染
  （pending 身份在 workspace 回填后重渲染）。
- 使用 watch 的脚本需适配新退出码/`classification`；需要一版兼容时加
  `--legacy-exit-codes`（仅 `rework`）。

### Evidence

- 版本一致性：`pyproject.toml`、`src/meta_flow/__init__.py`、`delivery.yaml`
  与本节均为 1.3.3；交付库 `release/RELEASE-1.3.3.yaml` 同版本。
- 回归：全量 `uv run --frozen pytest -q`、`uv run ruff check`（本发布任务
  证据见 `evidence/release-1.3.3.md`）；BUG-0031/0032/0033 复验证据见对应
  fix/review 任务 bundle。
- freeze/preflight/smoke/tag/push 证据由 maintainer 在用户授权后按发布步骤表
  执行；本发布说明不构成已发布声明。

## 1.3.2（V1/R3 P4：发布/升级链、派发批次与记录模式治理）

- 版本：1.3.2（V1/R3 P4 维护发布）
- 日期：2026-12-07
- 状态：**P4 发布候选（准备完成，未发布）**。版本单源同步
  `pyproject.toml`、`src/meta_flow/__init__.py`、`delivery.yaml` 与本节；
  正式 freeze、preflight、安装/升级 smoke、annotated tag、push 与安装面发布由
  maintainer 在用户显式授权后执行；契约库 `release/RELEASE-1.3.2.yaml` 与真实
  contract 同步同由 maintainer 完成。
- 范围：REQ-0031（1.3.2 方案 M）。收口 1.3.0/1.3.1 暴露的发布/升级链缺陷，
  并修复后台派发与批次边界的过程控制缺口：P0 修复 MFP-0111/0113/0114/0115/0118
  与 1.3.2 新增 MFP-0119/0121/0122/0123/0125/0126/0127；关联 BUG-0045。
- 非目标：R4 安全硬化（MFP-0046/0052/0053/0124、MFP-0126 R2 的签名/密钥锚、
  BUG-0026/0019/0020）；MFP-0116/0117/0120 成本治理；REQ-0014/0022；
  MFP-0119 的 `branch_override` 消费作为独立项，不在本版本。

### Added

- **发布/升级 preflight（MFP-0118，T028/T040）**：`mf release preflight --version <v>`
  固定清单一次检查角色（maintainer）、外部授权（release/git push/git tag）、
  全局模板与工具版本、根/contract/maintainer/子项目安装与 `mf upgrade --dry-run`
  幂等、doctor/skill validate、版本单源与 push guard 探针；失败 fail-closed 且
  只对失败项打印修复命令，修复顺序固定为 dev install → bootstrap → upgrade →
  doctor/skill validate → 角色/授权 → preflight。preflight 记录写入
  `<workspace>/.meta-flow/release-preflight/<v>.yaml`（24h 有效，含 manifest
  digest 与 tool 版本）；`mf release check` 默认要求记录新鲜；`mf release
  freeze` 仅在存在失败记录时拒绝，无记录时不阻塞。
- **preflight 失败记录恢复（MFP-0126 R3，T040）**：
  `mf release preflight --reset --version <v> --reason <原因>` 只删除失败/
  无法解析记录并写 ledger `release.preflight.reset`；不改变发布清单/tag；
  通过状态记录拒绝 reset。
- **production 交付库版本源配置（MFP-0119，T036）**：`delivery.yaml` 可选
  `version_sources`（`pyproject`/`source` 相对路径或 `false`；key 缺失 =
  默认路径），绝对路径与 `..` 拒绝；源码目录按 `--source-dir` → release task
  `project_dir` → workspace 注册表（唯一/cwd；多候选 fail-closed）→ 旧名称
  回退解析；包版本与项目交付版本可分离。
- **后台 worker 共享 checkout（MFP-0122，T037）**：worker 安装/升级/卸载合并
  项目级 `.claude/settings.json` 的 `worktree.bgIsolation=none`（已有值不覆盖、
  非法配置 fail-closed），后台 worker 可在共享 checkout 写 `allowed_paths`；
  派发卡与 `docs/BACKGROUND-WORKER-1.3.2.md` 记录并行写域约束与 MFP-0011 残余。
- **记录/排期/实施三态（MFP-0127，T039）**：BUG 可选 `triage`
  （pending/scheduled/deferred/rejected/implementing）与 `mf bug triage`；
  `mf task create --fixes` 对 pending/deferred/rejected fail-closed；
  `next_action` 为 `triage_bug` 且不诱导建任务；manager `bug-intake` 技能；
  旧 BUG 推导 `(derived)` 不批量写回。
- **派发失败 fail-closed 与批次收口（MFP-0121，T042）**：manager 提示词/技能
  派发失败处置树（保留 blocked 证据、全新 worker 会话、禁止 reject+resume/fork
  或 manager 代执行）；派发卡增加 `dispatch_mode` 与 spawn 前后 `mf role --json`
  锚点校验、误写回退步骤；交接模板增加「下一会话开场」与 `/clear` 收口提醒；
  `mf doctor process` 可检查交接缺项。
- **任务创建 --from 字段完整性（MFP-0123，T035）**：`mf task create --from`
  完整持久化 `allowed_paths`/`deliverables`/`inputs`；fix/implement 任务的空
  路径与不可读 inputs 在 create/validate/start 时给出 error/warning，不再静默
  生成必然 BLOCKED 的卡。

### Changed

- **preflight 残余修复（MFP-0126 R1/R4/R5，T040）**：`workspace_upgrade` 覆盖
  `<root>/.meta-flow/maintainer`（存在 `install.yaml` 时）；非 JSON 输出只对
  失败项打印 fix；补测过期/tool_version 不一致/digest 漂移/tag 未创建 SKIP；
  `release_check`/`release_freeze` API 的 `require_preflight` 默认 False 属内部
  语义，CLI 默认 True，边界写入 docstring 并有对照测试。
- **历史 `templates/agents` 迁移（MFP-0125，T041）**：安装镜像优先读取
  `agents/*.md`；历史 `templates/agents/*.md` 在 bootstrap/upgrade/dev install
  时备份为 `.bak` 后清理，结果在 dry-run 与 upgrade 输出报告；无历史文件时
  行为不变。
- **文档**：新增 `docs/UPGRADE-1.3.2.md`、`docs/USER-MANUAL-1.3.2-UPDATES.md`、
  `docs/BACKGROUND-WORKER-1.3.2.md`、`docs/RECORD-MODE-1.3.2.md`、
  `docs/DISPATCH-FAILURE-1.3.2.md`、`release/UPGRADE-1.3.2.md`；
  `README`/`USER-MANUAL`/`CHANGELOG` 同步 1.3.2 范围。

### Fixed

- **MFP-0111（T026）**：`mf upgrade` 按 install.yaml 声明的 agents（含
  reviewer）升级；回填 workspace.yaml 缺失的 `project_kind`；maintainer 独立
  安装目录使用 `MAINTAINER_CLAUDE` 渲染 CLAUDE.md，不再落入 worker 分支。
- **MFP-0115（T026）**：`mf dev install`/`mf upgrade`/`mf bootstrap` 刷新全局
  `agents/*.md` 与 `templates/CLAUDE.*.md` 到当前工具版本；未定制旧版覆盖前写
  `.bak`，自定义内容不覆盖并写 `.new`/显式报告；包含“旧 mf 先改写 manifest 版本”
  场景下的一次性迁移检测（依据 `template-state.yaml` 缺失的 agents/claude/
  workspace 状态树）。
- **BUG-0045（T026）**：`mf doctor --global`/`mf doctor` 比较全局受管模板与
  工具版本，模板漂移不再静默 OK。
- **MFP-0113（T024）**：经用户授权的外部动作下，maintainer 可推送与发布清单
  匹配的 annotated tag `v<version>`；tag 删除、`--all`/`--mirror`/`--tags` 与
  动态/不可解析 ref 仍拒绝。
- **MFP-0114（T024）**：git push 解析忽略 shell 重定向/管道片段（`2>&1`、
  `| tail`、`> file`、`< /dev/null`），与无重定向判定一致；真实多 refspec 仍
  拒绝。

### Residual risks（DP-R3-P4-1.3.2 已接受；发布门由 manager/用户确认）

- **MFP-0126 R2：preflight 记录不是防篡改安全边界（manager 接受，签名留 R4
  保留/补齐）**：记录只防“旧记录复用/清单变更后复用”（同一 OS 用户信任；
  24h 过期；`manifest_digest`/`tool_version`），不防伪造；HMAC/密钥锚、记录
  纳入发布清单附件等硬化项留 R4 保留/补齐，1.3.2 不声称防伪造。
- **MFP-0122：项目级 `worktree.bgIsolation=none` 影响面（manager 接受）**：
  安装/升级向 worker 项目级 `.claude/settings.json` 写入该键，关闭宿主对后台
  会话的 worktree 隔离要求；不放宽任务租约、`allowed_paths` 与外部动作 guard，
  manager/designer/maintainer 的项目级 settings 不受影响。共享 checkout 下
  并行任务快照互污染（MFP-0011）以写域不重叠 + `mf task graph` 冲突检查缓解
  并在派发卡记录；MFP-0011 按 P5。
- **MFP-0127 A5：LLM 自由文本行为仅靠会话验收证据（manager 接受）**：
  LLM 自由文本歧义判断不在自动化范围（固定 CLI 场景由
  `tests/test_record_mode.py` 与证据场景脚本覆盖），由会话验收证据补足；
  1.3.2 不声称自动化覆盖该行为。
- 宿主 Claude Code `worktree.bgIsolation` 键名/语义需在宿主升级后复核；
  EnterWorktree 方案留 1.3.3+。
- 1.3.1 及更早全局模板无状态记录，一次性迁移无法区分“未定制旧版”与“曾手工
  修改”；升级时受管模板写 `.bak`，自定义内容需从 `.bak` 恢复后重新应用。
- branch guard/外部动作绕过（BUG-0026、BUG-0019/0020）与 REQ-0014/0022 仍按
  R4 / 长远目标处理，1.3.2 不降低也不新增相关承诺。

### Upgrade notes

- 详细步骤见 `docs/UPGRADE-1.3.2.md` 与 `release/UPGRADE-1.3.2.md`：
  `mf dev install --yes` → `mf bootstrap --force`（如需）→ 根/contract/
  maintainer/子项目 `mf upgrade --dry-run` 后实际 upgrade → `mf doctor --global`
  与 `mf skill validate` → 角色切换/外部授权 → `mf release freeze` →
  `mf release preflight` → annotated tag → `mf release check --require-tag`。
  顺序不得颠倒：preflight 依赖 freeze 生成的发布清单。
- 1.3.1→1.3.2 升级会刷新全局 agents/CLAUDE 模板（旧受管模板写 `.bak`）并迁移
  历史 `templates/agents/*.md`；无数据迁移。
- BUG 记录模式：新 BUG 默认 `triage: pending`；旧 BUG 按 status/fix_task 推导
  `(derived)`，不批量写回；`--fixes` 建卡前需 `mf bug triage`。
- production 交付库（非 meta-flow 布局）按 `docs/UPGRADE-1.3.2.md` §6.2 配置
  `delivery.yaml.version_sources`；未配置且无默认路径时按默认检查失败并给出
  配置指引。

### Evidence

- 版本一致性：`pyproject.toml`、`src/meta_flow/__init__.py`、`delivery.yaml`
  与本节均为 1.3.2；交付库 `release/RELEASE-1.3.2.yaml` 同版本。
- 回归：W1 任务 T036–T042 自验与本发布任务证据见任务 bundle；全量
  `uv run --frozen pytest -q`、`uv run --frozen ruff check`。
- freeze/preflight/smoke/tag/push 证据由 maintainer 在用户授权后按发布步骤表
  执行；本发布说明不构成已发布声明。

## 1.3.1（V1/R3 P4：R3 上下文与文档冗余治理）

- 版本：1.3.1（V1/R3）
- 日期：2026-12-02
- 状态：**P4 发布候选（准备完成，未发布）**。版本单源同步
  `pyproject.toml`、`src/meta_flow/__init__.py`、`delivery.yaml` 与本节；
  正式 freeze、安装升级 smoke、tag、push 与安装面发布由 maintainer 在用户授权后
  执行；RELEASE-1.3.1 manifest 与真实 contract 同步同由 maintainer 完成。
- 范围：REQ-0030（R3 上下文与文档冗余治理）；SP-06 W1–W3 工作项与 W4 独立验证。
  1.3.1 不新增安全硬化承诺；branch guard/外部动作绕过等残余风险继续按 R4 处理。

### Added

- **后台任务监视与派发（W1，T007/T010，CHG-0015/0016）**：
  - `mf task heartbeat <task> --state ...`：仅 `in_progress` 且 lease 有效的执行者
    可写，落盘任务 bundle 的 `heartbeat.json`（`task/session_id/state/step/
    last_tool/note/owner/lease_expires_at/at`）；state 取值
    `working`（默认）/`waiting`/`long_tool`/`blocked`/`error`/`done`；
    缺少 session_id 拒绝。
  - `mf task watch <task> --timeout/--stale/--interval`：有界轮询任务状态/lease、
    heartbeat、`claude agents --json` 与 session JSONL；默认 **notify-only**，
    仅在 `--stop-on-stuck` 时停止 heartbeat.session_id 匹配的 background agent；
    写 `watch-report.json`，告警时另写 `stuck-report.md`；退出码 0 done/cancelled、
    2 blocked/waiting、3 working/long_tool、4 stuck、5 done-without-submit、
    6 legacy。
  - 会话边界与后台派发卡：`templates/DISPATCH-CARD.md`
    （task/role/cwd/agent/owner/session_id/spawn_state/log/next_owner/fallback/
    check_command/heartbeat/watch）；manager/worker/reviewer 提示词与技能同步
    “一次会话一个任务、阶段点交接、`submitted` 是唯一完成信号”。
- **P4/P5 轻量派发（W1，T005，MFP-0068/BUG-0013）**：P4/P5 单子项目轻量任务允许
  `spec_package: null` + `spec_lite`（scope/interfaces/acceptance/dependencies），
  start/validate 记录 warning 不硬失败；`mf task create --spec-lite <yaml|json>`
  支持文件或内联；`mf design list/show/accept` 对 P4/P5 DP-lite 兜底；P2/P3
  冻结基线与 P2 SPM 不改写。
- **大文件入口索引（W2，T012）**：任务包 `## Code entry index` 对 >64KB 文件追加
  Top 入口（Python 顶层 class/def、Markdown 1–3 级标题，行号+起始字节偏移，
  最多 5 个文件×12 入口），读取先索引后分段。

### Changed

- **packet 与证据组织（W2，T011，PROC-R05–R07/A5–A7）**：task packet 的 Task 段改为
  任务摘要、Inputs 段只给索引；review-packet 不再复制完整 packet/dev-record/handoff，
  改为 target 摘要、流程文件摘要、diff stat 与关键 hunk、证据 sha256 与按 acceptance
  归组索引；document/design 无 diff 不硬失败；submit/verify 对证据碎片化、
  缺场景汇总、三层重复写 warning 与 ledger（不阻断）。
- **读取策略（W2，T012，PROC-R08/A8）**：`mf context expand --start/--end/--max-bytes`
  分段读取并写 READ-LOG，非法区间、非 UTF-8 边界、超 256KB 单段拒绝；
  `.impl-wt` 路径 fail-closed（即使 allowed_paths 显式包含）；review 任务 start 把
  目标 allowed_paths 继承到 `review.scope`（记录 `scope_inherited_from`），
  guard/context 只认当前会话最新 in_progress 任务；review-packet 超预算不再硬失败，
  输出 `## Truncation notice` 与 `--review-packet`/expand 提示。
- **工具输出压缩（W2，T015，PROC-R09/A8）**：角色提示词增加“工具输出与命令速查”；
  pytest `-q` + 摘要/尾部、git `--stat/--name-only`、grep 限定路径 + `-n`、
  Bash 只回传退出码/关键行/证据路径，全量日志落 evidence；`docs/TOOL-OUTPUT-1.3.1.md`
  固定 W4 baseline/after 统计口径（Bash tool_result 字符降幅目标 ≥30%，证据完整性
  不降低）。
- **文档治理（W3）**：新增 `docs/READ-POLICY-1.3.1.md`、`docs/TOOL-OUTPUT-1.3.1.md`、
  `docs/HEARTBEAT-WATCH-1.3.1.md`、`docs/MAINTENANCE-1.3.1.md`；
  `RELEASE-NOTES.md`/`USER-MANUAL.md`/`README.md`/`CHANGELOG.md` 同步 1.3.1 范围。

### Fixed

- **F3**：交付库 `docs/RELEASE-NOTES-1.3.0-DRAFT.md` 陈旧“31 个工作项（37 项有效
  MFP）”清零：标注为历史草稿，并更正为正式 1.3.0 发布说明的“26 个工作项
  （32 个有效 MFP 记录合并）”。
- **F6**：heartbeat state 文档与实现一致：state 取值、默认 `working`、
  `owner/lease_expires_at` 字段与 CLI 实测一致；`state=error` 由 `mf task watch`
  归类为 `blocked`（退出码 2），已写入 `docs/HEARTBEAT-WATCH-1.3.1.md`。

### Residual risks（发布门由用户确认）

- **W4 独立验证结论 PASS_WITH_RISK；F1、F2 为已记录风险，由发布门确认/接受**
  （具体内容与证据见 W4 验证记录）。本发布说明不把 F1/F2 表述为已修复。
- BUG-0026（F4）与 BUG-0019/0020（branch guard/外部动作绕过硬化）继续按 R4 安全
  阶段处理；F5/F7/F9 与 T014 R1–R4 的 1.3.0 结论不变。
- REQ-0014/0022（DSH Web/非 CLI 确认渠道）保留长远目标。

### Upgrade notes

- 从 1.3.0 升级：`mf dev install --yes` 后对项目根/contract/子项目执行
  `mf upgrade --dry-run` 预检，处理 `.new`/`custom_skipped` 后执行实际 upgrade；
  `mf doctor`/`mf skill validate` 应通过。
- 1.3.1 无安装面变更；新增 `mf task heartbeat/watch` 与 `mf task create --spec-lite`
  无需迁移，按需使用；后台派发卡模板随 `mf upgrade` 分发。

### Evidence

- 版本一致性（A1）：`pyproject.toml`、`src/meta_flow/__init__.py`、`delivery.yaml`
  与本节均为 1.3.1。
- 文档检查（A2/A3）：F3/F6 修正见任务 bundle 与
  `docs/RELEASE-NOTES-1.3.0-DRAFT.md`、`docs/HEARTBEAT-WATCH-1.3.1.md`。
- 任务卡 A4 命令（`mf dev install --yes`、`mf upgrade --dry-run`、`mf doctor`、
  `mf skill validate`）与 A5（RELEASE-1.3.1 manifest、`mf release check
  --require-tag`、tag/push）按发布步骤由 worker 提供可复核证据、由
  manager/maintainer 在用户 2026-12-02 授权后执行终验。

## 1.3.0（V1/R3 首发：角色职责与流程可用性治理）

- 版本：1.3.0（V1/R3）
- 日期：2026-12-02
- 状态：**P3 发布候选（准备完成，未发布）**。版本单源同步
  `pyproject.toml`、`src/meta_flow/__init__.py`、`delivery.yaml` 与本节；
  正式 freeze、安装升级 smoke、tag、push 与安装面发布由 maintainer 在用户授权后
  执行；RELEASE-1.3.0 manifest 与真实 contract 同步同由 maintainer 完成。
- 范围：REQ-0029（R3 角色职责与流程可用性治理）；SP-01 ROLE、SP-02 GUARD、
  SP-03 STATE、SP-04 RELEASE、SP-05 PROCESS 共 26 个工作项（32 个有效 MFP
  记录合并；5 SP 承接）。1.3.0 只做“能用”；安全硬化（branch guard/外部动作绕过等）
  延后 R4，REQ-0014/0022（DSH Web/非 CLI 确认渠道）保留长远目标。

### Added

- SP-01 ROLE：项目身份（project_id/project_kind）贯穿安装、任务与角色锚点；
  task kind→owner 默认映射（design→designer，implement/fix/document/verify→worker）；
  review 独立性（不同 owner/session，同 session/owner 拒绝 start）；外部动作授权；
  designer grant。
- SP-02 GUARD：路径归一化、shell 首词/前缀命令/操作符/变量与嵌套 shell 解析；
  `mf context expand`/READ-LOG 审计；review.scope 只读限制；install 绑定
  fail-closed（缺失 workspace_root 时 `--project-dir` 回退）。
- SP-03 STATE：提交快照内容判定；submit/blocked 流程；review 提交与
  current/rework（review NEEDS_REWORK 自动/一键重开）。
- SP-05 PROCESS：MFP 粒度/合并规则；`mf improve`/`mf skill`/manager prompt 对齐。

### Changed

- SP-04 RELEASE（安装与升级）：
  - `mf dev install` 在源码版本号不变但代码有变更时强制真实生效并自检，
    不一致时非零退出（REL-R01）。
  - workspace 模式 `install.yaml.contract_dir` 与 `workspace.yaml` 一致；
    `mf upgrade` 不覆盖 `CLAUDE.md` 的 `@<contract>/workspace/CLAUDE.md` 导入
    （REL-R02）。
  - `mf install claude --agent maintainer --project-dir <root>` 支持无
    `.meta-flow`/未接入项目的 bootstrap；identity 为 pending 时由
    `mf workspace init/attach` 或 `mf upgrade` 回填（REL-R03）。
  - `mf upgrade`/`mf workspace attach` 回填
    `project_id/project_kind/workspace_root/contract_dir`，不一致拒绝（REL-R04）。
  - 发布门禁要求真实 workspace/contract 同步证据：升级、.new/custom_skipped
    决策、`mf doctor`、`mf skill validate`、他机 dry-run 幂等；仅 /tmp fixture
    证据被拒绝或记录用户风险接受（REL-R05）。
  - `mf doctor`/`mf upgrade --dry-run` 对 install 与全局 manifest 版本不一致
    输出明确 warning/非零判定（REL-R06）。
  - release 任务强制发布步骤表（step/executor/next_owner/evidence/gate）与
    next_owner（REL-R07）。
  - 会话内外部动作授权：AskUserQuestion 确认后记录 action/reason/approved_by/
    session 等并写 ledger，guard 校验后放行；TTY
    `mf maintainer authorize-external` 保留后备；无确认 fail-closed（REL-R08）。
  - 生产 maintainer 对生产项目（contract/工具/源码/发布）最高权限，对
    meta-flow 项目隔离；可 push 自己项目 MFP archive 分片，不得 push 源码/
    其他项目（REL-R09/R10）。
  - READ-LOG 默认本地/忽略，普通读取不 dirty 工作树；
    `mf context expand`/archive/deny/授权仍审计，`git switch/merge` 不被阻塞
    （REL-R11）。

### Fixed

- W1 回归：11 项 1.0.2/1.0.1 已 resolved MFP 全部通过；BUG-0021/0022 closed。
- SP-02：BUG-0023/0024/0025 closed；SP-03：BUG-0027 closed。
- 全量回归与 SP 指定测试通过情况见 Evidence；ruff 与版本一致性检查通过。

### Residual risks（发布门由用户确认）

- BUG-0026（major，F4）：`uv run mf role grant/authorize` 等 launcher/角色管理
  残余，归 R4 安全阶段；1.3.0 发布前由用户显式接受残余风险。
- BUG-0019/0020：branch guard/外部动作绕过硬化延后 R4，继续接受残余风险。
- F5：`release_freeze` 不校验历史 release task（兼容行为，manager 已接受）。
- F7：dev install 在源码版本不可读时跳过自检（低风险，manager 已接受）。
- F8：本机 `uv.lock` 镜像源差异由 W5 maintainer 恢复/确认，不得提交。
- F9：workspace 发布证据仅存在性判定（安全硬化，发布门由用户接受或转 R4）。
- T014 独立验证 PASS_WITH_RISK 的 R1–R4 风险由用户发布门确认（详见 VR-0004）。
- REQ-0014/0022（DSH Web/非 CLI 确认渠道）保留长远目标。

### Upgrade notes

- 从 1.2.x 升级：先 `mf dev install --yes`（同版本源码迭代也强制生效），再对
  项目根/contract/子项目执行 `mf upgrade --dry-run` 预检，处理 .new/
  custom_skipped 后执行实际 upgrade；`mf doctor`/`mf skill validate` 应通过。
- install/upgrade 版本不一致时按提示升级；旧 install.yaml/workspace 绑定由
  upgrade 回填；非 workspace 项目仍使用内联 manager 模板。
- 生产项目安装 maintainer 使用
  `mf install claude --agent maintainer --project-dir <root>`，安装位置
  `<root>/.meta-flow/maintainer`，不会写入项目根 manager CLAUDE/settings。

### 1.3.0 升级指导（1.2.3 → 1.3.0）

完整步骤与命令见 contract `release/UPGRADE-1.3.0.md`。升级时注意三个已知缺口（MFP-0111）：

- 子项目 worker 的 `reviewer.md` 不随 `mf upgrade` 升级：用
  `mf install worker --project-dir <子项目> --delivery <id> --workspace-root <root> --contract-dir <contract> --force` 补齐。
- `workspace.yaml` 缺 `project_kind` 时 `mf upgrade`/`attach`/`sync` 不回填：手工补
  `project_kind: meta-flow`（生产项目写 `production`），再 `mf doctor --path`。
- 不要对 `.meta-flow/maintainer` 执行 `mf upgrade`（会渲染成 worker CLAUDE）：用
  `mf install claude --agent maintainer --project-dir <root>/.meta-flow/maintainer --workspace-root <root> --contract-dir <contract> --force`。
- 完成后三个安装点 `mf upgrade --dry-run` 应为 0 mutation；`mf doctor`/`mf skill validate` 通过。

### Evidence

- L1/L2：5 SP verified（VR-0001/VR-0002/VR-0003/VR-0004；SP-05 由 manager
  文档验收）；W1 回归 11 项通过；发布门禁真实 contract 同步与 smoke 由
  W5/maintainer 在用户授权后补齐。
- 任务卡 verify：`uv run pytest -q tests/test_release.py tests/test_install.py
  tests/test_workspace.py tests/test_external_auth.py tests/test_global_boundary.py
  tests/test_production_isolation.py`；`mf release check --version 1.3.0`
  （A3/A4 的 dev install/freeze/tag/push 由 manager/maintainer 执行）。

## 1.2.3（R2/P4 增量：WIDP 交付件模板与增量分发）

- 版本：1.2.3（V1/R2）
- 日期：2026-11-29
- 状态：**P4 增量发布候选（准备完成，未发布）**。版本单源同步
  `pyproject.toml`、`src/meta_flow/__init__.py`、`delivery.yaml` 与本节；
  正式 freeze、tag、push、安装面发布由 maintainer 在用户授权后执行；
  MFP-quant-lab-0011 导入归档与 release manifest 同由 maintainer 完成。
- 范围：MFP-quant-lab-0011（WIDP 交付件模板/技能/安装同步）、MFP-0068
  （P4/P5 SP 工具注册，显式延期）；1.2.1（MFP-0067）与 1.2.2（BUG-0009）
  为已发布热修复，本版在其之上增量，不重复交付。

### Added

- WIDP 交付件模板落盘：`RP.md`、`DTP.md`、`DESIGN-PACKAGE.md`（WIDP/SPM/
  `spec_acceptance`）、`SPEC-MODULE-MATRIX.md`、`TASK.yaml`（`spec_package`/
  `spec_ids`/`spec_lite`）、`WORK-PACKAGE.md`、`VERIFICATION-RECORD.yaml`、
  `RELEASE.md`（发布步骤表/next_owner）。
- 设计类技能：`design-intake`/`spec-authoring` 增补；新增
  `spec-package-authoring`、`spec-mapping`。
- 全局 skills 发现：`mf skill list/validate` 覆盖
  `~/.meta-flow/templates/skills/`（最低优先级，项目同名覆盖全局）。
- `mf upgrade --dry-run`：输出创建/更新/跳过/冲突计划，不写任何文件。

### Changed

- `mf bootstrap` / `mf upgrade` 对 standards/artifacts/skills 使用增量分发：
  缺失补齐、未修改旧版覆盖前备份更新、自定义不覆盖（`.new` + 报告）、只读报告、
  幂等；安装状态存工作区根 `.meta-flow/template-state.yaml`（本机忽略）。
- DP 模板 front matter 规范化为工具字段 `requirements/mfps/specs/subprojects`，
  与 `mf design create`/`widp.validate_spec_packages` 对齐。
- skills 发现顺序：子项目 `skills/`、`templates/skills/` → contract `skills/` →
  全局（最低优先级）。
- 模板分发版本标记更新为 `2026-11-29.1`（standards 19 份、artifacts 25 份、
  skills 19 个，INDEX 除外）。

### Fixed（已发布热修复汇总）

- 1.2.1 / MFP-0067：`mf phase enter <P>` 可在 `active-empty` 阶段转非空；
  `mf roadmap plan --activate` 新路标 P1 默认可建任务；空阶段残留 PLAN/任务
  fail-closed 告警。
- 1.2.2 / BUG-0009 扩展：manager 自持 `review/verify/document/decision` 卡可
  `task start/submit/reject/withdraw`（实现/设计任务仍 worker/designer-only）；
  自动 review 卡 ownership 与 `reviewer_role` 一致；新增 `kind: decision`。

### Upgrade notes

- 升级后运行 `mf upgrade --project-dir <项目根> --dry-run` 预检，再执行实际升级；
  contract 中用户自定义的 standards/templates/skills 不会被覆盖。
- 首次升级旧工作区时，无安装记录的自定义文件会按“自定义”处理（不覆盖并写
  `.new`）；确认后可合并。需要强制刷新安装镜像时使用 `--force`（仅镜像）。
- 全局 skills 在 `mf bootstrap/upgrade` 后出现于 `~/.meta-flow/templates/skills/`。
- 完整更新摘要见 `docs/USER-MANUAL-1.2.3-UPDATES.md`。

### Deferred（显式记录）

- `mf dtp` 命令与 DTP 深度 CLI 校验：后续 CHG/MFP（MFP-quant-lab-0011 A2/A5）。
- doctor/task validate 全量 RP/DTP 校验：后续 CHG。
- `mf improve new` 存量 ID 冲突：另开 BUG。
- P4/P5 SP 工具注册（`collect_spec_packages` 仅 P2 design）：MFP-0068。
- BUG-0019/0020（branch guard）：不阻塞本批，P4 退出前处置或用户批准延期。
- contract `templates/DESIGN-PACKAGE.md`：本批 source/嵌入/安装层已定稿；项目
  contract 副本由 manager 定稿流程更新（T003 不得写 contract）。

### Evidence

- T003 L1：`pytest` 506 passed / 1 skipped（contract DP 待 manager 定稿）/
  1 xfailed；`ruff check src tests` 通过；`mf skill list` 非空、
  `mf skill validate` 全部 OK（含 4 个设计技能）；`mf upgrade --dry-run` 不写
  文件；分发负向矩阵见 `tests/test_widp_templates_distribution.py`。
- T004 1.2.3 发布准备：版本单源与 release check、临时目录 smoke（bootstrap/
  skills/upgrade 语义/doctor）证据见任务 bundle `evidence/` 与
  `release/RELEASE-CHECKLIST-1.2.3.md`。

## 1.2.2（R2/P4 增量热修复：manager 自持评审任务）

- 版本：1.2.2（V1/R2）
- 日期：2026-11-29
- 状态：**P4 增量热修复（BUG-0009 扩展）**。版本单源同步
  `pyproject.toml`、`src/meta_flow/__init__.py`、`delivery.yaml`、`uv.lock`。
- 范围：BUG-0009 扩展（manager-owned review 任务无法 start/submit/accept/reject）。

### Fixed

- manager 可 `task start/submit` 自己拥有的 `review/verify/document/decision`
  任务（`owner_role=executor_role=manager`）；实现/设计任务仍 worker/designer-only，
  manager 不得执行或自验收实现。
- manager 对 ready 自持卡可 `task reject/withdraw` 取消；review 卡置 `cancelled`
  并解除目标评审门（`review.unlink/review.cancelled` ledger），修复
  “ready 不能 accept/reject”死锁。
- 独立评审（worker/designer executor）manager 只验收，不能 start/submit；
  worker/designer 不得冒充 manager。
- 自动生成 review 卡 ownership 与 `reviewer_role` 一致（design→manager，
  其余→独立 worker）；`mf task validate` 校验 review 卡执行者。
- 新增 `kind: decision`（默认 manager，契约层任务）；`mf task prompt` 输出
  manager 自持任务/取消卡指引；state rebuild 与 ledger 对账通过。
- 回归：pytest 498 passed / 1 xfailed；ruff check 通过；契约副本
  R2-P4-T002 start→submit→accept → R2-P4-T001 accept 全链路通过。

### Changed

- 角色提示词（agents/manager.md、agents/worker.md、项目根 manager 模板）同步
  manager 自持任务边界与取消路径；README/USER-MANUAL/DESIGN 更新。

## 1.2.1（R2/P4 增量热修复）

- 版本：1.2.1（V1/R2）
- 日期：2026-11-29
- 状态：**P4 增量热修复（解锁增量批次）**。版本单源同步
  `pyproject.toml`、`src/meta_flow/__init__.py`、`delivery.yaml`、`uv.lock`。
- 范围：MFP-0067（空阶段无法转非空 / 新路标 P1 落入空阶段死锁）。

### Fixed

- `mf phase enter <P>`（不带 `--empty`）在当前 `active-empty` 阶段执行转换：
  追加 `phase.enter<empty=false>` 与 `phase_history`，`--reason` 入 ledger；
  转换后 PLAN/任务合法，空阶段仍拒绝建任务。
- `mf roadmap plan <R> --activate` 默认 P1 active 非空，不再继承上一路标的
  `phase_empty`；`phase_history`/`last_phase_gate` 按新路标重置（审计在 ledger）。
- `mf phase show`/`mf doctor` 对空阶段残留 PLAN/任务给出 fail-closed 告警；
  `mf phase exit --empty` 对 PLAN 追加 warning；不自动删除、不判脏数据。
- 负向保持：`exited/passed/skipped` 不可重入，`--force` 不绕过；非空阶段不能
  改为空阶段；P6 不可为空。

## 1.2.0（V1/R2 首发，P3 发布候选）

- 版本：1.2.0（V1/R2）
- 日期：2026-11-29
- 路标：R2（P3）；契约：meta-flow-contract R2/P3
- 状态：**P3 发布候选（准备完成）**。版本单源已统一为 1.2.0
  （`pyproject.toml`、`src/meta_flow/__init__.py`、`delivery.yaml`、本节），
  `uv.lock` editable 项目版本与 `README.md`/`USER-MANUAL.md` 已同步。
  P3 退出记录用户发布授权后，由 maintainer 执行正式
  `mf release freeze --version 1.2.0 --task R2-P3-T008`、安装/升级 smoke、
  commit/tag/push；P3 active 期间不正式 freeze。
- 范围：REQ-0028《统一 R 版本发布列车生命周期 P1–P6（取消 flow_profile）》；
  CHG-0012（发布列车/flow_profile 退场）、CHG-0013（WIDP/发布调整）；
  MFP-0065（工具改造）。
- P3 任务：R2-P3-T001–T010（SP-01..06 + SP-04 独立验证 + release）。

### Added

- **P1–P6 固定阶段**（T001）：`mf phase show/enter/exit/review` 支持 P1–P6；
  P6 关闭门可进入/退出；P1–P5 可显式 `--empty` 空阶段（不建任务/PLAN/REPORT）；
  P6 不可为空；阶段单向推进、不可跳阶。
- **发布校验与记录**（T002）：`mf release freeze` 按 `x.y.z = V.R.patch` 校验，
  R2/1.2.0 不要求 `--force`；`mf release list/show/check`；
  manifest schema 2（`kind` / `branch` / `commit` / `worktree_dirty` /
  `maintenance_branch` / `release_task` / `approved_by`）；正式发布必须
  `--task <release-task>` 且任务 `release_version` 匹配、状态 accepted/submitted。
- **P6 关闭门**（T003）：`mf roadmap close` / P6 退出检查任务、REQ、BUG、
  发布证据、可选合并证据、归档与 main 交接；关闭后不自动激活下一 R。
- **branch-aware**（T004/T009）：`mf status`、`mf task prompt/packet` 显示
  roadmap/version/branch；`mf task start/rework` 观察并记录
  `branch`/`base_commit`/`branch_history[]`；`mf release freeze` 记录 branch/commit；
  维护分支 `r{roadmap}-maint` 需用户 `mf roadmap branch --use ... --approved-by`；
  guard 对可证明解析的 `git push` 只允许当前分支（fail-closed 可证明范围）。
- **WIDP 工具**（T006/T010）：DP front matter `spec_packages`/SPM 解析与校验；
  TASK `spec_package` 必须引用 accepted SP；SP→IT 派发、SP 唯一子项目、
  SPM 无孤儿、P2 空→P3 空、P2 退出 SP accepted 校验（R3+ 工具强制，R2 人工
  accepted 过渡）；模板/契约模板嵌入 `spec_package`/`spec_packages`/
  `spec_acceptance` 字段。
- **规范/模板同步**（T007）：VERSION/PHASE/ROADMAP/REQUIREMENTS/TASK-CARD
  与角色/技能/工作包文档同步到 P1–P6 + WIDP；交付库模板与 skills 同步。
- **交付文档同步**（T008）：根 `RELEASE-NOTES.md`/`USER-MANUAL.md`、`README.md`
  与 `uv.lock` 更新到 1.2.0；用户手册补充 P1–P6、发布分层、WIDP、branch-aware
  与 1.1.0→1.2.0 迁移说明。

### Changed

- R2+ 不再使用 `flow_profile`/`phase_plan` 阶段门禁；`mf roadmap classify`
  对 R2+ 活动路标非 0 退出并提示使用固定 P1–P6；`roadmap_kind` 仅用于报告。
- 发布与关闭分离：P3 发布 `x.y.0`，P4/P5 发布 `x.y.z`，P6 只关闭不发布。
- P4/P5 每次 `x.y.z` 一个 release task + 单独用户发布授权；P5 只接受 BUG，
  新需求/feature MFP 转下一 R。
- 发布分层：`x.y.0` 首发/安装面/工具链由 maintainer 发布；P4/P5 常规
  `x.y.z` 可由 manager 直发（用户授权、`mf release check` 通过、不改功能源码）。

### Fixed

- `mf release freeze` 的版本校验由旧规则 `R{n}=MAJOR n` 修正为
  `x.y.z = V.R.patch`，修复 R2/1.2.0 被错误拒绝的问题（MFP-0065）。
- 发布清单/状态改为多版本 manifest 集合 + 最新 `state.release`；
  关闭门按本 R manifest 集合判定，不再要求 `state.release.version == version_target`。
- R0/R1 历史 `flow_profile`、VERSION/ROADMAP/release 记录保持只读兼容，
  回归通过（T007/T009）。

### 兼容与迁移

- R2+ 使用新模型；R0/R1 历史文件不迁移、不改写。
- 既有项目升级到 1.2.0 后，`mf upgrade` 按 contract 当前 roadmap/version
  同步 `delivery.yaml`；`mf doctor` / `mf workspace sync --check` 复核。
- 回滚：恢复旧工具即可；R2+ 数据不依赖一次性迁移。

### 已知问题

- **BUG-0019（major，open，external）**：branch guard 未覆盖
  `git rebase --exec/-x` 与 `git bisect run` 内嵌 push，可推非当前分支。
- **BUG-0020（major，open，external）**：branch guard 残余——global/system/include
  push 配置、`core.*` hook/ssh、改名 git/source 未覆盖。
- 上述为 T004/T009 记录的**可证明范围之外**的残余风险，风险接受人 manager/user；
  guard 的 fail-closed 仅覆盖可安全解析的命令入口（GUI/IDE、guard 外 shell、
  用户终端、PATH 劫持等不可防范围已在安全卡明示）。
- 历史文档问题以 `mf doctor docs` 输出为准（docs debt 在 P6 前处理）。

### 发布授权与下一步

- 用户已授权发布 1.2.0（2026-11-29）；授权范围含 maintainer 后续
  commit/tag/push。**用户授权不等于本次任务内执行外部动作**。
- 下一步：manager 评审/验收 T008 → P3 退出记录 `x.y.0` 发布授权 →
  maintainer 正式 freeze（`--task R2-P3-T008`）/安装升级 smoke/commit/tag/push →
  manager 终审（`mf release check --require-tag`）。

## 1.1.0（R1/V1 发布候选）

- 版本：1.1.0（V1/R1）
- 日期：2026-11-28
- 路标：R1（P5）；契约版本：meta-flow-contract R1/P5
- 状态：发布候选（P5 文档定稿、版本元数据已统一为 1.1.0：`pyproject.toml`、源码
  `__version__`、`delivery.yaml` 与本节一致）。`mf release freeze`、发布清单、
  `git tag v1.1.0` 与 `git push` 待 manager/用户授权后执行。
- 范围（R1，REQ-0024–0027）：上下文/guard 与归档/maintainer 权限（REQ-0024）、
  需求/活规格/版本流程（REQ-0025）、任务编排与自动评审（REQ-0026）、
  文档/证据/过程记录（REQ-0027）；含 CHG-0009/CHG-0010 变更。
  DSH/试点验证移出 R1，不随本版本交付。
- 同版本首发 R0/P4 未发布成果（T038，REQ-0018/0019/0020）：信息流闭环、工作包、
  设计包、技能与文档模型（原“未发布（R0/P4 WP-F2F3 / T038）”段落并入本版本）。
- 安全修复（T010/BUG-0001，N14）：MFP `source_import`/`source_update` 的内容 id/ref
  路径穿越已修复——拒绝 `../`、绝对路径、路径分隔符、空/保留名与 symlink 目录/目标，
  inbox/open/closed/records 写入限定在 `improvements/` 内；完整链路
  submit→inbox→import deny 有负例回归。T008 Round 2 独立复验 80/80 N14 断言、
  无 escaped 文件；T011 独立评审 PASS。
- 流程与版本工具（T006）：
  - 需求/活规格/版本流程（REQ-0024/0025）：`mf req trace` 无孤儿；`mf roadmap sizing`
    （VU/effort/confidence 建议，不自动分类）；`mf roadmap classify`（用户 TTY 显式决定
    flow_profile，写 VERSION/SIZING/ledger）；`mf phase show` 显示 required/merged_into/skipped；
    TASK 增补 `estimate/slice/verify`（legacy 缺项 warning）。
  - 自动编排（REQ-0026）：`mf task review dispatch`（Claude Code first；新 session/不同 owner；
    spawn-requested/fallback-manual，ledger `review.spawn`/`orchestration.fallback`，不伪装执行）；
    设计评审=manager、实现/verify 评审=独立 worker；同 session/owner/实现者拒绝；
    `rework_count` 第 3 次 NEEDS_REWORK 停止自动并升级 manager/user；3 次尝试未果必须研究
    官方/GitHub/论坛并留证（缺证 submit 拒绝）；`mf task withdraw`（下游未处理自撤回，
    review draft/ready 取消/挂起，已处理拒绝）。
  - 上下文/guard（REQ-0024/MFP-0021/0023/0047）：`mf context expand --start/--end/--max-bytes`
    分段读取 + READ-LOG；`2>&1`/`2>/dev/null` 不再误判写入；只读 `mf context expand/show`、
    `mf archive show` 白名单；`fail-closed` 仍覆盖前缀/操作符/嵌套 shell/替换。
  - 归档与 maintainer（REQ-0024/MFP-0051/DP-ARCH/ROLE）：archive 默认 deny；
    `mf archive authorize/revoke/show/export`（用户 TTY grant：role/roadmap/scope/purpose/TTL/
    bytes/files/one-shot；export 到 inputs/ 带 digest/SOURCES）；maintainer root（meta-flow 内
    读写执行，非阻断审计；防自升级）；外部动作（git push/merge/tag、发布/部署、网络、真实安装）
    仍需用户 TTY `mf maintainer authorize-external` 短时授权。
  - 文档/证据/过程（REQ-0027/MFP-0046）：安全卡 v2（schema/compat/evidence，活跃 fail-closed、
    历史 warning、design 豁免）；`mf doctor docs|process`（front matter/入口行数/重复 ID/
    篇幅/孤儿/rounds/open findings）；VR E1 `items[]`（command/environment/result_digest/
    reuse_of/retention）与 `mf verify index`（evidence debt）；`mf bug show --packet`。
- 框架信息流与工作包（R0/P4 T038，随 1.1.0 首发）：
  - 信息流闭环（REQ-0018）：
    - REQ 评估：`mf req update --status accepted|deferred|rejected`；design/direct 由
      后续设计包/工作包选择；状态机补充 `in_design/specified/in_implementation/closed`
      （legacy 兼容）。
    - MFP：本地 ID `MFP-<project>-<seq>`；`mf improve triage`；maintainer 唯一归档
      `mf dev improve archive`（`improvements/archive/` + `index.json`）；`mf improve sync`
      写生产项目 `.meta-flow/improvements/state.json`（resolved/rejected/
      accepted-not-resolved/deferred）；非 maintainer 归档/同步拒绝（rc=3）；ID/ref 白名单
      拒绝路径穿越（1.1.0 起含 T010/BUG-0001 内容 id/ref 校验）；accepted 必须给
      next_step design|direct。
    - BUG 两层（T039 返工收紧）：external 新 schema 仅 `pending_user_close` 可关，
      必须用户确认（`--confirmed-by` + `--note`，角色/系统身份拒绝）；`fixed/verifying`
      直关仅限 T038 前无 flow 历史 BUG；verification `open→in_fix→fixed→verified→closed`，
      fix_owner 必填，非修复者 viewer 关闭（`closure_type=viewer`），同一宿主会话
      （fix_session/viewer_session）不能自验自关；`mf bug escalate` 升级 external；
      closed 默认不可见，worker 用户授权查询写 READ-LOG；closed verification 同子项目
      当前 R 只读可见；`mf bug audit` 检测状态篡改/新 schema legacy_close。
  - 工作包（REQ-0019/CHG-0005）：`mf work create/task/start/decision/verify/accept`；
    工作包 schema/上下文/决策点/子项目最终验证/manager 验收；默认不按任务生成 review。
    - 决策：D0/D1 仅 manager 记录用户确认（`--confirmed-by`+`--note`），D2 仅 manager，
      worker/designer 不得代记；工作包/设计包按子项目 + 当前 R 隔离。
    - 工作包引用 design_package 时必须存在、已验收且同 R。
  - 设计包：`mf design create/accept`（P2 `design/`）。
  - 文档模型与技能（REQ-0020）：`mf skill list/show/validate` + `templates/skills/`
    （17 个技能模板）；`mf docs check/summary`；SPEC P2 兼容读取（legacy `specs/`
    仍工作）；worker 仅当前 R（guard/context/CLI 版本隔离）。
  - 兼容：不改变既有任务卡/评审/自动 review 行为；新增命令与字段均为增量；
    local MFP ID 从 `MFP-0001` 调整为 `MFP-<project>-0001`（REQ-0018）。
- 兼容与迁移：
  - 旧任务/旧 VR/根 specs 缺新字段只 warning；新/活跃任务 fail-closed；不追溯 R0。
  - 版本：R0 1.0.x → R1 1.1.x；R0 任务/阶段/VR/BUG/release 留在 `archive/R0/`，
    worker 只读当前 R；R0 关闭后的归档与交接按既有流程执行。
  - R1 起始：ROADMAP 声明 `version_major`/`version_range`（1.1.x）；用户终端
    `mf roadmap classify R1 --flow ... --decided-by user --reason ...` 固化 flow_profile；
    `mf phase show` 确认阶段 required/merged/skipped；旧任务缺 `estimate/slice/verify`
    只 warning。
- 已知问题：
  - A3 真实部署/真实 hook 复验 BLOCKED → G5：未提供用户/maintainer 部署授权，全局 `mf`
    仍为 1.0.3；SessionStart/PreToolUse、archive/maintainer 门、外部动作授权留发布门
    G5 复验。
  - MFP-0052：launcher 包装残余仍可绕过外部动作授权（静态 guard 非 OS 边界；已接受，
    后续硬化）。
  - MFP-0053：MFP 残余观察——Unicode 数字 id 仍限 `improvements/open/`；symlink 拒绝前
    可能有 improvements 内部分写入；`submit_improvement` 未校验 workspace `project_id`。
  - docs debt：`mf doctor docs` 仍有 27 条 legacy 文档问题（F3/F5）；docs 迁移/R2 收尾。
  - R0 1.0.3 维护批次遗留 B14（由 R0 维护记录跟踪，不随 R1 关闭）。
- 验证：T008 Round 2 独立验证 PASS_WITH_RISK（366 passed/1 xfailed、定向安全 147、
  R1 flow 25、T033/T038/T039/T040 回归 209 passed/1 xfailed；ruff/doctor/doctor process/
  skill 通过）；T011 独立评审 PASS；T009 manager 验证评审 PASS_WITH_RISK。
- 升级/回滚：
  - 升级：`UV_NO_CACHE=1 uv tool install --force .`（或 `mf dev install --yes`）后确认
    `mf --version` 输出 1.1.0；项目根/contract/子项目执行 `mf upgrade ... --force`，
    再 `mf doctor --path <根>` 与 `mf workspace sync --check`。
  - 回滚：`uv tool install --force` 回到 1.0.x 源码；项目侧恢复 `.meta-flow/install.yaml`
    与全局模板快照，contract 按 git 历史回退。

## 1.0.3（R0/V1 P4 维护发布）

- 版本：1.0.3（R0/V1）
- 日期：2026-11-27
- 路标：R0（P4）
- 状态：维护批次完成（版本元数据统一为 1.0.3；全局 `mf` 与项目安装已升级；
  部署证据/备份 sha256/回滚见 `docs/MAINTENANCE-1.0.3.md`；`git tag` 与 `git push`
  待用户授权后执行）。
- 范围：WP-F1 designer 角色/工作区/设计包与责任映射（SPEC-FRAMEWORK R1/R4；
  T033 A1 角色锚定先落地）；维护批次含评审返工直达 worker（MFP-0037）与
  锚点诊断序列化修复（A4）。
- designer 角色：
  - 新增 `agents/designer.md`、`CLAUDE.designer.md` 全局模板与
    `mf install designer --project-dir <contract>`（`role: designer`）。
  - 角色短名 manager/designer/worker/maintainer；别名 `mgr/dsg/wkr/mnt` 与
    `meta-*` 命名空间。
  - 工作区权限：可写 contract `architecture/`、`specs/`、P2 设计包/规格与
    `templates/DESIGN-PACKAGE.md`；子项目源码只读；禁止写需求/验收/发布。
  - 设计包模板 `templates/DESIGN-PACKAGE.md`：信息流、子项目/职责/接口、模块/功能/
    接口、REQ/MFP→SPEC→子项目/模块映射、跨子项目验证计划、预研计划、manager 设计验收。
- 责任主体与执行者（MFP-0035）：
  - 任务卡新增 `owner_role`/`executor_role`；`kind: design` 默认 designer，
    implement/fix/document/verify 默认 worker，review 由独立评审者执行。
  - 非默认主责需 manager `--owner-confirmed-by` 显式确认并写
    `task.owner.confirm` ledger；worker 不得冒充 designer，designer 只能执行 design。
  - `mf task prompt/packet` 显示 owner_role/executor_role/delivery。
- 角色锚定（T033 A1）：
  - SessionStart hook `mf hook session-start` 按宿主会话写
    `.meta-flow/session-roles/<session_id>.yaml`（按会话隔离，`/clear` 只重写本会话）；
    用户终端 `mf role --as` 写 `session-roles/user-tty.yaml`，按更新时间优先。
  - SessionStart 锚点必须绑定 `session_id`（payload 或 `CLAUDE_CODE_SESSION_ID`），
    缺失时拒绝写入；无 `session_id` 读取时不回退共享会话锚点（fail-closed）。
  - guard/CLI 使用当前会话锚点，cwd 漂移不改变 effective role；`MF_ROLE=designer/manager`
    不能由 worker/manager 会话通过环境变量提权。
  - guard 对任意形式 `mf hook session-start`（含 cd/嵌套 shell/引号）与
    `roles.session_start/write_anchor` 解释器调用 fail-closed；锚点文件工具层直接写拒绝。
  - `mf role` 显示来源（anchor/directory）、会话标识与复位建议；`mf role --as <role>
    --reason` 仅用户终端可用（非 TTY 拒绝，rc=3），写 `role.switch` ledger；
    `mf role --json` 锚点路径统一序列化为字符串（A4）。
- 评审返工直达（MFP-0037）：
  - 评审 `NEEDS_REWORK` 后实现任务自动进入 `rejected`/rework，`next_owner=实现 worker`，
    所有风险级别同样直接回流，无需 manager 裁决/退回。
  - review/review-handoff 必须包含 `rework_summary`（原因/风险/问题影响/期望结果），
    缺失时不得提交；必须整改项支持小节/表格两种写法。
  - 范围外事项用 `needs: acceptance|bug|mfp|chg` 标注，不阻塞范围内返工；
    review→rework 链路、verdict、整改项与 next_owner 写入 ledger。
  - maintainer 可删除遗留角色锚点（清理降权），仍禁止创建/改写锚点内容。
- 评审提交即回流（MFP-0038）：`rework_scope` 支持粗体/下划线/反引号；必须整改项支持
  `### R4（in-scope）` 全角/无空格小节与表格；review 提交 `NEEDS_REWORK` 即触发目标
  `rejected/rework`、`next_owner=实现 worker`，无需 manager accept；`rework_summary`
  缺失拒绝提交；`MF_LEGACY_REWORK=1` 保留回滚通道。
- 维护者复位与误伤修复（MFP-0039/REQ-0023）：新增 `mf role --reset`（仅 maintainer，
  只清理 user-tty/当前会话/遗留锚点，写 `role.reset` ledger）；guard 只检查实际执行段，
  提交消息含 anchor、`uv run meta_flow`、只读 grep 不再误拦；worker/manager 锚点
  写入仍拒绝。
- 安全卡与负向矩阵（MFP-0041 A1/A3）：新增 `SECURITY-CARD.md`、`NEGATIVE-MATRIX.md`
  standards 模板与 `mf verify security-card` 校验（信任边界/攻击者能力/可证明
  fail_closed/不可防残余/风险接受人）；负向矩阵覆盖入口×变形×shell×环境；验收规范
  补充一任务一 commit（A4）与连续两轮同类绕过暂停（A6）。
- 安全负向矩阵（R4/R5）：会话入口覆盖模块方式、subprocess 列表/拼接字符串、
  拆分锚点函数名，只读检索（grep/cat）保持豁免。
- 全局 manifest 同步：`mf dev install` 成功后更新 `~/.meta-flow/manifest.yaml` 的
  `tool_version`/`source_dir`/`updated_at`，`mf dev status` 不再显示旧版本。
- 升级安装保留工作区导入：已存在 `.meta-flow/workspace.yaml` 时，`mf install claude
  --force` 继续写 `@<项目>-contract/workspace/CLAUDE.md` 导入，不覆盖为内联模板。
- 验证：全量 pytest 268 通过、ruff 通过、`mf doctor` OK；安全负向矩阵 N1–N6 覆盖见
  tests/test_designer_role.py。部署证据与回滚见 `docs/MAINTENANCE-1.0.3.md`。
- 升级/回滚：`UV_NO_CACHE=1 mf dev install --yes` 后确认 `mf --version` 输出 1.0.3；
  项目根与子项目 `mf install ... --force` 同步模板；回滚恢复 delivery.yaml/
  RELEASE-NOTES 与全局 mf 1.0.2。

## 1.0.2（R0/V1 P4 PATCH 发布）

- 版本：1.0.2（R0/V1）
- 日期：2026-11-26
- 路标：R0（P4）
- 契约版本：meta-flow-contract R0/P4
- 状态：待发布（版本元数据已统一；release freeze、发布清单 `release/RELEASE-1.0.2.yaml`、
  `git tag v1.0.2` 与 `git push` 待 manager/用户授权后执行）
- 范围：T027 批处理（MFP-0016..0020、MFP-0024..0027、MFP-0030）、BUG-0017 与 T029 版本 bump。
- 版本元数据（T029）：`pyproject.toml`、源码 `__version__`、`delivery.yaml` 与
  `RELEASE-NOTES.md` 统一为 1.0.2。
- 五阶段与模板（MFP-0016/0017/0019）：`PHASE.md` 每阶段补齐输入/输出/任务拆解规则/验证规则/退出条件；新增
  规格-模块矩阵与决策日志模板；TASK-CARD DoR 增加“可独立验证增量”、acceptance 验证绑定与
  BUG/MFP 自动化用例要求；P4 聚类验收 + 单条 REQ 状态双轨，P5 发布固定工作清单；
  文档必要性矩阵、页数上限与热/暖/冷角色读写矩阵落地。
- 状态对账（MFP-0018）：`mf doctor` 增加 TASK.yaml+ledger 与 state 的一致性检查；新增
  `mf state show` / `mf state rebuild`（幂等、保留活动任务/lease、ledger 记录重建）。
- 追踪闭环（MFP-0020）：`mf req trace` 输出 SPEC/TASK/证据/VR/BUG/MFP/CHG/RELEASE 链路；
  `mf req trace --check` 检测孤儿并返回非零；任务卡支持 module/spec_ids/verification/evidence，
  `mf task show` 生成人读摘要；task/bug/improve list 默认活跃，`--all`/`--history` 查历史。
- 关联 BUG 读取（MFP-0024）：任务包嵌入 fixes/inputs.bugs 摘要；`mf bug show` 对活动任务关联
  BUG 开放 worker 只读并写 READ-LOG，非关联 BUG 仍拒绝。
- 读取/写入通道（MFP-0025/0027）：packet 声明的 `.meta-flow/handoffs|dev-records/<task>.md`
  可写（仅当前任务）；must_read 契约基线可 `mf context expand` 只读补读；review_scope 内
  任意大小文件可 Read/expand。
- guard 只读 expand（BUG-0017）：`mf context expand ... --reason ...` 纯只读命令不再被
  guard 误判为 Bash 写入；路径授权与 READ-LOG 由 `context.expand` 负责，非 review_scope/
  越界路径仍拒绝并记录审计。
- BLOCKED 流转（MFP-0026）：handoff 结论 BLOCKED 或 `mf task submit --blocked` 时任务转
  `blocked`、next_owner=manager，不推进独立评审；manager 裁决后 worker 重新开始。
- 提交快照（MFP-0030）：越界检查排除 gitignored 路径与 task start 前已存在的未跟踪文件；
  `*.egg-info` 等构建产物不阻塞提交；worker 可清理自身构建产物。
- 回归：全量 pytest 207 通过、ruff 通过、`mf doctor` 与 `workspace sync --check` 通过；
  guard 负向用例（shell 变量/嵌套 shell/进程替换/越界写/跨项目）保持拒绝。
- 升级/回滚：`UV_NO_CACHE=1 mf dev install --yes` 后确认 `mf --version` 输出 1.0.2；
  回滚到 1.0.1 时恢复 delivery.yaml/RELEASE-NOTES 与全局 mf。

## 1.0.1（R0/V1 P4 修复发布）

- 版本：1.0.1（R0/V1）
- 日期：2026-11-26
- 路标：R0（P4）
- 契约版本：meta-flow-contract R0/P4
- 状态：已发布（用户批准 P4 修复发布；发布清单 `release/RELEASE-1.0.1.yaml`）
- 变更：
  - T017/T019/T021：P4 工具闭环、NEEDS_REWORK 自动重开、`mf task rework`、BUG-0015 部署覆盖修复；
  - T023/BUG-0016：release freeze 阶段策略修正（P1/P2 禁发、P3 结束后可发、P4/P5 修复随时可发；`--force` 不绕过阶段门）；
  - T014：L1/L3 验证通过；VR-0001..0003；L2 SPEC/规范复核仍待 M02/M03；
  - 版本元数据修正（MFP-0028/T025）：`pyproject.toml`、源码 `__version__`、
    `mf --version`、`delivery.yaml` 与发布清单统一为 1.0.1；新增
    `mf release check` 与 `release freeze` 版本一致性校验（pyproject/源码/
    RELEASE-NOTES/清单/tag，不一致失败，不得静默 0.1.1）。修复前
    `mf --version` 实际仍输出 0.1.1（源码版本常量未同步）。
  - 发布清单新增 `stage`。
- 已知问题/未完成：
  - T015 ptm-team 手动部署与 ptm-tde 验证；
  - M02/M03：14/16 规范待复核、SPEC-001..005 未编写、`mf req trace specs=0`；L2 VR PASS_WITH_RISK；
  - R5：upgrade 补建缺失 phase plan；
  - MFP-0021..0027 工具缺口（maintainer）；
  - MFP-0029：uv 在同版本号源码迭代时复用缓存，`mf dev install` 可能静默装旧代码；
    CLI 已默认 `UV_NO_CACHE=1` 缓解，完整 `--reinstall` 与安装后自检待实施；
  - v1.0.1 tag 指向的提交仍含旧版本元数据（pyproject/源码 0.1.1）；
    T026 评审通过后由 manager 重打 tag 或按下一 patch 记录（MFP-0028）。
  - 1.0.1 为 P4 修复发布，不替代 P4 退出/P5 门禁。
- 升级/回滚：全局 mf 使用 1.0.1 代码：`UV_NO_CACHE=1 mf dev install --yes`
  后确认 `mf --version` 输出 1.0.1，再执行项目/子项目 `mf upgrade`；回滚
  1.0.0 时恢复 delivery.yaml/RELEASE-NOTES 与全局 mf。

## 1.0.0（R0/V1 冻结候选，历史）

- 版本：1.0.0（R0/V1）
- 日期：2026-11-25（R0 试运行基线）
- 路标：R0（P4 收口）
- 契约版本：meta-flow-contract R0/P4
- 状态：历史冻结候选；1.0.1 为当前修复发布；原发布阶段策略已在 1.0.1 修正

## 范围

meta-flow V1/R0 1.0.x 试运行版本，覆盖安装/工作区/契约接入、任务与评审闭环、
上下文与角色守卫、需求追踪与版本冻结、交付文档与自托管布局。

## 变更

- 工作区：新增 `mf workspace attach`，可接入已有 contract，只导入路标/阶段/版本/
  workspace 注册等状态元数据，不覆盖 contract、不导入源码（BUG-0006）。
- 安装一致性：`mf workspace link/init/attach` 后刷新 install.yaml 的 CLAUDE.md
  digest（BUG-0007）；`mf dev status` 在 source_dir 缺失/无效时显式报错并引导
  `mf dev clone`/`--source`（BUG-0005）；模板统一使用 `mf doctor --path/--global`
  （BUG-0008）。
- 版本策略：`mf release freeze` 读取 ROADMAP 的 `version_major`/`version_range`
  声明映射（支持 R0/V1 1.0.x）；未声明的 MAJOR 不一致默认拒绝，`--force` 必须记录
  `--reason`、`--approved-by` 与版本（BUG-0011/MFP-0006）。
- 发布阶段策略（1.0.1 修复，BUG-0016；见上）：1.0.0 原流程要求 P5 退出；1.0.1 已按用户策略修正。
- 需求追踪：`mf req trace` 默认只追踪当前路标，排除 archive；BUG 按 id 去重；
  SPEC 只匹配 `SPEC-*.md`；新增 `--archive` 供审计（BUG-0012）。
- 任务与评审：任务包按 effort 提供预算档位、代码入口清单与 `mf context expand`
  提示；handoff/dev-record/evidence 作为独立 process paths 授权；`mf task submit`
  支持交付库 `.meta-flow/dev-records|handoffs` 本地副本（MFP-0007）。
- 并行任务：提交时按任务活动窗口隔离其他并行任务的 diff；单任务越界仍拒绝，
  非活动/非重叠改动不被静默计入（MFP-0011）。
- 角色边界：worker 无交付根绑定时任务命令要求 `--project-dir`，否则 rc=3；guard
  同规则（MFP-0012/F3）。
- 知识注入：按项目/交付库/路标和任务相关性过滤，阻止跨项目同名任务 ID 误匹配。
- 测试隔离：pytest 统一切换临时 cwd 并清理 MF_ROLE，工作区内与 /tmp 运行一致
  （BUG-0010）。
- 交付文档：delivery.yaml 补充文档索引与版本策略；USER-MANUAL 增加新项目与迁移
  项目两个快速开始；清理 .gitignore 过期自定义规则（BUG-0004/REQ-0009/0016）。
- 返工（T018 R1–R7）：worker 可受控 `mf context show/expand`（活动任务 bundle、
  评审目标、allowed_paths；带 reason 写 READ-LOG）；review packet 按 reviews 目标
  嵌入 dev-record/handoff/diff，缺失显式报错；guard 放行评审目标 bundle 与返工评审
  输出；diff.patch 纳入未跟踪新增文件；补 MFP-0011 E3 非活动改动回归；review 任务
  提交只需 review.md + review-handoff.md（MFP-0013）；guard hook 覆盖 Bash 路径策略
  与 READ-LOG 审计（BUG-0014）。
- 返工第二轮（CHG-0002）：Bash 路径策略展开 `$HOME`/环境变量并递归解析
  `sh -c`/`bash -c`，无法安全解析的涉及路径读写保守拒绝（R8/F8）；guard deny 输出
  角色/当前任务/lease/allowed_paths 与合法通道，返工 prompt 含 `mf task start`
  （R9）；本地 `.meta-flow/improvements/MFP-*.yaml` 受控写入并审计（R10）；guard
  allow/deny 持久化 READ-LOG（role/task/path/reason/tool，命令脱敏），可用
  `mf context log` 查询（R11）；bundle 匹配使用完整任务 ID，跨 roadmap/phase 同名
  尾号不误放行（R12）。
- 返工第三轮（R13/F12）：Bash 路径策略将 `eval`、`source`/`.`、进程替换
  `<(...)`/`>(...)` 纳入递归解析或保守拒绝；转义变量 `\$HOME` 不得绕过；自有
  bundle/allowed 在可安全解析时仍允许；审计记录原始命令/parsed_paths/unsafe。
- 安装升级边界（BUG-0015）：`mf upgrade --force` 只覆盖安装镜像（agent 文件、
  `CLAUDE.md` 受管块、settings hook），不再把 `--force` 传给 contract 骨架同步；
  contract 的 standards/templates/policies/improvements README 与 R1 phase plans
  等自定义内容保持不变，仅补建缺失文件。`mf bootstrap --force` 仍只刷新
  `~/.meta-flow` 全局模板库。

## 已知问题

- 本版本为 R0 试运行基线；T014/T015 验证与用户 P4 门禁完成前不得标记发布。
- `mf release freeze` 仍未自动维护交付库 delivery.yaml 版本；由 manager 在发布前
  按 ROADMAP 版本策略核对。
- ptm-team/ptm-tde 外部验证由 T015 承接，证据不在本交付仓。

## 升级与回滚

- 升级：在源码目录运行 `mf dev update`、`mf dev install --yes`，随后
  `mf upgrade --project-dir <root>` 与子项目 `mf upgrade --project-dir <sub>`，
  最后运行 `mf doctor --path <root>` 与 `mf workspace sync --check`。
- 回滚：使用 `uv tool install --force` 安装上一版本源码标签；项目侧可回退
  `.meta-flow/install.yaml` 与全局模板快照，contract 仓按 git 历史回退。
- 安装镜像（CLAUDE.md/.claude/.meta-flow）不入库；delivery.yaml、RELEASE-NOTES.md、
  USER-MANUAL.md、DESIGN.md、README.md 入交付仓。

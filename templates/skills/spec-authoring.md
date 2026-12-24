---
name: spec-authoring
roles: [designer]
trigger: 设计输出规格（SPEC）并拆规格包（SP）
inputs: [REQ/MFP, DTP required outputs, 模块/接口设计, 验收场景]
outputs: [SPEC, DP front matter, SPM（spec_packages）, SP, 验收场景]
read: ["architecture/", "requirements/", "specs/", "roadmap/R{n}/phases/P2/"]
write: ["specs/", "roadmap/R{n}/phases/P2/specs/", "roadmap/R{n}/phases/P2/design/", "roadmap/R{n}/phases/P4/design/"]
budget: 按任务包
---

# SKILL spec-authoring

> 适用角色: designer
> 触发: 为 REQ/MFP 编写 SPEC 并拆规格包
> 输出: SPEC + DP/SPM/SP + 可测试场景

## 步骤

1. 从 REQ/MFP 验收场景推导可测试需求（Given-When-Then）；非目标写清；不写验证计划/测试命令。
2. SPEC 结构：背景/范围、非目标、可测试需求、接口/数据契约、验收场景、E2E/追踪、非功能、依赖/开放问题、
   追踪（WI→SPEC→SP→IT→VR→RELEASE）。
3. 写 DP front matter（canonical）：`id/title/type/status/owner/roadmap/phase/task/pipeline: WIDP/
   requirements/mfps/related_changes/specs/subprojects/spec_packages/spec_acceptance/manager_verdict`；
   不使用 `related_reqs/related_specs`。
4. 写 `spec_packages`（SPM）：每个 SP 含 `id/subproject/modules/work_items/specs/interfaces/acceptance/
   dependencies/status/tasks/verify`；`work_items` 必须在 `requirements+mfps` 声明。
5. SP 规则：id `^SP-[0-9]{2,}$` 且 R 内唯一；一 SP 一子项目；多子项目拆多 SP；同子项目/模块小 WI
   合并 1 SP；未 accepted 不派发 IT；1 SP = 1 IT 默认（release 任务除外）。
6. 维护 `SPEC-MODULE-MATRIX`：行=SP，列与 SPM 字段一致；无孤儿/重复；跨模块 SPEC 有独立 verify。
7. 交 manager 验收：P2 注册 DP 用 `mf design accept --sp-status SP-xx=accepted`；P4 DP-lite 由 manager
   人工 accepted；R3+ 工具强制。
8. P2 退出冻结 SPM；P2 后新增/变更 SP 走 CHG 重新基线；P4/P5 设计可选，但接口/数据/安全/guard/
   跨模块必须设计或记录 manager 例外。

## 从手册提炼验收场景

按 `design-intake` 确认的范围，把前提、动作、可观察结果写进验收场景。下列是可复述的
手册样例，供选择场景和证据。命令与执行记录留给验证任务。简单变更只写差异。

### 本地 mf · 推荐与领取

- **前提**　项目负责人委托，Manager 看推荐，Worker 领取，负责人和团队据此排期。
  本地宿主会话共享契约文件、租约和账本。误派会重复工作，误拒会延误交付，越权写会干扰并行任务。
- **正常**　在授权隔离副本核对项目、角色和会话。对照固定快照，依次查看
  `mf status`、`mf task next`、`mf task plan`、`mf state show`。
  T079、T085 已由 T091 替代，原始就绪 2、可执行 0，下一步由 Manager 规划。
  另用普通测试卡走合法领取与交接，保持快照不变。禁止试领、取消或发布真实旧卡。
- **误用与恢复**　错误角色或旧路径绑定应被拒且受保护对象不变。核对路径、重建合法会话再试。
  替代依据冲突时暂停推荐，交 Manager 澄清。两个会话争领同一卡，最多一个有效租约，
  按原流程交接或释放后再试。用已结束的历史租约和并行交付作合法对照，单有警告不算误拒。
  未授权外部动作只模拟拦截，禁止真实推送。
- **证据与结束**　留版本、工作区、四项输出摘要、会话顺序、拒绝理由、文件与任务状态前后对照及恢复记录。
  推荐准确、合法操作可完成、越权无变更、争领结果唯一后，再核对共同结束条件。
- **取舍**　历史误派和误拒使双会话对照值得保留。常规本地路径省去公网客户矩阵和 Shell 写法穷举，
  新增外部输入时重估边界。

### 外部工单服务 · 仅纸面推演

- **前提**　假设服务商业务负责人委托，客户员工提交、客服处理，签约企业及提交人承担后果。
  公网共享存储含联系人和正文，丢单会耽误答复，泄露后无法收回。服务端按可信身份判定客户归属和权限。
  以下仅用合成数据推演，运行结果未验证，不连接真实服务。
- **正常**　假设在授权预演环境，企业甲员工登录、提交并保存回执，授权客服答复，员工重新登录凭回执查看。
  企业乙走同一路径，两方列表、详情和通知只含各自获准内容。
- **误用与恢复**　缺必填项时提示修正，修正后只生成一单。响应中断先查原回执或历史，再按手册重试。
  乙查看甲单、无权客服处理均应被拒，检查列表、详情、通知和日志无泄露，切回合法账号应可查看。
  若发现跨客户可见，立即停止试用、限制访问、保全脱敏证据并升级，修复后独立复测双方正反路径。
- **证据与结束**　预期留环境、版本、权限对照、脱敏回执和条数、拒绝与恢复记录、日志抽查，
  以及数据负责人对收集、留存、清理和适用合规要求的核对。双方各自闭环、越界读写被拒、
  重试无丢单或重单、清理有据后，再核对共同结束条件。
- **取舍**　即使客户少也保留输入纠错、跨客户隔离、隐私和故障恢复。演示无附件且无峰值承诺，
  省去附件检查、暂缓全量容量演练，引入附件或明确容量目标时补齐对应项。

**共同结束条件**　按 Manager 确认的范围逐项核对路径证据。关键风险已处理，剩余风险逐项有
责任人和处置结论，规定的独立复核完成，由 Manager 确认结束。原有授权、发布和阶段关闭条件继续生效。

## 门禁

- 每条 REQ/WI 至少一个 SPEC；每个 SPEC 至少一个 SP；无孤儿；跨模块独立 verify；跨子项目 designer 验证。
- SPEC 目标位置：R 级 P2 `roadmap/R{n}/phases/P2/specs/`；P4/P5 可用 `specs/` 或阶段目录并记录理由。
- 未 accepted SP 不派发；规格冻结后不得静默修改；变更走 CHG。

## 失败/升级

- 需求冲突/接口不决 → D1 用户确认；SP 范围冲突 → manager；已 accepted SP 变更 → CHG。
- 下一责任: manager（设计/SP 验收）或 designer（spec-package-authoring/返工）。

## 证据

- SPEC、DP、SPM/SP、SPEC-MODULE-MATRIX、manager 验收记录、ledger `design.accepted`。

## 反模式

- 在 architecture/ 长期目录写 SPEC；规格含实现细节；无验收判定；一个 SP 跨多个子项目；
  用 `related_reqs` 代替工具字段；先派发后验收。

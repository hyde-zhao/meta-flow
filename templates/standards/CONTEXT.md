<!-- template_version: 1.3.7 -->
# 上下文标准（全局）

## 1. 分层与预算

- 热区：当前路标/阶段、任务卡与任务包；暖区（温区）：spec、设计、验证记录；冷区：归档。
- 归档默认 deny；需要时用 `mf archive show --reason <原因>` 受控读取。
- 超出任务包读预算的文件用 `mf context expand <path> --reason packet_missing`
  分段补读（写 READ-LOG）；不得借 shell 绕过读预算或项目边界。
- 上下文只消费任务包与 allowed_paths/must_read，不猜、不扩范围。
- TASK.yaml + ledger 是任务真相，state 是派生快照。通过 mf 命令推进任务，禁止手改 state。

## 2. 会话角色锚点

- 每个会话开场先运行 `mf role --json`，确认 role、project_id、project_kind、
  install_scope 与 delivery；与任务责任不符时立即停止，不写任何文件。
- 角色锚点由 `mf role` 与 SessionStart hook 按宿主会话目录写入；`/clear` 后按
  新会话重新检测，不残留旧角色；并行会话各自持有独立 session_id 锚点。
- 角色切换只允许用户在终端执行 `mf role --as <role> --reason <原因>`；
  AI 会话不得自升级，worker 不得冒充 manager/designer/maintainer。
- 身份缺失、pending 或跨项目/跨子项目访问时 fail-closed：不按 cwd 静默切换
  项目，不读其他子项目源码或契约库。
- 评审需要新 session 且与实现者不同 owner；`/clear` 不构成独立评审会话。

## 3. 读写边界

- 只读：任务包、allowed_paths/must_read、活动任务 bundle、评审范围。
- 只写：任务卡 allowed_paths 与任务 bundle 流程文件（dev-record、handoff、
  evidence）。
- 外部/不可逆动作（git push、发布、部署、删除）需用户显式授权；无授权时
  BLOCKED 并写交接，不得静默执行。
- 缺陷、纠正与风险写进 handoff，由 manager 录入，不直接改契约、路标或验收
  标准。

### 角色读写矩阵

各区仅列出任务包可授权的范围。未授权的内容不得读写，冷区一律禁止写入。

| 角色 | 热区读取 | 暖区读取 | 冷区读取 | 写入范围 |
| --- | --- | --- | --- | --- |
| manager | 当前路标、阶段和任务包 | 相关规格、设计和验证记录 | 默认拒绝 | 授权的计划、派发与验收记录 |
| designer | 当前设计任务包 | 指定规格和设计输入 | 默认拒绝 | 授权的设计文档和流程文件 |
| worker | 本任务包和活动任务 bundle | 指定规格、设计和验证记录 | 默认拒绝 | 本任务 allowed_paths 和流程文件 |
| maintainer | 当前维护任务包 | 指定标准、设计和验证记录 | 默认拒绝 | 授权的维护路径和流程文件 |

评审时，review_scope 内任意大小文件均仅可按任务包授权只读，超预算时仍须分段补读。
拒绝读取范围外的评审对象。只写授权的评审与交接记录，不修改实现。

## 4. 上下文压缩

- 长输出先落盘为证据再取摘要（退出码、关键行、证据路径）；日志、diff 使用
  `--stat`/`--name-only`/限定路径，不整库输出。
- 常用命令与技能索引见角色提示词与 `mf skill list`；不反复 `--help`。

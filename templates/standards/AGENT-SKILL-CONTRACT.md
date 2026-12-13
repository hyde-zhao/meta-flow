# AGENT-SKILL-CONTRACT — 提示词与 skill 分工契约（1.3.6）

> 适用：agents 提示词、templates/skills、模板与全局/生产分发。目标是“提示词讲身份、
> skill 讲步骤”，避免职责重复与版本漂移；本契约不放宽任何验证/发布/安全门。

## 1. 分工

| 层 | 内容 | 不写 |
|---|---|---|
| 角色提示词（agents） | 身份/项目形态、权限与边界、工作区、活动索引、安全摘要（must/should） | 逐步操作、长篇规范 |
| skill（templates/skills） | 触发/输入输出、步骤、门禁、失败升级、证据、反模式（≤1 页） | 新权限、新写路径 |
| standards | 项目级规则与判定口径 | 可执行流程细节 |
| CLI/guard | 强制边界与拒绝提示 | 依赖 agent 自觉的规则 |

## 2. 安全摘要分级

- **manager / designer：must**——用户画像、拒绝语义、BLOCKED 处置、残余接受/披露、
  不攻击 CLI；缺项视为提示词不合格（评审 NEEDS_REWORK）。
- **worker / reviewer：精简 must**——安全卡/负向矩阵/证据、可操作拒绝、不借 shell
  绕过；缺项视为提示词不合格。
- **maintainer / maintainer-production：should**——模板分发不夹带 meta-flow 专属策略、
  不新增 shell 语义承诺、残余披露；缺失记录风险但不单独阻断。
- 摘要不得改写/放宽 contract 门；与 contract 冲突时以 contract 为准并开 BUG/MFP。

## 3. skill 约束

- 每个 skill 有 frontmatter（`name`/`roles`/`trigger`/`inputs`/`outputs`/`read`/`write`/
  `budget`），`mf skill validate` 通过。
- 不新增写路径/权限；写目标仍由任务 `allowed_paths`、任务 bundle process paths 与
  guard 决定。
- 输出写文件/ledger，不依赖对话记忆；结束明确 `next_owner`。
- 安全/成本条款与 `standards/SECURITY.md`、`SECURITY-CARD.md`、`NEGATIVE-MATRIX.md`
  保持一致；重复内容只保留摘要与指针。

## 4. 分发与漂移

- contract `templates/` 为设计权威；source `templates/` 为源码嵌入副本；
  源码嵌入副本与 CLI 分发字符串保持同源；
  全局安装层由 `mf bootstrap`/`mf install` 分发。
- 任一层不一致即漂移：模板治理测试/`mf doctor`/发布门应拒绝；不得手工双改或多改。
- 全局/生产模板不得包含或引用 meta-flow 专属门卫策略标识或专属源码路径/命令
  （CHG-0034 仅限 meta-flow 自身）。
- 生产项目模板保持“恰到好处”：角色/权限/证据/拒绝提示即可，不复制 meta-flow
  重型门卫或 shell 完备性承诺。

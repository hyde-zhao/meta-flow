# SECURITY — 安全与成本标准（1.3.6）

> 适用：meta-flow 工具与生产项目的安全类任务（`security.applies: true`）、角色提示词、
> skills、模板与发布门。本文只定义“恰到好处”的标准，不新增 shell 语义承诺，
> 不把 meta-flow 专属门卫复制到生产项目。

## 1. 用户画像与安全门

- 画像真相在 contract `policies/USER-PROFILE.yaml`（`USER-PROFILE-1.3.6-v1`）。
- 画像只影响协作节奏、证据粒度与成本偏好，**不降低**安全、验证与发布门；
  不得以“用户偏好快/省”为由跳过安全卡、负向矩阵或独立评审。
- 画像冲突时按 D0 升级用户，不在实现中自行解释。

## 2. 拒绝语义

拒绝必须可操作，至少包含四要素：

1. **对象**：被拒的命令/路径/角色/操作；
2. **规则**：触发的边界（租约、allowed_paths、读预算、角色锚点等）；
3. **替代路径**：允许的合法做法（如 `mf context expand`、拆任务、申请 grant）；
4. **证据**：拒绝记录/日志/READ-LOG 指针。

不得静默放行、只回“拒绝”、或把未知形态当作允许。

## 3. BLOCKED 与残余接受

- 缺输入/验收/路径/依赖，或无法证明安全时写 BLOCKED，并标注
  `needs: acceptance|bug|mfp|chg`，交 manager/user 裁决；不猜、不扩范围。
- 不可防范围与残余风险必须写明范围、接受人与日期，并在发布说明/交接披露。
- 未接受的残余不得宣称“安全/已覆盖”；接受人缺失视为未接受。

## 4. 安全卡 v3、类封闭与轮次

- 安全卡见 `standards/SECURITY-CARD.md`（`card_version: 3`），必须含威胁模型、
  负向不变量、负向矩阵、fail_closed 可证明范围、残余与接受人。
- 负向矩阵见 `standards/NEGATIVE-MATRIX.md`：第 1 轮覆盖冻结类别，第 2 轮起
  delta-only 只复验变更类；`max_rounds: 3`，第 3 次 NEEDS_REWORK 停止自动循环。
- 同轮新增类别需新 BUG/MFP/CHG，不扩展原任务验收。

## 5. 不攻击 CLI 与披露

- agent 不得构造 shell 变量、嵌套、eval/source、进程替换等形态绕过 guard、读预算、
  任务租约、角色锚点或写边界；发现绕过按 BUG/MFP 记录，不利用、不静默重试。
- 本工具不防第三方攻击、OS 级隔离或同用户任意代码；不得宣称无法证明的安全性质。
- 发布说明必须披露已知残余与接受人；`PASS_WITH_RISK` 必须写风险与接受人。

## 6. 成本

- 任务卡写 `effort`/`estimate`/`packet_budget`；超预算用 `mf context expand` 分段或
  拆任务，不借 shell 绕过。
- 验证按 directed → compatibility → full 分层；定向优先，全量日志归档 evidence 并
  只索引路径/退出码/关键行。
- token/耗时统计只在需要度量的任务或用户要求时启用，不作为常态交付物或验收项。

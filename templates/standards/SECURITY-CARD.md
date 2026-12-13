# SECURITY-CARD <task-id>

> task:
> owner:
> reviewer:
> date:
> risk_level: high|critical
> card_version: 3
> compat: v2
> profile_ref: USER-PROFILE-1.3.6-v1

## 安全卡版本

schema: 3（安全卡 v3：用户画像 + threat model + invariants + negative matrix +
类封闭/delta-only + evidence + fail_closed）。兼容 schema: 2（v2 字段保留，
旧卡只读不迁移）。

## 用户画像

- profile_ref：`policies/USER-PROFILE.yaml`（`USER-PROFILE-1.3.6-v1`）。
- 适用约束/协作偏好：节奏、证据粒度、成本偏好。
- 画像不降低安全/验证/发布门；冲突按 D0 升级用户。

## 信任边界

列出受保护资产、信任的宿主/凭据/文件系统边界，以及不受本工具控制的部分。

## 攻击者能力

攻击者可控制：命令文本、参数、提交信息、任务/评审文件、环境变量、cwd；
不可控制：宿主会话标识、OS 隔离、真实用户终端。

## 拒绝语义

拒绝必须可操作：被拒对象 + 触发规则 + 允许的替代路径 + 证据。不得静默放行或
只回“拒绝”。

## 可证明的 fail_closed 范围

只写能被自动化用例证明的入口与拒绝条件（入口×变形×shell×环境）。
不得声称“完全防绕过”。

## 不可防范围（残余风险）与接受

明确写出本版本不防的攻击（如不可伪造宿主凭据、OS 级隔离、恶意本地用户），
标注归属（R1/外项目）、范围、接受人与日期；未接受的残余不得宣称安全。

## 类封闭与轮次

- class_closure：本轮冻结的入口类别清单（命令首词/前缀、参数伪装、操作符/替换、
  跨项目、alias/importlib/getattr/拼接、cd/嵌套 shell/env/session_id、文件/工具层）。
- delta_only_from_round: 2（第 2 轮起只复验变更类）
- max_rounds: 3（第 3 次 NEEDS_REWORK 停止自动循环并升级 manager/user）
- 同轮新增类别需新 BUG/MFP/CHG，不扩展原任务验收。

## 验证证据

- 证据分层：directed（acceptance/失败直接相关）→ compatibility → full。
- 每个类别至少一条正例（真实调用被拒）与一条负例（正常命令不误拦）。
- 命令、期望、实际、退出码与 evidence 路径/digest。

## 风险接受人

- 接受人：
- 接受日期：
- 接受范围：

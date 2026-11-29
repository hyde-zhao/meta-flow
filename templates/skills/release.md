---
name: release
roles: [manager, maintainer]
trigger: P3 首发 x.y.0、P4/P5 维护版本 x.y.z 发布（发布≠关闭）
inputs: [版本目标 x.y.z, release task, REQ/BUG/MFP/VR 状态, 用户发布授权]
outputs: [RELEASE manifest, release task 步骤表, smoke/tag/push 证据]
read: [release/, requirements/, verification/, "roadmap/R{n}/"]
write: [release/, docs/]
budget: 按 manager 预算
---

# SKILL release

> 适用角色: manager（P4/P5 常规 x.y.z 直发）/ maintainer（x.y.0/安装面/工具链）
> 触发: 发布列车 P3/P4/P5；P6 只关闭不发布
> 输出: 发布证据、分层发布记录与 next_owner

## 步骤

1. 判定版本层级：P3 首发 `x.y.0`（z=0）；P4 小需求/MFP 与 P5 仅 bug 发布 `x.y.z`；P6 禁止发布。版本公式 `x.y.z=V.R.patch`。
2. 每个版本只建一个 release task，写发布步骤表（step / executor / next_owner / evidence / gate）；未填 next_owner 不得交接。
3. 用户发布授权：P3 在阶段退出记录 `x.y.0` 授权；P4/P5 每次 `x.y.z` 用户授权（可批量化）。授权是 D-gate，不由 worker/自动流程代替。
4. `mf release freeze --version <x.y.z> --task <release-task>`；按 `V.R.patch` 校验，不要求 `--force`；`--force` 仅记录用户批准的例外。
5. 分层发布：`x.y.0` 首发/安装面/工具链变更由 maintainer 发布并做安装/升级 smoke；P4/P5 常规 `x.y.z` 由 manager 直发（`mf release check` 通过、不改功能源码）。
6. 只推当前分支；tag/push/发布需用户授权；不自动合并/发布。
7. 发布≠关闭：RELEASE 只记录发布；上一版本收尾、P5 REPORT、归档与 P6 关闭归 P6/manager。

## 门禁

- 无用户授权不得 freeze/tag/push；BLOCKED 不算完成。
- 发布只包含已验收 IT/SP；P3 active 只允许 alpha/预发布，正式 `x.y.0` 在 P3 退出后、P4 前。
- release task 的 next_owner 必填；发布门禁不因单人/快节奏降低。

## 失败/升级

- 证据缺失 → 回补任务；版本/分支/release task 不匹配 → 拒绝并记录。
- 用户拒批 → 记录整改；下一责任: manager（授权/验收）或 maintainer（x.y.0 发布）。

## 证据

- RELEASE manifest、release task 步骤表/handoff、smoke 输出、tag/push 记录、ledger。

## 反模式

- P6 发布；发布当关闭；跳过用户授权或 release task；用 --force 绕过版本/分支校验；跨分支推送。

---
name: self-verification
roles: [worker, designer]
trigger: 完成实现后自验 L1
inputs: [任务验收项, 实现变更, 受影响历史版本]
outputs: [L1 证据（命令/期望/实际/退出码）]
read: [任务包, allowed_paths]
write: [任务 bundle evidence/]
budget: 任务包
---

# SKILL self-verification

> 适用角色: 实现者
> 触发: 提交前自验 L1
> 输出: L1 证据

## 步骤

1. 逐条验收项执行定向测试（targeted → compatibility → full），记录层级与范围。
2. 记录命令、期望、实际、退出码；pytest 默认 `-q` + 摘要/失败尾部，全量日志写 evidence，不在会话/交接复制全量输出；失败保留日志。
3. 安全任务跑负向矩阵并记录正/负例表与攻击面矩阵。
4. 生命周期/发布/关闭变更必须做 R0/R1 历史只读回归：历史 ROADMAP/VERSION/release/manifest 内容与 hash 不变，legacy 只读命令不报错。
5. 结果写入 evidence/ 与 dev-record；不声称 L2/L3 通过。

## 客户场景留证

有手册场景时，引用 Manager 确认的档位、保留项、省略理由和升级条件。按授权范围走正常操作、
关键误用与恢复，记录版本、环境、身份、预期与实际、拒绝原因、状态前后对照和证据位置。
同时证明错误操作未改变受保护对象、恢复后合法操作能完成。简单变更沿用原场景，只记差异。

实测与纸面推演分列，未执行写「未测」，推演的运行结果写「未验证」。缺证标出受影响的结论和补证人。
交接列明剩余风险、责任人和处置，重大新风险立即升级，普通范围外建议另列。
保留原有授权与独立复核。L1 证据交复核者核对，满足约定条件后由 Manager 确认结束。

## 安全与成本（1.3.6）

- 安全类任务自验必须含正/负例表与攻击面矩阵（命令、期望、实际、退出码）与
  fail_closed 可证明范围；不可防范围与残余写清范围/接受人，不得宣称“完全防绕过”。
- 拒绝语义可操作；未覆盖类别如实记录，不静默跳过。
- 成本：按 acceptance 逐条定向执行（directed → compatibility → full），全量日志写
  evidence 并索引退出码/关键行；不把完整日志或 diff 复制进会话/交接。

## 门禁

- 证据缺失不得提交 PASS。
- 自验不等于独立验证/验收；`mf doctor`/`mf doctor docs` 的既有 warning 需如实记录，不得伪报通过。

## 失败/升级

- 失败修复后重跑；无法复现/环境异常 → BLOCKED 并记录。

## 证据

- evidence/ 日志（pytest `-q` 全量）、ruff/doctor 输出、历史 hash 对比；只索引路径与结论。

## 反模式

- 用高层结论代替命令输出；只跑全量不跑定向；伪造通过；改写历史基线。

## 证据组织

- 每个场景或 acceptance 一个汇总，记录命令、期望、实际、退出码与 payload 指针。
- 大 payload 归档到任务 bundle 的 evidence 目录并索引路径与 sha256；dev-record 只写摘要与指针，不复制完整日志或 diff。
- 证据碎片化（大量小文件、缺场景汇总）只产生 warning，不阻断合规证据提交；建议先汇总再提交。

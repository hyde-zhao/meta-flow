---
name: handoff
roles: [manager, designer, worker, maintainer]
trigger: 任务/工作包结束或阻塞（含 release task/P6 关闭）
inputs: [实现/验证/决策结果]
outputs: [dev-record, handoff, 下一责任, next_owner]
read: [任务 bundle]
write: [任务 bundle 流程文件]
budget: 任务包
---

# SKILL handoff

> 适用角色: 全部角色
> 触发: 提交/阻塞/交接
> 输出: 可复核的交接

## 步骤

1. dev-record 写实现、测试、关键决策（D2）、残余风险。
2. handoff 写结论、变更、证据、未决/阻塞、下一步与下一责任 agent；结论先行。
3. 阶段点/批次结束写阶段交接（`HANDOFF-TO-P{next}`/`HANDOFF-TO-R{next}` 或任务 bundle handoff），含未决/决策清单与 next_owner；交接必须含下面的「下一会话开场」小节，收口回复必须显式给出 `/clear` 或退出后重新运行 `claude`（新会话）提醒；交接后旧会话不得继续下一批次。
4. 阻塞：写最小阻塞证据与 `needs: acceptance|bug|mfp|chg` 标注。
5. release task 必写发布步骤表（step / executor / next_owner / evidence / gate）；每一步交接前 next_owner 必填，handoff“下一步责任”不得为空。
6. P6 关闭交接写 `main_handoff`（to/branch/head/note）与归档索引；不自动激活下一 R。
7. 运行 `mf task prompt <id>` 确认 next_owner；`mf task submit`。

## 一页进展与决策

各角色只交接授权范围内的证据。Manager 汇报时在对话或现有 REPORT 中注明版本、工作包、截至时点。按同一时点核对五行，每行就近标来源，页脚列证据位置。

- **长期目标**　引需求或变更、计划和设计，说明谁将获得什么能力及本轮贡献。
- **本轮成果**　对照计划写用户可见结果。实现引交付与验证，验收引规定的复核与 Manager 结论，发布引正式版本记录。任务数只表示工作量。
- **差距**　引试用与风险记录，区分已知限制和待验证结果，给出影响与核实人。
- **下一步与责任人**　按计划和资格记录写谁在什么条件下行动。分清原始就绪和可执行，无卡可派时交接规划或排障动作。
- **待用户决定**　按决策记录写问题、选项及代价、建议和不决定的影响。确认没有才写「无」，信息不足写「待验证」并指定核实人。

保留历史快照与已证实阶段，缺证项写「待验证」。同一时点、同一口径冲突时列双方出处，标「待核对」，由 Manager 核对原记录并同步各入口。资格有争议时暂停推荐该项，不据此领取、取消或发布。

如安排独立试读，交接固定快照和来源。由未参与编写或实现者开新会话，只给试读者看一页。记录首次独立准确复述五项的秒数、漏项、求助、证据和复试结果，未测不报达标。

## 批次/阶段交接模板（MFP-0121）

```markdown
# HANDOFF-<阶段/批次>

## 结论与完成

## 未完成/未决

## 决策

## 证据索引

## 下一会话开场
1. `mf role --json`（确认 role/project_id/delivery）
2. 读本 handoff：<路径>
3. `mf task prompt <next-task-id>`
4. 新会话按任务包开始；旧会话不得继续

## 收口提醒
- `/clear` 或退出后重新运行 `claude`（新会话）；manager 收口回复必须包含本提醒。
```

`mf doctor process` 会检查当前路标的 `HANDOFF-*.md`：缺「下一会话开场」或收口缺 `/clear`/新会话提醒时返回非零。

## 门禁

- 结论先行、证据可复核；未记录的风险不得留在对话。
- 批次/阶段收口回复必须含 `/clear` 或新会话提醒；交接缺「下一会话开场」不得收口。
- 实现者不自验收；评审结论只作 manager 决策输入。
- 发布≠关闭：release task 在发布证据验收后结束；上一版本收尾/归档/close 归 P6。
- 一个会话只处理一个任务/阶段点；提交或阻塞后结束会话；`/clear` 不改变评审独立性（评审需新 session + 不同 owner）。

## 失败/升级

- 工具缺口 → 本地 MFP（`mf improve new --local`）并写入交接“改进包”。
- 下一责任: manager/worker/reviewer/maintainer（按发布分层）。

## 证据

- dev-record、handoff、evidence 索引、release 步骤表、main_handoff。

## 反模式

- 交接只写“完成”；遗漏失败/风险；next_owner 留空；同一会话连续跨任务/阶段；在对话里闭环问题。
- 批次/阶段交接缺「下一会话开场」；收口不提醒 `/clear`/新会话；旧会话直接进入下一批次。

## 证据组织

- handoff 与 dev-record 写摘要、结论与证据指针，不复制完整 diff、日志或 payload。
- 证据按场景或 acceptance 汇总，payload 归档到 evidence 目录并索引；评审包按索引读取，不重复全文。
- 碎片化证据会得到 warning 但不阻断提交；建议按场景整理。
- 会话/交接只写摘要与指针（退出码/关键行/证据路径）；不复制全量 pytest/git/grep 输出。

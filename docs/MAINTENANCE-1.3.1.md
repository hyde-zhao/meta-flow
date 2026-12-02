# MAINTENANCE 1.3.1 — MFP-0068 P4 与 P5 spec_lite 派发

**状态**：随 1.3.1 交付；对应任务 R3-P4-T005；MFP-0068 与 BUG-0013 的关闭证据见任务 bundle。

## 变更

1. WIDP 派发（src/meta_flow/widp.py）：
   - P2 与 P3 IT 仍必须引用 accepted SP；spec_lite 一律拒绝。
   - P4 与 P5 单子项目轻量 IT 允许 spec_package: null 加 spec_lite（scope、interfaces、acceptance、dependencies）；start 与 validate 记录 warning，不硬失败。
   - unknown、未 accepted、跨子项目 SP 继续拒绝；P2 冻结 SPM 不因 P4 与 P5 DP-lite 改写。
2. DP-lite 识别：P4 与 P5 的 DP-lite 可从阶段 design 目录或 contract 的 specs 目录识别；P2 设计扫描与冻结逻辑不变。
3. mf design list、show、accept 增加 P4 与 P5 DP-lite 兜底；P2 设计行为不变。
4. CLI：mf task create 支持 --spec-lite（YAML 或 JSON 文件或内联）。
5. 模板：templates/TASK.yaml 的 spec_lite 字段说明与实现一致。

## 派发规则

| 场景 | spec_package | spec_lite | 结果 |
|---|---|---|---|
| P3 IT | accepted SP | 无 | 允许 |
| P3 IT | 任意 | 有 | 拒绝 |
| P4 与 P5 单子项目 IT | null | 完整 | 允许并 warning |
| P4 与 P5 IT | null | 无 | 拒绝 |
| P4 与 P5 IT | accepted SP（含 DP-lite SP） | 无 | 允许 |
| 任一路标 | unknown 或未 accepted SP | 无 | 拒绝 |
| cross_subproject 或 workspace | null | 有 | 拒绝 |
| release task | 不要求 | 不要求 | 允许 |

## 兼容与测试

- P2 与 P3 冻结基线不改写；--from 与手工 TASK.yaml 走同一派发校验。
- 测试：tests/test_task_spec_lite.py、tests/test_task_dispatch.py、tests/test_design.py；全量 uv run pytest -q 通过。

## R3-P4-T011 证据组织与 packet 瘦身（1.3.1）

**状态**：随 1.3.1 交付；对应任务 R3-P4-T011；SPEC-R3-PROCESS PROC-R05–R07 与 A5–A7。

1. task packet（源码 task 模块的 packet_text）：Task 段改为任务摘要，不嵌入完整 TASK 卡；Inputs 段只给索引（路径、大小、expand 提示），不嵌入标准或 inputs 正文；完整证据仍由 must_read 与受控 expand 提供。
2. review-packet：不复制完整 packet、dev-record、handoff；改为 target 摘要、流程文件摘要（限量字节）、diff stat 与关键 hunk、证据摘要 sha256、按 acceptance 归组的证据索引；document 与 design 无 diff 仍不硬失败。
3. 证据组织（PROC-R07 与 A7）：submit 时对证据碎片化、缺场景汇总、三层重复给出 warning 并写 ledger，不阻断提交；verify 记录与 evidence_index 输出 warnings，不阻断合规验证结论。
4. 测试：新增 test_evidence_organization 覆盖 packet 摘要、review-packet 摘要与索引、submit 与 verify 的碎片化 warning；同时更新 access control 测试的 inputs 索引断言。

## R3-P4 W3 文档清理与 F3/F6 修正（1.3.1）

**状态**：随 1.3.1 交付；对应 W3 文档治理与 W4 验证发现 F3/F6。

1. 新增 1.3.1 专题文档：`docs/READ-POLICY-1.3.1.md`、`docs/TOOL-OUTPUT-1.3.1.md`、
   `docs/HEARTBEAT-WATCH-1.3.1.md` 与本文件；避免规则散落在提示词/任务卡中重复维护。
2. F3：`docs/RELEASE-NOTES-1.3.0-DRAFT.md` 标注为历史草稿，并把陈旧的
   “31 个工作项（37 项有效 MFP）”更正为正式 1.3.0 发布说明的
   “26 个工作项（32 个有效 MFP 记录合并）”。
3. F6：`docs/HEARTBEAT-WATCH-1.3.1.md` 明确 heartbeat `state=error` 由
   `mf task watch` 归类为 `blocked`（退出码 2），与 CLI 实测一致。
4. `RELEASE-NOTES.md`、`USER-MANUAL.md`、`README.md`、`CHANGELOG.md` 同步 1.3.1
   范围；版本单源为 `pyproject.toml`、`src/meta_flow/__init__.py`、`delivery.yaml`
   与发布说明。

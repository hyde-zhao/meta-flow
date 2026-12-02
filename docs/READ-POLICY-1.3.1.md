# 读取策略与入口索引（1.3.1）

**范围**：R3-P4-T012（W2-1 WP-P2）；依据 SPEC-R3-PROCESS PROC-R08/A8 与任务安全卡。
**原则**：读取先索引后分段；review_scope 只继承目标任务；guard 只收紧不放松。

## 1. Top 大文件入口索引/函数地图

任务包 `## Code entry index` 在文件清单后追加 Top 大文件（>64KB）入口：

- Python：顶层 `class`/`def`，给出行号与起始字节偏移。
- Markdown：1–3 级标题，给出行号与起始字节偏移。
- 最多索引 5 个最大文件、每个 12 个入口，不复制正文。
- `.impl-wt` 旧工作副本不进入索引，避免重复读取与越界路径。

读取顺序：先看函数地图定位入口，再用
`mf context expand <path> --start <offset> --end <offset+字节数> --reason packet_missing`
分段读取并写 `state/READ-LOG.ndjson`。>64KB 文件禁止整文件 `Read`/`cat`。

## 2. expand 分段与 READ-LOG

`mf context expand` 支持 `--start/--end/--max-bytes`：

- 非法区间（`end < start`、越界、非 UTF-8 边界）拒绝。
- 单段超过 256KB（含 `--start 0` 读到 EOF、`--start 0 --end <size>`）拒绝；`--max-bytes` 超段拒绝。
- READ-LOG 记录 `path/reason/start/end/max_bytes/segmented/allowed`。

## 3. .impl-wt 旧路径

`.impl-wt` 是旧实现工作副本目录，不再作为读取/写入白名单：

- worker 的 Read/Write/Bash 路径含 `.impl-wt` 一律 fail-closed，即使任务
  `allowed_paths` 显式包含。
- `context.expand` 对 `.impl-wt` 路径拒绝。
- packet 入口索引跳过 `.impl-wt`，避免重复读取清零后仍计入。
- 清理旧目录不降低 guard fail-closed。

## 4. review_scope 继承

- review 任务 start 时把目标任务 `allowed_paths` 合并进 `review.scope`，
  记录 `review.scope_inherited_from`。
- guard/context 只认**当前会话的最新 in_progress 任务**（lease.session_id、
  review.independence.session_id 或 implemented_session_id）；其他任务/其他
  会话的 review_scope 不放行。
- 任务已记录 session_id 且与当前会话不一致时 fail-closed（返回空）；仅 legacy（完全未记录 session_id）的唯一活动任务可回退，多个活动任务 fail-closed。

## 5. review-packet 截断提示

- 自动 review 任务 `--packet` 输入超预算不硬失败：只列前 N 项并提示
  `--review-packet` / `mf context expand`（MFP-0077）。
- review-packet 的 dev-record/handoff 摘要、关键 hunk、证据索引被限量时，
  输出 `## Truncation notice`，列明截断内容与完整文件路径；需要时用
  `mf context expand --reason packet_missing` 只读补读。

## 6. 回归

- MFP-0047：>64KB 分段读取与 expand 区间/READ-LOG。
- MFP-0077：review packet 输入/字节预算与 `--review-packet` 提示。
- MFP-0066：返工任务只读 verifies 指向的验证报告。
- 0086/0089：由本轮新增 review_scope 继承/截断提示用例覆盖（本地队列未见
  对应 MFP，按任务卡回归要求执行）。
- 负向矩阵：N1–N6 见任务卡；证据在 `tests/test_review_read.py`、
  `tests/test_context.py`、`tests/test_packet_channel.py`、`tests/test_guard.py`。

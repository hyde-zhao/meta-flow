# 评审/验证读取链与 guard 最小读/写分类（1.3.5 F4）

**范围**：R3-P4-T075（F4，安全卡 security.applies=true）；依据 MFP-0129（review 读取继承）、
MFP-0131 + MFP-0128（guard 读/写实参分类、expand/验收命令）、MFP-0045 + 本地 quant
0005/0006/0007（verify 读取/执行、session/owner 独立性、bug viewer 身份）、
`specs/DP-R3-P4-1.3.5.md` §3.4 与 `policies/GUARD-MINIMAL-POLICY.yaml`（CHG-0034：meta-flow
自用最小门卫，仅限本项目）。

**适用边界（CHG-0034）**

- 本门卫只防 meta-flow 自家子 agent 的误操作/角色混淆/范围误解，**不是防第三方攻击的安全
  边界**，不追求 shell 语义完备性，也不证明任意构造不可绕过。
- 宁可不便，不可越权：未知或无法明确分类的形态一律 fail-closed；不新增越权读通道。
- 本契约不属于 `~/.meta-flow/templates/**`，不进入全局模板或其他项目 contract。

**不变量（TASK.yaml security.invariants）**

- INV-1：写目标只来自重定向/已知写命令目标参数/显式写 API；读实参与脚本字符串不得当写目标。
- INV-2：读范围只来自目标 must_read/inputs、review_scope、verify_scope 与任务 bundle；
  越界读拒绝并写 READ-LOG。
- INV-3：评审/验证独立性按 session/owner；bug viewer 先比 fix_session，再比唯一 identity；
  同 session 拒绝。
- INV-4：未知命令/参数/解析失败 fail-closed 并给可操作提示；不静默放行。

## 1. review 任务受控读取（0129 + 本地 0005）

- review 任务 start 时继承被评审任务的 `inputs`（must_read）、`review.scope` 与
  `allowed_paths`，记录到 `review.inputs`（path/source/mode/bytes/digest）与
  `review.scope`；`scope_inherited_from` 指向目标任务。
- pipeline review 阶段（`_start_pipeline_stage`）同样把任务 inputs 合并进阶段
  `review_scope` / `review_inputs`；阶段写路径仍为空。
- 写入仍为空（review 文件与任务 bundle 流程文件由 process paths 授权）；
  `review_scope` 只用于 Read/`mf context expand` 只读补读。
- `mf task show <review-id> --review-packet` 的 `## Review inputs (index)` 只列
  `TASK.yaml`、目标 inputs/scope 的路径、大小、digest 与预算，不内联全文；
  超预算用 `mf context expand --start/--end/--max-bytes` 分段并写 READ-LOG。
- 与目标无关的 contract 文档、其他任务 bundle、其他会话 scope 仍拒绝；评审阶段对
  review_scope 内文件的写形态（如 `sed -i`）按危险形态直接拒绝。

## 2. verify 任务读取/执行（本地 0005）

- verify 任务 start 时从 `verifies` 指向任务的 `allowed_paths` 与任务
  `verify`/acceptance 命令中的路径推导 `verify_scope`，合并进 `review.scope`
  （只读）；写仍只允许 `evidence/**` 与任务 `allowed_paths`。
- `verifies` 目标缺少 `implemented_by`/`implemented_session_id` 时 start 拒绝
  （fail-closed）；legacy 目标由 manager 补录实现者后重试，不静默放行。
- 受控执行通道 `mf task check <id> -- <command>`：
  - 只接受 kind=verify（或当前 pipeline verify 阶段）的 in_progress 任务；
  - 命令必须是任务 acceptance/verify 命令，或 pytest/ruff/uv run 验证命令；
  - 非 exact acceptance 命令的路径参数必须落在 `verify_scope`/阶段 scope 内；
  - 不经 shell（拒绝操作符/重定向/替换），cwd=任务交付库；
  - 执行后写 `evidence/check-<timestamp>.log`、READ-LOG `task.check` 与 ledger
    `task.check`（命令/退出码/摘要）；越界命令/路径 fail-closed。
- 直接 `pytest`/`ruff`/`uv run pytest|ruff` 参数按读处理；路径仍须在
  allowed_paths/review_scope/verify_scope 内。

## 3. guard 最小读/写分类（CHG-0034）

| 类别 | 来源 | 处理 |
|---|---|---|
| 身份/会话/租约 | 角色锚点、session、任务 lease、pipeline 当前阶段 | 缺失或不符 deny |
| 写目标 | `>`/`>>`/`&>` 重定向；`cp/mv/install/rsync/ln` 目标、`tee`、`rm/mkdir/touch/rmdir/truncate`、`chmod/chown`、`dd of=`、`-t/--target-directory` | 按任务 allowed_paths/process paths 校验 |
| 读实参 | `cp/mv/install` 源、`dd if=`、`<` 输入重定向、pytest/ruff/uv 位置参数、git 只读子命令路径、读命令位置参数；R17：`cd/pushd` 切换后的裸文件名与写命令裸源 | 按 allowed_paths/review_scope/verify_scope 校验；裸文件名按当前 base 解析（不存在的裸 token 仍跳过，避免误伤 grep 模式/计数） |
| 目录切换 | `cd/pushd` 目标（含 `-L/-P`、`--`、`pushd -n` 等可证明形态） | 目标目录按读授权校验（scope 外 deny-with-hint，恢复 1.3.3 保守语义）；`cd`/`pushd` 无参数、`cd -`、`pushd +N`、动态变量或未知选项无法证明目标 → fail-closed；`popd` 目录栈内容不可证明 → fail-closed |
| shell 脚本入口 | `bash/sh/env bash` 等非 `-c` 调用的首个非选项 token（含 `--`/组合短选项后；`bash -c` 内层同样）；R15：带值选项（`--rcfile`/`--init-file`/`-o`/`-O` 等空格取值）与未知选项 | 脚本路径按读授权校验；无脚本 token 且无可校验的文件 stdin（`<`）→ fail-closed；带值/未知选项无法静态定位脚本/`-c` 命令 → fail-closed |
| git 写目标 | `git checkout/restore/apply/add/rm/mv/clean/reset/switch` 的引号感知路径参数 | 路径纳入读/写授权；无显式目标的破坏性形态（`git clean -fdx`、`git reset --hard`）fail-closed；commit/tag message 仍排除 |
| 显式写 API | `Write/Edit/MultiEdit/NotebookEdit` 工具 | 只按工具写路径校验 |
| 危险/不可分类形态 | 解释器 heredoc（python/sh/uv 等，含未知前缀）、`python -c`、python 脚本执行、sed/awk（含 -i/-f/w/r/e）、sort -o/--files0-from、uniq IN OUT、grep/rg -f/--file/--exclude-from/--ignore-file、`find -delete/-exec/-execdir/-ok/-okdir/-fprint*`、未知前缀/launcher | 不建模程序文本/AST；直接 fail-closed |
| 只读 mf | `mf context expand/show`、`mf archive show/export`、`mf task check` | 路径授权与 READ-LOG 由命令自身负责；只读管道只允许无路径纯过滤器早退 |
| 控制命令读路径 | `ls/tree/diff/cmp/find` 的绝对或含 `..` 显式路径 | 按读授权校验（scope 外拒绝） |
| 未知命令 | 未登记命令携带显式路径 | deny-with-hint（fail-closed） |

- allowed_paths 内 >64KB 文件：`mf context expand` 分段放行；任务 acceptance 的
  pytest/ruff/uv run 命令放行且不套 64KB 单文件预算（仍记录命令证据）；普通
  `cat`/`grep` 仍按读预算拒绝。
- `~/.meta-flow`、工作区外临时输出（如 `/tmp`）沿用原语义；跨项目/其他交付库
  读写仍拒绝；`.impl-wt` 一律 fail-closed。
- 不建模的形态即残余（直接拒绝，不静默放行）：sed/awk 程序文本、python 脚本文件、
  解释器 heredoc/-c 写 API、launcher 选项取值、读命令选项值文件输入。

## 4. 独立性与 viewer 身份（0045 + 本地 0007）

- 任务级 review/阶段 review：要求 `implemented_session_id`/`implemented_by`；
  缺失 fail-closed；同 session 拒绝；不同 session 允许。
- verify 任务：`verifies` 目标缺失实现者身份/同 session 时拒绝。
- `mf bug verify` / `mf bug close`（verification flow）：
  - fix_session 与 viewer_session 相同 → 拒绝；
  - fix_session 存在而 viewer_session 缺失 → 拒绝（改名/无 session 不能绕过）；
  - viewer 会话合法来源：`--viewer-session` > 宿主 env > 锚点兜底；结果写
    `bug.verify.cross_session`/`bug.verified`/`bug.closed` ledger 的
    `viewer_session_source`；
  - 同名但 session 不同 → 允许并写 ledger `bug.verify.cross_session`；
  - fix_session 缺失且同名、无 session 证明 → fail-closed 拒绝；
  - guard 对 `env -u/-i/CLAUDE_CODE_SESSION_ID=` 配合 `mf bug verify|close|fix`
    直接拒绝（显式 `--viewer-session` 除外）；
  - 不同名 viewer 仍受同子项目限制；ledger 记录 fix_owner/fix_session/viewer_session。

## 5. 负向矩阵（N1–N14，CHG-0034 最小口径 + R12/R13/R14/R17）

| # | 命令/场景 | 期望 | 测试节点 |
|---|---|---|---|
| N1 | `cp src/a.py out/b.py`、`cp -t out src/a.py`（源只读、目标在 allowed_paths） | allow（只校验写目标；源按读范围） | `tests/test_guard.py::test_guard_read_write_argument_classification` |
| N2 | `cp src/a.py ../outside-copy.py`、`echo x > <越界目标>` | deny | 同上 |
| N3 | 解释器 heredoc（任意前缀）、`python -c`/脚本、sed/awk（含 -i/-f/w/r/e）、sort -o/--files0-from、uniq IN OUT、grep/rg -f、未知 launcher/前缀 | deny（不解析，保守拒绝） | `tests/test_guard.py::test_guard_interpreter_heredoc_denied_fail_closed`、`::test_guard_read_command_write_forms_denied_fail_closed`、`::test_guard_read_option_value_files_denied_fail_closed`、`::test_guard_read_write_argument_classification` |
| N4 | review 读取目标 must_read/scope 之外的文档 | deny；目标 inputs/must_read allow + READ-LOG；pipeline 阶段继承 | `tests/test_guard.py::test_review_task_inherits_target_must_read_and_context_expand`、`tests/test_task.py::test_pipeline_review_stage_inherits_inputs_and_scope` |
| N5 | verify 读取未声明路径/其他子项目 | deny；被验证对象 allow | `tests/test_guard.py::test_verify_task_scope_read_write_and_check_channel` |
| N6 | fix_owner 同名不同 session；同 session | 不同 session allow+ledger；同 session deny | `tests/test_bug.py`（viewer 用例） |
| N7 | `frobnicate src/a.py`（未知命令携带路径） | deny-with-hint | `tests/test_guard.py::test_guard_read_write_argument_classification` |
| N8 | `mf task check` 执行 acceptance 之外命令或越界路径；shell 操作符/重定向 | deny | `tests/test_guard.py::test_verify_task_scope_read_write_and_check_channel`、`tests/test_task.py::test_verify_task_check_rejects_non_verify_and_scope_escape`、`::test_task_check_rejects_shell_operators_and_redirects` |
| N10 | allowed_paths 内 >64KB：`mf context expand`/acceptance pytest vs 普通 `cat` | expand/验收 allow（READ-LOG/命令证据）；普通 cat deny | `tests/test_guard.py::test_guard_read_write_argument_classification` |
| N11 | `bash ../outside.sh`、`sh ../outside.sh`、`env bash ../outside.sh`、`bash -c 'bash ../outside.sh'`；R15：`bash --rcfile /dev/null ../outside.sh`、`bash --rcfile null ../outside.sh`、`bash --rcfile src/ok.sh ../outside.sh`、`bash --init-file /dev/null ../outside.sh`、`bash --rcfile /dev/null -c 'bash ../outside.sh'`、`bash -o pipefail ../outside.sh`、`bash -O extglob ../outside.sh`、`bash --unknown-shell-option ../outside.sh`；对照 `bash src/ok.sh`、`bash --noprofile --norc src/ok.sh` | 越界脚本 deny；allowed_paths 内脚本路径 allow；无脚本 token 的 stdin 形态 deny；带值/未知 shell 选项无法定位脚本/`-c` 命令 → deny（保守拒绝） | `tests/test_guard.py::test_guard_shell_scripts_and_git_mutation_paths_checked` |
| N12 | `git checkout -- '../outside.py'`、`git restore '../outside.py'`、`git apply '../outside.patch'`、`git clean -fdx`；对照 `git checkout -- src/a.py`、`git commit -m 'fix src/a.py'` | 引号越界路径/无显式目标的破坏性形态 deny；in-scope 路径与 commit message allow | 同上 |
| N13 | `find .. -delete`、`find src -name x -exec rm {} ;`、`find src -fprint ../outside.txt` | deny（不建模，保守拒绝） | `tests/test_guard.py::test_guard_control_program_explicit_read_paths` |
| N14 | R17：`cd .. && cat <裸文件名>`、`cd ../demo-contract && cat workspace.yaml`、`cd <task> && cat/ls TASK.yaml`、`pushd ../demo-contract && cat …`、`bash -c 'cd ..; cat <裸文件名>'`、`cd <contract> && cp/mv/tee/dd <裸源> <allowed>`、`cp/mv <裸源> …`、`dd if=<裸源> of=…`；对照 `cd src && cat a.py`、`cd src && head -n 2 a.py`、`cd src && grep -n x a.py`、`cd src && diff a.py b.py`、`cd src && mv a.py ../out/x` | cd/pushd 目标目录、cd 后裸文件名/裸源按读/写授权 deny；allowed 内 cd + 裸文件 allow；`popd`/无参数 `cd`/`cd -` fail-closed | `tests/test_guard.py::test_guard_cd_base_and_bare_paths_checked` |

## 6. 证据与残余风险

- 全量 `uv run --frozen pytest -q` 与 `uv run --frozen ruff check` 的退出码/摘要见任务
  evidence；L1 自验不代表独立评审/manager 验收。
- 本门卫不防第三方攻击/OS 级/同用户任意代码；恶意 shell 构造与绕过完备性不属于
  验收范围。
- 残余（CHG-0034 明确不建模；相关形态直接拒绝）：sed/awk 程序文本/脚本、解释器
  heredoc/-c、launcher 选项语义、读命令选项值文件输入。
- `bash/sh <script>` 只校验脚本路径（必须位于读授权内）；脚本文件内容不建模，
  与 `source`/普通命令同属“允许范围内代码”的信任边界。
- R15：shell 调用中的带值选项（`--rcfile`/`--init-file`/`-o`/`-O` 等空格取值）
  与未知选项不做取值建模，直接 fail-closed；可证明无取值的选项（如
  `-x`/`-e`/`--noprofile`/`--norc`）仍按脚本入口校验。因此
  `bash --rcfile=<value>` 等已带值的选项形态也按“无法证明”保守拒绝。
- R17（2026-12-11 用户决定必须修复）：`cd`/`pushd` 目标目录纳入读授权（恢复
  1.3.3 保守语义，scope 外 deny-with-hint）；切换后读命令裸文件名、`bash -c`
  内层裸名与 `cp/mv/install` 源/`dd if=` 裸源按当前 base 解析并校验（不再沿用
  “裸文件名不校验”的旧兼容）；`mv` 源按删除语义同时按写校验；`cd`/`pushd` 无
  参数、`cd -`、`pushd +N`、动态变量、未知选项与 `popd` 无法证明目标 → fail-closed。
  R17 不是 R16 的 `+` 选项类别，R16 残余（用户接受）不因本修复改变。
- BUG-0035（open，major，既有观察）：launcher chdir（`env -C/--chdir`、
  `sudo -D/--chdir`）当前不更新读 base，裸文件名未按新 base 校验（R17 同类但
  R17 未覆盖）；相对已安装 1.3.3 为既有读通道，非 1.3.5 新增；本版本未修复
  （无 fix_task），作为已知观察留待后续 triage/修复。
- R16（用户接受残余，1.3.5 不修复）：`+` 前缀 shell 调用选项（如 `bash +x
  ../outside.sh`、`bash +x -c '…'`）未被 `_shell_option_kind` 识别，`+x` 被当作
  脚本 token；`cd <allowed 目录>` 后伪路径（如 `src/+x`）落在 allowed_paths 内即可
  完全放行，相对已安装 1.3.3 为新增越权读/写/执行通道。用户 2026-12-10 显式接受
  为 1.3.5 残余风险（风险接受人：**user + manager**；任务卡
  `security.risk_acceptor: manager`），V1 复验**不将其作为 F4 失败项**；目标
  R4/1.3.6，由 `BUG-0034` 跟踪（1.3.5 wontfix）。1.3.5 发布说明 / known issues
  **必须披露**该残余。
- `git apply` 只授权补丁文件路径，补丁内容实际修改的文件不建模；`git checkout/switch`
  无显式路径（切分支）与 `git clean/reset --hard` 等无目标破坏形态按仓库根写目标
  fail-closed（保守拒绝，可能误伤合法切分支）。
- 未知无路径命令保持旧行为（允许）；`ls/tree/diff/cmp` 在交付库内的相对目录保留
  旧的只读检索行为，绝对/`..` 路径按读授权校验。

# 角色、操作与资源授权

2026-12-27 设计决议，关联 REQ-0040、BUG-0022 至 BUG-0024。适用于工具项目和生产项目。本文区分可配置的项目策略和不可由名单授予的业务权限。末节单列当前验证范围。

## 操作分类与默认行为

先识别宿主结构化事件和 mf 自有业务入口，再匹配明确登记的 Shell 操作。角色职责由项目入口和 Skill 描述。守卫只处理可观察的操作与对象，不从文档示例、脚本正文或未知程序参数推断行为。

| 来源 | 操作与对象 | 处理方式 |
|---|---|---|
| Claude Code Read、Grep、Glob | file.read，路径或搜索范围 | 检查读取边界，不把搜索词当作路径 |
| Write、Edit、MultiEdit、NotebookEdit、Codex apply_patch | file.write，目标文件 | 同一补丁的每条路径及移动两端均须通过 |
| Agent、Task、mf agent dispatch | agent.start 或 agent.dispatch，目标角色 | 使用结构化目标，核对可信身份和角色矩阵 |
| mf 自有命令 | mf 子命令和业务对象 | 业务入口核实任务、租约、独立复核及授权 |
| Shell 普通程序、Python、脚本、未知程序 | shell.execute，程序名 | 共用一个默认策略，不为不同解释器维护许可名单 |
| cd、pushd | shell.execute，命令名及 shell.chdir，目标目录 | 可禁用整个命令，也可仅禁止进入指定目录 |
| 明确的输入、输出、追加重定向 | file.read 或 file.write，目标路径 | 与结构化文件工具共用规则。带引号的符号按文本处理 |
| 宿主送达的未分类扩展工具 | shell.execute，工具名 | 采用 Shell 默认值。缺失已知操作的必填对象不得降级为未知操作 |

各域都可选择 `allow` 或 `deny`。默认允许时仅命中拒绝名单才被项目策略拦截，默认拒绝时必须命中允许名单。具体操作的默认值优先于控制域。两份名单同时命中时拒绝优先。显式登记的操作和对象分别匹配，任何一个必要检查失败都会阻止整次操作。

例如 `echo hello > /data/test.txt` 依次匹配 `shell.execute / echo` 和 `file.write / /data/test.txt`。将 file.write 设为 deny 并仅允许项目文档目录后，即使 Shell 默认允许，这条命令也无法向 /data 写入。未知程序参数中的同一字符串不触发文件检查。脚本内部行为由宿主沙箱、系统权限和远端服务约束，mf 不能保证隔离任意子进程。

## 决策契约

宿主适配器从可信会话取得项目、主体角色和会话编号，从结构化事件取得动作、资源类型和对象。业务接口补充目标项目、租约、owner、候选及授权范围。提示词、命令示例和文件正文均不能提供身份或权限。AGENTS.md、CLAUDE.md 与 Skill 描述职责和协作流程。

项目策略通过后仍须满足以下业务边界。外部授权只能满足对应业务检查，不能覆盖显式拒绝。文件配置层默认允许表示继续核验项目和任务范围，范围外写入仍然拒绝。下表列出业务边界，配置层缺省值见后文。

| 域 | 默认策略 | 例外与执行点 |
|---|---|---|
| Shell | 允许，拒绝名单 | 只匹配可靠识别的直接操作及对象。Python、脚本、未知程序、嵌套调用共用此域 |
| 文件 | 拒绝，允许名单 | 按绑定目录、角色、任务路径及租约开放。区分列举、读、创建、写、删除、移动、执行 |
| Agent | 拒绝，允许名单 | 宿主启动及派发入口分别核目标角色 |
| 跨项目 | 拒绝 | 仅指定角色可申请列举和读取，写入不可授权 |
| TaskFlow | 拒绝 | 查询复用身份，变更核归属、阶段、租约、重复提交和独立复核 |
| 外部操作 | 拒绝 | Manager、Maintainer 可申请推送、正式发布、部署，按动作、仓库、分支、候选、环境分别绑定 |
| 系统管理 | 拒绝 | 维护绑定和项目类型限定，身份和授权记录仅经受控接口变更 |

例如拒绝 (cd, *) 禁用整个操作，拒绝 (cd, /data) 仅限制目标目录，拒绝 (文件访问通配, /data 及后代) 才能保护资源。路径按实际工作目录解析，区分目录自身、后代及同名前缀，处理符号链接和移动两端。守卫仅检查可观察的资源。命令匹配不能替代沙箱、受控凭据或远端策略。

## 角色与对象

| 主体 | 可启动、派发的目标 | 可申请跨项目读取 |
|---|---|---|
| Maintainer | 任意 Agent | 是 |
| Manager | Worker、Reviewer | 是 |
| Designer | 无 | 是 |
| Worker | 无 | 否 |
| Reviewer | 无 | 否 |

Reviewer 是独立复核职责，不能据此创建更高权限身份。子会话独立绑定，不继承父权限，不允许代领、手写锚点或同人自审。跨项目授权绑定来源项目、目标项目、角色、会话、目录、动作和到期时间，在范围内复用。跨项目写须另进目标项目建立合法身份。

文件允许名单按项目绑定细化。Manager 管理契约和管理记录，禁止读取业务源码。Designer 编辑获准设计契约。Worker 在任务范围内产出。Worker 和 Designer 均可主动撤回本人尚未被下游处理的提交，自行返工后重新提交。Reviewer 只读复核材料并经专用入口提交结论。文档与其他文件同权，不能凭扩展名放行。保护定制和 reviewer 文件。

### Maintainer 的最高操作权限与 AskUser

Maintainer 在授权作用域内可以用 mf 执行所有业务和维护操作，包括任务管理、实施、撤回、返工、复核、验收、修复异常状态和维护权限配置。无需切换身份、借用他人会话或为日常维护虚构任务。其他角色的职责分工不能单独成为拒绝 Maintainer 调用 mf 的理由。工具项目可维护源码、公共模板和全局工具。生产项目的维护范围仍限本项目。

判断依据是操作将造成的实际变化。mf 业务入口按当前对象和预期变更判断，宿主负责提出问题并回传真实用户答复。命令名称、角色名或日志开关本身不决定是否询问。

| 操作情形 | 示例 | 执行方式 |
|---|---|---|
| 正常流程内 | 查询、测试、按正常条件办理任务、无冲突升级 | 在已授权范围内直接执行 |
| 与通常分工不同，但不会产生异常后果 | Maintainer 查询其他角色的任务、生成修复预演或重建可再生的本地视图 | 直接执行，不因角色分工重复询问 |
| 偏离流程且可能产生异常后果 | 强制收回他人的有效租约、撤回已被接手的提交、覆盖定制、跳过必要复核、改变已验收结果、扩大在途权限 | 先说明影响，通过 AskUser 确认后执行对应例外操作 |
| 偏离流程且暂时无法判断影响 | 无法确认是否有并发写入或下游依赖 | 先只读核查。仍不能排除异常后果时按风险操作询问 |

推送、发布、部署及其他已有明确授权要求的动作继续遵守各自条件。已有答复明确覆盖当前项目、动作、对象及风险时复用，不重复询问。一般性信任、角色名和对设计方案的同意不能充当某次风险操作的批准。

**确认与回执**

1. mf 先只读核对项目、目标、当前版本、在途处理与受影响对象。需确认时返回具体原因、拟修改内容、可能后果和恢复办法，尚不写入业务状态。
2. 由宿主使用 AskUser 或等价交互明确询问。用户拒绝、未回答或没有交互能力时暂停该变更，允许继续只读核查。不得由助手自行填写同意。
3. 确认只覆盖已说明的动作、目标与影响范围。执行前重读任务版本、租约和下游状态。若风险或范围改变，旧确认不能覆盖新增影响。相同请求重试先查回执，避免重复修改。
4. 以 Maintainer 真实身份记录授权依据、变更前后状态和执行结果，保留原始提交与审查历史。人工例外决定与独立复核结论分开记录，不能将例外放行登记为独立 PASS。复用业务回执和现有授权记录，可选操作日志仍只保留三个字段。

例如，针对已被 Reviewer 接手的提交，AskUser 应询问“是否允许我以 Maintainer 身份撤回任务 X 的提交 Y？这将中止当前复核，保留原提交和处理记录，返工重提后需要重新复核。也可保留当前复核，由 Reviewer 正常退回。”

## 任务授权与文件访问

[统一方案](TASK-FILE-ACCESS.md) 补充上述业务边界。任务授权按项目、任务来源、当前阶段和会话读取。交付库与同项目契约库使用同一文件判定规则，具体操作仍须符合角色职责和任务范围。R5 任务不能因旧版任务文件缺失被判为无任务。隔离项目中只写交付库的回执不能证明契约库读写、提交和复核已经通过。

## 迁移和验收

1. 保留启动身份、路径、任务、分支与外部授权检查。逐项记录保护对象、实际执行点及反向测试，删除重复身份推断和正文判权。
2. 先接入结构化 Agent 事件。Codex 必须提供可信目标和独立启动回执，不能从提示词推断角色。无宿主事件时记录能力缺口。
3. 在文件系统和外部凭据隔离通过验证后，移除通用未知程序拒绝及递归语义推断。保留显式操作和对象规则。迁移失败回退原入口与配置，保留定制。
4. 两宿主分别验证新装和升级，记录 CLI、Hook、受管规则与候选摘要。真实执行 Manager 查询、登记含命令的缺陷、派发 S1、不同 owner 的 S2、Manager 验收。反测跨项目写、越权派发、自审、重复提交与未授权外部动作。

## 当前接口和执行范围

### 动态策略和操作日志

每次调用读取项目根的 `.meta-flow/policy.yaml`。缺省关闭新增操作日志。仅需启用日志时，在现有配置中设置 `logging: true`。日志追加到 `.meta-flow/operation-log.ndjson`，每行一个 JSON 对象，保留原始值。示例为三个独立事件。

```json
{"operation":"Bash","object":"echo hello > /data/test.txt","result":"deny"}
{"operation":"Write","object":"docs/说明.md","result":"allow"}
{"operation":"mf.role","object":["--json"],"result":"success"}
```

宿主 PreToolUse 只报告 allow 或 deny。文件工具记录路径，Agent 记录目标角色，Shell 记录完整命令。Codex 补丁按路径记录。进入策略层的 mf CLI 记录参数列表和 success、failure 或 deny。经宿主运行 mf 可产生两条记录。参数解析失败、前置身份拒绝、Hook 入口自身和策略查询不产生额外 CLI 记录。新增日志独立于已有业务审计，写入失败不改变操作决定。原始命令可能含正文或凭据，日志只在本地写入，不自动发送给模型。

下例演示切换到 Shell 白名单及限制文件写入。应用前应补齐项目实际需要的命令。

```yaml
logging: true
defaults:
  shell: deny
  file.write: deny
allow:
  - {id: run-tests, subject: worker, operation: shell.execute, object: pytest}
  - {id: write-tests, subject: worker, operation: file.write, object: frontend/tests/**}
deny:
  - {id: private, subject: '*', operation: file.read, object: private/**}
```

默认 shell、file、mf、external 在配置层允许，agent 拒绝并配有角色允许名单。配置层不能放宽业务边界、旧拒绝规则、角色上限或用户授权。显式拒绝优先于允许，具体操作默认值优先于域默认值。显式设置 agent 域默认值或提供 agent 允许规则时，需列全希望保留的目标。未知命令按 shell.execute 匹配程序名，参数不推断为路径。明确的重定向另按 file.read 或 file.write 检查。cd 和 pushd 还匹配 shell.chdir。外部操作匹配 external.execute，派发匹配 agent.dispatch，宿主启动匹配 agent.start，mf 子命令按 mf.role、mf.r5.task.submit 等名称匹配。

可用 `commands: {my-reader: file.read}` 对登记程序的非选项参数追加文件检查，或用 `tools: {CustomRead: file.read}` 分类已送达 Hook 的扩展工具。配置不能增加宿主未订阅的事件。

Maintainer 在绑定目录中运行 `mf policy apply < candidate.yaml` 校验并原子替换完整配置。无效候选不覆盖旧值。每次调用均重新加载，`mf policy validate` 和 `mf policy reload` 可核对当前版本，`mf policy show` 展示规则。策略文件不存在时无需迁移。

日志仅保留 operation、object、result。对象原样记录，不做摘要替换。关闭后停止追加，已有日志保留。复盘 Skill、历史分析和自动调整策略均暂缓，待另一台设备上的相关工作同步后再单独评估。

### 本项目拒绝规则

工作区根的 `.meta-flow/grants/deny.yaml` 是可选的用户维护文件。省略时不添加限制。每条规则的四个字段都必须填写，项目配置只能收紧。错误配置返回 POLICY-001。示例仅展示语法，不会自动安装。

```yaml
- {subject: worker, domain: shell, action: cd, object: /data/**}
- {subject: designer, domain: shell, action: sudo, object: "*"}
- {subject: "*", domain: file, action: write, object: protected/**}
```

相对路径以工作区根为基准，命令目标按实际工作目录解析。精确路径只匹配自身，后缀 /** 包含目录自身及后代。shell 对象支持 cd 和 pushd，其他命令可限制整个操作。file 规则匹配 read、write 或通配，创建、删除和移动仍归入写入类。当前实施点为结构化文件事件、补丁路径和 Shell 提取到的路径。该文件不能充当操作系统访问控制。

### 跨项目读取

PROJECT-002 提示来源会话和路径。用户在来源项目的独立终端确认或撤销，只读授权默认 30 分钟，可指定 1 至 480 分钟。同一会话一次只保留一个目标范围，重新授权会替换旧记录。目标必须已存在并具有项目身份。工作线程和复核线程不能申请。

```sh
mf access grant-read --session SESSION_ID --path /path/to/other/docs --minutes 30
mf access revoke-read --session SESSION_ID
```

### 独立派发

Claude 的 Agent 和 Task 事件使用 subagent_type。Codex 由来源会话在本项目调用下列入口。预检只核对父身份、允许关系、绑定目录及 Hook 配置。实际调用同步等待子线程结束，移除父会话和角色环境变量，检查独立线程号、新鲜启动锚点及回合完成事件。失败时先检查在途任务和租约，禁止自动重复派发。

```sh
mf agent dispatch --target worker --directory ./meta-flow --check
mf agent dispatch --target worker --directory ./meta-flow --instruction '按授权任务卡完成 S1，并回交提交回执'
```

S1 提交后由 Manager 核实阶段，另起 reviewer 目标执行 S2。Reviewer 复用 Worker 目录绑定，独立 owner 与任务归属仍由 TaskFlow 核验。派发回执不能替代任务提交与验收。未验证独立会话能写入所需任务状态前，不得把预检成功视为真实派发成功。

### 1.5.1 候选验证边界

`mf agent dispatch --host claude-code|codex` 默认沿用来源宿主。Claude Code 在 Worker 绑定目录中使用已安装的 reviewer 配置。SessionStart 的 agent_type 标识复核职责，继承 Worker 和 Reviewer 的拒绝规则。匿名模式下可使用 reviewer 角色主体。具名模式仍要求可信身份，同一主体不得自审。复核读取仅扩展到当前轮已提交且在复核范围内的文件。

Codex 的 SessionStart 通过一次性派发记录绑定 Reviewer。记录保存在受保护的会话目录，核对父会话、目标目录和项目身份，签发后 120 秒内可消费一次。子进程退出后清理记录。普通 Worker 不因提示词中的 Reviewer 字样取得复核职责。Codex 的工具事件须匹配启动锚点，运行时仅在本次事件处理期间使用该线程号核对租约。派发完成时再次核对独立线程、职责、项目和启动时间。

验收时用两个隔离项目分别运行 Claude Code 和 Codex，保留同一 wheel 摘要、入口、Hook、三份锚点、提交与复核线程、租约归还和关闭回执。测试目录和项目 Hook 的信任由用户决定。出现异常先核实实际在途状态。全局 CLI 与隔离安装分开核对，安装后需重开会话。

Shell 只对可观察的操作判权。未知程序的参数、带引号的文档正文、脚本内部文本不构成文件访问。显式重定向、登记的命令对象、任务作用域、Git 推送目标与外部授权仍逐项检查。子进程和远端凭据的隔离依赖宿主环境。

## R5 过期租约与发布任务

任务处于 ready 只说明阶段可执行。领取前同时核对 preflight 的 actionable、writeAuthorized 和 leaseState。未领取时没有写权。已过期且未回收的登记显示 expired，不能再次领取、改变任务范围或沿用原写权。state info 将有效和过期登记分列。已归还、已回收和已撤销的登记可供追溯。

Manager 或 Maintainer 可用 `mf r5 lease list` 和 `mf r5 lease show TASK_ID` 核实。Maintainer 核实旧线程已经结束、交付文件、提交、在途和外部操作后，通过以下命令完成正常回收。记录实际证据，不用未经核实的布尔值替代证据。

```bash
mf r5 lease reclaim TASK_ID --lease-id LEASE_ID --expected-rev REV \
  --isolation-evidence "旧线程结束的依据" --effects-evidence "交付与外部操作的核实依据" --json
```

回收成功时登记变为 reclaimed，Fence 增加，原租约不能再次使用。保存回执和验证依据，重新预检。没有可信的隔离证据时停写。仍在执行、存在未决副作用或需要改变既有责任时，先处理异常，涉及高风险流程例外须用 AskUser 取得用户明确授权。不可直接修改数据库、补造旧任务或将活跃租约当作已过期。

正式任务用 `mf r5 task create` 或未领取时用 `mf r5 task configure` 登记 `--release-version`。冻结读取同项目 R5 和旧版任务，拒绝重复身份、版本不符、缺少必要复核、免审或未验收的 R5 发布卡。启动锚点的写入只在处理对应 SessionStart 宿主事件时开放。直接传递会话 ID 不能写入。宿主事件通道的保护仍依赖宿主和本机权限。

## 本地候选构建

从工具仓库的干净提交运行以下命令。输出目录和隔离环境目录须为新路径。构建机需要已缓存的离线构建依赖、uv 和可导入 PyYAML 的项目 Python。

```bash
python scripts/build_candidate.py --output "$OUTPUT" --env-dir "$ENV_DIR" \
  --project-dir "$PROJECT" --requirements "$APPROVED_REQUIREMENTS"
```

脚本独立构建两次，在构建目录生成同源内嵌规则，安装后从 Wheel 实际提取副本，并与发行入口逐项核对。交接时保留 flags.json、manifest.json、inputs.json、dependencies.json、environment.json、两份 Wheel 及 check 和 preflight 的回执。缺少已批准的要求集时可以省略 --requirements，预检应报告缺口。要求集中的产物摘要须独立核准，不得根据待验回执自填。脚本返回预检退出码，不执行冻结、标签、推送或发布。

## 独立评审要求返工

Reviewer 在独立会话核对本轮提交、阶段、轮次和摘要。评审不领取实施写权，不执行 start 或心跳。通过与返工意见均走 resolve，依据应指明本轮待改内容及验证方法。以下变量取自当前任务和会话，命令按角色分别执行。

```bash
mf r5 task show "$TASK" --json
mf r5 task resolve "$TASK" --result NEEDS_REWORK --stage "$STAGE" --revision "$REV" --basis "$FINDINGS" --json
```

系统记录评审者、本轮提交、意见和证据，保持任务开放并交 Manager。此时不得撤回、验收或复用旧提交作为发布回执。Manager 核对后，另行指定原执行者已启动的新会话。第三次返工先升级为管理决策。

```bash
mf r5 task resolve "$TASK" --result rework --revision "$CURRENT_REV" --basis "$DECISION" --new-session-id "$NEW_SESSION" --json
```

新轮次的写权在办理返工时签发，原 Designer 或 Worker 核对回执后修改、重提，再由独立 Reviewer 复核。只有 Manager 或获授权的 Maintainer 可以办理新轮次。通过结论用 PASS 或 PASS_WITH_RISK，最终验收仍由负责人办理。

## 版本归属与只读冻结预演

普通任务在创建或首次领取前用 --target-version 指定归属。正式发布卡用 --release-version，二者互斥。开放任务已有提交而未登记归属时，Manager 或 Maintainer 核对计划与交付物后可补登记一次。操作需要当前修订号、依据，且不得存在活动写权、未回收租约、冻结或在途责任。原提交、范围、角色和评审状态保持不变。归属变更记入事件，重新读取修订号后再办理评审。

```bash
mf r5 task assign-version "$TASK" --expected-rev "$REV" --target-version "$VERSION" --reason "$BASIS" --json
mf release freeze --dry-run --project-dir "$WORKSPACE" --source-dir "$SOURCE" --version "$RELEASE_VERSION" --task "$RELEASE_TASK"
```

预演复用正式校验，不写清单、状态或冻结日志。明确属于其他版本的开放任务按 other_version 排除，未标版本的同路标未完成任务仍参与检查。版本归属不会自动验收需求、消除缺陷、清除失败预检或赋予发布权限。

### 增量冻结的需求范围

在 `requirements/REQUIREMENTS.yaml` 中用 `target_version` 声明需求版本，例如
`1.5.2` 或 `R5/1.5.2`。通常由任务输入关联需求。若已有提交缺少输入关联，
可根据计划在需求侧补记 `linked_tasks: [R5-P4-T002]`。该引用只用于追踪与冻结核对，
不会改写任务输入、评审或验收，也不能赋予发布权限。

冻结预演与清单的 `requirement_scope` 逐项记录状态、目标版本、任务版本、历史发布版本和判断依据。
任务关联本轮时始终纳入。仅有明确且一致的后续版本归属时排除。旧版本声明本身不足以证明交付。
历史排除要求同路标、更早的正式发布清单同时记录 `published: true` 和 `status: published`，
且最近一次发布的该项快照与当前一致。旧清单只能比对编号、标题、优先级和状态，
无法识别仅正文变化的情况，重新开展工作时须登记本轮关联。新清单另校验整条需求摘要。
版本冲突、缺失引用、未定版本的关联任务和无依据的需求仍参与检查。
本轮需求仍须达到 verified、released、deferred 或 rejected。

冻结前用 `mf release-r5 preflight` 核对当前候选和独立要求集。
常规 `mf release preflight` 需要冻结清单与发布授权。
若提前运行留下失败记录，核实并留存原始回执，按实际原因执行
`mf release preflight --reset --version <版本> --reason "<原因>"`。
恢复操作写入 `release.preflight.reset`。之后重新预演，满足条件才冻结。
冻结后取得发布授权，由 Maintainer 执行常规预检和 `mf release check`。

## 稀疏检出下的缺陷编号

新编号核对契约目录、路标和归档中的工作区文件，以及 Git 索引与 HEAD，包括未检出的路径。无法读取已有仓库时停止分配。新文件以独占方式创建，遇到并发占用重新计算。旧记录若有同名冲突，先以提交、路标、标题和创建时间区分对象，分别备份并核实新编号。保留原始流水及已验收交付物，另存迁移对照和当前可编辑的引用。


## 发布预检中的补充回执

同一候选有多份必需的验收材料时，要求集为每份任务提交单列一项，沿用同一个正式
`requirement_id`。分别登记 `task_id`、`stage`、`round` 与独立核准的
`artifact_digest`。每项均须匹配项目、版本、候选及任务库中的有效提交。
省略轮次时只能有一份有效匹配。重复使用同一需求的同一回执、歧义、缺项、撤回、
换候选或摘要不符均拒绝。预检与后续门禁逐项核对，旧结论缺少明细时重新预检。
预检通过仍须履行独立复核、冻结和发布授权。

Codex 新建的受管文件按安装产物声明设置权限。合并已有文件保留原权限，
保留用户区定制。旧安装权限与已知基线不符时先核实来源和实际权限，保留冲突原件。

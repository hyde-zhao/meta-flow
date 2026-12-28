# R5 本机首次迁入与续办

## 升级时只保留未完成的工作

能直接兼容时沿用现有项目。遇到不兼容时，先提取业务待办，按新版流程重新规划、建卡和验收。任务编号、阶段、负责人和拆分方式均可变化。保留源码、现行需求、设计、未提交成果和必要的业务结论。已关闭的任务不迁入，旧审批、执行权、租约、评审结果和历史证据不会变成新卡的授权或验收依据。

### 1. 只读核对

在对应角色目录使用本项目真实 SessionStart。以下示例使用默认私有根。若原库使用自定义根，所有 recovery 和 R5 命令都要传同一个 `--store-root`。先确认所有客户端均已更新到含 recovery 的工具。

```sh
mf role --json
mf recovery inspect
mf recovery plan --mode open-only
```

Manager 和 Maintainer 可执行上述检查。检查不创建库或预留写点。Manager 可以另跑 `mf recovery inspect --legacy` 读取本项目契约中活跃路标的 TASK.yaml，无需 R5 库。该清单独立返回，逐项核实 unresolved 和尚未转入 R5 的责任。旧版只存在契约任务且确认为空项目时，停旧端并核实项目绑定后可直接按第 4 步建卡，无需切换。

适用范围为同一主机、账户和项目中可读的 R5 TaskFlow 库，要求原受保护登记、密钥和标记有效。原库可以尚未激活。若库损坏、租约未收回、存在未决外部动作、未完成切换、原库切换令或其他不能自动分类的业务数据，先核实对应问题。禁止删除登记、索引或切换令来消除阻塞。

### 2. 独立批准一次切换

只在确有必要放弃旧运行状态时继续。先停旧客户端、后台作业和其他写端，确认不会自动重启，核实无未决外部操作。保留原库、登记及工作草稿的一致备份。由 Manager 在工作区外的私有空目录 SAFE 保存计划。

```sh
set -eu
umask 077
mf recovery plan --mode open-only > "$SAFE/plan.json"
jq -e '(.blockers | length) == 0 and .request != null' "$SAFE/plan.json"
```

核对 items 中每项剩余工作、依赖、待评审成果及验收目标。若有 priorItemsForReconciliation，逐项检查上次清单是否已落实。将未入库需求、缺陷、独立待决策事项和旧目录清单一并核对，避免重复或遗漏。旧卡编号仅供定位。外部清单不会自动写入新库。

使用下文「独立用户批准」的固定信任库、离线私钥和只读挂载。切换仅需针对当前计划的独立签名，无需补签历史迁移材料。普通 Manager 会话可以发起本流程。签发人须独立核实真实 Manager 与启动锚点、项目、主机、原库路径、计划编号、隔离和外部动作对账。任一项不明即停。批准仅覆盖本次切换。

签发人在独立可信环境核实上述事项并同意后，用专用私钥 KEY 和自己的身份 VERIFIER 对已核实的 plan.json 执行以下操作。有效期最长 30 分钟，示例 20 分钟。

```sh
set -eu
umask 077
jq -e --arg verifier "$VERIFIER" '
  select(.mode=="open-only" and .blockers==[] and .request.planId==.planId
         and .request.project==.project and .request.openCount==(.items|length))
  | {request, verifier:$verifier, isolated:true, reconciled:true, reviewed:true,
     issued:(now|todateiso8601), expires:(now+1200|todateiso8601)}
' plan.json > decision.json
cat decision.json
ssh-keygen -Y sign -f "$KEY" -n mf-r5-recovery decision.json
```

在本机独立管理终端核实 PROJECT 和 GROUP。只带回签名文件及批准原件。事先完成下文的一次性信任配置。已有批准先核实状态，勿覆盖。

```sh
set -eu
ssh-keygen -Y verify -f /etc/meta-flow/allowed_signers -I mf-user \
  -n mf-r5-recovery -s decision.json.sig < decision.json
test "$(jq -er .request.project decision.json)" = "$PROJECT"
P=$(printf %s "$PROJECT" | sha256sum | cut -d' ' -f1)
ID=$(jq -er '.request.planId | select(test("^[0-9a-f]{64}$"))' decision.json)
F=/etc/meta-flow/$P/recovery-$ID.json
test ! -e "$F" && test ! -e "$F.sig" || exit 1
install -o root -g "$GROUP" -m 0640 decision.json "$F"
install -o root -g "$GROUP" -m 0640 decision.json.sig "$F.sig"
```

### 3. 封存并切换

Manager 在生成请求的会话中执行。

```sh
ID=$(jq -er .planId "$SAFE/plan.json")
mf recovery apply --plan "$ID"
mf recovery verify
```

工具在锁内重核计划及批准，建立空的新业务库，将原库标为 sealed 后原子更新本账户的写点索引。项目 ID、受保护登记、业务仓库与旧制品原件保持原位。新库只带待办摘要和切换回执。切换不派任务。原登记未激活时，新库第一次正常建卡会初始化写点。

断线先 verify。已切换的同一计划重复 apply 只返回回执。若 plan 返回 pendingPublication，原库已封存，保留两库和索引，核实原计划后重试。会话或有效期改变须重新核实并签署本次请求。若签名、登记、文件身份或计划不一致，保持停写并交负责人核对。切换后有新写入时，先保留新增成果并完成独占交接，不手工改回索引。

### 4. 新版重新规划

Manager 按新流程自由拆分、合并、重新指定角色和验收目标。下例为一张设计卡，使用前核实真实需求、工作目录和输入范围。不要先对新空库执行 resume-open。

```sh
mf r5 task create --task-id R5-P4-T101 --title '完成设计与验收说明' \
  --owner-role designer --allowed-path 'docs/**' --requirement REQ-0016
mf req trace REQ-0016 --json
mf recovery verify --map 1=R5-P4-T101
```

映射左边取 items 中的 item，右边取新卡号。重复传 --map 支持多对多，每次核对时传入完整映射。unmapped 为未覆盖项，missingRequirements 为原卡显式需求关联的差异。obligations 仅供人工核实。covered 仅说明写点已激活、清单编号覆盖且显式需求未缺失。最后在获派角色的独立会话实际预检、领取、确认 writeAuthorized 并完成提交和评审。

## 正常建卡与领取

Manager 在空库执行 `mf r5 task create` 会自动初始化本机写点。Worker 和 Designer 可直接使用 `mf r5 task preflight <任务编号>` 和 `mf r5 task start <任务编号>`。预检的 `actionable` 表示可以领取，领取后再看 `writeAuthorized` 确认当前会话的写权。

旧版直接创建的单张未执行任务卡可沿用原编号。预检只核验来源，首次领取时自动激活原写点。要求原始登记早于建卡，业务库仅有同一笔 meta 和 task 创建记录，历史与提交回执一致，且没有执行、租约和迁移历史。来源不符时保留原库，不要重建任务。

## 旧库续办迁入

以下流程针对通过 resume-open 续办的旧库。仅用于同一台受控主机、同一私有账户、原项目和原库。以下操作需要 Manager 的真实 SessionStart，不能用角色环境变量、手写锚点、历史会话或旧租约。开始前停同项目的旧客户端和作业，核实没有未确认的外部动作，保留原始业务库和受保护登记的一致备份。不能排除另一台主机、其他账户或未纳入本机索引的旧写端时，保持只读并走已核实的 MoveHome 交接或旧端隔离。

## 独立用户批准

适用于 Linux、OpenSSH 支持 ssh-keygen -Y、jq、sha256sum。真实用户在受管会话之外的独立终端批准本次会话或切换。执行账户可以是 root。mf 只读取固定信任库和签名，不提供写入公钥、指定验签器、签发或切换用户的命令。终端、SessionStart 和 mf 受信。用户失陷、绕开受管接口直接改盘和虚假背书超出此证明范围。

**一次性配置**。用户在离线介质上保管专用私钥 KEY，用强口令保护，禁止向执行端挂载、转发 agent 或传递口令。签名时在独立的可信环境操作，介质离线后才运行受管会话。以下各段仅供另行授权时使用。先在独立环境生成密钥，只将 allowed_signers 带到本机，独立核对公钥指纹。

```sh
set -eu
umask 077
ssh-keygen -t ed25519 -f "$KEY"
ssh-keygen -lf "$KEY.pub"
printf 'mf-user %s\n' "$(cat "$KEY.pub")" > allowed_signers
```

本机用户在受管会话外配置固定公钥。PROJECT 取已核实的项目 ID，GROUP 取执行账户专用组。存在旧记录先核对，禁止覆盖已有信任根、会话或另一目标的切换令。已固定公钥的项目跳过初始化公钥两行。保留系统目录独立于任何可选存储根。受管环境只读挂载该目录，核对挂载生效，禁止向执行端暴露签名设备。下面最后两条挂载命令在配置完成后、每次启动受管环境前于其独立挂载命名空间执行。用户在外部命名空间维护原目录，同一文件系统的新增记录对执行端可见。

```sh
set -eu
umask 077
P=$(printf %s "$PROJECT" | sha256sum | cut -d' ' -f1)
D=/etc/meta-flow/$P
install -d -o root -g root -m 0755 /etc/meta-flow
test ! -e /etc/meta-flow/allowed_signers
install -o root -g root -m 0644 allowed_signers /etc/meta-flow/allowed_signers
install -d -o root -g "$GROUP" -m 0750 "$D"
```

另开受管环境专用的挂载命名空间后，在其内部执行以下命令。

```sh
set -eu
mount --bind /etc/meta-flow /etc/meta-flow
mount -o remount,bind,ro /etc/meta-flow
findmnt --target /etc/meta-flow -o TARGET,OPTIONS
```

可从用户终端用 unshare --mount --propagation private 启动独立命名空间，再运行上述挂载、核对 ro、启动受管宿主。只在该命名空间内挂载。执行端不具备挂载管理能力时可维持只读。若宿主无挂载能力，可由宿主平台提供等价的只读挂载。不能隔离签发人、私钥或固定公钥时保持只读。普通文件和目录由 root 持有，组和其他用户不可写，禁止链接，每份原件不超过 4 MiB。

### 普通会话与具名操作

从 1.5.1 起，四角色的日常 R5 查询和角色派发复用本项目 SessionStart。没有具名记录时默认以角色名作为 owner，租约仍绑定具体线程。指定其他 owner 不能改变身份。已有具名身份或派发记录仍须有效，过期或冲突时先核对原记录。

首次迁入的 prepare-first 和 activate-first，以及需要特定人员归属的任务，使用具名主体。只读 inspect-first 可以先检查迁入条件。

### 无名会话需要具名主体时

在角色根目录新启动宿主。先运行 mf role --json 核实线程和 SessionStart。已有宿主具名 actor_id 或 owner 时沿用原流程。无名时运行下列只读诊断，SAFE 取项目外私有空目录。它不开业务库，不授予身份，也不修改锚点。

```sh
mf r5 state session-request --project-dir "$PWD" --json > "$SAFE/request.json"
```

用户独立从真实宿主界面、派发记录和原始 SessionStart 核对项目、角色、工作区、目录、宿主、线程、启动时间和锚点 SHA-256。核对实际活跃会话，不采信代理发来的请求本身。ANCHOR 取工作区 .meta-flow/session-roles 下以线程 SHA-256 前 32 位命名的 yaml 原件。核对后只将已验证的 request.json 带到签发环境。ACTOR 取独立核实的稳定人员标识，同一人跨角色和轮次保持一致。同一线程禁止改派，换人必须启动新会话。独立用户检查待签全文，在自己的终端解锁私钥。

```sh
set -eu
test "$(sha256sum "$ANCHOR" | cut -d' ' -f1)" = "$(jq -er .request.anchorSha256 request.json)"
```

在独立签发环境用刚核对的请求生成批准。

```sh
set -eu
jq -e --arg actor "$ACTOR" '.request + {actor_id:$actor,issued:(now|todateiso8601),expires:(now+14400|todateiso8601)}' request.json > session.json
cat session.json
ssh-keygen -Y sign -f "$KEY" -n mf-r5-session session.json
```

用户将 session.json 和 session.json.sig 带回本机外部终端，按原字节安装。核对项目与 D 目录，先验签。授权最长八小时，示例四小时。每次执行和返工目标都复核原锚点、签名、时效和身份。失证或过期停写，执行端 --owner 仅作一致性检查。撤销时用户撤下对应签名并保留审计，现有租约另按正常撤权流程处理。

```sh
set -eu
ssh-keygen -Y verify -f /etc/meta-flow/allowed_signers -I mf-user -n mf-r5-session -s session.json.sig < session.json
test "$(jq -er .project_id session.json)" = "$PROJECT"
SID=$(jq -er .session_id session.json)
S=$(printf %s "$SID" | sha256sum | cut -d' ' -f1)
test ! -e "$D/session-$S.json"
test ! -e "$D/session-$S.json.sig"
install -o root -g "$GROUP" -m 0640 session.json "$D/session-$S.json"
install -o root -g "$GROUP" -m 0640 session.json.sig "$D/session-$S.json.sig"
```

## 1.3.6 到 1.5.0 的原库核验

Manager 在本次授权会话中将 STORE 设为原私有根，先运行下列命令，失败时不再调用可能初始化存储的命令。inspect-first 只返回候选，不预留写点。保持停写直至所有检查和切换完成。

```sh
mf r5 state inspect-first --project-dir "$PWD" --store-root "$STORE" --json > "$SAFE/inspect.json"
```

独立用户从原始归档和主机审计核对下表。在独立私有工作目录按所列相对路径放置原始字节，另保留 inspect.json。禁止以现在的输出重造旧回执。无须历史 inode 或补签历史。

|材料|核对内容|
|---|---|
|before-resume-0426/r5-snapshot.json、production-snapshot.json|同项目和 dbPath，完整 snapshot 与锁内回放的 1/0、1/3 一致，含三行原 data、seq、rev、updatedAt 和分页终点|
|TASK.yaml、production-apply.json、continuation.json|revision 对应原卡字节 SHA-256 和续办键。核实原卡 ID 到现卡的映射、阶段、范围、负责人及计划复核。核对 production.db_path、非隔离、视图水位、唯一开放任务、无执行权、租约或提交，登记 uninitialized|
|command-audit.raw、maintenance.raw|迁移前命令审计和迁移后维护原据，均含两个完整绝对路径，后者还含标记摘要。保留路径和摘要原文。MARKER_TYPE 为 file 时匹配标记文件 SHA-256，为 core 时匹配登记核心摘要。核实原件具体口径，禁止猜测|
|custody.raw|当前独立核证的连续保管依据，附主机和卷标识、挂载与备份记录、原路径、两库替换审计、当前设备和 inode、原标记及核验结论。核心摘要可能相同，单靠它或相同路径无法排除替换|
|inventory.raw、ledger.raw|当前独立核验的全部写端及隔离实证、逐笔外部操作对账原据|

历史续办凭据中的主库 `seq` 和 `rows` 均须为 3。`view_seq` 可记录主库序号 3，也可记录合入 TaskFlow 后的视图序号 4。后者须用原始快照和同一张开放任务卡重放验证。视图序号递增不代表主库多了一笔写入。保留原始凭据，不要手工对齐序号。

核验人按主机、账户、默认及自定义根、离线副本逐项排查，检查启动项、服务、定时作业和挂载。停旧进程并阻断重启，旧卷脱机或只读封存，撤销旧端访问并从独立管理面复核。记录主机、卷、时间、停用及复查回执。可用 findmnt --target "$DB"、stat -c '%d %i %w %n' "$DB" "$REG"、lsof -- "$DB" "$REG" 辅查当前原库和登记。对每个作业和外部操作号核对完成或取消的原始回执。保持隔离持续有效。无法确认原库连续性、缺历史路径配对、无法穷尽旧端、存在在途或未知结果都停止。已登记走 MoveHome 或经核实的隔离接管，不能重建空登记。

核实后分别制作 isolation.json 和 external.json。前者含 project、target（业务库绝对路径）、inventory（清点完整才填 complete）、otherWriters 和 unknown 两个实际列表。后者含 project、status（对清才填 reconciled）、pending 和 unknown 两个实际列表。任一列表非空都停止。签发人对原件真实性、路径语义、保管连续性、清单完整和持续隔离负责。程序复核两库及原标记、回放、原件摘要、配对、状态和当前签名。签发人 VERIFIER 与 Manager 分离。

独立签发环境执行下段。逐项检查 cutover.json 绑定的 Manager、线程、目标、原件和核证摘要，确认后签发。签名仅表示本次决定。示例有效二十分钟，最长三十分钟。

```sh
set -eu
files='before-resume-0426/r5-snapshot.json production-snapshot.json production-apply.json continuation.json TASK.yaml command-audit.raw maintenance.raw custody.raw'
sha() { sha256sum "$1" | cut -d' ' -f1 ; }
jq --arg h "$(sha inventory.raw)" '.evidence=$h' isolation.json > isolation.checked
jq --arg h "$(sha ledger.raw)" '.evidence=$h' external.json > external.checked
for f in $files inventory.raw ledger.raw isolation.checked external.checked ; do
  k=$f
  case "$f" in inventory.raw|ledger.raw|isolation.checked|external.checked) k=${f%.*} ;; esac
  jq -n --arg key "$k" --arg value "$(sha "$f")" '{key:$key,value:$value}'
done | jq -s 'from_entries' > digests.json
jq -n --slurpfile i inspect.json --slurpfile d digests.json --arg v "$VERIFIER" --arg m "$MARKER_TYPE" \
  '{format:"1.3.6",markerType:$m,decision:"exclusive-first",verifier:$v,candidate:$i[0].candidate,
    issued:(now|todateiso8601),expires:(now+1200|todateiso8601),digests:$d[0]}' > cutover.json
cat cutover.json
ssh-keygen -Y sign -f "$KEY" -n mf-r5-cutover cutover.json
```

用户在本机外部终端核对并安装已签包及原件，最后发布签名。若原有完整 state-info 格式，仍可按原格式核对 pairing.raw、before.json、after.json、task.json、resume.json、隔离和对账材料，保留原 digests 各键，同样由独立用户签署本次 cutover.json。无签名的旧授权不能直接消费。

```sh
set -eu
test ! -e "$D/cutover.json"
test ! -e "$D/cutover.json.sig"
ssh-keygen -Y verify -f /etc/meta-flow/allowed_signers -I mf-user -n mf-r5-cutover -s cutover.json.sig < cutover.json
install -d -o root -g "$GROUP" -m 0750 "$D/before-resume-0426"
for f in before-resume-0426/r5-snapshot.json production-snapshot.json production-apply.json continuation.json TASK.yaml command-audit.raw maintenance.raw custody.raw inventory.raw ledger.raw ; do
  install -o root -g "$GROUP" -m 0640 "$f" "$D/$f"
done
for f in isolation external ; do
  install -o root -g "$GROUP" -m 0640 "$f.checked" "$D/$f.json"
done
install -o root -g "$GROUP" -m 0640 cutover.json "$D/cutover.json"
install -o root -g "$GROUP" -m 0640 cutover.json.sig "$D/cutover.json.sig"
sha256sum "$D/cutover.json" cutover.json
```

## 准备和激活

Manager 在原会话执行，检查返回的 audit 与独立用户交付的 cutover.json 摘要一致，凭据仅在私有目录保管。

```sh
mf r5 state prepare-first --project-dir "$PWD" --store-root "$STORE" --json > "$SAFE/prepare.json"
jq 'del(.proof)' "$SAFE/prepare.json"
PROOF=$(jq -er .proof "$SAFE/prepare.json")
```

仅接受业务 generation 1、seq 3，且有原始 meta、resume、task 创建事件、对应历史、两笔持久提交回执和有效续办摘要。原始受保护登记须在导入前已经创建并签名，仍未激活，无写点、租约、迁移、撤销或外部动作历史。登记缺失、来源漂移、登记过期、外部动作未清、第二写根和锁冲突都会停止。不要删除登记重新初始化。空项目也保留 Worker 显式执行 state init 的兼容入口。

准备会预留同账户项目唯一的库文件对，索引在 ~/.meta-flow/writer-homes，与 --store-root 分离。Manager 核对 project、taskId、resumeKey、sourceDigest、水位和本次授权。保管返回的 proof，不写进工单或日志。仅在确认后于原会话、原目录、相同 owner 下用十分钟内有效的 proof 执行下列命令。准备和激活都不派发任务。

```sh
mf r5 state activate-first --project-dir "$PWD" --store-root "$STORE" --proof "$PROOF" --json > "$SAFE/activation.json"
mf r5 state info --project-dir "$PWD" --store-root "$STORE" --json
mf r5 state snapshot --project-dir "$PWD" --store-root "$STORE" --json
```

对照激活前后业务水位、原卡和去重键。Authority 首次登记为 homeGeneration 1、fence 1，未发租约。断线先查登记，同会话同 proof 再执行只返回原回执。登记标记已替换而事务中断时，只能由本次有效凭据完成相同目标的重试。若凭据过期且登记仍完整未激活，可重新准备。标记不一致或无法核实则停写，不删除索引，不强制升代。

保留管理员记录和账户索引。授权过期不解除旧根隔离。审批或证明变更后旧 proof 无法激活。未激活且标记仍完整时，待旧计划过期，由管理员重新核查并原子更新同目标切换令，再重新准备。严禁为其他目标覆盖切换令。旧版 Designer 卡在首次正常提交时自动补独立评审，原始 1/3 迁入时不改卡或去重记录。

## Designer 与复核

Manager 建卡用 `--owner-role designer --task-owner <负责人> --review-stage S2`。Designer 在获派项目角色根目录的新会话中使用同一 STORE。下面的 TASK、OWNER、EVIDENCE 分别来自当前任务、派发和已核实制品。

```sh
mf r5 task preflight "$TASK" --project-dir "$PWD" --store-root "$STORE" --owner "$OWNER" --json
mf r5 task start "$TASK" --project-dir "$PWD" --store-root "$STORE" --owner "$OWNER" --json
mf r5 task heartbeat "$TASK" --project-dir "$PWD" --store-root "$STORE" --owner "$OWNER" --json
mf r5 task submit "$TASK" --project-dir "$PWD" --store-root "$STORE" --owner "$OWNER" --evidence "$EVIDENCE" --json
```

ready 表示阶段条件，actionable 表示当前会话的预检结果，只有 writeAuthorized 才表示当前会话已持有效租约。实际领取仍核路径竞争与版本。提交时按变更另传 --file 与所需登记。提交即停写，只有原会话在下游未处理时可按 submission_id 与 --expected-rev 撤回，收到新租约后继续。返工由 Manager 提供明确依据及 --new-session-id，目标必须是原执行角色的新会话。不同 owner 的新 Worker 会话只出复核结论，Manager 再决策。

以下两条分别在独立 Worker 和 Manager 的角色目录执行，仅在确有相应结论后使用。

```sh
mf r5 task resolve "$TASK" --result review_pass --basis "$REVIEW" --verdict PASS --project-dir "$PWD" --store-root "$STORE" --json
mf r5 task resolve "$TASK" --result accept --basis "$DECISION" --project-dir "$PWD" --store-root "$STORE" --json
```

## 回退和复现

激活前失败保留原卡与原登记，只读核对差异。激活后停止新写，保存最新快照、增量、草稿和在途动作，核实当前租约并按交接协议撤权、封存和隔离。三方对照原基线、最新事实和兼容目标，完成独占交接且确认无损后才能启用兼容副本。禁止覆盖受保护登记、还原旧凭证或恢复双写。无法确认时保留新头只读，由 Manager 组织前向修复。

隔离复现使用独立临时 HOME 和测试锚点，覆盖中断、双进程竞争、错角色、旧凭证、在途动作和真实 CLI 续办。测试不证明其他账户、主机或非受控旧版本已停写。

```sh
.venv/bin/pytest -q tests/test_cli_state_r5_first.py tests/test_cli_task_r5_designer.py
```

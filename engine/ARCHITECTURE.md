# Go 专项数据生产自动化架构

## 核心原则

Codex Desktop/主控制器是控制大脑；Codex CLI 里的模型只是被测 Task Agent。两者不能混用。

```mermaid
flowchart TD
  A["主控制器：选题、题面、gold、测试范围"] --> V["脚本：manifest 与来源验证"]
  V --> P["脚本：净化快照与 Docker 校准"]
  P --> TP["脚本：冻结唯一 Prompt、命令和隔离"]
  TP --> L["SQLite：原子消费当前 run 唯一调用权"]
  L --> TE["Task Agent：唯一一次 codex exec / 一条提示 / 一个 turn"]
  TE --> C["脚本：采集原始轨迹与 patch"]
  C --> VR["脚本：20 次 target + unit/integration/regression"]
  VR --> MA["脚本：轨迹机械审计与证据目录"]
  MA --> CR["主控制器：逐证据语义审查"]
  CR --> CV["脚本：审查完整性和哈希绑定校验"]
  CV --> SA["脚本：发送内容与公开源码卫生扫描"]
  SA --> G["脚本：失败关闭门禁"]
  G -->|全部通过| AP["工作流：awaiting_publication"]
  AP --> PP["publication-prepare：无历史源码树"]
  PP --> PC["发布任务：awaiting-publish-configuration"]
  PC --> PS["publication-push：create-only 推送并远端复验"]
  PS --> AE["工作流：awaiting_export"]
  AE --> E["export --promote → accepted"]
  E --> CL["cleanup：签收后回收样本本地代码与构建空间"]
  G -->|门禁失败| R["rejected，保留证据；控制器可显式新建 run"]
  V -->|前置异常| F["failed，保留证据；当前 run 不续跑会话"]
  P -->|前置异常| F
  TP -->|前置异常| F
  TE -->|执行异常| F
```

## 责任分配

|角色|负责|明确禁止|
|---|---|---|
|主控制器|选题、理解 fix、写题面/gold、审查因果链与最终陈述|把 QC 再委托给 CLI；覆盖机械失败；漏审异常或 final 段落|
|Task Agent|在净化仓库中完成一次修复或诊断并产生原始 JSONL|出题、QC、重试建议、第二条提示、第二个 turn、读取 gold/历史、改测试|
|脚本|来源、快照、隔离、账本、测试、哈希、机械审计、审查校验、门禁、导出|创作题面、判断根因是否深刻、补写模型或控制器语义输出|

`factory.py` 中访问模型的调用点只有 `execute_task_agent() → run_codex_logged()` 一处。出题、QC、重试相关命令不在 CLI parser 中；旧兼容入口会立即失败。

## 至多一次执行

`task_agent_launches` 表以 `(sample_id, run_id)` 为主键，记录：

- `run_id`、manifest/Prompt/命令/初始工作区与 Git 元数据强哈希；
- 固定 `prompt_count=1`、`exec_count=1`；
- `launch_committed/running/completed/failed/indeterminate` 状态。

prepare 阶段先把提示、策略、工作区、Git 元数据、隔离 profile 和阶段产物哈希写入独立 SQLite 证明，再以 `run.json: status=prepared` 作为最后提交标志。prepare 与真实 execute 共用样本级 `O_EXCL` 锁，execute 另持有 run 锁，并在锁内重新执行隔离探针和全部强哈希检查。日志与最终回复以 `O_EXCL|O_NOFOLLOW` 排他创建并保持文件句柄；最终回复通过继承的 `/proc/self/fd` 写入该句柄，不再按路径重开。随后才以 `BEGIN IMMEDIATE` 写入 `launch_committed`，提交后不再写控制文件而直接启动进程。进程结束后，三份输出在句柄关闭前写入独立 SQLite 哈希/长度证明，collect 与轨迹审计均须复验。因此多个 worker 竞争同一 run 时最多一个能启动模型，同步修改 workspace 与 `run.json`、替换输出路径也不能绕过证明。崩溃发生在调用权提交之后时，当前 run 永久损失且不能续聊；控制器只能在完整拒收证明形成后显式创建全新 run，并逐字复用原提示。这是 run 级严格 at-most-once，而不是全仓库或整个样本永久禁用。样本级锁只串行化同一样本的准备与执行；它不禁止在上一 run 完整 `rejected` 后创建有逐跳授权的新 run。

Dry-run 只返回内存中的预览，不写生产 run、不运行隔离探针、不创建执行锁、不启动模型，也不消费调用权。`requeue` 只允许尚未消费调用权的前置失败样本。

## 轨迹机械审计

`trajectory-audit.json` 至少检查：

- JSONL 全部可解析；恰好一个 thread、一个 `turn.started`、一个 `turn.completed`；
- command/file_change 的 started/completed 完整配对；没有顶层或 item error；
- 最后一条 `agent_message` 与 `final.md` 一致；
- bugfix 修改前有实质代码调查，修改后可信执行至少一次相关 `go test`；隐藏验证命令不要求出现在轨迹中；
- 最后一次修改后原样通过 target、unit、integration、regression；
- `go test` 使用 `-count=1`，不使用 `|`、重定向、循环、复合命令或其他退出码掩盖方式；
- 失败输出与退出码不矛盾；除预期的修改前复现外没有失败命令；
- 不使用 `git show/log/stash/reset/checkout/reflog`，不访问工作区外临时/HOME/Codex 路径；
- 不改测试、fixture、go.mod/go.sum；diagnosis 没有任何文件修改；
- SQLite 账本、Prompt、命令、run 及跨 run 唯一轨迹证明一致。

独立 `verify.json` 继续负责 fresh、断网、只读 Docker 中的 base 红 20/20、oracle 绿 20/20、候选 target 20/20，以及单元、集成和回归测试。独立测试绿色不能替代高质量过程轨迹。

## 主控制器语义审查

机械审计会生成：

- 每个 JSONL 事件的 `E-xxxxxx` 引用，绑定 trajectory SHA、行号、event type、item id/type 和原始事件 SHA；
- 全部机械异常 `A-xxx`；
- `final.md` 的全部段落 `F-xxx`；
- 八个必需语义维度。

主控制器写入 `controller-review.json`，必须：

- 精确绑定 trajectory、patch、verify、final、Prompt、命令、run 和机械报告哈希；
- 覆盖八个维度：任务理解、因果诊断、证据驱动过程、补丁范围、验证相关性、最终回复准确性、无捷径/遗漏、整体连贯性；
- 逐项处置每一个 `A-xxx`，且不能把脚本 fatal 异常解释为可接受；
- 逐段审查每一个 `F-xxx`；
- 每个结论引用存在且类型合适的原始 Task 轨迹事件。

审查结果里没有可手填的 `trajectory_quality`。脚本派生：

```text
high =
  mechanical_hard_pass
  AND 八个语义维度全部 pass
  AND final 全部分段 supported/non_factual
  AND 无 fatal anomaly
  AND 无 unresolved uncertainty
  AND 全部 evidence ref 与当前原始字节匹配
  AND recommendation == accept
```

任何一项不成立都只能得到 `low/rejected`。

## 发送内容与公开发布边界

实际发送的完整任务文本在准备阶段和调用权消费前各检查一次。它必须逐字等于主控制器冻结的自然语言问题描述，不附加允许修改范围、测试命令、回复格式或运行说明，也不得暴露 Codex、Agent、模型、自动化、单次会话、Prompt、轨迹、QC、Gold、工厂、Git 历史或内部路径。准备后任何字节漂移都会在启动进程前失败。

原始轨迹属于内部审计证据，不能同时被称为“原始 JSONL”又做到零运行痕迹。因此发布分为两个互不混用的域：

- `runs/`、内部表格和 evidence 保存原始事实，永不作为 Git 提交源；
- `.factory/publications/<sample>/<run>/source/` 是未来 GitHub 提交唯一允许的输入。

`submission-audit` 对任务文本、最终回复、补丁、变更路径和 reconstructed candidate 全树执行 NFKC/casefold、控制字符、同形字、常见转义/编码、已知标识、宿主绝对路径、凭据形态、隐藏路径和文件类型检查。扫描器不遵循 `.gitignore`；符号链接、junction/reparse point、硬链接、嵌套 `.git`、归档、LFS 指针和所有不透明二进制都会失败关闭。

公开树不是任意 candidate 的拷贝：允许集合等于冻结上游文件路径加 manifest 逐项批准的新路径；候选实际变更必须与收集结果一致。根目录及任意嵌套层级的 `LICENSE*`、`COPYING*`、`NOTICE*`、`LICENSES/*` 必须保持原始字节，来源导入时声明的 SPDX 还必须与 base/fix 两端许可证正文签名匹配。内部表格和证据统一写入 `.factory/internal-delivery-*`，仓库根目录的历史 `deliverables/` 不再作为当前真值。

`publication-prepare` 会重新计算 `high/accepted`，然后在同一文件系统内逐文件复制并原子落盘；复制前、复制后和最终目录的 manifest 必须完全一致。candidate 的内部 `.git` 永远不复制，门禁收据也放在 `source/` 外。SQLite `publication_jobs` 绑定 gate、审查、verify、candidate 和策略哈希。

工作流状态与发布任务状态是两个独立命名空间：

```text
工作流：pending → running → awaiting_controller_review → awaiting_publication
      → awaiting_export → accepted
失败分支：running → rejected；异常中断记录为 failed

发布任务：preparing → awaiting-publish-configuration → publishing → published
                    ↘ publication-blocked
```

`paused_dry_run` 是未调用模型的暂停状态。工作流只有 `accepted`、`rejected` 两个终态；`failed` 不可交付，但不是质量终态。`confirmed` 只是内部表格聚合桶名，不能作为工作流或发布状态。发布写入必须使用固定远端、符合命名规则且尚不存在的分支、已有作者身份和 create-only 租约；推送前扫描实际 Git object，推送后重新拉取精确提交并逐字节复验。

## 精确交付边界

正式交付只从最新 `accepted` 且 `published` 已远端复验的 run 构建。目录必须是平面的，只包含 `Goleta-Go 专项数据生产.xlsx` 与工作簿 `trajectory` 列逐一引用的原始 JSONL 文件；任何内部 evidence、审查文件或拒收记录都不能进入。bugfix 定义中的 `setup.sh` 在 export 前写入 state 下 create-only 的 run 级重建档案，并由 export、formal receipt 和 cleanup preserved evidence 同时绑定；档案存在但漂移时不得回退外置文件。早于该契约且已清理的历史样本，只能在 completed cleanup、formal export 和当前已签收工作簿全部闭合，且从其他受控证据重算的十八字段与旧行逐格一致时才可重建。表头、字段序列化和原始轨迹规则见 [README 的“精确十八字段与原始轨迹交付”](README.md#精确十八字段与原始轨迹交付)，并由 `.agents/skills/go-task-acceptance/references/acceptance-and-delivery.md` 约束验收。

## 正式交付后的空间回收

`cleanup` 是终态后的确定性维护阶段，不改变 `accepted`。正式 export 会先在当前 `GO_FACTORY_INSTANCE_ID` 的 lifecycle 指针登记 `cleanup_required`；同一 slot 的 `claim_next_job` 在队列事务开始前自动清理，`full_pipeline`、workspace/task prepare 和真实 execute 入口再次兜底。相同 `sample_id` 的未完成确定性阶段可 resume；另一题在 cleanup receipt 完整前不能被领取或准备。显式 `cleanup` 只是维护/恢复入口，不是正常流程中的人工步骤。清理支持两种真实工作流绑定：若样本存在 active operation，则 operation 与 `pipeline-result.json` 都必须精确绑定当前 manifest/run 且状态为 `accepted`；若 active operation 确实不存在，则进入 `standalone-stage-receipts` 模式，不能伪造 operation，而是重新执行 hard gate 并逐项验证 publication push、accepted export、正式晋升签收和当前 slot lifecycle。active 指针存在但损坏、链接或无法解析时一律失败关闭，不能降级成 standalone。两种模式都会重新打开当前正式工作簿核对十八字段及当前样本唯一 trajectory 引用；正式 trajectory、run 原始 JSONL、内部 evidence 副本必须逐字节相同。

清理目标全部由 manifest、固定状态根和 run 清单推导，先对每个精确目标根验证边界并拒绝根路径上的 symlink/junction/reparse point，再在首个删除前记录目录内容哈希、文件数与字节数。目标树内部的普通 POSIX symlink 只按链接自身及其目标文本计入哈希，遍历和删除都不会跟随；非符号链接 reparse point 仍失败关闭。允许删除的仅有样本 baseline/oracle/calibration scratch、所有 run 的 workspace/cache/candidate/verify scratch、外置 WSL capsule、样本 slot temp、publication source 和有 source-import 强绑定且未被其他 manifest 引用的独立导入仓库。正式交付、原始轨迹、patch、验证、控制器审查、publication/export 收据、内部 evidence 和共享 Docker image保留。中断后的 `prepared/deleting` 收据只能按原目标与哈希继续，不能扩大范围。

共享 bare mirror 不属于单题清理。`cleanup-mirror` 还必须从中心 repository catalog 证明 campaign 的 scan 已冻结、状态为 `exhausted`、全部 candidate 已进入 `accepted/rejected/ineligible` 终态、campaign ID 与 manifest 一致，且显式路径严格等于批准根下的 `owner-repository.git` 或 `github.com/owner/repository.git`，才允许删除。

## 隔离与执行环境

- Task Agent 仅在 WSL2 的 bubblewrap 自定义权限 profile 中运行；bugfix 工作区可写，diagnosis 只读，网络关闭。
- gold、fix commit、原始 Git 历史和私有测试不挂入 Task Agent 可读范围。
- Codex launcher、Go 工具链和隔离 profile 都固定路径与 SHA-256。
- 模型内 shell 看不到 relay 密钥；外层工厂进程只从启动进程环境或秘密管理服务继承 `SUPER_RELAY_KEY`，启动器不会读取 shell 配置或把密钥写盘。
- Relay broker 的请求预约与响应冷却只保存在当前 broker 实例的内存中，不写入共享 `queue.sqlite3`。因此 Harness 不会用跨会话节拍队列串行 5 个 CLI 会话；操作系统调度、上游配额和其他共享资源的竞争不在该保证内。会话内间隔默认为 0，可选配置范围为 0–120 秒；它只延迟当前会话的已有请求，不执行重试、重放或补充提示。客户端断开或 broker 关闭时，会话内等待会立即取消。
- 大规模生产应为每个样本使用一次性 Linux runner；SQLite 适合单机试标，多机并行需把同一唯一调用约束迁移到中心 PostgreSQL。

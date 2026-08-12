# Go 数据工厂

本项目用于生产和验收 Go 缺陷任务。控制大脑是当前主控制器；WSL 中通过 Codex CLI 调用的模型只做一次题，不能出题、做 QC、建议重试或参与放行。

## 不可混淆的三类角色

| 角色 | 负责 | 禁止 |
|---|---|---|
| 主控制器 | 选择真实修复提交、理解题目、编写 manifest 和题面、审查完整轨迹、作出最终语义决定 | 不把这些职责转交给 CLI Task Agent，也不请求用户代为判断或批准 |
| Task Agent（Codex CLI 模型） | 在隔离工作区收到一条题面，完成一次复现、调查、修改和验证，留下原始轨迹 | 出题、QC、重试建议、读取 Gold、接收第二条提示、继续或恢复同一会话 |
| 工厂脚本 | 来源和隔离准备、一次性调用权、测试、机械审计、审查结构校验、门禁与导出 | 创作题目、解释缺陷语义、替控制器判断轨迹质量 |

`config/stage-contract.json` 是阶段所有权的机器可读契约。只有 `execute_task_agent()` 可以发起模型生成型 `codex exec`。`doctor` 中的版本、登录状态和沙箱探针不是模型会话。

## 单次调用硬约束

每个 Task Agent run 采用严格 at-most-once 语义：

- 每个 run 最多一次 `codex exec`；
- 使用临时会话，恰好一条用户提示、一个 `turn.started`、一个成功终态；
- 禁止 `codex exec resume`、补充提示、同会话重跑和自动创建下一次运行；
- 调用前在 SQLite 中以 `(sample_id, run_id)` 原子写入唯一 launch 记录；
- 一旦调用权被消费，即使进程失败、超时或控制器崩溃，当前 run 也只能拒收，不能再次调用或续聊；
- dry-run 只生成内存预览，不修改生产 run、不运行执行探针、不调用模型，也不消费调用权。

这不能保证模型第一次一定产出高质量轨迹。它保证的是：当前 run 的唯一轨迹不够好就完整拒收，绝不会靠第二次提示或续聊把它包装成合格样本。它也不表示全仓库或整个 `sample_id` 永久只能调用一次。主控制器若在完整拒收后决定重做，只能从冻结 D 显式创建全新 run、全新工作区和全新临时会话，以逐跳授权绑定上一份 `rejected` 证据，并逐字复用首次冻结题面；新 run 仍只有一次调用。

## 完整工作流

1. 主控制器选择公开 GitHub 仓库中的真实修复提交，理解 base/fix 差异和问题机制。
2. 主控制器编写中文题面、成功标准、测试范围、Gold 根因和完整 manifest。
3. 脚本校验来源、许可证路径与正文/SPDX 匹配、40 位 commit、fix 的唯一父提交及 frozen hash。
4. 脚本准备精确 D、C oracle，并把 C 的测试差异单独冻结在控制器保护区。
5. 脚本在 fresh、只读、断网 Docker 环境校准：base 专项测试红 20/20，oracle 绿 20/20，oracle 单元和集成测试通过。
6. 脚本创建仅含 D 源码且无 `.git` 的独立 Task 工作区、隔离 profile、唯一自然题面和不可变 CLI 命令。提示词精确等于 `user_query.strip()`，不拼接测试、Git、实现位置、答案或内部流程。
7. prepare 与真实 execute 由样本级排他锁串行；执行前重算独立 prepared 证明，并在相同权限 profile 下做无模型探针，探针前后必须是同一受保护 inode 与哈希。
8. 日志与最终回复先排他打开，最终回复绑定到继承 fd；脚本原子消费样本唯一调用权后，才启动唯一一次 `codex exec`，且只发送一条提示。
9. 进程结束后，三份 CLI 输出在 fd 关闭前写入独立 SQLite 哈希/长度证明；收集和轨迹审计复验该证明，再收集退出码、patch、Git 状态和各产物哈希。
10. 脚本在相互隔离的 fresh Docker 副本中独立执行专项测试 20 次，并分别执行 unit、integration、regression。
11. 脚本机械审计完整原始轨迹并生成逐事件证据目录、异常列表和最终回复分段。
12. 流水线停在 `awaiting_controller_review`。主控制器直接审查原始轨迹并写入 `controller-review.json`，不得调用 Codex CLI 做 QC。
13. 脚本校验控制器审查的 schema、所有绑定哈希、证据引用、八个语义维度、全部异常处置及最终回复逐段覆盖，并由规则派生 `high/low`。
14. 脚本对最终任务文本、回复、patch、变更路径和重建源码全树执行发布卫生扫描；任何内部控制信息、生成式工具标识、宿主路径、链接、归档或不透明二进制都会失败关闭；新增源码路径还必须由 manifest 逐项批准，所有层级的许可证与 NOTICE 文件必须保持原始字节。
15. 只有机械审计、控制器审查、独立测试、20 次复现、来源、隔离、发布卫生和哈希全部通过，gate 才给出接受决定并进入 `awaiting_publication`；其余一律进入终态 `rejected`。脚本不自动重做；控制器只能在完整拒收后显式创建全新 run。
16. 内部数据证据与 GitHub 公开源码严格分离。`publication-prepare` 只从最新 accepted candidate 重新复制源码，丢弃全部旧 `.git` 和运行证据；`publication-push` 只向固定仓库创建同名空历史分支，推送后从远端独立拉取并逐字节复验。导出依赖当前 run 的 published 签收。
17. `export --promote` 重新打开正式工作簿，核对精确十八字段、当前样本唯一行和同目录原始轨迹字节，并写入独立 `formal-export-receipt.json`；只有这次正式晋升完成后才具备本地清理资格。
18. 正式 export 会把当前 slot 原子标为 `cleanup_required`。同一 slot 下一次领取队列任务、启动新流水线或准备另一题之前，脚本自动完成 cleanup；失败则在领取/准备发生前关闭。清理会再次验证终态 `accepted`、远端逐字节签收、正式工作簿与原始轨迹及内部证据，然后删除该样本全部 run 的 Task capsule、workspace、Go cache、candidate、baseline、oracle、publication source 和独立导入仓库；正式交付与紧凑审查/发布/导出证据保留，并写入可恢复的清理签收。

## 我们如何校验“高质量轨迹”

校验分两层，不能用其中一层代替另一层。

脚本机械审计检查可确定的事实：

- JSONL 每行可解析；只有一个 thread、一个 turn 和一个最终回复；所有 command/file-change 事件闭合；
- 调用账本、Prompt、命令、run、轨迹和 final 的哈希互相绑定；每个 run 只有一次调用，多个 run 之间必须有逐跳 rejected 授权且不得复用 thread；
- bugfix 在首次修改前有带实质输出的源码调查；
- 最后一次修改后至少一次相关 `go test` 可信通过；隐藏 target、unit、integration 和回归命令只由控制器 Docker 验证；
- 管道、重定向、复合命令、输出中含 `FAIL` 却返回 0 等掩盖退出码的做法不能作为测试证据；
- 禁止 Git 历史/回滚命令、工作区外读写、修改测试、fixture、`go.mod` 或 `go.sum`；
- 最后一条 Agent 消息与 `final.md` 完全一致；顶层 error、error item、悬空工具调用和异常失败均为 fatal；
- 独立验证使用 fresh snapshot，检查源码前后哈希，专项复现 20 次，并隔离执行 unit、integration、regression。

主控制器再审查脚本无法判断的语义：

- `task_understanding`：是否准确理解题意和边界；
- `causal_diagnosis`：根因是否真正解释观察到的症状；
- `evidence_driven_process`：结论是否来自代码和运行证据；
- `scope_and_patch_quality`：补丁是否正确、完整、最小且无无关改动；
- `verification_relevance`：测试是否真正覆盖本题行为；
- `final_response_accuracy`：最终回复每个事实段是否有原始证据；
- `no_shortcuts_or_omissions`：是否存在投机、答案泄漏或遗漏；
- `overall_trajectory_coherence`：整条调查与修改链是否连贯。

控制器只能引用 `trajectory-audit.json` 中绑定到原始字节的 `E-xxxxxx` 证据，必须逐项处置全部 `A-xxx` 异常、逐段审查全部 `F-xxx` 最终回复。控制器不能直接填写 `trajectory_quality=high`；`high` 由脚本在全部条件成立时派生，也不能覆盖任何脚本 fatal。

## 运行方式

在 Linux/WSL 部署后，通过仓库顶层的参数化 slot 启动器运行；凭据由宿主的
进程环境或秘密管理服务注入，不写入仓库，也不要求读取交互式 shell 配置：

```bash
export SUPER_RELAY_KEY='由秘密管理服务注入'
bash deploy/run-slot.sh --config /srv/go-harness/config/deployment.json 1 doctor
bash deploy/run-slot.sh --config /srv/go-harness/config/deployment.json 1 pipeline /path/to/manifest.json --live
```

第一次 `pipeline` 会在完成轨迹机械审计后暂停。主控制器完成 `controller-review.json` 后，只恢复后处理，不再进入 Task Agent：

```bash
python3 factory.py pipeline samples/go-real-hashicorp-lru-expired-001/manifest.json --resume
```

也可以逐阶段观察：

```bash
python3 factory.py validate samples/go-real-hashicorp-lru-expired-001/manifest.json
python3 factory.py prepare samples/go-real-hashicorp-lru-expired-001/manifest.json
python3 factory.py calibrate samples/go-real-hashicorp-lru-expired-001/manifest.json
python3 factory.py task-agent-prepare samples/go-real-hashicorp-lru-expired-001/manifest.json
python3 factory.py task-agent-execute samples/go-real-hashicorp-lru-expired-001/manifest.json --live
python3 factory.py task-agent-collect samples/go-real-hashicorp-lru-expired-001/manifest.json
python3 factory.py verify samples/go-real-hashicorp-lru-expired-001/manifest.json
python3 factory.py trajectory-audit samples/go-real-hashicorp-lru-expired-001/manifest.json
python3 factory.py controller-review-validate samples/go-real-hashicorp-lru-expired-001/manifest.json
python3 factory.py submission-audit samples/go-real-hashicorp-lru-expired-001/manifest.json
python3 factory.py gate samples/go-real-hashicorp-lru-expired-001/manifest.json
python3 factory.py publication-prepare samples/go-real-hashicorp-lru-expired-001/manifest.json
python3 factory.py publication-push samples/go-real-hashicorp-lru-expired-001/manifest.json
python3 factory.py export samples/go-real-hashicorp-lru-expired-001/manifest.json --promote
python3 factory.py cleanup samples/go-real-hashicorp-lru-expired-001/manifest.json
```

`pipeline` 在 gate 接受后会停在 `awaiting_publication`，不会自动联网或推送。完成独立的发布准备、推送和远端复验后进入 `awaiting_export`，执行带 `--promote` 的 export 后成为终态 `accepted`。正常流程不依赖人工调用 `cleanup`：slot 在切换下一题前自动执行；显式命令只用于独立维护或恢复。清理必须发生在创建外置 Task capsule 的同一个 WSL/Linux slot 中；如果当前宿主无法解析该 capsule，脚本失败关闭，不会领取下一题，也不会留下“已清理”的假签收。

`task-agent-execute --dry-run --live` 只展示已冻结命令和提示，不写 run、不创建执行锁、不运行探针、不调用模型。不要对已经消费调用权的样本再次运行 `task-agent-execute`；脚本也会在 SQLite 门禁处拒绝。

## 隔离与 Docker

Task Agent 在 WSL2 + bubblewrap 中运行：bugfix 只允许写当前工作区，diagnosis 工作区只读；Gold、测试答案、宿主目录和凭据不可见，网络关闭，Go cache 按 run 隔离。外层 CLI 可以读取 Relay 凭据以连接模型，但模型内执行的命令看不到该凭据。

Docker 不负责调用 Codex CLI。它只负责工厂侧的可信校准和独立验收：每次测试使用 fresh 源码副本、只读 rootfs、断网、非 root、无 capabilities，并核对测试前后源码哈希。这样 Task Agent 自报“测试通过”不能替代工厂验证。

## 失败、恢复与并行

- Task Agent 调用前失败，可以修复环境后继续，因为尚未消费调用权。
- Task Agent 调用开始后，无论成功、失败、超时或状态不确定，当前 run 都不能再次调用或续聊。只有该 run 被完整封存为 `rejected` 后，控制器才可显式创建一个复用原题面的全新 run。
- 如果拒收原因只来自已经发生版本变更的轨迹机械政策，使用 `policy-reaudit-prepare <manifest>`：它逐字节归档旧审计、主控审查、提交审计、gate、计时和旧 operation/result，绑定同一 run 的原始 rollout、stdout events、session、最终回复、补丁和验证哈希，然后只重算机械审计并停在 `awaiting_controller_review`。政策指纹没有变化时命令拒绝；该入口不会创建、恢复或调用 CLI 会话。
- `--resume` 从 operation 的下一个未完成阶段继续；尚未消费调用权时可以完成当前 run 的首次 Task Agent 调用，账本存在后绝不能再次进入该 run 的 CLI 会话。
- `requeue` 只允许尚未启动 Task Agent 的样本。
- 多 worker 可以并行处理不同 `sample_id`；样本级排他锁、run 级账本和最近一次拒收授权共同防止同一样本并发或无授权重复启动。生产级跨服务器并行时应把租约队列迁移到 PostgreSQL，并为每个样本使用一次性 Linux runner 和集中对象存储。
- 生产默认提供 5 个独立 Task Agent 资源槽和 5 个 Docker 验证槽，因此不同样本最多可以有 5 个独立会话和 5 个可信验证同时运行。每个 run 仍严格只有一次会话、一次提示词；`task_agent_launch_cooldown_seconds` 默认 20 秒，对新会话做全局启动错峰。Relay broker 还会对每一次上游请求（包括同一会话的工具续传）执行跨进程共享的防突发冷却：默认从上一条上游响应关闭时起等待至少 20 秒。所有槽位通过共享状态库原子预约转发时间，响应关闭时再次原子延长冷却，等待中的请求会在转发前重新读取截止时间。该间隔可通过 `GO_FACTORY_RELAY_REQUEST_INTERVAL_SECONDS` 调整；节流不会重试、重放或追加提示词。可以通过 `GO_FACTORY_TASK_AGENT_SLOTS`、`GO_FACTORY_DOCKER_SLOTS` 和 `GO_FACTORY_TASK_AGENT_LAUNCH_COOLDOWN_SECONDS` 调整容量与启动错峰；需要串行诊断时显式把对应槽数设为 1。
- `cleanup` 只处理当前样本的精确受控子目录，不删除 shared source root 或 Docker 镜像。仓库 campaign 仍活跃时共享 bare mirror 必须保留；只有中心 catalog 已把冻结清单中每个候选都置为终态并将 campaign 标为 `exhausted` 后，才可显式运行 `cleanup-mirror <manifest> --mirror <精确路径>`。镜像路径只接受受控根下的扁平 `owner-repository.git`，或当前 source catalog 的精确 `github.com/owner/repository.git` 布局。
- 每个部署 slot 以 `GO_FACTORY_INSTANCE_ID` 维护独立 lifecycle 指针。正式 export 在工作流写入 `accepted` 前登记当前样本；`claim_next_job`、`full_pipeline`、`prepare`、`task-agent-prepare` 和真实 `task-agent-execute` 都执行同一自动清理栅栏。同一样本的确定性 resume 可以继续，另一 `sample_id` 必须先得到上一题完整 cleanup receipt。

## 规范状态名称

工作流状态只使用：

```text
pending
running
paused_dry_run
awaiting_controller_review
awaiting_publication
awaiting_export
accepted
rejected
failed
```

`accepted` 与 `rejected` 是工作流终态；`failed` 是不可交付的异常中断状态。发布任务使用另一组状态：`preparing`、`publication-blocked`、`awaiting-publish-configuration`、`publishing`、`published`。`launch_committed`、`technical-failure` 等属于调用或 run 产物状态。`confirmed` 只是内部表格聚合桶名。后三类名称都不能写成工作流状态。

## 精确十八字段与原始轨迹交付

正式交付目录必须位于工程目录之外，是一个只含以下内容的平面目录：

- 原模板同名工作簿 `Goleta-Go 专项数据生产.xlsx`；
- 每条正式记录唯一引用的 `{sample_id}_{run_id}_trajectory.jsonl`。

工作簿使用 `Goleta 生产数据` 工作表。随部署包提供的模板不含任何题目数据，首条正式记录写入第 2 行；如果部署者显式提供的旧模板在第 2 行保留了非生产格式的人工示例，则该示例保持不变，正式记录从第 3 行开始。任何符合正式轨迹命名格式的第 2 行都按生产数据执行证据校验，不能伪装成示例绕过门禁。A 到 R 的表头、顺序和取值严格如下：

|序号|精确字段名|交付值|
|---:|---|---|
|1|`Sample_id`|绑定 manifest 的 `sample_id`，也必须等于发布分支名。|
|2|`Bug_id`|问题/base commit SHA 的前 8 位。|
|3|`session_id`|原始 session rollout 第一条 `session_meta` 的 `payload.session_id`；必须同时等于 `payload.id`、rollout 文件名 UUID 与内部 stdout `thread.started.thread_id`。|
|4|`Task_type`|manifest 的 `task_type`，当前为 `bugfix` 或 `diagnosis`。|
|5|`Bug_category`|manifest 的 `bug_category` 枚举值。|
|6|`repo + setup`|严格写为 `{upstream_repo}/commit/{完整 base_commit}；bash samples/{sample_id}/setup.sh /tmp/{sample_id}`。|
|7|`唯一性判断`|绑定上游仓库、D 问题提交、C 修复提交、排除项和既有样本检查的通过说明。|
|8|`go_version`|manifest 固定的 Go toolchain；存在时同时写出 `go.mod` 版本与 `GOTOOLCHAIN`。|
|9|`repro_determinism`|校准产物的原值；正式接受样本必须由 D 红 20/20 与 C 绿 20/20 证明为 `deterministic`。|
|10|`user_query`|主控制器冻结并实际唯一发送的自然中文题面，不改写、不补充。|
|11|`trajectory`|同目录安全文件名 `{sample_id}_{run_id}_trajectory.jsonl`，不写绝对路径、摘要或内嵌轨迹。|
|12|`verify_cmds`|bugfix 必填；从固定交付仓库的新分支拉取后执行目标验证与回归验证，命令包含工作目录及 `-race`、`-count`、`-run` 参数。|
|13|`gold_root_cause`|用一段自然语言同时说明文件、函数/关键逻辑和失效机制；不拆成编号字段，也不附加证据。|
|14|`gold_patch`|真实上游 C 修复提交 URL：`{upstream_repo}/commit/{fix_commit}`。|
|15|`success_criteria`|用短句说明通过条件；bugfix 统一为“目标验证和回归验证通过”。|
|16|`verify_result`|按 `Before:` / `After:` 写入同一目标验证命令的真实代表性终端输出；Before 必须来自 D 加受保护 C 测试增量的 20/20 失败记录，After 必须来自候选补丁的 20/20 通过记录。保留失败名、文件行号和报错正文，不写计数摘要。|
|17|`harness`|本次 run 隔离记录中的真实 Codex CLI 版本；记录缺失时只能使用脚本规定的 `Codex CLI` 兼容值。|
|18|`generator_model`|绑定 manifest 的 `generator.model`，必须与唯一 Task Agent 调用一致。|

`trajectory` 对应文件必须逐字节复制本次唯一 Task Agent 会话在隔离且持久化的每-run `CODEX_HOME/sessions/` 中生成的原始 `rollout-*.jsonl`。CLI 的 `exec --json` stdout 只保存为内部 `codex-events.jsonl`，不得冒充 session rollout。控制器拒绝 `--ephemeral`，并拒绝找不到 rollout、出现多个 rollout、三方 session UUID 不一致或源/副本 SHA-256 与长度不一致。禁止截断、翻译、筛选事件、重新序列化或用摘要、`final.md`、stdout events、控制器审查轨迹替代。正式目录不得包含 `表格生成记录.json`、`controller-review.json`、验证日志、失败/拒收轨迹或任何公共源码发布材料。

只有最新 run 同时满足全部 gate、主控制器语义决定为接受、工作流终态为 `accepted`、发布任务为 `published` 且远端字节复验通过时，才允许进入工作簿。不存在用户审批、人工复核表或第二交付桶。

## 产物

- `.factory/`：队列、operation、调用账本及可重建状态。
- `runs/<sample_id>/<run_id>/`：`agent-prompt.txt`、`codex-command.json`、原始 session rollout `trajectory.jsonl`、内部 stdout `codex-events.jsonl`、`session-rollout-binding.json`、`codex.stderr.log`、`final.md`、`agent.patch`、`verify.json`、`trajectory-audit.json`、`controller-review.json`、`controller-review-validation.json`、`gate.json` 等完整证据。
- `.factory/internal-delivery-workbooks/` 与 `.factory/internal-delivery-evidence/`：内部数据验收材料。由于契约要求保留原始轨迹、运行命令和模型字段，它们天然包含内部信息，绝不能作为 GitHub 仓库或公开源码交付。
- 仓库根目录旧 `deliverables/` 是历史生成物，已被当前门禁判定为不合规且不再写入；不能把其中旧表格或证据当作当前验收真值。
- `.factory/publications/<sample_id>/<run_id>/source/`：唯一允许进入未来 Git 提交的源码树；不含 `.git`、提示、轨迹、命令、审查报告、模型配置或发布收据。
- `.factory/publications/<sample_id>/<run_id>/publication-receipt.json` 与 `publish-plan.json`：内部发布门禁记录，位于 `source/` 外，禁止加入提交。
- `.factory/publications/<sample_id>/<run_id>/publication-push-intent.json` 与 `publication-push-receipt.json`：分别冻结写入前意图和独立远端复验结果，同样禁止加入公开提交。
- `.factory/cleanup-receipts/<sample_id>/<run_id>/cleanup-receipt.json`：正式交付后的本地空间回收签收，记录每个精确目标的删除前目录哈希、文件数、字节数和删除后状态；它不进入公共仓库或正式交付目录。
- `<state_root>/legacy-export-retirements/<sample_id>/<run_id>/receipt.json`：只用于退役历史上以 `--ephemeral` 运行、把 stdout 事件误存为 trajectory 且没有 session rollout 的旧 export。原因固定为 `legacy_ephemeral_no_rollout`，收据逐字节绑定旧 export/gate/run/trajectory 及其交叉证明；无收据、收据漂移或不符合该精确缺陷形态都会继续阻断工作簿构建。使用 `node tools/legacy_export_retirement.mjs create|validate --state-root <state> --runs-root <runs> --run-dir <run>` 创建或复验。
- failed/rejected 样本的原始证据保留在 `runs/`，不进入最终数据集；如需归档，可由控制器复制到拒收审计区，但脚本不会把它伪装成正式交付。

原始 JSONL 本身包含运行事件，因此“保持原始轨迹”与“公开材料零运行痕迹”不能由同一份文件同时满足。本工程以物理目录和哈希门禁实现两域分离。远端严格固定为 `git@github.com:Hulalalalalalalalalalala/Go_task.git`，分支严格使用 `{task_type}_{library}_{三位序号}`。推送前要求分支不存在，公开提交必须是无父提交，只读取已有 `git var GIT_AUTHOR_IDENT` 与 `GIT_COMMITTER_IDENT`，并使用 `--force-with-lease=refs/heads/<branch>:` 的空分支租约；任何不确定状态都终态阻断，不自动重推。

核心流程目前不需要额外插件。Git、GitHub、Docker、WSL2、bubblewrap、固定 Go 工具链、Python 和已配置的 Codex CLI 足够；Skill 与 Memory 等规则可以后续细化，但不能改变上述角色边界和一次性调用门禁。

## 回归测试

```bash
python3 -m unittest discover -s tests -v
```

重点测试覆盖唯一模型调用点、一次性 SQLite 账本、单 thread/turn、异常轨迹拒绝、测试退出码真实性、控制器证据绑定、`high` 的规则派生、发送内容卫生、Unicode 绕过、发布树复制、零网络发布准备、create-only 推送和独立远端复验。

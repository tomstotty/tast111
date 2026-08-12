# 最终验收、发布与交付契约

## 1. 必须全部通过的门禁

### 身份与隔离

- 仓库、C、D、唯一父关系、许可证、排除清单和任务唯一性均已验证。
- Task Agent 工作区来自精确 D，不含 `.git`、上游历史、C 测试变化、金标、控制器代码或内部路径。
- D 原有测试在运行前后集合一致、内容哈希一致且保持只读。

### 单次运行

- run ID、临时会话 ID 和隔离工作区一一对应。
- 只有一次 `codex exec`、一次冻结提示、一次用户轮次；发送字节的 SHA-256 与出题清单一致。
- 不存在 resume、follow-up、追加提示、第二模型 QC 或共享会话。
- 原始 JSONL、stderr、最终回答、命令记录和候选补丁完整闭合并已哈希。

### 候选补丁

- 先对任务结束时的候选源码做内容身份和清单校验，再复制到验证区。
- 候选不能修改、新增或删除测试，不能包含 Git/控制器/金标/轨迹/提示/生产痕迹，也不能越出允许的产品源码范围。
- 补丁可干净应用到精确 D，应用后的树与被测树字节一致。

### 测试与复现

- 出题证据：D 加 C 测试差分连续 20 次红；C 加同一差分连续 20 次绿。
- 候选证据：候选加同一 C 测试差分连续 20 次绿。
- D 原有回归、候选相关单元测试、集成测试和仓库完整回归测试通过。
- 每次运行记录命令、工作目录、环境指纹、退出码、时间戳、日志哈希和目标结果；不得估算时间或补写结果。
- 测试必须运行真实测试入口，不能使用包装脚本伪造、屏蔽或改写退出状态。

### 语义审查

- 主控制器审查的 `recommendation` 为 `accept`，脚本派生轨迹质量为 `high`，且 `artifact_bindings` 与当前全部原始证据逐项一致。
- 每个质量标准和异常都有原始轨迹位置与 artifact 哈希。
- 机械门禁和语义审查任何一方拒绝，最终都不能接受。

## 2. 状态与恢复

- 工作流状态仅为 `pending`、`running`、`paused_dry_run`、`awaiting_controller_review`、`awaiting_publication`、`awaiting_export`、`accepted`、`rejected`、`failed`；只有 `accepted` 与 `rejected` 是工作流终态。
- 发布任务状态仅为 `preparing`、`publication-blocked`、`awaiting-publish-configuration`、`publishing`、`published`。`confirmed` 只是内部交付聚合桶，不是状态或审批结论。
- 状态只从磁盘记录读取，阶段变更使用原子写入并记录操作所有者、开始/结束时间和输入输出哈希。
- 允许确定性阶段从最后一个完整检查点继续，例如重新导出或重新验证未完成的发布树。
- 不允许恢复 Task Agent 会话、向其追加提示或复用失败 run 的工作区。
- 保留失败和中断 run 的原始证据，建立与新 run 的父子关系；不得覆盖、删除或混入最终交付。
- 同一样本重做时提示必须与原冻结字节完全相同。提示变化意味着新任务版本，必须重新出题和校准。

## 3. 洁净发布

- 发布树由接受的候选产品源码与批准的 C 测试差分构成。C 修改的既有测试使用 C 版本，C 新增的测试在此时加入。
- 只包含正常项目所需源码、测试、构建文件、许可证和普通项目文档。
- 不包含上游 `.git`、控制器代码、任务状态、金标、原始轨迹、内部验证日志、提示词文件、自动化说明或内部证据索引。
- 对源码、注释、文档、提交标题与正文、分支可见内容执行痕迹扫描；禁止出现生成式工具、Agent、模型、轨迹、提示工程或自动化生产身份。
- 使用配置中固定的目标仓库、命名和分支策略。发布前验证目标为空或处于允许状态，避免覆盖无关内容。
- 推送后从远端重新获取提交和文件树，核对提交 ID、路径集合和内容哈希；远端核验失败则把发布任务标为阻断，不进入 `awaiting_export`，也不生成交付。

## 4. 十八字段

交付工作簿固定名为 `Goleta-Go 专项数据生产.xlsx`，工作表固定为 `Goleta 生产数据`，保留模板第 2 行示例，正式记录从第 3 行开始。表格严格包含以下字段，字段名、大小写和顺序不得改变：

1. `Sample_id`：绑定 manifest 的 `sample_id`，并与发布分支名一致。
2. `Bug_id`：问题/base commit D 的完整 SHA 前 8 位。
3. `session_id`：原始轨迹第一条 `thread.started` 事件的真实 `thread_id`。
4. `Task_type`：manifest 的 `task_type` 枚举值。
5. `Bug_category`：manifest 的 `bug_category` 枚举值。
6. `repo + setup`：远端复验后的仓库、分支、提交，以及锁定该分支和提交后执行 `go test ./...` 的克隆命令。
7. `唯一性判断`：绑定上游仓库、D、C、排除项和既有样本检查的通过说明。
8. `go_version`：manifest 固定的 Go toolchain，并在存在时附带 `go.mod` 版本和 `GOTOOLCHAIN`。
9. `repro_determinism`：校准记录的原值；正式接受样本必须由 D 红 20/20、C 绿 20/20 证明为 `deterministic`。
10. `user_query`：主控制器冻结并实际唯一发送的自然中文题面原文。
11. `trajectory`：同目录安全文件名 `{sample_id}_{run_id}_trajectory.jsonl`；不含路径、哈希或内嵌轨迹。
12. `verify_cmds`：冻结的 target、unit、integration、regression 命令去重后按行排列。
13. `gold_root_cause`：manifest 中位置、符号、机制与证据的中文格式化内容。
14. `gold_patch`：真实上游 C 修复提交 URL：`{upstream_repo}/commit/{fix_commit}`，不能用候选补丁冒充。
15. `success_criteria`：manifest 的成功标准逐项按行排列。
16. `verify_result`：严格按 `Before:` / `After:` 写入同一目标验证命令的真实代表性终端输出。Before 来自 D 加受保护 C 测试差分的失败记录，After 来自候选补丁的通过记录；两者各自先经过 20/20 门禁，但单元格保留真实失败名、文件行号、报错和成功包输出，不改写为计数摘要或 `PASS`。
17. `harness`：本次 run 隔离记录中的真实 Codex CLI 版本；缺失时只使用规定兼容值 `Codex CLI`。
18. `generator_model`：绑定 manifest 的 `generator.model`，并与唯一 Task Agent 调用一致。

- 所有字段从已验证证据填充，不得猜测、留占位符或由 CLI 代写。
- `trajectory` 指向的文件必须与工作簿位于同一平面目录，且是唯一 Task Agent 会话 `trajectory.jsonl` 的逐字节副本；不得截断、翻译、筛选、重新序列化或用控制器审查记录替代。源文件与副本 SHA-256 必须相同，但哈希只进入内部生成记录，不写入单元格。
- 金标与内部证据是否进入交付，严格按既定字段契约和访问边界执行；不得把它们放入公共源码仓库。

## 5. 最终索引

- 交付前建立样本记录、表格行、轨迹文件、远端提交、验证报告和证据清单之间的一一映射。
- 校验所有相对路径可解析、所有哈希匹配、所有必需文件存在且没有额外失败样本。
- 最终接受索引只允许 `accepted`；任何 `rejected`、`failed`、`running` 或未知状态都会使整批交付失败关闭。
- 正式交付目录只允许工作簿和被工作簿引用的原始轨迹文件；`表格生成记录.json`、内部 evidence、验证日志、审查文件以及拒收轨迹均不得晋升。

## 6. 交付后本地清理

- 正式 export 必须为当前 `GO_FACTORY_INSTANCE_ID` 写入 `cleanup_required`。同一 slot 的队列领取、流水线启动、workspace/Task prepare 与真实 execute 都必须经过自动清理栅栏；另一 `sample_id` 在上一题 cleanup receipt 完整前不得继续，不得把显式人工命令作为正常流程依赖。
- 只有工作流终态为 `accepted`、远端 publication 签收为 `published` 且 `remote_verified=true`、正式 `export --promote` 收据完整时才能清理。普通内部 export、`awaiting_export`、`rejected`、`failed` 或缺失收据都必须失败关闭。
- 清理前重新打开当前正式工作簿，核对精确十八字段、当前样本与 `{sample_id}_{run_id}_trajectory.jsonl` 的唯一引用；正式、内部 evidence 与 run 原始 JSONL 必须逐字节一致。
- 删除范围只包括 manifest 和固定根目录可推导的样本专属代码与构建状态：所有 run 的 capsule/workspace/cache/candidate、baseline、oracle、校准/验证 scratch、publication source、slot temp，以及由冻结 source-import 证据绑定且未被其他 manifest 引用的独立导入仓库。
- 首个删除发生前必须验证所有目标均为受控根下的精确子目录，拒绝 symlink、junction、reparse point、越界、根目录本身、祖先/后代重叠和目标漂移；记录每个目录的删除前内容哈希、文件数、字节数和删除后不存在状态。
- 保留正式工作簿及其全部轨迹、当前原始轨迹、候选 patch、验证/轨迹审计/控制器审查/gate、publication/export 签收、内部 evidence 和 cleanup receipt。共享 Docker image 不清理。
- 共享 bare mirror 只有在中心 catalog 证明扫描范围冻结、campaign 为 `exhausted`、全部 candidate 终态且 campaign ID 匹配时，才能通过独立 `cleanup-mirror` 命令删除；普通单题 cleanup 永远不能删除它。

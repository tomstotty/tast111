# Go 专项数据生产工程

本仓库生产和验收「Go × Bugfix/问题排查」单轮 Task Agent 轨迹。

## 角色边界

- 主控制器负责：候选选择、理解修复提交、编写题面与 gold、审查轨迹，并作出最终 `accept`/`reject` 语义决定。用户不参与这些判断。
- Codex CLI 中配置的模型只充当 Task Agent：每个 run 最多一次模型生成型 `codex exec`、一个临时会话、一条用户提示、一个 turn。
- 脚本只负责确定性工作：来源证明、快照、隔离、调用账本、采集、20 次复现、单元/集成/回归测试、轨迹机械审计、控制器审查验证、门禁和导出。
- 不存在 CLI 出题、CLI QC、重试顾问、追问、补充提示、同会话重跑或自动新建 run。完整 `rejected` 后只有主控制器能显式创建逐字复用原题面的全新 run。

项目可以为版本、认证和沙箱能力执行不产生模型输出的探针；任何访问模型的 `codex exec` 都只能发生在 `execute_task_agent()`。

## 不可违反的规则

- `config/stage-contract.json` 是阶段所有权的唯一事实来源，owner 只能是 `script`、`controller` 或 `task_agent`。
- Task Agent 只看到不含 `.git` 的精确 D 源码；看不到 fix commit、C 新增或修改的测试、gold、manifest、来源证明或控制器文件。
- Task Agent 不得修改测试、fixture、依赖锁文件或工作区外文件，不得运行 Git 历史/回滚命令。
- Bugfix 轨迹必须有实质代码调查、源码修改证据，并在修改后可信运行至少一次相关 `go test`；隐藏的专项、单元和集成命令只由控制器在临时 Docker 副本中执行，不能要求它们出现在轨迹里。
- 测试命令不得附加管道、重定向、循环或复合命令来掩盖退出码。
- Diagnosis 全程只读且不得产生 `file_change`。
- 当前 run 的唯一调用权在模型进程启动前通过 SQLite 事务消费。无论成功、失败、超时还是状态不确定，该 run 都不得再次调用或续聊。这不是全仓库或整个 `sample_id` 生命周期的一次性禁用：只有上一 run 已形成完整 `rejected` 门禁证据时，主控制器才可显式创建一个全新 run；新 run 仍只能调用一次，并须逐字复用冻结题面。
- 原始 JSONL、stderr、final、patch 和验证记录不得补写、美化或删改。
- 脚本 fatal 检查不能被主控制器覆盖；主控制器只能进一步降级。
- 机械检查、20 次复现、单元/集成/回归、隔离/哈希门禁和主控制器审查全部通过后，gate 才能给出接受决定；还必须完成洁净发布、远端复验和 export，工作流才能进入终态 `accepted`。
- 前置或执行异常与门禁不通过都必须保留完整拒收证据，且不能进入数据集；没有第三方审批状态或自动重试出口。控制器显式重做时必须建立全新 run，并由逐跳授权绑定上一份 `rejected` 证据。

## 中文契约

除命令、路径、URL、代码标识符、JSON 固定字段、状态枚举和上游原名外，新生成的人类可读内容必须使用中文。历史原始证据保持原始字节。

## 固定工作流

1. 主控制器完成候选选择、题面与 manifest。
2. 脚本运行 `manifest-validate`、`workspace-prepare`、`calibrate`。
3. 脚本运行 `task-agent-prepare`，冻结唯一 Prompt、命令、隔离 profile 和工作区。
4. `task-agent-execute` 在账本中原子消费唯一调用权，然后执行唯一一次 `codex exec`。
5. 脚本运行 `task-agent-collect`、`verify`、`trajectory-audit`。
6. 流水线停在 `awaiting_controller_review`；主控制器读取原始轨迹和关联产物，写入 `controller-review.json`。
7. 脚本运行 `controller-review-validate`，校验全部语义维度、全部异常、final 全部分段和原始 JSONL 证据绑定，并派生 `high/low`。
8. `gate` 只对全部检查为真的样本给出接受决定；否则写入终态 `rejected`。
9. 接受决定先进入 `awaiting_publication`；脚本准备洁净源码树，显式推送并远端复验后进入 `awaiting_export`。
10. `export --promote` 只处理已经发布并复验的接受样本，生成精确十八字段及原始轨迹交付后写入终态 `accepted`；裸 `export` 在任何写入前失败关闭。
11. 正式 export 把当前 slot 标记为待清理；同一 slot 领取或准备下一题前自动运行 `cleanup`，无需用户操作。它重新验证 accepted、远端复验和正式晋升签收，再清除该样本专属源码、工作区与构建缓存；失败则禁止切题。正式交付和紧凑审查/发布/导出证据保留。共享仓库 mirror 只有 campaign 终态耗尽后才能由独立命令清理。

主控制器审查必须使用 `schemas/controller-review.schema.json`。不能直接填写 `trajectory_quality=high`；质量由脚本根据完整审查派生。

## 常用命令

```powershell
python factory.py validate samples\go-000001\manifest.json
python factory.py plan samples\go-000001\manifest.json
python factory.py pipeline samples\go-000001\manifest.json --live
# 主控制器写入 runs/<sample>/<run>/controller-review.json 后：
python factory.py controller-review-validate samples\go-000001\manifest.json
python factory.py pipeline samples\go-000001\manifest.json --resume
python factory.py export samples\go-000001\manifest.json --promote
python factory.py cleanup samples\go-000001\manifest.json
python -m unittest discover -s tests -v
```

`--resume` 从 operation 的下一个未完成阶段继续；若当前 run 的唯一调用权尚未消费，它可能完成首次 Task Agent 调用。一旦调用账本存在，它绝不会再次进入该 run 的模型执行。

## 状态词表

- 工作流状态只使用：`pending`、`running`、`paused_dry_run`、`awaiting_controller_review`、`awaiting_publication`、`awaiting_export`、`accepted`、`rejected`、`failed`。
- `accepted` 和 `rejected` 是工作流终态；`failed` 表示异常中断且不可交付，不是质量复核桶。
- 发布任务另有 `preparing`、`publication-blocked`、`awaiting-publish-configuration`、`publishing`、`published`，不得把它们写成工作流状态。
- `confirmed` 仅是内部交付聚合桶名，不是工作流状态，也不是额外审批结论。

## 正式交付契约

- 正式交付是一个平面目录，只含 `Goleta-Go 专项数据生产.xlsx` 和工作簿中每条接受记录所引用的原始 `*_trajectory.jsonl`；不得夹带内部审查、验证、失败或拒收材料。
- 工作簿工作表为 `Goleta 生产数据`，表头必须严格按以下顺序包含 18 列：`Sample_id`、`Bug_id`、`session_id`、`Task_type`、`Bug_category`、`repo + setup`、`唯一性判断`、`go_version`、`repro_determinism`、`user_query`、`trajectory`、`verify_cmds`、`gold_root_cause`、`gold_patch`、`success_criteria`、`verify_result`、`harness`、`generator_model`。
- `trajectory` 单元格只能保存同目录安全文件名 `{sample_id}_{run_id}_trajectory.jsonl`。该文件必须是本次唯一 CLI 会话 `trajectory.jsonl` 的原始字节副本；不得摘要化、翻译、截断、重新序列化或用审查轨迹代替。
- 只有同时 `accepted` 且远端 `published` 已复验的最新 run 可生成表格行。工作簿字段的精确取值规则以 [README 的“精确十八字段与原始轨迹交付”](README.md#精确十八字段与原始轨迹交付) 为准。

---
name: go-trajectory-review
description: 审查单次 Go 缺陷修复任务的原始执行轨迹，以证据绑定方式判断调查、复现、诊断、修改和验证是否构成高质量闭环。用于主控制器对唯一一次 CLI 会话作接受或拒绝判定；不调用第二个 CLI、不给重试建议，也不请求人工复核。
---

# Go 轨迹语义审查

## 核心边界

- 主控制器是唯一语义审查者，直接作出 `accept` 或 `reject`；schema 中名为 `recommendation` 的字段承载这一最终语义结论，不是供用户审批的建议，也不存在额外复核或待定状态。
- Task Agent 只负责在全新会话中执行唯一一次冻结提示。不要让 CLI 承担出题、轨迹 QC、重试建议、验收或发布。
- 审查只读取已经落盘的原始证据，不向原会话追加提示，不恢复会话，不调用第二个模型，也不改写轨迹。
- 确定性脚本可校验结构、哈希、事件计数和测试结果，但不能替代语义判断或覆盖拒绝结论。

## 审查流程

1. 完整阅读 [evidence-rubric.md](references/evidence-rubric.md)。
2. 固定输入快照：原始 JSONL、stderr、最终回答、候选补丁、命令记录、校准与验证日志、隔离审计、时间戳和所有内容哈希。
3. 先核对机械前提：一个新会话、一个用户提示、一个任务轮次、一次 CLI 调用；提示字节与冻结题面相同；事件正常闭合；无续写、恢复或追加提示。
4. 按轨迹时间顺序重建 Task Agent 实际看到、检查、修改和验证的内容，不用最终回答替代过程证据。
5. 审查调查与复现、因果诊断、补丁范围、验证质量和最终陈述。每项结论都绑定精确证据位置与对应文件哈希。
6. 对每个异常明确记录处置：为何致命，或为何有直接证据证明不影响结论。不得用“看起来合理”消解异常。
7. 输出唯一结论 `accept` 或 `reject`，并列出逐项证据。缺证、证据冲突、哈希不一致或无法闭环时一律拒绝。

## 重做边界

- 本技能不生成新提示、不提出追加问题，也不启动重做。
- 若主控制器在拒绝后决定重做，必须保留本次证据，重新从精确 D 物化干净工作区，创建全新临时会话，并逐字发送同一冻结提示一次。
- 禁止在旧会话中继续、修补上下文、追加提示或把审查结论透露给下一次 Task Agent。

## 输出契约

严格按照 `schemas/controller-review.schema.json` 写入 `controller-review.json`，不得创造兼容字段：

- `schema_version` 固定为 `1`；`sample_id`、`run_id` 与当前 run 一致；`reviewer_role` 固定为 `primary_controller`；`reviewed_at` 使用真实记录时间。
- `artifact_bindings` 完整填写 schema 要求的每个当前产物 SHA-256；不能用一个总清单哈希代替，也不能省略机械审计绑定。
- `dimensions` 恰好覆盖八个规定维度。每项只使用 `pass`/`fail`，写明中文 `summary`，并引用一个或多个 `E-xxxxxx`。
- `anomaly_dispositions` 逐一覆盖机械报告中的全部 `A-xxx`，只使用 `fatal`/`explained`，写明解释并绑定 `E-xxxxxx`。
- `final_segment_reviews` 逐一覆盖全部 `F-xxx`，只使用 `supported`/`unsupported`/`non_factual`，写明解释并绑定 `E-xxxxxx`。
- `uncertainties` 保存仍未解决的不确定性；`recommendation` 只使用 `accept` 或 `reject`，并承载主控制器最终语义结论。

不要写入 `decision`、`criteria`、`anomalies`、`final_claim_check`、`artifact_manifest_hash` 或用户批准字段；它们不属于当前 schema。

接受表示轨迹本身形成可信的工程闭环，不等同于最终交付通过；最终验收仍需独立运行全部确定性门禁。

# Windows v2 验收、发布与交付契约

## 五组客观硬门禁

1. 来源与唯一性：公开 C、唯一父 D、许可证、全局 C/D 去重、Windows compatibility 与
   冻结 assignment 哈希一致。
2. CLI 前输入：精确 `D + 公开复现测试 + Dockerfile`，不含金标和控制器资料；题面字节冻结。
3. 单次运行：一条题面、一个新 session、一次 CLI、一个 turn；原始 JSONL、stderr、最终
   回复和 patch 完整绑定，不续聊、不拼接。该门禁只验证客观身份与完整性，不评判轨迹质量。
4. 真实测试：D 红、C 绿、候选绿，以及 Docker build、D run 红、C/候选 run 绿。
5. 发布交付：缺陷公开树、分支 create-only、远端回读、十八字段、Dockerfile 和原始轨迹一致。

必要探索、失败后恢复、重复阅读、`git diff/status`、合理方案修正、工具次数和轨迹长度不属于
脚本硬门禁。脚本可提供客观事实摘要，但探索必要性、修复合理性和最终陈述一致性只由控制器
在 attention 审查点判断。

## 两次真实测试

每条验证命令只启动一次 `go test -json ... -count=2`。保留分类、工作目录、Windows/Go
版本、argv、退出码、原始 stdout/stderr、起止时间、Go JSON 完成事件与哈希。次数或终态
无法由真实事件证明时，不得声称 2/2。不得把配置、预期或循环次数当结果。

## 洁净发布

- 候选不得修改、新增或删除测试、`testdata`、fixture、依赖锁定文件或 Dockerfile。
- 发布树只由 D 的产品源码、D 原测试、批准的公开复现测试和根 Dockerfile 组成。
- 候选产品修复和 C 的产品源码只用于内部验收，绝不进入公开树。
- 只含正常源码、测试、构建文件、许可证和普通文档。
- 不含上游 `.git`、题面、轨迹、金标、状态、控制器文件、内部路径或生产脚本。
- 源码、注释、文档、提交标题/正文和作者信息不得出现生成工具身份或内部生产说明。
- 分支严格为 `{task_type}_{library}_{sequence:03d}`；已存在即失败，不覆盖、不强推。
- 推送后重新 fetch，核对远端提交、路径集合、内容哈希、作者与提交消息。

## 十八字段

字段名与顺序必须严格保持：`Sample_id`、`Bug_id`、`session_id`、`Task_type`、
`Bug_category`、`repo + setup`、`唯一性判断`、`go_version`、`repro_determinism`、
`user_query`、`trajectory`、`verify_cmds`、`gold_root_cause`、`gold_patch`、
`success_criteria`、`verify_result`、`harness`、`generator_model`。

- `Sample_id` 与分支名使用 `{task_type}_{library}_{sequence:03d}`；`Bug_id` 为 D 前 8 位。
- `session_id` 来自唯一原始 session；`user_query` 是实际逐字发送的唯一题面。
- `repo + setup` 写正式 Repo/分支/提交、Dockerfile 附件名、clone、docker build/run 命令。
- `verify_cmds` 包含 docker build/run，以及目标和必要回归的工作目录与 `-count=2`。
- `gold_patch` 是上游完整 C commit URL。
- `gold_root_cause` 是一句自然中文，完整包含问题文件/位置、函数或关键符号、失效机制。
- `success_criteria` 用简短自然语言写可验证的通过条件。
- `verify_result` 摘取真实 Before/After 代表终端输出，并如实写 D/C/候选实际 2 次结果。
- `trajectory` 只写同目录安全文件名；文件必须是唯一 session JSONL 的逐字节副本。
- `harness`、`generator_model` 按外部模板契约取值；不得由解题 CLI猜测或代写。

每套实例维护自己的工作簿、每题 Dockerfile 附件和轨迹平面目录。若最终需要总表，只能在四套产出终态后另做
只读汇总，不能让生产 worker 共同写一个文件。

## 清理与完成

只有远端回读、工作簿追加和轨迹复制均有不可变收据后才清理。删除目标必须是本实例根下
当前题的精确路径，并拒绝链接、重解析点、根目录和越界目标。保留正式交付及紧凑发布/
导出/清理收据；删除题目源码副本、验证副本、构建产物和临时目录。

完成状态是 `delivered`。reject/technical failure/assignment exhausted 都不是可交付结果，
也不能通过其他实例补写。

# New Workflow：Dockerfile + Bug Repo + Excel

## 1. 正式交付

每个接受样本交付三类内容：

1. `Goleta-Go 专项数据生产.xlsx`；
2. `{Sample_id}_Dockerfile` 附件；
3. Excel `repo + setup` 字段中的 Git Repo 链接。

Excel 同目录继续保存该样本唯一 Task Agent 会话的原始
`{Sample_id}_{run_id}_trajectory.jsonl`。Dockerfile 同时提交到 Git Repo 根目录；附件必须与
远端 Repo 中的 `Dockerfile` 逐字节一致。

## 2. Git Repo 内容

公开 Repo 是可独立复现问题的故障项目，不是 Task Agent 修复后的候选项目。发布树严格由以下
内容组成：

- 精确故障提交 D 的普通项目源码与原有测试；
- 从真实修复提交 C 冻结出的公开复现测试；
- 根目录 `Dockerfile`；
- 项目正常需要的构建文件、许可证与普通文档。

Repo 不得包含候选修复、上游 `.git` 历史、金标补丁、Prompt、Skills、Task Agent/模型信息、
JSONL、Excel、控制器、内部验证日志或生产脚本。每个接受样本仍使用全新的空历史分支
`{task_type}_{library}_{sequence:03d}`，只能创建，不能覆盖或强推改写。

## 3. 公开复现测试

复现测试不再隐藏。C 新增或修改的目标测试在任务开始前合入 D 的净副本，并进入中性单提交
基线；Task Agent 可以查看和运行它们，但不得修改、新增或删除任何测试、`testdata`、fixture、
依赖锁定文件或 Dockerfile。

冻结同一组测试和命令后必须证明：

- D + 公开复现测试：目标测试稳定失败；
- C + 同一公开复现测试：目标、单元、集成和回归测试稳定通过；
- Task Agent 候选修复 + 同一公开复现测试：目标、单元、集成和回归测试稳定通过。

当前 Windows v2 的真实重复门禁仍使用 `go test -count=2`；若以后恢复 20 次生产门禁，应只改
重复次数，不改变公开测试、故障发布树或证据绑定关系。

## 4. Dockerfile 契约

Dockerfile 由冻结题目和故障树确定性生成，至少满足：

- 使用由项目 `go.mod` 的 `go` 指令锁定的官方 Go 基础镜像版本；
- `WORKDIR /workspace` 并复制 Repo 内容，再到冻结测试工作目录执行 `go mod download`；
- 默认命令切换到冻结的测试工作目录并执行第一条 target 复现命令；
- 不包含凭据、SSH、本机绝对路径、控制器或生成工具痕迹。

发布前必须真实执行：

```text
docker build -t <sample-specific-tag> .
docker run --rm <sample-specific-tag>
```

构建必须返回 0；运行必须返回非 0，并与直接执行公开目标测试的失败证据一致。容器运行失败表示
BUG 被成功复现，不表示 Docker 构建失败。Docker 镜像验证使用样本专属临时标签，完成后删除。

## 5. Task Agent 与轨迹

Task Agent 在新的实例专属 `CODEX_HOME` 中运行一次新 session，只收到一次冻结题面。工作区是
“D + 公开复现测试 + Dockerfile”的中性单提交 Git 仓库，不含 C 的产品源码变化、金标、上游
历史或控制器材料。Task Agent 只能修改产品实现。

原始 rollout 必须从该实例 `CODEX_HOME/sessions` 逐字节复制；Skills、Apps、插件、MCP、项目规则、
控制器路径或共享 session 污染继续 fail closed。轨迹语义审查和一次调用约束不变。

## 6. 验收与发布顺序

```text
真实 C/D 取证
  -> 冻结公开复现测试和题面
  -> D 红 / C 绿校准
  -> 生成并验证 Dockerfile（build 成功、run 复现失败）
  -> 单次隔离 Task Agent
  -> 候选 + 同一公开测试通过
  -> 轨迹审查
  -> 发布 D + 公开测试 + Dockerfile
  -> 远端逐文件回读
  -> Excel + Dockerfile 附件 + 原始 JSONL 导出
  -> 受控清理
```

候选修复只用于内部质量判断和 Excel 的 `After:` 证据，绝不进入公开 Repo。上游 C 只用于
`gold_patch`、根因与金标验证，也绝不复制到公开 Repo。

## 7. Excel 十八字段适配

十八字段名称、顺序和工作簿结构保持不变：

- `repo + setup`：远端 Repo/分支/提交、clone、`docker build`、`docker run` 命令及 Dockerfile
  附件名；
- `repro_determinism`：由同一公开测试在 D 红、C 绿的真实证据产生；
- `trajectory`：同目录唯一原始 JSONL 文件名；
- `verify_cmds`：Docker build/run 命令，以及 target、unit、integration、regression Go 命令；
- `verify_result`：`Before:` 保存故障树的真实失败输出，`After:` 保存候选修复的真实通过输出；
- `gold_root_cause` 与 `gold_patch`：继续引用内部验证过的真实 C，不进入公开 Repo。

正式交付目录只允许累计工作簿、每个接受样本的 Dockerfile 附件，以及工作簿引用的原始轨迹。
失败样本、验证日志、候选 patch 和控制收据只留在内部证据区。

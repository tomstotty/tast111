---
name: go-repository-task-author
description: 为 Windows 原生 Go 生产清单预制真实缺陷候选，核验修复提交 C、唯一父提交 D、公开复现测试、Dockerfile、Windows 兼容性、真实两次校准、金标与自然中文题面。用于冻结 1000 题和仓库级静态分片，不运行解题 CLI。
---

# Windows Go 任务出题

完整阅读 [commit-and-test-delta.md](references/commit-and-test-delta.md)。本技能只在规划期使用；
只在离线规划或 maintenance 中使用；running heartbeat 直接消费冻结 assignment，不重新研究或
改写题目。

## 规划流程

1. 逐项确认 C 是公开真实 bugfix，D 是其唯一父提交；用源码与测试差分证明 D 的失效和
   C 的修复，不能只看提交标题。
2. 在 Windows 原生完成 clone、构建、复现和测试预筛。兼容性未知或依赖 WSL、Linux、
   bash、Docker、私有服务、必需 CGO 外部库的候选直接排除。
3. 精确保存 C 相对 D 新增或修改的测试差分，将其作为公开复现测试合入 D、C 和解题工作区；
   生成字节一致的根 Dockerfile。公开测试、`testdata`、依赖与 Dockerfile 都是保护路径。
4. 对 D+公开测试与 C+同一公开测试分别执行真实 `go test -json -count=2`，证明目标 2/2 红、
   金标 2/2 绿；Docker build 都成功，D 的默认 run 失败而 C 的默认 run 通过。
5. 编写约 300 字自然中文题面，只描述可观察行为、期望语义、兼容边界与关键输入；不透露
   Git 历史、测试、文件、符号、根因、算法、解法或内部生产信息。
6. 冻结题面字节、C/D、测试差分哈希、验证命令、根因、gold patch 与 Windows 证据，完成
   全局仓库/C/D/既有交付去重。
7. 完整研究一个仓库的合格 bugfix 后再切换仓库；同仓库全部任务静态分到同一实例。

冻结清单必须含 1000 个真实、可验证任务。四个实例运行时分别消费自己的完整 assignment，
不设 accepted 数量提前停止阈值；出题阶段不得预留动态抢题或跨实例补位机制。

本技能不调用解题 CLI，不审查轨迹，不发布分支，也不写正式交付。

---
name: go-data-factory-controller
description: 在独立 Windows 实例中按运行态/维护态续推真实 Go 缺陷任务。运行态冻结 Harness，由 worker 自动推进，只在 attention 时完成人工轨迹判断；维护态先读取上一轮问题总结，再修改、验证和封版。
---

# Go 数据生产主控制器

先完整阅读 [project-memory.md](references/project-memory.md)。每次 heartbeat 先读取本实例
`mode`、`status` 和 `attention`，再按状态选择下面唯一一条路径。

## 运行态

运行态冻结本实例的 Harness 发布内容：`app`、`bin`、实例配置、策略、Skill、Memory 和交付模板。
题目候选目录仍由解题 CLI 正常查看、修改、构建和测试；这些题目改动不属于 Harness 变更。

1. 对本实例执行一次 `wake`，随后读取一次 `status`。
2. 没有 attention 就结束本次回合。worker 会在后续唤醒继续确定性阶段或下一题。
3. 有 attention 时再完整读取 `go-trajectory-review` 及其引用，读取 attention 绑定的原始
   session JSONL、review bundle、候选 patch 和真实两次验证，只作一次 accept/reject。
4. 写入正式 decision，再 wake/status 本实例一次，然后结束。

运行中发现 Harness 或流程问题时，只记录证据和影响，保留到本轮总结，不在运行态改工程。
需要结束本轮时先执行 `stop` 登记 drain：空闲实例立即停止取题；已有题目继续到终态，若出现
attention 就照常完成本题判断。确认 `status.active_workflow_id` 为 `null` 后，编写包含 `overview`、
`observations`、`recommended_changes` 和证据引用的 JSON，再执行 `finish-run`。命令成功即进入
维护态，本回合结束。drain 是运行态中的收尾请求，不是第三种实例状态。

## 维护态

初次安装直接进入维护态；后续维护态一定绑定上一运行周期的总结。按以下顺序工作：

1. 读取 lifecycle 状态、上一轮总结和其证据引用，先确认本轮要解决的问题与边界。
2. 只加载与改动有关的专项 Skill：出题/assignment 用 `go-repository-task-author`，轨迹规则用
   `go-trajectory-review`，发布与字段用 `go-task-acceptance`。
3. 修改 Harness，并同步代码、测试、项目 Skill、project memory 和 `production_v2/MEMORY.md`；
   已部署实例通过 `update-v2-windows.ps1` 在维护态更新，运行数据和交付目录保持原位。
4. 运行与改动匹配的定向测试，再运行 Windows v2 完整回归、工作簿 Node 测试、部署测试和
   Skill 快速校验。
5. 复核问题总结中的每个修改项；完成后执行 `begin-run`，冻结新的 Harness 指纹并结束本回合。

下一次 heartbeat 才开始生产 wake，维护和生产不混在一次控制器回合中。

## 角色与规模

- worker 按冻结 assignment 自动完成源码准备、校准、一次 CLI、证据收集、真实两次验证、
  发布、十八字段交付和清理。
- 控制器只负责规划期的候选/题面判断、attention 的一次语义判断，以及运行周期结束后的问题
  总结和维护决策。
- 解题 CLI 每个 run 只收到一条冻结题面，使用一个新 session 和一个 turn。
- worker 在唯一 CLI 调用前先校验冻结的模型元数据和 Codex 原生补丁 canary；失败时不写调用
  claim、不创建 session，只留下环境问题供维护态处理。
- 同一代码独立部署四次；每套拥有自己的 assignment、状态、源码、缓存、交付和 lifecycle。
  每套完整消费自己的静态分片，不设 accepted 数量提前停止阈值。

## 稳定口径

- 文件状态机使用原子 JSON、不可变阶段收据和当前实例进程锁。
- 所有验证命令真实运行 2 次，交付只记录实际结果。
- 原始轨迹按字节交付；脚本验证调用与证据身份，轨迹质量由控制器按两项人工效率量表判断。
- 必要探索、相关代码阅读、失败复现、少量回看、合理修正和 `git diff/status` 都是正常工程过程。
- 接受后的发布、远端回读、字段生成和清理由 worker 自动完成。

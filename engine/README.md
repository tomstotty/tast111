# Go Harness

这是面向 Windows 的轻量 Go 缺陷任务生产工程。预先冻结任务并把同一套代码部署为四个独立
实例；每套实例由自己的 worker、heartbeat、assignment、状态和交付目录消费完整冻结分片。

## 两态工作方式

每个实例只有两种顶层状态：

```text
maintenance --begin-run--> running --finish-run(summary)--> maintenance
```

- `running`：冻结已部署 Harness 的代码、策略、Skill、Memory、launcher 和模板。worker 自动
  推进题目；候选仓库仍由 solver 正常修改。发现流程问题时先记录证据，不立即改工程。
- `maintenance`：先读取上一轮 run summary，再修改 Harness、运行测试、同步 Skill/Memory。
  `begin-run` 会冻结新指纹；切换完成后等下一次 heartbeat 才继续生产。

需要结束一轮生产时，`stop` 会登记 drain 请求：空闲实例立即停止取题，已有题目则继续到终态，
期间若到达 attention 仍由控制器完成本题判断。`status.active_workflow_id` 变为 `null` 后形成总结并
执行 `finish-run`，因此一题不会跨两个 Harness 版本。初次安装从 maintenance 开始。

## 自动推进

```text
preparing -> calibrating -> solver_execute -> checking -> attention
                                                   ├─ reject -> rejected
                                                   └─ accept -> publishing
                                                               -> exporting
                                                               -> cleaning
                                                               -> delivered
```

worker 完成全部确定性阶段。控制器被 heartbeat 唤醒后先读 mode/status：

1. running 下执行一次 wake/status；
2. 无 attention 就结束；
3. 有 attention 才读取原始轨迹、patch 和真实验证，按工具调用效率与思考效率两项量表作一次
   accept/reject，再 wake/status 后结束；
4. maintenance 下根据 run summary 完成针对性修改与回归，begin-run 后结束。

`mode` 是轻量管理命令；即使 assignment 或业务流水线暂时不可用，也能观察 lifecycle。
`status` 会分别返回 lifecycle 和 worker 状态。维护既有实例使用
`deploy/update-v2-windows.ps1` 更新应用文件，实例的 assignment、state、题目目录和交付保持原位。

轨迹脚本只绑定原始 JSONL、唯一 session/turn/prompt/invocation 和客观事实。必要探索、相关代码
阅读、失败复现、少量回看、合理修正及 `git diff/status` 由控制器结合任务难度判断。

## 任务与验证

- 离线清单冻结 1000 个真实 C/D 缺陷，并绑定许可证、历史排除项、Windows 预筛和仓库级分片。
- 解题工作区是 `D + 公开复现测试 + Dockerfile`；公开测试从任务开始即可查看，但属于保护路径。
- 同一实例复用仓库 bare mirror；出题预筛后先执行唯一 CLI，真实 D/C 两次校准仍在候选检查前完成。
- 提示词发送前本地验证正确的 Codex CLI、模型工具元数据和原生补丁入口，环境失败不消费调用。
- 每个实例使用独立的 `cli-profile/.codex`；Task Agent 不继承桌面 Codex 的 session、Skills、插件、MCP 或项目配置。solver 只从该目录采集原始 rollout，并对 Skills/共享 profile 泄漏 fail closed。
- 每条目标、单元、存在的集成入口和回归命令真实运行 2 次；Docker 额外证明 D 可复现、C 和候选可通过。
- 接受样本发布的是缺陷态 `D + 公开复现测试 + Dockerfile`，候选修复不进入公开仓库。
- 正式交付包含十八字段工作簿、每题 Dockerfile 附件和原始 session JSONL；完整契约见 [new_wf.md](../new_wf.md)。

## 入口

- [factory_v2.py](factory_v2.py)：单实例 CLI 与两态切换。
- [production_v2](production_v2)：assignment、文件状态机、worker、solver、验证、发布和交付。
- [deploy/install-v2-windows.ps1](deploy/install-v2-windows.ps1)：创建独立实例，初态为 maintenance。
- [deploy/update-v2-windows.ps1](deploy/update-v2-windows.ps1)：在 maintenance 中更新既有实例。
- [deploy/run-v2-windows.ps1](deploy/run-v2-windows.ps1)：doctor、mode、begin-run、finish-run、
  wake/status/decision 等实例动作。
- [.agents/skills](.agents/skills)：控制器、出题、轨迹判断和交付规则。

## 部署示例

```powershell
powershell -NoProfile -ExecutionPolicy Bypass `
  -File .\deploy\install-v2-windows.ps1 `
  -InstanceRoot 'D:\go-harness-01' `
  -InstanceId 'instance-01' `
  -PublicationRemote 'https://github.com/tomstotty/tast111.git' `
  -AssignmentFile 'D:\catalog\assignments\instance-01.json' `
  -DeliveryTemplate 'D:\templates\Goleta-Go 专项数据生产.xlsx' `
  -ArtifactToolNodeModules 'D:\runtime\node_modules'

& 'D:\go-harness-01\bin\run-v2-windows.ps1' -Action doctor
& 'D:\go-harness-01\bin\run-v2-windows.ps1' -Action mode
& 'D:\go-harness-01\bin\run-v2-windows.ps1' -Action begin-run
```

instance-02 至 instance-04 使用不同根目录、实例 ID、assignment 和交付目录。每个实例单独运行，
本实例 assignment 中所有题目终态后才报告 `assignment_exhausted`；最终需要总表时再对四套终态
产出做只读汇总。

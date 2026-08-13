# Windows 运行实现

`production_v2` 是单实例实现包。名称保留用于状态格式兼容；仓库内已没有旧控制器运行面。

## 顶层 lifecycle

- `lifecycle.py` 管理 maintenance/running、Harness 发布指纹和运行总结。
- 新实例从 maintenance 开始。
- running 下 worker 推进任务；app/bin/config/instance 指纹保持不变，题目 work/source 正常变化。
- 当前题终态后，控制器提供问题总结并 `finish-run`；维护完成后 `begin-run` 开启新 cycle。

## 模块

- `inventory.py` / `assignment.py`：离线 1000 题清单、历史排除与许可证策略、实例静态分片。
- `source.py` / `container.py`：核对 C/D 与公开复现测试差分，生成 solver、baseline、gold 和一致 Dockerfile。
- `runner.py` / `verification.py`：执行真实 `go test -json -count=2` 并保留证据。
- `solver.py`：一次 Windows Codex CLI 调用、claim 和原始 session 捕获。
- `rollout.py` / `trajectory.py`：原始轨迹协议与客观事实摘要。
- `workflow.py` / `worker.py`：可恢复文件状态机、自动阶段推进和 attention。
- `publication.py` / `delivery.py`：发布缺陷复现树并远端回读，交付十八字段、Dockerfile 附件与原始轨迹。

## worker 流程

```text
prepare -> solver -> calibrate -> check -> controller attention
       -> publish -> export -> clean -> next task
```

每个 tick 最多处理一道题。控制器不逐阶段调用模块，只通过实例 CLI 做 mode/status、wake、
decision 与两态转换。脚本完成客观工作；轨迹质量留在 attention 由控制器判断。
出题阶段已经完成 Windows 候选预筛；真实 D 红/C 绿和 Docker 校准在唯一 CLI 返回后、候选检查前执行。

## 实例目录

```text
instance-root/
  app/                 # 冻结的 Python、策略、Skill、Memory、builder
  bin/                 # 实例 launcher
  config/              # 正式模板
  assignment/          # 只读任务分片
  state/
    lifecycle/instance-mode.json
    lifecycle/cycles/<cycle>/run-summary.json
    workflows/<workflow>/state.json
  source/ work/ cache/ temp/
  delivery/
```

每套部署只读写自己的根目录。四份最终产出如需合并，在全部终态后另做只读汇总。

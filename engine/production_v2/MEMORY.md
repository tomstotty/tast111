# Windows 实例运行记忆

## 唤醒路由

1. 读取 controller Skill、实例 `mode`、`status` 和 `attention`。
2. `running`：Harness 保持冻结；执行一次 wake/status。有 attention 时加载轨迹 Skill，完成一次
   decision，再 wake/status。无 attention 直接结束。
3. `maintenance`：读取上一 cycle 的 run summary，按问题修改代码和规则，执行回归并同步
   Skill/Memory；begin-run 后结束，下一次 heartbeat 才做题。
4. 需要从 running 进入维护时先执行 stop：空闲时停止取题，已有题目继续到终态；确认
   active_workflow_id 为空后写问题总结，再 finish-run。drain 不增加第三种顶层状态。

## 状态事实

- `state/lifecycle/instance-mode.json`：顶层 maintenance/running、cycle、assignment SHA、Harness SHA。
- `state/lifecycle/cycles/<cycle>/run-summary.json`：进入维护前由控制器形成的问题与修改建议。
- `state/workflows/<id>/state.json` 与 `stages/*.json`：单题状态和阶段结果。
- CLI claim、session JSONL、验证日志、publication/delivery receipt：外部副作用事实。

## 稳定规则

- 四套实例独立部署、独立 assignment 和交付；同仓库只分给一个实例。
- 本实例完整冻结 assignment 是唯一生产边界；delivered 达到某个数量不会提前停止，只有全部题目
  进入终态才报告 `assignment_exhausted`。
- C 是真实修复，D 是 C 的唯一父；C 测试差分作为公开复现测试写入 D、C 和候选工作树。
- Task Agent 从开始就能查看公开复现测试和根 Dockerfile，但测试、`testdata`、依赖与 Dockerfile 都是保护路径。
- 热路径是 `preparing -> calibrating -> solver_execute -> checking`；D 红/C 绿和 Docker 校准必须在唯一 CLI 前完成。
- 同一实例在 `cache/repositories` 复用仓库 bare mirror，后续同仓库题只刷新冻结 C/D。
- 每个 run 一条题面、一次 CLI、一个新 session、一个 turn；原始轨迹逐字节交付。
- Task Agent 的 `CODEX_HOME`、`USERPROFILE`、`HOME`、`APPDATA` 和 `LOCALAPPDATA` 必须绑定实例专属 `cli-profile`；不继承控制器 session、Skills、插件或配置，轨迹发现共享 profile/Skills 即失败关闭。
- 唯一调用前由 solver 本地验证所选 Codex 启动链、模型目录和原生补丁入口；失败不产生 claim
  或 session，修复环境后由后续唤醒继续同一确定性阶段。
- 每条目标、单元、集成和回归命令真实运行 2 次，交付只写实际 2/2 证据。
- 脚本处理客观状态与验收；控制器处理候选/题面语义、attention 轨迹判断和周期维护总结。
- 轨迹审查按工具调用效率与思考效率分别评分；两项均为 4–5 才可接受。
- 接受后 worker 发布缺陷态 `D + 公开复现测试 + Dockerfile`，候选修复只作内部验收。
- 正式目录包含累计十八字段工作簿、每题 Dockerfile 附件和逐字节原始轨迹。

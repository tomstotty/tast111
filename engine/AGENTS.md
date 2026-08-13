# Go Harness 工程规则

本仓库维护 Windows 原生 Go 任务生产流程。开始工作时先确认实例 lifecycle，只按对应状态行动。

## running：生产与观察

- Harness 发布内容保持冻结。候选仓库由 solver 正常修改；Harness 代码、配置、Skill、Memory、
  launcher 和模板留到维护态处理。
- heartbeat 先读 controller Skill、mode/status/attention，然后对本实例做一次 wake/status。
- attention 出现时加载轨迹 Skill，读取绑定证据并作一次语义决定；随后再 wake/status 并结束。
- 流程问题记录证据、影响和涉及任务。结束运行周期前先安全停在题目终态，完成 run summary，
  再切换 maintenance。

## maintenance：总结、修改与封版

- 先读上一周期 run summary；初始安装则读当前维护目标。
- 根据修改领域加载出题、轨迹或验收 Skill，做与证据对应的最小改动。
- 同步生产代码、测试、四套项目 Skill、project memory 与 `production_v2/MEMORY.md`。
- 定向测试通过后，执行完整 Python v2、Node 工作簿、PowerShell 部署和 Skill 校验。
- `begin-run` 冻结新发布后结束；下一次唤醒才开始做题。

## 流程所有权

- worker 自动选择 assignment 中下一题并运行准备、校准、一次 solver、检查、发布、交付和清理。
- 控制器负责候选/题面语义、一次轨迹判断和运行周期总结；用户不进入逐题审批链。
- solver 每个 run 一条冻结题面、一个新 session、一个 turn、一次调用。
- 四套代码独立部署并分别维护 assignment、状态与交付；同仓库只出现在一份 assignment。

## 质量口径

- C/D、许可证、历史排除项和 Windows 预筛在 1000 题冻结阶段完成。
- D 原测试保留，C 测试差分只在校准、候选验证和接受后的公开树中使用。
- 每条目标、单元、集成和回归命令真实执行 2 次，日志、退出码、Go JSON 与交付字段一致。
- 轨迹脚本只输出客观事实；必要探索、相关阅读、失败复现、合理修正和 `git diff/status` 均按
  上下文理解。控制器按工具调用效率与思考效率两项量表作一次 accept/reject。
- worker 负责公开树卫生、create-only 发布、远端回读、十八字段和原始轨迹字节一致性。

除命令、路径、URL、代码标识符、JSON 固定字段和上游原名外，新生成的人类可读内容使用中文；
原始证据保留原字节。

# Go Harness 控制器持久规则

本文件只保存跨题稳定规则。当前仓库、提交、session、凭据、临时路径和某轮问题都由实例磁盘
状态承载。

## 两个实例状态

### running

- 当前 Harness 发布指纹冻结；题目候选工作区按任务正常变化。
- heartbeat 读取 mode/status 后做一次 wake。无 attention 就结束；有 attention 才加载轨迹
  Skill、做一次语义决定、再 wake/status 后结束。
- 流程问题只记录证据。要维护时执行 `stop` 让当前题自然收尾；active workflow 清空后形成
  run summary，再执行 `finish-run`。drain 只是 running 的收尾请求。

### maintenance

- 首次安装或上一轮总结完成后进入。
- 先读 run summary，再做针对性代码修改、测试和 Skill/Memory 同步。
- 已部署实例用 maintenance-only 更新脚本替换应用文件，assignment、state、题目和交付保持原位。
- 完整验证后执行 `begin-run` 冻结新版本并结束；下一次 heartbeat 才推进题目。

运行与维护不会在一个回合混合。`status` 始终只读；真正推进任务的命令只在 running 使用。

## 生产拓扑

- 预先冻结 1000 个 Windows 可运行的真实候选，按完整仓库静态分给四套独立实例。
- 四套实例分别维护 config、assignment、state、source、work、cache、temp、delivery 和 lifecycle，
  各自消费完整冻结 assignment；所有题目进入终态后才如实报告耗尽。
- 每个实例自己的 heartbeat 只唤醒本实例，没有跨实例调度路径。

## 题目和一次 CLI

- C 是公开真实修复提交，D 是 C 的唯一父提交；C 测试差分作为公开复现测试合入任务工作区。
- Task Agent 工作区是 `D + 公开复现测试 + Dockerfile`；公开测试和 Dockerfile 可见但受保护。
- 题面只描述行为与边界。每个 run 一条题面、一次 CLI、一个新 session、一个 turn。
- CLI 调用前写 claim；技术失败封存当前 attempt，后续恢复走显式新 attempt。
- claim 之前先做零模型请求的 Windows Codex 补丁 canary，并绑定 `apply_patch=freeform` 的模型
  元数据；失败属于环境问题，不消费题目的唯一调用。
- Task Agent 必须使用实例专属 `CODEX_HOME`；`USERPROFILE`、`HOME`、`APPDATA` 和
  `LOCALAPPDATA` 同步指向该隔离 profile，并关闭 Skills、Apps、插件、MCP 和项目规则继承。
- 正式轨迹是 session JSONL 的逐字节副本。
- 正式 rollout 若出现 `<skills_instructions>`、控制器 `CODEX_HOME` 或共享 session 路径，必须
  fail closed；受污染轨迹只能保全为失败证据，不得审查、接受或复用。

## 验证与轨迹判断

- 目标、单元、存在的集成入口和回归命令都实际使用 `go test -json -count=2`；并发题按需加
  `-race`，重复次数仍为 2。
- 脚本提供原始轨迹身份、哈希、唯一调用事实和客观事件摘要；保护路径与候选测试由独立验证
  阶段确认。
- 控制器在 attention 中分别给工具调用效率和思考效率打 1–5 分。两项均为 4 或 5 才可
  accept；必要探索、合理失败和少量回看按任务上下文判断，不按次数机械扣分。

## 发布与交付

- 接受样本创建新分支，发布缺陷态 `D + 公开复现测试 + Dockerfile` 并远端回读；候选不发布。
- 每套实例维护十八字段工作簿、每题 Dockerfile 附件和原始轨迹；需要总表时只读汇总。
- 发布与交付收据完整后，worker 清理当前题源码副本和构建临时内容，保留正式产出与紧凑收据。

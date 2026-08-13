# Go Harness 架构

## 独立实例

```text
冻结 1000 题 + 全局去重 + 仓库级分片
        ├── instance-01/{app,bin,assignment,state,source,work,cache,temp,delivery}
        ├── instance-02/{app,bin,assignment,state,source,work,cache,temp,delivery}
        ├── instance-03/{app,bin,assignment,state,source,work,cache,temp,delivery}
        └── instance-04/{app,bin,assignment,state,source,work,cache,temp,delivery}
```

四套实例运行相同结构，各自持有完整分片、状态和交付。仓库在冻结阶段只分给一个实例，因此
运行期无需共享任务队列或跨实例协调。

## 实例 lifecycle

`state/lifecycle/instance-mode.json` 是实例顶层状态：

```text
maintenance
  │  修改与回归完成，begin-run 冻结 Harness 指纹
  v
running
  │  worker 推进题目；流程问题只记录证据
  │  当前题终态 + run-summary.json，finish-run
  v
maintenance
```

运行指纹覆盖 `app`、`bin`、`config` 与 `instance.json`，assignment 另以自己的 SHA 绑定。
`source`、`work`、`cache`、`temp`、`delivery` 和 `state` 是运行数据，不进入 Harness 指纹。
每次任务推进前复核指纹；候选源码变化不会误报为 Harness 变化。

`finish-run` 与 worker 共用实例进程锁，并要求没有活动 workflow。它先写不可变运行总结，再
原子切换 maintenance。维护完成后的 `begin-run` 重新计算指纹并开启新 cycle。两个转换都只
改变状态，不在同一命令里继续做题。

`stop` 是 running 内的 drain 事件：worker 不再创建下一题，但会把已经存在的 workflow 推到
终态；attention 仍由控制器处理。它不进入 lifecycle 状态集合。`mode` 只读取实例身份和
lifecycle，因此业务 assignment 或 pipeline 故障不会遮住顶层状态。

## 单题状态机

```text
ready -> preparing -> solver_execute -> calibrating -> checking
      -> awaiting_controller_review
           ├─ reject -> rejected
           └─ accept -> publishing -> exporting -> cleaning -> delivered

solver 进程或传输失败 -> technical_failed -> 显式新 attempt（如获授权）
```

`preparing` 使用实例 `cache/repositories` 中按仓库复用的 bare mirror；同仓库后续题只刷新冻结
C/D。候选在出题阶段已经过 Windows 预筛，因此运行期先发送唯一题面，再在 `calibrating` 完成
真实 D/C 两次校准；校准与候选验证未通过时仍不得进入 attention 或交付。

`state.json` 原子更新，`stages/*.json` 保存不可变阶段结果。CLI claim 在启动前落盘。发布与交付
通过 intent、远端回读和 receipt 恢复。worker 每次 tick 最多处理一道题。

CLI claim 之前先以同一 Windows Codex 启动链执行无模型补丁 canary，并加载冻结的模型目录；
只有原生 `apply_patch` 工具可用时才发送唯一题面。环境失败由 worker 留在可恢复阶段。

## heartbeat 与大脑判断

```text
heartbeat -> mode/status
  ├─ running -> wake/status
  │              ├─ 无 attention -> 结束
  │              └─ 有 attention -> 人工轨迹判断 -> decision -> wake/status -> 结束
  └─ maintenance -> 读 run summary -> 修改/测试/同步 -> begin-run -> 结束
```

脚本承担状态恢复、唯一调用、客观证据、真实测试、发布和字段生成。控制器只承担候选/题面语义、
attention 的一次轨迹判断，以及运行周期结束后的问题总结与维护取舍。

## 测试与轨迹

每条验证命令使用一个 `go test -json -count=2` 进程；目标、单元、存在的集成入口和回归均以
原始 Go JSON、退出码和日志证明实际次数。并发题按任务需要加入 `-race`。

轨迹协议层绑定唯一 prompt/session/turn/invocation 和原始 JSONL 字节。控制器结合任务难度
评估必要探索、实现路径、最终陈述、工具调用效率和思考效率；两项效率均达到 4 或 5 且无
实质问题时才能接受。

## 发布与交付

接受样本创建 `{task_type}_{library}_{sequence:03d}` 分支并远端回读。每实例维护自己的十八字段
工作簿和原始轨迹目录。远端、字段和轨迹一致后，worker 清理本题源码副本和临时产物，保留
正式交付与紧凑收据。

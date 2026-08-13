---
name: go-task-acceptance
description: 约束 Windows v2 worker 在一次轨迹语义决定后自动完成确定性验收、真实两次测试、洁净 create-only 发布、十八字段与原始轨迹交付和安全清理。用于核对收口证据，不用于手工运行阶段或二次审批。
---

# Go 任务自动验收

完整阅读 [acceptance-and-delivery.md](references/acceptance-and-delivery.md)。验收、发布、导出和
清理由 worker 自动执行；控制器只通过 wake/status 观察状态，不能手工逐阶段操作。

本技能描述 running 中的自动收口。若收口暴露流程问题，保留失败收据并写入本轮问题总结；
进入 maintenance 后再修改验收代码或字段规则。

## 自动收口顺序

1. 绑定冻结 assignment、Windows compatibility、C/D、题面、唯一 CLI claim、原始 session、
   patch、客观轨迹事实摘要、语义 decision 与全部阶段收据。
2. 确认候选包含相关产品源码变更；D 中已有测试和 `testdata` 可作必要修改，但独立验证与
   发布对 C 修改的同路径使用冻结 C 版本覆盖。C 新增 hidden 不得由候选伪造或删除。
3. 复用校准收据并验证候选。目标、单元、存在的集成入口和回归均真实运行 2 次；每条命令
   一次 `go test -json -count=2`，并发题可加 `-race`。
4. 仅当控制器语义 accept、原始轨迹客观绑定成立且独立候选验收/真实测试全部通过时，构造
   洁净公开树、创建新分支并远端回读；否则由状态机封存，不能进入交付。
5. 从真实证据追加十八字段，逐字节复制唯一 session 原始 JSONL，并核验工作簿与轨迹哈希。
6. 发布和交付收据完整后，清理本实例当前题的源码、构建产物和临时目录；随后 worker 选择
   assignment 中下一题。

## 恢复边界

确定性阶段使用不可变 intent/receipt 和外部回读恢复。唯一 CLI claim 消费后绝不在原 run
重发。发布分支已存在、交付冲突、哈希漂移或路径越界均失败关闭，不能靠人工改文件绕过。

每套部署只操作自己的 state/source/work/cache/temp/delivery，不访问其他实例。不存在总控、
共享数据库、共享交付锁或跨实例等待。每套必须消费完整冻结 assignment；所有题目终态后才停。

初次 maintenance 完成 Windows Go、doctor 和单题 canary 全链路验证后，再执行 `begin-run`
进入正式生产周期。

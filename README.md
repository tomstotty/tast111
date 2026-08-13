# Go Harness

本仓库是 Windows 原生 Go 缺陷任务生产包。核心代码位于 `engine/`，同一版本可安装为四套
路径独立的实例；每套实例维护自己的任务分片、运行状态、源码工作区和正式交付。

## 目录

```text
engine/       Windows 控制面、文件状态机、worker、Skill、测试和部署脚本
templates/    18 字段空白交付模板
docs/         原始项目需求说明
```

旧控制器与 Linux slot 部署入口已退役。当前唯一安装入口为
`engine/deploy/install-v2-windows.ps1`。

## 实例工作方式

实例以 `maintenance` 安装。维护完成后执行 `begin-run`，冻结本实例 Harness 指纹并进入
`running`。running 中 worker 自动推进任务；流程问题先汇总，当前题终态后用
`finish-run --summary` 进入 maintenance，再针对问题修改和回归。

每个实例拥有自己的 heartbeat，不需要总控。控制器只在 attention 出现时读取原始轨迹和
验证证据，作一次语义决定；其余准备、一次 CLI、真实两次验证、发布、十八字段、原始轨迹
复制和清理由 worker 完成。

## 安装一套实例

```powershell
powershell -NoProfile -ExecutionPolicy Bypass `
  -File .\engine\deploy\install-v2-windows.ps1 `
  -InstanceRoot 'D:\go-harness-01' `
  -InstanceId 'instance-01' `
  -PublicationRemote 'https://github.com/tomstotty/tast111.git' `
  -AssignmentFile 'D:\catalog\assignments\instance-01.json' `
  -DeliveryTemplate '.\templates\Goleta-Go 专项数据生产.xlsx' `
  -ArtifactToolNodeModules 'D:\runtime\node_modules'

& 'D:\go-harness-01\bin\run-v2-windows.ps1' -Action doctor
& 'D:\go-harness-01\bin\run-v2-windows.ps1' -Action begin-run
```

对 instance-02 至 instance-04 选择不同根目录、实例 ID 和冻结 assignment。完整流程见
[`engine/README.md`](engine/README.md)。

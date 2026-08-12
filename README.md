# Go Harness

这是 Go 真实缺陷任务的可部署 Harness。它负责固定问题提交、隔离修复提交新增测试、
执行 20 次基线/候选/金标验证、采集单轮原始轨迹、执行机械与语义质量门禁、发布独立
任务分支，并生成 18 字段交付表。

Harness 源码仓库：

```text
git@github.com:Hulalalalalalalalalalala/go_harness.git
```

作业发布仓库在部署时传入，例如：

```text
git@github.com:Hulalalalalalalalalalala/Go_task.git
```

## 目录

```text
engine/       核心流水线、门禁、主控制/阶段技能、持久规则、Schema、工具和测试
deploy/       Linux/WSL 参数化安装与五槽位启动入口
templates/    不含生产数据的 18 字段空白工作簿
docs/         项目需求说明
```

原本看到的三个本机目录不会原样打包。`factory-controller` 是运行态，在服务器仓库外
重新创建；`Go_task` 是发布和交付数据域，只提取了空白模板；`go-data-factory` 则按
源码 allowlist 净化后放入 `engine/`。完整边界见 [PACKAGE-MANIFEST.md](PACKAGE-MANIFEST.md)。

## 部署

服务器先准备 Bash、Python 3、Git、Docker、bubblewrap、Codex CLI、Go、ripgrep、
Node.js、GitHub SSH 访问以及交付模板。安装器不会执行 `sudo`，也不会自动安装系统包。
当前模型兼容目录要求 `codex-cli 0.147.0` 及其已固定的 Linux 可执行文件 SHA-256；安装器会
在创建 runtime 前进行核验。

```bash
git clone git@github.com:Hulalalalalalalalalalala/go_harness.git /tmp/go_harness-bootstrap

/tmp/go_harness-bootstrap/deploy/install.sh \
  --install-root /opt/go_harness \
  --runtime-root /srv/go-harness-runtime \
  --delivery-root /srv/go-harness-delivery \
  --publication-remote git@github.com:Hulalalalalalalalalalala/Go_task.git \
  --delivery-template '/tmp/go_harness-bootstrap/templates/Goleta-Go 专项数据生产.xlsx' \
  --codex-bin /usr/local/bin/codex \
  --go-root /usr/local/go \
  --rg-bin /usr/bin/rg \
  --node-bin /usr/bin/node \
  --node-modules /opt/codex-node/node_modules
```

`--install-root`、`--runtime-root`、`--delivery-root` 和 `--publication-remote` 都由部署者
指定；`--slots` 默认 5。安装会先验证工具和路径、固定可执行文件 SHA、初始化共享中心
状态与五个独立工作根，再生成 `/srv/go-harness-runtime/bin/run-slot-01` 至 `05`。

待生产题目的 `manifest.json` 与 `setup.sh` 按样本目录放入
`/srv/go-harness-runtime/state/samples/<sample_id>/`。该目录由安装器固定给所有槽位，
Excel 导出会从这里复验 setup 与上游仓库、问题提交的绑定，不依赖 Harness 源码目录。

安装过程不启动任务、不调用模型。`SUPER_RELAY_KEY` 不写盘，只在真正启动 slot 时由外部
秘密管理服务注入：

```bash
# secret-manager 是占位名，请替换成服务器实际使用的秘密管理器。
secret-manager exec --env SUPER_RELAY_KEY -- \
  /srv/go-harness-runtime/bin/run-slot-01 worker --limit 1 --live
```

正式导出依赖 `@oai/artifact-tool`，因此生产部署应在第一次安装时正确提供
`--node-modules`；运行配置被绑定后不能在原 runtime 中补配。

部署参数、更新、安全边界和依赖说明见 [deploy/README.md](deploy/README.md)。核心流水线
命令与证据结构见 [engine/README.md](engine/README.md)。

# Linux 服务器部署

部署由三类位置组成：只读 Harness 代码目录、仓库外运行目录、正式交付目录。不要把本机的 `state`、`runs`、`sources`、`retired`、轨迹、数据库或生成的 `.env` 复制到服务器。

## 前置条件

安装脚本不会调用 `sudo` 或安装系统包。服务器必须预先提供：

- Bash、Python 3、Git、Docker、bubblewrap、`findmnt`、`flock`；
- Codex CLI、Go、ripgrep、Node.js；
- 可选但正式导出需要的 `@oai/artifact-tool` Node modules；
- 对 Harness 仓库和作业仓库可用的 GitHub SSH key 与 `known_hosts`；
- 一份干净的交付 Excel 模板。

当前模型兼容目录固定支持 `codex-cli 0.147.0`，Linux 可执行文件 SHA-256 为
`cb0a15567e9a60a5820d54b0f6ae86d504dc3805c1eab21a47f70e3eb7b73a40`。安装器会在创建
runtime 前同时核对版本和哈希，不接受 PATH 中的其他 Codex 包装器或版本。若 Codex 安装在
WSL 用户目录，应先 `source ~/.bashrc`，并通过 `--codex-bin` 显式传入实际 Linux launcher。

运行用户必须能直接执行 `docker version`。运行根、SQLite 状态库和 Task capsule 必须位于
Linux 本地文件系统，例如 WSL2 的 `/home` 所在 ext4；不能放在 9p、DrvFS、NTFS、NFS、
CIFS、FUSE、overlay 或 WSL 的 `/mnt` 下。安装和每次启动都会用 `findmnt` 检查运行根与
`state_root`，不满足时在创建/使用 SQLite WAL 前停止。

## 安装

在初始 checkout 中执行：

```bash
./deploy/install.sh \
  --install-root /opt/go_harness \
  --runtime-root /srv/go-harness-runtime \
  --delivery-root /srv/go-harness-delivery \
  --publication-remote git@github.com:Hulalalalalalalalalalala/Go_task.git \
  --delivery-template '/srv/go-harness-config/Goleta-Go 专项数据生产.xlsx' \
  --codex-bin /usr/local/bin/codex \
  --go-root /usr/local/go \
  --rg-bin /usr/bin/rg \
  --node-bin /usr/bin/node \
  --node-modules /opt/codex-node/node_modules
```

`--slots` 默认是 5，`--instance-id` 默认是 `go-harness-01`。如果 `--install-root` 不是执行脚本的 checkout，不存在时会从 `git@github.com:Hulalalalalalalalalalala/go_harness.git` clone；已有干净 checkout 会执行 fetch 后 `merge --ff-only`。可以用 `--harness-remote` 改写来源。

安装器会在运行目录中生成：

```text
/srv/go-harness-runtime/
├── .go-harness-runtime.json
├── config/
│   ├── deployment.json
│   ├── Goleta-Go 专项数据生产.xlsx
│   └── tools.env
├── control/
├── state/
│   └── samples/
├── runs/
├── sources/
├── task-capsules/
├── temp/
└── bin/
    ├── run-slot-01
    └── ... run-slot-05
```

每个待生产样本放在 `state/samples/<sample_id>/`，其中至少包含受控的
`manifest.json` 与 `setup.sh`。安装器通过 `GO_FACTORY_SAMPLE_DEFINITIONS_ROOT` 把这个仓库外
目录固定给五个 slot；正式导出只从该位置复验 setup，不回退读取 Harness checkout 中的
`samples/`。

这些文件和目录都属于服务器运行态，不提交回 Harness 仓库。运行 marker 逐字节绑定交付模板、
`deployment.json` 和 `tools.env` 的 SHA-256。使用同一模板和同一配置重复安装是幂等的；模板、
配置或工具绑定有任何漂移都会显式失败，不会静默覆盖。传入的 `--delivery-template` 会被原子
复制到上述受管配置目录，运行配置只引用稳定副本，因此安装完成后可以删除临时 bootstrap
checkout，不会让正式导出丢失模板。

正式生产必须在第一次安装时提供包含 `@oai/artifact-tool` 的 `--node-modules`。运行 marker
会绑定工具配置；如果首次遗漏，不能在原运行目录中直接补配，应改用一个新的空
`--runtime-root` 重新安装。

## 启动 slot

Relay key 只在启动进程时注入，例如由 systemd `LoadCredential`、容器 secret 或受限的外部环境文件提供。下列 `secret-manager` 只是接口示意，需替换成服务器实际使用的秘密管理器：

```bash
secret-manager exec --env SUPER_RELAY_KEY -- \
  /srv/go-harness-runtime/bin/run-slot-01 worker --limit 1 --live
```

启动器不会读取 `~/.bashrc`，不会保存、回显或转发 key 到任务工作区。不要把 key 写入 `tools.env`、`deployment.json`、仓库、命令历史或 systemd unit 正文。

每个 slot 有独立的 runs、workspace 和 temp 路径；control、仓库目录、交付目录以及容量/去重租约由五个 slot 共享。Relay 请求节拍只属于各自 CLI 会话的 broker，不写入共享 SQLite。单机五路可以使用当前 SQLite 中心状态。跨服务器并行不能共享 SQLite 文件，应先迁移为集中式租约数据库与对象存储。

## 五个控制会话

五个主控制会话都以 `/opt/go_harness/engine` 作为项目目录，使项目内的主控制、出题、
轨迹审查和验收 Skill 可被加载。部署器会创建五个相互隔离的启动器；启动后必须按控制规范
让每个会话始终使用一个不同的 slot，不能在会话中换 slot。会话身份由控制流程维护，不由
启动脚本识别：

```text
会话 1 -> /srv/go-harness-runtime/bin/run-slot-01
会话 2 -> /srv/go-harness-runtime/bin/run-slot-02
会话 3 -> /srv/go-harness-runtime/bin/run-slot-03
会话 4 -> /srv/go-harness-runtime/bin/run-slot-04
会话 5 -> /srv/go-harness-runtime/bin/run-slot-05
```

先把搜索得到的候选仓库登记到共享 catalog；登记操作不调用模型，也不领取仓库：

```bash
RUN=/srv/go-harness-runtime/bin
"$RUN/run-slot-01" repository-campaign register https://github.com/owner/repo1
"$RUN/run-slot-01" repository-campaign register https://github.com/owner/repo2
"$RUN/run-slot-01" repository-campaign register https://github.com/owner/repo3
"$RUN/run-slot-01" repository-campaign register https://github.com/owner/repo4
"$RUN/run-slot-01" repository-campaign register https://github.com/owner/repo5
```

登记入口会先读取 `engine/config/default.json` 的历史仓库与 owner 排除表；命中排除项时直接
记录为 `excluded`，不会进入任何 slot 的可领取队列。后续已完成仓库则由共享 catalog 的
`exhausted` 状态持续阻止复用。

登记至少五个可用仓库后，每个会话首先原子领取一个不同的仓库；租约文件自动写到
共享 control 下的 slot 专属文件，另一会话领取同一仓库会失败：

```bash
/srv/go-harness-runtime/bin/run-slot-01 repository-claim
```

`repository-claim` 和其他 `repository-campaign` 命令是纯本地控制操作，不需要
`SUPER_RELAY_KEY`；只有进入工厂任务命令时才检查 Relay key。

也可以显式指定已登记仓库：

```bash
/srv/go-harness-runtime/bin/run-slot-01 repository-claim \
  --repository https://github.com/owner/repository
```

后续 heartbeat、冻结候选清单、记录候选终态和完成 campaign 使用同一启动器的
`repository-campaign` 子入口。所有会话读取同一 repository catalog，因此仓库不会重复；
同一仓库的冻结候选由其唯一会话做完后才标记 exhausted。

每个 `run-slot-NN` 会对该 slot 的锁文件执行非阻塞 `flock`。同一个 slot 已有命令运行时，
第二个命令会立即失败；不同 slot 不互相阻塞。领取仓库后，启动器作为长命令的 supervisor，
在持有 slot 锁的同一进程树内定期续期仓库租约。heartbeat 不再另起一个 `run-slot`，因此
不会与自己的 slot 锁冲突；租约续期失败时会终止长命令并返回失败，避免失去仓库所有权后
继续产出。

`GO_FACTORY_DELIVERY_ROOT` 对五个 slot 是同一个目录。正式导出会先获取共享 `delivery`
资源租约，再重建同一份工作簿并逐字节晋升接受样本的原始轨迹，所以五路最终写入一个交付
文件夹，但不会并发改坏 Excel。主控制会话由 Codex 工作区分别打开；部署脚本只创建和绑定
槽位，不会擅自启动五次 Task Agent 模型请求。

## 检查与更新

安装过程中已依次执行部署 `preflight`、`init` 和 `status`，这些步骤不会调用模型。更新时应从
新建的独立 bootstrap checkout 运行同一条安装命令；安装器会检查目标 checkout 的本地修改、
远端和 fast-forward 条件。不要从 `--install-root` 本身执行更新：这种调用把当前 checkout 当作
指定版本使用，不会主动 fetch。

查看启动参数而不运行任务：

```bash
/opt/go_harness/deploy/run-slot.sh --help
```

# 打包边界

本仓库是可复现部署包，不是三份本机目录的镜像。

## 纳入

- `engine/`：当前 Go 任务生产引擎、配置契约、主控制器与三个阶段技能、持久规则、脚本、Schema、测试和 Git bundle 测试夹具。
- `deploy/`：参数化 Linux/WSL 部署、预检和五槽位启动入口。
- `templates/`：仅包含 18 字段空白交付模板。
- `docs/`：项目需求说明与部署文档。

引擎快照来自 `https://github.com/magnifya/go-data-factory.git` 的本地维护版本，
其基线提交为 `281ab061077b49c82781fbf85eae303f9f5946b4`；本仓库同时包含基线之后
尚未进入上游仓库、但已经用于当前 Harness 的维护改动。

## 排除

- 原 `factory-controller` 的 `state`、`runs`、`sources`、`workspaces`、`temp`、`retired`，以及本机 deployment 文件和硬编码 slot 启动器。
- 原 `Go_task/产出` 的已填写工作簿、原始轨迹及锁文件。
- 现有题目 manifest、候选记录、Gold、隐藏测试、上游源码 checkout、发布证据和历史失败记录。
- `.codex` 会话、Relay/GitHub 凭据、SSH 私钥、真实 `.env`、SQLite、日志、缓存与构建产物。

`factory-controller` 的干净运行目录由部署脚本在仓库外创建；`Go_task` 是发布目标，
通过部署参数 `--publication-remote` 指定，不作为 Harness 源码打包。

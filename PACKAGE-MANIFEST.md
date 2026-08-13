# 打包边界

## 正式源码

- 根目录 `.gitattributes`、`.gitignore`、`README.md` 与本清单
- `engine/factory_v2.py` 与 `engine/production_v2/`
- `engine/config/` 中的 Windows 运行、候选预筛、离线出题策略与 Codex 模型目录
- `engine/deploy/` 中的 Windows 安装器、实例 launcher 和部署测试
- `engine/tools/build_delivery_workbooks_v2.mjs`
- `engine/tests/test_production_v2*.py`、`engine/tests/test_factory_v2_management.py` 与 v2 工作簿测试
- `engine/.agents/skills/`、工程 README、ARCHITECTURE、AGENTS 和两份 Memory
- `templates/` 中不含生产数据的空白交付模板
- `docs/` 中的原始需求说明

## 运行数据

实例安装后在自己的根目录生成 assignment、state、source、work、cache、temp 和 delivery。
这些目录、会话文件、真实题目、隐藏测试、凭据、发布证据、已填写工作簿和轨迹不进入 Harness
源码仓库。

四套实例分别持有自己的运行数据和交付。需要合并时只读取四套终态产出，不在生产过程中
建立共享写入目录。

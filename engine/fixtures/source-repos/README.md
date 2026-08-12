# Fixture 仓库

这些合成仓库保存为 Git bundle，使基线/修复提交 ID 可以稳定复现，
同时避免嵌入失效的子模块链接。

需要时从本目录恢复：

```bash
git clone chunk-tail.bundle chunk-tail
git clone error-wrap.bundle error-wrap
```

或从引擎目录执行一次幂等恢复脚本：

```bash
bash fixtures/source-repos/restore.sh
```

恢复后的仓库包含样本 manifest 所引用的提交 ID。

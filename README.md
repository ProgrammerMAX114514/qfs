# qfs（QuickFileSync）

基于 BLAKE3 内容摘要的本地文件快速同步工具。以 `src` 为准，只传输缺失或内容不同的文件；默认只新增和覆盖，不删除目标端多余文件。

## 状态

项目正在实现中，完整用法、行为边界和测试命令将在功能完成后补充到这里。

## 规划中的入口

```text
qfs sync SRC DST [选项]
qfs hash ROOT --role src|dst [选项]
qfs plan SRC DST [--delete]
```

## 开发约定

- 仅使用项目 `.venv` 与 `uv`。
- 提交必须带 GPG 签名。
- 自动测试由用户运行，不代跑性能或大量写入测试。

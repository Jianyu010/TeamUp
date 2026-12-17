# 提交 PR 之后

[English](contributor-workflow.md)

1. 维护者先确认范围。外部 PR 的工作流可能显示 Awaiting approval，无需反复推送。若存在冲突，请先同步 main。
2. 获准后，草稿只运行静态检查。准备好后点击 Ready for review，启动测试。
3. 打开 Checks 中失败的任务，找到第一条错误，在本地复现，修复后推送到同一分支。新提交可能需要再次批准运行。
4. 外部 PR 需要维护者审核最新提交并添加 `ready`。新提交会使该批准失效。`pr/hold` 表示暂停合并。无需自行添加标签。

[返回贡献指南](../../CONTRIBUTING.zh-CN.md)

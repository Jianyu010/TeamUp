# 参与 TeamUp 开发

[English](CONTRIBUTING.md)

欢迎提交复现步骤、文档修正、测试或代码。先在 [议题列表](https://github.com/Jianyu010/TeamUp/issues) 搜索相似问题，可从 `good first issue` 或 `help wanted` 开始。请用准备提交 PR 的 GitHub 账号评论 `/claim`，等 GitHub 将议题分配给你后再开始。如果不再继续，请评论 `/unclaim`，方便其他人接手。大型功能请先讨论范围，接口变更需先与提供方和调用方达成一致。

阅读 [开发约定](AGENTS.md) 和 [开发协议](docs/protocols/README.md)。派生仓库，从最新的 main 创建分支。在仓库根目录使用 Python 3.12 和 uv 运行以下命令。

```sh
uv sync --frozen --all-packages
uv run --no-sync python -m scripts.ci.check
uv run --no-sync python -m scripts.ci.check --full
```

第二条命令检查代码风格、类型和依赖边界。第三条增加耗时较长的测试。另请运行相关平台的测试。提交前请检查智能体生成的改动，同步更新双语指南。

**单独重跑一个失败的测试**

在 PR 的 **Checks** 选项卡中打开失败的任务，展开测试步骤。在 pytest 的简短摘要中，复制 `FAILED` 后的节点 ID，去掉末尾的 ` - ` 和错误信息。例如，同步依赖后，在仓库根目录运行以下命令：

```sh
uv run --no-sync python -m pytest -q tests/scripts/ci/release_feed/test_catalog.py::test_version_comparison_follows_teamup_pep_440_subset
```

对于参数化测试，请保留方括号及其中的用例 ID（如 `[v1.2.3]`），并用引号括住整个节点 ID，这样就只会重跑该用例。

每个 PR 聚焦一个问题，正文用 `Refs #123` 关联真实议题，说明验证步骤和未测项。[了解 CI 流程](docs/ci/contributor-workflow.zh-CN.md)。请遵守[社区规范](CODE_OF_CONDUCT.md)，[私下报告漏洞](SECURITY.md)。

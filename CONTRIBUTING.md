# Contributing to TeamUp

[简体中文](CONTRIBUTING.zh-CN.md)

A reproduction, a clearer example or a regression test is a useful first contribution.
Search [open issues](https://github.com/Jianyu010/TeamUp/issues) for `good first issue` or `help wanted`.
Comment `/claim` from the GitHub account you will use to open the PR. Start work once GitHub lists you as the assignee. If you stop, comment `/unclaim` so someone else can take over.
Discuss larger features first. Agree on interface changes with providers and callers before implementation.

Read [AGENTS.md](AGENTS.md) and the [development protocol](docs/protocols/README.md).
Fork the repository and branch from current main. With Python 3.12 and uv, run these commands from the repository root.

```sh
uv sync --frozen --all-packages
uv run --no-sync python -m scripts.ci.check
uv run --no-sync python -m scripts.ci.check --full
```

The fast command checks style, types and import boundaries. The full command adds longer test suites. Run relevant platform checks separately.
Review agent-generated changes yourself and update both editions of bilingual guides.

**Rerun one failed test**

In the PR’s **Checks** tab, open the failed job and expand the test step. In pytest’s short summary, copy the node ID after `FAILED`, stopping before ` - ` and the error message. For example, run this from the repository root after syncing dependencies:

```sh
uv run --no-sync python -m pytest -q tests/scripts/ci/release_feed/test_catalog.py::test_version_comparison_follows_teamup_pep_440_subset
```

For a parametrized test, keep the case ID in brackets (such as `[v1.2.3]`) and quote the entire node ID to rerun only that case.

Keep each PR focused. Use `Refs #123` with a real issue number in the description and include test results and gaps.
Read [what happens after submission](docs/ci/contributor-workflow.md), follow our [conduct guidelines](CODE_OF_CONDUCT.md) and [report vulnerabilities privately](SECURITY.md).

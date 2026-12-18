# After you open a pull request

[简体中文](contributor-workflow.zh-CN.md)

1. A maintainer checks scope. Outside workflows may show **Awaiting approval**. Wait for triage and resolve any conflicts with main.
2. Once approved, drafts run static checks. Select **Ready for review** to start tests.
3. Open the failed job in **Checks**, reproduce its first error locally and push the fix to the same branch. New commits may need another workflow approval.
4. Small guide updates can merge automatically. Other changes require a maintainer to add `ready` after reviewing the latest revision. A new push invalidates that decision. `pr/hold` pauses merging. You do not need to apply labels yourself.

## When can I push a fix?

After a maintainer applies `ci/accepted`, push fixes to the same fork branch.
The bot can approve the initial CI run and up to seven more runs over seven
days. Keep the changed file set the same. If a fix needs another file,
explain why in the PR and ask for renewed acceptance. A hold, a sensitive
path, a large diff or a stale base can pause approval. If main has advanced,
sync your branch and push again before asking for final review.

## What can merge automatically?

Once a maintainer applies `ci/accepted`, a PR linked to an issue may merge
when all checks pass on current main and the AI review reports no findings.
This applies only to small Markdown changes in the root README and
CONTRIBUTING guides, the docs index, the module quickstart and tutorials
directly under `docs/tutorials/`. You can add or edit up to six files with
at most 200 added and deleted lines combined. Sensitive paths, renames,
file removals, code changes and other files require final maintainer review.

If the reviewer raises a concern, push a fix or explain your reasoning and
ask for manual review. If main moves, sync and push again. A missing review
or a merge freeze blocks automatic merging.

[Back to contributing](../../CONTRIBUTING.md)

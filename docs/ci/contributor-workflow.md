# After you open a pull request

[简体中文](contributor-workflow.zh-CN.md)

1. A maintainer checks scope. Outside workflows may show **Awaiting approval**. Wait for triage and resolve any conflicts with main.
2. Once approved, drafts run static checks. Select **Ready for review** to start tests.
3. Open the failed job in **Checks**, reproduce its first error locally and push the fix to the same branch. New commits may need another workflow approval.
4. A maintainer reviews the latest outside revision and adds `ready`. A new push invalidates that decision. `pr/hold` pauses merging. You do not need to apply labels yourself.

## When can I push a fix?

After a maintainer applies `ci/accepted`, push fixes to the same fork branch.
The bot can approve the initial CI run and up to seven more runs over seven
days. Keep the changed file set the same. If a fix needs another file,
explain why in the PR and ask for renewed acceptance. A hold, a sensitive
path, a large diff or a stale base can pause approval. If main has advanced,
sync your branch and push again before asking for final review.

After successful CI, an eligible public text patch may receive advisory AI
feedback. Review suggestions before using them. Fix issues or explain your
reasoning in the PR. `ci/accepted` does not authorize merging. A maintainer
still inspects the final revision and grants `ready`.

[Back to contributing](../../CONTRIBUTING.md)

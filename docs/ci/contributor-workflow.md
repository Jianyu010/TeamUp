# After you open a pull request

[简体中文](contributor-workflow.zh-CN.md)

1. A maintainer checks scope. Outside workflows may show **Awaiting approval**. Wait for triage and resolve any conflicts with main.
2. Once approved, drafts run static checks. Select **Ready for review** to start tests.
3. Open the failed job in **Checks**, reproduce its first error locally and push the fix to the same branch. New commits may need another workflow approval.
4. A maintainer reviews the latest outside revision and adds `ready`. A new push invalidates that decision. `pr/hold` pauses merging. You do not need to apply labels yourself.

[Back to contributing](../../CONTRIBUTING.md)

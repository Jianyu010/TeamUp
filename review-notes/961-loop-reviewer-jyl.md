# Loop Reviewer notes for #960 / pull request #961 (session JYL)

Reviewed commit: `c83263102c4e762f347d92f71f12258687f79c30` (pull request #961 into `experimental`, base `1db8fb563bc6ae3b2a8d5db739bef105d1e18199`).

Verdict: Agree, with three low-severity notes. Review: https://github.com/Jianyu010/TeamUp/pull/961#pullrequestreview-6554949943

I did not open the pull request and wrote none of #948, #955 or #962. I share the repository owner's GitHub account, so the review is a comment, not an approval.

## Runs

macOS 27.2.1 arm64, Python 3.13.13, pytest 9.2.0, own worktrees with `uv sync --frozen --all-packages`, temporary Servers, Clients and accounts only.

| Run | Result |
| --- | --- |
| `git merge-tree --write-tree 1db8fb56 c8326310` | `0fae4bf41d23c1b7e9d5b157948907c51bbedb5a`, computed before comparing with the task's figure |
| Merged tree against the head | differs in `docs/modules/leadership.md` and `tests/scripts/ci/test_doc_links.py` only, both `experimental`'s blobs |
| Merged tree against `experimental` | 53 files, +5792/-29 |
| `pytest -q tests/test_boundaries.py tests/contract tests/scripts/ci/test_doc_links.py` plus the three worker unit files, on the merged tree | 215 passed |
| `pytest -q` on the four worker integration files, on the merged tree | 23 passed |
| The same four files from a checkout path containing a space | 14 failed, 9 passed, `FileNotFoundError` from the fake CLI's shebang |
| NS-39 `test_hidden_room_leaks_nothing_to_unlisted_and_revoked_accounts` on the merged tree | passed in 25.9 s |
| The same NS-39 test at `204f2c38` (main before #962) | failed: `teamup_request_worker_access was rejected for its shape, not for the room` |
| New build on data written by the old build | same room, messages, task, roster, board version and members |
| Old build on data written by the new build | starts, old data intact, the new table row and `client.sock.workers.sqlite3` left alone |
| Client without a policy: `publish_worker_offer` | `unauthorized: Worker sharing is disabled` |
| Client without a policy: `worker_prompt`, `worker_answer`, `worker_share_prompt`, `worker_share_answer` | `unauthorized: Interactive worker approval is unavailable` |
| Client without a policy: a `[spawn:codex]` task | no participant after 3 s, two members, no workers database, no CLI turn |
| Client with a policy: a new `[spawn:codex]` task | one worker, reply `#3 FIRST …`; the earlier task stayed empty |
| Merge, `git revert -m 1`, merge `main` again | tree back to `experimental`'s, "Already up to date", worker module absent |
| Revert the revert, merge `main` again | tree `0fae4bf4…`, worker module present |

## Read only

- CI on the pull request at this head: 54 checks green; `1 · Protected Changes`, `3 · Review Findings`, `merge-gate`, `1 · Automation Limits`, `1 · Linked Issue` and `1 · PR Routing` had not reported when the review was written. The nightly run on `main` at this commit was still running.
- The worker launch path and the Server's offer routes.

## The three notes

1. The brief's counts are stale: 13 commits and 52 files (+5787, -27) against 15 and 53 (+5792, -29).
2. The no-policy refusal of the five worker IPC methods (`_coordinator.py:340-350`) has no test.
3. The worker integration tests need a checkout path without a space.

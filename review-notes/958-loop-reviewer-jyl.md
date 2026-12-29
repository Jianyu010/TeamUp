# Loop Reviewer notes for #956 / pull request #958 (session JYL)

Reviewed commit: `17c875b65162403c41f20a409bed382454b52003` (pull request #958 into `experimental`, base `0b2bbace58c55944994c1d2cd8f0d3f58466120e`).

Verdict: Agree. Review: https://github.com/Jianyu010/TeamUp/pull/958#pullrequestreview-6547628965

I wrote neither the fix nor the test. The fix and the review come from the same GitHub account; the test was written by haowenz001.

## Runs

macOS 27.2.1 arm64, Python 3.13.13, pytest 9.2.0, own worktree, `uv sync --frozen --all-packages`.

| Run | Result |
| --- | --- |
| `python -m pytest -q tests/scripts/ci/test_doc_links.py` at `17c875b6` | 2 passed |
| The same with `docs/modules/leadership.md` reverted to `0b2bbace` | 2 failed, one with `docs/modules/leadership.md:121: [authority](#authority-1) has no matching heading` |
| `python -m pytest -q tests/scripts/ci` at `17c875b6` | 1138 passed in 45 s |
| `python -m scripts.ci.deselected_tests` | passes; both new tests are collected under `tests/scripts` and `tests/scripts/ci` |
| `ruff check` and `ruff format --check` on the new file | clean |
| The two tests with `LC_ALL=C PYTHONUTF8=0` | 2 passed |
| The two tests from `tests/scripts/ci` as the working directory | 2 passed |
| The two tests with the document converted to CRLF | 2 passed |
| GitHub API rendering of the file at `17c875b6` | heading `id="user-content-authority"`, link `<a href="#authority">authority</a>`, no `#authority-1` |
| Anchors computed by the test against the ids GitHub renders | 19 = 19, no difference |

## Mutations of the document (scratch copy, never in the branch)

| # | Change to the fixed document | Result |
| --- | --- | --- |
| 1 | Link to another real section (`#roles`) | first test fails, as it should |
| 2 | Link removed | first test fails, as it should |
| 3 | Label reworded, target kept | first test fails (the label is pinned) |
| 4 | Another link broken (`#ranking-1`) | second test fails, names line 181 |
| 5 | "Authority" heading renamed, link not updated | second test fails, names line 121 |
| 6 | "Authority" heading renamed and link updated | first test fails; the link no longer leads to an Authority section |
| 7 | Second "Authority" heading appended | passes |
| 8 | Second "Authority" heading inserted before the first | passes |
| 9 | Second "Authority" heading appended, link points at `#authority-1` | second test passes (the `-1` suffix is understood), first test fails |
| 10 | CRLF line endings | passes |
| 11 | Link inside inline code | passes |
| 12 | Link inside a fenced block | passes |
| 13 | Heading inside a fenced block, linked from the body | second test fails, as it should |
| 14 | Heading inside an HTML comment, linked from the body | second test fails, as it should |
| 15 | Link inside an HTML comment | second test fails, although no reader sees the link |
| 16 | Link inside an indented code block | second test fails, although no reader sees the link |
| 17 | Link with a title | passes; the link is not checked |
| 18 | Reference-style link | passes; the link is not checked |
| 19 | Link split over two lines | passes; the link is not checked |
| 20 | Raw HTML anchor | passes; the link is not checked |
| 21 | Heading that contains a link | second test fails, although the link is correct |
| 22 | Setext heading, linked from the body | second test fails, although the link is correct |
| 23 | Percent-encoded fragment | passes |
| 24 | Upper-case fragment | both tests fail, as they should |
| 25 | Closing sequence of hashes on the heading | passes |
| 26 | Emphasis in the heading | passes |

Numbers 15 to 22 are the three low-severity notes in the review. None of them applies to the document as it stands.

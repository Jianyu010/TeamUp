# GitHub release feed implementation plan

## Goal

Publish independently verified Client and Server artifacts to the public release feed defined in the [CI contract](../../ci/contract.md).

## Implementation

1. Add unit tests for TeamUp's PEP 440 version subset, independent target selection, corrupt previous content, and an immutable version identity. Run `uv run --no-sync pytest -q tests/scripts/ci/release_feed` and capture the failures before implementation.
2. Add an HTTP system fixture for public releases and the Pages backing branch. Test absent or invalid assets, anonymous download and verification, non-forced branch conflicts, and preservation of existing dashboard files. Run `uv run --no-sync pytest -q tests/system/test_release_feed.py` before implementation.
3. Add `scripts/ci/release_feed/` for feed validation, release verification and the publisher CLI. Use the public `scripts.ci.results.DataBranch` writer so a conflicting writer reruns the merge against the current head.
4. Add a main-only dispatch workflow that calls the CLI for an already uploaded asset. Keep notes-only tag production independent. Re-run UTs, STs, `ruff check`, and `actionlint` before committing.

## Local verification

The Server bundle tests first reproduced two cases that would advance the feed incorrectly, a missing Server wheel and malformed CPython metadata. Both now leave the prior offer available. The credential-isolated HTTP fixture also verified the asset CDN redirect and a non-forced branch conflict with competing Client and Server writes.

The CI scripts and system suites passed 319 tests on macOS with CPython 3.13. Run `NO_PROXY='*' no_proxy='*' uv run --no-sync pytest -q tests/scripts/ci tests/system` to bypass the workstation proxy for loopback fixtures. The workflow passed `actionlint` and the code passed Ruff and feed module type checking.

The review follow-up separates the Pages deployment state from the `ci-data` branch in the fixture. The publish command now waits for an anonymous public response and retries a pending deployment on an identical request. The test suite also covers off-main tags, missing Client source identity, incomplete archives, the pilot Python target and version component bounds. The same CI scripts and system test command passed 329 tests. Validation also accepted the locally built Client pilot archive and a workspace-built TeamUp Server wheel wrapped in the expected bundle structure. Confirmation of the Pages build request against the live site is part of the first operator publication.

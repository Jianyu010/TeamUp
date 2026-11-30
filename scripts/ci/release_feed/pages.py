"""Reconcile the branch-backed GitHub Pages site with the verified feed."""

from __future__ import annotations

import time
import urllib.error
import urllib.request

from scripts.ci.gate import BudgetSpent, GitHub
from scripts.ci.release_feed.catalog import FEED_PATH, FeedError
from scripts.ci.results import DataBranch

PAGES_WAIT_SECONDS = 15 * 60
PAGES_POLL_SECONDS = 10


def _public_matches(url: str, expected: bytes, timeout: float) -> bool:
    request = urllib.request.Request(
        f"{url}?probe={time.monotonic_ns()}",
        headers={"Accept": "application/json", "Cache-Control": "no-cache"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return (
                response.geturl() == request.full_url
                and response.status == 200
                and response.read(len(expected) + 1) == expected
            )
    except urllib.error.HTTPError as exc:
        if exc.code not in {404, 429, 500, 502, 503, 504}:
            raise
        return False
    except (urllib.error.URLError, TimeoutError):
        return False


def ensure_public_feed(gh: GitHub, branch: DataBranch) -> None:
    """Request deployment if needed and verify Pages actually serves the branch's feed."""
    owner, name = gh.repo.split("/", 1)
    url = f"https://{owner.lower()}.github.io/{name}/{FEED_PATH}"
    prior_deadline = gh.deadline
    deadline = time.monotonic() + PAGES_WAIT_SECONDS
    if prior_deadline is not None:
        deadline = min(deadline, prior_deadline)
    gh.deadline = deadline
    build_requested = False
    try:
        while (remaining := deadline - time.monotonic()) > 0:
            expected = branch.read(FEED_PATH, branch.head())
            if not expected:
                raise FeedError("ci-data release feed is missing")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if _public_matches(url, expected, min(10, remaining)):
                # The ref may have changed while Pages was answering. Dashboard-only
                # commits are harmless because this comparison uses the feed blob.
                if branch.read(FEED_PATH, branch.head()) == expected:
                    return
                continue
            if not build_requested:
                try:
                    build = gh.call("POST", "/pages/builds")
                except urllib.error.HTTPError as exc:
                    raise FeedError(
                        f"ci-data updated, but Pages build request failed (HTTP {exc.code})"
                    ) from exc
                print(
                    f"release feed: GitHub Pages build requested ({build.get('status', 'unknown')})"
                )
                build_requested = True
                continue
            if (remaining := deadline - time.monotonic()) > 0:
                time.sleep(min(PAGES_POLL_SECONDS, remaining))
    except BudgetSpent:
        pass
    finally:
        gh.deadline = prior_deadline
    raise FeedError(
        "ci-data updated, but public GitHub Pages did not serve the current feed before the deadline"
    )

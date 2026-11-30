"""Publish a verified, public TeamUp release artifact to the release feed."""

from __future__ import annotations

import argparse
import http.client
import os
import sys

from scripts.ci.gate import GitHub
from scripts.ci.release_feed.catalog import MAC_ARCHITECTURES, PLATFORMS
from scripts.ci.release_feed.publish import publish_release


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True, help="published GitHub release tag")
    parser.add_argument("--product", required=True, choices=PLATFORMS)
    parser.add_argument("--architecture", required=True, choices=MAC_ARCHITECTURES)
    parser.add_argument(
        "--sha256", required=True, help="expected SHA-256 from the trusted build"
    )
    args = parser.parse_args(argv)
    try:
        gh = GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"])
        publish_release(
            gh,
            tag=args.tag,
            product=args.product,
            architecture=args.architecture,
            sha256=args.sha256,
        )
    except (ValueError, KeyError, TypeError, OSError, http.client.HTTPException) as exc:
        print(f"release feed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

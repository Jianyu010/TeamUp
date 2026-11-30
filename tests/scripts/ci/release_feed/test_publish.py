from __future__ import annotations

from unittest.mock import Mock

import pytest

from scripts.ci.gate import GitHub
from scripts.ci.release_feed.catalog import FeedError
from scripts.ci.release_feed.publish import publish_release

REPO = "Jianyu010/TeamUp"
DIGEST = "a" * 64
TAG = "v1.2.3"
ARTIFACT = "TeamUp-1.2.3-macos-arm64.zip"


@pytest.mark.parametrize(
    "assets, error",
    [
        ([], "expected one uploaded release asset"),
        (
            [{"name": "teamup-server-1.2.3-linux-arm64.tar.gz"}],
            "expected one uploaded release asset",
        ),
        (
            [{"name": ARTIFACT, "state": "starter", "digest": f"sha256:{DIGEST}"}],
            "state or digest",
        ),
        (
            [{"name": ARTIFACT, "state": "uploaded", "digest": f"sha256:{'b' * 64}"}],
            "state or digest",
        ),
        (
            [
                {
                    "name": ARTIFACT,
                    "state": "uploaded",
                    "digest": f"sha256:{DIGEST}",
                    "size": 123,
                }
            ],
            "URL or size",
        ),
    ],
)
def test_missing_or_invalid_asset_cannot_reach_branch_writer(assets, error):
    github = Mock(spec=GitHub)
    github.repo = REPO
    github.call.return_value = {
        "id": 123,
        "draft": False,
        "prerelease": False,
        "tag_name": TAG,
        "html_url": f"https://github.com/{REPO}/releases/tag/{TAG}",
    }
    github.pages.return_value = assets

    with pytest.raises(FeedError, match=error):
        publish_release(
            github, tag=TAG, product="client", architecture="arm64", sha256=DIGEST
        )

    github.call.assert_called_once_with("GET", f"/releases/tags/{TAG}")
    github.pages.assert_called_once_with("/releases/123/assets")

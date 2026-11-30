from __future__ import annotations

import json
from dataclasses import replace

import pytest

from scripts.ci.release_feed.catalog import Asset, FeedError, merge_feed, version_key

REPO = "Jianyu010/TeamUp"


def asset(version: str, *, product: str = "client", arch: str = "arm64") -> Asset:
    release = f"https://github.com/{REPO}/releases"
    if product == "client":
        platform = "macos"
        filename = f"TeamUp-{version}-macos-{'arm64' if arch == 'arm64' else 'x64'}.zip"
    else:
        platform = "linux"
        filename = f"teamup-server-{version}-linux-{arch}.tar.gz"
    return Asset(
        version=version,
        commit="a" * 40,
        platform=platform,
        architecture=arch,
        url=f"{release}/download/v{version}/{filename}",
        sha256="b" * 64,
        size_bytes=123,
        release_notes_url=f"{release}/tag/v{version}",
    )


def test_version_comparison_follows_teamup_pep_440_subset():
    versions = ["1.10.0", "1.10.0.dev10", "1.10.0.dev2", "2.0.0.dev1", "1.9.1"]
    assert sorted(versions, key=version_key) == [
        "1.9.1",
        "1.10.0.dev2",
        "1.10.0.dev10",
        "1.10.0",
        "2.0.0.dev1",
    ]


@pytest.mark.parametrize(
    "invalid",
    ["v1.2.3", "1.2", "1.2.03", "1.2.3.dev0", "1.2.3+local", "1.2.3rc1", "1.2.3\n"],
)
def test_rejects_versions_outside_teamup_version_contract(invalid):
    with pytest.raises(FeedError):
        version_key(invalid)


def test_selects_by_channel_product_and_target_without_regression():
    previous = merge_feed(b"", REPO, "client", asset("1.2.3"))
    x64 = merge_feed(previous, REPO, "client", asset("1.2.2", arch="x86_64"))
    server = merge_feed(x64, REPO, "server", asset("1.2.4", product="server"))
    development = merge_feed(server, REPO, "client", asset("1.2.4.dev2"))
    current = merge_feed(development, REPO, "client", asset("1.2.4.dev10"))
    assert merge_feed(current, REPO, "client", asset("1.2.4.dev9")) == current
    assert merge_feed(current, REPO, "client", asset("1.2.3")) == current
    assert merge_feed(current, REPO, "client", asset("1.2.2")) == current
    feed = json.loads(current)
    assert feed["schema_version"] == 1
    channels = feed["channels"]
    assert [
        (item["architecture"], item["version"]) for item in channels["stable"]["client"]
    ] == [("arm64", "1.2.3"), ("x86_64", "1.2.2")]
    assert [item["version"] for item in channels["stable"]["server"]] == ["1.2.4"]
    assert [item["version"] for item in channels["development"]["client"]] == [
        "1.2.4.dev10"
    ]
    assert channels["development"]["server"] == []


def test_rejects_wrong_product_and_conflicting_same_version():
    original = asset("1.2.3")
    current = merge_feed(b"", REPO, "client", original)
    assert merge_feed(current, REPO, "client", original) == current
    with pytest.raises(FeedError, match="identity"):
        merge_feed(current, REPO, "client", replace(original, sha256="c" * 64))
    with pytest.raises(FeedError, match="target"):
        merge_feed(current, REPO, "server", original)


@pytest.mark.parametrize("invalid", [b"{", b"null", b"{}", b'{"schema_version": 2}'])
def test_rejects_corrupt_prior_feed(invalid):
    with pytest.raises(FeedError, match="prior feed"):
        merge_feed(invalid, REPO, "client", asset("1.2.3"))


def test_rejects_incomplete_or_untrusted_artifact_identity():
    valid = asset("1.2.3")
    for invalid in (
        replace(valid, commit="main"),
        replace(valid, size_bytes=True),
        replace(valid, size_bytes=0),
        replace(valid, url="https://other.example/a.zip"),
        replace(valid, url=f"{valid.url}?download=1"),
        replace(valid, release_notes_url=valid.url),
    ):
        with pytest.raises(FeedError):
            merge_feed(b"", REPO, "client", invalid)


@pytest.mark.parametrize(
    "version", ["9007199254740992.0.0", "0.0.1.dev9007199254740992"]
)
def test_rejects_versions_outside_consumer_safe_integer_range(version):
    with pytest.raises(FeedError):
        version_key(version)

"""Verify public release artifacts and update the GitHub Pages backing branch."""

from __future__ import annotations

import hashlib
import json
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from scripts.ci.gate import GitHub
from scripts.ci.release_feed.catalog import (
    DIGEST,
    FEED_PATH,
    PLATFORMS,
    SHA,
    Asset,
    FeedError,
    artifact_name,
    merge_feed,
    release_urls,
    version_key,
)
from scripts.ci.release_feed.client_bundle import verify_client_bundle
from scripts.ci.release_feed.pages import ensure_public_feed
from scripts.ci.release_feed.server_bundle import verify_server_bundle
from scripts.ci.results import DataBranch

PUBLIC_DOWNLOAD_HOSTS = frozenset(
    {
        "github.com",
        "release-assets.githubusercontent.com",
        "objects.githubusercontent.com",
    }
)


class _ReleaseAssetRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urlsplit(newurl)
        if target.scheme != "https" or target.netloc not in PUBLIC_DOWNLOAD_HOSTS:
            raise FeedError("public release download redirected outside GitHub")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _source_commit(gh: GitHub, tag: str) -> str:
    ref = gh.call("GET", f"/git/ref/tags/{tag}")["object"]
    for _ in range(8):
        sha, kind = ref.get("sha"), ref.get("type")
        if not isinstance(sha, str) or not SHA.fullmatch(sha):
            break
        if kind == "commit":
            return sha
        if kind != "tag":
            break
        ref = gh.call("GET", f"/git/tags/{sha}")["object"]
    raise FeedError("release tag does not resolve to a source commit")


def _verify_main_ancestry(gh: GitHub, commit: str) -> None:
    main = gh.call("GET", "/git/ref/heads/main")["object"]
    head = main.get("sha")
    if (
        main.get("type") != "commit"
        or not isinstance(head, str)
        or not SHA.fullmatch(head)
    ):
        raise FeedError("cannot resolve the trusted main commit")
    if commit != head:
        comparison = gh.call("GET", f"/compare/{commit}...{head}?per_page=1")
        if (
            comparison.get("status") != "ahead"
            or (comparison.get("merge_base_commit") or {}).get("sha") != commit
        ):
            raise FeedError("release source commit is not reachable from main")


def _verify_package(asset: Asset, product: str) -> None:
    # Only a public request can establish that a consumer will be able to download the asset.
    # This opener deliberately has no GitHub authentication handlers or headers.
    opener = urllib.request.build_opener(_ReleaseAssetRedirect())
    digest = hashlib.sha256()
    size = 0
    with (
        tempfile.TemporaryFile() as package,
        opener.open(asset.url, timeout=30) as response,
    ):
        if response.status != 200:
            raise FeedError("release download was incomplete")
        for block in iter(lambda: response.read(1024 * 1024), b""):
            size += len(block)
            if size > asset.size_bytes:
                raise FeedError("release download exceeds declared size")
            digest.update(block)
            package.write(block)
        if size != asset.size_bytes or digest.hexdigest() != asset.sha256:
            raise FeedError(
                "release download does not match its verified size and SHA-256"
            )
        package.seek(0)
        try:
            if product == "client":
                verify_client_bundle(package, asset)
            else:
                verify_server_bundle(package, asset)
        except (
            EOFError,
            UnicodeError,
            json.JSONDecodeError,
            tarfile.TarError,
            zipfile.BadZipFile,
        ) as exc:
            raise FeedError("cannot read release package manifest") from exc


def publish_release(
    gh: GitHub, *, tag: str, product: str, architecture: str, sha256: str
) -> str | None:
    """Verify an already uploaded artifact and publish its identity, if it advances the feed."""
    if not tag.startswith("v"):
        raise FeedError("expected a TeamUp release tag, beginning with v")
    version = tag[1:]
    prerelease = not version_key(version)[3]
    filename = artifact_name(product, version, architecture)
    if not DIGEST.fullmatch(sha256):
        raise FeedError("build SHA-256 must be 64 lowercase hexadecimal characters")
    notes_url, download_url = release_urls(gh.repo, tag, filename)
    release = gh.call("GET", f"/releases/tags/{tag}")
    if (
        release.get("draft") is not False
        or release.get("prerelease") is not prerelease
        or release.get("tag_name") != tag
        or release.get("html_url") != notes_url
    ):
        raise FeedError(
            "GitHub release is unpublished or does not match the selected channel"
        )

    matching = [
        asset
        for asset in gh.pages(f"/releases/{int(release['id'])}/assets")
        if asset.get("name") == filename
    ]
    if len(matching) != 1:
        raise FeedError(f"expected one uploaded release asset named {filename}")
    metadata = matching[0]
    if (
        metadata.get("state") != "uploaded"
        or metadata.get("digest") != f"sha256:{sha256}"
    ):
        raise FeedError("GitHub asset state or digest does not match the trusted build")
    size = metadata.get("size")
    if metadata.get("browser_download_url") != download_url or type(size) is not int:
        raise FeedError("GitHub asset URL or size does not match the release identity")

    asset = Asset(
        version=version,
        commit=_source_commit(gh, tag),
        platform=PLATFORMS[product],
        architecture=architecture,
        url=download_url,
        sha256=sha256,
        size_bytes=size,
        release_notes_url=notes_url,
    )
    asset.validate(gh.repo, product)
    _verify_main_ancestry(gh, asset.commit)
    _verify_package(asset, product)
    branch = DataBranch(gh)

    def update(read, _head):
        current = read(FEED_PATH)
        return {FEED_PATH: merge_feed(current, gh.repo, product, asset)}

    commit = branch.commit(update, f"releases: publish {product} {tag} {architecture}")
    ensure_public_feed(gh, branch)
    return commit

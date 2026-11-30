"""TeamUp release feed identities and monotonic catalog updates."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass

FEED_PATH = "releases/v1.json"
MAX_VERSION_COMPONENT = 2**53 - 1
MAX_SERVER_BYTES = 256 * 1024 * 1024
CHANNELS = ("stable", "development")
PLATFORMS = {"client": "macos", "server": "linux"}
MAC_ARCHITECTURES = {"arm64": "arm64", "x86_64": "x64"}
SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
_NUMBER = r"(0|[1-9][0-9]*)"
_VERSION = re.compile(rf"{_NUMBER}\.{_NUMBER}\.{_NUMBER}(?:\.dev([1-9][0-9]*))?")


class FeedError(ValueError):
    """Release metadata or the current catalog violates the feed contract."""


def version_key(version: str) -> tuple[int, int, int, bool, int]:
    """Order TeamUp's canonical subset of PEP 440, including development builds."""
    match = _VERSION.fullmatch(version) if isinstance(version, str) else None
    if match is None:
        raise FeedError("expected a canonical TeamUp release version")
    major, minor, patch, development = match.groups()
    parts = (major, minor, patch, development or "0")
    if any(len(part) > 16 for part in parts):
        raise FeedError("release version component exceeds the consumer integer range")
    major_number, minor_number, patch_number, development_number = map(int, parts)
    if (
        max(major_number, minor_number, patch_number, development_number)
        > MAX_VERSION_COMPONENT
    ):
        raise FeedError("release version component exceeds the consumer integer range")
    return (
        major_number,
        minor_number,
        patch_number,
        development is None,
        development_number,
    )


def artifact_name(product: str, version: str, architecture: str) -> str:
    if product not in PLATFORMS or architecture not in MAC_ARCHITECTURES:
        raise FeedError("unsupported artifact target")
    if product == "client":
        return f"TeamUp-{version}-macos-{MAC_ARCHITECTURES[architecture]}.zip"
    return f"teamup-server-{version}-linux-{architecture}.tar.gz"


def release_urls(repo: str, tag: str, filename: str) -> tuple[str, str]:
    release = f"https://github.com/{repo}/releases"
    return f"{release}/tag/{tag}", f"{release}/download/{tag}/{filename}"


@dataclass(frozen=True)
class Asset:
    version: str
    commit: str
    platform: str
    architecture: str
    url: str
    sha256: str
    size_bytes: int
    release_notes_url: str

    def validate(self, repo: str, product: str) -> str:
        """Check all identity fields and return the matching channel."""
        order = version_key(self.version)
        if self.platform != PLATFORMS.get(product) or not isinstance(
            self.architecture, str
        ):
            raise FeedError("unsupported artifact target")
        filename = artifact_name(product, self.version, self.architecture)
        if not isinstance(self.commit, str) or not SHA.fullmatch(self.commit):
            raise FeedError("invalid artifact source commit")
        if not isinstance(self.sha256, str) or not DIGEST.fullmatch(self.sha256):
            raise FeedError("invalid artifact SHA-256")
        if type(self.size_bytes) is not int or self.size_bytes <= 0:
            raise FeedError("invalid artifact size")
        if product == "server" and self.size_bytes > MAX_SERVER_BYTES:
            raise FeedError("Server release exceeds the bundle size limit")
        notes, download = release_urls(repo, f"v{self.version}", filename)
        if (self.release_notes_url, self.url) != (notes, download):
            raise FeedError("artifact URLs do not match the GitHub release identity")
        return "stable" if order[3] else "development"

    @property
    def target(self) -> tuple[str, str]:
        return self.platform, self.architecture


def _load(
    current: bytes, repo: str
) -> dict[str, dict[str, dict[tuple[str, str], Asset]]]:
    channels: dict[str, dict[str, dict[tuple[str, str], Asset]]] = {
        channel: {product: {} for product in PLATFORMS} for channel in CHANNELS
    }
    if not current:
        return channels
    try:
        feed = json.loads(current)
        if type(feed["schema_version"]) is not int or feed["schema_version"] != 1:
            raise FeedError("unsupported schema version")
        if set(feed["channels"]) != set(CHANNELS):
            raise FeedError("missing or unknown channel")
        for channel, products in channels.items():
            source = feed["channels"][channel]
            if set(source) != set(PLATFORMS):
                raise FeedError("missing or unknown product")
            for product, targets in products.items():
                if not isinstance(source[product], list):
                    raise FeedError("invalid product entries")
                for entry in source[product]:
                    asset = Asset(**entry)
                    if (
                        asset.validate(repo, product) != channel
                        or asset.target in targets
                    ):
                        raise FeedError("wrong channel or duplicate target")
                    targets[asset.target] = asset
    except (KeyError, TypeError, ValueError) as exc:
        raise FeedError(f"invalid prior feed: {exc}") from exc
    return channels


def merge_feed(current: bytes, repo: str, product: str, candidate: Asset) -> bytes:
    """Replace only the matching channel, product and target with a newer identity."""
    channel = candidate.validate(repo, product)
    channels = _load(current, repo)
    targets = channels[channel][product]
    existing = targets.get(candidate.target)
    if existing:
        previous, proposed = (
            version_key(existing.version),
            version_key(candidate.version),
        )
        if proposed == previous and candidate != existing:
            raise FeedError("artifact identity conflicts with the published version")
        if proposed <= previous:
            return current
    targets[candidate.target] = candidate
    feed = {
        "schema_version": 1,
        "channels": {
            channel: {
                product: [asdict(targets[target]) for target in sorted(targets)]
                for product, targets in products.items()
            }
            for channel, products in channels.items()
        },
    }
    return (json.dumps(feed, indent=2) + "\n").encode()

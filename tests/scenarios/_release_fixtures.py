"""Construct local catalog data that conforms to the published release feed."""

import hashlib

RELEASES = "https://github.com/Jianyu010/TeamUp/releases"


def release_entry(version, commit, platform, architecture, filename, artifact):
    with artifact.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return {
        "version": version,
        "commit": commit,
        "platform": platform,
        "architecture": architecture,
        "url": f"{RELEASES}/download/v{version}/{filename}",
        "sha256": digest,
        "size_bytes": artifact.stat().st_size,
        "release_notes_url": f"{RELEASES}/tag/v{version}",
    }


def release_feed(
    *, stable_client=(), development_client=(), stable_server=(), development_server=()
):
    return {
        "schema_version": 1,
        "channels": {
            "stable": {"client": list(stable_client), "server": list(stable_server)},
            "development": {
                "client": list(development_client),
                "server": list(development_server),
            },
        },
    }

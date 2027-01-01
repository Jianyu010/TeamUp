"""The real code of an older release, for tests of what it does with today's other half."""

import io
import subprocess
import tarfile

from tests._source import CLIENT_SOURCES, ROOT, SERVER_SOURCES

V0_5_3 = "c83263102c4e762f347d92f71f12258687f79c30"

# The published releases that people may update from directly, or go back to: the newest one last.
# After a release, add it here. Every test that needs "the releases" takes this list.
RELEASES = {"v0.5.3": V0_5_3}


def unpack(commit, target):
    """Write the release's own sources to ``target``. A shallow checkout gets the commit first."""
    def git(*args):
        return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, timeout=120, check=False)

    if git("cat-file", "-e", f"{commit}^{{commit}}").returncode:
        fetched = git("fetch", "--quiet", "--no-tags", "--depth=1", "origin", commit)
        assert fetched.returncode == 0, f"the older release is not here: {fetched.stderr.decode(errors='replace')}"
    archive = git("archive", "--format=tar", commit, *sorted({*CLIENT_SOURCES, *SERVER_SOURCES}))
    assert archive.returncode == 0, archive.stderr.decode(errors="replace")
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as files:
        files.extractall(target, filter="data")
    return target


def client_paths(release):
    return [release / source for source in CLIENT_SOURCES]


def server_paths(release):
    return [release / source for source in SERVER_SOURCES]

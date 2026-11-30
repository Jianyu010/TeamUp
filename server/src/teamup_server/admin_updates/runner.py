"""Client for the local deployment runner's published socket protocol."""

import json
import re
import socket
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, StringConstraints, ValidationError

VERSION_PATTERN = r"^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:\.dev(?:0|[1-9][0-9]*))?$"
JOB_ID_PATTERN = (
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
DIGEST_PATTERN = r"^[0-9a-f]{64}$"
Version = Annotated[
    str, StringConstraints(strict=True, max_length=64, pattern=VERSION_PATTERN)
]
JobID = Annotated[str, StringConstraints(strict=True, pattern=JOB_ID_PATTERN)]
Digest = Annotated[str, StringConstraints(strict=True, pattern=DIGEST_PATTERN)]
JobState = Literal[
    "queued",
    "staging",
    "planned",
    "restarting",
    "completed",
    "failed",
    "rolled_back",
    "rollback_failed",
]
_VERSION = re.compile(VERSION_PATTERN)
_MAX_RESPONSE_BYTES = 512 * 1024
_TIMEOUT_SECONDS = 6


def version_order(version: str) -> tuple[int, int, int, bool, int] | None:
    if len(version) > 64 or _VERSION.fullmatch(version) is None:
        return None
    release, marker, development = version.partition(".dev")
    major, minor, patch = map(int, release.split("."))
    return major, minor, patch, not marker, int(development or "0")


class ReleaseIdentity(BaseModel):
    version: Version
    commit: Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{40}$")]
    sha256: Digest

    @property
    def selector(self) -> str:
        return sha256(
            f"{self.version}\n{self.commit}\n{self.sha256}".encode()
        ).hexdigest()


class RunnerJob(BaseModel):
    job_id: JobID
    state: JobState
    release: ReleaseIdentity
    previous_version: Version
    observed_version: Version | None
    failure: str | None


class RunnerError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ServerUpdateSocket:
    def __init__(self, path: Path) -> None:
        self._path = path

    def _exchange(self, request: dict) -> dict:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(_TIMEOUT_SECONDS)
                connection.connect(str(self._path))
                connection.sendall(json.dumps(request).encode() + b"\n")
                with connection.makefile("rb") as stream:
                    line = stream.readline(_MAX_RESPONSE_BYTES + 1)
                if len(line) > _MAX_RESPONSE_BYTES or not line.endswith(b"\n"):
                    raise RunnerError("unavailable")
            response = json.loads(line)
        except (OSError, ValueError, AttributeError) as exc:
            raise RunnerError("unavailable") from exc

        if not isinstance(response, dict):
            raise RunnerError("unavailable")
        if isinstance(response.get("error"), str):
            raise RunnerError(response["error"])
        return response

    def catalog(self) -> list[ReleaseIdentity]:
        entries = self._exchange({"operation": "catalog"}).get("releases")
        if not isinstance(entries, list):
            raise RunnerError("unavailable")
        releases = []
        for entry in entries:
            try:
                releases.append(ReleaseIdentity.model_validate(entry))
            except ValidationError:
                # A release outside TeamUp's supported version or identity syntax
                # is ineligible for Admin selection.
                continue
        return releases

    def status(self, job_id: str | None) -> RunnerJob | None:
        request = {"operation": "status"}
        if job_id is not None:
            request["job_id"] = job_id
        try:
            return self._read_job(self._exchange(request))
        except RunnerError as exc:
            if exc.code == "not_found":
                return None
            raise

    def submit(
        self, *, job_id: str, release: ReleaseIdentity, expected_version: str
    ) -> RunnerJob:
        job = self._read_job(
            self._exchange(
                {
                    "operation": "submit",
                    "job_id": job_id,
                    "release": release.model_dump(),
                    "expected_version": expected_version,
                }
            )
        )
        if job is None:
            raise RunnerError("unavailable")
        return job

    @staticmethod
    def _read_job(response: dict) -> RunnerJob | None:
        if "job" not in response:
            raise RunnerError("unavailable")
        if response["job"] is None:
            return None
        try:
            return RunnerJob.model_validate(response["job"])
        except ValidationError as exc:
            raise RunnerError("unavailable") from exc

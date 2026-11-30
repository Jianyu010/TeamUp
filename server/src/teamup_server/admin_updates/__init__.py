"""Admin Console HTTP operations for the host-owned deployment runner."""

from collections.abc import Callable, Coroutine
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Query, Request, Response
from pydantic import BaseModel, ConfigDict

from .runner import (
    JOB_ID_PATTERN,
    Digest,
    JobID,
    JobState,
    ReleaseIdentity,
    RunnerError,
    RunnerJob,
    ServerUpdateSocket,
    Version,
    version_order,
)

PATH = "/v1/console/server-updates"
_CONFLICTS = {"unknown_target", "stale_version", "job_conflict", "busy"}
_FAILURE_CODES = {
    "stage_failed",
    "notice_failed",
    "stale_version",
    "service_stop_failed",
    "snapshot_failed",
    "service_start_failed",
    "health_failed",
    "interrupted",
    "rollback_failed",
}
_Channel = Literal["final", "development"]


class UpdateError(Exception):
    def __init__(self, code: Literal["conflict", "update_unavailable"]) -> None:
        super().__init__(code)
        self.code = code


class UpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Version
    release_id: Digest
    expected_version: Version
    job_id: JobID


class AvailableRelease(BaseModel):
    version: str
    channel: _Channel
    release_id: str


class UpdateJob(BaseModel):
    job_id: str
    version: str
    state: JobState
    previous_version: str
    observed_version: str | None
    failure: str | None


class UpdateStatus(BaseModel):
    running_version: str | None
    availability: Literal["available", "unavailable"]
    can_deploy: bool
    releases: list[AvailableRelease]
    job: UpdateJob | None


class SubmittedUpdate(BaseModel):
    job: UpdateJob


def _job_view(job: RunnerJob) -> UpdateJob:
    failure = job.failure
    if failure is not None and failure not in _FAILURE_CODES:
        failure = "update_failed"
    return UpdateJob(
        job_id=job.job_id,
        version=job.release.version,
        state=job.state,
        previous_version=job.previous_version,
        observed_version=job.observed_version,
        failure=failure,
    )


def _latest_releases(
    releases: list[ReleaseIdentity], running: str
) -> list[AvailableRelease]:
    running_order = version_order(running)
    assert running_order is not None
    latest: dict[
        _Channel, tuple[tuple[int, int, int, bool, int], AvailableRelease]
    ] = {}
    for release in releases:
        order = version_order(release.version)
        if order is None or order <= running_order:
            continue
        channel: _Channel = "final" if order[3] else "development"
        previous = latest.get(channel)
        if previous is None or order > previous[0]:
            latest[channel] = (
                order,
                AvailableRelease(
                    version=release.version,
                    channel=channel,
                    release_id=release.selector,
                ),
            )
    return [
        latest[channel][1] for channel in ("final", "development") if channel in latest
    ]


def register(
    app: FastAPI,
    *,
    bearer: Callable[..., str],
    authorize: Callable[[str, bool], bool],
    reject_body: Callable[[Request], Coroutine],
    require_utf8: Callable[[Request], Coroutine],
    running_version: str | None,
    runner: ServerUpdateSocket | None,
) -> None:
    @app.get(PATH, dependencies=[Depends(reject_body)])
    def server_updates(
        token: Annotated[str, Depends(bearer)],
        response: Response,
        job_id: Annotated[str | None, Query(pattern=JOB_ID_PATTERN)] = None,
    ) -> UpdateStatus:
        response.headers["Cache-Control"] = "no-store"
        can_deploy = authorize(token, job_id is not None)
        result = UpdateStatus(
            running_version=running_version,
            availability="unavailable",
            can_deploy=can_deploy,
            releases=[],
            job=None,
        )
        if runner is None:
            return result
        if can_deploy:
            try:
                job = runner.status(job_id)
            except RunnerError:
                return result
            if job is not None:
                result.job = _job_view(job)
        if running_version is None or version_order(running_version) is None:
            return result
        try:
            result.releases = _latest_releases(runner.catalog(), running_version)
        except RunnerError:
            return result
        result.availability = "available"
        return result

    @app.post(PATH, status_code=202, dependencies=[Depends(require_utf8)])
    def start_server_update(
        token: Annotated[str, Depends(bearer)],
        body: UpdateRequest,
        response: Response,
    ) -> SubmittedUpdate:
        response.headers["Cache-Control"] = "no-store"
        authorize(token, True)
        if runner is None:
            raise UpdateError("update_unavailable")
        try:
            previous = runner.status(body.job_id)
            if previous is not None:
                authorize(token, True)
                if (
                    previous.release.version != body.version
                    or previous.release.selector != body.release_id
                    or previous.previous_version != body.expected_version
                ):
                    raise UpdateError("conflict")
                return SubmittedUpdate(job=_job_view(previous))

            target_order = version_order(body.version)
            running_order = version_order(body.expected_version)
            if (
                body.expected_version != running_version
                or target_order is None
                or running_order is None
                or target_order <= running_order
            ):
                raise UpdateError("conflict")
            target = next(
                (
                    release
                    for release in runner.catalog()
                    if release.version == body.version
                    and release.selector == body.release_id
                ),
                None,
            )
            if target is None:
                raise UpdateError("conflict")
            authorize(token, True)
            job = runner.submit(
                job_id=body.job_id,
                release=target,
                expected_version=body.expected_version,
            )
        except RunnerError as exc:
            if exc.code in _CONFLICTS:
                raise UpdateError("conflict") from exc
            raise UpdateError("update_unavailable") from exc
        return SubmittedUpdate(job=_job_view(job))

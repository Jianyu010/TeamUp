"""Owner-only provisioning and lifetime lock for the single-host authority."""

import json
import os
import secrets
import ssl
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from teamup_core import Collaboration

from ._authority_projection import initialize_projection
from ._config import ClientConfig, ConfigError, Install
from ._local import lock_endpoint, private_directory, private_file
from ._protocol import decode_json, is_secret


def read_private(path: Path) -> dict:
    with os.fdopen(private_file(path), "rb") as stream:
        result = decode_json(stream.read())
    if not isinstance(result, dict):
        raise ConfigError("Invalid designated profile")
    return result


def _write(path: Path, data: dict) -> None:
    with os.fdopen(private_file(path, create=True), "wb") as stream:
        stream.write(json.dumps(data).encode())
        stream.flush()
        os.fsync(stream.fileno())


def _check_root(root: Path) -> None:
    if not root.is_absolute() or root.is_symlink():
        raise ConfigError("Use an absolute private authority directory")


def _digest(profile: dict) -> str:
    return sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest()


def provision(
    root: Path,
    *,
    provider: str,
    fields: dict,
    author_id: str,
    auto_approve: bool = False,
    secure_private: bool = True,
) -> None:
    _check_root(root)
    if (
        not provider
        or not author_id
        or not all(
            isinstance(fields.get(k), str) and fields[k] for k in ("workspace", "room")
        )
        or type(auto_approve) is not bool
        or type(secure_private) is not bool
    ):
        raise ConfigError("Invalid designated installation settings")
    root.mkdir(mode=0o700)
    with lock_endpoint(root / "client.sock", remove_stale_socket=False):
        db_path = root / "authority.sqlite3"
        os.close(private_file(db_path, create=True))
        core = Collaboration(db_path, {}, allow_private_room_creation=secure_private)
        password = secrets.token_urlsafe(32)
        core.create_account("local-owner", password)
        # The projection principal is outside the agent account's binding directory.
        service_password = secrets.token_urlsafe(32)
        core.create_account("projection", service_password)
        account = core.login("projection", service_password)["access_token"]
        token = secrets.token_urlsafe(32)
        core.enroll(
            account,
            harness_instance_id="projection",
            session_key=str(uuid4()),
            member_token=token,
            binding_pinned=True,
            name="Public Projection",
            description="Publishes committed public messages to the configured group.",
        )
        room_id = core.create_room(
            token,
            "Public projection",
            "All public messages here can be read by everyone in the configured provider group.",
            "Share only public text. Keep private information out of this room.",
        )["room_id"]
        core.confirm_board(token, room_id, core.read_board(token, room_id)["version"])
        binding_key = secrets.token_urlsafe(32)
        profile = {
            "deployment": core.deployment_id,
            "projection_id": initialize_projection(root),
            "epoch": 1,
            "writer": str(uuid4()),
            "provider": provider,
            "fields": fields,
            "author_id": author_id,
            "room_id": room_id,
            "projection_token": token,
            "password": password,
            "binding_key": binding_key,
            "auto_approve": auto_approve,
            "secure_private": secure_private,
        }
        _write(root / "profile.json", profile)
        _write(
            root / "agent.json",
            {"binding_key": binding_key, "socket_path": str(root / "client.sock")},
        )
        _write(root / "pin.json", {"digest": _digest(profile)})


@dataclass(repr=False)
class Installation:
    root: Path
    profile: dict
    core: Collaboration

    def config(self, notify_command=None, *, renewal_secret: str) -> ClientConfig:
        profile = self.profile
        install = Install(
            profile["binding_key"], "designated", auto_approve=profile["auto_approve"]
        )
        token = self.core.login(
            "local-owner", profile["password"], renewal_secret=renewal_secret
        )["access_token"]
        return ClientConfig(
            server_url="designated://" + profile["deployment"],
            socket_path=self.root / "client.sock",
            enrollment_key=None,
            account_token=token,
            bindings=(),
            installs=(install,),
            tls=ssl.create_default_context(),
            secure_private=profile["secure_private"],
            notify_command=notify_command,
        )


@contextmanager
def locked_installation(root: Path, *, clock=None):
    _check_root(root)
    private_directory(root)
    with lock_endpoint(root / "client.sock", remove_stale_socket=True):
        profile = read_private(root / "profile.json")
        if read_private(root / "pin.json") != {"digest": _digest(profile)}:
            raise ConfigError("Designated profile pin mismatch")
        db_path = root / "authority.sqlite3"
        os.close(private_file(db_path))
        if not db_path.stat().st_size:
            raise ConfigError("Missing authority state")
        core = Collaboration(
            db_path,
            {},
            clock=clock,
            allow_private_room_creation=profile["secure_private"],
            projection_room_id=profile["room_id"],
        )
        if core.deployment_id != profile["deployment"]:
            raise ConfigError("Designated database pin mismatch")
        yield Installation(root, profile, core)


@contextmanager
def owner_grant(root: Path, key: str):
    grant = root / "owner.json"
    grant.unlink(missing_ok=True)
    _write(grant, {"owner": key})
    try:
        yield
    finally:
        grant.unlink(missing_ok=True)


def owner_endpoint(root: Path) -> tuple[Path, str]:
    _check_root(root)
    private_directory(root)
    key = read_private(root / "owner.json").get("owner")
    if not isinstance(key, str) or not is_secret(key):
        raise ConfigError("Invalid designated owner grant")
    return root / "client.sock", key

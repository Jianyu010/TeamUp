"""Desktop adapters for direct TeamUp origins and OpenSSH forwards."""

import ssl
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from ._config import create_connection_profile, create_original_profile, server_origin
from ._connection import SSHProvider, SSHSettings
from ._failure import transport_failure
from .communication import ProviderError
from .ipc import _expand_home

FORMS: list[dict] = [
    {
        "id": "ssh",
        "mode": "native",
        "label": "SSH tunnel",
        "help": "Use a known host or OpenSSH alias. Leave SSH port and key blank to use your OpenSSH settings.",
        "fields": [
            {"id": "host", "label": "SSH host or alias", "placeholder": "team-server"},
            {
                "id": "user",
                "label": "Username",
                "optional": True,
                "placeholder": "SSH default",
            },
            {
                "id": "ssh_port",
                "label": "SSH port",
                "type": "number",
                "optional": True,
                "placeholder": "SSH default (22)",
            },
            {
                "id": "remote_port",
                "label": "TeamUp server port",
                "type": "number",
                "value": "8765",
            },
            {
                "id": "identity_file",
                "label": "Private key path",
                "type": "file",
                "optional": True,
                "placeholder": "~/.ssh/id_ed25519",
            },
        ],
    },
    {
        "id": "https",
        "mode": "native",
        "label": "HTTPS",
        "help": "Use an HTTPS origin. The server must present a trusted certificate.",
        "fields": [
            {
                "id": "url",
                "label": "Server URL",
                "placeholder": "https://team.example.com:8765",
            },
            {
                "id": "ca_file",
                "label": "Custom CA certificate path",
                "type": "file",
                "optional": True,
                "placeholder": "System trust store",
            },
        ],
    },
    {
        "id": "http",
        "mode": "native",
        "label": "Local HTTP",
        "help": "Loopback addresses only. For remote servers use SSH or HTTPS.",
        "fields": [
            {"id": "url", "label": "Server URL", "value": "http://127.0.0.1:8765"}
        ],
    },
]


def _file(value):
    path = _expand_home(value)
    try:
        usable = path.is_absolute() and path.is_file()
    except OSError:  # A folder that cannot be searched, or a name that is too long.
        usable = False
    if not usable:
        raise ProviderError("file_unavailable")
    return str(path)


async def _probe(origin, ca):
    try:
        tls = ssl.create_default_context(cafile=ca)
    except (OSError, ValueError):
        raise ProviderError("invalid_configuration") from None
    try:
        await _check_server(origin, tls)
    except (httpx.HTTPError, OSError) as error:
        # No usable answer: say whether the certificate or the connection failed (#572).
        raise ProviderError(transport_failure(error)) from None
    except ValueError:
        raise ProviderError("server_unavailable") from None


async def _check_server(origin, tls):
    async with httpx.AsyncClient(verify=tls, trust_env=False, timeout=8) as http:
        response = await http.get(origin + "/v1/version")
        if response.status_code == 404:
            legacy = await http.get(origin + "/v1/auth/capabilities")
            if legacy.status_code == 401:
                data = legacy.json()
                error = data.get("error") if isinstance(data, dict) else None
                if isinstance(error, dict) and error.get("code") == "unauthorized":
                    return
        if response.status_code == 200:
            data = response.json()
            if (
                isinstance(data, dict)
                and set(data) == {"version"}
                and (data["version"] is None or isinstance(data["version"], str))
            ):
                return
        raise ProviderError("server_unavailable")


async def prepare(kind: str, fields: dict, ssh_program: Path, path: Path | None, *, original=False):
    ssh = None
    ca = None
    if kind == "ssh":
        host = fields["host"]
        if fields.get("user"):
            host = fields["user"] + "@" + host
        ssh = {"host": host, "remote_port": int(fields["remote_port"])}
        if fields.get("ssh_port"):
            ssh["ssh_port"] = int(fields["ssh_port"])
        if fields.get("identity_file"):
            ssh["identity_file"] = _file(fields["identity_file"])
        settings = SSHSettings.parse(ssh)
        origin = f"http://127.0.0.1:{settings.remote_port}"
        # The forwarded socket path has to stay short on macOS, so POSIX uses
        # /tmp. Windows resolves "/tmp" to a drive-root directory that other
        # local users can often read and write, so the probe always uses the
        # current user's temporary directory there.
        probe_root = None if sys.platform == "win32" else "/tmp"
        with TemporaryDirectory(prefix="tu-probe-", dir=probe_root) as tmp:
            # The helper emits ready only after wait_for_server probes the forwarded TeamUp API.
            async with SSHProvider(
                ssh_program, Path(tmp) / "server.sock", settings
            ).open():
                pass
    else:
        origin = server_origin(fields["url"])
        if not origin.startswith(kind + "://"):
            raise ProviderError("invalid_configuration")
        if fields.get("ca_file"):
            ca = _file(fields["ca_file"])
        await _probe(origin, ca)
    if path is not None:
        (create_original_profile if original else create_connection_profile)(path, origin, ssh, ca)

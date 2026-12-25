"""The display-safe destination of a Client profile (#573)."""

import json
import ssl
from pathlib import Path

import pytest
from teamup_client._config import (
    ClientConfig,
    ConfigError,
    ProfileDestinationChanged,
    read_config,
    require_workspace_destination,
)
from teamup_client._connection import SSHSettings

from tests._env import isolated_client_config
from tests._private import private_data_dir

MEMBER_TOKEN = "m" * 42 + "A"
BINDING_KEY = "b" * 42 + "A"
ACCOUNT_TOKEN = "a" * 42 + "A"


def _profile(tmp_path, **fields):
    root = private_data_dir(tmp_path)
    path = root / "client.json"
    path.write_text(json.dumps(isolated_client_config({
        "socket_path": str(root / "client.sock"), "bindings": [], **fields,
    })), encoding="utf-8")
    path.chmod(0o600)
    return path, root


def _config(**fields):
    base = {
        "server_url": "http://127.0.0.1:8765", "socket_path": Path("/private/profile/client.sock"),
        "enrollment_key": None, "account_token": None, "bindings": (),
        "tls": ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT),
    }
    return ClientConfig(**{**base, **fields})  # type: ignore[arg-type]


def test_https_shows_the_configured_origin(tmp_path):
    path, _root = _profile(tmp_path, server_url="https://Team.Example.com:8765/")
    assert read_config(path).destination == {
        "transport": "https", "origin": "https://team.example.com:8765",
    }


def test_https_omits_the_default_port_and_brackets_ipv6():
    assert _config(server_url="https://team.example.com:443").destination == {
        "transport": "https", "origin": "https://team.example.com",
    }
    assert _config(server_url="https://[::1]:8443").destination == {
        "transport": "https", "origin": "https://[::1]:8443",
    }


def test_local_shows_the_loopback_origin(tmp_path):
    path, _root = _profile(tmp_path, server_url="http://127.0.0.1:8765")
    assert read_config(path).destination == {"transport": "http", "origin": "http://127.0.0.1:8765"}


def test_a_private_socket_is_flagged_and_its_path_withheld(tmp_path):
    path, root = _profile(tmp_path, server_url="http://127.0.0.1:8765")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["server_socket"] = str(root / "server.sock")
    path.write_text(json.dumps(data), encoding="utf-8")
    destination = read_config(path).destination
    assert destination == {"transport": "http", "origin": "http://127.0.0.1:8765", "private_socket": True}
    assert str(root) not in json.dumps(destination)


def test_managed_ssh_shows_the_host_and_the_teamup_port(tmp_path):
    root = private_data_dir(tmp_path)
    key = root / "id_ed25519"
    key.write_text("not a key", encoding="utf-8")
    path, root = _profile(
        tmp_path, server_url="http://127.0.0.1:8765", server_socket=str(root / "server.sock"),
        managed_ssh={
            "host": "deploy@team-server", "remote_port": 9100, "ssh_port": 2222,
            "identity_file": str(key),
        },
    )
    destination = read_config(path).destination
    assert destination == {"transport": "ssh", "host": "team-server", "port": 9100}
    shown = json.dumps(destination)
    for private in (str(key), "id_ed25519", "deploy", "2222", str(root), "server.sock", "127.0.0.1"):
        assert private not in shown


def test_an_alias_without_a_user_is_shown_as_configured():
    config = _config(
        server_socket=Path("/private/profile/server.sock"),
        managed_ssh=SSHSettings("team_alias-1.example", 8765),
    )
    assert config.destination == {"transport": "ssh", "host": "team_alias-1.example", "port": 8765}


def test_a_private_ca_path_and_stored_secrets_never_appear(tmp_path):
    root = private_data_dir(tmp_path)
    path, root = _profile(
        tmp_path, server_url="https://team.example.com", ca_file="secret-ca-name.pem",
        account_token=ACCOUNT_TOKEN,
        bindings=[{
            "binding_key": BINDING_KEY, "member_token": MEMBER_TOKEN,
            "harness_instance_id": "harness", "session_key": "session",
        }],
    )
    # The helper for a profile that is not running reads without loading trust.
    destination = read_config(path, load_trust=False).destination
    assert destination == {"transport": "https", "origin": "https://team.example.com"}
    shown = json.dumps(destination)
    for private in ("secret-ca-name", str(root), ACCOUNT_TOKEN, BINDING_KEY, MEMBER_TOKEN, "client.sock"):
        assert private not in shown


@pytest.mark.parametrize("url", [
    "https://alice:hunter2@team.example.com",
    "https://:hunter2@team.example.com",
    "https://team.example.com/private/path",
    "https://team.example.com?token=hunter2",
    "https://team.example.com#hunter2",
    "ftp://team.example.com",
    "http://team.example.com",
    "https://team.example.com\u202e",
    "https://team.example.com\u0000",
    "",
])
def test_a_url_that_is_not_a_bare_origin_is_withheld(url):
    """A profile file cannot hold these; a config built another way must not leak them."""
    assert _config(server_url=url).destination is None


def test_a_host_that_is_not_fit_to_show_is_withheld():
    socket = Path("/private/profile/server.sock")
    for host in ("user@", "team\u202eserver", "h" * 301):
        assert _config(server_socket=socket, managed_ssh=SSHSettings(host, 8765)).destination is None
    for port in (0, 65536, "8765", True):
        config = _config(server_socket=socket, managed_ssh=SSHSettings("team", port))  # type: ignore[arg-type]
        assert config.destination is None


def test_a_long_legal_origin_is_still_shown():
    host = ".".join(["a" * 63] * 3 + ["b" * 61])
    assert len(host) == 253
    origin = f"https://{host}:65535"
    assert _config(server_url=origin).destination == {"transport": "https", "origin": origin}


def test_only_documented_fields_are_reported(tmp_path):
    path, root = _profile(tmp_path, server_url="http://localhost:8765")
    for destination in (
        read_config(path).destination,
        _config(server_url="https://team.example.com").destination,
        _config(server_socket=root / "s.sock", managed_ssh=SSHSettings("team", 8765)).destination,
    ):
        assert destination is not None
        assert set(destination) <= {"transport", "origin", "host", "port", "private_socket"}


def test_a_sign_in_profile_must_name_the_server_of_a_held_workspace():
    """The owner's comparison for a sign-in while a Workspace is held (#573)."""
    https = _config(server_url="https://team.example.com:8765")
    held = (https.destination,)
    # No Workspace held: any profile may be used, as before.
    require_workspace_destination(_config(server_url="https://other.example.com"), None)
    # The same destination, however the profile spells it.
    require_workspace_destination(_config(server_url="https://team.example.com:8765/"), held)
    for other in [
        _config(server_url="https://other.example.com:8765"),
        _config(server_url="https://team.example.com:9000"),
        _config(server_url="https://team.example.com"),
        _config(server_url="http://127.0.0.1:8765"),
        _config(server_socket=Path("/private/profile/server.sock"), managed_ssh=SSHSettings("team-server", 8765)),
        # A profile whose destination cannot be shown is never taken for the held one.
        _config(server_url="https://team.example.com:8765/path"),
    ]:
        with pytest.raises(ProfileDestinationChanged):
            require_workspace_destination(other, held)
    assert issubclass(ProfileDestinationChanged, ConfigError)

    # SSH: the host and TeamUp port are the destination. A user, an SSH port or a
    # key the panel never shows is not a change of destination.
    socket = Path("/private/profile/server.sock")
    ssh = _config(server_socket=socket, managed_ssh=SSHSettings("deploy@team-server", 8765))
    held = (ssh.destination,)
    for same in [
        SSHSettings("team-server", 8765), SSHSettings("other-user@team-server", 8765),
        SSHSettings("team-server", 8765, 2222, "/private/keys/id_demo"),
    ]:
        require_workspace_destination(_config(server_socket=socket, managed_ssh=same), held)
    for other in [SSHSettings("other-server", 8765), SSHSettings("team-server", 9000)]:
        with pytest.raises(ProfileDestinationChanged):
            require_workspace_destination(_config(server_socket=socket, managed_ssh=other), held)
    # A Workspace whose own destination could not be shown matches only the same
    # profile: the private key tells two unshowable destinations apart.
    unshowable = _config(server_url="https://team.example.com/path")
    key = unshowable.destination_key
    assert unshowable.destination is None
    require_workspace_destination(_config(server_url="https://team.example.com/path"), (None,), key)
    for other in [
        https,
        _config(server_url="https://other.example.com/path"),
        _config(server_url="https://team.example.com/another"),
        _config(server_socket=socket, managed_ssh=SSHSettings("bad\u202ehost", 8765)),
    ]:
        with pytest.raises(ProfileDestinationChanged):
            require_workspace_destination(other, (None,), key)
    # Without a key an unshowable Workspace matches nothing.
    with pytest.raises(ProfileDestinationChanged):
        require_workspace_destination(unshowable, (None,))
    hidden = _config(server_socket=socket, managed_ssh=SSHSettings("deploy@bad\u202ehost", 8765))
    assert hidden.destination is None
    require_workspace_destination(
        _config(server_socket=socket, managed_ssh=SSHSettings("bad\u202ehost", 8765)), (None,), hidden.destination_key,
    )
    with pytest.raises(ProfileDestinationChanged):
        require_workspace_destination(
            _config(server_socket=socket, managed_ssh=SSHSettings("bad\u202eother", 8765)), (None,), hidden.destination_key,
        )

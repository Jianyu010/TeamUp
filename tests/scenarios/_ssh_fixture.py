"""A local, key-only OpenSSH fixture with one allowed forwarding destination."""

import getpass
import shutil
import subprocess

from tests._env import PROCESS_START_TIMEOUT
from tests.scenarios._stack import clean_env, free_port, wait_for


class SSHFixture:
    host = "teamup-nightly"

    def __init__(self, workspace, remote_port):
        self.workspace = workspace
        self.remote_port = remote_port
        self.port = free_port()
        self.root = workspace.path("ssh")
        self.root.mkdir(mode=0o700)
        self.client_config = self.root / "ssh_config"

    def start(self):
        root = self.root
        host_key = root / "host_key"
        user_key = root / "user_key"
        for key in (host_key, user_key):
            subprocess.run(
                ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
                check=True,
                env=clean_env(real_home=True),
                timeout=15,
            )
        authorized_keys = root / "authorized_keys"
        authorized_keys.write_text(user_key.with_suffix(".pub").read_text())
        authorized_keys.chmod(0o600)
        known_hosts = root / "known_hosts"
        known_hosts.write_text(
            f"[127.0.0.1]:{self.port} {host_key.with_suffix('.pub').read_text()}"
        )
        account = getpass.getuser()
        server_config = root / "sshd_config"
        server_config.write_text(
            f"""Port {self.port}
ListenAddress 127.0.0.1
HostKey {host_key}
PidFile {root / "sshd.pid"}
AuthorizedKeysFile {authorized_keys}
# The generated key file lives in a mode-0700 test directory under /tmp.
StrictModes no
AllowUsers {account}
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
AuthenticationMethods publickey
UsePAM no
AllowTcpForwarding local
PermitOpen 127.0.0.1:{self.remote_port}
AllowAgentForwarding no
X11Forwarding no
PermitTTY no
ForceCommand /usr/bin/false
LogLevel VERBOSE
"""
        )
        self.client_config.write_text(
            f"""Host {self.host}
  HostName 127.0.0.1
  Port {self.port}
  User {account}
  IdentityFile {user_key}
  IdentitiesOnly yes
  StrictHostKeyChecking yes
  UserKnownHostsFile {known_hosts}
  GlobalKnownHostsFile /dev/null
"""
        )
        self.client_config.chmod(0o600)
        sshd = shutil.which("sshd") or "/usr/sbin/sshd"
        process = self.workspace.spawn(
            "sshd", [sshd, "-D", "-e", "-f", str(server_config)]
        )
        wait_for(
            lambda: "Server listening on" in process.text(),
            process,
            PROCESS_START_TIMEOUT,
            "disposable SSH server",
        )
        return self

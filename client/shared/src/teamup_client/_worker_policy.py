"""Owner-only local and cross-Client worker grants."""

import json
import os
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from ._config import ConfigError, owner_key, read_config
from ._local import LocalError, private_file
from ._protocol import decode_json, is_integer, is_string, is_uuid
from .ipc import ClientError, call, require_worker_account

KINDS = {"codex", "claude-code", "dsh"}
RECEIVER = "teamup-worker-receiver"


def _generation(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def membership(roster, member_id):
    matches = [row for row in roster["members"] if row["member_id"] == member_id]
    if len(matches) != 1 or not _generation(matches[0].get("membership_id")):
        raise ValueError("Expected a current room membership")
    return matches[0]


def remote_memberships(roster, lead_id, receiver_id):
    """Pin two actual room memberships, never display names or task claims."""
    if not is_uuid(lead_id) or not is_uuid(receiver_id) or lead_id.lower() == receiver_id.lower():
        raise ValueError("Select distinct lead and receiver members")
    result = {"member_id": lead_id}
    for member_id, field in ((lead_id, "membership_id"), (receiver_id, "receiver_membership_id")):
        result[field] = membership(roster, member_id)["membership_id"]
    return result


def _read(path):
    with os.fdopen(private_file(path), "rb") as stream:
        data = stream.read(65537)
    if len(data) > 65536:
        raise ValueError
    return data


def _directory(value, *, private=False):
    path = Path(value)
    if not path.is_absolute() or not path.is_dir() or path.is_symlink():
        raise ValueError
    if private:
        info = path.stat()
        if info.st_uid != os.geteuid() or info.st_mode & 0o077 or path.samefile(Path.home()):
            raise ValueError
    return path.resolve(strict=True)


@dataclass(frozen=True)
class Harness:
    executable: Path
    home: Path


class Policy:
    def __init__(self, config, path):
        if os.name != "posix":
            raise ConfigError("Local worker policies require a POSIX host")
        try:
            self.path = path
            self.data = _read(path)
            self.digest = sha256(self.data).hexdigest()
            self._load(config, decode_json(self.data))
            self.check()
        except (OSError, LocalError, StopIteration, TypeError, KeyError, ValueError, RecursionError):
            raise ConfigError("Invalid, expired or inaccessible worker policy") from None

    def _load(self, config, spec):
        common = {"install", "room_id", "workspace", "expires_at", "quota", "invite", "harnesses"}
        if not isinstance(spec, dict) or set(spec) - {"max_followups"} not in (
            common | {"lead"}, common | {"receiver", "remote_lead"},
            common | {"receiver", "ask_membership_id"},
            common | {"receiver", "on_join"},
        ):
            raise ValueError
        self.room = spec["room_id"]
        self.install = spec["install"]
        self.expires = spec["expires_at"]
        self.quota = spec["quota"]
        self.invite = spec["invite"]
        self.remote = spec.get("remote_lead")
        self.ask = spec.get("ask_membership_id")
        self.on_join = spec.get("on_join")
        self.max_followups = spec.get("max_followups", 8 if "receiver" in spec else None)
        if "max_followups" in spec and not is_integer(self.max_followups, 0, 1000):
            raise ValueError
        self.controller = controller = spec.get("receiver", spec.get("lead"))
        if not (
            is_uuid(self.room) and is_integer(self.expires, 1)
            and is_integer(self.quota, 1, 32) and type(self.invite) is bool
            and isinstance(controller, dict) and set(controller) == {
                "harness_instance_id", "harness", "session_key", "member_id", "binding_epoch"
            }
            and all(is_string(controller[key], 128) for key in ("harness_instance_id", "session_key"))
            and (is_string(controller["harness"], 128) or (
                self.remote is not None and controller["harness_instance_id"] == RECEIVER
                and controller["harness"] is None
            ))
            and is_uuid(controller["member_id"]) and is_integer(controller["binding_epoch"], 1)
            and self.install != controller["harness_instance_id"] and owner_key(config)
        ):
            raise ValueError
        if "on_join" in spec:
            if not is_uuid(self.on_join) or controller["harness"] not in KINDS:
                raise ValueError
        elif "ask_membership_id" in spec:
            if not _generation(self.ask) or controller["harness"] not in KINDS:
                raise ValueError
        elif "receiver" in spec and not (
            isinstance(self.remote, dict)
            and set(self.remote) == {"member_id", "membership_id", "receiver_membership_id"}
            and is_uuid(self.remote["member_id"])
            and self.remote["member_id"].lower() != controller["member_id"].lower()
            and _generation(self.remote["membership_id"])
            and _generation(self.remote["receiver_membership_id"])
        ):
            raise ValueError
        self.lead_id = (self.remote or controller)["member_id"]
        self.worker_key = next(
            item.binding_key for item in config.installs
            if item.harness_instance_id == self.install and not item.auto_approve
        )
        self.controller_key, self.controller_ref = _controller_access(
            config, controller["harness_instance_id"], controller["session_key"], controller["harness"]
        )
        self.workspace = _directory(spec["workspace"])
        if any(p.resolve().is_relative_to(self.workspace) for p in (self.path, config.socket_path)):
            raise ValueError
        entries = spec["harnesses"]
        if not isinstance(entries, dict) or not entries or not entries.keys() <= KINDS:
            raise ValueError
        self.harnesses = {}
        directories = [self.workspace]
        for kind, item in entries.items():
            if not isinstance(item, dict) or set(item) != {"executable", "home"}:
                raise ValueError
            executable = Path(item["executable"])
            if not (executable.is_absolute() and executable.is_file() and os.access(executable, os.X_OK)):
                raise ValueError
            home = _directory(item["home"], private=True)
            if any(home.is_relative_to(p) or p.is_relative_to(home) for p in directories):
                raise ValueError
            directories.append(home)
            self.harnesses[kind] = Harness(executable, home)

    def prefix(self, kind):
        if self.ask:
            return f"[ask:{kind}@{self.controller['member_id']}] "
        target = "@" + self.controller["member_id"] if self.remote else ""
        return f"[spawn:{kind}{target}] "

    def check(self):
        if time.time() >= self.expires or _read(self.path) != self.data:
            raise ValueError("Worker policy revoked")


def _controller_access(config, instance, session, kind):
    for item in config.bindings:
        if (item.harness_instance_id, item.session_key, item.harness) == (instance, session, kind):
            return item.binding_key, None
    for install in config.installs:
        if install.harness_instance_id == instance:
            return install.binding_key, {"kind": kind, "id": session}
    raise ConfigError("Select an approved session with a known harness")


def _receiver(config):
    bindings = [b for b in config.bindings if b.harness_instance_id == RECEIVER and b.harness is None]
    if len(bindings) != 1:
        raise ConfigError("Provision a dedicated receiver with workers init-receiver")
    return bindings[0]


async def receive(args):
    """Prepare an ordinary local room membership without starting a harness."""
    if not is_uuid(args.room):
        raise ConfigError("Select a room by UUID")
    config = read_config(args.config, load_trust=False)
    binding = _receiver(config)

    async def request(method, **params):
        return await call(config.socket_path, binding.binding_key, method, params)

    member = await request("register", name=args.name,
                           description="Receives targeted tasks under a local owner grant.")
    member_id = member["member_id"]
    # Keep the original key across upgrades, lost replies and successful runs.
    # A terminal join may be replaced on the next explicit run even if
    # delivery is unknown. A member cannot join twice. Never do this for sends.
    base = f"receiver-{args.room}-{member_id}"
    path = config.socket_path.with_name(config.socket_path.name + ".receiver.sqlite3")
    os.close(private_file(path, create=True))
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS joins (base TEXT PRIMARY KEY, generation INTEGER NOT NULL)")
        row = db.execute("SELECT generation FROM joins WHERE base = ?", (base,)).fetchone()
        generation = row[0] if row else 0
        key = f"{base}-{generation}" if generation else base
        try:
            await request("join_room", room_id=args.room, client_request_id=key)
        except ClientError as exc:
            outcome = exc.disposition
            if (outcome and outcome["state"] in {"refused", "unknown"}
                    and not outcome["can_retry"] and not outcome["holds_slot"]):
                # A late refusal from another process must not skip a key
                # that is now pending or already confirmed.
                with db:
                    db.execute("""
                        INSERT INTO joins VALUES (?, ?)
                        ON CONFLICT(base) DO UPDATE SET generation = excluded.generation
                        WHERE joins.generation = ?
                    """, (base, generation + 1, generation))
            raise ConfigError(
                f"Receiver {member_id} could not join ({exc.code}). Check room admission and run the command again."
            ) from None
    board = await request("get_board", room_id=args.room)
    await request("ack_board", room_id=args.room, version=board["version"])
    return {"receiver_member_id": member_id, "room_id": args.room, "board_version": board["version"]}


async def authorize_workers(args, discovered):
    """Issue one grant from a live binding. No secret goes in the output file."""
    if os.name != "posix" or not is_uuid(args.room) or not 1 <= args.hours <= 168:
        raise ConfigError("Use a POSIX host, a room UUID and a lifetime of 1 to 168 hours")
    if not 1 <= args.quota <= 32:
        raise ConfigError("The worker limit must be between 1 and 32")
    if args.max_followups is not None and not 0 <= args.max_followups <= 1000:
        raise ConfigError("Choose a follow-up limit between 0 and 1000")
    config = read_config(args.config, load_trust=False)
    if not any(i.harness_instance_id == args.install and not i.auto_approve for i in config.installs):
        raise ConfigError("Create a dedicated installation with init-install and keep auto-approval off")
    if (args.ask or args.on_join) and not args.receiver:
        raise ConfigError("Select a trusted interactive session with --receiver INSTALL SESSION")
    if args.receiver and not (args.remote_lead or args.ask or args.on_join):
        raise ConfigError("--receiver requires --remote-lead, --ask or --on-join")
    if args.remote_lead is not None and not is_uuid(args.remote_lead):
        raise ConfigError("--remote-lead must name a TeamUp member UUID")
    selected = args.lead or args.receiver
    instance, session = selected or (RECEIVER, _receiver(config).session_key)
    sessions = await call(config.socket_path, owner_key(config), "sessions", {})
    row = next((s for s in sessions["sessions"]
                if (s["harness_instance_id"], s["session_key"]) == (instance, session)), None)
    if instance == args.install or not row or (
        not row["harness"] and not (args.remote_lead and instance == RECEIVER and row["static"])
    ):
        raise ConfigError("Choose a separate local controller from teamup-client sessions")
    key, ref = _controller_access(config, instance, session, row["harness"])
    status = await call(config.socket_path, key, "binding_status", {}, ref)
    bound = status.get("bound_member")
    if status["state"] != "bound" or not bound:
        raise ConfigError("Register and bind the local controller before authorizing workers")
    if not args.lead:
        peers = [args.remote_lead.lower()] if args.remote_lead else []
        require_worker_account(status, *peers)
    if not args.on_join:
        await call(config.socket_path, key, "list_tasks", {"room_id": args.room, "limit": 1}, ref)
    controller = {**status["session"], "member_id": bound["member_id"],
                  "binding_epoch": bound["binding_epoch"]}
    authority = {"lead": controller}
    if args.on_join:
        if row["harness"] not in KINDS:
            raise ConfigError("Choose an interactive Codex, Claude Code or DSH session")
        authority = {"receiver": controller, "on_join": str(uuid4()), "max_followups": 8}
    elif args.ask:
        if row["harness"] not in KINDS:
            raise ConfigError("Choose a trusted interactive Codex, Claude Code or DSH receiver")
        roster = await call(config.socket_path, key, "list_room_members", {"room_id": args.room}, ref)
        try:
            current = membership(roster, bound["member_id"])
        except (ValueError, KeyError, TypeError):
            raise ConfigError("Choose a receiver already in this room") from None
        authority = {"receiver": controller, "ask_membership_id": current["membership_id"], "max_followups": 8}
    elif args.remote_lead:
        roster = await call(config.socket_path, key, "list_room_members", {"room_id": args.room}, ref)
        try:
            remote = remote_memberships(roster, args.remote_lead.lower(), bound["member_id"])
        except (ValueError, KeyError, TypeError):
            raise ConfigError("Choose two distinct current members with membership IDs") from None
        authority = {"receiver": controller, "remote_lead": remote, "max_followups": 8}
    if args.max_followups is not None:
        authority["max_followups"] = args.max_followups
    entries = {}
    for kind in args.allow:
        executable = discovered.get(kind)
        if not executable or not Path(executable).is_absolute():
            raise ConfigError(f"Missing executable on the local PATH for {kind}")
        home = args.homes.absolute() / kind
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        entries[kind] = {"home": str(home), "executable": executable}
    spec = {
        "install": args.install, "room_id": args.room, "workspace": str(args.workspace.absolute()),
        **authority,
        "expires_at": int(time.time()) + args.hours * 3600, "quota": args.quota,
        "invite": args.invite, "harnesses": entries,
    }
    fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(spec, stream, indent=2)
            stream.write("\n")
        Policy(config, args.output)
    except (ConfigError, OSError):
        args.output.unlink(missing_ok=True)
        raise
    return spec

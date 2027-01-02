"""The last published release can read whatever this checkout writes to the ledger (#903).

People who take an update back start the release before on the same ledger, and a restore replays it.
A release refuses the whole ledger if it holds one entry of a kind that it doesn't know. So a release
that can read a new kind comes first, and only the one after it writes that kind.
"""

import argparse
import json
import subprocess
import sys
from contextlib import suppress
from unittest.mock import patch

import teamup_server.main
from teamup_core.reconciliation_ledger import (
    _ENDED_ACCESS,
    VALID_DECISION_KINDS,
    ReconciliationLedger,
)

from tests._env import PROCESS_START_TIMEOUT, minimal_env
from tests._old_release import RELEASES, server_paths, unpack

# A kind that the last release can't read, the Server option without which nobody writes it, and why
# that is enough: {"kind": ("--option", "reason")}. The option must be off by default.
BEHIND_AN_OPTION = {}

READ = """
import json, sys
from pathlib import Path
import teamup_core
from teamup_core.reconciliation_ledger import ReconciliationLedgerError, load_and_verify_ledger

refused = {}
for ledger in Path(sys.argv[1]).iterdir():
    try:
        assert len(load_and_verify_ledger(ledger, expected_deployment_id="pilot")) == 1
    except ReconciliationLedgerError as error:
        refused[ledger.name] = str(error)
print(json.dumps([teamup_core.__file__, refused]))
"""


def off_by_default(option):
    """Whether the Server has this option and leaves it off unless somebody asks for it."""
    class Parsed(Exception):
        pass

    def stop(parser):
        raise Parsed(parser)

    with patch.object(sys, "argv", ["teamup-server"]), patch.object(argparse.ArgumentParser, "parse_args", stop):
        try:
            teamup_server.main.main()
        except Parsed as parsed:
            (parser,) = parsed.args
    with suppress(argparse.ArgumentError, SystemExit):
        on = vars(parser.parse_known_args(["--db", "x", option])[0])
        off = vars(parser.parse_known_args(["--db", "x"])[0])
        return [value for name, value in off.items() if value != on[name]] == [False]
    return False


def test_an_option_counts_only_if_it_is_off_by_default():
    assert off_by_default("--record-access-decisions")
    assert not off_by_default("--allow-private-rooms")  # on by default
    assert not off_by_default("--no-such-option")


def test_the_last_release_reads_every_kind_of_entry(tmp_path):
    name, commit = list(RELEASES.items())[-1]
    ledgers = tmp_path / "ledgers"
    for kind in VALID_DECISION_KINDS:
        # What has ended is a kind of its own: a release refuses one that it doesn't know as well.
        for access in _ENDED_ACCESS.get(kind, [None]):
            entry = f"{kind}.{access}" if access else kind
            ReconciliationLedger(ledgers / entry, "pilot").append(
                kind, {"before": [], **({"access": access} if access else {})}, "2027-01-01T00:00:00Z",
            )
    paths = server_paths(unpack(commit, tmp_path / "release"))
    result = subprocess.run(
        [sys.executable, "-c", f"import sys; sys.path[:0] = {list(map(str, paths))!r}\n{READ}", ledgers],
        env=minimal_env(), capture_output=True, text=True, timeout=PROCESS_START_TIMEOUT, check=False,
    )
    assert result.returncode == 0, result.stderr
    loaded, refused = json.loads(result.stdout)
    assert loaded.startswith(str(tmp_path)), f"not the code of {name}: {loaded}"

    new = {entry: why for entry, why in refused.items() if entry not in BEHIND_AN_OPTION}
    assert not new, (
        f"This checkout can write entries to the ledger that {name} can't read: {', '.join(sorted(new))}. "
        f"After a way back to {name}, a restore would refuse the whole ledger. Ship a release that can read them "
        "first, and write them only in the one after it. If nobody writes them without a Server option "
        "that is off by default, name them in BEHIND_AN_OPTION with the option and the reason.\n"
        + "\n".join(why for _, why in sorted(new.items()))
    )
    for entry, (option, reason) in BEHIND_AN_OPTION.items():
        assert entry in refused, f"{name} can read {entry}: take it out of BEHIND_AN_OPTION"
        assert off_by_default(option), f"{entry} needs an option that is off by default, and {option} is not"
        assert reason.strip(), f"say why {option} is enough for {entry}"

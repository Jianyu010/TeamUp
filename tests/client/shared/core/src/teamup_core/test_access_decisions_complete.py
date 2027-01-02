"""Every operation that ends access is in the reconciliation ledger, or is a stated exception (#821).

Nobody has to remember this test. It reads the schema of a new database and all SQL in the
core. A new table or column has to be classified here. A statement that can end access has to
be in a function that records a fitting ledger kind, and for an ``access`` the fitting value,
or whose callers all do. Otherwise it fails until it is recorded or listed under
``EXCEPTIONS`` with what a restore does to it
(docs/modules/server-backup.md#what-a-restore-undoes-821).

It reads the code and does not run it, so it cannot see whether a condition skips the record.
The behaviour tests cover both sides of each such condition
(tests/server/src/teamup_server/test_access_decisions_restore.py): the option and the ledger,
a member that is bound or not, a grant given or revoked, a room made private or public, and a
member that is already retired.
"""

import ast
import re
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
import teamup_core
from teamup_core.collaboration import _GRANT_ENDS, _MAINTENANCE_SCOPES, Collaboration
from teamup_core.reconciliation_ledger import _ENDED_ACCESS, VALID_DECISION_KINDS

SOURCES = sorted(Path(teamup_core.__file__).parent.glob("**/*.py"))

DISABLED = "account_disabled"
# These kinds count only with the access that they name.
PASSWORD, ADMIN, DEPLOY = (
    f"account_access_ended:{access}" for access in ("password", "account_admin", "server_deploy")
)
BINDING, MEMBER = "member_access_ended:binding", "member_access_ended:member"
# A table whose rows are different grants: the entry has to name the scope that ends.
SCOPES = {
    "operator_grants": ("console_read", "transcript_read"),
    "operator_maintenance_grants": ("maintenance_read", "logs_read"),
}
SCOPED = "account_access_ended:<scope>"
HIDDEN = {"visible_to_enabled", "visible_to_revoked", "visible_to_fenced"}
CLOSED = "private_room_closed"

# For each table that decides about access: the ledger kinds that keep the end of it, by the
# column whose change can end it. "-" stands for removing a row, "+" for adding one.
ENDS = {
    "accounts": {"-": {DISABLED}, "disabled": {DISABLED}, "password_digest": {PASSWORD}, "owner_id": {DISABLED}},
    "account_sessions": {"-": {DISABLED, PASSWORD}, "expires_at": {DISABLED, PASSWORD}, "owner_id": {DISABLED}},
    "account_session_renewals": {"-": {DISABLED, PASSWORD}, "secret_digest": {PASSWORD}},
    "account_admin_grants": {"-": {ADMIN}, "owner_id": {ADMIN}},
    "server_deploy_grants": {"-": {DEPLOY}, "owner_id": {DEPLOY}},
    "operator_grants": {"-": {SCOPED}, "owner_id": {SCOPED}, "scope": {SCOPED}, "room_id": {SCOPED}},
    "operator_maintenance_grants": {"-": {SCOPED}, "owner_id": {SCOPED}, "scope": {SCOPED}},
    "members": {"-": {MEMBER}, "token_digest": {BINDING, MEMBER, DISABLED}, "retired": {MEMBER}, "owner_id": {MEMBER}},
    "member_bindings": {"-": {MEMBER, DISABLED}, "bound": {BINDING, MEMBER}},
    "room_members": {
        "-": {"membership_revoked", MEMBER, DISABLED, *HIDDEN},
        "member_id": {"membership_revoked"}, "membership_id": {"membership_revoked"},
    },
    "retired_room_access": {"-": {CLOSED}, "through_message_id": {CLOSED}, "after_message_id": {CLOSED}},
    "rooms": {
        # The closure of a public room has no entry: a stated exception that SQL cannot show.
        "-": {CLOSED}, "visibility": {"room_made_private", "visible_to_enabled"}, "visible_to_enabled": {"visible_to_enabled"},
        "archived_at": {CLOSED}, "production_expires_us": {CLOSED}, "purged_at": {CLOSED},
    },
    "room_trusted_pool": {"-": {DISABLED}, "owner_id": {DISABLED}},
    "room_visible_to": {"-": {"visible_to_revoked", DISABLED}, "owner_id": {"visible_to_revoked"}},
    "room_visible_to_fences": {"+": {"visible_to_fenced", "visible_to_enabled"}},
    "room_invitations": {
        "-": {"invitation_finalized"},
        "status": {"invitation_finalized", CLOSED, MEMBER, DISABLED, *HIDDEN},
        "invitee_member_id": {"invitation_finalized"}, "expires_us": {"invitation_finalized"},
    },
    "revoked_accounts": {"+": {DISABLED}},
    "revoked_session_digests": {"+": {DISABLED}},
    "displaced_member_tokens": {"+": {BINDING}},
}

# Columns of the tables above that end nobody's access.
HARMLESS = {
    "accounts": {"username"},
    "account_sessions": {"token_digest", "purpose"},
    "account_session_renewals": {"token_digest"},
    "members": {"member_id", "harness_instance_id", "session_key", "role_description", "description"},
    "member_bindings": {
        "member_id", "binding_pinned", "binding_epoch", "wake_connected", "cooldown_until_us", "updated_at",
    },
    "room_members": {"room_id", "joined_after", "read_board_version", "acked_board_version", "responsibility"},
    "retired_room_access": {"member_id", "room_id"},
    "rooms": {
        "room_id", "name", "version", "rules", "protocol", "history_policy", "expired_through_message_id",
        "creator_member_id", "last_chat_at", "archive_reason", "archive_roster", "policy_revision",
        "leadership_grace_deadline_us", "frozen_trusted_pool", "revived_into_room_id", "retention_choice",
        "retention_approved_by_owner_id", "retention_policy_digest", "retention_destination",
        "frozen_visible_to",
    },
    "room_trusted_pool": {"room_id", "added_at", "added_by_owner_id"},
    "room_visible_to": {"room_id", "granted_at", "granted_by_owner_id", "granted_by_member_id", "source"},
    "room_visible_to_fences": {"room_id", "owner_id", "fenced_at_us"},
    "room_invitations": {
        "invitation_id", "room_id", "issuer_member_id", "client_request_id", "token_digest", "created_at",
        "resolved_at", "revoked_by_member_id",
    },
    "revoked_accounts": {"owner_id", "username_digest", "revoked_at"},
    "revoked_session_digests": {"token_digest", "purpose", "revoked_at"},
    "displaced_member_tokens": {
        "token_digest", "member_id", "binding_epoch", "kind", "previous_harness", "previous_session_key",
        "displaced_by_harness", "displaced_by_session_key", "at", "cooldown_until_us",
    },
}

# Tables that say nothing about who has access.
OTHER_TABLES = {
    "access_decisions", "child_rooms", "deployment_identity", "dms", "id_counters", "inbox_events",
    "leadership_heartbeats", "liveness_alert_deliveries", "liveness_alert_marks", "liveness_alerts",
    "liveness_idle", "liveness_memberships", "log_access_audit", "member_joined_events", "messages",
    "private_retention_approvals", "private_room_archives", "reconciliation_attestations",
    "reconciliation_ledger_heads", "reconciliation_ledger_losses", "room_activity", "room_change_heads", "room_change_transaction", "room_changes", "room_command_receipts",
    "room_command_secret", "room_control_notices", "room_departures", "room_invitation_requests",
    "room_leadership", "room_log", "room_membership_revisions", "room_message_additional_mentions",
    "room_pool_proposals", "room_system_lines", "room_task_schema", "room_visible_to_decisions",
    "server_running", "server_sync_metadata", "sqlite_sequence", "task_addressees", "task_assignments", "task_events",
    "task_origins", "task_outcomes", "task_participants", "task_reminders", "task_retries", "tasks",
    "transcript_access_audit", "wake_batch_slots",
    # Offers advertise availability. Only the receiving Client can authorize a launch.
    "room_worker_offers",
    # A restore ends every share that nobody has claimed, so no revoked one comes back.
    "room_shares", "room_share_fences", "room_share_owner_fences",
    # How a member came in, and which messages carry a mark. Both only shape the answer
    # ``same_account``, which gives nobody access to anything and takes none away.
    "member_origins", "message_chat_marks",
}

# (function, table, change): why no entry is needed, or what a restore undoes.
EXCEPTIONS = {
    ("update_room_visibility", "room_invitations", "status"):
        "A room made public: the restored room is private, its invitations are pending again.",
    ("confirm_trusted_pool_change", "room_trusted_pool", "-"):
        "Known gap: an account removed from the trusted accounts is trusted again.",
    ("update_trusted_pool_directly", "room_trusted_pool", "-"):
        "Known gap: an account removed from the trusted accounts is trusted again.",
    ("disable_room_visible_to", "?", "-"):
        "A hidden room opened again: the restored room is hidden, with the list of the backup.",
    ("disable_room_visible_to", "rooms", "visible_to_enabled"): "As above.",
    ("renew_account_session", "account_sessions", "expires_at"): "It only prolongs a live session.",
    ("open_local_owner_session", "account_sessions", "expires_at"):
        "It only prolongs the local owner's session, and leaves a revoked one alone.",
    ("_LIFECYCLE_SCHEMA", "room_members", "membership_id"): "A migration that gives every membership an ID.",
    ("_revive_private_room_tx", "room_visible_to_fences", "+"): "The successor room is new.",
    ("_revive_private_room_tx", "rooms", "visible_to_enabled"): "The successor room is new.",
    ("_purge_private_room_batch", "rooms", "production_expires_us"):
        "The closure is recorded with its deadline, so the restore purges the room again.",
    ("_move_room_deadlines", "rooms", "production_expires_us"):
        "It leaves out time without the Server, so no deadline passes by it. A restore uses the recorded one.",
    ("_purge_private_room_batch", "rooms", "purged_at"): "As above.",
    ("_purge_private_room_batch", "?", "-"): "As above.",
    ("_purge_account_record", "?", "-"): "It records account_disabled, which ends everything of the account.",
}
# What this ends comes from the ledger, or ends with every restore.
REPLAY = "reconcile_restored_database"


def _called(node):
    """The name that a call uses, as a method or bare; "" for anything else."""
    func = getattr(node, "func", None)
    return getattr(func, "attr", getattr(func, "id", ""))


def _statements(sql):
    """The (table, change) pairs of one SQL text; a table or column named at run time is "?"."""
    sql = re.sub(r"""["`\[](\w+)["`\]]""", r"\1", sql)
    sql = re.sub(r"\bmain\s*\.\s*", "", sql, flags=re.IGNORECASE)
    if re.match(
        r"\s*(?:DELETE\s+FROM|(?:REPLACE|INSERT(?:\s+OR\s+\w+)?)\s+INTO|UPDATE(?:\s+OR\s+\w+)?(?=\s))\s*\Z",
        sql, re.IGNORECASE,
    ):
        yield "?", "-"  # The table comes from somewhere else.
    word, flags = r"([\w?]+)", re.DOTALL | re.IGNORECASE
    found = [(table, "-") for table in re.findall(rf"\bDELETE\s+FROM\s+{word}", sql, flags)]
    for replace, table in re.findall(rf"\b(REPLACE\s+|INSERT\s+(?:OR\s+\w+\s+)?)INTO\s+{word}", sql, flags):
        found.append((table, "+"))
        if "REPLACE" in replace.upper():
            found.append((table, "-"))
    flat, before = sql, None
    while flat != before:  # A subquery has a WHERE of its own.
        flat, before = re.sub(r"\([^()]*\)", " ", flat), flat
    updates = re.findall(
        rf"\bUPDATE\s+(?:OR\s+\w+\s+)?{word}(?:\s+AS\s+\w+)?\s+SET\b(.*?)(?=\bWHERE\b|\bRETURNING\b|;|\Z)",
        flat, flags,
    ) + re.findall(
        rf"\bINTO\s+{word}\b(?:(?!\bINTO\b).)*?\bDO\s+UPDATE\s+SET\b(.*?)(?=\bWHERE\b|\bRETURNING\b|;|\Z)",
        flat, flags,
    )
    for table, assignments in updates:
        columns = re.findall(rf"(?:^|,)\s*{word}\s*=", assignments)
        found += [(table, column) for column in columns or ["?"]]
    for table, change in found:
        table, change = ("?" if "?" in name else name.lower() for name in (table, change))
        # Without a scope in its text, a statement can end the grants of every scope.
        named = [scope for scope in SCOPES.get(table, ()) if f"'{scope}'" in sql]
        for scope in named or SCOPES.get(table, ("",)):
            yield table, f"{change}:{scope}" if scope else change


def _text(node):
    """The text that an expression builds, with "?" for what is known only at run time."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else "?"
    if isinstance(node, ast.JoinedStr):
        return "".join(_text(part) for part in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _text(node.left) + _text(node.right)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        return re.sub(r"%(?:\(\w+\))?[a-z]", "?", _text(node.left))
    if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "format":
        return re.sub(r"\{[^{}]*\}", "?", _text(node.func.value))
    return "?"


class Code:
    """Which function changes what, records which ledger kinds, and is used by whom."""

    def __init__(self, texts):
        self.changes, self.kinds, self.uses = {}, {}, {}
        self.ended, self.passed = {}, {}  # which access goes to _end_grant, and to the record
        for text in texts:
            self._read(ast.parse(text), "module level")
        for name, passed in self.passed.items():
            # The same access ends and is recorded, whichever of the grants it is.
            if self.ended.get(name) == passed:
                self.kinds[name] |= {f"account_access_ended:{access}" for access in _GRANT_ENDS}
        self.kinds_of = {name: self._recorded(name, set()) for name in self.uses}

    def _read(self, node, owner):
        for child in ast.iter_child_nodes(node):
            name = owner
            if owner == "module level":
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    name = child.name  # A function inside a function belongs to the outer one.
                elif isinstance(child, ast.Assign) and isinstance(child.targets[0], ast.Name):
                    name = child.targets[0].id  # SQL in a constant belongs to whoever uses it.
            changes = self.changes.setdefault(name, set())
            kinds, uses = self.kinds.setdefault(name, set()), self.uses.setdefault(name, set())
            if isinstance(child, (ast.Constant, ast.JoinedStr, ast.BinOp, ast.Call)):
                changes.update(_statements(_text(child)))
            if isinstance(child, ast.Attribute):
                uses.add(child.attr)
            elif isinstance(child, ast.Name):
                uses.add(child.id)
            elif isinstance(child, ast.Call):
                kinds.update(self._kinds(child, name))
            self._read(child, name)

    def _kinds(self, call, name):
        """The ledger kinds of one ``_record…`` call, with the access if a kind has one."""
        called = _called(call)
        if called == "_end_grant":
            self.ended.setdefault(name, set()).add(ast.dump(call.args[2]))
        if called == "_record_account_access":
            access = call.args[2]
            if isinstance(access, ast.Constant):
                yield f"account_access_ended:{access.value}"
            else:
                self.passed.setdefault(name, set()).add(ast.dump(access))
        elif called.startswith("_record"):
            for each in call.args:
                if not isinstance(each, ast.Constant) or each.value not in VALID_DECISION_KINDS:
                    continue
                if each.value not in _ENDED_ACCESS:
                    yield each.value
                for payload in call.args:
                    if isinstance(payload, ast.Dict):
                        for key, value in zip(payload.keys, payload.values, strict=True):
                            if getattr(key, "value", None) == "access" and isinstance(value, ast.Constant):
                                yield f"{each.value}:{value.value}"

    def _recorded(self, name, seen):
        """The kinds a function writes itself or through helpers named ``_record…``."""
        if name in seen:
            return set()
        seen.add(name)
        return self.kinds[name].union(*(
            self._recorded(used, seen) for used in self.uses[name]
            if used.startswith("_record") and used in self.uses
        ))

    def unrecorded(self, exceptions):
        """Where a change ends that no function on the way recorded, as (function, table, change)."""
        found, used = set(), set()
        for function, changes in self.changes.items():
            for table, change in changes:
                what, _, scope = change.partition(":")
                if table == "?" or what == "?" and table in ENDS:
                    kinds = set()
                elif what in ENDS.get(table, ()):
                    kinds = {kind.replace("<scope>", scope) for kind in ENDS[table][what]}
                else:
                    continue
                self._follow(function, (table, change), kinds, exceptions, found, used, set())
        return found, set(exceptions) - used

    def _follow(self, function, what, kinds, exceptions, found, used, seen):
        if function in seen or function == REPLAY or self.kinds_of[function] & kinds:
            return
        seen.add(function)
        if (function, *what) in exceptions:
            used.add((function, *what))
            return
        callers = [name for name, uses in self.uses.items() if function in uses and name != function]
        if not callers:
            found.add((function, *what))
        for caller in callers:
            self._follow(caller, what, kinds, exceptions, found, used, seen)


@pytest.fixture(scope="module")
def sources():
    return [path.read_text(encoding="utf-8") for path in SOURCES]


def test_every_table_and_column_is_classified(tmp_path):
    database = tmp_path / "teamup.db"
    Collaboration(database, {}).close()
    with closing(sqlite3.connect(database)) as connection:
        schema = {
            table: {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            for (table,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    assert set(schema) == set(ENDS) | OTHER_TABLES, "classify the new table: can a change of it end access?"
    assert not set(ENDS) & OTHER_TABLES
    for table, ends in ENDS.items():
        assert schema[table] == (set(ends) - {"-", "+"}) | HARMLESS.get(table, set()), table
        assert {kind.partition(":")[0] for kind in set().union(*ends.values())} <= VALID_DECISION_KINDS


def test_every_grant_has_its_own_access_in_the_ledger():
    """A new grant or scope needs an access of its own, and the statement that ends it."""
    assert set(_GRANT_ENDS) | {"password"} == _ENDED_ACCESS["account_access_ended"]
    assert set(SCOPES["operator_maintenance_grants"]) == set(_MAINTENANCE_SCOPES)
    assert {scope for scopes in SCOPES.values() for scope in scopes} < set(_GRANT_ENDS)
    for access, sql in _GRANT_ENDS.items():
        ((table, change),) = _statements(sql)
        what, _, scope = change.partition(":")
        assert {kind.replace("<scope>", scope) for kind in ENDS[table][what]} == {
            f"account_access_ended:{access}"
        }


def test_every_operation_that_ends_access_is_recorded_or_an_exception(sources):
    found, unused = Code(sources).unrecorded(EXCEPTIONS)
    assert not found, (
        "These end access, but no ledger entry keeps that after a restore. Record them, or list them "
        f"here and in server-backup.md: {sorted(found)}"
    )
    assert not unused, f"These exceptions are no longer needed: {sorted(unused)}"


RECORDS = {"_record_account_access", "_record_binding_ended", "_record_access_ended"}


class _WithoutRecords(ast.NodeTransformer):
    """Takes every record of an ended access out of one function, however it is written."""

    def __init__(self, function):
        self.function, self.taken = function, 0

    def visit_FunctionDef(self, node):
        if node.name == self.function:
            for child in ast.walk(node):
                if _called(child) in RECORDS:
                    child.func, child.args, child.keywords = ast.Name("print"), [], []
                    self.taken += 1
        return node


RECORDING = (
    "change_password", "reset_account_password", "_revoke_grant", "_retire", "update_room_visibility",
    "bind_member", "_release_binding",
)


def test_every_function_that_records_is_tried(sources):
    recording = {
        node.name for text in sources for node in ast.walk(ast.parse(text))
        if isinstance(node, ast.FunctionDef) and node.name not in RECORDS and any(
            _called(child) in RECORDS for child in ast.walk(node)
        )
    }
    assert recording == set(RECORDING)


@pytest.mark.parametrize("call", ["self._record_binding_ended(1)", "_record_binding_ended(1)"])
def test_a_record_is_taken_out_however_it_is_called(call):
    without = _WithoutRecords("end")
    text = ast.unparse(without.visit(ast.parse(f"def end(self):\n    {call}")))
    assert without.taken == 1 and "_record" not in text


@pytest.mark.parametrize("function", RECORDING)
def test_a_record_that_is_taken_out_is_noticed(sources, function):
    changed, taken = [], 0
    for text in sources:
        if function in text:
            without = _WithoutRecords(function)
            text = ast.unparse(without.visit(ast.parse(text)))
            taken += without.taken
        changed.append(text)
    assert taken
    found, _ = Code(changed).unrecorded(EXCEPTIONS)
    assert found


@pytest.mark.parametrize("body, noticed", [
    ('connection.execute("DELETE FROM operator_grants WHERE owner_id = ?", (owner,))', True),
    ('connection.execute(f"DELETE FROM {name} WHERE owner_id = ?", (owner,))', True),
    ('connection.execute("UPDATE rooms SET name = (SELECT 1 WHERE 1), visibility = ?", (new,))', True),
    ('connection.execute("delete from operator_grants where owner_id = ?", (owner,))', True),
    ("connection.execute('DELETE FROM \"operator_grants\" WHERE owner_id = ?', (owner,))", True),
    ('connection.execute("DELETE FROM main.[members]")', True),
    ('connection.execute("update `accounts` set password_digest = ?", (new,))', True),
    ('connection.execute("DELETE FROM {} WHERE owner_id = ?".format(name), (owner,))', True),
    ('connection.execute("DELETE FROM %s" % name)', True),
    ('connection.execute("DELETE FROM " + name)', True),
    ('connection.execute("UPDATE rooms SET " + name)', True),
    ('sql = "DELETE FROM "\n    connection.execute(sql + name)', True),
    (('connection.execute("DELETE FROM server_deploy_grants")\n'
     '    self._record_account_access(connection, owner, "console_read")'), True),
    (('connection.execute("DELETE FROM server_deploy_grants")\n'
     '    self._record_account_access(connection, owner, "server_deploy")'), False),
    (("connection.execute(\"DELETE FROM operator_grants WHERE scope = 'transcript_read'\")\n"
     '    self._record_account_access(connection, owner, "console_read")'), True),
    (("connection.execute(\"DELETE FROM operator_grants WHERE scope = 'console_read'\")\n"
     '    self._record_account_access(connection, owner, "console_read")'), False),
    (('connection.execute("DELETE FROM operator_grants")\n'
     '    self._record_account_access(connection, owner, "console_read")'), True),
    ('self._end_grant(connection, owner, name)\n    self._record_account_access(connection, owner, new)', True),
    (('connection.execute("UPDATE members SET retired = 1")\n'
     '    self._record_binding_ended(connection, owner, 1)'), True),
    ('self._end_grant(connection, owner, "console_read")', True),
    ('self._end_grant(connection, owner, "logs_read")\n    self._record_ledger("private_room_closed", {}, now)', True),
    ('self._revoke_grant(connection, owner, "console_read")', False),
    ('connection.execute("UPDATE rooms SET name = ?", (new,))', False),
    ('connection.execute("INSERT INTO operator_grants (owner_id) VALUES (?)", (owner,))', False),
])
def test_a_new_operation_that_ends_access_is_noticed(sources, body, noticed):
    operation = f"def brand_new_operation(self, connection, owner, name, new, now):\n    {body}\n"
    found, _ = Code([*sources, operation]).unrecorded(EXCEPTIONS)
    assert {function for function, *_ in found} == ({"brand_new_operation"} if noticed else set())

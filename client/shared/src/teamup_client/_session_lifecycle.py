"""Session inventory and archive access through the current owner and member credentials."""

import sqlite3

from ._bindings import Session
from ._console_data import MAX_BEFORE, expected_actor, require_expected_actor
from ._protocol import is_integer, is_string, is_uuid
from ._upstream import unavailable
from .ipc import ClientError


class SessionLifecycle:
    def __init__(self, bindings, upstream, notices):
        self.bindings = bindings
        self._upstream = upstream
        self._notices = notices
        self._authorized_legacy_archives: set[str] = set()

    @staticmethod
    def retirement_receipt(profile):
        return {
            "member_id": profile["member_id"],
            "role_description": profile["role_description"],
            "retired": True,
        }

    @staticmethod
    def _retirement_capture(session):
        if session.retirement_generation is None:
            return None
        return {
            "expected_member_id": session.member_id,
            "server_generation": session.retirement_generation,
        }

    def _require_expected_actor(self, session):
        if expected_actor.get() is not None:
            require_expected_actor(self.bindings.console_id(session.identity), session)
            sessions = getattr(self.bindings, "sessions", None)
            if sessions is not None:
                current = sessions.get(session.identity)
                pending = self.bindings.pending_retirements.get(session.identity)
                if current is not session and not (current is None and pending and pending[0] is session):
                    raise ClientError("member_identity_changed", "Local actor changed")

    async def _member_request(self, session, method, path, **kwargs):
        self._require_expected_actor(session)
        binding = session.binding
        generation = session.retirement_generation
        try:
            return await self._upstream.request(method, path, binding.member_token, **kwargs)
        except ClientError as error:
            if (
                error.code in {"not_registered", "unauthorized"}
                and generation is not None
                and session.retirement_generation == generation
                and session.binding is binding
            ):
                # A confirmed remote handoff supersedes this session's pending retirement.
                transfer = await self.bindings.reconcile_displacement(session)
                if transfer is not None:
                    raise transfer from None
            raise

    async def _lookup_retirement(self, session):
        await self.bindings.verify_session_owner(session, session.owner_id)
        receipt = await self._member_request(
            session, "GET", "/members/me/retirement",
            **({"query": capture} if (capture := self._retirement_capture(session)) else {}),
        )
        await self._authorize_retirement_archive(session, receipt)
        return receipt

    async def _authorize_retirement_archive(self, session, receipt):
        # An unanswered registration may be another account's, whose retirement ends only that
        # credential (#854). A member that the session worked with is archived in any case.
        unanswered = session.member_id is None and self.bindings.account_token is not None
        if session.owner_id is None and (self.bindings.signed_in_console or unanswered):
            member_id = receipt.get("member_id")
            if receipt.get("retired") is not True or not is_uuid(member_id):
                raise unavailable()
            await self.authorize_legacy_archive(session.scope, member_id)

    async def sync_retirement(self, session):
        if retired := self.bindings.retired.get(session.identity):
            if expected_actor.get() is not None and (
                not isinstance(retired.get("member_id"), str)
                or retired["member_id"].lower() != session.member_id
            ):
                raise ClientError("member_identity_changed", "Local actor changed")
            return True
        pending = self.bindings.pending_retirements.get(session.identity)
        if pending is None:
            try:
                receipt = await self._lookup_retirement(session)
                if not await self._holds_nothing_else(session):
                    return False
            except ClientError as error:
                if expected_actor.get() is not None and error.code == "member_identity_changed":
                    raise
                return False
        else:
            pending_session, receipt = pending
            if expected_actor.get() is not None and (
                pending_session is not session or not isinstance(receipt.get("member_id"), str)
                or receipt["member_id"].lower() != session.member_id
            ):
                raise ClientError("member_identity_changed", "Local actor changed")
        self._require_expected_actor(session)
        try:
            self.bindings.archive_session(session, receipt)
        except ClientError:
            return False
        except sqlite3.Error:
            # The Server confirmed retirement. The watcher can retry the local archive.
            return True
        return True

    async def _holds_nothing_else(self, session):
        """An archived session could not come back to an unanswered connection (#854)."""
        intent = session.pending_bind
        return (
            intent is None
            or intent[1] == session.binding.member_token
            or await self.bindings.may_drop(session, intent[1])
        )

    async def retire(self, session):
        async with session.retirement:
            try:
                self._require_expected_actor(session)
                return await self._retire_session(session)
            except sqlite3.Error:
                raise unavailable() from None

    async def _retire_session(self, session):
        if retired := self.bindings.retired.get(session.identity):
            if not self.visible_retired(retired):
                raise self.bindings.member_changed_error()
            return self.retirement_receipt(retired)
        if pending := self.bindings.pending_retirements.get(session.identity):
            if expected_actor.get() is not None and (
                pending[0] is not session or not isinstance(pending[1].get("member_id"), str)
                or pending[1]["member_id"].lower() != session.member_id
            ):
                raise ClientError("member_identity_changed", "Local actor changed")
            return self.bindings.archive_session(session, pending[1])
        if session.retirement_generation is not None:
            try:
                receipt = await self._lookup_retirement(session)
            except ClientError as exc:
                if exc.code != "not_found":
                    raise
                if await self._read_retirement_generation(session) != session.retirement_generation:
                    raise ClientError("server_generation_changed", "The TeamUp Server has changed")
            else:
                self._require_expected_actor(session)
                return self.bindings.archive_session(session, receipt)
        else:
            await self._prepare_retirement(session)
        if retired := self.bindings.retired.get(session.identity):
            return self.retirement_receipt(retired)
        capture = self._retirement_capture(session)
        receipt = await self._member_request(
            session, "POST", "/members/me/retire",
            **({"body": capture} if capture else {}),
        )
        await self._authorize_retirement_archive(session, receipt)
        self._require_expected_actor(session)
        return self.bindings.archive_session(session, receipt)

    async def _prepare_retirement(self, session):
        try:
            await self.bindings.verify_member(session, self.sync_retirement)
        except ClientError as exc:
            if exc.code == "member_retired" and session.identity in self.bindings.retired:
                return
            raise
        if not await self._holds_nothing_else(session):
            raise self.bindings.unsettled_error(session)
        self._require_expected_actor(session)
        revision = session.revision
        generation = await self._read_retirement_generation(session)
        self._require_expected_actor(session)
        self.bindings.require_binding(session, revision)
        if generation is None:
            return
        self.bindings.begin_retirement(session, generation)
        # The retirement transition deliberately suspends this same binding and
        # advances its revision. Carry that owner-authorized revision forward.
        if expected_actor.get() is not None:
            expected_actor.set((self.bindings.console_id(session.identity), session.member_id,
                                session.revision, session.binding.member_token))

    async def _read_retirement_generation(self, session):
        try:
            capabilities = await self._member_request(session, "GET", "/sync/capabilities")
        except ClientError as exc:
            if exc.code != "not_found":
                raise
            return None
        generation = capabilities.get("server_generation")
        if type(capabilities.get("version")) is not int or capabilities["version"] != 1 or not (
            is_string(generation, 256)
        ):
            raise unavailable()
        return generation

    def visible_retired(self, profile):
        if not self.bindings.signed_in_console:
            return True
        owner_id = profile.get("owner_id")
        if owner_id is None:
            return profile["scope"] in self._authorized_legacy_archives
        return owner_id == self.bindings.account_owner

    async def authorize_legacy_archive(self, scope, member_id):
        await self._upstream.request(
            "GET", f"/members/{member_id}/archive", self.bindings.account_token, member_auth=False
        )
        self._authorized_legacy_archives.add(scope)

    def console_retired_sessions(self) -> list[dict]:
        return [
            {
                "id": self.bindings.console_id(identity),
                "label": identity[1],
                "harness": item["harness"],
                "member_id": item["member_id"],
                "role_description": item["role_description"],
            }
            for identity, item in sorted(self.bindings.retired.items())
            if self.visible_retired(item)
        ]

    async def console_retired_history(
        self,
        session_id: str,
        *,
        after: int | None = None,
        kind: str | None = None,
        conversation: str | None = None,
        before: int | None = None,
    ) -> dict:
        if after is not None:
            valid = (
                is_integer(after, 0, MAX_BEFORE - 1) and kind is None
                and conversation is None and before is None
            )
        elif conversation is None:
            valid = kind is None and before is None
        else:
            valid = kind in ("room", "dm") and is_uuid(conversation) and (
                before is None or is_integer(before, 1, MAX_BEFORE)
            )
        if not valid:
            raise ClientError("invalid_request", "Invalid retired history selector")
        record = next(
            (row for identity, row in self.bindings.retired.items() if self.bindings.console_id(identity) == session_id),
            None,
        )
        if record is None:
            raise ClientError("not_found", "Unknown retired session")
        from ._console_data import expected_actor
        expected = expected_actor.get()
        if expected is not None and (session_id, record["member_id"], None, None) != expected:
            if not self.visible_retired(record):
                raise ClientError("not_found", "Unknown retired session")
            raise ClientError("member_identity_changed", "Local actor changed")
        if self.bindings.signed_in_console and record.get("owner_id") is None:
            # The cached inventory entry does not establish its current account owner.
            await self.authorize_legacy_archive(record["scope"], record["member_id"])
        if expected is not None and not any(
            self.bindings.console_id(identity) == session_id and row is record
            for identity, row in self.bindings.retired.items()
        ):
            raise ClientError("member_identity_changed", "Local actor changed")
        if not self.visible_retired(record):
            raise ClientError("not_found", "Unknown retired session")
        page_size = 30
        if after is not None:
            # A retired session has no reader left to hand late notices to.
            page = self._notices.page(record["scope"], after, page_size + 1, late=False)
            return {
                "state": "ready",
                "notifications": [
                    {name: str(value) if name in {"event_id", "message_id"} else value
                     for name, value in item.items()}
                    for item in page[:page_size]
                ],
                "next_after": str(page[page_size - 1]["event_id"]) if len(page) > page_size else None,
            }
        if self.bindings.account_token is None:
            raise ClientError("unauthorized", "Sign in to view archived conversations")
        path = f'/members/{record["member_id"]}/archive'
        if conversation is None:
            listing = await self._upstream.request(
                "GET", path, self.bindings.account_token, member_auth=False
            )
            return {"state": "ready", "conversations": listing["conversations"]}
        query = {"limit": page_size + 1}
        if before is not None:
            query["before"] = before
        result = await self._upstream.request(
            "GET", f"{path}/{kind}/{conversation}/messages", self.bindings.account_token,
            query=query, member_auth=False,
        )
        rows = result["messages"]
        page = rows[-page_size:]
        return {
            "state": "ready",
            "messages": [
                {**item, "message_id": str(item["message_id"])}
                for item in page
            ],
            "older": str(page[0]["message_id"]) if len(rows) > page_size else None,
        }

    async def console_maintenance_notice(self) -> dict:
        if (token := self.bindings.account_token) is None:
            return {"state": "unsupported"}
        try:
            result = await self._upstream.request(
                "GET", "/maintenance-notice", token, member_auth=False
            )
        except ClientError as error:
            if error.code == "not_found":
                try:
                    await self._upstream.request(
                        "GET", "/auth/capabilities", token, member_auth=False,
                    )
                except ClientError as account_error:
                    error = account_error
                else:
                    return {"state": "unsupported", "reason": "server_route_missing"}
            return {"state": "unauthorized" if error.code == "unauthorized" else "unavailable"}
        if "notice" not in result:
            return {"state": "unavailable"}
        notice = result["notice"]
        if notice is not None:
            fields = ("id", "starts_at", "ends_at", "message", "outcome", "finished_at", "expires_at")
            if not isinstance(notice, dict) or any(field not in notice for field in fields):
                return {"state": "unavailable"}
            notice = {field: notice[field] for field in fields}
        return {"state": "ready", "notice": notice}

    async def console_access(self, *, private: bool = False) -> dict:
        if (token := self.bindings.account_token) is None:
            return {}
        try:
            capabilities = await self._upstream.request(
                "GET", "/auth/capabilities", token, member_auth=False
            )
        except ClientError:
            return {}
        if capabilities.get("admin") is not True:
            return {}
        if self.bindings.personal and not private:
            return {}  # A browser cannot open the socket, and there is no other way in.
        access = {"admin_url": self.bindings.server_url + "/console/"}
        if private and self._upstream.server_socket is not None:
            access["server_socket"] = str(self._upstream.server_socket)
        return access

    async def console_admin_session(self) -> dict:
        server_socket = self._upstream.server_socket
        if server_socket is None and not self.bindings.server_url.startswith("https://"):
            return {"state": "forbidden"}
        if (token := self.bindings.account_token) is None:
            return {"state": "unauthorized"}
        try:
            session = await self._upstream.request(
                "POST", "/auth/console-session", token, member_auth=False
            )
        except ClientError as error:
            state = error.code if error.code in {"unauthorized", "forbidden", "not_found"} else "unavailable"
            return {"state": state}
        return {
            "state": "ready",
            "admin_url": self.bindings.server_url + "/console/",
            "session": session,
            "server_socket": None if server_socket is None else str(server_socket),
        }

    def console_read_interrupted(self, session_id: str, revision: int | None) -> bool:
        """Distinguish a temporary verification fence from a lost read scope."""
        session = self.bindings.console_session(session_id)
        if session is None or self.bindings.suspended(session) or session.retryable_from_revision is None:
            return False
        if revision is None:
            return not session.identity_ready.is_set()
        return session.retryable_from_revision <= revision and (
            not session.identity_ready.is_set() or revision < session.revision
        )

    def _inactive_read_error(self, session: Session) -> str | None:
        if session.unbound or session.displaced_info is not None:
            return "not_found"
        if session.member_id is None:
            return None
        if self.bindings.suspended(session):
            return "not_found"
        if not session.identity_ready.is_set():
            return "unavailable" if session.retryable_from_revision is not None else "not_found"
        return None

    def console_inactive_read_errors(self) -> set[str]:
        """Classify previously confirmed readers excluded from the live inventory."""
        return {
            error for session in self.bindings.sessions.values()
            if (error := self._inactive_read_error(session)) is not None
        }

    def console_saved_binding_denied(self, members: dict[str, str | None]) -> bool:
        """Check locally observed denials for the readers of a saved Workspace."""
        unseen = set(members)
        for identity, session in self.bindings.sessions.items():
            key = self.bindings.console_id(identity)
            if key not in unseen:
                continue
            unseen.remove(key)
            if self._inactive_read_error(session) == "not_found":
                return True
            saved_member = members[key]
            if (
                session.identity_ready.is_set() and session.member_id is not None
                and isinstance(saved_member, str) and is_uuid(saved_member)
                and session.member_id != saved_member.lower()
            ):
                return True
        if not unseen:
            return False
        if any(self.bindings.console_id(identity) in unseen for identity in self.bindings.retired):
            return True
        return any(
            row["state"] == "rejected" and row["harness_instance_id"] in self.bindings.install_harnesses()
            and self.bindings.console_id((row["harness_instance_id"], row["session_key"])) in unseen
            for row in self._notices.sessions()
        )

    def session_report(self):
        rows = self._notices.sessions()
        identities = self.bindings.static_identities() | {
            (row["harness_instance_id"], row["session_key"]): row["state"]
            for row in rows
            if row["harness_instance_id"] in self.bindings.install_harnesses()
        }
        harnesses = self.bindings.static_harnesses() | {
            (row["harness_instance_id"], row["session_key"]): row["harness"] for row in rows
        }
        report = []
        owing = {
            (row["harness_instance_id"], row["session_key"])
            for row in self._notices.sessions_owing_release()
        }
        identities.update(dict.fromkeys(self.bindings.retired, "retired"))
        identities.update(dict.fromkeys(self.bindings.pending_retirements, "retired"))
        for identity, session in self.bindings.sessions.items():
            if session.retirement_generation is not None:
                identities[identity] = "retirement_pending"
            elif session.displaced_info is not None:
                identities[identity] = "displaced"
            elif session.unbound:
                identities[identity] = "unbound"
            elif session.inconsistent:
                identities[identity] = "inconsistent"
        for identity, state in sorted(identities.items()):
            lease = self.bindings.leases.get(identity)
            session = self.bindings.sessions.get(identity)
            report.append(
                {
                    "harness_instance_id": identity[0],
                    "session_key": identity[1],
                    "harness": session.kind if session is not None else harnesses.get(identity),
                    "static": self.bindings.is_static(identity),
                    **self._notices.admission_report(identity, session),
                    "state": state,
                    "attached": (
                        session.kind if lease and lease.kind == "managed-worker" and session
                        else lease.kind if lease else None
                    ),
                    "wake_capable": session is not None and self.bindings.wake_supported(session),
                    "wake": self._notices.wake(
                        *identity, server_url=self.bindings.state_profile,
                        member_id=session.member_id if session else None,
                    ),
                }
            )
            if session is not None and session.withheld:
                report[-1]["withheld"] = self.bindings.withheld_report(session)
            if session is not None and session.refused_since is not None:
                report[-1]["refused"] = {
                    "server": self.bindings.server_label, "since": session.refused_since,
                }
            if identity in owing:
                # The Server may still report this session's member as bound.
                report[-1]["server_release"] = "pending"
        return report

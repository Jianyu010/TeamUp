"""Run agent turns and judge from TeamUp state and public delivery outputs.

Room-mention scenarios resume OpenCode when the desktop recorder sees an alert.
DM scenarios resume OpenCode with the exact input delivered to its harness socket
by the production Claude Code driver.
"""

import asyncio
import re
import time
from pathlib import Path

import httpx

from .agents import OpencodeAgent, ScriptedAgent, Scrubber, Spec, Turn, write_transcript
from .stack import Stack, call
from .tasks import Task, wake


class Failure(Exception):
    """The scenario ran but its outcome is wrong."""


class BudgetExceeded(Failure):
    pass


class Run:
    def __init__(
        self,
        scenario_id: str,
        specs: list[Spec],
        options: dict,
        *,
        accounts=(),
        static_accounts=False,
    ):
        self.id = scenario_id
        self.specs = {spec.name: spec for spec in specs}
        self.options = options
        self.max_turns = options["max_turns"]
        self.deadline = time.monotonic() + options["max_seconds"]
        self.stack = Stack(list(self.specs), accounts, static_accounts=static_accounts)
        self.agents: dict = {}
        self.turns: list[Turn] = []
        self.started_turns = 0
        self.handled = {name: 0 for name in self.specs}
        self.roster = {spec.name: spec.role for spec in specs}
        self.scrub = Scrubber([])
        self.transcripts = Path(options["transcripts"])

    async def __aenter__(self):
        try:
            await self.stack.start()
            self.scrub = Scrubber(self.stack.secrets)
            for name, spec in self.specs.items():
                dev = self.stack.developers[name]
                if self.options["dry_run"]:
                    self.agents[name] = ScriptedAgent(spec, dev)
                else:
                    self.agents[name] = OpencodeAgent(
                        spec, dev, self.stack.root, self.options
                    )
            self.started = time.time()
            return self
        except BaseException:
            # __aexit__ does not run when __aenter__ raises, so every step after
            # start() must release the Server, Client daemons and temp directory.
            # Stack.stop is best effort and does not mask this error.
            await self.stack.stop()
            raise

    async def __aexit__(self, *exc):
        self.elapsed = time.time() - self.started
        self.options["collector"][self.id] = self
        await self.stack.stop()

    # --- turns ----------------------------------------------------------------

    async def turn(self, name: str, task: Task, kind: str = "setup") -> Turn:
        if self.started_turns >= self.max_turns:
            raise BudgetExceeded(f"turn cap of {self.max_turns} reached")
        if time.monotonic() > self.deadline:
            raise BudgetExceeded(
                f"wall-time cap of {self.options['max_seconds']}s reached"
            )
        self.started_turns += 1
        result = await self.agents[name].turn(kind, task.prompt, task)
        self.turns.append(result)
        path = self.transcripts / f"{self.id}-{name}.jsonl"
        write_transcript(path, result, self.scrub)
        return result

    async def phase(self, *work: tuple[str, Task]) -> list[Turn]:
        """Run these agents' tasks at the same time."""
        return list(await asyncio.gather(*(self.turn(n, t) for n, t in work)))

    # --- reading state through the public MCP surface -------------------------

    def room_id(self) -> str:
        return self._created_id("teamup_create_room", "room_id")

    def linked_room_id(self) -> str:
        return self._created_id("teamup_create_linked_room", "room_id")

    async def eventually(self, probe, what: str, timeout: float = 20.0):
        """Poll a state read until it returns a truthy value."""
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            if value := await probe():
                return value
            await asyncio.sleep(0.2)
        raise Failure(f"Timed out waiting for {what}. Errors: {self.turn_errors()}")

    def dm_id(self) -> str:
        return self._created_id("teamup_open_dm", "dm_id")

    def _created_id(self, operation: str, field: str) -> str:
        for turn in self.turns:
            for output in turn.output_of(operation):
                if isinstance(output.get(field), str):
                    return output[field]
        raise Failure(f"{operation} returned no {field}. Errors: {self.turn_errors()}")

    def member_id(self, name: str) -> str:
        for turn in self.turns:
            if turn.agent == name:
                for output in turn.output_of("teamup_register"):
                    if isinstance(output.get("member_id"), str):
                        return output["member_id"]
        raise Failure(f"{name} never registered")

    async def messages(self, room_id: str, reader: str) -> list[dict]:
        """Whole room history as one member sees it (the room creator sees all)."""
        return (await self.read(reader, "read_messages", room_id=room_id, limit=100))[
            "messages"
        ]

    async def dm_messages(self, dm_id: str, reader: str) -> list[dict]:
        """Read the DM as one of its participants."""
        return (await self.read(reader, "read_dm", dm_id=dm_id, limit=100))["messages"]

    async def read(self, reader: str, operation: str, **arguments) -> dict:
        async with self.stack.developers[reader].session() as session:
            failed, result = await call(session, operation, **arguments)
        if failed:
            raise Failure(f"{reader} could not {operation}: {result}")
        return result

    async def trust(self, leader: str, room_id: str, *names: str) -> None:
        """The leader's account adds the named developers' accounts to the room's
        trusted pool, so they may lead or succeed (#289). Each developer must be
        account-backed (``Run(..., accounts=...)``)."""
        groups = dict(enumerate(self.stack.accounts, start=1))
        missing = [n for n in names if not any(n in g for g in groups.values())]
        if not names or missing:
            raise Failure(f"Run.trust needs account-backed developers, not {missing or names}")
        usernames = {
            f"weekly-owner-{index}" for index, group in groups.items() if set(group) & set(names)
        }
        pool = await self.read(leader, "room_trusted_pool", room_id=room_id)
        pooled = {row.get("username") for row in pool.get("accounts", [])}
        wanted = usernames - pooled
        if not wanted:
            return
        owners = [
            row["owner_id"]
            for row in pool.get("candidate_accounts", [])
            if row.get("username") in wanted
        ]
        if len(owners) != len(wanted):
            raise Failure(f"Could not find {sorted(wanted)} among candidates: {pool}")
        token = self.stack.developers[leader].account_token
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{self.stack.port}/v1/", trust_env=False
        ) as api:
            reply = await api.post(
                f"account/rooms/{room_id}/trusted-pool",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "policy_revision": pool["policy_revision"],
                    "add_owner_ids": owners,
                    "remove_owner_ids": [],
                },
            )
        if reply.status_code != 200:
            raise Failure(f"Trusted pool update failed: {reply.text}")

    async def has_acked(self, name: str, room_id: str) -> bool:
        """TeamUp refuses reads until the member acked the current board."""
        async with self.stack.developers[name].session() as session:
            failed, result = await call(
                session, "read_messages", room_id=room_id, limit=1
            )
        if failed and "board_ack_required" not in result:
            raise Failure(f"{name} read failed: {result}")
        return not failed

    async def reachable(self, *rooms: str, names: list[str] | None = None) -> None:
        """Make these sessions wakeable in these rooms.

        The orchestrator plays the wake itself, but the Server only treats a
        member as available when its Client reports reachability `ready`
        (member-liveness.md#reachability). The harness holds a stand-in harness
        lease and grants wake for the rooms the scenario works in, so leadership
        succession and leader authority see a normal, wakeable team.
        """
        for name in names or list(self.specs):
            await self.stack.developers[name].grant_wake(*rooms)

    # --- the wake ---------------------------------------------------------------

    async def dm_prompt(self, name: str, message: dict) -> str:
        """Wait for the private frame that will resume the idle agent."""
        endpoint = self.stack.developers[name].endpoint
        try:
            prompt = await asyncio.wait_for(endpoint.dm_prompts.get(), timeout=20)
        except TimeoutError:
            raise Failure(f"{name} received no private DM prompt") from None
        if (
            message["dm_id"] not in prompt
            or message["sender_member_id"] not in prompt
            or not re.search(rf"\bmsg-{message['message_id']}\b", prompt)
            or message["text"] in prompt or "teamup_read_dm" not in prompt
        ):
            raise Failure(f"{name}'s wake prompt violated the reference-only DM contract")
        return prompt

    async def drain(self, done, watch=None, settle: float = 4.0) -> None:
        """Wake agents on new notices until `done()` returns (True, _).

        `done` is an async callable returning (finished, why_not). Stops early on
        success once started turns finish. Raises Failure otherwise.
        """
        watch = list(watch or self.specs)
        running: dict[str, asyncio.Task] = {}
        idle = 0.0
        last_check = 0.0
        finished_turn = True
        why = "not checked"
        finished = False
        try:
            while True:
                if finished_turn or not running or time.monotonic() - last_check > 5:
                    ok, why = await done()
                    last_check, finished_turn = time.monotonic(), False
                    if ok:
                        finished = True
                        return
                for name in watch:
                    count = len(self.stack.developers[name].notices())
                    if name not in running and count > self.handled[name]:
                        self.handled[name] = count
                        task = wake(self.specs[name], count, self.roster)
                        running[name] = asyncio.create_task(
                            self.turn(name, task, "wake")
                        )
                if running:
                    idle = 0.0
                    await asyncio.wait(
                        running.values(), timeout=1, return_when=asyncio.FIRST_COMPLETED
                    )
                    for name in [n for n, t in running.items() if t.done()]:
                        running.pop(name).result()
                        finished_turn = True
                else:
                    idle += 0.5
                    if idle >= settle:
                        ok, why = await done()
                        if ok:
                            finished = True
                            return
                        raise Failure(f"agents went quiet without finishing: {why}")
                    await asyncio.sleep(0.5)
        finally:
            # On success let started turns finish so transcripts and metrics are
            # whole; no new wake starts. On failure stop them.
            if not finished:
                for task in running.values():
                    task.cancel()
            await asyncio.gather(*running.values(), return_exceptions=True)

    def turn_errors(self) -> str:
        return "; ".join(
            f"{t.agent}/{t.kind}: {t.error}" for t in self.turns if t.error
        )

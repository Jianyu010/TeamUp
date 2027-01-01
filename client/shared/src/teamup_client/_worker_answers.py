"""Durable finished turns. A null body is a pending failure notice."""

import time
from contextlib import contextmanager
from dataclasses import dataclass, field

LIFETIME = 7 * 24 * 60 * 60


@dataclass(frozen=True)
class Answer:
    task: str
    event: int
    number: int
    install: str
    room: str
    lead: str
    member: str
    profile: str
    account: str
    finished: float
    text: str | None = field(repr=False)

    @property
    def key(self):
        return f"wake-{self.event}" if self.event else f"worker-{self.task}"

    @property
    def notice_key(self):
        return f"answer-{self.event or self.task}"

    def expired(self, db):
        finished, = db.execute("SELECT finished FROM answers WHERE task=?", (self.task,)).fetchone()
        return time.time() >= finished + LIFETIME

    async def queue(self, commands, *, give_up=False):
        return await commands.worker_answer(
            self.profile, self.account, self.member, self.room, self.key, give_up=give_up,
        )


def initialize(db):
    db.execute("PRAGMA secure_delete = ON")
    db.execute("""
        CREATE TABLE IF NOT EXISTS answers (
            task TEXT PRIMARY KEY, event INTEGER NOT NULL, number INTEGER NOT NULL,
            install TEXT NOT NULL, room TEXT NOT NULL, lead TEXT NOT NULL, member TEXT NOT NULL,
            profile TEXT NOT NULL, account TEXT NOT NULL, finished REAL NOT NULL, text TEXT
        )
    """)


def pending(db):
    return [Answer(*row) for row in db.execute(
        "SELECT task,event,number,install,room,lead,member,profile,account,finished,text FROM answers"
    )]


@contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.execute("COMMIT")
    finally:
        if db.in_transaction:
            db.execute("ROLLBACK")


def save(db, answer):
    with transaction(db):
        db.execute("""
            INSERT INTO answers(task,event,number,install,room,lead,member,profile,account,finished,text)
            VALUES (:task,:event,:number,:install,:room,:lead,:member,:profile,:account,:finished,:text)
        """, vars(answer))
        db.execute("""
            UPDATE launches SET state='active', pid=NULL, pgid=NULL, started=NULL, reply_event=NULL
            WHERE task=?
        """, (answer.task,))


def settle(db, answer, *, delivered=False, notify=False):
    with transaction(db):
        if answer.event:
            db.execute("UPDATE replies SET state=? WHERE task=? AND event=?",
                       ("sent" if delivered else "blocked", answer.task, answer.event))
        if notify:
            db.execute("UPDATE answers SET text=NULL WHERE task=?", (answer.task,))
        else:
            db.execute("DELETE FROM answers WHERE task=?", (answer.task,))

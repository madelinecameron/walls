"""Requests to the owner. Walls never contacts the owner itself: a request goes to the decision
deck intake of hermes-scripts (`decision_intake.py`), which sends back anything that is not a
hard stop in the registry's ops/DELEGATION.md, and otherwise merges it into an open card for the
same action_key or opens one. The work that asked keeps going; its answer arrives later through
the resume hook."""

import asyncio
import json
import os
import shlex
import subprocess
from datetime import datetime
from typing import Any

from .config import Settings
from .db import Database
from .errors import WallError
from .scrub import scrub

SOURCE = "walls"
WAITING = "pending"


class OwnerError(WallError):
    pass


def _run(command: list[str], stdin: str | None = None) -> str:
    done = subprocess.run(
        command, check=False, input=stdin, capture_output=True, text=True, timeout=60
    )
    if done.returncode:
        raise OwnerError(f"the intake failed: {done.stderr[-500:]}")
    return done.stdout


def _intake(settings: Settings, *args: str) -> list[str]:
    return [os.path.expanduser(part) for part in shlex.split(settings.owner_intake_command)] + [
        *args
    ]


def _hooks(settings: Settings, action_key: str) -> dict[str, list[str]]:
    script = settings.owner_hook_script
    if not script:
        return {}
    return {
        "verify_hook": [script, "verify", action_key],
        "resume_hook": [script, "resume", action_key],
    }


def _scrubbed(value: Any) -> Any:
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, list):
        return [_scrubbed(item) for item in value]
    return value


async def ask(
    db: Database, settings: Settings, request: dict[str, Any], now: datetime, run: Any = _run
) -> dict[str, Any]:
    """Submit a request to the intake and record what came back. A `sent_back` or `answered`
    response carries the answer now; `card` and `merged` mean a card is open and the answer comes
    to the resume hook. Either way this returns at once. The request is saved as pending before it
    is submitted, so an answer that lands at once still finds it."""
    queued = settings.owner_intake == "queue"
    if not queued and not settings.owner_hook_script:
        raise OwnerError("set [owner] hook_script: without it an answer cannot reach this request")
    req = {k: v if k == "action_key" else _scrubbed(v) for k, v in request.items()}
    req = {**req, "source": SOURCE, **_hooks(settings, req["action_key"])}
    async with db.connect() as conn:
        if queued:
            cur = await conn.execute(
                "SELECT decision_id FROM owner_requests WHERE action_key = %s AND status = %s"
                " ORDER BY id LIMIT 1",
                (req["action_key"], WAITING),
            )
            if open_row := await cur.fetchone():
                return {"status": "merged", "decision_id": open_row["decision_id"]}
        # a request run through the command is not for Hermes to collect: it is confirmed now
        cur = await conn.execute(
            "INSERT INTO owner_requests (action_key, hard_stop, status, request, confirmed_at)"
            " VALUES (%s, %s, %s, %s, CASE WHEN %s THEN NULL ELSE now() END) RETURNING id",
            (req["action_key"], req.get("hard_stop", ""), WAITING, json.dumps(req), queued),
        )
        row_id = (await cur.fetchone())["id"]
    if queued:
        return {"status": "queued"}
    try:
        out = await asyncio.to_thread(run, _intake(settings, "submit"), json.dumps(req))
        response = json.loads(out)
    except OwnerError:
        # the intake said it failed, so no card exists; a timeout or bad reply may have made one,
        # and keeps the row for the hooks
        async with db.connect() as conn:
            await conn.execute(
                "DELETE FROM owner_requests WHERE id = %s AND status = 'pending'", (row_id,)
            )
        raise
    return await record(db, row_id, response, now, fresh=True)


async def record(
    db: Database, row_id: int, response: dict[str, Any], now: datetime, fresh: bool = False
) -> dict[str, Any]:
    """Store the intake's response on its request and confirm the row. A second call for the
    same row changes nothing (`fresh` is for `ask`, whose command-mode row is born confirmed), and confirming a withdrawal leaves the row withdrawn."""
    status = WAITING
    if response["status"] == "sent_back":
        status = "sent_back"
    elif response["status"] == "answered":
        status = response["answer"] if response["answer"] in ("approve", "decline") else "reply"
    async with db.connect() as conn:
        cur = await conn.execute(
            "SELECT status, confirmed_at FROM owner_requests WHERE id = %s FOR UPDATE", (row_id,)
        )
        row = await cur.fetchone()
        if row and (fresh or row["confirmed_at"] is None):
            # a withdrawal is only confirmed; an answer already recorded by a hook is not
            # overwritten
            if row["status"] == WAITING:
                await conn.execute(
                    """UPDATE owner_requests SET status = %s, decision_id = %s, answer = %s,
                              why = %s,
                              resolved_at = CASE WHEN %s = 'pending' THEN NULL ELSE %s END
                       WHERE id = %s""",
                    (
                        status,
                        response.get("decision_id"),
                        _scrubbed(response.get("answer")),
                        _scrubbed(response.get("why")),
                        status,
                        now,
                        row_id,
                    ),
                )
            # a submission response that comes late does not acknowledge a withdrawal
            if row["status"] != "withdrawn" or response["status"] in ("withdrawn", "none"):
                await conn.execute(
                    "UPDATE owner_requests SET confirmed_at = %s WHERE id = %s", (now, row_id)
                )
    return {
        **response,
        **({"answer": _scrubbed(response["answer"])} if "answer" in response else {}),
    }


async def resolve(
    db: Database,
    action_key: str,
    answer: str,
    text: str,
    now: datetime,
    decision_id: int | None = None,
) -> int:
    """Record the owner's answer (approve, decline, reply or withdrawn) on the pending requests
    for action_key. This is the resume hook: the work that was waiting reads it with
    `owner_requests`."""
    async with db.connect() as conn:
        cur = await conn.execute(
            """UPDATE owner_requests SET status = %s, answer = %s, resolved_at = %s
               WHERE action_key = %s AND status = %s
                 AND (%s::bigint IS NULL OR decision_id IS NULL OR decision_id = %s)""",
            (answer, scrub(text) or answer, now, action_key, WAITING, decision_id, decision_id),
        )
        return cur.rowcount


async def verify(db: Database, action_key: str) -> bool:
    """The verify hook, run after the owner approves: true while a request for action_key is
    still waiting on that answer."""
    async with db.connect() as conn:
        cur = await conn.execute(
            "SELECT 1 FROM owner_requests WHERE action_key = %s AND status = %s",
            (action_key, WAITING),
        )
        return await cur.fetchone() is not None


async def withdraw(
    db: Database, settings: Settings, action_key: str, now: datetime, run: Any = _run
) -> dict[str, Any]:
    """The question was settled elsewhere: close its card at the intake, and here too. Only a
    question Walls asked can be withdrawn."""
    if not await verify(db, action_key):
        raise OwnerError(f"no pending Walls request for {action_key}")
    if settings.owner_intake == "queue":
        async with db.connect() as conn:
            await conn.execute(
                """UPDATE owner_requests SET status = 'withdrawn', answer = 'withdrawn',
                          resolved_at = %s, confirmed_at = NULL
                   WHERE action_key = %s AND status = %s""",
                (now, action_key, WAITING),
            )
        return {"status": "queued"}
    out = await asyncio.to_thread(run, _intake(settings, "withdraw", action_key), None)
    response = json.loads(out)
    if response["status"] in ("withdrawn", "none"):
        await resolve(db, action_key, "withdrawn", "", now)
    return response


async def requests(db: Database, status: str | None = None) -> list[dict[str, Any]]:
    async with db.connect() as conn:
        cur = await conn.execute(
            """SELECT id, action_key, hard_stop, status, decision_id, answer, why, created_at,
                      resolved_at
               FROM owner_requests WHERE %(status)s::text IS NULL OR status = %(status)s
               ORDER BY id DESC LIMIT 50""",
            {"status": status},
        )
        return await cur.fetchall()


async def outbox(db: Database) -> list[dict[str, Any]]:
    """What Hermes has not confirmed, oldest first: requests to submit and withdrawals to make."""
    async with db.connect() as conn:
        cur = await conn.execute(
            """SELECT id, CASE WHEN status = 'withdrawn' THEN 'withdraw' ELSE 'request' END AS kind,
                      action_key, request
               FROM owner_requests WHERE confirmed_at IS NULL ORDER BY id"""
        )
        return await cur.fetchall()

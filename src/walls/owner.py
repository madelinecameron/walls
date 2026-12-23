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


async def _insert(
    db: Database, req: dict[str, Any], status: str, now: datetime, response: dict[str, Any]
) -> None:
    done = status != WAITING
    async with db.connect() as conn:
        await conn.execute(
            """INSERT INTO owner_requests
                 (action_key, hard_stop, status, decision_id, request, answer, why, resolved_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
            (
                req["action_key"],
                req.get("hard_stop", ""),
                status,
                response.get("decision_id"),
                json.dumps(req),
                response.get("answer"),
                response.get("why"),
                now if done else None,
            ),
        )


async def ask(
    db: Database, settings: Settings, request: dict[str, Any], now: datetime, run: Any = _run
) -> dict[str, Any]:
    """Submit a request to the intake and record what came back. A `sent_back` or `answered`
    response carries the answer now; `card` and `merged` mean a card is open and the answer comes
    to the resume hook. Either way this returns at once."""
    req = {**request, "source": SOURCE, **_hooks(settings, request["action_key"])}
    out = await asyncio.to_thread(run, _intake(settings, "submit"), json.dumps(req))
    response = json.loads(out)
    status = WAITING
    if response["status"] == "sent_back":
        status = "sent_back"
    elif response["status"] == "answered":
        status = response["answer"] if response["answer"] in ("approve", "decline") else "reply"
    await _insert(db, req, status, now, response)
    return response


async def resolve(db: Database, action_key: str, answer: str, text: str, now: datetime) -> int:
    """Record the owner's answer (approve, decline, reply or withdrawn) on the pending requests
    for action_key. This is the resume hook: the work that was waiting reads it with
    `owner_requests`."""
    async with db.connect() as conn:
        cur = await conn.execute(
            """UPDATE owner_requests SET status = %s, answer = %s, resolved_at = %s
               WHERE action_key = %s AND status = %s""",
            (answer, text or answer, now, action_key, WAITING),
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
    """The question was settled elsewhere: close its card at the intake, and here too."""
    out = await asyncio.to_thread(run, _intake(settings, "withdraw", action_key), None)
    await resolve(db, action_key, "withdrawn", "", now)
    return json.loads(out)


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

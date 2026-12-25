import argparse
import asyncio
import json
from dataclasses import replace

import httpx
import pytest

from tests.conftest import NOW
from tests.test_store import vault
from walls import cli, owner, store

KEY = "renew-credential:github-token"


class FakeIntake:
    """Stands in for hermes-scripts' decision_intake.py: no hard stop (or a reversible action) is
    sent back, an open card for the same action_key is merged into, anything else opens a card."""

    def __init__(self) -> None:
        self.cards: dict[str, str] = {}  # action_key -> source that opened it
        self.waiting: list[dict] = []
        self.withdrawn: list[str] = []

    def __call__(self, command: list[str], stdin: str | None = None) -> str:
        if command[-2] == "withdraw":
            self.withdrawn.append(command[-1])
            return json.dumps({"status": "withdrawn", "decision_id": 1})
        req = json.loads(stdin)
        if not req.get("hard_stop") or req.get("reversible"):
            return json.dumps(
                {
                    "status": "sent_back",
                    "answer": f"Take your own recommendation: {req['recommendation']}",
                    "why": "Not asked: no hard stop. Rules 2 and 4 of ops/DELEGATION.md.",
                }
            )
        self.waiting.append(req)
        if req["action_key"] in self.cards:
            return json.dumps({"status": "merged", "decision_id": 7})
        self.cards[req["action_key"]] = req["source"]
        return json.dumps({"status": "card", "decision_id": 7})


def request(**overrides):
    return {
        "action_key": KEY,
        "hard_stop": "credential",
        "recommendation": "Rotate it",
        "reason": "The token expired",
        **overrides,
    }


async def test_no_hard_stop_is_sent_back_and_the_work_completes_with_no_card(db, ai, settings):
    intake = FakeIntake()

    async def work() -> str:
        """Asks, and on a send-back takes its own recommendation and finishes the job."""
        response = await owner.ask(
            db, settings, request(hard_stop="", action_key="restart:app"), NOW, intake
        )
        assert response["status"] == "sent_back"
        await store.report_wall(db, ai, settings, vault(), NOW)
        return "done"

    assert await asyncio.wait_for(work(), 5) == "done"

    assert intake.cards == {}
    [row] = await owner.requests(db)
    assert row["status"] == "sent_back"
    assert "Take your own recommendation: Rotate it" in row["answer"]
    assert "no hard stop" in row["why"]
    async with db.connect() as conn:
        cur = await conn.execute("SELECT count(*) AS n FROM walls")
        assert (await cur.fetchone())["n"] == 1


async def test_a_match_with_another_sources_card_attaches_to_it(db, settings):
    intake = FakeIntake()
    intake.cards[KEY] = "foreman"

    response = await owner.ask(db, settings, request(), NOW, intake)

    assert response == {"status": "merged", "decision_id": 7}
    assert intake.cards == {KEY: "foreman"}
    assert intake.waiting[0]["source"] == "walls"
    [row] = await owner.requests(db, "pending")
    assert row["decision_id"] == 7


async def test_request_carries_the_source_and_hooks(db, settings):
    intake = FakeIntake()
    await owner.ask(db, settings, request(source="other"), NOW, intake)

    sent = intake.waiting[0]
    assert sent["source"] == "walls"
    assert sent["verify_hook"] == ["walls_hook.py", "verify", KEY]
    assert sent["resume_hook"] == ["walls_hook.py", "resume", KEY]


async def test_after_a_tap_the_verify_hook_runs_and_the_work_resumes(
    db, ai, settings, database_url, monkeypatch
):
    await owner.ask(db, settings, request(), NOW, FakeIntake())
    live = replace(settings, database_url=database_url)
    hook = argparse.Namespace(action_key=KEY)

    async def blocked_work():
        """Waits on the owner, then goes on to report a wall."""
        while await owner.requests(db, "pending"):
            await asyncio.sleep(0.05)
        [row] = await owner.requests(db)
        return row["status"], await store.report_wall(db, ai, settings, vault(), NOW)

    work = asyncio.create_task(blocked_work())
    await asyncio.sleep(0.1)
    assert not work.done()

    # the deck's hooks: verify after the tap, then resume with the answer in the environment
    monkeypatch.setenv("DECISION_ANSWER", "approve")
    monkeypatch.setenv("DECISION_TEXT", "")
    monkeypatch.setenv("DECISION_ID", "7")
    hook.command = "owner-verify"
    await asyncio.to_thread(cli._owner_hook, hook, live)
    hook.command = "owner-resume"
    await asyncio.to_thread(cli._owner_hook, hook, live)

    status, wall = await asyncio.wait_for(work, 5)
    assert status == "approve"
    assert wall["wall_id"]
    hook.command = "owner-verify"
    with pytest.raises(SystemExit):  # nothing waits any more
        await asyncio.to_thread(cli._owner_hook, hook, live)


async def test_work_unrelated_to_a_pending_card_keeps_running(db, ai, settings):
    await owner.ask(db, settings, request(), NOW, FakeIntake())

    wall = await store.report_wall(db, ai, settings, vault(), NOW)

    assert wall["wall_id"]
    [row] = await owner.requests(db)
    assert row["status"] == "pending"


async def test_withdraw_closes_the_card_and_the_request(db, settings):
    intake = FakeIntake()
    await owner.ask(db, settings, request(), NOW, intake)

    await owner.withdraw(db, settings, KEY, NOW, intake)

    assert intake.withdrawn == [KEY]
    [row] = await owner.requests(db)
    assert row["status"] == "withdrawn"


async def test_secrets_are_scrubbed_before_submit_and_storage(db, settings):
    intake = FakeIntake()
    secret = "sk-proj-abcdefghijklmnopqrstuvwxyz0123456789"

    await owner.ask(db, settings, request(reason=f"key is {secret}"), NOW, intake)

    assert secret not in json.dumps(intake.waiting)
    async with db.connect() as conn:
        cur = await conn.execute("SELECT request::text AS r FROM owner_requests")
        assert secret not in (await cur.fetchone())["r"]


async def test_an_answer_that_lands_before_the_response_is_kept(db, settings):
    class Fast(FakeIntake):
        def __call__(self, command, stdin=None):
            out = super().__call__(command, stdin)
            asyncio.run(owner.resolve(db, KEY, "decline", "no", NOW))
            return out

    await owner.ask(db, settings, request(), NOW, Fast())

    [row] = await owner.requests(db)
    assert row["status"] == "decline"


async def test_asking_needs_a_hook_script(db, settings):
    with pytest.raises(owner.OwnerError, match="hook_script"):
        await owner.ask(db, replace(settings, owner_hook_script=""), request(), NOW, FakeIntake())


async def test_a_stale_hook_for_another_decision_leaves_the_request_pending(db, settings):
    await owner.ask(db, settings, request(), NOW, FakeIntake())  # card 7

    assert await owner.resolve(db, KEY, "approve", "", NOW, decision_id=3) == 0
    [row] = await owner.requests(db)
    assert row["status"] == "pending"


async def test_only_walls_own_pending_requests_can_be_withdrawn(db, settings):
    intake = FakeIntake()
    intake.cards[KEY] = "foreman"

    with pytest.raises(owner.OwnerError, match="no pending Walls request"):
        await owner.withdraw(db, settings, KEY, NOW, intake)
    assert intake.withdrawn == []


async def test_owner_answers_are_scrubbed(db, settings):
    secret = "sk-proj-abcdefghijklmnopqrstuvwxyz0123456789"
    await owner.ask(db, settings, request(), NOW, FakeIntake())

    await owner.resolve(db, KEY, "reply", f"use {secret}", NOW)

    [row] = await owner.requests(db)
    assert secret not in row["answer"]


async def test_a_failed_submit_leaves_no_request_but_an_uncertain_one_stays(db, settings):
    def failed(command, stdin=None):
        raise owner.OwnerError("the intake failed: boom")

    def garbled(command, stdin=None):
        return "not json"

    with pytest.raises(owner.OwnerError):
        await owner.ask(db, settings, request(), NOW, failed)
    assert await owner.requests(db) == []

    with pytest.raises(ValueError):
        await owner.ask(db, settings, request(), NOW, garbled)
    [row] = await owner.requests(db)
    assert row["status"] == "pending"


# queue mode: Hermes collects requests over HTTP

DECK = "[hidden: deck token]"
AGENT = "[hidden: agent token]"


@pytest.fixture
def queue(settings):
    return replace(settings, owner_intake="queue", owner_hook_script="", deck_token=DECK)


@pytest.fixture
async def deck(db, ai, queue):
    from tests.test_transport import start

    server, task, address = await start(db, ai, replace(queue, auth_token=AGENT))
    yield address
    server.should_exit = True
    await task


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


async def test_queue_ask_returns_queued_runs_no_command_and_fills_the_outbox(db, queue):
    def never(command, stdin=None):
        raise AssertionError("ran a command")

    assert await owner.ask(db, queue, request(), NOW, never) == {"status": "queued"}

    [item] = await owner.outbox(db)
    assert item["kind"] == "request"
    assert item["request"]["action_key"] == KEY
    assert item["request"]["source"] == "walls"


async def test_a_second_ask_for_a_pending_action_key_merges(db, queue):
    await owner.ask(db, queue, request(), NOW)

    assert (await owner.ask(db, queue, request(), NOW))["status"] == "merged"
    assert len(await owner.requests(db)) == 1


async def test_queue_withdraw_leaves_a_withdrawal_for_hermes(db, queue):
    await owner.ask(db, queue, request(), NOW)
    [item] = await owner.outbox(db)
    await owner.record(db, item["id"], {"status": "card", "decision_id": 7}, NOW)
    assert await owner.outbox(db) == []

    await owner.withdraw(db, queue, KEY, NOW)

    [row] = await owner.requests(db)
    assert row["status"] == "withdrawn"
    [out] = await owner.outbox(db)
    assert out["kind"] == "withdraw"


async def test_http_confirm_removes_a_row_from_the_outbox_and_twice_changes_nothing(
    db, queue, deck
):
    await owner.ask(db, queue, request(), NOW)
    async with httpx.AsyncClient() as http:
        [item] = (await http.get(f"{deck}/owner/outbox", headers=bearer(DECK))).json()
        # an unconfirmed row stays
        assert len((await http.get(f"{deck}/owner/outbox", headers=bearer(DECK))).json()) == 1
        url = f"{deck}/owner/requests/{item['id']}/response"
        body = {"status": "card", "decision_id": 7}
        assert (await http.post(url, json=body, headers=bearer(DECK))).status_code == 200
        await http.post(url, json=body, headers=bearer(DECK))
        assert (await http.get(f"{deck}/owner/outbox", headers=bearer(DECK))).json() == []
    [row] = await owner.requests(db)
    assert (row["status"], row["decision_id"]) == ("pending", 7)


async def test_sent_back_and_an_owner_answer_show_in_owner_requests(db, queue, deck):
    await owner.ask(db, queue, request(hard_stop="", action_key="restart:app"), NOW)
    await owner.ask(db, queue, request(), NOW)
    sent, asked = await owner.outbox(db)
    async with httpx.AsyncClient() as http:
        await http.post(
            f"{deck}/owner/requests/{sent['id']}/response",
            headers=bearer(DECK),
            json={"status": "sent_back", "answer": "Do it", "why": "no hard stop"},
        )
        await http.post(
            f"{deck}/owner/requests/{asked['id']}/response",
            headers=bearer(DECK),
            json={"status": "card", "decision_id": 7},
        )
        answer = await http.post(
            f"{deck}/owner/answers",
            headers=bearer(DECK),
            json={"action_key": KEY, "decision_id": 7, "answer": "approve", "text": "go"},
        )
    assert answer.json() == {"resolved": 1}
    rows = {r["action_key"]: r for r in await owner.requests(db)}
    assert rows["restart:app"]["status"] == "sent_back"
    assert rows[KEY]["status"] == "approve"
    assert rows[KEY]["answer"] == "go"


async def test_the_deck_routes_refuse_the_agent_token_and_no_token(deck):
    routes = [
        ("GET", "/owner/outbox"),
        ("POST", "/owner/requests/1/response"),
        ("POST", "/owner/answers"),
    ]
    async with httpx.AsyncClient() as http:
        for method, path in routes:
            agent = await http.request(method, deck + path, json={}, headers=bearer(AGENT))
            none = await http.request(method, deck + path, json={})
            assert (agent.status_code, none.status_code) == (403, 401), path


async def test_the_deck_routes_are_404_without_a_deck_token(db, ai, queue):
    from tests.test_transport import start

    server, task, address = await start(db, ai, replace(queue, deck_token="", auth_token=AGENT))
    try:
        async with httpx.AsyncClient() as http:
            res = await http.get(f"{address}/owner/outbox", headers=bearer(AGENT))
        assert res.status_code == 404
    finally:
        server.should_exit = True
        await task


async def test_confirming_a_withdrawal_leaves_the_row_withdrawn(db, queue):
    await owner.ask(db, queue, request(), NOW)
    [item] = await owner.outbox(db)
    await owner.record(db, item["id"], {"status": "card", "decision_id": 7}, NOW)
    await owner.withdraw(db, queue, KEY, NOW)
    [out] = await owner.outbox(db)

    for status in ("withdrawn", "none"):
        await owner.record(db, out["id"], {"status": status}, NOW)
        [row] = await owner.requests(db)
        assert row["status"] == "withdrawn"
    assert await owner.outbox(db) == []


async def test_replaying_a_confirmed_response_changes_nothing(db, queue):
    from datetime import timedelta

    await owner.ask(db, queue, request(hard_stop="", action_key="restart:app"), NOW)
    [item] = await owner.outbox(db)
    sent_back = {"status": "sent_back", "answer": "Do it", "why": "no hard stop"}
    await owner.record(db, item["id"], sent_back, NOW)
    [first] = await owner.requests(db)

    await owner.record(db, item["id"], sent_back, NOW + timedelta(hours=1))

    assert await owner.requests(db) == [first]


async def test_a_late_submission_response_does_not_confirm_a_withdrawal(db, queue):
    await owner.ask(db, queue, request(), NOW)
    [item] = await owner.outbox(db)
    await owner.withdraw(db, queue, KEY, NOW)

    await owner.record(db, item["id"], {"status": "card", "decision_id": 7}, NOW)

    [out] = await owner.outbox(db)
    assert out["kind"] == "withdraw"


async def test_credential_action_keys_are_kept_as_given(db, queue):
    keys = [
        "credential:madelinecameron/doctor#1/vm-read",
        "credential:madelinecameron/doctor#2/vm-read",
    ]
    for key in keys:
        assert (await owner.ask(db, queue, request(action_key=key), NOW))["status"] == "queued"

    assert sorted(row["action_key"] for row in await owner.requests(db)) == keys

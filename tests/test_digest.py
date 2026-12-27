import asyncio
import json
from dataclasses import replace
from datetime import timedelta

import httpx
import pytest

from tests.conftest import NOW
from tests.test_store import vault
from walls import digest, store

MONDAY_6AM = NOW.replace(hour=6)


class FakeWebhook:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.requests: list[httpx.Request] = []
        self.down = False
        self.reply: dict | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            return httpx.Response(503)
        self.requests.append(request)
        self.sent.append(json.loads(request.content))
        if self.reply is None:
            return httpx.Response(204)
        return httpx.Response(200, json=self.reply)


@pytest.fixture
def webhook() -> FakeWebhook:
    return FakeWebhook()


@pytest.fixture
def http(webhook: FakeWebhook) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(webhook))


async def seed(db, ai, settings, times, **overrides):
    for _ in range(times):
        await store.report_wall(db, ai, settings, vault(**overrides), NOW)


async def test_sends_once_per_week_to_the_webhook(db, ai, settings, webhook, http):
    await seed(db, ai, settings, 1)

    assert await digest.run_if_due(db, ai, settings, http, NOW) == digest.week_key(NOW)
    assert await digest.run_if_due(db, ai, settings, http, NOW) is None
    assert len(webhook.sent) == 1
    request = webhook.requests[0]
    assert str(request.url) == settings.digest_webhook_url
    assert request.headers["authorization"] == "Bearer key"
    assert webhook.sent[0]["to"] == [settings.digest_to]
    assert webhook.sent[0]["type"] == "DIGEST"

    later = NOW + timedelta(days=7)
    assert await digest.run_if_due(db, ai, settings, http, later) == digest.week_key(later)


async def test_records_the_message_id_the_receiver_returns(db, ai, settings, webhook, http):
    await seed(db, ai, settings, 1)
    webhook.reply = {"message_id": "m1"}

    await digest.run_if_due(db, ai, settings, http, NOW)

    async with db.connect() as conn:
        cur = await conn.execute("SELECT mail_id FROM digests")
        assert (await cur.fetchone())["mail_id"] == "m1"


async def test_token_and_recipient_are_optional(db, ai, settings, webhook, http):
    await seed(db, ai, settings, 1)
    bare = replace(settings, digest_webhook_token="", digest_to="")

    assert await digest.run_if_due(db, ai, bare, http, NOW)
    assert "authorization" not in webhook.requests[0].headers
    assert "to" not in webhook.sent[0]


async def test_not_before_monday_morning(db, ai, settings, webhook, http):
    await seed(db, ai, settings, 1)
    assert await digest.run_if_due(db, ai, settings, http, MONDAY_6AM) is None
    assert webhook.sent == []


async def test_nothing_is_sent_before_the_first_report(db, ai, settings, webhook, http):
    assert await digest.run_if_due(db, ai, settings, http, NOW) is None
    assert webhook.sent == []


async def test_a_failed_send_is_tried_again(db, ai, settings, webhook, http):
    await seed(db, ai, settings, 1)
    webhook.down = True
    with pytest.raises(httpx.HTTPStatusError):
        await digest.run_if_due(db, ai, settings, http, NOW)

    webhook.down = False
    assert await digest.run_if_due(db, ai, settings, http, NOW)
    assert len(webhook.sent) == 1


async def test_a_retry_keeps_the_idempotency_key(db, ai, settings, webhook, http, monkeypatch):
    await seed(db, ai, settings, 1)
    send = digest.send

    async def crash_after_sending(*args):
        await send(*args)
        raise RuntimeError("crashed after the receiver accepted it")

    monkeypatch.setattr(digest, "send", crash_after_sending)
    with pytest.raises(RuntimeError):
        await digest.run_if_due(db, ai, settings, http, NOW)
    monkeypatch.setattr(digest, "send", send)
    await digest.run_if_due(db, ai, settings, http, NOW)
    await digest.run_if_due(db, ai, settings, http, NOW + timedelta(days=7))

    keys = [request.headers["idempotency-key"] for request in webhook.requests]
    assert keys[0] == keys[1] == f"walls-digest-{digest.week_key(NOW)}"
    assert keys[2] != keys[1]


async def test_two_servers_send_one_digest(db, ai, settings, webhook, http):
    await seed(db, ai, settings, 1)

    ran = await asyncio.gather(*(digest.run_if_due(db, ai, settings, http, NOW) for _ in range(2)))

    assert sorted(week is not None for week in ran) == [False, True]
    assert len(webhook.sent) == 1


async def test_suggestions_are_written_without_a_webhook(db, ai, settings, litellm, webhook, http):
    await seed(db, ai, settings, 3)
    bare = replace(settings, digest_webhook_url="", digest_webhook_token="", digest_to="")

    assert await digest.run_if_due(db, ai, bare, http, NOW) == digest.week_key(NOW)
    assert await digest.run_if_due(db, ai, bare, http, NOW) is None
    assert len(litellm.remedy_calls) == 1
    assert webhook.sent == []


async def test_only_recurring_walls_get_a_model_suggestion(db, ai, settings, litellm):
    await seed(db, ai, settings, 3)
    await seed(db, ai, settings, 2, action_needed="Press the reset button", system="printer")

    assert await digest.refresh_remedies(db, ai, settings, NOW) == 1
    assert len(litellm.remedy_calls) == 1
    assert "Rotate the Vault token" in litellm.remedy_calls[0]


async def test_suggestion_is_rewritten_only_after_the_wall_doubles(db, ai, settings, litellm):
    await seed(db, ai, settings, 3)
    await digest.refresh_remedies(db, ai, settings, NOW)

    await seed(db, ai, settings, 2)
    assert await digest.refresh_remedies(db, ai, settings, NOW) == 0

    await seed(db, ai, settings, 1)
    assert await digest.refresh_remedies(db, ai, settings, NOW) == 1
    assert len(litellm.remedy_calls) == 2


async def test_unusable_model_answer_does_not_stop_the_digest(
    db, ai, settings, litellm, webhook, http
):
    await seed(db, ai, settings, 3)
    litellm.remedy_answer = "I cannot help with that"

    assert await digest.run_if_due(db, ai, settings, http, NOW)
    assert "->" not in webhook.sent[0]["body"]["needs_you"][0]


async def test_digest_body_shows_rank_fix_and_flags(db, ai, settings):
    await seed(db, ai, settings, 3)
    near = "Rotate the Vault token and restart core services"
    await seed(db, ai, settings, 1, action_needed=near)
    await seed(db, ai, settings, 1, blocker_type="human_judgment")
    await digest.refresh_remedies(db, ai, settings, NOW)

    body = digest.compose(await digest.collect(db, settings, NOW))

    assert body["subject"] == "Walls: 2 open, 3 new, 5 reports this week"
    assert body["needs_you"][0].startswith("#1 3x [credential] vault: Rotate the Vault token")
    assert "-> permission, small: Grant renew" in body["needs_you"][0]
    assert any("possible duplicates" in line for line in body["heads_up"])
    assert any("questions for you" in line for line in body["heads_up"])


async def test_every_item_fits_the_item_limit(db, ai, settings):
    await seed(db, ai, settings, 1, action_needed="é" * 500)
    body = digest.compose(await digest.collect(db, settings, NOW))
    assert all(len(item.encode()) <= digest.ITEM_LIMIT for item in body["needs_you"])


async def test_subject_counts_one_report_in_the_singular(db, ai, settings):
    await seed(db, ai, settings, 1)
    body = digest.compose(await digest.collect(db, settings, NOW))
    assert body["subject"] == "Walls: 1 open, 1 new, 1 report this week"


async def test_a_quiet_week_says_so(db, ai, settings):
    await seed(db, ai, settings, 1)
    later = NOW + timedelta(days=14)
    body = digest.compose(await digest.collect(db, settings, later))
    assert any("No reports this week" in line for line in body["heads_up"])

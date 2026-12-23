from datetime import timedelta

from tests.conftest import NOW
from tests.test_store import vault
from walls import digest, store

MONDAY_6AM = NOW.replace(hour=6)


async def seed(db, ai, settings, times, **overrides):
    for _ in range(times):
        await store.report_wall(db, ai, settings, vault(**overrides), NOW)


async def test_refreshes_once_per_week_and_sends_nothing(db, ai, settings, litellm):
    await seed(db, ai, settings, 3)

    assert await digest.run_if_due(db, ai, settings, NOW) == digest.week_key(NOW)
    assert await digest.run_if_due(db, ai, settings, NOW) is None
    assert len(litellm.remedy_calls) == 1

    later = NOW + timedelta(days=7)
    assert await digest.run_if_due(db, ai, settings, later) == digest.week_key(later)


async def test_not_before_monday_morning(db, ai, settings):
    await seed(db, ai, settings, 1)
    assert await digest.run_if_due(db, ai, settings, MONDAY_6AM) is None


async def test_nothing_runs_before_the_first_report(db, ai, settings):
    assert await digest.run_if_due(db, ai, settings, NOW) is None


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


async def test_unusable_model_answer_does_not_stop_the_digest(db, ai, settings, litellm):
    await seed(db, ai, settings, 3)
    litellm.remedy_answer = "I cannot help with that"

    assert await digest.run_if_due(db, ai, settings, NOW)
    body = digest.compose(await digest.collect(db, settings, NOW))
    assert "->" not in body["needs_you"][0]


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

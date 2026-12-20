from datetime import timedelta

import pytest

from tests.conftest import NOW
from walls import recurrence, store
from walls.cli import parser
from walls.store import Report

DAY = timedelta(days=1)
R = NOW - 40 * DAY  # the resolution most fixtures measure around


def report(name: str) -> Report:
    return Report(
        action_needed=f"Approve the {name} deploy",
        system=name,
        blocker_type="permission",
        why_blocked="Needs an approver",
    )


async def log(db, ai, settings, name, *times):
    """Report the wall `name` once at each time and return its wall ID."""
    wall_id = None
    for at in times:
        result = await store.report_wall(db, ai, settings, report(name), at)
        wall_id = result.get("wall_id", wall_id)
    return wall_id


async def resolve(db, wall_id, at):
    async with db.connect() as conn:
        await store.resolve_wall(conn, wall_id, "Granted the role", at)


async def run(db, days=7, cutoff=NOW):
    return await recurrence.report(db, cutoff, days)


def wall_row(body, wall_id):
    return next(w for w in body["walls"] if w["wall_id"] == wall_id)


async def test_reopened_wall_uses_only_the_latest_resolution_in_both_window_sizes(db, ai, settings):
    wall_id = await log(db, ai, settings, "vault", R - 35 * DAY)
    await resolve(db, wall_id, R - 33 * DAY)
    await log(db, ai, settings, "vault", R - 32 * DAY)  # reopens once
    await resolve(db, wall_id, R - 31 * DAY)
    await log(db, ai, settings, "vault", R - 20 * DAY, R - 6 * DAY, R - DAY)  # reopens twice
    await resolve(db, wall_id, R)
    await log(db, ai, settings, "vault", R + 2 * DAY, R + 20 * DAY)

    week, month = await run(db, 7), await run(db, 30)

    assert wall_row(week, wall_id) == {
        "wall_id": wall_id,
        "blocker_type": "permission",
        "before": 2,
        "after": 1,
        "first_later_report_seconds": 2 * DAY.total_seconds(),
        "currently_open": True,
    }
    assert (wall_row(month, wall_id)["before"], wall_row(month, wall_id)["after"]) == (3, 2)
    # The 30-day windows hold 5 of the 7 reports: none counted twice, and the windows stop
    # short of the two earlier resolutions.
    assert len(week["walls"]) == len(month["walls"]) == 1
    async with db.connect() as conn:
        cur = await conn.execute("SELECT count(*) AS n FROM occurrences")
        assert (await cur.fetchone())["n"] == 7
        cur = await conn.execute("SELECT reopened_count FROM walls WHERE id = %s", (wall_id,))
        assert (await cur.fetchone())["reopened_count"] == 3  # never used as a window count
    assert week["totals"]["before"] == 2 and month["totals"]["before"] == 3


async def test_resolution_after_the_cutoff_makes_the_earlier_one_unobservable(db, ai, settings):
    wall_id = await log(db, ai, settings, "vault", R - 10 * DAY, R - 2 * DAY)
    await resolve(db, wall_id, R)
    await log(db, ai, settings, "vault", R + DAY)
    await resolve(db, wall_id, NOW - 5 * DAY)

    body = await run(db, cutoff=NOW - 10 * DAY)

    assert body["totals"]["eligible"] == 0
    assert body["totals"]["excluded"]["unobservable"] == 1
    assert body["walls"] == []


async def test_report_exactly_at_the_resolution_belongs_to_the_post_window(db, ai, settings):
    wall_id = await log(db, ai, settings, "vault", R - 10 * DAY, R - 3 * DAY)
    await resolve(db, wall_id, R)
    await log(db, ai, settings, "vault", R)

    row = wall_row(await run(db), wall_id)

    assert (row["before"], row["after"], row["first_later_report_seconds"]) == (1, 1, 0.0)


async def test_merged_pair_is_reported_once_and_not_scored(db, ai, settings):
    source = await log(db, ai, settings, "xcode", R - 10 * DAY, R - 2 * DAY)
    target = await log(db, ai, settings, "ios", R - 9 * DAY, R - 3 * DAY)
    await resolve(db, target, R)
    async with db.connect() as conn:
        await store.merge_walls(conn, source, target, NOW - DAY)

    body = await run(db)

    assert body["totals"]["eligible"] == 0
    assert body["totals"]["excluded"] == {
        **dict.fromkeys(recurrence.REASONS, 0),
        "merged_history": 1,
    }


async def test_late_sweep_counts_by_report_time_and_unplaced_stays_separate(
    db, ai, settings, litellm
):
    wall_id = await log(db, ai, settings, "vault", R - 10 * DAY, R - 3 * DAY)
    await resolve(db, wall_id, R)
    litellm.embeddings_down = True
    await log(db, ai, settings, "vault", R + DAY)

    before_sweep = await run(db)
    assert before_sweep["unplaced_reports"] == 1
    assert wall_row(before_sweep, wall_id)["after"] == 0

    litellm.embeddings_down = False
    assert await store.sweep(db, ai, settings, NOW) == 1

    after_sweep = await run(db)
    assert after_sweep["unplaced_reports"] == 0
    row = wall_row(after_sweep, wall_id)
    assert row["after"] == 1 and row["first_later_report_seconds"] == DAY.total_seconds()


async def test_zero_baseline_immature_and_unresolved_are_excluded(db, ai, settings):
    quiet = await log(db, ai, settings, "vault", R - 10 * DAY)
    await resolve(db, quiet, R)
    young = await log(db, ai, settings, "github", NOW - 12 * DAY, NOW - 5 * DAY)
    await resolve(db, young, NOW - 3 * DAY)
    await log(db, ai, settings, "sentry", NOW - 2 * DAY)

    body = await run(db)

    excluded = body["totals"]["excluded"]
    assert (excluded["no_baseline"], excluded["incomplete"], excluded["unresolved"]) == (1, 1, 1)
    assert body["totals"]["eligible"] == 0
    assert body["totals"]["later_report_fraction"] is None
    assert body["totals"]["change_per_wall_day"] is None


async def test_mature_pair_repeat_fraction_counts_walls_not_reports(db, ai, settings):
    fixed = await log(db, ai, settings, "vault", R - 10 * DAY, R - 2 * DAY)
    back = await log(db, ai, settings, "github", R - 9 * DAY, R - 3 * DAY, R - DAY)
    await resolve(db, fixed, R)
    await resolve(db, back, R)
    await log(db, ai, settings, "github", R + DAY, R + 2 * DAY, R + 3 * DAY)

    body = await run(db)

    totals = body["totals"]
    assert totals["eligible"] == 2
    assert totals["later_report_fraction"] == 0.5
    assert (totals["before"], totals["after"]) == (3, 3)
    assert totals["change_per_wall_day"] == 0.0
    assert wall_row(body, fixed)["first_later_report_seconds"] is None
    assert body["by_blocker_type"]["permission"]["eligible"] == 2
    assert body["by_blocker_type"]["unknown"]["eligible"] == 0


async def test_wall_left_out_of_a_limited_top_list_is_still_measured(db, ai, settings):
    for i in range(10):
        await log(db, ai, settings, f"busy{i}", NOW - 2 * DAY, NOW - DAY)
    quiet = await log(db, ai, settings, "vault", R - 7 * DAY, R - 2 * DAY)
    await resolve(db, quiet, R)
    await log(db, ai, settings, "vault", NOW - 3 * DAY)

    async with db.connect() as conn:
        top = await store.top_walls(conn, NOW, limit=10)
    assert quiet not in {w["id"] for w in top}

    assert wall_row(await run(db), quiet)["before"] == 2


async def snapshot(db):
    async with db.connect() as conn:
        cur = await conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename"
        )
        tables = [row["tablename"] for row in await cur.fetchall()]
        out = {}
        for table in tables:
            cur = await conn.execute(f"SELECT * FROM {table} ORDER BY 1")
            out[table] = [{k: str(v) for k, v in row.items()} for row in await cur.fetchall()]
        return out


async def test_report_changes_nothing_and_calls_nothing(db, ai, settings, litellm):
    wall_id = await log(db, ai, settings, "vault", R - 10 * DAY, R - 2 * DAY)
    await resolve(db, wall_id, R)
    litellm.embeddings_down = True
    await log(db, ai, settings, "vault", R + DAY)
    before = await snapshot(db)
    calls = (list(litellm.embed_inputs), list(litellm.remedy_calls))

    await run(db)

    assert await snapshot(db) == before
    assert (litellm.embed_inputs, litellm.remedy_calls) == calls


async def test_empty_database_reports_zero(db):
    body = await run(db)
    assert body["version"] == 1 and body["walls"] == [] and body["unplaced_reports"] == 0
    assert body["totals"]["eligible"] == 0


async def test_cutoff_after_database_time_is_refused(db):
    with pytest.raises(recurrence.RecurrenceError):
        await run(db, cutoff=NOW + 3650 * DAY)


@pytest.mark.parametrize(
    "args",
    [
        ["recurrence", "--as-of", "2026-11-01T00:00:00"],
        ["recurrence", "--as-of", "2026-11-01T00:00:00Z", "--days", "0"],
    ],
)
def test_cli_refuses_naive_cutoff_and_non_positive_days(args):
    with pytest.raises(SystemExit):
        parser().parse_args(args)


def test_cli_parses_aware_cutoff():
    args = parser().parse_args(["recurrence", "--as-of", "2026-11-01T00:00:00Z", "--days", "30"])
    assert args.as_of.utcoffset() == timedelta(0) and args.days == 30

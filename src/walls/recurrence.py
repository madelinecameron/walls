"""Did a recorded fix stop the reports? Compares occurrences in equal windows before and after
each wall's latest resolution. Read-only: one statement in a read-only transaction, so the
counts come from one snapshot. See docs/recurrence.md for what the numbers can and cannot say."""

from datetime import datetime, timedelta
from typing import Any

from .db import Database
from .metrics import BLOCKER_TYPES

VERSION = 1
UNKNOWN = "unknown"
GROUPS = (*BLOCKER_TYPES, UNKNOWN)
REASONS = (
    "unresolved",  # no resolution recorded
    "merged_history",  # other walls were merged in; when their reports moved is not recorded
    "invalid_timestamp",  # resolved before the wall existed, or after the observation time
    "unobservable",  # latest resolution is after the cutoff; the earlier one was overwritten
    "incomplete",  # wall younger than the baseline window, or post window not over by cutoff
    "no_baseline",  # no reports in the baseline window
)
NOTE = (
    "Wall state (status, latest resolution, merges) is read at observed_at, not as of the "
    "cutoff. Only the latest resolution per wall is recorded. A wall with no report after its "
    "resolution has no recorded repeat; that is not a verified fix."
)

# One statement, so the database time and every row come from the same snapshot. The outer
# join keeps one row (with no wall and no reports) when the tables are empty.
QUERY = """
SELECT now() AS observed_at, r.*
  FROM (SELECT 1) AS one
  LEFT JOIN (
        SELECT w.id AS wall_id, w.blocker_type, w.status, w.resolved_at,
               w.created_at AS wall_created_at, w.merged_into_id,
               EXISTS (SELECT 1 FROM walls m WHERE m.merged_into_id = w.id) AS merge_target,
               array_agg(o.id) FILTER (WHERE o.id IS NOT NULL) AS occurrence_ids,
               array_agg(o.created_at) FILTER (WHERE o.id IS NOT NULL) AS occurrence_times
          FROM occurrences o
          FULL JOIN walls w ON w.id = o.wall_id
         GROUP BY w.id
       ) AS r ON true
"""


class RecurrenceError(Exception):
    pass


async def read(db: Database) -> tuple[datetime, list[dict[str, Any]]]:
    """The database time and every wall with its occurrences, in one read-only transaction."""
    async with db.connect() as conn:
        await conn.execute("SET TRANSACTION READ ONLY")
        cur = await conn.execute(QUERY)
        rows = list(await cur.fetchall())
        return rows[0]["observed_at"], rows


def _summary() -> dict[str, Any]:
    return {
        "eligible": 0,
        "excluded": dict.fromkeys(REASONS, 0),
        "before": 0,
        "after": 0,
        "walls_with_later_report": 0,
        "currently_open": 0,
    }


def _finish(group: dict[str, Any], days: int) -> dict[str, Any]:
    n = group["eligible"]
    group["later_report_fraction"] = group["walls_with_later_report"] / n if n else None
    group["change_per_wall_day"] = (group["after"] - group["before"]) / (n * days) if n else None
    return group


def _classify(
    wall: dict[str, Any], times: list[datetime], cutoff: datetime, observed: datetime, span
) -> tuple[str | None, dict[str, Any] | None]:
    resolved = wall["resolved_at"]
    if resolved is None:
        return "unresolved", None
    if wall["merge_target"]:
        return "merged_history", None
    if resolved < wall["wall_created_at"] or resolved > observed:
        return "invalid_timestamp", None
    if resolved > cutoff:
        return "unobservable", None
    lifetime_start = min([wall["wall_created_at"], *times])
    if lifetime_start > resolved - span or resolved + span > cutoff:
        return "incomplete", None
    before = [t for t in times if resolved - span <= t < resolved]
    after = sorted(t for t in times if resolved <= t < resolved + span)
    if not before:
        return "no_baseline", None
    return None, {
        "wall_id": wall["wall_id"],
        "blocker_type": wall["blocker_type"] if wall["blocker_type"] in GROUPS else UNKNOWN,
        "before": len(before),
        "after": len(after),
        "first_later_report_seconds": (after[0] - resolved).total_seconds() if after else None,
        "currently_open": wall["status"] == "open",
    }


def summarize(
    observed: datetime, rows: list[dict[str, Any]], cutoff: datetime, days: int
) -> dict[str, Any]:
    if cutoff.tzinfo is None:
        raise RecurrenceError("the cutoff needs a timezone, e.g. 2026-12-01T00:00:00Z")
    if days < 1:
        raise RecurrenceError("days must be a positive whole number")
    if cutoff > observed:
        raise RecurrenceError(f"the cutoff is after the database time {observed.isoformat()}")
    span = timedelta(days=days)
    totals = _summary()
    by_type = {g: _summary() for g in GROUPS}
    walls = []
    unplaced = 0
    for row in rows:
        # Each occurrence ID counts once, and only reports made by the cutoff.
        seen = dict(zip(row["occurrence_ids"] or [], row["occurrence_times"] or [], strict=True))
        times = [t for t in seen.values() if t < cutoff]
        if row["wall_id"] is None:  # unplaced reports, or the empty-table row
            unplaced += len(times)
            continue
        if row["merged_into_id"] is not None:
            continue  # its reports moved to the canonical wall
        reason, wall = _classify(row, times, cutoff, observed, span)
        group = by_type[row["blocker_type"] if row["blocker_type"] in GROUPS else UNKNOWN]
        for summary in (totals, group):
            if reason:
                summary["excluded"][reason] += 1
                continue
            summary["eligible"] += 1
            summary["before"] += wall["before"]
            summary["after"] += wall["after"]
            summary["walls_with_later_report"] += wall["after"] > 0
            summary["currently_open"] += wall["currently_open"]
        if wall:
            walls.append(wall)
    return {
        "version": VERSION,
        "observed_at": observed.isoformat(),
        "cutoff": cutoff.isoformat(),
        "days": days,
        "note": NOTE,
        "unplaced_reports": unplaced,
        "totals": _finish(totals, days),
        "by_blocker_type": {g: _finish(s, days) for g, s in by_type.items()},
        "walls": sorted(walls, key=lambda w: w["wall_id"]),
    }


async def report(db: Database, cutoff: datetime, days: int) -> dict[str, Any]:
    observed, rows = await read(db)
    return summarize(observed, rows, cutoff, days)

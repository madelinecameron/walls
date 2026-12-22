"""Prometheus metrics read from the database on each scrape, so restarts lose nothing."""

from datetime import datetime
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import DictRow

BLOCKER_TYPES = (
    "permission",
    "credential",
    "no_tool",
    "physical_or_ui",
    "human_judgment",
    "network",
)
CLIENTS = ("claude", "codex", "other", "unknown")

# Merged walls live on in the wall they were merged into.
LIVE = "merged_into_id IS NULL"


def _client(name: str | None) -> str:
    if not name:
        return "unknown"
    return name if name in CLIENTS else "other"


async def collect(conn: AsyncConnection[DictRow]) -> dict[str, Any]:
    reported = {(b, c): 0 for b in BLOCKER_TYPES for c in CLIENTS}
    rows = await conn.execute(
        "SELECT blocker_type, client, count(*) AS n FROM occurrences GROUP BY blocker_type, client"
    )
    for row in await rows.fetchall():
        key = (row["blocker_type"], _client(row["client"]))
        if key in reported:
            reported[key] += row["n"]

    by_status = {s: dict.fromkeys(BLOCKER_TYPES, 0) for s in ("open", "resolved")}
    rows = await conn.execute(
        f"SELECT status, blocker_type, count(*) AS n FROM walls WHERE {LIVE} GROUP BY 1, 2"
    )
    for row in await rows.fetchall():
        if row["blocker_type"] in by_status.get(row["status"], {}):
            by_status[row["status"]][row["blocker_type"]] = row["n"]
    mistakes: dict[tuple[str, str, str, str], int] = {}
    rows = await conn.execute(
        """
        SELECT kind, cause, found_by, client, count(*) AS n
          FROM mistake_occurrences GROUP BY 1, 2, 3, 4
        """
    )
    for row in await rows.fetchall():
        key = (row["kind"], row["cause"], row["found_by"], _client(row["client"]))
        mistakes[key] = mistakes.get(key, 0) + row["n"]
    return {
        "reported": reported,
        "open": by_status["open"],
        "resolved": by_status["resolved"],
        "mistakes": mistakes,
    }


def render(data: dict[str, Any], now: datetime, interval_seconds: int) -> str:
    lines = [
        "# HELP walls_reported_total Wall reports agents sent, by blocker type and client.",
        "# TYPE walls_reported_total counter",
    ]
    for (blocker_type, client), n in sorted(data["reported"].items()):
        lines.append(f'walls_reported_total{{blocker_type="{blocker_type}",client="{client}"}} {n}')
    for name, help_text in (
        ("open", "Walls not yet resolved."),
        ("resolved", "Walls marked resolved and not reopened since."),
    ):
        lines += [f"# HELP walls_{name} {help_text}", f"# TYPE walls_{name} gauge"]
        for blocker_type, n in sorted(data[name].items()):
            lines.append(f'walls_{name}{{blocker_type="{blocker_type}"}} {n}')
    lines += [
        (
            "# HELP walls_mistakes_reported_total Agent mistakes reported, by kind, cause, found_by"
            " and client."
        ),
        "# TYPE walls_mistakes_reported_total counter",
    ]
    for (kind, cause, found_by, client), n in sorted(data["mistakes"].items()):
        lines.append(
            f'walls_mistakes_reported_total{{kind="{kind}",cause="{cause}",'
            f'found_by="{found_by}",client="{client}"}} {n}'
        )
    lines += [
        "# HELP walls_last_seen_timestamp_seconds When walls last read its database.",
        "# TYPE walls_last_seen_timestamp_seconds gauge",
        f"walls_last_seen_timestamp_seconds {now.timestamp():.0f}",
        "# HELP walls_expected_interval_seconds How often the database should be read.",
        "# TYPE walls_expected_interval_seconds gauge",
        f"walls_expected_interval_seconds {interval_seconds}",
    ]
    return "\n".join(lines) + "\n"

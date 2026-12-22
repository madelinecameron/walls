from walls import metrics
from walls.store import Report, report_wall

from .conftest import NOW


async def test_collect_counts_reports_open_and_resolved(db, ai, settings):
    for client, action in (
        ("claude", "Rotate the Vault token"),
        ("cursor", "Rotate the Vault token"),
        (None, "Click the approve button in the web console"),
    ):
        report = Report(
            action_needed=action,
            system="vault",
            blocker_type="credential" if "Vault" in action else "physical_or_ui",
            why_blocked="Token is dead",
            client=client,
            session_id=client,
        )
        await report_wall(db, ai, settings, report, NOW)
    async with db.connect() as conn:
        await conn.execute(
            "UPDATE walls SET status = 'resolved' WHERE blocker_type = 'physical_or_ui'"
        )
        data = await metrics.collect(conn)

    assert data["reported"][("credential", "claude")] == 1
    assert data["reported"][("credential", "other")] == 1
    assert data["reported"][("physical_or_ui", "unknown")] == 1
    assert data["open"]["credential"] == 1
    assert data["resolved"]["physical_or_ui"] == 1
    assert data["open"]["network"] == 0


def test_render_names_every_series():
    data = {
        "reported": {(b, c): 0 for b in metrics.BLOCKER_TYPES for c in metrics.CLIENTS},
        "open": dict.fromkeys(metrics.BLOCKER_TYPES, 0),
        "resolved": dict.fromkeys(metrics.BLOCKER_TYPES, 0),
        "mistakes": {},
    }
    body = metrics.render(data, NOW, 60)
    samples = [line for line in body.splitlines() if not line.startswith("#")]
    assert len(samples) == 6 * 4 + 6 + 6 + 2
    assert f"walls_last_seen_timestamp_seconds {NOW.timestamp():.0f}" in body
    assert "walls_expected_interval_seconds 60" in body
    assert body.count("# TYPE walls_reported_total counter") == 1

import pytest

from walls import digest, metrics, recurrence, store
from walls.server import build_server
from walls.store import MistakeReport, Report, report_mistake, report_wall

from .conftest import NOW


def mistake(**over):
    base = {
        "kind": "bad_command",
        "what_happened": "Gave deploy-cli with a user name in the host; deploy-cli rejects it",
        "cause": "missing_docs",
        "source": "deploy-cli",
        "found_by": "failed",
        "correct": "deploy-cli --host backoffice",
    }
    return MistakeReport(**{**base, **over})


async def top(db, **kw):
    async with db.connect() as conn:
        return await store.top_mistakes(conn, NOW, **kw)


async def test_report_is_stored_and_ranked(db, ai, settings):
    out = await report_mistake(db, ai, settings, mistake(evidence="bad host"), NOW)
    assert out["status"] == "logged"
    assert out["new_mistake"] is True
    assert out["times_seen"] == 1
    [row] = await top(db)
    assert row["cause"] == "missing_docs"
    assert row["source"] == "deploy-cli"
    assert row["correct"] == "deploy-cli --host backoffice"
    assert row["evidence"] == "bad host"
    assert row["found_by"] == {"owner": 0, "failed": 1, "agent": 0}


async def test_same_mistake_twice_counts_twice(db, ai, settings):
    await report_mistake(db, ai, settings, mistake(), NOW)
    again = await report_mistake(db, ai, settings, mistake(found_by="owner"), NOW)
    assert again["new_mistake"] is False
    assert again["times_seen"] == 2
    [row] = await top(db)
    assert row["recent"] == 2
    assert row["found_by"] == {"owner": 1, "failed": 1, "agent": 0}


async def test_different_sources_stay_separate(db, ai, settings):
    await report_mistake(db, ai, settings, mistake(), NOW)
    other = await report_mistake(db, ai, settings, mistake(source="records"), NOW)
    assert other["new_mistake"] is True
    assert len(await top(db)) == 2
    assert len(await top(db, source="records")) == 1
    assert await top(db, cause="infra") == []


@pytest.mark.parametrize(
    ("kind", "cause", "source"),
    [
        ("needless_question", "missing_context", "records"),
        ("repeated_work", "missing_context", "earlier_session"),
        ("wrong_fact", "agent_error", "none"),
    ],
)
async def test_kinds_and_causes_are_accepted(db, ai, settings, kind, cause, source):
    await report_mistake(db, ai, settings, mistake(kind=kind, cause=cause, source=source), NOW)
    [row] = await top(db)
    assert (row["kind"], row["cause"]) == (kind, cause)


async def test_mistakes_do_not_touch_walls(db, ai, settings):
    wall = Report("Rotate the Vault token", "vault", "credential", "Token is dead")
    await report_wall(db, ai, settings, wall, NOW)

    async def snapshot():
        async with db.connect() as conn:
            return (
                await store.top_walls(conn, NOW),
                (await metrics.collect(conn))["reported"],
                {**await recurrence.report(db, NOW, 7), "observed_at": None},
            )

    before = await snapshot()
    await report_mistake(db, ai, settings, mistake(), NOW)
    assert await snapshot() == before


async def test_credentials_are_scrubbed(db, ai, settings, litellm):
    secret = "ghp_" + "kM4" * 12
    await report_mistake(
        db,
        ai,
        settings,
        mistake(what_happened=f"Used token {secret} wrongly", evidence=f"auth {secret}"),
        NOW,
    )
    [row] = await top(db)
    assert secret not in row["what_happened"]
    assert secret not in row["evidence"]
    assert all(secret not in text for text in litellm.embed_inputs)


async def test_queued_while_embeddings_fail_then_placed(db, ai, settings, litellm):
    litellm.embeddings_down = True
    out = await report_mistake(db, ai, settings, mistake(), NOW)
    assert out["status"] == "queued"
    assert await top(db) == []
    litellm.embeddings_down = False
    assert await store.sweep(db, ai, settings, NOW) == 1
    assert len(await top(db)) == 1


async def test_metric_and_digest_include_mistakes(db, ai, settings):
    await report_mistake(db, ai, settings, mistake(client="claude"), NOW)
    async with db.connect() as conn:
        data = await metrics.collect(conn)
    assert data["mistakes"] == {("bad_command", "missing_docs", "failed", "claude"): 1}
    assert (
        'walls_mistakes_reported_total{kind="bad_command",cause="missing_docs",'
        'found_by="failed",client="claude"} 1'
    ) in metrics.render(data, NOW, 60)
    body = digest.compose(await digest.collect(db, settings, NOW))
    assert body["mistakes"][0].startswith("#1 1x [missing_docs] deploy-cli:")


async def test_unknown_kind_or_cause_is_rejected(db, ai, settings):
    server = build_server(db, ai, settings)
    args = {"what_happened": "Said something wrong", "source": "x", "found_by": "agent"}
    for bad in ({"kind": "oops", "cause": "unknown"}, {"kind": "wrong_fact", "cause": "nope"}):
        with pytest.raises(Exception):  # noqa: B017
            await server.call_tool("mistake_report", {**args, **bad})
    await server.call_tool("mistake_report", {**args, "kind": "wrong_fact", "cause": "unknown"})
    assert len(await top(db)) == 1


async def test_correction_recorded_before_the_window_is_still_shown(db, ai, settings):
    from datetime import timedelta

    await report_mistake(db, ai, settings, mistake(), NOW - timedelta(days=60))
    await report_mistake(db, ai, settings, mistake(correct=None), NOW)
    [row] = await top(db, window_days=30)
    assert row["recent"] == 1
    assert row["correct"] == "deploy-cli --host backoffice"


async def test_cause_filter_uses_each_report_and_repo_is_scrubbed(db, ai, settings):
    secret = "ghp_" + "bN5" * 12
    await report_mistake(db, ai, settings, mistake(cause="unknown"), NOW)
    await report_mistake(
        db, ai, settings, mistake(cause="wrong_docs", repo=f"https://{secret}@h/r"), NOW
    )
    [row] = await top(db, cause="wrong_docs")
    assert row["recent"] == 1
    assert row["cause"] == "wrong_docs"
    async with db.connect() as conn:
        cur = await conn.execute("SELECT repo FROM mistake_occurrences WHERE repo IS NOT NULL")
        assert secret not in (await cur.fetchone())["repo"]


async def test_digest_sends_when_only_mistakes_exist(db, ai, settings):
    import httpx

    sent = []

    def hook(request):
        sent.append(request)
        return httpx.Response(200, json={})

    await report_mistake(db, ai, settings, mistake(), NOW)
    async with httpx.AsyncClient(transport=httpx.MockTransport(hook)) as http:
        assert await digest.run_if_due(db, ai, settings, http, NOW)
    assert len(sent) == 1


async def test_cause_filter_shows_the_matching_report(db, ai, settings):
    from datetime import timedelta

    await report_mistake(db, ai, settings, mistake(cause="wrong_docs"), NOW - timedelta(hours=1))
    await report_mistake(db, ai, settings, mistake(cause="agent_error"), NOW)
    [row] = await top(db, cause="wrong_docs")
    assert row["cause"] == "wrong_docs"
    assert row["recent"] == 1


async def test_cause_filter_details_and_mistake_only_digest(db, ai, settings):
    await report_mistake(db, ai, settings, mistake(cause="wrong_docs", evidence="old"), NOW)
    await report_mistake(db, ai, settings, mistake(cause="agent_error", evidence="new"), NOW)
    [row] = await top(db, cause="wrong_docs")
    assert row["cause"] == "wrong_docs"
    assert row["evidence"] == "new"
    body = digest.compose(await digest.collect(db, settings, NOW))
    assert not any("No reports" in line for line in body.get("heads_up", []))


async def test_commit_hash_and_digest_in_a_mistake_are_stored_unchanged(db, ai, settings):
    text = f"Pinned {'9542d5f0123456789abcdef0123456789abcdef0'} and sha256:{'ab12' * 16}"
    await report_mistake(db, ai, settings, mistake(what_happened=text), NOW)
    [row] = await top(db)
    assert row["what_happened"] == text

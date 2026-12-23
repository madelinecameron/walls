import stat
import sys

import pytest

from walls import scrub as scrub_module
from walls.errors import WallError
from walls.scrub import FAILED, scrub
from walls.store import Report, report_wall

from .conftest import NOW

COMMIT = "9542d5f0123456789abcdef0123456789abcdef0"
DIGEST = "sha256:" + "0123456789abcdef" * 4


def report(**over) -> Report:
    base = {
        "action_needed": "Rotate the Vault token",
        "system": "vault",
        "blocker_type": "credential",
        "why_blocked": "Token is dead",
    }
    return Report(**{**base, **over})


def test_generated_token_is_hidden():
    token = "ghp_" + "aB3" * 12
    cleaned = scrub(f"Replace {token} on the server")
    assert token not in cleaned and "[hidden: " in cleaned


def test_commit_hash_and_image_digest_are_kept():
    text = f"Deployed {COMMIT} from image {DIGEST}"
    assert scrub(text) == text


def test_mailbox_key_is_hidden():
    key = "mbx_" + "xY7" * 8
    assert scrub(f"key {key} leaked") == "key [hidden: mailbox key] leaked"


def test_text_with_quotes_and_newlines_round_trips():
    text = 'He said "no"\nand left \\ here'
    assert scrub(text) == text


async def test_report_with_token_is_stored_hidden_and_not_embedded(db, ai, settings, litellm):
    token = "ghp_" + "qZ9" * 12
    await report_wall(db, ai, settings, report(why_blocked=f"token {token} expired"), NOW)
    async with db.connect() as conn:
        cur = await conn.execute("SELECT why_blocked FROM occurrences")
        [row] = await cur.fetchall()
    assert token not in row["why_blocked"] and "[hidden: " in row["why_blocked"]
    assert all(token not in text for text in litellm.embed_inputs)


async def count(db) -> int:
    async with db.connect() as conn:
        cur = await conn.execute("SELECT count(*) AS n FROM occurrences")
        return (await cur.fetchone())["n"]


async def test_missing_redactor_stores_nothing_then_recovers(
    db, ai, settings, litellm, monkeypatch, redactor
):
    monkeypatch.setenv("WALLS_REDACTOR", "/nonexistent/workplace-protocols")
    scrub_module._stop()
    with pytest.raises(WallError, match=FAILED):
        await report_wall(db, ai, settings, report(), NOW)
    assert await count(db) == 0 and litellm.embed_inputs == []

    monkeypatch.setenv("WALLS_REDACTOR", redactor)
    await report_wall(db, ai, settings, report(), NOW)
    assert await count(db) == 1


async def test_redactor_that_does_not_answer_fails_after_two_seconds(
    db, ai, settings, litellm, monkeypatch, tmp_path
):
    silent = tmp_path / "silent"
    silent.write_text(f"#!/bin/sh\nexec {sys.executable} -c 'import time; time.sleep(60)'\n")
    silent.chmod(silent.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("WALLS_REDACTOR", str(silent))
    scrub_module._stop()
    with pytest.raises(WallError, match=FAILED):
        await report_wall(db, ai, settings, report(), NOW)
    assert await count(db) == 0 and litellm.embed_inputs == []


def test_fetch_fails_on_a_wrong_sum(tmp_path, monkeypatch):
    import fetch_redactor as fr

    sums = {k: "0" * 64 for k in fr.SUMS}
    source = tmp_path / "src"
    source.mkdir()
    name = "workplace-protocols-" + fr.platform.system().lower()
    name += "-" + fr.CPUS[fr.platform.machine().lower()]
    (source / name).write_bytes(b"not the redactor")
    with pytest.raises(SystemExit, match="SHA-256"):
        fr.fetch(tmp_path / "out", sums, source.as_uri() + "/")
    assert not (tmp_path / "out" / "workplace-protocols").exists()

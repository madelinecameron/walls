import json

from tests.conftest import NOW
from tests.test_store import vault
from walls import owner, store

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


async def test_no_hard_stop_is_sent_back_and_opens_no_card(db, settings):
    intake = FakeIntake()

    response = await owner.ask(
        db, settings, request(hard_stop="", action_key="restart:app"), NOW, intake
    )

    assert response["status"] == "sent_back"
    assert intake.cards == {}
    [row] = await owner.requests(db)
    assert row["status"] == "sent_back"
    assert "Take your own recommendation: Rotate it" in row["answer"]
    assert "no hard stop" in row["why"]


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


async def test_after_a_tap_the_verify_hook_runs_and_the_work_resumes(db, settings):
    await owner.ask(db, settings, request(), NOW, FakeIntake())
    assert await owner.verify(db, KEY)

    await owner.resolve(db, KEY, "approve", "", NOW)

    [row] = await owner.requests(db)
    assert row["status"] == "approve"
    assert row["resolved_at"] is not None
    assert not await owner.verify(db, KEY)
    assert await owner.requests(db, "pending") == []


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

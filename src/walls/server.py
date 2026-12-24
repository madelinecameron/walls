import asyncio
import hmac
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

import uvicorn
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from . import digest, metrics, owner, store, tokens
from .ai import AI
from .config import Settings
from .db import Database, migrate
from .errors import WallError
from .store import MistakeReport, Report

logger = logging.getLogger(__name__)

TICK_SECONDS = 300

BlockerType = Literal[
    "permission", "credential", "no_tool", "physical_or_ui", "human_judgment", "network"
]
MistakeKind = Literal[
    "bad_command",
    "wrong_fact",
    "wrong_action",
    "misunderstood",
    "needless_question",
    "repeated_work",
]
MistakeCause = Literal[
    "outdated_tool",
    "bad_tool_output",
    "missing_docs",
    "wrong_docs",
    "infra",
    "no_way_to_check",
    "missing_context",
    "agent_error",
    "unknown",
]
FoundBy = Literal["owner", "failed", "agent"]
WallId = Annotated[int, Field(ge=1)]

# Paths served without a bearer token. Put /metrics behind the proxy's own block
# when the server is reachable from outside the host.
OPEN_PATHS = {"/healthz", "/metrics"}
# The /owner/* routes check the deck token themselves.
OWNER_PREFIX = "/owner/"
METRICS_INTERVAL_SECONDS = 60

READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)

INSTRUCTIONS = """\
A log of walls: every time an agent has to ask the human to do something by hand.

When you must ask the human to act, call wall_report, then tell them in chat as usual. The log
never replaces telling them. Never wait on it and never retry it; if it fails, carry on.

Report: an action only the human could take, such as approving a permission, supplying a
credential, clicking through a web UI or touching hardware. Use blocker_type human_judgment when
you are asking for a decision rather than an action. Do not report ordinary clarifying questions
about the task, or actions you could have done yourself.

Write action_needed as the general action, so the same wall matches next time: "Rotate the Vault
token", not "Please run vault token create on the server for me". Never include secret values.

Call mistake_report when a command you gave the human fails because it was wrong, when the
human corrects something you said or did, or when you find that you told them something wrong.
Report it right away, then correct yourself in chat as usual. Never wait on it and never retry it.
Also call it when the human says you asked something they already answered, or repeated work that
was already done. Use needless_question or repeated_work. A question only the human can answer is
not a mistake. A change of mind or a new preference is not a mistake: do not report it.
Name the tool, doc or service that misled you as the source. Set cause to agent_error when the
right information was in this session (source none), and to missing_context when it was recorded
somewhere else and you were not shown it (source: the place that had the answer). Do not blame a
tool without evidence. Never include secret values.

To ask the owner for a decision or an action only they can take, call ask_owner. It returns at
once: carry on with other work and read the answer later with owner_requests. When the answer is
sent_back, take your recommendation. If the question gets settled elsewhere, call
withdraw_owner_request.

Use wall_merge, wall_keep_separate and wall_resolve only when the human asks you to, or when you
have just built the fix they asked for. wall_progress is for the job that starts a fix: it links the
wall to the work.
"""


def _client_name(ctx: Context) -> str | None:
    params = ctx.session.client_params
    if params is None:
        return None
    name = params.client_info.name.lower()
    for known in ("claude", "codex"):
        if known in name:
            return known
    return name[:100]


def _caller(ctx: Context | None) -> tuple[str | None, str | None]:
    """The client name and MCP session id. Absent when a tool is called outside a session."""
    if ctx is None:
        return None, None
    try:
        headers = ctx.headers or {}
        return _client_name(ctx), headers.get("mcp-session-id")
    except (ValueError, AttributeError):
        return None, None


def build_server(db: Database, ai: AI, settings: Settings, lifespan: Any = None) -> MCPServer:
    mcp = MCPServer("walls", instructions=INSTRUCTIONS, lifespan=lifespan)

    @mcp.tool(annotations=WRITE)
    async def wall_report(
        action_needed: Annotated[str, Field(min_length=3, max_length=500)],
        system: Annotated[str, Field(min_length=1, max_length=100)],
        blocker_type: BlockerType,
        why_blocked: Annotated[str, Field(min_length=3, max_length=1000)],
        suggested_fix: Annotated[str | None, Field(max_length=1000)] = None,
        repo: Annotated[str | None, Field(max_length=200)] = None,
        machine: Annotated[str | None, Field(max_length=100)] = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Log that you need the human to do something by hand. Call this, then tell them in
        chat as usual.

        action_needed: the general action the human must take, e.g. "Rotate the Vault token".
        system: the product or service involved, one lowercase word if possible, e.g. "vault".
        blocker_type: permission (you lack access), credential (a secret is missing or dead),
        no_tool (no tool can do it), physical_or_ui (needs hardware or a web UI), network (cannot
        reach it), human_judgment (a decision for the human, not an action).
        why_blocked: why you could not do it yourself.
        suggested_fix: the tool or permission that would have removed this wall, if you can tell.
        repo: the repository you are working in. machine: this host's name.
        """
        client, session_id = _caller(ctx)
        report = Report(
            action_needed=action_needed,
            system=system,
            blocker_type=blocker_type,
            why_blocked=why_blocked,
            suggested_fix=suggested_fix,
            repo=repo,
            client=client,
            machine=machine,
            session_id=session_id,
        )
        try:
            return await store.report_wall(db, ai, settings, report, settings.now())
        except WallError as err:
            raise ToolError(str(err)) from err

    @mcp.tool(annotations=READ_ONLY)
    async def walls_top(
        limit: Annotated[int, Field(ge=1, le=50)] = 10,
        days: Annotated[int, Field(ge=1, le=365)] = 30,
        status: Literal["open", "resolved"] = "open",
        blocker_type: BlockerType | None = None,
        system: str | None = None,
    ) -> list[dict[str, Any]]:
        """Walls ranked by how often they were hit in the last `days`, with the fixes suggested
        for each. human_judgment walls appear only if you ask for that blocker_type."""
        async with db.connect() as conn:
            return await store.top_walls(
                conn, settings.now(), days, limit, status, blocker_type, system
            )

    @mcp.tool(annotations=WRITE)
    async def mistake_report(
        kind: MistakeKind,
        what_happened: Annotated[str, Field(min_length=3, max_length=1000)],
        cause: MistakeCause,
        source: Annotated[str, Field(min_length=1, max_length=100)],
        found_by: FoundBy,
        correct: Annotated[str | None, Field(max_length=1000)] = None,
        evidence: Annotated[str | None, Field(max_length=1000)] = None,
        suggested_fix: Annotated[str | None, Field(max_length=1000)] = None,
        repo: Annotated[str | None, Field(max_length=200)] = None,
        machine: Annotated[str | None, Field(max_length=100)] = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Log that you gave the human wrong information or they corrected you. Call this, then
        correct yourself in chat as usual. Never include secret values.

        kind: bad_command, wrong_fact, wrong_action, misunderstood, needless_question (asked
        something already answered or that you could look up) or repeated_work (redid work that
        was already done).
        what_happened: what you said or did, and what was wrong.
        correct: the right command, fact or action, once known.
        cause: outdated_tool, bad_tool_output, missing_docs, wrong_docs, infra, no_way_to_check,
        missing_context (the answer was elsewhere and nothing showed it to you), agent_error (the
        right information was in this session) or unknown.
        source: the tool, MCP server, doc, skill or service that misled you, e.g. "approve-rm".
        For missing_context, the place that had the answer, e.g. "records". "none" for
        agent_error.
        evidence: the error text or misleading line, quoted.
        found_by: owner (corrected in chat), failed (the human ran it and it failed) or agent.
        suggested_fix: the change that would have prevented it.
        repo: the repository you are working in. machine: this host's name.
        """
        client, _ = _caller(ctx)
        report = MistakeReport(
            kind=kind,
            what_happened=what_happened,
            cause=cause,
            source=source,
            found_by=found_by,
            correct=correct,
            evidence=evidence,
            suggested_fix=suggested_fix,
            repo=repo,
            client=client,
            machine=machine,
        )
        try:
            return await store.report_mistake(db, ai, settings, report, settings.now())
        except WallError as err:
            raise ToolError(str(err)) from err

    @mcp.tool(annotations=READ_ONLY)
    async def mistakes_top(
        limit: Annotated[int, Field(ge=1, le=50)] = 10,
        days: Annotated[int, Field(ge=1, le=365)] = 30,
        cause: MistakeCause | None = None,
        source: str | None = None,
    ) -> list[dict[str, Any]]:
        """Agent mistakes ranked by how often they happened in the last `days`, with cause,
        source, the latest correction, evidence, suggested fix and the count by found_by."""
        async with db.connect() as conn:
            return await store.top_mistakes(conn, settings.now(), days, limit, cause, source)

    @mcp.tool(annotations=WRITE)
    async def wall_resolve(
        wall_id: WallId, resolution: Annotated[str, Field(min_length=3, max_length=1000)]
    ) -> dict[str, Any]:
        """Mark a wall fixed and say what fixed it. If it is reported again it reopens."""
        return await _guarded(store.resolve_wall, wall_id, resolution, settings.now())

    @mcp.tool(annotations=WRITE)
    async def wall_progress(
        wall_id: WallId,
        state: Literal["fix-in-progress"],
        work_ref: Annotated[str, Field(min_length=3, max_length=500)],
    ) -> dict[str, Any]:
        """Record that a wall is being fixed, with a link to the work. The wall stays open, and
        walls_top returns its progress and work_ref."""
        return await _guarded(store.set_progress, wall_id, state, work_ref)

    @mcp.tool(annotations=WRITE)
    async def ask_owner(
        action_key: Annotated[str, Field(min_length=3, max_length=200)],
        recommendation: Annotated[str, Field(min_length=3, max_length=500)],
        reason: Annotated[str, Field(min_length=3, max_length=1000)],
        hard_stop: Annotated[str, Field(max_length=50)] = "",
        reversible: bool = False,
        question: Annotated[str | None, Field(max_length=300)] = None,
        link: Annotated[str | None, Field(max_length=500)] = None,
        expected_minutes: Annotated[int | None, Field(ge=1, le=600)] = None,
        device: Annotated[str | None, Field(max_length=100)] = None,
        app: Annotated[str | None, Field(max_length=100)] = None,
        consequence: Annotated[str | None, Field(max_length=500)] = None,
        if_no_answer: Annotated[str | None, Field(max_length=500)] = None,
        blocked_work: list[str] | None = None,
    ) -> dict[str, Any]:
        """Ask the owner through the decision deck. hard_stop is the id of a hard stop in the
        registry's ops/DELEGATION.md (empty when none applies). action_key is `<type>:<target>`,
        e.g. `renew-credential:github-token`. Returns status sent_back (no hard stop: take your
        recommendation), answered (already decided: see answer), queued, merged or card (waiting:
        carry on with other work and read the answer with owner_requests)."""
        fields = {
            "action_key": action_key,
            "recommendation": recommendation,
            "reason": reason,
            "hard_stop": hard_stop,
            "reversible": reversible,
            "question": question,
            "link": link,
            "expected_minutes": expected_minutes,
            "device": device,
            "app": app,
            "consequence": consequence,
            "if_no_answer": if_no_answer,
            "blocked_work": blocked_work or [],
        }
        request = {name: value for name, value in fields.items() if value is not None}
        try:
            return await owner.ask(db, settings, request, settings.now())
        except WallError as err:
            raise ToolError(str(err)) from err

    @mcp.tool(annotations=WRITE)
    async def withdraw_owner_request(action_key: str) -> dict[str, Any]:
        """The question was settled elsewhere: close its card on the decision deck."""
        try:
            return await owner.withdraw(db, settings, action_key, settings.now())
        except WallError as err:
            raise ToolError(str(err)) from err

    @mcp.tool(annotations=READ_ONLY)
    async def owner_requests(status: str | None = None) -> list[dict[str, Any]]:
        """Requests made with ask_owner and their answers, newest first. status: pending,
        sent_back, approve, decline, reply or withdrawn."""
        return await owner.requests(db, status)

    @mcp.tool(annotations=READ_ONLY)
    async def walls_review(
        limit: Annotated[int, Field(ge=1, le=50)] = 20,
    ) -> list[dict[str, Any]]:
        """Pairs of walls too similar to call different and not similar enough to merge alone."""
        async with db.connect() as conn:
            return await store.pending_reviews(conn, limit)

    @mcp.tool(annotations=WRITE)
    async def wall_merge(wall_id: WallId, into_wall_id: WallId) -> dict[str, Any]:
        """Merge a duplicate wall into another. Its occurrences move across."""
        return await _guarded(store.merge_walls, wall_id, into_wall_id, settings.now())

    @mcp.tool(annotations=WRITE)
    async def wall_keep_separate(wall_id: WallId, similar_id: WallId) -> dict[str, Any]:
        """Settle a walls_review pair as two different walls."""
        return await _guarded(store.keep_separate, wall_id, similar_id, settings.now())

    async def _guarded(action: Any, *args: Any) -> dict[str, Any]:
        try:
            async with db.connect() as conn:
                return await action(conn, *args)
        except WallError as err:
            raise ToolError(str(err)) from err

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_: Request) -> Response:
        try:
            async with db.connect() as conn:
                await conn.execute("SELECT 1")
        except Exception:
            logger.exception("health check failed")
            return JSONResponse({"status": "database unreachable"}, status_code=503)
        return JSONResponse({"status": "ok"})

    @mcp.custom_route("/metrics", methods=["GET"])
    async def metrics_route(_: Request) -> Response:
        try:
            async with db.connect() as conn:
                data = await metrics.collect(conn)
        except Exception:
            logger.exception("metrics read failed")
            return PlainTextResponse("database unreachable\n", status_code=503)
        body = metrics.render(data, settings.now(), METRICS_INTERVAL_SECONDS)
        return PlainTextResponse(body, media_type="text/plain; version=0.0.4")

    def _deck_denied(request: Request) -> Response | None:
        """The /owner/* routes take the deck token only: the shared agent token must not be able
        to record an answer as the owner's."""
        if not settings.deck_token:
            return JSONResponse({"error": "not found"}, status_code=404)
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            return JSONResponse(
                {"error": "missing bearer token"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        if not hmac.compare_digest(token.encode(), settings.deck_token.encode()):
            return JSONResponse({"error": "not the deck token"}, status_code=403)
        return None

    @mcp.custom_route("/owner/outbox", methods=["GET"])
    async def owner_outbox(request: Request) -> Response:
        if denied := _deck_denied(request):
            return denied
        return JSONResponse(await owner.outbox(db))

    @mcp.custom_route("/owner/requests/{row_id:int}/response", methods=["POST"])
    async def owner_response(request: Request) -> Response:
        if denied := _deck_denied(request):
            return denied
        response = await owner.record(
            db, request.path_params["row_id"], await request.json(), settings.now()
        )
        return JSONResponse(response)

    @mcp.custom_route("/owner/answers", methods=["POST"])
    async def owner_answer(request: Request) -> Response:
        if denied := _deck_denied(request):
            return denied
        body = await request.json()
        count = await owner.resolve(
            db,
            body["action_key"],
            body["answer"],
            body.get("text", ""),
            settings.now(),
            body.get("decision_id"),
        )
        return JSONResponse({"resolved": count})

    return mcp


class BearerAuth:
    """Requires `Authorization: Bearer <token>` on every HTTP request except OPEN_PATHS."""

    def __init__(self, app: ASGIApp, check: tokens.Check) -> None:
        self.app = app
        self.check = check

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] not in OPEN_PATHS:
            if scope["path"].startswith(OWNER_PREFIX):
                await self.app(scope, receive, send)
                return
            header = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
            scheme, _, token = header.partition(" ")
            if scheme.lower() != "bearer" or not token or not await self.check(token):
                response = JSONResponse(
                    {"error": "missing or wrong bearer token"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def http_app(server: MCPServer, settings: Settings, check: tokens.Check | None = None) -> ASGIApp:
    hosts = settings.allowed_hosts
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection="*" not in hosts, allowed_hosts=hosts
    )
    app = server.streamable_http_app(transport_security=security, host=settings.host)
    return BearerAuth(app, check) if check else app


async def tick_loop(db: Database, ai: AI, settings: Settings) -> None:
    """Places reports queued while embeddings were down, and refreshes remedies when due."""
    while True:
        try:
            now = settings.now()
            placed = await store.sweep(db, ai, settings, now)
            if placed:
                logger.info("placed %d queued reports", placed)
            week = await digest.run_if_due(db, ai, settings, now)
            if week:
                logger.info("refreshed remedies for %s", week)
        except Exception:
            logger.exception("background tick failed")
        await asyncio.sleep(TICK_SECONDS)


def announce(token: str, settings: Settings, headline: str) -> None:
    print(
        f"\n{headline} Agents must send it as a bearer token:\n\n"
        f"    {token}\n\n"
        "Connect an agent with:\n\n"
        f"    uvx --from git+https://github.com/madelinecameron/walls walls install claude \\\n"
        f"      --url {settings.mcp_url} --token {token}\n\n"
        "Save it now: it is not stored and won't be shown again.\n"
        "If you lose it, `walls rotate-token` replaces it.\n",
        flush=True,
    )


async def prepare(db: Database, settings: Settings) -> tokens.Check | None:
    """Migrate, then settle how agents' tokens are checked. A token made now is printed once."""
    await migrate(db)
    if not settings.auth:
        logger.warning("auth is off: anyone who can reach this server can use it")
    elif not settings.auth_token:
        token = await tokens.ensure(db)
        if token:
            announce(token, settings, "Generated an auth token.")
    return tokens.checker(db, settings)


def serve(settings: Settings) -> None:
    settings.require("database_url", "llm_url")
    db = Database(settings.database_url)
    check = asyncio.run(prepare(db, settings))
    ai = AI(settings.llm_url, settings.llm_key, settings.embedding_model, settings.remedy_model)

    @asynccontextmanager
    async def lifespan(_: MCPServer) -> AsyncGenerator[None]:
        task = asyncio.create_task(tick_loop(db, ai, settings))
        try:
            yield
        finally:
            task.cancel()
            await ai.aclose()

    app = http_app(build_server(db, ai, settings, lifespan=lifespan), settings, check)
    uvicorn.run(app, host=settings.host, port=settings.port)

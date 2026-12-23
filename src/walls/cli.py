import argparse
import asyncio
import json
import logging
import os
import secrets
from datetime import datetime
from pathlib import Path

from . import digest, install, owner, recurrence, tokens
from .config import DEFAULT_CONFIG, ConfigError, Settings
from .db import Database, migrate
from .server import announce, serve

CONFIG_TEMPLATE = """\
# walls configuration. Every setting can also come from WALLS_<NAME> in the environment,
# which wins over this file: e.g. WALLS_DATABASE_URL, WALLS_AUTH_TOKEN, WALLS_LLM_KEY.

# Postgres with the pgvector extension.
database_url = "postgresql://walls:walls@localhost:5432/walls"

[server]
host = "127.0.0.1"
port = 8797
# The URL agents use to reach this server; `walls install` hands it to harnesses.
# public_url = "https://walls.example.com/mcp"
# Host headers to accept. Add your public name; "*" turns the check off.
allowed_hosts = ["127.0.0.1:*", "localhost:*"]
# Agents must send "Authorization: Bearer <auth_token>". Without auth_token, the server
# makes one on first start, prints it once and keeps only its hash; `walls rotate-token`
# replaces it. Set auth = false to let anyone in.
@AUTH@

[llm]
# Any OpenAI-compatible API: OpenAI, LiteLLM, Ollama, vLLM.
url = "https://api.openai.com/v1"
# key = "..."
# Must return 1536-dimensional vectors.
embedding_model = "text-embedding-3-small"
remedy_model = "gpt-4.1-mini"

[matching]
match_threshold = 0.72
review_threshold = 0.65

[owner]
# Requests to the owner go to the decision deck intake of hermes-scripts.
# intake_command = "python3 ~/.hermes/scripts/decision_intake.py"
# A script in that directory that runs `walls owner-verify|owner-resume <action_key>`.
# hook_script = "walls_hook.py"

[digest]
timezone = "UTC"
top = 5
window_days = 30
remedy_min_occurrences = 3
remedy_limit = 10
"""


async def _preview(settings: Settings) -> None:
    db = Database(settings.database_url)
    body = digest.compose(await digest.collect(db, settings, settings.now()))
    print(json.dumps(body, indent=2))


def _owner_hook(args: argparse.Namespace, settings: Settings) -> None:
    """The verify and resume hooks the decision deck runs; exit 0 passes."""
    db = Database(settings.database_url)
    if args.command == "owner-verify":
        if not asyncio.run(owner.verify(db, args.action_key)):
            raise SystemExit(1)
        return
    answer = os.environ.get("DECISION_ANSWER", "reply")
    text = os.environ.get("DECISION_TEXT", "")
    decision = os.environ.get("DECISION_ID")
    asyncio.run(
        owner.resolve(
            db, args.action_key, answer, text, settings.now(), int(decision) if decision else None
        )
    )


def _aware_time(text: str) -> datetime:
    value = datetime.fromisoformat(text)
    if value.tzinfo is None:
        raise argparse.ArgumentTypeError("give a timezone, e.g. 2026-12-01T00:00:00Z")
    return value


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be a positive whole number")
    return value


def _recurrence(args: argparse.Namespace, settings: Settings) -> None:
    try:
        body = asyncio.run(
            recurrence.report(Database(settings.database_url), args.as_of, args.days)
        )
    except recurrence.RecurrenceError as err:
        raise ConfigError(f"walls recurrence: {err}") from err
    print(json.dumps(body, indent=2))


def _init(path: Path, force: bool) -> None:
    if path.exists() and not force:
        raise ConfigError(f"{path} exists; pass --force to overwrite it")
    token = secrets.token_urlsafe(32)
    path.write_text(CONFIG_TEMPLATE.replace("@AUTH@", f"auth_token = {json.dumps(token)}"))
    path.chmod(0o600)
    print(f"Wrote {path}. Fill in database_url and [llm].")
    print(f"\nAuth token for agents (also in {path}):\n\n    {token}\n")


async def _rotate(settings: Settings) -> str:
    db = Database(settings.database_url)
    await migrate(db)
    return await tokens.rotate(db)


def _rotate_token(settings: Settings) -> None:
    if not settings.auth:
        raise ConfigError("auth is off: the server takes no token")
    if settings.auth_token:
        raise ConfigError("auth_token is set in the config: change it there and restart")
    settings.require("database_url")
    announce(
        asyncio.run(_rotate(settings)),
        settings,
        "Replaced the auth token. The old one no longer works.",
    )


def _install(args: argparse.Namespace, settings: Settings) -> None:
    bearer = settings.auth_token if args.token is None else args.token
    target = install.Target(
        args.url or settings.mcp_url, bearer, args.scope, Path.home(), Path.cwd()
    )
    if args.harness == "print":
        print(install.describe(target))
        return
    for line in install.HARNESSES[args.harness](target):
        print(line)


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="walls")
    root.add_argument(
        "--config", type=Path, help="config file (default: $WALLS_CONFIG or ./walls.toml)"
    )
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="run the MCP server")
    commands.add_parser("migrate", help="apply database migrations")
    commands.add_parser("digest-preview", help="print this week's digest")
    for name, text in (
        ("owner-verify", "decision deck verify hook: pass while the request is waiting"),
        ("owner-resume", "decision deck resume hook: record the owner's answer (DECISION_*)"),
    ):
        hook = commands.add_parser(name, help=text)
        hook.add_argument("action_key")
    commands.add_parser(
        "rotate-token",
        help="replace the generated auth token and print the new one; the old one stops working",
    )

    recur = commands.add_parser(
        "recurrence",
        help="compare reports before and after each wall's latest resolution (read-only JSON)",
        description="Wall state is read now, not as a historical snapshot at --as-of.",
    )
    recur.add_argument(
        "--as-of",
        type=_aware_time,
        required=True,
        help="cutoff, ISO 8601 with a timezone, not after the database time",
    )
    recur.add_argument(
        "--days", type=_positive, default=7, help="length of each window in whole UTC days"
    )

    init = commands.add_parser("init", help="write a starter config file with a new auth token")
    init.add_argument("path", nargs="?", type=Path, default=DEFAULT_CONFIG)
    init.add_argument("--force", action="store_true", help="overwrite an existing file")

    add = commands.add_parser(
        "install", help="connect an agent harness to this server, or print how to"
    )
    add.add_argument("harness", choices=[*install.HARNESSES, "print"])
    add.add_argument("--url", help="the server's MCP URL (default: public_url from config)")
    add.add_argument(
        "--token",
        help="the bearer token (default: auth_token from config)",
    )
    add.add_argument(
        "--scope",
        choices=["user", "project"],
        default="user",
        help="user: every session on this machine; project: only this directory",
    )
    return root


def main() -> None:
    args = parser().parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if args.command == "init":
        _init(args.path, args.force)
        return
    settings = Settings.load(args.config)
    if args.command == "serve":
        serve(settings)
    elif args.command == "install":
        _install(args, settings)
    elif args.command == "rotate-token":
        _rotate_token(settings)
    else:
        settings.require("database_url")
        if args.command == "migrate":
            print(asyncio.run(migrate(Database(settings.database_url))))
        elif args.command in ("owner-verify", "owner-resume"):
            _owner_hook(args, settings)
        elif args.command == "recurrence":
            _recurrence(args, settings)
        else:
            asyncio.run(_preview(settings))

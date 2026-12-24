# walls spec

Read this before you start a task in this repo. It says what walls is today. For setup and
settings, see the [README](../README.md).

## What it is

walls is an MCP server. Coding agents call it each time they have to ask a human to do something
by hand, such as approving a permission or supplying a token. The server groups repeats of the
same request into one *wall*, counts how often each wall comes back, and asks a model for a change
that would remove it. The result is a ranked list of the manual steps that interrupt agent work.

Agents also log each time they give the human wrong information or are corrected, with the cause
and the source that misled them (`mistake_report`). These are kept apart from walls and ranked by
`mistakes_top`, so the owner can see which tools, docs and services mislead agents.

It is a Python 3.12 package (`src/walls`) that runs as one process backed by Postgres with
pgvector, and talks to any OpenAI-compatible API for embeddings and suggested fixes.

## Who uses it

- **Coding agents** (Claude Code, Codex, or any MCP client) call the tools. `walls install`
  registers the server with the agent and adds instructions telling it when to call
  `wall_report` (`src/walls/install.py`, `INSTRUCTIONS` in `src/walls/server.py`).
- **The person running the agents** asks an agent for the top walls, fixes them, and tells the
  agent to mark them resolved. They run the server, usually with
  `deploy/docker-compose.yml`.
- **Prometheus** can scrape `GET /metrics`.

## What it does today

### MCP tools (`src/walls/server.py`, logic in `src/walls/store.py`)

| Tool | Does |
|---|---|
| `wall_report` | Logs one report: `action_needed`, `system`, `blocker_type`, `why_blocked`, and optionally `suggested_fix`, `repo`, `machine` |
| `walls_top` | Walls ranked by occurrences in a window, with suggested fixes |
| `mistake_report` | Logs one agent mistake: `kind`, `what_happened`, `cause`, `source`, `found_by`, and optionally `correct`, `evidence`, `suggested_fix`, `repo`, `machine`. Repeats from the same `source` at or above `match_threshold` count as one mistake; there is no repeat window |
| `mistakes_top` | Mistakes ranked by occurrences in a window (`limit`, `days`, `cause`, `source`), with latest `correct`, `evidence`, `suggested_fix` and counts by `found_by` |
| `wall_resolve` | Marks a wall fixed |
| `walls_review` | Lists pairs of walls that may be duplicates |
| `wall_merge` | Merges one wall into another |
| `wall_keep_separate` | Settles a review pair as two different walls |

`blocker_type` is one of `permission`, `credential`, `no_tool`, `physical_or_ui`,
`human_judgment`, `network`. `human_judgment` walls are decisions, not steps to automate, so
`walls_top` leaves them out unless asked for that type.

### Reporting and matching

1. `src/walls/scrub.py` hides credentials before a report is stored or sent for embedding. It
   asks the shared redactor (`workplace-protocols redact --jsonl`, a long-running process), then
   hides Mailbox keys (`mbx_`). If the redactor is missing or does not answer within 2 seconds,
   the report is not stored and the tool call fails with "The report was not stored: the secret
   check did not answer. Try again."
2. The server embeds `system: action_needed` (1536 dimensions, `text-embedding-3-small` by
   default) and compares it to every wall by cosine similarity:
   - same system, at or above `match_threshold` (0.72): another occurrence of that wall;
   - any system, at or above `review_threshold` (0.65): a new wall plus a review pair;
   - otherwise: a new wall.
3. A repeat of the same wall in one MCP session within 6 hours counts once.
4. If embedding fails, the report is stored as queued and a background loop places it later
   (`tick_loop` in `src/walls/server.py`, every 5 minutes).

### Suggested fixes (`src/walls/ai.py`)

For walls seen at least `remedy_min_occurrences` times (3), a small model (`gpt-4.1-mini` by
default) returns a fix with a kind (`tool`, `permission`, `config`, `workflow`, `none`), an
effort (`small`, `medium`, `large`) and a risk.

### HTTP

- `/mcp`: the MCP streamable HTTP endpoint. Needs `Authorization: Bearer <token>` unless
  `auth = false`. Host header checked against `allowed_hosts`.
- `GET /healthz`: no token.
- `GET /metrics`: Prometheus text, read from the database on each scrape, no token
  (`src/walls/metrics.py`).

### Auth token (`src/walls/tokens.py`)

If no `auth_token` is set, the server makes one on first start, prints it once and stores only
its SHA-256 hash. `walls rotate-token` replaces it.

### Weekly digest (`src/walls/digest.py`)

`walls digest-preview` prints the week's top walls. Each Monday from 07:00 in `timezone` the
server refreshes remedies, once per week. Nothing is sent.

### Owner requests (`src/walls/owner.py`)

`ask_owner` submits a request to the decision deck intake (`decision_intake.py` in hermes-scripts)
with `source=walls` and records the response in `owner_requests`. `owner-verify` is the check the deck runs after a tap, passing while the request is
still pending; `owner-resume` records the `DECISION_*` answer once the owner has answered.
`withdraw_owner_request` closes a card settled elsewhere.

With `[owner] intake = queue`, `ask_owner` saves the row as `pending` and returns `queued`; a
repeat for a pending `action_key` returns `merged`. Hermes reads `GET /owner/outbox` (requests and
withdrawals with `confirmed_at` null), posts the intake's response to
`/owner/requests/{id}/response`, which stores it and sets `confirmed_at`, and posts owner answers to
`/owner/answers`. These routes take only the `deck_token`; the agent token gets 403 and, with no
`deck_token` set, they answer 404.

### CLI (`src/walls/cli.py`)

`serve`, `migrate`, `init`, `install {claude,codex,print}`, `rotate-token`, `digest-preview`, `owner-verify`, `owner-resume`,
`recurrence` (read-only before/after comparison around resolutions, `docs/recurrence.md`).
Config comes from a TOML file (`--config`, `$WALLS_CONFIG`, or `./walls.toml`) with `WALLS_*`
environment variables winning (`src/walls/config.py`). The README lists every setting.

### Data

Schema lives in `src/walls/migrations/*.sql` and is applied by `walls migrate` and on
`walls serve`.

## What it is not

- Not a ticketing or task system. It counts and ranks walls; it does not assign or track work.
- Not a replacement for telling the human. Agents report a wall and still ask in chat.
- Not a place for secrets. Reports are scrubbed, and agents are told never to include secret
  values.
- Not built for millions of walls: matching compares against every wall under one lock.
- Not an automatic fixer. It suggests fixes; the human makes them and resolves the wall.

## Working in this repo

- `make verify` is the check that a change is shippable: sync, `ruff format --check`,
  `ruff check`, `pytest`, `uv build`, then a smoke run of `walls serve` against `/healthz`. It
  writes `.verify/summary.md` with a log per step.
- `make verify-full` adds `docker build -f deploy/Dockerfile .`, the image CI publishes to
  `ghcr.io/madelinecameron/walls`.
- Tests and the smoke run use `WALLS_TEST_DATABASE_URL`, and the tests drop and recreate the
  `public` schema. Point it at a throwaway Postgres with pgvector. When it is unset, `make verify`
  starts a pgvector container.
- Ruff with line length 100 and the `I`, `UP`, `B` rules (`pyproject.toml`).

## Open questions

- Is one server meant to hold walls for one person only, or for a team? The code keeps one
  shared log and one auth token; the README describes several machines pointing at one server.
- Is the Python package meant to be published (PyPI), or only installed from git and the Docker
  image? The README installs from git.
- Is there a support policy for agents other than Claude Code and Codex beyond `install print`?

# CLAUDE.md

walls is a Python MCP server (Starlette + uvicorn) backed by Postgres with pgvector. Code is in
`src/walls/`, tests in `tests/`, SQL migrations in `src/walls/migrations/`. The `walls` CLI
(`src/walls/cli.py`) is the entry point. See `README.md` for what the server does and every
setting.

## Setup

You need [uv](https://docs.astral.sh/uv/) (Python 3.12+), Docker, and `curl`.

```sh
uv sync --frozen
```

## Check a change

```sh
make verify
```

This is the one command to run before you call a change done. It runs, in order: `uv sync`,
`ruff format --check`, `ruff check`, `pytest`, `uv build`, then starts `walls serve` and waits
for `/healthz`. Exit 0 means the change is shippable. Results go to `.verify/summary.md`, with
each step's log beside it.

`make verify-full` does the same and also builds the Docker image from `deploy/Dockerfile`, as
CI does. Run it when you change the Dockerfile or packaging.

Tests and the smoke step use `WALLS_TEST_DATABASE_URL`. The tests drop and recreate the `public`
schema, so it must point at a throwaway Postgres with pgvector. If it is unset, `make verify`
starts a temporary `pgvector/pgvector:0.8.1-pg17` container and removes it afterwards. The smoke
server listens on `PORT` (default 8797); set `PORT=...` if that port is taken.

Single steps, while you work:

```sh
uv run --frozen pytest -q tests/test_store.py   # one test file
uv run --frozen ruff format .                   # fix formatting
uv run --frozen ruff check --fix .              # fix lint
```

## Run

```sh
WALLS_DATABASE_URL=postgresql://... WALLS_LLM_KEY=... uv run --frozen walls serve
```

`serve` applies migrations on start. Settings come from `walls.toml` (`walls init` writes one)
or `WALLS_<NAME>` environment variables; see `README.md#configuration`. Other commands:
`walls migrate`, `walls digest-preview`, `walls rotate-token`, `walls install`. Run
`uv run walls --help` for the list.

The full local stack (server plus its own Postgres) is `deploy/docker-compose.yml`; the README
quick start shows how to run it.

## Do not touch

- Secrets: `deploy/.env`, `walls.toml`, `app.env` and any `.env`. They hold the LLM key and auth
  token and are git-ignored. Never commit them or print their values. `deploy/example.env` is the
  committed template; edit it only to add or rename a setting.
- Generated files: `uv.lock` changes only through `uv add`/`uv remove`/`uv lock`, never by hand.
  Do not commit `.venv/`, `dist/` or `.verify/`.
- Applied migrations: never edit an existing file in `src/walls/migrations/`. Add a new numbered
  file instead.
- Deploy and CI config: `deploy/Dockerfile`, `deploy/docker-compose.yml`, `deploy/*.sql` and
  `.github/workflows/`. CI publishes the image to `ghcr.io` from `main`. Change these only when
  the task asks for it.

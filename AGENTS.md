# AGENTS.md — RSS Feed Fetcher

## Overview

RSS Feed Fetcher is a Python application that periodically fetches RSS/Atom feeds, stores items in PostgreSQL with deduplication and soft-deletion, and exposes an MCP (Model Context Protocol) server for querying and managing feeds.

## Tech Stack

- **Language**: Python 3.12+
- **ORM**: SQLAlchemy 2.0 (async) with asyncpg
- **Migrations**: Alembic
- **Scheduling**: APScheduler (AsyncIOScheduler)
- **MCP Server**: python-mcp SDK with stdio and SSE transports
- **HTTP**: httpx (async)
- **Feed Parsing**: feedparser
- **Configuration**: pydantic-settings
- **CLI**: Click
- **Web**: Starlette + uvicorn (for SSE transport)
- **Testing**: pytest + pytest-asyncio (asyncio_mode = "auto")
- **Linting**: ruff (line_length=100, target_version=py311)
- **Type Checking**: mypy (strict mode)

## Architecture

The application follows a **thin-layer architecture** with one module per concern:

```
src/rss_fetcher/
├── config.py       # Settings via pydantic-settings BaseSettings
├── db.py           # Shared async engine + session factory (singleton)
├── models.py       # SQLAlchemy declarative models (Feed, FeedItem)
├── fetcher.py      # HTTP fetching + feed parsing (httpx + feedparser)
├── processor.py    # Deduplication + persistence logic
├── scheduler.py    # APScheduler periodic job orchestration
├── mcp_server.py   # MCP server with 4 tools (stdio/SSE)
└── main.py         # CLI entry point (Click) + orchestration
```

### Key architectural decisions

- **Shared database engine**: A single async engine with connection pool (pool_size=5, max_overflow=10) is shared across scheduler and MCP server. Initialize via `init_engine()` in `db.py` before any component uses it.
- **Soft deletion**: `FeedItem.removed_from_feed` flag replaces hard deletes. Items no longer in a feed are marked removed rather than deleted.
- **Deduplication**: `(feed_id, guid)` composite unique index ensures no duplicate items per feed.
- **UUID primary keys**: All models use `UUID` with `uuid4()` defaults.
- **Metadata storage**: Feedparser fields (enclosures, categories, contributors, source) are stored in a PostgreSQL `JSON` column.

## Coding Conventions

### Naming

- **Functions/variables**: `snake_case`
- **Classes**: `PascalCase`
- **Constants**: `UPPER_SNAKE_CASE`
- **Private helpers**: `_leading_underscore`
- **Modules**: single-word or short `snake_case` (e.g., `fetcher.py`, `mcp_server.py`)

### Imports

- Use `from __future__ import annotations` at the top of every file.
- Standard library → third-party → local project imports (ruff `I` rule enforces this).
- Avoid top-level imports of heavy modules (e.g., `httpx`, `uvicorn`) — import them inside functions where needed to reduce startup time.

### Type Hints

- Use mypy strict mode. All functions must have type annotations.
- Use `X | None` instead of `Optional[X]`.
- Use `dict[str, Any]` instead of `Dict[str, Any]` (Python 3.9+ generics).
- Use `Mapped[T]` and `mapped_column()` for SQLAlchemy model fields.

### Error Handling

- Catch broad exceptions at component boundaries (fetcher, scheduler) and log them. Never let exceptions crash the scheduler loop.
- Always `await session.rollback()` after catching an exception in a database transaction.
- Use `raise click.exceptions.Exit(1)` for CLI-level fatal errors.
- MCP tool handlers return `CallToolResult(is_error=True)` for non-fatal errors.

### Logging

- Use `logging.getLogger(__name__)` in every module.
- Log level: `INFO` at startup, `ERROR` for failures, `DEBUG` for diagnostic details.
- Format: `%(asctime)s [%(name)s] %(levelname)s: %(message)s`

### Database

- Always use `async with session_factory() as session:` pattern for scoped sessions.
- Set `expire_on_commit=False` on session factories to avoid lazy-load issues after commit.
- Use `select()` with `session.execute()` (SQLAlchemy 2.0 style), not `session.query()`.
- For bulk operations, prefer `session.execute(Table.__table__.update()...)` over iterating row-by-row.

### MCP Server

- Tool input schemas use Pydantic models (`BaseModel`) for validation via `model_validate()`.
- Tool handlers are `async` functions. Each opens its own database session.
- Results are returned as `CallToolResult(content=[TextContent(type="text", text=...)])`.
- The `match` statement routes tool calls in `call_tool()`.

### Async

- Use `asyncio` throughout. Never block the event loop.
- Use `async with` for context-managed resources (sessions, HTTP clients).
- The scheduler runs on the same event loop as the MCP server in `main.py:run()`.

## Testing

- Run tests with `pytest` (asyncio_mode = "auto" in pyproject.toml).
- Tests use in-memory SQLite by default (`sqlite+aiosqlite:///:memory:`) via the `TEST_DATABASE_URL` env var.
- Fixtures in `tests/conftest.py` provide: `engine`, `session_factory`, `session`, `sample_feed`.
- Test file naming: `test_<module>.py` matching the source module.
- Use `@pytest.mark.asyncio` on async test functions.

## CLI Commands

| Command | Description |
|---|---|
| `rss-feed-fetcher run` | Run scheduler + MCP server (recommended) |
| `rss-feed-fetcher mcp` | Run MCP server only |
| `rss-feed-fetcher server` | Deprecated — same as `run` |

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `DATABASE_URL` | `postgresql+asyncpg://...` | PostgreSQL connection string |
| `FETCH_INTERVAL_SECONDS` | `3600` | Seconds between fetch cycles |
| `FEED_URLS` | `""` | Comma-separated feed URLs to seed |
| `HTTP_TIMEOUT` | `30` | HTTP request timeout (seconds) |
| `MCP_TRANSPORT` | `"stdio"` | `stdio` or `sse` |
| `MCP_HOST` | `"0.0.0.0"` | SSE bind address |
| `MCP_PORT` | `8080` | SSE port |

## Docker

- Build and run: `docker compose up --build`
- The Dockerfile uses `python:3.2-slim`, copies `src/`, installs from `pyproject.toml`.
- Source code is mounted as a read-only volume (`./src:/app/src:ro`) in docker-compose for development hot-reload.

## Migration Workflow

```bash
alembic revision --autogenerate -m "description"
alembic upgrade head
```

## Anti-Patterns to Avoid

- **Do not** create new database engines — always use the shared one from `db.py`.
- **Do not** use `session.query()` — use SQLAlchemy 2.0 `select()` style.
- **Do not** hardcode URLs or credentials — use environment variables via `Settings`.
- **Do not** block the event loop with synchronous HTTP calls — always use `httpx.AsyncClient`.
- **Do not** delete feed items — use the `removed_from_feed` soft-delete flag.
- **Do not** add new top-level imports at module scope for heavy dependencies — import inside functions.
- **Do not** skip `session.rollback()` after catching exceptions in transactional code.

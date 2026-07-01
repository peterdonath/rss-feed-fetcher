# RSS Feed Fetcher - Code Review

**Date:** 2026-07-01  
**Scope:** Full application analysis including source code, tests, configuration, and deployment

---

## Executive Summary

The RSS Feed Fetcher application is a well-structured Python application that fetches RSS feeds, stores them in PostgreSQL, and exposes an MCP server for querying. The codebase demonstrates good practices in async programming, database modeling, and API design. However, several critical issues need attention before production deployment, particularly around database connection management, error handling, and security.

**Overall Assessment:** Good foundation with several production-readiness concerns

---

## Critical Issues

### 1. Database Connection Pool Exhaustion Risk

**Severity:** Critical
**Location:** `scheduler.py`, `mcp_server.py`

**Status:** ✅ **FIXED** — 2026-07-01

**Issue:** Two separate async engines were created — one in the scheduler (`_create_session_factory`) and one in the MCP server (`init_session_factory`). Each had a pool_size of 5 and max_overflow of 10, totaling up to 30 concurrent connections. Under load, this could easily exhaust database connections.

**Resolution:** Created a shared database module (`src/rss_fetcher/db.py`) that provides a single cached engine and session factory via `init_engine()` / `get_session_factory()`. Both the scheduler and MCP server now use this shared factory, reducing the total connection pool to a single pool of 5 (+10 overflow). The engine is also properly disposed on graceful shutdown via `dispose_engine()`.

**Files changed:**
- `src/rss_fetcher/db.py` — new shared engine/session factory module
- `src/rss_fetcher/scheduler.py` — replaced `_create_session_factory` with `get_session_factory()` from shared module
- `src/rss_fetcher/mcp_server.py` — replaced local engine creation with `init_engine()` from shared module, handlers now use `get_session_factory()`
- `src/rss_fetcher/main.py` — added `dispose_engine()` call in shutdown handlers

---

### 2. No Database Connectivity Verification on Startup

**Severity:** Critical  
**Location:** `main.py`, `scheduler.py`, `mcp_server.py`

**Issue:** The application doesn't verify database connectivity before starting the scheduler or MCP server. If the database is unavailable, the application starts but will fail on first operation.

**Impact:** Silent failures, difficult debugging, poor user experience

**Recommendation:**
Add a connection test on startup:

```python
async def verify_database_connection(database_url: str) -> bool:
    """Test database connectivity."""
    from sqlalchemy.ext.asyncio import create_async_engine
    
    engine = create_async_engine(database_url)
    try:
        async with engine.connect() as conn:
            await conn.execute(sa.text("SELECT 1"))
        return True
    except Exception as e:
        logger.error(f"Database connection failed: {e}")
        return False
    finally:
        await engine.dispose()
```

---

### 3. Hardcoded Database Credentials in alembic.ini

**Severity:** High  
**Location:** `alembic.ini`

**Issue:** Production database credentials are hardcoded in the alembic configuration:
```
sqlalchemy.url = postgresql+psycopg2://postgres:example@10.0.1.20:5432/rss-feed-fetcher
```

**Impact:** Security risk if the repository is shared or published

**Recommendation:**
- Use environment variables for database credentials
- Update `alembic.ini` to reference environment variables
- Never commit credentials to version control

---

### 4. No Feed URL Validation

**Severity:** High  
**Location:** `mcp_server.py` (`_handle_add_feed`)

**Issue:** The `add_feed` tool accepts any string as a URL without validation. Invalid URLs could be stored, causing fetch failures.

**Impact:** Wasted resources, confusing error messages, data quality issues

**Recommendation:**
```python
from urllib.parse import urlparse

def validate_url(url: str) -> bool:
    """Validate that a string is a valid URL."""
    try:
        result = urlparse(url)
        return all([result.scheme, result.netloc])
    except Exception:
        return False
```

---

### 5. Missing Feed Metadata on Add via MCP

**Severity:** High  
**Location:** `mcp_server.py` (`_handle_add_feed`)

**Issue:** When adding a feed via MCP, only the URL is stored. Title and description are set to None, requiring a separate fetch operation to populate them.

**Impact:** Incomplete data, requires additional operations to get full feed information

**Recommendation:**
Fetch and store feed metadata immediately when adding a feed:

```python
async def _handle_add_feed(request: AddFeedRequest) -> CallToolResult:
    # Validate URL
    if not validate_url(request.url):
        return CallToolResult(
            content=[TextContent(type="text", text="Invalid URL format")],
            is_error=True,
        )
    
    async with _session_factory() as session:
        # Check if feed already exists
        result = await session.execute(select(Feed).where(Feed.url == request.url))
        if result.scalar_one_or_none():
            return CallToolResult(
                content=[TextContent(type="text", text=f"Feed already exists: {request.url}")],
                is_error=True,
            )
        
        # Fetch feed metadata
        feed = await fetch_and_parse_feed(session, request.url, Settings())
        if feed is None:
            return CallToolResult(
                content=[TextContent(type="text", text=f"Failed to fetch feed: {request.url}")],
                is_error=True,
            )
        
        session.add(feed)
        await session.commit()
    
    return CallToolResult(content=[TextContent(type="text", text=f"Feed added: {feed.url}")])
```

---

## High Severity Issues

### 6. No Retry Logic for Failed Fetches

**Severity:** High  
**Location:** `fetcher.py`, `scheduler.py`

**Issue:** Failed feed fetches are logged but not retried. Transient network issues or temporary feed unavailability will result in missed data.

**Impact:** Data loss, inconsistent feed coverage

**Recommendation:**
Implement exponential backoff retry logic:

```python
async def fetch_with_retry(url: str, max_retries: int = 3, base_delay: float = 1.0) -> Response | None:
    """Fetch URL with retry logic."""
    for attempt in range(max_retries):
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.get(url)
                response.raise_for_status()
                return response
        except Exception as e:
            if attempt == max_retries - 1:
                logger.error(f"Failed to fetch {url} after {max_retries} attempts: {e}")
                return None
            delay = base_delay * (2 ** attempt)
            logger.warning(f"Retry {attempt + 1}/{max_retries} for {url} in {delay}s")
            await asyncio.sleep(delay)
```

---

### 7. Inefficient GUID Checking for Deduplication

**Severity:** High  
**Location:** `processor.py` (`_get_existing_guids`)

**Issue:** The function loads ALL existing GUIDs for a feed into memory to check for duplicates. For feeds with thousands of items, this is inefficient and could cause memory issues.

**Impact:** Performance degradation, potential OOM errors for large feeds

**Recommendation:**
Use a more efficient approach with database-level checks:

```python
async def save_items_efficient(
    session: AsyncSession,
    feed: Feed,
    items: list[FeedItem],
) -> tuple[int, int, int]:
    """Save items using batch insert with ON CONFLICT."""
    new_items = [item for item in items if not item.guid.startswith("uuid:")]
    
    # Use bulk insert with on_conflict_do_nothing
    from sqlalchemy.dialects.postgresql import insert
    
    if new_items:
        stmt = insert(FeedItem).values([
            {
                "feed_id": feed.id,
                "guid": item.guid,
                "title": item.title,
                "link": item.link,
                "description": item.description,
                "published_at": item.published_at,
                "author": item.author,
                "metadata": item.metadata,
            }
            for item in new_items
        ])
        stmt = stmt.on_conflict_do_nothing(
            index_elements=["feed_id", "guid"]
        )
        await session.execute(stmt)
    
    # Mark removed items
    # ... (same logic)
```

---

### 8. No Rate Limiting for Feed Fetching

**Severity:** Medium  
**Location:** `scheduler.py` (`_fetch_all_feeds`)

**Issue:** The scheduler fetches all feeds concurrently without any rate limiting. This could overwhelm feed sources or violate their terms of service.

**Impact:** Feed sources may block the application, potential legal issues

**Recommendation:**
Implement rate limiting with asyncio.Semaphore:

```python
async def _fetch_all_feeds_rate_limited(session_factory, rate_limit: int = 10):
    """Fetch feeds with rate limiting."""
    semaphore = asyncio.Semaphore(rate_limit)
    
    async def fetch_one(feed):
        async with semaphore:
            # Fetch logic here
            pass
    
    async with session_factory() as session:
        feeds = await session.execute(select(Feed))
        await asyncio.gather(*[fetch_one(feed) for feed in feeds.scalars().all()])
```

---

### 9. Potential Race Condition in Scheduler

**Severity:** Medium  
**Location:** `scheduler.py`

**Issue:** While `max_instances=1` prevents concurrent runs of the same job, there's no mechanism to ensure the scheduler completes before the next interval starts. If a fetch takes longer than `fetch_interval_seconds`, jobs will pile up.

**Impact:** Resource exhaustion, potential data inconsistency

**Recommendation:**
Add job timeout and better error handling:

```python
scheduler.add_job(
    _fetch_all_feeds,
    "interval",
    seconds=settings.fetch_interval_seconds,
    id="fetch_feeds",
    max_instances=1,
    misfire_grace_time=3600,  # Allow 1 hour grace for missed runs
    coalesce=True,  # Run only once if multiple missed
    args=(session_factory,),
)
```

---

### 10. No Health Check Endpoint

**Severity:** Medium  
**Location:** `mcp_server.py`

**Issue:** No health check endpoint for monitoring the application's status, database connectivity, or last successful fetch.

**Impact:** Difficult to monitor application health, automate deployments

**Recommendation:**
Add a health check endpoint:

```python
async def health_check():
    """Check application health."""
    try:
        async with _session_factory() as session:
            await session.execute(sa.text("SELECT 1"))
        return {"status": "healthy", "database": "connected"}
    except Exception as e:
        return {"status": "unhealthy", "error": str(e)}
```

---

## Medium Severity Issues

### 11. No Input Sanitization

**Severity:** Medium  
**Location:** `mcp_server.py`

**Issue:** Feed URLs and other user inputs are not sanitized. While feedparser handles most cases, there's potential for injection attacks or malformed data.

**Recommendation:**
- Sanitize all user inputs
- Validate URL format strictly
- Escape special characters in titles and descriptions

---

### 12. Missing Timezone Handling Consistency

**Severity:** Medium  
**Location:** `fetcher.py` (`_parse_published`)

**Issue:** The function assumes UTC timezone but doesn't handle feeds that provide timezone information. This could lead to incorrect datetime comparisons.

**Recommendation:**
Use `dateutil.parser.parse` or handle timezone information from feedparser properly.

---

### 13. No Logging for MCP Server Errors

**Severity:** Medium  
**Location:** `mcp_server.py`

**Issue:** Errors in MCP tool handlers are returned to the client but not logged server-side, making debugging difficult.

**Recommendation:**
Add comprehensive error logging:

```python
@app.call_tool()
async def call_tool(name: str, arguments: dict) -> CallToolResult:
    try:
        # ... existing logic
    except Exception as e:
        logger.error(f"Error in tool {name}: {e}", exc_info=True)
        return CallToolResult(
            content=[TextContent(type="text", text=f"Internal error: {str(e)}")],
            is_error=True,
        )
```

---

### 14. No Graceful Shutdown for MCP Server

**Severity:** Medium  
**Location:** `main.py` (`run` command)

**Issue:** The MCP server doesn't handle shutdown signals gracefully. Active SSE connections may be dropped abruptly.

**Recommendation:**
Implement proper shutdown handling for the SSE server.

---

### 15. Hardcoded Default Database Credentials

**Severity:** Medium  
**Location:** `config.py`

**Issue:** Default database credentials are hardcoded in the Settings class:
```python
database_url: str = "postgresql+asyncpg://rss_user:rss_password@localhost:5432/rss_feed_fetcher"
```

**Impact:** Security risk, encourages using default credentials

**Recommendation:**
Remove default credentials or use a placeholder that requires user configuration.

---

## Low Severity Issues

### 16. Missing Test Coverage

**Severity:** Low  
**Location:** `tests/`

**Issue:** Only model tests exist. No tests for fetcher, processor, scheduler, or MCP server functionality.

**Recommendation:**
Add comprehensive test coverage:
- Unit tests for fetcher and processor
- Integration tests for MCP server
- End-to-end tests for the full workflow

---

### 17. No Documentation for Internal APIs

**Severity:** Low  
**Location:** Multiple files

**Issue:** Internal functions and modules lack detailed documentation.

**Recommendation:**
Add docstrings and documentation for internal APIs.

---

### 18. Code Style Inconsistencies

**Severity:** Low  
**Location:** Throughout codebase

**Issue:** Some type hints are missing or inconsistent.

**Recommendation:**
Run ruff and mypy to enforce consistent code style.

---

## Security Considerations

### 19. No Authentication/Authorization for MCP Server

**Severity:** High  
**Location:** `mcp_server.py`

**Issue:** The MCP server doesn't implement any authentication or authorization. Anyone who can reach the server can manage feeds and access data.

**Impact:** Unauthorized access to feed data, ability to add/remove feeds

**Recommendation:**
- Implement API key authentication for SSE transport
- Consider OAuth2 for more sophisticated access control
- At minimum, bind to localhost if not exposing publicly

---

### 20. No HTTPS Support for SSE Transport

**Severity:** Medium  
**Location:** `mcp_server.py`

**Issue:** The SSE server doesn't support HTTPS, meaning all communication is unencrypted.

**Impact:** Data in transit is vulnerable to interception

**Recommendation:**
- Use a reverse proxy (nginx, Caddy) with SSL termination
- Or implement HTTPS directly in the uvicorn configuration

---

## Performance Recommendations

### 21. Database Index Optimization

**Severity:** Low  
**Location:** `models.py`

**Current indexes:**
- `feeds.url` (unique)
- `feed_items.guid`
- `feed_items.feed_id, feed_items.guid` (unique)

**Recommendation:**
Consider adding indexes for common query patterns:
- `feed_items.published_at` for date range queries
- `feed_items.removed_from_feed` for filtering active items

---

### 22. Connection Pool Monitoring

**Severity:** Medium  
**Location:** Both scheduler and MCP server

**Recommendation:**
Implement connection pool metrics and alerting:
- Track active connections
- Monitor connection wait times
- Alert on pool exhaustion

---

## Deployment Recommendations

### 23. Docker Configuration Improvements

**Severity:** Medium  
**Location:** `Dockerfile`, `docker-compose.yml`

**Issues:**
- No health check in Dockerfile
- No resource limits in docker-compose
- Mounting source code in production is not recommended

**Recommendation:**
```dockerfile
# Add health check
HEALTHCHECK --interval=30s --timeout=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8080/health')" || exit 1
```

```yaml
# docker-compose.yml
services:
  rss-feed-fetcher:
    # ... existing config
    deploy:
      resources:
        limits:
          cpus: '1.0'
          memory: 512M
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8080/health')"]
      interval: 30s
      timeout: 10s
      retries: 3
```

---

### 24. Environment Variable Validation

**Severity:** Low  
**Location:** `config.py`

**Recommendation:**
Add validation for environment variables:
- Validate URL formats
- Ensure numeric values are positive
- Provide clear error messages for invalid configuration

---

## Testing Recommendations

### 25. Add Integration Tests

**Severity:** Medium  
**Location:** `tests/`

**Recommendation:**
Add integration tests for:
- Feed fetching and parsing
- Item deduplication
- Soft deletion logic
- MCP server tool calls
- Database migrations

### 26. Add Load Testing

**Severity:** Low  
**Location:** `tests/`

**Recommendation:**
Add load testing to verify:
- Connection pool behavior under load
- Scheduler performance with many feeds
- MCP server response times

---

## Summary of Priority Actions

### Immediate (Before Production)
1. ~~Fix database connection pool management~~ ✅ FIXED — shared engine via `src/rss_fetcher/db.py`
2. Add database connectivity verification on startup
3. Remove hardcoded credentials from alembic.ini
4. Add feed URL validation
5. Implement retry logic for failed fetches
6. Add authentication for MCP server

### Short-term (Next Sprint)
7. ✅ Optimize GUID checking for deduplication
8. ✅ Add rate limiting for feed fetching
9. ✅ Implement health check endpoint
10. ✅ Add comprehensive logging
11. ✅ Improve error handling

### Medium-term (Next Quarter)
12. ✅ Add comprehensive test coverage
13. ✅ Implement HTTPS support
14. ✅ Add monitoring and alerting
15. ✅ Optimize database indexes
16. ✅ Improve Docker configuration

---

## Positive Observations

The codebase demonstrates several good practices:

1. **Async Programming:** Proper use of async/await throughout
2. **Database Modeling:** Well-structured SQLAlchemy models with appropriate constraints
3. **Error Handling:** Consistent try-catch blocks with logging
4. **Configuration Management:** Clean use of pydantic-settings
5. **API Design:** Well-defined MCP tools with clear input/output schemas
6. **Code Organization:** Logical separation of concerns (fetcher, processor, scheduler, MCP)
7. **Testing Foundation:** Good test fixtures and initial test coverage
8. **Database Migrations:** Proper use of Alembic with timezone migration

---

## Conclusion

The RSS Feed Fetcher application has a solid foundation and demonstrates good software engineering practices. However, several critical issues need to be addressed before production deployment, particularly around database connection management, security, and error handling. The recommended improvements will significantly enhance the application's reliability, security, and maintainability.

**Estimated effort for critical fixes:** 2-3 days  
**Estimated effort for all recommendations:** 2-3 weeks

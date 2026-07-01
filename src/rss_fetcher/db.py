"""Shared database engine and session factory."""

from __future__ import annotations

import logging

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

logger = logging.getLogger(__name__)

_engine = None  # type: ignore[assignment]
_session_factory: async_sessionmaker[AsyncSession] | None = None


def init_engine(database_url: str) -> async_sessionmaker[AsyncSession]:
    """Create and return a shared async engine and session factory.

    The engine is cached so that all components (scheduler, MCP server, etc.)
    share a single connection pool instead of each creating their own.
    """
    global _engine, _session_factory  # noqa: PLW0603

    if _session_factory is not None:
        logger.debug("Database engine already initialized, returning existing factory")
        return _session_factory

    _engine = create_async_engine(database_url, pool_size=5, max_overflow=10)
    _session_factory = async_sessionmaker(
        _engine, class_=AsyncSession, expire_on_commit=False
    )
    logger.info("Shared database engine initialized (pool_size=5, max_overflow=10)")
    return _session_factory


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Return the shared session factory. Raises if not yet initialized."""
    if _session_factory is None:
        raise RuntimeError(
            "Database engine not initialized. Call init_engine() first."
        )
    return _session_factory


async def dispose_engine() -> None:
    """Dispose the shared engine and release all connections."""
    global _engine, _session_factory  # noqa: PLW0603

    if _engine is not None:
        await _engine.dispose()
        logger.info("Shared database engine disposed")
    _engine = None
    _session_factory = None

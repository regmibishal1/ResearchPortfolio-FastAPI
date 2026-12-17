"""Async SQLAlchemy engine + session factory.

Only initialised when DATABASE_URL is set, so endpoints that don't need the
database (health, stats sampler) still work in dev environments without
Postgres running. The engine is created lazily so import-time failures don't
take down the whole app.

Every engine comes from _make_engine:
  - pool_pre_ping revalidates pooled connections before use; a Postgres
    restart otherwise leaves dead connections in the pool and the next
    request on each one fails with "connection is closed".
  - Short connect, pool and statement timeouts, so a stalled Postgres (for
    example one waiting on a migration lock) fails requests in seconds
    instead of holding them for half a minute.
  - hide_parameters keeps bound values (payload rows) out of SQLAlchemy's
    own error text. PostgreSQL's messages can still quote a row, so the
    logging filter in logging_config.py withholds database error text
    from the log altogether.
"""

from collections.abc import AsyncGenerator

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.config import settings

# Seconds. Writers get longer statements: an ingest replaces a whole run.
CONNECT_TIMEOUT = 5
POOL_TIMEOUT = 5
READ_STATEMENT_TIMEOUT = 15
WRITE_STATEMENT_TIMEOUT = 60

# The answer when a writer connection is not set. The World Cup writer is
# unset on purpose outside a planned re-ingest, so this is a normal state.
WRITES_OFF = "Changing this data is switched off on this server; nothing was changed."


# Connections per engine in each worker. Four engines in each of four workers
# stay well under Postgres's default limit of 100, which the AuthAPI shares.
# Writers serve one ingest or delete at a time.
READ_POOL = (2, 3)
WRITE_POOL = (1, 1)


def _make_engine(
    url: str,
    statement_timeout: int = READ_STATEMENT_TIMEOUT,
    pool: tuple[int, int] = READ_POOL,
):
    pool_size, max_overflow = pool
    return create_async_engine(
        url,
        echo=False,
        pool_pre_ping=True,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=POOL_TIMEOUT,
        hide_parameters=True,
        connect_args={"timeout": CONNECT_TIMEOUT, "command_timeout": statement_timeout},
    )


# Module-level engines are created on first access so a missing DATABASE_URL
# or WORLDCUP_DB_WRITER_URL only blocks the routes that actually need them,
# not the whole app.
_cached_engine = None
_cached_session_factory = None
_cached_writer_engine = None
_cached_writer_session_factory = None
_cached_stocks_reader_engine = None
_cached_stocks_reader_session_factory = None
_cached_stocks_writer_engine = None
_cached_stocks_writer_session_factory = None


def _engine():
    global _cached_engine, _cached_session_factory
    if _cached_engine is None:
        if not settings.database_url:
            raise RuntimeError(
                "DATABASE_URL is not set; database-backed endpoints are disabled."
            )
        _cached_engine = _make_engine(settings.database_url)
        _cached_session_factory = async_sessionmaker(
            _cached_engine, class_=AsyncSession, expire_on_commit=False
        )
    return _cached_engine


def session_factory():
    _engine()
    return _cached_session_factory


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency yielding an async session bound to the worldcup
    reader role. Returns 503 when the database is not configured.
    """
    try:
        factory = session_factory()
    except RuntimeError:
        raise HTTPException(
            status_code=503,
            detail="Database is not configured on this server.",
        )
    async with factory() as session:
        yield session


def _writer_engine():
    global _cached_writer_engine, _cached_writer_session_factory
    if _cached_writer_engine is None:
        if not settings.worldcup_db_writer_url:
            raise RuntimeError(
                "WORLDCUP_DB_WRITER_URL is not set; ingest is disabled."
            )
        _cached_writer_engine = _make_engine(
            settings.worldcup_db_writer_url, WRITE_STATEMENT_TIMEOUT, WRITE_POOL
        )
        _cached_writer_session_factory = async_sessionmaker(
            _cached_writer_engine, class_=AsyncSession, expire_on_commit=False
        )
    return _cached_writer_engine


async def get_writer_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency yielding an async session bound to the worldcup
    writer role. Only for routes with an admin gate (has_admin_access, or
    has_live_admin_session for the dashboard); never on a route that only
    has_api_key guards. tests/test_route_gates.py checks this. Returns 503
    when the writer connection is not configured.
    """
    try:
        _writer_engine()
    except RuntimeError:
        raise HTTPException(
            status_code=503,
            detail=WRITES_OFF,
        )
    async with _cached_writer_session_factory() as session:
        yield session


def _stocks_reader_engine():
    global _cached_stocks_reader_engine, _cached_stocks_reader_session_factory
    if _cached_stocks_reader_engine is None:
        if not settings.stocks_reader_url:
            raise RuntimeError(
                "No stocks reader connection is set; stocks endpoints are disabled."
            )
        _cached_stocks_reader_engine = _make_engine(settings.stocks_reader_url)
        _cached_stocks_reader_session_factory = async_sessionmaker(
            _cached_stocks_reader_engine, class_=AsyncSession, expire_on_commit=False
        )
    return _cached_stocks_reader_engine


async def get_stocks_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency yielding an async session bound to the stocks
    reader role. Returns 503 when no stocks reader connection is configured.
    """
    try:
        _stocks_reader_engine()
    except RuntimeError:
        raise HTTPException(
            status_code=503,
            detail="Database is not configured on this server.",
        )
    async with _cached_stocks_reader_session_factory() as session:
        yield session


def _stocks_writer_engine():
    global _cached_stocks_writer_engine, _cached_stocks_writer_session_factory
    if _cached_stocks_writer_engine is None:
        if not settings.stocks_db_writer_url:
            raise RuntimeError(
                "STOCKS_DB_WRITER_URL is not set; stocks ingest is disabled."
            )
        _cached_stocks_writer_engine = _make_engine(
            settings.stocks_db_writer_url, WRITE_STATEMENT_TIMEOUT, WRITE_POOL
        )
        _cached_stocks_writer_session_factory = async_sessionmaker(
            _cached_stocks_writer_engine, class_=AsyncSession, expire_on_commit=False
        )
    return _cached_stocks_writer_engine


async def get_stocks_writer_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency yielding an async session bound to the stocks
    writer role. Only for routes with an admin gate (has_admin_access, or
    has_live_admin_session for the dashboard); never on a route that only
    has_api_key guards. tests/test_route_gates.py checks this. Returns 503
    when the writer connection is not configured.
    """
    try:
        _stocks_writer_engine()
    except RuntimeError:
        raise HTTPException(
            status_code=503,
            detail=WRITES_OFF,
        )
    async with _cached_stocks_writer_session_factory() as session:
        yield session

"""
Logging configuration for the ResearchPortfolio FastAPI server.

Sets up a single root handler that injects per-request context
(request_id, client_ip) into every log line via ContextVars, and keeps the
text of database errors out of the log.
Call setup_logging() once at application startup.
"""
import logging
import re
import sys
import traceback
from collections.abc import Iterator
from contextvars import ContextVar
from typing import TextIO

from sqlalchemy import exc as sa_exc

# ---------------------------------------------------------------------------
# Per-request context, populated by RequestLoggingMiddleware on each request.
# ContextVar is async-safe: each asyncio Task gets its own copy.
# ---------------------------------------------------------------------------
request_id_var: ContextVar[str] = ContextVar("request_id", default="-")
client_ip_var: ContextVar[str] = ContextVar("client_ip", default="-")


class ContextFormatter(logging.Formatter):
    """
    Logging formatter that injects the current request_id and client_ip
    from ContextVars into every log record before formatting.
    Falls back to "-" outside of a request context (e.g. startup logs).
    """

    def format(self, record: logging.LogRecord) -> str:
        record.request_id = request_id_var.get("-")  # type: ignore[attr-defined]
        record.client_ip = client_ip_var.get("-")  # type: ignore[attr-defined]
        return super().format(record)


_FMT = (
    "%(asctime)s | %(levelname)-8s"
    " | req=%(request_id)s"
    " | ip=%(client_ip)-15s"
    " | %(name)s"
    " | %(message)s"
)
_DATE_FMT = "%Y-%m-%dT%H:%M:%S"

# The parts of a PostgreSQL error that name things rather than quote data.
_ERROR_FIELDS = (
    ("sqlstate", "sqlstate"),
    ("schema_name", "schema"),
    ("table_name", "table"),
    ("column_name", "column"),
    ("constraint_name", "constraint"),
)
_IDENTIFIER = re.compile(r"^[A-Za-z0-9_.$]{1,128}$")


def _chain(error: BaseException) -> Iterator[BaseException]:
    """The error and everything it was raised from or wraps, outermost first."""
    seen: set[int] = set()
    pending = [error]
    while pending:
        current = pending.pop(0)
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        pending.extend([current.__cause__, current.__context__])
        pending.extend(getattr(current, "exceptions", ()) or ())


def _from_database(error: BaseException) -> bool:
    return isinstance(error, sa_exc.StatementError) or type(error).__module__.startswith(
        ("asyncpg", "sqlalchemy.dialects")
    )


def _withheld_traceback(error: BaseException) -> str:
    """A traceback for a database error with no error text in it: where it
    was raised, the error types and the names PostgreSQL reported."""
    database_errors = [e for e in _chain(error) if _from_database(e)]
    parts = [
        "{}.{}".format(type(e).__module__, type(e).__qualname__) for e in database_errors
    ]
    for attribute, label in _ERROR_FIELDS:
        for e in database_errors:
            value = getattr(e, attribute, None)
            if isinstance(value, str) and _IDENTIFIER.match(value):
                parts.append(f"{label} {value}")
                break
    frames = "".join(traceback.format_tb(error.__traceback__))
    return (
        "Traceback (most recent call last):\n"
        f"{frames}"
        f"{type(error).__module__}.{type(error).__qualname__}: "
        f"database error text withheld from the log ({', '.join(parts)})"
    )


class DatabaseErrorFilter(logging.Filter):
    """Keeps the text of database errors out of the log.

    PostgreSQL quotes the offending row in its messages ("Key (run_id,
    team)=(1, Spain) already exists", "Failing row contains (...)"), and the
    driver can quote a rejected argument. A record that carries such an error
    keeps its own message and where the error was raised; the error text is
    replaced by the error types, the SQLSTATE and the schema, table, column
    and constraint names. Other errors are logged in full.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        error = record.exc_info[1] if record.exc_info else None
        if error is not None and any(_from_database(e) for e in _chain(error)):
            record.exc_text = _withheld_traceback(error)
            record.exc_info = None
        return True


def build_handler(stream: TextIO) -> logging.Handler:
    """A handler that writes the application's log format to a stream."""
    handler = logging.StreamHandler(stream)
    handler.setFormatter(ContextFormatter(_FMT, datefmt=_DATE_FMT))
    handler.addFilter(DatabaseErrorFilter())
    return handler


def setup_logging(level: int = logging.INFO) -> None:
    """
    Configure the root logger with the context-aware formatter.
    Should be called exactly once before the FastAPI app is created.

    Args:
        level: Root log level (e.g. logging.DEBUG, logging.INFO).
               Defaults to INFO; set DEBUG via the DEBUG env var.
    """
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(build_handler(sys.stdout))
    root.setLevel(level)

    # Suppress uvicorn's built-in access log, we produce our own via
    # RequestLoggingMiddleware so double-logging would be confusing.
    logging.getLogger("uvicorn.access").handlers.clear()
    logging.getLogger("uvicorn.access").propagate = False

    # The server logs an unhandled error a second time through its own
    # handlers, which the root handler above never sees, so the same filter
    # sits on that logger.
    server_errors = logging.getLogger("uvicorn.error")
    if not any(isinstance(f, DatabaseErrorFilter) for f in server_errors.filters):
        server_errors.addFilter(DatabaseErrorFilter())

    # Keep uvicorn startup/shutdown messages at INFO but silence httpx noise.
    logging.getLogger("uvicorn").setLevel(logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)

"""The log keeps the text of database errors out and prints other errors whole."""
import io
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("RP_FASTAPI_API_KEY", "test-key-for-ci-only")

from sqlalchemy import exc  # noqa: E402

from src.logging_config import DatabaseErrorFilter, build_handler  # noqa: E402
from src.main import app  # noqa: E402,F401  (starting the app sets up logging)

MESSAGE = "Unhandled exception | POST /worldcup/ingest | 12.0ms"


class UniqueViolationError(Exception):
    """Stands in for the driver's error, with the fields PostgreSQL reports."""

    sqlstate = "23505"
    schema_name = "worldcup"
    table_name = "team_probabilities"
    column_name = None
    constraint_name = "team_probabilities_pkey"


UniqueViolationError.__module__ = "asyncpg.exceptions"


def _database_error(**fields) -> exc.IntegrityError:
    driver = UniqueViolationError(
        'duplicate key value violates unique constraint "team_probabilities_pkey"\n'
        "DETAIL:  Key (run_id, team)=(1, Spain) already exists."
    )
    for name, value in fields.items():
        setattr(driver, name, value)
    try:
        try:
            raise driver
        except UniqueViolationError as cause:
            raise exc.IntegrityError(
                "INSERT INTO worldcup.team_probabilities (run_id, team) VALUES ($1, $2)",
                {"run_id": 1, "team": "Spain"},
                cause,
                hide_parameters=True,
            ) from cause
    except exc.IntegrityError as wrapped:
        return wrapped


def _logged(error: BaseException | None, logger_name: str = "tests.logging") -> str:
    stream = io.StringIO()
    logger = logging.getLogger(logger_name)
    handler = build_handler(stream)
    logger.addHandler(handler)
    try:
        logger.error(MESSAGE, exc_info=error)
    finally:
        logger.removeHandler(handler)
    return stream.getvalue()


def test_a_database_error_is_logged_without_its_text():
    log = _logged(_database_error())

    assert MESSAGE in log
    assert "Spain" not in log
    assert "DETAIL" not in log
    assert "duplicate key" not in log
    assert "INSERT INTO" not in log


def test_a_database_error_still_says_what_failed_and_where():
    log = _logged(_database_error())

    assert "Traceback (most recent call last):" in log
    assert "test_logging.py" in log
    assert log.rstrip().endswith(
        "sqlalchemy.exc.IntegrityError: database error text withheld from the log "
        "(sqlalchemy.exc.IntegrityError, asyncpg.exceptions.UniqueViolationError, "
        "sqlstate 23505, schema worldcup, table team_probabilities, "
        "constraint team_probabilities_pkey)"
    )


def test_an_error_raised_from_a_database_error_is_withheld_too():
    team = "Spain"  # kept off the raising line, which the traceback prints
    try:
        raise RuntimeError(f"ingest failed for {team}") from _database_error()
    except RuntimeError as error:
        log = _logged(error)

    assert "Spain" not in log
    assert "builtins.RuntimeError: database error text withheld from the log" in log
    assert "sqlstate 23505" in log


def test_a_reported_name_that_is_not_a_plain_identifier_is_left_out():
    log = _logged(_database_error(constraint_name='pkey"; Key (team)=(Spain)'))

    assert "Spain" not in log
    assert "constraint" not in log
    assert "table team_probabilities" in log


def test_other_errors_are_logged_in_full():
    try:
        raise ValueError("bad value 42")
    except ValueError as error:
        log = _logged(error)

    assert "ValueError: bad value 42" in log
    assert "withheld" not in log


def test_a_line_without_an_error_is_left_alone():
    assert _logged(None).rstrip().endswith(MESSAGE)


def test_the_server_error_logger_withholds_database_errors_as_well():
    # The server logs an unhandled error through its own handlers, so the
    # filter has to sit on that logger, not only on the root handler.
    server_errors = logging.getLogger("uvicorn.error")
    assert any(isinstance(f, DatabaseErrorFilter) for f in server_errors.filters)

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    server_errors.addHandler(handler)
    try:
        server_errors.error("Exception in ASGI application", exc_info=_database_error())
    finally:
        server_errors.removeHandler(handler)

    log = stream.getvalue()
    assert "Exception in ASGI application" in log
    assert "database error text withheld from the log" in log
    assert "Spain" not in log

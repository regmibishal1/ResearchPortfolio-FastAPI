"""How src/database.py's engines and sessions behave against a real Postgres:
failed writes roll back, connections go back to the pool, dead connections
are replaced, statement timeouts apply, and each login can only do what its
role allows."""
import io
import logging
import time

import anyio
import pytest
from sqlalchemy import exc, text
from sqlalchemy.pool import AsyncAdaptedQueuePool

from src import database
from src.logging_config import build_handler
from tests.db.conftest import run_ddl

# More than pool_size + max_overflow, so a leaked connection would show up
# as a pool timeout.
MORE_THAN_THE_POOL = 12


def _with_engine(url, fn, statement_timeout=database.READ_STATEMENT_TIMEOUT):
    """Run fn(connection) on a fresh engine from the app's own factory."""

    async def go():
        engine = database._make_engine(url.render_as_string(hide_password=False), statement_timeout)
        try:
            async with engine.connect() as conn:
                return await fn(conn)
        finally:
            await engine.dispose()

    return anyio.run(go)


def _app_backends(pg) -> list:
    return pg.sql(
        "SELECT usename, state FROM pg_stat_activity WHERE usename = ANY(:users)",
        {"users": list(pg.users.values())},
    )


@pytest.fixture
def refused_row(pg):
    """Makes the database itself refuse one valid-looking team and ticker, so
    an ingest fails after the run row was updated and the old rows deleted,
    inside the same transaction."""
    tables = {"worldcup.team_probabilities": "team", "stocks.companies": "ticker"}
    for table, column in tables.items():
        run_ddl(pg.admin, f"ALTER TABLE {table} ADD CONSTRAINT refused_row CHECK ({column} <> %L)", "REFUSED")
    yield "REFUSED"
    for table in tables:
        run_ddl(pg.admin, f"ALTER TABLE {table} DROP CONSTRAINT refused_row")


def test_a_failed_worldcup_ingest_rolls_back_and_keeps_the_old_snapshot(api, wc_payload, refused_row):
    run_id = api.ingest("worldcup", wc_payload()).json()["run_id"]
    bad = wc_payload(timestamp="2026-06-20T23:00:00+00:00")
    bad["team_probabilities"].append({**bad["team_probabilities"][0], "team": refused_row})

    for _ in range(MORE_THAN_THE_POOL):
        assert api.ingest("worldcup", bad).status_code == 500

    latest = api.get("/worldcup/latest").json()
    assert latest["run"]["id"] == run_id
    assert latest["run"]["run_timestamp_utc"] == "2026-06-20T12:00:00Z"
    assert [row["team"] for row in latest["leaderboard"]] == ["Spain", "France", "Brazil"]
    assert len(api.get("/worldcup/played-matches").json()["matches"]) == 2
    assert api.ingest("worldcup", wc_payload(as_of_date="2026-06-21")).status_code == 200


def test_a_failed_stocks_ingest_rolls_back_and_keeps_the_old_snapshot(api, st_payload, refused_row):
    run_id = api.ingest("stocks", st_payload()).json()["run_id"]
    bad = st_payload(timestamp="2026-11-01T23:00:00+00:00")
    bad["companies"].append({**bad["companies"][0], "ticker": refused_row})

    for _ in range(MORE_THAN_THE_POOL):
        assert api.ingest("stocks", bad).status_code == 500

    latest = api.get("/stocks/latest").json()
    assert latest["run"]["id"] == run_id
    assert latest["run"]["run_timestamp_utc"] == "2026-11-01T06:00:00Z"
    assert len(api.get("/stocks/companies").json()["companies"]) == 3
    assert len(api.get("/stocks/track-record").json()["points"]) == 2


def test_a_failed_ingest_is_logged_without_the_row_postgres_quotes(api, wc_payload, refused_row):
    api.ingest("worldcup", wc_payload())
    bad = wc_payload(timestamp="2026-06-20T23:00:00+00:00")
    bad["team_probabilities"].append({**bad["team_probabilities"][0], "team": refused_row})

    stream = io.StringIO()
    handler = build_handler(stream)
    logging.getLogger().addHandler(handler)
    try:
        assert api.ingest("worldcup", bad).status_code == 500
    finally:
        logging.getLogger().removeHandler(handler)
    log = stream.getvalue()

    # Postgres reports 'Failing row contains (1, REFUSED, 18.5, ...).'
    assert "Unhandled exception | POST /worldcup/ingest" in log
    assert refused_row not in log
    assert "DETAIL" not in log
    assert "Failing row" not in log
    assert "database error text withheld from the log" in log
    assert "sqlalchemy.exc.IntegrityError" in log
    assert "asyncpg.exceptions.CheckViolationError" in log
    assert "sqlstate 23514" in log
    assert "table team_probabilities" in log


def test_reads_give_their_connection_back_and_leave_no_open_transaction(api, pg, wc_payload):
    for _ in range(MORE_THAN_THE_POOL):
        assert api.get("/worldcup/latest").status_code == 404
        assert api.get("/stocks/latest").status_code == 404
    assert api.ingest("worldcup", wc_payload()).status_code == 200
    for _ in range(MORE_THAN_THE_POOL):
        assert api.get("/worldcup/latest").status_code == 200
        assert api.manage_get("/worldcup/runs").status_code == 200

    states = {state for _, state in _app_backends(pg)}
    assert states <= {"idle"}, states


def test_pre_ping_replaces_connections_postgres_has_closed(api, pg, wc_payload, st_payload):
    assert api.ingest("worldcup", wc_payload()).status_code == 200
    assert api.ingest("stocks", st_payload()).status_code == 200
    assert api.get("/worldcup/latest").status_code == 200
    assert api.get("/stocks/latest").status_code == 200

    # What a Postgres restart does to every pooled connection.
    killed = pg.sql(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = ANY(:users)",
        {"users": list(pg.users.values())},
    )
    assert len(killed) >= 4
    deadline = time.monotonic() + 5
    while _app_backends(pg) and time.monotonic() < deadline:
        time.sleep(0.05)

    assert api.get("/worldcup/latest").status_code == 200
    assert api.get("/stocks/latest").status_code == 200
    assert api.ingest("worldcup", wc_payload(as_of_date="2026-06-21")).status_code == 200
    assert api.ingest("stocks", st_payload(as_of_date="2026-11-02")).status_code == 200


def test_app_engines_carry_the_pool_and_timeout_settings(api, wc_payload, st_payload):
    # One request per engine so all four exist.
    api.get("/worldcup/latest")
    api.get("/stocks/latest")
    api.ingest("worldcup", wc_payload())
    api.ingest("stocks", st_payload())

    engines = {
        "reader": (database._cached_engine, database.READ_STATEMENT_TIMEOUT, database.READ_POOL),
        "writer": (database._cached_writer_engine, database.WRITE_STATEMENT_TIMEOUT, database.WRITE_POOL),
        "stocks reader": (
            database._cached_stocks_reader_engine, database.READ_STATEMENT_TIMEOUT, database.READ_POOL
        ),
        "stocks writer": (
            database._cached_stocks_writer_engine, database.WRITE_STATEMENT_TIMEOUT, database.WRITE_POOL
        ),
    }

    async def command_timeout(engine):
        async with engine.connect() as conn:
            raw = await conn.get_raw_connection()
            return raw.driver_connection._config.command_timeout

    for name, (engine, timeout, (size, overflow)) in engines.items():
        assert engine is not None, name
        pool = engine.sync_engine.pool
        assert isinstance(pool, AsyncAdaptedQueuePool), name
        assert (pool.size(), pool._max_overflow, pool.timeout()) == (size, overflow, database.POOL_TIMEOUT), name
        assert pool._pre_ping is True, name
        assert engine.sync_engine.hide_parameters is True, name
        assert api.call(command_timeout, engine) == timeout, name


def test_statement_timeout_cancels_a_slow_query(pg):
    async def slow(conn):
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            await conn.execute(text("SELECT pg_sleep(5)"))
        return time.monotonic() - started

    elapsed = _with_engine(pg.urls["wc_reader"], slow, statement_timeout=1)
    assert elapsed < 4


def test_errors_leave_out_the_parameter_dump(pg):
    """hide_parameters drops SQLAlchemy's own "[parameters: ...]" block.
    Postgres's DETAIL line can still quote the failing row (it does for a
    NOT NULL violation), so this is not a promise that no value reaches the
    message."""
    async def bad_insert(conn):
        with pytest.raises(exc.IntegrityError) as raised:
            await conn.execute(
                text("INSERT INTO worldcup.runs (tournament_key, as_of_date, n_simulations, "
                     "n_played_matches_locked) VALUES (:tk, :d, :n, :p)"),
                {"tk": "marker-0042", "d": None, "n": 1, "p": 0},
            )
        return str(raised.value)

    message = _with_engine(pg.urls["wc_writer"], bad_insert)
    assert "[SQL parameters hidden due to hide_parameters=True]" in message
    assert "[parameters:" not in message


@pytest.mark.parametrize(
    ("login", "statement"),
    [
        ("wc_reader", "INSERT INTO worldcup.runs (as_of_date, n_simulations, n_played_matches_locked) "
                      "VALUES (CURRENT_DATE, 1, 0)"),
        ("wc_reader", "DELETE FROM worldcup.runs"),
        ("wc_reader", "SELECT count(*) FROM stocks.runs"),
        ("stocks_reader", "INSERT INTO stocks.runs (as_of_date, universe_size, n_events, start_date, end_date) "
                          "VALUES (CURRENT_DATE, 1, 0, CURRENT_DATE, CURRENT_DATE)"),
        ("stocks_reader", "UPDATE stocks.runs SET n_events = 0"),
        ("stocks_reader", "SELECT count(*) FROM worldcup.runs"),
        ("wc_writer", "SELECT count(*) FROM stocks.runs"),
        ("stocks_writer", "DELETE FROM worldcup.runs"),
        ("wc_writer", "CREATE TABLE worldcup.extra (id int)"),
    ],
)
def test_each_login_is_limited_to_its_role(pg, login, statement):
    async def attempt(conn):
        with pytest.raises(exc.ProgrammingError) as raised:
            await conn.execute(text(statement))
        return str(raised.value.orig)

    assert "permission denied" in _with_engine(pg.urls[login], attempt)


def test_readers_can_read_and_writers_can_write(pg):
    async def read(conn):
        return (await conn.execute(text("SELECT count(*) FROM worldcup.runs"))).scalar_one()

    assert _with_engine(pg.urls["wc_reader"], read) == 0

    async def write(conn):
        await conn.execute(text(
            "INSERT INTO stocks.runs (as_of_date, universe_size, n_events, start_date, end_date) "
            "VALUES (CURRENT_DATE, 1, 0, CURRENT_DATE, CURRENT_DATE)"
        ))
        await conn.rollback()
        return True

    assert _with_engine(pg.urls["stocks_writer"], write, database.WRITE_STATEMENT_TIMEOUT)

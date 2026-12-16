"""Fixtures for the tests that run against a real Postgres.

Set TEST_DATABASE_URL to a superuser URL on a throwaway server, for example
postgresql+asyncpg://postgres:<password>@localhost:5432/postgres. Each test
session then creates its own database, builds the schema with the repo's
Alembic migrations, creates a login user for each of the four
least-privilege roles, and drops all of it again at the end. Without the
variable every test in this folder is skipped, unless REQUIRE_DATABASE_TESTS
is 1 (as in CI), which makes them fail instead.

The app's engines are cached per event loop, so every request in a module
goes through one TestClient opened as a context manager (one loop for the
whole module). Direct SQL from the tests uses its own short-lived engine.
"""
import base64
import os
import secrets
import subprocess
import sys
import time
from dataclasses import dataclass

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO)

os.environ.setdefault("RP_FASTAPI_API_KEY", "test-key-for-ci-only")

import anyio  # noqa: E402
import jwt  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.engine import URL, make_url  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from src import database  # noqa: E402
from src.config import settings  # noqa: E402
from src.main import app  # noqa: E402

DB_URL_ENV = "TEST_DATABASE_URL"
# Set in CI, where a skipped database test would hide a missing database.
REQUIRE_ENV = "REQUIRE_DATABASE_TESTS"
SKIP_REASON = (
    f"{DB_URL_ENV} is not set; these tests need a throwaway Postgres "
    "(see Tests in README.md)"
)

# Login user suffix -> the NOLOGIN role the migrations create.
ROLES = {
    "wc_reader": "worldcup_reader",
    "wc_writer": "worldcup_writer",
    "stocks_reader": "stocks_reader",
    "stocks_writer": "stocks_writer",
}

# settings field -> login user suffix
SETTINGS_URLS = {
    "database_url": "wc_reader",
    "worldcup_db_writer_url": "wc_writer",
    "stocks_db_reader_url": "stocks_reader",
    "stocks_db_writer_url": "stocks_writer",
}

ENGINE_GLOBALS = (
    "_cached_engine",
    "_cached_session_factory",
    "_cached_writer_engine",
    "_cached_writer_session_factory",
    "_cached_stocks_reader_engine",
    "_cached_stocks_reader_session_factory",
    "_cached_stocks_writer_engine",
    "_cached_stocks_writer_session_factory",
)


def render(url: URL) -> str:
    return url.render_as_string(hide_password=False)


def run_sql(url: URL, *statements: tuple[str, dict]) -> list:
    """Run each (sql, params) on one autocommit connection; return the rows
    of each statement (None for statements that return no rows)."""

    async def go():
        engine = create_async_engine(render(url), poolclass=NullPool, isolation_level="AUTOCOMMIT")
        try:
            async with engine.connect() as conn:
                out = []
                for sql, params in statements:
                    result = await conn.execute(text(sql), params)
                    out.append(result.all() if result.returns_rows else None)
                return out
        finally:
            await engine.dispose()

    return anyio.run(go)


def run_ddl(url: URL, template: str, *args: str) -> None:
    """DDL takes no bind parameters, so quote the names and literals on the
    server with format() and run the statement it returns."""
    params = {f"a{i}": a for i, a in enumerate(args)}
    casts = "".join(f", CAST(:a{i} AS text)" for i in range(len(args)))
    [[(statement,)]] = run_sql(url, (f"SELECT format(:template{casts})", {"template": template, **params}))
    run_sql(url, (statement, {}))


@dataclass
class Postgres:
    admin: URL
    urls: dict[str, URL]
    users: dict[str, str]

    def sql(self, sql: str, params: dict | None = None) -> list | None:
        return run_sql(self.admin, (sql, params or {}))[0]


@pytest.fixture(scope="session")
def pg():
    raw = os.getenv(DB_URL_ENV)
    if not raw:
        if os.getenv(REQUIRE_ENV) == "1":
            pytest.fail(f"{REQUIRE_ENV} is set but {DB_URL_ENV} is not")
        pytest.skip(SKIP_REASON)
    server = make_url(raw)
    name = f"rp_test_{secrets.token_hex(4)}"
    run_ddl(server, "CREATE DATABASE %I", name)
    admin = server.set(database=name)
    users: dict[str, str] = {}
    try:
        migrate = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=REPO,
            env={**os.environ, "MIGRATION_DATABASE_URL": render(admin)},
            capture_output=True,
            text=True,
        )
        assert migrate.returncode == 0, f"alembic upgrade head failed:\n{migrate.stderr}"

        urls = {}
        for suffix, role in ROLES.items():
            user = f"{name}_{suffix}"
            password = secrets.token_hex(16)
            run_ddl(admin, "CREATE ROLE %I LOGIN PASSWORD %L", user, password)
            users[suffix] = user
            run_ddl(admin, "GRANT %I TO %I", role, user)
            urls[suffix] = admin.set(username=user, password=password)
        yield Postgres(admin=admin, urls=urls, users=users)
    finally:
        run_ddl(server, "DROP DATABASE IF EXISTS %I WITH (FORCE)", name)
        for user in users.values():
            run_ddl(server, "DROP ROLE IF EXISTS %I", user)


@dataclass
class Api:
    client: TestClient
    api_key: str
    admin_token: str
    jwt_secret: bytes

    def get(self, path: str, **params):
        return self.client.get(path, params=params, headers={"X-API-Key": self.api_key})

    def ingest(self, kind: str, payload: dict):
        return self.client.post(
            f"/{kind}/ingest",
            json=payload,
            headers={"Authorization": f"Bearer {self.admin_token}"},
        )

    def _dashboard_headers(self, role: str) -> dict:
        claims = {"sub": "admin@example.com", "typ": "access", "role": role, "exp": int(time.time()) + 300}
        token = jwt.encode(claims, self.jwt_secret, algorithm="HS256")
        return {"X-API-Key": self.api_key, "Authorization": f"Bearer {token}"}

    def manage_get(self, path: str, **params):
        return self.client.get(f"/manage{path}", params=params, headers=self._dashboard_headers("ADMIN"))

    def manage_delete(self, path: str, role: str = "ADMIN"):
        return self.client.delete(f"/manage{path}", headers=self._dashboard_headers(role))

    def call(self, fn, *args):
        """Run an async function on the app's event loop, for checks on the
        app's own engines."""
        return self.client.portal.call(fn, *args)


def _reset_engines() -> None:
    for name in ENGINE_GLOBALS:
        setattr(database, name, None)


@pytest.fixture(scope="module")
def api(pg):
    """The app wired to the test database through its four login users, for
    the duration of one test module."""
    saved = {field: getattr(settings, field) for field in SETTINGS_URLS}
    jwt_secret = secrets.token_bytes(48)
    admin_token = secrets.token_urlsafe(32)
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("RP_FASTAPI_ADMIN_TOKEN", admin_token)
        mp.setenv("RP_FASTAPI_JWT_SECRET", base64.b64encode(jwt_secret).decode())
        for field, suffix in SETTINGS_URLS.items():
            setattr(settings, field, render(pg.urls[suffix]))
        _reset_engines()
        try:
            with TestClient(app, raise_server_exceptions=False) as client:
                yield Api(client, os.environ["RP_FASTAPI_API_KEY"], admin_token, jwt_secret)
                for name in ENGINE_GLOBALS:
                    engine = getattr(database, name)
                    if name.endswith("_engine") and engine is not None:
                        client.portal.call(engine.dispose)
        finally:
            _reset_engines()
            for field, value in saved.items():
                setattr(settings, field, value)


@pytest.fixture(autouse=True)
def empty_tables(pg):
    """Every test starts from empty worldcup and stocks tables."""
    # A connection the app left idle in a transaction would block TRUNCATE;
    # fail fast instead of hanging.
    run_sql(
        pg.admin,
        ("SET lock_timeout = '5s'", {}),
        ("TRUNCATE worldcup.runs, stocks.runs RESTART IDENTITY CASCADE", {}),
    )


def worldcup_payload(
    as_of_date: str = "2026-06-20",
    label: str | None = None,
    timestamp: str | None = None,
    teams: dict[str, float] | None = None,
    champion: str = "Spain",
    tournament_key: str = "2026",
    metadata: dict | None = None,
    match_details: bool = True,
    played: list[dict] | None = None,
) -> dict:
    """A small but complete /worldcup/ingest body."""
    teams = teams or {"Spain": 18.5, "France": 15.25, "Brazil": 12.0}
    probs = [
        {
            "team": team,
            "winner_pct": pct,
            "final_pct": round(min(pct * 1.75, 100), 4),
            "sf_pct": round(min(pct * 2.5, 100), 4),
            "qf_pct": round(min(pct * 3.5, 100), 4),
            "r16_pct": round(min(pct * 4.5, 100), 4),
            "r32_pct": round(min(pct * 5.5, 100), 4),
            "elo": 2000.5 + i,
        }
        for i, (team, pct) in enumerate(teams.items())
    ]
    names = list(teams)
    pair = [names[0], names[1 % len(names)]]
    bracket = {
        "group_winners": {"A": pair},
        "best_thirds": names[2:],
        "r32": [pair],
        "r16": [pair],
        "qf": [pair],
        "sf": [pair],
        "final_pair": pair,
        "champion": champion,
    }
    if match_details:
        bracket["match_details"] = {
            "Final": [
                {
                    "teams": pair,
                    "predicted_score": [2, 1],
                    "predicted_winner": pair[0],
                    "played": False,
                    "actual_score": None,
                    "went_to_penalties": False,
                    "winner": None,
                    "top_factors": [
                        {"feature": "elo_diff", "label": "Elo gap", "value": 50.0,
                         "impact": 0.125, "favors": pair[0]},
                    ],
                }
            ]
        }
    if played is None:
        played = [
            {"match_date": "2026-06-13", "home_team": "France", "away_team": "Brazil",
             "home_score": 1, "away_score": 1, "group_name": "A"},
            {"match_date": "2026-06-12", "home_team": "Spain", "away_team": "Brazil",
             "home_score": 2, "away_score": 0, "group_name": "A"},
        ]
    return {
        "meta": {
            "tournament_key": tournament_key,
            "as_of_date": as_of_date,
            "label": label,
            "n_simulations": 2000000,
            "n_played_matches_locked": len(played),
            "run_timestamp_utc": timestamp or f"{as_of_date}T12:00:00+00:00",
            "metadata": {} if metadata is None else metadata,
        },
        "team_probabilities": probs,
        "bracket": bracket,
        "played_matches": played,
    }


def stocks_payload(
    as_of_date: str = "2026-11-01",
    label: str | None = None,
    timestamp: str | None = None,
    companies: list[dict] | None = None,
    metrics: dict | None = None,
    sectors: bool = True,
    track_record: bool = True,
) -> dict:
    """A small but complete /stocks/ingest body."""
    if companies is None:
        companies = [
            {"ticker": "AAPL", "sector": "XLK", "company_name": "Apple Inc.", "filed": "2026-10-30",
             "sue": 1.5, "rev_sue": 1.25, "ni_sue": 1.75, "lag_days": 2, "pre_vol": 0.21,
             "predicted_vol": 0.25, "exret_63": 0.031, "sue_quintile": 5},
            {"ticker": "MSFT", "sector": "XLK", "company_name": "Microsoft", "sue": None},
            {"ticker": "JPM", "sector": "XLF", "company_name": "JPMorgan", "sue": -0.5,
             "sue_quintile": 1},
        ]
    return {
        "meta": {
            "as_of_date": as_of_date,
            "label": label,
            "universe_size": 500,
            "n_events": 1234,
            "start_date": "2016-01-01",
            "end_date": as_of_date,
            "run_timestamp_utc": timestamp or f"{as_of_date}T06:00:00+00:00",
            "metrics": {"ic_t": 2.5, "ic_mean": 0.05, "ls_sharpe": None} if metrics is None else metrics,
            "metadata": {"source": "test"},
        },
        "sectors": [
            {"sector": "XLK", "sector_name": "Technology", "n_names": 2, "mean_sue": 1.5,
             "mean_predicted_vol": 0.25, "mean_exret_63": 0.031},
            {"sector": "XLF", "sector_name": "Financials", "n_names": 1, "mean_sue": -0.5,
             "mean_predicted_vol": None, "mean_exret_63": None},
        ] if sectors else [],
        "companies": companies,
        "track_record": [
            {"period_label": "2026Q2", "ic": 0.04, "long_short_ret": 0.012, "n": 410},
            {"period_label": "2026Q1", "ic": None, "long_short_ret": None, "n": None},
        ] if track_record else [],
    }


@pytest.fixture
def wc_payload():
    return worldcup_payload


@pytest.fixture
def st_payload():
    return stocks_payload

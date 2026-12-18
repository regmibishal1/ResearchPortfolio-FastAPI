# ResearchPortfolio-FastAPI

FastAPI service powering the interactive demos on my research portfolio. Model and calculation endpoints run live server-side rather than as static screenshots.

To report a security problem privately, see [SECURITY.md](SECURITY.md).

## Endpoints

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/health` | none | Liveness probe |
| POST | `/stats/sample` | API key | Statistical distribution sampler |
| GET | `/worldcup/latest` | API key | Most recent prediction snapshot and leaderboard |
| GET | `/worldcup/bracket` | API key | Most-probable bracket for the latest run |
| GET | `/worldcup/report-card` | API key | Walk-forward model evaluation for a run |
| GET | `/worldcup/scenarios` | API key | What-if championship odds for upcoming matches |
| GET | `/worldcup/retrospective` | API key | Post-tournament wrap-up for a run |
| GET | `/worldcup/history` | API key | Per-team probability series across runs |
| GET | `/worldcup/played-matches` | API key | Locked group-stage results for the latest run |
| POST | `/worldcup/ingest` | admin bearer | Snapshot ingestion from the prediction pipeline |
| GET | `/stocks/latest` | API key | Latest fundamentals snapshot, metrics, and sector heatmap |
| GET | `/stocks/companies` | API key | Per-company signals for the latest snapshot |
| GET | `/stocks/company/{ticker}` | API key | One company's signal plus its history across snapshots |
| GET | `/stocks/track-record` | API key | Realized walk-forward track record for the latest snapshot |
| GET | `/stocks/history` | API key | A single run-level metric across snapshots |
| POST | `/stocks/ingest` | admin bearer | Snapshot ingestion from the stocks analysis pipeline |
| GET | `/manage/health` | admin role | Request counts by status and route for the last hour and day, plus recent server errors |
| GET | `/manage/worldcup/runs` | admin role | Every World Cup snapshot with its team count |
| GET | `/manage/worldcup/diff?before=&after=` | admin role | How each team's winner and final odds moved between two snapshots |
| GET | `/manage/stocks/runs` | admin role | Every stocks snapshot with its company count |
| DELETE | `/manage/worldcup/runs/{run_id}`, `/manage/stocks/runs/{run_id}` | admin role, confirmed with the AuthAPI | Delete a snapshot and everything in it (writer connection; logged with the admin's username; no undo) |

### World Cup routes are an archive

The 2026 tournament ended on July 19, and the last snapshot was ingested that day. The site no longer calls `/worldcup/*`: it reads a frozen export of these routes, written by `scripts/export-worldcup.mjs` in the UI repo. The routes stay up as the source of that export and as a record of every daily run; nothing ingests new snapshots now.

### Authentication tiers

- **API key** (`X-API-Key` header): lightweight gate on public demo endpoints to deter bot abuse; rate limiting and CORS provide the real protection.
- **Admin bearer token**: internal pipeline operations only, never exposed to the browser.
- **JWT bearer** (HMAC with the shared secret, HS256, HS384 or HS512, issued by the AuthAPI): available for user-scoped endpoints via `src/dependency.py`.
- **Admin role** (`has_admin_role`): an AuthAPI access token whose `role` claim is `ADMIN`, plus the API key. Used by the site's admin dashboard; answers are `Cache-Control: no-store`.
- **Deletes** (`has_live_admin_session`): the admin role, and then the AuthAPI confirms over the internal network (`GET /user` with the same bearer) that the session is still open and the user is still an ADMIN. A signed-out, reset or demoted admin cannot delete with a token that has not expired yet. If the AuthAPI does not answer within 3 seconds, or the settings below are missing, the delete is refused.

## Stack

- Python 3.13, FastAPI, Pydantic v2
- SQLAlchemy 2 (async) + PostgreSQL, migrations via Alembic
- Gunicorn with Uvicorn workers in production; Uvicorn reload for development
- Structured request-scoped logging with request-ID tracing and real client IP resolution

## Configuration

All configuration comes from environment variables. No secrets are committed to this repository.

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | Read-side Postgres connection (SELECT-only role) |
| `WORLDCUP_DB_WRITER_URL` | Write-side connection for the worldcup ingest and the dashboard's World Cup delete. Leave it unset: the World Cup data is a finished archive. Set it only for a planned re-ingest and unset it afterwards; while unset, both routes answer `503` |
| `STOCKS_DB_READER_URL` | Read-side connection for the stocks schema (SELECT-only role); falls back to `DATABASE_URL` when unset |
| `STOCKS_DB_WRITER_URL` | Write-side connection for the stocks ingest and the dashboard's stocks delete; unset, both answer `503` |
| `RP_FASTAPI_JWT_SECRET` | Shared secret for verifying JWTs issued by the AuthAPI |
| `RP_FASTAPI_ADMIN_TOKEN` | Bearer token for the ingest routes. This service's own token; the AuthAPI's admin API uses a different one. While it is unset the old shared `RP_ADMIN_TOKEN` is read instead, and startup logs a warning |
| `RP_FASTAPI_API_KEY` | API key required by demo endpoints |
| `AUTHAPI_INTERNAL_URL` | The AuthAPI base URL on the internal docker network (for example `http://authapi:8080/api/v1`), used to confirm a session before a delete; unset, deletes are refused |
| `RP_AUTHAPI_API_KEY` | The AuthAPI's `X-API-Key`, sent with that check |
| `CORS_ALLOWED_ORIGINS` | Comma-separated allowlist of frontend origins |
| `DEBUG` | `1` or `true` enables debug logging and the interactive docs; unset, empty, `0`, `false`, `no` or `off` leaves them off |
| `WEB_CONCURRENCY` | Gunicorn worker count in the container (default 4) |
| `RP_REQUEST_STATS_PATH` | Where the dashboard's request counts are kept (SQLite, shared by the workers); defaults to the system temp folder, so a restart starts them again |

Endpoints degrade gracefully when optional configuration is absent: database-backed routes return `503` if their connection string is unset, so the service still runs in minimal environments.

## Development

```bash
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt

export RP_FASTAPI_API_KEY=dev-key
export CORS_ALLOWED_ORIGINS=http://localhost:4200

uvicorn src.main:app --reload --port 8000
```

Interactive API docs (`/docs`, `/redoc`, `/openapi.json`) are served only when `DEBUG` is set, so production does not publish them. Run with `DEBUG=1` locally to use them.

### Dependencies

`requirements.in` lists the direct dependencies; `requirements.txt` is compiled from it with exact versions and hashes, so installs are reproducible and checked. To add or upgrade a package, edit the `.in` file and recompile with [pip-tools](https://pip-tools.readthedocs.io/):

```bash
pip install pip-tools
pip-compile --generate-hashes --allow-unsafe --strip-extras requirements.in
pip-compile --generate-hashes --allow-unsafe --strip-extras requirements-dev.in
pip-compile --generate-hashes --allow-unsafe --strip-extras requirements-audit.in
```

CI installs `pip-audit` from `requirements-audit.txt` and runs it against the app and test files, and Dependabot proposes monthly updates.

### API schema

`openapi.json` is the committed OpenAPI schema. The UI generates its TypeScript types from it and checks its interfaces against them, so the two cannot drift silently. After changing a request or response model, regenerate it (a test fails until you do) and copy it to the UI's `src/app/api/fastapi-openapi.json`:

```bash
python scripts/export_openapi.py
```

### Tests

```bash
pip install -r requirements-dev.txt
pytest tests/ -v
```

Smoke tests cover app startup, `/health`, request-ID propagation, the API key and admin gates, the production defaults (no public docs, a narrow CORS policy) and the JWT check. They run without a database and execute in CI on every pull request. A missing API key or bearer token gets `401`; a wrong one gets `403`.

#### Database tests

`tests/db/` runs the World Cup, stocks and admin dashboard queries against a real PostgreSQL: it builds the schema with the Alembic migrations, ingests snapshots through the admin endpoints, reads them back through every public route, and checks rollback on a failed ingest, connection recovery, statement timeouts and the reader/writer role limits. CI runs them on every pull request against a throwaway Postgres in the test job (the same pinned image, with a password made for each run), and sets `REQUIRE_DATABASE_TESTS=1` so they fail rather than skip if the database is missing. Locally, without `TEST_DATABASE_URL`, they are skipped. To run them, start a throwaway server and point the variable at it with a superuser URL; each run creates its own database and login users and drops them afterwards:

```bash
PGPASS="$(openssl rand -hex 16)"
docker run --rm -d --name rp-test-db -p 127.0.0.1:55432:5432 \
  -e POSTGRES_PASSWORD="$PGPASS" postgres:16.15-alpine
# wait until "docker exec rp-test-db pg_isready" reports accepting connections
TEST_DATABASE_URL="postgresql+asyncpg://postgres:$PGPASS@localhost:55432/postgres" pytest tests/ -v
docker stop rp-test-db
```

## Docker

```bash
docker build -t researchportfolio-fastapi .
docker run --rm -p 8000:8000 \
  -e RP_FASTAPI_API_KEY=dev-key \
  -e CORS_ALLOWED_ORIGINS=http://localhost:4200 \
  researchportfolio-fastapi
```

The image runs as an unprivileged user and has a `HEALTHCHECK` on `/health`. In production the service runs behind a Cloudflare Tunnel alongside the AuthAPI and PostgreSQL, with each component connecting to the database under its own least-privilege role.

### Migrations

Migrations run inside the deployed image as an explicit step, with a privileged URL that the running service never holds. Export it in the shell and pass only the name, so the URL and its password stay off the command line:

```bash
export MIGRATION_DATABASE_URL=...   # the schema owner's URL, from the server's .env
docker compose run --rm -e MIGRATION_DATABASE_URL fastapi alembic upgrade head
```

Never run `alembic downgrade` against a server whose data you want to keep: the first downgrades drop whole schemas. Take a fresh dump first. Applied migrations are never edited; a schema change is a new migration.

## License

All rights reserved. The code is shared to show my work; it is not licensed for reuse.

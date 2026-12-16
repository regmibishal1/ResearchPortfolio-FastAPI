import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Depends
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from src.body_limit import BodySizeLimitMiddleware
from src.config import settings
from src.endpoints import health, manage, manage_delete, stats, stocks, stocks_admin, worldcup, worldcup_admin
from src.dependency import (
    ADMIN_TOKEN_ENV,
    API_KEY_ENV,
    LEGACY_ADMIN_TOKEN_ENV,
    admin_token,
    has_admin_access,
    has_admin_role,
    has_api_key,
    set_no_store,
    set_read_cache,
    set_worldcup_cache,
    jwt_secret_bytes,
)
from src.logging_config import setup_logging
from src.session_check import AUTHAPI_API_KEY_ENV, AUTHAPI_URL_ENV, session_check_configured
from src.middleware import RequestLoggingMiddleware
from src.validation_errors import validation_error_handler

# Initialise structured logging before the app is created so that startup
# messages (e.g. Uvicorn's "Application startup complete") are formatted too.
setup_logging(level=logging.DEBUG if settings.debug else logging.INFO)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Checked at startup rather than import, so tests and the OpenAPI export
    # still import the app without them. Logged, not fatal: /health and the
    # public data keep working while a gated route answers 500.
    if not os.getenv(API_KEY_ENV):
        logger.error("Startup check: %s is not set; API-key routes will fail", API_KEY_ENV)
    if not admin_token():
        logger.error("Startup check: %s is not set; admin routes will fail", ADMIN_TOKEN_ENV)
    elif not os.getenv(ADMIN_TOKEN_ENV):
        logger.warning(
            "Startup check: %s is not set; using the old shared %s until it is",
            ADMIN_TOKEN_ENV, LEGACY_ADMIN_TOKEN_ENV,
        )
    if jwt_secret_bytes() is None:
        logger.error(
            "Startup check: the JWT secret is missing, not base64, or under 32 bytes; "
            "dashboard routes will fail"
        )
    if not session_check_configured():
        logger.warning(
            "Startup check: %s or %s is not set; dashboard deletes will be refused",
            AUTHAPI_URL_ENV, AUTHAPI_API_KEY_ENV,
        )
    yield


# The interactive docs and the schema behind them are only served in debug,
# so production does not publish a map of every route.
docs_enabled = settings.debug
app = FastAPI(
    lifespan=lifespan,
    docs_url="/docs" if docs_enabled else None,
    redoc_url="/redoc" if docs_enabled else None,
    openapi_url="/openapi.json" if docs_enabled else None,
)
app.add_exception_handler(RequestValidationError, validation_error_handler)

# The browser reads public data with an API key, and the admin dashboard also
# sends its AuthAPI bearer token. No cookies or credentials, and only the
# headers the UI sends.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-API-Key", "Authorization"],
    max_age=86400,
)

# Oversized bodies are turned away before any route parses them.
app.add_middleware(BodySizeLimitMiddleware)

# RequestLoggingMiddleware is added last so Starlette's LIFO ordering makes it
# run outermost, it sees every request before CORS and every response after.
app.add_middleware(RequestLoggingMiddleware)

app.include_router(
    health.router
)

# Semi-public endpoints, API key required (shared with Angular UI).
# Not user-auth (no login needed), but prevents anonymous bot abuse of
# CPU-intensive sampling endpoints.
app.include_router(
    stats.router,
    prefix="/stats",
    tags=["stats"],
    dependencies=[Depends(has_api_key)],
)

# World Cup 2026, read-only endpoints backed by the worldcup Postgres
# schema. Same API-key gate as /stats; database connection authenticates
# as worldcup_reader (SELECT-only role).
app.include_router(
    worldcup.router,
    prefix="/worldcup",
    tags=["worldcup"],
    dependencies=[Depends(has_api_key), Depends(set_worldcup_cache)],
)

# World Cup 2026 admin, write endpoint used by the prediction pipeline
# runners (workstation or NAS container). Gated by the admin bearer
# token and authenticates as worldcup_writer for DB writes. Mounted as a
# separate router so the read endpoints can never accidentally get the
# writer credentials wired into their request scope.
app.include_router(
    worldcup_admin.router,
    prefix="/worldcup",
    tags=["worldcup-admin"],
    dependencies=[Depends(has_admin_access)],
)

# EDGAR fundamentals signals, read-only endpoints backed by the stocks
# Postgres schema. Same API-key gate as /stats; database connection
# authenticates as stocks_reader (SELECT-only role).
app.include_router(
    stocks.router,
    prefix="/stocks",
    tags=["stocks"],
    dependencies=[Depends(has_api_key), Depends(set_read_cache)],
)

# Stocks admin, write endpoint used by the edgar-signals pipeline. Gated by
# the admin bearer token and authenticates as stocks_writer for DB writes.
# Separate router so the read endpoints never get writer credentials wired
# into their request scope.
app.include_router(
    stocks_admin.router,
    prefix="/stocks",
    tags=["stocks-admin"],
    dependencies=[Depends(has_admin_access)],
)

# Admin dashboard, read-only. Signed-in admins only: an AuthAPI access token
# with role ADMIN, on top of the usual API key. Answers are never cached.
app.include_router(
    manage.router,
    prefix="/manage",
    tags=["manage"],
    dependencies=[Depends(has_api_key), Depends(has_admin_role), Depends(set_no_store)],
)

# Admin dashboard, deleting snapshots. Same gate as /manage, but a separate
# router so only these routes get the writer connections.
app.include_router(
    manage_delete.router,
    prefix="/manage",
    tags=["manage"],
    dependencies=[Depends(has_api_key), Depends(has_admin_role), Depends(set_no_store)],
)

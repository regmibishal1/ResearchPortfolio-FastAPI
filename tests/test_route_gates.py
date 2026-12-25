"""Every route has an auth gate, and a route with a writer connection has an
admin gate. Walks the route table, so a new router mounted without its
dependencies fails here."""
import base64
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("RP_FASTAPI_API_KEY", "test-key-for-ci-only")

import jwt  # noqa: E402
import pytest  # noqa: E402
from fastapi import routing  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from scripts.export_openapi import schema_text  # noqa: E402
from src.database import get_stocks_writer_db, get_writer_db  # noqa: E402
from src.main import app  # noqa: E402

client = TestClient(app)
API_KEY = os.environ["RP_FASTAPI_API_KEY"]
SECRET = base64.b64encode(os.urandom(48)).decode()

OPEN = {"/health"}
WRITERS = {get_writer_db, get_stocks_writer_db}


def _routes() -> list[tuple[str, str, routing.APIRoute]]:
    found = []
    for context in routing.iter_route_contexts(app.routes):
        for method in sorted(context.methods or []):
            found.append((method, context.path, context.route))
    return found


def _calls(dependant) -> set:
    found = set()
    for sub in dependant.dependencies:
        found.add(sub.call)
        found |= _calls(sub)
    return found


def _url(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "1", path)


def _ids(case) -> str:
    return f"{case[0]} {case[1]}"


GATED = [r for r in _routes() if r[1] not in OPEN]
WRITING = [r for r in _routes() if _calls(r[2].dependant) & WRITERS]
DASHBOARD = [r for r in _routes() if r[1].startswith("/manage")]


@pytest.fixture(autouse=True)
def jwt_secret(monkeypatch):
    monkeypatch.setenv("RP_FASTAPI_JWT_SECRET", SECRET)
    monkeypatch.setenv("RP_FASTAPI_ADMIN_TOKEN", "an-admin-token-for-tests")


def test_the_walk_sees_every_route_in_the_schema():
    schema = json.loads(schema_text())
    expected = {(m.upper(), p) for p, ops in schema["paths"].items() for m in ops}
    assert {(m, p) for m, p, _ in _routes()} == expected
    assert len(WRITING) >= 4


@pytest.mark.parametrize("method,path,route", GATED, ids=list(map(_ids, GATED)))
def test_every_route_but_health_refuses_a_caller_with_no_credentials(method, path, route):
    response = client.request(method, _url(path), json={})
    assert response.status_code in (401, 403), response.text


@pytest.mark.parametrize("method,path,route", WRITING, ids=list(map(_ids, WRITING)))
def test_a_route_that_writes_refuses_the_api_key_and_a_signed_in_user(method, path, route):
    user = jwt.encode(
        {"sub": "someone", "typ": "access", "role": "USER", "exp": int(time.time()) + 60},
        base64.b64decode(SECRET),
        algorithm="HS256",
    )
    for headers in (
        {"X-API-Key": API_KEY},
        {"X-API-Key": API_KEY, "Authorization": f"Bearer {user}"},
        {"Authorization": f"Bearer {API_KEY}"},
    ):
        response = client.request(method, _url(path), json={}, headers=headers)
        assert response.status_code in (401, 403), (headers.keys(), response.text)


@pytest.mark.parametrize("method,path,route", DASHBOARD, ids=list(map(_ids, DASHBOARD)))
def test_a_dashboard_route_refuses_anyone_but_an_admin(method, path, route):
    user = jwt.encode(
        {"sub": "someone", "typ": "access", "role": "USER", "exp": int(time.time()) + 60},
        base64.b64decode(SECRET),
        algorithm="HS256",
    )
    key_only = client.request(method, _url(path), headers={"X-API-Key": API_KEY})
    signed_in = client.request(
        method, _url(path), headers={"X-API-Key": API_KEY, "Authorization": f"Bearer {user}"}
    )
    assert (key_only.status_code, signed_in.status_code) == (401, 403)

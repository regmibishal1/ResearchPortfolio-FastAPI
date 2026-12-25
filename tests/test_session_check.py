"""Before a delete the AuthAPI must confirm the session and the ADMIN role;
anything short of that refuses the delete and leaves the data alone."""
import base64
import http.client
import os
import socket
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("RP_FASTAPI_API_KEY", "test-key-for-ci-only")

import jwt  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from src import session_check  # noqa: E402
from src.database import get_stocks_writer_db, get_writer_db  # noqa: E402
from src.main import app  # noqa: E402

client = TestClient(app)
API_KEY = os.environ["RP_FASTAPI_API_KEY"]
SECRET = base64.b64encode(os.urandom(48)).decode()


class _Session:
    def __init__(self):
        self.touched = False

    async def get(self, model, run_id):
        self.touched = True
        return None

    async def execute(self, statement):
        self.touched = True

    async def commit(self):
        self.touched = True


@pytest.fixture(autouse=True)
def writer(monkeypatch):
    monkeypatch.setenv("RP_FASTAPI_JWT_SECRET", SECRET)
    session = _Session()

    async def fake():
        yield session

    app.dependency_overrides[get_writer_db] = fake
    app.dependency_overrides[get_stocks_writer_db] = fake
    yield session
    app.dependency_overrides.clear()


def _token(role: str = "ADMIN", sub: str = "owner") -> str:
    claims = {"sub": sub, "typ": "access", "role": role, "exp": int(time.time()) + 60}
    return jwt.encode(claims, base64.b64decode(SECRET), algorithm="HS256")


def _delete(path: str = "/manage/worldcup/runs/5", token: str | None = None):
    return client.delete(path, headers={
        "X-API-Key": API_KEY,
        "Authorization": f"Bearer {token or _token()}",
    })


def test_a_confirmed_admin_session_may_delete(authapi, writer):
    token = _token()
    assert _delete(token=token).status_code == 404  # the fake session has no such run
    assert writer.touched
    [(request, timeout)] = authapi.requests
    assert request.full_url == "http://authapi.test:8080/api/v1/user"
    assert request.get_method() == "GET"
    assert request.get_header("Authorization") == f"Bearer {token}"
    assert request.get_header("X-api-key") == "authapi-key-for-tests"
    assert timeout == session_check.TIMEOUT


def test_both_delete_routes_ask_the_authapi(authapi):
    _delete("/manage/worldcup/runs/1")
    _delete("/manage/stocks/runs/1")
    assert len(authapi.requests) == 2


def test_a_user_who_is_no_longer_admin_is_refused(authapi, writer):
    authapi.role = "USER"
    response = _delete()
    assert response.status_code == 403
    assert not writer.touched


def test_an_ended_session_is_refused(authapi, writer):
    authapi.status = 401
    response = _delete()
    assert response.status_code == 401
    assert response.json()["detail"] == "Session has ended; sign in again"
    assert not writer.touched


@pytest.mark.parametrize("failure", [
    TimeoutError("timed out"),
    socket.timeout("timed out"),
    urllib.error.URLError(ConnectionRefusedError(111, "Connection refused")),
    urllib.error.URLError(socket.gaierror(-2, "Name or service not known")),
    ConnectionResetError(104, "reset"),
    http.client.InvalidURL("nonnumeric port: 'x'"),
    http.client.BadStatusLine("not http"),
    http.client.IncompleteRead(b"{"),
])
def test_no_answer_from_the_authapi_refuses_the_delete(authapi, writer, failure):
    authapi.fail = failure
    response = _delete()
    assert response.status_code == 503
    assert response.json()["detail"] == "Could not confirm the session; nothing was deleted."
    assert not writer.touched


# 403 is the AuthAPI refusing our API key: a setting, not an ended session.
@pytest.mark.parametrize("code", [403, 500, 502, 302])
def test_an_error_or_redirect_from_the_authapi_refuses_the_delete(authapi, writer, code):
    authapi.status = code
    assert _delete().status_code == 503
    assert not writer.touched


@pytest.mark.parametrize("body", [
    b"not json",
    b"[]",
    b'{"username": "owner"}',
    b'{"username": "someone-else", "role": "ADMIN"}',
    b'{"role": "ADMIN"}',
    b"{" + b" " * (session_check.MAX_BODY + 10) + b"}",
])
def test_an_answer_that_does_not_confirm_the_admin_refuses_the_delete(authapi, writer, body):
    authapi.body = body
    assert _delete().status_code in (403, 503)
    assert not writer.touched


@pytest.mark.parametrize("missing", [session_check.AUTHAPI_URL_ENV, session_check.AUTHAPI_API_KEY_ENV])
def test_without_the_authapi_settings_nothing_can_be_deleted(authapi, writer, monkeypatch, missing):
    monkeypatch.setenv(missing, "")
    assert _delete().status_code == 503
    assert authapi.requests == []
    assert not writer.touched


def test_a_url_with_a_bad_port_refuses_the_delete(authapi, writer, monkeypatch):
    # The real opener: it fails on the port before it connects anywhere.
    real = urllib.request.build_opener(urllib.request.ProxyHandler({}), session_check._NoRedirect())
    monkeypatch.setattr(session_check, "_opener", real)
    monkeypatch.setenv(session_check.AUTHAPI_URL_ENV, "http://authapi.test:80x/api/v1")
    assert _delete().status_code == 503
    assert not writer.touched


def test_a_url_that_is_not_http_counts_as_unset(authapi, writer, monkeypatch):
    monkeypatch.setenv(session_check.AUTHAPI_URL_ENV, "file:///etc/passwd")
    assert _delete().status_code == 503
    assert authapi.requests == []


def test_a_token_that_fails_locally_never_reaches_the_authapi(authapi, writer):
    assert _delete(token=_token(role="USER")).status_code == 403
    assert _delete(token="not-a-token").status_code == 401
    assert authapi.requests == []
    assert not writer.touched


def test_redirects_are_not_followed():
    handlers = [type(h) for h in session_check._opener.handlers]
    assert session_check._NoRedirect in handlers
    assert urllib.request.HTTPRedirectHandler not in handlers

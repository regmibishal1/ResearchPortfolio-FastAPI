"""A stand-in for the AuthAPI's GET /user, for the delete routes' session
check. It replaces the HTTP opener only, so the check's own handling of
every answer and failure still runs."""
import io
import json
import os
import sys
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import jwt  # noqa: E402
import pytest  # noqa: E402

from src import session_check  # noqa: E402

AUTHAPI_URL = "http://authapi.test:8080/api/v1"


class _Response(io.BytesIO):
    def __init__(self, status: int, body: bytes):
        super().__init__(body)
        self.status = status


class FakeAuthApi:
    """Answers as the AuthAPI would: by default 200 with the token's own
    username and the role in `role`. Set `fail` to an exception to raise,
    or `status`/`body` to answer something else."""

    def __init__(self):
        self.role = "ADMIN"
        self.username = None
        self.status = 200
        self.body = None
        self.fail = None
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append((request, timeout))
        if self.fail is not None:
            raise self.fail
        if self.status != 200:
            raise urllib.error.HTTPError(request.full_url, self.status, "refused", {}, io.BytesIO(b""))
        if self.body is not None:
            return _Response(200, self.body)
        token = request.get_header("Authorization").removeprefix("Bearer ")
        sub = jwt.decode(token, options={"verify_signature": False})["sub"]
        user = {"username": self.username or sub, "role": self.role, "email": "x@example.com"}
        return _Response(200, json.dumps(user).encode())


@pytest.fixture
def authapi(monkeypatch):
    fake = FakeAuthApi()
    monkeypatch.setenv(session_check.AUTHAPI_URL_ENV, AUTHAPI_URL)
    monkeypatch.setenv(session_check.AUTHAPI_API_KEY_ENV, "authapi-key-for-tests")
    monkeypatch.setattr(session_check, "_opener", fake)
    return fake

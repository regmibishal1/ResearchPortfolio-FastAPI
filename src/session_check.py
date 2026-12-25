"""Confirming a dashboard session with the AuthAPI before a delete.

The access token alone is not enough for a delete: it stays valid until it
expires, even after the user signs out, resets the password or loses the
ADMIN role. So the delete routes ask the AuthAPI who the token belongs to
(GET /user with the same bearer, over the internal docker network) and go
ahead only when it answers 200 with the same username and role ADMIN.
Anything else, including no answer within a few seconds, refuses the delete.

AUTHAPI_INTERNAL_URL   base URL of the AuthAPI, e.g. http://authapi:8080/api/v1
RP_AUTHAPI_API_KEY     the AuthAPI's X-API-Key, which it wants on every call
"""
import http.client
import json
import logging
import os
import urllib.error
import urllib.request

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials

from src.dependency import has_admin_role, security

logger = logging.getLogger(__name__)

AUTHAPI_URL_ENV = "AUTHAPI_INTERNAL_URL"
AUTHAPI_API_KEY_ENV = "RP_AUTHAPI_API_KEY"

# Seconds. The AuthAPI sits on the same docker network; a slow answer means
# something is wrong, and the delete can wait for a retry.
TIMEOUT = 3

# The user record is a few hundred bytes.
MAX_BODY = 16 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the bearer token somewhere else; treat it as a
    failed check instead."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# No proxy either: the token goes straight to the AuthAPI or nowhere.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def session_check_configured() -> bool:
    base = os.getenv(AUTHAPI_URL_ENV, "").strip()
    return base.startswith(("http://", "https://")) and bool(os.getenv(AUTHAPI_API_KEY_ENV, "").strip())


def _unconfirmed() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Could not confirm the session; nothing was deleted.",
    )


def has_live_admin_session(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    payload: dict = Depends(has_admin_role),
) -> dict:
    """An admin token whose session the AuthAPI still accepts, for a user
    who is still an ADMIN. A plain def, so the blocking call runs in the
    thread pool."""
    if not session_check_configured():
        logger.error("Session check: %s or %s is not set; deletes are refused",
                     AUTHAPI_URL_ENV, AUTHAPI_API_KEY_ENV)
        raise _unconfirmed()

    base = os.getenv(AUTHAPI_URL_ENV, "").strip().rstrip("/")
    request = urllib.request.Request(
        f"{base}/user",
        headers={
            "Authorization": f"Bearer {credentials.credentials}",
            "X-API-Key": os.getenv(AUTHAPI_API_KEY_ENV, "").strip(),
            "Accept": "application/json",
        },
    )
    try:
        with _opener.open(request, timeout=TIMEOUT) as response:
            code = response.status
            body = response.read(MAX_BODY + 1)
    except urllib.error.HTTPError as error:
        error.close()
        # 401 is the AuthAPI's answer to a token it no longer accepts. Its 403
        # means our X-API-Key was refused, a setting to fix, not the user's.
        if error.code == 401:
            logger.warning("Session check: the AuthAPI no longer accepts this session")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Session has ended; sign in again",
            )
        logger.error("Session check: the AuthAPI answered %s", error.code)
        raise _unconfirmed()
    except (OSError, ValueError, http.client.HTTPException) as error:
        # URLError, timeouts and refused connections are all OSErrors. A bad
        # port in the URL, an answer that is not HTTP and one cut off halfway
        # are HTTPExceptions.
        logger.error("Session check: could not reach the AuthAPI (%s)", type(error).__name__)
        raise _unconfirmed()

    if code != 200 or len(body) > MAX_BODY:
        logger.error("Session check: unexpected answer from the AuthAPI (%s)", code)
        raise _unconfirmed()
    try:
        user = json.loads(body)
    except ValueError:
        logger.error("Session check: the AuthAPI answer is not JSON")
        raise _unconfirmed()
    if not isinstance(user, dict) or user.get("username") != payload.get("sub"):
        logger.error("Session check: the AuthAPI answered for a different user")
        raise _unconfirmed()
    if user.get("role") != "ADMIN":
        logger.warning("Session check: the user is no longer an admin")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admins only")
    return payload

"""422 responses that can always be rendered.

FastAPI's default handler echoes each invalid input back, and some inputs that
Python's JSON parser accepts cannot be sent back as JSON: Infinity and NaN,
half of a surrogate pair, or lists nested thousands deep. Rendering the 422
then failed with a 500. Numbers and text like that are sent back in a readable
form, and an input too deep to render is left out.
"""
import math

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from starlette.responses import JSONResponse


def _text(value: str) -> str:
    return value.encode("utf-8", "backslashreplace").decode("utf-8")


def _renderable(value):
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, str):
        return _text(value)
    if isinstance(value, dict):
        return {_text(k) if isinstance(k, str) else k: _renderable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_renderable(v) for v in value]
    return value


def _response(errors: list[dict]) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={"detail": _renderable(jsonable_encoder(errors))},
    )


def _without_input(error: dict) -> dict:
    return {key: value for key, value in error.items() if key != "input"}


async def validation_error_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
    # The API's own checks say in the message what is wrong. Their input can be
    # a whole snapshot, so it is not echoed.
    errors = [_without_input(e) if e["type"] == "value_error" else e for e in exc.errors()]
    try:
        return _response(errors)
    except RecursionError:
        return _response([_without_input(e) for e in errors])

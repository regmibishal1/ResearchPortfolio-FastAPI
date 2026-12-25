"""Field types and checks for the ingest payloads, matched to where each value
is stored, and the serializer for their JSONB columns. A value the column,
the JSONB or the JSON answers cannot hold is refused with a 422 when the
payload is read, instead of failing the insert.
"""
import json
import re
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, BeforeValidator, Field, model_validator

# No NaN or infinity: Postgres JSONB rejects them and JSON answers cannot
# carry them.
Finite = Annotated[float, Field(allow_inf_nan=False)]

# Numeric(12, 5): at most 7 digits before the point.
Numeric12_5 = Annotated[float, Field(allow_inf_nan=False, ge=-9_999_999, le=9_999_999)]

# Numeric(7, 1): at most 6 digits before the point.
Numeric7_1 = Annotated[float, Field(allow_inf_nan=False, ge=-999_999, le=999_999)]

# Postgres integer. Each lower bound lives in its own type: a second Field()
# on the attribute would replace these bounds rather than add to them.
INT32_MAX = 2_147_483_647
Int32 = Annotated[int, Field(ge=-INT32_MAX - 1, le=INT32_MAX)]
Count = Annotated[int, Field(ge=0, le=INT32_MAX)]
PositiveCount = Annotated[int, Field(gt=0, le=INT32_MAX)]


def _plain_json(value: dict) -> dict:
    try:
        json.dumps(value, allow_nan=False, default=str)
    except ValueError:
        raise ValueError("numbers must be finite (no NaN or Infinity)")
    return value


# A free-form object stored as JSONB.
JsonObject = Annotated[dict, AfterValidator(_plain_json)]


def _in_utc_range(value: datetime) -> datetime:
    try:
        value.astimezone(timezone.utc)
    except OverflowError:
        raise ValueError("is out of range once converted to UTC")
    return value


# timestamptz: the driver converts to UTC, which fails for the first and last
# hours a datetime can hold.
Timestamp = Annotated[datetime, AfterValidator(_in_utc_range)]


def _label(value: Any) -> Any:
    return (value.strip() or None) if isinstance(value, str) else value


# An empty label would be a second run beside the unlabeled one for that date.
Label = Annotated[str | None, Field(max_length=64), BeforeValidator(_label)]


def _not_in_the_future(value: date) -> date:
    # A day of slack for a runner whose local date is ahead of UTC.
    if value > datetime.now(timezone.utc).date() + timedelta(days=1):
        raise ValueError("is in the future")
    return value


# The newest date is what the read routes serve, so a mistyped future one
# would hide every later snapshot until an admin deleted it.
SnapshotDate = Annotated[date, AfterValidator(_not_in_the_future)]


def unique_by(*fields: str) -> AfterValidator:
    """A check for a list of rows whose primary key is the run and `fields`:
    the same key twice is refused, naming the first repeat."""

    def check(rows: list) -> list:
        seen = set()
        for row in rows:
            key = tuple(getattr(row, field) for field in fields)
            if key in seen:
                named = ", ".join(f"{field} {str(value)!r}" for field, value in zip(fields, key))
                raise ValueError(f"has more than one row for {named}")
            seen.add(key)
        return rows

    return AfterValidator(check)


# A NUL, or half of a surrogate pair (whole pairs are one character by now).
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")


def _path_to(node: tuple | None) -> str:
    keys = []
    while node is not None:
        node, key = node
        keys.append(key)
    # Enough to find the spot; a value can sit thousands of levels deep.
    return ".".join(ascii(k) if isinstance(k, str) and not k.isidentifier() else str(k) for k in keys[::-1][:8])


def refuse_unstorable_text(payload: Any) -> Any:
    """Postgres takes neither character in text or JSONB, so one anywhere in
    the payload, keys included, would fail the insert. Checked once on the
    parsed body, because the bracket and the metadata are free-form. A loop
    rather than recursion: a deeply nested blob is allowed."""
    pending: list[tuple[Any, tuple | None]] = [(payload, None)]
    while pending:
        value, at = pending.pop()
        if isinstance(value, str):
            if _UNSTORABLE.search(value):
                raise ValueError(f"text at {_path_to(at)} has a NUL or half a surrogate pair")
        elif isinstance(value, dict):
            for key, item in value.items():
                pending.append((key, (at, key)))
                pending.append((item, (at, key)))
        elif isinstance(value, list):
            pending.extend((item, (at, i)) for i, item in enumerate(value))
    return payload


class SnapshotPayload(BaseModel):
    """Base of both ingest payloads."""

    @model_validator(mode="before")
    @classmethod
    def _text_can_be_stored(cls, payload: Any) -> Any:
        return refuse_unstorable_text(payload)


def to_json(value) -> str:
    """Serialize a JSON-compatible Python value for a parameterized INSERT."""
    return json.dumps(value, default=str)

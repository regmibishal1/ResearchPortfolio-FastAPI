"""Number and JSON types for the ingest payloads, matched to where each value
is stored, and the serializer for their JSONB columns. A value the column,
the JSONB or the JSON answers cannot hold is refused with a 422 when the
payload is read, instead of failing the insert.
"""
import json
from typing import Annotated

from pydantic import AfterValidator, Field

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


def to_json(value) -> str:
    """Serialize a JSON-compatible Python value for a parameterized INSERT."""
    return json.dumps(value, default=str)

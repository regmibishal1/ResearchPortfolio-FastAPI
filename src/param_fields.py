"""Types for path and query parameters that end up in a query: a value
Postgres cannot take is refused with a 422 instead of failing the query.

Give a parameter its description with Annotated[QueryText, Query(...)]. With
"= Query(...)" as the default, FastAPI drops the check without a word.
"""
from typing import Annotated

from pydantic import AfterValidator, Field

INT64_MAX = 2**63 - 1

# The id of a stored row (a Postgres bigint identity).
RowId = Annotated[int, Field(ge=1, le=INT64_MAX)]


def _without_nul(value: str) -> str:
    if "\x00" in value:
        raise ValueError("must not contain a NUL character")
    return value


# Postgres text cannot hold a NUL, not even in a comparison.
QueryText = Annotated[str, AfterValidator(_without_nul)]

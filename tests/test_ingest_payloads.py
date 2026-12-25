"""What the two ingest payloads refuse before anything reaches the database,
and that the message says where to look."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from src.endpoints import stocks_admin, worldcup_admin
from tests.db.conftest import stocks_payload, worldcup_payload

NUL = "a\x00b"
HALF_PAIR = json.loads('"\\ud800"')
FLAG = json.loads('"\\ud83c\\udde7\\ud83c\\uddf7"')


def _error(module, payload: dict) -> dict:
    with pytest.raises(ValidationError) as raised:
        module.IngestPayload.model_validate(payload)
    [error] = raised.value.errors()
    return error


def _with(payload: dict, path: list, value) -> dict:
    # Through JSON, so a list the sample uses twice becomes two lists.
    changed = json.loads(json.dumps(payload))
    target = changed
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return changed


def test_the_sample_payloads_are_accepted():
    stocks_admin.IngestPayload.model_validate(stocks_payload())
    worldcup_admin.IngestPayload.model_validate(worldcup_payload())


@pytest.mark.parametrize("text", [NUL, HALF_PAIR], ids=["nul", "half-pair"])
@pytest.mark.parametrize("module,payload,path,named", [
    (stocks_admin, stocks_payload(), ["companies", 0, "company_name"], "companies.0.company_name"),
    (stocks_admin, stocks_payload(), ["meta", "label"], "meta.label"),
    (stocks_admin, stocks_payload(), ["meta", "metadata"], "meta.metadata.note.0"),
    (worldcup_admin, worldcup_payload(), ["bracket", "group_winners", "A", 0], "bracket.group_winners.A.0"),
    (worldcup_admin, worldcup_payload(), ["bracket", "match_details", "Final", 0, "top_factors", 0, "label"],
     "bracket.match_details.Final.0.top_factors.0.label"),
], ids=["company", "label", "metadata", "bracket", "match-details"])
def test_text_postgres_cannot_store_is_refused_and_located(module, payload, path, named, text):
    value = {"note": [text]} if path[-1] == "metadata" else text
    message = _error(module, _with(payload, path, value))["msg"]
    assert f"text at {named} has a NUL or half a surrogate pair" in message


@pytest.mark.parametrize("text", [NUL, HALF_PAIR], ids=["nul", "half-pair"])
def test_a_key_postgres_cannot_store_is_refused(text):
    message = _error(stocks_admin, _with(stocks_payload(), ["meta", "metrics"], {text: 1.5}))["msg"]
    assert "text at meta.metrics." in message
    message.encode("utf-8")


@pytest.mark.parametrize("text", ["a\\u0000b", "a\\ud800b", FLAG, "Cote d'Ivoire \u00e9"])
def test_text_that_only_looks_unstorable_is_accepted(text):
    payload = _with(stocks_payload(), ["meta", "metadata"], {"note": text})
    assert stocks_admin.IngestPayload.model_validate(payload).meta.metadata == {"note": text}


def test_a_deeply_nested_blob_is_still_accepted():
    blob = json.loads("[" * 5000 + "]" * 5000)
    stocks_admin.IngestPayload.model_validate(_with(stocks_payload(), ["meta", "metadata"], {"deep": blob}))


@pytest.mark.parametrize("module,payload", [
    (stocks_admin, stocks_payload()), (worldcup_admin, worldcup_payload()),
], ids=["stocks", "worldcup"])
@pytest.mark.parametrize("stamp", ["0001-01-01T00:00:00+05:00", "9999-12-31T23:59:59-05:00"])
def test_a_run_time_with_no_utc_equivalent_is_refused(module, payload, stamp):
    error = _error(module, _with(payload, ["meta", "run_timestamp_utc"], stamp))
    assert error["loc"] == ("meta", "run_timestamp_utc")


@pytest.mark.parametrize("module,payload,rows,key", [
    (stocks_admin, stocks_payload(), "companies", "ticker 'AAPL'"),
    (stocks_admin, stocks_payload(), "sectors", "sector 'XLK'"),
    (stocks_admin, stocks_payload(), "track_record", "period_label '2026Q2'"),
    (worldcup_admin, worldcup_payload(), "team_probabilities", "team 'Spain'"),
    (worldcup_admin, worldcup_payload(), "played_matches",
     "match_date '2026-06-13', home_team 'France', away_team 'Brazil'"),
], ids=["ticker", "sector", "period", "team", "match"])
def test_the_same_row_twice_is_refused_by_name(module, payload, rows, key):
    error = _error(module, {**payload, rows: [*payload[rows], dict(payload[rows][0])]})
    assert error["loc"] == (rows,)
    assert f"has more than one row for {key}" in error["msg"]


def test_a_rematch_on_another_day_is_not_a_repeat():
    payload = worldcup_payload()
    again = {**payload["played_matches"][0], "match_date": "2026-07-10"}
    payload["played_matches"].append(again)
    worldcup_admin.IngestPayload.model_validate(payload)


@pytest.mark.parametrize("name", ["report_card", "scenarios", "retrospective"])
def test_a_served_blob_must_be_an_object_or_null(name):
    for bad in ([], "n/a", 3):
        error = _error(worldcup_admin, worldcup_payload(metadata={name: bad}))
        assert error["loc"] == ("meta", "metadata")
        assert f"{name} must be an object or null" in error["msg"]
    for fine in ({"a": 1}, {}, None):
        worldcup_admin.IngestPayload.model_validate(worldcup_payload(metadata={name: fine}))


BOTH = pytest.mark.parametrize("module,payload", [
    (stocks_admin, stocks_payload()), (worldcup_admin, worldcup_payload()),
], ids=["stocks", "worldcup"])


@BOTH
@pytest.mark.parametrize("sent,stored", [("", None), ("  ", None), (None, None), (" evening ", "evening")])
def test_an_empty_label_is_no_label(module, payload, sent, stored):
    assert module.IngestPayload.model_validate(_with(payload, ["meta", "label"], sent)).meta.label == stored


@BOTH
def test_a_snapshot_from_the_future_is_refused(module, payload):
    today = datetime.now(timezone.utc).date()
    # A runner east of UTC can already be on tomorrow's date.
    for fine in (today, today + timedelta(days=1)):
        changed = _with(payload, ["meta", "as_of_date"], fine.isoformat())
        assert module.IngestPayload.model_validate(changed).meta.as_of_date == fine
    error = _error(module, _with(payload, ["meta", "as_of_date"], (today + timedelta(days=3)).isoformat()))
    assert error["loc"] == ("meta", "as_of_date")


def test_a_stocks_window_that_ends_before_it_starts_is_refused():
    error = _error(stocks_admin, _with(stocks_payload(), ["meta", "start_date"], "2026-11-02"))
    assert "start_date is after end_date" in error["msg"]
    stocks_admin.IngestPayload.model_validate(_with(stocks_payload(), ["meta", "start_date"], "2026-11-01"))

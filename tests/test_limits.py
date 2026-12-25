"""Input limits: body size caps that apply before any auth, sampler bounds,
key comparisons that cannot crash, and the startup configuration check."""
import base64
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("RP_FASTAPI_API_KEY", "test-key-for-ci-only")

import pytest  # noqa: E402
from pydantic import ValidationError  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from src import dependency  # noqa: E402
from src.body_limit import DEFAULT_LIMIT, INGEST_LIMIT  # noqa: E402
from src.config import Settings  # noqa: E402
from src.endpoints import stocks_admin, worldcup_admin as wc_admin  # noqa: E402
from src.endpoints.stocks_admin import IngestRunMeta  # noqa: E402
from src.main import app  # noqa: E402

client = TestClient(app)
API_KEY = os.environ["RP_FASTAPI_API_KEY"]


def _sample(params: dict, distribution: str = "normal"):
    return client.post(
        "/stats/sample",
        json={"distribution": distribution, "params": params, "n_samples": 100},
        headers={"X-API-Key": API_KEY},
    )


@pytest.mark.parametrize(
    "path,limit",
    [("/stats/sample", DEFAULT_LIMIT), ("/worldcup/ingest", INGEST_LIMIT)],
)
def test_an_oversized_body_is_refused_before_auth(path, limit):
    # No key or token: the cap answers first, so nobody can make the worker
    # parse a huge body for free.
    response = client.post(
        path,
        content=b"x" * (limit + 1),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 413


def test_a_streamed_body_past_the_cap_is_refused():
    def chunks():
        for _ in range(DEFAULT_LIMIT // 1024 + 2):
            yield b"x" * 1024

    response = client.post(
        "/stats/sample",
        content=chunks(),
        headers={"Content-Type": "application/json", "X-API-Key": API_KEY},
    )
    assert response.status_code == 413


def test_a_bad_content_length_is_refused():
    response = client.post(
        "/stats/sample",
        content=b"{}",
        headers={"Content-Type": "application/json", "Content-Length": "-1"},
    )
    assert response.status_code == 413


def test_a_normal_body_still_goes_through():
    assert _sample({"mean": 0, "std": 1}).status_code == 200


@pytest.mark.parametrize(
    "params",
    [{"mean": 0, "std": 1e308}, {"mean": 1e12, "std": 1}, {"a": 1, "b": 2, "c": 3, "d": 4, "e": 5}],
    ids=["huge-std", "huge-mean", "too-many"],
)
def test_out_of_range_sampler_params_are_rejected(params):
    assert _sample(params).status_code == 422


def test_non_finite_sampler_params_are_rejected():
    response = client.post(
        "/stats/sample",
        content=b'{"distribution": "normal", "params": {"mean": 0, "std": Infinity}}',
        headers={"Content-Type": "application/json", "X-API-Key": API_KEY},
    )
    assert response.status_code == 422
    assert response.json()["detail"][0]["input"] == "inf"


def _raw_sample(body: str):
    # A server error is an answer to check here, not an exception to raise.
    return TestClient(app, raise_server_exceptions=False).post(
        "/stats/sample",
        content=body,
        headers={"Content-Type": "application/json", "X-API-Key": API_KEY},
    )


@pytest.mark.parametrize("depth", [900, 1000, 1500, 2000, 4000, 8000, 16000, 30000])
def test_a_deeply_nested_body_is_refused_not_a_crash(depth):
    response = _raw_sample('{"distribution": "normal", "params": ' + "[" * depth + "]" * depth + "}")
    # 400 is FastAPI's answer once the JSON parser itself gives up.
    assert response.status_code in (400, 422)
    if response.status_code == 422:
        assert response.json()["detail"][0]["loc"] == ["body", "params"]


def test_an_input_too_deep_to_echo_is_left_out():
    [error] = _raw_sample('{"distribution": "normal", "params": ' + "[" * 2000 + "]" * 2000 + "}").json()["detail"]
    assert error["type"] == "dict_type"
    assert "input" not in error


@pytest.mark.parametrize("body,where", [
    ('{"distribution": "\\ud800", "params": {}}', ["body", "distribution"]),
    ('{"distribution": "normal", "params": {"\\ud800": "x"}}', ["body", "params"]),
    ('{"distribution": "normal", "params": [{"\\ud800": 1}]}', ["body", "params"]),
], ids=["value", "key", "key-in-the-input"])
def test_half_a_surrogate_pair_is_refused_not_a_crash(body, where):
    response = _raw_sample(body)
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"][:2] == where


def test_params_numpy_refuses_are_a_400_not_a_500():
    # The largest rate the model lets through is one numpy can sample.
    assert _sample({"lambda": 1e9}, "poisson").status_code == 200
    assert _sample({"n": -5, "p": 0.5}, "binomial").status_code == 400


@pytest.mark.parametrize("distribution,params", [
    ("exponential", {"scale": 5e-324}),
    ("uniform", {"low": 1e9 - 1e-7, "high": 1e9}),
    ("beta", {"alpha": 1e-300, "beta": 1e-300}),
])
def test_samples_too_narrow_for_a_histogram_are_a_400_not_a_500(distribution, params):
    response = _sample(params, distribution)
    assert response.status_code in (200, 400), response.text
    if response.status_code == 200:
        assert all(b["count"] >= 0 for b in response.json()["histogram"])


def test_a_non_ascii_api_key_is_a_403_not_a_crash():
    response = client.post(
        "/stats/sample",
        json={"distribution": "normal", "params": {"mean": 0, "std": 1}},
        headers={"X-API-Key": "café".encode("utf-8")},
    )
    assert response.status_code == 403


def test_a_non_ascii_admin_token_is_a_403_not_a_crash(monkeypatch):
    monkeypatch.setenv("RP_FASTAPI_ADMIN_TOKEN", "an-admin-token-for-tests")
    response = client.post(
        "/stocks/ingest",
        json={},
        headers={"Authorization": "Bearer café".encode("utf-8")},
    )
    assert response.status_code == 403


@pytest.mark.parametrize(
    "value",
    ["", "not base64!", base64.b64encode(b"short").decode()],
    ids=["empty", "invalid", "too-short"],
)
def test_unusable_jwt_secrets_are_treated_as_unset(monkeypatch, value):
    monkeypatch.setenv("RP_FASTAPI_JWT_SECRET", value)
    assert dependency.jwt_secret_bytes() is None


def test_a_full_size_jwt_secret_is_used(monkeypatch):
    key = os.urandom(64)
    monkeypatch.setenv("RP_FASTAPI_JWT_SECRET", base64.b64encode(key).decode() + "\n")
    assert dependency.jwt_secret_bytes() == key


# Docker Compose passes a variable that is missing from .env as an empty string.
@pytest.mark.parametrize("admin_token", [None, ""], ids=["unset", "empty"])
def test_startup_reports_missing_configuration(monkeypatch, caplog, admin_token):
    if admin_token is None:
        monkeypatch.delenv("RP_FASTAPI_ADMIN_TOKEN", raising=False)
    else:
        monkeypatch.setenv("RP_FASTAPI_ADMIN_TOKEN", admin_token)
    monkeypatch.setenv("RP_FASTAPI_JWT_SECRET", "")
    with caplog.at_level(logging.ERROR):
        with TestClient(app):
            pass
    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert "Startup check: RP_FASTAPI_ADMIN_TOKEN is not set; admin routes will fail" in messages
    assert any(m.startswith("Startup check:") and "JWT secret" in m for m in messages)


def test_startup_says_nothing_about_a_token_that_is_set(monkeypatch, caplog):
    monkeypatch.setenv("RP_FASTAPI_ADMIN_TOKEN", "the-fastapi-token")
    with caplog.at_level(logging.DEBUG):
        with TestClient(app):
            pass
    assert not [r.getMessage() for r in caplog.records if "ADMIN_TOKEN" in r.getMessage()]


def _ingest_with(token: str):
    return client.post("/stocks/ingest", json={}, headers={"Authorization": f"Bearer {token}"})


def _past_the_gate(response) -> bool:
    # Without a writer database the route itself answers 503.
    return response.status_code not in (401, 403, 500)


@pytest.mark.parametrize("own", [None, ""], ids=["unset", "empty"])
def test_only_this_services_token_opens_the_ingest_routes(monkeypatch, own):
    # RP_ADMIN_TOKEN is a retired name that both services once shared.
    monkeypatch.setenv("RP_ADMIN_TOKEN", "the-retired-token")
    monkeypatch.setenv("RP_FASTAPI_ADMIN_TOKEN", "the-fastapi-token")
    assert _ingest_with("the-retired-token").status_code == 403
    assert _past_the_gate(_ingest_with("the-fastapi-token"))

    if own is None:
        monkeypatch.delenv("RP_FASTAPI_ADMIN_TOKEN")
    else:
        monkeypatch.setenv("RP_FASTAPI_ADMIN_TOKEN", own)
    assert _ingest_with("the-retired-token").status_code == 500
    assert _ingest_with("").status_code in (401, 403, 500)


@pytest.mark.parametrize(
    "value,expected",
    [("", False), ("0", False), ("false", False), ("off", False), ("1", True), ("true", True)],
)
def test_debug_parses_as_a_flag(monkeypatch, value, expected):
    monkeypatch.setenv("DEBUG", value)
    assert Settings().debug is expected


def test_stocks_metrics_may_be_null():
    payload = IngestRunMeta.model_validate(
        {
            "as_of_date": "2026-11-07",
            "universe_size": 500,
            "n_events": 10,
            "start_date": "2020-01-01",
            "end_date": "2026-11-06",
            "run_timestamp_utc": "2026-11-07T12:00:00Z",
            "metrics": {"sharpe": 1.2, "ic": None},
        }
    )
    assert payload.metrics["ic"] is None


def _rejects(model, data: dict) -> bool:
    try:
        model.model_validate(data)
    except ValidationError:
        return True
    return False


@pytest.mark.parametrize("value", [float("nan"), float("inf"), 1e6, -1e7])
def test_an_elo_the_column_cannot_hold_is_refused(value):
    team = {"team": "Spain", "winner_pct": 1, "final_pct": 1, "sf_pct": 1,
            "qf_pct": 1, "r16_pct": 1, "r32_pct": 1, "elo": value}
    assert _rejects(wc_admin.IngestTeamProb, team)
    assert not _rejects(wc_admin.IngestTeamProb, {**team, "elo": 2105.4})


@pytest.mark.parametrize("value", [float("nan"), float("-inf"), 1e7, -12_345_678.0])
def test_a_stocks_number_the_column_cannot_hold_is_refused(value):
    company = {"ticker": "AAPL", "sector": "45"}
    assert _rejects(stocks_admin.IngestCompany, {**company, "sue": value})
    assert _rejects(stocks_admin.IngestTrackRecord, {"period_label": "2025", "ic": value})
    assert not _rejects(stocks_admin.IngestCompany, {**company, "sue": -1.25, "lag_days": 30})


def test_integers_past_the_column_range_are_refused():
    assert _rejects(stocks_admin.IngestCompany, {"ticker": "A", "sector": "1", "lag_days": 2**31})
    assert _rejects(stocks_admin.IngestTrackRecord, {"period_label": "x", "n": -(2**31) - 1})


@pytest.mark.parametrize("bad", [
    {"sharpe": float("nan")},
    {"sharpe": float("inf")},
])
def test_metrics_must_be_finite(bad):
    meta = {"as_of_date": "2026-11-07", "universe_size": 500, "n_events": 10,
            "start_date": "2020-01-01", "end_date": "2026-11-06",
            "run_timestamp_utc": "2026-11-07T12:00:00Z"}
    assert _rejects(IngestRunMeta, {**meta, "metrics": bad})
    assert _rejects(IngestRunMeta, {**meta, "metadata": {"nested": [1, bad]}})
    assert not _rejects(IngestRunMeta, {**meta, "metadata": {"nested": [1, {"sharpe": 1.5}]}})


def test_shap_factors_must_be_finite():
    factor = {"feature": "elo_diff", "label": "Elo gap", "value": 120.0, "impact": float("nan")}
    assert _rejects(wc_admin.TopFactor, factor)
    assert not _rejects(wc_admin.TopFactor, {**factor, "impact": 0.12})


def test_counts_keep_their_lower_bound_as_well_as_the_column_limit():
    meta = {"as_of_date": "2026-11-07", "universe_size": 500, "n_events": 10,
            "start_date": "2020-01-01", "end_date": "2026-11-06",
            "run_timestamp_utc": "2026-11-07T12:00:00Z"}
    assert not _rejects(IngestRunMeta, meta)
    for field, bad in [("universe_size", 0), ("n_events", -1), ("universe_size", 2**31), ("n_events", 2**31)]:
        assert _rejects(IngestRunMeta, {**meta, field: bad}), (field, bad)
    played = {"match_date": "2026-06-20", "home_team": "A", "away_team": "B", "home_score": 1, "away_score": 0}
    assert not _rejects(wc_admin.IngestPlayedMatch, played)
    assert _rejects(wc_admin.IngestPlayedMatch, {**played, "home_score": -1})
    assert _rejects(stocks_admin.IngestSector, {"sector": "1", "sector_name": "x", "n_names": -1})

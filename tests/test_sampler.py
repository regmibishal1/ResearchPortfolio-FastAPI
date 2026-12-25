"""The sampler uses the parameters it was given, says which ones it used, and
keeps enough digits for a narrow distribution."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("RP_FASTAPI_API_KEY", "test-key-for-ci-only")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from src.endpoints.stats import DEFAULTS  # noqa: E402
from src.main import app  # noqa: E402

client = TestClient(app)


def _sample(distribution: str, params: dict):
    return client.post(
        "/stats/sample",
        json={"distribution": distribution, "params": params, "n_samples": 1000},
        headers={"X-API-Key": os.environ["RP_FASTAPI_API_KEY"]},
    )


@pytest.mark.parametrize("distribution,params,takes", [
    ("normal", {"sigma": 5}, "mean, std"),
    ("uniform", {"min": 0, "max": 5}, "low, high"),
    ("poisson", {"lam": 4}, "lambda"),
    ("binomial", {"n": 5, "p": 0.5, "q": 0.5}, "n, p"),
])
def test_a_parameter_the_distribution_does_not_take_is_refused(distribution, params, takes):
    response = _sample(distribution, params)
    assert response.status_code == 400
    assert response.json()["detail"] == f"{distribution} takes only: {takes}"


def test_binomial_trials_must_be_a_whole_number():
    assert _sample("binomial", {"n": 2.7, "p": 0.5}).status_code == 400
    assert _sample("binomial", {"n": 3, "p": 0.5}).json()["stats"]["max"] <= 3


@pytest.mark.parametrize("distribution", list(DEFAULTS))
def test_the_answer_names_every_parameter_used(distribution):
    assert _sample(distribution, {}).json()["params"] == DEFAULTS[distribution]


def test_a_given_parameter_is_echoed_beside_the_defaults():
    assert _sample("normal", {"std": 5}).json()["params"] == {"mean": 0.0, "std": 5.0}


@pytest.mark.parametrize("mean,std", [(0, 1e-8), (0, 1e-5), (0, 1), (1e6, 1), (1e6, 1e-3), (-1e9, 1e9)])
def test_bins_and_statistics_keep_their_digits_at_any_scale(mean, std):
    body = _sample("normal", {"mean": mean, "std": std}).json()
    bins = body["histogram"]
    edges = [b["bin_start"] for b in bins] + [bins[-1]["bin_end"]]
    assert all(low < high for low, high in zip(edges, edges[1:]))
    assert sum(b["count"] for b in bins) == 1000
    stats = body["stats"]
    assert stats["std"] == pytest.approx(std, rel=0.2)
    assert stats["min"] < stats["q25"] < stats["median"] < stats["q75"] < stats["max"]


def test_an_ordinary_answer_is_still_rounded():
    stats = _sample("normal", {}).json()["stats"]
    assert all(value == round(value, 4) for value in stats.values())

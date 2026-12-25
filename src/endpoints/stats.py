import logging
import math

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from typing import Annotated, Literal
import numpy as np

logger = logging.getLogger(__name__)
router = APIRouter()

DISTRIBUTIONS = Literal["normal", "uniform", "exponential", "beta", "binomial", "poisson"]

# Finite and within a range numpy samples without overflowing. Every
# distribution takes at most two parameters.
ParamValue = Annotated[float, Field(allow_inf_nan=False, ge=-1e9, le=1e9)]


class SampleRequest(BaseModel):
    distribution: DISTRIBUTIONS
    params: dict[Annotated[str, Field(max_length=16)], ParamValue] = Field(max_length=4)
    n_samples: int = Field(default=1000, ge=100, le=10000)
    n_bins: int = Field(default=40, ge=5, le=100)


class HistogramBin(BaseModel):
    bin_start: float
    bin_end: float
    count: int
    frequency: float  # proportion 0-1


class SampleResponse(BaseModel):
    histogram: list[HistogramBin]
    stats: dict[str, float]
    distribution: str
    params: dict[str, float]
    n_samples: int


# The parameters each distribution takes, with the value used for one that is
# left out.
DEFAULTS: dict[str, dict[str, float]] = {
    "normal": {"mean": 0.0, "std": 1.0},
    "uniform": {"low": 0.0, "high": 1.0},
    "exponential": {"scale": 1.0},
    "beta": {"alpha": 2.0, "beta": 5.0},
    "binomial": {"n": 10.0, "p": 0.5},
    "poisson": {"lambda": 3.0},
}


def _with_defaults(distribution: str, params: dict[str, float]) -> dict[str, float]:
    defaults = DEFAULTS[distribution]
    if not params.keys() <= defaults.keys():
        raise HTTPException(400, f"{distribution} takes only: {', '.join(defaults)}")
    return {**defaults, **params}


def _generate(distribution: str, params: dict[str, float], n: int) -> np.ndarray:
    rng = np.random.default_rng()

    match distribution:
        case "normal":
            if params["std"] <= 0:
                raise HTTPException(400, "std must be > 0")
            return rng.normal(params["mean"], params["std"], n)

        case "uniform":
            if params["low"] >= params["high"]:
                raise HTTPException(400, "low must be < high")
            return rng.uniform(params["low"], params["high"], n)

        case "exponential":
            if params["scale"] <= 0:
                raise HTTPException(400, "scale must be > 0")
            return rng.exponential(params["scale"], n)

        case "beta":
            if params["alpha"] <= 0 or params["beta"] <= 0:
                raise HTTPException(400, "alpha and beta must be > 0")
            return rng.beta(params["alpha"], params["beta"], n)

        case "binomial":
            trials, p = params["n"], params["p"]
            if trials < 1 or not trials.is_integer() or not (0 < p < 1):
                raise HTTPException(400, "n must be a whole number >= 1 and 0 < p < 1")
            return rng.binomial(int(trials), p, n).astype(float)

        case "poisson":
            if params["lambda"] <= 0:
                raise HTTPException(400, "lambda must be > 0")
            return rng.poisson(params["lambda"], n).astype(float)

        case _:
            raise HTTPException(400, f"Unknown distribution: {distribution}")


def _decimals(scale: float, at_least: int) -> int:
    """Decimal places that keep about four digits of a difference the size of
    `scale`, so a narrow distribution does not round to zeros."""
    return max(at_least, 4 - math.floor(math.log10(scale))) if scale > 0 else at_least


@router.post("/sample", response_model=SampleResponse)
async def sample_distribution(request: SampleRequest):
    """
    Sample from a statistical distribution and return histogram bins + summary
    stats. Gated by the shared API key (see src/main.py router mount).
    """
    # The parameter names are the caller's own text, so they stay out of the log.
    logger.info(
        "sample_distribution distribution=%s n=%d bins=%d",
        request.distribution,
        request.n_samples,
        request.n_bins,
    )
    params = _with_defaults(request.distribution, request.params)
    out_of_range = HTTPException(400, "Those parameters are out of range for this distribution")
    try:
        samples = _generate(request.distribution, params, request.n_samples)
        if not np.isfinite(samples).all():
            raise out_of_range
        # A range too narrow for the bins (a tiny scale, or bounds a hair
        # apart near 1e9) is refused by numpy here.
        counts, edges = np.histogram(samples, bins=request.n_bins)
    except (ValueError, OverflowError):
        raise out_of_range
    total = counts.sum()
    edge_places = _decimals(float(edges[1] - edges[0]), at_least=6)
    stat_places = _decimals(float(np.ptp(samples)), at_least=4)

    histogram = [
        HistogramBin(
            bin_start=round(float(edges[i]), edge_places),
            bin_end=round(float(edges[i + 1]), edge_places),
            count=int(counts[i]),
            frequency=round(float(counts[i]) / total, 6) if total > 0 else 0.0,
        )
        for i in range(len(counts))
    ]

    summary = {
        "mean": round(float(np.mean(samples)), stat_places),
        "std": round(float(np.std(samples)), stat_places),
        "min": round(float(np.min(samples)), stat_places),
        "max": round(float(np.max(samples)), stat_places),
        "median": round(float(np.median(samples)), stat_places),
        "q25": round(float(np.percentile(samples, 25)), stat_places),
        "q75": round(float(np.percentile(samples, 75)), stat_places),
    }

    return SampleResponse(
        histogram=histogram,
        stats=summary,
        distribution=request.distribution,
        params=params,
        n_samples=request.n_samples,
    )

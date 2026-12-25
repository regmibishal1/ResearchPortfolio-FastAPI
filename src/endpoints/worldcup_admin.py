"""Admin-only write endpoints for the worldcup schema.

Split from the read-side `worldcup` router so that the public read endpoints
can stay on the `has_api_key` gate while ingest is restricted to the
admin bearer token, never exposed to the UI.

Endpoints
---------
POST /worldcup/ingest    push a snapshot from a remote pipeline runner
"""

import logging
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from src.database import get_writer_db
from src.ingest_fields import (
    Count,
    Finite,
    JsonObject,
    Label,
    Numeric7_1,
    PositiveCount,
    SnapshotDate,
    SnapshotPayload,
    Timestamp,
    unique_by,
)
from src.ingest_fields import to_json as _json

logger = logging.getLogger(__name__)
router = APIRouter()


# ---------------------------------------------------------------------------
# Payload schemas
# ---------------------------------------------------------------------------
class IngestRunMeta(BaseModel):
    tournament_key: str = Field(default="2026", min_length=1, max_length=16)
    as_of_date: SnapshotDate
    label: Label = None
    n_simulations: PositiveCount
    n_played_matches_locked: Count
    run_timestamp_utc: Timestamp
    # Free-form analytics blobs (report_card, scenarios). Stored in the
    # runs.metadata JSONB column; optional for backwards compatibility.
    metadata: JsonObject = {}

    @field_validator("metadata")
    @classmethod
    def _served_blobs_are_objects(cls, value: dict) -> dict:
        # Each of these has its own read route, which answers an object or null.
        for name in ("report_card", "scenarios", "retrospective"):
            if not isinstance(value.get(name), dict | None):
                raise ValueError(f"{name} must be an object or null")
        return value


class IngestTeamProb(BaseModel):
    team: str = Field(min_length=1, max_length=64)
    winner_pct: float = Field(ge=0, le=100)
    final_pct: float = Field(ge=0, le=100)
    sf_pct: float = Field(ge=0, le=100)
    qf_pct: float = Field(ge=0, le=100)
    r16_pct: float = Field(ge=0, le=100)
    r32_pct: float = Field(ge=0, le=100)
    elo: Numeric7_1


class TopFactor(BaseModel):
    """One SHAP-derived contributor to the model's matchup prediction.

    `impact` is the raw SHAP value on the predicted class from the base
    XGBoost model (calibrated probabilities preserve the ordering). `favors`
    names the team the feature pushed the prediction toward, or None on the
    rare draw prediction.
    """
    feature: str
    label: str
    value: Finite
    impact: Finite
    favors: str | None = None


class MatchDetail(BaseModel):
    """Per-match scoreline record. Predicted score always present (from the
    Poisson xG solver); actual_score + winner + went_to_penalties only
    populated for knockout matches that have been played.
    """
    teams: list[str] = Field(min_length=2, max_length=2)
    predicted_score: list[int] = Field(min_length=2, max_length=2)
    # The model's pick for the matchup, present even when the predicted
    # scoreline is a draw. Optional for snapshots pushed before it existed.
    predicted_winner: str | None = None
    played: bool = False
    actual_score: list[int] | None = None
    went_to_penalties: bool = False
    winner: str | None = None
    top_factors: list[TopFactor] | None = None


class IngestBracket(BaseModel):
    group_winners: dict[str, list[str]]
    best_thirds: list[str]
    r32: list[list[str]]
    r16: list[list[str]]
    qf: list[list[str]]
    sf: list[list[str]]
    final_pair: list[str]
    champion: str = Field(min_length=1, max_length=64)
    # Per-round per-match scoreline details. Keyed by round name
    # ('R32'/'R16'/'QF'/'SF'/'Final'). Optional to keep the endpoint
    # backwards-compatible with older snapshot pushes.
    match_details: dict[str, list[MatchDetail]] | None = None


class IngestPlayedMatch(BaseModel):
    match_date: date
    home_team: str = Field(min_length=1, max_length=64)
    away_team: str = Field(min_length=1, max_length=64)
    home_score: Count
    away_score: Count
    group_name: str | None = Field(default=None, max_length=2)


class IngestPayload(SnapshotPayload):
    meta: IngestRunMeta
    team_probabilities: Annotated[list[IngestTeamProb], Field(min_length=1), unique_by("team")]
    bracket: IngestBracket
    played_matches: Annotated[
        list[IngestPlayedMatch], unique_by("match_date", "home_team", "away_team")
    ] = []


class IngestResponse(BaseModel):
    run_id: int
    rows_written: dict[str, int]


# ---------------------------------------------------------------------------
# Route
# ---------------------------------------------------------------------------
@router.post("/ingest", response_model=IngestResponse)
async def ingest_snapshot(
    payload: IngestPayload,
    db: AsyncSession = Depends(get_writer_db),
):
    """Push a prediction snapshot into the worldcup schema.

    Idempotent: re-posting the same (tournament_key, as_of_date, label)
    upserts the run row and replaces every satellite row inside one
    transaction. Used both by the workstation primary path and the NAS
    fallback container.

    What a payload leaves out of the optional data is kept from the stored
    snapshot: each key of the metadata, and the match details as long as the
    bracket still has the same pairings. Sending null clears it.
    """
    logger.info(
        "ingest_snapshot tournament=%s as_of=%s label=%s teams=%d played=%d",
        payload.meta.tournament_key,
        payload.meta.as_of_date.isoformat(),
        payload.meta.label,
        len(payload.team_probabilities),
        len(payload.played_matches),
    )

    async with db.begin():
        # --- 1. Upsert the run row ---
        result = await db.execute(
            text(
                """
                INSERT INTO worldcup.runs
                    (tournament_key, as_of_date, label, n_simulations,
                     n_played_matches_locked, run_timestamp_utc, metadata)
                VALUES (:tk, :date, :label, :nsim, :nplay, :ts,
                        CAST(:meta AS jsonb))
                ON CONFLICT (tournament_key, as_of_date, label) DO UPDATE
                    SET n_simulations           = EXCLUDED.n_simulations,
                        n_played_matches_locked = EXCLUDED.n_played_matches_locked,
                        run_timestamp_utc       = EXCLUDED.run_timestamp_utc,
                        metadata                = runs.metadata || EXCLUDED.metadata
                RETURNING id
                """
            ),
            {
                "tk": payload.meta.tournament_key,
                "date": payload.meta.as_of_date,
                "label": payload.meta.label,
                "nsim": payload.meta.n_simulations,
                "nplay": payload.meta.n_played_matches_locked,
                "ts": payload.meta.run_timestamp_utc,
                "meta": _json(payload.meta.metadata),
            },
        )
        run_id: int = result.scalar_one()

        # --- 2. Replace satellite tables for this run ---
        b = payload.bracket
        rounds = {
            "r32": _json(b.r32),
            "r16": _json(b.r16),
            "qf": _json(b.qf),
            "sf": _json(b.sf),
            "fp": _json(b.final_pair),
        }
        kept_details = None
        if "match_details" not in b.model_fields_set:
            kept = await db.execute(
                text(
                    """
                    SELECT match_details FROM worldcup.brackets
                    WHERE run_id = :rid
                      AND r32 = CAST(:r32 AS jsonb) AND r16 = CAST(:r16 AS jsonb)
                      AND qf = CAST(:qf AS jsonb) AND sf = CAST(:sf AS jsonb)
                      AND final_pair = CAST(:fp AS jsonb)
                    """
                ).columns(match_details=JSONB),
                {"rid": run_id, **rounds},
            )
            kept_details = kept.scalar_one_or_none()
        for table in ("team_probabilities", "brackets", "played_matches"):
            await db.execute(
                text(f"DELETE FROM worldcup.{table} WHERE run_id = :rid"),
                {"rid": run_id},
            )

        # --- 3. Team probabilities ---
        team_rows = [
            {
                "rid": run_id,
                "team": p.team,
                "win": p.winner_pct, "fin": p.final_pct, "sf": p.sf_pct,
                "qf": p.qf_pct, "r16": p.r16_pct, "r32": p.r32_pct,
                "elo": p.elo,
            }
            for p in payload.team_probabilities
        ]
        await db.execute(
            text(
                """
                INSERT INTO worldcup.team_probabilities
                    (run_id, team, winner_pct, final_pct, sf_pct,
                     qf_pct, r16_pct, r32_pct, elo)
                VALUES (:rid, :team, :win, :fin, :sf, :qf, :r16, :r32, :elo)
                """
            ),
            team_rows,
        )

        # --- 4. Bracket ---
        # Serialize match_details Pydantic models to plain dicts for JSONB
        # storage. None if there are none to store (old snapshots).
        if b.match_details is None:
            md_json = None if kept_details is None else _json(kept_details)
        else:
            md_json = _json(
                {
                    round_name: [m.model_dump() for m in matches]
                    for round_name, matches in b.match_details.items()
                }
            )
        await db.execute(
            text(
                """
                INSERT INTO worldcup.brackets
                    (run_id, group_winners, best_thirds, r32, r16, qf, sf,
                     final_pair, champion, match_details)
                VALUES (:rid, CAST(:gw AS jsonb), CAST(:bt AS jsonb),
                        CAST(:r32 AS jsonb), CAST(:r16 AS jsonb),
                        CAST(:qf AS jsonb), CAST(:sf AS jsonb),
                        CAST(:fp AS jsonb), :champ,
                        CAST(:md AS jsonb))
                """
            ),
            {
                "rid": run_id,
                "gw": _json(b.group_winners),
                "bt": _json(b.best_thirds),
                **rounds,
                "champ": b.champion,
                "md": md_json,
            },
        )

        # --- 5. Played matches (optional) ---
        if payload.played_matches:
            match_rows = [
                {
                    "rid": run_id,
                    "md": m.match_date,
                    "h": m.home_team, "a": m.away_team,
                    "hs": m.home_score, "as": m.away_score,
                    "g": m.group_name,
                }
                for m in payload.played_matches
            ]
            await db.execute(
                text(
                    """
                    INSERT INTO worldcup.played_matches
                        (run_id, match_date, home_team, away_team,
                         home_score, away_score, group_name)
                    VALUES (:rid, :md, :h, :a, :hs, :as, :g)
                    """
                ),
                match_rows,
            )

    return IngestResponse(
        run_id=run_id,
        rows_written={
            "team_probabilities": len(payload.team_probabilities),
            "brackets": 1,
            "played_matches": len(payload.played_matches),
        },
    )

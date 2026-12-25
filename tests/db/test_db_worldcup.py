"""World Cup ingest and read endpoints against a real Postgres: what goes in
through POST /worldcup/ingest comes back out of every GET /worldcup route,
re-ingest replaces a snapshot in place, and admins can delete one."""


def _ingest(api, payload) -> int:
    response = api.ingest("worldcup", payload)
    assert response.status_code == 200, response.text
    return response.json()["run_id"]


def test_reads_are_404_before_anything_is_ingested(api):
    for path in ("/worldcup/latest", "/worldcup/bracket", "/worldcup/report-card",
                 "/worldcup/scenarios", "/worldcup/retrospective", "/worldcup/played-matches",
                 "/worldcup/history"):
        response = api.get(path)
        assert response.status_code == 404, path
        assert response.json()["detail"] == "No runs found for tournament '2026'"


def test_ingest_reports_what_it_wrote(api, wc_payload):
    response = api.ingest("worldcup", wc_payload())
    assert response.status_code == 200
    body = response.json()
    assert isinstance(body["run_id"], int)
    assert body["rows_written"] == {"team_probabilities": 3, "brackets": 1, "played_matches": 2}


def test_latest_returns_the_run_and_leaderboard(api, wc_payload):
    run_id = _ingest(api, wc_payload())
    response = api.get("/worldcup/latest")
    assert response.status_code == 200
    assert response.headers["cache-control"].startswith("public")
    body = response.json()
    assert body["run"] == {
        "id": run_id,
        "tournament_key": "2026",
        "as_of_date": "2026-06-20",
        "label": None,
        "n_simulations": 2000000,
        "n_played_matches_locked": 2,
        "run_timestamp_utc": "2026-06-20T12:00:00Z",
    }
    board = body["leaderboard"]
    assert [row["team"] for row in board] == ["Spain", "France", "Brazil"]
    assert board[0] == {
        "team": "Spain", "winner_pct": 18.5, "final_pct": 32.375, "sf_pct": 46.25,
        "qf_pct": 64.75, "r16_pct": 83.25, "r32_pct": 100.0, "elo": 2000.5,
    }
    # NUMERIC(7,4) keeps four decimals exactly.
    assert board[1]["winner_pct"] == 15.25

    top = api.get("/worldcup/latest", limit=1).json()["leaderboard"]
    assert [row["team"] for row in top] == ["Spain"]


def test_bracket_round_trips_including_match_details(api, wc_payload):
    payload = wc_payload()
    run_id = _ingest(api, payload)
    body = api.get("/worldcup/bracket").json()
    assert body["run_id"] == run_id
    assert body["as_of_date"] == "2026-06-20"
    assert body["tournament_key"] == "2026"
    for key in ("group_winners", "best_thirds", "r32", "r16", "qf", "sf", "final_pair", "champion"):
        assert body[key] == payload["bracket"][key], key
    assert body["match_details"] == payload["bracket"]["match_details"]


def test_bracket_without_match_details_reads_back_as_null(api, wc_payload):
    _ingest(api, wc_payload(match_details=False))
    assert api.get("/worldcup/bracket").json()["match_details"] is None


def test_metadata_feeds_report_card_scenarios_and_retrospective(api, wc_payload):
    metadata = {
        "report_card": {"brier": 0.187, "matches": 64},
        "scenarios": {"Spain v France": {"Spain": 31.5, "France": 22.0}},
    }
    run_id = _ingest(api, wc_payload(metadata=metadata))
    card = api.get("/worldcup/report-card").json()
    assert card == {"run_id": run_id, "as_of_date": "2026-06-20", "report_card": metadata["report_card"]}
    assert api.get("/worldcup/scenarios").json()["scenarios"] == metadata["scenarios"]
    assert api.get("/worldcup/retrospective").json()["retrospective"] is None


def test_played_matches_come_back_in_date_order(api, wc_payload):
    run_id = _ingest(api, wc_payload())
    body = api.get("/worldcup/played-matches").json()
    assert body["run"]["id"] == run_id
    assert body["matches"] == [
        {"match_date": "2026-06-12", "home_team": "Spain", "away_team": "Brazil",
         "home_score": 2, "away_score": 0, "group_name": "A"},
        {"match_date": "2026-06-13", "home_team": "France", "away_team": "Brazil",
         "home_score": 1, "away_score": 1, "group_name": "A"},
    ]


def test_history_follows_each_team_across_snapshots(api, wc_payload):
    _ingest(api, wc_payload(as_of_date="2026-06-20", teams={"Spain": 18.5, "France": 15.25, "Brazil": 12.0}))
    _ingest(api, wc_payload(as_of_date="2026-06-21", teams={"Spain": 20.0, "France": 14.0, "Brazil": 11.5}))
    _ingest(api, wc_payload(as_of_date="2026-06-21", label="evening",
                            timestamp="2026-06-21T22:00:00+00:00",
                            teams={"Spain": 21.0, "France": 13.0, "Brazil": 11.0}))

    body = api.get("/worldcup/history").json()
    assert body["tournament_key"] == "2026"
    assert body["stage"] == "winner"
    series = {s["team"]: s["points"] for s in body["series"]}
    assert set(series) == {"Spain", "France", "Brazil"}
    assert series["Spain"] == [
        {"as_of_date": "2026-06-20", "label": None, "n_played_matches_locked": 2, "value": 18.5},
        {"as_of_date": "2026-06-21", "label": None, "n_played_matches_locked": 2, "value": 20.0},
        {"as_of_date": "2026-06-21", "label": "evening", "n_played_matches_locked": 2, "value": 21.0},
    ]

    final = api.get("/worldcup/history", stage="final", teams="France, Nowhere").json()
    assert [s["team"] for s in final["series"]] == ["France", "Nowhere"]
    assert [p["value"] for p in final["series"][0]["points"]] == [26.6875, 24.5, 22.75]
    assert final["series"][1]["points"] == []


def test_reingesting_the_same_snapshot_replaces_it_in_place(api, wc_payload):
    first = _ingest(api, wc_payload())
    again = _ingest(api, wc_payload(
        teams={"Germany": 30.0, "Spain": 10.0},
        champion="Germany",
        played=[{"match_date": "2026-06-14", "home_team": "Germany", "away_team": "Spain",
                 "home_score": 3, "away_score": 1, "group_name": "B"}],
    ))
    assert again == first

    board = api.get("/worldcup/latest").json()
    assert [row["team"] for row in board["leaderboard"]] == ["Germany", "Spain"]
    assert board["run"]["n_played_matches_locked"] == 1
    assert api.get("/worldcup/bracket").json()["champion"] == "Germany"
    matches = api.get("/worldcup/played-matches").json()["matches"]
    assert [m["home_team"] for m in matches] == ["Germany"]
    assert len(api.manage_get("/worldcup/runs").json()["runs"]) == 1


def test_a_labeled_run_is_a_separate_snapshot_on_the_same_date(api, wc_payload):
    plain = _ingest(api, wc_payload())
    labeled = _ingest(api, wc_payload(label="evening", timestamp="2026-06-20T22:00:00+00:00"))
    assert labeled != plain
    # The unique key treats NULL labels as equal, so the plain run is still
    # updated in place rather than duplicated.
    assert _ingest(api, wc_payload()) == plain
    runs = api.manage_get("/worldcup/runs").json()["runs"]
    assert sorted((r["id"], r["label"]) for r in runs) == [(plain, None), (labeled, "evening")]


def test_latest_is_the_last_write_on_the_newest_date_labeled_or_not(api, wc_payload):
    """Pins current behavior: _latest_run does not filter on label, so a
    labeled run written after the plain run of the same date is "latest"."""
    _ingest(api, wc_payload(as_of_date="2026-06-19", teams={"Brazil": 30.0, "Spain": 1.0}))
    plain = _ingest(api, wc_payload(as_of_date="2026-06-20"))
    labeled = _ingest(api, wc_payload(as_of_date="2026-06-20", label="evening",
                                      timestamp="2026-06-20T22:00:00+00:00"))
    latest = api.get("/worldcup/latest").json()["run"]
    assert (latest["id"], latest["label"]) == (labeled, "evening")

    # A plain run with a later timestamp than the labeled one wins again.
    _ingest(api, wc_payload(as_of_date="2026-06-20", timestamp="2026-06-20T23:00:00+00:00"))
    assert api.get("/worldcup/latest").json()["run"]["id"] == plain


def test_as_of_date_and_tournament_pick_a_specific_snapshot(api, wc_payload):
    older = _ingest(api, wc_payload(as_of_date="2026-06-19", champion="Brazil"))
    _ingest(api, wc_payload(as_of_date="2026-06-20"))
    other = _ingest(api, wc_payload(as_of_date="2025-06-01", tournament_key="2030", champion="France"))

    assert api.get("/worldcup/latest", as_of_date="2026-06-19").json()["run"]["id"] == older
    assert api.get("/worldcup/bracket", as_of_date="2026-06-19").json()["champion"] == "Brazil"
    assert api.get("/worldcup/bracket", tournament="2030").json()["run_id"] == other
    missing = api.get("/worldcup/latest", as_of_date="2026-01-01")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "No runs found for tournament '2026' on 2026-01-01"


def test_admin_delete_removes_the_run_and_everything_in_it(api, pg, wc_payload, authapi):
    keep = _ingest(api, wc_payload(as_of_date="2026-06-19"))
    gone = _ingest(api, wc_payload(as_of_date="2026-06-20"))

    assert api.manage_delete(f"/worldcup/runs/{gone}", role="USER").status_code == 403
    assert api.get("/worldcup/latest").json()["run"]["id"] == gone

    response = api.manage_delete(f"/worldcup/runs/{gone}")
    assert response.status_code == 204
    assert response.headers["cache-control"] == "no-store"
    assert api.get("/worldcup/latest").json()["run"]["id"] == keep
    for table in ("team_probabilities", "brackets", "played_matches"):
        [(count,)] = pg.sql(f"SELECT count(*) FROM worldcup.{table} WHERE run_id = :rid", {"rid": gone})
        assert count == 0, table
    [(kept,)] = pg.sql("SELECT count(*) FROM worldcup.team_probabilities WHERE run_id = :rid", {"rid": keep})
    assert kept == 3

    assert api.manage_delete(f"/worldcup/runs/{gone}").status_code == 404


def test_teams_level_on_title_odds_rank_by_how_far_they_got(api, wc_payload):
    # As after the final: the champion at 100 and everyone else at 0, pushed
    # in an order that is not the ranking.
    payload = wc_payload(teams={f"Team {i:02d}": 0.0 for i in range(12)} | {"Winner": 100.0})
    rows = {row["team"]: row for row in payload["team_probabilities"]}
    rows["Team 11"]["final_pct"] = 100.0
    rows["Team 07"]["sf_pct"] = rows["Team 03"]["sf_pct"] = 100.0
    rows["Team 09"]["qf_pct"] = 100.0
    rows["Team 05"]["r16_pct"] = 100.0
    rows["Team 10"]["r32_pct"] = 100.0
    api.ingest("worldcup", payload)

    ranked = ["Winner", "Team 11", "Team 03", "Team 07", "Team 09", "Team 05", "Team 10",
              "Team 00", "Team 01", "Team 02", "Team 04", "Team 06", "Team 08"]
    assert [r["team"] for r in api.get("/worldcup/latest").json()["leaderboard"]] == ranked
    assert [r["team"] for r in api.get("/worldcup/latest", limit=3).json()["leaderboard"]] == ranked[:3]
    assert [r["team"] for r in api.get("/worldcup/history").json()["series"]] == ranked[:10]


def test_the_later_run_wins_when_two_carry_the_same_timestamp(api, pg, wc_payload):
    stamp = "2026-06-20T12:00:00+00:00"
    plain = _ingest(api, wc_payload(timestamp=stamp))
    rerun = _ingest(api, wc_payload(timestamp=stamp, label="evening"))
    assert rerun > plain
    # Rewriting the first row moves it behind the second one on disk.
    for run_id in (plain, rerun, plain):
        pg.sql("UPDATE worldcup.runs SET n_simulations = n_simulations + 1 WHERE id = :id", {"id": run_id})
        for path in ("latest", "played-matches"):
            assert api.get(f"/worldcup/{path}").json()["run"]["id"] == rerun
        points = api.get("/worldcup/history", teams="Spain").json()["series"][0]["points"]
        assert [p["label"] for p in points] == [None, "evening"]


BLOBS = {"report_card": {"accuracy": 0.61}, "scenarios": {"matches": [1]}, "retrospective": {"complete": True}}


def _blobs(api) -> dict:
    return {
        "report_card": api.get("/worldcup/report-card").json()["report_card"],
        "scenarios": api.get("/worldcup/scenarios").json()["scenarios"],
        "retrospective": api.get("/worldcup/retrospective").json()["retrospective"],
    }


def test_a_repush_keeps_the_analytics_it_leaves_out(api, wc_payload):
    run_id = _ingest(api, wc_payload(metadata=BLOBS))
    without = wc_payload()
    del without["meta"]["metadata"]
    assert _ingest(api, without) == run_id
    assert _blobs(api) == BLOBS

    _ingest(api, wc_payload(metadata={"report_card": {"accuracy": 0.62}}))
    assert _blobs(api) == {**BLOBS, "report_card": {"accuracy": 0.62}}


def test_a_repush_can_still_clear_the_analytics(api, wc_payload):
    _ingest(api, wc_payload(metadata=BLOBS))
    _ingest(api, wc_payload(metadata={"scenarios": None}))
    assert _blobs(api) == {**BLOBS, "scenarios": None}


def test_a_repush_keeps_match_details_only_for_the_same_pairings(api, wc_payload):
    def details():
        return api.get("/worldcup/bracket").json()["match_details"]

    _ingest(api, wc_payload())
    stored = details()
    assert stored["Final"][0]["teams"] == ["Spain", "France"]
    _ingest(api, wc_payload(match_details=False))
    assert details() == stored

    cleared = wc_payload(match_details=False)
    cleared["bracket"]["match_details"] = None
    _ingest(api, cleared)
    assert details() is None

    _ingest(api, wc_payload())
    _ingest(api, wc_payload(match_details=False, teams={"Germany": 30.0, "Spain": 10.0}, champion="Germany"))
    assert details() is None


def test_another_snapshot_never_borrows_the_stored_analytics(api, wc_payload):
    _ingest(api, wc_payload(metadata=BLOBS))
    _ingest(api, wc_payload(as_of_date="2026-06-21", match_details=False))
    assert _blobs(api) == dict.fromkeys(BLOBS)
    assert api.get("/worldcup/bracket").json()["match_details"] is None

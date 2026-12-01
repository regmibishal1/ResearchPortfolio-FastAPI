"""The admin dashboard's World Cup queries against a real Postgres: the run
list with its team counts, and the diff between two snapshots."""
from datetime import date


def _ingest(api, payload) -> int:
    response = api.ingest("worldcup", payload)
    assert response.status_code == 200, response.text
    return response.json()["run_id"]


def test_runs_list_newest_first_with_team_counts(api, pg, wc_payload):
    older = _ingest(api, wc_payload(as_of_date="2026-06-19"))
    plain = _ingest(api, wc_payload(as_of_date="2026-06-20", teams={"Spain": 20.0, "France": 10.0}))
    labeled = _ingest(api, wc_payload(as_of_date="2026-06-20", label="evening",
                                      timestamp="2026-06-20T22:00:00+00:00"))
    # A run row with no team rows (written outside the ingest endpoint) still
    # lists, with a count of zero.
    [(bare,)] = pg.sql(
        "INSERT INTO worldcup.runs (tournament_key, as_of_date, n_simulations, n_played_matches_locked) "
        "VALUES (:tk, :d, :n, :p) RETURNING id",
        {"tk": "2026", "d": date(2026, 6, 18), "n": 10, "p": 0},
    )

    response = api.manage_get("/worldcup/runs")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    runs = response.json()["runs"]
    assert [(r["id"], r["label"], r["teams"]) for r in runs] == [
        (labeled, "evening", 3),
        (plain, None, 2),
        (older, None, 3),
        (bare, None, 0),
    ]
    assert runs[0]["n_simulations"] == 2000000
    assert runs[0]["run_timestamp_utc"] == "2026-06-20T22:00:00Z"


def test_diff_lines_up_teams_and_sorts_by_biggest_move(api, wc_payload):
    before = _ingest(api, wc_payload(as_of_date="2026-06-19",
                                     teams={"Spain": 18.5, "France": 15.25, "Brazil": 12.0}))
    after = _ingest(api, wc_payload(as_of_date="2026-06-20",
                                    teams={"Spain": 20.0, "France": 9.25, "Germany": 4.0}))

    response = api.manage_get("/worldcup/diff", before=before, after=after)
    assert response.status_code == 200
    body = response.json()
    assert body["before"]["id"] == before and body["before"]["teams"] == 3
    assert body["after"]["id"] == after
    assert body["teams"] == [
        {"team": "Brazil", "winner_before": 12.0, "winner_after": None, "winner_change": -12.0,
         "final_before": 21.0, "final_after": None},
        {"team": "France", "winner_before": 15.25, "winner_after": 9.25, "winner_change": -6.0,
         "final_before": 26.6875, "final_after": 16.1875},
        {"team": "Germany", "winner_before": None, "winner_after": 4.0, "winner_change": 4.0,
         "final_before": None, "final_after": 7.0},
        {"team": "Spain", "winner_before": 18.5, "winner_after": 20.0, "winner_change": 1.5,
         "final_before": 32.375, "final_after": 35.0},
    ]


def test_diff_of_a_missing_snapshot_is_404(api, wc_payload):
    run_id = _ingest(api, wc_payload())
    response = api.manage_get("/worldcup/diff", before=run_id, after=run_id + 1000)
    assert response.status_code == 404
    assert response.json()["detail"] == "No such snapshot"


def test_diff_of_a_run_with_itself_shows_no_change(api, wc_payload):
    run_id = _ingest(api, wc_payload())
    teams = api.manage_get("/worldcup/diff", before=run_id, after=run_id).json()["teams"]
    assert [t["winner_change"] for t in teams] == [0.0, 0.0, 0.0]

"""Input that Postgres cannot take is refused before it reaches a query."""
import pytest


@pytest.mark.parametrize("path", [
    "/worldcup/latest?tournament=%00",
    "/worldcup/bracket?tournament=2026%00",
    "/worldcup/report-card?tournament=%00",
    "/worldcup/scenarios?tournament=%00",
    "/worldcup/retrospective?tournament=%00",
    "/worldcup/played-matches?tournament=%00",
    "/worldcup/history?tournament=%00",
    "/worldcup/history?teams=Spain,%00",
    "/stocks/companies?sector=%00",
    "/stocks/company/%00",
])
def test_a_nul_in_a_read_parameter_is_refused(api, wc_payload, st_payload, path):
    api.ingest("worldcup", wc_payload())
    api.ingest("stocks", st_payload())
    response = api.client.get(path, headers={"X-API-Key": api.api_key})
    assert response.status_code == 422, response.text
    assert "NUL" in response.json()["detail"][0]["msg"]


def test_history_takes_every_team_name_at_once(api, wc_payload):
    api.ingest("worldcup", wc_payload())
    teams = [f"A team with a long name {i}" for i in range(200)]
    series = api.get("/worldcup/history", teams=",".join(teams)).json()["series"]
    assert [s["team"] for s in series] == teams


@pytest.mark.parametrize("run_id", [2**63, 0, -1])
def test_an_id_no_row_can_have_is_refused(api, authapi, run_id):
    assert api.manage_get("/worldcup/diff", before=run_id, after=1).status_code == 422
    assert api.manage_get("/worldcup/diff", before=1, after=run_id).status_code == 422
    assert api.manage_delete(f"/worldcup/runs/{run_id}").status_code == 422
    assert api.manage_delete(f"/stocks/runs/{run_id}").status_code == 422


def test_the_largest_possible_id_is_looked_up(api, authapi):
    assert api.manage_get("/worldcup/diff", before=2**63 - 1, after=1).status_code == 404
    assert api.manage_delete(f"/worldcup/runs/{2**63 - 1}").status_code == 404
    assert api.manage_delete(f"/stocks/runs/{2**63 - 1}").status_code == 404


def test_a_refused_snapshot_is_a_422_that_does_not_echo_it(api, wc_payload, st_payload):
    stocks = st_payload()
    stocks["companies"].append(dict(stocks["companies"][0]))
    worldcup = wc_payload()
    worldcup["bracket"]["best_thirds"] = ["a\x00b"]
    for kind, payload, where in (("stocks", stocks, ["body", "companies"]), ("worldcup", worldcup, ["body"])):
        response = api.ingest(kind, payload)
        assert response.status_code == 422, response.text
        [error] = response.json()["detail"]
        assert error["loc"] == where
        assert "input" not in error
        assert api.get(f"/{kind}/latest").status_code == 404

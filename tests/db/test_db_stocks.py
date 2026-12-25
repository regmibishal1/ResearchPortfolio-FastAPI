"""Stocks ingest and read endpoints against a real Postgres: what goes in
through POST /stocks/ingest comes back out of every GET /stocks route,
re-ingest replaces a snapshot in place, and admins can delete one."""


def _ingest(api, payload) -> int:
    response = api.ingest("stocks", payload)
    assert response.status_code == 200, response.text
    return response.json()["run_id"]


def test_reads_are_404_before_anything_is_ingested(api):
    for path in ("/stocks/latest", "/stocks/companies", "/stocks/track-record", "/stocks/company/AAPL"):
        response = api.get(path)
        assert response.status_code == 404, path
        assert response.json()["detail"] == "No stocks snapshots found"
    assert api.get("/stocks/history").json() == {"metric": "ic_t", "points": []}


def test_ingest_reports_what_it_wrote(api, st_payload):
    response = api.ingest("stocks", st_payload())
    assert response.status_code == 200
    assert response.json()["rows_written"] == {"sectors": 2, "companies": 3, "track_record": 2}


def test_latest_returns_the_run_metrics_and_sectors(api, st_payload):
    run_id = _ingest(api, st_payload())
    response = api.get("/stocks/latest")
    assert response.status_code == 200
    assert response.headers["cache-control"].startswith("public")
    body = response.json()
    assert body["run"] == {
        "id": run_id,
        "as_of_date": "2026-11-01",
        "label": None,
        "universe_size": 500,
        "n_events": 1234,
        "start_date": "2016-01-01",
        "end_date": "2026-11-01",
        "run_timestamp_utc": "2026-11-01T06:00:00Z",
        "metrics": {"ic_t": 2.5, "ic_mean": 0.05, "ls_sharpe": None},
    }
    assert body["sectors"] == [
        {"sector": "XLF", "sector_name": "Financials", "n_names": 1, "mean_sue": -0.5,
         "mean_predicted_vol": None, "mean_exret_63": None},
        {"sector": "XLK", "sector_name": "Technology", "n_names": 2, "mean_sue": 1.5,
         "mean_predicted_vol": 0.25, "mean_exret_63": 0.031},
    ]


def test_companies_sort_by_sue_with_nulls_last_and_filter_by_sector(api, st_payload):
    _ingest(api, st_payload())
    companies = api.get("/stocks/companies").json()["companies"]
    assert [c["ticker"] for c in companies] == ["AAPL", "JPM", "MSFT"]
    assert companies[0] == {
        "ticker": "AAPL", "sector": "XLK", "company_name": "Apple Inc.", "filed": "2026-10-30",
        "sue": 1.5, "rev_sue": 1.25, "ni_sue": 1.75, "lag_days": 2, "pre_vol": 0.21,
        "predicted_vol": 0.25, "exret_63": 0.031, "sue_quintile": 5,
    }
    assert companies[2]["sue"] is None and companies[2]["filed"] is None

    tech = api.get("/stocks/companies", sector="XLK").json()["companies"]
    assert [c["ticker"] for c in tech] == ["AAPL", "MSFT"]
    assert [c["ticker"] for c in api.get("/stocks/companies", limit=1).json()["companies"]] == ["AAPL"]


def test_company_detail_has_latest_signal_and_history(api, st_payload):
    _ingest(api, st_payload(as_of_date="2026-10-01"))
    newer = _ingest(api, st_payload(
        as_of_date="2026-11-01",
        companies=[{"ticker": "AAPL", "sector": "XLK", "sue": 2.0, "predicted_vol": 0.3, "exret_63": 0.01}],
    ))
    body = api.get("/stocks/company/aapl").json()
    assert body["run"]["id"] == newer
    assert body["latest"]["sue"] == 2.0
    assert body["history"] == [
        {"as_of_date": "2026-10-01", "label": None, "sue": 1.5, "predicted_vol": 0.25, "exret_63": 0.031},
        {"as_of_date": "2026-11-01", "label": None, "sue": 2.0, "predicted_vol": 0.3, "exret_63": 0.01},
    ]
    # JPM was in the older snapshot only.
    missing = api.get("/stocks/company/JPM")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "No signal for 'JPM' in the latest snapshot"


def test_track_record_is_ordered_by_period(api, st_payload):
    _ingest(api, st_payload())
    points = api.get("/stocks/track-record").json()["points"]
    assert points == [
        {"period_label": "2026Q1", "ic": None, "long_short_ret": None, "n": None},
        {"period_label": "2026Q2", "ic": 0.04, "long_short_ret": 0.012, "n": 410},
    ]


def test_optional_sections_can_be_empty(api, st_payload):
    _ingest(api, st_payload(sectors=False, track_record=False))
    assert api.get("/stocks/latest").json()["sectors"] == []
    assert api.get("/stocks/track-record").json()["points"] == []


def test_history_reads_one_metric_across_snapshots(api, st_payload):
    _ingest(api, st_payload(as_of_date="2026-10-01", metrics={"ic_t": 1.75}))
    _ingest(api, st_payload(as_of_date="2026-11-01", metrics={"ic_t": 2.5, "ls_sharpe": None}))
    _ingest(api, st_payload(as_of_date="2026-11-01", label="rerun",
                            timestamp="2026-11-01T18:00:00+00:00", metrics={"ic_t": 3.0}))
    body = api.get("/stocks/history").json()
    assert body["points"] == [
        {"as_of_date": "2026-10-01", "label": None, "value": 1.75},
        {"as_of_date": "2026-11-01", "label": None, "value": 2.5},
        {"as_of_date": "2026-11-01", "label": "rerun", "value": 3.0},
    ]
    sharpe = api.get("/stocks/history", metric="ls_sharpe").json()["points"]
    assert [p["value"] for p in sharpe] == [None, None, None]
    assert api.get("/stocks/history", metric="nope").status_code == 400


def test_reingest_replaces_in_place_and_labels_make_new_rows(api, st_payload):
    plain = _ingest(api, st_payload())
    assert _ingest(api, st_payload(companies=[{"ticker": "NVDA", "sector": "XLK", "sue": 3.0}])) == plain
    assert [c["ticker"] for c in api.get("/stocks/companies").json()["companies"]] == ["NVDA"]

    labeled = _ingest(api, st_payload(label="rerun", timestamp="2026-11-01T18:00:00+00:00"))
    assert labeled != plain
    # Same rule as World Cup: the last write on the newest date is latest.
    latest = api.get("/stocks/latest").json()["run"]
    assert (latest["id"], latest["label"]) == (labeled, "rerun")
    assert api.get("/stocks/latest", as_of_date="2026-11-01").json()["run"]["id"] == labeled
    assert api.get("/stocks/latest", as_of_date="2026-10-01").status_code == 404


def test_manage_lists_stocks_runs_with_company_counts(api, st_payload):
    older = _ingest(api, st_payload(as_of_date="2026-10-01"))
    newer = _ingest(api, st_payload(as_of_date="2026-11-01",
                                    companies=[{"ticker": "AAPL", "sector": "XLK"}]))
    runs = api.manage_get("/stocks/runs").json()["runs"]
    assert [(r["id"], r["companies"]) for r in runs] == [(newer, 1), (older, 3)]
    assert runs[0]["universe_size"] == 500 and runs[0]["start_date"] == "2016-01-01"


def test_admin_delete_removes_the_run_and_everything_in_it(api, pg, st_payload, authapi):
    keep = _ingest(api, st_payload(as_of_date="2026-10-01"))
    gone = _ingest(api, st_payload(as_of_date="2026-11-01"))

    assert api.manage_delete(f"/stocks/runs/{gone}").status_code == 204
    assert api.get("/stocks/latest").json()["run"]["id"] == keep
    for table in ("sectors", "companies", "track_record"):
        [(count,)] = pg.sql(f"SELECT count(*) FROM stocks.{table} WHERE run_id = :rid", {"rid": gone})
        assert count == 0, table
    assert api.manage_delete(f"/stocks/runs/{gone}").status_code == 404


def test_the_later_run_wins_when_two_carry_the_same_timestamp(api, pg, st_payload):
    stamp = "2026-11-01T06:00:00+00:00"
    plain = _ingest(api, st_payload(timestamp=stamp))
    rerun = _ingest(api, st_payload(timestamp=stamp, label="rerun"))
    assert rerun > plain
    for run_id in (plain, rerun, plain):
        pg.sql("UPDATE stocks.runs SET n_events = n_events + 1 WHERE id = :id", {"id": run_id})
        assert api.get("/stocks/latest").json()["run"]["id"] == rerun
        assert [p["label"] for p in api.get("/stocks/history").json()["points"]] == [None, "rerun"]
        assert [p["label"] for p in api.get("/stocks/company/AAPL").json()["history"]] == [None, "rerun"]


def test_companies_level_on_sue_come_back_by_ticker(api, st_payload):
    tickers = ["MMM", "ZTS", "ABT", "KO", "GE"]
    companies = [{"ticker": t, "sector": "XLK", "sue": None if t in ("KO", "GE") else 1.5} for t in tickers]
    _ingest(api, st_payload(companies=companies))
    assert [c["ticker"] for c in api.get("/stocks/companies").json()["companies"]] == [
        "ABT", "MMM", "ZTS", "GE", "KO"]


def test_an_empty_label_replaces_the_unlabeled_run(api, st_payload):
    assert _ingest(api, st_payload()) == _ingest(api, st_payload(label=" "))
    assert len(api.get("/stocks/history").json()["points"]) == 1


def test_reads_may_be_cached_for_a_few_minutes_only(api, st_payload):
    _ingest(api, st_payload())
    assert api.get("/stocks/latest").headers["cache-control"] == "public, max-age=300, stale-while-revalidate=60"


def test_a_repush_keeps_the_metrics_it_leaves_out(api, st_payload):
    def metrics():
        return api.get("/stocks/latest").json()["run"]["metrics"]

    _ingest(api, st_payload(metrics={"ic_t": 2.5, "ic_mean": 0.05}))
    _ingest(api, st_payload(metrics={}))
    assert metrics() == {"ic_t": 2.5, "ic_mean": 0.05}
    _ingest(api, st_payload(metrics={"ic_t": 3.0, "ic_mean": None}))
    assert metrics() == {"ic_t": 3.0, "ic_mean": None}

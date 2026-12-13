import gzip
import json

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from app import agent_dashboard as dashboard, main


EARLY = "2026-09-07T14:00:00"
LATER = "2026-09-09T14:00:00"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(main, "AGENT_TRACKER_DIR", tmp_path / "agent_tracker")
    monkeypatch.setattr(main, "_AGENT_DASHBOARD_CACHE", {})
    monkeypatch.setattr(main, "sync_agent_results_if_enabled", lambda _: {})
    monkeypatch.setattr(dashboard, "_SECTOR_MAP", {})
    return TestClient(main.app)


def tracker(root, updates, *, reordered=False, trades=()):
    path = root / "agent_tracker" / dashboard.TRACKER_NAME
    path.parent.mkdir()
    wb = Workbook()
    wb.active.title = "Settings"
    wb.active.append(["key", "value"])
    wb.active.append(["starting_capital_usd", 1000])
    if not reordered:
        wb.create_sheet("Setup Watchlist")
    log = wb.create_sheet("Update Log")
    log.append(["header"] * 12)
    for stamp, run, decision in updates:
        log.append([stamp, run, "ABC", 1, "WATCH_READY", 900, 100, 10, 1, "", "", decision])
    if reordered:
        wb.create_sheet("Setup Watchlist")
    trade_log = wb.create_sheet("Trade Log")
    trade_log.append(["header"] * 32)
    for stamp, ticker in trades:
        trade_log.append([stamp, "BUY_SIMULATED", ticker, 100, None, 1, 1, 100, 0, 100, 0, 90, 110, 120, 10, "", ""])
    wb.create_sheet("Open Positions")
    wb.save(path)
    wb.close()


def artifact(root, name, payload):
    path = root / "agent_results" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


@pytest.mark.parametrize("value", ["", "2026-09-07z", "2026-9-7", "2026-02-30", "bad"])
def test_invalid_history_is_rejected_before_current_or_cached_reads(client, tmp_path, monkeypatch, value):
    def unexpected(*args):
        pytest.fail("Invalid date reached the dashboard read path")

    monkeypatch.setattr(main, "current_agent_dashboard", unexpected)
    monkeypatch.setattr(main, "cached_agent_dashboard", unexpected)
    assert client.get("/agent/data", params={"date": value}).status_code == 422
    assert dashboard.select_update([{"timestamp": EARLY}], value) == {}
    assert dashboard.build_agent_dashboard(tmp_path, value)["status"] == "invalid_date"


def test_no_cutoff_never_searches_other_runs():
    updates = [{"timestamp": LATER, "run_id": "later"}, {"timestamp": LATER, "run_id": "monitor_late"}]
    for missing in ({}, {"timestamp": EARLY}):
        assert dashboard.select_latest_scan_update(updates, missing) == {}
        assert dashboard.select_latest_monitor_update(updates, missing) == {}


def test_dated_download_and_chart_requests_cannot_read_live_state(client, tmp_path, monkeypatch):
    tracker(tmp_path, [(LATER, "later", "")])
    monkeypatch.setattr(main, "current_agent_dashboard", lambda: pytest.fail("Read current scanner"))
    assert client.get("/agent/tracker?date=2026-09-07").status_code == 404
    assert client.post("/agent/diagnostic-chart?ticker=ABC&date=2026-09-07").status_code == 404
    assert client.get("/agent/tracker").status_code == 200


def test_explicit_zero_stays_distinct_from_a_missing_scanner(client, tmp_path):
    tracker(tmp_path, [(EARLY, "early", "")])
    artifact(tmp_path, "runtime/market_lens_agent_early.json",
             {"run_id": "early", "tickers_requested": 3, "result_cards_read": 0})
    run = client.get("/agent/data?date=2026-09-07").json()["latest_run"]
    assert run["run_status"] == "FAILED"
    assert run["scan_coverage"]["received"] == 0
    assert run["scan_coverage"]["estimated"] is False
    assert run["scan_coverage"]["missing"] == 3
    assert run["missing_tickers"] == []


def test_before_retention_is_unavailable_across_pages_without_reading_portfolio(client, tmp_path, monkeypatch):
    tracker(tmp_path, [(LATER, "later", "later.jsonl"), ("bad", "broken", "")])

    def unexpected(*args, **kwargs):
        pytest.fail("No matching update, so there is no portfolio to load")

    for name in ("read_trades", "read_setup_rows", "read_open_positions", "load_run_runtime_metrics"):
        monkeypatch.setattr(dashboard, name, unexpected)
    for params in ({}, {"compact": False}, {"section": "actions"}, {"section": "trades"}, {"section": "diagnostics"}):
        data = client.get("/agent/data", params={"date": "2026-09-06", **params}).json()
        assert data["status"] == "history_unavailable"
        assert data["snapshot"] == {
            "selected_date": "2026-09-06", "is_historical": True,
            "resolved_timestamp": None, "available_dates": ["2026-09-09"],
        }
        assert "summary" not in data and "latest_run" not in data and "items" not in data


def test_monitor_only_cannot_borrow_a_future_scan_or_decision(client, tmp_path):
    tracker(tmp_path, [(LATER, "later", "later.jsonl"), (EARLY, "monitor_early", "")])
    artifact(tmp_path, "decisions/later.jsonl", {"timestamp": LATER, "ticker": "LATER"})
    artifact(tmp_path, "runtime/market_lens_agent_later.json", {"result_cards_read": 99})
    data = client.get("/agent/data?date=2026-09-07&compact=false").json()
    assert data["status"] == "ok"
    assert data["latest_run"]["run_id"] == "monitor_early"
    assert data["latest_run"]["latest_scan_run_id"] is None
    assert data["latest_run"]["run_status"] == "UNAVAILABLE"
    assert data["latest_run"]["scan_coverage"]["coverage_pct"] is None
    assert data["latest_run"]["scan_complete"] is False
    assert data["latest_run"]["decision_jsonl_url"] == ""
    assert data["latest_setups"] == [] and data["latest_decisions"] == []
    assert data["system_health"]["latest_scan_at"] == ""
    assert not data["tracker_url"]


def test_dated_view_cannot_pick_a_newer_file_or_retroactive_outcomes(client, tmp_path):
    tracker(tmp_path, [(EARLY, "early", "mixed.jsonl")], trades=[(EARLY, "ABC")])
    path = tmp_path / "agent_tracker" / dashboard.TRACKER_NAME
    wb = load_workbook(path)
    log = wb["Trade Log"]
    log.cell(2, 20, json.dumps({"outcome_after_10d": 78, "outcome_backfill_checked_date": "2026-10-01"}))
    log.cell(2, 32, 78)
    wb.save(path)
    wb.close()
    artifact(tmp_path, "runtime/market_lens_agent_early.json", {"run_id": "later", "result_cards_read": 99})
    artifact(tmp_path, "decisions/mixed.jsonl", {"timestamp": LATER, "ticker": "ABC", "price": 200})
    data = client.get("/agent/data?date=2026-09-07&compact=false").json()
    assert data["latest_run"]["decision_jsonl_url"] == ""
    assert data["latest_run"]["scan_coverage"]["estimated"] is True
    assert data["latest_setups"] == []
    assert data["open_positions"][0]["current_price_usd"] == 100
    assert data["recent_trades"][0].get("outcome_after_10d") is None
    assert "outcome_after_10d" not in data["recent_trades"][0]["decision_json"]
    assert "outcome_backfill_checked_date" not in data["recent_trades"][0]["decision_json"]
    assert client.get("/agent/data?compact=false").json()["recent_trades"][0]["outcome_after_10d"] == 78


def test_cutoff_normalizes_utc_and_ignores_malformed_and_unordered_rows():
    rows = [{"timestamp": "2026-09-08T01:30:00+02:00"}, {"timestamp": EARLY},
            {"timestamp": "2026-09-07T23:30:00-02:00"}, {"timestamp": "2026-09-07T23:59:00junk"}]
    assert dashboard.select_update(rows, "2026-09-07") == rows[0]
    assert dashboard.available_dates(rows) == ["2026-09-07", "2026-09-08"]


@pytest.mark.parametrize("metrics", [None, {}, {"run_id": ""}, {"run_id": "later"}])
def test_only_matching_period_summaries_survive_same_week_overwrite(client, tmp_path, metrics):
    tracker(tmp_path, [(EARLY, "early", ""), (LATER, "later", "")])
    later = {"runtime_metrics": metrics, "WATCH_READY_count": 55}
    artifact(tmp_path, "summaries/weekly_summary_2026-W37.json", later)
    artifact(tmp_path, "summaries/daily_summary_2026-09-07.json",
             {"runtime_metrics": {"run_id": "early"}, "WATCH_READY_count": 2})
    artifact(tmp_path, "runtime/market_lens_agent_early.json",
             {"run_id": "early", "tickers_requested": 3, "result_cards_read": 1})
    data = client.get("/agent/data?date=2026-09-07").json()
    assert data["weekly_summary"] == {}
    assert data["daily_summary"] == {"WATCH_READY_count": 2}
    assert data["latest_run"]["run_status"] == "PARTIAL_OK"
    assert data["latest_run"]["scan_coverage"]["received"] == 1
    if metrics == {"run_id": "later"}:
        assert client.get("/agent/data?date=2026-09-09&compact=false").json()["weekly_summary"] == later
    assert client.get("/agent/data?compact=false").json()["weekly_summary"] == later


def test_as_of_cutoff_uses_retained_scan_and_its_gzip_download_across_pages(client, tmp_path, monkeypatch):
    monkeypatch.setattr(dashboard, "read_setup_rows", lambda *_a, **_k: pytest.fail("Read current watchlist"))
    tracker(tmp_path, [(EARLY, "early", "early.jsonl"), (LATER, "later", "later.jsonl"),
                       ("2026-09-07T15:00:00", "monitor_early", "")],
            reordered=True, trades=[(EARLY, "ABC"), (LATER, "FUTURE"), ("bad", "BROKEN")])
    path = tmp_path / "agent_results" / "decisions" / "early.jsonl.gz"
    path.parent.mkdir(parents=True)
    with gzip.open(path, "wt", encoding="utf-8") as stream:
        stream.write(json.dumps({"timestamp": EARLY, "ticker": "ABC", "final_action": "WATCH_READY", "price": 101}))
    artifact(tmp_path, "decisions/later.jsonl", {"timestamp": LATER, "ticker": "FUTURE"})
    data = client.get("/agent/data?date=2026-09-08&compact=false").json()
    assert data["status"] == "ok"
    assert data["latest_run"]["run_id"] == "monitor_early"
    assert data["latest_run"]["latest_scan_run_id"] == "early"
    assert data["latest_run"]["decision_jsonl_url"] == "/agent-results/decisions/early.jsonl"
    assert [row["run_id"] for row in data["recent_runs"]] == ["early", "monitor_early"]
    assert [row["ticker"] for row in data["open_positions"]] == ["ABC"]
    assert data["open_positions"][0]["current_price_usd"] == 101
    for section in ("trades", "actions", "diagnostics"):
        page = client.get("/agent/data", params={"date": "2026-09-08", "section": section}).json()
        assert [item["ticker"] for item in page["items"]] == ["ABC"]


@pytest.fixture
def current_client(client, tmp_path, monkeypatch):
    results = tmp_path / "agent_results"
    monkeypatch.setattr(main, "AGENT_RESULTS_DIR", results)
    monkeypatch.setattr(main, "DASHBOARD_SNAPSHOT_PATH", results / "dashboard_snapshot.json")
    monkeypatch.setattr(main, "sync_dashboard_snapshot_if_enabled", lambda _: {})
    monkeypatch.setattr(main, "sync_dashboard_snapshot_assets_if_enabled", lambda *_: {})
    monkeypatch.setattr(main, "merge_host_monitor_health", lambda _: True)
    monkeypatch.setattr("app.runtime_health.merge_runtime_health", lambda _: None)
    monkeypatch.delenv("MARKET_LENS_MONITOR_HEARTBEAT_PATH", raising=False)
    return client


def assert_candidates(client, expected):
    for compact in (False, True):
        data = client.get("/agent/data", params={"compact": compact}).json()
        assert data["status"] == "ok"
        assert [row["ticker"] for row in data["latest_setups"]] == expected
        assert [row["ticker"] for row in data["latest_decisions"]] == ([] if compact else expected)
        assert data["pagination"]["actions"]["total"] == len(expected)
        run = data["latest_run"]
        assert run["trade_ready_setups"] == len(expected)
        if not run["scan_coverage"]["received"]:
            assert run["valid_setups"] == 0
        assert run["action_counts"] == ({"WATCH_READY": 1} if expected else {})
        assert run["market_regime"] == ("NEUTRAL" if expected else "")
        assert data["risk_dashboard"]["market_regime"] == ("NEUTRAL" if expected else "UNKNOWN")
        diagnostics = data["decision_diagnostics"]
        assert diagnostics["watch_ready_count"] == diagnostics["total_results"] == len(expected)
        assert [row["ticker"] for row in diagnostics["closest_to_entry"]] == expected
    for section in ("actions", "diagnostics"):
        page = client.get("/agent/data", params={"section": section}).json()
        assert [row["ticker"] for row in page["items"]] == expected
        assert page["total"] == len(expected)
    return run


@pytest.mark.parametrize("received,current_row,expected", [
    (0, False, []), (0, True, []), (1, False, []), (1, True, ["ABC"]),
    (None, False, []), (None, True, ["ABC"]),
])
def test_current_scan_never_borrows_prior_watchlist_rows(current_client, tmp_path, received, current_row, expected):
    tracker(tmp_path, [(EARLY, "early", "early.jsonl"), (LATER, "later", ""),
                       ("2026-09-09T14:30:00", "monitor_later", "")])
    previous = {"timestamp": EARLY, "ticker": "OLD", "market_regime": "BULL", "final_action": "WATCH_READY"}
    artifact(tmp_path, "decisions/early.jsonl", previous)
    if received is not None:
        artifact(tmp_path, "runtime/market_lens_agent_later.json",
                 {"run_id": "later", "tickers_requested": 3, "result_cards_read": received})
    path = tmp_path / "agent_tracker" / dashboard.TRACKER_NAME
    wb = load_workbook(path)
    watchlist = wb["Setup Watchlist"]
    watchlist.append(["header"] * 18)
    decisions = [previous]
    if current_row:
        decisions.append({**previous, "timestamp": LATER, "ticker": "ABC", "market_regime": "NEUTRAL"})
    for row in decisions:
        watchlist.append([row["timestamp"], row["ticker"], "Breakout", 0.7, 100, 99, 100, 95, 110, 115,
                          2, "", "WATCH_READY", "", "", "", "", json.dumps(row)])
    wb.save(path)
    wb.close()
    run = assert_candidates(current_client, expected)
    assert run["latest_scan_run_id"] == "later" and run["run_id"] == "monitor_later"
    assert run["decision_jsonl_url"] == ""
    assert run["scan_coverage"]["estimated"] is (received is None)
    if received is not None:
        assert run["scan_coverage"]["received"] == received
        assert run["run_status"] == ("PARTIAL_OK" if received else "FAILED")
    historical = current_client.get("/agent/data?date=2026-09-07").json()
    assert [row["ticker"] for row in historical["latest_setups"]] == ["OLD"]


@pytest.mark.parametrize("received,expected", [(0, []), (1, ["ABC"])])
def test_saved_snapshot_rebuilds_stale_diagnostics_without_changing_file(current_client, tmp_path, received, expected):
    old = {"run_date": EARLY, "ticker": "OLD", "action": "WATCH_READY", "setup_type": "Breakout",
           "decision_json": {"timestamp": EARLY, "ticker": "OLD", "market_regime": "BULL"}}
    new = {**old, "run_date": LATER, "ticker": "ABC",
           "decision_json": {"timestamp": LATER, "ticker": "ABC", "market_regime": "NEUTRAL"}}
    saved = {
        "status": "ok", "summary": {}, "open_positions": [], "recent_trades": [],
        "latest_run": {"run_id": "monitor_later", "timestamp": "2026-09-09T14:30:00",
                       "latest_scan_timestamp": LATER, "latest_scan_run_id": "later",
                       "scan_coverage": {"requested": 3, "received": received}},
        "latest_setups": [old, new], "latest_decisions": [old["decision_json"]],
        "decision_diagnostics": dashboard.build_decision_diagnostics([old]),
        "risk_dashboard": {"market_regime": "BULL"}, "pagination": {"actions": {"total": 2}},
    }
    path = artifact(tmp_path, "dashboard_snapshot.json", saved)
    assert_candidates(current_client, expected)
    assert json.loads(path.read_text(encoding="utf-8")) == saved


@pytest.mark.parametrize("evidence,expected", [
    ({"scan_coverage": {"requested": 3, "received": 1, "missing_tickers": ["XYZ"]}}, ["ABC"]),
    ({"scan_coverage": {"requested": 3, "received": 1}}, []),
    ({"summary_text": "Scan status: completed: 0 results; 3 unavailable"}, []),
    ({"tickers": ["ABC"]}, ["ABC", "XYZ"]),
])
def test_snapshot_count_is_only_a_bound_when_recorded(evidence, expected):
    rows = [{"ticker": ticker, "run_date": LATER} for ticker in ("ABC", "XYZ")]
    rows.append({"ticker": "OLD", "run_date": LATER, "decision_json": {"timestamp": EARLY}})
    saved = {"latest_run": {"timestamp": LATER, **evidence}, "latest_setups": rows}
    dashboard.scope_snapshot_candidates(saved)
    assert [row["ticker"] for row in saved["latest_setups"]] == expected


@pytest.mark.parametrize("evidence,keep", [
    ({}, True),
    ({"scan_coverage": {"requested": 3, "received": 0}}, False),
    ({"result_cards_read": 1, "tickers_requested": 3}, False),
    ({"summary_text": "Scan status: completed: 0 results; 3 unavailable"}, False),
    ({"run_id": "monitor_only"}, False),
])
def test_undated_legacy_cards_only_survive_without_scanner_evidence(evidence, keep):
    rows = [{"ticker": "LEGACY", "action": "WATCH_READY"}]
    saved = {"latest_run": {"timestamp": LATER, **evidence}, "latest_setups": rows}
    enriched = main.enrich_agent_dashboard_snapshot(saved)
    assert enriched["latest_setups"] == (rows if keep else [])
    assert enriched["decision_diagnostics"]["watch_ready_count"] == int(keep)

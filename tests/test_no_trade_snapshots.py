from types import SimpleNamespace
from threading import Barrier

import pytest

from agent import market_lens_ui_agent as agent


def row(ticker, setup="NO_TRADE", candidates=()):
    return SimpleNamespace(ticker=ticker, setup_type=setup, current_price=100, setup_candidates=candidates)


def test_pair_default_off_and_skips_active_rows(monkeypatch):
    rows = [row("OPEN"), row("A"), row("B"), row("C", "VWAP"), row("D", candidates=[{}]), row("E")]
    context = SimpleNamespace(config=None)
    monkeypatch.delenv("MARKET_LENS_PAIR_NO_TRADE_SNAPSHOTS", raising=False)
    assert list(agent.allocation_snapshots(rows, {}, context)) == [(r, {}) for r in rows]
    monkeypatch.setenv("MARKET_LENS_PAIR_NO_TRADE_SNAPSHOTS", "true")
    barrier = Barrier(2)

    def fetch(ticker, price, config):
        assert ticker in ("A", "B")
        barrier.wait(timeout=3)
        return ticker

    monkeypatch.setattr(agent, "build_candidate_snapshot", fetch)
    result = list(agent.allocation_snapshots(rows, {"OPEN": {}}, context))
    assert [r for r, cache in result] == rows
    assert [cache for r, cache in result] == [{}, {"A": "A"}, {"B": "B"}, {}, {}, {}]


def test_failure_does_not_yield_partial_pair(monkeypatch):
    monkeypatch.setenv("MARKET_LENS_PAIR_NO_TRADE_SNAPSHOTS", "true")
    def fetch(ticker, *_):
        if ticker == "B":
            raise RuntimeError("failed")
        return ticker
    monkeypatch.setattr(agent, "build_candidate_snapshot", fetch)
    it = agent.allocation_snapshots([row("A"), row("B")], {}, SimpleNamespace(config=None))
    with pytest.raises(RuntimeError, match="failed"):
        next(it)


def test_duplicate_ticker_and_case_insensitive_existing_position_are_not_paired(monkeypatch):
    monkeypatch.setenv("MARKET_LENS_PAIR_NO_TRADE_SNAPSHOTS", "true")
    monkeypatch.setattr(agent, "build_candidate_snapshot", lambda *_: pytest.fail("unexpected paired call"))
    rows = [row("a"), row("A"), row("open"), row("B")]
    assert list(agent.allocation_snapshots(rows, {"OPEN": {}}, SimpleNamespace(config=None))) == [(r,{}) for r in rows]


@pytest.mark.parametrize("mixed", [False, True])
def test_real_workbook_path_has_same_decisions_and_rows_with_pairing(monkeypatch, tmp_path, mixed):
    from datetime import datetime
    from pathlib import Path
    import copy
    import json
    from openpyxl import Workbook, load_workbook
    from app import agent_risk, strategy
    from test_agent_entry_gates import context, _patch_risk_dependencies

    _patch_risk_dependencies(monkeypatch, confirmation_passed=False)
    snapshot = agent_risk.build_candidate_snapshot
    calls = []
    def frozen_snapshot(ticker, price, config):
        calls.append(ticker)
        result = snapshot(ticker, price, config)
        if ticker == "B":  # Same degraded provider evidence in both modes.
            result.warnings.append("fixture provider unavailable")
        return result

    monkeypatch.setattr(agent_risk, "build_candidate_snapshot", frozen_snapshot)
    monkeypatch.setattr(agent, "build_candidate_snapshot", frozen_snapshot)
    monkeypatch.setattr(agent_risk, "company_name_for", lambda ticker: ticker)
    tickers = ("A", "B", "WATCH", "ALT", "HELD", "NO_MARK")
    monkeypatch.setattr(agent, "base_universe", lambda: {ticker: "Technology" for ticker in tickers})
    def mark(ticker):
        if ticker == "NO_MARK":
            return {"position_market_data_status": "DATA_ERROR", "position_market_data_reason": "fixture no quote",
                    "position_execution_owner": "POSITION_MONITOR_COMPLETED_BARS"}
        assert ticker == "HELD"
        return {"position_market_data_status": "VALIDATED", "position_mark_price": 105.,
                "position_execution_owner": "POSITION_MONITOR_COMPLETED_BARS"}
    monkeypatch.setattr(strategy, "fetch_position_mark", mark)
    # Existing positions can retain charts, but this offline parity test
    # must not make chart/provider requests.
    monkeypatch.setattr(agent, "persist_chart_image", lambda *_args, **_kw: False)
    prefetched = []
    def prefetch(ticker, price, config):
        prefetched.append(ticker)
        return frozen_snapshot(ticker, price, config)
    monkeypatch.setattr(agent, "build_candidate_snapshot", prefetch)
    risk_context = context("BEAR")
    risk_context.sector_health = {"Technology": {"label": "Strong", "score": 80, "etf": "XLK"}}
    monkeypatch.setattr(agent, "build_agent_run_context", lambda **_: copy.deepcopy(risk_context))
    monkeypatch.setattr(agent, "RUN_DIR", tmp_path)
    monkeypatch.setattr(agent, "DECISION_DIR", tmp_path)
    monkeypatch.setattr(agent, "SUMMARY_DIR", tmp_path)
    monkeypatch.setenv("MARKET_LENS_TRADE_OUTCOME_BACKFILL_LIMIT", "0")
    monkeypatch.setattr(agent, "write_performance_summaries", lambda **_: {})
    monkeypatch.setattr(agent, "buy_notification_outbox_path", lambda: None)
    def no_buys(decisions, **_):
        assert not any(d.action == "BUY_SIMULATED" for _, d in decisions)
    monkeypatch.setattr(agent, "send_new_buy_notifications", no_buys)
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 7, 8, 14, 30, tzinfo=tz)
    monkeypatch.setattr(agent, "datetime", FrozenDateTime)
    tracker = tmp_path / "tracker.xlsx"
    settings = SimpleNamespace(excel_path=tracker, min_rr=2, analysis_period="6mo",
                               universe="smart-universe", tickers=[], url="http://fixture.invalid")
    decision_path = tmp_path / "decisions.jsonl"
    results = [agent.SetupResult(ticker=ticker, setup_type="No Trade", score=0.1,
                                 current_price=price, buy_zone_low=None, buy_zone_high=None,
                                 stop_loss=None, target_1=None, target_2=None, risk_reward=0,
                                 reason="fixture", raw_text="")
               for ticker, price in [("A",100.),("B",90.)]]

    def candidate(ticker, setup, score, price, rr, *, alternatives=None):
        return agent.SetupResult(ticker, setup, score, price, 98., 102., 95., 110., 120.,
                                 rr, "fixture", "", setup_candidates=alternatives)
    if mixed:
        # Existing NO_TRADE holdings must remain sequential, including an
        # old setup price above TP and an unavailable mark. Scanner cannot
        # invent monitor-owned exits; seed genuine persisted entry rows.
        results.extend([
            candidate("WATCH", "Breakout + Retest", .6, 100., 1.4),
            candidate("ALT", "No Trade", .1, 103., 0., alternatives=[
                {"setup_type":"VWAP Reclaim","professional_adjusted_score":.6,
                 "buy_zone_low":98.,"buy_zone_high":102.,"stop_loss":95.,
                 "target_1":110.,"target_2":120.,"risk_reward":2.0}]),
            candidate("HELD", "No Trade", .1, 150., 0.),
            candidate("NO_MARK", "No Trade", .1, 90., 0.),
        ])

    def evaluate(mode):
        monkeypatch.setenv("MARKET_LENS_PAIR_NO_TRADE_SNAPSHOTS", mode)
        wb = Workbook()
        wb.active.title = "Settings"
        wb.active.append(["Setting","Value"])
        for sheet in ("Trade Log", "Open Positions", "Setup Watchlist", "Update Log"):
            wb.create_sheet(sheet).append(["header"] * 32)
        if mixed:
            entries = {}
            for ticker in ("HELD", "NO_MARK"):
                entry = candidate(ticker, "Breakout + Retest", .7, 100., 3.)
                entry_decision = agent.Decision("BUY_SIMULATED", "historical fixture",
                                                quantity=10, cash_out_ils=1000., risk_ils=50.)
                timestamp = "2026-07-07T14:30:00+00:00"
                agent.append_trade_log_row(wb, timestamp, entry, entry_decision, 1., None)
                entries[ticker] = agent.position_from_buy(entry, entry_decision, 1., timestamp, None)
            agent.write_open_positions(wb, entries)
        wb.save(tracker)
        wb.close()
        errors = []
        result = agent.update_workbook(settings=settings, run_id="fixture",
            results=copy.deepcopy(results), screenshot_path=None,
            summary_path=tmp_path / "summary.md", decision_path=decision_path, errors=errors)
        assert result["excel_updated"]
        if mixed:
            assert result["run_status"] == "PARTIAL_OK" and len(errors) == 1
            assert errors[0].startswith("POSITION_MARK_UNAVAILABLE: NO_MARK")
            actions = {ticker: decision.action for ticker, decision in result["decisions"].items()}
            assert actions == {"HELD":"HOLD", "NO_MARK":"HOLD", "WATCH":"WATCH",
                               "A":"SKIP", "B":"SKIP", "ALT":"SKIP"}
            assert result["cash"] == 98_000. and result["exposure"] == 2050.
            assert result["open_positions"]["HELD"]["current_price"] == 105.
            assert result["open_positions"]["NO_MARK"]["current_price"] == 100.
        else:
            assert not errors
        saved = load_workbook(tracker)
        rows = {name: list(saved[name].values) for name in saved.sheetnames}
        saved.close()
        if mixed:
            assert len(rows["Trade Log"]) == 3  # two historical entries, no new orders
            assert len(rows["Open Positions"]) == 3
            assert len(rows["Setup Watchlist"]) == 7
        return (json.loads("[" + ",".join(decision_path.read_text().splitlines()) + "]"),
                rows, result["cash"], result["exposure"], result["open_positions"], errors)
    serial = evaluate("false")
    expected = ["A","B"] if not mixed else ["HELD","NO_MARK","WATCH","A","B","ALT"]
    assert calls == expected
    assert prefetched == []
    calls.clear()
    paired = evaluate("true")
    assert sorted(calls) == sorted(expected)
    assert sorted(prefetched) == ["A","B"]  # alternative + open holdings never overlap
    assert serial == paired

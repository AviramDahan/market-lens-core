import gzip
import json

from agent.opportunity_review import read_month, review


def sample(day, ticker="ABC", price=100, **fields):
    return dict(ticker=ticker, market_session_phase="REGULAR", price=price, setup_type="test",
                buy_zone_low=99, buy_zone_high=102, final_action="WATCH",
                market_session_timestamp=f"2026-12-{day:02d}T14:00:00-05:00",
                entry_confirmation_passed=True) | fields


def test_missing_days_are_not_replaced_by_the_next_observation():
    result = review([sample(1), sample(2, "XYZ", 50), sample(3, price=110), sample(4, price=105)])
    data = result["overall"]
    assert data["signals"] == data["rr_missing"] == 1
    assert data["observed_days_1"]["mean_pct"] is None
    assert data["observed_days_1"]["missing_quote"] == 1
    assert data["observed_days_3"]["mean_pct"] == 5
    assert data["observed_days_5"]["immature"] == 1


def test_first_confirmed_in_zone_and_last_regular_quote_only():
    rows = [sample(1, price=101, market_session_timestamp="2026-12-01T15:00:00-05:00"),
            sample(1, weighted_net_rr=2), sample(1, "XYZ", entry_confirmation_passed=False),
            sample(2, price=150, market_session_phase="AFTER_HOURS"), sample(2, price=90)]
    original = json.dumps(rows)
    data = review(rows)["overall"]
    assert data["signals"] == data["net_rr_at_least_2"] == 1
    assert data["observed_days_1"]["mean_pct"] == -10
    assert json.dumps(rows) == original


def test_archived_records_are_read_once(tmp_path):
    name = tmp_path / "market_lens_agent_20261201_123000.jsonl"
    name.write_text(json.dumps(sample(1)))
    with gzip.open(str(name) + ".gz", "wt") as fh:
        json.dump(sample(1), fh)
    assert len(list(read_month(tmp_path, "202612"))) == 1


def test_missing_scheduled_session_is_not_next_observed_day():
    result = review([sample(1), sample(3, price=110)], as_of="2026-12-03T17:00:00-05:00")
    data = result["overall"]
    assert data["observed_days_1"]["mean_pct"] == 10
    scheduled = data["scheduled_sessions_1"]
    assert scheduled["missing_scheduled_session"] == 1 and scheduled["measured"] == 0


def test_calendar_early_close_holiday_and_month_boundary(tmp_path):
    signal = sample(24, market_session_timestamp="2026-12-24T12:00:00-05:00")
    holiday = sample(25, price=999)
    after_close = sample(24, price=999)  # 14 NY on early-close day
    follow = sample(28, price=110)
    data = review([signal, holiday, after_close, follow], as_of="2026-12-28T15:00:00-05:00")
    assert data["overall"]["scheduled_sessions_1"]["immature"] == 1
    assert data["excluded"]["outside_exchange_regular_session"] == 2
    done = review([signal, holiday, after_close, follow], as_of="2026-12-28T17:00:00-05:00")
    assert done["overall"]["scheduled_sessions_1"]["mean_pct"] == 10
    dec = tmp_path / "market_lens_agent_20261231_140000.jsonl"
    jan = tmp_path / "market_lens_agent_20270104_140000.jsonl"
    dec.write_text(json.dumps(sample(31)))
    jan.write_text(json.dumps(sample(4, price=101, market_session_timestamp="2027-01-04T14:00:00-05:00")))
    data = review(read_month(tmp_path, "202612"), cohort_month="202612", as_of="2027-01-04T17:00:00-05:00")
    assert data["overall"]["signals"] == 1
    assert data["overall"]["scheduled_sessions_1"]["mean_pct"] == 1


def test_watch_denominators_and_persisted_floors_are_not_defaulted():
    rows = [sample(1, weighted_net_rr=2.1, gross_rr_decision=2.6, minimum_net_rr_required=2.5,
                   base_minimum_net_rr_required=2.0, entry_gate_blockers=["one", "other", "one"]),
            sample(1, price=103, entry_confirmation_passed=False, market_regime="BEAR"),
            sample(1, ticker="XYZ", entry_confirmation_passed=False, weighted_net_rr=0,
                   minimum_net_rr_required=2.0)]
    report = review(rows)
    assert report["coverage"]["watch_records"] == 3
    assert report["coverage"]["unique_watch_day_ticker_setup"] == 2
    assert report["overall"]["signals"] == 1
    assert report["overall"]["net_rr_at_least_2"] == 1
    assert report["overall"]["effective_weighted_floor"]["below"] == 1
    assert report["overall"]["base_weighted_floor"]["at_or_above"] == 1
    assert report["watch_gate_diagnostics"]["observations"]["blocker_counts_nonexclusive"] == {"one": 1, "other": 1}
    assert report["watch_gate_diagnostics"]["observations"]["explicit_bear_blocker"] == 0
    risk = report["watch_rr_diagnostics"]["observations"]
    assert risk["effective_weighted_floor"] == {"known": 2, "missing": 1, "below": 2, "at_or_above": 0}
    assert risk["gross_net_floor_comparison"]["gross_meets_but_net_below"] == 1


def test_benchmark_repetitions_are_collapsed_and_path_extrema_are_observations_only():
    state = {"regime_data_source": "CURRENT_COMPLETED_SESSION", "risk_point_contribution": -2}
    fields = {"market_regime_indicators": {"SPY": state, "QQQ": state},
              "market_regime_data_status": "HEALTHY"}
    rows = [sample(1, **fields), sample(1, ticker="X", **fields),
            sample(2, price=90, **fields), sample(2, price=110, **fields,
                market_session_timestamp="2026-12-02T15:00:00-05:00")]
    data = review(rows, as_of="2026-12-02T17:00:00-05:00")
    assert data["regime_diagnostics"]["sessions"] == 2
    assert data["regime_diagnostics"]["spy_qqq_healthy_current_pairs"] == 2
    interval = data["overall"]["scheduled_sessions_1"]
    assert interval["observed_high_move_pct_median"] == 10
    assert interval["observed_low_move_pct_median"] == -10
    assert interval["observed_path_partial_sessions"] == 0
    assert interval["observed_path_no_quotes"] == 1

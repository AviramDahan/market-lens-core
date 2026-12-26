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

"""Synthetic regressions for cached bars aging across their close boundary."""
from datetime import datetime, timezone

import pandas as pd
import pytest

from app.position_market_data import validated_position_frame
from app.regime_evidence import completed_regime_frame
from app.trading_clock import completed_frame


def at(h, m, s=0):
    return datetime(2026, 10, 8, h, m, s, tzinfo=timezone.utc)


def bars(stamps):
    index = pd.to_datetime(stamps, utc=True)
    return pd.DataFrame(
        {"Open": 100., "High": 101., "Low": 99., "Close": 100.}, index=index
    )


def test_30m_request_spanning_close_does_not_certify_last_bar():
    frame = bars(["2026-10-08T13:30:00Z", "2026-10-08T14:00:00Z"])
    frame.attrs.update(provider_request_started_at="2026-10-08T14:29:59Z",
                       provider_fetched_at="2026-10-08T14:30:01Z")
    assert completed_frame(frame, "30m", at(14, 30, 30)).index.tolist() == frame.index[:1].tolist()
    frame.attrs["provider_request_started_at"] = "2026-10-08T14:30:01Z"
    assert len(completed_frame(frame, "30m", at(14, 30, 30))) == 2


def test_cached_1m_bar_cannot_supply_a_position_mark_after_close():
    frame = bars(["2026-10-08T14:00:00Z", "2026-10-08T14:01:00Z"])
    frame.attrs["provider_fetched_at"] = "2026-10-08T14:01:20Z"
    assert validated_position_frame(frame, interval="1m", now=at(14, 2, 30)).index.tolist() == frame.index[:1].tolist()
    frame.attrs.clear()  # Historical fixtures without metadata keep their old contract.
    assert len(validated_position_frame(frame, interval="1m", now=at(14, 2, 30))) == 2


def test_regime_marks_previous_session_stale_when_cached_daily_bar_is_incomplete():
    frame = pd.DataFrame({"Close": [100., 101.]}, index=pd.to_datetime(["2026-10-07", "2026-10-08"]))
    frame.attrs["provider_fetched_at"] = "2026-10-08T19:59:59Z"
    result, evidence = completed_regime_frame(frame, at(20, 1))
    assert len(result) == 1
    assert evidence["last_bar_session"] == "2026-10-07"
    assert evidence["expected_completed_session"] == "2026-10-08"
    assert evidence["freshness_status"] == "STALE_SESSION"


@pytest.mark.parametrize("metadata", ["not-a-date", "2026-10-08T14:01:20", None])
def test_malformed_observation_timestamp_is_never_assumed_complete(metadata):
    frame = bars(["2026-10-08T14:01:00Z"])
    frame.attrs["provider_request_started_at"] = metadata
    with pytest.raises(ValueError, match="Invalid provider_request_started_at"):
        completed_frame(frame, "1m", at(14, 2, 30))
    with pytest.raises(ValueError, match="Invalid provider_request_started_at"):
        validated_position_frame(frame, interval="1m", now=at(14, 2, 30))

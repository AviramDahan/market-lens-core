"""Offline M0 contract for typed scanner data and result-card extraction."""

import pytest

from agent import market_lens_ui_agent as agent
from app import strategy
from app.models import ScanResult


def candidate(raw_price, card_price):
    result = ScanResult(
        ticker="TEST", setup_type="Breakout + Retest", score=0.72,
        current_price=raw_price, buy_zone=(99, 100), stop_loss=95,
        target_1=110, target_2=120, risk_reward=2.0, reason="fixture",
        setup_candidates=[{"setup_type": "Breakout + Retest", "score": 0.723}],
        detector_diagnostics=[{"detector": "other", "status": "FAILED"}],
    )
    card = agent.parse_result({
        "ticker": "TEST", "setup_type": "Breakout + Retest", "score": "0.72",
        "current_price": card_price, "buy_zone": "99.00 - 100.00", "stop_loss": "95.00",
        "targets": "110.00 / 120.00", "risk_reward": "2.00x", "reason": "fixture",
        "setup_candidates": result.setup_candidates,
        "detector_diagnostics": result.detector_diagnostics,
    })
    typed = strategy.normalize_strategy_candidate(result)
    parsed = strategy.normalize_strategy_candidate(card)
    assert parsed.setup_candidates == typed.setup_candidates == result.setup_candidates
    assert parsed.detector_diagnostics == typed.detector_diagnostics == result.detector_diagnostics
    return typed, card, parsed


def portfolio_context():
    return dict(
        open_positions={}, cash=10_000, exposure=0, max_position=1_000,
        max_total_exposure=4_000, max_risk=100, min_rr=2.0, sector_map={}, sector_health={},
    )


@pytest.mark.parametrize("raw_price,card_price,expected,amounts", [
    (100.01, "100.01", "WATCH", (0, 0, 0)),
    (100.0, "100.00", "BUY_SIMULATED", (10, 1_000, 50)),
])
def test_preliminary_buy_zone_parity_for_lossless_card_data(raw_price, card_price, expected, amounts):
    typed, card, parsed = candidate(raw_price, card_price)
    assert typed == parsed
    context = portfolio_context()
    preview = strategy.decide_strategy_candidate(typed, currency_rate=1.0, **context)
    worker = agent.decide(card, usd_ils=1.0, **context)
    for decision in (preview, worker):
        assert decision.action == expected
        assert (decision.quantity, decision.cash_out_ils, decision.risk_ils) == amounts
    assert context["open_positions"] == {}


def test_synthetic_boundary_distinguishes_authoritative_price_from_display():
    # Current cards can carry a rounded display value. Only the typed price is
    # asserted authoritative here; do not lock in the legacy worker decision.
    typed, _, parsed = candidate(100.004, "100.00")
    assert typed.current_price > typed.buy_zone_high
    assert parsed.current_price == parsed.buy_zone_high
    preview = strategy.decide_strategy_candidate(typed, currency_rate=1.0, **portfolio_context())
    assert preview.action == "WATCH"
    assert preview.quantity == 0

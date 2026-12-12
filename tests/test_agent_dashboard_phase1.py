from __future__ import annotations

from app.agent_dashboard import (
    build_position_attention,
    build_decision_diagnostics,
    build_position_timeline,
    build_risk_dashboard,
    compact_agent_dashboard_payload,
    compute_full_trade_performance,
    compute_realized_pnl,
    dashboard_section_payload,
    enrich_latest_run_status,
    historical_tracker_copy,
    load_run_runtime_metrics,
    read_decision_setup_rows,
    scan_status_counts,
    with_position_calculations,
    write_diagnostic_snapshot,
)
from agent.market_lens_ui_agent import merge_position_decision_json


def test_scan_status_counts_reads_partial_coverage() -> None:
    assert scan_status_counts("completed: 136 results; 3 unavailable") == (136, 3)
    assert scan_status_counts("failed") == (0, 0)


def test_runtime_loader_does_not_mix_missing_historical_run_with_latest(tmp_path) -> None:
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    (runtime_dir / "market_lens_agent_newer.json").write_text('{"run_status":"COMPLETE"}', encoding="utf-8")

    assert load_run_runtime_metrics(runtime_dir, "older") == {}


def test_old_snapshot_summary_is_backfilled_as_partial_ok() -> None:
    latest_run = enrich_latest_run_status(
        {
            "tickers": [f"T{index}" for index in range(136)],
            "summary_text": "Run status: OK\nScan status: completed: 136 results; 3 unavailable\n",
        }
    )

    assert latest_run["run_status"] == "PARTIAL_OK"
    assert latest_run["scan_complete"] is False
    assert latest_run["scan_coverage"]["requested"] == 139
    assert latest_run["scan_coverage"]["received"] == 136
    assert latest_run["scan_coverage"]["missing"] == 3
    assert latest_run["scan_coverage"]["source"] == "snapshot_summary"


def test_compute_realized_pnl_annotates_exit_trade_with_entry_and_r() -> None:
    trades = [
        {
            "timestamp": "2026-08-05T14:00:00",
            "action": "BUY_SIMULATED",
            "ticker": "AAA",
            "entry_price_usd": 100,
            "price_usd": 100,
            "quantity": 10,
            "cash_out_ils": 1000,
            "buy_value_ils": 1000,
            "cash_in_ils": 0,
            "stop_loss": 95,
        },
        {
            "timestamp": "2026-08-06T15:00:00",
            "action": "TAKE_PROFIT",
            "ticker": "AAA",
            "exit_price_usd": 112,
            "price_usd": 112,
            "quantity": 10,
            "cash_out_ils": 0,
            "cash_in_ils": 1120,
            "sell_value_ils": 1120,
            "stop_loss": 95,
        },
    ]

    result = compute_realized_pnl(trades)

    assert result["total"] == 120
    assert result["wins"] == 1
    assert result["losses"] == 0
    assert result["closed"][0]["entry_price_usd"] == 100
    assert result["closed"][0]["pnl_ils"] == 120
    assert result["closed"][0]["pnl_pct"] == 12
    assert result["closed"][0]["r_multiple"] == 2.4
    assert result["trades"][1]["pnl_ils"] == 120


def test_full_trade_winrate_counts_partial_then_breakeven_as_one_win() -> None:
    trades = [
        {
            "timestamp": "2026-08-05T14:00:00",
            "action": "BUY_SIMULATED",
            "ticker": "AAA",
            "entry_price_usd": 100,
            "price_usd": 100,
            "quantity": 10,
            "cash_out_ils": 1000,
            "buy_value_ils": 1000,
            "cash_in_ils": 0,
            "stop_loss": 95,
        },
        {
            "timestamp": "2026-08-05T15:00:00",
            "action": "TAKE_PARTIAL_PROFIT",
            "ticker": "AAA",
            "exit_price_usd": 110,
            "price_usd": 110,
            "quantity": 5,
            "cash_out_ils": 0,
            "cash_in_ils": 550,
            "sell_value_ils": 550,
            "stop_loss": 95,
        },
        {
            "timestamp": "2026-08-06T15:00:00",
            "action": "EXIT_STOP",
            "ticker": "AAA",
            "exit_price_usd": 100,
            "price_usd": 100,
            "quantity": 5,
            "cash_out_ils": 0,
            "cash_in_ils": 500,
            "sell_value_ils": 500,
            "stop_loss": 100,
        },
    ]

    exit_events = compute_realized_pnl(trades)
    full_trades = compute_full_trade_performance(trades)

    assert exit_events["wins"] == 1
    assert exit_events["losses"] == 0
    assert exit_events["breakeven"] == 1
    assert len(exit_events["closed"]) == 2
    assert full_trades["closed_count"] == 1
    assert full_trades["wins"] == 1
    assert full_trades["losses"] == 0
    assert full_trades["breakeven"] == 0
    assert full_trades["closed"][0]["pnl_ils"] == 50
    assert full_trades["closed"][0]["exit_actions"] == ["TAKE_PARTIAL_PROFIT", "EXIT_STOP"]


def test_full_trade_winrate_counts_stop_loss_as_money_loss() -> None:
    trades = [
        {
            "timestamp": "2026-08-05T14:00:00",
            "action": "BUY_SIMULATED",
            "ticker": "AAA",
            "entry_price_usd": 100,
            "price_usd": 100,
            "quantity": 10,
            "cash_out_ils": 1000,
            "buy_value_ils": 1000,
            "cash_in_ils": 0,
            "stop_loss": 95,
        },
        {
            "timestamp": "2026-08-06T15:00:00",
            "action": "EXIT_STOP",
            "ticker": "AAA",
            "exit_price_usd": 95,
            "price_usd": 95,
            "quantity": 10,
            "cash_out_ils": 0,
            "cash_in_ils": 950,
            "sell_value_ils": 950,
            "stop_loss": 95,
        },
    ]

    full_trades = compute_full_trade_performance(trades)

    assert full_trades["closed_count"] == 1
    assert full_trades["wins"] == 0
    assert full_trades["losses"] == 1
    assert full_trades["closed"][0]["result"] == "LOSS"
    assert full_trades["closed"][0]["pnl_ils"] == -50


def test_full_trade_winrate_ignores_still_open_partial_position() -> None:
    trades = [
        {
            "timestamp": "2026-08-05T14:00:00",
            "action": "BUY_SIMULATED",
            "ticker": "AAA",
            "entry_price_usd": 100,
            "price_usd": 100,
            "quantity": 10,
            "cash_out_ils": 1000,
            "buy_value_ils": 1000,
            "cash_in_ils": 0,
            "stop_loss": 95,
        },
        {
            "timestamp": "2026-08-05T15:00:00",
            "action": "TAKE_PARTIAL_PROFIT",
            "ticker": "AAA",
            "exit_price_usd": 110,
            "price_usd": 110,
            "quantity": 5,
            "cash_out_ils": 0,
            "cash_in_ils": 550,
            "sell_value_ils": 550,
            "stop_loss": 95,
        },
    ]

    full_trades = compute_full_trade_performance(trades)

    assert full_trades["closed_count"] == 0
    assert full_trades["open_count"] == 1
    assert full_trades["wins"] == 0
    assert full_trades["losses"] == 0
    assert full_trades["total_pnl_ils"] == 0
    assert full_trades["closed_trade_realized_pnl_ils"] == 0
    assert full_trades["open_lot_partial_realized_pnl_ils"] == 50
    assert full_trades["all_lifecycle_realized_pnl_ils"] == 50


def test_full_trade_preserves_entry_strategy_fields_across_partial_exit() -> None:
    entry_decision = {
        "trade_id": "AAA-1",
        "setup_type": "Fib 61.8 Confluence Buy Zone",
        "setup_score": 0.58,
        "setup_score_bucket": "0.50-0.59",
        "market_regime": "BULL",
        "sector_regime": "STRONG",
        "net_rr_1": 1.2,
        "net_rr_2": 3.1,
        "weighted_net_rr": 1.58,
        "entry_confirmation_status": "PASSED",
    }
    trades = [
        {
            "timestamp": "2026-08-05T14:00:00",
            "action": "BUY_SIMULATED",
            "ticker": "AAA",
            "entry_price_usd": 100,
            "price_usd": 100,
            "quantity": 10,
            "cash_out_ils": 1000,
            "buy_value_ils": 1000,
            "cash_in_ils": 0,
            "stop_loss": 95,
            "trade_id": "AAA-1",
            "decision_json": entry_decision,
        },
        {
            "timestamp": "2026-08-05T15:00:00",
            "action": "TAKE_PARTIAL_PROFIT",
            "ticker": "AAA",
            "exit_price_usd": 110,
            "price_usd": 110,
            "quantity": 5,
            "cash_in_ils": 550,
            "stop_loss": 95,
            "trade_id": "AAA-1",
            "decision_json": {"mfe": 100, "mae": 20, "mfe_r": 2.0, "mae_r": 0.4},
        },
        {
            "timestamp": "2026-08-06T15:00:00",
            "action": "EXIT_STOP",
            "ticker": "AAA",
            "exit_price_usd": 100,
            "price_usd": 100,
            "quantity": 5,
            "cash_in_ils": 500,
            "stop_loss": 100,
            "trade_id": "AAA-1",
            "decision_json": {"mfe": 120, "mae": 25, "mfe_r": 2.4, "mae_r": 0.5},
        },
    ]

    closed = compute_full_trade_performance(trades)["closed"][0]

    assert closed["trade_id"] == "AAA-1"
    assert closed["setup_type"] == entry_decision["setup_type"]
    assert closed["setup_score_bucket"] == "0.50-0.59"
    assert closed["market_regime"] == "BULL"
    assert closed["mfe_r"] == 2.4
    assert closed["pnl_ils"] == 50


def test_hold_refresh_preserves_immutable_entry_decision() -> None:
    original = {
        "trade_id": "AAA-1",
        "setup_type": "Breakout + Retest",
        "entry_timestamp": "2026-08-05T14:00:00",
        "mfe": 40,
        "warnings": ["entry warning"],
    }
    latest = {
        "timestamp": "2026-08-06T14:00:00",
        "final_action": "HOLD",
        "setup_type": "VWAP Reclaim",
        "price": 105,
        "mfe": 65,
        "warnings": ["latest warning"],
    }

    merged = merge_position_decision_json(original, latest)

    assert merged["trade_id"] == "AAA-1"
    assert merged["setup_type"] == "Breakout + Retest"
    assert merged["entry_timestamp"] == "2026-08-05T14:00:00"
    assert merged["mfe"] == 65
    assert merged["latest_position_observation"]["final_action"] == "HOLD"
    assert merged["warnings"] == ["entry warning", "latest warning"]


def test_compact_dashboard_payload_trims_heavy_collections_and_keeps_totals() -> None:
    dashboard = {
        "status": "ok",
        "latest_run": {"summary_text": "x" * 30_000},
        "latest_setups": [{"ticker": f"A{index}"} for index in range(25)],
        "latest_decisions": [{"ticker": "heavy"}],
        "recent_trades": [{"ticker": f"T{index}"} for index in range(18)],
        "closed_trades": [{"ticker": f"C{index}"} for index in range(7)],
        "recent_runs": [{"run": index} for index in range(20)],
        "equity_curve": [{"run": index} for index in range(500)],
        "full_trade_performance": {"closed": [1, 2, 3]},
        "decision_diagnostics": {
            "watch_ready_count": 6,
            "drilldowns": {
                "WATCH_READY": [{"ticker": f"W{index}"} for index in range(6)],
                "RR_BLOCKED": [{"ticker": "HEAVY"}],
            },
        },
        "daily_summary": {
            "BUY_SIMULATED_count": 1,
            "WATCH_READY_count": 6,
            "heavy_records": list(range(1_000)),
        },
    }

    compact = compact_agent_dashboard_payload(dashboard, action_limit=10, trade_limit=5)

    assert compact["payload"]["mode"] == "compact"
    assert len(compact["latest_setups"]) == 10
    assert compact["latest_decisions"] == []
    assert len(compact["recent_trades"]) == 5
    assert compact["recent_trades"][0]["ticker"] == "T17"
    assert compact["closed_trades"] == []
    assert compact["recent_runs"] == []
    assert compact["full_trade_performance"] == {}
    assert len(compact["equity_curve"]) == 240
    assert compact["equity_curve"][0] == {"run": 0}
    assert compact["equity_curve"][-1] == {"run": 499}
    assert len(compact["decision_diagnostics"]["drilldowns"]["WATCH_READY"]) == 4
    assert "RR_BLOCKED" not in compact["decision_diagnostics"]["drilldowns"]
    assert compact["daily_summary"] == {"BUY_SIMULATED_count": 1, "WATCH_READY_count": 6}
    assert compact["pagination"]["actions"]["total"] == 25
    assert compact["pagination"]["actions"]["has_more"] is True
    assert compact["pagination"]["trades"]["closed_total"] == 7
    assert "trimmed" in compact["latest_run"]["summary_text"].lower()
    assert len(dashboard["latest_run"]["summary_text"]) == 30_000


def test_historical_tracker_copy_removes_watchlist_rows_and_keeps_other_sheets(tmp_path) -> None:
    from openpyxl import Workbook, load_workbook

    tracker = tmp_path / "tracker.xlsx"
    workbook = Workbook()
    workbook.active.title = "Dashboard"
    workbook.create_sheet("Setup Watchlist").append(["large", "row"])
    workbook.create_sheet("Trade Log").append(["trade"])
    workbook.create_sheet("Open Positions")
    workbook.create_sheet("Update Log").append(["update"])
    workbook.create_sheet("Settings")
    workbook.create_sheet("Sources")
    workbook.create_sheet("Agent Control")
    workbook.create_sheet("Position Events")
    workbook.save(tracker)

    compact_tracker = historical_tracker_copy(tracker)
    loaded = load_workbook(compact_tracker, data_only=True, read_only=True)

    assert compact_tracker != tracker
    assert loaded["Setup Watchlist"]["A1"].value is None
    assert loaded["Update Log"]["A1"].value == "update"


def test_read_decision_setup_rows_recovers_historical_scan(tmp_path) -> None:
    path = tmp_path / "decisions.jsonl"
    path.write_text(
        "\n".join(
            [
                "not-json",
                '{"timestamp":"2026-08-21T15:00:00","ticker":"MSFT","setup_type":"Breakout + Retest",'
                '"setup_score":0.58,"price":421.5,"buy_zone_low":418,"buy_zone_high":422,'
                '"stop_loss":412,"target_1":435,"target_2":448,"net_rr":2.3,'
                '"final_action":"WATCH_READY","reason":"Waiting for confirmation"}',
            ]
        ),
        encoding="utf-8",
    )

    rows = read_decision_setup_rows(path)

    assert len(rows) == 1
    assert rows[0]["ticker"] == "MSFT"
    assert rows[0]["action"] == "WATCH_READY"
    assert rows[0]["decision_json"]["net_rr"] == 2.3


def test_dashboard_section_payload_paginates_actions_and_trades() -> None:
    dashboard = {
        "status": "ok",
        "latest_setups": [{"ticker": f"A{index}"} for index in range(15)],
        "recent_trades": [{"ticker": f"T{index}"} for index in range(12)],
    }

    actions = dashboard_section_payload(dashboard, section="actions", offset=10, limit=10)
    trades = dashboard_section_payload(dashboard, section="trades", offset=0, limit=3)

    assert [item["ticker"] for item in actions["items"]] == ["A10", "A11", "A12", "A13", "A14"]
    assert actions["has_more"] is False
    assert [item["ticker"] for item in trades["items"]] == ["T11", "T10", "T9"]
    assert trades["has_more"] is True


def test_decision_diagnostics_includes_drilldown_items_with_charts() -> None:
    diagnostics = build_decision_diagnostics(
        [
            {
                "ticker": "AAA",
                "company_name": "Alpha Apps",
                "sector": "Technology",
                "action": "WATCH_READY",
                "setup_type": "VWAP Reclaim",
                "score": 0.61,
                "current_price_usd": 101,
                "buy_zone_low": 100,
                "buy_zone_high": 102,
                "stop_loss": 96,
                "target_1": 108,
                "target_2": 115,
                "chart_url": "/agent-results/charts/aaa.png",
                "reason": "WATCH_READY: entry confirmation missing; waiting for regular-session confirmation",
                "decision_json": {
                    "market_regime": "NEUTRAL",
                    "sector_regime": "STRONG",
                    "setup_score": 0.61,
                    "minimum_net_rr_required": 2.0,
                    "weighted_net_rr": 2.22,
                    "net_rr_1": 1.1,
                    "net_rr_2": 3.0,
                    "entry_confirmation_passed": False,
                    "active_setup_selection_policy": "FIRST_MATCH_LEGACY",
                    "setup_candidates": [
                        {
                            "setup_type": "VWAP Reclaim",
                            "legacy_score": 0.61,
                            "shadow_setup_normalized_score": 0.72,
                            "professional_adjusted_score": 0.64,
                            "weighted_net_rr": 2.22,
                            "entry_confirmation_status": "FAILED",
                            "target_feasibility_status": "OK",
                        },
                        {
                            "setup_type": "Liquidity Trap",
                            "legacy_score": 0.58,
                            "shadow_setup_normalized_score": 0.79,
                        },
                    ],
                    "warnings": ["WATCH_READY: staged for confirmation"],
                },
            }
        ]
    )

    watch_ready = diagnostics["drilldowns"]["WATCH_READY"][0]
    assert diagnostics["watch_ready_count"] == 1
    assert watch_ready["ticker"] == "AAA"
    assert watch_ready["company_name"] == "Alpha Apps"
    assert watch_ready["chart_url"] == "/agent-results/charts/aaa.png"
    assert watch_ready["weighted_net_rr"] == 2.22
    assert watch_ready["entry_confirmation_passed"] is False
    assert watch_ready["active_setup_selection_policy"] == "FIRST_MATCH_LEGACY"
    assert watch_ready["setup_candidate_count"] == 2
    assert watch_ready["setup_candidates"][0]["is_active"] is True
    assert watch_ready["setup_candidates"][0]["professional_adjusted_score"] == 0.64
    assert watch_ready["setup_candidates"][0]["weighted_net_rr"] == 2.22
    assert watch_ready["setup_candidates"][0]["entry_confirmation_status"] == "FAILED"
    assert watch_ready["setup_candidates"][0]["target_feasibility_status"] == "OK"
    assert watch_ready["setup_candidates"][1]["is_active"] is False
    assert diagnostics["why_no_buys"][0]["label"] == "Entry confirmation missing"
    assert diagnostics["watch_ready_funnel"]["unique_detected"] == 1
    assert diagnostics["watch_ready_funnel"]["confirmation_passed_unique"] == 0
    assert diagnostics["watch_ready_funnel"]["rr_passed_unique"] == 1
    assert diagnostics["entry_blockers_summary"][0]["label"] == "Entry confirmation missing"
    assert diagnostics["closest_to_entry"][0]["ticker"] == "AAA"
    assert diagnostics["closest_to_entry"][0]["entry_readiness_score"] > 50
    assert diagnostics["closest_to_entry"][0]["missing_conditions"][0]["key"] == "entry_confirmation"


def test_decision_diagnostics_ranks_closest_to_entry_above_weak_candidates() -> None:
    diagnostics = build_decision_diagnostics(
        [
            {
                "ticker": "CLOSE",
                "action": "WATCH_READY",
                "setup_type": "Breakout + Retest",
                "score": 0.62,
                "reason": "WATCH_READY: needs completed entry confirmation",
                "decision_json": {
                    "market_regime": "BULL",
                    "sector_regime": "STRONG",
                    "setup_score": 0.62,
                    "minimum_setup_score_required": 0.45,
                    "minimum_net_rr_required": 2.0,
                    "weighted_net_rr": 1.92,
                    "net_rr_1": 1.05,
                    "net_rr_2": 3.2,
                    "entry_confirmation_passed": False,
                },
            },
            {
                "ticker": "WEAK",
                "action": "SKIP",
                "setup_type": "Fib 61.8",
                "score": 0.38,
                "reason": "SKIP: sector regime is weak and weighted risk/reward is below minimum",
                "decision_json": {
                    "market_regime": "BULL",
                    "sector_regime": "WEAK",
                    "setup_score": 0.38,
                    "minimum_setup_score_required": 0.45,
                    "minimum_net_rr_required": 2.0,
                    "weighted_net_rr": 0.8,
                    "entry_confirmation_passed": False,
                },
            },
        ]
    )

    assert diagnostics["closest_to_entry"][0]["ticker"] == "CLOSE"
    assert diagnostics["closest_to_entry"][0]["entry_readiness_score"] > diagnostics["closest_to_entry"][1]["entry_readiness_score"]
    blocker_labels = [item["label"] for item in diagnostics["entry_blockers_summary"]]
    assert "Weak sector" in blocker_labels
    assert "Weighted/net R/R below gate" in blocker_labels


def test_risk_dashboard_groups_sector_factor_and_capacity() -> None:
    positions = [
        {
            "ticker": "NVDA",
            "sector": "Semiconductors",
            "exposure_ils": 6_000,
            "decision_json": {"factor_tags": ["AI / Semiconductors", "Mega Cap Tech"]},
        },
        {
            "ticker": "MSFT",
            "sector": "Technology",
            "exposure_ils": 4_000,
            "decision_json": {"factor_tags": ["Mega Cap Tech"]},
        },
    ]
    summary = {
        "starting_capital_ils": 100_000,
        "cash_ils": 90_000,
        "exposure_ils": 10_000,
        "open_risk_ils": 800,
    }

    dashboard = build_risk_dashboard(positions, summary, [{"market_regime": "NEUTRAL"}])

    assert dashboard["max_total_exposure"] == 20_000
    assert dashboard["remaining_new_trade_budget"] == 10_000
    assert dashboard["open_risk_pct"] == 0.8
    assert dashboard["sector_exposure"][0]["name"] == "Semiconductors"
    assert dashboard["sector_exposure"][0]["pct_of_exposure"] == 60
    assert dashboard["factor_exposure"][0]["name"] == "Mega Cap Tech"
    assert dashboard["factor_exposure"][0]["count"] == 2


def test_position_timeline_marks_tp1_and_breakeven_stop() -> None:
    positions = [
        with_position_calculations(
            {
                "ticker": "BA",
                "company_name": "Boeing",
                "sector": "Industrials",
                "entry_date": "2026-08-10T14:00:00",
                "entry_price_usd": 200,
                "current_price_usd": 214,
                "quantity": 5,
                "stop_loss": 200,
                "target_1": 212,
                "target_2": 230,
                "notes": "Partial profit taken; stop moved to breakeven.",
            }
        )
    ]

    timeline = build_position_timeline(positions)

    assert timeline[0]["partial_taken"] is True
    assert timeline[0]["breakeven_stop"] is True
    statuses = {step["label"]: step["status"] for step in timeline[0]["steps"]}
    assert statuses["Entry"] == "complete"
    assert statuses["TP1 partial"] == "complete"
    assert statuses["Stop to entry"] == "complete"
    assert statuses["Current"] == "active"


def test_dashboard_section_payload_filters_and_sorts_diagnostics() -> None:
    dashboard = {
        "status": "ok",
        "decision_diagnostics": {
            "drilldowns": {
                "WATCH_READY": [
                    {
                        "ticker": "FAR",
                        "sector": "Technology",
                        "setup_type": "VWAP Reclaim",
                        "setup_score": 0.80,
                        "weighted_net_rr": 2.5,
                        "entry_confirmation_passed": False,
                        "current_price_usd": 120,
                        "buy_zone_low": 100,
                        "buy_zone_high": 104,
                        "chart_url": "",
                    },
                    {
                        "ticker": "NEAR",
                        "sector": "Technology",
                        "setup_type": "Breakout",
                        "setup_score": 0.55,
                        "weighted_net_rr": 2.0,
                        "entry_confirmation_passed": True,
                        "current_price_usd": 101,
                        "buy_zone_low": 100,
                        "buy_zone_high": 104,
                        "chart_url": "/agent-results/charts/near.png",
                    },
                    {
                        "ticker": "HLTH",
                        "sector": "Healthcare",
                        "setup_type": "Breakout",
                        "setup_score": 0.90,
                        "weighted_net_rr": 3.0,
                        "entry_confirmation_passed": True,
                        "current_price_usd": 90,
                        "buy_zone_low": 88,
                        "buy_zone_high": 92,
                        "chart_url": "/agent-results/charts/hlth.png",
                    },
                ]
            }
        },
    }

    payload = dashboard_section_payload(
        dashboard,
        section="diagnostics",
        diagnostic_key="WATCH_READY",
        sector="Technology",
        chart_filter="all",
        confirmation="all",
        sort="closest",
        limit=10,
    )

    assert payload["status"] == "ok"
    assert payload["total"] == 2
    assert [item["ticker"] for item in payload["items"]] == ["NEAR", "FAR"]
    assert payload["facets"]["sectors"][0] == {"value": "Technology", "count": 2}


def test_write_diagnostic_snapshot_creates_run_file(tmp_path) -> None:
    dashboard = {
        "status": "ok",
        "snapshot": {"selected_date": ""},
        "latest_run": {
            "run_id": "run:123",
            "timestamp": "2026-08-09T12:00:00",
            "tickers": ["AAA"],
            "valid_setups": 1,
            "trade_ready_setups": 1,
            "action_counts": {"WATCH_READY": 1},
            "market_regime": "BULL",
            "ticker_recovery": {
                "recovered_tickers": ["ARM"],
                "unavailable_tickers": ["MMC"],
            },
        },
        "decision_diagnostics": {"watch_ready_count": 1},
    }

    path = write_diagnostic_snapshot(tmp_path, dashboard)

    assert path is not None
    assert path.name == "diagnostics_run_123.json"
    assert path.exists()
    assert '"watch_ready_count":1' in path.read_text(encoding="utf-8")
    assert '"recovered_tickers":["ARM"]' in path.read_text(encoding="utf-8")


def test_position_attention_flags_near_target_one_before_partial_profit() -> None:
    position = with_position_calculations(
        {
            "ticker": "LLY",
            "company_name": "Eli Lilly and Company",
            "sector": "Healthcare",
            "quantity": 4,
            "entry_price_usd": 1180.0,
            "current_price_usd": 1231.94,
            "stop_loss": 1160.0,
            "target_1": 1233.41,
            "target_2": 1290.0,
            "notes": "",
        }
    )

    attention = position["position_attention"]

    assert attention["level"] == "high"
    assert attention["event"] == "TAKE_PARTIAL_PROFIT"
    assert attention["label"] == "Target 1"
    assert attention["distance_pct"] < 0.2


def test_position_attention_uses_target_two_after_partial_profit() -> None:
    position = with_position_calculations(
        {
            "ticker": "ADBE",
            "company_name": "Adobe Inc.",
            "sector": "Technology",
            "quantity": 5,
            "entry_price_usd": 350.0,
            "current_price_usd": 379.5,
            "stop_loss": 350.0,
            "target_1": 360.0,
            "target_2": 382.0,
            "notes": "Partial profit taken; stop moved to breakeven.",
        }
    )

    attention = position["position_attention"]

    assert position["partial_taken"] is True
    assert attention["level"] == "medium"
    assert attention["event"] == "TAKE_PROFIT"
    assert attention["label"] == "Target 2"


def test_build_position_attention_filters_low_priority_and_sorts() -> None:
    positions = [
        with_position_calculations(
            {
                "ticker": "FAR",
                "quantity": 1,
                "entry_price_usd": 100.0,
                "current_price_usd": 101.0,
                "stop_loss": 90.0,
                "target_1": 120.0,
                "target_2": 130.0,
                "notes": "",
            }
        ),
        with_position_calculations(
            {
                "ticker": "HIGH",
                "quantity": 1,
                "entry_price_usd": 100.0,
                "current_price_usd": 104.8,
                "stop_loss": 95.0,
                "target_1": 105.0,
                "target_2": 115.0,
                "notes": "",
            }
        ),
        with_position_calculations(
            {
                "ticker": "MED",
                "quantity": 1,
                "entry_price_usd": 100.0,
                "current_price_usd": 103.0,
                "stop_loss": 95.0,
                "target_1": 104.5,
                "target_2": 115.0,
                "notes": "",
            }
        ),
    ]

    attention = build_position_attention(positions)

    assert [item["ticker"] for item in attention] == ["HIGH", "MED"]
    assert attention[0]["attention"]["level"] == "high"
    assert attention[1]["attention"]["level"] == "medium"


def test_scan_evidence_keeps_zero_short_and_legacy_distinct():
    from copy import deepcopy
    base = {"run_status": "COMPLETE", "scan_complete": True, "tickers": ["A", "B", "C"]}
    for fields, received, status, missing, estimated in [
        ({"scan_coverage": {"requested": 3, "received": 0}}, 0, "FAILED", 3, False),
        ({"summary_text": "Scan status: completed: 0 results; 3 unavailable"}, 0, "FAILED", 3, False),
        ({"scan_coverage": {"requested": 3, "received": 2}}, 2, "PARTIAL_OK", 1, False),
        ({}, 3, "COMPLETE", 0, True),
    ]:
        source = {**base, **fields}
        original = deepcopy(source)
        run = enrich_latest_run_status(source)
        assert source == original
        assert run["run_status"] == status
        assert run["scan_complete"] is (status == "COMPLETE")
        assert run["scan_coverage"]["received"] == received
        assert run["scan_coverage"]["missing"] == missing
        assert run["scan_coverage"]["estimated"] is estimated
        assert run["missing_tickers"] == []
        assert enrich_latest_run_status(run)["scan_coverage"] == run["scan_coverage"]

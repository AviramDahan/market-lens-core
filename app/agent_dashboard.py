from __future__ import annotations

from app.execution import sell_fill
from app.decision_history import open_decision, resolve_decision

import json
import os
import re
from collections import defaultdict, deque
from contextlib import closing
from datetime import datetime, time, timezone
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from app.run_status import build_scan_coverage, normalize_run_status
from app.risk_evidence import correlation_passed
from app.smart_universe import base_universe, company_name_for


TRACKER_NAME = "market_lens_agent_portfolio_budget_100k.xlsx"
SCANNER_HEALTH_STALE_MINUTES = 36 * 60
SCANNER_HEALTH_STALE_NOTE = "Latest scanner update is older than 36 hours."
_SECTOR_MAP: dict[str, str] | None = None


def build_agent_dashboard(project_root: Path, selected_date: str | None = None) -> dict[str, Any]:
    if selected_date is not None and parse_selected_date_end(selected_date) is None:
        return {"status": "invalid_date", "error": "Expected a valid date in YYYY-MM-DD format."}

    tracker_path = project_root / "agent_tracker" / TRACKER_NAME
    results_dir = project_root / "agent_results"
    screenshot_dir = results_dir / "screenshots"
    summary_dir = results_dir / "summaries"
    position_monitor_dir = results_dir / "position_monitor"
    decision_dir = results_dir / "decisions"
    runtime_dir = results_dir / "runtime"

    if not tracker_path.exists():
        return {
            "status": "missing_tracker",
            "error": "Agent tracker is unavailable.",
            "tracker_url": "" if selected_date else "/agent/tracker",
        }

    # Read-only sheets are lazy. History needs the recorded decisions, never
    # the current watchlist or a rewritten copy of a particular sheet number.
    with closing(load_workbook(tracker_path, data_only=True, read_only=True)) as wb:
        updates = read_updates(wb)
        latest_update = select_update(updates, selected_date)
        latest_run_timestamp = latest_update.get("timestamp")
        snapshot = {
            "selected_date": selected_date or "",
            "resolved_timestamp": latest_run_timestamp,
            "is_historical": bool(selected_date),
            "available_dates": available_dates(updates),
        }
        if selected_date and not latest_update:
            return {
                "status": "history_unavailable",
                "error": "No retained update on or before this date.",
                "snapshot": snapshot,
            }

        settings = read_settings(wb)
        if selected_date:
            scoped_updates = historical_rows(updates, latest_run_timestamp)
            scoped_trades = historical_trades(read_trades(wb), latest_run_timestamp)
            latest_scan_update = select_latest_scan_update(scoped_updates, latest_update)
            latest_monitor_update = select_latest_monitor_update(scoped_updates, latest_update)
            decision_file, setup_rows = historical_decisions(decision_dir, latest_scan_update)
            open_positions = reconstruct_open_positions(scoped_trades, setup_rows, latest_run_timestamp)
        else:
            scoped_updates = filter_records_until(updates, latest_run_timestamp)
            scoped_trades = filter_records_until(read_trades(wb), latest_run_timestamp)
            latest_scan_update = select_latest_scan_update(updates, latest_update)
            latest_monitor_update = select_latest_monitor_update(updates, latest_update)
            decision_file = latest_scan_update.get("decision_jsonl")
            scan_stamp = latest_scan_update.get("timestamp")
            setup_rows = read_setup_rows(wb, run_date=scan_stamp) if scan_stamp else []
            open_positions = read_open_positions(wb)

    latest_scan_timestamp = latest_scan_update.get("timestamp")
    currency = str(settings.get("budget_currency") or "USD").upper()
    starting_capital = to_float(
        settings.get("starting_capital_usd") or settings.get("starting_capital_ils"),
        100_000.0,
    )

    realized = compute_realized_pnl(scoped_trades)
    full_trade_performance = compute_full_trade_performance(scoped_trades)
    annotated_trades = realized.get("trades", scoped_trades)
    execution_review = annotate_historical_execution_review(annotated_trades, full_trade_performance, results_dir)
    latest_monitor_status = load_monitor_status(position_monitor_dir) if not selected_date else {}
    if parse_timestamp(latest_monitor_status.get("timestamp")) > parse_timestamp(latest_monitor_update.get("timestamp")):
        latest_monitor_update = latest_monitor_status

    cash = to_float(latest_update.get("cash_ils"), compute_cash(scoped_trades, starting_capital))
    exposure = to_float(
        latest_update.get("exposure_ils"),
        sum(to_float(position.get("exposure_ils")) for position in open_positions),
    )
    open_risk = to_float(
        latest_update.get("open_risk_ils"),
        sum(to_float(position.get("open_risk_ils")) for position in open_positions),
    )
    equity = round(cash + exposure, 2)
    total_pnl = round(equity - starting_capital, 2)
    total_pnl_pct = round(total_pnl / starting_capital * 100, 2) if starting_capital else 0

    latest_summary_path = resolve_record_file(latest_update.get("summary"), summary_dir, ".md")
    if not latest_summary_path:
        latest_summary_path = resolve_record_file(latest_update.get("summary"), position_monitor_dir, ".md")
    latest_summary = latest_summary_path.read_text(encoding="utf-8") if latest_summary_path else ""
    latest_scan_summary_path = resolve_record_file(latest_scan_update.get("summary"), summary_dir, ".md")
    latest_scan_summary = (
        latest_scan_summary_path.read_text(encoding="utf-8")
        if latest_scan_summary_path
        else ""
    )
    scan_run_id = str(latest_scan_update.get("run_id") or "").strip()
    latest_runtime = load_run_runtime_metrics(runtime_dir, scan_run_id) if scan_run_id else {}
    if latest_runtime.get("run_id", scan_run_id) != scan_run_id:
        latest_runtime = {}
    scan_status = str(latest_runtime.get("scan_status") or summary_value(latest_scan_summary, "Scan status"))
    raw_run_status = str(latest_runtime.get("run_status") or summary_value(latest_scan_summary, "Run status"))
    scan_metadata_source = "runtime" if latest_runtime else ("summary" if scan_status or raw_run_status else "update_log_fallback")
    update_tickers = latest_scan_update.get("tickers") if isinstance(latest_scan_update.get("tickers"), list) else []
    missing_tickers = [
        str(ticker).strip().upper()
        for ticker in latest_runtime.get("missing_tickers", [])
        if str(ticker).strip()
    ] if isinstance(latest_runtime.get("missing_tickers"), list) else []
    ticker_recovery = (
        latest_runtime.get("ticker_recovery")
        if isinstance(latest_runtime.get("ticker_recovery"), dict)
        else {}
    )
    received_count, requested_count, unavailable_count, estimated = _scan_counts(
        latest_runtime, scan_status, update_tickers, missing_tickers,
    )
    if estimated and received_count:
        scan_status = f"completed: {received_count} results"
        raw_run_status = raw_run_status or "OK"
    scan_complete = (received_count > 0 and received_count >= requested_count and unavailable_count == 0
                     and latest_runtime.get("scan_complete") is not False)
    scan_coverage = build_scan_coverage(
        requested=requested_count,
        received=received_count,
        missing_tickers=missing_tickers,
    )
    if unavailable_count > scan_coverage["missing"]:
        scan_coverage["missing"] = unavailable_count
    scan_coverage["source"] = scan_metadata_source
    scan_coverage["estimated"] = estimated
    canonical_run_status = normalize_run_status(
        raw_run_status,
        scan_complete=scan_complete,
        scan_status=scan_status,
        received=received_count,
        requested=requested_count,
        missing_tickers=missing_tickers,
    )
    if selected_date and not latest_scan_update:
        # A retained monitor update proves portfolio state, not a failed scan
        # or complete coverage of an empty universe.
        canonical_run_status = "UNAVAILABLE"
        scan_coverage.update(source="unavailable", coverage_pct=None)
    screenshot_source = latest_update.get("screenshot") or latest_scan_update.get("screenshot")
    if not selected_date and not screenshot_source:
        screenshot_source = resolve_latest_file(screenshot_dir, ".png")
    latest_screenshot = resolve_asset_url(screenshot_source)

    valid_setups = latest_scan_update.get("valid_setups", 0) if received_count else 0
    latest_setups = setup_rows if selected_date else _current_scan_setups(
        setup_rows, latest_scan_timestamp, latest_runtime, scan_status, scan_coverage,
    )

    action_counts: dict[str, int] = defaultdict(int)
    for setup in latest_setups:
        action_counts[str(setup.get("action") or "UNKNOWN")] += 1
    latest_decisions = [setup["decision_json"] for setup in latest_setups if setup.get("decision_json")]
    latest_dt = parse_timestamp(latest_update.get("timestamp"))
    summary_run_id = scan_run_id if selected_date else None
    daily_summary = load_period_summary(summary_dir, "daily", latest_dt, run_id=summary_run_id)
    weekly_summary = load_period_summary(summary_dir, "weekly", latest_dt, run_id=summary_run_id)
    summary = {
        "starting_capital_ils": starting_capital,
        "currency": currency,
        "cash_ils": cash,
        "exposure_ils": exposure,
        "equity_ils": equity,
        "total_pnl_ils": total_pnl,
        "total_pnl_pct": total_pnl_pct,
        "realized_pnl_ils": round(realized["total"], 2),
        "unrealized_pnl_ils": round(
            sum(to_float(position.get("unrealized_pnl_ils")) for position in open_positions),
            2,
        ),
        "open_risk_ils": round(open_risk, 2),
        "open_positions": len(open_positions),
        "closed_trades": len(realized["closed"]),
        "wins": realized["wins"],
        "losses": realized["losses"],
        "win_rate": round(realized["wins"] / len(realized["closed"]) * 100, 2)
        if realized["closed"]
        else 0,
        "exit_event_wins": realized["wins"],
        "exit_event_losses": realized["losses"],
        "exit_event_breakeven": realized.get("breakeven", 0),
        "exit_event_win_rate": round(realized["wins"] / len(realized["closed"]) * 100, 2)
        if realized["closed"]
        else 0,
        "full_trades": full_trade_performance["closed_count"],
        "full_trade_wins": full_trade_performance["wins"],
        "full_trade_losses": full_trade_performance["losses"],
        "full_trade_breakeven": full_trade_performance["breakeven"],
        "full_trade_win_rate": full_trade_performance["win_rate"],
        "full_trade_realized_pnl_ils": full_trade_performance["total_pnl_ils"],
        "closed_trade_realized_pnl_ils": full_trade_performance["closed_trade_realized_pnl_ils"],
        "open_lot_partial_realized_pnl_ils": full_trade_performance["open_lot_partial_realized_pnl_ils"],
        "all_lifecycle_realized_pnl_ils": full_trade_performance["all_lifecycle_realized_pnl_ils"],
        "realized_pnl_reconciliation_delta_ils": round(
            realized["total"] - full_trade_performance["all_lifecycle_realized_pnl_ils"],
            2,
        ),
        "open_full_trades": full_trade_performance["open_count"],
        "strategy_cohorts": full_trade_performance["strategy_cohorts"],
        "historical_execution_review": execution_review,
    }

    dashboard = {
        "status": "ok",
        "tracker_url": "" if selected_date else "/agent/tracker",
        "github_actions_url": "https://github.com/AviramDahan/market-lens-scanner/actions/workflows/market-lens-agent.yml",
        "snapshot": snapshot,
        "summary": summary,
        "latest_run": {
            "timestamp": latest_update.get("timestamp"),
            "run_id": latest_update.get("run_id"),
            "tickers": latest_update.get("tickers", []),
            "valid_setups": latest_update.get("valid_setups", 0) if selected_date else valid_setups,
            "trade_ready_setups": count_trade_ready(latest_setups),
            "actions_summary": latest_update.get("actions_summary", ""),
            "screenshot_url": latest_screenshot,
            "summary_url": resolve_asset_url(latest_summary_path),
            "decision_jsonl_url": resolve_asset_url(decision_file),
            "summary_text": latest_summary,
            "action_counts": dict(sorted(action_counts.items())),
            "market_regime": latest_decisions[0].get("market_regime", "") if latest_decisions else "",
            "latest_scan_run_id": latest_scan_update.get("run_id"),
            "latest_scan_timestamp": latest_scan_update.get("timestamp"),
            "run_status": canonical_run_status,
            "scan_status": scan_status,
            "scan_complete": scan_complete,
            "scan_coverage": scan_coverage,
            "missing_tickers": missing_tickers,
            "ticker_recovery": ticker_recovery,
        },
        # Keep current-run assets early in the snapshot. The deployed app syncs
        # referenced files lazily, so latest charts should be discovered before
        # older historical trade media.
        "latest_setups": latest_setups,
        "latest_decisions": latest_decisions,
        "decision_diagnostics": build_decision_diagnostics(latest_setups),
        "daily_summary": daily_summary,
        "weekly_summary": weekly_summary,
        "system_health": build_system_health(
            tracker_path=tracker_path,
            updates=scoped_updates,
            latest_update=latest_update,
            latest_scan_update=latest_scan_update,
            latest_monitor_update=latest_monitor_update,
        ),
        "open_positions": open_positions,
        "position_attention": build_position_attention(open_positions),
        "risk_dashboard": build_risk_dashboard(open_positions, summary, latest_decisions),
        "position_timeline": build_position_timeline(open_positions),
        "equity_curve": build_equity_curve(scoped_updates, starting_capital),
        "recent_trades": annotated_trades,
        "closed_trades": realized["closed"],
        "full_trade_performance": full_trade_performance,
        "score_calibration": build_score_calibration(realized["closed"]),
        "recent_runs": scoped_updates[-20:],
        "pagination": {
            "actions": {"total": len(latest_setups), "returned": len(latest_setups), "offset": 0},
            "trades": {
                "total": len(annotated_trades),
                "closed_total": len(realized["closed"]),
                "returned": len(annotated_trades),
                "offset": 0,
            },
        },
    }
    return sanitize_dashboard_media_urls(dashboard, project_root)


def compact_agent_dashboard_payload(
    dashboard: dict[str, Any],
    *,
    action_limit: int = 10,
    trade_limit: int = 10,
) -> dict[str, Any]:
    """Return the same dashboard shape with heavy expandable collections trimmed."""
    if dashboard.get("status") != "ok":
        return dashboard

    actions = dashboard.get("latest_setups") if isinstance(dashboard.get("latest_setups"), list) else []
    trades = dashboard.get("recent_trades") if isinstance(dashboard.get("recent_trades"), list) else []
    closed = dashboard.get("closed_trades") if isinstance(dashboard.get("closed_trades"), list) else []
    compact = dict(dashboard)
    compact["latest_setups"] = actions[: max(0, action_limit)]
    compact["latest_decisions"] = []
    compact["recent_trades"] = list(reversed(trades))[: max(0, trade_limit)]
    compact["closed_trades"] = []
    compact["recent_runs"] = []
    compact["full_trade_performance"] = {}
    compact["equity_curve"] = downsample_dashboard_series(dashboard.get("equity_curve"), max_points=240)
    compact["decision_diagnostics"] = compact_decision_diagnostics(dashboard.get("decision_diagnostics"))
    compact["daily_summary"] = compact_performance_summary(dashboard.get("daily_summary"))
    compact["weekly_summary"] = compact_performance_summary(dashboard.get("weekly_summary"))
    compact["payload"] = {
        "mode": "compact",
        "generated_at": datetime.utcnow().replace(microsecond=0).isoformat() + "Z",
    }
    compact["pagination"] = {
        **(dashboard.get("pagination") if isinstance(dashboard.get("pagination"), dict) else {}),
        "actions": {
            "total": len(actions),
            "returned": len(compact["latest_setups"]),
            "offset": 0,
            "has_more": len(actions) > len(compact["latest_setups"]),
        },
        "trades": {
            "total": len(trades),
            "closed_total": len(closed),
            "returned": len(compact["recent_trades"]),
            "offset": 0,
            "has_more": len(trades) > len(compact["recent_trades"]),
        },
    }
    latest_run = dict(compact.get("latest_run")) if isinstance(compact.get("latest_run"), dict) else None
    if isinstance(latest_run, dict):
        latest_run["summary_text"] = trim_text(str(latest_run.get("summary_text") or ""), 24_000)
        compact["latest_run"] = latest_run
    return compact


def downsample_dashboard_series(value: Any, *, max_points: int) -> list[Any]:
    rows = list(value) if isinstance(value, list) else []
    if max_points <= 0:
        return []
    if len(rows) <= max_points:
        return rows
    if max_points == 1:
        return [rows[-1]]
    last_index = len(rows) - 1
    indexes = {round(index * last_index / (max_points - 1)) for index in range(max_points)}
    return [rows[index] for index in sorted(indexes)]


def compact_decision_diagnostics(value: Any) -> dict[str, Any]:
    diagnostics = dict(value) if isinstance(value, dict) else {}
    drilldowns = diagnostics.get("drilldowns") if isinstance(diagnostics.get("drilldowns"), dict) else {}
    watch_ready = drilldowns.get("WATCH_READY") if isinstance(drilldowns.get("WATCH_READY"), list) else []
    diagnostics["drilldowns"] = {"WATCH_READY": watch_ready[:4]}
    return diagnostics


def compact_performance_summary(value: Any) -> dict[str, Any]:
    summary = value if isinstance(value, dict) else {}
    keys = {
        "BUY_SIMULATED_count",
        "WATCH_READY_count",
        "WATCH_READY_unique_count",
        "WATCH_READY_conversion",
        "WATCH_READY_session_breakdown",
        "recommendations_for_next_week",
    }
    return {key: summary[key] for key in keys if key in summary}


def write_diagnostic_snapshot(project_root: Path, dashboard: dict[str, Any]) -> Path | None:
    if dashboard.get("status") != "ok":
        return None
    latest_run = dashboard.get("latest_run") if isinstance(dashboard.get("latest_run"), dict) else {}
    run_id = sanitize_snapshot_id(str(latest_run.get("run_id") or latest_run.get("timestamp") or "latest"))
    payload = {
        "status": "ok",
        "generated_at": datetime.utcnow().replace(microsecond=0).isoformat() + "Z",
        "run_id": latest_run.get("run_id", ""),
        "run_timestamp": latest_run.get("timestamp", ""),
        "snapshot": dashboard.get("snapshot", {}),
        "latest_run": {
            "timestamp": latest_run.get("timestamp", ""),
            "run_id": latest_run.get("run_id", ""),
            "tickers": latest_run.get("tickers", []),
            "valid_setups": latest_run.get("valid_setups", 0),
            "trade_ready_setups": latest_run.get("trade_ready_setups", 0),
            "action_counts": latest_run.get("action_counts", {}),
            "market_regime": latest_run.get("market_regime", ""),
            "run_status": latest_run.get("run_status", ""),
            "scan_status": latest_run.get("scan_status", ""),
            "scan_complete": latest_run.get("scan_complete"),
            "scan_coverage": latest_run.get("scan_coverage", {}),
            "missing_tickers": latest_run.get("missing_tickers", []),
            "ticker_recovery": latest_run.get("ticker_recovery", {}),
        },
        "decision_diagnostics": dashboard.get("decision_diagnostics", {}),
    }
    diagnostics_dir = project_root / "agent_results" / "diagnostics"
    diagnostics_dir.mkdir(parents=True, exist_ok=True)
    path = diagnostics_dir / f"diagnostics_{run_id}.json"
    path.write_text(json.dumps(payload, default=str, separators=(",", ":")), encoding="utf-8")
    return path


def sanitize_snapshot_id(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_\-]+", "_", value).strip("_")
    return cleaned[:80] or "latest"


def load_run_runtime_metrics(runtime_dir: Path, run_id: str) -> dict[str, Any]:
    if run_id:
        candidate = runtime_dir / f"market_lens_agent_{run_id}.json"
        if candidate.exists():
            return read_json_object(candidate)
        return {}
    latest = resolve_latest_file(runtime_dir, ".json")
    return read_json_object(latest) if latest else {}


def read_json_object(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def summary_value(summary_text: str, label: str) -> str:
    prefix = f"{label}:"
    for line in str(summary_text or "").splitlines():
        if line.startswith(prefix):
            return line.split(":", 1)[1].strip()
    return ""


def scan_status_counts(scan_status: str) -> tuple[int, int]:
    match = re.search(r"completed:\s*(\d+)\s+results(?:;\s*(\d+)\s+unavailable)?", str(scan_status or ""), re.I)
    if not match:
        return 0, 0
    return int(match.group(1)), int(match.group(2) or 0)


def _scan_counts(record: dict, status: str, tickers: list, missing: list) -> tuple[int, int, int, bool]:
    coverage = record.get("scan_coverage")
    coverage = coverage if isinstance(coverage, dict) else {}
    parsed, unavailable = scan_status_counts(status)

    def count(value, default=0):
        if isinstance(value, bool):
            return default
        try:
            return max(0, to_int(value, default))
        except OverflowError:
            return default

    estimated = False
    if "result_cards_read" in record or "received" in coverage:
        received = count(record.get("result_cards_read", coverage.get("received")))
    elif status.strip():
        received = parsed
    else:
        received, estimated = len(tickers), bool(tickers)
    unavailable = max(unavailable, count(coverage.get("missing")), len(set(missing)))
    requested = count(record.get("tickers_requested", coverage.get("requested")), received + unavailable)
    return received, requested, unavailable, estimated


def _current_scan_setups(
    rows: list[dict[str, Any]], timestamp: Any, record: dict[str, Any], status: str, coverage: dict[str, Any],
) -> list[dict[str, Any]]:
    """Only the scanner can identify current candidates, never a monitor or file order."""
    if not timestamp:
        return []
    original = record.get("scan_coverage")
    original = original if isinstance(original, dict) else {}
    missing = record.get("missing_tickers") or original.get("missing_tickers") or []
    excluded = {str(t).strip().upper() for t in missing} if isinstance(missing, list) else set()
    matching = []
    for row in rows:
        if not isinstance(row, dict) or str(row.get("ticker") or "").upper() in excluded:
            continue
        decision = row.get("decision_json") or {}
        if not isinstance(decision, dict):
            continue
        stamp = row.get("run_date") or decision.get("timestamp")
        if stamp == timestamp and (not decision.get("timestamp") or decision["timestamp"] == timestamp):
            matching.append(row)

    # An estimate is not a bound. Unknown legacy counts can still have dated rows.
    recorded = "result_cards_read" in record or "received" in original or bool(status.strip())
    if recorded and not coverage.get("estimated") and len(matching) > coverage["received"]:
        # Includes explicit zero. Never guess which of conflicting rows to keep.
        return []
    return matching


def _unattributed_legacy_cards(run: dict[str, Any], rows: list[dict[str, Any]]) -> bool:
    """Older snapshots held undated cards and no scanner evidence at all."""
    evidence_keys = ("latest_scan_timestamp", "latest_scan_run_id", "result_cards_read",
                     "scan_coverage", "scan_complete", "scan_status", "run_status", "missing_tickers")
    if not rows or is_monitor_update(run) or any(key in run for key in evidence_keys):
        return False
    if any(summary_value(run.get("summary_text"), label) for label in ("Scan status", "Run status")):
        return False
    for row in rows:
        if not isinstance(row, dict) or row.get("run_date"):
            return False
        decision = row.get("decision_json") or {}
        if not isinstance(decision, dict) or decision.get("timestamp"):
            return False
    return True


def scope_snapshot_candidates(dashboard: dict[str, Any]) -> None:
    """Repair the response copy of snapshots written with the old last-25 fallback."""
    raw = dashboard.get("latest_run") if isinstance(dashboard.get("latest_run"), dict) else {}
    run = dashboard["latest_run"] = enrich_latest_run_status(raw)
    stamp = raw.get("latest_scan_timestamp")
    if "latest_scan_timestamp" not in raw and not is_monitor_update(raw):
        stamp = raw.get("timestamp")
    rows = dashboard.get("latest_setups") if isinstance(dashboard.get("latest_setups"), list) else []
    if _unattributed_legacy_cards(raw, rows):
        return

    matching = _current_scan_setups(rows, stamp, raw, run["scan_status"], run["scan_coverage"])
    if matching and len(matching) == len(rows) and run["scan_complete"]:
        return

    decisions = [row["decision_json"] for row in matching if row.get("decision_json")]
    diagnostics = build_decision_diagnostics(matching)
    dashboard["latest_setups"] = matching
    dashboard["latest_decisions"] = decisions
    dashboard["decision_diagnostics"] = diagnostics
    dashboard.pop("risk_dashboard", None)  # Regenerate capacity from the same decisions.
    if not isinstance(dashboard.get("pagination"), dict):
        dashboard["pagination"] = {}
    dashboard["pagination"]["actions"] = {
        "total": len(matching), "returned": len(matching), "offset": 0,
    }
    run["trade_ready_setups"] = count_trade_ready(matching)
    run["action_counts"] = diagnostics["action_counts"]
    run["market_regime"] = decisions[0].get("market_regime", "") if decisions else ""
    if not matching:
        run["decision_jsonl_url"] = ""
        if not run["scan_coverage"]["received"]:
            run["valid_setups"] = 0


def enrich_latest_run_status(latest_run: dict[str, Any]) -> dict[str, Any]:
    """Backfill canonical scan status on snapshots written by older agents."""
    enriched = dict(latest_run or {})
    summary_text = str(enriched.get("summary_text") or "")
    scan_status = str(enriched.get("scan_status") or summary_value(summary_text, "Scan status"))
    raw_run_status = str(enriched.get("run_status") or summary_value(summary_text, "Run status"))
    tickers = enriched.get("tickers") if isinstance(enriched.get("tickers"), list) else []
    if str(enriched.get("run_id") or "").lower().startswith("monitor"):
        tickers = []
    existing_coverage = enriched.get("scan_coverage") if isinstance(enriched.get("scan_coverage"), dict) else {}
    missing_values = enriched.get("missing_tickers", existing_coverage.get("missing_tickers"))
    missing_tickers = ([str(ticker).strip().upper() for ticker in missing_values if str(ticker).strip()]
                       if isinstance(missing_values, list) else [])
    received, requested, unavailable, estimated = _scan_counts(enriched, scan_status, tickers, missing_tickers)
    if estimated and received:
        scan_status = f"completed: {received} results"
        raw_run_status = raw_run_status or "OK"
    scan_complete = (received > 0 and received >= requested and unavailable == 0
                     and enriched.get("scan_complete") is not False)
    coverage = build_scan_coverage(
        requested=requested,
        received=received,
        missing_tickers=missing_tickers,
    )
    if unavailable > coverage["missing"]:
        coverage["missing"] = unavailable
    coverage.update({key: value for key, value in existing_coverage.items() if key not in coverage})
    coverage.setdefault("source", "snapshot_summary")
    coverage["estimated"] = estimated or coverage.get("estimated") is True
    enriched.update(
        {
            "run_status": normalize_run_status(
                raw_run_status,
                scan_complete=scan_complete,
                scan_status=scan_status,
                received=received,
                requested=requested,
                missing_tickers=missing_tickers,
            ),
            "scan_status": scan_status,
            "scan_complete": scan_complete,
            "scan_coverage": coverage,
            "missing_tickers": missing_tickers,
        }
    )
    return enriched


def dashboard_section_payload(
    dashboard: dict[str, Any],
    *,
    section: str,
    offset: int = 0,
    limit: int = 10,
    diagnostic_key: str | None = None,
    sector: str | None = None,
    setup_type: str | None = None,
    chart_filter: str = "all",
    confirmation: str = "all",
    sort: str = "closest",
) -> dict[str, Any]:
    offset = max(0, offset)
    limit = max(1, min(limit, 100))
    if dashboard.get("status") != "ok":
        return dashboard
    if section == "actions":
        items = dashboard.get("latest_setups") if isinstance(dashboard.get("latest_setups"), list) else []
    elif section == "trades":
        items = list(reversed(dashboard.get("recent_trades") if isinstance(dashboard.get("recent_trades"), list) else []))
    elif section == "diagnostics":
        return dashboard_diagnostic_payload(
            dashboard,
            diagnostic_key=diagnostic_key or "WATCH_READY",
            offset=offset,
            limit=limit,
            sector=sector,
            setup_type=setup_type,
            chart_filter=chart_filter,
            confirmation=confirmation,
            sort=sort,
        )
    else:
        return {"status": "error", "error": f"Unknown dashboard section: {section}"}
    page = items[offset : offset + limit]
    if section == "trades":
        page = list(page)
    return {
        "status": "ok",
        "section": section,
        "offset": offset,
        "limit": limit,
        "total": len(items),
        "has_more": offset + len(page) < len(items),
        "items": page,
    }


def dashboard_diagnostic_payload(
    dashboard: dict[str, Any],
    *,
    diagnostic_key: str,
    offset: int = 0,
    limit: int = 60,
    sector: str | None = None,
    setup_type: str | None = None,
    chart_filter: str = "all",
    confirmation: str = "all",
    sort: str = "closest",
) -> dict[str, Any]:
    diagnostics = dashboard.get("decision_diagnostics") if isinstance(dashboard.get("decision_diagnostics"), dict) else {}
    drilldowns = diagnostics.get("drilldowns") if isinstance(diagnostics.get("drilldowns"), dict) else {}
    items = drilldowns.get(diagnostic_key) if isinstance(drilldowns.get(diagnostic_key), list) else []
    facets = diagnostic_facets(items)
    filtered = filter_diagnostic_items(
        items,
        sector=sector,
        setup_type=setup_type,
        chart_filter=chart_filter,
        confirmation=confirmation,
    )
    sorted_items = sort_diagnostic_items(filtered, sort=sort)
    page = sorted_items[offset : offset + limit]
    return {
        "status": "ok",
        "section": "diagnostics",
        "diagnostic_key": diagnostic_key,
        "offset": offset,
        "limit": limit,
        "total": len(sorted_items),
        "unfiltered_total": len(items),
        "has_more": offset + len(page) < len(sorted_items),
        "facets": facets,
        "filters": {
            "sector": sector or "",
            "setup_type": setup_type or "",
            "chart_filter": chart_filter,
            "confirmation": confirmation,
            "sort": sort,
        },
        "items": page,
    }


def diagnostic_facets(items: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    sectors: dict[str, int] = defaultdict(int)
    setup_types: dict[str, int] = defaultdict(int)
    chart_counts = {"with_chart": 0, "missing_chart": 0}
    confirmation_counts = {"passed": 0, "missing": 0}
    for item in items:
        sector = str(item.get("sector") or "Unknown")
        setup = str(item.get("setup_type") or "Setup")
        sectors[sector] += 1
        setup_types[setup] += 1
        chart_counts["with_chart" if item.get("chart_url") else "missing_chart"] += 1
        confirmation_counts["passed" if item.get("entry_confirmation_passed") else "missing"] += 1
    return {
        "sectors": count_options(sectors),
        "setup_types": count_options(setup_types),
        "charts": count_options(chart_counts),
        "confirmation": count_options(confirmation_counts),
    }


def count_options(counts: dict[str, int]) -> list[dict[str, Any]]:
    return [
        {"value": key, "count": value}
        for key, value in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
        if value
    ]


def filter_diagnostic_items(
    items: list[dict[str, Any]],
    *,
    sector: str | None,
    setup_type: str | None,
    chart_filter: str,
    confirmation: str,
) -> list[dict[str, Any]]:
    filtered = list(items)
    if sector:
        filtered = [item for item in filtered if str(item.get("sector") or "Unknown") == sector]
    if setup_type:
        filtered = [item for item in filtered if str(item.get("setup_type") or "Setup") == setup_type]
    if chart_filter == "with_chart":
        filtered = [item for item in filtered if item.get("chart_url")]
    elif chart_filter == "missing_chart":
        filtered = [item for item in filtered if not item.get("chart_url")]
    if confirmation == "passed":
        filtered = [item for item in filtered if item.get("entry_confirmation_passed")]
    elif confirmation == "missing":
        filtered = [item for item in filtered if not item.get("entry_confirmation_passed")]
    return filtered


def sort_diagnostic_items(items: list[dict[str, Any]], *, sort: str) -> list[dict[str, Any]]:
    if sort == "score":
        key = lambda item: (to_float(item.get("setup_score")), to_float(item.get("weighted_net_rr") or item.get("net_rr")))
        return sorted(items, key=key, reverse=True)
    if sort == "rr":
        key = lambda item: (to_float(item.get("weighted_net_rr") or item.get("net_rr")), to_float(item.get("setup_score")))
        return sorted(items, key=key, reverse=True)
    if sort == "ticker":
        return sorted(items, key=lambda item: str(item.get("ticker") or ""))
    key = lambda item: (
        item.get("entry_confirmation_passed") is True,
        -diagnostic_buy_zone_distance(item),
        to_float(item.get("setup_score")),
        to_float(item.get("weighted_net_rr") or item.get("net_rr")),
    )
    return sorted(items, key=key, reverse=True)


def diagnostic_buy_zone_distance(item: dict[str, Any]) -> float:
    price = to_float(item.get("current_price_usd"))
    low = to_float(item.get("buy_zone_low"))
    high = to_float(item.get("buy_zone_high"))
    if not price or not low or not high:
        return 999.0
    lower, upper = sorted((low, high))
    if lower <= price <= upper:
        return 0.0
    nearest = lower if price < lower else upper
    return abs(price - nearest) / price * 100 if price else 999.0


def load_period_summary(
    summary_dir: Path, period: str, timestamp: datetime, *, run_id: str | None = None,
) -> dict[str, Any]:
    if timestamp == datetime.min:
        return {}
    if period == "daily":
        path = summary_dir / f"daily_summary_{timestamp.date().isoformat()}.json"
    elif period == "weekly":
        year, week, _weekday = timestamp.date().isocalendar()
        path = summary_dir / f"weekly_summary_{year}-W{week:02d}.json"
    else:
        return {}
    payload = read_json_object(path)
    # The writer replaces the file throughout the period. A date in the
    # filename alone does not tie the contents to a particular scan.
    if run_id is not None:
        metrics = payload.get("runtime_metrics")
        if not run_id or not isinstance(metrics, dict) or metrics.get("run_id") != run_id:
            return {}
    return payload


def build_decision_diagnostics(setups: list[dict[str, Any]]) -> dict[str, Any]:
    blockers: dict[str, int] = defaultdict(int)
    entry_blockers: dict[str, dict[str, Any]] = {}
    action_counts: dict[str, int] = defaultdict(int)
    drilldowns: dict[str, list[dict[str, Any]]] = defaultdict(list)
    near_misses: list[dict[str, Any]] = []
    closest_to_entry: list[dict[str, Any]] = []

    for setup in setups:
        action = str(setup.get("action") or "UNKNOWN").upper()
        action_counts[action] += 1
        decision = setup.get("decision_json") or {}
        setup_type = str(setup.get("setup_type") or decision.get("setup_type") or "")
        reason = str(setup.get("reason") or decision.get("reason") or "")
        warnings = " ".join(str(warning) for warning in decision.get("warnings") or [])
        text = f"{reason} {warnings}".lower()
        drilldown_item = diagnostic_drilldown_item(setup, decision, action, setup_type, reason)
        missing_conditions = entry_missing_conditions(setup, decision, action, setup_type, text)
        drilldown_item["missing_conditions"] = missing_conditions
        drilldown_item["entry_readiness_score"] = entry_readiness_score(setup, decision, action, setup_type, missing_conditions)

        if action == "BUY_SIMULATED":
            drilldowns["BUY"].append(drilldown_item)
        if action == "WATCH_READY" or any(
            str(warning).upper().startswith("WATCH_READY:") for warning in decision.get("warnings") or []
        ):
            drilldowns["WATCH_READY"].append(drilldown_item)
        if bool(decision.get("capital_blocked_only")) or str(
            decision.get("entry_eligibility_status") or ""
        ).upper() == "QUALIFIED_CAPITAL_BLOCKED":
            blockers["Qualified but capital blocked"] += 1
            drilldowns["CAPITAL_BLOCKED"].append(drilldown_item)

        # Count evaluated conditions, not incidental words in descriptive setup text.
        # A normal reason containing "net R/R" does not prove an R/R rejection.
        keys = {condition["key"] for condition in missing_conditions}
        for condition_keys, label, drilldown in (
            ({"no_trade"}, "No Trade", None),
            ({"net_rr", "primary_rr"}, "R/R below gate", "RR_BLOCKED"),
            ({"setup_score"}, "Setup score below gate", "SCORE_BLOCKED"),
            ({"entry_confirmation"}, "Entry confirmation missing", "CONFIRM_BLOCKED"),
            ({"earnings"}, "Earnings blackout", "WEAK_EARNINGS"),
            ({"market_bear"}, "BEAR blocks new buys", "MARKET_BLOCKED"),
            ({"market_data_quality"}, "Market data quality", "MARKET_BLOCKED"),
            ({"weak_sector"}, "Weak sector", "WEAK_EARNINGS"),
            ({"strategy_paused"}, "Strategy paused", "STRATEGY_PAUSED"),
        ):
            if keys & condition_keys:
                blockers[label] += 1
                if drilldown:
                    drilldowns[drilldown].append(drilldown_item)

        for condition in missing_conditions:
            register_entry_blocker(entry_blockers, condition, drilldown_item)

        if (action in {"WATCH", "WATCH_READY", "SKIP"} and setup_type and setup_type.lower() != "no trade"
                and "strategy_paused" not in keys):
            near_misses.append(drilldown_item)
            closest_to_entry.append(drilldown_item)

    near_misses.sort(
        key=lambda item: (
            item.get("action") == "WATCH_READY",
            to_float(item.get("setup_score")),
            to_float(item.get("weighted_net_rr") or item.get("net_rr")),
        ),
        reverse=True,
    )
    closest_to_entry.sort(
        key=lambda item: (
            to_float(item.get("entry_readiness_score")),
            item.get("action") == "WATCH_READY",
            to_float(item.get("setup_score")),
            to_float(item.get("weighted_net_rr") or item.get("net_rr")),
        ),
        reverse=True,
    )
    return {
        "total_results": len(setups),
        "blocker_schema_version": 2,
        "action_counts": dict(sorted(action_counts.items())),
        "blockers": dict(sorted(blockers.items(), key=lambda item: item[1], reverse=True)),
        "entry_blockers_summary": sorted_entry_blockers(entry_blockers),
        "why_no_buys": build_why_no_buys(blockers, action_counts, len(setups)),
        "watch_ready_funnel": build_watch_ready_funnel(setups),
        "near_misses": near_misses[:10],
        "closest_to_entry": closest_to_entry[:10],
        "drilldowns": {
            key: sorted_unique_diagnostic_items(items)[:60] for key, items in sorted(drilldowns.items())
        },
        "watch_ready_count": sum(
            1
            for setup in setups
            if str(setup.get("action") or "").upper() == "WATCH_READY"
            or any(str(warning).upper().startswith("WATCH_READY:") for warning in (setup.get("decision_json") or {}).get("warnings") or [])
        ),
    }


def register_entry_blocker(
    entry_blockers: dict[str, dict[str, Any]],
    condition: dict[str, Any],
    item: dict[str, Any],
) -> None:
    key = str(condition.get("key") or condition.get("label") or "unknown")
    current = entry_blockers.setdefault(
        key,
        {
            "key": key,
            "label": condition.get("label") or key,
            "count": 0,
            "severity": condition.get("severity") or "warn",
            "detail": condition.get("detail") or "",
            "examples": [],
        },
    )
    current["count"] += 1
    if len(current["examples"]) < 5:
        current["examples"].append(
            {
                "ticker": item.get("ticker"),
                "action": item.get("action"),
                "setup_type": item.get("setup_type"),
                "readiness": item.get("entry_readiness_score"),
                "reason": item.get("reason"),
            }
        )


def sorted_entry_blockers(entry_blockers: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    severity_rank = {"fail": 3, "warn": 2, "need": 1}
    return sorted(
        entry_blockers.values(),
        key=lambda item: (to_int(item.get("count")), severity_rank.get(str(item.get("severity")), 0)),
        reverse=True,
    )


def entry_missing_conditions(
    setup: dict[str, Any],
    decision: dict[str, Any],
    action: str,
    setup_type: str,
    text: str,
) -> list[dict[str, Any]]:
    if action in {"BUY_SIMULATED", "HOLD", "TAKE_PARTIAL_PROFIT", "TAKE_PROFIT", "EXIT_STOP"}:
        return []

    conditions: list[dict[str, Any]] = []
    normalized_setup = str(setup_type or "").lower()
    setup_score = to_float(decision.get("setup_score") or setup.get("score"))
    min_setup_score = to_float(decision.get("minimum_setup_score_required"))
    net_rr = to_float(decision.get("weighted_net_rr") or decision.get("net_rr"))
    min_rr = minimum_net_rr_for_decision(decision)
    net_rr_1 = to_float(decision.get("net_rr_1") or decision.get("gross_rr_1"))
    target_status = str(decision.get("target_feasibility_status") or "").upper()
    session_phase = str(decision.get("market_session_phase") or decision.get("market_session") or "").upper()

    policy = decision.get("entry_strategy_policy") or {}
    if policy.get("entry_enabled") is False:
        conditions.append(blocker_condition("strategy_paused", "Strategy paused",
            str(policy.get("reason") or "New entries for this setup are paused."), "fail"))
    if normalized_setup == "no trade" or "no trade result" in text:
        conditions.append(blocker_condition("no_trade", "No technical setup", "No actionable setup structure was detected.", "warn"))
    if str(decision.get("market_regime") or "").upper() == "BEAR":
        conditions.append(blocker_condition("market_bear", "BEAR market", "Bear market regime blocks new paper buys.", "fail"))
    if decision.get("market_regime_allows_new_buys") is False:
        conditions.append(
            blocker_condition(
                "market_data_quality",
                "Market data quality",
                str(decision.get("market_regime_data_quality_reason") or "Core regime evidence is incomplete."),
                "fail",
            )
        )
    if normalized_setup == "no trade" or "no trade result" in text:
        return conditions
    if str(decision.get("sector_regime") or "").upper() == "WEAK" or "weak sector" in text:
        conditions.append(blocker_condition("weak_sector", "Weak sector", "Sector regime is weak, so auto-buy eligibility is blocked.", "fail"))
    if str(decision.get("market_regime") or "").upper() != "BEAR" and min_setup_score and setup_score < min_setup_score:
        conditions.append(
            blocker_condition(
                "setup_score",
                "Setup score below gate",
                f"Score {setup_score:.2f}, needs {min_setup_score:.2f}.",
                "warn",
            )
        )
    if min_rr and net_rr < min_rr and min_rr < 900:
        conditions.append(
            blocker_condition(
                "net_rr",
                "Weighted/net R/R below gate",
                f"Weighted/net R/R {net_rr:.2f}x, needs {min_rr:.2f}x.",
                "warn",
            )
        )
    if net_rr_1 and net_rr_1 < 0.8:
        conditions.append(
            blocker_condition(
                "primary_rr",
                "TP1 R/R too low",
                f"Primary R/R {net_rr_1:.2f}x is below the minimum TP1 gate.",
                "warn",
            )
        )
    if bool(decision.get("earnings_blackout")) or "earnings blackout" in text:
        conditions.append(blocker_condition("earnings", "Earnings blackout", "Earnings timing blocks a fresh entry.", "fail"))
    if bool(decision.get("sector_exposure_limit_exceeded")):
        conditions.append(blocker_condition("sector_exposure", "Sector exposure cap", "The trade would exceed sector exposure limits.", "fail"))
    if bool(decision.get("factor_exposure_limit_exceeded")):
        conditions.append(blocker_condition("factor_exposure", "Factor exposure cap", "The trade would exceed factor/theme exposure limits.", "fail"))
    if bool(decision.get("capital_blocked_only")):
        conditions.append(
            blocker_condition(
                "capital_capacity",
                "Qualified, capital blocked",
                "All entry-quality gates passed, but exposure, heat, or concentration left no executable size.",
                "need",
            )
        )
    if bool(decision.get("cooldown_active")) or "stop-loss cooldown" in text:
        conditions.append(blocker_condition("cooldown", "Stop cooldown", "Recent stop-loss cooldown blocks re-entry.", "warn"))
    if bool(decision.get("correlation_warning")):
        ticker = decision.get("highest_correlation_ticker") or "an open position"
        value = to_float(decision.get("highest_correlation_value"))
        conditions.append(
            blocker_condition("correlation", "Correlation warning", f"High correlation with {ticker} ({value:.2f}).", "warn")
        )
    elif decision.get("correlation_status") in {"UNKNOWN", "PARTIAL", "LEGACY_UNRECORDED"}:
        conditions.append(blocker_condition("correlation_data", "Correlation not verified",
                                           "Comparison coverage is incomplete; this is not a passed check.", "need"))
    if not bool(decision.get("entry_confirmation_passed")) and (
        "entry confirmation" in text
        or "confirmed entry" in text
        or action in {"WATCH", "WATCH_READY"}
        or bool(decision.get("regular_session_confirmation_required"))
    ):
        conditions.append(
            blocker_condition(
                "entry_confirmation",
                "Entry confirmation missing",
                "Needs completed-candle confirmation before BUY_SIMULATED.",
                "warn",
            )
        )
    if bool(decision.get("regular_session_confirmation_required")) or "outside regular market hours" in text or session_phase in {"PRE_MARKET", "AFTER_MARKET", "OVERNIGHT", "WEEKEND"}:
        conditions.append(blocker_condition("session", "Regular-session confirmation", "Off-hours candidate must be reviewed during regular market hours.", "need"))
    if target_status and target_status not in {"OK", "UNKNOWN"}:
        conditions.append(blocker_condition("target_quality", "Target quality", f"Target feasibility status: {target_status}.", "warn"))
    if "target 1 is too close" in text:
        conditions.append(blocker_condition("target1_distance", "TP1 too close", "Target 1 is too close versus daily ATR.", "warn"))

    deduped: dict[str, dict[str, Any]] = {}
    for condition in conditions:
        deduped[str(condition["key"])] = condition
    return list(deduped.values())


def blocker_condition(key: str, label: str, detail: str, severity: str) -> dict[str, Any]:
    return {"key": key, "label": label, "detail": detail, "severity": severity}


def entry_readiness_score(
    setup: dict[str, Any],
    decision: dict[str, Any],
    action: str,
    setup_type: str,
    missing_conditions: list[dict[str, Any]],
) -> int:
    if action == "BUY_SIMULATED":
        return 100
    if (decision.get("entry_strategy_policy") or {}).get("entry_enabled") is False:
        return 0
    if str(setup_type or "").lower() == "no trade":
        return 0

    setup_score = max(0.0, min(1.0, to_float(decision.get("setup_score") or setup.get("score"))))
    min_score = to_float(decision.get("minimum_setup_score_required")) or 0.45
    rr = to_float(decision.get("weighted_net_rr") or decision.get("net_rr"))
    min_rr = minimum_net_rr_for_decision(decision)
    rr_component = 0.0 if min_rr >= 900 else max(0.0, min(1.0, rr / min_rr if min_rr else 0.0))
    score_component = max(0.0, min(1.0, setup_score / min_score if min_score else setup_score))
    confirmation_component = 1.0 if decision.get("entry_confirmation_passed") else 0.0
    sector_component = 0.0 if str(decision.get("sector_regime") or "").upper() == "WEAK" else 1.0
    target_component = 1.0 if str(decision.get("target_feasibility_status") or "").upper() in {"", "OK", "UNKNOWN"} else 0.45
    base = (
        setup_score * 30
        + score_component * 15
        + rr_component * 25
        + confirmation_component * 15
        + sector_component * 10
        + target_component * 5
    )
    for condition in missing_conditions:
        key = condition.get("key")
        if key in {"earnings", "market_bear"}:
            base -= 35
        elif key in {"sector_exposure", "factor_exposure", "weak_sector"}:
            base -= 18
        elif key in {"cooldown", "correlation"}:
            base -= 10
        elif key == "session":
            base -= 5
    return int(max(0, min(100, round(base))))


def watch_entry_checklist(decision: dict[str, Any]) -> list[dict[str, str]]:
    """Render persisted evidence; absent evaluations must never become passes."""
    rows = []

    def add(label, status, detail):
        rows.append({"label": label, "status": status, "detail": detail})

    regime = str(decision.get("market_regime") or "").upper()
    bear = regime == "BEAR"
    add("Market entry policy", "fail" if bear else "info" if regime else "unknown",
        "BEAR blocks all new paper buys; available cash does not override this policy."
        if bear else f"Recorded regime: {regime or 'Not recorded'}; remaining entry gates still apply.")
    regime_data_status = str(decision.get("market_regime_data_status") or "").upper()
    regime_allows_buys = decision.get("market_regime_allows_new_buys")
    add(
        "Market-regime data quality",
        "pass" if regime_data_status == "HEALTHY" and regime_allows_buys is True
        else "fail" if regime_allows_buys is False
        else "unknown" if not regime_data_status
        else "info",
        (
            f"Status: {regime_data_status or 'Not recorded'} | New buys allowed: "
            f"{regime_allows_buys if regime_allows_buys is not None else 'Not recorded'} | "
            f"{decision.get('market_regime_data_quality_reason') or 'No data-quality reason recorded.'}"
        ),
    )
    for label, actual, threshold in (
        ("Setup score", "setup_score", "minimum_setup_score_required"),
        ("Net R/R", "net_rr", "minimum_net_rr_required"),
    ):
        value, limit = decision.get(actual), decision.get(threshold)
        if bear:
            add(label, "info", f"Current: {value if value is not None else 'Unavailable'} | New entries disabled by BEAR policy.")
            continue
        known = isinstance(value, (int, float)) and isinstance(limit, (int, float))
        add(label, ("pass" if value >= limit else "fail") if known else "unknown",
            f"Current: {value if value is not None else 'Unavailable'} | Required: {limit if limit is not None else 'Not recorded'}")

    for label, field, inverted in (
        ("Regular trading session", "market_session_can_open_new_buy", False),
        ("Completed candle confirmation", "entry_confirmation_passed", False),
        ("Confirmation timing", "confirmation_timing_valid", False),
        ("Earnings blackout", "earnings_blackout", True),
        ("Sector exposure", "sector_exposure_limit_exceeded", True),
        ("Factor exposure", "factor_exposure_limit_exceeded", True),
    ):
        value = decision.get(field)
        passed = value is (False if inverted else True)
        add(label, ("pass" if passed else "fail") if isinstance(value, bool) else "unknown",
            f"Recorded: {value if value is not None else 'Not evaluated'}")

    cooldown = decision.get("cooldown_active")
    add("Stop-loss cooldown", "pass" if cooldown is False or decision.get("cooldown_exception_used") is True else "fail" if cooldown is True else "unknown",
        f"Active: {cooldown} | Exception: {decision.get('cooldown_exception_used', 'Not recorded')}")

    correlation = correlation_passed(decision)
    add("Correlation coverage", "unknown" if correlation is None else "pass" if correlation else "fail",
        f"Status: {decision.get('correlation_status', 'Legacy evidence')} | "
        f"Checked: {decision.get('correlation_positions_checked', 'Not recorded')} / "
        f"Expected: {decision.get('correlation_positions_expected', 'Not recorded')}")

    for label, fields in (
        ("Market / sector", ("market_regime", "sector_regime")),
        ("Price / buy zone", ("price", "buy_zone_low", "buy_zone_high")),
        ("Stop / targets", ("stop_loss", "target_1", "target_2")),
        ("Target R/R and quality", ("net_rr_1", "net_rr_2", "target_feasibility_status", "target_1_atr_distance", "target_2_atr_distance")),
        ("Confirmation evidence", ("confirmation_candle_close_timestamp", "confirmation_freshness_status", "confirmation_reason")),
        ("Earnings date", ("earnings_date", "days_to_earnings")),
        ("Correlation", ("highest_correlation_ticker", "highest_correlation_value", "correlation_warning")),
        ("Cash / position size", ("cash_available", "adjusted_position_size", "adjusted_cash_out", "adjusted_risk_amount")),
        ("Exposure", ("portfolio_exposure_before", "portfolio_exposure_after", "dynamic_exposure_limit", "sector_exposure_after", "sector_exposure_cap", "factor_exposure_after", "factor_exposure_cap")),
        ("Portfolio heat", ("portfolio_heat_before", "portfolio_heat_after", "portfolio_heat_cap")),
    ):
        add(label, "info", " | ".join(f"{field.replace('_', ' ')}: {decision.get(field) if decision.get(field) is not None else 'Not recorded'}" for field in fields))
    for group in ("entry_gate_blockers", "capital_blockers"):
        for reason in decision.get(group) or []:
            add("Entry blocker" if group == "entry_gate_blockers" else "Portfolio blocker", "fail", str(reason))
    add("Regime calculation", "info",
        f"Risk points: {decision.get('market_regime_risk_points', 'Not recorded')} | BEAR <= -2; BULL >= 4; otherwise NEUTRAL.")
    for symbol, state in (decision.get("market_regime_indicators") or {}).items():
        if not isinstance(state, dict):
            continue
        add(f"Regime input: {symbol}", "info", " | ".join(
            f"{key.replace('_', ' ')}: {state.get(key) if state.get(key) is not None else 'Not recorded'}"
            for key in ("price", "ema20", "ema50", "ema200", "trend", "risk_point_contribution",
                        "last_bar_session", "expected_completed_session", "freshness_status",
                        "regime_data_source", "fallback_session_age", "provider_fetched_at")
        ) + " | Daily bars identify sessions, not live quote timestamps.")
    for warning in decision.get("warnings") or []:
        add("Warning", "unknown", str(warning))
    add("Final eligibility", "info", str(decision.get("entry_eligibility_status") or "Not evaluated"))
    return rows


def diagnostic_drilldown_item(
    setup: dict[str, Any],
    decision: dict[str, Any],
    action: str,
    setup_type: str,
    reason: str,
) -> dict[str, Any]:
    setup_candidates = [
        {
            "setup_type": candidate.get("setup_type"),
            "legacy_score": round(to_float(candidate.get("legacy_score")), 3),
            "shadow_setup_normalized_score": round(
                to_float(candidate.get("shadow_setup_normalized_score")), 3
            ),
            "professional_adjusted_score": (
                round(to_float(candidate.get("professional_adjusted_score")), 3)
                if candidate.get("professional_adjusted_score") is not None
                else None
            ),
            "weighted_net_rr": (
                round(to_float(candidate.get("weighted_net_rr")), 3)
                if candidate.get("weighted_net_rr") is not None
                else None
            ),
            "entry_confirmation_status": candidate.get("entry_confirmation_status", ""),
            "target_feasibility_status": candidate.get("target_feasibility_status", ""),
            "is_active": str(candidate.get("setup_type") or "") == str(setup_type or ""),
        }
        for candidate in decision.get("setup_candidates") or []
        if isinstance(candidate, dict)
    ]
    return {
        "ticker": setup.get("ticker"),
        "entry_checklist": watch_entry_checklist(decision),
        "decision_timestamp": decision.get("timestamp") or setup.get("run_date"),
        "company_name": setup.get("company_name", ""),
        "sector": setup.get("sector", "") or decision.get("sector", ""),
        "action": action,
        "setup_type": setup_type,
        "setup_score": round(to_float(setup.get("setup_score") or decision.get("setup_score") or setup.get("score")), 3),
        "net_rr": round(to_float(decision.get("net_rr") or setup.get("net_rr") or setup.get("risk_reward")), 3),
        "net_rr_1": round(to_float(decision.get("net_rr_1")), 3),
        "net_rr_2": round(to_float(decision.get("net_rr_2")), 3),
        "weighted_net_rr": round(to_float(decision.get("weighted_net_rr")), 3),
        "entry_confirmation_passed": bool(decision.get("entry_confirmation_passed")),
        "market_regime": decision.get("market_regime", ""),
        "sector_regime": decision.get("sector_regime", ""),
        "current_price_usd": setup.get("current_price_usd") or decision.get("price"),
        "buy_zone_low": setup.get("buy_zone_low") or decision.get("buy_zone_low"),
        "buy_zone_high": setup.get("buy_zone_high") or decision.get("buy_zone_high"),
        "stop_loss": setup.get("stop_loss") or decision.get("stop_loss"),
        "target_1": setup.get("target_1") or decision.get("target_1"),
        "target_2": setup.get("target_2") or decision.get("target_2"),
        "chart_url": setup.get("chart_url", ""),
        "selection_context": setup.get("selection_context", ""),
        "active_setup_selection_policy": decision.get(
            "active_setup_selection_policy", "FIRST_MATCH_LEGACY"
        ),
        "strategy_version": decision.get("strategy_version", "legacy"),
        "selection_reason": decision.get("selection_reason", ""),
        "selection_candidates": decision.get("selection_candidates", []),
        "setup_candidates": setup_candidates,
        "setup_candidate_count": len(setup_candidates),
        "reason": reason,
    }


def build_why_no_buys(
    blockers: dict[str, int],
    action_counts: dict[str, int],
    total_results: int,
) -> list[dict[str, Any]]:
    buys = to_int(action_counts.get("BUY_SIMULATED"))
    if buys > 0:
        return [
            {
                "label": "BUY_SIMULATED found",
                "count": buys,
                "detail": "The latest scan opened paper positions; blockers below are only for rejected candidates.",
                "tone": "good",
            }
        ]

    if not total_results:
        return [
            {
                "label": "No scan results",
                "count": 0,
                "detail": "No setup rows were available for the selected snapshot.",
                "tone": "warn",
            }
        ]

    ranked = sorted(blockers.items(), key=lambda item: (item[0] == "BEAR blocks new buys", item[1]), reverse=True)
    if not ranked:
        return [
            {
                "label": "No explicit blocker",
                "count": total_results,
                "detail": "The scan produced results, but no dominant rejection reason was recorded.",
                "tone": "warn",
            }
        ]

    details = {
        "Entry confirmation missing": "Candidates need a completed-candle trigger before BUY_SIMULATED.",
        "R/R below gate": "Weighted/net reward did not clear the active market-regime threshold.",
        "Setup score below gate": "Technical quality score was below the active regime floor.",
        "No Trade": "Scanner found no actionable setup structure for these tickers.",
        "Weak sector": "Sector regime reduced eligibility for new paper buys.",
        "Earnings blackout": "Earnings timing blocked fresh entries.",
        "BEAR blocks new buys": "Market regime blocked all new BUY_SIMULATED entries.",
    }
    return [
        {
            "label": label,
            "count": count,
            "detail": details.get(label, "Recorded by the active risk/decision layer."),
            "tone": "bad" if label in {"BEAR blocks new buys", "Earnings blackout"} else "warn",
        }
        for label, count in ranked[:5]
    ]


def build_watch_ready_funnel(setups: list[dict[str, Any]]) -> dict[str, Any]:
    detected_records = []
    unique_tickers = set()
    regular_reviewed = set()
    confirmation_passed = set()
    rr_passed = set()
    bought = set()

    for setup in setups:
        ticker = str(setup.get("ticker") or "").upper()
        if not ticker:
            continue
        action = str(setup.get("action") or "").upper()
        decision = setup.get("decision_json") or {}
        warnings = [str(warning).upper() for warning in decision.get("warnings") or []]
        watch_ready = action == "WATCH_READY" or any(warning.startswith("WATCH_READY:") for warning in warnings)
        if action == "BUY_SIMULATED":
            bought.add(ticker)
        if not watch_ready and action != "BUY_SIMULATED":
            continue
        detected_records.append(setup)
        unique_tickers.add(ticker)

        session = str(decision.get("market_session") or decision.get("confirmation_session") or "").lower()
        if "regular" in session or not session:
            regular_reviewed.add(ticker)
        if bool(decision.get("entry_confirmation_passed")):
            confirmation_passed.add(ticker)
        weighted_rr = to_float(decision.get("weighted_net_rr") or decision.get("decision_rr"))
        net_rr = to_float(decision.get("net_rr"))
        required = minimum_net_rr_for_decision(decision)
        if max(weighted_rr, net_rr) >= required:
            rr_passed.add(ticker)

    return {
        "detected_records": len(detected_records),
        "unique_detected": len(unique_tickers),
        "regular_reviewed_unique": len(regular_reviewed),
        "confirmation_passed_unique": len(confirmation_passed),
        "rr_passed_unique": len(rr_passed),
        "buy_simulated_unique": len(bought),
        "steps": [
            {
                "key": "detected",
                "label": "Detected",
                "value": len(unique_tickers),
                "detail": f"{len(detected_records)} WATCH_READY/BUY records",
            },
            {
                "key": "regular",
                "label": "Regular reviewed",
                "value": len(regular_reviewed),
                "detail": "Reviewed in or eligible for regular-session confirmation",
            },
            {
                "key": "confirmation",
                "label": "Confirmation passed",
                "value": len(confirmation_passed),
                "detail": "Completed-candle entry confirmation passed",
            },
            {
                "key": "rr",
                "label": "R/R passed",
                "value": len(rr_passed),
                "detail": "Weighted/net R/R passed the active threshold",
            },
            {
                "key": "buy",
                "label": "BUY",
                "value": len(bought),
                "detail": "Opened as paper trades by active gates",
            },
        ],
    }


def minimum_net_rr_for_decision(decision: dict[str, Any]) -> float:
    explicit = to_float(decision.get("minimum_net_rr_required") or decision.get("required_net_rr"))
    if explicit:
        return explicit
    regime = str(decision.get("market_regime") or "").upper()
    if regime == "NEUTRAL":
        return 2.5
    if regime == "BEAR":
        return 999.0
    return 2.0


def sorted_unique_diagnostic_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen = set()
    unique = []
    for item in sorted(
        items,
        key=lambda candidate: (
            candidate.get("action") == "WATCH_READY",
            to_float(candidate.get("setup_score")),
            to_float(candidate.get("weighted_net_rr") or candidate.get("net_rr")),
        ),
        reverse=True,
    ):
        key = (
            item.get("ticker"),
            item.get("action"),
            item.get("setup_type"),
            item.get("reason"),
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def count_trade_ready(setups: list[dict[str, Any]]) -> int:
    total = 0
    for setup in setups:
        action = str(setup.get("action") or (setup.get("decision_json") or {}).get("final_action") or "").upper()
        if action in {"BUY_SIMULATED", "WATCH_READY"}:
            total += 1
    return total


def build_system_health(
    *,
    tracker_path: Path,
    updates: list[dict[str, Any]],
    latest_update: dict[str, Any],
    latest_scan_update: dict[str, Any],
    latest_monitor_update: dict[str, Any],
) -> dict[str, Any]:
    now = datetime.utcnow().replace(microsecond=0)
    latest_scan_at = parse_timestamp(latest_scan_update.get("timestamp"))
    latest_monitor_at = parse_timestamp(latest_monitor_update.get("timestamp"))
    latest_update_at = parse_timestamp(latest_update.get("timestamp"))
    scan_age = age_minutes(now, latest_scan_at)
    monitor_age = age_minutes(now, latest_monitor_at)
    notes = []
    if not latest_scan_update:
        notes.append("No scanner update found in tracker.")
    elif scan_age is not None and scan_age > SCANNER_HEALTH_STALE_MINUTES:
        notes.append(SCANNER_HEALTH_STALE_NOTE)
    try:
        tracker_mtime = datetime.utcfromtimestamp(tracker_path.stat().st_mtime).replace(microsecond=0)
    except OSError:
        tracker_mtime = datetime.min
        notes.append("Tracker file timestamp is unavailable.")

    return {
        "status": "ok" if not notes else "attention",
        "generated_at": now.isoformat() + "Z",
        "tracker_updated_at": tracker_mtime.isoformat() + "Z" if tracker_mtime != datetime.min else "",
        "latest_update_at": latest_update_at.isoformat() if latest_update_at != datetime.min else "",
        "latest_scan_at": latest_scan_at.isoformat() if latest_scan_at != datetime.min else "",
        "latest_scan_run_id": latest_scan_update.get("run_id", ""),
        "latest_scan_age_minutes": scan_age,
        "latest_monitor_at": latest_monitor_at.isoformat() if latest_monitor_at != datetime.min else "",
        "latest_monitor_run_id": latest_monitor_update.get("run_id", ""),
        "latest_monitor_age_minutes": monitor_age,
        "latest_monitor_status": latest_monitor_update.get("status", ""),
        "latest_monitor_positions_checked": latest_monitor_update.get("positions_checked"),
        "latest_monitor_positions_failed": latest_monitor_update.get("positions_failed"),
        "latest_monitor_event_count": latest_monitor_update.get("event_count"),
        "latest_monitor_policy": "Monitor heartbeat updates after every successful or degraded evaluation.",
        "recent_runs_loaded": len(updates),
        "notes": notes,
    }


def refresh_system_health_ages(
    health: dict[str, Any], *, now: datetime | None = None,
) -> dict[str, Any]:
    """Recompute live ages without changing the snapshot or its source timestamps."""
    observed_at = now or datetime.now(timezone.utc)
    if observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=timezone.utc)
    observed_at = observed_at.astimezone(timezone.utc)
    refreshed = dict(health)
    for source in ("scan", "monitor"):
        value = health.get(f"latest_{source}_at")
        try:
            timestamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=timezone.utc)
            age = max(0, int((observed_at - timestamp).total_seconds() // 60))
        except (TypeError, ValueError, OverflowError):
            age = None
        refreshed[f"latest_{source}_age_minutes"] = age

    # Cached staleness notes must advance with the clock too, not just their ages.
    notes = list(health.get("notes") or [])
    scan_age = refreshed["latest_scan_age_minutes"]
    if scan_age is not None:
        notes = [note for note in notes if note != SCANNER_HEALTH_STALE_NOTE]
        if scan_age > SCANNER_HEALTH_STALE_MINUTES:
            notes.append(SCANNER_HEALTH_STALE_NOTE)
    refreshed["notes"] = notes
    if health.get("status", "ok") in {"ok", "attention"}:
        if notes:
            refreshed["status"] = "attention"
        elif health.get("notes"):
            refreshed["status"] = "ok"
    refreshed["ages_evaluated_at"] = observed_at.replace(microsecond=0).isoformat()
    return refreshed


def load_monitor_status(position_monitor_dir: Path) -> dict[str, Any]:
    path = Path(
        os.getenv("MARKET_LENS_MONITOR_HEARTBEAT_PATH")
        or position_monitor_dir / "latest_status.json"
    )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict) or payload.get("schema_version") != 1 or not payload.get("timestamp"):
        return {}
    return payload


def age_minutes(now: datetime, timestamp: datetime) -> int | None:
    if timestamp == datetime.min:
        return None
    return max(0, int((now - timestamp).total_seconds() // 60))


def sanitize_dashboard_media_urls(value: Any, project_root: Path) -> Any:
    if isinstance(value, dict):
        return {
            key: sanitize_dashboard_media_urls(item, project_root)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [sanitize_dashboard_media_urls(item, project_root) for item in value]
    if not isinstance(value, str) or not value.startswith("/agent-results/"):
        return value
    relative = value.split("/agent-results/", 1)[1].split("?", 1)[0].split("#", 1)[0]
    path = project_root / "agent_results" / relative
    if path.parent == project_root / "agent_results" / "decisions" and path.suffix == ".jsonl":
        return value if resolve_decision(path) else ""
    return value if path.exists() else ""


def read_settings(wb: Any) -> dict[str, Any]:
    ws = wb["Settings"]
    values = {}
    for row in ws.iter_rows(min_row=2, values_only=True):
        if row[0]:
            values[str(row[0])] = row[1]
    return values


def read_updates(wb: Any) -> list[dict[str, Any]]:
    rows = []
    ws = wb["Update Log"]
    for row in data_rows(ws):
        rows.append(
            {
                "timestamp": row[0],
                "run_id": row[1],
                "tickers": split_tickers(row[2]),
                "valid_setups": to_int(row[3]),
                "actions_summary": row[4] or "",
                "cash_ils": round(to_float(row[5]), 2),
                "exposure_ils": round(to_float(row[6]), 2),
                "open_risk_ils": round(to_float(row[7]), 2),
                "open_positions": to_int(row[8]),
                "summary": row[9] or "",
                "screenshot": row[10] or "",
                "decision_jsonl": cell(row, 11),
            }
        )
    return rows


def read_open_positions(wb: Any) -> list[dict[str, Any]]:
    rows = []
    ws = wb["Open Positions"]
    for row in data_rows(ws):
        entry = to_float(row[2])
        current = to_float(row[3], entry)
        target_1 = to_float(row[6])
        progress = 0.0
        if target_1 > entry:
            progress = max(0.0, min(100.0, (current - entry) / (target_1 - entry) * 100))
        rows.append(
            with_position_calculations(
                with_ticker_meta(
                    {
                        "ticker": row[0],
                        "entry_date": row[1],
                        "entry_price_usd": round(entry, 2),
                        "current_price_usd": round(current, 2),
                        "quantity": to_int(row[4]),
                        "stop_loss": round(to_float(row[5]), 2),
                        "target_1": round(target_1, 2),
                        "target_2": round(to_float(row[7]), 2),
                        "status": row[8] or "OPEN",
                        "unrealized_pnl_usd": round(to_float(row[9]), 2),
                        "unrealized_pnl_ils": round(to_float(row[10]), 2),
                        "exposure_ils": round(to_float(row[11]), 2),
                        "open_risk_ils": round(to_float(row[12]), 2),
                        "notes": row[13] or "",
                        "screenshot_url": resolve_asset_url(row[14]),
                        "chart_url": resolve_asset_url(cell(row, 15)),
                        "selection_context": cell(row, 16),
                        "decision_json": parse_json(cell(row, 17), {}),
                        "progress_to_target_1": round(progress, 2),
                    }
                )
            )
        )
    return rows


def annotate_historical_execution_review(trades: list[dict], performance: dict, results_dir: Path) -> dict:
    path = results_dir / "audits" / "position_execution_review_20261013.json"
    if not path.exists():
        return {}
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
        if report.get("schema_version") != 1 or report.get("portfolio_restatement") is not False:
            raise ValueError("Invalid read-only execution review")
        evidence = {str(row["trade_id"]): row for row in report["annotations"]}
        matched = {}
        for trade in trades:
            row = evidence.get(str(trade.get("trade_id") or ""))
            if (row and trade.get("action") == "EXIT_STOP" and trade.get("ticker") == row["ticker"]
                    and parse_timestamp(trade.get("timestamp")) == parse_timestamp(row["timestamp"])):
                trade["execution_data_quality"] = {key: row.get(key) for key in ("status", "reason", "source_chart")}
                matched[row["trade_id"]] = row
        for trade in performance.get("closed", []):
            row = matched.get(str(trade.get("trade_id") or ""))
            if row:
                trade["execution_data_quality"] = {"status": row["status"], "reason": row["reason"]}
        return {"status": "REVIEW_REQUIRED" if matched else "NO_MATCHING_EXITS",
                "flagged_exits": len(matched),
                "affected_recorded_pnl": round(sum(float(row["recorded_pnl"]) for row in matched.values()), 2),
                "portfolio_restatement": False}
    except (KeyError, TypeError, ValueError, OSError):
        return {"status": "REPORT_ERROR", "flagged_exits": None, "portfolio_restatement": False}


def read_trade_analytics(
    wb: Any,
    *,
    ticker_sectors: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Read trade records without initiating a Smart Universe refresh.

    The scanner already has the current ticker-to-sector map. Accepting that map
    here keeps workbook analytics deterministic and avoids a second external
    universe lookup during the persistence phase.
    """
    rows = []
    ws = wb["Trade Log"]
    for row in data_rows(ws):
        action = row[1]
        price = row[3] if action == "BUY_SIMULATED" else row[4]
        ticker = str(row[2] or "").upper()
        trade = {
            "timestamp": row[0],
            "action": action,
            "ticker": ticker,
            "price_usd": round(to_float(price), 2) if price is not None else None,
            "entry_price_usd": round(to_float(row[3]), 2) if row[3] is not None else None,
            "exit_price_usd": round(to_float(row[4]), 2) if row[4] is not None else None,
            "quantity": to_int(row[5]),
            "usd_ils": to_float(row[6], 1.0),
            "buy_value_ils": round(to_float(row[7]), 2),
            "sell_value_ils": round(to_float(row[8]), 2),
            "cash_out_ils": round(to_float(row[9]), 2),
            "cash_in_ils": round(to_float(row[10]), 2),
            "stop_loss": round(to_float(row[11]), 2),
            "target_1": round(to_float(row[12]), 2),
            "target_2": round(to_float(row[13]), 2),
            "risk_ils": round(to_float(row[14]), 2),
            "reason": row[15] or "",
            "screenshot_url": resolve_asset_url(row[16]),
            "chart_url": resolve_asset_url(cell(row, 17)),
            "selection_context": cell(row, 18),
            "decision_json": parse_json(cell(row, 19), {}),
            "trade_id": cell(row, 20),
            "setup_score_bucket": cell(row, 21),
            "entry_confirmation_status": cell(row, 22),
            "mfe": cell(row, 23, None),
            "mae": cell(row, 24, None),
            "r_multiple": cell(row, 25, None),
            "duration": cell(row, 26),
            "exit_reason": cell(row, 27),
            "outcome_after_1d": cell(row, 28, None),
            "outcome_after_3d": cell(row, 29, None),
            "outcome_after_5d": cell(row, 30, None),
            "outcome_after_10d": cell(row, 31, None),
        }
        if ticker_sectors is not None:
            trade["sector"] = ticker_sectors.get(ticker, "Unknown")
            trade["company_name"] = company_name_for(ticker)
        rows.append(with_trade_potential(trade))
    return rows


def read_trades(wb: Any) -> list[dict[str, Any]]:
    return read_trade_analytics(wb, ticker_sectors=sector_map())


def read_setup_rows(
    wb: Any,
    *,
    run_date: Any = None,
    cutoff: Any = None,
    recent_limit: int | None = None,
) -> list[dict[str, Any]]:
    raw_rows = []
    ws = wb["Setup Watchlist"]
    cutoff_time = parse_timestamp(cutoff) if cutoff else None
    for row in data_rows(ws):
        if run_date and row[0] != run_date:
            continue
        if cutoff_time and parse_timestamp(row[0]) > cutoff_time:
            continue
        raw_rows.append(row)
    if recent_limit and len(raw_rows) > recent_limit:
        raw_rows = raw_rows[-recent_limit:]

    rows = []
    for row in raw_rows:
        setup = with_ticker_meta(
            {
                "run_date": row[0],
                "ticker": row[1],
                "setup_type": row[2],
                "score": round(to_float(row[3]), 2),
                "current_price_usd": round(to_float(row[4]), 2),
                "buy_zone_low": round(to_float(row[5]), 2) if row[5] is not None else None,
                "buy_zone_high": round(to_float(row[6]), 2) if row[6] is not None else None,
                "stop_loss": round(to_float(row[7]), 2) if row[7] is not None else None,
                "target_1": round(to_float(row[8]), 2) if row[8] is not None else None,
                "target_2": round(to_float(row[9]), 2) if row[9] is not None else None,
                "risk_reward": round(to_float(row[10]), 2),
                "reason": row[11] or "",
                "action": row[12] or "",
                "feedback": row[13] or "",
                "chart_url": resolve_asset_url(cell(row, 15)),
                "selection_context": cell(row, 16),
                "decision_json": parse_json(cell(row, 17), {}),
            }
        )
        rows.append(with_setup_potential(setup))
    return rows


def read_decision_setup_rows(path: Path | None) -> list[dict[str, Any]]:
    if not path or not path.exists():
        return []

    rows = []
    try:
        with open_decision(path) as stream:
            lines = stream.readlines()
    except OSError:
        return []
    for line in lines:
        try:
            decision = json.loads(line)
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(decision, dict):
            continue
        setup = with_ticker_meta(
            {
                "run_date": decision.get("timestamp"),
                "ticker": decision.get("ticker"),
                "setup_type": decision.get("setup_type") or "No Trade",
                "score": round(to_float(decision.get("setup_score")), 2),
                "current_price_usd": round(to_float(decision.get("price")), 2),
                "buy_zone_low": decision.get("buy_zone_low"),
                "buy_zone_high": decision.get("buy_zone_high"),
                "stop_loss": decision.get("stop_loss"),
                "target_1": decision.get("target_1"),
                "target_2": decision.get("target_2"),
                "risk_reward": round(to_float(decision.get("net_rr")), 2),
                "reason": decision.get("reason") or "",
                "action": decision.get("final_action") or "",
                "feedback": decision.get("reason") or "",
                "chart_url": resolve_asset_url(decision.get("chart_url")),
                "selection_context": decision.get("scan_source") or "",
                "decision_json": decision,
            }
        )
        rows.append(with_setup_potential(setup))
    return rows


def historical_decisions(
    directory: Path, scan: dict[str, Any],
) -> tuple[str, list[dict[str, Any]]]:
    # References can come from a different host. Only serve the named file
    # through the retained .jsonl URL, even when only .jsonl.gz remains.
    name = Path(str(scan.get("decision_jsonl") or "").replace("\\", "/")).name.removesuffix(".gz")
    if not name.endswith(".jsonl"):
        return "", []
    path = resolve_decision(directory / name)
    if path is None:
        return "", []
    rows = read_decision_setup_rows(path)
    matching = [row for row in rows if row.get("run_date") == scan.get("timestamp")]
    # A mixed file cannot be offered as a download for a single historical scan.
    url = f"/agent-results/decisions/{name}" if len(matching) == len(rows) else ""
    return url, matching


def historical_time(value: Any) -> datetime:
    """Tracker timestamps without an offset are UTC. Unknown dates prove no cutoff."""
    try:
        stamp = datetime.fromisoformat(str(value).removesuffix("Z"))
        if stamp.tzinfo is not None:
            stamp = stamp.astimezone(timezone.utc).replace(tzinfo=None)
        return stamp
    except (ValueError, OverflowError):
        return datetime.min


def historical_rows(records: list[dict[str, Any]], cutoff: Any) -> list[dict[str, Any]]:
    end = historical_time(cutoff)
    timed = [(historical_time(row.get("timestamp")), row) for row in records]
    return [row for stamp, row in sorted(timed, key=lambda item: item[0]) if datetime.min < stamp <= end]


def historical_trades(records: list[dict[str, Any]], cutoff: Any) -> list[dict[str, Any]]:
    """Exclude forward returns written back to old rows after an exit."""
    trades = historical_rows(records, cutoff)
    for trade in trades:
        # The workbook has no per-horizon observation timestamps. Keep the
        # original financial event without presenting later returns as known.
        decision = trade.get("decision_json")
        if isinstance(decision, dict):
            decision.pop("outcome_backfill_checked_date", None)
        for horizon in (1, 3, 5, 10):
            key = f"outcome_after_{horizon}d"
            trade[key] = None
            if isinstance(decision, dict):
                decision.pop(key, None)
    return trades


def select_update(updates: list[dict[str, Any]], selected_date: str | None) -> dict[str, Any]:
    if selected_date is None:
        return updates[-1] if updates else {}
    end = parse_selected_date_end(selected_date)
    if end is None:
        return {}
    latest, latest_time = {}, datetime.min
    for update in updates:
        stamp = historical_time(update.get("timestamp"))
        if stamp != datetime.min and latest_time <= stamp <= end:
            latest, latest_time = update, stamp
    return latest


def select_latest_scan_update(updates: list[dict[str, Any]], latest_update: dict[str, Any]) -> dict[str, Any]:
    if not latest_update or latest_update not in updates:
        return {}
    end_index = updates.index(latest_update)
    for update in reversed(updates[: end_index + 1]):
        if not is_monitor_update(update):
            return update
    return {}


def select_latest_monitor_update(updates: list[dict[str, Any]], latest_update: dict[str, Any]) -> dict[str, Any]:
    if not latest_update or latest_update not in updates:
        return {}
    end_index = updates.index(latest_update)
    for update in reversed(updates[: end_index + 1]):
        if is_monitor_update(update):
            return update
    return {}


def is_monitor_update(update: dict[str, Any]) -> bool:
    return str(update.get("run_id") or "").startswith("monitor_")


def filter_records_until(records: list[dict[str, Any]], cutoff: Any, key: str = "timestamp") -> list[dict[str, Any]]:
    if not cutoff:
        return []
    cutoff_time = parse_timestamp(cutoff)
    return [record for record in records if parse_timestamp(record.get(key)) <= cutoff_time]


def available_dates(updates: list[dict[str, Any]]) -> list[str]:
    stamps = (historical_time(update.get("timestamp")) for update in updates)
    return sorted({stamp.date().isoformat() for stamp in stamps if stamp != datetime.min})


def reconstruct_open_positions(
    trades: list[dict[str, Any]],
    setup_rows: list[dict[str, Any]],
    cutoff: Any,
) -> list[dict[str, Any]]:
    positions: dict[str, dict[str, Any]] = {}
    latest_setup = latest_setup_by_ticker(setup_rows, cutoff)

    for trade in trades:
        ticker = str(trade.get("ticker") or "")
        if not ticker:
            continue
        action = str(trade.get("action") or "")
        quantity = to_int(trade.get("quantity"))
        if quantity <= 0:
            continue

        if action == "BUY_SIMULATED":
            entry = to_float(trade.get("entry_price_usd"))
            current = to_float(latest_setup.get(ticker, {}).get("current_price_usd"), entry)
            positions[ticker] = with_ticker_meta(
                {
                    "ticker": ticker,
                    "entry_date": trade.get("timestamp"),
                    "entry_price_usd": round(entry, 2),
                    "current_price_usd": round(current, 2),
                    "quantity": quantity,
                    "stop_loss": round(to_float(trade.get("stop_loss")), 2),
                    "target_1": round(to_float(trade.get("target_1")), 2),
                    "target_2": round(to_float(trade.get("target_2")), 2),
                    "status": "OPEN",
                    "notes": trade.get("reason") or "",
                    "screenshot_url": trade.get("screenshot_url") or "",
                    "chart_url": trade.get("chart_url") or latest_setup.get(ticker, {}).get("chart_url") or "",
                    "selection_context": (
                        trade.get("selection_context")
                        or latest_setup.get(ticker, {}).get("selection_context")
                        or ""
                    ),
                    "decision_json": trade.get("decision_json") or latest_setup.get(ticker, {}).get("decision_json") or {},
                }
            )
            continue

        if action not in {"TAKE_PARTIAL_PROFIT", "TAKE_PROFIT", "EXIT_STOP"} or ticker not in positions:
            continue

        if action == "TAKE_PARTIAL_PROFIT":
            positions[ticker]["quantity"] = max(0, to_int(positions[ticker].get("quantity")) - quantity)
            positions[ticker]["stop_loss"] = positions[ticker]["entry_price_usd"]
            positions[ticker]["notes"] = "Partial profit taken; stop moved to breakeven."
            if positions[ticker]["quantity"] <= 0:
                positions.pop(ticker, None)
            continue

        positions.pop(ticker, None)

    rebuilt = []
    for ticker, position in positions.items():
        setup = latest_setup.get(ticker, {})
        if setup:
            position["current_price_usd"] = setup.get("current_price_usd") or position["current_price_usd"]
            position["chart_url"] = position.get("chart_url") or setup.get("chart_url") or ""
            position["selection_context"] = (
                position.get("selection_context") or setup.get("selection_context") or ""
            )
            position["decision_json"] = position.get("decision_json") or setup.get("decision_json") or {}
        rebuilt.append(with_position_calculations(position))
    return rebuilt


def latest_setup_by_ticker(setup_rows: list[dict[str, Any]], cutoff: Any) -> dict[str, dict[str, Any]]:
    if not cutoff:
        return {}
    cutoff_time = parse_timestamp(cutoff)
    latest: dict[str, dict[str, Any]] = {}
    for row in setup_rows:
        if parse_timestamp(row.get("run_date")) <= cutoff_time:
            latest[str(row.get("ticker") or "")] = row
    return latest


def with_ticker_meta(record: dict[str, Any]) -> dict[str, Any]:
    ticker = str(record.get("ticker") or "").upper()
    record["ticker"] = ticker
    record["sector"] = sector_map().get(ticker, "Unknown")
    record["company_name"] = company_name_for(ticker)
    return record


def sector_map() -> dict[str, str]:
    global _SECTOR_MAP
    if _SECTOR_MAP is None:
        _SECTOR_MAP = base_universe()
    return _SECTOR_MAP


def with_position_calculations(position: dict[str, Any]) -> dict[str, Any]:
    quantity = to_int(position.get("quantity"))
    current = to_float(position.get("current_price_usd"), position.get("entry_price_usd"))
    entry = to_float(position.get("entry_price_usd"), current)
    stop = to_float(position.get("stop_loss"))
    target_1 = to_float(position.get("target_1"))
    target_2 = to_float(position.get("target_2"))

    position["unrealized_pnl_usd"] = round((current - entry) * quantity, 2)
    position["unrealized_pnl_ils"] = position["unrealized_pnl_usd"]
    position["exposure_ils"] = round(current * quantity, 2)
    position["open_risk_ils"] = round(max(0.0, entry - sell_fill(position, "EXIT_STOP", stop)[0]) * quantity, 2)
    position["potential_profit_t1_ils"] = round(max(0.0, target_1 - current) * quantity, 2)
    position["potential_profit_t2_ils"] = round(max(0.0, target_2 - current) * quantity, 2)
    position["potential_profit_plan_ils"] = weighted_target_profit(
        position["potential_profit_t1_ils"],
        position["potential_profit_t2_ils"],
        bool(target_1),
        bool(target_2),
    )
    position["reward_to_risk_plan"] = (
        round(position["potential_profit_plan_ils"] / position["open_risk_ils"], 2)
        if position["open_risk_ils"] > 0
        else 0
    )
    position["progress_to_target_1"] = progress_to_target(current, entry, target_1)
    position["partial_taken"] = "partial profit taken" in str(position.get("notes") or "").lower()
    position["position_attention"] = position_attention_status(position)
    return position


def with_trade_potential(trade: dict[str, Any]) -> dict[str, Any]:
    if trade.get("action") != "BUY_SIMULATED":
        trade["potential_profit_plan_ils"] = 0.0
        return trade

    quantity = to_int(trade.get("quantity"))
    entry = to_float(trade.get("entry_price_usd"))
    target_1 = to_float(trade.get("target_1"))
    target_2 = to_float(trade.get("target_2"))
    t1 = round(max(0.0, target_1 - entry) * quantity, 2)
    t2 = round(max(0.0, target_2 - entry) * quantity, 2)
    trade["potential_profit_t1_ils"] = t1
    trade["potential_profit_t2_ils"] = t2
    trade["potential_profit_plan_ils"] = weighted_target_profit(t1, t2, bool(target_1), bool(target_2))
    trade["reward_to_risk_plan"] = (
        round(trade["potential_profit_plan_ils"] / trade["risk_ils"], 2) if trade["risk_ils"] > 0 else 0
    )
    return trade


def with_setup_potential(setup: dict[str, Any]) -> dict[str, Any]:
    current = to_float(setup.get("current_price_usd"))
    target_1 = to_float(setup.get("target_1"))
    target_2 = to_float(setup.get("target_2"))
    t1 = round(max(0.0, target_1 - current), 2)
    t2 = round(max(0.0, target_2 - current), 2)
    setup["potential_profit_t1_per_share"] = t1
    setup["potential_profit_t2_per_share"] = t2
    setup["potential_profit_plan_per_share"] = weighted_target_profit(t1, t2, bool(target_1), bool(target_2))
    return setup


def weighted_target_profit(t1: float, t2: float, has_t1: bool, has_t2: bool) -> float:
    if has_t1 and has_t2:
        return round((t1 * 0.5) + (t2 * 0.5), 2)
    if has_t1:
        return round(t1, 2)
    if has_t2:
        return round(t2, 2)
    return 0.0


def progress_to_target(current: float, entry: float, target_1: float) -> float:
    if target_1 <= entry:
        return 0.0
    return round(max(0.0, min(100.0, (current - entry) / (target_1 - entry) * 100)), 2)


def build_position_attention(positions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    candidates = []
    rank = {"immediate": 0, "high": 1, "medium": 2, "low": 3}
    for position in positions:
        attention = position.get("position_attention") or position_attention_status(position)
        if attention.get("level") == "low":
            continue
        candidates.append(
            {
                "ticker": position.get("ticker", ""),
                "company_name": position.get("company_name", ""),
                "sector": position.get("sector", ""),
                "current_price_usd": position.get("current_price_usd"),
                "entry_price_usd": position.get("entry_price_usd"),
                "chart_url": position.get("chart_url", ""),
                "attention": attention,
            }
        )
    candidates.sort(
        key=lambda item: (
            rank.get(str((item.get("attention") or {}).get("level") or "low"), 9),
            to_float((item.get("attention") or {}).get("distance_pct"), 999),
            str(item.get("ticker") or ""),
        )
    )
    return candidates[:8]


def build_risk_dashboard(
    positions: list[dict[str, Any]],
    summary: dict[str, Any],
    latest_decisions: list[dict[str, Any]],
) -> dict[str, Any]:
    exposure = to_float(summary.get("exposure_ils"))
    cash = to_float(summary.get("cash_ils"))
    open_risk = to_float(summary.get("open_risk_ils"))
    starting_capital = to_float(summary.get("starting_capital_ils"), 100_000.0)
    latest_decision = latest_decisions[0] if latest_decisions else {}
    market_regime = str(latest_decision.get("market_regime") or "UNKNOWN").upper()
    max_total_exposure = (
        to_float(latest_decision.get("dynamic_exposure_limit"))
        if "dynamic_exposure_limit" in latest_decision
        else market_exposure_limit(market_regime)
    )
    remaining_capacity = max(0.0, max_total_exposure - exposure)
    portfolio_heat_cap = to_float(
        latest_decision.get("portfolio_heat_cap"), starting_capital * 0.025
    )
    remaining_heat_capacity = max(0.0, portfolio_heat_cap - open_risk)

    sector_totals: dict[str, dict[str, Any]] = defaultdict(lambda: {"name": "", "exposure": 0.0, "count": 0})
    factor_totals: dict[str, dict[str, Any]] = defaultdict(lambda: {"name": "", "exposure": 0.0, "count": 0})
    for position in positions:
        position_exposure = to_float(position.get("exposure_ils"))
        sector = str(position.get("sector") or "Unknown")
        sector_totals[sector]["name"] = sector
        sector_totals[sector]["exposure"] += position_exposure
        sector_totals[sector]["count"] += 1

        tags = factor_tags_for_position(position)
        for tag in tags:
            factor_totals[tag]["name"] = tag
            factor_totals[tag]["exposure"] += position_exposure
            factor_totals[tag]["count"] += 1

    return {
        "market_regime": market_regime,
        "cash": round(cash, 2),
        "total_exposure": round(exposure, 2),
        "max_total_exposure": round(max_total_exposure, 2),
        "remaining_exposure_capacity": round(remaining_capacity, 2),
        "remaining_new_trade_budget": round(max(0.0, min(cash, remaining_capacity)), 2),
        "open_risk": round(open_risk, 2),
        "open_risk_pct": round(open_risk / starting_capital * 100, 2) if starting_capital else 0.0,
        "portfolio_heat_cap": round(portfolio_heat_cap, 2),
        "remaining_heat_capacity": round(remaining_heat_capacity, 2),
        "dynamic_exposure_enabled": bool(latest_decision.get("dynamic_exposure_enabled")),
        "market_regime_risk_points": latest_decision.get("market_regime_risk_points"),
        "sector_exposure": exposure_rows(sector_totals, exposure),
        "factor_exposure": exposure_rows(factor_totals, exposure),
    }


def market_exposure_limit(market_regime: str) -> float:
    if market_regime == "BULL":
        return 40_000.0
    if market_regime == "NEUTRAL":
        return 20_000.0
    if market_regime == "BEAR":
        return 0.0
    return 20_000.0


def factor_tags_for_position(position: dict[str, Any]) -> list[str]:
    decision = position.get("decision_json") if isinstance(position.get("decision_json"), dict) else {}
    raw_tags = decision.get("factor_tags") if isinstance(decision, dict) else []
    tags = [str(tag).strip() for tag in raw_tags or [] if str(tag).strip()]
    if tags:
        return tags
    sector = str(position.get("sector") or "").strip()
    return [sector] if sector else ["Unclassified"]


def exposure_rows(groups: dict[str, dict[str, Any]], total_exposure: float) -> list[dict[str, Any]]:
    rows = []
    for item in groups.values():
        exposure = to_float(item.get("exposure"))
        rows.append(
            {
                "name": item.get("name") or "Unknown",
                "exposure": round(exposure, 2),
                "pct_of_exposure": round(exposure / total_exposure * 100, 2) if total_exposure else 0.0,
                "count": to_int(item.get("count")),
            }
        )
    rows.sort(key=lambda row: (to_float(row.get("exposure")), str(row.get("name") or "")), reverse=True)
    return rows


def build_position_timeline(positions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    timelines = []
    for position in positions:
        current = to_float(position.get("current_price_usd"), position.get("entry_price_usd"))
        entry = to_float(position.get("entry_price_usd"), current)
        stop = to_float(position.get("stop_loss"))
        target_1 = to_float(position.get("target_1"))
        target_2 = to_float(position.get("target_2"))
        partial_taken = bool(position.get("partial_taken")) or "partial profit taken" in str(position.get("notes") or "").lower()
        breakeven_stop = entry > 0 and stop > 0 and abs(stop - entry) / entry <= 0.001
        next_attention = position.get("position_attention") or position_attention_status(position)

        steps = [
            {
                "label": "Entry",
                "level": round(entry, 2),
                "status": "complete",
                "detail": f"Opened {position.get('entry_date') or ''}".strip(),
            },
            {
                "label": "TP1 partial",
                "level": round(target_1, 2) if target_1 else None,
                "status": "complete" if partial_taken else "active" if next_attention.get("event") == "TAKE_PARTIAL_PROFIT" else "pending",
                "detail": "Take partial profit on 50% and reduce risk.",
            },
            {
                "label": "Stop to entry",
                "level": round(entry, 2) if entry else None,
                "status": "complete" if breakeven_stop else "active" if partial_taken else "pending",
                "detail": "After TP1, remaining stop should be protected at entry.",
            },
            {
                "label": "Current",
                "level": round(current, 2) if current else None,
                "status": "active",
                "detail": (next_attention.get("reason") or "Live/current tracker price."),
            },
            {
                "label": "TP2 / SL",
                "level": round(target_2, 2) if target_2 else None,
                "status": "pending",
                "detail": f"Stop {round(stop, 2) if stop else 'N/A'} / Target 2 {round(target_2, 2) if target_2 else 'N/A'}",
            },
        ]
        timelines.append(
            {
                "ticker": position.get("ticker", ""),
                "company_name": position.get("company_name", ""),
                "sector": position.get("sector", ""),
                "entry_price_usd": round(entry, 2),
                "current_price_usd": round(current, 2),
                "stop_loss": round(stop, 2) if stop else None,
                "target_1": round(target_1, 2) if target_1 else None,
                "target_2": round(target_2, 2) if target_2 else None,
                "partial_taken": partial_taken,
                "breakeven_stop": breakeven_stop,
                "chart_url": position.get("chart_url", ""),
                "steps": steps,
            }
        )
    return timelines


def position_attention_status(position: dict[str, Any]) -> dict[str, Any]:
    current = to_float(position.get("current_price_usd"), position.get("entry_price_usd"))
    entry = to_float(position.get("entry_price_usd"), current)
    stop = to_float(position.get("stop_loss"))
    target_1 = to_float(position.get("target_1"))
    target_2 = to_float(position.get("target_2"))
    partial_taken = "partial profit taken" in str(position.get("notes") or "").lower()

    if current <= 0:
        return {
            "level": "low",
            "event": "NO_PRICE",
            "label": "No live price",
            "distance_pct": None,
            "threshold": None,
            "reason": "Current price is unavailable.",
        }

    candidates: list[dict[str, Any]] = []
    if stop > 0:
        stop_label = "Breakeven stop" if entry > 0 and abs(stop - entry) / entry <= 0.001 else "Stop loss"
        if current <= stop:
            return attention_payload("immediate", "EXIT_STOP", stop_label, current, stop, "below")
        candidates.append(attention_payload("", "EXIT_STOP", stop_label, current, stop, "below"))

    if target_2 > 0:
        if current >= target_2:
            return attention_payload("immediate", "TAKE_PROFIT", "Target 2", current, target_2, "above")
        candidates.append(attention_payload("", "TAKE_PROFIT", "Target 2", current, target_2, "above"))

    if target_1 > 0 and not partial_taken:
        if current >= target_1:
            return attention_payload("immediate", "TAKE_PARTIAL_PROFIT", "Target 1", current, target_1, "above")
        candidates.append(attention_payload("", "TAKE_PARTIAL_PROFIT", "Target 1", current, target_1, "above"))

    if not candidates:
        return {
            "level": "low",
            "event": "NO_TARGETS",
            "label": "No active target",
            "distance_pct": None,
            "threshold": None,
            "reason": "No stop/target levels are available.",
        }

    nearest = min(candidates, key=lambda item: to_float(item.get("distance_pct"), 999))
    distance = to_float(nearest.get("distance_pct"), 999)
    if distance <= 0.5:
        nearest["level"] = "high"
    elif distance <= 2.0:
        nearest["level"] = "medium"
    else:
        nearest["level"] = "low"
    return nearest


def attention_payload(
    level: str,
    event: str,
    label: str,
    current: float,
    threshold: float,
    direction: str,
) -> dict[str, Any]:
    distance_pct = abs(current - threshold) / current * 100 if current else None
    if level == "immediate":
        reason = f"{label} is already touched or crossed."
    elif direction == "above":
        reason = f"{label} is {round(distance_pct or 0, 2)}% above current price."
    else:
        reason = f"{label} is {round(distance_pct or 0, 2)}% below current price."
    return {
        "level": level,
        "event": event,
        "label": label,
        "distance_pct": round(distance_pct, 2) if distance_pct is not None else None,
        "threshold": round(threshold, 2),
        "reason": reason,
    }


def compute_cash(trades: list[dict[str, Any]], starting_capital: float) -> float:
    cash = starting_capital
    for trade in trades:
        cash -= to_float(trade.get("cash_out_ils"))
        cash += to_float(trade.get("cash_in_ils"))
    return round(cash, 2)


def compute_realized_pnl(trades: list[dict[str, Any]]) -> dict[str, Any]:
    lots: dict[str, deque[dict[str, float]]] = defaultdict(deque)
    closed = []
    annotated = []
    total = 0.0
    wins = 0
    losses = 0

    for trade in trades:
        annotated_trade = dict(trade)
        ticker = str(trade.get("ticker") or "")
        quantity = to_int(trade.get("quantity"))
        action = str(trade.get("action") or "")
        if quantity <= 0 or not ticker:
            annotated.append(annotated_trade)
            continue

        if action == "BUY_SIMULATED":
            cost = to_float(trade.get("cash_out_ils"), trade.get("buy_value_ils"))
            lots[ticker].append(
                {
                    "quantity": quantity,
                    "unit_cost": cost / quantity if quantity else 0,
                    "entry_price": to_float(trade.get("entry_price_usd"), trade.get("price_usd")),
                    "stop_loss": to_float(trade.get("stop_loss")),
                }
            )
            annotated.append(annotated_trade)
            continue

        if action not in {"TAKE_PARTIAL_PROFIT", "TAKE_PROFIT", "EXIT_STOP"}:
            annotated.append(annotated_trade)
            continue

        remaining = quantity
        cost_basis = 0.0
        entry_value = 0.0
        stop_value = 0.0
        while remaining > 0 and lots[ticker]:
            lot = lots[ticker][0]
            used = min(remaining, int(lot["quantity"]))
            cost_basis += used * lot["unit_cost"]
            entry_value += used * lot.get("entry_price", 0)
            stop_value += used * lot.get("stop_loss", 0)
            lot["quantity"] -= used
            remaining -= used
            if lot["quantity"] <= 0:
                lots[ticker].popleft()

        matched_quantity = quantity - remaining
        cash_in = to_float(trade.get("cash_in_ils"), trade.get("sell_value_ils"))
        exit_price = to_float(trade.get("exit_price_usd"), trade.get("price_usd"))
        avg_entry = entry_value / matched_quantity if matched_quantity else to_float(trade.get("entry_price_usd"))
        avg_stop = stop_value / matched_quantity if matched_quantity else to_float(trade.get("stop_loss"))
        if cost_basis <= 0 and avg_entry and exit_price:
            cost_basis = avg_entry * quantity * to_float(trade.get("usd_ils"), 1.0)
        pnl = round(cash_in - cost_basis, 2)
        pnl_pct = round(pnl / cost_basis * 100, 2) if cost_basis else 0
        r_multiple = to_float(trade.get("r_multiple"))
        if not r_multiple and avg_entry > avg_stop > 0 and exit_price:
            r_multiple = round((exit_price - avg_entry) / (avg_entry - avg_stop), 4)
        annotated_trade.update(
            {
                "entry_price_usd": round(avg_entry, 2) if avg_entry else trade.get("entry_price_usd"),
                "price_usd": round(exit_price, 2) if exit_price else trade.get("price_usd"),
                "cost_basis_ils": round(cost_basis, 2),
                "pnl_ils": pnl,
                "pnl_pct": pnl_pct,
                "r_multiple": r_multiple,
            }
        )
        total += pnl
        wins += 1 if pnl > 0 else 0
        losses += 1 if pnl < 0 else 0
        closed.append(annotated_trade)
        annotated.append(annotated_trade)

    breakeven = len(closed) - wins - losses
    return {"total": total, "closed": closed, "wins": wins, "losses": losses, "breakeven": breakeven, "trades": annotated}


def compute_full_trade_performance(trades: list[dict[str, Any]]) -> dict[str, Any]:
    lots: dict[str, deque[dict[str, Any]]] = defaultdict(deque)
    closed: list[dict[str, Any]] = []
    wins = 0
    losses = 0
    breakeven = 0
    total_pnl = 0.0

    for trade in trades:
        ticker = str(trade.get("ticker") or "").upper().strip()
        action = str(trade.get("action") or "")
        quantity = to_int(trade.get("quantity"))
        if not ticker or quantity <= 0:
            continue

        if action == "BUY_SIMULATED":
            cash_out = to_float(trade.get("cash_out_ils"), trade.get("buy_value_ils"))
            entry_price = to_float(trade.get("entry_price_usd"), trade.get("price_usd"))
            usd_ils = to_float(trade.get("usd_ils"), 1.0)
            stop = to_float(trade.get("stop_loss"))
            decision = trade.get("decision_json") if isinstance(trade.get("decision_json"), dict) else {}
            risk_per_share = max(0.0, entry_price - sell_fill(trade, "EXIT_STOP", stop)[0]) * usd_ils
            lot = {
                "trade_id": trade_identity(trade),
                "ticker": ticker,
                "entry_timestamp": trade.get("timestamp"),
                "entry_price_usd": entry_price,
                "stop_loss": stop,
                "strategy_version": decision.get("strategy_version", "legacy"),
                "execution_model_version": decision.get("execution_model_version", "legacy"),
                "decision_policy_version": decision.get("decision_policy_version", "LEGACY_UNRECORDED"),
                "decision_policy_fingerprint": decision.get("decision_policy_fingerprint", "LEGACY_UNRECORDED"),
                "score_definition_version": decision.get("score_definition_version", "LEGACY_UNRECORDED"),
                "modeled_costs": to_float(decision.get("entry_cost_per_share")) * quantity * usd_ils,
                "initial_quantity": quantity,
                "remaining_quantity": quantity,
                "unit_cost_ils": cash_out / quantity if quantity else 0.0,
                "cost_basis_ils": cash_out,
                "initial_risk_ils": risk_per_share * quantity,
                "realized_pnl_ils": 0.0,
                "cash_in_ils": 0.0,
                "exit_events": [],
                "setup_type": trade.get("setup_type") or decision.get("setup_type", ""),
                "setup_score_bucket": trade.get("setup_score_bucket") or decision.get("setup_score_bucket", ""),
                "setup_score": decision.get("setup_score"),
                "market_regime": decision.get("market_regime", ""),
                "sector_regime": decision.get("sector_regime", ""),
                "sector": trade.get("sector") or decision.get("sector", ""),
                "net_rr_1": decision.get("net_rr_1"),
                "net_rr_2": decision.get("net_rr_2"),
                "weighted_net_rr": decision.get("weighted_net_rr") or decision.get("net_rr"),
                "entry_confirmation_status": decision.get("entry_confirmation_status")
                or decision.get("confirmation_status"),
                "mfe": decision.get("mfe"),
                "mae": decision.get("mae"),
                "mfe_r": decision.get("mfe_r"),
                "mae_r": decision.get("mae_r"),
            }
            lots[ticker].append(lot)
            continue

        if action not in {"TAKE_PARTIAL_PROFIT", "TAKE_PROFIT", "EXIT_STOP"}:
            continue

        remaining = quantity
        cash_in = to_float(trade.get("cash_in_ils"), trade.get("sell_value_ils"))
        exit_price = to_float(trade.get("exit_price_usd"), trade.get("price_usd"))
        timestamp = trade.get("timestamp")
        while remaining > 0 and lots[ticker]:
            lot = lots[ticker][0]
            used = min(remaining, to_int(lot.get("remaining_quantity")))
            if used <= 0:
                lots[ticker].popleft()
                continue
            ratio = used / quantity if quantity else 0.0
            allocated_cash_in = cash_in * ratio if cash_in else exit_price * used * to_float(trade.get("usd_ils"), 1.0)
            cost_basis = used * to_float(lot.get("unit_cost_ils"))
            pnl = round(allocated_cash_in - cost_basis, 2)
            lot["realized_pnl_ils"] = round(to_float(lot.get("realized_pnl_ils")) + pnl, 2)
            lot["cash_in_ils"] = round(to_float(lot.get("cash_in_ils")) + allocated_cash_in, 2)
            lot["remaining_quantity"] = to_int(lot.get("remaining_quantity")) - used
            lot["exit_events"].append(
                {
                    "timestamp": timestamp,
                    "action": action,
                    "quantity": used,
                    "price_usd": round(exit_price, 2) if exit_price else None,
                    "pnl_ils": pnl,
                }
            )
            exit_decision = trade.get("decision_json") if isinstance(trade.get("decision_json"), dict) else {}
            lot["modeled_costs"] += to_float(exit_decision.get("exit_cost_per_share")) * used * to_float(trade.get("usd_ils"), 1.0)
            for metric in ("mfe", "mae", "mfe_r", "mae_r"):
                if exit_decision.get(metric) not in (None, ""):
                    lot[metric] = exit_decision.get(metric)
            remaining -= used

            if to_int(lot.get("remaining_quantity")) <= 0:
                completed = completed_full_trade(lot, timestamp)
                closed.append(completed)
                total_pnl = round(total_pnl + to_float(completed.get("pnl_ils")), 2)
                if to_float(completed.get("pnl_ils")) > 0:
                    wins += 1
                elif to_float(completed.get("pnl_ils")) < 0:
                    losses += 1
                else:
                    breakeven += 1
                lots[ticker].popleft()

    open_lots = [lot for ticker_lots in lots.values() for lot in ticker_lots if to_int(lot.get("remaining_quantity")) > 0]
    open_lot_partial_realized_pnl = round(
        sum(to_float(lot.get("realized_pnl_ils")) for lot in open_lots),
        2,
    )
    all_lifecycle_realized_pnl = round(total_pnl + open_lot_partial_realized_pnl, 2)
    cohorts = {}
    for lot in [*closed, *open_lots]:
        key = lot.get("strategy_version", "legacy")
        cohort = cohorts.setdefault(key, {"closed_count": 0, "open_count": 0,
                                         "closed_pnl": 0.0, "modeled_costs": 0.0})
        cohort["modeled_costs"] += to_float(lot.get("modeled_costs"))
        if "exit_timestamp" in lot:
            cohort["closed_count"] += 1
            cohort["closed_pnl"] += to_float(lot.get("pnl_ils"))
        else:
            cohort["open_count"] += 1
    for cohort in cohorts.values():
        cohort["closed_pnl"] = round(cohort["closed_pnl"], 2)
        cohort["modeled_costs"] = round(cohort["modeled_costs"], 2)
    closed_count = len(closed)
    return {
        "strategy_cohorts": cohorts,
        "closed_count": closed_count,
        "open_count": len(open_lots),
        "wins": wins,
        "losses": losses,
        "breakeven": breakeven,
        "win_rate": round(wins / closed_count * 100, 2) if closed_count else 0,
        # Compatibility: total_pnl_ils continues to mean fully closed trade PnL.
        "total_pnl_ils": total_pnl,
        "closed_trade_realized_pnl_ils": total_pnl,
        "open_lot_partial_realized_pnl_ils": open_lot_partial_realized_pnl,
        "all_lifecycle_realized_pnl_ils": all_lifecycle_realized_pnl,
        "closed": closed,
    }


def trade_identity(trade: dict[str, Any]) -> str:
    explicit = str(trade.get("trade_id") or "").strip()
    if explicit:
        return explicit
    return "|".join(
        [
            str(trade.get("ticker") or "").upper(),
            str(trade.get("timestamp") or ""),
            str(trade.get("entry_price_usd") or trade.get("price_usd") or ""),
            str(trade.get("quantity") or ""),
        ]
    )


def completed_full_trade(lot: dict[str, Any], exit_timestamp: Any) -> dict[str, Any]:
    pnl = round(to_float(lot.get("realized_pnl_ils")), 2)
    cost_basis = to_float(lot.get("cost_basis_ils"))
    initial_risk = to_float(lot.get("initial_risk_ils"))
    exit_events = list(lot.get("exit_events") or [])
    return {
        "strategy_version": lot.get("strategy_version", "legacy"),
        "execution_model_version": lot.get("execution_model_version", "legacy"),
        "decision_policy_version": lot.get("decision_policy_version", "LEGACY_UNRECORDED"),
        "decision_policy_fingerprint": lot.get("decision_policy_fingerprint", "LEGACY_UNRECORDED"),
        "score_definition_version": lot.get("score_definition_version", "LEGACY_UNRECORDED"),
        "modeled_costs": round(to_float(lot.get("modeled_costs")), 2),
        "trade_id": lot.get("trade_id", ""),
        "ticker": lot.get("ticker", ""),
        "entry_timestamp": lot.get("entry_timestamp"),
        "exit_timestamp": exit_timestamp,
        "entry_price_usd": round(to_float(lot.get("entry_price_usd")), 2),
        "stop_loss": round(to_float(lot.get("stop_loss")), 2),
        "initial_quantity": to_int(lot.get("initial_quantity")),
        "pnl_ils": pnl,
        "pnl_pct": round(pnl / cost_basis * 100, 2) if cost_basis else 0,
        "r_multiple": round(pnl / initial_risk, 4) if initial_risk else None,
        "result": "WIN" if pnl > 0 else "LOSS" if pnl < 0 else "BREAKEVEN",
        "exit_count": len(exit_events),
        "exit_actions": [str(event.get("action") or "") for event in exit_events],
        "exit_events": exit_events,
        "setup_type": lot.get("setup_type", ""),
        "setup_score": lot.get("setup_score"),
        "setup_score_bucket": lot.get("setup_score_bucket", ""),
        "sector": lot.get("sector", ""),
        "market_regime": lot.get("market_regime", ""),
        "sector_regime": lot.get("sector_regime", ""),
        "net_rr_1": lot.get("net_rr_1"),
        "net_rr_2": lot.get("net_rr_2"),
        "weighted_net_rr": lot.get("weighted_net_rr"),
        "entry_confirmation_status": lot.get("entry_confirmation_status"),
        "mfe": lot.get("mfe"),
        "mae": lot.get("mae"),
        "mfe_r": lot.get("mfe_r"),
        "mae_r": lot.get("mae_r"),
    }


def build_score_calibration(closed_trades: list[dict[str, Any]]) -> list[dict[str, Any]]:
    buckets = [
        ("0.30-0.40", 0.30, 0.40),
        ("0.40-0.50", 0.40, 0.50),
        ("0.50-0.60", 0.50, 0.60),
        ("0.60-0.70", 0.60, 0.70),
        ("0.70+", 0.70, 9.99),
    ]
    stats: dict[str, dict[str, Any]] = {
        label: {"bucket": label, "trades": 0, "wins": 0, "losses": 0, "pnl_ils": 0.0}
        for label, _, _ in buckets
    }
    for trade in closed_trades:
        decision = trade.get("decision_json") or {}
        score = to_float(decision.get("setup_score"), trade.get("score"))
        label = next((name for name, low, high in buckets if low <= score < high), "0.30-0.40")
        pnl = to_float(trade.get("pnl_ils"))
        stats[label]["trades"] += 1
        stats[label]["wins"] += 1 if pnl > 0 else 0
        stats[label]["losses"] += 1 if pnl < 0 else 0
        stats[label]["pnl_ils"] += pnl

    rows = []
    for label, _, _ in buckets:
        item = stats[label]
        trades = item["trades"]
        rows.append(
            {
                **item,
                "pnl_ils": round(item["pnl_ils"], 2),
                "win_rate": round(item["wins"] / trades * 100, 2) if trades else 0,
                "avg_pnl_ils": round(item["pnl_ils"] / trades, 2) if trades else 0,
            }
        )
    return rows


def build_equity_curve(updates: list[dict[str, Any]], starting_capital: float) -> list[dict[str, Any]]:
    curve = [{"timestamp": "Start", "equity_ils": round(starting_capital, 2), "pnl_ils": 0.0}]
    for update in updates:
        equity = to_float(update.get("cash_ils")) + to_float(update.get("exposure_ils"))
        curve.append(
            {
                "timestamp": update.get("timestamp"),
                "equity_ils": round(equity, 2),
                "pnl_ils": round(equity - starting_capital, 2),
            }
        )
    return curve


def cell(row: tuple[Any, ...], index: int, default: Any = "") -> Any:
    if index >= len(row):
        return default
    value = row[index]
    return default if value is None else value


def parse_json(value: Any, default: Any) -> Any:
    if not value:
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(str(value))
    except (TypeError, ValueError, json.JSONDecodeError):
        return default


def trim_text(value: str, max_chars: int) -> str:
    if len(value) <= max_chars:
        return value
    return value[:max_chars].rstrip() + "\n\n[Summary trimmed for dashboard load speed.]"


def data_rows(ws: Any) -> list[tuple[Any, ...]]:
    rows = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        if any(value is not None for value in row):
            rows.append(row)
    return rows


def parse_selected_date_end(value: str | None) -> datetime | None:
    if not value or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return None
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return None
    return datetime.combine(parsed, time.max)


def parse_timestamp(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if not value:
        return datetime.min
    text = str(value).strip()
    if not text:
        return datetime.min
    normalized = text.replace("Z", "").replace(" ", "T")
    try:
        return datetime.fromisoformat(normalized).replace(tzinfo=None)
    except ValueError:
        try:
            return datetime.strptime(text[:19], "%Y-%m-%dT%H:%M:%S")
        except ValueError:
            return datetime.min


def resolve_latest_file(directory: Path, suffix: str) -> Path | None:
    if not directory.exists():
        return None
    files = sorted(
        [path for path in directory.iterdir() if path.is_file() and path.suffix.lower() == suffix],
        key=lambda path: path.stat().st_mtime,
    )
    return files[-1] if files else None


def resolve_record_file(value: Any, directory: Path, suffix: str) -> Path | None:
    if not value:
        return None
    text = str(value).replace("\\", "/")
    path = Path(text)
    if path.exists() and path.suffix.lower() == suffix:
        return path
    candidate = directory / path.name
    if suffix == ".jsonl" and candidate.suffix.lower() == suffix:
        return resolve_decision(candidate)
    if candidate.exists() and candidate.suffix.lower() == suffix:
        return candidate
    return None


def resolve_asset_url(value: Any) -> str:
    if not value:
        return ""
    text = str(value).replace("\\", "/")
    marker = "agent_results/"
    if marker in text:
        return "/agent-results/" + text.split(marker, 1)[1]
    return text


def split_tickers(value: Any) -> list[str]:
    return [ticker for ticker in str(value or "").replace(",", " ").split() if ticker]


def to_float(value: Any, default: Any = 0.0) -> float:
    try:
        if value is None or value == "":
            return float(default or 0.0)
        return float(value)
    except (TypeError, ValueError):
        return float(default or 0.0)


def to_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or value == "":
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default

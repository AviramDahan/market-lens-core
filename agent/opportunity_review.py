"""Read-only historical WATCH, coverage, regime and risk diagnostics.

Run python -m agent.opportunity_review agent_results/decisions 202612
with optional timezone-aware --as-of timestamp. Follow-up quotes can come
from next month, but cohort signals cannot. No inferred fills or P&L.
"""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta
import json
import math
from pathlib import Path
import statistics
from zoneinfo import ZoneInfo

from app.decision_history import decision_files, open_decision
from app.trading_clock import session_bounds

NY = ZoneInfo("America/New_York")
HORIZONS = (1, 3, 5, 10)
RISK_FIELDS = ("gross_rr_decision", "gross_rr_1", "gross_rr_2", "net_rr_1", "net_rr_2",
               "gross_risk_per_share", "net_risk_per_share", "estimated_spread",
               "estimated_fees", "estimated_slippage", "target_1_atr_distance",
               "target_2_atr_distance", "previous_resistance")
WATCH_FIELDS = (*RISK_FIELDS, "weighted_net_rr", "net_rr", "minimum_net_rr_required",
                "base_minimum_net_rr_required", "price", "stop_loss", "target_1", "target_2",
                "target_feasibility_status", "market_structure_status", "entry_gate_blockers",
                "market_regime", "sector_regime", "ticker", "setup_type")


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def positive(value):
    return number(value) and value > 0


def aware_timestamp(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("Timezone-aware timestamp required")
    return stamp.astimezone(NY)


def metric(values):
    known = [v for v in values if number(v)]
    return {"known": len(known), "missing": len(values) - len(known),
            "median": round(statistics.median(known), 4) if known else None}


def rr_value(row):
    value = row.get("weighted_net_rr")
    return value if number(value) else row.get("net_rr")


def compare_floor(rows, floor):
    known = [(rr_value(r), r[floor]) for r in rows if number(rr_value(r)) and positive(r.get(floor))]
    return {"known": len(known), "missing": len(rows) - len(known),
            "below": sum(rr < threshold for rr, threshold in known),
            "at_or_above": sum(rr >= threshold for rr, threshold in known)}


def labels(rows, field):
    return dict(Counter(str(r.get(field) or "unknown") for r in rows))


def risk_summary(rows):
    metrics = {name: metric([r.get(name) for r in rows]) for name in RISK_FIELDS}
    metrics["weighted_net_rr"] = metric([rr_value(r) for r in rows])
    metrics["gross_minus_net_rr"] = metric([
        r["gross_rr_decision"] - rr_value(r) if number(r.get("gross_rr_decision"))
        and number(rr_value(r)) else None for r in rows
    ])
    for name, end, beginning in (("stop_distance_pct", "price", "stop_loss"),
                                 ("target_1_distance_pct", "target_1", "price"),
                                 ("target_2_distance_pct", "target_2", "price")):
        metrics[name] = metric([
            100 * (r[end] - r[beginning]) / r["price"]
            if positive(r.get("price")) and positive(r.get(end)) and positive(r.get(beginning))
            else None for r in rows
        ])
    comparable = [(r["gross_rr_decision"], rr_value(r), r["minimum_net_rr_required"])
                  for r in rows if number(r.get("gross_rr_decision")) and number(rr_value(r))
                  and positive(r.get("minimum_net_rr_required"))]
    return {"records": len(rows), "metrics": metrics,
            "effective_weighted_floor": compare_floor(rows, "minimum_net_rr_required"),
            "base_weighted_floor": compare_floor(rows, "base_minimum_net_rr_required"),
            "gross_net_floor_comparison": {"known": len(comparable),
                "missing": len(rows) - len(comparable),
                "gross_meets_but_net_below": sum(gross >= floor > net for gross, net, floor in comparable)},
            "target_status": labels(rows, "target_feasibility_status"),
            "structure_status": labels(rows, "market_structure_status")}


def gate_summary(rows):
    blockers = Counter()
    missing = empty = explicit_bear = 0
    for row in rows:
        raw = row.get("entry_gate_blockers")
        if not isinstance(raw, list) or not all(isinstance(v, str) for v in raw):
            missing += 1
            continue
        unique = set(v for v in raw if v.strip())
        empty += not unique
        blockers.update(unique)
        explicit_bear += any("bear market regime blocks" in v.casefold() for v in unique)
    return {"records": len(rows), "missing_blocker_evidence": missing, "empty_blocker_lists": empty,
            "explicit_bear_blocker": explicit_bear, "blocker_counts_nonexclusive": dict(blockers),
            "market_regimes": labels(rows, "market_regime"), "sector_regimes": labels(rows, "sector_regime")}


def benchmark_summary(daily):
    """One saved representative per NY session, not per repeated ticker.

    Correlation of *score contributions* is descriptive, not return correlation.
    Only currently completed-session evidence is counted.
    """
    rows = [row for _, row in daily.values()]
    def contribution(row, label):
        items = row.get("market_regime_indicators")
        indicator = items.get(label) if isinstance(items, dict) else None
        if not isinstance(indicator, dict) or indicator.get("regime_data_source") != "CURRENT_COMPLETED_SESSION":
            return None
        return indicator.get("risk_point_contribution")
    paired = [(contribution(r, "SPY"), contribution(r, "QQQ"))
              for r in rows if r.get("market_regime_data_status") == "HEALTHY"]
    paired = [(a, b) for a, b in paired if number(a) and number(b)]
    corr = None
    if len(paired) >= 2:
        a, b = zip(*paired)
        if len(set(a)) > 1 and len(set(b)) > 1:
            corr = round(statistics.correlation(a, b), 4)
    return {"sessions": len(rows), "basis": "Last saved cohort decision per regular NY session",
            "regimes": labels(rows, "market_regime"), "data_status": labels(rows, "market_regime_data_status"),
            "regime_score": metric([r.get("market_regime_score") for r in rows]),
            "current_contributions": {name: metric([contribution(r, name) for r in rows])
                         for name in ("SPY", "QQQ", "IWM", "VIX", "US10Y", "DXY")},
            "spy_qqq_healthy_current_pairs": len(paired), "spy_qqq_contribution_correlation": corr}


def next_sessions(day):
    result = []
    while len(result) < max(HORIZONS):
        day += timedelta(days=1)
        if session_bounds(day) is not None:
            result.append(day)
    return result


def returns_summary(returns, missing_quote, immature):
    return {"measured": len(returns), "missing_quote": missing_quote, "immature": immature,
            "mean_pct": round(statistics.mean(returns), 3) if returns else None,
            "median_pct": round(statistics.median(returns), 3) if returns else None,
            "positive_pct": round(100 * sum(r > 0 for r in returns) / len(returns), 2) if returns else None}


def review(records, *, cohort_month=None, as_of=None):
    if cohort_month:
        datetime.strptime(cohort_month, "%Y%m")
    if as_of is not None:
        as_of = aware_timestamp(as_of.isoformat() if isinstance(as_of, datetime) else as_of)
    sessions = defaultdict(dict)
    ranges = defaultdict(dict)
    signals, unique_watch, daily_benchmarks = {}, {}, {}
    watch_rows = []
    cohort_tickers = defaultdict(set)
    ticker_observations = Counter()
    cohort_observations = 0
    excluded = Counter()
    latest = None
    for row in records:
        if not isinstance(row, dict) or row.get("market_session_phase") != "REGULAR":
            excluded["non_regular_or_unknown"] += 1
            continue
        try:
            ts = aware_timestamp(row["market_session_timestamp"])
        except (ValueError, KeyError, TypeError):
            excluded["invalid_session_timestamp"] += 1
            continue
        bounds = session_bounds(ts.date())
        if not bounds or not bounds[0] <= ts < bounds[1]:
            excluded["outside_exchange_regular_session"] += 1
            continue
        if as_of and ts > as_of:
            excluded["after_as_of"] += 1
            continue
        latest = max(latest, ts) if latest else ts
        prices = sessions[ts.date()]
        cohort = not cohort_month or ts.strftime("%Y%m") == cohort_month
        ticker, price = row.get("ticker"), row.get("price")
        ticker = ticker.strip().upper() if isinstance(ticker, str) else ""
        setup = row.get("setup_type")
        setup = setup.strip() if isinstance(setup, str) else ""
        is_watch = row.get("final_action") == "WATCH"
        key = ts.date(), ticker, setup
        evidence = {name: row.get(name) for name in WATCH_FIELDS} if cohort and is_watch else None
        if cohort:
            cohort_observations += 1
            seen = cohort_tickers[ts.date()]
            if ticker:
                seen.add(ticker)
                ticker_observations[ticker] += 1
            previous = daily_benchmarks.get(ts.date())
            if previous is None or ts > previous[0]:
                daily_benchmarks[ts.date()] = (ts, row)
            if is_watch:
                watch_rows.append(evidence)
                if ticker and setup and (key not in unique_watch or ts < unique_watch[key][0]):
                    unique_watch[key] = (ts, evidence)
        if not ticker or not positive(price):
            excluded["invalid_quote"] += 1
            continue
        if ticker not in prices or prices[ticker][0] < ts:
            prices[ticker] = (ts, price)
        low, high = ranges[ts.date()].get(ticker, (price, price))
        ranges[ts.date()][ticker] = min(low, price), max(high, price)
        if not cohort or not is_watch:
            continue
        if row.get("entry_confirmation_passed") is not True:
            excluded["watch_confirmation_missing_or_failed"] += 1
            continue
        low, high = row.get("buy_zone_low"), row.get("buy_zone_high")
        if not positive(low) or not positive(high) or not setup or low > high:
            excluded["missing_or_invalid_setup"] += 1
            continue
        if not low <= price <= high:
            excluded["watch_price_outside_zone"] += 1
            continue
        if key not in signals or signals[key][0] > ts:
            signals[key] = (ts, price, evidence)
    days = sorted(sessions)
    indexes = {day: i for i, day in enumerate(days)}
    as_of = as_of or latest
    schedule = {day: next_sessions(day) for day in {key[0] for key in signals}}

    def summarize(keys):
        selected = [signals[k][2] for k in keys]
        rr = [rr_value(r) for r in selected]
        known = [v for v in rr if number(v)]
        result = {"signals": len(keys), "tickers": len({k[1] for k in keys}),
                  "rr_missing": len(rr) - len(known), "net_rr_at_least_2": sum(v >= 2 for v in known),
                  "effective_weighted_floor": compare_floor(selected, "minimum_net_rr_required"),
                  "base_weighted_floor": compare_floor(selected, "base_minimum_net_rr_required")}
        for horizon in HORIZONS:
            observed_returns, scheduled_returns, highs, lows = [], [], [], []
            obs_immature = obs_missing = immature = missing_day = missing_quote = 0
            path_partial = path_empty = path_complete = 0
            for key in keys:
                entry = signals[key][1]
                index = indexes[key[0]] + horizon
                if index >= len(days):
                    obs_immature += 1
                elif key[1] not in sessions[days[index]]:
                    obs_missing += 1
                else:
                    observed_returns.append(100 * (sessions[days[index]][key[1]][1] / entry - 1))
                interval = schedule[key[0]][:horizon]
                due = interval[-1]
                if as_of is None or session_bounds(due)[1] > as_of:
                    immature += 1
                    continue
                if due not in sessions:
                    missing_day += 1
                elif key[1] not in sessions[due]:
                    missing_quote += 1
                else:
                    scheduled_returns.append(100 * (sessions[due][key[1]][1] / entry - 1))
                # Scan extrema after the signal's session, not price-path or
                # first-touch evidence. Even observed days remain intraday sparse.
                seen = [ranges[d][key[1]] for d in interval if key[1] in ranges[d]]
                if not seen:
                    path_empty += 1
                else:
                    path_complete += len(seen) == horizon
                    path_partial += len(seen) < horizon
                    highs.append(100 * (max(pair[1] for pair in seen) / entry - 1))
                    lows.append(100 * (min(pair[0] for pair in seen) / entry - 1))
            result[f"observed_days_{horizon}"] = returns_summary(observed_returns, obs_missing, obs_immature)
            result[f"scheduled_sessions_{horizon}"] = returns_summary(scheduled_returns, missing_quote, immature) | {
                "missing_scheduled_session": missing_day, "observed_path_all_sessions": path_complete,
                "observed_path_partial_sessions": path_partial, "observed_path_no_quotes": path_empty,
                "observed_high_move_pct_median": round(statistics.median(highs), 3) if highs else None,
                "observed_low_move_pct_median": round(statistics.median(lows), 3) if lows else None,
            }
        return result

    first_watch = [row for _, row in unique_watch.values()]
    return {"basis": "Last observed regular scan price; not close, TP/SL order, net PnL or win rate",
            "cohort_month": cohort_month, "as_of": as_of.isoformat() if as_of else None,
            "observed_sessions": len(days), "cohort_observed_sessions": len(cohort_tickers),
            "excluded": dict(excluded), "overall": summarize(signals),
            "coverage": {"regular_records": cohort_observations,
                "unique_tickers": len(ticker_observations),
                "valid_ticker_observations": sum(ticker_observations.values()),
                "most_repeated_tickers": sorted(ticker_observations.items(), key=lambda item: (-item[1], item[0]))[:20],
                "watch_setup_observations": labels(watch_rows, "setup_type"),
                "unique_tickers_by_session": {d.isoformat(): len(v) for d, v in sorted(cohort_tickers.items())},
                "watch_records": len(watch_rows), "unique_watch_day_ticker_setup": len(first_watch),
                "confirmed_in_zone_signals": len(signals),
                "watch_without_valid_identity": sum(
                    not isinstance(r.get("ticker"), str) or not r["ticker"].strip()
                    or not isinstance(r.get("setup_type"), str) or not r["setup_type"].strip()
                    for r in watch_rows)},
            "regime_diagnostics": benchmark_summary(daily_benchmarks),
            "watch_gate_diagnostics": {"observations": gate_summary(watch_rows), "unique_first": gate_summary(first_watch)},
            "watch_rr_diagnostics": {"observations": risk_summary(watch_rows), "unique_first": risk_summary(first_watch)},
            "regimes": labels([v[2] for v in signals.values()], "market_regime"),
            "by_setup": {name: summarize([k for k in signals if k[2] == name])
                         for name in sorted({k[2] for k in signals})}}


def read_month(directory, month):
    first = datetime.strptime(month, "%Y%m")
    following = (first.replace(day=28) + timedelta(days=4)).strftime("%Y%m")
    files = decision_files(directory, f"market_lens_agent_{month}*.jsonl")
    if not files:
        raise ValueError("No decision history found")
    files.update(decision_files(directory, f"market_lens_agent_{following}*.jsonl"))
    for path in files.values():
        with open_decision(path) as stream:
            for line in stream:
                yield json.loads(line)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("month")
    parser.add_argument("--as-of", help="Timezone-aware ISO timestamp; defaults to last valid observed scan")
    args = parser.parse_args()
    print(json.dumps(review(read_month(args.directory, args.month), cohort_month=args.month,
                            as_of=args.as_of), indent=2))

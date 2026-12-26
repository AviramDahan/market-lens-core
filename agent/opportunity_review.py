"""Offline only: conditional WATCH price observations, not simulated fills.

Run python -m agent.opportunity_review agent_results/decisions 202612.
Horizons use the global observed regular-session calendar, never the next
available quote for a missing ticker. No market data requests or tracker writes.
"""
import argparse
from collections import Counter, defaultdict
from datetime import datetime
import json
import math
from pathlib import Path
import statistics
from zoneinfo import ZoneInfo

from app.decision_history import decision_files, open_decision


def positive(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def review(records):
    sessions = defaultdict(dict)
    signals = {}
    excluded = Counter()
    ny = ZoneInfo("America/New_York")
    for row in records:
        if not isinstance(row, dict) or row.get("market_session_phase") != "REGULAR":
            excluded["non_regular_or_unknown"] += 1
            continue
        try:
            ts = datetime.fromisoformat(row["market_session_timestamp"])
            if ts.tzinfo is None:
                raise ValueError
            ts = ts.astimezone(ny)
        except (ValueError, KeyError, TypeError):
            excluded["invalid_session_timestamp"] += 1
            continue
        prices = sessions[ts.date()]
        ticker, price = row.get("ticker"), row.get("price")
        if not isinstance(ticker, str) or not ticker.strip() or not positive(price):
            excluded["invalid_quote"] += 1
            continue
        ticker = ticker.strip().upper()
        if ticker not in prices or prices[ticker][0] < ts:
            prices[ticker] = (ts, price)
        if row.get("final_action") != "WATCH" or row.get("entry_confirmation_passed") is not True:
            continue
        low, high = row.get("buy_zone_low"), row.get("buy_zone_high")
        setup = row.get("setup_type")
        if not positive(low) or not positive(high) or not setup or low > high:
            excluded["missing_or_invalid_setup"] += 1
            continue
        if low <= price <= high:
            key = ts.date(), ticker, str(setup)
            if key not in signals or signals[key][0] > ts:
                signals[key] = (ts, price, row.get("weighted_net_rr"), row.get("market_regime"))
    days = sorted(sessions)
    indexes = {day: i for i, day in enumerate(days)}

    def summarize(keys):
        result = {"signals": len(keys), "tickers": len({k[1] for k in keys})}
        rr = [signals[k][2] for k in keys]
        known = [r for r in rr if type(r) in (float, int) and math.isfinite(r)]
        result["rr_missing"] = len(rr) - len(known)
        result["net_rr_at_least_2"] = sum(r >= 2 for r in known)
        for horizon in (1, 3, 5, 10):
            returns = []
            immature = missing = 0
            for key in keys:
                index = indexes[key[0]] + horizon
                if index >= len(days):
                    immature += 1
                    continue
                quote = sessions[days[index]].get(key[1])
                if quote is None:
                    missing += 1
                    continue
                returns.append(100 * (quote[1] / signals[key][1] - 1))
            result[f"observed_days_{horizon}"] = {
                "measured": len(returns), "missing_quote": missing, "immature": immature,
                "mean_pct": round(statistics.mean(returns), 3) if returns else None,
                "median_pct": round(statistics.median(returns), 3) if returns else None,
                "positive_pct": round(100 * sum(r > 0 for r in returns) / len(returns), 2) if returns else None,
            }
        return result

    return {
        "basis": "Last observed regular scan price; not close, TP/SL order, net PnL or win rate",
        "observed_sessions": len(days), "excluded": dict(excluded),
        "overall": summarize(signals),
        "regimes": dict(Counter(v[3] or "unknown" for v in signals.values())),
        "by_setup": {name: summarize([k for k in signals if k[2] == name])
                     for name in sorted({k[2] for k in signals})},
    }


def read_month(directory, month):
    datetime.strptime(month, "%Y%m")
    files = decision_files(directory, f"market_lens_agent_{month}*.jsonl")
    if not files:
        raise ValueError("No decision history found")
    for path in files.values():
        with open_decision(path) as stream:
            for line in stream:
                yield json.loads(line)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("month")
    args = parser.parse_args()
    print(json.dumps(review(read_month(args.directory, args.month)), indent=2))

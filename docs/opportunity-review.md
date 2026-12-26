# Offline opportunity and candidate evaluation review

Run `python -m agent.opportunity_review /path/to/decisions 202612 --as-of 2027-01-15T22:00:00+00:00`
against an authorized isolated history copy. With no --as-of, the last
observed valid regular-session timestamp is used. Current-month signals are
unique by New York day, ticker and setup; the next month's rows supply
follow-up quotes only. The report separates observed-row horizons (legacy,
not necessarily consecutive trading days) from exact NYSE scheduled 1/3/5/10
sessions and labels missing day, missing ticker and immature session counts
separately. Prices are the last observed scans, not session closing prices.
Observed high/low moves omit the signal day and use only available scans;
even full day coverage cannot prove intra-day barrier order or fills.

Coverage, WATCH denominators, non-exclusive persisted blockers, effective and
base weighted RR thresholds, target/risk/cost metrics, per-session regime
evidence and SPY/QQQ score-contribution correlation are descriptive. Missing
data is explicitly counted. Neither a BEAR label nor a missing blocker proves
the regime was the only reason for rejection. Historical market returns,
would-have-been execution, TP-before-SL, risk policy changes and calibrated
strategy comparisons need approved, complete historical price evidence and
are not inferred from sparse snapshots.

# Bounded I/O experiment (default OFF)

`MARKET_LENS_PAIR_NO_TRADE_SNAPSHOTS=true` is an opt-in engineering experiment
only. It overlaps candidate provider reads for adjacent distinct NO_TRADE
rows, excluding any existing position or alternative setup. Both reads are
resolved before evaluating decisions in original order, with ticker-scoped
cache; portfolio writes, ranking, gates, thresholds, pricing, provider
deadlines and normal defaults remain unchanged. Synthetic fixed-provider
parity and mocked overlap tests are not evidence for live provider
thread-safety, rate limits or end-to-end scan speed. Keep the flag off until
a separately authorized real comparable benchmark demonstrates parity and
no increased provider errors. No database migration is proposed on the
reported timings (107s evaluation versus 12s load and 16s save).

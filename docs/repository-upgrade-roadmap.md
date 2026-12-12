# MarketLens Core engineering review and upgrade roadmap

Baseline: main `0acc901`, December 12, 2026. Scope: the code-only Core repository
(288 tracked paths), not the historical data archive, legacy repository,
or live host. The review mapped the tree and sampled execution, service, UI,
CI and operations entry points; it was not a line-by-line audit. Existing local
work in the original checkout was not included.

## Implemented in this change

- Require neighboring completed observations at the configured interval for
  extended-hours target confirmation. Tests demonstrated that a five-minute
  gap incorrectly triggered both paper targets on 1m data before the fix.
  The existing stop/TP2/TP1 precedence and threshold values are unchanged.
- Require a nonempty matching run ID, verified receipt status, and exact event
  count to show persistence and delivery as confirmed. Malformed snapshots
  cannot turn pending or unobserved state into confirmed. Keep independent
  degraded health and test with synthetic receipts only.
- Run Source QA plus the code-only inventory guard for every PR and main push,
  including configuration, script-only and generated-only changes. Check the
  full shallow tree. Existing inactive workflow jobs remain inactive.

## Prioritized next changes

| Priority | Area | Proposed change and verification |
| --- | --- | --- |
| P1 | Provider data and completed bars | Bound candle closure by observation/fetch time as well as elapsed time. Replay caches across a 30m/1m boundary and ensure incomplete candles cannot unlock a paper action. Inspect `app/data.py`, `app/trading_clock.py`, `app/position_market_data.py`. |
| P1 | Paper ledger | Make TP1 state durable by exact trade ID with a legacy fallback, and enforce valid action/quantity/idempotency at the mutation boundary. Use synthetic duplicate TP1, reopened same-ticker and partial/terminal mismatch tests. Do not change the current both-targets-in-one-bar policy without a separately reviewed comparison. |
| P1 | Health and scan coverage | Separate scanner time from latest monitor update; keep explicit zero and short counts instead of using requested ticker length. Test stale scan + fresh monitor, zero received with nonempty requested list, and historical missing fields. Inspect `agent/health_check.py`, `agent/ops_health_check.py`, `agent/production_smoke.py`, `app/run_status.py` and dashboard projections. |
| P2 | Dashboard and hot/cold data | Add synthetic parity tests for retained decisions, pagination and linked artifacts with a cold archive unavailable. Preserve health evidence and explicit unknown states. Inspect `app/agent_dashboard.py` and `app/static/`. |
| P2 | Packaging, migration and docs | Resolve remaining Dockerfile assumptions about absent runtime directories; document code-only checkout and persistent runtime mounts, and reconcile legacy Render/Actions instructions with the authoritative cutover document. Build a disposable container and verify runtime mounts before changing release behavior. |

## Release guardrails

Run Source QA against the exact PR commit, then review overlap with outstanding
position-monitor edits before merge. No runtime identity, workbook history,
credential, environment setting or schedule is part of this PR. No strategy,
BULL/return/risk thresholds, allocations or live trading changes. Current
operational values should be verified independently against approved deployment
configuration; do not infer them from source defaults. No deployment or
production smoke was invoked for this review.

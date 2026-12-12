# MarketLens Core refactor RFC

Status: proposed, documentation only. Baseline:
`0acc901e766246de3076f63c495c9a6340b446dc` (main, 2026-12-12).
[Draft #5](https://github.com/AviramDahan/market-lens-core/pull/5) separately
contains first fixes for extended-hours continuity, monitor receipts and Source
QA coverage. This RFC is based on main and does not assume that #5 was merged.
Scope is code-only Core, not the legacy scanner repository, separate archive or
any running host.

## Decision

Refactor in place into explicit acquisition, pure decision, durable state,
read model, and runtime adapters. Use the existing host's single-writer
architecture and workbook-compatible export through migration. Do not replace
the workbook or move the deployment as part of the first milestones.
Prioritize trustworthy candle evidence and a replayable paper ledger over new
strategies or visual features.

This is a static engineering review, not a profitability assessment, a verified
production fault, or a calibration of trading parameters. The baseline has 288
tracked paths and 89 Python test files. Several functions are concentrated in
app/agent_dashboard.py (2,455 nonempty lines), app/main.py (1,618),
agent/market_lens_ui_agent.py (2,623) and agent/position_monitor.py (1,063).
Measure behavior before deciding where to split these files.

## Target responsibilities and boundaries

| Area | Current seam | Target contract |
| --- | --- | --- |
| Provider and clocks | [app/data.py](../app/data.py), [app/trading_clock.py](../app/trading_clock.py), [app/position_market_data.py](../app/position_market_data.py) | Observation envelope records source, fetch/evaluation time, bar interval, exchange session, and completeness/age reason. Keep data availability distinct from last refresh and enforce no look-ahead. |
| Scan and entry admission | [app/agent_risk.py](../app/agent_risk.py), [agent/market_lens_ui_agent.py](../agent/market_lens_ui_agent.py), [app/run_status.py](../app/run_status.py) | Stable scan IDs; immutable evidence and frozen settings determine typed outcomes. Unknown inputs are not false or zero, and the UI does not recompute admissions. |
| Position decisions | [agent/position_monitor.py](../agent/position_monitor.py), [app/execution.py](../app/execution.py), [app/strategy.py](../app/strategy.py), [app/monitor_trigger.py](../app/monitor_trigger.py) | One compatible pure paper transition shared by scanner and monitor callers. Durable trade identity, replay-safe event application and one clock policy. |
| State and archive | [app/workbook_retention.py](../app/workbook_retention.py), [app/agent_dashboard.py](../app/agent_dashboard.py), [deploy/hetzner/run_runtime.py](../deploy/hetzner/run_runtime.py) | One authoritative writer, append-only ledger facts, durable correlation keys, workbook-compatible views, and verified hot/cold read parity. |
| Dashboard & API | [app/main.py](../app/main.py), [app/agent_dashboard.py](../app/agent_dashboard.py), [app/static](../app/static) | Versioned read contracts for scan, health, positions and history; static JS visualizes receipts/state rather than inferring state from human-facing notes. |
| Host, QA and package | [deploy/hetzner](../deploy/hetzner), [market-lens-qa.yml](../.github/workflows/market-lens-qa.yml), [Dockerfile](../Dockerfile), [pyproject.toml](../pyproject.toml), [code guard](../scripts/check_code_only_repository.py) | Restore-ready checkpoints, one supervised writer, disposable local CI, code/data separation and explicit evidence of which workflows are active. |

## Prioritized implementation PRs

| ID / priority | Change | Review gate, dependencies and accepted behavior |
| --- | --- | --- |
| M0 / P0 | Evidence harness: stable time/source stubs, synthetic workbook/replay fixtures and runtime mode documentation. Record flags, widths and field definitions; do not infer deployed values from checked-in defaults. | Repeat offline fixtures with stable IDs; compare admission, position/ledger, health and hot/cold link projections under legacy and proposed interfaces. Require complete reconciliation or documented unknowns. Establish runtime and package baselines separate from any live account. |
| M1 / P1 | Observation and candle integrity. Introduce a typed observed-batch DTO and bound completion by the earlier of observation and evaluation times. Keep expected-session and age checks anchored on current evaluation time; explicitly separate unknown session from valid pre/post-market. | A cached 30m/1m in-progress candle cannot become completed without new evidence, a refreshed complete bar can, DST and early-close fixtures are deterministic. Retain the corrected exact consecutive interval from #5 when merged; prohibit a transition on incomplete data. No TP/stop policy changes. Requires M0. |
| M2 / P1 | Single paper ledger transition. Separate decision from application, use trade ID instead of notes, enforce permitted action/quantity, reject replay and conflicting IDs before either sheet changes. Keep an explicit legacy parser only for entries lacking structured evidence. | Reopen the same ticker under a different trade ID, reload workbook after notes change, replay partial/terminal events, check full rollback and cash/quantity parity. Test exits with both targets touched without changing current stop/TP2/TP1 precedence. Requires M0; M1 is prerequisite for routing real-time observations into the new path. |
| M3 / P1 | Runtime durability. Make worker phases explicit: input checkpoint, proposed mutation, verified persistence, committed outbox and delivery receipt. Recover under a single writer, distinguish pending and unknown, and never automatically repeat a side effect after ambiguous acknowledgment. | Inject stop before write, after persistence, after mock delivery and before receipt. Verify restart with checksummed snapshots and no double workbook event, receipt or retained alert. Keep active/writer modes unchanged. Builds on M2 and verified receipt semantics from #5. |
| M4 / P1 | Proven health and coverage. Publish scanner observation separately from monitor update and confirmed delivery, preserve explicit zero versus absent, and classify partial/error/not-due truthfully. Prefer machine-readable results with independent ages per component. | Fresh monitor cannot make scanner green; missing/short/zero received with nonempty requests classified explicitly; malformed receipt/count doesn't collapse dashboard; absence of historical field handled as legacy unknown. Establish one status contract across CLI, API, dashboard and smoke validators. Requires M0; independent of M2. |
| M5 / P2 | Split dashboard query/presentation and archive boundary. Build view models for open positions, closed/history, reports/health and charts. Normalize schema at a canonical read boundary before pagination; don't expose runtime paths. | Verify hot/cold overlap by stable IDs and checksums. Test archive unavailable, old links retained, overlapping batches and empty vs missing. Totals remain unavailable if matches are incomplete; never count unmatched proceeds as verified profit. Page size and runtime budgets set from baseline before tuning; all currently open positions remain visible. Requires M2/M4. |
| M6 / P2 | Release and local operations. Keep GitHub QA unprivileged; reconcile current host writer/config with dated legacy instructions. Match image build inputs to the code-only tree, and test runtime volume requirements with disposable fixtures. | Regression on every source QA candidate, package/build checks with representative absent runtime paths, recover clean checkout + archived state without restoring secrets. Record app/worker contract versions. No activation of retired Actions, no switch to Render, no changed timer schedules in this RFC. Can proceed alongside M1 after M0. |
| M7 / P2 | Measured performance and research. Attribute data wait, model latency, decision/serialization time and archive I/O separately. Keep independent outcome tables with reproduction seeds/as-of timestamps and incomplete coverage. | Publish reproducible offline baselines and dual-read parity. Only optimize proven hot paths; preserve deterministic outputs and fail-closed gaps. Require no realized accounting changes unless separately reviewed. Requires M1/M5. |

## Compatibility and migration

- Keep paper behavior, calendar, strategy thresholds, sizing, stop/TP order,
  trade history and fees unless a separate review approves a policy change.
  Tracked defaults are not verified runtime values. Separate engineering
  corrections from any retrospective comparison or performance claims.
- During read migration, compare canonical DTOs and existing results in a
  shadow read-only path. Do not enable a second writer or resend notifications.
  Compare per-trade event count, remaining quantity, cash causes and flags;
  snapshots and versioned archive fragments are never rewritten in this PR.
- Keep workbook export/restore compatible until migration and rollback are
  tested on synthetic or specifically approved scrubbed data. Preserve check
  modes, runtime mounts, read-only dashboard links, and explicit unknowns.
- Additive changes only until parity and restore rehearsal. On mismatched
  identities, unsettled commits, missing price evidence or lost read parity,
  stop the rollout and return to the previous compatible reader/worker; never
  turn rollback into history deletion, a schedule change, or automatic replay.

## Decisions and benchmarks before implementation

1. Write down the source-of-truth contract for each event type and how to
   reconstruct canonical state from retained evidence without inventing facts.
2. Decide whether and when the workbook remains the durable store or becomes a
   projection. The plan does not pick a database before acceptance and migration
   costs are understood.
3. Agree how to expose legacy unknowns, missing data and degraded components
   on both desktop and mobile. Choose latency and query budgets after replay and
   archive baselines; no figures here are claims about current performance.
4. Verify which thresholds/time windows are actually configured only through
   a separate authorized check, and reconcile stale docs; this is not needed
   to land the first behavior-preserving implementation PR.

First implementation after approval: M0 characterization and deterministic
comparison, then M1 observation integrity. Nothing in this planning PR runs a
production smoke, updates a workbook, changes a timer, or deploys software.

## Boundary decisions and failure drills

**Define entry data before replacing browser scraping (M0).** Today the web
`scan_with_charts` route runs strategy projections, the browser formats R/R for
display, and `market_lens_ui_agent.run_scan/parse_result` reads cards before
`update_workbook` reruns selection with actual holdings, cash and cooldowns.
Document deliberate differences between preview and authoritative portfolio
context. Capture one response and compare a typed candidate adapter against the
existing parser in read-only shadow; preserve precision, list order, missing
ticker and detector error behavior. Keep Playwright as a contract test. Verify
whether setup persistence is enabled during preview/staging even when charts
are disabled; require an explicit capability for any write. Do not add a
second source of scores or a second path that writes positions.

**Reconcile delivery keys, not just event counts (M3).** Compare
`app/telegram_notifications.py:mark_telegram_dedupe_sent`,
`agent/send_monitor_notifications.py:main` and the normal and recovery paths
of `deploy/hetzner/run_runtime.py`. One financial event can have more than one
notification. Bind the expected message-key set and receipt to the committed
checkpoint generation/run, and apply the same reconciliation after restart.
Test simulated failure after accepted send but before durable receipt, before
outbox removal, and during recovery. An accepted send without durable proof is
unknown, not success or a safe duplicate. Financial state changes once.

**Make schedule identity survive process restart (M3).** Keep a stable America/New_York
session-slot ID separate from each execution attempt/run ID, persist it
with the checkpoint and reconcile committed outcomes before retrying. Preserve
writer locks, queue/coalescing policy and daylight-saving handling. A wait bound
is not a guarantee of completion. Validate repository profile and artifact
backend before invoking any writer; never silently fall back from the code-only
profile to a legacy history writer.

**Compare policy without exposing runtime settings (M0/M4).** Verify allowlisted
manifest fingerprints for scanner and worker with synthetic config, using
`app/policy_evidence.py`, before treating differences as defects. A repository
default or disabled workflow is not proof of host behavior. No change to
configuration or policy values is part of this plan.

**Preserve actual as-of reads during archive refactoring (M1/M5).** In
`app/data.py`, retrieval completion time alone does not prove that a provider
request which straddled a candle boundary returned final data. Record request
start and provider-confirmed snapshot metadata when available, or obtain a new
observation on ambiguous closure. Keep exchange early close/daily session
semantics separate from extended-hours interval duration. A live price view
is not authoritative execution evidence.

For historical dashboard views, review `select_update`,
`select_latest_scan_update` and `historical_tracker_copy` in
`app/agent_dashboard.py`. A cutoff before retained history must return no
matching state, never the latest item. Validate the requested date/version
through paginated decisions, charts and downloads; drop late pages from an
older filter and do not substitute an unrelated newest artifact. Resolve
spreadsheet sheets by workbook relationship and logical name, not a fixed
physical XML entry. Test reordered tabs and duplicated raw/compressed
archive entries with synthetic fixtures.

**Keep costed accounting distinct from incomplete historical reconstruction
(M2/M5).** Derive partial state from exact trade-ID journal evidence before
legacy notes; use an explicit unknown/conflict state if the legacy match is
ambiguous. Characterize one-share TP1, FIFO compatibility, and reported proceeds
for partial/unmatched exits with frozen fixtures. Reconcile realized totals from
confirmed allocations, never infer a match from the ticker alone when a trade
identity is available.

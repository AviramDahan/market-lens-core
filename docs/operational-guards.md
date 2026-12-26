# Market Lens operational guards

Enable `MARKET_LENS_OPERATIONAL_GUARDS_ENABLED=true` in host.env. The existing
Market Lens build-cache service calls the guards under its maintenance lock.
No new portfolio writer, service restart, trading settings, or pruning policy.

- Online SQLite backup outside 09:00-17:00 New York weekdays, on the first
  eligible tick each UTC day. The private archive is independently downloaded,
  and the embedded SQLite SHA-256 must match the verified local snapshot.
  Includes committed WAL writes. The original is untouched. Retry the same
  frozen upload/receipt when interrupted. A stale alert is raised after 36h
  without a fresh verified snapshot (immediately if none has ever succeeded).
  Snapshots above 1 GiB or below the 12 GiB reserve plus scratch budget fail
  visibly; no history is pruned.
- Disk forecast samples free space and directory bytes every six hours; the
  estimate needs at least 24 hours of observations. It warns if observed net
  consumption projects reaching the 12 GiB reserve within seven days.
- Scan check uses the existing New York schedule (including weekend slots)
  and the scheduler's COMPLETE marker, which requires successful persistence.
  It allows 85 minutes for queues/retries. Newer completed scans cover coalesced
  slots. This is an incident alert, not a notification for every failed attempt.
  An acknowledged incident produces a single recovery alert after completion.

State and latest backup receipt: runtime-state/maintenance/operational-guards/
last.json. Restore the verified receipt with the existing cold-backup helper
to an isolated directory. Never extract on top of the live database.

- Monitor readiness uses a recent completed host attempt and its saved
  `monitor/latest_status.json` heartbeat. No portfolio event or trade receipt
  is required to confirm a no-event evaluation. The check follows the
  deployed host timer (NY weekdays 09:35–16:05, including holidays and early
  closes; this does **not** mean the exchange is open). It allows 10 minutes
  for new attempts including the bounded writer queue and the existing
  50-minute service deadline for a running attempt. Failed, stale, invalid
  and degraded attempts raise attention; an incident is not cleared merely
  by RUNNING, HTTP 200, or the end of the timer window. Recovery needs a
  fresh successful attempt and healthy heartbeat. Private alerts use the
  existing opt-in destination and latch; no synthetic production alerts.

The monitor wrapper binds its successful attempt to a SHA-256 of the exact
worker heartbeat it observed under the writer lock, not a reread of an
arbitrary later heartbeat. The heartbeat must be fresh at completion and
during the schedule's health observation. Previous explicit and degraded
failures remain pending during retries and after the timer window; a delayed
maintenance check can acknowledge a bound, healthy completion with fresh
heartbeat evidence newer than the recorded incident. Old unbound success
envelopes cannot establish recovery; a new natural run supplies that evidence.
The dashboard retains the scanner's own saved-run badge and shows monitor
degradation/pending recovery independently.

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

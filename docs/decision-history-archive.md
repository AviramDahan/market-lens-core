# Verified decision history archival

Older immutable scan decisions can be moved in batches of up to 512 MiB.
Only regular run-addressed JSONL older than 30 days and unchanged for seven
days is eligible for this default mode. Charts, screenshots and the trade
ledger are not removed; diagnostic sidecars use a separately selected kind. Do not invoke the generic result cleanup for this migration.

1. Deploy archive-aware web and worker images from the same revision.
2. Run `python3 -m deploy.hetzner.decision_archive prepare BATCH` on the host.
   This publishes a private backup and leaves live files unchanged.
3. Run `python3 -m deploy.hetzner.decision_archive verify BATCH`. The bundle
   is independently downloaded; compressed and decoded hashes are checked.
4. Pause the scanner timer and allow any staged scan to finish. Run
   `python3 -m deploy.hetzner.decision_archive retire BATCH`, then resume the
   timer. The writer lock protects the transition. Every original must match
   the verified backup, and a checked lossless sidecar is installed before
   an original can be removed. Never retire using an older serving image.
5. Validate original URLs and the dated Agent view in production. The next
   normal checkpoint includes the sidecars.

The original URL continues to return decoded JSONL. Historical dashboard
reads, summaries and replays read the sidecar; a live JSONL takes priority.
Keep the private receipt under runtime-state/maintenance/decision-archive.
If rolling back to a version without sidecar support, first restore the raw
JSONL from the verified sidecars or the private archive. Do not roll back
portfolio data.

## Read-only preflight and diagnostic sidecars

Before choosing a batch, `python3 -m deploy.hetzner.decision_archive estimate BATCH --kind diagnostics --mib 64`
(or `--kind decisions`) reports eligible and selected original bytes,
oversized entries, free space and whether the unchanged prepare headroom
guard permits the batch. It does not create the working directory, compress,
upload, verify or retire anything. Oversized files do not starve smaller
eligible files. A diagnostic sidecar must preserve the original decoded JSON
URL; deploy archive-aware readers first. Images have a separate read-only
`agent.media_archive_inventory` report; inventory is not a verified
independent backup and cannot authorize deletion.

The prepare guard remains 12 GiB plus twice the configured batch limit
(default 512 MiB requires 13 GiB). At the last *reported*, not re-verified,
12.24 GiB free, the default batch would refuse; a smaller batch may fit
only if the current estimate and subsequent guard allow it. No release of
storage or resumption of production is proven by this code. Verify remote
restore, original URLs and accepted policy before any retirement or restart.

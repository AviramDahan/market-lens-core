# Verified decision history archival

Older immutable scan decisions can be moved in batches of up to 512 MiB.
Only regular run-addressed JSONL older than 30 days and unchanged for seven
days is eligible. Charts, screenshots, diagnostics, and the trade ledger are
not removed. Do not invoke the generic result cleanup for this migration.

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

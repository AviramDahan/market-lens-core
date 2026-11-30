# Persistent web setup history

The web scanner stores setups in `/app/data/setups.sqlite`. A 64 MiB tmpfs
filled on 2026-11-27 and made `/ui/scan` return HTTP 500 during `save_setup`.
Host free disk and `/health` success did not detect this condition.

Bind only web `/app/data` to the existing runtime state `web-data` directory.
Keep other temporary mounts, worker scratch storage, portfolio mounts and
trading policy unchanged. Reuse the exact deployed image, without rebuilding.

For cutover, pause only Market Lens timers and drain writers. Briefly pause
the web container and copy the entire database directory including WAL/SHM to
a private host backup before unpausing. Use the stdlib SQLite backup API on
the host copy to recover committed WAL transactions. Check integrity, schema,
row counts and fingerprints before populating the new persistent directory.
Never use an app import or a heavy Python diagnostic inside the web container.

Retain the raw backup and a verified standalone SQLite snapshot. Verify a
restart preserves database content, public routes and a genuine full scanner
run with workbook/checkpoint persistence. A forced test TP/SL is not required
and must not be manufactured. Old portfolio data must never be restored as
part of web rollback. Keep the persistent database on rollback as well.

`deploy.hetzner.sqlite_persistence.snapshot` creates a new, integrity-checked
snapshot without modifying or overwriting its source/destination. Backups and
production database files are private host data, never source Git blobs.

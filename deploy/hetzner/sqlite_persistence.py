"""Bounded stdlib-only SQLite snapshots; never imports the web application."""
from __future__ import annotations

import hashlib
from contextlib import closing
from pathlib import Path
import sqlite3
import time


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024**2), b''):
            h.update(block)
    return h.hexdigest()


def describe(connection: sqlite3.Connection) -> dict:
    integrity = connection.execute('PRAGMA quick_check').fetchall()
    if integrity != [('ok',)]:
        raise ValueError('SQLite integrity check failed')
    schema = connection.execute(
        'SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name').fetchall()
    counts = {}
    for kind, name, _, _ in schema:
        if kind == 'table':
            escaped = name.replace('"', '""')
            counts[name] = connection.execute(f'SELECT COUNT(*) FROM "{escaped}"').fetchone()[0]
    return {'integrity': 'ok', 'schema': schema, 'table_counts': counts}


def snapshot(source: Path, destination: Path, *, timeout: float = 120) -> dict:
    """Backup API includes committed WAL transactions. Refuse overwrite/symlinks.

    A frozen raw copy is required when exact source row counts are compared.
    For a live database the backup still supplies a consistent SQLite snapshot.
    """
    source, destination = Path(source), Path(destination)
    if (not source.is_file() or source.is_symlink() or destination.exists()
            or destination.is_symlink() or source.resolve() == destination.resolve()
            or not destination.parent.is_dir() or destination.parent.is_symlink()):
        raise ValueError('Snapshot needs an existing source and a new safe destination')
    deadline = time.monotonic() + timeout

    def progress(status, remaining, total):
        if time.monotonic() >= deadline:
            raise TimeoutError('SQLite snapshot deadline exceeded')

    # Create exclusively so no pre-existing data can be truncated by a retry.
    with destination.open('xb'):
        destination.chmod(0o600)
    try:
        with closing(sqlite3.connect(source.resolve().as_uri()+'?mode=ro', uri=True, timeout=5)) as src:
            with closing(sqlite3.connect(destination, timeout=5)) as dst:
                src.backup(dst, pages=256, progress=progress, sleep=0.05)
                description = describe(dst)
                dst.execute('PRAGMA journal_mode=DELETE')
        # Connections must close before byte identity is recorded.
        proof = {'bytes': destination.stat().st_size, 'sha256': digest(destination), **description}
        return proof
    except BaseException:
        # Retain failed evidence. It must never be mistaken for a verified snapshot.
        raise

import sqlite3
from pathlib import Path

import pytest
import yaml

from deploy.hetzner.sqlite_persistence import snapshot


def test_snapshot_preserves_committed_wal_and_source(tmp_path):
    source = tmp_path/'source.sqlite'
    with sqlite3.connect(source) as conn:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('CREATE TABLE saved_setups(id INTEGER PRIMARY KEY, value TEXT)')
        conn.execute('INSERT INTO saved_setups(value) VALUES (?)', ('preserved',))
        conn.commit()
        assert Path(str(source)+'-wal').stat().st_size > 0
        proof = snapshot(source, tmp_path/'backup.sqlite')
        assert proof['integrity'] == 'ok'
        assert proof['table_counts']['saved_setups'] == 1
        assert conn.execute('SELECT value FROM saved_setups').fetchone()[0] == 'preserved'
    with sqlite3.connect(tmp_path/'backup.sqlite') as backup:
        assert backup.execute('SELECT value FROM saved_setups').fetchone()[0] == 'preserved'


def test_snapshot_refuses_existing_destination(tmp_path):
    source = tmp_path/'source.sqlite'
    sqlite3.connect(source).close()
    dest = tmp_path/'keep.sqlite'
    dest.write_bytes(b'keep')
    with pytest.raises(ValueError):
        snapshot(source, dest)
    assert dest.read_bytes() == b'keep'


def test_invalid_snapshot_is_not_reported_as_success(tmp_path):
    source = tmp_path/'invalid.sqlite'
    source.write_bytes(b'not a database')
    with pytest.raises(sqlite3.DatabaseError):
        snapshot(source, tmp_path/'failed.sqlite')
    assert source.read_bytes() == b'not a database'


def test_web_sqlite_is_persistent_and_worker_remains_ephemeral():
    config = yaml.safe_load(Path('deploy/hetzner/compose.runtime.yaml').read_text())
    web, worker = config['services']['web'], config['services']['worker']
    assert web['environment']['MARKET_LENS_DB_PATH'] == '/app/data/setups.sqlite'
    assert '/home/trader/market-lens-runtime-state/web-data:/app/data:rw' in web['volumes']
    assert not any(p.split(':')[0] == '/app/data' for p in web['tmpfs'])
    assert '/app/data:size=64m' in worker['tmpfs']
    assert '/home/trader/market-lens-runtime-state:/app/runtime:ro' in web['volumes']

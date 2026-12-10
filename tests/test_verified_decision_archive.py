from datetime import datetime, timezone
import gzip
import os
import subprocess

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.agent_dashboard import read_decision_setup_rows, resolve_record_file
from app.decision_history import ResultStaticFiles, decision_files
from deploy.hetzner import build_cache_maintenance as maintenance
from deploy.hetzner import decision_archive as cold_decisions
from test_cold_backups import Store


def test_retire_keeps_original_url_and_history(tmp_path, monkeypatch):
    directory = tmp_path / "decisions"
    directory.mkdir()
    filename = "market_lens_agent_20261001_100000.jsonl"
    original = directory / filename
    payload = b'{"ticker":"SPY","timestamp":"2026-10-01T10:00:00"}\n'
    original.write_bytes(payload)
    os.utime(original, (1_790_000_000, 1_790_000_000))
    work = tmp_path / "work"
    disk = cold_decisions.shutil.disk_usage(tmp_path)
    monkeypatch.setattr(cold_decisions.shutil, "disk_usage", lambda _: disk._replace(free=18 * 1024**3))
    store = Store()
    app = FastAPI()
    app.mount("/agent-results", ResultStaticFiles(directory=tmp_path))
    client = TestClient(app)
    url = "/agent-results/decisions/" + filename
    assert client.get(url).content == payload
    cold_decisions.prepare(directory, work, store, now=datetime(2026, 12, 10, tzinfo=timezone.utc))
    assert original.read_bytes() == payload
    manifest, restored = cold_decisions.verify_restore(work, store)
    assert cold_decisions.retire(directory, manifest, restored) == len(payload)
    assert not original.exists()
    assert list(decision_files(directory)) == [filename]
    assert gzip.decompress((directory / (filename + ".gz")).read_bytes()) == payload
    assert client.get(url).content == payload
    assert client.head(url).status_code == 200
    assert client.get(url.replace(filename, "missing.jsonl")).status_code == 404
    path = resolve_record_file(filename, directory, ".jsonl")
    assert read_decision_setup_rows(path)[0]["ticker"] == "SPY"


def test_disk_inventory_retries_once_and_surfaces_second_timeout(monkeypatch):
    count = 0
    def run(cmd, **kwargs):
        nonlocal count
        count += 1
        if count != 2:
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        return subprocess.CompletedProcess(cmd, 0, stdout='{"Type":"Build Cache","Size":"6GB"}')
    monkeypatch.setattr(maintenance.subprocess, "run", run)
    assert maintenance.cache_bytes() == 6_000_000_000
    with pytest.raises(subprocess.TimeoutExpired):
        maintenance.cache_bytes()
    assert count == 4

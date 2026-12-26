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
    monkeypatch.setattr("app.agent_dashboard.sector_map", lambda: {"SPY": "Index"})
    monkeypatch.setattr("app.agent_dashboard.company_name_for", lambda ticker: ticker)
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


def test_diagnostic_roundtrip_with_changed_source_and_type_guard(tmp_path, monkeypatch):
    directory = tmp_path / "diagnostics"
    directory.mkdir()
    original = directory / "diagnostics_20261001_100000.json"
    data = b'{"decision_diagnostics":{"count":3}}'
    for item in (original, directory / "diagnostics_20261209_100000.json",
                 directory / "diagnostics_monitor_20261001_100000.json"):
        item.write_bytes(data)
        os.utime(item, (1790000000, 1790000000))
    work = tmp_path / "work"
    disk = cold_decisions.shutil.disk_usage(tmp_path)
    monkeypatch.setattr(cold_decisions.shutil, "disk_usage", lambda _: disk._replace(free=18 * 1024**3))
    store = Store()
    assert cold_decisions.prepare(directory, work, store, now=datetime(2026, 12, 10, tzinfo=timezone.utc))["files"] == 1
    manifest, restored = cold_decisions.verify_restore(work, store, "diagnostics")
    with pytest.raises(ValueError, match="Unexpected result type"):
        cold_decisions.retire(tmp_path / "decisions", manifest, restored)
    original.write_bytes(b"{}")
    with pytest.raises(ValueError, match="changed"):
        cold_decisions.retire(directory, manifest, restored)
    assert original.read_bytes() == b"{}"
    original.write_bytes(data)
    assert cold_decisions.retire(directory, manifest, restored) == len(data)
    app = FastAPI()
    app.mount("/agent-results", ResultStaticFiles(directory=tmp_path))
    client = TestClient(app)
    url = "/agent-results/diagnostics/" + original.name
    assert not original.exists()
    assert client.head(url).headers["content-type"] == "application/json"
    assert client.get(url).content == data
    assert cold_decisions.retire(directory, manifest, restored) == 0
    original.write_bytes(b"{}")
    assert client.get(url).content == b"{}"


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


def test_oversize_does_not_starve_small_and_estimate_is_read_only(tmp_path, monkeypatch):
    root = tmp_path / "decisions"
    root.mkdir()
    old = root / "market_lens_agent_20260901_100000.jsonl"
    small = root / "market_lens_agent_20261001_100000.jsonl"
    old.write_bytes(b"x" * 1024)
    small.write_bytes(b"x" * 32)
    for path in (old, small):
        os.utime(path, (1790000000, 1790000000))
    now = datetime(2026, 12, 10, tzinfo=timezone.utc)
    assert cold_decisions.choose(root, now=now, byte_limit=64) == [small]
    future_work = tmp_path / "uncreated" / "archive"
    disk = cold_decisions.shutil.disk_usage(tmp_path)
    monkeypatch.setattr(cold_decisions.shutil, "disk_usage",
                        lambda _: disk._replace(free=12 * 1024**3 + 128 * 1024**2))
    estimate = cold_decisions.estimate(root, future_work, now=now, byte_limit=64)
    assert estimate["eligible_files"] == 2 and estimate["selected_original_bytes"] == 32
    assert estimate["oversized_files"] == 1 and estimate["maximum_batch_mib_by_headroom"] == 64
    assert estimate["prepare_headroom_ok"] and not future_work.exists()
    assert old.read_bytes() == b"x" * 1024 and small.read_bytes() == b"x" * 32

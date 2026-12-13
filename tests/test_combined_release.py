"""Offline integration checks across the stacked monitor, observation and dashboard changes."""
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest


def test_confirmed_monitor_cannot_resurrect_an_empty_scan(tmp_path, monkeypatch):
    from app import main
    from app.agent_dashboard import scope_snapshot_candidates
    from app.run_status import scanner_timestamp

    scan = "2026-09-08T14:00:00Z"
    now = datetime.now(timezone.utc).isoformat()
    run = "monitor_20260908_140500"
    heartbeat, receipt = tmp_path / "heartbeat.json", tmp_path / "receipt.json"
    heartbeat.write_text(json.dumps({
        "schema_version": 1, "timestamp": now, "run_id": run, "status": "MONITOR_OK",
        "positions_checked": 1, "positions_failed": 0, "event_count": 1,
    }))
    receipt.write_text(json.dumps({"run_id": run, "status": "PERSISTED_AND_DELIVERED", "event_count": 1}))
    monkeypatch.setenv("MARKET_LENS_HOST_MONITOR_ENABLED", "true")
    monkeypatch.setenv("MARKET_LENS_MONITOR_HEARTBEAT_PATH", str(heartbeat))
    monkeypatch.setenv("MARKET_LENS_HOST_MONITOR_PERSISTED_PATH", str(receipt))
    monkeypatch.setattr(main, "session_status", lambda: {"regular_session_open": True})
    dashboard = {
        "open_positions": [{"ticker": "QA"}],
        "latest_run": {"run_id": run, "timestamp": now, "latest_scan_timestamp": scan,
                       "latest_scan_run_id": "earlier", "run_status": "COMPLETE",
                       "scan_coverage": {"requested": 3, "received": 0}},
        "latest_setups": [{"ticker": "QA", "run_date": scan}],
    }
    scope_snapshot_candidates(dashboard)
    assert main.merge_host_monitor_health(dashboard)
    assert dashboard["system_health"]["executor_persistence_status"] == "CONFIRMED"
    assert scanner_timestamp(dashboard) == scan
    assert dashboard["latest_run"]["run_status"] == "FAILED"
    assert dashboard["latest_run"]["scan_coverage"]["missing"] == 3
    assert dashboard["latest_setups"] == []


@pytest.mark.parametrize("minute, observed, expected", [
    (1, "12:01:59", "HOLD"),  # Request straddled the second close.
    (2, "12:03:01", "HOLD"),  # Two completed bars, but not consecutive.
    (1, "12:02:01", "EVENT"),
])
def test_partial_needs_both_observation_and_consecutive_bars(tmp_path, minute, observed, expected):
    from agent.position_monitor import MonitorSettings, monitor_position

    day = "2026-09-08T"
    index = pd.to_datetime([day + "12:00:00Z", day + f"12:0{minute}:00Z"])
    frame = pd.DataFrame([[109, 111, 108, 110]] * 2, index=index,
                         columns=["Open", "High", "Low", "Close"])
    frame.attrs.update(provider_request_started_at=day + observed + "Z",
                       provider_fetched_at=day + "12:03:02Z")
    result = monitor_position(
        {"ticker": "QA", "entry_date": day + "11:55:00Z", "entry_price": 100,
         "quantity": 4, "target_1": 110, "target_2": 120, "stop_loss": 95,
         "decision_json": '{"trade_id":"qa-entry"}'},
        settings=MonitorSettings(tmp_path / "unused", tmp_path, "5d", "1m", False, ""),
        since=None, currency_rate=1, frame_cache={"QA": frame},
        as_of=datetime(2026, 9, 8, 12, 4, tzinfo=timezone.utc),
    )
    assert result.status == expected
    if expected == "EVENT":
        assert result.event.action == "TAKE_PARTIAL_PROFIT"
        assert (result.event.quantity, result.event.trade_id) == (2, "qa-entry")
    else:
        assert result.event is None


@pytest.mark.skipif(sys.platform != "linux", reason="Linux host Compose contract")
def test_offline_compose_renders_only_private_monitor_writes(tmp_path):
    """Use the real config renderer, never create a container or contact a daemon."""
    import yaml

    docker = shutil.which("docker")
    if not docker and os.getenv("GITHUB_ACTIONS") != "true":
        pytest.skip("Docker Compose CLI required for offline config rendering")
    assert docker
    source = Path(__file__).resolve().parents[1] / "deploy/hetzner"
    fixture = tmp_path / "fixture-home"
    credentials = fixture / ".config/market-lens/runtime.env"
    credentials.parent.mkdir(parents=True)
    credentials.touch()
    (tmp_path / "runtime.defaults.env").touch()
    paths = []
    for name in ("compose.runtime.yaml", "compose.stage.yaml"):
        # Preserve both Compose definitions, replacing host roots with disposable paths.
        text = (source / name).read_text().replace("/home/trader", str(fixture))
        declared = yaml.safe_load(text)["services"]["worker"].get("env_file", [])
        assert set(declared) <= {"./runtime.defaults.env", str(credentials)}
        path = tmp_path / name
        path.write_text(text)
        paths.extend(["-f", str(path)])

    mounts = {
        "/app/agent_tracker": ("TRACKER", "agent_tracker"),
        "/app/agent_results": ("RESULTS", "agent_results"),
        "/app/runtime": ("RUNTIME", "runtime"),
    }
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path),
           "DOCKER_CONFIG": str(tmp_path / "empty-config"),
           "DOCKER_HOST": "unix://" + str(tmp_path / "absent.sock")}
    private = tmp_path / "isolated"
    for key, folder in mounts.values():
        (private / folder).mkdir(parents=True)
        env[f"MARKET_LENS_STAGE_{key}_DIR"] = str(private / folder)
    result = subprocess.run(
        [docker, "compose", *paths, "--profile", "worker", "config", "--format", "json"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=25, check=True,
    )
    worker = json.loads(result.stdout)["services"]["worker"]
    assert worker["read_only"] is True
    actual = [mount for mount in worker["volumes"] if mount["type"] == "bind"]
    assert len(actual) == 4
    writes = {m["target"]: m["source"] for m in actual if not m.get("read_only")}
    assert writes == {target: str(private / folder) for target, (_, folder) in mounts.items()}
    reads = {m["target"]: m["source"] for m in actual if m.get("read_only")}
    assert reads == {"/app/agent_results_history": str(fixture / "market-lens-runtime/agent_results")}

"""Paper-only regression through the normal CLI, with provider and outbound effects isolated."""
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pandas as pd
import pytest
from openpyxl import Workbook, load_workbook

from agent import market_lens_ui_agent as scanner
from agent import position_monitor as monitor


ENTRY = "2026-09-04T14:00:00Z"


def tracker(path, symbols):
    wb = Workbook()
    wb.active.title = "Open Positions"
    for name in ("Trade Log", "Position Events", "Update Log", "Settings"):
        wb.create_sheet(name)
    for sheet in wb:
        sheet.append(["header"])
    wb["Settings"].append(["budget_currency", "USD"])
    wb["Settings"].append(["starting_capital_usd", 1000])
    for i, ticker in enumerate(symbols, 2):
        identity = f"synthetic-{i}"
        meta = json.dumps({"trade_id": identity, "position_size": 2, "stop_loss": 90})
        wb["Open Positions"].append([ticker, ENTRY, 100, 100, 2, 90, 110, 120, "OPEN",
                                     0, 0, 200, 20, "keep", None, None, None, meta])
        wb["Trade Log"].append([ENTRY, "BUY_SIMULATED", ticker, 100, None, 2, 1, 200,
                                0, 200, 0, 90, 110, 120, 20, None, None, None, None, meta, identity])
    wb.save(path)
    wb.close()


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    class ClockType(type):
        # Pandas returns an ordinary datetime. Keep the real session classifier
        # intact while controlling just the wall clock in the CLI.
        def __instancecheck__(cls, value):
            return isinstance(value, datetime)

    class Clock(datetime, metaclass=ClockType):
        minute_now = 14

        @classmethod
        def now(cls, tz=None):
            return cls(2026, 9, 4, 14, cls.minute_now, tzinfo=timezone.utc)

    env = SimpleNamespace(path=tmp_path / "fixture.xlsx", heartbeat=tmp_path / "heartbeat.json",
                          outbox=tmp_path / "outbox.json", calls=[], high=121, clock=Clock)
    settings = monitor.MonitorSettings(env.path, tmp_path, "5d", "1m", True, "")

    def fetch(ticker, **kwargs):
        env.calls.append(ticker)
        start = datetime(2026, 9, 4, 14, Clock.minute_now - 1, tzinfo=timezone.utc)
        return pd.DataFrame([[105, env.high, 103, 105]], index=pd.DatetimeIndex([start]),
                            columns=["Open", "High", "Low", "Close"])

    monkeypatch.setattr(monitor, "datetime", Clock)
    monkeypatch.setattr(monitor, "fetch_intraday_frame", fetch)
    monkeypatch.setattr(monitor, "load_settings", lambda: settings)
    monkeypatch.setattr(monitor, "send_position_event_notifications", forbidden)
    monkeypatch.setenv("MARKET_LENS_MONITOR_NOTIFICATION_OUTBOX", str(env.outbox))
    monkeypatch.setenv("MARKET_LENS_MONITOR_HEARTBEAT_PATH", str(env.heartbeat))
    return env


def forbidden(*args, **kwargs):
    pytest.fail("Unexpected portfolio, provider or delivery side effect")


@pytest.mark.parametrize("cell,value,high,deferred", [
    ("E", "invalid-secret", 121, 1), ("E", "=1+1", 111, 1), ("E", True, 106, 0),
    ("E", 1.5, 121, 1), ("E", None, 121, 1), ("E", 0, 121, 1),
    ("C", "bad price", 121, 1), ("M", "NaN", 121, 1), ("L", "inf", 121, 1),
])
@pytest.mark.parametrize("bad_row", [2, 3])
def test_mixed_rows_preview_only(isolated, monkeypatch, capsys, cell, value, high, deferred, bad_row):
    c = isolated
    c.high = high
    tracker(c.path, ["BAD", "GOOD"] if bad_row == 2 else ["GOOD", "BAD"])
    wb = load_workbook(c.path)
    ws = wb["Open Positions"]
    ws[f"{cell}{bad_row}"] = value
    ws[f"S{bad_row}"] = f"=SUM(L{bad_row}:M{bad_row})"
    ws[f"T{bad_row}"] = "private annotation"
    wb["Settings"]["B4"] = f"='Open Positions'!L{bad_row}"
    wb.save(c.path)
    wb.close()
    original = c.path.read_bytes()
    c.outbox.write_bytes(b"pending previous receipt")
    for name in ("apply_event", "clear_notification_outbox", "write_notification_outbox",
                 "write_open_positions", "write_summary", "save_workbook_atomically"):
        monkeypatch.setattr(monitor, name, forbidden)
    for _ in range(2):
        with pytest.raises(SystemExit) as stopped:
            monitor.cli([])
        assert stopped.value.code == 2
        assert c.path.read_bytes() == original and c.outbox.read_bytes() == b"pending previous receipt"
        receipt = json.loads(c.heartbeat.read_text())
        assert receipt["status"] == "MONITOR_DEGRADED"
        assert receipt["positions_checked"] == 2 and receipt["positions_failed"] == 1
        assert receipt["invalid_rows"] == [bad_row] and receipt["event_count"] == 0
        assert receipt["persistence_status"] == "BLOCKED_INVALID_HOLDINGS"
        assert receipt["deferred_event_count"] == deferred
        output = capsys.readouterr().out
        assert "BLOCKED_INVALID_HOLDINGS" in output and "MONITOR_OK" not in output
        assert all(s not in output + str(receipt) for s in ("private annotation", "invalid-secret"))
    assert c.calls == ["GOOD", "GOOD"]
    retained = load_workbook(c.path)
    try:
        assert monitor.compute_cash(retained, 1000) == 600
        if cell not in ("L", "M"):
            assert monitor._hold_totals(retained, 1000) == (600, 400, 40, 2)
        assert retained["Open Positions"][f"S{bad_row}"].data_type == "f"
        assert retained["Settings"]["B4"].value == f"='Open Positions'!L{bad_row}"
    finally:
        retained.close()
    monkeypatch.setattr(scanner, "base_universe", forbidden)
    with pytest.raises(monitor.UnsafeHoldings):
        scanner.update_workbook(settings=SimpleNamespace(excel_path=c.path), run_id="blocked", results=[],
                                screenshot_path=c.path, summary_path=c.path, decision_path=c.path, errors=[])
    assert c.path.read_bytes() == original


def test_all_bad_fails_without_empty_success(isolated):
    c = isolated
    tracker(c.path, ["DUP", "dup"])
    before = c.path.read_bytes()
    with pytest.raises(SystemExit) as stopped:
        monitor.cli([])
    assert stopped.value.code == 2 and not c.calls
    status = json.loads(c.heartbeat.read_text())
    assert status["status"] == "MONITOR_FAILED" and status["invalid_rows"] == [2, 3]
    assert not c.outbox.exists() and c.path.read_bytes() == before


def test_ordinary_monitor_saves_once_then_restarts_after_note_edit(isolated):
    c = isolated
    c.high = 111
    tracker(c.path, ["GOOD"])
    monitor.cli([])
    assert len(json.loads(c.outbox.read_text())["events"]) == 1
    assert json.loads(c.heartbeat.read_text())["event_count"] == 1
    book = load_workbook(c.path)
    # Sale credits the 110 fill, the remaining share is marked at the 105 close.
    assert monitor._hold_totals(book, 1000) == (910, 105, 0, 1)
    book["Open Positions"]["N2"] = "manual edit"
    book.save(c.path)
    book.close()
    c.clock.minute_now += 1
    monitor.cli([])
    assert not c.outbox.exists()
    assert json.loads(c.heartbeat.read_text())["event_count"] == 0
    book = load_workbook(c.path)
    try:
        assert book["Trade Log"].max_row == 3 and book["Position Events"].max_row == 2
        assert book["Open Positions"]["E2"].value == 1
        assert monitor.compute_cash(book, 1000) == 910
        assert scanner.read_open_positions(book)["GOOD"]["partial_taken"]
    finally:
        book.close()

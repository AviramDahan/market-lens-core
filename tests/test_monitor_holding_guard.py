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
    for name in ("apply_event", "write_notification_outbox",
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


def fixture_receipt(path):
    # Simulate an explicit, confirmed receipt between ordinary monitor runs.
    record = monitor.monitor_outbox.claim(path)
    monitor.monitor_outbox.acknowledge(path, record["attempt_id"])
    assert not path.exists()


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
    fixture_receipt(c.outbox)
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



def decorate(book):
    from openpyxl.comments import Comment
    from openpyxl.styles import Font, PatternFill

    sheet = book["Open Positions"]
    sheet["S3"] = "=SUM(L3:M3)"
    sheet["T3"] = "private annotation"
    sheet["T3"].comment = Comment("holder only", "fixture")
    sheet["L3"].comment = Comment("managed field note", "fixture")
    sheet["T3"].font = Font(name="Arial", bold=True)
    sheet["L3"].number_format = '#,##0.000'
    sheet["S3"].fill = PatternFill("solid", fgColor="FFABCDEF")
    book["Settings"]["B4"] = "='Open Positions'!L3"


def assert_decorated(book):
    sheet = book["Open Positions"]
    assert sheet["A3"].value == "KEEP"
    assert sheet["S3"].value == "=SUM(L3:M3)"
    assert sheet["T3"].value == "private annotation"
    assert sheet["T3"].comment.text == "holder only"
    assert sheet["L3"].comment.text == "managed field note"
    assert sheet["T3"].font.name == "Arial" and sheet["T3"].font.bold
    assert sheet["S3"].fill.fgColor.rgb == "FFABCDEF"
    assert sheet["L3"].number_format == '#,##0.000'
    assert book["Settings"]["B4"].value == "='Open Positions'!L3"


@pytest.mark.parametrize("high,action,quantity,cash,exposure,count", [
    (121, "TAKE_PROFIT", 2, 840, 200, 1),
    (111, "TAKE_PARTIAL_PROFIT", 1, 710, 305, 2),
])
def test_monitor_keeps_survivor_and_exact_journals(
    isolated, monkeypatch, high, action, quantity, cash, exposure, count,
):
    c = isolated
    tracker(c.path, ["EXIT", "KEEP"])
    book = load_workbook(c.path)
    decorate(book)
    book.save(c.path)
    book.close()
    c.high = high
    original_fetch = monitor.fetch_intraday_frame

    def fetch(ticker, **kwargs):
        frame = original_fetch(ticker, **kwargs)
        if ticker == "KEEP":
            frame.iloc[0] = [100, 101, 99, 100]
        return frame

    monkeypatch.setattr(monitor, "fetch_intraday_frame", fetch)
    monitor.cli([])
    outbox = json.loads(c.outbox.read_text())["events"]
    assert len(outbox) == 1 and outbox[0]["event"]["trade_id"] == "synthetic-2"
    assert json.loads(c.heartbeat.read_text())["event_count"] == 1
    book = load_workbook(c.path)
    try:
        assert_decorated(book)
        sheet = book["Open Positions"]
        assert sheet["L3"].value == 200 and sheet["E3"].value == 2
        if count == 1:
            assert all(cell.value is None for cell in sheet[2][:18])
        else:
            assert sheet["A2"].value == "EXIT" and sheet["E2"].value == 1
        assert monitor._hold_totals(book, 1000) == (cash, exposure, 20, count)
        assert tuple(book["Update Log"].values)[-1][5:9] == (cash, exposure, 20, count)
        assert book["Trade Log"].max_row == 4 and book["Position Events"].max_row == 2
        log, event = tuple(book["Trade Log"].values)[-1], tuple(book["Position Events"].values)[-1]
        assert log[1] == event[3] == outbox[0]["event"]["action"] == action
        assert log[5] == event[9] == quantity
        assert log[10] == event[10] == outbox[0]["event"]["cash_in"] == cash - 600
        assert log[20] == event[15] == "synthetic-2"
    finally:
        book.close()
    fixture_receipt(c.outbox)
    c.clock.minute_now += 1
    monitor.cli([])
    assert not c.outbox.exists() and json.loads(c.heartbeat.read_text())["event_count"] == 0
    again = load_workbook(c.path)
    try:
        assert_decorated(again)
        assert monitor._hold_totals(again, 1000) == (cash, exposure, 20, count)
        assert again["Trade Log"].max_row == 4 and again["Position Events"].max_row == 2
    finally:
        again.close()


def add_holdings_table(book):
    from openpyxl.worksheet.table import Table, TableStyleInfo

    ws = book["Open Positions"]
    table = Table(displayName="HoldingsFixture", ref="A1:O3")
    table._initialise_columns()
    for index, column in enumerate(table.tableColumns, 1):
        cell = ws.cell(1, index)
        cell.value = cell.value or f"Fixture column {index}"
        column.name = cell.value
    table.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True)
    ws.add_table(table)
    return table


@pytest.mark.parametrize("with_table", [False, True])
def test_scanner_buys_append_after_surviving_physical_tail(isolated, tmp_path, with_table):
    c = isolated
    tracker(c.path, ["EXIT", "KEEP"])
    book = load_workbook(c.path)
    decorate(book)
    if with_table:
        table = add_holdings_table(book)
        headers = [column.name for column in table.tableColumns]
    from app.strategy import StrategyDecision
    boundary = scanner.ensure_agent_columns(book)
    positions = scanner.read_open_positions(book)
    exit_result = SimpleNamespace(ticker="EXIT", current_price=120, stop_loss=90, target_1=110,
                                  target_2=120, chart_url="", selection_context="")
    exit_decision = StrategyDecision("TAKE_PROFIT", "fixture", quantity=2, execution_price=120,
                                     cash_in_ils=240)
    scanner.capture_position_exit_plan(exit_decision.decision_json, positions["EXIT"])
    scanner.apply_exit_decision(positions, exit_result, exit_decision, 1)
    stamp = "2026-09-04T14:14:00Z"
    scanner.append_trade_log_row(book, stamp, exit_result, exit_decision, 1, tmp_path / "test.png")
    scanner.write_open_positions(book, positions, boundary=boundary)
    scanner.save_workbook_atomically(book, c.path)
    book.close()

    book = load_workbook(c.path)
    assert_decorated(book)
    if with_table:
        assert book["Open Positions"].tables["HoldingsFixture"].ref == "A1:O3"
    assert monitor._hold_totals(book, 1000) == (840, 200, 20, 1)
    boundary = scanner.ensure_agent_columns(book)
    positions = scanner.read_open_positions(book)
    stamp = "2026-09-04T14:16:00Z"
    result = SimpleNamespace(ticker="EXIT", current_price=100, stop_loss=90, target_1=110,
                             target_2=120, chart_url="", selection_context="")
    buy = StrategyDecision("BUY_SIMULATED", "reopened", quantity=2, cash_out_ils=200, risk_ils=20,
                           execution_price=100, decision_json={"trade_id": "fresh-identity"})
    positions["EXIT"] = scanner.position_from_buy(result, buy, 1, stamp, tmp_path / "test.png")
    scanner.append_trade_log_row(book, stamp, result, buy, 1, tmp_path / "test.png")
    scanner.write_open_positions(book, positions, boundary=boundary)
    scanner.save_workbook_atomically(book, c.path)
    book.close()
    book = load_workbook(c.path)
    try:
        assert_decorated(book)
        assert not book["Open Positions"]["A2"].value
        assert book["Open Positions"]["A4"].value == "EXIT"
        if with_table:
            table = book["Open Positions"].tables["HoldingsFixture"]
            assert table.ref == table.autoFilter.ref == "A1:O4"
            assert table.displayName == "HoldingsFixture"
            assert table.tableStyleInfo.name == "TableStyleMedium2" and table.tableStyleInfo.showRowStripes
            assert [column.name for column in table.tableColumns] == headers
        assert json.loads(book["Open Positions"]["R4"].value)["trade_id"] == "fresh-identity"
        assert not monitor.read_open_positions(book)["EXIT"]["partial_taken"]
        assert monitor._hold_totals(book, 1000) == (640, 400, 40, 2)
        assert book["Trade Log"].max_row == 5
    finally:
        book.close()


@pytest.mark.parametrize("issue", [
    "unknown", "duplicate_id", "missing_buy", "bad_cash", "retired_extras",
    "inactive", "cash_row", "merged", "managed_formula", "missing_holding",
    "table_formula", "table_sort", "table_filter",
])
def test_unsupported_layout_never_replaces_tracker_or_outbox(isolated, monkeypatch, issue):
    c = isolated
    tracker(c.path, ["EXIT", "KEEP"])
    book = load_workbook(c.path)
    sheet = book["Open Positions"]
    if issue == "unknown":
        sheet["R3"] = "{}"
    elif issue == "duplicate_id":
        sheet["R3"] = sheet["R2"].value
    elif issue == "missing_buy":
        book["Trade Log"].delete_rows(3)
    elif issue == "bad_cash":
        book["Trade Log"]["J3"] = 0
    elif issue == "retired_extras":
        sheet["S2"] = "=L2"
    elif issue == "inactive":
        sheet["I3"] = "CLOSED"
    elif issue == "cash_row":
        sheet["A3"] = "CASH"
    elif issue == "merged":
        sheet.merge_cells("S3:T3")
    elif issue == "managed_formula":
        sheet["N3"] = "=A3"
    elif issue.startswith("table_"):
        from openpyxl.worksheet.filters import SortState
        from openpyxl.worksheet.table import TableFormula

        table = add_holdings_table(book)
        if issue == "table_formula":
            table.tableColumns[0].calculatedColumnFormula = TableFormula(attr_text="1+1")
        elif issue == "table_sort":
            table.sortState = SortState(ref=table.ref)
        else:
            table.autoFilter.add_filter_column(0, ["KEEP"])
    else:
        sheet.delete_rows(3)
    book.save(c.path)
    book.close()
    before = c.path.read_bytes()
    for name in ("save_workbook_atomically", "write_summary", "write_notification_outbox"):
        monkeypatch.setattr(monitor, name, forbidden)
    with pytest.raises(SystemExit) as error:
        monitor.cli([])
    assert error.value.code == 2
    assert c.path.read_bytes() == before and not c.outbox.exists()
    assert not c.heartbeat.exists() or json.loads(c.heartbeat.read_text())["event_count"] == 0


@pytest.mark.parametrize("notes", ["partial", "Not a partial", "PARTIAL from a previous trade"])
def test_verified_buy_overrides_free_text_then_paired_exit_survives_edit(isolated, notes):
    c = isolated
    c.high = 111
    tracker(c.path, ["GOOD"])
    book = load_workbook(c.path)
    book["Open Positions"]["N2"] = notes
    for reader in (monitor, scanner):
        assert reader.read_open_positions(book)["GOOD"]["partial_taken"] is False
    book.save(c.path)
    book.close()
    monitor.cli([])
    assert len(json.loads(c.outbox.read_text())["events"]) == 1
    book = load_workbook(c.path)
    book["Open Positions"]["N2"] = "edited"
    assert monitor.compute_cash(book, 1000) == 910
    for reader in (monitor, scanner):
        assert reader.read_open_positions(book)["GOOD"]["partial_taken"] is True
    book.close()


@pytest.mark.parametrize("issue", ["missing_sheet", "missing_id", "unpaired", "bad_cash"])
def test_incomplete_history_blocks_both_entry_points_before_quote_or_write(isolated, monkeypatch, issue):
    c = isolated
    tracker(c.path, ["GOOD"])
    book = load_workbook(c.path)
    if issue == "missing_sheet":
        del book["Position Events"]
    elif issue == "missing_id":
        book["Open Positions"]["R2"] = "{}"
    elif issue == "bad_cash":
        book["Trade Log"]["J2"] = 0
    else:
        book["Position Events"].append([ENTRY, "older", "GOOD", "TAKE_PARTIAL_PROFIT",
                                        ENTRY, 110, 111, 105, 110, 1, 110, 90, 110, 120, "", "synthetic-2"])
    book.save(c.path)
    book.close()
    before = c.path.read_bytes()
    monkeypatch.setattr(scanner, "base_universe", forbidden)
    with pytest.raises(monitor.UnsafeHoldings):
        scanner.update_workbook(settings=SimpleNamespace(excel_path=c.path), run_id="blocked", results=[],
                                screenshot_path=c.path, summary_path=c.path, decision_path=c.path, errors=[])
    with pytest.raises(SystemExit) as blocked:
        monitor.cli([])
    assert blocked.value.code == 2 and not c.calls
    receipt = json.loads(c.heartbeat.read_text())
    assert receipt["failed_positions"] == [{"ticker": "ROW_2", "status": "UNRESOLVED_TP1"}]
    assert c.path.read_bytes() == before and not c.outbox.exists()


@pytest.mark.parametrize("high", [106, 111, 121])
def test_pending_batch_prevents_even_noop_save(isolated, high):
    c = isolated
    tracker(c.path, ["GOOD"])
    c.high = high
    c.outbox.write_bytes(b"prior unresolved notification")
    original = c.path.read_bytes(), c.outbox.read_bytes(), c.outbox.stat().st_mtime_ns
    with pytest.raises(SystemExit) as stopped:
        monitor.cli([])
    assert stopped.value.code == 2 and c.calls == [] and not c.heartbeat.exists()
    assert (c.path.read_bytes(), c.outbox.read_bytes(), c.outbox.stat().st_mtime_ns) == original


@pytest.mark.parametrize("after_replace", [True, False])
def test_interrupted_commit_is_recoverable_but_never_replayed(isolated, monkeypatch, after_replace):
    import os

    c = isolated
    box = monitor.monitor_outbox
    tracker(c.path, ["GOOD"])
    original = c.path.read_bytes()
    replace = os.replace

    def interrupt(*args):
        assert json.loads(c.outbox.read_text())["delivery_state"] == "PREPARED"
        raise OSError("interrupted at publication")

    def stop_replace(source, target):
        if target == c.path:
            interrupt()
        return replace(source, target)

    with monkeypatch.context() as patch:
        if after_replace:
            patch.setattr(box, "release_saved", interrupt)
        else:
            patch.setattr(os, "replace", stop_replace)
        with pytest.raises(OSError, match="interrupted at publication"):
            monitor.cli([])

    frozen = c.path.read_bytes(), c.outbox.read_bytes()
    assert (frozen[0] != original) is after_replace
    assert not c.heartbeat.exists()
    payload = json.loads(frozen[1])
    assert payload["schema_version"] == 2 and payload["delivery_state"] == "PREPARED"
    assert payload["events"][0]["event"]["trade_id"] == "synthetic-2"
    assert box.recovery_status(c.outbox, c.path) == ("SAVED_NOT_RELEASED" if after_replace else "NOT_APPLIED")
    with pytest.raises(box.PendingNotification):
        monitor.send_notification_outbox(c.outbox)
    with pytest.raises(SystemExit) as stopped:
        monitor.cli([])
    assert stopped.value.code == 2 and c.calls == ["GOOD"]
    assert (c.path.read_bytes(), c.outbox.read_bytes()) == frozen
    book = load_workbook(c.path)
    try:
        assert monitor._hold_totals(book, 1000) == ((1040, 0, 0, 0) if after_replace else (800, 200, 20, 1))
        assert book["Trade Log"].max_row == 2 + int(after_replace)
        assert book["Position Events"].max_row == 1 + int(after_replace)
    finally:
        book.close()
    unrelated = c.path.with_name("unrelated.xlsx")
    unrelated.write_bytes(b"other tracker")
    assert box.recovery_status(c.outbox, unrelated) == "REVIEW"
    with pytest.raises(box.PendingNotification):
        box.release_saved(c.outbox, unrelated)
    if after_replace:
        # Explicit offline reconciliation, never a side effect of a restart.
        box.release_saved(c.outbox, c.path)
        assert json.loads(c.outbox.read_text())["delivery_state"] == "READY"
    with pytest.raises(box.PendingNotification):
        box.release_saved(c.outbox, c.path)
    if not after_replace:
        assert c.outbox.read_bytes() == frozen[1]


def test_late_pending_batch_cannot_be_replaced(isolated, monkeypatch):
    c = isolated
    tracker(c.path, ["GOOD"])
    original = c.path.read_bytes()
    create = monitor.monitor_outbox.create

    def occupy(path, *args, **kwargs):
        path.write_bytes(b"prior delivery")
        create(path, *args, **kwargs)

    monkeypatch.setattr(monitor.monitor_outbox, "create", occupy)
    with pytest.raises(monitor.monitor_outbox.PendingNotification):
        monitor.cli([])
    assert c.path.read_bytes() == original and c.outbox.read_bytes() == b"prior delivery"
    assert not c.heartbeat.exists()


@pytest.mark.parametrize("outcome", ["timeout", "partial", "failed", "confirmed"])
def test_delivery_fenced_before_transport_and_confirmed_as_one_batch(isolated, monkeypatch, outcome):
    from agent import send_monitor_notifications as sender

    c = isolated
    c.high = 111
    tracker(c.path, ["GOOD"])
    monitor.cli([])
    box = monitor.monitor_outbox
    initial = c.path.read_bytes()
    assert json.loads(c.outbox.read_text())["delivery_state"] == "READY"
    # Host checkpoint readers retain the same access as with the former
    # write_text producer, including on a freshly created mount.
    previous = c.outbox.with_name("writer-mode")
    previous.write_text("fixture")
    assert c.outbox.stat().st_mode == previous.stat().st_mode
    calls = []

    def fake_transport(notifications, **kwargs):
        calls.append(len(notifications))
        record = json.loads(c.outbox.read_text())
        assert record["schema_version"] == 2 and record["delivery_state"] == "IN_FLIGHT"
        assert c.outbox.stat().st_mode == previous.stat().st_mode
        with pytest.raises(box.PendingNotification):
            box.acknowledge(c.outbox, "not-this-attempt")
        with pytest.raises(box.PendingNotification):
            box.claim(c.outbox)
        if outcome == "timeout":
            raise TimeoutError("lost response")
        sent = SimpleNamespace(sent=True, status="sent")
        if outcome == "partial":
            return [sent]  # TP1 also expects the stop-to-entry confirmation.
        return [sent, sent if outcome == "confirmed" else SimpleNamespace(sent=False, status="failed")]

    monkeypatch.setattr(monitor, "send_position_event_notifications", fake_transport)
    monkeypatch.setattr(sender.sys, "argv", ["send_monitor_notifications.py", str(c.outbox)])
    if outcome == "confirmed":
        sender.main()
        assert not c.outbox.exists()
        sender.main()
    else:
        with pytest.raises(TimeoutError if outcome == "timeout" else SystemExit):
            sender.main()
        unresolved = c.outbox.read_bytes()
        with pytest.raises(box.PendingNotification):
            sender.main()
        with pytest.raises(SystemExit) as stopped:
            monitor.cli([])
        assert stopped.value.code == 2 and c.outbox.read_bytes() == unresolved
        assert box.recovery_status(c.outbox, c.path) == "REVIEW"
    assert calls == [1] and c.path.read_bytes() == initial


def test_legacy_envelope_does_not_imply_never_sent(isolated):
    c = isolated
    c.outbox.write_text(json.dumps({"schema_version": 1, "events": [{}]}))
    before = c.outbox.read_bytes()
    with pytest.raises(monitor.monitor_outbox.PendingNotification):
        monitor.send_notification_outbox(c.outbox)
    assert c.outbox.read_bytes() == before

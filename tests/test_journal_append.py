from types import SimpleNamespace

import pytest
from openpyxl import Workbook, load_workbook

from agent import market_lens_ui_agent as scanner
from agent import position_monitor as monitor
from app.workbook_retention import next_journal_row


def test_append_skips_interior_gaps_but_uses_empty_formatted_tail():
    ws = Workbook().active
    ws.cell(1, 1, "Timestamp")
    ws.cell(8, 1).number_format = "yyyy-mm-dd"
    assert next_journal_row(ws) == 2
    for row, value in enumerate((0, False, "=1+2"), start=4):
        ws.cell(row, 35, value)
        assert next_journal_row(ws) == row + 1


@pytest.mark.parametrize("writer, sheet", [
    ("scanner_trade", "Trade Log"),
    ("monitor_trade", "Trade Log"),
    ("monitor_event", "Position Events"),
    ("scanner_update", "Update Log"),
    ("monitor_update", "Update Log"),
])
def test_journal_append_preserves_untimestamped_rows_on_reload(tmp_path, writer, sheet):
    wb = Workbook()
    ws = wb.active
    ws.title = sheet
    ws.append(["Timestamp"])
    ws.cell(2, 2, "retain this row")
    ws.cell(2, 11, 123.45)
    # Row 3 is empty, row 4 has a timestamp, row 5 has only a falsey value.
    ws.cell(4, 1, "earlier")
    ws.cell(5, 6, 0)
    ws.cell(6, 1).number_format = "yyyy-mm-dd"
    before = list(ws.iter_rows(min_row=1, max_row=5, max_col=32, values_only=True))

    position = {"ticker": "TEST", "decision_json": '{"trade_id":"fixture"}'}
    event = monitor.PositionEvent(
        "TEST", "EXIT_STOP", "2026-09-08T14:01:00Z", 95, 96, 94, 95, 1, 95, "fixture",
        trade_id="fixture",
    )
    result = SimpleNamespace(
        ticker="TEST", current_price=100, stop_loss=95, target_1=110, target_2=120,
        chart_url="", selection_context="",
    )
    buy = scanner.Decision("BUY_SIMULATED", "fixture", quantity=1, cash_out_ils=100)
    timestamps = ["2026-09-08T14:02:00Z", "2026-09-08T14:03:00Z"]
    for timestamp in timestamps:
        update = dict(
            timestamp=timestamp, run_id="fixture", tickers=["TEST"], cash=1000,
            exposure=0, open_risk=0, open_positions=0, summary_path=tmp_path / "summary.md",
        )
        if writer == "scanner_trade":
            scanner.append_trade_log_row(wb, timestamp, result, buy, 1, tmp_path / "screen.png")
        elif writer == "monitor_trade":
            monitor.append_trade_log_row(wb, timestamp, position, event, 1)
        elif writer == "monitor_event":
            monitor.append_position_event(wb, timestamp, "fixture", position, event)
        elif writer == "scanner_update":
            scanner.append_update_log(
                wb, **update, valid_setups=0, decisions={}, screenshot_path=tmp_path / "screen.png",
                decision_path=tmp_path / "decisions.jsonl",
            )
        else:
            monitor.append_update_log(wb, **update, actions=[])

    path = tmp_path / "journal.xlsx"
    wb.save(path)
    wb.close()
    saved = load_workbook(path)
    try:
        ws = saved[sheet]
        assert list(ws.iter_rows(min_row=1, max_row=5, max_col=32, values_only=True)) == before
        assert [ws.cell(row, 1).value for row in (6, 7)] == timestamps
        assert ws.cell(6, 1).number_format == "yyyy-mm-dd"
    finally:
        saved.close()

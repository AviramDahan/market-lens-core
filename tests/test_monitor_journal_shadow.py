import json
import runpy
import sys
from pathlib import Path

import dotenv
import openpyxl
import pytest

from agent import position_monitor as monitor


ENTRY = "2026-09-04T14:00:00Z"
RECORDED = "2026-09-04T14:12:00Z"
TRIGGER = "2026-09-04T14:11:00Z"
TP1 = "TAKE_PARTIAL_PROFIT"


def snapshot():
    wb = openpyxl.Workbook()
    wb.active.title = "Open Positions"
    wb.create_sheet("Trade Log")
    wb.create_sheet("Position Events")
    for ws in wb:
        ws.append(["Header"])
    return wb


def holding(ticker, metadata, quantity=5, notes=""):
    return [ticker, ENTRY, 100, 103, quantity, 95, 110, 120, "OPEN", 15, 15,
            515, 25, notes, None, None, None, metadata]


def add_lot(wb, ticker, identity, *, partial=False, notes=""):
    metadata = json.dumps({"trade_id": identity})
    lot = holding(ticker, metadata, 3 if partial else 5, notes)
    if partial:
        lot[5] = 100
        lot[9:13] = [9, 9, 309, 0]
    wb["Open Positions"].append(lot)
    buy = [ENTRY, "BUY_SIMULATED", ticker, 100, None, 5, 1, 500, 0, 500, 0]
    wb["Trade Log"].append(buy + [None] * 8 + [metadata, identity])
    if partial:
        sale = [RECORDED, TP1, ticker, None, 110, 2, 1, 0, 220, 0, 220]
        wb["Trade Log"].append(sale + [None] * 8 + [metadata, identity])
        wb["Position Events"].append(
            [RECORDED, "fixture", ticker, TP1, TRIGGER, 110, 111, 109, 110, 2, 220,
             95, 110, 120, "private-note", identity]
        )


def test_real_cli_shadows_mixed_rows_without_live_monitor_or_writes(tmp_path, monkeypatch, capsys):
    wb = snapshot()
    positions = wb["Open Positions"]
    positions.append(holding("BAD", "{not-json"))
    positions.append(holding("OLD", None, notes="partial"))
    positions.append(holding("QTY", '{"trade_id":"invalid-lot"}', quantity="not a number"))
    positions.append([None] * 11 + [0])  # No ticker, but not an empty row.
    positions.append([])
    add_lot(wb, "AAA", "private-id", partial=True, notes="edited")
    add_lot(wb, "BBB", "private-id-2", notes="partial from old notes")
    add_lot(wb, "CCC", "private-id-3")
    path = tmp_path / "source.xlsx"
    wb.save(path)
    wb.close()
    before = path.read_bytes()
    outbox = tmp_path / "outbox.json"
    outbox.write_text("preserve")
    monkeypatch.setenv("MARKET_LENS_MONITOR_NOTIFICATION_OUTBOX", str(outbox))
    monkeypatch.setenv("MARKET_LENS_EXCEL_PATH", str(tmp_path / "unused.xlsx"))

    def forbidden(*args, **kwargs):
        pytest.fail("Shadow mode entered the ordinary monitor or opened a writable workbook")

    original_load = openpyxl.load_workbook

    def readonly(name, **kwargs):
        if name != path or kwargs != dict(read_only=True, data_only=False, keep_links=False):
            forbidden()
        return original_load(name, **kwargs)

    monkeypatch.setattr(openpyxl, "load_workbook", readonly)
    monkeypatch.setattr(dotenv, "load_dotenv", forbidden)
    monkeypatch.setattr(sys, "argv", ["position_monitor.py", "--journal-shadow", str(path)])
    runpy.run_path(str(Path(monitor.__file__)), run_name="__main__")
    output = capsys.readouterr().out
    report = json.loads(output)
    assert report["mode"] == "JOURNAL_SHADOW" and report["read_only"] is True
    assert report["status"] == "REVIEW"
    assert [(r["row"], r["state"], r["comparison"]) for r in report["rows"]] == [
        (2, "UNKNOWN", "UNRESOLVED"), (3, "UNKNOWN", "UNRESOLVED"),
        (4, "UNKNOWN", "UNRESOLVED"), (5, "UNKNOWN", "UNRESOLVED"),
        (7, "MATCHED_TP1", "JOURNAL_ONLY"), (8, "BUY_ONLY", "NOTES_ONLY"),
        (9, "BUY_ONLY", "AGREE"),
    ]
    assert [r["reason"] for r in report["rows"][:3]] == [
        "invalid_metadata", "missing_trade_id", "invalid_lot",
    ]
    assert "private-" not in output and "not-json" not in output and "AAA" not in output
    assert path.read_bytes() == before and outbox.read_text() == "preserve"
    assert set(tmp_path.iterdir()) == {path, outbox}


@pytest.mark.parametrize("second_ticker, second_id", [("aaa", "other"), ("BBB", "lot")])
def test_duplicate_open_rows_are_not_collapsed(tmp_path, second_ticker, second_id):
    wb = snapshot()
    add_lot(wb, "AAA", "lot")
    add_lot(wb, second_ticker, second_id)
    add_lot(wb, "CCC", "isolated", partial=True, notes="partial")
    path = tmp_path / "duplicate.xlsx"
    wb.save(path)
    wb.close()
    report = monitor._journal_shadow(path)
    assert [r["state"] for r in report["rows"]] == ["CONFLICT", "CONFLICT", "MATCHED_TP1"]
    assert [r["row"] for r in report["rows"]] == [2, 3, 4]
    assert report["rows"][-1]["comparison"] == "AGREE"


@pytest.mark.parametrize("sheet", ["Trade Log", "Position Events"])
def test_missing_journal_cannot_look_like_clean_history(tmp_path, sheet):
    wb = snapshot()
    add_lot(wb, "AAA", "lot")
    del wb[sheet]
    path = tmp_path / "missing-sheet.xlsx"
    wb.save(path)
    wb.close()
    report = monitor._journal_shadow(path)
    assert report["missing_journals"] == [sheet] and report["status"] == "REVIEW"
    assert report["rows"][0]["reason"] == "missing_journal"


def test_shadow_read_failure_never_runs_monitor_or_reports_empty_portfolio(
    tmp_path, monkeypatch, capsys,
):
    monkeypatch.setattr(monitor, "main", lambda: pytest.fail("Unexpected live monitor"))
    with pytest.raises(SystemExit) as exc:
        monitor.cli(["--journal-shadow", str(tmp_path / "private-missing.xlsx")])
    assert exc.value.code == 2
    assert json.loads(capsys.readouterr().out) == {
        "mode": "JOURNAL_SHADOW", "read_only": True, "status": "UNAVAILABLE",
    }
    for args in (["--journal-shadow"], ["--journal-shado", "typo.xlsx"]):
        with pytest.raises(SystemExit) as bad_args:
            monitor.cli(args)
        assert bad_args.value.code == 2


def test_no_arguments_keep_existing_monitor_entrypoint(monkeypatch):
    calls = []
    monkeypatch.setattr(monitor, "main", lambda: calls.append(True))
    monitor.cli([])
    assert calls == [True]


def test_unattributed_journal_issue_is_visible_without_erasing_good_evidence(tmp_path):
    wb = snapshot()
    add_lot(wb, "AAA", "one")
    add_lot(wb, "BBB", "two", partial=True, notes="partial")
    path = tmp_path / "compare.xlsx"
    wb.save(path)
    assert monitor._journal_shadow(path)["status"] == "COMPARED"
    wb["Trade Log"].append([None, TP1])
    wb.save(path)
    wb.close()
    report = monitor._journal_shadow(path)
    assert report["status"] == "REVIEW" and report["unattributed"] == (("Trade Log", 5),)
    assert [r["state"] for r in report["rows"]] == ["BUY_ONLY", "MATCHED_TP1"]

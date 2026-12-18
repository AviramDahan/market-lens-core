"""Only synthetic workbook bytes. Never load runtime settings or contact a provider."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from openpyxl import Workbook
from openpyxl.comments import Comment

from agent import check_holdings_copy as check


ENTRY = "2026-09-04T14:00:00Z"
SOLD = "2026-09-04T14:14:00Z"
REOPEN = "2026-09-05T14:00:00Z"
STAMP = "2026-09-05T14:30:00Z"
SYMBOL = "PRIVATE_TICKER"
NOT_ASSESSED = ["HOST_PERMISSIONS", "OUTBOX_TRANSPORT"]


def fixture(tmp_path, variant):
    book = Workbook()
    book.active.title = "Open Positions"
    for name in ("Trade Log", "Position Events", "Settings", "Update Log"):
        book.create_sheet(name)
    for sheet in book:
        sheet.append(["header"])
    sheet, log, events = book.active, book["Trade Log"], book["Position Events"]
    book["Settings"].append(["budget_currency", "USD"])
    book["Settings"].append(["starting_capital_usd", 823456])
    meta = json.dumps({"trade_id": "private-id"})
    log.append([ENTRY, "BUY_SIMULATED", SYMBOL, 100, None, 2, 1, 200, 0, 200, 0]
               + [None] * 8 + [meta, "private-id"])
    entry, quantity, cash = ENTRY, 2, 823256
    if variant in {"paired", "reopened", "unpaired", "closed_unpaired", "closed_id"}:
        log.append([SOLD, "TAKE_PARTIAL_PROFIT", SYMBOL, None, 110, 1, 1, 0, 110, 0, 110]
                   + [None] * 8 + [meta, "private-id"])
        if variant not in {"unpaired", "closed_unpaired"}:
            events.append([SOLD, "run", SYMBOL, "TAKE_PARTIAL_PROFIT", SOLD, 110, 111, 99, 105, 1,
                           110, 90, 110, 120, "private-note", "private-id"])
        quantity, cash = 1, cash + 110
        if variant in {"reopened", "closed_unpaired", "closed_id"}:
            log.append(["2026-09-04T14:20:00Z", "TAKE_PROFIT", SYMBOL, None, 120, 1, 1, 0, 120, 0, 120]
                       + [None] * 8 + [meta, "private-id"])
            meta = json.dumps({"trade_id": "new-id"})
            log.append([REOPEN, "BUY_SIMULATED", SYMBOL, 100, None, 2, 1, 200, 0, 200, 0]
                       + [None] * 8 + [meta, "new-id"])
            entry, quantity, cash = REOPEN, 2, cash + 120 - 200
    sheet.append([SYMBOL, entry, 100, 100, quantity, 90, 110, 120, "OPEN", 0, 0,
                  100 * quantity, 10 * quantity, "edited" if quantity == 1 else "not a partial",
                  None, None, None, meta])
    book["Update Log"].append([STAMP, "private-run", SYMBOL, 0, "fixture", cash,
                               100 * quantity, 10 * quantity, 1])
    if variant == "missing":
        del book["Position Events"]
    elif variant == "holding_id":
        sheet["R2"] = "{}"
    elif variant == "closed_id":
        log["U4"] = "conflicting-id"
    elif variant == "cash":
        log["J2"] = 0
    elif variant == "orphan":
        sheet.delete_rows(2)
    elif variant == "fraction":
        sheet["E2"] = 1.5
    elif variant == "formula":
        sheet["N2"] = "=A2"
    elif variant == "handwritten":
        sheet["S2"] = "private-note"
    elif variant == "extension":
        sheet["S2"] = "=L2+M2"
    elif variant == "link":
        sheet["N2"].hyperlink = "https://example.invalid/private"
    elif variant == "comment":
        sheet["N2"].comment = Comment("private-note", "private-author")
    elif variant == "retired":
        sheet["S3"].comment = Comment("private-note", "private-author")
    elif variant == "structured":
        sheet.merge_cells("S2:T2")
    elif variant == "stale":
        book["Update Log"]["A2"] = "2026-08-01T00:00:00Z"
    elif variant.startswith("total_"):
        book["Update Log"][variant[-1] + "2"] = 999
    copy = tmp_path / "compatibility-copy.xlsx"
    book.save(copy)
    book.close()
    return copy


@pytest.mark.parametrize("variant,blocker", [
    ("buy", None), ("paired", None), ("reopened", None),
    ("missing", "MISSING_SHEETS"), ("holding_id", "UNRECONCILED_LEDGER_OR_ID"),
    ("closed_id", "UNRECONCILED_LEDGER_OR_ID"), ("cash", "UNRECONCILED_LEDGER_OR_ID"),
    ("orphan", "UNRECONCILED_LEDGER_OR_ID"), ("unpaired", "UNRECONCILED_LEDGER_OR_ID"),
    ("closed_unpaired", "UNPAIRED_HISTORY"), ("fraction", "INVALID_HOLDINGS"),
    ("formula", "MANAGED_FORMULA"), ("structured", "CUSTOM_LAYOUT"), ("stale", "UNVERIFIED_BALANCES"),
    *[(case, "UNSAFE_RETIREMENT") for case in ("handwritten", "extension", "link", "comment", "retired")],
    *[("total_" + column, "UNVERIFIED_BALANCES") for column in "FGHI"],
])
def test_offline_copy(tmp_path, monkeypatch, capsys, variant, blocker):
    copy = fixture(tmp_path, variant)
    outbox = tmp_path / "prior-alert.json"
    outbox.write_bytes(b"private pending delivery")
    monkeypatch.setenv("MARKET_LENS_EXCEL_PATH", str(tmp_path / "never-open.xlsx"))
    monkeypatch.setenv("MARKET_LENS_MONITOR_NOTIFICATION_OUTBOX", str(outbox))

    def snapshot():
        return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()}

    before = snapshot()
    args = ["--isolated-copy", str(copy)]
    if variant in {"reopened", "closed_unpaired", "retired"}:
        result = subprocess.run([sys.executable, "-B", "-m", "agent.check_holdings_copy", *args],
                                capture_output=True, text=True, cwd=Path(__file__).resolve().parents[1],
                                timeout=20, env={k: os.environ[k] for k in
                                ("MARKET_LENS_EXCEL_PATH", "MARKET_LENS_MONITOR_NOTIFICATION_OUTBOX")})
        status, message, error = result.returncode, result.stdout, result.stderr
    else:
        for name in ("agent.position_monitor", "agent.market_lens_ui_agent", "app.telegram_notifications", "app.data"):
            monkeypatch.setitem(sys.modules, name, None)
        monkeypatch.setattr(Workbook, "save", lambda *_: pytest.fail("Workbook saved"))
        status = check.main(args)
        message, error = capsys.readouterr()
    assert status == (2 if blocker else 0) and not error
    assert json.loads(message) == {"status": "BLOCKED" if blocker else "PASS",
                                  "blockers": {blocker: 1} if blocker else {},
                                  "not_assessed": NOT_ASSESSED}
    assert snapshot() == before


@pytest.mark.parametrize("limit,blocker", [
    ("MAX_EXPANDED_BYTES", "EXPANDED_BYTE_BUDGET"),
    ("MAX_GRID_CELLS", "CELL_BUDGET"),
])
def test_budget_blocks_before_normal_decode(tmp_path, monkeypatch, limit, blocker):
    copy = fixture(tmp_path, "buy")
    before = copy.read_bytes(), copy.stat().st_mtime_ns
    monkeypatch.setattr(check, limit, 1)
    monkeypatch.setattr("openpyxl.load_workbook", lambda *a, **k: pytest.fail("Decoded over budget"))
    assert check.inspect_copy(copy) == {blocker: 1}
    assert (copy.read_bytes(), copy.stat().st_mtime_ns) == before


def test_sparse_grid_budget_does_not_trust_declared_dimension():
    from io import BytesIO
    from zipfile import ZipFile

    data = BytesIO()
    with ZipFile(data, "w") as archive:
        archive.writestr("xl/worksheets/sheet1.xml",
                         f'<worksheet xmlns="{check.SHEET_NS[1:-1]}">'
                         '<dimension ref="A1"/><sheetData><row r="1048576">'
                         '<c r="XFD1048576"/></row></sheetData></worksheet>')
    with ZipFile(data) as archive:
        assert check._grid_over_budget(archive)


def test_no_implicit_input_and_no_raw_errors(tmp_path, monkeypatch, capsys):
    source = tmp_path / "private-fixture.xlsx"
    source.write_bytes(b"private invalid data")
    monkeypatch.setenv("MARKET_LENS_EXCEL_PATH", str(source))
    copy = tmp_path / "compatibility-copy.xlsx"
    copy.symlink_to(source)
    for args in ([], ["private-argument"], ["--isolated-copy", str(source)], ["--isolated-copy", str(copy)]):
        assert check.main(args) == 2
        message, error = capsys.readouterr()
        assert not error and "private" not in message and str(tmp_path) not in message
        assert json.loads(message)["blockers"] == {"ISOLATED_COPY_REQUIRED": 1}
    copy.unlink()
    copy.write_bytes(b"invalid archive")
    assert check.main(["--isolated-copy", str(copy)]) == 2
    message, error = capsys.readouterr()
    assert not error and str(tmp_path) not in message and "invalid archive" not in message
    assert json.loads(message)["blockers"] == {"UNREADABLE_OR_UNSUPPORTED": 1}

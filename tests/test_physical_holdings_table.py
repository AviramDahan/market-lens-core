import json

import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.worksheet.filters import SortState
from openpyxl.worksheet.table import Table, TableFormula, TableStyleInfo

from app.physical_holdings import FIELDS, UnverifiedLayout, ledger_boundary, write_open_positions


STAMP = "2026-09-04T14:00:00+00:00"


def holding(ticker):
    return dict(zip(FIELDS, [ticker, STAMP, 100, 100, 2, 90, 110, 120, "OPEN",
                              0, 0, 200, 20, "", "", "", "", json.dumps({"trade_id": ticker})]))


def entry(book, position):
    ticker = position["ticker"]
    book["Trade Log"].append([STAMP, "BUY_SIMULATED", ticker, 100, None, 2, 1, 200,
                              0, 200, 0, 90, 110, 120, 20, None, None, None, None,
                              position["decision_json"], ticker])


def table_book(path, unsupported=None):
    wb = Workbook()
    ws = wb.active
    ws.title = "Open Positions"
    wb.create_sheet("Trade Log").append(["Header"])
    wb.create_sheet("Position Events").append(["Header"])
    ws.append(list(FIELDS))
    first = holding("FIRST")
    ws.append(list(first.values()))
    entry(wb, first)
    ws["T2"] = "=L2"
    table = Table(displayName="HoldingsFixture", ref="A1:O2")
    table._initialise_columns()
    for column, name in zip(table.tableColumns, FIELDS):
        column.name = name
    table.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True)
    if unsupported == "formula":
        table.tableColumns[0].calculatedColumnFormula = TableFormula(attr_text="1+1")
    elif unsupported == "sort":
        table.sortState = SortState(ref=table.ref)
    elif unsupported == "filter":
        table.autoFilter.add_filter_column(0, ["FIRST"])
    ws.add_table(table)
    wb.save(path)
    wb.close()
    return first


@pytest.mark.parametrize("legacy", [False, True])
def test_table_metadata_survives_hold_append_and_reload(tmp_path, legacy):
    path = tmp_path / "holdings.xlsx"
    first = table_book(path)
    wb = load_workbook(path)
    ws = wb["Open Positions"]
    if legacy:
        for i, old, label in [
            (6, "Stop Loss", "Stop Loss USD"), (7, "Target 1", "Target 1 USD"),
            (8, "Target 2", "Target 2 USD"), (11, "Unrealized P/L (ILS)", "Unrealized P/L"),
            (12, "Exposure (ILS)", "Exposure"), (13, "Open Risk (ILS)", "Risk"),
            (15, "Last Screenshot", "Screenshot"),
        ]:
            ws.tables["HoldingsFixture"].tableColumns[i - 1].name = old
            ws.cell(1, i).value = label
        ws["T2"] = "=SUM(HoldingsFixture[Stop Loss])"
    original_labels = [col.name for col in ws.tables["HoldingsFixture"].tableColumns]
    original_headers = [ws.cell(1, col).value for col in range(1, 16)]
    original_formula = ws["T2"].value
    write_open_positions(wb, {"FIRST": first}, boundary=ledger_boundary(wb))
    assert ws.tables["HoldingsFixture"].ref == "A1:O2"
    boundary = ledger_boundary(wb)
    second = holding("SECOND")
    entry(wb, second)
    write_open_positions(wb, {"FIRST": first, "SECOND": second}, boundary=boundary)
    wb.save(path)
    wb.close()
    wb = load_workbook(path)
    try:
        ws = wb["Open Positions"]
        table = ws.tables["HoldingsFixture"]
        assert table.ref == table.autoFilter.ref == "A1:O3"
        assert table.displayName == "HoldingsFixture" and table.tableStyleInfo.showRowStripes
        assert table.tableStyleInfo.name == "TableStyleMedium2"
        assert [column.name for column in table.tableColumns] == original_labels
        assert [ws.cell(1, col).value for col in range(1, 16)] == original_headers
        assert (ws["A2"].value, ws["A3"].value, ws["T2"].value) == ("FIRST", "SECOND", original_formula)
    finally:
        wb.close()


@pytest.mark.parametrize("feature", ["formula", "sort", "filter", "unknown_header", "misplaced_alias"])
def test_unsupported_table_fails_before_changing_holding_cells(tmp_path, feature):
    path = tmp_path / "holdings.xlsx"
    first = table_book(path, feature)
    before = path.read_bytes()
    wb = load_workbook(path)
    try:
        ws = wb["Open Positions"]
        if feature == "unknown_header":
            ws["F1"] = "Unrecognized label"
        elif feature == "misplaced_alias":
            ws.tables["HoldingsFixture"].tableColumns[6].name = "Stop Loss"
            ws["G1"] = "Stop Loss USD"
        first["current_price"] = 999
        with pytest.raises(UnverifiedLayout, match="Unsupported holding table metadata"):
            write_open_positions(wb, {"FIRST": first}, boundary=ledger_boundary(wb))
        assert wb["Open Positions"]["D2"].value == 100
    finally:
        wb.close()
    assert path.read_bytes() == before

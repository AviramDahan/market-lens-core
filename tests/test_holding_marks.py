import json
from types import SimpleNamespace

import openpyxl
import pytest
from openpyxl.cell.cell import Cell
from openpyxl.comments import Comment

from agent import market_lens_ui_agent as scanner
from agent import position_monitor as monitor
from app.execution import EXECUTION_VERSION
from app.holding_marks import HoldingMark, apply_holding_marks
from app.workbook_retention import save_workbook_atomically


ENTRY = "2026-09-04T14:00:00Z"
RECORDED = "2026-09-04T14:12:00Z"
TP1 = "TAKE_PARTIAL_PROFIT"
OPEN = "Open Positions"


def book():
    wb = openpyxl.Workbook()
    wb.active.title = OPEN
    for name in ("Trade Log", "Position Events", "Update Log"):
        wb.create_sheet(name)
    for sheet in wb:
        sheet.append(["Header"])
    return wb


def lot(wb, symbol, identity, *, partial=False, rate=1, costed=False):
    meta = {"trade_id": identity}
    if costed:
        meta.update(execution_model_version=EXECUTION_VERSION, execution_cost_policy={
            "slippage_per_share": 0.2, "half_spread_per_share": 0.1, "fee_per_share": 0.1,
        })
    data = json.dumps(meta)
    buy = [ENTRY, "BUY_SIMULATED", symbol, 100, None, 5, rate, 500 * rate, 0, 500 * rate, 0]
    wb["Trade Log"].append(buy + [95, 110, 120] + [None] * 5 + [data, identity])
    if partial:
        sale = [RECORDED, TP1, symbol, None, 110, 2, rate, 0, 220 * rate, 0, 220 * rate]
        wb["Trade Log"].append(sale + [95, 110, 120] + [None] * 5 + [data, identity])
        wb["Position Events"].append([
            RECORDED, "run", symbol, TP1, "2026-09-04T14:11:00Z", 110, 111, 109, 110,
            2, 220 * rate, 95, 110, 120, "fixture", identity,
        ])
    qty, stop, notes = (3, 100, "partial") if partial else (5, 95, "hold")
    risk = round((100 - stop + (0.4 if costed else 0)) * qty * rate, 2)
    wb[OPEN].append([
        symbol, ENTRY, 100, 100, qty, stop, 110, 120, "OPEN", 0, 0, 100 * qty * rate,
        risk, notes, "chart", "link", "context", data,
    ])
    return wb[OPEN].max_row


def request(wb, row, price, *, ticker=None, identity=None):
    values = tuple(cell.value for cell in wb[OPEN][row])
    return HoldingMark(row, ticker or values[0], identity or "lot-" + str(values[0]), price, values)


def all_values(wb):
    return {ws.title: tuple(ws.values) for ws in wb}


def test_mixed_workbook_persists_by_row_and_retries_without_cash_or_data_loss(tmp_path, capsys):
    wb = book()
    ws = wb[OPEN]
    bad = lot(wb, "BAD", "lot-BAD")
    ws.cell(bad, 18).value = "{bad-json"
    for identity in ("lot-DUP", "other"):
        lot(wb, "DUP", identity)
    ws.cell(5, 22, 0)  # No ticker or managed values, still a physical holding row.
    ws.cell(5, 22).comment = Comment("retained", "test")
    row = lot(wb, "GOOD", "lot-GOOD", partial=True)
    ws.cell(row, 24, "=E6*D6")
    ws.cell(row, 24).number_format = "0.0000"
    ws.cell(row, 15).hyperlink = "https://example.invalid/chart"
    ws.cell(row, 4).number_format = "0.0000"
    asset = lot(wb, "OTHER", "lot-OTHER")
    path = tmp_path / "synthetic.xlsx"
    save_workbook_atomically(wb, path)
    wb.close()

    wb = openpyxl.load_workbook(path)
    original = all_values(wb)
    cash = scanner.compute_cash(wb, 10000)
    assert cash == 7720 and monitor.compute_cash(wb, 10000) == cash
    marks = [request(wb, index, 105) for index in (bad, 3, 4, row)]
    outcomes = apply_holding_marks(wb, marks, currency_rate=1)
    assert [r.status for r in outcomes] == ["SKIPPED"] * 3 + ["APPLIED"]
    save_workbook_atomically(wb, path)
    wb.close()

    wb = openpyxl.load_workbook(path)
    ws = wb[OPEN]
    stored = all_values(wb)
    assert ws.max_row == asset and row == 6
    for name, rows in original.items():
        for number, old in enumerate(rows, 1):
            if name != OPEN or number != row:
                assert stored[name][number - 1] == old
    expected = list(original[OPEN][row - 1])
    expected[3], expected[9:13] = 105, [15, 15, 315, 0]
    assert stored[OPEN][row - 1] == tuple(expected)
    assert ws.cell(5, 22).comment.text == "retained"
    assert ws.cell(row, 24).number_format == ws.cell(row, 4).number_format == "0.0000"
    assert ws.cell(row, 15).hyperlink.target == "https://example.invalid/chart"
    assert scanner.compute_cash(wb, 10000) == monitor.compute_cash(wb, 10000) == cash
    assert [r.status for r in apply_holding_marks(wb, marks, currency_rate=1)] == [
        "SKIPPED", "SKIPPED", "SKIPPED", "UNCHANGED",
    ]
    assert all_values(wb) == stored
    wb.close()
    monitor.cli(["--journal-shadow", str(path)])
    report = json.loads(capsys.readouterr().out)
    assert [record["state"] for record in report["rows"]] == [
        "UNKNOWN", "CONFLICT", "CONFLICT", "UNKNOWN", "MATCHED_TP1", "BUY_ONLY",
    ]


@pytest.mark.parametrize("rate, costed, price", [(1, False, 98.5), (3.7, True, 103.25)])
def test_numeric_mark_matches_both_existing_adapters(rate, costed, price):
    wb = book()
    row = lot(wb, "AAA", "lot-AAA", rate=rate, costed=costed)
    monitor_position = monitor.read_open_positions(wb)["AAA"]
    scanner_position = scanner.read_open_positions(wb)["AAA"]
    monitor.refresh_position(monitor_position, price, rate)
    scanner.refresh_open_position(
        scanner_position, SimpleNamespace(chart_url="", selection_context=""), rate,
        scanner.Decision("HOLD", "fixture", decision_json={"position_mark_price": price}),
    )
    mark = request(wb, row, price)
    assert apply_holding_marks(wb, [mark], currency_rate=rate)[0].status == "APPLIED"
    for col, key in [(4, "current_price"), (10, "unrealized_usd"), (11, "unrealized_ils"),
                     (12, "exposure_ils"), (13, "risk_ils")]:
        assert wb[OPEN].cell(row, col).value == monitor_position[key] == scanner_position[key]


@pytest.mark.parametrize("scenario", [
    "wrong_id", "wrong_symbol", "newer_mark", "edited_notes", "partial_without_event",
    "formula", "corrupt_amount", "duplicate_request", "zero", "nonfinite", "bad_rate",
    "missing_journal", "terminal", "legacy", "closed", "unsupported_precision",
])
def test_unverified_or_stale_mark_cannot_rewrite_any_row(scenario):
    wb = book()
    row = lot(wb, "AAA", "lot-AAA", partial=scenario == "partial_without_event")
    ws = wb[OPEN]
    if scenario == "formula":
        ws.cell(row, 12).value = "=D2*E2"
    if scenario == "corrupt_amount":
        ws.cell(row, 12).value = 123
    if scenario == "legacy":
        ws.cell(row, 18).value = "{}"
    if scenario == "closed":
        ws.cell(row, 9).value = "CLOSED"
    price = {"zero": 0, "nonfinite": float("inf"), "unsupported_precision": 101.00001}
    mark = request(wb, row, price.get(scenario, 105),
                   ticker="BBB" if scenario == "wrong_symbol" else None,
                   identity="other" if scenario == "wrong_id" else None)
    if scenario == "newer_mark":
        newer = apply_holding_marks(wb, [request(wb, row, 106)], currency_rate=1)
        assert newer[0].status == "APPLIED"
    if scenario == "edited_notes":
        ws.cell(row, 14).value = "human edit"
    if scenario == "partial_without_event":
        wb["Position Events"].delete_rows(2)
    if scenario == "missing_journal":
        del wb["Position Events"]
    if scenario == "terminal":
        wb["Trade Log"].append([RECORDED, "EXIT_STOP", "AAA"] + [None] * 17 + ["lot-AAA"])
    before = all_values(wb)
    batch = [mark, mark] if scenario == "duplicate_request" else [mark]
    results = apply_holding_marks(wb, batch, currency_rate=0 if scenario == "bad_rate" else 1)
    assert len(results) == len(batch) and all(r.status == "SKIPPED" for r in results)
    assert all_values(wb) == before


def test_write_failure_rolls_back_prior_mark_cells(monkeypatch):
    wb = book()
    marks = [request(wb, lot(wb, name, "lot-" + name), 105) for name in ("AAA", "BBB")]
    before = all_values(wb)
    original = Cell.value.fset

    def fail_second_row(cell, value):
        if cell.coordinate == "D3" and value == 105:
            raise OSError("simulated write failure")
        original(cell, value)

    monkeypatch.setattr(Cell, "value", Cell.value.setter(fail_second_row))
    with pytest.raises(OSError, match="simulated"):
        apply_holding_marks(wb, marks, currency_rate=1)
    assert all_values(wb) == before


def test_failed_atomic_save_keeps_previous_file(tmp_path, monkeypatch):
    wb = book()
    row = lot(wb, "AAA", "lot-AAA")
    path = tmp_path / "copy.xlsx"
    save_workbook_atomically(wb, path)
    original = path.read_bytes()
    assert apply_holding_marks(wb, [request(wb, row, 105)], currency_rate=1)[0].status == "APPLIED"

    def fail_after_partial_write(target):
        target.write_bytes(b"incomplete")
        raise OSError("simulated save failure")

    monkeypatch.setattr(wb, "save", fail_after_partial_write)
    with pytest.raises(OSError, match="simulated"):
        save_workbook_atomically(wb, path)
    assert path.read_bytes() == original and list(tmp_path.iterdir()) == [path]


def test_bad_quantity_and_duplicate_id_do_not_block_a_good_mark_or_overwrite_extra_cells():
    wb = book()
    ws = wb[OPEN]
    bad = lot(wb, "BAD", "lot-BAD")
    ws.cell(bad, 5).value = "?"
    lot(wb, "ONE", "same")
    lot(wb, "TWO", "same")
    good = lot(wb, "OK", "lot-OK")
    marks = [request(wb, bad, 102), request(wb, 3, 102, identity="same"),
             request(wb, 4, 102, identity="same"), request(wb, good, 102)]
    ws.cell(good, 30).value = "later extension"
    before = list(ws.values)
    results = apply_holding_marks(wb, marks, currency_rate=1)
    assert [r.status for r in results] == ["SKIPPED"] * 3 + ["APPLIED"]
    assert list(ws.values)[:4] == before[:4]
    assert ws.cell(good, 30).value == "later extension"
    assert ws.cell(good, 4).value == 102


def test_data_only_copy_cannot_be_written_over_formula_cells(tmp_path):
    wb = book()
    row = lot(wb, "AAA", "lot-AAA")
    wb[OPEN].cell(row, 29, "=D2*E2")
    path = tmp_path / "cached.xlsx"
    save_workbook_atomically(wb, path)
    wb.close()
    cached = openpyxl.load_workbook(path, data_only=True)
    before = all_values(cached)
    result = apply_holding_marks(cached, [request(cached, row, 106)], currency_rate=1)
    assert result[0].status == "SKIPPED" and all_values(cached) == before
    cached.close()

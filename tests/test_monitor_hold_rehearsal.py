import json
from io import BytesIO

import openpyxl
import pytest

from agent import market_lens_ui_agent as scanner
from agent import position_monitor as monitor


OPEN = "Open Positions"
TRADE = "Trade Log"
EVENTS = "Position Events"
UPDATES = "Update Log"
ENTRY = "2026-09-04T14:00:00Z"


def snapshot(tmp_path, *, mix=True, rate=1):
    book = openpyxl.Workbook()
    book.active.title = OPEN
    for name in (TRADE, EVENTS, UPDATES, "Settings"):
        book.create_sheet(name)
    for sheet in book:
        sheet.append(["Header"])
    currency = "USD" if rate == 1 else "ILS"
    book["Settings"].append(["budget_currency", currency])
    book["Settings"].append(["starting_capital_" + currency.lower(), 10000 * rate])
    book["Settings"].append(["usd_ils_rate", rate])
    symbols = ["BAD", "DUP", "DUP", "GOOD"] if mix else ["GOOD"]
    for number, symbol in enumerate(symbols, 2):
        identity = f"private-{number}"
        metadata = json.dumps({"trade_id": identity})
        buy = [ENTRY, "BUY_SIMULATED", symbol, 100, None, 5, rate, 500 * rate, 0, 500 * rate, 0]
        book[TRADE].append(buy + [95, 110, 120] + [None] * 5 + [metadata, identity])
        partial = symbol == "GOOD"
        if partial:
            at, action = "2026-09-04T14:12:00Z", "TAKE_PARTIAL_PROFIT"
            sale = [at, action, symbol, None, 110, 2, rate, 0, 220 * rate, 0, 220 * rate]
            book[TRADE].append(sale + [95, 110, 120] + [None] * 5 + [metadata, identity])
            book[EVENTS].append([at, "run", symbol, action, "2026-09-04T14:11:00Z",
                                 110, 111, 109, 110, 2, 220 * rate, 95, 110, 120, "", identity])
        quantity = 3 if partial else 5
        book[OPEN].append([
            symbol, ENTRY, 100, 100, quantity, 100 if partial else 95, 110, 120,
            "OPEN", 0, 0, quantity * 100 * rate, 0 if partial else 25 * rate,
            "partial" if partial else "hold", None, None, None,
            "broken" if symbol == "BAD" else metadata, f"=E{number}*D{number}",
        ])
    path = tmp_path / "synthetic.xlsx"
    book.save(path)
    book.close()
    return path


def bars(tmp_path, minute=13, price=105):
    path = tmp_path / "frames.json"
    path.write_text(json.dumps({
        "as_of": f"2026-09-04T14:{minute + 1}:00Z",
        "bars": {"GOOD": [[f"2026-09-04T14:{minute}:00Z", price, price + 1, price - 1, price]]},
    }))
    return path


@pytest.fixture
def saved(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected trading, provider or notification path")

    for name in ("fetch_intraday_frame", "clear_notification_outbox", "apply_event",
                 "send_position_event_notifications", "write_notification_outbox",
                 "write_monitor_heartbeat", "write_open_positions", "load_settings"):
        monkeypatch.setattr(monitor, name, forbidden)
    writes = []
    save = monitor.save_workbook_atomically

    def capture(wb, path):
        save(wb, path)
        writes.append((path, path.read_bytes()))

    monkeypatch.setattr(monitor, "save_workbook_atomically", capture)
    return writes


def run(path, frames, capsys):
    before = path.read_bytes()
    monitor.cli(["--journal-shadow", str(path), "--rehearse-holds", str(frames)])
    assert path.read_bytes() == before
    output = capsys.readouterr().out
    assert "private-" not in output and "GOOD" not in output and "broken" not in output
    return json.loads(output)


@pytest.mark.parametrize("rate", [1, 3.7])
def test_mixed_hold_uses_physical_totals_and_duplicate_rows_block_normal_rewrite(
    tmp_path, capsys, saved, rate,
):
    path = snapshot(tmp_path, rate=rate)
    before = openpyxl.load_workbook(path)
    # A lossy ticker-keyed projection must no longer reach the writer.
    with pytest.raises(monitor.UnsafeHoldings) as error:
        monitor.read_open_positions(before)
    assert error.value.issues == {3: "DUPLICATE_TICKER", 4: "DUPLICATE_TICKER"}
    assert set(error.value.eligible) == {"BAD", "GOOD"}
    assert monitor._hold_totals(before, 10000 * rate) == (8220 * rate, 1800 * rate, 75 * rate, 4)
    original = {name: tuple(before[name].values) for name in (OPEN, TRADE, EVENTS)}
    before.close()

    report = run(path, bars(tmp_path), capsys)
    assert report["status"] == "REVIEW"
    assert report["rehearsal"] == {
        "status": "VERIFIED_COPY", "changed_rows": [5], "skipped": 3, "aggregate_check": "MATCH",
    }
    assert len(saved) == 1 and not saved[0][0].exists()
    after = openpyxl.load_workbook(BytesIO(saved[0][1]))
    assert tuple(after[OPEN].values)[:4] == original[OPEN][:4]
    assert tuple(after[TRADE].values) == original[TRADE]
    assert tuple(after[EVENTS].values) == original[EVENTS]
    assert after[OPEN]["S5"].value == "=E5*D5"
    assert after[OPEN]["D5"].value == 105 and after[OPEN]["E5"].value == 3
    assert after[OPEN]["L5"].value == 315 * rate
    assert scanner.compute_cash(after, 10000 * rate) == 8220 * rate
    update = list(after[UPDATES].values)[-1]
    assert update[5:9] == (8220 * rate, 1815 * rate, 75 * rate, 4)
    after.close()


def test_repeat_later_hold_and_event_boundary(tmp_path, capsys, saved):
    path = snapshot(tmp_path, mix=False)
    result = run(path, bars(tmp_path), capsys)
    assert result["status"] == "COMPARED"
    assert result["rehearsal"]["status"] == "VERIFIED_COPY"
    prior = tmp_path / "prior.xlsx"
    prior.write_bytes(saved[0][1])
    assert run(prior, bars(tmp_path), capsys)["rehearsal"]["status"] == "NOT_NEWER"
    assert run(prior, bars(tmp_path, 14), capsys)["rehearsal"]["status"] == "NO_CHANGE"
    blocked = run(prior, bars(tmp_path, 14, 121), capsys)
    assert blocked["rehearsal"]["status"] == "EVENT_REQUIRES_EXECUTOR"
    assert len(saved) == 1
    assert run(prior, bars(tmp_path, 15, 106), capsys)["rehearsal"]["status"] == "VERIFIED_COPY"
    assert len(saved) == 2
    after = openpyxl.load_workbook(BytesIO(saved[-1][1]))
    assert after[UPDATES].max_row == 3
    assert list(after[UPDATES].values)[-1][5:9] == (9720, 318, 0, 1)
    assert after[TRADE].max_row == 3 and after[EVENTS].max_row == 2
    after.close()


@pytest.mark.parametrize("failure", ["cash", "exposure", "risk", "save", "tampered_total"])
def test_unavailable_amount_or_persistence_failure_cannot_claim_verification(
    tmp_path, monkeypatch, capsys, saved, failure,
):
    path = snapshot(tmp_path)
    if failure in {"cash", "exposure", "risk"}:
        wb = openpyxl.load_workbook(path)
        cells = {"cash": (TRADE, "J2"), "exposure": (OPEN, "L2"), "risk": (OPEN, "M2")}
        sheet, cell = cells[failure]
        wb[sheet][cell].value = None
        wb.save(path)
        wb.close()
    else:
        def broken(wb, path):
            if failure == "save":
                raise OSError("private-error")
            wb[UPDATES]["G2"].value = 0
            wb.save(path)

        monkeypatch.setattr(monitor, "save_workbook_atomically", broken)
    before = path.read_bytes()
    with pytest.raises(SystemExit) as exc:
        monitor.cli(["--journal-shadow", str(path), "--rehearse-holds", str(bars(tmp_path))])
    assert exc.value.code == 2 and path.read_bytes() == before and not saved
    assert json.loads(capsys.readouterr().out) == {
        "mode": "JOURNAL_SHADOW", "status": "UNAVAILABLE", "read_only": True,
    }

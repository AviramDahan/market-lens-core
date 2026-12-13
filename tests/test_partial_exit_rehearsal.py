import hashlib
import json
from datetime import datetime, timedelta, timezone
from io import BytesIO

import openpyxl
import pandas as pd
import pytest

from agent import market_lens_ui_agent as scanner
from agent import position_monitor as monitor
from agent.partial_exit_rehearsal import EVENTS, LOG, OPEN, UPDATES, rehearse_partial
from app.execution import EXECUTION_VERSION


START = datetime(2026, 9, 4, 14, 13, tzinfo=timezone.utc)
ENTRY = "2026-09-04T14:00:00Z"


def encode(book):
    stream = BytesIO()
    book.save(stream)
    book.close()
    return stream.getvalue()


def fixture(*, costed=False, quantity=5, identity="lot-a", rate=1):
    wb = openpyxl.Workbook()
    wb.active.title = OPEN
    for sheet in (LOG, EVENTS, UPDATES, "Settings"):
        wb.create_sheet(sheet)
    for ws in wb:
        ws.append(["header"])
    currency = "USD" if rate == 1 else "ILS"
    wb["Settings"].append(["budget_currency", currency])
    wb["Settings"].append(["starting_capital_" + currency.lower(), 1000 * rate])
    wb["Settings"].append(["usd_ils_rate", rate])
    # A bad identity cannot remove unrelated holdings from exposure or risk.
    wb[OPEN].append(["OTHER", ENTRY, 50, 55, 2, 45, 60, 70, "OPEN", 10, 10 * rate,
                     110 * rate, 10 * rate, "retain", None, None, None, "{broken"])
    wb[LOG].append([ENTRY, "BUY_SIMULATED", "OTHER", 50, None, 2, rate, 100 * rate,
                    0, 100 * rate, 0] + [None] * 8 + ['{"trade_id":"other"}', "other"])
    metadata = {"trade_id": identity, "position_size": quantity, "stop_loss": 95}
    if costed:
        metadata.update(execution_model_version=EXECUTION_VERSION, execution_cost_policy={
            "half_spread_per_share": 0.1, "slippage_per_share": 0.2, "fee_per_share": 0.1,
        })
    amount = 100 * quantity * rate
    risk = round((5.4 if costed else 5) * quantity * rate, 2)
    wb[OPEN].append(["AAA", ENTRY, 100, 100, quantity, 95, 110, 120, "OPEN", 0, 0, amount,
                     risk, "manual note", None, None, None, json.dumps(metadata), "=E3*D3"])
    wb[LOG].append([ENTRY, "BUY_SIMULATED", "AAA", 100, None, quantity, rate, amount,
                    0, amount, 0, 95, 110, 120, risk, None, None, None, None,
                    json.dumps(metadata), identity])
    wb[UPDATES].append([START.isoformat(), "baseline", "OTHER AAA", 0, "HOLD",
                        round(900 * rate - amount, 2), round(110 * rate + amount, 2),
                        round(10 * rate + risk, 2), 2])
    return encode(wb)


def candle(start=START, high=111, low=108):
    return pd.DataFrame([[109, high, low, 109]], columns=["Open", "High", "Low", "Close"],
                        index=pd.DatetimeIndex([start]))


def attempt(source, *, original=None, start=START, bar=None):
    return rehearse_partial(
        source, expected_sha256=hashlib.sha256(original or source).hexdigest(),
        row=3, ticker="AAA", trade_id="lot-a", bar=candle(start) if bar is None else bar,
        observed=start + timedelta(minutes=1),
    )


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Detached transition reached a live or destructive path")

    for name in ("fetch_intraday_frame", "load_settings", "clear_notification_outbox",
                 "send_position_event_notifications", "write_notification_outbox",
                 "write_monitor_heartbeat", "write_open_positions"):
        monkeypatch.setattr(monitor, name, forbidden)


@pytest.mark.parametrize("costed, rate", [(False, 1), (True, 1), (False, 3.7)])
def test_tp1_cash_and_holdings_survive_reload_retry_and_note_edit(tmp_path, costed, rate):
    original = fixture(costed=costed, rate=rate)
    result = attempt(original)
    assert result.status == "VERIFIED_COPY"
    first = result.snapshot
    fill = 109.7 if costed else 110
    expected = (round((400 + 2 * fill) * rate, 2), round((110 + 3 * fill) * rate, 2),
                11.2 if costed else 10 * rate, 2)
    saved = openpyxl.load_workbook(BytesIO(first))
    assert monitor._hold_totals(saved, 1000 * rate) == expected
    assert scanner.compute_cash(saved, 1000 * rate) == expected[0]
    assert list(saved[UPDATES].values)[-1][5:9] == expected
    assert [saved[name].max_row for name in (OPEN, LOG, EVENTS, UPDATES)] == [3, 4, 2, 3]
    assert saved[OPEN]["R2"].value == "{broken" and saved[OPEN]["S3"].value == "=E3*D3"
    assert saved[OPEN]["E3"].value == 3 and saved[OPEN]["F3"].value == 100
    assert "manual note" in saved[OPEN]["N3"].value
    assert saved[LOG]["U4"].value == saved[EVENTS]["P2"].value == "lot-a"
    assert saved[LOG]["K4"].value == saved[EVENTS]["K2"].value == round(2 * fill * rate, 2)
    duplicate = attempt(first, original=original)
    assert duplicate.status == "ALREADY_RECORDED" and duplicate.snapshot == first

    saved[OPEN]["N3"].value = "edited outside the monitor"
    edited = encode(saved)
    restarted = openpyxl.load_workbook(BytesIO(edited))
    position = monitor.read_open_positions(restarted)["AAA"]
    cursor = monitor.read_last_event_times(restarted, {"AAA": position})["AAA"]
    assert position["partial_taken"] and scanner.read_open_positions(restarted)["AAA"]["partial_taken"]
    before = [tuple(restarted[name].values) for name in (OPEN, LOG, EVENTS, UPDATES)]
    next_minute = START + timedelta(minutes=1)
    # Exercise the ordinary monitor window, not just the detached rehearsal.
    settings = monitor.MonitorSettings(tmp_path / "unused", tmp_path, "5d", "1m", True, "")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(monitor, "fetch_intraday_frame", lambda *a, **kw: candle(next_minute))
        results, notifications = monitor.process_position_window(
            restarted, {"AAA": position}, position, settings=settings, since=cursor,
            currency_rate=rate, timestamp=(next_minute + timedelta(minutes=1)).isoformat(),
            run_id="restart",
        )
    assert [r.status for r in results] == ["HOLD"] and not notifications
    assert [tuple(restarted[name].values) for name in (OPEN, LOG, EVENTS, UPDATES)] == before
    assert monitor._hold_totals(restarted, 1000 * rate) == expected
    restarted.close()
    guarded = attempt(edited, start=next_minute)
    assert guarded.status == "ALREADY_RECORDED" and guarded.snapshot == edited


@pytest.mark.parametrize("change", [
    "wrong_id", "duplicate", "stale", "orphan", "mismatch", "one_share",
    "same_bar_stop", "target_two", "gap", "edited_note_only",
])
def test_unresolved_or_out_of_scope_inputs_never_publish_partial(change):
    original = fixture()
    source, bar = original, candle()
    if change == "wrong_id":
        source = fixture(identity="reopened-aaa")
    elif change == "one_share":
        source = fixture(quantity=1)
    elif change == "same_bar_stop":
        bar = candle(low=94)
    elif change == "target_two":
        bar = candle(high=121)
    elif change == "gap":
        bar = candle(START - timedelta(minutes=1))
    else:
        wb = openpyxl.load_workbook(BytesIO(original))
        if change == "duplicate":
            wb[OPEN].append(list(wb[OPEN].values)[-1])
        elif change == "stale":
            wb[OPEN]["T3"] = "changed since checkout"
        elif change == "orphan":
            wb[EVENTS].append([START.isoformat(), "run", "AAA", "TAKE_PARTIAL_PROFIT"])
        elif change == "mismatch":
            wb[UPDATES]["G2"] = 0
        elif change == "edited_note_only":
            wb[OPEN]["N3"] = "partial without evidence"
        source = encode(wb)
    result = attempt(source, original=original if change == "stale" else None, bar=bar)
    assert result.status in {"UNRESOLVED", "STALE", "NOT_A_PARTIAL", "BASELINE_MISMATCH",
                             "UNSUPPORTED_WINDOW"}
    assert result.snapshot == source


@pytest.mark.parametrize("failure", ["half_journal", "pre_save", "post_save"])
def test_failed_copy_discarded_before_clean_retry(monkeypatch, failure):
    source = fixture()
    before = hashlib.sha256(source).hexdigest()
    save = monitor.save_workbook_atomically

    def interrupt(*args, **kwargs):
        if failure == "post_save":
            book, path = args
            book[UPDATES]["G3"].value = 0
            save(book, path)
            return
        if failure == "half_journal":
            assert args[0][EVENTS].max_row == 2 and args[0][LOG].max_row == 3
        raise OSError("synthetic interruption")

    with monkeypatch.context() as patch:
        target = "append_trade_log_row" if failure == "half_journal" else "save_workbook_atomically"
        patch.setattr(monitor, target, interrupt)
        with pytest.raises((OSError, ValueError), match="interruption|receipt"):
            attempt(source)
    assert hashlib.sha256(source).hexdigest() == before
    retry = attempt(source)
    assert retry.status == "VERIFIED_COPY"
    assert attempt(retry.snapshot).status == "ALREADY_RECORDED"


def test_reopened_ticker_has_no_old_partial_or_cursor(tmp_path):
    saved = attempt(fixture()).snapshot
    book = openpyxl.load_workbook(BytesIO(saved))
    # Close the first identity before the actual reentry.
    closed = (START + timedelta(minutes=3)).isoformat()
    book[LOG].append([closed, "TAKE_PROFIT", "AAA", None, 120, 3, 1, 0, 360, 0, 360]
                     + [None] * 8 + ['{"trade_id":"lot-a"}', "lot-a"])
    next_entry = (START + timedelta(minutes=5)).isoformat()
    metadata = json.dumps({"trade_id": "lot-b", "position_size": 5})
    new = ["AAA", next_entry, 100, 100, 5, 95, 110, 120, "OPEN", 0, 0, 500, 25,
           "Partial comment inherited from old notes", None, None, None, metadata]
    for col, value in enumerate(new, 1):
        book[OPEN].cell(3, col).value = value
    book[LOG].append([next_entry, "BUY_SIMULATED", "AAA", 100, None, 5, 1, 500, 0, 500, 0]
                     + [None] * 8 + [metadata, "lot-b"])
    book = openpyxl.load_workbook(BytesIO(encode(book)))
    try:
        for reader in (monitor, scanner):
            current = reader.read_open_positions(book)
            assert current["AAA"]["partial_taken"] is False
            assert "AAA" not in monitor.read_last_event_times(book, current)
        start = START + timedelta(minutes=6)
        event = monitor.monitor_position(
            current["AAA"], settings=monitor.MonitorSettings(tmp_path / "unused", tmp_path, "5d", "1m", False, ""),
            since=None, currency_rate=1, frame_cache={"AAA": candle(start)},
            as_of=start + timedelta(minutes=1),
        ).event
        assert (event.action, event.quantity, event.trade_id) == ("TAKE_PARTIAL_PROFIT", 2, "lot-b")
    finally:
        book.close()


def test_missing_event_history_is_unknown_not_guessed_from_legacy_notes():
    book = openpyxl.load_workbook(BytesIO(fixture()))
    del book[EVENTS]
    book[OPEN]["N3"] = "Partial fill from an earlier workbook"
    for reader in (monitor, scanner):
        positions = reader.read_open_positions(book)
        assert positions["AAA"]["partial_taken"] is None
        with pytest.raises(monitor.UnsafeHoldings):
            reader.require_linked_partials(positions)
    book.close()

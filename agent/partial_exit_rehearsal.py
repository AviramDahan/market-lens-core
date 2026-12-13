"""Detached TP1 persistence rehearsal for synthetic workbook bytes.

No operator entry point, tracker path, notification, live feed or promotion.
A snapshot digest is a stale-request check, NOT a cross-process writer lock.
Only the single regular-session bar immediately after the baseline is covered.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from openpyxl import load_workbook

from agent import position_monitor as monitor
from app.execution import sell_fill
from app.holding_marks import HoldingMark, apply_holding_marks
from app.journal_evidence import EVENTS, LOG, State


OPEN = "Open Positions"
UPDATES = "Update Log"


@dataclass(frozen=True)
class Rehearsal:
    status: str
    snapshot: bytes = field(repr=False)


def _rows(ws: Any) -> tuple[tuple[Any, ...], ...]:
    # Journal appends can extend the worksheet's width. Normalize only blank
    # trailing cells, keeping gaps and every physical row in its original place.
    def trim(row):
        while row and row[-1] in (None, ""):
            row = row[:-1]
        return row

    return tuple(trim(row) for row in ws.values)


def _proof(data: bytes, row: int) -> str:
    report = monitor._journal_shadow(BytesIO(data))
    if report["missing_journals"] or report["unattributed"]:
        return "UNKNOWN"
    item = next((r for r in report["rows"] if r["row"] == row), None)
    if item and item["state"] == State.MATCHED_TP1.value:
        # Even when a later edit erased the legacy Notes signal, never repeat.
        return State.MATCHED_TP1.value
    if item and item["state"] == State.BUY_ONLY.value and item["comparison"] == "AGREE":
        return State.BUY_ONLY.value
    return "UNKNOWN"


def rehearse_partial(
    snapshot: bytes, *, expected_sha256: str, row: int, ticker: str, trade_id: str,
    bar: Any, observed: datetime,
) -> Rehearsal:
    """Return a verified detached copy, or unchanged input on a blocked transition.

    Exceptions discard the entire candidate, including any half-written journal.
    """
    if type(snapshot) is not bytes or type(row) is not int or row < 2:
        raise ValueError("Expected snapshot bytes and physical holding row")
    wb = load_workbook(BytesIO(snapshot), data_only=False)
    try:
        if row > wb[OPEN].max_row:
            return Rehearsal("UNRESOLVED", snapshot)
        old = tuple(cell.value for cell in wb[OPEN][row])
        if (len(old) < 18 or not ticker or old[0] != ticker or old[8] != "OPEN"
                or not trade_id
                or monitor.parse_decision_json(old[17]).get("trade_id") != trade_id):
            return Rehearsal("UNRESOLVED", snapshot)
        proof = _proof(snapshot, row)
        if proof == State.MATCHED_TP1.value:
            return Rehearsal("ALREADY_RECORDED", snapshot)
        if proof != State.BUY_ONLY.value:
            return Rehearsal("UNRESOLVED", snapshot)
        if hashlib.sha256(snapshot).hexdigest() != expected_sha256:
            return Rehearsal("STALE", snapshot)

        if old[13] is not None and (not isinstance(old[13], str) or old[13].startswith("=")):
            return Rehearsal("UNRESOLVED", snapshot)
        settings = monitor.read_settings(wb)
        currency = settings["budget_currency"]
        if currency not in {"USD", "ILS"}:
            raise ValueError("Unknown currency")
        rate = 1.0 if currency == "USD" else settings["usd_ils_rate"]
        capital = settings[f"starting_capital_{currency.lower()}"]
        # Require an unchanged valid mark, original plan, exact ID, existing
        # amounts and cost model before allowing either journal to advance.
        check = HoldingMark(row, ticker, trade_id, old[3], old)
        if apply_holding_marks(wb, [check], currency_rate=rate)[0].status != "UNCHANGED":
            return Rehearsal("UNRESOLVED", snapshot)
        baseline = monitor._hold_totals(wb, capital)
        original = {name: _rows(wb[name]) for name in (OPEN, LOG, EVENTS, UPDATES)}
        previous = original[UPDATES][-1]
        if len(previous) < 9 or previous[5:9] != baseline:
            return Rehearsal("BASELINE_MISMATCH", snapshot)
        if observed.tzinfo is None or len(bar) != 1 or bar.index.tz is None:
            return Rehearsal("UNSUPPORTED_WINDOW", snapshot)
        observed = monitor.ensure_utc(observed)
        start = observed - timedelta(minutes=1)
        if (start.second or start.microsecond or bar.index[0] != start
                or monitor.ensure_utc(datetime.fromisoformat(str(previous[0]))) != start
                or not monitor.is_regular_session_bar(bar.index[0])):
            return Rehearsal("UNSUPPORTED_WINDOW", snapshot)

        with TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "detached.xlsx"
            config = monitor.MonitorSettings(path, root, "5d", "1m", True, "")
            position = dict(
                ticker=ticker, entry_date=old[1], entry_price=old[2], current_price=old[3],
                quantity=old[4], stop_loss=old[5], target_1=old[6], target_2=old[7],
                notes=old[13], screenshot=old[14], chart_url=old[15],
                selection_context=old[16], decision_json=old[17], partial_taken=False,
            )
            result = monitor.monitor_position(
                position, settings=config, since=None, currency_rate=rate,
                frame_cache={ticker.upper(): bar}, as_of=observed,
            )
            event = result.event
            if (not event or event.action != "TAKE_PARTIAL_PROFIT" or event.trade_id != trade_id
                    or event.quantity != max(1, old[4] // 2) or event.quantity >= old[4]):
                return Rehearsal("NOT_A_PARTIAL", snapshot)
            price = sell_fill(position, event.action, old[6])[0]
            credit = round(event.quantity * price * rate, 2)
            if (not math.isfinite(credit) or credit <= 0 or event.cash_in != credit
                    or price != event.trigger_price):
                raise ValueError("Inconsistent proceeds")
            timestamp = observed.isoformat()
            run_id = observed.strftime("shadow_tp1_%Y%m%d_%H%M%S")
            monitor.apply_event(wb, {ticker: position}, position, event, timestamp, run_id, rate)
            remaining = old[4] - event.quantity
            stop_fill = sell_fill(position, "EXIT_STOP", old[2])[0]
            risk = round(max(0.0, old[2] - stop_fill) * remaining * rate, 2)
            exposure = round(remaining * price * rate, 2)
            totals = (round(baseline[0] + credit, 2), round(baseline[1] - old[11] + exposure, 2),
                      round(baseline[2] - old[12] + risk, 2), baseline[3])
            notes = " ".join(filter(None, (old[13], position["notes"])))
            updates = {
                4: price, 5: remaining, 6: old[2], 10: position["unrealized_usd"],
                11: position["unrealized_ils"], 12: exposure, 13: risk,
                14: notes, 18: position["decision_json"],
            }
            expected = list(old)
            if any(isinstance(v, str) and len(v) > 32767 for v in updates.values()):
                raise ValueError("Oversize holding metadata")
            for column, value in updates.items():
                wb[OPEN].cell(row, column).value = value
                expected[column - 1] = value
            if monitor._hold_totals(wb, capital) != totals:
                raise ValueError("Unexpected cash or holdings delta")
            summary = monitor.write_summary(
                settings=config, run_id=run_id, timestamp=timestamp, results=[result],
                cash=totals[0], exposure=totals[1], open_risk=totals[2], currency=currency,
            )
            monitor.append_update_log(
                wb, timestamp=timestamp, run_id=run_id, tickers=[ticker], actions=[event],
                cash=totals[0], exposure=totals[1], open_risk=totals[2],
                open_positions=totals[3], summary_path=summary,
            )
            monitor.save_workbook_atomically(wb, path)
            candidate = path.read_bytes()
    finally:
        wb.close()

    saved = load_workbook(BytesIO(candidate), read_only=True, data_only=False)
    try:
        if (_proof(candidate, row) != State.MATCHED_TP1.value
                or monitor._hold_totals(saved, capital) != totals):
            raise ValueError("Missing partial evidence or inconsistent persisted amounts")
        appended = {}
        for name in (LOG, EVENTS, UPDATES):
            records = _rows(saved[name])
            if records[:-1] != original[name] or records[-1][0] != timestamp:
                raise ValueError("Journal was not append-only")
            appended[name] = records[-1]
        if (appended[UPDATES][1] != run_id or appended[UPDATES][5:9] != totals
                or appended[EVENTS][1] != run_id or appended[EVENTS][4] != event.triggered_at
                or appended[LOG][10] != credit or appended[LOG][4] != price):
            raise ValueError("Unverified update receipt")
        expected_rows = list(original[OPEN])
        expected_rows[row - 1] = tuple(expected[:len(expected_rows[row - 1])])
        if _rows(saved[OPEN]) != tuple(expected_rows):
            raise ValueError("Holding row changed unexpectedly")
    finally:
        saved.close()
    return Rehearsal("VERIFIED_COPY", candidate)

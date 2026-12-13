"""Read-only identity evidence from headerless, values-only workbook rows.

This is not an execution gate. BUY_ONLY describes the indexed evidence, not
permission to sell. No backfill, financial repair, or workbook I/O occurs here.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any


class State(str, Enum):
    BUY_ONLY = "BUY_ONLY"
    MATCHED_TP1 = "MATCHED_TP1"
    UNKNOWN = "UNKNOWN"
    CONFLICT = "CONFLICT"


Reference = tuple[str, int]
Row = Sequence[Any]
LOG = "Trade Log"
EVENTS = "Position Events"
BUY = "BUY_SIMULATED"
TP1 = "TAKE_PARTIAL_PROFIT"
TERMINAL = {"EXIT_STOP", "TAKE_PROFIT"}


@dataclass(frozen=True)
class Evidence:
    state: State
    reason: str
    rows: tuple[Reference, ...] = ()
    triggered_at: datetime | None = None


@dataclass(frozen=True)
class _Record:
    ref: Reference
    ticker: str
    action: str
    recorded: datetime | None
    triggered: datetime | None
    quantity: int | None
    price: Decimal | None
    cash_in: Decimal | None
    identity_error: str


def _utc(value: Any) -> datetime | None:
    try:
        if isinstance(value, str) and len(value) >= 16 and value[10] in "T ":
            value = datetime.fromisoformat(value)
        if isinstance(value, datetime):
            if value.tzinfo is None:
                return value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        pass
    return None


def _positive(value: Any) -> Decimal | None:
    try:
        number = Decimal(str(value))
        return number if number.is_finite() and number > 0 else None
    except (InvalidOperation, ValueError):
        return None


def _quantity(value: Any) -> int | None:
    number = _positive(value)
    if number is None or number > 2**53 - 1 or number != number.to_integral_value():
        return None
    return int(number)


def _text(value: Any) -> str:
    return value.strip().upper() if isinstance(value, str) else ""


def _valid_id(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


def _identities(column: Any, metadata: Any) -> tuple[set[str], str]:
    candidates = [column]
    error = ""
    if metadata not in (None, ""):
        try:
            parsed = json.loads(metadata, object_pairs_hook=_unique_object)
            if not isinstance(parsed, dict):
                raise ValueError("Invalid metadata")
            candidates.append(parsed.get("trade_id"))
        except (ValueError, TypeError, RecursionError):
            error = "invalid_metadata"
    if any(v not in (None, "") and not _valid_id(v) for v in candidates):
        error = "invalid_id"
    ids = {v for v in candidates if _valid_id(v)}
    return ids, "conflicting_ids" if len(ids) > 1 else error


class JournalIndex:
    """Index each row once. An ambiguous symbol can veto, never establish, a match."""

    def __init__(self, trade_rows: Iterable[Row], event_rows: Iterable[Row]):
        self._by_id: dict[str, list[_Record]] = defaultdict(list)
        self._unidentified: dict[str, list[_Record]] = defaultdict(list)
        unattributed = []
        for sheet, rows in ((LOG, trade_rows), (EVENTS, event_rows)):
            event = sheet == EVENTS
            for number, row in enumerate(rows, 2):
                if not isinstance(row, Sequence) or isinstance(row, (str, bytes)):
                    unattributed.append((sheet, number))
                    continue
                if all(value in (None, "") for value in row):
                    continue
                cells = tuple(row[:21]) + (None,) * max(0, 21 - len(row))
                action = _text(cells[3 if event else 1])
                if action.startswith("VOID"):
                    continue
                if event:
                    ids, error = _identities(cells[15], None)
                else:
                    ids, error = _identities(cells[20], cells[19])
                price_column = 5 if event else (3 if action == BUY else 4)
                record = _Record(
                    (sheet, number), _text(cells[2]), action, _utc(cells[0]),
                    _utc(cells[4]) if event else None, _quantity(cells[9 if event else 5]),
                    _positive(cells[price_column]), _positive(cells[10]), error,
                )
                if ids:
                    for identity in ids:
                        self._by_id[identity].append(record)
                elif record.ticker:
                    self._unidentified[record.ticker].append(record)
                else:
                    unattributed.append(record.ref)
        # No safe lot attribution exists. Report these to the caller, not as
        # evidence against every unrelated lot in the workbook.
        self.unattributed = tuple(unattributed)

    def for_open_lot(
        self, *, trade_id: str, ticker: str, entered_at: datetime | str,
        entry_price: Any, remaining_quantity: Any,
    ) -> Evidence:
        """Check journal agreement, not pricing policy, execution authority or account totals."""
        symbol, entry = _text(ticker), _utc(entered_at)
        price, remaining = _positive(entry_price), _quantity(remaining_quantity)
        if not _valid_id(trade_id) or not symbol or not entry or not price or not remaining:
            return Evidence(State.UNKNOWN, "invalid_lot")
        records = self._by_id.get(trade_id, ())
        refs = tuple(r.ref for r in records)
        if any(r.identity_error == "conflicting_ids" for r in records):
            return Evidence(State.CONFLICT, "conflicting_ids", refs)
        if any(r.ticker and r.ticker != symbol for r in records):
            return Evidence(State.CONFLICT, "ticker_mismatch", refs)
        if any(r.action in TERMINAL for r in records):
            return Evidence(State.CONFLICT, "terminal_for_open_lot", refs)
        if any(r.identity_error or not r.ticker or not r.recorded or not r.quantity
               or not r.price or r.action not in (BUY, TP1)
               or (r.ref[0] == EVENTS and r.action != TP1) for r in records):
            return Evidence(State.UNKNOWN, "invalid_record", refs)

        buys = [r for r in records if r.action == BUY]
        exits = [r for r in records if r.action == TP1 and r.ref[0] == LOG]
        events = [r for r in records if r.ref[0] == EVENTS]
        if max(len(buys), len(exits), len(events)) > 1:
            return Evidence(State.CONFLICT, "duplicate_evidence", refs)
        if not buys:
            return Evidence(State.UNKNOWN, "missing_buy", refs)
        buy = buys[0]
        if buy.recorded != entry or buy.price != price:
            return Evidence(State.CONFLICT, "entry_mismatch", refs)
        ambiguous = tuple(
            r.ref for r in self._unidentified.get(symbol, ())
            if r.recorded is None or r.recorded >= entry
            or (r.triggered is not None and r.triggered >= entry)
        )
        if ambiguous:
            return Evidence(State.UNKNOWN, "unidentified_history", refs + ambiguous)
        if not exits and not events:
            if buy.quantity != remaining:
                return Evidence(State.CONFLICT, "quantity_mismatch", refs)
            return Evidence(State.BUY_ONLY, "no_matched_exit", refs)
        # A legacy scanner exit may have no event. Never invent a bar cursor.
        if not exits or not events:
            return Evidence(State.UNKNOWN, "unpaired_tp1", refs)
        sale, event = exits[0], events[0]
        if not event.triggered or not sale.cash_in or not event.cash_in:
            return Evidence(State.UNKNOWN, "incomplete_tp1", refs)
        if (sale.ref[1] <= buy.ref[1] or sale.recorded != event.recorded
                or not entry <= event.triggered <= event.recorded):
            return Evidence(State.CONFLICT, "chronology_mismatch", refs)
        if (sale.quantity != event.quantity or sale.price != event.price
                or sale.cash_in != event.cash_in or buy.quantity != remaining + sale.quantity
                or sale.quantity != max(1, buy.quantity // 2)):
            return Evidence(State.CONFLICT, "tp1_mismatch", refs)
        return Evidence(State.MATCHED_TP1, "paired_journals", refs, event.triggered)


def compare_open_rows(
    index: JournalIndex, rows: Iterable[Row], *, complete: bool,
) -> list[dict[str, Any]]:
    """Observe per physical row, never collapse positions by symbol or infer a missing ID.

    Only compare the legacy Notes indication with the journal evidence. The
    result is not an execution decision, a balance, or a complete data audit.
    """
    lots = []
    symbols: Counter[str] = Counter()
    identities: Counter[str] = Counter()
    for number, row in enumerate(rows, 2):
        if all(value in (None, "") for value in row):
            continue
        cells = tuple(row[:18]) + (None,) * max(0, 18 - len(row))
        ticker = _text(cells[0])
        ids, error = _identities(None, cells[17])
        identity = next(iter(ids), "")
        if ticker:
            symbols[ticker] += 1
        if identity:
            identities[identity] += 1
        lots.append((number, cells, ticker, identity, error))

    report = []
    for number, cells, ticker, identity, error in lots:
        if identities[identity] > 1 or symbols[ticker] > 1:
            evidence = Evidence(State.CONFLICT, "duplicate_open_lot")
        elif error or not identity:
            evidence = Evidence(State.UNKNOWN, error or "missing_trade_id")
        elif not complete:
            evidence = Evidence(State.UNKNOWN, "missing_journal")
        else:
            evidence = index.for_open_lot(
                trade_id=identity, ticker=ticker, entered_at=cells[1],
                entry_price=cells[2], remaining_quantity=cells[4],
            )
        notes_partial = "partial" in str(cells[13] or "").lower()
        comparison = "UNRESOLVED"
        if evidence.state == State.MATCHED_TP1:
            comparison = "AGREE" if notes_partial else "JOURNAL_ONLY"
        elif evidence.state == State.BUY_ONLY:
            comparison = "NOTES_ONLY" if notes_partial else "AGREE"
        report.append({
            "row": number, "state": evidence.state.value, "reason": evidence.reason,
            "comparison": comparison, "evidence_rows": evidence.rows,
        })
    return report


def confirmed_partial_rows(workbook: Any, open_rows: Sequence[Row]) -> set[int]:
    """A one-way replay veto, never permission to sell or invent a cursor.

    Keep historical Notes protection in the readers when the two journals
    are missing, ambiguous or incomplete. Positive proof belongs to exactly
    one physical row and the original trade ID, not every use of its ticker.
    """
    if not open_rows or LOG not in workbook.sheetnames or EVENTS not in workbook.sheetnames:
        return set()
    index = JournalIndex(
        workbook[LOG].iter_rows(min_row=2, values_only=True),
        workbook[EVENTS].iter_rows(min_row=2, values_only=True),
    )
    return {
        item["row"] for item in compare_open_rows(index, open_rows, complete=True)
        if item["state"] == State.MATCHED_TP1.value
    }

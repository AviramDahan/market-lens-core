"""In-place publication for fully reconciled paper holdings on a private workbook.

A:R are application fields. A held trade keeps its physical address forever;
new identities append after the current physical tail. Ambiguity is not a
reason to rebuild the sheet. No workbook or external I/O in this module.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

from openpyxl.utils.cell import get_column_letter, range_boundaries

from app.holding_guard import UnsafeHoldings, invalid_holding_rows
from app.journal_evidence import (
    BUY, EVENTS, LOG, TERMINAL, TP1, JournalIndex, State, _identities, _quantity,
    compare_open_rows,
)
from app.workbook_retention import next_journal_row


OPEN = "Open Positions"
FIELDS = (
    "ticker", "entry_date", "entry_price", "current_price", "quantity", "stop_loss",
    "target_1", "target_2", "status", "unrealized_usd", "unrealized_ils", "exposure_ils",
    "risk_ils", "notes", "screenshot", "chart_url", "selection_context", "decision_json",
)

# Keep the existing table's structured-reference names and the sheet labels.
# Only the known, positional legacy pairs may differ.
LEGACY_HEADER_PAIRS = {
    "stop_loss": ("stop loss", "stop loss usd"),
    "target_1": ("target 1", "target 1 usd"),
    "target_2": ("target 2", "target 2 usd"),
    "unrealized_ils": ("unrealized p l ils", "unrealized p l"),
    "exposure_ils": ("exposure ils", "exposure"),
    "risk_ils": ("open risk ils", "risk"),
    "screenshot": ("last screenshot", "screenshot"),
}


def _compatible_header(index: int, table_label: str, sheet_label: Any) -> bool:
    if not isinstance(sheet_label, str) or not sheet_label.strip():
        return False
    if table_label == sheet_label:
        return True
    pair = tuple(" ".join(re.findall(r"[a-z0-9]+", label.lower()))
                 for label in (table_label, sheet_label))
    return pair == LEGACY_HEADER_PAIRS.get(FIELDS[index - 1])


class UnverifiedLayout(ValueError):
    """Do not publish this workbook, including any in-memory journal edits."""


def ledger_boundary(wb: Any) -> tuple[int, int]:
    """Capture the last populated log/event rows *before* evaluating this run."""
    return tuple(next_journal_row(wb[name]) - 1 if name in wb.sheetnames else 1
                 for name in (LOG, EVENTS))


def _identity(column, metadata):
    ids, problem = _identities(column, metadata)
    if problem or len(ids) != 1:
        raise UnverifiedLayout("An immutable, unambiguous trade ID is required")
    return next(iter(ids))


def _ledger(rows, boundary):
    """Require exact lot conservation on both sides of this run's journal boundary."""
    quantities, previous = Counter(), Counter()
    symbols, partials = {}, set()
    for number, row in enumerate(rows, 2):
        if all(v in (None, "") for v in row):
            continue
        if len(row) < 21:
            raise UnverifiedLayout("Incomplete trade journal")
        trade = _identity(row[20], row[19])
        action, ticker, quantity, outgoing, incoming = row[1], row[2], row[5], row[9], row[10]
        if (not row[0] or not ticker or type(quantity) is not int or not 0 < quantity < 2**53
                or any(type(v) not in (float, int) or not math.isfinite(v) or v < 0
                       for v in (outgoing, incoming))):
            raise UnverifiedLayout("Incomplete quantity or cash evidence")
        if action == BUY:
            if trade in symbols or not outgoing or incoming:
                raise UnverifiedLayout("Unverified entry")
            symbols[trade] = ticker
            quantities[trade] = quantity
        else:
            held = quantities[trade]
            if (symbols.get(trade) != ticker or not held or outgoing or not incoming
                    or action not in TERMINAL | {TP1}):
                raise UnverifiedLayout("Unverified exit")
            if action == TP1:
                if trade in partials or quantity != max(1, held // 2):
                    raise UnverifiedLayout("Unverified partial")
                partials.add(trade)
            elif quantity != held:
                raise UnverifiedLayout("Unverified terminal quantity")
            quantities[trade] -= quantity
        if number <= boundary:
            previous[trade] = quantities[trade]
    return +previous, +quantities


def linked_partials(wb: Any, rows: list[tuple[Any, ...]]) -> dict[int, bool]:
    """Return decisive TP1 state only. A missing key means blocked, not False.

    A paired exact trade always vetoes replay. Only a complete journal and
    consistent BUY quantity can establish a fresh TP1. Notes do neither.
    """
    if not rows or LOG not in wb.sheetnames or EVENTS not in wb.sheetnames:
        return {}
    trades = list(wb[LOG].iter_rows(min_row=2, values_only=True))
    index = JournalIndex(trades, wb[EVENTS].iter_rows(min_row=2, values_only=True))
    try:
        _, current = _ledger(trades, len(trades) + 1)
    except UnverifiedLayout:
        current = {}
    result = {}
    for item in compare_open_rows(index, rows, complete=True):
        number = item["row"]
        if item["state"] == State.MATCHED_TP1.value:
            result[number] = True
        elif item["state"] == State.BUY_ONLY.value and not index.unattributed:
            row = rows[number - 2]
            if current.get(_identity(None, row[17])) == _quantity(row[4]):
                result[number] = False
    return result


def require_linked_partials(positions: dict[str, dict[str, Any]]) -> None:
    """A read-only snapshot can retain unresolved lots; writers cannot use them."""
    issues = {p["_unresolved_tp1_row"]: "UNRESOLVED_TP1"
              for p in positions.values() if "_unresolved_tp1_row" in p}
    if issues:
        raise UnsafeHoldings(issues, {s: p for s, p in positions.items()
                                     if "_unresolved_tp1_row" not in p})


def _indexed(rows, trade_rows, event_rows, quantities):
    issues = invalid_holding_rows(rows)
    if issues:
        raise UnsafeHoldings(issues, {})
    index = JournalIndex(trade_rows, event_rows)
    lots = {}
    for item in compare_open_rows(index, rows, complete=True):
        number = item["row"]
        row = rows[number - 2]
        if (row[8] != "OPEN" or not isinstance(row[0], str) or not row[0].strip()
                or item["state"] not in (State.BUY_ONLY.value, State.MATCHED_TP1.value)):
            raise UnverifiedLayout(f"Unverified physical holding at row {number}")
        trade = _identity(None, row[17])
        lots[trade] = (number, row)
    if index.unattributed or {tid: int(row[4]) for tid, (_, row) in lots.items()} != dict(quantities):
        raise UnverifiedLayout("Journal and holdings do not account for the same lots")
    return lots


def _holding_table(ws):
    if ws.merged_cells.ranges or ws.auto_filter.ref or ws.protection.sheet or len(ws.tables) > 1:
        raise UnverifiedLayout("Unsupported structured holding layout")
    if not ws.tables:
        return None
    table = next(iter(ws.tables.values()))
    left, top, right, bottom = range_boundaries(table.ref)
    filter_ = table.autoFilter
    if ((left, top) != (1, 1) or right > len(FIELDS) or bottom < 2
            or table.headerRowCount != 1 or table.totalsRowCount or table.totalsRowShown
            or table.connectionId is not None or table.tableType not in (None, "worksheet")
            or table.sortState or vars(table).get("extLst")
            or (filter_ is not None and (filter_.ref != table.ref or filter_.filterColumn or filter_.sortState))
            or len(table.tableColumns) != right
            or any(not _compatible_header(index, column.name, ws.cell(1, index).value)
                   or column.calculatedColumnFormula
                   or column.totalsRowFormula or column.totalsRowFunction or column.xmlColumnPr
                   or column.queryTableFieldId is not None
                   for index, column in enumerate(table.tableColumns, 1))):
        raise UnverifiedLayout("Unsupported holding table metadata")
    return table, right, bottom


def write_open_positions(
    wb: Any, positions: dict[str, dict[str, Any]], *, boundary: tuple[int, int], monitor: bool = False,
) -> None:
    """First prove the entire layout and both projections, then edit only owned cells."""
    ws = wb[OPEN]
    table_layout = _holding_table(ws)
    old_rows = list(ws.iter_rows(min_row=2, values_only=True))
    trade_rows = list(wb[LOG].iter_rows(min_row=2, values_only=True))
    event_rows = (list(wb[EVENTS].iter_rows(min_row=2, values_only=True))
                  if EVENTS in wb.sheetnames else [])
    log_end, events_end = boundary
    if not 1 <= log_end <= len(trade_rows) + 1 or not 1 <= events_end <= len(event_rows) + 1:
        raise UnverifiedLayout("Invalid ledger boundary")
    if monitor:
        sales = [r for r in trade_rows[log_end-1:] if any(v not in (None, "") for v in r)]
        events = [r for r in event_rows[events_end-1:] if any(v not in (None, "") for v in r)]
        # A terminal removes its open row, so it cannot be checked by the
        # remaining-lot journal index. Verify the monitor's two append streams.
        if len(sales) != len(events) or any(
            (sale[0], sale[1], sale[2], sale[4], sale[5], sale[10], sale[20])
            != (event[0], event[3], event[2], event[5], event[9], event[10], event[15])
            for sale, event in zip(sales, events)
        ):
            raise UnverifiedLayout("Monitor journals disagree")
    previous, current = _ledger(trade_rows, log_end)
    original = _indexed(old_rows, trade_rows[:log_end-1], event_rows[:events_end-1], previous)
    if table_layout and any(number > table_layout[2] for number, _ in original.values()):
        raise UnverifiedLayout("Existing holdings fall outside the holding table")
    desired = []
    for symbol, position in positions.items():
        if symbol != position["ticker"]:
            raise UnverifiedLayout("Position key mismatch")
        row = tuple(position.get(name, "") for name in FIELDS)
        if any(isinstance(v, str) and (v.startswith("=") or len(v) > 32767) for v in row):
            raise UnverifiedLayout("Unsupported formula or oversize holding value")
        desired.append(row)
    proposed = _indexed(desired, trade_rows, event_rows, current)
    edits = []
    for trade, (number, row) in original.items():
        cells = ws[number]
        if any(cell.data_type == "f" for cell in cells[:18]):
            raise UnverifiedLayout(f"Formula in managed columns at row {number}")
        if trade not in proposed:
            # Never orphan an extension, annotation or link on a cleared row.
            if (any(v not in (None, "") for v in row[18:])
                    or any(cell.comment or cell.hyperlink for cell in cells)):
                raise UnverifiedLayout(f"Cannot safely retire annotated row {number}")
            edits.append((number, (None,) * 18))
    original_tail = tail = ws.max_row
    for trade, (_, values) in proposed.items():
        if trade in original:
            number = original[trade][0]
        else:
            tail += 1
            number = tail
        edits.append((number, values))
    if tail > 1048576:
        raise UnverifiedLayout("Holding sheet is full")

    if table_layout and tail > original_tail:
        table, right, bottom = table_layout
        # Preserve the table identity and existing range; include rows appended at the tail.
        if tail > bottom:
            table.ref = f"A1:{get_column_letter(right)}{tail}"
            if table.autoFilter is not None:
                table.autoFilter.ref = table.ref

    for number, values in edits:
        for column, value in enumerate(values, 1):
            cell = ws.cell(number, column)
            if cell.value != value and (cell.value, value) not in ((None, ""), ("", None)):
                cell.value = value

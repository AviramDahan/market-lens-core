"""Inert mark-only persistence for an already loaded, private workbook copy.

Only the offline monitor rehearsal calls this module. Supply a validated mark
and the physical A:R row seen when requesting it, hold the writer lock, check
the tracker revision and publish atomically. This is not an exit/entry path.
"""

from __future__ import annotations

import json
import math
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from app.execution import EXECUTION_VERSION
from app.journal_evidence import EVENTS, LOG, JournalIndex, State, compare_open_rows
from app.strategy import refresh_strategy_position


POSITIONS = "Open Positions"
# These five numeric values are the only cells this adapter can write.
MARK_COLUMNS = {
    4: "current_price", 10: "unrealized_usd", 11: "unrealized_ils",
    12: "exposure_ils", 13: "risk_ils",
}


@dataclass(frozen=True)
class HoldingMark:
    row: int
    ticker: str
    trade_id: str
    price: float
    before: tuple[Any, ...] = field(repr=False)


@dataclass(frozen=True)
class MarkResult:
    row: int
    status: str
    reason: str


def _number(value: Any) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _marked(row: tuple[Any, ...], price: float, rate: float) -> tuple[Any, ...]:
    # Use the existing frozen fill model on an isolated projection. Never
    # serialize the projection over the original row or its extra columns.
    position = {
        "entry_price": row[2], "quantity": row[4], "stop_loss": row[5],
        "exposure_ils": row[11], "decision_json": row[17],
    }
    refresh_strategy_position(position, price, rate)
    values = list(row)
    for column, field_name in MARK_COLUMNS.items():
        value = position[field_name]
        if not _number(value):
            raise ValueError("Non-finite calculated mark")
        values[column - 1] = value
    if values[11] <= 0:
        raise ValueError("Invalid exposure")
    return tuple(values)


def _target(
    request: HoldingMark, current: tuple[Any, ...], state: str, rate: float,
) -> tuple[Any, ...]:
    before = request.before[:18]
    if len(before) != 18 or before[8] != "OPEN" or request.ticker != before[0]:
        raise ValueError("Invalid original holding")
    if not _number(request.price) or request.price <= 0 or round(request.price, 4) != request.price:
        raise ValueError("Unsupported mark")
    for row in (before, current):
        if not all(_number(row[i]) for i in (2, 3, 4, 5, 6, 7, 9, 10, 11, 12)):
            raise ValueError("Non-numeric or formula-backed holding")
    entry, old_price, quantity, stop, first, second = before[2:8]
    if (not 0 < stop <= entry < first < second or old_price <= 0
            or quantity <= 0 or int(quantity) != quantity
            or (state == State.MATCHED_TP1.value) != (stop == entry)):
        raise ValueError("Ambiguous holding plan")
    metadata = json.loads(before[17])
    if (not isinstance(metadata, dict) or request.trade_id != metadata.get("trade_id")
            or metadata.get("execution_model_version") not in (None, EXECUTION_VERSION)):
        raise ValueError("Unexpected identity or cost model")
    if _marked(before, old_price, rate) != before:
        raise ValueError("Do not silently repair existing amounts")
    return _marked(before, request.price, rate)


def apply_holding_marks(
    workbook: Any, requests: list[HoldingMark], *, currency_rate: float,
) -> list[MarkResult]:
    """Compare and patch eligible marks in place without rebuilding a sheet.

    Results preserve request order. Unknowns and contradictions are skipped,
    never interpreted as empty positions or as proof that a sale is due.
    Discard the private copy if an unexpected workbook error propagates.
    """
    if (not _number(currency_rate) or currency_rate <= 0
            or not {POSITIONS, LOG, EVENTS}.issubset(workbook.sheetnames)
            or workbook.read_only or workbook.write_only or workbook.data_only
            or workbook[POSITIONS].protection.sheet):
        return [MarkResult(r.row, "SKIPPED", "unavailable") for r in requests]
    sheet = workbook[POSITIONS]
    rows = list(sheet.iter_rows(min_row=2, max_col=18, values_only=True))
    index = JournalIndex(
        workbook[LOG].iter_rows(min_row=2, values_only=True),
        workbook[EVENTS].iter_rows(min_row=2, values_only=True),
    )
    evidence = {e["row"]: e for e in compare_open_rows(index, rows, complete=True)}
    counts = Counter(r.row for r in requests)
    results = []
    writes = []
    for request in requests:
        row = request.row
        if type(row) is not int or counts[row] != 1 or row not in evidence:
            results.append(MarkResult(row, "SKIPPED", "ambiguous_row"))
            continue
        item = evidence[row]
        if item["comparison"] != "AGREE":
            results.append(MarkResult(row, "SKIPPED", "unresolved_evidence"))
            continue
        current = rows[row - 2]
        try:
            target = _target(request, current, item["state"], currency_rate)
        except (TypeError, ValueError, KeyError, OverflowError, RecursionError):
            results.append(MarkResult(row, "SKIPPED", "invalid_snapshot"))
            continue
        if current == target:
            results.append(MarkResult(row, "UNCHANGED", "already_marked"))
        elif current != request.before[:18]:
            results.append(MarkResult(row, "SKIPPED", "stale_snapshot"))
        else:
            for column in MARK_COLUMNS:
                if current[column - 1] != target[column - 1]:
                    writes.append((sheet.cell(row, column), target[column - 1]))
            results.append(MarkResult(row, "APPLIED", "validated_mark"))

    # No workbook changes until the entire batch has been classified.
    undo = []
    try:
        for cell, value in writes:
            undo.append((cell, cell.value))
            cell.value = value
    except Exception:
        for cell, old_value in reversed(undo):
            cell.value = old_value
        raise
    return results

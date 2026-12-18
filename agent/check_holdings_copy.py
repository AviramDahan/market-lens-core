"""Conservative preflight for an isolated XLSX copy, never a monitor or migration.

Run: python -B -m agent.check_holdings_copy --isolated-copy /offline/compatibility-copy.xlsx
No default input. A PASS is workbook evidence only, never authority to send or write.
"""
from __future__ import annotations

import json
import math
import sys
import warnings
from collections import Counter
from io import BytesIO
from pathlib import Path
from xml.etree.ElementTree import iterparse
from zipfile import ZipFile

from app.holding_guard import invalid_holding_rows
from app.journal_evidence import BUY, EVENTS, LOG, TP1, _utc
from app.physical_holdings import OPEN, UnverifiedLayout, _identity, _indexed, _ledger
from app.workbook_retention import DEFAULT_TRACKER_REWRITE_BYTES

MAX_EXPANDED_BYTES = 256 * 1024**2
MAX_GRID_CELLS = 2_000_000
SHEET_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def _grid_over_budget(archive):
    from openpyxl.utils.cell import coordinate_to_tuple

    # Count actual coordinates before the normal decoder creates cell objects.
    # The optional worksheet dimension can be absent or understate the grid.
    total = 0
    for member in archive.infolist():
        if not member.filename.startswith("xl/worksheets/") or not member.filename.endswith(".xml"):
            continue
        height, width, populated = 0, 0, 0
        with archive.open(member) as stream:
            stack = []
            for event, element in iterparse(stream, events=("start", "end")):
                if event == "start":
                    stack.append(element)
                    continue
                if element.tag == SHEET_NS + "c":
                    y, x = coordinate_to_tuple(element.attrib["r"])
                    height, width = max(height, y), max(width, x)
                    populated += 1
                    if total + max(height * width, populated) > MAX_GRID_CELLS:
                        return True
                stack.pop()
                if stack:
                    stack[-1].remove(element)
                element.clear()
        total += max(height * width, populated)
    return False


def _populated(rows):
    return [row for row in rows if any(v not in (None, "") for v in row)]


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _journal_pairs(trades, events):
    # _indexed validates open lots. Also reject unpaired historical TP1s on
    # closed lots. A scanner terminal exit need not have a monitor event.
    entries, sales = {}, Counter()
    for r in trades:
        identity, recorded = _identity(r[20], r[19]), _utc(r[0])
        price = r[3] if r[1] == BUY else r[4]
        if not recorded or not _number(price) or price <= 0:
            return False
        if r[1] == BUY:
            entries[identity] = recorded
        else:
            if recorded < entries[identity]:
                return False
            sales[identity, r[1], r[2], recorded, price, r[5], r[10]] += 1
    for r in events:
        if len(r) < 16 or not all(_number(r[i]) for i in (5, 9, 10)):
            return False
        recorded, triggered = _utc(r[0]), _utc(r[4])
        key = (r[15], r[3], r[2], recorded, r[5], r[9], r[10])
        if not sales[key] or not triggered or not entries[r[15]] <= triggered <= recorded:
            return False
        sales[key] -= 1
    return not any(count for key, count in sales.items() if key[1] == TP1)


def _balances(sheets, trades, holdings):
    pairs = [(r[0], r[1]) for r in sheets["Settings"] if r[0] in {
        "budget_currency", "starting_capital_usd", "starting_capital_ils", "usd_ils_rate"
    }]
    config = dict(pairs)
    currency = config.get("budget_currency")
    if len(config) != len(pairs) or currency not in {"USD", "ILS"}:
        return False
    capital = config.get(f"starting_capital_{currency.lower()}")
    rate = 1 if currency == "USD" else config.get("usd_ils_rate")
    if (not _number(capital) or capital <= 0 or not _number(rate) or rate <= 0
            or (currency == "ILS" and config.get("starting_capital_usd"))):
        return False
    updates = _populated(sheets["Update Log"])
    if not updates or len(updates[-1]) < 9 or not _utc(updates[-1][0]):
        return False
    if any(_utc(r[0]) > _utc(updates[-1][0]) for r in trades):
        return False
    saved = updates[-1][5:9]
    if not all(_number(v) for v in saved) or type(saved[3]) is not int or saved[3] != len(holdings):
        return False
    if any(not _number(r[i]) for r in holdings for i in (11, 12)):
        return False
    actual = (round(capital - sum(r[9] for r in trades) + sum(r[10] for r in trades), 2),
              sum(r[11] for r in holdings), sum(r[12] for r in holdings))
    return all(math.isclose(a, b, rel_tol=0, abs_tol=1e-6) for a, b in zip(actual, saved))


def _check(book):
    required = {OPEN, LOG, EVENTS, "Update Log", "Settings"}
    missing = required - set(book.sheetnames)
    if missing:
        return {"MISSING_SHEETS": len(missing)}
    if sum(book[name].max_row * book[name].max_column for name in required) > MAX_GRID_CELLS:
        return {"CELL_BUDGET": 1}
    ws = book[OPEN]
    if ws.tables or ws.merged_cells.ranges or ws.auto_filter.ref or ws.protection.sheet:
        return {"CUSTOM_LAYOUT": 1}
    blockers = Counter()
    # Conservative: assume every holding may eventually need to be retired.
    # A comment alone can survive on a row with no visible values.
    for cells in ws.iter_rows(min_row=2):
        if any(cell.data_type == "f" for cell in cells[:18]):
            blockers["MANAGED_FORMULA"] += 1
        if (any(cell.value not in (None, "") for cell in cells[18:])
                or any(cell.comment or cell.hyperlink for cell in cells)):
            blockers["UNSAFE_RETIREMENT"] += 1
    sheets = {name: list(book[name].iter_rows(min_row=2, values_only=True)) for name in required}
    holdings, trades, events = sheets[OPEN], sheets[LOG], sheets[EVENTS]
    invalid = invalid_holding_rows(holdings)
    if invalid:
        blockers["INVALID_HOLDINGS"] = len(invalid)
        return blockers
    movements = _populated(trades)
    try:
        _, quantities = _ledger(trades, len(trades) + 1)
        _indexed(holdings, trades, events, quantities)
    except UnverifiedLayout:
        blockers["UNRECONCILED_LEDGER_OR_ID"] += 1
        return blockers
    if not _journal_pairs(movements, _populated(events)):
        blockers["UNPAIRED_HISTORY"] += 1
    if not _balances(sheets, movements, _populated(holdings)):
        blockers["UNVERIFIED_BALANCES"] += 1
    return blockers


def inspect_copy(path):
    from openpyxl import load_workbook

    if (path.name != "compatibility-copy.xlsx" or path.absolute() != path.resolve()
            or not path.is_file() or path.stat().st_nlink != 1 or "agent_tracker" in path.absolute().parts):
        return {"ISOLATED_COPY_REQUIRED": 1}
    with path.open("rb") as stream:
        data = stream.read(DEFAULT_TRACKER_REWRITE_BYTES)
    if len(data) >= DEFAULT_TRACKER_REWRITE_BYTES:
        return {"REWRITE_THRESHOLD": 1}
    with ZipFile(BytesIO(data)) as archive:
        if sum(item.file_size for item in archive.infolist()) > MAX_EXPANDED_BYTES:
            return {"EXPANDED_BYTE_BUDGET": 1}
        if _grid_over_budget(archive):
            return {"CELL_BUDGET": 1}
    # Normal in-memory cells are required for hyperlinks and comments. Only
    # bytes are passed to the decoder: no writable path or workbook save.
    book = load_workbook(BytesIO(data), data_only=False, keep_links=False)
    try:
        return _check(book)
    finally:
        book.close()


def main(args):
    blockers = {"ISOLATED_COPY_REQUIRED": 1}
    if len(args) == 2 and args[0] == "--isolated-copy":
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error")
                blockers = inspect_copy(Path(args[1]))
        except Exception:
            # No exception text, file names, row identifiers, or workbook values.
            blockers = {"UNREADABLE_OR_UNSUPPORTED": 1}
    print(json.dumps({"status": "BLOCKED" if blockers else "PASS", "blockers": blockers,
                      "not_assessed": ["HOST_PERMISSIONS", "OUTBOX_TRANSPORT"]}, sort_keys=True))
    return 2 if blockers else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

"""Guard the physical input before a ticker-keyed holdings rewrite."""
from __future__ import annotations

import math
from collections import Counter
from typing import Any


class UnsafeHoldings(ValueError):
    """No caller may persist a filtered projection as the complete portfolio."""

    def __init__(self, issues: dict[int, str], eligible: dict[str, dict[str, Any]]):
        super().__init__("Invalid holding rows: " + ", ".join(map(str, sorted(issues))))
        self.issues = issues
        self.eligible = eligible


def _valid_number(value: Any, *, quantity: bool = False, nonnegative: bool = True) -> bool:
    if isinstance(value, bool):
        return False
    try:
        number = float(value)
        if not math.isfinite(number) or (nonnegative and number < 0):
            return False
        # Match the actual loader. Neither int(True), int(1.5) nor float("nan")
        # may silently manufacture a smaller or different position.
        return not quantity or 0 < number <= 2**53 - 1 and number == int(value)
    except (ValueError, TypeError, OverflowError):
        return False


def invalid_holding_rows(rows: list[tuple[Any, ...]]) -> dict[int, str]:
    """Identify each bad physical row; never collapse a second holding by symbol."""
    nonempty = {i: row for i, row in enumerate(rows, 2)
                if any(value not in (None, "") for value in row)}
    symbols = {i: str(row[0] or "").strip().upper() for i, row in nonempty.items()}
    counts = Counter(symbols.values())
    issues = {}
    for i, row in nonempty.items():
        if not symbols[i] or len(row) < 18:
            issues[i] = "INCOMPLETE_HOLDING"
        elif counts[symbols[i]] > 1:
            issues[i] = "DUPLICATE_TICKER"
        elif row[8] != "OPEN" or symbols[i] == "CASH":
            issues[i] = "UNMANAGED_ROW"
        elif not _valid_number(row[4], quantity=True):
            issues[i] = "INVALID_QUANTITY"
        elif any(not _valid_number(row[j], nonnegative=j not in (9, 10))
                 for j in (2, 3, 5, 6, 7, 9, 10, 11, 12)
                 if j in (2, 11, 12) or row[j] not in (None, "")):
            issues[i] = "INVALID_AMOUNT"
        elif float(row[2]) <= 0 or float(row[11]) <= 0:
            issues[i] = "INVALID_AMOUNT"
    return issues

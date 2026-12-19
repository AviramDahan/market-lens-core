from __future__ import annotations

import os
import uuid
import zipfile
from pathlib import Path
from typing import Any


DEFAULT_WATCHLIST_MAX_ROWS = 20_000
DEFAULT_TRACKER_REWRITE_BYTES = 50_000_000
DEFAULT_TRACKER_HARD_LIMIT_BYTES = 90_000_000


def next_journal_row(ws: Any) -> int:
    """Append after the last populated row, reserving row 1 for headers."""
    # A missing timestamp is not a free slot. Skip only trailing rows that
    # have formatting but no values; zero, False and formulas are data.
    columns = range(1, ws.max_column + 1)
    for row in range(ws.max_row, 1, -1):
        if any(ws.cell(row, col).value is not None for col in columns):
            return row + 1
    return 2


class TrackerDurabilityError(OSError):
    """The replacement is visible but not confirmed durable. Reconcile before retry."""


def save_workbook_atomically(workbook: Any, tracker_path: Path, *, before_replace=None) -> None:
    """Publish one file. The caller still owns serialization across writers."""
    _publish_workbook(workbook, tracker_path, before_replace=before_replace)


def _publish_workbook(workbook: Any, tracker_path: Path, *, hard_limit: int | None = None,
                      before_replace=None) -> int:
    """Validate and sync a same-directory candidate before changing the visible tracker."""
    temporary_path = tracker_path.with_name(
        f".{tracker_path.stem}.{uuid.uuid4().hex}.tmp.xlsx"
    )
    try:
        workbook.save(temporary_path)
        size = temporary_path.stat().st_size
        if hard_limit is not None and size >= hard_limit:
            raise RuntimeError(
                f"Tracker remains too large after compaction: {size} bytes "
                f"(hard limit {hard_limit})."
            )
        with zipfile.ZipFile(temporary_path) as archive:
            if archive.testzip() is not None:
                raise RuntimeError("Serialized tracker contains a damaged ZIP member")
            if not {"[Content_Types].xml", "xl/workbook.xml"}.issubset(archive.namelist()):
                raise RuntimeError("Serialized tracker lacks workbook metadata")
        with temporary_path.open("r+b") as candidate:
            os.fsync(candidate.fileno())
        if before_replace is not None:
            before_replace(temporary_path)
        os.replace(temporary_path, tracker_path)
    except BaseException:
        temporary_path.unlink(missing_ok=True)
        raise

    # Linux host: persist the directory entry as well as the file content.
    # After replace, rolling back or replaying blindly could overwrite newer state.
    if hasattr(os, "O_DIRECTORY"):
        try:
            directory = os.open(tracker_path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError as exc:
            raise TrackerDurabilityError(
                "Tracker replaced but directory sync failed; reconcile before retry"
            ) from exc
    return size


def compact_setup_watchlist(
    workbook: Any,
    *,
    max_rows: int | None = None,
) -> dict[str, int | bool]:
    """Keep the operational Excel tracker below GitHub's file-size ceiling.

    Full scan history remains available in decision JSONL and performance summaries.
    The workbook only needs a rolling window large enough for carry-forward selection,
    dashboard diagnostics, and recent manual review.
    """
    configured_max = max_rows
    if configured_max is None:
        configured_max = _env_int(
            "MARKET_LENS_WORKBOOK_WATCHLIST_MAX_ROWS",
            DEFAULT_WATCHLIST_MAX_ROWS,
        )

    if configured_max <= 0 or "Setup Watchlist" not in workbook.sheetnames:
        return {
            "enabled": False,
            "rows_before": 0,
            "rows_after": 0,
            "rows_removed": 0,
            "max_rows": configured_max,
        }

    worksheet = workbook["Setup Watchlist"]
    rows_before = max(0, worksheet.max_row - 1)
    rows_to_remove = max(0, rows_before - configured_max)
    if rows_to_remove:
        worksheet.delete_rows(2, rows_to_remove)

    return {
        "enabled": True,
        "rows_before": rows_before,
        "rows_after": rows_before - rows_to_remove,
        "rows_removed": rows_to_remove,
        "max_rows": configured_max,
    }


def enforce_tracker_size(
    tracker_path: Path,
    *,
    rewrite_bytes: int | None = None,
    hard_limit_bytes: int | None = None,
    max_rows: int | None = None,
    validate_only: bool = False,
) -> dict[str, Any]:
    """Enforce the hard limit; never rewrite a tracker already bound to an outbox."""
    rewrite_at = rewrite_bytes or _env_int(
        "MARKET_LENS_WORKBOOK_REWRITE_BYTES",
        DEFAULT_TRACKER_REWRITE_BYTES,
    )
    hard_limit = hard_limit_bytes or _env_int(
        "MARKET_LENS_WORKBOOK_HARD_LIMIT_BYTES",
        DEFAULT_TRACKER_HARD_LIMIT_BYTES,
    )
    size_before = tracker_path.stat().st_size
    result: dict[str, Any] = {
        "path": str(tracker_path),
        "size_before": size_before,
        "size_after": size_before,
        "rewritten": False,
        "hard_limit": hard_limit,
    }
    if validate_only:
        if size_before >= hard_limit:
            raise RuntimeError("Finalized tracker exceeds or meets the hard limit; refusing persistence")
        return result
    if size_before < min(rewrite_at, hard_limit):
        return result

    from openpyxl import load_workbook

    workbook = load_workbook(tracker_path)
    try:
        result["retention"] = compact_setup_watchlist(workbook, max_rows=max_rows)
        size_after = _publish_workbook(workbook, tracker_path, hard_limit=hard_limit)
    finally:
        workbook.close()

    result.update({"size_after": size_after, "rewritten": True})
    return result


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default

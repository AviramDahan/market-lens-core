import os
import stat
import zipfile
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

from app.workbook_retention import (
    DEFAULT_TRACKER_REWRITE_BYTES,
    DEFAULT_WATCHLIST_MAX_ROWS,
    TrackerDurabilityError,
    compact_setup_watchlist,
    enforce_tracker_size,
    save_workbook_atomically,
)


def test_workbook_retention_defaults_keep_operational_tracker_below_github_warning() -> None:
    assert DEFAULT_WATCHLIST_MAX_ROWS == 20_000
    assert DEFAULT_TRACKER_REWRITE_BYTES == 50_000_000


def test_compact_setup_watchlist_keeps_header_and_latest_rows() -> None:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "Setup Watchlist"
    worksheet.append(["timestamp", "ticker"])
    for index in range(1, 8):
        worksheet.append([f"2026-08-{index:02d}", f"T{index}"])

    result = compact_setup_watchlist(workbook, max_rows=3)

    assert result == {
        "enabled": True,
        "rows_before": 7,
        "rows_after": 3,
        "rows_removed": 4,
        "max_rows": 3,
    }
    assert [row[1].value for row in worksheet.iter_rows(min_row=2)] == ["T5", "T6", "T7"]


def test_compact_setup_watchlist_can_be_disabled() -> None:
    workbook = Workbook()
    workbook.active.title = "Setup Watchlist"
    workbook["Setup Watchlist"].append(["timestamp"])
    workbook["Setup Watchlist"].append(["2026-08-01"])

    result = compact_setup_watchlist(workbook, max_rows=0)

    assert result["enabled"] is False
    assert workbook["Setup Watchlist"].max_row == 2


def test_enforce_tracker_size_rewrites_and_keeps_latest_rows(tmp_path) -> None:
    tracker = tmp_path / "tracker.xlsx"
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "Setup Watchlist"
    worksheet.append(["timestamp", "ticker"])
    for index in range(1, 8):
        worksheet.append([f"2026-08-{index:02d}", f"T{index}"])
    workbook.save(tracker)
    workbook.close()

    result = enforce_tracker_size(
        tracker,
        rewrite_bytes=1,
        hard_limit_bytes=1_000_000,
        max_rows=3,
    )

    assert result["rewritten"] is True
    loaded = load_workbook(tracker, read_only=True)
    try:
        assert [row[1].value for row in loaded["Setup Watchlist"].iter_rows(min_row=2)] == [
            "T5",
            "T6",
            "T7",
        ]
    finally:
        loaded.close()


def test_atomic_save_keeps_previous_tracker_when_serialization_fails(tmp_path) -> None:
    tracker = tmp_path / "tracker.xlsx"
    tracker.write_bytes(b"previous valid tracker")

    class FailingWorkbook:
        def save(self, path: Path) -> None:
            path.write_bytes(b"partial workbook")
            raise OSError(28, "No space left on device")

    with pytest.raises(OSError, match="No space left"):
        save_workbook_atomically(FailingWorkbook(), tracker)

    assert tracker.read_bytes() == b"previous valid tracker"
    assert list(tmp_path.glob("*.tmp.xlsx")) == []


def test_atomic_save_rejects_corrupt_zip_without_replacing_tracker(tmp_path) -> None:
    tracker = tmp_path / "tracker.xlsx"
    tracker.write_bytes(b"previous valid tracker")

    class CorruptWorkbook:
        def save(self, path: Path) -> None:
            path.write_bytes(b"not an XLSX archive")

    with pytest.raises(zipfile.BadZipFile):
        save_workbook_atomically(CorruptWorkbook(), tracker)

    assert tracker.read_bytes() == b"previous valid tracker"


def test_atomic_save_writes_valid_tracker(tmp_path) -> None:
    tracker = tmp_path / "tracker.xlsx"
    workbook = Workbook()
    workbook.active["A1"] = "before"
    workbook.save(tracker)
    workbook.active["A1"] = "after"

    save_workbook_atomically(workbook, tracker)
    workbook.close()

    loaded = load_workbook(tracker, read_only=True)
    try:
        assert loaded.active["A1"].value == "after"
    finally:
        loaded.close()


@pytest.mark.parametrize("fault", ["size", "hard_limit_first", "bad_zip", "metadata", "fsync", "replace"])
def test_failed_compaction_preserves_prior_bytes_and_clean_retry(tmp_path, monkeypatch, fault):
    tracker = tmp_path / "tracker.xlsx"
    old_temp = tracker.with_suffix(".compacting.xlsx")
    old_temp.write_bytes(b"unrelated evidence")
    wb = Workbook()
    wb.active.title = "Setup Watchlist"
    for value in ("header", "old", "latest"):
        wb.active.append([value])
    wb.save(tracker)
    wb.close()
    original = tracker.read_bytes()

    def fail(*_args):
        raise OSError("interrupted")

    def invalid(_book, path):
        if fault == "bad_zip":
            path.write_bytes(b"not a zip")
        else:
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("report.txt", "ZIP but not XLSX")

    with monkeypatch.context() as patch:
        if fault in {"fsync", "replace"}:
            patch.setattr(os, fault, fail)
            error, reason = OSError, "interrupted"
        elif fault in {"bad_zip", "metadata"}:
            patch.setattr(Workbook, "save", invalid)
            error, reason = ((zipfile.BadZipFile, "not a zip") if fault == "bad_zip"
                             else (RuntimeError, "lacks workbook metadata"))
        else:
            error, reason = RuntimeError, "too large"
        with pytest.raises(error, match=reason):
            enforce_tracker_size(
                tracker, max_rows=1,
                rewrite_bytes=len(original) + 1 if fault == "hard_limit_first" else 1,
                hard_limit_bytes=1 if fault in {"size", "hard_limit_first"} else 1_000_000,
            )
    assert tracker.read_bytes() == original
    assert old_temp.read_bytes() == b"unrelated evidence"
    assert set(tmp_path.iterdir()) == {tracker, old_temp}

    result = enforce_tracker_size(tracker, rewrite_bytes=1, hard_limit_bytes=1_000_000, max_rows=1)
    assert result["size_after"] == tracker.stat().st_size
    assert result["retention"]["rows_removed"] == 1
    assert old_temp.read_bytes() == b"unrelated evidence"
    restored = load_workbook(tracker, read_only=True)
    try:
        assert list(restored.active.values) == [("header",), ("latest",)]
    finally:
        restored.close()


@pytest.mark.skipif(not hasattr(os, "O_DIRECTORY"), reason="Linux directory sync")
def test_post_replace_sync_failure_is_not_reported_as_rollback(tmp_path, monkeypatch):
    tracker = tmp_path / "tracker.xlsx"
    wb = Workbook()
    wb.active.append(["before"])
    wb.save(tracker)
    wb.active.append(["after"])
    before = tracker.read_bytes()
    calls = []
    sync = os.fsync

    def observe(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            calls.append("directory")
            assert tracker.read_bytes() != before
            raise OSError("simulated directory failure")
        calls.append("file")
        assert tracker.read_bytes() == before
        sync(fd)

    monkeypatch.setattr(os, "fsync", observe)
    with pytest.raises(TrackerDurabilityError, match="reconcile before retry"):
        save_workbook_atomically(wb, tracker)
    wb.close()
    assert calls == ["file", "directory"]
    assert list(tmp_path.iterdir()) == [tracker]
    visible = load_workbook(tracker, read_only=True)
    try:
        assert list(visible.active.values) == [("before",), ("after",)]
    finally:
        visible.close()

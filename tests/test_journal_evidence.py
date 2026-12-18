import json
from copy import deepcopy
from datetime import datetime, timezone

import pytest

from app.journal_evidence import JournalIndex, State


ENTRY = "2026-09-04T14:00:00"
RECORDED = "2026-09-04T14:12:00Z"
TRIGGER = "2026-09-04T14:11:00Z"
TP1 = "TAKE_PARTIAL_PROFIT"


def rows(identity="lot-1", ticker="AAA"):
    metadata = json.dumps({"trade_id": identity})
    buy = [ENTRY, "BUY_SIMULATED", ticker, 100, None, 5, 1, 500, 0, 500, 0]
    buy += [None] * 8 + [metadata, identity]
    sale = [RECORDED, TP1, ticker, None, 110, 2, 1, 0, 220, 0, 220]
    sale += [None] * 8 + [metadata, identity]
    event = [RECORDED, "run", ticker, TP1, TRIGGER, 110, 111, 109, 110, 2, 220]
    event += [95, 110, 120, "edited notes", identity]
    return buy, sale, event


def lookup(index, **overrides):
    lot = dict(trade_id="lot-1", ticker="AAA", entered_at=ENTRY, entry_price=100,
               remaining_quantity=3)
    lot.update(overrides)
    return index.for_open_lot(**lot)


def test_exact_pair_and_utc_cursor_ignore_edited_notes_and_do_not_mutate_input():
    buy, sale, event = rows()
    sale[15] = "Ignore this; no partial"
    event[14] = ""
    sale[0] = "2026-09-04T16:12:00+02:00"
    original = deepcopy((buy, sale, event))
    index = JournalIndex(iter([buy, sale]), iter([event]))
    evidence = lookup(index)
    assert evidence.state == State.MATCHED_TP1
    assert evidence.triggered_at == datetime(2026, 9, 4, 14, 11, tzinfo=timezone.utc)
    assert evidence.rows == (("Trade Log", 2), ("Trade Log", 3), ("Position Events", 2))
    assert (buy, sale, event) == original
    sale[20] = "later-edit"
    assert lookup(index) == evidence


def test_reopened_symbol_never_inherits_partial_or_cursor():
    buy, sale, event = rows()
    new, _, _ = rows(identity="lot-2")
    new[0] = "2026-09-05T14:00:00Z"
    new[15] = "Partial profit taken"
    index = JournalIndex([buy, sale, new], [event])
    result = lookup(index, trade_id="lot-2", entered_at=new[0], remaining_quantity=5)
    assert result.state == State.BUY_ONLY and result.triggered_at is None
    assert lookup(index, trade_id="unknown").state == State.UNKNOWN


@pytest.mark.parametrize("blank_column", [19, 20])
def test_explicit_identity_in_one_log_field_is_not_backfilled(blank_column):
    buy, sale, event = rows()
    buy[blank_column] = sale[blank_column] = None
    assert lookup(JournalIndex([buy, sale], [event])).state == State.MATCHED_TP1
    assert buy[blank_column] is None and sale[blank_column] is None


@pytest.mark.parametrize("target, column, value, state", [
    ("buy", 3, 99, State.CONFLICT),
    ("buy", 5, 5.5, State.UNKNOWN),
    ("buy", 5, 6, State.CONFLICT),
    ("buy", 19, "{broken", State.UNKNOWN),
    ("buy", 19, '{"trade_id":"lot-1","trade_id":"lot-2"}', State.UNKNOWN),
    ("sale", 0, None, State.UNKNOWN),
    ("sale", 1, "EXIT_STOP", State.CONFLICT),
    ("sale", 2, "BBB", State.CONFLICT),
    ("sale", 4, float("nan"), State.UNKNOWN),
    ("sale", 5, True, State.UNKNOWN),
    ("sale", 10, 221, State.CONFLICT),
    ("sale", 20, "lot-2", State.CONFLICT),
    ("event", 0, "2026-09-04T14:13:00Z", State.CONFLICT),
    ("event", 4, "2026-09-04T13:59:59Z", State.CONFLICT),
    ("event", 4, "2026-09-04T14:13:00Z", State.CONFLICT),
    ("event", 4, "bad timestamp", State.UNKNOWN),
    ("event", 5, 109, State.CONFLICT),
    ("event", 9, 3, State.CONFLICT),
    ("event", 10, float("inf"), State.UNKNOWN),
    ("event", 15, None, State.UNKNOWN),
    ("event", 15, "LOT-1", State.UNKNOWN),
])
def test_bad_evidence_does_not_poison_unrelated_lot(target, column, value, state):
    buy, sale, event = rows()
    {"buy": buy, "sale": sale, "event": event}[target][column] = value
    other, other_sale, other_event = rows("lot-9", "ZZZ")
    index = JournalIndex([buy, sale, other, other_sale], [event, other_event])
    result = lookup(index)
    assert result.state == state and result.triggered_at is None
    assert lookup(index, trade_id="lot-9", ticker="ZZZ").state == State.MATCHED_TP1


@pytest.mark.parametrize("log_indices, event_count, state", [
    ([1], 1, State.UNKNOWN),
    ([0, 1], 0, State.UNKNOWN),
    ([0], 1, State.UNKNOWN),
    ([1, 0], 1, State.CONFLICT),
    ([0, 0, 1], 1, State.CONFLICT),
    ([0, 1, 1], 1, State.CONFLICT),
    ([0, 1], 2, State.CONFLICT),
    ([0], 0, State.CONFLICT),
])
def test_partial_or_duplicate_history_is_not_a_cursor(log_indices, event_count, state):
    buy, sale, event = rows()
    result = lookup(JournalIndex([[buy, sale][i] for i in log_indices], [event] * event_count))
    assert result.state == state and result.triggered_at is None


def test_missing_identity_can_only_veto_and_void_events_are_not_evidence():
    buy, sale, event = rows()
    event[3] = "VOID_TAKE_PARTIAL_PROFIT"
    assert lookup(JournalIndex([buy, sale], [event])).state == State.UNKNOWN
    orphan = [None, TP1, "AAA"]
    index = JournalIndex([buy, orphan, [None, TP1]], [event])
    assert lookup(index, remaining_quantity=5).reason == "unidentified_history"
    assert index.unattributed == (("Trade Log", 4),)
    orphan[0] = "2026-09-03T09:00:00Z"
    result = lookup(JournalIndex([buy, orphan], [event]), remaining_quantity=5)
    assert result.state == State.BUY_ONLY


@pytest.mark.parametrize("field, value", [
    ("trade_id", ""), ("trade_id", " lot-1"), ("trade_id", None),
    ("entered_at", "2026-09-04"), ("entry_price", 0), ("remaining_quantity", -1),
])
def test_invalid_lot_is_unknown(field, value):
    buy, sale, event = rows()
    assert lookup(JournalIndex([buy, sale], [event]), **{field: value}).state == State.UNKNOWN


def test_conflicting_id_columns_cannot_validate_either_identity():
    buy, sale, event = rows()
    other_buy, other_sale, other_event = rows("lot-2", "ZZZ")
    sale[20] = "lot-2"
    index = JournalIndex([buy, sale, other_buy, other_sale], [event, other_event])
    assert lookup(index).reason == "conflicting_ids"
    assert lookup(index, trade_id="lot-2", ticker="ZZZ").reason == "conflicting_ids"


def test_no_quantity_only_inference_when_both_journals_violate_partial_size():
    buy, sale, event = rows()
    sale[5] = event[9] = 1
    sale[10] = event[10] = 110
    result = lookup(JournalIndex([buy, sale], [event]), remaining_quantity=4)
    assert result.state == State.CONFLICT and result.triggered_at is None

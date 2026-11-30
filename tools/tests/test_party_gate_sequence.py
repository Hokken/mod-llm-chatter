#!/usr/bin/env python3
"""Checks for party-gate sequence reservations (issue #100).

A multi-line party exchange is reserved once: its lines keep their
order on distinct due times, a filler exchange ends within the filler
cap, and later responsive replies wait no longer than with the old
line-by-line reservation.
"""

import importlib
import random
import sys
import types
from pathlib import Path
from unittest.mock import patch


def _ensure_module(name):
    module = sys.modules.get(name)
    if module is None:
        module = types.ModuleType(name)
        sys.modules[name] = module
    return module


try:
    importlib.import_module('mysql.connector')
except ModuleNotFoundError:
    mysql_module = _ensure_module('mysql')
    connector_module = _ensure_module('mysql.connector')
    setattr(mysql_module, 'connector', connector_module)

TOOLS_DIR = Path(__file__).resolve().parents[1]
MODULE_DIR = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import chatter_db  # noqa: E402
import chatter_party_gate as gate  # noqa: E402
from chatter_party_gate import (  # noqa: E402
    PartySlot,
    reserve_party_sequence,
    schedule_party_sequence,
)

NOW = 1_000_000
CONFIG = {}


def _cap(config):
    return int(config.get('LLMChatter.PartyGate.MaxFillerDelaySeconds', 45))


def _filler_gap(config):
    return int(config.get('LLMChatter.PartyGate.FillerMinGapSeconds', 12))


def _min_gap(config):
    return int(config.get(
        'LLMChatter.PartyGate.SequenceMinLineGapSeconds', 4))


def _old_per_line(next_ts, delays, policy, config):
    """The previous behavior: one gate reservation per line."""
    times = []
    for delay in delays:
        (due,), next_ts = schedule_party_sequence(
            NOW, next_ts, [delay], policy, config)
        times.append(due)
    return times, next_ts


def _responsive_wait(next_ts, config):
    (due,), _ = schedule_party_sequence(
        NOW, next_ts, [4], 'responsive', config)
    return due - NOW


def _random_delays(rng, count):
    delays = [2.0]
    for _ in range(count - 1):
        delays.append(delays[-1] + rng.uniform(4.0, 30.0))
    return delays


def _check_filler(delays, next_ts, config):
    times, next_available = schedule_party_sequence(
        NOW, next_ts, delays, 'filler', config)
    count = len(delays)
    cap = _cap(config)
    old_times, _ = _old_per_line(next_ts, delays, 'filler', config)
    assert len(times) == count
    assert all(b > a for a, b in zip(times, times[1:])), times
    if count > 1:
        room = min(cap, old_times[-1] - NOW)
        if count - 1 <= room:
            gap = max(1, min(_min_gap(config), room // (count - 1)))
            assert all(
                b - a >= gap for a, b in zip(times, times[1:])), times
            assert times[-1] <= NOW + room, (times, delays, next_ts)
    assert times[0] >= NOW
    assert next_available == max(
        int(next_ts), times[-1] + _filler_gap(config))
    # Never a longer responsive wait than the old line-by-line gate.
    _, old_next = _old_per_line(next_ts, delays, 'filler', config)
    assert (_responsive_wait(next_available, config)
            <= _responsive_wait(old_next, config)), (delays, next_ts)
    assert next_available <= max(
        int(next_ts), NOW + cap + _filler_gap(config))
    return times


def test_filler_sequences_are_ordered_and_bounded():
    rng = random.Random(100)
    configs = [
        CONFIG,
        {'LLMChatter.PartyGate.MaxFillerDelaySeconds': 20},
        {'LLMChatter.PartyGate.MaxFillerDelaySeconds': 10,
         'LLMChatter.PartyGate.SequenceMinLineGapSeconds': 6},
    ]
    for config in configs:
        for busy in (-5, 0, 20, 45, 60):
            for count in range(1, 9):
                for _ in range(200):
                    _check_filler(
                        _random_delays(rng, count), NOW + busy, config)


def test_skewed_offsets_keep_the_bound():
    for delays in ([2, 3, 200], [2, 150, 151, 152],
                   [2, 2, 2, 2, 2], [0, 90, 91, 92, 93, 94]):
        for busy in (0, 30, 45, 80):
            times = _check_filler(delays, NOW + busy, CONFIG)
            assert times[-1] <= NOW + 45


def test_old_per_line_gate_tied_the_tail():
    # The regression this fixes: four natural lines on a free gate.
    delays = [2, 28, 54, 80]
    old, _ = _old_per_line(NOW, delays, 'filler', CONFIG)
    assert old[-1] == old[-2] == NOW + 45
    new, _ = schedule_party_sequence(NOW, NOW, delays, 'filler', CONFIG)
    assert len(set(new)) == 4 and new[-1] <= NOW + 45


def test_free_gate_keeps_natural_spacing_when_it_fits():
    times, _ = schedule_party_sequence(
        NOW, NOW, [2, 15, 30], 'filler', CONFIG)
    assert times == [NOW + 2, NOW + 15, NOW + 30]


def test_infeasible_cap_stays_strictly_ordered():
    config = {'LLMChatter.PartyGate.MaxFillerDelaySeconds': 3}
    times, _ = schedule_party_sequence(
        NOW, NOW + 50, [2, 20, 40, 60, 80, 100], 'filler', config)
    assert times[0] == NOW
    assert all(b - a == 1 for a, b in zip(times, times[1:])), times


def test_cap_below_first_delay_pulls_the_start_early():
    config = {'LLMChatter.PartyGate.MaxFillerDelaySeconds': 8}
    times, _ = schedule_party_sequence(
        NOW, NOW, [10, 20], 'filler', config)
    assert times == [NOW + 4, NOW + 8], times


def test_single_line_matches_the_slot_rules():
    cases = [
        ('filler', NOW, 5, NOW + 5),
        ('filler', NOW + 30, 5, NOW + 30),
        ('filler', NOW + 90, 5, NOW + 45),
        ('responsive', NOW + 90, 5, NOW + 90),
        ('contextual', NOW + 20, 5, NOW + 20),
        ('urgent', NOW + 90, 5, NOW + 5),
        ('bypass', NOW + 90, 5.2, NOW + 6),
    ]
    for policy, next_ts, delay, expected in cases:
        (due,), next_available = schedule_party_sequence(
            NOW, next_ts, [delay], policy, CONFIG)
        assert due == expected, (policy, due, expected)
        gap = gate.gap_for_policy(CONFIG, policy)
        assert next_available == max(next_ts, due + gap)


def test_non_filler_sequences_shift_without_cap():
    times, next_available = schedule_party_sequence(
        NOW, NOW + 50, [2, 20, 40], 'contextual', CONFIG)
    assert times == [NOW + 50, NOW + 68, NOW + 88]
    assert next_available == NOW + 98
    times, _ = schedule_party_sequence(
        NOW, NOW + 50, [2, 3, 4], 'urgent', CONFIG)
    assert times == [NOW + 2, NOW + 6, NOW + 10]


class _Cursor:
    def __init__(self, db):
        self.db = db
        self.row = None

    def execute(self, sql, params=()):
        self.db.calls.append((sql, params))
        if self.db.fail and 'FOR UPDATE' in sql:
            raise RuntimeError('lock wait timeout')
        if 'FOR UPDATE' in sql:
            self.row = {'now_ts': NOW, 'next_ts': self.db.next_ts}

    def fetchone(self):
        return self.row

    def close(self):
        pass


class _Db:
    def __init__(self, next_ts=NOW, fail=False):
        self.next_ts = next_ts
        self.fail = fail
        self.calls = []
        self.rolled_back = False

    def cursor(self, *args, **kwargs):
        return _Cursor(self)

    def commit(self):
        pass

    def rollback(self):
        self.rolled_back = True


def test_reservation_writes_the_gate_once():
    db = _Db(next_ts=NOW + 20)
    slots = reserve_party_sequence(
        db, CONFIG, 7, [2, 26, 50, 74], policy='filler',
        reason='group_idle_conv')
    epochs = [slot.epoch for slot in slots]
    assert all(b > a for a, b in zip(epochs, epochs[1:]))
    assert epochs[-1] <= NOW + 45
    assert [slot.delay for slot in slots] == [e - NOW for e in epochs]
    updates = [c for c in db.calls if 'UPDATE llm_party_chat_pacing' in c[0]]
    assert len(updates) == 1
    next_available, last_activity, policy, group_id = updates[0][1]
    assert next_available == epochs[-1] + 12
    assert last_activity == epochs[-1]
    assert (policy, group_id) == ('filler', 7)


def test_reservation_fallbacks_stay_ordered():
    disabled = {'LLMChatter.PartyGate.Enable': '0'}
    for db, config, group_id in (
        (_Db(), disabled, 7),
        (_Db(), CONFIG, 0),
        (_Db(fail=True), CONFIG, 7),
    ):
        slots = reserve_party_sequence(
            db, config, group_id, [2, 2.4, 9.1], policy='filler')
        assert slots == [PartySlot(None, 2), PartySlot(None, 3),
                         PartySlot(None, 10)], slots
    assert reserve_party_sequence(_Db(), CONFIG, 7, []) == []


def test_insert_uses_the_reserved_epoch():
    class Cur:
        def __init__(self):
            self.calls = []
            self.lastrowid = 5

        def execute(self, sql, params):
            self.calls.append((sql, params))

    class Db:
        def __init__(self):
            self.cur = Cur()

        def cursor(self, *args, **kwargs):
            return self.cur

        def commit(self):
            pass

    db = Db()
    with patch.object(chatter_db, 'reserve_party_slot',
                      side_effect=AssertionError('gate reserved twice')):
        chatter_db.insert_chat_message(
            db, 1, 'Mira', 'Paper holds.', channel='party',
            delay_seconds=99, config=CONFIG, group_id=7,
            delivery_policy='filler',
            reserved_slot=PartySlot(NOW + 30, 30))
    sql, params = db.cur.calls[-1]
    assert 'FROM_UNIXTIME(%s)' in sql
    assert params[12:16] == (0, NOW + 30, NOW + 30, 30)


def _src(path):
    return (MODULE_DIR / path).read_text(encoding='utf-8')


def test_delivery_breaks_due_time_ties_by_id():
    src = _src('src/LLMChatterDelivery.cpp')
    assert src.count('m.deliver_at ASC, m.id ASC LIMIT 1') == 2
    assert 'm.deliver_at ASC LIMIT 1' not in src


def test_multi_line_filler_producers_reserve_once():
    for path, reason in (
        ('tools/chatter_group.py', 'group_idle_conv'),
        ('tools/chatter_group_handlers.py', 'bot_group_nearby_object'),
        ('tools/chatter_screenshot_handler.py',
         'bot_group_screenshot_observation'),
        ('tools/chatter_emote_observer.py', 'bot_group_emote_observer'),
    ):
        src = _src(path)
        assert 'reserve_party_sequence(' in src, path
        assert "reason='%s'" % reason in src, path
        assert 'reserved_slot=slot' in src, path


def main():
    tests = [
        test_filler_sequences_are_ordered_and_bounded,
        test_skewed_offsets_keep_the_bound,
        test_old_per_line_gate_tied_the_tail,
        test_free_gate_keeps_natural_spacing_when_it_fits,
        test_infeasible_cap_stays_strictly_ordered,
        test_cap_below_first_delay_pulls_the_start_early,
        test_single_line_matches_the_slot_rules,
        test_non_filler_sequences_shift_without_cap,
        test_reservation_writes_the_gate_once,
        test_reservation_fallbacks_stay_ordered,
        test_insert_uses_the_reserved_epoch,
        test_delivery_breaks_due_time_ties_by_id,
        test_multi_line_filler_producers_reserve_once,
    ]
    for test in tests:
        test()
    print(f'{len(tests)}/{len(tests)} party gate sequence tests passed')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

"""Party-chat pacing gate.

This module owns visible party-chat pacing for Python-generated chatter.
It intentionally stays separate from domain handlers so event logic can
only choose a policy and reason, while this layer handles scheduling.
"""

import logging
import math
from typing import List, NamedTuple, Optional, Sequence, Tuple


logger = logging.getLogger(__name__)


class PartySlot(NamedTuple):
    """One reserved party line.

    epoch is the absolute due time (DB clock, whole seconds) when the
    gate reserved it; None means the gate was skipped and delay is
    relative to the INSERT's NOW().
    """
    epoch: Optional[int]
    delay: int

POLICY_BYPASS = 'bypass'
POLICY_RESPONSIVE = 'responsive'
POLICY_URGENT = 'urgent'
POLICY_CONTEXTUAL = 'contextual'
POLICY_FILLER = 'filler'

VALID_POLICIES = {
    POLICY_BYPASS,
    POLICY_RESPONSIVE,
    POLICY_URGENT,
    POLICY_CONTEXTUAL,
    POLICY_FILLER,
}

_CRITICAL_EVENTS = {
    'bot_group_combat',
    'bot_group_spell_cast',
    'bot_group_low_health',
    'bot_group_oom',
    'bot_group_aggro_loss',
    'bg_flag_picked_up',
    'bg_flag_dropped',
    'bg_flag_captured',
    'bg_flag_returned',
    'bg_node_contested',
    'bg_node_captured',
    'raid_boss_pull',
    'raid_boss_kill',
    'raid_boss_wipe',
}

_RESPONSIVE_EVENTS = {
    'bot_group_player_msg',
    'bot_group_general_reaction',
    'bot_group_emote_reaction',
    'proximity_reply',
}

_FILLER_EVENTS = {
    'group_idle',
    'group_idle_conv',
    'group_bot_question',
    'bot_group_screenshot_observation',
    'bot_group_nearby_object',
    'bg_idle_chatter',
    'raid_idle_morale',
    'bot_group_emote_observer',
}


def gate_enabled(config: dict) -> bool:
    return str(config.get(
        'LLMChatter.PartyGate.Enable', '1'
    )).strip() == '1'


def _debug_enabled(config: dict) -> bool:
    return str(config.get(
        'LLMChatter.PartyGate.DebugLog', '0'
    )).strip() == '1'


def _int_config(
    config: dict,
    key: str,
    default: int,
    minimum: int = 0,
    maximum: int = 300,
) -> int:
    try:
        value = int(config.get(key, default))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


def normalize_policy(policy: Optional[str]) -> str:
    if not policy:
        return POLICY_CONTEXTUAL
    normalized = str(policy).strip().lower()
    if normalized in VALID_POLICIES:
        return normalized
    return POLICY_CONTEXTUAL


def policy_for_reason(reason: Optional[str]) -> str:
    """Map event/source names to a pacing policy."""
    key = str(reason or '').strip()
    if key in _CRITICAL_EVENTS:
        return POLICY_URGENT
    if key in _RESPONSIVE_EVENTS:
        return POLICY_RESPONSIVE
    if key in _FILLER_EVENTS:
        return POLICY_FILLER
    if key.startswith('bg_flag_') or key.startswith('bg_node_'):
        return POLICY_URGENT
    if key.startswith('bot_group_emote_reaction'):
        return POLICY_RESPONSIVE
    if key.startswith('group_idle'):
        return POLICY_FILLER
    if key.startswith('screenshot'):
        return POLICY_FILLER
    return POLICY_CONTEXTUAL


def gap_for_policy(config: dict, policy: str) -> int:
    policy = normalize_policy(policy)
    if policy == POLICY_FILLER:
        return _int_config(
            config,
            'LLMChatter.PartyGate.FillerMinGapSeconds',
            12,
        )
    if policy == POLICY_RESPONSIVE:
        return _int_config(
            config,
            'LLMChatter.PartyGate.ResponsiveMinGapSeconds',
            4,
        )
    if policy == POLICY_URGENT:
        return _int_config(
            config,
            'LLMChatter.PartyGate.UrgentMinGapSeconds',
            0,
        )
    if policy == POLICY_BYPASS:
        return 0
    return _int_config(
        config,
        'LLMChatter.PartyGate.ContextualMinGapSeconds',
        10,
    )


def _sanitize_reason(reason: Optional[str]) -> str:
    text = str(reason or '')[:64]
    return text or 'unknown'


def should_defer_party_generation(
    db,
    config: dict,
    group_id: int,
    policy: str = POLICY_FILLER,
    reason: Optional[str] = None,
) -> bool:
    """Return True when filler generation should wait before LLM use."""
    if not gate_enabled(config):
        return False
    policy = normalize_policy(policy)
    if policy != POLICY_FILLER:
        return False
    try:
        group_id = int(group_id or 0)
    except (TypeError, ValueError):
        return False
    if not group_id:
        return False

    threshold = _int_config(
        config,
        'LLMChatter.PartyGate.PreLLMDeferThresholdSeconds',
        4,
        maximum=120,
    )
    cursor = db.cursor(dictionary=True)
    cursor.execute("""
        SELECT TIMESTAMPDIFF(
            SECOND, NOW(), next_available_at
        ) AS wait_seconds
        FROM llm_party_chat_pacing
        WHERE group_id = %s
        LIMIT 1
    """, (group_id,))
    row = cursor.fetchone()
    cursor.close()
    wait_seconds = 0
    if row and row.get('wait_seconds') is not None:
        wait_seconds = int(row['wait_seconds'] or 0)
    defer = wait_seconds > threshold
    if defer and _debug_enabled(config):
        logger.info(
            "[PARTY-GATE] pre-LLM defer group=%s "
            "reason=%s wait=%ss threshold=%ss",
            group_id,
            _sanitize_reason(reason),
            wait_seconds,
            threshold,
        )
    return defer


def defer_event_for_party_gate(
    db,
    config: dict,
    event_id: int,
    reason: Optional[str] = None,
) -> None:
    """Return an event to pending status for a later gate attempt."""
    delay = max(1, gap_for_policy(config, POLICY_FILLER))
    cursor = db.cursor()
    cursor.execute("""
        UPDATE llm_chatter_events
        SET status = 'pending',
            react_after = DATE_ADD(
                NOW(), INTERVAL %s SECOND
            ),
            processed_at = NULL
        WHERE id = %s
    """, (delay, event_id))
    db.commit()
    cursor.close()
    if _debug_enabled(config):
        logger.info(
            "[PARTY-GATE] event defer event=%s reason=%s "
            "delay=%ss",
            event_id,
            _sanitize_reason(reason),
            delay,
        )


def _max_filler_delay(config: dict) -> int:
    return _int_config(
        config,
        'LLMChatter.PartyGate.MaxFillerDelaySeconds',
        45,
        maximum=300,
    )


def _sequence_min_gap(config: dict) -> int:
    return _int_config(
        config,
        'LLMChatter.PartyGate.SequenceMinLineGapSeconds',
        4,
        minimum=1,
        maximum=60,
    )


def _per_line_end(
    now_ts: int,
    next_ts: float,
    delays: Sequence[float],
    gap: int,
    limit: int,
) -> int:
    """Where the last filler line would land if every line took its
    own gate slot (the gap between lines, capped at limit)."""
    pending = float(next_ts)
    due = now_ts
    for delay in delays:
        due = int(math.ceil(
            min(max(now_ts + delay, pending), limit)
        ))
        pending = max(pending, due + gap)
    return due


def schedule_party_sequence(
    now_ts: int,
    next_ts: float,
    delays: Sequence[float],
    policy: str,
    config: dict,
) -> Tuple[List[int], int]:
    """Place the lines of one party sequence; no DB access.

    Returns (due epochs, new next_available epoch), whole seconds.
    Lines are strictly increasing in time. A filler sequence ends at
    or before both now + MaxFillerDelaySeconds and the point where
    line-by-line reservations would have ended, whenever that fits
    with one second per line, so later responsive replies never wait
    longer than they did before sequences were reserved as one.
    Precedence when not everything fits: strict order, then the cap,
    then the minimum line gap, then the gate wait, then the natural
    spacing of the requested delays.
    """
    policy = normalize_policy(policy)
    gap = gap_for_policy(config, policy)
    now_ts = int(now_ts)
    delays = [max(0.0, float(d or 0)) for d in delays]
    count = len(delays)
    first = delays[0]

    start = now_ts + first
    if policy not in {POLICY_BYPASS, POLICY_URGENT}:
        start = max(start, float(next_ts))

    limit = None
    line_gap = _sequence_min_gap(config)
    if policy == POLICY_FILLER:
        cap = _max_filler_delay(config)
        limit = now_ts + cap
        if count > 1:
            # End no later than reserving line by line would have
            # (the filler cap, or earlier), so the gate frees up
            # no later than it used to for responsive replies.
            limit = min(limit, _per_line_end(
                now_ts, next_ts, delays, gap, limit))
            # Shrink the gap before giving up the cap, then pull
            # the start early enough to leave room for every gap.
            line_gap = max(
                1, min(line_gap, (limit - now_ts) // (count - 1))
            )
            start = min(start, limit - line_gap * (count - 1))
            start = max(start, now_ts)
        else:
            start = min(start, limit)

    times = [int(math.ceil(start))]
    if count > 1:
        offsets = [max(0.0, d - first) for d in delays]
        span = offsets[-1]
        scale = 1.0
        if limit is not None and span > 0:
            scale = min(1.0, max(0.0, limit - times[0]) / span)
        for index in range(1, count):
            due = int(round(times[0] + offsets[index] * scale))
            due = max(due, times[-1] + line_gap)
            if limit is not None:
                # Keep room for the gaps of the lines still to come.
                due = min(
                    due, limit - line_gap * (count - 1 - index)
                )
            due = max(due, times[-1] + 1)
            times.append(due)

    next_available = int(math.ceil(max(float(next_ts), times[-1] + gap)))
    return times, next_available


def _strictly_increasing_delays(delays: Sequence[float]) -> List[int]:
    result = []
    for delay in delays:
        value = max(0, int(math.ceil(float(delay or 0))))
        if result:
            value = max(value, result[-1] + 1)
        result.append(value)
    return result


def _reserve(
    db,
    config: dict,
    group_id: int,
    delays: Sequence[float],
    policy: str,
    reason: str,
) -> Optional[Tuple[int, List[int]]]:
    """Lock the group's pacing row and reserve every line.

    Returns (now epoch, due epochs), or None when the reservation
    failed and the caller must fall back to the requested delays.
    """
    cursor = db.cursor(dictionary=True)
    try:
        cursor.execute("START TRANSACTION")
        cursor.execute("""
            INSERT IGNORE INTO llm_party_chat_pacing
                (group_id, next_available_at, last_activity_at)
            VALUES (%s, NOW(), NOW())
        """, (group_id,))
        cursor.execute("""
            SELECT
                UNIX_TIMESTAMP(NOW()) AS now_ts,
                UNIX_TIMESTAMP(next_available_at) AS next_ts
            FROM llm_party_chat_pacing
            WHERE group_id = %s
            FOR UPDATE
        """, (group_id,))
        row = cursor.fetchone() or {}
        now_ts = int(float(row.get('now_ts') or 0))
        next_ts = float(row.get('next_ts') or now_ts)

        times, next_available = schedule_party_sequence(
            now_ts, next_ts, delays, policy, config,
        )
        cursor.execute("""
            UPDATE llm_party_chat_pacing
            SET next_available_at = FROM_UNIXTIME(%s),
                last_activity_at = FROM_UNIXTIME(%s),
                last_policy = %s
            WHERE group_id = %s
        """, (
            next_available,
            times[-1],
            policy,
            group_id,
        ))
        db.commit()

        if _debug_enabled(config):
            logger.info(
                "[PARTY-GATE] reserve group=%s policy=%s "
                "reason=%s lines=%s requested=%s adjusted=%s "
                "gap=%ss",
                group_id,
                policy,
                reason,
                len(times),
                [int(math.ceil(d)) for d in delays],
                [t - now_ts for t in times],
                gap_for_policy(config, policy),
            )
        return now_ts, times
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        logger.error(
            "[PARTY-GATE] reservation failed group=%s "
            "policy=%s reason=%s",
            group_id,
            policy,
            reason,
            exc_info=True,
        )
        return None
    finally:
        cursor.close()


def _gate_group_id(config: dict, group_id) -> int:
    if not gate_enabled(config):
        return 0
    try:
        return int(group_id or 0)
    except (TypeError, ValueError):
        return 0


def reserve_party_slot(
    db,
    config: dict,
    group_id: int,
    requested_delay: float,
    policy: Optional[str] = None,
    reason: Optional[str] = None,
) -> int:
    """Reserve the next visible party-chat slot for a group.

    Returns the adjusted delay in whole seconds. The reservation is kept
    short and happens after LLM generation, never while a provider call is
    in flight.
    """
    requested_delay = max(0, float(requested_delay or 0))
    group_id = _gate_group_id(config, group_id)
    if not group_id:
        return int(math.ceil(requested_delay))

    policy = normalize_policy(policy or policy_for_reason(reason))
    reserved = _reserve(
        db, config, group_id, [requested_delay],
        policy, _sanitize_reason(reason),
    )
    if reserved is None:
        return int(math.ceil(requested_delay))
    now_ts, times = reserved
    return max(0, times[0] - now_ts)


def reserve_party_sequence(
    db,
    config: dict,
    group_id: int,
    delays: Sequence[float],
    policy: Optional[str] = None,
    reason: Optional[str] = None,
) -> List[PartySlot]:
    """Reserve every line of one multi-line party exchange at once.

    delays are the requested cumulative delays of the lines, in order.
    Pass each returned slot to insert_chat_message(reserved_slot=...).
    Unlike reserving line by line, the lines keep their order and
    relative spacing instead of piling up on the filler cap.
    """
    if not delays:
        return []
    group_id = _gate_group_id(config, group_id)
    reserved = None
    if group_id:
        policy = normalize_policy(policy or policy_for_reason(reason))
        reserved = _reserve(
            db, config, group_id, delays,
            policy, _sanitize_reason(reason),
        )
    if reserved is None:
        return [
            PartySlot(None, delay)
            for delay in _strictly_increasing_delays(delays)
        ]
    now_ts, times = reserved
    return [PartySlot(t, max(0, t - now_ts)) for t in times]

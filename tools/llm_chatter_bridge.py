#!/usr/bin/env python3
"""
LLM Chatter Bridge - Generates dynamic bot
conversations via LLM

Supports Anthropic (Claude), OpenAI (GPT), Google
Gemini, OpenRouter, and Ollama models.

This script:
1. Polls the database for pending chatter requests
2. Sends prompts to LLM API based on bot
   personalities and zone context
3. Supports diverse message types: plain, quest
   links, item drops, quest+rewards
4. Parses responses and inserts messages with
   dynamic timing delays
"""

import argparse
import atexit
import hashlib
import json
import logging
import os
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import List

import anthropic
import openai

import chatter_ambient

from chatter_identity import config_int as profile_config_int
from chatter_identity_jobs import prepare_guild_profiles, guild_profiles_enabled
from chatter_constants import (
    DEFAULT_ANTHROPIC_MODEL,
    DEFAULT_GOOGLE_MODEL,
    DEFAULT_OPENAI_MODEL,
    DEFAULT_OPENROUTER_MODEL,
    GOOGLE_OPENAI_BASE_URL,
    OPENROUTER_BASE_URL,
)
from chatter_db import (
    get_group_location,
    any_real_players_online,
    cleanup_stale_groups,
    cleanup_all_session_data,
    load_race_names,
)
from chatter_shared import (
    format_location_label,
    get_class_name, get_race_name,
    get_chatter_mode,
    set_race_lore_chance,
    set_race_vocab_chance,
    set_race_class_notes_enabled,
    set_action_chance,
    set_emote_chance,
    set_language,
    get_language_label,
    is_supported_language_code,
    parse_config, parse_config_sections, format_config_for_log,
    get_db_connection,
    parse_extra_data,
    wait_for_database,
    stagger_if_needed,
)
from chatter_guild_profile import get_character_guild_name
from chatter_member_gender import attach_bot_genders
from chatter_party_presence import note_group_event
from chatter_events import (
    cleanup_expired_events,
    reset_stuck_processing_events,
)
from chatter_group import (
    init_group_config,
    check_idle_group_chatter,
    check_bot_questions,
)
from chatter_group_state import (
    normalize_active_group_personalities,
    regenerate_missing_identity_tones,
)
from chatter_general import (
    init_general_config,
    process_general_player_msg_event,
)
from chatter_cache import (
    discard_ready_precache,
    refill_precache_pool,
)
from chatter_event_registry import (
    build_handler_map,
    validate_registry,
)
from llm_compat import describe_model_compatibility
from chatter_llm import (
    compatible_reasoning_effort, log_structured_target,
    reset_structured_diagnostics, resolve_model, check_structured_dependencies,
    openai_compatible_client_kwargs, openai_compatible_target_error,
)
from chatter_letters import (
    letters_enabled,
    process_reactivity,
    rumors_enabled,
)
from chatter_structured import structured_output_enabled

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)
logger = logging.getLogger(__name__)

# Suppress the SDKs' per-request HTTP logging (it fires on every call and
# can include a gateway URL). httpx2 and anthropic cover the Anthropic 1.x
# SDK; warnings and errors still log. mod-llm-guide does the same.
for _sdk_logger in ("httpx", "httpx2", "openai", "anthropic"):
    logging.getLogger(_sdk_logger).setLevel(logging.WARNING)


# =============================================================================
# SINGLE-INSTANCE LOCK
# =============================================================================
# Prevents two bridge processes from accidentally running against the
# same config/DB at once (e.g. a stray manual `nohup ... &` left
# alongside the systemd-managed instance), which would duplicate LLM
# calls and DB writes.


def _resolve_runtime_dir(config=None):
    """Pick a writable directory to hold the bridge lock file.

    The lock deliberately does NOT live next to the script: the
    documented Docker setup mounts the tools directory read-only
    (./modules/mod-llm-chatter/tools:/app:ro), so a lock written
    there would fail and stop the bridge from starting at all.

    Order of preference: an explicit LLMChatter.RuntimeDir config
    key, then the usual runtime/temp environment variables, then
    the platform temp directory.
    """
    candidates = []
    if config:
        configured = str(
            config.get('LLMChatter.RuntimeDir', '')
        ).strip()
        if configured:
            candidates.append(configured)
    for var in (
        'LLM_CHATTER_RUNTIME_DIR', 'XDG_RUNTIME_DIR', 'TMPDIR',
    ):
        value = os.environ.get(var, '').strip()
        if value:
            candidates.append(value)
    candidates.append(tempfile.gettempdir())

    for path in candidates:
        try:
            os.makedirs(path, exist_ok=True)
        except OSError:
            continue
        if os.access(path, os.W_OK):
            return path
    return tempfile.gettempdir()


def _lock_file_path(config_path, runtime_dir):
    """Build the lock filename for one bridge instance.

    Keyed by the resolved config path so that two intentionally
    separate bridges (different configs, different databases) can
    run side by side without locking each other out, while two
    launches of the SAME config still collide as intended.
    """
    resolved = os.path.realpath(os.path.abspath(config_path))
    digest = hashlib.sha256(
        resolved.encode('utf-8')
    ).hexdigest()[:16]
    return os.path.join(
        runtime_dir, 'llm_chatter_bridge.%s.lock' % digest
    )


# Advisory whole-file locking, one backend per platform. fcntl exists
# only on Unix and msvcrt only on Windows, so importing either one
# unconditionally breaks the bridge on the other platform before any
# configuration has been read.
try:
    import fcntl
except ImportError:  # pragma: no cover - platform dependent
    fcntl = None

try:
    import msvcrt
except ImportError:  # pragma: no cover - platform dependent
    msvcrt = None


def _lock_file_exclusive(handle):
    """Take a non-blocking exclusive lock, or raise OSError if held.

    Both backends raise OSError when another process holds the region,
    so callers treat failure identically on either platform.
    """
    if fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return
    if msvcrt is not None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        return
    raise OSError('no file-locking backend on this platform')


def _unlock_file(handle):
    """Release a lock taken by _lock_file_exclusive."""
    if fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return
    if msvcrt is not None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


# Kept alive for the whole process lifetime: closing this handle
# would drop the kernel lock, so it must not be garbage collected.
_lock_handle = None


def _acquire_single_instance_lock(config_path, config=None):
    """Refuse to start if another live bridge holds this config's lock.

    Uses an advisory whole-file lock (flock) rather than a bare PID
    file. Two things fall out of that for free: the kernel releases
    the lock when the holder dies, so a crashed bridge can never
    leave a stale lock behind that needs cleaning up by hand; and
    the acquisition is atomic, so two bridges starting at the same
    instant cannot both decide they are the only one.
    """
    global _lock_handle

    runtime_dir = _resolve_runtime_dir(config)
    lock_path = _lock_file_path(config_path, runtime_dir)

    try:
        handle = open(lock_path, 'a+')
    except OSError as exc:
        # A missing lock is worth a warning, but it is not worth
        # refusing to run: better a bridge with no guard than no
        # bridge at all.
        logger.warning(
            "Could not open lock file %s (%s); starting without a "
            "single-instance guard", lock_path, exc,
        )
        return

    try:
        _lock_file_exclusive(handle)
    except OSError:
        try:
            handle.seek(0)
            holder = handle.read().strip() or 'unknown'
        except OSError:
            holder = 'unknown'
        handle.close()
        logger.error(
            "Another bridge is already running for this config "
            "(PID %s, lock file %s); refusing to start a second "
            "instance", holder, lock_path,
        )
        sys.exit(1)

    # Record our PID purely so the message above can name a culprit;
    # the lock itself is held by the kernel, not by this content.
    try:
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
    except OSError:
        pass

    _lock_handle = handle
    logger.debug("Acquired bridge lock %s", lock_path)

    def _release_lock():
        # The pathname is deliberately left on disk. Unlinking it opens
        # a handoff race: another bridge can lock the still-open file
        # after the unlock, and once the name is gone a third bridge
        # creates a fresh file at the same path and locks that instead,
        # so two of them run believing they hold the only lock. The
        # file is empty-ish and keyed by config hash, so leaving it
        # costs one small inode per configured bridge.
        try:
            _unlock_file(handle)
        except OSError:
            pass
        try:
            handle.close()
        except OSError:
            pass

    atexit.register(_release_lock)


# =============================================================================
# REQUEST PROCESSING
# =============================================================================
def process_statement(
    db, cursor, client, config, request, bot: dict
):
    """Process a single statement request."""
    return chatter_ambient.process_statement(
        db, cursor, client, config, request, bot
    )


def process_conversation(
    db, cursor, client, config,
    request, bots: List[dict]
):
    """Process a conversation request with 2-4 bots.

    Args:
        db: Database connection
        cursor: Database cursor
        client: LLM provider client
        config: Configuration dict
        request: Queue request row
        bots: List of 2-4 bot dicts with guid, name,
              class, race, level, zone
    """
    return chatter_ambient.process_conversation(
        db, cursor, client, config, request, bots
    )


def process_pending_requests(
    db, client: anthropic.Anthropic, config: dict
):
    """Process all pending chatter requests."""
    cursor = db.cursor(dictionary=True)

    # Cancel stale pending requests (older than 5 minutes)
    cursor.execute("""
        UPDATE llm_chatter_queue
        SET status = 'cancelled'
        WHERE status = 'pending'
          AND created_at < NOW() - INTERVAL 5 MINUTE
    """)
    # Mark stale undelivered messages as delivered so
    # C++ never picks them up (e.g. from a previous
    # session before the player logged out).
    cursor.execute("""
        UPDATE llm_chatter_messages
        SET delivered = 1
        WHERE delivered = 0
          AND deliver_at < NOW() - INTERVAL 5 MINUTE
    """)
    db.commit()

    # Get pending requests
    cursor.execute("""
        SELECT * FROM llm_chatter_queue
        WHERE status = 'pending'
        ORDER BY created_at ASC
        LIMIT 1
    """)
    request = cursor.fetchone()

    if not request:
        return False

    request_id = request['id']
    request_type = request['request_type']

    # Mark as processing
    cursor.execute(
        "UPDATE llm_chatter_queue "
        "SET status = 'processing' WHERE id = %s",
        (request_id,)
    )
    db.commit()

    try:
        # Stagger if another system already submitted
        # an LLM call this poll cycle (avoids two
        # systems delivering in the same bucket).
        poll_iv = int(config.get(
            'LLMChatter.Bridge.PollIntervalSeconds', 1
        ))
        stagger_min = float(config.get(
            'LLMChatter.Bridge.InterSystemStaggerMin',
            3
        ))
        stagger_max = float(config.get(
            'LLMChatter.Bridge.InterSystemStaggerMax',
            6
        ))
        stagger_if_needed(
            poll_iv, stagger_min, stagger_max
        )

        # Get zone_id from the request
        zone_id = request.get('zone_id', 0)
        request['zone_id'] = zone_id if zone_id else 0

        if request_type == 'statement':
            raw_class = request['bot1_class']
            raw_race = request['bot1_race']
            bot = {
                'guid': request['bot1_guid'],
                'name': request['bot1_name'],
                'class': (
                    get_class_name(raw_class)
                    if isinstance(raw_class, int)
                    else raw_class
                ),
                'race': (
                    get_race_name(raw_race)
                    if isinstance(raw_race, int)
                    else raw_race
                ),
                'level': request['bot1_level'],
                'zone': request['bot1_zone'],
                'guild_name': get_character_guild_name(
                    db, request['bot1_guid']
                ),
            }
            # The queue row has no gender column.
            attach_bot_genders(db, [bot])
            success = process_statement(
                db, cursor, client,
                config, request, bot
            )
        else:
            # Build list of 2-4 bots from request
            bots = []

            # Helper to build a bot dict with
            # text race/class
            def _make_bot(
                prefix, zone_override=None
            ):
                rc = request[f'{prefix}_class']
                rr = request[f'{prefix}_race']
                zone_key = f'{prefix}_zone'
                if zone_override:
                    zone = zone_override
                elif zone_key in request:
                    zone = request[zone_key]
                else:
                    zone = request['bot1_zone']
                return {
                    'guid': request[
                        f'{prefix}_guid'
                    ],
                    'name': request[
                        f'{prefix}_name'
                    ],
                    'class': (
                        get_class_name(rc)
                        if isinstance(rc, int)
                        else rc
                    ),
                    'race': (
                        get_race_name(rr)
                        if isinstance(rr, int)
                        else rr
                    ),
                    'level': request[
                        f'{prefix}_level'
                    ],
                    'zone': zone,
                    'guild_name': get_character_guild_name(
                        db, request[f'{prefix}_guid']
                    ),
                }

            # Bot 1 (always present)
            bots.append(_make_bot('bot1'))

            # Bot 2 (always present for conversations)
            if request.get('bot2_guid'):
                bots.append(_make_bot(
                    'bot2', request['bot1_zone']
                ))

            # Bot 3 (optional)
            if request.get('bot3_guid'):
                bots.append(_make_bot(
                    'bot3', request['bot1_zone']
                ))

            # Bot 4 (optional)
            if request.get('bot4_guid'):
                bots.append(_make_bot(
                    'bot4', request['bot1_zone']
                ))

            attach_bot_genders(db, bots)
            success = process_conversation(
                db, cursor, client,
                config, request, bots
            )

        # Mark as completed only if processing
        # succeeded
        if success:
            cursor.execute(
                "UPDATE llm_chatter_queue "
                "SET status = 'completed', "
                "processed_at = NOW() "
                "WHERE id = %s",
                (request_id,)
            )
            db.commit()
            return True
        else:
            cursor.execute(
                "UPDATE llm_chatter_queue "
                "SET status = 'failed' "
                "WHERE id = %s",
                (request_id,)
            )
            db.commit()
            return False

    except Exception:
        logger.error(
            "Legacy request %d failed",
            request_id, exc_info=True,
        )
        cursor.execute(
            "UPDATE llm_chatter_queue "
            "SET status = 'failed' WHERE id = %s",
            (request_id,)
        )
        db.commit()
        return False


# =============================================================================
# EVENT PROCESSING
# =============================================================================
def fetch_pending_events(db, config, max_count):
    """Fetch and atomically claim up to max_count
    pending events for parallel processing.

    Returns list of claimed event dicts, each with
    an added '_group_id' key for group serialization.
    """
    cursor = db.cursor(dictionary=True)

    # Single unified query — parallel processing
    # makes transport-specific priority redundant
    cursor.execute("""
        SELECT e.*
        FROM llm_chatter_events e
        WHERE e.status = 'pending'
          AND (e.react_after IS NULL
               OR e.react_after <= NOW())
          AND (e.expires_at IS NULL
               OR e.expires_at > NOW())
          AND (
              e.zone_id IS NULL
              OR e.zone_id = 0
              OR e.event_type LIKE 'bot_group%%'
              OR e.event_type LIKE 'bg_%%'
              OR e.event_type LIKE 'raid_%%'
              OR e.event_type = 'player_general_msg'
              OR e.event_type = 'player_enters_zone'
              OR e.event_type LIKE 'proximity_%%'
              OR e.event_type LIKE 'guild_%%'
              OR (
                  EXISTS (
                      SELECT 1 FROM characters c
                      JOIN acore_auth.account a
                          ON c.account = a.id
                      WHERE c.online = 1
                        AND c.zone = e.zone_id
                        AND a.username
                            LIKE 'RNDBOT%%%%'
                  )
                  AND EXISTS (
                      SELECT 1 FROM characters rp
                      JOIN acore_auth.account a
                          ON rp.account = a.id
                      WHERE rp.online = 1
                        AND rp.zone = e.zone_id
                        AND a.username
                            NOT LIKE 'RNDBOT%%%%'
                        AND NOT EXISTS (
                            SELECT 1
                            FROM llm_group_bot_traits t
                            WHERE t.bot_guid = rp.guid
                        )
                  )
              )
          )
        ORDER BY e.priority DESC,
                 e.created_at ASC
        LIMIT %s
    """, (max_count,))
    candidates = cursor.fetchall()

    claimed = []
    for event in candidates:
        # Atomic claim via CAS
        cursor.execute(
            "UPDATE llm_chatter_events "
            "SET status = 'processing', "
            "processed_at = NOW() "
            "WHERE id = %s AND status = 'pending'",
            (event['id'],)
        )
        db.commit()
        if cursor.rowcount == 1:
            # Extract group_id for serialization
            group_id = None
            et = event.get('event_type', '')
            if et.startswith('bot_group') or \
               et.startswith('bg_') or \
               et.startswith('raid_'):
                try:
                    extra = event.get('extra_data')
                    if isinstance(extra, str):
                        extra = json.loads(extra)
                    if isinstance(extra, dict):
                        group_id = extra.get(
                            'group_id'
                        )
                except Exception:
                    logger.error(
                        "Failed to parse group_id "
                        "from extra_data for "
                        "event_type=%s",
                        et, exc_info=True,
                    )
            elif et in (
                'guild_player_message',
                'guild_login_greeting',
            ):
                try:
                    extra = event.get('extra_data')
                    if isinstance(extra, str):
                        extra = json.loads(extra)
                    if isinstance(extra, dict):
                        session_id = int(
                            extra.get('session_id') or 0
                        )
                        if session_id:
                            group_id = -session_id
                except Exception:
                    logger.error(
                        "Failed to parse Guild session "
                        "from extra_data",
                        exc_info=True,
                    )
            event['_group_id'] = group_id
            claimed.append(event)

    return claimed


def _dispatch_player_general_msg(
    db, client, config, event
):
    """Adapter for general player-message handler
    signature.
    """
    return process_general_player_msg_event(
        event, db, client, config
    )


# Events exempt from the orphaned-group guard.
# Lifecycle events must bypass the llm_group_bot_traits
# existence check because:
# - farewell: C++ deletes traits before Python processes it
# - join/join_batch: traits don't exist yet when they fire
# bot_greeting is included defensively; it doesn't start
# with 'bot_group_' so the guard would never match it
# anyway, but listing it here documents intent.
_ORPHAN_GUARD_EXEMPT = frozenset({
    'bot_group_farewell',
    'bot_group_join',
    'bot_group_join_batch',
    'bot_greeting',  # defensive; doesn't match bot_group_*
    # Emote events carry all bot data in extra_data;
    # they don't need a traits row to produce a response.
    'bot_group_emote_observer',
    'bot_group_emote_reaction',
})

# A group event can reach the orphan guard before the
# join handler has written the group's traits: join_batch
# runs in the urgent lane and most group events in the
# filler lane, and a Dungeon Finder group can even queue
# its dungeon entry before the join. Young events are
# put back for a short retry instead of being dropped.
_GROUP_SETUP_GRACE_DEFAULT = 30
_GROUP_SETUP_RETRY_DEFAULT = 3


def _defer_or_expire_orphan(
    cursor, db, event, grace_seconds, retry_seconds
):
    """Handle a group event whose group has no traits.

    Returns 'deferred' when the event is younger than
    the grace window (DB clock) and was put back to
    pending, otherwise 'expired'.
    """
    event_id = event['id']
    if grace_seconds > 0:
        cursor.execute(
            "UPDATE llm_chatter_events"
            " SET status = 'pending',"
            " react_after = NOW()"
            " + INTERVAL %s SECOND"
            " WHERE id = %s"
            " AND status = 'processing'"
            " AND created_at > NOW()"
            " - INTERVAL %s SECOND",
            (retry_seconds, event_id, grace_seconds)
        )
        db.commit()
        if cursor.rowcount == 1:
            logger.debug(
                "Group event %s (%s) waits for group %s"
                " setup; retry in %ss",
                event_id, event['event_type'],
                event.get('_group_id'), retry_seconds,
            )
            return 'deferred'

    cursor.execute(
        "UPDATE llm_chatter_events"
        " SET status = 'expired'"
        " WHERE id = %s",
        (event_id,)
    )
    db.commit()
    logger.info(
        "Group event %s (%s) expired: group %s has"
        " no traits",
        event_id, event['event_type'],
        event.get('_group_id'),
    )
    return 'expired'

# Handler map built from central event registry.
# player_general_msg uses a local adapter, so we
# inject it after registry-driven generation.
EVENT_HANDLERS = build_handler_map()
EVENT_HANDLERS['player_general_msg'] = (
    _dispatch_player_general_msg
)


EVENT_LOG_OVERRIDES = {
    'bot_group_screenshot_observation': 'Screenshot vision',
    'bot_group_general_reaction': 'General-to-party relay',
    'player_general_msg': 'General chat event',
    'guild_meet_greeting': 'Guild meet greeting',
    'guild_join_zone_announce': 'Guild join announcement',
    'guild_npc_encounter': 'Guild NPC encounter',
    'guild_player_message': 'Guild player turn',
    'guild_login_greeting': 'Guild login greeting',
    'guild_member_join': 'Guild join greeting',
    'guild_rank_change': 'Guild rank change',
    'guild_motd_comment': 'Guild MOTD comment',
    'player_enters_zone': 'Zone intrusion',
    'bot_group_low_health': 'State callout',
    'bot_group_oom': 'State callout',
    'bot_group_aggro_loss': 'State callout',
    'bg_match_start': 'BG event',
    'bg_match_end': 'BG event',
    'bg_flag_picked_up': 'BG event',
    'bg_flag_dropped': 'BG event',
    'bg_flag_captured': 'BG event',
    'bg_flag_returned': 'BG event',
    'bg_node_contested': 'BG event',
    'bg_node_captured': 'BG event',
    'bg_pvp_kill': 'BG event',
    'guild_pvp_kill': 'Guild PvP kill',
    'guild_pvp_death': 'Guild PvP death',
    'zone_pvp_death': 'General PvP death',
    'bg_score_milestone': 'BG event',
    'bg_idle_chatter': 'BG event',
    'raid_boss_pull': 'Raid event',
    'raid_boss_kill': 'Raid event',
    'raid_boss_wipe': 'Raid event',
    'raid_idle_morale': 'Raid event',
}


def _event_summary(event):
    """Build compact summary of key extra_data
    fields for diagnostic log lines.
    Returns string like '(killer=X, victim=Y)'
    or '' if no relevant data.
    """
    try:
        ed = event.get('extra_data')
        if isinstance(ed, str):
            ed = json.loads(ed)
        if not isinstance(ed, dict):
            ed = {}
    except Exception:
        ed = {}

    et = event.get('event_type', '')
    subj = event.get('subject_name', '')
    tgt = event.get('target_name', '')
    parts = []

    if et == 'bg_pvp_kill':
        parts = [
            ('killer', ed.get('killer_name', '')),
            ('victim', ed.get('victim_name', '')),
        ]
    elif et == 'bg_flag_picked_up':
        parts = [
            ('carrier',
             ed.get('carrier_name', '')),
            ('flag_team',
             ed.get('flag_team', '')),
        ]
    elif et == 'bg_flag_captured':
        parts = [
            ('scorer',
             ed.get('scorer_name', '')),
            ('flag_team',
             ed.get('flag_team', '')),
        ]
    elif et == 'bg_flag_returned':
        parts = [
            ('returner',
             ed.get('returner_name', '')),
            ('flag_team',
             ed.get('flag_team', '')),
        ]
    elif et == 'bg_flag_dropped':
        parts = [
            ('dropper',
             ed.get('dropper_name', '')),
            ('flag_team',
             ed.get('flag_team', '')),
        ]
    elif et == 'bg_player_death':
        parts = [
            ('dead',
             ed.get('dead_name', '')),
            ('killer',
             ed.get('killer_name', '')),
        ]
    elif et == 'bg_match_end':
        parts = [
            ('winner',
             ed.get('winner', '')),
        ]
    elif et == 'bg_score_milestone':
        parts = [
            ('alliance',
             ed.get('alliance_score', '')),
            ('horde',
             ed.get('horde_score', '')),
        ]
    elif et.startswith('bg_node_'):
        parts = [
            ('node',
             ed.get('node_name', '')),
            ('claimer',
             ed.get('claimer_name', '')),
        ]
    elif et == 'bot_group_kill':
        parts = [
            ('killer', subj),
            ('target',
             ed.get('creature_name', tgt)),
        ]
    elif et == 'bot_group_death':
        parts = [
            ('dead',
             ed.get('dead_name', '')),
            ('reactor', subj),
        ]
    elif et == 'bot_group_loot':
        parts = [
            ('looter', subj),
            ('item',
             ed.get('item_name', '')),
        ]
    elif et == 'bot_group_loot_roll':
        parts = [
            ('roller', subj),
            ('vote',
             ed.get('roll_vote', '')),
            ('item',
             ed.get('item_name', '')),
        ]
    elif et == 'bot_group_spell_cast':
        parts = [
            ('caster', subj),
            ('spell',
             ed.get('spell_name', '')),
            ('target',
             ed.get('target', tgt)),
        ]
    elif et == 'bot_group_player_msg':
        pname = ed.get('player_name', '')
        pmsg = ed.get('player_message', '')
        if isinstance(pmsg, str) and len(pmsg) > 40:
            pmsg = pmsg[:40] + '...'
        parts = [
            ('player', pname),
            ('msg', pmsg),
        ]
    elif et == 'bot_group_combat':
        parts = [
            ('bot', subj),
            ('creature',
             ed.get('creature_name', '')),
        ]
    elif et.startswith('bot_group_quest_'):
        parts = [
            ('bot', subj),
            ('quest',
             ed.get('quest_name', '')),
        ]
    elif et in (
        'bot_group_low_health',
        'bot_group_oom',
        'bot_group_aggro_loss',
        'bot_group_resurrect',
        'bot_group_corpse_run',
    ):
        parts = [('bot', subj)]
    elif et == 'bot_group_levelup':
        parts = [
            ('bot', subj),
            ('level',
             ed.get('new_level', '')),
        ]
    elif et == 'bot_group_achievement':
        parts = [
            ('bot', subj),
            ('achievement',
             ed.get('achievement_name', '')),
        ]
    elif et == 'bot_group_wipe':
        parts = [
            ('zone',
             ed.get('zone_name', '')),
        ]
    elif et == 'bot_group_dungeon_entry':
        parts = [
            ('dungeon',
             ed.get('dungeon_name', '')),
        ]
    elif et == 'bot_group_zone_transition':
        parts = [
            ('bot', subj),
            ('zone',
             ed.get('new_zone_name',
                     ed.get('zone_name', ''))),
        ]
    elif et == 'bot_group_nearby_object':
        parts = [
            ('bot', subj),
            ('object',
             ed.get('object_name', '')),
        ]
    elif et == 'bot_group_join':
        parts = [
            ('bot',
             ed.get('bot_name', subj)),
        ]
    elif et == 'bot_group_join_batch':
        names = ed.get('bot_names', [])
        if isinstance(names, list) and names:
            parts = [
                ('bots', ', '.join(
                    str(n) for n in names[:4]
                )),
            ]

    # Filter out empty values and build string
    filled = [
        (k, v) for k, v in parts
        if v not in (None, '', 0)
    ]
    if not filled:
        return ''
    summary = ', '.join(
        f"{k}={v}" for k, v in filled
    )
    return f" ({summary})"


def _log_event_location(db, event, config):
    """Log zone > subzone label for a group event.

    Uses get_group_location (bot traits) as the
    single source of truth for location data.
    """
    try:
        extra = event.get('extra_data')
        if isinstance(extra, str):
            extra = json.loads(extra)
        if not isinstance(extra, dict):
            return
        gid = int(extra.get('group_id', 0) or 0)
        if not gid:
            return
        zone_id, area_id, _ = get_group_location(
            db, gid
        )
        if not zone_id:
            return
        loc = format_location_label(
            zone_id, area_id
        )
        et = event['event_type']
        short = et.replace('bot_group_', '')
        logger.info(
            f"[DEBUG] {short}: {loc}"
        )
    except Exception:
        logger.error(
            "_log_event_location failed",
            exc_info=True,
        )


def process_single_event(event, client, config):
    """Process a single claimed event with its own
    DB connection. Designed for concurrent execution
    in a ThreadPoolExecutor.
    """
    event_id = event['id']
    event_type = event['event_type']
    zone_id = event.get('zone_id')
    db = None
    try:
        db = get_db_connection(config)
        cursor = db.cursor(dictionary=True)

        # Route known events via map.
        handler = EVENT_HANDLERS.get(event_type)
        if handler is not None:
            # Master GroupChatter toggle. The C++ delivery
            # guard is the authoritative, immediate gate
            # (this bridge config is static until restart);
            # this check is a secondary optimization that
            # avoids spending LLM calls generating group
            # messages the delivery guard would drop.
            if (event_type.startswith('bot_group_')
                    and str(config.get(
                        'LLMChatter.GroupChatter.Enable',
                        '1')).strip() != '1'):
                cursor.execute(
                    "UPDATE llm_chatter_events"
                    " SET status = 'skipped'"
                    " WHERE id = %s",
                    (event_id,)
                )
                db.commit()
                return False
            if (
                event_type.startswith('guild_')
                and str(config.get(
                    'LLMChatter.GuildChatter.Enable',
                    '1',
                )).strip() != '1'
            ):
                cursor.execute(
                    "UPDATE llm_chatter_events "
                    "SET status = 'skipped' "
                    "WHERE id = %s",
                    (event_id,),
                )
                db.commit()
                return False
            # Skip orphaned group events: if the
            # group has no traits rows (already
            # cleaned up after player logout /
            # group disband), mark expired and skip.
            # A young event may only be racing the
            # group's setup, so it is retried first.
            # Lifecycle events are exempt — see
            # _ORPHAN_GUARD_EXEMPT at module scope.
            if (event_type.startswith('bot_group_')
                    and event_type
                    not in _ORPHAN_GUARD_EXEMPT):
                gid = event.get('_group_id')
                if gid:
                    cursor.execute(
                        "SELECT 1"
                        " FROM llm_group_bot_traits"
                        " WHERE group_id = %s"
                        " LIMIT 1",
                        (gid,)
                    )
                    if not cursor.fetchone():
                        _defer_or_expire_orphan(
                            cursor, db, event,
                            _config_int(
                                config,
                                'LLMChatter.Bridge.'
                                'GroupSetupGraceSeconds',
                                _GROUP_SETUP_GRACE_DEFAULT,
                                minimum=0,
                            ),
                            _config_int(
                                config,
                                'LLMChatter.Bridge.'
                                'GroupSetupRetrySeconds',
                                _GROUP_SETUP_RETRY_DEFAULT,
                                minimum=1,
                            ),
                        )
                        return False
                else:
                    logger.warning(
                        "bot_group_* event %s has"
                        " no _group_id — orphan"
                        " guard skipped",
                        event_type,
                    )
            # Group awareness (issue #94): remember the
            # facts of quest / dungeon / boss / zone events
            # once the orphan guard passed and
            # before the handler runs, so grouped bots know
            # them when they speak outside party chat.
            if event_type.startswith('bot_group_'):
                try:
                    _extra = event.get('extra_data')
                    if isinstance(_extra, (str, bytes)):
                        _extra = json.loads(_extra)
                    note_group_event(db, event, _extra, config)
                except Exception:
                    logger.error(
                        "group awareness feed failed",
                        exc_info=True,
                    )
            # Log location context for group events
            if (event_type.startswith('bot_group_')
                    and config.get(
                        'LLMChatter.DebugLog', '0'
                    ) == '1'):
                _log_event_location(
                    db, event, config
                )
            return handler(db, client, config, event)

        # Unknown event type — no handler registered.
        # Mark as skipped so it doesn't block the
        # queue indefinitely.
        logger.warning(
            "Unknown event_type '%s' (id=%s)"
            " — skipping",
            event_type, event_id,
        )
        cursor.execute(
            "UPDATE llm_chatter_events "
            "SET status = 'skipped' "
            "WHERE id = %s",
            (event_id,)
        )
        db.commit()
        return False

    except Exception:
        logger.error(
            "Event %d (%s) unhandled error",
            event_id, event_type,
            exc_info=True,
        )
        # Try to mark as skipped
        try:
            if db:
                c = db.cursor()
                c.execute(
                    "UPDATE llm_chatter_events "
                    "SET status = 'skipped' "
                    "WHERE id = %s",
                    (event_id,)
                )
                db.commit()
        except Exception:
            logger.error(
                "Fallback skip for event %d also"
                " failed", event_id,
                exc_info=True,
            )
        return False
    finally:
        if db:
            try:
                db.close()
            except Exception:
                pass


def _run_with_group_lock(lock, fn, *args, **kwargs):
    """Execute fn while holding a per-group lock.
    Serializes events for the same group."""
    with lock:
        return fn(*args, **kwargs)


def _run_in_worker(fn_name, fn, client, config):
    """Run a function in a worker thread with its
    own DB connection. Follows process_single_event
    pattern."""
    db = None
    try:
        db = get_db_connection(config)
        fn(db, client, config)
    except Exception:
        logger.error(
            "Worker '%s' failed", fn_name,
            exc_info=True,
        )
    finally:
        if db:
            try:
                db.close()
            except Exception:
                pass


# Keep this aligned with the High-tier band in
# modules/mod-llm-chatter/src/LLMChatterShared.cpp.
_PRIORITY_URGENT_FLOOR = 20


def _config_enabled(config, key, default='1'):
    """Parse a boolean-like 0/1 config flag."""
    return str(config.get(key, default)).strip() == '1'


def _config_int(config, key, default, minimum=None):
    """Parse an integer config value with optional clamp."""
    try:
        value = int(config.get(key, default))
    except (TypeError, ValueError):
        value = default

    if minimum is not None:
        value = max(minimum, value)

    return value


def _priority_bridge_yield_enabled(config):
    """Phase 2 gate for bridge-side backlog yielding."""
    return (
        _config_enabled(
            config,
            'LLMChatter.PrioritySystem.Enable'
        )
        and _config_enabled(
            config,
            'LLMChatter.PrioritySystem.BridgeYieldEnable',
            '1'
        )
    )


def _has_ready_event_backlog(db, priority_floor=None):
    """Check for any ready pending event, optionally by floor."""
    cursor = db.cursor()
    sql = [
        "SELECT 1",
        "FROM llm_chatter_events",
        "WHERE status = 'pending'",
    ]
    params = []
    if priority_floor is not None:
        sql.append("AND priority >= %s")
        params.append(int(priority_floor))
    sql.extend([
        "AND (react_after IS NULL",
        "     OR react_after <= NOW())",
        "AND (expires_at IS NULL",
        "     OR expires_at > NOW())",
        "LIMIT 1",
    ])
    cursor.execute("\n".join(sql), tuple(params))
    return cursor.fetchone() is not None


def _has_urgent_event_backlog(db, urgent_floor):
    """Check whether any ready T1/T2 event is pending."""
    return _has_ready_event_backlog(
        db, priority_floor=urgent_floor
    )


def _poll_delay(
    players_online, work_in_flight,
    active_interval, idle_interval,
):
    """Seconds to wait before the next main-loop pass.

    A fixed fast poll burns CPU on an empty server, and the
    configured interval applied unconditionally adds itself to
    every direct player reply. Stay fast while anyone is online
    or work is still in flight; fall back to the configured
    interval only when the server is genuinely idle.
    """
    if players_online or work_in_flight:
        return active_interval
    return idle_interval


def _has_pending_legacy_requests(db):
    """Check whether the legacy ambient queue has pending work."""
    cursor = db.cursor()
    cursor.execute("""
        SELECT 1
        FROM llm_chatter_queue
        WHERE status = 'pending'
        LIMIT 1
    """)
    return cursor.fetchone() is not None


def _event_is_urgent(event, urgent_floor):
    """Return True when the claimed event belongs to T1/T2."""
    try:
        return int(event.get('priority') or 0) >= int(
            urgent_floor
        )
    except (TypeError, ValueError):
        return False


def _get_group_lock(
    group_locks,
    group_locks_lock,
    group_id,
    *,
    priority_banded,
    urgent,
):
    """Return the correct per-group lock for the event lane."""
    with group_locks_lock:
        if group_id not in group_locks:
            if priority_banded:
                group_locks[group_id] = {
                    'urgent': threading.Lock(),
                    'filler': threading.Lock(),
                }
            else:
                group_locks[group_id] = threading.Lock()

        entry = group_locks[group_id]
        if priority_banded:
            if not isinstance(entry, dict):
                entry = {
                    'urgent': threading.Lock(),
                    'filler': threading.Lock(),
                }
                group_locks[group_id] = entry
            lane = 'urgent' if urgent else 'filler'
            return entry[lane]
        return entry


def _evict_unused_group_locks(
    group_locks,
    group_locks_lock,
    active_group_ids,
):
    """Drop stale per-group locks with no active event futures."""
    with group_locks_lock:
        stale = [
            gid for gid in group_locks.keys()
            if gid not in active_group_ids
        ]
        for gid in stale:
            del group_locks[gid]
        return len(stale)


def _write_db_snapshot(db, snapshot_dir):
    """Write DB state JSON snapshots to the logs dir
    so the log viewer's DB State tab can read them.
    Uses atomic replace to avoid partial reads.
    """
    import os
    import json as _json
    from datetime import datetime, timezone

    try:
        os.makedirs(snapshot_dir, exist_ok=True)

        cursor = db.cursor(dictionary=True)

        cursor.execute(
            "SELECT m.bot_guid,"
            " c.name AS bot_name,"
            " m.player_guid, m.group_id,"
            " m.memory_type, m.memory,"
            " m.mood, m.emote, m.active,"
            " m.used, m.last_used_at,"
            " m.created_at,"
            " m.session_start"
            " FROM llm_bot_memories m"
            " LEFT JOIN characters c"
            "   ON c.guid = m.bot_guid"
            " ORDER BY m.created_at DESC"
            " LIMIT 200"
        )
        memories = cursor.fetchall()

        cursor.execute(
            "SELECT id, status, request_type,"
            " bot1_guid, bot2_guid, bot3_guid,"
            " bot4_guid, created_at"
            " FROM llm_chatter_queue"
            " ORDER BY created_at DESC"
            " LIMIT 100"
        )
        queue = cursor.fetchall()

        cursor.execute(
            "SELECT id, bot_guid, bot_name,"
            " message, channel, delivered,"
            " deliver_at"
            " FROM llm_chatter_messages"
            " ORDER BY deliver_at DESC"
            " LIMIT 100"
        )
        messages = cursor.fetchall()

        cursor.close()

        # Convert datetime/decimal objects
        def _serialise(rows):
            out = []
            for row in rows:
                r = {}
                for k, v in row.items():
                    if hasattr(v, 'isoformat'):
                        r[k] = v.isoformat()
                    else:
                        r[k] = v
                out.append(r)
            return out

        ts = datetime.now(
            timezone.utc
        ).isoformat()

        for fname, rows in [
            ('db_memories.json', memories),
            ('db_queue.json', queue),
            ('db_messages.json', messages),
        ]:
            data = {
                'rows': _serialise(rows),
                'updated': ts,
            }
            path = os.path.join(
                snapshot_dir, fname
            )
            tmp = path + '.tmp'
            with open(
                tmp, 'w', encoding='utf-8'
            ) as f:
                _json.dump(
                    data, f,
                    ensure_ascii=False
                )
            os.replace(tmp, path)

    except Exception:
        logger.error(
            "_write_db_snapshot failed",
            exc_info=True,
        )


def _prepare_snapshot_dir(snapshot_dir):
    import os

    try:
        os.makedirs(snapshot_dir, exist_ok=True)
        return snapshot_dir
    except OSError as exc:
        logger.warning(
            "DB snapshots disabled: cannot create %s: %s",
            snapshot_dir,
            exc,
        )
        return None


# =============================================================================
# MAIN
# =============================================================================
def main():
    parser = argparse.ArgumentParser(
        description='LLM Chatter Bridge'
    )
    parser.add_argument(
        '--config', required=True,
        help='Path to config file'
    )
    args = parser.parse_args()

    # Load config first so the lock can honour LLMChatter.RuntimeDir.
    config = parse_config(args.config)

    # Guard against accidentally running a second instance against
    # the same config/DB (e.g. a stray manual launch left alongside
    # the systemd-managed process). Keyed by config path, so a
    # deliberately separate second bridge is still allowed.
    _acquire_single_instance_lock(args.config, config)

    # Check if enabled - if disabled, wait and check
    # periodically
    while config.get('LLMChatter.Enable', '0') != '1':
        time.sleep(60)
        config = parse_config(args.config)

    # Apply config-driven settings to shared module
    set_race_lore_chance(int(config.get(
        'LLMChatter.RaceLoreChance', 15
    )))
    set_race_vocab_chance(int(config.get(
        'LLMChatter.RaceVocabChance', 15
    )))
    set_race_class_notes_enabled(str(config.get(
        'LLMChatter.RaceClassNotes.Enable', '1'
    )) == '1')
    set_action_chance(int(config.get(
        'LLMChatter.ActionChance', 10
    )), mode=config.get(
        'LLMChatter.ChatterMode', 'normal'
    ).lower())
    set_emote_chance(int(config.get(
        'LLMChatter.EmoteChance', 20
    )))
    language_code = str(config.get(
        'LLMChatter.Language', 'GB'
    )).strip().upper() or 'GB'
    set_language(language_code)
    if not is_supported_language_code(language_code):
        logger.warning(
            "LLMChatter.Language configured=%s is not "
            "supported; resolved=%s",
            language_code, get_language_label(),
        )
    else:
        logger.info(
            "LLMChatter.Language configured=%s resolved=%s",
            language_code, get_language_label(),
        )
    init_group_config(config)
    init_general_config(config)

    # Initialize request logger (no-op if disabled)
    from chatter_request_logger import (
        init_request_logger,
    )
    init_request_logger(config)
    reset_structured_diagnostics()
    if not check_structured_dependencies(structured_output_enabled(config)):
        sys.exit(1)

    # Derive snapshot dir from log path
    import os as _os
    _log_path = config.get(
        'LLMChatter.RequestLog.Path',
        '/logs/llm_requests.jsonl'
    )
    snapshot_dir = (
        _os.path.dirname(_log_path) or '/logs'
    )
    snapshot_dir = _prepare_snapshot_dir(snapshot_dir)

    # Get provider and initialize appropriate client
    provider = config.get(
        'LLMChatter.Provider', 'anthropic'
    ).lower()
    default_model = DEFAULT_ANTHROPIC_MODEL
    if provider == 'openai':
        default_model = DEFAULT_OPENAI_MODEL
    elif provider == 'google':
        default_model = DEFAULT_GOOGLE_MODEL
    elif provider == 'openrouter':
        default_model = DEFAULT_OPENROUTER_MODEL
    elif provider == 'openai_compatible':
        default_model = ''
    model = config.get(
        'LLMChatter.Model', default_model
    )

    if provider == 'ollama':
        # Ollama runs locally - no API key needed
        # Uses OpenAI-compatible API endpoint
        base_url = config.get(
            'LLMChatter.Ollama.BaseUrl',
            'http://localhost:11434'
        )
        # Ollama's OpenAI-compatible endpoint is
        # at /v1
        ollama_api_url = (
            f"{base_url.rstrip('/')}/v1"
        )
        client = openai.OpenAI(
            base_url=ollama_api_url,
            api_key="ollama"
        )
    elif provider == 'openai':
        api_key = config.get(
            'LLMChatter.OpenAI.ApiKey', ''
        )
        if not api_key:
            logger.error(
                "FATAL: provider 'openai' selected but "
                "LLMChatter.OpenAI.ApiKey is empty."
            )
            sys.exit(1)
        client = openai.OpenAI(api_key=api_key)
    elif provider == 'google':
        api_key = config.get(
            'LLMChatter.Google.ApiKey', ''
        )
        if not api_key:
            logger.error(
                "FATAL: provider 'google' selected but "
                "LLMChatter.Google.ApiKey is empty."
            )
            sys.exit(1)
        client = openai.OpenAI(
            api_key=api_key,
            base_url=config.get(
                'LLMChatter.Google.BaseUrl',
                GOOGLE_OPENAI_BASE_URL,
            ),
        )
    elif provider == 'openrouter':
        api_key = config.get(
            'LLMChatter.OpenRouter.ApiKey', ''
        )
        if not api_key:
            logger.error(
                "FATAL: provider 'openrouter' selected but "
                "LLMChatter.OpenRouter.ApiKey is empty."
            )
            sys.exit(1)
        headers = {}
        referer = config.get(
            'LLMChatter.OpenRouter.HttpReferer', ''
        ).strip()
        title = config.get(
            'LLMChatter.OpenRouter.Title', ''
        ).strip()
        if referer:
            headers['HTTP-Referer'] = referer
        if title:
            headers['X-OpenRouter-Title'] = title
        kwargs = {
            'api_key': api_key,
            'base_url': config.get(
                'LLMChatter.OpenRouter.BaseUrl',
                OPENROUTER_BASE_URL,
            ),
        }
        if headers:
            kwargs['default_headers'] = headers
        client = openai.OpenAI(**kwargs)
    elif provider == 'openai_compatible':
        error = openai_compatible_target_error(config)
        if error:
            logger.error(
                "FATAL: provider 'openai_compatible' selected but "
                "%s.", error,
            )
            sys.exit(1)
        client = openai.OpenAI(
            **openai_compatible_client_kwargs(config)
        )
    else:
        # Anthropic is the documented default when Provider is unset.
        # A *typo* in LLMChatter.Provider also lands here; fail loudly
        # rather than silently pretending Anthropic was intended.
        if provider != 'anthropic':
            logger.error(
                "FATAL: unknown LLMChatter.Provider '%s'. Valid values: "
                "anthropic, openai, google, openrouter, ollama, "
                "openai_compatible.",
                provider,
            )
            sys.exit(1)
        api_key = config.get(
            'LLMChatter.Anthropic.ApiKey', ''
        )
        if not api_key:
            logger.error(
                "FATAL: provider 'anthropic' selected but "
                "LLMChatter.Anthropic.ApiKey is empty."
            )
            sys.exit(1)
        client = anthropic.Anthropic(api_key=api_key)

    # An explicitly selected openai_compatible QuickAnalyze target
    # has no defaults and never falls back to the main provider.
    qa_provider = config.get(
        'LLMChatter.QuickAnalyze.Provider', ''
    ).strip().lower()
    if qa_provider == 'openai_compatible' and qa_provider != provider:
        error = openai_compatible_target_error(
            config, 'LLMChatter.QuickAnalyze.Model'
        )
        if error:
            logger.error(
                "FATAL: LLMChatter.QuickAnalyze.Provider "
                "'openai_compatible' selected but %s.", error,
            )
            sys.exit(1)

    # Get poll interval
    poll_interval = int(config.get(
        'LLMChatter.Bridge.PollIntervalSeconds', 1
    ))
    # Cadence used while the server is busy. Direct player
    # chat is picked up on this interval, so it stays well
    # below a second; the configured interval above applies
    # only once nothing is happening.
    try:
        active_poll_interval = float(config.get(
            'LLMChatter.Bridge.ActivePollIntervalSeconds', 0.2
        ))
    except (TypeError, ValueError):
        active_poll_interval = 0.2
    if active_poll_interval <= 0:
        active_poll_interval = 0.2
    active_poll_interval = min(
        active_poll_interval, float(poll_interval)
    )

    # Max concurrent event workers
    try:
        max_concurrent = max(1, min(int(
            config.get(
                'LLMChatter.Bridge.MaxConcurrent',
                '5'
            )
        ), 10))
    except (ValueError, TypeError):
        max_concurrent = 3

    # Check event system config
    use_event_system = (
        config.get(
            'LLMChatter.UseEventSystem', '1'
        ) == '1'
    )
    # Master GroupChatter toggle (read once — bridge config
    # is static until restart). Gates the direct periodic
    # group producers (idle chatter, bot questions) so they
    # do not spend LLM calls or pollute chat history when
    # group chatter is disabled. The C++ delivery gate
    # remains the authoritative immediate gate for output.
    group_chatter_enabled = (
        config.get(
            'LLMChatter.GroupChatter.Enable', '1'
        ) == '1'
    )
    priority_bridge_yield = _priority_bridge_yield_enabled(
        config
    )
    urgent_floor = _PRIORITY_URGENT_FLOOR

    # Inter-system stagger range (seconds)
    inter_stagger_min = float(config.get(
        'LLMChatter.Bridge.InterSystemStaggerMin', 3
    ))
    inter_stagger_max = float(config.get(
        'LLMChatter.Bridge.InterSystemStaggerMax', 6
    ))

    chatter_mode = get_chatter_mode(config)

    logger.info("=" * 60)
    logger.info("LLM Chatter Bridge v4.0")
    logger.info("=" * 60)
    logger.info(f"ChatterMode: {chatter_mode}")
    logger.info(f"Provider: {provider}")
    log_structured_target(
        'main', provider, resolve_model(model, provider),
        structured_output_enabled(config),
    )
    logger.info(
        f"Model: {model}"
    )
    if provider in (
        'openai', 'google', 'openrouter', 'ollama',
        'openai_compatible',
    ):
        logger.info(
            "Model compatibility: %s",
            describe_model_compatibility(
                provider,
                model,
                compatible_reasoning_effort(provider, config),
            ),
        )
    if provider == 'ollama':
        base_url = config.get(
            'LLMChatter.Ollama.BaseUrl',
            'http://localhost:11434'
        )
        disable_thinking = (
            config.get(
                'LLMChatter.Ollama.DisableThinking',
                '1'
            ) == '1'
        )
        logger.info(f"Ollama URL: {base_url}")
        logger.info(
            f"Thinking mode: "
            f"{'disabled' if disable_thinking else 'enabled'}"
        )
    if provider == 'openai_compatible':
        logger.info(
            "OpenAI-compatible URL: %s",
            openai_compatible_client_kwargs(config)['base_url'],
        )
    logger.info(f"Poll interval: {poll_interval}s")
    logger.info(
        f"Max concurrent: {max_concurrent}"
    )
    base_max = config.get(
        'LLMChatter.MaxTokens', 350
    )
    convo_max = config.get(
        'LLMChatter.ConversationMaxTokens', base_max
    )
    logger.info(
        f"Max tokens (statements): {base_max}"
    )
    logger.info(
        f"Max tokens (conversations): {convo_max}"
    )
    logger.info(
        f"Event system: "
        f"{'enabled' if use_event_system else 'disabled'}"
    )
    precache_enabled = config.get(
        'LLMChatter.GroupChatter.PreCacheEnable',
        '1'
    ) == '1'
    logger.info("-" * 60)
    logger.info("Setup:")
    logger.info(
        f"  Provider: "
        f"{config.get('LLMChatter.Provider', 'anthropic')}"
        f"  Model: "
        f"{config.get('LLMChatter.Model', '(default)')}"
    )
    logger.info(
        f"  ChatterMode: "
        f"{config.get('LLMChatter.ChatterMode', 'normal')}"
    )
    logger.info(
        f"  Ollama.BaseUrl: "
        f"{config.get('LLMChatter.Ollama.BaseUrl', 'http://localhost:11434')}"
        f"  DisableThinking: "
        f"{config.get('LLMChatter.Ollama.DisableThinking', 1)}"
    )
    logger.info("-" * 60)
    logger.info("Feature toggles:")
    logger.info(
        f"  GroupChatter: "
        f"{config.get('LLMChatter.GroupChatter.Enable', 1)}"
        f"  GeneralChannel: "
        f"{config.get('LLMChatter.GeneralChannel.Enable', 1)}"
        f"  GeneralChatReply: "
        f"{config.get('LLMChatter.GeneralChat.PlayerReplyEnable', 1)}"
        f"  BGChatter: "
        f"{config.get('LLMChatter.BGChatter.Enable', 1)}"
        f"  RaidChatter: "
        f"{config.get('LLMChatter.RaidChatter.Enable', 1)}"
    )
    logger.info(
        f"  ZoneIntrusion: "
        f"{config.get('LLMChatter.ZoneIntrusion.Enable', 1)}"
        f"  PreCache: "
        f"{config.get('LLMChatter.GroupChatter.PreCacheEnable', 1)}"
    )
    logger.info("-" * 60)
    logger.info("Ambient / world events:")
    logger.info(
        f"  TriggerChance: "
        f"{config.get('LLMChatter.TriggerChance', 15)}%"
        f"  EventReactionChance: "
        f"{config.get('LLMChatter.EventReactionChance', 25)}%"
    )
    logger.info(
        f"  WeatherAmbientChance: "
        f"{config.get('LLMChatter.WeatherAmbientChance', 0)}%"
        f"  TransportEventChance: "
        f"{config.get('LLMChatter.TransportEventChance', 0)}%"
    )
    logger.info(
        f"  AmbientNpcGossipChance: "
        f"{config.get('LLMChatter.AmbientNpcGossipChance', 5)}%"
        f"  AmbientBotGossipChance: "
        f"{config.get('LLMChatter.AmbientBotGossipChance', 5)}%"
    )
    logger.info(
        "  AmbientGossipTargetCooldown: %ss",
        config.get(
            'LLMChatter.AmbientGossipTargetCooldownSeconds',
            1800,
        ),
    )
    logger.info(
        f"  TransportCooldown: "
        f"{config.get('LLMChatter.TransportCooldownSeconds', 600)}s"
        f"  WeatherCooldown: "
        f"{config.get('LLMChatter.WeatherCooldownSeconds', 300)}s"
        f"  WeatherAmbientCooldown: "
        f"{config.get('LLMChatter.WeatherAmbientCooldownSeconds', 120)}s"
    )
    logger.info(
        f"  DayNightCooldown: "
        f"{config.get('LLMChatter.DayNightCooldownSeconds', 7200)}s"
        f"  HolidayCooldown: "
        f"{config.get('LLMChatter.HolidayCooldownSeconds', 1800)}s"
    )
    logger.info(
        f"  HolidayCityChance: "
        f"{config.get('LLMChatter.HolidayCityChance', 20)}%"
        f"  HolidayZoneChance: "
        f"{config.get('LLMChatter.HolidayZoneChance', 15)}%"
        f"  MinorEventChance: "
        f"{config.get('LLMChatter.Events.MinorEventChance', 20)}%"
    )
    logger.info("-" * 60)
    logger.info("Group chatter:")
    logger.info(
        f"  IdleChance: "
        f"{config.get('LLMChatter.GroupChatter.IdleChance', 15)}%"
        f"  IdleCooldown: "
        f"{config.get('LLMChatter.GroupChatter.IdleCooldown', 40)}s"
    )
    logger.info(
        f"  KillChanceNormal: "
        f"{config.get('LLMChatter.GroupChatter.KillChanceNormal', 20)}%"
        f"  DeathChance: "
        f"{config.get('LLMChatter.GroupChatter.DeathChance', 40)}%"
    )
    logger.info(
        f"  LootChanceGreen: "
        f"{config.get('LLMChatter.GroupChatter.LootChanceGreen', 20)}%"
        f"  LootChanceBlue: "
        f"{config.get('LLMChatter.GroupChatter.LootChanceBlue', 60)}%"
        f"  LootChancePurple: "
        f"{config.get('LLMChatter.GroupChatter.LootChancePurple', 100)}%"
        f"  LootChanceOrange: "
        f"{config.get('LLMChatter.GroupChatter.LootChanceOrange', 100)}%"
    )
    logger.info(
        f"  SpellCastChance: "
        f"{config.get('LLMChatter.GroupChatter.SpellCastChance', 30)}%"
    )
    logger.info(
        f"  NearbyObjectEnable: "
        f"{config.get('LLMChatter.GroupChatter.NearbyObjectEnable', 1)}"
        f"  NearbyObjectChance: "
        f"{config.get('LLMChatter.GroupChatter.NearbyObjectChance', 20)}%"
    )
    logger.info(
        f"  BotQuestionEnable: "
        f"{config.get('LLMChatter.GroupChatter.BotQuestionEnable', 1)}"
        f"  BotQuestionChance: "
        f"{config.get('LLMChatter.GroupChatter.BotQuestionChance', 1)}%"
    )
    logger.info(
        f"  QuestConversationChance: "
        f"{config.get('LLMChatter.GroupChatter.QuestConversationChance', 30)}%"
    )
    logger.info(
        f"  PlayerMsgConversationChance: "
        f"{config.get('LLMChatter.GroupChatter.PlayerMsgConversationChance', 30)}%"
        f"  SecondBotChance: "
        f"{config.get('LLMChatter.GroupChatter.PlayerMsgSecondBotChance', 25)}%"
    )
    logger.info("-" * 60)
    logger.info("General chat:")
    logger.info(
        f"  ReactionChance: "
        f"{config.get('LLMChatter.GeneralChat.ReactionChance', 100)}%"
        f"  QuestionChance: "
        f"{config.get('LLMChatter.GeneralChat.QuestionChance', 100)}%"
        f"  Cooldown: "
        f"{config.get('LLMChatter.GeneralChat.Cooldown', 3)}s"
    )
    logger.info("-" * 60)
    logger.info("Guild chatter:")
    guild_reply_conversation_chance = config.get(
        'LLMChatter.GuildChatter.'
        'PlayerReplies.ConversationChance',
        20,
    )
    guild_history_chance = config.get(
        'LLMChatter.GuildChatter.'
        'HistoryContextChance',
        35,
    )
    guild_history_messages = config.get(
        'LLMChatter.GuildChatter.'
        'HistoryContextMessages',
        15,
    )
    guild_multi_reply_chance = config.get(
        'LLMChatter.GuildChatter.'
        'PlayerReplies.MultiReplyChance',
        15,
    )
    guild_multi_addressed_bonus = config.get(
        'LLMChatter.GuildChatter.'
        'PlayerReplies.MultiAddressedBonus',
        15,
    )
    guild_max_responders = config.get(
        'LLMChatter.GuildChatter.'
        'PlayerReplies.MaxResponders',
        3,
    )
    guild_summary_threshold = config.get(
        'LLMChatter.GuildChatter.'
        'SessionMemory.SummaryThresholdChars',
        3500,
    )
    guild_summary_input_cap = config.get(
        'LLMChatter.GuildChatter.'
        'SessionMemory.SummaryMaxInputChars',
        8000,
    )
    guild_recent_messages = config.get(
        'LLMChatter.GuildChatter.'
        'SessionMemory.KeepRecentMessages',
        15,
    )
    guild_first_delay_min = config.get(
        'LLMChatter.GuildChatter.'
        'PlayerReplies.FirstDelayMin',
        8,
    )
    guild_first_delay_max = config.get(
        'LLMChatter.GuildChatter.'
        'PlayerReplies.FirstDelayMax',
        20,
    )
    guild_login_enable = config.get(
        'LLMChatter.GuildChatter.'
        'LoginGreeting.Enable',
        1,
    )
    guild_login_quick_chance = config.get(
        'LLMChatter.GuildChatter.'
        'LoginGreeting.QuickChance',
        20,
    )
    guild_login_busy_chance = config.get(
        'LLMChatter.GuildChatter.'
        'LoginGreeting.BusyChance',
        25,
    )
    guild_login_multi_chance = config.get(
        'LLMChatter.GuildChatter.'
        'LoginGreeting.MultiReplyChance',
        75,
    )
    guild_login_max_responders = config.get(
        'LLMChatter.GuildChatter.'
        'LoginGreeting.MaxResponders',
        4,
    )
    logger.info(
        f"  Enable: "
        f"{config.get('LLMChatter.GuildChatter.Enable', 1)}"
        f"  PlayerReplies: "
        f"{config.get('LLMChatter.GuildChatter.PlayerReplies.Enable', 1)}"
        f"  SessionMemory: "
        f"{config.get('LLMChatter.GuildChatter.SessionMemory.Enable', 1)}"
    )
    logger.info(
        f"  AmbientHistoryChance: "
        f"{guild_history_chance}%"
        f"  AmbientHistoryMessages: "
        f"{guild_history_messages}"
    )
    logger.info(
        f"  ConversationChance: "
        f"{guild_reply_conversation_chance}%"
        f"  MultiReplyChance: "
        f"{guild_multi_reply_chance}%"
        f"  MultiAddressedBonus: "
        f"{guild_multi_addressed_bonus}%"
        f"  MaxResponders: "
        f"{guild_max_responders}"
    )
    logger.info(
        f"  FirstDelay: "
        f"{guild_first_delay_min}-"
        f"{guild_first_delay_max}s"
        f"  RecentMessages: "
        f"{guild_recent_messages}"
    )
    logger.info(
        f"  LoginGreeting: "
        f"{guild_login_enable}"
        f"  QuickChance: "
        f"{guild_login_quick_chance}%"
        f"  BusyChance: "
        f"{guild_login_busy_chance}%"
        f"  MultiReplyChance: "
        f"{guild_login_multi_chance}%"
        f"  MaxResponders: "
        f"{guild_login_max_responders}"
    )
    logger.info(
        f"  SummaryThreshold: "
        f"{guild_summary_threshold} chars"
        f"  SummaryInputCap: "
        f"{guild_summary_input_cap} chars"
    )
    logger.info("-" * 60)
    logger.info("Raid chatter:")
    logger.info(
        f"  MoraleEnable: "
        f"{config.get('LLMChatter.RaidChatter.MoraleEnable', 1)}"
    )
    logger.info("-" * 60)
    logger.info("Prompt / output:")
    logger.info(
        f"  ActionChance: "
        f"{config.get('LLMChatter.ActionChance', 10)}%"
        f"  EmoteChance: "
        f"{config.get('LLMChatter.EmoteChance', 20)}%"
        f"  RaceLoreChance: "
        f"{config.get('LLMChatter.RaceLoreChance', 15)}%"
    )
    logger.info("-" * 60)
    logger.info("Safety / performance:")
    logger.info(
        f"  MaxTokens: "
        f"{config.get('LLMChatter.MaxTokens', 350)}"
        f"  ConversationMaxTokens: "
        f"{config.get('LLMChatter.ConversationMaxTokens', 700)}"
        f"  Temperature: "
        f"{config.get('LLMChatter.Temperature', 0.8)}"
    )
    logger.info(
        f"  MaxMessageLength: "
        f"{config.get('LLMChatter.MaxMessageLength', 250)}"
        f"  MaxPendingRequests: "
        f"{config.get('LLMChatter.MaxPendingRequests', 5)}"
        f"  MaxBotsPerZone: "
        f"{config.get('LLMChatter.MaxBotsPerZone', 8)}"
    )
    logger.info(
        f"  Bridge.PollInterval: "
        f"{config.get('LLMChatter.Bridge.PollIntervalSeconds', 1)}s"
        f"  Bridge.MaxConcurrent: "
        f"{config.get('LLMChatter.Bridge.MaxConcurrent', 5)}"
        f"  InterSystemStagger: "
        f"{inter_stagger_min}s\u2013{inter_stagger_max}s"
    )
    logger.info(
        f"  MessageDelayMin: "
        f"{config.get('LLMChatter.MessageDelayMin', 1000)}ms"
        f"  MessageDelayMax: "
        f"{config.get('LLMChatter.MessageDelayMax', 30000)}ms"
    )
    logger.info(
        f"  DistanceUnit: "
        f"{config.get('LLMChatter.DistanceUnit', 'yards')}"
        f"  BotSpeakerCooldown: "
        f"{config.get('LLMChatter.BotSpeakerCooldownSeconds', 120)}s"
    )
    logger.info(
        f"  EventExpiration: "
        f"{config.get('LLMChatter.EventExpirationSeconds', 600)}s"
    )
    logger.info(
        f"  BGChatter.MaxTokens: "
        f"{config.get('LLMChatter.BGChatter.MaxTokens', 300)}"
    )
    logger.info("=" * 60)

    # Full active config, so users can confirm every value the bridge
    # actually loaded without opening the file. Secrets are masked.
    logger.info(
        f"Active config ({len(config)} keys) from {args.config}:"
    )
    for line in format_config_for_log(
        config, parse_config_sections(args.config)
    ):
        logger.info(line)
    logger.info("=" * 60)

    # Startup health check (preflight). Surfaces the most
    # common "bots won't chat" failures (DB creds, missing /
    # placeholder API key, unreachable LLM endpoint) in the
    # container logs and loud-exits on a critical failure.
    if config.get('LLMChatter.HealthCheck.Enable', '1') == '1':
        do_llm = config.get(
            'LLMChatter.HealthCheck.LLMProbe', '1'
        ) == '1'
        config['__healthcheck_config_path__'] = args.config
        try:
            from chatter_healthcheck import (
                run_all_checks,
                has_critical_failure,
                render_text_report,
                save_report_file,
            )
            results = run_all_checks(
                config, do_llm_probe=do_llm
            )
            for line in render_text_report(
                results, args.config
            ).splitlines():
                logger.info(line)
            # Also persist the report to a plain-text file so
            # users can open it directly (Docker users via the
            # /logs bind mount) without scraping container logs.
            hc_log_path = config.get(
                'LLMChatter.HealthCheck.LogPath', ''
            ).strip()
            if not hc_log_path:
                base_dir = snapshot_dir or (
                    _os.path.dirname(_log_path) or '/logs'
                )
                hc_log_path = _os.path.join(
                    base_dir, 'healthcheck.log'
                )
            if save_report_file(
                hc_log_path, results, args.config
            ):
                logger.info(
                    "Health check report written to %s",
                    hc_log_path,
                )
            else:
                logger.warning(
                    "Could not write health check report to %s",
                    hc_log_path,
                )
            if has_critical_failure(results):
                logger.error("=" * 60)
                logger.error(
                    "mod-llm-chatter HEALTH CHECK FAILED — "
                    "bots will not chat. Fix the items marked "
                    "[FAIL] above."
                )
                logger.error("=" * 60)
                sys.exit(1)
        except SystemExit:
            raise
        except Exception as exc:
            logger.error(
                "Health check could not run: %s", exc
            )

    # Validate event registry at startup
    validate_registry()

    # Wait for database to be ready
    # (handles Docker startup order)
    if not wait_for_database(config):
        sys.exit(1)

    # Startup cleanup: reset any events stuck in
    # 'processing' from previous crash
    if use_event_system:
        db = None
        try:
            db = get_db_connection(config)
            reset_stuck_processing_events(db)
            discard_ready_precache(db)
            normalize_active_group_personalities(db, config)

            # Memory system startup recovery
            if int(config.get(
                'LLMChatter.Memory.Enable', 1
            )):
                from chatter_memory import (
                    activate_orphaned_memories,
                    rehydrate_active_sessions,
                )
                session_min = int(config.get(
                    'LLMChatter.Memory'
                    '.SessionMinutes', 3
                ))
                activate_orphaned_memories(
                    db, session_min,
                    int(config.get(
                        'LLMChatter.Memory'
                        '.MaxPerBotPlayer', 30
                    )),
                )
                rehydrate_active_sessions(db)
        except Exception:
            logger.error(
                "Startup memory rehydration failed",
                exc_info=True,
            )
        finally:
            if db:
                try:
                    db.close()
                except Exception:
                    pass

    # Main loop
    last_cleanup = 0
    cleanup_interval = 60  # every 60 seconds
    last_db_snapshot = 0
    db_snapshot_interval = 10  # every 10 seconds
    last_idle_check = 0
    idle_check_interval = int(config.get(
        'LLMChatter.GroupChatter.IdleCheckInterval',
        30
    ))
    last_cache_refill = 0
    cache_refill_interval = 30  # every 30 seconds
    last_question_check = 0
    last_reactivity = 0
    reactivity_interval = max(1, int(config.get(
        'LLMChatter.Letters.PollSeconds', 30
    )))
    question_check_interval = int(config.get(
        'LLMChatter.GroupChatter.'
        'BotQuestionCheckInterval',
        30
    ))
    last_tone_regen = 0
    tone_regen_interval = int(config.get(
        'LLMChatter.Bridge.ToneRegenIntervalSeconds',
        60
    ))

    executor = ThreadPoolExecutor(
        max_workers=max_concurrent + 4
    )
    active_futures = []
    active_event_ids = set()
    group_locks = {}
    group_locks_lock = threading.Lock()
    # Background task futures
    precache_future = None
    idle_chatter_future = None
    bot_question_future = None
    legacy_future = None
    tone_regen_future = None
    reactivity_future = None
    guild_profile_future = None
    last_guild_profile_scan = 0
    # Track online→offline transition for full wipe
    was_players_online = True
    # Assume company until proven otherwise: if the first
    # database check fails we would rather poll quickly than
    # leave a player waiting on a stale idle interval.
    players_online = True

    def _harvest_future(f, name):
        """Consume any unexpected worker failure."""
        try:
            f.result()
        except Exception:
            logger.error(
                "Background worker '%s' failed",
                name, exc_info=True,
            )

    while True:
        try:
            # Prune completed event futures
            still_active = []
            for f in active_futures:
                if f.done():
                    active_event_ids.discard(
                        f.event_id
                    )
                    try:
                        f.result()
                    except Exception:
                        logger.error(
                            "Event future failed",
                            exc_info=True,
                        )
                else:
                    still_active.append(f)
            active_futures = still_active
            active_group_ids = {
                future.group_id
                for future in active_futures
                if getattr(future, 'group_id', None)
            }

            # Prune background task futures
            if (
                precache_future
                and precache_future.done()
            ):
                _harvest_future(
                    precache_future, "pre-cache"
                )
                precache_future = None
            if (
                idle_chatter_future
                and idle_chatter_future.done()
            ):
                _harvest_future(
                    idle_chatter_future,
                    "idle-chatter"
                )
                idle_chatter_future = None
            if (
                bot_question_future
                and bot_question_future.done()
            ):
                _harvest_future(
                    bot_question_future,
                    "bot-question"
                )
                bot_question_future = None
            if (
                legacy_future
                and legacy_future.done()
            ):
                _harvest_future(
                    legacy_future,
                    "legacy-requests"
                )
                legacy_future = None
            if (
                reactivity_future
                and reactivity_future.done()
            ):
                _harvest_future(
                    reactivity_future, "reactivity",
                )
                reactivity_future = None
            if (
                tone_regen_future
                and tone_regen_future.done()
            ):
                _harvest_future(
                    tone_regen_future,
                    "tone-regeneration"
                )
                tone_regen_future = None

            if guild_profile_future and guild_profile_future.done():
                _harvest_future(guild_profile_future, "guild-profiles")
                guild_profile_future = None

            # DB connection with proper lifecycle
            db = None
            try:
                db = get_db_connection(config)
                current_time = time.time()

                # Global gate: skip all work if no
                # real players are online. Handles
                # clean logout, crash, and alt-F4.
                players_online = (
                    any_real_players_online(db)
                )

                # Transition online → offline: wipe
                # all ephemeral session data once
                if (
                    was_players_online
                    and not players_online
                ):
                    cleanup_all_session_data(db)
                    try:
                        from chatter_memory import (
                            clear_all_sessions,
                        )
                        clear_all_sessions()
                    except Exception:
                        logger.error(
                            "clear_all_sessions failed",
                            exc_info=True,
                        )
                was_players_online = players_online

                # Periodic cleanup (fast SQL,
                # stays on main thread)
                if (
                    current_time
                    - last_cleanup
                    >= cleanup_interval
                ):
                    if use_event_system:
                        cleanup_expired_events(
                            db, active_event_ids
                        )
                        evicted_group_locks = (
                            _evict_unused_group_locks(
                                group_locks,
                                group_locks_lock,
                                active_group_ids,
                            )
                        )
                    # Purge stale groups whose
                    # player went offline (runs
                    # regardless of UseEventSystem)
                    cleanup_stale_groups(db)
                    # Settle the memories of sessions
                    # that ended without a farewell
                    # (logout, crash), not only at the
                    # next bridge start.
                    if int(config.get(
                        'LLMChatter.Memory.Enable', 1
                    )):
                        from chatter_memory import (
                            activate_orphaned_memories,
                        )
                        activate_orphaned_memories(
                            db,
                            int(config.get(
                                'LLMChatter.Memory'
                                '.SessionMinutes', 3
                            )),
                            int(config.get(
                                'LLMChatter.Memory'
                                '.MaxPerBotPlayer', 30
                            )),
                        )
                    # Race names the worldserver
                    # wrote at its last startup
                    load_race_names(db)
                    last_cleanup = current_time

                # DB state snapshot for log viewer
                if (
                    snapshot_dir
                    and
                    current_time
                    - last_db_snapshot
                    >= db_snapshot_interval
                ):
                    _write_db_snapshot(
                        db, snapshot_dir
                    )
                    last_db_snapshot = current_time

                # Legacy requests (General ambient chatter).
                # Cheap backlog check on the already-open
                # connection avoids opening a brand-new DB
                # connection every poll cycle when the queue
                # is empty (was pegging CPU continuously).
                if (
                    players_online
                    and not legacy_future
                    and _has_pending_legacy_requests(db)
                ):
                    legacy_future = (
                        executor.submit(
                            _run_in_worker,
                            "legacy-requests",
                            process_pending_requests,
                            client, config
                        )
                    )

                if (
                    players_online
                    and not tone_regen_future
                    and current_time
                    - last_tone_regen
                    >= tone_regen_interval
                ):
                    last_tone_regen = current_time
                    tone_regen_future = (
                        executor.submit(
                            _run_in_worker,
                            "tone-regeneration",
                            regenerate_missing_identity_tones,
                            client, config
                        )
                    )

                # Fetch + dispatch events
                dispatched = 0
                if use_event_system and players_online:
                    available = (
                        max_concurrent
                        - len(active_futures)
                    )
                    if available > 0:
                        events = (
                            fetch_pending_events(
                                db, config,
                                available
                            )
                        )
                        for event in events:
                            gid = event.get(
                                '_group_id'
                            )
                            if gid:
                                glock = _get_group_lock(
                                    group_locks,
                                    group_locks_lock,
                                    gid,
                                    priority_banded=(
                                        priority_bridge_yield
                                    ),
                                    urgent=_event_is_urgent(
                                        event,
                                        urgent_floor
                                    ),
                                )
                                future = (
                                    executor
                                    .submit(
                                        _run_with_group_lock,
                                        glock,
                                        process_single_event,
                                        event,
                                        client,
                                        config
                                    )
                                )
                            else:
                                future = (
                                    executor
                                    .submit(
                                        process_single_event,
                                        event,
                                        client,
                                        config
                                    )
                                )
                            future.event_id = (
                                event['id']
                            )
                            future.group_id = gid
                            active_event_ids.add(
                                event['id']
                            )
                            active_futures.append(
                                future
                            )
                            dispatched += 1

                if (
                    players_online
                    and guild_profiles_enabled(config)
                    and guild_profile_future is None
                    and current_time - last_guild_profile_scan
                    >= profile_config_int(
                        config, 'LLMChatter.Profile.GuildScanIntervalSeconds',
                        15, 1,
                    )
                    and not _has_urgent_event_backlog(db, _PRIORITY_URGENT_FLOOR)
                ):
                    last_guild_profile_scan = current_time
                    guild_profile_future = executor.submit(
                        _run_in_worker, "guild-profiles",
                        prepare_guild_profiles, client, config,
                    )

                # Idle chatter -> worker pool
                if (
                    players_online
                    and use_event_system
                    and group_chatter_enabled
                    and not idle_chatter_future
                    and current_time
                    - last_idle_check
                    >= idle_check_interval
                ):
                    last_idle_check = current_time
                    idle_chatter_future = (
                        executor.submit(
                            _run_in_worker,
                            "idle-chatter",
                            check_idle_group_chatter,
                            client, config
                        )
                    )

                # Bot questions -> worker pool
                if (
                    players_online
                    and use_event_system
                    and group_chatter_enabled
                    and not bot_question_future
                    and current_time
                    - last_question_check
                    >= question_check_interval
                ):
                    last_question_check = current_time
                    bot_question_future = (
                        executor.submit(
                            _run_in_worker,
                            "bot-question",
                            check_bot_questions,
                            client, config
                        )
                    )

                # Letters and rumors -> worker pool. Deeds and
                # due letters do not wait for anyone to be online.
                if (
                    (
                        letters_enabled(config)
                        or rumors_enabled(config)
                    )
                    and not reactivity_future
                    and current_time
                    - last_reactivity
                    >= reactivity_interval
                ):
                    last_reactivity = current_time
                    reactivity_future = (
                        executor.submit(
                            _run_in_worker,
                            "reactivity",
                            process_reactivity,
                            client, config
                        )
                    )

                # Pre-cache -> worker pool
                if (
                    players_online
                    and precache_enabled
                    and not precache_future
                    and current_time
                    - last_cache_refill
                    >= cache_refill_interval
                ):
                    last_cache_refill = current_time
                    precache_future = (
                            executor.submit(
                                _run_in_worker,
                                "pre-cache",
                                refill_precache_pool,
                                client, config
                            )
                        )

            finally:
                if db:
                    try:
                        db.close()
                    except Exception:
                        pass

            # Poll cadence adapts rather than being fixed.
            # A hardcoded fast poll burns CPU on an empty
            # server; the configured interval applied
            # unconditionally adds itself to every direct
            # player reply. So: stay fast while anyone is
            # online or work is still in flight, and fall
            # back to Bridge.PollIntervalSeconds only when
            # the server is genuinely idle. Background tasks
            # self-rate-limit via their own last_X / interval
            # checks either way.
            work_in_flight = bool(
                active_futures
                or precache_future
                or idle_chatter_future
                or bot_question_future
                or legacy_future
                or tone_regen_future
            )
            time.sleep(_poll_delay(
                players_online, work_in_flight,
                active_poll_interval, poll_interval,
            ))

        except KeyboardInterrupt:
            executor.shutdown(wait=False)
            # Drain memory executor
            try:
                from chatter_memory import (
                    memory_executor,
                )
                memory_executor.shutdown(wait=True)
            except Exception:
                logger.error(
                    "Memory executor shutdown failed",
                    exc_info=True,
                )
            break
        except Exception:
            logger.error(
                "Main loop iteration failed",
                exc_info=True,
            )
            time.sleep(poll_interval)


if __name__ == '__main__':
    main()

"""DB/query helpers extracted from chatter_shared (N15/N16)."""

import logging
import threading
import time
from typing import Dict, List, Optional, Tuple

import mysql.connector

from chatter_party_gate import reserve_party_slot
from chatter_constants import (
    CAPITAL_CITY_ZONES,
    CLASS_IDS,
    CLASS_NAMES,
    EMOTE_LIST,
    RACE_NAMES,
    ALLIANCE_RACE_IDS,
    HORDE_RACE_IDS,
    WEAPON_SUBCLASS_NAMES,
    ZONE_COORDINATES,
    ZONE_LEVELS,
)
from chatter_text import split_action_prefix, strip_emojis
from spell_names import SPELL_DESCRIPTIONS, SPELL_NAMES
from talent_data import TALENT_SPELLS, TALENT_TABS

logger = logging.getLogger(__name__)

# =====================================================================
# Lightweight TTL caches (module-level, thread-safe via _cache_lock)
# =====================================================================
_char_info_cache: dict = {}
_talent_cache: dict = {}
_online_cache: dict = {}
_weapon_cache: dict = {}
_pet_cache: dict = {}
# Shorter than the other caches because this one answers
# "is a pet out right now", which a hunter changes mid-play
# by dismissing or calling one, rather than the far more
# stable "does this character own a pet".
_PET_CACHE_TTL = 60
_cache_lock = threading.Lock()


def _cache_get(cache: dict, key, ttl: float):
    """Return cached value if within TTL, else None."""
    with _cache_lock:
        entry = cache.get(key)
        if entry and (time.time() - entry['ts']) < ttl:
            return entry['data']
        if entry:
            del cache[key]  # expired
        return None


def _cache_put(cache: dict, key, value, max_size: int = 500):
    """Store value in cache, evicting oldest if full."""
    with _cache_lock:
        if len(cache) >= max_size and key not in cache:
            oldest = min(
                cache, key=lambda k: cache[k]['ts']
            )
            del cache[oldest]
        cache[key] = {'data': value, 'ts': time.time()}


class ZoneDataCache:
    """Cache for zone-specific quest and mob data.

    Thread-safe: all methods are protected by a lock
    for concurrent access from worker threads.
    """

    def __init__(self, ttl_seconds: int = 600):
        self.ttl = ttl_seconds
        self._lock = threading.Lock()
        self.quest_cache: Dict[int, Tuple[List[dict], float]] = {}
        self.mob_cache: Dict[Tuple[int, int], Tuple[List[str], float]] = {}

    def get_quests(self, zone_id: int) -> Optional[List[dict]]:
        with self._lock:
            if zone_id in self.quest_cache:
                data, timestamp = self.quest_cache[zone_id]
                if time.time() - timestamp < self.ttl:
                    return data
            return None

    def set_quests(self, zone_id: int, quests: List[dict]):
        with self._lock:
            self.quest_cache[zone_id] = (quests, time.time())

    def get_mobs(
        self, zone_id: int, bot_level: int
    ) -> Optional[List[str]]:
        with self._lock:
            key = (zone_id, bot_level)
            if key in self.mob_cache:
                data, timestamp = self.mob_cache[key]
                if time.time() - timestamp < self.ttl:
                    return data
            return None

    def set_mobs(
        self, zone_id: int, bot_level: int, mobs: List[str]
    ):
        with self._lock:
            self.mob_cache[(zone_id, bot_level)] = (
                mobs, time.time()
            )


# Global cache instance
zone_cache = ZoneDataCache()


def get_db_connection(config: dict, database: str = None):
    """Create database connection from config."""
    return mysql.connector.connect(
        host=config.get('LLMChatter.Database.Host', 'localhost'),
        port=int(config.get('LLMChatter.Database.Port', 3306)),
        user=config.get('LLMChatter.Database.User', 'acore'),
        password=config.get(
            'LLMChatter.Database.Password', 'acore'
        ),
        database=database or config.get(
            'LLMChatter.Database.Name', 'acore_characters'
        ),
        # Buffered cursors free the server-side result at
        # execute() time, preventing "Unread result found"
        # errors on the C-extension connector (cext) when a
        # prior cursor is left unclosed. See issue #31.
        buffered=True,
    )


_creature_entry_col = None


def get_creature_entry_column(db):
    """Resolve the creature-entry column name once, cached.

    Upstream AzerothCore renamed creature.id1 -> creature.id
    (PR #25197, migration 2026_06_16_00). Detect which column
    this server's schema uses so queries work on both the old
    and updated source trees. Returns 'id' or 'id1'.
    """
    global _creature_entry_col
    if _creature_entry_col:
        return _creature_entry_col
    try:
        cursor = db.cursor()
        cursor.execute(
            "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = 'acore_world' "
            "AND TABLE_NAME = 'creature' "
            "AND COLUMN_NAME IN ('id', 'id1') "
            "ORDER BY (COLUMN_NAME = 'id') DESC LIMIT 1"
        )
        row = cursor.fetchone()
        cursor.close()
        _creature_entry_col = (row[0] if row else 'id')
    except Exception:
        _creature_entry_col = 'id'
    return _creature_entry_col


# Race names the worldserver wrote at startup, for races outside
# RACE_NAMES (added through ChrRaces). Replaced, never mutated, by
# load_race_names() so worker threads always read a whole dict.
_server_race_names: Dict[int, str] = {}


def load_race_names(db) -> None:
    """Refresh the race names from llm_chatter_race_names.

    Keeps the previous names when the table cannot be read (not
    created yet, or the worldserver has not started).
    """
    global _server_race_names
    try:
        cursor = db.cursor(dictionary=True)
        cursor.execute(
            "SELECT race_id, name FROM llm_chatter_race_names"
        )
        rows = cursor.fetchall()
        cursor.close()
    except Exception:
        logger.debug("Could not read race names", exc_info=True)
        return
    _server_race_names = {
        int(row['race_id']): row['name']
        for row in rows if row.get('name')
    }


def get_race_name(race_id: int, default: str = "Unknown") -> str:
    """Get human-readable race name from race ID."""
    return (
        RACE_NAMES.get(race_id)
        or _server_race_names.get(race_id, default)
    )


def wait_for_database(
    config: dict,
    max_retries: int = 30,
    initial_delay: float = 2.0
) -> bool:
    """Wait for database to become available with exponential backoff."""
    delay = initial_delay
    for attempt in range(1, max_retries + 1):
        try:
            conn = get_db_connection(config)
            conn.close()
            return True
        except Exception as e:
            if attempt == max_retries:
                return False
            time.sleep(delay)
            delay = min(delay * 1.5, 30.0)

    return False


def _get_zone_level_range(
    zone_id: int, bot_level: int
) -> Tuple[int, int]:
    """Get level range for a zone, falling back to bot level."""
    if zone_id in ZONE_LEVELS:
        return ZONE_LEVELS[zone_id]
    return (max(1, bot_level - 5), bot_level + 5)


def query_zone_quests(
    config: dict, zone_id: int, bot_level: int
) -> List[dict]:
    """Query quests available in a zone with rewards."""
    cached = zone_cache.get_quests(zone_id)
    if cached is not None:
        return cached

    try:
        db = get_db_connection(config, 'acore_world')
        cursor = db.cursor(dictionary=True)

        cursor.execute("""
            SELECT
                MIN(q.ID) as quest_id,
                q.LogTitle as quest_name,
                MIN(q.QuestLevel) as quest_level,
                MIN(LEFT(q.LogDescription, 150)) as description,
                MIN(q.RewardMoney) as reward_money,
                MIN(i1.entry) as item1_id,
                MIN(i1.name) as item1_name,
                MIN(i1.Quality) as item1_quality,
                MIN(i2.entry) as item2_id,
                MIN(i2.name) as item2_name,
                MIN(i2.Quality) as item2_quality
            FROM quest_template q
            LEFT JOIN item_template i1
                ON q.RewardItem1 = i1.entry
            LEFT JOIN item_template i2
                ON q.RewardItem2 = i2.entry
            WHERE q.QuestSortID = %s
              AND q.QuestLevel BETWEEN %s AND %s
              AND q.LogTitle IS NOT NULL
              AND q.LogTitle != ''
              AND q.LogTitle NOT LIKE '<%%'
            GROUP BY q.LogTitle
            ORDER BY RAND()
            LIMIT 20
        """, (zone_id, max(1, bot_level - 5), bot_level + 8))

        quests = cursor.fetchall()
        db.close()

        zone_cache.set_quests(zone_id, quests)
        return quests

    except Exception:
        return []


def query_zone_mobs(
    config: dict, zone_id: int, bot_level: int
) -> List[str]:
    """Query hostile mob names from the specific zone."""
    # No hostile creatures in capital cities
    if zone_id in CAPITAL_CITY_ZONES:
        return []

    min_level, max_level = _get_zone_level_range(zone_id, bot_level)

    cached = zone_cache.get_mobs(zone_id, bot_level)
    if cached is not None:
        return cached

    try:
        db = get_db_connection(config, 'acore_world')
        cursor = db.cursor(dictionary=True)

        mobs = []

        mob_filter = """
            ct.type IN (1, 2, 3, 4, 5, 6, 7, 9, 10)
            AND ct.faction NOT IN (
                35, 55, 79, 80, 84, 126, 875, 876, 1078, 1080
            )
            AND ct.unit_flags = 0
            AND ct.npcflag = 0
            AND ct.name NOT LIKE '%%Trigger%%'
            AND ct.name NOT LIKE '%%Invisible%%'
            AND ct.name NOT LIKE '%%Bunny%%'
            AND ct.name NOT LIKE '%%DND%%'
            AND ct.name NOT LIKE '%%Spirit%%'
            AND ct.name NOT LIKE '%%Quest%%'
            AND ct.name NOT LIKE '%%(%%'
            AND ct.name NOT LIKE '%%[%%'
            AND ct.name NOT LIKE '%%<%%'
            AND LENGTH(ct.name) > 3
        """

        if zone_id in ZONE_COORDINATES:
            map_id, min_x, max_x, min_y, max_y = (
                ZONE_COORDINATES[zone_id]
            )
            entry_col = get_creature_entry_column(db)
            cursor.execute(f"""
                SELECT DISTINCT ct.entry, ct.name
                FROM creature c
                JOIN creature_template ct ON c.{entry_col} = ct.entry
                WHERE c.map = %s
                  AND c.position_x BETWEEN %s AND %s
                  AND c.position_y BETWEEN %s AND %s
                  AND ct.minlevel >= %s
                  AND ct.maxlevel <= %s
                  AND {mob_filter}
                ORDER BY RAND()
                LIMIT 50
            """, (
                map_id, min_x, max_x, min_y, max_y,
                max(1, min_level - 3), max_level + 5
            ))
            mobs = [
                row['name']
                for row in cursor.fetchall()
                if row['name']
            ]

        if not mobs:
            cursor.execute(f"""
                SELECT DISTINCT ct.entry, ct.name
                FROM creature_template ct
                WHERE ct.minlevel >= %s
                  AND ct.maxlevel <= %s
                  AND {mob_filter}
                ORDER BY RAND()
                LIMIT 50
            """, (max(1, min_level - 2), max_level + 3))
            mobs = [
                row['name']
                for row in cursor.fetchall()
                if row['name']
            ]

        db.close()

        zone_cache.set_mobs(zone_id, bot_level, mobs)
        return mobs

    except Exception:
        return []


def _npc_function_from_flags(npcflag: int, subname: str = '') -> str:
    """Return a concise gameplay/social function for an NPC."""
    roles = []
    flag_roles = [
        (2, 'quest giver'),
        (16, 'trainer'),
        (128, 'merchant'),
        (8192, 'flight master'),
        (32768, 'spirit healer'),
        (65536, 'innkeeper'),
        (131072, 'banker'),
        (262144, 'petition vendor'),
        (524288, 'tabard designer'),
        (1048576, 'battlemaster'),
        (2097152, 'auctioneer'),
        (4194304, 'stable master'),
        (8388608, 'guild banker'),
    ]
    for bit, label in flag_roles:
        if npcflag & bit:
            roles.append(label)

    lower_sub = (subname or '').lower()
    if 'guard' in lower_sub and 'guard' not in roles:
        roles.append('guard')
    if 'vendor' in lower_sub and 'merchant' not in roles:
        roles.append('merchant')
    if 'trainer' in lower_sub and 'trainer' not in roles:
        roles.append('trainer')

    return ', '.join(roles[:3]) or subname or 'local NPC'


def _creature_type_name(type_id: int) -> str:
    """Map creature_template.type to a readable kind."""
    return {
        1: 'beast',
        2: 'dragonkin',
        3: 'demon',
        4: 'elemental',
        5: 'giant',
        6: 'undead',
        7: 'humanoid',
        8: 'critter',
        9: 'mechanical',
        10: 'not specified',
        11: 'totem',
        12: 'non-combat pet',
        13: 'gas cloud',
    }.get(int(type_id or 0), 'unknown')


def _unit_class_name(unit_class: int) -> str:
    """Map creature_template.unit_class to a readable combat class."""
    return {
        1: 'warrior-like',
        2: 'paladin-like',
        4: 'rogue-like',
        8: 'mage-like',
    }.get(int(unit_class or 0), '')


# Gender of a creature template from its models (world DB), or NULL.
# Conservative: every model needs creature_model_info metadata, none may
# have a DisplayID_Other_Gender alternate (the core can swap a spawn to it
# at random), and all models must agree on male (0) or female (1);
# GENDER_NONE (2), mixed or missing models stay unknown.
NPC_MODEL_GENDER_SQL = """(
    SELECT CASE
        WHEN COUNT(*) > 0
         AND COUNT(cmi.DisplayID) = COUNT(*)
         AND SUM(CASE WHEN cmi.DisplayID_Other_Gender <> 0
                      THEN 1 ELSE 0 END) = 0
         AND COUNT(DISTINCT cmi.Gender) = 1
         AND MIN(cmi.Gender) IN (0, 1)
        THEN MIN(cmi.Gender)
    END
    FROM creature_template_model ctm
    LEFT JOIN creature_model_info cmi
        ON cmi.DisplayID = ctm.CreatureDisplayID
    WHERE ctm.CreatureID = ct.entry
)"""


def query_zone_npcs(
    config: dict, zone_id: int, limit: int = 40
) -> List[dict]:
    """Query gossip-worthy NPCs spawned in a zone.

    Focuses on named/service NPCs rather than hostile mobs.
    """
    if not zone_id:
        return []

    # Deferred: chatter_member_gender imports chatter_shared, which
    # imports chatter_db.
    from chatter_member_gender import gender_from_id

    try:
        db = get_db_connection(config, 'acore_world')
        cursor = db.cursor(dictionary=True)
        rows = []

        npc_filter = """
            (
                ct.npcflag <> 0
                OR (
                    ct.subname IS NOT NULL
                    AND TRIM(ct.subname) <> ''
                )
                OR ct.name LIKE '%%Guard%%'
                OR ct.subname LIKE '%%Guard%%'
            )
            AND ct.type <> 8
            AND ct.name NOT LIKE '%%Trigger%%'
            AND ct.name NOT LIKE '%%Invisible%%'
            AND ct.name NOT LIKE '%%Bunny%%'
            AND ct.name NOT LIKE '%%DND%%'
            AND ct.name NOT LIKE '%%Spirit%%'
            AND ct.name NOT LIKE '%%Quest Credit%%'
            AND ct.name NOT LIKE '%%(%%'
            AND ct.name NOT LIKE '%%[%%'
            AND ct.name NOT LIKE '%%<%%'
            AND LENGTH(ct.name) > 3
        """

        if zone_id in ZONE_COORDINATES:
            map_id, min_x, max_x, min_y, max_y = (
                ZONE_COORDINATES[zone_id]
            )
            entry_col = get_creature_entry_column(db)
            # Deferred import -- chatter_shared imports
            # FROM chatter_db, so a top-level import here
            # would be circular.
            from chatter_shared import (
                get_language_locale_code,
            )
            locale = get_language_locale_code()
            cursor.execute(f"""
                SELECT DISTINCT
                    ct.entry, ct.name, ct.subname,
                    ctl.Title AS subname_locale,
                    ct.npcflag, ct.type, ct.unit_class,
                    ct.minlevel, ct.maxlevel,
                    {NPC_MODEL_GENDER_SQL} AS model_gender
                FROM creature c
                JOIN creature_template ct ON c.{entry_col} = ct.entry
                LEFT JOIN creature_template_locale ctl
                    ON ctl.entry = ct.entry
                    AND ctl.locale = %s
                WHERE c.map = %s
                  AND c.position_x BETWEEN %s AND %s
                  AND c.position_y BETWEEN %s AND %s
                  AND {npc_filter}
                ORDER BY RAND()
                LIMIT %s
            """, (
                locale, map_id, min_x, max_x, min_y, max_y,
                limit,
            ))
            rows = cursor.fetchall()

        db.close()

        results = []
        for row in rows:
            npcflag = int(row.get('npcflag') or 0)
            subname = row.get('subname') or ''
            # Blizzard-localized Title when available
            # (creature_template_locale); function-role
            # keyword matching below still uses the raw
            # English subname since flag_roles/keywords
            # are English-only.
            subname_display = (
                row.get('subname_locale') or subname
            )
            results.append({
                'entry': int(row.get('entry') or 0),
                'name': row.get('name') or 'Unknown NPC',
                'subname': subname_display,
                'function': _npc_function_from_flags(
                    npcflag, subname
                ),
                'kind': _creature_type_name(row.get('type') or 0),
                'combat_class': _unit_class_name(
                    row.get('unit_class') or 0
                ),
                'minlevel': int(row.get('minlevel') or 0),
                'maxlevel': int(row.get('maxlevel') or 0),
                'gender': gender_from_id(row.get('model_gender')),
            })
        return results

    except Exception:
        return []


def query_zone_bot_gossip_targets(
    cursor, zone_id: int, exclude_guids=None, limit: int = 30
) -> List[dict]:
    """Return online random bots in a zone for gossip targets."""
    # Local import: chatter_shared imports chatter_db at load time.
    from chatter_shared import get_gender_label

    if not zone_id:
        return []

    exclude_guids = {
        int(g) for g in (exclude_guids or []) if g
    }
    cursor.execute("""
        SELECT DISTINCT
            c.guid, c.name, c.class, c.race,
            c.level, c.zone, c.gender
        FROM characters c
        JOIN acore_auth.account a
            ON c.account = a.id
        WHERE c.online = 1
          AND c.zone = %s
          AND a.username LIKE 'RNDBOT%%%%'
        ORDER BY RAND()
        LIMIT %s
    """, (zone_id, limit))

    targets = []
    for row in cursor.fetchall():
        guid = int(row.get('guid') or 0)
        if guid in exclude_guids:
            continue
        targets.append({
            'guid': guid,
            'name': row.get('name') or 'Unknown bot',
            'class': CLASS_NAMES.get(
                int(row.get('class') or 0), 'Adventurer'
            ),
            'race': get_race_name(int(row.get('race') or 0)),
            'level': int(row.get('level') or 0),
            'zone_id': int(row.get('zone') or 0),
            'gender': (
                get_gender_label(int(row['gender']))
                if row.get('gender') is not None else ''
            ),
        })
    return targets


def query_bot_spells(
    config: dict,
    class_name: str,
    bot_level: int
) -> List[dict]:
    """Query class-appropriate spells for a bot.

    Uses trainer_spell + spell_dbc from acore_world,
    falling back to SPELL_NAMES dict for missing names.
    """
    class_id = CLASS_IDS.get(class_name)
    if not class_id:
        return []

    try:
        db = get_db_connection(config, 'acore_world')
        cursor = db.cursor(dictionary=True)

        cursor.execute("""
            SELECT DISTINCT
                ts.SpellId as spell_id,
                ts.ReqLevel as req_level,
                COALESCE(
                    sd.Name_Lang_enUS, NULL
                ) as spell_name
            FROM trainer t
            JOIN trainer_spell ts
                ON t.Id = ts.TrainerId
            LEFT JOIN spell_dbc sd
                ON ts.SpellId = sd.ID
            WHERE t.Type = 0
              AND t.Requirement = %s
              AND ts.ReqLevel <= %s
              AND ts.ReqLevel > 0
            ORDER BY RAND()
            LIMIT 10
        """, (class_id, bot_level))

        spells = cursor.fetchall()
        db.close()

        # Fill in missing names from SPELL_NAMES dict
        # and add descriptions for richer prompts
        result = []
        for spell in spells:
            name = spell.get('spell_name')
            if not name:
                name = SPELL_NAMES.get(
                    spell['spell_id']
                )
            if name:
                desc = SPELL_DESCRIPTIONS.get(
                    spell['spell_id'], ''
                )
                result.append({
                    'spell_id': spell['spell_id'],
                    'spell_name': name,
                    'spell_desc': desc,
                    'req_level': spell['req_level'],
                })

        return result

    except Exception:
        return []


def validate_emote(emote_str: Optional[str]) -> Optional[str]:
    """Clean and validate an emote string from LLM output.

    Returns a valid emote name or None.
    """
    if not emote_str or not isinstance(emote_str, str):
        return None
    cleaned = emote_str.strip().lower()
    # Strip quotes the LLM might add
    cleaned = cleaned.strip('"').strip("'")
    if cleaned in EMOTE_LIST and cleaned != 'none':
        return cleaned
    return None


# Event extra_data key (+ sequence) C++ sets after sending a party
# chain line: 1 when the whole group heard it, 0 otherwise.
# Mirrors LLM_CHATTER_CHAIN_HEARD_KEY_PREFIX in LLMChatterDelivery.cpp.
CHAIN_HEARD_KEY_PREFIX = 'party_chain_heard_'
# Event extra_data key (+ sequence) set before a held follow-up is
# queued at that sequence; C++ binds only such rows to the group that
# heard the line before them (LLM_CHATTER_CHAIN_HELD_KEY_PREFIX).
CHAIN_HELD_KEY_PREFIX = 'party_chain_held_'


def mark_held_follow_up(db, event_id: int, sequence: int) -> None:
    """Record on the event that the row at sequence is a held
    follow-up, before it is queued."""
    cursor = db.cursor()
    cursor.execute(
        "UPDATE llm_chatter_events "
        "SET extra_data = JSON_SET(extra_data, %s, 1) "
        "WHERE id = %s AND JSON_TYPE(extra_data) = 'OBJECT'",
        ('$.' + CHAIN_HELD_KEY_PREFIX + str(int(sequence)), event_id),
    )
    db.commit()


def message_delivery_state(db, message_id: int) -> str:
    """'pending' until delivery has finished with the row, then
    'spoken' or 'dropped' (a missing row counts as dropped)."""
    cursor = db.cursor()
    cursor.execute(
        "SELECT delivered, delivered_at, drop_reason "
        "FROM llm_chatter_messages WHERE id = %s",
        (message_id,),
    )
    row = cursor.fetchone()
    if not row:
        return 'dropped'
    if isinstance(row, dict):
        delivered = row.get('delivered')
        delivered_at = row.get('delivered_at')
        drop_reason = row.get('drop_reason')
    else:
        delivered, delivered_at, drop_reason = row[0], row[1], row[2]
    if not delivered or delivered_at is None:
        return 'pending'
    return 'dropped' if drop_reason else 'spoken'


def party_chain_state(
    db, antecedent_id: int, event_id: int, sequence: int,
) -> str:
    """Like message_delivery_state for a party chain line, except that a
    line sent to only part of the group counts as 'dropped': a held
    follow-up must answer only what the whole group heard. C++ records
    that outcome on the event before it finalizes the line."""
    state = message_delivery_state(db, antecedent_id)
    if state != 'spoken':
        return state
    cursor = db.cursor()
    cursor.execute(
        "SELECT JSON_EXTRACT(extra_data, %s) "
        "FROM llm_chatter_events WHERE id = %s",
        ('$.' + CHAIN_HEARD_KEY_PREFIX + str(int(sequence)), event_id),
    )
    row = cursor.fetchone()
    if isinstance(row, dict):
        row = list(row.values())
    heard = row[0] if row else None
    return 'spoken' if str(heard).strip() == '1' else 'dropped'


def settle_held_follow_up(
    db, follow_up_id: int, state: str,
    delay_seconds: int, drop_reason: str,
) -> None:
    """Release ('spoken') or cancel ('dropped') a follow-up inserted
    held, behind a line whose delivery state is given; 'pending' leaves
    it for C++ to settle when that line is delivered. Both updates only
    touch a row that is still held, so settling twice is harmless."""
    cursor = db.cursor()
    if state == 'spoken':
        cursor.execute(
            "UPDATE llm_chatter_messages "
            "SET deliver_at = DATE_ADD(NOW(), INTERVAL %s SECOND) "
            "WHERE id = %s AND delivered = 0 AND deliver_at IS NULL",
            (int(delay_seconds), follow_up_id),
        )
    elif state == 'dropped':
        cursor.execute(
            "UPDATE llm_chatter_messages "
            "SET delivered = 1, delivered_at = NOW(), drop_reason = %s "
            "WHERE id = %s AND delivered = 0 AND deliver_at IS NULL",
            (drop_reason, follow_up_id),
        )
    db.commit()


def insert_chat_message(
    db,
    bot_guid: int,
    bot_name: str,
    message: str,
    channel: str = 'party',
    delay_seconds: float = 2.0,
    event_id: int = None,
    queue_id: int = None,
    sequence: int = 0,
    emote: str = None,
    npc_spawn_id: int = None,
    player_guid: int = None,
    config: dict = None,
    group_id: int = None,
    delivery_policy: str = None,
    delivery_reason: str = None,
    owner_subsystem: str = None,
    addressee_player_guid: int = None,
    addressee_bot_guid: int = None,
    addressee_npc_spawn_id: int = None,
    held: bool = False,
    reserved_slot=None,
):
    """Insert a message into llm_chatter_messages.

    held=True stores the row with no deliver_at, so delivery never
    picks it up until something releases it (sets deliver_at).

    reserved_slot is a PartySlot from reserve_party_sequence(): the
    line was already reserved with the rest of its exchange, so the
    per-line party gate is skipped and delay_seconds is ignored. Its
    absolute epoch, when set, is stored as is so every line keeps the
    due time the reservation computed.

    Centralised helper replacing individual INSERT
    statements across the codebase. Handles the emote
    column transparently. Returns the new row id.

    owner_subsystem is the authoritative classifier read by
    C++ delivery to honor per-subsystem master toggles (e.g.
    LLMChatter.GroupChatter.Enable). When not supplied it is
    derived from the channel: party/raid -> 'group' (the
    dominant producer), battleground -> 'bg', general ->
    'general', say/msay -> 'proximity'. NON-group producers
    that post to the shared party/raid channels (raid boss,
    battleground crowd) MUST pass it explicitly ('raid'/'bg')
    so they are not silenced by GroupChatter.Enable.
    """
    if owner_subsystem is None:
        if channel in ('party', 'raid'):
            # Group is the dominant party/raid producer.
            # Non-group party/raid producers (raid boss, BG)
            # override this explicitly.
            owner_subsystem = 'group'
        elif channel == 'battleground':
            owner_subsystem = 'bg'
        elif channel == 'general':
            owner_subsystem = 'general'
        elif channel in ('say', 'msay'):
            owner_subsystem = 'proximity'
        elif channel == 'yell':
            # Zone-intrusion / world yells (gated by
            # ZoneIntrusion.Enable, not GroupChatter).
            owner_subsystem = 'zone'
        else:
            # Unknown channel: never auto-classify as group,
            # so an untagged new channel is not silenced by
            # GroupChatter.Enable.
            owner_subsystem = 'other'

    final_delay = delay_seconds
    deliver_epoch = None
    if reserved_slot is not None:
        final_delay = reserved_slot.delay
        deliver_epoch = reserved_slot.epoch
    elif (
        config is not None
        and channel == 'party'
        and group_id
        # A held row has no time yet: it is released behind the
        # line it answers, and the gate sees it when delivered.
        and not held
    ):
        final_delay = reserve_party_slot(
            db,
            config,
            group_id,
            delay_seconds,
            delivery_policy,
            delivery_reason,
        )

    # cleanup_message() inlines the LLM's action field as a
    # leading *asterisk* prefix. Pull it back out here so C++
    # delivery can send it as a /e text emote ahead of the
    # spoken line. Doing it at the single insert chokepoint
    # covers every producer without touching each call site.
    message, action = split_action_prefix(message)
    had_text = bool(message)
    message = strip_emojis(message)
    action = strip_emojis(action) or None
    if had_text and not message:
        logger.info(
            "skipping emoji-only message from %s (%s)", bot_name, channel,
        )
        return

    cursor = db.cursor()
    cursor.execute("""
        INSERT INTO llm_chatter_messages
        (event_id, queue_id, sequence, bot_guid,
         bot_name, message, emote, action, npc_spawn_id,
         player_guid, channel, owner_subsystem,
         delivered, deliver_at,
         group_id, delivery_policy, delivery_reason,
         addressee_player_guid, addressee_bot_guid,
         addressee_npc_spawn_id)
        VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 0,
            CASE WHEN %s THEN NULL
                 WHEN %s IS NOT NULL THEN FROM_UNIXTIME(%s)
                 ELSE DATE_ADD(NOW(), INTERVAL %s SECOND) END,
            %s, %s, %s, %s, %s, %s
        )
    """, (
        event_id, queue_id, sequence,
        bot_guid, bot_name, message,
        validate_emote(emote), action, npc_spawn_id,
        player_guid, channel, owner_subsystem,
        1 if held else 0, deliver_epoch, deliver_epoch,
        int(final_delay),
        group_id, delivery_policy, delivery_reason,
        addressee_player_guid, addressee_bot_guid,
        addressee_npc_spawn_id,
    ))
    db.commit()
    return getattr(cursor, 'lastrowid', None)


def query_item_details(
    db, entry: int,
) -> Optional[dict]:
    """Query acore_world.item_template for an item's
    stats. Returns dict or None.
    """
    try:
        cursor = db.cursor(dictionary=True)
        cursor.execute("""
            SELECT entry, name, Quality,
                   class AS item_class,
                   subclass AS item_subclass,
                   ItemLevel, RequiredLevel,
                   AllowableClass,
                   stat_type1, stat_value1,
                   stat_type2, stat_value2,
                   dmg_min1, dmg_max1,
                   armor, block
            FROM acore_world.item_template
            WHERE entry = %s
        """, (entry,))
        return cursor.fetchone()
    except Exception:
        return None


def query_quest_turnin_npc(
    config, quest_id: int
) -> Optional[str]:
    """Look up the NPC name that a quest is turned
    in to via creature_questender + creature_template.
    Returns NPC name string or None.
    """
    try:
        db = get_db_connection(
            config, 'acore_world'
        )
        cursor = db.cursor(dictionary=True)
        cursor.execute("""
            SELECT ct.name
            FROM creature_questender cqe
            JOIN creature_template ct
                ON cqe.id = ct.entry
            WHERE cqe.quest = %s
            LIMIT 1
        """, (quest_id,))
        row = cursor.fetchone()
        return row['name'] if row else None
    except Exception:
        return None
    finally:
        try:
            db.close()
        except Exception:
            pass


def get_recent_bg_messages(
    db, match_token: str, group_id: int,
    limit: int = 20,
    minutes: int = 20,
) -> list:
    """Recent lines actually spoken to this BG match and group.

    Scoped by the event envelope's match token and group, so concurrent
    matches, the other team, other groups and earlier matches never fill
    the window. Rows finalized with a drop_reason were never spoken.
    Returns message strings, newest first.
    """
    if not match_token or not group_id:
        return []
    try:
        cursor = db.cursor(dictionary=True)
        cursor.execute("""
            SELECT m.message
            FROM llm_chatter_messages m
            JOIN llm_chatter_events e
                ON m.event_id = e.id
            WHERE m.delivered = 1
              AND m.drop_reason IS NULL
              AND m.channel IN ('party', 'battleground')
              AND m.delivered_at > DATE_SUB(
                  NOW(), INTERVAL %s MINUTE
              )
              AND JSON_UNQUOTE(JSON_EXTRACT(
                  e.extra_data, '$.bg_match_token')) = %s
              AND JSON_EXTRACT(e.extra_data, '$.group_id') = %s
            ORDER BY m.delivered_at DESC
            LIMIT %s
        """, (minutes, match_token, group_id, limit))
        rows = cursor.fetchall()
        return [r['message'] for r in rows if r.get('message')]
    except Exception:
        return []


def get_recent_zone_messages(
    db, zone_id: int,
    limit: int = 15,
    minutes: int = 30,
    faction: str = '',
) -> list:
    """Fetch recent delivered messages for a zone.

    Returns list of message strings (newest first).
    Zone-scoped via JOIN on queue_id or event_id
    (llm_chatter_messages has no zone_id column).
    """
    if not zone_id:
        return []
    try:
        race_ids = {
            'Alliance': ALLIANCE_RACE_IDS,
            'Horde': HORDE_RACE_IDS,
        }.get(faction)
        faction_filter = (
            'AND c.race IN ('
            + ', '.join(str(i) for i in race_ids) + ')'
            if race_ids else ''
        )
        # Faction-scoped anti-repetition context fails closed when
        # the speaking character can no longer be identified.
        character_join = (
            'JOIN characters c ON c.guid = m.bot_guid'
            if faction_filter else ''
        )
        cursor = db.cursor(dictionary=True)
        cursor.execute(f"""
            SELECT m.message
            FROM llm_chatter_messages m
            LEFT JOIN llm_chatter_queue q
                ON m.queue_id = q.id
            LEFT JOIN llm_chatter_events e
                ON m.event_id = e.id
            {character_join}
            WHERE m.delivered = 1
              AND m.channel IN (
                  'general', 'say', 'party',
                  'battleground', 'raid'
              )
              AND m.delivered_at > DATE_SUB(
                  NOW(), INTERVAL %s MINUTE
              )
              AND (q.zone_id = %s
                   OR e.zone_id = %s)
              {faction_filter}
            ORDER BY m.delivered_at DESC
            LIMIT %s
        """, (minutes, zone_id, zone_id, limit))
        rows = cursor.fetchall()
        return [r['message'] for r in rows if r.get(
            'message'
        )]
    except Exception:
        return []


def get_recent_bot_messages(
    db, bot_guid: int,
    limit: int = 10,
    minutes: int = 60
) -> list:
    """Fetch recent messages from a specific bot.

    Returns list of message strings (newest first).
    Covers all channels (party, general, say).
    """
    if not bot_guid:
        return []
    try:
        cursor = db.cursor(dictionary=True)
        cursor.execute("""
            SELECT message FROM llm_chatter_messages
            WHERE delivered = 1
              AND bot_guid = %s
              AND delivered_at > DATE_SUB(
                  NOW(), INTERVAL %s MINUTE
              )
            ORDER BY delivered_at DESC
            LIMIT %s
        """, (bot_guid, minutes, limit))
        rows = cursor.fetchall()
        return [r['message'] for r in rows if r.get(
            'message'
        )]
    except Exception:
        return []


def get_real_player_guid_for_group(db, group_id):
    """Find the real player's guid for a group.

    Looks up group_member rows, excluding members
    already registered as bots in llm_group_bot_traits.
    The RNDBOT account prefix is only a fallback
    guard; same-account alt bots do not use it.

    Returns int guid or 0.
    """
    if db is None:
        return 0
    try:
        cursor = db.cursor(dictionary=True)
        cursor.execute(
            "SELECT gm.memberGuid"
            " FROM group_member gm"
            " JOIN `groups` g"
            "   ON g.guid = gm.guid"
            " JOIN characters c"
            "   ON gm.memberGuid = c.guid"
            " JOIN acore_auth.account a"
            "   ON c.account = a.id"
            " LEFT JOIN llm_group_bot_traits t"
            "   ON t.group_id = gm.guid"
            "  AND t.bot_guid = gm.memberGuid"
            " WHERE gm.guid = %s"
            "   AND a.username"
            "       NOT LIKE 'RNDBOT%%'"
            "   AND t.bot_guid IS NULL"
            " ORDER BY"
            "   (gm.memberGuid = g.leaderGuid) DESC"
            " LIMIT 1",
            (group_id,),
        )
        row = cursor.fetchone()
        if row:
            return int(row['memberGuid'])
    except Exception:
        logger.error(
            "get_real_player_guid_for_group "
            "failed for group %s",
            group_id, exc_info=True,
        )
    return 0


def get_group_location(db, group_id):
    """Get the group's current zone, area, and map
    from llm_group_bot_traits.

    C++ OnPlayerUpdateZone keeps these columns
    updated in real-time for all bots in the group.
    This is the single source of truth for location.

    Returns (zone_id, area_id, map_id) or (0, 0, 0).
    """
    try:
        cursor = db.cursor(dictionary=True)
        cursor.execute(
            "SELECT zone, area, map"
            " FROM llm_group_bot_traits"
            " WHERE group_id = %s"
            " LIMIT 1",
            (group_id,),
        )
        row = cursor.fetchone()
        if row:
            return (
                int(row.get('zone', 0) or 0),
                int(row.get('area', 0) or 0),
                int(row.get('map', 0) or 0),
            )
    except Exception:
        pass
    return (0, 0, 0)


def get_character_info_by_name(
    db, char_name: str
) -> Optional[dict]:
    """Look up character guid and class by name.

    Returns {'guid': int, 'class': int} or None.
    Cached with 10-minute TTL, 500-entry max.
    """
    cached = _cache_get(_char_info_cache, char_name, 600)
    if cached is not None:
        return cached

    try:
        cursor = db.cursor(dictionary=True)
        cursor.execute(
            "SELECT guid, class FROM characters "
            "WHERE name = %s",
            (char_name,),
        )
        row = cursor.fetchone()
        if not row:
            return None
        result = {
            'guid': int(row['guid']),
            'class': int(row['class']),
        }
        _cache_put(
            _char_info_cache, char_name, result, 500
        )
        return result
    except Exception:
        return None


def is_player_online(
    db, player_name: str
) -> bool:
    """Check if a player is currently online.

    Queries characters.online column.
    Returns True if online=1, False if 0 or not found.
    Cached with 30-second TTL, 200-entry max.
    """
    if not player_name:
        return False

    cached = _cache_get(
        _online_cache, player_name, 30
    )
    if cached is not None:
        return cached

    try:
        cursor = db.cursor(dictionary=True)
        cursor.execute(
            "SELECT online FROM characters "
            "WHERE name = %s LIMIT 1",
            (player_name,),
        )
        row = cursor.fetchone()
        if not row:
            _cache_put(
                _online_cache, player_name,
                False, 200
            )
            return False
        result = int(row['online']) == 1
        _cache_put(
            _online_cache, player_name,
            result, 200
        )
        return result
    except Exception:
        return True  # assume online on error


def get_character_location(db, char_name: str) -> tuple:
    """(zone, map) of a character, or (0, 0).

    Not cached: the worldserver writes a real player's zone and map
    to characters as soon as they change zone, and callers compare
    them with where the bots are right now.
    """
    if not char_name:
        return (0, 0)
    try:
        cursor = db.cursor(dictionary=True)
        cursor.execute(
            "SELECT zone, map FROM characters "
            "WHERE name = %s LIMIT 1",
            (char_name,),
        )
        row = cursor.fetchone()
        if row:
            return (
                int(row.get('zone') or 0),
                int(row.get('map') or 0),
            )
    except Exception:
        pass
    return (0, 0)


def get_character_talents(
    db, char_guid: int
) -> dict:
    """Get learned talents for a character's active spec.

    Returns {'talents': [...], 'tree_totals': {...}}
    or empty dict on error/no data.
    Cached with 5-minute TTL, 500-entry max.
    """
    empty = {'talents': [], 'tree_totals': {}}

    # Query active spec first for cache key
    try:
        cursor = db.cursor(dictionary=True)
        cursor.execute(
            "SELECT activeTalentGroup "
            "FROM characters WHERE guid = %s",
            (char_guid,),
        )
        spec_row = cursor.fetchone()
        if not spec_row:
            return empty
        active_spec = int(
            spec_row['activeTalentGroup']
        )
    except Exception:
        return empty

    cache_key = (char_guid, active_spec)
    cached = _cache_get(
        _talent_cache, cache_key, 60
    )
    if cached is not None:
        return cached

    # acore_world.talent_dbc is empty by design (the core loads
    # Talent.dbc from the client data), so talent spells are mapped
    # through talent_data.json instead of a SQL join.
    try:
        cursor = db.cursor(dictionary=True)
        cursor.execute("""
            SELECT spell
            FROM acore_characters.character_talent
            WHERE guid = %s
              AND (specMask & (1 << %s)) <> 0
        """, (char_guid, active_spec))

        learned: Dict[int, dict] = {}
        for row in cursor.fetchall():
            info = TALENT_SPELLS.get(int(row['spell'] or 0))
            if not info:
                continue
            known = learned.get(info['talent_id'])
            if not known or info['rank'] > known['rank']:
                learned[info['talent_id']] = info
        if not learned:
            _cache_put(
                _talent_cache, cache_key, empty, 500
            )
            return empty

        def _order(info):
            tab = TALENT_TABS.get(info['tab_id']) or {}
            return (tab.get('order', 99), info['tier'],
                    info['column'])

        talents = []
        tree_totals: Dict[str, int] = {}
        for info in sorted(learned.values(), key=_order):
            tree = (TALENT_TABS.get(info['tab_id']) or {}).get(
                'name') or 'Unknown'
            pts = info['rank']
            talents.append({
                'tree_name': tree,
                'talent_name': info['name'] or 'Unknown',
                'points': pts,
            })
            tree_totals[tree] = (
                tree_totals.get(tree, 0) + pts
            )

        result = {
            'talents': talents,
            'tree_totals': tree_totals,
        }
        _cache_put(
            _talent_cache, cache_key, result, 500
        )
        return result

    except Exception:
        return empty


# Equipment slots holding what a character fights with.
_MAIN_HAND_SLOT = 15
_OFF_HAND_SLOT = 16
_RANGED_SLOT = 17

# The off hand and ranged slots also accept armor-class
# items: shields, held items, and the class relics.
_ARMOR_ITEM_KINDS = {
    0: "held item",
    6: "shield",
    7: "libram",
    8: "idol",
    9: "totem",
    10: "sigil",
}

_ITEM_CLASS_WEAPON = 2
_ITEM_CLASS_ARMOR = 4


def _describe_item_kind(item_class: int, subclass: int):
    """Return a readable weapon/off-hand type, or None."""
    if item_class == _ITEM_CLASS_WEAPON:
        name = WEAPON_SUBCLASS_NAMES.get(subclass)
        return name.lower() if name else None
    if item_class == _ITEM_CLASS_ARMOR:
        return _ARMOR_ITEM_KINDS.get(subclass)
    return None


def get_character_weapons(db, char_guid: int) -> List[dict]:
    """Return what a character is currently wielding.

    Each entry has 'name', 'kind' (readable type such as
    "two-handed sword" or "shield") and 'slot'. Ordered
    main hand, off hand, ranged.
    """
    cached = _cache_get(_weapon_cache, char_guid, 300)
    if cached is not None:
        return cached

    try:
        cursor = db.cursor(dictionary=True)
        cursor.execute("""
            SELECT ci.slot,
                   it.name AS item_name,
                   it.class AS item_class,
                   it.subclass AS item_subclass
            FROM acore_characters.character_inventory ci
            JOIN acore_characters.item_instance ii
                ON ii.guid = ci.item
            JOIN acore_world.item_template it
                ON it.entry = ii.itemEntry
            WHERE ci.guid = %s
              AND ci.bag = 0
              AND ci.slot IN (%s, %s, %s)
            ORDER BY ci.slot
        """, (
            char_guid,
            _MAIN_HAND_SLOT,
            _OFF_HAND_SLOT,
            _RANGED_SLOT,
        ))
        rows = cursor.fetchall()
        cursor.close()
    except Exception:
        return []

    weapons = []
    for row in rows:
        name = (row.get('item_name') or '').strip()
        if not name:
            continue
        kind = _describe_item_kind(
            int(row.get('item_class') or 0),
            int(row.get('item_subclass') or 0),
        )
        if not kind:
            continue
        weapons.append({
            'name': name,
            'kind': kind,
            'slot': int(row.get('slot') or 0),
        })

    _cache_put(_weapon_cache, char_guid, weapons, 500)
    return weapons


def get_character_pet(db, char_guid: int) -> Optional[dict]:
    """Return the pet at a character's side as
    {'name', 'species'}, or None when none is out.

    Only slot 0 counts. AzerothCore stores that as
    PET_SAVE_AS_CURRENT, the pet actually summoned; slots 1-4
    are the stable and slot 100 is owned but dismissed. Those
    are pets the character has, not pets standing next to
    them, and a bot told about one would talk to a companion
    that is not there.
    """
    cached = _cache_get(_pet_cache, char_guid, _PET_CACHE_TTL)
    if cached is not None:
        # Absence is cached as an empty dict so that
        # petless characters skip the query too.
        return cached or None

    try:
        cursor = db.cursor(dictionary=True)
        cursor.execute("""
            SELECT cp.name AS pet_name,
                   ct.name AS species
            FROM acore_characters.character_pet cp
            JOIN acore_world.creature_template ct
                ON ct.entry = cp.entry
            WHERE cp.owner = %s
              AND cp.slot = 0
            LIMIT 1
        """, (char_guid,))
        row = cursor.fetchone()
        cursor.close()
    except Exception:
        return None

    pet = {}
    if row:
        name = (row.get('pet_name') or '').strip()
        species = (row.get('species') or '').strip()
        if name or species:
            pet = {
                'name': name or species,
                'species': species,
            }

    _cache_put(_pet_cache, char_guid, pet, 500)
    return pet or None


def any_real_players_online(db) -> bool:
    """Check if any non-bot player is online.

    Single cheap query — use as a global gate to
    skip all background work when nobody is playing.
    Excludes random bot accounts and session bots
    registered in llm_group_bot_traits. Same-account
    alt bots do not use RNDBOT account names.
    """
    try:
        cursor = db.cursor()
        cursor.execute(
            "SELECT 1 FROM characters c "
            "JOIN acore_auth.account a "
            "  ON c.account = a.id "
            "WHERE c.online = 1 "
            "  AND a.username NOT LIKE 'RNDBOT%%' "
            "  AND NOT EXISTS ("
            "      SELECT 1"
            "      FROM llm_group_bot_traits t"
            "      WHERE t.bot_guid = c.guid"
            "  ) "
            "LIMIT 1"
        )
        row = cursor.fetchone()
        return row is not None
    except Exception:
        # On error, assume online to avoid
        # accidentally suppressing work
        return True


def cleanup_stale_groups(db) -> int:
    """Remove llm_group_bot_traits rows for groups
    whose real player is no longer online.

    Handles clean logout, crash, and alt-F4 — the
    server always sets characters.online=0 when the
    TCP connection drops.

    Also cancels pending events and queue entries
    for the stale group, and purges cached responses.

    Returns number of groups cleaned up.
    """
    try:
        cursor = db.cursor(dictionary=True)
        # Find groups where no non-bot member is
        # online. Bot GUIDs are in the traits table;
        # real player GUIDs are in group_member but
        # NOT in traits.
        cursor.execute("""
            SELECT DISTINCT t.group_id
            FROM llm_group_bot_traits t
            WHERE NOT EXISTS (
                SELECT 1
                FROM group_member gm
                JOIN characters c
                  ON c.guid = gm.memberGuid
                WHERE gm.guid = t.group_id
                  AND c.online = 1
                  AND gm.memberGuid NOT IN (
                      SELECT bot_guid
                      FROM llm_group_bot_traits
                      WHERE group_id = t.group_id
                  )
            )
            AND NOT EXISTS (
                SELECT 1
                FROM llm_group_bot_traits t2
                WHERE t2.group_id = t.group_id
                  AND t2.map IN (30, 489, 529, 566)
            )
        """)
        stale = cursor.fetchall()
        if not stale:
            return 0

        cleaned = 0
        for row in stale:
            gid = row['group_id']
            # Cancel pending events
            cursor.execute(
                "UPDATE llm_chatter_events "
                "SET status = 'cancelled' "
                "WHERE status = 'pending' "
                "  AND JSON_EXTRACT("
                "    extra_data, '$.group_id'"
                "  ) = %s",
                (gid,),
            )
            # Cancel pending queue entries
            # (mirrors C++ CleanupGroupSession)
            cursor.execute(
                "UPDATE llm_chatter_queue "
                "SET status = 'cancelled' "
                "WHERE status = 'pending' "
                "AND ("
                "  bot1_guid IN ("
                "    SELECT bot_guid FROM"
                "    llm_group_bot_traits"
                "    WHERE group_id = %s) "
                "  OR bot2_guid IN ("
                "    SELECT bot_guid FROM"
                "    llm_group_bot_traits"
                "    WHERE group_id = %s) "
                "  OR bot3_guid IN ("
                "    SELECT bot_guid FROM"
                "    llm_group_bot_traits"
                "    WHERE group_id = %s) "
                "  OR bot4_guid IN ("
                "    SELECT bot_guid FROM"
                "    llm_group_bot_traits"
                "    WHERE group_id = %s)"
                ")",
                (gid, gid, gid, gid),
            )
            # Mark undelivered messages as delivered
            # (by bot_guid — no group_id column on
            # llm_chatter_messages)
            cursor.execute(
                "UPDATE llm_chatter_messages "
                "SET delivered = 1 "
                "WHERE delivered = 0 "
                "  AND bot_guid IN ("
                "    SELECT bot_guid FROM"
                "    llm_group_bot_traits"
                "    WHERE group_id = %s"
                "  )",
                (gid,),
            )
            # Purge cached responses
            cursor.execute(
                "DELETE FROM "
                "llm_group_cached_responses "
                "WHERE group_id = %s",
                (gid,),
            )
            # Purge group chat history
            cursor.execute(
                "DELETE FROM "
                "llm_group_chat_history "
                "WHERE group_id = %s",
                (gid,),
            )
            # Remove traits (stops all background
            # workers for this group)
            cursor.execute(
                "DELETE FROM llm_group_bot_traits "
                "WHERE group_id = %s",
                (gid,),
            )
            # Clear in-memory session state
            try:
                from chatter_memory import (
                    teardown_group_session,
                )
                teardown_group_session(gid)
            except Exception:
                pass
            try:
                from chatter_threads import clear_group
                clear_group(gid)
            except Exception:
                pass
            try:
                from chatter_party_presence import (
                    clear_group as clear_presence,
                )
                clear_presence(gid)
            except Exception:
                pass
            cleaned += 1

        db.commit()
        if cleaned:
            logger.info(
                "[CLEANUP] Purged %d stale group(s)"
                " — player offline", cleaned
            )
        return cleaned

    except Exception:
        logger.error(
            "[CLEANUP] stale group cleanup failed",
            exc_info=True,
        )
        return 0


def get_zone_bot_candidates(
    cursor, zone_id=None, limit=10
):
    """Return up to `limit` random eligible General-
    channel bots. If zone_id is given, restricts to
    bots in that zone; otherwise queries globally
    (limit 20).

    Returns list of dicts with bot1_guid, bot1_name,
    bot1_class, bot1_race, bot1_level, zone_id keys.
    """
    effective_limit = limit if zone_id else 20
    if zone_id:
        cursor.execute("""
            SELECT DISTINCT
                c.guid as bot1_guid,
                c.name as bot1_name,
                c.class as bot1_class,
                c.race as bot1_race,
                c.level as bot1_level,
                c.gender as bot1_gender,
                c.zone as zone_id
            FROM characters c
            JOIN acore_auth.account a
                ON c.account = a.id
            WHERE c.online = 1
              AND c.zone = %s
              AND a.username LIKE 'RNDBOT%%%%'
              AND NOT EXISTS (
                  SELECT 1
                  FROM group_member gm1
                  JOIN group_member gm2
                      ON gm1.guid = gm2.guid
                  JOIN characters c2
                      ON gm2.memberGuid = c2.guid
                  JOIN acore_auth.account a2
                      ON c2.account = a2.id
                  WHERE gm1.memberGuid = c.guid
                    AND gm2.memberGuid != c.guid
                    AND a2.username
                        NOT LIKE 'RNDBOT%%%%'
              )
            ORDER BY RAND()
            LIMIT %s
        """, (zone_id, effective_limit))
    else:
        cursor.execute("""
            SELECT DISTINCT
                c.guid as bot1_guid,
                c.name as bot1_name,
                c.class as bot1_class,
                c.race as bot1_race,
                c.level as bot1_level,
                c.gender as bot1_gender,
                c.zone as zone_id
            FROM characters c
            JOIN acore_auth.account a
                ON c.account = a.id
            WHERE c.online = 1
              AND a.username LIKE 'RNDBOT%%%%'
              AND NOT EXISTS (
                  SELECT 1
                  FROM group_member gm1
                  JOIN group_member gm2
                      ON gm1.guid = gm2.guid
                  JOIN characters c2
                      ON gm2.memberGuid = c2.guid
                  JOIN acore_auth.account a2
                      ON c2.account = a2.id
                  WHERE gm1.memberGuid = c.guid
                    AND gm2.memberGuid != c.guid
                    AND a2.username
                        NOT LIKE 'RNDBOT%%%%'
              )
            ORDER BY RAND()
            LIMIT %s
        """, (effective_limit,))
    return cursor.fetchall()


def get_bots_by_guid(cursor, guid_list):
    """Return bot rows for a list of GUIDs, preserving
    caller order. Used for bots C++ already verified
    (transport_arrives, loot, world events).

    No RNDBOT account filter: C++ selection includes
    alt bots (issue #98), whose accounts are ordinary
    player accounts, and delivery re-checks that the
    speaker is still a bot.

    Returns list of dicts with bot1_guid, bot1_name,
    bot1_class, bot1_race, bot1_level, zone_id keys.
    """
    if not guid_list:
        return []
    placeholders = ', '.join(
        ['%s'] * len(guid_list)
    )
    cursor.execute(f"""
        SELECT
            c.guid as bot1_guid,
            c.name as bot1_name,
            c.class as bot1_class,
            c.race as bot1_race,
            c.level as bot1_level,
            c.gender as bot1_gender,
            c.zone as zone_id
        FROM characters c
        WHERE c.online = 1
          AND c.guid IN ({placeholders})
    """, tuple(guid_list))
    rows = cursor.fetchall()
    if not rows:
        return rows

    # Keep the C++ verified GUID order stable
    # for deterministic downstream selection.
    rows_by_guid = {
        int(row['bot1_guid']): row
        for row in rows
    }
    return [
        rows_by_guid[guid]
        for guid in guid_list
        if guid in rows_by_guid
    ]


def get_zone_event_count(
    cursor, zone_id, event_types, seconds
):
    """Count completed events in zone_id of the given
    event_types within the last `seconds` seconds.
    Used for zone fatigue checks.
    """
    if not event_types:
        return 0
    placeholders = ', '.join(
        ['%s'] * len(event_types)
    )
    cursor.execute(f"""
        SELECT COUNT(*) as cnt
        FROM llm_chatter_events
        WHERE zone_id = %s
          AND status = 'completed'
          AND event_type IN ({placeholders})
          AND processed_at > DATE_SUB(
              NOW(), INTERVAL %s SECOND
          )
    """, (zone_id, *event_types, seconds))
    row = cursor.fetchone()
    return int(row['cnt']) if row else 0


def get_recent_speaker_guids(
    cursor, bot_guids, cooldown_seconds
):
    """Return the subset of bot_guids that have
    delivered a message within the last
    cooldown_seconds. Used to pre-filter conversation
    participants.
    """
    if not bot_guids:
        return set()
    placeholders = ', '.join(
        ['%s'] * len(bot_guids)
    )
    cursor.execute(f"""
        SELECT DISTINCT bot_guid
        FROM llm_chatter_messages
        WHERE bot_guid IN ({placeholders})
          AND delivered = 1
          AND delivered_at > DATE_SUB(
              NOW(), INTERVAL %s SECOND
          )
    """, (*bot_guids, cooldown_seconds))
    return {
        int(row['bot_guid'])
        for row in cursor.fetchall()
    }


def cleanup_all_session_data(db):
    """Wipe all ephemeral session tables.

    Called once when the last real player goes
    offline. Clears everything except persistent
    data (llm_bot_identities, llm_bot_memories).

    Tables cleared:
    - llm_group_bot_traits
    - llm_group_chat_history
    - llm_group_cached_responses
    - llm_general_chat_history
    - llm_guild_session_history
    - llm_guild_chat_sessions
    - llm_chatter_queue (pending/processing)
    - llm_chatter_messages (undelivered)
    - llm_chatter_events (pending/processing)
    """
    try:
        cursor = db.cursor()
        try:
            from chatter_party_presence import (
                end_all_sessions as end_presence_sessions,
            )
            end_presence_sessions()
        except Exception:
            pass
        cursor.execute(
            "DELETE FROM llm_group_bot_traits"
        )
        cursor.execute(
            "DELETE FROM llm_group_chat_history"
        )
        cursor.execute(
            "DELETE FROM llm_group_cached_responses"
        )
        cursor.execute(
            "DELETE FROM llm_general_chat_history"
        )
        cursor.execute(
            "DELETE FROM llm_guild_session_history"
        )
        cursor.execute(
            "DELETE FROM llm_guild_chat_sessions"
        )
        cursor.execute(
            "DELETE FROM llm_chatter_queue"
        )
        cursor.execute(
            "DELETE FROM llm_chatter_messages"
        )
        # Finished meet greetings are the persisted cooldown for
        # guild_meet_greeting (IsPersistedEventOnCooldown).
        cursor.execute(
            "DELETE FROM llm_chatter_events "
            "WHERE event_type <> 'guild_meet_greeting' "
            "OR status IN ('pending', 'processing')"
        )
        db.commit()
        try:
            from chatter_threads import clear_all
            clear_all()
        except Exception:
            pass
        logger.info(
            "[CLEANUP] All session data cleared"
            " — no players online"
        )
    except Exception:
        logger.error(
            "[CLEANUP] session data wipe failed",
            exc_info=True,
        )


def mark_event(db, event_id, status):
    """Set event status (and processed_at if completed).

    Shared utility -- replaces per-module _mark_event
    copies.
    """
    cursor = db.cursor()
    if status == 'completed':
        cursor.execute(
            "UPDATE llm_chatter_events "
            "SET status = 'completed', "
            "processed_at = NOW() "
            "WHERE id = %s",
            (event_id,)
        )
    else:
        cursor.execute(
            "UPDATE llm_chatter_events "
            "SET status = %s WHERE id = %s",
            (status, event_id)
        )
    db.commit()
    cursor.close()


def fail_event(db, event_id, event_type, reason,
               exc_info=True):
    """Log and mark an event as skipped with reason.

    Replaces bare except blocks that silently swallow
    errors. Always logs the failure so debugging does
    not require adding temporary prints.
    """
    logger.error(
        "Event %d (%s) failed: %s",
        event_id, event_type, reason,
        exc_info=exc_info,
    )
    mark_event(db, event_id, 'skipped')

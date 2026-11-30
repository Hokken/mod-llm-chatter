"""Group reaction handlers extracted from chatter_group (N6 batch 1)."""

import logging
import random
import re
import threading
import time
from chatter_shared import (
    parse_extra_data,
    get_class_name,
    get_race_name,
    get_gender_label,
    get_chatter_mode,
    get_zone_name,
    get_zone_flavor,
    get_subzone_lore,
    get_subzone_name,
    query_quest_turnin_npc,
    get_dungeon_flavor,
    get_dungeon_bosses,
    format_item_link,
    format_item_context,
    format_name_list,
    run_single_reaction,
    parse_conversation_response,
    calculate_dynamic_delay,
    build_talent_context,
    build_gear_context,
    attach_speaker_gear,
    build_zone_metadata,
    build_group_travel_metadata,
    build_travel_state_from_row,
    format_travel_context,
    strip_conversation_actions,
    localize_creature_name,
    localize_item_name,
    describe_item_type,
    loot_roll_states_use,
    loot_roll_use_ideas,
    localize_quest_name,
    shorten_chat_message,
    brief_casual_response_fits,
    bound_brief_casual_response,
    build_brief_casual_repair_prompt,
    is_pvp_enemy,
    is_pvp_identity_known,
    format_location_label,
    instance_has_sky,
    get_quest_memory_texts,
    clean_quest_text,
    quest_memory_background,
)
from chatter_guild_profile import (
    get_character_guild_name,
    indefinite_article,
    same_guild_note,
)
from chatter_player_context import player_context_text
from chatter_db import (
    fail_event,
    get_group_location,
    insert_chat_message,
    get_character_info_by_name,
)
from chatter_party_gate import (
    defer_event_for_party_gate,
    reserve_party_sequence,
    should_defer_party_generation,
)
from chatter_constants import (
    BG_MAP_NAMES, CAPITAL_CITY_ZONES, RAID_MAP_IDS,
)
from chatter_text import (
    strip_speaker_prefix,
    cleanup_message,
    split_action_prefix,
)
from chatter_llm import call_llm
from chatter_group_state import (
    _has_recent_event,
    _mark_event,
    _get_recent_chat,
    format_chat_history,
    get_group_members,
    get_group_player_name,
    get_bot_traits,
    get_other_group_bot,
    get_bot_mood_label,
    update_bot_mood,
)
from chatter_member_gender import (
    gender_from_id,
    genders_by_named_guid,
    with_party_genders,
)
from chatter_threads import render_for_player_reply
from chatter_persona import (
    format_backstory_block,
    party_reaction_backstory,
)
from chatter_group_prompts import (
    build_kill_reaction_prompt,
    build_loot_reaction_prompt,
    build_loot_roll_prompt,
    build_combat_reaction_prompt,
    build_death_reaction_prompt,
    build_levelup_reaction_prompt,
    levelup_growth,
    build_quest_complete_reaction_prompt,
    build_quest_objectives_reaction_prompt,
    build_achievement_reaction_prompt,
    build_group_achievement_reaction_prompt,
    build_spell_cast_reaction_prompt,
    build_resurrect_reaction_prompt,
    build_zone_transition_prompt,
    build_quest_accept_reaction_prompt,
    build_quest_accept_batch_prompt,
    build_dungeon_entry_prompt,
    build_wipe_reaction_prompt,
    build_corpse_run_reaction_prompt,
    build_low_health_callout_prompt,
    build_oom_callout_prompt,
    build_aggro_loss_callout_prompt,
    build_nearby_object_reaction_prompt,
    build_nearby_object_conversation_prompt,
    build_player_msg_conversation_prompt,
    build_quest_complete_conversation_prompt,
    build_quest_objectives_conversation_prompt,
    build_quest_accept_conversation_prompt,
)
from chatter_raid_base import (
    fire_subgroup_worker,
)
from chatter_raid_prompts import (
    build_raid_battle_cry_prompt,
)
from chatter_handler_pipeline import (
    run_group_handler,
    _build_bot_from_db,
    _maybe_talent_context,
)
from chatter_class_style import class_style
from chatter_memory import (
    claim_discovery,
    claim_dungeon_memory,
    is_milestone_achievement,
    pick_event_bots,
    queue_memory,
)
from chatter_bg_prompts import (
    build_bg_achievement_prompt,
    build_bg_spell_cast_prompt,
    build_bg_low_health_prompt,
    build_bg_oom_prompt,
    build_bg_death_prompt,
    build_bg_combat_prompt,
)

logger = logging.getLogger(__name__)




def _resolve_zone_name(
    db, group_id, extra_data_zone_name
):
    """Resolve the zone name for a group in the configured chatter
    language.

    Localization is driven from the stable zone_id by the bridge, so
    that every name in a prompt comes from one consistent locale.
    LLMChatter.Language is the authoritative setting on both sides:
    the C++ zone_name in extra_data is resolved through the module
    locale too, so the two agree.

    The C++ string is still a useful fallback -- it covers ids the
    bridge has no table entry for -- so it is used whenever the
    bridge lookup comes back empty.

    Returns zone_name string.
    """
    zone_id, _, _ = get_group_location(
        db, group_id
    )
    if zone_id:
        resolved = get_zone_name(zone_id)
        if resolved:
            return resolved
    return extra_data_zone_name or 'somewhere'


def _pvp_kill_memory(db, ctx):
    """Memory: the reacting bot remembers defeating a
    named opposing-faction enemy in the open world.

    Uses the same chance setting as battleground
    PvP kill memories. Anonymous enemies are not
    remembered because nobody saw who they were.
    """
    extra_data = ctx['extra_data']
    if not is_pvp_identity_known(extra_data):
        return
    config = ctx['config']
    mem_chance = int(config.get(
        'LLMChatter.Memory'
        '.PvPKillGenerationChance', 30
    ))
    if random.random() * 100 >= mem_chance:
        return
    enemy_name = extra_data.get('enemy_name') or ''
    if not enemy_name:
        return
    try:
        enemy_desc = ' '.join(p for p in (
            gender_from_id(extra_data.get('enemy_gender')),
            get_race_name(
                int(extra_data.get('enemy_race', 0))),
            get_class_name(
                int(extra_data.get('enemy_class', 0))),
        ) if p)
    except (TypeError, ValueError):
        enemy_desc = ''
    context = f"Defeated {enemy_name}"
    if enemy_desc:
        context += f", a {enemy_desc}"
    faction = extra_data.get('enemy_faction') or ''
    if faction:
        context += f" of the {faction}"
    context += ", in the open world"
    queue_memory(
        config, ctx['group_id'],
        ctx['bot_guid'], 0,
        memory_type='pvp_kill',
        event_context=context,
        bot_name=ctx['bot_name'],
        bot_class=ctx['bot']['class'],
        bot_race=ctx['bot']['race'],
        bot_gender=ctx['bot'].get('gender', ''),
    )


def _kill_post_success(db, ctx, message):
    """Memory: bots remember boss/rare kills and
    named overworld PvP kills."""
    if is_pvp_enemy(ctx['extra_data']):
        _pvp_kill_memory(db, ctx)
        return
    is_boss = ctx['is_boss']
    is_rare = ctx['is_rare']
    if not (is_boss or is_rare):
        return
    mem_type = (
        'boss_kill' if is_boss else 'rare_kill'
    )
    config = ctx['config']
    group_id = ctx['group_id']
    creature_name = ctx['creature_name']
    boss_mem_chance = int(config.get(
        'LLMChatter.Memory'
        '.BossKillGenerationChance', 70
    ))
    mc = db.cursor(dictionary=True)
    mc.execute(
        "SELECT t.bot_guid, t.bot_name,"
        " c.class, c.race, c.gender"
        " FROM llm_group_bot_traits t"
        " JOIN characters c"
        "   ON c.guid = t.bot_guid"
        " WHERE t.group_id = %s",
        (group_id,),
    )
    all_bots = mc.fetchall()
    for ab in pick_event_bots(config, all_bots):
        if (random.random() * 100
                >= boss_mem_chance):
            continue
        try:
            queue_memory(
                config, group_id,
                ab['bot_guid'], 0,
                memory_type=mem_type,
                event_context=(
                    f"Killed {creature_name}"
                ),
                bot_name=ab['bot_name'],
                bot_class=get_class_name(
                    ab['class']
                ),
                bot_race=get_race_name(
                    ab['race']
                ),
                bot_gender=get_gender_label(
                    ab.get('gender', 0)
                ),
            )
        except Exception:
            logger.error(
                "kill memory queue failed",
                exc_info=True,
            )


_burst_lock = threading.Lock()
# (kind, group_id) -> time of the last reaction that was voiced.
_burst_voiced_at = {}
# (kind, group_id) -> tokens of reactions currently being generated.
_burst_inflight = {}


def _burst_reserve(kind, config, extra_data, window_key,
                   default_window, boss_passes):
    """Reserve a slot for a group `kind` reaction, or return None when
    it should stay silent.

    One fight often raises the same event several times at once: a
    boss dies with rare-flagged escorts, or every bot enters combat on
    the same pull. Without a group-level guard each produces its own
    near-identical line and the moment gets buried.

    A reaction is suppressed while another one for the group is being
    generated, or when one was voiced less than the window ago. With
    `boss_passes`, boss events always get a slot. _burst_finish()
    starts the window only for a voiced reaction; a failed one just
    gives its slot back, so it never silences the next.

    Returns None when suppressed, () when no guard applies (no group,
    or window <= 0), else a reservation for commit/release.
    """
    group_id = int(extra_data.get('group_id', 0) or 0)
    try:
        window = int(config.get(window_key, default_window))
    except (TypeError, ValueError):
        window = default_window
    if not group_id or window <= 0:
        return ()
    is_boss = bool(int(extra_data.get('is_boss', 0) or 0))
    key = (kind, group_id)
    token = object()
    now = time.time()
    with _burst_lock:
        if not (boss_passes and is_boss):
            if _burst_inflight.get(key):
                return None
            if now - _burst_voiced_at.get(key, 0) < window:
                return None
        _burst_inflight.setdefault(key, set()).add(token)
        if len(_burst_voiced_at) > 1000:
            cutoff = now - 600
            for k in [k for k, at in _burst_voiced_at.items()
                      if at < cutoff]:
                del _burst_voiced_at[k]
    return (key, token)


def _burst_finish(reservation, voiced):
    """End a reservation; start the group window only if it voiced."""
    if not reservation:
        return
    key, token = reservation
    with _burst_lock:
        tokens = _burst_inflight.get(key)
        if tokens is not None:
            tokens.discard(token)
            if not tokens:
                del _burst_inflight[key]
        if voiced:
            _burst_voiced_at[key] = time.time()


def process_group_kill_event(
    db, client, config, event
):
    """Handle a bot_group_kill event.

    The killing bot reacts to a boss/rare kill
    in party chat.
    """
    extra_data = parse_extra_data(
        event.get('extra_data'), event['id'],
        'bot_group_kill',
    )
    reservation = ()
    if extra_data:
        reservation = _burst_reserve(
            'kill', config, extra_data,
            'LLMChatter.GroupChatter.KillBurstWindow', 30,
            boss_passes=True,
        )
        if reservation is None:
            _mark_event(db, event['id'], 'skipped')
            return False
    ok = False
    try:
        ok = _run_kill_reaction(db, client, config, event, extra_data)
        return ok
    finally:
        _burst_finish(reservation, bool(ok))


def _run_kill_reaction(db, client, config, event, extra_data):
    return run_group_handler(
        db, client, config, event,
        pre_parsed_extra=extra_data,
        event_type_label='bot_group_kill',
        extract_fields=lambda ed: {
            'creature_name': localize_creature_name(
                db, ed.get(
                    'creature_name', 'something'),
                ed.get('creature_entry')),
            'is_boss': bool(int(
                ed.get('is_boss', 0))),
            'is_rare': bool(int(
                ed.get('is_rare', 0))),
        },
        build_prompt=lambda ctx: (
            build_kill_reaction_prompt(
                ctx['bot'], ctx['traits'],
                ctx['creature_name'],
                ctx['is_boss'], ctx['is_rare'],
                ctx['mode'],
                chat_history=ctx['chat_hist'],
                extra_data=ctx['extra_data'],
                allow_action=not ctx[
                    'extra_data'].get(
                    'is_battleground', False),
                speaker_talent_context=(
                    ctx['speaker_talent']),
                stored_tone=ctx['stored_tone'],
                map_id=ctx['map_id'],
                db=ctx['db'],
                zone_id=ctx['zone_id'],
                area_id=ctx['area_id'],
            )
        ),
        needs_map_id=True,
        mood_key=lambda ctx: (
            'boss_kill' if ctx['is_boss']
            else 'kill'
        ),
        label='reaction_kill',
        post_success=_kill_post_success,
    )

def process_group_loot_event(
    db, client, config, event
):
    """Handle a bot_group_loot event.

    The looting bot reacts to picking up an item
    in party chat. Excitement scales with quality.
    """
    return run_group_handler(
        db, client, config, event,
        event_type_label='bot_group_loot',
        extract_fields=lambda ed: {
            'looter_name': ed.get(
                'looter_name',
                ed.get('bot_name', 'Unknown')),
            'item_name': localize_item_name(
                db, ed.get(
                    'item_name', 'something'),
                ed.get('item_entry')),
            'item_quality': int(
                ed.get('item_quality', 2)),
            'item_entry': int(
                ed.get('item_entry', 0)),
        },
        build_prompt=lambda ctx: (
            build_loot_reaction_prompt(
                ctx['bot'], ctx['traits'],
                ctx['item_name'],
                ctx['item_quality'],
                ctx['mode'],
                chat_history=ctx['chat_hist'],
                looter_name=(
                    None
                    if ctx['bot_name']
                        == ctx['looter_name']
                    else ctx['looter_name']
                ),
                extra_data=ctx['extra_data'],
                speaker_talent_context=(
                    ctx['speaker_talent']),
                stored_tone=ctx['stored_tone'],
                map_id=ctx['map_id'],
            )
        ),
        needs_map_id=True,
        mood_key=lambda ctx: (
            'epic_loot'
            if 4 <= ctx['item_quality'] < 200
            else 'loot'
        ),
        message_transform=lambda msg: (
            _loot_msg_xform(db, msg, event)
        ),
        label='reaction_loot',
    )


def _loot_roll_is_equipment(extra_data) -> bool:
    """C++ sends item_is_equipment; older payloads lack it, and any
    item with an equipment slot counts as equipment."""
    flag = extra_data.get('item_is_equipment')
    if flag is not None:
        return bool(int(flag))
    try:
        return int(extra_data.get('item_inventory_type') or 0) != 0
    except (TypeError, ValueError):
        return False


def _loot_roll_use_fields(extra_data) -> dict:
    """Whether the bot can use the item (C++ item_use), stated only
    for kinds where it means something, and the idea list built
    from it. Older payloads without item_use state nothing."""
    item_class = extra_data.get('item_class', -1)
    item_subclass = extra_data.get('item_subclass', 0)
    is_equipment = _loot_roll_is_equipment(extra_data)
    item_use = extra_data.get('item_use') or None
    try:
        required_level = int(
            extra_data.get('item_required_level') or 0)
    except (TypeError, ValueError):
        required_level = 0
    return {
        'item_use': (
            item_use
            if loot_roll_states_use(
                item_class, item_subclass, is_equipment)
            else None),
        'required_level': required_level,
        'use_ideas': loot_roll_use_ideas(
            item_class, item_subclass, is_equipment,
            item_use, required_level),
    }


def process_group_loot_roll_event(
    db, client, config, event
):
    """Handle a bot_group_loot_roll event.

    A party bot that rolled Need or Greed on an item
    says why in party chat. C++ applies the chance,
    cooldown and per-item cap, and drops the line at
    delivery if the roll has closed by then.
    """
    return run_group_handler(
        db, client, config, event,
        event_type_label='bot_group_loot_roll',
        extract_fields=lambda ed: {
            'item_name': localize_item_name(
                db, ed.get(
                    'item_name', 'something'),
                ed.get('item_entry')),
            'item_quality': int(
                ed.get('item_quality', 2)),
            'item_entry': int(
                ed.get('item_entry', 0)),
            'roll_vote': (
                'need'
                if str(ed.get('roll_vote', '')).lower()
                    == 'need'
                else 'greed'),
            'item_type': describe_item_type(
                ed.get('item_class', -1),
                ed.get('item_subclass', 0),
                ed.get('item_inventory_type', 0)),
            **_loot_roll_use_fields(ed),
        },
        build_prompt=lambda ctx: (
            build_loot_roll_prompt(
                ctx['bot'], ctx['traits'],
                ctx['item_name'],
                ctx['item_quality'],
                ctx['mode'],
                ctx['roll_vote'],
                ctx['item_type'],
                chat_history=ctx['chat_hist'],
                extra_data=ctx['extra_data'],
                speaker_talent_context=(
                    ctx['speaker_talent']),
                stored_tone=ctx['stored_tone'],
                map_id=ctx['map_id'],
                item_use=ctx['item_use'],
                required_level=ctx['required_level'],
                use_ideas=ctx['use_ideas'],
            )
        ),
        needs_map_id=True,
        message_transform=lambda msg: (
            _loot_msg_xform(db, msg, event)
        ),
        label='reaction_loot_roll',
    )


def _loot_msg_xform(db, raw_message, event):
    """Inject a clickable item link into a loot message.

    The prompt asks the model to write the stable {item} token rather
    than the item's name. That token is what we substitute here, which
    keeps the link working in inflected languages: the language rule
    tells the model to decline proper nouns, so the written form of a
    name often will not match the nominative we hold, and an
    exact-name match would silently drop the link.

    Two fallbacks remain for messages that do not carry the token --
    older queued events, or a model that ignored the instruction:
    an exact (case-insensitive) name match, then any [bracketed]
    span, mirroring replace_placeholders()'s own fallback.
    """
    import json
    try:
        ed = json.loads(
            event.get('extra_data', '{}')
        )
    except Exception:
        return raw_message
    item_entry = int(ed.get('item_entry', 0))
    item_name = localize_item_name(
        db, ed.get('item_name', ''), item_entry,
    )
    item_quality = int(ed.get('item_quality', 2))
    if not (item_entry and item_name):
        return raw_message

    link = format_item_link(
        item_entry, item_quality, item_name,
    )

    # Preferred path: the stable token, immune to declension.
    token_pattern = r'\{item(?::[^}]*)?\}'
    if re.search(token_pattern, raw_message):
        return re.sub(
            token_pattern, lambda _m: link,
            raw_message, count=1,
        )

    # Fallback: the model wrote the name verbatim. Absorb the
    # brackets when it already wrote [Name], since the link supplies
    # its own pair and would otherwise render as [[Name]].
    bracketed_name = r'\[\s*' + re.escape(item_name) + r'\s*\]'
    if re.search(bracketed_name, raw_message, flags=re.IGNORECASE):
        return re.sub(
            bracketed_name, lambda _m: link,
            raw_message, count=1,
            flags=re.IGNORECASE,
        )
    if re.search(
        re.escape(item_name), raw_message,
        flags=re.IGNORECASE,
    ):
        return re.sub(
            re.escape(item_name), lambda _m: link,
            raw_message, count=1,
            flags=re.IGNORECASE,
        )

    # Last resort: a bracketed span, as replace_placeholders does.
    bracket_pattern = r'\[[^\]]{2,40}\]'
    if re.search(bracket_pattern, raw_message):
        return re.sub(
            bracket_pattern, lambda _m: link,
            raw_message, count=1,
        )

    return raw_message

def _maybe_raid_battle_cry(
    db, client, config, extra_data,
    party_bot_guid,
):
    """Fire a raid battle cry if in a raid and
    fighting a boss/elite. Picks a DIFFERENT bot
    from the one that spoke in party chat.

    Gated by config chance and per-group cooldown.
    """
    group_id = int(
        extra_data.get('group_id', 0))
    if not group_id:
        return

    # Check if in a raid instance
    _, _, map_id = get_group_location(
        db, group_id)
    if map_id not in RAID_MAP_IDS:
        return

    # Must be boss or elite
    is_boss = bool(int(
        extra_data.get('is_boss', 0)))
    is_elite = bool(int(
        extra_data.get('is_elite', 0)))
    if not (is_boss or is_elite):
        return

    # Config chance gate
    chance = int(config.get(
        'LLMChatter.RaidChatter'
        '.BattleCryChance', 70))
    if chance <= 0:
        return
    if random.randint(1, 100) > chance:
        return

    # Pick a different bot
    cry_bot = get_other_group_bot(
        db, group_id, party_bot_guid)
    if not cry_bot:
        return

    # Build bot_data dict for the prompt
    cry_guid = cry_bot['guid']
    cry_name = cry_bot['name']

    # Skip dead/ghost bots — no battle cry
    # from a corpse
    cursor = db.cursor(dictionary=True)
    cursor.execute(
        "SELECT class, race, health "
        "FROM characters WHERE guid = %s",
        (cry_guid,),
    )
    row = cursor.fetchone()
    cursor.close()
    if not row or int(row.get('health', 0)) == 0:
        return

    bot_data = {
        'bot_name': cry_name,
        'race': '',
        'class': '',
        'traits': cry_bot.get('traits'),
    }
    if row:
        bot_data['race'] = get_race_name(
            row['race'])
        bot_data['class'] = get_class_name(
            row['class'])

    # Inject config and db for prompt builder
    extra_data['_config'] = config
    extra_data['_db'] = db

    prompt = build_raid_battle_cry_prompt(
        extra_data, bot_data,
        is_raid_worker=True,
    )

    result = run_single_reaction(
        db, client, config,
        prompt=prompt,
        speaker_name=cry_name,
        bot_guid=cry_guid,
        channel='raid',
        delay_seconds=2,
        allow_emote_fallback=False,
        max_tokens_override=100,
        context=(
            f"raid-battle-cry:{cry_name}"),
        label='raid_battle_cry',
    )

    return


def process_group_combat_event(
    db, client, config, event
):
    """Handle a bot_group_combat event.

    A bot shouts a short battle cry when engaging
    an elite or boss creature. If in a raid and
    fighting a boss/elite, also fires a raid-wide
    battle cry from a different bot.
    """
    # Pre-pipeline dedup: DB-based recent event check
    event_id = event['id']
    ed = parse_extra_data(
        event.get('extra_data'),
        event_id, 'bot_group_combat',
    )
    if ed:
        bg = int(ed.get('bot_guid', 0))
        if bg and _has_recent_event(
            db, 'bot_group_combat', bg,
            seconds=60, exclude_id=event_id,
        ):
            _mark_event(db, event_id, 'skipped')
            return False
        # Every bot entering combat on one pull raises its own
        # event; only the first speaks for the group.
        reservation = _burst_reserve(
            'pull', config, ed,
            'LLMChatter.GroupChatter.PullBurstWindow', 15,
            boss_passes=False,
        )
        if reservation is None:
            _mark_event(db, event_id, 'skipped')
            return False
    else:
        reservation = ()

    result = False
    try:
        result = run_group_handler(
            db, client, config, event,
            event_type_label='bot_group_combat',
            extract_fields=lambda ed: {
                'creature_name': localize_creature_name(
                    db, ed.get(
                        'creature_name', 'something'),
                    ed.get('creature_entry')),
                'is_boss': bool(int(
                    ed.get('is_boss', 0))),
                'is_elite': bool(int(
                    ed.get('is_elite', 0))),
            },
            build_prompt=lambda ctx: (
                build_combat_reaction_prompt(
                    ctx['bot'], ctx['traits'],
                    ctx['creature_name'],
                    ctx['is_boss'], ctx['mode'],
                    chat_history=ctx['chat_hist'],
                    is_elite=ctx['is_elite'],
                    extra_data=ctx['extra_data'],
                    speaker_talent_context=(
                        ctx['speaker_talent']),
                    stored_tone=ctx['stored_tone'],
                    db=ctx['db'],
                )
            ),
            delay_seconds=1,
            max_tokens_override=60,
            inject_mood=False,
            label='reaction_combat',
            bg_fallback_prompt=build_bg_combat_prompt,
        )
    finally:
        _burst_finish(reservation, bool(result))

    # Attempt raid battle cry regardless of whether
    # the party reaction succeeded — the reactor bot
    # may lack traits but another bot can still shout.
    if ed:
        try:
            _maybe_raid_battle_cry(
                db, client, config, ed,
                int(ed.get('bot_guid', 0)),
            )
        except Exception:
            logger.error(
                "Raid battle cry failed",
                exc_info=True,
            )

    return result

def process_group_death_event(
    db, client, config, event
):
    """Handle a bot_group_death event.

    A DIFFERENT bot from the dead one reacts in
    party chat. If no other bot has traits, skip.
    """
    return run_group_handler(
        db, client, config, event,
        event_type_label='bot_group_death',
        extract_fields=lambda ed: {
            'dead_name': ed.get(
                'dead_name',
                ed.get('bot_name', 'someone')),
            'dead_guid': int(
                ed.get('dead_guid', 0)),
            'killer_name': ed.get(
                'killer_name', ''),
            'is_player_death': ed.get(
                'is_player_death', False),
        },
        build_prompt=lambda ctx: (
            build_death_reaction_prompt(
                ctx['bot'], ctx['traits'],
                ctx['dead_name'],
                ctx['killer_name'],
                ctx['mode'],
                chat_history=ctx['chat_hist'],
                is_player_death=(
                    ctx['is_player_death']),
                extra_data=ctx['extra_data'],
                allow_action=not ctx[
                    'extra_data'].get(
                    'is_battleground', False),
                speaker_talent_context=(
                    ctx['speaker_talent']),
                stored_tone=ctx['stored_tone'],
                map_id=ctx['map_id'],
                zone_id=ctx['zone_id'],
                area_id=ctx['area_id'],
            )
        ),
        needs_map_id=True,
        delay_seconds=2,
        mood_key='death',
        label='reaction_death',
        bg_fallback_prompt=build_bg_death_prompt,
    )

def _levelup_post_success(db, ctx, message):
    """Memory: reactor + leveler remember level-up."""
    config = ctx['config']
    group_id = ctx['group_id']
    reactor_guid = ctx['bot_guid']
    reactor_name = ctx['bot_name']
    leveler_name = ctx['leveler_name']
    new_level = ctx['new_level']
    is_bot = ctx['is_bot']
    leveler_guid = ctx['leveler_guid']
    is_rp = ctx['mode'] == 'roleplay'
    leveler_gender = genders_by_named_guid(
        db, {leveler_name: leveler_guid},
    ).get(leveler_name)
    leveler = (
        f"{leveler_name} ({leveler_gender})"
        if leveler_gender else leveler_name
    )
    # Roleplay says what grew, by calling, as the party
    # reaction does: a warrior's strength, a hunter's aim.
    calling, growth = ('', '')
    if is_rp:
        calling, growth = levelup_growth(
            ctx.get('leveler_race', ''),
            ctx.get('leveler_class', ''),
            class_style(
                db, leveler_guid, ctx.get('leveler_class', ''),
            ) if ctx.get('leveler_class') else '',
        )
    in_growth = f" in {growth}" if growth else ""
    as_calling = (
        f", {indefinite_article(calling)} {calling},"
        if calling else ""
    )
    other_context = (
        f"{leveler}{as_calling} grew noticeably stronger{in_growth}"
        if is_rp else f"{leveler} reached level {new_level}"
    )
    self_context = (
        f"I felt myself grow noticeably stronger{in_growth}"
        if is_rp else f"I reached level {new_level}"
    )

    mem_chance = int(config.get(
        'LLMChatter.Memory'
        '.LevelUpGenerationChance', 60
    ))
    if random.random() * 100 < mem_chance:
        queue_memory(
            config, group_id,
            reactor_guid, 0,
            memory_type='level_up',
            event_context=other_context,
            bot_name=reactor_name,
            bot_class=ctx['bot']['class'],
            bot_race=ctx['bot']['race'],
            bot_gender=ctx['bot'].get(
                'gender', ''
            ),
        )

    # Leveler remembers own milestone (bot only)
    if is_bot and leveler_guid != reactor_guid:
        lv_c = db.cursor(dictionary=True)
        lv_c.execute(
            "SELECT class, race, gender FROM"
            " characters WHERE guid = %s",
            (leveler_guid,),
        )
        lv_row = lv_c.fetchone()
        if lv_row:
            queue_memory(
                config, group_id,
                leveler_guid, 0,
                memory_type='level_up',
                event_context=self_context,
                bot_name=leveler_name,
                bot_class=get_class_name(
                    lv_row['class']
                ),
                bot_race=get_race_name(
                    lv_row['race']
                ),
                bot_gender=get_gender_label(
                    lv_row.get('gender', 0)
                ),
            )


def process_group_levelup_event(
    db, client, config, event
):
    """Handle a bot_group_levelup event.

    A DIFFERENT bot congratulates the one who
    leveled up. If no other bot exists in the
    group, the leveling bot itself reacts.
    """
    return run_group_handler(
        db, client, config, event,
        event_type_label='bot_group_levelup',
        extract_fields=lambda ed: {
            'leveler_name': ed.get(
                'leveler_name',
                ed.get('bot_name', 'someone')),
            'leveler_guid': int(
                ed.get('leveler_guid', 0)),
            'new_level': int(
                ed.get('bot_level', 1)),
            'is_bot': bool(int(
                ed.get('is_bot', 1))),
            'leveler_class': get_class_name(
                int(ed.get('leveler_class', 0))
            ) if ed.get('leveler_class') else '',
            'leveler_race': get_race_name(
                int(ed.get('leveler_race', 0))
            ) if ed.get('leveler_race') else '',
        },
        build_prompt=lambda ctx: (
            build_levelup_reaction_prompt(
                ctx['bot'], ctx['traits'],
                ctx['leveler_name'],
                ctx['new_level'],
                ctx['is_bot'],
                ctx['mode'],
                # Roleplay names the calling from the payload
                # and never reads leveler_desc.
                leveler_desc=_race_class_of(
                    ctx['db'], ctx['leveler_guid'],
                    ctx['leveler_name'],
                ) if ctx['mode'] != 'roleplay' else '',
                chat_history=ctx['chat_hist'],
                speaker_talent_context=(
                    ctx['speaker_talent']),
                stored_tone=ctx['stored_tone'],
                leveler_race=ctx['leveler_race'],
                leveler_class=ctx['leveler_class'],
                leveler_style=class_style(
                    ctx['db'], ctx['leveler_guid'],
                    ctx['leveler_class'],
                ) if ctx['mode'] == 'roleplay' else '',
            )
        ),
        needs_reactor_from_db=True,
        delay_seconds=2,
        mood_key='levelup',
        label='reaction_levelup',
        post_success=_levelup_post_success,
    )

def _quest_player(db, player_name):
    """(race, class, gender) labels of a character, for
    filling quest-text placeholders; '' when unknown."""
    race = cls = gender = ''
    try:
        cursor = db.cursor(dictionary=True)
        cursor.execute(
            "SELECT race, class, gender FROM characters"
            " WHERE name = %s",
            (player_name,),
        )
        row = cursor.fetchone()
        cursor.close()
        if row:
            race = get_race_name(row['race'])
            cls = get_class_name(row['class'])
            gender = get_gender_label(row.get('gender') or 0)
    except Exception:
        logger.debug("quest player lookup failed", exc_info=True)
    return race, cls, gender


def _quest_background(db, quest_id, player_name):
    """The quest-giver's words for a quest memory, with the
    quest-text placeholders filled in for the player."""
    return quest_memory_background(get_quest_memory_texts(
        db, quest_id, player_name, *_quest_player(db, player_name),
    ))


# Prompt length of the quest texts; the worldserver sends
# longer raw text so the cut lands on a sentence.
_QUEST_DETAILS_CHARS = 350
_QUEST_OBJECTIVES_CHARS = 200


def _quest_prompt_texts(db, extra_data, player_name):
    """(details, objectives) of a quest event for prompts:
    client placeholders ($N, $B, $G...) filled in for the
    character who took the quest, and cut at a sentence."""
    details = extra_data.get('quest_details', '')
    objectives = extra_data.get('quest_objectives', '')
    if not (details or objectives):
        return '', ''
    who = _quest_player(db, player_name) if '$' in (
        details + objectives) else ('', '', '')
    return (
        clean_quest_text(
            details, player_name, *who,
            limit=_QUEST_DETAILS_CHARS),
        clean_quest_text(
            objectives, player_name, *who,
            limit=_QUEST_OBJECTIVES_CHARS),
    )


def _quest_complete_memory(db, ctx, message):
    """Post-success: queue memory for quest
    completion, with how the quest-giver described the
    task and what they said when it was done.
    Memory.Enable and the chance come before the quest
    text lookups."""
    if not int(ctx['config'].get('LLMChatter.Memory.Enable', 1)):
        return
    mem_chance = int(ctx['config'].get(
        'LLMChatter.Memory'
        '.QuestGenerationChance', 40,
    ))
    if random.random() * 100 < mem_chance:
        queue_memory(
            ctx['config'], ctx['group_id'],
            ctx['bot_guid'], 0,
            memory_type='quest_complete',
            event_context=(
                f"Finished the task"
                f" \"{ctx['quest_name']}\" together"
            ),
            background=_quest_background(
                db, ctx.get('quest_id'),
                ctx.get('completer_name', ''),
            ),
            bot_name=ctx['bot_name'],
            bot_class=ctx['bot']['class'],
            bot_race=ctx['bot']['race'],
            bot_gender=ctx['bot'].get(
                'gender', ''
            ),
        )


def process_group_quest_complete_event(
    db, client, config, event
):
    """Handle a bot_group_quest_complete event.

    A DIFFERENT bot reacts to the quest completion.
    If no other bot exists, the completing bot
    itself reacts.
    """
    # -- Try conversation path first --
    event_id = event['id']
    extra_data = parse_extra_data(
        event.get('extra_data'),
        event_id,
        'bot_group_quest_complete',
    )
    if not extra_data:
        _mark_event(db, event_id, 'skipped')
        return False

    # Localize quest_name in-place (Blizzard-localized
    # title from quest_template_locale) so every
    # downstream consumer -- conversation path, memory
    # context, and the fallback single-reaction prompt --
    # picks it up automatically via this same extra_data
    # dict (safe no-op when quest_id is missing or the
    # configured language has no locale mapping).
    quest_id_for_locale = int(
        extra_data.get('quest_id', 0)
    )
    if quest_id_for_locale:
        extra_data['quest_name'] = localize_quest_name(
            db, extra_data.get(
                'quest_name', 'a quest'),
            quest_id_for_locale,
        )

    conv_chance = int(config.get(
        'LLMChatter.GroupChatter'
        '.QuestConversationChance', 30,
    ))
    group_id = int(
        extra_data.get('group_id', 0)
    )
    reactor_guid = int(
        extra_data.get('bot_guid', 0)
    )
    reactor_name = extra_data.get(
        'bot_name', 'Unknown'
    )
    completer_name = extra_data.get(
        'completer_name',
        extra_data.get('bot_name', 'someone'),
    )
    quest_name = extra_data.get(
        'quest_name', 'a quest'
    )
    members = (
        get_group_members(db, group_id)
        if group_id else []
    )

    if (
        len(members) >= 2
        and random.randint(1, 100) <= conv_chance
    ):
        try:
            ok = _quest_complete_conversation(
                db, client, config, event_id,
                group_id, reactor_name,
                reactor_guid, members,
                completer_name, quest_name,
                extra_data,
            )
            if ok:
                update_bot_mood(
                    group_id, reactor_guid,
                    'quest',
                )
                # Memory: quest completion (conv)
                bot_class = get_class_name(int(
                    extra_data.get('bot_class', 0)
                ))
                bot_race = get_race_name(int(
                    extra_data.get('bot_race', 0)
                ))
                bot_gender = get_gender_label(int(
                    extra_data.get('bot_gender', 0)
                ))
                try:
                    mem_ch = int(config.get(
                        'LLMChatter.Memory'
                        '.QuestGenerationChance',
                        40,
                    ))
                    if (
                        int(config.get(
                            'LLMChatter.Memory.Enable', 1
                        ))
                        and random.random() * 100
                        < mem_ch
                    ):
                        queue_memory(
                            config, group_id,
                            reactor_guid, 0,
                            memory_type=(
                                'quest_complete'
                            ),
                            event_context=(
                                f"Finished the task"
                                f" \"{quest_name}\""
                                f" together"
                            ),
                            background=_quest_background(
                                db,
                                extra_data.get('quest_id'),
                                completer_name,
                            ),
                            bot_name=reactor_name,
                            bot_class=bot_class,
                            bot_race=bot_race,
                            bot_gender=bot_gender,
                        )
                except Exception:
                    logger.error(
                        "quest_complete memory"
                        " failed (conv path)",
                        exc_info=True,
                    )
                return True
        except Exception:
            logger.error(
                "quest_complete conversation"
                " failed, falling through",
                exc_info=True,
            )

    # -- Fall through to statement via pipeline --
    def _extract(ed):
        quest_id = int(ed.get('quest_id', 0))
        turnin_npc = None
        if quest_id:
            turnin_npc = query_quest_turnin_npc(
                config, quest_id,
            )
        completer = ed.get(
            'completer_name',
            ed.get('bot_name', 'someone'),
        )
        details, objectives = _quest_prompt_texts(
            db, ed, completer,
        )
        return {
            'completer_name': completer,
            'quest_name': ed.get(
                'quest_name', 'a quest',
            ),
            'quest_id': quest_id,
            'turnin_npc': turnin_npc,
            'quest_details': details,
            'quest_objectives': objectives,
        }

    def _build(ctx):
        return (
            build_quest_complete_reaction_prompt(
                ctx['bot'], ctx['traits'],
                ctx['completer_name'],
                ctx['quest_name'],
                ctx['mode'],
                chat_history=ctx['chat_hist'],
                turnin_npc=ctx['turnin_npc'],
                quest_details=(
                    ctx['quest_details']
                ),
                quest_objectives=(
                    ctx['quest_objectives']
                ),
                speaker_talent_context=(
                    ctx['speaker_talent']
                ),
                stored_tone=ctx['stored_tone'],
                zone_id=ctx.get('zone_id', 0),
                area_id=ctx.get('area_id', 0),
            )
        )

    return run_group_handler(
        db, client, config, event,
        event_type_label=(
            'bot_group_quest_complete'
        ),
        extract_fields=_extract,
        build_prompt=_build,
        delay_seconds=2,
        mood_key='quest',
        label='reaction_quest_complete',
        post_success=_quest_complete_memory,
        pre_parsed_extra=extra_data,
        needs_map_id=True,
    )

def process_group_quest_objectives_event(
    db, client, config, event
):
    """Handle a bot_group_quest_objectives event.

    A DIFFERENT bot reacts to quest objectives
    being completed. If no other bot exists, the
    completing bot itself reacts. This fires
    BEFORE the quest turn-in.
    """
    event_id = event['id']
    extra_data = parse_extra_data(
        event.get('extra_data'),
        event_id,
        'bot_group_quest_objectives',
    )
    if not extra_data:
        _mark_event(db, event_id, 'skipped')
        return False

    # Localize quest_name in-place (Blizzard-localized
    # title from quest_template_locale) so every
    # downstream consumer -- conversation path, memory
    # context, and the fallback single-reaction prompt --
    # picks it up automatically via this same extra_data
    # dict (safe no-op when quest_id is missing or the
    # configured language has no locale mapping).
    quest_id_for_locale = int(
        extra_data.get('quest_id', 0)
    )
    if quest_id_for_locale:
        extra_data['quest_name'] = localize_quest_name(
            db, extra_data.get(
                'quest_name', 'a quest'),
            quest_id_for_locale,
        )

    reactor_guid = int(
        extra_data.get('bot_guid', 0)
    )
    reactor_name = extra_data.get(
        'bot_name', 'Unknown'
    )
    completer_name = extra_data.get(
        'completer_name',
        extra_data.get('bot_name', 'someone'),
    )
    quest_name = extra_data.get(
        'quest_name', 'a quest'
    )
    group_id = int(
        extra_data.get('group_id', 0)
    )

    if not reactor_guid or not group_id:
        _mark_event(db, event_id, 'skipped')
        return False

    # DB-level dedup: skip if recent objectives
    # event for this bot within 60 seconds
    if _has_recent_event(
        db, 'bot_group_quest_objectives',
        reactor_guid, 60,
        exclude_id=event_id,
    ):
        _mark_event(db, event_id, 'skipped')
        return False

    # -- Try conversation path first --
    conv_chance = int(config.get(
        'LLMChatter.GroupChatter'
        '.QuestConversationChance', 30,
    ))
    members = get_group_members(db, group_id)

    if (
        len(members) >= 2
        and random.randint(1, 100) <= conv_chance
    ):
        try:
            ok = _quest_objectives_conversation(
                db, client, config, event_id,
                group_id, reactor_name,
                reactor_guid, members,
                completer_name, quest_name,
                extra_data,
            )
            if ok:
                return True
        except Exception:
            logger.error(
                "quest_objectives conversation"
                " failed, falling through",
                exc_info=True,
            )

    def _extract(ed):
        completer = ed.get(
            'completer_name',
            ed.get('bot_name', 'someone'),
        )
        details, objectives = _quest_prompt_texts(
            db, ed, completer,
        )
        return {
            'completer_name': completer,
            'quest_name': ed.get(
                'quest_name', 'a quest',
            ),
            'quest_details': details,
            'quest_objectives': objectives,
        }

    def _build(ctx):
        return (
            build_quest_objectives_reaction_prompt(
                ctx['bot'], ctx['traits'],
                ctx['quest_name'],
                ctx['completer_name'],
                ctx['mode'],
                chat_history=ctx['chat_hist'],
                quest_details=(
                    ctx['quest_details']
                ),
                quest_objectives=(
                    ctx['quest_objectives']
                ),
                speaker_talent_context=(
                    ctx['speaker_talent']
                ),
                stored_tone=ctx['stored_tone'],
                zone_id=ctx.get('zone_id', 0),
                area_id=ctx.get('area_id', 0),
            )
        )

    return run_group_handler(
        db, client, config, event,
        event_type_label=(
            'bot_group_quest_objectives'
        ),
        extract_fields=_extract,
        build_prompt=_build,
        delay_seconds=2,
        label='reaction_quest_complete',
        inject_mood=False,
        needs_reactor_from_db=True,
        pre_parsed_extra=extra_data,
        needs_map_id=True,
    )

def _check_achievement_batch(
    db, event_id, group_id, achievement_name
):
    """Check for duplicate achievement events that
    should be batched together.

    Returns:
        None: no duplicates found, process normally
        'already_batched': this event is owned by
            an earlier event, skip it
        list[str]: list of all achiever names
            (this event is the batch owner)
    """
    cursor = db.cursor(dictionary=True)
    cursor.execute("""
        SELECT id,
            JSON_UNQUOTE(
                JSON_EXTRACT(extra_data,
                    '$.achiever_name')
            ) AS achiever_name,
            JSON_UNQUOTE(
                JSON_EXTRACT(extra_data,
                    '$.bot_name')
            ) AS bot_name
        FROM llm_chatter_events
        WHERE event_type = 'bot_group_achievement'
            AND status IN ('pending', 'processing')
            AND id != %s
            AND CAST(JSON_EXTRACT(extra_data,
                '$.group_id'
            ) AS UNSIGNED) = %s
            AND JSON_UNQUOTE(
                JSON_EXTRACT(extra_data,
                    '$.achievement_name')
            ) = %s
            AND ABS(TIMESTAMPDIFF(
                SECOND, created_at,
                (SELECT created_at
                 FROM llm_chatter_events
                 WHERE id = %s)
            )) <= 2
    """, (event_id, group_id,
          achievement_name, event_id))
    dupes = cursor.fetchall()

    if not dupes:
        return None

    # Find lowest ID among this event + dupes
    all_ids = [event_id] + [d['id'] for d in dupes]
    min_id = min(all_ids)

    if event_id != min_id:
        return 'already_batched'

    # This event is the batch owner — collect names
    # and mark duplicates as completed
    # Get this event's achiever name
    cursor.execute("""
        SELECT
            JSON_UNQUOTE(
                JSON_EXTRACT(extra_data,
                    '$.achiever_name')
            ) AS achiever_name,
            JSON_UNQUOTE(
                JSON_EXTRACT(extra_data,
                    '$.bot_name')
            ) AS bot_name
        FROM llm_chatter_events
        WHERE id = %s
    """, (event_id,))
    own_row = cursor.fetchone()
    own_name = (
        own_row['achiever_name']
        or own_row['bot_name']
        or 'someone'
    ) if own_row else 'someone'

    names = [own_name]
    dupe_ids = []
    for d in dupes:
        name = (
            d['achiever_name']
            or d['bot_name']
            or 'someone'
        )
        names.append(name)
        dupe_ids.append(d['id'])

    # Mark all duplicates as completed
    if dupe_ids:
        placeholders = ', '.join(
            ['%s'] * len(dupe_ids)
        )
        cursor.execute(
            f"UPDATE llm_chatter_events "
            f"SET status = 'completed' "
            f"WHERE id IN ({placeholders})",
            tuple(dupe_ids)
        )
        db.commit()


    return names


def _achievement_post_success(db, ctx, message):
    """Memory: up to MaxBotsPerEvent bots remember the
    deed, each knowing who earned it. Skip in BG
    (achievements fire constantly) and, in roleplay,
    pure milestones ("Level 30", "50 Quests") that have
    no deed to remember.
    """
    if ctx['extra_data'].get('is_battleground'):
        return
    config = ctx['config']
    group_id = ctx['group_id']
    achievement_name = ctx['achievement_name']
    if ctx['mode'] == 'roleplay' and is_milestone_achievement(
            achievement_name):
        return
    achiever_guid = int(ctx.get('achiever_guid') or 0)
    achiever_name = ctx.get('achiever_name') or "someone"
    achv_chance = int(config.get(
        'LLMChatter.Memory'
        '.AchievementGenerationChance', 60
    ))
    mc = db.cursor(dictionary=True)
    mc.execute(
        "SELECT t.bot_guid, t.bot_name,"
        " c.class, c.race, c.gender"
        " FROM llm_group_bot_traits t"
        " JOIN characters c"
        "   ON c.guid = t.bot_guid"
        " WHERE t.group_id = %s",
        (group_id,),
    )
    all_bots = mc.fetchall()
    for ab in pick_event_bots(config, all_bots):
        if random.random() * 100 >= achv_chance:
            continue
        earner = (
            "I" if int(ab['bot_guid']) == achiever_guid
            else achiever_name
        )
        try:
            queue_memory(
                config, group_id,
                ab['bot_guid'], 0,
                memory_type='achievement',
                event_context=(
                    f"{earner} earned recognition for:"
                    f" {achievement_name}"
                ),
                bot_name=ab['bot_name'],
                bot_class=get_class_name(
                    ab['class']
                ),
                bot_race=get_race_name(
                    ab['race']
                ),
                bot_gender=get_gender_label(
                    ab.get('gender', 0)
                ),
            )
        except Exception:
            logger.error(
                "achievement memory queue failed",
                exc_info=True,
            )


def process_group_achievement_event(
    db, client, config, event
):
    """Handle a bot_group_achievement event.

    A DIFFERENT bot reacts to the achievement.
    Achievements are special -- more excited than
    regular events. If no other bot exists, the
    achieving bot itself reacts.
    """
    # --- Pre-pipeline: batch dedup + reactor ---
    event_id = event['id']
    extra_data = parse_extra_data(
        event.get('extra_data'),
        event_id, 'bot_group_achievement',
    )
    if not extra_data:
        _mark_event(db, event_id, 'skipped')
        return False

    achiever_guid = int(
        extra_data.get('bot_guid', 0)
    )
    achiever_name = extra_data.get(
        'achiever_name',
        extra_data.get('bot_name', 'someone'),
    )
    achievement_name = extra_data.get(
        'achievement_name', 'an achievement',
    )
    is_bot = bool(int(
        extra_data.get('is_bot', 1)
    ))
    group_id = int(
        extra_data.get('group_id', 0)
    )

    if not achiever_guid or not group_id:
        _mark_event(db, event_id, 'skipped')
        return False

    # Achievement batch dedup
    batch_result = _check_achievement_batch(
        db, event_id, group_id, achievement_name,
    )
    if batch_result == 'already_batched':
        _mark_event(db, event_id, 'completed')
        return True
    batched_names = batch_result

    # BG: always use the BG prompt (the generic one has
    # no score/flag/faction context), spoken by a bot
    # in the player's sub-group.
    if extra_data.get('is_battleground'):
        # The same BG achievement ("Know Thy Enemy") is
        # earned by bot after bot; comment on it again
        # only after the repeat window.
        repeat = _burst_reserve(
            'bg_achievement:' + str(achievement_name),
            config, extra_data,
            'LLMChatter.BGChatter.AchievementRepeatWindowSec',
            300, boss_passes=False,
        )
        if repeat is None:
            _mark_event(db, event_id, 'skipped')
            return False
        # Early in a BG everyone earns HK achievements
        # at once; voice at most one per window.
        reservation = _burst_reserve(
            'bg_achievement', config, extra_data,
            'LLMChatter.BGChatter.AchievementCooldownSec',
            45, boss_passes=False,
        )
        if reservation is None:
            _burst_finish(repeat, False)
            _mark_event(db, event_id, 'skipped')
            return False
        if batched_names:
            extra_data['achiever_name'] = format_name_list(
                batched_names)
            extra_data['achiever_count'] = len(batched_names)
        extra_data['event_type'] = (
            'bot_group_achievement')
        result = False
        try:
            result = bool(fire_subgroup_worker(
                db, client, config,
                event, extra_data,
                prompt_fn=build_bg_achievement_prompt,
                label='reaction_achievement',
            ))
        finally:
            _burst_finish(reservation, result)
            _burst_finish(repeat, result)
        _mark_event(
            db, event_id,
            'completed' if result else 'skipped',
        )
        return result

    # Pick a different bot to react
    reactor_data = get_other_group_bot(
        db, group_id, achiever_guid,
    )
    if reactor_data:
        reactor_guid = reactor_data['guid']
        reactor_name = reactor_data['name']
    else:
        # No other bot -- achiever reacts
        trait_data = get_bot_traits(
            db, group_id, achiever_guid,
        )
        if not trait_data:
            _mark_event(db, event_id, 'skipped')
            return False
        reactor_guid = achiever_guid
        reactor_name = achiever_name

    # Re-check status (batch owner may have
    # already completed this event)
    cursor = db.cursor(dictionary=True)
    cursor.execute(
        "SELECT status FROM llm_chatter_events "
        "WHERE id = %s",
        (event_id,),
    )
    status_row = cursor.fetchone()
    if (
        status_row
        and status_row['status'] == 'completed'
    ):
        return True

    # Inject resolved reactor into extra_data
    # so the pipeline uses the correct speaker
    import json as _json
    ed_raw = event.get('extra_data', '{}')
    try:
        ed_mut = _json.loads(ed_raw)
    except Exception:
        ed_mut = {}
    ed_mut['bot_guid'] = reactor_guid
    ed_mut['bot_name'] = reactor_name
    event = dict(event)
    event['extra_data'] = _json.dumps(ed_mut)

    return run_group_handler(
        db, client, config, event,
        event_type_label='bot_group_achievement',
        extract_fields=lambda ed: {
            'achiever_name': achiever_name,
            'achiever_guid': achiever_guid,
            'achievement_name': achievement_name,
            'is_bot': is_bot,
            'batched_names': batched_names,
        },
        build_prompt=lambda ctx: (
            build_group_achievement_reaction_prompt(
                ctx['bot'], ctx['traits'],
                ctx['batched_names'],
                ctx['achievement_name'],
                ctx['mode'],
                chat_history=ctx['chat_hist'],
                speaker_talent_context=(
                    ctx['speaker_talent']),
                stored_tone=ctx['stored_tone'],
                map_id=ctx['map_id'],
            )
            if ctx['batched_names']
            else build_achievement_reaction_prompt(
                ctx['bot'], ctx['traits'],
                ctx['achiever_name'],
                ctx['achievement_name'],
                ctx['is_bot'], ctx['mode'],
                chat_history=ctx['chat_hist'],
                speaker_talent_context=(
                    ctx['speaker_talent']),
                map_id=ctx['map_id'],
                stored_tone=ctx['stored_tone'],
            )
        ),
        needs_map_id=True,
        needs_reactor_from_db=True,
        delay_seconds=2,
        mood_key='achievement',
        label='reaction_achievement',
        post_success=_achievement_post_success,
    )

def process_group_spell_cast_event(
    db, client, config, event
):
    """Handle a bot_group_spell_cast event.

    A bot reacts to a notable spell cast (heal, cc,
    resurrect, shield) in party chat.
    """
    return run_group_handler(
        db, client, config, event,
        event_type_label='bot_group_spell_cast',
        extract_fields=lambda ed: {
            'caster_name': ed.get(
                'caster_name', 'someone'),
            'spell_name': ed.get(
                'spell_name', 'a spell'),
            'spell_category': ed.get(
                'spell_category', 'heal'),
            'target_name': ed.get(
                'target_name', 'someone'),
        },
        build_prompt=lambda ctx: (
            build_spell_cast_reaction_prompt(
                ctx['bot'], ctx['traits'],
                ctx['caster_name'],
                ctx['spell_name'],
                ctx['spell_category'],
                ctx['target_name'],
                ctx['mode'],
                chat_history=ctx['chat_hist'],
                members=get_group_members(
                    ctx['db'], ctx['group_id']),
                dungeon_bosses=(
                    get_dungeon_bosses(
                        ctx['db'], ctx['map_id'])
                    if ctx['dungeon_flavor']
                    else None
                ),
                extra_data=ctx['extra_data'],
                speaker_talent_context=(
                    ctx['speaker_talent']),
                stored_tone=ctx['stored_tone'],
            )
        ),
        needs_map_id=True,
        delay_seconds=lambda ctx: random.randint(
            2, 3),
        inject_mood=False,
        label='reaction_spell',
        bg_fallback_prompt=(
            build_bg_spell_cast_prompt),
    )

def process_group_resurrect_event(
    db, client, config, event
):
    """Handle a bot_group_resurrect event.

    The resurrected bot itself reacts with gratitude
    or relief in party chat.
    """
    return run_group_handler(
        db, client, config, event,
        event_type_label='bot_group_resurrect',
        extract_fields=lambda ed: {},
        build_prompt=lambda ctx: (
            build_resurrect_reaction_prompt(
                ctx['bot'], ctx['traits'],
                ctx['mode'],
                chat_history=ctx['chat_hist'],
                speaker_talent_context=(
                    ctx['speaker_talent']),
                stored_tone=ctx['stored_tone'],
            )
        ),
        needs_reactor_from_db=True,
        delay_seconds=2,
        mood_key='resurrect',
        label='reaction_rez',
    )

def _place_background(zone_id, area_id, map_id, zone_name=''):
    """Descriptions of the zone (the instance, inside one) and
    the subzone for a memory's background block; empty when
    none is known."""
    zone = get_zone_name(zone_id) or zone_name or 'the region'
    lines = []
    zone_desc = get_dungeon_flavor(map_id) or get_zone_flavor(zone_id)
    if zone_desc:
        lines.append(f"About {zone}: {zone_desc}")
    if area_id and area_id != zone_id:
        subzone_lore = get_subzone_lore(zone_id, area_id)
        if subzone_lore:
            subzone = get_subzone_name(zone_id, area_id) or 'this place'
            lines.append(f"About {subzone}: {subzone_lore}")
    return lines


def _travelled_as_ghost(extra_data, bot_guid):
    """True when the player or the bot keeping the memory is dead:
    a ghost running back to its body is not travelling with the
    party, and a quiet moment on the road never happened."""
    if extra_data.get('player_dead'):
        return True
    dead = extra_data.get('dead_bot_guids') or []
    return int(bot_guid) in {int(guid) for guid in dead}


def _ambient_memory_context(db, zone_id, area_id, map_id, zone_name):
    """The facts an ambient memory may record: where the
    party travels, and the time of day, season and live
    weather. Nothing else happened, so the memory prompt
    must not invent an incident."""
    from chatter_group import get_recent_weather
    from chatter_prompts import (
        get_season_context, get_time_of_day_context,
    )
    place = format_location_label(zone_id, area_id) or zone_name
    in_instance = get_dungeon_flavor(map_id) is not None
    facts = []
    # Indoor instances have no sky; open-air ones keep time
    # and season but never weather, as in the other prompts.
    # Unlike the chat prompts, every known fact goes in: the
    # memory may record nothing else.
    if not in_instance or instance_has_sky(map_id):
        facts.append(f"Time of day: {get_time_of_day_context()[1]}")
        facts.append(f"Season: {get_season_context()[1]}")
        if zone_id and not in_instance:
            try:
                weather = get_recent_weather(db, zone_id)
            except Exception:
                weather = None
                logger.debug(
                    "ambient weather lookup failed", exc_info=True)
            if weather:
                facts.append(f"Current weather: {weather}")
    context = f"Travelling through {place}; nothing else happened"
    if facts:
        context += ". " + "; ".join(facts)
    return context


def process_group_zone_transition_event(
    db, client, config, event
):
    """Handle a bot_group_zone_transition or
    bot_group_subzone_change event.

    The bot comments on entering a new zone or
    subzone in party chat.
    """
    event_id = event['id']
    event_type = event.get(
        'event_type', 'bot_group_zone_transition'
    )
    extra_data = parse_extra_data(
        event.get('extra_data'),
        event_id,
        event_type,
    )

    if not extra_data:
        _mark_event(db, event_id, 'skipped')
        return False

    bot_guid = int(extra_data.get('bot_guid', 0))
    bot_name = extra_data.get(
        'bot_name', 'someone'
    )
    group_id = int(extra_data.get('group_id', 0))

    if not bot_guid or not group_id:
        _mark_event(db, event_id, 'skipped')
        return False

    # Use event-time location for transition prompts.
    # Live traits can be stale during dungeon-finder
    # teleports while group-join work is still running.
    zone_id = int(extra_data.get(
        'zone_id', event.get('zone_id', 0)
    ) or 0)
    area_id = int(extra_data.get('area_id', 0) or 0)
    map_id = int(event.get('map_id', 0) or 0)
    if not zone_id or not map_id:
        live_zone_id, live_area_id, live_map_id = (
            get_group_location(db, group_id)
        )
        zone_id = zone_id or live_zone_id
        area_id = area_id or live_area_id
        map_id = map_id or live_map_id

    # BG subzone moves are constant noise — bots
    # sprint between flag rooms, lumber mill, etc.
    # bg_idle_chatter already covers ambient BG
    # narrative, so suppress zone transitions in BG.
    if map_id in BG_MAP_NAMES:
        _mark_event(db, event_id, 'skipped')
        return False
    zone_name = extra_data.get('zone_name') or (
        get_zone_name(zone_id)
        if zone_id else None
    )
    if not zone_name or zone_name.startswith(
        'zone '
    ):
        # Fallback to C++ extra_data zone_name.
        zone_name = extra_data.get(
            'zone_name', 'somewhere'
        )

    # The queued GUID is the real player (zone
    # transitions are player-centric). Try bot
    # traits first; if that fails (player GUID),
    # pick a random bot from the group to react.
    trait_data = get_bot_traits(
        db, group_id, bot_guid
    )
    if not trait_data:
        reactor = get_other_group_bot(
            db, group_id, bot_guid)
        if not reactor:
            _mark_event(db, event_id, 'skipped')
            return False
        bot_guid = reactor['guid']
        bot_name = reactor['name']
        trait_data = get_bot_traits(
            db, group_id, bot_guid)
        if not trait_data:
            _mark_event(db, event_id, 'skipped')
            return False

    traits = trait_data['traits']
    stored_tone = trait_data.get('tone')

    # Get class/race from characters table
    cursor = db.cursor(dictionary=True)
    cursor.execute("""
        SELECT class, race, level, gender
        FROM characters
        WHERE guid = %s
    """, (bot_guid,))
    char_row = cursor.fetchone()

    if not char_row:
        _mark_event(db, event_id, 'skipped')
        return False

    bot = {
        'guid': bot_guid,
        'name': bot_name,
        'class': get_class_name(char_row['class']),
        'race': get_race_name(char_row['race']),
        'level': char_row['level'],
        'gender': get_gender_label(char_row['gender']),
        'guild_name': get_character_guild_name(
            db, bot_guid
        ),
        'gear': build_gear_context(
            db, bot_guid,
            get_class_name(char_row['class']), config,
        ),
    }


    try:
        mode = get_chatter_mode(config)
        history = _get_recent_chat(db, group_id)
        chat_hist = format_chat_history(history)
        speaker_talent = _maybe_talent_context(
            config, db, bot_guid,
            bot['class'], bot_name,
        )
        is_subzone = (
            event_type == 'bot_group_subzone_change'
        )
        members = get_group_members(db, group_id)
        solo_bot = len(members) <= 1
        player_name = get_group_player_name(
            db, group_id
        )
        prompt = build_zone_transition_prompt(
            bot, traits, zone_name, zone_id,
            mode,
            chat_history=chat_hist,
            speaker_talent_context=speaker_talent,
            area_id=area_id,
            stored_tone=stored_tone,
            is_subzone=is_subzone,
            area_name=extra_data.get(
                'area_name', ''
            ),
            player_name=player_name,
            solo_bot=solo_bot,
        )
        prompt = with_party_genders(
            prompt, db, group_id, bot['name'],
        )
        # Backstory (roleplay only, config-gated), as in
        # the shared reaction pipeline.
        zt_backstory = party_reaction_backstory(
            config, trait_data.get('backstory'), mode,
        )
        if zt_backstory:
            prompt += (
                f"\n{format_backstory_block(zt_backstory, mode)}"
            )

        # Use raid chat in raid instances so all
        # sub-groups see the message
        zt_channel = (
            'raid' if map_id in RAID_MAP_IDS
            else 'party'
        )

        result = run_single_reaction(
            db,
            client,
            config,
            prompt=prompt,
            speaker_name=bot_name,
            bot_guid=bot_guid,
            channel=zt_channel,
            delay_seconds=2,
            event_id=event_id,
            allow_emote_fallback=True,
            label='reaction_zone_transition',
            context=(
                f"grp-zone:#{event_id}"
                f":{bot_name}"
            ),
            group_id=group_id,
            delivery_policy='contextual',
            delivery_reason=event_type,
        )
        if not result['ok']:
            _mark_event(db, event_id, 'skipped')
            return False

        # Memory: ambient on zone transition
        try:
            ambient_chance = int(config.get(
                'LLMChatter.Memory.AmbientChance',
                20,
            ))
            # A travel memory needs to know the place it
            # records; with no description, none is kept.
            place_background = _place_background(
                zone_id, area_id, map_id, zone_name,
            )
            if (
                ambient_chance > 0
                and place_background
                and not _travelled_as_ghost(extra_data, bot_guid)
                and random.randint(1, 100)
                    <= ambient_chance
            ):
                queue_memory(
                    config, group_id, bot_guid, 0,
                    memory_type='ambient',
                    event_context=_ambient_memory_context(
                        db, zone_id, area_id, map_id,
                        zone_name,
                    ),
                    bot_name=bot_name,
                    bot_class=bot['class'],
                    bot_race=bot['race'],
                    bot_gender=bot.get(
                        'gender', ''
                    ),
                    background=place_background,
                )
        except Exception:
            logger.error(
                "ambient memory failed",
                exc_info=True,
            )

        _mark_event(db, event_id, 'completed')
        return True

    except Exception:
        fail_event(
            db, event_id,
            'bot_group_zone_transition',
            'handler error',
        )
        return False

def process_group_quest_accept_event(
    db, client, config, event
):
    """Handle a bot_group_quest_accept event.

    A bot reacts to the group accepting a new quest.
    The C++ hook pre-selects the reactor bot.
    """
    # -- Try conversation path first --
    event_id = event['id']
    extra_data = parse_extra_data(
        event.get('extra_data'),
        event_id,
        'bot_group_quest_accept',
    )
    if not extra_data:
        _mark_event(db, event_id, 'skipped')
        return False

    # Localize quest_name in-place (Blizzard-localized
    # title from quest_template_locale) so every
    # downstream consumer -- conversation path, memory
    # context, and the fallback single-reaction prompt --
    # picks it up automatically via this same extra_data
    # dict (safe no-op when quest_id is missing or the
    # configured language has no locale mapping).
    quest_id_for_locale = int(
        extra_data.get('quest_id', 0)
    )
    if quest_id_for_locale:
        extra_data['quest_name'] = localize_quest_name(
            db, extra_data.get(
                'quest_name', 'a quest'),
            quest_id_for_locale,
        )

    conv_chance = int(config.get(
        'LLMChatter.GroupChatter'
        '.QuestConversationChance', 30,
    ))
    group_id = int(
        extra_data.get('group_id', 0)
    )
    reactor_guid = int(
        extra_data.get('bot_guid', 0)
    )
    reactor_name = extra_data.get(
        'bot_name', 'Unknown'
    )
    acceptor_name = extra_data.get(
        'acceptor_name',
        extra_data.get('bot_name', 'someone'),
    )
    quest_name = extra_data.get(
        'quest_name', 'a quest'
    )
    quest_level = int(
        extra_data.get('quest_level', 0)
    )
    zone_name = _resolve_zone_name(
        db, group_id,
        extra_data.get('zone_name', 'somewhere'),
    )
    members = (
        get_group_members(db, group_id)
        if group_id else []
    )

    if (
        len(members) >= 2
        and random.randint(1, 100) <= conv_chance
    ):
        try:
            ok = _quest_accept_conversation(
                db, client, config, event_id,
                group_id, reactor_name,
                reactor_guid, members,
                acceptor_name, quest_name,
                quest_level, zone_name,
                extra_data,
            )
            if ok:
                update_bot_mood(
                    group_id, reactor_guid,
                    'quest',
                )
                return True
        except Exception:
            logger.error(
                "quest_accept conversation"
                " failed, falling through",
                exc_info=True,
            )

    # -- Fall through to statement via pipeline --
    def _extract(ed):
        acceptor = ed.get(
            'acceptor_name',
            ed.get('bot_name', 'someone'),
        )
        details, objectives = _quest_prompt_texts(
            db, ed, acceptor,
        )
        return {
            'acceptor_name': acceptor,
            'quest_name': ed.get(
                'quest_name', 'a quest',
            ),
            'quest_level': int(
                ed.get('quest_level', 0)
            ),
            'zone_name': zone_name,
            'quest_details': details,
            'quest_objectives': objectives,
        }

    def _build(ctx):
        return (
            build_quest_accept_reaction_prompt(
                ctx['bot'], ctx['traits'],
                ctx['acceptor_name'],
                ctx['quest_name'],
                ctx['quest_level'],
                ctx['zone_name'],
                ctx['mode'],
                chat_history=ctx['chat_hist'],
                quest_details=(
                    ctx['quest_details']
                ),
                quest_objectives=(
                    ctx['quest_objectives']
                ),
                speaker_talent_context=(
                    ctx['speaker_talent']
                ),
                stored_tone=ctx['stored_tone'],
                zone_id=ctx.get('zone_id', 0),
                area_id=ctx.get('area_id', 0),
            )
        )

    return run_group_handler(
        db, client, config, event,
        event_type_label=(
            'bot_group_quest_accept'
        ),
        extract_fields=_extract,
        build_prompt=_build,
        delay_seconds=2,
        mood_key='quest',
        label='reaction_quest_accept',
        pre_parsed_extra=extra_data,
        needs_map_id=True,
    )


def process_group_quest_accept_batch_event(
    db, client, config, event
):
    """Handle a bot_group_quest_accept_batch event.

    Multiple quests accepted within the debounce
    window -- one generic 'lots of work' reaction.
    """
    # Pre-pipeline: validate quest_names
    event_id = event['id']
    ed = parse_extra_data(
        event.get('extra_data'),
        event_id, 'bot_group_quest_accept_batch',
    )
    if ed:
        qn = ed.get('quest_names', [])
        if not isinstance(qn, list) or not qn:
            _mark_event(db, event_id, 'skipped')
            return False

    return run_group_handler(
        db, client, config, event,
        event_type_label=(
            'bot_group_quest_accept_batch'),
        extract_fields=lambda ed: {
            'acceptor_name': ed.get(
                'acceptor_name', 'someone'),
            'quest_names': (
                ed.get('quest_names', [])
                if isinstance(
                    ed.get('quest_names', []),
                    list)
                else []
            ),
            'zone_name': _resolve_zone_name(
                db,
                int(ed.get('group_id', 0)),
                ed.get('zone_name', 'somewhere'),
            ),
        },
        build_prompt=lambda ctx: (
            build_quest_accept_batch_prompt(
                ctx['bot'], ctx['traits'],
                ctx['acceptor_name'],
                ctx['quest_names'],
                ctx['zone_name'],
                ctx['mode'],
                chat_history=ctx['chat_hist'],
                speaker_talent_context=(
                    ctx['speaker_talent']),
                stored_tone=ctx['stored_tone'],
                zone_id=ctx['extra_data'].get(
                    'zone_id', 0),
                area_id=ctx['area_id'],
            )
        ),
        needs_map_id=True,
        delay_seconds=2,
        mood_key='quest',
        label='reaction_quest_accept',
    )


def _race_class_of(db, guid, name):
    """'Dwarf Priest' for a character, or ''.

    The name is the fallback key when an event carries no guid
    (events queued before level-ups sent leveler_guid).
    """
    if not guid and name:
        found = get_character_info_by_name(db, name)
        guid = found['guid'] if found else 0
    if not guid:
        return ''
    info = _build_bot_from_db(db, guid, name)
    if not info:
        return ''
    return f"{info['race']} {info['class']}"


def _pick_group_speaker(db, group_id):
    """A random bot (bot_guid, bot_name) of the group, or None."""
    if not group_id:
        return None
    cursor = db.cursor(dictionary=True)
    cursor.execute(
        "SELECT bot_guid, bot_name FROM llm_group_bot_traits "
        "WHERE group_id = %s",
        (group_id,),
    )
    rows = cursor.fetchall()
    cursor.close()
    return random.choice(rows) if rows else None


def process_group_discovery_event(db, client, config, event):
    """Handle a bot_group_discovery event: the real player
    discovered a new subzone while grouped with bots.

    Memory only, no chat line. Bots that were near the
    player at that moment (C++ nearby_bot_guids, within
    about 100 yards), when both they and the player are at
    least DiscoveryMinLevel, remember discovering the place
    together, with the zone and subzone descriptions as
    background. Capital cities and subzones without a
    description are skipped.
    """
    event_id = event['id']
    extra_data = parse_extra_data(
        event.get('extra_data'), event_id,
        'bot_group_discovery',
    ) or {}
    try:
        queue_discovery_memories(db, config, extra_data)
    except Exception:
        logger.error(
            "discovery memory failed event=%s", event_id,
            exc_info=True,
        )
    _mark_event(db, event_id, 'completed')
    return True


def queue_discovery_memories(db, config, extra_data) -> int:
    """Queue discovery memories; returns how many bots got
    one queued."""
    if not int(config.get('LLMChatter.Memory.Enable', 1)):
        return 0
    try:
        group_id = int(extra_data.get('group_id') or 0)
        zone_id = int(extra_data.get('zone_id') or 0)
        area_id = int(extra_data.get('area_id') or 0)
        player_level = int(extra_data.get('player_level') or 0)
        player_guid = int(extra_data.get('player_guid') or 0)
    except (TypeError, ValueError):
        return 0
    min_level = int(config.get(
        'LLMChatter.Memory.DiscoveryMinLevel', 15))
    if not group_id or not zone_id or not area_id:
        return 0
    if player_level < min_level or zone_id in CAPITAL_CITY_ZONES:
        return 0
    try:
        nearby = {
            int(g) for g in (extra_data.get('nearby_bot_guids') or [])
        }
    except (TypeError, ValueError):
        nearby = set()
    if not nearby:
        return 0
    subzone_lore = get_subzone_lore(zone_id, area_id)
    if not subzone_lore:
        return 0
    subzone = (
        get_subzone_name(zone_id, area_id)
        or extra_data.get('area_name') or 'a new place'
    )
    zone = get_zone_name(zone_id) or 'the region'
    player_name = extra_data.get('player_name') or 'the player'
    background = _place_background(
        zone_id, area_id, int(extra_data.get('map_id') or 0),
    )

    # Rolls first: no DB work unless a bot will remember.
    chance = int(config.get(
        'LLMChatter.Memory.DiscoveryGenerationChance', 60))
    chosen = [
        g for g in pick_event_bots(config, sorted(nearby))
        if random.random() * 100 < chance
    ]
    if not chosen:
        return 0
    cursor = db.cursor(dictionary=True)
    cursor.execute(
        "SELECT t.bot_guid, t.bot_name,"
        " c.class, c.race, c.gender, c.level"
        " FROM llm_group_bot_traits t"
        " JOIN characters c ON c.guid = t.bot_guid"
        " WHERE t.group_id = %s AND t.bot_guid IN ("
        + ','.join(['%s'] * len(chosen)) + ")",
        (group_id, *chosen),
    )
    # The worldserver already sends only bots of the minimum
    # level; an older payload may not.
    bots = [
        b for b in cursor.fetchall()
        if int(b.get('level') or 0) >= min_level
    ]
    cursor.close()
    if not bots:
        return 0
    # One per discovery, not per bot, against the session cap.
    if not claim_discovery(group_id, int(config.get(
            'LLMChatter.Memory.MaxDiscoveriesPerSession', 3))):
        return 0
    queued = 0
    for bot in bots:
        queue_memory(
            config, group_id, bot['bot_guid'], player_guid,
            memory_type='discovery',
            event_context=(
                f"{player_name} discovered {subzone} in {zone}, "
                f"and I was there with them"
            ),
            bot_name=bot['bot_name'],
            bot_class=get_class_name(bot['class']),
            bot_race=get_race_name(bot['race']),
            bot_gender=get_gender_label(bot.get('gender') or 0),
            player_name=player_name,
            background=background,
        )
        queued += 1
    return queued


def process_group_dungeon_entry_event(
    db, client, config, event
):
    """Handle a bot_group_dungeon_entry event.

    A bot in the group reacts in party chat when the
    real player enters a dungeon or raid instance.
    """
    extra_data = parse_extra_data(
        event.get('extra_data'), event['id'],
        'bot_group_dungeon_entry',
    )
    # C++ queues this on the player's entry and names no
    # speaker, so pick one of the group's bots.
    if extra_data and not extra_data.get('bot_guid'):
        speaker = _pick_group_speaker(
            db, int(extra_data.get('group_id', 0) or 0),
        )
        if speaker:
            extra_data['bot_guid'] = speaker['bot_guid']
            extra_data['bot_name'] = speaker['bot_name']
    return run_group_handler(
        db, client, config, event,
        pre_parsed_extra=extra_data,
        event_type_label='bot_group_dungeon_entry',
        extract_fields=lambda ed: {
            'dungeon_map_id': int(
                ed.get('map_id', 0)),
            'map_name': ed.get(
                'map_name', 'a dungeon'),
            'is_raid': bool(int(
                ed.get('is_raid', 0))),
        },
        build_prompt=lambda ctx: (
            build_dungeon_entry_prompt(
                ctx['db'], ctx['bot'],
                ctx['traits'],
                ctx['map_name'],
                ctx['is_raid'],
                ctx['dungeon_map_id'],
                ctx['mode'],
                chat_history=ctx['chat_hist'],
                speaker_talent_context=(
                    ctx['speaker_talent']),
                stored_tone=ctx['stored_tone'],
            )
        ),
        needs_reactor_from_db=True,
        delay_seconds=lambda ctx: random.randint(
            2, 4),
        inject_mood=False,
        post_success=_dungeon_entry_memory,
        label='reaction_dungeon_entry',
    )


def _dungeon_entry_memory(db, ctx, message):
    """Memory: the reacting bot remembers entering the
    instance, once per session (joining inside one may
    already have recorded it)."""
    config = ctx['config']
    map_id = int(ctx.get('dungeon_map_id') or 0)
    dungeon = get_dungeon_flavor(map_id)
    if not dungeon:
        return
    chance = int(config.get(
        'LLMChatter.Memory.DungeonGenerationChance', 60
    ))
    if random.random() * 100 >= chance:
        return
    if not claim_dungeon_memory(
            ctx['group_id'], ctx['bot_guid'], map_id):
        return
    queue_memory(
        config, ctx['group_id'], ctx['bot_guid'], 0,
        memory_type='dungeon',
        event_context=f"Entered {dungeon.split(':')[0]}",
        bot_name=ctx['bot_name'],
        bot_class=ctx['bot']['class'],
        bot_race=ctx['bot']['race'],
        bot_gender=ctx['bot'].get('gender', ''),
    )

def _wipe_post_success(db, ctx, message):
    """Memory: bot remembers the wipe."""
    config = ctx['config']
    group_id = ctx['group_id']
    bot_guid = ctx['bot_guid']
    bot_name = ctx['bot_name']
    killer_name = ctx['killer_name']
    wipe_chance = int(config.get(
        'LLMChatter.Memory'
        '.WipeGenerationChance', 80
    ))
    if random.random() * 100 < wipe_chance:
        context = "Total party wipe"
        if killer_name:
            context = (
                f"Wiped to {killer_name}"
            )
        queue_memory(
            config, group_id,
            bot_guid, 0,
            memory_type='wipe',
            event_context=context,
            bot_name=bot_name,
            bot_class=ctx['bot']['class'],
            bot_race=ctx['bot']['race'],
            bot_gender=ctx['bot'].get(
                'gender', ''
            ),
        )


def process_group_wipe_event(
    db, client, config, event
):
    """Handle a bot_group_wipe event.

    The designated bot reacts to a total party wipe
    in party chat.
    """
    return run_group_handler(
        db, client, config, event,
        event_type_label='bot_group_wipe',
        extract_fields=lambda ed: {
            'killer_name': ed.get(
                'killer_name', ''),
        },
        build_prompt=lambda ctx: (
            build_wipe_reaction_prompt(
                ctx['bot'], ctx['traits'],
                ctx['killer_name'],
                ctx['mode'],
                chat_history=ctx['chat_hist'],
                extra_data=ctx['extra_data'],
                speaker_talent_context=(
                    ctx['speaker_talent']),
                stored_tone=ctx['stored_tone'],
                map_id=ctx['map_id'],
                zone_id=ctx['zone_id'],
                area_id=ctx['area_id'],
            )
        ),
        needs_map_id=True,
        needs_reactor_from_db=True,
        delay_seconds=2,
        mood_key='wipe',
        label='reaction_wipe',
        post_success=_wipe_post_success,
    )

def process_group_corpse_run_event(
    db, client, config, event
):
    """Handle a bot_group_corpse_run event.

    A bot comments on a corpse run -- either
    their own or the real player's. Humorous,
    philosophical, or resigned depending on
    personality.
    """
    # Capture event-level map_id before pipeline
    evt_map_id = int(event.get('map_id') or 0)

    return run_group_handler(
        db, client, config, event,
        event_type_label='bot_group_corpse_run',
        extract_fields=lambda ed: {
            'zone_name': _resolve_zone_name(
                db, int(ed.get('group_id', 0)),
                ed.get('zone_name', '')),
            'dead_name': ed.get(
                'dead_name',
                ed.get('bot_name', 'someone')),
            'is_player_death': ed.get(
                'is_player_death', False),
            'evt_map_id': evt_map_id,
        },
        build_prompt=lambda ctx: (
            build_corpse_run_reaction_prompt(
                ctx['bot'], ctx['traits'],
                ctx['zone_name'],
                ctx['mode'],
                chat_history=ctx['chat_hist'],
                dead_name=ctx['dead_name'],
                is_player_death=(
                    ctx['is_player_death']),
                speaker_talent_context=(
                    ctx['speaker_talent']),
                stored_tone=ctx['stored_tone'],
                map_id=ctx['evt_map_id'],
                zone_id=ctx['zone_id'],
                area_id=ctx['area_id'],
            )
        ),
        needs_map_id=True,
        needs_reactor_from_db=True,
        delay_seconds=2,
        inject_mood=False,
        label='reaction_corpse_run',
    )

def process_group_low_health_event(
    db, client, config, event
):
    """Handle bot_group_low_health callout."""
    return run_group_handler(
        db, client, config, event,
        event_type_label='bot_group_low_health',
        extract_fields=lambda ed: {
            'target_name': ed.get(
                'target_name', ''),
        },
        build_prompt=lambda ctx: (
            build_low_health_callout_prompt(
                ctx['bot'], ctx['traits'],
                ctx['target_name'],
                ctx['mode'],
                chat_history=ctx['chat_hist'],
                extra_data=ctx['extra_data'],
                speaker_talent_context=(
                    ctx['speaker_talent']),
                stored_tone=ctx['stored_tone'],
            )
        ),
        needs_reactor_from_db=True,
        delay_seconds=1,
        max_tokens_override=60,
        inject_mood=False,
        label='reaction_low_health',
        bg_fallback_prompt=(
            build_bg_low_health_prompt),
    )

def process_group_oom_event(
    db, client, config, event
):
    """Handle bot_group_oom callout."""
    return run_group_handler(
        db, client, config, event,
        event_type_label='bot_group_oom',
        extract_fields=lambda ed: {
            'target_name': ed.get(
                'target_name', ''),
        },
        build_prompt=lambda ctx: (
            build_oom_callout_prompt(
                ctx['bot'], ctx['traits'],
                ctx['target_name'],
                ctx['mode'],
                chat_history=ctx['chat_hist'],
                extra_data=ctx['extra_data'],
                speaker_talent_context=(
                    ctx['speaker_talent']),
                stored_tone=ctx['stored_tone'],
            )
        ),
        needs_reactor_from_db=True,
        delay_seconds=1,
        max_tokens_override=60,
        inject_mood=False,
        label='reaction_oom',
        bg_fallback_prompt=build_bg_oom_prompt,
    )

def process_group_aggro_loss_event(
    db, client, config, event
):
    """Handle bot_group_aggro_loss callout."""
    return run_group_handler(
        db, client, config, event,
        event_type_label='bot_group_aggro_loss',
        extract_fields=lambda ed: {
            'target_name': ed.get(
                'target_name', ''),
            'aggro_target': ed.get(
                'aggro_target', 'someone'),
        },
        build_prompt=lambda ctx: (
            build_aggro_loss_callout_prompt(
                ctx['bot'], ctx['traits'],
                ctx['target_name'],
                ctx['aggro_target'],
                ctx['mode'],
                chat_history=ctx['chat_hist'],
                extra_data=ctx['extra_data'],
                speaker_talent_context=(
                    ctx['speaker_talent']),
                stored_tone=ctx['stored_tone'],
            )
        ),
        needs_reactor_from_db=True,
        delay_seconds=1,
        max_tokens_override=60,
        inject_mood=False,
        label='reaction_aggro_loss',
    )


def process_group_nearby_object_event(
    db, client, config, event
):
    """Handle bot_group_nearby_object event.

    Branches between a single-bot statement and a
    multi-bot conversation based on
    NearbyObject.ConversationChance.
    """
    # -- Try conversation path first --
    event_id = event['id']
    extra = parse_extra_data(
        event.get('extra_data'), event_id,
        'bot_group_nearby_object',
    )
    if not extra:
        _mark_event(db, event_id, 'skipped')
        return False

    bot_guid = int(extra.get('bot_guid', 0))
    bot_name = extra.get('bot_name', 'Unknown')
    group_id = int(extra.get('group_id', 0))
    objects = extra.get('objects', [])

    if not objects or not bot_guid:
        _mark_event(db, event_id, 'skipped')
        return False

    if should_defer_party_generation(
        db, config, group_id,
        policy='filler',
        reason='bot_group_nearby_object',
    ):
        defer_event_for_party_gate(
            db,
            config,
            event_id,
            'bot_group_nearby_object',
        )
        return False

    # Pre-resolve zone data for both paths
    zone_name = _resolve_zone_name(
        db, group_id,
        extra.get('zone_name', ''),
    )
    subzone_name = extra.get('subzone_name', '')
    in_city = extra.get('in_city', False)
    in_dungeon = extra.get('in_dungeon', False)

    zone_id, area_id, map_id = (
        get_group_location(db, group_id)
    )
    subzone_lore = get_subzone_lore(
        zone_id, area_id,
    )
    zf = get_zone_flavor(zone_id)
    resolved_subzone = (
        subzone_name
        or get_subzone_name(zone_id, area_id)
    )
    zone_meta = build_zone_metadata(
        zone_name, zf,
        resolved_subzone, subzone_lore,
    )

    conv_chance = int(config.get(
        'LLMChatter.NearbyObject'
        '.ConversationChance', 40,
    ))
    members = (
        get_group_members(db, group_id)
        if group_id else []
    )

    if (
        len(members) >= 2
        and random.randint(1, 100) <= conv_chance
    ):
        try:
            mode = get_chatter_mode(config)
            history = _get_recent_chat(
                db, group_id,
            )
            chat_hist = format_chat_history(
                history,
            )
            ok = _nearby_object_conversation(
                db, client, config, event_id,
                group_id, bot_guid, bot_name,
                members, objects,
                zone_name, subzone_name,
                in_city, in_dungeon,
                mode, chat_hist,
                subzone_lore=subzone_lore,
                zone_meta=zone_meta,
                map_id=map_id,
                zone_flavor=zf,
            )
            if ok:
                return True
            # Conversation failed — fall through
            # to statement path below
        except Exception:
            logger.error(
                "nearby_object conversation "
                "failed, falling through",
                exc_info=True,
            )

    # -- Fall through to statement via pipeline --
    def _extract(ed):
        return {
            'objects': ed.get('objects', []),
            'zone_name': zone_name,
            'subzone_name': subzone_name,
            'in_city': in_city,
            'in_dungeon': in_dungeon,
            'subzone_lore': subzone_lore,
            'zone_flavor': zf,
            'rich_zone_meta': zone_meta,
            'obj_map_id': map_id,
        }

    def _build(ctx):
        # Rebuild zone_meta in-place so the
        # pipeline passes it as metadata
        meta = ctx['zone_meta']
        rich = ctx['rich_zone_meta']
        meta.clear()
        meta.update(rich)

        prompt = (
            build_nearby_object_reaction_prompt(
                bot_name=ctx['bot_name'],
                class_name=ctx['bot']['class'],
                race_name=ctx['bot']['race'],
                traits=ctx['traits'],
                objects=ctx['objects'],
                zone_name=ctx['zone_name'],
                subzone_name=(
                    ctx['subzone_name']
                ),
                in_city=ctx['in_city'],
                in_dungeon=ctx['in_dungeon'],
                mode=ctx['mode'],
                chat_history=ctx['chat_hist'],
                config=ctx['config'],
                speaker_talent_context=(
                    ctx['speaker_talent']
                ),
                subzone_lore=(
                    ctx['subzone_lore']
                ),
                map_id=ctx['obj_map_id'],
                stored_tone=ctx['stored_tone'],
                zone_flavor=ctx['zone_flavor'],
            )
        )
        if ctx['speaker_talent']:
            meta['speaker_talent'] = (
                ctx['speaker_talent']
            )
        return prompt

    return run_group_handler(
        db, client, config, event,
        event_type_label=(
            'bot_group_nearby_object'
        ),
        extract_fields=_extract,
        build_prompt=_build,
        delay_seconds=3,
        label='reaction_nearby_obj',
        inject_mood=False,
        pre_parsed_extra=extra,
    )


def _nearby_object_conversation(
    db, client, config, event_id,
    group_id, bot_guid, bot_name,
    members, objects,
    zone_name, subzone_name,
    in_city, in_dungeon,
    mode, chat_hist,
    subzone_lore=None,
    zone_meta=None,
    map_id=0,
    zone_flavor=None,
):
    """Run a multi-bot conversation about nearby
    objects. Returns True on success."""

    # Pick 2 to min(4, num_members) random bots.
    # Ensure the triggering bot is included.
    num_pick = random.randint(
        2, min(len(members), 4)
    )
    other_names = [
        m for m in members if m != bot_name
    ]
    random.shuffle(other_names)
    picked = [bot_name] + other_names[
        :num_pick - 1
    ]
    random.shuffle(picked)

    # Gather traits and build bot dicts
    bots = []
    traits_map = {}
    bot_guids = {}
    for name in picked:
        # Look up guid + traits from the traits table
        cursor = db.cursor(dictionary=True)
        cursor.execute("""
            SELECT bot_guid, trait1, trait2, trait3,
                   tone, backstory
            FROM llm_group_bot_traits
            WHERE group_id = %s
                AND bot_name = %s
        """, (group_id, name))
        row = cursor.fetchone()
        if not row:
            continue
        guid = int(row['bot_guid'])
        bot_guids[name] = guid
        traits_map[name] = [
            row['trait1'], row['trait2'],
            row['trait3'],
        ]
        # Look up class/race/level from characters
        cursor.execute("""
            SELECT class, race, level, gender
            FROM characters
            WHERE guid = %s
        """, (guid,))
        char = cursor.fetchone()
        if not char:
            continue
        bots.append({
            'name': name,
            'guid': guid,
            'tone': row.get('tone'),
            'backstory': row.get('backstory'),
            'class': get_class_name(
                char['class']
            ),
            'race': get_race_name(char['race']),
            'level': char['level'],
            'gender': get_gender_label(char['gender']),
            'guild_name': get_character_guild_name(
                db, guid
            ),
        })

    if len(bots) < 2:
        # Not enough bots — fall back to skipped
        _mark_event(db, event_id, 'skipped')
        return False

    _gate_conversation_backstories(bots, config, mode)
    attach_speaker_gear(db, bots, config)

    bot_names = [b['name'] for b in bots]
    num_bots = len(bots)

    # Talent context for first/triggering bot
    speaker_talent = _maybe_talent_context(
        config, db, bot_guid,
        bots[0]['class'] if bots else '',
        bot_name,
    )
    prompt = build_nearby_object_conversation_prompt(
        bots=bots,
        traits_map=traits_map,
        objects=objects,
        zone_name=zone_name,
        subzone_name=subzone_name,
        in_city=in_city,
        in_dungeon=in_dungeon,
        mode=mode,
        chat_history=chat_hist,
        config=config,
        speaker_talent_context=speaker_talent,
        subzone_lore=subzone_lore,
        map_id=map_id,
        zone_flavor=zone_flavor,
    )
    prompt = with_party_genders(
        prompt, db, group_id, '',
    )

    # Scale tokens with number of bots
    max_tokens = int(config.get(
        'LLMChatter.MaxTokens', 350
    ))
    conv_tokens = min(
        max_tokens * (1 + num_bots), 1000
    )
    if speaker_talent:
        if zone_meta is None:
            zone_meta = {}
        zone_meta['speaker_talent'] = (
            speaker_talent
        )
    names_ctx = ','.join(bot_names)

    response = call_llm(
        client, prompt, config,
        max_tokens_override=conv_tokens,
        context=(
            f"nearby-obj-conv:{names_ctx}"
        ),
        label='group_nearby_obj',
        metadata=zone_meta,
    )
    if not response:
        _mark_event(db, event_id, 'skipped')
        return False

    messages = parse_conversation_response(
        response, bot_names
    )
    if not messages:
        _mark_event(db, event_id, 'skipped')
        return False


    # Insert messages with staggered delivery.
    strip_conversation_actions(
        messages, label='nearby_obj_conv'
    )
    cumulative_delay = 2.0
    prev_len = 0
    prepared = []
    for seq, msg in enumerate(messages):
        msg_text = msg['message']
        text = strip_speaker_prefix(
            msg_text, msg['name']
        )
        text = cleanup_message(
            text, action=msg.get('action')
        )
        if not text:
            continue
        text = shorten_chat_message(text)

        speaker_guid = bot_guids.get(
            msg['name']
        )
        if not speaker_guid:
            continue

        if seq > 0:
            # Ambient idle path — full delay
            # simulation (responsive=False)
            delay = calculate_dynamic_delay(
                len(text), config,
                prev_message_length=prev_len,
            )
            cumulative_delay += delay

        prepared.append(
            (seq, msg, speaker_guid, text, cumulative_delay)
        )
        prev_len = len(text)

    # One reservation for the whole exchange keeps its
    # lines in order and on distinct due times.
    slots = reserve_party_sequence(
        db, config, group_id,
        [line[4] for line in prepared],
        policy='filler', reason='bot_group_nearby_object',
    )
    for (seq, msg, speaker_guid, text, delay), slot in zip(
        prepared, slots
    ):
        insert_chat_message(
            db, speaker_guid, msg['name'],
            text, channel='party',
            delay_seconds=delay,
            event_id=event_id, sequence=seq,
            emote=msg.get('emote'),
            config=config,
            group_id=group_id,
            delivery_policy='filler',
            delivery_reason='bot_group_nearby_object',
            reserved_slot=slot,
        )

    _mark_event(db, event_id, 'completed')
    return True


def _bound_brief_player_conversation(
    messages, fallback_messages,
):
    """Bound every selected speaker without losing the conversation."""
    repaired_by_name = {
        message.get('name'): message
        for message in messages
    }
    bounded = []
    for fallback in fallback_messages:
        message = repaired_by_name.get(
            fallback.get('name'), fallback
        )
        text, emote = bound_brief_casual_response(
            str(message.get('message') or ''),
            message.get('emote'),
            str(fallback.get('message') or ''),
            fallback.get('emote'),
        )
        updated = dict(message)
        updated['message'] = text
        updated['emote'] = emote
        bounded.append(updated)
    return bounded


def _first_line_per_speaker(messages):
    """Keep each speaker's first parsed line, in order.

    The prompt asks every bot to speak exactly once; this enforces it
    on the parsed reply before any repair or bounding, so the line that
    survives is always the speaker's first one. Lines are dropped
    whole, never cut.
    """
    seen = set()
    kept = []
    for message in messages:
        name = message.get('name')
        if name in seen:
            continue
        seen.add(name)
        kept.append(message)
    if len(kept) < len(messages):
        logger.info(
            "player_msg_conv: dropped %d extra line(s) "
            "from repeated speakers",
            len(messages) - len(kept),
        )
    return kept


def _delivered_speech_key(text):
    """Normalised spoken text of a final, cleaned line.

    Compares what players will read: the leading *action* that
    delivery sends as a separate /e is ignored, as are case,
    punctuation and spacing. Returns '' when there is no speech.
    """
    spoken, _ = split_action_prefix(text or '')
    words = re.sub(r'[^\w\s]', '', (spoken or '').lower()).split()
    return ' '.join(words)


def execute_player_msg_conversation(
    db, client, config, event_id,
    group_id, addressed_bot, all_bots,
    player_name, player_message, mode,
    chat_hist, members,
    item_context="", link_context="",
    items_info=None,
    zone_id=0, area_id=0, map_id=0,
    brief_casual=False,
    bg_context=None,
):
    """Run a multi-bot conversation responding to
    a player's party chat message.

    Args:
        addressed_bot: dict with guid, name, class,
            race, level — the bot identified as
            primary responder
        all_bots: list of all bot rows from
            llm_group_bot_traits
        player_name: real player who spoke
        player_message: what the player said
        items_info: list of item detail dicts

    Returns True on success.
    """
    # Pick 2-3 bots total. Addressed bot is first.
    max_conv_bots = min(
        random.randint(2, 3), len(all_bots)
    )
    # Get other bots (not addressed)
    other_bots = [
        b for b in all_bots
        if b['bot_guid'] != addressed_bot['guid']
    ]
    random.shuffle(other_bots)
    extra_count = max_conv_bots - 1
    extra_rows = other_bots[:extra_count]

    if not addressed_bot.get('travel_context'):
        travel_state = addressed_bot.get(
            'travel_state') or build_travel_state_from_row(
                addressed_bot)
        addressed_bot['travel_state'] = travel_state
        addressed_bot['travel_mode'] = (
            travel_state.get('mode') or '')
        addressed_bot['travel_context'] = (
            format_travel_context(travel_state))

    # Build bot dicts and traits_map
    bots = [addressed_bot]
    traits_map = {
        addressed_bot['name']: [
            addressed_bot.get('trait1', ''),
            addressed_bot.get('trait2', ''),
            addressed_bot.get('trait3', ''),
        ]
    }
    bot_guids = {
        addressed_bot['name']:
            addressed_bot['guid']
    }

    for row in extra_rows:
        guid = int(row['bot_guid'])
        name = row['bot_name']
        traits_map[name] = [
            row.get('trait1', ''),
            row.get('trait2', ''),
            row.get('trait3', ''),
        ]
        bot_guids[name] = guid
        # Look up class/race/level
        cursor = db.cursor(dictionary=True)
        cursor.execute("""
            SELECT class, race, level, gender
            FROM characters
            WHERE guid = %s
        """, (guid,))
        char = cursor.fetchone()
        if not char:
            bot_guids.pop(name, None)
            traits_map.pop(name, None)
            continue
        travel_state = build_travel_state_from_row(row)
        travel_context = format_travel_context(
            travel_state)
        bots.append({
            'name': name,
            'guid': guid,
            'tone': row.get('tone'),
            'backstory': row.get('backstory'),
            'class': get_class_name(
                char['class']
            ),
            'race': get_race_name(char['race']),
            'level': char['level'],
            'gender': get_gender_label(char['gender']),
            'guild_name': get_character_guild_name(
                db, guid
            ),
            'travel_mode': travel_state.get('mode') or '',
            'travel_context': travel_context,
            'travel_state': travel_state,
        })

    if len(bots) < 2:
        return False

    _gate_conversation_backstories(
        bots, config, mode, skip=brief_casual,
    )
    attach_speaker_gear(db, bots, config)

    bot_names = [b['name'] for b in bots]
    num_bots = len(bots)

    # Build shared item context for all bots
    conv_item_context = ""
    if items_info:
        conv_item_context = format_item_context(
            items_info, bots[0]['class']
        )

    # Talent context for first bot only
    speaker_talent = _maybe_talent_context(
        config, db, addressed_bot['guid'],
        addressed_bot['class'],
        addressed_bot['name'],
    )
    # Talent context for the player (target)
    target_talent = None
    player_info = get_character_info_by_name(
        db, player_name,
    )
    if player_info:
        target_talent = _maybe_talent_context(
            config, db, player_info['guid'],
            get_class_name(player_info['class']),
            player_name, perspective='target',
        )
    prompt = build_player_msg_conversation_prompt(
        bots=bots,
        traits_map=traits_map,
        player_name=player_name,
        player_message=player_message,
        mode=mode,
        chat_history=chat_hist,
        members=members,
        item_context=conv_item_context,
        link_context=link_context,
        speaker_talent_context=speaker_talent,
        target_talent_context=target_talent,
        allow_action=not brief_casual,
        zone_id=zone_id,
        area_id=area_id,
        map_id=map_id,
        brief_casual=brief_casual,
        guild_notes=[
            note for note in (
                same_guild_note(
                    db, b['guid'],
                    player_info['guid'] if player_info else 0,
                    player_name, bot_name=b['name'],
                )
                for b in bots
            ) if note
        ],
        player_context=player_context_text(
            db, player_info['guid'] if player_info else 0,
            player_name, mode,
        ),
        bg_context=bg_context,
        thread_context=render_for_player_reply(group_id, db),
    )
    prompt = with_party_genders(
        prompt, db, group_id, '',
    )

    # Token budget: max_tokens * (1 + num_bots),
    # capped at 1000
    max_tokens = int(config.get(
        'LLMChatter.MaxTokens', 350
    ))
    conv_tokens = min(
        max_tokens * (1 + num_bots), 1000
    )

    _dflav_conv = get_dungeon_flavor(map_id)
    pmsg_meta = build_zone_metadata(
        zone_name=get_zone_name(zone_id) or '',
        zone_flavor=get_zone_flavor(zone_id) or '',
        subzone_name=(
            get_subzone_name(zone_id, area_id)
            or ''
        ),
        subzone_lore=(
            get_subzone_lore(zone_id, area_id)
            or ''
        ),
        dungeon_name=(
            _dflav_conv.split(':')[0].strip()
            if _dflav_conv else ''
        ),
        dungeon_flavor=_dflav_conv or '',
    )
    if speaker_talent:
        pmsg_meta['speaker_talent'] = (
            speaker_talent
        )
    if target_talent:
        pmsg_meta['target_talent'] = (
            target_talent
        )
    pmsg_meta.update(build_group_travel_metadata(bots))
    names_ctx = ','.join(bot_names)

    response = call_llm(
        client, prompt, config,
        max_tokens_override=conv_tokens,
        context=(
            f"pmsg-conv:{names_ctx}"
        ),
        label='group_player_msg_conv',
        metadata=pmsg_meta or None,
    )
    if not response:
        return False

    messages = _first_line_per_speaker(parse_conversation_response(
        response, bot_names,
        allow_emote_only=brief_casual,
    ))
    if not messages:
        return False
    brief_fallback_messages = messages
    if brief_casual and not all(
        brief_casual_response_fits(
            str(message.get('message') or ''),
            message.get('emote'),
        )
        for message in messages
    ):
        repair_meta = dict(pmsg_meta)
        repair_meta['brief_casual_repair'] = True
        response = call_llm(
            client,
            build_brief_casual_repair_prompt(prompt),
            config,
            max_tokens_override=conv_tokens,
            context=f"pmsg-conv-brief-repair:{names_ctx}",
            label='group_player_msg_conv',
            metadata=repair_meta,
        )
        messages = _first_line_per_speaker(parse_conversation_response(
            response or '',
            bot_names,
            allow_emote_only=True,
        ))
    if brief_casual:
        messages = _bound_brief_player_conversation(
            messages, brief_fallback_messages
        )
        # A line that runs over its band is kept whole, not cut, so only
        # an empty line (with no emote either) is unusable.
        if not all(
            str(message.get('message') or '').strip()
            or message.get('emote')
            for message in messages
        ):
            return False

    strip_conversation_actions(
        messages, label='player_msg_conv'
    )
    # Build the final lines first so a word-for-word copy of an
    # earlier line is judged on what players would actually read.
    # Copies are dropped whole; emote-only lines are never compared.
    prepared = []
    seen_speech = set()
    for msg in messages:
        text = strip_speaker_prefix(
            msg['message'], msg['name']
        )
        text = cleanup_message(
            text, action=msg.get('action')
        )
        emote = msg.get('emote')
        if not text and not emote:
            continue
        if text:
            text = shorten_chat_message(text)

        speaker_guid = bot_guids.get(
            msg['name']
        )
        if not speaker_guid:
            continue

        speech_key = _delivered_speech_key(text)
        if speech_key and speech_key in seen_speech:
            logger.info(
                "player_msg_conv: dropped copied line from %s",
                msg['name'],
            )
            continue
        if speech_key:
            seen_speech.add(speech_key)
        prepared.append((msg['name'], speaker_guid, text, emote))

    # A lone survivor is delivered as a single reply; nothing left
    # falls back to the single-bot path.
    if not prepared:
        return False

    # Insert messages with staggered delivery.
    # Player msg conversations use responsive
    # timing — player is actively waiting.
    cumulative_delay = 2.0
    for seq, (name, speaker_guid, text, emote) in enumerate(prepared):
        if seq > 0:
            # Skip prev_message_length — all msgs
            # were generated in one LLM call, no
            # "reading" time needed between speakers
            delay = calculate_dynamic_delay(
                len(text), config,
                responsive=True,
            )
            cumulative_delay += delay

        insert_chat_message(
            db, speaker_guid, name,
            text, channel='party',
            delay_seconds=cumulative_delay,
            event_id=event_id, sequence=seq,
            emote=emote,
            config=config,
            group_id=group_id,
            delivery_policy='responsive',
            delivery_reason='bot_group_player_msg',
        )

    return True


# ============================================================
# QUEST CONVERSATION HELPERS
# ============================================================

def _gate_conversation_backstories(bots, config, mode, skip=False):
    """Keep each speaker's backstory only when the roleplay-only
    Backstory.PartyReactionChance gate passes for that speaker."""
    for bot in bots:
        bot['backstory'] = (
            '' if skip else party_reaction_backstory(
                config, bot.get('backstory'), mode,
            )
        )


def _quest_conversation_pick_bots(
    db, group_id, reactor_name, members, config=None,
):
    """Pick 2-3 bots for a quest conversation.
    Reactor is always included. Returns
    (bots, traits_map, bot_guids) or None
    if fewer than 2 bots are available.
    """
    num_pick = random.randint(
        2, min(len(members), 3)
    )
    other_names = [
        m for m in members if m != reactor_name
    ]
    random.shuffle(other_names)
    picked = [reactor_name] + other_names[
        :num_pick - 1
    ]
    random.shuffle(picked)

    bots = []
    traits_map = {}
    bot_guids = {}
    for name in picked:
        cursor = db.cursor(dictionary=True)
        cursor.execute("""
            SELECT bot_guid, trait1, trait2, trait3,
                   tone, backstory
            FROM llm_group_bot_traits
            WHERE group_id = %s
                AND bot_name = %s
        """, (group_id, name))
        row = cursor.fetchone()
        if not row:
            continue
        guid = int(row['bot_guid'])
        bot_guids[name] = guid
        traits_map[name] = [
            row['trait1'], row['trait2'],
            row['trait3'],
        ]
        cursor.execute("""
            SELECT class, race, level, gender
            FROM characters
            WHERE guid = %s
        """, (guid,))
        char = cursor.fetchone()
        if not char:
            continue
        bots.append({
            'name': name,
            'guid': guid,
            'tone': row.get('tone'),
            'backstory': row.get('backstory'),
            'class': get_class_name(
                char['class']
            ),
            'race': get_race_name(char['race']),
            'level': char['level'],
            'gender': get_gender_label(char['gender']),
            'guild_name': get_character_guild_name(
                db, guid
            ),
        })

    if len(bots) < 2:
        return None

    _gate_conversation_backstories(
        bots, config, get_chatter_mode(config or {}),
    )
    attach_speaker_gear(db, bots, config)

    return bots, traits_map, bot_guids


def _quest_conversation_deliver(
    db, config, event_id, group_id,
    messages, bot_guids, reactor_guid,
):
    """Insert parsed conversation messages with
    staggered delays. Updates mood for first
    speaker only. Returns True on success.
    """
    strip_conversation_actions(
        messages, label='quest_conv'
    )
    cumulative_delay = 2.0
    prev_len = 0
    for seq, msg in enumerate(messages):
        msg_text = msg['message']
        text = strip_speaker_prefix(
            msg_text, msg['name']
        )
        text = cleanup_message(
            text, action=msg.get('action')
        )
        if not text:
            continue
        text = shorten_chat_message(text)

        speaker_guid = bot_guids.get(
            msg['name']
        )
        if not speaker_guid:
            continue

        if seq > 0:
            delay = calculate_dynamic_delay(
                len(text), config,
                prev_message_length=prev_len,
            )
            cumulative_delay += delay

        insert_chat_message(
            db, speaker_guid, msg['name'],
            text, channel='party',
            delay_seconds=cumulative_delay,
            event_id=event_id, sequence=seq,
            emote=msg.get('emote'),
            config=config,
            group_id=group_id,
            delivery_policy='contextual',
            delivery_reason='quest_conversation',
        )
        prev_len = len(text)

    _mark_event(db, event_id, 'completed')
    return True


def _quest_complete_conversation(
    db, client, config, event_id,
    group_id, reactor_name, reactor_guid,
    members, completer_name, quest_name,
    extra_data,
):
    """Run a multi-bot conversation about a quest
    completion. Returns True on success, False
    to fall back to statement path.
    """
    result = _quest_conversation_pick_bots(
        db, group_id, reactor_name, members, config,
    )
    if not result:
        return False
    bots, traits_map, bot_guids = result

    mode = get_chatter_mode(config)
    history = _get_recent_chat(db, group_id)
    chat_hist = format_chat_history(history)
    zone_id, area_id, _ = get_group_location(
        db, group_id
    )

    quest_id = int(
        extra_data.get('quest_id', 0)
    )
    turnin_npc = None
    if quest_id:
        turnin_npc = query_quest_turnin_npc(
            config, quest_id
        )

    quest_details, quest_objectives = _quest_prompt_texts(
        db, extra_data, completer_name,
    )

    msg_count = max(
        len(bots), random.randint(2, 3)
    )

    speaker_talent = _maybe_talent_context(
        config, db, reactor_guid,
        bots[0]['class'] if bots else '',
        reactor_name,
    )
    prompt = build_quest_complete_conversation_prompt(
        bots=bots,
        traits_map=traits_map,
        completer_name=completer_name,
        quest_name=quest_name,
        mode=mode,
        chat_history=chat_hist,
        turnin_npc=turnin_npc,
        quest_details=quest_details,
        quest_objectives=quest_objectives,
        msg_count=msg_count,
        speaker_talent_context=speaker_talent,
        zone_id=zone_id,
        area_id=area_id,
    )
    prompt = with_party_genders(
        prompt, db, group_id, '',
    )

    num_bots = len(bots)
    bot_names = [b['name'] for b in bots]
    max_tokens = int(config.get(
        'LLMChatter.MaxTokens', 350
    ))
    conv_tokens = min(
        max_tokens * (1 + num_bots), 1000
    )

    qc_meta = {}
    if speaker_talent:
        qc_meta['speaker_talent'] = (
            speaker_talent
        )
    names_ctx = ','.join(bot_names)

    response = call_llm(
        client, prompt, config,
        max_tokens_override=conv_tokens,
        context=(
            f"quest-complete-conv:{names_ctx}"
        ),
        label='group_quest_conv',
        metadata=qc_meta or None,
    )
    if not response:
        return False

    messages = parse_conversation_response(
        response, bot_names
    )
    if not messages:
        return False

    return _quest_conversation_deliver(
        db, config, event_id, group_id,
        messages, bot_guids, reactor_guid,
    )


def _quest_objectives_conversation(
    db, client, config, event_id,
    group_id, reactor_name, reactor_guid,
    members, completer_name, quest_name,
    extra_data,
):
    """Run a multi-bot conversation about quest
    objectives being completed. Returns True on
    success, False to fall back to statement path.
    """
    result = _quest_conversation_pick_bots(
        db, group_id, reactor_name, members, config,
    )
    if not result:
        return False
    bots, traits_map, bot_guids = result

    mode = get_chatter_mode(config)
    history = _get_recent_chat(db, group_id)
    chat_hist = format_chat_history(history)
    zone_id, area_id, _ = get_group_location(
        db, group_id
    )

    quest_details, quest_objectives = _quest_prompt_texts(
        db, extra_data, completer_name,
    )

    msg_count = max(
        len(bots), random.randint(2, 3)
    )

    speaker_talent = _maybe_talent_context(
        config, db, reactor_guid,
        bots[0]['class'] if bots else '',
        reactor_name,
    )
    prompt = (
        build_quest_objectives_conversation_prompt(
            bots=bots,
            traits_map=traits_map,
            quest_name=quest_name,
            completer_name=completer_name,
            mode=mode,
            chat_history=chat_hist,
            quest_details=quest_details,
            quest_objectives=quest_objectives,
            msg_count=msg_count,
            speaker_talent_context=speaker_talent,
            zone_id=zone_id,
            area_id=area_id,
        )
    )
    prompt = with_party_genders(
        prompt, db, group_id, '',
    )

    num_bots = len(bots)
    bot_names = [b['name'] for b in bots]
    max_tokens = int(config.get(
        'LLMChatter.MaxTokens', 350
    ))
    conv_tokens = min(
        max_tokens * (1 + num_bots), 1000
    )

    qo_meta = {}
    if speaker_talent:
        qo_meta['speaker_talent'] = (
            speaker_talent
        )
    names_ctx = ','.join(bot_names)

    response = call_llm(
        client, prompt, config,
        max_tokens_override=conv_tokens,
        context=(
            f"quest-obj-conv:{names_ctx}"
        ),
        label='group_quest_conv',
        metadata=qo_meta or None,
    )
    if not response:
        return False

    messages = parse_conversation_response(
        response, bot_names
    )
    if not messages:
        return False

    return _quest_conversation_deliver(
        db, config, event_id, group_id,
        messages, bot_guids, reactor_guid,
    )


def _quest_accept_conversation(
    db, client, config, event_id,
    group_id, reactor_name, reactor_guid,
    members, acceptor_name, quest_name,
    quest_level, zone_name, extra_data,
):
    """Run a multi-bot conversation about
    accepting a new quest. Returns True on
    success, False to fall back to statement path.
    """
    result = _quest_conversation_pick_bots(
        db, group_id, reactor_name, members, config,
    )
    if not result:
        return False
    bots, traits_map, bot_guids = result

    mode = get_chatter_mode(config)
    history = _get_recent_chat(db, group_id)
    chat_hist = format_chat_history(history)

    quest_details, quest_objectives = _quest_prompt_texts(
        db, extra_data, acceptor_name,
    )

    msg_count = max(
        len(bots), random.randint(2, 3)
    )

    speaker_talent = _maybe_talent_context(
        config, db, reactor_guid,
        bots[0]['class'] if bots else '',
        reactor_name,
    )
    zone_id, area_id, _ = get_group_location(
        db, group_id
    )
    prompt = build_quest_accept_conversation_prompt(
        bots=bots,
        traits_map=traits_map,
        acceptor_name=acceptor_name,
        quest_name=quest_name,
        quest_level=quest_level,
        zone_name=zone_name,
        mode=mode,
        chat_history=chat_hist,
        quest_details=quest_details,
        quest_objectives=quest_objectives,
        msg_count=msg_count,
        speaker_talent_context=speaker_talent,
        zone_id=zone_id,
        area_id=area_id,
    )
    prompt = with_party_genders(
        prompt, db, group_id, '',
    )

    num_bots = len(bots)
    bot_names = [b['name'] for b in bots]
    max_tokens = int(config.get(
        'LLMChatter.MaxTokens', 350
    ))
    conv_tokens = min(
        max_tokens * (1 + num_bots), 1000
    )

    qa_meta = {}
    if speaker_talent:
        qa_meta['speaker_talent'] = (
            speaker_talent
        )
    names_ctx = ','.join(bot_names)

    response = call_llm(
        client, prompt, config,
        max_tokens_override=conv_tokens,
        context=(
            f"quest-acc-conv:{names_ctx}"
        ),
        label='group_quest_conv',
        metadata=qa_meta or None,
    )
    if not response:
        return False

    messages = parse_conversation_response(
        response, bot_names
    )
    if not messages:
        return False

    return _quest_conversation_deliver(
        db, config, event_id, group_id,
        messages, bot_guids, reactor_guid,
    )

"""Bridge handler for screenshot vision observations.

Stage 2: receives structured vision description from the host-side
screenshot agent, wraps it in bot personality and zone context, and
generates a natural in-character party chat comment.

Supports both single-bot statements and multi-bot conversations
using the same RNG-gated pattern as nearby object events.
"""

import random

from chatter_db import (
    fail_event,
    get_group_location,
    insert_chat_message,
)
from chatter_party_gate import (
    defer_event_for_party_gate,
    reserve_party_sequence,
    should_defer_party_generation,
)
from chatter_group_state import (
    _get_recent_chat,
    format_chat_history,
    get_group_members,
    _mark_event,
)
from chatter_llm import call_llm
from chatter_shared import (
    append_conversation_json_instruction,
    build_anti_repetition_context,
    calculate_dynamic_delay,
    get_chatter_mode,
    get_class_name,
    get_gender_label,
    get_dungeon_flavor,
    get_race_name,
    get_subzone_lore,
    get_subzone_name,
    get_zone_flavor,
    get_zone_name,
    build_travel_metadata,
    format_travel_context,
    parse_conversation_response,
    parse_extra_data,
    run_single_reaction,
    append_json_instruction,
    strip_conversation_actions,
)
from chatter_guild_profile import get_character_guild_name
from chatter_member_gender import with_party_genders
from chatter_mode import (
    build_player_chat_guidance,
    build_player_prompt_header,
    is_roleplay,
)
from chatter_prompts import build_environmental_context_lines
from chatter_text import (
    cleanup_message,
    shorten_chat_message,
    strip_speaker_prefix,
)

# The vision description is raw scene data; without this the
# model tends to read it back like an inventory of objects.
from chatter_screenshot_context import SCENE_AS_BACKGROUND as _SCENE_AS_BACKGROUND

# Varied reaction styles to avoid samey comments
_REACTION_STYLES = [
    "Ask a question about what you see.",
    "Express a feeling the scene gives you.",
    "Compare it to somewhere else you've been.",
    "Point out one small detail others might miss.",
    "Wonder aloud about something in the scene.",
    "Say whether this place feels safe or dangerous.",
    "React with awe, unease, or curiosity.",
    "Make a practical observation about the terrain.",
    "Comment on the mood or atmosphere.",
    "Notice something beautiful or unsettling.",
]

_NORMAL_REACTION_STYLES = [
    "Point out one visible game-world detail.",
    "Ask a casual question about what is on screen.",
    "Make a practical gameplay observation.",
    "Give a brief opinion about the zone's visual design.",
    "Notice something useful, odd, or easy to miss.",
    "Make a dry or playful comment about the visible scene.",
]


def handle_screenshot_observation(db, client, config, event):
    """Generate a bot comment from a vision-analyzed
    screenshot. May trigger a multi-bot conversation."""
    event_id = event['id']
    extra = parse_extra_data(
        event.get('extra_data'),
        event_id,
        'bot_group_screenshot_observation',
    )
    if not extra:
        _mark_event(db, event_id, 'skipped')
        return False

    bot_guid      = int(extra.get('bot_guid') or 0)
    bot_name      = extra.get('bot_name', 'Bot')
    group_id      = int(extra.get('group_id') or 0)
    weather       = extra.get('weather', 'none')
    time_of_day   = extra.get('time_of_day', 'unknown')
    atmosphere    = extra.get('atmosphere', '')
    environment   = extra.get('environment', '')
    creatures     = extra.get('creatures', '')
    travel_state  = extra.get('travel_state')
    if not isinstance(travel_state, dict):
        travel_state = _get_bot_travel_state(
            db, group_id, bot_guid)
    travel_context = format_travel_context(
        travel_state)
    travel_meta = build_travel_metadata(
        travel_state,
        travel_context,
    )

    if should_defer_party_generation(
        db, config, group_id,
        policy='filler',
        reason='bot_group_screenshot_observation',
    ):
        defer_event_for_party_gate(
            db,
            config,
            event_id,
            'bot_group_screenshot_observation',
        )
        return False

    # -- Resolve zone, subzone, flavor --
    zone_name = 'the area'
    subzone_name = ''
    zone_flavor = ''
    map_id = event.get('map_id') or 0
    if group_id:
        zone_id, area_id, _ = get_group_location(
            db, group_id)
        if zone_id:
            resolved = get_zone_name(zone_id)
            if resolved:
                zone_name = resolved
            zone_flavor = get_zone_flavor(zone_id) or ''
            sz_name = get_subzone_name(zone_id, area_id)
            if sz_name:
                subzone_name = sz_name
            sz_lore = get_subzone_lore(zone_id, area_id)
            if sz_lore:
                zone_flavor = (
                    f"{zone_flavor}\nCurrent subzone: {sz_lore}"
                    if zone_flavor else sz_lore
                )
    dungeon_flav = get_dungeon_flavor(map_id)
    if dungeon_flav:
        zone_flavor = dungeon_flav

    # -- Build observation --
    observation_parts = []
    if environment:
        observation_parts.append(environment)
    if creatures:
        observation_parts.append(creatures)
    if atmosphere:
        observation_parts.append(atmosphere)

    if not observation_parts:
        _mark_event(db, event_id, 'skipped')
        return False

    observation = ' '.join(
        p if p.rstrip().endswith(('.', '!', '?')) else p + '.'
        for p in observation_parts
    )

    # -- Location context --
    if subzone_name:
        location_str = f"{zone_name} — {subzone_name}"
    else:
        location_str = zone_name
    context_parts = [f"Location: {location_str}"]
    if weather and weather != 'none':
        context_parts.append(f"Weather: {weather}")
    # The sky in the screenshot is what the player actually
    # sees, so it replaces the clock-based time line.
    seen_time = str(time_of_day or '').strip().lower()
    has_seen_time = seen_time in ('dawn', 'day', 'dusk', 'night')
    if has_seen_time:
        context_parts.append(f"Time of day: {seen_time}")
    if is_roleplay(get_chatter_mode(config)):
        context_parts.extend(
            line for line in build_environmental_context_lines()
            if not (has_seen_time
                    and line.startswith('Time of day:'))
        )
    context_str = ', '.join(context_parts)

    # -- Recent chat + anti-repetition --
    history = _get_recent_chat(db, group_id)
    chat_block = format_chat_history(history)
    recent_bot_msgs = [
        m['message'] for m in history
        if m.get('is_bot')
    ]
    anti_rep = build_anti_repetition_context(
        recent_bot_msgs)

    # -- Decide: conversation or single statement? --
    members = get_group_members(db, group_id)
    conv_chance = int(config.get(
        'LLMChatter.Screenshot.ConversationChance',
        40,
    ))
    do_conversation = (
        len(members) >= 2
        and random.randint(1, 100) <= conv_chance
    )

    if do_conversation:
        try:
            return _screenshot_conversation(
                db, client, config, event_id,
                group_id, bot_guid, bot_name,
                members, observation, context_str,
                zone_flavor, chat_block, anti_rep,
                travel_context, travel_meta,
            )
        except Exception:
            fail_event(
                db, event_id,
                'bot_group_screenshot_observation',
                'conversation handler error',
            )
            return False

    return _screenshot_single(
        db, client, config, event_id,
        group_id, bot_guid, bot_name,
        observation, context_str, zone_flavor,
        chat_block, anti_rep, travel_context,
        travel_meta,
    )


def _build_location_block(
    bot_name, context_str, zone_flavor,
):
    """Build the location/flavor header for prompts."""
    block = (
        f"You are {bot_name}, travelling through "
        f"{context_str} with your group.\n")
    if zone_flavor:
        block += f"About this place: {zone_flavor}\n"
    return block


def _get_bot_identity(
    db, bot_guid, bot_name, mode='roleplay'
):
    """Fetch race/class for a bot and build identity."""
    cursor = db.cursor(dictionary=True)
    cursor.execute("""
        SELECT class, race, gender, level FROM characters
        WHERE guid = %s
    """, (bot_guid,))
    row = cursor.fetchone()
    cursor.close()
    if row:
        return build_player_prompt_header(
            bot_name,
            get_race_name(row['race']),
            get_class_name(row['class']),
            row.get('level'),
            get_gender_label(row['gender']),
            mode,
            channel='party',
            guild_name=get_character_guild_name(db, bot_guid),
        )
    return f"You are {bot_name}."


def _get_bot_travel_state(db, group_id, bot_guid):
    """Fetch persisted travel state for old screenshot
    events that predate embedded travel_state."""
    if not group_id or not bot_guid:
        return None
    cursor = db.cursor(dictionary=True)
    cursor.execute("""
        SELECT travel_mode, travel_context,
               is_mounted, is_flying,
               is_taxi_flying, is_on_transport,
               mount_display_id, transport_name
        FROM llm_group_bot_traits
        WHERE group_id = %s AND bot_guid = %s
        LIMIT 1
    """, (group_id, bot_guid))
    row = cursor.fetchone()
    cursor.close()
    if not row or not row.get('travel_mode'):
        return None
    return {
        'mode': row.get('travel_mode') or '',
        'context': row.get('travel_context') or '',
        'mounted': bool(row.get('is_mounted')),
        'flying': bool(row.get('is_flying')),
        'taxi_flight': bool(row.get('is_taxi_flying')),
        'on_transport': bool(row.get('is_on_transport')),
        'mount_display_id': int(
            row.get('mount_display_id') or 0),
        'transport_name': row.get('transport_name') or '',
    }


def _screenshot_single(
    db, client, config, event_id,
    group_id, bot_guid, bot_name,
    observation, context_str, zone_flavor,
    chat_block, anti_rep, travel_context='',
    travel_meta=None,
):
    """Single-bot statement about the screenshot."""
    mode = get_chatter_mode(config)
    roleplay = is_roleplay(mode)
    style = random.choice(
        _REACTION_STYLES
        if roleplay else _NORMAL_REACTION_STYLES
    )
    identity = _get_bot_identity(
        db, bot_guid, bot_name, mode
    )

    # Fetch personality traits
    cursor = db.cursor(dictionary=True)
    cursor.execute("""
        SELECT trait1, trait2, trait3, tone
        FROM llm_group_bot_traits
        WHERE group_id = %s AND bot_name = %s
    """, (group_id, bot_name))
    traits_row = cursor.fetchone()
    cursor.close()
    traits = ''
    if traits_row:
        t = [traits_row[k] for k in
             ('trait1', 'trait2', 'trait3') if traits_row[k]]
        if t:
            traits = f"Your personality: {', '.join(t)}\n"
    tone = ''
    if traits_row and traits_row.get('tone'):
        tone = f"Your tone: {traits_row['tone']}\n"

    location_block = _build_location_block(
        bot_name, context_str, zone_flavor)

    prompt = f"{identity}\n{traits}{tone}"
    if roleplay:
        prompt += f"Travelling through {context_str} with your group.\n"
        if zone_flavor:
            prompt += f"About this place: {zone_flavor}\n"
        prompt += "\nYou look around and notice:\n"
    else:
        prompt += (
            f"Your character is in {context_str}. The following is a "
            "description of what is visible in the game screenshot. You "
            "may comment on visible game-world or UI details when they are "
            "actually provided; do not invent any.\n\nVisible screenshot:\n"
        )
    prompt += (
        f"{observation}\n\n"
        f"{_SCENE_AS_BACKGROUND}\n"
        f"Style: {style}\n"
        "One or two sentences, 80-150 characters.\n\n"
        "DO NOT:\n"
        "- Narrate or describe actions "
        "(no *looks around*)\n"
        "- Mention any people, players, or "
        "humanoid NPCs\n"
        "- Recite lore or history unless it comes "
        "naturally\n"
        "Speak naturally and briefly.\n"
    )
    if roleplay:
        prompt += (
            "Do not comment on UI, health bars, or game mechanics. You are "
            "physically in the scene; respond as if really there.\n"
        )
    if chat_block:
        prompt += chat_block + '\n'
    if anti_rep:
        prompt += anti_rep + '\n'
    if travel_context:
        if roleplay:
            prompt += travel_context + '\n'
        else:
            prompt += (
                "Character gameplay travel state: "
                + travel_context + '\n'
            )
    prompt = append_json_instruction(
        prompt, allow_action=roleplay)
    prompt = with_party_genders(
        prompt, db, group_id, bot_name,
    )

    result = run_single_reaction(
        db, client, config,
        prompt=prompt,
        speaker_name=bot_name,
        bot_guid=bot_guid,
        channel='party',
        delay_seconds=2,
        event_id=event_id,
        allow_emote_fallback=False,
        context=(
            f"screenshot:#{event_id}:{bot_name}"
        ),
        label='screenshot_vision',
        max_tokens_override=120,
        metadata=travel_meta,
        group_id=group_id,
        delivery_policy='filler',
        delivery_reason='bot_group_screenshot_observation',
    )
    if not result['ok']:
        _mark_event(db, event_id, 'skipped')
        return False

    _mark_event(db, event_id, 'completed')
    return True


def _screenshot_conversation(
    db, client, config, event_id,
    group_id, bot_guid, bot_name,
    members, observation, context_str,
    zone_flavor, chat_block, anti_rep,
    travel_context='', travel_meta=None,
):
    """Multi-bot conversation about the screenshot.
    Follows the same pattern as nearby object
    conversations."""

    mode = get_chatter_mode(config)
    roleplay = is_roleplay(mode)

    # Pick 2-3 random bots, ensure triggering bot
    # is included
    num_pick = random.randint(2, min(len(members), 3))
    other_names = [m for m in members if m != bot_name]
    random.shuffle(other_names)
    picked = [bot_name] + other_names[:num_pick - 1]
    random.shuffle(picked)

    # Gather traits and character info
    bots = []
    bot_guids = {}
    traits_map = {}
    tone_map = {}
    for name in picked:
        cursor = db.cursor(dictionary=True)
        cursor.execute("""
            SELECT bot_guid, trait1, trait2, trait3,
                   tone
            FROM llm_group_bot_traits
            WHERE group_id = %s AND bot_name = %s
        """, (group_id, name))
        row = cursor.fetchone()
        cursor.close()
        if not row:
            continue
        guid = int(row['bot_guid'])
        bot_guids[name] = guid
        traits_map[name] = [
            row['trait1'], row['trait2'], row['trait3'],
        ]
        tone_map[name] = row.get('tone') or ''
        cursor = db.cursor(dictionary=True)
        cursor.execute("""
            SELECT class, race, level, gender
            FROM characters WHERE guid = %s
        """, (guid,))
        char = cursor.fetchone()
        cursor.close()
        if not char:
            continue
        bots.append({
            'name': name,
            'class': get_class_name(char['class']),
            'race': get_race_name(char['race']),
            'level': char['level'],
            'gender': get_gender_label(char['gender']),
            'guild_name': get_character_guild_name(db, guid),
        })

    if len(bots) < 2:
        _mark_event(db, event_id, 'skipped')
        return False

    bot_names = [b['name'] for b in bots]

    # Build bot identity descriptions
    bot_lines = []
    for b in bots:
        traits = traits_map.get(b['name'], [])
        trait_str = ', '.join(
            t for t in traits if t) or 'adventurous'
        gender_prefix = (
            f"{b['gender']} " if b.get('gender') else ''
        )
        guild_part = (
            f" of the guild \"{b['guild_name']}\""
            if b.get('guild_name') else ''
        )
        bot_lines.append(
            f"- {b['name']}: {gender_prefix}"
            f"{b['race']} {b['class']}{guild_part}, "
            f"personality: {trait_str}"
            + (
                f", tone: {tone_map.get(b['name'], '')}"
                if tone_map.get(b['name'], '')
                else ""
            ))
    bot_block = '\n'.join(bot_lines)

    # Build conversation prompt
    location_block = _build_location_block(
        bot_names[0], context_str, zone_flavor)

    if roleplay:
        prompt = (
            f"{build_player_chat_guidance(mode, 'party')}\n"
            f"The following party members are travelling through "
            f"{context_str}:\n{bot_block}\n\n"
        )
    else:
        prompt = (
            f"{build_player_chat_guidance(mode, 'party')}\n"
            f"These players' characters are in {context_str}:\n"
            f"{bot_block}\n\n"
        )
    if roleplay and zone_flavor:
        prompt += f"About this place: {zone_flavor}\n\n"
    if roleplay:
        prompt += f"Around them:\n{observation}\n\n"
    else:
        prompt += f"The game screenshot shows:\n{observation}\n\n"
    prompt += (
        "Write a short conversation (2-4 lines) where "
        "the party members chat as they take in the "
        "place. Each speaker should respond differently "
        "based on their personality and background.\n"
        f"{_SCENE_AS_BACKGROUND}\n\n"
        "Rules:\n"
        "- Each line: 40-80 characters\n"
        "- No narrator actions (no *looks around*)\n"
        "- No mentions of people, players, or "
        "humanoid NPCs\n"
        "- Do not invent landmarks that are not described\n"
        "- Each bot speaks once, naturally\n"
    )
    if chat_block:
        prompt += chat_block + '\n'
    if anti_rep:
        prompt += anti_rep + '\n'
    if travel_context:
        if roleplay:
            prompt += travel_context + '\n'
        else:
            prompt += (
                "Character gameplay travel state: "
                + travel_context + '\n'
            )

    num_bots = len(bots)

    # JSON format for conversation
    prompt = append_conversation_json_instruction(
        prompt, bot_names, num_bots,
        allow_action=roleplay,
    )
    prompt = with_party_genders(
        prompt, db, group_id, '',
    )

    max_tokens = min(80 * num_bots, 400)

    response = call_llm(
        client, prompt, config,
        max_tokens_override=max_tokens,
        context=f"screenshot-conv:{','.join(bot_names)}",
        label='screenshot_vision',
        metadata=travel_meta,
    )
    if not response:
        _mark_event(db, event_id, 'skipped')
        return False

    messages = parse_conversation_response(
        response, bot_names)
    if not messages:
        _mark_event(db, event_id, 'skipped')
        return False

    strip_conversation_actions(
        messages, label='screenshot_conv'
    )

    # Deliver with staggered delays
    cumulative_delay = 2.0
    prev_len = 0
    prepared = []
    for seq, msg in enumerate(messages):
        text = strip_speaker_prefix(
            msg['message'], msg['name'])
        text = cleanup_message(
            text, action=msg.get('action')
        )
        if not text:
            continue
        text = shorten_chat_message(text)

        speaker_guid = bot_guids.get(msg['name'])
        if not speaker_guid:
            continue

        if seq > 0:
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
        policy='filler',
        reason='bot_group_screenshot_observation',
    )
    for (seq, msg, speaker_guid, text, delay), slot in zip(
        prepared, slots
    ):
        insert_chat_message(
            db,
            bot_guid=speaker_guid,
            bot_name=msg['name'],
            message=text,
            channel='party',
            delay_seconds=delay,
            event_id=event_id,
            sequence=seq,
            config=config,
            group_id=group_id,
            delivery_policy='filler',
            delivery_reason='bot_group_screenshot_observation',
            reserved_slot=slot,
        )

    _mark_event(db, event_id, 'completed')
    return True

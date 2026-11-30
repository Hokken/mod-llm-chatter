#!/usr/bin/env python3
"""Guild world events: meet greeting and its held Guild follow-up, the
General join announcement and NPC encounters, plus the C++ and SQL
wiring.

Run directly from the module root:
  python tools/tests/test_guild_world_events.py
"""

import importlib
import json
import re
import sys
import types
from pathlib import Path
from unittest.mock import patch


def _ensure_module(name: str) -> types.ModuleType:
    module = sys.modules.get(name)
    if module is None:
        module = types.ModuleType(name)
        sys.modules[name] = module
    return module


def _install_non_strict_stubs() -> None:
    for module_name in ("anthropic", "openai"):
        try:
            importlib.import_module(module_name)
        except ModuleNotFoundError:
            module = _ensure_module(module_name)
            class_name = (
                "Anthropic" if module_name == "anthropic" else "OpenAI"
            )
            setattr(module, class_name, type(class_name, (), {}))
    try:
        importlib.import_module("mysql.connector")
    except ModuleNotFoundError:
        mysql_module = _ensure_module("mysql")
        connector_module = _ensure_module("mysql.connector")
        setattr(mysql_module, "connector", connector_module)


TOOLS_DIR = Path(__file__).resolve().parents[1]
MODULE_DIR = TOOLS_DIR.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
_install_non_strict_stubs()

import chatter_guild_event_common as common  # noqa: E402
import chatter_guild_world_events as world  # noqa: E402
from chatter_event_registry import EVENT_REGISTRY  # noqa: E402

NEW_EVENTS = (
    'guild_meet_greeting', 'guild_join_zone_announce', 'guild_npc_encounter',
)
MOOD_WORDS = ('glad', 'warm', 'happily', 'proud', 'cheerful',
              'enthusiastic', 'boast')
SPEAKER = {
    'race': 'Orc', 'class': 'Warrior', 'gender': 'male', 'level': 40,
    'traits': ['blunt'], 'tone': 'cold and curt', 'backstory': '',
}
RP = {'LLMChatter.ChatterMode': 'roleplay'}


def _event(event_type, extra):
    return {'id': 42, 'event_type': event_type,
            'extra_data': json.dumps(extra)}


def _guild_extra(**fields):
    base = {
        'guild_id': 3, 'guild_name': 'Iron Wolves', 'team': 'Horde',
        'bot_guid': 10, 'bot_name': 'Grom', 'bot_race': 'Orc',
        'bot_class': 'Warrior', 'bot_gender': 'male', 'bot_level': 40,
        'zone_id': 17,
    }
    base.update(fields)
    return base


def _meet_extra(**fields):
    return _guild_extra(player_guid=77, player_name='Vlad',
                        player_race='Troll', player_class='Mage',
                        player_gender='male', player_level=38,
                        area_id=380, **fields)


def _text(prompt) -> str:
    return getattr(prompt, 'user_prompt', prompt)


def _assert_no_mood(text: str):
    lowered = text.lower().replace('from warm to dry', '')
    for word in MOOD_WORDS:
        assert word not in lowered, word


class _Capture:
    def __init__(self):
        self.inserted = []
        self.marked = []
        self.prompts = []
        self.prepared = []
        self.held = []

    def prepare(self, db, client, config, participants, prepared=None,
                channel='guild'):
        self.prepared.append((channel, [p['name'] for p in participants]))
        return [dict(p, speaker=dict(p['speaker'])) for p in participants]

    def insert(self, db, **kwargs):
        self.inserted.append(kwargs)
        return len(self.inserted)

    def mark(self, db, event_id, status):
        self.marked.append(status)

    def hold(self, db, follow_up_id, greeting_id, config=None):
        self.held.append((follow_up_id, greeting_id))
        return 'pending'


def _patches(capture, messages):
    def single(client, config, prompt, name, *args, **kwargs):
        capture.prompts.append(_text(prompt))
        return [{'name': name, 'message': messages[len(capture.prompts) - 1]}]

    return [
        patch.object(world, '_query_speaker', return_value=dict(SPEAKER)),
        patch.object(world, 'prepare_guild_speakers',
                     side_effect=capture.prepare),
        patch.object(world, 'insert_chat_message', side_effect=capture.insert),
        patch.object(common, 'insert_chat_message', side_effect=capture.insert),
        patch.object(world, '_mark_event', side_effect=capture.mark),
        patch.object(world, 'run_single_prompt', side_effect=single),
        patch.object(common, 'run_single_prompt', side_effect=single),
        patch.object(world, 'settle_follow_up', side_effect=capture.hold),
        patch.object(world, 'get_guild_profile', return_value={}),
        patch.object(world, 'get_character_guild_name',
                     return_value='Ember Court'),
        patch.object(world, 'player_character_lines', return_value=[]),
        patch.object(world, '_reserve_zone_delivery_window',
                     return_value=0.0),
        patch.object(common, 'calculate_dynamic_delay', return_value=5.0),
    ]


def _run(handler, event, capture, messages, config=RP):
    patches = _patches(capture, messages)
    for item in patches:
        item.start()
    try:
        return handler(None, None, config, event)
    finally:
        for item in reversed(patches):
            item.stop()


def _src(name: str) -> str:
    return (MODULE_DIR / 'src' / name).read_text(encoding='utf-8')


def _function_body(source, signature):
    start = source.index(signature)
    brace = source.index('{', start)
    depth = 0
    for index in range(brace, len(source)):
        if source[index] == '{':
            depth += 1
        elif source[index] == '}':
            depth -= 1
            if depth == 0:
                return source[brace:index]
    raise AssertionError(signature)


# -- Registry --------------------------------------------------------------

def test_registry_routes_new_events():
    for event_type in NEW_EVENTS:
        spec = EVENT_REGISTRY[event_type]
        assert spec.handler_module == 'chatter_guild_world_events'
        assert spec.producer == 'LLMChatterGuildWorld.cpp'
        assert hasattr(world, spec.handler_func), spec.handler_func
    assert 'bot_group_pvp_kill' not in EVENT_REGISTRY
    for event_type in ('guild_pvp_kill', 'guild_pvp_death',
                       'zone_pvp_death'):
        spec = EVENT_REGISTRY.get(event_type)
        assert spec is None or (
            spec.handler_module != 'chatter_guild_world_events'
        ), event_type


# -- Meet greeting -----------------------------------------------------------

def test_meet_greeting_says_hello_to_the_player():
    capture = _Capture()
    ok = _run(world.process_guild_meet_greeting_event,
              _event('guild_meet_greeting', _meet_extra()), capture,
              ['Vlad. Mind the raptors.'],
              config=dict(RP, **{
                  'LLMChatter.GuildChatter.MeetGreeting.GuildPostChance':
                  '0'}))
    assert ok and capture.marked == ['completed']
    assert len(capture.inserted) == 1 and not capture.held
    row = capture.inserted[0]
    assert row['channel'] == 'say' and row['emote'] == 'hello'
    assert row['player_guid'] == 77 and row['addressee_player_guid'] == 77
    assert row['owner_subsystem'] == 'guild'
    assert capture.prepared == [('guild', ['Grom'])]


def test_meet_greeting_prompt_lets_a_cold_persona_be_cold():
    capture = _Capture()
    _run(world.process_guild_meet_greeting_event,
         _event('guild_meet_greeting', _meet_extra()), capture,
         ['Vlad.'],
         config=dict(RP, **{
             'LLMChatter.GuildChatter.MeetGreeting.GuildPostChance': '0'}))
    prompt = capture.prompts[0]
    assert 'Grom speaking tone: cold and curt.' in prompt
    assert ('React to meeting Vlad the way Grom naturally would, given '
            'their personality and tone.') in prompt
    assert 'a dry remark' in prompt
    _assert_no_mood(prompt)


def test_meet_follow_up_is_held_until_the_greeting_is_spoken():
    capture = _Capture()
    ok = _run(world.process_guild_meet_greeting_event,
              _event('guild_meet_greeting', _meet_extra()), capture,
              ['Vlad. Mind the raptors.', 'Ran into Vlad at the Crossroads.'],
              config=dict(RP, **{
                  'LLMChatter.GuildChatter.MeetGreeting.GuildPostChance':
                  '100'}))
    assert ok
    say, post = capture.inserted
    assert say['channel'] == 'say'
    assert post['channel'] == 'guild' and post['sequence'] == 1
    assert post['owner_subsystem'] == 'guild'
    assert post['delivery_policy'] == 'filler'
    # Inserted already held: never deliverable before it is settled.
    assert post['held'] is True
    assert capture.held == [(2, 1)]
    guild_prompt = capture.prompts[1]
    assert 'The Crossroads in The Barrens' in guild_prompt
    assert '"Vlad. Mind the raptors."' in guild_prompt
    # Only who met whom and where is known: no guessing the activity.
    assert 'might be up to' not in guild_prompt
    assert 'do not guess what Vlad is doing there' in guild_prompt
    assert 'React the way Grom naturally would' in guild_prompt
    _assert_no_mood(guild_prompt)


def test_meet_follow_up_skipped_during_player_conversation():
    capture = _Capture()
    _run(world.process_guild_meet_greeting_event,
         _event('guild_meet_greeting',
                _meet_extra(guild_post_allowed=False)),
         capture, ['Vlad.'],
         config=dict(RP, **{
             'LLMChatter.GuildChatter.MeetGreeting.GuildPostChance': '100'}))
    assert [row['channel'] for row in capture.inserted] == ['say']
    assert not capture.held


class _FakeCursor:
    def __init__(self, db):
        self.db = db

    def execute(self, sql, params=()):
        self.db.statements.append((" ".join(sql.split()), params))

    def fetchone(self):
        return self.db.greeting_row


class _FakeDb:
    def __init__(self, greeting_row):
        self.greeting_row = greeting_row
        self.statements = []

    def cursor(self):
        return _FakeCursor(self)

    def commit(self):
        pass


def test_settle_follow_up_releases_or_cancels_by_greeting_state():
    db = _FakeDb((0, None, None))
    assert world.settle_follow_up(db, 9, 8) == 'pending'
    # Pending: only the greeting state is read; the row stays held.
    assert len(db.statements) == 1
    assert db.statements[0][0].startswith('SELECT delivered')

    db = _FakeDb((1, None, None))
    assert world.settle_follow_up(db, 9, 8) == 'pending'

    db = _FakeDb((1, '2026-10-02 10:00:00', None))
    assert world.settle_follow_up(db, 9, 8) == 'spoken'
    release, params = db.statements[-1]
    assert 'SET deliver_at = DATE_ADD(NOW()' in release
    assert 'deliver_at IS NULL' in release
    assert 8 <= params[0] <= 15 and params[1] == 9

    db = _FakeDb((1, '2026-10-02 10:00:00', 'meet_out_of_range'))
    assert world.settle_follow_up(db, 9, 8) == 'dropped'
    cancel, params = db.statements[-1]
    assert 'SET delivered = 1' in cancel and 'deliver_at IS NULL' in cancel
    assert params == ('meet_greeting_not_delivered', 9)


def test_follow_up_stays_held_when_settling_fails():
    # The settle step fails after the insert: the row must not be
    # deliverable on its own, so the C++ settle/sweep can still cancel it.
    capture = _Capture()

    def boom(*args, **kwargs):
        raise RuntimeError('db gone')

    patches = _patches(capture, ['Vlad.', 'Ran into Vlad.'])
    for item in patches:
        item.start()
    try:
        with patch.object(world, 'settle_follow_up', side_effect=boom),                 patch.object(world.logger, 'exception'):
            world.process_guild_meet_greeting_event(
                None, None,
                dict(RP, **{'LLMChatter.GuildChatter.MeetGreeting.'
                            'GuildPostChance': '100'}),
                _event('guild_meet_greeting', _meet_extra()))
    finally:
        for item in reversed(patches):
            item.stop()
    post = [row for row in capture.inserted if row['channel'] == 'guild']
    assert len(post) == 1 and post[0]['held'] is True


def test_insert_chat_message_can_store_a_held_row():
    import chatter_db

    class Cursor:
        def __init__(self):
            self.calls = []
            self.lastrowid = 7

        def execute(self, sql, params=()):
            self.calls.append((" ".join(sql.split()), params))

    class Db:
        def __init__(self):
            self.cur = Cursor()

        def cursor(self, *args, **kwargs):
            return self.cur

        def commit(self):
            pass

    for held in (True, False):
        db = Db()
        chatter_db.insert_chat_message(
            db, 1, 'Grom', 'Ran into Vlad.', channel='guild',
            delay_seconds=15, held=held)
        sql, params = db.cur.calls[-1]
        assert 'CASE WHEN %s THEN NULL' in sql
        # The flag comes first, then the reserved epoch (bound
        # twice, unset here), then the delay.
        assert params[12] == (1 if held else 0)
        assert params[13] is None and params[14] is None
        assert params[15] == 15


def test_cpp_meet_greeting_is_rechecked_at_delivery():
    world_src = _src('LLMChatterGuildWorld.cpp')
    check = _function_body(
        world_src, 'char const* CheckMeetGreetingDelivery(')
    for needle in ('bot->GetMap() != player->GetMap()',
                   'IsWithinDistInMap(player, radius)',
                   '_guildMeetGreetingRadius',
                   'player->CanSeeOrDetect(bot)',
                   'player->IsWithinLOSInMap(bot)',
                   '"meet_out_of_range"', '"meet_player_gone"'):
        assert needle in check, needle

    delivery = _src('LLMChatterDelivery.cpp')
    body = _function_body(delivery, 'void DeliverPendingMessagesImpl(')
    gate = body.index(
        'CheckMeetGreetingDelivery(bot, playerGuid, meetGuildId)')
    assert gate < body.index('ai->Say(processedMessage)')
    drop = body[gate:gate + 700]
    defer = drop.index('if (DeferMeetGreeting(messageId, meetDrop))')
    keep = drop.index('replyHold.Keep();')
    assert defer < keep < drop.index('FinalizeDroppedMessage(')
    assert 'SettleMeetGreetingFollowUp(eventId, false);' in drop
    # The delivery scope ends the hold on this terminal drop.
    assert 'ReleaseBotReplyHold' not in drop
    assert body.index('ReplyHoldDeliveryScope replyHold(botGuid,') < gate
    assert 'eventExtraData, LLM_CHATTER_REPLY_HOLD_KEY));' in body
    settle = body.rindex('SettleMeetGreetingFollowUp(eventId, sent);')
    assert settle > body.rindex('"SET delivered = 0, "')
    assert settle > body.rindex('FinalizeDroppedMessage(')


def test_meet_lines_need_the_original_guild_at_delivery():
    # The player or the bot may leave the guild while the line is
    # generated: the greeting must not call them guildmates, and the
    # follow-up must never reach another guild.
    world_src = _src('LLMChatterGuildWorld.cpp')
    check = _function_body(
        world_src, 'char const* CheckMeetGreetingDelivery(')
    for needle in ('bot->GetGuildId() != guildId',
                   'player->GetGuildId() != guildId',
                   'return "meet_guild_changed";'):
        assert needle in check, needle
    retry = _function_body(world_src, 'bool DeferMeetGreeting(')
    assert 'meet_guild_changed' not in retry  # dropped, not retried

    body = _function_body(_src('LLMChatterDelivery.cpp'),
                          'void DeliverPendingMessagesImpl(')
    assert ('ExtractJsonUInt(eventExtraData, "guild_id")'
            in body)
    follow = body[body.index(
        'if (eventType == "guild_meet_greeting" && channel == "guild"'):]
    follow = follow[:follow.index('return;')]
    assert 'bot->GetGuildId() != meetGuildId' in follow
    assert '"meet_guild_changed"' in follow
    # Checked before the Guild broadcast.
    assert body.index('bot->GetGuildId() != meetGuildId') < body.index(
        'guild->BroadcastToGuild(')


def test_cpp_meet_greeting_retries_passing_failures():
    source = _src('LLMChatterGuildWorld.cpp')
    defer = _function_body(source, 'bool DeferMeetGreeting(')
    for reason in ('"meet_out_of_range"', '"meet_not_visible"',
                   '"meet_no_line_of_sight"'):
        assert reason in defer, reason
    for reason in ('meet_player_gone', 'meet_other_map',
                   'meet_bot_unavailable'):
        assert reason not in defer, reason
    assert 'kMeetDeliveryGraceSeconds' in defer
    assert 'SET delivered = 0' in defer
    assert 'INTERVAL {} SECOND' in defer
    assert 'kMeetDeliveryRetrySeconds' in defer
    assert 'constexpr time_t kMeetDeliveryGraceSeconds = 8;' in source


def test_cpp_follow_up_release_and_cancel():
    source = _src('LLMChatterGuildWorld.cpp')
    settle = _function_body(source, 'void SettleMeetGreetingFollowUp(')
    assert settle.count('deliver_at IS NULL') == 2
    assert 'meet_greeting_not_delivered' in settle
    assert '_guildMeetFollowUpDelayMin' in settle
    assert '_guildMeetFollowUpDelayMax' in settle
    sweep = _function_body(source, 'void SweepHeldFollowUps(')
    assert "e.event_type = 'guild_meet_greeting'" in sweep


def test_cpp_meet_scan_uses_short_reply_hold():
    source = _src('LLMChatterGuildWorld.cpp')
    scan = _function_body(source, 'void ScanMeetGreetings(')
    # The hold is tied to this greeting, not to any later one.
    hold_id = scan.index('uint32 replyHoldId = NewReplyHoldId();')
    field = scan.index('ReplyHoldJsonField(replyHoldId)')
    queue = scan.index('"guild_meet_greeting", bot,')
    hold = scan.index('HoldBotForReply(bot, player, replyHoldId);')
    assert hold_id < field < queue < hold
    assert '"guild_post_allowed":{}{}' in scan
    assert 'GuildConversationActive(guildId)' in scan
    assert 'IsPersistedEventOnCooldown(key, cooldown)' in scan
    assert 'InSameGroup(bot, player)' in scan
    assert 'GetMotionMaster' not in source


# -- NPC encounter ----------------------------------------------------------

def test_npc_encounter_names_npc_without_inventing_history():
    scenario = " ".join(world._npc_scenario(
        _guild_extra(npc_name='Innkeeper Grosk', npc_subname='Innkeeper',
                     npc_role='Innkeeper'), 'roleplay'))
    assert 'Innkeeper Grosk <Innkeeper>' in scenario
    assert 'opinion' in scenario
    assert 'had not met' not in scenario and 'met before' not in scenario
    # No ready-made verdict words for the model to copy.
    lowered = scenario.lower()
    for word in ('overpriced', 'worth a visit', 'worth the trip', 'gruff'):
        assert word not in lowered, word
    assert any(angle in scenario for angle in world.NPC_REMARK_ANGLES)


def test_npc_encounter_hides_game_role_labels():
    for role in ('Quest Giver', 'NPC', 'Rare Creature', ''):
        scenario = " ".join(world._npc_scenario(
            _guild_extra(npc_name='Vera Nightshade', npc_subname='',
                         npc_role=role), 'roleplay'))
        assert 'Vera Nightshade, a local inhabitant,' in scenario, role
        assert 'mentions this local inhabitant' in scenario, role
        assert 'quest giver' not in scenario.lower(), role
        assert '<' not in scenario.split('Vera Nightshade')[1][:3], role
    # A real title or an in-world role is kept.
    titled = " ".join(world._npc_scenario(
        _guild_extra(npc_name='Kordan', npc_subname='Herbalism Trainer',
                     npc_role='Quest Giver'), 'roleplay'))
    assert 'Kordan <Herbalism Trainer>' in titled
    vendor = " ".join(world._npc_scenario(
        _guild_extra(npc_name='Borl', npc_subname='', npc_role='Vendor'),
        'roleplay'))
    assert 'Borl <Vendor>' in vendor


def test_npc_encounter_titles_that_are_not_people():
    # A title listing wares (or naming a group) is shown as the title it
    # is, never turned into "this potions, scrolls and reagents".
    for title in ('Potions, Scrolls and Reagents', 'Food & Drink',
                  'Argent Dawn', 'Blacksmithing Supplies'):
        scenario = " ".join(world._npc_scenario(
            _guild_extra(npc_name="Balai Lok'Wein", npc_subname=title,
                         npc_role='Vendor'), 'roleplay'))
        assert (f"The title under Balai Lok'Wein's name reads <{title}>: "
                "what they trade in or whom they serve.") in scenario
        assert "Grom mentions Balai Lok'Wein to the guild" in scenario
        assert f"this {title.lower()}" not in scenario


def test_npc_encounter_person_titles_read_as_nouns():
    cases = {
        'Innkeeper': ('<Innkeeper>', 'this innkeeper'),
        'Cloth & Leather Armor Merchant': (
            '<Cloth & Leather Armor Merchant>',
            'this cloth & leather armor merchant'),
        'King of Stormwind': ('<King of Stormwind>',
                              'this king of Stormwind'),
        'Warsong Supply Officer (Honored)': (
            '<Warsong Supply Officer (Honored)>',
            'this warsong supply officer to'),
        'Brewmaiden': ('<Brewmaiden>', 'this brewmaiden'),
    }
    for title, (tag, noun) in cases.items():
        scenario = " ".join(world._npc_scenario(
            _guild_extra(npc_name='Kordan', npc_subname=title,
                         npc_role='Vendor'), 'roleplay'))
        assert f'Kordan {tag}' in scenario, title
        assert f'Grom mentions {noun}' in scenario, title


def test_npc_encounter_may_name_its_place():
    capture = _Capture()
    _run(world.process_guild_npc_encounter_event,
         _event('guild_npc_encounter',
                _guild_extra(npc_name='Innkeeper Grosk', area_id=380,
                             npc_role='Innkeeper')),
         capture, ['Grosk waters the ale.'])
    prompt = capture.prompts[0]
    assert 'Do not name or describe any speaker' not in prompt
    assert 'The exchange may name The Barrens' in prompt
    assert prompt.count('Curated The Barrens local color:') == 1
    assert 'Zone context:' not in prompt
    assert 'About this place: The Crossroads' in prompt


def test_meet_greeting_and_post_describe_zone_and_subzone():
    capture = _Capture()
    _run(world.process_guild_meet_greeting_event,
         _event('guild_meet_greeting', _meet_extra()), capture,
         ['Vlad. Mind the raptors.', 'Ran into Vlad at the Crossroads.'],
         config=dict(RP, **{
             'LLMChatter.GuildChatter.MeetGreeting.GuildPostChance':
             '100'}))
    greeting, post = capture.prompts
    assert 'Zone context: The Barrens:' in greeting
    assert 'About this place: The Crossroads' in greeting
    # The post may name the place, and carries each description once.
    assert 'Do not name or describe any speaker' not in post
    assert post.count('Curated The Barrens local color:') == 1
    assert 'Zone context:' not in post
    assert post.count('About this place: The Crossroads') == 1


def test_npc_encounter_posts_filler_guild_line():
    capture = _Capture()
    ok = _run(world.process_guild_npc_encounter_event,
              _event('guild_npc_encounter',
                     _guild_extra(npc_name='Innkeeper Grosk',
                                  npc_role='Innkeeper')),
              capture, ['Grosk waters the ale in Orgrimmar.'])
    assert ok and capture.marked == ['completed']
    row = capture.inserted[0]
    assert row['channel'] == 'guild' and row['owner_subsystem'] == 'guild'
    assert row['delivery_policy'] == 'filler'
    assert 'React the way Grom naturally would' in capture.prompts[0]


def test_cpp_npc_encounter_visibility_and_flags():
    source = _src('LLMChatterGuildWorld.cpp')
    check = _function_body(source, 'bool IsFriendlyServiceNpc(')
    assert 'creature->HasNpcFlag(kServiceNpcFlags)' in check
    assert 'bot->CanSeeOrDetect(creature)' in check
    assert 'bot->IsWithinLOSInMap(creature)' in check
    assert 'UNIT_NPC_FLAGS' not in source
    encounter = _function_body(source, 'bool TryNpcEncounter(')
    assert 'GuildConversationActive(guild->GetId())' in encounter


# -- Guild conversation suppression at delivery ------------------------------

def test_cpp_delivery_drops_guild_filler_during_player_conversation():
    body = _function_body(
        _src('LLMChatterDelivery.cpp'), 'void DeliverPendingMessagesImpl(')
    gate = body[body.index('deliveryPolicy == "filler"') - 200:]
    gate = gate[:600]
    assert 'ownerSubsystem == "guild"' in gate
    assert 'WasGuildPlayerConversationRecent(' in gate
    assert '_guildPlayerIdleSuppressionSeconds' in gate
    assert '"guild_conversation_active"' in gate


def test_cpp_login_welcome_is_not_a_player_conversation():
    guild = _src('LLMChatterGuild.cpp')
    handle = _function_body(guild, 'void HandleGuildPlayerMessage(')
    assert 'NoteGuildPlayerConversation(player->GetGuildId());' in handle
    record = _function_body(guild, 'void RecordDeliveredGuildLine(')
    assert ('if (eventType == "guild_player_message")\n'
            '            NoteGuildPlayerConversation(guildId);') in record
    assert record.count('NoteGuildPlayerConversation(') == 1
    active = _function_body(
        _src('LLMChatterGuildWorld.cpp'), 'bool GuildConversationActive(')
    assert 'WasGuildPlayerConversationRecent(' in active
    assert 'WasGuildPlayerInteractionRecent' not in active


# -- Join announcement -------------------------------------------------------

def _announce_event():
    return _event('guild_join_zone_announce', _guild_extra(
        candidates=[{'guid': 11, 'name': 'Zul'}, {'guid': 12, 'name': 'Mok'}],
    ))


def _announce_config():
    return dict(RP, **{
        'LLMChatter.GuildChatter.JoinZoneAnnounce.MaxResponders': 2})


def _run_announce(llm_replies, capture, pacing=0.0):
    replies = iter(llm_replies)
    paced = []

    def reserve(zone_id, config, duration_seconds=0.0):
        paced.append((zone_id, duration_seconds))
        return pacing

    def fake_llm(client, prompt, config, **kwargs):
        capture.prompts.append(_text(prompt))
        return next(replies)

    patches = [
        patch.object(world, '_query_speaker', return_value=dict(SPEAKER)),
        patch.object(world, 'prepare_guild_speakers',
                     side_effect=capture.prepare),
        patch.object(world, 'insert_chat_message', side_effect=capture.insert),
        patch.object(world, '_mark_event', side_effect=capture.mark),
        patch.object(world, 'get_character_guild_name',
                     return_value='Ember Court'),
        patch.object(world, '_reserve_zone_delivery_window',
                     side_effect=reserve),
        patch.object(world.random, 'randint', return_value=2),
        patch.object(world.random, 'shuffle', side_effect=lambda items: None),
        patch.object(common, 'call_llm', side_effect=fake_llm),
        patch.object(common, 'calculate_dynamic_delay', return_value=5.0),
    ]
    for item in patches:
        item.start()
    try:
        ok = world.process_guild_join_zone_announce_event(
            None, None, _announce_config(), _announce_event(),
        )
    finally:
        for item in reversed(patches):
            item.stop()
    return ok, paced


def _conversation(*pairs):
    return json.dumps([
        {'speaker': name, 'message': message} for name, message in pairs
    ])


def test_join_announce_goes_to_general_with_reactions():
    capture = _Capture()
    ok, _ = _run_announce([_conversation(
        ('Grom', 'I ride with the Iron Wolves now.'),
        ('Zul', 'Good for you.'),
        ('Mok', 'Never heard of them.'),
    )], capture)
    assert ok
    assert [row['bot_name'] for row in capture.inserted] == [
        'Grom', 'Zul', 'Mok']
    assert all(row['channel'] == 'general' for row in capture.inserted)
    assert all('owner_subsystem' not in row for row in capture.inserted)
    prompt = capture.prompts[0]
    assert 'Iron Wolves' in prompt and 'Ember Court' in prompt
    assert 'Each speaker reacts the way they naturally would' in prompt
    _assert_no_mood(prompt)
    assert capture.prepared == [('general', ['Grom', 'Zul', 'Mok'])]


def test_join_announce_repairs_announcer_order():
    capture = _Capture()
    ok, _ = _run_announce([_conversation(
        ('Zul', 'Good for you.'),
        ('Grom', 'I ride with the Iron Wolves now.'),
        ('Mok', 'Never heard of them.'),
    )], capture)
    assert ok
    assert [row['bot_name'] for row in capture.inserted] == [
        'Grom', 'Zul', 'Mok']
    assert [row['sequence'] for row in capture.inserted] == [0, 1, 2]


def test_join_announce_rejects_duplicate_speakers_and_falls_back():
    capture = _Capture()
    duplicate = _conversation(
        ('Grom', 'I ride with the Iron Wolves now.'),
        ('Zul', 'Good for you.'),
        ('Zul', 'Really good.'),
    )
    ok, _ = _run_announce([
        duplicate, duplicate,
        json.dumps({'message': 'I ride with the Iron Wolves now.'}),
    ], capture)
    assert ok
    assert [row['bot_name'] for row in capture.inserted] == ['Grom']
    assert len(capture.prompts) == 3
    fallback = capture.prompts[2]
    assert 'Zul' not in fallback and 'Mok' not in fallback


def test_join_announce_rejects_unexpected_speaker():
    names = ['Grom', 'Zul']
    stranger = [{'name': 'Grom', 'message': 'a'},
                {'name': 'Thrall', 'message': 'b'}]
    assert common.checked_order(stranger, names, 'Grom') is None


def test_join_announce_uses_zone_pacing():
    capture = _Capture()
    ok, paced = _run_announce([_conversation(
        ('Grom', 'I ride with the Iron Wolves now.'),
        ('Zul', 'Good for you.'),
        ('Mok', 'Never heard of them.'),
    )], capture, pacing=12.0)
    assert ok
    assert paced == [(17, 10.0)]
    assert [row['delay_seconds'] for row in capture.inserted] == [
        13.0, 18.0, 23.0]


def test_cpp_join_announce_has_its_own_guild_hook():
    source = _src('LLMChatterGuildWorld.cpp')
    assert 'class LLMChatterGuildWorldGuildScript : public GuildScript' \
        in source
    assert 'GUILDHOOK_ON_ADD_MEMBER' in source
    assert 'NoteGuildJoinForZoneAnnounce(' in _function_body(
        source, 'void OnAddMember(')
    assert 'WORLDHOOK_ON_UPDATE' in source
    assert 'PickRealPlayerInZone(zoneId, team)' in source
    assert 'AddLLMChatterGuildWorldScripts();' in _src('LLMChatterScript.cpp')
    assert 'NoteGuildJoinForZoneAnnounce' not in _src('LLMChatterGuild.cpp')


# -- Wiring ------------------------------------------------------------------

def test_priorities_are_registered_in_cpp():
    source = _src('LLMChatterShared.cpp')
    table = source[source.index('kTierPriorityRules'):]
    table = table[:table.index('}};')]
    declared = int(re.search(
        r'std::array<EventPriorityRule, (\d+)>\s+kTierPriorityRules',
        source).group(1))
    assert declared == len(re.findall(r'\{"[a-z_]+",', table))
    for event_type in NEW_EVENTS:
        assert f'"{event_type}"' in table


def test_sql_adds_event_types():
    sql_dir = MODULE_DIR / 'data' / 'sql' / 'characters'
    update = (sql_dir / 'updates' / '20261002_guild_world_events.sql'
              ).read_text(encoding='utf-8')
    base = (sql_dir / 'base' / '00000000_llm_chatter_tables.sql'
            ).read_text(encoding='utf-8')
    assert 'information_schema.COLUMNS' in update
    assert 'LEFT(@event_type, CHAR_LENGTH(@event_type) - 1)' in update
    for event_type in NEW_EVENTS:
        assert f"'''{event_type}'''" in update
        assert f"'{event_type}'" in base


def test_session_cleanup_keeps_meet_cooldown_rows():
    source = (TOOLS_DIR / 'chatter_db.py').read_text(encoding='utf-8')
    body = source[source.index('def cleanup_all_session_data('):]
    assert "WHERE event_type <> 'guild_meet_greeting'" in body
    assert "OR status IN ('pending', 'processing')" in body


def test_config_keys_in_both_confs():
    conf = MODULE_DIR / 'conf'
    for path in (conf / 'mod_llm_chatter.conf.dist',
                 conf / 'presets' / 'mod_ll_chatter_quieter.conf.dist'):
        text = path.read_text(encoding='utf-8')
        for key in (
            'MeetGreeting.Enable', 'MeetGreeting.Radius',
            'MeetGreeting.CooldownHours', 'MeetGreeting.GuildPostChance',
            'WorldScanInterval', 'JoinZoneAnnounce.Enable',
            'JoinZoneAnnounce.Chance', 'JoinZoneAnnounce.MaxResponders',
            'NpcEncounter.Enable', 'NpcEncounter.Chance',
            'NpcEncounter.Radius', 'NpcEncounter.Cooldown',
            'NpcEncounter.PairCooldownHours',
            'MeetGreeting.FollowUpDelayMin',
            'MeetGreeting.FollowUpDelayMax',
            'JoinZoneAnnounce.DelaySeconds',
        ):
            assert re.search(
                rf'^LLMChatter\.GuildChatter\.{re.escape(key)} = \d+',
                text, re.M), (path.name, key)


def test_world_event_timings_come_from_config():
    source = _src('LLMChatterGuildWorld.cpp')
    for constant in ('kNpcPairCooldownSeconds', 'kMeetFollowUpMinDelay',
                     'kMeetFollowUpMaxDelay', 'kJoinAnnounceDelaySeconds'):
        assert constant not in source, constant
    assert '_guildNpcEncounterPairCooldownHours * 3600' in source
    assert '_guildJoinZoneAnnounceDelaySeconds' in source
    config = _src('LLMChatterConfig.cpp')
    for key, default in (('NpcEncounter.PairCooldownHours', 6),
                         ('MeetGreeting.FollowUpDelayMin', 8),
                         ('MeetGreeting.FollowUpDelayMax', 15),
                         ('JoinZoneAnnounce.DelaySeconds', 8)):
        assert f'"{key}", {default})' in config, key
    # The persisted meet cooldown is pruned after 24 hours.
    cap = config[config.index('"MeetGreeting.CooldownHours", 5)'):]
    assert cap[:cap.index(';')].rstrip().endswith('24u))')
    # Python uses the same follow-up delay keys and defaults.
    assert world._follow_up_delay({}) == (8, 15)
    assert world._follow_up_delay({
        'LLMChatter.GuildChatter.MeetGreeting.FollowUpDelayMin': '20',
        'LLMChatter.GuildChatter.MeetGreeting.FollowUpDelayMax': '5',
    }) == (20, 20)


def test_structured_event_repairs_keep_the_contract():
    config = {'LLMChatter.StructuredOutput.Enable': '1'}
    speaker = {'class': 'Mage', 'race': 'Human', 'gender': 'female',
               'level': 80, 'traits': [], 'tone': '', 'backstory': ''}
    prompts = []

    def record(client, prompt, config, **kwargs):
        prompts.append(prompt)
        return ''

    for names in (['Aliss'], ['Aliss', 'Bran']):
        prompts.clear()
        prompt, _ = common.build_prompt(
            [{'name': name, 'speaker': speaker, 'zone_id': 12,
              'map_id': 0} for name in names],
            'Keepers', 'Alliance', 'normal', [],
            ['A dragon was slain.'], 120,
        )
        assert prompt.response_contract.message_only
        with patch.object(common, 'call_llm', side_effect=record):
            common.generate(None, config, 7, 'guild_world_event', prompt,
                            names, 120, {})
        assert len(prompts) == 2
        assert all(p.response_contract == prompt.response_contract
                   for p in prompts)


if __name__ == '__main__':
    tests = [
        value
        for name, value in globals().items()
        if name.startswith('test_') and callable(value)
    ]
    for test in tests:
        test()
    print(f"{len(tests)} guild world event tests passed")

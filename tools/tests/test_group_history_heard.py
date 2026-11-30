#!/usr/bin/env python3
"""Checks that party prompts only see speech the group heard (issue #100).

llm_group_chat_history is written by C++ when a line is actually spoken
to (or received from) the whole group, stamped with that moment. The
bridge no longer writes queued lines there. A reply that answers a line
of its own exchange gets that line as an exchange lead and is queued
held, released only once the group heard it.
"""

import importlib
import re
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


for dependency in ('anthropic', 'openai'):
    try:
        importlib.import_module(dependency)
    except ModuleNotFoundError:
        module = _ensure_module(dependency)
        attribute = (
            'Anthropic' if dependency == 'anthropic' else 'OpenAI'
        )
        setattr(module, attribute, type(attribute, (), {}))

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
import chatter_events  # noqa: E402
import chatter_group  # noqa: E402
import chatter_group_prompts as prompts  # noqa: E402
import chatter_group_state as state  # noqa: E402


def _src(path):
    return (MODULE_DIR / path).read_text(encoding='utf-8')


def _function(source, signature):
    start = source.index(signature)
    brace = source.index('{', start)
    depth = 0
    for index in range(brace, len(source)):
        if source[index] == '{':
            depth += 1
        elif source[index] == '}':
            depth -= 1
            if depth == 0:
                return source[brace:index + 1]
    raise AssertionError(signature)


# ------------------------------------------------------------------
# C++: who writes history, and when
# ------------------------------------------------------------------
def test_only_the_shared_writer_inserts_history():
    for path in sorted((MODULE_DIR / 'src').glob('*.cpp')):
        text = path.read_text(encoding='utf-8')
        if 'INSERT INTO llm_group_chat_history' not in text:
            continue
        assert path.name == 'LLMChatterGroup.cpp', path.name
        writer = _function(text, 'void RecordGroupHistoryLine(')
        assert 'INSERT INTO llm_group_chat_history' in writer
        assert 'FROM_UNIXTIME({})' in writer
        assert 'NormalizeChatTextForDb(message, 255)' in writer
    assert 'INSERT INTO llm_group_chat_history' not in ''.join(
        path.read_text(encoding='utf-8')
        for path in (TOOLS_DIR).glob('*.py'))


def test_group_wide_audience_rule():
    body = _function(_src('src/LLMChatterGroup.cpp'),
                     'bool IsGroupWideAudience(')
    # The rule itself is tested in tools/tests/cpp/test_heard_audience.cpp.
    assert 'member->GetGroup() == sendGroup' in body
    assert 'SameSubGroup(speaker, member)' in body
    assert 'member->IsInWorld()' in body
    assert 'LLMChatterHeard::CoversWholeGroup(members, subgroupOnly)' \
        in body
    cached = _function(_src('src/LLMChatterGroup.cpp'),
                       'void RecordCachedChatHistory(')
    assert 'IsGroupWideAudience(' in cached
    assert 'group->isRaidGroup()' in cached


def test_every_history_writer_checks_the_audience():
    combat = _src('src/LLMChatterGroupCombat.cpp')
    assert combat.count('RecordCachedChatHistory(') == 3
    for speaker in ('bot', 'player', 'reactor'):
        assert re.search(
            r'RecordCachedChatHistory\(\s*' + speaker + r', group,',
            combat), speaker
    player = _function(
        combat, 'void HandleGroupPlayerBeforeSendChatMessageImpl(')
    audience = player.index('IsGroupWideAudience(')
    assert audience < player.index('RecordGroupHistoryLine(')
    assert 'group->isRaidGroup()' in player[audience:audience + 120]


def test_delivery_records_heard_lines_on_success_only():
    delivery = _function(_src('src/LLMChatterDelivery.cpp'),
                         'void DeliverPendingMessagesImpl(')
    block = delivery[delivery.index('bool partyRow = sent && bot'):]
    head = block[:block.index('if (sent)\n')]
    assert 'IsPartyHistoryRow(channel, ownerSubsystem, eventType)' in head
    # Only spoken text is heard: no emote-only or action text.
    assert 'LLMChatterHeard::CountsAsHeard(sent, !message.empty(),' \
        in head
    assert 'ReachesWholeRowGroup(bot, groupId, channel)' in head
    assert 'performed' not in head and 'actionText' not in head
    assert 'groupId, botGuid, botName, true,\n            message,' \
        in head
    full = _src('src/LLMChatterDelivery.cpp')
    rows = _function(full, 'static bool IsPartyHistoryRow(')
    assert 'ownerSubsystem == "group"' in rows
    assert 'eventType == "bot_group_join_batch"' in rows
    reaches = _function(full, 'static bool ReachesWholeRowGroup(')
    assert 'bot->GetOriginalGroup()' in reaches
    assert ('channel == "party" && sendGroup && sendGroup->isRaidGroup()'
            in reaches)
    record = head.index('RecordGroupHistoryLine(')
    outcome = head.index('SettlePartyChainAfterSend(')
    assert record < outcome
    # The outcome is stored before the row is finalized, and the
    # held follow-up released or cancelled after it.
    success = block[block.index('if (sent)\n'):]
    finalize = success.index('delivered_at = NOW()')
    release = success.index('ReleaseOrCancelPartyChain(')
    assert finalize < release < success.index('else if (botUnavailable)')


def test_held_chain_release_and_cancel_sql():
    delivery = _src('src/LLMChatterDelivery.cpp')
    release = _function(delivery, 'static void ReleaseOrCancelPartyChain(')
    assert 'deliver_at IS NULL' in release
    assert 'sequence = {}' in release and 'sequence + 1' in release
    assert '_groupFollowUpDelayMin' in release
    assert '"antecedent_not_heard"' in release
    cancel = _function(delivery, 'static void CancelHeldPartyFollowUps(')
    assert 'sequence > {}' in cancel and 'deliver_at IS NULL' in cancel
    dropped = _function(delivery, 'void FinalizeDroppedMessage(')
    assert '"antecedent_not_delivered"' in dropped
    assert dropped.index('CancelHeldPartyFollowUps(') < dropped.index(
        'if (!eventId')
    assert ('"party_chain_heard_"' in delivery
            and chatter_db.CHAIN_HEARD_KEY_PREFIX == 'party_chain_heard_')


# ------------------------------------------------------------------
# Python: no queue-time history, heard order
# ------------------------------------------------------------------
def test_bridge_never_writes_queued_lines_to_history():
    for path in TOOLS_DIR.glob('*.py'):
        assert '_store_chat' not in path.read_text(encoding='utf-8'), \
            path.name


class _Cursor:
    def __init__(self, db):
        self.db = db
        self.rows = []
        self.lastrowid = None
        self.rowcount = 0

    def execute(self, sql, params=()):
        self.db.calls.append((' '.join(sql.split()), params))
        self.rows = self.db.answer(sql, params)

    def fetchall(self):
        return list(self.rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def close(self):
        pass


class _Db:
    def __init__(self, answer=lambda sql, params: []):
        self.calls = []
        self.answer = answer

    def cursor(self, *args, **kwargs):
        return _Cursor(self)

    def commit(self):
        pass


def test_recent_chat_orders_by_heard_time():
    db = _Db(lambda sql, params: [
        {'speaker_name': 'B', 'is_bot': 1, 'message': 'second'},
        {'speaker_name': 'A', 'is_bot': 0, 'message': 'first'},
    ])
    history = state._get_recent_chat(db, 5, limit=2)
    assert [h['message'] for h in history] == ['first', 'second']
    assert 'ORDER BY created_at DESC, id DESC' in db.calls[0][0]
    db = _Db()
    state.get_group_player_name(db, 5)
    assert 'ORDER BY created_at DESC, id DESC' in db.calls[0][0]


def test_exchange_lead_is_separate_from_history():
    assert state.format_exchange_lead([]) == ''
    assert state.format_exchange_lead([('Gruk', '')]) == ''
    lead = state.format_exchange_lead(
        [('Gruk', '*waves broadly* Hello all.'), ('Vex', 'Hi.')])
    assert 'your line comes right after these' in lead
    # The action is a local emote, not something the party saw.
    assert 'waves' not in lead
    assert lead.index('Gruk: Hello all.') < lead.index('Vex: Hi.')
    assert 'Recent party chat' not in lead
    bot = {'name': 'Mira', 'class': 'Mage', 'race': 'Human',
           'level': 20, 'gender': 'female', 'guild_name': '',
           'gear': ''}
    traits = ['warm', 'dry', 'curious']
    hist = '\nRecent party chat:\n  Rob (player): hi'
    for build, extra in (
        (prompts.build_bot_welcome_prompt, ('Gruk',)),
        (prompts.build_batch_welcome_prompt, (['Gruk', 'Vex'],)),
    ):
        text = build(bot, traits, *extra, 'roleplay',
                     chat_history=hist, members=['Gruk'],
                     exchange_lead=lead)
        assert text.index('Recent party chat') < text.index(
            'your line comes right after these')
        assert 'Gruk: Hello all.' in text
    for name in ('build_bot_greeting_prompt', 'build_bot_welcome_prompt',
                 'build_batch_welcome_prompt',
                 'build_player_response_prompt'):
        src = _src('tools/chatter_group_prompts.py')
        sig = src[src.index(f'def {name}('):]
        assert 'exchange_lead=""' in sig[:sig.index('):')], name


def _state_db(delivered, delivered_at, drop_reason, heard):
    def answer(sql, params):
        if 'FROM llm_chatter_messages WHERE id' in ' '.join(sql.split()):
            return [] if delivered is None else [
                (delivered, delivered_at, drop_reason)]
        if 'JSON_EXTRACT' in sql:
            assert params[0] == '$.party_chain_heard_0'
            return [(heard,)]
        return []
    return _Db(answer)


def test_party_chain_state():
    cases = [
        ((1, 'now', None, 1), 'spoken'),
        ((1, 'now', None, '1'), 'spoken'),
        ((1, 'now', None, 0), 'dropped'),  # sent to part of the group
        ((1, 'now', None, None), 'dropped'),  # no outcome recorded
        ((1, 'now', 'speaker_unavailable', 1), 'dropped'),
        ((0, None, None, None), 'pending'),
        ((1, None, None, None), 'pending'),  # claimed, not finalized
        ((None, None, None, None), 'dropped'),  # row gone
    ]
    for args, expected in cases:
        db = _state_db(*args)
        assert chatter_db.party_chain_state(db, 9, 77, 0) == expected, \
            (args, expected)


def test_settle_held_follow_up():
    db = _Db()
    chatter_db.settle_held_follow_up(db, 12, 'spoken', 4, 'x')
    sql, params = db.calls[-1]
    assert 'SET deliver_at = DATE_ADD' in sql
    assert 'deliver_at IS NULL' in sql and params == (4, 12)
    db = _Db()
    chatter_db.settle_held_follow_up(db, 12, 'dropped', 4, 'gone')
    sql, params = db.calls[-1]
    assert 'drop_reason = %s' in sql and 'deliver_at IS NULL' in sql
    assert params == ('gone', 12)
    db = _Db()
    chatter_db.settle_held_follow_up(db, 12, 'pending', 4, 'x')
    assert db.calls == []


def test_held_follow_up_is_queued_behind_its_antecedent():
    inserts = []
    settled = []
    order = []

    def fake_insert(db, guid, name, text, **kwargs):
        order.append('insert')
        inserts.append(kwargs)
        return 31

    antecedent = chatter_group._ChainLine(30, 2, 'Gruk', 'Hello.')
    with patch.object(chatter_group, 'insert_chat_message',
                      side_effect=fake_insert), \
            patch.object(chatter_group, 'party_chain_state',
                         return_value='spoken') as chain_state, \
            patch.object(chatter_group, 'settle_held_follow_up',
                         side_effect=lambda *a: settled.append(a)), \
            patch.object(chatter_group, 'mark_held_follow_up',
                         side_effect=lambda db, e, s: order.append(
                             ('mark', e, s))):
        line = chatter_group._insert_held_follow_up(
            object(), {}, 77, antecedent, 5, 'Mira', 'Welcome!',
            channel='party', group_id=4,
            delivery_policy='contextual',
            delivery_reason='bot_group_join',
        )
    assert line == chatter_group._ChainLine(31, 3, 'Mira', 'Welcome!')
    # The event marks the row as a held follow-up before it exists.
    assert order == [('mark', 77, 3), 'insert']
    assert inserts[0]['held'] is True
    assert inserts[0]['sequence'] == 3 and inserts[0]['event_id'] == 77
    assert chain_state.call_args[0][1:] == (30, 77, 2)
    assert settled[0][1:3] == (31, 'spoken')
    assert 3 <= settled[0][3] <= 6
    assert settled[0][4] == 'antecedent_not_heard'

    with patch.object(chatter_group, 'insert_chat_message',
                      return_value=None), \
            patch.object(chatter_group, 'mark_held_follow_up'), \
            patch.object(chatter_group, 'settle_held_follow_up') as s:
        assert chatter_group._insert_held_follow_up(
            object(), {}, 77, antecedent, 5, 'Mira', 'x') is None
        s.assert_not_called()


def test_mark_held_follow_up_sql():
    db = _Db()
    chatter_db.mark_held_follow_up(db, 77, 3)
    sql, params = db.calls[-1]
    assert 'JSON_SET(extra_data, %s, 1)' in sql
    assert "JSON_TYPE(extra_data) = 'OBJECT'" in sql
    assert params == ('$.party_chain_held_3', 77)
    assert chatter_db.CHAIN_HELD_KEY_PREFIX == 'party_chain_held_'


def test_follow_up_delay_config():
    for _ in range(50):
        assert 3 <= chatter_group._follow_up_delay_seconds({}) <= 6
    config = {'LLMChatter.GroupChatter.FollowUpDelayMinSeconds': '8',
              'LLMChatter.GroupChatter.FollowUpDelayMaxSeconds': '2'}
    assert chatter_group._follow_up_delay_seconds(config) == 8


def test_chained_flows_use_the_exchange_lead_and_holds():
    src = _src('tools/chatter_group.py')
    for fn in ('def _welcome_from_existing_bot(',
               'def _batch_welcome(',
               'def _try_second_bot_response('):
        body = src[src.index(fn):]
        body = body[:body.index('\ndef ', 10)]
        assert 'exchange_lead=format_exchange_lead(' in body, fn
        assert '_insert_held_follow_up(' in body, fn
    batch = src[src.index('def process_group_join_batch_event('):]
    batch = batch[:batch.index('\ndef ', 10)]
    assert 'exchange_lead=format_exchange_lead(' in batch
    assert 'db, config, event_id, chain[-1],' in batch
    assert 'antecedent=(chain[-1] if chain else None)' in batch
    join = src[src.index('def process_group_event('):]
    join = join[:join.index('\ndef ', 10)]
    assert 'antecedent=join_tail' in join


def test_held_party_rows_skip_the_gate():
    class Cur:
        lastrowid = 3

        def execute(self, sql, params):
            self.params = params

    class Db:
        cur = Cur()

        def cursor(self, *args, **kwargs):
            return self.cur

        def commit(self):
            pass

    with patch.object(chatter_db, 'reserve_party_slot',
                      side_effect=AssertionError('reserved')):
        chatter_db.insert_chat_message(
            Db(), 1, 'Mira', 'Welcome!', channel='party',
            config={}, group_id=4, held=True)
    assert Db.cur.params[12] == 1  # held: no deliver_at


def test_cleanup_cancels_orphaned_held_rows_and_prunes_them():
    db = _Db()
    chatter_events.cleanup_expired_events(db)
    sqls = [sql for sql, _ in db.calls]
    sweep = next(s for s in sqls if 'antecedent_not_delivered' in s)
    assert 'f.deliver_at IS NULL' in sweep
    assert 'a.sequence = f.sequence - 1' in sweep
    assert 'a.id IS NULL' in sweep and 'a.drop_reason IS NOT NULL' in sweep
    prune = next(s for s in sqls
                 if s.startswith('DELETE FROM llm_chatter_messages'))
    assert 'deliver_at IS NULL AND delivered_at <' in prune


def main():
    tests = [
        test_only_the_shared_writer_inserts_history,
        test_group_wide_audience_rule,
        test_every_history_writer_checks_the_audience,
        test_delivery_records_heard_lines_on_success_only,
        test_held_chain_release_and_cancel_sql,
        test_bridge_never_writes_queued_lines_to_history,
        test_recent_chat_orders_by_heard_time,
        test_exchange_lead_is_separate_from_history,
        test_party_chain_state,
        test_settle_held_follow_up,
        test_held_follow_up_is_queued_behind_its_antecedent,
        test_mark_held_follow_up_sql,
        test_follow_up_delay_config,
        test_chained_flows_use_the_exchange_lead_and_holds,
        test_held_party_rows_skip_the_gate,
        test_cleanup_cancels_orphaned_held_rows_and_prunes_them,
    ]
    for test in tests:
        test()
    print(f'{len(tests)}/{len(tests)} heard-history checks passed')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

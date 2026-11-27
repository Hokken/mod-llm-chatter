# mod-llm-chatter - Logic Documentation

This document describes the current runtime logic of `mod-llm-chatter`.

It is meant to answer two practical questions:

1. What does the module do at runtime?
2. Where does that logic live?


---

## 1. Overview

`mod-llm-chatter` creates ambient and reactive bot chat for AzerothCore.
It combines C++ event capture and in-game delivery with a Python bridge
that builds prompts, calls an LLM, and writes final messages back to the
database.

High-level behavior:

- ambient General-channel chatter in the open world
- ambient Guild statements and two- or three-bot conversations
- player-driven Guild replies with per-login rolling session memory
- reactive party chatter for grouped bots
- General-channel reactions to real player chat
- world event chatter for weather, holidays, transports, and nearby
  points of interest
- battleground chatter for flag, node, PvP, milestone, and related BG
  events
- PvE raid chatter for boss encounters, lifted group features, and
  idle morale
- real-time subzone lore tracking with ~1,800 subzone descriptions
  (plus one per zone) injected into prompts
- screenshot vision: host-side agent captures the game window, sends
  to a vision LLM, and bots react to what the player sees on screen
- voice (TTS, PoC): a host-side agent speaks the say, yell, NPC say
  and party lines the bound player received, with a race/gender
  voice, distance volume and stereo pan (section 13zc)
- proximity chatter: ambient `/say` conversations between bots, NPCs,
  and the player as they move through the world, with NPC speech bubbles
  and natural player reply detection
- in-game addon bridge: `.llmc` command lets the Chatter Companion addon
  edit bot personality traits from the game UI, view their tone, and
  read, rewrite or regenerate their background story. Edits too long for
  one 255-character chat line are uploaded in chunks (`put` / `commit` /
  `cancel`). Every edit is written as one database transaction together
  with its regeneration jobs, and only reported after it has committed.
  Typed backstories arrive as `setbackstory` or `bs` chunks, from the
  addon (1.2.0 and later) or by hand; a story saved after a regeneration
  was queued is kept by that regeneration. See
  [`chatter-addon-reference.md`](chatter-addon-reference.md)
- MultiBot-Chatless bridge coexistence: hidden `MBOT` addon traffic is
  ignored by chatter logging and left for `mod-multibot-bridge` by
  default, so chatter does not block the addon's chatless
  communication. An optional fallback handler remains available for
  installs without the bridge

---

## 2. Runtime Pipeline

### C++ side

The C++ module:

- detects hooks and world events
- inserts queue rows into MySQL
- runs the message delivery tick
- plays party text emotes when appropriate

### Host-side screenshot agent (optional)

The screenshot agent runs on the host machine (outside Docker):

- captures the WoW game window at configurable intervals
- sends screenshots to a vision LLM for structured analysis
- inserts `bot_group_screenshot_observation` events directly into MySQL

### Host-side voice agent (optional)

The voice agent (`tools/tts_agent.py`) also runs on the host machine:

- polls `llm_chatter_voice`, which the worldserver fills only with
  lines the bound player actually received
- synthesizes them through ElevenLabs and plays them locally with
  distance volume and stereo pan; the bridge is not involved

### Python side

The Python bridge:

- polls `llm_chatter_events` and `llm_chatter_queue`
- routes by event type
- builds prompt context
- calls the configured LLM provider
- writes final output rows to `llm_chatter_messages`

### Delivery

After Python writes the message rows, C++ delivers them in game on the
world tick.

Party channel may play text emotes.
General, Guild, raid, and battleground delivery do not play text
emotes.

**Actions as emotes.** A leading `*action*` in a generated line is split
off by `split_action_prefix()` and stored in the row's `action` column (a
line that is nothing but an action stays intact). With
`LLMChatter.ActionAsEmote.Enable = 1` (default), delivery sends it as a
`/e`-style emote (`CHAT_MSG_MONSTER_EMOTE`, so the bot's name shows) just
before the speech, on every channel. Because the name comes first, an
action always starts with a lowercase letter ("giggles", never "Giggles");
an acronym such as "SI:7" keeps its case. The action goes out only once the send
is known to be valid — for party, after the bot's group has been confirmed —
so it never plays ahead of speech that fails. If the speech is retried after
the action has been shown, the action is dropped from the row so it is not
replayed. With the option off, the action is rendered inline as
`*action* text`.

---

## 2b. Queueing, Timing, and the Main Bridge Loop

The runtime is split into three DB-backed stages, and the Python bridge
does not process all of them inline in one thread.

### The three stages

1. **Request/event creation**
   - C++ inserts either:
     - legacy ambient requests into `llm_chatter_queue`
     - reactive/event work into `llm_chatter_events`
2. **Bridge processing**
   - Python claims ready work, builds prompts, calls the LLM, and writes
     final chat rows to `llm_chatter_messages`
3. **In-game delivery**
   - C++ world tick delivers ready rows from `llm_chatter_messages`

### What the main bridge loop actually does

`llm_chatter_bridge.py` runs one long-lived coordinator loop. That loop:

- harvests completed futures
- runs periodic cleanup, and rereads the race names the worldserver
  wrote at startup
- claims ready events from `llm_chatter_events`
- submits them to worker threads
- periodically submits timer-like jobs such as:
  - legacy ambient request processing
  - idle group chatter checks
  - bot-question checks
  - pre-cache refills
  - regeneration of missing persistent-profile tones
  - Guild profile prewarming (skipped while urgent events are ready)
- sleeps between iterations, at a cadence that depends on whether
  anything is happening:
  - **`LLMChatter.Bridge.ActivePollIntervalSeconds`** (default `0.2`)
    while players are online or background work is still in flight —
    direct player chat is picked up on this interval, so it stays well
    under a second
  - **`LLMChatter.Bridge.PollIntervalSeconds`** once the server is
    genuinely idle

  Both halves matter. A fixed fast poll keeps the bridge busy on an
  empty server; the slower interval applied unconditionally adds itself
  to every direct player reply. `_poll_delay()` makes that choice, and
  the timer-style jobs above self-rate-limit on their own intervals
  regardless of which one applies.

So the bridge is:

- one coordinator loop
- a `ThreadPoolExecutor`
- multiple worker tasks running in parallel

It is **not** "one loop that processes every message end to end by
itself."

### Event workers vs timer-style jobs

Reactive/event rows from `llm_chatter_events` are claimed in priority
order and then processed in worker threads via `process_single_event()`.

Timer-style jobs are separate worker submissions launched only when
their interval elapses:

- idle chatter
- bot questions
- pre-cache refill
- legacy ambient request processing
- tone regeneration
- Guild profile prewarming

These jobs share the same executor, but they are not fetched from the
event table.

### Group serialization

The bridge allows parallel processing overall, but events with the same
`group_id` are wrapped in a per-group lock. That means one party's work
is serialized even while different groups can process concurrently.

With `LLMChatter.PrioritySystem.BridgeYieldEnable = 1` (default) each
group has two lock lanes, one for high and critical events and one for
the rest, so queued filler work does not hold the lock that queued
urgent work needs. Both lanes still share the one worker pool.

### Event queue ordering

`llm_chatter_events` is fetched with:

- `status = 'pending'`
- `react_after <= NOW()` or null
- `expires_at > NOW()` or null
- `ORDER BY priority DESC, created_at ASC`

So event priority matters at claim time.

### Ambient queue ordering

`llm_chatter_queue` is processed FIFO:

- `ORDER BY created_at ASC`

`LLMChatter.MaxPendingRequests` currently gates this queue only.
Each row carries the message family selected by C++. Trade rows also
carry a value-only live inventory snapshot; Python never rerolls the
family or queries saved inventory state.

### Final message delivery ordering

Python inserts final rows into `llm_chatter_messages` with:

- `deliver_at = NOW() + delay_seconds`

C++ delivery now has two modes:

- fallback mode:
  - `WHERE delivered = 0 AND deliver_at <= NOW()`
  - `ORDER BY deliver_at ASC LIMIT 1`
- priority mode, when
  `LLMChatter.PrioritySystem.Enable = 1` and
  `LLMChatter.PrioritySystem.DeliveryOrderEnable = 1`:
  - ready rows are `LEFT JOIN`ed back to `llm_chatter_events`
  - ordered by `COALESCE(e.priority, 0) DESC, m.deliver_at ASC`

So urgent event-backed rows can now overtake filler rows at final
delivery time, while ambient rows with `event_id = NULL` stay lowest
priority.

### Party chat pacing gate

Party chat has an additional per-group pacing layer to avoid several
LLM-generated lines landing in the chat window at nearly the same time.

The gate uses `llm_party_chat_pacing`:

- Python inserts party messages with `group_id`, `delivery_policy`, and
  `delivery_reason`, then reserves the next visible slot for that group.
- Filler work such as idle chatter, bot questions, nearby-object
  comments, screenshot observations, and observer comments can defer
  before the LLM call when the group's party chat is already busy.
- Responsive and contextual messages are delayed only enough to avoid
  overlap. Urgent and bypass-style feedback can remain immediate.
- C++ delivery refreshes the pacing row when a party line is actually
  sent, so late delivery does not cause following lines to bunch up.
- C++ instant paths that do not use `llm_chatter_messages`, including
  pre-cached combat/state/spell reactions and farewell packets, record
  gate activity after sending. They are not delayed, but they still
  suppress immediate filler spam behind them.

### Current priority behavior and remaining limits

The system now has real priority behavior across multiple stages, but it
is still not a single perfect global scheduler across:

- legacy ambient requests
- event workers
- background timer jobs
- final delivery

What the priority system provides:

- centralized C++ event priority bands
- config-backed react ranges per tier (`PrioritySystem.ReactRange.*`)
- separate per-group lock lanes for urgent and other events in the
  bridge (`PrioritySystem.BridgeYieldEnable`)
- priority-aware final delivery ordering
  (`PrioritySystem.DeliveryOrderEnable`)

There is no provider-safety mode. The old `GlobalMessageCap` and
`TransportBypassGlobalCap` settings have been removed.

### Timing layers

There are two separate delays that are easy to confuse:

- **Reaction delay**: C++ sets `react_after` when queueing an event
- **Delivery delay**: Python sets `deliver_at` when writing the final
  message row

Most delivery delays use `calculate_dynamic_delay()` in
`chatter_shared.py`:

- `responsive=True` for player-directed replies: a uniform draw between
  `LLMChatter.ResponsiveDelayMin` and `ResponsiveDelayMax` (4-8 seconds
  by default), with no reading or typing simulation
- ambient/group conversation paths can also include reading time from
  `prev_message_length`

This separation is important if you plan to redesign priorities, because
priority currently influences claim order more than final speak order.

---

## 2c. Language and Localization

`LLMChatter.Language` decides what language bots speak and what language
names appear in. It is the module's own setting and is **not** the
worldserver's DBC locale — an English worldserver can serve Russian
chatter, and the two then disagree.

Everything that reaches a prompt resolves through the module setting:
the bridge does it from stable ids where the payload carries one
(creature, item, quest, zone, subzone), and C++ does it at event-build
time for names carried as text. Spell and achievement names have no id
in the payload, so the C++ resolution is the only one that happens for
those.

What the model receives is therefore consistent regardless of the
server's own locale. Where a translation is missing the English text is
used for that lookup alone, so partial coverage degrades entry by entry
rather than dropping a whole language.

Prompt flavor text is localized too, not just the output language. Zone,
dungeon and battleground flavor, and race speech profiles, are written
per language rather than fed to the model in English with an
instruction to reply in another — that produces stilted translation
instead of native phrasing.

The per-language tables live in `tools/locales/`, one module per locale,
with a registry in that package. `chatter_constants.py` keeps the
English defaults. Coverage is not uniform: ask the registry
(`locales.available("BG_LORE")`) rather than assuming.

## 3. C++ File Ownership

### `src/LLMChatterScript.cpp`

Registration coordinator only. Calls, in order:

- `AddLLMChatterWorldScripts()`
- `AddLLMChatterGuildScripts()`
- `AddLLMChatterGuildMemberScripts()`
- `AddLLMChatterGroupScripts()`, which in turn registers
  `AddLLMChatterGroupJoinScripts()`, `AddLLMChatterGroupQuestScripts()`
  and `AddLLMChatterDuelScripts()`
- `AddLLMChatterPlayerScripts()`
- `AddLLMChatterGuildWorldScripts()`
- `AddLLMChatterGuildPvPScripts()`
- `AddLLMChatterLootScripts()`
- `AddLLMChatterBGScripts()`
- `AddLLMChatterABScripts()`
- `AddLLMChatterRaidScripts()`
- `AddLLMChatterProximityFightScripts()`
- `AddLLMChatterCommandScripts()`
- `AddLLMChatterReplyHoldScripts()`
- `AddLLMChatterAmbientScripts()`
- `AddLLMChatterReactivityScripts()`
- `AddLLMChatterOnlineStateScripts()`

### `src/LLMChatterShared.cpp`

Owns shared helpers used across domains:

The shared timing logic now uses table-driven priority and reaction-delay
registries instead of a single long conditional block.

- `EscapeString()`
- `ChatterJsonEscape()`
- `GetZoneName()`
- `GetAreaNameForLocale()` — zone or subzone name in the module locale,
  enUS fallback, empty when absent
- `GetGeneralChannelName()` — exact General channel name for a zone,
  built in the worldserver DBC locale like the core's own channels
- `GetChatterClassName()`
- `GetChrRacesName()` — any race in `ChrRaces`, playable or not, in the
  module locale (`GetModuleLocale()`) with enUS as fallback (also names
  humanoid NPCs)
- `GetRaceName()` — the ten original races by name, any other race
  from `ChrRaces` (`GetChrRacesName()`)
- `SaveRaceNames()` — at startup, writes every race in `ChrRaces` with
  its `GetRaceName()` name to `llm_chatter_race_names`. The bridge's
  `get_race_name()` (`chatter_db.py`) names the original ten from
  `RACE_NAMES` and any other race ID from this table, so a prompt
  built from a character row names a custom race as event JSON does
- `BuildBotIdentityFields()` — emits `bot_name`, `bot_class`,
  `bot_race`, `bot_gender`, `bot_level` into event JSON
- `QueueChatterEvent()`
- `BuildBotStateJson()`
- `AppendRaidContext()`
- `GroupHasBots()`
- `GetChatterBots()` — General and Guild speaker pool: random bots plus
  online real players' alt bots while `LLMChatter.AltBots.Enable` is on
- `IsChatterSpeakerAllowed()` — the speaker rule used by loot and by
  General/Guild delivery (pure part in `src/LLMChatterBotSource.h`,
  standalone-tested)
- `CanSpeakInGeneralChannel()`
- `GetTextEmoteName()` — reverse emote ID-to-name lookup (170+ entries)
- `SendUnitTextEmote(Unit*, uint32, const std::string&)` — unified text emote
  sender for any unit (bot or creature); both `SendBotTextEmote` overloads
  delegate to this; `SendCreatureTextEmote` was removed in favour of this
  single shared implementation
- `IsEventOnCooldown()` / `SetEventCooldown()` — shared event cooldown
  helper (cache-first, DB fallback) used by world, ambient, and nearby
- `LoadNamedBossCache()` / `IsLLMChatterBoss()` - the shared named-boss
  cache and classifier
- shared link conversion helpers
- shared emote and delivery helpers

Critical contract:

- direct callers of `QueueChatterEvent()` must provide `extraData` that
  is already SQL-safe for insertion into a single-quoted SQL string
- identity fields from `BuildBotIdentityFields()` carry `bot_gender`, and
  some hooks add `player_gender`; prompts get their genders from
  `chatter_member_gender.py`, which looks characters up in the database by
  name or guid and builds the shared "Genders:" line

### `src/LLMChatterWorld.cpp`

Owns world and environment behavior:

- `LLMChatterWorldScript`
- `LLMChatterGameEventScript`
- `LLMChatterALEScript`
- delivery tick coordination only
- ambient and nearby delegation only
- transport polling and route announcements
- world-private `QueueEvent()`

### `src/LLMChatterDelivery.cpp`

Owns outbound delivery behavior:

- `DeliverPendingMessagesImpl()`
- DB polling for ready `llm_chatter_messages` rows
- pre-send facing selection
- party, raid, BG, yell, and General delivery paths
- post-send delivery and retry updates

### `src/LLMChatterAmbient.cpp`

Owns ambient world/event behavior:

- day/night transitions
- holiday start/stop routing
- weather state and transition handling
- ambient zone selection and faction choice
- message-family selection
- trade-item snapshot requests after trade is selected
- ambient chatter queue writes

### `src/LLMChatterLoot.cpp` and `src/LLMChatterLoot.h`

Own real ungrouped-playerbot loot announcements: `OnPlayerLootItem`
capture, one RNG decision per loot source, uniform item reservoir
sampling, bounded per-bot aggregation, audience/cooldown checks, and
`bot_loot_item` queueing.

### `src/LLMChatterTrade.cpp` and `src/LLMChatterTrade.h`

Own demand-driven scans of the selected ambient seller's backpack and
equipped bags. Only tradeable, non-conjured, non-quest, non-expiring
items are eligible. A configurable quality-weighted reservoir chooses one
slot, and the result is copied into a value-only snapshot.

### `src/LLMChatterNearby.cpp`

Owns nearby scan behavior:

- nearby-object and nearby-creature scanning
- POI helper structs and interest scoring
- nearby-local cooldown state
- direct nearby event queue insertion

### `src/LLMChatterGroupInternal.h`

Shared internal header for the group domain TUs:

- struct definitions: `GroupJoinEntry`, `GroupJoinBatch`,
  `QuestAcceptEntry`, `QuestAcceptBatch`
- extern declarations for all shared cooldown maps, batch containers,
  mutexes, emote cooldowns
- `EmoteTargetType` enum
- shared helper and domain entry-point declarations

### `src/LLMChatterGroup.cpp`

Retains core group glue:

- shared state variable definitions
- shared helpers: `GroupHasRealPlayer`, `GetRandomBotInGroup`,
  `CountBotsInGroup`, `IsLikelyPlayerbotControlCommand`, pre-cache
  helpers
- MultiBot-Chatless bridge coexistence. By default,
  `mod-multibot-bridge` owns `MBOT` packets and mod-llm-chatter only
  suppresses its own ignored-addon debug log for that hidden protocol.
  It does not consume or block the addon's communication in this mode.
  When `LLMChatter.MultiBotCompat.Enable = 1`, a fallback handler
  answers handshake, ping, roster, state, and detail refreshes for
  installs without the bridge
- `CleanupGroupSession()` coordinator
- thin `LLMChatterGroupPlayerScript` wrappers
- group registration

### `src/LLMChatterGroupCombat.cpp`

Owns the moved group PlayerScript implementation bodies plus the
remaining zone/state helpers:

- kill, death, loot, combat, chat, level, quest objectives, quest
  complete, achievement, spell, resurrect, corpse run, dungeon entry,
  and emote dispatch hook implementations
- `HandleGroupPlayerUpdateZone()`
- `CheckGroupCombatState()`
- file-local `QueueStateCallout()`

### `src/LLMChatterGroupJoin.cpp`

Owns join batching and GroupScript:

- `QueueBotGreetingEvent()`
- `EnsureGroupJoinQueued()`
- `FlushGroupJoinBatches()`
- `LLMChatterGroupScript` (GroupScript: `OnAddMember`, `OnRemoveMember`
  with farewell, `OnDisband`). Each hook first calls the group awareness
  bookkeeping (`NoteGroupMemberAdded` / `NoteGroupMemberRemoved` /
  `NoteGroupDisbanded`), before any feature gate.

### `src/LLMChatterGroupAwareness.cpp`

Owns group awareness for bots speaking outside party chat (see 13q2):

- the process epoch, per-group membership revisions from one global,
  never-reset counter, and per-membership `member_since` times
- `BuildSpeakerGroupJson()`: the `group` object of a bot speaker
- `BuildSpeakerGroupsField()` / `AppendSpeakerGroups()`: the
  `speaker_groups` delivery guard in event `extra_data`
- `BuildBotGroupsField()` / `AppendCandidateGroups()`: `bot_groups`
  plus the guard for guid-list payloads (General replies, transport)
- `SpeakerGroupDropReason()`: the delivery check; the pure comparison is
  in `src/LLMChatterGroupGuard.h` (standalone-tested)

### `src/LLMChatterGroupEmote.cpp`

Owns emote reaction system:

- `DelayedMirrorEmoteEvent`, `DelayedCreatureMirrorEmoteEvent`
- emote static data: mirror map, denylist, combat callouts, contagious
  set
- `HandleEmoteAtGroupBot()`, `HandleEmoteAtUngroupedBot()`,
  `HandleEmoteAtCreature()`, `HandleEmoteObserver()`
- `EvictEmoteCooldowns()`

### `src/LLMChatterGroupQuest.cpp`

Owns quest accept batching and CreatureScript:

- `FlushQuestAcceptBatches()`
- `LLMChatterCreatureScript` (`CanCreatureQuestAccept` with
  debounce/immediate paths)

### `src/LLMChatterPlayer.cpp`

Owns player General-channel behavior:

- `LLMChatterPlayerScript`
- `EnsureBotInGeneralChannel()`
- General chat cooldowns
- `OnPlayerCanUseChat(..., Channel*)`
- writes to `llm_general_chat_history`

### `src/LLMChatterBG.cpp`

Owns battleground-specific hooks and BG queue helpers.

### Other C++ units

The remaining units, with their full ownership in the C++ module map of
`docs/mod-llm-chatter-architecture.md`:

- `LLMChatterAB.cpp/.h`, `LLMChatterABActor.h`, `LLMChatterABPending.h`,
  `LLMChatterABScore.h` - Arathi Basin observation, banner-click actor
  attribution, pending node changes and score milestones (section 13)
- `LLMChatterBGDelivery.cpp/.h` - BG match identities and the shared BG
  final-send guard
- `LLMChatterRaid.cpp/.h` - raid boss pull/kill/wipe hooks (section 13a)
- `LLMChatterGroupLootRoll.cpp` - Need/Greed roll comments
- `LLMChatterGroupPvP.cpp` - overworld PvP reactions inside the group
- `LLMChatterDuel.cpp` - duel start/end reactions inside the group
- `LLMChatterProximity.cpp/.h` - ordinary proximity scans and scenes
  (section 13q)
- `LLMChatterProximityFight.cpp/.h` - duel and PvP onlooker reactions
- `LLMChatterBossDialogue.cpp/.h` - boss pre-aggro dialogue
- `LLMChatterReplyHold.cpp/.h` - keeps a standing bot in place while its
  reply to a player is pending
- `LLMChatterOnlineState.cpp/.h` - on logout marks only the character
  that left offline, so a bot logging out does not flag the other
  characters of its account (the real player included) as offline
- `LLMChatterScreenshot.cpp/.h` - screenshot mailbox polling (section 13p)
- `LLMChatterVoice.cpp/.h`, `LLMChatterVoiceCapture.h` - voice (TTS)
  mailbox records, listener presence and the say/yell broadcast capture
  (section 13zc)
- `LLMChatterGuild.cpp/.h` - player-driven Guild chat sessions and login
  greetings (sections 13s and 13t)
- `LLMChatterGuildMembers.cpp` - Guild join, rank and MOTD events
  (section 13w)
- `LLMChatterGuildWorld.cpp/.h` - Guild world events (section 13x)
- `LLMChatterGuildPvP.cpp/.h` - open-world PvP reactions outside the group
  (section 13y)
- `LLMChatterAudience.cpp/.h`, `LLMChatterThemedAudience.cpp/.h` - online
  real-player audiences and listener JSON for themed topics
- `LLMChatterCommand.cpp` - the `.llmc` command bridge for the Chatter
  Companion addon
- `LLMChatterJsonFields.h` - whitespace-tolerant readers for JSON read back
  from MySQL
- `LLMChatterConfig.cpp/.h` - config loading
- `llm_chatter_loader.cpp` - module entry point

---

## 4. Current Python File Ownership

### Bridge and orchestration

- `tools/llm_chatter_bridge.py`
- `tools/chatter_event_registry.py`
- `tools/chatter_ambient.py`
- `tools/chatter_loot.py`
- `tools/chatter_world_events.py` - transport, weather, holiday, minor
  event and day/night handlers served through General
- `tools/chatter_healthcheck.py` - startup health check
- `tools/chatter_party_gate.py` - party chat pacing gate

Full per-file ownership is in the Python module maps of
`docs/mod-llm-chatter-architecture.md`.

### Group domain

- `tools/chatter_group.py`
- `tools/chatter_group_handlers.py`
- `tools/chatter_handler_pipeline.py`
- `tools/chatter_group_prompts.py`
- `tools/chatter_group_state.py`
- `tools/chatter_duel.py`

### Routing and handler pipeline

The bridge no longer relies only on a manually maintained in-file
handler map.

- `chatter_event_registry.py` is now the Python-side event registry for
  live event types, handler module/function resolution, producer notes,
  and payload-field documentation
- `build_handler_map()` dynamically imports handlers from that registry
  during bridge startup
- `player_general_msg` still uses a local adapter path because its
  function signature differs from the group-event handlers
- `chatter_handler_pipeline.py` centralizes the shared setup/teardown
  path used by most single-reaction `bot_group_*` handlers via
  `run_group_handler()`

### General/shared support

- `tools/chatter_general.py`
- `tools/chatter_group_general_reaction.py` - queues and handles
  `bot_group_general_reaction` events so grouped bots can react in party
  chat to bot-authored General lines
- `tools/chatter_shared.py`
- `tools/chatter_text.py`
- `tools/chatter_llm.py` — LLM call dispatch, system prompt splitting
- `tools/chatter_db.py`
- `tools/chatter_links.py`
- `tools/chatter_events.py`
- `tools/chatter_prompts.py`
- `tools/chatter_persona.py` - bot persona (identity + real event
  mood) for Party, Guild and General prompts
- `tools/chatter_threads.py` - party conversation threads (continuity,
  subject changes, lingering feelings)
- `tools/chatter_constants.py` and the per-locale tables in
  `tools/locales/`
- `tools/chatter_cache.py`
- `tools/talent_catalog.py`
- `tools/spell_names.py`
- `tools/talent_data.py`
- `tools/llm_compat.py` - model capability profiles and parameter
  rejection recovery
- `tools/llm_providers.py` - config-driven provider request building,
  shared verbatim with mod-llm-guide
- `tools/chatter_structured.py` - structured output contracts
- `tools/chatter_mode.py` - normal/roleplay voice rules
- `tools/chatter_general_length.py` - General player-reply length bands
- `tools/chatter_identity.py` / `tools/chatter_identity_jobs.py` -
  persistent profiles and Guild profile prewarming
- `tools/chatter_memory.py` - persistent bot-player memory
- `tools/chatter_member_gender.py` - character gender lookups
- `tools/chatter_player_context.py` - the real player's description
- `tools/chatter_class_style.py` - Light/Shadow priest class naming
- `tools/chatter_themed_topics.py`, `tools/chatter_progression.py`,
  `tools/chatter_lore_data.py`, `tools/chatter_rumor_data.py`,
  `tools/chatter_trainer_rumor_data.py` - themed topics and rumors
- `tools/chatter_location_topics.py` - location topics

### Guild

- `tools/chatter_guild.py`
- `tools/chatter_guild_player.py`
- `tools/chatter_guild_login.py`
- `tools/chatter_guild_events.py`
- `tools/chatter_guild_event_common.py`
- `tools/chatter_guild_world_events.py`
- `tools/chatter_guild_pvp_events.py`
- `tools/chatter_guild_profile.py`

### BG / raid support

- `tools/chatter_battlegrounds.py`
- `tools/chatter_bg_prompts.py`
- `tools/chatter_bg_flag_timeline.py`
- `tools/chatter_ab.py`
- `tools/chatter_bg_delivery.py`
- `tools/chatter_raid_base.py`
- `tools/chatter_raids.py`
- `tools/chatter_raid_prompts.py`

### Emote reaction

- `tools/chatter_emote_reaction.py`
- `tools/chatter_emote_observer.py`

### Proximity chatter

- `tools/chatter_proximity.py`
- `tools/chatter_party_presence.py` (group awareness, see 13q2)
- `tools/chatter_proximity_pacing.py`
- `tools/chatter_instance_context.py`
- `tools/chatter_boss_dialogue.py`

### Screenshot vision

- `tools/screenshot_agent.py`
- `tools/screenshot_proximity.py`
- `tools/chatter_screenshot_handler.py`
- `tools/chatter_screenshot_context.py`

### Voice (TTS)

- `tools/tts_agent.py`
- `tools/tts_engines.py`
- `tools/voice_map.json`

### Development tools

- `tools/chatter_request_logger.py`
- `tools/chatter_log_viewer.py`
- `tools/import_smoke_check.py`
- `tools/generate_talent_data.py`
- `tools/populate_subzone_lore.py`
- `tools/tests/`

---

## 4b. Config Pipeline

C++ and Python read configuration independently. There is no C++ →
Python config relay.

- **C++ config**: `LLMChatterConfig.cpp` loads values from
  `mod_llm_chatter.conf` via the AzerothCore `sConfigMgr` API. These
  are values that C++ needs at runtime (cooldowns, chances for C++
  hooks, thresholds). Stored as member variables in `LLMChatterConfig`.

- **Python config**: `parse_config()` in `chatter_shared.py` reads the
  same `.conf` file directly from disk on bridge startup. Values are
  stored in a Python dict and accessed via `config.get('Key', default)`.
  Python-only config keys (e.g., `BotQuestionChance`, `IdleChance`,
  `ActionChance`, `ConversationBias`) are never loaded by C++ — they
  exist only in the `.conf` file and are read only by Python.

When adding a new Python-only config key:
1. Add the key + comment to `conf/mod_llm_chatter.conf.dist`
2. Add the key to your active server config file
3. Read it in Python via `config.get('LLMChatter.GroupChatter.KeyName', default)`
4. No C++ changes needed

Some narrow server-side compatibility switches may be read directly
through `sConfigMgr` instead of being stored on `LLMChatterConfig`.
`LLMChatter.MultiBotCompat.Enable` follows that shape.

### Server-side player-chat prefix filtering

`LLMChatter.PlayerChat.IgnoredPrefixes` is a comma-separated, default-empty
denylist for server-specific protocols sent through visible player chat or
for admin-command prefixes. It is not needed for normal `SendAddonMessage`
protocol prefixes, which arrive as `LANG_ADDON` and are already ignored. C++
parses the setting on startup and `.reload config`, publishes an immutable
snapshot, and applies it to real-player Party, General, Guild, and `/say`
input. Matching ignores leading whitespace and ASCII letter case.
Configured entries are trimmed at both ends, so a trailing space cannot be
used to require a separator; use an unambiguous punctuation-bearing prefix.

The check runs before chat-history writes, cooldowns, Guild-session changes,
login-greeting cancellation, or event queueing. Existing addon-payload and
Playerbot-command filters remain in place. Because matching is literal prefix
matching, configure punctuation or otherwise unambiguous server-specific
values rather than ordinary words.

| Key | Default | Owner | Purpose |
|---|---|---|---|
| `PlayerChat.IgnoredPrefixes` | empty | Server | Drop configured player-chat prefixes before persistence or generation |

---

## 5. Supported Providers

Configured through:

- `LLMChatter.Provider`
- `LLMChatter.Model`

Supported providers:

- Anthropic
- OpenAI
- Google Gemini
- OpenRouter
- Ollama
- Any OpenAI-compatible server (`openai_compatible`)

`LLMChatter.LabelModel` sends calls whose label matches
`LLMChatter.LabelModel.Labels` (comma-separated fnmatch patterns over
the `label=` of each `call_llm()` call, which the request log records)
to a second model on the same provider, for example a
stronger model for party chat and replies to the player while ambient
General chatter stays on a cheaper one. Unmatched calls keep
`LLMChatter.Model`. Quick analysis is unaffected (`QuickAnalyze.Model`).
When both keys are set, the startup health check makes the same live
probe for `LabelModel` as for `LLMChatter.Model`, reported as its own
`LabelModel connectivity` line.

Changing models normally requires only the provider and model ID. The
bridge resolves a conservative capability profile for OpenAI-compatible
targets, including direct OpenAI, Google, OpenRouter, Ollama, and
`openai_compatible`. Known
sampling models receive `temperature`; known reasoning models receive
their supported token-limit shape and configured reasoning effort;
unrecognized direct OpenAI models start without optional parameters.

One ordered capability table in `llm_compat.py` owns model matching. Specific
model rules precede family fallbacks, and both request parameters and token
budgets use the resolved capabilities. GPT-6 Luna and GPT-6 Sol support
explicit `none`; GPT-6 Astra and GPT-6.1 Sol retain the reasoning fallback.
OpenRouter routing and fine-tuned IDs are normalized before model matching.

If a provider explicitly rejects `temperature`, `reasoning_effort`,
`max_tokens`, or `max_completion_tokens`, the bridge adjusts that one
parameter, retries the rejected request, and caches the successful shape
for that provider/model until restart. This recovery is limited to HTTP 400
or 422 errors and prefers the provider's structured parameter/code fields;
other failures are not hidden or retried by this compatibility path.

Generic provider error types such as `invalid_request_error` are not treated
as parameter rejection codes by themselves. When a model supporting `none`
rejects `ReasoningEffort = none`, the retry also removes temperature and
expands the completion budget before allowing the model's default reasoning.

OpenAI reasoning tokens share the completion-token budget. The bridge applies
`OpenAI.MaxTokensMultiplier` when reasoning is enabled, left at the model
default, or cannot be disabled by the selected model. The multiplier is
clamped to 1-8 and is skipped for models such as Luna when they accept
`ReasoningEffort = none`.

Anthropic models that think by default (for example `claude-haiku-5-5`)
spend part of the output budget on thinking before any reply text, so a
short chatter budget can end with no text at all. Two bridge settings
control this:

- `Anthropic.Thinking`: `disabled` (template default), `adaptive`, or
  empty to omit the field and use the model's default. `disabled` keeps
  chatter fast and complete. If the key is absent, nothing is sent.
- `Anthropic.MaxTokensMultiplier`: multiplies every Anthropic output
  budget, clamped to 1-8; absent means 1.

Both apply to the bridge, the startup health probe and the host
screenshot agent. If a model explicitly rejects `temperature` (newer
models such as `claude-haiku-5-5` reject it) or the configured
`thinking` mode (some models cannot turn thinking off), the bridge drops
that field, retries, and remembers the correction for that model until
the process restarts. The same HTTP 400/422 rules as above apply. These
are Python settings: after changing them, restart only the chatter
bridge (and the screenshot agent if it is running); no worldserver
restart or compilation is needed.

Examples:

```ini
LLMChatter.Provider = anthropic
LLMChatter.Model = haiku
```

```ini
LLMChatter.Provider = anthropic
LLMChatter.Model = claude-haiku-5-5
LLMChatter.Anthropic.Thinking = disabled
LLMChatter.Anthropic.MaxTokensMultiplier = 1.5
```

```ini
LLMChatter.Provider = openai
LLMChatter.Model = gpt-6-luna
LLMChatter.OpenAI.ReasoningEffort = none
LLMChatter.OpenAI.MaxTokensMultiplier = 4
```

```ini
LLMChatter.Provider = google
LLMChatter.Model = gemini-3.1-flash-lite
```

```ini
LLMChatter.Provider = google
LLMChatter.Model = gemini-2.5-flash
LLMChatter.Google.ThinkingBudget = 0
```

```ini
LLMChatter.Provider = openrouter
LLMChatter.Model = openai/gpt-4o-mini
LLMChatter.OpenRouter.ApiKey = sk-or-v1-xxxxx
```

Reasoning is opt-in for OpenRouter. An empty effort preserves the
provider/model defaults; `none` explicitly disables reasoning on hybrid
models. Higher efforts share the response token budget with visible
output, so increase the multiplier when responses become empty or
truncated:

```ini
LLMChatter.Provider = openrouter
LLMChatter.Model = deepseek/deepseek-v4-flash
LLMChatter.OpenRouter.ReasoningEffort = high
LLMChatter.OpenRouter.ReasoningExclude = 1
LLMChatter.OpenRouter.MaxTokensMultiplier = 5
```

`ReasoningExclude` hides reasoning text returned by OpenRouter but does
not reduce reasoning-token usage or cost. The multiplier is ignored
when the effort is empty or `none`. OpenRouter effort values are passed
through without client-side validation because support varies by model.

Structured output asks OpenRouter to use only endpoints that accept every
requested parameter (`provider.require_parameters`). For a model whose
endpoints cannot take `reasoning` together with the JSON schema, OpenRouter
answers HTTP 404 with the routing step "Filter by Parameters". When the
effort is `none`, which only asks hybrid models not to think, the bridge
retries that request without the reasoning object, keeps the schema and the
routing requirement, and after a successful retry remembers this for that
model's structured requests until restart. Free-text requests keep sending
`none`. The output budget is not raised for the retry: on a hybrid model
whose schema-capable endpoint then thinks by default, expect more latency
and token use, or an empty reply if reasoning exhausts the budget; raise
`LLMChatter.MaxTokens` or pick a non-hybrid model if that happens. Any
other effort is the user's explicit choice and is never
dropped: the call fails and the bridge logs, once per model, that
`OpenRouter.ReasoningEffort` or the model should change.

```ini
LLMChatter.Provider = ollama
LLMChatter.Model = qwen3:4b
```

Ollama context size must be configured on the Ollama server with
`OLLAMA_CONTEXT_LENGTH` or `PARAMETER num_ctx` in a Modelfile; the
OpenAI-compatible endpoint does not accept it per request. Verify the loaded
context with `ollama ps`. `Ollama.DisableThinking = 1` sends
`reasoning_effort = none` and retains `/no_think` as a model fallback.

```ini
LLMChatter.Provider = openai_compatible
LLMChatter.Model = your-model-id
LLMChatter.OpenAICompatible.BaseUrl = http://host.docker.internal:8080/v1
LLMChatter.OpenAICompatible.ApiKey =
```

`openai_compatible` covers any server implementing the OpenAI Chat
Completions API, local or hosted. It sends only the base URL, the API key (a
placeholder when the key is empty, for servers that need none) and the
standard request fields; no OpenRouter attribution headers or
provider-routing fields are added, and a reasoning switch only when
`OpenAICompatible.ReasoningEffort` is set.
`OpenAICompatible.ReasoningFormat` chooses its wire shape: top-level
`reasoning_effort` (default), `{"reasoning": {"effort": ...}}`, or
`{"thinking": {"type": "disabled"}}` (effort `none` only). If the server
rejects a `none` / `disabled` request in any shape, the bridge retries once
without it and remembers that for the server; a rejected real effort is
never dropped. The startup health check reports the switch and warns when a
setting cannot be sent. There are no defaults: the bridge refuses to start
when `OpenAICompatible.BaseUrl` or `LLMChatter.Model` is empty, and the
model ID is sent verbatim without alias mapping. Structured output sends a
plain `json_schema` `response_format`, so enable it only when the server
supports that. `LabelModel` works on this provider like any other. Setting
`LLMChatter.QuickAnalyze.Provider = openai_compatible` while the main
provider differs requires `LLMChatter.QuickAnalyze.Model` as well; a missing
URL or model stops the bridge at startup and the health check reports it,
instead of silently analysing on the main provider.

### System prompt support

`call_llm()` in `chatter_llm.py` sends a separate system message when
the prompt builder provides one. Builders return a `PromptParts` object
(from `chatter_shared.py`) instead of a plain string, constructed
explicitly as `PromptParts(user_prompt, system_block)`: the builder
decides which text is format/rules instructions and which is the scene.
`PromptParts` subclasses `str` (its value is the two parts joined) and
keeps them as `user_prompt` and `system_prompt`. `_split_prompt()` in
`chatter_llm.py` does no boundary detection: it returns those stored
attributes, or treats the whole value as user text when there is no
system block.

Provider behavior:

- **Anthropic**: system content passed via the `system=` parameter
  on the API call (native system prompt support); sampling temperature
  and the configured thinking mode are sent through `extra_body` for
  Anthropic SDK v1 compatibility (see the `Anthropic.Thinking` and
  `Anthropic.MaxTokensMultiplier` notes in the provider settings above)
- **OpenAI**: system content sent as a `{"role": "system", ...}`
  message prepended to the messages array. Modern reasoning models use
  `max_completion_tokens`; custom temperature is used only with a
  compatible reasoning effort, and `OpenAI.ReasoningEffort` can select
  an effort such as `none` for short-form chat. Stale reasoning settings
  are ignored when switching back to a sampling model. Reasoning-capable
  requests receive a configurable output-budget multiplier when hidden
  reasoning can be active
- **Google Gemini**: uses Google's OpenAI-compatible chat-completions
  endpoint, so system content is sent as a system role message
- **OpenRouter**: uses OpenRouter's OpenAI-compatible
  chat-completions endpoint with optional attribution headers and an
  opt-in `reasoning` object for normal and quick-analysis requests
- **Ollama**: same system-role message shape; context is configured on the
  Ollama server, and thinking can be disabled through the compatibility
  parameter plus a `/no_think` fallback

The shared `llm_compat.py` layer owns cross-model parameter capability
selection and the narrow unsupported-parameter recovery path. The shared
`llm_providers.py` turns the provider settings into request options.
Both files are mirrored verbatim in mod-llm-guide. Clients, prompts and
call dispatch remain in `chatter_llm.py`, keeping model quirks out of
the feature and prompt modules.

When a plain string is passed to `call_llm()` instead of
`PromptParts`, the entire prompt is sent as a single user message
(backward-compatible behavior).

### Key helpers in `chatter_llm.py` and `llm_providers.py`

| Function | Purpose |
|---|---|
| `_split_prompt()` | Returns a `PromptParts` object's stored system and user parts, or `(None, text)` for a plain string |
| `_build_chat_messages()` | Assembles the provider-specific messages array |
| `_ollama_user_msg()` | Formats the user message for Ollama's chat API |
| `llm_providers.build_compatible_chat_request()` | Builds the shared production request used by normal calls, quick analysis, and the health probe, including Gemini reasoning/thinking and opt-in OpenRouter reasoning settings |
| `llm_providers.anthropic_request_options()` | Anthropic output budget plus optional `temperature` / `thinking` fields |
| `llm_providers.openrouter_headers()` | Builds optional OpenRouter attribution headers |
| `llm_compat.build_chat_options()` | Selects safe token, sampling, and reasoning parameters for a provider/model target |
| `llm_compat.create_chat_completion()` | Retries explicit parameter rejections and caches the learned correction |

---

## 6. Chatter Modes

Configured through:

- `LLMChatter.ChatterMode`

Modes:

- `normal`: playerbots speak as people playing WoW
- `roleplay`: in-character, race/class-influenced chat

The Python prompt builders use `chatter_mode.py` as the canonical voice
contract. Normal mode applies to playerbot speech in General, Party,
Guild, Battleground, Raid, screenshot reactions, emote reactions, and
playerbot proximity `/say`. It has a friendly and respectful baseline,
allows polite, quiet, dry, playful, blunt, or occasionally mildly salty
players, and avoids making toxicity or forced gamer slang the default.

Normal prompts treat race, class, level, health, travel, weather, and
locations as character or game state rather than sensations physically
experienced by the speaker. Character backstories and race/class
worldview material are prompt inputs only in roleplay mode. Memory
callbacks in normal mode are framed as remembered gameplay events.

Actual NPCs are the exception: they always remain lore-friendly,
in-world speakers. Proximity chatter can contain NPCs and playerbots in
the same scene, so `chatter_proximity.py` applies the voice rule per
speaker using the existing `is_npc` payload field.

Changing `LLMChatter.ChatterMode` requires a bridge restart. Because
`llm_group_cached_responses` has no mode column, bridge startup removes
only `ready` pre-cache rows and then refills them under the active mode;
used and expired history is left to normal cache hygiene.

### General player-reply length variety

Substantive General replies use weighted short, medium and developed bands
in both normal and roleplay modes. Configure
`LLMChatter.GeneralChat.PlayerReplyLengthWeights` (default `35,45,20`)
and `PlayerReplyLengthMaxima` (default `75,150,240`). These produce
approximate bands of 1-75, 76-150 and 151-240 characters. Player intent and
conversational scale take priority: a simple answer should stay simple,
and a bot should never add filler to meet a target.

A followup avoids the primary's band; each continuation avoids the last
successfully queued line's band when another band has positive weight.
A configuration enabling only one band is honored. Chosen hints are kept
through repair and recorded as `general_reply_length_tier` in request
metadata. Existing sentence-aware delivery cleanup still caps messages
at 255 characters. Truly brief casual turns keep their separate tier and
repair rules and do not expand into extended conversations. Only the
spoken words count toward a brief turn's limits; a leading `*action*` is
delivered as a separate emote and does not count. A proximity reply to
the player that is still too long after its one repair is shortened by
`bound_brief_casual_response()`, never dropped.

This policy does not change Party, Guild or autonomous General lengths.
Both configuration settings require a chatter bridge restart. Prompt
coverage verifies which guidance is sent, but actual length distribution
and conversational feel should be assessed with the configured live model.

### Persona coherence

A bot always speaks as the same person in Party, Guild and General chat.
Nothing random overrides its identity.

- **Identity**: grouped bots use the traits, tone and (roleplay)
  backstory assigned when they joined, in Party, Guild and General
  alike. Other bots use their stored identity if they have one.
  Otherwise they get a stable fallback derived from the bot, the same
  on every message and in every channel, instead of new random traits
  per reply. Normal mode keeps its player-style personality and never
  receives backstories.
- **Mood**: comes only from real events (kills, loot, deaths, wipes,
  level-ups...) and is shared across channels, so a bot that just wiped
  sounds gloomy in guild chat too. Each new event nudges the mood back
  toward neutral before applying its own effect, and a mood with no
  events for two hours is ignored. A neutral bot gets no mood line at
  all. Conversations have no random
  per-message moods; emotions shift only in reaction to what is said,
  through each speaker's personality.
- **Flavor**: optional creative angles and background feelings
  ("spices") still add variety, but they are rarer and worded as
  subordinate to the speaker's personality.
- **Backstory reach**: in roleplay mode, party idle chatter and idle
  conversations include the backstory at
  `LLMChatter.Backstory.IdleChance` percent (default 100). Party event
  reactions, replies to the player and multi-bot party conversations
  include each speaker's backstory at
  `LLMChatter.Backstory.PartyReactionChance` percent (default 50);
  quick casual replies never do.

General and Guild now prepare missing roleplay profiles before a selected
bot speaks. Traits are chosen from the existing personality pools; tone
and backstory use the same generators as Party. Existing nonempty fields
are reused, including manual edits. The first use can take longer because
it may require tone and backstory generation before the speech request.
Generation failures leave a stable fallback voice and retry missing fields
after `LLMChatter.Profile.RetrySeconds` (default 300).
Both generators see the bot's name, gender, race and class, the race
outlook and history, the class calling (Light or Shadow for priests) and
the race+class note (when `LLMChatter.RaceClassNotes.Enable` is on), so
the tone and backstory fit the character's people and calling.

Persistent roleplay profiles are independent of journal memory. With
`Memory.Enable=0`, Party retains its existing random session traits;
General and Guild honor that active session identity while the bot is
in the group. Outside a group they reuse the persistent profile.
`Memory.IdentityVersion` still intentionally regenerates the persistent
identity. Normal mode retains its player-style personality and does not
create roleplay backstories.

General and Guild independently include each speaker's backstory at
`Backstory.GeneralChance` and `Backstory.GuildChance` (both default 25).
A conversation can therefore include none, some or all backgrounds.
Traits and tone are always supplied. Sampling affects prompt context
only, never storage; it stays fixed across repairs and continuation turns.
These gates include player replies, while conversational brevity rules
still apply. Party's existing gates and brief-reply exclusion are unchanged.

For Guild invitations, the bridge discovers accepted membership on its
next profile scan: `Profile.GuildScanIntervalSeconds` defaults to 15,
and `Profile.GuildBatchSize` defaults to 2 profiles per scan. Only guilds
with a current online real-player Guild session qualify. Existing members
are backfilled at the same bounded rate, and selected speakers are checked
before speech regardless of scan progress. Bot-only guilds are excluded.
If both Guild player replies and login greetings are disabled, no real-player
Guild session exists for prewarming; selected-speaker preparation remains.
No C++ build or schema migration is needed for this profile change; activate
Python/config changes by restarting the chatter bridge when deploying.

| Key | Default | Meaning |
|---|---|---|
| `LLMChatter.Persona.TwistChance` | 25 | Percent of prompts that get an optional creative angle |
| `LLMChatter.Persona.SpiceChance` | 30 | Percent of prompts that get background feelings at all |
| `LLMChatter.PersonalitySpiceCount` | 2 | How many background feelings when the spice roll passes |

All three are bridge-side settings and need a bridge restart.

### Conversation threads (party, guild, General)

Party idle chatter, guild chat and the General channel now behave
like people talking rather than a fresh random topic each time. Each
party has its own thread, each guild has one, and each zone's General
channel has one per faction; whoever speaks next picks up or shifts
that talk through their own personality. Guild and General can be
switched off separately (`Threads.GuildEnable`,
`Threads.GeneralEnable`).

- A subject usually runs for a few exchanges, then drifts to something
  related, gets called back later ("about what you said earlier"), or
  gives way to a fresh one. Fresh subjects mostly come from what a bot
  personally cares about, then from the surroundings, and only
  occasionally from the random topic pool.
- Feelings linger: if a bot was stung or delighted, that carries into
  the next exchanges even after the subject changes, and shows through
  its personality. Disagreements are real but friendly.
- Your party messages blend in: bots answer you and weave the ongoing
  subject in when it relates, then may drift back to it later.
- Events interrupt: after a fight or loot, the talk can resume if the
  subject still has life in it. A wipe or a death takes over the
  conversation. In roleplay, events are named in-world ("a task finished
  and handed in", "someone grew stronger", "something found"), never by
  their game terms; normal mode keeps the plain names ("quest
  complete").
- Nothing is scripted. Each exchange gets a soft nudge the model may
  ignore, and every kind of move stays possible. Now and then a bot is
  explicitly allowed a believable surprise: changing its mind, going
  off on a tangent or taking an unexpected stance.
- The model reports the thread state in the same call, so there are no
  extra LLM calls. Only lines that were actually delivered in game
  count: an exchange that was dropped or never spoken leaves no trace.
- The state lives in bridge memory for the group session and is
  cleared when the group ends or the bridge restarts.

| Key | Default | Meaning |
|---|---|---|
| `LLMChatter.Threads.Enable` | 1 | Turn conversation threads on or off |
| `LLMChatter.Threads.GuildEnable` / `GeneralEnable` | 1 / 1 | Per-channel switches for guild chat and the General channel |
| `LLMChatter.Threads.HistorySize` | 5 | Finished subjects remembered for callbacks |
| `LLMChatter.Threads.ExchangeDecay` | 70 | Percent of energy a subject keeps per exchange (stickiness) |
| `LLMChatter.Threads.CoolMinutes` | 15 | Minutes of silence that halve a subject's energy |
| `LLMChatter.Threads.FeelingTurns` | 3 | Exchanges a lingering feeling stays visible |
| `LLMChatter.Threads.PersonaTopicWeight` | 60 | Fresh subjects from a bot's own interests |
| `LLMChatter.Threads.SurroundingsTopicWeight` | 30 | Fresh subjects from the surroundings |
| `LLMChatter.Threads.PoolTopicWeight` | 10 | Fresh subjects from the random topic pool |
| `LLMChatter.Threads.LocationTopicWeight` | 40 | Fresh subjects tied to the place the speakers share (section 13za) |
| `LLMChatter.Threads.SurpriseChance` | 12 | Percent of exchanges that explicitly allow a surprise |
| `LLMChatter.Threads.HighEnergyThreshold` / `LowEnergyThreshold` | 60 / 30 | Energy bands for the move weights |
| `LLMChatter.Threads.HighEnergyMoveWeights` | 70,20,5,5 | continue,drift,callback,new weights for a lively subject |
| `LLMChatter.Threads.MidEnergyMoveWeights` | 35,35,15,15 | Weights for a subject with some life left |
| `LLMChatter.Threads.LowEnergyMoveWeights` | 10,25,25,40 | Weights for a subject running out |
| `LLMChatter.Threads.PendingTimeoutSeconds` | 300 | Unsent lines after this count as dropped |
| `LLMChatter.Threads.MaxPending` | 6 | Unconfirmed idle exchanges held per party |
| `LLMChatter.Threads.IdleTTLMinutes` | 180 | Forget a party's threads after this much inactivity |
| `LLMChatter.Threads.MaxGroups` | 200 | Parties kept in thread memory |
| `LLMChatter.Threads.MaxInterruptions` | 4 | Recent player lines/events shown to the next exchange |
| `LLMChatter.Threads.ReportTokens` | 90 | Output tokens reserved for the thread report |

All are bridge-side settings and need a bridge restart.

---

## 7. Ambient Open-World Chatter

Ambient chatter is the original module behavior.

### Trigger shape

The system periodically:

1. checks for a valid real player in the open world
2. finds eligible bots in the same zone
3. filters to bots that can actually speak in that zone's General
   channel
4. queues either a one-line statement or a multi-bot conversation

### Eligibility rules

Ambient chatter candidates must:

- be bots
- be in the same zone as the real player
- be in the world and alive
- not be grouped with a real player
- be members of the current General channel

### Message families

Ambient requests can become:

- plain statements
- quest statements
- quest + reward statements
- trade-style statements grounded in an item currently owned by the
  first speaker
- NPC gossip statements/conversations
- bot gossip statements/conversations
- multi-bot conversations

C++ selects the family once, using the additive gossip gates
(`AmbientNpcGossipChance`, `AmbientBotGossipChance`) before the regular
plain/quest/quest-reward/trade/spell mix. Python consumes that decision
without another RNG roll. Only when trade wins does C++ scan the first
speaker's live inventory and attach an item snapshot. If there is no
eligible item, C++ changes the family to plain before inserting the row;
malformed or missing snapshots also fall back to plain in Python. Eligible
bag slots are selected with a weighted reservoir: common items keep weight
one and each quality tier above common adds
`AmbientTrade.QualityWeightBonus`. This favors unusual real items without
excluding ordinary consumables, materials, or ammunition. Set the bonus to
zero to restore uniform selection.

NPC gossip targets are service/social NPCs spawned in the current zone,
with the prompt receiving the NPC name, title/subname, function, creature
kind, and combat-style class when available. Bot gossip targets are
online random bots in the current zone, excluding the speaking bots, with
the prompt receiving name, race, class, and level.

Recently selected gossip targets are held in a per-zone cooldown
(`AmbientGossipTargetCooldownSeconds`) so high test chances do not make
the same NPC or bot become the subject repeatedly.

Prompt generation and runtime logic live mainly in:

- `tools/chatter_ambient.py`
- `tools/chatter_prompts.py`
- `tools/chatter_shared.py`

| Key | Default | Purpose |
|---|---:|---|
| `LLMChatter.AmbientTrade.QualityWeightBonus` | 4 | Added trade-selection weight per quality tier above common |

### Real loot announcements

Real loot is not an ambient message family. `LLMChatterLoot.cpp` listens
to successful `OnPlayerLootItem` callbacks from eligible ungrouped bots
only while a same-faction real player is present in the same outdoor map
and zone. It rejects empty source GUIDs and items below
`GeneralLoot.MinQuality`, rolls `EventReactionChance` once per source,
then chooses one item uniformly if that source produces several item
callbacks.

The hot hook reads a world-thread-published audience snapshot, performs
only a cache-only cooldown check, and never walks all sessions, touches
General channel membership, queries the database, or reads the random-bot
manager's shared containers. Per-bot state is bounded to one active source
and one completed source awaiting the next world tick. It also checks
`Item::IsInWorld()` before reading the item entry or template because a
stacked callback item may already have been freed. The world-thread flush
restricts delivery to random bots, plus alt bots while
`LLMChatter.AltBots.Enable` is on, and revalidates location, audience,
channel eligibility, and the persisted zone cooldown before queueing the
event. Python resolves exactly the recorded online bot GUID. It
trusts the live zone captured and revalidated by C++ rather than the
save-time `characters.zone` value.
Ambient loot is no longer invented from zone loot-table queries, and no
inventory or loot-event history is retained outside these bounded
short-lived values.

| Key | Default | Purpose |
|---|---:|---|
| `LLMChatter.GeneralLoot.Enable` | 1 | Enable real bot-loot announcements |
| `LLMChatter.GeneralLoot.AggregationDelayMilliseconds` | 2500 | Quiet period for grouping callbacks from one source |
| `LLMChatter.GeneralLoot.ZoneCooldownSeconds` | 180 | Minimum interval between announcements in one zone |
| `LLMChatter.GeneralLoot.MinQuality` | 2 | Minimum eligible item quality |

Existing installations must apply
`data/sql/characters/updates/20260919_real_general_items.sql` before
starting a server built with this queue contract.

### Alt bots in General and Guild

General and Guild speakers include alt bots, meaning the playerbots a
real player logged in (for example with `.playerbots bot add`), alongside
random bots. Party and raid chatter always includes them.

| Config key | Default | Purpose |
|---|---:|---|
| `LLMChatter.AltBots.Enable` | 1 | Let alt bots speak in General and Guild |

Each feature keeps its own rule for bots grouped with a real player.
Ambient General chatter and loot brags skip them. General replies to
player messages, transport arrivals, zone defender reactions and Guild
chat may use them. Existing pacing caps are unchanged. Zones or guilds
that only have alt bots now get chatter, and larger speaker pools make
multi-bot conversations more frequent.

Before a General or Guild line is sent, delivery re-checks its speaker.
If the character is no longer a bot (logged back in on a client, or
running as a self-bot), the line is dropped as `speaker_not_bot`. If
alt bots were turned off with `.reload config`, an alt bot's line is
dropped as `alt_bots_disabled`. Setting the key to 0 keeps random-bot-only
speaker selection; the check against real players and self-bots applies
in both settings.

---

## 8. General-Channel Player Reactions

When a real player speaks in General, the module can queue a
`player_general_msg` event.

### C++ ownership

Current C++ ownership lives in:

- `LLMChatterPlayer.cpp`

Relevant responsibilities:

- `OnPlayerCanUseChat(..., Channel*)`
- bot membership enforcement for General
- per-zone-and-faction General cooldown handling
- writing/retaining `llm_general_chat_history`

Shared note:

- `CanSpeakInGeneralChannel()` is a shared helper in
  `LLMChatterShared.cpp`; `LLMChatterPlayer.cpp` still owns
  `EnsureBotInGeneralChannel()` and the General-channel hook paths

### Python ownership

Python handling lives in:

- `tools/chatter_general.py`

That path:

- selects responding bot(s)
- rechecks that every responder matches the player's faction
- reads same-faction General history and anti-repetition context for the
  player response
- builds the player-reaction prompt
- dispatches the reaction through the bridge path

The C++ producer also builds the candidate roster from same-team bots only.
Delivery revalidates the event subject against the speaking bot as a final
safeguard, preventing a Horde response from being marked successful in Horde
General when the initiating player is Alliance, or vice versa.

General keeps a bounded recent transcript per zone across both factions.
`LLMChatter.GeneralChat.HistoryLimit` controls server-side and bridge-side
pruning and the bridge's prompt read, ships as 15, and is clamped to 1-50.
Prompt reads are filtered to the reader's faction, so a faction can receive
fewer than the configured number of lines when both factions are active in a
zone. When the key is absent, it falls back to
`LLMChatter.ChatHistoryLimit`. Apply changes by reloading the server config and
restarting the bridge together, because both processes prune the same table.
Higher values preserve more short-term context but increase prompt size and
token use.

### Shared zone pacing

`LLMChatter.GeneralChat.Cooldown` limits player-message reaction attempts
per zone and faction. Both presets and the server fallback use 3 seconds;
set it to 0 to disable this cooldown. Apply changes with `.reload config`.

Automated ambient and world-event General producers share one per-zone
delivery reservation. Multi-line conversations reserve the complete
scheduled sequence before inserting their first row, and the next
automated sequence waits for `GeneralChat.MinZoneGap` after the prior
one's final line. This serializes independently generated ambient,
transport, weather, holiday, and minor-event chatter without reducing
their trigger chances. Direct replies to a player's General message stay
responsive and can interrupt that automated timeline.

### Relevant files

| File | Purpose |
|---|---|
| `LLMChatterPlayer.cpp` | General-channel hook, cooldowns, history writes |
| `LLMChatterConfig.h/.cpp` | General-channel config |
| `chatter_general.py` | Prompt building and event handler |
| `chatter_shared.py` | `PromptParts` class, addressed-bot detection, quick LLM analysis |
| `llm_chatter_bridge.py` | Event dispatch entry |

### General-to-party relay

Bot-authored General messages can trigger a party-chat reaction for an
active group in the same zone. The bridge queues
`bot_group_general_reaction` from General-producing Python paths, then
`tools/chatter_group_general_reaction.py` generates either one party
statement or a short 2-3 bot party conversation.

The relay is eligible only when its General speaker, the group's real player,
and all party responders share the same faction. This is checked both when the
relay is queued and again when it is processed.

The relay chance is controlled by
`LLMChatter.GroupChatter.GeneralRelayChance` and defaults to 15%. When a
relay fires, the first party line is scheduled for 3-6 seconds after the
General line's planned visible time. The first party line must reference
the General speaker by name. The General speaker is not in the party and
cannot hear party chat, so the prompts tell the bots to talk about what was
said, in the third person, and never to answer or address its author; a
conversation is the party members discussing those words among themselves.
Relay prompts limit every party line to 150
characters. If a provider still returns an overlong line, cleanup prefers a
complete sentence and otherwise shortens at a word boundary instead of
cutting through a word.

---

## 9. Group Chatter

Group chatter covers party-channel bot reactions when bots are grouped
with a real player.

### Event families

Examples include:

- bot group join
- group player message
- kill and wipe reactions
- death and resurrection reactions
- loot reactions
- Need/Greed roll comments
- spell cast reactions
- quest accept/objective/complete reactions
- zone transitions
- dungeon entry reactions
- nearby-object observations
- overworld PvP against the opposing faction (engage, kill, death,
  wipe, offensive spells, low health/mana, enemy target switches)
- duel start and duel end

### Group composition comment

After a join, one bot may comment on the group's makeup
(`group_composition`, `GroupChatter.CompositionCommentChance`, groups
with 2+ bots, never on rejoin or BG arrival). The summary comes from
the current `group_member` roster (`get_group_roster()`), which is the
only source of confirmed members. Every member counts, the player
included:

- **Bots** use their stored playerbot role (`llm_group_bot_traits.role`).
- **Everyone else** (each human, or a bot without a traits row) uses
  `talent_spec_role()`: the tree with the most talent points. This is
  worded as a spec ("healing spec"), not as a role. It is unknown when
  the talents cannot tell: any Death Knight tree, Feral Combat, a tie,
  no talents, or an unrecognised tree.

The prompt says "There is no dedicated tank/healer" only when the
roster is complete and every role is known:

- the roster lookup succeeded;
- every traits row matches a current member;
- the event's player and joining bots are all current members;
- at least one member is a human;
- no member's role is unknown.

Otherwise the prompt tells the bot not to claim the group has or lacks
a tank or healer.

### Need/Greed roll comments

When a party bot rolls Need or Greed on an item, it may say in party chat
why it wants it (`bot_group_loot_roll`). The core reports only a roll's
winner, so `LLMChatterGroupLootRoll.cpp` reads the open rolls of groups
with a real player (`Group::GetRolls()`) every two seconds from the
world update, between map updates.

- **Bounded coverage.** A vote is commented only when the scan sees it
  while the roll is open. The last vote resolves and deletes the roll at
  once (`Group::CountRollVote()`), so a vote cast just before that is
  never seen, and a comment can be ready after the roll is decided. When
  the scan finds a roll gone, it cancels that roll's events the bridge
  has not picked up yet. Delivery (`LootRollCommentDropReason()`) drops
  any comment whose roll has closed or whose payload lacks the roll
  fields (`loot_roll_closed`), and any comment whose bot has left the
  group or no longer holds its vote on the roll
  (`loot_roll_speaker_left`): leaving removes only that member's vote, so
  the roll stays open for the others, while party lines go to the bot's
  current group. A comment is never spoken after its roll ended, nor in
  another party.
- **Flow controls.** Each new vote rolls its own chance once:
  `LootRollComment.NeedChance` for Need, `GreedChance` for Greed. A roll
  that already has a comment can get more, up to `MaxPerItem`. The first
  comment on any other roll in the group waits out the cooldown of its
  vote (`NeedCooldown` or `GreedCooldown`; Need and Greed keep separate
  cooldowns), so when several items drop at once, one of them is
  commented. Playerbots roll Greed on most items, even ones they would
  use, so Greed has the lower chance and the longer cooldown. Need votes found in the same scan go before Greed
  votes, and each further comment on one item waits a few seconds longer.
  Pass and Disenchant votes stay silent. Battlegrounds and arenas are
  skipped.
- **Switches.** `NeedEnable` and `GreedEnable` for the vote,
  `EquipmentEnable` and `OtherEnable` for the item. Equipment is anything with an equipment slot (`InventoryType` not 0):
  armor, weapons, shields, off-hand items, cloaks, jewelry, trinkets,
  relics, shirts and tabards, and also bags, quivers and ammunition. A
  vote that a switch or the chance turns away is marked handled and never
  reconsidered.
- **Payload.** The vote, the item's name, entry and quality, its
  `item_template` class, subclass, InventoryType and RequiredLevel,
  `item_is_equipment`, the roll's source GUID and slot, and `item_use`:
  whether this bot can use the item (`LootRollUse()`: `yes`, `class` for
  class, race or faction, `proficiency` for an armor or weapon type it is
  not trained in, `skill` for a missing or low skill, `level`, or `no`).
  It comes from `Player::CanUseItem()` plus the item's proficiency skill,
  which that check leaves out. `describe_item_type()` turns the class,
  subclass and InventoryType into the type the prompt states: "weapon:
  two-handed sword", "armor: plate chest piece", "gem: meta gem",
  "recipe: tailoring pattern".
- **Facts only.** The prompt gives the item, its type, the vote and,
  for equipment, consumables, recipes, glyphs, companion pets and mounts,
  whether the bot can use it. It does not say why the bot rolled or how
  it feels: the bot's personality and tone decide. A short list of
  possible uses (`loot_roll_use_ideas()`, built from the same facts: wear
  it, use it once it reaches the level, sell it, pass it to an ally or
  friend who can use it, craft with it...) is offered only as ideas. The prompt makes
  no claim about the roll's outcome, and the bot must not say who will get
  the item or that it won it. The item is written as `{item}` and becomes
  a clickable link, as in loot reactions.
- The event has high priority, so the reason usually arrives while the
  roll is open. `GroupChatter.ReactDelay.LootRoll` (default 2) is its
  base delay when the priority system is off.

| Key | Default | Quieter preset | Owner |
|-----|---------|----------------|-------|
| `LLMChatter.GroupChatter.LootRollComment.Enable` | 1 | 1 | Worldserver |
| `LLMChatter.GroupChatter.LootRollComment.NeedChance` / `GreedChance` | 50 / 25 | 25 / 10 | Worldserver |
| `LLMChatter.GroupChatter.LootRollComment.NeedCooldown` / `GreedCooldown` | 90 / 180 | 180 / 360 | Worldserver |
| `LLMChatter.GroupChatter.LootRollComment.NeedEnable` / `GreedEnable` | 1 / 1 | 1 / 1 | Worldserver |
| `LLMChatter.GroupChatter.LootRollComment.EquipmentEnable` / `OtherEnable` | 1 / 1 | 1 / 1 | Worldserver |
| `LLMChatter.GroupChatter.LootRollComment.MaxPerItem` | 2 | 1 | Worldserver |

Existing installations must apply
`data/sql/characters/updates/20261022_loot_roll_comments.sql`, which adds
the event type, and rebuild the worldserver.

Note: there are no spoken subzone discovery reactions; the old ones (`OnPlayerGiveXP`
with `XPSOURCE_EXPLORE`) duplicated zone transition lines and were removed. A discovery
now only becomes a bot memory (`bot_group_discovery`, section 13n).

### C++ ownership

Current group-side ownership is in:

- `LLMChatterGroup.cpp`
- `LLMChatterGroupCombat.cpp`
- `LLMChatterGroupPvP.cpp` (overworld PvP)
- `LLMChatterDuel.cpp` (duels)

Important responsibilities:

- batch accumulation and flush
- per-group cooldown and dedup state
- combat state callouts
- direct event queue inserts for many `bot_group_*` events

### Python ownership

Current Python group ownership is split across:

- `chatter_group.py`
- `chatter_group_handlers.py`
- `chatter_group_prompts.py`
- `chatter_group_state.py`
- `chatter_duel.py` (duel reactions)

### Pre-cache path

Some group reactions use a pre-cache path for faster replies.

That path is separate from live event generation and lives mainly in:

- `tools/chatter_cache.py`
- `tools/chatter_group_prompts.py`

### Overworld PvP encounters

Group bots react to open-world fights against the opposing faction.
The enemy may be a real player or a playerbot; prompts describe both as
characters of the opposing faction and never as bots, NPCs, or
monsters. Battlegrounds and arenas keep their own chatter.

- Engaging an enemy, defeating one, a group member's death, a full
  wipe, offensive spells or crowd control on an enemy, and low
  health/mana during the fight reuse the existing group event types.
  The C++ payload adds `enemy_kind: "player"` plus the enemy's name,
  race, class, level, faction, level gap, whether the kill earns honour
  (`is_gray_kill`), and who started the fight (`initiator`).
- Identity is gated on what the reacting bot can perceive: the same map
  and instance, within visibility range, and `CanSeeOrDetect()`.
  Stealthed or out-of-sight enemies produce anonymous reactions
  ("an unseen enemy") or no engage reaction at all. A visible pet can be
  named while its hidden owner stays anonymous.
- Pet kills count: an enemy hunter pet killing a group member is a PvP
  death, and a group pet killing an enemy is a PvP kill.
- With `PvP.Enable = 0`, reactions during PvP fights are suppressed;
  they never fall back to creature framing or creature caches. `bot_state`
  only names a bot's current target when the bot can perceive it
  (`IsUnitPerceivableBy()` in `LLMChatterShared.cpp`).
- PvP events skip the creature-oriented pre-cache. The tank aggro-loss
  callout becomes an "enemy switched targets" callout, which
  `LLMChatter.GroupChatter.PvP.TargetSwitchCallout` can turn off.
- Throttling uses `PvP.Cooldown` per group and event kind and
  `PvP.EnemyCooldown` per enemy, so repeated ganks and corpse camping do
  not flood party chat. Deaths also share `DeathCooldown`, and wipes use
  `WipeChance` and `WipeCooldown`.
- A named overworld PvP kill can become a `pvp_kill` memory, gated by
  `LLMChatter.Memory.PvPKillGenerationChance`.

Python adds the enemy description through `build_pvp_enemy_context()`,
which `build_bot_state_context()` appends for every combat prompt. The
kill, combat, and aggro-loss builders also switch their situation line
for PvP.

### Zone intrusion yells

When an enemy enters a zone owned by the other faction and a real player
is there to hear it, a nearby defending bot yells a warning
(`player_enters_zone`, `process_zone_intrusion_event()` in
`chatter_events.py`, gated by `LLMChatter.ZoneIntrusion.Enable`). The
prompt (`build_zone_intrusion_prompt()`) carries:

- the defender's persona from `prepare_channel_persona()`, as in General
  chat, so the yell is in the bot's own voice (normal mode gets the
  player-style profile);
- in roleplay, the race outlook, class calling and race+class note of
  both characters (`character_lore_lines()`), and the zone and subzone
  descriptions; normal mode keeps the names;
- the enemy's level in normal mode only: a level is a game term, so
  roleplay never hears it;
- "your faction's city" only for a zone in `CAPITAL_CITY_ZONES`, and
  "your faction's territory" for any other zone. The payload's
  `is_capital` is not used for this.

The yell is one or two short sentences, with a 100-token reply limit so
it is never cut off mid-sentence.

### Duels

`LLMChatterDuel.cpp` queues `bot_group_duel_start` and
`bot_group_duel_end` when a duellist belongs to a group with a real
player and bots. A bot duellist or a group bot that can see the duel
reacts. The end event carries the winner, the loser, and the outcome
(`won`, `fled`, or `interrupted`); declined challenges and duels
cancelled during the countdown are ignored. A spectator only learns the
identity of duellists it can see, apart from its own party members. Prompts and handlers live in `tools/chatter_duel.py`.
Settings: `LLMChatter.GroupChatter.Duel.Enable`, `Duel.StartChance`,
`Duel.EndChance`, and `Duel.Cooldown`.

---

## 10. World Events

World-owned C++ logic now spans `LLMChatterWorld.cpp`,
`LLMChatterAmbient.cpp`, and `LLMChatterNearby.cpp`.

### Main categories

- holiday events
- day/night transitions
- weather changes and weather ambient chatter
- transport arrivals triggered by transport objects entering a new
  player-relevant zone, with delivery in General channel
- pending message delivery
- nearby-object / nearby-creature scan events
- proximity chatter scans (delegated to `LLMChatterProximity.cpp`)

### World-to-group boundary

`LLMChatterGroup.h` is the narrow group-owned surface other domains call.
The world layer (`LLMChatterWorld.cpp`) calls:

- `CheckGroupCombatState()`
- `CheckGroupLootRolls()`
- `FlushQuestAcceptBatches()`
- `FlushGroupJoinBatches()`
- `LoadScriptedEmoteExclusions()`

The same header also serves other callers: `LootRollCommentDropReason()`
(delivery), `HandleGroupPlayerUpdateZone()` (`LLMChatterPlayer.cpp`),
`EvictEmoteCooldowns()` (`LLMChatterNearby.cpp`) and
`IsCreatureEmoteScripted()` (`LLMChatterGroupCombat.cpp`,
`LLMChatterProximity.cpp`).

`LoadNamedBossCache()`, which the world layer calls at startup, is a
shared helper declared in `LLMChatterShared.h`.

---

## 11. Nearby Object / Creature Awareness

Bots can notice nearby points of interest and comment on them or start a
short group conversation.

### C++ ownership

Current C++ scanning logic lives in:

- `LLMChatterNearby.cpp`

Specifically:

- `CheckNearbyGameObjects()`
- `NearbyGameObjectCheck`
- `NearbyCreatureCheck`

### Scanned interest types

The scan can surface things like:

- quest NPCs
- rare mobs
- trainers
- vendors
- innkeepers
- flightmasters
- chests
- text / book objects
- spell-focus objects
- critters and beasts

### Suppression

The feature is gated by:

- RNG chance
- per-group per-zone cooldown
- per-bot per-name cooldown
- combat suppression
- flying/BG suppression (ground mounting does not block observations)

### Python handling

Python handling lives in:

- `chatter_group_handlers.py`
- `chatter_group_prompts.py`

That path can produce either:

- a single reaction
- a short nearby-object conversation

---

## 12. Weather, Transport, and Holiday Behavior

### Weather

The world layer tracks current weather state per zone and queues:

- `weather_change`
- `weather_ambient`

Python can then naturally reference weather in prompts and event
reactions.

A zone's weather name (`GetZoneWeatherName()`) is what its real players
were last sent: `LLMChatterWeatherPacketScript` records the `SMSG_WEATHER`
packet sent to each real player's client. On a zone change the core sends
the zone's weather, or fine weather where the zone has no weather data
(Durotar, Orgrimmar), so a player who leaves a rainy zone never carries
the rain along. Without a real player in the zone, the last weather
change seen there (`OnWeatherChange`) is used.

### Transport

Transport arrivals are world-owned C++ events with verified bot GUIDs in
`extra_data` so Python only uses bots that can actually speak in the
zone channel.

Current transport logic is:

1. poll live transport objects on the world timer
2. detect an actual zone/map transition per live transport GUID
3. ignore the transition unless the destination zone currently contains
   a real player
4. choose eligible General-channel bots already in that zone
5. write those GUIDs into `verified_bots`
6. suppress redispatch for the same transport entry until the transport
   cooldown window expires

This is intentionally an early-warning model. The message should appear
while the boat or zeppelin is approaching, not only after it has fully
docked.

### Holidays

Holiday chatter is also world-owned and queues zone/city-specific event
rows instead of speaking directly.

---

## 13. Battleground Chatter

Battleground-specific logic is self-contained in its own files.

Matches entered through Random Battleground use the selected map's rules
and prompt context, just like directly queued matches. Event payloads carry
the actual map type in `bg_type_id` and the original queue in
`queue_type_id`. This applies to WSG flag/carry events, AB/EY objective and
score polling, and arrival greetings; it does not change channel routing.

Arathi Basin node reactions distinguish sampled claims, assaults,
counter-claims, defences and captures using the observed pair and the
core's captured flag. Wording is team-relative and never credits a nearby
player. Ambiguous or older payloads describe only occupied, contested or
neutral state. Both normal and RP modes use the same factual rules. A
contested team is the claimant, not the occupied owner.

First observations seed silently. The pending window retains its first
previous state and latest result; multiple observed changes or long actual
gaps degrade to state-only wording. Speech chance and cooldown can still
suppress node lines; a failed chance roll keeps the pending changes for
the next attempt until they expire. Final delivery rechecks the referenced
base before sending (see *BG delivery freshness and rollout* below).

Existing BG selection settings (prefix `LLMChatter.`):

| Key | Default | Meaning |
|---|---:|---|
| `BGChatter.NodeEventChance` | 80 | Once per AB batch attempt; legacy per-node EY chance; 0 disables node reactions |
| `BGChatter.ScoreMilestoneChance` | 80 | Per pending AB score attempt; 0 disables milestone reactions; EY keeps its legacy detection policy |
| `BGChatter.StatePollingIntervalMs` | 3000 | Legacy polling and AB speech evaluation; 0 evaluates every update |
| `BGChatter.BigEventCooldownSec` | 15 | Legacy shared big-event cooldown; AB node/score selection uses separate budgets; 0 disables this cooldown |
| `BGChatter.AB.TransitionMaxGapMs` | 2000 | Maximum actual sample gap for transition labels; 0 uses state-only wording |
| `BGChatter.AB.Enable` | 1 | AB node/resource observation, reactions and snapshots; other battlegrounds are unchanged |
| `BGChatter.AB.NodeBatchCooldownSec` | 15 | Minimum between AB batch attempts, including chance failure; clamped 1-300 seconds |
| `BGChatter.AB.PendingMaxAgeSec` | 30 | Expire pending changes since their latest change; clamped 1-300 seconds |
| `BGChatter.AB.MaxNodesPerBatch` | 3 | Maximum referenced nodes per reaction; clamped 1-5 |
| `BGChatter.AB.ScoreMilestonePercents` | 30,60,90 | Integers 1-99, sorted/deduplicated; any malformed list falls back to defaults |
| `BGChatter.AB.ScoreCooldownSec` | 30 | Minimum between pending score attempts, including chance failure; clamped 1-300 seconds |
| `BGChatter.AB.ObjectiveStatusIntervalSec` | 60 | Minimum between status opportunities; 0 disables, maximum 3600 seconds |
| `BGChatter.AB.ObjectiveStatusChance` | 50 | Chance to replace an eligible idle opportunity with objective status; clamped 0-100 |
| `BGChatter.AB.TimerEstimateMaxUncertaintySec` | 3 | Internal estimate width, clamped to 0-60 seconds; 0 omits estimates; no numerical timer speech |

AB observes all five nodes every in-progress update regardless of the
speech polling interval. Disabling chatter or leaving in-progress state
clears AB reaction/estimate baselines; re-enable seeds a new baseline.
Pre-start/end updates can still publish node snapshots without reactions. The
observation gap is measured from actual monotonic timestamps. The default
2000ms tolerates scheduling jitter around the core's one-second BG update.
Labels describe net sampled team transitions, not every intermediate
click. The inference relies on map-before-BG ordering and one 1000ms timer
advance per BG update; it does not rely on banner spell cast duration.

Recent AB node changes combine into one brief reaction, with oldest pending
changes selected first and rotating ties. Failed chance rolls retain them
until the next attempt or expiry. A newer change replaces its old revision;
an entirely unsent reversal can cancel the obsolete alarm. Node batches
have their own attempt cooldown, so score/start announcements cannot erase
them. WSG/EY behavior is unchanged.

AB node transitions use the BG-wide raid worker, without a Party copy.
This includes claim, assault, counter-claim, defence, capture and state-only
updates. Each eligible team/group receives at most one event per selected
revision, regardless of how many humans or subgroups share that raid.
Eligibility requires a present real listener and a bot in the same BG raid.
Audience membership is frozen for a revision at its first insertion attempt:
new humans in an existing group may hear retries, while entirely new groups
receive
future changes. Failed DB insertions retry only unacknowledged audiences;
successful inserts are never replayed merely because generation or delivery
later suppressed them. Pending scheduling waits for outstanding DB results
and is bounded to five node records and one audience snapshot per revision.
This acknowledges event insertion, not visible speech.

### AB score milestones and objective status

AB milestones use the actual verified match target. Default percentages
produce 480/960/1440 for target 1600, 450/900/1350 for 1500, or
300/600/900 for 1000. The core's 1400 warning is also included only when
below the target. Thresholds round up, duplicate values collapse, and a
warning wins a collision. Tiny targets cannot create a milestone at or
above the winning score.

Reached thresholds are remembered even when chance fails. Multiple crossings
coalesce into the latest relevant pending context rather than replaying
every milestone. Pending age and attempt spacing are independent: retry is
possible only while the original crossing remains within
`BGChatter.AB.PendingMaxAgeSec`. Defaults of 30 seconds for both age and
score cooldown may leave no second attempt after polling delay; tune these
together if retries are desired. Ended matches discard pending score work.
Configuration reload and late enable seed current scores without historical
reactions.

Objective status replaces an existing idle opportunity and uses the same
Party filler gate and speaker selection. It is suppressed during pending
or recent node batches. A failed status chance leaves ordinary idle chatter
available. Zero interval or zero chance disables objective status without
disabling ordinary idle chatter.

Resource prompts describe observed lead/trail, owned and contested bases,
income rates and resources remaining. A trailing team may earn faster, and
a leading team may own no bases. Neither a score gap nor a raw score of
1500 is treated as proof of dominance or an impending win. No exact
finish-time prediction is produced. Malformed snapshots omit their facts
and use conservative general encouragement instead.

### AB snapshot context

AB prompts receive a five-base snapshot: occupied owners, contested
claimants, occupied counts and resource income from the core's nonlinear
tick table. Contested bases earn nothing. All bases have equal resource
value. The verified match target comes from that match's world-state data,
so custom targets and config reloads do not substitute a guessed default.
Unavailable target data is marked unverified and omitted from prompt facts;
initialization retries on later updates.

Base snapshots are reserved for node events, score milestones and idle/objective-status
chatter. Node prompts expose only the referenced base; idle/status prompts
receive all five. Arrival greetings, combat/death/spell/state callouts and
player replies, including conversations and second speakers, receive no
base snapshot. Normal and RP modes follow the same policy.
Disabling `BGChatter.AB.Enable` clears the cached context and pending node
reactions; the next enabled observation seeds silently. Existing chance
and shared-cooldown policies remain unchanged.

Optional internal contest estimates use the core BG clock and allow for
unseen timer resets. They are omitted for unknown/gapped/ambiguous samples
or excessive uncertainty. They are not displayed as countdowns. Snapshots
are sampled context. Final delivery checks their age and the live five-node
vector; numerical timer speech remains disabled because unseen same-state
timer resets cannot be ruled out.

### BG delivery freshness and rollout

Queued BG-context lines are tied to a match lifetime and real recipient.
Before any facing, action, emote or speech, delivery rechecks the match,
actual map instance, team and group. Party also checks the recorded
subgroup. Departures, instance reuse, stale facts and changed AB objectives
drop the row with a diagnostic `bg_*` reason. New valid WSG/EY rows use the
same guard and retain their existing generation and channel policies.

Freshness limits are seconds from the original observation, including
generation and queue delay:

| Configuration under `LLMChatter.BGChatter.` | Default |
|---|---:|
| `FactualMaxAgeSec` (rows without AB base facts, all BGs) | 30 |
| `AB.FactualMaxAgeSec` (rows carrying the AB snapshot) | 45 |
| `MatchEndMaxAgeSec` (all BGs) | 45 |

The AB limit applies only to node, idle/objective-status and score rows
that carry `ab_state`; their base revisions are also rechecked at send.
Normal pipeline latency (reaction delay, party gate, generation and
pacing) can exceed 15 seconds, so a tighter AB limit silently drops
otherwise current base-status lines.

Values are clamped to 1-300; zero cannot disable validation. Match-end
requires the same match in WAIT_LEAVE. Ordinary reactions require
in-progress; arrival/start permit pre-start. Score snapshots do not claim
an exact current score or predicted victory time. Node reactions validate
only their referenced base and expose no other base/income facts.
Idle/objective-status and score prompts expose the full snapshot and validate all
five nodes. Ordinary replies have no base facts and check only the shared
match, audience, status and age contract; unrelated captures cannot drop
them. This deliberately means an ordinary reply has no authoritative
five-base snapshot, including when the player asks about base control.

AB objective wording is team-relative ("your team", "the enemy (Horde)").
Snapshot prompts open with one race-verdict line (who leads by how much,
who earns faster with how many bases held) so the key comparison is not
buried in the detail lines. Milestones state absolute progress ("480 of
1600 resources"), not percentages. Node facts spell out what a transition
does not mean: a claim or assault is not held by anyone yet, an enemy
claim on a neutral base is not a loss, and an assault on your base costs
income but is lost only if it completes. Batched node prompts list the
facts and state the shared constraint once.

When the server can verify who took a banner, bots name them. A real
player on your team gets warm, named recognition ("Karaez took that banner
personally"); when their claim or assault later completes, bots can credit
"Karaez's flag on Farm held". Bot teammates are mentioned lightly; enemy
cappers are named neutrally. Credit requires the caster's own spell to have
changed that base; when two clicks hit the same base between observations,
or the evidence is otherwise unclear, nobody is named. Node prompts no
longer include the team roster, so names never come from guesses.

Age applies separately to every line, including later conversation turns.
There is no exemption after the first line: a slow generation or delivery
gate can truncate an exchange, possibly leaving a question unanswered. For
example, with a limit lowered to 15 seconds, lines sent at ages 10, 14 and
18 seconds allow the first two and reject the third. Match/audience checks
also run for each line. The defaults are conservative freshness budgets from
the implementation plan, not measured latency percentiles. No end-to-end
generation latency has been measured for this rollout. Inspect
`bg_facts_expired` drop reasons during an authorized live test and tune
these limits for the configured model and pacing.

BG classification uses owner, channel, event category or explicit BG
payload fields, never map location alone. Group producer policy is:

| Group events | Delivery policy |
|---|---|
| kill, combat, death, achievement, spell_cast, player_msg, low_health, oom | BG-enriched producers use the guard; ordinary variants retain group policy |
| join_batch | Dedicated BG arrival uses the guard; ordinary group arrival retains group policy |
| join, farewell, resurrect, corpse_run, zone_transition, subzone_change | Ordinary group policy without BG context |
| loot, loot_roll, levelup, quest_accept, quest_accept_batch, quest_complete, quest_objectives, dungeon_entry, wipe | Ordinary group policy without BG context |
| discovery | Memory only (no party message); never produced in battlegrounds or arenas |
| emote_reaction, emote_observer, nearby_object, aggro | Existing producer eligibility and ordinary group policy |

The producer inventory is pinned in the transport regression tests. Any
of these rows carrying explicit BG context is guarded regardless of its
ordinary policy; no existing producer is silently suppressed by map ID.

Deploy producer and bridge changes together. Before activation, finish or
drain pending old-contract AB, WSG and EY work where practical, pausing
production while draining. If old rows remain at activation, they are
explicitly discarded by the final guard with `bg_contract_missing` rather
than delivered without match identity. Restart also invalidates previous
match tokens. Older incidental AB rows that still contain `ab_state` are
discarded with `bg_ab_context_unexpected`, since previously generated prose
may contain base claims even after the new bridge stops rendering them.
Do not replay those rows into a new match. This applies to
arrival and BG-context Party replies as well as BG-wide reactions.
New C++ owners require source discovery in a separately authorized full
build; Python changes require the affected bridge update. These deployment
steps are separate from source implementation.

### AB integrated verification and release gates

Run the focused Python regressions directly from the module root:

```text
python tools/tests/test_arathi_integration.py
python tools/tests/test_arathi_batches.py
python tools/tests/test_arathi_resource_race.py
python tools/tests/test_arathi_context.py
python tools/tests/test_arathi_snapshot.py
python tools/tests/test_bg_delivery_contract.py
python tools/tests/test_battleground_type_context.py
python tools/tests/test_battleground_flag_context.py
python tools/tests/test_battleground_carrier_messages.py
python tools/tests/test_normal_mode_player_chat.py
```

The integration test uses actual handlers, dispatch and response parsing,
with LLM/DB boundary replacements. It covers node, score and objective
idle events in both modes, Party filler deferral, invalid transport,
missing speakers, generation/insertion failure and overlapping match
generations. The source checks in other scripts do not execute C++ guards.

Before release, complete these separately authorized gates:

1. Compile and run the production-header harnesses under `tools/tests/cpp/`
   (`test_ab_actor.cpp`, `test_ab_pending.cpp`, `test_ab_score.cpp`,
   `test_ab_integration.cpp` and `test_json_fields.cpp`) with assertions
   enabled. A passing harness
   does not replace the full module/worldserver build and link.
2. Build with discovery of the new C++ owners and coordinate the bridge
   update with the legacy-row policy above. Follow the host project's
   build and restart instructions; no SQL migration is required for AB.
3. Validate explicit and Random AB for both teams and normal/RP modes:
   simultaneous nodes and score crossings, late entry, human/bot banner
   interactions, subgroup changes, exit/requeue, match end, custom target
   and disable/re-enable. Recheck WSG carrier/regrab/return and EY reactions.
4. Delay generation across a node flip, subgroup move and match change.
   Verify no facing, action, emote or speech occurs on rejected rows.
   Test stalled observations, later conversation lines and actual listener
   audibility. Examine `bg_facts_expired`, `bg_ab_node_changed`,
   `bg_ab_state_changed`, `bg_subgroup_changed` and `bg_match_changed`.

Python regression success establishes neither compiled compatibility nor
live delivery correctness. Keep those outcomes distinct in release evidence.

### C++ ownership

- `LLMChatterBG.cpp`
- `LLMChatterBG.h`
- `LLMChatterAB.cpp/.h`
- `LLMChatterBGDelivery.cpp/.h`

### Python ownership

- `chatter_battlegrounds.py`
- `chatter_bg_prompts.py`
- `chatter_ab.py`
- `chatter_bg_delivery.py`
- `chatter_raid_base.py`

### Typical BG events

- match start / end
- flag pickup / drop / capture / return
- all AB node transitions, including state-only updates
- node assault / capture
- PvP kill
- score milestones
- arrival greetings
- BG idle chatter

### Current BG routing policy

The older broad "party plus battleground" duplication is no longer the
intended behavior.

BG-wide only:

- match start
- match end
- flag pickup / drop / capture / return
- AB node transitions, including state-only updates (`DISPATCH_RAID_ONLY`)

Subgroup/party only:

- PvP kills
- EY node assault / capture chatter
- score milestones (AB and EY)
- spell/state chatter
- idle chatter
- flag-carrier self-messages

This keeps strategic objective callouts visible to the whole team while
reducing duplicated tactical chatter.

### BG brevity tuning

BG prompts now use a dedicated token cap plus stricter brevity
instructions so chatter stays short and tactical.

| Key | Default | Purpose |
|---|---|---|
| `BGChatter.MaxTokens` | 300 | Max token cap for BG prompt paths |

### Flag-carrier context persistence

BG prompts continue to receive both:

- `friendly_flag_carrier`
- `enemy_flag_carrier`

from `AppendBGContext()` in `LLMChatterBG.cpp`.

That means if a real player is carrying the enemy flag, later BG prompt
requests continue to know that until the flag is dropped, returned, or
captured.

### Sub-group audibility

Inside a battleground the player's group is the BG raid, and party chat
only reaches the speaker's own sub-group. Party-channel BG chatter must
therefore come from a bot in the real player's sub-group:

- `GetRandomBotInGroup()` scopes BG raid reactors to the real player's
  sub-group
- `AppendRaidContext()` anchors `party_bot_guids` on the real player's
  sub-group even when a bot triggered the event
- the Python BG path skips a pinned speaker (self-state callout, flag
  carrier) that is not in `party_bot_guids`

### BG prompts for group events

Group events that fire inside a battleground (combat, death, spell,
low health, OOM, achievement) always use the `chatter_bg_prompts.py`
builders, even when the reacting bot has traits, so every party line
carries score, flag, and faction context. Self-state callouts are spoken
by the bot they describe. For low-health callouts `target_name` is the
wounded bot's combat target, not the wounded person.

### BG arrival greetings

About 15 seconds after a real player enters a battleground,
`bot_group_join_batch` fires with the bots in the player's sub-group.
Python independently selects one BG-wide greeting plus a second with
`ArrivalRaidSecondChance` probability (default 50%), and a uniform Party
count between `ArrivalPartyMin` and `ArrivalPartyMax` (default 0-3).
Counts are capped by available subgroup bots; a bot can speak once in each
channel. Channel choices survive failed generation of an earlier greeting.
These are selection guarantees; duplicate suppression, generation failures
and final delivery guards can still suppress messages. Disable the feature
with `ArrivalGreetings.Enable = 0`. The old `ArrivalGreetingMin`,
`ArrivalGreetingMax` and `ArrivalBGChannelGreetings` split controls are
replaced by these independent controls.
The event carries `match_in_progress` and live scores, so a late join is
not described as the pre-fight gathering.
BG arrivals skip the party welcome, composition comment, first-meeting
memory, and farewell pre-generation.

### Ongoing flag carries

While a WSG flag is carried, C++ periodically queues `bg_idle_chatter`
with a `flag_carry_status` marker and how long each flag has been held.
Python answers with the flag-carry prompt: encourage the team's carrier
(by name when it is a real player), hunt the enemy carrier, or react to
a standoff. The cadence is `FlagCarryChatterIntervalSec` gated by
`FlagCarryChatterChance`; `FlagCarryBGChannelChance` of those lines are
said in battleground chat by the wider team instead of party chat.

### Flag drops and re-grabs

A WSG carrier losing the flag without a score change is reported as a
drop even if the flag was already returned before the next state poll.
A pickup by the same player who dropped that flag within
`FlagRegrabWindowSec` is treated as a re-grab and gets no callout.

These decisions use `tools/chatter_bg_flag_timeline.py`: flag events are
fetched for the same recipient (`subject_guid`) and BG instance
(`bg_instance_id`, added by `AppendBGContext()`), and judged by event-id
order within one carry lifecycle, never by processing time. A drop whose
flag was returned in the same carry (before or after the drop was queued)
skips the team callout and keeps only the carrier's apology; a queued
carry update is skipped if any flag event followed it.

`AppendBGContext()` also sends `own_flag_state` / `enemy_flag_state`
(`base`, `carried`, `ground`, `respawning`) in WSG, so prompts only claim
a capture is possible while the team's own flag is at base.

| Key | Default | Purpose |
|---|---|---|
| `BGChatter.ArrivalGreetings.Enable` | 1 | Enable arrival greetings |
| `BGChatter.ArrivalRaidSecondChance` | 50 | Percent chance of a second BG-wide greeting; first is always selected |
| `BGChatter.ArrivalPartyMin` | 0 | Minimum independent Party greetings |
| `BGChatter.ArrivalPartyMax` | 3 | Maximum independent Party greetings |
| `BGChatter.FlagRegrabWindowSec` | 15 | Same-carrier re-pickup window with no callout; 0 disables |
| `BGChatter.AchievementCooldownSec` | 45 | Min seconds between BG achievement reactions per group; 0 disables |
| `BGChatter.AchievementRepeatWindowSec` | 300 | Min seconds before the same achievement gets another reaction in a BG; 0 disables |
| `BGChatter.FlagCarryChatterIntervalSec` | 45 | Seconds between ongoing flag-carry lines; 0 disables |
| `BGChatter.FlagCarryChatterChance` | 50 | Chance each carry interval produces a line |
| `BGChatter.FlagCarryBGChannelChance` | 70 | Chance a carry line goes to BG chat instead of party |

---

## 13a. PvE Raid Chatter

Raid chatter extends group features into raid instances and adds
raid-specific events.

### Phase 1: Boss Encounters

C++ `LLMChatterRaid.cpp` owns raid-specific boss hooks:

- `raid_boss_pull` — fires on boss engage
- `raid_boss_kill` — fires on boss death
- `raid_boss_wipe` — fires on raid wipe during boss encounter

Python handling lives in:

- `chatter_raids.py` — event handlers
- `chatter_raid_prompts.py` — prompt builders with instance/wing context

### Phase 2: Lifted Guards and Morale

Six suppression guards were changed from `IsRaid() || IsBattleground()`
to BG-only, allowing existing group features to fire inside raids:

- **Loot** — epic quality gate (quality >= 4) for raids
- **Nearby objects** — `CheckNearbyGameObjects()` no longer suppressed
- **Quest objectives** — now BG-only guard
- **Quest complete** — now BG-only guard
- **Quest accept batch** — now BG-only guard
- **Join batch** — now BG-only guard

Guards kept suppressed (not suitable for raids):
OnAddMember, OnRemoveMember, LevelUp.

Zone transitions are allowed in raids: subzone
changes fire inside raid instances for wing/area commentary.

New event: `raid_idle_morale` — ambient morale chatter between boss
encounters. `CheckRaidIdleMorale()` in `LLMChatterWorld.cpp` fires on
the world timer. Suppressed during active combat only — dead/ghost
members do not block morale.

### Phase 3: Battle Cries, Banter, Idle Boost

**Battle cries**: `_maybe_raid_battle_cry()` in
`chatter_group_handlers.py`. After a party combat reaction in a raid
instance, a different bot shouts a short battle cry in raid chat.
`build_raid_battle_cry_prompt()` produces 5-15 word race/class
flavored war shouts. `BattleCryChance=70`, no cooldown.

**Raid banter**: `build_raid_banter_prompt()` in
`chatter_raid_prompts.py`. Casual between-pulls humor with 10 random
topic hints. `process_raid_idle_morale_event()` picks morale or
banter with 50/50 probability.

**Raid idle boost**: Groups in `RAID_MAP_IDS` (22 Classic/TBC/WotLK
raid map IDs in `chatter_constants.py`) use
`LLMChatter.RaidChatter.IdleChance` (default 30) and
`LLMChatter.RaidChatter.IdleCooldown` (default 20 seconds) instead of the
normal `GroupChatter.IdleChance` and `IdleCooldown`.

**Dead bot awareness**: Idle chatter queries `characters.health` via
LEFT JOIN. Dead bots (`health==0`) get ghost-themed prompt injection
and `[DEAD]` tags in conversation participant lists.

### C++ ownership

| File | Responsibility |
|---|---|
| `LLMChatterRaid.cpp` | Boss pull/kill/wipe hooks |
| `LLMChatterWorld.cpp` | `CheckRaidIdleMorale()` |
| `LLMChatterGroupCombat.cpp`, `LLMChatterGroupQuest.cpp`, `LLMChatterGroupJoin.cpp` | Lifted guards: loot, quest objectives and quest complete (GroupCombat), quest accept batch (GroupQuest), join batch (GroupJoin) |
| `LLMChatterShared.cpp` | `AppendRaidContext()` |
| `LLMChatterConfig.h/.cpp` | 3 morale config keys |

### Python ownership

| File | Responsibility |
|---|---|
| `chatter_raids.py` | Boss, morale, and banter event handlers |
| `chatter_raid_prompts.py` | Boss, morale, battle cry, and banter prompts |
| `chatter_group_handlers.py` | `_maybe_raid_battle_cry()` (combat follow-up) |
| `chatter_raid_base.py` | Shared dispatch, subgroup workers |
| `llm_chatter_bridge.py` | Event routing for `raid_*` types |

### Config keys

| Key | Default | Purpose |
|---|---|---|
| `MoraleEnable` | 1 | Enable/disable morale chatter |
| `MoraleCooldown` | 60 | Per-group cooldown (seconds) |
| `MoraleChance` | 30 | % chance per check |
| `BattleCryChance` | 70 | % chance for raid battle cry on combat |

### Dispatch model

Raid events use `dual_worker_dispatch()` from `chatter_raid_base.py`
with `DISPATCH_RAID_ONLY`: boss pull/kill/wipe and idle morale lines go to
raid chat, not party chat. Boss cooldown is enforced with
per-group, event-type-specific keys including `groupCounter` for
multi-group instances.

---

## 13b. Player Message Conversations (Multi-Bot Replies)

When a player speaks in party chat, the system can trigger a multi-bot
conversation instead of a single-bot reply. This makes groups feel
more socially dynamic.

Known playerbot control commands are not supposed to reach this
conversation path in current source:

- C++ blocks them before creating `bot_group_player_msg` events,
  including known commands following a valid Playerbot `@target`
  selector and `@command` shorthand
- Python keeps `_is_playerbot_command()` as a fallback skip layer
- ordinary `@BotName` conversation and non-command text after a simple
  selector are preserved; valid aura and aggro selectors are always
  treated as unconditional Playerbot control traffic

### Trigger logic

1. `find_addressed_bot()` in `chatter_shared.py` always fires an LLM
   call (even when name matching succeeds) to assess whether the
   message is `multi_addressed` — i.e., directed at the group rather
   than a single bot. Returns a dict:
   `{"bot": name, "multi_addressed": bool}`.
2. When `multi_addressed=True` and at least 2 bots are available,
   the conversation path is forced (bypasses the RNG gate).
3. Otherwise, the conversation path fires with probability
   `PlayerMsgConversationChance` (default 30%), divided by the number of
   bots in the group (floor 1%). This random path is skipped for
   brief casual turns, so a casual single-addressee message always gets a
   single reply; only the multi-addressed path above can still turn a
   casual message into a conversation.

### Multi-addressed detection

The LLM intent check detects plural pronouns ("you guys", "everyone",
"team"), group-directed questions ("what should we do?"), and messages
mentioning multiple bot names. This ensures group-directed speech
gets multi-bot replies without relying on RNG.

When no bot is resolved, the first responder is drawn at random from
the bots other than the most recent bot speaker in party chat (all bots
when only one is available or none has spoken yet).

### Reply guard

A player-message conversation keeps only the first line of each
speaker, as parsed from the reply (also after a brief-casual repair).
Before delivery it drops a line whose final spoken text (ignoring case,
punctuation, spacing and a leading `*action*`) exactly repeats an
earlier line; emote-only lines are not compared. Lines are dropped
whole, never cut. If one line survives it is delivered as a
single reply; if none survive the single-bot path runs instead.

### Architecture

Uses Architecture B: a single LLM call returns a JSON array of 2-3
bot replies. `PlayerMsgSecondBotChance` (default 25%) controls whether
a third bot participates beyond the guaranteed two.

### Relevant files

| File | Responsibility |
|---|---|
| `chatter_shared.py` | `find_addressed_bot()` with multi-addressed intent |
| `chatter_group_prompts.py` | `build_player_msg_conversation_prompt()` |
| `chatter_group_handlers.py` | `execute_player_msg_conversation()` |
| `chatter_group.py` | Routing: single reply vs conversation |

### Config keys

| Key | Default | Purpose |
|---|---|---|
| `PlayerMsgConversationChance` | 30 | % chance of multi-bot reply to player message |
| `PlayerMsgSecondBotChance` | 25 | % chance a 3rd bot joins the conversation |
| `ChatHistoryLimit` | 10 | Recent Party transcript lines used for prompts and analysis, clamped to 1-50 |

`ChatHistoryLimit` is a recent verbatim window, not a rolling summary or
long-term bot memory. Raising it can improve short-term continuity at the cost
of larger prompts and higher token use. Changes require a bridge restart.

---

## 13d. Bot-Initiated Questions

Bots can periodically ask the real player creative questions in party
chat, making them feel socially interested in the player rather than
only reacting to events.

### Trigger logic

A Python timer fires every `BotQuestionCheckInterval` (default 30s).
Each tick:

1. Randomly selects one active group
2. Checks cooldown (10 min default) and inflight guard
3. Rolls `BotQuestionChance` (default 1%)
4. Combat suppression: checks for recent combat/kill/spell/death
   events (90s window via JSON_EXTRACT on `llm_chatter_events`)
5. Gets player name from `get_group_player_name()` or join event
   fallback
6. Selects a random bot, builds prompt with player context
7. Validates response ends with `?` (retry once if not)
8. Delivers via `insert_chat_message()` and stores in chat history

### Reply path (existing, no changes)

When the player replies, it fires `bot_group_player_msg`. The
original question is in `llm_group_chat_history`, so the bot's
reply is contextually aware. `PlayerMsgSecondBotChance` (25%)
can trigger a second bot chiming in.

### Config keys

| Key | Default | Purpose |
|---|---|---|
| `BotQuestionEnable` | 1 | Enable/disable feature |
| `BotQuestionChance` | 1 | % chance per tick |
| `BotQuestionCooldown` | 600 | Per-group cooldown (seconds) |
| `BotQuestionCheckInterval` | 30 | Timer interval (seconds) |

### Relevant files

| File | Responsibility |
|---|---|
| `chatter_group.py` | `check_bot_questions()` main logic |
| `chatter_group_prompts.py` | `build_bot_question_prompt()`, `BOT_QUESTION_TOPICS` |
| `llm_chatter_bridge.py` | Timer integration in main loop |

---

## 13e. Quest Conversations

Quest events (complete, objectives, accept) can trigger multi-bot
conversations instead of single-statement reactions, controlled by
`QuestConversationChance` (default 30%).

### Decision flow

Each of the 3 single-quest handlers (not `quest_accept_batch`)
checks after marking the event as `processing`:

1. Read `QuestConversationChance` from config
2. Call `get_group_members()` to count bots
3. Gate: `len(members) >= 2 and roll <= chance`
4. If conversation: call `_quest_*_conversation()` helper
5. If statement: existing `run_single_reaction()` path

### Conversation helpers

Two shared functions avoid code triplication:

- `_quest_conversation_pick_bots()` — picks 2-3 bots (reactor
  always included), looks up traits + class/race from DB. Returns
  `(bots, traits_map, bot_guids)` or `None`.
- `_quest_conversation_deliver()` — per-message cleanup
  (`strip_speaker_prefix`, `cleanup_message`, sentence-aware 255-char limit),
  staggered delays via `calculate_dynamic_delay()`, first message
  gets action, stores chat history, marks event completed.

Three orchestration functions call these shared helpers:

- `_quest_complete_conversation()` — includes turn-in NPC lookup
- `_quest_objectives_conversation()` — no NPC, no mood update
- `_quest_accept_conversation()` — includes quest_level/zone_name

### Failure handling

If `call_llm()` fails or `parse_conversation_response()` returns
empty, the helper returns `False` and the handler falls through to
the existing statement path.

### Prompt builders

Three new functions in `chatter_group_prompts.py`:

| Function | Quest context |
|---|---|
| `build_quest_complete_conversation_prompt()` | "TRANSACTION COMPLETE", turn-in NPC, celebration |
| `build_quest_objectives_conversation_prompt()` | "PENDING TURN-IN", relief, readiness |
| `build_quest_accept_conversation_prompt()` | "PREPARATION", quest level, zone, anticipation |

### Config

| Key | Default | Purpose |
|---|---|---|
| `QuestConversationChance` | 30 | % chance per quest event |

### Relevant files

| File | Responsibility |
|---|---|
| `chatter_group_handlers.py` | 3 handler mods + 5 helpers |
| `chatter_group_prompts.py` | 3 conversation prompt builders |

---

## 13f. Achievement Event Batching

When multiple bots in the same group earn the same achievement within a
2-second window, the module can collapse those duplicate events into a
single congratulatory reaction.

### Why this exists

Without batching, simultaneous achievement events produce repetitive
party spam and can trigger multiple nearly identical LLM calls.

### Batch logic

`_check_achievement_batch()` in `chatter_group_handlers.py`:

1. queries neighboring `bot_group_achievement` rows for the same
   `group_id` and `achievement_name`
2. considers both `pending` and `processing` rows to avoid ownership
   races
3. assigns the batch to the lowest event ID
4. marks duplicate rows completed
5. returns either:
   - `None` for normal single processing
   - `'already_batched'` for a duplicate row
   - `list[str]` of achiever names for the batch owner

### Relevant files

| File | Responsibility |
|---|---|
| `chatter_group_handlers.py` | `_check_achievement_batch()` and achievement event routing |
| `chatter_group_prompts.py` | Group achievement reaction prompt builder |
| `chatter_bg_prompts.py` | BG-side achievement prompt path |

---

## 13g. Talent Context Injection

The bridge can inject talent-based context into prompts so bots sound
more like their build and spec without literally naming talents.

### Shared construction

`build_talent_context()` in `chatter_shared.py`:

1. loads the character's talents from the DB
2. finds the dominant talent tree
3. picks one talent from that tree
4. looks up a short natural-language description from
   `talent_catalog.py`
5. rewrites wording for `speaker` or `target` perspective
6. adds a guardrail telling the LLM not to name the talent directly

### Injection points

Talent context is invoked from:

- group event handlers
- group player-message paths
- General-channel player reactions
- battleground paths through `chatter_raid_base.py` and
  `chatter_battlegrounds.py`

### Config

| Key | Default | Purpose |
|---|---|---|
| `TalentInjectionChance` | 40 | % chance a given prompt gets talent context |

### Relevant files

| File | Responsibility |
|---|---|
| `chatter_shared.py` | `build_talent_context()` and catalog lookup |
| `chatter_group_handlers.py` | `_maybe_talent_context()` for group events |
| `chatter_group.py` | Talent-aware player/idle/group paths |
| `chatter_general.py` | Talent-aware General prompts |
| `chatter_raid_base.py` | Shared BG/raid talent injection path |
| `talent_catalog.py` | Static talent descriptions |

### Gear and pet context

So bots stop inventing equipment or treating their own pet as a stranger,
prompts can carry a short line naming the speaker's equipped weapons and,
for Hunters and Warlocks, the pet actually summoned (`character_pet`
slot 0; stabled and dismissed pets are ignored). `build_gear_context()` in
`chatter_shared.py` builds it in second person for solo prompts;
`attach_speaker_gear()` / `append_speaker_gear()` add the third-person form
per speaker in multi-speaker prompts. Emote observers also receive the
targeted player's race, class, level and gender. Controlled by
`LLMChatter.GearContext.Enable` (default 1).

---

## 13h. Humor Hints and Conversation Pacing

Two later prompt/delivery changes affect how messages feel even though
they did not introduce new event types.

### Humor hints

`_pick_length_hint()` in `chatter_group_prompts.py` now optionally adds
humor guidance through `_maybe_humor_hint()`:

- 40% chance in normal mode
- 35% chance in roleplay mode

This applies across the group prompt builders that use the shared length
hint path. General-channel prompts were also retuned in the same period
to encourage humor more often.

### Ambient conversation pacing

Ambient multi-bot conversations in `chatter_ambient.py` now pass
`prev_message_length` into `calculate_dynamic_delay()`. That gives later
participants a reading delay before they reply to the previous message,
instead of only reacting to their own output length.

---

## 13i. Emote and Action Prompt Gating

### EmoteChance

`LLMChatter.EmoteChance` (default 20) is an RNG gate that controls
whether the emote list is included in prompts. When the roll fails,
the emote instruction block is omitted entirely, saving ~500 tokens
per LLM call. Applied centrally in `append_json_instruction()` and
`append_conversation_json_instruction()` in `chatter_shared.py`.

If the parser later returns `"emote": null`, insert paths should keep it
null. Python should not synthesize a fallback emote on insert. The
prompt-side `EmoteChance` roll is the source of truth for whether the
LLM was asked for an emote at all.

### ActionChance (dual strategy)

`LLMChatter.ActionChance` (default 10) controls whether action
narrations appear in bot messages. Two strategies:

- **Single statements**: pre-call RNG in `append_json_instruction()`
  decides before the LLM call whether to request an action (saves
  tokens when disabled).
- **Conversations** (General, Proximity, Group idle, Group handlers,
  Screenshot vision): prompts always request actions (in RP mode).
  Python enforces ActionChance per-message post-parse via
  `strip_conversation_actions()` in `chatter_shared.py`. This avoids
  trusting the LLM to randomize naturally.

In normal mode, actions are suppressed at the prompt level for all
conversation paths (no wasted tokens).

### Config keys

| Key | Default | Purpose |
|---|---|---|
| `LLMChatter.EmoteChance` | 20 | % chance emote list is included in prompt (not applied to General channel — emotes are proximity-based) |
| `LLMChatter.ActionChance` | 10 | % chance eligible responses retain/include an action after action gating |
| `LLMChatter.ActionAsEmote.Enable` | 1 | Deliver a line's action as a separate emote before the speech instead of inline `*action*` text (see Delivery in section 2) |

---

## 13j. Emote Reaction System

When a player performs a `/emote` (text emote), the
`OnPlayerTextEmote` hook owned by `LLMChatterGroupCombat.cpp`
classifies the target and routes it through the reaction paths below when
eligible. Grouped-bot verbal reactions and observer chatter require grouped
bots. Direct creature and ungrouped-playerbot reactions do not.

### Reaction paths

| Path | Trigger | Behavior |
|------|---------|----------|
| Silent mirror | Player emotes at a group bot | Independently rolls an 80% default chance to mirror a matching emote (e.g. wave to wave, rude to chicken) via `DelayedMirrorEmoteEvent` with natural timing. Per-bot cooldown `_emoteReactCooldowns` |
| Directed verbal reaction | Player emotes at a group bot | Independently rolls an 80% default chance to queue a `bot_group_emote_reaction` event. Mirror-map coverage, a failed mirror roll, or an active mirror cooldown does not suppress speech. When an animation is scheduled, its name grounds the verbal prompt so speech cannot contradict it. Per-bot cooldown `_emoteVerbalCooldowns` |
| Ungrouped playerbot mirror | Player emotes at an eligible same-team playerbot outside their group | Independently rolls an 80% default chance for mapped emotes and schedules `DelayedMirrorEmoteEvent`. It shares the existing per-bot `_emoteReactCooldowns` map with grouped mirroring |
| Ungrouped playerbot verbal reaction | Player emotes at an eligible same-team playerbot outside their group | Independently rolls an 80% default chance, then queues `proximity_player_emote` with the addressed bot first and zero to two compatible nearby NPC/ungrouped-bot joiners. One prompt receives the original action and complete roster. The bot answers in local `/say`; `_directedBotEmoteCooldowns` is keyed by player, map, instance, and bot for twice `MirrorCooldown` |
| Ungrouped playerbot witness reaction | The addressed ungrouped playerbot's verbal roll fails | Independently rolls a 50% default chance, then selects one or two compatible nearby NPCs/ungrouped bots. The addressed bot remains silent and outside the speaking roster, but stays in the event as structured context so every witness comments on the same player emote |
| Directed NPC verbal reaction | Player emotes at an eligible creature | Independently rolls an 80% default chance, then queues `proximity_player_emote`. The addressed NPC always responds first; zero to two compatible NPCs can join. Per-player/NPC cooldown `_directedEmoteCooldowns`; an actually scheduled mirror animation is included in the prompt so speech cannot contradict it |
| Observer comment | Player emotes at a creature, external player, or nobody | Independently rolls a 50% default chance for a random group bot to queue a `bot_group_emote_observer` event. Python makes the bot offer an offhand remark. Per-group cooldown `_emoteObserverCooldowns` |
| Party observer | Player emotes at a group bot (out of combat) | Besides the target's own mirror and reply, another nearby party bot may chime in through the same observer path (`target_type: party_bot`, same chance and per-group cooldown). At `PartyObserverExchangeChance` (35% default) it becomes a two-line exchange: the observer remarks and the targeted bot answers the observer; otherwise one comment |
| Party-bot witnesses | Player emotes at a group bot (out of combat) | Rolls `PartyBotWitnessChance` (30% default); nearby NPCs and non-party playerbots may react in `/say` through a witness-only `proximity_player_emote` scene (the party bot stays silent there, it answers in party chat). Shares `_directedBotEmoteCooldowns` under a `partybot:` key |
| Mood spread | A contagious emote (dance, cheer, laugh, applaud, rofl, victory) at a group bot or at nobody | Each other nearby alive party bot rolls `MoodSpreadChance` (50% default) to mirror the animation, respecting its own mirror cooldown. Animation only, no chat, no LLM call |

Creatures also mirror emotes directed at them via
`DelayedCreatureMirrorEmoteEvent`. Creature verbal and mirror reactions
are independent and are allowed when the player is solo; only the
observer-comment path remains group-gated. A SmartAI text-emote rule or
configured C++ `ReceiveEmote()` owner suppresses all module reactions for
that creature/emote pair except an independent party-bot observer comment,
so scripted speech, animations, and quest logic cannot be duplicated or
contradicted. SmartAI values are matched exactly;
an inert emote value of zero is logged and ignored rather than treated as
a wildcard. The exclusion cache refreshes at startup and on module config
reload. After `.reload smart_scripts`, also run `.reload config` before
testing changed emote ownership.

An ungrouped playerbot target must pass the proximity anchor, playerbot,
same-team, range, line-of-sight, life, combat, flying, and loading checks
before either direct outcome is attempted. Mounted targets remain eligible;
automatic ambient selection still excludes them. Battlegrounds and arenas are
excluded. The direct route also follows the dungeon and raid proximity-map
settings; with global proximity chatter disabled, mapped mirroring can still
run in the open world. Mirror, addressed-bot speech, and the conditional
witness-scene chance are independent. The witness roll runs only when the
addressed bot stays silent and requires at least one eligible witness. Losing
a roll, hitting a cooldown, or configuring a chance to zero still counts as
an accepted direct route and suppresses observer duplication.

If eligibility fails, or the emote is unmapped while the verbal route is
disabled, a grouped player retains the existing observer path. The fallback
is deliberately passed as `EMOTE_TGT_EXT_PLAYER` so the observer prompt keeps
the target bot's name and treats it like today's external-player target.

Directed NPC conversations choose between player-inclusive dialogue and
an NPC aside about the player's actual action. Bot-directed chains are always
player-inclusive. Prompts forbid fabricated player speech or actions, apply
NPC/playerbot voice rules per speaker, and identify each line's addressee for
facing. Normal-mode playerbot actions are removed even when an NPC in the same
response permits action narration.

### Ownership split for emote bugs

- edit `LLMChatterGroupCombat.cpp` when the bug is about target
  classification, solo-vs-group gating, or which reaction path runs
- edit `LLMChatterGroupEmote.cpp` when the bug is about mirror maps,
  mirror cooldowns, scripted-emote ownership, creature/bot facing, or
  delayed emote execution
- edit `LLMChatterProximity.cpp` or `chatter_proximity.py` when the bug is
  about directed NPC/playerbot verbal reactions or multi-NPC emote
  conversations

### Emote coverage

All ~170 social text emotes trigger reactions. A denylist of 4 emotes
is excluded: `BRB`, `MESSAGE`, `MOUNT_SPECIAL`, `STOPATTACK`. The ten
combat callout emotes (`HELPME`, `INCOMING`, `CHARGE`, `FLEE`,
`ATTACKMYTARGET`, `OOM`, `FOLLOW`, `WAIT`, `HEALME`, `OPENFIRE`) are
excluded from emote reactions as well; custom emotes skip both lists.

### C++ shared infrastructure

- `GetTextEmoteName(uint32)` in `LLMChatterShared.cpp` — reverse
  emote ID-to-name lookup covering 170+ entries including high-ID range
  381-451
- `SendUnitTextEmote(Unit*, uint32, const std::string&)` — consolidated
  emote packet helper; `SendBotTextEmote` overloads delegate to it
- `s_mirrorEmoteMap` — 30+ entries mapping incoming emote to response
  emote (wave to wave, rude to chicken, etc.)
- `s_contagiousEmotes` — emotes that spread naturally (laugh, cheer,
  dance, etc.)

### Python handlers

| File | Event type | Purpose |
|------|------------|---------|
| `tools/chatter_emote_reaction.py` | `bot_group_emote_reaction` | Directed verbal reaction prompt and delivery |
| `tools/chatter_emote_observer.py` | `bot_group_emote_observer` | Observer comment prompt and delivery |
| `tools/chatter_proximity.py` | `proximity_player_emote` | Directed NPC or ungrouped-playerbot response, including compatible mixed-speaker chains |

### Config keys

| Key | Default | Purpose |
|-----|---------|---------|
| `LLMChatter.EmoteReactions.Enable` | 1 | Master toggle |
| `LLMChatter.EmoteReactions.MirrorChance` | 80 | Independent % chance a grouped bot or NPC mirrors back the emote |
| `LLMChatter.EmoteReactions.MirrorCooldown` | 15 | Seconds per-entity cooldown for mirroring |
| `LLMChatter.EmoteReactions.ReactionChance` | 80 | Independent % chance of a grouped-bot verbal reaction to a directed social emote |
| `LLMChatter.EmoteReactions.UngroupedBotMirrorChance` | 80 | Independent % chance that an eligible ungrouped bot mirrors a mapped emote |
| `LLMChatter.EmoteReactions.UngroupedBotVerbalReactionChance` | 80 | Independent % chance that an eligible ungrouped bot answers in `/say` |
| `LLMChatter.EmoteReactions.UngroupedBotWitnessReactionChance` | 50 | Conditional % chance of a witness-only scene when the addressed bot stays silent |
| `LLMChatter.EmoteReactions.ObserverChance` | 50 | % chance of grouped-bot observer comment |
| `LLMChatter.EmoteReactions.ObserverCooldown` | 30 | Seconds per-group cooldown for observer |
| `LLMChatter.EmoteReactions.MoodSpreadChance` | 50 | % chance, per nearby party bot, that a contagious emote spreads as a mirrored animation |
| `LLMChatter.EmoteReactions.PartyObserverExchangeChance` | 35 | % chance a party observer comment becomes a two-line exchange with the targeted bot (bridge) |
| `LLMChatter.EmoteReactions.PartyBotWitnessChance` | 30 | % chance nearby NPCs/non-party bots witness an emote at a party bot in `/say` (server) |
| `LLMChatter.EmoteReactions.NPCMirrorEnable` | 1 | Enable delayed NPC mirror animations |
| `LLMChatter.EmoteReactions.NPCVerbalReactionChance` | 80 | Independent chance that a directed eligible NPC speaks |
| `LLMChatter.EmoteReactions.NPCVerbalCooldown` | 3 | Seconds per player/NPC verbal-emote cooldown; clamped to 0-3 |
| `LLMChatter.EmoteReactions.CxxScriptExclusionEntries` | seven known entries | C++ `ReceiveEmote()` owners suppress direct NPC reactions |
| `LLMChatter.EmoteReactions.CustomEnable` | 1 | React to free-text `/e` and `/me` emotes |
| `LLMChatter.EmoteReactions.CustomMaxChars` | 120 | Maximum length of a custom emote in UTF-8 characters (not bytes); longer text is cut at a character boundary |

### Custom emotes

Free-text emotes (`/e slowly sheathes her sword`) reach the module through
the chat hook. The text is sanitized, clamped to `CustomMaxChars`
characters, and aimed at the player's current target. It then follows the
same routes as a named emote, with two differences: it never mirrors (there
is no animation), and every payload carries the typed text plus
`custom_emote: 1` instead of an emote id. That covers a grouped bot
(`bot_group_emote_reaction`), group observers (`bot_group_emote_observer`),
and an ungrouped playerbot (`proximity_player_emote`, accepted when the
directed playerbot route is enabled). Prompts quote the text as something
the player did (`did this directly at Aliss: "slowly sheathes her sword"`)
rather than rendering it as a `/slash` command, and use the generic tone
pool because free text has no emote category.

### Cooldown eviction

`EvictEmoteCooldowns()` runs hourly to clean up stale entries from the four
group-domain emote cooldown maps. Proximity scan cleanup separately evicts
the NPC `_directedEmoteCooldowns` map using `NPCVerbalCooldown` and the bot
`_directedBotEmoteCooldowns` map using twice `MirrorCooldown`. These maps are
mutex-protected because text-emote hooks may run on map worker threads.

---

## 13k. LLM Request Logging

Every `call_llm()` invocation can be recorded to a JSONL log file for
debugging and analysis. This is a Python-only development feature with
no C++ involvement.

### Files

| File | Purpose |
|---|---|
| `tools/chatter_request_logger.py` | Thread-safe JSONL logger |
| `tools/chatter_log_viewer.py` | Zero-dependency stdlib web UI |

### Logger

`chatter_request_logger.py` provides:

- `init_request_logger(config)` — called once at bridge startup; reads
  config, creates the log directory, sets up the global state
- `log_request(label, prompt, response, model, provider, duration_ms,
  metadata, system_prompt)` —
  called from `call_llm()` via lazy import in `finally` block; writes
  one JSONL line per call
- Rotation: when the log file exceeds `MaxSizeMB`, it is renamed to
  `.1.jsonl` and a fresh file begins

Each JSONL record contains:

```json
{
  "timestamp": "2026-03-18T12:34:56.789",
  "label": "group_join",
  "model": "claude-haiku-4-5",
  "provider": "anthropic",
  "duration_ms": 421,
  "zone_name": "Elwynn Forest",
  "zone_flavor": "A peaceful woodland...",
  "subzone_name": "Goldshire",
  "subzone_lore": "A small hamlet...",
  "speaker_talent": "...",
  "target_talent": "...",
  "system_prompt": "...",
  "prompt": "...",
  "response": "..."
}
```

Metadata fields (zone_name, zone_flavor, subzone_name, subzone_lore,
speaker_talent, target_talent, system_prompt) are only written when
non-empty — absent fields mean the context was not available for that
call. The `system_prompt` field contains the system message content
when the prompt was split via `PromptParts`; absent when the full
prompt was sent as a single user message.

### Labels

Every `call_llm()` call site passes a descriptive `label=` keyword
argument so log entries can be filtered by feature, and
`LLMChatter.LabelModel.Labels` can route calls to a second model by
label. The request log records the exact label of every call. The table
groups the labels by family, which is what a `Labels` pattern such as
`group_*` matches:

| Labels | Calls | Source |
|---|---|---|
| `ambient_*` | idle General chatter: `ambient_statement`, `ambient_conv` | `chatter_ambient.py` |
| `general_*` | General replies and lines: `general_player_msg` (first reply to a player), `general_followup`, `general_conv`, `general_loot` | `chatter_general.py`, `chatter_loot.py` |
| `group_*` | party chat: `group_greeting`, `group_welcome`, `group_player_msg`, `group_idle`, `group_idle_conv`, `group_bot_question` (each with a `_memory` variant when memories are recalled), `group_composition`, `group_farewell`, `group_nearby_obj`, `group_quest_conv`, `group_player_msg_conv`, `group_general_relay`, `group_general_relay_conv` | `chatter_group*.py` |
| `bot_group_*` | party event lines: `bot_group_kill`, `bot_group_loot`, `bot_group_loot_roll`, `bot_group_death`, `bot_group_levelup`, `bot_group_duel_start`, ... | `chatter_group_handlers.py`, `chatter_duel.py` |
| `reaction_*` | reactions to events: `reaction_kill`, `reaction_loot`, `reaction_loot_roll`, `reaction_bg_*`, `reaction_emote`, `reaction_raid`, `reaction_zone_intrusion`, `reaction_world_event`, ... | `chatter_group_handlers.py`, `chatter_battlegrounds.py`, `chatter_emote_*.py`, `chatter_events.py`, `chatter_raid_base.py`, `chatter_world_events.py` |
| `raid_battle_cry` | raid battle cries | `chatter_group_handlers.py` |
| `guild_*` | Guild chat: `guild_idle_chatter`, `guild_login_greeting`, `guild_player_message`, `guild_session_summary`, and the event lines (`guild_member_join`, `guild_pvp_kill`, `guild_npc_encounter`, ...) | `chatter_guild*.py` |
| `proximity_*` | nearby /say chatter: `proximity_say`, `proximity_conversation`, `proximity_reply`, `proximity_player_conversation`, `proximity_player_emote`, ... | `chatter_proximity.py` |
| `screenshot_*` | `screenshot_vision`, `screenshot_conv` | `chatter_screenshot_handler.py` |
| other | `event_conv` (world events), `single_reaction`, `precache`, `find_addressed_bot`, `memory_generation`, `bot_<field>` (bot identity) | `chatter_world_events.py`, `chatter_handler_pipeline.py`, `chatter_cache.py`, `chatter_shared.py`, `chatter_memory.py`, `chatter_identity.py` |

### Web viewer

`chatter_log_viewer.py` is a standalone script with no external
dependencies (Python stdlib only). Run it on the host:

```bash
python modules/mod-llm-chatter/tools/chatter_log_viewer.py \
    --log modules/mod-llm-chatter/logs/llm_requests.jsonl \
    --port 5555
```

Then open `http://localhost:5555`.

Features:

- entry list (left panel) + detail view (right panel)
- draggable vertical column divider and horizontal prompt/response divider
- semantic prompt section highlighting with colored left borders:
  IDENTITY, TRAITS, CONTEXT, TASK, RULES, FORMAT, STYLE
- section pill badges in the prompt header
- system prompt pane with copy button, visible when the JSONL entry
  contains a `system_prompt` field
- JSON pretty-print for structured responses
- copy buttons for prompt, response, and system prompt
- filtering by label and text search
- pagination
- auto-refresh every 30s (toggleable)

### Docker bind mount

The log file is written inside the container at `/logs/llm_requests.jsonl`
and mapped to the host at `modules/mod-llm-chatter/logs/` via a bind
mount in `docker-compose.override.yml`:

```yaml
volumes:
  - ./modules/mod-llm-chatter/logs:/logs:rw
```

**Applying mount changes** requires container recreation, not just restart:

```bash
docker compose --profile dev up -d ac-llm-chatter-bridge
```

### Config keys

All three keys are `[BRIDGE]` scope (Python-only; no server restart needed).

| Key | Default | Purpose |
|---|---|---|
| `LLMChatter.RequestLog.Enable` | 0 | Enable/disable logging |
| `LLMChatter.RequestLog.Path` | `/logs/llm_requests.jsonl` | Log file path inside container |
| `LLMChatter.RequestLog.MaxSizeMB` | 50 | Rotation threshold |

---

## 13c. Responsive Delays

Player-directed replies use faster timing than ambient chatter. The
`calculate_dynamic_delay()` function in `chatter_shared.py` accepts a
`responsive=True` parameter that:

- skips the reading, typing and distraction simulation
- waits a random `LLMChatter.ResponsiveDelayMin` to
  `LLMChatter.ResponsiveDelayMax` milliseconds (default 4000-8000)
- ignores `MessageDelayMin`/`MessageDelayMax`, which keep governing
  ambient timing

Party player-message paths (single reply, conversation, multi-addressed)
use responsive delays. Other channels own their reply timing:

- General: the first reply to a player uses the responsive draw capped at
  `GeneralChat.FirstReplyMaxDelay` (default 5 seconds; `0` removes the
  cap) in `chatter_general.py`
- Guild player replies: a first delay of
  `GuildChatter.PlayerReplies.FirstDelayMin`-`FirstDelayMax` (8-20
  seconds), then standard timing for later lines (`_reply_delays()` in
  `chatter_guild_player.py`)
- proximity: its own length-aware pacing (`chatter_proximity_pacing.py`,
  section 13q)

Ambient chatter, idle banter, and world events continue to use standard
timing.

---

## 13l. Shared `chatter_shared.py` Helpers

Key helpers provided by `chatter_shared.py` for use across prompt and
delivery code:

| Helper | Purpose |
|--------|---------|
| `calculate_dynamic_delay(responsive=False)` | Delivery timing — uses the `ResponsiveDelayMin`/`Max` range instead of the full simulation when `responsive=True` |
| `find_addressed_bot(...)` | Explicit/implicit addressee, multi-addressed intent, brief-casual scale, and optional-reply classification via LLM context analysis |
| `should_reply_to_optional_casual(...)` | One bounded RNG roll for semantically optional brief turns; non-optional turns always pass |
| `bound_brief_casual_response(...)` | Deterministically enforce the 8-word/50-character brief contract while preserving a usable original response and emote |
| `build_conversational_scale_guidance(...)` | Shared instruction that keeps Guild, General, party, proximity-speech, and proximity-emote responses proportional to the player's conversational scale |
| `should_include_action()` | Single RNG roll gating narrator action inclusion (`random.random() < get_action_chance()`). Use at conversation delivery sites instead of calling `get_action_chance()` directly to avoid double-rolling the probability |
| `PromptParts(str)` | Explicit `PromptParts(user_prompt, system_block)` wrapper; `call_llm()` sends the stored parts as user and system messages (section 5) |
| `build_talent_context(...)` | Talent-aware personality context builder |
| `build_race_class_context(...)` | Race/class identity and speech-trait injector |

The `should_include_action()` helper was introduced to fix an
`ActionChance` double-roll bug: `append_conversation_json_instruction`
was pre-filtering speakers with its own `_action_chance` RNG gate, then
delivery was rolling again, making effective probability p² instead of p.
The fix is: the prompt instruction now lists **all** eligible speakers
without pre-filtering; delivery enforces `ActionChance` once via
`should_include_action()`.

---

## 13m. Dungeon Context Injection

When a group is inside a dungeon or raid instance, party chatter prompt
builders replace zone/subzone lore with dungeon-specific flavor text.

`get_group_location()` now threads `map_id` to all major party chatter
prompt builders. Each builder calls `get_dungeon_flavor(map_id)` — if a
flavor entry exists for that map, it replaces the zone/subzone lore
block with the dungeon's atmospheric description and tone.

Affected prompt builders:

- kill reaction
- loot reaction
- death reaction
- achievement / group achievement
- wipe reaction
- corpse run commentary
- nearby object (both statement and conversation)

Builders that intentionally do **not** receive dungeon context injection:

- OOM / low-health callouts (state-focused, not location-flavored)
- level-up (character milestone, independent of location)

### Location lore sources

| Text | Source | Key | Lookup |
|------|--------|-----|--------|
| Short zone description | `ZONE_FLAVOR` in `chatter_constants.py` | zone ID | `get_zone_flavor()` |
| Full zone description | zone `description` in `subzone_lore.json` | zone ID | `get_zone_lore()` |
| Subzone description | subzone `description` in `subzone_lore.json` | zone ID, then area ID | `get_subzone_lore()` |
| Dungeon, raid and arena description | `DUNGEON_FLAVOR` in `chatter_constants.py` | map ID | `get_dungeon_flavor()` |
| Raid chat lore | `RAID_LORE` in `chatter_raid_prompts.py` | raid name | direct |
| Battleground lore | `BG_LORE` in `chatter_constants.py` | battleground type ID | `get_bg_lore()` |

All texts are written in the world's voice for the WotLK 3.3.5 timeline:
no game terms, no quest plots, neutral between the factions, and bosses
described as present powers. `ZONE_FLAVOR`, `DUNGEON_FLAVOR` and `BG_LORE`
have ruRU, frFR, deDE and esES copies in `tools/locales`. The full zone
description and the subzone descriptions are English only;
`get_zone_lore()` returns nothing when the configured language has a
translated `ZONE_FLAVOR` entry, so callers fall back to it. Unreachable and
never-built areas have an empty subzone description, which also falls back
to the zone text.

The full zone description is used only where the zone itself is the
subject: arriving in a zone (`bot_group_zone_transition`) and the Guild
zone topic. Everything else uses the short `ZONE_FLAVOR`.

Arenas are in `DUNGEON_FLAVOR`, so every instance-aware path treats them
as instances; the four open-air arenas are also in `OPEN_AIR_INSTANCES`.
`BG_MAP_NAMES` lists all six battlegrounds, including Strand of the
Ancients and Isle of Conquest.

### Where open-world location lore is injected

- **Proximity** (`proximity_say`, `proximity_conversation`, replies,
  player say and emote scenes): `build_location_prompt_lines(extra,
  describe=True)` adds the zone description and the subzone description,
  each when it exists. It is added when any speaker is in-world (an NPC
  in either mode, or a playerbot in roleplay mode) and the
  `LLMChatter.LocationContext.EventChance` roll passes (default 50), like
  the party reactions; the scene always names the zone and subzone. A
  scene whose topic is a location topic (section 13za) skips the roll and
  always carries both descriptions, because the topic only names the
  place. The payload carries
  `area_id` for this; a payload from an older worldserver without it finds
  the subzone by its `subzone_name` within the zone
  (`find_subzone_id()`).
- **Party reactions in the open world** (kill, death, wipe, corpse run,
  quest accept, quest objectives, quest complete and their conversation
  variants, join greeting): roleplay mode only, through
  `maybe_event_location_lines()`. The roll uses
  `LLMChatter.LocationContext.EventChance` (default 50), because subzone
  descriptions are long and these lines are short. Instances and
  battlegrounds are skipped; they keep their own flavor.
- **Party idle chatter, bot questions, player replies, General
  reactions, nearby objects and screenshots**: zone and subzone
  description in roleplay mode, names in normal mode.
- **Guild world events** (`guild_meet_greeting`, `guild_npc_encounter`):
  zone and subzone description in roleplay mode. The `/say` greeting adds
  both itself; the Guild posts (the meet follow-up and the NPC encounter)
  are built with `name_location`, which lets the line name the speaker's
  zone and adds its description, and the scenario adds the subzone
  description. Other Guild event lines still may not name where a speaker
  is. `guild_join_zone_announce` gets the zone description.
- **Transport arrivals**: `transport_arrives` sends `dock_area_id`, the
  area the boat or zeppelin is in as it arrives, so the arrival can
  describe the harbour. Other world events (weather, holidays, day and
  night) are zone-wide General chat and get the zone description only.
- **General ambient chatter and replies to players in General**: zone
  description only. General is zone-wide, so no subzone is described.
- **Zone intrusion yells** (`player_enters_zone`): zone and subzone
  description in roleplay mode, names in normal mode. The payload carries
  `area_id` and `subzone_name`; an older payload gets the zone only.

---

## 13n. Persistent Bot–Player Memory

### Overview

Bots keep a bounded journal of moments shared with each real player
(`llm_bot_memories`, one row per memory, keyed by `bot_guid` +
`player_guid`). On re-invite the bot greets the player as someone it
knows, and later prompts may draw on the journal. A memory is one plain
first-person sentence: facts only, in the bot's own voice and in the
register of the chat mode.

### Memory lifecycle

1. **Group join** (`process_group_join_event` /
   `process_group_join_batch_event`)
   - `start_session()` registers the bot in the in-memory session tracker.
   - `get_bot_memories()` fetches the best-fitting memories for the
     greeting (see Recall). If any exist, the greeting is a reunion; at
     `RecallChance` one of them is picked out to mention. A rejoin and a
     battleground arrival show no memories, so they only check that some
     exist (`shown=False`).
   - A first meeting writes the templated `first_meeting` memory through
     `insert_first_meeting()` ("Met X and began adventuring together in
     <zone>.", with zone and map), once per pair. It is active at once and
     never discarded or evicted.
   - Joining while the player is inside a dungeon may record a `dungeon`
     memory.
   - A normal join generates the visible greeting and then pre-generates
     the farewell stored in `llm_group_bot_traits`. A player-session rejoin
     skips the duplicate greeting but still prepares the farewell. An
     existing persistent farewell is reused without an LLM call; a missing
     farewell is generated before the rejoin event completes.
2. **During the session.** Event handlers call `queue_memory()`.
   - It resolves, while the trait rows still exist: the place (zone,
     area, map), the chat mode, the bot's persona (traits, tone,
     backstory: this session's row, else `llm_bot_identities`) and the
     other bots present.
   - The LLM call runs on a two-thread pool, and the row is inserted with
     `active = 0`, `zone_id`, `map_id` and `companions`.
   - A memory is one or two sentences of about `TargetChars` (250)
     characters; `_clamp_memory_text()` keeps it within `MaxChars` (350)
     at write time, and a reply more than a quarter over the cap is
     discarded.
3. **Group farewell** (`process_group_farewell_event` →
   `flush_session_memories()`)
   - C++ sends the prepared `llm_group_bot_traits.farewell_msg`
     synchronously during `OnRemoveMember`, before deleting the trait row.
     The Python farewell event does not generate the visible message.
   - **Session at least `SessionMinutes`:** the bot's pending rows become
     active and the pair is pruned to the cap. On the first such farewell
     in a group with two or more bots, each bot may record a
     `party_member` memory (`PartyMemberGenerationChance`) stating how long
     the party adventured together and who was there.
   - **Shorter session:** the pending rows are deleted.
4. **Sessions that end without a farewell** (logout, crash).
   `activate_orphaned_memories()` runs at bridge start and on every bridge
   cleanup tick. It promotes the pending rows of dead groups whose session
   was long enough, deletes the rest, prunes to the cap and skips live
   groups. The `idx_active_group` index keeps its scan of pending rows
   cheap.
5. **Bridge restart.** `rehydrate_active_sessions()` rebuilds live sessions:
   - it resolves the real player (`get_real_player_guid_for_group()`) and
     the members;
   - it resumes the session clock from the group's pending rows, or its
     trait rows, so memories written before the restart still activate at
     farewell.

### What is stored, and when

| Type | Trigger | Who records it | What the prompt is told |
|------|---------|----------------|-------------------------|
| `first_meeting` | first join of a pair | the joining bot | fixed template, no LLM |
| `dungeon` | joining inside an instance, or the dungeon-entry event; once per bot and instance per session | the joining or reacting bot | "Entered <instance>" |
| `boss_kill` / `rare_kill` | boss or rare kill | up to `MaxBotsPerEvent` bots | "Killed <creature>" |
| `wipe` | party wipe | the reacting bot | "Wiped to <killer>" |
| `quest_complete` | quest completed | the reacting bot | "Finished the task "<name>" together", with background: how the quest-giver summed up the task (`LogDescription`; `QuestDescription` only when there is no summary) and what they said on turn-in (`quest_offer_reward.RewardText`, up to about 300 characters); localized, placeholders (`$N`, `$R`, `$C`, `$B`, `$G`) filled in |
| `discovery` | the player discovers a new subzone (C++ watches the explored-area flags, at every level; no scan with `Memory.Enable` or `DiscoveryEnable` off) | bots of at least `DiscoveryMinLevel` within `DiscoveryRange` yards of the player at that moment (C++ `nearby_bot_guids`; with none, or a player below the level, no event), up to `MaxBotsPerEvent`, at `DiscoveryGenerationChance`; at most `MaxDiscoveriesPerSession` discoveries per session, counted once per discovery when at least one bot passed its roll | "<player> discovered <subzone> in <zone>, and I was there with them" (only the player's explored flags are known), with the zone and subzone descriptions as background; never in a capital city, never for a subzone without a description |
| `duel` | a settled duel fought by a bot of the group or by its real player, whoever the opponent (`bot_group_duel_end`) | the duelling bots, and up to `MaxBotsPerEvent` bots the worldserver saw able to watch (`witness_bot_guids`, the same perception check that picks the reactor; an older payload without it gives the duellists only), at `DuelGenerationChance` | "I won / <winner> won a friendly training spar against …", or "…; I watched"; an opponent from outside the party is named with gender, race and class ("Torvald, a male Dwarf Warrior from outside the party"), one that could not be identified as "a stranger"; interrupted duels are skipped |
| `achievement` | achievement (not in BGs) | up to `MaxBotsPerEvent` bots | "<earner, or I> earned recognition for: <name>"; in roleplay, achievements with a number in the name ("Level 30", "50 Quests") are skipped without an LLM call |
| `level_up` | a level gained | the reacting bot, and the levelling bot | roleplay: "grew noticeably stronger" in what the calling grows (`CLASS_GROWTH`, as in the party reaction: "a paladin's devotion to the Light and skill at arms"), with the leveler's race and calling; normal: "reached level N" |
| `ambient` | zone transition (`AmbientChance`) | the reacting bot | the place, plus time of day, season and live weather (indoor instances: none; open-air ones: no weather); "nothing else happened". Background: the zone (or instance) and subzone descriptions; with neither, no memory. None while the player or the reacting bot is dead or a ghost (`player_dead`, `dead_bot_guids` from the worldserver) |
| `player_message` | the player's party message (≤ `PlayerMsgMaxLength`, first `PlayerMsgMaxPerSession` per session) | only the bot that answered; never for brief casual lines, bot commands, URLs, or lines marked OOC by chat convention (`((...))`, `[ooc]`); no word lists | "<player> told me: <message>", recorded as a topic, never a guessed intent |
| `pvp_kill` | open-world or BG kill | the bot | the enemy's name, race, class and faction |
| `bg_win` / `bg_loss` | BG match end | party bots | "Won/Lost <BG>" |
| `party_member` | first qualifying farewell, 2+ bots | each bot | duration and companions |


### Generation rules (`build_memory_prompt()`)

- **Inputs:**
  - the bot's identity, personality and voice;
  - in roleplay, a backstory excerpt of about 300 characters marked
    "never contradict it";
  - the player and their gender;
  - the other bots in the party, the location, the event context, and a
    subtle mood and register;
  - optional background lines (place descriptions, a quest-giver's words)
    that keep the memory accurate but are never retold as events.
- **Every mode:**
  - record only what the context states;
  - nothing about the player's feelings, motives, words or actions beyond
    what is given;
  - no outcomes that are not stated;
  - others who took part are named, or called "the party", never erased
    into a duo;
  - no invented childhood, family or past;
  - no "today", "yesterday" or "just now";
  - an empty memory when there is nothing true to record (it is then not
    stored).
- **Roleplay:** an in-world voice; never levels, achievements, quests,
  experience, loot rarity or interface terms.
- **Normal mode:** a player's short session log; game terms are allowed.

### Recall (`get_bot_memories()`)

- **Scoring:** every active memory of the pair is scored:
  - **plus:** the current instance or zone; companions who are present
    now; recency; type weight (`MEMORY_TYPE_WEIGHTS`: boss, dungeon and
    wipe above ambient);
  - **minus:** shown within the last `RecallHoldoffMinutes` (30); names
    a companion who is absent;
  - a small random jitter; then the top `RecallCount` (or
    `IdleRecallCount`) are returned.
- **No topic filter:** replies get the top-scored memories like any other
  prompt, so "remember the Deadmines?" asked from Durotar can still be
  answered; the reply prompt leaves relevance to the LLM ("mention one
  only if it fits, otherwise ignore them").
- **Rendering:** each memory is prefixed with its age ("(about a week
  ago)"), computed in SQL (`TIMESTAMPDIFF` against the DB clock), so the
  bridge's time zone never matters. `memory_block_notes()` adds that the times are how long ago it
  happened and that people named may not be present; in normal mode it
  adds the paraphrase-as-a-player rule.
- **Framing:**
  - the greeting uses memories as passive context;
  - replies may mention one if it fits, otherwise ignore them;
  - idle lines and idle conversations are a chance-gated moment to look
    back: the memory is their subject, told in the bot's own words;
  - the bot question is built around one memory.
- **Used means shown:** every caller puts all the memories it fetches
  into its prompt, so every returned row gets `used = 1` and
  `last_used_at`. `shown=False` (a rejoin, a battleground arrival) only
  checks that memories exist and writes nothing.

### Cap and eviction

`MaxPerBotPlayer` is enforced on every insert path and after activation.
`_evict_one()` deletes the least valuable active row:
- shown rows first, then the one unseen the longest, then the oldest;
- never `first_meeting`.

Each (bot, player) journal has one owner at a time: a fixed set of
striped locks (`_journal_lock()`) is held around count, prune and insert
(the `party_member` insert at farewell), around activation and its prune,
and around orphan promotion and its prune. The insert ends its
connection's read snapshot before counting. When only `first_meeting`
rows fill the cap, the insert is refused instead of going over.

### Files

| File | Role |
|------|------|
| `chatter_memory.py` | Session tracking (incl. the discovery cap), context resolution, generation prompt, insert/cap/eviction with journal locks, flush, orphan recovery, rehydration, scored recall, age labels, recall notes |
| `chatter_group.py` | Join recall and first meeting, reply/idle/question recall, player-message memories |
| `chatter_group_handlers.py` | Event memories (kill, achievement, quest with the quest-giver's words, level, ambient, wipe, PvP, dungeon entry, discovery) |
| `chatter_duel.py` | Duel memories (`duel_memory_context()`) |
| `chatter_shared.py` | `get_quest_memory_texts()`, `clean_quest_text()`, `quest_memory_background()` |
| `src/LLMChatterGroupDiscovery.cpp` | Explored-flag watch that queues `bot_group_discovery` (level, range and `Memory.Enable` gates) |
| `src/LLMChatterDuel.cpp` | `DuelWitnesses()`: the reactor and `witness_bot_guids` |
| `chatter_group_prompts.py` | `<past_memories>` blocks in greeting, reply and bot question |

### Database

| Table / file | Purpose |
|--------------|---------|
| `llm_bot_memories` | The journal. Columns of note: `memory_type`, `memory`, `active`, `used`, `last_used_at`, `session_start`, `zone_id`, `map_id`, `companions`, `created_at` |
| `llm_bot_identities` | Persistent personality keyed by `bot_guid`; regenerated only on `IdentityVersion` bump |
| `updates/20261028_memory_context.sql` | Adds `zone_id`, `map_id`, `companions` |
| `updates/20261028_memory_events.sql` | Adds the `bot_group_discovery` event type and the `duel` memory type |
| `updates/20261101_memory_active_index.sql` | Adds `idx_active_group (active, group_id, bot_guid, player_guid)` for the orphan scan |
| `optional/memory_cleanup.sql` | Not applied automatically; for roleplay journals, English text only: previews and deletes pre-2026-10-28 rows with game terms, "today", over 350 characters, or stale pending state; never `first_meeting` |

### Config keys

| Key | Default | Quieter | Purpose |
|-----|---------|---------|---------|
| `LLMChatter.Memory.Enable` | `1` | `1` | Master toggle; the worldserver reads it too and skips the discovery watch |
| `LLMChatter.Memory.SessionMinutes` | `3` | `3` | Minimum session length to keep pending memories |
| `LLMChatter.Memory.MaxPerBotPlayer` | `30` | `30` | Cap on active memories per bot–player pair |
| `LLMChatter.Memory.TargetChars` | `250` | `250` | Length the memory prompt asks for |
| `LLMChatter.Memory.MaxChars` | `350` | `350` | Longest stored memory |
| `LLMChatter.Memory.RecallHoldoffMinutes` | `30` | `30` | A shown memory waits this long before it is recalled again |
| `LLMChatter.Memory.RecallChance` | `20` | `20` | % chance the reunion greeting picks one memory to mention |
| `LLMChatter.Memory.RecallCount` | `3` | `3` | Memories for a greeting, a reply or a bot question (1-10) |
| `LLMChatter.Memory.IdleRecallChance` | `20` | `20` | % chance idle chatter, a bot question or a reply draws on memories |
| `LLMChatter.Memory.IdleRecallCount` | `2` | `2` | Memories for idle chatter (1-10) |
| `LLMChatter.Memory.MaxBotsPerEvent` | `2` | `1` | Most bots that record one boss, rare or achievement memory |
| `LLMChatter.Memory.DiscoveryEnable` | `1` | `1` | Worldserver: watch for subzone discoveries |
| `LLMChatter.Memory.DiscoveryGenerationChance` | `60` | `40` | % chance a bot records a discovery |
| `LLMChatter.Memory.DiscoveryMinLevel` | `15` | `15` | Minimum level of player and bot for a discovery memory (checked in the worldserver too) |
| `LLMChatter.Memory.DiscoveryRange` | `100` | `100` | Worldserver: yards within which a bot was there with the player |
| `LLMChatter.Memory.MaxDiscoveriesPerSession` | `3` | `1` | Most discoveries remembered per party session |
| `LLMChatter.Memory.DuelGenerationChance` | `60` | `40` | % chance a bot remembers a settled duel |
| `LLMChatter.Memory.IdentityVersion` | `1` | `1` | Bump to force personality regeneration for all bots |
| `LLMChatter.Memory.*GenerationChance`, `AmbientChance`, `PlayerMsg*` | see conf | see conf | Per-type generation chances and player-message limits |

---

## 13o. Queue and Message Cleanup

The system has four cleanup layers that work together to ensure stale
queue entries and undelivered messages are never visible to players after
a group ends.

| Layer | Trigger | Scope | Mechanism |
|-------|---------|-------|-----------|
| `OnRemoveMember` | Bot removed from group | That bot only | Cancels queue entries containing `bot_guid`; marks messages delivered |
| `CleanupGroupSession` | Group disbands or no real player remains | Full group | Cancels all queue entries for group bots; marks messages delivered. Runs **before** deleting `llm_group_bot_traits` so IN-subqueries resolve correctly |
| Bridge TTL | Each legacy-request job (`process_pending_requests()`, submitted while players are online and a pending legacy request exists) | Global (5-min window) | Cancels `llm_chatter_queue` entries `> 5 MINUTE` old; marks messages `> 5 MINUTE` past `deliver_at` |
| `OnPlayerLogin` | Real player logs in | Global (5-minute grace) | Crash-recovery only. Cancels queue entries `> 5 MINUTE` old; marks messages `> 5 MINUTE` past `deliver_at`. Protects freshly-queued entries from other online players |

The 5-minute grace in `OnPlayerLogin` means other players' active entries
(queued less than 5 minutes ago) are safe. In normal operation
`CleanupGroupSession` handles everything; `OnPlayerLogin` only matters after
a server crash.

---

## 13p. Screenshot Vision

Bots can react to what the player actually sees on screen. A host-side
Python agent captures the WoW game window, sends the screenshot to a
vision-capable LLM, and the bridge generates in-character party chat
from the resulting description.

### Two-stage architecture

**Stage 1 — Host agent** (`screenshot_agent.py`):

1. Captures the WoW game window (`mss` for the pixels, `pywin32` to find
   the window)
2. Crops UI elements (bottom 20%, sides 12%) to isolate the 3D world
3. Resizes to `MaxWidthPx` and encodes as JPEG (`JpegQuality`)
4. Sends to vision LLM (OpenAI, Anthropic, Google, or OpenRouter)
5. Receives structured JSON: environment description, atmosphere,
   creatures, and canonical tags (`landmark_type`, `biome`, `weather`,
   `time_of_day`)
6. Party-only canonical tag dedup prevents repeated Party observations
7. Inserts `bot_group_screenshot_observation` event into
   `llm_chatter_events` via direct MySQL connection. If available, the
   selected bot's live travel state from `llm_group_bot_traits` is
   embedded into event `extra_data`.

**Stage 2 — Bridge handler** (`chatter_screenshot_handler.py`):

1. Claims the event from `llm_chatter_events`
2. Resolves zone/subzone context via existing `get_zone_name()`,
   `get_zone_flavor()`, `get_subzone_name()`, `get_subzone_lore()`,
   `get_dungeon_flavor()`, `get_time_of_day_context()`
3. Builds the playerbot identity and voice via `chatter_mode.py`
4. Adds live travel context when present. This lets the LLM use taxi
   flight, flying mount, ground mount, swimming, or world-transport
   context while avoiding impossible ground actions.
5. Rolls for single statement (`run_single_reaction()`) or multi-bot
   conversation (`append_conversation_json_instruction()` +
   `parse_conversation_response()`)
6. Writes messages to `llm_chatter_messages` for C++ delivery

Roleplay mode treats the vision description as what the character sees
in-world and excludes UI/game-mechanic commentary. Normal mode treats it
as a description of the game screenshot, allows supplied world or UI
details to be discussed without inventing them, and responds in player
voice rather than claiming physical presence in the scene.

### Optional nearby NPC reactions

`Screenshot.Proximity.Enable` adds a separate local reaction to the same
visual observation. Party keeps its existing behavior. The host rolls
`Screenshot.Proximity.Chance` independently after the existing
`Screenshot.Chance` capture-cycle roll; either channel, both, or neither
may speak. Solo players can use the NPC route without a group. A Party
duplicate or failed insertion does not suppress local publication, and a
local failure does not suppress Party.

Local reactions require an explicit `Screenshot.BoundAccountId`, matching
the account in the captured WoW window. Party's automatic group fallback
does not identify the local player. Before spending on vision, the host
requests server preflight for eligible live NPCs within
`ProximityChatter.ScanRadius`. No eligible Party recipient or NPC ticket
means no capture/vision call. BG/arena, combat, flying, disabled instance
maps and active proximity conversations reject local scenes. Ground
mounts remain eligible. After analysis the server rechecks the player and
selects a fresh NPC-only roster using existing proximity compatibility,
conversation chance, line limits, entity cooldowns and zone fatigue.
The fatigue budget can reduce local opportunities further; the screenshot
chance itself is rolled only once. Player `/say` handling is unchanged.

Visuals are background for a personal reaction, never speaker identity or
a list to recite. NPCs always speak as inhabitants of Azeroth, including
normal mode. Authoritative location/lore remains; this route uses the
supplied visual environment/time/weather instead of the ordinary proximity
environment block and random topic. Ordinary proximity weather handling is
unchanged. Biome is not used in prompts.

The request expires if vision takes too long, the player changes session,
map or instance, or moves beyond the scan radius from preflight. Each
delivered line rechecks the snapshot and NPC range/visibility. Restart or
config reload invalidates outstanding local captures. `MaxAgeSeconds`
bounds preflight through server consumption, not the last spoken line;
normal event expiry applies after consumption. Capture and server ticks
are not atomic, so the scene can still change within these bounds.

Deployment for this opt-in route requires:

1. Apply `data/sql/characters/updates/20261003_screenshot_proximity.sql`
   to the characters database (fresh installs include the base table).
2. Regenerate the build configuration for the new C++ source, then build,
   install and restart the worldserver using the deployment's normal flow.
3. Set the account binding and enable screenshot/proximity settings;
   reload worldserver config and restart the affected host agent/bridge
   after installing the Python changes.
4. Verify solo/grouped/mounted reactions, no-NPC silence, independent
   channels, and suppression after leaving range, teleporting or relogging.

Missing schema disables server polling with one diagnostic until config
reload. The host preserves Party when local preflight fails. Feature
defaults remain disabled; installing files alone does not activate it.

### Config keys

All under `LLMChatter.Screenshot.*`:

| Key | Default | Purpose |
|---|---|---|
| `Enable` | 0 | Enable/disable the feature |
| `IntervalMinSeconds` | 45 | Minimum seconds between captures |
| `IntervalMaxSeconds` | 120 | Maximum seconds between captures |
| `Chance` | 90 | % chance per interval tick |
| `VisionProvider` | openai | Vision LLM provider (openai, anthropic, google, or openrouter) |
| `VisionModel` | gpt-6-luna | Vision model name |
| `ConversationChance` | 40 | % chance of multi-bot conversation vs statement |
| `MaxWidthPx` | 1024 | Max image width for vision API |
| `JpegQuality` | 75 | JPEG compression quality |
| `BoundAccountId` | 0 | Party account binding; nonzero required for NPC proximity |
| `Proximity.Enable` | 0 | Opt-in NPC route; worldserver and host setting |
| `Proximity.Chance` | 30 | Host local roll after the shared capture-cycle roll |
| `Proximity.PollIntervalMs` | 1000 | Server mailbox poll interval, 100-10000 ms |
| `Proximity.RequestTimeoutSeconds` | 5 | Host preflight wait, 1-30 seconds |
| `Proximity.MaxAgeSeconds` | 60 | Server preflight-to-consumption age, 5-300 seconds |
| `DBHost` | 127.0.0.1 | MySQL host (host machine, not Docker) |

### Relevant files

| File | Responsibility |
|---|---|
| `tools/screenshot_agent.py` | Host-side capture, vision API, event insertion |
| `tools/screenshot_proximity.py` | Host-side NPC preflight and mailbox publication |
| `tools/chatter_screenshot_handler.py` | Bridge handler, prompt building, delivery |
| `tools/chatter_screenshot_context.py` | Shared scene-as-background guidance and NPC visual context |
| `src/LLMChatterScreenshot.cpp/.h` | Server mailbox polling and delivery freshness for the NPC route |
| `tools/llm_chatter_bridge.py` | Event routing via registry-built handler map |
| `tools/chatter_event_registry.py` | Registry entry for `bot_group_screenshot_observation` |
| `conf/mod_llm_chatter.conf.dist` | Config key definitions |

### Notes

- The agent runs on the host machine, not inside Docker
- Party-only screenshot operation needs no screenshot-specific C++ path;
  the optional NPC route requires its server coordinator and migration
- The vision biome tag is excluded from bot prompts (unreliable);
  zone/subzone names from the database are authoritative
- Indoor scenes are explicitly supported in the vision prompt
- A `skip_reason` field in the structured JSON aids debugging when
  screenshots are rejected (e.g., loading screen, character select)
- Cost depends on the configured vision model and capture interval; each
  capture that passes the chance roll is one vision call

---

## 13q. Proximity Chatter

Bots and NPCs can engage in ambient `/say` conversations as the player
moves through outdoor maps, dungeons, and raids. Unlike General-channel
chatter (zone-wide) or
party chat (group-scoped), proximity chatter is spatially local — only
players and bots within `/say` range (~40 yards) see it.

### Scan and trigger

C++ `CheckProximityChatter(bool instanceMaps)` runs on independent
outdoor and dungeon/raid timers in `LLMChatterWorld.cpp`, delegating to
`LLMChatterProximity.cpp`. Older configs without scoped keys inherit the
legacy `ScanIntervalSeconds` and `Chance` values:

1. Iterates alive, out-of-combat real players in eligible maps
2. Scans within `ProximityChatter.ScanRadius` (default 40 yards) for
   eligible NPCs and party bots
3. NPC eligibility follows one policy in every supported map: universal
   life/combat/range/LOS safety checks; `SpeakerDenyEntries`;
   boss exclusion; guards and strong interactive NPC roles; humanoids;
   then explicitly allowlisted non-humanoid entries. Everything else is
   rejected. This permits carefully selected friendly or hostile
   non-humanoids without making ordinary wildlife or summons talk.
   Creatures the player cannot detect, non-selectable or fake-dead
   creatures, engine-marked triggers, and templates carrying the internal
   `[DND]`/`(DND)`, `[PH]`/`(PH)`, or `[UNUSED]`/`(UNUSED)` markers are
   always rejected so spell, event, placeholder, and encounter helpers
   cannot speak.
   Movement and pathing do not disqualify an otherwise eligible speaker.
4. Bot eligibility: party bots can participate, but conversations
   where all speakers are party bots are skipped (idle chat handles
   that case)
5. Rolls `OutdoorChance` or `InstanceChance` for the current map
6. Selects 1-4 speakers from the candidate pool
7. Queues either a `proximity_say` (single statement) or
   `proximity_conversation` (multi-speaker) event

NPCs are identified by spawn GUID (`Creature::GetSpawnId()`) rather
than entry ID. Map and instance IDs scope cooldowns, active scenes, and
reply history so separate copies of the same dungeon cannot share
context. Mutually hostile candidates cannot join one ambient scene.

A `proximity_conversation` with only NPC speakers is overheard talk among
them: the prompt carries no description of the player, and only nearby
NPCs (`nearby_npc_names` in the payload) may be addressed, never the
player or the bots. A payload without that list offers nobody.

### Delivery channels

Three local delivery channels are handled by
`LLMChatterDelivery.cpp`:

| Channel | Packet | Visual |
|---------|--------|--------|
| `say` | `CHAT_MSG_SAY` | Normal `/say` text for bots |
| `msay` | `CHAT_MSG_MONSTER_SAY` | NPC speech bubble |
| `myell` | monster yell | Extended-range boss line |

Ordinary-scene facing is best effort. A bot with idle or random movement,
a playerbot that follows its master but is standing still at that moment
(follow movement, not travelling), or an NPC whose spawn never moves, may
rotate via `SetFacingToObject()`. A follower that is walking or running is
never turned; its follow movement re-faces it once it moves again. NPCs
that wander or patrol, and any scripted or controlled movement, speak or
emote without rotation: turning them replaces their own movement and the
core may not resume it. When a speaking bot's facing target is the real
player or a member of its own group, it turns only with
`GroupChatter.FacingPartyChance` (default 50; 100 always turns, 0 never),
rolled once per line. A roll against turning is final for that line: the
bot keeps its current facing and does not turn toward another target
instead. NPCs, objects and other targets are always faced when safe.
With voice on (`Voice.FaceAtVoice.Enable`), a bot line that may be voiced
decides its facing at send but turns when its audio starts: the decided
target waits per message and is applied once the line is playing (after
revalidating bot, target, map, instance, phase and session), or dropped if
it never plays. Lines that end up unvoiced turn right after the send.
Directed rows can identify the real
player, bot, or NPC addressee explicitly, so NPC asides face the other NPC
while player-inclusive lines face the player when appropriate. One facing
lease is kept through the final queued line before the original orientation
is restored.

### Player reply detection

When a real player speaks in `/say`, a selected eligible NPC or same-team
ungrouped playerbot is the addressee. Another nearby candidate overrides that
selection only when its name is explicitly marked as a vocative with an
adjacent comma or colon. With no selection, an unambiguous full name or
meaningful token that is unique among nearby candidates can direct the line
anywhere it occurs. Subnames and configurable title/place stopwords are
excluded; ambiguous matches fail closed. A differently named candidate is the
preferred joiner rather than automatically replacing the selected addressee.
An ineligible cross-faction named bot falls back only to an already selected
eligible NPC or same-team ungrouped bot; otherwise the direct route is
suppressed. A living selected player, party bot, boss, or runtime-ineligible
speaking NPC only suppresses fallback when named by full name or a unique
meaningful name token in the message.
An unrelated selection no longer prevents nearby replies. Dead and
non-speaking targets such as corpses and critters are ignored, allowing
normal fallback. The
`ProximityScene` struct tracks:

- active conversation participants
- map, instance, zone, and timestamp
- the original topic context

This enables natural player-to-NPC/bot exchanges while making direct
targeting authoritative when the player uses it. Every NPC-directed `/say`
or eligible NPC emote starts with the addressed NPC, then independently
selects zero to two additional compatible NPCs. A bot-directed `/say` or
target-speaking emote starts with the addressed bot and selects zero to two
compatible nearby NPCs or same-team ungrouped bots. If the addressed bot's
emote-speech roll fails, the conditional witness roll can instead require one
or two compatible speakers while keeping the silent target only as structured
context. Ordinary directed scenes use `60,30,10` probabilities for zero, one,
or two joiners. Witness-only scenes use their own `70,30` split for one or
two speakers after the independent witness gate succeeds. A multi-NPC event
may be player-inclusive or
an NPC aside. Bot-directed chains are always player-inclusive, and every line
is generated from the same original player message or action.

Mixed bot-directed selection excludes joiners whose ordinary entity cooldown
is active in memory. It deliberately does not query persisted cooldown state:
only the first speaker's cooldown key is stored with the event, so persisted
lookups cannot represent joiner cooldowns. The addressed `/say` target remains
unthrottled as before; targeted emote speech retains its dedicated pair
cooldown.
Mounted players and mounted playerbots remain eligible for player-initiated
`/say`, including untargeted speech that starts a new scene, as well as
emotes and active-scene replies. Selection and delivery both allow mounting
for these interactions and for automatic nearby conversations. Ground
mounting also permits party observations of nearby points of interest,
raid idle morale, and duel/PvP spectator reactions. Existing combat,
flying, faction, range, visibility and cooldown rules remain in force.
A mounted playerbot still sends the mirrored text-emote packet,
although the client may suppress the corresponding character animation while
the mount is displayed. Before the delayed packet is sent, the bot is
rechecked for combat and the player is rechecked for presence, map, and range
so a stale mirror cannot fire after the interaction has ended.
The same delayed event serves grouped and ungrouped bots, so grouped mirrors
now also require the player to remain on the same map and within
`PlayerSayScanRadius`. The execution-time radius has a one-yard minimum;
setting the proximity scan radius to zero therefore cannot disable every
grouped mirror silently. Grouped verbal reactions remain unaffected.

### Instance and boss grounding

Every ordinary proximity prompt receives the canonical DBC map name,
map and instance IDs, zone/current-area names, and existing curated
dungeon flavor where available. `chatter_instance_context.py` owns this
shared normalization. NPCs also carry disposition and creature rank,
plus their race (from the display model's `CreatureDisplayInfoExtra`
entry, named through `ChrRaces`, so non-playable races resolve too) and
faction affiliation (faction template to `Faction.dbc` name). Every
proximity prompt also describes the nearby real player (level, gender,
race, class) and, under the open sky only, the time of day with
opportunistic season and live zone weather. `OPEN_AIR_INSTANCES` in
`chatter_constants.py` lists the dungeons and raids fought outdoors
(Razorfen Kraul, Zul'Farrak, Stratholme, Zul'Gurub...); party, raid and
proximity prompts all skip time and weather in every other instance
through `instance_has_sky()`.
Curated non-humanoids additionally carry creature type and their
qualification reason so the model knows that the individual can speak
without generalizing that ability to its whole species.
Normal-mode playerbots treat lore as game knowledge; actual NPCs always
remain in-world speakers.

Bosses use a separate path in `LLMChatterBossDialogue.cpp` instead of
joining random ambient scenes. Automatic approach lines and explicitly
selected/named boss replies require the player and boss to be alive,
out of combat, in LOS, in the same dungeon/raid instance, within the
configured boss radius, and beyond calculated aggro range plus the
safety margin. Delivery checks those conditions again. Boss lines use
monster yell for audibility and never change facing or threat. Automatic
lines use a presence session shared by boss spawn and instance, rather
than one cooldown per player. The first line follows a short random
delay. Later speaking opportunities use random delays and a decaying
chance that stops at a configurable floor. A failed roll schedules the
next delayed opportunity instead of rerolling on every scanner pass.
The boss therefore retains a small chance to speak throughout a long
presence. Open-ended opportunities are enabled by default through an
explicit toggle; disabling that toggle restores the optional hard cap.
The session
resets after no eligible player has remained nearby for the configured
period. Recent delivered boss lines are included in later prompts to
discourage repeats and paraphrases.

Explicitly addressed `/say` replies keep their separate per-player
cooldown and postpone the next automatic opportunity without consuming
the automatic line allowance. Dungeon and raid miniboss qualification
uses AzerothCore's registered creature encounters first, with boss-rank,
boss-flag, and single-spawn immunity metadata as fallbacks for special
encounters not present in that registry. This classifier is also used by
group-kill chatter, so eligible registered encounters receive the existing
guaranteed boss-kill reaction rather than normal-trash chance and cooldown
handling. Enter-combat chatter keeps its narrower legacy classifier. Use
`BossSpeakerDenyEntries` for encounters whose scripted presentation
must not receive generated dialogue. Automatic checks use a fair
round-robin schedule with one player and at most one creature-grid search
per configured scan pass. Extended searches caused by `/say` have a
separate per-player/map/instance throttle. During that short window,
an unrelated line is not consumed merely because a boss remains targeted.
A short
boss-name match is ignored when it could refer to different nearby boss
entries unless the selected target disambiguates it; a full name remains
authoritative.

### Topic pools

`PROXIMITY_CHAT_TOPICS` in `chatter_constants.py` provides 150
overheard daily-life topics: rumors and news, coin, appearance, food and
drink, travel, people and gossip, lore, health, animals, omens, leisure,
romance, worries and hopes, faith, and grumbles. Any speaker may draw any
entry anywhere, so no entry assumes the weather, a season or holiday, a
feature of the place, or the speaker's job, home or age.

That pool is the universal source for NPCs and roleplay-mode playerbots.
At `LocationTopics.Chance` they get a topic tied to the zone or instance
instead (section 13za). The topic names the place, and such a scene always
carries the zone and subzone descriptions; scenes with a pool topic get
them at `LocationContext.EventChance`.
`PROXIMITY_PLAYER_CHAT_TOPICS` supplies normal-mode playerbot `/say`
subjects such as gameplay progress, interface/keybind observations,
queues, routes, group needs, and light player banter. Mixed conversations
receive separate NPC and playerbot topic angles.

### Python handling

`chatter_proximity.py` owns the ordinary event handlers:

| Event type | Handler | Behavior |
|------------|---------|----------|
| `proximity_say` | Single NPC or bot statement | One speaker, zone context + topic |
| `proximity_conversation` | Multi-speaker conversation | 2-4 speakers with staggered delivery |
| `proximity_reply` | Player reply response | NPC/bot replies to player `/say` |
| `proximity_player_say` | Directed/nearby response | One addressed NPC or ungrouped playerbot replies |
| `proximity_player_conversation` | Directed nearby exchange | Addressed NPC or ungrouped playerbot plus selected compatible joiners |
| `proximity_player_emote` | Directed social emote | Addressed NPC/playerbot response with optional joiners, or a witness-only scene that preserves a silent bot target as context |

`chatter_boss_dialogue.py` owns `proximity_boss_approach` and
`proximity_boss_player_say`. Both produce one message-only `myell` row
tagged with `owner_subsystem='boss_dialogue'`.

Player-responsive proximity prompts use the shared conversational-scale
guidance. Short casual speech receives a short casual answer, and a simple
social emote receives a lightweight reaction rather than a monologue or a
new topic. The generation model judges player speech semantically; the bridge
does not maintain a phrase list. Semantically brief speech uses the shared
2-8-word / 50-character hard limit and one strict rewrite attempt. A valid
structured emote may be the entire local party/proximity speech reaction only
when that turn is classified `brief_casual`. Explicit player-emote events may
also produce emote-only output, but keep their existing server reaction chance
and are not put through the optional-reply RNG or hard repair gate. Python
stores an empty message plus the emote, and C++ plays the emote without sending
an empty chat packet. Invalid emote names are dropped terminally, and party
emotes in battlegrounds retain the combat-emote allowlist. Guild uses a short
visible third-person narrator action for the equivalent remote reaction;
General continues to use short textual replies.

Prompts include up to four distinct nearby entity names so speakers can
address each other without repeating identical names. One conversation
also selects at most one speaker with a given display name because the
response contract identifies speakers by name. Directed parsing accepts
only exact names or unique tokens, validates an optional `addressee`, and
falls back to the addressed speaker if the conversation output is invalid or
inserts no usable lines.
Roster entries identify each participant as `NPC` or
`PLAYERBOT`; the prompt keeps NPCs in-world and applies ChatterMode only
to playerbots. Uses global `EmoteChance` and `ActionChance` gates (not
custom proximity-specific ones).

### Conversation pacing

Ordinary, directed `/say`, and multi-speaker emote conversations share
`chatter_proximity_pacing.py`. The first generated line has no added wait.
Subsequent gaps use the longer of the current and previous visible lines,
allowing reading and composing to overlap. The default base is 3 seconds
plus that length divided by 20, capped at 8 seconds. Each gap varies by
up to 20%, sampled within the 3-8-second bounds so even long lines vary.
A four-line scene therefore finishes within 24 seconds after its first
scheduled line; generation latency and delivery polling are additional.
Emote-only lines retain the minimum breathing room. Existing delivery-time
range and scene checks still apply. Disable `DynamicPacing.Enable` to
restore the fixed `ConversationLineDelay`. Restart the chatter bridge
when changing these Python-owned settings.

### C++ ownership

| File | Responsibility |
|------|----------------|
| `LLMChatterProximity.cpp` | Scan, filter, directed name resolution, joiner selection, queue, scene/cooldown tracking |
| `LLMChatterProximity.h` | Declarations for world and group combat |
| `LLMChatterBossDialogue.cpp/.h` | Staggered boss safe-band scan, unambiguous direction, synchronized state |
| `LLMChatterDelivery.cpp` | Delivery, drop diagnostics/cancellation, addressee-facing, and live revalidation |
| `LLMChatterWorld.cpp` | Delegates staggered boss scan scheduling |
| `LLMChatterGroupCombat.cpp` | Player `/say` and directed text-emote hooks |
| `LLMChatterGroupEmote.cpp` | Mirror reactions and scripted-emote exclusion cache |
| `LLMChatterShared.cpp` | Creature lookup/role and shared boss cache/classifier |
| `LLMChatterConfig.h/.cpp` | Ordinary and boss proximity configuration |

### Python ownership

| File | Responsibility |
|------|----------------|
| `chatter_proximity.py` | Ordinary/directed handlers, prompts, strict parser, and addressed history |
| `chatter_proximity_pacing.py` | Bounded length-aware gaps for nearby conversation sequences |
| `chatter_instance_context.py` | Shared instance location/lore grounding |
| `chatter_boss_dialogue.py` | Safe one-line boss prompt and `myell` insertion |
| `chatter_constants.py` | `PROXIMITY_CHAT_TOPICS` (150 entries) |
| `chatter_location_topics.py` | Topics tied to the zone or instance |
| `chatter_db.py` | Speaker, player, drop, and explicit addressee message fields |
| `chatter_event_registry.py` | Ordinary and boss event routing |

### Config keys

All under `LLMChatter.ProximityChatter.*`:

| Key | Default | Purpose |
|-----|---------|---------|
| `Enable` | 1 | Master toggle |
| `EnableInDungeons` | 1 | Allow ordinary proximity in dungeons |
| `EnableInRaids` | 1 | Allow ordinary proximity in raids |
| `ScanIntervalSeconds` | 30 | Compatibility fallback for missing scoped intervals |
| `OutdoorScanIntervalSeconds` | 30 | Ordinary outdoor scan timer interval |
| `InstanceScanIntervalSeconds` | 30 | Ordinary dungeon/raid scan timer interval |
| `ScanRadius` | 40 | Yards around player to scan |
| `PlayerSayScanRadius` | 40 | New-scene `/say` response radius |
| `DirectedMaxExtraReactors` | 2 | Global maximum directed joiners, clamped to 0-2 |
| `DirectedBotMaxParticipants` | 3 | Total involved AI entities in a bot-directed chain, including a speaking or silent addressed bot; clamped to 1-3 |
| `DirectedExtraReactorWeights` | 60,30,10,0 | Weights for 0-3 joiner slots; the universal two-joiner cap keeps the final slot at zero; values must strictly descend and total 100 |
| `DirectedWitnessReactorWeights` | 70,30 | Weights for one or two speakers in a witness-only emote scene; must strictly descend and total 100 |
| `DirectedNPCAsideChance` | 35 | % chance a multi-NPC event is an NPC aside |
| `DirectedMaxLines` | 5 | Maximum directed conversation lines |
| `DirectedExpirySeconds` | 30 | Short expiry for directed say, active-scene reply, and emote work |
| `DirectedNameStopwords` | titles and places | Tokens excluded from short-name addressing |
| `SpeakerAllowEntries` | empty | Explicitly approved non-humanoid creature entries |
| `SpeakerDenyEntries` | empty | Ordinary speaker exclusions; overrides all qualifications |
| `Chance` | 30 | Compatibility fallback for missing scoped chances |
| `OutdoorChance` | 30 | % chance per eligible outdoor scan |
| `InstanceChance` | 100 | % chance per eligible dungeon/raid scan |
| `ConversationChance` | 40 | % multi-speaker vs single statement |
| `EntityCooldown` | 1 | Seconds per-entity (spawn GUID) cooldown; clamped to 0-3 |
| `PlayerAddressChance` | 30 | % chance to address the real player |
| `MaxConversationLines` | 4 | Maximum ambient lines |
| `ConversationLineDelay` | 2 | Fixed gap when dynamic pacing is disabled |
| `DynamicPacing.Enable` | 1 | Bridge: length-aware conversation gaps |
| `DynamicPacing.MinSeconds` | 3 | Minimum inter-line gap |
| `DynamicPacing.MaxSeconds` | 8 | Maximum inter-line gap |
| `DynamicPacing.CharsPerSecond` | 20 | Length contribution rate |
| `DynamicPacing.JitterPercent` | 20 | Random variation within gap bounds |
| `ReplyWindowSeconds` | 30 | How long a scene accepts replies |
| `ReplyMaxTurns` | 5 | Maximum tracked scene turns |
| `EnableBossDialogue` | 0 | Boss path; enable for controlled testing |
| `BossApproachCheckIntervalSeconds` | 2 | Interval between one-player round-robin scan passes |
| `BossApproachMaxRadius` | 80 | Extended boss detection/yell radius |
| `BossAggroSafetyMargin` | 0 | Extra yards required beyond live aggro range |
| `BossInitialDelayMinSeconds` | 2 | Minimum delay before the guaranteed first automatic line |
| `BossInitialDelayMaxSeconds` | 6 | Maximum delay before the guaranteed first automatic line |
| `BossRepeatDelayMinSeconds` | 20 | Minimum delay between later automatic opportunities |
| `BossRepeatDelayMaxSeconds` | 60 | Maximum delay between later automatic opportunities |
| `BossRepeatChance` | 80 | Chance that the second automatic opportunity speaks |
| `BossRepeatChanceDecayPercent` | 50 | Multiplier applied to each later repeat chance |
| `BossRepeatChanceFloor` | 10 | Persistent minimum repeat chance after decay |
| `BossUnlimitedAutomaticLines` | 1 | Keep randomized opportunities open-ended |
| `BossMaxAutomaticLines` | 3 | Cap used only when unlimited mode is disabled; zero then disables automatic lines |
| `BossPresenceResetSeconds` | 90 | Eligible-player absence needed to begin a new presence |
| `BossDirectedReplyCooldownSeconds` | 1 | Directed reply cooldown; clamped to 0-3 seconds |
| `BossDirectedScanCooldownSeconds` | 1 | Per-player/map/instance `/say` search throttle |
| `BossSpeakerDenyEntries` | empty | Comma-separated excluded boss entries |

### Schema changes

Migration `20260403_proximity_chatter.sql` adds two columns to
`llm_chatter_messages`:

- `npc_spawn_id` INT UNSIGNED DEFAULT NULL — creature spawn GUID for
  NPC speakers
- `player_guid` INT UNSIGNED DEFAULT NULL — real player GUID for
  proximity scene tracking

Base schema `00000000_llm_chatter_tables.sql` updated to match.

Migration `20260914_npc_multidirectional_interactions.sql` adds
`proximity_player_emote`, `drop_reason`, and the three nullable addressee
columns (`addressee_player_guid`, `addressee_bot_guid`, and
`addressee_npc_spawn_id`). A consumed row still sets `delivered = 1`;
successful speech has a null `drop_reason`, while failed delivery records a
specific reason. Addressed history excludes dropped rows, includes the
player's stored line, and stays scoped to the same addressed NPC, map, and
instance. A dropped line in a directed event cancels its remaining lines.
Apply this migration before starting a bridge or worldserver binary that
contains the new message insert and delivery queries.

Migration `20260908_instance_proximity_boss_events.sql` extends the
`llm_chatter_events.event_type` enum with `proximity_boss_approach`
and `proximity_boss_player_say`. Existing installations require this
migration before boss dialogue can be enabled. Fresh installs receive
the event types from the base schema.

---

### Duel and PvP onlookers

Bots outside the player's group can react to a nearby duel or
overworld PvP kill (`LLMChatterProximityFight.cpp`). The rules favour
restraint:

- Each duel gets one moment (before, during, or after), occasionally
  two, rarely three (`SecondMomentChance`, `ThirdMomentChance`). A PvP
  kill is a single moment.
- Each moment gets one reaction: a statement or a 2-3 bot conversation
  (`ConversationChance`), from one pool. Bots the player can read (same
  faction) speak through the normal proximity events with a fight topic;
  opposite-faction bots only emote (for example applaud or bow after a
  duel, cheer or threaten after a kill).
- Onlookers exclude the fighters and the player's group. Same-faction
  speakers must perceive every fighter they may name
  (`IsUnitPerceivableBy()`), so stealthed fighters stay unnamed.
- Chances (`DuelChance`, `PvPChance`) are scaled by proximity zone
  fatigue; `SceneCooldownSeconds` (per anchor and `SceneCellYards`
  cell) throttles repeated scenes. Bots on their proximity entity
  cooldown are excluded before the reaction shape is chosen, and every
  roster member's cooldown is marked together.
- One onlooker policy (`IsProximityFightOnlookerEligible()`) is applied
  at selection and again before each staggered emote, so an emote is
  skipped if the anchor or onlooker no longer qualifies.
- Lines are revalidated at delivery against the live duel, so a line for
  a cancelled challenge, a finished duel, or a rematch is dropped.

Settings live under `LLMChatter.ProximityChatter.FightReactions.*`.

## 13q2. Group Awareness Outside Party Chat

A bot grouped with others can be chosen to speak outside party chat,
for example as a co-speaker in a proximity `/say` scene or as the bot
answering a player in General. Without help it would not know who it
travels with, and could offer to group with its own party (issue #94).
Group awareness gives each grouped speaker the facts about **its own**
group. Selection is unchanged.

Covered outlets:
- proximity `/say` scenes, conversations, directed lines, emotes and
  replies (`group` per participant, `responder_group` for a reply);
- General replies to a player (first reply, follow-up and extended
  conversation) and transport arrival statements and conversations.
  These payloads carry guid lists instead of per-bot objects, so C++
  sends `bot_groups: {"<bot_guid>": <group>}` for the grouped
  candidates only (`AppendCandidateGroups`). For a General reply the
  snapshot and guard cover every bot that can speak in that zone's
  General right now, uncapped (`CollectGeneralGuardBots`), not only the
  `MaxBotsPerZone` sample. A recent General speaker the bridge adds
  from the channel history is therefore covered too; on a payload
  with `speaker_groups`, one that C++ did not guard (not live in the
  zone) is not added. The block is appended to
  the speaker's prompt and names the channel as the public General
  channel. Other world events (weather, holidays, day/night) carry no
  `bot_groups` and are unchanged;
- Guild chat: player replies (single and multi), login greetings,
  member join / rank change / MOTD comments (the commenters, plus an
  online bot subject that answers once), and idle statements and
  conversations. The guild meet greeting covers the greeter's `/say`
  line and its optional guild post. Each of these payloads carries
  `bot_groups` and `speaker_groups` for every bot that may speak
  (`AppendCandidateGroups`). The block names the channel as guild chat,
  or open `/say` for the greeting;
- the zone-intrusion defender's yell (both intrusion paths).

Other guild world events (NPC encounters, join announcements) already
exclude bots grouped with a real player and are unchanged.

### What a grouped speaker is told

C++ attaches a `group` object to every bot speaker (`BuildSpeakerGroupJson`,
live when the event is queued). For a proximity reply it is
`responder_group`; for General and transport candidates it is the
`bot_groups` entry. The object holds:

- the roster of the speaker's party, or of its own subgroup in a raid
  (at most four online members). Each member carries `near` (same map
  and instance, within `GroupAwareness.NearbyRadius`) and `same_zone`.
- `self`: the speaker's own zone, area and instance.
- `member_since`: when this membership began. Unknown memberships (a
  saved group after a relog or a restart) start at first observation.

The bridge (`tools/chatter_party_presence.py`) renders one block, with
each speaker's knowledge attributed to that speaker. NPCs and ungrouped
speakers are named as knowing none of it, and no speaker gets another
group's private context. A companion is called present only when it is
`near`; otherwise it is "elsewhere in this zone" or "elsewhere". The
group's plans are never inferred.

Private context goes only to a party with a real player, and only
strictly after `member_since` (the join second itself is excluded):

| Context | Party | Raid | Bot-only group |
|---|---|---|---|
| Delivered bot lines (`llm_chatter_messages`, `delivered_at` set, no drop reason) | `party` channel | `raid` channel | none |
| Real player party lines (`llm_group_chat_history`, `is_bot = 0`) | yes | none (subgroup-only speech) | none |
| Recent activity (quest accepted / turned in, dungeon entered, boss defeated, zone reached) | yes | none | none |
| Conversation thread topic | never | never | never |

The thread topic is never used: its start time is when the bridge
adopted it, not when the lines were heard.

Recent activity is an in-memory ring per group, fed by the bridge for
`bot_group_quest_accept` / `_accept_batch` / `_quest_complete` /
`_dungeon_entry` / `_zone_transition` and boss `bot_group_kill` events.
Feeding happens once the orphan guard passes, and uses the event row's
`created_at`, never the processing time.
- **Quest facts** are keyed by name. A completion later than the accept
  reads "turned in"; anything else reads "picked up". Wording is past
  tense only.
- **Bounds:** the ring holds `ActivityMaxEntries` entries per group and
  is guarded by one lock.
- **Clearing:** a group's ring is cleared when its session ends
  (`cleanup_stale_groups`, the active-group reconcile, or the
  all-session cleanup). A tombstone makes later events from before that
  moment ignored. The ring is lost on bridge restart; unknown facts are
  left out.

With no grouped speaker, prompts are unchanged.

### Stale lines are never spoken

Every event with bot speakers carries
`speaker_groups: {"<bot_guid>": {"e", "g", "rev", "fp"}}`, where:
- `e` is the worldserver process epoch;
- `g` is the group id, 0 when ungrouped;
- `rev` is the group's membership revision;
- `fp` is a fingerprint of the group's (member, subgroup) slots.

Delivery recomputes these values live. On any difference the row drops
with `speaker_group_changed`, which happens on:
- leave, join or disband;
- leaving and rejoining the same group;
- a companion joining or leaving;
- a subgroup move;
- a worldserver restart.

When a row drops this way:
- the later lines of the same event are cancelled
  (`cancelled_after_group_drop`), with their reply holds released and
  facing reset;
- a proximity scene the row belongs to is closed (`CloseProximityScene`),
  so the player's next `/say` is not routed to it;
- any later row of a closed scene drops with `scene_closed`, including
  an NPC line or an unchanged speaker's line the bridge commits after the
  drop, and so does a reply continuing it. Delivering a row never
  recreates a closed scene;
- for every outlet, the event row records the lowest dropped sequence
  in `extra_data.group_drop_seq` (written before the cancel above). A
  row the bridge commits later with a higher sequence, such as a
  General follow-up or extended turn generated meanwhile, or a
  transport line, drops with `cancelled_after_group_drop` at delivery
  (`RowFollowsGroupDrop`). Earlier, already heard lines are kept.

Rows without the key (older events) are unaffected.

### Config keys

All under `LLMChatter.GroupAwareness.*`:

| Key | Default | Read by | Purpose |
|-----|---------|---------|---------|
| `Enable` | 1 | bridge | Pass group knowledge; 0 keeps the old prompts (the delivery guard stays active) |
| `HistoryLines` | 4 | bridge | Delivered party lines a speaker may know (0-8) |
| `WindowSeconds` | 600 | bridge | How far back lines and activity count (30-7200) |
| `ActivityMaxEntries` | 5 | bridge | Activity facts kept per group (1-10) |
| `NearbyRadius` | 60 | worldserver | Yards within which a member counts as present (5-200) |

## 13r. Guild Chat Statements and Conversations

Guild chatter is an optional ambient channel. It is enabled by default,
can be disabled with the master toggle, and follows the configured
playerbot chatter mode.

### Trigger and participant ownership

`CheckGuildIdleChatter()` in `LLMChatterWorld.cpp` scans guilds that
contain an online real player. Eligible bot members must be online,
in world, alive, finished loading, and out of combat.

After the normal Guild trigger chance and cooldown gates:

1. C++ rolls `GuildChatter.ConversationChance`.
2. A statement selects one bot.
3. A conversation selects two or three unique bots, limited by
   `GuildChatter.MaxParticipants`.
4. The weighted shared selector gives two- and three-speaker
   conversations equal probability when at least three bots exist.
5. Fewer than two eligible bots always produces a statement.

The event remains `guild_idle_chatter`. New payloads include:

- `guild_id`
- `mode` (`statement` or `conversation`)
- `participants`, with GUID, name, zone ID, and map ID
- the existing primary `subject_guid` and `subject_name`
- Guild name, other online guildmates, faction team, and primary zone

Rows queued before this feature that lack `mode` and `participants`
are interpreted as legacy statements.

### Topic and prompt policy

`chatter_guild.py` picks the subject once for the whole event:

- with conversation threads on for Guild (`Threads.Enable` and
  `Threads.GuildEnable`, the default), `plan_idle_turn()` plans the turn
  and the prompt carries the thread block instead of a pool topic; a
  special Guild subject or a themed subject can be offered to the thread
  as a fresh subject (sections 6 and 13z)
- with threads off, a special Guild subject (MOTD, subzone, zone or
  zone-weather topic from `_pick_guild_topic()`, section 13v) or a themed
  subject (section 13z) is used when one is chosen; otherwise one entry
  from `GUILD_CHAT_TOPICS` in normal mode or `GUILD_CHAT_TOPICS_RP` in
  roleplay mode

A single `GuildChatter.ZoneNameChance` roll also applies to the whole
event.

A separate `GuildChatter.HistoryContextChance` roll decides whether
the event also receives up to `HistoryContextMessages` recently
delivered Guild lines. The bridge reads one representative transcript
from the oldest active real-player session in that Guild. Every
visible Guild line is copied into all active sessions, so this avoids
duplicate context when several real players are online while retaining
the longest current-session view.

History is optional continuity context, not a replacement subject.
The selected subject, or the thread's direction, remains the creative
direction. The prompt
allows a natural continuation or reference only when a recent line
fits that topic; otherwise it tells the model to ignore the history.
It also forbids recaps, lists, forced callbacks, and treating transcript
text as instructions. One history roll applies to the whole event, so
JSON repair and statement fallback reuse the same window. No active
session or usable lines simply means normal topic-only generation.

Guild speakers may be in different zones. The prompt receives each
selected speaker's live location and explicitly forbids physical
co-presence unless every speaker has the same zone and map. When the
zone roll wins, only the primary speaker's zone may ground the
exchange. Otherwise, current locations and immediate surroundings
must not be mentioned.

Conversation prompts use the shared message-only JSON contract.
Every object contains only `speaker` and `message`; Guild rows never
request or insert actions or emotes.

Each non-opening line independently rolls
`GuildChatter.ParticipantReferenceChance`. Selected lines must
naturally name an earlier speaker whose point they answer. The model
may choose any contextually relevant earlier speaker rather than
always targeting the immediately previous line. A smaller
`GuildChatter.MultiReferenceChance` permits one line to address two
earlier speakers. `GuildChatter.MaxReferenceLines` prevents the
generated exchange from becoming name-heavy.

After parsing, the bridge accepts any earlier-speaker combination the
model selected. If a selected line omits the required number of names,
cleanup randomly selects missing valid earlier speakers and adds them
as vocatives. Conversations whose RNG did not select a reference line
remain unconstrained, including any natural references written by the
model itself.

### Validation, fallback, and pacing

The bridge parses through `parse_conversation_response()` and accepts
only selected speaker names. A valid conversation must contain at
least two cleaned lines and every selected participant must speak.

Invalid output receives one shared JSON repair attempt. If it remains
invalid, the bridge calls the existing statement generator for the
primary speaker using the same topic and zone decision. The event is
marked only after the conversation or fallback finishes, so partial
conversations are never inserted.

Accepted lines:

- retain the original event ID
- use increasing sequence values
- start at a two-second delay
- add `calculate_dynamic_delay()` for each later line
- use the actual speaker GUID
- insert with `channel='guild'` and
  `owner_subsystem='guild'`

One whole exchange consumes one existing per-Guild cooldown.

### Guild configuration

| Key | Default | Owner | Purpose |
|-----|---------|-------|---------|
| `Enable` | 1 | Server | Master Guild chatter toggle |
| `Chance` | 15 | Server | Trigger chance per eligible scan |
| `Cooldown` | 300 | Server | Seconds between Guild events |
| `ScanInterval` | 30 | Server | Seconds between Guild scans |
| `ConversationChance` | 50 | Server | Conversation vs statement |
| `MaxParticipants` | 3 | Server | Conversation cap, clamped to 2-3 |
| `MaxTokens` | 200 | Bridge | Base generation token budget |
| `MaxConversationLines` | 4 | Bridge | Maximum conversation lines |
| `HistoryContextChance` | 35 | Bridge | Chance to attach recent visible Guild history |
| `HistoryContextMessages` | 15 | Bridge | Maximum autonomous-history lines |
| `ParticipantReferenceChance` | 25 | Bridge | Per-reply name-reference chance |
| `MultiReferenceChance` | 15 | Bridge | Conditional two-name chance |
| `MaxReferenceLines` | 2 | Bridge | Forced reference-line cap |
| `ZoneNameChance` | 20 | Bridge | Primary-zone mention chance |

---

## 13s. Player-Driven Guild Replies and Session Memory

When Guild chatter and `GuildChatter.PlayerReplies.Enable` are enabled,
every eligible real-player Guild message queues a bot response. The
guarantee applies when the player still has a current login session, at
least one eligible Guild bot exists, and the configured LLM returns a
usable response. One deliberate exception: a semantically optional brief
casual turn is answered only when its
`PlayerChat.OptionalCasualReplyChance` roll passes (default 20), and is
otherwise left unanswered by design.

### Session lifecycle and transcript

`LLMChatterGuild.cpp` owns the session boundary:

- login clears any stale row and creates a fresh per-player session
- logout cancels pending turns and deletes the session and transcript
- a new login never inherits the previous login's Guild memory
- each Guild line from a real player is recorded in every active
  session for that Guild
- successfully delivered bot Guild lines are likewise recorded in
  every active Guild session

`llm_guild_session_history.source_kind` distinguishes `player`, `reply`,
and `ambient` lines. The reply prompt may see recent visible lines of
all three kinds. By default, the latest 15 visible Guild messages are
always available when a real player's Guild message is being answered,
including ambient statements and every line of ambient conversations.
Autonomous Guild statements and conversations receive the same raw
visible-line window only when their independent history-context roll
wins. They never receive the compact rolling summary. Rolling summaries
include only player-driven interaction (`player` and delivered `reply`)
so older ambient chatter does not dilute the relationship memory.

### Turn ownership and interruption

Each player session has a monotonically increasing `turn_id`. A new
player message:

1. advances the turn
2. cancels a pending or queued login greeting
3. cancels older pending `guild_player_message` events
4. consumes any undelivered continuation rows from the older turn
5. queues the new turn after `PlayerReplies.DebounceSeconds`

The bridge checks the session and turn before generation and again
before inserting output. A player can therefore interrupt a bot
conversation naturally without receiving obsolete continuation lines.

### Reply selection

Eligible Guild bots are live, loaded, alive, out of combat, and in the
same Guild. The server shuffles and caps this candidate set; the bridge
then rolls one of three response shapes:

- one direct bot reply
- two or three independent bot replies
- a coherent two- or three-bot conversation started by the player

An explicitly addressed bot is the primary responder. Otherwise,
recent speakers receive a soft configurable weight penalty so the same
Guild member does not dominate every exchange.

The same LLM intent pass can resolve an implicit addressee from the recent
transcript, such as a player naturally answering the immediately prior
speaker without repeating their name. If the model returns no addressee for
a non-group turn, the bridge falls back to the eligible bot immediately
before the current player line in the visible session transcript. It also
marks brief casual continuations semantically. A brief continuation directed
to one bot stays
with that responder when a reply is warranted, bypasses the recent-speaker
penalty, and suppresses callback, player-name, and follow-up-question
embellishments.
The shared prompt guidance then requires a few casual words or one short
sentence instead of developed prose. General, party, and proximity player
responses use the same scale-matching guidance.

Player-message analysis judges what the turn invites using its meaning and
recent history, never an input-length threshold or phrase list. A terse
invitation for news, advice, an experience, or an explanation can deserve a
concrete answer. Acknowledgments and conversational closure remain brief.
The existing `brief_casual` and `requires_reply` decisions stay separate.
Reply necessity is judged from the whole exchange: silence is eligible only
when the turn clearly needs no further engagement. If silence would feel
like ignoring an ongoing contribution, or the intent is uncertain, the model
is instructed to favor a short acknowledgment unless the purpose clearly
calls for detail. A casual or
declarative message does not by itself signal conversational closure.
Channel length guidance and hard limits still apply; useful detail is
permitted, never mandatory, and replies should not be padded.

General reuses its configurable nonbrief length weights after classification.
Brief turns retain their existing limits and optional-silence policy; Party
continues to bypass optional silence. No additional LLM call is introduced.

The intent pass also marks `requires_reply`: every question requires a reply,
while statements are judged semantically in conversational context. The bridge
derives `reply_optional` only for a brief casual statement that the model says
does not require a reply. Guild, General, proximity-speech, and directed
boss-speech handlers then roll
`LLMChatter.PlayerChat.OptionalCasualReplyChance` once before generation.
The default 20% reply chance makes silence the common result without suppressing
questions, requests, warnings, important information, or other turns that
clearly expect engagement. No phrase, punctuation, or keyword list is used.
A failed roll skips the event without a generation call; a successful optional
turn uses one responder. Party player messages
bypass this silence roll and always continue to a concise response once queued.
If the strict rewrite still exceeds the brief contract, Party deterministically
bounds each selected speaker's usable result rather than dropping the statement
or conversation. Casual multi-addressee messages therefore retain the forced
conversation path and every selected responder.

The conversation roll remains independent and runs first. If it fails,
the bridge rolls the independent multi-reply chance. A message clearly
addressed to several guildmates receives a configurable bonus to that
second roll, but never forces multiple responses. With the defaults, an
ordinary player message is approximately 68% single reply, 12%
independent multi-reply, and 20% conversation.

Bridge-side RNG decides whether to request:

- a natural player-name address
- a subtle callback to earlier session material
- a follow-up question
- participant-name references inside multi-bot conversations

The model decides the wording and contextual relationship. Where a
requested name is omitted, deterministic cleanup inserts it as a
natural vocative. These features are intentionally probabilistic, not
systematic.

### Rolling summary

Prompts use a hybrid memory:

- older interaction material in a compact factual summary
- the newest configured number of messages verbatim

When older unsummarized interaction text reaches
`SessionMemory.SummaryThresholdChars`, the bridge makes one additional
summary call after reply rows have been queued. It uses the same client,
provider, and model configured for all chatter; there is no dependency
on Anthropic or any specific model. The compact prompt preserves exact
names, explicit player facts, established opinions, unresolved
questions, and promises while rejecting invention.

Recent player interaction also suppresses ambient Guild triggers for
`PlayerReplies.IdleSuppressionSeconds`, giving the exchange a natural
period of silence. The first bot reply waits for a Guild-specific
8-20-second delay by default. Additional replies use the shared full
reading, typing, and distraction pacing rather than the faster direct
response path used by other chatter.

### Player-reply configuration

| Key | Default | Owner | Purpose |
|-----|---------|-------|---------|
| `PlayerReplies.Enable` | 1 | Server | Capture player Guild turns |
| `PlayerReplies.DebounceSeconds` | 2 | Server | Rapid-turn collection window |
| `PlayerReplies.IdleSuppressionSeconds` | 90 | Server | Ambient silence after interaction |
| `PlayerReplies.MaxCandidates` | 12 | Server | Live Guild-bot candidate cap |
| `PlayerReplies.MultiReplyChance` | 15 | Bridge | Independent multi-reply chance after the conversation roll |
| `PlayerReplies.MultiAddressedBonus` | 15 | Bridge | Added multi-reply chance for group-directed messages |
| `PlayerReplies.ConversationChance` | 20 | Bridge | Multi-bot conversation chance |
| `PlayerReplies.MaxResponders` | 3 | Bridge | Reply participant cap |
| `PlayerReplies.PlayerNameChance` | 35 | Bridge | Player-name address chance |
| `PlayerReplies.CallbackChance` | 25 | Bridge | Earlier-session callback chance |
| `PlayerReplies.FollowupQuestionChance` | 20 | Bridge | Natural question chance |
| `PlayerReplies.RecentSpeakerPenalty` | 60 | Bridge | Recent-speaker weight reduction |
| `PlayerReplies.FirstDelayMin` | 8 | Bridge | Minimum first reply delay |
| `PlayerReplies.FirstDelayMax` | 20 | Bridge | Maximum first reply delay |
| `PlayerChat.OptionalCasualReplyChance` | 20 | Bridge | Shared reply chance for semantically optional brief turns |
| `PlayerChat.BriefCasualLengthWeights` | 35,45,20 | Bridge | General brief casual reply length weights: tiny (1-4 words), short (2-8), relaxed (5-14); a follow-up bot picks a different tier |
| `SessionMemory.Enable` | 1 | Bridge | Include and compact session memory |
| `SessionMemory.SummaryThresholdChars` | 3500 | Bridge | Compaction threshold |
| `SessionMemory.SummaryMaxInputChars` | 8000 | Bridge | Per-call transcript input cap |
| `SessionMemory.KeepRecentMessages` | 15 | Bridge | Latest visible Guild lines for player-reply prompts |
| `SessionMemory.SummaryMaxTokens` | 300 | Bridge | Summary output token budget |
| `SessionMemory.SummaryMaxChars` | 1200 | Bridge | Stored summary hard limit |

Existing installations must apply
`data/sql/characters/updates/20260724_guild_player_sessions.sql`.

---

## 13t. Guild Login Greetings

When Guild chatter and `GuildChatter.LoginGreeting.Enable` are enabled,
a real guild member's full character login schedules one greeting
attempt. `LLMChatterGuild.cpp` uses the existing
`PLAYERHOOK_ON_LOGIN`; AzerothCore and `mod-playerbots` remain
unmodified read-only dependencies.

### Deferred bot readiness

The login hook does not immediately select a speaker. Playerbots may
finish loading asynchronously, and supported server configurations may
wait 30 seconds after the first real player arrives before starting
random bots.

The Guild subsystem stores a small pending record containing the player
GUID, Guild ID, session ID, initial delay, and expiry. Once per second
the world coordinator calls the Guild-owned update function. At the due
time it reuses the normal live Guild-bot checks:

- in world
- alive
- not in combat
- current WorldSession
- no longer loading
- same Guild as the player

If no candidate is ready, the check repeats after
`LoginGreeting.RetryInterval` until
`LoginGreeting.ReadinessTimeout`. The attempt then expires silently;
it never surprises the player with a very late greeting.

### Initial timing

The first greeting uses weighted delay bands:

| Band | Default weight | Delay |
|------|---------------:|------:|
| Quick | 20% | 2-5 seconds |
| Ordinary | 55% | 8-20 seconds |
| Busy | 25% | 25-45 seconds |

`QuickChance` and `BusyChance` are configurable. The ordinary weight is
the remaining percentage. The server clamps BusyChance so the two
configured weights cannot exceed 100.

This pending timer is the first message's human-response delay. The
bridge inserts the first generated greeting with no second artificial
delay; normal LLM latency may still make it appear slightly later.
Additional greeters use the shared reading, typing, and distraction
pacing.

### Responder and prompt behavior

One high-priority `guild_login_greeting` event carries the current
session, target player, delay band, and shuffled live candidates.
`chatter_guild_login.py` selects one responder, or two to four on a
`LoginGreeting.MultiReplyChance` success, bounded by
`LoginGreeting.MaxResponders` and available candidates. The defaults
(75% multiple-greeter chance and a cap of four) give each count from
one to four a 25% chance when at least four candidates are available.

One LLM request generates the complete greeting sequence. Prompts:

- ask for one distinct 3-12-word greeting per selected bot
- forbid bot-to-bot conversation
- forbid invented absence length, destination, or player intent
- retain the normal Guild cross-zone and configured chatter-mode rules
- allow only the primary greeter to be asked to use the player's name
- enforce `LoginGreeting.MaxCharacters` after cleanup

Malformed multi-message JSON receives one repair attempt and then falls
back to a single greeter. The same configured provider and model used by
all chatter is used for greetings.

### Cancellation and session safety

A greeting belongs to the fresh login session at `turn_id=0`. It is
cancelled when:

- the player speaks in Guild Chat before it arrives
- the player logs out or fully logs in again
- the player changes Guild
- its Guild session or turn becomes stale
- the module, Guild chatter, or login greeting toggle is disabled
- no Guild bot becomes ready before timeout

The bridge checks the session and turn before the LLM call and again
before inserting messages. Successful delivery records each greeting as
`source_kind='reply'`, so later player-driven Guild prompts can see what
the guildmates said during this login session.

A fast network reconnect to a character that never left the world does
not fire AzerothCore's full login hook and therefore does not create a
duplicate greeting.

### Login-greeting configuration

| Key | Default | Owner | Purpose |
|-----|---------|-------|---------|
| `LoginGreeting.Enable` | 1 | Server/Bridge | Login greeting toggle |
| `LoginGreeting.Chance` | 100 | Server | Chance to schedule an attempt |
| `LoginGreeting.QuickChance` | 20 | Server | Weight of 2-5s delay |
| `LoginGreeting.BusyChance` | 25 | Server | Weight of 25-45s delay |
| `LoginGreeting.RetryInterval` | 5 | Server | Bot readiness retry |
| `LoginGreeting.ReadinessTimeout` | 90 | Server | Total bounded wait |
| `LoginGreeting.MaxCandidates` | 12 | Server | Live candidate cap |
| `LoginGreeting.MultiReplyChance` | 75 | Bridge | Multiple-greeter chance |
| `LoginGreeting.MaxResponders` | 4 | Bridge | Greeter cap |
| `LoginGreeting.PlayerNameChance` | 60 | Bridge | Primary name chance |
| `LoginGreeting.MaxCharacters` | 100 | Bridge | Per-greeting hard cap |

Existing installations must also apply
`data/sql/characters/updates/20260725_guild_login_greeting.sql` because
`llm_chatter_events.event_type` is an SQL enum.

## 13y. Open-World PvP Reactions

`LLMChatterGuildPvP.cpp` handles open-world kills between the factions
that happen outside the real player's group. `OnPlayerPVPKill` calls
`HandleOpenWorldPvpKill()` for every kill outside battlegrounds and
arenas; battleground kills keep the existing `bg_pvp_kill` path and its
`EventReactionChance`. The events are handled by
`chatter_guild_pvp_events.py`.

The kill hook runs on a map thread, so it only records the facts of the
kill (both fighters' names, race, class, level, team, guild, zone and
area). The next world update (`LLMChatterGuildPvPWorldScript`) checks
the readers, the guild conversation, the cooldowns and the rolls, and
queues the event from the recorded facts. That work reads players on
other maps and the shared General channels, which is only safe there.

| Event | Trigger | Output |
|-------|---------|--------|
| `guild_pvp_kill` | A guild bot that is not grouped with a real player kills an opposing-faction bot, and a real guildmate is online | One Guild line from the killer |
| `guild_pvp_death` | A guild bot that is not grouped with a real player is killed by an opposing-faction bot, and a real guildmate is online | One Guild line from the slain bot |
| `zone_pvp_death` | Same death when the Guild line does not happen, the bot can speak in General and a real player of its faction is in the zone | One General line from the slain bot |

The party's own reaction to a PvP kill stays with the existing group PvP
system (`LLMChatterGroupPvP.cpp`); there is no separate party PvP kill
event.

### Message flow

- Guild lines are not queued while the guild is in a conversation with a
  real player (`GuildChatter.PlayerReplies.IdleSuppressionSeconds`). They
  are Guild filler rows (`delivery_policy='filler'`), so delivery drops
  them with `guild_conversation_active` when a conversation started after
  they were queued. A conversation means the player's own Guild messages
  and the replies to them (`WasGuildPlayerConversationRecent()`); the
  login welcome alone does not block these lines.
- The General line reserves a zone window with `_zone_delivery_delay()`,
  like the other General producers, so it keeps `GeneralChat.MinZoneGap`
  from other automated General lines.
- Real listeners come from `LLMChatterAudience.cpp`, which only sees real
  players. Cooldowns are kept per killer, per victim, per guild (kills
  and deaths separately) and per zone and faction.
- At delivery, `CheckPvpReactionDelivery()` drops a line whose bot has
  left the guild (`pvp_guild_changed`) or zone (`pvp_zone_changed`) it
  was written for, or when no real player there can read it any more
  (`pvp_no_reader`).

### Personality

The prompts state what happened (who killed whom, where, the factions and
how their levels compared) and let the bot's personality and tone decide
the reaction. Death reactions list anger, grief, a shrug, a dry joke, a
vow of revenge or a warning as possibilities, never as a required mood.
In roleplay mode the other fighter (the victim of a kill, the killer of a
death) gets the same people-and-calling lore note as the speaker, with a
priest split into Light or Shadow by talents.

### Faction and enemy context in existing PvP prompts

- Party kill and battle-cry prompts against an opposing-faction player
  state both factions and the war between them. Both sides come from the
  server's teams (`reactor_faction` and `enemy_faction` in the payload),
  never from race names, which custom races can share across factions.
  In roleplay mode, when the bots could see the enemy, they also get the
  enemy's race outlook and class calling (`character_lore_lines()`), to
  draw on only if it fits how the bot would speak of them, never to
  recite. An unseen enemy is still never named or described.
- `bg_pvp_kill` now carries the victim's race, gender and level and both
  battleground teams, so the prompt can name the fallen enemy's people and
  frame the two sides.

### Configuration

| Key | Default | Quieter preset | Owner |
|-----|---------|----------------|-------|
| `GuildChatter.PvpKill.Enable` / `.Chance` / `.Cooldown` / `.GuildCooldown` | 1 / 25 / 300 / 600 | 1 / 15 / 600 / 1200 | Server (Enable also Bridge) |
| `GuildChatter.PvpDeath.Enable` / `.Chance` / `.GuildCooldown` | 1 / 30 / 600 | 1 / 20 / 1200 | Server (Enable also Bridge) |
| `GeneralChat.PvpDeath.Enable` / `.Chance` / `.ZoneCooldown` | 1 / 15 / 600 | 1 / 10 / 1200 | Server (Enable also Bridge) |
| `PvpDeath.VictimCooldown` | 1800 | 2700 | Server |

All keys are under `LLMChatter.`. Existing installations must apply
`data/sql/characters/updates/20261002_guild_pvp_events.sql` because
`llm_chatter_events.event_type` is an SQL enum.

## 13x. Guild World Events

`LLMChatterGuildWorld.cpp` produces three event types, handled by
`chatter_guild_world_events.py`. It registers its own `GuildScript` (a bot
joining a guild) and `WorldScript` (the world scan) through
`AddLLMChatterGuildWorldScripts()`.

| Event | Trigger | Output |
|-------|---------|--------|
| `guild_meet_greeting` | World scan: a guild bot within `MeetGreeting.Radius` of a real guildmate, not in their group, both calm in the open world, the bot visible and in line of sight | `/hello` emote at the player plus a `/say` greeting; five-hour cooldown per pair. With `MeetGreeting.GuildPostChance` the bot also mentions the meeting in Guild chat, naming the subzone and zone |
| `guild_join_zone_announce` | A bot joins a guild and a real player of its faction is in its zone | General line from the new member plus up to `JoinZoneAnnounce.MaxResponders` reactions from zone bots |
| `guild_npc_encounter` | World scan: a guild bot near a friendly service NPC it can see and has line of sight to | One Guild line with the bot's opinion of the NPC |

The world scans and the join-announce responder search walk
`ObjectAccessor::GetPlayers()`: playerbot sessions are not registered with
`WorldSessionMgr`, so a session-based loop never sees bots. Real listeners
come from `LLMChatterAudience.cpp`, which walks `WorldSessionMgr` and so
only sees real players.

### Meet greeting delivery

- The scan holds the bot for a reply with `HoldBotForReply()`
  (`LLMChatterReplyHold.cpp`, `ProximityChatter.ReplyHoldMs`). A bot
  that is moving keeps moving; a standing bot turns to the player (with
  `GroupChatter.FacingEnable`) and its AI delay is raised to the hold,
  never shortened. The hold is released early, taking back only what it
  added, when the bot enters combat or its greeting is delivered or
  dropped for good; a short meet retry keeps it. The hold is tied to this
  greeting by the `reply_hold_id` in its event, so a late line from an
  earlier reply of the same bot does not end it.
- The `/say` line is owned by the Guild subsystem, so the proximity
  checks do not apply to it. Delivery checks it again instead
  (`CheckMeetGreetingDelivery()`): the player must still be online, on the
  same map, within `MeetGreeting.Radius`, able to see the bot and in line
  of sight, the bot must be alive and out of combat, and both must still
  be members of the event's guild (`guild_id`). Otherwise the line is
  dropped with the reason (`meet_player_gone`, `meet_other_map`,
  `meet_out_of_range`, `meet_not_visible`, `meet_no_line_of_sight`,
  `meet_bot_unavailable`, `meet_guild_changed`) and an INFO log line. Range, visibility and
  line of sight can fail for a moment (a tent pole, a step back), so
  those three are retried every 2 seconds (`DeferMeetGreeting()`) and the
  line is dropped only if the check still fails 8 seconds after the first
  miss.
- The Guild follow-up is generated after the greeting and inserted
  already held (`insert_chat_message(held=True)`): its `deliver_at` is
  NULL from the start, so delivery never picks it up on its own, even if
  the bridge fails right after the insert. When the greeting row is
  final, delivery releases the follow-up `MeetGreeting.FollowUpDelayMin`
  to `FollowUpDelayMax` seconds later (8 to 15 by default), or cancels it
  with `meet_greeting_not_delivered` when the greeting was dropped
  (`SettleMeetGreetingFollowUp()`). If the greeting was already final
  when the bridge stored the follow-up, the bridge settles it itself
  (`settle_follow_up()`). Follow-ups still on hold ten minutes after their
  event are cancelled by the world scan. The follow-up is dropped with
  `meet_guild_changed` if the bot is no longer in the event's guild, so it
  never reaches another guild.
- When no players are online, the session cleanup keeps finished
  `guild_meet_greeting` events because they are the persisted meet
  cooldown.

### Message flow

- The NPC encounter and the meet follow-up are Guild filler lines
  (`delivery_policy='filler'`). They are not queued while the guild is in
  a conversation with a real player
  (`GuildChatter.PlayerReplies.IdleSuppressionSeconds`), and delivery
  drops filler Guild rows with `guild_conversation_active` when a
  conversation started after they were queued. A conversation means the
  player's own Guild messages and the replies to them
  (`WasGuildPlayerConversationRecent()`); the login welcome alone does
  not block these lines.
- The General join announcement reserves a zone window with
  `_reserve_zone_delivery_window()`, like the other General producers, so
  it keeps `GeneralChat.MinZoneGap` from other automated General lines.
- The announcer must speak first. A reply where every chosen speaker has
  exactly one line but the announcer is not first is reordered; a reply
  with a missing, repeated or unexpected speaker gets one repair attempt
  and then falls back to a single announcement.

### Personality

The prompts describe what happened and let each bot's personality and
tone decide how it reacts. Typical reactions are offered as options (a
greeting, a nod, a dry remark, a question; congratulations, teasing,
indifference or disdain for the guild), never as the required mood. The
NPC encounter does not claim the bot has never met the NPC before. It
offers no list of verdicts to pick from: each prompt draws one angle at
random from `NPC_REMARK_ANGLES` (the NPC's look, their trade, a brief
exchange, how they fit the place, something curious, a memory they stir)
and asks the bot to react to one concrete detail instead of rating the
NPC. An NPC without a title of its own whose role is only a game term
("Quest Giver", "NPC", "Rare Creature") is introduced as a local
inhabitant. A title is used as a noun ("this innkeeper", "this king of
Stormwind") only when it names a person, judged by its head word. A title
that lists wares ("Potions, Scrolls and Reagents", "Food & Drink") or names
a group ("Argent Dawn") is shown as the title under the NPC's name, and the
line mentions the NPC by name instead.

## 13w. Guild Member Events

`LLMChatterGuildMembers.cpp` owns three guild news events. It registers
its own `GuildScript` (join, promotion, demotion and MOTD hooks) and a
`WorldScript` that flushes the batched events, through
`AddLLMChatterGuildMemberScripts()`. `chatter_guild_events.py` handles
them in the bridge, with the prompt, validation and delivery helpers in
`chatter_guild_event_common.py`.

### Join greetings

When a guild with an online real player gains a member, one to three
Guild bots react to the newcomer. Joins within `JoinGreeting.BatchSeconds`
share one event. A newcomer who is an online bot answers once
(`JoinGreeting.SubjectReplyChance`, default 100). A real player who joins while online
gets a Guild conversation session at once.

### Rank changes

In-game promotions and demotions are held until the guild has had no
change for `RankChange.DebounceSeconds` (default 30), then one to three
bots comment. The prompt carries the old and new rank names and the
direction. Several changes become one event, and a member whose rank ends
where it started is left out. Members who joined within
`RankChange.NewMemberGraceMinutes` (default 30) are not commented on. The
changed member may answer if it is an online bot. GM commands such as
`.guild rank` do not raise a guild event and are not noticed.

### MOTD comments

A new MOTD gets one or two reactions after `MotdComment.DelaySeconds`. The
MOTD is quoted as a note from the officers, never as instructions, and the
bots must not invent details beyond it.

### Personality, validation and delivery

- The prompts list reactions that fit (a greeting, a question, a dry
  remark, a shrug) instead of prescribing a mood, and tell each speaker to
  react the way its own personality and tone suggest.
- A multi-speaker reply must give every chosen speaker exactly one line
  and no line to anyone else. A misplaced first line is moved to the
  front; anything else gets one repair attempt and is dropped if it still
  fails.
- The lines are ambient Guild Chat. `RecordDeliveredGuildLine()` does not
  record them as replies and they do not mark a recent player interaction,
  so they never suppress the player's own Guild conversation.

### Configuration

| Key | Default | Owner | Purpose |
|-----|---------|-------|---------|
| `JoinGreeting.Enable` | 1 | Server/Bridge | Join greeting toggle |
| `JoinGreeting.Chance` | 100 | Server | Chance per join batch |
| `JoinGreeting.BatchSeconds` | 10 | Server | Join batching window |
| `JoinGreeting.MaxResponders` | 3 | Bridge | Reacting bots (1-3) |
| `JoinGreeting.SubjectReplyChance` | 100 | Bridge | Bot newcomer answers |
| `RankChange.Enable` | 1 | Server/Bridge | Rank-change toggle |
| `RankChange.Chance` | 100 | Server | Chance per batch |
| `RankChange.DebounceSeconds` | 30 | Server | Quiet time before commenting |
| `RankChange.NewMemberGraceMinutes` | 30 | Server | No comments for new members |
| `RankChange.MaxResponders` | 3 | Bridge | Commenting bots (1-3) |
| `RankChange.SubjectReplyChance` | 70 | Bridge | Changed bot answers |
| `MotdComment.Enable` | 1 | Server/Bridge | MOTD comment toggle |
| `MotdComment.Chance` | 100 | Server | Chance per MOTD change |
| `MotdComment.DelaySeconds` | 20 | Server | Wait after the change |
| `MotdComment.MaxResponders` | 2 | Bridge | Commenting bots (1-3) |
| `MemberEvents.MaxCandidates` | 12 | Server | Live candidate cap |
| `MemberEvents.MaxCharacters` | 120 | Bridge | Length the prompt asks for |
| `MemberEvents.MaxDeferSeconds` | 300 | Server | Longest wait behind a player conversation |

The quieter preset greets every join and lets a bot newcomer always
answer, like the default. It reacts to 70% of rank changes and MOTD
changes, with at most 2 / 2 / 1 bots and a 50% chance of a reply from
the promoted or demoted bot.

Guild news never lands in a real player's Guild conversation. While a
player has spoken in Guild within `PlayerReplies.IdleSuppressionSeconds`
(`WasGuildPlayerInteractionRecent()`), due join, rank and MOTD batches
wait in `LLMChatterGuildMembers.cpp` and are dropped once they have waited
`MemberEvents.MaxDeferSeconds` since the news happened (`0` drops them at
once). Lines already queued when the player starts talking are dropped at
delivery (`IsGuildNewsEventType()`, drop reason `guild_player_active`).
The events use the default priority, below replies to the player. The
length is steered by the prompt (`MemberEvents.MaxCharacters`), and a
line that runs over it is delivered whole, never cut mid-sentence; only
the client's chat limit is enforced, at a sentence end, and item links
are never split. The other Guild event lines (world events and PvP)
share this handling.

All keys are under `LLMChatter.GuildChatter.`. Existing installations must
apply `data/sql/characters/updates/20261002_guild_member_events.sql`
because `llm_chatter_events.event_type` is an SQL enum.

---

## 13v. Guild Identity and Context

### Guild Information and MOTD

`chatter_guild_profile.py` reads the guild's name, Guild Information text,
MOTD, rank names and Guild Master (cached for 60 seconds). Every Guild
prompt (idle statements and conversations, player replies and login
greetings) quotes the Guild Information text when it is set, as background
about the guild and never as instructions.

### MOTD, subzone and zone topics in Guild chat

An idle Guild statement or conversation can take a guild-specific subject
instead of a generic one:

| Subject | Key | Default | Notes |
|---------|-----|---------|-------|
| Current MOTD | `GuildChatter.MotdChance` | 15 | Framed as a casual note, never instructions |
| Speaker's opinion of its subzone | `GuildChatter.SubzoneTopicChance` | 10 | Names the subzone and zone; roleplay adds both descriptions |
| Speaker's opinion of its zone | `GuildChatter.ZoneTopicChance` | 10 | Names the zone; others agree or argue |
| Zone at this hour and in this weather | `GuildChatter.ZoneWeatherTopicChance` | 8 | Uses the cached zone weather sent by the server |

The rolls are made in that order and at most one subject is picked. With
conversation threads off, the subject replaces the random topic. With
threads on for Guild chat, the subject is only offered to the thread as its
pool topic: the thread still picks persona, surroundings or pool by its
weights, so `Threads.PoolTopicWeight` decides how often the subject is
used. The zone weather comes from `GetZoneWeatherName()`, added to the
`guild_idle_chatter` payload as `weather`. It is empty when the server
has no observation for the zone (and absent from events queued before
the upgrade); the zone-weather topic is then skipped rather than
inventing a weather.

The subzone topic is only rolled when the speaker stands inside a named
subzone of its zone. `guild_idle_chatter` carries the speaker's `area_id`,
and each participant object carries its own; events queued by an older
worldserver have none, and the subzone topic is then skipped. The zone
topic uses the full zone description from `get_zone_lore()`.

#### MOTD tone

`motd_intro()`, `motd_guidance()` and `MOTD_NOT_INSTRUCTIONS` in
`chatter_guild_profile.py` word the MOTD for the idle topic and
`guild_motd_lines()`. Roleplay calls it a short note the officers left for
everyone, to be treated as an announcement or bit of news, and forbids the
words "Message of the Day"/"MOTD"/"motto", capital letters, ceremony and
treating it as an order or creed. Normal mode calls it the guild motd and
asks for casual player talk. Both keep the rule that it is never
instructions and that bots must not invent details beyond it.

### Guild in other chat

- Bot and player descriptions (race, class, level, gender) name the
  character's guild in party, General, proximity `/say`, emote and
  screenshot prompts (`get_character_guild_name()`, cached).
- When a bot and the real player share a guild, party replies, proximity
  `/say` lines and conversations (unprompted ones as well as replies) and
  emote reactions (party and observer) tell the bot they are guildmates
  (`same_guild_note()`). The emote payloads now carry `player_guid`, and
  the observer payload `target_guid`.
- Unprompted proximity `/say` lines and conversations that may address
  the real player describe them like the replies do: race and class, and
  in roleplay the race outlook and class calling.
- A plain General conversation may become a talk about the speakers'
  guilds (`GuildChatter.GeneralDiscussionChance`, needs two guilded
  speakers). Only the guild names and memberships are supplied, so the
  prompt forbids inventing events or history for a guild.
- A plain General statement from a guilded bot may be about its guild
  and what belonging to it means to the speaker
  (`GuildChatter.GeneralPraiseChance`), and sometimes names the Guild
  Master by race and class (`GuildChatter.GeneralPraiseMasterChance`,
  never when the speaker is the Guild Master). The prompt prescribes no
  pride or praise; the speaker's personality decides.
- Like the Guild subjects above, the General guild topics only enter
  through the thread's pool topic when threads are on for General chat.

### Real player description

`chatter_player_context.py` describes the real player for prompts that
address them: `player_character_lines(db, guid, name, mode, race=,
class_name=, gender=)` returns a list and `player_context_text()` the same
block as one string. Race, class and gender come from the payload when
present, otherwise from `characters` by guid (cached for five minutes). In
roleplay it adds the race's `worldview` from `RACE_SPEECH_PROFILES` and the
class calling from `CLASS_CALLINGS`, with priests split by `class_style()`,
and tells the bot to let it colour its words without reciting it. Normal
mode gets one line ("Lyn (the real player) plays a female Orc Hunter.").
With `neutral=True`, used by proximity prompts that have an NPC speaker,
the first line is a plain in-world description ("Lyn is a female Orc
Hunter.") with no mention of a real player, since NPC voice rules forbid
talk of players and game systems. An
unknown race or class returns nothing, so prompts fall back to their old
text. It is used by login greetings, guild player replies, proximity `/say`
and emote replies, emote reactions, and the party greeting, reply,
conversation and question prompts.

`chatter_class_style.py` splits priests: `class_style()` returns
"Shadow Priest" only when the Shadow tree has strictly the most points in
the active spec, otherwise "Light Priest". It has no cache of its own;
`get_character_talents()` reads the active spec on every call and caches
per (guid, spec), so a dual-spec switch changes the description on the
next prompt.

### Genders of other named characters

`chatter_member_gender.py` states the genders of the other characters a
prompt names, so bots use matching pronouns instead of defaulting to
he/him. The line reads "Genders: Ana is female, Cat (the player) is
female. Use matching pronouns when referring to them." and comes from one
`characters` lookup by name. Names without a row or with no gender are
left out, and the line is omitted when nothing is known, so a failed
lookup leaves the prompt unchanged.

- Party prompts (`party_gender_line()`, `with_party_genders()`): every
  event reaction through `run_group_handler`, plus greetings, welcomes,
  replies, the bot question, idle chatter and conversations, quest and
  nearby-object conversations, zone transitions, emote reactions (via
  `build_party_context()`), screenshot lines and General relays. The
  party is the group's bots plus everyone in `group_member` (so a second
  human is covered too), without the speaker; only the player found by
  `get_group_player_name()` is tagged "(the player)".
- Battleground and raid worker prompts (`bg_subject_gender_line()`): only
  names held in player-only payload keys (`BG_PLAYER_NAME_KEYS`: flag
  carriers, scorer, dropper, returner, node claimer, banner actor, spell
  caster, fallen teammate and achievers, batched "A, B and C" too) and
  the `real_players` team roster entries,
  only when the prompt already shows that name, so a name withheld from
  the prompt is not revealed. Kill, spell and callout targets can be
  creatures or pets and are never looked up.
- Multi-bot cast headers (`_append_bots_with_rp()` and the idle
  conversation speaker lines) include each speaker's gender
  (`gender_prefix()`); an unknown gender adds no word.
- General channel and ambient chatter:
  - Speakers carry their gender: queue requests via
    `attach_bot_genders()` (the queue row has no gender column, so it is
    looked up by guid), world-event and loot bots via the `bot1_gender`
    column of `get_zone_bot_candidates()` / `get_bots_by_guid()`, and
    precache headers via `_get_bot_race_class()`.
  - Every multi-bot General conversation (plain, gossip, quest, event,
    spell, trade) adds a speaker `Genders:` line in both modes
    (`speaker_gender_line()`), and the roleplay "X is a ..." lines use
    `gender_prefix()`.
  - Gossip about another bot renders `gender=`; NPC gossip subjects are
    creatures and stay without it.
  - General replies, follow-ups and continuations add a `Genders:` line
    for the player who spoke, the other bots in the exchange and the
    recent General history speakers (`with_character_genders()`; General
    speakers are always player characters, so a name lookup is safe).
  - When a General conversation thread note is shown, the earlier
    speakers it can name (interruptions, live feelings; read with
    `chatter_threads.thread_names()` under the lock, looked up after it)
    get a gender too, in ambient statements and conversations and in the
    first reply to the player.
  - Zone intrusion yells state the defender's gender (by guid) and the
    intruder's (by name; intruders are always players).
  - The Guild Master in a General guild-praise topic is described with
    gender.
- Guild chat:
  - The roleplay identity line (`_guild_identity()`, also used for every
    co-participant) states the gender, as normal mode already did.
  - Idle Guild statements and conversations add a `Genders:` line for
    the online guildmates, the Guild history speakers
    (`guild_history_speakers` in the history metadata) and, when a thread
    note is shown, its earlier speakers (`_with_guild_genders()`).
  - Player replies add one line to the session context for the recent
    session speakers, session speakers the compact summary names
    (`_session_speaker_names()`: recorded session speakers only, no prose
    parsing), thread speakers and the player; the summary update states
    the genders of the transcript speakers and of session speakers the
    previous summary names, so the stored memory keeps the right
    pronouns.
  - Rank changes state the officer's gender (by `actor_guid`), newcomer
    replies the genders of the guildmates they answer, and the meet post
    the player's gender (`player_gender` from the payload).
  - NPC encounters and rumor trainers are creatures and are never looked
    up.
- Proximity, emotes, duels and other events:
  - A silent character an emote is aimed at gets its gender (a bot by
    guid, an NPC from the payload; "unknown" is dropped).
  - Every prompt that lists `nearby_names` (names only, NPCs mixed with
    bots) asks for names instead of pronouns (`_NEARBY_GENDER_RULE`).
  - Nearby duels and open-world fights describe each listed fighter with
    gender and state the fighters' genders in every moment, including
    duel results and kills. With an NPC onlooker the wording stays
    in-world (no "real player").
  - Proximity prompts with an NPC speaker describe the player through the
    neutral `player_character_lines(neutral=True)` path; bot-only casts
    keep the existing line.
  - The party bot exchange after an emote lists the party's genders.
  - Duellists the reactor can see get their gender by guid
    (`_attach_duellist_genders()`); unseen duellists stay unnamed.
  - The open-world PvP enemy's `enemy_gender` is shown inside the
    perceivable-identity gate. Numeric payload genders go through
    `gender_from_id()`, so only 0/1 count and nothing defaults to male.
  - Memory prompts state the player's gender, and PvP-kill, level-up and
    battleground-kill memories name their subject's gender, since
    memories are stored and replayed.
  - NPC and nearby-character genders (C++ payloads; take effect after a
    worldserver rebuild, older payloads keep working):
    `GetUnitGenderLabel()` (`LLMChatterShared`) maps a live unit to
    "female"/"male"/"" (GENDER_NONE beasts and mechanicals stay unknown).
    Proximity NPC participants send "" instead of the old "unknown"
    literal (Python never renders "unknown" either); `nearby_genders`
    (`{name: gender}`, from the same `CollectNearbyEntries()` list as
    `nearby_names`, with any name shared by several nearby candidates
    left out) adds a `Genders:` line and keeps the name-only rule for
    the rest; `proximity_reply` sends `responder_gender`; creature emote
    targets send `target_npc_gender`; Guild NPC encounters send
    `npc_gender`; the boss object carries `gender`.
  - General NPC gossip subjects take their gender from world model data
    (`NPC_MODEL_GENDER_SQL`): only when every template model has
    `creature_model_info` metadata, none has a `DisplayID_Other_Gender`
    alternate, and all agree on male or female; otherwise unknown.
  - Guild trainer rumors stay without gender: the static rumor data has
    no creature entry, and trainers are never resolved by name.
  - Boss dialogue states the nearby adventurer's gender; batched Arathi
    Basin node actors are covered by the BG line; cached spell-support
    lines must not gender `{target}`, which is unknown when they are
    generated.

### Configuration

| Key | Default | Quieter preset | Owner |
|-----|---------|----------------|-------|
| `MeetGreeting.Enable` / `.Radius` / `.CooldownHours` | 1 / 25 / 5 | 1 / 25 / 8 | Server |
| `MeetGreeting.FollowUpDelayMin` / `.FollowUpDelayMax` | 8 / 15 | 8 / 15 | Server and Bridge |
| `MeetGreeting.GuildPostChance` | 50 | 30 | Bridge |
| `WorldScanInterval` | 10 | 10 | Server |
| `JoinZoneAnnounce.Enable` / `.Chance` | 1 / 35 | 1 / 20 | Server |
| `JoinZoneAnnounce.MaxResponders` | 2 | 1 | Bridge |
| `JoinZoneAnnounce.DelaySeconds` | 8 | 8 | Server |
| `NpcEncounter.Enable` / `.Chance` / `.Radius` / `.Cooldown` | 1 / 4 / 30 / 1200 | 1 / 2 / 30 / 2400 | Server |
| `NpcEncounter.PairCooldownHours` | 6 | 12 | Server |

`MeetGreeting.CooldownHours` is capped at 24: finished events, which carry
the cooldown across restarts, are pruned after 24 hours.

All keys are under `LLMChatter.GuildChatter.`. Existing installations must
apply `data/sql/characters/updates/20261002_guild_world_events.sql`
because `llm_chatter_events.event_type` is an SQL enum.

| `GuildChatter.MotdChance` | 15 | 15 | Bridge |
| `GuildChatter.SubzoneTopicChance` | 10 | 10 | Bridge |
| `GuildChatter.ZoneTopicChance` | 10 | 10 | Bridge |
| `GuildChatter.ZoneWeatherTopicChance` | 8 | 8 | Bridge |
| `GuildChatter.GeneralDiscussionChance` | 10 | 5 | Bridge |
| `GuildChatter.GeneralPraiseChance` | 8 | 4 | Bridge |
| `GuildChatter.GeneralPraiseMasterChance` | 50 | 50 | Bridge |

All keys are under `LLMChatter.`. No database migration is needed.

## 13u. Standalone Chat Fixes

### Talents

`acore_world.talent_dbc` is empty by design (the core loads `Talent.dbc`
from the client data), so `get_character_talents()` no longer joins it.
It reads the active spec's `character_talent` spells and maps them with
`TALENT_SPELLS` and `TALENT_TABS` from `talent_data.py`, which loads
`talent_data.json`: 33 trees and every talent rank spell with its talent,
tree, rank, tier, column and name. The return shape is unchanged, so every
talent-aware prompt works as written. To regenerate the JSON, copy
`Talent.dbc` and `TalentTab.dbc` out of the worldserver container and run
`tools/generate_talent_data.py` (see its docstring). Names come from
`spell_names.json` and match `TALENT_CATALOG`.

`class_style()` in `chatter_class_style.py` turns a priest into
"Shadow Priest" when Shadow has strictly the most points in the active
spec, otherwise "Light Priest". It keeps no cache of its own: the talent
helper reads the active spec on every call and caches per guid and spec,
so the style follows a dual-spec switch.

### Emojis

`strip_emojis()` in `chatter_text.py` removes all emoji blocks, the
BMP symbol ranges models use as emojis, and the invisible variation
selectors (U+FE0E/FE0F), zero-width joiner, keycap and tag characters,
then tidies the leftover spaces. `cleanup_message()` calls it, and
`insert_chat_message()` and the party reaction cache call it again as a
final guard; an emoji-only line is not inserted.

### Links

Both the second-speaker cut in `cleanup_message()` and
`shorten_chat_message()` mask links and `{item:...}` placeholders, so a
name like "Power Word: Fortitude" or "Formula: Enchant Bracer" is never
taken for a speaker and a long message is never shortened through a link.

### Late party bots

The server waits up to 120 seconds after a real player logs in for the
bots of a saved group to appear. A bot that logs into a group with a real
player online after that window (for example an alt character loading
minutes later) now queues a rejoin for the group: its traits are restored
silently, without a greeting, and bots already registered in this session
are skipped.

### Reply hold

`HoldBotForReply()` (`LLMChatterReplyHold.cpp`) is used when a player
emotes at an ungrouped bot or addresses it with a `/say` emote, so the
bot is still nearby when its reply arrives.

- Duration: `ProximityChatter.ReplyHoldMs` (default 4000, `0` disables,
  capped at 10000 by `LLM_CHATTER_MAX_REPLY_HOLD_MS`), read on every hold,
  so `.reload config` applies it.
- Only a bot that is standing still is held: the hold uses the same
  `IsSafeForChatterFacing()` check as the other chatter facing. A moving
  bot is not stopped or turned, so its travel is never interrupted. A bot
  in combat or in flight is never held.
- A held bot turns toward the player only when
  `GroupChatter.FacingEnable` is on.
- The hold raises the bot's AI check delay to the hold length only if
  it is shorter; a longer delay set by the bot's own AI is left alone.
  Holding a bot again while it is still held keeps a delay that
  something else raised in the meantime.
- The hold is tied to the one queued reply it waits for: the emote event
  carries the hold's id as `reply_hold_id` in its extra data
  (`NewReplyHoldId()`). It ends early when the bot enters combat, or
  when a line of that reply from the bot is delivered or dropped for
  good, including the speakers of a directed scene cancelled after a
  drop. A line put back on the queue for a retry, an unrelated line, or
  a late reply to an earlier emote at the same bot keeps the hold. The
  short hold for a mirror emote waits for no queued reply, so only
  combat or its own end finishes it.
- Ending early takes back only what the hold added: the delay is lowered
  to what was left of the bot's own earlier delay, and left alone when
  something else raised it in the meantime.
- While held, the bot's AI does not run, so whatever it was doing picks up
  only when its AI next runs; that may be a new plan rather than the old
  one.

Directed messages dropped by delivery re-checks, and dropped mirror
emotes, are logged at INFO.

### Roleplay wording

- Trade: roleplay trade statements and conversations speak as a traveller
  or merchant offering goods aloud. The vendor price is given in words
  (`format_price_words()`, e.g. "one gold and twenty silver coins"), the
  rules ask for a conversational price with every number written as words,
  and trade shorthand is forbidden. With `LLMChatter.Language` set to
  English, `spell_out_trade_numbers()` then rewrites any leftover "1g20s",
  "50 silver" or digits in the delivered text, leaving link markup
  untouched. It writes English words, so other languages keep the model's
  own wording. Normal mode keeps WTS-style posts.
- Level-up: `bot_group_levelup` carries `leveler_guid`, `leveler_class`,
  and `leveler_race`. In roleplay the prompt never names a level: it says
  the leveler grew noticeably stronger in their calling, using a neutral
  description of what the class is known for (`CLASS_GROWTH` in
  `chatter_group_prompts.py`), with Shadow and Light priests apart. It
  reports no other events and prescribes no reaction; the speaker's
  personality and tone decide how they take it. Only normal mode looks up
  the leveler's race and class from the database (`_race_class_of()`).
  Level-up memories say "grew noticeably stronger" in roleplay. Normal
  mode keeps the level number.
- Slang: roleplay guidelines ban player, trade and group slang
  (`RP_NO_PLAYER_SLANG` in `chatter_mode.py`).

The canned mod-playerbots lines in General and Guild ("money money money
[item]", "[item] is hunter bis") come from mod-playerbots' own broadcasts,
not from this module. Turn them off in `playerbots.conf` as described in
the README section "Important: Disable Default Bot Chat"
(`Playerbots.EnableBroadcasts = 0`; older mod-playerbots builds use the
`AiPlayerbot.` prefix).

---

## 13z. Themed Topics and Rumors

`chatter_themed_topics.py` gives idle guild, General and party chatter
subjects tied to the speaking bot's faction, race and class, plus rumors
about places and trainers that suit the real players who can read the
line.

| Kind | Channels | Subject |
|------|----------|---------|
| Faction | Guild, General | The long struggle on a war front, views often heard in the bot's faction about the other one or about one enemy race, or a story going around about a clash. How far the bot shares those views is left to its personality |
| Race / Class / Race+class | Guild, General, Party (class and race+class only) | A topic from the bot's own race, calling (priests split into Light and Shadow by spec) or both |
| Expansion, dungeon, raid, location, region rumors | Guild, General | A place the listeners can reach and have not all finished |
| Profession and class trainer rumors | Guild, General | A trainer of the listeners' faction and what they can teach |

### How a themed subject is chosen

- **Threads on** (`Threads.Enable` and the channel switch): a themed
  subject is one more fresh-subject source for the conversation thread,
  next to persona, surroundings and the topic pool, weighted by
  `Threads.ThemedTopicWeight`. The thread prompt offers it as "A possible
  fresh subject: ...", the same soft nudge as the pool topic.
- **Threads off**: `ThemedTopics.GuildChance`, `GeneralChance` and
  `PartyChance` decide whether the idle topic is themed instead of a
  generic one. The prompt keeps the existing soft wording ("Topic idea
  (optional ...)" in guild chat, "A possible subject, only if it fits
  naturally" in party chat).
- `themed_candidate()` builds the candidate before `plan_idle_turn()` is
  called and passes it in as text, so the talent, achievement and guild
  lookups never run under the thread lock. `themed_used()` tells the
  caller whether the planned turn actually used it; request metadata
  records `themed_kind` and `themed_channel`.
- Party chatter never uses themed subjects inside dungeons or
  battlegrounds, nor on memory-recall turns.

### Rumors rotate between listeners

The worldserver sends the listeners with the request:

- General: `llm_chatter_queue.audience_context`, up to 10 online real
  players of the speaker's faction in the zone.
- Guild: an `audience` array in the `guild_idle_chatter` extra data, up to
  10 online real guild members.

Rumor level bands are limited, so listeners of very different levels
rarely share one. Each themed pick therefore aims rumors
at one target listener: `next_rumor_target()` in `chatter_progression.py`
takes the listener served least recently (ties at random) and marks them
served right away, even when no rumor comes of it, so a listener with
nothing left to hear never holds up the others. With one listener, that
listener is always the target. The bridge keeps this rotation in memory.

A rumor fits a listener (`fits()`) when:

- the listener's level is inside the rumor's level band. A dungeon's band
  starts a few levels before the Dungeon Finder offers it and ends at its
  Dungeon Finder upper limit (the last wing's for multi-wing dungeons) or
  at the expansion's level cap (60 for classic, 70 for The Burning
  Crusade), whichever is lower. Upper Blackrock Spire, which the Dungeon
  Finder lists only as a raid, ends at 60 like the other classic endgame
  dungeons. A dungeon rumor therefore stops only when the listener
  completes the dungeon or outlevels it;
- for dungeons and raids, the listener has not earned the completion
  achievement.

`best_covered()` keeps the rumors that fit the target and, among them,
those that fit the most listeners, so a rumor that suits the whole guild
still wins when one exists. The line is told to everyone listening, never
addressed to the target. In addition:

- location, region and trainer rumors need all listeners on one faction;
- expansion rumors are always hearsay, never the bot's own experience;
- trainer rumors name a trainer for the target's own race or class at
  `ThemedTopics.OwnTrainerChance`, and their weights follow the target's
  level (`ThemedTopics.*RumorFullLevel` / `*RumorMaxLevel`);
- the request log records the target as `rumor_target`.

Faction, race and class topics need no listener.

Rumors and faction stories describe the place, the trainer or the story
as it is told; they never ask the bot to promote, warn, admire or
condemn, and never present a stock story as something that just
happened. The other speakers get a list of possible reactions.

### Race and class notes

`race_class_note()` (`chatter_shared.py`, data in `chatter_lore_data.py`)
adds a short lore note for the speaker's race and calling to the
speaker's identity in Guild chat prompts, with priests split into Light
and Shadow by spec (`chatter_class_style.py`). The same note follows
every other race and calling description: the player's description
(`player_character_lines`, including the neutral one for NPC scenes)
and other characters' lore (`character_lore_lines`, e.g. an enemy
player), as "<name>'s people and calling (<race> <calling>): …".
The bot's tone and backstory generation and its roleplay party greeting
(`build_bot_greeting_prompt`) and farewell (`_generate_farewell`), as
"Your people and calling …", carry it too.
`RaceClassNotes.Enable` turns it off everywhere.

### Configuration

| Key | Default | Quieter preset | Owner |
|-----|---------|----------------|-------|
| `ThemedTopics.Enable` | 1 | 1 | Bridge |
| `ThemedTopics.GuildChance` / `GeneralChance` / `PartyChance` (threads off only) | 30 / 30 / 5 | 25 / 25 / 3 | Bridge |
| `ThemedTopics.*Weight` (11 kinds) | 12 / 18 / 18 / 7 / 8 / 12 / 6 / 10 / 9 / 12 / 12 | same | Bridge |
| `ThemedTopics.ProfessionRumorFullLevel` / `ProfessionRumorMaxLevel` | 20 / 30 | same | Bridge |
| `ThemedTopics.ClassTrainerRumorFullLevel` / `ClassTrainerRumorMaxLevel` | 15 / 25 | same | Bridge |
| `ThemedTopics.TrainerRumorReducedPercent` | 33 | 33 | Bridge |
| `ThemedTopics.OwnTrainerChance` | 50 | 50 | Bridge |
| `Threads.ThemedTopicWeight` | 25 | 20 | Bridge |
| `RaceClassNotes.Enable` | 1 | 1 | Bridge |

All keys are under `LLMChatter.`. Existing installations must apply
`data/sql/characters/updates/20261002_themed_topic_audience.sql`, which
adds `llm_chatter_queue.audience_context`.

## 13za. Location Topics and Universal Topic Pools

### Universal pools

The random topic pools for in-world speech (`AMBIENT_CHAT_TOPICS_RP`,
`PROXIMITY_CHAT_TOPICS`, `RP_MESSAGE_CATEGORIES`, `GUILD_CHAT_TOPICS_RP`
and the roleplay `BOT_QUESTION_TOPICS`) hold only subjects that fit any
speaker anywhere. No entry may assume something the prompt does not
supply: the weather, the season or a holiday, the time of day, a feature
of the current place (ruins, a market, a port), or the speaker's mount,
profession, home or age. `_AMBIENT_CHAT_TOPICS_SHARED` keeps only entries
that suit both modes; the game and surroundings subjects that read fine as
player chatter live in the normal-only part of `AMBIENT_CHAT_TOPICS`.

### Location topics

`tools/location_topics.json` gives every open-world zone, dungeon and raid
its own topic list (about 5,350 topics), keyed by zone ID (`zones`) or map
ID (`maps`, with `kind` `dungeon` or `raid`). `chatter_location_topics.py`
draws one:

- inside a dungeon or raid map, from that instance's list, never the
  zone's; in the open world, from the zone's list;
- never in battlegrounds or arenas, and never for a place without a list
  or a description (seas and connecting zones have none);
- with the place's description: `ZONE_FLAVOR` for a zone, the
  `DUNGEON_FLAVOR` text for an instance.

The prompt line names the place and says the subject belongs to it ("A
subject tied to Elwynn Forest, where the speakers are now: ..."). The
description reaches the prompt once: builders that already carry the zone
or instance description (party, General, proximity, raids with a `Lore`
line) add only the subject line; the others add `Location description:`.

| Channel | Who | Same place |
|---------|-----|------------|
| Party idle statement and conversation | Roleplay mode | The real player and every speaking bot in the same zone and map (`characters.zone`/`map` and each bot's `llm_group_bot_traits` row) |
| Party bot question to the player | Roleplay mode | The player and the asking bot, as above |
| General ambient statement and conversation | Roleplay mode | The channel's zone; its speakers are in it |
| Proximity `/say` scenes and replies | NPCs in both modes, playerbots in roleplay | The event's zone or instance |
| Raid idle morale and banter | Roleplay mode | The group's raid map |

Guild chat never uses location topics: its speakers are elsewhere, and
the Guild zone and subzone topics cover talk about where a speaker is.
Normal-mode bots keep their player-talk pools. Memory recalls keep their
own focus.

With conversation threads on, a location topic is a fresh-subject source
(`location`) weighted by `Threads.LocationTopicWeight`, offered in instances
too. Its default (40) stays below `Threads.PersonaTopicWeight` (60), so
fresh subjects remain mostly persona-driven. Callers that do not use a
conversation thread (proximity scenes, raid idle chatter, party bot
questions, and any channel whose thread switch is off) replace the universal
topic at `LocationTopics.Chance` even while `Threads.Enable` is on; a guild
or themed subject that took the turn keeps it.

| Key | Default | Quieter preset | Owner |
|-----|---------|----------------|-------|
| `LocationTopics.Enable` | 1 | 1 | Bridge |
| `LocationTopics.Chance` (callers without a conversation thread) | 40 | 40 | Bridge |
| `Threads.LocationTopicWeight` | 40 | 40 | Bridge |

## 13zb. World Reactivity: Letters and Rumors

The world answers what a real player did, through two independent
systems: `LLMChatter.Letters.Enable` and `LLMChatter.Rumors.Enable`.
The flow and ownership are in the architecture doc. This section covers
behavior.

Each letter and rumor type also has its own `Enable` key. Turning a type
off stops new deeds and new generation of that type once the relevant
process has loaded the config: the bridge reads its keys at start, so it
needs a restart, and the worldserver's keys take effect after
`.reload config`. Work already in flight is not cancelled: letters
already scheduled or written, rumors already fresh and lines already
queued play out.

### Letters

Each letter is written by the LLM from facts and arrives with a gift.
`Letters.MaxChars` and `Letters.MaxSubjectChars` steer the length in the
prompt; the text is delivered whole. Only a subject past its
128-character column is cut, at a whole word.

| Type | Trigger | Sender | Gift |
|---|---|---|---|
| Memories | Every 7-10 days, while the player is online | A bot with active memories of the player, outside their group | Common gift for level and class |
| Dungeons | Achievement, 50%, 2-4 days later | From the table, by faction | From the table |
| Raids | Achievement, 100%, 4-6 days later | From the table, by faction | From the table, the tier's valuable goods |
| Quests | Turn-in, 100%, 4-6 days later | From the table, by faction or clan | From the table |
| Starters | Random level in 5-15, then in 15-25 | A trainer for the player's race | Starter kit |
| Professions | Level 25, then every 10-16 levels | A trainer for the player's race | Bundle for the player's skill |

- A dungeon, raid or quest letter comes once per character, whichever
  listed achievement or quest triggered it.
- Memory letters give the bot's personality, tone and, in roleplay,
  background to the prompt, and one random memory.
- Common gifts respect level range, class fit and stack size, and skip a
  companion pet the character already knows. Each kind of gift is equally
  likely, so long tables do not dominate. A rare treat stays in the pool
  only `Letters.Memories.PreciousChance` percent of the time (10).
- A deed is removed from the inbox only once it is handled. A failure
  keeps it for the next pass; after 5 failed attempts it stays in the
  table for inspection and is no longer picked up.
- Starters need a free primary profession point and are about different
  professions. A character past a level window skips that letter. A race
  outside the trainer table gets a trainer of its faction.
- Professions letters need a known profession with a gift table.
  Gatherers have none, so a gatherer-only character gets no letter.

### Rumors

NPCs near the player speak rumors in ordinary proximity scenes. Only
friendly or neutral NPCs tell them; playerbots and unfriendly or hostile
NPCs never do.

| Type | Unlocked by | Where |
|---|---|---|
| Achievements | Achievement | Anywhere |
| Quests | Quest turn-in | The quest's regions |
| Dungeons (and raids) | Achievement | The regions listed per faction |

- Quest and dungeon rumors are "addressed" `Rumors.AddressedChance`
  percent of the time (50) and "recounted" otherwise, then pick a
  phrasing. Addressed: the speaker recognises the player and
  "The hero" becomes their name. Recounted: local news not linked to the
  player.
- Achievement rumors are addressed, use the Description and Notes, and
  are weighted by Frequency. Notes that need facts are filled in: Aldor
  or Scryers from reputation, the city from the achievement earned, the
  faction's people by team.
- A new rumor is fresh: it skips the ambient roll and wins over everything
  else until `Rumors.FreshVoicings` lines have reached the player. A line
  counts only once it was actually sent. The worldserver keeps the fresh
  rumors in memory, refreshed by an async query every
  `Rumors.RefreshSeconds` (10, minimum 1), so a new rumor can take that
  long to be noticed. No rumor skips the roll
  inside an instance. A scene queued only for a fresh rumor carries
  `rumor_forced`; when the bridge will not tell the rumor there (a fight,
  a screenshot, a hostile speaker), the scene is skipped rather than
  becoming ordinary small talk.
- In an NPC-only conversation, an addressed rumor lets the speakers turn
  to the player; otherwise NPC-only scenes stay among themselves.
- Older rumors, including deeds from before the feature, use
  `Rumors.Chance` and rest for `Rumors.RepeatCooldownMinutes`.

### Editing the content

The tables are `tools/reactivity_letters.json`,
`tools/reactivity_gifts.json` and `tools/reactivity_rumors.json`. Gifts
are existing items only: the client shows a question mark in the bags
for any item missing from its own `Item.dbc` (entries above 56806).
A gift must also be one anyone can take and use: not unique, not
class-locked, and not needing a profession to use (trade goods and the
profession tables excepted). Common gifts that suit only some classes
say so in an explicit `stat` field (`strength`, `agility`, `caster` or
`physical`).

Letter senders and the trainers (`trainers` in the gift table) may carry
optional, curated `race`, `gender` and `faction` fields. Leave a value
out when it is not clear: dragons in mortal form, ghosts and other
creatures whose model does not show who they are. Never take them from
the row's `faction`, which says who can earn the letter.

The tables hold stock 3.3.5 values and work with or without
`mod-individual-progression`. Where the mod raises an item's required
level, the live item decides, so a gift never arrives before it can be
used. Achievements 684 and 533 only exist in practice with that mod, so
their rows stay silent on a stock server.

## 13zc. Voice (TTS) PoC

Optional, off by default (`LLMChatter.Voice.Enable = 0`). Lines the bound
real player receives in game are spoken on that player's PC by
`tools/tts_agent.py`. Text chat is never delayed, reordered or changed.

### What is voiced

- channels: `say`, `yell` (bots), `msay` (NPCs) and `party`, filtered by
  `LLMChatter.Voice.Channels`; General, guild, raid and battleground are
  never voiced
- only mod-llm-chatter lines: queued delivery plus the instant cached
  combat reactions; playerbots' own chat is not voiced
- only for the account in `LLMChatter.Voice.BoundAccountId`, and only when
  that player actually received the line (see the audience predicate in
  the architecture guide's voice data flow)
- bot say/yell are voiced with the text as broadcast after the chat hooks
  and filter; if another `OnPlayerCanUseChat` script runs after the voice
  capture, bot say/yell are not voiced and a warning is logged

### Server contract

- one `llm_chatter_voice` row per voiced line per listener, written by an
  async insert after the send; `expires_at` is fixed at the send from
  `MaxLagSeconds`
- `llm_chatter_voice_listener` carries a monotonic generation per bound
  account, republished on config load, login, logout and map change
- disabled costs one check per line; no synchronous query; rows older
  than 10 minutes are pruned every 256 inserts and on config load
- live follow: while a line may still start (`MaxLagSeconds` after the
  last one) or a playback lease is running, the world update reads the
  leases asynchronously every `Live.IntervalMs`; for each speaker being
  heard it publishes distance and relative angle to
  `llm_chatter_voice_live` when they changed enough, and plays the talk
  animation every `TalkEmote.RepeatMs` (not while dead, in combat or
  casting). Otherwise the world update returns at once

### Agent contract

- plays a row only when its generation and listener match the presence
  row (listener non-zero), it is unexpired and still claimed by this
  agent; lower generations are expired, higher ones wait
- claims by compare-and-set; at most two synthesis requests
  (`MaxInFlight`, capped at 2); lines beyond that are dropped
- turn-taking (`TurnTaking`, default on): a synthesized clip waits in
  arrival order for the current voice to finish, at most `MaxWaiting`
  clips and only until its deadline; without it a speaker already
  talking, or more than `MaxConcurrent` clips, is dropped
- revalidates right before the actual start (after any wait) and drops
  late results; at the start it takes a playback lease (`state =
  'playing'`, `play_until`), expired at once if the mixer refuses
- while clips play, applies live rows whose generation and listener
  match both the clip and current presence, easing gains toward
  them with a `Live.RampMs` smoothing time; skipped lines log their reason
- when a started clip finishes, moves its row `playing -> played` (proof
  of completion); abandoned leases are expired by the prune, never played
- turn away: a bot that queued delivery turned toward a target looks away
  by a random angle once its voiced line completed (`TurnAway.*`), only
  when idle and still facing that target; NPCs restore their own facing
- volume: `inverse` (`RefDistance`, `Rolloff`) or `linear` falloff over the
  channel radius, scaled by `MasterVolume`. Party voices use `Falloff` and
  `MinGain` (default inverse, floor 0.15: distant party members stay
  faintly audible); say, yell and NPC say use `Proximity.Falloff` and
  `Proximity.MinGain` (default linear, floor 0: silent at the radius, so a
  voice is never heard from a speaker too far to place). `RefDistance` and
  `Rolloff` apply to whichever curve is inverse. Pan from the bearing
  relative to the character's facing (`Pan.Width`)
- voice: race to archetype (human 1/5/11, elven 4/10, dwarf 3, gnome 7,
  brute 2/6/8) to gender; empty or unsupported ids fall back to the gender
  default, then the male default; the agent will not start without a valid
  male default
- quota: logged at startup and every 100 clips; exhaustion (an API quota
  error, or used >= limit) stops new requests for the session
- one timing log line per row: claim, synthesis and play start in
  milliseconds after the server recorded the line

### Configuration

| Key | Read by | Default |
|---|---|---|
| `Voice.Enable` | server, agent | 0 |
| `Voice.BoundAccountId` | server, agent | 0 |
| `Voice.MaxLagSeconds` | server | 8 (1-30) |
| `Voice.Channels` | server | say,yell,msay,party |
| `Voice.SayRadius` / `YellRadius` / `PartyRadius` | server, agent | 40 / 300 / 100 |
| `Voice.DBHost` | agent | 127.0.0.1 |
| `Voice.Provider` | agent | elevenlabs |
| `Voice.ElevenLabs.ApiKey` / `Model` / `OutputFormat` | agent | empty / eleven_flash_v2_5 / pcm_22050 |
| `Voice.VoiceMapFile` | agent | voice_map.json |
| `Voice.MasterVolume` | agent | 80 |
| `Voice.Falloff` / `RefDistance` / `Rolloff` / `MinGain` | agent | inverse / 5 / 1.0 / 0.15 (Falloff and MinGain: party) |
| `Voice.Proximity.Falloff` / `Proximity.MinGain` | agent | linear / 0 (say, yell, NPC say) |
| `Voice.Pan.Enable` / `Pan.Width` | agent | 1 / 0.8 |
| `Voice.Audio.StallMs` / `Audio.ReopenSeconds` | agent | 1000 / 5 (stalled output is reopened; stuck clips expired) |
| `Voice.Pan.Source` | agent | character (`camera`: read-only client camera, identity-matched) |
| `Voice.Camera.ProcessName` / `ProcessId` / `PollMs` / `MaxAgeMs` / `FailTicks` | agent | Wow.exe / 0 / 50 / 200 / 5 |
| `Voice.Camera.MaxJumpYards` / `RebaselineTicks` / `RescanSeconds` / `YawOffsetDeg` | agent | 50 / 3 / 5 / 0 |
| `Voice.Camera.WorldFrame` / `ActiveOffset` / `Type` / `PlayerGuid` / `MapId` / `WorldLoaded` | agent | 0xB7436C / 0x7E20 / 0xA1EA54 / 0xCA1238 / 0xADFBC4 / 0xBEBA40 |
| `Voice.MaxConcurrent` | server, agent | 2 (1-4) |
| `Voice.MaxInFlight` | agent | 2 (1-2) |
| `Voice.TurnTaking` / `MaxWaiting` | agent | 1 / 2 (0-4) |
| `Voice.Live.Enable` | server, agent | 1 |
| `Voice.Live.IntervalMs` / `MinDistanceChange` / `MinAngleChangeDeg` | server | 150 / 0.25 / 1 |
| `Voice.Live.FreshSeconds` / `RampMs` | agent | 2 / 200 |
| `Voice.TalkEmote.Enable` / `TalkEmote.RepeatMs` | server | 1 / 2000 |
| `Voice.TurnAway.Enable` / `Chance` / `MinDeg` / `MaxDeg` | server | 1 / 70 / 40 / 120 |
| `Voice.TurnAway.ToleranceDeg` / `MaxWaitSeconds` / `MaxNotes` | server | 3 / 30 / 8 |
| `Voice.PollIntervalMs` / `IdlePollIntervalMs` | agent | 150 / 1000 |
| `Voice.CacheMB` | agent | 32 |

All keys are prefixed `LLMChatter.`. Server keys apply after a worldserver
restart or `.reload config`; agent keys after restarting the agent.

---

## 14. JSON and Queue Contracts

### `QueueChatterEvent()`

Shared C++ insert helper:

- implemented in `LLMChatterShared.cpp`
- declared in `LLMChatterShared.h`

Critical rule:

- direct callers must pass JSON text that is already SQL-safe

Wrappers like world-private `QueueEvent()` handle that escaping
internally.

The nearby-object direct world path now explicitly escapes `extraJson`
before calling `QueueChatterEvent()`.

### Statement response contract

Typical single-message JSON shape:

```json
{"message": "...", "emote": null, "action": null}
```

Off mode retains the existing permissive parser and its format-reliability
limitations. It has no general leaked-field or bare-thread-report stripping
heuristic. Enabled mode validates the complete wire response first, as
described below. A schema checks structure and types; it cannot establish
factual accuracy or prevent a model from putting unwanted prose inside an
otherwise valid `message` string.

### Conversation response contract

Typical multi-message JSON shape:

```json
[
  {"speaker": "BotA", "message": "...", "emote": null, "action": null},
  {"speaker": "BotB", "message": "...", "emote": null, "action": null}
]
```

---

### Native structured output

```ini
LLMChatter.StructuredOutput.Enable = 0
```

This single Python setting defaults to `0` when absent. `0` preserves
legacy prompts, sampling choices, request parameters and parsers. `1`
requests native schema output on every runtime JSON route: statements,
conversations, cached reactions, quick analysis, memory and screenshot
vision. Farewells and identity tone/backstory generation remain free text.
The global switch applies to the actual selected provider/model for each
role, including auxiliary overrides and the host vision configuration.

Enable only if **all configured JSON targets** support the required schema
format. There is no model allowlist or automatic capability detection. A
model name alone does not establish support: the serving endpoint, deployed
version and routing also matter. Existing provider/model defaults, reasoning
settings and output budgets are unchanged, with one exception: an OpenRouter
`ReasoningEffort = none` that no endpoint accepts alongside the schema is
dropped for that model's structured requests (see the OpenRouter notes in
Supported Providers).

| Route | Native format used |
|---|---|
| Anthropic Messages | `output_config.format` with `type: json_schema` |
| OpenAI Chat Completions | `response_format` with `type: json_schema`, `strict: true` |
| Google OpenAI-compatible endpoint | The same Chat Completions schema envelope |
| OpenRouter | The same envelope plus `provider.require_parameters: true`, merged with existing options |
| Local Ollama OpenAI-compatible endpoint | The same envelope; support depends on the installed server/model |
| `openai_compatible` server | The same envelope, with no provider-routing fields; support depends on the server |

Check the provider's current documentation for the endpoint/model you use:
[OpenAI](https://developers.openai.com/api/docs/guides/structured-outputs),
[Anthropic](https://platform.claude.com/docs/en/build-with-claude/structured-outputs),
[Google compatibility](https://ai.google.dev/gemini-api/docs/openai),
[OpenRouter](https://openrouter.ai/docs/guides/features/structured-outputs),
and [Ollama](https://docs.ollama.com/capabilities/structured-outputs).
Ollama's local schema feature does not establish Ollama Cloud support.
Qwen and similar model families inherit this route's capabilities when
served through local Ollama; other hosts must expose the compatible API.
OpenRouter requires a route supporting all request parameters, including
any configured reasoning options, so routing can reject a request even
when a model supports structured output elsewhere.

Enabled dialogue prompts carry a contract describing the already selected
emote/action policy and channel restrictions. Schemas are stable across
speaker names and requested counts. Every object is closed and its fields
are required; nullable fields express genuine absence. Conversation wire
output is an object containing `messages` and, where applicable, `thread`.
The shared boundary normalizes it to the existing array consumed by channel
handlers. Thread feelings travel as an array of speaker entries, then become
the existing known-speaker map. Duplicate known speakers discard the report,
not otherwise valid dialogue. Thread state still advances only on delivery.

Refusal, incomplete completion, malformed JSON and schema validation failure
return no usable output to existing failure paths. Existing bounded repair
calls retain the schema. A format rejection never triggers a retry with the
schema removed, a different model, or a weaker mode. Speaker/count checks,
channel policy and delivery eligibility remain the responsibility of their
existing handlers. JSON callers missing a contract fail before any API call;
only explicit free-text callers bypass schema enforcement. This also catches
accidental loss of prompt metadata in future code changes.

**Installation and process loading.** Install the updated
`tools/requirements.txt` in each interpreter that runs generation. It adds
`jsonschema>=4.23.0,<5.0.0`; schema validation is local and requires no
network access. The standard Docker bridge startup installs requirements,
subject to package/network availability. Verify that installation succeeds
when restarting the bridge after an upgrade. For a manually managed bridge
or the host screenshot agent, run the following with that process's Python
interpreter from the module directory:

```shell
python -m pip install -r tools/requirements.txt
```

Retain the host screenshot extras from its installation instructions, such
as Pillow. Restart only the chatter bridge and the host screenshot agent
when used, after changing this setting. `.reload config` does not reload
these Python processes. No C++ build, SQL migration or worldserver restart
is needed. Enabled startup checks for `jsonschema` and exits with an explicit
installation error if it is absent, before generation begins. Import failures
from the validator during a call also fail closed with a rate-limited
`dependency_missing` diagnostic. Off mode does not import the validator.

**Diagnostics.** Normal logs report requested on/off mode and the resolved
main/vision targets at startup. Analysis and memory targets appear on first
use without creating disabled clients or making probes. This is configuration
evidence, not proof of endpoint support. The ordinary healthcheck's `OK`
likewise establishes connectivity, not schema enforcement.

Failures identify unsupported formats, rejected schemas/requests, incomplete
or refused completions, invalid responses, or missing/conflicting caller
contracts. Incomplete output includes the effective token budget and finish
reason; contract failures identify the call label. The first occurrence is a
warning, repeats are DEBUG, and continued failures produce another warning
at most once per five minutes per diagnostic key with the repeat count.
This bounded state affects logging only and resets at process startup.

Optional bridge `LLMChatter.RequestLog.Enable = 1` adds requested/applied mode,
schema ID, actual token field/budget, usage, completion state and validation
outcome when available, alongside the actual prompt and raw response.
The host screenshot agent uses its normal logger for mode, target and
failure diagnostics; it does not initialize or write the bridge JSONL log.
Both processes can therefore use the same config without the host treating
the container's `/logs/...` path as a local path. Image payloads are not
written to these diagnostics. Bridge request logging remains off by default.

**Rollout and rollback.** Keep `0` until dependencies and representative
requests have been checked on each active endpoint. Include a local
Ollama/Qwen check when used; success on a remote provider proves nothing
about that local deployment. Then set `1` and restart the affected Python
processes. To restore legacy compatibility, set `0` and restart them again.
Already queued or cached speech retains its existing delivery checks; no
database migration or cache invalidation is required. Off mode also restores
its original format-reliability limitations.

## 15. Database Tables

| Table | Producer | Consumer | Purpose |
|---|---|---|---|
| `llm_chatter_events` | C++ / host screenshot agent | Python | Event queue, including actual bot-loot snapshots; the agent inserts `bot_group_screenshot_observation` |
| `llm_chatter_queue` | C++ | Python | Ambient request queue with server-selected `message_type` and optional `item_context` |
| `llm_chatter_messages` | Python | C++ | Outbound delivery queue with speaker/player IDs, explicit directed-line addressees, and drop diagnostics |
| `llm_party_chat_pacing` | Python (bridge) + C++ direct sends | Python + C++ | Per-group party chat pacing slots and activity |
| `llm_group_cached_responses` | Python | C++ | Pre-cached instant reactions |
| `llm_group_bot_traits` | Python + C++ travel refresh | Python | Group personality, location, and live travel state |
| `llm_group_chat_history` | Python | Python | Group anti-repetition history |
| `llm_general_chat_history` | C++/Python read path | Python/C++ | General-channel history |
| `llm_guild_chat_sessions` | C++ + Python | Python + C++ | Per-login Guild session, turn counter and rolling summary |
| `llm_guild_session_history` | C++/Python | Python | Visible Guild transcript for every active session of that Guild |
| `llm_bot_memories` | Python; C++ `.llmc forget` deletes | Python + C++ | Per-bot-per-player memory journal (active=1 persists; first_meeting immune to prune) |
| `llm_bot_identities` | Python + C++ `.llmc` profile edits | Python + C++ | Persistent bot traits, tone and backstory; regenerated on IdentityVersion bump |
| `llm_screenshot_proximity` | Host screenshot agent + C++ state updates | C++ + agent | Account-bound screenshot mailbox for the NPC route (section 13p) |
| `llm_chatter_race_names` | C++ (startup) | Python | Every race in `ChrRaces` with its `GetRaceName()` name; the bridge names races outside `RACE_NAMES` from it |
| `llm_chatter_voice` | C++ (delivery, combat reactions) | Host voice agent | One row per voiced line per listener (section 13zc) |
| `llm_chatter_voice_listener` | C++ (config load, login, logout, map change) | Host voice agent | Monotonic listener generation per bound account |
| `llm_chatter_voice_live` | C++ (live follow, while a voice plays) | Host voice agent | Live distance/angle per speaker being heard (section 13zc) |

---
| `llm_reactivity_inbox` | C++ | Python | Real players' deeds waiting for the bridge |
| `llm_reactivity_letters` | Python | C++ + Python | Letters from scheduling to delivery |
| `llm_reactivity_player_state` | Python | Python | Per-character letter pacing |
| `llm_reactivity_rumors` | Python | Python | Rumors unlocked or told, and freshness |
| `llm_reactivity_rumor_voicings` | Python | Python | Rumor lines waiting to be counted against delivery |
| `llm_reactivity_fresh_rumor_zones` | Python | C++ + Python | Where a fresh rumor may be told |

## 16. Important Editing Rules

### Separation of Concerns

New features or subsystems must go in their own file(s). Never dump
unrelated logic into an existing file. Shared utilities belong in the
dedicated shared layer (`LLMChatterShared.cpp/h` for C++,
`chatter_shared.py` / `chatter_constants.py` for Python). Each file
should have one clear ownership domain.

### `enabledHooks`

Any new or changed C++ hook override must add the correct enum to the
constructor's `enabledHooks` vector or it will silently never fire.

### C++ file routing

- `LLMChatterDelivery.cpp` for outbound delivery logic
- `LLMChatterAmbient.cpp` for ambient world/event logic
- `LLMChatterLoot.cpp` for real General loot capture and aggregation
- `LLMChatterTrade.cpp` for live ambient seller inventory snapshots
- `LLMChatterNearby.cpp` for nearby scan logic
- `LLMChatterProximity.cpp` for proximity chatter scan and scene logic
- `LLMChatterWorld.cpp` for world transport/dispatcher logic
- `LLMChatterGroup.cpp` for group shared helpers, cleanup, registration
- `LLMChatterGroupCombat.cpp` for group PlayerScript hooks and combat
  state
- `LLMChatterGroupJoin.cpp` for join batching and GroupScript
- `LLMChatterGroupEmote.cpp` for emote reaction system
- `LLMChatterGroupQuest.cpp` for quest accept batching and CreatureScript
- `LLMChatterPlayer.cpp` for General-channel player logic
- `LLMChatterShared.cpp` for shared helper contracts
- `LLMChatterScript.cpp` is registration only — do not add features here

Guild, battleground, Arathi Basin, raid, boss dialogue, duel, PvP,
screenshot and addon-command routing is listed in "Where To Edit What" in
`docs/mod-llm-chatter-architecture.md`.

### Compile policy

Do not compile automatically.
Wait for explicit user approval before running build steps.

---

## 17. Known Gaps

- Boss pull/kill/wipe events need live in-game testing via actual boss
  encounters
- Hostile multi-target spell-attribution edge case not fully covered
- Exhaustive in-game validation of every event path is ongoing

---

## 18. Related Docs

- `docs/mod-llm-chatter-architecture.md` — architecture reference,
  file map, dependency tree, data flow
- `docs/mod-llm-chatter-philosophy.md` — design principles every feature
  must uphold
- `docs/chatter-addon-reference.md` — the `.llmc` command protocol used by
  the Chatter Companion addon
- `docs/chunked-upload-verification.md` — verification notes for the
  chunked `.llmc` upload

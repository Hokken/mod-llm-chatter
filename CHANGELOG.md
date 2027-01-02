# Changelog

### 2027-01-02 - Build Fix for the 2027-01-01 Core Update (#109)

* **Fixed**: the module failed to compile against the core that came with
  the 2027-01-01 mod-playerbots release. `Player.h` no longer includes
  `Creature.h` (through `ObjectMgr.h`) or `WorldSession.h`, so three source
  files now include what they use. Older cores still work.
* Thanks to RuralRob for the report and the fix.
* Requires a server rebuild; no config or database changes.

### 2026-12-30 - Bots That Answer /dance Start Dancing (#104)

* **Fixed**: a bot that answered `/dance` said that it dances with you, but
  stood still. Bots now get the same dance state as a player. A chat line
  with the `dance` emote also makes the bot dance.
* The dance ends when the bot moves, enters combat, mounts, sits down, dies
  or changes map. On a moving boat or zeppelin it ends at once.
* Creatures keep the short dance animation.
* Requires a server rebuild; no config or database changes.

### 2026-12-30 - Separate Reasoning Effort for LabelModel (#106)

* **New**: `LLMChatter.LabelModel.ReasoningEffort` lets the calls routed to
  `LLMChatter.LabelModel` think more or less than the rest. It replaces the
  provider's `ReasoningEffort` on those calls (openai, google, openrouter
  and openai_compatible; anthropic and ollama have no effort setting). With
  google it also replaces `ThinkingBudget`. Empty (the default) changes
  nothing. Added to both config templates.
* **Short replies**: thinking shares the output budget with the reply, and
  some labels get 100 tokens or less. With a higher effort, raise the
  provider's `MaxTokensMultiplier` where there is one, and consider leaving
  the short reaction labels out of `LabelModel.Labels`.
* The startup health check tests `LabelModel` with this effort, and warns
  when label routing is off or the provider or `ReasoningFormat` cannot
  send it.
* Restart the bridge to apply; no server rebuild or database changes.

### 2026-12-29 - Optional Memory Cleanup No Longer Runs by Itself

* **Fixed**: the optional memory cleanup was applied automatically by the
  AzerothCore updater, because it lay below `data/sql/characters/`. It now
  lies in `data/sql/optional/`.
* **Who is affected**: servers that started with a version from 2026-11-02
  up to this fix, with the database updater on, have run the cleanup once.
  Memories it deleted come back only from a backup.
* **Docs**: the README, the documentation and the script's header now say
  that the cleanup has no date limit. It also deletes matching memories
  written after 2026-10-28.
* No config changes.

### 2026-12-28 - Cancelling Pending Events Failed

* **Fixed**: closing a loot roll and cleaning up a stale group wrote a
  `status` that `llm_chatter_events` does not have, so MySQL rejected the
  whole update (error 1265). Comments for a finished roll stayed queued, and
  a stale group was not removed while it had a pending event. Both now write
  `skipped`. No schema or config changes; rebuild the server and restart the
  bridge.

### 2026-12-01 - Windows (MSVC) Build Fix

* **Fixed**: `LLMChatterGroupAwareness.cpp` failed to compile on Windows.
  Windows headers define `near` as an empty macro, which broke a local
  variable of that name. It is now `isNear`. No behaviour or config
  changes.

### 2026-11-30 - Party Chatter Order and Heard History (#100)

* **Fixed**: party lines due in the same second could reach the chat window
  out of order. Delivery now breaks `deliver_at` ties by queue order.
* **Fixed**: a multi-line party conversation (idle, nearby object,
  screenshot, emote observer) now reserves the pacing gate once. Its lines
  keep their order and spacing, are compressed to end within
  `MaxFillerDelaySeconds`, and never end later than before. **New**:
  `LLMChatter.PartyGate.SequenceMinLineGapSeconds` (default 4).
* **Fixed**: party prompts could answer lines nobody had heard yet. The
  server now writes party history when a line is sent, and only if the whole
  group heard it (raid subgroups and the original party in a BG count);
  only spoken text counts. In a raid split over several subgroups,
  party-channel lines stay out of shared history.
* Replies that answer a line queued just before them (join welcome, batch
  greetings and welcome, composition comment, second-bot reply) wait until
  that line is heard, then follow after
  `LLMChatter.GroupChatter.FollowUpDelayMinSeconds`/`MaxSeconds` (3/6), or
  are cancelled if it never is. Batch greetings are now spaced this way
  instead of every 2 s. **New** keys added to both config templates.
* Requires a server rebuild; deploy the bridge and server together. No
  database changes.

### 2026-11-27 - Quieter Anthropic SDK Logs

* The bridge log no longer shows an "HTTP Request: POST ..." line for every
  Anthropic call. The Anthropic 1.x SDK logs through `httpx2`, which the
  existing `httpx`/`openai` suppression did not cover; `httpx2` and
  `anthropic` are now kept at warnings and errors too, as in mod-llm-guide.
* No behaviour, configuration or database changes.

### 2026-11-27 - Reasoning Switch for OpenAI-Compatible Servers

* **New, optional**: `LLMChatter.OpenAICompatible.ReasoningEffort` (empty by
  default) with `LLMChatter.OpenAICompatible.ReasoningFormat`
  (`reasoning_effort`, `reasoning` or `thinking`) asks a hybrid model on a
  generic server to answer without reasoning, in the wire shape that server
  expects. A rejected `none`/`disabled` request is retried once without it and
  remembered for that server; a real effort is never dropped. Added to both
  config templates. The startup health check shows the setting and warns when
  it cannot be sent (an unknown format, or a real effort with the `thinking`
  format).
* **Shared with mod-llm-guide**: `tools/llm_compat.py` gains an opt-in
  one-retry policy for cut-off or empty answers and
  `strip_reasoning_wrappers()`. The chatter does not use them; its requests
  and replies are unchanged. Corrections learned from an `openai_compatible`
  server's rejections are now kept per base URL.
* No behaviour change with the default settings; no database changes.

### 2026-11-27 - Provider Request Builder Shared With mod-llm-guide

* The provider request building (OpenAI-compatible request options,
  Anthropic thinking and budget, Google and OpenRouter options, generic
  OpenAI-compatible client settings, attribution headers, model aliases)
  moved from `tools/chatter_llm.py` into `tools/llm_providers.py`, which
  is mirrored verbatim in mod-llm-guide. Existing imports from
  `chatter_llm` keep working.
* A wire-level request snapshot test proves every provider sends exactly
  the same requests as before.
* No behaviour, configuration or database changes.

### 2026-11-27 - Model Compatibility Layer Shared With mod-llm-guide

* `tools/llm_compat.py` is now mirrored verbatim in mod-llm-guide, and a
  test keeps the two copies identical when both modules are installed.
* The OpenRouter routing warning no longer names a chatter-specific key; it
  says to clear the module's `OpenRouter.ReasoningEffort` setting.
* No behaviour, configuration or database changes.

### 2026-11-17 - Chatter No Longer Stops When an Alt Bot Logs Out

* **All chatter went silent after one of your own alt bots logged
  out**: on any logout the server marks every character of that account
  offline in the database. An alt bot uses your account, so its logout
  flagged the character you were playing as offline too. The bridge
  then believed nobody was playing, cleared its session data and
  stopped: no party, greeting, Guild or General lines until you
  relogged.
* The module now marks only the character that actually left as
  offline. Random bots that share an account are covered the same way.
* Requires a worldserver rebuild, and a core that has the
  `OnPlayerCanMarkAccountOffline` hook (AzerothCore since 2026-09-23;
  update the Playerbot branch if the build reports the hook as
  unknown). No config change or database migration.

### 2026-11-16 - Every Guild Join Is Welcomed and Answered

* **Every newcomer is welcomed**: the quieter preset rolled
  `LLMChatter.GuildChatter.JoinGreeting.Chance = 70`, so about 3 in 10
  guild joins got no welcome in Guild chat. It is now 100, the same as
  the default template. The preset still limits the welcome to 2 bots.
* **A bot newcomer always answers**: after the welcome, a bot or alt bot
  that just joined now always replies once.
  `LLMChatter.GuildChatter.JoinGreeting.SubjectReplyChance` is 100 in
  the default template (was 70) and in the quieter preset (was 50), and
  100 when the key is missing. Rank-change replies are unchanged.
* To get both on an existing config, set the two keys to 100, run
  `.reload config` and restart the chatter bridge. No rebuild or
  database migration.

### 2026-11-16 - Saved Backstories Survive a Pending Regeneration

* **A story you save is not erased by an older regeneration**: asking for
  a new backstory, or changing a bot's traits, queues a regeneration job.
  The job used to begin by clearing the stored story, so a story saved
  with `.llmc setbackstory` (or a chunked `bs` upload) before the job ran
  was wiped and replaced. The worldserver already clears the story when
  it queues the job, so the job no longer clears it again: a story it
  finds was written after it was queued, and is kept.
* Restart only the chatter bridge. No worldserver rebuild or database
  migration is needed.

### 2026-11-16 - No Waiting for a Story That Is Switched Off

* **The addon is told when stories are off**: with
  `LLMChatter.Backstory.Enable = 0`, Regenerate Story used to clear the
  stored story and leave the Chatter Companion addon waiting two minutes
  for one that was never written. The worldserver now answers
  `ERROR disabled` at once and leaves the stored story in place.
* **Trait changes say so too**: the reply to a trait change that only
  regenerates the tone is `UPDATED <guid> <name> changed nostory`, and no
  story job is queued. Addons that predate the extra word ignore it.
* `LLMChatter.Backstory.Enable` is now read by the worldserver as well as
  the bridge (`.reload config` for the worldserver, a restart for the
  bridge).
* **Addon reference brought up to date**: `docs/chatter-addon-reference.md`
  and the related notes describe Chatter Companion 1.2.0: the bot list,
  story editing, the shared poll and the save lifecycle.
* Needs a worldserver rebuild. No database migration.

### 2026-11-16 - Alt Bots in General and Guild Chat

* **Alt bots join General and Guild chat**: bots a real player logged in
  (for example with `.playerbots bot add`) can now speak in General and
  Guild chat, not only in party chat (#98). Each feature keeps its rule
  for bots grouped with you: ambient General chatter and loot brags still
  skip them.
* **New switch**: `LLMChatter.AltBots.Enable` (default 1). Set it to 0
  to keep random-bot-only General and Guild speakers.
* **Fairer General replies**: the bots that may answer a player in
  General are now drawn at random from every eligible bot in the zone,
  so the same few bots no longer get every reply.
* **Safer delivery**: a queued General or Guild line is dropped if its
  speaker is no longer a bot by the time it is sent, for example after
  the character was logged back in on a client.

### 2026-11-16 - Group Composition Includes the Player

* **The player counts in group composition comments**: after bots join,
  the comment now considers every current group member. Bots use their
  stored playerbot roles instead of class guesses; human players use
  conservative talent-spec inference, so a Holy Priest player is no
  longer omitted from the healer count (#97).
* **Unknown roles stay unknown**: ambiguous specs, failed lookups and
  incomplete membership no longer produce definite claims that the group
  has or lacks a tank or healer. The speaking bot's role also informs its
  roleplay perspective in the composition comment.

### 2026-11-16 - World Reactivity: Letters and Rumors

* **Letters**: the world now writes to the player. Each letter is written
  by the LLM from facts, arrives in the mailbox with a gift, and works
  for offline characters too. Letters reach you after a dungeon (50%,
  2-4 days) or a raid (4-6 days), after each zone's key quest (4-6 days),
  from a bot who remembers you (every 7-10 days), from a trainer looking
  for an apprentice (twice, at levels 5-25, with a starter kit), and from
  a trainer sharing surplus materials for your skill (from level 25,
  every 10-16 levels). Each dungeon, raid or quest writes to you once.
  The writer knows who they are (their people and allegiance where the
  table records them), and a letter arrives whole, never cut short.
* **Rumors**: friendly and neutral NPCs talk about what you did. A new
  rumor is told at the first chance, then joins the rest once it has
  reached you twice. Quest and dungeon rumors stay in their regions;
  achievement rumors travel and come up by how rare the deed is. An NPC
  either recognises you and speaks to you, even in a conversation
  between NPCs, or passes it on as local news.
* **Gifts** are ordinary existing items, chosen to fit the place and the
  sender: food, potions, herbs, gems, trade goods, and for raids the
  valuable goods of their tier. Letters name every gift the way the
  mailbox shows it.
* **Settings**: `LLMChatter.Letters.*` and `LLMChatter.Rumors.*`, with
  every letter and rumor type switchable alone and quieter values in the
  quieter preset. Turning a type off stops new deeds and new letters or
  rumors of that type once the bridge has restarted (and, for the
  worldserver's keys, after `.reload config`); what is already in flight
  plays out. Apply the new characters SQL.
* **No travel memories as a ghost**: a bot no longer records a quiet
  moment on the road while it or the player is dead or running back as a
  ghost (#96, thanks Vladimir37).
* **Builds cleanly**: `LLMChatterReactivity.h` now includes the core type
  definitions it uses, so the module compiles.

### 2026-11-16 - Zone Intrusion Yells in Character

* **A defender's warning fits the place and the people**: when an enemy
  enters faction territory, the defending bot now knows where it is (the
  zone and the part of it, described in roleplay), who it is and who the
  enemy is (their people and calling), and yells in its own voice and
  personality. In roleplay the yell no longer mentions the enemy's level.
* **Only cities are called cities**: a yell about Durotar or the Barrens
  no longer calls them "your faction's capital city". Real cities are
  "your faction's city", anywhere else is "your faction's territory".
* **Yells finish their sentence**: they are kept to one or two short
  sentences and are no longer cut off mid-word (#96, thanks Vladimir37).

### 2026-11-14 - Grouped Bots Remember Their Group Outside Party Chat

* **Party bots no longer meet their own party as strangers**: a bot in
  your group that joins a nearby `/say` scene now knows who it travels
  with, who is actually here, where it is, what was recently said in
  party chat and what the party recently did. It no longer asks its own
  companions to group up (#94). It only knows party lines that were
  really delivered after it joined. Raid members know only raid chat.
  Other speakers, NPCs included, know none of it.
* **The same in General**: a party bot that answers a player in General,
  or remarks on an arriving boat or zeppelin, also knows its own group
  and no longer treats its party members as strangers there.
* **And in Guild chat**: guild replies, login greetings, member news,
  idle guild chatter and the guild meet greeting all know a grouped
  bot's own group, and so does a bot yelling at an enemy intruder.
* **Lines from a changed group are not spoken**: a line written for a bot
  is dropped if the bot's group changed before delivery. This covers
  leave, join, rejoin, a companion coming or going, a subgroup move,
  disband and a server restart. The rest of that scene is cancelled, and
  the scene stops taking replies.
* **New settings** `LLMChatter.GroupAwareness.Enable`, `HistoryLines`,
  `WindowSeconds`, `ActivityMaxEntries` and `NearbyRadius`.

### 2026-11-13 - Proximity Replies Delivered Again

* **Replies in proximity scenes are no longer lost**: when the player
  answered a nearby bot or NPC, the reply event was written with a
  missing closing quote, so MySQL rejected it as invalid JSON
  (errno 3140) and no reply came. The event is now valid and the
  speaker answers again (#95).

### 2026-11-09 - Party Replies Without Repeats

* **No more repeated or copied lines in party replies**: when several
  bots answer a player's party message together, each bot now speaks
  once. A line that repeats an earlier one word for word, ignoring a
  leading action, is dropped. Lines are dropped whole, never cut. If only
  one line is left it is sent as a single reply, and if none is left the
  usual single-bot reply answers instead (#93).
* **A message to the whole party goes to someone new**: when the player
  speaks to the group rather than one bot, the first reply no longer goes
  to the bot that just spoke, as long as the party has another bot.

### 2026-11-08 - Quieter General in Capital Cities

* **New setting `LLMChatter.CityChatterMultiplier`**: capital cities have
  always doubled the ambient General chance, but this was hidden. It is now
  a documented setting (default 2, unchanged).
* **The quieter preset is quieter in capitals**: it sets the multiplier to 1,
  so a capital is no busier than any other zone, and returns
  `ConversationChance` to the default 40 (it was 50, above the default).
  In Darnassus this took ambient General from about six lines every five
  minutes to an occasional line.

### 2026-11-08 - Playerbots Config Prefix

* **Disable Default Bot Chat uses the new key names**: mod-playerbots
  renamed its settings from `AiPlayerbot.*` to `Playerbots.*` in October
  2026, so the README's recommended settings now use the new prefix.
  `GuildFeedback` was dropped because mod-playerbots no longer reads it. A
  note explains that a `playerbots.conf` still using `AiPlayerbot.` keys is
  ignored entirely, which shows up as bots greeting everyone with "a hearty
  hello" and as canned broadcast lines. The broadcast tip in the
  documentation now uses the new name too.

### 2026-11-02 - Truer Bot Memories

* **Memories stay true to the character and the world**: the memory
  prompt now sees the bot's personality, voice and (in roleplay) a short
  backstory excerpt it must never contradict, and the other party members.
  It records only what happened: no invented incidents, no words, feelings
  or decisions written for the player, no outcomes that did not happen, no
  "today". In roleplay it never mentions levels, achievements, quests or
  other game terms; a memory with nothing true to record is not stored.
  Memories are one or two sentences of about 250 characters again, as
  before the one-sentence limit; both the length asked for and the cap
  are now settings.
* **New memories**: when the player discovers a new subzone, party bots
  within 100 yards remember being there with them, with the zone and
  subzone descriptions (both at level 15 or higher, never in capital
  cities, never for a subzone without a description; detected at every
  level, including the cap; at most three discoveries per session). A
  settled duel fought by a party bot or by the player, whoever the
  opponent, is remembered as a friendly training spar by the duellists
  and by up to two bots who could see it; an opponent from outside the
  party is described by gender, race and class.
* **Quest memories know the task**: they now carry how the quest-giver
  summed up the task (or described it, when there is no summary), and
  what they said when it was done, in the module language with the
  player's name filled in.
* **Right actor, real facts**: achievement memories say who earned them,
  and number milestones ("Level 30") are skipped in roleplay. Ambient
  memories record only the place, time of day, season and weather, and
  carry the zone and subzone descriptions as background; a place with no
  description gets no travel memory. Level-up memories say what grew,
  by calling, as the party reaction does (a warrior's strength, a
  hunter's aim). A
  player's message is remembered only by the bot that answered, and never
  for greetings, commands or lines marked OOC (`((...))`, `[ooc]`).
* **Better recall**: memories of the current place and of companions who
  are present come first, recent and weighty ones rank higher, and ones
  shown in the last half hour wait. Each memory shows how long ago it
  happened. Greetings and replies may mention one instead of being told
  to, while idle chatter still makes a memory its subject; normal-mode
  prompts always ask for a player's paraphrase.
* **Fixes**: the per-pair cap now holds on every path, even when several
  memories are written at once, and eviction drops shown and long-unseen
  memories first instead of random ones; entering a dungeon with
  the party now records a dungeon memory (once per session); after a bridge
  restart pending memories still settle and player-message memories keep
  working; sessions that end without a farewell settle within one cleanup
  tick instead of at the next bridge start.
* **Roleplay fixes elsewhere**: wherever a character's race and class are
  described, the race+class lore note follows too (for example the
  Farstriders for a Blood Elf Hunter; `LLMChatter.RaceClassNotes.Enable`).
  NPCs overheard talking among themselves no longer turn to the player or
  the bots: they get no player description and may only address nearby
  NPCs. In roleplay, party events in the conversation thread are named
  in-world ("a task finished and handed in", not "quest complete"), so
  idle chatter no longer says "Quest done".
  Quest reactions and conversations get the quest text with its
  placeholders filled in (no more "$B$B" or "$N") and cut at a whole
  sentence, instead of stopping mid-sentence at 200 characters.
  Weather no longer follows the player into zones without weather:
  after leaving a rainy zone for Durotar or Orgrimmar, prompts there no
  longer say it is raining.
  Tone and backstory generation now see the bot's gender, its race's
  outlook and history, its class calling and the race+class note.
  A bot's roleplay greeting and farewell now carry its race+class note
  too. New backstories are no longer cut off mid-sentence: they get
  twice the room, and a story that still runs out is trimmed to its last
  full sentence.
* **New settings**: `LLMChatter.Memory.MaxBotsPerEvent` (default 2,
  quieter 1) limits how many bots record one boss, rare or achievement;
  `LLMChatter.Memory.DiscoveryEnable` (worldserver, default 1),
  `.DiscoveryGenerationChance` (60, quieter 40), `.DiscoveryMinLevel` (15,
  also checked by the worldserver), `.DiscoveryRange` (worldserver, 100
  yards), `.MaxDiscoveriesPerSession` (3, quieter 1) and
  `.DuelGenerationChance` (60, quieter 40); `.TargetChars` (250) and
  `.MaxChars` (350) for the memory length; `.RecallHoldoffMinutes` (30).
  `LLMChatter.Memory.Enable` is now read by the worldserver too: with
  memories off it skips the discovery watch.
* Needs the `data/sql/characters/updates/20261028_memory_context.sql`,
  `20261028_memory_events.sql` and `20261101_memory_active_index.sql`
  updates, a worldserver rebuild and a bridge restart. The optional `data/sql/characters/optional/memory_cleanup.sql`
  removes older roleplay memories with game terms (English only), "today"
  or over 350 characters; it is never applied automatically.

### 2026-10-31 - Builds Again With the Latest mod-playerbots

* **Worldserver links again**: recent mod-playerbots added its own global
  `JsonEscape()` helper, so linking worldserver failed with "multiple
  definition of `JsonEscape`" (issue #89). The module's helper is now
  `ChatterJsonEscape()`; escaping behaviour is unchanged. Recompile to
  apply.

### 2026-10-30 - Party Group Replies Work With Structured Output

* **Party messages answered by several bots get a reply again**: with
  `StructuredOutput.Enable = 1`, a party-chat message from the player that
  drew a reply from more than one bot was rejected before it reached the
  LLM (`contract_error`, label `group_player_msg_conv`), so nobody
  answered. That prompt now declares its JSON shape like the other
  conversation prompts: emotes always offered, actions optional, and an
  emote-only reaction allowed for brief casual replies. Restart the
  chatter bridge to apply.

### 2026-10-28 - Settings Behave the Same With or Without Every Key

* **Missing keys now mean the shipped defaults**: when a setting was absent
  from a config, the module used its own built-in value, which often
  differed from the template (for example `MaxTokens` 200 instead of 350,
  `BotSpeakerCooldownSeconds` 900 instead of 120, the quest reaction
  chances 100 instead of 50, the party chat gaps, the memory chances and
  the screenshot intervals). Every built-in value now matches
  `mod_llm_chatter.conf.dist`, and template comments that named a different
  default were corrected. Configured values are unaffected. A config
  without `GuildChatter.Enable` no longer has the bridge skip the Guild
  events the server queues.
* **General's first reply cap is a setting**: the 5-second limit on the
  first bot reply to a player's General message is now
  `GeneralChat.FirstReplyMaxDelay` (default 5; `0` removes it, so
  `ResponsiveDelayMin/Max` apply unchanged).
* **Every setting is in both templates**: `GroupChatter.BotQuestionCooldown`
  and `TalentInjectionChance` are now listed, and the quieter preset gained
  the priority, group-setup retry and OpenAI-compatible settings it was
  missing, so both files list the same keys.
* **Removed**: `PrioritySystem.SafetyEnable`, which nothing used.
* The server-side defaults need a worldserver rebuild; restart the chatter
  bridge (and the screenshot agent, if used) for the rest.

### 2026-10-28 - Architecture Guide and Priority Settings Brought Up to Date

* **Architecture guide matches the code again**: the battleground node
  settings carry their real `BGChatter.AB.*` names, the removed global
  message caps and the old "2 second floor" reply delay are gone (replies
  to players wait 4-8 seconds, `ResponsiveDelayMin`/`Max`), and every
  source file, Python module, script registration and database table is
  listed with its owner and current size. New short sections cover the
  startup health check, the group setup retry and per-label model routing.
* **Priority settings are in the config template**: `PrioritySystem.Enable`,
  `.DeliveryOrderEnable`, `.BridgeYieldEnable` and the eight per-tier
  reaction delays (`.ReactRange.*`) were read by the module but missing
  from `mod_llm_chatter.conf.dist`. They are now listed with their current
  defaults, so nothing changes until you edit them. `.SafetyEnable` is
  described honestly: it is read and logged, but nothing uses it yet.
* **Priority behavior described as it works**: the architecture guide and
  the documentation no longer promise a bridge "yield mode" for ambient
  and idle work, a provider-safety mode or pre-cache fairness under urgent
  backlog. They now describe the per-group lock lanes, the claim and
  delivery ordering, and the Guild profile scan that waits for urgent
  events.
* **Logic documentation matches the code again**: the full
  `mod-llm-chatter-documentation.md` was checked against the source.
  Defaults now show the shipped template values (General relay, raid
  morale, `EmoteChance`, request logging, memory and proximity cooldowns),
  and descriptions follow the code: Arathi Basin node lines are retried
  and sent to the whole battleground, raid lines go to raid chat, each
  channel's reply timing is described separately, Guild topic choice and
  its deliberate silence on casual messages are explained, and the login
  cleanup grace is 5 minutes. The file maps, script registrations and the
  14 database tables are complete, and removed functions and old
  "Session" wording are gone.

### 2026-10-27 - Bots Explain Their Loot Rolls

* **Bots explain their loot rolls**: when a party bot rolls Need or Greed
  on an item, it may say in party chat why it wants it. The prompt gives
  facts only: the item with its type and subtype (two-handed sword, plate
  chest piece, ring, meta gem, tailoring pattern...), the vote, and
  whether the bot can actually use the item (class, proficiency, skill or
  level). Its personality decides the reason; possible uses are offered
  only as ideas (#86, thanks Vladimir37).
* **Kept rare**: each vote has a chance to be commented, and a group waits
  out a cooldown between commented rolls, with separate values for Need
  and Greed (`LootRollComment.NeedChance` 50 / `.GreedChance` 25,
  `.NeedCooldown` 90 s / `.GreedCooldown` 180 s). Playerbots roll Greed on
  most items, so Greed comments are rarer. At most two bots comment per
  item (`.MaxPerItem`). Comments on Need and Greed rolls, and on equipment
  and other items, can each be turned off (`.NeedEnable`, `.GreedEnable`,
  `.EquipmentEnable`, `.OtherEnable`). The quieter preset uses 25% / 10%,
  180 s / 360 s and one bot per item.
* **Never late, never elsewhere**: a vote is commented only when it is
  seen while the roll is open, and a comment whose roll has closed, or
  whose bot has left the group, is cancelled or dropped at delivery
  instead of arriving after the roll was decided or in another party.
* Needs the `data/sql/characters/updates/20261022_loot_roll_comments.sql`
  update and a worldserver rebuild.

### 2026-10-26 - Guild Post Fixes and a Spoiler-Free Scarlet Enclave

* **Guild posts about NPCs read naturally**: an NPC whose title lists
  its wares ("Potions, Scrolls and Reagents") or names a group ("Argent
  Dawn") is no longer called "this potions, scrolls and reagents"; person
  titles such as "Innkeeper" still read "this innkeeper", and an NPC known
  only as a "Quest Giver" is a local inhabitant.
* **Guild meetings and NPC posts know the place**: the meeting greeting,
  its Guild follow-up and the NPC post carry both the zone and the subzone
  description in roleplay mode, and the Guild posts are no longer told not
  to name the place they are about.
* **The party talks about a General speaker, not to them**: party reactions
  to a bot's General line no longer answer its author, who cannot hear
  party chat (#84, thanks Vladimir37).

### 2026-10-26 - Location Topics and Universal Topic Pools

* **No more talk about things that are not there**: the random topics
  for in-world speech used to assume weather, places and lives the game
  never tracks, so a bot could greet the first snow in a jungle, worry
  about its garden fence in a forest camp, or mention the market and the
  ruins outside a town that has neither. The roleplay, proximity, Guild
  roleplay and bot-question pools now hold only subjects that fit any
  speaker anywhere, and player-side subjects ("bio break", leveling,
  professions) no longer reach roleplay bots.
* **Topics tied to the place**: every open-world zone, dungeon and raid
  has its own topic list (about 5,350 topics). The prompt names the place,
  says the subject belongs to it and carries its description. Roleplay
  party chatter and bot questions, roleplay General chatter, roleplay raid
  idle chatter and proximity scenes (NPCs in both modes) use them. Party
  topics need the player and every speaking bot in the same zone or
  instance. Guild chat, battlegrounds and arenas do not use them.
* **New settings**: `LLMChatter.LocationTopics.Enable`,
  `LLMChatter.LocationTopics.Chance` (default 40, threads off) and
  `LLMChatter.Threads.LocationTopicWeight` (default 40, below the persona
  weight of 60, so fresh subjects stay mostly persona-driven). Bridge restart
  only; no worldserver rebuild. The module's built-in chance before the
  config is read now matches the 40 default too.
* **The Scarlet Enclave** (the death knight start area) now has a zone
  name and description in all five languages (#84, thanks Vladimir37).

### 2026-10-26 - Chatter Fixes

* **Replies to a player addressing an NPC by name are no longer lost**:
  a short proximity reply that began with an action (`*wipes the bar*`)
  was measured with the action included, failed the length check twice
  and was dropped. The action does not count any more, since it is sent
  as a separate emote, and a reply that is still too long after its
  repair is shortened instead of dropped.
* **Actions start lowercase**: the game shows the bot's name before an
  emote, so "Giggles" read as "Veliana Giggles". Actions now always begin
  with a lowercase letter, with or without asterisks.
* **Proximity scenes describe the subzone**: `/say` scenes and replies now
  carry both the zone and the subzone description. With a worldserver that
  does not send `area_id` yet, the subzone is found by its name.
* **PvP reactions know the enemy**: in roleplay mode, Guild and General
  kill and death reactions include the other fighter's people-and-calling
  lore note, not only the speaker's.
* **Varied NPC opinions**: the Guild NPC-encounter prompt no longer lists
  ready-made verdicts ("helpful, odd, overpriced, worth a visit") that the
  model kept repeating. Each prompt picks one angle to react from.
* **Single-line zone descriptions**: `ZONE_FLAVOR` texts in English and the
  four translations are now single lines, like the subzone descriptions
  (#84, thanks Vladimir37).

### 2026-10-26 - Rewritten Location Lore and Wider Place Context

* **New zone and subzone descriptions**: all subzone texts were rewritten
  from Wowpedia for the 3.3.5 timeline, in the world's voice and without
  quest spoilers. The old texts were generated from the area name alone;
  more than half were in the first person and many were simply wrong.
  Unreachable and never-built areas now have no text, so their prompts
  fall back to the zone description.
* **Every real zone has a description**: `ZONE_FLAVOR` was rebuilt from the
  new zone texts and grew from 64 to 98 zones, adding Alterac Mountains,
  Dragonblight, Eversong Woods, Ghostlands, Stonetalon Mountains,
  Wintergrasp, the seas and the small connecting zones. Arriving in a zone
  and the Guild zone topic now use the full zone description.
* **Higher prompt-token cost**: zone descriptions are about twice as long
  as before (median about 270 to 590 characters), and more prompts now
  carry a zone or subzone description, so prompts that include them cost
  noticeably more input tokens. On a paid API, lowering
  `LLMChatter.LocationContext.EventChance` reduces it for party reactions
  and proximity scenes (0 leaves the descriptions out there, except in
  proximity scenes with a location topic).
* **Instance lore rewritten**: dungeon, raid and battleground descriptions
  no longer carry game commentary ("the culmination of Wrath of the Lich
  King", "loot-focused"). The five arenas, Strand of the Ancients and Isle
  of Conquest now have lore, and party chatter in those battlegrounds is
  treated as battleground chatter.
* **Translations**: the new zone, instance and battleground texts are
  translated into Russian, French, German and Spanish, with official
  localized place names.
* **More prompts know where they are**: proximity `/say` scenes, guild
  meeting and NPC-encounter posts, boat and zeppelin arrivals, and
  roleplay party reactions in the open world (kills, deaths, wipes, corpse
  runs, quests, join greetings) now get the subzone or zone description.
  The party reactions and outdoor proximity scenes roll
  `LLMChatter.LocationContext.EventChance` so short lines do not always
  carry long lore; a proximity scene whose topic is tied to the place
  always gets both descriptions.
* **Guild chat about the subzone**: an idle Guild line can now be the
  speaker's opinion of the subzone it stands in, together with its zone
  (`LLMChatter.GuildChatter.SubzoneTopicChance`).
* **Fixes**: a normal-mode party reply no longer receives roleplay subzone
  lore, a nearby-object comment falls back to the zone description when the
  subzone has none, and normal-mode instance prompts name the instance
  instead of calling every instance a dungeon.
* **New settings**: `LLMChatter.LocationContext.EventChance` and
  `LLMChatter.GuildChatter.SubzoneTopicChance`. The proximity, guild idle and
  transport events carry new payload fields, so this needs a worldserver
  rebuild as well as a bridge restart (#84, thanks Vladimir37).

### 2026-10-25 - Correct Pronouns for Party Members

* **Bots no longer call everyone "he"**: party prompts gave the speaking
  bot its own gender but named the other party members, the real player
  and battleground players by name only, so bots defaulted to he/him
  when talking about someone else. Party prompts (event reactions,
  replies, conversations, emote, screenshot and General relay lines) now
  state the gender of each party member and the player. Battleground
  prompts state it for the flag carriers and node takers they name, and
  multi-bot conversations describe each speaker as female or male. No
  new settings and no rebuild needed.
* **General channel genders**: ambient General chatter, world-event,
  loot and cached party lines never knew the speaker's gender, and bots
  talking in General had no gender for each other or for the player they
  answered. Speakers now carry their gender, every General conversation
  states who is female or male, and replies to a player state the
  player's gender and that of the others in the exchange. Gossip about
  another bot, zone intrusion yells and the Guild Master in guild-praise
  topics include gender too.
* **Guild chat genders**: in roleplay mode Guild prompts described every
  speaker without gender. They now include it, and Guild prompts state
  the genders of the online guildmates, recent Guild chat speakers,
  people named in the session memory, the officer behind a rank change,
  the guildmates a newcomer answers and the player met in the world.
* **Proximity, emote, duel and event genders**: the bot an emote is
  aimed at, nearby fighters and duellists, the open-world PvP enemy, the
  adventurer a boss addresses, Arathi Basin node takers and the player
  in stored memories now come with their gender. NPC-voiced proximity
  lines describe the player in plain in-world terms, prompts listing
  unnamed bystanders ask for names instead of pronouns, and cached heal
  lines never guess their target's gender.
* **NPC genders (needs a worldserver rebuild)**: the server now sends
  the gender of nearby NPCs and bots, NPCs answering in /say, creatures
  the player emotes at, NPCs met by guild members and bosses, so prompts
  state it when the model has one. NPCs no longer show "gender:
  unknown", and nearby characters sharing a name get no gender rather
  than a wrong one. NPCs gossiped about in General use their world model
  gender when it is unambiguous (no rebuild needed for that part). Guild
  trainer rumors still name trainers without gender.

### 2026-10-22 - Less Repetitive Boss Talk in Idle Chatter

* **Boss names join only some idle party prompts**: in dungeons and
  raids every idle party prompt used to list the same first six bosses
  in alphabetical order, which invited bots to name-drop them again and
  again. Now each idle prompt includes the list only on a roll, as a
  random pick of up to six bosses, so large instances such as Blackrock
  Depths show different bosses over time. The dungeon itself is always
  in the prompt, and dungeon-entry and spell-reaction lines are
  unchanged.
* **New setting**: `LLMChatter.GroupChatter.IdleBossContextChance`
  (default 40, quieter preset 25). It does not change how often bots
  talk.

### 2026-10-22 - Dungeon Finder Entry Lines Fix

* **Dungeon entry lines no longer go missing in new groups**: when a
  Dungeon Finder group formed, the dungeon-entry reaction could reach
  the bridge before the group's bots were set up and was dropped as if
  the group had disbanded; the 5-minute entry cooldown then also hid
  the line on re-entry. A group event that arrives during setup is now
  retried for a short while instead. Events for groups that are really
  gone are still dropped, now with a log line.
* **New settings**: `LLMChatter.Bridge.GroupSetupGraceSeconds`
  (default 30, 0 turns the retry off) and
  `LLMChatter.Bridge.GroupSetupRetrySeconds` (default 3).

### 2026-10-22 - Dungeon Boss Names Fix

* **Bots know the dungeon's bosses again**: since 2026-09-09 the boss
  lookup failed with a MySQL error (1250) in every dungeon and raid, so
  group chatter, spell reactions and dungeon-entry lines never got the
  boss names. The query is fixed, and bots once more mention bosses such
  as Edwin VanCleef or King Gordok when the group is inside (#82, thanks
  Vezajin).

### 2026-10-19 - Non-English Chatter Crash Fix

* **No more worldserver crash with a non-English `LLMChatter.Language`**:
  with enUS server DBCs (as mod-playerbots requires) and a language such
  as `DE`, the first General-channel message aborted the worldserver
  (`channelName.length() > 0`), and the undelivered message crashed it
  again on every restart (#83). General channel names now always follow
  the worldserver's DBC locale, as the core's own channels do, so bots
  join and speak in the same General channel as players while still
  chatting in the configured language. A General message whose channel
  cannot be resolved is dropped as `general_channel_unresolved` instead of
  crashing or retrying forever.
* **Zone names for nearby-object chatter**: zone and subzone names now
  fall back to English when the server DBCs have no entry in the chatter
  language, instead of reaching the prompt empty.

### 2026-10-18 - Any OpenAI-Compatible Server

* **Use any server that speaks the OpenAI API**: the new
  `openai_compatible` provider works with local llama.cpp, vLLM, LM Studio
  or Ollama's `/v1` endpoint, and with hosted services that offer the same
  API. Set `LLMChatter.OpenAICompatible.BaseUrl`, the model ID your server
  lists, and a key only if it needs one. Unlike pointing the OpenRouter
  settings at another host, it sends no OpenRouter headers or reasoning
  options. It also works for `LabelModel` and as a separate
  `QuickAnalyze.Provider`. A missing URL or model stops the bridge with a
  clear message instead of quietly using another provider.
* **New settings**: `LLMChatter.OpenAICompatible.BaseUrl` and
  `LLMChatter.OpenAICompatible.ApiKey`.

### 2026-10-18 - OpenRouter Structured Output Fix

* **Structured output now works with non-reasoning OpenRouter models**:
  with `LLMChatter.OpenRouter.ReasoningEffort = none`, models such as
  GPT-4o-mini, Llama 3.1 8B, Mistral Nemo or Qwen3 instruct answered every
  structured request with "No endpoints found that can handle the requested
  parameters", so those bots stayed silent. The bridge now retries once
  without the reasoning setting, keeping the JSON schema, and remembers it
  for that model. A real reasoning effort is never dropped; the log now
  says which setting to change instead.

### 2026-10-17 - Startup Config Listing

* **The bridge shows the settings it loaded**: at startup it now lists every
  setting from the active config, grouped under the config file's own section
  headings with the values lined up, so you can confirm a value without
  opening the file. API keys and the database password show only as set or empty,
  which keeps the log safe to share.

### 2026-10-16 - Localization, Battleground, and Prompt Fixes

* **Female characters are addressed as female**: in languages that inflect
  verbs and adjectives for gender, bots fell back to masculine forms no matter
  who they were talking to or about. They now match the character's actual
  gender, and past-tense verbs about themselves get the same treatment.
* **Official names instead of invented ones**: boss names, creature names, NPC
  titles and quest names are now looked up in the client's own localized data
  before they reach the prompt, and a bot with no localized name in hand keeps
  the English one instead of sounding it out. No more coining "Дурнхольд"
  where the game says "Дарнхольд".
* **Localized world flavor**: zone, dungeon and battleground flavor text is now
  written in Russian, French, German and Spanish instead of being fed to the
  model in English.
* **The bridge no longer idles at full CPU**: with nobody online it kept
  re-opening database connections and polling flat out, burning a core for
  nothing. It now waits between polls and only does the work it has work for.
* **Two bridges can't fight over the same server**: starting a second bridge by
  hand while one was already running doubled every reply and every database
  write. The second one now notices and refuses to start.
* **Names with no id in the event follow the chatter language too**: spell,
  achievement, title, race and faction names are carried as text rather than
  as an id, so the bridge has nothing to look them up by. They are now
  resolved against `LLMChatter.Language` in C++ as the event is built, which
  is the only resolution those names get. A renamed pet keeps the name its
  owner gave it rather than being replaced by its species.
* **New settings**: `LLMChatter.RuntimeDir` chooses where the bridge keeps its
  single-instance lock (empty auto-detects, which matters because the Docker
  setup mounts the tools directory read-only), and
  `LLMChatter.Bridge.ActivePollIntervalSeconds` sets how quickly the bridge
  picks up work while players are online, with the slower
  `PollIntervalSeconds` applying only once the server is idle.

### 2026-10-11 - Clang Build Fix for Arathi Basin Chatter

* **Build fix**: `LLMChatterAB.cpp` failed to compile on Clang before 16
  ("'audience' in capture list does not name a variable"), because a
  lambda captured a structured binding by name. It is now copied through
  an init-capture; behavior is unchanged, and GCC builds were never
  affected.

### 2026-10-11 - Second Model by Call Label

* **Label routing**: `LLMChatter.LabelModel` sends the calls whose label
  matches `LLMChatter.LabelModel.Labels` (comma-separated, with `*` and
  `?` wildcards, for example `group_*,reaction_*,general_player_msg`) to
  a second model on the same provider. All other calls keep
  `LLMChatter.Model`. Both keys are empty by default, so nothing changes
  unless they are set.
* **Health check**: When both keys are set, the startup health check
  live-tests the second model on its own "LabelModel connectivity" line.

### 2026-10-11 - Names for Custom Races

* **Custom races**: Races outside the original ten (for example from a
  custom `ChrRaces.dbc`) are now named instead of "Unknown". The
  worldserver writes every ChrRaces name to the new
  `llm_chatter_race_names` table at startup, and the bridge reads it for
  races it does not know. The original ten keep their names, and a
  faction is still decided only from the race ID.
* **Upgrade**: Apply `data/sql/characters/updates/20261010_race_names.sql`
  to the characters database before starting the updated worldserver.

### 2026-10-10 - Configurable Reply Delay to Player Messages

* **Reply delay**: The pause before a reply to a player message in General
  or party chat is now configurable with `ResponsiveDelayMin` and
  `ResponsiveDelayMax` (milliseconds). The defaults stay 4000 and 8000, so
  nothing changes unless they are set. Guild replies keep their own
  `GuildChatter.PlayerReplies.FirstDelay` timing.

### 2026-10-10 - Configurable Memory Recall Count

* **Recall count**: How many memories a bot recalls about the player is
  now configurable: `Memory.RecallCount` for greetings, replies to the
  player and bot questions, and `Memory.IdleRecallCount` for idle chatter
  (1-10). The defaults stay 3 and 2, so nothing changes unless they are
  set.

### 2026-10-10 - Quieter Preset for the New Guild Events

* **Quieter preset**: The new Guild event lines are rarer in
  `mod_ll_chatter_quieter.conf.dist`: NPC remarks wait 2400 s per guild and
  12 h per bot and NPC, a bot reports PvP kills at most every 600 s, meet
  greetings repeat at most every 8 h per pair, joins, rank changes and
  MOTD changes get a reaction 70% of the time from at most 2 / 2 / 1 bots
  with a 50% chance of a reply back, and General join announcements get
  one responder. The default preset is unchanged.

### 2026-10-10 - No Truncated Chat Lines

* **Whole lines**: Guild event lines (member events, NPC remarks, meet
  follow-ups, PvP) and Guild login greetings are no longer cut at their
  character target. The length is asked for in the prompt and a line that
  runs over it is delivered whole; only the client's 255-character chat
  limit is enforced, at a sentence end, and item links are never split.
* **Boss and NPC yells**: Long proximity yells keep whole sentences instead
  of being cut at 177 characters with "...".
* **Brief party replies**: A reply that overshoots its brief length band
  keeps its first complete sentence when that fits, otherwise it is
  delivered whole rather than cut to a few words. A long line no longer
  drops a brief party conversation.

### 2026-10-10 - Faction From the Race ID in One Place

* **One faction list**: A race's faction is now decided from its race ID
  in one place (`ALLIANCE_RACE_IDS` and `HORDE_RACE_IDS` in
  `chatter_constants.py`). The faction-scoped zone and General history
  filters, the battleground flag-carrier check and the Guild speaker check
  all use it instead of their own lists.
* **Custom races**: A server that adds races through `ChrRaces` lists
  their IDs once. The ten original races behave exactly as before.

### 2026-10-10 - Themed Topics and Rumors

* **Themed subjects**: Idle guild, General and party chatter can pick a
  subject from the speaking bot's faction, race or class (priests split
  into Light and Shadow by spec). Faction subjects offer views often
  heard in the bot's faction; how far the bot shares them is left to its
  personality.
* **Rumors**: Guild and General can share rumors about expansions,
  dungeons, raids, locations, regions and trainers. Rumors take turns
  between the real listeners, so a guild or zone with very different
  levels still hears rumors for each of them: each one fits its target
  listener's level and completed content, and rumors that suit more
  listeners are preferred. A dungeon rumor lasts until the listener
  completes the dungeon or outlevels its Dungeon Finder range or its
  expansion. Rumors and faction stories are told as hearsay, never as
  the bot's own experience or something that just happened, and name
  only real, spawned trainers.
* **Conversation threads**: While threads are on, a themed subject is one
  more fresh-subject source (`Threads.ThemedTopicWeight`) offered with the
  usual soft nudge. The per-channel chances only apply while threads are
  off. Candidates are prepared before the thread lock is taken. A turn
  uses either a guild topic (MOTD, zone, guild praise or discussion) or a
  themed subject, never both; the guild topic comes first.
* **Race and class notes**: The speaker's identity in Guild chat prompts
  gets a short lore note for their race and calling
  (`RaceClassNotes.Enable`).
* **Configuration**: `ThemedTopics.*` (including the trainer rumor level
  bands and `OwnTrainerChance`), `Threads.ThemedTopicWeight` and
  `RaceClassNotes.Enable`.
* **Upgrade**: Apply
  `data/sql/characters/updates/20261002_themed_topic_audience.sql`,
  rebuild the worldserver and restart the bridge.

### 2026-10-10 - Open-World PvP Reactions

* **Guild PvP lines**: A lone guild bot that kills an opposing-faction bot
  may tell its guild, and a bot killed by one may tell its guild or, if
  that does not happen, its zone's General channel. Nothing is queued
  unless a real player can read it.
* **Thread safety**: The kill hook runs on a map thread and only records
  the facts of the kill; the next world update checks the readers, the
  guild conversation and the cooldowns and queues the line.
* **Message flow**: Guild PvP lines give way to a real player's
  conversation with the guild, both when queued and at delivery (the
  login welcome alone does not count). The General line follows the
  General zone pacing. At delivery a line is dropped if its bot has left
  the guild or zone it was written for, or no real player there can read
  it any more.
* **Personality first**: The prompts offer a range of reactions instead
  of a mood, and the enemy's lore in party prompts is optional colour,
  not a required jab. A small level gap is described as similar
  experience, not as an even fight.
* **Faction context**: Party kill and battle-cry prompts against enemy
  players name both factions, taken from the server's teams rather than
  race names, and, in roleplay, the enemy's race outlook and class
  calling. Battleground kill prompts name the fallen enemy's race and
  both sides.
* **Configuration**: `GuildChatter.PvpKill.*` (including a per-guild
  `GuildCooldown`), `GuildChatter.PvpDeath.*`, `GeneralChat.PvpDeath.*`
  and `PvpDeath.VictimCooldown`.
* **README**: Each migration has its own `mysql` command again.
* **Upgrade**: Apply
  `data/sql/characters/updates/20261002_guild_pvp_events.sql`, rebuild
  the worldserver and restart the bridge.

### 2026-10-10 - Guild World Events

* **Meet greetings**: A guild bot that runs into a real guildmate in the
  open world waves and greets them in `/say`, and may mention the meeting
  in Guild chat afterwards. The greeting is checked again at delivery
  (same map, range, visibility, line of sight, and both still in the
  guild they met as); a brief range or sight miss is retried for up to 8
  seconds, and the line is dropped with a reason if the player has moved
  on. The Guild post is stored on hold from the start, waits until the
  greeting was spoken, is cancelled if it was dropped, and never reaches
  a guild the bot has since left. It names the place without guessing
  what the guildmate is doing there.
* **Join announcements**: A bot that joins a guild may tell its zone's
  General channel, and zone bots react. The announcer always speaks first,
  and the lines follow the General zone pacing.
* **NPC encounters**: A guild bot near a friendly service NPC it can see
  tells the guild what it thinks of them.
* **Message flow**: NPC posts and meet follow-ups give way to a real
  player's conversation with the guild, both when queued and at delivery.
  The login welcome alone does not count as a conversation.
* **Personality first**: The prompts offer a range of reactions instead of
  a mood.
* **Reply hold**: The meet greeting uses the short reply hold
  (`LLMChatterReplyHold.cpp`, `ProximityChatter.ReplyHoldMs`): a standing
  bot waits for its own greeting, a moving bot keeps moving.
* **Configuration**: `GuildChatter.MeetGreeting.*` (including
  `FollowUpDelayMin`/`Max`; `CooldownHours` capped at 24),
  `GuildChatter.WorldScanInterval`, `GuildChatter.JoinZoneAnnounce.*`
  (including `DelaySeconds`) and `GuildChatter.NpcEncounter.*` (including
  `PairCooldownHours`).
* **Upgrade**: Apply
  `data/sql/characters/updates/20261002_guild_world_events.sql`, rebuild
  the worldserver and restart the bridge.

### 2026-10-10 - Guild Member Events

* **Join greetings**: When a guild with an online real player gains a
  member, one to three Guild bots react to the newcomer. Joins close
  together share one event, and a newcomer who is a bot may answer.
* **Rank changes**: In-game promotions and demotions are commented on once
  the guild has been quiet for `RankChange.DebounceSeconds`. The prompt
  names the old and new ranks. Members who just joined are left out.
* **MOTD comments**: A new MOTD gets one or two reactions, quoting it as a
  note from the officers and never as instructions.
* **Personality first**: The prompts offer a range of reactions instead of
  a mood, and each bot reacts in its own personality and tone.
* **Own C++ file**: The batching and hooks live in
  `LLMChatterGuildMembers.cpp` with their own `GuildScript` and
  `WorldScript`. The lines are ambient Guild Chat and are not recorded as
  replies to the player.
* **Player conversations come first**: Guild news waits while a real
  player is talking in Guild (`MemberEvents.MaxDeferSeconds`, then
  dropped), lines queued before the player spoke are dropped at delivery,
  and the events rank below replies to the player.
* **Link-safe lines**: Shortened lines never cut through an item link or
  placeholder, including bare `|H...|h` links.
* **Configuration**: `GuildChatter.JoinGreeting.*`,
  `GuildChatter.RankChange.*`, `GuildChatter.MotdComment.*` and
  `GuildChatter.MemberEvents.*` (including `MemberEvents.MaxDeferSeconds`).
* **Upgrade**: Apply
  `data/sql/characters/updates/20261002_guild_member_events.sql`, rebuild
  the worldserver and restart the bridge.

### 2026-10-10 - Guild Names in Party Relay Conversations

* **Party relay conversations**: When several party bots discuss a line
  they heard in General, the speaker roster now names each bot's guild
  (`of the guild "Red Death"`), like the other party prompts. The guild
  was already loaded for these bots but never shown.

### 2026-10-10 - Guild Identity and Context

* **Guild Information and MOTD**: Every Guild prompt quotes the guild's
  Guild Information text as background. Idle Guild lines may talk about
  the MOTD (`GuildChatter.MotdChance`), the speaker's zone
  (`GuildChatter.ZoneTopicChance`) or the zone at this hour and in this
  weather (`GuildChatter.ZoneWeatherTopicChance`, skipped when the weather
  is unknown). When conversation
  threads are on, these subjects are only offered as the thread's pool
  topic, so the thread weights still apply.
* **Guild names everywhere**: Bot and player descriptions name the
  character's guild in party, General, proximity, emote and screenshot
  prompts. Bots that share the real player's guild are told so, in
  unprompted proximity `/say` lines as well as replies.
* **Real player description**: Prompts that address the real player
  describe their race and class; roleplay adds the race outlook and class
  calling, with priests split into Light and Shadow by the active spec.
  Proximity prompts with an NPC speaker get a neutral in-world line
  instead of a "real player" one.
* **Guild talk in General**: General conversations may compare the
  speakers' guilds (`GuildChatter.GeneralDiscussionChance`) and guilded
  bots may talk about their guild and Guild Master, in their own way
  (`GuildChatter.GeneralPraiseChance`,
  `GuildChatter.GeneralPraiseMasterChance`).
* **Upgrade**: Rebuild the worldserver (emote payloads carry player and
  target guids; the guild idle payload carries the zone weather) and
  restart the bridge. No database migration is needed.

### 2026-10-10 - Standalone Chat Fixes

* **Talents**: `get_character_talents()` joined `acore_world.talent_dbc`,
  which is empty by default, so every character looked talentless and
  every priest was a Light Priest. It now maps `character_talent` spells
  through the bundled `tools/talent_data.json` (generated from `Talent.dbc`
  and `TalentTab.dbc` by `tools/generate_talent_data.py`, loaded by
  `tools/talent_data.py`). `class_style()` (`chatter_class_style.py`)
  splits Light and Shadow priests by the active spec.
* **Emojis**: `strip_emojis()` covers every emoji block plus the invisible
  variation selectors, joiners, keycaps and flag tags that used to survive
  as stray characters in game chat. It runs in `cleanup_message()` and
  again when a line or cached reaction is written; a line that was only
  emojis is not sent.
* **Links**: Item and spell links whose names contain a colon (such as
  "Power Word: Fortitude") are no longer cut off, and long messages are
  never shortened through a link.
* **Late party bots**: A bot that logs into a group with a real player
  online after the 120-second rejoin window is now registered (traits
  restored silently, no greeting). Before, such bots stayed silent for the
  whole session.
* **Reply hold**: A standing bot you emote at, or address with a `/say`
  emote, waits for its reply (`ProximityChatter.ReplyHoldMs`, default 4
  seconds, `0` disables) and turns to you when facing is enabled. A moving
  bot keeps moving. The hold never shortens the bot's own AI delays and
  ends when the bot enters combat or its own queued reply is delivered or
  dropped; a late reply to an earlier emote at the bot does not end it.
* **Roleplay wording**: Trade offers speak as people in the world with
  prices in coins written as words; level-ups say the character grew
  stronger in their calling (Shadow and Light priests apart) instead of
  naming a level, and leave the reaction to the speaker's persona;
  roleplay prompts forbid player and trade slang. Digits left in a trade
  line, including grouped ones such as "1,500", are spelled out only when
  the chatter language is English.
* **Configuration**: `ProximityChatter.ReplyHoldMs`.
* **Upgrade**: Rebuild the worldserver and restart the bridge. No database
  migration.

### 2026-10-08 - Claude Haiku 5.5 Compatibility

* **Parameter recovery**: When an Anthropic model explicitly rejects
  `temperature` (as `claude-haiku-5-5` does) or the configured `thinking`
  mode, the bridge drops that field, retries, and remembers the correction
  for that model until restart. Other errors are not retried.
* **Thinking blocks**: Read only text blocks from Anthropic responses.
  Models that think by default can return a thinking block first, which
  crashed free-text calls such as bot backstories.
* **New settings**: `LLMChatter.Anthropic.Thinking` (default `disabled`)
  stops default thinking from using up short chatter budgets, which left
  replies empty. `LLMChatter.Anthropic.MaxTokensMultiplier` (default `1`)
  scales Anthropic output budgets. The bridge, the startup health probe
  and the host screenshot agent all apply both through one shared request
  builder.
* **Upgrade**: Optionally add the two new keys from the `.conf.dist`
  templates to your config; when they are absent, nothing extra is sent.
  Restart the chatter bridge (and the screenshot agent if used). No
  database migration, compilation or worldserver restart is needed.

### 2026-10-06 - LF Line Endings

* **Repository**: Add `.gitattributes` forcing LF line endings, so
  checkouts on Windows with `core.autocrlf` enabled no longer write CRLF
  files that break shell scripts in Linux builds. Committed files were
  already LF; no code, configuration or database changes.

### 2026-10-04 - Playerbot Core Compatibility

* **Bot identification**: Use headless sessions to identify playerbots
  after upstream removed `WorldSession::IsBot()`. Preserve the existing
  AI fallback and treatment of player-controlled self-bots.
* **General channel membership**: Replace the removed
  `Player::IsInChannel()` calls with a shared, read-only check of the
  player's joined channels. Eligibility and delivery require membership
  in the exact channel; eligibility continues searching past matching
  channels the bot has not joined. No core patch is required.
* **Documentation**: Explain the membership helper in the architecture
  guide and remind users in the README to keep both upstream dependencies
  up to date as chatter is frequently re-aligned with them.
* **Upgrade**: Update AzerothCore's Playerbot branch and mod-playerbots
  together, then rebuild, install, and restart worldserver. Older cores
  without `WorldSession::IsHeadless()` are no longer supported. This
  chatter fix adds no database migration or configuration changes.

### 2026-10-04 - Structured Output Setup Guide

* **README**: Recommend structured output on compatible endpoints and
  explain its formatting reliability, on/off behavior, model requirements
  and handling of rejected responses.
* **Dependencies**: Document automatic installation for the Docker bridge,
  separate host screenshot-agent requirements, the missing-validator error,
  and the Python process restarts needed to enable or disable the feature.

### 2026-10-03 - Optional Native Structured Output

* **Global switch**: Add `LLMChatter.StructuredOutput.Enable`, default `0`,
  for JSON generation across Anthropic, OpenAI, Google, OpenRouter and
  Ollama, including analysis, memory and host screenshot vision.
* **Strict responses**: Enabled calls request a native schema and reject
  incomplete, refused or invalid output before existing parsers. Repairs
  retain their schema; unsupported formats never silently fall back to text.
  Farewell and identity prose remain explicit free-text calls.
* **Diagnostics**: Report requested mode and resolved targets, categorized
  failures and periodic repeat counts. Optional request logs include schema,
  completion and validation details. Host vision diagnostics use its normal
  logger, without image payloads or writes to the bridge's JSONL path.
* **Upgrade**: Install updated `tools/requirements.txt` (adds `jsonschema`)
  in bridge and host environments; enabled startup checks for the validator.
  Restart the affected Python processes
  to load the setting. No rebuild, migration or worldserver restart.
  Enable only after checking every configured JSON endpoint's capability;
  return the flag to `0` and restart those processes to restore legacy mode.

### 2026-10-03 - Screenshot Cycle Diagnostics

* **Host agent logging**: Show each cycle's randomized wait and next
  check time, capture and proximity rolls, foreground-window checks,
  Party recipients, and server preflight approval or rejection.
* **Capture pipeline**: Report image size, capture and vision durations,
  Party deduplication and observation publication. Successful publication
  is explicitly distinct from NPC generation and speech delivery.
* **Upgrade**: Restart the host screenshot agent. No rebuild, database
  migration or server config reload is required.

### 2026-10-03 - Revert Leaked-Field Parser Workarounds

* **Chat parsing**: Remove the leaked `emote`, `action` and `thread`
  field stripping and the bare thread report cleanup added earlier
  today. The heuristics did not handle the range of malformed output
  some models return and will be replaced by structured output. The
  `BotSpeakerCooldownSeconds` default of 120 is unchanged.
* **Upgrade**: Restart the chatter bridge. No rebuild or database
  migration is required.

### 2026-10-03 - Screenshot Proximity and Private Metadata Cleanup

* **Nearby NPC screenshot reactions**: Optionally trigger NPC statements
  or conversations from the same visual observation used by Party.
  Party and proximity are independent, and solo players are supported.
  Requires an explicit `Screenshot.BoundAccountId`; proximity defaults
  to disabled with a 30% chance after the existing capture-cycle roll.
* **Live scene validation**: Server preflight checks nearby NPC eligibility
  within the configured proximity scan radius. Session, map, instance,
  movement and NPC eligibility are rechecked before delayed delivery.
  Existing proximity conversation pacing and ambient limits apply.
* **Visual grounding**: NPCs react in-world to the supplied surroundings
  without unrelated random topics or identifying speakers from pixels.
  Ordinary proximity weather handling is unchanged.
* **Screenshot diagnostics**: Distinguish chance-roll skips, missing
  account binding, server rejection and preflight expiry instead of
  reporting every skipped cycle as having no recipients.
* **Private JSON cleanup**: Remove complete trailing bare thread reports
  and the opening brace of wrapped response metadata from dialogue.
  Preserve unrelated objects, incomplete JSON and ordinary quoted labels.
* **Upgrade**: Apply
  `data/sql/characters/updates/20261003_screenshot_proximity.sql` to the
  characters database, regenerate CMake for the new source, rebuild and
  install worldserver, and restart the chatter bridge and screenshot
  agent. Configure the account binding and opt-in proximity setting, then
  reload server config. Fresh installations include the mailbox table.

### 2026-10-03 - Chat Parsing and Ambient Speaker Pacing

* **Chat parsing**: When the model writes its `emote`, `action` or
  `thread` fields inside the message text, cut them off before delivery
  in single replies, truncated replies and conversation lines.
  Previously the raw JSON could appear in General chat. Only a trailing
  block that is valid JSON made of those fields is removed; quoted
  labels in normal speech are kept.
* **Ambient speaker pacing**: Set `BotSpeakerCooldownSeconds` to 120
  seconds in both the normal template and quieter preset, down from
  900. This reduces long silences between a bot's ambient turns;
  party chat and event reactions are unaffected. Existing configurations
  retain their explicit value.
* **Upgrade**: Restart the chatter bridge. No rebuild or database
  migration is required.

### 2026-10-03 - Screenshot Vision Hardening

* **Vision model**: Recommend and default to `gpt-6-luna` for screenshot
  analysis. It accepts image input and costs less than `gpt-4o-mini`.
  Existing configurations keep their explicit `VisionModel`.
* **In-character conversations**: Roleplay screenshot conversations now
  carry the shared in-character voice guidance, matching single comments.
* **Real-player grouping**: Without `BoundAccountId`, the screenshot agent
  only picks bots whose group has an online real player, using the same
  rule as the bridge.
* **Config parsing**: The screenshot agent reuses the bridge's config
  parser, so a BOM or non-UTF-8 characters no longer stop it at startup.
* **Clean shutdown**: Pressing Ctrl+C stops the screenshot agent with a
  log line instead of a Python traceback.
* **Documentation**: The README and the screenshot defaults table now
  match the configuration templates, and the duplicate
  `Screenshot.DBHost` entry is gone.
* **Upgrade**: Restart the chatter bridge and the host-side screenshot
  agent. No rebuild or database migration is required.

### 2026-10-02 - Model Compatibility, NPC Facing and Responsive Chatter

* **Model capabilities**: Use one ordered capability table for OpenAI
  request parameters and reasoning-token budgets. GPT-6 Luna and GPT-6 Sol
  honor explicit `none` reasoning without inflating the output budget;
  other reasoning models keep conservative fallbacks and parameter-rejection
  recovery. OpenRouter and fine-tuned model names share the resolver.
* **NPC facing safety**: Only rotate creatures with idle default and current
  movement and an empty or idle active movement slot. Wandering and
  patrolling NPCs can still speak and emote without having their movement
  replaced by a facing spline. Bot behavior is unchanged. This does not
  repair movement interruptions caused by stock NPC scripts.
* **Screenshot reactions**: Treat scene descriptions as background for
  personal reactions rather than listing visible objects. Preserve scene
  atmosphere, prefer recognized visual time of day over clock context,
  and frame roleplay conversations as the speakers' surroundings.
* **General reply cooldown**: Align both configuration templates, the server
  fallback and the bridge's displayed default at 3 seconds per zone and
  faction. Previously the normal template and fallback used 0, while the
  quieter preset used 30. Set 0 to disable throttling.
* **Upgrade**: Rebuild worldserver for the NPC-facing change and restart the
  chatter bridge for Python changes. Existing configurations retain their
  explicit cooldown; set it to 3 and run `.reload config` to apply the new
  value. No database migration is required.

### 2026-10-02 - Arathi Basin Objectives and Battleground Arrival Variety

* **Arathi Basin objectives**: Observe claims, assaults, counter-claims,
  defences and completed captures separately. Batch recent base changes
  into one reaction, retain pending observations across failed chance
  rolls, and credit banner interactions only when the actor is verified.
* **Raid-wide base announcements**: All AB node transitions, including
  state-only updates, use battleground chat without a Party copy. Humans
  in different subgroups of the same raid no longer create duplicate
  announcements for the same node revision.
* **Grounded objective context**: Score milestones and objective-status
  chatter use observed ownership, income and verified score targets.
  Combat and social messages do not inherit unrelated base snapshots.
  Team-relative prompts distinguish contested bases from held bases.
* **Delivery freshness**: Match identity, team, group, event age and AB
  objective revisions are checked before delivery. Random battleground
  queues retain their actual map identity. BG history excludes dropped
  messages and is scoped to the appropriate match and audience.
* **Independent arrival greetings**: Select one battleground-wide greeting,
  with a 50% chance of a second, independently of a uniform 0–3 Party
  greetings. Available subgroup bots cap each count; a bot may speak once
  in each channel. Generation and delivery checks still apply.
* **Conversational replies**: General and Guild replies judge whether the
  exchange is still open from its context. Brief or declarative messages
  no longer imply that the player wants silence; uncertain cases favor a
  short acknowledgment while keeping reply length a separate decision.
* **Configuration**: Added AB observation, batching, milestone, status and
  freshness controls. Arrival controls are now `ArrivalGreetings.Enable`,
  `ArrivalRaidSecondChance`, `ArrivalPartyMin` and `ArrivalPartyMax` under
  `BGChatter`. They replace `ArrivalGreetingMin`, `ArrivalGreetingMax` and
  `ArrivalBGChannelGreetings`; migrate old overrides, including disables.
* **Upgrade**: Rebuild worldserver for the AB changes and restart the
  chatter bridge. No database migration is required.

### 2026-10-01 - Shared Chat Profiles and More Natural Player Replies

* **Shared bot profiles**: General speakers create missing traits, tone and
  backstory before generating speech and reuse saved profiles afterward.
  Guild members receive the same profile preparation through bounded
  background scans while a real guildmate is online; selected Guild
  speakers also fill missing fields before speaking. Existing profile
  fields are preserved, with retries for incomplete generation.
* **Consistent persona context**: General and Guild prompts include each
  selected speaker's traits and tone. In roleplay mode, each speaker has
  an independent 25% chance of including their backstory, configurable
  through `Backstory.GeneralChance` and `Backstory.GuildChance`.
* **Varied General replies**: Player-driven replies use configurable short,
  medium and developed length suggestions. Follow-up speakers vary their
  suggested length where possible. Useful answers take priority over
  targets, and messages are never asked to pad to a minimum.
* **Intent-based conversational scope**: The LLM judges what the player
  invites from meaning and recent conversation, rather than input length.
  Short open questions can receive concrete detail; acknowledgments and
  farewells stay brief. Existing optional silence, Party responsiveness,
  channel limits and normal/roleplay boundaries are preserved. No keyword
  matching or additional analysis call is introduced.
* **Configuration**: Added `GeneralChat.PlayerReplyLengthWeights`,
  `GeneralChat.PlayerReplyLengthMaxima`, and `Profile.*` controls for Guild
  profile scan intervals, batch sizes and retry delays.
* **Upgrade**: Restart only the chatter bridge. No C++ compilation or
  database migration is needed. New configuration keys have built-in
  defaults.

### 2026-09-30 - Coherent Personas, Conversation Threads, and Battleground Chatter

* **Coherent personas**: Bots speak from one persona in party, Guild and
  General chat: stored traits and tone (plus backstory in roleplay mode),
  or a stable fallback seeded from the bot. Random tones, re-rolled
  traits and per-message mood sequences are gone; mood only changes from
  real events and is shared across channels. Twists and spices are gated
  by `Persona.TwistChance` / `Persona.SpiceChance` and never override the
  personality. Backstories can colour party reactions and player replies.
* **Conversation threads**: Party idle chatter, Guild and General follow
  a conversation thread instead of a random topic per exchange. Subjects
  develop, drift and get called back, feelings linger, and new subjects
  are mostly persona-driven, with a small allowance for surprises. Player
  messages and event reactions blend into the thread; wipes and deaths
  take over. Tunable with `Threads.*`.
* **Emote ripples**: Emoting at a party bot can ripple to other party
  bots and nearby witnesses, with contagious mood.
* **Battleground chatter**: Party chat in a battleground only reaches the
  speaker's sub-group, so reactions now come from bots in the player's
  sub-group and always use battleground context (score, flags, faction).
  Arrival greetings no longer crash, vary in number and split between
  battleground and party chat, and tell a pre-start entry from a late
  join. In Warsong Gulch, drops are no longer missed when the flag is
  returned before the next state check, re-grabs and stale lines are
  filtered per match, and bots talk about ongoing flag carries (escort,
  hunt or standoff) in party and battleground chat. Achievement
  reactions are throttled.
* **Prompt context fixes**: Low-health callouts name the attacker, not an
  imaginary casualty; spell lines no longer invent kills; speakers who
  scored or carried the flag speak in first person; kill reactions know
  the killer's class; pets and totems are named with their owner.
  Hostile NPCs treat a nearby party as intruders, pull reactions and
  cached lines never announce the kill, and open-air instances keep time
  and season while indoor ones drop them.
* **Playtest fixes**: Pet and totem kills reach the kill reaction path,
  dungeon encounter bosses count as bosses on the pull, dungeon entry
  reactions pick a speaker, level-up reactions name the leveler's race
  and class, General replies keep the addressed bot, a new bot gets one
  tone instead of two, and quest/item/spell placeholders no longer leave
  stray braces around links. Kill and pull reactions use burst guards
  (`GroupChatter.KillBurstWindow`, `GroupChatter.PullBurstWindow`).
* **Brief replies in General vary in length**: Replies to brief casual
  player messages no longer all land at 2-8 words. Each reply picks a
  tiny, short or relaxed size, a second bot answering the same message
  picks a different one, and a relaxed reply may toss a light question
  back. Tunable with `PlayerChat.BriefCasualLengthWeights`.
* **Configuration**: Added `Persona.*`, `Threads.*`, burst windows and new
  `BGChatter.*` keys (arrival greetings, flag re-grab window, achievement
  throttles, flag-carry chatter). The quieter preset now carries every
  key of the default config, and like the default it always answers
  player messages in General (`GeneralChat.ReactionChance` and
  `GeneralChat.QuestionChance` at 100) and party
  (`GroupChatter.PlayerMsgCooldown` at 0). Brief casual turns keep
  `PlayerChat.OptionalCasualReplyChance`. Removed the unused
  `Memory.DiscoveryGenerationChance`.
* **Upgrade**: No database migration. Rebuild the server and restart the
  chatter bridge. Copy the new keys from `mod_llm_chatter.conf.dist` into
  your config, or keep the built-in defaults.

### 2026-09-26 - Open-World PvP, Duels, and Nearby Onlookers

* **Party PvP reactions**: Companions react to opposing-faction players
  and their pets during open-world combat, kills, deaths, wipes, spells,
  and state callouts. Enemy context includes visible identity, level
  differences, and who started the fight; hidden enemies stay anonymous.
  PvP reactions use their own chances and cooldowns and bypass
  creature-oriented cached lines. Battlegrounds and arenas keep their
  existing chatter paths.
* **Group duel reactions**: Bot duellists and group spectators react to
  duel starts and results, including wins, fleeing, and interruptions.
  Declined challenges and cancelled countdowns do not produce group
  result reactions.
* **Nearby onlookers**: Bots outside the fight and the player's group can
  react before, during, or after a duel, or after an open-world PvP kill.
  Each selected moment uses one statement or a 2–3-bot conversation.
  Same-faction onlookers speak in `/say`; opposite-faction onlookers use
  emotes. Visibility checks, shared proximity cooldowns, zone fatigue,
  and delivery-time scene checks limit repetition and stale reactions.
* **Configuration**: Added `GroupChatter.PvP.*`, `GroupChatter.Duel.*`,
  and `ProximityChatter.FightReactions.*` settings, including conservative
  onlooker chances and quieter-preset values.
* **Upgrade**: Apply
  `data/sql/characters/updates/20260926_duel_events.sql` to the character
  database for the two new group-duel event types. Proximity onlookers
  reuse existing events and require no additional migration. Rebuild the
  server and restart the chatter bridge to load the new handlers.

### 2026-09-22 - Addon Profile Edits, Custom Emotes, and Action Delivery Fixes

* **Profile edits are atomic**: `.llmc set`, `setbackstory` and chunked
  `commit` write every part of an edit (identity, session traits, cache
  invalidation, optional backstory) in one database transaction, together
  with the tone/backstory regeneration jobs, so a player disconnecting
  mid-save can no longer leave a cleared profile with nothing queued to
  refill it. `UPDATED` / `PROFILE` responses are sent only after the commit
  succeeds; a failed write answers `ERROR save` and leaves the bot untouched.
* **Addon contract**: The docs now state that Chatter Companion uploads
  traits only; `setbackstory` and `bs` chunks remain a server-side path.
* **Observer fallback keeps custom emote text**: When a custom emote is
  aimed at an ungrouped playerbot and the direct route is unavailable,
  grouped observers now react to the typed action instead of `/wave`.
* **Emoji survive the chat line**: The 3.3.5 client replaces `%f` in
  outgoing chat with the focus name, which mangled the `%F0` lead byte of
  every 4-byte UTF-8 character. Chatter Companion now sends bytes
  `0xF0`–`0xFF` as `~FX`, and `PercentDecode()` accepts that form.
* **Larger upload capacity**: Chunked uploads accept up to 64 chunks per
  field, enough for any valid 1,000-character Unicode backstory.
* **Custom emotes at ungrouped playerbots**: The typed action (for example
  "slowly sheathes her sword") now reaches the proximity reaction instead of
  falling back to `/wave`.
* **Party action ordering**: The action emote is shown only after the bot's
  group is confirmed, so it can no longer appear ahead of speech that failed
  to send.
* **`CustomMaxChars` counts characters**: Non-ASCII emotes are no longer cut
  below the configured length.
* **Log Viewer stays responsive**: `chatter_log_viewer.py` now serves
  requests on threads, so one idle browser connection can no longer hang the
  viewer on port 5555.

### 2026-09-22 - Player-Initiated Chat Responsiveness

* **Required conversational replies**: Shared semantic intent analysis now
  reports whether player speech requires an answer. Questions and other
  answer-seeking messages always continue to response generation, while the
  LLM may still identify brief casual statements that need no reply without
  relying on phrase lists or punctuation matching.
* **Faster player-facing pacing**: Player-authored General messages now use
  full reply and reaction chances with no channel cooldown. Party, Guild, and
  directed proximity cooldowns are substantially shorter, while natural
  response delays remain so replies feel conversational rather than
  instantaneous.
* **Same-faction response routing**: General, Party, Guild, Guild login, and
  proximity reply paths now constrain eligible Playerbots to the player's
  faction. General history and relay context are faction-scoped as well, and
  final delivery rejects confirmed team mismatches without discarding valid
  replies when a player is briefly unavailable during a map transition.

### 2026-09-20 - Party Player Replies

* **Party replies no longer use optional silence**: Player-authored Party
  messages always continue to response generation once queued. Brief casual
  classification still keeps lightweight replies concise, while the optional
  silence chance remains available for Guild, General, proximity speech, and
  directed boss speech. If two generated brief replies exceed the output
  contract, Party uses a deterministic per-speaker bounded fallback instead
  of dropping the statement or conversation. Casual multi-addressee messages
  therefore retain every selected responder.

### 2026-09-20 - Configurable Player-Chat Prefix Filtering

* **Early visible-chat filtering**: Server owners can configure a
  comma-separated `LLMChatter.PlayerChat.IgnoredPrefixes` denylist for real
  player messages in Party, General, Guild, and `/say`. Matching ignores
  leading whitespace and ASCII letter case, and matched messages are skipped
  before Chatter writes history, changes conversation state or cooldowns,
  cancels Guild login greetings, or queues LLM work. The player's normal game
  chat remains unaffected.
* **Reload-safe and compatibility-preserving**: The default-empty list is
  published through the module's reload-safe configuration pattern and can be
  changed with `.reload config`. Existing `LANG_ADDON`, hidden-payload, and
  Playerbot-command protections remain independent. Documentation clarifies
  that normal `SendAddonMessage` prefixes do not belong in this list and that
  configured entries are trimmed, so distinctive punctuation-bearing
  prefixes are recommended.

### 2026-09-20 - Contextual Short Player Replies

* **Conversational scale matching**: Guild, General, party,
  proximity-speech, and proximity-emote prompts now answer brief casual
  player input in kind instead of expanding it into prose or a new topic.
  Semantically classified player-speech turns use one responder by default, a
  hard 2-8-word / 50-character contract, and one strict rewrite attempt if
  generation exceeds it. Directed player-emote prompts request the same short
  scale without adding a second semantic/RNG gate. Guild may use a tiny
  narrator action; nearby party/proximity reactions may use a real emote
  without an empty chat line.
* **Implicit reply routing**: Shared semantic intent analysis can resolve an
  unnamed reply to the immediately prior bot from recent chat context. Brief
  single-addressee Guild continuations stay with that speaker and suppress
  multi-bot, callback, name, and follow-up-question embellishments without a
  hardcoded phrase list.
* **Natural conversational silence**: The same semantic analysis can mark a
  brief casual turn as safe to leave unanswered. Guild, General, party, and
  proximity speech then make one configurable RNG roll, replying only 20% of
  the time by default and skipping generation otherwise. Questions, requests,
  warnings, and other turns that clearly expect a response bypass this gate.
* **Safe emote-only delivery**: Empty-text reactions are accepted only for
  semantically brief player speech or explicit player-emote events. Unknown
  emotes are dropped instead of retrying forever, `rofl` has a matching C++
  mapping, and party emotes retain battleground combat-emote restrictions.

### 2026-09-19 - Real General Loot and Trade Items

* **Real loot announcements**: General-channel loot chatter now comes from
  successful playerbot loot events instead of database-simulated drops. The
  bounded collector samples one item per loot source, limits announcements to
  zones with a same-team real-player audience, and defaults to uncommon or
  better items.
* **Real trade offers**: Ambient trade chatter now snapshots a tradable item
  from the selected bot's live backpack and equipped bags only when trade is
  chosen. Messages therefore reflect the item's current stack count, while a
  configurable quality bonus makes rarer eligible items more likely without
  excluding common items.
* **Safe queue contract**: C++ now selects the ambient message type and sends
  value-only item context through the chatter queue. The worker-thread loot
  path avoids database, session, channel, and random-bot-manager access; the
  world-thread flush performs authoritative eligibility and cooldown checks.
  The character-database migration adds the queue fields required by this
  contract, and the obsolete simulated-loot path has been removed.

### 2026-09-18 - Directed Playerbot Proximity Reactions

* **Ungrouped playerbot responses**: Eligible same-team playerbots outside the
  player's group can mirror directed emotes, answer them in local `/say`, and
  participate with nearby NPCs or other ungrouped bots in one shared scene.
  If the addressed bot stays silent, a separately gated witness scene may
  still let one or two nearby entities comment on the same real player action.
  Mounted playerbots remain eligible for these direct and responsive paths,
  while automatic and untargeted selection continues to exclude them at
  queue and delivery time. Delayed bot mirrors are revalidated for combat,
  player presence, map, and range before the packet is sent. The shared
  delayed event means grouped mirrors now use the same map/range safety rule,
  with a one-yard minimum radius; grouped speech remains unchanged.
* **Consistent reaction probabilities**: Distributed defaults are now 80% for
  direct emote mirroring and speech, and 50% for observer or silent-target
  witness scenes. Grouped-bot mirroring and speech are independent, including
  speech for emotes without a mirror animation mapping.
* **Bounded directed scenes**: Directed interactions now involve at most the
  addressed entity plus two joiners. Ordinary joiner counts use 60/30/10 for
  zero, one, or two joiners; witness-only scenes use 70/30 for one or two.
  This changes the defaults of `MirrorChance`, `ReactionChance`,
  `ObserverChance`, `DirectedMaxExtraReactors`, and
  `DirectedExtraReactorWeights`; explicitly configured installations retain
  their configured values.

### 2026-09-15 - Multidirectional NPC Interactions

* **Reliable direct NPC replies**: Eligible ordinary NPCs now receive a
  directed `/say` attempt when selected or unambiguously addressed by name.
  Vocative punctuation resolves explicit overrides without allowing casual
  name mentions to steal another selected NPC's reply. Direct interaction
  remains available while the player is mounted.
* **Nearby NPC participation**: Directed `/say` and emote interactions can
  select zero to three additional eligible NPCs using configurable descending
  weights. Conversations support player-inclusive reactions and NPC asides,
  require the addressed NPC to speak first, and never generate dialogue for
  the real player.
* **Verbal emote reactions**: Eligible NPCs have a configurable 80% chance to
  speak after a directed social emote, independently of their mirrored
  animation. SmartAI and known C++ emote handlers suppress duplicate chatter,
  and synchronized cooldown state keeps map-thread emotes safe.
* **Responsive interaction timing**: Directed work uses high priority and a
  short configurable expiry. Direct ordinary-NPC `/say` has no reply cooldown,
  while entity reuse, verbal emotes, and directed boss replies are
  configurable and capped at three seconds.
* **Context and delivery integrity**: Recent player lines, directed emotes,
  and successfully delivered NPC speech are scoped to the addressed NPC.
  Per-line addressee identifiers support NPC-to-player and NPC-to-NPC facing;
  unsafe scripted movement is never rotated. Directed delivery revalidation
  failures record a drop reason and cancel later lines in the affected scene.
* **Configuration and upgrade path**: The main template, quieter preset, and
  contributor documentation expose the new reaction, participant, timing,
  naming, and exclusion controls. Existing installations must apply
  `data/sql/characters/updates/20260914_npc_multidirectional_interactions.sql`
  before running the updated worldserver or bridge; fresh installs receive the
  matching base schema.

### 2026-09-14 - Model Compatibility and Provider Switching

* **Model-aware requests**: OpenAI-compatible calls now select the safe
  token-limit, temperature, and reasoning parameters for the configured
  provider and model. Explicit provider rejections receive narrowly scoped
  retries whose successful corrections are cached for the bridge process.
* **Reasoning-safe budgets**: Direct OpenAI reasoning models can use the new
  `LLMChatter.OpenAI.MaxTokensMultiplier`. Hidden reasoning receives a larger
  completion budget while models running with supported `none` effort retain
  the original low-cost limit.
* **Consistent call paths**: Normal chatter, quick analysis, startup health
  checks, screenshot vision, and offline lore generation use the shared
  compatibility layer. Fine-tuned OpenAI IDs inherit their base-model profile.
* **Portable providers**: Setup and configuration guidance now covers direct
  Anthropic, OpenAI, Google Gemini, OpenRouter, and local Ollama targets with
  explicit model-ID and parameter formats.
* **Ollama corrections**: Removed the ineffective per-request context option.
  Context is configured on the Ollama server, while thinking can be disabled
  through `reasoning_effort = none` with `/no_think` retained as a fallback.

### 2026-09-14 - Rejoin Farewell Reliability

* **Farewells survive bridge restarts**: Bots that silently rejoin an existing
  group session now prepare their farewell state even though their visible
  greeting remains suppressed. Removing those bots therefore still produces
  their expected farewell message after a bridge restart.
* **Single and batch coverage**: Regression tests protect both individual and
  batched rejoin paths without introducing duplicate greetings.

### 2026-09-13 - Existing-Install Spell DBC Repair

* **Legacy override cleanup**: Added an idempotent world-database
  migration that removes incomplete rank-one talent `spell_dbc` rows
  created by chatter versions before April 9, 2026. These placeholder
  overrides could hide the real client spell effects and trigger broad
  SpellScript validation warnings during worldserver startup.
* **Custom overrides preserved**: Cleanup requires the legacy
  all-default gameplay-field signature, so complete overrides supplied
  by other modules or administrators are retained.
* **Upgrade guidance**: Existing affected installations must apply
  `data/sql/world/updates/20260913_remove_legacy_spell_dbc_placeholders.sql`
  and restart worldserver. Fresh installations are unaffected.

### 2026-09-09 - Bots Know Their Own Gear and Pet

* **Equipped weapons reach the prompt**: a bot's identity line now names
  what it is actually holding, such as `Fist of Reckoning (one-handed
  mace), Zulian Defender (shield), Libram of Fervor (libram)`. The model
  previously had only race, class, and level, so a bot swinging a mace
  would happily talk about its sword. Main hand, off hand, and ranged
  slots are covered, including shields, held items, and class relics.
* **Hunters and warlocks know their companion**: the pet at the bot's side
  is introduced by name and species, as in `Kreenum, a Felhunter` (`an Imp`,
  not `a Imp`, for vowel-starting species), so bots stop treating their own
  pet as a stranger. Only the pet actually summoned counts — AzerothCore
  records that as slot 0, `PET_SAVE_AS_CURRENT` — so a hunter whose animals
  are all stabled or dismissed is described alone rather than talking to a
  companion that is not there. Only pet classes are looked up, and a pet
  named after its species reads as `Sporebat` rather than the doubled
  `Sporebat, a Sporebat`.
* **Reaches every conversation shape**: a bot speaking alone gets the
  second-person `You are wielding ...` / `Your pet is ...` phrasing, while
  a bot introduced inside a multi-speaker scene — idle party chatter, the
  nearby-object, player-message and quest conversations, and the ambient
  and world-event conversations — gets the third-person `Veliana wields
  Staff of the Sun (staff)` instead, so gear is never misattributed to
  whoever the model is currently speaking as. `attach_speaker_gear` fills
  every speaker in a bot list and `append_speaker_gear` places the line
  directly under its own speaker.
* **Cached per bot**: equipment is read from the character database and
  held for five minutes, so the cost is one small query every few minutes
  rather than one per message; gear swapped in game can take that long to
  show up in prompts. The pet is cached for one minute instead, because
  whether one is out is something a hunter changes mid-play.
* Controlled by `LLMChatter.GearContext.Enable` (default on).
* **Regression coverage**: focused tests protect weapon and relic naming,
  pet deduplication, the summoned-versus-stabled distinction, the pet-class
  gate, the config switch, the identity line itself, third-person
  rendering, the article rule, speakers skipped
  when a name or guid is missing, and gear-line ordering within a
  multi-speaker block. `manual_gear_prompt_check.py` prints a real speaker
  block from the live database for eyeball checks.

### 2026-09-09 - Emote Reactions Know the Room

* **Party roster in emote prompts**: a bot reacting to `/point` or to a
  typed `/e grabs hand` is now told who else is in the party, with the
  human marked as `(player)`. Bots previously answered emotes as though
  they were standing alone.
* **Recent chat history included**: emote prompts now carry the same
  recent party chat the dialogue prompts already used, so a gesture can
  be connected to what was just said instead of being read as an isolated
  event.
* **The target is described, not just named**: when a player emotes at
  someone outside the group, the observing bot is told who that is —
  `Soza, a level 28 female Troll Warrior` rather than `Soza, a stranger
  outside the group`. `HandleEmoteObserver` now receives the target player
  and sends race, class, level, and gender in the payload, so this one
  needs a recompile.
* **Regression coverage**: focused tests cover roster and history
  assembly, the target description, and the fallback used when the target
  is unknown.

### 2026-09-09 - General Channel Pacing

* **Cross-source conversation spacing**: Automated ambient, transport,
  weather, holiday, and minor-event General chatter now shares one
  per-zone delivery timeline. Multi-line exchanges reserve their full
  scheduled window, preventing independently generated follow-ups from
  arriving in a wall while keeping player-directed replies responsive.
* **Quieter production preset**: Added
  `conf/presets/mod_ll_chatter_quieter.conf.dist` as an optional lower-volume
  configuration. It preserves contextual combat and instance reactions while
  reducing cumulative ambient chatter. Credentials and local diagnostic
  settings are intentionally excluded or disabled.

### 2026-09-08 - Instance Proximity Chatter

* **Dungeon and raid parity**: Ordinary proximity chatter now runs in
  eligible dungeon and raid maps with canonical map/current-area data
  and the existing curated dungeon context supplied to every prompt.
* **Hostile humanoid voices**: Safe, out-of-combat hostile humanoids
  can participate or answer a selected/named player `/say`. Disposition,
  creature rank, LOS, participant compatibility, and delivery-time
  eligibility checks keep the result grounded without changing faction
  or combat behavior.
* **Curated non-humanoid voices**: Interactive guards, quest givers,
  vendors, trainers, innkeepers, and flight masters can qualify before
  creature-type filtering, while arbitrary non-humanoids require an
  explicit creature-entry allowlist. A separate denylist always wins;
  bosses and universal combat safety exclusions remain intact. Movement
  never excludes an otherwise eligible speaker; moving or pathing
  creatures simply skip optional facing during delivery.
  Prompts receive creature type and the reason each NPC qualified.
  Non-selectable, fake-dead, undetectable, trigger, `[DND]`, `[PH]`, and
  `[UNUSED]` internal helpers are rejected, preventing invisible event
  targets such as Valentine vial bunnies from leaking into ambient
  dialogue. Nearby-name prompt context now deduplicates repeated names,
  and one conversation cannot select ambiguous same-name speakers.
* **Instance isolation and direction**: Cooldowns, active scenes, and
  reply history include map and instance identity. Explicit names and
  selected targets take priority over recent-scene or nearby fallbacks.
* **Environment-specific pacing**: Ordinary proximity scans and trigger
  chances can now be tuned independently for outdoor maps and
  dungeons/raids. Existing installations without the scoped keys inherit
  their legacy global values, while the distributed instance chance is
  intentionally higher because combat and movement remove opportunities.
* **Pre-aggro boss moments**: A separate boss-only subsystem can emit
  a short, paced sequence of original approach lines or answer a
  directed `/say` through monster yell. A shared per-boss-instance
  presence session combines randomized delays, decaying repeat chances,
  a persistent low-probability floor, and recent-line prompt history so
  encounters feel less mechanical without becoming noisy. Automatic
  opportunities are open-ended by default rather than stopping after
  three lines; an explicit toggle can restore a configurable hard cap.
  Directed replies postpone the next automatic opportunity. The path
  requires the player to remain beyond calculated aggro range plus a
  configurable safety margin
  (zero by default so compact rooms retain a usable pre-pull band),
  revalidates before delivery, never changes boss facing or threat, and
  supports a creature-entry denylist. Per-player scans use a fair
  round-robin schedule that caps expensive creature-grid work in
  populated raids.
* **Shared contracts and coverage**: Group kill reactions and proximity
  now use one comprehensive boss classifier seeded from AzerothCore's
  registered dungeon/raid encounters, with metadata fallbacks for special
  bosses. This includes ordinary-rank encounter minibosses such as
  Rethilgore without misclassifying every elite. Enter-combat reactions
  preserve their established narrower classification and probabilities.
  Eligible registered-encounter kills use the established guaranteed boss-
  kill reaction path rather than normal-trash chance and cooldown rules.
  Focused tests protect instance context, NPC metadata, history isolation,
  boss prompt constraints, fail-closed safety data, registry routing, and
  boss delivery ownership.
* **Database migration**: Existing installations must apply
  `data/sql/characters/updates/20260908_instance_proximity_boss_events.sql`
  so the event queue accepts the two new boss event types. Fresh installs
  receive them from the base schema.

### 2026-09-07 - Normal Player Chat Mode

* **Player-side normal mode**: Playerbots now speak as people playing
  World of Warcraft across General, Party, Guild, Battleground, Raid,
  screenshot, emote, and playerbot `/say` prompts. The shared voice
  contract favors friendly, natural MMO chat with room for varied
  personalities and occasional mild bluntness.
* **NPC roleplay preserved**: Actual NPCs remain inhabitants of Azeroth
  in proximity chatter regardless of the configured playerbot mode,
  including mixed NPC and playerbot scenes.
* **Broader conversation variety**: Normal-mode Guild, proximity,
  ambient, Party-question, dungeon-question, and Battleground topic
  pools now provide substantially more distinct gameplay and social
  subjects without relying on in-world roleplay framing.
* **Mode-safe context and caching**: Normal prompts ignore legacy
  roleplay-shaped identity metadata, active group personalities are
  normalized at bridge startup, and ready pre-cache rows are discarded
  before mode-specific responses are refilled.
* **Configuration and regression coverage**: Normal mode is now the
  documented default, with focused tests protecting channel routing,
  roleplay preservation, topic diversity, prompt context, and startup
  cache behavior.

### 2026-09-07 - OpenRouter Reasoning Controls

* **Opt-in reasoning configuration**: OpenRouter requests can now send
  model-specific reasoning effort and optionally exclude returned
  reasoning text. Empty effort values preserve existing behavior, while
  `none` explicitly disables reasoning on hybrid models.
* **Reasoning-aware output budgets**: An optional multiplier protects
  normal and quick-analysis responses from being consumed entirely by
  reasoning tokens. It applies only while reasoning is enabled.
* **Request-shape regression coverage**: Focused tests protect default,
  explicitly disabled, and enabled reasoning behavior across both
  OpenRouter request paths.

### 2026-09-07 - Playerbot Selector Command Filtering

* **Selector commands excluded from chatter**: Party commands using
  Playerbot selectors, such as `@tank attack`, `@group1 follow`, and
  `@aura123 follow`, are now rejected before they can enter Chatter's
  group history, reply queue, or persistent player-message memories.
* **Conversation-safe matching**: Selector syntax and command tails are
  validated so ordinary messages such as `@Aurabelle hi` and
  `@tank nice save` remain eligible for conversation.
* **Cross-language regression coverage**: Focused tests cover selector
  grammar, false-positive names, malformed inputs, case and whitespace,
  and enforce parity between the C++ and Python selector tables.
* **Dedicated changelog**: Release history now lives in this file
  instead of the README.

### 2026-08-31 - Anthropic SDK v1 Compatibility

* **Anthropic request compatibility**: Normal generation and
  quick-analysis requests now send sampling temperature through
  `extra_body`, avoiding SDK v1's rejection of the direct argument.
* **Supported dependency range**: Bridge requirements now constrain
  Anthropic to `>=1.0.0,<2.0.0`, with Python 3.10+ documented as the
  supported runtime.
* **Regression coverage**: Focused tests protect both Anthropic request
  paths from future SDK argument regressions.

### 2026-08-31 - Bots Notice Custom Emotes

* **`/e` and `/me` now reach the bots**: previously only the ~244 named
  emotes (`/point`, `/salute`) triggered reactions, because those arrive on the
  `OnPlayerTextEmote` hook. A typed `/e grabs hand` is ordinary
  `CHAT_MSG_EMOTE` chat, which the module was discarding. It is now routed into
  the same reaction pipeline and the typed text is handed to the model as the
  action.
* **Targeting comes from your selection**: the client sends no target with a
  custom emote, so the bot you have selected is treated as the target, matching
  how the emote reads to a human. With nothing selected it becomes an
  undirected emote that a nearby bot may remark on.
* **Verbal only, by nature**: a custom emote has no emote id, so there is
  nothing to mirror. Bots answer in words; the mirrored animation and the NPC
  mirror remain named-emote features.
* Controlled by `LLMChatter.EmoteReactions.CustomEnable` (default on) and
  clamped by `LLMChatter.EmoteReactions.CustomMaxChars` (default 120).

### 2026-08-30 - Actions Are Real Emotes

* **The `action` field is now sent as `/e`**: a response like
  `{"message": "Fairbreeze burning again?", "action": "scans the treeline"}`
  used to arrive as one line, `*scans the treeline* Fairbreeze burning again?`.
  It is now delivered as two: a text emote (`Ennien scans the treeline`)
  immediately followed by the spoken line. Actions read as actions in the chat
  log instead of asterisks glued to speech.
* **The split happens at queue time**: `llm_chatter_messages` gained an
  `action` column, and `insert_chat_message()` peels the `*action*` prefix off
  the cleaned message into it, so every producer is covered without touching
  each call site. C++ delivery emits it via `TextEmote` immediately before the
  speech, at each send site rather than once up front, so it is tied to the
  same decision the speech is. A line that is withheld and retried — a yell
  from a bot that has died or left the zone — does not leave its action
  broadcast to an empty stage, and cannot replay it on every attempt.
* **Reversible**: set `LLMChatter.ActionAsEmote.Enable = 0` to restore the old
  inline rendering. Note that `/e` is proximity based, so on party, raid, guild
  and General messages only players standing near the bot see the emote, while
  the spoken line still reaches the whole channel.

### 2026-08-29 - Shorter Memories, Sent Whole

* **Memories reach the model intact**: `sanitize_memory_for_prompt()` no
  longer chops memories at 200 characters before injection. It now only
  strips control characters and normalises whitespace, so every prompt
  carries the memory exactly as the browser and the log viewer show it.
* **Length is bounded when the memory is written**: the generator asks for a
  single factual sentence of at most 160 characters, and `_clamp_memory_text()`
  trims anything past 240 at a sentence boundary before it is stored. Bounding
  the write side rather than the read side means a bot asked to "reference
  this naturally" is never building a line around a severed clause.
* **Drier, less florid journal entries**: the memory prompt now asks for a
  terse log entry recording who was involved, what was done and where, with
  no metaphors and at most a short clause of feeling. The `poetic` and
  `vivid` expression styles were replaced with `plain`, `matter_of_fact` and
  `observational`, and the chosen mood is passed as a subtle hint rather than
  an instruction to emote. Existing memories are untouched.

### 2026-08-25 - Lossless Trait Upload

* **Long traits reach the server intact**: the client cuts an outgoing chat
  line at 255 characters, so three sentence-length traits — and any Cyrillic
  ones, which cost six characters each once percent-encoded — overflowed the
  single `.llmc set` line and the save was silently lost. The addon now falls
  back to a chunked upload (`.llmc put` / `commit` / `cancel`) whenever the
  single-shot line would not fit, and keeps using `set` when it does.
* **A commit is all or nothing**: the whole staged edit is validated before
  any of it is written, so an invalid trait cannot leave a backstory saved and
  an invalid backstory cannot arrive after the traits have already changed.
  The player gets one error and the bot is untouched.
* **An explicit backstory is not regenerated over**: changing traits queues a
  backstory regeneration, and the worker starts by clearing whatever is
  stored. A commit that supplies its own story skips that regeneration, so the
  text the player wrote is not discarded minutes later. Tone still regenerates,
  since it has to follow the new traits.
* **Trait limits count characters everywhere**: the server counted bytes,
  which rejected a 64-character Cyrillic trait at 128 bytes even though the
  column is `VARCHAR(64)`. Server and addon now both count UTF-8 characters,
  matching the edit boxes and MySQL.
* Requires the updated Chatter Companion addon; the server accepts the old
  addon unchanged.

### 2026-08-25 - Longer Traits Accepted

* **Traits up to 64 characters are stored correctly**: The session table
  `llm_group_bot_traits` still capped each trait at 32 characters while
  `llm_bot_identities` and the `/chatter` panel already allowed 64. Traits
  longer than 32 characters broke the bridge with
  `Data too long for column 'trait1'` when a bot joined a group, and were
  silently truncated in the session row.
* **Database Migration**: Run
  `data/sql/characters/updates/20260827_widen_group_bot_traits.sql` if
  upgrading from a previous version. Fresh installs already have the wider
  columns from the base schema.

### 2026-08-16 - Korean Language and Unicode Cleanup

* **Korean language support**: `LLMChatter.Language = KO` now resolves
  to Korean and applies the existing localized prompt rules.
* **Unicode-safe emoji cleanup**: Emoji removal no longer treats the
  entire range from U+24C2 through U+1F251 as emoji. Hangul, CJK, and
  other scripts inside that former range are preserved.

### Guild Channel Chatter

* **Guild chatter**: Optional ambient Guild statements and
  two- or three-bot conversations. C++ selects live participants;
  the bridge gives the exchange one RP subject and cross-zone context,
  adds irregular participant-name references when useful, then
  delivers naturally staggered Guild lines. It is gated by
  `GuildChatter.Chance`, `ConversationChance`, and `Cooldown`. The
  master Guild Chat feature now defaults to enabled.
* **Player-driven Guild replies**: Every eligible player Guild message
  receives at least one bot reply. The response can be a single answer,
  multiple independent answers, or a Guild conversation. Per-login
  memory combines recent verbatim lines with a compact rolling summary,
  supports subtle callbacks and opinion continuity, and is cleared on
  both logout and login. Summary calls always reuse the configured
  chatter provider and model.
* **Guild login greetings**: A full real-player login schedules a
  session-safe greeting without assuming playerbots are immediately
  ready. Quick 2-5-second reactions remain possible, while ordinary and
  busy delay bands make later greetings more common. Player speech,
  logout, relogin, Guild changes, and stale sessions cancel the greeting.
  Delivered greetings join the current Guild session history so an
  immediate player reply retains the greeting as context.

### 2026-06-19 - Chat-Type Master Toggles & Subsystem Classifier

* **General channel master switch**: New
  `LLMChatter.GeneralChannel.Enable` (default 1) silences **all**
  General-channel chatter with a single value — ambient remarks, world
  event reactions (weather, holidays, day/night — including the ones
  that normally always fire), and replies to player General messages.
  It takes effect immediately on `.reload config`, and also stops any
  General messages already queued for delivery, not just new ones.
* **Config key renamed (action may be required)**:
  `LLMChatter.GeneralChat.Enable` is now
  `LLMChatter.GeneralChat.PlayerReplyEnable`. It only ever governed
  replies to player General messages; the new name makes that clear.
  The old key is no longer read — if your config sets
  `LLMChatter.GeneralChat.Enable`, rename it. To turn off *everything*
  in General at once, use `LLMChatter.GeneralChannel.Enable` instead.
* **GroupChatter toggle made authoritative**:
  `LLMChatter.GroupChatter.Enable = 0` now also silences
  emote-triggered party/raid reactions and drains already-queued group
  messages, and the bridge stops attempting idle chatter and bot
  questions while it is off. Raid-boss and Battleground chatter (which
  share the party/raid channels) are unaffected. The solo NPC
  emote-mirror stays governed by `LLMChatter.EmoteReactions.Enable`.
* **Proximity toggle made authoritative**:
  `LLMChatter.ProximityChatter.Enable = 0` now also drains already-
  queued open-world say/msay lines, matching the other toggles.
* **New `owner_subsystem` classifier**: Each row in
  `llm_chatter_messages` is tagged with its owning subsystem (group,
  raid, bg, general, proximity, ...). This lets the delivery layer
  honor each master toggle even for in-flight messages without
  affecting the other subsystems that share the same chat channel.
* **Database Migration**: This update **adds a database column**. If
  upgrading, apply
  `data/sql/characters/updates/20260619_owner_subsystem.sql` (it is
  idempotent and also runs automatically when worldserver starts).
  Fresh installs already have the column from the base schema.

### 2026-06-18 - Startup Health Check

* **Automatic Setup Diagnostic**: The bridge now runs a built-in health
  check at startup and prints a plain-language PASS/FAIL report to its
  logs. It surfaces the most common "bots won't chat" causes — wrong
  database credentials, a missing or leftover-placeholder API key, an
  invalid key, or an unreachable local LLM — instead of failing
  silently. On a critical failure the bridge logs a clear banner naming
  the problem and the fix.
* **Six Checks With Fix Hints**: Verifies the config loads and the module
  is enabled, the database connection (distinguishing wrong
  user/password, unreachable host, and wrong database name), the required
  tables exist, the provider/API key is set and not a placeholder, and a
  live LLM test call actually succeeds.
* **Saved Report File**: The same report is written to
  `logs/healthcheck.log` so it can be opened as a normal text file
  without scraping container logs.
* **Config Toggles**: `LLMChatter.HealthCheck.Enable` (default 1) and
  `LLMChatter.HealthCheck.LLMProbe` (default 1) control the startup check
  and whether it makes the live LLM test call. An optional
  `LLMChatter.HealthCheck.LogPath` overrides the report file location.

### 2026-06-05 - Addon Chat Ingestion Filter

* **Hidden Addon Traffic Ignored**: Party, proximity, and General chat
  ingestion now drops messages tagged `LANG_ADDON` before they can be
  stored in chat history or sent to the LLM. This prevents Questie,
  Multibot, DBM-style sync packets, and similar addon protocol payloads
  from polluting bot context or memories.
* **Party Hook Language Preservation**: The group chat hook now threads
  AzerothCore's language flag through the player-message handler instead
  of discarding it, allowing addon traffic to be filtered by the engine's
  authoritative tag rather than brittle text heuristics.
* **Debug Evidence Logging**: When `LLMChatter.DebugLog = 1`, ignored
  addon packets are logged with chat type, player, byte length, and an
  escaped preview so server owners can verify filtering without storing
  raw addon traffic in LLM-facing history tables.

### 2026-06-02 - Loot Reaction Chance Configuration

* **Configurable Epic and Legendary Loot Reactions**:
  `LLMChatter.GroupChatter.LootChancePurple` and
  `LLMChatter.GroupChatter.LootChanceOrange` now control party loot
  reaction chances for purple and orange items instead of treating both
  as hardcoded 100% triggers.
* **Quality-Specific Loot Gates**: Group loot reactions now use separate
  configured chances for green, blue, purple, and orange item quality.
  Artifact and heirloom quality loot still always triggers.
* **Config Visibility**: The chatter bridge startup summary now prints
  the purple and orange loot chance values alongside green and blue.

### 2026-06-02 - Language Configuration Reliability

* **German and Common Language Codes**: `LLMChatter.Language` now ships
  built-in support for `DE`, `ES`, `PT`, and `RU` in addition to
  English and French. German no longer requires manually editing the
  Python language map.
* **Unknown Language Warnings**: The bridge now logs the configured and
  resolved language at startup, and warns when an unknown language code
  falls back to English.
* **More Complete Language Prompting**: Group farewell generation and
  ambient JSON repair retries now preserve the configured language rule
  instead of falling back to plain English repair prompts.
* **Localized Action Narration**: Conversation action prompts no longer
  include an English action example for the model to copy. The prompt
  now asks for short physical narration in the configured language.
* **No Database Migration**: This update is Python/config-template only.
  Restart the chatter bridge after changing `LLMChatter.Language`.

### 2026-05-19 - Google Gemini and OpenRouter Provider Support

* **Google Gemini Support**: Chatter can now use Google's
  OpenAI-compatible Gemini endpoint. `gemini-3.1-flash-lite` is the
  recommended Google model, with Gemini-specific reasoning/thinking
  controls for reliable structured JSON output.
* **OpenRouter Support**: Chatter can now use OpenRouter through its
  OpenAI-compatible API. Recommended OpenRouter model slugs include
  `anthropic/claude-haiku-4.5`, `openai/gpt-4o-mini`, and
  `openai/gpt-4.1-mini`.
* **Provider Setup Docs**: README and config examples now cover
  Anthropic, OpenAI, Google, OpenRouter, and Ollama, including matching
  provider-specific API key settings.
* **Screenshot Vision Provider Coverage**: Screenshot vision setup now
  documents OpenAI, Anthropic, Google, and OpenRouter provider options.
* **Runtime Validation**: OpenRouter was tested live with both
  `openai/gpt-4o-mini` and `anthropic/claude-haiku-4.5` across
  pre-cache, ambient, proximity, group idle, player message, and
  General-to-party relay paths. No truncation or malformed response
  pattern was observed in the request log during testing.

### 2026-05-11 - Immersion, Pacing, and Party Awareness

* **General-to-Party Reactions**: Party bots can now react when they hear
  another bot speaking in General chat. A grouped companion may comment on
  what was said, naming the General speaker directly, and larger groups can
  turn that moment into a short party conversation.
* **Smoother Party Chat Flow**: Party chatter is now paced more carefully so
  bot lines do not land in a noisy burst. Conversations feel calmer during
  travel, idle moments, screenshots, nearby observations, and event reactions.
* **Travel-Aware Companions**: Bots better understand how the group is moving.
  They can account for walking, mounts, taxi flights, swimming, and transports,
  which helps avoid awkward lines about doing something impossible in the
  moment.
* **Richer Ambient Gossip**: World chatter has more variety and better local
  flavor. NPC gossip, bot gossip, weather, time of day, and seasonal context
  are blended more consistently into ambient conversations.
* **More Reliable Location Awareness**: Zone and subzone reactions now use the
  location from the moment the event happened, reducing stale or misplaced
  comments when the group is moving quickly.
* **Weather Feels More Grounded**: Weather reactions now track player context
  more carefully, so environmental comments are less likely to fire from the
  wrong place or at the wrong time.
* **Cleaner Emotes and Actions**: Bot gestures and physical actions are handled
  more consistently, keeping messages readable while still adding character
  when appropriate.
* **Screenshot Vision Targeting Fixes**: Screenshot observations now choose
  eligible grouped bots more accurately, improving who comments on what the
  player sees.

### 2026-04-17 — Background Stories

* **LLM-Generated Origin Stories**: Every bot now receives a unique background story when they first join your group. Generated by the LLM based on the bot's race, class, and personality traits, each backstory covers birthplace, upbringing, and formative events — all grounded in Warcraft lore.
* **Persistent Across Sessions**: Backstories are stored permanently alongside traits and tone. The same bot tells the same origin story every time they rejoin.
* **Ambient Backstory Influence**: During idle party chatter (25% chance) and proximity /say conversations (15% chance), the bot's backstory is fed to the LLM, subtly influencing their dialogue without forcing explicit references. A bot raised in Lakeshire might comment on a quiet lake; one hardened by war might be blunter during downtime.
* **Addon Integration**: The Chatter Companion addon now displays each bot's background story in a scrollable read-only panel below the tone field. Click "Regenerate Story" to request a fresh backstory from the LLM. Changing a bot's traits automatically clears and regenerates their backstory to stay consistent.
* **Configurable**: Three new config keys control the feature: `LLMChatter.Backstory.Enable` (master toggle), `LLMChatter.Backstory.IdleChance` (default 25%), and `LLMChatter.Backstory.ProximityChance` (default 15%). All are bridge-scope — restart the chatter bridge after changes.
* **Database Migration**: Run `data/sql/characters/updates/20260416_bot_backstory.sql` if upgrading from a previous version.

### 2026-04-03 — Multidirectional Proximity Chatter

* **Ambient `/say` Conversations**: NPCs and bots now talk to each other — and to you — via `/say` as you move through the world. Guards, vendors, trainers, citizens, and your party bots all participate. Conversations are brief and spatially grounded.
* **Multi-Speaker Scenes**: 2-4 speakers exchange short lines with natural pauses. Speakers face each other when talking; NPCs return to their original orientation afterward.
* **Player Reply**: Reply via `/say` within 30 seconds and the nearby speaker will respond. Up to 5 exchanges before the conversation winds down naturally.
* **Name Addressing**: Speakers can address nearby bots, NPCs, and you by name.
* **250+ Topic Pool**: Casual conversation seeds across 17 categories — weather, gossip, petty crime, food, travel, guard talk, children's chatter, and more.
* **Fully Configurable**: 15 config keys control scan interval, trigger chance, cooldowns, conversation length, reply limits, and more.

### 2026-04-01 — Raid Chatter Enhancements

* **Raid Battle Cries**: When engaging enemies in a raid instance, a bot shouts a short battle cry in raid chat — race and class flavored. Configurable via `RaidChatter.BattleCryChance` (default 70%).
* **Raid Banter**: Between-pull idle events now alternate 50/50 between motivational morale and casual banter (environment jokes, class jabs, loot drama commentary).
* **Raid Idle Boost**: Idle chatter fires twice as often inside raid instances with half the cooldown, keeping the conversation flowing during dungeon crawls.
* **Dead Bot Awareness**: Dead bots know they're dead. Their idle dialogue shifts to ghost humor, resurrection pleas, and floor commentary instead of pretending they're alive.
* **Zone Transitions in Raids**: Bots now comment on subzone changes inside raid instances (e.g., moving between wings in Naxxramas).
* **Morale Between Deaths**: Morale and banter chatter no longer gets blocked when party members are dead — only active combat suppresses it.
* **Reliability Improvements**: Fixed duplicate message delivery and improved handling of truncated AI responses.

### 2026-04-01 — State Callouts, Greeting Improvements, Parser Hardening

* **Low Health & OOM Callouts**: Bots now vocalize when they're low on health or running out of mana. Configurable thresholds (`LowHealthThreshold`, `OOMThreshold`), chance, and cooldown. Automatically scales in battlegrounds (halved chance, doubled cooldown) to avoid spam.
* **Time-of-Day Greetings**: Bot greetings now include the current time of day, preventing immersion-breaking lines like "good evening" when it's morning.
* **Greeting Anti-Repetition**: Bots no longer echo each other's greetings when multiple join at once. Each bot reads the recent chat history and avoids repeating what others already said.
* **Robust Response Handling**: Improved parser reliability — raw AI artifacts no longer leak into chat.
* **State Callout Config**: Five new config keys for tuning health and mana callout behavior.

### 2026-03-29 — Screenshot Vision, Emote Reactions, BG Improvements

* **Screenshot Vision (Experimental)**: Bots can now see the actual game world through periodic screenshot analysis. A lightweight host-side agent captures your screen, sends it to a vision AI, and bots comment on what they see, from ancient ruins to glowing flora to approaching storms. Supports both GPT-4o-mini and Claude Haiku. See [Screenshot Vision](README.md#screenshot-vision) for setup.
* **Emote Reaction System**: Bots now react when you emote at them. `/wave` at a bot and they might wave back, `/flex` and they'll have something to say about it. Three reaction paths: silent mirror (bot mirrors your emote), verbal reaction (personal response), and observer comment (a nearby bot notices and chimes in). Covers all ~170 text emotes.
* **Dungeon Context Injection**: Party chatter prompts now detect when you're inside a dungeon and inject dungeon-specific flavor instead of outdoor zone lore. Affects kill, loot, death, achievement, wipe, corpse run, and nearby object events.
* **BG Chatter Quality Pass**: Reduced noise in battleground chatter, suppressed narrator actions in fast-paced BG events, unified the join path for cleaner group formation, and synced config defaults with tested values.
* **Action & Emote Frequency**: `EmoteChance` and `ActionChance` config keys control how often bots include physical emotes and narrator actions in their messages. Actions are delivered as a separate `/e` text emote ahead of the spoken line; `LLMChatter.ActionAsEmote.Enable = 0` restores the old inline `*action*` form.

### 2026-03-22 — Persistent Memories & Personality Traits

* **Persistent Bot Identities**: Each bot now carries a permanent personality (3 traits + role + farewell style) stored in `llm_bot_identities`. Traits survive across sessions and server restarts. Bump `LLMChatter.Memory.IdentityVersion` to force regeneration after prompt changes.
* **Memory System**: 14 memory types (ambient, boss_kill, quest_complete, discovery, achievement, level_up, pvp_kill, bg_win/loss, wipe, dungeon, party_member, player_message, first_meeting) are generated via LLM and stored per bot-player pair. Memories are recalled during idle chatter, reunion greetings, and bot questions, creating recognizable callbacks to shared experiences.
* **Configurable Generation & Recall**: Every memory type has a `*GenerationChance` config key controlling how often memories are created. Recall frequency is controlled by `IdleRecallChance` and `RecallChance` (reunion).
* **Zone & Subzone Awareness in Prompts**: Zone flavor and subzone lore are now injected into quest, discovery, idle, and event prompts. The player's subzone is tracked from the moment bots join the group.
* **Focused Memory Callbacks**: When bots recall shared memories, the references are clear and recognizable — not vague allusions.
* **Message Length Controls**: Stricter length limits prevent wall-of-text messages.
* **Database Migration**: Run `data/sql/characters/updates/20260320_bot_memory_system.sql` if upgrading from a previous version.

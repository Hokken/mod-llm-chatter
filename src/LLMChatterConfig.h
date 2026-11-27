/*
 * mod-llm-chatter - Dynamic bot conversations powered by AI
 * Configuration header
 *
 * Supported events:
 * - Day/Night transitions
 * - Holiday start/stop
 * - Weather changes
 * - Transport arrivals
 */

#ifndef LLM_CHATTER_CONFIG_H
#define LLM_CHATTER_CONFIG_H

#include "Common.h"
#include "Define.h"
#include <array>
#include <atomic>
#include <memory>
#include <string>
#include <vector>
#include <unordered_set>

class LLMChatterConfig
{
public:
    static LLMChatterConfig* instance()
    {
        static LLMChatterConfig instance;
        return &instance;
    }

    void LoadConfig();
    // Locale the module speaks, from LLMChatter.Language.
    // Distinct from the worldserver's DBC locale, which
    // reflects the clients rather than this module.
    LocaleConstant GetModuleLocale() const
    {
        return _moduleLocale;
    }

    bool _screenshotEnable = false;
    bool _screenshotProximityEnable = false;
    uint32 _screenshotBoundAccountId = 0;
    uint32 _screenshotProximityPollMs = 1000;
    uint32 _screenshotProximityMaxAge = 60;

    // Voice (TTS) mailbox; playback lives in the host agent.
    bool _voiceEnable = false;
    uint32 _voiceBoundAccountId = 0;
    uint32 _voiceMaxLagSeconds = 8;
    // Playback cap shared with the agent; bounds tracked leases.
    uint32 _voiceMaxConcurrent = 2;
    uint32 _voiceChannelMask = 0;
    float _voiceSayRadius = 40.0f;
    float _voiceYellRadius = 300.0f;
    float _voicePartyRadius = 100.0f;
    // Live geometry and talk emote for clips the agent is playing.
    bool _voiceLiveEnable = true;
    uint32 _voiceLiveIntervalMs = 150;
    float _voiceLiveMinDistanceChange = 0.25f;
    float _voiceLiveMinAngleChangeDeg = 1.0f;
    bool _voiceTalkEmoteEnable = true;
    uint32 _voiceTalkEmoteRepeatMs = 2000;
    // A bot turned toward a target looks away once its voice ended.
    bool _voiceTurnAwayEnable = true;
    uint32 _voiceTurnAwayChance = 70;
    float _voiceTurnAwayMinDeg = 40.0f;
    float _voiceTurnAwayMaxDeg = 120.0f;
    float _voiceTurnAwayToleranceDeg = 3.0f;
    uint32 _voiceTurnAwayMaxWaitSeconds = 30;
    uint32 _voiceTurnAwayMaxNotes = 8;
    // A voiced bot line turns the bot when its audio starts, not at send.
    bool _voiceFaceAtVoiceEnable = true;
    uint32 _voiceFaceAtVoiceMaxPending = 8;
    bool IsEnabled() const { return _enabled; }
    bool IsDebugLog() const { return _debugLog; }
    bool IsProximitySpeakerAllowed(uint32 creatureEntry) const;
    bool IsProximitySpeakerDenied(uint32 creatureEntry) const;
    bool IsProximityBossSpeakerDenied(uint32 creatureEntry) const;
    bool IsDirectedNameStopword(std::string const& word) const;
    bool IsCxxScriptedEmoteEntry(uint32 creatureEntry) const;
    bool IsPlayerChatPrefixIgnored(std::string const& message) const;

    // General settings
    LocaleConstant _moduleLocale;
    bool _enabled;
    bool _debugLog;
    uint32 _triggerIntervalSeconds;
    uint32 _conversationChance;
    uint32 _triggerChance;
    uint32 _ambientNpcGossipChance;
    uint32 _ambientBotGossipChance;
    uint32 _ambientTradeQualityWeightBonus;
    uint32 _cityChatterMultiplier;
    uint32 _maxPendingRequests;
    uint32 _maxBotsPerZone;
    uint32 _maxMessageLength;
    std::shared_ptr<std::unordered_set<std::string> const>
        _playerChatIgnoredPrefixes;

    // Delivery settings
    uint32 _deliveryPollMs;
    uint32 _messageDelayMin;
    uint32 _messageDelayMax;
    bool _partyGateEnable;
    uint32 _partyGateFillerMinGapSeconds;
    uint32 _partyGateContextualMinGapSeconds;
    uint32 _partyGateResponsiveMinGapSeconds;
    uint32 _partyGateUrgentMinGapSeconds;

    // Event system settings
    bool _useEventSystem;
    bool _prioritySystemEnable;
    bool _priorityDeliveryOrderEnable;
    uint32 _environmentCheckSeconds;
    uint32 _eventReactionChance;
    uint32 _transportEventChance;
    uint32 _weatherAmbientChance;
    uint32 _transportCooldownSeconds;
    uint32 _transportCheckSeconds;
    uint32 _eventExpirationSeconds;
    uint32 _weatherCooldownSeconds;
    uint32 _weatherAmbientCooldownSeconds;
    uint32 _dayNightCooldownSeconds;
    uint32 _holidayCooldownSeconds;
    uint32 _holidayCityChance;
    uint32 _holidayZoneChance;
    uint32 _botSpeakerCooldownSeconds;
    uint32 _zoneFatigueThreshold;
    uint32 _zoneFatigueCooldownSeconds;
    uint32 _priorityReactRangeCriticalMin;
    uint32 _priorityReactRangeCriticalMax;
    uint32 _priorityReactRangeHighMin;
    uint32 _priorityReactRangeHighMax;
    uint32 _priorityReactRangeNormalMin;
    uint32 _priorityReactRangeNormalMax;
    uint32 _priorityReactRangeFillerMin;
    uint32 _priorityReactRangeFillerMax;

    // Event type toggles (only safe, low-frequency events)
    bool _eventsHolidays;
    bool _eventsDayNight;
    bool _eventsWeather;      // Future: weather changes
    bool _eventsTransports;   // Future: transport arrivals
    bool _eventsMinor;        // Call to Arms, fishing, etc.
    uint32 _minorEventChance; // % chance for minor events

    // Group chatter
    bool _useGroupChatter;
    uint32 _questDeduplicationWindow;
    uint32 _combatStateCheckInterval;
    uint32 _lowHealthThreshold;
    uint32 _oomThreshold;

    // Group chatter - reaction chances (0-100)
    uint32 _groupKillChanceNormal;
    uint32 _groupDeathChance;
    uint32 _groupLootChanceGreen;
    uint32 _groupLootChanceBlue;
    uint32 _groupLootChancePurple;
    uint32 _groupLootChanceOrange;
    uint32 _groupQuestObjectiveChance;
    uint32 _groupQuestCompleteChance;
    uint32 _groupQuestObjectiveCooldown;
    uint32 _groupQuestAcceptChance;
    uint32 _groupQuestAcceptCooldown;
    uint32 _groupQuestAcceptDebounceSec;
    uint32 _groupSpellCastChance;
    uint32 _groupSpellCastCooldown;
    uint32 _groupJoinDebounceSec;

    // Group chatter - per-event cooldowns (seconds)
    uint32 _groupKillCooldown;
    uint32 _groupDeathCooldown;
    uint32 _groupLootCooldown;
    // Bot Need/Greed roll comments
    bool _lootRollCommentEnable;
    // Bot memories: discovery is scanned in the worldserver
    bool _memoryEnable;
    bool _lettersEnable;
    uint32 _lettersPollSeconds;
    bool _rumorsEnable;
    uint32 _rumorsRefreshSeconds;
    bool _memoryDiscoveryEnable;
    uint32 _memoryDiscoveryMinLevel;
    uint32 _memoryDiscoveryRange;
    bool _lootRollCommentNeedEnable;
    bool _lootRollCommentGreedEnable;
    bool _lootRollCommentEquipmentEnable;
    bool _lootRollCommentOtherEnable;
    uint32 _lootRollCommentMaxPerItem;
    uint32 _lootRollCommentNeedChance;
    uint32 _lootRollCommentGreedChance;
    uint32 _lootRollCommentNeedCooldown;
    uint32 _lootRollCommentGreedCooldown;
    uint32 _groupPlayerMsgCooldown;

    // Group chatter - new event settings
    uint32 _groupResurrectChance;
    uint32 _groupResurrectCooldown;
    uint32 _groupZoneChance;
    uint32 _groupZoneCooldown;
    uint32 _groupDungeonChance;
    uint32 _groupDungeonCooldown;
    uint32 _groupWipeChance;
    uint32 _groupWipeCooldown;
    uint32 _groupCorpseRunChance;
    uint32 _groupCorpseRunCooldown;
    bool _useFarewell;


    // Group chatter - react-after delays (seconds)
    uint32 _reactDelayJoin;
    uint32 _reactDelayJoinBatch;
    uint32 _reactDelayKill;
    uint32 _reactDelayWipe;
    uint32 _reactDelayDeath;
    uint32 _reactDelayLoot;
    uint32 _reactDelayLootRoll;
    uint32 _reactDelayCombat;
    uint32 _reactDelayPlayerMsg;
    uint32 _reactDelayLevelUp;
    uint32 _reactDelayQuestObjectives;
    uint32 _reactDelayQuestComplete;
    uint32 _reactDelayAchievement;
    uint32 _reactDelaySpellCast;
    uint32 _reactDelayResurrect;
    uint32 _reactDelayCorpseRun;
    uint32 _reactDelayDungeonEntry;
    uint32 _reactDelayZoneTransition;
    uint32 _reactDelayStateCallout;

    uint32 _reactDelayNearbyObject;
    uint32 _reactDelayBGEvent;
    uint32 _reactDelayGeneralMsg;
    uint32 _reactDelayEmote;

    // Group chatter - combat engagement chances (0-100)
    uint32 _combatChanceBoss;
    uint32 _combatChanceElite;
    uint32 _combatChanceNormal;

    // Group chatter - quest objective suppression
    uint32 _questObjSuppressWindow;

    // Group chatter - wipe detection
    uint32 _wipeMinGroupSize;

    // Group chatter - GetReactionDelaySeconds ranges
    uint32 _reactRangeDayNightMin;
    uint32 _reactRangeDayNightMax;
    uint32 _reactRangeHolidayMin;
    uint32 _reactRangeHolidayMax;
    uint32 _reactRangeWeatherMin;
    uint32 _reactRangeWeatherMax;
    uint32 _reactRangeWeatherAmbientMin;
    uint32 _reactRangeWeatherAmbientMax;
    uint32 _reactRangeTransportMin;
    uint32 _reactRangeTransportMax;
    uint32 _reactRangeQuestAcceptMin;
    uint32 _reactRangeQuestAcceptMax;
    uint32 _reactRangeDefaultMin;
    uint32 _reactRangeDefaultMax;

    // Group chatter - nearby object scan
    bool     _nearbyObjectEnable;
    uint32   _nearbyObjectCheckInterval;
    uint32   _nearbyObjectChance;
    uint32   _nearbyObjectCooldown;
    uint32   _nearbyObjectScanRadius;
    uint32   _nearbyObjectNameCooldown;
    uint32   _nearbyObjectMaxObjects;
    bool     _facingEnable;
    // Chance a speaking bot turns toward the player or a party
    // member it addresses (other targets are always faced).
    uint32   _facingPartyChance = 50;

    // Send the LLM's action field as a /e text emote just
    // before the spoken line. When false the action stays
    // inlined in the message as *asterisks*.
    bool     _actionAsEmote;

    // Group chatter - state-triggered callouts
    bool _stateCalloutEnabled;
    bool _stateCalloutLowHealth;
    bool _stateCalloutOom;
    bool _stateCalloutAggro;
    uint32 _stateCalloutChance;   // 0-100
    uint32 _stateCalloutCooldown; // seconds per bot

    // Group chatter - overworld PvP encounters
    bool _pvpChatterEnable;
    uint32 _pvpCombatChance;      // 0-100
    uint32 _pvpKillChance;        // 0-100
    uint32 _pvpDeathChance;       // 0-100
    uint32 _pvpCooldown;          // seconds per group
    uint32 _pvpEnemyCooldown;     // seconds per enemy
    bool _pvpTargetSwitchCallout;

    // Group chatter - duels
    bool _duelChatterEnable;
    uint32 _duelStartChance;      // 0-100
    uint32 _duelEndChance;        // 0-100
    uint32 _duelCooldown;         // seconds per group

    // Pre-cached instant reactions
    bool _preCacheEnable;
    bool _preCacheCombatEnable;
    bool _preCacheStateEnable;
    bool _preCacheSpellEnable;
    uint32 _preCacheDepthCombat;
    uint32 _preCacheDepthState;
    uint32 _preCacheDepthSpell;
    uint32 _preCacheTTLSeconds;
    uint32 _preCacheGeneratePerLoop;
    bool _preCacheFallbackToLive;

    // General channel master toggle (all General-channel chatter:
    // ambient, world events, and player-message replies)
    bool _generalChannelEnable;

    // Alt bots (bots a real player logged in) as General and
    // Guild speakers alongside random bots (issue #98)
    bool _altBotsEnable;

    // General chat reactions
    bool _useGeneralChatReact;
    uint32 _generalChatChance;
    uint32 _generalChatQuestionChance;
    uint32 _generalChatCooldown;
    uint32 _generalChatConversationChance;
    uint32 _generalChatHistoryLimit;

    // Real bot loot announcements in General
    bool _generalLootEnable;
    uint32 _generalLootAggregationDelayMs;
    uint32 _generalLootZoneCooldownSeconds;
    uint32 _generalLootMinQuality;

    // RP enrichment
    uint32 _raceLoreChance;

    // Battleground chatter
    bool _bgChatterEnable;
    uint32 _bgMatchStartChance;
    uint32 _bgNodeEventChance;
    uint32 _bgScoreMilestoneChance;
    uint32 _bgRaidWorkerChance;
    uint32 _bgStatePollingIntervalMs;
    uint32 _bgABTransitionMaxGapMs;
    uint32 _bgABNodeBatchCooldownSec;
    uint32 _bgABPendingMaxAgeSec;
    uint32 _bgABMaxNodesPerBatch;
    std::vector<uint32> _bgABScoreMilestonePercents;
    uint32 _bgABScoreCooldownSec;
    uint32 _bgABObjectiveStatusIntervalSec;
    uint32 _bgABObjectiveStatusChance;
    bool _bgABEnable;
    uint32 _bgABTimerEstimateMaxUncertaintySec;
    uint32 _bgFactualMaxAgeSec;
    uint32 _bgABFactualMaxAgeSec;
    uint32 _bgMatchEndMaxAgeSec;
    uint32 _bgBigEventCooldownSec;
    uint32 _bgIdleChatterChance{25};
    uint32 _bgIdleChatterCooldownSec{30};
    uint32 _bgFlagCarryChatterIntervalSec{45};
    uint32 _bgFlagCarryChatterChance{50};
    uint32 _bgRezChance{20};

    // Raid chatter (PvE)
    bool _raidChatterEnable;
    uint32 _raidBossPullChance;
    uint32 _raidBossKillChance;
    uint32 _raidBossWipeChance;
    bool _raidMoraleEnable;
    uint32 _raidMoraleChance;
    uint32 _raidMoraleCooldown;

    // Guild chatter (ambient guild-channel banter)
    bool _guildChatterEnable{true};
    uint32 _guildChatterChance{15};
    uint32 _guildChatterCooldown{300};
    uint32 _guildChatterScanInterval{30};
    uint32 _guildChatterConversationChance{50};
    uint32 _guildChatterMaxParticipants{3};
    bool _guildMeetGreetingEnable{true};
    uint32 _guildMeetGreetingRadius{25};
    uint32 _guildMeetGreetingCooldownHours{5};
    uint32 _guildMeetFollowUpDelayMin{8};
    uint32 _guildMeetFollowUpDelayMax{15};
    uint32 _guildWorldScanInterval{10};
    bool _guildJoinZoneAnnounceEnable{true};
    uint32 _guildJoinZoneAnnounceChance{35};
    uint32 _guildJoinZoneAnnounceDelaySeconds{8};
    bool _guildNpcEncounterEnable{true};
    uint32 _guildNpcEncounterChance{4};
    uint32 _guildNpcEncounterRadius{30};
    uint32 _guildNpcEncounterCooldown{1200};
    uint32 _guildNpcEncounterPairCooldownHours{6};
    bool _guildPlayerRepliesEnable{true};
    uint32 _guildPlayerReplyDebounceSeconds{2};
    uint32 _guildPlayerIdleSuppressionSeconds{90};
    uint32 _guildPlayerReplyMaxCandidates{12};
    bool _guildLoginGreetingEnable{true};
    uint32 _guildLoginGreetingChance{100};
    uint32 _guildLoginGreetingQuickChance{20};
    uint32 _guildLoginGreetingBusyChance{25};
    uint32 _guildLoginGreetingRetryInterval{5};
    uint32 _guildLoginGreetingReadinessTimeout{90};
    uint32 _guildLoginGreetingMaxCandidates{12};
    bool _guildJoinGreetingEnable{true};
    uint32 _guildJoinGreetingChance{100};
    uint32 _guildJoinGreetingBatchSeconds{10};
    bool _guildRankChangeEnable{true};
    uint32 _guildRankChangeChance{100};
    uint32 _guildRankChangeDebounceSeconds{30};
    uint32 _guildRankChangeNewMemberGraceMinutes{30};
    bool _guildMotdCommentEnable{true};
    uint32 _guildMotdCommentChance{100};
    uint32 _guildMotdCommentDelaySeconds{20};
    uint32 _guildMemberEventMaxCandidates{12};
    uint32 _guildMemberEventMaxDeferSeconds{300};

    // Zone intrusion alerts
    bool _zoneIntrusionEnable;
    uint32 _zoneIntrusionZoneThrottleSec;

    // Open-world PvP reactions
    bool _guildPvpKillEnable{true};
    uint32 _guildPvpKillChance{25};
    uint32 _guildPvpKillCooldown{300};
    uint32 _guildPvpKillGuildCooldown{600};
    bool _guildPvpDeathEnable{true};
    uint32 _guildPvpDeathChance{30};
    uint32 _guildPvpDeathGuildCooldown{600};
    bool _generalPvpDeathEnable{true};
    uint32 _generalPvpDeathChance{15};
    uint32 _generalPvpDeathZoneCooldown{600};
    uint32 _pvpDeathVictimCooldown{1800};

    // Proximity chatter
    bool _proxChatterEnable;
    bool _proxChatterEnableInDungeons;
    bool _proxChatterEnableInRaids;
    uint32 _proxChatterScanInterval;
    uint32 _proxChatterOutdoorScanInterval;
    uint32 _proxChatterInstanceScanInterval;
    uint32 _proxChatterScanRadius;
    uint32 _proxChatterPlayerSayScanRadius;
    // Group awareness: a group member within this many yards of
    // a speaking bot (same map and instance) counts as present.
    uint32 _groupAwarenessNearbyRadius;
    uint32 _proxChatterChance;
    uint32 _proxChatterOutdoorChance;
    uint32 _proxChatterInstanceChance;
    uint32 _proxChatterEntityCooldown;
    uint32 _proxChatterZoneFatigueThreshold;
    uint32 _proxChatterZoneFatigueDecay;
    uint32 _proxChatterConversationChance;
    uint32 _proxChatterPlayerAddressChance;
    uint32 _proxChatterMaxConversationLines;
    uint32 _proxChatterConversationLineDelay;
    uint32 _proxChatterReplyWindowSeconds;
    uint32 _proxChatterReplyMaxTurns;
    uint32 _proxChatterMaxTokensPerLine;
    uint32 _proxChatterFacingResetDelay;
    // Capped at LLM_CHATTER_MAX_REPLY_HOLD_MS where it is used.
    uint32 _proxChatterReplyHoldMs;
    uint32 _proxDirectedMaxExtraReactors;
    uint32 _proxDirectedBotMaxParticipants;
    std::array<uint32, 4> _proxDirectedExtraReactorWeights;
    std::array<uint32, 2> _proxDirectedWitnessReactorWeights;
    uint32 _proxDirectedNPCAsideChance;
    uint32 _proxDirectedMaxLines;
    uint32 _proxDirectedExpirySeconds;

    // Proximity chatter - duel and PvP onlookers
    bool _proxFightEnable;
    uint32 _proxFightDuelChance;           // 0-100
    uint32 _proxFightPvPChance;            // 0-100
    uint32 _proxFightConversationChance;   // 0-100
    uint32 _proxFightSecondMomentChance;   // 0-100
    uint32 _proxFightThirdMomentChance;    // 0-100
    uint32 _proxFightChallengeDelaySeconds;
    uint32 _proxFightMidDelayMinSeconds;
    uint32 _proxFightMidDelayMaxSeconds;
    uint32 _proxFightPendingExpirySeconds;
    uint32 _proxFightCompletedRetentionSeconds;
    uint32 _proxFightLineMaxAgeSeconds;
    uint32 _proxFightSceneCooldownSeconds;
    uint32 _proxFightSceneCellYards;
    std::shared_ptr<std::unordered_set<std::string> const>
            _proxDirectedNameStopwords;
    std::shared_ptr<std::unordered_set<uint32> const>
            _proxSpeakerAllowEntries;
    std::shared_ptr<std::unordered_set<uint32> const>
            _proxSpeakerDenyEntries;
    bool _proxBossDialogueEnable;
    uint32 _proxBossApproachCheckInterval;
    uint32 _proxBossApproachMaxRadius;
    uint32 _proxBossAggroSafetyMargin;
    uint32 _proxBossInitialDelayMin;
    uint32 _proxBossInitialDelayMax;
    uint32 _proxBossRepeatDelayMin;
    uint32 _proxBossRepeatDelayMax;
    uint32 _proxBossRepeatChance;
    uint32 _proxBossRepeatChanceDecay;
    uint32 _proxBossRepeatChanceFloor;
    bool _proxBossUnlimitedAutomaticLines;
    uint32 _proxBossMaxAutomaticLines;
    uint32 _proxBossPresenceReset;
    uint32 _proxBossDirectedReplyCooldown;
    uint32 _proxBossDirectedScanCooldown;
    std::shared_ptr<std::unordered_set<uint32> const>
            _proxBossSpeakerDenyEntries;

    // Emote reaction system
    bool   _emoteReactionsEnable;
    uint32 _emoteMirrorChance;
    uint32 _emoteMirrorCooldown;
    uint32 _emoteReactionChance;
    uint32 _emoteUngroupedBotMirrorChance;
    uint32 _emoteUngroupedBotVerbalReactionChance;
    uint32 _emoteUngroupedBotWitnessReactionChance;
    uint32 _emotePartyBotWitnessChance;
    uint32 _emoteObserverChance;
    uint32 _emoteObserverCooldown;
    uint32 _emoteMoodSpreadChance;
    bool   _emoteNPCMirrorEnable;
    uint32 _emoteNPCVerbalReactionChance;
    uint32 _emoteNPCVerbalCooldown;
    std::shared_ptr<std::unordered_set<uint32> const>
            _emoteCxxScriptExclusionEntries;

    // Free-text emotes (/e, /me). Unlike the ~244 named
    // emotes these carry no id, so they can only ever
    // produce a verbal reaction, never a mirrored anim.
    bool   _emoteCustomEnable;
    uint32 _emoteCustomMaxChars;

private:
    LLMChatterConfig() = default;
};

#define sLLMChatterConfig LLMChatterConfig::instance()

#endif // LLM_CHATTER_CONFIG_H

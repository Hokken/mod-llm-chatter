/*
 * mod-llm-chatter - Shared helpers used across multiple translation units
 */

#include "LLMChatterShared.h"

#include "LLMChatterConfig.h"
#include "LLMChatterBotSource.h"
#include "Channel.h"
#include "ChannelMgr.h"
#include "Chat.h"
#include "Creature.h"
#include "CreatureAI.h"
#include "DatabaseEnv.h"
#include "DBCStores.h"
#include "EventProcessor.h"
#include "GameObject.h"
#include "Group.h"
#include "ItemTemplate.h"
#include "Log.h"
#include "Map.h"
#include "MotionMaster.h"
#include "ObjectAccessor.h"
#include "ObjectMgr.h"
#include "Player.h"
#include "Playerbots.h"
#include "QuestDef.h"
#include "RandomPlayerbotMgr.h"
#include "SpellInfo.h"
#include "StringFormat.h"
#include "Transport.h"
#include "Unit.h"
#include "Util.h"
#include "World.h"
#include "WorldSession.h"
#include "WorldSessionMgr.h"

#include <utf8.h>

#include <algorithm>
#include <array>
#include <cctype>
#include <cstdio>
#include <ctime>
#include <map>
#include <memory>
#include <mutex>
#include <random>
#include <set>
#include <shared_mutex>
#include <sstream>
#include <unordered_map>
#include <unordered_set>
#include <vector>

std::string const& GetCreatureEntryColumn()
{
    // Upstream AzerothCore renamed creature.id1 to
    // creature.id. Resolve the live schema once so all
    // module world-DB queries support both layouts.
    static std::string const column = []() -> std::string
    {
        if (QueryResult result = WorldDatabase.Query(
                "SELECT COLUMN_NAME FROM "
                "information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = 'creature' "
                "AND COLUMN_NAME IN ('id', 'id1') "
                "ORDER BY (COLUMN_NAME = 'id') DESC "
                "LIMIT 1"))
        {
            return (*result)[0].Get<std::string>();
        }
        return "id";
    }();
    return column;
}

namespace
{
// Core has no public membership accessor. Form a pointer to the
// protected base member here, then read it on the actual Player.
// No derived object, downcast, or channel-list copy is involved.
struct PlayerChannelAccess : Player
{
    static auto const& JoinedChannels(Player const& player)
    {
        return player.*&PlayerChannelAccess::m_channels;
    }
};

constexpr uint8 PRIORITY_FILLER =
    static_cast<uint8>(LLMChatterPriorityBand::Filler);
constexpr uint8 PRIORITY_NORMAL =
    static_cast<uint8>(LLMChatterPriorityBand::Normal);
constexpr uint8 PRIORITY_HIGH =
    static_cast<uint8>(LLMChatterPriorityBand::High);
constexpr uint8 PRIORITY_HIGH_LOCAL = PRIORITY_HIGH + 1;
constexpr uint8 PRIORITY_CRITICAL =
    static_cast<uint8>(LLMChatterPriorityBand::Critical);
std::unordered_set<uint32> _namedBossEntries;

using GeneralAudienceSnapshot =
    std::unordered_map<uint64, uint8>;

std::shared_mutex _generalAudienceSnapshotMutex;
std::shared_ptr<GeneralAudienceSnapshot const>
    _generalAudienceSnapshot;

constexpr uint8 GENERAL_AUDIENCE_ALLIANCE = 0x01;
constexpr uint8 GENERAL_AUDIENCE_HORDE = 0x02;

uint64 MakeGeneralAudienceKey(
    uint32 mapId, uint32 zoneId)
{
    return (static_cast<uint64>(mapId) << 32)
        | static_cast<uint64>(zoneId);
}

uint8 GetGeneralAudienceTeamMask(TeamId teamId)
{
    if (teamId == TEAM_ALLIANCE)
        return GENERAL_AUDIENCE_ALLIANCE;
    if (teamId == TEAM_HORDE)
        return GENERAL_AUDIENCE_HORDE;
    return 0;
}

std::string EscapeLogPreview(
    std::string const& text, size_t maxBytes)
{
    auto hexDigit = [](unsigned char value) -> char
    {
        return value < 10
            ? static_cast<char>('0' + value)
            : static_cast<char>('A' + value - 10);
    };

    std::string out;
    out.reserve(std::min(text.size(), maxBytes));

    size_t limit = std::min(text.size(), maxBytes);
    for (size_t i = 0; i < limit; ++i)
    {
        unsigned char c =
            static_cast<unsigned char>(text[i]);
        switch (c)
        {
            case '\\':
                out += "\\\\";
                break;
            case '\'':
                out += "\\'";
                break;
            case '\n':
                out += "\\n";
                break;
            case '\r':
                out += "\\r";
                break;
            case '\t':
                out += "\\t";
                break;
            default:
                if (c >= 32 && c < 127)
                {
                    out += static_cast<char>(c);
                }
                else
                {
                    out += "\\x";
                    out += hexDigit(c >> 4);
                    out += hexDigit(c & 0x0F);
                }
                break;
        }
    }

    if (text.size() > maxBytes)
        out += "...";

    return out;
}

using DelayMember = uint32 LLMChatterConfig::*;

struct EventPriorityRule
{
    const char* eventType;
    uint8 priority;
};

struct ExactRangeDelayRule
{
    const char* eventType;
    DelayMember minMember;
    DelayMember maxMember;
};

struct ExactFixedDelayRule
{
    const char* eventType;
    DelayMember delayMember;
};

struct ExactLiteralDelayRule
{
    const char* eventType;
    uint32 delaySeconds;
};

struct PredicatePriorityRule
{
    bool (*matches)(const std::string& eventType);
    uint8 priority;
};

struct PredicateRangeDelayRule
{
    bool (*matches)(const std::string& eventType);
    DelayMember minMember;
    DelayMember maxMember;
};

struct PredicateFixedDelayRule
{
    bool (*matches)(const std::string& eventType);
    DelayMember delayMember;
};

bool IsBattlegroundEventType(const std::string& eventType)
{
    // All current battleground events use the bg_ prefix.
    // If that namespace grows beyond BG events later, switch this
    // helper to an explicit allow-list.
    return eventType.rfind("bg_", 0) == 0;
}

bool IsRaidEventType(const std::string& eventType)
{
    return eventType.rfind("raid_", 0) == 0;
}

bool IsStateCalloutEventType(const std::string& eventType)
{
    return eventType == "bot_group_low_health"
        || eventType == "bot_group_oom"
        || eventType == "bot_group_aggro_loss";
}

bool IsHolidayBoundaryEventType(
    const std::string& eventType)
{
    return eventType == "holiday_start"
        || eventType == "holiday_end";
}

bool IsQuestAcceptEventType(const std::string& eventType)
{
    return eventType == "bot_group_quest_accept"
        || eventType == "bot_group_quest_accept_batch";
}

bool IsZoneTransitionEventType(
    const std::string& eventType)
{
    return eventType == "bot_group_zone_transition"
        || eventType == "bot_group_subzone_change";
}

bool IsEmoteReactionEventType(
    const std::string& eventType)
{
    return eventType == "bot_group_emote_reaction"
        || eventType == "bot_group_emote_observer";
}

template <typename Rule, size_t N>
const Rule* FindExactRule(
    const std::array<Rule, N>& rules,
    const std::string& eventType)
{
    for (auto const& rule : rules)
        if (eventType == rule.eventType)
            return &rule;

    return nullptr;
}

template <typename Rule, size_t N>
const Rule* FindPredicateRule(
    const std::array<Rule, N>& rules,
    const std::string& eventType)
{
    for (auto const& rule : rules)
        if (rule.matches(eventType))
            return &rule;

    return nullptr;
}

uint32 RollConfiguredDelay(
    DelayMember minMember,
    DelayMember maxMember)
{
    return urand(
        sLLMChatterConfig->*minMember,
        sLLMChatterConfig->*maxMember);
}

constexpr std::array<EventPriorityRule, 49>
    kTierPriorityRules = {{
        {"bot_group_combat",        PRIORITY_CRITICAL},
        {"bot_group_spell_cast",    PRIORITY_CRITICAL},
        {"bot_group_nearby_object", PRIORITY_CRITICAL},
        {"weather_change",          PRIORITY_CRITICAL},
        {"transport_arrives",       PRIORITY_CRITICAL},
        {"bg_flag_picked_up",       PRIORITY_CRITICAL},
        {"bg_flag_dropped",         PRIORITY_CRITICAL},
        {"bg_flag_captured",        PRIORITY_CRITICAL},
        {"bg_flag_returned",        PRIORITY_CRITICAL},
        {"bg_node_contested",       PRIORITY_CRITICAL},
        {"bg_node_captured",        PRIORITY_CRITICAL},
        {"raid_boss_pull",          PRIORITY_CRITICAL},
        {"raid_boss_kill",          PRIORITY_CRITICAL},
        {"raid_boss_wipe",          PRIORITY_CRITICAL},
        {"bot_group_player_msg",    PRIORITY_HIGH_LOCAL},
        {"player_general_msg",      PRIORITY_HIGH},
        {"guild_player_message",    PRIORITY_HIGH},
        {"guild_login_greeting",    PRIORITY_HIGH},
        {"bot_group_death",         PRIORITY_HIGH},
        {"bot_group_wipe",          PRIORITY_HIGH},
        {"bot_group_duel_start",    PRIORITY_HIGH},
        {"bot_group_duel_end",      PRIORITY_HIGH},
        {"bot_group_join",          PRIORITY_HIGH},
        {"bot_group_join_batch",    PRIORITY_HIGH},
        // A roll stays open for one minute; the reason
        // must arrive while the others still decide.
        {"bot_group_loot_roll",     PRIORITY_HIGH},
        {"bg_match_start",          PRIORITY_HIGH},
        {"bg_pvp_kill",             PRIORITY_HIGH},
        {"guild_pvp_kill",          PRIORITY_NORMAL},
        {"guild_pvp_death",         PRIORITY_NORMAL},
        {"zone_pvp_death",          PRIORITY_NORMAL},
        {"player_enters_zone",      PRIORITY_HIGH},
        {"bg_idle_chatter",         PRIORITY_FILLER},
        {"raid_idle_morale",        PRIORITY_FILLER},
        {"guild_idle_chatter",      PRIORITY_FILLER},
        {"weather_ambient",         PRIORITY_FILLER},
        {"minor_event",             PRIORITY_FILLER},
        {"day_night_transition",    PRIORITY_FILLER},
        {"proximity_say",           PRIORITY_FILLER},
        {"proximity_conversation",  PRIORITY_FILLER},
        {"proximity_reply",         PRIORITY_HIGH},
        {"proximity_boss_approach", PRIORITY_NORMAL},
        {"proximity_boss_player_say", PRIORITY_HIGH},
        {"proximity_player_say",
            PRIORITY_HIGH},
        {"proximity_player_conversation",
            PRIORITY_HIGH},
        {"proximity_player_emote", PRIORITY_HIGH},
        {"guild_meet_greeting",     PRIORITY_HIGH},
        {"guild_join_zone_announce", PRIORITY_NORMAL},
        {"guild_npc_encounter",     PRIORITY_FILLER},
        // Memory only: no line waits on it.
        {"bot_group_discovery",     PRIORITY_FILLER},
    }};

constexpr std::array<PredicatePriorityRule, 1>
    kTierPriorityPredicateRules = {{
        {IsStateCalloutEventType, PRIORITY_CRITICAL},
    }};

constexpr std::array<EventPriorityRule, 27>
    kLegacyPriorityRules = {{
        {"player_general_msg",       8},
        {"guild_player_message",     8},
        {"guild_login_greeting",     8},
        {"day_night_transition",     7},
        {"transport_arrives",        6},
        {"player_enters_zone",       6},
        {"weather_change",           5},
        {"bot_group_nearby_object",  5},
        {"weather_ambient",          3},
        {"bot_group_zone_transition", 3},
        {"bot_group_subzone_change", 3},
        {"holiday_start",            2},
        {"holiday_end",              2},
        {"minor_event",              2},
        {"bot_group_combat",         2},
        {"bot_group_join",           0},
        {"bot_group_join_batch",     0},
        {"raid_idle_morale",         0},
        {"guild_idle_chatter",       0},
        {"proximity_say",           0},
        {"proximity_conversation",  0},
        {"proximity_reply",         2},
        {"proximity_boss_approach", 1},
        {"proximity_boss_player_say", 2},
        {"proximity_player_say",          2},
        {"proximity_player_conversation", 2},
        {"proximity_player_emote",        2},
    }};

constexpr std::array<PredicatePriorityRule, 1>
    kLegacyPriorityPredicateRules = {{
        {IsStateCalloutEventType, 2},
    }};

struct TierDelayRule
{
    uint8 minimumPriority;
    DelayMember minMember;
    DelayMember maxMember;
};

constexpr std::array<TierDelayRule, 4>
    kTierDelayRules = {{
        {
            PRIORITY_CRITICAL,
            &LLMChatterConfig::_priorityReactRangeCriticalMin,
            &LLMChatterConfig::_priorityReactRangeCriticalMax,
        },
        {
            PRIORITY_HIGH,
            &LLMChatterConfig::_priorityReactRangeHighMin,
            &LLMChatterConfig::_priorityReactRangeHighMax,
        },
        {
            PRIORITY_NORMAL,
            &LLMChatterConfig::_priorityReactRangeNormalMin,
            &LLMChatterConfig::_priorityReactRangeNormalMax,
        },
        {
            PRIORITY_FILLER,
            &LLMChatterConfig::_priorityReactRangeFillerMin,
            &LLMChatterConfig::_priorityReactRangeFillerMax,
        },
    }};

constexpr std::array<ExactRangeDelayRule, 4>
    kLegacyExactRangeDelayRules = {{
        {
            "day_night_transition",
            &LLMChatterConfig::_reactRangeDayNightMin,
            &LLMChatterConfig::_reactRangeDayNightMax,
        },
        {
            "weather_change",
            &LLMChatterConfig::_reactRangeWeatherMin,
            &LLMChatterConfig::_reactRangeWeatherMax,
        },
        {
            "weather_ambient",
            &LLMChatterConfig::_reactRangeWeatherAmbientMin,
            &LLMChatterConfig::_reactRangeWeatherAmbientMax,
        },
        {
            "transport_arrives",
            &LLMChatterConfig::_reactRangeTransportMin,
            &LLMChatterConfig::_reactRangeTransportMax,
        },
    }};

constexpr std::array<PredicateRangeDelayRule, 2>
    kLegacyPredicateRangeDelayRules = {{
        {
            IsHolidayBoundaryEventType,
            &LLMChatterConfig::_reactRangeHolidayMin,
            &LLMChatterConfig::_reactRangeHolidayMax,
        },
        {
            IsQuestAcceptEventType,
            &LLMChatterConfig::_reactRangeQuestAcceptMin,
            &LLMChatterConfig::_reactRangeQuestAcceptMax,
        },
    }};

constexpr std::array<ExactFixedDelayRule, 19>
    kLegacyExactFixedDelayRules = {{
        {"bot_group_join",             &LLMChatterConfig::_reactDelayJoin},
        {
            "bot_group_join_batch",
            &LLMChatterConfig::_reactDelayJoinBatch,
        },
        {"bot_group_kill",             &LLMChatterConfig::_reactDelayKill},
        {"bot_group_wipe",             &LLMChatterConfig::_reactDelayWipe},
        {"bot_group_death",            &LLMChatterConfig::_reactDelayDeath},
        {"bot_group_loot",             &LLMChatterConfig::_reactDelayLoot},
        {
            "bot_group_loot_roll",
            &LLMChatterConfig::_reactDelayLootRoll,
        },
        {"bot_group_combat",           &LLMChatterConfig::_reactDelayCombat},
        {
            "bot_group_player_msg",
            &LLMChatterConfig::_reactDelayPlayerMsg,
        },
        {
            "bot_group_levelup",
            &LLMChatterConfig::_reactDelayLevelUp,
        },
        {
            "bot_group_quest_objectives",
            &LLMChatterConfig::_reactDelayQuestObjectives,
        },
        {
            "bot_group_quest_complete",
            &LLMChatterConfig::_reactDelayQuestComplete,
        },
        {
            "bot_group_achievement",
            &LLMChatterConfig::_reactDelayAchievement,
        },
        {
            "bot_group_spell_cast",
            &LLMChatterConfig::_reactDelaySpellCast,
        },
        {
            "bot_group_resurrect",
            &LLMChatterConfig::_reactDelayResurrect,
        },
        {
            "bot_group_corpse_run",
            &LLMChatterConfig::_reactDelayCorpseRun,
        },
        {
            "bot_group_dungeon_entry",
            &LLMChatterConfig::_reactDelayDungeonEntry,
        },
        {
            "bot_group_nearby_object",
            &LLMChatterConfig::_reactDelayNearbyObject,
        },
        {
            "player_general_msg",
            &LLMChatterConfig::_reactDelayGeneralMsg,
        },
    }};

constexpr std::array<PredicateFixedDelayRule, 5>
    kLegacyPredicateFixedDelayRules = {{
        {
            IsZoneTransitionEventType,
            &LLMChatterConfig::_reactDelayZoneTransition,
        },
        {
            IsStateCalloutEventType,
            &LLMChatterConfig::_reactDelayStateCallout,
        },
        {
            IsBattlegroundEventType,
            &LLMChatterConfig::_reactDelayBGEvent,
        },
        {
            IsRaidEventType,
            // Preserve the historical shared BG/Raid delay bucket.
            &LLMChatterConfig::_reactDelayBGEvent,
        },
        {
            IsEmoteReactionEventType,
            &LLMChatterConfig::_reactDelayEmote,
        },
    }};

constexpr std::array<ExactLiteralDelayRule, 5>
    kLegacyExactLiteralDelayRules = {{
        {"player_enters_zone", 2},
        {"proximity_reply", 1},
        {"proximity_player_say", 1},
        {"proximity_player_conversation", 1},
        {"proximity_player_emote", 1},
    }};

std::string GetBotRoleName(Player* player)
{
    if (!player)
        return "dps";

    PlayerbotAI* ai = GET_PLAYERBOT_AI(player);
    if (!ai)
        return "dps";

    if (PlayerbotAI::IsTank(player))
        return "tank";
    if (PlayerbotAI::IsHeal(player))
        return "healer";
    if (PlayerbotAI::IsRanged(player))
        return "ranged_dps";
    return "melee_dps";
}

uint8 GetTierPriority(const std::string& eventType)
{
    if (const auto* predicateRule = FindPredicateRule(
            kTierPriorityPredicateRules,
            eventType))
        return predicateRule->priority;

    if (const auto* exactRule = FindExactRule(
            kTierPriorityRules,
            eventType))
        return exactRule->priority;

    return PRIORITY_NORMAL;
}

uint8 GetLegacyPriority(const std::string& eventType)
{
    if (const auto* predicateRule = FindPredicateRule(
            kLegacyPriorityPredicateRules,
            eventType))
        return predicateRule->priority;

    if (const auto* exactRule = FindExactRule(
            kLegacyPriorityRules,
            eventType))
        return exactRule->priority;

    // Historical default for most group and battleground event
    // producers was inline priority 1.
    return 1;
}

uint32 GetTierReactionDelaySeconds(
    const std::string& eventType)
{
    uint8 priority = GetTierPriority(eventType);

    for (auto const& rule : kTierDelayRules)
        if (priority >= rule.minimumPriority)
            return RollConfiguredDelay(
                rule.minMember,
                rule.maxMember);

    return RollConfiguredDelay(
        &LLMChatterConfig::_priorityReactRangeFillerMin,
        &LLMChatterConfig::_priorityReactRangeFillerMax);
}

uint32 GetLegacyReactionDelaySeconds(
    const std::string& eventType)
{
    if (const auto* exactRangeRule = FindExactRule(
            kLegacyExactRangeDelayRules,
            eventType))
        return RollConfiguredDelay(
            exactRangeRule->minMember,
            exactRangeRule->maxMember);

    if (const auto* predicateRangeRule = FindPredicateRule(
            kLegacyPredicateRangeDelayRules,
            eventType))
        return RollConfiguredDelay(
            predicateRangeRule->minMember,
            predicateRangeRule->maxMember);

    if (const auto* exactFixedRule = FindExactRule(
            kLegacyExactFixedDelayRules,
            eventType))
        return sLLMChatterConfig->*(exactFixedRule->delayMember);

    if (const auto* literalFixedRule = FindExactRule(
            kLegacyExactLiteralDelayRules,
            eventType))
        return literalFixedRule->delaySeconds;

    if (const auto* predicateFixedRule = FindPredicateRule(
            kLegacyPredicateFixedDelayRules,
            eventType))
        return sLLMChatterConfig->*(predicateFixedRule->delayMember);

    return RollConfiguredDelay(
        &LLMChatterConfig::_reactRangeDefaultMin,
        &LLMChatterConfig::_reactRangeDefaultMax);
}

const char* GetQualityColor(uint8 quality)
{
    switch (quality)
    {
        case 0: return "9d9d9d";
        case 1: return "ffffff";
        case 2: return "1eff00";
        case 3: return "0070dd";
        case 4: return "a335ee";
        case 5: return "ff8000";
        default: return "ffffff";
    }
}

std::string ConvertItemLinks(const std::string& text)
{
    std::string result = text;
    size_t pos = 0;

    while ((pos = result.find("[[item:", pos)) != std::string::npos)
    {
        size_t endPos = result.find("]]", pos);
        if (endPos == std::string::npos)
            break;

        std::string content = result.substr(pos + 7, endPos - pos - 7);
        size_t firstColon = content.find(':');
        size_t lastColon = content.rfind(':');

        if (firstColon != std::string::npos
            && lastColon != std::string::npos
            && firstColon != lastColon)
        {
            std::string idStr = content.substr(0, firstColon);
            std::string name =
                content.substr(
                    firstColon + 1,
                    lastColon - firstColon - 1);
            std::string qualityStr = content.substr(lastColon + 1);

            try
            {
                uint32 itemId = std::stoul(idStr);
                uint8 quality =
                    static_cast<uint8>(std::stoul(qualityStr));
                std::ostringstream link;
                link << "|cff" << GetQualityColor(quality)
                     << "|Hitem:" << itemId
                     << ":0:0:0:0:0:0:0:0|h[" << name
                     << "]|h|r";
                result.replace(pos, endPos - pos + 2, link.str());
                pos += link.str().length();
            }
            catch (...)
            {
                pos = endPos + 2;
            }
        }
        else
        {
            pos = endPos + 2;
        }
    }

    return result;
}

std::string ConvertQuestLinks(const std::string& text)
{
    std::string result = text;
    size_t pos = 0;

    while ((pos = result.find("[[quest:", pos)) != std::string::npos)
    {
        size_t endPos = result.find("]]", pos);
        if (endPos == std::string::npos)
            break;

        std::string content = result.substr(pos + 8, endPos - pos - 8);
        size_t firstColon = content.find(':');
        size_t lastColon = content.rfind(':');

        if (firstColon != std::string::npos
            && lastColon != std::string::npos
            && firstColon != lastColon)
        {
            std::string idStr = content.substr(0, firstColon);
            std::string name =
                content.substr(
                    firstColon + 1,
                    lastColon - firstColon - 1);
            std::string levelStr = content.substr(lastColon + 1);

            try
            {
                uint32 questId = std::stoul(idStr);
                uint32 level = std::stoul(levelStr);
                std::ostringstream link;
                link << "|cffffff00|Hquest:" << questId << ":"
                     << level << "|h[" << name << "]|h|r";
                result.replace(pos, endPos - pos + 2, link.str());
                pos += link.str().length();
            }
            catch (...)
            {
                pos = endPos + 2;
            }
        }
        else
        {
            pos = endPos + 2;
        }
    }

    return result;
}

std::string ConvertNpcLinks(const std::string& text)
{
    std::string result = text;
    size_t pos = 0;

    while ((pos = result.find("[[npc:", pos)) != std::string::npos)
    {
        size_t endPos = result.find("]]", pos);
        if (endPos == std::string::npos)
            break;

        std::string content = result.substr(pos + 6, endPos - pos - 6);
        size_t colonPos = content.find(':');

        if (colonPos != std::string::npos)
        {
            std::string name = content.substr(colonPos + 1);
            std::string coloredName = "|cff00ff00" + name + "|r";
            result.replace(pos, endPos - pos + 2, coloredName);
            pos += coloredName.length();
        }
        else
        {
            pos = endPos + 2;
        }
    }

    return result;
}

std::string ConvertSpellLinks(const std::string& text)
{
    std::string result = text;
    size_t pos = 0;

    while ((pos = result.find("[[spell:", pos)) != std::string::npos)
    {
        size_t endPos = result.find("]]", pos);
        if (endPos == std::string::npos)
            break;

        std::string content = result.substr(pos + 8, endPos - pos - 8);
        size_t colonPos = content.find(':');

        if (colonPos != std::string::npos)
        {
            std::string idStr = content.substr(0, colonPos);
            std::string name = content.substr(colonPos + 1);

            try
            {
                uint32 spellId = std::stoul(idStr);
                std::ostringstream link;
                link << "|cff71d5ff|Hspell:" << spellId << "|h["
                     << name << "]|h|r";
                result.replace(pos, endPos - pos + 2, link.str());
                pos += link.str().length();
            }
            catch (...)
            {
                pos = endPos + 2;
            }
        }
        else
        {
            pos = endPos + 2;
        }
    }

    return result;
}

uint32 LookupTextEmoteId(const std::string& emoteName)
{
    static const std::unordered_map<std::string, uint32> emoteMap = {
        {"agree", TEXT_EMOTE_AGREE},
        {"amaze", TEXT_EMOTE_AMAZE},
        {"angry", TEXT_EMOTE_ANGRY},
        {"apologize", TEXT_EMOTE_APOLOGIZE},
        {"applaud", TEXT_EMOTE_APPLAUD},
        {"bashful", TEXT_EMOTE_BASHFUL},
        {"beckon", TEXT_EMOTE_BECKON},
        {"beg", TEXT_EMOTE_BEG},
        {"bite", TEXT_EMOTE_BITE},
        {"bleed", TEXT_EMOTE_BLEED},
        {"blink", TEXT_EMOTE_BLINK},
        {"blush", TEXT_EMOTE_BLUSH},
        {"bonk", TEXT_EMOTE_BONK},
        {"bored", TEXT_EMOTE_BORED},
        {"bounce", TEXT_EMOTE_BOUNCE},
        {"brb", TEXT_EMOTE_BRB},
        {"bow", TEXT_EMOTE_BOW},
        {"burp", TEXT_EMOTE_BURP},
        {"bye", TEXT_EMOTE_BYE},
        {"cackle", TEXT_EMOTE_CACKLE},
        {"cheer", TEXT_EMOTE_CHEER},
        {"chicken", TEXT_EMOTE_CHICKEN},
        {"chuckle", TEXT_EMOTE_CHUCKLE},
        {"clap", TEXT_EMOTE_CLAP},
        {"confused", TEXT_EMOTE_CONFUSED},
        {"congratulate", TEXT_EMOTE_CONGRATULATE},
        {"cough", TEXT_EMOTE_COUGH},
        {"cower", TEXT_EMOTE_COWER},
        {"crack", TEXT_EMOTE_CRACK},
        {"cringe", TEXT_EMOTE_CRINGE},
        {"cry", TEXT_EMOTE_CRY},
        {"curious", TEXT_EMOTE_CURIOUS},
        {"curtsey", TEXT_EMOTE_CURTSEY},
        {"dance", TEXT_EMOTE_DANCE},
        {"drink", TEXT_EMOTE_DRINK},
        {"drool", TEXT_EMOTE_DROOL},
        {"eat", TEXT_EMOTE_EAT},
        {"eye", TEXT_EMOTE_EYE},
        // farewell not in 3.3.5a
        {"fart", TEXT_EMOTE_FART},
        {"fidget", TEXT_EMOTE_FIDGET},
        {"flex", TEXT_EMOTE_FLEX},
        {"frown", TEXT_EMOTE_FROWN},
        {"gasp", TEXT_EMOTE_GASP},
        {"gaze", TEXT_EMOTE_GAZE},
        {"giggle", TEXT_EMOTE_GIGGLE},
        {"glare", TEXT_EMOTE_GLARE},
        {"gloat", TEXT_EMOTE_GLOAT},
        {"greet", TEXT_EMOTE_GREET},
        {"grin", TEXT_EMOTE_GRIN},
        {"groan", TEXT_EMOTE_GROAN},
        {"grovel", TEXT_EMOTE_GROVEL},
        {"guffaw", TEXT_EMOTE_GUFFAW},
        {"hail", TEXT_EMOTE_HAIL},
        {"happy", TEXT_EMOTE_HAPPY},
        {"hello", TEXT_EMOTE_HELLO},
        {"hug", TEXT_EMOTE_HUG},
        {"hungry", TEXT_EMOTE_HUNGRY},
        {"kiss", TEXT_EMOTE_KISS},
        {"kneel", TEXT_EMOTE_KNEEL},
        {"laugh", TEXT_EMOTE_LAUGH},
        {"laydown", TEXT_EMOTE_LAYDOWN},
        // massage not in 3.3.5a
        {"moan", TEXT_EMOTE_MOAN},
        {"moon", TEXT_EMOTE_MOON},
        {"mourn", TEXT_EMOTE_MOURN},
        {"no", TEXT_EMOTE_NO},
        {"nod", TEXT_EMOTE_NOD},
        {"nosepick", TEXT_EMOTE_NOSEPICK},
        {"panic", TEXT_EMOTE_PANIC},
        {"peer", TEXT_EMOTE_PEER},
        {"plead", TEXT_EMOTE_PLEAD},
        {"point", TEXT_EMOTE_POINT},
        {"poke", TEXT_EMOTE_POKE},
        {"pray", TEXT_EMOTE_PRAY},
        {"ready", TEXT_EMOTE_READY},
        {"roar", TEXT_EMOTE_ROAR},
        {"rude", TEXT_EMOTE_RUDE},
        {"salute", TEXT_EMOTE_SALUTE},
        {"scratch", TEXT_EMOTE_SCRATCH},
        {"sexy", TEXT_EMOTE_SEXY},
        {"shake", TEXT_EMOTE_SHAKE},
        {"shout", TEXT_EMOTE_SHOUT},
        {"shrug", TEXT_EMOTE_SHRUG},
        {"shy", TEXT_EMOTE_SHY},
        {"sigh", TEXT_EMOTE_SIGH},
        {"sit", TEXT_EMOTE_SIT},
        {"sleep", TEXT_EMOTE_SLEEP},
        {"snarl", TEXT_EMOTE_SNARL},
        {"spit", TEXT_EMOTE_SPIT},
        {"stare", TEXT_EMOTE_STARE},
        {"surprised", TEXT_EMOTE_SURPRISED},
        {"surrender", TEXT_EMOTE_SURRENDER},
        {"talk", TEXT_EMOTE_TALK},
        {"talkex", TEXT_EMOTE_TALKEX},
        {"talkq", TEXT_EMOTE_TALKQ},
        {"tap", TEXT_EMOTE_TAP},
        {"thank", TEXT_EMOTE_THANK},
        {"threaten", TEXT_EMOTE_THREATEN},
        {"tired", TEXT_EMOTE_TIRED},
        {"victory", TEXT_EMOTE_VICTORY},
        {"wave", TEXT_EMOTE_WAVE},
        {"welcome", TEXT_EMOTE_WELCOME},
        {"whine", TEXT_EMOTE_WHINE},
        {"whistle", TEXT_EMOTE_WHISTLE},
        {"work", TEXT_EMOTE_WORK},
        {"yawn", TEXT_EMOTE_YAWN},
        {"boggle", TEXT_EMOTE_BOGGLE},
        {"calm", TEXT_EMOTE_CALM},
        {"cold", TEXT_EMOTE_COLD},
        {"comfort", TEXT_EMOTE_COMFORT},
        {"cuddle", TEXT_EMOTE_CUDDLE},
        {"duck", TEXT_EMOTE_DUCK},
        {"insult", TEXT_EMOTE_INSULT},
        {"introduce", TEXT_EMOTE_INTRODUCE},
        {"jk", TEXT_EMOTE_JK},
        {"lick", TEXT_EMOTE_LICK},
        {"listen", TEXT_EMOTE_LISTEN},
        {"lost", TEXT_EMOTE_LOST},
        {"mock", TEXT_EMOTE_MOCK},
        {"ponder", TEXT_EMOTE_PONDER},
        {"rofl", TEXT_EMOTE_ROFL},
        {"pounce", TEXT_EMOTE_POUNCE},
        {"praise", TEXT_EMOTE_PRAISE},
        {"purr", TEXT_EMOTE_PURR},
        {"puzzle", TEXT_EMOTE_PUZZLE},
        {"raise", TEXT_EMOTE_RAISE},
        {"shimmy", TEXT_EMOTE_SHIMMY},
        {"shiver", TEXT_EMOTE_SHIVER},
        {"shoo", TEXT_EMOTE_SHOO},
        {"slap", TEXT_EMOTE_SLAP},
        {"smirk", TEXT_EMOTE_SMIRK},
        {"sniff", TEXT_EMOTE_SNIFF},
        {"snub", TEXT_EMOTE_SNUB},
        {"soothe", TEXT_EMOTE_SOOTHE},
        {"stink", TEXT_EMOTE_STINK},
        {"taunt", TEXT_EMOTE_TAUNT},
        {"tease", TEXT_EMOTE_TEASE},
        {"thirsty", TEXT_EMOTE_THIRSTY},
        {"veto", TEXT_EMOTE_VETO},
        {"snicker", TEXT_EMOTE_SNICKER},
        {"stand", TEXT_EMOTE_STAND},
        {"tickle", TEXT_EMOTE_TICKLE},
        {"violin", TEXT_EMOTE_VIOLIN},
        {"smile", TEXT_EMOTE_SMILE},
        {"rasp", TEXT_EMOTE_RASP},
        {"pity", TEXT_EMOTE_PITY},
        {"growl", TEXT_EMOTE_GROWL},
        {"bark", TEXT_EMOTE_BARK},
        {"scared", TEXT_EMOTE_SCARED},
        {"flop", TEXT_EMOTE_FLOP},
        {"love", TEXT_EMOTE_LOVE},
        {"moo", TEXT_EMOTE_MOO},
        {"commend", TEXT_EMOTE_COMMEND},
        {"train", TEXT_EMOTE_TRAIN},
        {"helpme", TEXT_EMOTE_HELPME},
        {"incoming", TEXT_EMOTE_INCOMING},
        {"charge", TEXT_EMOTE_CHARGE},
        {"flee", TEXT_EMOTE_FLEE},
        {"attacktarget", TEXT_EMOTE_ATTACKMYTARGET},
        {"oom", TEXT_EMOTE_OOM},
        {"follow", TEXT_EMOTE_FOLLOW},
        {"wait", TEXT_EMOTE_WAIT},
        {"healme", TEXT_EMOTE_HEALME},
        {"openfire", TEXT_EMOTE_OPENFIRE},
        {"flirt", TEXT_EMOTE_FLIRT},
        {"joke", TEXT_EMOTE_JOKE},
        {"golfclap", TEXT_EMOTE_GOLFCLAP},
        {"wink", TEXT_EMOTE_WINK},
        {"pat", TEXT_EMOTE_PAT},
        {"serious", TEXT_EMOTE_SERIOUS},
        {"goodluck", TEXT_EMOTE_GOODLUCK},
        {"blame", TEXT_EMOTE_BLAME},
        {"blank", TEXT_EMOTE_BLANK},
        {"brandish", TEXT_EMOTE_BRANDISH},
        {"breath", TEXT_EMOTE_BREATH},
        {"disagree", TEXT_EMOTE_DISAGREE},
        {"doubt", TEXT_EMOTE_DOUBT},
        {"embarrass", TEXT_EMOTE_EMBARRASS},
        {"encourage", TEXT_EMOTE_ENCOURAGE},
        {"enemy", TEXT_EMOTE_ENEMY},
        {"eyebrow", TEXT_EMOTE_EYEBROW},
        {"toast", TEXT_EMOTE_TOAST},
        {"fail", TEXT_EMOTE_FAIL},
        {"highfive", TEXT_EMOTE_HIGHFIVE},
        {"absent", TEXT_EMOTE_ABSENT},
        {"arm", TEXT_EMOTE_ARM},
        {"awe", TEXT_EMOTE_AWE},
        {"backpack", TEXT_EMOTE_BACKPACK},
        {"badfeeling", TEXT_EMOTE_BADFEELING},
        {"challenge", TEXT_EMOTE_CHALLENGE},
        {"chug", TEXT_EMOTE_CHUG},
        {"ding", TEXT_EMOTE_DING},
        {"facepalm", TEXT_EMOTE_FACEPALM},
        {"faint", TEXT_EMOTE_FAINT},
        {"go", TEXT_EMOTE_GO},
        {"going", TEXT_EMOTE_GOING},
        {"glower", TEXT_EMOTE_GLOWER},
        {"headache", TEXT_EMOTE_HEADACHE},
        {"hiccup", TEXT_EMOTE_HICCUP},
        {"hiss", TEXT_EMOTE_HISS},
        {"holdhand", TEXT_EMOTE_HOLDHAND},
        {"hurry", TEXT_EMOTE_HURRY},
        {"idea", TEXT_EMOTE_IDEA},
        {"jealous", TEXT_EMOTE_JEALOUS},
        {"luck", TEXT_EMOTE_LUCK},
        {"map", TEXT_EMOTE_MAP},
        {"mercy", TEXT_EMOTE_MERCY},
        {"mutter", TEXT_EMOTE_MUTTER},
        {"nervous", TEXT_EMOTE_NERVOUS},
        {"offer", TEXT_EMOTE_OFFER},
        {"pet", TEXT_EMOTE_PET},
        {"pinch", TEXT_EMOTE_PINCH},
        {"proud", TEXT_EMOTE_PROUD},
        {"promise", TEXT_EMOTE_PROMISE},
        {"pulse", TEXT_EMOTE_PULSE},
        {"punch", TEXT_EMOTE_PUNCH},
        {"pout", TEXT_EMOTE_POUT},
        {"regret", TEXT_EMOTE_REGRET},
        {"revenge", TEXT_EMOTE_REVENGE},
        {"rolleyes", TEXT_EMOTE_ROLLEYES},
        {"ruffle", TEXT_EMOTE_RUFFLE},
        {"sad", TEXT_EMOTE_SAD},
        {"scoff", TEXT_EMOTE_SCOFF},
        {"scold", TEXT_EMOTE_SCOLD},
        {"scowl", TEXT_EMOTE_SCOWL},
        {"search", TEXT_EMOTE_SEARCH},
        {"shakefist", TEXT_EMOTE_SHAKEFIST},
        {"shifty", TEXT_EMOTE_SHIFTY},
        {"shudder", TEXT_EMOTE_SHUDDER},
        {"signal", TEXT_EMOTE_SIGNAL},
        {"silence", TEXT_EMOTE_SILENCE},
        {"sing", TEXT_EMOTE_SING},
        {"smack", TEXT_EMOTE_SMACK},
        {"sneak", TEXT_EMOTE_SNEAK},
        {"sneeze", TEXT_EMOTE_SNEEZE},
        {"snort", TEXT_EMOTE_SNORT},
        {"squeal", TEXT_EMOTE_SQUEAL},
        {"suspicious", TEXT_EMOTE_SUSPICIOUS},
        {"think", TEXT_EMOTE_THINK},
        {"truce", TEXT_EMOTE_TRUCE},
        {"twiddle", TEXT_EMOTE_TWIDDLE},
        {"warn", TEXT_EMOTE_WARN},
        {"snap", TEXT_EMOTE_SNAP},
        {"charm", TEXT_EMOTE_CHARM},
        {"coverears", TEXT_EMOTE_COVEREARS},
        {"crossarms", TEXT_EMOTE_CROSSARMS},
        {"look", TEXT_EMOTE_LOOK},
        {"object", TEXT_EMOTE_OBJECT},
        {"sweat", TEXT_EMOTE_SWEAT},
        {"yw", TEXT_EMOTE_YW},
    };

    auto it = emoteMap.find(emoteName);
    if (it != emoteMap.end())
        return it->second;

    return 0;
}
}

bool IsUnitPerceivableBy(Player* viewer, Unit* unit)
{
    if (!viewer || !unit)
        return false;
    if (!viewer->IsInWorld() || !unit->IsInWorld())
        return false;
    if (!viewer->IsInMap(unit))
        return false;
    if (!viewer->IsWithinDistInMap(
            unit, viewer->GetVisibilityRange()))
        return false;
    // distanceCheck=true: also apply the core sight range.
    return viewer->CanSeeOrDetect(unit, false, true);
}

bool IsPlayerBot(Player* player)
{
    if (!player)
        return false;

    WorldSession* session = player->GetSession();
    if (session && session->IsHeadless())
        return true;

    PlayerbotAI* ai = GET_PLAYERBOT_AI(player);
    if (!ai)
        return false;

    // During playerbot login, the socketless bot
    // WorldSession exists before PlayerbotAI master
    // state is always available. IsHeadless()
    // handles that timing window. A user-controlled
    // self-bot uses a real client session and sets
    // master == bot, so IsSelfBot() keeps it in
    // the real-player side of chatter ownership.
    return !IsSelfBot(player);
}

bool IsInOverworld(Player* player)
{
    if (!player)
        return false;

    WorldSession* session = player->GetSession();
    if (!session || session->PlayerLoading())
        return false;

    Map* map = player->GetMap();
    if (!map)
        return false;

    return !map->Instanceable();
}

bool IsGroupedWithRealPlayer(Player* player)
{
    if (!player)
        return false;

    Group* group = player->GetGroup();
    if (!group)
        return false;

    for (GroupReference* itr = group->GetFirstMember();
         itr != nullptr; itr = itr->next())
    {
        Player* member = itr->GetSource();
        if (member && member != player
            && !IsPlayerBot(member))
            return true;
    }

    return false;
}

std::vector<Player*> GetChatterBots()
{
    std::vector<Player*> bots;
    std::set<ObjectGuid> seen;
    for (auto const& pair : sRandomPlayerbotMgr.GetAllBots())
    {
        LLMChatterBotSource::AppendUniqueBot(
            bots, seen, pair.first, pair.second);
    }

    if (!sLLMChatterConfig || !sLLMChatterConfig->_altBotsEnable)
        return bots;

    // Alt bots live in their owner's holder; bot sessions are not
    // registered with sWorldSessionMgr, so walk the owners.
    for (auto const& pair : sWorldSessionMgr->GetAllSessions())
    {
        WorldSession* session = pair.second;
        Player* owner = session ? session->GetPlayer() : nullptr;
        if (!owner || !owner->IsInWorld() || IsPlayerBot(owner))
            continue;

        PlayerbotMgr* mgr = GET_PLAYERBOT_MGR(owner);
        if (!mgr)
            continue;

        for (auto it = mgr->GetPlayerBotsBegin();
             it != mgr->GetPlayerBotsEnd(); ++it)
        {
            if (it->second && IsPlayerBot(it->second))
            {
                LLMChatterBotSource::AppendUniqueBot(
                    bots, seen, it->first, it->second);
            }
        }
    }
    return bots;
}

bool IsChatterSpeakerAllowed(Player* bot, char const** dropReason)
{
    LLMChatterBotSource::SpeakerVerdict verdict =
        LLMChatterBotSource::ClassifySpeaker(
            IsPlayerBot(bot),
            bot && sRandomPlayerbotMgr.IsRandomBot(bot),
            sLLMChatterConfig && sLLMChatterConfig->_altBotsEnable);
    if (dropReason)
        *dropReason = LLMChatterBotSource::SpeakerDropReason(verdict);
    return verdict == LLMChatterBotSource::SpeakerVerdict::Ok;
}

void RefreshGeneralAudienceSnapshot()
{
    auto snapshot =
        std::make_shared<GeneralAudienceSnapshot>();
    WorldSessionMgr::SessionMap const& sessions =
        sWorldSessionMgr->GetAllSessions();

    for (auto const& pair : sessions)
    {
        WorldSession* session = pair.second;
        if (!session || session->PlayerLoading())
            continue;

        Player* player = session->GetPlayer();
        if (!player || !player->IsInWorld()
            || IsPlayerBot(player)
            || !IsInOverworld(player))
            continue;

        uint32 zoneId = player->GetZoneId();
        uint8 teamMask = GetGeneralAudienceTeamMask(
            player->GetTeamId());
        if (!zoneId || !teamMask)
            continue;

        (*snapshot)[MakeGeneralAudienceKey(
            player->GetMapId(), zoneId)] |= teamMask;
    }

    std::shared_ptr<GeneralAudienceSnapshot const>
        published = snapshot;
    std::unique_lock<std::shared_mutex> lock(
        _generalAudienceSnapshotMutex);
    _generalAudienceSnapshot.swap(published);
}

bool HasCachedGeneralAudience(
    uint32 mapId, uint32 zoneId, TeamId teamId)
{
    std::shared_ptr<GeneralAudienceSnapshot const> snapshot;
    {
        std::shared_lock<std::shared_mutex> lock(
            _generalAudienceSnapshotMutex);
        snapshot = _generalAudienceSnapshot;
    }

    if (!snapshot)
        return false;

    auto itr = snapshot->find(
        MakeGeneralAudienceKey(mapId, zoneId));
    if (itr == snapshot->end())
        return false;

    uint8 teamMask = GetGeneralAudienceTeamMask(teamId);
    return teamMask && (itr->second & teamMask) != 0;
}

std::vector<uint32> GetCachedGeneralAudienceZones()
{
    std::shared_ptr<GeneralAudienceSnapshot const> snapshot;
    {
        std::shared_lock<std::shared_mutex> lock(
            _generalAudienceSnapshotMutex);
        snapshot = _generalAudienceSnapshot;
    }

    std::set<uint32> uniqueZones;
    if (snapshot)
    {
        for (auto const& [key, teamMask] : *snapshot)
        {
            if (teamMask)
                uniqueZones.insert(static_cast<uint32>(key));
        }
    }

    return std::vector<uint32>(
        uniqueZones.begin(), uniqueZones.end());
}

Creature* FindCreatureBySpawnId(
    Map* map, uint32 spawnId)
{
    if (!map || !spawnId)
        return nullptr;

    auto bounds =
        map->GetCreatureBySpawnIdStore()
            .equal_range(spawnId);
    for (auto itr = bounds.first;
         itr != bounds.second; ++itr)
    {
        Creature* creature = itr->second;
        if (creature && creature->IsInWorld())
            return creature;
    }

    return nullptr;
}

std::string GetCreatureRoleName(Creature* creature)
{
    if (!creature || !creature->GetCreatureTemplate())
        return "NPC";

    if (creature->IsGuard())
        return "Guard";

    uint32 npcFlags =
        creature->GetUInt32Value(UNIT_NPC_FLAGS);
    if (npcFlags & UNIT_NPC_FLAG_FLIGHTMASTER)
        return "Flight Master";
    if (npcFlags & UNIT_NPC_FLAG_INNKEEPER)
        return "Innkeeper";
    if (npcFlags & UNIT_NPC_FLAG_QUESTGIVER)
        return "Quest Giver";
    if (npcFlags
        & (UNIT_NPC_FLAG_TRAINER
            | UNIT_NPC_FLAG_TRAINER_CLASS
            | UNIT_NPC_FLAG_TRAINER_PROFESSION))
    {
        return "Trainer";
    }
    if (npcFlags
        & (UNIT_NPC_FLAG_VENDOR
            | UNIT_NPC_FLAG_VENDOR_AMMO
            | UNIT_NPC_FLAG_VENDOR_FOOD
            | UNIT_NPC_FLAG_VENDOR_POISON
            | UNIT_NPC_FLAG_VENDOR_REAGENT))
    {
        return "Vendor";
    }

    CreatureTemplate const* tmpl =
        creature->GetCreatureTemplate();
    if (tmpl->rank == CREATURE_ELITE_RARE
        || tmpl->rank == CREATURE_ELITE_RAREELITE)
    {
        return "Rare Creature";
    }

    switch (tmpl->type)
    {
        case CREATURE_TYPE_CRITTER:
            return "Critter";
        case CREATURE_TYPE_BEAST:
            return "Beast";
        default:
            return "NPC";
    }
}

void LoadNamedBossCache()
{
    _namedBossEntries.clear();
    std::string query =
        "SELECT creditEntry AS entry"
        "  FROM instance_encounters"
        "  WHERE creditType = 0"
        "    AND creditEntry > 0"
        " UNION"
        " SELECT entry FROM ("
        "  SELECT ct.entry, ct.`rank`,"
        "    ct.CreatureImmunitiesId,"
        "    COUNT(*) AS spawns"
        "  FROM creature_template ct"
        "  JOIN creature c ON c."
        + GetCreatureEntryColumn()
        + " = ct.entry"
        "  WHERE ct.`rank` = 3"
        "    OR ct.CreatureImmunitiesId > 0"
        "  GROUP BY ct.entry, c.map"
        "  HAVING ct.`rank` = 3 OR COUNT(*) = 1"
        ") AS bosses";
    QueryResult result = WorldDatabase.Query(query);
    if (!result)
        return;

    do
    {
        Field* fields = result->Fetch();
        _namedBossEntries.insert(
            fields[0].Get<uint32>());
    } while (result->NextRow());
}

bool IsLLMChatterBoss(Creature const* creature)
{
    if (!creature)
        return false;

    CreatureTemplate const* creatureTemplate =
        creature->GetCreatureTemplate();
    if (!creatureTemplate)
        return false;

    return creature->isWorldBoss()
        || creature->IsDungeonBoss()
        || creatureTemplate->rank
            == CREATURE_ELITE_WORLDBOSS
        || (creatureTemplate->type_flags
            & CREATURE_TYPE_FLAG_BOSS_MOB)
        || _namedBossEntries.count(
            creature->GetEntry()) > 0;
}

bool IsLLMChatterInternalCreature(Creature const* creature)
{
    if (!creature)
        return false;
    if (creature->IsTrigger())
        return true;

    std::string const& name = creature->GetName();
    if (name.empty())
        return true;

    static constexpr std::array<char const*, 6> markers = {
        "[DND]", "(DND)", "[PH]", "(PH)",
        "[UNUSED]", "(UNUSED)"
    };
    return std::any_of(
        markers.begin(), markers.end(),
        [&name](char const* marker)
        {
            return StringContainsStringI(name, marker);
        });
}

std::string SanitizeUtf8(const std::string& str)
{
    // Fast path: input is already valid UTF-8.
    if (utf8::find_invalid(str.begin(), str.end())
        == str.end())
        return str;

    // Rebuild keeping valid UTF-8 runs, dropping invalid
    // bytes one at a time.
    std::string result;
    result.reserve(str.size());

    std::string::const_iterator it = str.begin();
    std::string::const_iterator end = str.end();
    while (it != end)
    {
        std::string::const_iterator next =
            utf8::find_invalid(it, end);
        result.append(it, next);
        if (next == end)
            break;
        it = next;
        ++it; // skip the offending byte
    }

    return result;
}

std::string NormalizeChatTextForDb(
    const std::string& str, size_t maxChars)
{
    std::string result = SanitizeUtf8(str);
    if (maxChars > 0)
        utf8truncate(result, maxChars);
    return result;
}

std::string EscapeString(const std::string& str)
{
    // Universal guard: invalid UTF-8 must never reach a
    // utf8mb4 text/varchar column (MySQL errno 1366).
    std::string result = SanitizeUtf8(str);
    size_t pos = 0;

    while ((pos = result.find('\\', pos)) != std::string::npos)
    {
        result.replace(pos, 1, "\\\\");
        pos += 2;
    }

    pos = 0;
    while ((pos = result.find('\'', pos)) != std::string::npos)
    {
        result.replace(pos, 1, "''");
        pos += 2;
    }

    return result;
}

std::string ChatterJsonEscape(std::string const& str)
{
    // Universal guard: invalid UTF-8 must never reach a
    // MySQL JSON column (errno 3140).
    std::string sanitized = SanitizeUtf8(str);

    std::string result;
    result.reserve(sanitized.size() * 2);

    for (char c : sanitized)
    {
        switch (c)
        {
            case '"':
                result += "\\\"";
                break;
            case '\\':
                result += "\\\\";
                break;
            case '\n':
                result += "\\n";
                break;
            case '\r':
                result += "\\r";
                break;
            case '\t':
                result += "\\t";
                break;
            default:
                result += c;
                break;
        }
    }

    return result;
}

std::string GetChatterClassName(uint8 classId)
{
    switch (classId)
    {
        case CLASS_WARRIOR: return "Warrior";
        case CLASS_PALADIN: return "Paladin";
        case CLASS_HUNTER: return "Hunter";
        case CLASS_ROGUE: return "Rogue";
        case CLASS_PRIEST: return "Priest";
        case CLASS_DEATH_KNIGHT: return "Death Knight";
        case CLASS_SHAMAN: return "Shaman";
        case CLASS_MAGE: return "Mage";
        case CLASS_WARLOCK: return "Warlock";
        case CLASS_DRUID: return "Druid";
        default: return "Unknown";
    }
}

std::string GetChrRacesName(uint32 raceId)
{
    ChrRacesEntry const* race = sChrRacesStore.LookupEntry(raceId);
    if (!race)
        return "";
    uint8 locale = sLLMChatterConfig->GetModuleLocale();
    char const* name = race->name[locale];
    if (!name || !*name)
        name = race->name[LOCALE_enUS];
    return name ? name : "";
}

std::string GetRaceName(uint8 raceId)
{
    switch (raceId)
    {
        case RACE_HUMAN: return "Human";
        case RACE_ORC: return "Orc";
        case RACE_DWARF: return "Dwarf";
        case RACE_NIGHTELF: return "Night Elf";
        case RACE_UNDEAD_PLAYER: return "Undead";
        case RACE_TAUREN: return "Tauren";
        case RACE_GNOME: return "Gnome";
        case RACE_TROLL: return "Troll";
        case RACE_BLOODELF: return "Blood Elf";
        case RACE_DRAENEI: return "Draenei";
        default:
            break;
    }

    // Races added through ChrRaces (custom servers).
    std::string const raceName = GetChrRacesName(raceId);
    return raceName.empty() ? "Unknown" : raceName;
}

void SaveRaceNames()
{
    // The bridge names a race ID it does not know from this
    // table, so prompts built from a character row use the
    // same name as GetRaceName() puts in event JSON.
    CharacterDatabaseTransaction trans =
        CharacterDatabase.BeginTransaction();
    trans->Append("DELETE FROM llm_chatter_race_names");
    for (uint32 raceId = 1;
         raceId < sChrRacesStore.GetNumRows(); ++raceId)
    {
        if (!sChrRacesStore.LookupEntry(raceId))
            continue;

        std::string const raceName = GetRaceName(raceId);
        if (raceName == "Unknown")
            continue;

        trans->Append(
            "INSERT INTO llm_chatter_race_names "
            "(race_id, name) VALUES ({}, '{}')",
            raceId, EscapeString(raceName));
    }
    CharacterDatabase.CommitTransaction(trans);
}

std::string GetZoneName(uint32 zoneId)
{
    if (AreaTableEntry const* area =
            sAreaTableStore.LookupEntry(zoneId))
    {
        uint8 locale = sLLMChatterConfig->GetModuleLocale();
        char const* n = area->area_name[locale];
        std::string zoneName = n ? n : "";
        if (zoneName.empty())
        {
            n = area->area_name[LOCALE_enUS];
            zoneName = n ? n : "";
        }
        if (!zoneName.empty())
            return zoneName;
    }

    return "Unknown Zone";
}

std::string GetAreaNameForLocale(uint32 areaId)
{
    AreaTableEntry const* area =
        sAreaTableStore.LookupEntry(areaId);
    if (!area)
        return "";

    uint8 locale = sLLMChatterConfig->GetModuleLocale();
    char const* name = area->area_name[locale];
    if (!name || !*name)
        name = area->area_name[LOCALE_enUS];
    return name ? name : "";
}

// The exact name the core gives a zone's General channel. This is
// the one deliberate exception to the module-locale rule: the core
// builds channel names from the worldserver DBC locale, so resolving
// them in LLMChatter.Language would point bots at a channel no player
// is in -- or, with enUS-only DBCs, at an empty name. Returns "" when
// no name can be resolved; callers must not join or speak then.
std::string GetGeneralChannelName(uint32 zoneId)
{
    AreaTableEntry const* area =
        sAreaTableStore.LookupEntry(zoneId);
    ChatChannelsEntry const* chEntry =
        sChatChannelsStore.LookupEntry(
            ChatChannelId::GENERAL);
    if (!area || !chEntry)
        return "";

    LocaleConstant locale = sWorld->GetDefaultDbcLocale();
    char const* zoneName = area->area_name[locale];
    if (!zoneName || !*zoneName)
        zoneName = area->area_name[LOCALE_enUS];
    char const* pattern = chEntry->pattern[locale];
    if (!pattern || !*pattern)
        pattern = chEntry->pattern[LOCALE_enUS];
    if (!zoneName || !*zoneName || !pattern || !*pattern)
        return "";

    char nameBuf[100];
    std::snprintf(nameBuf, sizeof(nameBuf), pattern, zoneName);
    return nameBuf;
}

// ---------------------------------------------------------------------
// Locale-aware name/text lookups.
//
// All of these key off the module's own locale
// (sLLMChatterConfig->GetModuleLocale(), i.e. LLMChatter.Language)
// rather than the server-wide DBC locale, and gracefully fall back to the English-default value (the field
// already baked into the in-memory template/DBC row) whenever no
// locale-specific row exists. None of them can throw or crash on a
// missing locale entry; a missing/null lookup simply falls through to
// the default-locale value.
// ---------------------------------------------------------------------

std::string GetLocalizedCreatureName(Creature* creature)
{
    if (!creature)
        return "";

    // A pet carries its own name, which may be one the player
    // chose. GetNameForLocaleIdx() resolves
    // creature_template_locale from the entry, so it would answer
    // with the species instead -- "Cat" for "Fluffy".
    if (creature->IsPet())
        return creature->GetName();

    LocaleConstant locale = sLLMChatterConfig->GetModuleLocale();
    return creature->GetNameForLocaleIdx(locale);
}

uint32 GetChatterNameEntry(Creature* creature)
{
    if (!creature)
        return 0;

    // The bridge re-resolves a name from this entry, which for a
    // pet would replace the name above with its species. Reporting
    // no entry keeps the name that was sent.
    if (creature->IsPet())
        return 0;

    return creature->GetEntry();
}

std::string GetLocalizedCreatureSubName(Creature* creature)
{
    if (!creature)
        return "";

    CreatureTemplate const* tmpl =
        creature->GetCreatureTemplate();
    if (!tmpl)
        return "";

    LocaleConstant locale = sLLMChatterConfig->GetModuleLocale();
    if (locale != LOCALE_enUS)
    {
        if (CreatureLocale const* cl =
                sObjectMgr->GetCreatureLocale(
                    creature->GetEntry()))
        {
            if (cl->Title.size() > (size_t)locale
                && !cl->Title[locale].empty())
                return cl->Title[locale];
        }
    }

    return tmpl->SubName;
}

std::string GetLocalizedGameObjectName(GameObject* go)
{
    if (!go)
        return "";

    LocaleConstant locale = sLLMChatterConfig->GetModuleLocale();
    return go->GetNameForLocaleIdx(locale);
}

std::string GetLocalizedUnitName(Unit* unit)
{
    if (!unit)
        return "";

    if (Creature* creature = unit->ToCreature())
        return GetLocalizedCreatureName(creature);

    return unit->GetName();
}

std::string GetLocalizedItemName(ItemTemplate const* tmpl)
{
    if (!tmpl)
        return "";

    LocaleConstant locale = sLLMChatterConfig->GetModuleLocale();
    if (locale != LOCALE_enUS)
    {
        if (ItemLocale const* il =
                sObjectMgr->GetItemLocale(tmpl->ItemId))
        {
            if (il->Name.size() > (size_t)locale
                && !il->Name[locale].empty())
                return il->Name[locale];
        }
    }

    return tmpl->Name1;
}

std::string GetLocalizedQuestTitle(Quest const* quest)
{
    if (!quest)
        return "";

    LocaleConstant locale = sLLMChatterConfig->GetModuleLocale();
    if (locale != LOCALE_enUS)
    {
        if (QuestLocale const* ql =
                sObjectMgr->GetQuestLocale(
                    quest->GetQuestId()))
        {
            if (ql->Title.size() > (size_t)locale
                && !ql->Title[locale].empty())
                return ql->Title[locale];
        }
    }

    return quest->GetTitle();
}

std::string GetLocalizedQuestDetails(Quest const* quest)
{
    if (!quest)
        return "";

    LocaleConstant locale = sLLMChatterConfig->GetModuleLocale();
    if (locale != LOCALE_enUS)
    {
        if (QuestLocale const* ql =
                sObjectMgr->GetQuestLocale(
                    quest->GetQuestId()))
        {
            if (ql->Details.size() > (size_t)locale
                && !ql->Details[locale].empty())
                return ql->Details[locale];
        }
    }

    return quest->GetDetails();
}

std::string GetLocalizedQuestObjectives(Quest const* quest)
{
    if (!quest)
        return "";

    LocaleConstant locale = sLLMChatterConfig->GetModuleLocale();
    if (locale != LOCALE_enUS)
    {
        if (QuestLocale const* ql =
                sObjectMgr->GetQuestLocale(
                    quest->GetQuestId()))
        {
            if (ql->Objectives.size() > (size_t)locale
                && !ql->Objectives[locale].empty())
                return ql->Objectives[locale];
        }
    }

    return quest->GetObjectives();
}

std::string GetLocalizedSpellName(SpellInfo const* spellInfo)
{
    if (!spellInfo)
        return "";

    uint8 locale = sLLMChatterConfig->GetModuleLocale();
    char const* name = spellInfo->SpellName[locale];
    if (name && name[0] != '\0')
        return name;

    name = spellInfo->SpellName[LOCALE_enUS];
    return name ? name : "";
}

std::string GetLocalizedAchievementName(AchievementEntry const* achievement)
{
    if (!achievement)
        return "";

    uint8 locale = sLLMChatterConfig->GetModuleLocale();
    char const* name = achievement->name[locale];
    if (name && name[0] != '\0')
        return name;

    name = achievement->name[LOCALE_enUS];
    return name ? name : "";
}

std::string GetLocalizedTitleName(
    CharTitlesEntry const* title, uint8 gender)
{
    if (!title)
        return "";

    uint8 locale = sLLMChatterConfig->GetModuleLocale();
    char const* const* names =
        (gender == GENDER_FEMALE)
            ? title->nameFemale
            : title->nameMale;

    char const* name = names[locale];
    if (name && name[0] != '\0')
        return name;

    name = names[LOCALE_enUS];
    return name ? name : "";
}

std::string GetUnitGenderLabel(Unit const* unit)
{
    if (!unit)
        return "";
    switch (unit->getGender())
    {
        case GENDER_FEMALE:
            return "female";
        case GENDER_MALE:
            return "male";
        default:
            return "";
    }
}

std::string BuildBotIdentityFields(
    Player* player, bool includeRoles)
{
    if (!player)
    {
        LOG_ERROR(
            "module",
            "LLMChatter: BuildBotIdentityFields called with null player");

        std::string json =
            "\"bot_guid\":0,"
            "\"bot_name\":\"Unknown\","
            "\"bot_class\":0,"
            "\"bot_race\":0,"
            "\"bot_gender\":0,"
            "\"bot_level\":0";

        if (includeRoles)
            json += ",\"role\":\"dps\"";

        return json;
    }

    std::string json =
        "\"bot_guid\":" +
            std::to_string(
                player->GetGUID().GetCounter())
        + ",\"bot_name\":\""
        + ChatterJsonEscape(player->GetName()) + "\","
        + "\"bot_class\":"
        + std::to_string(player->getClass())
        + ",\"bot_race\":"
        + std::to_string(player->getRace())
        + ",\"bot_gender\":"
        + std::to_string(player->getGender())
        + ",\"bot_level\":"
        + std::to_string(player->GetLevel());

    if (includeRoles)
        json += ",\"role\":\""
            + GetBotRoleName(player) + "\"";

    return json;
}

bool IsEventOnCooldown(
    std::map<std::string, time_t>& cooldownCache,
    const std::string& cooldownKey,
    uint32 cooldownSeconds)
{
    auto it = cooldownCache.find(cooldownKey);
    if (it != cooldownCache.end())
    {
        time_t now = time(nullptr);
        if (now - it->second < cooldownSeconds)
            return true;
    }

    return IsPersistedEventOnCooldown(
        cooldownKey, cooldownSeconds);
}

bool IsPersistedEventOnCooldown(
    std::string const& cooldownKey,
    uint32 cooldownSeconds)
{
    QueryResult result = CharacterDatabase.Query(
        "SELECT 1 FROM llm_chatter_events "
        "WHERE cooldown_key = '{}' AND created_at > "
        "DATE_SUB(NOW(), INTERVAL {} SECOND) LIMIT 1",
        cooldownKey, cooldownSeconds);

    return static_cast<bool>(result);
}

void SetEventCooldown(
    std::map<std::string, time_t>& cooldownCache,
    const std::string& cooldownKey)
{
    cooldownCache[cooldownKey] = time(nullptr);
}

uint32 SelectConversationParticipantCount(
    uint32 available, uint32 maximum)
{
    if (!available)
        return 0;

    uint32 capped = std::min(
        std::min(available, maximum), 4u);
    if (capped < 2)
        return 1;

    uint32 roll = urand(1, 100);
    if (roll <= 50 || capped == 2)
        return 2;
    if (roll <= 80 || capped == 3)
        return 3;
    return 4;
}

void LogIgnoredAddonChat(
    Player const* player, uint32 type,
    std::string const& msg, char const* source)
{
    if (!sLLMChatterConfig
        || !sLLMChatterConfig->IsDebugLog())
        return;

    uint32 playerGuid = player
        ? player->GetGUID().GetCounter()
        : 0;
    std::string playerName = player
        ? player->GetName()
        : "";
    std::string preview =
        EscapeLogPreview(msg, 160);

    LOG_INFO(
        "module",
        "LLMChatter: ignored LANG_ADDON chat "
        "source={} player={} guid={} type={} "
        "bytes={} preview='{}'",
        source ? source : "unknown",
        playerName,
        playerGuid,
        type,
        msg.size(),
        preview);
}

bool IsPlayerInChannel(Player const* player, Channel const* channel)
{
    if (!player || !channel)
        return false;

    auto const& channels = PlayerChannelAccess::JoinedChannels(*player);
    return std::find(channels.begin(), channels.end(), channel)
        != channels.end();
}

bool CanSpeakInGeneralChannel(Player* bot)
{
    if (!bot || !bot->IsInWorld())
        return false;

    // Ensure the bot is joined to the correct
    // General channel for its current zone.
    // Bots present when the server starts never
    // trigger OnPlayerUpdateZone, so without this
    // they would never be in any General channel.
    EnsureBotInGeneralChannel(bot);

    std::string channelName =
        GetGeneralChannelName(bot->GetZoneId());
    if (channelName.empty())
        return false;

    ChannelMgr* cMgr =
        ChannelMgr::forTeam(bot->GetTeamId());
    if (!cMgr)
        return false;

    for (auto const& [key, channel] :
         cMgr->GetChannels())
    {
        if (!channel)
            continue;
        if (channel->GetChannelId()
            != ChatChannelId::GENERAL)
            continue;
        if (channel->GetName() != channelName)
            continue;

        if (IsPlayerInChannel(bot, channel))
            return true;
    }

    return false;
}

std::string ConvertAllLinks(const std::string& text)
{
    std::string result = text;
    result = ConvertItemLinks(result);
    result = ConvertQuestLinks(result);
    result = ConvertSpellLinks(result);
    result = ConvertNpcLinks(result);
    return result;
}

uint32 GetTextEmoteId(const std::string& emoteName)
{
    return LookupTextEmoteId(emoteName);
}

std::string GetTextEmoteName(uint32 emoteId)
{
    static const std::unordered_map<uint32, std::string>
        reverseMap = {
        {TEXT_EMOTE_AGREE,         "agree"},
        {TEXT_EMOTE_AMAZE,         "amaze"},
        {TEXT_EMOTE_ANGRY,         "angry"},
        {TEXT_EMOTE_APOLOGIZE,     "apologize"},
        {TEXT_EMOTE_APPLAUD,       "applaud"},
        {TEXT_EMOTE_BASHFUL,       "bashful"},
        {TEXT_EMOTE_BECKON,        "beckon"},
        {TEXT_EMOTE_BEG,           "beg"},
        {TEXT_EMOTE_BITE,          "bite"},
        {TEXT_EMOTE_BLEED,         "bleed"},
        {TEXT_EMOTE_BLINK,         "blink"},
        {TEXT_EMOTE_BLUSH,         "blush"},
        {TEXT_EMOTE_BONK,          "bonk"},
        {TEXT_EMOTE_BORED,         "bored"},
        {TEXT_EMOTE_BOUNCE,        "bounce"},
        {TEXT_EMOTE_BRB,           "brb"},
        {TEXT_EMOTE_BOW,           "bow"},
        {TEXT_EMOTE_BURP,          "burp"},
        {TEXT_EMOTE_BYE,           "bye"},
        {TEXT_EMOTE_CACKLE,        "cackle"},
        {TEXT_EMOTE_CHEER,         "cheer"},
        {TEXT_EMOTE_CHICKEN,       "chicken"},
        {TEXT_EMOTE_CHUCKLE,       "chuckle"},
        {TEXT_EMOTE_CLAP,          "clap"},
        {TEXT_EMOTE_CONFUSED,      "confused"},
        {TEXT_EMOTE_CONGRATULATE,  "congratulate"},
        {TEXT_EMOTE_COUGH,         "cough"},
        {TEXT_EMOTE_COWER,         "cower"},
        {TEXT_EMOTE_CRACK,         "crack"},
        {TEXT_EMOTE_CRINGE,        "cringe"},
        {TEXT_EMOTE_CRY,           "cry"},
        {TEXT_EMOTE_CURIOUS,       "curious"},
        {TEXT_EMOTE_CURTSEY,       "curtsey"},
        {TEXT_EMOTE_DANCE,         "dance"},
        {TEXT_EMOTE_DRINK,         "drink"},
        {TEXT_EMOTE_DROOL,         "drool"},
        {TEXT_EMOTE_EAT,           "eat"},
        {TEXT_EMOTE_EYE,           "eye"},
        {TEXT_EMOTE_FART,          "fart"},
        {TEXT_EMOTE_FIDGET,        "fidget"},
        {TEXT_EMOTE_FLEX,          "flex"},
        {TEXT_EMOTE_FROWN,         "frown"},
        {TEXT_EMOTE_GASP,          "gasp"},
        {TEXT_EMOTE_GAZE,          "gaze"},
        {TEXT_EMOTE_GIGGLE,        "giggle"},
        {TEXT_EMOTE_GLARE,         "glare"},
        {TEXT_EMOTE_GLOAT,         "gloat"},
        {TEXT_EMOTE_GREET,         "greet"},
        {TEXT_EMOTE_GRIN,          "grin"},
        {TEXT_EMOTE_GROAN,         "groan"},
        {TEXT_EMOTE_GROVEL,        "grovel"},
        {TEXT_EMOTE_GUFFAW,        "guffaw"},
        {TEXT_EMOTE_HAIL,          "hail"},
        {TEXT_EMOTE_HAPPY,         "happy"},
        {TEXT_EMOTE_HELLO,         "hello"},
        {TEXT_EMOTE_HUG,           "hug"},
        {TEXT_EMOTE_HUNGRY,        "hungry"},
        {TEXT_EMOTE_KISS,          "kiss"},
        {TEXT_EMOTE_KNEEL,         "kneel"},
        {TEXT_EMOTE_LAUGH,         "laugh"},
        {TEXT_EMOTE_LAYDOWN,       "laydown"},
        {TEXT_EMOTE_MOAN,          "moan"},
        {TEXT_EMOTE_MOON,          "moon"},
        {TEXT_EMOTE_MOURN,         "mourn"},
        {TEXT_EMOTE_NO,            "no"},
        {TEXT_EMOTE_NOD,           "nod"},
        {TEXT_EMOTE_NOSEPICK,      "nosepick"},
        {TEXT_EMOTE_PANIC,         "panic"},
        {TEXT_EMOTE_PEER,          "peer"},
        {TEXT_EMOTE_PLEAD,         "plead"},
        {TEXT_EMOTE_POINT,         "point"},
        {TEXT_EMOTE_POKE,          "poke"},
        {TEXT_EMOTE_PRAY,          "pray"},
        {TEXT_EMOTE_READY,         "ready"},
        {TEXT_EMOTE_ROAR,          "roar"},
        {TEXT_EMOTE_ROFL,          "rofl"},
        {TEXT_EMOTE_RUDE,          "rude"},
        {TEXT_EMOTE_SALUTE,        "salute"},
        {TEXT_EMOTE_SCRATCH,       "scratch"},
        {TEXT_EMOTE_SEXY,          "sexy"},
        {TEXT_EMOTE_SHAKE,         "shake"},
        {TEXT_EMOTE_SHOUT,         "shout"},
        {TEXT_EMOTE_SHRUG,         "shrug"},
        {TEXT_EMOTE_SHY,           "shy"},
        {TEXT_EMOTE_SIGH,          "sigh"},
        {TEXT_EMOTE_SIT,           "sit"},
        {TEXT_EMOTE_SLEEP,         "sleep"},
        {TEXT_EMOTE_SNARL,         "snarl"},
        {TEXT_EMOTE_SPIT,          "spit"},
        {TEXT_EMOTE_STARE,         "stare"},
        {TEXT_EMOTE_SURPRISED,     "surprised"},
        {TEXT_EMOTE_SURRENDER,     "surrender"},
        {TEXT_EMOTE_TALK,          "talk"},
        {TEXT_EMOTE_TALKEX,        "talkex"},
        {TEXT_EMOTE_TALKQ,         "talkq"},
        {TEXT_EMOTE_TAP,           "tap"},
        {TEXT_EMOTE_THANK,         "thank"},
        {TEXT_EMOTE_THREATEN,      "threaten"},
        {TEXT_EMOTE_TIRED,         "tired"},
        {TEXT_EMOTE_VICTORY,       "victory"},
        {TEXT_EMOTE_WAVE,          "wave"},
        {TEXT_EMOTE_WELCOME,       "welcome"},
        {TEXT_EMOTE_WHINE,         "whine"},
        {TEXT_EMOTE_WHISTLE,       "whistle"},
        {TEXT_EMOTE_WORK,          "work"},
        {TEXT_EMOTE_YAWN,          "yawn"},
        {TEXT_EMOTE_BOGGLE,        "boggle"},
        {TEXT_EMOTE_CALM,          "calm"},
        {TEXT_EMOTE_COLD,          "cold"},
        {TEXT_EMOTE_COMFORT,       "comfort"},
        {TEXT_EMOTE_CUDDLE,        "cuddle"},
        {TEXT_EMOTE_DUCK,          "duck"},
        {TEXT_EMOTE_INSULT,        "insult"},
        {TEXT_EMOTE_INTRODUCE,     "introduce"},
        {TEXT_EMOTE_JK,            "jk"},
        {TEXT_EMOTE_LICK,          "lick"},
        {TEXT_EMOTE_LISTEN,        "listen"},
        {TEXT_EMOTE_LOST,          "lost"},
        {TEXT_EMOTE_MOCK,          "mock"},
        {TEXT_EMOTE_PONDER,        "ponder"},
        {TEXT_EMOTE_POUNCE,        "pounce"},
        {TEXT_EMOTE_PRAISE,        "praise"},
        {TEXT_EMOTE_PURR,          "purr"},
        {TEXT_EMOTE_PUZZLE,        "puzzle"},
        {TEXT_EMOTE_RAISE,         "raise"},
        {TEXT_EMOTE_SHIMMY,        "shimmy"},
        {TEXT_EMOTE_SHIVER,        "shiver"},
        {TEXT_EMOTE_SHOO,          "shoo"},
        {TEXT_EMOTE_SLAP,          "slap"},
        {TEXT_EMOTE_SMIRK,         "smirk"},
        {TEXT_EMOTE_SNIFF,         "sniff"},
        {TEXT_EMOTE_SNUB,          "snub"},
        {TEXT_EMOTE_SOOTHE,        "soothe"},
        {TEXT_EMOTE_STINK,         "stink"},
        {TEXT_EMOTE_TAUNT,         "taunt"},
        {TEXT_EMOTE_TEASE,         "tease"},
        {TEXT_EMOTE_THIRSTY,       "thirsty"},
        {TEXT_EMOTE_VETO,          "veto"},
        {TEXT_EMOTE_SNICKER,       "snicker"},
        {TEXT_EMOTE_STAND,         "stand"},
        {TEXT_EMOTE_TICKLE,        "tickle"},
        {TEXT_EMOTE_VIOLIN,        "violin"},
        {TEXT_EMOTE_SMILE,         "smile"},
        {TEXT_EMOTE_RASP,          "rasp"},
        {TEXT_EMOTE_PITY,          "pity"},
        {TEXT_EMOTE_GROWL,         "growl"},
        {TEXT_EMOTE_BARK,          "bark"},
        {TEXT_EMOTE_SCARED,        "scared"},
        {TEXT_EMOTE_FLOP,          "flop"},
        {TEXT_EMOTE_LOVE,          "love"},
        {TEXT_EMOTE_MOO,           "moo"},
        {TEXT_EMOTE_COMMEND,       "commend"},
        {TEXT_EMOTE_TRAIN,         "train"},
        {TEXT_EMOTE_FLIRT,         "flirt"},
        {TEXT_EMOTE_JOKE,          "joke"},
        {TEXT_EMOTE_GOLFCLAP,      "golfclap"},
        {TEXT_EMOTE_WINK,          "wink"},
        {TEXT_EMOTE_PAT,           "pat"},
        {TEXT_EMOTE_SERIOUS,       "serious"},
        {TEXT_EMOTE_GOODLUCK,      "goodluck"},
        {TEXT_EMOTE_BLAME,         "blame"},
        {TEXT_EMOTE_BLANK,         "blank"},
        {TEXT_EMOTE_BRANDISH,      "brandish"},
        {TEXT_EMOTE_BREATH,        "breath"},
        {TEXT_EMOTE_DISAGREE,      "disagree"},
        {TEXT_EMOTE_DOUBT,         "doubt"},
        {TEXT_EMOTE_EMBARRASS,     "embarrass"},
        {TEXT_EMOTE_ENCOURAGE,     "encourage"},
        {TEXT_EMOTE_ENEMY,         "enemy"},
        {TEXT_EMOTE_EYEBROW,       "eyebrow"},
        {TEXT_EMOTE_TOAST,         "toast"},
        {TEXT_EMOTE_FAIL,          "fail"},
        {TEXT_EMOTE_HIGHFIVE,      "highfive"},
        {TEXT_EMOTE_MERCY,         "mercy"},
        {TEXT_EMOTE_SING,          "sing"},
        {TEXT_EMOTE_OBJECT,        "object"},
        {TEXT_EMOTE_YW,            "yw"},
        // IDs 381+ (text-only emotes)
        {TEXT_EMOTE_ABSENT,        "absent"},
        {TEXT_EMOTE_ARM,           "arm"},
        {TEXT_EMOTE_AWE,           "awe"},
        {TEXT_EMOTE_BACKPACK,      "backpack"},
        {TEXT_EMOTE_BADFEELING,    "badfeeling"},
        {TEXT_EMOTE_CHALLENGE,     "challenge"},
        {TEXT_EMOTE_CHUG,          "chug"},
        {TEXT_EMOTE_DING,          "ding"},
        {TEXT_EMOTE_FACEPALM,      "facepalm"},
        {TEXT_EMOTE_FAINT,         "faint"},
        {TEXT_EMOTE_GO,            "go"},
        {TEXT_EMOTE_GOING,         "going"},
        {TEXT_EMOTE_GLOWER,        "glower"},
        {TEXT_EMOTE_HEADACHE,      "headache"},
        {TEXT_EMOTE_HICCUP,        "hiccup"},
        {TEXT_EMOTE_HISS,          "hiss"},
        {TEXT_EMOTE_HOLDHAND,      "holdhand"},
        {TEXT_EMOTE_HURRY,         "hurry"},
        {TEXT_EMOTE_IDEA,          "idea"},
        {TEXT_EMOTE_JEALOUS,       "jealous"},
        {TEXT_EMOTE_LUCK,          "luck"},
        {TEXT_EMOTE_MAP,           "map"},
        {TEXT_EMOTE_MUTTER,        "mutter"},
        {TEXT_EMOTE_NERVOUS,       "nervous"},
        {TEXT_EMOTE_OFFER,         "offer"},
        {TEXT_EMOTE_PET,           "pet"},
        {TEXT_EMOTE_PINCH,         "pinch"},
        {TEXT_EMOTE_PROUD,         "proud"},
        {TEXT_EMOTE_PROMISE,       "promise"},
        {TEXT_EMOTE_PULSE,         "pulse"},
        {TEXT_EMOTE_PUNCH,         "punch"},
        {TEXT_EMOTE_POUT,          "pout"},
        {TEXT_EMOTE_REGRET,        "regret"},
        {TEXT_EMOTE_REVENGE,       "revenge"},
        {TEXT_EMOTE_ROLLEYES,      "rolleyes"},
        {TEXT_EMOTE_RUFFLE,        "ruffle"},
        {TEXT_EMOTE_SAD,           "sad"},
        {TEXT_EMOTE_SCOFF,         "scoff"},
        {TEXT_EMOTE_SCOLD,         "scold"},
        {TEXT_EMOTE_SCOWL,         "scowl"},
        {TEXT_EMOTE_SEARCH,        "search"},
        {TEXT_EMOTE_SHAKEFIST,     "shakefist"},
        {TEXT_EMOTE_SHIFTY,        "shifty"},
        {TEXT_EMOTE_SHUDDER,       "shudder"},
        {TEXT_EMOTE_SIGNAL,        "signal"},
        {TEXT_EMOTE_SILENCE,       "silence"},
        {TEXT_EMOTE_SMACK,         "smack"},
        {TEXT_EMOTE_SNEAK,         "sneak"},
        {TEXT_EMOTE_SNEEZE,        "sneeze"},
        {TEXT_EMOTE_SNORT,         "snort"},
        {TEXT_EMOTE_SQUEAL,        "squeal"},
        {TEXT_EMOTE_SUSPICIOUS,    "suspicious"},
        {TEXT_EMOTE_THINK,         "think"},
        {TEXT_EMOTE_TRUCE,         "truce"},
        {TEXT_EMOTE_TWIDDLE,       "twiddle"},
        {TEXT_EMOTE_WARN,          "warn"},
        {TEXT_EMOTE_SNAP,          "snap"},
        {TEXT_EMOTE_CHARM,         "charm"},
        {TEXT_EMOTE_COVEREARS,     "coverears"},
        {TEXT_EMOTE_CROSSARMS,     "crossarms"},
        {TEXT_EMOTE_LOOK,          "look"},
        {TEXT_EMOTE_SWEAT,         "sweat"},
    };
    auto it = reverseMap.find(emoteId);
    return (it != reverseMap.end())
        ? it->second : "wave";
}

std::string BuildBotStateJson(Player* player)
{
    if (!player)
        return "";

    float healthPct = player->GetHealthPct();
    bool inCombat = player->IsInCombat();

    int manaPctInt = -1;
    if (player->GetMaxPower(POWER_MANA) > 0)
        manaPctInt =
            static_cast<int>(player->GetPowerPct(POWER_MANA));

    PlayerbotAI* ai = GET_PLAYERBOT_AI(player);

    // Only name a victim the bot can actually perceive, so
    // a stealthed or invisible target never leaks into a
    // prompt through bot state.
    std::string targetName;
    Unit* victim = player->GetVictim();
    if (victim && IsUnitPerceivableBy(player, victim))
        targetName = GetLocalizedUnitName(victim);

    std::string botState = "non_combat";
    if (ai)
    {
        BotState state = ai->GetState();
        if (state == BOT_STATE_COMBAT)
            botState = "combat";
        else if (state == BOT_STATE_DEAD)
            botState = "dead";
    }

    return
        "\"bot_state\":{"
        "\"health_pct\":" +
            std::to_string(static_cast<int>(healthPct)) + ","
        "\"mana_pct\":" +
            std::to_string(manaPctInt) + ","
        "\"role\":\"" + GetBotRoleName(player) + "\","
        "\"in_combat\":" +
            std::string(
                inCombat ? "true" : "false")
            + ","
        "\"target\":\"" +
            ChatterJsonEscape(targetName) + "\","
        "\"bot_ai_state\":\"" + botState + "\","
        + BuildBotTravelStateJson(player) + "}";
}

// Who in the player's group is dead or a ghost. A ghost running
// back to its body is not travelling with the party, so travel
// memories leave that stretch out.
std::string BuildGroupDeathJson(Player* player)
{
    std::string json = std::string("\"player_dead\":")
        + (player && !player->IsAlive() ? "true" : "false")
        + ",\"dead_bot_guids\":[";
    Group* group = player ? player->GetGroup() : nullptr;
    if (group)
    {
        bool first = true;
        for (auto const& slot : group->GetMemberSlots())
        {
            Player* member = ObjectAccessor::FindPlayer(slot.guid);
            if (!member || member->IsAlive()
                || !IsPlayerBot(member))
                continue;
            if (!first)
                json += ",";
            first = false;
            json += std::to_string(member->GetGUID().GetCounter());
        }
    }
    return json + "]";
}

std::string GetBotTravelMode(Player* player)
{
    if (!player)
        return "unknown";

    bool isTaxiFlight =
        player->IsInFlight()
        || player->HasUnitState(UNIT_STATE_IN_FLIGHT);
    bool isOnTransport =
        player->GetTransport()
        || player->HasUnitMovementFlag(
            MOVEMENTFLAG_ONTRANSPORT);
    bool isMounted = player->IsMounted();
    bool isFlying =
        player->IsFlying()
        || player->HasFlyAura()
        || player->HasIncreaseMountedFlightSpeedAura();
    bool isSwimming =
        player->isSwimming()
        || player->HasUnitMovementFlag(
            MOVEMENTFLAG_SWIMMING)
        || player->HasUnitFlag(UNIT_FLAG_SWIMMING)
        || player->IsInWater()
        || player->IsUnderWater();
    if (!isSwimming)
    {
        if (Map* map = player->GetMap())
        {
            isSwimming =
                map->IsInWater(
                    player->GetPhaseMask(),
                    player->GetPositionX(),
                    player->GetPositionY(),
                    player->GetPositionZ(),
                    player->GetCollisionHeight())
                || map->IsUnderWater(
                    player->GetPhaseMask(),
                    player->GetPositionX(),
                    player->GetPositionY(),
                    player->GetPositionZ(),
                    player->GetCollisionHeight());
        }
    }

    if (isTaxiFlight)
        return "taxi_flight";
    if (isOnTransport)
        return "world_transport";
    if (isMounted && isFlying)
        return "flying_mount";
    if (!isMounted && isFlying)
        return "flight";
    if (isSwimming)
        return "swimming";
    if (isMounted)
        return "ground_mount";
    return "on_foot";
}

std::string GetBotTravelContext(Player* player)
{
    if (!player)
        return "";

    std::string mode = GetBotTravelMode(player);
    if (mode == "taxi_flight")
    {
        return
            "Current travel: on a taxi flight path, "
            "airborne and carried by a flight mount. "
            "Use sky, wind, height, route, and "
            "flight-perspective details. Do not "
            "describe jumping, kneeling, walking, "
            "touching the ground, or interacting with "
            "terrain.";
    }
    if (mode == "world_transport")
    {
        std::string transportName;
        if (Transport* transport = player->GetTransport())
        {
            GameObjectTemplate const* goInfo =
                transport->GetGOInfo();
            if (goInfo)
                transportName = goInfo->name;
        }

        std::string context =
            "Current travel: riding a world transport";
        if (!transportName.empty())
            context += " named " + transportName;
        context +=
            ". Use deck, railing, motion, route, "
            "water, sky, or machinery details when "
            "fitting. Do not describe walking on or "
            "touching nearby terrain.";
        return context;
    }
    if (mode == "flying_mount")
    {
        return
            "Current travel: mounted on a flying mount. "
            "Use flight, reins, saddle, wind, height, "
            "and view-from-above details. Do not "
            "describe ground-only actions.";
    }
    if (mode == "flight")
    {
        return
            "Current travel: airborne through flight "
            "or flight form. Use sky, wind, height, "
            "and motion details. Do not describe "
            "ground-only actions.";
    }
    if (mode == "ground_mount")
    {
        return
            "Current travel: mounted on the ground. "
            "Actions should stay mounted: reins, "
            "saddle, posture, scanning the road. Do "
            "not describe dismounting unless it "
            "already happened.";
    }
    if (mode == "swimming")
    {
        return
            "Current travel: swimming or moving "
            "through water. Use water, current, "
            "breath, and surface details when "
            "fitting.";
    }

    return "";
}

namespace
{
bool IsSafeChatterFacingMotionType(
    MovementGeneratorType type)
{
    switch (type)
    {
        case IDLE_MOTION_TYPE:
        case RANDOM_MOTION_TYPE:
        case ANIMAL_RANDOM_MOTION_TYPE:
            return true;
        default:
            return false;
    }
}
} // namespace

bool HasUnsafeChatterFacingMotion(Unit* unit)
{
    if (!unit || !unit->IsInWorld()
        || unit->IsDuringRemoveFromWorld())
        return true;

    if (unit->IsInFlight()
        || unit->IsFlying()
        || unit->GetTransport()
        || unit->HasUnitMovementFlag(
            MOVEMENTFLAG_ONTRANSPORT))
        return true;

    if (Player* player = unit->ToPlayer())
    {
        if (player->IsBeingTeleported())
            return true;
    }

    MotionMaster* motion = unit->GetMotionMaster();
    if (!motion)
        return true;

    if (motion->GetMotionSlotType(MOTION_SLOT_CONTROLLED)
        != NULL_MOTION_TYPE)
        return true;

    if (!IsSafeChatterFacingMotionType(
            motion->GetCurrentMovementGeneratorType()))
        return true;

    MovementGeneratorType activeType =
        motion->GetMotionSlotType(MOTION_SLOT_ACTIVE);
    if (activeType != NULL_MOTION_TYPE
        && !IsSafeChatterFacingMotionType(activeType))
        return true;

    if (Creature* creature = unit->ToCreature())
    {
        // A facing spline replaces an NPC's own movement and can strand
        // its wander or patrol script. Only turn NPCs that never move.
        if (creature->GetDefaultMovementType() != IDLE_MOTION_TYPE
            || motion->GetCurrentMovementGeneratorType()
                != IDLE_MOTION_TYPE
            || (activeType != NULL_MOTION_TYPE
                && activeType != IDLE_MOTION_TYPE))
            return true;

        if (CreatureAI* ai = creature->AI())
        {
            if (ai->IsEscorted())
                return true;
        }
    }

    return false;
}

bool IsSafeForChatterFacing(Unit* unit)
{
    return unit && unit->IsAlive()
        && unit->IsStopped()
        && !HasUnsafeChatterFacingMotion(unit);
}

std::string BuildBotTravelStateJson(Player* player)
{
    if (!player)
        return "\"travel_state\":{}";

    bool isTaxiFlight =
        player->IsInFlight()
        || player->HasUnitState(UNIT_STATE_IN_FLIGHT);
    bool isOnTransport =
        player->GetTransport()
        || player->HasUnitMovementFlag(
            MOVEMENTFLAG_ONTRANSPORT);
    bool isMounted = player->IsMounted();
    bool isFlying =
        player->IsFlying()
        || player->HasFlyAura()
        || player->HasIncreaseMountedFlightSpeedAura();

    std::string transportName;
    if (Transport* transport = player->GetTransport())
    {
        GameObjectTemplate const* goInfo =
            transport->GetGOInfo();
        if (goInfo)
            transportName = goInfo->name;
    }

    return
        "\"travel_state\":{"
        "\"mode\":\"" + GetBotTravelMode(player) + "\","
        "\"context\":\"" +
            ChatterJsonEscape(GetBotTravelContext(player)) + "\","
        "\"mounted\":" +
            std::string(isMounted ? "true" : "false")
            + ","
        "\"flying\":" +
            std::string(isFlying ? "true" : "false")
            + ","
        "\"taxi_flight\":" +
            std::string(isTaxiFlight ? "true" : "false")
            + ","
        "\"on_transport\":" +
            std::string(isOnTransport ? "true" : "false")
            + ","
        "\"mount_display_id\":" +
            std::to_string(player->GetMountID()) + ","
        "\"transport_name\":\"" +
            ChatterJsonEscape(transportName) + "\""
        "}";
}

void UpdateGroupBotTravelState(Player* player, uint32 groupId)
{
    if (!player || !IsPlayerBot(player))
        return;

    Group* group = player->GetGroup();
    if (!group && !groupId)
        return;

    uint32 resolvedGroupId =
        groupId ? groupId : group->GetGUID().GetCounter();
    if (!resolvedGroupId)
        return;

    bool isTaxiFlight =
        player->IsInFlight()
        || player->HasUnitState(UNIT_STATE_IN_FLIGHT);
    bool isOnTransport =
        player->GetTransport()
        || player->HasUnitMovementFlag(
            MOVEMENTFLAG_ONTRANSPORT);
    bool isMounted = player->IsMounted();
    bool isFlying =
        player->IsFlying()
        || player->HasFlyAura()
        || player->HasIncreaseMountedFlightSpeedAura();

    std::string transportName;
    if (Transport* transport = player->GetTransport())
    {
        GameObjectTemplate const* goInfo =
            transport->GetGOInfo();
        if (goInfo)
            transportName = goInfo->name;
    }

    CharacterDatabase.Execute(
        "UPDATE llm_group_bot_traits "
        "SET zone = {}, area = {}, map = {}, "
        "travel_mode = '{}', travel_context = '{}', "
        "is_mounted = {}, is_flying = {}, "
        "is_taxi_flying = {}, is_on_transport = {}, "
        "mount_display_id = {}, transport_name = '{}', "
        "travel_updated_at = NOW() "
        "WHERE group_id = {} AND bot_guid = {}",
        player->GetZoneId(),
        player->GetAreaId(),
        player->GetMapId(),
        EscapeString(GetBotTravelMode(player)),
        EscapeString(GetBotTravelContext(player)),
        isMounted ? 1 : 0,
        isFlying ? 1 : 0,
        isTaxiFlight ? 1 : 0,
        isOnTransport ? 1 : 0,
        player->GetMountID(),
        EscapeString(transportName),
        resolvedGroupId,
        player->GetGUID().GetCounter());
}

namespace
{
std::string BuildChatterEventInsert(
    std::string const& eventType,
    std::string const& eventScope,
    uint32 zoneId, uint32 mapId, uint8 priority,
    std::string const& cooldownKey,
    uint32 subjectGuid, std::string const& subjectName,
    uint32 targetGuid, std::string const& targetName,
    uint32 targetEntry, std::string const& extraData,
    uint32 reactAfterSeconds,
    uint32 expiresAfterSeconds,
    bool nullZeroNumeric)
{
    auto NumSql = [nullZeroNumeric](uint32 value)
    {
        if (nullZeroNumeric && value == 0)
            return std::string("NULL");
        return std::to_string(value);
    };

    // NOTE: extraData is written directly into a single-quoted SQL
    // string literal. Callers must pre-escape it for SQL.
    return Acore::StringFormat(
        "INSERT INTO llm_chatter_events "
        "(event_type, event_scope, zone_id, map_id, "
        "priority, cooldown_key, subject_guid, "
        "subject_name, target_guid, target_name, "
        "target_entry, extra_data, status, react_after, "
        "expires_at) "
        "VALUES ('{}', '{}', {}, {}, {}, '{}', "
        "{}, '{}', {}, '{}', {}, '{}', 'pending', "
        "DATE_ADD(NOW(), INTERVAL {} SECOND), "
        "DATE_ADD(NOW(), INTERVAL {} SECOND))",
        EscapeString(eventType),
        EscapeString(eventScope),
        NumSql(zoneId),
        NumSql(mapId),
        priority,
        EscapeString(cooldownKey),
        NumSql(subjectGuid),
        EscapeString(subjectName),
        NumSql(targetGuid),
        EscapeString(targetName),
        NumSql(targetEntry),
        // Final UTF-8 backstop for the JSON column (errno
        // 3140) regardless of how the caller built it.
        // Idempotent: strips invalid bytes only, never
        // touches existing SQL/JSON escaping.
        SanitizeUtf8(extraData),
        reactAfterSeconds,
        expiresAfterSeconds);
}
} // namespace

void QueueChatterEvent(
    const std::string& eventType,
    const std::string& eventScope,
    uint32 zoneId, uint32 mapId, uint8 priority,
    const std::string& cooldownKey,
    uint32 subjectGuid, const std::string& subjectName,
    uint32 targetGuid, const std::string& targetName,
    uint32 targetEntry, const std::string& extraData,
    uint32 reactAfterSeconds,
    uint32 expiresAfterSeconds,
    bool nullZeroNumeric)
{
    CharacterDatabase.Execute(BuildChatterEventInsert(
        eventType, eventScope, zoneId, mapId, priority,
        cooldownKey, subjectGuid, subjectName,
        targetGuid, targetName, targetEntry, extraData,
        reactAfterSeconds, expiresAfterSeconds,
        nullZeroNumeric));
}

void AppendChatterEvent(
    CharacterDatabaseTransaction trans,
    std::string const& eventType,
    std::string const& eventScope,
    uint32 zoneId, uint32 mapId, uint8 priority,
    std::string const& cooldownKey,
    uint32 subjectGuid, std::string const& subjectName,
    uint32 targetGuid, std::string const& targetName,
    uint32 targetEntry, std::string const& extraData,
    uint32 reactAfterSeconds,
    uint32 expiresAfterSeconds,
    bool nullZeroNumeric)
{
    trans->Append(BuildChatterEventInsert(
        eventType, eventScope, zoneId, mapId, priority,
        cooldownKey, subjectGuid, subjectName,
        targetGuid, targetName, targetEntry, extraData,
        reactAfterSeconds, expiresAfterSeconds,
        nullZeroNumeric));
}

void AppendRaidContext(
    Player* player, std::string& json)
{
    if (json.empty() || json.back() != '}')
    {
        return;
    }

    Group* group = player->GetGroup();
    if (!group || !group->isRaidGroup())
        return;

    uint8 playerSubGroup =
        group->GetMemberGroup(player->GetGUID());

    // Bot-triggered events pass the bot here. Anchor
    // the party list on the real player's subgroup so
    // Python targets bots the player can actually hear.
    if (IsPlayerBot(player))
    {
        for (GroupReference* itr =
                 group->GetFirstMember();
             itr; itr = itr->next())
        {
            Player* member = itr->GetSource();
            if (member && !IsPlayerBot(member))
            {
                playerSubGroup = group->GetMemberGroup(
                    member->GetGUID());
                break;
            }
        }
    }

    std::string partyGuids = "[";
    std::string raidGuids = "[";
    bool firstParty = true;
    bool firstRaid = true;

    for (GroupReference* itr =
             group->GetFirstMember();
         itr; itr = itr->next())
    {
        Player* member = itr->GetSource();
        if (!member || !IsPlayerBot(member))
            continue;

        uint8 sg = group->GetMemberGroup(
            member->GetGUID());
        uint32 guid =
            member->GetGUID().GetCounter();

        if (sg == playerSubGroup)
        {
            if (!firstParty)
                partyGuids += ",";
            partyGuids += std::to_string(guid);
            firstParty = false;
        }
        else
        {
            if (!firstRaid)
                raidGuids += ",";
            raidGuids += std::to_string(guid);
            firstRaid = false;
        }
    }

    partyGuids += "]";
    raidGuids += "]";

    json.pop_back();

    json += ","
        "\"in_raid\":true,"
        "\"raid_group_id\":" +
            std::to_string(
                group->GetGUID().GetCounter())
        + ","
        "\"player_subgroup\":" +
            std::to_string(playerSubGroup)
        + ","
        "\"party_bot_guids\":" + partyGuids + ","
        "\"raid_bot_guids\":" + raidGuids +
        "}";
}

bool GroupHasBots(Group* group)
{
    if (!group)
        return false;

    for (GroupReference* itr =
             group->GetFirstMember();
         itr; itr = itr->next())
    {
        Player* member = itr->GetSource();
        if (member && IsPlayerBot(member))
            return true;
    }

    return false;
}

Player* FindMentionedMember(
    Player* bot, Group* grp,
    const std::string& message)
{
    std::string msgLower = message;
    std::transform(
        msgLower.begin(), msgLower.end(),
        msgLower.begin(),
        [](unsigned char c) {
            return std::tolower(c);
        });

    for (GroupReference* itr =
             grp->GetFirstMember();
         itr; itr = itr->next())
    {
        Player* member = itr->GetSource();
        if (!member || member == bot)
            continue;

        std::string nameLower = member->GetName();
        std::transform(
            nameLower.begin(), nameLower.end(),
            nameLower.begin(),
            [](unsigned char c) {
                return std::tolower(c);
            });

        size_t pos = msgLower.find(nameLower);
        if (pos == std::string::npos)
            continue;

        // Word-boundary check: char before and
        // after must be non-alpha (handles
        // "Calwen's", etc.)
        bool leftOk =
            (pos == 0
             || !std::isalpha(
                    static_cast<unsigned char>(
                        msgLower[pos - 1])));
        size_t end = pos + nameLower.size();
        bool rightOk =
            (end >= msgLower.size()
             || !std::isalpha(
                    static_cast<unsigned char>(
                        msgLower[end])));

        if (leftOk && rightOk)
            return member;
    }
    return nullptr;
}

Player* FindNearbyDefenderBot(
    Player* intruder, uint32 zoneId,
    TeamId defenderTeam)
{
    if (!intruder || !intruder->IsInWorld())
        return nullptr;

    std::vector<Player*> candidates;

    for (Player* bot : GetChatterBots())
    {
        if (!bot || !bot->IsInWorld()
            || !bot->IsAlive())
            continue;

        WorldSession* session = bot->GetSession();
        if (session && session->PlayerLoading())
            continue;

        if (bot->GetZoneId() != zoneId)
            continue;
        if (bot->GetMapId() != intruder->GetMapId())
            continue;
        if (bot->GetTeamId() != defenderTeam)
            continue;
        if (bot->IsInCombat())
            continue;

        if (bot->GetDistance2d(intruder) > 300.0f)
            continue;

        candidates.push_back(bot);
    }

    if (candidates.empty())
        return nullptr;

    std::shuffle(
        candidates.begin(), candidates.end(),
        std::mt19937{std::random_device{}()});
    return candidates[0];
}

uint8 GetChatterEventPriority(
    const std::string& eventType)
{
    if (sLLMChatterConfig
        && sLLMChatterConfig->_prioritySystemEnable)
        return GetTierPriority(eventType);

    return GetLegacyPriority(eventType);
}

uint32 GetReactionDelaySeconds(
    const std::string& eventType)
{
    if (sLLMChatterConfig
        && sLLMChatterConfig->_prioritySystemEnable)
        return GetTierReactionDelaySeconds(eventType);

    return GetLegacyReactionDelaySeconds(eventType);
}

bool IsBGAllowedEmote(const std::string& emoteName)
{
    static const std::unordered_set<std::string> allowed = {
        "angry", "charge", "cheer", "flex",
        "roar", "salute", "shout", "threaten",
        "victory", "brandish", "challenge",
        "encourage", "enemy", "go", "incoming",
        "openfire", "attacktarget", "revenge",
        "shakefist", "warn", "ready", "taunt",
        "growl", "snarl", "glare", "gloat",
        "proud", "praise", "commend", "applaud",
        "congratulate", "highfive",
    };

    return allowed.count(emoteName) > 0;
}

namespace
{
constexpr uint32 kBotDanceCheckMs = 250;
// A dancing bot that is farther than this from its start has moved.
constexpr float kBotDanceMoveToleranceYards = 0.5f;

bool CanKeepDancing(Player const* bot)
{
    return bot->IsAlive() && !bot->IsInCombat()
        && !bot->IsMounted() && bot->IsStandState();
}

// Bots send no movement packets, and those are what makes the core
// end a player's dance (MovementHandler.cpp).
class BotDanceEvent : public BasicEvent
{
public:
    explicit BotDanceEvent(Player* bot)
        : _bot(bot)
        , _mapId(bot->GetMapId())
        , _start(bot->GetPosition())
    {}

    bool Execute(uint64 /*time*/,
                 uint32 /*diff*/) override
    {
        if (_bot->GetUInt32Value(UNIT_NPC_EMOTESTATE)
            != EMOTE_STATE_DANCE)
            return true;

        if (CanKeepDancing(_bot) && _bot->GetMapId() == _mapId
            && _bot->GetExactDist(_start)
                <= kBotDanceMoveToleranceYards)
        {
            _bot->m_Events.AddEvent(
                this,
                _bot->m_Events.CalculateTime(kBotDanceCheckMs));
            return false;
        }

        _bot->ClearEmoteState();
        return true;
    }

private:
    Player* _bot;  // owns this event through m_Events
    uint32 _mapId;
    Position _start;
};

void StartBotDance(Player* bot)
{
    if (!CanKeepDancing(bot)
        || bot->GetUInt32Value(UNIT_NPC_EMOTESTATE)
            == EMOTE_STATE_DANCE)
        return;

    bot->SetEmoteState(EMOTE_STATE_DANCE);
    bot->m_Events.AddEvent(
        new BotDanceEvent(bot),
        bot->m_Events.CalculateTime(kBotDanceCheckMs));
}
} // namespace

void PlayUnitTextEmoteAnimation(Unit* unit, uint32 textEmoteId)
{
    if (!unit || !textEmoteId)
        return;

    EmotesTextEntry const* em =
        sEmotesTextStore.LookupEntry(textEmoteId);
    if (em)
    {
        uint32 emoteAnim = em->textid;
        switch (emoteAnim)
        {
            case EMOTE_STATE_SLEEP:
            case EMOTE_STATE_SIT:
            case EMOTE_STATE_KNEEL:
            case EMOTE_ONESHOT_NONE:
                break;
            case EMOTE_STATE_DANCE:
                // Nothing would end a creature's dance.
                if (Player* bot = unit->ToPlayer())
                    StartBotDance(bot);
                else
                    unit->HandleEmoteCommand(
                        EMOTE_ONESHOT_DANCESPECIAL);
                break;
            default:
                unit->HandleEmoteCommand(emoteAnim);
                break;
        }
    }
}

void SendUnitTextEmote(Unit* unit, uint32 textEmoteId,
                       const std::string& targetName)
{
    if (!unit || !textEmoteId)
        return;

    PlayUnitTextEmoteAnimation(unit, textEmoteId);

    WorldPacket data(SMSG_TEXT_EMOTE,
                     20 + targetName.size() + 1);
    data << unit->GetGUID();
    data << uint32(textEmoteId);
    data << uint32(0);  // emoteNum
    // nameLen excludes null terminator (matches core
    // SMSG_TEXT_EMOTE serialization in ChatHandler.cpp)
    data << uint32(targetName.size());
    if (!targetName.empty())
        data.append(targetName.c_str(),
                    targetName.size() + 1);
    else
        data << uint8(0x00);
    unit->SendMessageToSet(&data, true);
}

void SendBotTextEmote(Player* bot, uint32 textEmoteId)
{
    SendUnitTextEmote(bot, textEmoteId);
}

void SendBotTextEmote(Player* bot, uint32 textEmoteId,
                      const std::string& targetName)
{
    SendUnitTextEmote(bot, textEmoteId, targetName);
}

void SendPartyMessageInstant(
    Player* bot, Group* group,
    const std::string& message,
    const std::string& emote)
{
    WorldPacket data;
    ChatHandler::BuildChatPacket(
        data,
        CHAT_MSG_PARTY,
        LANG_UNIVERSAL,
        bot->GetGUID(),
        ObjectGuid::Empty,
        message,
        CHAT_TAG_NONE,
        bot->GetName());

    int subGroup = -1;
    if (group->isRaidGroup())
        subGroup = group->GetMemberGroup(bot->GetGUID());

    group->BroadcastPacket(&data, false, subGroup);

    if (!emote.empty())
    {
        uint32 textEmoteId = LookupTextEmoteId(emote);
        if (textEmoteId)
            SendBotTextEmote(bot, textEmoteId);
    }
}

void RecordPartyChatGateActivity(
    uint32 groupId,
    const std::string& deliveryPolicy,
    const std::string& deliveryReason)
{
    if (!sLLMChatterConfig
        || !sLLMChatterConfig->_partyGateEnable
        || groupId == 0)
        return;

    std::string policy = deliveryPolicy.empty()
        ? "contextual"
        : deliveryPolicy;
    uint32 gap = sLLMChatterConfig
        ->_partyGateContextualMinGapSeconds;

    if (policy == "filler")
    {
        gap = sLLMChatterConfig
            ->_partyGateFillerMinGapSeconds;
    }
    else if (policy == "responsive")
    {
        gap = sLLMChatterConfig
            ->_partyGateResponsiveMinGapSeconds;
    }
    else if (policy == "urgent")
    {
        gap = sLLMChatterConfig
            ->_partyGateUrgentMinGapSeconds;
    }
    else if (policy == "bypass")
    {
        gap = 0;
    }
    else
    {
        policy = "contextual";
    }

    std::string nextAt =
        "DATE_ADD(NOW(), INTERVAL " +
        std::to_string(gap) + " SECOND)";

    CharacterDatabase.DirectExecute(
        "INSERT INTO llm_party_chat_pacing "
        "(group_id, next_available_at, "
        "last_activity_at, last_policy) "
        "VALUES ({}, {}, NOW(), '{}') "
        "ON DUPLICATE KEY UPDATE "
        "next_available_at = IF("
        "next_available_at IS NULL "
        "OR next_available_at < {}, "
        "{}, next_available_at), "
        "last_activity_at = NOW(), "
        "last_policy = '{}'",
        groupId,
        nextAt,
        EscapeString(policy),
        nextAt,
        nextAt,
        EscapeString(policy));

    if (sLLMChatterConfig->IsDebugLog())
    {
        LOG_INFO(
            "module",
            "LLMChatter party gate activity: group={} "
            "policy={} reason={} gap={}s",
            groupId,
            policy,
            deliveryReason,
            gap);
    }
}

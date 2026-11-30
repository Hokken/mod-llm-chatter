#ifndef MOD_LLM_CHATTER_HEARD_AUDIENCE_H
#define MOD_LLM_CHATTER_HEARD_AUDIENCE_H

/*
 * mod-llm-chatter - who heard a party line (issue #100)
 *
 * Party history (llm_group_chat_history) is one table read by every
 * prompt of a group, so a line belongs there only when the whole group
 * heard it. These are the pure decisions behind that rule; the server
 * side (LLMChatterGroup.cpp, LLMChatterDelivery.cpp) feeds them from
 * live Player/Group state.
 *
 * Dependency-free (standard library only) so they can be unit-tested
 * outside the server build (tools/tests/cpp/test_heard_audience.cpp).
 */

#include <cstdint>
#include <vector>

namespace LLMChatterHeard
{

// Which of the speaker's groups a row written for rowGroupId means:
// the speaker's current group or, inside a battleground, the original
// party it left behind. None when the speaker is in neither any more.
enum class Target
{
    None,
    Current,
    Original,
};

inline Target PickTarget(
    uint32_t rowGroupId, uint32_t currentGroupId,
    uint32_t originalGroupId)
{
    if (!rowGroupId)
        return Target::None;
    if (currentGroupId == rowGroupId)
        return Target::Current;
    if (originalGroupId == rowGroupId)
        return Target::Original;
    return Target::None;
}

// One member of the target group, as seen when the line goes out.
struct MemberView
{
    bool inWorld = false;
    // In the group the line is sent to (the speaker's current group).
    bool inSendGroup = false;
    // In the speaker's subgroup of that group.
    bool inSpeakerSubgroup = false;
};

// True when the line reaches every in-world member of the target
// group. Members out of the world are skipped. subgroupOnly is set
// for party chat inside a raid group, which reaches one subgroup.
// Bots count as hearing party chat by membership.
inline bool CoversWholeGroup(
    std::vector<MemberView> const& members, bool subgroupOnly)
{
    for (MemberView const& member : members)
    {
        if (!member.inWorld)
            continue;
        if (!member.inSendGroup)
            return false;
        if (subgroupOnly && !member.inSpeakerSubgroup)
            return false;
    }
    return true;
}

// Whether a sent line counts as heard speech for the target group:
// only spoken text does. A free-text action or an emote-only send is
// a local text emote that members elsewhere never see.
inline bool CountsAsHeard(
    bool sent, bool hasSpokenText, bool reachesWholeGroup)
{
    return sent && hasSpokenText && reachesWholeGroup;
}

// Whether a line must be dropped before any effect. Only a held
// follow-up (released because the whole group heard the line it
// answers) is bound to that group: it is dropped when its speaker no
// longer reaches all of it. Every other row, e.g. a reply to the
// player that only the speaker's raid subgroup hears, keeps its own
// delivery rules.
inline bool DropHeldFollowUpBeforeSend(
    bool isHeldFollowUp, bool reachesWholeRowGroup)
{
    return isHeldFollowUp && !reachesWholeRowGroup;
}

} // namespace LLMChatterHeard

#endif

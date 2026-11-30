// Standalone test for src/LLMChatterHeardAudience.h (standard
// library only; not part of the server build).
//
// Built and run by tools/tests/test_heard_audience_cpp.py when a
// C++ compiler is available:
//   c++ -std=c++17 -I src tools/tests/cpp/test_heard_audience.cpp
//
// Covers issue #100: party history and the release of a held
// follow-up count a line only when the whole group it was written
// for heard it, through group switches, raid subgroups and BGs.

#include "LLMChatterHeardAudience.h"

#include <cstdio>
#include <vector>

namespace
{

using LLMChatterHeard::CountsAsHeard;
using LLMChatterHeard::CoversWholeGroup;
using LLMChatterHeard::DropHeldFollowUpBeforeSend;
using LLMChatterHeard::MemberView;
using LLMChatterHeard::PickTarget;
using LLMChatterHeard::Target;

int failures = 0;

void Check(bool condition, char const* what)
{
    if (!condition)
    {
        std::printf("FAIL: %s\n", what);
        ++failures;
    }
}

MemberView Member(bool inWorld, bool inSendGroup, bool inSubgroup)
{
    MemberView view;
    view.inWorld = inWorld;
    view.inSendGroup = inSendGroup;
    view.inSpeakerSubgroup = inSubgroup;
    return view;
}

void TestPickTarget()
{
    Check(PickTarget(7, 7, 0) == Target::Current,
        "the speaker's current group is the row's group");
    Check(PickTarget(7, 9, 7) == Target::Original,
        "inside a BG the row's group is the original party");
    Check(PickTarget(7, 9, 0) == Target::None,
        "group switch: the speaker left the row's group");
    Check(PickTarget(7, 0, 0) == Target::None,
        "the speaker is in no group");
    Check(PickTarget(0, 0, 0) == Target::None,
        "a row without a group has no target");
    Check(PickTarget(7, 7, 7) == Target::Current,
        "the current group wins over the original one");
}

void TestParty()
{
    std::vector<MemberView> party = {
        Member(true, true, true),
        Member(true, true, true),
        Member(true, true, true),
    };
    Check(CoversWholeGroup(party, false),
        "plain party: everyone in the send group heard it");
    party.push_back(Member(false, false, false));
    Check(CoversWholeGroup(party, false),
        "a member out of the world is skipped");
    party.push_back(Member(true, false, false));
    Check(!CoversWholeGroup(party, false),
        "a member who moved to another group did not hear it");
    Check(CoversWholeGroup({}, false), "an empty group is covered");
}

void TestRaidSubgroups()
{
    std::vector<MemberView> sameSubgroup = {
        Member(true, true, true),
        Member(true, true, true),
    };
    Check(CoversWholeGroup(sameSubgroup, true),
        "party chat in a raid: whole group in the speaker's subgroup");
    std::vector<MemberView> split = {
        Member(true, true, true),
        Member(true, true, false),
    };
    Check(!CoversWholeGroup(split, true),
        "party chat in a raid: another subgroup did not hear it");
    Check(CoversWholeGroup(split, false),
        "raid chat reaches every subgroup");
}

void TestBattleground()
{
    // Original party of three; the bot speaks on the BG channel.
    std::vector<MemberView> allInBg = {
        Member(true, true, true),
        Member(true, true, false),
        Member(true, true, false),
    };
    Check(CoversWholeGroup(allInBg, false),
        "BG: the whole original party is in the BG raid");
    std::vector<MemberView> oneOutside = {
        Member(true, true, true),
        Member(true, false, false),
    };
    Check(!CoversWholeGroup(oneOutside, false),
        "BG: a party member outside the BG did not hear it");
}

void TestCountsAsHeard()
{
    Check(CountsAsHeard(true, true, true), "spoken to the whole group");
    Check(!CountsAsHeard(false, true, true), "not sent");
    Check(!CountsAsHeard(true, false, true),
        "emote-only: a local text emote is not heard by the group");
    Check(!CountsAsHeard(true, true, false),
        "spoken to only part of the group");
}

void TestPreSendGuard()
{
    // An unchanged raid split over two subgroups: the player talks to
    // two bots of their own subgroup.
    std::vector<MemberView> splitRaid = {
        Member(true, true, true),   // the player
        Member(true, true, true),   // second addressed bot
        Member(true, true, false),  // a member of the other subgroup
    };
    bool reaches = CoversWholeGroup(splitRaid, true);
    Check(!reaches, "split raid: party chat does not reach everyone");
    Check(!DropHeldFollowUpBeforeSend(false, reaches),
        "split raid: an ordinary reply row (seq 1) is still delivered");
    Check(!CountsAsHeard(true, true, reaches),
        "split raid: that reply stays out of shared history");

    // A released held follow-up whose speaker moved to another party
    // before its due time.
    Target target = PickTarget(7, 9, 0);
    bool reachesAfterSwitch = target != Target::None
        && CoversWholeGroup({Member(true, true, true)}, false);
    Check(DropHeldFollowUpBeforeSend(true, reachesAfterSwitch),
        "held follow-up: dropped after its speaker changed party");

    // A held follow-up whose speaker moved to the other subgroup.
    std::vector<MemberView> movedSubgroup = {
        Member(true, true, false),
        Member(true, true, true),
    };
    Check(DropHeldFollowUpBeforeSend(true,
              CoversWholeGroup(movedSubgroup, true)),
        "held follow-up: dropped after a raid subgroup move");

    Check(!DropHeldFollowUpBeforeSend(true, true),
        "held follow-up: spoken while the whole group still hears it");
}

} // namespace

int main()
{
    TestPickTarget();
    TestParty();
    TestRaidSubgroups();
    TestBattleground();
    TestCountsAsHeard();
    TestPreSendGuard();
    if (failures)
    {
        std::printf("%d heard-audience check(s) failed\n", failures);
        return 1;
    }
    std::printf("heard-audience checks passed\n");
    return 0;
}

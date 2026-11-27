/*
 * mod-llm-chatter - registration coordinator
 */

#include "LLMChatterAB.h"
#include "LLMChatterAmbient.h"
#include "LLMChatterBG.h"
#include "LLMChatterGuild.h"
#include "LLMChatterGuildPvP.h"
#include "LLMChatterGuildWorld.h"
#include "LLMChatterGroup.h"
#include "LLMChatterLoot.h"
#include "LLMChatterOnlineState.h"
#include "LLMChatterProximityFight.h"
#include "LLMChatterRaid.h"
#include "LLMChatterReactivity.h"
#include "LLMChatterReplyHold.h"
#include "LLMChatterShared.h"
#include "LLMChatterVoice.h"

void AddLLMChatterCommandScripts();

void AddLLMChatterScripts()
{
    AddLLMChatterWorldScripts();
    AddLLMChatterGuildScripts();
    AddLLMChatterGuildMemberScripts();
    AddLLMChatterGroupScripts();
    AddLLMChatterPlayerScripts();
    AddLLMChatterGuildWorldScripts();
    AddLLMChatterGuildPvPScripts();
    AddLLMChatterLootScripts();
    AddLLMChatterBGScripts();
    AddLLMChatterABScripts();
    AddLLMChatterRaidScripts();
    AddLLMChatterProximityFightScripts();
    AddLLMChatterCommandScripts();
    AddLLMChatterReplyHoldScripts();
    AddLLMChatterVoiceScripts();
    AddLLMChatterAmbientScripts();
    AddLLMChatterReactivityScripts();
    AddLLMChatterOnlineStateScripts();
}

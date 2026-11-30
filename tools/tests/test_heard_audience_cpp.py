#!/usr/bin/env python3
"""Build and run the standalone C++ test for
src/LLMChatterHeardAudience.h (who heard a party line, issue #100),
plus static wiring checks.

The C++ test is standard-library only and separate from the
server build. It needs a host C++ compiler (`CXX`, `c++`,
`g++`, or `clang++`); without one it is skipped and says so.

Run directly from the module root:
  python tools/tests/test_heard_audience_cpp.py
"""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path


MODULE_DIR = Path(__file__).resolve().parents[2]
SOURCE = MODULE_DIR / "tools" / "tests" / "cpp" / "test_heard_audience.cpp"
INCLUDE = MODULE_DIR / "src"


def _src(name):
    return (INCLUDE / name).read_text(encoding="utf-8")


def _body(text, signature):
    start = text.index(signature)
    brace = text.index("{", start)
    depth = 0
    for index in range(brace, len(text)):
        if text[index] == "{":
            depth += 1
        elif text[index] == "}":
            depth -= 1
            if depth == 0:
                return text[brace:index + 1]
    raise AssertionError(signature)


def find_compiler():
    candidates = [os.environ.get("CXX"), "c++", "g++", "clang++"]
    for name in candidates:
        if name and shutil.which(name):
            return shutil.which(name)
    return None


def test_server_uses_the_pure_rules():
    group = _src("LLMChatterGroup.cpp")
    audience = _body(group, "bool IsGroupWideAudience(")
    assert "LLMChatterHeard::CoversWholeGroup(" in audience
    assert "SameSubGroup(speaker, member)" in audience
    delivery = _src("LLMChatterDelivery.cpp")
    reaches = _body(delivery, "static bool ReachesWholeRowGroup(")
    assert "LLMChatterHeard::PickTarget(" in reaches
    assert "IsGroupWideAudience(" in reaches
    assert "LLMChatterHeard::CountsAsHeard(" in delivery


def test_later_chain_lines_check_the_audience_before_any_effect():
    """A released follow-up whose speaker changed group or subgroup is
    dropped before facing, action, emote or speech."""
    delivery = _src("LLMChatterDelivery.cpp")
    body = _body(delivery, "void DeliverPendingMessagesImpl(")
    guard = body.index('"audience_changed"')
    condition = body[body.rindex("std::string const heldKey", 0, guard):
                     guard]
    assert "IsPartyChainEvent(eventType)" in condition
    assert "IsPartyHistoryRow(channel, ownerSubsystem, eventType)" \
        in condition
    # Only rows the bridge marked as held follow-ups are bound to the
    # group; ordinary replies keep their own delivery rules.
    assert "LLM_CHATTER_CHAIN_HELD_KEY_PREFIX" in condition
    assert "ExtractJsonUInt(eventExtraData, heldKey.c_str()) == 1" \
        in condition
    assert "LLMChatterHeard::DropHeldFollowUpBeforeSend(heldFollowUp," \
        in condition
    assert '"party_chain_held_"' in delivery
    for effect in ("auto emitAction = [&]()", "SetFacingToObject(",
                   "SayToParty(", "BroadcastPacket(",
                   "SendBotTextEmote("):
        assert guard < body.index(effect), effect


def test_finalize_attributes_the_row_to_the_group_that_heard_it():
    delivery = _src("LLMChatterDelivery.cpp")
    body = _body(delivery, "void DeliverPendingMessagesImpl(")
    assert 'partyRow && !partyHeard ? ", group_id = NULL" : ""' in body


def run_cpp_test() -> bool:
    compiler = find_compiler()
    if not compiler:
        print("SKIP: no host C++ compiler; C++ heard-audience test "
              "not run")
        return True
    with tempfile.TemporaryDirectory() as tmp:
        exe = Path(tmp) / "test_heard_audience"
        build = subprocess.run(
            [compiler, "-std=c++17", "-Wall", "-Wextra",
             "-I", str(INCLUDE), str(SOURCE), "-o", str(exe)],
            capture_output=True, text=True,
        )
        if build.returncode != 0:
            print(build.stdout + build.stderr)
            return False
        run = subprocess.run(
            [str(exe)], capture_output=True, text=True)
        print(run.stdout.strip())
        return run.returncode == 0


def main() -> int:
    test_server_uses_the_pure_rules()
    test_later_chain_lines_check_the_audience_before_any_effect()
    test_finalize_attributes_the_row_to_the_group_that_heard_it()
    ok = run_cpp_test()
    if ok:
        print("OK")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

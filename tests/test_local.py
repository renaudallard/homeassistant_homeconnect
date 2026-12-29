# BSD 2-Clause License
#
# Copyright (c) 2026, Renaud Allard <renaud@allard.it>
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
# 1. Redistributions of source code must retain the above copyright notice, this
#    list of conditions and the following disclaimer.
#
# 2. Redistributions in binary form must reproduce the above copyright notice,
#    this list of conditions and the following disclaimer in the documentation
#    and/or other materials provided with the distribution.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
# DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
# FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
# DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
# SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
# CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
# OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
# OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.

"""Turning what an appliance says into what the rest of this expects.

The whole point of local control is that nothing above it can tell. So what
is checked here is that the shapes coming out match the shapes the cloud
half produces for the same appliance, key for key and value for value.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.homeconnect import iddf, local
from custom_components.homeconnect.capability import (
    NUMBER,
    SELECT,
    SWITCH,
    platform_for,
)
from custom_components.homeconnect.errors import HomeConnectAuthError, HomeConnectError
from custom_components.homeconnect.finder import Finder, Where, _plainly, _preferred

from .common import described_as, noting_the_loop

FIXTURES = Path(__file__).parent / "fixtures"
ENTRIES = iddf.parse(
    (FIXTURES / "FeatureMapping.xml").read_bytes(),
    (FIXTURES / "DeviceDescription.xml").read_bytes(),
)
DESCRIBED = local.describe(ENTRIES)

HAID = "BOSCH-WAV28MH0GB-1234567890AB"


def test_a_setting_becomes_what_it_would_have_from_the_cloud() -> None:
    """The same rules decide, so a choice of three is a choice either way
    round and a flag is a switch either way round."""
    power = DESCRIBED.settings["BSH.Common.Setting.PowerState"]
    assert platform_for(power) is SELECT
    assert platform_for(DESCRIBED.settings["BSH.Common.Setting.ChildLock"]) is SWITCH


def test_a_choice_between_on_and_off_is_a_switch_here_too() -> None:
    entries = dict(ENTRIES)
    entries[0x0100] = iddf.Entry(
        uid=0x0100,
        kind="setting",
        key="BSH.Common.Setting.PowerState",
        access="readWrite",
        values={
            1: "BSH.Common.EnumType.PowerState.Off",
            2: "BSH.Common.EnumType.PowerState.On",
        },
    )
    power = local.describe(entries).settings["BSH.Common.Setting.PowerState"]
    assert platform_for(power) is SWITCH
    assert power.on_value() == "BSH.Common.EnumType.PowerState.On"
    assert power.off_value() == "BSH.Common.EnumType.PowerState.Off"


def test_the_commands_are_kept_apart_from_the_settings() -> None:
    assert DESCRIBED.commands == ("BSH.Common.Command.AcknowledgeEvent",)
    assert "BSH.Common.Command.AcknowledgeEvent" not in DESCRIBED.settings


PAUSE = 0x0219
ECO = 0x7267
FINISH_IN = 0x0227


def _like_a_washer() -> dict[int, iddf.Entry]:
    """What a Bosch washer writes: every programme unavailable, the option it
    runs with locked at the root and open under the programme, and pause
    locked until it is running."""
    entries = dict(ENTRIES)
    entries[PAUSE] = iddf.Entry(
        PAUSE, "command", "BSH.Common.Command.PauseProgram", access="none"
    )
    entries[ECO] = iddf.Entry(
        ECO, "program", "LaundryCare.Washer.Program.Eco4060", available=False
    )
    entries[FINISH_IN] = iddf.Entry(
        FINISH_IN,
        "option",
        "BSH.Common.Option.FinishInRelative",
        access="none",
        minimum=0,
        maximum=86400,
        step=60,
    )
    made = (ECO << 16) | FINISH_IN
    entries[made] = iddf.Entry(
        made,
        "option",
        "BSH.Common.Option.FinishInRelative",
        access="readWrite",
        under=ECO,
    )
    return entries


def test_a_command_it_will_not_take_is_not_offered() -> None:
    """Pause written "none" is refused with a 400 until the appliance says
    otherwise, so it is not offered until then."""
    described = local.describe(_like_a_washer())
    assert "BSH.Common.Command.PauseProgram" not in described.commands


def test_a_programme_written_unavailable_is_offered_once_turned_on() -> None:
    entries = _like_a_washer()
    assert "LaundryCare.Washer.Program.Eco4060" not in local.describe(entries).programs

    changed = local.changed(entries, {ECO: {"available": True}})
    described = local.describe(changed)
    assert "LaundryCare.Washer.Program.Eco4060" in described.programs
    finish = described.options["LaundryCare.Washer.Program.Eco4060"][
        "BSH.Common.Option.FinishInRelative"
    ]
    # Writable as the programme says, over the root's range.
    assert finish.access == "readWrite"
    assert (finish.minimum, finish.maximum, finish.step) == (0, 86400, 60)


def test_a_command_turned_on_is_offered() -> None:
    changed = local.changed(_like_a_washer(), {PAUSE: {"access": "writeOnly"}})
    assert "BSH.Common.Command.PauseProgram" in local.describe(changed).commands


def test_a_change_moves_only_what_it_names() -> None:
    entries = _like_a_washer()
    changed = local.changed(
        entries,
        {
            # Written in capitals by a real appliance.
            PAUSE: {"parentUID": 0, "access": "WRITEONLY"},
            # Not what a description would write there, so left alone.
            ECO: {"available": "true", "access": 3},
            # A number never described has nothing to change.
            0xBEEF: {"available": True},
        },
    )
    assert changed[PAUSE].writable
    assert changed[PAUSE].available
    assert changed[ECO] == entries[ECO]
    assert 0xBEEF not in changed
    # What was learnt is not touched.
    assert not entries[PAUSE].writable


def test_a_setting_or_option_keeps_what_the_file_says() -> None:
    """Whether one can be written decides which entity it is. A hob locks two
    of its settings once connected, which read over the file would have made
    a sensor of a select and a binary sensor of a switch, each beside the
    entity it had. The setting is still told it is locked, for availability."""
    entries = _like_a_washer()
    changes = {
        0x0102: {"parentUID": 259, "available": False, "access": "NONE"},
        FINISH_IN: {"access": "READWRITE", "max": 43200},
    }
    changed = local.changed(entries, changes)
    assert changed[0x0102].access == entries[0x0102].access
    assert changed[FINISH_IN] == entries[FINISH_IN]
    child_lock = local.describe(changed).settings["BSH.Common.Setting.ChildLock"]
    assert platform_for(child_lock) is SWITCH
    assert child_lock.writable
    assert not child_lock.writable_now


def test_a_setting_unlocked_as_it_goes_is_writable_now() -> None:
    entries = dict(ENTRIES)
    entries[0x0102] = replace(entries[0x0102], access="read")
    child_lock = local.describe(entries).settings["BSH.Common.Setting.ChildLock"]
    assert not child_lock.writable_now

    changed = local.changed(entries, {0x0102: {"access": "READWRITE"}})
    child_lock = local.describe(changed).settings["BSH.Common.Setting.ChildLock"]
    assert not child_lock.writable
    assert child_lock.writable_now


CELSIUS = 0x2006
FAHRENHEIT = 0x2025
SETPOINT = "Refrigeration.Common.Setting.Freezer.SetpointTemperature"


def _like_a_fridge() -> dict[int, iddf.Entry]:
    """What a Bosch fridge writes for its freezer: a setpoint in each unit,
    the Fahrenheit one unavailable whatever unit it is set to."""
    celsius = iddf.Entry(
        CELSIUS,
        "setting",
        SETPOINT,
        access="readWrite",
        minimum=-21.0,
        maximum=-14.0,
        step=1.0,
        content=0x07,
    )
    return {
        CELSIUS: celsius,
        FAHRENHEIT: replace(
            celsius,
            uid=FAHRENHEIT,
            key=f"{SETPOINT}Fahrenheit",
            available=False,
            minimum=-7.0,
            maximum=6.0,
            content=0x08,
        ),
    }


# The changes that fridge sends as each unit is turned on, as captured.
IN_CELSIUS = {
    "parentUID": 0,
    "available": True,
    "access": "READWRITE",
    "min": -22,
    "max": -14,
    "stepSize": 1,
    "value": -18,
}
IN_FAHRENHEIT = {**IN_CELSIUS, "min": -7, "max": 6, "value": 0}
TURNED_OFF = {"parentUID": 0, "available": False}


def _takes(entries: dict[int, iddf.Entry]) -> tuple[bool, bool]:
    """Whether the Celsius and the Fahrenheit setpoint can be set now."""
    settings = local.describe(entries).settings
    assert {platform_for(one) for one in settings.values()} == {NUMBER}
    return (
        settings[SETPOINT].writable_now,
        settings[f"{SETPOINT}Fahrenheit"].writable_now,
    )


def test_only_the_setpoint_of_the_unit_in_use_can_be_set() -> None:
    """A fridge turns one off without a word about its access, so what it
    last said of that does not keep it on."""
    learnt = _like_a_fridge()
    assert _takes(learnt) == (True, False)
    live = local.changed(learnt, {CELSIUS: TURNED_OFF, FAHRENHEIT: IN_FAHRENHEIT})
    assert _takes(live) == (False, True)
    live = local.changed(live, {CELSIUS: IN_CELSIUS})
    live = local.changed(live, {FAHRENHEIT: TURNED_OFF})
    assert _takes(live) == (True, False)
    live = local.changed(live, {CELSIUS: TURNED_OFF})
    live = local.changed(live, {FAHRENHEIT: IN_FAHRENHEIT})
    assert _takes(live) == (False, True)
    # Neither a change of access alone nor nonsense brings one back.
    live = local.changed(live, {CELSIUS: {"access": "READWRITE"}})
    live = local.changed(live, {CELSIUS: {"available": "true"}})
    assert _takes(live) == (False, True)


def _range(entries: dict[int, iddf.Entry]) -> tuple[Any, Any, Any]:
    celsius = local.describe(entries).settings[SETPOINT]
    return celsius.minimum, celsius.maximum, celsius.step


def test_a_setting_takes_the_range_the_appliance_gives_it() -> None:
    """The fridge goes to -22 where its file stops at -21."""
    learnt = _like_a_fridge()
    live = local.changed(learnt, {CELSIUS: IN_CELSIUS})
    assert _range(live) == (-22.0, -14.0, 1.0)
    # One turned off says nothing of its range, and one end may move alone.
    live = local.changed(live, {CELSIUS: TURNED_OFF})
    assert _range(live) == (-22.0, -14.0, 1.0)
    live = local.changed(live, {CELSIUS: {"max": -15, "stepSize": 0.5}})
    assert _range(live) == (-22.0, -15.0, 0.5)
    assert _range(learnt) == (-21.0, -14.0, 1.0)


@pytest.mark.parametrize(
    "said",
    [
        {"min": -14, "max": -22},
        {"min": 0, "max": 0},
        {"min": "-22", "max": None},
        {"min": True, "max": [1]},
        {"min": float("nan"), "max": float("inf")},
        {"min": -(10**400), "max": 10**400},
        {"stepSize": 0},
        {"stepSize": -1},
    ],
)
def test_a_range_that_makes_no_sense_is_not_taken(said: dict[str, Any]) -> None:
    live = local.changed(_like_a_fridge(), {CELSIUS: said})
    assert _range(live) == (-21.0, -14.0, 1.0)


def test_a_range_given_to_a_setting_without_one_does_not_move_it() -> None:
    """A washer sends a range with its power state, which is a choice, and one
    taken by a flag would make a number of the switch."""
    said = {"available": True, "access": "READWRITE", "min": 0, "max": 3}
    live = local.changed(ENTRIES, {0x0100: said, 0x0102: said})
    settings = local.describe(live).settings
    assert platform_for(settings["BSH.Common.Setting.PowerState"]) is SELECT
    assert platform_for(settings["BSH.Common.Setting.ChildLock"]) is SWITCH
    assert live[0x0102].minimum is None


def test_the_length_of_a_text_is_not_a_range_to_move() -> None:
    """A favourite's name has a shortest and a longest, and one cut below the
    name it holds is a state Home Assistant refuses."""
    live = local.changed(ENTRIES, {0x010B: {"min": 0, "max": 3}})
    assert live[0x010B] == ENTRIES[0x010B]


def _told_into(told: list[str]) -> local.LocalControl:
    return local.LocalControl(
        cast(HomeAssistant, None),
        object(),
        None,
        None,
        lambda *_a: None,
        lambda *_a: None,
        on_described=told.append,
    )


def test_every_change_at_once_stands_in_for_what_came_before() -> None:
    """The answer to asking for every change starts again from the file, so
    something the appliance has since turned back off does not linger. A
    change on its own lands on top of what is already said."""
    told: list[str] = []
    control = _told_into(told)
    control._known[HAID] = local.Known(key="AAAA", iv=None, entries=_like_a_washer())

    control.described_changes(HAID, {ECO: {"available": True}}, whole=True)
    control.described_changes(HAID, {PAUSE: {"access": "writeOnly"}}, whole=False)
    described = control.described(HAID)
    assert "LaundryCare.Washer.Program.Eco4060" in described.programs
    assert "BSH.Common.Command.PauseProgram" in described.commands

    control.described_changes(HAID, {}, whole=True)
    described = control.described(HAID)
    assert "LaundryCare.Washer.Program.Eco4060" not in described.programs
    assert "BSH.Common.Command.PauseProgram" not in described.commands
    assert told == [HAID, HAID, HAID]
    # Never written down: the file as learnt is what is kept.
    assert not control._known[HAID].entries[ECO].available


def test_a_change_for_an_appliance_never_learnt_is_passed_over() -> None:
    told: list[str] = []
    control = _told_into(told)
    control.described_changes(HAID, {ECO: {"available": True}}, whole=True)
    assert told == []
    assert control.entries(HAID) == {}


def test_what_it_is_holding_is_sorted_the_way_the_cloud_sorts_it() -> None:
    found = local.sort(ENTRIES, {0x0100: 2, 0x0101: 5, 0x0102: True, 0x0103: 7})
    assert found.settings["BSH.Common.Setting.PowerState"].value == (
        "BSH.Common.EnumType.PowerState.On"
    )
    assert found.status["BSH.Common.Status.OperationState"].value == (
        "BSH.Common.EnumType.OperationState.Run"
    )
    assert found.settings["BSH.Common.Setting.ChildLock"].value is True
    assert found.status["Cooking.Hob.Status.Zone.001.PowerLevel"].value == 7
    assert not found.events


def test_an_event_lands_among_the_events() -> None:
    found = local.sort(ENTRIES, {0x0105: True})
    assert found.events["BSH.Common.Event.ProgramFinished"].value is True


def test_a_number_it_never_described_is_dropped() -> None:
    """There is nothing to call it and nothing to say what its value means."""
    found = local.sort(ENTRIES, {0x0100: 2, 0xDEAD: 1})
    assert list(found.settings) == ["BSH.Common.Setting.PowerState"]


def _with_programmes() -> dict[int, iddf.Entry]:
    entries = dict(ENTRIES)
    entries[0x0300] = iddf.Entry(0x0300, "program", "LaundryCare.Washer.Program.Cotton")
    entries[0x0301] = iddf.Entry(0x0301, "program", "LaundryCare.Washer.Program.Wool")
    entries[0x0302] = iddf.Entry(
        0x0302,
        "option",
        "LaundryCare.Washer.Option.Temperature",
        access="readWrite",
        minimum=20,
        maximum=90,
        under=0x0300,
    )
    entries[0x0303] = iddf.Entry(
        0x0303,
        "option",
        "BSH.Common.Option.Duration",
        access="readWrite",
        minimum=0,
        maximum=3600,
    )
    entries[0x0304] = iddf.Entry(
        0x0304, "setting", "BSH.Common.Root.SelectedProgram", access="readWrite"
    )
    entries[0x0305] = iddf.Entry(0x0305, "status", "BSH.Common.Root.ActiveProgram")
    return entries


def test_an_option_written_inside_a_programme_belongs_to_it() -> None:
    """And one written on its own belongs to all of them, which is how a
    description that does not bother to say says it."""
    described = local.describe(_with_programmes())
    assert set(described.programs) == {
        # The one the description itself carries, and the two added here.
        "Cooking.Hob.Program.PowerLevel",
        "LaundryCare.Washer.Program.Cotton",
        "LaundryCare.Washer.Program.Wool",
    }
    cotton = described.options["LaundryCare.Washer.Program.Cotton"]
    wool = described.options["LaundryCare.Washer.Program.Wool"]
    assert "LaundryCare.Washer.Option.Temperature" in cotton
    assert "LaundryCare.Washer.Option.Temperature" not in wool
    # The one with no programme of its own turns up under both.
    assert "BSH.Common.Option.Duration" in cotton
    assert "BSH.Common.Option.Duration" in wool
    assert platform_for(cotton["LaundryCare.Washer.Option.Temperature"]) is NUMBER


def test_a_programme_narrows_the_range_of_an_option_but_keeps_what_it_is() -> None:
    """A root option carries the widest range and what it is measured in. A
    programme may cap that range; it does not restate the measure, so the cap
    is taken from the programme and the measure kept from the root."""
    narrow = 0x0401
    entries = {
        0x0224: iddf.Entry(
            0x0224,
            "option",
            "BSH.Common.Option.Duration",
            access="readWrite",
            minimum=0,
            maximum=266400,
            content=0x10,  # a length of time, measured in seconds
        ),
        narrow: iddf.Entry(narrow, "program", "Cooking.Hob.Program.Frying"),
        0x0402: iddf.Entry(0x0402, "program", "Cooking.Hob.Program.Simmer"),
        (narrow << 16) | 0x0224: iddf.Entry(
            (narrow << 16) | 0x0224,
            "option",
            "BSH.Common.Option.Duration",
            access="readWrite",
            minimum=0,
            maximum=35940,
            under=narrow,
        ),
    }
    options = local.describe(entries).options
    frying = options["Cooking.Hob.Program.Frying"]
    # Frying names the option, with its own cap and the root's measure kept.
    duration = frying["BSH.Common.Option.Duration"]
    assert duration.maximum == 35940
    assert duration.unit == "s"
    assert duration.numeric
    # Simmer does not name it, so it is not among Simmer's options at all.
    assert "BSH.Common.Option.Duration" not in options["Cooking.Hob.Program.Simmer"]


def test_a_programme_is_not_offered_an_option_another_programme_keeps() -> None:
    """A root option some programme names belongs to those programmes alone,
    not to every programme that happens to share the appliance."""
    cotton, wool, spin = 0x0300, 0x0301, "LaundryCare.Washer.Option.SpinSpeed"
    entries = {
        0x0500: iddf.Entry(
            0x0500, "option", spin, access="readWrite", minimum=0, maximum=1600
        ),
        cotton: iddf.Entry(cotton, "program", "LaundryCare.Washer.Program.Cotton"),
        wool: iddf.Entry(wool, "program", "LaundryCare.Washer.Program.Wool"),
        (cotton << 16) | 0x0500: iddf.Entry(
            (cotton << 16) | 0x0500,
            "option",
            spin,
            access="readWrite",
            minimum=0,
            maximum=1600,
            under=cotton,
        ),
    }
    options = local.describe(entries).options
    assert spin in options["LaundryCare.Washer.Program.Cotton"]
    assert spin not in options["LaundryCare.Washer.Program.Wool"]


def test_a_programme_can_shorten_the_list_of_choices_for_an_option() -> None:
    """The same narrowing applies to a choice: a programme may offer fewer of
    the members the root option lists."""
    warm = 0x0401
    entries = {
        0x0500: iddf.Entry(
            0x0500,
            "option",
            "Cooking.Hob.Option.WarmingLevel",
            access="readWrite",
            values={1: "Low", 2: "Medium", 3: "High"},
        ),
        warm: iddf.Entry(warm, "program", "Cooking.Hob.Program.KeepWarm"),
        (warm << 16) | 0x0500: iddf.Entry(
            (warm << 16) | 0x0500,
            "option",
            "Cooking.Hob.Option.WarmingLevel",
            access="readWrite",
            values={1: "Low", 2: "Medium"},
            under=warm,
        ),
    }
    options = local.describe(entries).options
    level = options["Cooking.Hob.Program.KeepWarm"]["Cooking.Hob.Option.WarmingLevel"]
    assert level.values == ("Low", "Medium")


def test_the_programme_slots_hold_a_programme_rather_than_a_value() -> None:
    entries = _with_programmes()
    found = local.sort(entries, {0x0304: 0x0300, 0x0305: 0x0301})
    assert found.selected == "LaundryCare.Washer.Program.Cotton"
    assert found.active == "LaundryCare.Washer.Program.Wool"
    # And they are not left lying among the settings as raw numbers.
    assert "BSH.Common.Root.SelectedProgram" not in found.settings


def test_nothing_running_is_said_by_the_slot_holding_nothing() -> None:
    found = local.sort(_with_programmes(), {0x0305: 0})
    assert found.active is None


def test_a_slot_the_appliance_did_not_mention_is_left_unsaid() -> None:
    """A delta about one slot must not read as emptying the other, so each slot
    carries whether the appliance spoke of it at all."""
    found = local.sort(_with_programmes(), {0x0305: 0x0301})
    assert found.active == "LaundryCare.Washer.Program.Wool"
    assert found.active_said is True
    # The selected slot was not in the delta, so it is left unsaid, not None.
    assert found.selected is None
    assert found.selected_said is False


def test_a_slot_emptied_is_said_to_be_empty() -> None:
    """A programme finishing empties its slot, which has to read as a real
    change rather than as silence, or the finished programme is never cleared."""
    found = local.sort(_with_programmes(), {0x0305: 0})
    assert found.active is None
    assert found.active_said is True


def test_a_value_goes_back_as_the_number_it_goes_by() -> None:
    entry = ENTRIES[0x0100]
    assert local._as_sent(entry, "BSH.Common.EnumType.PowerState.On") == 2
    # A flag is a flag, and a figure is a figure.
    assert local._as_sent(ENTRIES[0x0102], True) is True
    assert local._as_sent(ENTRIES[0x0103], 7) == 7


def test_what_is_needed_to_talk_to_one_survives_being_written_down() -> None:
    known = local.Known(key="AAAA", iv=None, entries=ENTRIES)
    read = local.Known.from_stored(known.as_stored())
    assert read is not None
    assert read.key == "AAAA"
    assert read.entries[0x0100].key == ENTRIES[0x0100].key
    assert read.entries[0x0100].values == ENTRIES[0x0100].values
    assert local.describe(read.entries).settings.keys() == DESCRIBED.settings.keys()


def test_something_written_down_that_no_longer_reads_is_dropped() -> None:
    assert local.Known.from_stored({"key": "a", "entries": "not a mapping"}) is None
    assert local.Known.from_stored("nonsense") is None


def test_a_length_of_time_is_counted_in_seconds() -> None:
    """An alarm clock running to 35940 is not 35940 of nothing."""
    described = local.describe(ENTRIES)
    clock = described.settings["BSH.Common.Setting.AlarmClock"]
    assert clock.unit == "s"
    assert clock.numeric
    assert platform_for(clock) is NUMBER


def test_something_holding_words_is_not_a_figure_between_two_ends() -> None:
    """A name has a shortest and a longest it may be, which is a range like
    any other until it is read as what it is. Read as one it becomes a slider
    that sets a name to a number."""
    described = local.describe(ENTRIES)
    named = described.settings["BSH.Common.Setting.Favorite.001.Name"]
    assert named.type == "String"
    assert named.minimum == 1
    assert named.maximum == 30
    assert not named.numeric
    assert platform_for(named) is not NUMBER


def test_a_reading_is_measured_in_what_its_number_says() -> None:
    found = local.sort(ENTRIES, {0x010A: -55})
    assert found.status["BSH.Common.Status.WiFiSignalStrength"].unit == "dBm"


def test_what_a_thing_is_survives_being_written_down() -> None:
    """The number saying what each thing is has to be kept with the rest of
    the description. Read back without it, an alarm clock goes back to being
    35940 of nothing and a name goes back to being a slider."""
    known = local.Known(key="AAAA", iv=None, entries=ENTRIES)
    back = local.Known.from_stored(known.as_stored())
    assert back is not None
    assert {uid: one.content for uid, one in back.entries.items()} == {
        uid: one.content for uid, one in ENTRIES.items()
    }
    assert back.entries[0x010C].content == 0x10


def test_a_programmes_own_limits_survive_being_written_down() -> None:
    """A refinement is kept under the programme it belongs to. Read back
    without that, every programme would go back to the widest range."""
    made = (0x0401 << 16) | 0x0224
    entries = dict(ENTRIES)
    entries[made] = iddf.Entry(
        made,
        "option",
        "BSH.Common.Option.Duration",
        access="readWrite",
        minimum=0,
        maximum=35940,
        under=0x0401,
    )
    back = local.Known.from_stored(
        local.Known(key="AAAA", iv=None, entries=entries).as_stored()
    )
    assert back is not None
    assert back.entries[made].under == 0x0401
    assert back.entries[made].maximum == 35940


def test_a_description_stored_before_this_still_reads() -> None:
    """One written down by an older release has no such number in it."""
    known = local.Known(key="AAAA", iv=None, entries=ENTRIES)
    stored = known.as_stored()
    for one in stored["entries"].values():
        del one["content"]
    back = local.Known.from_stored(stored)
    assert back is not None
    assert all(one.content is None for one in back.entries.values())


def test_a_fixed_value_survives_being_written_down() -> None:
    """A hob's zone geometry is a fixed value in the description, and it has to
    come back word for word or the card cannot place the zone."""
    entries = {
        1: iddf.Entry(
            uid=1,
            kind="status",
            key="Cooking.Hob.Status.Zone.100.Position",
            static='{"x":147,"y":194,"angleX":0}',
        )
    }
    known = local.Known(key="AAAA", iv=None, entries=entries)
    back = local.Known.from_stored(known.as_stored())
    assert back is not None
    assert back.entries[1].static == '{"x":147,"y":194,"angleX":0}'


def test_a_description_with_no_fixed_values_still_reads() -> None:
    """One written down before geometry was kept has no such field, and reads
    as an appliance that gave none."""
    known = local.Known(key="AAAA", iv=None, entries=ENTRIES)
    stored = known.as_stored()
    for one in stored["entries"].values():
        one.pop("static", None)
    back = local.Known.from_stored(stored)
    assert back is not None
    assert all(one.static is None for one in back.entries.values())


def test_where_an_appliance_was_last_found_is_written_down() -> None:
    """An appliance shouts its address when it feels like it rather than when
    asked, so one that is quiet when Home Assistant starts would never be
    reached, however reachable it is."""
    known = local.Known(
        key="AAAA", iv=None, entries=ENTRIES, where=Where("172.20.0.209", 443)
    )
    back = local.Known.from_stored(known.as_stored())
    assert back is not None
    assert back.where == Where("172.20.0.209", 443)
    # One never yet heard from has nowhere written down, and still reads.
    quiet = local.Known.from_stored(
        local.Known(key="AAAA", iv=None, entries=ENTRIES).as_stored()
    )
    assert quiet is not None
    assert quiet.where is None


def test_a_thing_holding_a_programme_number_reads_as_the_programme() -> None:
    """A zone has slots of its own, and a hob with five zones was reporting
    five raw numbers where the root slots read as names. The schema says
    which entries hold another thing's number, so all of them read alike."""
    found = local.sort(ENTRIES, {0x010D: 0x0109})
    zone = found.status["Cooking.Hob.Status.Zone.100.ActiveProgram"]
    assert zone.value == "Cooking.Hob.Program.PowerLevel"
    # Nothing means no programme, the same as for the root slots.
    assert (
        local.sort(ENTRIES, {0x010D: 0})
        .status["Cooking.Hob.Status.Zone.100.ActiveProgram"]
        .value
        is None
    )


async def test_a_new_appliance_without_a_key_does_not_stop_the_known_ones() -> None:
    """An account already reaching an appliance directly gains one the cloud
    holds no key for. That is one appliance to leave out, not none to reach,
    and an entry that came up before must come up again."""
    account = MagicMock()
    account.keys = AsyncMock(return_value={})
    store = MagicMock()
    store.async_save = AsyncMock()
    control = local.LocalControl(
        cast(HomeAssistant, None),
        object(),
        account,
        store,
        lambda *_a: None,
        lambda *_a: None,
    )
    control._known["BOSCH-HOB-1"] = local.Known(key="AAAA", iv=None, entries={})

    failed = await control.learn(["BOSCH-HOB-1", "BOSCH-FRIDGE-2"])

    account.keys.assert_awaited_once_with(["BOSCH-FRIDGE-2"])
    assert control.knows("BOSCH-HOB-1")
    assert not control.knows("BOSCH-FRIDGE-2")
    assert list(failed) == ["BOSCH-FRIDGE-2"]
    assert "no key" in failed["BOSCH-FRIDGE-2"]


async def test_the_account_refusing_keys_leaves_the_known_ones_reached() -> None:
    """Every appliance still to learn has failed, and is said to have. The
    ones learnt before need nothing from the account and stay as they were."""
    account = MagicMock()
    account.keys = AsyncMock(side_effect=HomeConnectAuthError("refused (401)"))
    store = MagicMock()
    store.async_save = AsyncMock()
    control = local.LocalControl(
        cast(HomeAssistant, None),
        object(),
        account,
        store,
        lambda *_a: None,
        lambda *_a: None,
    )
    control._known["BOSCH-HOB-1"] = local.Known(key="AAAA", iv=None, entries={})

    failed = await control.learn(["BOSCH-HOB-1", "BOSCH-FRIDGE-2", "BOSCH-OVEN-3"])

    assert control.knows("BOSCH-HOB-1")
    assert set(failed) == {"BOSCH-FRIDGE-2", "BOSCH-OVEN-3"}
    assert all("401" in reason for reason in failed.values())


async def test_a_description_is_read_off_the_event_loop(hass: HomeAssistant) -> None:
    """Unzipping and parsing a description takes tens of milliseconds on a
    Raspberry Pi, all of which the loop would otherwise stand still for."""
    account = MagicMock()
    account.keys = AsyncMock(return_value={"BOSCH-HOB-1": {"key": "AAAA"}})
    account.description = AsyncMock(return_value=described_as("BOSCH-HOB-1"))
    store = MagicMock()
    store.async_save = AsyncMock()
    control = local.LocalControl(
        hass, object(), account, store, lambda *_a: None, lambda *_a: None
    )
    on_loop: list[bool] = []

    with patch.object(local, "unpack", noting_the_loop(iddf.unpack, on_loop)):
        await control.learn(["BOSCH-HOB-1"])

    assert on_loop == [False]
    assert control.knows("BOSCH-HOB-1")


def test_the_identity_is_carried_into_every_link() -> None:
    """One connection is allowed per identity, so the name this install says
    has to reach the appliance. It is set once and put on every link."""
    control = local.LocalControl(
        cast(HomeAssistant, None),
        object(),
        None,
        None,
        lambda *_a: None,
        lambda *_a: None,
        identity="homeassistant-abcd",
    )
    link = control._make(
        "BOSCH-X-1", local.Known(key="AAAA", iv=None, entries={}), Where("h", 80)
    )
    assert link._identifier == "homeassistant-abcd"


def test_ipv4_is_preferred_over_an_ipv6_a_home_network_may_not_route() -> None:
    """An appliance shouts every address it has, and its own IPv6 is often
    one a home network will not route to, while its IPv4 is reached. So the
    IPv4 is taken, and a link-local IPv6 last of all."""
    assert (
        _preferred(["fd74:8e83:4254:c6b0:9627:70ff:fe84:7dcd", "172.20.0.209"])
        == "172.20.0.209"
    )
    # Only IPv6 on offer is still used, and a routable one beats a link-local.
    assert _preferred(["fe80::1%eth0", "fd00::5"]) == "fd00::5"
    assert _preferred(["fd00::5"]) == "fd00::5"
    assert _preferred([]) is None


class Recording:
    """A link that remembers what was put on it and nothing else."""

    def __init__(self) -> None:
        self.written: list[tuple[int, Any]] = []
        self.programmed: list[tuple[int, list[dict[str, Any]], bool]] = []

    async def write(self, uid: int, value: Any) -> None:
        self.written.append((uid, value))

    async def program(
        self, uid: int, options: list[dict[str, Any]], start: bool
    ) -> None:
        self.programmed.append((uid, options, start))


def _reaching(link: Recording) -> local.LocalControl:
    """Local control that knows one appliance and is talking to this link."""
    control = local.LocalControl(
        cast(HomeAssistant, None),
        object(),
        None,
        None,
        lambda *_a: None,
        lambda *_a: None,
    )
    control._known[HAID] = local.Known(key="AAAA", iv=None, entries=_with_programmes())
    control._links[HAID] = cast(Any, link)
    return control


async def test_a_programme_goes_on_its_own_port_not_into_the_value_list() -> None:
    """A programme is not a value. An appliance acknowledges the slot's number
    written into the value list and then ignores it, which looks from here
    exactly like it worked, so it goes on the port the slot really is."""
    link = Recording()
    await _reaching(link).program(
        HAID, "LaundryCare.Washer.Program.Cotton", {}, start=False
    )
    assert link.programmed == [(0x0300, [], False)]
    assert link.written == []


async def test_starting_a_programme_carries_its_options_in_the_same_message() -> None:
    """A slot takes the programme and what it is to run with as one thing, so
    what was held back for the start travels with it rather than one at a
    time beforehand."""
    link = Recording()
    await _reaching(link).program(
        HAID,
        "LaundryCare.Washer.Program.Wool",
        {"BSH.Common.Option.Duration": 1800},
        start=True,
    )
    assert link.programmed == [(0x0301, [{"uid": 0x0303, "value": 1800}], True)]


async def test_a_programme_cannot_be_put_on_one_that_is_not_listening() -> None:
    """The same refusal a plain write gets, rather than a stray attribute error."""
    control = _reaching(Recording())
    control._links.clear()
    with pytest.raises(HomeConnectError, match="nothing is connected"):
        await control.program(
            HAID, "LaundryCare.Washer.Program.Cotton", {}, start=False
        )


async def test_a_programme_the_appliance_never_described_is_refused_here() -> None:
    """Rather than sent as a number the appliance would not recognise."""
    link = Recording()
    control = _reaching(link)
    with pytest.raises(HomeConnectError, match="no programme"):
        await control.program(HAID, "LaundryCare.Washer.Program.Silk", {}, start=False)
    with pytest.raises(HomeConnectError, match="never heard of"):
        await control.program(
            HAID,
            "LaundryCare.Washer.Program.Wool",
            {"LaundryCare.Washer.Option.Spin": 1200},
            start=True,
        )
    assert link.programmed == []


async def test_an_appliance_shouting_its_id_without_the_index_is_still_found(
    hass: HomeAssistant,
) -> None:
    finder = Finder(hass, lambda: None)
    where = Where("10.0.0.7", 80)
    finder._found[_plainly("Oven SIEMENS-HR578G5S6-1234567890AB.local.")] = where
    assert finder.where("SIEMENS-HR578G5S6-1234567890AB-001") == where
    assert finder.where("SIEMENS-OTHER-1122334455-001") is None


def test_a_slot_asking_for_every_option_says_so() -> None:
    """The fixture's selected slot is written fullOptionSet="true", its
    active one has no such attribute."""
    assert ENTRIES[0x0108].full_option_set
    assert not ENTRIES[0x0107].full_option_set
    back = local.Known.from_stored(
        local.Known(key="AAAA", iv=None, entries=ENTRIES).as_stored()
    )
    assert back is not None
    assert back.entries[0x0108].full_option_set
    assert not back.entries[0x0107].full_option_set


async def test_what_the_programme_runs_with_stays_behind_unless_asked() -> None:
    """A washer or a dishwasher writes fullOptionSet="false" and starts with
    only what was held back, as it always has."""
    link = Recording()
    control = _reaching(link)
    control._known[HAID] = local.Known(
        key="AAAA",
        iv=None,
        entries={
            uid: replace(entry, full_option_set=False)
            for uid, entry in _with_programmes().items()
        },
    )
    await control.program(
        HAID,
        "LaundryCare.Washer.Program.Wool",
        {},
        start=True,
        extra={"BSH.Common.Option.Duration": 1800},
    )
    assert link.programmed == [(0x0301, [], True)]


async def test_what_the_programme_runs_with_goes_along_if_known() -> None:
    link = Recording()
    await _reaching(link).program(
        HAID,
        "LaundryCare.Washer.Program.Wool",
        {},
        start=True,
        extra={"BSH.Common.Option.Duration": 1800, "Never.Heard.Of": 1},
    )
    # the one it numbers goes, the other is left out rather than refused
    assert link.programmed == [(0x0301, [{"uid": 0x0303, "value": 1800}], True)]


async def test_a_slot_that_checks_nothing_is_set_to_a_programme_alone() -> None:
    """A hob writes fullOptionSet="true" and validate="false". Starting still
    takes all of it."""
    written = (FIXTURES / "DeviceDescription.xml").read_bytes()
    parsed = iddf.parse(
        (FIXTURES / "FeatureMapping.xml").read_bytes(),
        written.replace(b"<selectedProgram ", b'<selectedProgram validate="false" '),
    )
    assert ENTRIES[0x0108].validated
    assert not parsed[0x0108].validated
    kept = local.Known(key="AAAA", iv=None, entries=parsed).as_stored()
    back = local.Known.from_stored(kept)
    assert back is not None
    assert not back.entries[0x0108].validated

    link = Recording()
    control = _reaching(link)
    entries = _with_programmes()
    entries[0x0108] = back.entries[0x0108]
    control._known[HAID] = local.Known(key="AAAA", iv=None, entries=entries)
    for start in (False, True):
        await control.program(
            HAID,
            "LaundryCare.Washer.Program.Wool",
            {},
            start=start,
            extra={"BSH.Common.Option.Duration": 1800},
        )
    assert link.programmed == [
        (0x0301, [], False),
        (0x0301, [{"uid": 0x0303, "value": 1800}], True),
    ]


async def test_an_option_given_on_its_own_is_not_sent_twice() -> None:
    link = Recording()
    await _reaching(link).program(
        HAID,
        "LaundryCare.Washer.Program.Wool",
        {"BSH.Common.Option.Duration": 900},
        start=True,
        extra={"BSH.Common.Option.Duration": 1800},
    )
    assert link.programmed == [(0x0301, [{"uid": 0x0303, "value": 900}], True)]


OVEN_PROGRAMME = "Cooking.Oven.Program.HeatingMode.HotAir"


def _oven_with(
    options: dict[str, Any], held: dict[str, Any], program: str = OVEN_PROGRAMME
) -> Any:
    from custom_components.homeconnect.appliance import Appliance, Model
    from custom_components.homeconnect.capability import OPTION, Reading, feature

    described = {}
    for key, access in options.items():
        found = feature({"key": key, "constraints": {"access": access}}, OPTION)
        assert found is not None
        described[key] = found
    return Appliance(
        id="SIEMENS-OVEN-1",
        name="Oven",
        brand="Siemens",
        vib="HR578G5S6",
        enumber="HR578G5S6/74",
        type="Oven",
        serial="1",
        connected=True,
        model=Model(options={program: described}),
        options={key: Reading(value=value) for key, value in held.items()},
        selected=program,
    )


def test_an_oven_says_the_options_again_when_it_starts() -> None:
    from custom_components.homeconnect.appliance import carried_options

    oven = _oven_with(
        {
            "Cooking.Oven.Option.SetpointTemperature": "readWrite",
            "BSH.Common.Option.Duration": "readWrite",
            "BSH.Common.Option.RemainingProgramTime": "read",
            "Cooking.Oven.Option.FastPreHeat": "readWrite",
        },
        {
            "Cooking.Oven.Option.SetpointTemperature": 100,
            "BSH.Common.Option.Duration": 300,
            "BSH.Common.Option.RemainingProgramTime": 250,
        },
    )
    assert carried_options(oven, "Cooking.Oven.Program.HeatingMode.HotAir") == {
        "Cooking.Oven.Option.SetpointTemperature": 100,
        "BSH.Common.Option.Duration": 300,
    }
    assert carried_options(oven, "Cooking.Oven.Program.HeatingMode.Other") == {}


def test_a_programme_says_what_its_options_start_at() -> None:
    """The description writes a default as the member's number, under the
    programme it belongs to, and it is spelled the way values are."""
    from custom_components.homeconnect.iddf import Entry

    level = "Cooking.Common.Option.Hood.VentingLevel"
    stages = {
        0: "Cooking.Hood.EnumType.Stage.FanOff",
        2: "Cooking.Hood.EnumType.Stage.FanStage02",
    }
    entries = {
        0xD80B: Entry(
            uid=0xD80B, kind="program", key="Cooking.Common.Program.Hood.Venting"
        ),
        0xD80C: Entry(
            uid=0xD80C, kind="option", key=level, access="readWrite", values=stages
        ),
        0xD80BD80C: Entry(
            uid=0xD80BD80C,
            kind="option",
            key=level,
            access="readWrite",
            values=stages,
            under=0xD80B,
            default="2",
        ),
    }
    described = local.describe(entries)
    found = described.options["Cooking.Common.Program.Hood.Venting"][level]
    assert found.default == "Cooking.Hood.EnumType.Stage.FanStage02"

    # And it is kept with the rest of the description between starts.
    known = local.Known(key="AAAA", iv=None, entries=entries)
    read = local.Known.from_stored(known.as_stored())
    assert read is not None
    assert read.entries[0xD80BD80C].default == "2"


def test_a_default_is_read_as_what_the_thing_holds() -> None:
    """A figure is a figure and a flag a flag, but a hob's presence token is
    text and defaults to the text "0", not to nought."""
    from custom_components.homeconnect.iddf import Entry

    def default(written: str, content: int | None = None) -> Any:
        entry = Entry(uid=1, kind="option", key="K", content=content, default=written)
        return local._default(entry)

    assert default("180", 0x02) == 180
    assert default("1.5", 0x11) == 1.5
    assert default("false", 0x01) is False
    assert default("0", 0x05) == "0"


def test_another_programme_starts_at_its_own_defaults() -> None:
    """A hood starts a programme the moment it is picked, while what it reports
    is still the last programme's. Starting manual venting with the fan off
    because the automatic programme had it off is not what was asked for."""
    from custom_components.homeconnect.appliance import (
        Appliance,
        Model,
        carried_options,
    )
    from custom_components.homeconnect.capability import OPTION, Reading, feature

    level = "Cooking.Common.Option.Hood.VentingLevel"
    stages = [
        "Cooking.Hood.EnumType.Stage.FanOff",
        "Cooking.Hood.EnumType.Stage.FanStage02",
    ]
    settable = feature(
        {
            "key": level,
            "constraints": {
                "access": "readWrite",
                "allowedvalues": stages,
                "default": stages[1],
            },
        },
        OPTION,
    )
    reported = feature({"key": level, "constraints": {"access": "read"}}, OPTION)
    assert settable is not None
    assert reported is not None
    hood = Appliance(
        id="BOSCH-HOOD-1",
        name="Hood",
        brand="Bosch",
        vib="DWK91LT60",
        enumber="DWK91LT60/06",
        type="Hood",
        serial="1",
        connected=True,
        model=Model(
            options={
                "Cooking.Common.Program.Hood.Automatic": {level: reported},
                "Cooking.Common.Program.Hood.Venting": {level: settable},
            }
        ),
        options={level: Reading(value=stages[0])},
        active="Cooking.Common.Program.Hood.Automatic",
    )
    assert carried_options(hood, "Cooking.Common.Program.Hood.Venting") == {
        level: stages[1]
    }
    # Back on the programme it is running, what it reports is what it runs with.
    hood.active = "Cooking.Common.Program.Hood.Venting"
    assert carried_options(hood, "Cooking.Common.Program.Hood.Venting") == {
        level: stages[0]
    }

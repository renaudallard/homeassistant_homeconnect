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

"""What the cloud pushes, and what it changes."""

from __future__ import annotations

import copy
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from aiohttp import ClientError
from homeassistant.core import HomeAssistant, State
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.homeconnect.coordinator import SETTLE, HomeConnectCoordinator
from custom_components.homeconnect.events import Event

from .common import API, entry, fixture, serve, set_up, state_of

HAID = "BOSCH-WAV28MH0GB-1234567890AB"


def item(key: str, value: object, **extra: object) -> dict[str, object]:
    return {"key": key, "value": value, **extra}


@pytest.fixture
async def washer(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> HomeConnectCoordinator:
    entry = await set_up(hass, aioclient_mock, "washer")
    coordinator: HomeConnectCoordinator = entry.runtime_data.coordinator
    return coordinator


async def test_a_status_change_reaches_the_entity(
    hass: HomeAssistant, washer: HomeConnectCoordinator
) -> None:
    washer.apply(
        Event(
            "STATUS",
            HAID,
            {
                "items": [
                    item(
                        "BSH.Common.Status.OperationState",
                        "BSH.Common.EnumType.OperationState.Run",
                        displayvalue="Running",
                    )
                ]
            },
        )
    )
    await hass.async_block_till_done()
    assert state_of(hass, "sensor.washer_operation_state") == "Running"


async def test_a_setting_change_reaches_the_switch(
    hass: HomeAssistant, washer: HomeConnectCoordinator
) -> None:
    washer.apply(
        Event("NOTIFY", HAID, {"items": [item("BSH.Common.Setting.ChildLock", True)]})
    )
    await hass.async_block_till_done()
    assert state_of(hass, "switch.washer_child_lock") == "on"


async def test_an_option_change_reaches_the_choice(
    hass: HomeAssistant, washer: HomeConnectCoordinator
) -> None:
    washer.apply(
        Event(
            "NOTIFY",
            HAID,
            {
                "items": [
                    item(
                        "LaundryCare.Washer.Option.SpinSpeed",
                        "LaundryCare.Washer.EnumType.SpinSpeed.RPM800",
                        displayvalue="800 rpm",
                    )
                ]
            },
        )
    )
    await hass.async_block_till_done()
    assert state_of(hass, "select.washer_spin_speed") == "800 rpm"


async def test_something_starting_becomes_the_active_programme(
    hass: HomeAssistant, washer: HomeConnectCoordinator
) -> None:
    washer.apply(
        Event(
            "NOTIFY",
            HAID,
            {
                "items": [
                    item(
                        "BSH.Common.Root.ActiveProgram",
                        "LaundryCare.Washer.Program.Cotton",
                    )
                ]
            },
        )
    )
    await hass.async_block_till_done()
    assert washer.data[HAID].active == "LaundryCare.Washer.Program.Cotton"
    assert state_of(hass, "sensor.washer_active_programme") == "Cottons"


async def test_an_event_reaches_the_thing_that_is_happening(
    hass: HomeAssistant, washer: HomeConnectCoordinator
) -> None:
    washer.apply(
        Event(
            "EVENT",
            HAID,
            {
                "items": [
                    item(
                        "LaundryCare.Washer.Event.IDos1FillLevelPoor",
                        "BSH.Common.EnumType.EventPresentState.Present",
                    )
                ]
            },
        )
    )
    await hass.async_block_till_done()
    assert state_of(hass, "binary_sensor.washer_i_dos_1_fill_level_poor") == "on"


async def test_an_event_nobody_has_heard_of_becomes_an_entity(
    hass: HomeAssistant, washer: HomeConnectCoordinator
) -> None:
    """An appliance only mentions an event once it has something to say."""
    washer.apply(
        Event(
            "EVENT",
            HAID,
            {
                "items": [
                    item(
                        "LaundryCare.Common.Event.DryingProcessFinished",
                        "BSH.Common.EnumType.EventPresentState.Present",
                    )
                ]
            },
        )
    )
    await hass.async_block_till_done()
    state = hass.states.get("binary_sensor.washer_drying_process_finished")
    assert state is not None
    assert state.state == "on"


PRESENT = "BSH.Common.EnumType.EventPresentState.Present"
CONFIRMED = "BSH.Common.EnumType.EventPresentState.Confirmed"
OFF = "BSH.Common.EnumType.EventPresentState.Off"
FINISHED = "BSH.Common.Event.ProgramFinished"
ABORTED = "BSH.Common.Event.ProgramAborted"
PREHEAT = "Cooking.Common.Event.PreheatFinished"


async def _push_event(
    hass: HomeAssistant, washer: HomeConnectCoordinator, key: str, value: str
) -> None:
    washer.apply(Event("EVENT", HAID, {"items": [item(key, value)]}))
    await hass.async_block_till_done()


def _event(hass: HomeAssistant) -> State:
    state = hass.states.get("event.washer_programme")
    assert state is not None
    return state


async def test_a_programme_finishing_fires_the_programme_event(
    hass: HomeAssistant, washer: HomeConnectCoordinator
) -> None:
    await _push_event(hass, washer, FINISHED, PRESENT)
    state = _event(hass)
    assert state.attributes["event_type"] == "finished"
    # The state of an event entity is the moment it last fired.
    assert state.state not in (None, "unknown", "unavailable")


async def test_acknowledging_a_finish_does_not_fire_it_again(
    hass: HomeAssistant, washer: HomeConnectCoordinator
) -> None:
    """Confirmed is the same finish acknowledged at the appliance, not a new
    one, so the clock of when it last fired does not move."""
    await _push_event(hass, washer, FINISHED, PRESENT)
    fired = _event(hass).state
    await _push_event(hass, washer, FINISHED, CONFIRMED)
    assert _event(hass).state == fired


async def test_a_later_finish_fires_afresh(
    hass: HomeAssistant, washer: HomeConnectCoordinator
) -> None:
    await _push_event(hass, washer, FINISHED, PRESENT)
    first = _event(hass).state
    await _push_event(hass, washer, FINISHED, OFF)
    await _push_event(hass, washer, FINISHED, PRESENT)
    assert _event(hass).state != first


async def test_a_programme_cut_short_fires_aborted(
    hass: HomeAssistant, washer: HomeConnectCoordinator
) -> None:
    await _push_event(hass, washer, ABORTED, PRESENT)
    assert _event(hass).attributes["event_type"] == "aborted"


async def test_another_one_off_moment_fires_its_own_type(
    hass: HomeAssistant, washer: HomeConnectCoordinator
) -> None:
    """The event carries more than the programme ending: a preheat reaching
    temperature fires as its own type on the same entity."""
    await _push_event(hass, washer, PREHEAT, PRESENT)
    assert _event(hass).attributes["event_type"] == "preheat_finished"


async def test_a_delayed_start_reads_as_a_clock(
    hass: HomeAssistant, washer: HomeConnectCoordinator
) -> None:
    washer.apply(
        Event(
            "NOTIFY",
            HAID,
            {"items": [item("BSH.Common.Option.StartInRelative", 9000)]},
        )
    )
    await hass.async_block_till_done()
    assert state_of(hass, "time.washer_start_in_relative") == "02:30:00"


async def test_an_appliance_going_away_takes_its_entities_with_it(
    hass: HomeAssistant, washer: HomeConnectCoordinator
) -> None:
    washer.apply(Event("DISCONNECTED", HAID, {}))
    await hass.async_block_till_done()
    assert state_of(hass, "binary_sensor.washer_connection") == "off"
    assert state_of(hass, "switch.washer_child_lock") == "unavailable"


async def test_the_connection_reading_survives_the_appliance_going_away(
    hass: HomeAssistant, washer: HomeConnectCoordinator
) -> None:
    """It is the one entity that means something while nothing answers."""
    washer.apply(Event("DISCONNECTED", HAID, {}))
    await hass.async_block_till_done()
    assert state_of(hass, "binary_sensor.washer_connection") == "off"


async def test_an_event_about_an_appliance_nobody_knows_is_let_alone(
    hass: HomeAssistant, washer: HomeConnectCoordinator
) -> None:
    washer.apply(Event("STATUS", "SIEMENS-XX-99", {"items": [item("A.B.Status.C", 1)]}))
    await hass.async_block_till_done()
    assert "SIEMENS-XX-99" not in washer.data


async def test_an_appliance_coming_back_is_read_again_in_full(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    washer: HomeConnectCoordinator,
) -> None:
    """It has been away, and what it says now is not what it said when it went."""
    washer.apply(Event("DISCONNECTED", HAID, {}))
    await hass.async_block_till_done()
    so_far = len(aioclient_mock.mock_calls)

    washer.apply(Event("CONNECTED", HAID, {}))
    await hass.async_block_till_done()
    # Nothing is asked until the events stop arriving.
    assert len(aioclient_mock.mock_calls) == so_far

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=SETTLE + 1))
    await hass.async_block_till_done()
    asked = [str(url) for _, url, _, _ in aioclient_mock.mock_calls[so_far:]]
    assert any(one.endswith("/status") for one in asked)
    assert any(one.endswith("/settings") for one in asked)
    assert any(one.endswith("/programs/available") for one in asked)


async def test_a_programme_change_asks_only_what_moved_with_it(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    washer: HomeConnectCoordinator,
) -> None:
    """What an appliance offers moves with the programme; what it reports about
    itself does not, and the stream carries that anyway."""
    so_far = len(aioclient_mock.mock_calls)
    washer.apply(
        Event(
            "NOTIFY",
            HAID,
            {
                "items": [
                    item(
                        "BSH.Common.Root.SelectedProgram",
                        "LaundryCare.Washer.Program.EasyCare",
                    )
                ]
            },
        )
    )
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=SETTLE + 1))
    await hass.async_block_till_done()
    asked = [str(url) for _, url, _, _ in aioclient_mock.mock_calls[so_far:]]
    assert any(one.endswith("/programs/available") for one in asked)
    assert not any(one.endswith("/status") for one in asked)


PAUSE = "BSH.Common.Command.PauseProgram"
RESUME = "BSH.Common.Command.ResumeProgram"
DOOR = "BSH.Common.Command.OpenDoor"


class Offering:
    """A washer that lists only the commands it would take at that moment."""

    def __init__(self, hass: HomeAssistant, mock: AiohttpClientMocker) -> None:
        self._hass = hass
        self._mock = mock
        # What asking for the commands comes back with, where that fails.
        self.failing: dict[str, Any] | None = None
        self.coordinator: HomeConnectCoordinator

    def _serve(self, state: str, *commands: str) -> None:
        described = copy.deepcopy(fixture("washer"))
        described["commands"] = [{"key": key} for key in commands]
        described["status"] = [self._at(state)]
        self._mock.clear_requests()
        if self.failing is not None:
            self._mock.get(f"{API}/homeappliances/{HAID}/commands", **self.failing)
        serve(self._mock, [described])

    @staticmethod
    def _at(state: str) -> dict[str, object]:
        return item(
            "BSH.Common.Status.OperationState",
            f"BSH.Common.EnumType.OperationState.{state}",
        )

    def asked(self) -> int:
        """How often the commands were asked for since the last move."""
        return sum(
            str(url).endswith("/commands") for _, url, _, _ in self._mock.mock_calls
        )

    async def start(self, *commands: str) -> None:
        self._serve("Ready", *commands)
        made = entry(self._hass)
        with patch("custom_components.homeconnect.HomeConnectStream.start"):
            await self._hass.config_entries.async_setup(made.entry_id)
            await self._hass.async_block_till_done()
        self.coordinator = made.runtime_data.coordinator

    async def now(self, state: str, *commands: str, remote: bool = True) -> int:
        """Move on to a state, and say how often the commands were asked for."""
        self._serve(state, *commands)
        self.coordinator.apply(
            Event(
                "STATUS",
                HAID,
                {
                    "items": [
                        item("BSH.Common.Status.RemoteControlActive", remote),
                        self._at(state),
                    ]
                },
            )
        )
        await self._hass.async_block_till_done()
        async_fire_time_changed(
            self._hass, dt_util.utcnow() + timedelta(seconds=SETTLE + 1)
        )
        await self._hass.async_block_till_done()
        return self.asked()


async def test_a_command_not_offered_while_idle_turns_up_when_it_is(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The list is of what it would take just then, so one first read while
    nothing was running has no pause in it, and one read while running has no
    resume. Neither would ever turn up if it was only read the once."""
    washer = Offering(hass, aioclient_mock)
    await washer.start(DOOR)
    assert hass.states.get("button.washer_pause_programme") is None

    assert await washer.now("Run", PAUSE) == 1
    assert state_of(hass, "button.washer_pause_programme") != "unavailable"
    assert await washer.now("Pause", RESUME) == 1
    assert state_of(hass, "button.washer_resume_programme") != "unavailable"
    assert state_of(hass, "button.washer_pause_programme") == "unavailable"

    # Both are known from here on, and nothing it once offered was forgotten.
    assert await washer.now("Run", PAUSE) == 0
    assert await washer.now("Pause", RESUME) == 0
    assert washer.coordinator.data[HAID].model.commands == (
        DOOR,
        PAUSE,
        RESUME,
    )
    # Written down at the next poll, so a restart need not learn it again.
    await washer.coordinator.async_refresh()
    stored = await washer.coordinator._store.async_load()
    assert stored is not None
    assert PAUSE in stored["WAV28MH0GB/01"]["commands"]


async def test_an_appliance_with_no_pause_is_asked_once_each_time_it_runs(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Every look counts against the day's quota, and there is one for each
    event that moves the cycle on and one for each poll."""
    washer = Offering(hass, aioclient_mock)
    await washer.start(DOOR)
    assert await washer.now("Ready") == 0
    assert await washer.now("Run") == 1
    assert await washer.now("Run") == 0
    await washer.coordinator.async_refresh()
    await washer.coordinator.async_refresh()
    assert washer.asked() == 0
    assert await washer.now("Finished") == 0
    assert await washer.now("Run") == 1


async def test_no_commands_at_all_is_not_kept_as_the_answer(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """It says what it takes at the moment, and a cloud in trouble can say
    nothing. It is asked once in each state it moves to, for the quota."""
    washer = Offering(hass, aioclient_mock)
    await washer.start()
    assert washer.coordinator.data[HAID].model.commands == ()
    assert await washer.now("Ready") == 0
    assert await washer.now("Finished") == 1
    assert await washer.now("Finished") == 0
    await washer.coordinator.async_refresh()
    assert washer.asked() == 0
    # Without remote control it takes none, so that is no time to ask.
    assert await washer.now("Inactive", DOOR, remote=False) == 0
    assert hass.states.get("button.washer_open_door") is None
    assert await washer.now("Inactive", DOOR) == 1
    assert state_of(hass, "button.washer_open_door") != "unavailable"
    assert await washer.now("Ready", DOOR) == 0


async def test_no_commands_are_asked_for_at_every_run(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Also where nothing could be asked in between."""
    washer = Offering(hass, aioclient_mock)
    await washer.start()
    assert await washer.now("Run") == 1
    assert await washer.now("Finished", remote=False) == 0
    assert await washer.now("Run", PAUSE) == 1
    assert state_of(hass, "button.washer_pause_programme") != "unavailable"


async def test_no_commands_kept_by_an_older_version_are_asked_for(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """One look is enough, whatever state it is in as this starts."""
    washer = Offering(hass, aioclient_mock)
    await washer.start()
    coordinator = washer.coordinator
    await coordinator._save_models()
    stored = await coordinator._store.async_load()
    assert stored is not None
    assert stored["WAV28MH0GB/01"]["commands"] == []
    assert stored["WAV28MH0GB/01"]["described"]

    washer._serve("Ready", DOOR)
    with patch("custom_components.homeconnect.HomeConnectStream.start"):
        assert coordinator.config_entry is not None
        await hass.config_entries.async_reload(coordinator.config_entry.entry_id)
        await hass.async_block_till_done()
    assert washer.asked() == 1
    assert state_of(hass, "button.washer_open_door") != "unavailable"


async def test_commands_wait_for_remote_control(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Without it an appliance takes no command, and an answer saying so must
    not be the one that stands for the rest of the cycle."""
    washer = Offering(hass, aioclient_mock)
    await washer.start()
    assert await washer.now("Run", remote=False) == 0
    assert await washer.now("Run", PAUSE) == 1
    assert state_of(hass, "button.washer_pause_programme") != "unavailable"


@pytest.mark.parametrize(
    ("failing", "refused"),
    [
        ({"status": 404}, True),
        ({"status": 409, "json": {"error": {"key": "SDK.Error"}}}, True),
        ({"status": 403}, False),
        ({"status": 429}, False),
        ({"status": 500}, False),
        ({"text": "<html>"}, False),
        ({"json": []}, False),
        ({"exc": TimeoutError()}, False),
        ({"exc": ClientError()}, False),
    ],
)
async def test_not_being_told_the_commands_costs_nothing_else(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    failing: dict[str, Any],
    refused: bool,
) -> None:
    """It is the last thing asked and the least of it. The rest of what was
    read stays, and what was known of the commands does too. One that failed
    is asked again at the next look, and one refused as it next pauses or
    runs."""
    washer = Offering(hass, aioclient_mock)
    await washer.start(DOOR)
    washer.failing = failing
    washer._serve("Run", PAUSE)
    await washer.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert washer.asked() == 1
    assert state_of(hass, "sensor.washer_operation_state") == "Run"
    assert washer.coordinator.data[HAID].model.commands == (DOOR,)

    washer.failing = None
    assert await washer.now("Run", PAUSE) == (0 if refused else 1)
    if refused:
        await washer.now("Finished")
        assert await washer.now("Run", PAUSE) == 1
    assert state_of(hass, "button.washer_pause_programme") != "unavailable"

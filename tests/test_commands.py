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

"""Telling an appliance to do something, and what goes over the wire."""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.homeconnect.capability import OPTION, Feature
from custom_components.homeconnect.errors import HomeConnectError, HomeConnectRefused

from .common import API, fixture, serve, set_up, state_of

HAID = "BOSCH-WAV28MH0GB-1234567890AB"
AT = f"{API}/homeappliances/{HAID}"


@pytest.fixture
async def washer(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> AiohttpClientMocker:
    await set_up(hass, aioclient_mock, "washer")
    aioclient_mock.clear_requests()
    return aioclient_mock


def sent(mock: AiohttpClientMocker) -> tuple[str, str, dict[str, Any]]:
    """The one call that was made, as its method, its address and its body."""
    method, url, data, _ = mock.mock_calls[-1]
    return method, str(url), data


async def test_a_name_goes_back_as_the_words_it_is(
    hass: HomeAssistant, washer: AiohttpClientMocker
) -> None:
    """A favourite is given a name, not a figure between two ends."""
    washer.put(f"{AT}/settings/BSH.Common.Setting.Favorite.001.Name", status=204)
    await hass.services.async_call(
        "text",
        "set_value",
        {"entity_id": "text.washer_favourite_1_name", "value": "Sunday wash"},
        blocking=True,
    )
    method, url, body = sent(washer)
    assert method == "PUT"
    assert url.endswith("/settings/BSH.Common.Setting.Favorite.001.Name")
    assert body == {
        "data": {"key": "BSH.Common.Setting.Favorite.001.Name", "value": "Sunday wash"}
    }
    assert state_of(hass, "text.washer_favourite_1_name") == "Sunday wash"


async def test_a_switch_sends_true_and_false(
    hass: HomeAssistant, washer: AiohttpClientMocker
) -> None:
    washer.put(f"{AT}/settings/BSH.Common.Setting.ChildLock", status=204)
    await hass.services.async_call(
        "switch",
        "turn_on",
        {"entity_id": "switch.washer_child_lock"},
        blocking=True,
    )
    method, url, body = sent(washer)
    assert method == "PUT"
    assert url.endswith("/settings/BSH.Common.Setting.ChildLock")
    assert body == {"data": {"key": "BSH.Common.Setting.ChildLock", "value": True}}
    assert state_of(hass, "switch.washer_child_lock") == "on"


async def test_a_switch_over_a_choice_sends_the_appliance_its_own_word(
    hass: HomeAssistant, washer: AiohttpClientMocker
) -> None:
    """The power setting has no true and false, only on and off."""
    washer.put(f"{AT}/settings/BSH.Common.Setting.PowerState", status=204)
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": "switch.washer_power_state"}, blocking=True
    )
    _, _, body = sent(washer)
    assert body["data"]["value"] == "BSH.Common.EnumType.PowerState.Off"


async def test_a_number_sends_a_whole_figure_as_a_whole_one(
    hass: HomeAssistant, washer: AiohttpClientMocker
) -> None:
    washer.put(f"{AT}/settings/LaundryCare.Washer.Setting.IDos1BaseLevel", status=204)
    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": "number.washer_i_dos_1_base_level", "value": 300},
        blocking=True,
    )
    _, _, body = sent(washer)
    assert body["data"]["value"] == 300
    assert not isinstance(body["data"]["value"], float)


async def test_an_option_goes_to_the_programme_that_is_set(
    hass: HomeAssistant, washer: AiohttpClientMocker
) -> None:
    """Nothing is running, so it is the selected programme that is adjusted."""
    key = "LaundryCare.Washer.Option.SpinSpeed"
    washer.put(f"{AT}/programs/selected/options/{key}", status=204)
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": "select.washer_spin_speed", "option": "800 rpm"},
        blocking=True,
    )
    _, url, body = sent(washer)
    assert url.endswith(f"/programs/selected/options/{key}")
    assert body["data"]["value"] == "LaundryCare.Washer.EnumType.SpinSpeed.RPM800"
    assert state_of(hass, "select.washer_spin_speed") == "800 rpm"


async def test_an_option_that_only_goes_in_at_the_start_is_held_back(
    hass: HomeAssistant, washer: AiohttpClientMocker
) -> None:
    """The cloud takes a delayed start, answers as though it worked, and
    ignores it. So it is kept here until there is a start to send it with."""
    await hass.services.async_call(
        "time",
        "set_value",
        {"entity_id": "time.washer_start_in_relative", "time": "01:00:00"},
        blocking=True,
    )
    assert washer.mock_calls == []
    assert state_of(hass, "time.washer_start_in_relative") == "01:00:00"


COTTON = "LaundryCare.Washer.Program.Cotton"
EASY = "LaundryCare.Washer.Program.EasyCare"
TEMPERATURE = "LaundryCare.Washer.Option.Temperature"
SPIN = "LaundryCare.Washer.Option.SpinSpeed"
WARM = "LaundryCare.Washer.EnumType.Temperature.GC60"
FAST = "LaundryCare.Washer.EnumType.SpinSpeed.RPM1200"
FINISH = "BSH.Common.Option.FinishInRelative"
DELAY = "BSH.Common.Option.StartInRelative"


def set_to(
    mock: AiohttpClientMocker,
    held: dict[str, Any],
    takes: dict[str, Any],
    program: str = COTTON,
) -> None:
    """The programme set to these, and taking those as things stand."""
    mock.get(
        f"{AT}/programs/selected",
        json={
            "data": {
                "key": program,
                "options": [{"key": key, "value": one} for key, one in held.items()],
            }
        },
    )
    mock.get(
        f"{AT}/programs/available/{program}",
        json={
            "data": {
                "key": program,
                "options": [
                    {"key": key, "constraints": limits} for key, limits in takes.items()
                ],
            }
        },
    )


async def start(hass: HomeAssistant) -> None:
    await hass.services.async_call(
        "button", "press", {"entity_id": "button.washer_start_programme"}, blocking=True
    )


async def test_a_start_names_what_the_programme_is_set_to(
    hass: HomeAssistant, washer: AiohttpClientMocker
) -> None:
    """One left out runs at the programme's default, whatever it was set to.
    One the programme does not take now has the whole start refused."""
    set_to(
        washer,
        {
            TEMPERATURE: WARM,
            SPIN: FAST,
            "LaundryCare.Washer.Option.Prewash": False,
            "BSH.Common.Option.RemainingProgramTime": 7200,
            "LaundryCare.Washer.Option.Stains": None,
            FINISH: 10800,
        },
        {
            TEMPERATURE: {"access": "readWrite"},
            SPIN: {},
            "BSH.Common.Option.RemainingProgramTime": {"access": "read"},
            "LaundryCare.Washer.Option.Stains": {},
            FINISH: {"execution": "startonly"},
        },
    )
    washer.put(f"{AT}/programs/active", status=204)
    await start(hass)
    method, url, body = sent(washer)
    assert (method, url) == ("PUT", f"{AT}/programs/active")
    assert body["data"] == {
        "key": COTTON,
        "options": [{"key": TEMPERATURE, "value": WARM}, {"key": SPIN, "value": FAST}],
    }
    assert len(washer.mock_calls) == 3


def refused(key: str) -> dict[str, Any]:
    return {"error": {"key": f"SDK.Error.{key}", "description": "no"}}


async def test_a_programme_the_cloud_describes_nothing_of_is_started_all_the_same(
    hass: HomeAssistant, washer: AiohttpClientMocker
) -> None:
    """As a favourite is. Whether it can be started is for the start to say."""
    washer.get(
        f"{AT}/programs/available/{COTTON}",
        status=409,
        json=refused("UnsupportedProgram"),
    )
    set_to(washer, {TEMPERATURE: WARM}, {})
    washer.put(f"{AT}/programs/active", status=204)
    await start(hass)
    _, _, body = sent(washer)
    assert body["data"] == {"key": COTTON, "options": []}


@pytest.mark.parametrize(
    ("asked", "status", "answer"),
    [
        ("selected", 500, {}),
        ("selected", 404, refused("NoProgramSelected")),
        ("selected", 409, refused("HomeAppliance.Connection.Initialization.Timeout")),
        ("selected", 200, {"data": {"key": f"{COTTON}Eco", "options": []}}),
        (f"available/{COTTON}", 500, {}),
        (f"available/{COTTON}", 409, refused("ProgramNotAvailable")),
        (f"available/{COTTON}", 404, {}),
        (f"available/{COTTON}", 200, {"data": {"key": COTTON, "options": {}}}),
    ],
)
async def test_nothing_is_started_where_what_it_is_set_to_is_not_known(
    hass: HomeAssistant,
    washer: AiohttpClientMocker,
    asked: str,
    status: int,
    answer: dict[str, Any],
) -> None:
    """It would run at the defaults and look as though all went well."""
    washer.get(f"{AT}/programs/{asked}", status=status, json=answer)
    set_to(washer, {TEMPERATURE: WARM}, {TEMPERATURE: {}})
    washer.put(f"{AT}/programs/active", status=204)
    with pytest.raises(HomeAssistantError):
        await start(hass)
    assert "PUT" not in [call[0] for call in washer.mock_calls]
    if status in (404, 409):
        # Refused, so what is on show is out of date.
        made = hass.config_entries.async_entries("homeconnect")[0]
        assert HAID in made.runtime_data.coordinator._settling


async def delay(hass: HomeAssistant, by: str = "01:00:00") -> None:
    await hass.services.async_call(
        "time",
        "set_value",
        {"entity_id": "time.washer_start_in_relative", "time": by},
        blocking=True,
    )


async def test_starting_carries_what_was_held_back(
    hass: HomeAssistant, washer: AiohttpClientMocker
) -> None:
    set_to(washer, {TEMPERATURE: WARM}, {TEMPERATURE: {}, DELAY: {}})
    await delay(hass)
    washer.put(f"{AT}/programs/active", status=204)
    await start(hass)
    method, url, body = sent(washer)
    assert method == "PUT"
    assert url.endswith("/programs/active")
    assert body["data"]["key"] == COTTON
    assert body["data"]["options"] == [
        {"key": TEMPERATURE, "value": WARM},
        {"key": DELAY, "value": 3600},
    ]
    assert state_of(hass, "time.washer_start_in_relative") != "01:00:00"


def puts(mock: AiohttpClientMocker) -> list[Any]:
    return [call[2]["data"]["options"] for call in mock.mock_calls if call[0] == "PUT"]


@pytest.mark.parametrize("takes", [{}, {DELAY: {"access": "read"}}, None])
async def test_a_delay_the_programme_does_not_take_is_not_left_out_unsaid(
    hass: HomeAssistant, washer: AiohttpClientMocker, takes: dict[str, Any] | None
) -> None:
    """Sent along, it is reported to get the whole start refused, and so the
    next. The start after goes without."""
    if takes is None:
        washer.get(
            f"{AT}/programs/available/{COTTON}",
            status=409,
            json=refused("UnsupportedProgram"),
        )
    set_to(washer, {}, takes or {})
    washer.put(f"{AT}/programs/active", status=204)
    await delay(hass)
    assert state_of(hass, "time.washer_start_in_relative") == "01:00:00"
    with pytest.raises(HomeAssistantError, match="Start in relative is not offered"):
        await start(hass)
    assert puts(washer) == []
    assert state_of(hass, "time.washer_start_in_relative") != "01:00:00"

    await start(hass)
    assert puts(washer) == [[]]


async def test_a_delay_does_not_block_the_programme_chosen_after_it(
    hass: HomeAssistant, washer: AiohttpClientMocker
) -> None:
    """Its clock is not there to change it while that programme is set."""
    await delay(hass)
    set_to(washer, {TEMPERATURE: WARM}, {TEMPERATURE: {}}, EASY)
    washer.put(f"{AT}/programs/selected", status=204)
    washer.put(f"{AT}/programs/active", status=204)
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": "select.washer_programme", "option": "Easy care"},
        blocking=True,
    )
    assert state_of(hass, "time.washer_start_in_relative") == "unavailable"
    washer.mock_calls.clear()
    with pytest.raises(HomeAssistantError, match="Start in relative is not offered"):
        await start(hass)
    assert puts(washer) == []
    await start(hass)
    assert puts(washer) == [[{"key": TEMPERATURE, "value": WARM}]]


async def test_a_delay_set_back_to_none_is_nothing_to_fail_over(
    hass: HomeAssistant, washer: AiohttpClientMocker
) -> None:
    set_to(washer, {}, {})
    washer.put(f"{AT}/programs/active", status=204)
    await delay(hass)
    await delay(hass, "00:00:00")
    await start(hass)
    assert puts(washer) == [[]]


async def test_a_delay_is_kept_where_what_the_programme_takes_is_not_known(
    hass: HomeAssistant, washer: AiohttpClientMocker
) -> None:
    washer.get(f"{AT}/programs/available/{COTTON}", status=500, json={})
    set_to(washer, {}, {})
    await delay(hass)
    with pytest.raises(HomeAssistantError):
        await start(hass)
    assert state_of(hass, "time.washer_start_in_relative") == "01:00:00"


async def test_a_delay_changed_while_a_start_is_prepared_goes_along(
    hass: HomeAssistant, washer: AiohttpClientMocker
) -> None:
    set_to(washer, {}, {DELAY: {}})
    washer.put(f"{AT}/programs/active", status=204)
    await delay(hass)
    made = hass.config_entries.async_entries("homeconnect")[0]
    coordinator = made.runtime_data.coordinator
    asking = coordinator.api.program_options

    async def changing(haid: str, program: str) -> Any:
        await coordinator.apply_option(haid, DELAY, 7200)
        return await asking(haid, program)

    with patch.object(coordinator.api, "program_options", changing):
        await start(hass)
    assert puts(washer) == [[{"key": DELAY, "value": 7200}]]


@pytest.mark.parametrize("to", [COTTON, EASY])
async def test_what_is_changed_while_a_start_is_prepared_counts(
    hass: HomeAssistant, washer: AiohttpClientMocker, to: str
) -> None:
    """Another temperature goes along. Another programme is not the one that
    was asked for, and what is held back is left for it."""
    set_to(washer, {TEMPERATURE: WARM}, {TEMPERATURE: {}})
    washer.put(f"{AT}/programs/active", status=204)
    await delay(hass)
    made = hass.config_entries.async_entries("homeconnect")[0]
    coordinator = made.runtime_data.coordinator
    asking = coordinator.api.program_options
    cold = "LaundryCare.Washer.EnumType.Temperature.Cold"

    async def changing(haid: str, program: str) -> Any:
        answer = await asking(haid, program)
        washer.clear_requests()
        set_to(washer, {TEMPERATURE: cold}, {TEMPERATURE: {}}, to)
        washer.put(f"{AT}/programs/active", status=204)
        return [*answer, {"key": DELAY}] if to == COTTON else answer

    with patch.object(coordinator.api, "program_options", changing):
        if to == COTTON:
            await start(hass)
            assert puts(washer)[0][0] == {"key": TEMPERATURE, "value": cold}
        else:
            with pytest.raises(HomeAssistantError, match="does not say"):
                await start(hass)
            assert puts(washer) == []
            assert coordinator.data[HAID].pending == {DELAY: 3600}


async def test_a_delay_set_while_a_start_is_on_its_way_is_for_the_next(
    hass: HomeAssistant, washer: AiohttpClientMocker
) -> None:
    set_to(washer, {}, {DELAY: {}})
    washer.put(f"{AT}/programs/active", status=204)
    await delay(hass)
    made = hass.config_entries.async_entries("homeconnect")[0]
    coordinator = made.runtime_data.coordinator
    putting = coordinator.api.set_program

    async def changing(*asked: Any) -> None:
        await coordinator.apply_option(asked[0], DELAY, 7200)
        await putting(*asked)

    with patch.object(coordinator.api, "set_program", changing):
        await start(hass)
    assert state_of(hass, "time.washer_start_in_relative") == "02:00:00"
    await start(hass)
    sent_along = [[{"key": DELAY, "value": value}] for value in (3600, 7200)]
    assert puts(washer) == sent_along
    # And neither is sent a second time.
    await start(hass)
    assert puts(washer) == [*sent_along, []]


@pytest.mark.parametrize("taken", [True, False])
async def test_a_start_that_outlives_a_reload_shows_its_delay_as_gone(
    hass: HomeAssistant, washer: AiohttpClientMocker, taken: bool
) -> None:
    """Sent or dropped. The clock is another entity by then, and what is held
    is the same."""
    set_to(washer, {}, {DELAY: {}} if taken else {})
    washer.put(f"{AT}/programs/active", status=204)
    await delay(hass)
    made = hass.config_entries.async_entries("homeconnect")[0]
    old = made.runtime_data.coordinator
    # The last thing asked before the delay is sent, or found not to be taken.
    step = "set_program" if taken else "program"
    asking = getattr(old.api, step)
    serve(washer, [fixture("washer")])

    async def reloading(*asked: Any) -> Any:
        with patch("custom_components.homeconnect.HomeConnectStream.start"):
            await hass.config_entries.async_reload(made.entry_id)
        assert state_of(hass, "time.washer_start_in_relative") == "01:00:00"
        return await asking(*asked)

    with (
        patch.object(old.api, step, reloading),
        contextlib.nullcontext() if taken else pytest.raises(HomeConnectError),
    ):
        await old.start_program(HAID)
    assert made.runtime_data.coordinator is not old
    assert puts(washer) == ([[{"key": DELAY, "value": 3600}]] if taken else [])
    assert made.runtime_data.coordinator.data[HAID].pending == {}
    assert state_of(hass, "time.washer_start_in_relative") != "01:00:00"


@pytest.mark.parametrize("directly", [True, False])
@pytest.mark.parametrize("taken", [True, False])
async def test_a_held_delay_changed_while_a_programme_runs_is_sent_to_it(
    hass: HomeAssistant, washer: AiohttpClientMocker, directly: bool, taken: bool
) -> None:
    """Started at the machine, say, and it can still be told. What was held
    is out of date then, unless the appliance refuses."""
    made = hass.config_entries.async_entries("homeconnect")[0]
    coordinator = made.runtime_data.coordinator
    appliance = coordinator.data[HAID]
    await delay(hass)
    appliance.active = COTTON
    appliance.model.options[COTTON] = {
        DELAY: Feature(DELAY, OPTION, access="readWrite")
    }
    asking = AsyncMock(side_effect=None if taken else HomeConnectRefused("no"))
    local = SimpleNamespace(write=asking) if directly else None
    with (
        patch.object(coordinator, "_local_for", lambda _haid: local),
        patch.object(coordinator.api, "set_option", asking),
        contextlib.nullcontext() if taken else pytest.raises(HomeAssistantError),
    ):
        await delay(hass, "02:00:00")
    assert asking.await_args is not None
    assert asking.await_args.args[-2:] == (DELAY, 7200)
    assert appliance.pending == ({} if taken else {DELAY: 3600})
    shown = "02:00:00" if taken else "01:00:00"
    assert state_of(hass, "time.washer_start_in_relative") == shown


@pytest.mark.parametrize("takes", [{}, {DELAY: {}}])
async def test_pressed_twice_neither_start_goes_without_the_delay(
    hass: HomeAssistant, washer: AiohttpClientMocker, takes: dict[str, Any]
) -> None:
    """The first lets go of it while the second is still being asked about."""
    set_to(washer, {}, takes)
    washer.put(f"{AT}/programs/active", status=204)
    await delay(hass)
    made = hass.config_entries.async_entries("homeconnect")[0]
    coordinator = made.runtime_data.coordinator
    asking = coordinator.api.program_options
    both_asked, first_done = asyncio.Event(), asyncio.Event()
    asked = 0

    async def answering_one_by_one(haid: str, program: str) -> Any:
        nonlocal asked
        asked += 1
        if asked == 1:
            await both_asked.wait()
        else:
            both_asked.set()
            await first_done.wait()
        return await asking(haid, program)

    with patch.object(coordinator.api, "program_options", answering_one_by_one):
        first, second = (hass.async_create_task(start(hass)) for _ in range(2))
        await asyncio.wait([first])
        first_done.set()
        answers = await asyncio.gather(first, second, return_exceptions=True)
    assert asked == 2
    if takes:
        assert puts(washer) == [[{"key": DELAY, "value": 3600}]] * 2
    else:
        assert all(isinstance(one, HomeAssistantError) for one in answers)
        assert puts(washer) == []


async def test_choosing_a_programme_puts_it_in_the_selected_slot(
    hass: HomeAssistant, washer: AiohttpClientMocker
) -> None:
    washer.put(f"{AT}/programs/selected", status=204)
    washer.get(
        f"{AT}/programs/available/{EASY}",
        json={"data": {"key": EASY, "options": []}},
    )
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": "select.washer_programme", "option": "Easy care"},
        blocking=True,
    )
    method, url, body = (
        washer.mock_calls[0][0],
        str(washer.mock_calls[0][1]),
        washer.mock_calls[0][2],
    )
    assert method == "PUT"
    assert url.endswith("/programs/selected")
    assert body["data"]["key"] == EASY


async def test_a_command_is_a_flag_that_only_goes_true(
    hass: HomeAssistant, washer: AiohttpClientMocker
) -> None:
    key = "BSH.Common.Command.PauseProgram"
    washer.put(f"{AT}/commands/{key}", status=204)
    # It is only offered while something is running, so ask the entity
    # directly rather than working the appliance up to that state.
    await (
        hass.data["entity_components"]["button"]
        .get_entity("button.washer_pause_programme")
        .async_press()
    )
    _, url, body = sent(washer)
    assert url.endswith(f"/commands/{key}")
    assert body == {"data": {"key": key, "value": True}}


async def test_a_refusal_is_passed_on_word_for_word(
    hass: HomeAssistant, washer: AiohttpClientMocker
) -> None:
    """The reason is the only thing that says what to go and do about it."""
    washer.put(
        f"{AT}/settings/BSH.Common.Setting.ChildLock",
        status=409,
        json={
            "error": {
                "key": "SDK.Error.WrongOperationState",
                "description": "The door is open",
            }
        },
    )
    with pytest.raises(HomeAssistantError, match="The door is open"):
        await hass.services.async_call(
            "switch",
            "turn_on",
            {"entity_id": "switch.washer_child_lock"},
            blocking=True,
        )

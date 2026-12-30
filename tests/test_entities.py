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

"""What an appliance turns into, end to end.

Everything the cloud answers comes out of the fixture, so what these check is
the reading of it rather than the writing of the fixture.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from .common import device_for, entry, fixture, serve, set_up, state_of

WASHER = "sensor.washer_operation_state"


@pytest.fixture
async def washer(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> MockConfigEntry:
    return await set_up(hass, aioclient_mock, "washer")


async def test_cloud_mode_without_the_stream_asks_often(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    """Reached through the cloud, the poll is what carries the changes until
    the stream is up, so it is the fast one."""
    from custom_components.homeconnect.coordinator import SCAN_INTERVAL

    assert washer.runtime_data.coordinator.update_interval == SCAN_INTERVAL


async def test_the_appliance_becomes_a_device(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    device = device_for(hass, washer, "BOSCH-WAV28MH0GB-1234567890AB")
    assert device is not None
    assert device.name == "Washer"
    assert device.manufacturer == "Bosch"
    assert device.model == "WAV28MH0GB"
    assert device.model_id == "WAV28MH0GB/01"
    # Taken from the listing, which gives it outright, rather than read out
    # of the identifier, which not every appliance writes it into.
    assert device.serial_number == "1234567890AB"


async def test_a_status_becomes_a_reading(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    state = hass.states.get(WASHER)
    assert state is not None
    # What the cloud calls it, with the appliance's own word for it beside.
    assert state.state == "Ready"
    assert state.attributes["value"] == "BSH.Common.EnumType.OperationState.Ready"


async def test_a_tally_is_a_figure_that_keeps_a_statistic(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    state = hass.states.get("sensor.washer_programme_all_count_started")
    assert state is not None
    # A count carries no unit, but it is still a number and one that only
    # climbs, so it is kept as a figure with a running statistic rather than
    # written out as a word.
    assert state.state == "42"
    assert state.attributes["state_class"] == "total_increasing"


async def test_the_delayed_start_is_a_clock_not_a_number(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    """The delay before a programme starts is offered on a clock, and not also
    as the seconds number it would otherwise have been."""
    assert hass.states.get("time.washer_start_in_relative") is not None
    assert hass.states.get("number.washer_start_in_relative") is None


async def test_a_leftover_delayed_start_number_is_taken_out(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    """An appliance set up when the delay was a number keeps that number in the
    registry; it is taken out so it does not sit unavailable beside the clock,
    also where no programme describes the delay just now."""
    from custom_components.homeconnect import _forget_what_moved
    from custom_components.homeconnect.const import DOMAIN

    haid = "BOSCH-WAV28MH0GB-1234567890AB"
    registry = er.async_get(hass)
    made = registry.async_get_or_create(
        "number",
        DOMAIN,
        f"{haid}-BSH.Common.Option.StartInRelative",
        config_entry=washer,
    )
    assert registry.async_get(made.entity_id) is not None
    coordinator = washer.runtime_data.coordinator
    coordinator.data[haid].model.options.clear()
    coordinator.data[haid].options.clear()
    _forget_what_moved(hass, washer, coordinator)
    assert registry.async_get(made.entity_id) is None


async def test_a_programme_machine_gets_a_programme_event(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    """The thing to trigger on is there before the first programme ends."""
    state = hass.states.get("event.washer_programme")
    assert state is not None
    assert set(state.attributes["event_types"]) == {
        "finished",
        "aborted",
        "preheat_finished",
        "alarm_clock_elapsed",
    }


async def test_an_appliance_that_runs_nothing_gets_no_programme_event(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    await set_up(hass, aioclient_mock, "oven")
    assert hass.states.get("event.oven_programme") is None


async def test_a_status_holding_a_flag_becomes_a_binary_sensor(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    assert state_of(hass, "binary_sensor.washer_remote_control_active") == "on"
    assert state_of(hass, "binary_sensor.washer_local_control_active") == "off"


async def test_the_door_is_a_door(hass: HomeAssistant, washer: MockConfigEntry) -> None:
    state = hass.states.get("binary_sensor.washer_door_state")
    assert state is not None
    assert state.state == "off"
    assert state.attributes["device_class"] == "door"


# What a fridge says its doors in, one key for each compartment, as the PR #8
# fridge does. The older fridge list writes Close rather than Closed.
FRIDGE_DOORS = [
    {
        "key": "Refrigeration.Common.Status.Door.Freezer",
        "value": "Refrigeration.Common.EnumType.Door.States.Open",
    },
    {
        "key": "Refrigeration.Common.Status.Door.Refrigerator",
        "value": "Refrigeration.Common.EnumType.Door.States.Closed",
    },
    {
        "key": "Refrigeration.FridgeFreezer.Status.DoorChiller",
        "value": "Refrigeration.FridgeFreezer.EnumType.DoorState.Close",
    },
]


async def _with_fridge_doors(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, made: MockConfigEntry
) -> None:
    one = fixture("washer")
    one["status"] = one["status"] + FRIDGE_DOORS
    serve(aioclient_mock, [one])
    with patch("custom_components.homeconnect.HomeConnectStream.start"):
        await hass.config_entries.async_setup(made.entry_id)
        await hass.async_block_till_done()


async def test_each_fridge_door_is_a_door(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A door for each compartment, known by the list its value is in, and
    not also a plain sensor."""
    await _with_fridge_doors(hass, aioclient_mock, entry(hass))
    for name, shown in (
        ("door_freezer", "on"),
        ("door_refrigerator", "off"),
        ("door_chiller", "off"),
    ):
        state = hass.states.get(f"binary_sensor.washer_{name}")
        assert state is not None, name
        assert state.state == shown
        assert state.attributes["device_class"] == "door"
        assert hass.states.get(f"sensor.washer_{name}") is None
    # The common door is still the one it was.
    assert state_of(hass, "binary_sensor.washer_door_state") == "off"


async def test_a_fridge_door_left_as_a_sensor_is_taken_out(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A fridge set up when its compartment doors were plain sensors keeps
    them in the registry; the door sensor takes the old one out."""
    from custom_components.homeconnect.const import DOMAIN

    made = entry(hass)
    registry = er.async_get(hass)
    left = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "BOSCH-WAV28MH0GB-1234567890AB-Refrigeration.Common.Status.Door.Freezer",
        config_entry=made,
        suggested_object_id="washer_door_freezer",
    )
    # What Home Assistant shows for it at startup, until something claims it.
    left.write_unavailable_state(hass)
    assert hass.states.get(left.entity_id) is not None
    await _with_fridge_doors(hass, aioclient_mock, made)
    assert registry.async_get(left.entity_id) is None
    assert hass.states.get(left.entity_id) is None
    assert state_of(hass, "binary_sensor.washer_door_freezer") == "on"


async def test_a_fridge_door_said_late_is_still_a_door(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    """A door may first be said after setup, as it often is when reached
    locally. It still becomes a door, and the sensor it used to be still
    goes."""
    from custom_components.homeconnect.const import DOMAIN
    from custom_components.homeconnect.events import Event

    haid = "BOSCH-WAV28MH0GB-1234567890AB"
    registry = er.async_get(hass)
    left = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{haid}-Refrigeration.Common.Status.Door.Freezer",
        config_entry=washer,
        suggested_object_id="washer_door_freezer",
    )
    left.write_unavailable_state(hass)
    assert hass.states.get(left.entity_id) is not None
    washer.runtime_data.coordinator.apply(
        Event("STATUS", haid, {"items": [FRIDGE_DOORS[0]]})
    )
    await hass.async_block_till_done()
    assert state_of(hass, "binary_sensor.washer_door_freezer") == "on"
    assert registry.async_get(left.entity_id) is None
    assert hass.states.get(left.entity_id) is None


# A door value its list does not name, as a local appliance hands one on.
UNNAMED_DOOR = {"key": "Refrigeration.Common.Status.Door.Freezer", "value": 7}


async def test_a_door_saying_something_unnamed_stays_a_door(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    """A door that goes on to hold a value outside its list is still the
    door, and is not also made into a plain sensor."""
    from custom_components.homeconnect.events import Event

    haid = "BOSCH-WAV28MH0GB-1234567890AB"
    coordinator = washer.runtime_data.coordinator
    coordinator.apply(Event("STATUS", haid, {"items": [FRIDGE_DOORS[0]]}))
    await hass.async_block_till_done()
    coordinator.apply(Event("STATUS", haid, {"items": [UNNAMED_DOOR]}))
    await hass.async_block_till_done()
    assert state_of(hass, "binary_sensor.washer_door_freezer") == "unknown"
    assert hass.states.get("sensor.washer_door_freezer") is None
    assert er.async_get(hass).async_get("sensor.washer_door_freezer") is None


async def test_a_door_is_still_a_door_after_a_restart(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Set up again while the door holds a value outside its list, it is
    the door it was rather than a plain sensor."""
    made = entry(hass)
    await _with_fridge_doors(hass, aioclient_mock, made)
    assert state_of(hass, "binary_sensor.washer_door_freezer") == "on"
    await hass.config_entries.async_unload(made.entry_id)
    await hass.async_block_till_done()

    aioclient_mock.clear_requests()
    one = fixture("washer")
    one["status"] = one["status"] + [UNNAMED_DOOR]
    serve(aioclient_mock, [one])
    with patch("custom_components.homeconnect.HomeConnectStream.start"):
        await hass.config_entries.async_setup(made.entry_id)
        await hass.async_block_till_done()
    assert state_of(hass, "binary_sensor.washer_door_freezer") == "unknown"
    assert hass.states.get("sensor.washer_door_freezer") is None
    assert er.async_get(hass).async_get("sensor.washer_door_freezer") is None


async def test_being_reachable_is_its_own_reading(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    state = hass.states.get("binary_sensor.washer_connection")
    assert state is not None
    assert state.state == "on"


async def test_a_settable_flag_becomes_a_switch(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    state = hass.states.get("switch.washer_child_lock")
    assert state is not None
    assert state.state == "off"


async def test_a_choice_between_on_and_off_becomes_a_switch(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    """The power setting offers two values and one of them is on."""
    state = hass.states.get("switch.washer_power_state")
    assert state is not None
    assert state.state == "on"


async def test_a_bounded_figure_becomes_a_number(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    state = hass.states.get("number.washer_i_dos_1_base_level")
    assert state is not None
    assert state.state == "200.0"
    assert state.attributes["min"] == 0
    assert state.attributes["max"] == 500
    assert state.attributes["step"] == 10


async def test_the_programme_is_a_choice_of_what_is_on_offer(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    state = hass.states.get("select.washer_programme")
    assert state is not None
    assert state.state == "Cottons"
    assert sorted(state.attributes["options"]) == ["Cottons", "Easy care"]


async def test_an_option_of_the_programme_becomes_a_choice(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    """The words are the appliance's own, which is where 40 °C comes from."""
    state = hass.states.get("select.washer_spin_speed")
    assert state is not None
    assert state.state == "1200 rpm"
    assert sorted(state.attributes["options"]) == ["1200 rpm", "800 rpm"]


async def test_an_option_counted_in_seconds_is_a_length_of_time(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    state = hass.states.get("sensor.washer_remaining_programme_time")
    assert state is not None
    assert state.state == "7200"
    assert state.attributes["device_class"] == "duration"
    assert state.attributes["unit_of_measurement"] == "s"


async def test_the_commands_the_appliance_offers_become_buttons(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    assert hass.states.get("button.washer_pause_programme") is not None
    assert hass.states.get("button.washer_resume_programme") is not None


async def test_a_dangerous_command_is_built_but_left_switched_off(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    """A factory reset is a press nobody should trip over, so the button is
    there for whoever wants it but not switched on out of the box."""
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    found = registry.async_get("button.washer_apply_factory_reset")
    assert found is not None
    assert found.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    # So it has no state to press.
    assert hass.states.get("button.washer_apply_factory_reset") is None
    # An ordinary command is still there and usable.
    assert hass.states.get("button.washer_pause_programme") is not None


def test_switching_the_wifi_off_is_a_dangerous_command() -> None:
    """It takes the appliance off the network that the cloud and the local
    connection both need. The reading of the signal is not a command and
    stays as it was."""
    from custom_components.homeconnect.button import sensitive_command

    assert sensitive_command("BSH.Common.Command.DeactivateWiFi")
    assert not sensitive_command("BSH.Common.Status.WiFiSignalStrength")


async def test_starting_is_offered_and_stopping_is_not(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    """A programme is selected and nothing is running, so one of the two."""
    start = hass.states.get("button.washer_start_programme")
    stop = hass.states.get("button.washer_stop_programme")
    assert start is not None and start.state != "unavailable"
    assert stop is not None and stop.state == "unavailable"


async def test_stopping_through_the_cloud_needs_no_abort_command(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    """The cloud stops a programme by emptying the slot, so whether the abort
    command is on offer says nothing about it."""
    coordinator = washer.runtime_data.coordinator
    appliance = next(iter(coordinator.data.values()))
    appliance.model.commands = ()
    appliance.active = "LaundryCare.Washer.Program.Cotton"
    coordinator.async_set_updated_data(coordinator.data)
    await hass.async_block_till_done()
    assert state_of(hass, "button.washer_stop_programme") != "unavailable"


async def test_pausing_is_not_offered_while_nothing_is_running(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    assert state_of(hass, "button.washer_pause_programme") == "unavailable"


async def test_an_event_becomes_something_that_is_happening_or_not(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    state = hass.states.get("binary_sensor.washer_i_dos_1_fill_level_poor")
    assert state is not None
    assert state.state == "off"


async def test_a_reading_that_is_a_list_says_how_many_rather_than_what(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    """Written out, a list of error codes is unreadable, and a long one is
    past the longest state Home Assistant will hold, which loses the entity
    at the moment it finally has something to say."""
    state = hass.states.get("sensor.washer_error_codes_list")
    assert state is not None
    # The codes are counted, not the two members of the object they came in.
    assert state.state == "3"
    assert state.attributes["value"] == {
        "length": 3,
        "list": ["E:01", "E:02", "E:03"],
    }


async def test_something_holding_words_becomes_a_text_box(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    """A favourite is given a name, and a name is not a figure between two
    ends. What the appliance says about one is how long it may be."""
    state = hass.states.get("text.washer_favourite_1_name")
    assert state is not None
    assert state.state == "Quick wash"
    assert state.attributes["min"] == 0
    assert state.attributes["max"] == 30
    # And it is not also offered as a figure.
    assert hass.states.get("number.washer_favourite_1_name") is None


async def test_which_way_the_appliance_is_reached_is_a_reading(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    """Which way it would be reached, told apart from whether it is
    answering, which is the connection beside it."""
    state = hass.states.get("sensor.washer_transport")
    assert state is not None
    assert state.state == "cloud"
    registry = er.async_get(hass)
    found = registry.async_get("sensor.washer_transport")
    assert found is not None
    assert found.entity_category is EntityCategory.DIAGNOSTIC


async def test_what_says_how_it_is_reached_is_kept_out_of_the_way(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    registry = er.async_get(hass)
    remote = registry.async_get("binary_sensor.washer_remote_control_active")
    assert remote is not None
    assert remote.entity_category is EntityCategory.DIAGNOSTIC


async def test_a_measured_setting_is_a_control_and_an_unmeasured_one_is_not(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    """A dose in millilitres is a control; a volume with no unit is a setting."""
    registry = er.async_get(hass)
    dose = registry.async_get("number.washer_i_dos_1_base_level")
    volume = registry.async_get("number.washer_sound_volume")
    assert dose is not None and dose.entity_category is None
    assert volume is not None and volume.entity_category is EntityCategory.CONFIG


async def test_switching_an_appliance_on_is_never_filed_as_configuration(
    hass: HomeAssistant, washer: MockConfigEntry
) -> None:
    registry = er.async_get(hass)
    power = registry.async_get("switch.washer_power_state")
    assert power is not None
    assert power.entity_category is None


ENERGY = "BSH.Common.Option.EnergyForecast"
REMAINING = "BSH.Common.Option.RemainingProgramTime"


@pytest.fixture
async def undescribed(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> MockConfigEntry:
    """A washer whose programme reports options its description leaves out.

    A dishwasher over the cloud does this with its forecasts and the time
    left: the programme carries them, what it can be adjusted by does not.
    """
    washer = fixture("washer")
    for described in washer["program_options"].values():
        described["options"] = [
            one for one in described["options"] if one["key"] != REMAINING
        ]
    washer["selected"]["options"].append({"key": ENERGY, "value": 60, "unit": "%"})
    washer["selected"]["options"].append(
        {"key": "Dishcare.Dishwasher.Option.Undescribed", "value": True}
    )
    serve(aioclient_mock, [washer])
    made = entry(hass)
    with patch("custom_components.homeconnect.HomeConnectStream.start"):
        await hass.config_entries.async_setup(made.entry_id)
        await hass.async_block_till_done()
    return made


async def test_an_option_no_programme_describes_is_still_a_reading(
    hass: HomeAssistant, undescribed: MockConfigEntry
) -> None:
    energy = hass.states.get("sensor.washer_energy_forecast")
    assert energy is not None
    assert energy.state == "60"
    assert energy.attributes["unit_of_measurement"] == "%"
    left = hass.states.get("sensor.washer_remaining_programme_time")
    assert left is not None
    assert left.state == "7200"
    assert left.attributes["device_class"] == "duration"
    # Not housekeeping: it is what the programme is doing.
    found = er.async_get(hass).async_get("sensor.washer_energy_forecast")
    assert found is not None and found.entity_category is None


async def test_an_undescribed_flag_makes_nothing(
    hass: HomeAssistant, undescribed: MockConfigEntry
) -> None:
    """A flag nothing describes could be a switch or a reading, and which it
    is cannot be told, so it waits for a description."""
    registry = er.async_get(hass)
    assert not [
        one.entity_id
        for one in er.async_entries_for_config_entry(registry, undescribed.entry_id)
        if one.unique_id.endswith("Option.Undescribed")
    ]


async def test_an_undescribed_option_goes_with_the_programme_reporting_it(
    hass: HomeAssistant, undescribed: MockConfigEntry
) -> None:
    coordinator = undescribed.runtime_data.coordinator
    appliance = coordinator.data["BOSCH-WAV28MH0GB-1234567890AB"]
    appliance.options.pop(ENERGY)
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert state_of(hass, "sensor.washer_energy_forecast") == "unavailable"
    # A described option is unaffected by what the programme reports.
    assert state_of(hass, "select.washer_spin_speed") == "1200 rpm"

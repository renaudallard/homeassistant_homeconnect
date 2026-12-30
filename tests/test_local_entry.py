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

"""An account set up to reach its appliances directly.

The account still says which appliances exist and what they are called. Where
their state comes from and where a change is sent is what changes, and the
point of these is that nothing above the coordinator can tell which it was.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.homeconnect import iddf, local
from custom_components.homeconnect.capability import OPTION, Feature
from custom_components.homeconnect.const import CONF_TRANSPORT, DOMAIN, LOCAL
from custom_components.homeconnect.coordinator import HomeConnectCoordinator
from custom_components.homeconnect.errors import (
    HomeConnectAuthError,
    HomeConnectConnectionError,
    HomeConnectError,
    HomeConnectRefused,
)
from custom_components.homeconnect.finder import Finder, Where
from custom_components.homeconnect.http import issue_id
from custom_components.homeconnect.iddf import uids_by_key
from custom_components.homeconnect.store import STORE_VERSION

from .common import described_as, entry, fixture, serve, state_of

HAID = "BOSCH-WAV28MH0GB-1234567890AB"
FIXTURES = Path(__file__).parent / "fixtures"
MAPPING = (FIXTURES / "FeatureMapping.xml").read_bytes()
DESCRIPTION = (FIXTURES / "DeviceDescription.xml").read_bytes()


class Stub:
    """A connection that answers, and remembers what was sent down it.

    It behaves the way a real one does about saying so: nothing is connected
    until the connection reports that it is, which is what the coordinator
    waits for.
    """

    def __init__(self) -> None:
        self.talking = False
        self.written: list[tuple[int, Any]] = []
        self.programmed: list[tuple[int, list[dict[str, Any]], bool]] = []
        self.said_so: Any = None
        # Waited on before a write is answered, and raises where it is refused.
        self.deciding: Any = None

    def start(self, spawn: Any) -> None:
        self.talking = True
        if self.said_so is not None:
            self.said_so(True)

    async def stop(self) -> None:
        pass

    async def write(self, uid: int, value: Any) -> None:
        self.written.append((uid, value))
        if self.deciding is not None:
            await self.deciding()

    async def program(
        self, uid: int, options: list[dict[str, Any]], start: bool
    ) -> None:
        self.programmed.append((uid, options, start))
        if self.deciding is not None:
            await self.deciding()


def _standing_in(link: Stub) -> Any:
    """Put the stub where a real connection would go, wired the same way."""

    def make(control: Any, haid: str, known: Any, where: Any) -> Stub:
        link.said_so = lambda up: control._on_connected(haid, up)
        return link

    return make


@pytest.fixture
async def talking(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    caplog: pytest.LogCaptureFixture,
) -> tuple[MockConfigEntry, Stub]:
    """An entry set up locally, with one appliance answering.

    Everything it says on the way up is captured, since what goes into the
    log on a normal setup is itself worth a test.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.homeconnect")
    serve(aioclient_mock, [fixture("washer")])
    made = entry(hass)
    hass.config_entries.async_update_entry(
        made, data={**made.data, CONF_TRANSPORT: LOCAL}
    )
    link = Stub()
    with (
        patch(
            "custom_components.homeconnect.api.HomeConnectAccount.keys",
            AsyncMock(return_value={HAID: {"key": "AAAA"}}),
        ),
        patch(
            "custom_components.homeconnect.api.HomeConnectAccount.description",
            AsyncMock(return_value=b"a zip"),
        ),
        patch.object(iddf, "unpack", lambda _archive: iddf.parse(MAPPING, DESCRIPTION)),
        patch.object(
            local, "unpack", lambda _archive: iddf.parse(MAPPING, DESCRIPTION)
        ),
        patch.object(Finder, "start", AsyncMock()),
        patch.object(Finder, "stop", AsyncMock()),
        patch.object(Finder, "where", lambda _self, _haid: Where("host", 80)),
        patch.object(local.LocalControl, "_make", _standing_in(link)),
    ):
        await hass.config_entries.async_setup(made.entry_id)
        await hass.async_block_till_done()
    return made, link


async def test_the_identity_is_this_install_with_a_few_of_its_own_bytes(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """Two Home Assistants on one network must not say the same thing to one
    appliance, so the name carries a few bytes of this install's own id."""
    from homeassistant.helpers import instance_id

    made, _ = talking
    control = made.runtime_data.local
    assert control is not None
    expected = f"homeassistant-{(await instance_id.async_get(hass))[-4:]}"
    assert control._identity == expected
    assert control._identity != "homeassistant"


async def test_local_mode_asks_the_account_rarely(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """The live state comes over the appliance's own connection, so the
    account is polled only to catch a pairing or a rename. Asking every
    minute would spend the quota that reaching an appliance directly is meant
    to save."""
    from custom_components.homeconnect.coordinator import SCAN_INTERVAL_STREAMING

    made, _ = talking
    assert made.runtime_data.coordinator.update_interval == SCAN_INTERVAL_STREAMING


async def test_a_cloud_blip_does_not_take_a_local_appliance_away(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """The account poll is only there to catch a pairing or a rename, so its
    failing says nothing about an appliance reached directly. What is held is
    kept rather than every entity being taken away over one refused call."""
    made, _ = talking
    coordinator = made.runtime_data.coordinator
    assert coordinator.data
    with patch.object(
        coordinator.api, "appliances", AsyncMock(side_effect=HomeConnectError("blip"))
    ):
        kept = await coordinator._async_update_data()
    assert kept is coordinator.data


async def test_the_wifi_reading_is_off_by_default_when_reached_directly(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """Reached directly, an appliance reports no signal strength, only zero,
    so the reading is not switched on out of the box."""
    from homeassistant.helpers import entity_registry as er

    made, _ = talking
    # 0x010A is the WiFi signal strength, and zero is all a local one says.
    made.runtime_data.coordinator.apply_locally(HAID, {0x010A: 0})
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    wifi = registry.async_get("sensor.washer_wi_fi_signal_strength")
    assert wifi is not None
    assert wifi.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert hass.states.get("sensor.washer_wi_fi_signal_strength") is None


async def test_the_transport_says_local_when_that_is_how_it_is_reached(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    state = hass.states.get("sensor.washer_transport")
    assert state is not None
    assert state.state == "local"


async def test_a_setting_that_cannot_be_written_is_a_reading(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """A description marks some settings read only. One of those becomes a
    reading rather than a control, and a reading that claims to be
    configuration is one Home Assistant refuses to add at all.
    """
    from homeassistant.const import EntityCategory
    from homeassistant.helpers import entity_registry as er

    made = hass.states.get("sensor.washer_temperature_unit")
    assert made is not None
    entry = er.async_get(hass).async_get("sensor.washer_temperature_unit")
    assert entry is not None
    assert entry.entity_category is EntityCategory.DIAGNOSTIC
    # The writable ones are still configuration, and still controls.
    written = er.async_get(hass).async_get("switch.washer_child_lock")
    assert written is not None
    assert written.entity_category is EntityCategory.CONFIG


async def test_an_appliance_that_is_not_shouting_is_still_reached(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Discovery only hears an appliance that happens to be shouting. One
    heard before and quiet now is reached where it was last heard, which is
    the difference between working after a restart and not."""
    serve(aioclient_mock, [fixture("washer")])
    made = entry(hass)
    hass.config_entries.async_update_entry(
        made, data={**made.data, CONF_TRANSPORT: LOCAL}
    )
    link = Stub()
    with (
        patch(
            "custom_components.homeconnect.api.HomeConnectAccount.keys",
            AsyncMock(return_value={HAID: {"key": "AAAA"}}),
        ),
        patch(
            "custom_components.homeconnect.api.HomeConnectAccount.description",
            AsyncMock(return_value=b"a zip"),
        ),
        patch.object(iddf, "unpack", lambda _archive: iddf.parse(MAPPING, DESCRIPTION)),
        patch.object(
            local, "unpack", lambda _archive: iddf.parse(MAPPING, DESCRIPTION)
        ),
        patch.object(Finder, "start", AsyncMock()),
        patch.object(Finder, "stop", AsyncMock()),
        # Nothing is shouting, which is what discovery hears most of the time.
        patch.object(Finder, "where", lambda _self, _haid: None),
        patch.object(local.LocalControl, "_make", _standing_in(link)),
    ):
        await hass.config_entries.async_setup(made.entry_id)
        await hass.async_block_till_done()
        control = made.runtime_data.local
        assert control is not None
        assert not control.talking(HAID)

        # Once it has been heard of, that address is what is used next time.
        control._known[HAID] = replace(control._known[HAID], where=Where("host", 80))
        control._look_again()
        await hass.async_block_till_done()
        assert control.talking(HAID)


async def test_an_appliance_that_moves_is_followed(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A lease runs out and the appliance comes back on another address. The
    link it had would reconnect to the old one for good, so it is let go of
    and another opened where the appliance is shouting from now."""
    serve(aioclient_mock, [fixture("washer")])
    made = entry(hass)
    hass.config_entries.async_update_entry(
        made, data={**made.data, CONF_TRANSPORT: LOCAL}
    )
    heard = [Where("10.0.0.5", 443)]
    opened: list[Where] = []
    stopped: list[Stub] = []

    class Moving(Stub):
        async def stop(self) -> None:
            stopped.append(self)

    def make(_control: Any, _haid: str, _known: Any, where: Where) -> Stub:
        opened.append(where)
        return Moving()

    with (
        patch(
            "custom_components.homeconnect.api.HomeConnectAccount.keys",
            AsyncMock(return_value={HAID: {"key": "AAAA"}}),
        ),
        patch(
            "custom_components.homeconnect.api.HomeConnectAccount.description",
            AsyncMock(return_value=b"a zip"),
        ),
        patch.object(iddf, "unpack", lambda _archive: iddf.parse(MAPPING, DESCRIPTION)),
        patch.object(
            local, "unpack", lambda _archive: iddf.parse(MAPPING, DESCRIPTION)
        ),
        patch.object(Finder, "start", AsyncMock()),
        patch.object(Finder, "stop", AsyncMock()),
        patch.object(Finder, "where", lambda _self, _haid: heard[-1]),
        patch.object(local.LocalControl, "_make", make),
    ):
        await hass.config_entries.async_setup(made.entry_id)
        await hass.async_block_till_done()
        control = made.runtime_data.local
        assert control is not None
        assert opened == [Where("10.0.0.5", 443)]
        first = control._links[HAID]

        # It shouts again from the same place: nothing to do.
        control._look_again()
        await hass.async_block_till_done()
        assert len(opened) == 1

        # It shouts from somewhere new: the old link goes, a new one opens
        # there, and there is where it is looked for after a restart.
        heard.append(Where("10.0.0.9", 443))
        control._look_again()
        await hass.async_block_till_done()
        assert stopped == [first]
        assert opened == [Where("10.0.0.5", 443), Where("10.0.0.9", 443)]
        assert control._known[HAID].where == Where("10.0.0.9", 443)


async def test_the_serial_stays_out_of_the_log(
    hass: HomeAssistant,
    talking: tuple[MockConfigEntry, Stub],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Setting up locally names the appliance in the log more than once, and
    the part of the name that says whose it is must not go in."""
    # Setting the entry up is the fixture's work, so what it said is kept
    # under that phase rather than under the test's own. Only what this
    # integration wrote counts: the harness standing in for the store logs
    # everything it is handed, which the real one does not.
    said = "\n".join(
        record.getMessage()
        for record in caplog.get_records("setup")
        if record.name.startswith("custom_components.homeconnect")
    )
    assert "learnt" in said
    assert "talking to" in said
    assert "1234567890AB" not in said


async def test_the_entities_come_from_the_appliance_rather_than_the_cloud(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    made, _ = talking
    coordinator = made.runtime_data.coordinator
    assert coordinator.local is not None
    assert coordinator.data[HAID].connected
    # Nothing was read over the appliance API: the description is what says
    # what there is, and the appliance itself says what it is holding.
    assert "BSH.Common.Setting.ChildLock" in coordinator.data[HAID].model.settings
    assert hass.states.get("switch.washer_child_lock") is not None


async def test_what_the_appliance_pushes_reaches_the_entities(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    made, _ = talking
    coordinator = made.runtime_data.coordinator
    # 0x0101 is the operation state and 5 is the member meaning running.
    coordinator.apply_locally(HAID, {0x0101: 5, 0x0102: True})
    await hass.async_block_till_done()
    assert state_of(hass, "sensor.washer_operation_state") == "Run"
    assert state_of(hass, "switch.washer_child_lock") == "on"


async def test_what_the_appliance_says_of_its_description_reaches_the_entities(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """A washer turns its programmes and its pause on and off as it goes, and
    what is offered follows it rather than the file learnt once."""
    made, _ = talking
    coordinator = made.runtime_data.coordinator
    control = coordinator.local
    assert control is not None
    assert state_of(hass, "button.washer_acknowledge_event") != "unavailable"
    # 0x0109 is the one programme, 0x0104 the one command.
    control.described_changes(
        HAID, {0x0109: {"available": False}, 0x0104: {"access": "none"}}, whole=True
    )
    await hass.async_block_till_done()
    assert coordinator.data[HAID].programs == ()
    assert state_of(hass, "button.washer_acknowledge_event") == "unavailable"

    control.described_changes(HAID, {0x0104: {"access": "writeOnly"}}, whole=False)
    await hass.async_block_till_done()
    assert coordinator.data[HAID].programs == ()
    assert state_of(hass, "button.washer_acknowledge_event") != "unavailable"

    # A poll rebuilds the appliance from what is held, and keeps what was said.
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.data[HAID].programs == ()


async def test_stopping_is_offered_only_while_the_appliance_takes_abort(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """Reached directly, stopping is the abort command, and a hob keeps that
    locked even while it is running."""
    made, link = talking
    coordinator = made.runtime_data.coordinator
    control = coordinator.local
    assert control is not None
    abort = 0x0200
    control._known[HAID].entries[abort] = iddf.Entry(
        abort, "command", "BSH.Common.Command.AbortProgram", access="none"
    )
    control.described_changes(HAID, {}, whole=True)
    # 0x0107 is the active programme slot, 0x0109 the one programme there is.
    coordinator.apply_locally(HAID, {0x0107: 0x0109})
    await hass.async_block_till_done()
    assert state_of(hass, "button.washer_stop_programme") == "unavailable"

    control.described_changes(HAID, {abort: {"access": "WRITEONLY"}}, whole=False)
    await hass.async_block_till_done()
    assert state_of(hass, "button.washer_stop_programme") != "unavailable"
    await hass.services.async_call(
        "button", "press", {"entity_id": "button.washer_stop_programme"}, blocking=True
    )
    assert link.written == [(abort, True)]

    # Running, but the abort command locked again, as the hob does.
    control.described_changes(HAID, {abort: {"access": "NONE"}}, whole=False)
    await hass.async_block_till_done()
    assert state_of(hass, "button.washer_stop_programme") == "unavailable"


async def test_a_setting_locked_as_it_goes_is_unavailable_and_stays_put(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """A hob locks settings once connected. The switch stays a switch and is
    unavailable while locked, rather than offered and then refused."""
    made, _ = talking
    control = made.runtime_data.coordinator.local
    assert control is not None
    assert state_of(hass, "switch.washer_child_lock") != "unavailable"
    # 0x0102 is the child lock.
    control.described_changes(HAID, {0x0102: {"access": "NONE"}}, whole=True)
    await hass.async_block_till_done()
    assert state_of(hass, "switch.washer_child_lock") == "unavailable"
    assert hass.states.get("binary_sensor.washer_child_lock") is None

    control.described_changes(HAID, {0x0102: {"access": "READWRITE"}}, whole=False)
    await hass.async_block_till_done()
    assert state_of(hass, "switch.washer_child_lock") != "unavailable"


async def test_a_setting_turned_off_as_it_goes_is_unavailable_until_it_is_back(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """A fridge turns off the setpoints of the unit it is not set to, saying
    nothing of their access. The entity stays and is only unavailable."""
    made, _ = talking
    control = made.runtime_data.coordinator.local
    assert control is not None
    lock = "switch.washer_child_lock"
    on = {"available": True, "access": "READWRITE"}
    control.described_changes(HAID, {0x0102: on}, whole=True)
    await hass.async_block_till_done()
    assert state_of(hass, lock) != "unavailable"

    control.described_changes(HAID, {0x0102: {"available": False}}, whole=False)
    await hass.async_block_till_done()
    assert state_of(hass, lock) == "unavailable"
    assert hass.states.get("binary_sensor.washer_child_lock") is None

    control.described_changes(HAID, {0x0102: on}, whole=False)
    await hass.async_block_till_done()
    assert state_of(hass, lock) != "unavailable"


async def test_a_power_state_written_read_only_follows_what_it_takes_now(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """A washer that writes its power state read-only and then takes standby
    while on keeps a select, available only while it says it will take it."""
    made, _ = talking
    control = made.runtime_data.coordinator.local
    assert control is not None
    entries = control._known[HAID].entries
    # 0x0100 is the power state.
    entries[0x0100] = replace(entries[0x0100], access="read")
    control.described_changes(HAID, {}, whole=True)
    await hass.async_block_till_done()
    assert state_of(hass, "select.washer_power_state") == "unavailable"
    assert hass.states.get("sensor.washer_power_state") is None

    control.described_changes(HAID, {0x0100: {"access": "READWRITE"}}, whole=False)
    await hass.async_block_till_done()
    assert state_of(hass, "select.washer_power_state") != "unavailable"

    control.described_changes(HAID, {0x0100: {"access": "READ"}}, whole=False)
    await hass.async_block_till_done()
    assert state_of(hass, "select.washer_power_state") == "unavailable"


async def test_two_of_one_model_reached_directly_are_described_apart(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """What one is offered moves with what it is doing, so a second of the
    same model running something else must not take it over."""
    made, _ = talking
    coordinator = made.runtime_data.coordinator
    described = {"enumber": "WAV28MH0GB/01"}
    one = coordinator._model("BOSCH-A-1", described, True)
    other = coordinator._model("BOSCH-B-1", described, True)
    assert one is not other
    assert coordinator._model("BOSCH-A-1", described, False) is coordinator._model(
        "BOSCH-B-1", described, False
    )


def _set_to_another(coordinator: HomeConnectCoordinator, full: bool) -> str:
    """An oven of two programmes, set to the other one at 200 degrees."""
    control = coordinator.local
    assert control is not None
    entries = control._known[HAID].entries
    for uid, name, access, default in (
        (0x0201, "Cooking.Oven.Option.SetpointTemperature", "readWrite", "160"),
        # Nothing to go by, and nothing to set.
        (0x0202, "Cooking.Oven.Option.MeatProbeTemperature", "readWrite", None),
        (0x0203, "BSH.Common.Option.ProgramProgress", "read", "0"),
    ):
        entries[uid] = iddf.Entry(uid, "option", name, access=access, default=default)
    other = "Cooking.Oven.Program.Other"
    entries[0x0204] = iddf.Entry(0x0204, "program", other)
    entries[0x0108] = replace(entries[0x0108], full_option_set=full)
    control.described_changes(HAID, {}, whole=True)
    coordinator.apply_locally(HAID, {0x0108: 0x0204, 0x0201: 200})
    return other


@pytest.mark.parametrize("full", [True, False])
async def test_a_programme_is_chosen_with_every_option_where_the_slot_wants_them(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub], full: bool
) -> None:
    """An oven refuses the bare programme. One the appliance is not on yet
    goes with what its description says, as what is reported is still the
    last one's, and the one it is on goes with what it holds."""
    made, link = talking
    coordinator = made.runtime_data.coordinator
    other = _set_to_another(coordinator, full)
    await coordinator.select_program(HAID, "Cooking.Hob.Program.PowerLevel")
    coordinator.apply_locally(HAID, {0x0108: 0x0204, 0x0201: 200})
    await coordinator.select_program(HAID, other)
    assert link.programmed == [
        (0x0109, [{"uid": 0x0201, "value": 160}] if full else [], False),
        (0x0204, [{"uid": 0x0201, "value": 200}] if full else [], False),
    ]


@pytest.mark.parametrize("hood", [True, False])
async def test_a_programme_just_chosen_goes_by_what_it_was_chosen_with(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub], hood: bool
) -> None:
    """The appliance says what it now holds only after it has answered, and
    until then what it said last is of the programme before."""
    made, link = talking
    coordinator = made.runtime_data.coordinator
    _set_to_another(coordinator, True)
    if hood:
        entries = coordinator.local.entries(HAID)
        entries[0x0108] = replace(entries[0x0108], access="read")
        coordinator.data[HAID].type = "Hood"
    program = "Cooking.Hob.Program.PowerLevel"
    option = "Cooking.Oven.Option.SetpointTemperature"

    link.deciding = AsyncMock(side_effect=HomeConnectRefused("code 526"))
    with pytest.raises(HomeConnectRefused):
        await coordinator.select_program(HAID, program)
    assert coordinator.data[HAID].options[option].value == 200

    link.deciding = None
    await coordinator.select_program(HAID, program)
    assert coordinator.data[HAID].options[option].value == 160
    await coordinator.select_program(HAID, program)
    await coordinator.start_program(HAID)
    defaults = [{"uid": 0x0201, "value": 160}]
    assert link.programmed == [
        (0x0109, defaults, hood),
        (0x0109, defaults, hood),
        (0x0109, defaults, hood),
        (0x0109, defaults, True),
    ]


async def test_options_that_were_not_sent_are_not_shown_as_set(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """An appliance set to a programme alone settles its options itself."""
    made, _ = talking
    coordinator = made.runtime_data.coordinator
    _set_to_another(coordinator, False)
    await coordinator.select_program(HAID, "Cooking.Hob.Program.PowerLevel")
    option = "Cooking.Oven.Option.SetpointTemperature"
    assert coordinator.data[HAID].options[option].value == 200


async def test_setting_something_goes_down_the_appliance_connection(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """By the number it goes by, since that is all an appliance understands."""
    _, link = talking
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": "switch.washer_child_lock"}, blocking=True
    )
    assert link.written == [(0x0102, True)]


async def _lock(hass: HomeAssistant, on: bool) -> None:
    await hass.services.async_call(
        "switch",
        "turn_on" if on else "turn_off",
        {"entity_id": "switch.washer_child_lock"},
        blocking=True,
    )


async def test_what_is_refused_is_said_and_not_shown_as_done(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """Shown at once, and what was there before is back once it is refused.

    An appliance refusing says nothing more about it, so nothing else would
    ever put it right."""
    made, link = talking
    made.runtime_data.coordinator.apply_locally(HAID, {0x0102: False})
    shown: list[str] = []

    async def refusing() -> None:
        await hass.async_block_till_done()
        shown.append(state_of(hass, "switch.washer_child_lock"))
        raise HomeConnectRefused("the appliance refused, with code 527")

    link.deciding = refusing
    with pytest.raises(HomeAssistantError, match="527"):
        await _lock(hass, True)
    assert link.written == [(0x0102, True)]
    assert shown == ["on"]
    assert state_of(hass, "switch.washer_child_lock") == "off"

    # The next one is not held up by it.
    link.deciding = None
    await _lock(hass, True)
    assert state_of(hass, "switch.washer_child_lock") == "on"


async def test_a_refused_option_never_reported_is_not_left_with_a_value(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """An idle oven says nothing of its temperature, and refuses one."""
    made, link = talking
    coordinator = made.runtime_data.coordinator
    link.deciding = AsyncMock(side_effect=HomeConnectRefused("code 527"))
    control = coordinator.local
    assert control is not None
    option = "Cooking.Oven.Option.SetpointTemperature"
    control._known[HAID].entries[0x0201] = iddf.Entry(
        0x0201, "option", option, access="readWrite"
    )
    with pytest.raises(HomeConnectRefused):
        await coordinator.apply_option(HAID, option, 180)
    assert link.written == [(0x0201, 180)]
    assert option not in coordinator.data[HAID].options

    async def saying_and_refusing() -> None:
        coordinator.apply_locally(HAID, {0x0201: 150})
        raise HomeConnectRefused("code 527")

    # What it says of the option meanwhile is not taken back with it.
    link.deciding = saying_and_refusing
    with pytest.raises(HomeConnectRefused):
        await coordinator.apply_option(HAID, option, 180)
    assert coordinator.data[HAID].options[option].value == 150


async def test_what_the_appliance_says_meanwhile_stands(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """Its own word comes before its answer as often as after, and is the
    better one whether the write is taken or refused."""
    made, link = talking
    coordinator = made.runtime_data.coordinator
    key = "BSH.Common.Setting.ChildLock"
    coordinator.apply_locally(HAID, {0x0102: True})

    async def saying() -> None:
        coordinator.apply_locally(HAID, {0x0102: False})

    link.deciding = saying
    await coordinator.apply_setting(HAID, key, True)
    assert coordinator.data[HAID].settings[key].value is False

    async def saying_and_refusing() -> None:
        coordinator.apply_locally(HAID, {0x0102: True})
        raise HomeConnectRefused("code 526")

    link.deciding = saying_and_refusing
    with pytest.raises(HomeConnectRefused):
        await coordinator.apply_setting(HAID, key, False)
    assert coordinator.data[HAID].settings[key].value is True


class Deciding:
    """An appliance that answers each write only when it is told to, and in
    whichever order it is told to."""

    def __init__(self, link: Stub) -> None:
        self._link = link
        self._answers: list[asyncio.Future[None]] = []
        link.deciding = self._decide

    async def _decide(self) -> None:
        answer: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._answers.append(answer)
        await answer

    def take(self, number: int) -> None:
        self._answers[number].set_result(None)

    def refuse(self, number: int) -> None:
        self._answers[number].set_exception(HomeConnectRefused("code 526"))


@pytest.mark.parametrize("order", list(itertools.permutations(range(3))))
async def test_several_refused_at_once_leave_what_was_there(
    hass: HomeAssistant,
    talking: tuple[MockConfigEntry, Stub],
    order: tuple[int, ...],
) -> None:
    """None is held up by another, and one must not put back what an earlier
    one had only asked for. A poll in between must not lose track of any."""
    made, link = talking
    coordinator = made.runtime_data.coordinator
    key = "BSH.Common.Setting.PowerState"
    before = coordinator.data[HAID].settings.get(key)
    appliance = Deciding(link)
    asked = [
        hass.async_create_task(coordinator.apply_setting(HAID, key, value))
        for value in ("one", "two", "three")
    ]
    await asyncio.sleep(0)
    assert [value for _, value in link.written] == ["one", "two", "three"]
    await coordinator.async_refresh()
    assert coordinator.data[HAID].settings[key].value == "three"
    for number in order:
        appliance.refuse(number)
        with pytest.raises(HomeConnectRefused):
            await asked[number]
    assert coordinator.data[HAID].settings.get(key) == before
    assert not any(coordinator._undecided.values())


async def test_a_refusal_goes_back_to_the_last_one_taken(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    made, link = talking
    coordinator = made.runtime_data.coordinator
    key = "BSH.Common.Setting.PowerState"
    appliance = Deciding(link)
    first, second = (
        hass.async_create_task(coordinator.apply_setting(HAID, key, value))
        for value in ("one", "two")
    )
    await asyncio.sleep(0)
    appliance.take(0)
    await first
    appliance.refuse(1)
    with pytest.raises(HomeConnectRefused):
        await second
    assert coordinator.data[HAID].settings[key].value == "one"


async def test_a_later_one_taken_first_stands(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    made, link = talking
    coordinator = made.runtime_data.coordinator
    key = "BSH.Common.Setting.PowerState"
    appliance = Deciding(link)
    first, second = (
        hass.async_create_task(coordinator.apply_setting(HAID, key, value))
        for value in ("one", "two")
    )
    await asyncio.sleep(0)
    appliance.take(1)
    await second
    appliance.refuse(0)
    with pytest.raises(HomeConnectRefused):
        await first
    assert coordinator.data[HAID].settings[key].value == "two"


async def test_a_programme_the_appliance_has_confirmed_is_kept(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """Even where whoever chose it stopped waiting for the answer."""
    made, link = talking
    coordinator = made.runtime_data.coordinator
    program = "Cooking.Hob.Program.PowerLevel"
    Deciding(link)
    choosing = hass.async_create_task(coordinator.select_program(HAID, program))
    await asyncio.sleep(0)
    # 0x0108 is the selected programme slot, 0x0109 the one programme there is.
    coordinator.apply_locally(HAID, {0x0108: 0x0109})
    choosing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await choosing
    assert coordinator.data[HAID].selected == program


def _set_to_one_taking(coordinator: HomeConnectCoordinator, *keys: str) -> None:
    """A programme that takes these. Any the appliance numbers will do."""
    program = "Cooking.Hob.Program.PowerLevel"
    appliance = coordinator.data[HAID]
    appliance.selected = program
    appliance.model.options[program] = {
        key: Feature(key, OPTION, access="readWrite") for key in keys
    }


def _held_as_shown(coordinator: HomeConnectCoordinator) -> list[dict[str, Any]]:
    """What is held back, each time the entities are told to look again."""
    shown: list[dict[str, Any]] = []
    coordinator.async_add_listener(
        lambda: shown.append(dict(coordinator.data[HAID].pending))
    )
    return shown


async def test_a_start_given_up_on_does_not_send_its_options_twice(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """They went out with it, whether or not anybody waits for the answer."""
    made, link = talking
    coordinator = made.runtime_data.coordinator
    lock = "BSH.Common.Setting.ChildLock"
    _set_to_one_taking(coordinator, lock)
    coordinator.data[HAID].pending[lock] = True
    Deciding(link)
    shown = _held_as_shown(coordinator)
    starting = hass.async_create_task(coordinator.start_program(HAID))
    await asyncio.sleep(0)
    starting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await starting
    assert coordinator.data[HAID].pending == {}
    assert shown == [{}]


async def test_a_write_given_up_on_is_not_shown_as_done(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """A script stopped while it waits never hears the answer. Where it was
    taken the appliance says so itself."""
    made, link = talking
    coordinator = made.runtime_data.coordinator
    coordinator.apply_locally(HAID, {0x0102: False})
    Deciding(link)
    key = "BSH.Common.Setting.ChildLock"
    writing = hass.async_create_task(coordinator.apply_setting(HAID, key, True))
    await asyncio.sleep(0)
    assert coordinator.data[HAID].settings[key].value is True
    writing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await writing
    assert coordinator.data[HAID].settings[key].value is False


async def test_a_start_goes_by_what_is_still_being_decided(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """Pressed right after choosing a programme and setting an option, it
    starts that programme with that option, not what was set before."""
    made, link = talking
    coordinator = made.runtime_data.coordinator
    control = coordinator.local
    assert control is not None
    entries = control._known[HAID].entries
    option = "Cooking.Oven.Option.SetpointTemperature"
    entries[0x0201] = iddf.Entry(0x0201, "option", option, access="readWrite")
    entries[0x0202] = iddf.Entry(0x0202, "program", "Cooking.Oven.Program.Other")
    entries[0x0108] = replace(entries[0x0108], full_option_set=True)
    control.described_changes(HAID, {}, whole=True)
    coordinator.apply_locally(HAID, {0x0108: 0x0202, 0x0201: 160})
    appliance = Deciding(link)

    program = "Cooking.Hob.Program.PowerLevel"
    choosing = hass.async_create_task(coordinator.select_program(HAID, program))
    setting = hass.async_create_task(coordinator.apply_option(HAID, option, 180))
    starting = hass.async_create_task(coordinator.start_program(HAID))
    await asyncio.sleep(0)
    assert link.programmed == [
        (0x0109, [], False),
        (0x0109, [{"uid": 0x0201, "value": 180}], True),
    ]
    assert link.written == [(0x0201, 180)]
    for number in range(3):
        appliance.take(number)
    await asyncio.gather(choosing, setting, starting)
    assert coordinator.data[HAID].selected == program


async def test_a_refusal_from_an_appliance_that_has_gone_is_still_a_refusal(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    made, link = talking
    coordinator = made.runtime_data.coordinator

    async def going() -> None:
        coordinator.async_set_updated_data({})
        raise HomeConnectRefused("code 526")

    link.deciding = going
    with pytest.raises(HomeConnectRefused):
        await coordinator.select_program(HAID, "Cooking.Hob.Program.PowerLevel")


async def test_a_programme_refused_is_not_taken_for_the_one_set(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """Starting goes by what is set, and what it takes along is what the
    appliance holds for that programme, so one it refused must not be it."""
    made, link = talking
    coordinator = made.runtime_data.coordinator
    assert coordinator.data[HAID].selected is None
    link.deciding = AsyncMock(side_effect=HomeConnectRefused("code 526"))
    with pytest.raises(HomeConnectRefused):
        await coordinator.select_program(HAID, "Cooking.Hob.Program.PowerLevel")
    assert coordinator.data[HAID].selected is None

    # Nor where a poll has been round before it was refused.
    async def after_a_poll() -> None:
        await coordinator.async_refresh()
        assert coordinator.data[HAID].selected is not None
        raise HomeConnectRefused("code 526")

    link.deciding = after_a_poll
    with pytest.raises(HomeConnectRefused):
        await coordinator.select_program(HAID, "Cooking.Hob.Program.PowerLevel")
    assert coordinator.data[HAID].selected is None


async def test_a_programme_taken_is_the_one_set_unless_the_appliance_says_other(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """A poll while it decides replaces what is held of the appliance, and
    what it says of the slot itself is the better word."""
    made, link = talking
    coordinator = made.runtime_data.coordinator
    link.deciding = coordinator.async_refresh
    await coordinator.select_program(HAID, "Cooking.Hob.Program.PowerLevel")
    assert coordinator.data[HAID].selected == "Cooking.Hob.Program.PowerLevel"

    async def dropping() -> None:
        # 0x0108 is the selected programme slot.
        coordinator.apply_locally(HAID, {0x0108: 0})

    link.deciding = dropping
    await coordinator.select_program(HAID, "Cooking.Hob.Program.PowerLevel")
    assert coordinator.data[HAID].selected is None

    async def withdrawing() -> None:
        control = coordinator.local
        assert control is not None
        # 0x0109 is the one programme there is.
        control.described_changes(HAID, {0x0109: {"available": False}}, whole=True)

    link.deciding = withdrawing
    asking = AsyncMock(return_value=[])
    with patch.object(coordinator.api, "program_options", asking):
        await coordinator.select_program(HAID, "Cooking.Hob.Program.PowerLevel")
    assert not asking.called


@pytest.mark.parametrize("error", [HomeConnectRefused, HomeConnectConnectionError])
async def test_what_is_held_back_while_a_start_is_decided_is_kept(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub], error: type[Exception]
) -> None:
    """It did not go with the programme, so it is still to be sent. A start
    that fails keeps all of it, or the next try would leave a delay out."""
    made, link = talking
    coordinator = made.runtime_data.coordinator
    lock, clock = "BSH.Common.Setting.ChildLock", "BSH.Common.Setting.AlarmClock"
    _set_to_one_taking(coordinator, lock, clock)
    coordinator.data[HAID].pending[lock] = True

    async def changing_and_refusing() -> None:
        coordinator.data[HAID].pending[clock] = 30
        raise error("code 526")

    coordinator.data[HAID].pending[clock] = 10
    link.deciding = changing_and_refusing
    with pytest.raises(error):
        await coordinator.start_program(HAID)
    assert coordinator.data[HAID].pending == {lock: True, clock: 30}
    del coordinator.data[HAID].pending[clock]

    async def holding_back() -> None:
        coordinator.data[HAID].pending |= {lock: False, clock: 60}

    link.deciding = holding_back
    await coordinator.start_program(HAID)
    assert link.programmed[-1] == (0x0109, [{"uid": 0x0102, "value": True}], True)
    assert coordinator.data[HAID].pending == {lock: False, clock: 60}


async def test_what_was_held_back_for_the_cloud_goes_with_a_start_of_its_own(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """Held while the cloud reached the appliance, and changed since. Where
    the programme does not take it, the start is given up and it is dropped."""
    made, link = talking
    coordinator = made.runtime_data.coordinator
    clock = "BSH.Common.Setting.AlarmClock"
    _set_to_one_taking(coordinator, clock)
    coordinator.data[HAID].pending[clock] = 3600
    await coordinator.apply_option(HAID, clock, 7200)
    assert link.written == []
    uid = uids_by_key(coordinator.local.entries(HAID))[clock]
    await coordinator.start_program(HAID)
    assert link.programmed == [(0x0109, [{"uid": uid, "value": 7200}], True)]

    coordinator.data[HAID].pending[clock] = 3600
    _set_to_one_taking(coordinator)
    with pytest.raises(HomeConnectError, match="is not offered"):
        await coordinator.start_program(HAID)
    assert len(link.programmed) == 1
    assert coordinator.data[HAID].pending == {}


async def test_started_twice_directly_neither_goes_without_what_was_held_back(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """The second is asked for before the first has been answered."""
    made, link = talking
    coordinator = made.runtime_data.coordinator
    clock = "BSH.Common.Setting.AlarmClock"
    _set_to_one_taking(coordinator, clock)
    coordinator.data[HAID].pending[clock] = 3600
    appliance = Deciding(link)
    first, second = (
        hass.async_create_task(coordinator.start_program(HAID)) for _ in range(2)
    )
    await asyncio.sleep(0)
    appliance.refuse(0)
    with pytest.raises(HomeConnectRefused):
        await first
    shown = _held_as_shown(coordinator)
    appliance.take(1)
    await second
    assert [len(options) for _, options, _ in link.programmed] == [1, 1]
    assert coordinator.data[HAID].pending == {}
    assert shown == [{}]


async def test_a_programme_withdrawn_for_now_does_not_cost_what_is_held_back(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """Its options are not known then, and the appliance says no by itself."""
    made, link = talking
    coordinator = made.runtime_data.coordinator
    clock = "BSH.Common.Setting.AlarmClock"
    _set_to_one_taking(coordinator, clock)
    coordinator.data[HAID].model.options.clear()
    coordinator.data[HAID].pending[clock] = 3600
    link.deciding = AsyncMock(side_effect=HomeConnectRefused("code 526"))
    with pytest.raises(HomeConnectRefused):
        await coordinator.start_program(HAID)
    assert coordinator.data[HAID].pending == {clock: 3600}


async def test_a_write_that_fails_any_other_way_is_not_shown_as_done(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """A connection closing under a write raises an error that is not ours."""
    made, link = talking
    coordinator = made.runtime_data.coordinator
    coordinator.apply_locally(HAID, {0x0102: False})
    link.deciding = AsyncMock(side_effect=ConnectionResetError("closing"))
    key = "BSH.Common.Setting.ChildLock"
    with pytest.raises(ConnectionResetError):
        await coordinator.apply_setting(HAID, key, True)
    assert coordinator.data[HAID].settings[key].value is False


LAMP, LEVEL = 0xD005, 0xD006


@pytest.fixture
async def lamp(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> tuple[HomeConnectCoordinator, Stub]:
    """The same appliance, with a lamp that dims, switched off."""
    made, link = talking
    coordinator = made.runtime_data.coordinator
    control = coordinator.local
    assert control is not None
    entries = control._known[HAID].entries
    entries[LAMP] = iddf.Entry(
        LAMP, "setting", "Cooking.Common.Setting.Lighting", access="readWrite"
    )
    entries[LEVEL] = iddf.Entry(
        LEVEL,
        "setting",
        "Cooking.Common.Setting.LightingBrightness",
        access="readWrite",
        minimum=10,
        maximum=100,
    )
    control.described_changes(HAID, {}, whole=True)
    coordinator.apply_locally(HAID, {LAMP: False})
    await hass.async_block_till_done()
    return coordinator, link


async def _light(hass: HomeAssistant, action: str, **wanted: Any) -> None:
    await hass.services.async_call(
        "light", action, {"entity_id": "light.washer_light", **wanted}, blocking=True
    )


@pytest.mark.parametrize("taking", [True, False])
async def test_a_lamp_reached_directly_goes_on_whatever_else_is_refused(
    hass: HomeAssistant, lamp: tuple[HomeConnectCoordinator, Stub], taking: bool
) -> None:
    """A hood takes no brightness for a lamp that is off, and says so. That is
    no error, where refusing one it said it takes is."""
    coordinator, link = lamp
    assert coordinator.local is not None
    coordinator.local.described_changes(
        HAID, {LEVEL: {"available": taking}}, whole=True
    )

    async def refusing_the_brightness() -> None:
        if link.written[-1][0] == LEVEL:
            raise HomeConnectRefused("code 526")

    link.deciding = refusing_the_brightness
    with pytest.raises(HomeAssistantError) if taking else contextlib.nullcontext():
        await _light(hass, "turn_on", brightness=255)
    assert link.written == [(LEVEL, 100), (LAMP, True)]
    assert state_of(hass, "light.washer_light") == "on"


async def test_a_lamp_whose_connection_drops_says_so(
    hass: HomeAssistant, lamp: tuple[HomeConnectCoordinator, Stub]
) -> None:
    """Even over a brightness it was not taking: nothing refused that one."""
    coordinator, link = lamp
    assert coordinator.local is not None
    coordinator.local.described_changes(HAID, {LEVEL: {"available": False}}, whole=True)

    async def dropping_the_brightness() -> None:
        if link.written[-1][0] == LEVEL:
            raise HomeConnectConnectionError("the appliance did not say")

    link.deciding = dropping_the_brightness
    with pytest.raises(HomeAssistantError, match="did not say"):
        await _light(hass, "turn_on", brightness=255)


@pytest.mark.parametrize(("action", "before"), [("turn_on", "off"), ("turn_off", "on")])
async def test_a_lamp_that_will_not_be_switched_says_so(
    hass: HomeAssistant,
    lamp: tuple[HomeConnectCoordinator, Stub],
    action: str,
    before: str,
) -> None:
    """Even one said not to be taking it just now: it was asked for by name."""
    coordinator, link = lamp
    coordinator.apply_locally(HAID, {LAMP: before == "on"})
    assert coordinator.local is not None
    coordinator.local.described_changes(HAID, {LAMP: {"available": False}}, whole=True)
    link.deciding = AsyncMock(side_effect=HomeConnectRefused("code 526"))
    with pytest.raises(HomeAssistantError, match="526"):
        await _light(hass, action)
    assert state_of(hass, "light.washer_light") == before


async def test_a_lamp_switched_off_at_once_stays_off(
    hass: HomeAssistant, lamp: tuple[HomeConnectCoordinator, Stub]
) -> None:
    """What switching it on still had to send must not go out after that, nor
    be left unsent where whoever asked for it is stopped."""
    _, link = lamp
    appliance = Deciding(link)
    on = hass.async_create_task(_light(hass, "turn_on", brightness=255))
    while len(link.written) < 2:
        await asyncio.sleep(0)
    off = hass.async_create_task(_light(hass, "turn_off"))
    while len(link.written) < 3:
        await asyncio.sleep(0)
    assert link.written == [(LEVEL, 100), (LAMP, True), (LAMP, False)]
    for number in range(3):
        appliance.take(number)
    await asyncio.gather(on, off)
    await hass.async_block_till_done()
    assert state_of(hass, "light.washer_light") == "off"


async def test_choosing_and_starting_a_programme_both_go_on_the_slot(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """Not into the value list. An appliance acknowledges the slot's number
    written there and then carries on with the programme it already had, so
    everything above would show a programme the machine never took."""
    made, link = talking
    coordinator = made.runtime_data.coordinator

    await coordinator.select_program(HAID, "Cooking.Hob.Program.PowerLevel")
    assert link.programmed == [(0x0109, [], False)]

    await coordinator.start_program(HAID)
    assert link.programmed[-1] == (0x0109, [], True)
    assert link.written == []


async def test_choosing_a_programme_starts_it_where_nothing_can_be_chosen(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """A hood describes its selected slot as read only and answers a write
    there with a 400, so a programme picked on it has to be started."""
    made, link = talking
    coordinator = made.runtime_data.coordinator
    control = coordinator.local
    assert control is not None
    entries = control.entries(HAID)
    # 0x0108 is the selected programme slot, 0x0109 the one programme there is.
    entries[0x0108] = replace(entries[0x0108], access="read")

    # Only a hood has been seen to work this way, and starting what was only
    # picked is not something to risk on an oven nobody has looked at.
    await coordinator.select_program(HAID, "Cooking.Hob.Program.PowerLevel")
    assert link.programmed == [(0x0109, [], False)]

    coordinator.data[HAID].type = "Hood"
    await coordinator.select_program(HAID, "Cooking.Hob.Program.PowerLevel")
    assert link.programmed[-1] == (0x0109, [], True)


VENTING = "Cooking.Common.Option.Hood.VentingLevel"
INTENSIVE = "Cooking.Common.Option.Hood.IntensiveLevel"
STAGES = {
    0: "Cooking.Hood.EnumType.Stage.FanOff",
    5: "Cooking.Hood.EnumType.Stage.FanStage05",
}
STRONG = {
    0: "Cooking.Hood.EnumType.IntensiveStage.IntensiveStageOff",
    1: "Cooking.Hood.EnumType.IntensiveStage.IntensiveStage1",
}


def _venting(coordinator: Any, intensive_access: str) -> str:
    """The one programme there is, standing in for a hood's venting, with
    both fan levels numbered and the intensive one running."""
    from custom_components.homeconnect.appliance import Model
    from custom_components.homeconnect.capability import OPTION, Reading, feature

    entries = coordinator.local.entries(HAID)
    entries[0xD80C] = iddf.Entry(
        uid=0xD80C, kind="option", key=VENTING, access="readWrite", values=STAGES
    )
    entries[0xD80D] = iddf.Entry(
        uid=0xD80D, kind="option", key=INTENSIVE, access="readWrite", values=STRONG
    )

    def described(key: str, values: dict[int, str], access: str) -> Any:
        found = feature(
            {
                "key": key,
                "constraints": {"access": access, "allowedvalues": [*values.values()]},
            },
            OPTION,
        )
        assert found is not None
        return found

    program = "Cooking.Hob.Program.PowerLevel"
    appliance = coordinator.data[HAID]
    appliance.model = Model(
        options={
            program: {
                VENTING: described(VENTING, STAGES, "readWrite"),
                INTENSIVE: described(INTENSIVE, STRONG, intensive_access),
            }
        }
    )
    appliance.options = {
        VENTING: Reading(value=STAGES[0]),
        INTENSIVE: Reading(value=STRONG[1]),
    }
    appliance.active = program
    return program


async def test_a_hood_changes_an_option_by_starting_its_programme_again(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """A hood answers an option written on its own and carries on as it was.
    The app starts the running programme again with the option changed and
    the other fan level off, so this does the same."""
    made, link = talking
    coordinator = made.runtime_data.coordinator
    _venting(coordinator, "readWrite")

    # Anything else takes the option written on its own, as it always has.
    await coordinator.apply_option(HAID, VENTING, STAGES[5])
    assert link.written == [(0xD80C, 5)]
    assert link.programmed == []

    coordinator.data[HAID].type = "Hood"
    await coordinator.apply_option(HAID, VENTING, STAGES[5])
    assert link.written == [(0xD80C, 5)]
    assert link.programmed == [
        (0x0109, [{"uid": 0xD80C, "value": 5}, {"uid": 0xD80D, "value": 0}], True)
    ]
    # Both show what was asked for until the hood says otherwise.
    held = coordinator.data[HAID].options
    assert (held[VENTING].value, held[INTENSIVE].value) == (STAGES[5], STRONG[0])

    await coordinator.apply_option(HAID, INTENSIVE, STRONG[1])
    assert link.programmed[-1] == (
        0x0109,
        [{"uid": 0xD80D, "value": 1}, {"uid": 0xD80C, "value": 0}],
        True,
    )

    # With nothing running there is no programme to start again.
    coordinator.data[HAID].active = None
    await coordinator.apply_option(HAID, VENTING, STAGES[5])
    assert link.written[-1] == (0xD80C, 5)
    assert len(link.programmed) == 2


async def test_a_hood_level_refused_goes_back_to_what_it_was(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """Both levels: the one asked for, and the other that was to go off."""
    made, link = talking
    coordinator = made.runtime_data.coordinator
    _venting(coordinator, "readWrite")
    coordinator.data[HAID].type = "Hood"
    link.deciding = AsyncMock(side_effect=HomeConnectRefused("code 526"))
    with pytest.raises(HomeConnectRefused):
        await coordinator.apply_option(HAID, VENTING, STAGES[5])
    held = coordinator.data[HAID].options
    assert (held[VENTING].value, held[INTENSIVE].value) == (STAGES[0], STRONG[1])


async def test_a_command_refused_is_said(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """Nothing is shown for a command, so the error is all there is to see."""
    made, link = talking
    coordinator = made.runtime_data.coordinator
    abort = "BSH.Common.Command.AbortProgram"
    coordinator.local.entries(HAID)[0x0205] = iddf.Entry(
        0x0205, "command", abort, access="writeOnly"
    )
    link.deciding = AsyncMock(side_effect=HomeConnectRefused("code 526"))
    with pytest.raises(HomeConnectRefused):
        await coordinator.send_command(HAID, "BSH.Common.Command.AcknowledgeEvent")
    with pytest.raises(HomeConnectRefused):
        await coordinator.stop_program(HAID)
    assert link.written == [(0x0104, True), (0x0205, True)]


async def test_a_hood_level_turned_off_leaves_the_other_alone(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """The app never offers off as a stage, so it never pairs one. Turning the
    intensive level off on a hood whose only intensive value is off must not
    stop the fan it is venting with."""
    made, link = talking
    coordinator = made.runtime_data.coordinator
    _venting(coordinator, "readWrite")
    coordinator.data[HAID].type = "Hood"
    coordinator.data[HAID].options[VENTING] = replace(
        coordinator.data[HAID].options[VENTING], value=STAGES[5]
    )
    await coordinator.apply_option(HAID, INTENSIVE, STRONG[0])
    assert link.programmed == [
        (0x0109, [{"uid": 0xD80D, "value": 0}, {"uid": 0xD80C, "value": 5}], True)
    ]


async def test_a_hood_level_the_programme_does_not_let_be_set_is_not_sent(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    """Turning off a level the programme only reports would be refused, and
    the whole start with it."""
    made, link = talking
    coordinator = made.runtime_data.coordinator
    _venting(coordinator, "read")
    coordinator.data[HAID].type = "Hood"
    await coordinator.apply_option(HAID, VENTING, STAGES[5])
    assert link.programmed == [(0x0109, [{"uid": 0xD80C, "value": 5}], True)]


async def test_what_is_being_set_is_said_by_key_as_well_as_by_number(
    hass: HomeAssistant,
    talking: tuple[MockConfigEntry, Stub],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A write goes out as a number and a refusal comes back naming only that
    number, so both have to be in the log or the two cannot be read together."""
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": "switch.washer_child_lock"}, blocking=True
    )
    assert "setting BSH.Common.Setting.ChildLock (0x0102) to True" in caplog.text


async def test_the_appliance_changing_which_programme_is_set_is_said(
    hass: HomeAssistant,
    talking: tuple[MockConfigEntry, Stub],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An appliance that quietly drops what it was set to, rather than taking
    what it was told, shows up only as the slot moving back."""
    made, _ = talking
    coordinator = made.runtime_data.coordinator
    caplog.clear()
    # 0x0108 is the selected programme slot, 0x0109 the one programme there is.
    coordinator.apply_locally(HAID, {0x0108: 0x0109})
    await hass.async_block_till_done()
    assert "Washer is now set to Cooking.Hob.Program.PowerLevel" in caplog.text

    # Saying the same thing again is not a change and is not worth a word.
    caplog.clear()
    coordinator.apply_locally(HAID, {0x0108: 0x0109})
    await hass.async_block_till_done()
    assert "is now set to" not in caplog.text

    # An emptied slot reads as one, rather than as the word None.
    coordinator.apply_locally(HAID, {0x0108: 0})
    await hass.async_block_till_done()
    assert "Washer is now set to nothing" in caplog.text

    # And the slot holding what is running is said the same way.
    caplog.clear()
    coordinator.apply_locally(HAID, {0x0107: 0x0109})
    await hass.async_block_till_done()
    assert "Washer is now running Cooking.Hob.Program.PowerLevel" in caplog.text


async def test_a_choice_goes_back_as_the_number_of_the_value(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    made, link = talking
    made.runtime_data.coordinator.apply_locally(HAID, {0x0100: 1})
    await hass.async_block_till_done()
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": "select.washer_power_state", "option": "On"},
        blocking=True,
    )
    assert link.written == [(0x0100, 2)]


async def test_the_appliance_going_quiet_is_the_appliance_going_quiet(
    hass: HomeAssistant, talking: tuple[MockConfigEntry, Stub]
) -> None:
    made, _ = talking
    coordinator = made.runtime_data.coordinator
    coordinator.set_talking(HAID, False)
    await hass.async_block_till_done()
    assert state_of(hass, "binary_sensor.washer_connection") == "off"
    assert state_of(hass, "switch.washer_child_lock") == "unavailable"


async def test_nothing_is_asked_of_the_cloud_beyond_the_listing(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    talking: tuple[MockConfigEntry, Stub],
) -> None:
    """The whole point of local control is that the account is asked once who
    the appliances are and then left alone."""
    asked = [str(url) for _, url, _, _ in aioclient_mock.mock_calls]
    assert any(one.endswith("/homeappliances") for one in asked)
    assert not any("/status" in one or "/settings" in one for one in asked)


async def test_the_account_service_refusing_is_not_a_reason_to_sign_in_again(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The appliance API took the same token a moment earlier, so sending the
    user round the sign in again cannot help and only confuses."""
    serve(aioclient_mock, [fixture("washer")])
    made = entry(hass)
    hass.config_entries.async_update_entry(
        made, data={**made.data, CONF_TRANSPORT: LOCAL}
    )
    with (
        patch(
            "custom_components.homeconnect.api.HomeConnectAccount.keys",
            AsyncMock(
                side_effect=HomeConnectAuthError("rejected the access token (403)")
            ),
        ),
        patch.object(Finder, "start", AsyncMock()),
        patch.object(Finder, "stop", AsyncMock()),
    ):
        await hass.config_entries.async_setup(made.entry_id)
        await hass.async_block_till_done()

    assert not [
        flow
        for flow in hass.config_entries.flow.async_progress()
        if flow["context"].get("source") == "reauth"
    ]
    # Nor does it stop the entry: what could not be learnt is said against
    # the appliance it was about.
    assert made.state is ConfigEntryState.LOADED
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, issue_id("local_unreachable", HAID)
    )
    assert issue is not None
    assert "403" in (issue.translation_placeholders or {})["reason"]


async def test_a_description_from_an_older_parser_is_thrown_away(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_storage: dict[str, Any],
) -> None:
    """A description saved before the parser understood the programme slots
    kept the programmes but not the slots, so selecting one failed with the
    appliance never having heard of the slot. A store written under an older
    version is dropped and asked for again rather than used half-read."""
    serve(aioclient_mock, [fixture("washer")])
    made = entry(hass)
    hass.config_entries.async_update_entry(
        made, data={**made.data, CONF_TRANSPORT: LOCAL}
    )
    # What an older release left behind: the programmes are there, the two
    # slots that say which is running or set are not.
    full = iddf.parse(MAPPING, DESCRIPTION)
    without_slots = {
        uid: one
        for uid, one in full.items()
        if one.kind not in ("activeProgram", "selectedProgram")
    }
    stale = local.Known(key="AAAA", iv=None, entries=without_slots)
    key = f"{DOMAIN}.{made.entry_id}.local"
    hass_storage[key] = {
        "version": 1,
        "minor_version": 1,
        "key": key,
        "data": {HAID: stale.as_stored()},
    }
    with (
        patch(
            "custom_components.homeconnect.api.HomeConnectAccount.keys",
            AsyncMock(return_value={HAID: {"key": "AAAA"}}),
        ),
        patch(
            "custom_components.homeconnect.api.HomeConnectAccount.description",
            AsyncMock(return_value=b"a zip"),
        ),
        patch.object(iddf, "unpack", lambda _archive: iddf.parse(MAPPING, DESCRIPTION)),
        patch.object(
            local, "unpack", lambda _archive: iddf.parse(MAPPING, DESCRIPTION)
        ),
        patch.object(Finder, "start", AsyncMock()),
        patch.object(Finder, "stop", AsyncMock()),
    ):
        await hass.config_entries.async_setup(made.entry_id)
        await hass.async_block_till_done()

    control = made.runtime_data.local
    assert control is not None
    # The slot the stale store lacked is back, so a programme can be selected.
    assert "BSH.Common.Root.SelectedProgram" in uids_by_key(control.entries(HAID))


async def test_one_unreadable_description_does_not_stop_the_rest(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """An appliance whose description will not read is skipped, not fatal.
    Letting it stop the setup would take local control of every other machine
    on the account with it, and leave the entry retrying for good."""
    serve(aioclient_mock, [fixture("washer")])
    made = entry(hass)
    hass.config_entries.async_update_entry(
        made, data={**made.data, CONF_TRANSPORT: LOCAL}
    )
    with (
        patch(
            "custom_components.homeconnect.api.HomeConnectAccount.keys",
            AsyncMock(return_value={HAID: {"key": "AAAA"}}),
        ),
        patch(
            "custom_components.homeconnect.api.HomeConnectAccount.description",
            AsyncMock(side_effect=HomeConnectError("this description will not read")),
        ),
        patch.object(Finder, "start", AsyncMock()),
        patch.object(Finder, "stop", AsyncMock()),
    ):
        await hass.config_entries.async_setup(made.entry_id)
        await hass.async_block_till_done()

    # The entry comes up rather than retrying, with nothing learnt locally.
    assert made.state is ConfigEntryState.LOADED
    control = made.runtime_data.local
    assert control is not None
    assert not control.knows(HAID)


async def test_an_account_that_publishes_no_key_says_why(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Not every appliance has a key kept for it. Saying so is the difference
    between a bug and a thing that cannot be done."""
    serve(aioclient_mock, [fixture("washer")])
    made = entry(hass)
    hass.config_entries.async_update_entry(
        made, data={**made.data, CONF_TRANSPORT: LOCAL}
    )
    with (
        patch(
            "custom_components.homeconnect.api.HomeConnectAccount.keys",
            AsyncMock(return_value={}),
        ),
        patch.object(Finder, "start", AsyncMock()),
        patch.object(Finder, "stop", AsyncMock()),
    ):
        await hass.config_entries.async_setup(made.entry_id)
        await hass.async_block_till_done()

    assert made.state is ConfigEntryState.LOADED
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, issue_id("local_unreachable", HAID)
    )
    assert issue is not None
    assert issue.translation_key == "local_unreachable"
    placeholders = issue.translation_placeholders or {}
    assert placeholders["name"] == "Washer"
    assert "no key" in placeholders["reason"]

    # Learnt on a later start, the appliance takes its repair away with it.
    await hass.config_entries.async_unload(made.entry_id)
    with (
        patch(
            "custom_components.homeconnect.api.HomeConnectAccount.keys",
            AsyncMock(return_value={HAID: {"key": "AAAA"}}),
        ),
        patch(
            "custom_components.homeconnect.api.HomeConnectAccount.description",
            AsyncMock(return_value=described_as(HAID)),
        ),
        patch.object(Finder, "start", AsyncMock()),
        patch.object(Finder, "stop", AsyncMock()),
    ):
        await hass.config_entries.async_setup(made.entry_id)
        await hass.async_block_till_done()
    assert made.runtime_data.local is not None
    assert made.runtime_data.local.knows(HAID)
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, issue_id("local_unreachable", HAID))
        is None
    )


async def test_a_key_that_does_not_read_is_that_appliance_alone(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Opening a link with it would fail the whole setup, so it is refused
    when it is learnt and said against the appliance, like a missing one."""
    serve(aioclient_mock, [fixture("washer")])
    made = entry(hass)
    hass.config_entries.async_update_entry(
        made, data={**made.data, CONF_TRANSPORT: LOCAL}
    )
    described = AsyncMock(return_value=described_as(HAID))
    with (
        patch(
            "custom_components.homeconnect.api.HomeConnectAccount.keys",
            AsyncMock(return_value={HAID: {"key": "a-key"}}),
        ),
        patch(
            "custom_components.homeconnect.api.HomeConnectAccount.description",
            described,
        ),
        patch.object(Finder, "start", AsyncMock()),
        patch.object(Finder, "stop", AsyncMock()),
        patch.object(Finder, "where", lambda _self, _haid: Where("host", 80)),
    ):
        await hass.config_entries.async_setup(made.entry_id)
        await hass.async_block_till_done()

    assert made.state is ConfigEntryState.LOADED
    control = made.runtime_data.local
    assert control is not None
    assert not control.knows(HAID)
    described.assert_not_awaited()
    issue = ir.async_get(hass).async_get_issue(
        DOMAIN, issue_id("local_unreachable", HAID)
    )
    assert issue is not None
    assert "does not read" in (issue.translation_placeholders or {})["reason"]


async def test_a_kept_key_that_does_not_read_is_asked_for_again(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_storage: dict[str, Any],
) -> None:
    serve(aioclient_mock, [fixture("washer")])
    made = entry(hass)
    hass.config_entries.async_update_entry(
        made, data={**made.data, CONF_TRANSPORT: LOCAL}
    )
    kept = local.Known(key="a-key", iv=None, entries=iddf.parse(MAPPING, DESCRIPTION))
    key = f"{DOMAIN}.{made.entry_id}.local"
    hass_storage[key] = {
        "version": STORE_VERSION,
        "minor_version": 1,
        "key": key,
        "data": {HAID: replace(kept, where=Where("host", 80)).as_stored()},
    }
    link = Stub()
    with (
        patch(
            "custom_components.homeconnect.api.HomeConnectAccount.keys",
            AsyncMock(return_value={HAID: {"key": "AAAA"}}),
        ),
        patch(
            "custom_components.homeconnect.api.HomeConnectAccount.description",
            AsyncMock(return_value=described_as(HAID)),
        ),
        patch.object(Finder, "start", AsyncMock()),
        patch.object(Finder, "stop", AsyncMock()),
        patch.object(local.LocalControl, "_make", _standing_in(link)),
    ):
        await hass.config_entries.async_setup(made.entry_id)
        await hass.async_block_till_done()

    assert made.state is ConfigEntryState.LOADED
    control = made.runtime_data.local
    assert control is not None
    assert control._known[HAID].key == "AAAA"

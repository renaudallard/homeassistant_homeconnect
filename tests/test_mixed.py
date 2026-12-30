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

"""An account reached directly where it can be and through the cloud otherwise.

The washer has a key on the account and has been found on the network before;
the oven has no key. Set to mixed, the washer is talked to directly and the
oven through the cloud; set to local, the oven is the one appliance left out,
and only it says so.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.homeconnect import iddf, local
from custom_components.homeconnect.auth import Tokens
from custom_components.homeconnect.const import (
    CLOUD,
    CONF_TRANSPORT,
    DOMAIN,
    LOCAL,
    MIXED,
)
from custom_components.homeconnect.coordinator import HomeConnectCoordinator
from custom_components.homeconnect.errors import (
    HomeConnectAuthError,
    HomeConnectConnectionError,
    HomeConnectRefused,
)
from custom_components.homeconnect.events import Event
from custom_components.homeconnect.finder import Finder, Where
from custom_components.homeconnect.http import issue_id
from custom_components.homeconnect.store import STORE_VERSION

from .common import described_as, entry, fixture, serve, state_of

WASHER = "BOSCH-WAV28MH0GB-1234567890AB"
OVEN = "SIEMENS-HB678GBS6B-FEDCBA987654"
DOOR = "BSH.Common.Status.DoorState"


# Where the washer was found on the network.
SEEN = Where("192.0.2.4", 443)


class Quiet:
    """A link to an appliance that never answers, and never tries to."""

    talking = False

    def start(self, _spawn: Any) -> None:
        return None

    async def stop(self) -> None:
        return None


async def _set_up(
    hass: HomeAssistant,
    mock: AiohttpClientMocker,
    storage: dict[str, Any],
    transport: str,
    placed: bool = True,
) -> MockConfigEntry:
    serve(mock, [fixture("washer"), fixture("oven")])
    made = entry(hass)
    hass.config_entries.async_update_entry(
        made, data={**made.data, CONF_TRANSPORT: transport}
    )
    if placed:
        # Learnt on an earlier start, and found on the network then.
        known = local.Known(
            key="AAAA",
            iv=None,
            entries=iddf.unpack(described_as(WASHER)),
            where=SEEN,
        )
        name = f"{DOMAIN}.{made.entry_id}.local"
        storage[name] = {
            "version": STORE_VERSION,
            "minor_version": 1,
            "key": name,
            "data": {WASHER: known.as_stored()},
        }
    with _standing_in():
        await hass.config_entries.async_setup(made.entry_id)
        await hass.async_block_till_done()
    return made


@contextmanager
def _standing_in() -> Iterator[None]:
    """The account answering for the washer alone, and links that stay quiet."""
    with (
        patch(
            "custom_components.homeconnect.api.HomeConnectAccount.keys",
            AsyncMock(return_value={WASHER: {"key": "AAAA"}}),
        ),
        patch(
            "custom_components.homeconnect.api.HomeConnectAccount.description",
            AsyncMock(return_value=described_as(WASHER)),
        ),
        patch.object(Finder, "start", AsyncMock()),
        patch.object(Finder, "stop", AsyncMock()),
        patch.object(local.LocalControl, "_make", lambda *_a: Quiet()),
        patch("custom_components.homeconnect.HomeConnectStream.start"),
    ):
        yield


@pytest.fixture
async def mixed(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_storage: dict[str, Any],
) -> MockConfigEntry:
    return await _set_up(hass, aioclient_mock, hass_storage, MIXED)


async def test_each_appliance_says_which_way_it_is_reached(
    hass: HomeAssistant, mixed: MockConfigEntry
) -> None:
    assert mixed.state is ConfigEntryState.LOADED
    assert state_of(hass, "sensor.washer_transport") == "local"
    assert state_of(hass, "sensor.oven_transport") == "cloud"
    # Read through the cloud, the oven has what the cloud says about it.
    assert state_of(hass, "sensor.oven_operation_state") != "unavailable"


async def test_an_appliance_reached_through_the_cloud_is_nothing_to_repair(
    hass: HomeAssistant, mixed: MockConfigEntry
) -> None:
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, issue_id("local_unreachable", OVEN)) is None


async def test_both_ways_run_side_by_side(
    hass: HomeAssistant, mixed: MockConfigEntry
) -> None:
    assert mixed.runtime_data.local is not None
    assert mixed.runtime_data.stream is not None


async def test_a_change_goes_the_way_its_appliance_is_reached(
    hass: HomeAssistant, mixed: MockConfigEntry
) -> None:
    coordinator = mixed.runtime_data.coordinator
    written = AsyncMock()
    sent = AsyncMock()
    with (
        patch.object(mixed.runtime_data.local, "write", written),
        patch.object(coordinator.api, "set_setting", sent),
    ):
        await coordinator.apply_setting(WASHER, "BSH.Common.Setting.ChildLock", True)
        await coordinator.apply_setting(OVEN, "BSH.Common.Setting.ChildLock", True)
    written.assert_awaited_once_with(WASHER, "BSH.Common.Setting.ChildLock", True)
    sent.assert_awaited_once_with(OVEN, "BSH.Common.Setting.ChildLock", True)


async def test_the_cloud_stream_only_speaks_for_the_cloud_appliances(
    hass: HomeAssistant, mixed: MockConfigEntry
) -> None:
    """The washer's own connection says it first, and the cloud's later
    account would undo it."""
    coordinator = mixed.runtime_data.coordinator
    opened = {"key": DOOR, "value": "BSH.Common.EnumType.DoorState.Open"}
    for haid in (WASHER, OVEN):
        coordinator.apply(Event("STATUS", haid, {"items": [opened]}))
    assert DOOR not in coordinator.data[WASHER].status
    assert coordinator.data[OVEN].status[DOOR].value == opened["value"]


async def test_what_one_says_while_the_rest_is_read_is_kept(
    hass: HomeAssistant, mixed: MockConfigEntry
) -> None:
    """A poll takes as long as the cloud does over its appliances, and one
    reached directly goes on meanwhile."""
    coordinator = mixed.runtime_data.coordinator
    control = coordinator.local
    link = control._links[WASHER]
    link.talking = True
    coordinator.set_talking(WASHER, True)
    # 0x0108 is the selected programme slot, 0x0109 the one programme there is.
    coordinator.apply_locally(WASHER, {0x0108: 0x0109})

    async def emptying_the_slot() -> None:
        coordinator.apply_locally(WASHER, {0x0108: 0})

    with patch.object(coordinator, "_save_models", emptying_the_slot):
        await coordinator.async_refresh()
    assert coordinator.data[WASHER].selected is None
    assert coordinator.data[WASHER].connected

    async def going() -> None:
        link.talking = False
        coordinator.set_talking(WASHER, False)

    with patch.object(coordinator, "_save_models", going):
        await coordinator.async_refresh()
    assert not coordinator.data[WASHER].connected


async def test_a_refusal_while_the_rest_is_read_is_not_lost(
    hass: HomeAssistant, mixed: MockConfigEntry
) -> None:
    """The poll carries over what is on show, which is the choice until the
    appliance has turned it down."""
    coordinator = mixed.runtime_data.coordinator
    decided = asyncio.Event()

    async def deciding(*_asked: Any, **_more: Any) -> None:
        await decided.wait()
        raise HomeConnectRefused("code 526")

    async def refusing() -> None:
        decided.set()
        with pytest.raises(HomeConnectRefused):
            await choosing

    with patch.object(coordinator.local, "program", deciding):
        choosing = hass.async_create_task(
            coordinator.select_program(WASHER, "Cooking.Hob.Program.PowerLevel")
        )
        await asyncio.sleep(0)
        assert coordinator.data[WASHER].selected is not None
        with patch.object(coordinator, "_save_models", refusing):
            await coordinator.async_refresh()
    assert coordinator.data[WASHER].selected is None


async def test_two_of_one_model_reached_both_ways_keep_their_own_description(
    hass: HomeAssistant, mixed: MockConfigEntry
) -> None:
    """What was learnt for one reached directly is not what the cloud says
    about the same model, so neither overwrites the other."""
    coordinator = mixed.runtime_data.coordinator
    described = {"enumber": "SAME/01"}
    cloud = coordinator._model(OVEN, described, False)
    direct = coordinator._model(WASHER, described, True)
    assert cloud is not direct
    assert coordinator._model(OVEN, described, False) is cloud


async def test_set_to_local_the_appliance_without_a_key_is_the_only_one_affected(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_storage: dict[str, Any],
) -> None:
    made = await _set_up(hass, aioclient_mock, hass_storage, LOCAL)
    assert made.state is ConfigEntryState.LOADED
    assert made.runtime_data.stream is None
    assert state_of(hass, "sensor.oven_transport") == "local"
    issues = ir.async_get(hass)
    assert (
        issues.async_get_issue(DOMAIN, issue_id("local_unreachable", OVEN)) is not None
    )
    assert issues.async_get_issue(DOMAIN, issue_id("local_unreachable", WASHER)) is None
    # Not also told to get it talking to the cloud, which it never would here.
    assert issues.async_get_issue(DOMAIN, issue_id("never_answered", OVEN)) is None
    assert made.runtime_data.local is not None
    assert made.runtime_data.local.knows(WASHER)


async def test_one_never_found_on_the_network_stays_on_the_cloud(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_storage: dict[str, Any],
) -> None:
    """A key says nothing about whether the appliance can be reached from
    here, and the cloud can reach it meanwhile."""
    await _set_up(hass, aioclient_mock, hass_storage, MIXED, placed=False)
    assert state_of(hass, "sensor.washer_transport") == "cloud"
    assert state_of(hass, "sensor.washer_operation_state") != "unavailable"


async def test_turning_up_on_the_network_takes_it_over(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_storage: dict[str, Any],
) -> None:
    """Where it is gets written down before setting up again, or it would
    be on the cloud again afterwards and found again, over and over."""
    made = await _set_up(hass, aioclient_mock, hass_storage, MIXED, placed=False)
    control = made.runtime_data.local
    reloaded = []
    with (
        patch.object(
            control._finder, "where", lambda haid: SEEN if haid == WASHER else None
        ),
        patch.object(
            hass.config_entries,
            "async_schedule_reload",
            lambda entry_id: reloaded.append(entry_id),
        ),
    ):
        control._look_again()
        await hass.async_block_till_done()
        # Heard again before the reload, it is not announced twice.
        control._look_again()
        await hass.async_block_till_done()
    assert reloaded == [made.entry_id]
    stored = hass_storage[f"{DOMAIN}.{made.entry_id}.local"]["data"][WASHER]
    assert stored["host"] == SEEN.host
    # And until then the cloud still has it.
    assert state_of(hass, "sensor.washer_transport") == "cloud"


async def test_setting_up_again_loses_neither_what_was_heard_nor_what_is_learnt(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_storage: dict[str, Any],
) -> None:
    """A new address waits a while to be written down. Left waiting, it was
    not there to be read back, and was then written over what had been learnt
    since, which could be the key of an appliance."""
    made = await _set_up(hass, aioclient_mock, hass_storage, LOCAL)
    control = made.runtime_data.local
    assert not control.knows(OVEN)
    name = f"{DOMAIN}.{made.entry_id}.local"
    moved = Where("192.0.2.77", 443)
    both = {WASHER: {"key": "AAAA"}, OVEN: {"key": "BBBB"}}
    with (
        _standing_in(),
        patch(
            "custom_components.homeconnect.api.HomeConnectAccount.keys",
            AsyncMock(return_value=both),
        ),
    ):
        with patch.object(
            control._finder, "where", lambda haid: moved if haid == WASHER else None
        ):
            control._look_again()
            await hass.async_block_till_done()
        assert hass_storage[name]["data"][WASHER]["host"] == SEEN.host

        await hass.config_entries.async_reload(made.entry_id)
        await hass.async_block_till_done()
        after = made.runtime_data.local
        assert after is not control
        assert after._known[WASHER].where == moved
        assert after.knows(OVEN)

        async_fire_time_changed(
            hass, dt_util.utcnow() + timedelta(seconds=local.REMEMBER_AFTER + 1)
        )
        await hass.async_block_till_done()
    kept = hass_storage[name]["data"]
    assert {haid: (one["key"], one["host"]) for haid, one in kept.items()} == {
        WASHER: ("AAAA", moved.host),
        OVEN: ("BBBB", None),
    }


@pytest.mark.parametrize("heard", [False, True])
async def test_stopping_writes_down_only_what_was_put_off(
    hass: HomeAssistant, heard: bool
) -> None:
    """Even where the store has begun to write it, since setting up again
    does not wait for the store."""
    store = MagicMock(async_save=AsyncMock())
    control = local.LocalControl(
        hass, object(), object(), store, lambda *_a: None, lambda *_a: None
    )
    control._known = {WASHER: local.Known(key="AAAA", iv=None, entries={}, where=SEEN)}
    moved = Where("192.0.2.77", 443)
    with (
        _standing_in(),
        patch.object(control._finder, "where", lambda _haid: moved if heard else None),
    ):
        await control.start(lambda work: work.close())
        if heard:
            store.async_delay_save.call_args.args[0]()
        await control.stop()
    if heard:
        store.async_save.assert_awaited_once_with(control._stored())
        assert control._stored()[WASHER]["host"] == moved.host
    else:
        store.async_save.assert_not_awaited()


async def test_the_cloud_going_down_takes_only_its_appliances_with_it(
    hass: HomeAssistant, mixed: MockConfigEntry
) -> None:
    """What a cloud appliance said last is not shown as current while the
    cloud cannot be read, and the entry does not fail over it."""
    coordinator = mixed.runtime_data.coordinator
    assert state_of(hass, "sensor.oven_operation_state") != "unavailable"
    down = AsyncMock(side_effect=HomeConnectConnectionError("unreachable"))
    with patch.object(coordinator.api, "appliances", down):
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert coordinator.last_update_success
    assert state_of(hass, "sensor.oven_operation_state") == "unavailable"
    assert state_of(hass, "sensor.washer_transport") == "local"

    # Back up, it is back.
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert state_of(hass, "sensor.oven_operation_state") != "unavailable"


async def test_removing_the_account_takes_its_repairs_away(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_storage: dict[str, Any],
) -> None:
    made = await _set_up(hass, aioclient_mock, hass_storage, LOCAL)
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id("never_answered", WASHER),
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="never_answered",
    )
    issues = ir.async_get(hass)
    assert (
        issues.async_get_issue(DOMAIN, issue_id("local_unreachable", OVEN)) is not None
    )

    await hass.config_entries.async_remove(made.entry_id)
    await hass.async_block_till_done()

    assert not [issue for domain, issue in issues.issues if domain == DOMAIN]


async def test_an_appliance_unpaired_takes_its_repair_away(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_storage: dict[str, Any],
) -> None:
    made = await _set_up(hass, aioclient_mock, hass_storage, LOCAL)
    issues = ir.async_get(hass)
    of_the_oven = issue_id("local_unreachable", OVEN)
    assert issues.async_get_issue(DOMAIN, of_the_oven) is not None

    aioclient_mock.clear_requests()
    serve(aioclient_mock, [fixture("washer")])
    await made.runtime_data.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert issues.async_get_issue(DOMAIN, of_the_oven) is None


async def test_removing_the_account_takes_what_was_learnt_away(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_storage: dict[str, Any],
) -> None:
    """The keys to its appliances above all, and nothing of another account."""

    def kept() -> set[str]:
        return {name for name in hass_storage if name.startswith(f"{DOMAIN}.")}

    made = await _set_up(hass, aioclient_mock, hass_storage, MIXED)
    others = {f"{DOMAIN}.another.local", f"{DOMAIN}.another.models"}
    for name in others:
        hass_storage[name] = {"version": STORE_VERSION, "key": name, "data": {}}
    of_this = {f"{DOMAIN}.{made.entry_id}.{kind}" for kind in ("local", "models")}
    assert kept() == of_this | others

    # An address heard just before is not written down afterwards either.
    control = made.runtime_data.local
    moved = Where("192.0.2.77", 443)
    with (
        _standing_in(),
        patch.object(
            control._finder, "where", lambda haid: moved if haid == WASHER else None
        ),
    ):
        control._look_again()
        await hass.config_entries.async_remove(made.entry_id)
        async_fire_time_changed(
            hass, dt_util.utcnow() + timedelta(seconds=local.REMEMBER_AFTER + 1)
        )
        await hass.async_block_till_done()
    assert kept() == others


@pytest.mark.parametrize("gone", [False, True])
async def test_a_read_still_under_way_leaves_what_is_kept_alone(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_storage: dict[str, Any],
    gone: bool,
) -> None:
    """One asked for as the stream drops is not the entry's own, so unloading
    does not end it. Its older findings are not to replace what the next setup
    stored, nor to come back after the account has gone."""
    made = await _set_up(hass, aioclient_mock, hass_storage, CLOUD, placed=False)
    old = made.runtime_data.coordinator
    listed = await old.api.appliances()
    # Never answered and never described, which is what has a repair.
    silent = {"haId": "BOSCH-HNG6764S6-000000000000", "connected": False}
    answered = asyncio.Event()

    async def late() -> list[dict[str, Any]]:
        await answered.wait()
        return [*listed, silent]

    def kept() -> dict[str, Any]:
        return {name: hass_storage[name] for name in hass_storage if DOMAIN in name}

    name = f"{DOMAIN}.{made.entry_id}.models"
    with _standing_in(), patch.object(old.api, "appliances", late):
        old.set_streaming(True)
        old.set_streaming(False)
        if gone:
            await hass.config_entries.async_remove(made.entry_id)
        else:
            await hass.config_entries.async_reload(made.entry_id)
            hass_storage[name]["data"]["learnt since"] = {}
        before = kept()
        answered.set()
        await hass.async_block_till_done()
    assert kept() == before
    assert (name in before) is not gone
    issues = ir.async_get(hass).issues
    assert not [issue for domain, issue in issues if domain == DOMAIN]


@pytest.mark.parametrize("signed_in_since", [True, False])
async def test_a_renewal_that_outlives_a_reload_does_not_replace_a_newer_one(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_storage: dict[str, Any],
    signed_in_since: bool,
) -> None:
    """The next setup goes by what is stored, so the newest is to stay there.
    With nothing newer, what was renewed is not thrown away."""
    made = await _set_up(hass, aioclient_mock, hass_storage, CLOUD, placed=False)
    old = made.runtime_data.api
    old._tokens = replace(old._tokens, expires_at=0.0)
    asked, given = asyncio.Event(), asyncio.Event()

    async def renew(*_asked: Any) -> Tokens:
        asked.set()
        await given.wait()
        return Tokens("late", "late too", 9e9)

    with _standing_in(), patch("custom_components.homeconnect.auth.renew", renew):
        late = hass.async_create_task(old.headers())
        await asked.wait()
        if signed_in_since:
            hass.config_entries.async_update_entry(
                made, data={**made.data, "access_token": "newer"}
            )
        await hass.config_entries.async_reload(made.entry_id)
        given.set()
        await late
        stored = "newer" if signed_in_since else "late"
        assert made.data["access_token"] == stored

        # The setup there now stores what it renews, whatever is there.
        now = made.runtime_data.api
        assert now is not old
        await now._store(Tokens("renewed", "renewed too", 9e9))
    assert made.data["access_token"] == "renewed"


@pytest.mark.parametrize("at", ["appliances", "status"])
async def test_a_refusal_after_a_reload_does_not_ask_to_sign_in_again(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_storage: dict[str, Any],
    at: str,
) -> None:
    """The entry may have been signed in to anew since. Where it has not, the
    setup there now is refused as well and asks."""
    made = await _set_up(hass, aioclient_mock, hass_storage, CLOUD, placed=False)
    old = made.runtime_data.coordinator
    asked, answered = asyncio.Event(), asyncio.Event()

    async def refused(*_asked: Any) -> Any:
        asked.set()
        await answered.wait()
        raise HomeConnectAuthError("rejected the access token")

    with _standing_in(), patch.object(old.api, at, refused):
        late = hass.async_create_task(old.async_refresh())
        await asked.wait()
        await hass.config_entries.async_reload(made.entry_id)
        answered.set()
        await late
        await hass.async_block_till_done()
        assert not hass.config_entries.flow.async_progress()

        now = made.runtime_data.coordinator
        with patch.object(now.api, at, refused):
            await now.async_refresh()
            await hass.async_block_till_done()
        assert len(hass.config_entries.flow.async_progress()) == 1


async def test_a_setup_that_fails_late_is_unloaded_as_well(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_storage: dict[str, Any],
) -> None:
    """The stream is up by then, and may have dropped and asked for a read."""
    with (
        patch.object(local.LocalControl, "start", AsyncMock(side_effect=OSError)),
        patch.object(HomeConnectCoordinator, "stop_settling") as stopped,
    ):
        made = await _set_up(hass, aioclient_mock, hass_storage, MIXED)
    assert made.state is ConfigEntryState.SETUP_ERROR
    stopped.assert_called_once_with()


async def test_nothing_is_looked_at_again_once_unloaded(
    hass: HomeAssistant, mixed: MockConfigEntry
) -> None:
    """A change still on its way as the entry goes would arrange for it."""
    coordinator = mixed.runtime_data.coordinator
    taken = asyncio.Event()
    with patch.object(coordinator.api, "send_command", lambda *_a: taken.wait()):
        sending = hass.async_create_task(coordinator.send_command(OVEN, "a"))
        await asyncio.sleep(0)
        await hass.config_entries.async_unload(mixed.entry_id)
        taken.set()
        await sending
    assert coordinator._settling == {}


@pytest.mark.parametrize(("transport", "level"), [(LOCAL, "WARNING"), (MIXED, "INFO")])
async def test_an_appliance_without_a_key_is_only_a_warning_where_it_is_lost(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_storage: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
    transport: str,
    level: str,
) -> None:
    """Set to mixed, the oven being on the cloud is what was asked for, and
    a warning at every start would be a warning about nothing."""
    caplog.set_level(logging.DEBUG, logger="custom_components.homeconnect")
    await _set_up(hass, aioclient_mock, hass_storage, transport)
    said = [
        record.levelname
        for record in caplog.records
        if "is not reached directly" in record.getMessage()
    ]
    assert said == [level]
    # Learning itself says it only quietly, leaving how loudly to the setup.
    assert not [
        record
        for record in caplog.records
        if record.name.endswith(".local") and record.levelname == "WARNING"
    ]


async def test_the_report_says_which_way_each_appliance_is_reached(
    hass: HomeAssistant, mixed: MockConfigEntry
) -> None:
    from custom_components.homeconnect.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    report = await async_get_config_entry_diagnostics(hass, mixed)
    reached = {one["type"]: one["reached"] for one in report["appliances"]}
    assert reached == {"Washer": "local", "Oven": "cloud"}


async def test_one_reached_directly_being_unpaired_is_still_heard(
    hass: HomeAssistant, mixed: MockConfigEntry
) -> None:
    """Its own connection cannot say it has been taken off the account, so
    that one the cloud's stream is listened to for."""
    coordinator = mixed.runtime_data.coordinator
    refreshed = AsyncMock()
    with patch.object(coordinator, "async_request_refresh", refreshed):
        coordinator.apply(Event("DEPAIRED", WASHER, {}))
        await hass.async_block_till_done()
    refreshed.assert_awaited_once()


async def test_what_local_mode_described_is_not_what_the_cloud_uses(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_storage: dict[str, Any],
) -> None:
    """Before local descriptions had a key of their own, local mode kept
    them under the plain model number, and moving to the cloud took them as
    already asked. A store from then is dropped once, and asked again."""
    serve(aioclient_mock, [fixture("washer")])
    made = entry(hass)
    name = f"{DOMAIN}.{made.entry_id}.models"
    hass_storage[name] = {
        "version": STORE_VERSION,
        "minor_version": 1,
        "key": name,
        "data": {
            "WAV28MH0GB/01": {
                "settings": {},
                "commands": ["BSH.Common.Command.AbortProgram"],
                "options": {},
                "described": True,
            }
        },
    }
    await hass.config_entries.async_setup(made.entry_id)
    await hass.async_block_till_done()
    model = made.runtime_data.coordinator.data[WASHER].model
    assert "BSH.Common.Command.PauseProgram" in model.commands
    assert "BSH.Common.Command.AbortProgram" not in model.commands


async def test_a_repair_does_not_name_the_appliance(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_storage: dict[str, Any],
) -> None:
    """Every repair goes into a diagnostics download as it is, id and all,
    and the appliance id is kept out of everything else there."""
    await _set_up(hass, aioclient_mock, hass_storage, LOCAL)
    ours = [issue for (domain, issue) in ir.async_get(hass).issues if domain == DOMAIN]
    assert ours
    for issue in ours:
        assert OVEN not in issue
        assert OVEN.split("-")[-1] not in issue


async def test_a_repair_filed_under_the_appliance_id_is_taken_away(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_storage: dict[str, Any],
) -> None:
    """Older releases named their repairs after the appliance, and nothing
    files one under that name any more to clear it."""
    for kind in ("never_answered", "local_unreachable"):
        ir.async_create_issue(
            hass,
            DOMAIN,
            f"{kind}_{OVEN}",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=kind,
        )
    await _set_up(hass, aioclient_mock, hass_storage, MIXED)
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, f"never_answered_{OVEN}") is None
    assert issues.async_get_issue(DOMAIN, f"local_unreachable_{OVEN}") is None


async def test_an_appliance_kept_on_the_cloud_is_reached_that_way(
    hass: HomeAssistant, mixed: MockConfigEntry
) -> None:
    """One that is reachable and misbehaves there is the case: the washer has
    a key and was found, and is sent through the cloud all the same."""
    assert state_of(hass, "sensor.washer_transport") == "local"
    made: list[str] = []

    def making(_self: Any, haid: str, *_rest: Any) -> Quiet:
        made.append(haid)
        return Quiet()

    with _standing_in(), patch.object(local.LocalControl, "_make", making):
        flow = await hass.config_entries.options.async_init(mixed.entry_id)
        assert flow["type"] is FlowResultType.FORM
        schema = flow["data_schema"]
        assert schema is not None
        offered = schema.schema["on_the_cloud"].config["options"]
        assert {one["label"] for one in offered} == {"Washer", "Oven"}
        # An address given as well does not bring it back.
        done = await hass.config_entries.options.async_configure(
            flow["flow_id"],
            {"on_the_cloud": [WASHER], "hosts": {"Washer": "192.0.2.9"}},
        )
        await hass.async_block_till_done()
    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert mixed.state is ConfigEntryState.LOADED
    assert state_of(hass, "sensor.washer_transport") == "cloud"
    assert state_of(hass, "sensor.washer_operation_state") != "unavailable"
    assert made == []

    # Found on the network, it is not taken over either.
    control = mixed.runtime_data.local
    reloaded: list[str] = []
    with (
        patch.object(control._finder, "where", lambda _haid: SEEN),
        patch.object(hass.config_entries, "async_schedule_reload", reloaded.append),
    ):
        control._look_again()
        await hass.async_block_till_done()
    assert reloaded == []
    assert made == []


async def _configure(
    hass: HomeAssistant, made: MockConfigEntry, given: dict[str, Any]
) -> dict[str, Where]:
    """Save the options, and say what was opened where once it is back up."""
    opened: dict[str, Where] = {}

    def making(_self: Any, haid: str, _known: Any, where: Where) -> Quiet:
        assert haid not in opened
        opened[haid] = where
        return Quiet()

    with _standing_in(), patch.object(local.LocalControl, "_make", making):
        flow = await hass.config_entries.options.async_init(made.entry_id)
        done = await hass.config_entries.options.async_configure(flow["flow_id"], given)
        await hass.async_block_till_done()
    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert made.state is ConfigEntryState.LOADED
    return opened


async def _suggested(hass: HomeAssistant, made: MockConfigEntry) -> dict[str, Any]:
    """The addresses the form opens with, by the name of each field."""
    flow = await hass.config_entries.options.async_init(made.entry_id)
    schema = flow["data_schema"]
    assert schema is not None
    hass.config_entries.options.async_abort(flow["flow_id"])
    return {
        str(name): (name.description or {}).get("suggested_value")
        for name in schema.schema["hosts"].schema.schema
    }


async def test_local_has_addresses_to_give_and_no_cloud_to_keep_one_on(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_storage: dict[str, Any],
) -> None:
    """Local never sends an appliance through the cloud. What was chosen while
    the entry was mixed is kept for when it is again."""
    made = await _set_up(hass, aioclient_mock, hass_storage, LOCAL, placed=False)
    hass.config_entries.async_update_entry(made, options={"on_the_cloud": [OVEN]})
    flow = await hass.config_entries.options.async_init(made.entry_id)
    assert flow["type"] is FlowResultType.FORM
    schema = flow["data_schema"]
    assert schema is not None
    assert set(schema.schema) == {"hosts"}
    hass.config_entries.options.async_abort(flow["flow_id"])

    opened = await _configure(hass, made, {"hosts": {"Washer": "washer.lan"}})
    assert opened == {WASHER: Where("washer.lan")}
    assert made.options == {"on_the_cloud": [OVEN], "hosts": {WASHER: "washer.lan"}}


async def test_the_cloud_has_nothing_to_set_for_one_appliance(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_storage: dict[str, Any],
) -> None:
    made = await _set_up(hass, aioclient_mock, hass_storage, CLOUD, placed=False)
    flow = await hass.config_entries.options.async_init(made.entry_id)
    assert flow["type"] is FlowResultType.ABORT
    assert flow["reason"] == "only_directly"


async def test_an_address_given_reaches_one_never_found(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_storage: dict[str, Any],
) -> None:
    """An announcement does not cross from one network to another, so an
    appliance on another one stays on the cloud until it is given an address,
    and goes back there once the address is taken away."""
    made = await _set_up(hass, aioclient_mock, hass_storage, MIXED, placed=False)
    assert state_of(hass, "sensor.washer_transport") == "cloud"

    # The oven has no key, so an address for it changes nothing.
    opened = await _configure(
        hass, made, {"hosts": {"Washer": " 192.0.2.9 ", "Oven": "192.0.2.8"}}
    )
    assert opened == {WASHER: Where("192.0.2.9")}
    assert state_of(hass, "sensor.washer_transport") == "local"
    assert state_of(hass, "sensor.oven_transport") == "cloud"
    assert await _suggested(hass, made) == {"Oven": "192.0.2.8", "Washer": "192.0.2.9"}

    # An empty field is no address, the same as one left out.
    assert await _configure(hass, made, {"hosts": {"Washer": " "}}) == {}
    assert made.options["hosts"] == {}
    assert state_of(hass, "sensor.washer_transport") == "cloud"


async def test_an_address_given_stands_whatever_the_appliance_announces(
    hass: HomeAssistant, mixed: MockConfigEntry, hass_storage: dict[str, Any]
) -> None:
    opened = await _configure(hass, mixed, {"hosts": {"Washer": "fd00::9"}})
    assert opened == {WASHER: Where("fd00::9")}

    control = mixed.runtime_data.local
    assert control is not None
    held = control._links[WASHER]
    moved = Where("192.0.2.77", 443)
    reloaded: list[str] = []
    with (
        patch.object(control._finder, "where", lambda _haid: moved),
        patch.object(control, "_make", lambda *_a: Quiet()),
        patch.object(hass.config_entries, "async_schedule_reload", reloaded.append),
    ):
        control._look_again()
        await hass.async_block_till_done()
    assert control._links[WASHER] is held
    assert control._known[WASHER].where == SEEN
    assert reloaded == []

    # Where it was found is kept apart, and is what it goes back to.
    stored = hass_storage[f"{DOMAIN}.{mixed.entry_id}.local"]["data"][WASHER]
    assert stored["host"] == SEEN.host
    assert await _configure(hass, mixed, {"hosts": {}}) == {WASHER: SEEN}


@pytest.mark.parametrize(
    "host",
    ["http://192.0.2.9", "192.0.2.9:443", "[fd00::9]", "192.0.2", "my washer", "a/b"],
)
async def test_what_is_not_an_address_is_refused(
    hass: HomeAssistant, mixed: MockConfigEntry, host: str
) -> None:
    """The form comes back as it was filled in, saying which one it is."""
    options = hass.config_entries.options
    flow = await options.async_init(mixed.entry_id)
    again = await options.async_configure(
        flow["flow_id"],
        {"on_the_cloud": [OVEN], "hosts": {"Oven": "192.0.2.8", "Washer": host}},
    )
    assert again["type"] is FlowResultType.FORM
    assert again["errors"] == {"hosts": "invalid_host"}
    assert again["description_placeholders"] == {"name": "Washer", "host": host}
    schema = again["data_schema"]
    assert schema is not None
    typed = {str(key): key.description for key in schema.schema["hosts"].schema.schema}
    assert typed == {
        "Oven": {"suggested_value": "192.0.2.8"},
        "Washer": {"suggested_value": host},
    }
    chosen = next(key for key in schema.schema if key == "on_the_cloud")
    assert chosen.description == {"suggested_value": [OVEN]}
    assert mixed.options == {}

    with _standing_in():
        done = await options.async_configure(
            flow["flow_id"], {"hosts": {"Washer": "192.0.2.9"}}
        )
        await hass.async_block_till_done()
    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert mixed.options == {"on_the_cloud": [], "hosts": {WASHER: "192.0.2.9"}}


async def test_one_gone_from_the_account_is_not_put_back_on_the_form(
    hass: HomeAssistant, mixed: MockConfigEntry
) -> None:
    """The form no longer offers it, so it would be refused when sent back."""
    hass.config_entries.async_update_entry(
        mixed,
        options={"on_the_cloud": ["GONE", OVEN], "hosts": {"GONE": "192.0.2.7"}},
    )
    flow = await hass.config_entries.options.async_init(mixed.entry_id)
    schema = flow["data_schema"]
    assert schema is not None
    chosen = next(key for key in schema.schema if key == "on_the_cloud")
    assert chosen.description == {"suggested_value": [OVEN]}
    hass.config_entries.options.async_abort(flow["flow_id"])
    assert await _suggested(hass, mixed) == {"Oven": None, "Washer": None}

    await _configure(hass, mixed, {"on_the_cloud": [OVEN], "hosts": {}})
    assert mixed.options == {"on_the_cloud": [OVEN], "hosts": {}}


async def test_an_address_goes_to_the_appliance_it_was_typed_for(
    hass: HomeAssistant, mixed: MockConfigEntry
) -> None:
    """The fields go by the names of the appliances, and two of them can have
    the same one, or a new one by the time the form is sent."""
    registry = dr.async_get(hass)
    devices = {
        haid: device.id
        for device in dr.async_entries_for_config_entry(registry, mixed.entry_id)
        for _domain, haid in device.identifiers
    }
    for device_id in devices.values():
        registry.async_update_device(device_id, name_by_user="Kitchen")
    options = hass.config_entries.options
    flow = await options.async_init(mixed.entry_id)
    registry.async_update_device(devices[WASHER], name_by_user="Laundry")
    with _standing_in():
        await options.async_configure(
            flow["flow_id"],
            {
                "hosts": {
                    f"Kitchen ({OVEN})": "192.0.2.8",
                    f"Kitchen ({WASHER})": "192.0.2.9",
                }
            },
        )
        await hass.async_block_till_done()
    assert mixed.options["hosts"] == {OVEN: "192.0.2.8", WASHER: "192.0.2.9"}
    assert await _suggested(hass, mixed) == {
        "Kitchen": "192.0.2.8",
        "Laundry": "192.0.2.9",
    }


@pytest.mark.parametrize(
    ("iv", "host", "url"),
    [
        (None, "192.0.2.9", "wss://192.0.2.9:443/homeconnect"),
        (None, "fd00::9", "wss://[fd00::9]:443/homeconnect"),
        ("AAAAAAAAAAAAAAAAAAAAAA", "oven.lan", "ws://oven.lan:80/homeconnect"),
    ],
)
async def test_an_address_given_is_opened_on_the_usual_port(
    hass: HomeAssistant, mixed: MockConfigEntry, iv: str | None, host: str, url: str
) -> None:
    """An appliance names its port when it announces itself, and nobody else
    does, so it goes by which of the two sorts the appliance is."""
    control = mixed.runtime_data.local
    assert control is not None
    known = local.Known(key="AAAA", iv=iv, entries={})
    assert control._make(WASHER, known, Where(host)).url == url


@pytest.mark.parametrize("answering", ["yes", "no", "never"])
async def test_a_description_kept_before_is_renewed_and_nothing_else_is_lost(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_storage: dict[str, Any],
    answering: str,
) -> None:
    """The account cannot say where an appliance is, and one that is quiet
    could not be found again. An account that is down keeps nobody waiting."""
    serve(aioclient_mock, [fixture("washer")])
    made = entry(hass)
    hass.config_entries.async_update_entry(
        made, data={**made.data, CONF_TRANSPORT: LOCAL}
    )
    kept = local.Known(
        key="AAAA", iv=None, entries=iddf.unpack(described_as(WASHER)), where=SEEN
    ).as_stored()
    # As a release that did not note it wrote it down.
    for one in kept["entries"].values():
        del one["validated"]
    name = f"{DOMAIN}.{made.entry_id}.local"
    hass_storage[name] = {
        "version": STORE_VERSION,
        "minor_version": 1,
        "key": name,
        "data": {WASHER: kept},
    }

    async def description(_haid: str) -> bytes:
        if answering == "no":
            raise HomeConnectConnectionError("503")
        if answering == "never":
            await asyncio.Event().wait()
        return described_as(WASHER)

    account = "custom_components.homeconnect.api.HomeConnectAccount"
    with (
        _standing_in(),
        patch(f"{account}.keys", AsyncMock()) as keys,
        patch(f"{account}.description", side_effect=description) as asked,
        # Only the service that never answers is given up on, however busy
        # the machine running this is.
        patch.object(local, "RENEWING", 0.01 if answering == "never" else 30),
    ):
        await hass.config_entries.async_setup(made.entry_id)
        await hass.async_block_till_done()
        assert made.state is ConfigEntryState.LOADED
        assert asked.call_count == 1
        keys.assert_not_called()
        control = made.runtime_data.local
        assert control._known[WASHER].where == SEEN
        assert WASHER in control._links
        stored = hass_storage[name]["data"][WASHER]
        assert (stored["key"], stored["host"]) == ("AAAA", SEEN.host)
        assert len(stored["entries"]) == len(kept["entries"])
        assert control.wants_every_option(WASHER, start=True)
        assert control.wants_every_option(WASHER, start=False) is (answering == "yes")

        # Asked again at the next start, unless it is up to date.
        await hass.config_entries.async_reload(made.entry_id)
        await hass.async_block_till_done()
        assert asked.call_count == (1 if answering == "yes" else 2)


async def test_descriptions_are_renewed_side_by_side(hass: HomeAssistant) -> None:
    """One after the other, a service that hangs would cost its wait for each.
    One that is not to be had keeps nobody else from theirs."""
    found = iddf.unpack(described_as(WASHER))
    old = {uid: replace(one, validated=None) for uid, one in found.items()}
    broken = "BOSCH-HNG6764S6-000000000000"
    all_asked = asyncio.Barrier(3)

    async def description(haid: str) -> bytes:
        await all_asked.wait()
        if haid == OVEN:
            raise HomeConnectConnectionError("503")
        return described_as(haid)[: 500 if haid == broken else None]

    store = MagicMock(async_save=AsyncMock())
    control = local.LocalControl(
        hass,
        object(),
        MagicMock(description=description),
        store,
        lambda *_a: None,
        lambda *_a: None,
    )
    kept = local.Known(key="AAAA", iv="BBBB", entries=old, where=SEEN)
    control._known = dict.fromkeys((WASHER, OVEN, broken), kept)
    with patch.object(local, "RENEWING", 5):
        assert await control.learn([WASHER, OVEN, broken]) == {}
    assert control._known == {
        WASHER: replace(kept, entries=found),
        OVEN: kept,
        broken: kept,
    }
    assert not control._known[WASHER].outdated
    assert store.async_save.await_args.args[0] == control._stored()

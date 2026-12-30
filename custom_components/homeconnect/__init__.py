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

"""Home Connect appliance integration.

An entry owns one Home Connect account and the appliances on it. The token
pair lives in the entry rather than in memory, and a renewed one is written
back to it, so a restart goes on with the last pair the cloud gave.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import instance_id
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.loader import async_get_integration

from . import cards, hob
from .api import HomeConnectAccount, HomeConnectApi
from .auth import Tokens
from .capability import DELAYED, GATHERED, platform_for
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_EXPIRES_AT,
    CONF_HOSTS,
    CONF_ON_THE_CLOUD,
    CONF_REFRESH_TOKEN,
    CONF_TRANSPORT,
    DOMAIN,
    LOCAL,
    MIXED,
)
from .coordinator import NEVER_ANSWERED, HomeConnectCoordinator
from .entity import every_option
from .errors import HomeConnectAuthError, HomeConnectError
from .events import HomeConnectStream
from .http import hidden_id, issue_id
from .local import LocalControl
from .store import local_store, model_store

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.EVENT,
    Platform.LIGHT,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.TEXT,
    Platform.TIME,
]


@dataclass
class HomeConnectData:
    """What an entry needs while it is loaded."""

    api: HomeConnectApi
    coordinator: HomeConnectCoordinator
    stream: HomeConnectStream | None
    local: LocalControl | None
    # Where each hob reached over the cloud has its zones, read from its
    # description the first time a card asks, and the lock that makes two
    # cards asking at once share the one fetch.
    hob_layouts: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    hob_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


type HomeConnectConfigEntry = ConfigEntry[HomeConnectData]


async def async_migrate_entry(
    hass: HomeAssistant, entry: HomeConnectConfigEntry
) -> bool:
    """Bring an older entry up to date.

    2: the commands that reset an appliance, move its software or open a line
    to the maker's support are left switched off unless asked for. An entry
    set up before this has them switched off here, once.

    3: an appliance reached directly reports no signal strength, only zero, so
    that reading is switched off while it is reached that way. One set up
    before this, on the local network, has it switched off here.

    4: the command that takes an appliance off its network joins those of 2.
    Only it is switched off here, so a reset a user switched back on after 2
    stays on.
    """
    from .button import sensitive_command
    from .sensor import WIFI

    registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(registry, entry.entry_id)

    def switch_off(wanted: Callable[[str], bool]) -> None:
        for registered in entities:
            if registered.disabled_by is None and wanted(registered.unique_id):
                registry.async_update_entity(
                    registered.entity_id,
                    disabled_by=er.RegistryEntryDisabler.INTEGRATION,
                )

    if entry.minor_version < 2:
        switch_off(sensitive_command)
    if entry.minor_version < 3 and entry.data.get(CONF_TRANSPORT) == LOCAL:
        switch_off(lambda unique_id: unique_id.endswith(WIFI))
    if entry.minor_version < 4:
        switch_off(lambda unique_id: sensitive_command(unique_id, ("WiFi",)))
        hass.config_entries.async_update_entry(entry, minor_version=4)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: HomeConnectConfigEntry) -> bool:
    """Set up a Home Connect account."""
    version = (await async_get_integration(hass, DOMAIN)).version or "0"
    await cards.register(hass, version)
    hob.register(hass)
    session = async_get_clientsession(hass)

    async def store(renewed: Tokens) -> None:
        """Write a renewed pair back to the entry."""
        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_ACCESS_TOKEN: renewed.access_token,
                CONF_REFRESH_TOKEN: renewed.refresh_token,
                CONF_EXPIRES_AT: renewed.expires_at,
            },
        )

    api = HomeConnectApi(
        session,
        Tokens(
            access_token=entry.data[CONF_ACCESS_TOKEN],
            refresh_token=entry.data[CONF_REFRESH_TOKEN],
            expires_at=entry.data[CONF_EXPIRES_AT],
        ),
        # The cloud translates what it calls a programme and the values of a
        # setting, and it does it into whatever Home Assistant is set to.
        language=hass.config.language,
        on_tokens=store,
    )

    coordinator = HomeConnectCoordinator(hass, entry, api)
    await coordinator.async_load_models()

    local: LocalControl | None = None
    transport = entry.data.get(CONF_TRANSPORT)
    # The appliances local control could not learn, with why.
    failed: dict[str, str] = {}
    if transport in (LOCAL, MIXED):
        # An appliance allows one direct connection per identity, so this
        # install says who it is: the name every Home Connect client uses,
        # with a few bytes of this install's own id after it. Two Home
        # Assistants on one network then reach the same appliance without
        # taking it off each other. The id is stable across restarts, so the
        # appliance sees the same client return rather than a new one.
        identity = f"homeassistant-{(await instance_id.async_get(hass))[-4:]}"
        local = LocalControl(
            hass,
            session,
            HomeConnectAccount(api),
            local_store(hass, entry),
            coordinator.apply_locally,
            coordinator.set_talking,
            identity,
            coordinator.described_locally,
            entry.options.get(CONF_HOSTS),
        )
        await local.load()
        failed = await _learn(api, local)
        for haid, reason in failed.items():
            # Set to local, it is out of reach. Set to mixed, it is on the
            # cloud, which is what mixed is for.
            _LOGGER.log(
                logging.WARNING if transport == LOCAL else logging.INFO,
                "%s is not reached directly: %s",
                hidden_id(haid),
                reason,
            )
        if transport == MIXED:
            # One turning up on the network is taken over by setting up
            # again, so nothing is ever fed by both ways at once.
            local.keep_to_the_placed(
                lambda _haid: hass.config_entries.async_schedule_reload(entry.entry_id),
                set(entry.options.get(CONF_ON_THE_CLOUD, [])),
            )
        coordinator.local = local

    # The first refresh reads what every appliance is and what it is doing,
    # and proves the stored tokens still work while it is at it.
    await coordinator.async_config_entry_first_refresh()
    # Mixed reaches those through the cloud instead, which is nothing to
    # repair.
    _say_what_failed(hass, coordinator, failed if transport == LOCAL else {})

    stream: HomeConnectStream | None = None
    if transport != LOCAL:
        # The stream is how the cloud pushes changes. An appliance talked to
        # directly pushes them down its own connection, so with every one of
        # them reached that way there is nothing for a second one to carry.
        stream = HomeConnectStream(
            session,
            lambda: api.headers("text/event-stream"),
            api.seconds_until_renewal,
            coordinator.apply,
            coordinator.set_streaming,
        )
        stream.start(
            lambda listening: entry.async_create_background_task(
                hass, listening, "Home Connect event stream"
            )
        )
        entry.async_on_unload(stream.stop)
    if local is not None:
        await local.start(
            lambda talking: entry.async_create_background_task(
                hass, talking, "Home Connect appliance"
            )
        )
        entry.async_on_unload(local.stop)
    # A platform that fails to set up leaves the entry unloaded, and Home
    # Assistant runs these before it gives up, so nothing opened here can
    # outlive the entry that opened it.
    entry.async_on_unload(coordinator.stop_settling)

    entry.runtime_data = HomeConnectData(
        api=api, coordinator=coordinator, stream=stream, local=local
    )
    _follow_the_account(hass, entry, coordinator)
    # And again after every look at the account, since the poll is what
    # catches an appliance being renamed or unpaired while this is running.
    entry.async_on_unload(
        coordinator.async_add_listener(
            lambda: _follow_the_account(hass, entry, coordinator)
        )
    )
    _forget_what_moved(hass, entry, coordinator)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _learn(api: HomeConnectApi, local: LocalControl) -> dict[str, str]:
    """Ask the account for whatever local control still needs.

    The account is the only place an appliance's key and its own description
    of itself are kept, and both are wanted before anything can be read from
    the appliance directly. Neither changes, so this asks once and the answer
    survives restarts, but for a description an older release kept, which is
    read again. What could not be learnt is handed back by appliance.
    """
    try:
        listed = await api.appliances()
    except HomeConnectAuthError as err:
        # The appliance API turning the token down is the token being spent.
        raise ConfigEntryAuthFailed(str(err)) from err
    except HomeConnectError as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="account_unreadable",
            translation_placeholders={"error": str(err)},
        ) from err
    return await local.learn(
        [str(one["haId"]) for one in listed if isinstance(one.get("haId"), str)]
    )


# What a repair about one appliance local control could not learn is filed
# under, with a digest of its id.
_UNREACHABLE = "local_unreachable"


@callback
def _drop_old_names(hass: HomeAssistant, haid: str) -> None:
    """Take away the repairs 0.1.34 and older filed under the appliance's id.

    Those named the appliance in every diagnostics download, and the ones
    filed since are named otherwise, so nothing would ever clear them.
    """
    for kind in (NEVER_ANSWERED, _UNREACHABLE):
        ir.async_delete_issue(hass, DOMAIN, f"{kind}_{haid}")


@callback
def _say_what_failed(
    hass: HomeAssistant, coordinator: HomeConnectCoordinator, failed: dict[str, str]
) -> None:
    """A repair for each appliance that could not be learnt, and only those.

    Worked out again at every setup, so an appliance learnt since, or an entry
    moved to the cloud, takes its repair away. Only this account's appliances
    are looked at, which leaves another account's repairs alone.
    """
    for haid, appliance in coordinator.data.items():
        _drop_old_names(hass, haid)
        issue = issue_id(_UNREACHABLE, haid)
        reason = failed.get(haid)
        if reason is None:
            ir.async_delete_issue(hass, DOMAIN, issue)
            continue
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="local_unreachable",
            translation_placeholders={"name": appliance.name, "reason": reason},
        )


@callback
def _follow_the_account(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: HomeConnectCoordinator
) -> None:
    """Keep the devices in step with what the account says.

    An appliance that has been unpaired keeps its device, its entities and its
    history until something says otherwise, and nothing else ever will. One
    renamed in the app is renamed here too; a name the user gave the device
    themselves is kept apart by Home Assistant and left alone.
    """
    registry = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
        for domain, identifier in device.identifiers:
            if domain != DOMAIN:
                continue
            appliance = coordinator.data.get(identifier)
            if appliance is None:
                _LOGGER.debug("%s is no longer on the account", device.name)
                registry.async_update_device(
                    device.id, remove_config_entry_id=entry.entry_id
                )
            elif device.name != appliance.name:
                registry.async_update_device(device.id, name=appliance.name)


def _forget_what_moved(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: HomeConnectCoordinator
) -> None:
    """Take away entities of a key that now belongs to a different platform.

    What an appliance says about a key decides whether it becomes a switch, a
    choice, a figure or a reading. Reading the description better moves some
    of them, and the entity made under the old reading stays in the registry
    for good, unavailable and beyond reach, beside the one that replaced it.

    Only a key the appliance still describes is considered, and only where the
    description gives one answer for it. Anything else is left alone: an
    entity taken away is a history thrown away, and that cannot be undone.
    An option is judged by the description its entity is made from, which is
    not always that of the last programme to name it.
    """
    belongs: dict[str, set[str | None]] = {}
    for haid, appliance in coordinator.data.items():
        described = dict(appliance.model.settings)
        described.update((found.key, found) for found in every_option(appliance))
        for key, found in described.items():
            # A lamp is several keys gathered into one light, so what any of
            # them would have become on its own says nothing about it.
            if key in GATHERED:
                continue
            # The time platform claims the delayed start, whatever it would
            # otherwise have been.
            platform = Platform.TIME if key in DELAYED else platform_for(found)
            belongs.setdefault(f"{haid}-{key}", set()).add(platform)

    registry = er.async_get(hass)
    for registered in er.async_entries_for_config_entry(registry, entry.entry_id):
        wanted = belongs.get(registered.unique_id)
        if wanted is None or len(wanted) != 1:
            continue
        settled = next(iter(wanted))
        if settled is not None and registered.domain != settled:
            _LOGGER.debug(
                "%s is a %s now, so the %s it was is taken away",
                registered.entity_id,
                settled,
                registered.domain,
            )
            registry.async_remove(registered.entity_id)


async def async_unload_entry(
    hass: HomeAssistant, entry: HomeConnectConfigEntry
) -> bool:
    """Unload an account."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(
    hass: HomeAssistant, entry: HomeConnectConfigEntry
) -> None:
    """Take the account's repairs and what was learnt about it away with it.

    Each repair is about one of its appliances, and with the account gone
    nothing would ever raise or clear it again. Its devices are still there
    to say which appliances those were. What was learnt holds the keys to
    them, which have no business staying on the disk.
    """
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    for device in devices:
        for kind, haid in device.identifiers:
            if kind == DOMAIN:
                _drop_old_names(hass, haid)
                for repair in (NEVER_ANSWERED, _UNREACHABLE):
                    ir.async_delete_issue(hass, DOMAIN, issue_id(repair, haid))
    # Side by side, so that one that can't be deleted does not keep the other.
    await asyncio.gather(
        local_store(hass, entry).async_remove(),
        model_store(hass, entry).async_remove(),
    )

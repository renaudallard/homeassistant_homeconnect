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

"""Keeping one account's appliances up to date.

Two kinds of thing arrive from the cloud and they age very differently. What a
model of appliance can do is fixed: which settings it has, what each will take,
what a programme can be adjusted by. What it is doing changes by the minute.
The first is read once and kept between restarts, because reading it costs a
call for every setting an appliance has and the answer would be the same every
time. Commands are the exception, while none are known, or not pause and
resume, which an idle oven is reported to leave out. The second is pushed as
it happens and only polled as a backstop.

The cloud counts every call against a quota, so the aim throughout is to ask
as little as possible: the stream carries the changes, and a fresh look is
only arranged when something happened that the stream cannot describe.
"""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import ACTIVE, SELECTED, UNSUPPORTED_PROGRAM, HomeConnectApi
from .appliance import (
    DOOR_STATE,
    OPERATION_STATE,
    Appliance,
    Model,
    carried_options,
    named_at_start,
    with_other_fan_off,
)
from .capability import (
    COMMAND_WHEN,
    OPTION,
    POWER_STATE,
    SETTING,
    Feature,
    asked_for,
    feature,
    features,
    keys,
    leaf,
    names,
    option_values,
    reading,
    readings,
)
from .complaints import say_who_never_answered
from .const import CONF_TRANSPORT, DOMAIN, LOCAL, MIXED
from .errors import (
    HomeConnectAuthError,
    HomeConnectError,
    HomeConnectRefused,
    HomeConnectTooManyRequests,
)
from .events import Event
from .local import LocalControl, sort
from .store import HELD, model_store

_LOGGER = logging.getLogger(__name__)

# Where the two programme slots are reported when they change. The stream
# names them this way; the API calls the same two things active and selected.
ACTIVE_PROGRAM = "BSH.Common.Root.ActiveProgram"
SELECTED_PROGRAM = "BSH.Common.Root.SelectedProgram"

# What stops a programme on an appliance talked to directly.
ABORT = "BSH.Common.Command.AbortProgram"

# The appliance type the app starts a programme on as it is picked, since its
# selected slot is read only. Only ever seen on a hood.
HOOD = "Hood"

# What a change to one of these is a sign of: the appliance has moved into a
# state where a different set of programmes and options applies.
UNSETTLING = frozenset(
    {ACTIVE_PROGRAM, SELECTED_PROGRAM, OPERATION_STATE, POWER_STATE, DOOR_STATE}
)

# Long enough that a burst of events arriving together, which is what the end
# of a cycle looks like, costs one look rather than six.
SETTLE = 3.0

SCAN_INTERVAL = timedelta(minutes=1)
# Once the cloud is really pushing, polling is only there to catch what a
# dropped connection missed.
SCAN_INTERVAL_STREAMING = timedelta(minutes=30)


# What stands for a thing the appliance has never said anything of.
UNSAID = object()


@dataclass(eq=False)
class _Change:
    """One thing asked of an appliance, by what was there before it."""

    before: Any


class HomeConnectCoordinator(DataUpdateCoordinator[dict[str, Appliance]]):
    """Holds the state of every appliance on one account."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        api: HomeConnectApi,
        local: LocalControl | None = None,
    ) -> None:
        # Reached directly, an appliance pushes its live state over its own
        # connection, so the account is polled only to catch one being
        # paired, renamed or unpaired, which is rare: the long interval is
        # plenty and the fast one would spend the quota it was meant to save.
        # Through the cloud without the stream the fast one is right, and with
        # the stream it lengthens itself once the stream is up. Mixed has
        # appliances on the cloud, so it is asked as often as the cloud is.
        transport = entry.data.get(CONF_TRANSPORT)
        rarely = SCAN_INTERVAL_STREAMING if transport == LOCAL else SCAN_INTERVAL
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=entry,
            update_interval=rarely,
        )
        self.api = api
        # Set when the entry is being driven over the local network. The
        # account is still what says which appliances exist and what they are
        # called: only the reading and the setting change.
        self.local = local
        # Whether an appliance local control does not reach goes through the
        # cloud rather than staying unavailable.
        self._mixed = transport == MIXED
        self._store = model_store(hass, entry)
        # By model, since two appliances of the same model can do the same
        # things and reading it twice is two sets of calls for one answer.
        self._models: dict[str, Model] = {}
        # All the account lists, one that could not be read included. None
        # while it has yet to be said.
        self.on_the_account: set[str] | None = None
        self._listed_nothing = False
        self._held = hass.data.setdefault(HELD, {}).setdefault(entry.entry_id, {})
        self._streaming = False
        self._settling: dict[str, CALLBACK_TYPE] = {}
        # Set as the entry is unloaded. A read asked for from outside it, as a
        # dropped stream does, runs on, and is not to touch what is kept.
        self.unloaded = False
        # The point in a cycle each appliance was last asked for its commands
        # at, while it is still there.
        self._asked_at: dict[str, str] = {}
        # What appliances reached directly have not said yes or no to yet, by
        # the appliance and the key, in the order it was asked.
        self._undecided: defaultdict[tuple[str, str], list[_Change]] = defaultdict(list)
        # Which of the appliances due another look need the whole of it rather
        # than only what it will run.
        self._thoroughly: set[str] = set()
        self._looking: set[str] = set()

    def reached_locally(self, haid: str) -> bool:
        """Whether this appliance is read and set over the local network.

        Set to local, every appliance is, and one that could not be learnt
        stays unavailable. Set to mixed, only the ones learnt whose address is
        known are, found on the network before or given by the user, and the
        rest go through the cloud. Which is which is settled when the entry
        sets up, not by whether an appliance is answering at the moment.
        """
        if self.local is None:
            return False
        return not self._mixed or self.local.reaches(haid)

    def _local_for(self, haid: str) -> LocalControl | None:
        """Local control, if it is what reaches this appliance."""
        return self.local if self.reached_locally(haid) else None

    async def async_load_models(self) -> None:
        """Read back what was learnt about these models last time."""
        stored = await self._store.async_load() or {}
        for name, description in stored.items():
            if name.startswith("local:"):
                # Kept by a release that shared these between appliances.
                continue
            model = Model.from_stored(description)
            if model is not None:
                self._models[name] = model
        _LOGGER.debug("read back %d model descriptions", len(self._models))

    async def _save_models(self) -> None:
        if self.unloaded:
            return
        await self._store.async_save(
            {name: model.as_stored() for name, model in self._models.items()}
        )

    # Polling

    async def _async_update_data(self) -> dict[str, Appliance]:
        """Read the whole account, which is what a poll is for."""
        again, self._listed_nothing = self._listed_nothing, False
        try:
            listed = await self.api.appliances()
        except HomeConnectAuthError as err:
            raise self._turned_down(err) from err
        except HomeConnectTooManyRequests as err:
            # Being asked to slow down is not a failure. Keeping what we hold
            # is better than taking every entity away over one refused call.
            _LOGGER.debug("the cloud asked us to slow down: %s", err)
            if self.data:
                return self.data
            raise UpdateFailed(str(err)) from err
        except HomeConnectError as err:
            # A cloud error says nothing about an appliance reached directly:
            # its state comes over its own connection, and the poll is only
            # there to catch a pairing or a rename. Taking every entity away
            # over one refused call would be worse than missing that.
            if self.local is not None and self.data:
                _LOGGER.debug("the account could not be read: %s", err)
                # Mixed has appliances on the cloud, and those are as far
                # out of reach as it is. What they said last is kept, but not
                # shown as though they were still saying it.
                for haid, appliance in self.data.items():
                    if not self.reached_locally(haid):
                        appliance.connected = False
                return self.data
            raise UpdateFailed(str(err)) from err

        # What the account holds and which of it is answering, which is the
        # first thing worth knowing when an appliance has no entities but its
        # connection. The cloud says an appliance is not connected when the
        # appliance itself is not talking to the cloud, which nothing here can
        # do anything about, so it is worth being able to see plainly.
        _LOGGER.debug(
            "the account holds %s",
            ", ".join(
                f"{one.get('type') or 'something'}"
                f" {'connected' if one.get('connected') else 'not connected'}"
                for one in listed
            )
            or "nothing",
        )
        if not listed and not again:
            # An account can be empty, and a cloud in trouble can say it is.
            # Every device would go over it, so it is to be said twice running.
            self._listed_nothing = True
            return self.data or {}
        appliances: dict[str, Appliance] = {}
        directly: list[Appliance] = []
        for described in listed:
            haid = str(described.get("haId") or "")
            if not haid:
                continue
            locally = self.reached_locally(haid)
            try:
                appliances[haid] = await self._read(haid, described)
                if locally:
                    directly.append(appliances[haid])
            except HomeConnectAuthError as err:
                # The account itself, rather than this one appliance.
                raise self._turned_down(err) from err
            except HomeConnectError as err:
                # One appliance that will not answer is one appliance. Taking
                # the whole account away over it would take every other
                # machine in the house with it.
                _LOGGER.warning("could not read %s: %s", described.get("name"), err)
                held = (self.data or {}).get(haid)
                if held is not None:
                    appliances[haid] = held
        if not appliances and listed:
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="nothing_answered"
            )
        self._report(appliances)
        await self._save_models()
        # One reached directly went on talking while the cloud was waited for,
        # and what it said went to the one held until now.
        for appliance in directly:
            self._read_locally(appliance, (self.data or {}).get(appliance.id))
        # Only along with what was read: a listing that led to nothing does not
        # say that anything is gone.
        self.on_the_account = {str(one.get("haId")) for one in listed}
        return appliances

    def _turned_down(self, err: HomeConnectAuthError) -> HomeAssistantError:
        """Ask to sign in again, unless the entry has gone or is set up anew."""
        return (UpdateFailed if self.unloaded else ConfigEntryAuthFailed)(str(err))

    @callback
    def _report(self, appliances: dict[str, Appliance]) -> None:
        """Say which appliances never answer, while there is an entry to say it."""
        if not self.unloaded:
            say_who_never_answered(self.hass, appliances, self.reached_locally)

    async def _read(self, haid: str, described: dict[str, Any]) -> Appliance:
        """Everything about one appliance, as much of it as it will say.

        An appliance that is switched off at the wall answers the listing and
        nothing else, so what it last said is kept rather than blanked: it has
        not stopped having settings, it has only stopped answering about them.
        """
        held = (self.data or {}).get(haid)
        connected = bool(described.get("connected"))
        locally = self.reached_locally(haid)
        model = self._model(haid, described, locally)
        appliance = Appliance(
            id=haid,
            name=str(described.get("name") or haid),
            brand=str(described.get("brand") or ""),
            vib=str(described.get("vib") or ""),
            enumber=str(described.get("enumber") or ""),
            type=str(described.get("type") or ""),
            # The listing gives this outright. Reading it out of the
            # identifier works only for the appliances whose identifier is
            # written as the brand, the model and the serial run together,
            # and not every appliance's is.
            serial=str(described.get("serialnumber") or ""),
            connected=connected,
            model=model,
            # The one it had before, so a start-only option set while this
            # read is under way is not lost when the appliance built here
            # replaces the one it was set on.
            pending=self._held.setdefault(haid, {}),
        )
        if locally:
            return self._read_locally(appliance, held)
        if not connected:
            if held is not None:
                appliance.status = held.status
                appliance.settings = held.settings
                appliance.events = held.events
                appliance.programs = held.programs
                appliance.program_names = held.program_names
                appliance.active = held.active
                appliance.selected = held.selected
                appliance.options = held.options
            return appliance
        await self._refresh(appliance)
        return appliance

    @callback
    def _read_locally(self, appliance: Appliance, held: Appliance | None) -> Appliance:
        """One appliance as the local connection has it.

        Nothing is asked of the appliance here. It pushes what it holds as it
        changes and the connection either exists or does not, so all this does
        is describe what was learnt from the account and carry over whatever
        the appliance has said since.
        """
        local = self.local
        assert local is not None
        haid = appliance.id
        local.describe_to(appliance)
        appliance.connected = local.talking(haid)
        if held is not None:
            appliance.status = held.status
            appliance.settings = held.settings
            appliance.events = held.events
            appliance.options = held.options
            appliance.program_names = held.program_names
            appliance.active = held.active
            appliance.selected = held.selected
        return appliance

    @callback
    def described_locally(self, haid: str) -> None:
        """One appliance has said its description now stands differently."""
        appliance = (self.data or {}).get(haid)
        local = self.local
        if appliance is None or local is None:
            return
        local.describe_to(appliance)
        self.async_set_updated_data(self.data)

    @callback
    def apply_locally(self, haid: str, values: dict[int, Any]) -> None:
        """What one appliance has just said it is holding."""
        appliance = (self.data or {}).get(haid)
        local = self.local
        if appliance is None or local is None:
            return
        sorted_out = sort(local.entries(haid), values)
        appliance.status.update(sorted_out.status)
        appliance.settings.update(sorted_out.settings)
        appliance.options.update(sorted_out.options)
        appliance.events.update(sorted_out.events)
        # Only a slot the appliance actually spoke of is moved, so a programme
        # finishing (the slot emptied) is cleared, while a delta that touched
        # one slot does not wipe the other it never mentioned. A slot moving
        # is worth saying: it is how an appliance that has quietly dropped
        # what it was set to, rather than taken what it was told, shows up.
        if sorted_out.active_said:
            if sorted_out.active != appliance.active:
                _LOGGER.debug(
                    "%s is now running %s",
                    appliance.name,
                    sorted_out.active or "nothing",
                )
            appliance.active = sorted_out.active
        if sorted_out.selected_said:
            if sorted_out.selected != appliance.selected:
                _LOGGER.debug(
                    "%s is now set to %s",
                    appliance.name,
                    sorted_out.selected or "nothing",
                )
            appliance.selected = sorted_out.selected
            self._undecided.pop((haid, "selected"), None)
        # Its own word stands, whatever becomes of what was asked before it.
        for key in (*sorted_out.settings, *sorted_out.options):
            self._undecided.pop((haid, key), None)
        self.async_set_updated_data(self.data)

    @callback
    def set_talking(self, haid: str, talking: bool) -> None:
        """Whether one appliance is answering us directly."""
        appliance = (self.data or {}).get(haid)
        if appliance is None or appliance.connected == talking:
            return
        appliance.connected = talking
        self.async_set_updated_data(self.data)

    async def _refresh(self, appliance: Appliance) -> None:
        """What one appliance is doing, and what it can do at all.

        The second of those is asked once per model and kept, so this is
        where an appliance that was switched off at the wall when Home
        Assistant started gets described: the moment it answers, rather than
        whenever the next look round the account happens to come.
        """
        haid = appliance.id
        if not appliance.model.described:
            await self._describe(haid, appliance.model)
        appliance.status = readings(await self.api.status(haid))
        appliance.settings = readings(await self.api.settings(haid))
        appliance.events = readings(await self.api.events(haid))
        await self._read_programs(appliance)

    async def _read_programs(self, appliance: Appliance) -> None:
        """Which programmes are on offer, which one is set, and its options."""
        haid = appliance.id
        offered = await self.api.available_programs(haid)
        appliance.programs = keys(offered)
        active = await self.api.program(haid, ACTIVE)
        selected = await self.api.program(haid, SELECTED)
        appliance.program_names = names(offered) | names([active, selected])
        appliance.active = str(active["key"]) if active and active.get("key") else None
        appliance.selected = (
            str(selected["key"]) if selected and selected.get("key") else None
        )
        # Where both slots are filled they describe the same programme, and
        # what it is doing beats what it was set up to do.
        appliance.options = option_values(selected) | option_values(active)
        if appliance.program is not None:
            await self._read_options(appliance, appliance.program)
        await self._read_commands(appliance)

    async def _read_commands(self, appliance: Appliance) -> None:
        """Ask again for commands that belong to where the cycle now is.

        An oven described while it was idle is reported to be missing pause
        and resume, and nothing documents when they are listed. Each time it
        runs or pauses it is asked once more, until they are known, and in any
        state while it has listed none. What was learnt before is kept.
        """
        state = appliance.status.get(OPERATION_STATE)
        point = leaf(str(state.value)) if state is not None else ""
        model = appliance.model
        if self._asked_at.get(appliance.id) != point:
            self._asked_at.pop(appliance.id, None)
        if model.commands and not any(
            point in points and key not in model.commands
            for key, points in COMMAND_WHEN.items()
        ):
            return
        # Without remote control it takes no command, so the answer would not
        # be the one to go by.
        if not appliance.remote_control or appliance.id in self._asked_at:
            return
        try:
            found = keys(await self.api.commands(appliance.id))
        except HomeConnectError as err:
            # The rest has been read by now and is worth keeping without it. A
            # sign-in that is over is found by the next poll.
            _LOGGER.debug("could not ask %s for commands: %s", appliance.name, err)
            return
        model.commands = tuple(dict.fromkeys((*model.commands, *found)))
        self._asked_at[appliance.id] = point

    async def _read_options(self, appliance: Appliance, program: str) -> None:
        """What one programme can be adjusted by, if we do not already know."""
        if program in appliance.model.options:
            return
        try:
            described = await self.api.program_options(appliance.id, program)
        except HomeConnectRefused as refused:
            # Not on offer as it stands. It is asked again at the next look.
            _LOGGER.debug("no options of %s yet: %s", program, refused)
            return
        appliance.model.options[program] = features(described, OPTION)

    @callback
    def _model(self, haid: str, described: dict[str, Any], locally: bool) -> Model:
        """Which description this appliance shares, made if it is new.

        Two appliances of the same model answer the same way, and what they
        answer does not change, so they share one description and it is filled
        in once. An appliance with no model number stands for itself. One
        reached directly is described by what was learnt for it rather than
        by the cloud, and stands for itself: its description moves with what
        it is doing, which two of the same model need not be doing together.
        It is made afresh from what was learnt on every read, so it is not
        kept either.
        """
        if locally:
            return Model()
        name = str(described.get("enumber") or haid)
        model = self._models.get(name)
        if model is None:
            model = Model()
            self._models[name] = model
        return model

    async def _describe(self, haid: str, model: Model) -> None:
        """Ask an appliance what each of its settings will take.

        The listing gives the settings by name and nothing else, so this is a
        call for each one. It is the most expensive thing here and the reason
        the answer is kept between restarts.
        """
        for listed in await self.api.settings(haid):
            key = listed.get("key")
            if not isinstance(key, str):
                continue
            described = await self.api.setting(haid, key)
            found = feature(described or listed, SETTING)
            if found is not None:
                model.settings[key] = found
        model.commands = keys(await self.api.commands(haid))
        model.described = True

    # What the stream says

    @callback
    def apply(self, event: Event) -> None:
        """Fold one pushed event into what we hold."""
        appliance = (self.data or {}).get(event.haid)
        if appliance is None:
            if event.name in ("PAIRED", "DEPAIRED"):
                # An appliance we have never seen, or one that has just gone.
                # Either way the listing is what settles it.
                self.hass.async_create_task(self.async_request_refresh())
            return
        if self.reached_locally(event.haid) and event.name != "DEPAIRED":
            # Its own connection says the rest first, and the cloud's laggier
            # account would only undo it. Being unpaired it cannot say.
            return
        if event.name == "CONNECTED":
            appliance.connected = True
            # It has been away, and what it says now is not what it said when
            # it went. Everything it reports is worth reading again, not just
            # what it will run.
            self._look_again(appliance.id, thoroughly=True)
        elif event.name == "DISCONNECTED":
            appliance.connected = False
        elif event.name == "DEPAIRED":
            self.hass.async_create_task(self.async_request_refresh())
            return
        else:
            self._apply_items(appliance, event)
        self.async_set_updated_data(self.data)

    @callback
    def _apply_items(self, appliance: Appliance, event: Event) -> None:
        """Write the values an event carries into the right list.

        Which list a key belongs to is written into the key itself, so an
        event does not have to say and never does.
        """
        unsettled = False
        for item in event.items:
            key = item.get("key")
            if not isinstance(key, str):
                continue
            value = item.get("value")
            if key == ACTIVE_PROGRAM:
                appliance.active = str(value) if value else None
                unsettled = True
            elif key == SELECTED_PROGRAM:
                appliance.selected = str(value) if value else None
                unsettled = True
            elif ".Event." in key:
                appliance.events[key] = reading(item)
            elif ".Status." in key:
                appliance.status[key] = reading(item)
            elif ".Setting." in key:
                appliance.settings[key] = reading(item)
            elif ".Option." in key:
                appliance.options[key] = reading(item)
            else:
                _LOGGER.debug("nothing here knows where %s belongs", key)
            if key in UNSETTLING:
                unsettled = True
        if unsettled:
            self._look_again(appliance.id)

    @callback
    def _look_again(self, haid: str, thoroughly: bool = False) -> None:
        """Arrange a fresh look at one appliance, once the dust has settled.

        What an appliance offers moves with what it is doing, and no event
        says so: a machine that has just been switched on has a list of
        programmes it did not have a moment ago. Several such events arrive
        together, so the look is put off until they stop.
        """
        if self.unloaded:
            return
        if thoroughly:
            self._thoroughly.add(haid)
        cancel = self._settling.pop(haid, None)
        if cancel is not None:
            cancel()

        async def look(_now: Any) -> None:
            self._settling.pop(haid, None)
            deep = haid in self._thoroughly
            self._thoroughly.discard(haid)
            await self._look(haid, deep)

        self._settling[haid] = async_call_later(self.hass, SETTLE, look)

    async def _look(self, haid: str, thoroughly: bool) -> None:
        """Read one appliance again, and tell everyone what it said."""
        appliance = (self.data or {}).get(haid)
        if appliance is None or not appliance.connected or haid in self._looking:
            return
        self._looking.add(haid)
        try:
            if thoroughly:
                await self._refresh(appliance)
            else:
                await self._read_programs(appliance)
        except HomeConnectError as err:
            _LOGGER.debug("could not look at %s again: %s", appliance.name, err)
        finally:
            self._looking.discard(haid)
        self._report(self.data)
        self.async_set_updated_data(self.data)

    @callback
    def stop_settling(self) -> None:
        """Give up on every look that has not happened yet, and on any more."""
        self.unloaded = True
        for cancel in self._settling.values():
            cancel()
        self._settling.clear()
        self._thoroughly.clear()

    # How often to ask

    @callback
    def set_streaming(self, streaming: bool) -> None:
        """Ask less often while the cloud is pushing, and more when it is not."""
        if streaming == self._streaming:
            return
        self._streaming = streaming
        self.update_interval = SCAN_INTERVAL_STREAMING if streaming else SCAN_INTERVAL
        _LOGGER.debug(
            "the event stream is %s, polling every %s",
            "up" if streaming else "down",
            self.update_interval,
        )
        if not streaming:
            # Whatever was missed while it was down is missed until something
            # asks, and the next scheduled poll is a long way off.
            self.hass.async_create_task(self.async_request_refresh())

    # Setting things, which every entity that can be set goes through

    @contextmanager
    def _showing(
        self,
        haid: str,
        part: Callable[[Appliance], dict[str, Any]],
        asked: dict[str, Any],
    ) -> Iterator[None]:
        """Show what was asked for while an appliance reached directly decides.

        It goes in before the answer, since the appliance can say what it made
        of it first, and that stands. Refused, what was there comes back,
        again unless the appliance has said something since.
        """
        held = part(self.data[haid])
        changes = {key: _Change(held.get(key, UNSAID)) for key in asked}
        for key, change in changes.items():
            self._undecided[haid, key].append(change)
        held.update(asked)
        self.async_set_updated_data(self.data)
        try:
            yield
        except BaseException:
            # A poll may have been round, and even found the appliance gone.
            now = self.data.get(haid)
            held = part(now) if now is not None else {}
            for key, change in changes.items():
                self._undo(held, key, change, self._undecided[haid, key])
            self.async_set_updated_data(self.data)
            raise
        for key, change in changes.items():
            # Taken, so whatever was asked before it no longer matters.
            waiting = self._undecided[haid, key]
            if change in waiting:
                del waiting[: waiting.index(change) + 1]

    @staticmethod
    def _undo(
        held: dict[str, Any], key: str, change: _Change, waiting: list[_Change]
    ) -> None:
        """Take back one change, unless something has settled it since."""
        if change not in waiting:
            return
        at = waiting.index(change)
        if at + 1 < len(waiting):
            # Another was asked for on top of it, and is still on show.
            waiting[at + 1].before = change.before
        elif change.before is UNSAID:
            held.pop(key, None)
        else:
            held[key] = change.before
        del waiting[at]

    async def apply_setting(self, haid: str, key: str, value: Any) -> None:
        """Change one of the appliance's own settings.

        The cloud pushes the change back a moment later, but only a moment,
        and an entity that has just been told to do something should not sit
        there showing what it was before. So what was asked for is written in
        straight away and the stream corrects it if the appliance disagreed.
        """
        asked = asked_for(self.data[haid].model.settings.get(key), value)
        if (local := self._local_for(haid)) is not None:
            with self._showing(haid, lambda one: one.settings, {key: asked}):
                await local.write(haid, key, value)
            return
        await self.api.set_setting(haid, key, value)
        self.data[haid].settings[key] = asked
        self.async_set_updated_data(self.data)

    async def send_command(self, haid: str, key: str) -> None:
        """Tell the appliance to do something once."""
        if (local := self._local_for(haid)) is not None:
            await local.write(haid, key, True)
            return
        await self.api.send_command(haid, key)
        self._look_again(haid)

    async def apply_option(self, haid: str, key: str, value: Any) -> None:
        """Set one option of the current programme.

        An option that can only be given as a programme starts is held here
        until it does, since the cloud takes it, answers as though it worked
        and quietly ignores it. One held already stays that way where the
        appliance has come to be reached directly since, unless a programme
        is running that can still be told.
        """
        appliance = self.data[haid]
        held = dict(appliance.pending)
        described = appliance.option(key)
        start_only = described is not None and described.start_only
        if start_only or (key in held and not appliance.running):
            appliance.pending[key] = value
            self.async_set_updated_data(self.data)
            return
        if (local := self._local_for(haid)) is not None:
            await self._option_locally(local, appliance, key, value)
        else:
            await self.api.set_option(
                haid, ACTIVE if appliance.running else SELECTED, key, value
            )
            appliance.options[key] = asked_for(described, value)
            self.async_set_updated_data(self.data)
        if key in held:
            self._was_sent(appliance, {key: held[key]})

    async def _option_locally(
        self, local: LocalControl, appliance: Appliance, key: str, value: Any
    ) -> None:
        """Set one option on an appliance talked to directly.

        A hood takes any option of a running programme, answers as though it
        worked and quietly ignores it, so its programme is started again.
        """
        running = appliance.active if appliance.type == HOOD else None
        sent = {key: value}
        if running is not None:
            sent = with_other_fan_off(appliance, key, value)
        asked = {
            name: asked_for(appliance.option(name), one) for name, one in sent.items()
        }
        with self._showing(appliance.id, lambda one: one.options, asked):
            if running is None:
                await local.write(appliance.id, key, value)
                return
            await local.program(
                appliance.id,
                running,
                sent,
                start=True,
                extra=carried_options(appliance, running),
            )

    async def select_program(self, haid: str, program: str) -> None:
        """Set the programme the appliance will run next.

        A hood whose selected slot is read only refuses that, and takes a
        programme only by starting it, so there picking one starts it.
        """
        appliance = self.data[haid]
        if (local := self._local_for(haid)) is not None:
            starting = appliance.type == HOOD and not local.holds_programmes(haid)
            # Read before the programme is shown, since after that what the
            # appliance reports would pass for this programme's own. What goes
            # along is shown too, for the same reason: it says a moment later
            # what it now holds, and a start pressed sooner goes by this.
            carried = carried_options(appliance, program)
            described = appliance.model.options.get(program, {})
            along = {
                key: asked_for(described[key], value)
                for key, value in carried.items()
                if local.wants_every_option(haid, starting)
            }
            with (
                self._showing(haid, vars, {"selected": program}),
                self._showing(haid, lambda one: one.options, along),
            ):
                if starting:
                    await self._start_locally(local, appliance, program, carried)
                else:
                    await local.program(haid, program, {}, start=False, extra=carried)
            # Only the cloud is looked at again: an appliance reached directly
            # pushes the change back itself, and a look would spend cloud quota
            # and overwrite the local view with the cloud's laggier one.
            return
        await self.api.set_program(haid, SELECTED, program, [])
        appliance.selected = program
        await self._read_options(appliance, program)
        self.async_set_updated_data(self.data)
        self._look_again(haid)

    async def start_program(self, haid: str) -> None:
        """Start whatever the appliance is set to do, with what was held back."""
        appliance = self.data[haid]
        program = appliance.selected
        if program is None:
            raise HomeConnectError("nothing is selected to start")
        if (local := self._local_for(haid)) is not None:
            await self._start_locally(
                local, appliance, program, carried_options(appliance, program)
            )
            return
        # As it is when asked, since another start may let go of it meanwhile.
        held = dict(appliance.pending)
        named, takes = await self._set_to(haid, program)
        held |= appliance.pending
        self._let_go(appliance, held, takes)
        options = [{"key": key, "value": one} for key, one in (named | held).items()]
        await self.api.set_program(haid, ACTIVE, program, options)
        self._was_sent(appliance, held)
        self._look_again(haid)

    @callback
    def _was_sent(self, appliance: Appliance, sent: dict[str, Any]) -> None:
        """Hold no more what the appliance has been sent, nor show it as held."""
        appliance.no_longer_held(sent)
        self._show_held()

    def _show_held(self) -> None:
        """Set up again meanwhile, the entry has other entities to show it."""
        if (data := getattr(self.config_entry, "runtime_data", None)) is not None:
            data.coordinator.async_update_listeners()

    @callback
    def _let_go(
        self, appliance: Appliance, held: dict[str, Any], takes: dict[str, Feature]
    ) -> None:
        """Give up on a start where something held back is not for it.

        Without its delay it would go at once, so it does not go unsaid.
        """
        if left := appliance.let_go(held, takes):
            self._show_held()
            raise HomeConnectError(
                f"{left} is not offered for this programme and has been dropped. "
                "Starting again goes without it"
            )

    async def _set_to(
        self, haid: str, program: str
    ) -> tuple[dict[str, Any], dict[str, Feature]]:
        """What a start on the cloud is to name, and what the programme takes.

        A start is reported to take nothing over from the selected slot and to
        run what it does not name at the defaults, and to be refused whole
        for naming an option not taken at the moment. So both are asked for
        now, and where either is not to be had there is no start. A favourite,
        which the cloud describes nothing of, is started without naming any.
        """
        takes: dict[str, Feature] = {}
        try:
            takes = features(await self.api.program_options(haid, program), OPTION)
        except HomeConnectRefused as refused:
            if refused.key != UNSUPPORTED_PROGRAM:
                self._look_again(haid)
                raise
        # Last, so that a change made since the start was asked for is in it.
        selected = await self.api.program(haid, SELECTED)
        if selected is None or selected.get("key") != program:
            self._look_again(haid)
            raise HomeConnectError("the cloud does not say that programme is set now")
        return named_at_start(option_values(selected), takes), takes

    async def _start_locally(
        self,
        local: LocalControl,
        appliance: Appliance,
        program: str,
        carried: dict[str, Any],
    ) -> None:
        """Start a programme on an appliance talked to directly.

        Whatever was held back travels with the programme, which is what the
        slot takes: the programme and the set of options it is to run with, in
        one message. It is held until the appliance has taken it, so that a
        second start asked for meanwhile, or after a failure, does not leave
        it out.
        """
        sent = dict(appliance.pending)
        if (takes := appliance.model.options.get(program)) is not None:
            # Nothing is said of one withdrawn for now, which the appliance
            # refuses itself.
            self._let_go(appliance, sent, takes)
        try:
            await local.program(appliance.id, program, sent, start=True, extra=carried)
        except asyncio.CancelledError:
            # It has gone out, whether or not anybody waits for the answer.
            self._was_sent(appliance, sent)
            raise
        self._was_sent(appliance, sent)

    async def stop_program(self, haid: str) -> None:
        """Stop whatever the appliance is doing.

        Talked to directly there is no programme slot to empty, so what stops
        a programme is the command for stopping one, which an appliance that
        runs programmes describes along with the rest.
        """
        if (local := self._local_for(haid)) is not None:
            await local.write(haid, ABORT, True)
            return
        await self.api.stop_program(haid)
        self._look_again(haid)

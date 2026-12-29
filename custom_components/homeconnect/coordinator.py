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
time. Pause and resume are the exception: an idle oven is reported to list
neither, so they are asked for until it has. The second is pushed as it
happens and only polled as a backstop.

The cloud counts every call against a quota, so the aim throughout is to ask
as little as possible: the stream carries the changes, and a fresh look is
only arranged when something happened that the stream cannot describe.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import ACTIVE, SELECTED, HomeConnectApi
from .capability import (
    COMMAND_WHEN,
    OPTION,
    POWER_STATE,
    SETTING,
    Feature,
    Reading,
    feature,
    leaf,
    reading,
)
from .const import CONF_TRANSPORT, DOMAIN, LOCAL, MIXED
from .errors import (
    HomeConnectAuthError,
    HomeConnectConnectionError,
    HomeConnectError,
    HomeConnectRefused,
    HomeConnectTooManyRequests,
)
from .events import Event
from .http import issue_id
from .local import LocalControl, sort
from .store import model_store

_LOGGER = logging.getLogger(__name__)

# Where an appliance says what it is doing and whether it is on. A change to
# either moves what it will accept, which is not something the stream
# describes, so it is worth another look when one of them moves.
OPERATION_STATE = "BSH.Common.Status.OperationState"
DOOR_STATE = "BSH.Common.Status.DoorState"
REMOTE_CONTROL = "BSH.Common.Status.RemoteControlActive"
REMOTE_START = "BSH.Common.Status.RemoteControlStartAllowed"

# Where the two programme slots are reported when they change. The stream
# names them this way; the API calls the same two things active and selected.
ACTIVE_PROGRAM = "BSH.Common.Root.ActiveProgram"
SELECTED_PROGRAM = "BSH.Common.Root.SelectedProgram"

# What stops a programme on an appliance talked to directly.
ABORT = "BSH.Common.Command.AbortProgram"

# The appliance type the app starts a programme on as it is picked, since its
# selected slot is read only. Only ever seen on a hood.
HOOD = "Hood"

# A hood's two fan levels and what each reads when it is off. The app sets
# one to a stage with the other off, so the hood is never asked to run both,
# and never offers off as a stage of its own.
FAN_OFF = {
    "Cooking.Common.Option.Hood.VentingLevel": "Cooking.Hood.EnumType.Stage.FanOff",
    "Cooking.Common.Option.Hood.IntensiveLevel": (
        "Cooking.Hood.EnumType.IntensiveStage.IntensiveStageOff"
    ),
}

# What a change to one of these is a sign of: the appliance has moved into a
# state where a different set of programmes and options applies.
UNSETTLING = frozenset(
    {ACTIVE_PROGRAM, SELECTED_PROGRAM, OPERATION_STATE, POWER_STATE, DOOR_STATE}
)

# Long enough that a burst of events arriving together, which is what the end
# of a cycle looks like, costs one look rather than six.
SETTLE = 3.0

# What one appliance's complaint is filed under, with a digest of its id.
NEVER_ANSWERED = "never_answered"

SCAN_INTERVAL = timedelta(minutes=1)
# Once the cloud is really pushing, polling is only there to catch what a
# dropped connection missed.
SCAN_INTERVAL_STREAMING = timedelta(minutes=30)


@dataclass
class Model:
    """What one model of appliance can do, which does not change.

    Held apart from what the appliance is doing, because the two are read at
    different times and only this half is worth keeping.
    """

    settings: dict[str, Feature] = field(default_factory=dict)
    commands: tuple[str, ...] = ()
    # By programme, since a programme decides what can be adjusted about it.
    options: dict[str, dict[str, Feature]] = field(default_factory=dict)
    # Whether an appliance of this model has ever answered these questions. An
    # appliance that was switched off at the wall when this started answers
    # only that it exists, and an empty description is not an answer to keep.
    described: bool = False

    def as_stored(self) -> dict[str, Any]:
        return {
            "settings": _stored(self.settings),
            "commands": list(self.commands),
            "options": {
                program: _stored(options) for program, options in self.options.items()
            },
            "described": self.described,
        }

    @classmethod
    def from_stored(cls, stored: Any) -> Model | None:
        """Read one back, or nothing at all if it does not read.

        What is on disk was written by a version of this that may not be the
        one reading it. Anything that does not come back as it went in is
        dropped whole, and the appliance is asked again.
        """
        if not isinstance(stored, dict):
            return None
        try:
            return cls(
                settings=_restored(stored["settings"]),
                commands=tuple(str(key) for key in stored["commands"]),
                options={
                    str(program): _restored(options)
                    for program, options in stored["options"].items()
                    # A refusal used to be kept as there being none.
                    if options
                },
                described=bool(stored["described"]),
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            _LOGGER.debug("a stored model description no longer reads, dropping it")
            return None


def carried_options(appliance: Appliance, program: str) -> dict[str, Any]:
    """What the programme is set to run with, for an appliance that wants
    every option named with it. Whether it does is the description's to say,
    so local control decides whether these go.

    The readings belong to the programme the appliance is on. Another one
    starts at the defaults its description gives: a hood starts a programme
    the moment it is picked, while what it reports is still the last one's.
    """
    described = appliance.model.options.get(program, {})
    own = program == appliance.program
    carried = {}
    for key, option in described.items():
        if not option.writable:
            continue
        if own:
            held = appliance.options.get(key)
            value = held.value if held is not None else None
        else:
            value = option.default
        if value is not None:
            carried[key] = value
    return carried


def _with_other_fan_off(appliance: Appliance, key: str, value: Any) -> dict[str, Any]:
    """An option for a hood to start its programme again with, and the other
    fan level off alongside where one is set to a stage and the programme
    lets the other be set to off."""
    options = {key: value}
    if key not in FAN_OFF or value == FAN_OFF[key]:
        return options
    for other, off in FAN_OFF.items():
        described = appliance.option(other)
        if (
            other != key
            and described is not None
            and described.writable_now
            and off in described.values
        ):
            options[other] = off
    return options


@dataclass
class Appliance:
    """One appliance, what it can do and what it is doing."""

    id: str
    name: str
    brand: str
    vib: str
    enumber: str
    type: str
    serial: str
    connected: bool
    model: Model
    status: dict[str, Reading] = field(default_factory=dict)
    settings: dict[str, Reading] = field(default_factory=dict)
    # An event is a thing that is either happening or not, so nothing
    # describes one beyond what it is doing at the moment.
    events: dict[str, Reading] = field(default_factory=dict)
    # The programmes on offer in the state the appliance is in now, and what
    # the cloud calls each of them in the user's own language.
    programs: tuple[str, ...] = ()
    program_names: dict[str, str] = field(default_factory=dict)
    active: str | None = None
    selected: str | None = None
    options: dict[str, Reading] = field(default_factory=dict)
    # Options that can only be given as a programme starts, held until it does.
    pending: dict[str, Any] = field(default_factory=dict)

    @property
    def program(self) -> str | None:
        """The programme the options belong to, which is what it is doing."""
        return self.active or self.selected

    @property
    def option_keys(self) -> tuple[str, ...]:
        """What the current programme can be adjusted by."""
        if self.program is None:
            return ()
        return tuple(self.model.options.get(self.program, {}))

    def option(self, key: str) -> Feature | None:
        """How one option of the current programme is described."""
        if self.program is None:
            return None
        return self.model.options.get(self.program, {}).get(key)

    def any_option(self, key: str) -> Feature | None:
        """How this option is described by whichever programme describes it.

        An entity for an option outlives the programme it first appeared
        under, so it needs something to say about itself while a programme
        that has never heard of it is selected. Any description will do for
        that: what it is measured in and what sort of thing it is do not move
        between programmes, and the parts that do are read from the programme
        actually in force.
        """
        found = self.option(key)
        if found is not None:
            return found
        for options_of in self.model.options.values():
            described = options_of.get(key)
            if described is not None:
                return described
        return None

    @property
    def running(self) -> bool:
        """Whether a programme is under way."""
        return self.active is not None

    @property
    def remote_start(self) -> bool:
        """Whether the appliance will let a programme be started from here.

        An appliance that says nothing about it has no such lock, and one that
        has is arming it at the machine itself, which nothing here can do.
        """
        told = self.status.get(REMOTE_START)
        return True if told is None else bool(told.value)

    @property
    def remote_control(self) -> bool:
        """Whether the appliance will take instructions from here at all."""
        told = self.status.get(REMOTE_CONTROL)
        return True if told is None else bool(told.value)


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
        self._streaming = False
        self._settling: dict[str, CALLBACK_TYPE] = {}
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
        # Appliances we have said something about, so that what is said can
        # be taken back when it stops being true.
        self._complained_about: set[str] = set()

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
        await self._store.async_save(
            {name: model.as_stored() for name, model in self._models.items()}
        )

    # Polling

    async def _async_update_data(self) -> dict[str, Appliance]:
        """Read the whole account, which is what a poll is for."""
        try:
            listed = await self.api.appliances()
        except HomeConnectAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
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
                raise ConfigEntryAuthFailed(str(err)) from err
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
        return appliances

    @callback
    def _report(self, appliances: dict[str, Appliance]) -> None:
        """Say plainly when an appliance is on the account and never answers.

        Such an appliance gets one entity saying it is disconnected and no
        explanation, which reads like the integration failing when it is the
        appliance declining to talk to the cloud at all. Only one that has
        never once answered is worth raising: a machine that used to work and
        is switched off today is not something to repair.

        Only one reached through the cloud: one reached directly never talks
        to the cloud here, and one local control could not learn has a
        repair of its own saying why.
        """
        silent = {
            haid
            for haid, appliance in appliances.items()
            if not appliance.connected
            and not appliance.model.described
            and not self.reached_locally(haid)
        }
        for haid in self._complained_about - silent:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id(NEVER_ANSWERED, haid))
        for haid in silent:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id(NEVER_ANSWERED, haid),
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="never_answered",
                translation_placeholders={
                    "name": appliances[haid].name,
                    "type": appliances[haid].type or "appliance",
                },
            )
        self._complained_about = silent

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
            # By the same reference the appliance held before, so a start-only
            # option set while this read is under way is not lost when the
            # appliance built here replaces the one it was set on.
            pending=held.pending if held else {},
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
        self._describe_locally(appliance, local)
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

    @staticmethod
    def _describe_locally(appliance: Appliance, local: LocalControl) -> None:
        described = local.described(appliance.id)
        appliance.model.settings = described.settings
        appliance.model.options = described.options
        appliance.model.commands = described.commands
        appliance.model.described = local.knows(appliance.id)
        appliance.programs = described.programs

    @callback
    def described_locally(self, haid: str) -> None:
        """One appliance has said its description now stands differently."""
        appliance = (self.data or {}).get(haid)
        local = self.local
        if appliance is None or local is None:
            return
        self._describe_locally(appliance, local)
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
        appliance.status = _readings(await self.api.status(haid))
        appliance.settings = _readings(await self.api.settings(haid))
        appliance.events = _readings(await self.api.events(haid))
        await self._read_programs(appliance)

    async def _read_programs(self, appliance: Appliance) -> None:
        """Which programmes are on offer, which one is set, and its options."""
        haid = appliance.id
        offered = await self.api.available_programs(haid)
        appliance.programs = _keys(offered)
        active = await self.api.program(haid, ACTIVE)
        selected = await self.api.program(haid, SELECTED)
        appliance.program_names = _named(offered) | _named([active, selected])
        appliance.active = str(active["key"]) if active and active.get("key") else None
        appliance.selected = (
            str(selected["key"]) if selected and selected.get("key") else None
        )
        # Where both slots are filled they describe the same programme, and
        # what it is doing beats what it was set up to do.
        appliance.options = _option_values(selected) | _option_values(active)
        if appliance.program is not None:
            await self._read_options(appliance, appliance.program)
        await self._read_commands(appliance)

    async def _read_commands(self, appliance: Appliance) -> None:
        """Ask again for a command that belongs to where the cycle now is.

        An oven described while it was idle is reported to be missing pause
        and resume, and nothing documents when they are listed. Each time it
        runs or pauses it is asked once more, until they are known. What was
        learnt before is kept.
        """
        state = appliance.status.get(OPERATION_STATE)
        point = leaf(str(state.value)) if state is not None else ""
        model = appliance.model
        if not any(
            point in points and key not in model.commands
            for key, points in COMMAND_WHEN.items()
        ):
            self._asked_at.pop(appliance.id, None)
            return
        # Without remote control it takes no command, so the answer would not
        # be the one to go by.
        if not appliance.remote_control or self._asked_at.get(appliance.id) == point:
            return
        try:
            found = _keys(await self.api.commands(appliance.id))
        except HomeConnectConnectionError as err:
            # The rest has been read by now and is worth keeping without it.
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
        appliance.model.options[program] = _features(described, OPTION)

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
        model.commands = _keys(await self.api.commands(haid))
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
        """Give up on every look that has not happened yet."""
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
        asked = _asked_for(self.data[haid].model.settings.get(key), value)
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
        and quietly ignores it.
        """
        appliance = self.data[haid]
        described = appliance.option(key)
        if described is not None and described.start_only:
            appliance.pending[key] = value
            self.async_set_updated_data(self.data)
            return
        if (local := self._local_for(haid)) is not None:
            await self._option_locally(local, appliance, key, value)
            return
        await self.api.set_option(
            haid, ACTIVE if appliance.running else SELECTED, key, value
        )
        appliance.options[key] = _asked_for(described, value)
        self.async_set_updated_data(self.data)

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
            sent = _with_other_fan_off(appliance, key, value)
        asked = {
            name: _asked_for(appliance.option(name), one) for name, one in sent.items()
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
                key: _asked_for(described[key], value)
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
        options = [
            {"key": key, "value": value} for key, value in appliance.pending.items()
        ]
        await self.api.set_program(haid, ACTIVE, program, options)
        appliance.pending.clear()
        self._look_again(haid)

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
        one message. It is let go of as it is sent, so that an option arriving
        mid-write waits for the next start, and is held again where the start
        fails, so that trying again does not leave it out.
        """
        sent = dict(appliance.pending)
        appliance.pending.clear()
        try:
            await local.program(appliance.id, program, sent, start=True, extra=carried)
        except Exception:
            for key, value in sent.items():
                appliance.pending.setdefault(key, value)
            raise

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


def _features(described: list[dict[str, Any]], kind: str) -> dict[str, Feature]:
    """A list of descriptions as the features they describe."""
    found = (feature(node, kind) for node in described)
    return {one.key: one for one in found if one is not None}


def _keys(described: list[dict[str, Any]]) -> tuple[str, ...]:
    """What a list of descriptions describes, by key alone."""
    return tuple(str(found["key"]) for found in described if found.get("key"))


def _named(described: Sequence[dict[str, Any] | None]) -> dict[str, str]:
    """What the cloud calls each of these, where it said."""
    return {
        str(node["key"]): str(node["name"])
        for node in described
        if node and isinstance(node.get("key"), str) and node.get("name")
    }


def _readings(described: list[dict[str, Any]]) -> dict[str, Reading]:
    """A list of things the cloud reported, by the key of each."""
    return {
        str(node["key"]): reading(node)
        for node in described
        if isinstance(node.get("key"), str)
    }


def _option_values(program: dict[str, Any] | None) -> dict[str, Reading]:
    """What a programme reports for its own options."""
    if not program:
        return {}
    options = program.get("options")
    if not isinstance(options, list):
        return {}
    return _readings([option for option in options if isinstance(option, dict)])


def _asked_for(described: Feature | None, value: Any) -> Reading:
    """A reading standing for a value we have just sent.

    The appliance will report it back with its own name for it in a moment.
    Until then the name the description carries is the best there is, and
    where there is none the value stands for itself.
    """
    shown = described.shown.get(value) if described and described.shown else None
    return Reading(value=value, shown=shown, unit=described.unit if described else None)


def _stored(features: dict[str, Feature]) -> dict[str, Any]:
    """Descriptions in a shape that survives being written out and read back.

    Only the description is kept. What a setting happened to hold when it was
    first read is not something to remember for the next start, and writing it
    down invites showing it again months later as though it were the truth.
    """
    return {
        key: {
            name: (list(value) if isinstance(value, tuple) else value)
            for name, value in vars(found).items()
            if name != "value"
        }
        for key, found in features.items()
    }


def _restored(stored: Any) -> dict[str, Feature]:
    """Descriptions as they were written out, back as what they describe.

    Written down, a list of values is a list. Read back it has to be a tuple
    again, since a description is meant to be a thing that cannot change under
    whatever is holding it.
    """
    return {
        str(key): Feature(
            key=str(found["key"]),
            kind=str(found["kind"]),
            unit=found.get("unit"),
            type=str(found.get("type") or ""),
            access=str(found.get("access") or "read"),
            values=tuple(found.get("values") or ()),
            shown=found.get("shown"),
            minimum=found.get("minimum"),
            maximum=found.get("maximum"),
            step=found.get("step"),
            default=found.get("default"),
            execution=found.get("execution"),
        )
        for key, found in stored.items()
    }

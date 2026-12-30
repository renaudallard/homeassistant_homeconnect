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

"""One appliance: what it can do and what it is doing.

Nothing here asks anything of the cloud or of the appliance. The coordinator
does that, and this is what it fills in and the entities read.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .capability import Feature, Reading
from .names import readable

_LOGGER = logging.getLogger(__name__)

# Where an appliance says what it is doing and whether it is on. A change to
# either moves what it will accept, which is not something the stream
# describes, so it is worth another look when one of them moves.
OPERATION_STATE = "BSH.Common.Status.OperationState"
DOOR_STATE = "BSH.Common.Status.DoorState"
REMOTE_CONTROL = "BSH.Common.Status.RemoteControlActive"
REMOTE_START = "BSH.Common.Status.RemoteControlStartAllowed"

# A hood's two fan levels and what each reads when it is off. The app sets
# one to a stage with the other off, so the hood is never asked to run both,
# and never offers off as a stage of its own.
FAN_OFF = {
    "Cooking.Common.Option.Hood.VentingLevel": "Cooking.Hood.EnumType.Stage.FanOff",
    "Cooking.Common.Option.Hood.IntensiveLevel": (
        "Cooking.Hood.EnumType.IntensiveStage.IntensiveStageOff"
    ),
}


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


def named_at_start(
    held: Mapping[str, Reading], takes: Mapping[str, Feature]
) -> dict[str, Any]:
    """What a programme on the cloud is set to that its start is to name.

    An option given only at a start is left to the user. The appliance
    reports a finishing time there that nobody asked for.
    """
    return {
        key: one.value
        for key, one in held.items()
        if one.value is not None
        and (option := takes.get(key)) is not None
        and option.writable
        and not option.start_only
    }


def with_other_fan_off(appliance: Appliance, key: str, value: Any) -> dict[str, Any]:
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

    def let_go(self, held: dict[str, Any], takes: Mapping[str, Feature]) -> str:
        """Drop what of these a programme is not said to take, and name it.

        It is reported to get a start refused, and set for another programme
        it cannot be changed while this one is set. A delay set back to none
        is dropped as well, and is nothing to name.
        """
        lost = []
        for key in list(held):
            option = takes.get(key)
            if option is not None and option.writable:
                continue
            self.pending.pop(key, None)
            if held.pop(key):
                lost.append(readable(key))
        return ", ".join(lost)

    def no_longer_held(self, sent: dict[str, Any]) -> None:
        """Drop what has been sent. What was set since is for the next start."""
        for key, value in sent.items():
            if key in self.pending and self.pending[key] == value:
                del self.pending[key]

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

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

"""Finds appliances on the local network.

Each one shouts its address when it feels like it. This listens, and says
where the one the account names was last heard.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.core import HomeAssistant, callback
from zeroconf import ServiceStateChange
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo

from .http import bare_id

_LOGGER = logging.getLogger(__name__)

SERVICE = "_homeconnect._tcp.local."

# How long to give an appliance to answer when asked where it is.
RESOLVE = 5.0


def _preferred(addresses: list[str]) -> str | None:
    """The address most likely to answer, out of what an appliance shouts.

    An IPv4 address before any IPv6 one, because a home network routes it
    where it may not route to an appliance's own IPv6, and a link-local IPv6
    last of all, since reaching one needs a scope the connection does not
    carry. An appliance that offers only IPv6 is still reached by it.
    """
    if not addresses:
        return None

    def rank(address: str) -> int:
        host = address.split("%", 1)[0].lower()
        if ":" not in host:
            return 0
        return 2 if host.startswith(("fe8", "fe9", "fea", "feb")) else 1

    return min(addresses, key=rank)


def _plainly(text: str) -> str:
    """A name with the punctuation taken out, for comparing one to another."""
    return "".join(letter for letter in text.lower() if letter.isalnum())


@dataclass(frozen=True)
class Where:
    """Where one appliance is, as it shouted it or as the user gave it.

    Only an appliance names a port. Without one it is the usual port for the
    way the appliance talks.
    """

    host: str
    port: int | None = None


class Finder:
    """Listens for appliances shouting their address on the local network.

    An appliance is matched to the account's idea of it by its identifier
    turning up somewhere in what it shouts: in the service name, in the name
    of the machine, or in one of the fields beside them. Which of the three
    differs between models, and reading all of them costs nothing.
    """

    def __init__(self, hass: HomeAssistant, on_found: Callable[[], None]) -> None:
        self._hass = hass
        self._on_found = on_found
        self._browser: AsyncServiceBrowser | None = None
        self._found: dict[str, Where] = {}

    async def start(self) -> None:
        from homeassistant.components import zeroconf

        instance = await zeroconf.async_get_async_instance(self._hass)
        self._browser = AsyncServiceBrowser(
            instance.zeroconf, [SERVICE], handlers=[self._changed]
        )

    async def stop(self) -> None:
        browser, self._browser = self._browser, None
        if browser is not None:
            await browser.async_cancel()

    def where(self, haid: str) -> Where | None:
        """Where an appliance is, if it has been heard from."""
        wanted = _plainly(haid)
        # An appliance may shout its id without the account's trailing index.
        bare = _plainly(bare_id(haid))
        for shouted, where in self._found.items():
            if wanted in shouted or shouted in wanted or bare in shouted:
                return where
        return None

    @callback
    def _changed(
        self,
        zeroconf: Any,
        service_type: str,
        name: str,
        state_change: ServiceStateChange,
    ) -> None:
        if state_change is ServiceStateChange.Removed:
            # An appliance that stops announcing keeps its last address rather
            # than being dropped: it shouts when it feels like it, and a kept
            # address is what reaches one gone quiet. A move announces itself
            # as a change, which resolves afresh and overwrites the address.
            return
        self._hass.async_create_task(self._ask(zeroconf, service_type, name))

    async def _ask(self, zeroconf: Any, service_type: str, name: str) -> None:
        """Ask an appliance that has just spoken where exactly it is."""
        info = AsyncServiceInfo(service_type, name)
        try:
            async with asyncio.timeout(RESOLVE + 1):
                if not await info.async_request(zeroconf, RESOLVE * 1000):
                    return
        except TimeoutError:
            return
        where = _preferred(info.parsed_scoped_addresses())
        if where is None or info.port is None:
            return
        said = [name, info.server or ""]
        said += [
            value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)
            for value in (info.properties or {}).values()
            if value is not None
        ]
        self._found[_plainly(" ".join(said))] = Where(where, info.port)
        _LOGGER.debug("%s is at %s port %s", name, where, info.port)
        self._on_found()

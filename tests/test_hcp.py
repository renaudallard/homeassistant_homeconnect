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

"""Talking to an appliance directly.

The protocol half is driven against a real websocket server standing in for
an appliance, so what is checked is what actually goes over a socket rather
than what a mock was told to expect.
"""

from __future__ import annotations

import asyncio
import json
import logging
from base64 import urlsafe_b64encode
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import urlparse

import aiohttp
import pytest
from aiohttp import web

from custom_components.homeconnect.errors import (
    HomeConnectConnectionError,
    HomeConnectError,
    HomeConnectRefused,
)
from custom_components.homeconnect.hcp import (
    CIPHERS,
    REMEMBERED,
    HcpLink,
    Note,
    Sealed,
    context,
)

KEY = urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")
IV = urlsafe_b64encode(bytes(range(16))).decode().rstrip("=")


PSK = bytes(range(32))
VECTOR = bytes(range(16))


class TheirEnd(Sealed):
    """The appliance's side of the same conversation.

    The two directions are stamped differently on purpose, so a message
    cannot be replayed back the way it came. The appliance therefore signs
    with the stamp we check for, and checks for the one we sign with.
    """

    OUTWARD = Sealed.INWARD
    INWARD = Sealed.OUTWARD


def pair() -> tuple[Sealed, TheirEnd]:
    """Both ends of one conversation."""
    return Sealed(PSK, VECTOR), TheirEnd(PSK, VECTOR)


def test_a_message_comes_back_as_it_went() -> None:
    ours, theirs = pair()
    sealed = ours.seal('{"resource":"/ro/values"}')
    assert b"resource" not in sealed
    assert theirs.open(sealed) == '{"resource":"/ro/values"}'


def test_a_message_nobody_stamped_is_refused() -> None:
    ours, theirs = pair()
    sealed = ours.seal("{}")
    with pytest.raises(HomeConnectError, match="not stamped"):
        theirs.open(sealed[:-1] + bytes([sealed[-1] ^ 0xFF]))


def test_a_message_stamped_the_wrong_way_round_is_refused() -> None:
    """Which is what a message played back down the way it came looks like."""
    ours, _ = pair()
    reading = Sealed(PSK, VECTOR)
    with pytest.raises(HomeConnectError, match="not stamped"):
        reading.open(ours.seal("{}"))


def test_a_message_that_is_too_short_is_refused() -> None:
    _, theirs = pair()
    with pytest.raises(HomeConnectError, match="wrong length"):
        theirs.open(b"short")


def test_messages_have_to_arrive_in_the_order_they_were_sent() -> None:
    """Each stamp covers the one before it, so a gap cannot be read over."""
    ours, theirs = pair()
    first = ours.seal('{"one":1}')
    second = ours.seal('{"two":2}')
    with pytest.raises(HomeConnectError):
        theirs.open(second)
    assert theirs.open(first) == '{"one":1}'


def test_the_padding_is_never_nothing() -> None:
    """A message landing exactly on the block size gets a whole block of
    padding, since one byte of it would read as none at all."""
    ours, _ = pair()
    for length in range(1, 40):
        sealed = ours.seal("x" * length)
        assert (len(sealed) - Sealed.STAMP) % 16 == 0


def test_two_messages_run_one_cipher_between_them() -> None:
    """Each message continues the one before, so a replay cannot be read."""
    ours, _ = pair()
    first = ours.seal("{}")
    second = ours.seal("{}")
    assert first[: -Sealed.STAMP] != second[: -Sealed.STAMP]


class Appliance:
    """A websocket that answers the way an appliance does, encryption and all."""

    def __init__(self) -> None:
        self.heard: list[dict[str, Any]] = []
        # The names of the headers it was opened with.
        self.headers: set[str] = set()
        self.ready = asyncio.Event()
        # What it answers when told to set something. One that takes it answers
        # with no code, which is what none here means.
        self.refusal: int | None = None
        # Whether it hangs up on a write rather than answer it.
        self.hangs_up = False
        self._end = TheirEnd(PSK, VECTOR)

    async def _say(self, socket: web.WebSocketResponse, said: dict[str, Any]) -> None:
        await socket.send_bytes(self._end.seal(json.dumps(said, separators=(",", ":"))))

    async def handler(self, request: web.Request) -> web.WebSocketResponse:
        self.headers = {name.lower() for name in request.headers}
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        # The appliance opens the conversation, not the other way round.
        await self._say(
            socket,
            {
                "sID": 4242,
                "msgID": 1,
                "resource": "/ei/initialValues",
                "version": 2,
                "action": "POST",
                "data": [{"edMsgID": 77}],
            },
        )
        async for message in socket:
            if message.type is not aiohttp.WSMsgType.BINARY:
                continue
            said = json.loads(self._end.open(message.data))
            self.heard.append(said)
            if said.get("resource") == "/ro/allMandatoryValues":
                await self._say(
                    socket,
                    {
                        "sID": 4242,
                        "msgID": said["msgID"],
                        "resource": "/ro/allMandatoryValues",
                        "version": 1,
                        "action": "RESPONSE",
                        "data": [{"uid": 256, "value": 2}, {"uid": 257, "value": 5}],
                    },
                )
                self.ready.set()
            if said.get("action") == "POST" and self.hangs_up:
                break
            if said.get("action") == "POST":
                # An answer carries the number of the message it is answering,
                # and a code where it is a refusal, and nothing else at all.
                answer = {
                    "sID": 4242,
                    "msgID": said["msgID"],
                    "resource": said["resource"],
                    "version": 1,
                    "action": "RESPONSE",
                }
                if self.refusal is not None:
                    answer["code"] = self.refusal
                await self._say(socket, answer)
        return socket


@pytest.fixture
async def appliance(socket_enabled: None) -> AsyncGenerator[tuple[Appliance, int]]:
    """One standing in, on a port of its own.

    A real server on a real socket speaking the real protocol, so what is
    checked is what actually goes over one. The harness blocks sockets by
    default, which is why this asks for them back.
    """
    pretend = Appliance()
    app = web.Application()
    app.router.add_get("/homeconnect", pretend.handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    # Port zero means the machine picks one, which keeps two tests running at
    # once from colliding. The site says which it got, as the address it is
    # serving on.
    port = int(urlparse(site.name).port or 0)
    yield pretend, port
    await runner.cleanup()


@pytest.fixture
async def session() -> AsyncGenerator[aiohttp.ClientSession]:
    made = aiohttp.ClientSession()
    yield made
    await made.close()


def link_to(
    session: aiohttp.ClientSession,
    port: int,
    on_values: Any = None,
    on_connected: Any = None,
) -> HcpLink:
    """A link to the stand in, which encrypts the messages rather than the
    connection, that being the flavour a plain socket can carry."""
    return HcpLink(
        session,
        "127.0.0.1",
        KEY,
        IV,
        on_values or (lambda _v: None),
        on_connected or (lambda _c: None),
        port=port,
    )


def running(link: HcpLink) -> None:
    link.start(lambda coro: asyncio.get_running_loop().create_task(coro))


async def test_the_appliance_opens_and_we_take_it_up(
    appliance: tuple[Appliance, int], session: aiohttp.ClientSession
) -> None:
    pretend, port = appliance
    seen: list[dict[int, Any]] = []
    opened: list[bool] = []
    link = link_to(session, port, seen.append, opened.append)
    running(link)
    async with asyncio.timeout(10):
        await pretend.ready.wait()
        while not seen:
            await asyncio.sleep(0.01)
    await link.stop()

    said = [one["resource"] for one in pretend.heard]
    # It is told what it is talking to before anything is asked of it.
    assert said[0] == "/ei/initialValues"
    assert pretend.heard[0]["action"] == "RESPONSE"
    assert pretend.heard[0]["data"][0]["deviceType"] == "Application"
    # Who it says it is, which an appliance allows one connection per.
    assert pretend.heard[0]["data"][0]["deviceID"] == "homeassistant"
    # Then what it can do, and everything it is holding.
    assert "/ci/services" in said
    assert "/ro/allMandatoryValues" in said
    # The session and the number it handed us are carried back.
    assert pretend.heard[1]["sID"] == 4242
    assert pretend.heard[1]["msgID"] == 77
    assert seen == [{256: 2, 257: 5}]
    assert opened == [True]


async def test_it_is_not_told_of_an_origin(
    appliance: tuple[Appliance, int], session: aiohttp.ClientSession
) -> None:
    """Some ovens refuse to open the conversation over a blank one."""
    pretend, port = appliance
    link = link_to(session, port)
    running(link)
    async with asyncio.timeout(10):
        await pretend.ready.wait()
    await link.stop()
    assert "sec-websocket-key" in pretend.headers
    assert "origin" not in pretend.headers


async def test_the_identity_announced_is_the_one_it_was_given(
    appliance: tuple[Appliance, int], session: aiohttp.ClientSession
) -> None:
    """An appliance allows one connection per identity and evicts a second
    that reuses one, so two clients that mean to sit side by side have to
    announce different things. What is announced is what was asked for."""
    pretend, port = appliance
    link = HcpLink(
        session,
        "127.0.0.1",
        KEY,
        IV,
        lambda _v: None,
        lambda _c: None,
        identifier="a-name-of-its-own",
        port=port,
    )
    running(link)
    async with asyncio.timeout(10):
        await pretend.ready.wait()
    await link.stop()
    assert pretend.heard[0]["data"][0]["deviceID"] == "a-name-of-its-own"


async def test_setting_something_goes_by_the_number_it_goes_by(
    appliance: tuple[Appliance, int], session: aiohttp.ClientSession
) -> None:
    pretend, port = appliance
    link = link_to(session, port)
    running(link)
    async with asyncio.timeout(10):
        await pretend.ready.wait()
        await link.write(256, 1)
        while not any(one["resource"] == "/ro/values" for one in pretend.heard):
            await asyncio.sleep(0.01)
    await link.stop()

    written = next(one for one in pretend.heard if one["resource"] == "/ro/values")
    assert written["action"] == "POST"
    assert written["data"] == [{"uid": 256, "value": 1}]


async def test_a_programme_goes_on_the_port_for_the_slot_it_belongs_in(
    appliance: tuple[Appliance, int], session: aiohttp.ClientSession
) -> None:
    """Choosing one for later fills the selected slot and starting one fills
    the active slot, and each takes the programme's number together with the
    options it runs with rather than one at a time."""
    pretend, port = appliance
    link = link_to(session, port)
    running(link)
    async with asyncio.timeout(10):
        await pretend.ready.wait()
        await link.program(0x2004, [], start=False)
        await link.program(0x2000, [{"uid": 0x1407, "value": True}], start=True)
        while len([one for one in pretend.heard if "Program" in one["resource"]]) < 2:
            await asyncio.sleep(0.01)
    await link.stop()

    chosen, started = [one for one in pretend.heard if "Program" in one["resource"]]
    assert chosen["resource"] == "/ro/selectedProgram"
    assert chosen["action"] == "POST"
    assert chosen["data"] == [{"program": 0x2004, "options": []}]
    assert started["resource"] == "/ro/activeProgram"
    assert started["data"] == [
        {"program": 0x2000, "options": [{"uid": 0x1407, "value": True}]}
    ]
    # And never as a value, which is what an appliance takes and ignores.
    assert not any(one["resource"] == "/ro/values" for one in pretend.heard)


async def test_an_appliance_refusing_a_write_says_what_it_refused(
    appliance: tuple[Appliance, int],
    session: aiohttp.ClientSession,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A refusal names the message it is answering and nothing else, so what
    was being set is only knowable here. Without it the log says a number was
    refused and leaves whoever pressed the button none the wiser."""
    pretend, port = appliance
    pretend.refusal = 400
    link = link_to(session, port)
    running(link)
    async with asyncio.timeout(10):
        await pretend.ready.wait()
        with pytest.raises(HomeConnectRefused, match="400"):
            await link.write(0x1401, True)
        assert "refused to set 0x1401 to True: 400" in caplog.text
        with pytest.raises(HomeConnectRefused, match="400"):
            await link.program(0x2004, [], start=False)
    await link.stop()

    assert "refused to set /ro/selectedProgram to 0x2004: 400" in caplog.text


async def test_each_write_gets_the_answer_that_is_its_own(
    session: aiohttp.ClientSession,
) -> None:
    """Several can be waiting at once, and answers need not come in order."""
    link = HcpLink(session, "hob", KEY, IV, lambda _v: None, lambda _c: None)

    def answer(number: int, **said: Any) -> Any:
        return link._handle(
            {"msgID": number, "resource": "/ro/values", "action": "RESPONSE", **said}
        )

    async with asyncio.timeout(10):
        with patch.object(link, "_write", AsyncMock()):
            first, second, third = (
                asyncio.create_task(link.write(number, True)) for number in range(3)
            )
            await asyncio.sleep(0)
            await answer(2)
            await third
            await answer(1, code=526)
            with pytest.raises(HomeConnectRefused, match="526"):
                await second
            assert not first.done()
            await answer(0)
            await first
    assert link._written == {}


async def test_an_appliance_that_never_answers_is_not_taken_for_a_yes(
    session: aiohttp.ClientSession, caplog: pytest.LogCaptureFixture
) -> None:
    """It is waited for a while and no longer. A refusal arriving after that
    is still named in the log."""
    link = HcpLink(session, "hob", KEY, IV, lambda _v: None, lambda _c: None)
    with (
        patch.object(link, "_write", AsyncMock()),
        patch("custom_components.homeconnect.hcp.ANSWER", 0.05),
    ):
        async with asyncio.timeout(10):
            with pytest.raises(HomeConnectConnectionError, match="did not say"):
                await link.write(0x1401, True)
    await link._handle({"msgID": 0, "resource": "/ro/values", "code": 400})
    assert "refused to set 0x1401 to True: 400" in caplog.text


@pytest.mark.parametrize("theirs", [True, False])
async def test_a_conversation_ending_ends_the_wait(
    appliance: tuple[Appliance, int], session: aiohttp.ClientSession, theirs: bool
) -> None:
    """Whether the appliance hangs up on the write or the entry is unloaded
    under it, nobody is left waiting for an answer that cannot come. It may
    well have been taken, so it is not called a refusal, nor a success."""
    pretend, port = appliance
    link = link_to(session, port)
    running(link)
    with patch("custom_components.homeconnect.hcp.ANSWER", 60):
        async with asyncio.timeout(10):
            await pretend.ready.wait()
            if theirs:
                pretend.hangs_up = True
                with pytest.raises(HomeConnectConnectionError, match="did not say"):
                    await link.write(0x1401, True)
            else:
                with patch.object(link, "_write", AsyncMock()):
                    writing = asyncio.create_task(link.write(0x1401, True))
                    await asyncio.sleep(0)
                    assert not writing.done()
                    await link.stop()
                    with pytest.raises(HomeConnectConnectionError, match="did not say"):
                        await writing
    assert link._written == {}
    await link.stop()


@pytest.mark.parametrize("sealed", [True, False])
@pytest.mark.parametrize(
    "error", [aiohttp.ClientConnectionResetError("closing"), OSError("gone")]
)
async def test_a_write_that_cannot_be_sent_is_an_error_of_ours(
    session: aiohttp.ClientSession, sealed: bool, error: Exception
) -> None:
    """A connection on its way down takes nothing more, and raises its own
    kind of error, which nothing above this would know what to do with."""
    link = HcpLink(session, "hob", KEY, IV, lambda _v: None, lambda _c: None)
    if not sealed:
        link._sealed = None
    failing = AsyncMock(side_effect=error)
    link._socket = Mock(closed=False, send_bytes=failing, send_str=failing)
    with pytest.raises(HomeConnectConnectionError, match="could not be told"):
        await link.write(0x1401, True)
    assert failing.await_count == 1


@pytest.mark.parametrize(
    ("said", "refused"),
    [
        ({}, False),
        ({"code": None}, False),
        ({"code": 0}, False),
        ({"code": 200}, True),
        ({"code": 526}, True),
        ({"action": "NOTIFY", "code": 526}, None),
        ({"action": "NOTIFY"}, None),
    ],
)
async def test_what_counts_as_an_answer(
    session: aiohttp.ClientSession, said: dict[str, Any], refused: bool | None
) -> None:
    """Any code but nought is a refusal, and only an answer gives one. What an
    appliance says of its own accord can carry the same number."""
    link = HcpLink(session, "hob", KEY, IV, lambda _v: None, lambda _c: None)
    with patch.object(link, "_write", AsyncMock()):
        writing = asyncio.create_task(link.write(0x1401, True))
        await asyncio.sleep(0)
        frame = {"msgID": 0, "resource": "/ro/values", "action": "RESPONSE"}
        await link._handle({**frame, **said})
        await asyncio.sleep(0)
    if refused is None:
        assert not writing.done()
        writing.cancel()
    elif refused:
        with pytest.raises(HomeConnectRefused, match=str(said["code"])):
            await writing
    else:
        await writing


async def test_a_refusal_of_something_we_never_wrote_blames_no_write(
    appliance: tuple[Appliance, int],
    session: aiohttp.ClientSession,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An appliance numbers what it says itself from a sequence of its own,
    which overlaps ours. A frame of its own carrying a code must not be read
    as the answer to a write that happens to share its number."""
    caplog.set_level(logging.DEBUG, logger="custom_components.homeconnect.hcp")
    pretend, port = appliance
    link = link_to(session, port)
    running(link)
    async with asyncio.timeout(10):
        await pretend.ready.wait()
        await link.write(0x1401, True)
        while not any(one["resource"] == "/ro/values" for one in pretend.heard):
            await asyncio.sleep(0.01)
        written = next(one for one in pretend.heard if one["resource"] == "/ro/values")
        # The appliance starting a message of its own, on that same number.
        await link._handle(
            {"msgID": written["msgID"], "resource": "/ro/descriptionChange", "code": 5}
        )
    await link.stop()

    assert "refused /ro/descriptionChange with 5" in caplog.text
    assert "refused to set" not in caplog.text

    # Nor is a frame whose number is not a number read as answering one.
    await link._handle({"msgID": "seventy-seven", "resource": "/ro/values", "code": 6})
    assert "refused /ro/values with 6" in caplog.text
    assert "refused to set" not in caplog.text


async def test_a_write_is_noted_before_it_goes_out(
    session: aiohttp.ClientSession,
) -> None:
    """An appliance on the same network answers in a few milliseconds, and the
    reader is a task of its own, so a refusal can be in hand before the
    sending call has come back. One arriving first must still find the note."""
    link = HcpLink(session, "hob", KEY, IV, lambda _v: None, lambda _c: None)
    noted: list[dict[int, str]] = []

    async def watching(message: dict[str, Any]) -> None:
        noted.append({number: note.what for number, note in link._written.items()})
        await link._handle({**message, "action": "RESPONSE", "data": None})

    with patch.object(link, "_write", watching):
        await link.write(0x1401, True)
        await link.program(0x2004, [], start=False)

    assert noted == [
        {0: "0x1401 to True"},
        {1: "/ro/selectedProgram to 0x2004"},
    ]


async def test_a_write_from_before_the_conversation_is_not_blamed_in_it(
    session: aiohttp.ClientSession,
) -> None:
    """One tried while nothing was open leaves its number behind, and the
    numbering starts again with the next conversation."""
    link = HcpLink(session, "hob", KEY, IV, lambda _v: None, lambda _c: None)
    with pytest.raises(HomeConnectError, match="not listening"):
        await link.write(0x1401, True)
    with patch.object(link, "_write", AsyncMock()):
        await link._handle(
            {
                "sID": 1,
                "msgID": 7,
                "resource": "/ei/initialValues",
                "version": 2,
                "action": "POST",
                "data": [{"edMsgID": 0}],
            }
        )
    assert link._written == {}


async def test_only_the_last_few_writes_are_kept_to_name_a_refusal(
    session: aiohttp.ClientSession,
) -> None:
    """An appliance that never answers would otherwise leave a note here for
    every write ever made, and the notes are only there to name a refusal."""
    link = HcpLink(session, "hob", KEY, IV, lambda _v: None, lambda _c: None)
    for number in range(REMEMBERED + 5):
        code = asyncio.get_running_loop().create_future()
        code.cancel()
        link._remember(number, Note(f"{number:#06x} to True", code))

    assert len(link._written) == REMEMBERED
    # The oldest go first, so the newest write can always be named.
    assert min(link._written) == 5


async def test_no_write_still_waited_for_is_forgotten(
    session: aiohttp.ClientSession,
) -> None:
    """However many go out at once, as a scene can. Otherwise the first of
    them would be said to have had no answer, when it did."""
    link = HcpLink(session, "hob", KEY, IV, lambda _v: None, lambda _c: None)
    many = REMEMBERED * 2
    with patch.object(link, "_write", AsyncMock()):
        writes = [asyncio.create_task(link.write(0x1401, True)) for _ in range(many)]
        await asyncio.sleep(0)
        for number in range(many):
            await link._handle(
                {"msgID": number, "resource": "/ro/values", "action": "RESPONSE"}
            )
        await asyncio.gather(*writes)

    # One that never went out is waited for by nobody.
    for _ in range(many):
        with pytest.raises(HomeConnectError, match="not listening"):
            await link.write(0x1401, True)
    assert len(link._written) == REMEMBERED


async def test_writing_to_an_appliance_that_is_not_listening_says_so(
    session: aiohttp.ClientSession,
) -> None:
    link = HcpLink(session, "hob", KEY, IV, lambda _v: None, lambda _c: None)
    with pytest.raises(HomeConnectError, match="not listening"):
        await link.write(1, 1)


def test_which_way_in_follows_how_it_is_secured(
    session: aiohttp.ClientSession,
) -> None:
    """An appliance that encrypts the messages speaks plain websocket; one
    that does not secures the connection instead."""
    plain = HcpLink(session, "hob", KEY, IV, lambda _v: None, lambda _c: None)
    secured = HcpLink(session, "hob", KEY, None, lambda _v: None, lambda _c: None)
    assert plain.url == "ws://hob:80/homeconnect"
    assert secured.url == "wss://hob:443/homeconnect"
    assert (
        HcpLink(
            session, "hob", KEY, None, lambda _v: None, lambda _c: None, port=8443
        ).url
        == "wss://hob:8443/homeconnect"
    )


def test_an_appliance_found_at_an_ipv6_address_is_written_with_brackets(
    session: aiohttp.ClientSession,
) -> None:
    """The colon before the port has to be told from the colons in the
    address. Without the brackets it is a different address rather than a
    malformed one, so the connection is simply made to the wrong place."""
    six = "fd74:8e83:4254:c6b0:9627:70ff:fe84:7dcd"
    assert (
        HcpLink(session, six, KEY, None, lambda _v: None, lambda _c: None).url
        == f"wss://[{six}]:443/homeconnect"
    )
    assert (
        HcpLink(session, six, KEY, IV, lambda _v: None, lambda _c: None).url
        == f"ws://[{six}]:80/homeconnect"
    )
    # An address that is not one of those is left as it is.
    assert (
        HcpLink(session, "172.20.0.209", KEY, IV, lambda _v: None, lambda _c: None).url
        == "ws://172.20.0.209:80/homeconnect"
    )


def test_the_offer_is_the_two_suites_the_app_offers() -> None:
    """An appliance takes the first of these and refuses anything that does
    not agree a fresh secret first, so the pair is offered and nothing else.
    """
    made = context(PSK)
    offered = [
        one["name"] for one in made.get_ciphers() if one["name"].startswith("ECDHE-PSK")
    ]
    assert offered == CIPHERS.split(":")
    # Only the shared key suites, and only the version they belong to.
    assert not [one for one in made.get_ciphers() if one["name"].startswith("PSK-")]
    assert made.minimum_version is made.maximum_version


async def test_what_is_said_is_read_out_of_either_kind_of_frame(
    session: aiohttp.ClientSession,
) -> None:
    """An appliance that secures the connection rather than the messages
    speaks in text. Bytes saying the same thing are read too, because which
    frame they came in says nothing about what they mean, and passing one
    over loses the whole conversation rather than the one message."""
    seen: list[dict[int, Any]] = []
    link = HcpLink(session, "hob", KEY, None, seen.append, lambda _c: None)
    said = json.dumps(
        {
            "sID": 1,
            "msgID": 1,
            "resource": "/ro/values",
            "version": 1,
            "action": "NOTIFY",
            "data": [{"uid": 256, "value": 3}],
        }
    )
    await link._heard(
        aiohttp.WSMessage(type=aiohttp.WSMsgType.TEXT, data=said, extra=None)
    )
    await link._heard(
        aiohttp.WSMessage(type=aiohttp.WSMsgType.BINARY, data=said.encode(), extra=None)
    )
    assert seen == [{256: 3}, {256: 3}]


async def tell(link: HcpLink, resource: str, action: str, data: Any) -> None:
    """Have the appliance say one thing to the link, as a text frame."""
    said = json.dumps(
        {
            "sID": 1,
            "msgID": 1,
            "resource": resource,
            "version": 1,
            "action": action,
            "data": data,
        }
    )
    await link._heard(
        aiohttp.WSMessage(type=aiohttp.WSMsgType.TEXT, data=said, extra=None)
    )


async def test_what_changed_in_the_description_is_handed_on(
    session: aiohttp.ClientSession,
) -> None:
    """Every change at once is the answer asked for on connect and stands in
    for what came before; one pushed later is a change on its own."""
    told: list[tuple[dict[int, dict[str, Any]], bool]] = []
    link = HcpLink(
        session,
        "hob",
        KEY,
        None,
        lambda _v: None,
        lambda _c: None,
        on_described=lambda changes, whole: told.append((changes, whole)),
    )
    for resource, action, data in (
        (
            "/ro/allDescriptionChanges",
            "RESPONSE",
            [{"uid": 0x7267, "available": True}, {"available": True}],
        ),
        ("/ro/descriptionChange", "NOTIFY", [{"uid": 0x0219, "access": "writeOnly"}]),
        # Nothing to say is still every change there is.
        ("/ro/allDescriptionChanges", "RESPONSE", []),
        # And a change saying nothing is not one.
        ("/ro/descriptionChange", "NOTIFY", []),
    ):
        await tell(link, resource, action, data)
    assert told == [
        ({0x7267: {"available": True}}, True),
        ({0x0219: {"access": "writeOnly"}}, False),
        ({}, True),
    ]


async def test_a_value_said_in_a_description_change_is_a_value(
    session: aiohttp.ClientSession,
) -> None:
    """A fridge has been seen saying its doors inside description changes,
    and the app reads a value there as one sent to /ro/values. Nought and
    false are values too, and a change holding no value says nothing of one."""
    told: list[tuple[dict[int, dict[str, Any]], bool]] = []
    seen: list[dict[int, Any]] = []
    link = HcpLink(
        session,
        "fridge",
        KEY,
        None,
        seen.append,
        lambda _c: None,
        on_described=lambda changes, whole: told.append((changes, whole)),
    )
    doors = [
        {"uid": 0x020F, "value": 0},
        {"uid": 0x1001, "available": True, "value": 1},
        {"uid": 0x1000, "value": False},
        {"uid": 0x2001, "available": False},
    ]
    await tell(link, "/ro/descriptionChange", "NOTIFY", doors)
    await tell(link, "/ro/descriptionChange", "NOTIFY", [{"uid": 0x2001}])
    await tell(link, "/ro/allDescriptionChanges", "RESPONSE", [doors[0]])
    assert told == [
        (
            {
                0x020F: {"value": 0},
                0x1001: {"available": True, "value": 1},
                0x1000: {"value": False},
                0x2001: {"available": False},
            },
            False,
        ),
        ({0x2001: {}}, False),
        ({0x020F: {"value": 0}}, True),
    ]
    assert seen == [{0x020F: 0, 0x1001: 1, 0x1000: False}, {0x020F: 0}]


async def test_a_value_in_a_description_change_needs_no_one_told_of_it(
    session: aiohttp.ClientSession,
) -> None:
    """A link nobody asked to hear of description changes, as talk_to
    makes one, still hears the values said in them."""
    seen: list[dict[int, Any]] = []
    link = HcpLink(session, "fridge", KEY, None, seen.append, lambda _c: None)
    await tell(link, "/ro/descriptionChange", "NOTIFY", [{"uid": 0x1001, "value": 1}])
    assert seen == [{0x1001: 1}]


async def test_a_frame_holding_nothing_readable_is_passed_over(
    session: aiohttp.ClientSession,
) -> None:
    seen: list[dict[int, Any]] = []
    link = HcpLink(session, "hob", KEY, None, seen.append, lambda _c: None)
    for message in (
        aiohttp.WSMessage(type=aiohttp.WSMsgType.BINARY, data=b"\xff\xfe", extra=None),
        aiohttp.WSMessage(type=aiohttp.WSMsgType.PING, data=b"", extra=None),
    ):
        await link._heard(message)
    assert seen == []


class Deaf(Appliance):
    """One that opens and then never answers a ping.

    An appliance that has gone away looks like this: the socket stays open
    at our end, nothing arrives, and the only way to tell is to ask.
    """

    async def handler(self, request: web.Request) -> web.WebSocketResponse:
        socket = web.WebSocketResponse(autoping=False)
        await socket.prepare(request)
        await self._say(
            socket,
            {
                "sID": 1,
                "msgID": 1,
                "resource": "/ei/initialValues",
                "version": 2,
                "action": "POST",
                "data": [{"edMsgID": 1}],
            },
        )
        async for _ in socket:
            pass
        return socket


async def test_an_appliance_that_stops_answering_is_noticed_by_the_ping(
    socket_enabled: None, session: aiohttp.ClientSession
) -> None:
    """There is no timeout on reading. An appliance with nothing to say is
    alive for as long as it answers when asked, and one that does not answer
    is gone however open the socket looks, which the ping is what tells."""
    from unittest.mock import patch

    from custom_components.homeconnect import hcp

    pretend = Deaf()
    app = web.Application()
    app.router.add_get("/homeconnect", pretend.handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = int(urlparse(site.name).port or 0)
    opened: list[bool] = []
    try:
        with patch.object(hcp, "PING", 0.4):
            link = link_to(session, port, on_connected=opened.append)
            running(link)
            async with asyncio.timeout(10):
                while opened != [True, False]:
                    await asyncio.sleep(0.05)
            assert not link.talking
            await link.stop()
    finally:
        await runner.cleanup()
    assert not hasattr(hcp, "SILENCE")

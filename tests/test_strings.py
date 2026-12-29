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

"""The text the user is shown, and whether it is all there."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

COMPONENT = Path(__file__).parent.parent / "custom_components" / "homeconnect"
STRINGS = json.loads((COMPONENT / "strings.json").read_text())
ENGLISH = json.loads((COMPONENT / "translations" / "en.json").read_text())


def test_english_is_what_the_strings_say() -> None:
    """A translation that has drifted is text nobody sees again."""
    assert ENGLISH == STRINGS


def _flow(name: str) -> str:
    """The source of one of the two flows, the entry's own or its options."""
    flow = (COMPONENT / "config_flow.py").read_text()
    start = flow.index(f"class {name}(")
    end = flow.find("\nclass ", start + 1)
    return flow[start:] if end < 0 else flow[start:end]


CONFIG = _flow("HomeConnectConfigFlow")
OPTIONS = _flow("HomeConnectOptionsFlow")


def _steps() -> set[str]:
    return set(STRINGS["config"]["step"])


def test_every_step_the_flow_shows_has_text() -> None:
    """A step with no text is a form with a blank title and no explanation.

    A step is a method on the flow, whatever it was reached by, so the methods
    are what the text is checked against rather than the places a step id
    happens to be written down.
    """
    # Neither of these is a step anybody is shown: one is how a discovery
    # arrives and the other only ever hands over to the menu below it.
    unshown = {"zeroconf", "reauth"}
    methods = set(re.findall(r"async def async_step_([a-z_]+)\(", CONFIG)) - unshown
    assert methods == _steps()
    shown = set(re.findall(r"async def async_step_([a-z_]+)\(", OPTIONS))
    assert shown == set(STRINGS["options"]["step"])


def test_every_error_the_flow_reports_has_text() -> None:
    for flow, name in ((CONFIG, "config"), (OPTIONS, "options")):
        reported = set(re.findall(r'errors\[[^]]+\] = "([a-z_]+)"', flow))
        assert reported, name
        assert reported <= set(STRINGS[name]["error"])


def test_the_options_have_every_text_in_every_language() -> None:
    """One missing shows in English, and one that lost a placeholder no longer
    says which appliance it is about."""

    def texts(strings: dict[str, Any]) -> dict[str, set[str]]:
        return {
            where: set(re.findall(r"\{([a-z_]+)\}", text))
            for where, text in _leaves(strings["options"])
        }

    for translation in (COMPONENT / "translations").glob("*.json"):
        translated = json.loads(translation.read_text())
        assert texts(translated) == texts(STRINGS), translation.name


def test_every_reason_the_flow_gives_up_for_has_text() -> None:
    """A reason with no text shows the user the bare reason code.

    Three of these are Home Assistant's own, given without the flow naming
    them: it says so itself when signing in again has worked, when a
    reconfigure has, and when the account signed in to is not the account the
    entry is for.
    """
    given = set(re.findall(r'reason="([a-z_]+)"', CONFIG))
    given |= {"reauth_successful", "reconfigure_successful", "unique_id_mismatch"}
    assert given == set(STRINGS["config"]["abort"])
    given = set(re.findall(r'reason="([a-z_]+)"', OPTIONS))
    assert given == set(STRINGS["options"]["abort"])


def _errors_raised() -> set[str]:
    """The keys of the errors raised in the user's language.

    An error names the domain its text is under right beside the key, which
    a repair, given the domain on its own, does not.
    """
    raised: set[str] = set()
    for module in COMPONENT.glob("*.py"):
        raised |= set(
            re.findall(
                r'translation_domain=DOMAIN,\s*translation_key="([a-z_]+)"',
                module.read_text(),
            )
        )
    return raised


def test_every_notice_the_integration_raises_has_text() -> None:
    """A repair with no text shows the bare translation key and helps nobody."""
    raised: set[str] = set()
    for module in COMPONENT.glob("*.py"):
        text = module.read_text()
        if "async_create_issue(" in text:
            raised |= set(re.findall(r'translation_key="([a-z_]+)"', text))
    assert raised - _errors_raised() == set(STRINGS["issues"])
    for name, notice in STRINGS["issues"].items():
        assert notice["title"], name
        assert notice["description"], name


def test_every_error_raised_has_text_in_every_language() -> None:
    """An error with no text shows the bare key where the reason should be,
    and one missing a placeholder in some language drops the detail there."""
    assert _errors_raised() == set(STRINGS["exceptions"])
    english = {
        key: set(re.findall(r"\{([a-z_]+)\}", error["message"]))
        for key, error in STRINGS["exceptions"].items()
    }
    for translation in (COMPONENT / "translations").glob("*.json"):
        errors = json.loads(translation.read_text())["exceptions"]
        assert set(errors) == set(english), translation.name
        for key, error in errors.items():
            assert error["message"], f"{translation.name} {key}"
            named = set(re.findall(r"\{([a-z_]+)\}", error["message"]))
            assert named == english[key], f"{translation.name} {key}"


def test_every_form_field_is_named_and_explained() -> None:
    steps = [*STRINGS["config"]["step"].items(), *STRINGS["options"]["step"].items()]
    for name, step in steps:
        for field in step.get("data", {}):
            assert step["data"][field], f"{name}.{field} has no name"


def test_every_step_that_asks_for_an_address_shows_one() -> None:
    """A step asking for the address a browser ended on has to say which
    address to open, and one asking for anything else has no placeholder to
    put there. Getting either backwards is a form nobody can complete."""
    for name, step in STRINGS["config"]["step"].items():
        wanted = "code" in step.get("data", {})
        assert ("{url}" in step["description"]) is wanted, name


def _leaves(node: Any, path: str = "") -> list[tuple[str, str]]:
    if isinstance(node, dict):
        return [
            found
            for key, child in node.items()
            for found in _leaves(child, f"{path}.{key}" if path else key)
        ]
    return [(path, node)]


def test_nothing_is_written_with_an_em_dash_or_a_double_space() -> None:
    """House style, and it is easier to keep than to go back over."""
    for where, text in _leaves(STRINGS):
        assert "—" not in text, where
        assert "--" not in text, where
        assert "  " not in text, where


# What hassfest calls a URL, copied from its own translations check. Only the
# schemes it lists count, so the private scheme the sign in ends on can be
# named in the text while an https address cannot.
URL = re.compile(
    r"(((ftp|ftps|scp|http|https|mqtt|mqtts|socket|socks5):\/\/|www\.)"
    r"[a-z0-9]+([\-\.]{1}[a-z0-9]+)*\.[a-z]{2,5}(:[0-9]{1,5})?(\/.*)?)"
)


def test_no_address_is_written_into_the_text_itself() -> None:
    """hassfest refuses one, and it does not run outside CI.

    An address belongs in a placeholder, where it can be built from whatever
    the flow actually generated rather than repeated in every language it is
    translated into.
    """
    for where, text in _leaves(STRINGS):
        assert not URL.search(text), where

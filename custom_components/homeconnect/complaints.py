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

"""What is put in front of the user as a repair, and taken away again.

Two things are: an appliance that has never answered the cloud, and one that
local control could not learn. Each is about one appliance and is filed under
a digest of its id.
"""

from __future__ import annotations

from collections.abc import Callable

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .appliance import Appliance
from .const import DOMAIN
from .http import issue_id

# What one appliance's complaint is filed under, with a digest of its id.
NEVER_ANSWERED = "never_answered"

# What a repair about one appliance local control could not learn is filed
# under, with a digest of its id.
UNREACHABLE = "local_unreachable"


@callback
def drop_old_names(hass: HomeAssistant, haid: str) -> None:
    """Take away the repairs 0.1.34 and older filed under the appliance's id.

    Those named the appliance in every diagnostics download, and the ones
    filed since are named otherwise, so nothing would ever clear them.
    """
    for kind in (NEVER_ANSWERED, UNREACHABLE):
        ir.async_delete_issue(hass, DOMAIN, f"{kind}_{haid}")


@callback
def say_what_failed(
    hass: HomeAssistant, appliances: dict[str, Appliance], failed: dict[str, str]
) -> None:
    """A repair for each appliance that could not be learnt, and only those.

    Worked out again at every setup, so an appliance learnt since, or an entry
    moved to the cloud, takes its repair away. Only this account's appliances
    are looked at, which leaves another account's repairs alone.
    """
    for haid, appliance in appliances.items():
        drop_old_names(hass, haid)
        issue = issue_id(UNREACHABLE, haid)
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
def say_who_never_answered(
    hass: HomeAssistant,
    appliances: dict[str, Appliance],
    reached_locally: Callable[[str], bool],
) -> None:
    """Say plainly when an appliance is on the account and never answers.

    Such an appliance gets one entity saying it is disconnected and no
    explanation, which reads like the integration failing when it is the
    appliance declining to talk to the cloud at all. Only one that has
    never once answered is worth raising: a machine that used to work and
    is switched off today is not something to repair.

    Only one reached through the cloud: one reached directly never talks
    to the cloud here, and one local control could not learn has a
    repair of its own saying why.

    It is taken away for all the others, whether or not it is there: it may
    have been raised before the entry was last set up.
    """
    for haid, appliance in appliances.items():
        issue = issue_id(NEVER_ANSWERED, haid)
        if appliance.connected or appliance.model.described or reached_locally(haid):
            ir.async_delete_issue(hass, DOMAIN, issue)
            continue
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="never_answered",
            translation_placeholders={
                "name": appliance.name,
                "type": appliance.type or "appliance",
            },
        )


@callback
def take_back(hass: HomeAssistant, haid: str) -> None:
    """Take away every repair about an appliance the account has no more."""
    drop_old_names(hass, haid)
    for kind in (NEVER_ANSWERED, UNREACHABLE):
        ir.async_delete_issue(hass, DOMAIN, issue_id(kind, haid))

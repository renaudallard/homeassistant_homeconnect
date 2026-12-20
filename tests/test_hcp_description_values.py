"""Values received alongside local appliance description changes."""

import pytest

from custom_components.homeconnect.hcp import HcpLink


@pytest.fixture
def callbacks():
    """Build an HCP link with callbacks without opening a websocket."""
    described = []
    values = []
    link = object.__new__(HcpLink)
    link._on_described = lambda changes, whole: described.append((changes, whole))
    link._on_values = values.append
    return link, described, values


def test_description_change_forwards_embedded_values(callbacks):
    """A description notification can also carry live sensor readings."""
    link, described, values = callbacks

    link._described(
        [
            {"uid": 0x020F, "value": 0},
            {"uid": 0x1001, "value": 1, "available": True},
            {"uid": 0x1000, "value": False},
            {"uid": 0x2001, "available": False},
        ],
        whole=False,
    )

    assert described == [
        (
            {
                0x020F: {"value": 0},
                0x1001: {"value": 1, "available": True},
                0x1000: {"value": False},
                0x2001: {"available": False},
            },
            False,
        )
    ]
    assert values == [{0x020F: 0, 0x1001: 1, 0x1000: False}]


def test_description_change_without_values(callbacks):
    """Ordinary description changes should not emit phantom values."""
    link, described, values = callbacks

    link._described([{"uid": 0x2001, "available": True}], whole=False)

    assert described == [({0x2001: {"available": True}}, False)]
    assert values == []


def test_full_description_changes_forwards_values(callbacks):
    """The initial description snapshot can contain current readings too."""
    link, described, values = callbacks

    link._described([{"uid": 0x020F, "value": 1}], whole=True)

    assert described == [({0x020F: {"value": 1}}, True)]
    assert values == [{0x020F: 1}]

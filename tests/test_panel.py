"""The Home panel, the chips and following the TV."""

import asyncio
from dataclasses import replace
from datetime import timedelta
import time
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.psychotv.client import CannotConnect, NotPaired
from custom_components.psychotv.coordinator import Playing
from custom_components.psychotv.panel import PanelDevice
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .conftest import Settle, SetUp
from .simulated_tv import SimulatedTv

ITEMS: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = [
    (
        "climate.a",
        "cool",
        {"temperature": 23.5, "current_temperature": 26.0},
        {"kind": "climate", "on": True, "text": "Cool · 23.5° · room 26°"},
    ),
    (
        "climate.a",
        "off",
        {"temperature": None},
        {"kind": "climate", "on": False, "text": "Off"},
    ),
    (
        "climate.a",
        "heat_cool",
        {"temperature": None, "target_temp_low": 18, "target_temp_high": 21.5},
        {"kind": "climate", "on": True, "text": "Auto · \u206618–21.5°\u2069"},
    ),
    (
        "climate.a",
        "heat",
        {"temperature": 5, "current_temperature": -3.5},
        {"kind": "climate", "on": True, "text": "Heat · 5° · room \u2066-3.5°\u2069"},
    ),
    ("climate.a", "eco", {}, {"kind": "climate", "on": True, "text": "eco"}),
    ("climate.a", "unavailable", {}, {"kind": "climate", "text": "Unavailable"}),
    (
        "light.a",
        "on",
        {"supported_color_modes": ["color_temp"], "brightness": 153},
        {"kind": "light", "on": True, "text": "On · 60%"},
    ),
    (
        "light.a",
        "on",
        {"supported_color_modes": ["hs"], "brightness": None},
        {"kind": "light", "on": True, "text": "On"},
    ),
    (
        "light.a",
        "off",
        {"supported_color_modes": ["brightness"]},
        {"kind": "light", "on": False, "text": "Off"},
    ),
    (
        "light.a",
        "on",
        {"supported_color_modes": ["onoff"]},
        {"kind": "switch", "on": True, "text": "On"},
    ),
    (
        "light.a",
        "on",
        {"supported_color_modes": ["unknown"]},
        {"kind": "switch", "on": True, "text": "On"},
    ),
    (
        "light.a",
        "on",
        {"supported_color_modes": 5},
        {"kind": "switch", "on": True, "text": "On"},
    ),
    (
        "light.a",
        "on",
        {"supported_color_modes": [["hs"]]},
        {"kind": "switch", "on": True, "text": "On"},
    ),
    (
        "light.a",
        "on",
        {"supported_color_modes": ["brightness"], "brightness": float("inf")},
        {"kind": "light", "on": True, "text": "On"},
    ),
    (
        "climate.a",
        "cool",
        {"temperature": float("nan"), "current_temperature": float("-inf")},
        {"kind": "climate", "on": True, "text": "Cool"},
    ),
    (
        "cover.a",
        "open",
        {"current_position": float("nan")},
        {"kind": "cover", "on": True, "text": "Open"},
    ),
    ("switch.a", "on", {}, {"kind": "switch", "on": True, "text": "On"}),
    ("switch.a", "unknown", {}, {"kind": "switch", "text": "Unavailable"}),
    ("fan.a", "off", {}, {"kind": "switch", "on": False, "text": "Off"}),
    ("input_boolean.a", "on", {}, {"kind": "switch", "on": True, "text": "On"}),
    (
        "cover.a",
        "open",
        {"current_position": 40},
        {"kind": "cover", "on": True, "text": "Open · 40%"},
    ),
    (
        "cover.a",
        "closing",
        {"current_position": 40},
        {"kind": "cover", "on": False, "text": "Closing"},
    ),
    ("cover.a", "opening", {}, {"kind": "cover", "on": True, "text": "Opening"}),
    ("cover.a", "closed", {}, {"kind": "cover", "on": False, "text": "Closed"}),
    (
        "binary_sensor.a",
        "on",
        {"device_class": "door"},
        {"kind": "info", "text": "Open", "level": "warn"},
    ),
    (
        "binary_sensor.a",
        "off",
        {"device_class": "window"},
        {"kind": "info", "text": "Closed"},
    ),
    (
        "binary_sensor.a",
        "on",
        {"device_class": "motion"},
        {"kind": "info", "text": "Detected"},
    ),
    ("binary_sensor.a", "off", {}, {"kind": "info", "text": "Off"}),
    (
        "binary_sensor.a",
        "unavailable",
        {},
        {"kind": "info", "text": "Unavailable", "level": "warn"},
    ),
    (
        "sensor.a",
        "21.4",
        {"unit_of_measurement": "°C"},
        {"kind": "info", "text": "21.4 °C"},
    ),
    ("sensor.a", "washing  \n now", {}, {"kind": "info", "text": "washing now"}),
]


@pytest.mark.parametrize(("entity_id", "state", "attributes", "item"), ITEMS)
async def test_items(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    entity_id: str,
    state: str,
    attributes: dict[str, Any],
    item: dict[str, Any],
) -> None:
    """States become short texts."""
    hass.states.async_set(entity_id, state, {"friendly_name": "Thing", **attributes})
    await set_up(("a", entity_id))
    assert tv.panel
    assert tv.panel["items"] == [
        {"id": "a", "name": "Thing", "on": False, "level": "ok", **item}
    ]
    assert tv.panel["sleep"] == {"ends_at": 0}


async def test_other_language(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, settle: Settle
) -> None:
    """The texts change with the language, without waiting for a device to change."""
    hass.states.async_set("binary_sensor.a", "off", {"device_class": "moisture"})
    await set_up(("a", "binary_sensor.a"))
    assert tv.panel
    assert tv.panel["items"][0]["text"] == "Dry"
    await hass.config.async_update(language="he")
    await settle()
    assert tv.panel["items"][0]["text"] == "יבש"


async def test_hebrew(hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp) -> None:
    """The texts are in the language of Home Assistant."""
    await hass.config.async_update(language="he")
    hass.states.async_set("climate.a", "heat", {"current_temperature": 19})
    hass.states.async_set("cover.b", "closed")
    hass.states.async_set("binary_sensor.d", "on", {"device_class": "moisture"})
    await set_up(
        ("a", "climate.a"),
        ("b", "cover.b"),
        ("c", "switch.c"),
        ("d", "binary_sensor.d"),
    )
    assert tv.panel
    assert [item["text"] for item in tv.panel["items"]] == [
        "חימום · בחדר 19°",
        "סגור",
        "לא זמין",
        "רטוב",
    ]


@pytest.mark.parametrize(
    ("moment", "text"),
    [
        ("2026-12-25T17:05:00+00:00", "19:05"),
        ("2026-12-25T22:44:08+00:00", "2026-12-26 00:44"),
        ("soon", "soon"),
    ],
)
async def test_moments(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    freezer: FrozenDateTimeFactory,
    moment: str,
    text: str,
) -> None:
    """A moment is shown in local time, and without the date when it is today."""
    freezer.move_to("2026-12-25T10:00:00+00:00")
    await hass.config.async_update(time_zone="Asia/Jerusalem")
    hass.states.async_set("sensor.a", moment, {"device_class": "timestamp"})
    await set_up(("a", "sensor.a"))
    assert tv.panel
    assert tv.panel["items"][0]["text"] == text


@pytest.mark.parametrize(
    ("entity_id", "attributes"),
    [
        ("light.bad", {"supported_color_modes": ["hs"], "brightness": 10**400}),
        ("binary_sensor.bad", {"device_class": ["door"]}),
        ("sensor.bad", {"device_class": {"a": 1}}),
        ("switch.bad", {"friendly_name": 7}),
        ("switch.bad", {"friendly_name": "\ud800"}),
    ],
)
async def test_one_strange_device(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    caplog: pytest.LogCaptureFixture,
    entity_id: str,
    attributes: dict[str, Any],
) -> None:
    """A device that can't be read is unavailable. The others are still shown."""
    hass.states.async_set(entity_id, "on", attributes)
    hass.states.async_set("switch.good", "on")
    await set_up(("bad", entity_id), ("good", "switch.good"))
    assert tv.panel
    bad, good = tv.panel["items"]
    assert (bad["name"], bad["text"], bad["on"]) == (entity_id, "Unavailable", False)
    assert (good["name"], good["on"]) == ("good", True)

    hass.states.async_set("switch.good", "off")
    await settle()
    assert tv.panel["items"][1]["on"] is False
    warning = f"The state of {entity_id} can't be shown"
    assert caplog.text.count(warning) == 1
    # It is only said again when it was right in between.
    hass.states.async_set(entity_id, "on", {})
    await settle()
    assert tv.panel["items"][0]["text"] != "Unavailable"
    hass.states.async_set(entity_id, "on", attributes)
    await settle()
    assert caplog.text.count(warning) == 2


async def test_long_texts(hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp) -> None:
    """Long names are cut, and an emoji counts for two like on the TV."""
    hass.states.async_set("sensor.a", "🚪" * 60, {"friendly_name": "x" * 50})
    await set_up(("a", "sensor.a"))
    assert tv.panel
    assert tv.panel["items"][0]["name"] == "x" * 39 + "…"
    assert tv.panel["items"][0]["text"] == "🚪" * 39 + "…"


async def test_changes_are_joined(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, settle: Settle
) -> None:
    """Changes that come close together are one message, and nothing gets lost."""
    hass.states.async_set("switch.a", "off")
    hass.states.async_set("switch.b", "off")
    await set_up(("a", "switch.a"))
    tv.received.clear()
    with patch("custom_components.psychotv.panel._JOIN_SECONDS", 0.05):
        for state in ("on", "off", "on"):
            hass.states.async_set("switch.a", state)
            await hass.async_block_till_done()
        await settle()
    assert [body["items"][0]["on"] for body in tv.bodies("/home")] == [True]
    # A device that was not chosen, and a change that is not shown.
    hass.states.async_set("switch.b", "on")
    hass.states.async_set("switch.a", "on", {"power": 5})
    await settle()
    assert len(tv.bodies("/home")) == 1


async def test_repeats(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The panel and the chips are sent again, or the TV would hide them."""
    entry = await set_up()
    await entry.runtime_data.panel.async_set_chip("a", "Hi", "warn")
    tv.received.clear()
    freezer.tick(timedelta(minutes=10, seconds=1))
    async_fire_time_changed(hass)
    await settle()
    assert len(tv.bodies("/home")) == 1
    assert tv.bodies("/status") == [{"id": "a", "text": "Hi", "level": "warn"}]


async def test_nothing_in_standby(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, settle: Settle, web: Any
) -> None:
    """A TV in standby is left alone, and gets everything when it is on again."""
    hass.states.async_set("switch.a", "off")
    entry = await set_up(("a", "switch.a"))
    panel = entry.runtime_data.panel
    await panel.async_set_chip("old", "Old", "ok")
    tv.screen_on = False
    await tv.play(web, "idle")
    tv.received.clear()

    hass.states.async_set("switch.a", "on")
    await panel.async_set_chip("new", "New", "ok")
    await panel.async_set_chip("old", "", "ok")
    await settle()
    assert tv.received == []

    tv.screen_on = True
    await tv.play(web, "idle")
    await settle()
    assert tv.panel
    assert tv.panel["items"][0]["on"] is True
    assert tv.chips == {"new": {"text": "New", "level": "ok"}}


async def test_restart_of_the_app(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, settle: Settle, web: Any
) -> None:
    """After a restart the TV says hello and gets everything."""
    entry = await set_up()
    await entry.runtime_data.panel.async_set_chip("a", "Hi", "ok")
    tv.restart_app()
    tv.app_version, tv.name = "1.7.0", "New name"
    reply = await tv.hello(web)
    assert (reply.status, reply.signed) == (200, True)
    await settle()
    assert tv.panel is not None
    assert tv.chips == {"a": {"text": "Hi", "level": "ok"}}
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert (device.name, device.sw_version) == ("New name", "1.7.0")


async def test_unplugged(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A TV that doesn't answer is unavailable, and is found again by itself."""
    hass.states.async_set("switch.a", "off")
    await set_up(("a", "switch.a"))
    assert hass.states.get("media_player.living_room_tv").state == "idle"
    await tv.stop()
    hass.states.async_set("switch.a", "on")
    await settle()
    assert hass.states.get("media_player.living_room_tv").state == "unavailable"
    # The sleep timer is ours.
    assert hass.states.get("number.living_room_tv_sleep_timer").state == "0"

    await tv.start(tv.port)
    tv.received.clear()
    freezer.tick(timedelta(minutes=1, seconds=1))
    async_fire_time_changed(hass)
    await settle()
    assert hass.states.get("media_player.living_room_tv").state == "idle"
    assert tv.panel
    assert tv.panel["items"][0]["on"] is True


async def test_starts_without_the_tv(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, settle: Settle, web: Any
) -> None:
    """A TV that is off is no reason to fail, and its hello works."""
    await tv.stop()
    entry = await set_up()
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("media_player.living_room_tv").state == "unavailable"
    await tv.start(tv.port)
    await tv.hello(web)
    await settle()
    assert hass.states.get("media_player.living_room_tv").state == "idle"
    assert tv.panel is not None


async def test_silence(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The TV is only asked when it was silent for a while."""
    await set_up()
    tv.received.clear()

    async def _minutes(count: int) -> int:
        with patch.object(
            hass.loop, "time", return_value=hass.loop.time() + count * 60
        ):
            await hass.config_entries.async_entries("psychotv")[
                0
            ].runtime_data.coordinator.async_refresh()
        await settle()
        return len(tv.bodies("/v1/hello"))

    assert await _minutes(1) == 0
    assert await _minutes(4) == 1


async def test_not_paired_any_more(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, settle: Settle
) -> None:
    """When the TV doesn't know us the user is asked for a new code."""
    hass.states.async_set("switch.a", "off")
    entry = await set_up(("a", "switch.a"))
    tv.forget()
    hass.states.async_set("switch.a", "on")
    await settle()
    (flow,) = hass.config_entries.flow.async_progress()
    assert flow["context"]["source"] == "reauth"
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("media_player.living_room_tv").state == "unavailable"
    # It is not asked over and over.
    asked = len(tv.answers)
    await entry.runtime_data.coordinator.async_refresh()
    assert len(tv.answers) == asked


@pytest.mark.parametrize("error", [CannotConnect("Too slow"), NotPaired()])
@pytest.mark.parametrize("asked", [True, False])
@pytest.mark.parametrize("newer", ["playing", "command", "hello", "keys"])
async def test_old_failure(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    web: Any,
    error: Exception,
    asked: bool,
    newer: str,
) -> None:
    """A question that fails late doesn't undo what the TV said since."""
    entry = await set_up()
    coordinator = entry.runtime_data.coordinator
    works = coordinator.client.async_request

    async def _fail_late(*_args: Any, **_options: Any) -> bytes:
        coordinator.client.async_request = works
        if newer == "playing":
            await tv.play(web, "playing", title="A film")
        elif newer == "command":
            await tv.command(web, "refresh")
        elif newer == "hello":
            await tv.hello(web)
        else:
            # It was paired again. The reload is not done yet.
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, "key_ha": "44" * 32, "key_tv": "55" * 32}
            )
        raise error

    coordinator.client.async_request = _fail_late
    if asked:
        now = hass.loop.time() + 3600
        with patch.object(hass.loop, "time", return_value=now):
            await coordinator.async_refresh()
    else:
        with pytest.raises(type(error)):
            await coordinator.async_send("POST", "/media", {"action": "play"})
    assert coordinator.data.online
    assert hass.config_entries.flow.async_progress() == []
    if newer != "keys":
        await settle()
        assert coordinator.data.online


async def test_command_of_a_tv_that_was_away(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, settle: Settle, web: Any
) -> None:
    """A TV that sends a command is there."""
    entry = await set_up()
    coordinator = entry.runtime_data.coordinator
    await tv.stop()
    with pytest.raises(CannotConnect):
        await coordinator.async_send("GET", "/art.jpg")
    assert not coordinator.data.online
    await tv.start(tv.port)
    # It was in standby and played something before. Its messages since got lost.
    coordinator.data = replace(
        coordinator.data, screen_on=False, playing=Playing(state="paused", title="Old")
    )
    changes = async_capture_events(hass, "state_changed")
    tv.panel = None
    tv.received.clear()
    for _ in range(3):
        await tv.command(web, "refresh")
    await settle()
    assert coordinator.awake
    assert tv.panel
    assert len(tv.bodies("/v1/hello")) == 1
    states = [
        event.data["new_state"].state
        for event in changes
        if event.data["entity_id"] == "media_player.living_room_tv"
    ]
    assert states == ["idle"]


async def test_command_and_no_answer(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, settle: Settle, web: Any
) -> None:
    """A TV that can't be asked is still away, and is asked again later."""
    entry = await set_up()
    coordinator = entry.runtime_data.coordinator
    await tv.stop()
    with pytest.raises(CannotConnect):
        await coordinator.async_send("GET", "/art.jpg")
    await tv.command(web, "refresh")
    await settle()
    assert not coordinator.data.online
    await tv.start(tv.port)
    await coordinator.async_refresh()
    assert coordinator.awake


async def test_forged_answers(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp
) -> None:
    """Answers with a wrong signature count as no answer, not as disconnected."""
    tv.forge_answers = True
    await set_up()
    assert hass.states.get("media_player.living_room_tv").state == "unavailable"
    assert hass.config_entries.flow.async_progress() == []


async def test_clock_before_1970(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A time below 0 is never sent. The TV would answer that it isn't paired."""
    tv.clock_error = -int(time.time()) + 1000
    entry = await set_up()
    client = entry.runtime_data.coordinator.client
    await client.async_hello()
    # Our clock is set back too, by more than what is left.
    freezer.tick(timedelta(hours=-10))
    tv.clock_error += 36_000
    tv.answers.clear()
    await client.async_hello()
    assert tv.answers == [401, 200]
    await settle()
    assert hass.config_entries.flow.async_progress() == []


async def test_clock_in_the_far_future(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A time with more than 12 digits is not sent either."""
    tv.clock_error = 10**12 - 5 - int(time.time())
    entry = await set_up()
    client = entry.runtime_data.coordinator.client
    await client.async_hello()
    # The clock of the TV was set right.
    tv.clock_error = 0
    freezer.tick(10)
    tv.answers.clear()
    await client.async_hello()
    assert tv.answers == [200]
    await settle()
    assert hass.config_entries.flow.async_progress() == []


async def test_another_tv_at_the_address(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp
) -> None:
    """The id in the answer has to be right too."""
    tv.replace_id = "f" * 32
    await set_up()
    assert hass.states.get("media_player.living_room_tv").state == "unavailable"


async def test_new_address_of_home_assistant(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    paired_entry: MockConfigEntry,
) -> None:
    """The TV is told when our name or address is not what it knows."""
    tv.ha_url = "http://192.0.2.99:8123"
    paired_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        paired_entry, data={**paired_entry.data, "ha_url": tv.ha_url}
    )
    with patch.object(paired_entry, "add_to_hass"):
        await set_up()
    assert tv.ha_url == "http://192.0.2.10:8123"
    assert paired_entry.data["ha_url"] == tv.ha_url

    await hass.config.async_update(
        internal_url="http://192.0.2.11:8123", location_name="Other name"
    )
    await settle()
    assert (tv.ha_name, tv.ha_url) == ("Other name", "http://192.0.2.11:8123")
    assert len(tv.bodies("/v1/update")) == 2
    await paired_entry.runtime_data.coordinator.async_tell_address()
    assert len(tv.bodies("/v1/update")) == 2


async def test_chips(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, settle: Settle
) -> None:
    """Chips stay until they are removed, also over a restart."""
    entry = await set_up()
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)

    async def _status(chip_id: str, text: str, **data: str) -> None:
        await hass.services.async_call(
            "psychotv",
            "status",
            {"device_id": device.id, "id": chip_id, "text": text, **data},
            blocking=True,
        )

    await _status("a", "x" * 50, level="alert")
    for chip_id in "bcd":
        await _status(chip_id, chip_id)
    assert tv.chips["a"] == {"text": "x" * 39 + "…", "level": "alert"}
    with pytest.raises(ServiceValidationError, match="already shows 4"):
        await _status("e", "e")
    await _status("b", "changed")
    await _status("a", "")
    await _status("e", "e")
    expected = dict(tv.chips)
    assert sorted(expected) == ["b", "c", "d", "e"]

    tv.restart_app()
    await hass.config_entries.async_reload(entry.entry_id)
    await settle()
    assert tv.chips == expected


@pytest.mark.parametrize("path", ["/home", "/status"])
async def test_refused_by_the_tv(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    path: str,
) -> None:
    """What the TV refuses doesn't keep it from the rest, and isn't tried forever."""
    hass.states.async_set("switch.a", "on")
    entry = await set_up(("a", "switch.a"))
    panel = entry.runtime_data.panel
    for chip_id in "abc":
        await panel.async_set_chip(chip_id, chip_id, "ok")
    await panel.async_set_chip("gone", "x", "ok")
    entry.runtime_data.store.removed_chips.add("old")
    tv.restart_app()
    tv.refuse = lambda target, body: (
        target == path and body.get("id") in (None, "old", "b")
    )
    tv.answers.clear()
    panel.async_schedule(everything=True)
    await settle()
    # The panel, five chips, and no second try.
    assert len(tv.answers) == 6
    if path == "/home":
        assert sorted(tv.chips) == ["a", "b", "c", "gone"]
        assert tv.panel is None
        # The next change is sent, also when the panel is the same again.
        tv.refuse = None
        panel.async_schedule()
        await settle()
        assert tv.panel
    else:
        assert sorted(tv.chips) == ["a", "c", "gone"]
        assert tv.panel
        assert entry.runtime_data.store.removed_chips == {"old"}


async def test_unreachable_in_the_middle(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, settle: Settle
) -> None:
    """A TV that goes away is not asked for every chip."""
    entry = await set_up()
    panel = entry.runtime_data.panel
    for chip_id in "abc":
        await panel.async_set_chip(chip_id, chip_id, "ok")
    tv.answers.clear()
    tv.forget()
    panel.async_schedule(everything=True)
    await settle()
    assert tv.answers == [401]


async def test_chips_removed_in_standby(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, settle: Settle, web: Any
) -> None:
    """A removed chip makes room first, also after a restart in between."""
    entry = await set_up()
    for chip_id in "abcd":
        await entry.runtime_data.panel.async_set_chip(chip_id, chip_id, "ok")
    tv.screen_on = False
    await tv.play(web, "idle")
    for chip_id in "ab":
        await entry.runtime_data.panel.async_set_chip(chip_id, "", "ok")
    for chip_id in "ef":
        await entry.runtime_data.panel.async_set_chip(chip_id, chip_id, "ok")
    await hass.config_entries.async_reload(entry.entry_id)
    await settle()
    assert sorted(tv.chips) == ["a", "b", "c", "d"]
    tv.screen_on = True
    await tv.play(web, "idle")
    await settle()
    assert sorted(tv.chips) == ["c", "d", "e", "f"]
    assert entry.runtime_data.store.removed_chips == set()


async def test_chip_on_two_tvs(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, settle: Settle
) -> None:
    """A TV without room doesn't keep the chip from the other one."""
    entry = await set_up()
    other = MockConfigEntry(
        domain="psychotv",
        title="Bedroom TV",
        unique_id="f" * 32,
        data={**entry.data, "host": "127.0.0.2", "webhook_id": "cd" * 32},
    )
    other.add_to_hass(hass)
    await hass.config_entries.async_setup(other.entry_id)
    await settle()
    for chip_id in "abcd":
        await entry.runtime_data.panel.async_set_chip(chip_id, chip_id, "ok")
    devices = [
        dr.async_entries_for_config_entry(dr.async_get(hass), entry_id)[0].id
        for entry_id in (entry.entry_id, other.entry_id)
    ]
    with pytest.raises(ServiceValidationError, match="Living room TV already shows"):
        await hass.services.async_call(
            "psychotv",
            "status",
            {"device_id": devices, "id": "washer", "text": "Done"},
            blocking=True,
        )
    assert list(other.runtime_data.store.chips) == ["washer"]


async def test_remove(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    web: Any,
    hass_storage: dict[str, Any],
) -> None:
    """Removing it here tells the TV, and leaves nothing behind."""
    entry = await set_up()
    await entry.runtime_data.panel.async_set_chip("a", "Hi", "ok")
    await hass.config_entries.async_unload(entry.entry_id)
    assert f"psychotv.{entry.entry_id}" in hass_storage
    await hass.config_entries.async_remove(entry.entry_id)
    await settle()
    assert tv.key_ha is None
    assert f"psychotv.{entry.entry_id}" not in hass_storage
    assert er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id) == []
    async with web.post(f"/api/webhook/{tv.webhook_id}", data=b"x") as response:
        # What Home Assistant says about any webhook it doesn't know.
        assert (response.status, await response.read()) == (200, b"")


async def test_remove_while_off(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp
) -> None:
    """Removing also works when the TV is off."""
    entry = await set_up()
    await tv.stop()
    result = await asyncio.wait_for(
        hass.config_entries.async_remove(entry.entry_id), 10
    )
    assert result == {"require_restart": False}


async def test_renamed_entity(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    entity_registry: er.EntityRegistry,
) -> None:
    """An entity that gets another id stays on the panel, in the same place."""
    entity_registry.async_get_or_create(
        "switch", "test", "1", suggested_object_id="old"
    )
    hass.states.async_set("switch.old", "on")
    entry = await set_up(("a", "switch.old"), media_player="media_player.tv")
    hass.states.async_remove("switch.old")
    entity_registry.async_update_entity("switch.old", new_entity_id="switch.new")
    hass.states.async_set("switch.new", "off")
    await settle()
    assert entry.options["devices"] == [{"id": "a", "entity_id": "switch.new"}]
    assert entry.options["media_player"] == "media_player.tv"
    assert tv.panel
    assert [(item["id"], item["text"]) for item in tv.panel["items"]] == [("a", "Off")]


PC = {
    "id": "pc",
    "entity_id": "switch.office_pc",
    "buttons": [
        {
            "id": "button_1",
            "label": "Hibernate",
            "entity_id": "button.hibernate",
            "confirm": False,
        },
        {
            "id": "button_2",
            "label": "Shut down",
            "entity_id": "script.shut_down",
            "confirm": True,
        },
    ],
}


async def test_buttons_while_on(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, settle: Settle
) -> None:
    """The buttons are only there while the device is on. The rest never changes."""
    hass.states.async_set("switch.office_pc", "on")
    await set_up(PC)
    assert tv.panel
    (item,) = tv.panel["items"]
    # What the buttons run is not said.
    assert item == {
        "id": "pc",
        "name": "office pc",
        "kind": "switch",
        "on": True,
        "text": "On",
        "level": "ok",
        "buttons": [
            {"id": "button_1", "label": "Hibernate", "confirm": False},
            {"id": "button_2", "label": "Shut down", "confirm": True},
        ],
    }
    for state in ("off", "unavailable", "unknown"):
        hass.states.async_set("switch.office_pc", state)
        await settle()
        (item,) = tv.panel["items"]
        assert (item["on"], "buttons" in item) == (False, False)
        hass.states.async_set("switch.office_pc", "on")
        await settle()
        assert len(tv.panel["items"][0]["buttons"]) == 2
    hass.states.async_remove("switch.office_pc")
    await settle()
    assert "buttons" not in tv.panel["items"][0]


@pytest.mark.parametrize(
    ("entity_id", "attributes", "shown"),
    [
        ("fan.a", {}, True),
        ("input_boolean.a", {}, True),
        ("light.a", {"supported_color_modes": ["onoff"]}, True),
        ("light.a", {"supported_color_modes": ["brightness"]}, False),
    ],
)
async def test_buttons_of_other_devices(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    entity_id: str,
    attributes: dict[str, Any],
    shown: bool,
) -> None:
    """Everything that is only on or off can have buttons."""
    hass.states.async_set(entity_id, "on", attributes)
    await set_up({**PC, "entity_id": entity_id})
    assert tv.panel
    assert ("buttons" in tv.panel["items"][0]) is shown


async def test_renamed_button(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    entity_registry: er.EntityRegistry,
) -> None:
    """What a button runs can get another entity id too."""
    for domain, name in (("switch", "office_pc"), ("button", "hibernate")):
        entity_registry.async_get_or_create(
            domain, "test", name, suggested_object_id=name
        )
    hass.states.async_set("switch.office_pc", "on")
    entry = await set_up(PC, ("a", "switch.a"))
    entity_registry.async_update_entity(
        "button.hibernate", new_entity_id="button.sleep"
    )
    await settle()
    hibernate, shut_down = PC["buttons"]
    buttons = [{**hibernate, "entity_id": "button.sleep"}, shut_down]
    assert entry.options["devices"] == [
        {**PC, "buttons": buttons},
        {"id": "a", "entity_id": "switch.a"},
    ]
    # The device itself is renamed as before, and keeps its buttons.
    entity_registry.async_update_entity(
        "switch.office_pc", new_entity_id="switch.other"
    )
    hass.states.async_set("switch.other", "on")
    await settle()
    assert entry.options["devices"][0] == {
        **PC,
        "entity_id": "switch.other",
        "buttons": buttons,
    }
    assert tv.panel
    assert len(tv.panel["items"][0]["buttons"]) == 2


async def test_address_the_tv_refuses(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, settle: Settle
) -> None:
    """An address that is refused is not offered again and again."""
    entry = await set_up()
    asked = len(tv.answers)
    with patch(
        "custom_components.psychotv.coordinator.async_get_local_url",
        return_value="http://192.0.2.11:8123/path",
    ):
        for _ in range(3):
            await entry.runtime_data.coordinator.async_tell_address()
    assert tv.answers[asked:] == [400]
    assert entry.data["ha_url"] == "http://192.0.2.10:8123"


@pytest.mark.parametrize(
    "stored",
    [
        {"id": "a", "entity_id": "switch.a"},
        {"id": "a", "entity_id": "switch.a", "name": "Desk", "icon": "pc"},
        {
            "id": "a",
            "entity_id": "switch.a",
            "name": "",
            "icon": "auto",
            "buttons": [
                {
                    "id": "button_1",
                    "label": "Sleep",
                    "entity_id": "button.sleep",
                    "confirm": False,
                }
            ],
        },
    ],
)
def test_stored_by_a_newer_version(stored: dict[str, Any]) -> None:
    """Fields a newer version added are ignored, the others are read as they are."""
    newer = {**stored, "added_later": 1}
    if "buttons" in stored:
        newer["buttons"] = [{**one, "added_later": 1} for one in stored["buttons"]]
    device = PanelDevice.from_dict(newer)
    assert device == PanelDevice.from_dict(stored)
    assert device.as_dict() == {"name": "", "icon": "auto", **stored}


async def test_options_of_a_newer_version(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp
) -> None:
    """The entry still sets up after going back to an older version."""
    hass.states.async_set("switch.office_pc", "on")
    buttons = [{**button, "added_later": 1} for button in PC["buttons"]]
    entry = await set_up({**PC, "buttons": buttons, "added_later": 1})
    assert entry.state is ConfigEntryState.LOADED
    assert tv.panel
    assert len(tv.panel["items"][0]["buttons"]) == 2

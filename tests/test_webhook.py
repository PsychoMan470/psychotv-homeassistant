"""Messages from the TV: signatures first, then only what is allowed."""

import asyncio
import logging
import time
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import (
    async_capture_events,
    async_fire_time_changed,
    async_mock_service,
)

from homeassistant.components.climate import ClimateEntityFeature
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from .conftest import Settle, SetUp
from .simulated_tv import SimulatedTv

BODY = b'{"type":"command","cmd":"toggle","id":"lamp"}'


@pytest.fixture
def toggles(hass: HomeAssistant) -> list[ServiceCall]:
    """Catch light.toggle."""
    hass.states.async_set("light.lamp", "on")
    return async_mock_service(hass, "light", "toggle")


async def test_only_signed_messages(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    web: Any,
    toggles: list[ServiceCall],
) -> None:
    """Without the key nothing works and nothing is explained."""
    await set_up(("lamp", "light.lamp"))
    good = tv.sign_message(BODY)
    wrong_messages = [
        (BODY, {}),
        (BODY, {**good, "X-PsychoTV-Signature": "0" * 64}),
        (BODY, {**good, "X-PsychoTV-Signature": "junk"}),
        (BODY, {**good, "X-PsychoTV-Nonce": "0" * 32}),
        (BODY, {**good, "X-PsychoTV-Time": str(int(time.time()) + 1)}),
        (BODY.replace(b"lamp", b"door"), good),
        (BODY, tv.sign_message(BODY, target="/api/webhook/other")),
        (b"x" * 70_000, tv.sign_message(b"x" * 70_000)),
    ]
    for body, headers in wrong_messages:
        reply = await tv.post(web, body, headers)
        assert (reply.status, reply.body, reply.signed) == (401, None, False)
    # Signed with the key for the other direction.
    tv.key_ha, tv.key_tv = tv.key_tv, tv.key_ha
    assert (await tv.post(web, BODY, tv.sign_message(BODY))).status == 401
    tv.key_ha, tv.key_tv = tv.key_tv, tv.key_ha
    async with web.get(f"/api/webhook/{tv.webhook_id}") as response:
        assert response.status == 405
    await settle()
    assert toggles == []

    reply = await tv.post(web, BODY, good)
    assert (reply.status, reply.body, reply.signed) == (200, {"ok": True}, True)
    await settle()
    assert len(toggles) == 1


async def test_repeated_and_old(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    web: Any,
    toggles: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
) -> None:
    """A message that was recorded on the network does not work again."""
    entry = await set_up(("lamp", "light.lamp"))
    headers = tv.sign_message(BODY)
    assert (await tv.post(web, BODY, headers)).status == 200
    reply = await tv.post(web, BODY, headers)
    assert (reply.status, reply.body, reply.signed) == (401, {"error": "repeat"}, True)

    # Also not after a reload, which a restart is too.
    await hass.config_entries.async_reload(entry.entry_id)
    await settle()
    assert (await tv.post(web, BODY, headers)).body == {"error": "repeat"}

    freezer.tick(400)
    reply = await tv.post(web, BODY, headers)
    assert (reply.status, reply.body, reply.signed) == (401, {"error": "time"}, True)

    # A message from the future is refused now, and also when its time comes.
    future = tv.sign_message(BODY, when=int(time.time()) + 3600)
    assert (await tv.post(web, BODY, future)).body == {"error": "time"}
    freezer.tick(3600)
    assert (await tv.post(web, BODY, future)).body == {"error": "repeat"}
    await settle()
    assert len(toggles) == 1


async def test_repeated_after_a_power_cut(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    web: Any,
    toggles: list[ServiceCall],
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
) -> None:
    """Commands are remembered on the disk soon, not only at a normal stop."""
    entry = await set_up(("lamp", "light.lamp"))
    headers = tv.sign_message(BODY)
    await tv.post(web, BODY, headers)
    freezer.tick(2)
    async_fire_time_changed(hass)
    await settle()
    stored = hass_storage[f"psychotv.{entry.entry_id}"]["data"]
    assert headers["X-PsychoTV-Nonce"] in stored["nonces"]


async def test_tv_with_a_wrong_clock(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    web: Any,
    toggles: list[ServiceCall],
) -> None:
    """A TV with a wrong clock learns the time and tries again."""
    tv.clock_error = 86_400
    await set_up(("lamp", "light.lamp"))
    assert (await tv.command(web, "toggle", id="lamp")).status == 200
    assert -86_402 < tv.ha_clock_difference < -86_398
    await settle()
    assert len(toggles) == 1


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"not json",
        b"[]",
        b"\xff\xfe",
        b"{}",
        b'{"type":"other"}',
        b'{"type":["playing"]}',
        b'{"type":"playing"}',
        b'{"type":"playing","state":"dancing"}',
        b'{"type":"playing","state":["playing"]}',
    ],
)
async def test_bodies_that_can_not_be_read(
    tv: SimulatedTv, set_up: SetUp, web: Any, body: bytes
) -> None:
    """A signed message without meaning gets a signed answer."""
    await set_up()
    reply = await tv.post(web, body, tv.sign_message(body))
    assert (reply.status, reply.body, reply.signed) == (400, {"error": "body"}, True)


CLIMATE = {
    "temperature": 24,
    "min_temp": 16,
    "max_temp": 26,
    "supported_features": ClimateEntityFeature.TARGET_TEMPERATURE,
}


@pytest.mark.parametrize(
    ("command", "service", "data"),
    [
        ({"cmd": "toggle", "id": "ac"}, "climate.toggle", {}),
        ({"cmd": "toggle", "id": "dimmer"}, "light.toggle", {}),
        ({"cmd": "toggle", "id": "lamp"}, "light.toggle", {}),
        ({"cmd": "toggle", "id": "boiler"}, "switch.toggle", {}),
        ({"cmd": "toggle", "id": "fan"}, "fan.toggle", {}),
        ({"cmd": "toggle", "id": "guests"}, "input_boolean.toggle", {}),
        ({"cmd": "toggle", "id": "blinds"}, "cover.toggle", {}),
        (
            {"cmd": "temp", "id": "ac", "delta": 1},
            "climate.set_temperature",
            {"temperature": 25},
        ),
        (
            {"cmd": "temp", "id": "ac", "delta": 500},
            "climate.set_temperature",
            {"temperature": 26},
        ),
        (
            {"cmd": "temp", "id": "ac", "delta": -500},
            "climate.set_temperature",
            {"temperature": 16},
        ),
        (
            {"cmd": "temp", "id": "ac_without_target", "delta": -1},
            "climate.set_temperature",
            {"temperature": 23},
        ),
        (
            {"cmd": "bright", "id": "dimmer", "delta": 20},
            "light.turn_on",
            {"brightness_step_pct": 20},
        ),
        (
            {"cmd": "bright", "id": "dimmer", "delta": -900},
            "light.turn_on",
            {"brightness_step_pct": -100},
        ),
        ({"cmd": "cover", "id": "blinds", "move": "open"}, "cover.open_cover", {}),
        ({"cmd": "cover", "id": "blinds", "move": "stop"}, "cover.stop_cover", {}),
        ({"cmd": "cover", "id": "blinds", "move": "close"}, "cover.close_cover", {}),
        # Not allowed.
        ({"cmd": "toggle", "id": "door"}, None, {}),
        ({"cmd": "toggle", "id": "light.secret"}, None, {}),
        ({"cmd": "toggle", "id": "secret"}, None, {}),
        ({"cmd": "toggle", "id": ["lamp"]}, None, {}),
        ({"cmd": "toggle"}, None, {}),
        ({"cmd": "toggle", "id": "broken"}, None, {}),
        ({"cmd": "toggle", "id": "gone"}, None, {}),
        ({"cmd": "temp", "id": "lamp", "delta": 1}, None, {}),
        ({"cmd": "temp", "id": "ac", "delta": "1"}, None, {}),
        ({"cmd": "temp", "id": "ac", "delta": True}, None, {}),
        ({"cmd": "temp", "id": "ac"}, None, {}),
        ({"cmd": "temp", "id": "ac_only_on_off", "delta": 1}, None, {}),
        ({"cmd": "temp", "id": "range", "delta": 1}, None, {}),
        ({"cmd": "bright", "id": "lamp", "delta": 20}, None, {}),
        ({"cmd": "bright", "id": "dimmer", "delta": 0}, None, {}),
        ({"cmd": "bright", "id": "boiler", "delta": 20}, None, {}),
        ({"cmd": "cover", "id": "blinds", "move": "toggle"}, None, {}),
        ({"cmd": "cover", "id": "blinds", "move": ["open"]}, None, {}),
        ({"cmd": "cover", "id": "lamp", "move": "open"}, None, {}),
        ({"cmd": "turn_off", "id": "lamp"}, None, {}),
        ({"cmd": ["toggle"], "id": "lamp"}, None, {}),
        ({"cmd": "sleep"}, None, {}),
        ({"cmd": "sleep", "minutes": "30"}, None, {}),
        ({"cmd": "action"}, None, {}),
        ({"cmd": "action", "id": "x" * 33}, None, {}),
        ({}, None, {}),
        ({"cmd": "refresh"}, None, {}),
    ],
)
async def test_commands(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    web: Any,
    command: dict[str, Any],
    service: str | None,
    data: dict[str, Any],
) -> None:
    """Only chosen devices, only what their kind allows, within their limits."""
    states: dict[str, tuple[str, dict[str, Any]]] = {
        "climate.ac": ("cool", CLIMATE),
        "climate.ac_without_target": ("off", {**CLIMATE, "temperature": None}),
        "climate.range": (
            "heat_cool",
            {
                **CLIMATE,
                "temperature": None,
                "target_temp_low": 18,
                "target_temp_high": 21,
            },
        ),
        "climate.ac_only_on_off": ("cool", {"min_temp": 16, "max_temp": 30}),
        "light.dimmer": ("on", {"supported_color_modes": ["brightness"]}),
        "light.lamp": ("on", {"supported_color_modes": ["onoff"]}),
        "light.secret": ("on", {}),
        "switch.boiler": ("off", {}),
        "switch.broken": ("unavailable", {}),
        "fan.fan": ("off", {}),
        "input_boolean.guests": ("off", {}),
        "cover.blinds": ("open", {}),
        "binary_sensor.door": ("on", {}),
    }
    for entity_id, (state, attributes) in states.items():
        hass.states.async_set(entity_id, state, attributes)
    calls: list[ServiceCall] = []
    for name in [
        "climate.toggle",
        "climate.set_temperature",
        "light.toggle",
        "light.turn_on",
        "switch.toggle",
        "fan.toggle",
        "input_boolean.toggle",
        "cover.toggle",
        "cover.open_cover",
        "cover.stop_cover",
        "cover.close_cover",
        "homeassistant.toggle",
    ]:
        hass.services.async_register(*name.split("."), calls.append)
    events = async_capture_events(hass, "psychotv_action")
    entry = await set_up(
        *[
            (entity_id.split(".")[1], entity_id)
            for entity_id in states
            # Not chosen, and one of the others to keep it at 12 devices.
            if entity_id
            not in (
                "light.secret",
                "fan.fan" if command.get("id") == "range" else "climate.range",
            )
        ],
        ("gone", "switch.gone"),
    )
    tv.received.clear()

    reply = (
        await tv.command(web, **command)
        if command
        else await tv.send(web, {"type": "command"})
    )
    assert (reply.status, reply.body, reply.signed) == (200, {"ok": True}, True)
    await settle()
    assert events == []
    assert entry.runtime_data.sleep_timer.ends_at is None
    if service is None:
        assert calls == []
        # The TV gets the real state back.
        assert len(tv.bodies("/home")) == 1
        return
    (call,) = calls
    assert f"{call.domain}.{call.service}" == service
    entity_id = call.data["entity_id"]
    entity_id = entity_id if isinstance(entity_id, str) else entity_id[0]
    assert entity_id.split(".")[1] == command["id"]
    assert {key: call.data[key] for key in data} == data
    assert len(call.data) == len(data) + 1


async def test_quick_presses(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    web: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Three quick presses are three degrees, also with a slow device."""
    hass.states.async_set("climate.ac", "cool", {**CLIMATE, "max_temp": 30})
    calls = async_mock_service(hass, "climate", "set_temperature")
    await set_up(("ac", "climate.ac"))
    for _ in range(3):
        await tv.command(web, "temp", id="ac", delta=1)
    await settle()
    assert [call.data["temperature"] for call in calls] == [25, 26, 27]


async def test_climate_comes_back_as_it_was(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, settle: Settle, web: Any
) -> None:
    """An air conditioner that was cooling doesn't come back heating."""
    modes = {"hvac_modes": ["off", "heat", "cool", "dry"]}
    hass.states.async_set("climate.ac", "heat", modes)
    entry = await set_up(("ac", "climate.ac"))
    toggles = async_mock_service(hass, "climate", "toggle")
    calls = async_mock_service(hass, "climate", "set_hvac_mode")
    hass.states.async_set("climate.ac", "cool", modes)
    await settle()
    await tv.command(web, "toggle", id="ac")
    await settle()
    assert len(toggles) == 1

    # Also after it was away and Home Assistant restarted.
    hass.states.async_set("climate.ac", "unavailable", modes)
    hass.states.async_set("climate.ac", "off", modes)
    await hass.config_entries.async_reload(entry.entry_id)
    await tv.command(web, "toggle", id="ac")
    await settle()
    assert [call.data["hvac_mode"] for call in calls] == ["cool"]
    # A mode it doesn't have any more is left to Home Assistant.
    hass.states.async_set("climate.ac", "off", {"hvac_modes": ["off", "heat"]})
    await tv.command(web, "toggle", id="ac")
    await settle()
    assert (len(calls), len(toggles)) == (1, 2)
    # It doesn't have to say which modes it has.
    hass.states.async_set("climate.ac", "off", {"hvac_modes": None})
    await tv.command(web, "toggle", id="ac")
    await settle()
    assert (len(calls), len(toggles)) == (1, 3)


@pytest.mark.parametrize(("delta", "target"), [(1, 76), (-1, 74), (50, 86)])
async def test_fahrenheit_without_a_target(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    web: Any,
    delta: int,
    target: int,
) -> None:
    """Without a target it starts from 75 °F, not from 24."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    limits = {"temperature": None, "min_temp": 60, "max_temp": 86}
    hass.states.async_set("climate.ac", "cool", {**CLIMATE, **limits})
    calls = async_mock_service(hass, "climate", "set_temperature")
    await set_up(("ac", "climate.ac"))
    await tv.command(web, "temp", id="ac", delta=delta)
    await settle()
    assert [call.data["temperature"] for call in calls] == [target]


async def test_device_that_fails(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    web: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A device that fails doesn't stop the next command."""
    hass.states.async_set("switch.a", "on")
    calls = async_mock_service(
        hass, "switch", "toggle", raise_exception=HomeAssistantError("no power")
    )
    await set_up(("a", "switch.a"))
    tv.received.clear()
    await tv.command(web, "toggle", id="a")
    await tv.command(web, "toggle", id="a")
    await settle()
    assert len(calls) == 2
    assert tv.bodies("/home")
    assert "The command toggle from the TV failed" in caplog.text


def pc(entity_id: str) -> dict[str, Any]:
    """Return a device with one button that runs this entity."""
    return {
        "id": "pc",
        "entity_id": "switch.office_pc",
        "buttons": [
            {
                "id": "button_2",
                "label": "Shut down",
                "entity_id": entity_id,
                "confirm": True,
            }
        ],
    }


PRESS_SERVICES = (
    "button.press",
    "input_button.press",
    "scene.turn_on",
    "script.turn_on",
)


@pytest.fixture
def presses(hass: HomeAssistant) -> list[ServiceCall]:
    """Catch everything a button can run, and turning the device on or off."""
    calls: list[ServiceCall] = []
    for name in (*PRESS_SERVICES, "switch.toggle"):
        hass.services.async_register(*name.split("."), calls.append)
    return calls


@pytest.mark.parametrize("state", ["unknown", "2026-12-25T10:00:00+00:00", "off"])
@pytest.mark.parametrize("service", PRESS_SERVICES)
async def test_press(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    web: Any,
    presses: list[ServiceCall],
    service: str,
    state: str,
) -> None:
    """A press runs what was chosen, also when that never ran before."""
    entity_id = f"{service.split('.', maxsplit=1)[0]}.shut_down"
    hass.states.async_set("switch.office_pc", "on")
    hass.states.async_set(entity_id, state)
    await set_up(pc(entity_id))
    tv.received.clear()
    reply = await tv.command(web, "press", id="pc", button="button_2")
    assert (reply.status, reply.body, reply.signed) == (200, {"ok": True}, True)
    await settle()
    (call,) = presses
    assert f"{call.domain}.{call.service}" == service
    assert call.data["entity_id"] in (entity_id, [entity_id])
    assert len(call.data) == 1
    assert tv.bodies("/home") == []


@pytest.mark.parametrize(
    ("state", "values"),
    [
        ("off", {"id": "pc", "button": "button_2"}),
        ("unavailable", {"id": "pc", "button": "button_2"}),
        ("unknown", {"id": "pc", "button": "button_2"}),
        ("on", {"id": "pc", "button": "button_1"}),
        ("on", {"id": "pc", "button": "button.shut_down"}),
        ("on", {"id": "pc", "button": ["button_2"]}),
        ("on", {"id": "pc"}),
        ("on", {"id": "lamp", "button": "button_2"}),
        ("on", {"id": "dimmer", "button": "button_2"}),
        ("on", {"id": "nothing", "button": "button_2"}),
        ("on", {"button": "button_2"}),
    ],
)
async def test_press_that_is_not_allowed(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    web: Any,
    presses: list[ServiceCall],
    state: str,
    values: dict[str, Any],
) -> None:
    """Only a button that is shown right now can be pressed."""
    hass.states.async_set("switch.office_pc", state)
    hass.states.async_set("button.shut_down", "unknown")
    hass.states.async_set("switch.lamp", "on")
    hass.states.async_set("light.dimmer", "on", {"supported_color_modes": ["hs"]})
    await set_up(
        pc("button.shut_down"),
        ("lamp", "switch.lamp"),
        {**pc("button.shut_down"), "id": "dimmer", "entity_id": "light.dimmer"},
    )
    tv.received.clear()
    reply = await tv.command(web, "press", **values)
    assert (reply.status, reply.body, reply.signed) == (200, {"ok": True}, True)
    await settle()
    assert presses == []
    assert len(tv.bodies("/home")) == 1


@pytest.mark.parametrize("state", [None, "unavailable"])
async def test_press_without_its_entity(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    web: Any,
    presses: list[ServiceCall],
    caplog: pytest.LogCaptureFixture,
    state: str | None,
) -> None:
    """What a button runs can be deleted. The log says so, and the rest works."""
    hass.states.async_set("switch.office_pc", "on")
    if state:
        hass.states.async_set("script.shut_down", state)
    await set_up(pc("script.shut_down"))
    tv.received.clear()
    await tv.command(web, "press", id="pc", button="button_2")
    await settle()
    assert presses == []
    assert len(tv.bodies("/home")) == 1
    assert "script.shut_down is unavailable or was removed" in caplog.text
    await tv.command(web, "toggle", id="pc")
    await settle()
    assert [call.service for call in presses] == ["toggle"]


async def test_press_that_fails(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    web: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A button that fails or hangs is like a device that does."""
    hass.states.async_set("switch.office_pc", "on")
    hass.states.async_set("button.shut_down", "unknown")
    tries: list[ServiceCall] = []

    async def _press(call: ServiceCall) -> None:
        tries.append(call)
        if len(tries) == 1:
            raise HomeAssistantError("no answer")
        await asyncio.Event().wait()

    hass.services.async_register("button", "press", _press)
    await set_up(pc("button.shut_down"))
    tv.received.clear()
    with patch("custom_components.psychotv.commands._TIMEOUT", 0.05):
        for _ in range(2):
            await tv.command(web, "press", id="pc", button="button_2")
        await settle()
    assert len(tries) == 2
    assert tv.bodies("/home")
    assert caplog.text.count("The command press from the TV failed") == 2


async def test_action(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    web: Any,
    device_registry: dr.DeviceRegistry,
) -> None:
    """A button on a card becomes an event, for automations from before too."""
    entry = await set_up()
    events = async_capture_events(hass, "psychotv_action")
    await tv.command(web, "action", id="lights_off")
    await hass.async_block_till_done()
    (device,) = dr.async_entries_for_config_entry(device_registry, entry.entry_id)
    assert [event.data for event in events] == [
        {"id": "lights_off", "device_id": device.id}
    ]


async def test_test(tv: SimulatedTv, set_up: SetUp, settle: Settle, web: Any) -> None:
    """The test on the TV brings a card and the panel."""
    await set_up()
    tv.received.clear()
    await tv.command(web, "test")
    await settle()
    assert tv.bodies("/notify") == [
        {
            "title": "✅ PsychoTV is connected",
            "message": "Home Assistant can talk to this TV",
            "duration": 8,
        }
    ]
    assert len(tv.bodies("/home")) == 1


async def test_secrets_are_not_logged(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    web: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The keys are nowhere in the log, also with everything logged."""
    caplog.set_level(logging.DEBUG)
    await set_up()
    assert tv.key_ha
    assert tv.key_tv
    await tv.hello(web)
    await tv.post(web, b"junk", tv.sign_message(b"junk"))
    tv.forge_answers = True
    await tv.command(web, "refresh")
    await settle()
    for key in (tv.key_ha, tv.key_tv):
        assert key.hex() not in caplog.text
        assert repr(key) not in caplog.text


async def test_flood(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, settle: Settle, web: Any
) -> None:
    """A slow device doesn't collect commands without end."""
    hass.states.async_set("switch.a", "on")
    go_on = asyncio.Event()
    calls = []

    async def _slow(call: ServiceCall) -> None:
        calls.append(call)
        await go_on.wait()

    hass.services.async_register("switch", "toggle", _slow)
    await set_up(("a", "switch.a"))
    for _ in range(40):
        assert (await tv.command(web, "toggle", id="a")).status == 200
    go_on.set()
    await settle()
    assert 1 < len(calls) < 40

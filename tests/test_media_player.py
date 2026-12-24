"""What is playing, and controlling it."""

import time
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import async_mock_service

from custom_components.psychotv.client import CannotConnect
from homeassistant.components.media_player import MediaPlayerEntityFeature as Feature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceNotSupported

from .conftest import Settle, SetUp
from .simulated_tv import JPEG, SimulatedTv

PLAYER = "media_player.living_room_tv"
CONTROLS = Feature.PLAY | Feature.PAUSE | Feature.STOP


@pytest.mark.parametrize("clock_error", [0, 86_400, -5_000])
async def test_playing(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    web: Any,
    clock_error: int,
) -> None:
    """All details arrive, and the position is right with a wrong clock too."""
    tv.clock_error = clock_error
    await set_up()
    await tv.play(
        web,
        "playing",
        app="com.example.video",
        app_name="Videos",
        title="A film",
        artist="Someone",
        album="An album",
        duration=5400,
        position=100,
        position_ts=tv.now - 20,
        can_seek=True,
        can_next=True,
        can_previous=False,
    )
    state = hass.states.get(PLAYER)
    assert state
    assert state.state == "playing"
    attributes = state.attributes
    assert attributes["app_id"] == "com.example.video"
    assert attributes["app_name"] == "Videos"
    assert attributes["media_title"] == "A film"
    assert attributes["media_artist"] == "Someone"
    assert attributes["media_album_name"] == "An album"
    assert attributes["media_duration"] == 5400
    assert attributes["media_position"] == 100
    updated = attributes["media_position_updated_at"].timestamp()
    assert abs(time.time() - 20 - updated) <= 2
    assert attributes["supported_features"] == (
        CONTROLS | Feature.SEEK | Feature.NEXT_TRACK
    )
    assert "entity_picture" not in attributes

    await tv.play(web, "idle")
    state = hass.states.get(PLAYER)
    assert state
    assert state.state == "idle"
    assert "media_title" not in state.attributes
    assert state.attributes["supported_features"] == 0


async def test_strange_values(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, web: Any
) -> None:
    """Values of the wrong type or size are left out."""
    await set_up()
    await tv.play(
        web,
        "paused",
        title=["x"],
        artist={"a": 1},
        app=5,
        duration=-3,
        position=1e300,
        position_ts="now",
        image=7,
        can_seek="yes",
    )
    state = hass.states.get(PLAYER)
    assert state
    assert state.state == "paused"
    assert state.attributes["supported_features"] == CONTROLS
    for key in ("media_title", "media_artist", "app_id", "media_duration"):
        assert key not in state.attributes
    assert "media_position" not in state.attributes


async def test_cover_from_the_tv(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, web: Any, hass_client: Any
) -> None:
    """Home Assistant fetches the cover from the TV, once for each cover."""
    tv.art = JPEG
    await set_up()
    await tv.play(web, "playing", title="A", image="local:1")
    state = hass.states.get(PLAYER)
    assert state
    first = state.attributes["entity_picture"]
    client = await hass_client()
    for _ in range(2):
        response = await client.get(first)
        assert (response.status, response.content_type) == (200, "image/jpeg")
        assert await response.read() == JPEG
    assert len(tv.bodies("/art.jpg")) == 1

    await tv.play(web, "playing", title="B", image="local:2")
    state = hass.states.get(PLAYER)
    assert state
    assert state.attributes["entity_picture"] != first
    tv.art = None
    response = await client.get(state.attributes["entity_picture"])
    assert response.status == 404


@pytest.mark.parametrize(
    ("image", "used"),
    [
        ("https://example.com/a.jpg", True),
        ("http://192.0.2.7/a.jpg", True),
        ("http://127.0.0.1:8123/api/", False),
        ("http://[::1]/", False),
        ("http://169.254.169.254/x", False),
        ("http://localhost/x", False),
        ("http://192.0.2.10:8123/api/", False),
        ("file:///etc/passwd", False),
        ("http://[bad", False),
        ("", False),
    ],
)
async def test_cover_with_an_address(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    web: Any,
    image: str,
    used: bool,
) -> None:
    """An app can't send Home Assistant to itself."""
    await set_up()
    await tv.play(web, "playing", title="A", image=image)
    state = hass.states.get(PLAYER)
    assert state
    assert ("entity_picture" in state.attributes) is used


async def test_controls(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, web: Any
) -> None:
    """The buttons reach the TV."""
    await set_up()
    await tv.play(web, "playing", can_seek=True, can_next=True, can_previous=True)

    async def _call(service: str, **data: Any) -> None:
        await hass.services.async_call(
            "media_player", service, {"entity_id": PLAYER, **data}, blocking=True
        )

    for service in [
        "media_play",
        "media_pause",
        "media_play_pause",
        "media_stop",
        "media_next_track",
        "media_previous_track",
    ]:
        await _call(service)
    await _call("media_seek", seek_position=61.7)
    assert tv.bodies("/media") == [
        {"action": "play"},
        {"action": "pause"},
        {"action": "pause"},
        {"action": "stop"},
        {"action": "next"},
        {"action": "previous"},
        {"action": "seek", "position": 61},
    ]
    tv.playing = False
    with pytest.raises(HomeAssistantError, match="Nothing is playing"):
        await _call("media_play")
    await tv.stop()
    with pytest.raises(HomeAssistantError, match="doesn't answer"):
        await _call("media_play")


async def test_no_answer_for_a_moment(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, web: Any, settle: Settle
) -> None:
    """What is paused is still there after the TV didn't answer for a moment."""
    entry = await set_up()
    coordinator = entry.runtime_data.coordinator

    async def _go_away_and_come_back(minutes: int) -> str:
        await tv.stop()
        with pytest.raises(CannotConnect):
            await coordinator.async_send("GET", "/art.jpg")
        await tv.start(tv.port)
        now = hass.loop.time() + minutes * 60
        with patch.object(hass.loop, "time", return_value=now):
            await coordinator.async_refresh()
        await settle()
        state = hass.states.get(PLAYER)
        assert state
        return state.state

    # The TV repeats what is playing. Without that it has stopped.
    await tv.play(web, "playing", title="A film")
    assert await _go_away_and_come_back(1) == "playing"
    assert await _go_away_and_come_back(5) == "idle"
    # It doesn't repeat what is paused.
    await tv.play(web, "paused", title="A film")
    assert await _go_away_and_come_back(30) == "paused"
    state = hass.states.get(PLAYER)
    assert state
    assert state.attributes["media_title"] == "A film"


async def test_screen_off(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, web: Any, settle: Settle
) -> None:
    """A TV in standby is off, also when it doesn't answer any more."""
    entry = await set_up()
    tv.screen_on = False
    await tv.play(web, "idle")
    state = hass.states.get(PLAYER)
    assert state
    assert state.state == "off"
    await tv.stop()
    with patch.object(hass.loop, "time", return_value=hass.loop.time() + 700):
        await entry.runtime_data.coordinator.async_refresh()
    await settle()
    state = hass.states.get(PLAYER)
    assert state
    assert state.state == "off"


async def test_turn_off(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, web: Any
) -> None:
    """Turning off goes through the other media player."""
    await set_up(media_player="media_player.other")
    calls = async_mock_service(hass, "media_player", "turn_off")
    state = hass.states.get(PLAYER)
    assert state
    assert state.attributes["supported_features"] == Feature.TURN_OFF
    player = hass.data["entity_components"]["media_player"].get_entity(PLAYER)
    await player.async_turn_off()
    assert [call.data["entity_id"] for call in calls] == ["media_player.other"]


async def test_no_turn_off(hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp) -> None:
    """Without the other media player there is no such button."""
    await set_up()
    with pytest.raises(ServiceNotSupported):
        await hass.services.async_call(
            "media_player", "turn_off", {"entity_id": PLAYER}, blocking=True
        )

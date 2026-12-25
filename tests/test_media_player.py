"""What is playing, and controlling it."""

import time
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import async_capture_events, async_mock_service

from custom_components.psychotv.client import CannotConnect
from homeassistant.components.media_player import MediaPlayerEntityFeature as Feature
from homeassistant.core import HomeAssistant, State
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
        ("http://[::ffff:127.0.0.1]/x", False),
        ("http://[::ffff:192.0.2.10]:8123/x", False),
        ("http://[::ffff:169.254.169.254]/x", False),
        ("http://192.0.2.10.:8123/x", False),
        ("http://192.0.2.10:8096/x", True),
        ("http://[::ffff:192.0.2.10]:8096/x", True),
        ("http://192.0.2.10/x", True),
        ("http://127.0.0.1:8096/x", False),
        ("http://127.1/x", False),
        ("http://192.0.2.7/".ljust(4096, "a"), True),
        ("http://192.0.2.7/".ljust(4097, "a"), False),
        ("http://2130706433/x", False),
        ("http://0x7f000001/x", False),
        ("http://239.0.0.1/x", False),
        ("http://[2001:db8::1]/x", True),
        ("http://[2001:db8::1%251]/x", False),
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


@pytest.mark.parametrize("message", [{"state": "playing"}, {"state": "paused"}])
async def test_screen_that_is_not_known(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    web: Any,
    message: dict[str, Any],
) -> None:
    """A TV that says what is playing, but nothing about its screen, is not off."""
    await tv.stop()
    await set_up()
    assert (await tv.send(web, {"type": "playing", **message})).status == 200
    state = hass.states.get(PLAYER)
    assert state
    assert state.state == message["state"]
    assert state.attributes["supported_features"] == CONTROLS


async def test_repeats_and_jumps(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    web: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The same again every minute changes nothing. A jump and a pause do."""
    await set_up()

    async def _play(state: str = "playing", **values: Any) -> State:
        details = {"title": "A film", "duration": 5400, "position_ts": tv.now}
        await tv.play(web, state, **{**details, **values})
        current = hass.states.get(PLAYER)
        assert current
        return current

    first = await _play(position=100)
    freezer.tick(60)
    # The TV counts in whole seconds, and the message takes time.
    assert (await _play(position=161)) is first
    # The TV can also repeat an old position with its time.
    freezer.tick(60)
    assert (await _play(position=100, position_ts=tv.now - 120)) is first

    jumped = await _play(position=1000)
    assert jumped.attributes["media_position"] == 1000
    assert (
        jumped.attributes["media_position_updated_at"]
        > (first.attributes["media_position_updated_at"])
    )
    back = await _play(position=10)
    assert back.attributes["media_position"] == 10

    paused = await _play("paused", position=15)
    assert (paused.state, paused.attributes["media_position"]) == ("paused", 15)
    freezer.tick(600)
    # A pause doesn't move on.
    assert (await _play("paused", position=15)) is paused
    assert (await _play("paused", position=50)).attributes["media_position"] == 50

    other = await _play(position=50, title="Another film")
    assert other.attributes["media_title"] == "Another film"
    # Something without a position, like live television.
    live = await _play(position=None, position_ts=None, duration=None)
    assert "media_position" not in live.attributes


async def test_buffering(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, web: Any
) -> None:
    """A film that waits for the network can still be controlled."""
    await set_up()
    await tv.play(web, "buffering", title="A film", position=7, can_seek=True)
    state = hass.states.get(PLAYER)
    assert state
    assert state.state == "buffering"
    assert state.attributes["media_title"] == "A film"
    assert state.attributes["media_position"] == 7
    assert state.attributes["supported_features"] == CONTROLS | Feature.SEEK


@pytest.mark.parametrize("state_before", ["playing", "paused"])
async def test_restart_of_home_assistant(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    web: Any,
    settle: Settle,
    state_before: str,
) -> None:
    """After a restart the TV says itself what is playing."""
    entry = await set_up()
    details = {"title": "A film", "duration": 5400, "can_next": True}
    position = {"position": 100, "position_ts": tv.now - 20}
    await tv.play(web, state_before, **details, **position)
    await hass.config_entries.async_reload(entry.entry_id)
    await settle()
    state = hass.states.get(PLAYER)
    assert state
    assert state.state == state_before
    assert state.attributes["media_title"] == "A film"
    assert state.attributes["media_position"] == 100
    updated = state.attributes["media_position_updated_at"].timestamp()
    assert abs(time.time() - 20 - updated) <= 2
    assert state.attributes["supported_features"] == CONTROLS | Feature.NEXT_TRACK


async def test_asked_what_is_playing(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, web: Any, settle: Settle
) -> None:
    """What the TV answers counts like a message. Only that part can be wrong."""
    coordinator = (await set_up()).runtime_data.coordinator
    await tv.play(web, "paused", title="A film")
    hours = 0

    async def _ask(answer: Any) -> State:
        """Ask after a long silence."""
        nonlocal hours
        hours += 1
        tv.now_playing = answer
        tv.speak = not tv.speak
        now = hass.loop.time() + hours * 3600
        with patch.object(hass.loop, "time", return_value=now):
            await coordinator.async_refresh()
        await settle()
        # The rest of the answer always counts.
        assert coordinator.data.speak is tv.speak
        state = hass.states.get(PLAYER)
        assert state
        return state

    # A TV that can't read its player, or says something without a meaning.
    for unusable in (None, "paused", [], {}, {"state": "dancing"}, {"state": None}):
        assert (await _ask(unusable)).state == "paused"
    assert (await _ask({"state": "playing", "title": 5})).state == "playing"
    # Not cleared, although no message came for longer than three minutes.
    now = await _ask({"state": "playing", "title": "Another film"})
    assert (now.state, now.attributes["media_title"]) == ("playing", "Another film")
    assert (await _ask({"state": "idle"})).state == "idle"
    # A TV that plays has to repeat it, when it doesn't say it in the answer.
    await tv.play(web, "playing", title="A film")
    assert (await _ask(None)).state == "idle"


@pytest.mark.parametrize("still_playing", [True, False])
async def test_restart_of_the_app(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    web: Any,
    settle: Settle,
    still_playing: bool,
) -> None:
    """A song that goes on doesn't stop for a moment. One that ended does."""
    await set_up()
    await tv.play(web, "playing", title="A song")
    changes = async_capture_events(hass, "state_changed")
    now_playing = tv.now_playing
    tv.restart_app()
    if still_playing:
        tv.now_playing = now_playing
    await tv.hello(web)
    await settle()
    states = [
        event.data["new_state"].state
        for event in changes
        if event.data["entity_id"] == PLAYER
    ]
    assert states == ([] if still_playing else ["idle"])


async def test_back_after_it_was_away(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, web: Any, settle: Settle
) -> None:
    """What played before the TV was unplugged isn't shown again."""
    entry = await set_up()
    await tv.play(web, "playing", title="A song")
    await tv.stop()
    with pytest.raises(CannotConnect):
        await entry.runtime_data.coordinator.async_send("GET", "/art.jpg")
    changes = async_capture_events(hass, "state_changed")
    # Its server isn't ready yet when it says hello. It still counts as there.
    tv.restart_app()
    await tv.hello(web)
    await settle()
    states = [
        event.data["new_state"].state
        for event in changes
        if event.data["entity_id"] == PLAYER
    ]
    assert states[0] == "idle"
    assert "playing" not in states


async def test_message_while_asking(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, web: Any, settle: Settle
) -> None:
    """A message that comes during the question is newer than the answer."""
    entry = await set_up()
    coordinator = entry.runtime_data.coordinator
    ask = coordinator.client.async_hello

    async def _slow_hello() -> Any:
        tv.screen_on = False
        hello = await ask()
        tv.screen_on = True
        await tv.play(web, "paused", title="Newer")
        return hello

    now = hass.loop.time() + 3600
    with (
        patch.object(coordinator.client, "async_hello", _slow_hello),
        patch.object(hass.loop, "time", return_value=now),
    ):
        await coordinator.async_refresh()
    await settle()
    state = hass.states.get(PLAYER)
    assert state
    assert (state.state, state.attributes["media_title"]) == ("paused", "Newer")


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


@pytest.mark.parametrize(
    ("before", "minutes", "after"),
    [
        ("playing", 2, "playing"),
        ("playing", 4, "idle"),
        ("buffering", 2, "buffering"),
        ("buffering", 4, "idle"),
        ("paused", 2, "paused"),
        ("paused", 60, "paused"),
        ("idle", 60, "idle"),
    ],
)
async def test_tv_that_can_not_read_its_player(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    web: Any,
    settle: Settle,
    before: str,
    minutes: int,
    after: str,
) -> None:
    """What was known is kept, except what the TV would have repeated by now."""
    entry = await set_up()
    await tv.play(web, before, title="A film")
    coordinator = entry.runtime_data.coordinator
    await tv.stop()
    with pytest.raises(CannotConnect):
        await coordinator.async_send("GET", "/art.jpg")
    await tv.start(tv.port)
    tv.now_playing = None
    tv.received.clear()
    now = hass.loop.time() + minutes * 60
    with patch.object(hass.loop, "time", return_value=now):
        await coordinator.async_refresh()
    await settle()
    assert len(tv.bodies("/v1/hello")) == 1
    state = hass.states.get(PLAYER)
    assert state
    assert state.state == after
    assert ("media_title" in state.attributes) is (after != "idle")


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


async def test_turn_off_when_it_is_off(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, web: Any
) -> None:
    """A "good night" automation doesn't fail when the TV is off already."""
    await set_up(media_player="media_player.other")
    component = hass.data["entity_components"]["media_player"]
    other = async_capture_events(hass, "call_service")
    tv.screen_on = False
    await tv.play(web, "idle")
    state = hass.states.get(PLAYER)
    assert state
    assert (state.state, state.attributes["supported_features"]) == (
        "off",
        Feature.TURN_OFF,
    )
    await hass.services.async_call(
        "media_player", "turn_off", {"entity_id": PLAYER}, blocking=True
    )
    assert component.get_entity(PLAYER)
    # Only our own call, the other player isn't asked.
    assert [event.data["service_data"]["entity_id"] for event in other] == [PLAYER]


@pytest.mark.parametrize("screen_on", [True, False])
async def test_toggle(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, web: Any, screen_on: bool
) -> None:
    """Without a way to turn it on, Home Assistant says clearly that it can't."""
    await set_up(media_player="media_player.other")
    tv.screen_on = screen_on
    await tv.play(web, "idle")
    with pytest.raises(ServiceNotSupported):
        await hass.services.async_call(
            "media_player", "toggle", {"entity_id": PLAYER}, blocking=True
        )


async def test_no_turn_off(hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp) -> None:
    """Without the other media player there is no such button."""
    await set_up()
    with pytest.raises(ServiceNotSupported):
        await hass.services.async_call(
            "media_player", "turn_off", {"entity_id": PLAYER}, blocking=True
        )

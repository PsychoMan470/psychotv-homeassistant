"""The sleep timer."""

from datetime import timedelta
from typing import Any

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import async_fire_time_changed, async_mock_service

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .conftest import Settle, SetUp
from .simulated_tv import SimulatedTv

NUMBER = "number.living_room_tv_sleep_timer"
END = "sensor.living_room_tv_sleep_timer_end"
OTHER = "media_player.other"


@pytest.fixture
def later(hass: HomeAssistant, freezer: FrozenDateTimeFactory, settle: Settle) -> Any:
    """Return a function that lets time pass."""

    async def _later(seconds: float) -> None:
        freezer.tick(timedelta(seconds=seconds))
        async_fire_time_changed(hass, dt_util.utcnow())
        await settle()

    return _later


async def _set(hass: HomeAssistant, minutes: int) -> None:
    await hass.services.async_call(
        "number", "set_value", {"entity_id": NUMBER, "value": minutes}, blocking=True
    )


def _state(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    assert state
    return state.state


async def test_from_the_tv(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    web: Any,
    settle: Settle,
    later: Any,
) -> None:
    """Start on the TV, a card a minute before, then the TV goes off."""
    await set_up(media_player=OTHER)
    calls = async_mock_service(hass, "media_player", "turn_off")
    assert (_state(hass, NUMBER), _state(hass, END)) == ("0", "unknown")
    await tv.command(web, "sleep", minutes=30)
    await settle()
    assert _state(hass, NUMBER) == "30"
    end = dt_util.parse_datetime(_state(hass, END), raise_on_error=True)
    assert abs((end - dt_util.utcnow()).total_seconds() - 1800) <= 2
    assert tv.panel
    assert abs(tv.panel["sleep"]["ends_at"] - tv.panel["clock"] - 1800) <= 2

    await later(28 * 60)
    assert tv.bodies("/notify") == []
    await later(62)
    (card,) = tv.bodies("/notify")
    assert card["title"] == "😴 The TV turns off in a minute"
    assert calls == []
    await later(61)
    assert [call.data["entity_id"] for call in calls] == [OTHER]
    assert (_state(hass, NUMBER), _state(hass, END)) == ("0", "unknown")
    assert tv.panel["sleep"] == {"ends_at": 0}


async def test_from_home_assistant(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, settle: Settle, later: Any
) -> None:
    """Start, change and cancel in Home Assistant."""
    await set_up(media_player=OTHER)
    calls = async_mock_service(hass, "media_player", "turn_off")
    await _set(hass, 5)
    await _set(hass, 60)
    await settle()
    await later(10 * 60)
    assert tv.bodies("/notify") == []
    await _set(hass, 0)
    await settle()
    assert tv.panel
    assert tv.panel["sleep"] == {"ends_at": 0}
    await later(3 * 3600)
    assert (calls, tv.bodies("/notify")) == ([], [])


async def test_cancel_from_the_tv(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, settle: Settle, web: Any
) -> None:
    """0 minutes cancels, and a very long time is limited."""
    await set_up()
    await tv.command(web, "sleep", minutes=10**9)
    await settle()
    assert _state(hass, NUMBER) == "240"
    await tv.command(web, "sleep", minutes=0)
    await settle()
    assert _state(hass, NUMBER) == "0"


async def test_one_minute(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, later: Any
) -> None:
    """The card comes at once for a timer of a minute."""
    await set_up(media_player=OTHER)
    calls = async_mock_service(hass, "media_player", "turn_off")
    await _set(hass, 1)
    await later(1)
    assert len(tv.bodies("/notify")) == 1
    await later(61)
    assert len(calls) == 1


async def test_without_a_media_player(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    later: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The card says that Home Assistant can't turn the TV off."""
    await set_up()
    await _set(hass, 2)
    await later(61)
    (card,) = tv.bodies("/notify")
    assert "can't turn this TV off yet" in card["message"]
    await later(61)
    assert "no media player is chosen" in caplog.text


async def test_media_player_that_fails(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    later: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A media player that fails doesn't leave the timer hanging."""
    await set_up(media_player=OTHER)
    async_mock_service(
        hass, "media_player", "turn_off", raise_exception=HomeAssistantError("busy")
    )
    await _set(hass, 1)
    await later(1)
    await later(61)
    assert _state(hass, NUMBER) == "0"
    assert "could not turn the TV off: busy" in caplog.text


async def test_turned_off_by_hand(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, web: Any, later: Any
) -> None:
    """Off for a moment changes nothing, off for longer cancels."""
    await set_up(media_player=OTHER)
    calls = async_mock_service(hass, "media_player", "turn_off")
    await _set(hass, 60)
    tv.screen_on = False
    await tv.play(web, "idle")
    await later(30)
    tv.screen_on = True
    await tv.play(web, "idle")
    await later(120)
    assert _state(hass, NUMBER) == "60"

    tv.screen_on = False
    await tv.play(web, "idle")
    await later(61)
    assert _state(hass, NUMBER) == "0"
    await later(3700)
    assert calls == []


async def test_restart(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    later: Any,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The timer goes on after a restart of Home Assistant."""
    entry = await set_up(media_player=OTHER)
    calls = async_mock_service(hass, "media_player", "turn_off")
    await _set(hass, 30)
    await hass.config_entries.async_unload(entry.entry_id)
    freezer.tick(600)
    await hass.config_entries.async_setup(entry.entry_id)
    await settle()
    assert _state(hass, NUMBER) == "30"
    await later(19 * 60 + 2)
    assert len(tv.bodies("/notify")) == 1

    # It ended a moment ago: there is still a minute to say no.
    await _set(hass, 5)
    await hass.config_entries.async_unload(entry.entry_id)
    freezer.tick(6 * 60)
    await hass.config_entries.async_setup(entry.entry_id)
    await settle()
    await later(1)
    assert len(tv.bodies("/notify")) == 2
    assert calls == []
    await later(61)
    assert len(calls) == 1

    # It ended long ago: nobody expects the TV to go off now.
    await _set(hass, 5)
    await hass.config_entries.async_unload(entry.entry_id)
    freezer.tick(3600)
    await hass.config_entries.async_setup(entry.entry_id)
    await settle()
    assert _state(hass, NUMBER) == "0"
    await later(120)
    assert len(calls) == 1

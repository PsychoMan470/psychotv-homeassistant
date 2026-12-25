"""The state of a Psycho TV and the way to it."""

import asyncio
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import logging
import math
from typing import TYPE_CHECKING, Any, override

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.network import NoURLAvailableError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .client import (
    CannotConnect,
    Hello,
    NotPaired,
    PsychoTvError,
    Refused,
    async_get_client,
    text,
)
from .const import (
    CONF_HA_NAME,
    CONF_HA_URL,
    CONF_KEY_HA,
    CONF_KEY_TV,
    DOMAIN,
    REPEAT_INTERVAL,
)
from .helpers import async_get_local_url
from .protocol import MAX_JSON_BYTES, Keys

if TYPE_CHECKING:
    from .commands import CommandRunner
    from .panel import HomePanel
    from .sleep_timer import SleepTimer
    from .storage import PsychoTvStore

_LOGGER = logging.getLogger(__name__)

# How often to look if there is a reason to ask the TV how it is doing.
_CHECK_INTERVAL = timedelta(minutes=1)
# A TV that is on sends something at least this often, or is asked.
_SILENCE = timedelta(minutes=3)

_MAX_IMAGE = 4096
_MAX_SECONDS = 10_000_000
_PLAYING_STATES = ("playing", "paused", "buffering", "idle")
# The position may differ this much from what we expect before it counts as a jump.
_POSITION_TOLERANCE = 2


@dataclass(slots=True)
class PsychoTvRuntime:
    """Everything that runs for one TV."""

    commands: CommandRunner
    coordinator: PsychoTvCoordinator
    panel: HomePanel
    sleep_timer: SleepTimer
    store: PsychoTvStore


type PsychoTvConfigEntry = ConfigEntry[PsychoTvRuntime]


@dataclass(frozen=True, slots=True, kw_only=True)
class Playing:
    """What is playing on the TV."""

    state: str = "idle"
    app: str = ""
    app_name: str = ""
    title: str = ""
    artist: str = ""
    album: str = ""
    duration: int | None = None
    position: int | None = None
    position_at: datetime | None = None
    image: str = ""
    can_seek: bool = False
    can_next: bool = False
    can_previous: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class TvData:
    """What we know about the TV."""

    name: str
    # The TV answered the last time, or sent something since.
    online: bool = False
    # None as long as the TV never said it. Keeps the last word when it goes offline.
    screen_on: bool | None = None
    app_version: str | None = None
    overlay: bool = True
    speak: bool = False
    playing: Playing = Playing()


def _seconds(value: object) -> int | None:
    """Return a number of seconds the TV sent, if it makes sense."""
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not math.isfinite(value)
        or not 0 <= value <= _MAX_SECONDS
    ):
        return None
    return int(value)


def _parse_playing(message: dict[str, Any], before: Playing, now: datetime) -> Playing:
    """Read a message about what is playing.

    Raises:
        ValueError: If the message has no known state.
    """
    if (state := message.get("state")) not in _PLAYING_STATES:
        raise ValueError("Unknown state")
    if state == "idle":
        return Playing(
            app=text(message.get("app"), 200),
            app_name=text(message.get("app_name"), 200),
        )

    position = _seconds(message.get("position"))
    position_at: datetime | None = None
    if position is not None:
        # Both times are on the clock of the TV, which can be wrong.
        clock, position_ts = message.get("clock"), message.get("position_ts")
        age = 0
        if isinstance(clock, int | float) and isinstance(position_ts, int | float):
            age = _seconds(clock - position_ts) or 0
        position_at = now - timedelta(seconds=age)

    image = text(message.get("image"), _MAX_IMAGE + 1)
    playing = Playing(
        state=state,
        app=text(message.get("app"), 200),
        app_name=text(message.get("app_name"), 200),
        title=text(message.get("title"), 500),
        artist=text(message.get("artist"), 500),
        album=text(message.get("album"), 500),
        duration=_seconds(message.get("duration")) or None,
        position=position,
        position_at=position_at,
        # A part of an address leads nowhere.
        image=image if len(image) <= _MAX_IMAGE else "",
        can_seek=message.get("can_seek") is True,
        can_next=message.get("can_next") is True,
        can_previous=message.get("can_previous") is True,
    )

    # The TV repeats the message every minute. Without a jump nothing changed.
    if (
        replace(playing, position=before.position, position_at=before.position_at)
        == before
        and playing.position_at is not None
        and before.position is not None
        and before.position_at is not None
        and playing.position is not None
    ):
        expected = float(before.position)
        if state == "playing":
            expected += (playing.position_at - before.position_at).total_seconds()
        if abs(expected - playing.position) <= _POSITION_TOLERANCE:
            return before
    return playing


class PsychoTvCoordinator(DataUpdateCoordinator[TvData]):
    """Keeps the state of the TV. The TV pushes, we only ask when it is silent."""

    config_entry: PsychoTvConfigEntry

    def __init__(self, hass: HomeAssistant, entry: PsychoTvConfigEntry) -> None:
        """Set up the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=_CHECK_INTERVAL,
        )
        if TYPE_CHECKING:
            assert entry.unique_id is not None
        self.tv_id = entry.unique_id
        self.client = async_get_client(
            hass,
            entry.data[CONF_HOST],
            Keys(
                ha=bytes.fromhex(entry.data[CONF_KEY_HA]),
                tv=bytes.fromhex(entry.data[CONF_KEY_TV]),
            ),
        )
        self.data = TvData(name=entry.title)
        self._keys = (entry.data[CONF_KEY_HA], entry.data[CONF_KEY_TV])
        # How often the TV was heard, to see if something came in the meantime.
        self._contacts = 0
        self._asking: asyncio.Task[None] | None = None
        self._last_contact: float | None = None
        self._last_playing: float | None = None
        self._last_question: float | None = None
        self._not_paired = False
        self._refused_address: tuple[str, str] | None = None

    @property
    def awake(self) -> bool:
        """Tell if the TV answers and its screen is on."""
        return self.data.online and self.data.screen_on is True

    @override
    async def _async_update_data(self) -> TvData:
        """Ask the TV how it is doing, when there is a reason to."""
        now = self.hass.loop.time()
        if self.data.online:
            # In standby the TV tells us itself when its screen goes on.
            silence = _SILENCE if self.data.screen_on else REPEAT_INTERVAL
            last = self._last_contact
        else:
            silence = REPEAT_INTERVAL if self._not_paired else timedelta()
            last = self._last_question
        if last is not None and now - last < silence.total_seconds():
            return self.data

        self._last_question = asked_at = now
        contacts = self._contacts
        try:
            hello = await self.client.async_hello()
        except PsychoTvError as err:
            _LOGGER.debug("No answer: %s", err)
            return self._data_after(err, contacts)
        if hello.tv_id != self.tv_id:
            return self._data_after(None, contacts)
        data = self._online(hello, asked_at)
        self.config_entry.async_create_background_task(
            self.hass, self.async_tell_address(), "psychotv tell address"
        )
        return data

    async def async_send(
        self,
        method: str,
        target: str,
        body: dict[str, Any] | None = None,
        *,
        limit: int = MAX_JSON_BYTES,
    ) -> bytes:
        """Send something to the TV and learn from the result if it is there."""
        contacts = self._contacts
        try:
            answer = await self.client.async_request(method, target, body, limit=limit)
        except (NotPaired, CannotConnect) as err:
            data = self._data_after(err, contacts)
            if data is not self.data:
                self.async_set_updated_data(data)
            raise
        except Refused:
            self._async_contact()
            raise
        self._async_contact()
        return answer

    @callback
    def async_handle_hello(self, message: dict[str, Any]) -> None:
        """The app on the TV started, or was just paired."""
        self._heard()
        # A song can go on while the app starts again, so the TV is asked. Until it
        # answers nothing changes, or automations would see it stop for a moment. When
        # the TV was away, what it played before is over.
        data = replace(
            self.data,
            name=text(message.get("name"), 60) or self.data.name,
            app_version=text(message.get("app_version"), 40) or self.data.app_version,
            playing=self.data.playing if self.data.online else Playing(),
        )
        if isinstance(message.get("screen_on"), bool):
            data = replace(data, screen_on=message["screen_on"])
        self._async_update_device(data)
        self.async_set_updated_data(self._answering(data))
        self._async_ask()

    @callback
    def async_handle_command(self) -> None:
        """Somebody uses the TV. Then it is there, and its screen is on.

        What we know is old when it says something else, so the TV is asked.
        """
        self._heard()
        if not self.awake and (self._asking is None or self._asking.done()):
            self._async_ask()

    @callback
    def _async_ask(self) -> None:
        """Ask the TV how it is doing, after it sent something."""
        self._asking = self.config_entry.async_create_background_task(
            self.hass, self._async_ask_after_message(), "psychotv ask"
        )

    async def _async_ask_after_message(self) -> None:
        """Ask the TV. No answer doesn't mean that it is away, it was just there."""
        asked_at = self.hass.loop.time()
        try:
            hello = await self.client.async_hello()
        except PsychoTvError as err:
            # The next question finds out more.
            _LOGGER.debug("No answer after a message: %s", err)
        else:
            if hello.tv_id == self.tv_id:
                self.async_set_updated_data(self._online(hello, asked_at))
        await self.async_tell_address()

    @callback
    def async_handle_playing(self, message: dict[str, Any]) -> None:
        """Something else is playing, or the screen went on or off.

        Raises:
            ValueError: If the message can't be read.
        """
        playing = _parse_playing(message, self.data.playing, dt_util.utcnow())
        self._heard()
        self._last_playing = self.hass.loop.time()
        data = replace(self.data, playing=playing)
        if isinstance(message.get("screen_on"), bool):
            data = replace(data, screen_on=message["screen_on"])
        self.async_set_updated_data(self._answering(data))

    async def async_tell_address(self) -> None:
        """Tell the TV our name and address when it knows other ones."""
        try:
            now = (self.hass.config.location_name, async_get_local_url(self.hass))
        except NoURLAvailableError:
            return
        entry_data = self.config_entry.data
        told = (entry_data.get(CONF_HA_NAME), entry_data.get(CONF_HA_URL))
        if now in (told, self._refused_address):
            return
        body = {CONF_HA_NAME: now[0], CONF_HA_URL: now[1]}
        try:
            await self.async_send("POST", "/v1/update", body)
        except Refused as err:
            self._refused_address = now
            _LOGGER.warning("The TV refused the address of Home Assistant: %s", err)
        except PsychoTvError as err:
            _LOGGER.debug("Could not tell the address: %s", err)
        else:
            self.hass.config_entries.async_update_entry(
                self.config_entry, data={**self.config_entry.data, **body}
            )

    def _heard(self) -> None:
        """Remember that the TV was there just now."""
        self._contacts += 1
        self._last_contact = self.hass.loop.time()

    def _data_after(self, err: PsychoTvError | None, contacts: int) -> TvData:
        """Return the data after the TV gave no good answer.

        Args:
            err: What went wrong, None when another TV answered.
            contacts: How often the TV was heard before it was asked.
        """
        entry_data = self.config_entry.data
        keys = (entry_data.get(CONF_KEY_HA), entry_data.get(CONF_KEY_TV))
        if contacts != self._contacts or keys != self._keys:
            # Something newer came while we waited, or the TV was paired again.
            return self.data
        if isinstance(err, NotPaired):
            self._async_not_paired()
        return self._offline()

    @callback
    def _async_contact(self) -> None:
        """The TV answered."""
        self._heard()
        if not self.data.online:
            self.async_set_updated_data(self._answering(self.data))

    @callback
    def _async_not_paired(self) -> None:
        """The TV doesn't know this connection any more."""
        self._not_paired = True
        self.config_entry.async_start_reauth(self.hass)

    def _online(self, hello: Hello, asked_at: float) -> TvData:
        """Return the data after the TV said how it is doing."""
        self._heard()
        # A message that came while we asked is newer than the answer.
        is_old = self._last_playing is not None and self._last_playing >= asked_at
        screen_on = hello.screen_on
        if is_old and self.data.screen_on is not None:
            screen_on = self.data.screen_on
        data = replace(
            self.data,
            playing=self.data.playing if is_old else self._playing_after(hello),
            name=hello.name or self.data.name,
            app_version=hello.app_version or None,
            screen_on=screen_on,
            overlay=hello.overlay,
            speak=hello.speak,
        )
        self._async_update_device(data)
        return self._answering(data)

    def _playing_after(self, hello: Hello) -> Playing:
        """Return what is playing after the TV said how it is doing."""
        before = self.data.playing
        if hello.playing is not None:
            try:
                playing = _parse_playing(hello.playing, before, dt_util.utcnow())
            except ValueError as err:
                _LOGGER.debug("What is playing can't be read: %s", err)
            else:
                self._last_playing = self.hass.loop.time()
                return playing
        # The TV leaves it out when it can't read its player in time.
        if before.state != "paused" and (
            self._last_playing is None
            or self.hass.loop.time() - self._last_playing > _SILENCE.total_seconds()
        ):
            # The TV repeats what is playing every minute. It must have stopped.
            return Playing()
        return before

    def _answering(self, data: TvData) -> TvData:
        """Return the data of a TV that is there."""
        if not self.data.online:
            _LOGGER.debug("The TV answers")
        self._not_paired = False
        return replace(data, online=True)

    def _offline(self) -> TvData:
        """Return the data of a TV that doesn't answer."""
        if self.data.online:
            _LOGGER.debug("The TV doesn't answer any more")
        # The TV doesn't repeat what is paused, so that is kept.
        return replace(self.data, online=False)

    @callback
    def _async_update_device(self, data: TvData) -> None:
        """Keep the name and the version of the device right."""
        if (data.name, data.app_version) == (self.data.name, self.data.app_version):
            return
        registry = dr.async_get(self.hass)
        if device := registry.async_get_device_by_identifier(
            (DOMAIN, self.tv_id), self.config_entry.entry_id
        ):
            registry.async_update_device(
                device.id, name=data.name, sw_version=data.app_version
            )

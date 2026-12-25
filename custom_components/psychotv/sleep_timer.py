"""The sleep timer: a card a minute before the end, then the TV goes off."""

from collections.abc import Callable
from datetime import datetime, timedelta
import logging

from homeassistant.components.media_player import DOMAIN as MEDIA_PLAYER_DOMAIN
from homeassistant.const import ATTR_ENTITY_ID, SERVICE_TURN_OFF
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .client import PsychoTvError
from .const import MAX_SLEEP_MINUTES
from .coordinator import PsychoTvConfigEntry, PsychoTvCoordinator
from .helpers import async_get_texts
from .storage import PsychoTvStore, Sleep

_LOGGER = logging.getLogger(__name__)

_WARNING_SECONDS = 60
_WARNING_CARD_SECONDS = 15
# Off by hand for this long cancels the timer.
_OFF_SECONDS = 60
# After a restart, a timer that ended longer ago than this is dropped.
_LATE_SECONDS = 600
# Two times this close together are the same.
_SAME = timedelta(seconds=1)


class SleepTimer:
    """Turns the TV off after a while. Runs in Home Assistant."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: PsychoTvConfigEntry,
        coordinator: PsychoTvCoordinator,
        store: PsychoTvStore,
        media_player: str | None,
    ) -> None:
        """Set up the timer. Nothing runs yet."""
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._store = store
        self._media_player = media_player
        self._listeners: list[CALLBACK_TYPE] = []
        self._cancel_off: CALLBACK_TYPE | None = None
        self._cancel_step: CALLBACK_TYPE | None = None
        self._ends_at: datetime | None = None

    @property
    def ends_at(self) -> datetime | None:
        """Return when the TV goes off, on the clock as it is set now."""
        if (sleep := self._store.sleep) is None:
            return None
        left = timedelta(seconds=sleep.deadline - self._hass.loop.time())
        ends_at = dt_util.utcnow() + left
        # The two clocks never agree completely. That must not look like a change.
        if self._ends_at is None or abs(ends_at - self._ends_at) >= _SAME:
            self._ends_at = ends_at
        return self._ends_at

    @property
    def minutes(self) -> int:
        """Return how long the running timer was set for, 0 when there is none."""
        return self._store.sleep.minutes if self._store.sleep else 0

    @callback
    def async_add_listener(self, listener: CALLBACK_TYPE) -> Callable[[], None]:
        """Call the listener when the timer changed."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    @callback
    def async_setup(self) -> None:
        """Follow the TV. A timer can be started from here on."""
        self._entry.async_on_unload(self._async_stop)
        self._entry.async_on_unload(
            self._coordinator.async_add_listener(self._async_check_screen)
        )

    @callback
    def async_restore(self) -> None:
        """Go on with the timer after a restart."""
        if (sleep := self._store.sleep) is None or self._cancel_step:
            # The second: it was started while Home Assistant was starting.
            return
        if self._hass.loop.time() - sleep.deadline > _LATE_SECONDS:
            self.async_cancel()
            return
        self._async_schedule()

    @callback
    def async_start(self, minutes: int) -> None:
        """Start the timer, or start it again with another time."""
        minutes = max(1, min(minutes, MAX_SLEEP_MINUTES))
        self._async_stop()
        self._store.sleep = Sleep(
            deadline=self._hass.loop.time() + minutes * 60,
            minutes=minutes,
            warned=False,
        )
        self._async_schedule()
        self._async_changed()

    @callback
    def async_cancel(self) -> None:
        """Stop the timer. The TV stays on."""
        self._async_stop()
        if self._store.sleep is None:
            return
        self._store.sleep = None
        self._async_changed()

    @callback
    def _async_changed(self) -> None:
        """Save, and tell the entities and the panel."""
        self._store.async_schedule_save()
        for listener in list(self._listeners):
            listener()

    @callback
    def _async_stop(self) -> None:
        """Stop everything that is planned."""
        if self._cancel_step:
            self._cancel_step()
            self._cancel_step = None
        if self._cancel_off:
            self._cancel_off()
            self._cancel_off = None

    @callback
    def _async_schedule(self) -> None:
        """Plan the next step: the card, or the end.

        The TV can be off by hand already. That goes on counting.
        """
        if self._cancel_step:
            self._cancel_step()
            self._cancel_step = None
        if (sleep := self._store.sleep) is None:
            return
        left = sleep.deadline - self._hass.loop.time()
        if sleep.warned:
            self._cancel_step = async_call_later(
                self._hass, max(0, left), self._async_end
            )
        else:
            self._cancel_step = async_call_later(
                self._hass, max(0, left - _WARNING_SECONDS), self._async_warn
            )
        self._async_check_screen()

    async def _async_warn(self, _now: datetime) -> None:
        """Say on the TV that it goes off in a minute."""
        self._cancel_step = None
        if (sleep := self._store.sleep) is None:
            return
        sleep.warned = True
        # Without a full minute left, after a restart, the minute starts now.
        sleep.deadline = self._hass.loop.time() + _WARNING_SECONDS
        self._async_schedule()
        self._async_changed()
        if not self._coordinator.awake:
            return
        texts = await async_get_texts(self._hass)
        prefix = "sleep" if self._media_player else "sleep_no_player"
        try:
            await self._coordinator.async_send(
                "POST",
                "/notify",
                {
                    "title": texts[f"{prefix}_title"],
                    "message": texts[f"{prefix}_message"],
                    "duration": _WARNING_CARD_SECONDS,
                },
            )
        except PsychoTvError as err:
            _LOGGER.debug("Could not announce the end of the sleep timer: %s", err)

    async def _async_end(self, _now: datetime) -> None:
        """Turn the TV off."""
        self._cancel_step = None
        self.async_cancel()
        if self._coordinator.data.screen_on is False:
            return
        if self._media_player is None:
            _LOGGER.warning(
                "The sleep timer ended, but no media player is chosen to turn the TV off"
            )
            return
        try:
            await self._hass.services.async_call(
                MEDIA_PLAYER_DOMAIN,
                SERVICE_TURN_OFF,
                {ATTR_ENTITY_ID: self._media_player},
                blocking=True,
            )
        except HomeAssistantError as err:
            _LOGGER.warning("The sleep timer could not turn the TV off: %s", err)

    @callback
    def _async_check_screen(self) -> None:
        """Cancel the timer when the TV was turned off by hand."""
        if self._store.sleep is not None and self._coordinator.data.screen_on is False:
            if self._cancel_off is None:
                self._cancel_off = async_call_later(
                    self._hass, _OFF_SECONDS, self._async_still_off
                )
        elif self._cancel_off:
            self._cancel_off()
            self._cancel_off = None

    @callback
    def _async_still_off(self, _now: datetime) -> None:
        """The screen stayed off."""
        self._cancel_off = None
        self.async_cancel()

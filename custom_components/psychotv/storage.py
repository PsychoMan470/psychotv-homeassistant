"""What a Psycho TV connection remembers over a restart of Home Assistant."""

from dataclasses import dataclass
import time
from typing import Any, TypedDict

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .protocol import NonceMemory

_SAVE_DELAY = 1
_VERSION = 1


class Chip(TypedDict):
    """A chip in the top bar of the TV."""

    text: str
    level: str


@dataclass(slots=True)
class Sleep:
    """A running sleep timer."""

    # On the clock of the event loop, which nobody can set.
    deadline: float
    minutes: int
    warned: bool


class PsychoTvStore:
    """The chips, the modes, the sleep timer and the nonces of one TV."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Set up the store. Nothing is read yet."""
        self._loop = hass.loop
        self._store: Store[dict[str, Any]] = Store(
            hass, _VERSION, f"{DOMAIN}.{entry_id}", private=True
        )
        self.chips: dict[str, Chip] = {}
        # Chips the TV may still show, although they were removed.
        self.removed_chips: set[str] = set()
        # The last mode of each climate device that was on, by its id on the panel.
        self.modes: dict[str, str] = {}
        self.nonces = NonceMemory()
        self.sleep: Sleep | None = None

    async def async_load(self) -> None:
        """Read what was remembered."""
        if (data := await self._store.async_load()) is None:
            return
        self.chips = data["chips"]
        self.removed_chips = set(data["removed_chips"])
        self.modes = data.get("modes", {})
        self.nonces = NonceMemory(data["nonces"])
        if sleep := data["sleep"]:
            # Only here the clock on the wall counts. When it was set in the meantime,
            # the timer still doesn't get longer than it was.
            longest = 60 if sleep["warned"] else sleep["minutes"] * 60
            left = min(sleep["ends_at"] - time.time(), longest)
            self.sleep = Sleep(
                deadline=self._loop.time() + left,
                minutes=sleep["minutes"],
                warned=sleep["warned"],
            )

    @callback
    def async_schedule_save(self) -> None:
        """Save soon."""
        self._store.async_delay_save(self._data, _SAVE_DELAY)

    async def async_save(self) -> None:
        """Save now."""
        await self._store.async_save(self._data())

    async def async_remove(self) -> None:
        """Forget everything."""
        await self._store.async_remove()

    def _data(self) -> dict[str, Any]:
        """Return what is saved."""
        return {
            "chips": dict(self.chips),
            "modes": dict(self.modes),
            "nonces": self.nonces.as_dict(),
            "removed_chips": sorted(self.removed_chips),
            "sleep": self.sleep
            and {
                "ends_at": time.time() + self.sleep.deadline - self._loop.time(),
                "minutes": self.sleep.minutes,
                "warned": self.sleep.warned,
            },
        }

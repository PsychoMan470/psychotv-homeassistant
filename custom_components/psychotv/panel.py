"""The Home panel and the chips on the TV."""

import asyncio
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from enum import StrEnum
import hashlib
import logging
import math
import time
from typing import Any, Self

from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.climate import (
    ATTR_TARGET_TEMP_HIGH,
    ATTR_TARGET_TEMP_LOW,
    HVACMode,
)
from homeassistant.components.cover import CoverState
from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_SUPPORTED_COLOR_MODES,
    brightness_supported,
)
from homeassistant.components.sensor import SensorDeviceClass, async_rounded_state
from homeassistant.const import (
    ATTR_DEVICE_CLASS,
    ATTR_TEMPERATURE,
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    Platform,
)
from homeassistant.core import (
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
    split_entity_id,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_track_entity_registry_updated_event,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.translation import (
    async_load_integrations,
    async_translate_state,
)
from homeassistant.util import dt as dt_util

from .client import PsychoTvError, Refused, encode_body
from .const import (
    CONF_BUTTONS,
    CONF_DEVICES,
    CONF_MEDIA_PLAYER,
    ICON_AUTO,
    MAX_CHIP_TEXT,
    MAX_CHIPS,
    MAX_ITEM_NAME,
    MAX_ITEM_TEXT,
    REPEAT_INTERVAL,
)
from .coordinator import PsychoTvConfigEntry, PsychoTvCoordinator
from .helpers import async_get_texts, one_line, shorten
from .sleep_timer import SleepTimer
from .storage import Chip, PsychoTvStore

_LOGGER = logging.getLogger(__name__)

# Changes that come this close together go to the TV as one.
_JOIN_SECONDS = 0.5

_ATTR_CURRENT_POSITION = "current_position"
_ATTR_CURRENT_TEMPERATURE = "current_temperature"

_RANGE = (ATTR_TARGET_TEMP_LOW, ATTR_TARGET_TEMP_HIGH)

_OPENINGS = {
    BinarySensorDeviceClass.DOOR,
    BinarySensorDeviceClass.GARAGE_DOOR,
    BinarySensorDeviceClass.OPENING,
    BinarySensorDeviceClass.WINDOW,
}
_MOMENTS = {SensorDeviceClass.TIMESTAMP, SensorDeviceClass.UPTIME}


class Kind(StrEnum):
    """The kinds of devices the panel knows."""

    CLIMATE = "climate"
    COVER = "cover"
    INFO = "info"
    LIGHT = "light"
    SWITCH = "switch"


def _known(cls: type, stored: Mapping[str, Any]) -> dict[str, Any]:
    """Return what is stored without the fields a newer version added."""
    names = {field.name for field in fields(cls)}
    return {key: value for key, value in stored.items() if key in names}


@dataclass(frozen=True, slots=True)
class PanelButton:
    """A button that a device has on the TV while it is on."""

    # What the TV knows the button by. It says nothing about the entity.
    id: str
    label: str
    entity_id: str
    # The TV asks "Sure?" first.
    confirm: bool = True


@dataclass(frozen=True, slots=True)
class PanelDevice:
    """A device the user chose. This is also how it is stored in the options."""

    # What the TV knows the device by. It never changes, see `panel_id`.
    id: str
    entity_id: str
    # Empty: the name in Home Assistant.
    name: str = ""
    icon: str = ICON_AUTO
    buttons: tuple[PanelButton, ...] = ()

    @classmethod
    def from_dict(cls, stored: Mapping[str, Any]) -> Self:
        """Return a device that was stored, also by an older or a newer version."""
        buttons = tuple(
            PanelButton(**_known(PanelButton, button))
            for button in stored.get(CONF_BUTTONS, [])
        )
        return cls(**{**_known(cls, stored), CONF_BUTTONS: buttons})

    def as_dict(self) -> dict[str, Any]:
        """Return the device as it is stored."""
        stored = asdict(self)
        if buttons := stored.pop(CONF_BUTTONS):
            stored[CONF_BUTTONS] = list(buttons)
        return stored


class TooManyChips(Exception):
    """The TV has no room for another chip."""


def panel_id(hass: HomeAssistant, entity_id: str) -> str:
    """Return the id for a newly chosen device.

    The TV remembers its order and what is hidden by this id. The same device gets
    the same id again when it is removed and chosen later.
    """
    registry_entry = er.async_get(hass).async_get(entity_id)
    source = registry_entry.id if registry_entry else entity_id
    return hashlib.sha256(source.encode()).hexdigest()[:16]


def device_kind(entity_id: str, state: State | None) -> Kind:
    """Return how the panel shows a device, and with that what it can do."""
    domain = split_entity_id(entity_id)[0]
    if domain == Platform.CLIMATE:
        return Kind.CLIMATE
    if domain == Platform.COVER:
        return Kind.COVER
    if domain == Platform.LIGHT:
        modes = state.attributes.get(ATTR_SUPPORTED_COLOR_MODES) if state else None
        try:
            return Kind.LIGHT if brightness_supported(modes) else Kind.SWITCH
        except TypeError:
            # Not a list of modes at all. On and off still work.
            return Kind.SWITCH
    if domain in (Platform.BINARY_SENSOR, Platform.SENSOR):
        return Kind.INFO
    return Kind.SWITCH


def is_available(state: State | None) -> bool:
    """Tell if the device has a state that means something."""
    return state is not None and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN)


def can_press(state: State | None) -> bool:
    """Tell if what a button runs is there. Never pressed is "unknown", and fine."""
    return state is not None and state.state != STATE_UNAVAILABLE


def shown_buttons(device: PanelDevice, state: State | None) -> tuple[PanelButton, ...]:
    """Return the buttons the TV shows right now instead of the switch."""
    if (
        state is None
        or state.state != STATE_ON
        or device_kind(device.entity_id, state) is not Kind.SWITCH
    ):
        return ()
    return device.buttons


def _number(value: object) -> float | None:
    """Return the value when it is a number."""
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not math.isfinite(value)
    ):
        return None
    return value


def is_temperature_range(state: State) -> bool:
    """Tell if a climate device keeps the temperature between two others."""
    return state.attributes.get(ATTR_TEMPERATURE) is None and all(
        _number(state.attributes.get(key)) is not None for key in _RANGE
    )


def _left_to_right(value: str) -> str:
    """Keep a value like "-5°" or a range in its order between Hebrew words."""
    return f"\N{LEFT-TO-RIGHT ISOLATE}{value}\N{POP DIRECTIONAL ISOLATE}"


def _degrees(value: float) -> str:
    """Return a temperature. Only a minus sign can move in a Hebrew text."""
    return _left_to_right(f"{value:g}°") if value < 0 else f"{value:g}°"


def _climate_text(state: State, texts: Mapping[str, str]) -> str:
    """Return for example "Cool · 24° · room 26°"."""
    parts = [texts.get(f"mode_{state.state}", state.state)]
    if (target := _number(state.attributes.get(ATTR_TEMPERATURE))) is not None:
        parts.append(_degrees(target))
    elif is_temperature_range(state):
        low, high = (state.attributes[key] for key in _RANGE)
        parts.append(_left_to_right(f"{low:g}–{high:g}°"))
    if (
        current := _number(state.attributes.get(_ATTR_CURRENT_TEMPERATURE))
    ) is not None:
        parts.append(f"{texts['room']} {_degrees(current)}")
    return " · ".join(parts)


def _light_text(state: State, texts: Mapping[str, str]) -> str:
    """Return for example "On · 60%"."""
    if state.state != STATE_ON:
        return texts["off"]
    if (brightness := _number(state.attributes.get(ATTR_BRIGHTNESS))) is None:
        return texts["on"]
    return f"{texts['on']} · {round(brightness / 2.55)}%"


def _cover_text(state: State, texts: Mapping[str, str]) -> str:
    """Return for example "Open · 40%"."""
    value = texts.get(state.state, state.state)
    position = _number(state.attributes.get(_ATTR_CURRENT_POSITION))
    if state.state == CoverState.OPEN and position is not None:
        return f"{value} · {round(position)}%"
    return value


def _state_text(hass: HomeAssistant, state: State) -> str:
    """Return the state like Home Assistant shows it, for example "Wet"."""
    entry = er.async_get(hass).async_get(state.entity_id)
    return async_translate_state(
        hass,
        state.state,
        state.domain,
        entry.platform if entry else None,
        entry.translation_key if entry else None,
        state.attributes.get(ATTR_DEVICE_CLASS),
    )


def _sensor_text(hass: HomeAssistant, state: State) -> str:
    """Return for example "21.4 °C", or "18:30" for a moment today."""
    if state.attributes.get(ATTR_DEVICE_CLASS) in _MOMENTS and (
        moment := dt_util.parse_datetime(state.state)
    ):
        local = dt_util.as_local(moment)
        is_today = local.date() == dt_util.now().date()
        return local.strftime("%H:%M" if is_today else "%Y-%m-%d %H:%M")
    if unit := state.attributes.get(ATTR_UNIT_OF_MEASUREMENT):
        return f"{async_rounded_state(hass, state.entity_id, state)} {unit}"
    return _state_text(hass, state)


def _build_item(
    hass: HomeAssistant, device: PanelDevice, texts: Mapping[str, str]
) -> dict[str, Any]:
    """Return the device as the TV shows it."""
    state = hass.states.get(device.entity_id)
    kind = device_kind(device.entity_id, state)
    is_on = False
    level = "ok"

    if state is None or not is_available(state):
        value = texts["unavailable"]
        level = "warn" if kind is Kind.INFO else "ok"
    elif kind is Kind.CLIMATE:
        is_on = state.state != HVACMode.OFF
        value = _climate_text(state, texts)
    elif kind is Kind.COVER:
        is_on = state.state in (CoverState.OPEN, CoverState.OPENING)
        value = _cover_text(state, texts)
    elif kind is Kind.LIGHT:
        is_on = state.state == STATE_ON
        value = _light_text(state, texts)
    elif state.domain == Platform.SENSOR:
        value = _sensor_text(hass, state)
    elif state.domain == Platform.BINARY_SENSOR:
        value = _state_text(hass, state)
        if state.attributes.get(ATTR_DEVICE_CLASS) in _OPENINGS:
            level = "warn" if state.state == STATE_ON else "ok"
    else:
        is_on = state.state == STATE_ON
        value = texts["on" if state.state == STATE_ON else "off"]

    name = device.name or (state and state.name) or device.entity_id
    item: dict[str, Any] = {
        "id": device.id,
        "name": shorten(one_line(name), MAX_ITEM_NAME),
        "kind": kind.value,
        "on": is_on,
        "text": shorten(one_line(value), MAX_ITEM_TEXT),
        "level": level,
    }
    if device.icon != ICON_AUTO:
        item["icon"] = device.icon
    if buttons := shown_buttons(device, state):
        item["buttons"] = [
            {"id": button.id, "label": button.label, "confirm": button.confirm}
            for button in buttons
        ]
    return item


def _build_unavailable_item(
    device: PanelDevice, texts: Mapping[str, str]
) -> dict[str, Any]:
    """Return a device that can't be read. Nothing of its state is used."""
    kind = device_kind(device.entity_id, None)
    item = {
        "id": device.id,
        "name": shorten(one_line(device.name or device.entity_id), MAX_ITEM_NAME),
        "kind": kind.value,
        "on": False,
        "text": shorten(one_line(texts["unavailable"]), MAX_ITEM_TEXT),
        "level": "warn" if kind is Kind.INFO else "ok",
    }
    if device.icon != ICON_AUTO:
        item["icon"] = device.icon
    return item


class HomePanel:
    """Keeps the Home panel and the chips on the TV up to date."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: PsychoTvConfigEntry,
        coordinator: PsychoTvCoordinator,
        store: PsychoTvStore,
        sleep_timer: SleepTimer,
    ) -> None:
        """Set up the panel. Nothing is sent yet."""
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._store = store
        self._sleep_timer = sleep_timer
        self.devices = {
            device["id"]: PanelDevice.from_dict(device)
            for device in entry.options.get(CONF_DEVICES, [])
        }
        self._unreadable: set[str] = set()
        self._changed = False
        self._everything = False
        self._was_awake = False
        self._last_panel: dict[str, Any] | None = None
        self._sending = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None

    @callback
    def async_start(self) -> None:
        """Follow the devices, the TV and the sleep timer."""
        entry = self._entry
        entity_ids = [device.entity_id for device in self.devices.values()]
        followed = {
            *entity_ids,
            *(
                button.entity_id
                for device in self.devices.values()
                for button in device.buttons
            ),
        }
        if player := entry.options.get(CONF_MEDIA_PLAYER):
            followed.add(player)

        entry.async_on_unload(
            async_track_state_change_event(
                self._hass, entity_ids, self._async_device_changed
            )
        )
        entry.async_on_unload(
            async_track_entity_registry_updated_event(
                self._hass, followed, self._async_entity_renamed
            )
        )
        entry.async_on_unload(
            async_track_time_interval(
                self._hass, self._async_repeat, REPEAT_INTERVAL, name="psychotv panel"
            )
        )
        entry.async_on_unload(
            self._coordinator.async_add_listener(self._async_tv_changed)
        )
        entry.async_on_unload(self._sleep_timer.async_add_listener(self.async_schedule))
        self._async_remember_modes()
        self._async_tv_changed()

    @callback
    def async_schedule(self, *, everything: bool = False) -> None:
        """Send the panel soon. Everything: also when it is the same, and the chips."""
        self._changed = True
        self._everything |= everything
        if self._task is None or self._task.done():
            self._task = self._entry.async_create_background_task(
                self._hass, self._async_run(), "psychotv panel"
            )

    async def async_set_chip(self, chip_id: str, text: str, level: str) -> None:
        """Show, change or remove a chip. It stays until it is removed.

        Raises:
            TooManyChips: If the TV has no room for it.
            Refused: If the TV said no.
        """
        chips = self._store.chips
        if text := shorten(one_line(text), MAX_CHIP_TEXT):
            if chip_id not in chips and len(chips) >= MAX_CHIPS:
                raise TooManyChips
            chips[chip_id] = Chip(text=text, level=level)
            self._store.removed_chips.discard(chip_id)
        elif chips.pop(chip_id, None):
            self._store.removed_chips.add(chip_id)
        self._store.async_schedule_save()
        if not self._coordinator.awake:
            return
        try:
            async with self._sending:
                await self._async_send_chip(chip_id)
        except Refused:
            raise
        except PsychoTvError as err:
            _LOGGER.debug("The chip is sent when the TV is back: %s", err)

    @callback
    def _async_device_changed(self, _event: Event[EventStateChangedData]) -> None:
        """A chosen device changed."""
        self._async_remember_modes()
        self.async_schedule()

    @callback
    def _async_remember_modes(self) -> None:
        """Remember how climate devices are on, to turn them on like that again."""
        modes = self._store.modes
        for device in self.devices.values():
            if split_entity_id(device.entity_id)[0] != Platform.CLIMATE:
                continue
            state = self._hass.states.get(device.entity_id)
            if (
                state is not None
                and is_available(state)
                and state.state not in (HVACMode.OFF, modes.get(device.id))
            ):
                modes[device.id] = state.state
                self._store.async_schedule_save()

    @callback
    def _async_repeat(self, _now: datetime) -> None:
        """Send everything again, so nothing on the TV gets old."""
        self.async_schedule(everything=True)

    @callback
    def _async_tv_changed(self) -> None:
        """Send everything when the TV is back or its screen went on."""
        awake = self._coordinator.awake
        if awake and not self._was_awake:
            self.async_schedule(everything=True)
        self._was_awake = awake

    @callback
    def _async_entity_renamed(
        self, event: Event[er.EventEntityRegistryUpdatedData]
    ) -> None:
        """Follow a device, or what a button runs, that got another entity id."""
        data = event.data
        if data["action"] != "update" or "old_entity_id" not in data:
            return
        old, new = data["old_entity_id"], data["entity_id"]

        def _renamed(stored: dict[str, Any]) -> dict[str, Any]:
            return (
                {**stored, "entity_id": new} if stored["entity_id"] == old else stored
            )

        options = {**self._entry.options}
        options[CONF_DEVICES] = [
            {**_renamed(device), CONF_BUTTONS: [*map(_renamed, device[CONF_BUTTONS])]}
            if CONF_BUTTONS in device
            else _renamed(device)
            for device in options.get(CONF_DEVICES, [])
        ]
        if options.get(CONF_MEDIA_PLAYER) == old:
            options[CONF_MEDIA_PLAYER] = new
        self._hass.config_entries.async_update_entry(self._entry, options=options)
        self._hass.config_entries.async_schedule_reload(self._entry.entry_id)

    async def _async_run(self) -> None:
        """Send as long as there is something new."""
        while self._changed:
            await asyncio.sleep(_JOIN_SECONDS)
            self._changed = False
            everything, self._everything = self._everything, False
            if not self._coordinator.awake:
                # Everything is sent when it is back.
                continue
            try:
                async with self._sending:
                    await self._async_send_all(everything)
            except PsychoTvError as err:
                self._last_panel = None
                _LOGGER.debug("Could not send the panel: %s", err)

    async def _async_send_all(self, everything: bool) -> None:
        """Send the panel and the chips. What the TV refuses doesn't stop the rest.

        It is sent again with the next repeat, and the panel also with the next change.
        """
        try:
            await self._async_send_panel(everything)
        except Refused as err:
            self._last_panel = None
            _LOGGER.debug("The TV refused the panel: %s", err)
        if not everything:
            return
        # The removed ones first, they make room for the others.
        for chip_id in (*self._store.removed_chips, *self._store.chips):
            try:
                await self._async_send_chip(chip_id)
            except Refused as err:
                _LOGGER.debug("The TV refused a chip: %s", err)

    async def _async_send_panel(self, everything: bool) -> None:
        """Send the panel, unless the TV has it already."""
        texts = await async_get_texts(self._hass)
        await self._async_load_state_texts()
        ends_at = self._sleep_timer.ends_at
        panel = {
            "items": [self._item(device, texts) for device in self.devices.values()],
            "sleep": {"ends_at": int(ends_at.timestamp()) if ends_at else 0},
        }
        if panel == self._last_panel and not everything:
            return
        await self._coordinator.async_send(
            "POST", "/home", {**panel, "clock": int(time.time())}
        )
        self._last_panel = panel

    def _item(self, device: PanelDevice, texts: Mapping[str, str]) -> dict[str, Any]:
        """Return a device as the TV shows it, whatever its integration says of it."""
        try:
            item = _build_item(self._hass, device, texts)
            encode_body(item)
        except Exception as err:  # noqa: BLE001
            # Any integration can be behind a device. The others are still shown.
            if device.id not in self._unreadable:
                self._unreadable.add(device.id)
                _LOGGER.warning(
                    "The state of %s can't be shown on the TV: %s: %s",
                    device.entity_id,
                    type(err).__name__,
                    err,
                )
            return _build_unavailable_item(device, texts)
        self._unreadable.discard(device.id)
        return item

    async def _async_load_state_texts(self) -> None:
        """Load the texts for the states of sensors.

        Home Assistant loads them too, but after the language was changed the panel
        can be faster than that.
        """
        registry = er.async_get(self._hass)
        integrations: set[str] = set()
        for device in self.devices.values():
            domain = split_entity_id(device.entity_id)[0]
            if domain in (Platform.BINARY_SENSOR, Platform.SENSOR):
                integrations.add(domain)
                if entry := registry.async_get(device.entity_id):
                    integrations.add(entry.platform)
        await async_load_integrations(self._hass, integrations)

    async def _async_send_chip(self, chip_id: str) -> None:
        """Send one chip as it is now."""
        chip = self._store.chips.get(chip_id) or Chip(text="", level="ok")
        await self._coordinator.async_send("POST", "/status", {"id": chip_id, **chip})
        if chip_id not in self._store.chips and chip_id in self._store.removed_chips:
            self._store.removed_chips.remove(chip_id)
            self._store.async_schedule_save()

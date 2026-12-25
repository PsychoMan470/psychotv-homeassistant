"""What the TV asks Home Assistant to do."""

import asyncio
import logging
import math
from typing import Any

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ATTR_HVAC_MODES,
    ATTR_MAX_TEMP,
    ATTR_MIN_TEMP,
    DOMAIN as CLIMATE_DOMAIN,
    SERVICE_SET_HVAC_MODE,
    SERVICE_SET_TEMPERATURE,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.components.cover import DOMAIN as COVER_DOMAIN
from homeassistant.components.light import (
    ATTR_BRIGHTNESS_STEP_PCT,
    DOMAIN as LIGHT_DOMAIN,
)
from homeassistant.const import (
    ATTR_DEVICE_ID,
    ATTR_ENTITY_ID,
    ATTR_SUPPORTED_FEATURES,
    ATTR_TEMPERATURE,
    CONF_ID,
    SERVICE_CLOSE_COVER,
    SERVICE_OPEN_COVER,
    SERVICE_STOP_COVER,
    SERVICE_TOGGLE,
    SERVICE_TURN_ON,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, State, callback, split_entity_id
from homeassistant.helpers import device_registry as dr
from homeassistant.util.unit_conversion import TemperatureConverter

from .client import PsychoTvError
from .const import DOMAIN, EVENT_ACTION, MAX_ID, PRESS_SERVICES
from .coordinator import PsychoTvConfigEntry, PsychoTvCoordinator
from .helpers import async_get_texts
from .panel import (
    HomePanel,
    Kind,
    PanelButton,
    PanelDevice,
    can_press,
    device_kind,
    is_available,
    is_temperature_range,
    shown_buttons,
)
from .sleep_timer import SleepTimer
from .storage import PsychoTvStore

_LOGGER = logging.getLogger(__name__)

_COVER_SERVICES = {
    "close": SERVICE_CLOSE_COVER,
    "open": SERVICE_OPEN_COVER,
    "stop": SERVICE_STOP_COVER,
}
# For a climate device that has no target yet.
_DEFAULT_CELSIUS = 24
_MAX_WAITING = 20
# How long a target we set counts, when the device didn't report it yet.
_TARGET_SECONDS = 5
_TEST_CARD_SECONDS = 8
_TIMEOUT = 15


def _number(value: object) -> float | None:
    """Return a number the TV sent, if it is one."""
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not math.isfinite(value)
    ):
        return None
    return value


class CommandRunner:
    """Runs the commands of the TV, one after the other."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: PsychoTvConfigEntry,
        coordinator: PsychoTvCoordinator,
        panel: HomePanel,
        sleep_timer: SleepTimer,
        store: PsychoTvStore,
    ) -> None:
        """Set up the runner."""
        self._store = store
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._panel = panel
        self._sleep_timer = sleep_timer
        self._waiting: list[dict[str, Any]] = []
        self._targets: dict[str, tuple[float, float]] = {}
        self._task: asyncio.Task[None] | None = None

    @callback
    def async_handle(self, message: dict[str, Any]) -> None:
        """Do what the TV asks, as far as it is allowed. Returns before it is done."""
        match message.get("cmd"):
            case "toggle" | "temp" | "bright" | "cover" | "press":
                self._async_queue(message)
            case "sleep" if (minutes := _number(message.get("minutes"))) is not None:
                if minutes > 0:
                    self._sleep_timer.async_start(int(min(minutes, 1e6)))
                else:
                    self._sleep_timer.async_cancel()
            case "action" if self._async_fire_action(message.get("id")):
                pass
            case "test":
                self._entry.async_create_background_task(
                    self._hass, self._async_test(), "psychotv test"
                )
            case _:
                # "refresh", and everything that is not allowed.
                self._panel.async_schedule(everything=True)

    @callback
    def _async_queue(self, message: dict[str, Any]) -> None:
        """Run a command for a device after the ones before it."""
        if len(self._waiting) >= _MAX_WAITING:
            self._panel.async_schedule(everything=True)
            return
        self._waiting.append(message)
        if self._task is None or self._task.done():
            self._task = self._entry.async_create_background_task(
                self._hass, self._async_run(), "psychotv commands"
            )

    async def _async_run(self) -> None:
        """Run the commands that wait."""
        while self._waiting:
            message = self._waiting.pop(0)
            try:
                async with asyncio.timeout(_TIMEOUT):
                    done = await self._async_command(message)
            except Exception as err:  # noqa: BLE001
                # Any integration can be behind a device.
                _LOGGER.warning(
                    "The command %s from the TV failed: %s: %s",
                    message["cmd"],
                    type(err).__name__,
                    err,
                )
                done = False
            if not done:
                # The TV has to show how it really is.
                self._panel.async_schedule(everything=True)

    async def _async_command(self, message: dict[str, Any]) -> bool:
        """Run a command for a device. Returns False when it is not allowed."""
        device_id = message.get("id")
        if not isinstance(device_id, str):
            return False
        if (device := self._panel.devices.get(device_id)) is None:
            return False
        state = self._hass.states.get(device.entity_id)
        if state is None or not is_available(state):
            return False

        kind = device_kind(device.entity_id, state)
        match message["cmd"]:
            case "toggle" if (
                kind is Kind.CLIMATE
                and state.state == HVACMode.OFF
                and (mode := self._store.modes.get(device.id))
                in (state.attributes.get(ATTR_HVAC_MODES) or ())
            ):
                # On its own, Home Assistant can choose heating in summer.
                await self._async_call(
                    CLIMATE_DOMAIN,
                    SERVICE_SET_HVAC_MODE,
                    device,
                    {ATTR_HVAC_MODE: mode},
                )
                return True
            case "toggle" if kind is not Kind.INFO:
                await self._async_call(state.domain, SERVICE_TOGGLE, device)
                return True
            case "temp" if kind is Kind.CLIMATE:
                return await self._async_temperature(device, state, message)
            case "bright" if kind is Kind.LIGHT:
                if not (delta := _number(message.get("delta"))):
                    return False
                step = max(-100, min(100, round(delta)))
                await self._async_call(
                    LIGHT_DOMAIN,
                    SERVICE_TURN_ON,
                    device,
                    {ATTR_BRIGHTNESS_STEP_PCT: step},
                )
                return True
            case "cover" if kind is Kind.COVER:
                move = message.get("move")
                if not isinstance(move, str) or move not in _COVER_SERVICES:
                    return False
                await self._async_call(COVER_DOMAIN, _COVER_SERVICES[move], device)
                return True
            case "press":
                for button in shown_buttons(device, state):
                    if button.id == message.get("button"):
                        return await self._async_press(button)
        return False

    async def _async_press(self, button: PanelButton) -> bool:
        """Run what the user chose for a button."""
        if not can_press(self._hass.states.get(button.entity_id)):
            _LOGGER.warning(
                "A button on the TV did nothing: %s is unavailable or was removed",
                button.entity_id,
            )
            return False
        domain = split_entity_id(button.entity_id)[0]
        await self._hass.services.async_call(
            domain,
            PRESS_SERVICES[domain],
            {ATTR_ENTITY_ID: button.entity_id},
            blocking=True,
        )
        return True

    async def _async_temperature(
        self, device: PanelDevice, state: State, message: dict[str, Any]
    ) -> bool:
        """Make it warmer or colder, within what the device can do."""
        attributes = state.attributes
        if not (delta := _number(message.get("delta"))) or not (
            attributes.get(ATTR_SUPPORTED_FEATURES, 0)
            & ClimateEntityFeature.TARGET_TEMPERATURE
        ):
            return False
        if is_temperature_range(state):
            # One button can't say which of the two temperatures it means.
            return False
        now = self._hass.loop.time()
        target = _number(attributes.get(ATTR_TEMPERATURE))
        # Two quick presses are two degrees, also when the device is slow to report.
        if (last := self._targets.get(device.id)) and now - last[1] < _TARGET_SECONDS:
            target = last[0]
        if target is None:
            target = round(
                TemperatureConverter.convert(
                    _DEFAULT_CELSIUS,
                    UnitOfTemperature.CELSIUS,
                    self._hass.config.units.temperature_unit,
                )
            )
        lowest = _number(attributes.get(ATTR_MIN_TEMP))
        highest = _number(attributes.get(ATTR_MAX_TEMP))
        if lowest is None or highest is None:
            return False
        target = max(lowest, min(highest, target + delta))
        self._targets[device.id] = (target, now)
        try:
            await self._async_call(
                CLIMATE_DOMAIN,
                SERVICE_SET_TEMPERATURE,
                device,
                {ATTR_TEMPERATURE: target},
            )
        except BaseException:
            self._targets.pop(device.id, None)
            raise
        return True

    async def _async_call(
        self,
        domain: str,
        service: str,
        device: PanelDevice,
        data: dict[str, Any] | None = None,
    ) -> None:
        """Call an action of Home Assistant for one device."""
        await self._hass.services.async_call(
            domain,
            service,
            {ATTR_ENTITY_ID: device.entity_id, **(data or {})},
            blocking=True,
        )

    @callback
    def _async_fire_action(self, action_id: object) -> bool:
        """Tell automations that a button on a card was pressed."""
        if not isinstance(action_id, str) or not 0 < len(action_id) <= MAX_ID:
            return False
        device = dr.async_get(self._hass).async_get_device_by_identifier(
            (DOMAIN, self._coordinator.tv_id), self._entry.entry_id
        )
        self._hass.bus.async_fire(
            EVENT_ACTION,
            {CONF_ID: action_id, ATTR_DEVICE_ID: device.id if device else None},
        )
        return True

    async def _async_test(self) -> None:
        """Show on the TV that the connection works."""
        self._panel.async_schedule(everything=True)
        texts = await async_get_texts(self._hass)
        try:
            await self._coordinator.async_send(
                "POST",
                "/notify",
                {
                    "title": texts["test_title"],
                    "message": texts["test_message"],
                    "duration": _TEST_CARD_SECONDS,
                },
            )
        except PsychoTvError as err:
            _LOGGER.debug("Could not send the test card: %s", err)

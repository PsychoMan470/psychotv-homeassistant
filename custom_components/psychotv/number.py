"""The sleep timer of a Psycho TV."""

from typing import override

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import MAX_SLEEP_MINUTES
from .coordinator import PsychoTvConfigEntry
from .entity import SleepTimerEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PsychoTvConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the number."""
    runtime = entry.runtime_data
    async_add_entities(
        [SleepTimerMinutes(runtime.coordinator, "sleep_timer", runtime.sleep_timer)]
    )


class SleepTimerMinutes(SleepTimerEntity, NumberEntity):
    """Setting it starts the timer, 0 turns the timer off."""

    _attr_device_class = NumberDeviceClass.DURATION
    _attr_mode = NumberMode.BOX
    _attr_native_max_value = MAX_SLEEP_MINUTES
    _attr_native_min_value = 0
    _attr_native_step = 1
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES

    @property
    @override
    def native_value(self) -> int:
        """Return how long the running timer was set for."""
        return self._sleep_timer.minutes

    @override
    async def async_set_native_value(self, value: float) -> None:
        """Start the timer, or turn it off."""
        if value:
            self._sleep_timer.async_start(int(value))
        else:
            self._sleep_timer.async_cancel()

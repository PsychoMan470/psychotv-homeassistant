"""The end of the sleep timer of a Psycho TV."""

from datetime import datetime
from typing import override

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import PsychoTvConfigEntry
from .entity import SleepTimerEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PsychoTvConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the sensor."""
    runtime = entry.runtime_data
    async_add_entities(
        [SleepTimerEnd(runtime.coordinator, "sleep_timer_end", runtime.sleep_timer)]
    )


class SleepTimerEnd(SleepTimerEntity, SensorEntity):
    """When the TV goes off. Unknown when no timer runs."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP

    @property
    @override
    def native_value(self) -> datetime | None:
        """Return the end of the timer."""
        return self._sleep_timer.ends_at

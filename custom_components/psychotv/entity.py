"""Base entity of the Psycho TV integration."""

from typing import override

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import PsychoTvCoordinator
from .sleep_timer import SleepTimer


class PsychoTvEntity(CoordinatorEntity[PsychoTvCoordinator]):
    """An entity of a TV."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: PsychoTvCoordinator, key: str | None) -> None:
        """Set up the entity. The main entity has no key."""
        super().__init__(coordinator)
        tv_id = coordinator.tv_id
        self._attr_unique_id = f"{tv_id}_{key}" if key else tv_id
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, tv_id)},
            manufacturer="Psycho TV",
            model="Psycho TV launcher",
            name=coordinator.data.name,
            sw_version=coordinator.data.app_version,
        )

    @property
    @override
    def available(self) -> bool:
        """Return if the TV answers."""
        return self.coordinator.data.online


class SleepTimerEntity(PsychoTvEntity):
    """An entity about the sleep timer, which runs in Home Assistant."""

    def __init__(
        self, coordinator: PsychoTvCoordinator, key: str, sleep_timer: SleepTimer
    ) -> None:
        """Set up the entity."""
        super().__init__(coordinator, key)
        self._sleep_timer = sleep_timer

    @property
    @override
    def available(self) -> bool:
        """The timer is there, also when the TV is not."""
        return True

    @override
    async def async_added_to_hass(self) -> None:
        """Follow the timer."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self._sleep_timer.async_add_listener(self.async_write_ha_state)
        )

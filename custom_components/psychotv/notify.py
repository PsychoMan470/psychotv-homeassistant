"""Simple messages on a Psycho TV."""

from typing import Any, override

from homeassistant.components.notify import NotifyEntity, NotifyEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .cards import async_send_card
from .coordinator import PsychoTvConfigEntry
from .entity import PsychoTvEntity

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PsychoTvConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the notify entity."""
    async_add_entities([PsychoTvNotify(entry.runtime_data.coordinator, "card")])


class PsychoTvNotify(PsychoTvEntity, NotifyEntity):
    """Shows a card with a title and a message."""

    _attr_supported_features = NotifyEntityFeature.TITLE

    @override
    async def async_send_message(
        self, message: str, title: str | None = None, **kwargs: Any
    ) -> None:
        """Show the message on the TV."""
        await async_send_card(self.coordinator, title=title or "", message=message)

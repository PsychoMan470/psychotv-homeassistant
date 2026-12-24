"""Cards on the TV."""

import logging
from typing import Any

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .client import CannotConnect, PsychoTvError, Refused
from .const import DOMAIN, MAX_MESSAGE, MAX_TITLE
from .coordinator import PsychoTvCoordinator
from .helpers import shorten

_LOGGER = logging.getLogger(__name__)

DEFAULT_DURATION = 10


def translated_error(err: PsychoTvError, name: str) -> HomeAssistantError:
    """Return an error that says to the user what the TV said."""
    key = "not_paired"
    if isinstance(err, Refused):
        key = {
            "nothing playing": "nothing_playing",
            "overlay": "overlay",
        }.get(err.error, "refused")
    elif isinstance(err, CannotConnect):
        key = "cannot_connect"
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders={"name": name},
    )


async def async_send_card(
    coordinator: PsychoTvCoordinator,
    *,
    title: str,
    message: str,
    image: str | None = None,
    duration: int = DEFAULT_DURATION,
    speak: bool | str = False,
    actions: list[dict[str, str]] | None = None,
) -> None:
    """Show a card. Nothing happens when the TV is off.

    A TV that is off is not an error: an automation that also tells the TV has to go
    on with its other steps.
    """
    title, message = title.strip(), message.strip()
    if not title and not message:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="empty_card"
        )
    if coordinator.data.screen_on is False:
        _LOGGER.debug("No card, the TV is off")
        return
    body: dict[str, Any] = {
        "title": shorten(title, MAX_TITLE),
        "message": shorten(message, MAX_MESSAGE),
        "duration": duration,
    }
    if image:
        body["image"] = image
    if speak:
        body["speak"] = shorten(speak, MAX_MESSAGE) if isinstance(speak, str) else True
    if actions:
        body["actions"] = actions
    try:
        await coordinator.async_send("POST", "/notify", body)
    except CannotConnect as err:
        _LOGGER.debug("No card, the TV doesn't answer: %s", err)
    except PsychoTvError as err:
        raise translated_error(err, coordinator.data.name) from err

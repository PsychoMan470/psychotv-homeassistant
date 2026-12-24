"""Small helpers of the Psycho TV integration."""

from collections.abc import Mapping
import re

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.network import get_url
from homeassistant.helpers.translation import async_get_translations

from .const import DOMAIN

_RE_SPACES = re.compile(r"\s+")


def text_length(value: str) -> int:
    """Return the length as the TV counts it.

    The TV counts UTF-16 units, so an emoji can count for two.
    """
    return sum(2 if ord(char) > 0xFFFF else 1 for char in value)


def shorten(value: str, limit: int) -> str:
    """Cut a text to the length the TV accepts."""
    if text_length(value) <= limit:
        return value
    units = 1  # For the ellipsis.
    end = 0
    for char in value:
        units += text_length(char)
        if units > limit:
            break
        end += 1
    return f"{value[:end].rstrip()}…"


def one_line(value: str) -> str:
    """Return the text on one line, without double spaces."""
    return _RE_SPACES.sub(" ", value).strip()


@callback
def async_get_local_url(hass: HomeAssistant) -> str:
    """Return the address of Home Assistant on the home network, for the TV.

    Raises:
        NoURLAvailableError: If Home Assistant doesn't know it.
    """
    return get_url(
        hass,
        allow_external=False,
        allow_cloud=False,
        allow_ip=True,
        prefer_external=False,
    ).rstrip("/")


async def async_get_texts(hass: HomeAssistant) -> Mapping[str, str]:
    """Return the texts that are shown on the TV, in the language of Home Assistant."""
    prefix = f"component.{DOMAIN}.common."
    translations = await async_get_translations(
        hass, hass.config.language, "common", {DOMAIN}
    )
    return {key.removeprefix(prefix): value for key, value in translations.items()}

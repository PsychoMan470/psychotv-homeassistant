"""The actions of the Psycho TV integration."""

from collections.abc import Callable
from enum import StrEnum
import logging
from typing import Any
from urllib.parse import unquote

import probatio
from yarl import URL

from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.const import ATTR_DEVICE_ID, CONF_HOST, CONF_ID
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.helpers import config_validation as cv, service
from homeassistant.helpers.network import NoURLAvailableError

from .addresses import normal_host, web_host
from .cards import DEFAULT_DURATION, async_send_card, translated_error
from .client import PsychoTvError
from .const import DOMAIN, LEVELS, MAX_CARD_BUTTONS, MAX_CHIPS, MAX_ID, MAX_LABEL
from .coordinator import PsychoTvConfigEntry
from .helpers import async_get_local_url, text_length
from .panel import TooManyChips
from .pictures import async_add_picture

_LOGGER = logging.getLogger(__name__)

ATTR_ACTIONS = "actions"
ATTR_DURATION = "duration"
ATTR_IMAGE = "image"
ATTR_IMAGE_ENTITY = "image_entity"
ATTR_LABEL = "label"
ATTR_LEVEL = "level"
ATTR_MESSAGE = "message"
ATTR_SPEAK = "speak"
ATTR_SPEAK_TEXT = "speak_text"
ATTR_TEXT = "text"
ATTR_TITLE = "title"

_LOCAL_PATH = "/local/"
_MAX_ADDRESS = 2000


class PsychoTvService(StrEnum):
    """The names of the actions."""

    NOTIFY = "notify"
    STATUS = "status"


def _short_text(limit: int) -> Callable[[Any], str]:
    """Return a validator for a text that must not be empty or too long."""

    def _validate(value: Any) -> str:
        text = cv.string(value).strip()
        if not 1 <= text_length(text) <= limit:
            raise probatio.Invalid(f"must have 1 to {limit} characters")
        return text

    return _validate


_TARGET = {
    probatio.Required(ATTR_DEVICE_ID): probatio.All(
        probatio.EnsureList(), [cv.string], probatio.Length(min=1)
    )
}

NOTIFY_SCHEMA = probatio.Schema(
    {
        **_TARGET,
        probatio.Optional(ATTR_TITLE, default=""): cv.string,
        probatio.Optional(ATTR_MESSAGE, default=""): cv.string,
        probatio.Exclusive(ATTR_IMAGE, "picture"): cv.string,
        probatio.Exclusive(ATTR_IMAGE_ENTITY, "picture"): cv.entity_domain(
            ["camera", "image"]
        ),
        probatio.Optional(ATTR_DURATION, default=DEFAULT_DURATION): probatio.All(
            probatio.Coerce(int), probatio.Range(min=3, max=120)
        ),
        # A text is accepted too, as in the package file from before this integration.
        probatio.Optional(ATTR_SPEAK, default=False): probatio.Any(bool, cv.string),
        probatio.Optional(ATTR_SPEAK_TEXT, default=""): cv.string,
        probatio.Optional(ATTR_ACTIONS, default=list): probatio.All(
            probatio.EnsureList(),
            [
                {
                    probatio.Required(CONF_ID): _short_text(MAX_ID),
                    probatio.Required(ATTR_LABEL): _short_text(MAX_LABEL),
                }
            ],
            probatio.Length(max=MAX_CARD_BUTTONS),
        ),
    }
)

STATUS_SCHEMA = probatio.Schema(
    {
        **_TARGET,
        probatio.Required(CONF_ID): _short_text(MAX_ID),
        probatio.Optional(ATTR_TEXT, default=""): cv.string,
        probatio.Optional(ATTR_LEVEL, default="ok"): probatio.In(LEVELS),
    }
)


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the actions."""
    hass.services.async_register(
        DOMAIN, PsychoTvService.NOTIFY, _async_notify, schema=NOTIFY_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, PsychoTvService.STATUS, _async_status, schema=STATUS_SCHEMA
    )


@callback
def _async_get_entries(call: ServiceCall) -> list[PsychoTvConfigEntry]:
    """Return the entries of the TVs, all of them or an error."""
    entries: dict[str, PsychoTvConfigEntry] = {}
    for device_id in call.data[ATTR_DEVICE_ID]:
        _, entry = service.async_get_device_and_config_entry(
            call.hass, DOMAIN, device_id
        )
        entries[entry.entry_id] = entry
    return list(entries.values())


async def _async_notify(call: ServiceCall) -> None:
    """Show a card on one or more TVs."""
    entries = _async_get_entries(call)
    data = call.data
    # Nothing is asked of the camera when no TV can show the picture.
    wanted = [
        entry
        for entry in entries
        if entry.runtime_data.coordinator.data.screen_on is not False
    ]
    picture = await _async_get_picture(call, wanted) if wanted else None
    errors: list[HomeAssistantError] = []
    for entry in entries:
        try:
            await async_send_card(
                entry.runtime_data.coordinator,
                title=data[ATTR_TITLE],
                message=data[ATTR_MESSAGE],
                image=picture,
                duration=data[ATTR_DURATION],
                speak=data[ATTR_SPEAK_TEXT].strip() or data[ATTR_SPEAK],
                actions=data[ATTR_ACTIONS],
            )
        except HomeAssistantError as err:
            # One TV that says no doesn't keep the card from the others.
            errors.append(err)
    if errors:
        raise errors[0]


async def _async_status(call: ServiceCall) -> None:
    """Show, change or remove a chip on one or more TVs."""
    entries = _async_get_entries(call)
    data = call.data
    errors: list[HomeAssistantError] = []
    for entry in entries:
        name = entry.runtime_data.coordinator.data.name
        try:
            await entry.runtime_data.panel.async_set_chip(
                data[CONF_ID], data[ATTR_TEXT], data[ATTR_LEVEL]
            )
        except TooManyChips:
            errors.append(
                ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="too_many_chips",
                    translation_placeholders={"name": name, "limit": str(MAX_CHIPS)},
                )
            )
        except PsychoTvError as err:
            errors.append(translated_error(err, name))
    if errors:
        raise errors[0]


async def _async_get_picture(
    call: ServiceCall, entries: list[PsychoTvConfigEntry]
) -> str | None:
    """Return an address of the picture that the TVs can fetch by themselves."""
    if entity_id := call.data.get(ATTR_IMAGE_ENTITY):
        await _async_check_may_see(call, entity_id)
        base_url = _base_url(call.hass)
        try:
            return f"{base_url}{await async_add_picture(call.hass, entity_id)}"
        except HomeAssistantError as err:
            # "Someone is at the door" is worth showing, also without the picture.
            _LOGGER.warning("The card is shown without its picture: %s", err)
            return None

    address: str = call.data.get(ATTR_IMAGE, "").strip()
    if not address:
        return None
    if address.startswith(_LOCAL_PATH):
        usable = _stays_in_local(address)
        address = f"{_base_url(call.hass)}{address}"
    else:
        usable = True
    tv_hosts = {normal_host(entry.data[CONF_HOST]) for entry in entries}
    if not usable or not _is_usable_address(address, tv_hosts):
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="picture_address"
        )
    return address


def _stays_in_local(path: str) -> bool:
    """Check that a path doesn't leave "/local/" again, however it is written."""
    path = path.partition("?")[0].partition("#")[0]
    while (decoded := unquote(path)) != path:
        path = decoded
    return ".." not in path.replace("\\", "/").split("/")


def _is_usable_address(address: str, tv_hosts: set[str]) -> bool:
    """Check where the TV is sent to fetch a picture.

    Only web addresses, and not the TV itself. A name and a password in the address
    would go over the network for everyone to read.
    """
    if len(address) > _MAX_ADDRESS or (host := web_host(address)) is None:
        return False
    url = URL(address)
    return host not in tv_hosts and url.user is None and url.password is None


async def _async_check_may_see(call: ServiceCall, entity_id: str) -> None:
    """Check that the user who calls the action may see the camera."""
    if call.context.user_id is None:
        return
    user = await call.hass.auth.async_get_user(call.context.user_id)
    if user is None or not user.permissions.check_entity(entity_id, POLICY_READ):
        raise Unauthorized(
            context=call.context, entity_id=entity_id, permission=POLICY_READ
        )


def _base_url(hass: HomeAssistant) -> str:
    """Return the address of Home Assistant for the TV."""
    try:
        return async_get_local_url(hass)
    except NoURLAvailableError as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="no_url"
        ) from err

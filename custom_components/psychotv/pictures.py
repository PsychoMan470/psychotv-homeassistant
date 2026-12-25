"""Pictures of cameras and images for a card on the TV.

The TV fetches the picture of a card without a signature. An address with the token
of a camera would show the camera live to everyone who reads it on the network. So a
card gets one snapshot instead, at a random address that works for a few minutes and
only on the home network.
"""

from dataclasses import dataclass
from http import HTTPStatus
from ipaddress import ip_address
import secrets

from aiohttp import web

from homeassistant.components import camera, image
from homeassistant.components.http import HomeAssistantView
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback, split_entity_id
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.http import KEY_HASS
from homeassistant.helpers.network import is_cloud_connection
from homeassistant.util import network as network_util
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN, MAX_PICTURE_BYTES

_KEEP_SECONDS = 300
_MAX_PICTURES = 10
_TYPES = {"image/gif", "image/jpeg", "image/png", "image/webp"}
# Not a real type, but some cameras use it.
_WRONG_JPEG = "image/jpg"


@dataclass(frozen=True, slots=True)
class _Picture:
    """A picture that waits for the TV."""

    content: bytes
    content_type: str
    expires_at: float


_PICTURES: HassKey[dict[str, _Picture]] = HassKey(f"{DOMAIN}_pictures")


def picture_type(value: str | None) -> str | None:
    """Return the type of a picture that can be shown, or None for anything else."""
    content_type = (value or "").partition(";")[0].strip().lower()
    if content_type == _WRONG_JPEG:
        return "image/jpeg"
    return content_type if content_type in _TYPES else None


@callback
def async_setup_pictures(hass: HomeAssistant) -> None:
    """Let the TV fetch the pictures."""
    hass.data[_PICTURES] = {}
    hass.http.register_view(PictureView)


async def async_add_picture(hass: HomeAssistant, entity_id: str) -> str:
    """Take the picture of a camera or an image, and return its path."""
    if split_entity_id(entity_id)[0] == Platform.CAMERA:
        snapshot = await camera.async_get_image(hass, entity_id)
        content, content_type = snapshot.content, snapshot.content_type
    else:
        try:
            picture = await image.async_get_image(hass, entity_id)
        except KeyError as err:
            # Home Assistant has no image entities at all.
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="picture_not_usable",
                translation_placeholders={"entity": entity_id},
            ) from err
        content, content_type = picture.content, picture.content_type
    usable_type = picture_type(content_type)
    if usable_type is None or len(content) > MAX_PICTURE_BYTES:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="picture_not_usable",
            translation_placeholders={"entity": entity_id},
        )

    pictures = hass.data[_PICTURES]
    now = hass.loop.time()
    for token in [token for token, known in pictures.items() if known.expires_at < now]:
        del pictures[token]
    while len(pictures) >= _MAX_PICTURES:
        del pictures[next(iter(pictures))]
    token = secrets.token_urlsafe(32)
    pictures[token] = _Picture(content, usable_type, now + _KEEP_SECONDS)
    return PictureView.url.format(token=token)


class PictureView(HomeAssistantView):
    """Gives a picture to whoever knows its address, on the home network."""

    url = "/api/psychotv/picture/{token}"
    name = "api:psychotv:picture"
    requires_auth = False

    async def get(self, request: web.Request, token: str) -> web.Response:
        """Return the picture."""
        hass = request.app[KEY_HASS]
        picture = hass.data[_PICTURES].get(token)
        if (
            picture is None
            or picture.expires_at < hass.loop.time()
            or not _is_local(hass, request)
        ):
            return web.Response(status=HTTPStatus.NOT_FOUND)
        return web.Response(
            body=picture.content,
            content_type=picture.content_type,
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )


def _is_local(hass: HomeAssistant, request: web.Request) -> bool:
    """Tell if the request comes from the home network."""
    if is_cloud_connection(hass) or request.remote is None:
        return False
    try:
        return network_util.is_local(ip_address(request.remote))
    except ValueError:
        return False

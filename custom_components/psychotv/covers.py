"""Covers that an app on the TV names by their address.

Any app can choose this address, and what comes back is served from the address of Home
Assistant. So only pictures are taken, and Home Assistant never asks itself. A media
server on the same machine is fine: everyone on the network can reach that anyway.
"""

import asyncio
from http import HTTPStatus
import logging

import aiohttp
from yarl import URL

from homeassistant.components import network
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import (
    HomeAssistantTCPConnector,
    async_get_clientsession,
)

from .addresses import is_usable_host, normal_host, parse_ip, web_host
from .const import MAX_PICTURE_BYTES
from .pictures import picture_type

_LOGGER = logging.getLogger(__name__)

_MAX_REDIRECTS = 3
_REDIRECTS = {
    HTTPStatus.MOVED_PERMANENTLY,
    HTTPStatus.FOUND,
    HTTPStatus.SEE_OTHER,
    HTTPStatus.TEMPORARY_REDIRECT,
    HTTPStatus.PERMANENT_REDIRECT,
}
_TIMEOUT = 10
# Looking up our own name must not take the time for the cover.
_OWN_NAME_TIMEOUT = 1


class _NoCover(Exception):
    """There is no cover that can be used."""


def is_usable_cover(hass: HomeAssistant, address: str | URL, own_url: str) -> bool:
    """Tell if the address may be asked, as far as can be seen from the address."""
    host = web_host(address)
    return (
        host is not None
        and _can_have_covers(host)
        and not (
            host == normal_host(URL(own_url).host or "")
            and _is_own_port(hass, URL(address), own_url)
        )
    )


def _can_have_covers(host: str) -> bool:
    """Tell if covers may come from a host at all, whatever the port."""
    ip = parse_ip(host)
    return is_usable_host(host) and not (ip is not None and ip.is_link_local)


def _is_own_port(hass: HomeAssistant, url: URL, own_url: str) -> bool:
    """Tell if Home Assistant answers at the port of the address.

    The two differ when something passes the requests on, like Docker or a proxy.
    """
    return url.port in (hass.http.server_port, URL(own_url).port)


async def async_fetch_cover(
    hass: HomeAssistant, address: str, own_url: str
) -> tuple[bytes, str] | None:
    """Return the picture at the address and its type."""
    try:
        async with asyncio.timeout(_TIMEOUT):
            return await _async_fetch(hass, URL(address), own_url)
    except (_NoCover, aiohttp.ClientError, OSError, ValueError) as err:
        # The address can hold a token, so it is not logged.
        _LOGGER.debug("No cover: %s: %s", type(err).__name__, _reason(err))
        return None


def _reason(err: Exception) -> str:
    """Return what may be logged about an error."""
    return str(err) if isinstance(err, _NoCover) else ""


async def _async_fetch(
    hass: HomeAssistant, url: URL, own_url: str
) -> tuple[bytes, str]:
    """Follow the address to a picture and read it."""
    session = async_get_clientsession(hass)
    own_ips = await _async_own_ips(hass, session, own_url)
    for _ in range(_MAX_REDIRECTS + 1):
        if not is_usable_cover(hass, url, own_url):
            raise _NoCover("The address is not allowed")
        is_own_port = _is_own_port(hass, url, own_url)
        for host in await _async_look_up(session, normal_host(url.host or "")):
            if not _can_have_covers(host) or (is_own_port and host in own_ips):
                raise _NoCover("The address leads to Home Assistant")

        async with session.get(url, allow_redirects=False) as response:
            if response.status in _REDIRECTS:
                url = url.join(URL(response.headers.get(aiohttp.hdrs.LOCATION, "")))
                continue
            if response.status != HTTPStatus.OK:
                raise _NoCover(f"Answer {response.status}")
            content_type = picture_type(response.headers.get(aiohttp.hdrs.CONTENT_TYPE))
            if content_type is None:
                raise _NoCover("Not a picture")
            content = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                content += chunk
                if len(content) > MAX_PICTURE_BYTES:
                    raise _NoCover("The picture is too large")
            return bytes(content), content_type
    raise _NoCover("Too many redirects")


async def _async_look_up(session: aiohttp.ClientSession, host: str) -> set[str]:
    """Return the IP addresses of a host, the way the session looks them up."""
    if parse_ip(host) is not None or not isinstance(
        connector := session.connector, HomeAssistantTCPConnector
    ):
        return {host}
    return {
        normal_host(result["host"])
        for result in await connector.async_resolve_host(host)
    }


async def _async_own_ips(
    hass: HomeAssistant, session: aiohttp.ClientSession, own_url: str
) -> set[str]:
    """Return the IP addresses of Home Assistant's machine."""
    ips = {
        normal_host(address["address"])
        for adapter in await network.async_get_adapters(hass)
        for address in (*adapter["ipv4"], *adapter["ipv6"])
    }
    try:
        async with asyncio.timeout(_OWN_NAME_TIMEOUT):
            ips |= await _async_look_up(session, normal_host(URL(own_url).host or ""))
    except OSError, aiohttp.ClientError:
        # The name works for the TV only. The adapters are known anyway.
        _LOGGER.debug("The name of Home Assistant was not found")
    return ips

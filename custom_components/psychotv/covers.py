"""Covers that an app on the TV names by their address.

Any app can choose this address, and what comes back is served from the address of Home
Assistant. So only pictures are taken, and Home Assistant never asks itself. A media
server on the same machine is fine: everyone on the network can reach that anyway.
"""

import asyncio
from collections.abc import Callable
from http import HTTPStatus
import logging
import socket
from typing import TYPE_CHECKING, override

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult
from yarl import URL

from homeassistant.components import network
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import (
    MAXIMUM_HEADER_SIZE,
    SERVER_SOFTWARE,
    HomeAssistantTCPConnector,
    async_get_clientsession,
)
from homeassistant.util import ssl as ssl_util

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
            and _is_own_port(hass, URL(address).port, own_url)
        )
    )


def _can_have_covers(host: str) -> bool:
    """Tell if covers may come from a host at all, whatever the port."""
    ip = parse_ip(host)
    return is_usable_host(host) and not (ip is not None and ip.is_link_local)


def _is_own_port(hass: HomeAssistant, port: int | None, own_url: str) -> bool:
    """Tell if Home Assistant answers at this port.

    The two differ when something passes the requests on, like Docker or a proxy.
    """
    return port in (hass.http.server_port, URL(own_url).port)


async def async_fetch_cover(
    hass: HomeAssistant, address: str, own_url: str
) -> tuple[bytes, str] | None:
    """Return the picture at the address and its type."""
    try:
        async with asyncio.timeout(_TIMEOUT):
            return await _async_fetch(hass, URL(address), own_url)
    except (_NoCover, aiohttp.ClientError, OSError, ValueError) as err:
        # The address can hold a token, so it is not logged.
        reason = str(err) if isinstance(err, _NoCover) else ""
        _LOGGER.debug("No cover: %s: %s", type(err).__name__, reason)
        return None


class _CheckedResolver(AbstractResolver):
    """Looks up names, and refuses the ones that lead to Home Assistant.

    The connection uses what this returns. Looking up a name to check it, and again to
    connect, could give two answers.
    """

    def __init__(
        self,
        connector: HomeAssistantTCPConnector,
        is_refused: Callable[[str, int | None], bool],
    ) -> None:
        """Set up the resolver.

        Args:
            connector: The one of Home Assistant, it knows how to look up names.
            is_refused: Tells if an IP address and port must not be asked.
        """
        self._connector = connector
        self._is_refused = is_refused

    @override
    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        """Return the addresses of a name, with the port they are for."""
        results = await self._connector.async_resolve_host(host)
        # Names that end in ".local" often have such an address too. It isn't used.
        results = [
            result
            for result in results
            if (ip := parse_ip(result["host"])) is None or not ip.is_link_local
        ]
        if not results or any(
            self._is_refused(result["host"], port) for result in results
        ):
            raise OSError("The name leads to Home Assistant, or nowhere")
        return [{**result, "port": port} for result in results]

    @override
    async def close(self) -> None:
        """Nothing to close, the connector stays."""


async def _async_fetch(
    hass: HomeAssistant, url: URL, own_url: str
) -> tuple[bytes, str]:
    """Follow the address to a picture and read it."""
    shared = async_get_clientsession(hass).connector
    if TYPE_CHECKING:
        assert isinstance(shared, HomeAssistantTCPConnector)
    own_ips = await _async_own_ips(hass, shared, own_url)

    def _is_refused(ip: str, port: int | None) -> bool:
        host = normal_host(ip)
        return not _can_have_covers(host) or (
            host in own_ips and _is_own_port(hass, port, own_url)
        )

    async with aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(
            resolver=_CheckedResolver(shared, _is_refused),
            ssl=ssl_util.get_default_context(),
        ),
        cookie_jar=aiohttp.DummyCookieJar(),
        headers={aiohttp.hdrs.USER_AGENT: SERVER_SOFTWARE},
        # Like every session of Home Assistant. Some servers send very long headers.
        max_line_size=MAXIMUM_HEADER_SIZE,
        max_field_size=MAXIMUM_HEADER_SIZE,
    ) as session:
        for _ in range(_MAX_REDIRECTS + 1):
            host = normal_host(url.host or "")
            # Only names go through the resolver.
            if not is_usable_cover(hass, url, own_url) or (
                parse_ip(host) is not None and _is_refused(host, url.port)
            ):
                raise _NoCover("The address is not allowed")
            async with session.get(url, allow_redirects=False) as response:
                if response.status not in _REDIRECTS:
                    return await _async_read(response)
                url = url.join(URL(response.headers.get(aiohttp.hdrs.LOCATION, "")))
    raise _NoCover("Too many redirects")


async def _async_read(response: aiohttp.ClientResponse) -> tuple[bytes, str]:
    """Read the picture, up to the limit."""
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


async def _async_own_ips(
    hass: HomeAssistant, connector: HomeAssistantTCPConnector, own_url: str
) -> set[str]:
    """Return the IP addresses of Home Assistant's machine."""
    ips = {
        normal_host(address["address"])
        for adapter in await network.async_get_adapters(hass)
        for address in (*adapter["ipv4"], *adapter["ipv6"])
    }
    try:
        async with asyncio.timeout(_OWN_NAME_TIMEOUT):
            results = await connector.async_resolve_host(URL(own_url).host or "")
    except OSError, aiohttp.ClientError:
        # The name works for the TV only. The adapters are known anyway.
        _LOGGER.debug("The name of Home Assistant was not found")
        return ips
    return ips | {normal_host(result["host"]) for result in results}

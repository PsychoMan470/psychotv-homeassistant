"""Fixtures for the Psycho TV tests."""

from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
import socket
from typing import Any
from unittest.mock import patch

import aiohappyeyeballs
from aiohttp.test_utils import TestClient
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.psychotv.const import DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from .simulated_tv import SimulatedTv

HA_URL = "http://192.0.2.10:8123"
WEBHOOK_ID = "ab" * 32

type Settle = Callable[[], Awaitable[None]]
type SetUp = Callable[..., Awaitable[MockConfigEntry]]


@pytest.fixture
def hass_config_dir(hass_tmp_config_dir: str) -> str:
    """Use a temporary configuration folder."""
    return hass_tmp_config_dir


@pytest.fixture(autouse=True)
def no_waiting() -> Generator[None]:
    """Send the panel at once."""
    with patch("custom_components.psychotv.panel._JOIN_SECONDS", 0):
        yield


@pytest.fixture
async def tv(hass: HomeAssistant, socket_enabled: None) -> AsyncGenerator[SimulatedTv]:
    """Return a TV that is on and not paired."""
    await hass.config.async_update(internal_url=HA_URL, location_name="Test home")
    simulated = SimulatedTv()
    await simulated.start()
    with patch("custom_components.psychotv.const.PORT", simulated.port):
        yield simulated
        await simulated.stop()


@pytest.fixture
def routes() -> Generator[dict[str, int | None]]:
    """Return which example addresses lead to a server on this machine.

    The value is its port, None keeps the port that was asked for. All other addresses
    don't answer, and don't take time.
    """
    known: dict[str, int | None] = {}
    connect = aiohappyeyeballs.start_connection

    async def _connect(addr_infos: Any, **options: Any) -> Any:
        host, port = addr_infos[0][4][:2]
        if host != "127.0.0.1":
            if host not in known:
                raise OSError("No route")
            port = known[host] or port
        family = socket.AF_INET
        where = (family, socket.SOCK_STREAM, 0, "", ("127.0.0.1", port))
        return await connect([where], **options)

    with patch("aiohttp.connector.aiohappyeyeballs.start_connection", _connect):
        yield known


@pytest.fixture
def settle(hass: HomeAssistant) -> Settle:
    """Return a function that waits until nothing happens any more."""

    async def _settle() -> None:
        await hass.async_block_till_done(wait_background_tasks=True)

    return _settle


@pytest.fixture
def paired_entry(tv: SimulatedTv) -> MockConfigEntry:
    """Return the entry of a TV that is paired already."""
    tv.key_ha, tv.key_tv = b"\x11" * 32, b"\x22" * 32
    tv.webhook_id, tv.ha_url, tv.ha_name = WEBHOOK_ID, HA_URL, "Test home"
    return MockConfigEntry(
        domain=DOMAIN,
        title=tv.name,
        unique_id=tv.tv_id,
        data={
            "host": "127.0.0.1",
            "key_ha": tv.key_ha.hex(),
            "key_tv": tv.key_tv.hex(),
            "webhook_id": WEBHOOK_ID,
            "ha_name": "Test home",
            "ha_url": HA_URL,
        },
    )


@pytest.fixture
def set_up(hass: HomeAssistant, paired_entry: MockConfigEntry, settle: Settle) -> SetUp:
    """Return a function that sets up the paired TV with some devices."""

    async def _set_up(
        *devices: tuple[str, str] | dict[str, str], **options: Any
    ) -> MockConfigEntry:
        assert await async_setup_component(hass, "homeassistant", {})
        assert await async_setup_component(hass, "http", {})
        assert await async_setup_component(hass, "binary_sensor", {})
        paired_entry.add_to_hass(hass)
        hass.config_entries.async_update_entry(
            paired_entry,
            options={
                "devices": [
                    device
                    if isinstance(device, dict)
                    else {"id": device[0], "entity_id": device[1]}
                    for device in devices
                ],
                **options,
            },
        )
        assert await hass.config_entries.async_setup(paired_entry.entry_id)
        await settle()
        return paired_entry

    return _set_up


@pytest.fixture
async def web(
    hass: HomeAssistant, hass_client_no_auth: ClientSessionGenerator
) -> TestClient:
    """Return a client without a login, like the TV is."""
    assert await async_setup_component(hass, "http", {})
    return await hass_client_no_auth()

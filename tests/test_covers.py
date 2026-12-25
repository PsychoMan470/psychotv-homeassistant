"""Covers that an app on the TV names by their address."""

import asyncio
from collections.abc import AsyncGenerator, Callable, Generator
import gzip
from typing import Any
from unittest.mock import patch

import aiohttp
from aiohttp import web as aiohttp_web
import pytest

from homeassistant.components import network
from homeassistant.core import HomeAssistant

from .conftest import HA_URL, SetUp
from .simulated_tv import JPEG, SimulatedTv

PLAYER = "media_player.living_room_tv"
# A media server on the home network, and another one.
SERVER = "192.0.2.30"
OTHER = "192.0.2.31"

type Handler = Callable[[aiohttp_web.Request], Any]
type GetCover = Callable[[str], Any]


class MediaServer:
    """A web server that answers what a test wants, and counts."""

    def __init__(self) -> None:
        """Answer with a picture."""
        self.requests: list[str] = []
        self.handler: Handler = lambda _request: aiohttp_web.Response(
            body=JPEG, content_type="image/jpeg"
        )

    async def handle(self, request: aiohttp_web.Request) -> Any:
        """Answer."""
        self.requests.append(f"{request.host}{request.path_qs}")
        response = self.handler(request)
        return await response if asyncio.iscoroutine(response) else response


@pytest.fixture
async def server(
    routes: dict[str, int | None], socket_enabled: None
) -> AsyncGenerator[MediaServer]:
    """Return the media server."""
    media_server = MediaServer()
    app = aiohttp_web.Application()
    app.router.add_get("/{path:.*}", media_server.handle)
    runner = aiohttp_web.AppRunner(app)
    await runner.setup()
    await aiohttp_web.TCPSite(runner, "127.0.0.1", 0).start()
    # It would answer everywhere. That is how a test sees that it wasn't asked.
    port = runner.addresses[0][1]
    for host in (
        SERVER,
        OTHER,
        "10.10.10.10",
        "169.254.1.1",
        "192.0.2.10",
        "::1",
        "::ffff:192.0.2.10",
    ):
        routes[host] = port
    yield media_server
    await runner.cleanup()


@pytest.fixture
def names() -> Generator[dict[str, list[str]]]:
    """Return the names on the network and where they lead."""
    known: dict[str, list[str]] = {}

    async def _resolve(
        _self: Any, host: str, port: int = 0, family: int = 0
    ) -> list[dict[str, Any]]:
        if host not in known:
            raise OSError("Unknown name")
        return [
            {
                "hostname": host,
                "host": address,
                "port": port,
                "family": family,
                "proto": 0,
                "flags": 0,
            }
            for address in known[host]
        ]

    with patch("aiohttp.resolver.AsyncResolver.resolve", _resolve):
        yield known


@pytest.fixture
async def get_cover(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, web: Any, hass_client: Any
) -> GetCover:
    """Return a function that shows a cover like a browser does."""
    await set_up()
    client = await hass_client()

    async def _get_cover(address: str) -> tuple[int, str, bytes]:
        await tv.play(web, "playing", title="A", image=address)
        state = hass.states.get(PLAYER)
        assert state
        picture = state.attributes["entity_picture"]
        assert picture.startswith("/api/media_player_proxy/")
        response = await client.get(picture)
        return (
            response.status,
            response.headers.get("Content-Type", ""),
            (await response.read()),
        )

    return _get_cover


@pytest.mark.parametrize(
    ("sent", "content_type"),
    [
        ("image/jpeg", "image/jpeg"),
        ("IMAGE/JPG; charset=binary", "image/jpeg"),
        ("image/png", "image/png"),
        ("image/webp", "image/webp"),
        ("image/gif", "image/gif"),
    ],
)
async def test_server_at_home(
    server: MediaServer, get_cover: GetCover, sent: str, content_type: str
) -> None:
    """A media server on the home network works, and is asked once for a cover."""
    server.handler = lambda _request: aiohttp_web.Response(
        body=JPEG, headers={"Content-Type": sent}
    )
    for _ in range(2):
        answer = await get_cover(f"http://{SERVER}:8096/Items/1/Images?tag=a")
        assert answer == (200, content_type, JPEG)
    assert server.requests == [f"{SERVER}:8096/Items/1/Images?tag=a"]


async def test_server_with_a_name(
    server: MediaServer, get_cover: GetCover, names: dict[str, list[str]]
) -> None:
    """A name works too."""
    names["media.example"] = [SERVER]
    assert (await get_cover("http://media.example/a.jpg"))[0] == 200


@pytest.mark.parametrize(
    "content_type",
    [
        "text/html",
        "image/svg+xml",
        "text/html; image/jpeg",
        "",
        "image/jpeg, text/html",
    ],
)
async def test_only_pictures(
    server: MediaServer, get_cover: GetCover, content_type: str
) -> None:
    """A page must not come from the address of Home Assistant."""
    server.handler = lambda _request: aiohttp_web.Response(
        body=b"<script>", headers={"Content-Type": content_type}
    )
    status, _, content = await get_cover(f"http://{SERVER}/a.jpg")
    assert (status, content) == (404, b"")


async def test_errors(server: MediaServer, get_cover: GetCover) -> None:
    """An error is not shown, and the next time it is tried again."""
    good = server.handler
    server.handler = lambda _request: aiohttp_web.Response(
        status=500, body=JPEG, content_type="image/jpeg"
    )
    assert (await get_cover(f"http://{SERVER}/a.jpg"))[0] == 404
    server.handler = good
    assert (await get_cover(f"http://{SERVER}/a.jpg"))[0] == 200
    assert (await get_cover("http://192.0.2.99/a.jpg"))[0] == 404


@pytest.mark.parametrize("compressed", [False, True])
async def test_endless_picture(
    server: MediaServer, get_cover: GetCover, compressed: bool
) -> None:
    """Reading stops at the limit."""
    sent = 0

    async def _endless(request: aiohttp_web.Request) -> aiohttp_web.StreamResponse:
        nonlocal sent
        response = aiohttp_web.StreamResponse(headers={"Content-Type": "image/png"})
        chunk = b"x" * 1024 * 1024
        if compressed:
            response.headers["Content-Encoding"] = "gzip"
            chunk = gzip.compress(chunk)
        await response.prepare(request)
        for _ in range(100):
            await response.write(chunk)
            sent += 1
            await asyncio.sleep(0)
        return response

    server.handler = _endless
    with patch("custom_components.psychotv.covers.MAX_PICTURE_BYTES", 2_000_000):
        assert (await get_cover(f"http://{SERVER}/a.png"))[0] == 404
    assert compressed or sent < 50


@pytest.mark.parametrize(("count", "status"), [(3, 200), (4, 404)])
async def test_redirects(
    server: MediaServer, get_cover: GetCover, count: int, status: int
) -> None:
    """Three are followed, also to another server or with a short address."""
    good = server.handler

    def _redirect(request: aiohttp_web.Request) -> aiohttp_web.Response:
        step = int(request.path[1:])
        if step == count:
            return good(request)
        base = f"http://{OTHER}" if step == 0 else ""
        return aiohttp_web.Response(
            status=302, headers={"Location": f"{base}/{step + 1}"}
        )

    server.handler = _redirect
    assert (await get_cover(f"http://{SERVER}/0"))[0] == status
    assert server.requests == [
        f"{SERVER}/0",
        f"{OTHER}/1",
        f"{OTHER}/2",
        f"{OTHER}/3",
    ]


@pytest.mark.parametrize(
    "location",
    [
        f"{HA_URL}/api/",
        "http://[::ffff:192.0.2.10]:8123/",
        "http://10.10.10.10:8123/",
        "http://127.0.0.1/",
        "http://[::1]/",
        "http://169.254.1.1/",
        "http://127.1/",
        "http://own.example:8123/",
        "http://127.0.0.1:8096/",
        "http://169.254.1.1:8096/",
        "http://unknown.example/",
        "file:///etc/passwd",
        "http://[bad",
        "",
    ],
)
async def test_redirects_that_are_refused(
    server: MediaServer,
    get_cover: GetCover,
    names: dict[str, list[str]],
    location: str,
) -> None:
    """Each address is checked like the first."""
    names["own.example"] = [OTHER, "192.0.2.10"]
    good = server.handler
    server.handler = lambda request: (
        aiohttp_web.Response(status=302, headers={"Location": location})
        if request.path == "/start"
        else good(request)
    )
    assert (await get_cover(f"http://{SERVER}/start"))[0] == 404
    assert server.requests == [f"{SERVER}/start"] or location == ""


@pytest.mark.parametrize(
    "address",
    [
        "192.0.2.10",
        "::ffff:192.0.2.10",
        "10.10.10.10",
        "127.0.0.1",
        "::1",
        "0.0.0.0",
        "224.0.0.1",
    ],
)
async def test_names_that_lead_to_home_assistant(
    hass: HomeAssistant,
    server: MediaServer,
    get_cover: GetCover,
    names: dict[str, list[str]],
    address: str,
) -> None:
    """A name can lead to Home Assistant's own machine too."""
    adapters = await network.async_get_adapters(hass)
    assert adapters[0]["ipv4"][0]["address"] == "10.10.10.10"
    names["cover.example"] = [SERVER, address]
    assert (await get_cover("http://cover.example:8123/a.jpg"))[0] == 404
    assert server.requests == []


@pytest.mark.parametrize(
    "address", ["127.0.0.1", "::1", "0.0.0.0", "::ffff:127.0.0.1", "224.0.0.1"]
)
async def test_names_that_are_refused_on_every_port(
    server: MediaServer, get_cover: GetCover, names: dict[str, list[str]], address: str
) -> None:
    """What only this machine can reach stays out of reach."""
    names["cover.example"] = [SERVER, address]
    assert (await get_cover("http://cover.example:8096/a.jpg"))[0] == 404
    assert server.requests == []


@pytest.mark.parametrize(
    "host",
    ["192.0.2.10", "[::ffff:192.0.2.10]", "10.10.10.10", "own.example", "ha.example"],
)
@pytest.mark.parametrize("redirected", [False, True])
@pytest.mark.parametrize(
    ("told", "port", "status"),
    [
        # A media server next to Home Assistant.
        ("http://ha.example:8123", ":8096", 200),
        ("http://ha.example:8123", "", 200),
        # Home Assistant itself.
        ("http://ha.example:8123", ":8123", 404),
        # Something passes the requests on to Home Assistant.
        ("http://ha.example:9000", ":9000", 404),
        ("http://ha.example:9000", ":8123", 404),
        ("http://ha.example", "", 404),
        ("http://ha.example", ":80", 404),
        ("https://ha.example", ":443", 404),
        ("http://ha.example", ":8096", 200),
    ],
)
async def test_same_machine_as_home_assistant(
    hass: HomeAssistant,
    server: MediaServer,
    get_cover: GetCover,
    names: dict[str, list[str]],
    host: str,
    redirected: bool,
    told: str,
    port: str,
    status: int,
) -> None:
    """Only the ports where Home Assistant itself answers are refused."""
    names["own.example"] = names["ha.example"] = ["192.0.2.10"]
    (entry,) = hass.config_entries.async_entries("psychotv")
    hass.config_entries.async_update_entry(entry, data={**entry.data, "ha_url": told})
    address = f"http://{host}{port}/a.jpg"
    good = server.handler
    server.handler = lambda request: (
        aiohttp_web.Response(status=302, headers={"Location": address})
        if request.path == "/start"
        else good(request)
    )
    asked = f"http://{SERVER}/start" if redirected else address
    if status == 404 and not redirected and host == "ha.example":
        # Seen from the address already.
        with pytest.raises(KeyError, match="entity_picture"):
            await get_cover(asked)
    else:
        assert (await get_cover(asked))[0] == status
    assert len(server.requests) == redirected + (status == 200)


@pytest.mark.parametrize(("known", "status"), [(True, 404), (False, 200)])
async def test_home_assistant_with_a_name(
    hass: HomeAssistant,
    server: MediaServer,
    get_cover: GetCover,
    names: dict[str, list[str]],
    known: bool,
    status: int,
) -> None:
    """Where the name of Home Assistant leads is not asked either."""
    if known:
        names["ha.example"] = [SERVER]
    (entry,) = hass.config_entries.async_entries("psychotv")
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "ha_url": "http://ha.example:8123"}
    )
    assert (await get_cover(f"http://{SERVER}:8123/a.jpg"))[0] == status


async def test_name_of_home_assistant_that_takes_long(
    hass: HomeAssistant, server: MediaServer, get_cover: GetCover
) -> None:
    """A cover doesn't wait for the name of Home Assistant."""

    async def _never(*_args: Any, **_options: Any) -> None:
        await asyncio.Event().wait()

    (entry,) = hass.config_entries.async_entries("psychotv")
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "ha_url": "http://ha.example:8123"}
    )
    with (
        patch("custom_components.psychotv.covers._OWN_NAME_TIMEOUT", 0.05),
        patch("aiohttp.resolver.AsyncResolver.resolve", _never),
    ):
        assert (await get_cover(f"http://{SERVER}/a.jpg"))[0] == 200


@pytest.mark.parametrize("second", ["127.0.0.9", "192.0.2.10", "169.254.1.1"])
async def test_name_that_changes_its_answer(
    hass: HomeAssistant, server: MediaServer, get_cover: GetCover, second: str
) -> None:
    """What was checked is what is asked, whatever the name says after that."""
    answers = [SERVER, second, second, second]
    contacted: list[str] = []
    connect = aiohttp.connector.aiohappyeyeballs.start_connection

    async def _resolve(
        _self: Any, host: str, port: int = 0, family: int = 0
    ) -> list[dict[str, Any]]:
        if host != "cover.example":
            raise OSError("Unknown name")
        return [
            {
                "hostname": host,
                "host": answers.pop(0),
                "port": port,
                "family": family,
                "proto": 0,
                "flags": 0,
            }
        ]

    async def _connect(addr_infos: Any, **options: Any) -> Any:
        contacted.extend(info[4][0] for info in addr_infos)
        return await connect(addr_infos, **options)

    # Every answer counts only once, like with a server that wants to cheat.
    with (
        patch("aiohttp.resolver.AsyncResolver.resolve", _resolve),
        patch("aiohttp.connector.aiohappyeyeballs.start_connection", _connect),
        patch("aiohttp.connector._DNSCacheTable.expired", return_value=True),
    ):
        first = await get_cover("http://cover.example:8123/a.jpg")
        assert (first[0], len(answers), SERVER in contacted) == (200, 3, True)
        assert (await get_cover("http://cover.example:8123/b.jpg"))[0] == 404
    assert server.requests == ["cover.example:8123/a.jpg"]
    assert second not in contacted


async def test_what_the_server_sees(server: MediaServer, get_cover: GetCover) -> None:
    """It is asked like by any other program, and gets nothing of anyone else."""
    seen: list[dict[str, str]] = []

    def _answer(request: aiohttp_web.Request) -> aiohttp_web.Response:
        seen.append(dict(request.headers))
        response = aiohttp_web.Response(body=JPEG, content_type="image/jpeg")
        response.set_cookie("who", "you")
        return response

    server.handler = _answer
    for name in "ab":
        assert (await get_cover(f"http://{SERVER}:8096/{name}.jpg"))[0] == 200
    assert [headers["Host"] for headers in seen] == [f"{SERVER}:8096"] * 2
    assert all("Cookie" not in headers for headers in seen)
    assert seen[0]["User-Agent"].startswith("HomeAssistant/")


@pytest.mark.parametrize("address", ["fe80::1", "fe80::1%2", "169.254.1.1"])
async def test_link_local_address_of_a_name(
    server: MediaServer, get_cover: GetCover, names: dict[str, list[str]], address: str
) -> None:
    """A name can have such an address too. Only the other ones are used."""
    names["media.example"] = [address, SERVER]
    assert (await get_cover("http://media.example:8096/a.jpg"))[0] == 200
    names["other.example"] = [address]
    assert (await get_cover("http://other.example:8096/a.jpg"))[0] == 404
    assert server.requests == ["media.example:8096/a.jpg"]


async def test_long_headers(server: MediaServer, get_cover: GetCover) -> None:
    """Some servers send a lot before the picture."""
    server.handler = lambda _request: aiohttp_web.Response(
        body=JPEG, content_type="image/jpeg", headers={"X-Policy": "x" * 20_000}
    )
    assert (await get_cover(f"http://{SERVER}/a.jpg"))[0] == 200

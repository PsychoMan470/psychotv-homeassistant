"""Pairing, choosing devices and repairing the connection."""

import asyncio
from ipaddress import ip_address
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.psychotv.client import (
    CannotConnect,
    Hello,
    Pairing,
    async_start_pairing,
)
from custom_components.psychotv.const import DOMAIN
from homeassistant.config_entries import (
    SOURCE_IGNORE,
    SOURCE_USER,
    SOURCE_ZEROCONF,
    ConfigEntryState,
    FlowType,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .conftest import HA_URL, Settle, SetUp
from .simulated_tv import SimulatedTv

HOST = "127.0.0.1"
# Addresses on the home network that lead to the simulated TV.
ANNOUNCED = "192.0.2.21"
MOVED = "192.0.2.22"


@pytest.fixture(autouse=True)
def on_the_network(routes: dict[str, int | None]) -> None:
    """Let the TV answer at these addresses."""
    routes[ANNOUNCED] = routes[MOVED] = None


def announcement(
    tv: SimulatedTv, host: str = ANNOUNCED, **properties: str
) -> ZeroconfServiceInfo:
    """Return what the TV announces."""
    address = ip_address(host)
    return ZeroconfServiceInfo(
        ip_address=address,
        ip_addresses=[address],
        port=8765,
        hostname="tv.local.",
        type="_psychotv._tcp.local.",
        name="tv._psychotv._tcp.local.",
        properties={
            "id": tv.tv_id,
            "name": tv.name,
            "v": "1",
            "pairing": "1" if tv.code else "0",
            **properties,
        },
    )


async def start(
    hass: HomeAssistant, source: str = SOURCE_USER, data: Any = None
) -> Any:
    """Start a flow."""
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": source}, data=data
    )


async def answer(hass: HomeAssistant, flow: Any, **values: Any) -> Any:
    """Fill in a form."""
    return await hass.config_entries.flow.async_configure(flow["flow_id"], values)


async def test_by_address(hass: HomeAssistant, tv: SimulatedTv, settle: Settle) -> None:
    """The user types the address and the code, then gets the devices."""
    code = tv.open_pairing()
    flow = await start(hass)
    assert flow["type"] is FlowResultType.FORM
    assert flow["errors"] == {}
    assert flow["last_step"] is False

    result = await answer(
        hass, flow, host=f"http://{HOST}/", code=f"{code[:3].upper()}-{code[3:]}"
    )
    await settle()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == tv.name
    entry = result["result"]
    assert entry.unique_id == tv.tv_id
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data == {
        "host": HOST,
        "key_ha": tv.key_ha.hex(),
        "key_tv": tv.key_tv.hex(),
        "webhook_id": tv.webhook_id,
        "ha_name": "Test home",
        "ha_url": HA_URL,
    }
    assert (tv.ha_name, tv.ha_url) == ("Test home", HA_URL)
    # The setup talked to the TV with the new key.
    assert ("/v1/hello", None) in tv.received

    kind, flow_id = result["next_flow"]
    assert kind is FlowType.OPTIONS_FLOW
    options = await hass.config_entries.options.async_configure(flow_id)
    assert options["step_id"] == "init"


async def test_discovered(hass: HomeAssistant, tv: SimulatedTv, settle: Settle) -> None:
    """A discovered TV only needs its code. Nothing is sent before the user agrees."""
    tv.name = "TV [click](http://x) <b>"
    code = tv.open_pairing()
    flow = await start(hass, SOURCE_ZEROCONF, announcement(tv))
    assert (flow["step_id"], flow["last_step"]) == ("pair", False)
    assert flow["description_placeholders"] == {"name": "TV click http x b"}
    assert tv.answers == []

    # The TV announces itself again and again.
    again = await start(hass, SOURCE_ZEROCONF, announcement(tv))
    assert again["reason"] == "already_in_progress"

    result = await answer(hass, flow, code=code)
    await settle()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert tv.key_ha


@pytest.mark.parametrize(
    ("host", "properties", "reason"),
    [
        (ANNOUNCED, {"id": "../../x"}, "not_supported"),
        (ANNOUNCED, {"v": "2"}, "not_supported"),
        (ANNOUNCED, {"pairing": "0"}, "pairing_closed"),
        ("2001:db8::1", {}, "not_supported"),
        ("127.0.0.1", {}, "not_supported"),
        ("0.0.0.0", {}, "not_supported"),
        ("224.0.0.1", {}, "not_supported"),
        ("255.255.255.255", {}, "not_supported"),
        ("8.8.8.8", {}, "not_supported"),
    ],
)
async def test_announcements_that_are_not_used(
    hass: HomeAssistant,
    tv: SimulatedTv,
    host: str,
    properties: dict[str, str],
    reason: str,
) -> None:
    """Announcements that make no sense are ignored."""
    result = await start(hass, SOURCE_ZEROCONF, announcement(tv, host, **properties))
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason
    assert tv.answers == []


async def test_errors_then_success(
    hass: HomeAssistant, tv: SimulatedTv, settle: Settle
) -> None:
    """Every mistake has its own message, and the form stays usable."""
    flow = await start(hass)

    async def _errors(host: str = HOST, code: str = "acd3467") -> dict[str, str]:
        result = await answer(hass, flow, host=host, code=code)
        assert result["type"] is FlowResultType.FORM
        assert not hass.config_entries.async_entries(DOMAIN)
        return result["errors"]

    assert await _errors(host="a b") == {"host": "invalid_host"}
    assert await _errors(host="http://") == {"host": "invalid_host"}
    assert await _errors(code="acd") == {"code": "invalid_code"}
    assert await _errors() == {"base": "pairing_closed"}

    code = tv.open_pairing()
    wrong = "a" * 7 if code != "a" * 7 else "c" * 7
    assert await _errors(code=wrong) == {"code": "wrong_code"}
    assert tv.wrong_codes == 1
    assert tv.key_ha is None

    # The code of the TV changes after 5 wrong ones.
    for _ in range(4):
        assert await _errors(code=wrong) == {"code": "wrong_code"}
    assert await _errors(code=code) == {"code": "wrong_code"}

    await tv.stop()
    assert await _errors() == {"base": "cannot_connect"}
    with patch("custom_components.psychotv.const.PORT", tv.port):
        await tv.start(tv.port)
        result = await answer(hass, flow, host=HOST, code=tv.code)
        await settle()
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_forged_finish_is_not_saved(hass: HomeAssistant, tv: SimulatedTv) -> None:
    """Something that doesn't know the code can't pretend to be the TV."""
    code = tv.open_pairing()
    tv.forge_answers = True
    result = await answer(hass, await start(hass), host=HOST, code=code)
    assert result["errors"] == {"base": "cannot_connect"}
    assert not hass.config_entries.async_entries(DOMAIN)


@pytest.mark.parametrize("gone", ["sessions", "screen"])
async def test_screen_closed_halfway(
    hass: HomeAssistant, tv: SimulatedTv, gone: str
) -> None:
    """The user is asked for a new code, not to check the address."""
    code = tv.open_pairing()
    start_pairing = async_start_pairing

    async def _start_then_close(*args: Any) -> Pairing:
        pairing = await start_pairing(*args)
        if gone == "screen":
            tv.close_pairing()
        tv.sessions.clear()
        return pairing

    with patch(
        "custom_components.psychotv.config_flow.async_start_pairing", _start_then_close
    ):
        result = await answer(hass, await start(hass), host=HOST, code=code)
    assert result["errors"] == {"base": "pairing_closed"}


async def test_wrong_tv(hass: HomeAssistant, tv: SimulatedTv) -> None:
    """The TV has to be the one that was discovered."""
    code = tv.open_pairing()
    flow = await start(hass, SOURCE_ZEROCONF, announcement(tv))
    tv.replace_id = "f" * 32
    result = await answer(hass, flow, code=code)
    assert result["errors"] == {"base": "wrong_tv"}
    # It never got the proof of the code.
    assert tv.answers == [200]


async def test_wrong_clock(
    hass: HomeAssistant, tv: SimulatedTv, settle: Settle
) -> None:
    """Pairing works with a TV that lost its clock in a power cut."""
    tv.clock_error = -400_000_000
    code = tv.open_pairing()
    result = await answer(hass, await start(hass), host=HOST, code=code)
    await settle()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert tv.wrong_codes == 0
    # start, finish with our time, finish with its time
    assert tv.answers[:3] == [200, 401, 200]


async def test_no_local_address(hass: HomeAssistant, tv: SimulatedTv) -> None:
    """Home Assistant has to know its address, or the TV can't reach it."""
    await hass.config.async_update(
        internal_url=None, external_url="https://example.com"
    )
    code = tv.open_pairing()
    flow = await start(hass)
    hass.config.api = None
    result = await answer(hass, flow, host=HOST, code=code)
    assert result["errors"] == {"base": "no_url"}
    assert tv.answers == []


@pytest.mark.parametrize(
    ("start_answer", "error"),
    [
        ({"v": 2}, "unsupported_version"),
        ({"v": 1}, "cannot_connect"),
        ({"v": 1, "id": "a" * 32, "session": "b" * 32}, "cannot_connect"),
        ([], "cannot_connect"),
    ],
)
async def test_strange_answers(
    hass: HomeAssistant, tv: SimulatedTv, start_answer: Any, error: str
) -> None:
    """An answer that doesn't fit is not used."""
    from aiohttp import web  # noqa: PLC0415

    tv._pair_start = lambda _: web.json_response(start_answer)  # noqa: SLF001
    result = await answer(hass, await start(hass), host=HOST, code="acd3467")
    assert result["errors"] == {"base": error}


async def test_already_configured(
    hass: HomeAssistant, tv: SimulatedTv, paired_entry: MockConfigEntry
) -> None:
    """Adding a known TV again leaves its connection alone."""
    paired_entry.add_to_hass(hass)
    before = tv.key_ha
    code = tv.open_pairing()
    result = await answer(hass, await start(hass), host=HOST, code=code)
    assert result["reason"] == "already_configured"
    assert tv.key_ha == before


async def test_ignored_tv(hass: HomeAssistant, tv: SimulatedTv) -> None:
    """An ignored TV stays ignored."""
    MockConfigEntry(
        domain=DOMAIN, unique_id=tv.tv_id, source=SOURCE_IGNORE
    ).add_to_hass(hass)
    tv.open_pairing()
    result = await start(hass, SOURCE_ZEROCONF, announcement(tv))
    assert result["reason"] == "already_configured"


async def test_new_address(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    routes: dict[str, int | None],
) -> None:
    """A known TV is followed to a new address, after it proved who it is."""
    entry = await set_up()
    # The address the TV had. Nobody answers there now.
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "host": "192.0.2.77"}
    )
    # Something else that announces itself as this TV.
    key, tv.key_ha = tv.key_ha, b"\x33" * 32
    result = await start(hass, SOURCE_ZEROCONF, announcement(tv))
    assert result["reason"] == "already_configured"
    assert entry.data["host"] == "192.0.2.77"
    tv.key_ha, tv.replace_id = key, "f" * 32
    await start(hass, SOURCE_ZEROCONF, announcement(tv))
    assert entry.data["host"] == "192.0.2.77"

    tv.replace_id = None
    await start(hass, SOURCE_ZEROCONF, announcement(tv))
    await hass.async_block_till_done()
    assert entry.data["host"] == ANNOUNCED
    assert entry.state is ConfigEntryState.LOADED

    # It moves again, and another device got its old address.
    other = SimulatedTv(tv_id="e" * 32, key_ha=b"\x44" * 32, key_tv=b"\x55" * 32)
    await other.start()
    routes[ANNOUNCED] = other.port
    await start(hass, SOURCE_ZEROCONF, announcement(tv, MOVED))
    await hass.async_block_till_done()
    await other.stop()
    assert other.answers
    assert entry.data["host"] == MOVED


@pytest.mark.parametrize("refused", [False, True])
async def test_device_that_passes_everything_on(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, refused: bool
) -> None:
    """A TV that still answers where it was has not moved, whoever says so."""
    entry = await set_up()
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "host": ANNOUNCED}
    )
    tv.answers.clear()
    if refused:
        tv.refuse = lambda _target, _body: True
    # The answers at this address are signed right too.
    result = await start(hass, SOURCE_ZEROCONF, announcement(tv, MOVED))
    await hass.async_block_till_done()
    assert result["reason"] == "already_configured"
    assert entry.data["host"] == ANNOUNCED
    # The other address was not even asked.
    assert tv.answers == [400 if refused else 200]


async def test_disconnected_while_looking(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, web: Any
) -> None:
    """The user can disconnect the TV while its new address is checked."""
    entry = await set_up()
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "host": "192.0.2.77"}
    )

    async def _slow(*_args: Any, **_options: Any) -> Any:
        await tv.send(web, {"type": "unpair"})
        raise CannotConnect("No answer")

    with patch("custom_components.psychotv.client._async_send", _slow):
        result = await start(hass, SOURCE_ZEROCONF, announcement(tv, MOVED))
    assert result["reason"] == "already_configured"
    assert "key_ha" not in entry.data


@pytest.mark.parametrize("change", ["removed", "paired", "moved", "disconnected"])
async def test_changed_while_the_new_address_answers(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, change: str
) -> None:
    """What the user does in the meantime counts, not the old question."""
    entry = await set_up()
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "host": "192.0.2.77"}
    )
    questions = 0
    expected: dict[str, Any] = {}

    async def _hello(_client: Any) -> Hello:
        nonlocal expected, questions
        questions += 1
        if questions == 1:
            raise CannotConnect("Nobody there")
        data = dict(entry.data)
        if change == "removed":
            await hass.config_entries.async_remove(entry.entry_id)
        elif change == "paired":
            data |= {"key_ha": "44" * 32, "key_tv": "55" * 32}
        elif change == "moved":
            data |= {"host": "192.0.2.78"}
        else:
            del data["key_ha"], data["key_tv"]
        if change != "removed":
            hass.config_entries.async_update_entry(entry, data=data)
        expected = data
        return Hello(tv.tv_id, tv.name, "1", True, True, False, None)

    with (
        patch("custom_components.psychotv.client.PsychoTvClient.async_hello", _hello),
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
    ):
        await start(hass, SOURCE_ZEROCONF, announcement(tv, MOVED))
    assert questions == 2
    assert dict(entry.data) == expected
    assert reload.call_count == 0


async def test_two_tvs_at_the_same_time(
    hass: HomeAssistant,
    tv: SimulatedTv,
    settle: Settle,
    web: Any,
    routes: dict[str, int | None],
) -> None:
    """Two TVs are paired and used together, and nothing gets mixed up."""
    other = SimulatedTv(tv_id="e" * 32, name="Bedroom TV")
    await other.start()
    try:
        routes[MOVED] = other.port
        flows = [
            await start(hass, SOURCE_ZEROCONF, announcement(tv)),
            await start(hass, SOURCE_ZEROCONF, announcement(other, MOVED)),
        ]
        assert [flow["reason"] for flow in flows] == ["pairing_closed"] * 2
        codes = [tv.open_pairing(), other.open_pairing()]
        flows = [
            await start(hass, SOURCE_ZEROCONF, announcement(tv)),
            await start(hass, SOURCE_ZEROCONF, announcement(other, MOVED)),
        ]
        # The code of one TV doesn't open the other.
        wrong = await answer(hass, flows[1], code=codes[0])
        assert wrong["errors"] == {"code": "wrong_code"}
        results = await asyncio.gather(
            *(
                answer(hass, flow, code=code)
                for flow, code in zip(flows, codes, strict=True)
            )
        )
        await settle()
        assert [result["type"] for result in results] == (
            [FlowResultType.CREATE_ENTRY] * 2
        )
        assert tv.key_ha != other.key_ha
        assert tv.webhook_id != other.webhook_id

        await asyncio.gather(
            tv.play(web, "playing", title="A film"),
            other.play(web, "paused", title="A song"),
        )
        await settle()
        players = {
            state.name: (state.state, state.attributes["media_title"])
            for state in hass.states.async_all("media_player")
        }
        assert players == {
            tv.name: ("playing", "A film"),
            other.name: ("paused", "A song"),
        }
        # A message for one is not taken for the other.
        body = b'{"type":"playing","state":"idle"}'
        target = f"/api/webhook/{other.webhook_id}"
        stolen = await other.post(web, body, tv.sign_message(body, target=target))
        assert (stolen.status, stolen.signed) == (401, False)

        devices = [
            device.id
            for entry in hass.config_entries.async_entries(DOMAIN)
            for device in dr.async_entries_for_config_entry(
                dr.async_get(hass), entry.entry_id
            )
        ]
        await hass.services.async_call(
            DOMAIN, "notify", {"device_id": devices, "message": "Hi"}, blocking=True
        )
        assert len(tv.bodies("/notify")) == len(other.bodies("/notify")) == 1
    finally:
        await other.stop()


async def test_reauth(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, settle: Settle, web: Any
) -> None:
    """After disconnecting on the TV, a new code repairs everything."""
    entry = await set_up(("lamp", "light.lamp"))
    old_key = tv.key_ha
    reply = await tv.send(web, {"type": "unpair"})
    assert (reply.status, reply.signed) == (200, True)
    tv.forget()
    await settle()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert "key_ha" not in entry.data

    (flow,) = hass.config_entries.flow.async_progress()
    assert flow["step_id"] == "reauth_confirm"
    code = tv.open_pairing()
    result = await answer(hass, flow, host=HOST, code="acd")
    assert result["errors"] == {"code": "invalid_code"}
    tv.replace_id = "f" * 32
    result = await answer(hass, flow, host=HOST, code=code)
    assert result["errors"] == {"base": "wrong_tv"}
    tv.replace_id = None
    result = await answer(hass, flow, host=HOST, code=code)
    assert result["reason"] == "reauth_successful"
    await settle()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data["key_ha"] == tv.key_ha.hex() != old_key.hex()
    assert [item["id"] for item in tv.panel["items"]] == ["lamp"]
    assert (await tv.hello(web)).status == 200


async def test_reconfigure_address(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, settle: Settle
) -> None:
    """The address can change without a code, as long as it is the same TV."""
    entry = await set_up()
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "host": "192.0.2.77"}
    )
    flow = await entry.start_reconfigure_flow(hass)
    assert flow["step_id"] == "reconfigure"

    result = await answer(hass, flow, host="???")
    assert result["errors"] == {"host": "invalid_host"}
    tv.replace_id = "f" * 32
    result = await answer(hass, flow, host=HOST)
    assert result["errors"] == {"base": "wrong_tv"}
    tv.replace_id = None
    key, tv.key_ha = tv.key_ha, None
    result = await answer(hass, flow, host=HOST)
    assert result["errors"] == {"code": "code_needed"}
    tv.key_ha = key
    result = await answer(hass, flow, host=HOST)
    assert result["reason"] == "reconfigure_successful"
    await settle()
    assert entry.data["host"] == HOST


async def test_reconfigure_with_code(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, settle: Settle
) -> None:
    """A new code works at any time, also when we missed that the TV disconnected."""
    entry = await set_up()
    tv.forget()
    code = tv.open_pairing()
    flow = await entry.start_reconfigure_flow(hass)
    result = await answer(hass, flow, host=HOST, code=code)
    assert result["reason"] == "reconfigure_successful"
    await settle()
    assert entry.data["key_ha"] == tv.key_ha.hex()

    # Without keys, only a code helps.
    hass.config_entries.async_update_entry(entry, data={"host": HOST})
    flow = await entry.start_reconfigure_flow(hass)
    result = await answer(hass, flow, host=HOST)
    assert result["errors"] == {"code": "code_needed"}


async def test_options(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    entity_registry: er.EntityRegistry,
) -> None:
    """Choose, name and order devices. Their ids on the TV never change."""
    entry = await set_up()
    lamp = entity_registry.async_get_or_create(
        "light", "test", "1", suggested_object_id="lamp"
    )
    hass.states.async_set("light.lamp", "on", {"friendly_name": "Ceiling *lamp*"})
    hass.states.async_set("switch.boiler", "off", {"friendly_name": "Boiler"})
    hass.states.async_set("media_player.power", "on")
    options = hass.config_entries.options

    flow = await options.async_init(entry.entry_id)
    flow = await options.async_configure(
        flow["flow_id"],
        {
            "devices": ["light.lamp", "switch.boiler"],
            "media_player": "media_player.power",
        },
    )
    assert flow["step_id"] == "names"
    assert flow["description_placeholders"] == {
        "device_1": "Ceiling lamp",
        "device_2": "Boiler",
    }
    result = await options.async_configure(
        flow["flow_id"],
        {
            "device_1": {"icon": "auto"},
            "device_2": {"name": " Hot water ", "icon": "boiler"},
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await settle()
    first, second = tv.panel["items"]
    assert (first["name"], "icon" in first) == ("Ceiling *lamp*", False)
    assert (second["name"], second["icon"]) == ("Hot water", "boiler")
    assert entry.options["media_player"] == "media_player.power"

    # Another order, another name.
    flow = await options.async_init(entry.entry_id)
    flow = await options.async_configure(
        flow["flow_id"], {"devices": ["switch.boiler", "light.lamp"]}
    )
    await options.async_configure(
        flow["flow_id"],
        {"device_1": {"icon": "plug"}, "device_2": {"name": "Lamp", "icon": "auto"}},
    )
    await settle()
    assert [
        (item["id"], item["name"], item.get("icon")) for item in tv.panel["items"]
    ] == [(second["id"], "Boiler", "plug"), (first["id"], "Lamp", None)]
    assert "media_player" not in entry.options

    # A renamed entity is still the same device.
    entity_registry.async_update_entity(lamp.entity_id, new_entity_id="light.new")
    hass.states.async_set("light.new", "off")
    await settle()
    assert entry.options["devices"][1]["entity_id"] == "light.new"
    assert tv.panel["items"][1]["id"] == first["id"]
    assert tv.panel["items"][1]["text"] == "Off"

    # Nothing chosen at all, and later the same device again.
    flow = await options.async_init(entry.entry_id)
    result = await options.async_configure(flow["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await settle()
    assert tv.panel["items"] == []
    flow = await options.async_init(entry.entry_id)
    flow = await options.async_configure(flow["flow_id"], {"devices": ["light.new"]})
    await options.async_configure(flow["flow_id"], {"device_1": {"icon": "auto"}})
    await settle()
    assert tv.panel["items"][0]["id"] == first["id"]


async def test_too_many_devices(
    hass: HomeAssistant, set_up: SetUp, settle: Settle
) -> None:
    """The panel has room for 12 devices."""
    entry = await set_up()
    options = hass.config_entries.options
    flow = await options.async_init(entry.entry_id)
    flow = await options.async_configure(
        flow["flow_id"], {"devices": [f"light.l{number}" for number in range(13)]}
    )
    assert flow["errors"] == {"devices": "too_many_devices"}
    flow = await options.async_configure(
        flow["flow_id"], {"devices": [f"light.l{number}" for number in range(12)]}
    )
    assert flow["step_id"] == "names"
    result = await options.async_configure(
        flow["flow_id"], {f"device_{n}": {"icon": "auto"} for n in range(1, 13)}
    )
    assert len({device["id"] for device in result["data"]["devices"]}) == 12
    await settle()


def values_of(flow: Any) -> dict[str, Any]:
    """Return what the fields of a form are filled with."""
    return {
        str(key): (key.description or {}).get("suggested_value")
        for key in flow["data_schema"].schema
        if (key.description or {}).get("suggested_value") is not None
    }


async def test_buttons(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, settle: Settle
) -> None:
    """Give devices buttons, change them, and take them away."""
    # Options of a version without buttons.
    old = {"id": "pc", "entity_id": "switch.office_pc", "name": "PC", "icon": "pc"}
    entry = await set_up(old, ("ac", "climate.ac"), ("lamp", "light.lamp"))
    for entity_id in ("switch.office_pc", "climate.ac", "light.lamp"):
        hass.states.async_set(entity_id, "on")
    options = hass.config_entries.options
    plain = {"icon": "auto"}

    async def _names(devices: list[str], **answers: Any) -> Any:
        flow = await options.async_init(entry.entry_id)
        flow = await options.async_configure(flow["flow_id"], {"devices": devices})
        assert flow["step_id"] == "names"
        fields = {
            str(key): [str(field) for field in value.schema.schema]
            for key, value in flow["data_schema"].schema.items()
        }
        for number, entity_id in enumerate(devices, 1):
            can_have_buttons = "buttons" in fields[f"device_{number}"]
            assert can_have_buttons is (entity_id != "climate.ac")
        return await options.async_configure(flow["flow_id"], answers)

    # Without a tick nothing changes, also not in what is stored.
    three = ["switch.office_pc", "climate.ac", "light.lamp"]
    named = {"name": "PC", "icon": "pc"}
    result = await _names(three, device_1=named, device_2=plain, device_3=plain)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["devices"][0] == old
    await settle()

    # Two devices, one after the other.
    ticked = {"buttons": True}
    flow = await _names(
        three, device_1=named | ticked, device_2=plain, device_3=plain | ticked
    )
    assert (flow["step_id"], flow["last_step"]) == ("buttons", False)
    assert flow["description_placeholders"] == {"limit": "16", "name": "PC"}
    assert values_of(flow) == {"confirm": True}
    flow = await options.async_configure(
        flow["flow_id"],
        {
            "button_1_label": " Hibernate ",
            "button_1_entity": "button.hibernate",
            "button_2_label": "Shut down",
            "button_2_entity": "script.shut_down",
        },
    )
    assert (flow["step_id"], flow["last_step"]) == ("buttons", True)
    assert flow["description_placeholders"]["name"] == "lamp"
    assert values_of(flow) == {"confirm": True}
    result = await options.async_configure(
        flow["flow_id"],
        {
            "button_2_label": "Movie",
            "button_2_entity": "scene.movie",
            "confirm": False,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await settle()
    hibernate = {"id": "button_1", "label": "Hibernate", "confirm": True}
    shut_down = {"id": "button_2", "label": "Shut down", "confirm": True}
    movie = {"id": "button_2", "label": "Movie", "confirm": False}
    assert [item.get("buttons") for item in tv.panel["items"]] == [
        [hibernate, shut_down],
        None,
        [movie],
    ]

    # Another order and name, another device, and one button less: ids stay.
    flow = await _names(
        ["light.lamp", "fan.new", "switch.office_pc"],
        device_1={"name": "Light", "icon": "lamp"} | ticked,
        device_2=plain,
        device_3=plain | ticked,
    )
    assert values_of(flow) == {
        "button_2_label": "Movie",
        "button_2_entity": "scene.movie",
        "confirm": False,
    }
    flow = await options.async_configure(flow["flow_id"], values_of(flow))
    values = values_of(flow)
    assert values == {
        "button_1_label": "Hibernate",
        "button_1_entity": "button.hibernate",
        "button_2_label": "Shut down",
        "button_2_entity": "script.shut_down",
        "confirm": True,
    }
    del values["button_1_label"], values["button_1_entity"]
    await options.async_configure(flow["flow_id"], values)
    await settle()
    assert [(item["name"], item.get("buttons")) for item in tv.panel["items"]] == [
        ("Light", [movie]),
        ("fan.new", None),
        ("office pc", [shut_down]),
    ]

    # Without its tick, and without anything filled in, the switch is back.
    flow = await _names(
        ["light.lamp", "switch.office_pc"],
        device_1=plain | {"buttons": False},
        device_2=plain | ticked,
    )
    await options.async_configure(flow["flow_id"], {"confirm": True})
    await settle()
    assert ["buttons" in item for item in tv.panel["items"]] == [False, False]
    assert ["buttons" in device for device in entry.options["devices"]] == [False] * 2


async def test_removed_device_forgets_its_buttons(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, settle: Settle
) -> None:
    """A device that is chosen again later starts without buttons."""
    button = {"id": "button_1", "label": "Off", "entity_id": "script.a"}
    entry = await set_up(
        {"id": "pc", "entity_id": "switch.office_pc", "buttons": [button]},
        ("lamp", "light.lamp"),
    )
    options = hass.config_entries.options
    for devices in (["light.lamp"], ["light.lamp", "switch.office_pc"]):
        flow = await options.async_init(entry.entry_id)
        flow = await options.async_configure(flow["flow_id"], {"devices": devices})
        # The fields are filled in as Home Assistant offers them.
        result = await options.async_configure(
            flow["flow_id"], {f"device_{n}": {} for n in range(1, len(devices) + 1)}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert "script.a" not in str(entry.options)
        await settle()


@pytest.mark.parametrize(
    ("values", "errors"),
    [
        ({"button_1_label": "Off"}, {"button_1_entity": "button_without_entity"}),
        ({"button_2_label": "Off"}, {"button_2_entity": "button_without_entity"}),
        (
            {"button_1_entity": "script.a"},
            {"button_1_label": "button_without_label"},
        ),
        (
            {"button_2_entity": "script.a", "button_2_label": "  "},
            {"button_2_label": "button_without_label"},
        ),
        (
            {"button_1_label": "x" * 17, "button_1_entity": "script.a"},
            {"button_1_label": "button_label_too_long"},
        ),
        # An emoji counts for two on the TV.
        (
            {"button_1_label": "x" * 15 + "💤", "button_2_entity": "script.a"},
            {
                "button_1_label": "button_label_too_long",
                "button_1_entity": "button_without_entity",
                "button_2_label": "button_without_label",
            },
        ),
    ],
)
async def test_buttons_with_errors(
    hass: HomeAssistant,
    tv: SimulatedTv,
    set_up: SetUp,
    settle: Settle,
    values: dict[str, Any],
    errors: dict[str, str],
) -> None:
    """The error is at its field, and everything typed is still there."""
    hass.states.async_set("switch.office_pc", "on")
    stored = {"id": "button_1", "label": "Old", "entity_id": "button.old"}
    entry = await set_up(
        {"id": "pc", "entity_id": "switch.office_pc", "buttons": [stored]}
    )
    options = hass.config_entries.options
    flow = await options.async_init(entry.entry_id)
    flow = await options.async_configure(
        flow["flow_id"], {"devices": ["switch.office_pc"]}
    )
    flow = await options.async_configure(flow["flow_id"], {"device_1": {}})
    assert flow["step_id"] == "buttons"
    values = {**values, "confirm": False}
    flow = await options.async_configure(flow["flow_id"], values)
    assert flow["errors"] == errors
    assert values_of(flow) == values
    assert entry.options["devices"][0]["buttons"] == [stored]

    result = await options.async_configure(
        flow["flow_id"],
        {"button_1_label": "x" * 16, "button_1_entity": "script.a", "confirm": False},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await settle()
    assert tv.panel["items"][0]["buttons"] == [
        {"id": "button_1", "label": "x" * 16, "confirm": False}
    ]


async def test_button_can_not_run_anything_else(
    hass: HomeAssistant, set_up: SetUp
) -> None:
    """Only what can be run without questions, also when the list is passed by."""
    entry = await set_up(("pc", "switch.office_pc"))
    options = hass.config_entries.options
    flow = await options.async_init(entry.entry_id)
    flow = await options.async_configure(
        flow["flow_id"], {"devices": ["switch.office_pc"]}
    )
    flow = await options.async_configure(
        flow["flow_id"], {"device_1": {"buttons": True}}
    )
    with pytest.raises(InvalidData):
        await options.async_configure(
            flow["flow_id"], {"button_1_label": "Off", "button_1_entity": "lock.door"}
        )


async def test_light_with_buttons_that_became_dimmable(
    hass: HomeAssistant, set_up: SetUp
) -> None:
    """Its buttons are not shown any more, but can still be removed."""
    hass.states.async_set("light.a", "on", {"supported_color_modes": ["brightness"]})
    button = {"id": "button_1", "label": "Off", "entity_id": "script.a"}
    entry = await set_up(
        {"id": "a", "entity_id": "light.a", "buttons": [button]}, ("b", "light.b")
    )
    hass.states.async_set("light.b", "on", {"supported_color_modes": ["brightness"]})
    options = hass.config_entries.options
    flow = await options.async_init(entry.entry_id)
    flow = await options.async_configure(
        flow["flow_id"], {"devices": ["light.a", "light.b"]}
    )
    first, second = flow["data_schema"].schema.values()
    assert "buttons" in first.schema.schema
    assert first.options["collapsed"] is False
    assert "buttons" not in second.schema.schema
    assert second.options["collapsed"] is True
    await options.async_configure(
        flow["flow_id"], {"device_1": {"buttons": False}, "device_2": {}}
    )
    assert "script.a" not in str(entry.options)

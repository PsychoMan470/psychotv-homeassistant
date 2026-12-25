"""The actions, the notify entity and the pictures."""

from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
import probatio
import pytest
from pytest_homeassistant.common import MockUser

from custom_components.psychotv.pictures import _PICTURES
from homeassistant.components.camera import Image
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.network import NoURLAvailableError

from .conftest import HA_URL, Settle, SetUp
from .simulated_tv import JPEG, SimulatedTv

type Notify = Callable[..., Awaitable[None]]


@pytest.fixture
async def notify(hass: HomeAssistant, set_up: SetUp) -> Notify:
    """Return a function that calls psychotv.notify."""
    entry = await set_up()
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)

    async def _notify(context: Context | None = None, **data: Any) -> None:
        await hass.services.async_call(
            "psychotv",
            "notify",
            {"device_id": device.id, **data},
            blocking=True,
            context=context,
        )

    return _notify


async def test_everything(tv: SimulatedTv, notify: Notify) -> None:
    """All fields reach the TV."""
    await notify(
        title="Door",
        message="Someone is there",
        image="http://192.0.2.20/a.jpg?x=1",
        duration="30",
        speak=True,
        actions=[{"id": "open", "label": "Open"}, {"id": "no", "label": "Ignore"}],
    )
    assert tv.bodies("/notify") == [
        {
            "title": "Door",
            "message": "Someone is there",
            "image": "http://192.0.2.20/a.jpg?x=1",
            "duration": 30,
            "speak": True,
            "actions": [
                {"id": "open", "label": "Open"},
                {"id": "no", "label": "Ignore"},
            ],
        }
    ]


@pytest.mark.parametrize(
    ("data", "speak"),
    [
        ({}, None),
        ({"speak": False}, None),
        ({"speak": ""}, None),
        ({"speak": "Hello"}, "Hello"),
        ({"speak": True, "speak_text": "Hello"}, "Hello"),
        ({"speak_text": "Hello"}, "Hello"),
    ],
)
async def test_speak(
    tv: SimulatedTv, notify: Notify, data: dict[str, Any], speak: str | None
) -> None:
    """Speaking works as before, and with a text of its own."""
    await notify(message="Hi", **data)
    (body,) = tv.bodies("/notify")
    assert body.get("speak") == speak


async def test_long_texts(tv: SimulatedTv, notify: Notify) -> None:
    """Long texts are cut and don't lose the card."""
    await notify(title="t" * 500, message="😀" * 500, speak_text="s" * 900)
    (body,) = tv.bodies("/notify")
    assert body["title"] == "t" * 119 + "…"
    assert body["message"] == "😀" * 249 + "…"
    assert body["speak"] == "s" * 499 + "…"


@pytest.mark.parametrize(
    "data",
    [
        {"message": "x", "duration": 2},
        {"message": "x", "duration": 121},
        {"message": "x", "actions": [{"id": str(i), "label": "x"} for i in range(3)]},
        {"message": "x", "actions": [{"id": "x" * 33, "label": "x"}]},
        {"message": "x", "actions": [{"id": "x", "label": "x" * 25}]},
        {"message": "x", "actions": [{"id": "x", "label": "😀" * 13}]},
        {"message": "x", "actions": [{"id": " ", "label": "x"}]},
        {"message": "x", "image": "http://192.0.2.2/", "image_entity": "camera.a"},
        {"message": "x", "image_entity": "light.a"},
        {"message": "x", "other": 1},
        {"message": "x", "device_id": []},
    ],
)
async def test_wrong_fields(
    tv: SimulatedTv, notify: Notify, data: dict[str, Any]
) -> None:
    """Wrong fields are refused before anything is sent."""
    with pytest.raises(probatio.Invalid):
        await notify(**data)
    assert tv.bodies("/notify") == []


async def test_empty_card(tv: SimulatedTv, notify: Notify) -> None:
    """A card without text is a mistake."""
    with pytest.raises(ServiceValidationError, match="needs a title or a message"):
        await notify(title=" ")
    with pytest.raises(ServiceValidationError):
        await notify(message="x", device_id="unknown")
    assert tv.bodies("/notify") == []


@pytest.mark.parametrize(
    "address",
    [
        "file:///sdcard/a.jpg",
        "content://media/1",
        "javascript:alert(1)",
        "ftp://192.0.2.2/a.jpg",
        "a.jpg",
        "/api/camera_proxy/camera.a",
        "http://",
        "http://[bad/",
        "http://name:secret@192.0.2.2/a.jpg",
        "http://127.0.0.1:8765/status",
        "http://[::1]/a.jpg",
        "http://0.0.0.0/a.jpg",
        "http://LOCALHOST/a.jpg",
        "http://a.localhost./a.jpg",
        "http://127.0.0.1./a.jpg",
        "http://[::ffff:127.0.0.1]/a.jpg",
        "http://127.1/a.jpg",
        "http://2130706433/a.jpg",
        "http://0x7f.0.0.1/a.jpg",
        "http://0177.0.0.1/a.jpg",
        "http://%31%32%37.0.0.1/a.jpg",
        "/local/../api/a.jpg",
        "/local/a/%2e%2E/../a.jpg",
        "/local/%252e%252e/a.jpg",
        "/local/..%2fa.jpg",
        "/local/..\\a.jpg",
        "/local/%2e%2e",
        "http://192.0.2.2/" + "a" * 2000,
    ],
)
async def test_picture_addresses_that_are_refused(
    tv: SimulatedTv, notify: Notify, address: str
) -> None:
    """The TV is not sent to files, to itself, or somewhere with a password."""
    with pytest.raises(ServiceValidationError, match="address of the picture"):
        await notify(message="x", image=address)
    assert tv.bodies("/notify") == []


@pytest.mark.parametrize("host", ["192.0.2.20", "192.0.2.20.", "[::ffff:192.0.2.20]"])
async def test_picture_on_the_tv_itself(
    hass: HomeAssistant, tv: SimulatedTv, notify: Notify, host: str
) -> None:
    """The TV is not sent to its own server by its address on the network either."""
    (entry,) = hass.config_entries.async_entries("psychotv")
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "host": "192.0.2.20"}
    )
    with pytest.raises(ServiceValidationError, match="address of the picture"):
        await notify(message="x", image=f"http://{host}:8765/v1/hello")


async def test_local_picture(
    hass: HomeAssistant, tv: SimulatedTv, notify: Notify
) -> None:
    """Pictures in the www folder can be given by their path."""
    await notify(message="x", image="/local/door.png")
    await notify(message="x", image="/local/a..b/door%20..png?v=../2")
    assert [card["image"] for card in tv.bodies("/notify")] == [
        f"{HA_URL}/local/door.png",
        f"{HA_URL}/local/a..b/door%20..png?v=../2",
    ]
    with (
        patch(
            "custom_components.psychotv.helpers.get_url",
            side_effect=NoURLAvailableError,
        ),
        pytest.raises(HomeAssistantError, match="doesn't know its own address"),
    ):
        await notify(message="x", image="/local/door.png")


@pytest.mark.parametrize(
    ("entity_id", "target"),
    [
        ("camera.door", "homeassistant.components.camera.async_get_image"),
        ("image.map", "homeassistant.components.image.async_get_image"),
    ],
)
async def test_picture_of_an_entity(
    hass: HomeAssistant,
    tv: SimulatedTv,
    notify: Notify,
    web: Any,
    freezer: FrozenDateTimeFactory,
    entity_id: str,
    target: str,
) -> None:
    """The TV gets one snapshot, at an address that ends by itself."""
    with patch(target, return_value=Image("image/jpg", JPEG)) as get_image:
        await notify(message="x", image_entity=entity_id)
        address = tv.bodies("/notify")[0]["image"]
        path = address.removeprefix(HA_URL)
        assert path.startswith("/api/psychotv/picture/")
        assert entity_id not in address
        for _ in range(2):
            async with web.get(path) as response:
                assert response.status == 200
                assert response.content_type == "image/jpeg"
                assert response.headers["X-Content-Type-Options"] == "nosniff"
                assert await response.read() == JPEG
    assert get_image.call_count == 1

    async with web.get(path[:-1]) as response:
        assert response.status == 404
    with patch(
        "custom_components.psychotv.pictures.network_util.is_local", return_value=False
    ):
        async with web.get(path) as response:
            assert response.status == 404
    with patch(
        "custom_components.psychotv.pictures.is_cloud_connection", return_value=True
    ):
        async with web.get(path) as response:
            assert response.status == 404
    with patch.object(hass.loop, "time", return_value=hass.loop.time() + 301):
        async with web.get(path) as response:
            assert response.status == 404


async def test_only_a_few_pictures_are_kept(
    hass: HomeAssistant, tv: SimulatedTv, notify: Notify
) -> None:
    """Many cards don't fill the memory."""
    with patch(
        "homeassistant.components.camera.async_get_image",
        return_value=Image("image/jpeg", JPEG),
    ):
        for _ in range(12):
            await notify(message="x", image_entity="camera.door")
        assert len(hass.data[_PICTURES]) == 10
        with patch.object(hass.loop, "time", return_value=hass.loop.time() + 301):
            await notify(message="x", image_entity="camera.door")
        assert len(hass.data[_PICTURES]) == 1


@pytest.mark.parametrize(
    "picture",
    [
        Image("image/svg+xml", b"<svg/>"),
        Image("image/png", b"x" * 9_000_000),
        HomeAssistantError("Camera is off"),
    ],
    ids=["type", "size", "error"],
)
async def test_pictures_that_can_not_be_used(
    tv: SimulatedTv,
    notify: Notify,
    caplog: pytest.LogCaptureFixture,
    picture: Image | Exception,
) -> None:
    """The card is shown without a picture that is wrong, too large or missing."""
    with patch(
        "homeassistant.components.camera.async_get_image", side_effect=[picture]
    ):
        await notify(message="x", image_entity="camera.door")
    assert tv.bodies("/notify") == [{"title": "", "message": "x", "duration": 10}]
    assert "The card is shown without its picture" in caplog.text


async def test_no_image_entities_at_all(
    hass: HomeAssistant, tv: SimulatedTv, notify: Notify
) -> None:
    """The card is shown, also when nothing in Home Assistant has images."""
    assert "image" not in hass.config.components
    await notify(message="x", image_entity="image.map")
    await notify(message="y", image_entity="camera.door")
    assert [set(card) for card in tv.bodies("/notify")] == [
        {"title", "message", "duration"}
    ] * 2


@pytest.mark.parametrize(
    ("sent", "content_type"),
    [
        ("Image/JPEG; charset=utf-8", "image/jpeg"),
        ("image/JPG", "image/jpeg"),
        (" image/png ;q=1", "image/png"),
    ],
)
async def test_types_that_are_written_differently(
    tv: SimulatedTv, notify: Notify, web: Any, sent: str, content_type: str
) -> None:
    """Cameras write the type in many ways."""
    with patch(
        "homeassistant.components.camera.async_get_image",
        return_value=Image(sent, JPEG),
    ):
        await notify(message="x", image_entity="camera.door")
    path = tv.bodies("/notify")[0]["image"].removeprefix(HA_URL)
    async with web.get(path) as response:
        assert response.headers["Content-Type"] == content_type


async def test_user_who_may_not_see_the_camera(
    hass: HomeAssistant, tv: SimulatedTv, notify: Notify
) -> None:
    """The action is no way around the permissions."""
    user = MockUser(is_owner=False).add_to_hass(hass)
    user.mock_policy({"entities": {"entity_ids": {"camera.other": True}}})
    with patch(
        "homeassistant.components.camera.async_get_image",
        return_value=Image("image/jpeg", JPEG),
    ) as get_image:
        with pytest.raises(Unauthorized):
            await notify(
                Context(user_id=user.id), message="x", image_entity="camera.door"
            )
        assert get_image.call_count == 0
        await notify(Context(user_id=user.id), message="x", image_entity="camera.other")
    assert len(tv.bodies("/notify")) == 1


async def test_tv_that_is_off(
    hass: HomeAssistant, tv: SimulatedTv, notify: Notify, web: Any, settle: Settle
) -> None:
    """An automation goes on when the TV is off or unplugged."""
    tv.screen_on = False
    await tv.play(web, "idle")
    with patch("homeassistant.components.camera.async_get_image") as get_image:
        await notify(message="x", image_entity="camera.door")
    assert get_image.call_count == 0
    assert tv.bodies("/notify") == []
    tv.screen_on = True
    await tv.play(web, "idle")
    await settle()
    await tv.stop()
    await notify(message="x")


async def test_refusals(
    hass: HomeAssistant, tv: SimulatedTv, notify: Notify, settle: Settle
) -> None:
    """What the TV says no to reaches the user."""
    tv.overlay = False
    with pytest.raises(HomeAssistantError, match="may not show notifications"):
        await notify(message="x")
    tv.forget()
    with pytest.raises(HomeAssistantError, match="not connected to Home Assistant"):
        await notify(message="x")
    await settle()


async def test_disabled_tv(
    hass: HomeAssistant, tv: SimulatedTv, notify: Notify
) -> None:
    """A TV that is not set up can't be used."""
    (entry,) = hass.config_entries.async_entries("psychotv")
    await hass.config_entries.async_unload(entry.entry_id)
    with pytest.raises(ServiceValidationError):
        await notify(message="x")


async def test_notify_entity(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp
) -> None:
    """The plain notify entity shows a card."""
    await set_up()
    (entity_id,) = hass.states.async_entity_ids("notify")
    await hass.services.async_call(
        "notify",
        "send_message",
        {"entity_id": entity_id, "title": "Hi", "message": "there"},
        blocking=True,
    )
    assert tv.bodies("/notify") == [{"title": "Hi", "message": "there", "duration": 10}]

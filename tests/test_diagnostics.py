"""Diagnostics and texts."""

import json
from pathlib import Path
import re
from typing import Any
import unicodedata

from custom_components.psychotv.diagnostics import async_get_config_entry_diagnostics
from homeassistant.core import HomeAssistant

from .conftest import HA_URL, WEBHOOK_ID, SetUp
from .simulated_tv import SimulatedTv

FOLDER = Path(__file__).parent.parent / "custom_components" / "psychotv"


async def test_diagnostics(
    hass: HomeAssistant, tv: SimulatedTv, set_up: SetUp, web: Any
) -> None:
    """What people attach to a public issue says nothing about their home."""
    hass.states.async_set("switch.secret_room", "on")
    entry = await set_up(
        {
            "id": "secret-panel",
            "entity_id": "switch.secret_room",
            "name": "Secret name",
            "buttons": [
                {
                    "id": "secret-button",
                    "label": "Secret label",
                    "entity_id": "script.secret_script",
                    "confirm": True,
                }
            ],
        }
    )
    await entry.runtime_data.panel.async_set_chip("secret-chip", "Secret text", "ok")
    await tv.play(web, "playing", title="Secret title", image="https://secret.example")
    result = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(result).lower()
    for secret in (
        "secret",
        tv.name,
        tv.tv_id,
        WEBHOOK_ID,
        HA_URL,
        "127.0.0.1",
        "11" * 8,
        "22" * 8,
    ):
        assert secret.lower() not in text
    assert result["tv"]["playing"]["state"] == "playing"
    assert result["devices"][0]["kind"] == "switch"
    assert result["devices"][0]["buttons"] == [
        {"available": False, "confirm": True, "domain": "script"}
    ]
    await hass.config_entries.async_unload(entry.entry_id)
    assert await async_get_config_entry_diagnostics(hass, entry)


def _flat(value: Any, path: str = "") -> dict[str, str]:
    if isinstance(value, str):
        return {path: value}
    return {
        key: text
        for name, child in value.items()
        for key, text in _flat(child, f"{path}.{name}").items()
    }


def test_languages_are_in_sync() -> None:
    """English and Hebrew have the same texts with the same placeholders."""
    english, hebrew = (
        _flat(json.loads((FOLDER / "translations" / f"{name}.json").read_text("utf-8")))
        for name in ("en", "he")
    )
    assert english.keys() == hebrew.keys()
    for key, text in english.items():
        assert sorted(re.findall(r"\{\w+\}", text)) == sorted(
            re.findall(r"\{\w+\}", hebrew[key])
        ), key
        assert hebrew[key].strip()


def test_hebrew_on_the_tv_starts_in_hebrew() -> None:
    """The TV takes the direction of a line from its first letter."""
    path = FOLDER / "translations" / "he.json"
    for key, text in json.loads(path.read_text("utf-8"))["common"].items():
        first = next(char for char in text if char.isalpha())
        assert "HEBREW" in unicodedata.name(first), key
